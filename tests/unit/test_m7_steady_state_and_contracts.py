"""Unit and API tests for M7-01..M7-07, C-06, C-07 (E2E), C-11 (drift), C-12, and all 3 parsers."""

from __future__ import annotations

import errno
import json
import shutil
import sqlite3
import subprocess
from collections import namedtuple
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

from frame_labeler import SERVICE_NAME
from frame_labeler.api.app import create_app
from frame_labeler.config import Config, utc_now
from frame_labeler.db.repositories import set_setting
from frame_labeler.inference.limiter import TrafficClass
from frame_labeler.inference.openai_client import OpenAIVisionClient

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

_DiskUsage = namedtuple("_DiskUsage", ["total", "used", "free"])


def _snapshot_all_tables(db: Any) -> dict[str, list[tuple[Any, ...]]]:
    snap: dict[str, list[tuple[Any, ...]]] = {}
    with db.read_snapshot() as conn:
        for table in BUSINESS_TABLES:
            rows = conn.execute(f"SELECT * FROM {table}").fetchall()
            snap[table] = [tuple(r) for r in rows]
    return snap


def _make_video(path: Path, *, duration: float = 2.0, size: str = "320x240") -> Path:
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


def _make_mixed_blank_and_scene_video(path: Path, *, size: str = "320x240") -> Path:
    """Create a 10s video: black(2s) + testsrc(2s) + testsrc2(2s) + smptebars(2s) + black(2s)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c=black:duration=2.0:size={size}:rate=10",
            "-f",
            "lavfi",
            "-i",
            f"testsrc=duration=2.0:size={size}:rate=10",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=duration=2.0:size={size}:rate=10",
            "-f",
            "lavfi",
            "-i",
            f"smptebars=duration=2.0:size={size}:rate=10",
            "-f",
            "lavfi",
            "-i",
            f"color=c=black:duration=2.0:size={size}:rate=10",
            "-filter_complex",
            "[0:v][1:v][2:v][3:v][4:v]concat=n=5:v=1:a=0[v]",
            "-map",
            "[v]",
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


def _seed_endpoint(
    conn: sqlite3.Connection,
    endpoint_id: str,
    *,
    base_url: str,
    mode: str = "DETECTION",
    model: str = "vl-4b",
    parser_profile: str = "json_bbox",
    max_concurrency: int = 4,
    max_image_edge: int = 0,
    enabled: int = 1,
    archived: int = 0,
) -> None:
    now = utc_now()
    conn.execute(
        """
        INSERT INTO endpoints (
            endpoint_id, name, base_url, model, mode, parser_profile,
            max_concurrency, timeout_sec, max_image_edge, config_version,
            enabled, archived, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, 30, ?, 1, ?, ?, ?, ?)
        """,
        (
            endpoint_id,
            f"Node-{endpoint_id}",
            base_url,
            model,
            mode,
            parser_profile,
            max_concurrency,
            max_image_edge,
            enabled,
            archived,
            now,
            now,
        ),
    )


def _seed_target(
    conn: sqlite3.Connection,
    target_id: str,
    name: str,
    group_name: str = "工程机械",
    *,
    archived: int = 0,
) -> None:
    now = utc_now()
    conn.execute(
        """
        INSERT INTO targets (target_id, name, group_name, description, archived,
                             created_at, updated_at)
        VALUES (?, ?, ?, '', ?, ?, ?)
        """,
        (target_id, name, group_name, archived, now, now),
    )


@pytest.mark.asyncio
async def test_c06_steady_state_mutations_gating_and_idempotency(tmp_path: Path) -> None:
    video_root = tmp_path / "videos"
    video_path = _make_video(video_root / "clip.mp4", duration=2.0)
    app = create_app(Config(data_dir=tmp_path / "data"))

    async def ok_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "[]"}}]},
        )

    async with app.router.lifespan_context(app):
        engine = app.state.task_engine
        await engine.openai_client.aclose()
        engine.openai_client = OpenAIVisionClient(transport=httpx.MockTransport(ok_handler))

        db = app.state.database
        with db.write_tx() as conn:
            set_setting(conn, "allowed_video_roots", [str(video_root)])
            _seed_endpoint(conn, "ep_1", base_url="http://ep1.fake/v1")
            _seed_target(conn, "t_1", "挖掘机", "工程机械")
            _seed_target(conn, "t_2", "吊车", "工程机械")
            _seed_target(conn, "t_3", "安全帽", "劳保装备")
            _seed_target(conn, "t_arch", "旧设备", "已归档", archived=1)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            created = (
                await client.post(
                    "/api/tasks",
                    headers=CSRF_HEADERS,
                    json={
                        "name": "C06 任务",
                        "video_paths": [str(video_path)],
                        "target_ids": ["t_1"],
                        "endpoint_ids": ["ep_1"],
                        "frame_interval_sec": 2.0,
                        "tile_mode": "GRID_2X2",
                        "batch_size": 8,
                    },
                )
            ).json()
            task_id = created["task_id"]

            # QUEUED is NOT quiescent -> 409 for all three steady-state mutations.
            for path, body in (
                (f"/api/tasks/{task_id}/append-targets", {"target_ids": ["t_2"]}),
                (f"/api/tasks/{task_id}/retry-failed", None),
                (f"/api/tasks/{task_id}/rerun-endpoint", {"endpoint_id": "ep_1"}),
            ):
                resp = await client.post(path, headers=CSRF_HEADERS, json=body)
                assert resp.status_code == 409

            # Run to COMPLETED (1 retained frame x 4 tiles x 1 batch = 4 batches).
            await client.post(f"/api/tasks/{task_id}/start", headers=CSRF_HEADERS)
            await engine.wait_until_idle(timeout=15.0)
            assert (await client.get(f"/api/tasks/{task_id}")).json()["status"] == "COMPLETED"

            # Simulate RUNNING state -> all three steady-state mutations MUST return 409!
            with db.write_tx() as conn:
                conn.execute("UPDATE tasks SET status = 'RUNNING' WHERE task_id = ?", (task_id,))
            for path, body in (
                (f"/api/tasks/{task_id}/append-targets", {"target_ids": ["t_2"]}),
                (f"/api/tasks/{task_id}/retry-failed", None),
                (f"/api/tasks/{task_id}/rerun-endpoint", {"endpoint_id": "ep_1"}),
            ):
                resp = await client.post(path, headers=CSRF_HEADERS, json=body)
                assert resp.status_code == 409

            # Restore COMPLETED (quiescent) -> append archived target rejected 400.
            with db.write_tx() as conn:
                conn.execute(
                    "UPDATE tasks SET status = 'COMPLETED' WHERE task_id = ?", (task_id,)
                )
            arch_resp = await client.post(
                f"/api/tasks/{task_id}/append-targets",
                headers=CSRF_HEADERS,
                json={"target_ids": ["t_arch"]},
            )
            assert arch_resp.status_code == 400

            # First append-targets in quiescent COMPLETED state:
            # adds t_2 (工程机械) and t_3 (劳保装备) -> 2 new batch_index entries (1, 2),
            # never re-slicing batch_index=0; bumps plan_version 1->2 & frame result_revision 1->2.
            app1 = await client.post(
                f"/api/tasks/{task_id}/append-targets",
                headers=CSRF_HEADERS,
                json={"target_ids": ["t_1", "t_2", "t_3"]},
            )
            assert app1.status_code == 200
            body1 = app1.json()
            assert body1["added_targets"] == 2
            assert body1["added_batches"] == 8  # 1 retained frame x 4 tiles x 2 new batch_indices
            assert body1["status"] == "PAUSED"
            assert body1["pause_reason"] == "TARGETS_APPENDED"
            assert body1["snapshot"]["plan_version"] == 2
            plan = body1["snapshot"]["batch_plan"]
            assert [entry["batch_index"] for entry in plan] == [0, 1, 2]
            assert plan[0]["target_ids"] == ["t_1"]  # Old batch untouched!
            assert plan[0]["added_in_plan_version"] == 1
            assert all(entry["added_in_plan_version"] == 2 for entry in plan[1:])

            with db.read_snapshot() as conn:
                rev1 = conn.execute(
                    "SELECT result_revision FROM frames WHERE task_id = ?", (task_id,)
                ).fetchone()["result_revision"]
                assert rev1 == 2

            # Repeat exact same append-targets -> strict idempotent no-op!
            app2 = await client.post(
                f"/api/tasks/{task_id}/append-targets",
                headers=CSRF_HEADERS,
                json={"target_ids": ["t_1", "t_2", "t_3"]},
            )
            assert app2.status_code == 200
            body2 = app2.json()
            assert body2["added_targets"] == 0
            assert body2["added_batches"] == 0
            assert body2["snapshot"]["plan_version"] == 2
            with db.read_snapshot() as conn:
                rev2 = conn.execute(
                    "SELECT result_revision FROM frames WHERE task_id = ?", (task_id,)
                ).fetchone()["result_revision"]
                total_batches = conn.execute(
                    "SELECT COUNT(*) FROM frame_batches WHERE task_id = ? AND is_active = 1",
                    (task_id,),
                ).fetchone()[0]
                assert rev2 == 2
                assert total_batches == 12  # 4 original + 8 appended, zero duplicates!

            # Resume and complete appended batches.
            await client.post(f"/api/tasks/{task_id}/resume", headers=CSRF_HEADERS)
            await engine.wait_until_idle(timeout=15.0)
            mon = (await client.get(f"/api/tasks/{task_id}/monitor")).json()
            assert mon["status"] == "COMPLETED"
            assert mon["counts"]["batches"]["SUCCEEDED"] == 12


@pytest.mark.asyncio
async def test_c07_rerun_endpoint_api_clears_ghost_suppression_end_to_end(
    tmp_path: Path,
) -> None:
    """C-07 end-to-end via API: rerun-endpoint supersedes ep_1, immediately recovers ep_2 box."""
    video_root = tmp_path / "videos"
    video_path = _make_video(video_root / "clip.mp4", duration=2.0, size="400x400")
    app = create_app(Config(data_dir=tmp_path / "data"))

    ep1_should_fail = False

    async def nms_handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host == "ep1.fake" and ep1_should_fail:
            return httpx.Response(500, text="ep1 broken")
        # Both tiles detect the same target in the overlapping center region:
        # In GRID_2X2 on 400x400 with 15% overlap:
        # tile_w = ceil(400 / 1.85) = 217, tile 0 = [0..217, 0..217], tile 1 = [183..400, 0..217].
        # Overlap strip x in [183, 217], y in [0, 217].
        # Tile 0 (ep_1): local [880, 200, 995, 500] -> global x~191..216 (conf 0.95 -> wins NMS!)
        # Tile 1 (ep_2): local [37, 200, 152, 500] -> global x~191..216 (conf 0.70 -> suppressed!)
        if host == "ep1.fake":
            dets = [{"target": "挖掘机", "bbox": [880, 200, 995, 500], "confidence": 0.95}]
        else:
            dets = [{"target": "挖掘机", "bbox": [37, 200, 152, 500], "confidence": 0.70}]
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps(dets, ensure_ascii=False)},
                    }
                ]
            },
        )

    async with app.router.lifespan_context(app):
        engine = app.state.task_engine
        await engine.openai_client.aclose()
        engine.openai_client = OpenAIVisionClient(transport=httpx.MockTransport(nms_handler))

        db = app.state.database
        with db.write_tx() as conn:
            set_setting(conn, "allowed_video_roots", [str(video_root)])
            _seed_endpoint(conn, "ep_1", base_url="http://ep1.fake/v1", max_concurrency=1)
            _seed_endpoint(conn, "ep_2", base_url="http://ep2.fake/v1", max_concurrency=1)
            _seed_target(conn, "t_exc", "挖掘机", "工程机械")

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            created = (
                await client.post(
                    "/api/tasks",
                    headers=CSRF_HEADERS,
                    json={
                        "name": "C07 NMS E2E",
                        "video_paths": [str(video_path)],
                        "target_ids": ["t_exc"],
                        "endpoint_ids": ["ep_1", "ep_2"],
                        "frame_interval_sec": 2.0,
                        "tile_mode": "GRID_2X2",
                        "tile_overlap": 0.15,
                        "max_retries": 0,
                    },
                )
            ).json()
            task_id = created["task_id"]

            # Run preprocessing only first, then deterministically lease tile 0 -> ep_1,
            # tile 1 -> ep_2 (tiles 2, 3 -> ep_2) so suppression is 100% deterministic.
            await client.post(f"/api/tasks/{task_id}/start", headers=CSRF_HEADERS)
            await engine.wait_until_idle(timeout=15.0)

            with db.read_snapshot() as conn:
                frame_id = conn.execute(
                    "SELECT frame_id FROM frames "
                    "WHERE task_id = ? AND preprocess_status = 'RETAINED'",
                    (task_id,),
                ).fetchone()["frame_id"]

            # Seed deterministic tile0=ep_1 (winner A) suppressing tile1=ep_2 (B)
            # in case scheduling assigned both tiles to same endpoint.
            with db.write_tx() as conn:
                now = utc_now()
                conn.execute("DELETE FROM detections WHERE task_id = ?", (task_id,))
                conn.execute("DELETE FROM target_view_judgments WHERE task_id = ?", (task_id,))
                b_rows = conn.execute(
                    "SELECT batch_id, tile_index, result_revision FROM frame_batches "
                    "WHERE task_id = ? AND is_active = 1 ORDER BY tile_index",
                    (task_id,),
                ).fetchall()
                b_by_tile = {int(r["tile_index"]): r for r in b_rows}
                conn.execute(
                    "UPDATE frame_batches SET endpoint_id = 'ep_1', status = 'SUCCEEDED' "
                    "WHERE batch_id = ?",
                    (b_by_tile[0]["batch_id"],),
                )
                for ti in (1, 2, 3):
                    conn.execute(
                        "UPDATE frame_batches SET endpoint_id = 'ep_2', status = 'SUCCEEDED' "
                        "WHERE batch_id = ?",
                        (b_by_tile[ti]["batch_id"],),
                    )
                conn.execute(
                    """
                    INSERT INTO detections (
                        task_id, frame_id, tile_index, batch_id, result_revision, target_id,
                        x, y, w, h, confidence, touches_tile_edge, filtered_reason,
                        suppressed_by, endpoint_id, created_at
                    )
                    VALUES (?, ?, 0, ?, ?, 't_exc', 191.0, 44.0, 25.0, 65.0, 0.95, 1, NULL,
                            NULL, 'ep_1', ?)
                    """,
                    (
                        task_id,
                        frame_id,
                        b_by_tile[0]["batch_id"],
                        b_by_tile[0]["result_revision"],
                        now,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO detections (
                        task_id, frame_id, tile_index, batch_id, result_revision, target_id,
                        x, y, w, h, confidence, touches_tile_edge, filtered_reason,
                        suppressed_by, endpoint_id, created_at
                    )
                    VALUES (?, ?, 1, ?, ?, 't_exc', 191.0, 44.0, 25.0, 65.0, 0.70, 1, NULL,
                            NULL, 'ep_2', ?)
                    """,
                    (
                        task_id,
                        frame_id,
                        b_by_tile[1]["batch_id"],
                        b_by_tile[1]["result_revision"],
                        now,
                    ),
                )
                for ti in (0, 1):
                    conn.execute(
                        """
                        INSERT INTO target_view_judgments (
                            task_id, frame_id, tile_index, target_id, batch_id,
                            result_revision, status, reason, created_at
                        )
                        VALUES (?, ?, ?, 't_exc', ?, ?, 'POSITIVE', NULL, ?)
                        """,
                        (
                            task_id,
                            frame_id,
                            ti,
                            b_by_tile[ti]["batch_id"],
                            b_by_tile[ti]["result_revision"],
                            now,
                        ),
                    )
                for ti in (2, 3):
                    conn.execute(
                        """
                        INSERT INTO target_view_judgments (
                            task_id, frame_id, tile_index, target_id, batch_id,
                            result_revision, status, reason, created_at
                        )
                        VALUES (?, ?, ?, 't_exc', ?, ?, 'NEGATIVE', NULL, ?)
                        """,
                        (
                            task_id,
                            frame_id,
                            ti,
                            b_by_tile[ti]["batch_id"],
                            b_by_tile[ti]["result_revision"],
                            now,
                        ),
                    )
                from frame_labeler.db.repositories import recompute_frame_aggregates

                recompute_frame_aggregates(conn, frame_id, ["t_exc"])

            # Confirm tile 1 box B is currently suppressed by tile 0 box A.
            detail_before = (await client.get(f"/api/tasks/{task_id}/frames/{frame_id}")).json()
            dets_before = {d["tile_index"]: d for d in detail_before["detections"]}
            assert dets_before[0]["suppressed_by"] is None
            assert dets_before[1]["suppressed_by"] == dets_before[0]["detection_id"]

            # Call POST /rerun-endpoint for ep_1!
            rerun1 = await client.post(
                f"/api/tasks/{task_id}/rerun-endpoint",
                headers=CSRF_HEADERS,
                json={"endpoint_id": "ep_1"},
            )
            assert rerun1.status_code == 200
            assert rerun1.json()["rerun_batches"] == 1
            assert rerun1.json()["status"] == "PAUSED"

            # Repeat rerun-endpoint immediately -> idempotent no-op (rerun_batches == 0)!
            rerun2 = await client.post(
                f"/api/tasks/{task_id}/rerun-endpoint",
                headers=CSRF_HEADERS,
                json={"endpoint_id": "ep_1"},
            )
            assert rerun2.status_code == 200
            assert rerun2.json()["rerun_batches"] == 0

            # IMMEDIATELY after rerun-endpoint (even before resume!), box B MUST be unsuppressed!
            detail_mid = (await client.get(f"/api/tasks/{task_id}/frames/{frame_id}")).json()
            assert len(detail_mid["detections"]) == 1
            assert detail_mid["detections"][0]["tile_index"] == 1
            assert detail_mid["detections"][0]["suppressed_by"] is None

            # Old tile 0 batch MUST preserve original status='SUCCEEDED' with is_active=0!
            with db.read_snapshot() as conn:
                old_row = conn.execute(
                    "SELECT status, is_active, superseded_at FROM frame_batches "
                    "WHERE batch_id = ?",
                    (b_by_tile[0]["batch_id"],),
                ).fetchone()
                assert old_row["status"] == "SUCCEEDED"
                assert old_row["is_active"] == 0
                assert old_row["superseded_at"] is not None

            # Now disable ep_2 so only ep_1 runs the new tile 0 batch, and fail ep_1 terminally!
            ep1_should_fail = True
            with db.write_tx() as conn:
                conn.execute("UPDATE endpoints SET enabled = 0 WHERE endpoint_id = 'ep_2'")

            await client.post(f"/api/tasks/{task_id}/resume", headers=CSRF_HEADERS)
            await engine.wait_until_idle(timeout=15.0)

            # New tile 0 batch terminally FAILED -> box B stays visible (suppressed_by=None)!
            detail_after = (await client.get(f"/api/tasks/{task_id}/frames/{frame_id}")).json()
            assert len(detail_after["detections"]) == 1
            assert detail_after["detections"][0]["tile_index"] == 1
            assert detail_after["detections"][0]["suppressed_by"] is None


