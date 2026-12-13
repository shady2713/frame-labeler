"""Unit and API tests for M4-01~M4-05 and C-16 Model Playground."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import shutil
import subprocess
from http import HTTPStatus
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from PIL import Image, ImageOps
from starlette.exceptions import HTTPException

from frame_labeler import SERVICE_NAME
from frame_labeler.api.routes.playground import router as playground_router
from frame_labeler.config import Config, utc_now
from frame_labeler.db.connection import Database
from frame_labeler.db.migrations import migrate
from frame_labeler.inference.limiter import EndpointLimiterPool, TrafficClass
from frame_labeler.inference.openai_client import OpenAIVisionClient
from frame_labeler.playground.service import PlaygroundService
from frame_labeler.scheduler.recovery import recover_startup
from frame_labeler.security.csrf import CSRFMiddleware

CSRF_HEADERS = {"Origin": "http://testserver", "X-Requested-With": SERVICE_NAME}

ALL_BUSINESS_TABLES = (
    "settings",
    "endpoints",
    "targets",
    "tasks",
    "videos",
    "frames",
    "frame_batches",
    "target_view_judgments",
    "detections",
)


def _make_test_app(
    config: Config,
    database: Database,
    service: PlaygroundService,
) -> FastAPI:
    """Build a standalone FastAPI test app mounting CSRFMiddleware + playground.router."""
    app = FastAPI()
    app.state.config = config
    app.state.database = database
    app.state.playground_service = service
    app.add_middleware(CSRFMiddleware)

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, error: HTTPException) -> JSONResponse:
        del request
        try:
            code = HTTPStatus(error.status_code).name
        except ValueError:
            code = "HTTP_ERROR"
        message = error.detail if isinstance(error.detail, str) else "请求失败"
        detail = None if isinstance(error.detail, str) else error.detail
        return JSONResponse(
            {"error_code": code, "message": message, "detail": detail},
            status_code=error.status_code,
            headers=error.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def request_error(request: Request, error: RequestValidationError) -> JSONResponse:
        del request
        details = [
            {key: item[key] for key in ("loc", "msg", "type")}
            for item in error.errors()
        ]
        return JSONResponse(
            {"error_code": "VALIDATION_ERROR", "message": "请求参数校验失败", "detail": details},
            status_code=422,
        )

    app.include_router(playground_router)
    return app


def _setup_db(tmp_path: Path) -> tuple[Config, Database]:
    config = Config(data_dir=tmp_path / "data")
    config.prepare_directories()
    db = Database(config.database_path)
    migrate(db)
    return config, db


def _seed_endpoint(
    db: Database,
    *,
    endpoint_id: str,
    name: str,
    base_url: str = "http://fake-node.local/v1",
    model: str = "demo-vl",
    mode: str = "DETECTION",
    parser_profile: str = "json_bbox",
    max_concurrency: int = 4,
    config_version: int = 1,
    enabled: int = 1,
    archived: int = 0,
) -> None:
    now = utc_now()
    with db.write_tx() as conn:
        conn.execute(
            """
            INSERT INTO endpoints (
                endpoint_id, name, base_url, model, mode, parser_profile,
                max_concurrency, timeout_sec, max_image_edge, config_version,
                enabled, archived, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, 30, 0, ?, ?, ?, ?, ?)
            """,
            (
                endpoint_id,
                name,
                base_url,
                model,
                mode,
                parser_profile,
                max_concurrency,
                config_version,
                enabled,
                archived,
                now,
                now,
            ),
        )


def _seed_target(
    db: Database,
    *,
    target_id: str,
    name: str,
    group_name: str = "工程机械",
    description: str = "",
) -> None:
    now = utc_now()
    with db.write_tx() as conn:
        conn.execute(
            """
            INSERT INTO targets (target_id, name, group_name, description, archived,
                                 created_at, updated_at)
            VALUES (?, ?, ?, ?, 0, ?, ?)
            """,
            (target_id, name, group_name, description, now, now),
        )


def _snapshot_all_tables(db: Database) -> dict[str, list[tuple[Any, ...]]]:
    snapshot: dict[str, list[tuple[Any, ...]]] = {}
    with db.read_snapshot() as conn:
        for table in ALL_BUSINESS_TABLES:
            rows = conn.execute(f"SELECT * FROM {table}").fetchall()
            snapshot[table] = [tuple(row) for row in rows]
    return snapshot


def _make_jpeg_bytes(
    size: tuple[int, int] = (200, 120),
    color: tuple[int, int, int] = (40, 120, 80),
    *,
    exif_orientation: int | None = None,
) -> bytes:
    img = Image.new("RGB", size, color)
    # Paint a bright red rectangle in the raw top-left quadrant so orientation baking is verifiable.
    for x in range(min(30, size[0])):
        for y in range(min(20, size[1])):
            img.putpixel((x, y), (235, 25, 25))
    buf = io.BytesIO()
    save_kwargs: dict[str, Any] = {"format": "JPEG", "quality": 95}
    if exif_orientation is not None:
        exif = Image.Exif()
        exif[274] = exif_orientation
        save_kwargs["exif"] = exif.tobytes()
    img.save(buf, **save_kwargs)
    return buf.getvalue()


def _decode_data_url_image_size(data_url: str) -> tuple[int, int]:
    prefix = "data:image/jpeg;base64,"
    assert data_url.startswith(prefix)
    raw = base64.b64decode(data_url[len(prefix) :])
    with Image.open(io.BytesIO(raw)) as img:
        return img.size


def _chat_ok(
    content: str,
    *,
    prompt_tokens: int = 100,
    completion_tokens: int = 20,
    finish_reason: str = "stop",
) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "choices": [{"finish_reason": finish_reason, "message": {"content": content}}],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
            },
        },
    )


def test_c16_csrf_enforced_on_playground_mutating_routes(tmp_path: Path) -> None:
    config, db = _setup_db(tmp_path)
    service = PlaygroundService(config, db)
    app = _make_test_app(config, db, service)
    try:
        with TestClient(app) as client:
            img_bytes = _make_jpeg_bytes()
            r_upload = client.post(
                "/api/playground/upload",
                files={"file": ("sample.jpg", img_bytes, "image/jpeg")},
                headers={"Origin": "http://evil.example", "X-Requested-With": SERVICE_NAME},
            )
            assert r_upload.status_code == 403

            r_run = client.post(
                "/api/playground/run",
                json={"session_id": "pg_missing", "endpoint_ids": ["ep1"], "mode": "FREE_PROMPT"},
                headers={"Origin": "http://testserver"},
            )
            assert r_run.status_code == 403

            r_del = client.delete(
                "/api/playground/sessions/pg_missing",
                headers={"Origin": "http://evil.example", "X-Requested-With": SERVICE_NAME},
            )
            assert r_del.status_code == 403
    finally:
        db.close()


@pytest.mark.parametrize("orientation", [6, 8])
def test_c16_m4_01_exif_orientation_6_and_8_baking_and_1to1_bbox_mapping(
    tmp_path: Path, orientation: int
) -> None:
    config, db = _setup_db(tmp_path)
    _seed_endpoint(db, endpoint_id="ep1", name="Node-1")

    seen_sent_sizes: list[tuple[int, int]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        user_content = payload["messages"][-1]["content"]
        assert user_content[0]["type"] == "image_url"
        assert user_content[1]["type"] == "text"
        sent_size = _decode_data_url_image_size(user_content[0]["image_url"]["url"])
        seen_sent_sizes.append(sent_size)
        return _chat_ok(json.dumps([{"target": "挖掘机", "bbox": [100, 200, 500, 700]}]))

    client_ai = OpenAIVisionClient(transport=httpx.MockTransport(handler))
    service = PlaygroundService(config, db, openai_client=client_ai)
    app = _make_test_app(config, db, service)

    try:
        # Raw JPEG is 120x60 with EXIF Orientation=6 or 8 -> upright MUST be 60x120.
        raw_jpeg = _make_jpeg_bytes((120, 60), exif_orientation=orientation)
        with Image.open(io.BytesIO(raw_jpeg)) as expected_src:
            expected_upright = ImageOps.exif_transpose(expected_src).convert("RGB")
            assert expected_upright.size == (60, 120)

        with TestClient(app) as client:
            up = client.post(
                "/api/playground/upload",
                files={"file": (f"orient_{orientation}.jpg", raw_jpeg, "image/jpeg")},
                headers=CSRF_HEADERS,
            )
            assert up.status_code == 200, up.text
            body = up.json()
            assert body["media_type"] == "IMAGE"
            assert body["frame_count"] == 1
            frame = body["frames"][0]
            assert (frame["width"], frame["height"]) == (60, 120)

            # Verify landed file on disk has upright (60, 120) pixel basis and stripped EXIF.
            landed_path = service.get_frame_path(body["session_id"], frame["file_name"])
            with Image.open(landed_path) as landed:
                assert landed.size == (60, 120)
                assert 274 not in landed.getexif()
                # Check the red marker landed in the expected rotated corner:
                # Orientation 6 rotates 90 deg CW -> raw top-left moves to upright top-right.
                # Orientation 8 rotates 90 deg CCW -> raw top-left moves to upright bottom-left.
                probe_pt = (52, 8) if orientation == 6 else (8, 110)
                r_ch, g_ch, b_ch = landed.getpixel(probe_pt)
                assert r_ch > 180 and g_ch < 80 and b_ch < 80

            # Frame endpoint returns the exact upright JPEG.
            img_resp = client.get(frame["image_url"])
            assert img_resp.status_code == 200
            with Image.open(io.BytesIO(img_resp.content)) as served:
                assert served.size == (60, 120)
                assert 274 not in served.getexif()

            # Target simulation bbox maps 1:1 to upright (60, 120):
            # [100, 200, 500, 700] in 0-1000 -> x=6, y=24, x2=30 (w=24), y2=84 (h=60).
            run_resp = client.post(
                "/api/playground/run",
                json={
                    "session_id": body["session_id"],
                    "endpoint_ids": ["ep1"],
                    "mode": "TARGET_SIMULATION",
                    "targets": ["挖掘机"],
                    "tile_mode": "FULL",
                },
                headers=CSRF_HEADERS,
            )
            assert run_resp.status_code == 200, run_resp.text
            run_data = run_resp.json()
            assert seen_sent_sizes == [(60, 120)]
            det = run_data["results"][0]["frames"][0]["valid_detections"][0]
            assert (det["x"], det["y"], det["w"], det["h"]) == pytest.approx(
                (6.0, 24.0, 24.0, 60.0), abs=1e-6
            )
    finally:
        asyncio.run(client_ai.aclose())
        db.close()


def test_m4_01_upload_size_limit_413_and_pixel_limit_clean_up_temp_files(tmp_path: Path) -> None:
    config, db = _setup_db(tmp_path)
    service = PlaygroundService(
        config,
        db,
        max_image_bytes=2048,
        max_image_pixels=5000,
    )
    app = _make_test_app(config, db, service)
    try:
        with TestClient(app) as client:
            # Oversize image (> 2048 bytes) -> 413 and zero temp residue.
            oversize = _make_jpeg_bytes((300, 300))
            assert len(oversize) > 2048
            r_big = client.post(
                "/api/playground/upload",
                files={"file": ("big.jpg", oversize, "image/jpeg")},
                headers=CSRF_HEADERS,
            )
            assert r_big.status_code == 413
            assert list(config.playground_tmp_dir.iterdir()) == []

            # Small byte size PNG with 100x100 = 10,000 pixels > 5000 max_image_pixels -> 400.
            buf = io.BytesIO()
            Image.new("RGB", (100, 100), (0, 0, 0)).save(buf, format="PNG")
            png_bytes = buf.getvalue()
            assert len(png_bytes) < 2048
            r_px = client.post(
                "/api/playground/upload",
                files={"file": ("bomb.png", png_bytes, "image/png")},
                headers=CSRF_HEADERS,
            )
            assert r_px.status_code == 400
            assert list(config.playground_tmp_dir.iterdir()) == []

            # Unsupported extension -> 400.
            r_ext = client.post(
                "/api/playground/upload",
                files={"file": ("notes.txt", b"hello", "text/plain")},
                headers=CSRF_HEADERS,
            )
            assert r_ext.status_code == 400
    finally:
        db.close()


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg/ffprobe required for video upload test",
)
def test_m4_01_video_upload_extracts_rotation_baked_frames_and_deletes_raw(tmp_path: Path) -> None:
    config, db = _setup_db(tmp_path)
    raw_video = tmp_path / "raw.mp4"
    video_file = tmp_path / "short_rot90.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=4:size=160x90:rate=10",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-y",
            str(raw_video),
        ],
        check=True,
    )
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-display_rotation",
            "90",
            "-i",
            str(raw_video),
            "-c",
            "copy",
            str(video_file),
        ],
        check=True,
    )

    service = PlaygroundService(config, db)
    app = _make_test_app(config, db, service)
    try:
        with TestClient(app) as client:
            resp = client.post(
                "/api/playground/upload",
                files={"file": ("short_rot90.mp4", video_file.read_bytes(), "video/mp4")},
                data={"interval_sec": "1.0", "max_frames": "3"},
                headers=CSRF_HEADERS,
            )
            assert resp.status_code == 200, resp.text
            data = resp.json()
            assert data["media_type"] == "VIDEO"
            assert data["frame_count"] == 3
            for frame in data["frames"]:
                # 160x90 rotated 90 degrees -> upright 90x160.
                assert (frame["width"], frame["height"]) == (90, 160)
                r_img = client.get(frame["image_url"])
                assert r_img.status_code == 200

            # Raw uploaded mp4 must be deleted; only registered frames remain on disk.
            session_dir = config.playground_tmp_dir / data["session_id"]
            files_on_disk = sorted(p.name for p in session_dir.iterdir())
            assert files_on_disk == ["frame_000.jpg", "frame_001.jpg", "frame_002.jpg"]
    finally:
        db.close()


def test_c16_m4_02_m4_03_m4_04_isolation_free_prompt_target_sim_nms_and_multinode(
    tmp_path: Path,
) -> None:
    config, db = _setup_db(tmp_path)
    _seed_endpoint(
        db,
        endpoint_id="ep_a",
        name="Node-A",
        base_url="http://node-a.local/v1",
        model="model-a",
        max_concurrency=4,
    )
    _seed_endpoint(
        db,
        endpoint_id="ep_b",
        name="Node-B",
        base_url="http://node-b.local/v1",
        model="model-b",
        max_concurrency=4,
    )
    _seed_endpoint(
        db,
        endpoint_id="ep_cls",
        name="Node-Cls",
        base_url="http://node-cls.local/v1",
        model="model-cls",
        mode="CLASSIFICATION",
        parser_profile="json_cls",
        max_concurrency=4,
    )
    _seed_target(db, target_id="t_exc", name="挖掘机", description="excavator")

    # Record complete snapshot of all 9 SQLite business tables BEFORE any playground activity.
    before_tables = _snapshot_all_tables(db)

    xss_payload = "<script>alert(1)</script>\n安全纯文本"

    # Build a 400x400 image with 4 color-coded outer corners so concurrent GRID_2X2 tiles
    # can be identified deterministically regardless of asyncio.gather completion order.
    quad_img = Image.new("RGB", (400, 400), (128, 128, 128))
    for x in range(150):
        for y in range(150):
            quad_img.putpixel((x, y), (240, 20, 20))  # Tile 0 top-left: Red
            quad_img.putpixel((250 + x, y), (20, 240, 20))  # Tile 1 top-right: Green
            quad_img.putpixel((x, 250 + y), (20, 20, 240))  # Tile 2 bottom-left: Blue
            quad_img.putpixel((250 + x, 250 + y), (240, 240, 20))  # Tile 3 bottom-right: Yellow
    quad_buf = io.BytesIO()
    quad_img.save(quad_buf, format="JPEG", quality=95)
    quad_jpeg = quad_buf.getvalue()

    def _identify_tile(data_url: str) -> tuple[tuple[int, int], int]:
        prefix = "data:image/jpeg;base64,"
        raw = base64.b64decode(data_url[len(prefix) :])
        with Image.open(io.BytesIO(raw)) as tile_im:
            w, h = tile_im.size
            if (w, h) == (400, 400):
                return (w, h), -1
            # Inspect the 4 outer corners to see which quadrant this tile contains.
            tl = tile_im.getpixel((10, 10))
            tr = tile_im.getpixel((w - 10, 10))
            bl = tile_im.getpixel((10, h - 10))
            if tl[0] > 180 and tl[1] < 80 and tl[2] < 80:
                return (w, h), 0
            if tr[1] > 180 and tr[0] < 80 and tr[2] < 80:
                return (w, h), 1
            if bl[2] > 180 and bl[0] < 80 and bl[1] < 80:
                return (w, h), 2
            return (w, h), 3

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        prompt_text = body["messages"][-1]["content"][1]["text"]
        host = request.url.host

        # Free prompt path
        if "自由测试提示词" in prompt_text:
            return _chat_ok(
                f"[{host}] {xss_payload}",
                prompt_tokens=88 if host == "node-a.local" else 92,
                completion_tokens=15,
            )

        # Parse requested targets for group-scoped batching parity (#73).
        first_line = prompt_text.splitlines()[0] if prompt_text else ""
        requested_targets: set[str] = (
            set(json.loads(first_line.removeprefix("Targets: ")))
            if first_line.startswith("Targets: ")
            else set()
        )

        # Classification endpoint path
        if host == "node-cls.local":
            cls_truth = {"挖掘机": True, "安全帽": False, "吊车": False}
            return _chat_ok(
                json.dumps(
                    {
                        name: cls_truth[name]
                        for name in cls_truth
                        if not requested_targets or name in requested_targets
                    },
                    ensure_ascii=False,
                )
            )

        def _filter_dets(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
            if not requested_targets:
                return items
            return [item for item in items if item["target"] in requested_targets]

        sent_size, tile_idx = _identify_tile(
            body["messages"][-1]["content"][0]["image_url"]["url"]
        )
        if sent_size == (400, 400):
            if host == "node-a.local":
                return _chat_ok(
                    json.dumps(
                        _filter_dets(
                            [
                                {
                                    "target": "挖掘机",
                                    "bbox": [100, 100, 300, 300],
                                    "confidence": 0.9,
                                },
                                # 4px x 4px on 400x400 -> TOO_SMALL -> FILTERED_ONLY:TOO_SMALL!
                                {"target": "安全帽", "bbox": [500, 500, 510, 510]},
                            ]
                        ),
                        ensure_ascii=False,
                    )
                )
            return _chat_ok(
                json.dumps(
                    _filter_dets(
                        [{"target": "挖掘机", "bbox": [120, 120, 320, 320], "confidence": 0.85}]
                    ),
                    ensure_ascii=False,
                )
            )

        # GRID_2X2 on 400x400 (tile size 217x217, overlap 0.15 -> tile 0 x=[0..217],
        # tile 1 x=[183..400]). Overlapping box at global x=[190, 217], y=[40, 100]:
        # - Tile 0: local x=[190, 217] -> touches right internal edge!
        # - Tile 1: local x=[7, 34] -> interior (not touching left edge)!
        if tile_idx == 0:
            return _chat_ok(
                json.dumps(
                    _filter_dets(
                        [
                            {"target": "挖掘机", "bbox": [876, 184, 1000, 461]},
                            {"target": "安全帽", "bbox": [0, 0, 990, 990]},
                        ]
                    ),
                    ensure_ascii=False,
                )
            )
        if tile_idx == 1:
            return _chat_ok(
                json.dumps(
                    _filter_dets([{"target": "挖掘机", "bbox": [32, 184, 157, 461]}]),
                    ensure_ascii=False,
                )
            )
        return _chat_ok("[]")

    limiter = EndpointLimiterPool()
    client_ai = OpenAIVisionClient(transport=httpx.MockTransport(handler))
    service = PlaygroundService(config, db, limiter=limiter, openai_client=client_ai)
    app = _make_test_app(config, db, service)

    try:
        with TestClient(app) as client:
            up = client.post(
                "/api/playground/upload",
                files={"file": ("drone.jpg", quad_jpeg, "image/jpeg")},
                headers=CSRF_HEADERS,
            )
            assert up.status_code == 200
            sid = up.json()["session_id"]

            # 1. M4-02 FREE_PROMPT multi-endpoint comparison + XSS text preserved raw.
            free_resp = client.post(
                "/api/playground/run",
                json={
                    "session_id": sid,
                    "endpoint_ids": ["ep_a", "ep_b"],
                    "mode": "FREE_PROMPT",
                    "prompt": "自由测试提示词：列出画面内容",
                },
                headers=CSRF_HEADERS,
            )
            assert free_resp.status_code == 200, free_resp.text
            free_data = free_resp.json()
            assert len(free_data["results"]) == 2
            assert free_data["results"][0]["endpoint_id"] == "ep_a"
            assert free_data["results"][1]["endpoint_id"] == "ep_b"
            assert xss_payload in free_data["results"][0]["frames"][0]["raw_text"]
            assert free_data["results"][0]["frames"][0]["finish_reason"] == "stop"
            assert free_data["results"][0]["prompt_tokens"] == 88
            assert free_data["results"][1]["prompt_tokens"] == 92

            # 2. M4-03 + M4-04 TARGET_SIMULATION FULL across 3 endpoints (2 DETECTION + 1 CLS)
            # combining DB target_ids + custom target words.
            sim_full = client.post(
                "/api/playground/run",
                json={
                    "session_id": sid,
                    "endpoint_ids": ["ep_a", "ep_b", "ep_cls"],
                    "mode": "TARGET_SIMULATION",
                    "target_ids": ["t_exc"],
                    "targets": ["安全帽", "吊车"],
                    "tile_mode": "FULL",
                },
                headers=CSRF_HEADERS,
            )
            assert sim_full.status_code == 200, sim_full.text
            sim_data = sim_full.json()
            ep_a_frame = sim_data["results"][0]["frames"][0]
            assert len(ep_a_frame["valid_detections"]) == 1
            assert len(ep_a_frame["filtered_detections"]) == 1
            assert ep_a_frame["filtered_detections"][0]["filtered_reason"] == "TOO_SMALL"

            j_by_name = {j["name"]: j for j in ep_a_frame["judgments"]}
            assert j_by_name["挖掘机"]["status"] == "PRESENT"
            assert j_by_name["吊车"]["status"] == "ABSENT"
            # C-08 parity: filtered-only target MUST be UNJUDGED (FILTERED_ONLY:TOO_SMALL).
            assert j_by_name["安全帽"]["status"] == "UNJUDGED"
            assert j_by_name["安全帽"]["reasons"] == ["FILTERED_ONLY:TOO_SMALL"]

            # Classification endpoint result
            ep_cls_frame = sim_data["results"][2]["frames"][0]
            cls_j = {j["name"]: j for j in ep_cls_frame["judgments"]}
            assert cls_j["挖掘机"]["status"] == "PRESENT"
            assert cls_j["安全帽"]["status"] == "ABSENT"
            assert cls_j["吊车"]["status"] == "ABSENT"

            # 3. M4-03 TARGET_SIMULATION GRID_2X2: FULL_TILE_BOX + cross-tile NMS!
            sim_grid = client.post(
                "/api/playground/run",
                json={
                    "session_id": sid,
                    "endpoint_ids": ["ep_a"],
                    "mode": "TARGET_SIMULATION",
                    "target_ids": ["t_exc"],
                    "targets": ["安全帽"],
                    "tile_mode": "GRID_2X2",
                    "tile_overlap": 0.15,
                },
                headers=CSRF_HEADERS,
            )
            assert sim_grid.status_code == 200, sim_grid.text
            grid_frame = sim_grid.json()["results"][0]["frames"][0]
            assert grid_frame["tile_count"] == 4
            # Cross-tile NMS: tile 1's non-edge-touching box wins over tile 0's edge-touching box!
            assert len(grid_frame["valid_detections"]) == 1
            assert len(grid_frame["suppressed_detections"]) == 1
            winner = grid_frame["valid_detections"][0]
            loser = grid_frame["suppressed_detections"][0]
            assert winner["touches_tile_edge"] is False
            assert loser["touches_tile_edge"] is True
            assert loser["suppressed_by"] == winner["detection_id"]
            # FULL_TILE_BOX guardrail + FILTERED_ONLY judgment
            assert len(grid_frame["filtered_detections"]) == 1
            assert grid_frame["filtered_detections"][0]["filtered_reason"] == "FULL_TILE_BOX"
            grid_j = {j["name"]: j for j in grid_frame["judgments"]}
            assert grid_j["安全帽"]["status"] == "UNJUDGED"
            assert grid_j["安全帽"]["reasons"] == ["FILTERED_ONLY:FULL_TILE_BOX"]

            # Limiter was actually used for Playground traffic.
            assert limiter.snapshot("ep_a").peak_in_flight >= 1
            assert limiter.snapshot("ep_a").in_flight_total == 0

            del_resp = client.delete(f"/api/playground/sessions/{sid}", headers=CSRF_HEADERS)
            assert del_resp.status_code == 200

        # C-16 ABSOLUTE ISOLATION: zero rows written to ANY of the 9 SQLite business tables!
        after_tables = _snapshot_all_tables(db)
        assert after_tables == before_tables
    finally:
        asyncio.run(client_ai.aclose())
        db.close()


@pytest.mark.asyncio
async def test_m4_04_multi_endpoint_runs_concurrently_and_api_key_fail_closed_no_leak(
    tmp_path: Path,
) -> None:
    config, db = _setup_db(tmp_path)
    _seed_endpoint(
        db,
        endpoint_id="ep_ok",
        name="OK-Node",
        base_url="http://ok.local/v1",
        config_version=2,
    )
    _seed_endpoint(
        db,
        endpoint_id="ep_ok_2",
        name="OK-Node-2",
        base_url="http://ok2.local/v1",
        config_version=1,
    )
    _seed_endpoint(
        db,
        endpoint_id="ep_bad_url",
        name="Bad-URL-Node",
        base_url="http://new-host.local/v1",
        config_version=1,
    )
    _seed_endpoint(
        db,
        endpoint_id="ep_bad_ver",
        name="Bad-Ver-Node",
        base_url="http://ver.local/v1",
        config_version=3,
    )

    secret_val = "sk-top-secret-do-not-leak-999"
    secrets_path = config.data_dir / "secrets.json"
    secrets_path.write_text(
        json.dumps(
            {
                "endpoints": {
                    "ep_ok": {
                        "api_key": secret_val,
                        "bound_base_url": "http://ok.local/v1/",
                        "config_version": 2,
                    },
                    "ep_bad_url": {
                        "api_key": "sk-old-key",
                        "bound_base_url": "http://old-host.local/v1",
                        "config_version": 1,
                    },
                    "ep_bad_ver": {
                        "api_key": "sk-stale-ver",
                        "bound_base_url": "http://ver.local/v1",
                        "config_version": 2,
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    secrets_path.chmod(0o600)

    both_in_flight = asyncio.Event()
    in_flight_hosts: set[str] = set()
    seen_auth_headers: dict[str, str | None] = {}
    called_hosts: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        host = str(request.url.host)
        called_hosts.append(host)
        seen_auth_headers[host] = request.headers.get("authorization")
        in_flight_hosts.add(host)
        if {"ok.local", "ok2.local"}.issubset(in_flight_hosts):
            both_in_flight.set()
        try:
            await asyncio.wait_for(both_in_flight.wait(), timeout=1.0)
        except asyncio.TimeoutError:
            pass
        # Echo the received Authorization header so we prove Playground scrubs the endpoint's
        # own API key even if an upstream error/response reflects it.
        echoed = request.headers.get("authorization") or "none"
        return _chat_ok(f"reply from {host} auth={echoed}")

    client_ai = OpenAIVisionClient(transport=httpx.MockTransport(handler))
    service = PlaygroundService(config, db, openai_client=client_ai)
    try:
        class _MemUpload:
            filename = "test.jpg"

            def __init__(self, data: bytes) -> None:
                self._buf = io.BytesIO(data)

            async def read(self, size: int = -1) -> bytes:
                return self._buf.read(size)

        uploaded = await service.upload_media(_MemUpload(_make_jpeg_bytes()))
        res = await service.run_inference(
            session_id=uploaded["session_id"],
            endpoint_ids=["ep_ok", "ep_ok_2", "ep_bad_url", "ep_bad_ver"],
            mode="FREE_PROMPT",
            prompt="hello",
        )
        assert both_in_flight.is_set(), "Endpoints should run concurrently via asyncio.gather"
        assert set(called_hosts) == {"ok.local", "ok2.local"}
        assert seen_auth_headers["ok.local"] == f"Bearer {secret_val}"
        assert seen_auth_headers["ok2.local"] is None

        by_id = {item["endpoint_id"]: item for item in res["results"]}
        assert by_id["ep_ok"]["ok"] is True
        assert by_id["ep_ok_2"]["ok"] is True
        assert by_id["ep_bad_url"]["ok"] is False
        assert by_id["ep_bad_url"]["error_code"] == "CREDENTIAL_MISMATCH"
        assert by_id["ep_bad_ver"]["ok"] is False
        assert by_id["ep_bad_ver"]["error_code"] == "CREDENTIAL_MISMATCH"

        # Secret must NEVER appear anywhere in the serialized response.
        serialized = json.dumps(res, ensure_ascii=False)
        assert secret_val not in serialized
        assert "sk-old-key" not in serialized
        assert "sk-stale-ver" not in serialized

        # Verify injectable api_key_resolver (e.g. SecretStore.get_bound_api_key) works cleanly.
        resolver_calls: list[tuple[str, str, int]] = []

        def custom_resolver(ep_id: str, base_url: str, cfg_ver: int) -> str | None:
            resolver_calls.append((ep_id, base_url, cfg_ver))
            return "sk-injected-resolver-key"

        injected_headers: list[str | None] = []

        def resolver_handler(request: httpx.Request) -> httpx.Response:
            injected_headers.append(request.headers.get("authorization"))
            return _chat_ok("ok")

        client_ai_inj = OpenAIVisionClient(transport=httpx.MockTransport(resolver_handler))
        service_inj = PlaygroundService(
            config, db, openai_client=client_ai_inj, api_key_resolver=custom_resolver
        )
        try:
            up_inj = await service_inj.upload_media(_MemUpload(_make_jpeg_bytes()))
            res_inj = await service_inj.run_inference(
                session_id=up_inj["session_id"],
                endpoint_ids=["ep_ok"],
                mode="FREE_PROMPT",
                prompt="hi",
            )
            assert res_inj["results"][0]["ok"] is True
            assert resolver_calls == [("ep_ok", "http://ok.local/v1", 2)]
            assert injected_headers == ["Bearer sk-injected-resolver-key"]
        finally:
            await service_inj.aclose()
            await client_ai_inj.aclose()
    finally:
        await service.aclose()
        await client_ai.aclose()
        db.close()


@pytest.mark.asyncio
async def test_m4_05_concurrent_delete_and_ttl_wait_for_active_ops(tmp_path: Path) -> None:
    config, db = _setup_db(tmp_path)
    _seed_endpoint(db, endpoint_id="ep1", name="Node-1")

    now_val = [1000.0]
    run_entered = asyncio.Event()
    release_run = asyncio.Event()

    async def slow_handler(request: httpx.Request) -> httpx.Response:
        del request
        run_entered.set()
        await release_run.wait()
        return _chat_ok("finished cleanly")

    client_ai = OpenAIVisionClient(transport=httpx.MockTransport(slow_handler))
    service = PlaygroundService(
        config,
        db,
        openai_client=client_ai,
        ttl_sec=60.0,
        monotonic_fn=lambda: now_val[0],
    )
    app = _make_test_app(config, db, service)

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            # --- Case A: Concurrent manual DELETE while /run is in-flight ---
            up1 = await client.post(
                "/api/playground/upload",
                files={"file": ("a.jpg", _make_jpeg_bytes(), "image/jpeg")},
                headers=CSRF_HEADERS,
            )
            assert up1.status_code == 200
            sid1 = up1.json()["session_id"]
            fname1 = up1.json()["frames"][0]["file_name"]
            sdir1 = config.playground_tmp_dir / sid1
            assert sdir1.is_dir()

            run_task = asyncio.create_task(
                client.post(
                    "/api/playground/run",
                    json={
                        "session_id": sid1,
                        "endpoint_ids": ["ep1"],
                        "mode": "FREE_PROMPT",
                        "prompt": "slow test",
                    },
                    headers=CSRF_HEADERS,
                )
            )
            await asyncio.wait_for(run_entered.wait(), timeout=2.0)

            del_task = asyncio.create_task(
                client.delete(f"/api/playground/sessions/{sid1}", headers=CSRF_HEADERS)
            )
            await asyncio.sleep(0.03)

            # DELETE must wait while active_ops > 0, keeping session dir intact.
            assert not del_task.done()
            assert sdir1.is_dir()

            # New /run and frame GET MUST be rejected immediately with 409 while deleting.
            r_new_run = await client.post(
                "/api/playground/run",
                json={
                    "session_id": sid1,
                    "endpoint_ids": ["ep1"],
                    "mode": "FREE_PROMPT",
                    "prompt": "blocked",
                },
                headers=CSRF_HEADERS,
            )
            assert r_new_run.status_code == 409

            r_new_frame = await client.get(f"/api/playground/sessions/{sid1}/frames/{fname1}")
            assert r_new_frame.status_code == 409

            # Release in-flight /run -> finishes 200, then DELETE finishes 200 and removes dir!
            release_run.set()
            run_resp, del_resp = await asyncio.gather(run_task, del_task)
            assert run_resp.status_code == 200
            assert run_resp.json()["results"][0]["frames"][0]["raw_text"] == "finished cleanly"
            assert del_resp.status_code == 200
            assert not sdir1.exists()

            # --- Case B: TTL expiration while /run is in-flight ---
            run_entered.clear()
            release_run.clear()
            up2 = await client.post(
                "/api/playground/upload",
                files={"file": ("b.jpg", _make_jpeg_bytes(), "image/jpeg")},
                headers=CSRF_HEADERS,
            )
            assert up2.status_code == 200
            sid2 = up2.json()["session_id"]
            sdir2 = config.playground_tmp_dir / sid2

            run_task2 = asyncio.create_task(
                client.post(
                    "/api/playground/run",
                    json={
                        "session_id": sid2,
                        "endpoint_ids": ["ep1"],
                        "mode": "FREE_PROMPT",
                        "prompt": "ttl test",
                    },
                    headers=CSRF_HEADERS,
                )
            )
            await asyncio.wait_for(run_entered.wait(), timeout=2.0)

            # Advance clock past TTL and trigger cleanup while /run is still active.
            now_val[0] += 120.0
            ttl_task = asyncio.create_task(service.cleanup_expired_sessions())
            await asyncio.sleep(0.03)
            assert not ttl_task.done()
            assert sdir2.is_dir()

            # New requests are blocked because TTL marked deleting=True.
            r_blocked = await client.post(
                "/api/playground/run",
                json={
                    "session_id": sid2,
                    "endpoint_ids": ["ep1"],
                    "mode": "FREE_PROMPT",
                    "prompt": "blocked",
                },
                headers=CSRF_HEADERS,
            )
            assert r_blocked.status_code in (404, 409)

            release_run.set()
            run_resp2, expired_ids = await asyncio.gather(run_task2, ttl_task)
            assert run_resp2.status_code == 200
            assert expired_ids == [sid2]
            assert not sdir2.exists()
    finally:
        await service.aclose()
        await client_ai.aclose()
        db.close()


def test_m4_05_frame_allowlist_blocks_cross_session_and_traversal(tmp_path: Path) -> None:
    config, db = _setup_db(tmp_path)
    service = PlaygroundService(config, db)
    app = _make_test_app(config, db, service)
    try:
        with TestClient(app) as client:
            up_a = client.post(
                "/api/playground/upload",
                files={"file": ("a.jpg", _make_jpeg_bytes((80, 80)), "image/jpeg")},
                headers=CSRF_HEADERS,
            )
            up_b = client.post(
                "/api/playground/upload",
                files={"file": ("b.jpg", _make_jpeg_bytes((90, 90)), "image/jpeg")},
                headers=CSRF_HEADERS,
            )
            sid_a = up_a.json()["session_id"]
            sid_b = up_b.json()["session_id"]

            # Create an unregistered stray file inside session A's dir.
            (config.playground_tmp_dir / sid_a / "unregistered.jpg").write_bytes(
                _make_jpeg_bytes((40, 40))
            )

            # Valid registered frame succeeds.
            assert (
                client.get(f"/api/playground/sessions/{sid_a}/frames/frame_000.jpg").status_code
                == 200
            )
            # Unregistered file inside session A's directory -> 404.
            assert (
                client.get(
                    f"/api/playground/sessions/{sid_a}/frames/unregistered.jpg"
                ).status_code
                == 404
            )
            # Cross-session traversal using .. -> 403/404.
            r_trav_encoded = client.get(
                f"/api/playground/sessions/{sid_a}/frames/..%2F{sid_b}%2Fframe_000.jpg"
            )
            assert r_trav_encoded.status_code in (403, 404)

            r_nested = client.get(
                f"/api/playground/sessions/{sid_a}/frames/{sid_b}/frame_000.jpg"
            )
            assert r_nested.status_code == 403

            # Direct get_frame_path also blocks traversal and unknown filenames.
            with pytest.raises(Exception):
                service.get_frame_path(sid_a, f"../{sid_b}/frame_000.jpg")
            with pytest.raises(Exception):
                service.get_frame_path(sid_a, "frame_999.jpg")
    finally:
        db.close()


@pytest.mark.asyncio
async def test_m4_05_quota_max_sessions_eviction_and_429_507_and_startup_recovery(
    tmp_path: Path,
) -> None:
    config, db = _setup_db(tmp_path)
    _seed_endpoint(db, endpoint_id="ep1", name="Node-1")

    img_bytes = _make_jpeg_bytes((120, 120))
    now_val = [100.0]

    def tick() -> float:
        now_val[0] += 1.0
        return now_val[0]

    # --- Part 1: max_sessions eviction + 429 when all sessions busy ---
    run_entered = asyncio.Event()
    release_run = asyncio.Event()
    in_flight_count = 0

    async def busy_handler(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight_count
        del request
        in_flight_count += 1
        if in_flight_count >= 2:
            run_entered.set()
        await release_run.wait()
        return _chat_ok("ok")

    client_ai = OpenAIVisionClient(transport=httpx.MockTransport(busy_handler))
    service_sess = PlaygroundService(
        config,
        db,
        openai_client=client_ai,
        max_sessions=2,
        monotonic_fn=tick,
    )
    app_sess = _make_test_app(config, db, service_sess)

    try:
        transport = httpx.ASGITransport(app=app_sess)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            s1 = (
                await client.post(
                    "/api/playground/upload",
                    files={"file": ("1.jpg", img_bytes, "image/jpeg")},
                    headers=CSRF_HEADERS,
                )
            ).json()["session_id"]
            s2 = (
                await client.post(
                    "/api/playground/upload",
                    files={"file": ("2.jpg", img_bytes, "image/jpeg")},
                    headers=CSRF_HEADERS,
                )
            ).json()["session_id"]

            # Uploading a 3rd while s1 & s2 are idle evicts oldest idle (s1).
            s3 = (
                await client.post(
                    "/api/playground/upload",
                    files={"file": ("3.jpg", img_bytes, "image/jpeg")},
                    headers=CSRF_HEADERS,
                )
            ).json()["session_id"]
            assert not (config.playground_tmp_dir / s1).exists()
            assert (config.playground_tmp_dir / s2).is_dir()
            assert (config.playground_tmp_dir / s3).is_dir()

            # Make BOTH s2 and s3 busy -> 4th upload MUST fail with 429!
            t2 = asyncio.create_task(
                client.post(
                    "/api/playground/run",
                    json={
                        "session_id": s2,
                        "endpoint_ids": ["ep1"],
                        "mode": "FREE_PROMPT",
                        "prompt": "hold",
                    },
                    headers=CSRF_HEADERS,
                )
            )
            t3 = asyncio.create_task(
                client.post(
                    "/api/playground/run",
                    json={
                        "session_id": s3,
                        "endpoint_ids": ["ep1"],
                        "mode": "FREE_PROMPT",
                        "prompt": "hold",
                    },
                    headers=CSRF_HEADERS,
                )
            )
            await asyncio.wait_for(run_entered.wait(), timeout=2.0)

            r_429 = await client.post(
                "/api/playground/upload",
                files={"file": ("4.jpg", img_bytes, "image/jpeg")},
                headers=CSRF_HEADERS,
            )
            assert r_429.status_code == 429

            release_run.set()
            assert (await t2).status_code == 200
            assert (await t3).status_code == 200

        # --- Part 2: storage quota eviction + 507 when all sessions busy ---
        service_sess.clear_tmp_dir()
        single_size = len(img_bytes)
        in_flight_q = asyncio.Event()
        release_q = asyncio.Event()

        async def busy_one(request: httpx.Request) -> httpx.Response:
            del request
            in_flight_q.set()
            await release_q.wait()
            return _chat_ok("ok")

        client_ai2 = OpenAIVisionClient(transport=httpx.MockTransport(busy_one))
        # Allow enough space for ~1.5x one upload so 2nd upload forces eviction or 507.
        service_quota = PlaygroundService(
            config,
            db,
            openai_client=client_ai2,
            max_sessions=5,
            max_storage_bytes=int(single_size * 1.5),
            monotonic_fn=tick,
        )
        app_quota = _make_test_app(config, db, service_quota)
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app_quota), base_url="http://testserver"
            ) as client:
                q1 = (
                    await client.post(
                        "/api/playground/upload",
                        files={"file": ("q1.jpg", img_bytes, "image/jpeg")},
                        headers=CSRF_HEADERS,
                    )
                ).json()["session_id"]
                assert (config.playground_tmp_dir / q1).is_dir()

                # Idle q1 is evicted when q2 arrives and needs storage quota.
                q2 = (
                    await client.post(
                        "/api/playground/upload",
                        files={"file": ("q2.jpg", img_bytes, "image/jpeg")},
                        headers=CSRF_HEADERS,
                    )
                ).json()["session_id"]
                assert not (config.playground_tmp_dir / q1).exists()
                assert (config.playground_tmp_dir / q2).is_dir()

                # Make q2 busy -> q3 cannot evict q2 -> 507 storage quota exceeded!
                tq2 = asyncio.create_task(
                    client.post(
                        "/api/playground/run",
                        json={
                            "session_id": q2,
                            "endpoint_ids": ["ep1"],
                            "mode": "FREE_PROMPT",
                            "prompt": "hold",
                        },
                        headers=CSRF_HEADERS,
                    )
                )
                await asyncio.wait_for(in_flight_q.wait(), timeout=2.0)

                r_507 = await client.post(
                    "/api/playground/upload",
                    files={"file": ("q3.jpg", img_bytes, "image/jpeg")},
                    headers=CSRF_HEADERS,
                )
                assert r_507.status_code == 507
                # Only q2 remains in playground_tmp/ (no partial q3 directory left behind).
                assert [p.name for p in config.playground_tmp_dir.iterdir()] == [q2]

                release_q.set()
                assert (await tq2).status_code == 200

            # --- Part 3: Startup recovery clears playground_tmp/ completely ---
            assert list(config.playground_tmp_dir.iterdir()) != []
            recover_startup(config, db)
            assert list(config.playground_tmp_dir.iterdir()) == []
        finally:
            await service_quota.aclose()
            await client_ai2.aclose()
    finally:
        await service_sess.aclose()
        await client_ai.aclose()
        db.close()


def test_playground_frontend_js_has_no_innerhtml_and_exports_mount() -> None:
    js_path = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "frame_labeler"
        / "web"
        / "js"
        / "pages"
        / "playground.js"
    )
    source = js_path.read_text(encoding="utf-8")
    assert "export function mount(" in source
    assert "../components/bbox_viewer.js" in source
    assert "textContent" in source
    # Zero HTML-injection sinks allowed anywhere in playground.js.
    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
        assert forbidden not in source
    assert TrafficClass.PLAYGROUND == "PLAYGROUND"
