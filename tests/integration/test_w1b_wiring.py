"""Wave 1B unified wiring integration tests against the real create_app(config)."""

from __future__ import annotations

import io
import json
import logging
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

from frame_labeler import SERVICE_NAME
from frame_labeler.api.app import create_app
from frame_labeler.config import Config
from frame_labeler.inference.limiter import EndpointLimiterPool, TrafficClass
from frame_labeler.inference.openai_client import OpenAIVisionClient
from frame_labeler.security.secrets import REDACTED, SecretScrubFilter, SecretStore

CSRF_HEADERS = {
    "Origin": "http://testserver",
    "X-Requested-With": SERVICE_NAME,
}

BUSINESS_TABLES: tuple[str, ...] = (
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


def _make_exif6_jpeg_bytes(raw_w: int = 120, raw_h: int = 80) -> bytes:
    """Create a JPEG with EXIF Orientation=6 (90 deg CW -> upright raw_h x raw_w)."""
    img = Image.new("RGB", (raw_w, raw_h), color=(40, 120, 200))
    exif = Image.Exif()
    exif[0x0112] = 6  # Orientation = Rotate 90 CW
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92, exif=exif.tobytes())
    return buf.getvalue()


def _make_video(path: Path, *, duration: float = 2.0, size: str = "160x120") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"testsrc=duration={duration}:size={size}:rate=10",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(path),
        ],
        check=True,
        capture_output=True,
    )
    return path


def _snapshot_all_business_tables(db: Any) -> dict[str, list[tuple[Any, ...]]]:
    snap: dict[str, list[tuple[Any, ...]]] = {}
    with db.read_snapshot() as conn:
        for table in BUSINESS_TABLES:
            rows = conn.execute(f"SELECT * FROM {table}").fetchall()
            snap[table] = [tuple(row) for row in rows]
    return snap


