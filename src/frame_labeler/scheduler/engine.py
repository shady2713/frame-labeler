"""Single-active task coordinator: preprocessing + concurrent multi-endpoint inference."""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import shutil
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from frame_labeler.config import Config, utc_now
from frame_labeler.db.connection import Database
from frame_labeler.db.repositories import get_setting, get_task_summary
from frame_labeler.inference.guardrails import (
    GuardrailConfig,
    ViewJudgment,
    build_tile_regions,
    evaluate_detection_batch,
)
from frame_labeler.inference.limiter import EndpointLimiterPool, TrafficClass
from frame_labeler.inference.openai_client import (
    OpenAIVisionClient,
    prepare_tile_image_url,
)
from frame_labeler.inference.parsers import ParserError, get_parser
from frame_labeler.inference.prompts import build_batch_prompt
from frame_labeler.media.extractor import (
    FrameExtractionError,
    build_frame_filename,
    compute_sample_timestamps_ms,
    extract_frame_to_tmp,
    persist_frame_immutable,
)
from frame_labeler.media.video_probe import (
    VideoProbeError,
    compute_file_fingerprint,
    probe_video,
    stat_matches,
    take_stat_snapshot,
    verify_source_unchanged,
)
from frame_labeler.scheduler.dispatcher import BatchDispatcher, BatchLease
from frame_labeler.scheduler.state_machine import TaskConflictError, TaskStateMachine
from frame_labeler.security.paths import PathAccessDenied, validate_video_file
from frame_labeler.security.secrets import SecretStore

logger = logging.getLogger(__name__)
MAX_FAILED_FRAMES_PER_VIDEO = 3


def _clear_tmp_dir(tmp_dir: Path) -> None:
    if not tmp_dir.exists():
        return
    for entry in tmp_dir.iterdir():
        try:
            if not entry.is_symlink() and entry.is_dir():
                shutil.rmtree(entry)
            else:
                entry.unlink(missing_ok=True)
        except OSError:
            pass


def _read_bound_api_key(config: Config, endpoint: dict[str, Any]) -> str | None:
    """Fail-closed bound reader for secrets.json when present; returns None if no key configured."""
    store = SecretStore(config.data_dir / "secrets.json")
    return store.get_bound_api_key(
        str(endpoint["endpoint_id"]),
        str(endpoint["base_url"]),
        int(endpoint.get("config_version", 1)),
    )


