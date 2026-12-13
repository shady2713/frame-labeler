import asyncio
import errno
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import threading
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from fastapi.responses import JSONResponse

from frame_labeler import SERVICE_NAME, __version__
from frame_labeler.config import BYTES_PER_GB, DEFAULT_MIN_FREE_DISK_GB, utc_now
from frame_labeler.db.connection import Database
from frame_labeler.scheduler.recovery import (
    load_pending_frame_cleanups_from_db,
    pause_and_reclaim,
    save_pending_frame_cleanups_to_db,
)

router = APIRouter(prefix="/api")
logger = logging.getLogger(__name__)
_STATE_INIT_LOCK = threading.Lock()


def compute_data_dir_id(data_dir: Path) -> str:
    return hashlib.sha256(str(data_dir.resolve()).encode("utf-8")).hexdigest()[:16]


def _persist_pending_frame_cleanups_locked(
    state: Any, pending: dict[str, dict[str, Any]]
) -> None:
    database = getattr(state, "database", None)
    if database is None:
        return
    snapshot = {tid: dict(entry) for tid, entry in pending.items()}
    try:
        with database.write_tx() as conn:
            save_pending_frame_cleanups_to_db(conn, snapshot)
    except (sqlite3.Error, OSError) as exc:
        logger.warning("Failed to persist pending frame cleanups to SQLite: %s", exc)


def hydrate_pending_frame_cleanups(
    state: Any, database: Database | None = None
) -> dict[str, dict[str, Any]]:
    db = database if database is not None else getattr(state, "database", None)
    loaded: dict[str, dict[str, Any]] = {}
    if db is not None:
        try:
            with db.read_snapshot() as conn:
                loaded = load_pending_frame_cleanups_from_db(conn)
        except (sqlite3.Error, OSError) as exc:
            logger.warning("Failed to hydrate pending frame cleanups from SQLite: %s", exc)
    pending, lock = get_pending_frame_cleanups(state)
    with lock:
        pending.clear()
        pending.update(loaded)
        return {tid: dict(entry) for tid, entry in pending.items()}


def get_pending_frame_cleanups(state: Any) -> tuple[dict[str, dict[str, Any]], threading.Lock]:
    with _STATE_INIT_LOCK:
        pending = getattr(state, "pending_frame_cleanups", None)
        if pending is None:
            pending = {}
            state.pending_frame_cleanups = pending
        lock = getattr(state, "pending_frame_cleanups_lock", None)
        if lock is None:
            lock = threading.Lock()
            state.pending_frame_cleanups_lock = lock
    return pending, lock


def record_pending_frame_cleanup(
    state: Any,
    *,
    task_id: str,
    remaining_path: str | None,
    error: str | None,
) -> dict[str, Any]:
    pending, lock = get_pending_frame_cleanups(state)
    entry = {
        "task_id": task_id,
        "cleanup_status": "FAILED",
        "remaining_path": remaining_path,
        "error": error,
        "failed_at": utc_now(),
    }
    with lock:
        pending[task_id] = entry
        _persist_pending_frame_cleanups_locked(state, pending)
    return dict(entry)


def clear_pending_frame_cleanup(state: Any, task_id: str) -> None:
    pending, lock = get_pending_frame_cleanups(state)
    with lock:
        removed = pending.pop(task_id, None)
        if removed is not None:
            _persist_pending_frame_cleanups_locked(state, pending)


def list_pending_frame_cleanups(state: Any) -> list[dict[str, Any]]:
    pending, lock = get_pending_frame_cleanups(state)
    with lock:
        return [dict(pending[tid]) for tid in sorted(pending)]


def _get_shutdown_async_lock(state: Any) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    with _STATE_INIT_LOCK:
        lock = getattr(state, "_shutdown_async_lock", None)
        lock_loop = getattr(state, "_shutdown_async_lock_loop", None)
        if lock is None or lock_loop is not loop:
            lock = asyncio.Lock()
            state._shutdown_async_lock = lock
            state._shutdown_async_lock_loop = loop
        return lock


def _health_payload(config: Any | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "service": SERVICE_NAME,
        "version": __version__,
        "pid": os.getpid(),
    }
    data_dir = getattr(config, "data_dir", None)
    if data_dir is not None:
        payload["data_dir_id"] = compute_data_dir_id(Path(data_dir))
    return payload


def _is_shutting_down(state: Any) -> bool:
    return bool(
        getattr(state, "shutdown_requested", False)
        or getattr(state, "shutdown_in_progress", False)
    )


def _is_shutdown_retryable(state: Any) -> bool:
    return bool(
        getattr(state, "shutdown_in_progress", False)
        and not getattr(state, "shutdown_requested", False)
    )


