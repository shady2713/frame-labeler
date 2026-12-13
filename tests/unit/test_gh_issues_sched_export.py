"""Comprehensive regression tests for GitHub Issues Partition C (14 backend issues).

Covers: #7 (+ #23 health contract), #9 (engine layer), #10, #11, #12 (backend),
#13 (backend), #15, #18, #19, #20, #25, #28, #30, #31.
"""

from __future__ import annotations

import asyncio
import errno
import gc
import hashlib
import io
import json
import os
import shutil
import sqlite3
import tracemalloc
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

from frame_labeler import SERVICE_NAME, __version__
from frame_labeler.api.app import create_app
from frame_labeler.config import Config, utc_now
from frame_labeler.db.connection import Database
from frame_labeler.db.migrations import migrate
from frame_labeler.db.repositories import recompute_frame_aggregates, set_setting
from frame_labeler.export import planner as planner_module
from frame_labeler.export.planner import (
    ExportMode,
    ExportOptions,
    build_export_plan_from_snapshot,
    frame_file_name,
    run_task_export,
)
from frame_labeler.export.writers import verify_export_pack
from frame_labeler.export.yolo import _read_yolo_yaml
from frame_labeler.inference.guardrails import ViewJudgment
from frame_labeler.inference.limiter import EndpointLimiterPool, TrafficClass
from frame_labeler.inference.openai_client import OpenAIVisionClient
from frame_labeler.media import video_probe
from frame_labeler.media.extractor import ExtractedFrame
from frame_labeler.media.video_probe import FileStatSnapshot, VideoProbeResult
from frame_labeler.playground import service as playground_service_module
from frame_labeler.playground.service import PlaygroundService
from frame_labeler.scheduler import engine as engine_module
from frame_labeler.scheduler.batching import build_task_snapshot
from frame_labeler.scheduler.dispatcher import BatchDispatcher
from frame_labeler.scheduler.engine import TaskEngine
from frame_labeler.scheduler.state_machine import ServiceShuttingDownError

CSRF_HEADERS = {
    "Origin": "http://testserver",
    "X-Requested-With": SERVICE_NAME,
}


def _prepare_db(tmp_path: Path) -> tuple[Config, Database]:
    config = Config(data_dir=tmp_path / "data")
    config.prepare_directories()
    db = Database(config.database_path)
    migrate(db)
    return config, db


def _write_jpeg(
    path: Path,
    width: int = 160,
    height: int = 120,
    color: tuple[int, int, int] = (40, 120, 180),
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (width, height), color)
    img.save(path, format="JPEG", quality=90)
    return path


def _make_jpeg_bytes(
    width: int = 200,
    height: int = 200,
    color: tuple[int, int, int] = (70, 110, 150),
) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="JPEG", quality=92)
    return buf.getvalue()


class _FakeUpload:
    def __init__(self, filename: str, data: bytes) -> None:
        self.filename = filename
        self._buf = io.BytesIO(data)

    async def read(self, size: int = -1) -> bytes:
        return self._buf.read(size)


def _seed_endpoint(
    conn: sqlite3.Connection,
    endpoint_id: str = "ep_1",
    *,
    name: str | None = None,
    base_url: str | None = None,
    model: str = "demo-vl",
    mode: str = "DETECTION",
    parser_profile: str = "json_bbox",
    max_concurrency: int = 4,
    config_version: int = 1,
) -> dict[str, Any]:
    now = utc_now()
    ep_name = name or f"Node {endpoint_id}"
    ep_url = base_url or f"http://{endpoint_id}.local/v1"
    conn.execute(
        """
        INSERT INTO endpoints (
            endpoint_id, name, base_url, model, mode, parser_profile,
            max_concurrency, timeout_sec, max_image_edge, config_version,
            enabled, archived, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, 30, 0, ?, 1, 0, ?, ?)
        """,
        (
            endpoint_id,
            ep_name,
            ep_url,
            model,
            mode,
            parser_profile,
            max_concurrency,
            config_version,
            now,
            now,
        ),
    )
    return {
        "endpoint_id": endpoint_id,
        "name": ep_name,
        "base_url": ep_url,
        "model": model,
        "mode": mode,
        "parser_profile": parser_profile,
        "max_concurrency": max_concurrency,
        "timeout_sec": 30,
        "max_image_edge": 0,
        "config_version": config_version,
    }


def _seed_target(
    conn: sqlite3.Connection,
    target_id: str,
    name: str,
    *,
    group_name: str = "默认分组",
    description: str = "",
) -> dict[str, Any]:
    now = utc_now()
    conn.execute(
        """
        INSERT INTO targets (
            target_id, name, group_name, description, archived, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, 0, ?, ?)
        """,
        (target_id, name, group_name, description, now, now),
    )
    return {
        "target_id": target_id,
        "name": name,
        "group_name": group_name,
        "description": description,
    }


def _seed_task_with_frame_and_batches(
    config: Config,
    db: Database,
    *,
    task_id: str = "task_1",
    task_name: str = "Test Task",
    status: str = "QUEUED",
    run_epoch: int = 0,
    endpoints: list[dict[str, Any]] | None = None,
    targets: list[dict[str, Any]] | None = None,
    tile_mode: str = "FULL",
    tile_overlap: float = 0.15,
    frame_interval_sec: float = 2.0,
    batch_size: int = 4,
    max_retries: int = 0,
    guardrails: dict[str, Any] | None = None,
    blank_filter: dict[str, Any] | None = None,
    dedup: dict[str, Any] | None = None,
    num_frames: int = 1,
    batch_status: str = "PENDING",
    extra_snapshot_fields: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[int], list[int]]:
    now = utc_now()
    video_sha = hashlib.sha256(f"video-{task_id}".encode("ascii")).hexdigest()
    frame_ids: list[int] = []
    batch_ids: list[int] = []

    with db.write_tx() as conn:
        eps = endpoints
        if eps is None:
            eps = [_seed_endpoint(conn, "ep_1")]
        tgs = targets
        if tgs is None:
            tgs = [_seed_target(conn, "t_1", "车辆")]

        snapshot = build_task_snapshot(
            mode=str(eps[0]["mode"]),
            frame_interval_sec=frame_interval_sec,
            tile_mode=tile_mode,
            tile_overlap=tile_overlap,
            batch_size=batch_size,
            endpoints=eps,
            targets=tgs,
            blank_filter=blank_filter or {"enabled": True, "preset": "standard"},
            dedup=dedup or {"enabled": True, "scope": "task", "preset": "standard"},
            guardrails=guardrails or {},
            max_retries=max_retries,
            endpoint_cooldown_sec=60,
        )
        if extra_snapshot_fields:
            snapshot.update(extra_snapshot_fields)

        conn.execute(
            """
            INSERT INTO tasks (
                task_id, name, status, run_epoch, snapshot_json, endpoint_ids_json,
                allow_mixed_endpoints, estimated_requests, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
            """,
            (
                task_id,
                task_name,
                status,
                run_epoch,
                json.dumps(snapshot, ensure_ascii=False),
                json.dumps([ep["endpoint_id"] for ep in eps], ensure_ascii=False),
                num_frames,
                now,
                now,
            ),
        )
        video_id = f"vid_{task_id}"
        conn.execute(
            """
            INSERT INTO videos (
                video_id, task_id, sort_order, source_path, sha256,
                duration_ms, status, created_at, updated_at
            )
            VALUES (?, ?, 0, ?, ?, 5000, 'DONE', ?, ?)
            """,
            (video_id, task_id, f"/videos/{task_id}.mp4", video_sha, now, now),
        )

        tile_counts = {"FULL": 1, "GRID_2X2": 4, "GRID_3X3": 9}
        num_tiles = tile_counts[tile_mode]
        for idx in range(num_frames):
            t_ms = idx * 1000
            cur = conn.execute(
                """
                INSERT INTO frames (
                    task_id, video_id, frame_index_in_video, file_name, target_t_ms,
                    actual_pts_ms, width, height, preprocess_status, inference_status,
                    result_revision, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, 160, 120, 'RETAINED', ?, 1, ?, ?)
                """,
                (
                    task_id,
                    video_id,
                    idx,
                    f"tmp_{task_id}_{idx}.jpg",
                    t_ms,
                    t_ms,
                    "COMPLETE" if batch_status == "SUCCEEDED" else "PENDING",
                    now,
                    now,
                ),
            )
            fid = int(cur.lastrowid)
            fname = frame_file_name(video_sha, fid, t_ms)
            conn.execute(
                "UPDATE frames SET file_name = ? WHERE frame_id = ?",
                (fname, fid),
            )
            fpath = _write_jpeg(config.frames_dir / task_id / fname, 160, 120)
            os.chmod(fpath, 0o444)
            frame_ids.append(fid)

            for tile_idx in range(num_tiles):
                for plan_entry in snapshot["batch_plan"]:
                    bcur = conn.execute(
                        """
                        INSERT INTO frame_batches (
                            task_id, frame_id, tile_index, batch_index, target_ids_json,
                            result_revision, is_active, lease_version, status,
                            retry_count, reclaim_count, endpoint_id, actual_model,
                            actual_parser_profile, created_at, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, 1, 1, 0, ?, 0, 0, ?, ?, ?, ?, ?)
                        """,
                        (
                            task_id,
                            fid,
                            tile_idx,
                            int(plan_entry["batch_index"]),
                            json.dumps(plan_entry["target_ids"], ensure_ascii=False),
                            batch_status,
                            eps[0]["endpoint_id"] if batch_status == "SUCCEEDED" else None,
                            eps[0]["model"] if batch_status == "SUCCEEDED" else None,
                            eps[0]["parser_profile"] if batch_status == "SUCCEEDED" else None,
                            now,
                            now,
                        ),
                    )
                    batch_ids.append(int(bcur.lastrowid))
    return snapshot, frame_ids, batch_ids


