"""Regression tests for Audit Fix Partition C (Scheduler, Engine, API, Playground, Export)."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import importlib.util
import io
import json
import logging
import shutil
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import pytest
from PIL import Image

from frame_labeler.api.app import create_app
from frame_labeler.config import Config, utc_now
from frame_labeler.db.connection import Database
from frame_labeler.db.migrations import migrate
from frame_labeler.db.repositories import set_setting
from frame_labeler.export.planner import (
    ExportIntegrityError,
    ExportOptions,
    build_export_plan_from_snapshot,
    list_task_exports,
    run_task_export,
    validate_box,
)
from frame_labeler.inference.limiter import EndpointLimiterPool
from frame_labeler.inference.openai_client import OpenAIVisionClient, VisionCallResult
from frame_labeler.media import video_probe
from frame_labeler.media.extractor import ExtractedFrame
from frame_labeler.media.video_probe import FileStatSnapshot
from frame_labeler.playground import service as playground_service_module
from frame_labeler.playground.service import (
    PlaygroundForbiddenError,
    PlaygroundService,
    PlaygroundStorageQuotaError,
)
from frame_labeler.scheduler import engine as engine_module
from frame_labeler.scheduler.batching import (
    DEFAULT_GROUP_NAME,
    build_batch_plan,
    build_task_snapshot,
    estimate_task_requests,
    plan_appended_targets,
)
from frame_labeler.scheduler.dispatcher import BatchDispatcher
from frame_labeler.scheduler.engine import TaskEngine
from frame_labeler.scheduler.recovery import recover_startup
from frame_labeler.scheduler.state_machine import (
    InvalidTaskConfigError,
    TaskConflictError,
    TaskNotFoundError,
    TaskStateMachine,
)

CSRF_HEADERS = {
    "Origin": "http://testserver",
    "Host": "testserver",
    "X-Requested-With": "frame-labeler",
}


def _load_phase0_cvat_module() -> Any:
    script_path = Path(__file__).resolve().parents[2] / "scripts" / "phase0_verify_cvat_pack.py"
    spec = importlib.util.spec_from_file_location("phase0_verify_cvat_pack_mod", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _make_jpeg_bytes(
    width: int = 128,
    height: int = 96,
    color: tuple[int, int, int] = (40, 120, 200),
) -> bytes:
    img = Image.new("RGB", (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def _write_jpeg(path: Path, width: int = 128, height: int = 96) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_make_jpeg_bytes(width, height))


def _prepare_db(tmp_path: Path) -> tuple[Config, Database]:
    config = Config(data_dir=tmp_path / "data")
    config.prepare_directories()
    db = Database(config.database_path)
    migrate(db)
    return config, db


def _seed_endpoint(
    conn: sqlite3.Connection,
    endpoint_id: str = "ep_1",
    *,
    name: str = "Node-1",
    base_url: str = "http://ep1.local/v1",
    model: str = "demo-vl",
    mode: str = "DETECTION",
    parser_profile: str = "json_bbox",
    max_concurrency: int = 2,
    config_version: int = 1,
) -> dict[str, Any]:
    now = utc_now()
    conn.execute(
        """
        INSERT INTO endpoints (
            endpoint_id, name, base_url, model, mode, parser_profile,
            max_concurrency, timeout_sec, max_image_edge, enabled, archived,
            config_version, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, 30, 0, 1, 0, ?, ?, ?)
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
            now,
            now,
        ),
    )
    return {
        "endpoint_id": endpoint_id,
        "name": name,
        "base_url": base_url,
        "model": model,
        "mode": mode,
        "parser_profile": parser_profile,
        "max_concurrency": max_concurrency,
        "timeout_sec": 30,
        "max_image_edge": 0,
        "enabled": 1,
        "archived": 0,
        "config_version": config_version,
    }


def _seed_target(
    conn: sqlite3.Connection,
    target_id: str = "t_1",
    name: str = "安全帽",
    group_name: str = DEFAULT_GROUP_NAME,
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


def _seed_running_task_with_frame(
    config: Config,
    db: Database,
    *,
    task_id: str = "task_1",
    status: str = "RUNNING",
    run_epoch: int = 1,
    max_retries: int = 0,
    batch_count: int = 1,
    width: int = 640,
    height: int = 480,
    mode: str = "DETECTION",
    parser_profile: str = "json_bbox",
    create_frame_file: bool = True,
) -> tuple[dict[str, Any], int, str]:
    now = utc_now()
    video_sha = hashlib.sha256(f"video-{task_id}".encode("utf-8")).hexdigest()
    with db.write_tx() as conn:
        ep = _seed_endpoint(conn, "ep_1", mode=mode, parser_profile=parser_profile)
        targets = [
            _seed_target(conn, f"t_{idx}", f"目标_{idx}")
            for idx in range(1, batch_count + 1)
        ]
        snapshot = build_task_snapshot(
            mode=mode,
            frame_interval_sec=2.0,
            tile_mode="FULL",
            tile_overlap=0.15,
            batch_size=1,
            endpoints=[ep],
            targets=targets,
            blank_filter={"enabled": False},
            dedup={"enabled": False},
            guardrails={},
            max_retries=max_retries,
            endpoint_cooldown_sec=60,
        )
        conn.execute(
            """
            INSERT INTO tasks (
                task_id, name, status, run_epoch, snapshot_json, endpoint_ids_json,
                allow_mixed_endpoints, estimated_requests, created_at, updated_at
            )
            VALUES (?, 'Audit Task', ?, ?, ?, '["ep_1"]', 0, ?, ?, ?)
            """,
            (
                task_id,
                status,
                run_epoch,
                json.dumps(snapshot, ensure_ascii=False),
                batch_count,
                now,
                now,
            ),
        )
        conn.execute(
            """
            INSERT INTO videos (
                video_id, task_id, sort_order, source_path, sha256,
                duration_ms, status, created_at, updated_at
            )
            VALUES ('vid_1', ?, 0, '/tmp/clip.mp4', ?, 4000, 'DONE', ?, ?)
            """,
            (task_id, video_sha, now, now),
        )
        cursor = conn.execute(
            """
            INSERT INTO frames (
                task_id, video_id, frame_index_in_video, file_name, target_t_ms,
                actual_pts_ms, width, height, preprocess_status, inference_status,
                result_revision, created_at, updated_at
            )
            VALUES (?, 'vid_1', 0, 'pending.jpg', 0, 0, ?, ?, 'RETAINED', 'PENDING', 1, ?, ?)
            """,
            (task_id, width, height, now, now),
        )
        frame_id = int(cursor.lastrowid)
        file_name = f"{video_sha[:8]}_{frame_id}_t0.jpg"
        conn.execute(
            "UPDATE frames SET file_name = ? WHERE frame_id = ?",
            (file_name, frame_id),
        )
        for entry in snapshot["batch_plan"]:
            conn.execute(
                """
                INSERT INTO frame_batches (
                    task_id, frame_id, tile_index, batch_index, target_ids_json,
                    result_revision, is_active, lease_version, status,
                    retry_count, reclaim_count, created_at, updated_at
                )
                VALUES (?, ?, 0, ?, ?, 1, 1, 0, 'PENDING', 0, 0, ?, ?)
                """,
                (
                    task_id,
                    frame_id,
                    int(entry["batch_index"]),
                    json.dumps(entry["target_ids"], ensure_ascii=False),
                    now,
                    now,
                ),
            )
    if create_frame_file:
        _write_jpeg(config.frames_dir / task_id / file_name, width=width, height=height)
    return snapshot, frame_id, file_name


class _MemUpload:
    def __init__(self, filename: str, data: bytes, chunk_delay: float = 0.0) -> None:
        self.filename = filename
        self._buf = io.BytesIO(data)
        self._chunk_delay = chunk_delay

    async def read(self, size: int = -1) -> bytes:
        if self._chunk_delay > 0:
            await asyncio.sleep(self._chunk_delay)
        return self._buf.read(size)


# ---------------------------------------------------------------------------
# Item 1: Unhandled attempt exceptions & widened image decode catch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_item01_unhandled_attempt_exception_commits_internal_error_no_orphan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    config, db = _prepare_db(tmp_path)
    try:
        snapshot, _, _ = _seed_running_task_with_frame(
            config, db, task_id="task_crash", status="QUEUED", run_epoch=0, max_retries=0
        )
        secret_key = "sk-attempt-crash-secret-777"

        def _boom(*args: Any, **kwargs: Any) -> str:
            raise RuntimeError(
                f"prompt crash leaking {secret_key} and Authorization: Bearer bearer-secret-999"
            )

        monkeypatch.setattr(engine_module, "build_batch_prompt", _boom)

        engine = TaskEngine(
            config,
            db,
            api_key_provider=lambda _ep: secret_key,
        )
        try:
            with caplog.at_level(logging.ERROR, logger="frame_labeler.scheduler.engine"):
                await engine.start_task("task_crash")
                await engine.wait_until_idle(timeout=5.0)
        finally:
            await engine.shutdown()

        with db.read_snapshot() as conn:
            task = conn.execute(
                "SELECT status FROM tasks WHERE task_id = 'task_crash'"
            ).fetchone()
            batch = conn.execute(
                """
                SELECT status, error_code, error_message
                FROM frame_batches
                WHERE task_id = 'task_crash'
                """
            ).fetchone()

        assert task["status"] == "COMPLETED_WITH_FAILURES"
        assert batch["status"] == "FAILED"
        assert batch["error_code"] == "INTERNAL_ERROR"
        assert secret_key not in (batch["error_message"] or "")
        assert "bearer-secret-999" not in (batch["error_message"] or "")
        for record in caplog.records:
            msg = record.getMessage()
            assert secret_key not in msg
            assert "bearer-secret-999" not in msg
    finally:
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: Image.DecompressionBombError("image exceeds pixel limit"),
        lambda: SyntaxError("broken jpeg syntax"),
        lambda: ValueError("corrupt image mode"),
    ],
)
async def test_item01_corrupt_image_decode_exceptions_caught(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exc_factory: Any,
) -> None:
    config, db = _prepare_db(tmp_path)
    try:
        snapshot, _, _ = _seed_running_task_with_frame(
            config, db, task_id="task_img_err", status="QUEUED", run_epoch=0, max_retries=0
        )

        def _bad_decode(*args: Any, **kwargs: Any) -> tuple[str, tuple[int, int]]:
            raise exc_factory()

        monkeypatch.setattr(engine_module, "_prepare_tile_data_url", _bad_decode)
        engine = TaskEngine(config, db, api_key_provider=lambda _ep: None)
        try:
            await engine.start_task("task_img_err")
            await engine.wait_until_idle(timeout=5.0)
            health = engine.dispatcher.get_health_state("ep_1")
            assert health.consecutive_failures == 0
            assert health.cooldown_until is None
        finally:
            await engine.shutdown()

        with db.read_snapshot() as conn:
            batch = conn.execute(
                "SELECT status, error_code FROM frame_batches WHERE task_id = 'task_img_err'"
            ).fetchone()
        assert batch["status"] == "FAILED"
        assert batch["error_code"] == "MISSING_FILE"
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Item 2: Permanent half_open_in_flight leak on exceptions
# ---------------------------------------------------------------------------


