"""Domain data access with strict active-batch joins, NMS, and 3-state aggregation."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from typing import Any

from frame_labeler.config import utc_now

TILE_COUNTS: dict[str, int] = {"FULL": 1, "GRID_2X2": 4, "GRID_3X3": 9}


def get_setting(conn: sqlite3.Connection, key: str, default: Any = None) -> Any:
    row = conn.execute("SELECT value_json FROM settings WHERE key = ?", (key,)).fetchone()
    if row is None:
        return default
    return json.loads(row["value_json"])


def set_setting(conn: sqlite3.Connection, key: str, value: Any) -> None:
    now = utc_now()
    conn.execute(
        """
        INSERT INTO settings (key, value_json, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET
            value_json = excluded.value_json,
            updated_at = excluded.updated_at
        """,
        (key, json.dumps(value, ensure_ascii=False), now),
    )


def get_endpoints_by_ids(
    conn: sqlite3.Connection, endpoint_ids: Sequence[str]
) -> list[dict[str, Any]]:
    if not endpoint_ids:
        return []
    placeholders = ",".join("?" for _ in endpoint_ids)
    rows = conn.execute(
        f"SELECT * FROM endpoints WHERE endpoint_id IN ({placeholders})",
        tuple(endpoint_ids),
    ).fetchall()
    by_id = {row["endpoint_id"]: dict(row) for row in rows}
    return [by_id[eid] for eid in endpoint_ids if eid in by_id]


def get_targets_by_ids(
    conn: sqlite3.Connection, target_ids: Sequence[str]
) -> list[dict[str, Any]]:
    if not target_ids:
        return []
    placeholders = ",".join("?" for _ in target_ids)
    rows = conn.execute(
        f"SELECT * FROM targets WHERE target_id IN ({placeholders})",
        tuple(target_ids),
    ).fetchall()
    by_id = {row["target_id"]: dict(row) for row in rows}
    return [by_id[tid] for tid in target_ids if tid in by_id]


def compute_iou(
    box_a: tuple[float, float, float, float],
    box_b: tuple[float, float, float, float],
) -> float:
    """Compute IoU between two (x, y, w, h) bounding boxes."""
    ax, ay, aw, ah = box_a
    bx, by, bw, bh = box_b
    inter_x1 = max(ax, bx)
    inter_y1 = max(ay, by)
    inter_x2 = min(ax + aw, bx + bw)
    inter_y2 = min(ay + ah, by + bh)
    inter_w = max(0.0, inter_x2 - inter_x1)
    inter_h = max(0.0, inter_y2 - inter_y1)
    inter_area = inter_w * inter_h
    if inter_area <= 0.0:
        return 0.0
    union_area = aw * ah + bw * bh - inter_area
    return (inter_area / union_area) if union_area > 0.0 else 0.0


def _num_tiles_from_snapshot(snapshot: dict[str, Any]) -> int:
    tile_mode = snapshot.get("tile_mode", "FULL")
    return TILE_COUNTS.get(tile_mode, 1)


def _recompute_active_nms(
    conn: sqlite3.Connection,
    frame_id: int,
    *,
    target_ids: Sequence[str] | None,
    nms_iou: float,
) -> None:
    """Recompute cross-tile NMS strictly over active batches (fb.is_active = 1)."""
    if target_ids is not None:
        if not target_ids:
            return
        placeholders = ",".join("?" for _ in target_ids)
        rows = conn.execute(
            f"""
            SELECT d.detection_id, d.target_id, d.tile_index, d.x, d.y, d.w, d.h,
                   d.confidence, d.touches_tile_edge,
                   fb.actual_model, fb.actual_parser_profile
            FROM detections d
            JOIN frame_batches fb ON fb.batch_id = d.batch_id AND fb.is_active = 1
            WHERE d.frame_id = ?
              AND d.filtered_reason IS NULL
              AND d.target_id IN ({placeholders})
            ORDER BY d.tile_index ASC, d.detection_id ASC
            """,
            (frame_id, *target_ids),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT d.detection_id, d.target_id, d.tile_index, d.x, d.y, d.w, d.h,
                   d.confidence, d.touches_tile_edge,
                   fb.actual_model, fb.actual_parser_profile
            FROM detections d
            JOIN frame_batches fb ON fb.batch_id = d.batch_id AND fb.is_active = 1
            WHERE d.frame_id = ?
              AND d.filtered_reason IS NULL
            ORDER BY d.tile_index ASC, d.detection_id ASC
            """,
            (frame_id,),
        ).fetchall()

    if not rows:
        return

    # Clear existing suppression pointers on all active valid detections first so
    # detections previously suppressed by a now-inactive batch immediately recover.
    active_ids = [row["detection_id"] for row in rows]
    placeholders = ",".join("?" for _ in active_ids)
    conn.execute(
        f"UPDATE detections SET suppressed_by = NULL WHERE detection_id IN ({placeholders})",
        tuple(active_ids),
    )

    by_target: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        by_target.setdefault(row["target_id"], []).append(row)

    suppressed_updates: list[tuple[int, int]] = []
    for detections in by_target.values():
        if len(detections) < 2:
            continue
        all_have_conf = all(row["confidence"] is not None for row in detections)
        model_specs = {(row["actual_model"], row["actual_parser_profile"]) for row in detections}
        comparable_conf = all_have_conf and len(model_specs) == 1

        if comparable_conf:
            ordered = sorted(
                detections,
                key=lambda row: (
                    -float(row["confidence"]),
                    int(row["touches_tile_edge"]),
                    -(float(row["w"]) * float(row["h"])),
                    int(row["tile_index"]),
                    int(row["detection_id"]),
                ),
            )
        else:
            ordered = sorted(
                detections,
                key=lambda row: (
                    int(row["touches_tile_edge"]),
                    -(float(row["w"]) * float(row["h"])),
                    int(row["tile_index"]),
                    int(row["detection_id"]),
                ),
            )

        winners: list[sqlite3.Row] = []
        for candidate in ordered:
            cand_box = (
                float(candidate["x"]),
                float(candidate["y"]),
                float(candidate["w"]),
                float(candidate["h"]),
            )
            winner_id: int | None = None
            for winner in winners:
                win_box = (
                    float(winner["x"]),
                    float(winner["y"]),
                    float(winner["w"]),
                    float(winner["h"]),
                )
                if compute_iou(cand_box, win_box) >= nms_iou:
                    winner_id = int(winner["detection_id"])
                    break
            if winner_id is not None:
                suppressed_updates.append((winner_id, int(candidate["detection_id"])))
            else:
                winners.append(candidate)

    if suppressed_updates:
        conn.executemany(
            "UPDATE detections SET suppressed_by = ? WHERE detection_id = ?",
            suppressed_updates,
        )