def is_disk_full(error: Exception) -> bool:
    if isinstance(error, OSError):
        return error.errno == errno.ENOSPC
    if isinstance(error, sqlite3.Error):
        return (
            getattr(error, "sqlite_errorname", None) == "SQLITE_FULL"
            or str(error) == "database or disk is full"
        )
    return False


@router.get("/health", response_model=None)
def health(request: Request) -> dict[str, Any] | JSONResponse:
    state = request.app.state
    payload = _health_payload(getattr(state, "config", None))
    if _is_shutting_down(state):
        body: dict[str, Any] = {**payload, "status": "shutting_down"}
        if _is_shutdown_retryable(state):
            body["shutdown_retryable"] = True
        return JSONResponse(body, status_code=503)
    return payload


def _database_status(database: Database) -> dict:
    with database.read_snapshot() as connection:
        threshold = connection.execute(
            "SELECT value_json FROM settings WHERE key = 'min_free_disk_gb'"
        ).fetchone()
        active = connection.execute(
            """
            SELECT task_id, name, status, run_epoch FROM tasks
            WHERE status IN ('PREPROCESSING', 'RUNNING')
            """
        ).fetchone()
        paused = connection.execute(
            """
            SELECT task_id, name, run_epoch FROM tasks
            WHERE status = 'PAUSED' AND pause_reason = 'SERVER_RESTARTED'
            ORDER BY updated_at DESC, task_id
            """
        ).fetchall()
        missing = connection.execute(
            """
            SELECT COUNT(*) FROM frames JOIN tasks USING (task_id)
            WHERE frames.preprocess_status = 'MISSING_FILE' AND tasks.status != 'CANCELLED'
            """
        ).fetchone()[0]

    return {
        "min_free_disk_gb": json.loads(threshold[0]) if threshold else DEFAULT_MIN_FREE_DISK_GB,
        "active_task": dict(active) if active else None,
        "restart_paused_tasks": [dict(task) for task in paused],
        "missing_frames": missing,
    }


def mark_enospc(state: Any, data_dir: Path | None = None) -> None:
    """Latch ENOSPC state and record free bytes at latch time as recovery baseline."""
    state.enospc = True
    target_dir = data_dir
    if target_dir is None:
        config = getattr(state, "config", None)
        target_dir = getattr(config, "data_dir", None)
    baseline: int | None = None
    if target_dir is not None:
        try:
            baseline = shutil.disk_usage(target_dir).free
        except OSError:
            baseline = None
    state.enospc_free_bytes = baseline


