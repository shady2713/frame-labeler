"""Unit & API tests for C-11, M2-03, M2-04: endpoint CRUD, crash-safe secrets, archive, probe."""

from __future__ import annotations

import json
import re
import socket
import stat
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from frame_labeler import SERVICE_NAME
from frame_labeler.api.app import create_app
from frame_labeler.api.routes import endpoints as endpoints_routes
from frame_labeler.api.routes import settings as settings_routes
from frame_labeler.config import Config, utc_now
from frame_labeler.scheduler.dispatcher import BatchDispatcher
from frame_labeler.security.secrets import SecretBindingError, SecretStore

CSRF_HEADERS = {"Origin": "http://testserver", "X-Requested-With": SERVICE_NAME}
WORKTREE_ROOT = Path(__file__).resolve().parents[2]


def _build_m2_app(config: Config) -> FastAPI:
    app = create_app(config)
    static_mount = app.router.routes.pop()
    app.include_router(settings_routes.router)
    app.include_router(endpoints_routes.router)
    app.router.routes.append(static_mount)
    return app


def _seed_target_and_video(app: FastAPI, video_root: Path) -> tuple[str, Path]:
    video_root.mkdir(parents=True, exist_ok=True)
    video_file = video_root / "sample.mp4"
    video_file.write_bytes(b"fake-mp4-bytes")
    now = utc_now()
    with app.state.database.write_tx() as conn:
        conn.execute(
            """
            INSERT INTO targets (target_id, name, group_name, description, archived,
                                 created_at, updated_at)
            VALUES ('t_01', '挖掘机', '工程机械', 'excavator', 0, ?, ?)
            """,
            (now, now),
        )
        conn.execute(
            """
            UPDATE settings SET value_json = ?, updated_at = ?
            WHERE key = 'allowed_video_roots'
            """,
            (json.dumps([str(video_root)]), now),
        )
    return "t_01", video_file


def test_m2_03_endpoint_crud_secret_hygiene_and_rollback(tmp_path: Path, monkeypatch) -> None:
    config = Config(data_dir=tmp_path / "data")
    app = _build_m2_app(config)

    with TestClient(app) as client:
        # CSRF required on mutating calls.
        assert (
            client.post(
                "/api/endpoints",
                json={
                    "name": "node-a",
                    "base_url": "http://127.0.0.1:8000/v1",
                    "model": "demo",
                },
            ).status_code
            == 403
        )

        # Create endpoint with API key; verify canonical URL, config_version=1, no key echo.
        create_resp = client.post(
            "/api/endpoints",
            headers=CSRF_HEADERS,
            json={
                "name": "5090D2-WeVisOne-01",
                "base_url": "HTTP://192.168.1.50:8000/v1/",
                "model": "tencent/WeVisOne-VL-4B",
                "mode": "DETECTION",
                "parser_profile": "wevisone_token",
                "max_concurrency": 6,
                "timeout_sec": 90,
                "max_image_edge": 1280,
                "api_key": "sk-top-secret-01",
            },
        )
        assert create_resp.status_code == 201
        ep = create_resp.json()
        ep_id = ep["endpoint_id"]
        assert ep["base_url"] == "http://192.168.1.50:8000/v1"
        assert ep["config_version"] == 1
        assert ep["has_api_key"] is True
        assert ep["archived"] is False
        assert ep["enabled"] is True
        assert "api_key" not in ep
        assert "sk-top-secret-01" not in json.dumps(ep)

        # Secrets file has 0600 permissions; SQLite has zero plaintext secret.
        secrets_path = config.data_dir / "secrets.json"
        assert stat.S_IMODE(secrets_path.stat().st_mode) == 0o600
        with app.state.database.read_snapshot() as conn:
            row_text = json.dumps(
                dict(
                    conn.execute(
                        "SELECT * FROM endpoints WHERE endpoint_id = ?", (ep_id,)
                    ).fetchone()
                )
            )
            assert "sk-top-secret-01" not in row_text

        # Duplicate name -> 409 CONFLICT.
        dup_resp = client.post(
            "/api/endpoints",
            headers=CSRF_HEADERS,
            json={
                "name": "5090D2-WeVisOne-01",
                "base_url": "http://192.168.1.51:8000/v1",
                "model": "demo",
            },
        )
        assert dup_resp.status_code == 409
        assert dup_resp.json()["error_code"] == "CONFLICT"

        # Mode / parser_profile mismatch -> 422.
        bad_pair = client.post(
            "/api/endpoints",
            headers=CSRF_HEADERS,
            json={
                "name": "bad-pair",
                "base_url": "http://192.168.1.51:8000/v1",
                "model": "demo",
                "mode": "DETECTION",
                "parser_profile": "json_cls",
            },
        )
        assert bad_pair.status_code == 422

        # Rollback DB insert if secrets.json write fails during POST.
        store = app.state.secret_store

        def boom_set(*args, **kwargs):
            raise OSError("simulated secrets write failure")

        monkeypatch.setattr(store, "set_api_key", boom_set)
        failed_create = client.post(
            "/api/endpoints",
            headers=CSRF_HEADERS,
            json={
                "name": "rollback-node",
                "base_url": "http://192.168.1.52:8000/v1",
                "model": "demo",
                "api_key": "sk-will-fail",
            },
        )
        assert failed_create.status_code == 500
        names = [item["name"] for item in client.get("/api/endpoints").json()["items"]]
        assert "rollback-node" not in names