# ---------------------------------------------------------------------------
# Issue #7 (+ #23 health contract): Shutdown gate blocks start/resume + 503 health
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_issue07_and_23_shutdown_gates_start_resume_and_health_503(
    tmp_path: Path,
) -> None:
    shutdown_callbacks: list[int] = []
    config = Config(data_dir=tmp_path / "data")
    app = create_app(config, request_shutdown=lambda: shutdown_callbacks.append(1))

    runner_entered = asyncio.Event()
    allow_runner_exit = asyncio.Event()

    async with app.router.lifespan_context(app):
        db = app.state.database
        engine = app.state.task_engine

        async def _slow_vision(_req: httpx.Request) -> httpx.Response:
            runner_entered.set()
            await allow_runner_exit.wait()
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "stop", "message": {"content": "[]"}}]},
            )

        await engine.openai_client.aclose()
        engine.openai_client = OpenAIVisionClient(transport=httpx.MockTransport(_slow_vision))

        _seed_task_with_frame_and_batches(
            config, db, task_id="task_run", status="QUEUED", run_epoch=0
        )
        with db.write_tx() as conn:
            now = utc_now()
            snap_row = conn.execute(
                "SELECT snapshot_json FROM tasks WHERE task_id = 'task_run'"
            ).fetchone()
            conn.execute(
                """
                INSERT INTO tasks (
                    task_id, name, status, run_epoch, snapshot_json, endpoint_ids_json,
                    allow_mixed_endpoints, estimated_requests, created_at, updated_at
                )
                VALUES ('task_queued', 'Queued Task', 'QUEUED', 0, ?, '["ep_1"]', 0, 0, ?, ?)
                """,
                (snap_row["snapshot_json"], now, now),
            )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Healthy state: /api/health returns service/version/pid/data_dir_id with HTTP 200.
            h_ok = await client.get("/api/health")
            assert h_ok.status_code == 200
            h_ok_body = h_ok.json()
            assert h_ok_body["service"] == SERVICE_NAME
            assert h_ok_body["version"] == __version__
            assert h_ok_body["pid"] == os.getpid()
            assert isinstance(h_ok_body["data_dir_id"], str) and len(h_ok_body["data_dir_id"]) == 16
            assert set(h_ok_body.keys()) == {"service", "version", "pid", "data_dir_id"}

            r_start = await client.post("/api/tasks/task_run/start", headers=CSRF_HEADERS)
            assert r_start.status_code == 200
            await asyncio.wait_for(runner_entered.wait(), timeout=5.0)

            # Concurrently trigger shutdown and attempt start/resume!
            shutdown_task = asyncio.create_task(
                client.post("/api/system/shutdown", headers=CSRF_HEADERS)
            )
            resume_task = asyncio.create_task(
                client.post("/api/tasks/task_run/resume", headers=CSRF_HEADERS)
            )
            start_other_task = asyncio.create_task(
                client.post("/api/tasks/task_queued/start", headers=CSRF_HEADERS)
            )

            r_shutdown, r_resume, r_start_other = await asyncio.gather(
                shutdown_task, resume_task, start_other_task
            )
            assert r_shutdown.status_code == 200
            assert r_shutdown.json()["status"] == "shutting_down"
            assert r_resume.status_code in (409, 503)
            assert r_start_other.status_code == 503

            # Once shutdown started, /api/health returns 503 with status=shutting_down (#23/#67).
            h_down = await client.get("/api/health")
            assert h_down.status_code == 503
            h_down_body = h_down.json()
            assert h_down_body == {
                "service": SERVICE_NAME,
                "version": __version__,
                "pid": os.getpid(),
                "data_dir_id": h_ok_body["data_dir_id"],
                "status": "shutting_down",
            }

            # Subsequent resume/start MUST fail 503 and generate zero new leases.
            r_resume_after = await client.post("/api/tasks/task_run/resume", headers=CSRF_HEADERS)
            assert r_resume_after.status_code == 503
            with pytest.raises(ServiceShuttingDownError):
                await engine.resume_task("task_run")
            with pytest.raises(ServiceShuttingDownError):
                await engine.start_task("task_queued")

            with db.read_snapshot() as conn:
                active_tasks = conn.execute(
                    "SELECT task_id FROM tasks WHERE status IN ('PREPROCESSING', 'RUNNING')"
                ).fetchall()
                running_batches = conn.execute(
                    "SELECT batch_id FROM frame_batches WHERE status = 'RUNNING' AND is_active = 1"
                ).fetchall()
                task_row = conn.execute(
                    "SELECT status, pause_reason FROM tasks WHERE task_id = 'task_run'"
                ).fetchone()
            assert active_tasks == []
            assert running_batches == []
            assert tuple(task_row) == ("PAUSED", "SERVER_SHUTDOWN")
            assert shutdown_callbacks == [1]


@pytest.mark.asyncio
async def test_issue07_shutdown_checkpoint_failure_keeps_gate_and_allows_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shutdown_callbacks: list[int] = []
    config = Config(data_dir=tmp_path / "data")
    app = create_app(config, request_shutdown=lambda: shutdown_callbacks.append(1))

    async with app.router.lifespan_context(app):
        db = app.state.database
        _seed_task_with_frame_and_batches(
            config, db, task_id="task_cp", status="RUNNING", run_epoch=2
        )
        real_checkpoint = db.checkpoint

        def _fail_checkpoint() -> None:
            raise sqlite3.OperationalError("checkpoint busy")

        monkeypatch.setattr(db, "checkpoint", _fail_checkpoint)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r_fail = await client.post("/api/system/shutdown", headers=CSRF_HEADERS)
            assert r_fail.status_code == 503
            assert "已暂停" in r_fail.json()["message"]
            assert app.state.shutdown_requested is False
            assert shutdown_callbacks == []

            # Start/resume MUST remain blocked even after checkpoint failure.
            r_resume = await client.post("/api/tasks/task_cp/resume", headers=CSRF_HEADERS)
            assert r_resume.status_code == 503
            assert (await client.get("/api/health")).status_code == 503

            # Retrying shutdown after WAL clears succeeds cleanly.
            monkeypatch.setattr(db, "checkpoint", real_checkpoint)
            r_ok = await client.post("/api/system/shutdown", headers=CSRF_HEADERS)
            assert r_ok.status_code == 200
            assert app.state.shutdown_requested is True
            assert shutdown_callbacks == [1]


# ---------------------------------------------------------------------------
# Issue #9 (Engine Layer): Transient I/O error retry & SOURCE_IO_ERROR pause
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _FakeSourceCheckResult:
    status: str
    snapshot: FileStatSnapshot | None = None
    error: str | None = None


@pytest.mark.asyncio
async def test_issue09_transient_io_retry_and_pause_vs_confirmed_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, db = _prepare_db(tmp_path)
    try:
        video_root = tmp_path / "videos"
        video_root.mkdir()
        video_io = video_root / "clip_io.mp4"
        video_io.write_bytes(b"video-io-bytes-" * 64)
        fp_io = video_probe.compute_file_fingerprint(video_io)

        video_swapped = video_root / "clip_swapped.mp4"
        video_swapped.write_bytes(b"video-swapped-" * 64)
        fp_swap = video_probe.compute_file_fingerprint(video_swapped)

        now = utc_now()
        with db.write_tx() as conn:
            set_setting(conn, "allowed_video_roots", [str(video_root)])
            ep = _seed_endpoint(conn, "ep_1")
            t1 = _seed_target(conn, "t_1", "车辆")
            snapshot = build_task_snapshot(
                mode="DETECTION",
                frame_interval_sec=2.0,
                tile_mode="FULL",
                tile_overlap=0.15,
                batch_size=4,
                endpoints=[ep],
                targets=[t1],
                blank_filter={"enabled": False},
                dedup={"enabled": False},
                guardrails={},
                max_retries=0,
                endpoint_cooldown_sec=60,
            )
            conn.execute(
                """
                INSERT INTO tasks (
                    task_id, name, status, run_epoch, snapshot_json, endpoint_ids_json,
                    allow_mixed_endpoints, estimated_requests, created_at, updated_at
                )
                VALUES ('task_io', 'IO Test', 'PREPROCESSING', 1, ?, '["ep_1"]', 0, 1, ?, ?)
                """,
                (json.dumps(snapshot, ensure_ascii=False), now, now),
            )
            conn.execute(
                """
                INSERT INTO videos (
                    video_id, task_id, sort_order, source_path, file_dev, file_ino,
                    file_size_bytes, mtime_ns, sha256, sample_sha256, stream_index,
                    stream_start_ms, duration_ms, status, created_at, updated_at
                )
                VALUES ('v_io', 'task_io', 0, ?, ?, ?, ?, ?, ?, ?, 0, 0, 1000, 'EXTRACTING', ?, ?)
                """,
                (
                    str(video_io),
                    fp_io.file_dev,
                    fp_io.file_ino,
                    fp_io.file_size_bytes,
                    fp_io.mtime_ns,
                    fp_io.sha256,
                    fp_io.sample_sha256,
                    now,
                    now,
                ),
            )

        async def _fake_extract(
            *,
            video_path: Path,
            stream_index: int,
            target_t_ms: int,
            stream_start_ms: int,
            tmp_jpg_path: Path,
            semaphore: Any = None,
        ) -> ExtractedFrame:
            _write_jpeg(tmp_jpg_path, 64, 64)
            return ExtractedFrame(tmp_path=tmp_jpg_path, width=64, height=64, actual_pts_ms=0)

        monkeypatch.setattr(engine_module, "extract_frame_to_tmp", _fake_extract)

        # Part A: Persistent IO_ERROR from gh-b's verify_source_status -> retries 2x then
        # pauses with SOURCE_IO_ERROR WITHOUT marking SOURCE_CHANGED!
        pre_calls = [0]

        def _persistent_io_error(path: Path, **_kwargs: Any) -> _FakeSourceCheckResult:
            pre_calls[0] += 1
            return _FakeSourceCheckResult("IO_ERROR", None, "Input/output error (EIO)")

        monkeypatch.setattr(
            video_probe, "verify_source_status", _persistent_io_error, raising=False
        )
        engine = TaskEngine(config, db, source_io_retry_delays=(0.01, 0.01))
        try:
            still_running = await engine._run_preprocessing("task_io", 1, snapshot)
            assert still_running is False
            assert pre_calls[0] == 3  # 1 initial + 2 retries

            with db.read_snapshot() as conn:
                t_row = conn.execute(
                    "SELECT status, pause_reason FROM tasks WHERE task_id = 'task_io'"
                ).fetchone()
                v_row = conn.execute(
                    "SELECT status FROM videos WHERE video_id = 'v_io'"
                ).fetchone()
                retained_cnt = conn.execute(
                    "SELECT COUNT(*) FROM frames WHERE task_id = 'task_io' "
                    "AND preprocess_status = 'RETAINED'"
                ).fetchone()[0]
            assert tuple(t_row) == ("PAUSED", "SOURCE_IO_ERROR")
            assert v_row["status"] == "EXTRACTING"
            assert retained_cnt == 0
            assert list(config.tmp_dir.iterdir()) == []

            # Part B: Transient IO_ERROR on post-extract check recovers on 2nd attempt!
            monkeypatch.setattr(
                video_probe,
                "verify_source_status",
                lambda path, **_kw: _FakeSourceCheckResult("UNCHANGED", fp_io.stat_snapshot, None),
                raising=False,
            )
            post_calls = [0]

            def _flaky_post(path: Path, pre_stat: FileStatSnapshot) -> _FakeSourceCheckResult:
                post_calls[0] += 1
                if post_calls[0] == 1:
                    return _FakeSourceCheckResult("IO_ERROR", None, "Stale file handle (ESTALE)")
                return _FakeSourceCheckResult("UNCHANGED", pre_stat, None)

            monkeypatch.setattr(
                video_probe, "verify_post_extract_status", _flaky_post, raising=False
            )

            # Resume task in DB (PREPROCESSING, run_epoch=2) and run preprocessing again.
            summary, _ = engine.state_machine.start_or_resume_task("task_io", action="resume")
            assert summary["status"] == "PREPROCESSING"
            run_epoch2 = int(summary["run_epoch"])
            still_running2 = await engine._run_preprocessing("task_io", run_epoch2, snapshot)
            assert still_running2 is True
            assert post_calls[0] == 2

            with db.read_snapshot() as conn:
                v_row2 = conn.execute(
                    "SELECT status FROM videos WHERE video_id = 'v_io'"
                ).fetchone()
                retained_cnt2 = conn.execute(
                    "SELECT COUNT(*) FROM frames WHERE task_id = 'task_io' "
                    "AND preprocess_status = 'RETAINED'"
                ).fetchone()[0]
            assert v_row2["status"] == "DONE"
            assert retained_cnt2 == 1

            # Part C: Confirmed CHANGED still isolates the swapped video as SOURCE_CHANGED.
            with db.write_tx() as conn:
                conn.execute(
                    """
                    INSERT INTO videos (
                        video_id, task_id, sort_order, source_path, file_dev, file_ino,
                        file_size_bytes, mtime_ns, sha256, sample_sha256, stream_index,
                        stream_start_ms, duration_ms, status, created_at, updated_at
                    )
                    VALUES ('v_swap', 'task_io', 1, ?, ?, ?, ?, ?, ?, ?, 0, 0, 1000,
                            'EXTRACTING', ?, ?)
                    """,
                    (
                        str(video_swapped),
                        fp_swap.file_dev,
                        fp_swap.file_ino,
                        fp_swap.file_size_bytes,
                        fp_swap.mtime_ns,
                        fp_swap.sha256,
                        fp_swap.sample_sha256,
                        now,
                        now,
                    ),
                )
            monkeypatch.setattr(
                video_probe,
                "verify_source_status",
                lambda path, **_kw: _FakeSourceCheckResult("CHANGED", None, "sha256 mismatch"),
                raising=False,
            )
            still_running3 = await engine._run_preprocessing("task_io", run_epoch2, snapshot)
            assert still_running3 is True
            with db.read_snapshot() as conn:
                swap_row = conn.execute(
                    "SELECT status FROM videos WHERE video_id = 'v_swap'"
                ).fetchone()
            assert swap_row["status"] == "SOURCE_CHANGED"
        finally:
            await engine.shutdown()
    finally:
        db.close()