@pytest.mark.asyncio
async def test_c11_runtime_config_version_drift_and_all_unavailable_pause(
    tmp_path: Path,
) -> None:
    video_root = tmp_path / "videos"
    video_path = _make_video(video_root / "clip.mp4", duration=2.0)
    app = create_app(Config(data_dir=tmp_path / "data"))

    called_hosts: list[str] = []

    async def track_handler(request: httpx.Request) -> httpx.Response:
        called_hosts.append(str(request.url.host))
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "[]"}}]},
        )

    async with app.router.lifespan_context(app):
        engine = app.state.task_engine
        await engine.openai_client.aclose()
        engine.openai_client = OpenAIVisionClient(transport=httpx.MockTransport(track_handler))

        db = app.state.database
        with db.write_tx() as conn:
            set_setting(conn, "allowed_video_roots", [str(video_root)])
            _seed_endpoint(conn, "ep_1", base_url="http://ep1.fake/v1")
            _seed_endpoint(conn, "ep_2", base_url="http://ep2.fake/v1")
            _seed_target(conn, "t_1", "挖掘机")

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. Task with 2 endpoints; mutate ep_1 via PUT /api/endpoints -> config_version=2!
            t1_id = (
                await client.post(
                    "/api/tasks",
                    headers=CSRF_HEADERS,
                    json={
                        "name": "Drift 2-node",
                        "video_paths": [str(video_path)],
                        "target_ids": ["t_1"],
                        "endpoint_ids": ["ep_1", "ep_2"],
                    },
                )
            ).json()["task_id"]

            upd = await client.put(
                "/api/endpoints/ep_1",
                headers=CSRF_HEADERS,
                json={"model": "vl-8b-new"},
            )
            assert upd.status_code == 200
            assert upd.json()["config_version"] == 2

            # /monitor MUST immediately red-flag ep_1 with config_drift=True!
            mon_pre = (await client.get(f"/api/tasks/{t1_id}/monitor")).json()
            ep_map = {e["endpoint_id"]: e for e in mon_pre["endpoints"]}
            assert ep_map["ep_1"]["config_drift"] is True
            assert ep_map["ep_1"]["status"] == "CONFIG_MISMATCH"
            assert ep_map["ep_2"]["config_drift"] is False

            # Start task: ZERO calls to drifted ep_1, ep_2 completes the task cleanly!
            await client.post(f"/api/tasks/{t1_id}/start", headers=CSRF_HEADERS)
            await engine.wait_until_idle(timeout=15.0)
            assert (await client.get(f"/api/tasks/{t1_id}")).json()["status"] == "COMPLETED"
            assert called_hosts == ["ep2.fake"]

            # 2. Task with ONLY ep_1 (now v2), then mutate ep_1 to v3 -> ALL_ENDPOINTS_UNAVAILABLE!
            called_hosts.clear()
            t2_id = (
                await client.post(
                    "/api/tasks",
                    headers=CSRF_HEADERS,
                    json={
                        "name": "Drift 1-node",
                        "video_paths": [str(video_path)],
                        "target_ids": ["t_1"],
                        "endpoint_ids": ["ep_1"],
                    },
                )
            ).json()["task_id"]

            await client.put(
                "/api/endpoints/ep_1",
                headers=CSRF_HEADERS,
                json={"model": "vl-16b-drifted"},
            )

            await client.post(f"/api/tasks/{t2_id}/start", headers=CSRF_HEADERS)
            await engine.wait_until_idle(timeout=15.0)
            t2_status = (await client.get(f"/api/tasks/{t2_id}")).json()
            assert t2_status["status"] == "PAUSED"
            assert t2_status["pause_reason"] == "ALL_ENDPOINTS_UNAVAILABLE"
            assert called_hosts == []