def test_c11_part1_cross_mode_rejection_via_tasks_api(tmp_path: Path) -> None:
    config = Config(data_dir=tmp_path / "data")
    app = _build_m2_app(config)

    with TestClient(app) as client:
        target_id, video_file = _seed_target_and_video(app, tmp_path / "videos")

        det_ep = client.post(
            "/api/endpoints",
            headers=CSRF_HEADERS,
            json={
                "name": "det-node",
                "base_url": "http://127.0.0.1:8001/v1",
                "model": "vl-det",
                "mode": "DETECTION",
                "parser_profile": "json_bbox",
            },
        ).json()
        cls_ep = client.post(
            "/api/endpoints",
            headers=CSRF_HEADERS,
            json={
                "name": "cls-node",
                "base_url": "http://127.0.0.1:8002/v1",
                "model": "vl-cls",
                "mode": "CLASSIFICATION",
                "parser_profile": "json_cls",
            },
        ).json()

        for allow_mixed in (False, True):
            resp = client.post(
                "/api/tasks",
                headers=CSRF_HEADERS,
                json={
                    "name": "mixed-mode-task",
                    "video_paths": [str(video_file)],
                    "target_ids": [target_id],
                    "endpoint_ids": [det_ep["endpoint_id"], cls_ep["endpoint_id"]],
                    "allow_mixed_endpoints": allow_mixed,
                },
            )
            assert resp.status_code == 400
            assert "DETECTION" in resp.json()["message"]