@pytest.mark.asyncio
async def test_issue09_pre_probe_fingerprint_io_error_keeps_video_pending_and_pauses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, db = _prepare_db(tmp_path)
    try:
        video_root = tmp_path / "videos"
        video_root.mkdir()
        video_file = video_root / "unprobed.mp4"
        video_file.write_bytes(b"unprobed-bytes" * 32)
        now = utc_now()
        with db.write_tx() as conn:
            set_setting(conn, "allowed_video_roots", [str(video_root)])
            ep = _seed_endpoint(conn, "ep_1")
            t1 = _seed_target(conn, "t_1", "车辆")
            snapshot = build_task_snapshot(
                mode="DETECTION",
                frame_interval_sec=2.0,
                tile_mode="FULL",
                tile_overlap=0.15,
                batch_size=4,
                endpoints=[ep],
                targets=[t1],
                blank_filter={"enabled": False},
                dedup={"enabled": False},
                guardrails={},
                max_retries=0,
                endpoint_cooldown_sec=60,
            )
            conn.execute(
                """
                INSERT INTO tasks (
                    task_id, name, status, run_epoch, snapshot_json, endpoint_ids_json,
                    allow_mixed_endpoints, estimated_requests, created_at, updated_at
                )
                VALUES ('task_fp_io', 'FP IO', 'PREPROCESSING', 1, ?, '["ep_1"]', 0, 1, ?, ?)
                """,
                (json.dumps(snapshot, ensure_ascii=False), now, now),
            )
            conn.execute(
                """
                INSERT INTO videos (
                    video_id, task_id, sort_order, source_path, status, created_at, updated_at
                )
                VALUES ('v_fp', 'task_fp_io', 0, ?, 'PENDING', ?, ?)
                """,
                (str(video_file), now, now),
            )

        def _eio_fingerprint(_path: Path) -> Any:
            raise OSError(errno.EIO, "transient disk read failure")

        monkeypatch.setattr(engine_module, "compute_file_fingerprint", _eio_fingerprint)
        engine = TaskEngine(config, db, source_io_retry_delays=(0.01, 0.01))
        try:
            still_running = await engine._run_preprocessing("task_fp_io", 1, snapshot)
            assert still_running is False
            with db.read_snapshot() as conn:
                t_row = conn.execute(
                    "SELECT status, pause_reason FROM tasks WHERE task_id = 'task_fp_io'"
                ).fetchone()
                v_row = conn.execute(
                    "SELECT status FROM videos WHERE video_id = 'v_fp'"
                ).fetchone()
            assert tuple(t_row) == ("PAUSED", "SOURCE_IO_ERROR")
            assert v_row["status"] == "PENDING"
        finally:
            await engine.shutdown()
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Issue #10: Playground & Sample-Test per-branch isolation + cancel draining
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_issue10_playground_branch_error_preserves_siblings_and_cancel_drains(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, db = _prepare_db(tmp_path)
    try:
        with db.write_tx() as conn:
            _seed_endpoint(conn, "ep_ok", base_url="http://ep-ok.local/v1")
            _seed_endpoint(conn, "ep_bad", base_url="http://ep-bad.local/v1")

        limiter = EndpointLimiterPool()

        async def _ok_handler(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "content": json.dumps(
                                    [{"target": "车辆", "bbox": [100, 100, 400, 400]}]
                                )
                            },
                        }
                    ]
                },
            )

        client = OpenAIVisionClient(transport=httpx.MockTransport(_ok_handler))
        service = PlaygroundService(
            config,
            db,
            limiter=limiter,
            openai_client=client,
            api_key_resolver=lambda *_args: None,
        )
        try:
            session_info = await service.upload_media(
                _FakeUpload("sample.jpg", _make_jpeg_bytes(200, 200))
            )
            sid = session_info["session_id"]

            # Part A: One endpoint hits OSError during prepare_tile_image_url -> healthy sibling
            # still returns ok=True with detections, failing branch returns structured UNJUDGED!
            real_prepare = playground_service_module.prepare_tile_image_url
            call_counter = [0]

            def _flaky_prepare(frame_file: Path, tile: Any, **kwargs: Any) -> Any:
                call_counter[0] += 1
                if call_counter[0] == 1:
                    raise OSError(errno.EIO, "simulated image read failure")
                return real_prepare(frame_file, tile, **kwargs)

            monkeypatch.setattr(
                playground_service_module, "prepare_tile_image_url", _flaky_prepare
            )
            out = await service.run_inference(
                session_id=sid,
                endpoint_ids=["ep_bad", "ep_ok"],
                mode="TARGET_SIMULATION",
                targets=["车辆"],
                tile_mode="FULL",
            )
            by_ep = {r["endpoint_id"]: r for r in out["results"]}
            assert by_ep["ep_bad"]["ok"] is False
            assert by_ep["ep_bad"]["error_code"] == "FRAME_READ_ERROR"
            assert by_ep["ep_bad"]["frames"][0]["judgments"][0]["status"] == "UNJUDGED"
            assert by_ep["ep_ok"]["ok"] is True
            assert len(by_ep["ep_ok"]["frames"][0]["valid_detections"]) == 1

            # Part B: Cancellation mid-run drains ALL sibling coroutines BEFORE active_ops -> 0
            # and BEFORE concurrent delete_session wipes session_dir!
            monkeypatch.setattr(playground_service_module, "prepare_tile_image_url", real_prepare)
            events: list[str] = []
            slow_entered = asyncio.Event()
            session_obj = service._sessions[sid]
            session_dir = session_obj.session_dir

            async def _blocking_handler(req: httpx.Request) -> httpx.Response:
                slow_entered.set()
                try:
                    await asyncio.sleep(30.0)
                except asyncio.CancelledError:
                    # Session directory MUST still exist while sibling is exiting!
                    assert session_dir.exists()
                    assert session_obj.active_ops >= 1
                    events.append("sibling_cancelled_before_cleanup")
                    raise
                return httpx.Response(200, json={"choices": []})

            await client.aclose()
            client = OpenAIVisionClient(transport=httpx.MockTransport(_blocking_handler))
            service.openai_client = client

            run_task = asyncio.create_task(
                service.run_inference(
                    session_id=sid,
                    endpoint_ids=["ep_bad", "ep_ok"],
                    mode="FREE_PROMPT",
                    prompt="describe",
                )
            )
            await asyncio.wait_for(slow_entered.wait(), timeout=5.0)
            delete_task = asyncio.create_task(service.delete_session(sid))
            await asyncio.sleep(0)

            run_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await run_task

            assert "sibling_cancelled_before_cleanup" in events
            assert session_obj.active_ops == 0
            assert limiter.snapshot("ep_ok").in_flight_total == 0
            assert limiter.snapshot("ep_bad").in_flight_total == 0

            await asyncio.wait_for(delete_task, timeout=5.0)
            assert not session_dir.exists()
        finally:
            await service.aclose()
            await client.aclose()
    finally:
        db.close()