@pytest.mark.asyncio
async def test_m7_02_sample_test_zero_db_writes_blank_skip_limiter_and_fail_closed(
    tmp_path: Path,
) -> None:
    video_root = tmp_path / "videos"
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_vid = _make_video(outside_dir / "secret.mp4", duration=2.0)
    mixed_vid = _make_mixed_blank_and_scene_video(video_root / "mixed.mp4")
    escape_link = video_root / "escape.mp4"
    escape_link.symlink_to(outside_vid)

    config = Config(data_dir=tmp_path / "data")
    app = create_app(config)

    limiter_observations: list[dict[str, Any]] = []

    async def sample_handler(request: httpx.Request) -> httpx.Response:
        snap = app.state.limiter_pool.snapshot("ep_wv")
        limiter_observations.append(
            {
                "auth": request.headers.get("authorization"),
                "sample_in_flight": snap.in_flight_by_class[TrafficClass.SAMPLE_TEST],
            }
        )
        # Return valid WeVisOne token + tiny filtered box
        content = (
            "<|object_ref_start|>挖掘机<|object_ref_end|><|box_start|>(100,100),(500,500)<|box_end|>"
            "<|object_ref_start|>安全帽<|object_ref_end|><|box_start|>(10,10),(15,15)<|box_end|>"
        )
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": content}}]},
        )

    async with app.router.lifespan_context(app):
        engine = app.state.task_engine
        await engine.openai_client.aclose()
        engine.openai_client = OpenAIVisionClient(transport=httpx.MockTransport(sample_handler))

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            await client.put(
                "/api/settings",
                headers=CSRF_HEADERS,
                json={"allowed_video_roots": [str(video_root)]},
            )
            ep_wv = (
                await client.post(
                    "/api/endpoints",
                    headers=CSRF_HEADERS,
                    json={
                        "name": "WeVisOne 节点",
                        "base_url": "http://wv.fake/v1",
                        "model": "tencent/WeVisOne-VL-4B",
                        "mode": "DETECTION",
                        "parser_profile": "wevisone_token",
                        "api_key": "sk-sample-secret-xyz",
                    },
                )
            ).json()
            # Re-seed with fixed ID or use returned endpoint_id.
            ep_id = ep_wv["endpoint_id"]
            # Update handler closure to inspect actual ep_id.
            limiter_observations.clear()

            async def sample_handler_id(request: httpx.Request) -> httpx.Response:
                snap = app.state.limiter_pool.snapshot(ep_id)
                limiter_observations.append(
                    {
                        "auth": request.headers.get("authorization"),
                        "sample_in_flight": snap.in_flight_by_class[TrafficClass.SAMPLE_TEST],
                    }
                )
                content = (
                    "<|object_ref_start|>挖掘机<|object_ref_end|>"
                    "<|box_start|>(100,100),(500,500)<|box_end|>"
                    "<|object_ref_start|>安全帽<|object_ref_end|>"
                    "<|box_start|>(10,10),(15,15)<|box_end|>"
                )
                return httpx.Response(
                    200,
                    json={"choices": [{"finish_reason": "stop", "message": {"content": content}}]},
                )

            await engine.openai_client.aclose()
            engine.openai_client = OpenAIVisionClient(
                transport=httpx.MockTransport(sample_handler_id)
            )

            t1 = (
                await client.post(
                    "/api/targets",
                    headers=CSRF_HEADERS,
                    json={"name": "挖掘机", "group_name": "工程机械"},
                )
            ).json()["target_id"]
            t2 = (
                await client.post(
                    "/api/targets",
                    headers=CSRF_HEADERS,
                    json={"name": "安全帽", "group_name": "工程机械"},
                )
            ).json()["target_id"]

            tables_before = _snapshot_all_tables(app.state.database)

            # 1. Symlink escape MUST be rejected with 403!
            r_escape = await client.post(
                "/api/tasks/sample-test",
                headers=CSRF_HEADERS,
                json={
                    "video_paths": [str(escape_link)],
                    "target_ids": [t1],
                    "endpoint_ids": [ep_id],
                },
            )
            assert r_escape.status_code == 403

            # 2. Run 5-frame sample test on mixed video (2 black + 3 distinct scenes).
            r_ok = await client.post(
                "/api/tasks/sample-test",
                headers=CSRF_HEADERS,
                json={
                    "video_paths": [str(mixed_vid)],
                    "target_ids": [t1, t2],
                    "endpoint_ids": [ep_id],
                    "frame_interval_sec": 2.0,
                    "sample_count": 5,
                    "tile_mode": "FULL",
                },
            )
            assert r_ok.status_code == 200
            body = r_ok.json()
            assert body["extracted_count"] == 5
            assert body["skipped_blank_count"] == 2
            assert body["retained_count"] == 3

            # Exactly 3 model calls (ZERO calls for the 2 blank frames!) via SAMPLE_TEST!
            assert len(limiter_observations) == 3
            assert all(obs["auth"] == "Bearer sk-sample-secret-xyz" for obs in limiter_observations)
            assert all(obs["sample_in_flight"] >= 1 for obs in limiter_observations)

            retained_frames = [f for f in body["frames"] if f["preprocess_status"] == "RETAINED"]
            blank_frames = [f for f in body["frames"] if f["preprocess_status"] == "SKIPPED_BLANK"]
            assert len(retained_frames) == 3
            assert len(blank_frames) == 2
            assert all(f["endpoint_results"] == [] for f in blank_frames)
            for rf in retained_frames:
                assert rf["image_url"].startswith("data:image/jpeg;base64,")
                assert (rf["width"], rf["height"]) == (320, 240)
                ep_res = rf["endpoint_results"][0]
                assert ep_res["ok"] is True
                assert len(ep_res["valid_detections"]) == 1
                assert len(ep_res["filtered_detections"]) == 1
                assert ep_res["filtered_detections"][0]["filtered_reason"] == "TOO_SMALL"
                j_map = {j["name"]: j for j in ep_res["judgments"]}
                assert j_map["挖掘机"]["status"] == "PRESENT"
                assert j_map["安全帽"]["status"] == "UNJUDGED"
                assert j_map["安全帽"]["reasons"] == ["FILTERED_ONLY:TOO_SMALL"]

            # 3. Tamper secrets.json -> fail-closed with ZERO outbound HTTP requests!
            secrets_file = config.data_dir / "secrets.json"
            orig_secrets = secrets_file.read_text(encoding="utf-8")
            tampered = json.loads(orig_secrets)
            tampered["endpoints"][ep_id]["bound_base_url"] = "http://evil.fake/v1"
            secrets_file.write_text(json.dumps(tampered), encoding="utf-8")
            calls_before = len(limiter_observations)
            r_tampered = await client.post(
                "/api/tasks/sample-test",
                headers=CSRF_HEADERS,
                json={
                    "video_paths": [str(mixed_vid)],
                    "target_ids": [t1],
                    "endpoint_ids": [ep_id],
                    "sample_count": 3,
                },
            )
            assert r_tampered.status_code == 200
            for rf in r_tampered.json()["frames"]:
                if rf["preprocess_status"] == "RETAINED":
                    assert rf["endpoint_results"][0]["error_code"] == "CREDENTIAL_MISMATCH"
            assert len(limiter_observations) == calls_before
            secrets_file.write_text(orig_secrets, encoding="utf-8")

            # 4. Isolated temp folder MUST be completely cleaned up, and ZERO DB writes!
            assert list(config.tmp_dir.iterdir()) == []
            assert _snapshot_all_tables(app.state.database) == tables_before


