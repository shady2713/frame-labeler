"""Single-active task state machine backed by uq_tasks_single_active and run_epoch."""

from __future__ import annotations

import json
import shutil
import sqlite3
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from frame_labeler.config import BYTES_PER_GB, DEFAULT_MIN_FREE_DISK_GB, Config, utc_now
from frame_labeler.db.connection import Database
from frame_labeler.db.repositories import (
    get_setting,
    get_task_summary,
    recompute_frame_aggregates,
)

ACTIVE_TASK_STATUSES = ("PREPROCESSING", "RUNNING")
QUIESCENT_TASK_STATUSES = ("PAUSED", "COMPLETED", "COMPLETED_WITH_FAILURES")
TERMINAL_TASK_STATUSES = ("COMPLETED", "COMPLETED_WITH_FAILURES", "CANCELLED", "FAILED")


class TaskNotFoundError(LookupError):
    error_code = "NOT_FOUND"


class TaskConflictError(RuntimeError):
    error_code = "CONFLICT"


class LowDiskSpaceError(RuntimeError):
    error_code = "LOW_DISK_SPACE"


class InvalidTaskConfigError(ValueError):
    error_code = "BAD_REQUEST"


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

    def start_or_resume_task(self, task_id: str, *, action: str) -> tuple[dict[str, Any], bool]:
        """Atomically transition QUEUED/PAUSED -> PREPROCESSING/RUNNING enforcing single-active."""
        if action not in ("start", "resume"):
            raise ValueError(f"Unsupported action: {action}")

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
                "SELECT status, run_epoch FROM tasks WHERE task_id = ?",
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

    def delete_task(self, task_id: str) -> None:
        with self.database.write_tx() as conn:
            row = conn.execute(
                "SELECT task_id, status FROM tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if row is None:
                raise TaskNotFoundError(f"任务不存在: {task_id}")
            if row["status"] in ACTIVE_TASK_STATUSES:
                raise TaskConflictError("运行中的任务无法删除，请先暂停或取消")
            conn.execute("DELETE FROM tasks WHERE task_id = ?", (task_id,))

        task_frames_dir = self.config.frames_dir / task_id
        if task_frames_dir.exists() and not task_frames_dir.is_symlink():
            shutil.rmtree(task_frames_dir, ignore_errors=True)