@pytest.mark.asyncio
async def test_issue10_sample_test_branch_error_and_cancel_drains_before_rmtree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, db = _prepare_db(tmp_path)
    try:
        video_root = tmp_path / "videos"
        video_root.mkdir()
        video_file = video_root / "clip.mp4"
        video_file.write_bytes(b"fake-mp4")
        with db.write_tx() as conn:
            set_setting(conn, "allowed_video_roots", [str(video_root)])
            _seed_endpoint(conn, "ep_1", base_url="http://ep1.local/v1")
            _seed_endpoint(conn, "ep_2", base_url="http://ep2.local/v1")
            _seed_target(conn, "t_1", "车辆")

        async def _fake_probe(*_args: Any, **_kwargs: Any) -> VideoProbeResult:
            return VideoProbeResult(0, 0, 2000, 160, 120, 10.0, 0)

        async def _fake_extract(
            *, tmp_jpg_path: Path, **_kwargs: Any
        ) -> ExtractedFrame:
            _write_jpeg(tmp_jpg_path, 160, 120)
            return ExtractedFrame(tmp_path=tmp_jpg_path, width=160, height=120, actual_pts_ms=0)

        monkeypatch.setattr(engine_module, "probe_video", _fake_probe)
        monkeypatch.setattr(engine_module, "extract_frame_to_tmp", _fake_extract)

        limiter = EndpointLimiterPool()

        # Part A: OSError on 1st tile/endpoint branch does NOT kill sibling endpoint.
        async def _ok_handler(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "content": json.dumps(
                                    [{"target": "车辆", "bbox": [100, 100, 400, 400]}]
                                )
                            },
                        }
                    ]
                },
            )

        real_prep = engine_module._prepare_tile_data_url
        prep_calls = [0]

        def _flaky_prep(image_path: Path, tile: Any, **kwargs: Any) -> Any:
            prep_calls[0] += 1
            if prep_calls[0] == 1:
                raise OSError(errno.EIO, "read error on first branch")
            return real_prep(image_path, tile, **kwargs)

        monkeypatch.setattr(engine_module, "_prepare_tile_data_url", _flaky_prep)

        engine = TaskEngine(
            config,
            db,
            openai_client=OpenAIVisionClient(transport=httpx.MockTransport(_ok_handler)),
            limiter_pool=limiter,
            api_key_provider=lambda _ep: None,
        )
        try:
            res = await engine.run_sample_test(
                video_paths=[str(video_file)],
                target_ids=["t_1"],
                endpoint_ids=["ep_1", "ep_2"],
                sample_count=1,
                blank_filter={"enabled": False},
            )
            ep_map = {r["endpoint_id"]: r for r in res["frames"][0]["endpoint_results"]}
            assert ep_map["ep_1"]["ok"] is False
            assert ep_map["ep_1"]["error_code"] == "FRAME_READ_ERROR"
            assert ep_map["ep_2"]["ok"] is True
            assert len(ep_map["ep_2"]["valid_detections"]) == 1

            # Part B: Cancellation drains sibling tasks BEFORE sample_dir rmtree!
            monkeypatch.setattr(engine_module, "_prepare_tile_data_url", real_prep)
            entered = asyncio.Event()
            sibling_saw_dir_alive = [False]

            async def _slow_handler(_req: httpx.Request) -> httpx.Response:
                entered.set()
                try:
                    await asyncio.sleep(30.0)
                except asyncio.CancelledError:
                    # Sample dir under tmp_dir MUST still exist when sibling is cancelled!
                    sibling_saw_dir_alive[0] = any(
                        p.name.startswith("sample_test_") for p in config.tmp_dir.iterdir()
                    )
                    raise
                return httpx.Response(200, json={"choices": []})

            await engine.openai_client.aclose()
            engine.openai_client = OpenAIVisionClient(transport=httpx.MockTransport(_slow_handler))

            sample_task = asyncio.create_task(
                engine.run_sample_test(
                    video_paths=[str(video_file)],
                    target_ids=["t_1"],
                    endpoint_ids=["ep_1", "ep_2"],
                    sample_count=1,
                    blank_filter={"enabled": False},
                )
            )
            await asyncio.wait_for(entered.wait(), timeout=5.0)
            sample_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await sample_task

            assert sibling_saw_dir_alive[0] is True
            assert list(config.tmp_dir.iterdir()) == []
            assert limiter.snapshot("ep_1").in_flight_total == 0
            assert limiter.snapshot("ep_2").in_flight_total == 0
        finally:
            await engine.shutdown()
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Issue #11: Old task snapshot never overwrites live shared limiter limit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_issue11_old_task_snapshot_never_overwrites_live_shared_limiter_limit(
    tmp_path: Path,
) -> None:
    config = Config(data_dir=tmp_path / "data")
    app = create_app(config)

    async with app.router.lifespan_context(app):
        db = app.state.database
        engine = app.state.task_engine
        limiter: EndpointLimiterPool = app.state.limiter_pool

        with db.write_tx() as conn:
            ep_v1 = _seed_endpoint(conn, "ep_lim", max_concurrency=6, config_version=1)
            t1 = _seed_target(conn, "t_1", "车辆")

        _seed_task_with_frame_and_batches(
            config,
            db,
            task_id="task_old_snap",
            status="QUEUED",
            run_epoch=0,
            endpoints=[ep_v1],
            targets=[t1],
        )

        # Operator lowers live endpoint max_concurrency to 2 via API (bumps config_version -> 2).
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r_put = await client.put(
                "/api/endpoints/ep_lim",
                headers=CSRF_HEADERS,
                json={
                    "name": "Node ep_lim",
                    "base_url": "http://ep_lim.local/v1",
                    "model": "demo-vl",
                    "mode": "DETECTION",
                    "parser_profile": "json_bbox",
                    "max_concurrency": 2,
                    "timeout_sec": 30,
                    "max_image_edge": 0,
                    "enabled": True,
                },
            )
            assert r_put.status_code == 200
            assert limiter.snapshot("ep_lim").max_concurrency == 2

            # Start old task with stale snapshot max_concurrency=6.
            r_start = await client.post("/api/tasks/task_old_snap/start", headers=CSRF_HEADERS)
            assert r_start.status_code == 200
            await engine.wait_until_idle(timeout=5.0)

            # Shared limiter limit MUST remain 2 (NEVER overwritten back to stale 6)!
            assert limiter.snapshot("ep_lim").max_concurrency == 2

            # Verify concurrent playground traffic never exceeds live limit 2.
            peak_seen = [0]
            active_now = [0]

            async def _work() -> None:
                async with limiter.acquire("ep_lim", 2, TrafficClass.PLAYGROUND):
                    active_now[0] += 1
                    peak_seen[0] = max(peak_seen[0], active_now[0])
                    await asyncio.sleep(0.03)
                    active_now[0] -= 1

            await asyncio.gather(*(_work() for _ in range(5)))
            assert peak_seen[0] <= 2
            assert limiter.snapshot("ep_lim").peak_in_flight <= 2

    # Part B: Fresh limiter (post-restart) with live DB=2 and old snapshot=6 initializes to 2.
    config2, db2 = _prepare_db(tmp_path / "restart")
    try:
        with db2.write_tx() as conn:
            ep_snap = _seed_endpoint(conn, "ep_r", max_concurrency=2, config_version=2)
            t1 = _seed_target(conn, "t_1", "车辆")
        stale_ep_snap = {**ep_snap, "max_concurrency": 6, "config_version": 1}
        _seed_task_with_frame_and_batches(
            config2,
            db2,
            task_id="task_stale_r",
            status="QUEUED",
            run_epoch=0,
            endpoints=[stale_ep_snap],
            targets=[t1],
        )
        fresh_limiter = EndpointLimiterPool()
        engine2 = TaskEngine(config2, db2, limiter_pool=fresh_limiter)
        try:
            await engine2.start_task("task_stale_r")
            await engine2.wait_until_idle(timeout=5.0)
            assert fresh_limiter.snapshot("ep_r").max_concurrency == 2
        finally:
            await engine2.shutdown()
    finally:
        db2.close()