def test_c11_part2_model_change_bumps_config_version_and_blocks_old_task_dispatch(
    tmp_path: Path,
) -> None:
    config = Config(data_dir=tmp_path / "data")
    app = _build_m2_app(config)

    with TestClient(app) as client:
        target_id, video_file = _seed_target_and_video(app, tmp_path / "videos")
        ep = client.post(
            "/api/endpoints",
            headers=CSRF_HEADERS,
            json={
                "name": "det-node",
                "base_url": "http://127.0.0.1:8001/v1",
                "model": "model-v1",
                "mode": "DETECTION",
                "parser_profile": "json_bbox",
                "api_key": "sk-v1-key",
            },
        ).json()
        ep_id = ep["endpoint_id"]
        assert ep["config_version"] == 1

        task_resp = client.post(
            "/api/tasks",
            headers=CSRF_HEADERS,
            json={
                "name": "frozen-task",
                "video_paths": [str(video_file)],
                "target_ids": [target_id],
                "endpoint_ids": [ep_id],
            },
        )
        assert task_resp.status_code == 201
        task = task_resp.json()
        task_id = task["task_id"]
        frozen_ep_snapshot = task["snapshot"]["endpoints"][0]
        assert frozen_ep_snapshot["config_version"] == 1

        # Seed a RUNNING task with a retained frame & pending batch so dispatcher can try leasing.
        now = utc_now()
        with app.state.database.write_tx() as conn:
            conn.execute(
                "UPDATE tasks SET status = 'RUNNING', run_epoch = 1 WHERE task_id = ?",
                (task_id,),
            )
            vid_id = conn.execute(
                "SELECT video_id FROM videos WHERE task_id = ?", (task_id,)
            ).fetchone()["video_id"]
            frame_id = conn.execute(
                """
                INSERT INTO frames (task_id, video_id, frame_index_in_video, file_name,
                                    target_t_ms, width, height, preprocess_status,
                                    created_at, updated_at)
                VALUES (?, ?, 0, 'abc12345_1_t1000.jpg', 1000, 640, 480, 'RETAINED', ?, ?)
                """,
                (task_id, vid_id, now, now),
            ).lastrowid
            conn.execute(
                """
                INSERT INTO frame_batches (
                    task_id, frame_id, tile_index, batch_index, target_ids_json,
                    result_revision, is_active, lease_version, status,
                    retry_count, reclaim_count, created_at, updated_at
                )
                VALUES (?, ?, 0, 0, '["t_01"]', 1, 1, 0, 'PENDING', 0, 0, ?, ?)
                """,
                (task_id, frame_id, now, now),
            )

        # Modify endpoint model (same base_url, no new api_key -> key preserved & rebound to v2).
        put_resp = client.put(
            f"/api/endpoints/{ep_id}",
            headers=CSRF_HEADERS,
            json={"model": "model-v2"},
        )
        assert put_resp.status_code == 200
        updated_ep = put_resp.json()
        assert updated_ep["config_version"] == 2
        assert updated_ep["model"] == "model-v2"
        assert updated_ep["has_api_key"] is True

        # Old task frozen at config_version=1 MUST refuse to dispatch to this endpoint!
        dispatcher = BatchDispatcher(app.state.database)
        lease = dispatcher.acquire_lease(
            task_id=task_id,
            expected_run_epoch=1,
            endpoint_snapshot=frozen_ep_snapshot,
        )
        assert lease is None
        assert dispatcher.get_health_state(ep_id).config_mismatch is True

        # SecretStore is rebound to v2, so reading for frozen v1 fails closed!
        store: SecretStore = app.state.secret_store
        assert store.get_bound_api_key(ep_id, ep["base_url"], 2) == "sk-v1-key"
        with pytest.raises(SecretBindingError):
            store.get_bound_api_key(ep_id, ep["base_url"], 1)