def test_item02_half_open_probe_released_on_acquire_and_commit_exceptions(
    tmp_path: Path,
) -> None:
    config, db = _prepare_db(tmp_path)
    try:
        snapshot, _, _ = _seed_running_task_with_frame(
            config, db, task_id="task_ho", status="RUNNING", run_epoch=1, batch_count=3
        )
        ep_snap = snapshot["endpoints"][0]
        now_t = [100.0]
        dispatcher = BatchDispatcher(db, default_cooldown_sec=10.0, monotonic_fn=lambda: now_t[0])

        def _enter_expired_cooldown() -> None:
            state = dispatcher.get_health_state("ep_1")
            state.cooldown_until = now_t[0] - 1.0
            state.half_open_in_flight = False

        # Case A: acquire_lease fails inside write_tx -> half_open_in_flight cleared
        _enter_expired_cooldown()
        real_write_tx = db.write_tx

        @contextmanager
        def _boom_write_tx():
            raise sqlite3.OperationalError("simulated lock error")
            yield  # pragma: no cover

        db.write_tx = _boom_write_tx  # type: ignore[method-assign]
        with pytest.raises(sqlite3.OperationalError):
            dispatcher.acquire_lease(
                task_id="task_ho", expected_run_epoch=1, endpoint_snapshot=ep_snap
            )
        db.write_tx = real_write_tx  # type: ignore[method-assign]
        assert dispatcher.get_health_state("ep_1").half_open_in_flight is False

        # Case B: commit_success raises inside write_tx -> half_open_in_flight cleared
        _enter_expired_cooldown()
        lease_b = dispatcher.acquire_lease(
            task_id="task_ho", expected_run_epoch=1, endpoint_snapshot=ep_snap
        )
        assert lease_b is not None and lease_b.is_half_open_probe is True
        assert dispatcher.get_health_state("ep_1").half_open_in_flight is True

        db.write_tx = _boom_write_tx  # type: ignore[method-assign]
        with pytest.raises(sqlite3.OperationalError):
            dispatcher.commit_success(
                lease_b,
                actual_model="demo-vl",
                actual_parser_profile="json_bbox",
                latency_ms=10,
                prompt_tokens=1,
                completion_tokens=1,
                raw_response_excerpt="[]",
                detections=[],
                judgments=[],
            )
        db.write_tx = real_write_tx  # type: ignore[method-assign]
        assert dispatcher.get_health_state("ep_1").half_open_in_flight is False
        assert dispatcher.get_health_state("ep_1").in_flight == 0

        # Case C: commit_failure_or_retry raises inside write_tx -> half_open_in_flight cleared
        _enter_expired_cooldown()
        lease_c = dispatcher.acquire_lease(
            task_id="task_ho", expected_run_epoch=1, endpoint_snapshot=ep_snap
        )
        assert lease_c is not None and lease_c.is_half_open_probe is True
        db.write_tx = _boom_write_tx  # type: ignore[method-assign]
        with pytest.raises(sqlite3.OperationalError):
            dispatcher.commit_failure_or_retry(
                lease_c, error_code="HTTP_5XX", error_message="err", max_retries=1
            )
        db.write_tx = real_write_tx  # type: ignore[method-assign]
        assert dispatcher.get_health_state("ep_1").half_open_in_flight is False
        assert dispatcher.get_health_state("ep_1").in_flight == 0

        # Case D: handle_endpoint_fault raises inside write_tx -> half_open_in_flight cleared
        _enter_expired_cooldown()
        lease_d = dispatcher.acquire_lease(
            task_id="task_ho", expected_run_epoch=1, endpoint_snapshot=ep_snap
        )
        assert lease_d is not None and lease_d.is_half_open_probe is True
        db.write_tx = _boom_write_tx  # type: ignore[method-assign]
        with pytest.raises(sqlite3.OperationalError):
            dispatcher.handle_endpoint_fault(
                lease_d, error_code="HTTP_429", error_message="rate limit"
            )
        db.write_tx = real_write_tx  # type: ignore[method-assign]
        assert dispatcher.get_health_state("ep_1").half_open_in_flight is False
        assert dispatcher.get_health_state("ep_1").in_flight == 0
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Item 3: IEEE-754 boundary ULP precision bug in validate_box
# ---------------------------------------------------------------------------