# ---------------------------------------------------------------------------
# Issue #12 (Backend): Mark-reviewed requires all active batches terminal
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_issue12_mark_reviewed_blocks_unready_frame_and_exposes_review_ready(
    tmp_path: Path,
) -> None:
    config = Config(data_dir=tmp_path / "data")
    app = create_app(config)

    async with app.router.lifespan_context(app):
        db = app.state.database
        with db.write_tx() as conn:
            ep = _seed_endpoint(conn, "ep_1")
            t1 = _seed_target(conn, "t_1", "车辆")
            t2 = _seed_target(conn, "t_2", "行人")
        _, frame_ids, batch_ids = _seed_task_with_frame_and_batches(
            config,
            db,
            task_id="task_rev12",
            status="RUNNING",
            run_epoch=1,
            endpoints=[ep],
            targets=[t1, t2],
            batch_size=1,
            batch_status="PENDING",
        )
        fid = frame_ids[0]
        assert len(batch_ids) == 2

        # Batch 0 SUCCEEDED, Batch 1 still PENDING -> frame is NOT review_ready!
        with db.write_tx() as conn:
            conn.execute(
                "UPDATE frame_batches SET status = 'SUCCEEDED', endpoint_id = 'ep_1' "
                "WHERE batch_id = ?",
                (batch_ids[0],),
            )
            recompute_frame_aggregates(conn, fid)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            detail_pending = (await client.get(f"/api/tasks/task_rev12/frames/{fid}")).json()
            assert detail_pending["review_ready"] is False
            list_pending = (await client.get("/api/tasks/task_rev12/frames")).json()
            assert list_pending["frames"][0]["review_ready"] is False

            # Attempting mark-reviewed while batch 1 is PENDING -> 409!
            r_block = await client.post(
                f"/api/tasks/task_rev12/frames/{fid}/mark-reviewed",
                headers=CSRF_HEADERS,
                json={"expected_revision": 1},
            )
            assert r_block.status_code == 409
            assert r_block.json()["detail"]["review_ready"] is False

            # DB reviewed_revision MUST remain NULL!
            with db.read_snapshot() as conn:
                rev_val = conn.execute(
                    "SELECT reviewed_revision FROM frames WHERE frame_id = ?",
                    (fid,),
                ).fetchone()["reviewed_revision"]
            assert rev_val is None

            # Also blocked when batch 1 is RUNNING.
            with db.write_tx() as conn:
                conn.execute(
                    "UPDATE frame_batches SET status = 'RUNNING' WHERE batch_id = ?",
                    (batch_ids[1],),
                )
            r_block_run = await client.post(
                f"/api/tasks/task_rev12/frames/{fid}/mark-reviewed",
                headers=CSRF_HEADERS,
                json={"expected_revision": 1},
            )
            assert r_block_run.status_code == 409

            # Batch 1 reaches terminal FAILED -> review_ready becomes True -> 200 OK!
            with db.write_tx() as conn:
                conn.execute(
                    "UPDATE frame_batches SET status = 'FAILED' WHERE batch_id = ?",
                    (batch_ids[1],),
                )
                recompute_frame_aggregates(conn, fid)

            detail_ready = (await client.get(f"/api/tasks/task_rev12/frames/{fid}")).json()
            assert detail_ready["review_ready"] is True

            # Stale revision still returns 409 with current_revision.
            r_stale = await client.post(
                f"/api/tasks/task_rev12/frames/{fid}/mark-reviewed",
                headers=CSRF_HEADERS,
                json={"expected_revision": 2},
            )
            assert r_stale.status_code == 409
            assert r_stale.json()["detail"]["current_revision"] == 1

            r_ok = await client.post(
                f"/api/tasks/task_rev12/frames/{fid}/mark-reviewed",
                headers=CSRF_HEADERS,
                json={"expected_revision": 1},
            )
            assert r_ok.status_code == 200
            assert r_ok.json()["reviewed_revision"] == 1


# ---------------------------------------------------------------------------
# Issue #13 (Backend): Batch delete/restore returns only actually changed IDs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_issue13_delete_and_restore_return_only_changed_frame_ids(
    tmp_path: Path,
) -> None:
    config = Config(data_dir=tmp_path / "data")
    app = create_app(config)

    async with app.router.lifespan_context(app):
        db = app.state.database
        _, frame_ids, _ = _seed_task_with_frame_and_batches(
            config,
            db,
            task_id="task_del13",
            status="COMPLETED",
            run_epoch=1,
            num_frames=2,
            batch_status="SUCCEEDED",
        )
        f1, f2 = frame_ids
        orig_deleted_at = "2026-01-01T00:00:00.000000Z"
        with db.write_tx() as conn:
            conn.execute(
                "UPDATE frames SET deleted_by_user = 1, deleted_at = ? WHERE frame_id = ?",
                (orig_deleted_at, f1),
            )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Mixed delete [f1 (already deleted), f2 (active)] -> ONLY f2 transitions!
            r_del = await client.post(
                "/api/tasks/task_del13/frames/delete",
                headers=CSRF_HEADERS,
                json={"frame_ids": [f1, f2]},
            )
            assert r_del.status_code == 200
            assert r_del.json()["updated_count"] == 1
            assert r_del.json()["frame_ids"] == [f2]

            # Original deleted_at of f1 MUST NOT be overwritten!
            with db.read_snapshot() as conn:
                f1_del_at = conn.execute(
                    "SELECT deleted_at FROM frames WHERE frame_id = ?", (f1,)
                ).fetchone()["deleted_at"]
            assert f1_del_at == orig_deleted_at

            # Repeat delete on already-deleted frames -> updated_count == 0, frame_ids == []
            r_dup = await client.post(
                "/api/tasks/task_del13/frames/delete",
                headers=CSRF_HEADERS,
                json={"frame_ids": [f1, f2]},
            )
            assert r_dup.status_code == 200
            assert r_dup.json()["updated_count"] == 0
            assert r_dup.json()["frame_ids"] == []

            # Undo using returned frame_ids ([f2]) -> restores ONLY f2; f1 remains deleted!
            r_undo = await client.post(
                "/api/tasks/task_del13/frames/restore",
                headers=CSRF_HEADERS,
                json={"frame_ids": r_del.json()["frame_ids"]},
            )
            assert r_undo.status_code == 200
            assert r_undo.json()["updated_count"] == 1
            assert r_undo.json()["frame_ids"] == [f2]

            with db.read_snapshot() as conn:
                states = dict(
                    conn.execute(
                        "SELECT frame_id, deleted_by_user FROM frames WHERE task_id = 'task_del13'"
                    ).fetchall()
                )
            assert states == {f1: 1, f2: 0}

            # Mixed restore [f1 (deleted), f2 (active)] -> ONLY f1 transitions!
            r_res = await client.post(
                "/api/tasks/task_del13/frames/restore",
                headers=CSRF_HEADERS,
                json={"frame_ids": [f1, f2]},
            )
            assert r_res.status_code == 200
            assert r_res.json()["updated_count"] == 1
            assert r_res.json()["frame_ids"] == [f1]

            # Unknown frame ID still returns 404.
            r_404 = await client.post(
                "/api/tasks/task_del13/frames/delete",
                headers=CSRF_HEADERS,
                json={"frame_ids": [f1, 999999]},
            )
            assert r_404.status_code == 404


# ---------------------------------------------------------------------------
# Issues #15, #18, #19, #25: Export durability, Unicode YAML, memory, README
# ---------------------------------------------------------------------------


def _seed_detection_hit(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    frame_id: int,
    batch_id: int,
    target_id: str,
    tile_index: int = 0,
    xywh: tuple[float, float, float, float] = (10.0, 15.0, 40.0, 30.0),
) -> None:
    now = utc_now()
    conn.execute(
        """
        INSERT INTO target_view_judgments (
            task_id, frame_id, tile_index, target_id, batch_id,
            result_revision, status, reason, created_at
        )
        VALUES (?, ?, ?, ?, ?, 1, 'POSITIVE', NULL, ?)
        """,
        (task_id, frame_id, tile_index, target_id, batch_id, now),
    )
    conn.execute(
        """
        INSERT INTO detections (
            task_id, frame_id, tile_index, batch_id, result_revision,
            target_id, x, y, w, h, confidence, touches_tile_edge,
            filtered_reason, suppressed_by, endpoint_id, created_at
        )
        VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, 0.9, 0, NULL, NULL, 'ep_1', ?)
        """,
        (task_id, frame_id, tile_index, batch_id, target_id, *xywh, now),
    )


@pytest.mark.asyncio
async def test_issue15_post_publish_fsync_error_returns_published_export_with_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = Config(data_dir=tmp_path / "data")
    app = create_app(config)

    async with app.router.lifespan_context(app):
        db = app.state.database
        _, frame_ids, batch_ids = _seed_task_with_frame_and_batches(
            config,
            db,
            task_id="task_exp15",
            status="COMPLETED",
            run_epoch=1,
            batch_status="SUCCEEDED",
        )
        with db.write_tx() as conn:
            _seed_detection_hit(
                conn,
                task_id="task_exp15",
                frame_id=frame_ids[0],
                batch_id=batch_ids[0],
                target_id="t_1",
            )

        def _fail_fsync_dir(_directory: Path) -> None:
            raise OSError(errno.EIO, "parent dir fsync failed")

        monkeypatch.setattr(planner_module, "_fsync_directory", _fail_fsync_dir)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.post(
                "/api/tasks/task_exp15/exports",
                headers=CSRF_HEADERS,
                json={"mode": "STRICT_COMPLETE"},
            )
            assert resp.status_code == 201
            body = resp.json()
            assert body["publish_status"] == "PUBLISHED_UNCONFIRMED_DURABILITY"
            assert body["durability_confirmed"] is False
            assert body["durability_warning"] is not None
            assert "fsync" in body["durability_warning"] or "同步" in body["durability_warning"]

            export_dir = Path(body["export_dir"])
            assert export_dir.is_dir()
            assert verify_export_pack(export_dir, task_mode="DETECTION")["ok"] is True

            # Export history matches API and disk 1:1.
            hist = (await client.get("/api/tasks/task_exp15/exports")).json()
            assert [item["export_id"] for item in hist["items"]] == [body["export_id"]]


@pytest.mark.asyncio
async def test_issue18_unicode_line_separators_in_target_name_pass_yolo_self_check(
    tmp_path: Path,
) -> None:
    config = Config(data_dir=tmp_path / "data")
    app = create_app(config)
    weird_name_1 = "设备\u2028一号线"
    weird_name_2 = "塔吊\u2029二区\u0085甲"
    normal_name = "挖掘机"

    async with app.router.lifespan_context(app):
        db = app.state.database
        with db.write_tx() as conn:
            ep = _seed_endpoint(conn, "ep_1")
            t1 = _seed_target(conn, "t_u1", weird_name_1)
            t2 = _seed_target(conn, "t_u2", weird_name_2)
            t3 = _seed_target(conn, "t_u3", normal_name)
        _, frame_ids, batch_ids = _seed_task_with_frame_and_batches(
            config,
            db,
            task_id="task_exp18",
            status="COMPLETED",
            run_epoch=1,
            endpoints=[ep],
            targets=[t1, t2, t3],
            batch_status="SUCCEEDED",
        )
        with db.write_tx() as conn:
            _seed_detection_hit(
                conn,
                task_id="task_exp18",
                frame_id=frame_ids[0],
                batch_id=batch_ids[0],
                target_id="t_u1",
                xywh=(5.0, 5.0, 30.0, 30.0),
            )
            _seed_detection_hit(
                conn,
                task_id="task_exp18",
                frame_id=frame_ids[0],
                batch_id=batch_ids[0],
                target_id="t_u2",
                xywh=(45.0, 10.0, 30.0, 30.0),
            )
            _seed_detection_hit(
                conn,
                task_id="task_exp18",
                frame_id=frame_ids[0],
                batch_id=batch_ids[0],
                target_id="t_u3",
                xywh=(85.0, 10.0, 30.0, 30.0),
            )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.post(
                "/api/tasks/task_exp18/exports",
                headers=CSRF_HEADERS,
                json={"mode": "STRICT_COMPLETE"},
            )
            assert resp.status_code == 201
            export_dir = Path(resp.json()["export_dir"])

            yaml_text = (export_dir / "yolo" / "data.yaml").read_text(encoding="utf-8")
            for forbidden_sep in ("\u0085", "\u2028", "\u2029"):
                assert forbidden_sep not in yaml_text

            _, parsed_names = _read_yolo_yaml(yaml_text)
            class_map = json.loads((export_dir / "class_map.json").read_text(encoding="utf-8"))
            map_names = {c["yolo_class_id"]: c["name"] for c in class_map["exported_classes"]}
            assert parsed_names == map_names
            assert set(parsed_names.values()) == {weird_name_1, weird_name_2, normal_name}
            assert verify_export_pack(export_dir, task_mode="DETECTION")["ok"] is True


