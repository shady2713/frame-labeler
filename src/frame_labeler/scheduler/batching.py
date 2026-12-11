"""Deterministic per-group target batching, exact request estimation, and endpoint validation."""

from __future__ import annotations

import itertools
import math
from collections.abc import Mapping, Sequence
from typing import Any

from frame_labeler.db.repositories import TILE_COUNTS


class EndpointConfigError(ValueError):
    """Raised when selected task endpoints violate mode or compatibility rules."""

    error_code = "BAD_REQUEST"


def build_batch_plan(
    targets: Sequence[Mapping[str, Any]],
    batch_size: int,
    *,
    start_batch_index: int = 0,
    plan_version: int = 1,
) -> list[dict[str, Any]]:
    """Sort targets by (group_name ASC, target_id ASC) and chunk strictly WITHIN each group."""
    if batch_size < 1:
        raise ValueError("batch_size must be >= 1")
    if not targets:
        return []

    ordered = sorted(
        targets,
        key=lambda target: (str(target.get("group_name") or ""), str(target["target_id"])),
    )

    plan: list[dict[str, Any]] = []
    batch_index = start_batch_index
    for group_name, group_iter in itertools.groupby(
        ordered, key=lambda target: str(target.get("group_name") or "")
    ):
        group_items = list(group_iter)
        for offset in range(0, len(group_items), batch_size):
            chunk = group_items[offset : offset + batch_size]
            plan.append(
                {
                    "batch_index": batch_index,
                    "group_name": group_name,
                    "target_ids": [str(item["target_id"]) for item in chunk],
                    "added_in_plan_version": plan_version,
                }
            )
            batch_index += 1
    return plan


def estimate_task_requests(
    *,
    video_durations_ms: Sequence[int],
    frame_interval_sec: float,
    tile_mode: str,
    targets: Sequence[Mapping[str, Any]],
    batch_size: int,
) -> dict[str, Any]:
    """Estimate maximum base requests strictly from len(build_batch_plan(targets, batch_size))."""
    if tile_mode not in TILE_COUNTS:
        raise ValueError(f"Unsupported tile_mode: {tile_mode}")
    if frame_interval_sec <= 0 or not math.isfinite(frame_interval_sec):
        raise ValueError("frame_interval_sec must be positive and finite")
    if batch_size < 1:
        raise ValueError("batch_size must be >= 1")

    batch_plan = build_batch_plan(targets, batch_size)
    views_per_frame = TILE_COUNTS[tile_mode]
    batches_per_view = len(batch_plan)
    requests_per_frame = views_per_frame * batches_per_view

    estimated_raw_frames = 0
    for duration_ms in video_durations_ms:
        if duration_ms > 0:
            duration_sec = duration_ms / 1000.0
            estimated_raw_frames += max(1, math.floor(duration_sec / frame_interval_sec))

    group_names = {str(target.get("group_name") or "") for target in targets}
    return {
        "estimated_raw_frames": estimated_raw_frames,
        "views_per_frame": views_per_frame,
        "batches_per_view": batches_per_view,
        "requests_per_frame": requests_per_frame,
        "estimated_requests": estimated_raw_frames * requests_per_frame,
        "target_count": len(targets),
        "group_count": len(group_names),
        "batch_plan": batch_plan,
    }


def validate_task_endpoints(
    endpoints: Sequence[Mapping[str, Any]],
    *,
    allow_mixed_endpoints: bool = False,
) -> tuple[str, list[str]]:
    """Enforce no DETECTION+CLASSIFICATION mixing and default same-spec compatibility."""
    if not endpoints:
        raise EndpointConfigError("至少需要选择 1 个可用的模型节点")

    for ep in endpoints:
        if ep.get("archived"):
            raise EndpointConfigError(f"模型节点已归档退役，无法用于新任务: {ep.get('name')}")
        if not ep.get("enabled", 1):
            raise EndpointConfigError(f"模型节点未启用，无法用于新任务: {ep.get('name')}")

    modes = {str(ep["mode"]) for ep in endpoints}
    if len(modes) > 1:
        raise EndpointConfigError("禁止在同一任务中混选 DETECTION 与 CLASSIFICATION 模型节点")

    mode = next(iter(modes))
    if mode not in ("DETECTION", "CLASSIFICATION"):
        raise EndpointConfigError(f"不支持的节点模式: {mode}")

    specs = {
        (str(ep["model"]), str(ep["parser_profile"]), int(ep.get("max_image_edge", 0)))
        for ep in endpoints
    }
    warnings: list[str] = []
    if len(specs) > 1:
        if not allow_mixed_endpoints:
            raise EndpointConfigError(
                "默认仅允许同规格节点（model / parser_profile / max_image_edge 一致）协同运行；"
                "若需同模式混用，请显式启用 allow_mixed_endpoints"
            )
        warnings.append("同模式下混用了不同模型或配置，各批次口径可能不一致")

    return mode, warnings


def build_task_snapshot(
    *,
    mode: str,
    frame_interval_sec: float,
    tile_mode: str,
    tile_overlap: float,
    batch_size: int,
    endpoints: Sequence[Mapping[str, Any]],
    targets: Sequence[Mapping[str, Any]],
    blank_filter: Mapping[str, Any],
    dedup: Mapping[str, Any],
    guardrails: Mapping[str, Any],
    max_retries: int,
    endpoint_cooldown_sec: int,
    coord_space: str = "normalized",
) -> dict[str, Any]:
    """Construct the frozen v2 task snapshot stored in tasks.snapshot_json."""
    frozen_targets = [
        {
            "target_id": str(t["target_id"]),
            "name": str(t["name"]),
            "group_name": str(t.get("group_name") or "默认分组"),
            "description": str(t.get("description") or ""),
        }
        for t in sorted(
            targets,
            key=lambda item: (str(item.get("group_name") or "默认分组"), str(item["target_id"])),
        )
    ]
    batch_plan = build_batch_plan(frozen_targets, batch_size, plan_version=1)
    frozen_endpoints = [
        {
            "endpoint_id": str(ep["endpoint_id"]),
            "name": str(ep["name"]),
            "base_url": str(ep["base_url"]),
            "model": str(ep["model"]),
            "mode": str(ep["mode"]),
            "parser_profile": str(ep["parser_profile"]),
            "max_concurrency": int(ep.get("max_concurrency", 4)),
            "timeout_sec": int(ep.get("timeout_sec", 60)),
            "max_image_edge": int(ep.get("max_image_edge", 0)),
            "config_version": int(ep.get("config_version", 1)),
        }
        for ep in endpoints
    ]
    return {
        "schema_version": 2,
        "plan_version": 1,
        "mode": mode,
        "frame_interval_sec": float(frame_interval_sec),
        "tile_mode": tile_mode,
        "tile_overlap": float(tile_overlap),
        "batch_size": int(batch_size),
        "coord_space": coord_space,
        "max_retries": int(max_retries),
        "endpoint_cooldown_sec": int(endpoint_cooldown_sec),
        "blank_filter": dict(blank_filter),
        "dedup": dict(dedup),
        "guardrails": {
            "min_box_px": float(guardrails.get("min_box_px", 8)),
            "max_box_coverage": float(guardrails.get("max_box_coverage", 0.95)),
            "full_tile_coverage": float(guardrails.get("full_tile_coverage", 0.95)),
            "nms_iou": float(guardrails.get("nms_iou", 0.50)),
        },
        "endpoints": frozen_endpoints,
        "targets": frozen_targets,
        "batch_plan": batch_plan,
    }