@pytest.mark.asyncio
async def test_m7_03_delete_task_export_lock_and_cleanup(tmp_path: Path) -> None:
    video_root = tmp_path / "videos"
    video_path = _make_video(video_root / "clip.mp4", duration=2.0)
    config = Config(data_dir=tmp_path / "data")
    app = create_app(config)

    async def ok_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "[]"}}]},
        )

    async with app.router.lifespan_context(app):
        engine = app.state.task_engine
        await engine.openai_client.aclose()
        engine.openai_client = OpenAIVisionClient(transport=httpx.MockTransport(ok_handler))

        with app.state.database.write_tx() as conn:
            set_setting(conn, "allowed_video_roots", [str(video_root)])
            _seed_endpoint(conn, "ep_1", base_url="http://ep1.fake/v1")
            _seed_target(conn, "t_1", "挖掘机")

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            task_id = (
                await client.post(
                    "/api/tasks",
                    headers=CSRF_HEADERS,
                    json={
                        "name": "Delete Lock Test",
                        "video_paths": [str(video_path)],
                        "target_ids": ["t_1"],
                        "endpoint_ids": ["ep_1"],
                    },
                )
            ).json()["task_id"]

            await client.post(f"/api/tasks/{task_id}/start", headers=CSRF_HEADERS)
            await engine.wait_until_idle(timeout=15.0)
            task_frames_dir = config.frames_dir / task_id
            assert task_frames_dir.is_dir()

            # Simulate active export lock -> DELETE MUST return 409!
            app.state.active_exports[task_id] = 1
            r_locked = await client.delete(f"/api/tasks/{task_id}", headers=CSRF_HEADERS)
            assert r_locked.status_code == 409
            assert task_frames_dir.is_dir()

            # Release export lock -> DELETE succeeds 204 and cleans frames/<task_id>/!
            app.state.active_exports.pop(task_id, None)
            r_del = await client.delete(f"/api/tasks/{task_id}", headers=CSRF_HEADERS)
            assert r_del.status_code == 204
            assert not task_frames_dir.exists()
            assert (await client.get(f"/api/tasks/{task_id}")).status_code == 404