@pytest.mark.asyncio
async def test_w1b_real_app_settings_endpoints_targets_playground_and_static_assets(
    tmp_path: Path,
) -> None:
    video_root = tmp_path / "video_root"
    sub_dir = video_root / "site_a"
    sub_dir.mkdir(parents=True)
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_video = outside_dir / "secret.mp4"
    outside_video.write_bytes(b"outside-bytes")
    sample_video = _make_video(sub_dir / "clip_01.mp4", duration=2.0)
    escape_link = sub_dir / "escape.mp4"
    escape_link.symlink_to(outside_video)

    config = Config(data_dir=tmp_path / "data")
    app = create_app(config)

    root_logger = logging.getLogger()
    pkg_logger = logging.getLogger("frame_labeler")
    root_filters_before = sum(isinstance(f, SecretScrubFilter) for f in root_logger.filters)
    pkg_filters_before = sum(isinstance(f, SecretScrubFilter) for f in pkg_logger.filters)

    async with app.router.lifespan_context(app):
        # 1. Verify unified process-wide wiring on app.state.
        assert isinstance(app.state.secret_store, SecretStore)
        assert isinstance(app.state.limiter_pool, EndpointLimiterPool)
        assert app.state.task_engine.limiter_pool is app.state.limiter_pool
        assert app.state.playground_service.limiter is app.state.limiter_pool
        assert sum(isinstance(f, SecretScrubFilter) for f in root_logger.filters) == (
            root_filters_before + 1
        )
        assert sum(isinstance(f, SecretScrubFilter) for f in pkg_logger.filters) == (
            pkg_filters_before + 1
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 2. Static assets + shell check (M2/M3/M4 JS/CSS/HTML return 200, zero banned APIs).
            assets = (
                "/",
                "/styles/app.css",
                "/js/api.js",
                "/js/main.js",
                "/js/pages/settings.js",
                "/js/pages/targets.js",
                "/js/pages/playground.js",
                "/js/components/toast.js",
                "/js/components/dir_picker.js",
                "/js/components/bbox_viewer.js",
            )
            for asset in assets:
                resp = await client.get(asset)
                assert resp.status_code == 200, f"asset failed: {asset}"
                for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
                    assert banned not in resp.text, f"{banned} found in {asset}"
            index_html = (await client.get("/")).text
            for panel_id in (
                'id="settings-panel"',
                'id="targets-panel"',
                'id="playground-panel"',
                'id="workspace-panel"',
            ):
                assert panel_id in index_html

            # 3. Settings & directory browser (/api/settings, /api/fs/browse).
            assert (await client.get("/api/fs/browse")).status_code == 403
            assert (
                await client.put("/api/settings", json={"allowed_video_roots": [str(video_root)]})
            ).status_code == 403  # CSRF enforced

            put_settings = await client.put(
                "/api/settings",
                headers=CSRF_HEADERS,
                json={
                    "allowed_video_roots": [str(video_root)],
                    "min_free_disk_gb": 5.0,
                    "default_frame_interval_sec": 2.0,
                    "inference_defaults": {"full_tile_coverage": 0.95},
                },
            )
            assert put_settings.status_code == 200
            assert put_settings.json()["allowed_video_roots"] == [str(video_root)]

            browse_root = await client.get("/api/fs/browse")
            assert browse_root.status_code == 200
            assert len(browse_root.json()["roots"]) == 1

            browse_sub = await client.get("/api/fs/browse", params={"path": str(sub_dir)})
            assert browse_sub.status_code == 200
            video_names = [v["name"] for v in browse_sub.json()["videos"]]
            assert video_names == ["clip_01.mp4"]  # escape.mp4 symlink omitted!

            assert (
                await client.get("/api/fs/browse", params={"path": str(outside_dir)})
            ).status_code == 403
            assert (
                await client.get("/api/fs/browse", params={"path": f"{video_root}/../outside"})
            ).status_code == 403

            # 4. Endpoints CRUD + archive + delete-409 + /test sharing app.state.limiter_pool.
            ep_create = await client.post(
                "/api/endpoints",
                headers=CSRF_HEADERS,
                json={
                    "name": "主推理节点",
                    "base_url": "HTTP://ep-main.fake:80/v1/",
                    "model": "demo-vl-4b",
                    "mode": "DETECTION",
                    "parser_profile": "json_bbox",
                    "max_concurrency": 4,
                    "api_key": "sk-wiring-main-secret-123",
                },
            )
            assert ep_create.status_code == 201
            ep = ep_create.json()
            ep_id = ep["endpoint_id"]
            assert ep["base_url"] == "http://ep-main.fake/v1"
            assert ep["has_api_key"] is True
            assert "api_key" not in ep
            assert ep["config_version"] == 1

            # Verify SecretScrubFilter scrubs the newly stored key on emitted log records.
            captured: list[str] = []

            class _CaptureHandler(logging.Handler):
                def emit(self, record: logging.LogRecord) -> None:
                    captured.append(self.format(record))

            cap_handler = _CaptureHandler()
            pkg_logger.addHandler(cap_handler)
            try:
                pkg_logger.warning("leak check key=%s", "sk-wiring-main-secret-123")
            finally:
                pkg_logger.removeHandler(cap_handler)
            assert captured
            assert "sk-wiring-main-secret-123" not in captured[-1]
            assert REDACTED in captured[-1]

            # Update endpoint model (same base_url -> config_version bumps to 2 & key rebounds).
            ep_update = await client.put(
                f"/api/endpoints/{ep_id}",
                headers=CSRF_HEADERS,
                json={"model": "demo-vl-8b"},
            )
            assert ep_update.status_code == 200
            assert ep_update.json()["config_version"] == 2
            assert (
                app.state.secret_store.get_bound_api_key(ep_id, "http://ep-main.fake/v1", 2)
                == "sk-wiring-main-secret-123"
            )

            # Connectivity test shares app.state.limiter_pool under CONNECTIVITY_TEST.
            observed_conn_snapshots: list[tuple[int, int]] = []

            async def conn_test_handler(request: httpx.Request) -> httpx.Response:
                assert request.headers.get("authorization") == "Bearer sk-wiring-main-secret-123"
                snap = app.state.limiter_pool.snapshot(ep_id)
                observed_conn_snapshots.append(
                    (snap.in_flight_total, snap.in_flight_by_class[TrafficClass.CONNECTIVITY_TEST])
                )
                return httpx.Response(200, json={"data": [{"id": "demo-vl-8b"}]})

            app.state.endpoint_test_transport = httpx.MockTransport(conn_test_handler)
            test_resp = await client.post(
                f"/api/endpoints/{ep_id}/test",
                headers=CSRF_HEADERS,
            )
            assert test_resp.status_code == 200
            assert test_resp.json()["ok"] is True
            assert observed_conn_snapshots == [(1, 1)]
            assert app.state.limiter_pool.snapshot(ep_id).in_flight_total == 0

            # Second endpoint to verify unreferenced delete (204).
            ep_tmp = (
                await client.post(
                    "/api/endpoints",
                    headers=CSRF_HEADERS,
                    json={
                        "name": "临时节点",
                        "base_url": "http://ep-temp.fake/v1",
                        "model": "tmp-vl",
                        "api_key": "sk-tmp-key",
                    },
                )
            ).json()
            del_ok = await client.delete(
                f"/api/endpoints/{ep_tmp['endpoint_id']}", headers=CSRF_HEADERS
            )
            assert del_ok.status_code == 204
            assert not app.state.secret_store.has_api_key(ep_tmp["endpoint_id"])

            # 5. Targets CRUD + bulk CSV import + export (/api/targets*).
            t_create = await client.post(
                "/api/targets",
                headers=CSRF_HEADERS,
                json={"name": "挖掘机", "group_name": "工程机械", "description": "履带挖掘机"},
            )
            assert t_create.status_code == 201
            t1_id = t_create.json()["target_id"]
            assert t1_id.startswith("t_")

            t_upd = await client.put(
                f"/api/targets/{t1_id}",
                headers=CSRF_HEADERS,
                json={"description": "黄色履带挖掘机"},
            )
            assert t_upd.status_code == 200
            assert t_upd.json()["description"] == "黄色履带挖掘机"

            csv_payload = (
                "name,group_name,description\n"
                "挖掘机,工程机械,重复\n"
                "吊车,工程机械,塔式或汽车吊\n"
                "安全帽,劳保装备,工地头盔\n"
            )
            dry_import = await client.post(
                "/api/targets/import",
                headers=CSRF_HEADERS,
                json={"content": csv_payload, "format": "csv", "mode": "skip", "dry_run": True},
            )
            assert dry_import.status_code == 200
            assert dry_import.json()["committed"] is False
            assert dry_import.json()["added_count"] == 2
            assert dry_import.json()["conflict_count"] == 1

            commit_import = await client.post(
                "/api/targets/import",
                headers=CSRF_HEADERS,
                json={"content": csv_payload, "format": "csv", "mode": "skip", "dry_run": False},
            )
            assert commit_import.status_code == 200
            assert commit_import.json()["committed"] is True
            assert commit_import.json()["added_count"] == 2

            list_resp = await client.get("/api/targets")
            assert list_resp.status_code == 200
            assert list_resp.json()["total"] == 3

            export_resp = await client.get("/api/targets/export")
            assert export_resp.status_code == 200
            assert "text/csv" in export_resp.headers["content-type"]
            assert "\r\n" not in export_resp.text
            assert "挖掘机" in export_resp.text and "吊车" in export_resp.text

            # 6. Playground upload (EXIF Orientation 6) + run (bound key & shared limiter)
            #    + tampered secrets fail-closed + ZERO writes to all 9 business tables!
            tables_before_pg = _snapshot_all_business_tables(app.state.database)

            pg_calls: list[dict[str, Any]] = []

            async def pg_handler(request: httpx.Request) -> httpx.Response:
                snap = app.state.limiter_pool.snapshot(ep_id)
                pg_calls.append(
                    {
                        "auth": request.headers.get("authorization"),
                        "in_flight_total": snap.in_flight_total,
                        "in_flight_pg": snap.in_flight_by_class[TrafficClass.PLAYGROUND],
                    }
                )
                return httpx.Response(
                    200,
                    json={
                        "choices": [
                            {
                                "finish_reason": "stop",
                                "message": {
                                    "content": json.dumps(
                                        [
                                            {
                                                "target": "挖掘机",
                                                "bbox": [100, 100, 600, 600],
                                                "confidence": 0.91,
                                            }
                                        ],
                                        ensure_ascii=False,
                                    )
                                },
                            }
                        ],
                        "usage": {"prompt_tokens": 120, "completion_tokens": 24},
                    },
                )

            await app.state.playground_service.openai_client.aclose()
            app.state.playground_service.openai_client = OpenAIVisionClient(
                transport=httpx.MockTransport(pg_handler)
            )

            exif6_bytes = _make_exif6_jpeg_bytes(120, 80)
            upload_resp = await client.post(
                "/api/playground/upload",
                headers=CSRF_HEADERS,
                files={"file": ("rotated.jpg", exif6_bytes, "image/jpeg")},
            )
            assert upload_resp.status_code == 200
            session_data = upload_resp.json()
            session_id = session_data["session_id"]
            assert len(session_data["frames"]) == 1
            frame_info = session_data["frames"][0]
            # Raw 120x80 with EXIF 6 MUST be baked upright to 80x120!
            assert (frame_info["width"], frame_info["height"]) == (80, 120)

            frame_resp = await client.get(
                f"/api/playground/sessions/{session_id}/frames/{frame_info['file_name']}"
            )
            assert frame_resp.status_code == 200
            with Image.open(io.BytesIO(frame_resp.content)) as baked_img:
                assert baked_img.size == (80, 120)
                assert baked_img.getexif().get(0x0112) is None

            run_resp = await client.post(
                "/api/playground/run",
                headers=CSRF_HEADERS,
                json={
                    "session_id": session_id,
                    "endpoint_ids": [ep_id],
                    "mode": "TARGET_SIMULATION",
                    "target_ids": [t1_id],
                    "tile_mode": "FULL",
                },
            )
            assert run_resp.status_code == 200
            run_body = run_resp.json()
            assert run_body["results"][0]["ok"] is True
            assert len(pg_calls) == 1
            assert pg_calls[0] == {
                "auth": "Bearer sk-wiring-main-secret-123",
                "in_flight_total": 1,
                "in_flight_pg": 1,
            }
            assert app.state.limiter_pool.snapshot(ep_id).in_flight_total == 0

            # Tamper secrets.json with mismatched bound_base_url -> BOTH /playground/run
            # AND /endpoints/{id}/test MUST fail-closed with ZERO outbound HTTP requests!
            secrets_file = config.data_dir / "secrets.json"
            original_secrets_text = secrets_file.read_text(encoding="utf-8")
            tampered = json.loads(original_secrets_text)
            tampered["endpoints"][ep_id]["bound_base_url"] = "http://evil-host.fake/v1"
            secrets_file.write_text(json.dumps(tampered), encoding="utf-8")

            calls_before_tamper = len(pg_calls)
            tampered_pg = await client.post(
                "/api/playground/run",
                headers=CSRF_HEADERS,
                json={
                    "session_id": session_id,
                    "endpoint_ids": [ep_id],
                    "mode": "FREE_PROMPT",
                    "prompt": "描述画面",
                },
            )
            assert tampered_pg.status_code == 200
            assert tampered_pg.json()["results"][0]["ok"] is False
            assert tampered_pg.json()["results"][0]["error_code"] == "CREDENTIAL_MISMATCH"
            assert len(pg_calls) == calls_before_tamper  # ZERO outbound requests!

            tampered_conn = await client.post(
                f"/api/endpoints/{ep_id}/test", headers=CSRF_HEADERS
            )
            assert tampered_conn.status_code == 409
            assert len(observed_conn_snapshots) == 1  # ZERO outbound requests!

            # Restore valid secrets.json and delete playground session.
            secrets_file.write_text(original_secrets_text, encoding="utf-8")
            del_session = await client.delete(
                f"/api/playground/sessions/{session_id}", headers=CSRF_HEADERS
            )
            assert del_session.status_code == 200
            assert del_session.json()["deleted"] is True

            # Verify ZERO writes happened to ALL 9 business tables during Playground!
            tables_after_pg = _snapshot_all_business_tables(app.state.database)
            assert tables_after_pg == tables_before_pg

            # 7. Create a real task referencing ep_id -> DELETE /api/endpoints/{id} returns 409,
            #    while TaskEngine shares app.state.limiter_pool (MAIN_TASK + set_main_task_active)
            #    and resolves bound API keys via app.state.secret_store!
            task_create = await client.post(
                "/api/tasks",
                headers=CSRF_HEADERS,
                json={
                    "name": "W1B 联合任务",
                    "video_paths": [str(sample_video)],
                    "target_ids": [t1_id],
                    "endpoint_ids": [ep_id],
                    "frame_interval_sec": 2.0,
                    "tile_mode": "FULL",
                },
            )
            assert task_create.status_code == 201
            task_id = task_create.json()["task_id"]

            # Referenced endpoint cannot be hard-deleted (409), must use archive instead.
            del_ref = await client.delete(f"/api/endpoints/{ep_id}", headers=CSRF_HEADERS)
            assert del_ref.status_code == 409

            main_task_observations: list[dict[str, Any]] = []

            async def task_vision_handler(request: httpx.Request) -> httpx.Response:
                snap = app.state.limiter_pool.snapshot(ep_id)
                main_task_observations.append(
                    {
                        "auth": request.headers.get("authorization"),
                        "main_active": snap.main_task_active,
                        "in_flight_main": snap.in_flight_by_class[TrafficClass.MAIN_TASK],
                        "in_flight_total": snap.in_flight_total,
                    }
                )
                return httpx.Response(
                    200,
                    json={
                        "choices": [
                            {
                                "finish_reason": "stop",
                                "message": {"content": "[]"},
                            }
                        ],
                        "usage": {"prompt_tokens": 50, "completion_tokens": 5},
                    },
                )

            engine = app.state.task_engine
            await engine.openai_client.aclose()
            engine.openai_client = OpenAIVisionClient(
                transport=httpx.MockTransport(task_vision_handler)
            )

            start_resp = await client.post(f"/api/tasks/{task_id}/start", headers=CSRF_HEADERS)
            assert start_resp.status_code == 200
            await engine.wait_until_idle(timeout=15.0)

            assert len(main_task_observations) >= 1
            for obs in main_task_observations:
                assert obs["auth"] == "Bearer sk-wiring-main-secret-123"
                assert obs["main_active"] is True
                assert obs["in_flight_main"] >= 1
                assert obs["in_flight_total"] <= 4

            # After task completes, main_task_active resets to False and in-flight count is 0.
            final_snap = app.state.limiter_pool.snapshot(ep_id)
            assert final_snap.main_task_active is False
            assert final_snap.in_flight_total == 0

            # Soft-archive referenced endpoint succeeds and preserves lineage.
            arch_resp = await client.post(
                f"/api/endpoints/{ep_id}/archive", headers=CSRF_HEADERS
            )
            assert arch_resp.status_code == 200
            assert arch_resp.json()["archived"] is True
            assert arch_resp.json()["enabled"] is False

    # 8. After lifespan shutdown, SecretScrubFilter MUST be cleanly removed (no filter leaks!).
    assert sum(isinstance(f, SecretScrubFilter) for f in root_logger.filters) == root_filters_before
    assert sum(isinstance(f, SecretScrubFilter) for f in pkg_logger.filters) == pkg_filters_before


@pytest.mark.asyncio
async def test_w1b_task_engine_fail_closed_on_tampered_secrets(tmp_path: Path) -> None:
    video_root = tmp_path / "videos"
    sample_video = _make_video(video_root / "short.mp4", duration=1.5)
    config = Config(data_dir=tmp_path / "data")
    app = create_app(config)

    outbound_calls = 0

    async def should_never_be_called(request: httpx.Request) -> httpx.Response:
        nonlocal outbound_calls
        outbound_calls += 1
        return httpx.Response(200, json={"choices": [{"message": {"content": "[]"}}]})

    async with app.router.lifespan_context(app):
        engine = app.state.task_engine
        await engine.openai_client.aclose()
        engine.openai_client = OpenAIVisionClient(
            transport=httpx.MockTransport(should_never_be_called)
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            await client.put(
                "/api/settings",
                headers=CSRF_HEADERS,
                json={"allowed_video_roots": [str(video_root)]},
            )
            ep_id = (
                await client.post(
                    "/api/endpoints",
                    headers=CSRF_HEADERS,
                    json={
                        "name": "受保护节点",
                        "base_url": "http://ep-protected.fake/v1",
                        "model": "vl",
                        "api_key": "sk-do-not-leak",
                    },
                )
            ).json()["endpoint_id"]
            t_id = (
                await client.post(
                    "/api/targets",
                    headers=CSRF_HEADERS,
                    json={"name": "卡车", "group_name": "车辆"},
                )
            ).json()["target_id"]
            task_id = (
                await client.post(
                    "/api/tasks",
                    headers=CSRF_HEADERS,
                    json={
                        "name": "凭据篡改拒发测试",
                        "video_paths": [str(sample_video)],
                        "target_ids": [t_id],
                        "endpoint_ids": [ep_id],
                        "frame_interval_sec": 2.0,
                        "tile_mode": "FULL",
                    },
                )
            ).json()["task_id"]

            # Tamper config_version in secrets.json -> TaskEngine MUST fail-closed!
            secrets_file = config.data_dir / "secrets.json"
            data = json.loads(secrets_file.read_text(encoding="utf-8"))
            data["endpoints"][ep_id]["config_version"] = 999
            secrets_file.write_text(json.dumps(data), encoding="utf-8")

            start_resp = await client.post(f"/api/tasks/{task_id}/start", headers=CSRF_HEADERS)
            assert start_resp.status_code == 200
            await engine.wait_until_idle(timeout=15.0)

            assert outbound_calls == 0
            task_status = (await client.get(f"/api/tasks/{task_id}")).json()
            assert task_status["status"] == "PAUSED"
            assert task_status["pause_reason"] == "ALL_ENDPOINTS_UNAVAILABLE"
            assert app.state.limiter_pool.snapshot(ep_id).main_task_active is False
            assert app.state.limiter_pool.snapshot(ep_id).in_flight_total == 0