def test_item03_ieee754_edge_touching_box_1920x1080_exports_and_verifies(
    tmp_path: Path,
) -> None:
    phase0 = _load_phase0_cvat_module()
    # Normalized [461, 400, 1000, 600] on 1920x1080 -> x=885.12, y=432.0, w=1034.88, h=216.0
    x = 461 / 1000.0 * 1920.0
    y = 400 / 1000.0 * 1080.0
    w = (1000 / 1000.0 * 1920.0) - x
    h = (600 / 1000.0 * 1080.0) - y
    assert 1920.0 - w < x  # Confirm this exact pair hits the IEEE-754 subtraction ULP edge

    validate_box((x, y, w, h), (1920, 1080), "planner-edge")
    phase0._validate_box((x, y, w, h), (1920, 1080), "phase0-edge")

    # Genuine out-of-bounds boxes must still be rejected in both implementations
    with pytest.raises(ExportIntegrityError):
        validate_box((x, y, w + 1e-4, h), (1920, 1080), "planner-oob")
    with pytest.raises(ValueError):
        phase0._validate_box((x, y, w + 1e-4, h), (1920, 1080), "phase0-oob")
    with pytest.raises(ExportIntegrityError):
        validate_box((-1e-6, y, 10.0, 10.0), (1920, 1080), "planner-neg")
    with pytest.raises(ValueError):
        phase0._validate_box((-1e-6, y, 10.0, 10.0), (1920, 1080), "phase0-neg")

    # Full DB -> run_task_export -> Phase 0 verify_cvat_pack_static verification
    config, db = _prepare_db(tmp_path)
    try:
        _, frame_id, _ = _seed_running_task_with_frame(
            config,
            db,
            task_id="task_edge",
            status="COMPLETED",
            run_epoch=1,
            width=1920,
            height=1080,
        )
        now = utc_now()
        with db.write_tx() as conn:
            batch_id = int(
                conn.execute(
                    "SELECT batch_id FROM frame_batches WHERE task_id = 'task_edge'"
                ).fetchone()["batch_id"]
            )
            conn.execute(
                """
                UPDATE frame_batches
                SET status = 'SUCCEEDED', endpoint_id = 'ep_1', actual_model = 'demo-vl',
                    actual_parser_profile = 'json_bbox', finished_at = ?, updated_at = ?
                WHERE batch_id = ?
                """,
                (now, now, batch_id),
            )
            conn.execute(
                """
                INSERT INTO detections (
                    task_id, frame_id, tile_index, batch_id, result_revision,
                    target_id, x, y, w, h, confidence, touches_tile_edge,
                    filtered_reason, suppressed_by, endpoint_id, created_at
                )
                VALUES ('task_edge', ?, 0, ?, 1, 't_1', ?, ?, ?, ?, 0.9, 1, NULL, NULL, 'ep_1', ?)
                """,
                (frame_id, batch_id, x, y, w, h, now),
            )
            conn.execute(
                """
                INSERT INTO target_view_judgments (
                    task_id, frame_id, tile_index, target_id, batch_id,
                    result_revision, status, reason, created_at
                )
                VALUES ('task_edge', ?, 0, 't_1', ?, 1, 'POSITIVE', NULL, ?)
                """,
                (frame_id, batch_id, now),
            )
            conn.execute(
                """
                UPDATE frames
                SET inference_status = 'COMPLETE', hit_target_count = 1
                WHERE frame_id = ?
                """,
                (frame_id,),
            )

        active_exports: dict[str, int] = {}
        export_lock = threading.Lock()
        result = run_task_export(
            config=config,
            database=db,
            task_id="task_edge",
            active_exports=active_exports,
            export_lock=export_lock,
            options=ExportOptions(),
        )
        report = phase0.verify_cvat_pack_static(result.export_dir)
        assert report["ok"] is True, report["errors"]
        assert report["errors"] == []
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Item 4: active_exports TOCTOU total order, runner teardown 409, safe_path_component
# ---------------------------------------------------------------------------


def test_item04_export_lock_total_order_with_delete_task(tmp_path: Path) -> None:
    config, db = _prepare_db(tmp_path)
    try:
        _, frame_id, _ = _seed_running_task_with_frame(
            config, db, task_id="task_lock", status="COMPLETED", run_epoch=1
        )
        now = utc_now()
        with db.write_tx() as conn:
            batch_id = int(
                conn.execute(
                    "SELECT batch_id FROM frame_batches WHERE task_id = 'task_lock'"
                ).fetchone()["batch_id"]
            )
            conn.execute(
                """
                UPDATE frame_batches
                SET status = 'SUCCEEDED', endpoint_id = 'ep_1', actual_model = 'demo-vl',
                    actual_parser_profile = 'json_bbox', finished_at = ?, updated_at = ?
                WHERE batch_id = ?
                """,
                (now, now, batch_id),
            )
            conn.execute(
                """
                INSERT INTO detections (
                    task_id, frame_id, tile_index, batch_id, result_revision,
                    target_id, x, y, w, h, confidence, touches_tile_edge,
                    filtered_reason, suppressed_by, endpoint_id, created_at
                )
                VALUES (
                    'task_lock', ?, 0, ?, 1, 't_1', 10, 10, 50, 50, 0.9, 0, NULL, NULL, 'ep_1', ?
                )
                """,
                (frame_id, batch_id, now),
            )
            conn.execute(
                """
                INSERT INTO target_view_judgments (
                    task_id, frame_id, tile_index, target_id, batch_id,
                    result_revision, status, reason, created_at
                )
                VALUES ('task_lock', ?, 0, 't_1', ?, 1, 'POSITIVE', NULL, ?)
                """,
                (frame_id, batch_id, now),
            )

        active_exports: dict[str, int] = {}
        export_lock = threading.Lock()
        lock_held_at_snapshot_entry = False
        count_at_snapshot_entry = 0
        lock_released_during_paging = False

        real_read_snapshot = db.read_snapshot

        @contextmanager
        def _observed_read_snapshot():
            nonlocal lock_held_at_snapshot_entry, count_at_snapshot_entry
            lock_held_at_snapshot_entry = export_lock.locked()
            count_at_snapshot_entry = active_exports.get("task_lock", 0)
            with real_read_snapshot() as conn:
                yield conn

        db.read_snapshot = _observed_read_snapshot  # type: ignore[method-assign]

        sm = TaskStateMachine(config, db)
        delete_conflict_seen = False

        def _on_page(_page_idx: int, _frame_ids: list[int]) -> None:
            nonlocal lock_released_during_paging, delete_conflict_seen
            lock_released_during_paging = not export_lock.locked()
            try:
                sm.delete_task(
                    "task_lock",
                    active_exports=active_exports,
                    active_exports_lock=export_lock,
                )
            except TaskConflictError:
                delete_conflict_seen = True

        result = run_task_export(
            config=config,
            database=db,
            task_id="task_lock",
            active_exports=active_exports,
            export_lock=export_lock,
            on_snapshot_page=_on_page,
        )
        db.read_snapshot = real_read_snapshot  # type: ignore[method-assign]
        assert result.export_dir.is_dir()
        assert lock_held_at_snapshot_entry is True
        assert count_at_snapshot_entry == 1
        assert lock_released_during_paging is True
        assert delete_conflict_seen is True
        assert active_exports == {}

        # Case 2: delete_task holds active_exports_lock across DB DELETE; concurrent export
        # waiting on export_lock pins its snapshot AFTER delete commits and gets TaskNotFoundError.
        entered_delete_tx = threading.Event()
        release_delete_tx = threading.Event()
        real_write_tx = db.write_tx

        @contextmanager
        def _paused_write_tx():
            with real_write_tx() as conn:
                entered_delete_tx.set()
                release_delete_tx.wait(timeout=5.0)
                yield conn

        db.write_tx = _paused_write_tx  # type: ignore[method-assign]

        export_exc: list[BaseException] = []

        def _run_del() -> None:
            sm.delete_task(
                "task_lock",
                active_exports=active_exports,
                active_exports_lock=export_lock,
            )

        def _run_exp() -> None:
            try:
                run_task_export(
                    config=config,
                    database=db,
                    task_id="task_lock",
                    active_exports=active_exports,
                    export_lock=export_lock,
                )
            except BaseException as exc:  # noqa: BLE001
                export_exc.append(exc)

        t_del = threading.Thread(target=_run_del)
        t_del.start()
        assert entered_delete_tx.wait(timeout=5.0)

        t_exp = threading.Thread(target=_run_exp)
        t_exp.start()
        time.sleep(0.05)
        release_delete_tx.set()
        t_del.join(timeout=5.0)
        t_exp.join(timeout=5.0)
        db.write_tx = real_write_tx  # type: ignore[method-assign]

        assert len(export_exc) == 1
        assert isinstance(export_exc[0], TaskNotFoundError)
        assert active_exports == {}
    finally:
        db.close()