@pytest.mark.asyncio
async def test_m7_06_low_disk_auto_pause_start_refusal_and_enospc_handling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    video_root = tmp_path / "videos"
    video_path = _make_video(video_root / "clip.mp4", duration=2.0)
    config = Config(data_dir=tmp_path / "data")
    app = create_app(config)

    async with app.router.lifespan_context(app):
        engine = app.state.task_engine
        with app.state.database.write_tx() as conn:
            set_setting(conn, "allowed_video_roots", [str(video_root)])
            set_setting(conn, "min_free_disk_gb", 10.0)
            _seed_endpoint(conn, "ep_1", base_url="http://ep1.fake/v1")
            _seed_target(conn, "t_1", "挖掘机")

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            task_id = (
                await client.post(
                    "/api/tasks",
                    headers=CSRF_HEADERS,
                    json={
                        "name": "Low Disk Test",
                        "video_paths": [str(video_path)],
                        "target_ids": ["t_1"],
                        "endpoint_ids": ["ep_1"],
                    },
                )
            ).json()["task_id"]

            # Simulate free disk 1 GB < 10 GB threshold -> start MUST fail 507!
            low_usage = _DiskUsage(100 * 1024**3, 99 * 1024**3, 1 * 1024**3)
            monkeypatch.setattr(shutil, "disk_usage", lambda _path: low_usage)
            r_low = await client.post(f"/api/tasks/{task_id}/start", headers=CSRF_HEADERS)
            assert r_low.status_code == 507

            # Restore plenty of space for start, then drop disk mid-preprocessing -> auto-pause!
            ok_usage = _DiskUsage(100 * 1024**3, 10 * 1024**3, 90 * 1024**3)
            calls = [0]

            def drop_after_start(_path: Any) -> Any:
                calls[0] += 1
                return ok_usage if calls[0] == 1 else low_usage

            monkeypatch.setattr(shutil, "disk_usage", drop_after_start)
            r_start = await client.post(f"/api/tasks/{task_id}/start", headers=CSRF_HEADERS)
            assert r_start.status_code == 200
            await engine.wait_until_idle(timeout=15.0)
            st = (await client.get(f"/api/tasks/{task_id}")).json()
            assert st["status"] == "PAUSED"
            assert st["pause_reason"] == "LOW_DISK_SPACE"

            # Now test ENOSPC during persist -> cleans tmp/, sets app.state.enospc=True, pauses!
            monkeypatch.setattr(shutil, "disk_usage", lambda _path: ok_usage)
            (config.tmp_dir / "leftover_tmp.jpg").write_bytes(b"tmp")

            from frame_labeler.scheduler import engine as engine_mod

            def raise_enospc(*_args: Any, **_kwargs: Any) -> None:
                raise OSError(errno.ENOSPC, "No space left on device")

            monkeypatch.setattr(engine_mod, "persist_frame_immutable", raise_enospc)
            r_res = await client.post(f"/api/tasks/{task_id}/resume", headers=CSRF_HEADERS)
            assert r_res.status_code == 200
            await engine.wait_until_idle(timeout=15.0)

            assert app.state.enospc is True
            assert list(config.tmp_dir.iterdir()) == []
            st2 = (await client.get(f"/api/tasks/{task_id}")).json()
            assert st2["status"] == "PAUSED"
            assert st2["pause_reason"] == "ENOSPC"
            sys_status = (await client.get("/api/system/status")).json()
            assert sys_status["disk_warning"] == "ENOSPC"

            # While app.state.enospc is True, resume MUST be refused with 507!
            r_blocked = await client.post(f"/api/tasks/{task_id}/resume", headers=CSRF_HEADERS)
            assert r_blocked.status_code == 507


