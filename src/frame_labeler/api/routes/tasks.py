"""Task estimation, creation, lifecycle control, monitoring, and frame preview routes."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, StreamingResponse

from frame_labeler.api.schemas import (
    TaskAppendTargetsRequest,
    TaskCreateRequest,
    TaskEstimateRequest,
    TaskRerunEndpointRequest,
    TaskSampleTestRequest,
)
from frame_labeler.config import BYTES_PER_GB, DEFAULT_MIN_FREE_DISK_GB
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
from frame_labeler.media.filters import BlankFilterConfig, DedupConfig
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


def _build_monitor_payload(app: Any, task_id: str) -> dict[str, Any] | None:
    db = app.state.database
    engine = app.state.task_engine
    config = app.state.config

    with db.read_snapshot() as conn:
        summary = get_task_summary(conn, task_id)
        if summary is None:
            return None
        live_endpoints = get_endpoints_by_ids(conn, summary["endpoint_ids"])
        min_free_disk_gb = float(get_setting(conn, "min_free_disk_gb", DEFAULT_MIN_FREE_DISK_GB))

    snapshot = summary.get("snapshot") or {}
    snap_eps_by_id = {
        str(ep["endpoint_id"]): ep
        for ep in (snapshot.get("endpoints") or ())
        if isinstance(ep, dict) and ep.get("endpoint_id")
    }
    live_eps_by_id = {str(ep["endpoint_id"]): ep for ep in live_endpoints}
    runtime_metrics = {
        str(m["endpoint_id"]): m
        for m in engine.dispatcher.get_endpoint_metrics(summary["endpoint_ids"], task_id=task_id)
    }

    enriched_endpoints: list[dict[str, Any]] = []
    for eid in summary["endpoint_ids"]:
        snap_ep = snap_eps_by_id.get(eid) or {}
        live_ep = live_eps_by_id.get(eid)
        metric = runtime_metrics.get(eid) or {
            "endpoint_id": eid,
            "status": "HEALTHY",
            "config_mismatch": False,
            "health_epoch": 1,
            "consecutive_failures": 0,
            "cooldown_remaining_sec": 0.0,
            "in_flight": 0,
            "succeeded_count": 0,
            "failed_count": 0,
            "batches_per_min": 0,
            "avg_latency_ms": None,
            "last_error": None,
        }

        drift_reasons: list[str] = []
        if live_ep is None:
            drift_reasons.append("节点已不存在")
        else:
            if int(live_ep.get("archived", 0)) == 1:
                drift_reasons.append("节点已归档退役")
            if int(live_ep.get("enabled", 1)) != 1:
                drift_reasons.append("节点已停用")
            if snap_ep and int(live_ep["config_version"]) != int(snap_ep["config_version"]):
                drift_reasons.append(
                    f"配置版本已变更（任务快照 v{snap_ep['config_version']} -> "
                    f"当前 v{live_ep['config_version']}）"
                )
            if snap_ep and (
                str(live_ep["model"]),
                str(live_ep["mode"]),
                str(live_ep["parser_profile"]),
                int(live_ep.get("max_image_edge", 0)),
            ) != (
                str(snap_ep["model"]),
                str(snap_ep["mode"]),
                str(snap_ep["parser_profile"]),
                int(snap_ep.get("max_image_edge", 0)),
            ):
                drift_reasons.append("模型或推理规格已变更")

        config_drift = bool(drift_reasons) or bool(metric.get("config_mismatch"))
        ep_status = "CONFIG_MISMATCH" if config_drift else metric["status"]
        last_error = metric.get("last_error")
        if config_drift and not last_error:
            last_error = "；".join(drift_reasons) if drift_reasons else "节点配置与任务快照不一致"

        enriched_endpoints.append(
            {
                **metric,
                "status": ep_status,
                "config_mismatch": config_drift,
                "config_drift": config_drift,
                "drift_reasons": drift_reasons,
                "last_error": last_error,
                "name": str(
                    snap_ep.get("name") or (live_ep["name"] if live_ep is not None else eid)
                ),
                "model": str(
                    snap_ep.get("model") or (live_ep["model"] if live_ep is not None else "")
                ),
                "mode": str(
                    snap_ep.get("mode") or (live_ep["mode"] if live_ep is not None else "")
                ),
                "parser_profile": str(
                    snap_ep.get("parser_profile")
                    or (live_ep["parser_profile"] if live_ep is not None else "")
                ),
                "max_concurrency": int(
                    snap_ep.get("max_concurrency")
                    or (live_ep["max_concurrency"] if live_ep is not None else 4)
                ),
                "snapshot_config_version": (
                    int(snap_ep["config_version"]) if "config_version" in snap_ep else None
                ),
                "current_config_version": (
                    int(live_ep["config_version"]) if live_ep is not None else None
                ),
                "enabled": bool(live_ep["enabled"]) if live_ep is not None else False,
                "archived": bool(live_ep["archived"]) if live_ep is not None else True,
            }
        )

    counts = summary["counts"]
    v_counts = counts.get("videos") or {}
    f_counts = counts.get("frames") or {}
    fi_counts = counts.get("frames_inference") or {}
    b_counts = counts.get("batches") or {}
    funnel = {
        "videos_total": len(summary["videos"]),
        "videos_done": v_counts.get("DONE", 0),
        "videos_duplicate": v_counts.get("DUPLICATE_VIDEO", 0),
        "videos_failed": sum(
            v_counts.get(k, 0) for k in ("PROBE_FAILED", "SOURCE_CHANGED", "ERROR")
        ),
        "videos_active": sum(v_counts.get(k, 0) for k in ("PENDING", "PROBING", "EXTRACTING")),
        "frames_total": sum(f_counts.values()),
        "frames_retained": f_counts.get("RETAINED", 0),
        "frames_skipped_blank": f_counts.get("SKIPPED_BLANK", 0),
        "frames_duplicate": f_counts.get("DUPLICATE", 0),
        "frames_extract_failed": f_counts.get("EXTRACT_FAILED", 0),
        "frames_missing_file": f_counts.get("MISSING_FILE", 0),
        "frames_complete": fi_counts.get("COMPLETE", 0),
        "frames_partial_failed": fi_counts.get("PARTIAL_FAILED", 0),
        "frames_running": fi_counts.get("RUNNING", 0),
        "frames_pending": fi_counts.get("PENDING", 0),
        "batches_total": b_counts.get("TOTAL", 0),
        "batches_succeeded": b_counts.get("SUCCEEDED", 0),
        "batches_failed": b_counts.get("FAILED", 0),
        "batches_running": b_counts.get("RUNNING", 0),
        "batches_pending": b_counts.get("PENDING", 0),
    }

    free_bytes = shutil.disk_usage(config.data_dir).free
    free_gb = free_bytes / BYTES_PER_GB
    enospc = bool(getattr(app.state, "enospc", False)) or free_bytes == 0
    low_disk = free_gb < min_free_disk_gb
    disk_warning = "ENOSPC" if enospc else ("LOW_DISK_SPACE" if low_disk else None)

    return {
        "task_id": summary["task_id"],
        "name": summary["name"],
        "status": summary["status"],
        "run_epoch": summary["run_epoch"],
        "plan_version": int(snapshot.get("plan_version", 1)),
        "mode": str(snapshot.get("mode", "DETECTION")),
        "tile_mode": str(snapshot.get("tile_mode", "FULL")),
        "target_count": len(snapshot.get("targets") or ()),
        "allow_mixed_endpoints": summary["allow_mixed_endpoints"],
        "pause_reason": summary["pause_reason"],
        "error_message": summary["error_message"],
        "estimated_requests": summary["estimated_requests"],
        "counts": counts,
        "funnel": funnel,
        "videos": summary["videos"],
        "endpoints": enriched_endpoints,
        "system": {
            "disk_free_gb": round(free_gb, 2),
            "min_free_disk_gb": min_free_disk_gb,
            "disk_warning": disk_warning,
            "enospc": enospc,
        },
    }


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


@router.post("/sample-test")
async def sample_test_task(payload: TaskSampleTestRequest, request: Request) -> dict[str, Any]:
    engine = request.app.state.task_engine
    try:
        return await engine.run_sample_test(
            video_paths=payload.video_paths,
            target_ids=payload.target_ids,
            endpoint_ids=payload.endpoint_ids,
            frame_interval_sec=payload.frame_interval_sec,
            sample_count=payload.sample_count,
            tile_mode=payload.tile_mode,
            tile_overlap=payload.tile_overlap,
            batch_size=payload.batch_size,
            allow_mixed_endpoints=payload.allow_mixed_endpoints,
            coord_space=payload.coord_space,
            blank_filter=payload.blank_filter,
            guardrails=payload.guardrails.model_dump() if payload.guardrails is not None else None,
        )
    except Exception as exc:
        raise _translate_domain_error(exc) from exc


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

    effective_blank_raw = (
        payload.blank_filter if payload.blank_filter is not None else blank_filter
    )
    effective_dedup_raw = payload.dedup if payload.dedup is not None else dedup
    try:
        validated_blank = BlankFilterConfig.from_settings(effective_blank_raw)
        validated_dedup = DedupConfig.from_settings(effective_dedup_raw)
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=f"预处理过滤或去重参数无效: {exc}") from exc

    frozen_blank_filter = {
        "enabled": validated_blank.enabled,
        "preset": validated_blank.preset,
        "solid_std_max": validated_blank.solid_std_max,
        "solid_range_max": validated_blank.solid_range_max,
        "solid_block_std_max": validated_blank.solid_block_std_max,
        "black_mean_max": validated_blank.black_mean_max,
        "black_std_max": validated_blank.black_std_max,
        "white_mean_min": validated_blank.white_mean_min,
        "white_std_max": validated_blank.white_std_max,
        "version": validated_blank.version,
    }
    frozen_dedup = {
        "enabled": validated_dedup.enabled,
        "scope": validated_dedup.scope,
        "preset": validated_dedup.preset,
        "max_hamming": validated_dedup.max_hamming,
        "version": validated_dedup.version,
    }

    snapshot = build_task_snapshot(
        mode=mode,
        frame_interval_sec=payload.frame_interval_sec,
        tile_mode=payload.tile_mode,
        tile_overlap=payload.tile_overlap,
        batch_size=payload.batch_size,
        endpoints=endpoints,
        targets=targets,
        blank_filter=frozen_blank_filter,
        dedup=frozen_dedup,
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
    active_exports = getattr(request.app.state, "active_exports", None)
    try:
        engine.state_machine.delete_task(task_id, active_exports=active_exports)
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


@router.post("/{task_id}/append-targets")
def append_targets(
    task_id: str, payload: TaskAppendTargetsRequest, request: Request
) -> dict[str, Any]:
    engine = request.app.state.task_engine
    try:
        summary, added_targets, added_batches = engine.state_machine.append_targets(
            task_id, payload.target_ids
        )
    except Exception as exc:
        raise _translate_domain_error(exc) from exc
    return {
        **summary,
        "added_targets": added_targets,
        "added_batches": added_batches,
    }


@router.post("/{task_id}/rerun-endpoint")
def rerun_endpoint(
    task_id: str, payload: TaskRerunEndpointRequest, request: Request
) -> dict[str, Any]:
    engine = request.app.state.task_engine
    try:
        summary, rerun_batches = engine.state_machine.rerun_endpoint(
            task_id, payload.endpoint_id
        )
    except Exception as exc:
        raise _translate_domain_error(exc) from exc
    return {**summary, "rerun_batches": rerun_batches}


@router.get("/{task_id}/monitor")
def task_monitor(task_id: str, request: Request) -> dict[str, Any]:
    payload = _build_monitor_payload(request.app, task_id)
    if payload is None:
        raise HTTPException(status_code=404, detail=f"任务不存在: {task_id}")
    return payload


@router.get("/{task_id}/events")
async def task_events(
    task_id: str,
    request: Request,
    interval_ms: int = Query(default=1000, ge=100, le=10000),
    max_events: int | None = Query(default=None, ge=1, le=1000),
) -> StreamingResponse:
    initial = _build_monitor_payload(request.app, task_id)
    if initial is None:
        raise HTTPException(status_code=404, detail=f"任务不存在: {task_id}")

    app = request.app
    interval_sec = interval_ms / 1000.0

    async def _stream() -> AsyncIterator[str]:
        sent = 0
        try:
            yield "retry: 2000\n"
            yield (
                "event: monitor\n"
                f"data: {json.dumps(initial, ensure_ascii=False)}\n\n"
            )
            sent += 1
            while max_events is None or sent < max_events:
                if await request.is_disconnected():
                    break
                await asyncio.sleep(interval_sec)
                if await request.is_disconnected():
                    break
                current = _build_monitor_payload(app, task_id)
                if current is None:
                    deleted_payload = json.dumps({"task_id": task_id}, ensure_ascii=False)
                    yield f"event: deleted\ndata: {deleted_payload}\n\n"
                    break
                yield (
                    "event: monitor\n"
                    f"data: {json.dumps(current, ensure_ascii=False)}\n\n"
                )
                sent += 1
        except asyncio.CancelledError:
            return

    return StreamingResponse(
        _stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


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