class TaskEngine:
    """Manages background execution of the single active frame-labeler task."""

    def __init__(
        self,
        config: Config,
        database: Database,
        *,
        openai_client: OpenAIVisionClient | None = None,
        dispatcher: BatchDispatcher | None = None,
        on_enospc: Callable[[], None] | None = None,
        api_key_provider: Callable[[dict[str, Any]], str | None] | None = None,
        limiter_pool: EndpointLimiterPool | None = None,
        ffmpeg_concurrency: int = 2,
    ) -> None:
        self.config = config
        self.database = database
        self.state_machine = TaskStateMachine(config, database)
        self.dispatcher = dispatcher or BatchDispatcher(database)
        self._owns_client = openai_client is None
        self.openai_client = openai_client or OpenAIVisionClient()
        self._on_enospc = on_enospc
        self._api_key_provider = api_key_provider or (
            lambda endpoint: _read_bound_api_key(self.config, endpoint)
        )
        self.limiter_pool = limiter_pool
        self._ffmpeg_sem = asyncio.Semaphore(max(1, ffmpeg_concurrency))
        self._runner_task: asyncio.Task[None] | None = None
        self._active_task_id: str | None = None
        self._active_run_epoch: int | None = None

    async def start_task(self, task_id: str) -> dict[str, Any]:
        summary, reset_cooldowns = self.state_machine.start_or_resume_task(
            task_id, action="start"
        )
        if reset_cooldowns:
            self.dispatcher.reset_endpoint_health(summary["endpoint_ids"])
        self._launch_runner(task_id, int(summary["run_epoch"]))
        return summary

    async def resume_task(self, task_id: str) -> dict[str, Any]:
        summary, reset_cooldowns = self.state_machine.start_or_resume_task(
            task_id, action="resume"
        )
        if reset_cooldowns:
            self.dispatcher.reset_endpoint_health(summary["endpoint_ids"])
        self._launch_runner(task_id, int(summary["run_epoch"]))
        return summary

    async def pause_task(self, task_id: str, *, reason: str = "USER_PAUSED") -> dict[str, Any]:
        summary = self.state_machine.pause_task(task_id, reason=reason)
        if self._active_task_id == task_id:
            await self.stop_active_runner()
        return summary

    async def cancel_task(self, task_id: str) -> dict[str, Any]:
        summary = self.state_machine.cancel_task(task_id)
        if self._active_task_id == task_id:
            await self.stop_active_runner()
        return summary

    def _launch_runner(self, task_id: str, run_epoch: int) -> None:
        self._active_task_id = task_id
        self._active_run_epoch = run_epoch
        self._runner_task = asyncio.create_task(
            self._run_task(task_id, run_epoch),
            name=f"frame-labeler-task-{task_id}",
        )

    async def stop_active_runner(self) -> None:
        runner = self._runner_task
        self._runner_task = None
        self._active_task_id = None
        self._active_run_epoch = None
        if runner is not None and not runner.done():
            runner.cancel()
            try:
                await runner
            except asyncio.CancelledError:
                pass

    async def wait_until_idle(self, timeout: float | None = None) -> None:
        runner = self._runner_task
        if runner is not None and not runner.done():
            await asyncio.wait_for(asyncio.shield(runner), timeout=timeout)

    async def shutdown(self) -> None:
        await self.stop_active_runner()
        if self._owns_client:
            await self.openai_client.aclose()

    def _is_epoch_active(
        self, task_id: str, run_epoch: int, expected_statuses: tuple[str, ...]
    ) -> bool:
        with self.database.read_snapshot() as conn:
            row = conn.execute(
                "SELECT status, run_epoch FROM tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        return (
            row is not None
            and row["run_epoch"] == run_epoch
            and row["status"] in expected_statuses
        )

    def _pause_for_low_disk_if_needed(self, task_id: str, run_epoch: int) -> bool:
        ok, _, _ = self.state_machine.check_disk_space()
        if ok:
            return False
        try:
            self.state_machine.pause_task(
                task_id, reason="LOW_DISK_SPACE", expected_run_epoch=run_epoch
            )
        except TaskConflictError:
            pass
        return True

    def _handle_enospc(self, task_id: str, run_epoch: int) -> None:
        _clear_tmp_dir(self.config.tmp_dir)
        if self._on_enospc is not None:
            self._on_enospc()
        try:
            self.state_machine.pause_task(task_id, reason="ENOSPC", expected_run_epoch=run_epoch)
        except Exception:
            logger.error("Failed to persist ENOSPC pause for task %s", task_id)

    async def _run_task(self, task_id: str, run_epoch: int) -> None:
        try:
            with self.database.read_snapshot() as conn:
                summary = get_task_summary(conn, task_id)
            if summary is None or summary["run_epoch"] != run_epoch:
                return

            snapshot = summary["snapshot"]

            if summary["status"] == "PREPROCESSING":
                still_running = await self._run_preprocessing(task_id, run_epoch, snapshot)
                if not still_running:
                    return
                if not self.state_machine.transition_preprocessing_to_running(
                    task_id, expected_run_epoch=run_epoch
                ):
                    return

            await self._run_inference_loop(task_id, run_epoch, snapshot)
        except asyncio.CancelledError:
            raise
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                self._handle_enospc(task_id, run_epoch)
            else:
                logger.exception("Task %s failed with OSError", task_id)
                self.state_machine.fail_task(
                    task_id, expected_run_epoch=run_epoch, error_message=str(exc)
                )
        except Exception as exc:
            logger.exception("Task %s failed unexpectedly", task_id)
            self.state_machine.fail_task(
                task_id, expected_run_epoch=run_epoch, error_message=str(exc)
            )
        finally:
            if self._active_task_id == task_id and self._active_run_epoch == run_epoch:
                self._active_task_id = None
                self._active_run_epoch = None

    async def _run_preprocessing(
        self, task_id: str, run_epoch: int, snapshot: dict[str, Any]
    ) -> bool:
        frame_interval_sec = float(snapshot.get("frame_interval_sec", 2.0))
        tile_mode = str(snapshot.get("tile_mode", "FULL"))
        tile_overlap = float(snapshot.get("tile_overlap", 0.15))
        batch_plan = snapshot.get("batch_plan") or []

        with self.database.read_snapshot() as conn:
            allowed_roots = get_setting(conn, "allowed_video_roots", [])
            videos = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM videos WHERE task_id = ? ORDER BY sort_order ASC",
                    (task_id,),
                ).fetchall()
            ]

        seen_sha256: set[str] = {
            v["sha256"]
            for v in videos
            if v["sha256"] and v["status"] in ("EXTRACTING", "DONE")
        }

        for video in videos:
            if not self._is_epoch_active(task_id, run_epoch, ("PREPROCESSING",)):
                return False
            if self._pause_for_low_disk_if_needed(task_id, run_epoch):
                return False

            if video["status"] not in ("PENDING", "PROBING", "EXTRACTING"):
                continue

            video_id = str(video["video_id"])
            source_path = Path(video["source_path"])

            try:
                real_video_path = validate_video_file(source_path, allowed_roots)
            except (PathAccessDenied, FileNotFoundError, ValueError) as exc:
                self._mark_video_status(
                    video_id,
                    "SOURCE_CHANGED" if video["sha256"] else "PROBE_FAILED",
                    str(exc),
                )
                continue

            # Probe if not probed yet; verify unchanged if resuming an EXTRACTING video.
            if video["sha256"] is None or video["duration_ms"] is None:
                self._mark_video_status(video_id, "PROBING", None)
                try:
                    fingerprint = await asyncio.to_thread(compute_file_fingerprint, real_video_path)
                except (OSError, VideoProbeError) as exc:
                    self._mark_video_status(video_id, "PROBE_FAILED", str(exc))
                    continue

                if fingerprint.sha256 in seen_sha256:
                    self._save_video_fingerprint(
                        video_id, fingerprint, status="DUPLICATE_VIDEO"
                    )
                    continue

                try:
                    probe = await probe_video(real_video_path, semaphore=self._ffmpeg_sem)
                except VideoProbeError as exc:
                    self._save_video_fingerprint(
                        video_id,
                        fingerprint,
                        status="PROBE_FAILED",
                        error_message=str(exc),
                    )
                    continue

                seen_sha256.add(fingerprint.sha256)
                self._save_video_probe(video_id, fingerprint, probe)
                video = {
                    **video,
                    "file_dev": fingerprint.file_dev,
                    "file_ino": fingerprint.file_ino,
                    "file_size_bytes": fingerprint.file_size_bytes,
                    "mtime_ns": fingerprint.mtime_ns,
                    "sha256": fingerprint.sha256,
                    "sample_sha256": fingerprint.sample_sha256,
                    "stream_index": probe.stream_index,
                    "stream_start_ms": probe.stream_start_ms,
                    "duration_ms": probe.duration_ms,
                    "status": "EXTRACTING",
                }
            else:
                unchanged = await asyncio.to_thread(
                    verify_source_unchanged,
                    real_video_path,
                    expected_dev=video["file_dev"],
                    expected_ino=video["file_ino"],
                    expected_size=video["file_size_bytes"],
                    expected_mtime_ns=video["mtime_ns"],
                    expected_sample_sha256=video["sample_sha256"],
                    expected_sha256=video["sha256"],
                )
                if not unchanged:
                    self._mark_video_status(video_id, "SOURCE_CHANGED", "源视频文件已变更")
                    continue

            timestamps_ms = compute_sample_timestamps_ms(
                int(video["duration_ms"]), frame_interval_sec
            )
            failed_count = int(video["failed_frame_count"] or 0)
            video_aborted = False

            for frame_idx, target_t_ms in enumerate(timestamps_ms):
                if not self._is_epoch_active(task_id, run_epoch, ("PREPROCESSING",)):
                    return False
                if self._pause_for_low_disk_if_needed(task_id, run_epoch):
                    return False

                frame_id, file_name, existing_status = self._reserve_or_reuse_frame(
                    task_id=task_id,
                    video_id=video_id,
                    video_sha256=str(video["sha256"]),
                    frame_index_in_video=frame_idx,
                    target_t_ms=target_t_ms,
                )
                if existing_status in ("RETAINED", "SKIPPED_BLANK", "DUPLICATE", "MISSING_FILE"):
                    continue

                pre_unchanged = await asyncio.to_thread(
                    verify_source_unchanged,
                    real_video_path,
                    expected_dev=video["file_dev"],
                    expected_ino=video["file_ino"],
                    expected_size=video["file_size_bytes"],
                    expected_mtime_ns=video["mtime_ns"],
                    expected_sample_sha256=video["sample_sha256"],
                    expected_sha256=video["sha256"],
                )
                if not pre_unchanged:
                    self._mark_video_status(video_id, "SOURCE_CHANGED", "抽帧前校验源视频已变更")
                    video_aborted = True
                    break

                try:
                    pre_stat = take_stat_snapshot(real_video_path)
                except OSError as exc:
                    self._mark_video_status(
                        video_id, "SOURCE_CHANGED", f"抽帧前读取源视频状态失败: {exc}"
                    )
                    video_aborted = True
                    break
                tmp_jpg = self.config.tmp_dir / f"{task_id}_{frame_id}_{uuid.uuid4().hex[:8]}.jpg"

                try:
                    extracted = await extract_frame_to_tmp(
                        video_path=real_video_path,
                        stream_index=int(video["stream_index"]),
                        target_t_ms=target_t_ms,
                        stream_start_ms=int(video["stream_start_ms"] or 0),
                        tmp_jpg_path=tmp_jpg,
                        semaphore=self._ffmpeg_sem,
                    )
                except OSError as exc:
                    if exc.errno == errno.ENOSPC:
                        raise
                    failed_count = self._record_frame_extract_failure(
                        video_id, frame_id, failed_count
                    )
                    if failed_count >= MAX_FAILED_FRAMES_PER_VIDEO:
                        self._mark_video_status(video_id, "ERROR", f"连续抽帧失败: {exc}")
                        video_aborted = True
                        break
                    continue
                except FrameExtractionError as exc:
                    failed_count = self._record_frame_extract_failure(
                        video_id, frame_id, failed_count
                    )
                    if failed_count >= MAX_FAILED_FRAMES_PER_VIDEO:
                        self._mark_video_status(video_id, "ERROR", str(exc))
                        video_aborted = True
                        break
                    continue

                # Post-extraction stat verification against in-place source replacement.
                try:
                    post_stat = take_stat_snapshot(real_video_path)
                except OSError:
                    post_stat = None
                if post_stat is None or not stat_matches(
                    post_stat,
                    pre_stat.file_dev,
                    pre_stat.file_ino,
                    pre_stat.file_size_bytes,
                    pre_stat.mtime_ns,
                ):
                    tmp_jpg.unlink(missing_ok=True)
                    self._mark_video_status(video_id, "SOURCE_CHANGED", "抽帧期间源视频被替换")
                    video_aborted = True
                    break

                dest_path = self.config.frames_dir / task_id / file_name
                try:
                    await asyncio.to_thread(persist_frame_immutable, extracted.tmp_path, dest_path)
                except OSError as exc:
                    extracted.tmp_path.unlink(missing_ok=True)
                    if exc.errno == errno.ENOSPC:
                        raise
                    failed_count = self._record_frame_extract_failure(
                        video_id, frame_id, failed_count
                    )
                    if failed_count >= MAX_FAILED_FRAMES_PER_VIDEO:
                        self._mark_video_status(video_id, "ERROR", f"落盘失败: {exc}")
                        video_aborted = True
                        break
                    continue

                num_tiles = len(
                    build_tile_regions(
                        extracted.width, extracted.height, tile_mode, tile_overlap
                    )
                )
                self._commit_retained_frame_and_batches(
                    task_id=task_id,
                    frame_id=frame_id,
                    width=extracted.width,
                    height=extracted.height,
                    actual_pts_ms=extracted.actual_pts_ms,
                    num_tiles=num_tiles,
                    batch_plan=batch_plan,
                )

            if not video_aborted:
                self._mark_video_status(video_id, "DONE", None)

        return self._is_epoch_active(task_id, run_epoch, ("PREPROCESSING",))

    def _mark_video_status(self, video_id: str, status: str, error_message: str | None) -> None:
        now = utc_now()
        with self.database.write_tx() as conn:
            conn.execute(
                """
                UPDATE videos
                SET status = ?, error_message = ?, updated_at = ?
                WHERE video_id = ?
                """,
                (status, error_message, now, video_id),
            )

    def _save_video_fingerprint(
        self,
        video_id: str,
        fingerprint: Any,
        *,
        status: str,
        error_message: str | None = None,
    ) -> None:
        now = utc_now()
        with self.database.write_tx() as conn:
            conn.execute(
                """
                UPDATE videos
                SET file_dev = ?, file_ino = ?, file_size_bytes = ?, mtime_ns = ?,
                    sha256 = ?, sample_sha256 = ?, status = ?, error_message = ?,
                    updated_at = ?
                WHERE video_id = ?
                """,
                (
                    fingerprint.file_dev,
                    fingerprint.file_ino,
                    fingerprint.file_size_bytes,
                    fingerprint.mtime_ns,
                    fingerprint.sha256,
                    fingerprint.sample_sha256,
                    status,
                    error_message,
                    now,
                    video_id,
                ),
            )

    def _save_video_probe(self, video_id: str, fingerprint: Any, probe: Any) -> None:
        now = utc_now()
        with self.database.write_tx() as conn:
            conn.execute(
                """
                UPDATE videos
                SET file_dev = ?, file_ino = ?, file_size_bytes = ?, mtime_ns = ?,
                    sha256 = ?, sample_sha256 = ?, stream_index = ?, stream_start_ms = ?,
                    duration_ms = ?, raw_width = ?, raw_height = ?, fps = ?,
                    rotation_deg = ?, status = 'EXTRACTING', error_message = NULL,
                    updated_at = ?
                WHERE video_id = ?
                """,
                (
                    fingerprint.file_dev,
                    fingerprint.file_ino,
                    fingerprint.file_size_bytes,
                    fingerprint.mtime_ns,
                    fingerprint.sha256,
                    fingerprint.sample_sha256,
                    probe.stream_index,
                    probe.stream_start_ms,
                    probe.duration_ms,
                    probe.raw_width,
                    probe.raw_height,
                    probe.fps,
                    probe.rotation_deg,
                    now,
                    video_id,
                ),
            )

    def _reserve_or_reuse_frame(
        self,
        *,
        task_id: str,
        video_id: str,
        video_sha256: str,
        frame_index_in_video: int,
        target_t_ms: int,
    ) -> tuple[int, str, str]:
        """Reuse existing frame_id on retry without colliding on UNIQUE(video_id, frame_index)."""
        now = utc_now()
        with self.database.write_tx() as conn:
            existing = conn.execute(
                """
                SELECT frame_id, file_name, preprocess_status
                FROM frames
                WHERE video_id = ? AND frame_index_in_video = ?
                """,
                (video_id, frame_index_in_video),
            ).fetchone()
            if existing is not None:
                frame_id = int(existing["frame_id"])
                status = str(existing["preprocess_status"])
                expected_name = build_frame_filename(video_sha256, frame_id, target_t_ms)
                if (
                    status in ("PENDING", "EXTRACT_FAILED")
                    and existing["file_name"] != expected_name
                ):
                    conn.execute(
                        "UPDATE frames SET file_name = ?, updated_at = ? WHERE frame_id = ?",
                        (expected_name, now, frame_id),
                    )
                    return frame_id, expected_name, status
                return frame_id, str(existing["file_name"]), status

            temp_name = f"pending_{video_id}_{frame_index_in_video}_{uuid.uuid4().hex[:8]}"
            cursor = conn.execute(
                """
                INSERT INTO frames (
                    task_id, video_id, frame_index_in_video, file_name, target_t_ms,
                    preprocess_status, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, 'PENDING', ?, ?)
                """,
                (task_id, video_id, frame_index_in_video, temp_name, target_t_ms, now, now),
            )
            frame_id = int(cursor.lastrowid)
            final_name = build_frame_filename(video_sha256, frame_id, target_t_ms)
            conn.execute(
                "UPDATE frames SET file_name = ?, updated_at = ? WHERE frame_id = ?",
                (final_name, now, frame_id),
            )
            return frame_id, final_name, "PENDING"

    def _record_frame_extract_failure(
        self, video_id: str, frame_id: int, prev_failed_count: int
    ) -> int:
        now = utc_now()
        new_count = prev_failed_count + 1
        with self.database.write_tx() as conn:
            conn.execute(
                """
                UPDATE frames
                SET preprocess_status = 'EXTRACT_FAILED', updated_at = ?
                WHERE frame_id = ?
                """,
                (now, frame_id),
            )
            conn.execute(
                """
                UPDATE videos
                SET failed_frame_count = ?, updated_at = ?
                WHERE video_id = ?
                """,
                (new_count, now, video_id),
            )
        return new_count

    def _commit_retained_frame_and_batches(
        self,
        *,
        task_id: str,
        frame_id: int,
        width: int,
        height: int,
        actual_pts_ms: int | None,
        num_tiles: int,
        batch_plan: list[dict[str, Any]],
    ) -> None:
        now = utc_now()
        with self.database.write_tx() as conn:
            rev_row = conn.execute(
                "SELECT result_revision FROM frames WHERE frame_id = ?",
                (frame_id,),
            ).fetchone()
            revision = int(rev_row["result_revision"]) if rev_row else 1
            conn.execute(
                """
                UPDATE frames
                SET width = ?, height = ?, actual_pts_ms = ?,
                    preprocess_status = 'RETAINED',
                    inference_status = ?,
                    updated_at = ?
                WHERE frame_id = ?
                """,
                (
                    width,
                    height,
                    actual_pts_ms,
                    "COMPLETE" if not batch_plan else "PENDING",
                    now,
                    frame_id,
                ),
            )
            rows_to_insert = [
                (
                    task_id,
                    frame_id,
                    tile_idx,
                    int(entry["batch_index"]),
                    json.dumps(entry["target_ids"], ensure_ascii=False),
                    revision,
                    now,
                    now,
                )
                for tile_idx in range(num_tiles)
                for entry in batch_plan
            ]
            if rows_to_insert:
                conn.executemany(
                    """
                    INSERT OR IGNORE INTO frame_batches (
                        task_id, frame_id, tile_index, batch_index, target_ids_json,
                        result_revision, is_active, lease_version, status,
                        retry_count, reclaim_count, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, 1, 0, 'PENDING', 0, 0, ?, ?)
                    """,
                    rows_to_insert,
                )

    async def _run_inference_loop(
        self, task_id: str, run_epoch: int, snapshot: dict[str, Any]
    ) -> None:
        endpoints = snapshot.get("endpoints") or []
        endpoint_ids = [str(ep["endpoint_id"]) for ep in endpoints]
        endpoint_by_id = {str(ep["endpoint_id"]): ep for ep in endpoints}
        targets_by_id = {str(t["target_id"]): t for t in (snapshot.get("targets") or [])}
        tile_mode = str(snapshot.get("tile_mode", "FULL"))
        tile_overlap = float(snapshot.get("tile_overlap", 0.15))
        max_retries = int(snapshot.get("max_retries", 2))
        cooldown_sec = float(snapshot.get("endpoint_cooldown_sec", 60))
        coord_space = str(snapshot.get("coord_space", "normalized"))
        raw_gr = snapshot.get("guardrails") or {}
        guardrail_config = GuardrailConfig(
            min_box_px=float(raw_gr.get("min_box_px", 8.0)),
            max_box_coverage=float(raw_gr.get("max_box_coverage", 0.95)),
            full_tile_coverage=float(raw_gr.get("full_tile_coverage", 0.95)),
            coord_space=coord_space,
        )

        # Keep track of active asyncio attempt tasks; cancel cleanly if paused/cancelled.
        in_flight: set[asyncio.Task[None]] = set()
        per_endpoint_in_flight: dict[str, int] = {eid: 0 for eid in endpoint_ids}
        wake_event = asyncio.Event()

        def _on_attempt_done(done_task: asyncio.Task[None], eid: str) -> None:
            in_flight.discard(done_task)
            per_endpoint_in_flight[eid] = max(0, per_endpoint_in_flight[eid] - 1)
            wake_event.set()

        async def _execute_attempt(lease: BatchLease, endpoint: dict[str, Any]) -> None:
            try:
                await self._execute_single_lease(
                    lease=lease,
                    endpoint=endpoint,
                    targets_by_id=targets_by_id,
                    tile_mode=tile_mode,
                    tile_overlap=tile_overlap,
                    guardrail_config=guardrail_config,
                    max_retries=max_retries,
                    cooldown_sec=cooldown_sec,
                )
            finally:
                self.dispatcher.release_lease_tracking(lease)

        active_limiter_eids: list[str] = []
        try:
            if self.limiter_pool is not None:
                for eid in endpoint_ids:
                    ep = endpoint_by_id[eid]
                    max_conc = max(1, int(ep.get("max_concurrency", 4)))
                    self.limiter_pool.set_limit(eid, max_conc)
                    self.limiter_pool.set_main_task_active(True, endpoint_id=eid)
                    active_limiter_eids.append(eid)

            while self._is_epoch_active(task_id, run_epoch, ("RUNNING",)):
                if self._pause_for_low_disk_if_needed(task_id, run_epoch):
                    return

                dispatched_any = False
                for eid in endpoint_ids:
                    ep = endpoint_by_id[eid]
                    max_conc = max(1, int(ep.get("max_concurrency", 4)))
                    while per_endpoint_in_flight[eid] < max_conc:
                        lease = self.dispatcher.acquire_lease(
                            task_id=task_id,
                            expected_run_epoch=run_epoch,
                            endpoint_snapshot=ep,
                        )
                        if lease is None:
                            break
                        dispatched_any = True
                        per_endpoint_in_flight[eid] += 1
                        attempt_task = asyncio.create_task(_execute_attempt(lease, ep))
                        in_flight.add(attempt_task)
                        attempt_task.add_done_callback(
                            lambda t, ep_id=eid: _on_attempt_done(t, ep_id)
                        )
                        if lease.is_half_open_probe:
                            break

                if dispatched_any:
                    await asyncio.sleep(0)
                    continue

                if not self.dispatcher.any_endpoint_available(endpoint_ids):
                    final = self.state_machine.complete_task(
                        task_id, expected_run_epoch=run_epoch
                    )
                    if final is not None:
                        return
                    try:
                        self.state_machine.pause_task(
                            task_id,
                            reason="ALL_ENDPOINTS_UNAVAILABLE",
                            expected_run_epoch=run_epoch,
                        )
                    except TaskConflictError:
                        pass
                    return

                if not in_flight:
                    final = self.state_machine.complete_task(
                        task_id, expected_run_epoch=run_epoch
                    )
                    if final is not None:
                        return

                    # Remaining pending batches wait briefly (e.g. half-open probe completing).
                    await asyncio.sleep(0.05)
                    continue

                wake_event.clear()
                try:
                    await asyncio.wait_for(wake_event.wait(), timeout=0.25)
                except asyncio.TimeoutError:
                    pass
        finally:
            if in_flight:
                for task in list(in_flight):
                    task.cancel()
                await asyncio.gather(*in_flight, return_exceptions=True)
            if self.limiter_pool is not None:
                for eid in active_limiter_eids:
                    self.limiter_pool.set_main_task_active(False, endpoint_id=eid)

    async def _execute_single_lease(
        self,
        *,
        lease: BatchLease,
        endpoint: dict[str, Any],
        targets_by_id: dict[str, dict[str, Any]],
        tile_mode: str,
        tile_overlap: float,
        guardrail_config: GuardrailConfig,
        max_retries: int,
        cooldown_sec: float,
    ) -> None:
        with self.database.read_snapshot() as conn:
            frame_row = conn.execute(
                "SELECT file_name, width, height FROM frames WHERE frame_id = ?",
                (lease.frame_id,),
            ).fetchone()
        if frame_row is None or not frame_row["width"] or not frame_row["height"]:
            self.dispatcher.commit_failure_or_retry(
                lease,
                error_code="MISSING_FRAME",
                error_message="帧记录或尺寸缺失",
                max_retries=0,
                record_endpoint_failure=False,
            )
            return

        frame_w = int(frame_row["width"])
        frame_h = int(frame_row["height"])
        frame_path = self.config.frames_dir / lease.task_id / str(frame_row["file_name"])
        regions = build_tile_regions(frame_w, frame_h, tile_mode, tile_overlap)
        tile = regions[lease.tile_index]

        batch_targets = [
            targets_by_id[tid] for tid in lease.target_ids if tid in targets_by_id
        ]
        target_names = [str(t["name"]) for t in batch_targets]
        mode = str(endpoint["mode"])
        parser_profile = str(endpoint["parser_profile"])
        max_image_edge = int(endpoint.get("max_image_edge", 0))
        timeout_sec = float(endpoint.get("timeout_sec", 60))

        try:
            api_key = self._api_key_provider(endpoint)
        except Exception as exc:
            self.dispatcher.handle_endpoint_fault(
                lease,
                error_code="CREDENTIAL_MISMATCH",
                error_message=str(exc),
                cooldown_sec=cooldown_sec,
            )
            return

        try:
            image_url, sent_size = await asyncio.to_thread(
                prepare_tile_image_url,
                frame_path,
                tile,
                max_image_edge=max_image_edge,
            )
        except OSError as exc:
            self.dispatcher.commit_failure_or_retry(
                lease,
                error_code="MISSING_FILE",
                error_message=f"读取保留帧失败: {exc}",
                max_retries=0,
                record_endpoint_failure=False,
            )
            return

        prompt = build_batch_prompt(
            batch_targets,
            mode=mode,
            parser_profile=parser_profile,
            coord_space=guardrail_config.coord_space,
        )

        endpoint_id = str(endpoint["endpoint_id"])
        max_conc = max(1, int(endpoint.get("max_concurrency", 4)))
        if self.limiter_pool is not None:
            async with self.limiter_pool.acquire(endpoint_id, max_conc, TrafficClass.MAIN_TASK):
                call_result = await self.openai_client.call_vision(
                    base_url=str(endpoint["base_url"]),
                    model=str(endpoint["model"]),
                    image_url=image_url,
                    prompt=prompt,
                    timeout_sec=timeout_sec,
                    api_key=api_key,
                )
        else:
            call_result = await self.openai_client.call_vision(
                base_url=str(endpoint["base_url"]),
                model=str(endpoint["model"]),
                image_url=image_url,
                prompt=prompt,
                timeout_sec=timeout_sec,
                api_key=api_key,
            )

        if not call_result.ok:
            err_code = call_result.error_code or "REQUEST_ERROR"
            err_msg = call_result.error_message or "请求失败"
            if err_code in ("CONNECTION_ERROR", "HTTP_429"):
                self.dispatcher.handle_endpoint_fault(
                    lease,
                    error_code=err_code,
                    error_message=err_msg,
                    cooldown_sec=cooldown_sec,
                )
            elif err_code == "TIMEOUT":
                self.dispatcher.reclaim_single_attempt_timeout(
                    lease,
                    max_retries=max_retries,
                    error_message=err_msg,
                    cooldown_sec=cooldown_sec,
                )
            else:
                self.dispatcher.commit_failure_or_retry(
                    lease,
                    error_code=err_code,
                    error_message=err_msg,
                    max_retries=max_retries,
                    raw_response_excerpt=call_result.raw_response_excerpt,
                    record_endpoint_failure=(err_code == "HTTP_5XX"),
                    cooldown_sec=cooldown_sec,
                )
            return

        try:
            parser = get_parser(parser_profile)
            parsed = parser.parse(call_result.content or "", target_names)
        except ParserError as exc:
            self.dispatcher.commit_failure_or_retry(
                lease,
                error_code="PARSE_ERROR",
                error_message=str(exc),
                max_retries=max_retries,
                raw_response_excerpt=call_result.raw_response_excerpt,
                record_endpoint_failure=False,
            )
            return

        if parsed.mode == "CLASSIFICATION":
            name_to_id = {str(t["name"]): str(t["target_id"]) for t in batch_targets}
            judgments = [
                ViewJudgment(
                    target_id=name_to_id[name],
                    status="POSITIVE" if present else "NEGATIVE",
                    reason=None,
                )
                for name, present in (parsed.classifications or {}).items()
            ]
            detections = []
        else:
            detections, judgments = evaluate_detection_batch(
                parsed.detections,
                batch_targets=batch_targets,
                tile=tile,
                sent_size=sent_size,
                frame_size=(frame_w, frame_h),
                config=guardrail_config,
            )

        self.dispatcher.commit_success(
            lease,
            actual_model=str(endpoint["model"]),
            actual_parser_profile=parser_profile,
            latency_ms=call_result.latency_ms,
            prompt_tokens=call_result.prompt_tokens,
            completion_tokens=call_result.completion_tokens,
            raw_response_excerpt=call_result.raw_response_excerpt,
            detections=detections,
            judgments=judgments,
        )
