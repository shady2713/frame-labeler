"""Task estimation, creation, lifecycle control, monitoring, and frame preview routes."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse

from frame_labeler.api.schemas import TaskCreateRequest, TaskEstimateRequest
from frame_labeler.db.repositories import (
    build_task_labels_csv_rows,
    get_endpoints_by_ids,
    get_frame_detail,
    get_setting,
    get_targets_by_ids,
    get_task_summary,
    list_task_frames,
    list_tasks,
)
from frame_labeler.media.video_probe import VideoProbeError, probe_video
from frame_labeler.scheduler.batching import (
    EndpointConfigError,
    build_task_snapshot,
    estimate_task_requests,
    validate_task_endpoints,
)
from frame_labeler.scheduler.state_machine import (
    InvalidTaskConfigError,
    LowDiskSpaceError,
    TaskConflictError,
    TaskNotFoundError,
)
from frame_labeler.security.paths import PathAccessDenied, collect_video_paths

router = APIRouter(prefix="/api/tasks", tags=["tasks"])


def _translate_domain_error(exc: Exception) -> HTTPException:
    if isinstance(exc, PathAccessDenied):
        return HTTPException(status_code=403, detail=str(exc))
    if isinstance(exc, TaskNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, TaskConflictError):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, LowDiskSpaceError):
        return HTTPException(status_code=507, detail=str(exc))
    if isinstance(
        exc, (EndpointConfigError, InvalidTaskConfigError, ValueError, FileNotFoundError)
    ):
        return HTTPException(status_code=400, detail=str(exc))
    raise exc


def _unique_preserve_order(values: list[str]) -> list[str]:
    return list(dict.fromkeys(values))


def _safe_path_component(value: str) -> bool:
    return value not in ("", ".", "..") and Path(value).name == value and "\0" not in value


@router.post("/estimate")
async def estimate_task(payload: TaskEstimateRequest, request: Request) -> dict[str, Any]:
    db = request.app.state.database
    target_ids = _unique_preserve_order(payload.target_ids)

    with db.read_snapshot() as conn:
        allowed_roots = get_setting(conn, "allowed_video_roots", [])
        targets = get_targets_by_ids(conn, target_ids)

    if len(targets) != len(target_ids):
        found = {t["target_id"] for t in targets}
        missing = [tid for tid in target_ids if tid not in found]
        raise HTTPException(status_code=400, detail=f"存在未找到的目标 ID: {missing}")

    try:
        video_paths = collect_video_paths(payload.video_paths, allowed_roots)
    except Exception as exc:
        raise _translate_domain_error(exc) from exc

    if not video_paths:
        raise HTTPException(status_code=400, detail="未扫描到任何支持的视频文件")

    durations_ms: list[int] = []
    failed_probe_paths: list[str] = []
    for path in video_paths:
        try:
            probe = await probe_video(path)
            durations_ms.append(probe.duration_ms)
        except VideoProbeError:
            failed_probe_paths.append(str(path))

    estimate = estimate_task_requests(
        video_durations_ms=durations_ms,
        frame_interval_sec=payload.frame_interval_sec,
        tile_mode=payload.tile_mode,
        targets=targets,
        batch_size=payload.batch_size,
    )
    return {
        "video_count": len(video_paths),
        "probed_video_count": len(durations_ms),
        "failed_probe_paths": failed_probe_paths,
        **estimate,
    }


@router.get("")
def get_tasks(request: Request) -> dict[str, Any]:
    db = request.app.state.database
    with db.read_snapshot() as conn:
        items = list_tasks(conn)
    return {"items": items}


@router.post("", status_code=201)
async def create_task(payload: TaskCreateRequest, request: Request) -> dict[str, Any]:
    db = request.app.state.database
    engine = request.app.state.task_engine
    target_ids = _unique_preserve_order(payload.target_ids)
    endpoint_ids = _unique_preserve_order(payload.endpoint_ids)

    with db.read_snapshot() as conn:
        allowed_roots = get_setting(conn, "allowed_video_roots", [])
        targets = get_targets_by_ids(conn, target_ids)
        endpoints = get_endpoints_by_ids(conn, endpoint_ids)
        blank_filter = get_setting(conn, "blank_filter", {})
        dedup = get_setting(conn, "dedup", {})
        inference_defaults = get_setting(conn, "inference_defaults", {})

    if len(targets) != len(target_ids):
        found = {t["target_id"] for t in targets}
        missing = [tid for tid in target_ids if tid not in found]
        raise HTTPException(status_code=400, detail=f"存在未找到的目标 ID: {missing}")

    if len(endpoints) != len(endpoint_ids):
        found = {ep["endpoint_id"] for ep in endpoints}
        missing = [eid for eid in endpoint_ids if eid not in found]
        raise HTTPException(status_code=400, detail=f"存在未找到的模型节点 ID: {missing}")

    try:
        mode, warnings = validate_task_endpoints(
            endpoints, allow_mixed_endpoints=payload.allow_mixed_endpoints
        )
        video_paths = collect_video_paths(payload.video_paths, allowed_roots)
    except Exception as exc:
        raise _translate_domain_error(exc) from exc

    if not video_paths:
        raise HTTPException(status_code=400, detail="未扫描到任何支持的视频文件")

    durations_ms: list[int] = []
    for path in video_paths:
        try:
            probe = await probe_video(path)
            durations_ms.append(probe.duration_ms)
        except VideoProbeError:
            # Allow creation to proceed; preprocessing marks invalid videos as PROBE_FAILED.
            pass

    estimate = estimate_task_requests(
        video_durations_ms=durations_ms,
        frame_interval_sec=payload.frame_interval_sec,
        tile_mode=payload.tile_mode,
        targets=targets,
        batch_size=payload.batch_size,
    )

    default_guardrails = {
        "min_box_px": inference_defaults.get("min_box_px", 8),
        "max_box_coverage": inference_defaults.get("max_box_coverage", 0.95),
        "full_tile_coverage": inference_defaults.get("full_tile_coverage", 0.95),
        "nms_iou": inference_defaults.get("nms_iou", 0.50),
    }
    guardrails = (
        payload.guardrails.model_dump() if payload.guardrails is not None else default_guardrails
    )
    max_retries = (
        payload.max_retries
        if payload.max_retries is not None
        else int(inference_defaults.get("max_retries", 2))
    )
    cooldown_sec = (
        payload.endpoint_cooldown_sec
        if payload.endpoint_cooldown_sec is not None
        else int(inference_defaults.get("endpoint_cooldown_sec", 60))
    )

    snapshot = build_task_snapshot(
        mode=mode,
        frame_interval_sec=payload.frame_interval_sec,
        tile_mode=payload.tile_mode,
        tile_overlap=payload.tile_overlap,
        batch_size=payload.batch_size,
        endpoints=endpoints,
        targets=targets,
        blank_filter=blank_filter,
        dedup=dedup,
        guardrails=guardrails,
        max_retries=max_retries,
        endpoint_cooldown_sec=cooldown_sec,
        coord_space=payload.coord_space,
    )

    try:
        summary = engine.state_machine.create_task(
            name=payload.name,
            snapshot=snapshot,
            endpoint_ids=endpoint_ids,
            allow_mixed_endpoints=payload.allow_mixed_endpoints,
            estimated_requests=int(estimate["estimated_requests"]),
            video_paths=video_paths,
        )
    except Exception as exc:
        raise _translate_domain_error(exc) from exc

    return {**summary, "warnings": warnings}


@router.get("/{task_id}")
def get_task(task_id: str, request: Request) -> dict[str, Any]:
    db = request.app.state.database
    with db.read_snapshot() as conn:
        summary = get_task_summary(conn, task_id)
    if summary is None:
        raise HTTPException(status_code=404, detail=f"任务不存在: {task_id}")
    return summary


@router.delete("/{task_id}", status_code=204)
def delete_task(task_id: str, request: Request) -> Response:
    engine = request.app.state.task_engine
    try:
        engine.state_machine.delete_task(task_id)
    except Exception as exc:
        raise _translate_domain_error(exc) from exc
    return Response(status_code=204)


@router.post("/{task_id}/start")
async def start_task(task_id: str, request: Request) -> dict[str, Any]:
    engine = request.app.state.task_engine
    try:
        return await engine.start_task(task_id)
    except Exception as exc:
        raise _translate_domain_error(exc) from exc


@router.post("/{task_id}/pause")
async def pause_task(task_id: str, request: Request) -> dict[str, Any]:
    engine = request.app.state.task_engine
    try:
        return await engine.pause_task(task_id, reason="USER_PAUSED")
    except Exception as exc:
        raise _translate_domain_error(exc) from exc


@router.post("/{task_id}/resume")
async def resume_task(task_id: str, request: Request) -> dict[str, Any]:
    engine = request.app.state.task_engine
    try:
        return await engine.resume_task(task_id)
    except Exception as exc:
        raise _translate_domain_error(exc) from exc


@router.post("/{task_id}/cancel")
async def cancel_task(task_id: str, request: Request) -> dict[str, Any]:
    engine = request.app.state.task_engine
    try:
        return await engine.cancel_task(task_id)
    except Exception as exc:
        raise _translate_domain_error(exc) from exc


@router.post("/{task_id}/retry-failed")
def retry_failed(task_id: str, request: Request) -> dict[str, Any]:
    engine = request.app.state.task_engine
    try:
        summary, retried = engine.state_machine.retry_failed_batches(task_id)
    except Exception as exc:
        raise _translate_domain_error(exc) from exc
    return {**summary, "retried_batches": retried}


@router.get("/{task_id}/monitor")
def task_monitor(task_id: str, request: Request) -> dict[str, Any]:
    db = request.app.state.database
    engine = request.app.state.task_engine
    with db.read_snapshot() as conn:
        summary = get_task_summary(conn, task_id)
    if summary is None:
        raise HTTPException(status_code=404, detail=f"任务不存在: {task_id}")
    return {
        "task_id": summary["task_id"],
        "name": summary["name"],
        "status": summary["status"],
        "run_epoch": summary["run_epoch"],
        "pause_reason": summary["pause_reason"],
        "error_message": summary["error_message"],
        "estimated_requests": summary["estimated_requests"],
        "counts": summary["counts"],
        "videos": summary["videos"],
        "endpoints": engine.dispatcher.get_endpoint_metrics(summary["endpoint_ids"]),
    }


@router.get("/{task_id}/frames")
def task_frames(
    task_id: str,
    request: Request,
    limit: int = Query(default=200, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    db = request.app.state.database
    with db.read_snapshot() as conn:
        summary = get_task_summary(conn, task_id)
        if summary is None:
            raise HTTPException(status_code=404, detail=f"任务不存在: {task_id}")
        items = list_task_frames(conn, task_id, limit=limit, offset=offset)
    return {"task_id": task_id, "items": items}


@router.get("/{task_id}/frames/{frame_id}")
def frame_detail(task_id: str, frame_id: int, request: Request) -> dict[str, Any]:
    db = request.app.state.database
    with db.read_snapshot() as conn:
        detail = get_frame_detail(conn, task_id, frame_id)
    if detail is None:
        raise HTTPException(status_code=404, detail=f"帧不存在: {frame_id}")
    return detail


@router.get("/{task_id}/frames/{frame_id}/image")
def frame_image(task_id: str, frame_id: int, request: Request) -> FileResponse:
    if not _safe_path_component(task_id):
        raise HTTPException(status_code=404, detail="无效的任务路径")

    db = request.app.state.database
    config = request.app.state.config
    with db.read_snapshot() as conn:
        row = conn.execute(
            """
            SELECT file_name, preprocess_status
            FROM frames
            WHERE task_id = ? AND frame_id = ?
            """,
            (task_id, frame_id),
        ).fetchone()
    if row is None or row["preprocess_status"] != "RETAINED":
        raise HTTPException(status_code=404, detail="保留帧图像不存在")

    file_name = str(row["file_name"])
    if not _safe_path_component(file_name):
        raise HTTPException(status_code=404, detail="无效的帧文件名")

    task_dir = (config.frames_dir / task_id).resolve()
    image_path = task_dir / file_name
    if image_path.is_symlink() or not image_path.is_file():
        raise HTTPException(status_code=404, detail="物理帧文件缺失")
    if os.path.commonpath([str(image_path.resolve()), str(task_dir)]) != str(task_dir):
        raise HTTPException(status_code=403, detail="非法的帧图像访问")
    return FileResponse(image_path, media_type="image/jpeg")


@router.get("/{task_id}/labels-preview")
def task_labels_preview(task_id: str, request: Request) -> dict[str, Any]:
    db = request.app.state.database
    with db.read_snapshot() as conn:
        summary = get_task_summary(conn, task_id)
        if summary is None:
            raise HTTPException(status_code=404, detail=f"任务不存在: {task_id}")
        columns, rows = build_task_labels_csv_rows(conn, task_id)
    return {"task_id": task_id, "columns": columns, "rows": rows}
