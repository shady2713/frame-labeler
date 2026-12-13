"""Review workspace routes: filtering, image/thumb serving, delete/restore, and revision CAS."""

from __future__ import annotations

import io
import json
import math
import os
import sqlite3
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from PIL import Image
from pydantic import BaseModel, Field, StrictInt, field_validator

from frame_labeler.config import utc_now
from frame_labeler.db.repositories import (
    TILE_COUNTS,
    aggregate_frame_judgments,
    is_frame_plan_terminal_complete,
    planned_batch_keys_from_snapshot,
)

router = APIRouter(prefix="/api/tasks", tags=["review"])
_TOGGLE_STATE_INIT_LOCK = threading.Lock()

ALLOWED_COVERAGE_FILTERS = {"COMPLETE", "INCOMPLETE"}
ALLOWED_HIT_FILTERS = {"ALL", "HIT", "NEGATIVE", "DELETED"}
ALLOWED_INFERENCE_STATUSES = {"PENDING", "RUNNING", "COMPLETE", "PARTIAL_FAILED"}
TERMINAL_BATCH_STATUSES = {"SUCCEEDED", "FAILED"}
MIN_THUMB_PX = 64
MAX_THUMB_PX = 1024
MAX_BATCH_FRAME_IDS = 500


class FrameBatchToggleRequest(BaseModel):
    frame_ids: list[StrictInt] = Field(min_length=1)
    expected_tokens: dict[int, str] | None = None

    @field_validator("frame_ids")
    @classmethod
    def _validate_frame_ids(cls, values: list[int]) -> list[int]:
        if not values:
            raise ValueError("frame_ids 不能为空")
        for value in values:
            if isinstance(value, bool) or value <= 0:
                raise ValueError("frame_ids 必须全部为正整数")
        unique = list(dict.fromkeys(int(v) for v in values))
        if len(unique) > MAX_BATCH_FRAME_IDS:
            raise ValueError(f"单次最多操作 {MAX_BATCH_FRAME_IDS} 帧")
        return unique


def _get_delete_version_state(
    app: Any,
) -> tuple[dict[tuple[str, int], int], threading.Lock]:
    with _TOGGLE_STATE_INIT_LOCK:
        versions = getattr(app.state, "frame_delete_versions", None)
        if versions is None:
            versions = {}
            app.state.frame_delete_versions = versions
        lock = getattr(app.state, "frame_delete_versions_lock", None)
        if lock is None:
            lock = threading.Lock()
            app.state.frame_delete_versions_lock = lock
    return versions, lock


def _format_delete_token(
    deleted_by_user: int | bool,
    deleted_at: str | None,
    version: int,
) -> str:
    return f"{1 if deleted_by_user else 0}:{deleted_at or ''}:{int(version)}"


class MarkReviewedRequest(BaseModel):
    expected_revision: StrictInt = Field(ge=1)


def _safe_path_component(value: str) -> bool:
    return value not in ("", ".", "..") and Path(value).name == value and "\0" not in value


def _normalize_optional_enum(
    raw: str | None,
    allowed: set[str],
    field_name: str,
) -> str | None:
    if raw is None:
        return None
    normalized = raw.strip().upper()
    if not normalized:
        return None
    if normalized not in allowed:
        allowed_str = ", ".join(sorted(allowed))
        raise HTTPException(
            status_code=422,
            detail=f"参数 {field_name} 无效: {raw!r}，允许取值: {allowed_str}",
        )
    return normalized


def _parse_inference_status_filter(raw: str | None) -> set[str] | None:
    if raw is None:
        return None
    parts = [part.strip().upper() for part in raw.split(",") if part.strip()]
    if not parts:
        return None
    invalid = [part for part in parts if part not in ALLOWED_INFERENCE_STATUSES]
    if invalid:
        allowed_str = ", ".join(sorted(ALLOWED_INFERENCE_STATUSES))
        raise HTTPException(
            status_code=422,
            detail=f"参数 inference_status 无效: {invalid}，允许取值: {allowed_str}",
        )
    return set(parts)


def _aggregate_frame_from_grid(
    snapshot: Mapping[str, Any],
    frame_grid: Mapping[tuple[str, int], tuple[str, str | None]],
) -> tuple[list[dict[str, Any]], int, int]:
    """Aggregate (target_id, tile_index) over the complete planned grid using active judgments."""
    tile_mode = str(snapshot.get("tile_mode", "FULL"))
    num_tiles = TILE_COUNTS.get(tile_mode, 1)
    frozen_targets = snapshot.get("targets") or ()

    per_target: list[dict[str, Any]] = []
    hit_target_count = 0
    frame_partial_coverage = 0

    for target in frozen_targets:
        tid = str(target["target_id"])
        pos_cnt = 0
        neg_cnt = 0
        views: list[dict[str, Any]] = []
        reasons: set[str] = set()

        for tile_idx in range(num_tiles):
            entry = frame_grid.get((tid, tile_idx))
            if entry is None:
                view_status = "UNJUDGED"
                view_reason: str | None = "MISSING_VIEW"
            else:
                view_status, view_reason = entry
            if view_status == "POSITIVE":
                pos_cnt += 1
            elif view_status == "NEGATIVE":
                neg_cnt += 1
            if view_reason:
                reasons.add(view_reason)
            views.append(
                {
                    "tile_index": tile_idx,
                    "status": view_status,
                    "reason": view_reason,
                }
            )

        unjudged_cnt = num_tiles - pos_cnt - neg_cnt
        target_partial = unjudged_cnt > 0
        if target_partial:
            frame_partial_coverage = 1

        if pos_cnt >= 1:
            conclusion = "PRESENT"
            csv_value = "1"
            hit_target_count += 1
        elif neg_cnt == num_tiles and num_tiles > 0:
            conclusion = "ABSENT"
            csv_value = "0"
        else:
            conclusion = "UNJUDGED"
            csv_value = ""

        per_target.append(
            {
                "target_id": tid,
                "name": str(target["name"]),
                "group_name": str(target.get("group_name", "")),
                "status": conclusion,
                "csv_value": csv_value,
                "partial_coverage": target_partial,
                "positive_views": pos_cnt,
                "negative_views": neg_cnt,
                "unjudged_views": unjudged_cnt,
                "total_views": num_tiles,
                "reasons": sorted(reasons),
                "views": views,
            }
        )

    return per_target, hit_target_count, frame_partial_coverage