@pytest.mark.asyncio
async def test_item04_delete_task_rejects_undrained_runner_unsafe_id_and_symlink(
    tmp_path: Path,
) -> None:
    config = Config(data_dir=tmp_path / "data")
    app = create_app(config)
    async with app.router.lifespan_context(app):
        db = app.state.database
        engine = app.state.task_engine
        _seed_running_task_with_frame(
            config, db, task_id="task_runner", status="PAUSED", run_epoch=1
        )

        # Simulate an un-drained active runner for a PAUSED task -> DELETE must return 409!
        blocker = asyncio.Event()
        fake_runner = asyncio.create_task(blocker.wait())
        with engine._runner_state_lock:
            engine._active_task_id = "task_runner"
            engine._runner_task = fake_runner
            engine._runners_by_task["task_runner"] = {fake_runner}

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r_409 = await client.delete("/api/tasks/task_runner", headers=CSRF_HEADERS)
            assert r_409.status_code == 409

            blocker.set()
            await fake_runner
            with engine._runner_state_lock:
                engine._active_task_id = None
                engine._runner_task = None
                engine._runners_by_task.pop("task_runner", None)

            r_204 = await client.delete("/api/tasks/task_runner", headers=CSRF_HEADERS)
            assert r_204.status_code == 204

        # Unsafe task_id ("../victim") must NOT delete outside directory even if seeded in DB
        outside_dir = config.data_dir / "victim"
        outside_dir.mkdir(parents=True, exist_ok=True)
        (outside_dir / "keep.txt").write_text("do not delete", encoding="utf-8")
        now = utc_now()
        with db.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO tasks (
                    task_id, name, status, run_epoch, snapshot_json, endpoint_ids_json,
                    allow_mixed_endpoints, estimated_requests, created_at, updated_at
                )
                VALUES ('../victim', 'Evil', 'PAUSED', 1, '{}', '[]', 0, 0, ?, ?)
                """,
                (now, now),
            )
        with pytest.raises(TaskNotFoundError):
            engine.state_machine.delete_task("../victim")
        assert (outside_dir / "keep.txt").is_file()

        # Symlinked frames/<task_id> must NEVER rmtree the symlink target
        sym_target = tmp_path / "sym_target_dir"
        sym_target.mkdir()
        (sym_target / "precious.jpg").write_bytes(b"keep")
        with db.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO tasks (
                    task_id, name, status, run_epoch, snapshot_json, endpoint_ids_json,
                    allow_mixed_endpoints, estimated_requests, created_at, updated_at
                )
                VALUES ('task_sym', 'Sym', 'PAUSED', 1, '{}', '[]', 0, 0, ?, ?)
                """,
                (now, now),
            )
        (config.frames_dir / "task_sym").symlink_to(sym_target, target_is_directory=True)
        engine.state_machine.delete_task("task_sym")
        assert (sym_target / "precious.jpg").is_file()


# ---------------------------------------------------------------------------
# Item 5: TaskEngine _lifecycle_lock & set_main_task_active ownership guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_item05_lifecycle_lock_and_limiter_owner_guard(tmp_path: Path) -> None:
    config, db = _prepare_db(tmp_path)
    try:
        snapshot, _, _ = _seed_running_task_with_frame(
            config, db, task_id="task_own", status="QUEUED", run_epoch=0
        )

        # Part A: Real EndpointLimiterPool (owner-aware after merge) must NOT be clobbered when a
        # stale runner exits after a newer runner registered its own owner token.
        limiter = EndpointLimiterPool()
        entered_call = asyncio.Event()
        release_call = asyncio.Event()

        async def _slow_handler(_req: httpx.Request) -> httpx.Response:
            entered_call.set()
            await release_call.wait()
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "stop", "message": {"content": "[]"}}]},
            )

        engine = TaskEngine(
            config,
            db,
            openai_client=OpenAIVisionClient(transport=httpx.MockTransport(_slow_handler)),
            limiter_pool=limiter,
            api_key_provider=lambda _ep: None,
        )
        try:
            await engine.start_task("task_own")
            await asyncio.wait_for(entered_call.wait(), timeout=5.0)
            assert limiter.is_main_task_active("ep_1") is True

            # Simulate a newer runner registering its own owner before runner 1 reaches finally
            limiter.set_main_task_active(True, endpoint_id="ep_1", owner="task_other:99")
            with engine._runner_state_lock:
                engine._active_task_id = "task_other"
                engine._active_run_epoch = 99
            release_call.set()
            await engine.wait_until_idle(timeout=5.0)
            # Runner 1 cleared only its own owner token -> newer runner keeps ep_1 active!
            assert limiter.is_main_task_active("ep_1") is True
            # Once the newer runner releases its owner, ep_1 becomes inactive.
            limiter.set_main_task_active(False, endpoint_id="ep_1", owner="task_other:99")
            assert limiter.is_main_task_active("ep_1") is False
        finally:
            with engine._runner_state_lock:
                engine._active_task_id = None
                engine._active_run_epoch = None
            await engine.shutdown()
    finally:
        db.close()

    # Part B: Limiter supporting owner parameter receives owner=f"{task_id}:{run_epoch}"
    config2, db2 = _prepare_db(tmp_path / "sub2")
    try:
        _seed_running_task_with_frame(
            config2, db2, task_id="task_owner_kw", status="QUEUED", run_epoch=0
        )
        owner_calls2: list[tuple[bool, str | None, str | None]] = []

        class _OwnerAwareLimiter2(EndpointLimiterPool):
            def set_main_task_active(
                self,
                active: bool,
                endpoint_id: str | None = None,
                *,
                owner: str | None = None,
            ) -> None:
                owner_calls2.append((active, endpoint_id, owner))
                super().set_main_task_active(active, endpoint_id=endpoint_id, owner=owner)

        async def _fast_ok(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "stop", "message": {"content": "[]"}}]},
            )

        engine2 = TaskEngine(
            config2,
            db2,
            openai_client=OpenAIVisionClient(transport=httpx.MockTransport(_fast_ok)),
            limiter_pool=_OwnerAwareLimiter2(),
            api_key_provider=lambda _ep: None,
        )
        try:
            # Verify stop_active_runner is awaited before _launch_runner on start_task
            stale_done = False

            async def _lingering() -> None:
                nonlocal stale_done
                try:
                    await asyncio.sleep(10.0)
                except asyncio.CancelledError:
                    stale_done = True
                    raise

            engine2._runner_task = asyncio.create_task(_lingering())
            await asyncio.sleep(0)
            await engine2.start_task("task_owner_kw")
            assert stale_done is True
            await engine2.wait_until_idle(timeout=5.0)
        finally:
            await engine2.shutdown()

        assert (True, "ep_1", "task_owner_kw:1") in owner_calls2
        assert (False, "ep_1", "task_owner_kw:1") in owner_calls2
    finally:
        db2.close()