def test_c11_part3_crash_simulation_between_every_step_of_base_url_change(
    tmp_path: Path, monkeypatch
) -> None:
    config = Config(data_dir=tmp_path / "data")
    app = _build_m2_app(config)
    observed_auth_headers: list[tuple[str, str | None]] = []

    async def probe_handler(request: httpx.Request) -> httpx.Response:
        observed_auth_headers.append((str(request.url), request.headers.get("authorization")))
        return httpx.Response(200, json={"data": [{"id": "demo-vl"}]})

    app.state.endpoint_test_transport = httpx.MockTransport(probe_handler)

    with TestClient(app) as client:
        old_key = "sk-old-host-secret-001"
        ep = client.post(
            "/api/endpoints",
            headers=CSRF_HEADERS,
            json={
                "name": "crash-test-node",
                "base_url": "http://old-host.local:8000/v1",
                "model": "demo-vl",
                "mode": "DETECTION",
                "parser_profile": "json_bbox",
                "api_key": old_key,
            },
        ).json()
        ep_id = ep["endpoint_id"]
        store: SecretStore = app.state.secret_store

        # --- Crash Point A: Crash AFTER Step 1 (old secret deleted), BEFORE Step 2 (DB update) ---
        real_write_tx = app.state.database.write_tx

        def crash_on_step2():
            raise RuntimeError("simulated crash before DB commit")

        monkeypatch.setattr(app.state.database, "write_tx", crash_on_step2)
        with pytest.raises(RuntimeError, match="simulated crash before DB commit"):
            client.put(
                f"/api/endpoints/{ep_id}",
                headers=CSRF_HEADERS,
                json={"base_url": "http://new-host.local:8000/v1", "api_key": "sk-new-key"},
            )
        monkeypatch.setattr(app.state.database, "write_tx", real_write_tx)

        # Old key MUST already be gone from secrets.json; DB still on old_url v1.
        assert not store.has_api_key(ep_id)
        assert store.get_bound_api_key(ep_id, "http://old-host.local:8000/v1", 1) is None
        cur = client.get(f"/api/endpoints/{ep_id}").json()
        assert cur["base_url"] == "http://old-host.local:8000/v1"
        assert cur["config_version"] == 1
        assert cur["has_api_key"] is False

        # Re-seed old key on old_url v1 for Crash Point B.
        store.set_api_key(ep_id, old_key, "http://old-host.local:8000/v1", 1)

        # --- Crash Point B: Crash AFTER Step 2 (DB updated to new_url v2), BEFORE Step 3 ---
        real_set_key = store.set_api_key

        def crash_on_step3(*args, **kwargs):
            raise RuntimeError("simulated crash before writing new secret")

        monkeypatch.setattr(store, "set_api_key", crash_on_step3)
        with pytest.raises(RuntimeError, match="simulated crash before writing new secret"):
            client.put(
                f"/api/endpoints/{ep_id}",
                headers=CSRF_HEADERS,
                json={"base_url": "http://new-host.local:8000/v1", "api_key": "sk-new-key"},
            )
        monkeypatch.setattr(store, "set_api_key", real_set_key)

        # DB is now at (new-host, v2), AND secrets.json has NO old key!
        cur2 = client.get(f"/api/endpoints/{ep_id}").json()
        assert cur2["base_url"] == "http://new-host.local:8000/v1"
        assert cur2["config_version"] == 2
        assert cur2["has_api_key"] is False

        # Calling /test hits new-host with NO Authorization header (old_key NEVER sent!).
        observed_auth_headers.clear()
        probe_res = client.post(f"/api/endpoints/{ep_id}/test", headers=CSRF_HEADERS)
        assert probe_res.status_code == 200
        assert probe_res.json()["ok"] is True
        assert observed_auth_headers == [("http://new-host.local:8000/v1/models", None)]

        # --- Fail-Closed Proof: stale/mismatched secret on disk blocks ALL outbound traffic ---
        # Simulate stale backup restoring old (old-host, v1) secret while DB is at (new-host, v2).
        store.set_api_key(ep_id, old_key, "http://old-host.local:8000/v1", 1)
        observed_auth_headers.clear()
        with pytest.raises(SecretBindingError):
            store.get_bound_api_key(ep_id, "http://new-host.local:8000/v1", 2)
        blocked_probe = client.post(f"/api/endpoints/{ep_id}/test", headers=CSRF_HEADERS)
        assert blocked_probe.status_code == 409
        assert observed_auth_headers == []  # ZERO requests leaked!

        # Normal base_url change without new api_key also clears old secret cleanly.
        store.set_api_key(ep_id, "sk-host2-secret", "http://new-host.local:8000/v1", 2)
        put_no_key = client.put(
            f"/api/endpoints/{ep_id}",
            headers=CSRF_HEADERS,
            json={"base_url": "http://third-host.local:8000/v1"},
        )
        assert put_no_key.status_code == 200
        assert put_no_key.json()["config_version"] == 3
        assert put_no_key.json()["has_api_key"] is False
        assert not store.has_api_key(ep_id)

        # Normal base_url change WITH new api_key binds to (new_url, new_ver).
        put_with_key = client.put(
            f"/api/endpoints/{ep_id}",
            headers=CSRF_HEADERS,
            json={
                "base_url": "http://fourth-host.local:8000/v1",
                "api_key": "sk-fourth-secret",
            },
        )
        assert put_with_key.status_code == 200
        assert put_with_key.json()["config_version"] == 4
        assert put_with_key.json()["has_api_key"] is True
        assert (
            store.get_bound_api_key(ep_id, "http://fourth-host.local:8000/v1", 4)
            == "sk-fourth-secret"
        )

        # Crash Point C: Crash between Step 2 & Step 3 on non-URL edit (e.g. model change)
        # leaves DB at v5 and secrets.json at v4 -> fail-closed SecretBindingError!
        real_rebind = store.rebind_api_key_version

        def crash_on_rebind(*args, **kwargs):
            raise RuntimeError("simulated crash during rebind")

        monkeypatch.setattr(store, "rebind_api_key_version", crash_on_rebind)
        with pytest.raises(RuntimeError, match="simulated crash during rebind"):
            client.put(
                f"/api/endpoints/{ep_id}",
                headers=CSRF_HEADERS,
                json={"model": "demo-vl-v2"},
            )
        monkeypatch.setattr(store, "rebind_api_key_version", real_rebind)

        observed_auth_headers.clear()
        with pytest.raises(SecretBindingError):
            store.get_bound_api_key(ep_id, "http://fourth-host.local:8000/v1", 5)
        assert client.post(f"/api/endpoints/{ep_id}/test", headers=CSRF_HEADERS).status_code == 409
        assert observed_auth_headers == []

        # clear_api_key=True cleanly removes the secret.
        cleared = client.put(
            f"/api/endpoints/{ep_id}",
            headers=CSRF_HEADERS,
            json={"clear_api_key": True},
        )
        assert cleared.status_code == 200
        assert cleared.json()["has_api_key"] is False
        assert not store.has_api_key(ep_id)


