"""Review workspace routes: filtering, image/thumb serving, delete/restore, and revision CAS."""

from __future__ import annotations

import io
import json
import math
import os
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from PIL import Image
from pydantic import BaseModel, Field, StrictInt, field_validator

from frame_labeler.config import utc_now
from frame_labeler.db.repositories import TILE_COUNTS, aggregate_frame_judgments

router = APIRouter(prefix="/api/tasks", tags=["review"])

ALLOWED_COVERAGE_FILTERS = {"COMPLETE", "INCOMPLETE"}
ALLOWED_HIT_FILTERS = {"ALL", "HIT", "NEGATIVE", "DELETED"}
ALLOWED_INFERENCE_STATUSES = {"PENDING", "RUNNING", "COMPLETE", "PARTIAL_FAILED"}
TERMINAL_BATCH_STATUSES = {"SUCCEEDED", "FAILED"}
MIN_THUMB_PX = 64
MAX_THUMB_PX = 1024
MAX_BATCH_FRAME_IDS = 500


class FrameBatchToggleRequest(BaseModel):
    frame_ids: list[StrictInt] = Field(min_length=1)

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
    inference_status: str,
    active_batch_statuses: list[str],
    expected_batches: int,
) -> bool:
    if any(status not in TERMINAL_BATCH_STATUSES for status in active_batch_statuses):
        return False
    if active_batch_statuses:
        if expected_batches > 0 and len(active_batch_statuses) < expected_batches:
            return inference_status in ("COMPLETE", "PARTIAL_FAILED")
        return True
    return inference_status in ("COMPLETE", "PARTIAL_FAILED")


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
) -> dict[str, Any]:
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
        tile_mode = str(snapshot.get("tile_mode", "FULL"))
        expected_batches = TILE_COUNTS.get(tile_mode, 1) * len(snapshot.get("batch_plan") or [])

        video_rows = conn.execute(
            """
            SELECT video_id, sort_order, source_path, status
            FROM videos
            WHERE task_id = ?
            ORDER BY sort_order ASC
            """,
            (task_id,),
        ).fetchall()

        frame_rows = conn.execute(
            """
            SELECT f.*, v.source_path, v.sha256 AS video_sha256
            FROM frames f
            JOIN videos v ON v.video_id = f.video_id
            WHERE f.task_id = ? AND f.preprocess_status = 'RETAINED'
            ORDER BY f.frame_id ASC
            """,
            (task_id,),
        ).fetchall()

        # Strictly active batches only (fb.is_active = 1) for provenance & readiness.
        batch_rows = conn.execute(
            """
            SELECT fb.frame_id, fb.status, fb.endpoint_id
            FROM frame_batches fb
            JOIN frames f ON f.frame_id = fb.frame_id
            WHERE fb.task_id = ? AND fb.is_active = 1 AND f.preprocess_status = 'RETAINED'
            ORDER BY fb.frame_id ASC, fb.tile_index ASC, fb.batch_index ASC
            """,
            (task_id,),
        ).fetchall()

        active_batch_statuses_by_frame: dict[int, list[str]] = {}
        active_endpoints_by_frame: dict[int, set[str]] = {}
        all_active_endpoint_ids: set[str] = set()
        for brow in batch_rows:
            fid = int(brow["frame_id"])
            active_batch_statuses_by_frame.setdefault(fid, []).append(str(brow["status"]))
            if brow["endpoint_id"] is not None:
                eid = str(brow["endpoint_id"])
                active_endpoints_by_frame.setdefault(fid, set()).add(eid)
                all_active_endpoint_ids.add(eid)

        # Strictly active judgments only (fb.is_active = 1).
        judgment_rows = conn.execute(
            """
            SELECT j.frame_id, j.tile_index, j.target_id, j.status, j.reason
            FROM target_view_judgments j
            JOIN frame_batches fb ON fb.batch_id = j.batch_id AND fb.is_active = 1
            JOIN frames f ON f.frame_id = j.frame_id
            WHERE j.task_id = ? AND f.preprocess_status = 'RETAINED'
            """,
            (task_id,),
        ).fetchall()

        judgments_by_frame: dict[int, dict[tuple[str, int], tuple[str, str | None]]] = {}
        for jrow in judgment_rows:
            fid = int(jrow["frame_id"])
            judgments_by_frame.setdefault(fid, {})[
                (str(jrow["target_id"]), int(jrow["tile_index"]))
            ] = (str(jrow["status"]), jrow["reason"])

        task_ep_ids = set(json.loads(task_row["endpoint_ids_json"] or "[]"))
        endpoint_info_map = _build_endpoint_info_map(
            conn, snapshot, all_active_endpoint_ids | task_ep_ids
        )

        matched_records: list[dict[str, Any]] = []
        for row in frame_rows:
            fid = int(row["frame_id"])
            if clean_video_id is not None and str(row["video_id"]) != clean_video_id:
                continue

            inf_status = str(row["inference_status"])
            if allowed_inf_statuses is not None and inf_status not in allowed_inf_statuses:
                continue

            active_statuses = active_batch_statuses_by_frame.get(fid, [])
            review_ready = _is_frame_review_ready(
                inference_status=inf_status,
                active_batch_statuses=active_statuses,
                expected_batches=expected_batches,
            )
            if review_ready_only and not review_ready:
                continue

            frame_ep_ids = sorted(active_endpoints_by_frame.get(fid, set()))
            if clean_endpoint_id is not None and clean_endpoint_id not in frame_ep_ids:
                continue

            per_target, hit_cnt, computed_partial = _aggregate_frame_from_grid(
                snapshot, judgments_by_frame.get(fid, {})
            )

            if clean_target_id is not None and not any(
                t["target_id"] == clean_target_id and t["status"] == "PRESENT"
                for t in per_target
            ):
                continue

            is_incomplete = _is_frame_incomplete(
                db_has_partial_coverage=row["has_partial_coverage"],
                computed_partial=computed_partial,
                per_target=per_target,
                inference_status=inf_status,
            )
            if clean_coverage == "COMPLETE" and is_incomplete:
                continue
            if clean_coverage == "INCOMPLETE" and not is_incomplete:
                continue

            deleted = bool(row["deleted_by_user"])
            if clean_hit_status == "DELETED":
                if not deleted:
                    continue
            elif clean_hit_status == "HIT":
                if deleted or hit_cnt <= 0:
                    continue
            elif clean_hit_status == "NEGATIVE":
                all_absent = bool(per_target) and all(
                    t["status"] == "ABSENT" for t in per_target
                )
                if deleted or hit_cnt != 0 or not all_absent or is_incomplete:
                    continue
            else:
                if not include_deleted and deleted:
                    continue

            result_rev = int(row["result_revision"])
            reviewed_rev = (
                int(row["reviewed_revision"]) if row["reviewed_revision"] is not None else None
            )
            re_review = _needs_re_review(reviewed_rev, result_rev)
            if needs_re_review is not None and re_review is not needs_re_review:
                continue

            matched_records.append(
                {
                    "row": row,
                    "per_target": per_target,
                    "hit_cnt": hit_cnt,
                    "is_incomplete": is_incomplete,
                    "deleted": deleted,
                    "result_rev": result_rev,
                    "reviewed_rev": reviewed_rev,
                    "re_review": re_review,
                    "review_ready": review_ready,
                    "endpoint_ids": frame_ep_ids,
                }
            )

        total = len(matched_records)
        page_slice = matched_records[effective_offset : effective_offset + effective_limit]
        page_frame_ids = [int(rec["row"]["frame_id"]) for rec in page_slice]
        dets_by_frame = _load_active_detections_by_frame(conn, page_frame_ids, target_name_map)

    frames_out: list[dict[str, Any]] = []
    for rec in page_slice:
        row = rec["row"]
        fid = int(row["frame_id"])
        per_target = rec["per_target"]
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
                "inference_status": str(row["inference_status"]),
                "result_revision": rec["result_rev"],
                "reviewed_revision": rec["reviewed_rev"],
                "reviewed_at": row["reviewed_at"],
                "needs_re_review": rec["re_review"],
                "review_ready": rec["review_ready"],
                "has_partial_coverage": rec["is_incomplete"],
                "coverage_status": "INCOMPLETE" if rec["is_incomplete"] else "COMPLETE",
                "hit_target_count": rec["hit_cnt"],
                "deleted_by_user": rec["deleted"],
                "deleted_at": row["deleted_at"],
                "labels": _build_labels_map(per_target),
                "targets": per_target,
                "detections": valid_dets,
                "valid_detections": valid_dets,
                "filtered_detections": filtered_dets,
                "suppressed_detections": suppressed_dets,
                "endpoint_ids": rec["endpoint_ids"],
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
            SELECT frame_id, deleted_by_user, preprocess_status
            FROM frames
            WHERE task_id = ? AND frame_id IN ({placeholders})
            ORDER BY frame_id ASC
            """,
            (task_id, *frame_ids),
        ).fetchall()
        found_by_id = {int(r["frame_id"]): int(r["deleted_by_user"]) for r in existing_rows}
        missing = [fid for fid in frame_ids if fid not in found_by_id]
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

        deleted_val = 1 if deleted else 0
        changed_ids = [fid for fid in frame_ids if found_by_id[fid] != deleted_val]
        if changed_ids:
            changed_placeholders = ",".join("?" for _ in changed_ids)
            deleted_at_val = now if deleted else None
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
        else:
            updated_count = 0

    return {
        "task_id": task_id,
        "updated_count": updated_count,
        "frame_ids": changed_ids,
        "deleted_by_user": deleted,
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
    tile_mode = str(snapshot.get("tile_mode", "FULL"))
    expected_batches = TILE_COUNTS.get(tile_mode, 1) * len(snapshot.get("batch_plan") or [])
    review_ready = _is_frame_review_ready(
        inference_status=inf_status,
        active_batch_statuses=[str(b["status"]) for b in batch_rows],
        expected_batches=expected_batches,
    )
    is_incomplete = _is_frame_incomplete(
        db_has_partial_coverage=row["has_partial_coverage"],
        computed_partial=computed_partial,
        per_target=per_target,
        inference_status=inf_status,
    )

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
        "deleted_by_user": bool(row["deleted_by_user"]),
        "deleted_at": row["deleted_at"],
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
        tile_mode = str(snapshot.get("tile_mode", "FULL"))
        expected_batches = TILE_COUNTS.get(tile_mode, 1) * len(snapshot.get("batch_plan") or [])
        active_batch_statuses = [
            str(b["status"])
            for b in conn.execute(
                """
                SELECT status
                FROM frame_batches
                WHERE task_id = ? AND frame_id = ? AND is_active = 1
                """,
                (task_id, frame_id),
            ).fetchall()
        ]
        review_ready = str(row["preprocess_status"]) == "RETAINED" and _is_frame_review_ready(
            inference_status=str(row["inference_status"]),
            active_batch_statuses=active_batch_statuses,
            expected_batches=expected_batches,
        )
        if not review_ready:
            pending_or_running = sum(
                1 for status in active_batch_statuses if status not in TERMINAL_BATCH_STATUSES
            )
            return JSONResponse(
                status_code=409,
                content={
                    "error_code": "CONFLICT",
                    "message": "该帧仍有未完成的推理批次，待全部计划批次进入终态后才可确认复核",
                    "detail": {
                        "frame_id": frame_id,
                        "expected_revision": expected_revision,
                        "current_revision": current_revision,
                        "review_ready": False,
                        "inference_status": str(row["inference_status"]),
                        "pending_or_running_batches": pending_or_running,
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