def aggregate_frame_judgments(
    conn: sqlite3.Connection,
    frame_id: int,
    snapshot: dict[str, Any],
) -> tuple[list[dict[str, Any]], int, int]:
    """Aggregate (frame_id, target_id) over the COMPLETE planned grid (selected_targets x tiles).

    Strictly reads via JOIN frame_batches fb ON fb.batch_id = j.batch_id AND fb.is_active = 1.
    Any missing (target_id, tile_index) row is treated as UNJUDGED.

    Returns (per_target_results, hit_target_count, has_partial_coverage).
    """
    num_tiles = _num_tiles_from_snapshot(snapshot)
    frozen_targets = snapshot.get("targets") or []

    rows = conn.execute(
        """
        SELECT j.tile_index, j.target_id, j.status, j.reason
        FROM target_view_judgments j
        JOIN frame_batches fb ON fb.batch_id = j.batch_id AND fb.is_active = 1
        WHERE j.frame_id = ?
        """,
        (frame_id,),
    ).fetchall()

    grid: dict[tuple[str, int], tuple[str, str | None]] = {
        (row["target_id"], int(row["tile_index"])): (row["status"], row["reason"])
        for row in rows
    }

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
            entry = grid.get((tid, tile_idx))
            if entry is None:
                view_status = "UNJUDGED"
                view_reason = "MISSING_VIEW"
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