def test_issue19_export_plan_drops_raw_judgments_and_memory_independent_of_tile_count(
    tmp_path: Path,
) -> None:
    config, db = _prepare_db(tmp_path)
    try:
        num_frames = 40
        num_targets = 15

        def _seed_bulk_task(task_id: str, tile_mode: str, num_tiles: int) -> None:
            with db.write_tx() as conn:
                if task_id == "task_full":
                    ep = _seed_endpoint(conn, "ep_1")
                    tgs = [
                        _seed_target(conn, f"t_{i:02d}", f"对象_{i:02d}")
                        for i in range(num_targets)
                    ]
                else:
                    ep = dict(
                        conn.execute(
                            "SELECT * FROM endpoints WHERE endpoint_id = 'ep_1'"
                        ).fetchone()
                    )
                    tgs = [
                        dict(r)
                        for r in conn.execute(
                            "SELECT * FROM targets ORDER BY target_id ASC"
                        ).fetchall()
                    ]
            _, fids, bids = _seed_task_with_frame_and_batches(
                config,
                db,
                task_id=task_id,
                status="COMPLETED",
                run_epoch=1,
                endpoints=[ep],
                targets=tgs,
                tile_mode=tile_mode,
                batch_size=num_targets,
                num_frames=num_frames,
                batch_status="SUCCEEDED",
            )
            now = utc_now()
            with db.write_tx() as conn:
                judgment_rows: list[tuple[Any, ...]] = []
                det_rows: list[tuple[Any, ...]] = []
                for f_idx, fid in enumerate(fids):
                    for tile_idx in range(num_tiles):
                        bid = bids[f_idx * num_tiles + tile_idx]
                        for t_idx in range(num_targets):
                            tid = f"t_{t_idx:02d}"
                            status = "POSITIVE" if (t_idx == 0 and tile_idx == 0) else "NEGATIVE"
                            judgment_rows.append(
                                (task_id, fid, tile_idx, tid, bid, 1, status, None, now)
                            )
                        if tile_idx == 0:
                            det_rows.append(
                                (
                                    task_id,
                                    fid,
                                    0,
                                    bid,
                                    1,
                                    "t_00",
                                    10.0,
                                    10.0,
                                    40.0,
                                    40.0,
                                    0.9,
                                    0,
                                    None,
                                    None,
                                    "ep_1",
                                    now,
                                )
                            )
                conn.executemany(
                    """
                    INSERT INTO target_view_judgments (
                        task_id, frame_id, tile_index, target_id, batch_id,
                        result_revision, status, reason, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    judgment_rows,
                )
                conn.executemany(
                    """
                    INSERT INTO detections (
                        task_id, frame_id, tile_index, batch_id, result_revision,
                        target_id, x, y, w, h, confidence, touches_tile_edge,
                        filtered_reason, suppressed_by, endpoint_id, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    det_rows,
                )

        _seed_bulk_task("task_full", "FULL", 1)
        _seed_bulk_task("task_grid", "GRID_3X3", 9)

        opts = ExportOptions(mode=ExportMode.STRICT_COMPLETE, omit_zero_hit=False, page_size=10)

        def _measure_plan(task_id: str) -> tuple[Any, int]:
            gc.collect()
            tracemalloc.start()
            try:
                with db.read_snapshot() as conn:
                    plan = build_export_plan_from_snapshot(conn, config, task_id, opts)
                gc.collect()
                current_bytes, _ = tracemalloc.get_traced_memory()
                return plan, current_bytes
            finally:
                tracemalloc.stop()

        plan_full, mem_full = _measure_plan("task_full")
        plan_grid, mem_grid = _measure_plan("task_grid")

        assert len(plan_full.frames) == num_frames
        assert len(plan_grid.frames) == num_frames
        # Raw per-view ExportJudgment tuples MUST be dropped after per-frame aggregation.
        assert all(item.frame.judgments == () for item in plan_full.frames)
        assert all(item.frame.judgments == () for item in plan_grid.frames)
        # Labels and gaps are identical between FULL and 9-view GRID_3X3.
        assert [f.labels for f in plan_full.frames] == [f.labels for f in plan_grid.frames]
        assert all(f.gaps == () for f in plan_grid.frames)
        # 9x more views MUST NOT cause proportional retained memory growth (< 2.5x).
        assert mem_grid < max(mem_full * 2.5, mem_full + 256 * 1024)
    finally:
        db.close()


def test_issue25_export_readme_records_frozen_params_and_excludes_secrets(
    tmp_path: Path,
) -> None:
    config, db = _prepare_db(tmp_path)
    try:
        secret_sentinel = "sk-super-secret-export-leak-999"
        with db.write_tx() as conn:
            ep = _seed_endpoint(conn, "ep_1")
            t1 = _seed_target(conn, "t_1", "车辆")

        _, fids_a, bids_a = _seed_task_with_frame_and_batches(
            config,
            db,
            task_id="task_p_a",
            task_name="Config A",
            status="COMPLETED",
            run_epoch=1,
            endpoints=[ep],
            targets=[t1],
            frame_interval_sec=1.5,
            tile_mode="FULL",
            tile_overlap=0.10,
            batch_size=6,
            guardrails={
                "min_box_px": 10.0,
                "max_box_coverage": 0.90,
                "full_tile_coverage": 0.85,
                "nms_iou": 0.45,
            },
            blank_filter={"enabled": True, "preset": "strict"},
            dedup={"enabled": True, "scope": "task", "preset": "loose"},
            batch_status="SUCCEEDED",
            extra_snapshot_fields={"api_key": secret_sentinel},
        )
        _, fids_b, bids_b = _seed_task_with_frame_and_batches(
            config,
            db,
            task_id="task_p_b",
            task_name="Config B",
            status="COMPLETED",
            run_epoch=1,
            endpoints=[ep],
            targets=[t1],
            frame_interval_sec=4.0,
            tile_mode="GRID_2X2",
            tile_overlap=0.25,
            batch_size=12,
            guardrails={
                "min_box_px": 24.0,
                "max_box_coverage": 0.80,
                "full_tile_coverage": 0.75,
                "nms_iou": 0.60,
            },
            blank_filter={"enabled": False, "preset": "custom"},
            dedup={"enabled": False, "scope": "global", "preset": "strict"},
            batch_status="SUCCEEDED",
        )
        with db.write_tx() as conn:
            _seed_detection_hit(
                conn, task_id="task_p_a", frame_id=fids_a[0], batch_id=bids_a[0], target_id="t_1"
            )
            for tile_idx in range(4):
                _seed_detection_hit(
                    conn,
                    task_id="task_p_b",
                    frame_id=fids_b[0],
                    batch_id=bids_b[tile_idx],
                    target_id="t_1",
                    tile_index=tile_idx,
                )

        import threading

        active_exports: dict[str, int] = {}
        export_lock = threading.Lock()
        res_a = run_task_export(
            config=config,
            database=db,
            task_id="task_p_a",
            active_exports=active_exports,
            export_lock=export_lock,
            options=ExportOptions(mode=ExportMode.STRICT_COMPLETE),
        )
        res_b = run_task_export(
            config=config,
            database=db,
            task_id="task_p_b",
            active_exports=active_exports,
            export_lock=export_lock,
            options=ExportOptions(mode=ExportMode.STRICT_COMPLETE),
        )

        assert "冻结推理与过滤参数" in res_a.readme_text
        assert "1.5s" in res_a.readme_text and "4.0s" in res_b.readme_text
        assert "FULL" in res_a.readme_text and "GRID_2X2" in res_b.readme_text
        assert "min_box_px=10.0" in res_a.readme_text and "min_box_px=24.0" in res_b.readme_text
        assert "nms_iou=0.45" in res_a.readme_text and "nms_iou=0.6" in res_b.readme_text
        assert "模型节点" in res_a.readme_text and "解析器版本" in res_a.readme_text
        assert secret_sentinel not in res_a.readme_text
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Issue #20: Double write failure never leaves orphaned RUNNING batches
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_issue20_double_write_failure_pauses_and_reclaims_no_orphan_running(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, db = _prepare_db(tmp_path)
    try:
        with db.write_tx() as conn:
            ep = _seed_endpoint(conn, "ep_1", max_concurrency=1)
            t1 = _seed_target(conn, "t_1", "车辆")
            t2 = _seed_target(conn, "t_2", "行人")
        _, _, batch_ids = _seed_task_with_frame_and_batches(
            config,
            db,
            task_id="task_wf20",
            status="QUEUED",
            run_epoch=0,
            endpoints=[ep],
            targets=[t1, t2],
            batch_size=1,
            max_retries=1,
        )

        async def _ok_handler(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "stop", "message": {"content": "[]"}}]},
            )

        engine = TaskEngine(
            config,
            db,
            openai_client=OpenAIVisionClient(transport=httpx.MockTransport(_ok_handler)),
            api_key_provider=lambda _ep: None,
        )
        try:
            # Batch 0 succeeds normally; Batch 1 crashes in prompt AND fails BOTH
            # commit_failure_or_retry and reclaim_single_lease with non-ENOSPC SQLite error!
            real_prompt = engine_module.build_batch_prompt
            prompt_calls = [0]

            def _crash_second(*args: Any, **kwargs: Any) -> str:
                prompt_calls[0] += 1
                if prompt_calls[0] == 2:
                    raise RuntimeError("attempt boom on batch 2")
                return real_prompt(*args, **kwargs)

            real_commit_fail = engine.dispatcher.commit_failure_or_retry
            real_reclaim_one = engine.dispatcher.reclaim_single_lease

            def _fail_commit(*_args: Any, **_kwargs: Any) -> Any:
                raise sqlite3.OperationalError("database is locked")

            def _fail_reclaim(_lease: Any) -> bool:
                raise sqlite3.OperationalError("database is locked")

            monkeypatch.setattr(engine_module, "build_batch_prompt", _crash_second)
            monkeypatch.setattr(engine.dispatcher, "commit_failure_or_retry", _fail_commit)
            monkeypatch.setattr(engine.dispatcher, "reclaim_single_lease", _fail_reclaim)

            await engine.start_task("task_wf20")
            await engine.wait_until_idle(timeout=5.0)

            # Task MUST pause visibly with BATCH_WRITE_ERROR, ZERO RUNNING batches remain,
            # and Batch 0's committed SUCCEEDED result MUST be preserved!
            with db.read_snapshot() as conn:
                t_row = conn.execute(
                    "SELECT status, pause_reason FROM tasks WHERE task_id = 'task_wf20'"
                ).fetchone()
                b_statuses = dict(
                    conn.execute(
                        "SELECT batch_id, status FROM frame_batches WHERE task_id = 'task_wf20'"
                    ).fetchall()
                )
            assert tuple(t_row) == ("PAUSED", "BATCH_WRITE_ERROR")
            assert "RUNNING" not in b_statuses.values()
            assert b_statuses[batch_ids[0]] == "SUCCEEDED"
            assert b_statuses[batch_ids[1]] == "PENDING"

            # After DB recovers, resuming completes the task cleanly without re-running batch 0.
            monkeypatch.setattr(engine_module, "build_batch_prompt", real_prompt)
            monkeypatch.setattr(engine.dispatcher, "commit_failure_or_retry", real_commit_fail)
            monkeypatch.setattr(engine.dispatcher, "reclaim_single_lease", real_reclaim_one)
            await engine.resume_task("task_wf20")
            await engine.wait_until_idle(timeout=5.0)

            with db.read_snapshot() as conn:
                t_final = conn.execute(
                    "SELECT status FROM tasks WHERE task_id = 'task_wf20'"
                ).fetchone()["status"]
            assert t_final == "COMPLETED"
        finally:
            await engine.shutdown()
    finally:
        db.close()


