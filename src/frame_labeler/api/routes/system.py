import errno
import json
import os
import shutil
import sqlite3
from dataclasses import asdict

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request

from frame_labeler import SERVICE_NAME, __version__
from frame_labeler.config import BYTES_PER_GB, DEFAULT_MIN_FREE_DISK_GB
from frame_labeler.db.connection import Database
from frame_labeler.scheduler.recovery import pause_and_reclaim

router = APIRouter(prefix="/api")


def is_disk_full(error: Exception) -> bool:
    if isinstance(error, OSError):
        return error.errno == errno.ENOSPC
    if isinstance(error, sqlite3.Error):
        return (
            getattr(error, "sqlite_errorname", None) == "SQLITE_FULL"
            or str(error) == "database or disk is full"
        )
    return False


@router.get("/health")
def health() -> dict:
    return {"service": SERVICE_NAME, "version": __version__, "pid": os.getpid()}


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


@router.get("/system/status")
def system_status(request: Request) -> dict:
    state = request.app.state
    config = state.config
    try:
        details = _database_status(state.database)
    except (OSError, sqlite3.Error) as error:
        if not is_disk_full(error):
            raise
        state.enospc = True
        details = dict.fromkeys(
            ("active_task", "restart_paused_tasks", "missing_frames", "min_free_disk_gb")
        )

    free_bytes = shutil.disk_usage(config.data_dir).free
    full = state.enospc or free_bytes == 0
    low = details["min_free_disk_gb"] is not None and (
        free_bytes < details["min_free_disk_gb"] * BYTES_PER_GB
    )
    return {
        **health(),
        "status": "shutting_down" if state.shutdown_requested else "running",
        "host": config.host,
        "port": config.port,
        "data_dir": str(config.data_dir),
        "disk_free_bytes": free_bytes,
        "disk_free_gb": free_bytes / BYTES_PER_GB,
        "disk_warning": "ENOSPC" if full else "LOW_DISK_SPACE" if low else None,
        **details,
    }


@router.post("/system/shutdown")
async def shutdown(request: Request, background: BackgroundTasks) -> dict:
    state = request.app.state
    if state.request_shutdown is None:
        raise HTTPException(503, "服务入口未配置停服回调")

    if state.shutdown_requested:
        return {"status": "shutting_down"}

    with state.shutdown_lock:
        if state.shutdown_requested:
            return {"status": "shutting_down"}
        report = pause_and_reclaim(state.database, "SERVER_SHUTDOWN")

    engine = getattr(state, "task_engine", None)
    if engine is not None:
        await engine.stop_active_runner()

    with state.shutdown_lock:
        if state.shutdown_requested:
            return {"status": "shutting_down"}
        try:
            state.database.checkpoint()
        except sqlite3.OperationalError as error:
            if is_disk_full(error):
                raise
            raise HTTPException(503, "WAL 检查点未完成，请稍后重试") from error
        state.shutdown_requested = True
        background.add_task(state.request_shutdown)
    return {"status": "shutting_down", **asdict(report)}