def _probe_disk_writable(tmp_dir: Path) -> bool:
    """Verify tmp_dir can create, write, fsync, and remove a tiny probe file."""
    if tmp_dir.is_symlink():
        return False
    probe_path = tmp_dir / f".enospc-probe-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    try:
        tmp_dir.mkdir(parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(probe_path, flags, 0o600)
        try:
            os.write(fd, b"ok")
            os.fsync(fd)
        finally:
            os.close(fd)
        probe_path.unlink()
    except OSError:
        try:
            probe_path.unlink(missing_ok=True)
        except OSError:
            pass
        return False
    return True


@router.get("/system/status")
def system_status(request: Request) -> dict:
    state = request.app.state
    config = state.config
    db_ok = True
    try:
        details = _database_status(state.database)
    except (OSError, sqlite3.Error) as error:
        if not is_disk_full(error):
            raise
        db_ok = False
        mark_enospc(state, config.data_dir)
        details = dict.fromkeys(
            ("active_task", "restart_paused_tasks", "missing_frames", "min_free_disk_gb")
        )

    free_bytes = shutil.disk_usage(config.data_dir).free
    threshold_gb = details["min_free_disk_gb"]
    if not state.enospc:
        state.enospc_free_bytes = None
    else:
        enospc_free_bytes = getattr(state, "enospc_free_bytes", None)
        if (
            db_ok
            and threshold_gb is not None
            and free_bytes > 0
            and free_bytes >= threshold_gb * BYTES_PER_GB
            and (enospc_free_bytes is None or free_bytes > enospc_free_bytes)
            and _probe_disk_writable(config.tmp_dir)
        ):
            state.enospc = False
            state.enospc_free_bytes = None

    full = state.enospc or free_bytes == 0
    low = threshold_gb is not None and free_bytes < threshold_gb * BYTES_PER_GB
    return {
        **_health_payload(config),
        "status": "shutting_down" if _is_shutting_down(state) else "running",
        "shutdown_retryable": _is_shutdown_retryable(state),
        "host": config.host,
        "port": config.port,
        "data_dir": str(config.data_dir),
        "disk_free_bytes": free_bytes,
        "disk_free_gb": free_bytes / BYTES_PER_GB,
        "disk_warning": "ENOSPC" if full else "LOW_DISK_SPACE" if low else None,
        "pending_frame_cleanups": list_pending_frame_cleanups(state),
        **details,
    }


@router.post("/system/cleanup-pending")
def cleanup_pending_frames(request: Request) -> dict[str, Any]:
    state = request.app.state
    engine = getattr(state, "task_engine", None)
    if engine is None:
        raise HTTPException(503, "任务引擎未初始化")

    pending, lock = get_pending_frame_cleanups(state)
    with lock:
        task_ids = sorted(pending)

    active_exports = getattr(state, "active_exports", None)
    if active_exports is None:
        active_exports = {}
    active_exports_lock = getattr(state, "active_exports_lock", None)

    cleaned: list[str] = []
    failed: list[dict[str, Any]] = []
    for task_id in task_ids:
        if active_exports_lock is not None:
            with active_exports_lock:
                export_busy = int(active_exports.get(task_id, 0)) > 0
        else:
            export_busy = int(active_exports.get(task_id, 0)) > 0
        if export_busy:
            failed.append(
                record_pending_frame_cleanup(
                    state,
                    task_id=task_id,
                    remaining_path=str(state.config.frames_dir / task_id),
                    error="该任务正在导出快照中，暂无法清理物理帧目录",
                )
            )
            continue

        with state.database.read_snapshot() as conn:
            still_exists = (
                conn.execute("SELECT 1 FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
                is not None
            )
        if still_exists:
            clear_pending_frame_cleanup(state, task_id)
            continue

        result = engine.state_machine.cleanup_task_frames_dir(task_id)
        if result.cleanup_status == "CLEANED":
            clear_pending_frame_cleanup(state, task_id)
            cleaned.append(task_id)
        else:
            failed.append(
                record_pending_frame_cleanup(
                    state,
                    task_id=task_id,
                    remaining_path=result.remaining_path,
                    error=result.error,
                )
            )

    return {
        "cleaned": cleaned,
        "failed": failed,
        "pending_frame_cleanups": list_pending_frame_cleanups(state),
    }


@router.post("/system/shutdown", response_model=None)
async def shutdown(request: Request, background: BackgroundTasks) -> dict[str, Any] | JSONResponse:
    state = request.app.state
    if state.request_shutdown is None:
        raise HTTPException(503, "服务入口未配置停服回调")

    if state.shutdown_requested:
        return {"status": "shutting_down"}

    async with _get_shutdown_async_lock(state):
        if state.shutdown_requested:
            return {"status": "shutting_down"}

        state.shutdown_in_progress = True

        def _pause_under_lock():
            with state.shutdown_lock:
                return pause_and_reclaim(state.database, "SERVER_SHUTDOWN")

        engine = getattr(state, "task_engine", None)
        if engine is not None and hasattr(engine, "begin_shutdown"):
            report = await engine.begin_shutdown(pause_fn=_pause_under_lock)
        else:
            report = await asyncio.to_thread(_pause_under_lock)
            if engine is not None:
                await engine.stop_active_runner()

        def _checkpoint_and_arm_shutdown() -> bool:
            with state.shutdown_lock:
                if state.shutdown_requested:
                    return False
                state.database.checkpoint()
                state.shutdown_requested = True
                return True

        try:
            newly_requested = await asyncio.to_thread(_checkpoint_and_arm_shutdown)
        except (sqlite3.OperationalError, OSError) as error:
            if is_disk_full(error):
                mark_enospc(state, state.config.data_dir)
                return JSONResponse(
                    {
                        "error_code": "ENOSPC",
                        "message": (
                            "磁盘已满，WAL 检查点未完成，请释放磁盘空间后重试停服"
                            f"（活动任务已暂停 {report.paused_tasks} 个，"
                            f"已回收租约 {report.reclaimed_batches} 个；"
                            "停服保护已生效，禁止启动或继续任务）"
                        ),
                        "detail": {**asdict(report), "shutdown_retryable": True},
                    },
                    status_code=507,
                )
            raise HTTPException(
                503,
                "WAL 检查点未完成，请稍后重试"
                f"（活动任务已暂停 {report.paused_tasks} 个，"
                f"已回收租约 {report.reclaimed_batches} 个；"
                "停服保护已生效，禁止启动或继续任务）",
            ) from error
        if newly_requested:
            background.add_task(state.request_shutdown)
        return {"status": "shutting_down", **asdict(report)}