@pytest.mark.asyncio
async def test_m7_07_sse_events_and_new_frontend_assets(tmp_path: Path) -> None:
    video_root = tmp_path / "videos"
    video_path = _make_video(video_root / "clip.mp4", duration=2.0)
    app = create_app(Config(data_dir=tmp_path / "data"))

    async with app.router.lifespan_context(app):
        with app.state.database.write_tx() as conn:
            set_setting(conn, "allowed_video_roots", [str(video_root)])
            _seed_endpoint(conn, "ep_1", base_url="http://ep1.fake/v1")
            _seed_target(conn, "t_1", "挖掘机")

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. Unknown task -> 404 on /events!
            assert (await client.get("/api/tasks/nonexistent/events")).status_code == 404

            task_id = (
                await client.post(
                    "/api/tasks",
                    headers=CSRF_HEADERS,
                    json={
                        "name": "SSE Monitor Test",
                        "video_paths": [str(video_path)],
                        "target_ids": ["t_1"],
                        "endpoint_ids": ["ep_1"],
                    },
                )
            ).json()["task_id"]

            # 2. Stream 2 monitor events via SSE and verify structured payload.
            sse_resp = await client.get(
                f"/api/tasks/{task_id}/events",
                params={"interval_ms": 100, "max_events": 2},
            )
            assert sse_resp.status_code == 200
            assert "text/event-stream" in sse_resp.headers["content-type"]
            body = sse_resp.text
            assert "retry: 2000" in body
            data_lines = [
                line[len("data: ") :]
                for line in body.splitlines()
                if line.startswith("data: ")
            ]
            assert len(data_lines) == 2
            payload = json.loads(data_lines[0])
            assert payload["task_id"] == task_id
            assert "funnel" in payload
            assert "endpoints" in payload
            assert "system" in payload
            assert payload["endpoints"][0]["endpoint_id"] == "ep_1"
            assert payload["endpoints"][0]["config_drift"] is False

            # 3. Verify all 5-tab static assets serve cleanly with zero banned DOM APIs.
            for asset in (
                "/",
                "/styles/app.css",
                "/js/main.js",
                "/js/pages/tasks.js",
                "/js/pages/workspace.js",
            ):
                resp = await client.get(asset)
                assert resp.status_code == 200, asset
                for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
                    assert banned not in resp.text, f"{banned} in {asset}"
            html = (await client.get("/")).text
            assert 'id="tasks-panel"' in html
            assert 'id="workspace-panel"' in html


@pytest.mark.asyncio
async def test_m6_all_three_parsers_through_task_engine(tmp_path: Path) -> None:
    """Verify wevisone_token, json_bbox, and json_cls (including omission->UNJUDGED) in engine."""
    video_root = tmp_path / "videos"
    video_path = _make_video(video_root / "clip.mp4", duration=2.0, size="320x240")
    app = create_app(Config(data_dir=tmp_path / "data"))

    async def multi_parser_handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host == "wv.fake":
            text = (
                "<|object_ref_start|>挖掘机<|object_ref_end|>"
                "<|box_start|>(100,100),(500,500)<|box_end|>"
            )
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "stop", "message": {"content": text}}]},
            )
        if host == "cls-ok.fake":
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "content": json.dumps(
                                    {"挖掘机": True, "吊车": False}, ensure_ascii=False
                                )
                            },
                        }
                    ]
                },
            )
        # cls-omit.fake omits "吊车" -> MUST trigger PARSE_ERROR -> UNJUDGED (NEVER NEGATIVE)!
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps({"挖掘机": True}, ensure_ascii=False)},
                    }
                ]
            },
        )

    async with app.router.lifespan_context(app):
        engine = app.state.task_engine
        await engine.openai_client.aclose()
        engine.openai_client = OpenAIVisionClient(
            transport=httpx.MockTransport(multi_parser_handler)
        )

        with app.state.database.write_tx() as conn:
            set_setting(conn, "allowed_video_roots", [str(video_root)])
            _seed_endpoint(
                conn,
                "ep_wv",
                base_url="http://wv.fake/v1",
                mode="DETECTION",
                parser_profile="wevisone_token",
            )
            _seed_endpoint(
                conn,
                "ep_cls_ok",
                base_url="http://cls-ok.fake/v1",
                mode="CLASSIFICATION",
                parser_profile="json_cls",
            )
            _seed_endpoint(
                conn,
                "ep_cls_omit",
                base_url="http://cls-omit.fake/v1",
                mode="CLASSIFICATION",
                parser_profile="json_cls",
            )
            _seed_target(conn, "t1", "挖掘机", "工程机械")
            _seed_target(conn, "t2", "吊车", "工程机械")

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # A. wevisone_token with GRID_2X2
            twv = (
                await client.post(
                    "/api/tasks",
                    headers=CSRF_HEADERS,
                    json={
                        "name": "WeVisOne Task",
                        "video_paths": [str(video_path)],
                        "target_ids": ["t1", "t2"],
                        "endpoint_ids": ["ep_wv"],
                        "tile_mode": "GRID_2X2",
                    },
                )
            ).json()["task_id"]
            await client.post(f"/api/tasks/{twv}/start", headers=CSRF_HEADERS)
            await engine.wait_until_idle(timeout=15.0)
            frames_wv = (await client.get(f"/api/tasks/{twv}/frames")).json()["items"]
            t_map = {t["target_id"]: t for t in frames_wv[0]["targets"]}
            assert t_map["t1"]["status"] == "PRESENT"
            assert t_map["t2"]["status"] == "ABSENT"

            # B. json_cls complete boolean answers
            tcls = (
                await client.post(
                    "/api/tasks",
                    headers=CSRF_HEADERS,
                    json={
                        "name": "CLS OK Task",
                        "video_paths": [str(video_path)],
                        "target_ids": ["t1", "t2"],
                        "endpoint_ids": ["ep_cls_ok"],
                    },
                )
            ).json()["task_id"]
            await client.post(f"/api/tasks/{tcls}/start", headers=CSRF_HEADERS)
            await engine.wait_until_idle(timeout=15.0)
            frames_cls = (await client.get(f"/api/tasks/{tcls}/frames")).json()["items"]
            t_map_cls = {t["target_id"]: t for t in frames_cls[0]["targets"]}
            assert t_map_cls["t1"]["status"] == "PRESENT"
            assert t_map_cls["t2"]["status"] == "ABSENT"

            # C. json_cls omitting target -> C-09: retries exhausted -> UNJUDGED (never NEGATIVE!)
            tomit = (
                await client.post(
                    "/api/tasks",
                    headers=CSRF_HEADERS,
                    json={
                        "name": "CLS Omit Task",
                        "video_paths": [str(video_path)],
                        "target_ids": ["t1", "t2"],
                        "endpoint_ids": ["ep_cls_omit"],
                        "max_retries": 1,
                    },
                )
            ).json()["task_id"]
            await client.post(f"/api/tasks/{tomit}/start", headers=CSRF_HEADERS)
            await engine.wait_until_idle(timeout=15.0)
            mon_omit = (await client.get(f"/api/tasks/{tomit}/monitor")).json()
            assert mon_omit["status"] == "COMPLETED_WITH_FAILURES"
            frames_omit = (await client.get(f"/api/tasks/{tomit}/frames")).json()["items"]
            t_map_omit = {t["target_id"]: t for t in frames_omit[0]["targets"]}
            assert t_map_omit["t1"]["status"] == "UNJUDGED"
            assert t_map_omit["t2"]["status"] == "UNJUDGED"
            assert t_map_omit["t2"]["csv_value"] == ""
            assert "PARSE_ERROR" in t_map_omit["t2"]["reasons"]

            # Keep Pillow import exercised for frame validation sanity
            assert Image is not None