# ---------------------------------------------------------------------------
# Item 6: Non-5XX endpoint errors trigger endpoint failure & cooldown
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error_code", "expect_endpoint_failure"),
    [
        ("HTTP_401", True),
        ("HTTP_403", True),
        ("HTTP_404", True),
        ("HTTP_400", True),
        ("INVALID_RESPONSE", True),
        ("REQUEST_ERROR", True),
        ("TRUNCATED", False),
        ("CONTENT_FILTER", False),
        ("INVALID_FINISH_REASON", False),
        ("PARSE_ERROR", False),
    ],
)
async def test_item06_error_code_endpoint_failure_and_cooldown_policy(
    tmp_path: Path,
    error_code: str,
    expect_endpoint_failure: bool,
) -> None:
    config, db = _prepare_db(tmp_path)
    try:
        snapshot, _, _ = _seed_running_task_with_frame(
            config, db, task_id="task_err", status="RUNNING", run_epoch=1, max_retries=0
        )
        dispatcher = BatchDispatcher(db, consecutive_failure_threshold=1, default_cooldown_sec=30.0)

        class _FakeClient:
            async def call_vision(self, **kwargs: Any) -> VisionCallResult:
                if error_code == "PARSE_ERROR":
                    return VisionCallResult(
                        ok=True,
                        content="not-json",
                        finish_reason="stop",
                        http_status=200,
                        error_code=None,
                        error_message=None,
                        latency_ms=5,
                        raw_response_excerpt="not-json",
                    )
                return VisionCallResult(
                    ok=False,
                    content=None,
                    finish_reason=None,
                    http_status=401 if error_code == "HTTP_401" else 200,
                    error_code=error_code,
                    error_message=f"simulated {error_code}",
                    latency_ms=5,
                    raw_response_excerpt="raw",
                )

            async def aclose(self) -> None:
                return None

        engine = TaskEngine(
            config,
            db,
            openai_client=_FakeClient(),  # type: ignore[arg-type]
            dispatcher=dispatcher,
            api_key_provider=lambda _ep: None,
        )
        try:
            ep_snap = snapshot["endpoints"][0]
            lease = dispatcher.acquire_lease(
                task_id="task_err", expected_run_epoch=1, endpoint_snapshot=ep_snap
            )
            assert lease is not None
            await engine._execute_single_lease(
                lease=lease,
                endpoint=ep_snap,
                targets_by_id={str(t["target_id"]): t for t in snapshot["targets"]},
                tile_mode="FULL",
                tile_overlap=0.15,
                guardrail_config=engine_module.GuardrailConfig(),
                max_retries=0,
                cooldown_sec=30.0,
            )
            state = dispatcher.get_health_state("ep_1")
            if expect_endpoint_failure:
                assert state.consecutive_failures == 1
                assert dispatcher.is_endpoint_in_cooldown("ep_1") is True
            else:
                assert state.consecutive_failures == 0
                assert dispatcher.is_endpoint_in_cooldown("ep_1") is False
        finally:
            await engine.shutdown()
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Item 7: Non-blocking SSE /events, instant shutdown exit, ENOSPC/error stream
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_item07_sse_events_non_blocking_shutdown_and_error_enospc(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from frame_labeler.api.routes import tasks as tasks_route

    config = Config(data_dir=tmp_path / "data")
    app = create_app(config)
    async with app.router.lifespan_context(app):
        _seed_running_task_with_frame(
            config, app.state.database, task_id="task_sse", status="PAUSED", run_epoch=1
        )
        main_thread_id = threading.get_ident()
        observed_threads: list[int] = []
        real_build = tasks_route._build_monitor_payload

        def _tracking_build(a: Any, tid: str) -> dict[str, Any] | None:
            observed_threads.append(threading.get_ident())
            return real_build(a, tid)

        monkeypatch.setattr(tasks_route, "_build_monitor_payload", _tracking_build)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. Shutdown exits immediately even with interval_ms=10000 and max_events=None
            async def _trigger_shutdown() -> None:
                await asyncio.sleep(0.08)
                app.state.shutdown_requested = True

            t0 = time.monotonic()
            shutter = asyncio.create_task(_trigger_shutdown())
            resp = await client.get("/api/tasks/task_sse/events?interval_ms=10000")
            await shutter
            elapsed = time.monotonic() - t0
            assert resp.status_code == 200
            assert "event: monitor" in resp.text
            assert elapsed < 2.0
            assert observed_threads and all(tid != main_thread_id for tid in observed_threads)

            # 2. Mid-stream ENOSPC sets app.state.enospc=True and yields event: error
            app.state.shutdown_requested = False
            app.state.enospc = False
            calls = [0]

            def _enospc_on_second(a: Any, tid: str) -> dict[str, Any] | None:
                calls[0] += 1
                if calls[0] == 1:
                    return real_build(a, tid)
                raise OSError(errno.ENOSPC, "No space left on device")

            monkeypatch.setattr(tasks_route, "_build_monitor_payload", _enospc_on_second)
            resp_err = await client.get(
                "/api/tasks/task_sse/events?interval_ms=100&max_events=5"
            )
            assert resp_err.status_code == 200
            assert "event: error" in resp_err.text
            assert '"error_code": "ENOSPC"' in resp_err.text
            assert app.state.enospc is True

            # 3. Mid-stream non-ENOSPC sqlite3.Error yields event: error without setting enospc
            app.state.enospc = False
            calls_sql = [0]

            def _sqlite_err_on_second(a: Any, tid: str) -> dict[str, Any] | None:
                calls_sql[0] += 1
                if calls_sql[0] == 1:
                    return real_build(a, tid)
                raise sqlite3.OperationalError("database is locked")

            monkeypatch.setattr(tasks_route, "_build_monitor_payload", _sqlite_err_on_second)
            resp_sql = await client.get(
                "/api/tasks/task_sse/events?interval_ms=100&max_events=5"
            )
            assert resp_sql.status_code == 200
            assert "event: error" in resp_sql.text
            assert '"error_code": "STREAM_ERROR"' in resp_sql.text
            assert app.state.enospc is False


# ---------------------------------------------------------------------------
# Item 8: Reject duplicate frozen target name in append_targets
# ---------------------------------------------------------------------------


def test_item08_append_targets_rejects_duplicate_frozen_target_name(tmp_path: Path) -> None:
    config, db = _prepare_db(tmp_path)
    try:
        _seed_running_task_with_frame(
            config, db, task_id="task_dup", status="PAUSED", run_epoch=1, batch_count=1
        )
        # Task froze t_1 with name "目标_1". Rename t_1 in targets table and add t_2 named "目标_1".
        with db.write_tx() as conn:
            conn.execute("UPDATE targets SET name = '旧目标_1' WHERE target_id = 't_1'")
            _seed_target(conn, "t_2", "目标_1")
            _seed_target(conn, "t_3", "全新目标")

        sm = TaskStateMachine(config, db)
        with pytest.raises(InvalidTaskConfigError, match="重名"):
            sm.append_targets("task_dup", ["t_2"])

        # Re-appending already-frozen target_id remains idempotent (0 added)
        _, added_cnt, _ = sm.append_targets("task_dup", ["t_1"])
        assert added_cnt == 0

        # Appending genuinely distinct target succeeds
        _, added_ok, _ = sm.append_targets("task_dup", ["t_3"])
        assert added_ok == 1
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Item 9: Clean orphan regular files directly under frames/ in recovery.py
# ---------------------------------------------------------------------------


def test_item09_recover_startup_cleans_top_level_orphan_files_under_frames(
    tmp_path: Path,
) -> None:
    config, db = _prepare_db(tmp_path)
    try:
        _, _, valid_name = _seed_running_task_with_frame(
            config, db, task_id="task_rec", status="RUNNING", run_epoch=1
        )
        valid_frame = config.frames_dir / "task_rec" / valid_name
        stray_file = config.frames_dir / "stray_top_level.jpg"
        stray_file.write_bytes(b"orphan")
        stray_link = config.frames_dir / "stray_link"
        stray_link.symlink_to(tmp_path)

        report = recover_startup(config, db)
        assert report.paused_tasks == 1
        assert not stray_file.exists()
        assert not stray_link.is_symlink()
        assert valid_frame.is_file()
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Item 10: Clean extracted.tmp_path in finally + verify_source_and_snapshot
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_item10_preprocessing_cleans_tmp_and_uses_verify_source_and_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, db = _prepare_db(tmp_path)
    try:
        video_root = tmp_path / "videos"
        video_root.mkdir()
        video_file = video_root / "clip.mp4"
        video_file.write_bytes(b"fake video bytes" * 64)
        fp = video_probe.compute_file_fingerprint(video_file)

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
                VALUES ('task_p10', 'Prep Cleanup', 'PREPROCESSING', 1, ?, '["ep_1"]', 0, 1, ?, ?)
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
                VALUES ('v1', 'task_p10', 0, ?, ?, ?, ?, ?, ?, ?, 0, 0, 1000, 'EXTRACTING', ?, ?)
                """,
                (
                    str(video_file),
                    fp.file_dev,
                    fp.file_ino,
                    fp.file_size_bytes,
                    fp.mtime_ns,
                    fp.sha256,
                    fp.sample_sha256,
                    now,
                    now,
                ),
            )

        snap_used_marker = FileStatSnapshot(
            file_dev=fp.file_dev,
            file_ino=fp.file_ino,
            file_size_bytes=fp.file_size_bytes,
            mtime_ns=fp.mtime_ns,
        )
        verify_and_snap_called = [0]
        seen_post_pre_stat: list[FileStatSnapshot] = []

        def _fake_verify_and_snap(path: Path, **kwargs: Any) -> FileStatSnapshot:
            verify_and_snap_called[0] += 1
            return snap_used_marker

        def _fake_post_check(path: Path, pre_stat: FileStatSnapshot, **kwargs: Any) -> bool:
            seen_post_pre_stat.append(pre_stat)
            return True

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

        def _cancel_analyze(*args: Any, **kwargs: Any) -> Any:
            raise asyncio.CancelledError()

        monkeypatch.setattr(
            video_probe, "verify_source_and_snapshot", _fake_verify_and_snap, raising=False
        )
        monkeypatch.setattr(engine_module, "verify_post_extract_stat", _fake_post_check)
        monkeypatch.setattr(engine_module, "extract_frame_to_tmp", _fake_extract)
        monkeypatch.setattr(engine_module, "_analyze_extracted_frame", _cancel_analyze)

        engine = TaskEngine(config, db)
        try:
            with pytest.raises(asyncio.CancelledError):
                await engine._run_preprocessing("task_p10", 1, snapshot)
        finally:
            await engine.shutdown()

        # Both video-level verify_source_unchanged (which delegates to verify_source_and_snapshot)
        # and frame-level pre-extract verify_source_and_snapshot invoke _fake_verify_and_snap.
        assert verify_and_snap_called[0] == 2
        assert seen_post_pre_stat == [snap_used_marker]
        # Extracted tmp file MUST be cleaned up on cancellation!
        assert list(config.tmp_dir.iterdir()) == []
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Item 11: Prune completed views from owned_views & clear affinity on resume_task
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_item11_owned_views_pruned_on_completion_and_cleared_on_resume(
    tmp_path: Path,
) -> None:
    config, db = _prepare_db(tmp_path)
    try:
        snapshot, frame_id, _ = _seed_running_task_with_frame(
            config, db, task_id="task_aff", status="RUNNING", run_epoch=1, batch_count=2
        )
        ep_snap = snapshot["endpoints"][0]
        dispatcher = BatchDispatcher(db)

        lease0 = dispatcher.acquire_lease(
            task_id="task_aff", expected_run_epoch=1, endpoint_snapshot=ep_snap
        )
        assert lease0 is not None
        assert (frame_id, 0) in dispatcher.get_health_state("ep_1").owned_views

        # Completing batch 0 leaves batch 1 PENDING -> view still owned for affinity
        dispatcher.commit_success(
            lease0,
            actual_model="demo-vl",
            actual_parser_profile="json_bbox",
            latency_ms=10,
            prompt_tokens=1,
            completion_tokens=1,
            raw_response_excerpt="[]",
            detections=[],
            judgments=[],
        )
        assert (frame_id, 0) in dispatcher.get_health_state("ep_1").owned_views

        # Completing batch 1 finishes all batches for (frame_id, 0) -> view pruned!
        lease1 = dispatcher.acquire_lease(
            task_id="task_aff", expected_run_epoch=1, endpoint_snapshot=ep_snap
        )
        assert lease1 is not None
        dispatcher.commit_success(
            lease1,
            actual_model="demo-vl",
            actual_parser_profile="json_bbox",
            latency_ms=10,
            prompt_tokens=1,
            completion_tokens=1,
            raw_response_excerpt="[]",
            detections=[],
            judgments=[],
        )
        assert (frame_id, 0) not in dispatcher.get_health_state("ep_1").owned_views

        # Now test resume_task clears stale affinity
        with db.write_tx() as conn:
            conn.execute("UPDATE tasks SET status = 'PAUSED' WHERE task_id = 'task_aff'")
        dispatcher.get_health_state("ep_1").owned_views.add((999, 0))

        async def _ok_handler(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "stop", "message": {"content": "[]"}}]},
            )

        engine = TaskEngine(
            config,
            db,
            dispatcher=dispatcher,
            openai_client=OpenAIVisionClient(transport=httpx.MockTransport(_ok_handler)),
            api_key_provider=lambda _ep: None,
        )
        try:
            await engine.resume_task("task_aff")
            assert (999, 0) not in dispatcher.get_health_state("ep_1").owned_views
            await engine.wait_until_idle(timeout=5.0)
        finally:
            await engine.shutdown()
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Item 12: Scrub api_key + Bearer tokens before writing SQLite frame_batches
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_item12_execute_single_lease_scrubs_secrets_before_db_write(
    tmp_path: Path,
) -> None:
    config, db = _prepare_db(tmp_path)
    try:
        snapshot, _, _ = _seed_running_task_with_frame(
            config, db, task_id="task_scrub", status="RUNNING", run_epoch=1, batch_count=3
        )
        ep_snap = snapshot["endpoints"][0]
        api_key = "sk-my/secret+key=42"
        encoded_key = quote(api_key, safe="")
        extra_bearer = "tok-ephemeral-888"

        responses = iter(
            [
                # Batch 0: HTTP 500 echoing raw key, url-encoded key, and Bearer token
                VisionCallResult(
                    ok=False,
                    content=None,
                    finish_reason=None,
                    http_status=500,
                    error_code="HTTP_5XX",
                    error_message=f"bad auth {api_key} Bearer {extra_bearer}",
                    latency_ms=5,
                    raw_response_excerpt=(
                        f"echo={api_key} enc={encoded_key} Authorization: Bearer {extra_bearer}"
                    ),
                ),
                # Batch 1: PARSE_ERROR echoing key in content/excerpt
                VisionCallResult(
                    ok=True,
                    content=f"not json {api_key} Bearer {extra_bearer}",
                    finish_reason="stop",
                    http_status=200,
                    error_code=None,
                    error_message=None,
                    latency_ms=5,
                    raw_response_excerpt=f"not json {api_key} Bearer {extra_bearer}",
                ),
                # Batch 2: SUCCEEDED echoing key in raw_response_excerpt
                VisionCallResult(
                    ok=True,
                    content="[]",
                    finish_reason="stop",
                    http_status=200,
                    error_code=None,
                    error_message=None,
                    latency_ms=5,
                    raw_response_excerpt=f"[] debug={api_key} Bearer {extra_bearer}",
                ),
            ]
        )

        class _EchoClient:
            async def call_vision(self, **kwargs: Any) -> VisionCallResult:
                return next(responses)

            async def aclose(self) -> None:
                return None

        dispatcher = BatchDispatcher(db, consecutive_failure_threshold=10)
        engine = TaskEngine(
            config,
            db,
            openai_client=_EchoClient(),  # type: ignore[arg-type]
            dispatcher=dispatcher,
            api_key_provider=lambda _ep: api_key,
        )
        try:
            for _ in range(3):
                lease = dispatcher.acquire_lease(
                    task_id="task_scrub", expected_run_epoch=1, endpoint_snapshot=ep_snap
                )
                assert lease is not None
                await engine._execute_single_lease(
                    lease=lease,
                    endpoint=ep_snap,
                    targets_by_id={str(t["target_id"]): t for t in snapshot["targets"]},
                    tile_mode="FULL",
                    tile_overlap=0.15,
                    guardrail_config=engine_module.GuardrailConfig(),
                    max_retries=0,
                    cooldown_sec=60.0,
                )
        finally:
            await engine.shutdown()

        with db.read_snapshot() as conn:
            rows = conn.execute(
                """
                SELECT status, error_message, raw_response_excerpt
                FROM frame_batches
                WHERE task_id = 'task_scrub'
                """
            ).fetchall()
        assert len(rows) == 3
        for row in rows:
            for col in (row["error_message"] or "", row["raw_response_excerpt"] or ""):
                assert api_key not in col
                assert encoded_key not in col
                assert extra_bearer not in col
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Item 13: Unify default group name "默认分组" across batching.py
# ---------------------------------------------------------------------------


def test_item13_batching_unifies_default_group_name() -> None:
    targets = [
        {"target_id": "t1", "name": "A", "group_name": None},
        {"target_id": "t2", "name": "B", "group_name": ""},
        {"target_id": "t3", "name": "C", "group_name": "   "},
        {"target_id": "t4", "name": "D", "group_name": DEFAULT_GROUP_NAME},
    ]
    plan = build_batch_plan(targets, batch_size=8)
    assert len(plan) == 1
    assert plan[0]["group_name"] == DEFAULT_GROUP_NAME
    assert plan[0]["target_ids"] == ["t1", "t2", "t3", "t4"]

    est = estimate_task_requests(
        video_durations_ms=[2000],
        frame_interval_sec=2.0,
        tile_mode="FULL",
        targets=targets,
        batch_size=8,
    )
    assert est["group_count"] == 1
    assert est["batches_per_view"] == 1

    ep = {
        "endpoint_id": "ep_1",
        "name": "n1",
        "base_url": "http://x/v1",
        "model": "m1",
        "mode": "DETECTION",
        "parser_profile": "json_bbox",
    }
    snap = build_task_snapshot(
        mode="DETECTION",
        frame_interval_sec=2.0,
        tile_mode="FULL",
        tile_overlap=0.15,
        batch_size=8,
        endpoints=[ep],
        targets=targets,
        blank_filter={},
        dedup={},
        guardrails={},
        max_retries=1,
        endpoint_cooldown_sec=30,
    )
    assert all(t["group_name"] == DEFAULT_GROUP_NAME for t in snap["targets"])
    assert len(snap["batch_plan"]) == 1

    updated, added, added_batches = plan_appended_targets(
        snap, [{"target_id": "t5", "name": "E", "group_name": "   "}]
    )
    assert added[0]["group_name"] == DEFAULT_GROUP_NAME
    assert added_batches[0]["group_name"] == DEFAULT_GROUP_NAME
    assert all(t["group_name"] == DEFAULT_GROUP_NAME for t in updated["targets"])


# ---------------------------------------------------------------------------
# Item 14: Playground eviction awaits deleting idle sessions & reserves quota synchronously
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_item14_playground_eviction_awaits_deleting_idle_and_reserves_quota_sync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, db = _prepare_db(tmp_path)
    img_bytes = _make_jpeg_bytes(96, 96)
    try:
        # Part A: In-flight deleting idle session is awaited (no spurious 429 / 507)
        service = PlaygroundService(
            config, db, max_sessions=1, max_storage_bytes=len(img_bytes) * 3
        )
        try:
            s1 = await service.upload_media(_MemUpload("a.jpg", img_bytes))

            rmtree_entered = threading.Event()
            release_rmtree = threading.Event()
            real_rmtree = shutil.rmtree

            def _slow_rmtree(path: Any, *args: Any, **kwargs: Any) -> None:
                rmtree_entered.set()
                release_rmtree.wait(timeout=5.0)
                real_rmtree(path, *args, **kwargs)

            monkeypatch.setattr(playground_service_module.shutil, "rmtree", _slow_rmtree)

            del_task = asyncio.create_task(service.delete_session(s1["session_id"]))
            await asyncio.to_thread(rmtree_entered.wait, 5.0)
            assert service._sessions[s1["session_id"]].deleting is True

            # Start upload while s1 is deleting -> should await s1's deletion, not fail 429!
            upload_task = asyncio.create_task(
                service.upload_media(_MemUpload("b.jpg", img_bytes))
            )
            await asyncio.sleep(0.05)
            assert not upload_task.done()
            release_rmtree.set()
            await del_task
            s2 = await upload_task
            assert s2["session_id"] != s1["session_id"]
        finally:
            await service.aclose()

        # Part B: Synchronous quota reservation before to_thread handle.write prevents overshoot
        monkeypatch.setattr(playground_service_module.shutil, "rmtree", shutil.rmtree)
        quota_service = PlaygroundService(
            config,
            db,
            max_sessions=4,
            max_storage_bytes=int(len(img_bytes) * 1.5),
        )
        try:
            real_to_thread = playground_service_module.asyncio.to_thread
            write_started = asyncio.Event()
            release_write = asyncio.Event()
            write_count = [0]

            async def _slow_write_to_thread(fn: Any, *args: Any, **kwargs: Any) -> Any:
                if getattr(fn, "__name__", "") == "write":
                    write_count[0] += 1
                    if write_count[0] == 1:
                        write_started.set()
                        await release_write.wait()
                return await real_to_thread(fn, *args, **kwargs)

            monkeypatch.setattr(
                playground_service_module.asyncio, "to_thread", _slow_write_to_thread
            )

            u1 = asyncio.create_task(quota_service.upload_media(_MemUpload("u1.jpg", img_bytes)))
            await asyncio.wait_for(write_started.wait(), timeout=5.0)
            # Upload 1 already reserved len(img_bytes) BEFORE handle.write finished!
            assert quota_service._current_used_bytes() >= len(img_bytes)

            # Concurrent Upload 2 cannot overshoot max_storage_bytes (1.5x) -> fails 507!
            with pytest.raises(PlaygroundStorageQuotaError):
                await quota_service.upload_media(_MemUpload("u2.jpg", img_bytes))

            release_write.set()
            res1 = await u1
            assert res1["frame_count"] == 1
        finally:
            await quota_service.aclose()
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Item 15: PlaygroundService delegates default API key lookup to SecretStore
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_item15_playground_default_secret_store_parity(tmp_path: Path) -> None:
    config, db = _prepare_db(tmp_path)
    try:
        with db.write_tx() as conn:
            _seed_endpoint(
                conn,
                "ep_port",
                name="PortNorm",
                base_url="http://ok.local/v1",
                config_version=1,
            )

        seen_headers: list[str | None] = []

        async def _ok_handler(request: httpx.Request) -> httpx.Response:
            seen_headers.append(request.headers.get("authorization"))
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "stop", "message": {"content": "ok"}}]},
            )

        service = PlaygroundService(
            config, db, openai_client=OpenAIVisionClient(transport=httpx.MockTransport(_ok_handler))
        )
        try:
            sess = await service.upload_media(_MemUpload("img.jpg", _make_jpeg_bytes()))
            secrets_path = config.data_dir / "secrets.json"

            # 1. Default port normalization (:80 matches no-port) -> succeeds via SecretStore
            secrets_path.write_text(
                json.dumps(
                    {
                        "endpoints": {
                            "ep_port": {
                                "api_key": "sk-port-80-key",
                                "bound_base_url": "http://OK.LOCAL:80/v1/",
                                "config_version": 1,
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            secrets_path.chmod(0o600)
            r_ok = await service.run_inference(
                session_id=sess["session_id"],
                endpoint_ids=["ep_port"],
                mode="FREE_PROMPT",
                prompt="hi",
            )
            assert r_ok["results"][0]["ok"] is True
            assert seen_headers == ["Bearer sk-port-80-key"]

            # 2. Empty api_key -> fail-closed CREDENTIAL_MISMATCH (matches SecretStore)
            secrets_path.write_text(
                json.dumps(
                    {
                        "endpoints": {
                            "ep_port": {
                                "api_key": "",
                                "bound_base_url": "http://ok.local/v1",
                                "config_version": 1,
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            r_empty = await service.run_inference(
                session_id=sess["session_id"],
                endpoint_ids=["ep_port"],
                mode="FREE_PROMPT",
                prompt="hi",
            )
            assert r_empty["results"][0]["ok"] is False
            assert r_empty["results"][0]["error_code"] == "CREDENTIAL_MISMATCH"

            # 3. Corrupt JSON -> fail-closed CREDENTIAL_MISMATCH
            secrets_path.write_text("{corrupt json", encoding="utf-8")
            r_corrupt = await service.run_inference(
                session_id=sess["session_id"],
                endpoint_ids=["ep_port"],
                mode="FREE_PROMPT",
                prompt="hi",
            )
            assert r_corrupt["results"][0]["ok"] is False
            assert r_corrupt["results"][0]["error_code"] == "CREDENTIAL_MISMATCH"

            # 4. Symlinked secrets.json -> fail-closed CREDENTIAL_MISMATCH
            real_target = tmp_path / "external_secrets.json"
            real_target.write_text(
                json.dumps(
                    {
                        "endpoints": {
                            "ep_port": {
                                "api_key": "sk-stolen",
                                "bound_base_url": "http://ok.local/v1",
                                "config_version": 1,
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            secrets_path.unlink()
            secrets_path.symlink_to(real_target)
            r_sym = await service.run_inference(
                session_id=sess["session_id"],
                endpoint_ids=["ep_port"],
                mode="FREE_PROMPT",
                prompt="hi",
            )
            assert r_sym["results"][0]["ok"] is False
            assert r_sym["results"][0]["error_code"] == "CREDENTIAL_MISMATCH"
        finally:
            await service.aclose()
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Item 16: ENOSPC in Playground upload sets app.state.enospc = True & returns 507 ENOSPC
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_item16_playground_upload_enospc_sets_app_flag_and_returns_507_enospc(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = Config(data_dir=tmp_path / "data")
    app = create_app(config)

    def _enospc_bake(*args: Any, **kwargs: Any) -> tuple[int, int, int]:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(playground_service_module, "_bake_uploaded_image", _enospc_bake)

    async with app.router.lifespan_context(app):
        assert app.state.enospc is False
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.post(
                "/api/playground/upload",
                headers=CSRF_HEADERS,
                files={"file": ("diskfull.jpg", _make_jpeg_bytes(), "image/jpeg")},
            )
            assert resp.status_code == 507
            body = resp.json()
            assert body["error_code"] == "ENOSPC"
            assert app.state.enospc is True
            # No leaked session dir in playground_tmp/
            assert list(config.playground_tmp_dir.iterdir()) == []


# ---------------------------------------------------------------------------
# Item 17: Corrupt README.txt, symlinked dirs before .resolve(), widened review thumb catch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_item17_corrupt_readme_symlink_dirs_and_review_thumb_decode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = Config(data_dir=tmp_path / "data")
    app = create_app(config)
    async with app.router.lifespan_context(app):
        db = app.state.database
        # Case A: list_task_exports survives corrupt UTF-8 README.txt
        export_dir = config.exports_dir / "export-20261211-000001-abcd1234"
        export_dir.mkdir(parents=True, exist_ok=True)
        (export_dir / "export_manifest.json").write_text(
            json.dumps(
                {
                    "export_id": "export-20261211-000001-abcd1234",
                    "task_id": "task_r17",
                    "created_at": utc_now(),
                }
            ),
            encoding="utf-8",
        )
        (export_dir / "README.txt").write_bytes(b"\xff\xfe\xfd\x80invalid-utf8")
        listed = list_task_exports(config.exports_dir, "task_r17")
        assert len(listed) == 1
        assert listed[0]["readme_text"] == ""

        # Case B: Symlinked frames/<task_id> (even pointing inside frames/) rejected in BOTH
        # export/planner.py AND review.py before .resolve()
        _, frame_id, file_name = _seed_running_task_with_frame(
            config,
            db,
            task_id="task_sym_r",
            status="COMPLETED",
            run_epoch=1,
            create_frame_file=False,
        )
        other_task_dir = config.frames_dir / "other_real_task"
        _write_jpeg(other_task_dir / file_name, 128, 96)
        (config.frames_dir / "task_sym_r").symlink_to(other_task_dir, target_is_directory=True)

        with db.read_snapshot() as conn:
            with pytest.raises(ExportIntegrityError, match="符号链接"):
                build_export_plan_from_snapshot(conn, config, "task_sym_r")

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r_sym_img = await client.get(f"/api/tasks/task_sym_r/frames/{frame_id}/image")
            assert r_sym_img.status_code == 403

            # Case C: Symlinked playground session_dir rejected before .resolve()
            pg = app.state.playground_service
            sess = await pg.upload_media(_MemUpload("ok.jpg", _make_jpeg_bytes()))
            sess_obj = pg._sessions[sess["session_id"]]
            alt_dir = config.playground_tmp_dir / "alt_session_dir"
            shutil.move(str(sess_obj.session_dir), str(alt_dir))
            sess_obj.session_dir.symlink_to(alt_dir, target_is_directory=True)
            with pytest.raises(PlaygroundForbiddenError):
                pg.get_frame_path(sess["session_id"], "frame_000.jpg")
            r_pg_sym = await client.get(
                f"/api/playground/sessions/{sess['session_id']}/frames/frame_000.jpg"
            )
            assert r_pg_sym.status_code == 403

            # Case D: review.py thumbnail decode catches DecompressionBombError and SyntaxError
            (config.frames_dir / "task_sym_r").unlink()
            _write_jpeg(config.frames_dir / "task_sym_r" / file_name, 128, 96)

            for err in (
                Image.DecompressionBombError("bomb"),
                SyntaxError("bad header"),
            ):
                def _bad_open(*args: Any, _err: BaseException = err, **kwargs: Any) -> Any:
                    raise _err

                monkeypatch.setattr(Image, "open", _bad_open)
                r_thumb = await client.get(
                    f"/api/tasks/task_sym_r/frames/{frame_id}/image?thumb=128"
                )
                assert r_thumb.status_code == 404
