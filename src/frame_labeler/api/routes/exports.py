"""Dual-mode snapshot export and export history routes."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from frame_labeler.api.routes.system import is_disk_full, mark_enospc
from frame_labeler.export.planner import (
    ExportIntegrityError,
    ExportMode,
    ExportOptions,
    SplitMode,
    list_task_exports,
    load_export_durability_records,
    run_task_export,
)
from frame_labeler.scheduler.state_machine import LowDiskSpaceError, TaskNotFoundError

router = APIRouter(prefix="/api/tasks", tags=["exports"])

_STATE_INIT_LOCK = threading.Lock()


class TaskExportRequest(BaseModel):
    mode: ExportMode = ExportMode.CVAT_PREANNOTATION
    omit_zero_hit: bool = True
    split_mode: SplitMode = SplitMode.NONE
    target_ids: list[str] | None = None


def get_export_lock_state(app: Any) -> tuple[dict[str, int], threading.Lock]:
    with _STATE_INIT_LOCK:
        active_exports = getattr(app.state, "active_exports", None)
        if active_exports is None:
            active_exports = {}
            app.state.active_exports = active_exports
        export_lock = getattr(app.state, "active_exports_lock", None)
        if export_lock is None:
            export_lock = threading.Lock()
            app.state.active_exports_lock = export_lock
    return active_exports, export_lock


_get_export_lock_state = get_export_lock_state


@router.post("/{task_id}/exports", status_code=201)
async def create_task_export(
    task_id: str,
    request: Request,
    payload: TaskExportRequest = Body(default_factory=TaskExportRequest),
) -> Any:
    config = request.app.state.config
    database = request.app.state.database
    active_exports, export_lock = _get_export_lock_state(request.app)
    enospc_active = bool(getattr(request.app.state, "enospc", False))

    try:
        options = ExportOptions(
            mode=payload.mode,
            omit_zero_hit=payload.omit_zero_hit,
            split_mode=payload.split_mode,
            target_ids=(
                tuple(payload.target_ids) if payload.target_ids is not None else None
            ),
        )
        result = await asyncio.to_thread(
            run_task_export,
            config=config,
            database=database,
            task_id=task_id,
            active_exports=active_exports,
            export_lock=export_lock,
            options=options,
            enospc_active=enospc_active,
        )
    except TaskNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except LowDiskSpaceError as exc:
        return JSONResponse(
            {"error_code": "LOW_DISK_SPACE", "message": str(exc), "detail": None},
            status_code=507,
        )
    except (OSError, sqlite3.Error) as exc:
        if is_disk_full(exc):
            mark_enospc(request.app.state, config.data_dir)
            return JSONResponse(
                {
                    "error_code": "ENOSPC",
                    "message": "磁盘已满，导出已中止并清理暂存目录",
                    "detail": None,
                },
                status_code=507,
            )
        raise
    except ExportIntegrityError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return {
        **result.manifest,
        "readme_text": result.readme_text,
        "publish_status": result.publish_status,
        "durability_confirmed": result.durability_confirmed,
        "durability_warning": result.durability_warning,
    }


@router.get("/{task_id}/exports")
async def get_task_exports(task_id: str, request: Request) -> dict[str, Any]:
    config = request.app.state.config
    database = request.app.state.database

    with database.read_snapshot() as conn:
        exists = conn.execute(
            "SELECT 1 FROM tasks WHERE task_id = ?",
            (task_id,),
        ).fetchone()
        durability_records = load_export_durability_records(conn) if exists is not None else {}
    if exists is None:
        raise HTTPException(status_code=404, detail=f"任务不存在: {task_id}")

    items = await asyncio.to_thread(
        list_task_exports,
        config.exports_dir,
        task_id,
        durability_records=durability_records,
    )
    return {"task_id": task_id, "items": items}