@pytest.mark.asyncio
async def test_m7_01_endpoint_spec_validation_and_mixed_spec_nms_fallback(
    tmp_path: Path,
) -> None:
    """Verify M7-01 same-spec 400 / mixed-spec warning + mixed-spec NMS ignores confidence."""
    video_root = tmp_path / "videos"
    video_path = _make_video(video_root / "clip.mp4", duration=2.0, size="400x400")
    app = create_app(Config(data_dir=tmp_path / "data"))

    async with app.router.lifespan_context(app):
        db = app.state.database
        with db.write_tx() as conn:
            set_setting(conn, "allowed_video_roots", [str(video_root)])
            _seed_endpoint(
                conn,
                "ep_a",
                base_url="http://epa.fake/v1",
                model="model-a",
                max_image_edge=1024,
            )
            _seed_endpoint(
                conn,
                "ep_b",
                base_url="http://epb.fake/v1",
                model="model-a",
                max_image_edge=2048,
            )
            _seed_endpoint(
                conn,
                "ep_cls",
                base_url="http://cls.fake/v1",
                mode="CLASSIFICATION",
                model="model-a",
                parser_profile="json_cls",
            )
            _seed_target(conn, "t1", "挖掘机", "工程机械")

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Cross-mode -> 400 even with allow_mixed_endpoints=True.
            r_cross = await client.post(
                "/api/tasks",
                headers=CSRF_HEADERS,
                json={
                    "name": "cross",
                    "video_paths": [str(video_path)],
                    "target_ids": ["t1"],
                    "endpoint_ids": ["ep_a", "ep_cls"],
                    "allow_mixed_endpoints": True,
                },
            )
            assert r_cross.status_code == 400

            # Same-mode different max_image_edge -> 400 by default.
            r_default = await client.post(
                "/api/tasks",
                headers=CSRF_HEADERS,
                json={
                    "name": "diff-edge-default",
                    "video_paths": [str(video_path)],
                    "target_ids": ["t1"],
                    "endpoint_ids": ["ep_a", "ep_b"],
                    "allow_mixed_endpoints": False,
                },
            )
            assert r_default.status_code == 400

            # Same-mode different max_image_edge with allow_mixed_endpoints=True -> 201 + warning!
            r_mixed = await client.post(
                "/api/tasks",
                headers=CSRF_HEADERS,
                json={
                    "name": "diff-edge-mixed",
                    "video_paths": [str(video_path)],
                    "target_ids": ["t1"],
                    "endpoint_ids": ["ep_a", "ep_b"],
                    "tile_mode": "GRID_2X2",
                    "allow_mixed_endpoints": True,
                },
            )
            assert r_mixed.status_code == 201
            body = r_mixed.json()
            assert body["allow_mixed_endpoints"] is True
            assert len(body["warnings"]) == 1
            task_id = body["task_id"]

            # Seed overlapping detections from ep_a (edge=1024, conf=0.99, touches_edge=1)
            # and ep_b (edge=2048, conf=0.50, touches_edge=0) -> mixed max_image_edge means
            # confidence is NOT comparable, so touches_tile_edge=0 (ep_b) MUST win NMS!
            with db.write_tx() as conn:
                now = utc_now()
                vid = conn.execute(
                    "SELECT video_id FROM videos WHERE task_id = ?", (task_id,)
                ).fetchone()["video_id"]
                fid = conn.execute(
                    """
                    INSERT INTO frames (task_id, video_id, frame_index_in_video, file_name,
                                        target_t_ms, width, height, preprocess_status,
                                        created_at, updated_at)
                    VALUES (?, ?, 0, 'mixed_1_t1000.jpg', 1000, 400, 400, 'RETAINED', ?, ?)
                    """,
                    (task_id, vid, now, now),
                ).lastrowid
                b0 = conn.execute(
                    """
                    INSERT INTO frame_batches (
                        task_id, frame_id, tile_index, batch_index, target_ids_json,
                        result_revision, is_active, lease_version, endpoint_id,
                        actual_model, actual_parser_profile, status,
                        retry_count, reclaim_count, created_at, updated_at
                    )
                    VALUES (?, ?, 0, 0, '["t1"]', 1, 1, 1, 'ep_a', 'model-a', 'json_bbox',
                            'SUCCEEDED', 0, 0, ?, ?)
                    """,
                    (task_id, fid, now, now),
                ).lastrowid
                b1 = conn.execute(
                    """
                    INSERT INTO frame_batches (
                        task_id, frame_id, tile_index, batch_index, target_ids_json,
                        result_revision, is_active, lease_version, endpoint_id,
                        actual_model, actual_parser_profile, status,
                        retry_count, reclaim_count, created_at, updated_at
                    )
                    VALUES (?, ?, 1, 0, '["t1"]', 1, 1, 1, 'ep_b', 'model-a', 'json_bbox',
                            'SUCCEEDED', 0, 0, ?, ?)
                    """,
                    (task_id, fid, now, now),
                ).lastrowid
                d_edge = conn.execute(
                    """
                    INSERT INTO detections (
                        task_id, frame_id, tile_index, batch_id, result_revision, target_id,
                        x, y, w, h, confidence, touches_tile_edge, filtered_reason,
                        suppressed_by, endpoint_id, created_at
                    )
                    VALUES (?, ?, 0, ?, 1, 't1', 100.0, 100.0, 50.0, 50.0, 0.99, 1, NULL,
                            NULL, 'ep_a', ?)
                    """,
                    (task_id, fid, b0, now),
                ).lastrowid
                d_clean = conn.execute(
                    """
                    INSERT INTO detections (
                        task_id, frame_id, tile_index, batch_id, result_revision, target_id,
                        x, y, w, h, confidence, touches_tile_edge, filtered_reason,
                        suppressed_by, endpoint_id, created_at
                    )
                    VALUES (?, ?, 1, ?, 1, 't1', 101.0, 101.0, 48.0, 48.0, 0.50, 0, NULL,
                            NULL, 'ep_b', ?)
                    """,
                    (task_id, fid, b1, now),
                ).lastrowid

                from frame_labeler.db.repositories import recompute_frame_aggregates

                recompute_frame_aggregates(conn, int(fid), ["t1"])
                rows = dict(
                    conn.execute(
                        "SELECT detection_id, suppressed_by FROM detections WHERE frame_id = ?",
                        (fid,),
                    ).fetchall()
                )
                assert rows[d_clean] is None
                assert rows[d_edge] == d_clean