def test_c11_part4_referenced_endpoint_delete_409_and_soft_archive(tmp_path: Path) -> None:
    config = Config(data_dir=tmp_path / "data")
    app = _build_m2_app(config)

    with TestClient(app) as client:
        target_id, video_file = _seed_target_and_video(app, tmp_path / "videos")

        def create_ep(name: str) -> str:
            r = client.post(
                "/api/endpoints",
                headers=CSRF_HEADERS,
                json={
                    "name": name,
                    "base_url": f"http://{name}.local:8000/v1",
                    "model": "demo-vl",
                    "api_key": f"sk-{name}",
                },
            )
            assert r.status_code == 201
            return r.json()["endpoint_id"]

        ep_unreferenced = create_ep("ep-free")
        ep_in_task = create_ep("ep-task")
        ep_in_snapshot_only = create_ep("ep-snap")
        ep_in_batch = create_ep("ep-batch")
        ep_in_detection = create_ep("ep-det")

        # 1. Unreferenced endpoint hard-deletes cleanly (204) and deletes secret.
        del_free = client.delete(f"/api/endpoints/{ep_unreferenced}", headers=CSRF_HEADERS)
        assert del_free.status_code == 204
        assert not app.state.secret_store.has_api_key(ep_unreferenced)
        assert client.get(f"/api/endpoints/{ep_unreferenced}").status_code == 404

        # 2. Seed references in tasks.endpoint_ids_json, tasks.snapshot_json, frame_batches,
        # and detections respectively.
        now = utc_now()
        with app.state.database.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO tasks (task_id, name, status, run_epoch, snapshot_json,
                                   endpoint_ids_json, created_at, updated_at)
                VALUES ('t_ref1', 'Task1', 'COMPLETED', 1, '{}', ?, ?, ?)
                """,
                (json.dumps([ep_in_task]), now, now),
            )
            conn.execute(
                """
                INSERT INTO tasks (task_id, name, status, run_epoch, snapshot_json,
                                   endpoint_ids_json, created_at, updated_at)
                VALUES ('t_ref2', 'Task2', 'COMPLETED', 1, ?, '[]', ?, ?)
                """,
                (json.dumps({"endpoints": [{"endpoint_id": ep_in_snapshot_only}]}), now, now),
            )
            conn.execute(
                """
                INSERT INTO videos (video_id, task_id, sort_order, source_path, status,
                                    created_at, updated_at)
                VALUES ('v_ref', 't_ref1', 0, '/v.mp4', 'DONE', ?, ?)
                """,
                (now, now),
            )
            frame_id = conn.execute(
                """
                INSERT INTO frames (task_id, video_id, frame_index_in_video, file_name,
                                    target_t_ms, width, height, preprocess_status,
                                    created_at, updated_at)
                VALUES ('t_ref1', 'v_ref', 0, 'ref_1_t0.jpg', 0, 100, 100, 'RETAINED', ?, ?)
                """,
                (now, now),
            ).lastrowid
            batch_id = conn.execute(
                """
                INSERT INTO frame_batches (
                    task_id, frame_id, tile_index, batch_index, target_ids_json,
                    result_revision, is_active, lease_version, endpoint_id, status,
                    retry_count, reclaim_count, created_at, updated_at
                )
                VALUES ('t_ref1', ?, 0, 0, '["t_01"]', 1, 1, 1, ?, 'SUCCEEDED', 0, 0, ?, ?)
                """,
                (frame_id, ep_in_batch, now, now),
            ).lastrowid
            conn.execute(
                """
                INSERT INTO detections (
                    task_id, frame_id, tile_index, batch_id, result_revision, target_id,
                    x, y, w, h, confidence, touches_tile_edge, filtered_reason,
                    suppressed_by, endpoint_id, created_at
                )
                VALUES ('t_ref1', ?, 0, ?, 1, 't_01', 10, 10, 20, 20, 0.9, 0, NULL, NULL, ?, ?)
                """,
                (frame_id, batch_id, ep_in_detection, now),
            )

        # ALL 4 referenced endpoints MUST reject hard delete with 409 guiding archive!
        for ref_id in (ep_in_task, ep_in_snapshot_only, ep_in_batch, ep_in_detection):
            resp = client.delete(f"/api/endpoints/{ref_id}", headers=CSRF_HEADERS)
            assert resp.status_code == 409
            assert resp.json()["error_code"] == "CONFLICT"
            assert "归档" in resp.json()["message"]
            assert client.get(f"/api/endpoints/{ref_id}").status_code == 200

        # Soft-retire ep_in_task via /archive -> archived=True, enabled=False.
        arch_resp = client.post(f"/api/endpoints/{ep_in_task}/archive", headers=CSRF_HEADERS)
        assert arch_resp.status_code == 200
        archived_ep = arch_resp.json()
        assert archived_ep["archived"] is True
        assert archived_ep["enabled"] is False

        # Hidden by default, returned with include_archived=true.
        default_ids = [item["endpoint_id"] for item in client.get("/api/endpoints").json()["items"]]
        all_ids = [
            item["endpoint_id"]
            for item in client.get("/api/endpoints", params={"include_archived": "true"}).json()[
                "items"
            ]
        ]
        assert ep_in_task not in default_ids
        assert ep_in_task in all_ids

        # Cannot re-enable archived endpoint via PUT or use it for new tasks.
        assert (
            client.put(
                f"/api/endpoints/{ep_in_task}",
                headers=CSRF_HEADERS,
                json={"enabled": True},
            ).status_code
            == 400
        )
        new_task_resp = client.post(
            "/api/tasks",
            headers=CSRF_HEADERS,
            json={
                "name": "task-with-archived-ep",
                "video_paths": [str(video_file)],
                "target_ids": [target_id],
                "endpoint_ids": [ep_in_task],
            },
        )
        assert new_task_resp.status_code == 400


def test_m2_04_connectivity_probe_all_error_categories_and_limiter_pool(tmp_path: Path) -> None:
    config = Config(data_dir=tmp_path / "data")
    app = _build_m2_app(config)

    limiter_events: list[tuple[str, str, int, str]] = []

    class TrackingLimiterPool:
        @asynccontextmanager
        async def acquire(self, endpoint_id: str, max_concurrency: int, category: str):
            limiter_events.append(("enter", endpoint_id, max_concurrency, category))
            try:
                yield
            finally:
                limiter_events.append(("exit", endpoint_id, max_concurrency, category))

    app.state.limiter_pool = TrackingLimiterPool()

    scenario = {"mode": "ok"}

    async def mock_handler(request: httpx.Request) -> httpx.Response:
        mode = scenario["mode"]
        if mode == "ok":
            assert request.headers.get("authorization") == "Bearer sk-probe-secret"
            return httpx.Response(200, json={"data": [{"id": "tencent/WeVisOne-VL-4B"}]})
        if mode == "model_missing_in_list":
            return httpx.Response(200, json={"data": [{"id": "other-model"}]})
        if mode == "fallback_chat_ok":
            if request.url.path.endswith("/models"):
                return httpx.Response(404, json={"error": "not found"})
            assert request.url.path.endswith("/chat/completions")
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "stop", "message": {"content": "pong"}}]},
            )
        if mode == "fallback_chat_404":
            return httpx.Response(404, json={"error": "model not found"})
        if mode == "auth_401":
            return httpx.Response(401, json={"error": "invalid api key"})
        if mode == "auth_403":
            return httpx.Response(403, json={"error": "forbidden"})
        if mode == "rate_429":
            return httpx.Response(429, json={"error": "too many requests"})
        if mode == "server_503":
            return httpx.Response(503, text="service unavailable")
        if mode == "timeout":
            raise httpx.ReadTimeout("timed out", request=request)
        if mode == "conn_refused":
            raise httpx.ConnectError(
                "Connection refused", request=request
            ) from ConnectionRefusedError(111, "Connection refused")
        if mode == "dns_error":
            raise httpx.ConnectError(
                "Name or service not known", request=request
            ) from socket.gaierror(-2, "Name or service not known")
        if mode == "network_error":
            raise httpx.NetworkError("reset by peer", request=request)
        if mode == "bad_json":
            return httpx.Response(200, text="<html>not json</html>")
        raise AssertionError(f"Unhandled mode: {mode}")

    app.state.endpoint_test_transport = httpx.MockTransport(mock_handler)

    with TestClient(app) as client:
        ep = client.post(
            "/api/endpoints",
            headers=CSRF_HEADERS,
            json={
                "name": "probe-node",
                "base_url": "http://192.168.1.50:8000/v1",
                "model": "tencent/WeVisOne-VL-4B",
                "max_concurrency": 5,
                "timeout_sec": 10,
                "api_key": "sk-probe-secret",
            },
        ).json()
        ep_id = ep["endpoint_id"]

        cases = [
            ("ok", True, None, 200, "连通成功"),
            ("model_missing_in_list", False, "MODEL_NOT_FOUND", 404, "模型不存在"),
            ("fallback_chat_ok", True, None, 200, "连通成功"),
            ("fallback_chat_404", False, "MODEL_NOT_FOUND", 404, "404"),
            ("auth_401", False, "AUTH_FAILED", 401, "鉴权失败"),
            ("auth_403", False, "AUTH_FAILED", 403, "鉴权失败"),
            ("rate_429", False, "RATE_LIMITED", 429, "限流"),
            ("server_503", False, "HTTP_ERROR", 503, "503"),
            ("timeout", False, "TIMEOUT", None, "超时"),
            ("conn_refused", False, "CONNECTION_REFUSED", None, "连接被拒绝"),
            ("dns_error", False, "DNS_ERROR", None, "域名解析"),
            ("network_error", False, "NETWORK_ERROR", None, "网络连接失败"),
            ("bad_json", False, "INVALID_RESPONSE", 200, "非 JSON"),
        ]

        for mode, exp_ok, exp_code, exp_status, msg_fragment in cases:
            scenario["mode"] = mode
            limiter_events.clear()
            res = client.post(f"/api/endpoints/{ep_id}/test", headers=CSRF_HEADERS)
            assert res.status_code == 200, f"case {mode}: {res.text}"
            body = res.json()
            assert body["ok"] is exp_ok, f"case {mode}: {body}"
            assert body["error_code"] == exp_code, f"case {mode}: {body}"
            assert body["http_status"] == exp_status, f"case {mode}: {body}"
            assert msg_fragment in body["message"], f"case {mode}: {body}"
            assert "sk-probe-secret" not in json.dumps(body)
            assert limiter_events == [
                ("enter", ep_id, 5, "CONNECTIVITY_TEST"),
                ("exit", ep_id, 5, "CONNECTIVITY_TEST"),
            ]


def test_m2_frontend_assets_hygiene_and_exports() -> None:
    files = {
        "src/frame_labeler/web/js/components/toast.js": [
            "export function showToast",
            "export function confirmDialog",
        ],
        "src/frame_labeler/web/js/components/dir_picker.js": ["export function createDirPicker"],
        "src/frame_labeler/web/js/pages/settings.js": ["export function mount"],
    }
    banned_dom = re.compile(r"\b(innerHTML|outerHTML|insertAdjacentHTML|document\.write)\b")
    emoji_re = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]")

    for rel_path, required_exports in files.items():
        path = WORKTREE_ROOT / rel_path
        raw = path.read_bytes()
        assert b"\r\n" not in raw, f"CRLF found in {rel_path}"
        text = raw.decode("utf-8")
        assert not banned_dom.search(text), f"Banned DOM sink in {rel_path}"
        assert not emoji_re.search(text), f"Emoji found in {rel_path}"
        for export_sig in required_exports:
            assert export_sig in text, f"Missing {export_sig!r} in {rel_path}"
