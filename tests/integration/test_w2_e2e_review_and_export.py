"""Wave 2 unified wiring and full end-to-end integration tests (M8 Review + M9 Export)."""

from __future__ import annotations

import asyncio
import base64
import csv
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image, ImageDraw

from frame_labeler import SERVICE_NAME
from frame_labeler.api.app import create_app
from frame_labeler.config import Config
from frame_labeler.export import writers as export_writers

ROOT = Path(__file__).resolve().parents[2]
PHASE0_SCRIPT = ROOT / "scripts/phase0_verify_cvat_pack.py"

CSRF_HEADERS = {
    "Origin": "http://testserver",
    "X-Requested-With": SERVICE_NAME,
}


@pytest.fixture(scope="module")
def phase0():
    spec = importlib.util.spec_from_file_location("phase0_verify_cvat_pack_w2_e2e", PHASE0_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setitem(sys.modules, spec.name, module)
        spec.loader.exec_module(module)
        yield module


def _render_distinct_scene(path: Path, *, pattern: str, marker_rgb: tuple[int, int, int]) -> Path:
    """Create a rich high-contrast 320x240 PNG with unique structure and corner color marker."""
    width, height = 320, 240
    img = Image.new("RGB", (width, height), (30, 40, 50))
    draw = ImageDraw.Draw(img)

    if pattern == "horizontal":
        for y in range(0, height, 16):
            color = (220, 170, 90) if (y // 16) % 2 == 0 else (35, 65, 115)
            draw.rectangle((0, y, width, y + 15), fill=color)
        draw.polygon([(80, 220), (160, 40), (260, 220)], fill=(180, 60, 140))
    elif pattern == "vertical":
        for x in range(0, width, 20):
            color = (60, 180, 210) if (x // 20) % 2 == 0 else (25, 35, 55)
            draw.rectangle((x, 0, x + 19, height), fill=color)
        draw.ellipse((110, 60, 270, 210), fill=(230, 140, 40), outline=(255, 255, 255), width=4)
    elif pattern == "concentric":
        palette = [(235, 235, 235), (25, 40, 90), (210, 80, 60), (40, 160, 120)]
        for idx, inset in enumerate(range(0, 110, 16)):
            draw.rectangle(
                (inset, inset, width - 1 - inset, height - 1 - inset),
                fill=palette[idx % len(palette)],
            )
        draw.line((0, 0, width, height), fill=(250, 220, 40), width=6)
        draw.line((0, height, width, 0), fill=(250, 220, 40), width=6)
    elif pattern == "checker":
        for gy in range(0, height, 30):
            for gx in range(0, width, 32):
                is_light = ((gx // 32) + (gy // 30)) % 2 == 0
                fill = (240, 215, 160) if is_light else (45, 95, 75)
                draw.rectangle((gx, gy, gx + 31, gy + 29), fill=fill)
        draw.rectangle((140, 30, 300, 190), outline=(20, 20, 20), width=8)
    else:
        raise ValueError(f"Unknown scene pattern: {pattern}")

    # Solid 48x48 corner marker lets the fake HTTP model server identify the frame reliably.
    draw.rectangle((0, 0, 47, 47), fill=marker_rgb)
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, format="PNG")
    return path


def _encode_scenes_to_mp4(
    scene_paths: list[Path],
    output_path: Path,
    *,
    segment_sec: float = 2.0,
) -> Path:
    """Encode one or more synthetic PNG scenes into an H.264 MP4 using real ffmpeg."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    cmd: list[str] = ["ffmpeg", "-y"]
    for scene in scene_paths:
        cmd.extend(["-loop", "1", "-t", str(segment_sec), "-framerate", "10", "-i", str(scene)])
    if len(scene_paths) > 1:
        inputs = "".join(f"[{idx}:v]" for idx in range(len(scene_paths)))
        cmd.extend(
            [
                "-filter_complex",
                f"{inputs}concat=n={len(scene_paths)}:v=1:a=0[v]",
                "-map",
                "[v]",
            ]
        )
    cmd.extend(["-c:v", "libx264", "-pix_fmt", "yuv420p", str(output_path)])
    subprocess.run(cmd, check=True, capture_output=True)
    return output_path


def _classify_frame_by_marker(image_data_url: str) -> str:
    prefix = "data:image/jpeg;base64,"
    assert image_data_url.startswith(prefix)
    raw = base64.b64decode(image_data_url[len(prefix) :])
    with Image.open(io.BytesIO(raw)) as img:
        r, g, b = img.convert("RGB").getpixel((20, 20))
    if r > 170 and g < 90 and b < 90:
        return "frame1"
    if g > 170 and r < 90 and b < 90:
        return "frame2"
    if b > 170 and r < 90 and g < 90:
        return "frame3"
    if r > 170 and g > 170 and b < 90:
        return "frame4"
    raise AssertionError(f"Unexpected corner marker RGB: {(r, g, b)}")


class _LocalFakeOpenAIServer:
    """Real local HTTP server implementing /v1/chat/completions and /v1/models."""

    def __init__(self, *, expected_api_key: str) -> None:
        self.expected_api_key = expected_api_key
        self.received_calls: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        server_ref = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                if self.path.rstrip("/") == "/v1/models":
                    body = json.dumps({"data": [{"id": "fake-vl-w2"}]}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self) -> None:
                if self.path.rstrip("/") != "/v1/chat/completions":
                    self.send_response(404)
                    self.end_headers()
                    return

                auth = self.headers.get("Authorization")
                if auth != f"Bearer {server_ref.expected_api_key}":
                    self.send_response(401)
                    self.end_headers()
                    return

                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                user_content = payload["messages"][-1]["content"]
                assert user_content[0]["type"] == "image_url"
                assert user_content[1]["type"] == "text"
                image_url = user_content[0]["image_url"]["url"]
                prompt_text = user_content[1]["text"]
                frame_key = _classify_frame_by_marker(image_url)

                detections: list[dict[str, Any]] = []
                if frame_key == "frame1":
                    if "挖掘机" in prompt_text:
                        detections.append(
                            {
                                "target": "挖掘机",
                                "bbox": [100, 125, 500, 625],
                                "confidence": 0.94,
                            }
                        )
                    if "塔吊" in prompt_text:
                        detections.append(
                            {
                                "target": "塔吊",
                                "bbox": [550, 125, 850, 750],
                                "confidence": 0.89,
                            }
                        )
                elif frame_key == "frame2":
                    if "挖掘机" in prompt_text:
                        detections.append(
                            {
                                "target": "挖掘机",
                                "bbox": [125, 150, 475, 650],
                                "confidence": 0.91,
                            }
                        )
                    if "塔吊" in prompt_text:
                        # 3.2px x 2.4px on 320x240 -> FILTERED_ONLY:TOO_SMALL (< min_box_px=8).
                        detections.append(
                            {
                                "target": "塔吊",
                                "bbox": [100, 100, 110, 110],
                                "confidence": 0.62,
                            }
                        )
                elif frame_key == "frame3":
                    detections = []
                elif frame_key == "frame4":
                    if "挖掘机" in prompt_text:
                        detections.append(
                            {
                                "target": "挖掘机",
                                "bbox": [200, 200, 600, 700],
                                "confidence": 0.88,
                            }
                        )

                with server_ref._lock:
                    server_ref.received_calls.append(
                        {
                            "frame_key": frame_key,
                            "model": payload["model"],
                            "count": len(detections),
                        }
                    )

                response_obj = {
                    "id": "chatcmpl-w2-e2e",
                    "object": "chat.completion",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {
                                "role": "assistant",
                                "content": json.dumps(detections, ensure_ascii=False),
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 180, "completion_tokens": 42},
                }
                body = json.dumps(response_obj, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        host, port = self._httpd.server_address
        return f"http://{host}:{port}/v1"

    def __enter__(self) -> _LocalFakeOpenAIServer:
        self._thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5.0)


def _read_csv(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    with path.open(encoding="utf-8", newline="") as stream:
        reader = csv.DictReader(stream)
        assert reader.fieldnames is not None
        return list(reader.fieldnames), list(reader)


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.asyncio
async def test_w2_e2e_real_app_review_and_dual_mode_export(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    phase0: Any,
) -> None:
    """Full end-to-end test over real create_app, real ffmpeg multi-video, and real local HTTP."""
    scenes_dir = tmp_path / "scenes"
    s1 = _render_distinct_scene(
        scenes_dir / "s1.png", pattern="horizontal", marker_rgb=(240, 20, 20)
    )
    s2 = _render_distinct_scene(
        scenes_dir / "s2.png", pattern="vertical", marker_rgb=(20, 240, 20)
    )
    s3 = _render_distinct_scene(
        scenes_dir / "s3.png", pattern="concentric", marker_rgb=(20, 20, 240)
    )
    s4 = _render_distinct_scene(
        scenes_dir / "s4.png", pattern="checker", marker_rgb=(240, 240, 20)
    )

    video_root = tmp_path / "videos"
    video_a = _encode_scenes_to_mp4([s1], video_root / "site_a" / "flight.mp4", segment_sec=2.0)
    video_b = _encode_scenes_to_mp4(
        [s2, s3, s4], video_root / "site_b" / "flight.mp4", segment_sec=2.0
    )

    config = Config(data_dir=tmp_path / "data")
    app = create_app(config)
    assert hasattr(app.state, "active_exports")
    assert hasattr(app.state, "active_exports_lock")
    initial_exports_ref = app.state.active_exports
    initial_lock_ref = app.state.active_exports_lock

    with _LocalFakeOpenAIServer(expected_api_key="sk-w2-e2e-secret") as fake_openai:
        async with app.router.lifespan_context(app):
            # Lifespan preserves pre-initialized export state & lock references.
            assert app.state.active_exports is initial_exports_ref
            assert app.state.active_exports_lock is initial_lock_ref

            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as client:
                # 6. Static web assets for workspace + review + export return 200 with zero sinks.
                for asset in (
                    "/js/pages/workspace.js",
                    "/js/pages/workspace_review.js",
                    "/js/pages/workspace_export.js",
                    "/styles/app.css",
                ):
                    asset_resp = await client.get(asset)
                    assert asset_resp.status_code == 200, f"failed serving {asset}"
                    for banned in (
                        "innerHTML",
                        "outerHTML",
                        "insertAdjacentHTML",
                        "document.write",
                    ):
                        assert banned not in asset_resp.text, f"{banned} found in {asset}"
                ws_js = (await client.get("/js/pages/workspace.js")).text
                assert 'registerTab("review", "复核删错", mountReview)' in ws_js
                assert 'registerTab("export", "联合导出", mountExport)' in ws_js

                # 1. Configure settings whitelist via real /api/settings.
                put_settings = await client.put(
                    "/api/settings",
                    headers=CSRF_HEADERS,
                    json={
                        "allowed_video_roots": [str(video_root)],
                        "min_free_disk_gb": 0.001,
                        "default_frame_interval_sec": 2.0,
                    },
                )
                assert put_settings.status_code == 200

                # Create Chinese-named targets via real /api/targets.
                target_ids: dict[str, str] = {}
                for name in ("挖掘机", "塔吊", "未命中目标"):
                    t_resp = await client.post(
                        "/api/targets",
                        headers=CSRF_HEADERS,
                        json={"name": name, "group_name": "施工机械", "description": f"{name}测试"},
                    )
                    assert t_resp.status_code == 201
                    target_ids[name] = t_resp.json()["target_id"]

                tid_exc = target_ids["挖掘机"]
                tid_crane = target_ids["塔吊"]
                tid_zero = target_ids["未命中目标"]

                # Create model endpoint pointing to our real local fake OpenAI HTTP server.
                ep_resp = await client.post(
                    "/api/endpoints",
                    headers=CSRF_HEADERS,
                    json={
                        "name": "本地模拟视觉节点",
                        "base_url": fake_openai.base_url,
                        "model": "fake-vl-w2",
                        "mode": "DETECTION",
                        "parser_profile": "json_bbox",
                        "max_concurrency": 2,
                        "timeout_sec": 30,
                        "api_key": "sk-w2-e2e-secret",
                    },
                )
                assert ep_resp.status_code == 201
                ep_id = ep_resp.json()["endpoint_id"]

                # Create and start task over both same-filename videos in distinct subdirectories.
                create_resp = await client.post(
                    "/api/tasks",
                    headers=CSRF_HEADERS,
                    json={
                        "name": "Wave2 全链路联调任务",
                        "video_paths": [str(video_a), str(video_b)],
                        "target_ids": [tid_exc, tid_crane, tid_zero],
                        "endpoint_ids": [ep_id],
                        "frame_interval_sec": 2.0,
                        "tile_mode": "FULL",
                        "batch_size": 8,
                    },
                )
                assert create_resp.status_code == 201
                task_id = create_resp.json()["task_id"]

                start_resp = await client.post(
                    f"/api/tasks/{task_id}/start", headers=CSRF_HEADERS
                )
                assert start_resp.status_code == 200
                await app.state.task_engine.wait_until_idle(timeout=20.0)

                monitor = (await client.get(f"/api/tasks/{task_id}/monitor")).json()
                assert monitor["status"] == "COMPLETED"
                assert monitor["counts"]["frames"]["RETAINED"] == 4
                assert monitor["counts"]["batches"]["SUCCEEDED"] == 4
                assert monitor["counts"]["batches"]["FAILED"] == 0
                assert len(fake_openai.received_calls) == 4

                # 3. Review via real /api/tasks/{id}/frames + multi-dimensional filters.
                all_frames_resp = await client.get(f"/api/tasks/{task_id}/frames")
                assert all_frames_resp.status_code == 200
                all_data = all_frames_resp.json()
                assert all_data["total"] == 4
                assert len(all_data["frames"]) == 4
                assert all_data["items"] == all_data["frames"]

                f1, f2, f3, f4 = all_data["frames"]
                fid1, fid2, fid3, fid4 = (
                    f1["frame_id"],
                    f2["frame_id"],
                    f3["frame_id"],
                    f4["frame_id"],
                )
                vid_a = f1["video_id"]
                vid_b = f2["video_id"]
                assert vid_a != vid_b
                assert Path(f1["source_path"]).name == "flight.mp4"
                assert Path(f2["source_path"]).name == "flight.mp4"
                assert f1["source_path"] != f2["source_path"]
                assert f2["video_id"] == f3["video_id"] == f4["video_id"] == vid_b

                # Multi-dimensional filtering: target_id, video_id, coverage, hit_status.
                by_exc = (
                    await client.get(f"/api/tasks/{task_id}/frames", params={"target_id": tid_exc})
                ).json()
                assert [f["frame_id"] for f in by_exc["frames"]] == [fid1, fid2, fid4]

                by_crane = (
                    await client.get(
                        f"/api/tasks/{task_id}/frames", params={"target_id": tid_crane}
                    )
                ).json()
                assert [f["frame_id"] for f in by_crane["frames"]] == [fid1]

                by_zero = (
                    await client.get(f"/api/tasks/{task_id}/frames", params={"target_id": tid_zero})
                ).json()
                assert by_zero["frames"] == []

                by_vid_a = (
                    await client.get(f"/api/tasks/{task_id}/frames", params={"video_id": vid_a})
                ).json()
                assert [f["frame_id"] for f in by_vid_a["frames"]] == [fid1]

                by_vid_b = (
                    await client.get(f"/api/tasks/{task_id}/frames", params={"video_id": vid_b})
                ).json()
                assert [f["frame_id"] for f in by_vid_b["frames"]] == [fid2, fid3, fid4]

                by_complete = (
                    await client.get(
                        f"/api/tasks/{task_id}/frames", params={"coverage": "COMPLETE"}
                    )
                ).json()
                assert [f["frame_id"] for f in by_complete["frames"]] == [fid1, fid3, fid4]

                by_incomplete = (
                    await client.get(
                        f"/api/tasks/{task_id}/frames", params={"coverage": "INCOMPLETE"}
                    )
                ).json()
                assert [f["frame_id"] for f in by_incomplete["frames"]] == [fid2]

                by_hit = (
                    await client.get(f"/api/tasks/{task_id}/frames", params={"hit_status": "HIT"})
                ).json()
                assert [f["frame_id"] for f in by_hit["frames"]] == [fid1, fid2, fid4]

                by_neg = (
                    await client.get(
                        f"/api/tasks/{task_id}/frames", params={"hit_status": "NEGATIVE"}
                    )
                ).json()
                assert [f["frame_id"] for f in by_neg["frames"]] == [fid3]

                composed = (
                    await client.get(
                        f"/api/tasks/{task_id}/frames",
                        params={
                            "video_id": vid_b,
                            "coverage": "INCOMPLETE",
                            "hit_status": "HIT",
                            "target_id": tid_exc,
                        },
                    )
                ).json()
                assert [f["frame_id"] for f in composed["frames"]] == [fid2]

                # Frame detail on f2 verifies FILTERED_ONLY:TOO_SMALL and active provenance.
                detail_f2 = (await client.get(f"/api/tasks/{task_id}/frames/{fid2}")).json()
                assert (detail_f2["width"], detail_f2["height"]) == (320, 240)
                assert detail_f2["has_partial_coverage"] is True
                assert detail_f2["coverage_status"] == "INCOMPLETE"
                assert detail_f2["labels"][tid_exc]["csv_value"] == "1"
                assert detail_f2["labels"][tid_crane]["csv_value"] == ""
                assert detail_f2["labels"][tid_crane]["status"] == "UNJUDGED"
                assert detail_f2["labels"][tid_crane]["reasons"] == ["FILTERED_ONLY:TOO_SMALL"]
                assert detail_f2["labels"][tid_zero]["csv_value"] == "0"
                assert len(detail_f2["valid_detections"]) == 1
                assert detail_f2["valid_detections"][0]["target_id"] == tid_exc
                assert len(detail_f2["filtered_detections"]) == 1
                assert detail_f2["filtered_detections"][0]["target_id"] == tid_crane
                assert detail_f2["filtered_detections"][0]["filtered_reason"] == "TOO_SMALL"
                assert len(detail_f2["batches"]) == 1
                assert detail_f2["batches"][0]["endpoint_id"] == ep_id

                # Full image and ?thumb=320 / ?thumb=160 serving without altering 0o444 source.
                f2_path = config.frames_dir / task_id / f2["file_name"]
                f2_bytes_before = f2_path.read_bytes()
                f2_stat_before = os.stat(f2_path)
                assert stat.S_IMODE(f2_stat_before.st_mode) == 0o444

                full_img_resp = await client.get(f"/api/tasks/{task_id}/frames/{fid2}/image")
                assert full_img_resp.status_code == 200
                assert full_img_resp.headers["content-type"] == "image/jpeg"
                with Image.open(io.BytesIO(full_img_resp.content)) as full_img:
                    assert full_img.size == (320, 240)

                thumb_resp = await client.get(
                    f"/api/tasks/{task_id}/frames/{fid2}/image", params={"thumb": 320}
                )
                assert thumb_resp.status_code == 200
                assert thumb_resp.headers["content-type"] == "image/jpeg"
                with Image.open(io.BytesIO(thumb_resp.content)) as thumb_img:
                    assert max(thumb_img.size) <= 320

                small_thumb = await client.get(
                    f"/api/tasks/{task_id}/frames/{fid2}/image", params={"thumb": 160}
                )
                assert small_thumb.status_code == 200
                with Image.open(io.BytesIO(small_thumb.content)) as small_img:
                    assert max(small_img.size) == 160

                assert f2_path.read_bytes() == f2_bytes_before
                assert stat.S_IMODE(os.stat(f2_path).st_mode) == 0o444

                # Delete frame 4 -> undo (restore) -> re-delete; physical 0o444 file untouched!
                f4_path = config.frames_dir / task_id / f4["file_name"]
                f4_stat_before = os.stat(f4_path)
                f4_bytes_before = f4_path.read_bytes()
                assert stat.S_IMODE(f4_stat_before.st_mode) == 0o444

                del_resp = await client.post(
                    f"/api/tasks/{task_id}/frames/delete",
                    headers=CSRF_HEADERS,
                    json={"frame_ids": [fid4]},
                )
                assert del_resp.status_code == 200
                assert del_resp.json()["deleted_by_user"] is True
                assert del_resp.json()["updated_count"] == 1

                deleted_only = (
                    await client.get(
                        f"/api/tasks/{task_id}/frames", params={"hit_status": "DELETED"}
                    )
                ).json()
                assert [f["frame_id"] for f in deleted_only["frames"]] == [fid4]
                assert f4_path.is_file()
                assert os.stat(f4_path).st_ino == f4_stat_before.st_ino
                assert stat.S_IMODE(os.stat(f4_path).st_mode) == 0o444
                assert f4_path.read_bytes() == f4_bytes_before

                restore_resp = await client.post(
                    f"/api/tasks/{task_id}/frames/restore",
                    headers=CSRF_HEADERS,
                    json={"frame_ids": [fid4]},
                )
                assert restore_resp.status_code == 200
                assert restore_resp.json()["deleted_by_user"] is False
                assert (
                    await client.get(
                        f"/api/tasks/{task_id}/frames", params={"hit_status": "DELETED"}
                    )
                ).json()["frames"] == []

                re_del_resp = await client.post(
                    f"/api/tasks/{task_id}/frames/delete",
                    headers=CSRF_HEADERS,
                    json={"frame_ids": [fid4]},
                )
                assert re_del_resp.status_code == 200
                assert (
                    await client.get(
                        f"/api/tasks/{task_id}/frames", params={"hit_status": "DELETED"}
                    )
                ).json()["total"] == 1

                # C-14 mark-reviewed CAS: v1 -> rerun bumps rev to v2 -> stale 409 vs v2 200!
                rev1_ok = await client.post(
                    f"/api/tasks/{task_id}/frames/{fid1}/mark-reviewed",
                    headers=CSRF_HEADERS,
                    json={"expected_revision": 1},
                )
                assert rev1_ok.status_code == 200
                assert rev1_ok.json()["reviewed_revision"] == 1
                assert rev1_ok.json()["needs_re_review"] is False

                # Rerun endpoint via real API to advance rev -> 2 & leave is_active=0 audit rows.
                rerun_resp = await client.post(
                    f"/api/tasks/{task_id}/rerun-endpoint",
                    headers=CSRF_HEADERS,
                    json={"endpoint_id": ep_id},
                )
                assert rerun_resp.status_code == 200
                assert rerun_resp.json()["rerun_batches"] == 4
                resume_resp = await client.post(
                    f"/api/tasks/{task_id}/resume", headers=CSRF_HEADERS
                )
                assert resume_resp.status_code == 200
                await app.state.task_engine.wait_until_idle(timeout=20.0)

                need_re = (
                    await client.get(
                        f"/api/tasks/{task_id}/frames", params={"needs_re_review": "true"}
                    )
                ).json()
                assert [f["frame_id"] for f in need_re["frames"]] == [fid1]

                stale_resp = await client.post(
                    f"/api/tasks/{task_id}/frames/{fid1}/mark-reviewed",
                    headers=CSRF_HEADERS,
                    json={"expected_revision": 1},
                )
                assert stale_resp.status_code == 409
                stale_body = stale_resp.json()
                assert stale_body["error_code"] == "CONFLICT"
                assert stale_body["detail"]["expected_revision"] == 1
                assert stale_body["detail"]["current_revision"] == 2

                # reviewed_revision stayed 1 after 409 rejection.
                f1_after_409 = (await client.get(f"/api/tasks/{task_id}/frames/{fid1}")).json()
                assert f1_after_409["reviewed_revision"] == 1
                assert f1_after_409["result_revision"] == 2
                assert f1_after_409["needs_re_review"] is True
                # Active-only detections: zero duplication from superseded v1 batch.
                assert len(f1_after_409["valid_detections"]) == 2

                current_ok = await client.post(
                    f"/api/tasks/{task_id}/frames/{fid1}/mark-reviewed",
                    headers=CSRF_HEADERS,
                    json={"expected_revision": 2},
                )
                assert current_ok.status_code == 200
                assert current_ok.json()["reviewed_revision"] == 2
                assert current_ok.json()["needs_re_review"] is False

                # 4a. Export in CVAT_PREANNOTATION mode with VIDEO_HASH_80_20 split.
                preann_resp = await client.post(
                    f"/api/tasks/{task_id}/exports",
                    headers=CSRF_HEADERS,
                    json={
                        "mode": "CVAT_PREANNOTATION",
                        "omit_zero_hit": True,
                        "split_mode": "VIDEO_HASH_80_20",
                    },
                )
                assert preann_resp.status_code == 201
                preann_data = preann_resp.json()
                preann_dir = Path(preann_data["export_dir"])
                assert preann_data["mode"] == "CVAT_PREANNOTATION"
                assert preann_data["split_mode"] == "VIDEO_HASH_80_20"
                assert preann_data["frame_count"] == 2
                assert preann_data["incomplete_frame_count"] == 1
                assert preann_data["deleted_frame_count"] == 1

                # Verify labels.csv: includes f1 & f2, excludes f3 & deleted f4, 塔吊="" on f2!
                expected_exported_names = [
                    t["name"]
                    for t in create_resp.json()["snapshot"]["targets"]
                    if t["target_id"] != tid_zero
                ]
                assert set(expected_exported_names) == {"挖掘机", "塔吊"}
                label_cols, label_rows = _read_csv(preann_dir / "labels.csv")
                assert label_cols == [
                    "file_name",
                    "split",
                    "video_id",
                    "partial_coverage",
                    *expected_exported_names,
                ]
                labels_by_file = {row["file_name"]: row for row in label_rows}
                assert set(labels_by_file) == {f1["file_name"], f2["file_name"]}
                assert f4["file_name"] not in labels_by_file
                assert labels_by_file[f1["file_name"]]["挖掘机"] == "1"
                assert labels_by_file[f1["file_name"]]["塔吊"] == "1"
                assert labels_by_file[f2["file_name"]]["挖掘机"] == "1"
                assert labels_by_file[f2["file_name"]]["塔吊"] == ""

                # Verify sources.csv preserves both same-basename videos distinctly.
                _, source_rows = _read_csv(preann_dir / "sources.csv")
                sources_by_file = {row["file_name"]: row for row in source_rows}
                assert sources_by_file[f1["file_name"]]["source_video_path"] == str(video_a)
                assert sources_by_file[f2["file_name"]]["source_video_path"] == str(video_b)
                assert sources_by_file[f1["file_name"]]["video_id"] != (
                    sources_by_file[f2["file_name"]]["video_id"]
                )

                # Verify incomplete_review.csv lists frame 2 塔吊 with FILTERED_ONLY:TOO_SMALL.
                _, review_rows = _read_csv(preann_dir / "incomplete_review.csv")
                assert review_rows == [
                    {
                        "file_name": f2["file_name"],
                        "target_id": tid_crane,
                        "target_name": "塔吊",
                        "view_index": "0",
                        "reason": "FILTERED_ONLY:TOO_SMALL",
                    }
                ]

                # Verify class_map.json omits 未命中目标 into omitted_zero_hit_targets.
                class_map = _read_json(preann_dir / "class_map.json")
                assert [c["name"] for c in class_map["exported_classes"]] == expected_exported_names
                assert [c["yolo_class_id"] for c in class_map["exported_classes"]] == [0, 1]
                assert [c["coco_category_id"] for c in class_map["exported_classes"]] == [1, 2]
                assert class_map["omitted_zero_hit_targets"] == [
                    {"target_id": tid_zero, "name": "未命中目标"}
                ]
                assert class_map["split_algorithm_version"] == "video-sha256-mod10-v1"

                # Verify same-fs hardlinks preserve 0o444 source inode for both exported frames.
                for frame_meta in (f1, f2):
                    fname = frame_meta["file_name"]
                    split_name = labels_by_file[fname]["split"]
                    src_path = config.frames_dir / task_id / fname
                    src_stat = os.stat(src_path)
                    assert stat.S_IMODE(src_stat.st_mode) == 0o444
                    assert os.stat(preann_dir / "images" / fname).st_ino == src_stat.st_ino
                    assert (
                        os.stat(preann_dir / "yolo" / "images" / split_name / fname).st_ino
                        == src_stat.st_ino
                    )

                # Phase 0 static & roundtrip contract checks on CVAT_PREANNOTATION pack.
                assert phase0.verify_cvat_pack_static(preann_dir) == {
                    "ok": True,
                    "errors": [],
                    "frame_count": 2,
                }
                coco_rt = phase0.compare_cvat_roundtrip(
                    preann_dir, preann_dir / "annotations_coco.json"
                )
                assert coco_rt["ok"] is True
                yolo_rt = phase0.compare_cvat_roundtrip(
                    preann_dir, preann_dir / "cvat_yolo_ultralytics.zip"
                )
                assert yolo_rt["ok"] is True

                # 4b & 5. Export in STRICT_COMPLETE mode while testing concurrent DELETE -> 409!
                export_entered = threading.Event()
                allow_export_finish = threading.Event()
                orig_write_images = export_writers.write_images

                def _gated_write_images(*args: Any, **kwargs: Any) -> Any:
                    export_entered.set()
                    assert allow_export_finish.wait(timeout=10.0)
                    return orig_write_images(*args, **kwargs)

                monkeypatch.setattr(export_writers, "write_images", _gated_write_images)
                strict_task = asyncio.create_task(
                    client.post(
                        f"/api/tasks/{task_id}/exports",
                        headers=CSRF_HEADERS,
                        json={
                            "mode": "STRICT_COMPLETE",
                            "omit_zero_hit": True,
                            "split_mode": "NONE",
                        },
                    )
                )
                try:
                    entered = await asyncio.to_thread(export_entered.wait, 10.0)
                    assert entered is True
                    assert app.state.active_exports.get(task_id, 0) == 1

                    # Concurrent DELETE /api/tasks/{id} during active export MUST return 409!
                    del_task_resp = await client.delete(
                        f"/api/tasks/{task_id}", headers=CSRF_HEADERS
                    )
                    assert del_task_resp.status_code == 409
                    assert del_task_resp.json()["error_code"] == "CONFLICT"
                    assert (await client.get(f"/api/tasks/{task_id}")).status_code == 200
                    assert (config.frames_dir / task_id / f1["file_name"]).is_file()
                finally:
                    allow_export_finish.set()

                strict_resp = await strict_task
                assert strict_resp.status_code == 201
                assert app.state.active_exports.get(task_id, 0) == 0

                strict_data = strict_resp.json()
                strict_dir = Path(strict_data["export_dir"])
                assert strict_data["mode"] == "STRICT_COMPLETE"
                assert strict_data["frame_count"] == 1
                assert strict_data["incomplete_frame_count"] == 0
                assert strict_data["deleted_frame_count"] == 1
                assert not (strict_dir / "incomplete_review.csv").exists()

                _, strict_label_rows = _read_csv(strict_dir / "labels.csv")
                assert [r["file_name"] for r in strict_label_rows] == [f1["file_name"]]

                assert phase0.verify_cvat_pack_static(strict_dir) == {
                    "ok": True,
                    "errors": [],
                    "frame_count": 1,
                }
                strict_yolo_rt = phase0.compare_cvat_roundtrip(
                    strict_dir, strict_dir / "cvat_yolo_ultralytics.zip"
                )
                assert strict_yolo_rt["ok"] is True

                # GET /api/tasks/{id}/exports lists both published exports & zero staging dirs.
                history_resp = await client.get(f"/api/tasks/{task_id}/exports")
                assert history_resp.status_code == 200
                history = history_resp.json()
                assert history["task_id"] == task_id
                assert len(history["items"]) == 2
                assert {item["export_id"] for item in history["items"]} == {
                    preann_data["export_id"],
                    strict_data["export_id"],
                }
                assert {item["mode"] for item in history["items"]} == {
                    "CVAT_PREANNOTATION",
                    "STRICT_COMPLETE",
                }
                staging_dirs = [
                    p for p in config.exports_dir.iterdir() if p.name.startswith(".staging-")
                ]
                assert staging_dirs == []


@pytest.mark.asyncio
async def test_create_app_preserves_preinjected_active_exports_state(tmp_path: Path) -> None:
    """Lifespan must not overwrite pre-injected active_exports or active_exports_lock."""
    config = Config(data_dir=tmp_path / "data")
    app = create_app(config)

    custom_exports: dict[str, int] = {"task_pre": 1}
    custom_lock = threading.Lock()
    app.state.active_exports = custom_exports
    app.state.active_exports_lock = custom_lock

    async with app.router.lifespan_context(app):
        assert app.state.active_exports is custom_exports
        assert app.state.active_exports["task_pre"] == 1
        assert app.state.active_exports_lock is custom_lock