def recompute_frame_aggregates(
    conn: sqlite3.Connection,
    frame_id: int,
    affected_target_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Synchronously recompute active-set NMS and frame coverage/inference aggregates."""
    frame_row = conn.execute(
        "SELECT frame_id, task_id FROM frames WHERE frame_id = ?",
        (frame_id,),
    ).fetchone()
    if frame_row is None:
        raise LookupError(f"Frame not found: {frame_id}")

    task_row = conn.execute(
        "SELECT snapshot_json FROM tasks WHERE task_id = ?",
        (frame_row["task_id"],),
    ).fetchone()
    snapshot = json.loads(task_row["snapshot_json"]) if task_row else {}
    nms_iou = float((snapshot.get("guardrails") or {}).get("nms_iou", 0.50))

    _recompute_active_nms(
        conn,
        frame_id,
        target_ids=affected_target_ids,
        nms_iou=nms_iou,
    )

    per_target, hit_target_count, has_partial_coverage = aggregate_frame_judgments(
        conn, frame_id, snapshot
    )

    batch_rows = conn.execute(
        "SELECT status FROM frame_batches WHERE frame_id = ? AND is_active = 1",
        (frame_id,),
    ).fetchall()
    statuses = [row["status"] for row in batch_rows]
    expected_batches = _num_tiles_from_snapshot(snapshot) * len(snapshot.get("batch_plan") or [])

    if not statuses:
        inference_status = "COMPLETE" if expected_batches == 0 else "PENDING"
    elif any(status == "RUNNING" for status in statuses):
        inference_status = "RUNNING"
    elif any(status == "PENDING" for status in statuses):
        if any(status in ("SUCCEEDED", "FAILED") for status in statuses):
            inference_status = "RUNNING"
        else:
            inference_status = "PENDING"
    elif len(statuses) == expected_batches and all(status == "SUCCEEDED" for status in statuses):
        inference_status = "COMPLETE"
    else:
        inference_status = "PARTIAL_FAILED"

    now = utc_now()
    conn.execute(
        """
        UPDATE frames
        SET inference_status = ?,
            has_partial_coverage = ?,
            hit_target_count = ?,
            updated_at = ?
        WHERE frame_id = ?
        """,
        (inference_status, has_partial_coverage, hit_target_count, now, frame_id),
    )

    return {
        "frame_id": frame_id,
        "inference_status": inference_status,
        "has_partial_coverage": has_partial_coverage,
        "hit_target_count": hit_target_count,
        "targets": per_target,
    }


def get_task_summary(conn: sqlite3.Connection, task_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if row is None:
        return None
    task = dict(row)
    snapshot = json.loads(task["snapshot_json"]) if task["snapshot_json"] else {}

    video_counts = {
        r["status"]: r["cnt"]
        for r in conn.execute(
            "SELECT status, COUNT(*) AS cnt FROM videos WHERE task_id = ? GROUP BY status",
            (task_id,),
        ).fetchall()
    }
    frame_counts = {
        r["preprocess_status"]: r["cnt"]
        for r in conn.execute(
            """
            SELECT preprocess_status, COUNT(*) AS cnt
            FROM frames WHERE task_id = ? GROUP BY preprocess_status
            """,
            (task_id,),
        ).fetchall()
    }
    batch_counts = {
        r["status"]: r["cnt"]
        for r in conn.execute(
            """
            SELECT fb.status, COUNT(*) AS cnt
            FROM frame_batches fb
            JOIN frames f ON f.frame_id = fb.frame_id
            WHERE fb.task_id = ? AND fb.is_active = 1 AND f.preprocess_status = 'RETAINED'
            GROUP BY fb.status
            """,
            (task_id,),
        ).fetchall()
    }
    videos = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM videos WHERE task_id = ? ORDER BY sort_order ASC",
            (task_id,),
        ).fetchall()
    ]

    return {
        "task_id": task["task_id"],
        "name": task["name"],
        "status": task["status"],
        "run_epoch": task["run_epoch"],
        "endpoint_ids": json.loads(task["endpoint_ids_json"]),
        "allow_mixed_endpoints": bool(task["allow_mixed_endpoints"]),
        "estimated_requests": task["estimated_requests"],
        "pause_reason": task["pause_reason"],
        "error_message": task["error_message"],
        "created_at": task["created_at"],
        "started_at": task["started_at"],
        "completed_at": task["completed_at"],
        "updated_at": task["updated_at"],
        "snapshot": snapshot,
        "counts": {
            "videos": video_counts,
            "frames": frame_counts,
            "batches": {
                "PENDING": batch_counts.get("PENDING", 0),
                "RUNNING": batch_counts.get("RUNNING", 0),
                "SUCCEEDED": batch_counts.get("SUCCEEDED", 0),
                "FAILED": batch_counts.get("FAILED", 0),
                "TOTAL": sum(batch_counts.values()),
            },
        },
        "videos": videos,
    }


def list_tasks(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT task_id FROM tasks ORDER BY created_at DESC, task_id DESC"
    ).fetchall()
    result: list[dict[str, Any]] = []
    for row in rows:
        summary = get_task_summary(conn, row["task_id"])
        if summary is not None:
            result.append(summary)
    return result


def list_task_frames(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    limit: int = 200,
    offset: int = 0,
) -> list[dict[str, Any]]:
    task_row = conn.execute(
        "SELECT snapshot_json FROM tasks WHERE task_id = ?", (task_id,)
    ).fetchone()
    if task_row is None:
        return []
    snapshot = json.loads(task_row["snapshot_json"]) if task_row["snapshot_json"] else {}

    rows = conn.execute(
        """
        SELECT f.*, v.source_path, v.sha256 AS video_sha256
        FROM frames f
        JOIN videos v ON v.video_id = f.video_id
        WHERE f.task_id = ? AND f.preprocess_status = 'RETAINED'
        ORDER BY f.frame_id ASC
        LIMIT ? OFFSET ?
        """,
        (task_id, limit, offset),
    ).fetchall()

    items: list[dict[str, Any]] = []
    for row in rows:
        per_target, hit_cnt, partial = aggregate_frame_judgments(conn, row["frame_id"], snapshot)
        items.append(
            {
                "frame_id": row["frame_id"],
                "task_id": row["task_id"],
                "video_id": row["video_id"],
                "source_path": row["source_path"],
                "video_sha256": row["video_sha256"],
                "frame_index_in_video": row["frame_index_in_video"],
                "file_name": row["file_name"],
                "target_t_ms": row["target_t_ms"],
                "actual_pts_ms": row["actual_pts_ms"],
                "width": row["width"],
                "height": row["height"],
                "preprocess_status": row["preprocess_status"],
                "inference_status": row["inference_status"],
                "result_revision": row["result_revision"],
                "has_partial_coverage": bool(partial),
                "hit_target_count": hit_cnt,
                "deleted_by_user": bool(row["deleted_by_user"]),
                "targets": per_target,
            }
        )
    return items


def get_frame_detail(
    conn: sqlite3.Connection,
    task_id: str,
    frame_id: int,
) -> dict[str, Any] | None:
    task_row = conn.execute(
        "SELECT snapshot_json FROM tasks WHERE task_id = ?", (task_id,)
    ).fetchone()
    if task_row is None:
        return None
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
        return None

    per_target, hit_cnt, partial = aggregate_frame_judgments(conn, frame_id, snapshot)

    det_rows = conn.execute(
        """
        SELECT d.detection_id, d.tile_index, d.batch_id, d.result_revision, d.target_id,
               d.x, d.y, d.w, d.h, d.confidence, d.touches_tile_edge,
               d.filtered_reason, d.suppressed_by, d.endpoint_id, d.created_at
        FROM detections d
        JOIN frame_batches fb ON fb.batch_id = d.batch_id AND fb.is_active = 1
        WHERE d.frame_id = ?
        ORDER BY d.detection_id ASC
        """,
        (frame_id,),
    ).fetchall()

    detections = [
        {
            **dict(det),
            "target_name": target_name_map.get(det["target_id"], det["target_id"]),
            "touches_tile_edge": bool(det["touches_tile_edge"]),
        }
        for det in det_rows
    ]

    batches = [
        {
            **dict(b),
            "target_ids": json.loads(b["target_ids_json"]),
        }
        for b in conn.execute(
            """
            SELECT batch_id, tile_index, batch_index, target_ids_json, result_revision,
                   lease_version, endpoint_id, actual_model, actual_parser_profile,
                   status, retry_count, reclaim_count, latency_ms, error_code, error_message,
                   finished_at
            FROM frame_batches
            WHERE frame_id = ? AND is_active = 1
            ORDER BY tile_index ASC, batch_index ASC
            """,
            (frame_id,),
        ).fetchall()
    ]

    return {
        "frame_id": row["frame_id"],
        "task_id": row["task_id"],
        "video_id": row["video_id"],
        "source_path": row["source_path"],
        "video_sha256": row["video_sha256"],
        "frame_index_in_video": row["frame_index_in_video"],
        "file_name": row["file_name"],
        "target_t_ms": row["target_t_ms"],
        "actual_pts_ms": row["actual_pts_ms"],
        "width": row["width"],
        "height": row["height"],
        "preprocess_status": row["preprocess_status"],
        "inference_status": row["inference_status"],
        "result_revision": row["result_revision"],
        "has_partial_coverage": bool(partial),
        "hit_target_count": hit_cnt,
        "deleted_by_user": bool(row["deleted_by_user"]),
        "targets": per_target,
        "detections": detections,
        "batches": batches,
    }


def build_task_labels_csv_rows(
    conn: sqlite3.Connection, task_id: str
) -> tuple[list[str], list[dict[str, str]]]:
    """Build strict 1/0/empty label rows for retained non-deleted frames of a task."""
    task_row = conn.execute(
        "SELECT snapshot_json FROM tasks WHERE task_id = ?", (task_id,)
    ).fetchone()
    if task_row is None:
        return [], []
    snapshot = json.loads(task_row["snapshot_json"]) if task_row["snapshot_json"] else {}
    frozen_targets = snapshot.get("targets") or []
    target_names = [str(t["name"]) for t in frozen_targets]
    columns = ["file_name", "video_id", "partial_coverage", *target_names]

    frame_rows = conn.execute(
        """
        SELECT frame_id, file_name, video_id
        FROM frames
        WHERE task_id = ? AND preprocess_status = 'RETAINED' AND deleted_by_user = 0
        ORDER BY frame_id ASC
        """,
        (task_id,),
    ).fetchall()

    output_rows: list[dict[str, str]] = []
    for frow in frame_rows:
        per_target, _, partial = aggregate_frame_judgments(conn, frow["frame_id"], snapshot)
        row_dict: dict[str, str] = {
            "file_name": frow["file_name"],
            "video_id": frow["video_id"],
            "partial_coverage": "1" if partial else "0",
        }
        for target_summary in per_target:
            row_dict[target_summary["name"]] = target_summary["csv_value"]
        output_rows.append(row_dict)

    return columns, output_rows