def _build_labels_map(per_target: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {
        str(t["target_id"]): {
            "target_id": str(t["target_id"]),
            "name": str(t["name"]),
            "group_name": str(t.get("group_name", "")),
            "value": str(t["csv_value"]),
            "csv_value": str(t["csv_value"]),
            "status": str(t["status"]),
            "partial_coverage": bool(t["partial_coverage"]),
            "positive_views": int(t["positive_views"]),
            "negative_views": int(t["negative_views"]),
            "unjudged_views": int(t["unjudged_views"]),
            "total_views": int(t["total_views"]),
            "reasons": list(t.get("reasons") or ()),
        }
        for t in per_target
    }


def _needs_re_review(reviewed_revision: int | None, result_revision: int) -> bool:
    return reviewed_revision is not None and int(reviewed_revision) < int(result_revision)


def _is_frame_incomplete(
    *,
    db_has_partial_coverage: int | bool,
    computed_partial: int | bool,
    per_target: list[dict[str, Any]],
    inference_status: str,
) -> bool:
    return (
        bool(db_has_partial_coverage)
        or bool(computed_partial)
        or any(t["status"] == "UNJUDGED" or bool(t["partial_coverage"]) for t in per_target)
        or inference_status == "PARTIAL_FAILED"
    )


def _is_frame_review_ready(
    *,
    active_batches: Sequence[tuple[int, int, str]],
    planned_keys: frozenset[tuple[int, int]],
) -> bool:
    return is_frame_plan_terminal_complete(active_batches, planned_keys)


def _build_review_filter_sql(
    *,
    task_id: str,
    snapshot: Mapping[str, Any],
    clean_video_id: str | None,
    allowed_inf_statuses: set[str] | None,
    needs_re_review: bool | None,
    clean_endpoint_id: str | None,
    clean_target_id: str | None,
    clean_coverage: str | None,
    clean_hit_status: str | None,
    include_deleted: bool,
    review_ready_only: bool,
) -> tuple[str, list[Any]]:
    """Build SQL WHERE clause & bind parameters pushing all review filters into SQLite."""
    clauses: list[str] = ["f.task_id = ?", "f.preprocess_status = 'RETAINED'"]
    params: list[Any] = [task_id]

    frozen_targets = snapshot.get("targets") or ()
    frozen_target_ids = [str(t["target_id"]) for t in frozen_targets]
    frozen_target_set = set(frozen_target_ids)
    tile_mode = str(snapshot.get("tile_mode", "FULL"))
    num_tiles = TILE_COUNTS.get(tile_mode, 1)
    planned_keys = planned_batch_keys_from_snapshot(snapshot)
    expected_total_views = len(frozen_target_ids) * num_tiles

    if clean_video_id is not None:
        clauses.append("f.video_id = ?")
        params.append(clean_video_id)

    if allowed_inf_statuses is not None:
        sorted_statuses = sorted(allowed_inf_statuses)
        placeholders = ",".join("?" for _ in sorted_statuses)
        clauses.append(f"f.inference_status IN ({placeholders})")
        params.extend(sorted_statuses)

    if needs_re_review is True:
        clauses.append(
            "f.reviewed_revision IS NOT NULL AND f.reviewed_revision < f.result_revision"
        )
    elif needs_re_review is False:
        clauses.append(
            "(f.reviewed_revision IS NULL OR f.reviewed_revision >= f.result_revision)"
        )

    if clean_endpoint_id is not None:
        clauses.append(
            """
            EXISTS (
                SELECT 1 FROM frame_batches fb
                WHERE fb.frame_id = f.frame_id
                  AND fb.is_active = 1
                  AND fb.endpoint_id = ?
            )
            """
        )
        params.append(clean_endpoint_id)

    if review_ready_only:
        if not planned_keys:
            clauses.append(
                """
                NOT EXISTS (
                    SELECT 1 FROM frame_batches fb
                    WHERE fb.frame_id = f.frame_id
                      AND fb.is_active = 1
                )
                """
            )
        else:
            planned_batch_indices = sorted({batch_idx for _, batch_idx in planned_keys})
            if planned_batch_indices == list(range(len(planned_batch_indices))):
                plan_cond = (
                    "fb.tile_index >= 0 AND fb.tile_index < ? "
                    "AND fb.batch_index >= 0 AND fb.batch_index < ?"
                )
                plan_params: list[Any] = [num_tiles, len(planned_batch_indices)]
            else:
                b_placeholders = ",".join("?" for _ in planned_batch_indices)
                plan_cond = (
                    f"fb.tile_index >= 0 AND fb.tile_index < ? "
                    f"AND fb.batch_index IN ({b_placeholders})"
                )
                plan_params = [num_tiles, *planned_batch_indices]
            clauses.append(
                f"""
                NOT EXISTS (
                    SELECT 1 FROM frame_batches fb
                    WHERE fb.frame_id = f.frame_id
                      AND fb.is_active = 1
                      AND fb.status NOT IN ('SUCCEEDED', 'FAILED')
                )
                AND (
                    SELECT COUNT(*) FROM frame_batches fb
                    WHERE fb.frame_id = f.frame_id
                      AND fb.is_active = 1
                ) = ?
                AND (
                    SELECT COUNT(DISTINCT fb.tile_index || ':' || fb.batch_index)
                    FROM frame_batches fb
                    WHERE fb.frame_id = f.frame_id
                      AND fb.is_active = 1
                      AND fb.status IN ('SUCCEEDED', 'FAILED')
                      AND {plan_cond}
                ) = ?
                """
            )
            params.append(len(planned_keys))
            params.extend(plan_params)
            params.append(len(planned_keys))

    if clean_target_id is not None:
        if clean_target_id not in frozen_target_set or num_tiles <= 0:
            clauses.append("1 = 0")
        else:
            clauses.append(
                """
                EXISTS (
                    SELECT 1
                    FROM target_view_judgments j
                    JOIN frame_batches fb ON fb.batch_id = j.batch_id AND fb.is_active = 1
                    WHERE j.frame_id = f.frame_id
                      AND j.target_id = ?
                      AND j.tile_index >= 0
                      AND j.tile_index < ?
                      AND j.status = 'POSITIVE'
                )
                """
            )
            params.extend([clean_target_id, num_tiles])

    target_placeholders = ",".join("?" for _ in frozen_target_ids)

    if clean_coverage == "COMPLETE":
        if expected_total_views == 0:
            clauses.append("f.has_partial_coverage = 0 AND f.inference_status != 'PARTIAL_FAILED'")
        else:
            clauses.append(
                f"""
                f.has_partial_coverage = 0
                AND f.inference_status != 'PARTIAL_FAILED'
                AND (
                    SELECT COUNT(DISTINCT j.target_id || ':' || j.tile_index)
                    FROM target_view_judgments j
                    JOIN frame_batches fb ON fb.batch_id = j.batch_id AND fb.is_active = 1
                    WHERE j.frame_id = f.frame_id
                      AND j.tile_index >= 0
                      AND j.tile_index < ?
                      AND j.target_id IN ({target_placeholders})
                      AND j.status IN ('POSITIVE', 'NEGATIVE')
                ) = ?
                """
            )
            params.append(num_tiles)
            params.extend(frozen_target_ids)
            params.append(expected_total_views)
    elif clean_coverage == "INCOMPLETE":
        if expected_total_views == 0:
            clauses.append("(f.has_partial_coverage != 0 OR f.inference_status = 'PARTIAL_FAILED')")
        else:
            clauses.append(
                f"""
                (
                    f.has_partial_coverage != 0
                    OR f.inference_status = 'PARTIAL_FAILED'
                    OR (
                        SELECT COUNT(DISTINCT j.target_id || ':' || j.tile_index)
                        FROM target_view_judgments j
                        JOIN frame_batches fb ON fb.batch_id = j.batch_id AND fb.is_active = 1
                        WHERE j.frame_id = f.frame_id
                          AND j.tile_index >= 0
                          AND j.tile_index < ?
                          AND j.target_id IN ({target_placeholders})
                          AND j.status IN ('POSITIVE', 'NEGATIVE')
                    ) < ?
                )
                """
            )
            params.append(num_tiles)
            params.extend(frozen_target_ids)
            params.append(expected_total_views)

    if clean_hit_status == "DELETED":
        clauses.append("f.deleted_by_user = 1")
    elif clean_hit_status == "HIT":
        if not frozen_target_ids or num_tiles <= 0:
            clauses.append("1 = 0")
        else:
            clauses.append(
                f"""
                f.deleted_by_user = 0
                AND EXISTS (
                    SELECT 1
                    FROM target_view_judgments j
                    JOIN frame_batches fb ON fb.batch_id = j.batch_id AND fb.is_active = 1
                    WHERE j.frame_id = f.frame_id
                      AND j.tile_index >= 0
                      AND j.tile_index < ?
                      AND j.target_id IN ({target_placeholders})
                      AND j.status = 'POSITIVE'
                )
                """
            )
            params.append(num_tiles)
            params.extend(frozen_target_ids)
    elif clean_hit_status == "NEGATIVE":
        if not frozen_target_ids or num_tiles <= 0:
            clauses.append("1 = 0")
        else:
            clauses.append(
                f"""
                f.deleted_by_user = 0
                AND f.has_partial_coverage = 0
                AND f.inference_status != 'PARTIAL_FAILED'
                AND NOT EXISTS (
                    SELECT 1
                    FROM target_view_judgments j
                    JOIN frame_batches fb ON fb.batch_id = j.batch_id AND fb.is_active = 1
                    WHERE j.frame_id = f.frame_id
                      AND j.tile_index >= 0
                      AND j.tile_index < ?
                      AND j.target_id IN ({target_placeholders})
                      AND j.status = 'POSITIVE'
                )
                AND (
                    SELECT COUNT(DISTINCT j.target_id || ':' || j.tile_index)
                    FROM target_view_judgments j
                    JOIN frame_batches fb ON fb.batch_id = j.batch_id AND fb.is_active = 1
                    WHERE j.frame_id = f.frame_id
                      AND j.tile_index >= 0
                      AND j.tile_index < ?
                      AND j.target_id IN ({target_placeholders})
                      AND j.status = 'NEGATIVE'
                ) = ?
                """
            )
            params.append(num_tiles)
            params.extend(frozen_target_ids)
            params.append(num_tiles)
            params.extend(frozen_target_ids)
            params.append(expected_total_views)
    else:
        if not include_deleted:
            clauses.append("f.deleted_by_user = 0")

    return " AND ".join(clauses), params


def _build_endpoint_info_map(
    conn: sqlite3.Connection,
    snapshot: Mapping[str, Any],
    extra_endpoint_ids: set[str],
) -> dict[str, dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    for ep in snapshot.get("endpoints") or ():
        if isinstance(ep, Mapping) and ep.get("endpoint_id"):
            eid = str(ep["endpoint_id"])
            by_id[eid] = {
                "endpoint_id": eid,
                "name": str(ep.get("name") or eid),
                "model": str(ep.get("model") or ""),
                "mode": str(ep.get("mode") or ""),
                "parser_profile": str(ep.get("parser_profile") or ""),
            }

    missing_ids = sorted(eid for eid in extra_endpoint_ids if eid and eid not in by_id)
    if missing_ids:
        placeholders = ",".join("?" for _ in missing_ids)
        rows = conn.execute(
            f"""
            SELECT endpoint_id, name, model, mode, parser_profile
            FROM endpoints
            WHERE endpoint_id IN ({placeholders})
            """,
            tuple(missing_ids),
        ).fetchall()
        for row in rows:
            eid = str(row["endpoint_id"])
            by_id[eid] = {
                "endpoint_id": eid,
                "name": str(row["name"] or eid),
                "model": str(row["model"] or ""),
                "mode": str(row["mode"] or ""),
                "parser_profile": str(row["parser_profile"] or ""),
            }
        for eid in missing_ids:
            if eid not in by_id:
                by_id[eid] = {
                    "endpoint_id": eid,
                    "name": eid,
                    "model": "",
                    "mode": "",
                    "parser_profile": "",
                }
    return by_id


def _load_active_detections_by_frame(
    conn: sqlite3.Connection,
    frame_ids: list[int],
    target_name_map: Mapping[str, str],
) -> dict[int, list[dict[str, Any]]]:
    if not frame_ids:
        return {}
    placeholders = ",".join("?" for _ in frame_ids)
    rows = conn.execute(
        f"""
        SELECT d.detection_id, d.frame_id, d.tile_index, d.batch_id, d.result_revision,
               d.target_id, d.x, d.y, d.w, d.h, d.confidence, d.touches_tile_edge,
               d.filtered_reason, d.suppressed_by, d.endpoint_id, d.created_at
        FROM detections d
        JOIN frame_batches fb ON fb.batch_id = d.batch_id AND fb.is_active = 1
        WHERE d.frame_id IN ({placeholders})
        ORDER BY d.frame_id ASC, d.detection_id ASC
        """,
        tuple(frame_ids),
    ).fetchall()

    grouped: dict[int, list[dict[str, Any]]] = {fid: [] for fid in frame_ids}
    for row in rows:
        det = dict(row)
        fid = int(det.pop("frame_id"))
        det["target_name"] = target_name_map.get(str(det["target_id"]), str(det["target_id"]))
        det["touches_tile_edge"] = bool(det["touches_tile_edge"])
        grouped.setdefault(fid, []).append(det)
    return grouped


def _partition_detections(
    all_detections: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    valid: list[dict[str, Any]] = []
    filtered: list[dict[str, Any]] = []
    suppressed: list[dict[str, Any]] = []
    for det in all_detections:
        if det["filtered_reason"] is not None:
            filtered.append(det)
        elif det["suppressed_by"] is not None:
            suppressed.append(det)
        else:
            valid.append(det)
    return valid, filtered, suppressed


def _resolve_retained_frame_image_path(
    conn: sqlite3.Connection,
    frames_dir: Path,
    task_id: str,
    frame_id: int,
) -> Path:
    if not _safe_path_component(task_id):
        raise HTTPException(status_code=404, detail="无效的任务路径")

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

    if frames_dir.is_symlink():
        raise HTTPException(status_code=403, detail="非法的帧根目录路径")
    frames_root = frames_dir.resolve()
    raw_task_dir = frames_root / task_id
    if raw_task_dir.is_symlink():
        raise HTTPException(status_code=403, detail="禁止通过符号链接访问任务图像目录")
    task_dir = raw_task_dir.resolve()
    if (
        os.path.commonpath([str(task_dir), str(frames_root)]) != str(frames_root)
        or task_dir == frames_root
    ):
        raise HTTPException(status_code=403, detail="非法的任务图像路径")

    image_path = task_dir / file_name
    if image_path.is_symlink() or not image_path.is_file():
        raise HTTPException(status_code=404, detail="物理帧文件缺失")

    resolved_image = image_path.resolve()
    if os.path.commonpath([str(resolved_image), str(task_dir)]) != str(task_dir):
        raise HTTPException(status_code=403, detail="非法的帧图像访问")

    return resolved_image


@router.get("/{task_id}/frames")
def list_review_frames(
    task_id: str,
    request: Request,
    target_id: str | None = Query(default=None),
    video_id: str | None = Query(default=None),
    endpoint_id: str | None = Query(default=None),
    coverage: str | None = Query(default=None),
    hit_status: str | None = Query(default=None),
    needs_re_review: bool | None = Query(default=None),
    include_deleted: bool = Query(default=True),
    review_ready_only: bool = Query(default=False),
    inference_status: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    limit: int | None = Query(default=None, ge=1, le=1000),
    offset: int | None = Query(default=None, ge=0),
    after_frame_id: int | None = Query(default=None, ge=1),
    before_frame_id: int | None = Query(default=None, ge=1),
) -> dict[str, Any]:
    if after_frame_id is not None and before_frame_id is not None:
        raise HTTPException(
            status_code=422,
            detail="参数 after_frame_id 与 before_frame_id 不能同时指定",
        )

    clean_target_id = (
        target_id.strip() if isinstance(target_id, str) and target_id.strip() else None
    )
    clean_video_id = video_id.strip() if isinstance(video_id, str) and video_id.strip() else None
    clean_endpoint_id = (
        endpoint_id.strip() if isinstance(endpoint_id, str) and endpoint_id.strip() else None
    )
    clean_coverage = _normalize_optional_enum(coverage, ALLOWED_COVERAGE_FILTERS, "coverage")
    clean_hit_status = _normalize_optional_enum(hit_status, ALLOWED_HIT_FILTERS, "hit_status")
    allowed_inf_statuses = _parse_inference_status_filter(inference_status)

    if limit is not None or offset is not None:
        effective_limit = limit if limit is not None else page_size
        effective_offset = offset if offset is not None else (page - 1) * page_size
        effective_page = (effective_offset // effective_limit) + 1
        effective_page_size = effective_limit
    else:
        effective_limit = page_size
        effective_offset = (page - 1) * page_size
        effective_page = page
        effective_page_size = page_size

    db = request.app.state.database
    with db.read_snapshot() as conn:
        task_row = conn.execute(
            "SELECT task_id, snapshot_json, endpoint_ids_json FROM tasks WHERE task_id = ?",
            (task_id,),
        ).fetchone()
        if task_row is None:
            raise HTTPException(status_code=404, detail=f"任务不存在: {task_id}")

        snapshot = json.loads(task_row["snapshot_json"]) if task_row["snapshot_json"] else {}
        frozen_targets = snapshot.get("targets") or []
        target_name_map = {str(t["target_id"]): str(t["name"]) for t in frozen_targets}
        planned_keys = planned_batch_keys_from_snapshot(snapshot)

        video_rows = conn.execute(
            """
            SELECT video_id, sort_order, source_path, status
            FROM videos
            WHERE task_id = ?
            ORDER BY sort_order ASC
            """,
            (task_id,),
        ).fetchall()

        distinct_ep_rows = conn.execute(
            """
            SELECT DISTINCT fb.endpoint_id
            FROM frame_batches fb
            JOIN frames f ON f.frame_id = fb.frame_id
            WHERE fb.task_id = ?
              AND fb.is_active = 1
              AND fb.endpoint_id IS NOT NULL
              AND f.preprocess_status = 'RETAINED'
            """,
            (task_id,),
        ).fetchall()
        all_active_endpoint_ids = {str(r["endpoint_id"]) for r in distinct_ep_rows}
        task_ep_ids = set(json.loads(task_row["endpoint_ids_json"] or "[]"))
        endpoint_info_map = _build_endpoint_info_map(
            conn, snapshot, all_active_endpoint_ids | task_ep_ids
        )

        where_sql, where_params = _build_review_filter_sql(
            task_id=task_id,
            snapshot=snapshot,
            clean_video_id=clean_video_id,
            allowed_inf_statuses=allowed_inf_statuses,
            needs_re_review=needs_re_review,
            clean_endpoint_id=clean_endpoint_id,
            clean_target_id=clean_target_id,
            clean_coverage=clean_coverage,
            clean_hit_status=clean_hit_status,
            include_deleted=include_deleted,
            review_ready_only=review_ready_only,
        )

        total = int(
            conn.execute(
                f"SELECT COUNT(*) FROM frames f WHERE {where_sql}",
                tuple(where_params),
            ).fetchone()[0]
        )

        if after_frame_id is not None:
            raw_page_rows = conn.execute(
                f"""
                SELECT f.*, v.source_path, v.sha256 AS video_sha256
                FROM frames f
                JOIN videos v ON v.video_id = f.video_id
                WHERE {where_sql} AND f.frame_id > ?
                ORDER BY f.frame_id ASC
                LIMIT ?
                """,
                (*where_params, after_frame_id, effective_limit + 1),
            ).fetchall()
            has_next = len(raw_page_rows) > effective_limit
            page_rows = list(raw_page_rows[:effective_limit])
            if page_rows:
                first_fid = int(page_rows[0]["frame_id"])
                preceding = int(
                    conn.execute(
                        f"SELECT COUNT(*) FROM frames f WHERE {where_sql} AND f.frame_id < ?",
                        (*where_params, first_fid),
                    ).fetchone()[0]
                )
                has_prev = preceding > 0
                effective_page = (preceding // effective_page_size) + 1
            else:
                has_prev = (
                    conn.execute(
                        f"SELECT 1 FROM frames f WHERE {where_sql} AND f.frame_id <= ? LIMIT 1",
                        (*where_params, after_frame_id),
                    ).fetchone()
                    is not None
                )
                effective_page = max(1, math.ceil(total / effective_page_size)) if total else 1
        elif before_frame_id is not None:
            raw_page_rows = conn.execute(
                f"""
                SELECT f.*, v.source_path, v.sha256 AS video_sha256
                FROM frames f
                JOIN videos v ON v.video_id = f.video_id
                WHERE {where_sql} AND f.frame_id < ?
                ORDER BY f.frame_id DESC
                LIMIT ?
                """,
                (*where_params, before_frame_id, effective_limit + 1),
            ).fetchall()
            has_prev = len(raw_page_rows) > effective_limit
            page_rows = list(reversed(raw_page_rows[:effective_limit]))
            if page_rows:
                first_fid = int(page_rows[0]["frame_id"])
                last_fid = int(page_rows[-1]["frame_id"])
                has_next = (
                    conn.execute(
                        f"SELECT 1 FROM frames f WHERE {where_sql} AND f.frame_id > ? LIMIT 1",
                        (*where_params, last_fid),
                    ).fetchone()
                    is not None
                )
                preceding = int(
                    conn.execute(
                        f"SELECT COUNT(*) FROM frames f WHERE {where_sql} AND f.frame_id < ?",
                        (*where_params, first_fid),
                    ).fetchone()[0]
                )
                effective_page = (preceding // effective_page_size) + 1
            else:
                has_next = (
                    conn.execute(
                        f"SELECT 1 FROM frames f WHERE {where_sql} AND f.frame_id >= ? LIMIT 1",
                        (*where_params, before_frame_id),
                    ).fetchone()
                    is not None
                )
                effective_page = 1
        else:
            raw_page_rows = conn.execute(
                f"""
                SELECT f.*, v.source_path, v.sha256 AS video_sha256
                FROM frames f
                JOIN videos v ON v.video_id = f.video_id
                WHERE {where_sql}
                ORDER BY f.frame_id ASC
                LIMIT ? OFFSET ?
                """,
                (*where_params, effective_limit + 1, effective_offset),
            ).fetchall()
            has_next = len(raw_page_rows) > effective_limit
            page_rows = list(raw_page_rows[:effective_limit])
            has_prev = effective_offset > 0 and total > 0

        page_frame_ids = [int(row["frame_id"]) for row in page_rows]
        next_cursor = int(page_frame_ids[-1]) if page_frame_ids and has_next else None
        prev_cursor = int(page_frame_ids[0]) if page_frame_ids and has_prev else None

        active_batches_by_frame: dict[int, list[tuple[int, int, str]]] = {}
        active_endpoints_by_frame: dict[int, set[str]] = {}
        judgments_by_frame: dict[int, dict[tuple[str, int], tuple[str, str | None]]] = {}
        dets_by_frame: dict[int, list[dict[str, Any]]] = {}

        if page_frame_ids:
            page_placeholders = ",".join("?" for _ in page_frame_ids)
            batch_rows = conn.execute(
                f"""
                SELECT fb.frame_id, fb.tile_index, fb.batch_index, fb.status, fb.endpoint_id
                FROM frame_batches fb
                WHERE fb.task_id = ?
                  AND fb.is_active = 1
                  AND fb.frame_id IN ({page_placeholders})
                ORDER BY fb.frame_id ASC, fb.tile_index ASC, fb.batch_index ASC
                """,
                (task_id, *page_frame_ids),
            ).fetchall()
            for brow in batch_rows:
                fid = int(brow["frame_id"])
                active_batches_by_frame.setdefault(fid, []).append(
                    (int(brow["tile_index"]), int(brow["batch_index"]), str(brow["status"]))
                )
                if brow["endpoint_id"] is not None:
                    active_endpoints_by_frame.setdefault(fid, set()).add(str(brow["endpoint_id"]))

            judgment_rows = conn.execute(
                f"""
                SELECT j.frame_id, j.tile_index, j.target_id, j.status, j.reason
                FROM target_view_judgments j
                JOIN frame_batches fb ON fb.batch_id = j.batch_id AND fb.is_active = 1
                WHERE j.task_id = ?
                  AND j.frame_id IN ({page_placeholders})
                """,
                (task_id, *page_frame_ids),
            ).fetchall()
            for jrow in judgment_rows:
                fid = int(jrow["frame_id"])
                judgments_by_frame.setdefault(fid, {})[
                    (str(jrow["target_id"]), int(jrow["tile_index"]))
                ] = (str(jrow["status"]), jrow["reason"])

            dets_by_frame = _load_active_detections_by_frame(conn, page_frame_ids, target_name_map)

    versions, ver_lock = _get_delete_version_state(request.app)
    with ver_lock:
        frame_versions = {
            fid: int(versions.get((task_id, fid), 0)) for fid in page_frame_ids
        }

    frames_out: list[dict[str, Any]] = []
    for row in page_rows:
        fid = int(row["frame_id"])
        inf_status = str(row["inference_status"])
        per_target, hit_cnt, computed_partial = _aggregate_frame_from_grid(
            snapshot, judgments_by_frame.get(fid, {})
        )
        is_incomplete = _is_frame_incomplete(
            db_has_partial_coverage=row["has_partial_coverage"],
            computed_partial=computed_partial,
            per_target=per_target,
            inference_status=inf_status,
        )
        review_ready = _is_frame_review_ready(
            active_batches=active_batches_by_frame.get(fid, []),
            planned_keys=planned_keys,
        )
        result_rev = int(row["result_revision"])
        reviewed_rev = (
            int(row["reviewed_revision"]) if row["reviewed_revision"] is not None else None
        )
        deleted = bool(row["deleted_by_user"])
        all_dets = dets_by_frame.get(fid, [])
        valid_dets, filtered_dets, suppressed_dets = _partition_detections(all_dets)
        frames_out.append(
            {
                "frame_id": fid,
                "task_id": str(row["task_id"]),
                "video_id": str(row["video_id"]),
                "source_path": str(row["source_path"]),
                "video_sha256": row["video_sha256"],
                "frame_index_in_video": int(row["frame_index_in_video"]),
                "file_name": str(row["file_name"]),
                "target_t_ms": int(row["target_t_ms"]),
                "actual_pts_ms": (
                    int(row["actual_pts_ms"]) if row["actual_pts_ms"] is not None else None
                ),
                "width": int(row["width"]) if row["width"] is not None else None,
                "height": int(row["height"]) if row["height"] is not None else None,
                "preprocess_status": str(row["preprocess_status"]),
                "inference_status": inf_status,
                "result_revision": result_rev,
                "reviewed_revision": reviewed_rev,
                "reviewed_at": row["reviewed_at"],
                "needs_re_review": _needs_re_review(reviewed_rev, result_rev),
                "review_ready": review_ready,
                "has_partial_coverage": is_incomplete,
                "coverage_status": "INCOMPLETE" if is_incomplete else "COMPLETE",
                "hit_target_count": hit_cnt,
                "deleted_by_user": deleted,
                "deleted_at": row["deleted_at"],
                "delete_token": _format_delete_token(
                    deleted, row["deleted_at"], frame_versions.get(fid, 0)
                ),
                "labels": _build_labels_map(per_target),
                "targets": per_target,
                "detections": valid_dets,
                "valid_detections": valid_dets,
                "filtered_detections": filtered_dets,
                "suppressed_detections": suppressed_dets,
                "endpoint_ids": sorted(active_endpoints_by_frame.get(fid, set())),
            }
        )

    filter_options = {
        "targets": [
            {
                "target_id": str(t["target_id"]),
                "name": str(t["name"]),
                "group_name": str(t.get("group_name", "")),
            }
            for t in frozen_targets
        ],
        "videos": [
            {
                "video_id": str(v["video_id"]),
                "source_path": str(v["source_path"]),
                "file_name": Path(str(v["source_path"])).name,
                "status": str(v["status"]),
            }
            for v in video_rows
        ],
        "endpoints": [endpoint_info_map[eid] for eid in sorted(endpoint_info_map)],
    }

    total_pages = math.ceil(total / effective_page_size) if effective_page_size > 0 else 0
    return {
        "task_id": task_id,
        "total": total,
        "page": effective_page,
        "page_size": effective_page_size,
        "total_pages": total_pages,
        "next_cursor": next_cursor,
        "prev_cursor": prev_cursor,
        "has_next": has_next,
        "has_prev": has_prev,
        "filter_options": filter_options,
        "frames": frames_out,
        "items": frames_out,
    }


def _toggle_frames_deleted(
    request: Request,
    task_id: str,
    payload: FrameBatchToggleRequest,
    *,
    deleted: bool,
) -> dict[str, Any]:
    db = request.app.state.database
    now = utc_now()
    frame_ids = payload.frame_ids
    expected_tokens = payload.expected_tokens
    versions, ver_lock = _get_delete_version_state(request.app)

    frame_tokens: dict[str, str] = {}
    skipped_conflict_ids: list[int] = []

    with db.write_tx() as conn:
        task_row = conn.execute(
            "SELECT task_id FROM tasks WHERE task_id = ?",
            (task_id,),
        ).fetchone()
        if task_row is None:
            raise HTTPException(status_code=404, detail=f"任务不存在: {task_id}")

        placeholders = ",".join("?" for _ in frame_ids)
        existing_rows = conn.execute(
            f"""
            SELECT frame_id, deleted_by_user, deleted_at, preprocess_status
            FROM frames
            WHERE task_id = ? AND frame_id IN ({placeholders})
            ORDER BY frame_id ASC
            """,
            (task_id, *frame_ids),
        ).fetchall()
        rows_by_id = {int(r["frame_id"]): r for r in existing_rows}
        missing = [fid for fid in frame_ids if fid not in rows_by_id]
        if missing:
            raise HTTPException(
                status_code=404,
                detail=f"存在不属于当前任务或不存在的帧 ID: {missing}",
            )
        non_retained = [
            int(r["frame_id"])
            for r in existing_rows
            if str(r["preprocess_status"]) != "RETAINED"
        ]
        if non_retained:
            raise HTTPException(
                status_code=409,
                detail=f"仅支持对保留帧（RETAINED）执行删除或恢复操作，非保留帧 ID: {non_retained}",
            )

        with ver_lock:
            current_versions = {
                fid: int(versions.get((task_id, fid), 0)) for fid in frame_ids
            }

        current_tokens: dict[int, str] = {
            fid: _format_delete_token(
                int(rows_by_id[fid]["deleted_by_user"]),
                rows_by_id[fid]["deleted_at"],
                current_versions[fid],
            )
            for fid in frame_ids
        }

        eligible_ids: list[int] = []
        for fid in frame_ids:
            if expected_tokens is not None and fid in expected_tokens:
                if str(expected_tokens[fid]) != current_tokens[fid]:
                    skipped_conflict_ids.append(fid)
                    continue
            eligible_ids.append(fid)

        deleted_val = 1 if deleted else 0
        changed_ids = [
            fid for fid in eligible_ids if int(rows_by_id[fid]["deleted_by_user"]) != deleted_val
        ]
        deleted_at_val = now if deleted else None
        if changed_ids:
            changed_placeholders = ",".join("?" for _ in changed_ids)
            cursor = conn.execute(
                f"""
                UPDATE frames
                SET deleted_by_user = ?,
                    deleted_at = ?,
                    updated_at = ?
                WHERE task_id = ?
                  AND frame_id IN ({changed_placeholders})
                  AND deleted_by_user != ?
                """,
                (deleted_val, deleted_at_val, now, task_id, *changed_ids, deleted_val),
            )
            updated_count = int(cursor.rowcount)
            changed_set = set(changed_ids)
            with ver_lock:
                for fid in frame_ids:
                    if fid in changed_set:
                        next_ver = int(versions.get((task_id, fid), 0)) + 1
                        versions[(task_id, fid)] = next_ver
                        frame_tokens[str(fid)] = _format_delete_token(
                            deleted_val, deleted_at_val, next_ver
                        )
                    else:
                        frame_tokens[str(fid)] = current_tokens[fid]
        else:
            updated_count = 0
            for fid in frame_ids:
                frame_tokens[str(fid)] = current_tokens[fid]

    return {
        "task_id": task_id,
        "updated_count": updated_count,
        "frame_ids": changed_ids,
        "deleted_by_user": deleted,
        "frame_tokens": frame_tokens,
        "skipped_conflict_ids": skipped_conflict_ids,
    }


@router.post("/{task_id}/frames/delete")
def delete_review_frames(
    task_id: str,
    payload: FrameBatchToggleRequest,
    request: Request,
) -> dict[str, Any]:
    """Soft-delete retained frames by setting deleted_by_user=1 without deleting physical files."""
    return _toggle_frames_deleted(request, task_id, payload, deleted=True)


@router.post("/{task_id}/frames/restore")
def restore_review_frames(
    task_id: str,
    payload: FrameBatchToggleRequest,
    request: Request,
) -> dict[str, Any]:
    """Restore soft-deleted frames by setting deleted_by_user=0 and clearing deleted_at."""
    return _toggle_frames_deleted(request, task_id, payload, deleted=False)


@router.get("/{task_id}/frames/{frame_id}")
def get_review_frame_detail(
    task_id: str,
    frame_id: int,
    request: Request,
) -> dict[str, Any]:
    db = request.app.state.database
    with db.read_snapshot() as conn:
        task_row = conn.execute(
            "SELECT snapshot_json, endpoint_ids_json FROM tasks WHERE task_id = ?",
            (task_id,),
        ).fetchone()
        if task_row is None:
            raise HTTPException(status_code=404, detail=f"任务不存在: {task_id}")

        snapshot = json.loads(task_row["snapshot_json"]) if task_row["snapshot_json"] else {}
        target_name_map = {
            str(t["target_id"]): str(t["name"]) for t in (snapshot.get("targets") or [])
        }

        row = conn.execute(
            """
            SELECT f.*, v.source_path, v.sha256 AS video_sha256
            FROM frames f
            JOIN videos v ON v.video_id = f.video_id
            WHERE f.task_id = ? AND f.frame_id = ?
            """,
            (task_id, frame_id),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail=f"帧不存在: {frame_id}")

        per_target, hit_cnt, computed_partial = aggregate_frame_judgments(
            conn, frame_id, snapshot
        )
        all_dets = _load_active_detections_by_frame(
            conn, [frame_id], target_name_map
        ).get(frame_id, [])
        valid_dets, filtered_dets, suppressed_dets = _partition_detections(all_dets)

        batch_rows = conn.execute(
            """
            SELECT batch_id, tile_index, batch_index, target_ids_json, result_revision,
                   lease_version, endpoint_id, endpoint_config_ver, actual_model,
                   actual_parser_profile, status, retry_count, reclaim_count, latency_ms,
                   prompt_tokens, completion_tokens, raw_response_excerpt,
                   error_code, error_message, leased_at, finished_at
            FROM frame_batches
            WHERE frame_id = ? AND is_active = 1
            ORDER BY tile_index ASC, batch_index ASC
            """,
            (frame_id,),
        ).fetchall()

        active_ep_ids = {
            str(b["endpoint_id"]) for b in batch_rows if b["endpoint_id"] is not None
        }
        task_ep_ids = set(json.loads(task_row["endpoint_ids_json"] or "[]"))
        endpoint_info_map = _build_endpoint_info_map(
            conn, snapshot, active_ep_ids | task_ep_ids
        )

    batches = [
        {
            **dict(b),
            "target_ids": json.loads(b["target_ids_json"]),
            "endpoint_name": (
                endpoint_info_map[str(b["endpoint_id"])]["name"]
                if b["endpoint_id"] is not None and str(b["endpoint_id"]) in endpoint_info_map
                else b["endpoint_id"]
            ),
        }
        for b in batch_rows
    ]

    result_rev = int(row["result_revision"])
    reviewed_rev = (
        int(row["reviewed_revision"]) if row["reviewed_revision"] is not None else None
    )
    inf_status = str(row["inference_status"])
    planned_keys = planned_batch_keys_from_snapshot(snapshot)
    active_batches = [
        (int(b["tile_index"]), int(b["batch_index"]), str(b["status"]))
        for b in batch_rows
    ]
    review_ready = str(row["preprocess_status"]) == "RETAINED" and _is_frame_review_ready(
        active_batches=active_batches,
        planned_keys=planned_keys,
    )
    is_incomplete = _is_frame_incomplete(
        db_has_partial_coverage=row["has_partial_coverage"],
        computed_partial=computed_partial,
        per_target=per_target,
        inference_status=inf_status,
    )

    versions, ver_lock = _get_delete_version_state(request.app)
    with ver_lock:
        delete_ver = int(versions.get((task_id, frame_id), 0))
    deleted_flag = bool(row["deleted_by_user"])

    return {
        "frame_id": int(row["frame_id"]),
        "task_id": str(row["task_id"]),
        "video_id": str(row["video_id"]),
        "source_path": str(row["source_path"]),
        "video_sha256": row["video_sha256"],
        "frame_index_in_video": int(row["frame_index_in_video"]),
        "file_name": str(row["file_name"]),
        "target_t_ms": int(row["target_t_ms"]),
        "actual_pts_ms": (
            int(row["actual_pts_ms"]) if row["actual_pts_ms"] is not None else None
        ),
        "width": int(row["width"]) if row["width"] is not None else None,
        "height": int(row["height"]) if row["height"] is not None else None,
        "preprocess_status": str(row["preprocess_status"]),
        "inference_status": inf_status,
        "result_revision": result_rev,
        "reviewed_revision": reviewed_rev,
        "reviewed_at": row["reviewed_at"],
        "needs_re_review": _needs_re_review(reviewed_rev, result_rev),
        "review_ready": review_ready,
        "has_partial_coverage": is_incomplete,
        "coverage_status": "INCOMPLETE" if is_incomplete else "COMPLETE",
        "hit_target_count": hit_cnt,
        "deleted_by_user": deleted_flag,
        "deleted_at": row["deleted_at"],
        "delete_token": _format_delete_token(deleted_flag, row["deleted_at"], delete_ver),
        "labels": _build_labels_map(per_target),
        "targets": per_target,
        "detections": all_dets,
        "valid_detections": valid_dets,
        "filtered_detections": filtered_dets,
        "suppressed_detections": suppressed_dets,
        "endpoint_ids": sorted(active_ep_ids),
        "batches": batches,
    }


@router.get("/{task_id}/frames/{frame_id}/image")
def get_review_frame_image(
    task_id: str,
    frame_id: int,
    request: Request,
    thumb: int | None = Query(default=None, ge=1),
) -> Response:
    db = request.app.state.database
    config = request.app.state.config
    with db.read_snapshot() as conn:
        image_path = _resolve_retained_frame_image_path(
            conn, config.frames_dir, task_id, frame_id
        )

    if thumb is None:
        return FileResponse(
            image_path,
            media_type="image/jpeg",
            headers={"Cache-Control": "private, max-age=3600"},
        )

    max_edge = max(MIN_THUMB_PX, min(MAX_THUMB_PX, int(thumb)))
    try:
        with Image.open(image_path) as img:
            rgb = img.convert("RGB")
            rgb.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=85, optimize=True)
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
        raise HTTPException(status_code=404, detail="物理帧图像不可读或已损坏") from exc

    return Response(
        content=buf.getvalue(),
        media_type="image/jpeg",
        headers={"Cache-Control": "private, max-age=3600"},
    )


@router.post("/{task_id}/frames/{frame_id}/mark-reviewed", response_model=None)
def mark_frame_reviewed(
    task_id: str,
    frame_id: int,
    payload: MarkReviewedRequest,
    request: Request,
) -> dict[str, Any] | JSONResponse:
    """Optimistic-locked mark-reviewed CAS enforcing expected_revision (C-14)."""
    db = request.app.state.database
    now = utc_now()
    expected_revision = int(payload.expected_revision)

    with db.write_tx() as conn:
        row = conn.execute(
            """
            SELECT f.frame_id, f.result_revision, f.reviewed_revision, f.deleted_by_user,
                   f.inference_status, f.preprocess_status, t.snapshot_json
            FROM frames f
            JOIN tasks t ON t.task_id = f.task_id
            WHERE f.task_id = ? AND f.frame_id = ?
            """,
            (task_id, frame_id),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail=f"帧不存在: {frame_id}")

        current_revision = int(row["result_revision"])
        if current_revision != expected_revision:
            return JSONResponse(
                status_code=409,
                content={
                    "error_code": "CONFLICT",
                    "message": (
                        f"该帧结果已更新至修订 v{current_revision}"
                        f"（页面所见为 v{expected_revision}），请刷新后再确认复核。"
                    ),
                    "detail": {
                        "frame_id": frame_id,
                        "expected_revision": expected_revision,
                        "current_revision": current_revision,
                    },
                },
            )

        snapshot = json.loads(row["snapshot_json"]) if row["snapshot_json"] else {}
        planned_keys = planned_batch_keys_from_snapshot(snapshot)
        active_batches = [
            (int(b["tile_index"]), int(b["batch_index"]), str(b["status"]))
            for b in conn.execute(
                """
                SELECT tile_index, batch_index, status
                FROM frame_batches
                WHERE task_id = ? AND frame_id = ? AND is_active = 1
                """,
                (task_id, frame_id),
            ).fetchall()
        ]
        review_ready = str(row["preprocess_status"]) == "RETAINED" and _is_frame_review_ready(
            active_batches=active_batches,
            planned_keys=planned_keys,
        )
        if not review_ready:
            pending_or_running = sum(
                1 for _, _, status in active_batches if status not in TERMINAL_BATCH_STATUSES
            )
            missing_planned = len(planned_keys - {(t, b) for t, b, _ in active_batches})
            return JSONResponse(
                status_code=409,
                content={
                    "error_code": "CONFLICT",
                    "message": (
                        "该帧仍有未完成或缺失的计划推理批次，"
                        "待全部计划批次进入终态后才可确认复核"
                    ),
                    "detail": {
                        "frame_id": frame_id,
                        "expected_revision": expected_revision,
                        "current_revision": current_revision,
                        "review_ready": False,
                        "inference_status": str(row["inference_status"]),
                        "pending_or_running_batches": pending_or_running,
                        "missing_planned_batches": missing_planned,
                    },
                },
            )

        cursor = conn.execute(
            """
            UPDATE frames
            SET reviewed_revision = result_revision,
                reviewed_at = ?,
                updated_at = ?
            WHERE task_id = ? AND frame_id = ? AND result_revision = ?
            """,
            (now, now, task_id, frame_id, expected_revision),
        )
        if cursor.rowcount == 0:
            return JSONResponse(
                status_code=409,
                content={
                    "error_code": "CONFLICT",
                    "message": (
                        f"该帧结果已更新至修订 v{current_revision}"
                        f"（页面所见为 v{expected_revision}），请刷新后再确认复核。"
                    ),
                    "detail": {
                        "frame_id": frame_id,
                        "expected_revision": expected_revision,
                        "current_revision": current_revision,
                    },
                },
            )

        deleted_by_user = bool(row["deleted_by_user"])

    return {
        "task_id": task_id,
        "frame_id": frame_id,
        "result_revision": expected_revision,
        "reviewed_revision": expected_revision,
        "reviewed_at": now,
        "needs_re_review": False,
        "deleted_by_user": deleted_by_user,
    }