@pytest.mark.asyncio
async def test_issue20_orphan_running_batch_safety_net_pauses_instead_of_spinning(
    tmp_path: Path,
) -> None:
    config, db = _prepare_db(tmp_path)
    try:
        _, _, batch_ids = _seed_task_with_frame_and_batches(
            config, db, task_id="task_orphan20", status="PAUSED", run_epoch=1
        )
        with db.write_tx() as conn:
            conn.execute(
                "UPDATE frame_batches SET status = 'RUNNING', lease_version = 2, "
                "attempt_id = 'ghost_attempt', endpoint_id = 'ep_1' WHERE batch_id = ?",
                (batch_ids[0],),
            )
        engine = TaskEngine(config, db, api_key_provider=lambda _ep: None)
        try:
            await engine.resume_task("task_orphan20")
            await engine.wait_until_idle(timeout=5.0)

            with db.read_snapshot() as conn:
                t_row = conn.execute(
                    "SELECT status, pause_reason FROM tasks WHERE task_id = 'task_orphan20'"
                ).fetchone()
                b_row = conn.execute(
                    "SELECT status, lease_version FROM frame_batches WHERE batch_id = ?",
                    (batch_ids[0],),
                ).fetchone()
            assert tuple(t_row) == ("PAUSED", "BATCH_WRITE_ERROR")
            assert b_row["status"] == "PENDING"
            assert b_row["lease_version"] == 3
        finally:
            await engine.shutdown()
    finally:
        db.close()


@pytest.mark.asyncio
async def test_issue20_transient_error_commit_failure_recovers_via_cas_reclaim(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, db = _prepare_db(tmp_path)
    try:
        _, _, batch_ids = _seed_task_with_frame_and_batches(
            config, db, task_id="task_rec20", status="QUEUED", run_epoch=0, max_retries=1
        )

        async def _ok_handler(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "stop", "message": {"content": "[]"}}]},
            )

        engine = TaskEngine(
            config,
            db,
            openai_client=OpenAIVisionClient(transport=httpx.MockTransport(_ok_handler)),
            api_key_provider=lambda _ep: None,
        )
        try:
            real_prompt = engine_module.build_batch_prompt
            real_commit_fail = engine.dispatcher.commit_failure_or_retry
            calls = [0]

            def _crash_once(*args: Any, **kwargs: Any) -> str:
                calls[0] += 1
                if calls[0] == 1:
                    raise RuntimeError("transient attempt crash")
                return real_prompt(*args, **kwargs)

            def _fail_commit_once(*args: Any, **kwargs: Any) -> Any:
                if calls[0] == 1:
                    raise sqlite3.OperationalError("transient commit lock")
                return real_commit_fail(*args, **kwargs)

            monkeypatch.setattr(engine_module, "build_batch_prompt", _crash_once)
            monkeypatch.setattr(engine.dispatcher, "commit_failure_or_retry", _fail_commit_once)

            await engine.start_task("task_rec20")
            await engine.wait_until_idle(timeout=5.0)

            with db.read_snapshot() as conn:
                t_status = conn.execute(
                    "SELECT status FROM tasks WHERE task_id = 'task_rec20'"
                ).fetchone()["status"]
                b_row = conn.execute(
                    "SELECT status, reclaim_count, retry_count FROM frame_batches "
                    "WHERE batch_id = ?",
                    (batch_ids[0],),
                ).fetchone()
            assert t_status == "COMPLETED"
            assert b_row["status"] == "SUCCEEDED"
            assert b_row["reclaim_count"] >= 1
            assert b_row["retry_count"] == 0
        finally:
            await engine.shutdown()
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Issue #28: Playground partial guardrail override preserves persisted DB defaults
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_issue28_playground_partial_guardrail_override_preserves_persisted_defaults(
    tmp_path: Path,
) -> None:
    config = Config(data_dir=tmp_path / "data")
    app = create_app(config)

    async with app.router.lifespan_context(app):
        db = app.state.database
        service: PlaygroundService = app.state.playground_service

        # Persist non-default global guardrails: max_box_coverage=0.70, nms_iou=0.25!
        with db.write_tx() as conn:
            _seed_endpoint(conn, "ep_pg28")
            set_setting(
                conn,
                "inference_defaults",
                {
                    "min_box_px": 30.0,
                    "max_box_coverage": 0.70,
                    "full_tile_coverage": 0.60,
                    "nms_iou": 0.25,
                    "batch_size": 8,
                },
            )

        # Return two detections on a 100x100 image (pixel coordinates):
        # 1) 15x15 box -> passes min_box_px=12 override (would fail persisted 30.0)
        # 2) 86x86 box -> 73.96% area (> persisted 0.70 -> MUST be filtered as FULL_FRAME_COVERAGE,
        #    NOT allowed by code default 0.95!)
        async def _mock_vision(_req: httpx.Request) -> httpx.Response:
            payload = [
                {"target": "车辆", "bbox": [5, 5, 20, 20], "confidence": 0.9},
                {"target": "车辆", "bbox": [10, 10, 96, 96], "confidence": 0.8},
            ]
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {"content": json.dumps(payload, ensure_ascii=False)},
                        }
                    ]
                },
            )

        await service.openai_client.aclose()
        service.openai_client = OpenAIVisionClient(transport=httpx.MockTransport(_mock_vision))

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            up = await client.post(
                "/api/playground/upload",
                headers=CSRF_HEADERS,
                files={"file": ("test.jpg", _make_jpeg_bytes(100, 100), "image/jpeg")},
            )
            assert up.status_code == 200
            sid = up.json()["session_id"]

            # Partial override: ONLY min_box_px=12.0 is provided!
            r_partial = await client.post(
                "/api/playground/run",
                headers=CSRF_HEADERS,
                json={
                    "session_id": sid,
                    "endpoint_ids": ["ep_pg28"],
                    "mode": "TARGET_SIMULATION",
                    "targets": ["车辆"],
                    "coord_space": "pixels",
                    "guardrails": {"min_box_px": 12.0},
                },
            )
            assert r_partial.status_code == 200
            frame_res = r_partial.json()["results"][0]["frames"][0]
            # 15x15 box kept (min_box_px=12 applied); 86x86 box filtered by persisted 0.70!
            assert len(frame_res["valid_detections"]) == 1
            assert frame_res["valid_detections"][0]["w"] == pytest.approx(15.0)
            assert len(frame_res["filtered_detections"]) == 1
            assert frame_res["filtered_detections"][0]["filtered_reason"] == "FULL_IMAGE_BOX"

            # Explicit full override (including code-default 0.95) overrides persisted 0.70!
            r_full = await client.post(
                "/api/playground/run",
                headers=CSRF_HEADERS,
                json={
                    "session_id": sid,
                    "endpoint_ids": ["ep_pg28"],
                    "mode": "TARGET_SIMULATION",
                    "targets": ["车辆"],
                    "coord_space": "pixels",
                    "guardrails": {
                        "min_box_px": 12.0,
                        "max_box_coverage": 0.95,
                        "full_tile_coverage": 0.95,
                        "nms_iou": 0.50,
                    },
                },
            )
            assert r_full.status_code == 200
            frame_res_full = r_full.json()["results"][0]["frames"][0]
            assert len(frame_res_full["valid_detections"]) == 2
            assert frame_res_full["filtered_detections"] == []


# ---------------------------------------------------------------------------
# Issue #30: Same-epoch late success cannot clear cooldown after reclaim failure
# ---------------------------------------------------------------------------