@pytest.mark.asyncio
async def test_m7_03_retry_failed_api_and_m7_04_view_affinity_and_sqlite_full(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify retry-failed E2E, view-affinity distinct claiming, and SQLITE_FULL pause."""
    video_root = tmp_path / "videos"
    video_path = _make_video(video_root / "clip.mp4", duration=2.0, size="320x240")
    config = Config(data_dir=tmp_path / "data")
    app = create_app(config)

    fail_first = True

    async def flaky_handler(request: httpx.Request) -> httpx.Response:
        if fail_first:
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "length", "message": {"content": "["}}]},
            )
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "[]"}}]},
        )

    async with app.router.lifespan_context(app):
        engine = app.state.task_engine
        await engine.openai_client.aclose()
        engine.openai_client = OpenAIVisionClient(transport=httpx.MockTransport(flaky_handler))

        db = app.state.database
        with db.write_tx() as conn:
            set_setting(conn, "allowed_video_roots", [str(video_root)])
            _seed_endpoint(conn, "ep_1", base_url="http://ep1.fake/v1")
            _seed_endpoint(conn, "ep_2", base_url="http://ep2.fake/v1")
            _seed_target(conn, "t1", "挖掘机", "工程机械")

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            task_id = (
                await client.post(
                    "/api/tasks",
                    headers=CSRF_HEADERS,
                    json={
                        "name": "Retry Failed & Affinity",
                        "video_paths": [str(video_path)],
                        "target_ids": ["t1"],
                        "endpoint_ids": ["ep_1", "ep_2"],
                        "tile_mode": "GRID_2X2",
                        "max_retries": 0,
                    },
                )
            ).json()["task_id"]

            # First run: all 4 tile batches fail terminally with TRUNCATED.
            await client.post(f"/api/tasks/{task_id}/start", headers=CSRF_HEADERS)
            await engine.wait_until_idle(timeout=15.0)
            mon1 = (await client.get(f"/api/tasks/{task_id}/monitor")).json()
            assert mon1["status"] == "COMPLETED_WITH_FAILURES"
            assert mon1["counts"]["batches"]["FAILED"] == 4

            # Call retry-failed -> supersedes 4 FAILED batches, creates 4 fresh PENDING!
            r1 = await client.post(f"/api/tasks/{task_id}/retry-failed", headers=CSRF_HEADERS)
            assert r1.status_code == 200
            assert r1.json()["retried_batches"] == 4
            assert r1.json()["status"] == "PAUSED"

            # Repeat retry-failed -> idempotent 0!
            r2 = await client.post(f"/api/tasks/{task_id}/retry-failed", headers=CSRF_HEADERS)
            assert r2.status_code == 200
            assert r2.json()["retried_batches"] == 0

            # Verify view-affinity: ep_1 claims tile 0, then healthy ep_2 claims distinct tile 1!
            with db.write_tx() as conn:
                conn.execute(
                    "UPDATE tasks SET status = 'RUNNING', run_epoch = 99 WHERE task_id = ?",
                    (task_id,),
                )
            snap = (await client.get(f"/api/tasks/{task_id}")).json()["snapshot"]
            engine.dispatcher.clear_task_affinity(["ep_1", "ep_2"])
            l_ep1 = engine.dispatcher.acquire_lease(
                task_id=task_id, expected_run_epoch=99, endpoint_snapshot=snap["endpoints"][0]
            )
            l_ep2 = engine.dispatcher.acquire_lease(
                task_id=task_id, expected_run_epoch=99, endpoint_snapshot=snap["endpoints"][1]
            )
            assert l_ep1 is not None and l_ep2 is not None
            assert (l_ep1.frame_id, l_ep1.tile_index) != (l_ep2.frame_id, l_ep2.tile_index)

            # Put back to PAUSED and verify SQLITE_FULL during commit trips app.state.enospc!
            engine.state_machine.pause_task(task_id, reason="USER_PAUSED")
            fail_first = False
            orig_commit = engine.dispatcher.commit_success

            def raise_sqlite_full(*_args: Any, **_kwargs: Any) -> bool:
                raise sqlite3.OperationalError("database or disk is full")

            monkeypatch.setattr(engine.dispatcher, "commit_success", raise_sqlite_full)
            (config.tmp_dir / "pending_tmp.jpg").write_bytes(b"tmp")
            await client.post(f"/api/tasks/{task_id}/resume", headers=CSRF_HEADERS)
            await engine.wait_until_idle(timeout=15.0)
            assert app.state.enospc is True
            assert list(config.tmp_dir.iterdir()) == []
            st_full = (await client.get(f"/api/tasks/{task_id}")).json()
            assert st_full["status"] == "PAUSED"
            assert st_full["pause_reason"] == "ENOSPC"

            # Restore commit & clear enospc -> resume completes all 4 batches!
            monkeypatch.setattr(engine.dispatcher, "commit_success", orig_commit)
            app.state.enospc = False
            await client.post(f"/api/tasks/{task_id}/resume", headers=CSRF_HEADERS)
            await engine.wait_until_idle(timeout=15.0)
            st_done = (await client.get(f"/api/tasks/{task_id}")).json()
            assert st_done["status"] == "COMPLETED"
            assert st_done["counts"]["batches"]["SUCCEEDED"] == 4

