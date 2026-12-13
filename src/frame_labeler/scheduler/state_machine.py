"""Single-active task state machine backed by uq_tasks_single_active and run_epoch."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import threading
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from frame_labeler.config import BYTES_PER_GB, DEFAULT_MIN_FREE_DISK_GB, Config, utc_now
from frame_labeler.db.connection import Database
from frame_labeler.db.repositories import (
    TILE_COUNTS,
    get_setting,
    get_targets_by_ids,
    get_task_summary,
    is_frame_plan_terminal_complete,
    planned_batch_keys_from_snapshot,
    recompute_frame_aggregates,
)
from frame_labeler.scheduler.batching import plan_appended_targets

ACTIVE_TASK_STATUSES = ("PREPROCESSING", "RUNNING")
QUIESCENT_TASK_STATUSES = ("PAUSED", "COMPLETED", "COMPLETED_WITH_FAILURES")
TERMINAL_TASK_STATUSES = ("COMPLETED", "COMPLETED_WITH_FAILURES", "CANCELLED", "FAILED")


def _safe_path_component(value: str) -> bool:
    return (
        isinstance(value, str)
        and value not in ("", ".", "..")
        and "/" not in value
        and "\\" not in value
        and "\0" not in value
        and Path(value).name == value
    )


class TaskNotFoundError(LookupError):
    error_code = "NOT_FOUND"


class TaskConflictError(RuntimeError):
    error_code = "CONFLICT"


class LowDiskSpaceError(RuntimeError):
    error_code = "LOW_DISK_SPACE"


class InvalidTaskConfigError(ValueError):
    error_code = "BAD_REQUEST"


class ServiceShuttingDownError(RuntimeError):
    error_code = "SERVICE_UNAVAILABLE"


@dataclass(frozen=True)
class FrameCleanupResult:
    task_id: str
    cleanup_status: str
    remaining_path: str | None = None
    error: str | None = None


class TaskStateMachine:
    """Authoritative transactional state transitions for single-active tasks."""

    def __init__(self, config: Config, database: Database) -> None:
        self.config = config
        self.database = database

    def check_disk_space(self) -> tuple[bool, float, float]:
        with self.database.read_snapshot() as conn:
            min_gb = float(get_setting(conn, "min_free_disk_gb", DEFAULT_MIN_FREE_DISK_GB))
        free_bytes = shutil.disk_usage(self.config.data_dir).free
        free_gb = free_bytes / BYTES_PER_GB
        return free_gb >= min_gb, free_gb, min_gb

    def create_task(
        self,
        *,
        name: str,
        snapshot: dict[str, Any],
        endpoint_ids: Sequence[str],
        allow_mixed_endpoints: bool,
        estimated_requests: int,
        video_paths: Sequence[Path],
    ) -> dict[str, Any]:
        if not name.strip():
            raise InvalidTaskConfigError("任务名称不能为空")
        if not video_paths:
            raise InvalidTaskConfigError("至少需要选择 1 个有效视频文件")

        task_id = f"task_{uuid.uuid4().hex[:12]}"
        now = utc_now()
        with self.database.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO tasks (
                    task_id, name, status, run_epoch, snapshot_json, endpoint_ids_json,
                    allow_mixed_endpoints, estimated_requests, created_at, updated_at
                )
                VALUES (?, ?, 'QUEUED', 0, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    name.strip(),
                    json.dumps(snapshot, ensure_ascii=False),
                    json.dumps(list(endpoint_ids), ensure_ascii=False),
                    1 if allow_mixed_endpoints else 0,
                    int(estimated_requests),
                    now,
                    now,
                ),
            )
            for sort_order, path in enumerate(video_paths):
                video_id = f"vid_{uuid.uuid4().hex[:12]}"
                conn.execute(
                    """
                    INSERT INTO videos (
                        video_id, task_id, sort_order, source_path, status,
                        created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, 'PENDING', ?, ?)
                    """,
                    (video_id, task_id, sort_order, str(path), now, now),
                )
            summary = get_task_summary(conn, task_id)
        assert summary is not None
        return summary

    def start_or_resume_task(
        self, task_id: str, *, action: str, enospc_active: bool = False
    ) -> tuple[dict[str, Any], bool]:
        """Atomically transition QUEUED/PAUSED -> PREPROCESSING/RUNNING enforcing single-active."""
        if action not in ("start", "resume"):
            raise ValueError(f"Unsupported action: {action}")

        if enospc_active:
            raise LowDiskSpaceError("磁盘已满（ENOSPC），请清理空间后再启动或继续任务")

        ok, free_gb, min_gb = self.check_disk_space()
        if not ok:
            raise LowDiskSpaceError(
                f"磁盘可用空间不足（当前 {free_gb:.2f} GB，阈值 {min_gb:.2f} GB），无法启动任务"
            )

        expected_status = "QUEUED" if action == "start" else "PAUSED"
        now = utc_now()

        with self.database.write_tx() as conn:
            row = conn.execute(
                "SELECT task_id, status, run_epoch, pause_reason FROM tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if row is None:
                raise TaskNotFoundError(f"任务不存在: {task_id}")
            if row["status"] != expected_status:
                raise TaskConflictError(
                    f"任务当前状态为 {row['status']}，不允许执行 {action}"
                )

            pending_videos = conn.execute(
                """
                SELECT COUNT(*) FROM videos
                WHERE task_id = ? AND status IN ('PENDING', 'PROBING', 'EXTRACTING')
                """,
                (task_id,),
            ).fetchone()[0]
            next_status = "PREPROCESSING" if pending_videos > 0 else "RUNNING"

            try:
                updated = conn.execute(
                    """
                    UPDATE tasks
                    SET status = ?,
                        run_epoch = run_epoch + 1,
                        pause_reason = NULL,
                        error_message = NULL,
                        started_at = COALESCE(started_at, ?),
                        updated_at = ?
                    WHERE task_id = ? AND status = ?
                    """,
                    (next_status, now, now, task_id, expected_status),
                ).rowcount
            except sqlite3.IntegrityError as exc:
                raise TaskConflictError(
                    "已有其他正在执行的任务，同一时刻仅允许运行 1 个任务"
                ) from exc

            if updated != 1:
                raise TaskConflictError("任务状态已变更，请刷新后重试")

            reset_cooldowns = row["pause_reason"] == "ALL_ENDPOINTS_UNAVAILABLE"
            summary = get_task_summary(conn, task_id)

        assert summary is not None
        return summary, reset_cooldowns

    def transition_preprocessing_to_running(
        self, task_id: str, *, expected_run_epoch: int
    ) -> bool:
        now = utc_now()
        with self.database.write_tx() as conn:
            rowcount = conn.execute(
                """
                UPDATE tasks
                SET status = 'RUNNING', updated_at = ?
                WHERE task_id = ? AND status = 'PREPROCESSING' AND run_epoch = ?
                """,
                (now, task_id, expected_run_epoch),
            ).rowcount
        return rowcount == 1

    def pause_task(
        self,
        task_id: str,
        *,
        reason: str = "USER_PAUSED",
        expected_run_epoch: int | None = None,
    ) -> dict[str, Any]:
        """Pause an active task, advance run_epoch, and bulk-reclaim its RUNNING batches."""
        now = utc_now()
        with self.database.write_tx() as conn:
            row = conn.execute(
                "SELECT task_id, status, run_epoch FROM tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if row is None:
                raise TaskNotFoundError(f"任务不存在: {task_id}")
            if row["status"] not in ACTIVE_TASK_STATUSES:
                raise TaskConflictError(f"任务当前状态为 {row['status']}，无法暂停")
            if expected_run_epoch is not None and row["run_epoch"] != expected_run_epoch:
                raise TaskConflictError("任务执行代次已变更，跳过暂停")

            if expected_run_epoch is not None:
                updated = conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'PAUSED',
                        pause_reason = ?,
                        run_epoch = run_epoch + 1,
                        updated_at = ?
                    WHERE task_id = ?
                      AND status IN ('PREPROCESSING', 'RUNNING')
                      AND run_epoch = ?
                    """,
                    (reason, now, task_id, expected_run_epoch),
                ).rowcount
            else:
                updated = conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'PAUSED',
                        pause_reason = ?,
                        run_epoch = run_epoch + 1,
                        updated_at = ?
                    WHERE task_id = ?
                      AND status IN ('PREPROCESSING', 'RUNNING')
                    """,
                    (reason, now, task_id),
                ).rowcount

            if updated != 1:
                raise TaskConflictError("任务状态已变更，无法暂停")

            conn.execute(
                """
                UPDATE frame_batches
                SET status = 'PENDING',
                    lease_version = lease_version + 1,
                    attempt_id = NULL,
                    endpoint_id = NULL,
                    leased_at = NULL,
                    reclaim_count = reclaim_count + 1,
                    updated_at = ?
                WHERE task_id = ?
                  AND status = 'RUNNING'
                  AND is_active = 1
                """,
                (now, task_id),
            )
            summary = get_task_summary(conn, task_id)

        assert summary is not None
        return summary

    def cancel_task(self, task_id: str) -> dict[str, Any]:
        now = utc_now()
        with self.database.write_tx() as conn:
            row = conn.execute(
                "SELECT task_id, status FROM tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if row is None:
                raise TaskNotFoundError(f"任务不存在: {task_id}")
            if row["status"] in TERMINAL_TASK_STATUSES:
                raise TaskConflictError(f"任务已处于终态 {row['status']}，无法取消")

            conn.execute(
                """
                UPDATE tasks
                SET status = 'CANCELLED',
                    run_epoch = run_epoch + 1,
                    completed_at = ?,
                    updated_at = ?
                WHERE task_id = ?
                """,
                (now, now, task_id),
            )
            conn.execute(
                """
                UPDATE frame_batches
                SET status = 'PENDING',
                    lease_version = lease_version + 1,
                    attempt_id = NULL,
                    endpoint_id = NULL,
                    leased_at = NULL,
                    reclaim_count = reclaim_count + 1,
                    updated_at = ?
                WHERE task_id = ?
                  AND status = 'RUNNING'
                  AND is_active = 1
                """,
                (now, task_id),
            )
            summary = get_task_summary(conn, task_id)

        assert summary is not None
        return summary

    def complete_task(self, task_id: str, *, expected_run_epoch: int) -> str | None:
        """Finalize a RUNNING task once all active retained-frame batches are terminal."""
        now = utc_now()
        with self.database.write_tx() as conn:
            row = conn.execute(
                "SELECT status, run_epoch, snapshot_json FROM tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if row is None or row["status"] != "RUNNING" or row["run_epoch"] != expected_run_epoch:
                return None

            remaining = conn.execute(
                """
                SELECT COUNT(*)
                FROM frame_batches fb
                JOIN frames f ON f.frame_id = fb.frame_id
                WHERE fb.task_id = ?
                  AND fb.is_active = 1
                  AND f.preprocess_status = 'RETAINED'
                  AND fb.status IN ('PENDING', 'RUNNING')
                """,
                (task_id,),
            ).fetchone()[0]
            if remaining > 0:
                return None

            snapshot = json.loads(row["snapshot_json"]) if row["snapshot_json"] else {}
            planned_keys = planned_batch_keys_from_snapshot(snapshot)
            retained_frame_ids = [
                int(frow["frame_id"])
                for frow in conn.execute(
                    """
                    SELECT frame_id
                    FROM frames
                    WHERE task_id = ? AND preprocess_status = 'RETAINED'
                    """,
                    (task_id,),
                ).fetchall()
            ]
            if retained_frame_ids:
                active_rows = conn.execute(
                    """
                    SELECT fb.frame_id, fb.tile_index, fb.batch_index, fb.status
                    FROM frame_batches fb
                    JOIN frames f ON f.frame_id = fb.frame_id
                    WHERE fb.task_id = ?
                      AND fb.is_active = 1
                      AND f.preprocess_status = 'RETAINED'
                    """,
                    (task_id,),
                ).fetchall()
                batches_by_frame: dict[int, list[tuple[int, int, str]]] = {
                    fid: [] for fid in retained_frame_ids
                }
                for brow in active_rows:
                    batches_by_frame[int(brow["frame_id"])].append(
                        (int(brow["tile_index"]), int(brow["batch_index"]), str(brow["status"]))
                    )
                for fid in retained_frame_ids:
                    if not is_frame_plan_terminal_complete(batches_by_frame[fid], planned_keys):
                        return None

            failed_batches = conn.execute(
                """
                SELECT COUNT(*)
                FROM frame_batches fb
                JOIN frames f ON f.frame_id = fb.frame_id
                WHERE fb.task_id = ?
                  AND fb.is_active = 1
                  AND f.preprocess_status = 'RETAINED'
                  AND fb.status = 'FAILED'
                """,
                (task_id,),
            ).fetchone()[0]
            failed_videos = conn.execute(
                """
                SELECT COUNT(*) FROM videos
                WHERE task_id = ?
                  AND status IN ('PROBE_FAILED', 'SOURCE_CHANGED', 'ERROR')
                """,
                (task_id,),
            ).fetchone()[0]
            failed_frames = conn.execute(
                """
                SELECT COUNT(*) FROM frames
                WHERE task_id = ?
                  AND preprocess_status IN ('EXTRACT_FAILED', 'MISSING_FILE')
                """,
                (task_id,),
            ).fetchone()[0]

            final_status = (
                "COMPLETED_WITH_FAILURES"
                if (failed_batches > 0 or failed_videos > 0 or failed_frames > 0)
                else "COMPLETED"
            )
            updated = conn.execute(
                """
                UPDATE tasks
                SET status = ?,
                    run_epoch = run_epoch + 1,
                    completed_at = ?,
                    updated_at = ?
                WHERE task_id = ? AND status = 'RUNNING' AND run_epoch = ?
                """,
                (final_status, now, now, task_id, expected_run_epoch),
            ).rowcount
        return final_status if updated == 1 else None

    def fail_task(
        self, task_id: str, *, expected_run_epoch: int, error_message: str
    ) -> bool:
        now = utc_now()
        with self.database.write_tx() as conn:
            updated = conn.execute(
                """
                UPDATE tasks
                SET status = 'FAILED',
                    error_message = ?,
                    run_epoch = run_epoch + 1,
                    completed_at = ?,
                    updated_at = ?
                WHERE task_id = ?
                  AND status IN ('PREPROCESSING', 'RUNNING')
                  AND run_epoch = ?
                """,
                (error_message, now, now, task_id, expected_run_epoch),
            ).rowcount
            if updated == 1:
                conn.execute(
                    """
                    UPDATE frame_batches
                    SET status = 'PENDING',
                        lease_version = lease_version + 1,
                        attempt_id = NULL,
                        endpoint_id = NULL,
                        leased_at = NULL,
                        reclaim_count = reclaim_count + 1,
                        updated_at = ?
                    WHERE task_id = ?
                      AND status = 'RUNNING'
                      AND is_active = 1
                    """,
                    (now, task_id),
                )
        return updated == 1

    def retry_failed_batches(self, task_id: str) -> tuple[dict[str, Any], int]:
        """Supersede active FAILED batches in quiescent states and recompute frame aggregates."""
        now = utc_now()
        with self.database.write_tx() as conn:
            task = conn.execute(
                "SELECT task_id, status FROM tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if task is None:
                raise TaskNotFoundError(f"任务不存在: {task_id}")
            if task["status"] not in QUIESCENT_TASK_STATUSES:
                raise TaskConflictError(
                    f"任务当前状态为 {task['status']}，仅停稳态允许重试失败批次"
                )

            failed_rows = conn.execute(
                """
                SELECT fb.batch_id, fb.frame_id, fb.tile_index, fb.batch_index,
                       fb.target_ids_json, fb.result_revision
                FROM frame_batches fb
                JOIN frames f ON f.frame_id = fb.frame_id
                WHERE fb.task_id = ?
                  AND fb.is_active = 1
                  AND fb.status = 'FAILED'
                  AND f.preprocess_status = 'RETAINED'
                ORDER BY fb.frame_id ASC, fb.tile_index ASC, fb.batch_index ASC
                """,
                (task_id,),
            ).fetchall()

            if not failed_rows:
                summary = get_task_summary(conn, task_id)
                assert summary is not None
                return summary, 0

            affected_frames: dict[int, list[sqlite3.Row]] = {}
            for row in failed_rows:
                affected_frames.setdefault(int(row["frame_id"]), []).append(row)

            retried_count = 0
            for frame_id, rows in affected_frames.items():
                current_rev = conn.execute(
                    "SELECT result_revision FROM frames WHERE frame_id = ?",
                    (frame_id,),
                ).fetchone()["result_revision"]
                next_rev = int(current_rev) + 1
                conn.execute(
                    "UPDATE frames SET result_revision = ?, updated_at = ? WHERE frame_id = ?",
                    (next_rev, now, frame_id),
                )
                affected_targets: set[str] = set()
                for row in rows:
                    # Preserve original FAILED status for audit; only deactivate.
                    conn.execute(
                        """
                        UPDATE frame_batches
                        SET is_active = 0, superseded_at = ?, updated_at = ?
                        WHERE batch_id = ? AND is_active = 1
                        """,
                        (now, now, row["batch_id"]),
                    )
                    conn.execute(
                        """
                        INSERT INTO frame_batches (
                            task_id, frame_id, tile_index, batch_index, target_ids_json,
                            result_revision, is_active, lease_version, status,
                            retry_count, reclaim_count, created_at, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, 1, 0, 'PENDING', 0, 0, ?, ?)
                        """,
                        (
                            task_id,
                            frame_id,
                            row["tile_index"],
                            row["batch_index"],
                            row["target_ids_json"],
                            next_rev,
                            now,
                            now,
                        ),
                    )
                    affected_targets.update(json.loads(row["target_ids_json"]))
                    retried_count += 1

                recompute_frame_aggregates(conn, frame_id, sorted(affected_targets))

            if task["status"] in ("COMPLETED", "COMPLETED_WITH_FAILURES"):
                conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'PAUSED',
                        pause_reason = 'RETRY_FAILED_PENDING',
                        completed_at = NULL,
                        updated_at = ?
                    WHERE task_id = ?
                    """,
                    (now, task_id),
                )

            summary = get_task_summary(conn, task_id)

        assert summary is not None
        return summary, retried_count

    def append_targets(
        self, task_id: str, target_ids: Sequence[str]
    ) -> tuple[dict[str, Any], int, int]:
        """Idempotently append new targets in quiescent states without re-slicing old batches."""
        unique_ids = list(dict.fromkeys(str(tid) for tid in target_ids if str(tid)))
        if not unique_ids:
            raise InvalidTaskConfigError("至少需要提供 1 个目标 ID")

        now = utc_now()
        with self.database.write_tx() as conn:
            task = conn.execute(
                """
                SELECT task_id, status, snapshot_json, estimated_requests
                FROM tasks
                WHERE task_id = ?
                """,
                (task_id,),
            ).fetchone()
            if task is None:
                raise TaskNotFoundError(f"任务不存在: {task_id}")
            if task["status"] not in QUIESCENT_TASK_STATUSES:
                raise TaskConflictError(
                    f"任务当前状态为 {task['status']}，仅停稳态允许追加目标"
                )

            snapshot = json.loads(task["snapshot_json"]) if task["snapshot_json"] else {}
            existing_targets = snapshot.get("targets") or ()
            existing_ids = {str(t["target_id"]) for t in existing_targets}
            existing_names = {str(t["name"]).strip() for t in existing_targets}
            db_targets = get_targets_by_ids(conn, unique_ids)
            found_ids = {str(t["target_id"]) for t in db_targets}
            missing = [tid for tid in unique_ids if tid not in found_ids]
            if missing:
                raise InvalidTaskConfigError(f"存在未找到的目标 ID: {missing}")

            archived_new = [
                str(t["name"])
                for t in db_targets
                if int(t.get("archived", 0)) == 1 and str(t["target_id"]) not in existing_ids
            ]
            if archived_new:
                raise InvalidTaskConfigError(f"已归档目标无法追加至任务: {archived_new}")

            seen_new_names: set[str] = set()
            duplicate_names: list[str] = []
            for target_row in db_targets:
                tid = str(target_row["target_id"])
                if tid in existing_ids:
                    continue
                target_name = str(target_row["name"]).strip()
                if target_name in existing_names or target_name in seen_new_names:
                    duplicate_names.append(target_name)
                else:
                    seen_new_names.add(target_name)
            if duplicate_names:
                raise InvalidTaskConfigError(
                    f"追加的目标名称与任务已冻结目标重名或重复: {sorted(set(duplicate_names))}"
                )

            updated_snapshot, added_targets, added_batches = plan_appended_targets(
                snapshot, db_targets
            )
            if not added_targets:
                summary = get_task_summary(conn, task_id)
                assert summary is not None
                return summary, 0, 0

            num_tiles = TILE_COUNTS.get(str(updated_snapshot.get("tile_mode", "FULL")), 1)
            retained_rows = conn.execute(
                """
                SELECT frame_id, result_revision
                FROM frames
                WHERE task_id = ? AND preprocess_status = 'RETAINED'
                ORDER BY frame_id ASC
                """,
                (task_id,),
            ).fetchall()

            added_batch_rows_count = 0
            added_target_ids = [str(t["target_id"]) for t in added_targets]
            new_estimated = int(task["estimated_requests"] or 0) + (
                len(retained_rows) * num_tiles * len(added_batches)
            )
            next_status = (
                "PAUSED"
                if task["status"] in ("COMPLETED", "COMPLETED_WITH_FAILURES")
                else task["status"]
            )
            next_pause_reason = (
                "TARGETS_APPENDED"
                if task["status"] in ("COMPLETED", "COMPLETED_WITH_FAILURES")
                else None
            )

            if next_pause_reason is not None:
                conn.execute(
                    """
                    UPDATE tasks
                    SET status = ?,
                        pause_reason = ?,
                        completed_at = NULL,
                        snapshot_json = ?,
                        estimated_requests = ?,
                        updated_at = ?
                    WHERE task_id = ?
                    """,
                    (
                        next_status,
                        next_pause_reason,
                        json.dumps(updated_snapshot, ensure_ascii=False),
                        new_estimated,
                        now,
                        task_id,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE tasks
                    SET snapshot_json = ?,
                        estimated_requests = ?,
                        updated_at = ?
                    WHERE task_id = ?
                    """,
                    (
                        json.dumps(updated_snapshot, ensure_ascii=False),
                        new_estimated,
                        now,
                        task_id,
                    ),
                )

            for frow in retained_rows:
                frame_id = int(frow["frame_id"])
                next_rev = int(frow["result_revision"]) + 1
                conn.execute(
                    "UPDATE frames SET result_revision = ?, updated_at = ? WHERE frame_id = ?",
                    (next_rev, now, frame_id),
                )
                batch_inserts = [
                    (
                        task_id,
                        frame_id,
                        tile_idx,
                        int(entry["batch_index"]),
                        json.dumps(entry["target_ids"], ensure_ascii=False),
                        next_rev,
                        now,
                        now,
                    )
                    for tile_idx in range(num_tiles)
                    for entry in added_batches
                ]
                if batch_inserts:
                    conn.executemany(
                        """
                        INSERT INTO frame_batches (
                            task_id, frame_id, tile_index, batch_index, target_ids_json,
                            result_revision, is_active, lease_version, status,
                            retry_count, reclaim_count, created_at, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, 1, 0, 'PENDING', 0, 0, ?, ?)
                        """,
                        batch_inserts,
                    )
                    added_batch_rows_count += len(batch_inserts)
                recompute_frame_aggregates(conn, frame_id, added_target_ids)

            summary = get_task_summary(conn, task_id)

        assert summary is not None
        return summary, len(added_targets), added_batch_rows_count

    def rerun_endpoint(self, task_id: str, endpoint_id: str) -> tuple[dict[str, Any], int]:
        """Supersede active batches produced by endpoint_id and synchronously recompute NMS."""
        clean_ep_id = str(endpoint_id or "").strip()
        if not clean_ep_id:
            raise InvalidTaskConfigError("必须指定要重跑的模型节点 ID")

        now = utc_now()
        with self.database.write_tx() as conn:
            task = conn.execute(
                """
                SELECT task_id, status, endpoint_ids_json, snapshot_json
                FROM tasks
                WHERE task_id = ?
                """,
                (task_id,),
            ).fetchone()
            if task is None:
                raise TaskNotFoundError(f"任务不存在: {task_id}")
            if task["status"] not in QUIESCENT_TASK_STATUSES:
                raise TaskConflictError(
                    f"任务当前状态为 {task['status']}，仅停稳态允许按节点重跑"
                )

            known_eids = set(json.loads(task["endpoint_ids_json"] or "[]"))
            snapshot = json.loads(task["snapshot_json"]) if task["snapshot_json"] else {}
            for ep in snapshot.get("endpoints") or ():
                if isinstance(ep, Mapping) and ep.get("endpoint_id"):
                    known_eids.add(str(ep["endpoint_id"]))

            target_rows = conn.execute(
                """
                SELECT fb.batch_id, fb.frame_id, fb.tile_index, fb.batch_index,
                       fb.target_ids_json, fb.result_revision
                FROM frame_batches fb
                JOIN frames f ON f.frame_id = fb.frame_id
                WHERE fb.task_id = ?
                  AND fb.is_active = 1
                  AND fb.endpoint_id = ?
                  AND fb.status IN ('SUCCEEDED', 'FAILED')
                  AND f.preprocess_status = 'RETAINED'
                ORDER BY fb.frame_id ASC, fb.tile_index ASC, fb.batch_index ASC
                """,
                (task_id, clean_ep_id),
            ).fetchall()

            if not target_rows:
                if clean_ep_id not in known_eids:
                    has_any_hist = conn.execute(
                        """
                        SELECT 1 FROM frame_batches
                        WHERE task_id = ? AND endpoint_id = ?
                        LIMIT 1
                        """,
                        (task_id, clean_ep_id),
                    ).fetchone()
                    if has_any_hist is None:
                        raise InvalidTaskConfigError(f"该任务不包含模型节点: {clean_ep_id}")
                summary = get_task_summary(conn, task_id)
                assert summary is not None
                return summary, 0

            affected_frames: dict[int, list[sqlite3.Row]] = {}
            for row in target_rows:
                affected_frames.setdefault(int(row["frame_id"]), []).append(row)

            rerun_count = 0
            for frame_id, rows in affected_frames.items():
                current_rev = conn.execute(
                    "SELECT result_revision FROM frames WHERE frame_id = ?",
                    (frame_id,),
                ).fetchone()["result_revision"]
                next_rev = int(current_rev) + 1
                conn.execute(
                    "UPDATE frames SET result_revision = ?, updated_at = ? WHERE frame_id = ?",
                    (next_rev, now, frame_id),
                )
                affected_targets: set[str] = set()
                for row in rows:
                    # Preserve original status (SUCCEEDED/FAILED) for audit; deactivate only.
                    conn.execute(
                        """
                        UPDATE frame_batches
                        SET is_active = 0, superseded_at = ?, updated_at = ?
                        WHERE batch_id = ? AND is_active = 1
                        """,
                        (now, now, row["batch_id"]),
                    )
                    conn.execute(
                        """
                        INSERT INTO frame_batches (
                            task_id, frame_id, tile_index, batch_index, target_ids_json,
                            result_revision, is_active, lease_version, status,
                            retry_count, reclaim_count, created_at, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, 1, 0, 'PENDING', 0, 0, ?, ?)
                        """,
                        (
                            task_id,
                            frame_id,
                            row["tile_index"],
                            row["batch_index"],
                            row["target_ids_json"],
                            next_rev,
                            now,
                            now,
                        ),
                    )
                    affected_targets.update(json.loads(row["target_ids_json"]))
                    rerun_count += 1

                # Synchronously recompute active-set NMS and frame summaries in the SAME tx.
                recompute_frame_aggregates(conn, frame_id, sorted(affected_targets))

            if task["status"] in ("COMPLETED", "COMPLETED_WITH_FAILURES"):
                conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'PAUSED',
                        pause_reason = 'RERUN_ENDPOINT_PENDING',
                        completed_at = NULL,
                        updated_at = ?
                    WHERE task_id = ?
                    """,
                    (now, task_id),
                )

            summary = get_task_summary(conn, task_id)

        assert summary is not None
        return summary, rerun_count

    def retry_failed_video(
        self, task_id: str, video_id: str
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Reset an ERROR video to PENDING/EXTRACTING in quiescent state without frame dupes."""
        clean_video_id = str(video_id or "").strip()
        if not clean_video_id:
            raise InvalidTaskConfigError("必须指定要重试的视频 ID")

        now = utc_now()
        with self.database.write_tx() as conn:
            task = conn.execute(
                "SELECT task_id, status FROM tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if task is None:
                raise TaskNotFoundError(f"任务不存在: {task_id}")
            if task["status"] not in QUIESCENT_TASK_STATUSES:
                raise TaskConflictError(
                    f"任务当前状态为 {task['status']}，仅停稳态允许重试失败视频"
                )

            video = conn.execute(
                "SELECT * FROM videos WHERE task_id = ? AND video_id = ?",
                (task_id, clean_video_id),
            ).fetchone()
            if video is None:
                raise TaskNotFoundError(f"视频不存在: {clean_video_id}")
            if str(video["status"]) != "ERROR":
                raise TaskConflictError(
                    f"视频当前状态为 {video['status']}，仅 ERROR 状态允许单独重试"
                )

            next_video_status = (
                "EXTRACTING"
                if video["sha256"] is not None and video["duration_ms"] is not None
                else "PENDING"
            )
            conn.execute(
                """
                UPDATE videos
                SET status = ?,
                    failed_frame_count = 0,
                    error_message = NULL,
                    updated_at = ?
                WHERE task_id = ? AND video_id = ?
                """,
                (next_video_status, now, task_id, clean_video_id),
            )

            if task["status"] in ("COMPLETED", "COMPLETED_WITH_FAILURES"):
                conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'PAUSED',
                        pause_reason = 'RETRY_VIDEO_PENDING',
                        completed_at = NULL,
                        updated_at = ?
                    WHERE task_id = ?
                    """,
                    (now, task_id),
                )

            updated_video = conn.execute(
                "SELECT * FROM videos WHERE task_id = ? AND video_id = ?",
                (task_id, clean_video_id),
            ).fetchone()
            summary = get_task_summary(conn, task_id)

        assert summary is not None and updated_video is not None
        return summary, dict(updated_video)

    def cleanup_task_frames_dir(self, task_id: str) -> FrameCleanupResult:
        """Remove frames/<task_id> safely while reporting any residual path or I/O failure."""
        if not _safe_path_component(task_id):
            return FrameCleanupResult(
                task_id=task_id,
                cleanup_status="FAILED",
                remaining_path=None,
                error="非法的任务目录名称",
            )

        frames_root = self.config.frames_dir
        task_frames_dir = frames_root / task_id
        try:
            if frames_root.is_symlink():
                return FrameCleanupResult(
                    task_id=task_id,
                    cleanup_status="FAILED",
                    remaining_path=str(task_frames_dir),
                    error="帧根目录为符号链接，拒绝执行清理",
                )

            if task_frames_dir.is_symlink():
                return FrameCleanupResult(
                    task_id=task_id,
                    cleanup_status="FAILED",
                    remaining_path=str(task_frames_dir),
                    error="任务帧目录为符号链接，已跳过删除以保护外部目标",
                )
            if not task_frames_dir.exists():
                return FrameCleanupResult(task_id=task_id, cleanup_status="CLEANED")

            resolved_root = frames_root.resolve()
            resolved_dir = task_frames_dir.resolve()
            if (
                os.path.commonpath([str(resolved_dir), str(resolved_root)]) != str(resolved_root)
                or resolved_dir == resolved_root
            ):
                return FrameCleanupResult(
                    task_id=task_id,
                    cleanup_status="FAILED",
                    remaining_path=str(task_frames_dir),
                    error="任务帧目录超出允许边界，拒绝执行清理",
                )

            errors: list[str] = []

            def _record_error(_func: Any, path: str, exc_info: Any) -> None:
                exc = (
                    exc_info[1]
                    if isinstance(exc_info, tuple) and len(exc_info) > 1
                    else exc_info
                )
                errors.append(f"{path}: {exc}")

            try:
                shutil.rmtree(task_frames_dir, onerror=_record_error)
            except OSError as exc:
                errors.append(f"{task_frames_dir}: {exc}")

            if task_frames_dir.exists() or errors:
                err_msg = "; ".join(errors[:5]) if errors else "物理帧目录清理后仍有残留"
                return FrameCleanupResult(
                    task_id=task_id,
                    cleanup_status="FAILED",
                    remaining_path=str(task_frames_dir),
                    error=err_msg,
                )

            return FrameCleanupResult(task_id=task_id, cleanup_status="CLEANED")
        except OSError as exc:
            return FrameCleanupResult(
                task_id=task_id,
                cleanup_status="FAILED",
                remaining_path=str(task_frames_dir),
                error=f"{task_frames_dir}: {exc}",
            )

    def delete_task(
        self,
        task_id: str,
        *,
        active_exports: Mapping[str, int] | None = None,
        active_exports_lock: threading.Lock | None = None,
        has_active_runner: Callable[[str], bool] | None = None,
    ) -> FrameCleanupResult:
        if not _safe_path_component(task_id):
            raise TaskNotFoundError(f"任务不存在: {task_id}")

        lock_ctx = active_exports_lock if active_exports_lock is not None else nullcontext()
        with lock_ctx:
            if active_exports and int(active_exports.get(task_id, 0)) > 0:
                raise TaskConflictError("该任务正在导出快照中，无法删除")
            if has_active_runner is not None and has_active_runner(task_id):
                raise TaskConflictError("任务执行器仍在运行或收尾中，请稍后再删除")

            with self.database.write_tx() as conn:
                if active_exports and int(active_exports.get(task_id, 0)) > 0:
                    raise TaskConflictError("该任务正在导出快照中，无法删除")
                if has_active_runner is not None and has_active_runner(task_id):
                    raise TaskConflictError("任务执行器仍在运行或收尾中，请稍后再删除")
                row = conn.execute(
                    "SELECT task_id, status FROM tasks WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                if row is None:
                    raise TaskNotFoundError(f"任务不存在: {task_id}")
                if row["status"] in ACTIVE_TASK_STATUSES:
                    raise TaskConflictError("运行中的任务无法删除，请先暂停或取消")
                conn.execute("DELETE FROM tasks WHERE task_id = ?", (task_id,))

        return self.cleanup_task_frames_dir(task_id)