def test_issue30_late_same_epoch_success_after_reclaim_failure_preserves_cooldown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, db = _prepare_db(tmp_path)
    try:
        with db.write_tx() as conn:
            ep = _seed_endpoint(conn, "ep_cd", max_concurrency=2)
            t1 = _seed_target(conn, "t_1", "车辆")
            t2 = _seed_target(conn, "t_2", "行人")
        snapshot, _, _ = _seed_task_with_frame_and_batches(
            config,
            db,
            task_id="task_cd30",
            status="RUNNING",
            run_epoch=1,
            endpoints=[ep],
            targets=[t1, t2],
            tile_mode="GRID_2X2",
            batch_size=2,
        )

        clock = [100.0]
        dispatcher = BatchDispatcher(db, default_cooldown_sec=60.0, monotonic_fn=lambda: clock[0])
        ep_snap = snapshot["endpoints"][0]

        lease1 = dispatcher.acquire_lease(
            task_id="task_cd30", expected_run_epoch=1, endpoint_snapshot=ep_snap
        )
        lease2 = dispatcher.acquire_lease(
            task_id="task_cd30", expected_run_epoch=1, endpoint_snapshot=ep_snap
        )
        assert lease1 is not None and lease2 is not None
        assert lease1.health_epoch == lease2.health_epoch == 1
        assert not lease1.is_half_open_probe and not lease2.is_half_open_probe

        # Inject DB write error into bulk reclaim during handle_endpoint_fault(lease1).
        real_reclaim = dispatcher.reclaim_endpoint_batches

        def _boom_reclaim(*_args: Any, **_kwargs: Any) -> int:
            raise sqlite3.OperationalError("bulk reclaim write error")

        monkeypatch.setattr(dispatcher, "reclaim_endpoint_batches", _boom_reclaim)
        with pytest.raises(sqlite3.OperationalError):
            dispatcher.handle_endpoint_fault(
                lease1,
                error_code="HTTP_429",
                error_message="rate limited",
            )

        assert dispatcher.is_endpoint_in_cooldown("ep_cd") is True
        state_after_fault = dispatcher.get_health_state("ep_cd")
        assert state_after_fault.health_epoch > lease2.health_epoch
        assert "HTTP_429" in (state_after_fault.last_error or "")

        # lease2 (still RUNNING in DB because bulk reclaim failed) finishes successfully:
        # DB commit applies, YET cooldown & last_error MUST remain intact!
        applied = dispatcher.commit_success(
            lease2,
            actual_model="demo-vl",
            actual_parser_profile="json_bbox",
            latency_ms=25,
            prompt_tokens=10,
            completion_tokens=5,
            raw_response_excerpt="[]",
            detections=[],
            judgments=[
                ViewJudgment("t_1", "NEGATIVE", None),
                ViewJudgment("t_2", "NEGATIVE", None),
            ],
        )
        assert applied is True
        assert dispatcher.is_endpoint_in_cooldown("ep_cd") is True
        assert "HTTP_429" in (dispatcher.get_health_state("ep_cd").last_error or "")

        # Only after cooldown expires and a half-open probe succeeds does cooldown clear!
        monkeypatch.setattr(dispatcher, "reclaim_endpoint_batches", real_reclaim)
        clock[0] = 165.0
        probe = dispatcher.acquire_lease(
            task_id="task_cd30", expected_run_epoch=1, endpoint_snapshot=ep_snap
        )
        assert probe is not None and probe.is_half_open_probe is True
        assert (
            dispatcher.commit_success(
                probe,
                actual_model="demo-vl",
                actual_parser_profile="json_bbox",
                latency_ms=15,
                prompt_tokens=10,
                completion_tokens=5,
                raw_response_excerpt="[]",
                detections=[],
                judgments=[
                    ViewJudgment("t_1", "NEGATIVE", None),
                    ViewJudgment("t_2", "NEGATIVE", None),
                ],
            )
            is True
        )
        assert dispatcher.is_endpoint_in_cooldown("ep_cd") is False
        assert dispatcher.get_health_state("ep_cd").half_open_in_flight is False
    finally:
        db.close()


def test_issue30_commit_failure_threshold_reclaim_error_preserves_cooldown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, db = _prepare_db(tmp_path)
    try:
        with db.write_tx() as conn:
            ep = _seed_endpoint(conn, "ep_cd2", max_concurrency=2)
            t1 = _seed_target(conn, "t_1", "车辆")
        snapshot, _, _ = _seed_task_with_frame_and_batches(
            config,
            db,
            task_id="task_cd30b",
            status="RUNNING",
            run_epoch=1,
            endpoints=[ep],
            targets=[t1],
            tile_mode="GRID_2X2",
            batch_size=1,
        )
        clock = [200.0]
        dispatcher = BatchDispatcher(
            db,
            default_cooldown_sec=60.0,
            consecutive_failure_threshold=1,
            monotonic_fn=lambda: clock[0],
        )
        ep_snap = snapshot["endpoints"][0]
        l1 = dispatcher.acquire_lease(
            task_id="task_cd30b", expected_run_epoch=1, endpoint_snapshot=ep_snap
        )
        l2 = dispatcher.acquire_lease(
            task_id="task_cd30b", expected_run_epoch=1, endpoint_snapshot=ep_snap
        )
        assert l1 is not None and l2 is not None

        def _boom_reclaim(*_args: Any, **_kwargs: Any) -> int:
            raise sqlite3.OperationalError("reclaim failed")

        monkeypatch.setattr(dispatcher, "reclaim_endpoint_batches", _boom_reclaim)
        with pytest.raises(sqlite3.OperationalError):
            dispatcher.commit_failure_or_retry(
                l1,
                error_code="HTTP_500",
                error_message="server error",
                max_retries=2,
                record_endpoint_failure=True,
            )

        assert dispatcher.is_endpoint_in_cooldown("ep_cd2") is True
        applied = dispatcher.commit_success(
            l2,
            actual_model="demo-vl",
            actual_parser_profile="json_bbox",
            latency_ms=12,
            prompt_tokens=5,
            completion_tokens=3,
            raw_response_excerpt="[]",
            detections=[],
            judgments=[ViewJudgment("t_1", "NEGATIVE", None)],
        )
        assert applied is True
        assert dispatcher.is_endpoint_in_cooldown("ep_cd2") is True
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Issue #31: Delete task reports frame cleanup failure and allows safe retry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_issue31_delete_task_reports_cleanup_failure_and_supports_safe_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = Config(data_dir=tmp_path / "data")
    app = create_app(config)

    async with app.router.lifespan_context(app):
        db = app.state.database
        with db.write_tx() as conn:
            ep = _seed_endpoint(conn, "ep_31")
            t1 = _seed_target(conn, "t_31", "车辆")
        _seed_task_with_frame_and_batches(
            config,
            db,
            task_id="task_c31_a",
            status="COMPLETED",
            run_epoch=1,
            endpoints=[ep],
            targets=[t1],
        )
        _seed_task_with_frame_and_batches(
            config,
            db,
            task_id="task_c31_b",
            status="COMPLETED",
            run_epoch=1,
            endpoints=[ep],
            targets=[t1],
        )
        _seed_task_with_frame_and_batches(
            config,
            db,
            task_id="task_c31_ok",
            status="COMPLETED",
            run_epoch=1,
            endpoints=[ep],
            targets=[t1],
        )

        dir_a = config.frames_dir / "task_c31_a"
        dir_b = config.frames_dir / "task_c31_b"
        dir_ok = config.frames_dir / "task_c31_ok"
        assert dir_a.is_dir() and dir_b.is_dir() and dir_ok.is_dir()

        real_rmtree = shutil.rmtree

        def _failing_rmtree(path: Any, *args: Any, **kwargs: Any) -> None:
            if Path(path).name in ("task_c31_a", "task_c31_b"):
                onerror = kwargs.get("onerror")
                exc = PermissionError(errno.EACCES, "Permission denied", str(path))
                if callable(onerror):
                    onerror(os.unlink, str(path), (type(exc), exc, None))
                    return
                raise exc
            real_rmtree(path, *args, **kwargs)

        monkeypatch.setattr(shutil, "rmtree", _failing_rmtree)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Normal delete still returns 204 when cleanup succeeds.
            r_ok = await client.delete("/api/tasks/task_c31_ok", headers=CSRF_HEADERS)
            assert r_ok.status_code == 204
            assert not dir_ok.exists()

            # Failed physical cleanup returns 200 JSON with explicit residual path & warning.
            r_fail_a = await client.delete("/api/tasks/task_c31_a", headers=CSRF_HEADERS)
            assert r_fail_a.status_code == 200
            body_a = r_fail_a.json()
            assert body_a["task_id"] == "task_c31_a"
            assert body_a["deleted"] is True
            assert body_a["cleanup_status"] == "FAILED"
            assert body_a["remaining_path"] == str(dir_a)
            assert "Permission denied" in body_a["error"]
            assert dir_a.is_dir()
            assert (await client.get("/api/tasks/task_c31_a")).status_code == 404

            r_fail_b = await client.delete("/api/tasks/task_c31_b", headers=CSRF_HEADERS)
            assert r_fail_b.status_code == 200
            assert r_fail_b.json()["cleanup_status"] == "FAILED"

            # /api/system/status surfaces both pending_frame_cleanups!
            sys_status = (await client.get("/api/system/status")).json()
            pending_ids = [item["task_id"] for item in sys_status["pending_frame_cleanups"]]
            assert pending_ids == ["task_c31_a", "task_c31_b"]

            # Restore permissions/rmtree and test BOTH retry paths:
            # 1) Retry DELETE /api/tasks/task_c31_a -> succeeds 204 and clears entry!
            monkeypatch.setattr(shutil, "rmtree", real_rmtree)
            r_retry_del = await client.delete("/api/tasks/task_c31_a", headers=CSRF_HEADERS)
            assert r_retry_del.status_code == 204
            assert not dir_a.exists()

            # 2) Retry remaining via POST /api/system/cleanup-pending -> cleans task_c31_b!
            r_cleanup = await client.post("/api/system/cleanup-pending", headers=CSRF_HEADERS)
            assert r_cleanup.status_code == 200
            cleanup_body = r_cleanup.json()
            assert cleanup_body["cleaned"] == ["task_c31_b"]
            assert cleanup_body["failed"] == []
            assert cleanup_body["pending_frame_cleanups"] == []
            assert not dir_b.exists()

            sys_after = (await client.get("/api/system/status")).json()
            assert sys_after["pending_frame_cleanups"] == []
