"""Single-active task coordinator: preprocessing + concurrent multi-endpoint inference."""

from __future__ import annotations

import asyncio
import base64
import errno
import inspect
import io
import json
import logging
import re
import shutil
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus

from PIL import Image

from frame_labeler.config import Config, utc_now
from frame_labeler.db.connection import Database
from frame_labeler.db.repositories import (
    get_endpoints_by_ids,
    get_setting,
    get_targets_by_ids,
    get_task_summary,
)
from frame_labeler.inference.guardrails import (
    GuardrailConfig,
    ViewJudgment,
    evaluate_detection_batch,
)
from frame_labeler.inference.limiter import EndpointLimiterPool, TrafficClass
from frame_labeler.inference.openai_client import OpenAIVisionClient
from frame_labeler.inference.parsers import ParserError, get_parser
from frame_labeler.inference.prompts import build_batch_prompt
from frame_labeler.media import video_probe
from frame_labeler.media.extractor import (
    FrameExtractionError,
    build_frame_filename,
    compute_sample_timestamps_ms,
    extract_frame_to_tmp,
    persist_frame_immutable,
)
from frame_labeler.media.filters import (
    BlankFilterConfig,
    BlankFilterResult,
    DedupConfig,
    DedupMatch,
    DHashDedupIndex,
    compute_dhash64,
    evaluate_blank_frame,
)
from frame_labeler.media.tiling import (
    NMSBox,
    TileSpec,
    build_tiles,
    prepare_view_image,
    run_cross_tile_nms,
)
from frame_labeler.media.video_probe import (
    VideoProbeError,
    compute_file_fingerprint,
    probe_video,
    take_stat_snapshot,
    verify_post_extract_stat,
    verify_source_unchanged,
)
from frame_labeler.scheduler.batching import (
    build_batch_plan,
    validate_task_endpoints,
)
from frame_labeler.scheduler.dispatcher import BatchDispatcher, BatchLease
from frame_labeler.scheduler.state_machine import (
    InvalidTaskConfigError,
    TaskConflictError,
    TaskStateMachine,
)
from frame_labeler.security.paths import (
    PathAccessDenied,
    collect_video_paths,
    validate_video_file,
)
from frame_labeler.security.secrets import SecretStore

logger = logging.getLogger(__name__)
MAX_FAILED_FRAMES_PER_VIDEO = 3
DEFAULT_DISK_CHECK_INTERVAL_SEC = 10.0


def _is_disk_full_error(exc: BaseException) -> bool:
    if isinstance(exc, OSError):
        return exc.errno == errno.ENOSPC
    if isinstance(exc, sqlite3.Error):
        return (
            getattr(exc, "sqlite_errorname", None) == "SQLITE_FULL"
            or str(exc) == "database or disk is full"
        )
    return False


_AUTH_HEADER_RE = re.compile(
    r"(?i)(\bauthorization['\"]?\s*[:=]\s*['\"]?\s*(?:(?:bearer|basic|token|api[-_]?key)\s+)?)([^\s'\",;\]\}]+)"
)
_BEARER_TOKEN_RE = re.compile(r"(?i)(\bbearer\s+)([^\s'\",;\]\}]+)")


def _scrub_secret_text(text: str | None, secret: str | None = None) -> str | None:
    if text is None:
        return None
    scrubbed = _AUTH_HEADER_RE.sub(r"\1***", text)
    scrubbed = _BEARER_TOKEN_RE.sub(r"\1***", scrubbed)
    if secret:
        variants: set[str] = {secret}
        variants.add(quote(secret, safe=""))
        variants.add(quote_plus(secret))
        variants.add(json.dumps(secret)[1:-1])
        for candidate in sorted((v for v in variants if v), key=len, reverse=True):
            if candidate in scrubbed:
                scrubbed = scrubbed.replace(candidate, "***")
    return scrubbed


def _analyze_extracted_frame(
    tmp_path: Path,
    blank_config: BlankFilterConfig,
) -> tuple[BlankFilterResult, str | None]:
    """Decode temp frame once to run M5 bad-frame filter and 64-bit dHash."""
    with Image.open(tmp_path) as opened:
        rgb = opened.convert("RGB")
    blank_res = evaluate_blank_frame(rgb, blank_config)
    dhash = None if blank_res.is_blank else compute_dhash64(rgb)
    return blank_res, dhash


def _prepare_tile_data_url(
    image_path: Path,
    tile: TileSpec,
    *,
    max_image_edge: int = 0,
) -> tuple[str, tuple[int, int]]:
    """Crop & optionally downscale tile via media.tiling.prepare_view_image and encode JPEG."""
    with Image.open(image_path) as opened:
        image = opened.convert("RGB")
    sent_image, sent_w, sent_h = prepare_view_image(image, tile, max_image_edge=max_image_edge)
    buffer = io.BytesIO()
    sent_image.save(buffer, format="JPEG", quality=92)
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{encoded}", (sent_w, sent_h)


def _encode_jpeg_file_data_url(image_path: Path) -> str:
    encoded = base64.b64encode(image_path.read_bytes()).decode("ascii")
    return f"data:image/jpeg;base64,{encoded}"


def _pick_evenly_spaced_items(items: Sequence[Any], limit: int) -> list[Any]:
    if limit <= 0 or not items:
        return []
    if len(items) <= limit:
        return list(items)
    if limit == 1:
        return [items[len(items) // 2]]
    step = (len(items) - 1) / (limit - 1)
    chosen_indices: list[int] = []
    seen: set[int] = set()
    for i in range(limit):
        idx = min(len(items) - 1, round(i * step))
        while idx in seen and idx + 1 < len(items):
            idx += 1
        seen.add(idx)
        chosen_indices.append(idx)
    return [items[idx] for idx in chosen_indices]


def _aggregate_in_memory_judgments(
    targets: Sequence[Mapping[str, Any]],
    view_grid: Mapping[tuple[str, int], tuple[str, str | None]],
    *,
    num_tiles: int,
) -> tuple[list[dict[str, Any]], int, bool]:
    per_target: list[dict[str, Any]] = []
    hit_target_count = 0
    frame_partial_coverage = False

    for target in targets:
        tid = str(target["target_id"])
        pos_cnt = 0
        neg_cnt = 0
        views: list[dict[str, Any]] = []
        reasons: set[str] = set()

        for tile_idx in range(num_tiles):
            entry = view_grid.get((tid, tile_idx))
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
                {"tile_index": tile_idx, "status": view_status, "reason": view_reason}
            )

        unjudged_cnt = num_tiles - pos_cnt - neg_cnt
        target_partial = unjudged_cnt > 0
        if target_partial:
            frame_partial_coverage = True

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
        enospc_provider: Callable[[], bool] | None = None,
        api_key_provider: Callable[[dict[str, Any]], str | None] | None = None,
        limiter_pool: EndpointLimiterPool | None = None,
        ffmpeg_concurrency: int = 2,
        disk_check_interval_sec: float = DEFAULT_DISK_CHECK_INTERVAL_SEC,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self.database = database
        self.state_machine = TaskStateMachine(config, database)
        self.dispatcher = dispatcher or BatchDispatcher(database)
        self._owns_client = openai_client is None
        self.openai_client = openai_client or OpenAIVisionClient()
        self._on_enospc = on_enospc
        self._enospc_provider = enospc_provider
        self._api_key_provider = api_key_provider or (
            lambda endpoint: _read_bound_api_key(self.config, endpoint)
        )
        self.limiter_pool = limiter_pool
        self._ffmpeg_sem = asyncio.Semaphore(max(1, ffmpeg_concurrency))
        self.disk_check_interval_sec = max(0.01, float(disk_check_interval_sec))
        self._monotonic = monotonic_fn
        self._runner_task: asyncio.Task[None] | None = None
        self._active_task_id: str | None = None
        self._active_run_epoch: int | None = None
        self._lifecycle_lock: asyncio.Lock | None = None
        self._lifecycle_lock_loop: asyncio.AbstractEventLoop | None = None
        self._runner_state_lock = threading.Lock()
        self._runners_by_task: dict[str, set[asyncio.Task[None]]] = {}

    def _get_lifecycle_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lifecycle_lock is None or self._lifecycle_lock_loop is not loop:
            self._lifecycle_lock = asyncio.Lock()
            self._lifecycle_lock_loop = loop
        return self._lifecycle_lock

    def has_active_runner(self, task_id: str) -> bool:
        with self._runner_state_lock:
            if (
                self._active_task_id == task_id
                and self._runner_task is not None
                and not self._runner_task.done()
            ):
                return True
            runners = self._runners_by_task.get(task_id)
            if not runners:
                return False
            return any(not runner.done() for runner in list(runners))

    def _limiter_accepts_owner(self) -> bool:
        if self.limiter_pool is None:
            return False
        fn = self.limiter_pool.set_main_task_active
        try:
            sig = inspect.signature(fn)
        except (TypeError, ValueError):
            return False
        return "owner" in sig.parameters or any(
            param.kind == inspect.Parameter.VAR_KEYWORD
            for param in sig.parameters.values()
        )

    def _set_limiter_main_active(
        self, active: bool, *, endpoint_id: str, owner: str
    ) -> None:
        if self.limiter_pool is None:
            return
        if self._limiter_accepts_owner():
            self.limiter_pool.set_main_task_active(active, endpoint_id=endpoint_id, owner=owner)
        else:
            self.limiter_pool.set_main_task_active(active, endpoint_id=endpoint_id)

    def _is_enospc_flagged(self) -> bool:
        return bool(self._enospc_provider()) if self._enospc_provider is not None else False

    async def start_task(self, task_id: str) -> dict[str, Any]:
        async with self._get_lifecycle_lock():
            summary, reset_cooldowns = self.state_machine.start_or_resume_task(
                task_id, action="start", enospc_active=self._is_enospc_flagged()
            )
            await self.stop_active_runner()
            self.dispatcher.clear_config_mismatch(summary["endpoint_ids"])
            self.dispatcher.clear_task_affinity(summary["endpoint_ids"])
            if reset_cooldowns:
                self.dispatcher.reset_endpoint_health(summary["endpoint_ids"])
            self._launch_runner(task_id, int(summary["run_epoch"]))
            return summary

    async def resume_task(self, task_id: str) -> dict[str, Any]:
        async with self._get_lifecycle_lock():
            summary, reset_cooldowns = self.state_machine.start_or_resume_task(
                task_id, action="resume", enospc_active=self._is_enospc_flagged()
            )
            await self.stop_active_runner()
            self.dispatcher.clear_config_mismatch(summary["endpoint_ids"])
            self.dispatcher.clear_task_affinity(summary["endpoint_ids"])
            if reset_cooldowns:
                self.dispatcher.reset_endpoint_health(summary["endpoint_ids"])
            self._launch_runner(task_id, int(summary["run_epoch"]))
            return summary

    async def pause_task(self, task_id: str, *, reason: str = "USER_PAUSED") -> dict[str, Any]:
        async with self._get_lifecycle_lock():
            summary = self.state_machine.pause_task(task_id, reason=reason)
            if self._active_task_id == task_id or self.has_active_runner(task_id):
                await self.stop_active_runner()
            return summary

    async def cancel_task(self, task_id: str) -> dict[str, Any]:
        async with self._get_lifecycle_lock():
            summary = self.state_machine.cancel_task(task_id)
            if self._active_task_id == task_id or self.has_active_runner(task_id):
                await self.stop_active_runner()
            return summary

    def _launch_runner(self, task_id: str, run_epoch: int) -> None:
        runner = asyncio.create_task(
            self._run_task(task_id, run_epoch),
            name=f"frame-labeler-task-{task_id}",
        )
        with self._runner_state_lock:
            self._active_task_id = task_id
            self._active_run_epoch = run_epoch
            self._runner_task = runner
            self._runners_by_task.setdefault(task_id, set()).add(runner)

        def _cleanup_runner_ref(done_runner: asyncio.Task[None], tid: str = task_id) -> None:
            with self._runner_state_lock:
                group = self._runners_by_task.get(tid)
                if group is not None:
                    group.discard(done_runner)
                    if not group:
                        self._runners_by_task.pop(tid, None)

        runner.add_done_callback(_cleanup_runner_ref)

    async def stop_active_runner(self) -> None:
        with self._runner_state_lock:
            runner = self._runner_task
            extra_runners = [
                r
                for group in self._runners_by_task.values()
                for r in group
                if r is not runner and not r.done()
            ]
        pending: list[asyncio.Task[None]] = []
        if runner is not None and not runner.done():
            pending.append(runner)
        pending.extend(extra_runners)
        for task in pending:
            task.cancel()
        for task in pending:
            try:
                await task
            except asyncio.CancelledError:
                pass
        with self._runner_state_lock:
            if self._runner_task is runner:
                self._runner_task = None
                self._active_task_id = None
                self._active_run_epoch = None

    async def wait_until_idle(self, timeout: float | None = None) -> None:
        runner = self._runner_task
        if runner is not None and not runner.done():
            await asyncio.wait_for(asyncio.shield(runner), timeout=timeout)

    async def shutdown(self) -> None:
        async with self._get_lifecycle_lock():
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
        except (OSError, sqlite3.Error) as exc:
            if _is_disk_full_error(exc):
                self._handle_enospc(task_id, run_epoch)
            else:
                logger.exception("Task %s failed with storage error", task_id)
                self.state_machine.fail_task(
                    task_id, expected_run_epoch=run_epoch, error_message=str(exc)
                )
        except Exception as exc:
            if _is_disk_full_error(exc):
                self._handle_enospc(task_id, run_epoch)
            else:
                logger.exception("Task %s failed unexpectedly", task_id)
                self.state_machine.fail_task(
                    task_id, expected_run_epoch=run_epoch, error_message=str(exc)
                )
        finally:
            with self._runner_state_lock:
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
        blank_config = BlankFilterConfig.from_settings(snapshot.get("blank_filter") or {})
        dedup_config = DedupConfig.from_settings(snapshot.get("dedup") or {})

        with self.database.read_snapshot() as conn:
            allowed_roots = get_setting(conn, "allowed_video_roots", [])
            videos = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM videos WHERE task_id = ? ORDER BY sort_order ASC",
                    (task_id,),
                ).fetchall()
            ]
            dedup_index: DHashDedupIndex | None = (
                DHashDedupIndex.from_database(
                    conn,
                    scope=dedup_config.scope,
                    task_id=task_id,
                    max_hamming=dedup_config.max_hamming,
                    version=dedup_config.version,
                )
                if dedup_config.enabled
                else None
            )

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

                verify_and_snap = getattr(video_probe, "verify_source_and_snapshot", None)
                if (
                    callable(verify_and_snap)
                    and take_stat_snapshot is video_probe.take_stat_snapshot
                    and verify_source_unchanged is video_probe.verify_source_unchanged
                ):
                    pre_stat = await asyncio.to_thread(
                        verify_and_snap,
                        real_video_path,
                        expected_dev=video["file_dev"],
                        expected_ino=video["file_ino"],
                        expected_size=video["file_size_bytes"],
                        expected_mtime_ns=video["mtime_ns"],
                        expected_sample_sha256=video["sample_sha256"],
                        expected_sha256=video["sha256"],
                    )
                    if pre_stat is None:
                        self._mark_video_status(
                            video_id, "SOURCE_CHANGED", "抽帧前校验源视频已变更"
                        )
                        video_aborted = True
                        break
                else:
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
                        self._mark_video_status(
                            video_id, "SOURCE_CHANGED", "抽帧前校验源视频已变更"
                        )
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
                extracted_tmp_path: Path | None = None
                try:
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

                    extracted_tmp_path = extracted.tmp_path

                    # Post-extraction stat + sample-hash verification against in-place replacement.
                    post_ok = await asyncio.to_thread(
                        verify_post_extract_stat,
                        real_video_path,
                        pre_stat,
                        expected_sample_sha256=video["sample_sha256"],
                    )
                    if not post_ok:
                        self._mark_video_status(video_id, "SOURCE_CHANGED", "抽帧期间源视频被替换")
                        video_aborted = True
                        break

                    # M5-04 bad-frame local-contrast filter + M5-05 64-bit dHash computation.
                    try:
                        blank_result, dhash = await asyncio.to_thread(
                            _analyze_extracted_frame,
                            extracted.tmp_path,
                            blank_config,
                        )
                    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
                        if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
                            raise
                        failed_count = self._record_frame_extract_failure(
                            video_id, frame_id, failed_count
                        )
                        if failed_count >= MAX_FAILED_FRAMES_PER_VIDEO:
                            self._mark_video_status(video_id, "ERROR", f"帧分析失败: {exc}")
                            video_aborted = True
                            break
                        continue

                    if blank_result.is_blank:
                        self._commit_skipped_blank_frame(
                            frame_id=frame_id,
                            width=extracted.width,
                            height=extracted.height,
                            actual_pts_ms=extracted.actual_pts_ms,
                            blank_result=blank_result,
                        )
                        continue

                    if dedup_index is not None and dhash is not None:
                        dup_match = dedup_index.find_match(dhash)
                        if dup_match is not None:
                            self._commit_duplicate_frame(
                                frame_id=frame_id,
                                width=extracted.width,
                                height=extracted.height,
                                actual_pts_ms=extracted.actual_pts_ms,
                                blank_result=blank_result,
                                dhash=dhash,
                                match=dup_match,
                            )
                            continue

                    dest_path = self.config.frames_dir / task_id / file_name
                    try:
                        await asyncio.to_thread(
                            persist_frame_immutable, extracted.tmp_path, dest_path
                        )
                    except OSError as exc:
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
                finally:
                    if extracted_tmp_path is not None and extracted_tmp_path != tmp_jpg:
                        extracted_tmp_path.unlink(missing_ok=True)
                    tmp_jpg.unlink(missing_ok=True)

                num_tiles = len(
                    build_tiles(
                        extracted.width, extracted.height, tile_mode, tile_overlap
                    )
                )
                self._commit_retained_frame_and_batches(
                    task_id=task_id,
                    frame_id=frame_id,
                    width=extracted.width,
                    height=extracted.height,
                    actual_pts_ms=extracted.actual_pts_ms,
                    blank_result=blank_result,
                    dhash=dhash,
                    dedup_version=dedup_config.version if dedup_config.enabled else None,
                    num_tiles=num_tiles,
                    batch_plan=batch_plan,
                )
                if dedup_index is not None and dhash is not None:
                    dedup_index.add(frame_id, file_name, dhash)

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

    def _commit_skipped_blank_frame(
        self,
        *,
        frame_id: int,
        width: int,
        height: int,
        actual_pts_ms: int | None,
        blank_result: BlankFilterResult,
    ) -> None:
        now = utc_now()
        with self.database.write_tx() as conn:
            conn.execute(
                """
                UPDATE frames
                SET width = ?, height = ?, actual_pts_ms = ?,
                    luma_mean = ?, luma_std = ?, luma_range = ?, blank_filter_version = ?,
                    preprocess_status = 'SKIPPED_BLANK',
                    updated_at = ?
                WHERE frame_id = ?
                """,
                (
                    width,
                    height,
                    actual_pts_ms,
                    blank_result.luma_mean,
                    blank_result.luma_std,
                    blank_result.luma_range,
                    blank_result.version,
                    now,
                    frame_id,
                ),
            )

    def _commit_duplicate_frame(
        self,
        *,
        frame_id: int,
        width: int,
        height: int,
        actual_pts_ms: int | None,
        blank_result: BlankFilterResult,
        dhash: str,
        match: DedupMatch,
    ) -> None:
        now = utc_now()
        with self.database.write_tx() as conn:
            conn.execute(
                """
                UPDATE frames
                SET width = ?, height = ?, actual_pts_ms = ?,
                    luma_mean = ?, luma_std = ?, luma_range = ?, blank_filter_version = ?,
                    dhash = ?, duplicate_of = ?, duplicate_of_file_name = ?,
                    dhash_distance = ?, dedup_version = ?,
                    preprocess_status = 'DUPLICATE',
                    updated_at = ?
                WHERE frame_id = ?
                """,
                (
                    width,
                    height,
                    actual_pts_ms,
                    blank_result.luma_mean,
                    blank_result.luma_std,
                    blank_result.luma_range,
                    blank_result.version,
                    dhash,
                    match.duplicate_of,
                    match.duplicate_of_file_name,
                    match.distance,
                    match.version,
                    now,
                    frame_id,
                ),
            )

    def _commit_retained_frame_and_batches(
        self,
        *,
        task_id: str,
        frame_id: int,
        width: int,
        height: int,
        actual_pts_ms: int | None,
        blank_result: BlankFilterResult | None = None,
        dhash: str | None = None,
        dedup_version: str | None = None,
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
                    luma_mean = ?, luma_std = ?, luma_range = ?, blank_filter_version = ?,
                    dhash = ?, dedup_version = ?,
                    preprocess_status = 'RETAINED',
                    inference_status = ?,
                    updated_at = ?
                WHERE frame_id = ?
                """,
                (
                    width,
                    height,
                    actual_pts_ms,
                    blank_result.luma_mean if blank_result is not None else None,
                    blank_result.luma_std if blank_result is not None else None,
                    blank_result.luma_range if blank_result is not None else None,
                    blank_result.version if blank_result is not None else None,
                    dhash,
                    dedup_version,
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

        enospc_hit = False

        async def _execute_attempt(lease: BatchLease, endpoint: dict[str, Any]) -> None:
            nonlocal enospc_hit
            attempt_secrets: list[str] = []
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
                    _secret_sink=attempt_secrets,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if _is_disk_full_error(exc):
                    enospc_hit = True
                    self._handle_enospc(task_id, run_epoch)
                    wake_event.set()
                    return
                secret_val = attempt_secrets[0] if attempt_secrets else None
                safe_msg = (
                    _scrub_secret_text(f"{type(exc).__name__}: {exc}", secret_val)
                    or type(exc).__name__
                )
                logger.error(
                    "Unhandled exception executing batch %s (endpoint=%s): %s",
                    lease.batch_id,
                    lease.endpoint_id,
                    safe_msg,
                )
                try:
                    self.dispatcher.commit_failure_or_retry(
                        lease,
                        error_code="INTERNAL_ERROR",
                        error_message=safe_msg[:500],
                        max_retries=max_retries,
                        record_endpoint_failure=False,
                    )
                except Exception as commit_exc:
                    if _is_disk_full_error(commit_exc):
                        enospc_hit = True
                        self._handle_enospc(task_id, run_epoch)
                        wake_event.set()
                    else:
                        logger.error(
                            "Failed to commit INTERNAL_ERROR for batch %s: %s",
                            lease.batch_id,
                            _scrub_secret_text(str(commit_exc), secret_val),
                        )
            finally:
                self.dispatcher.release_lease_tracking(lease)

        active_limiter_eids: list[str] = []
        owner_token = f"{task_id}:{run_epoch}"
        last_disk_check = -1e9
        try:
            if self.limiter_pool is not None:
                for eid in endpoint_ids:
                    ep = endpoint_by_id[eid]
                    max_conc = max(1, int(ep.get("max_concurrency", 4)))
                    self.limiter_pool.set_limit(eid, max_conc)
                    self._set_limiter_main_active(True, endpoint_id=eid, owner=owner_token)
                    active_limiter_eids.append(eid)

            while self._is_epoch_active(task_id, run_epoch, ("RUNNING",)):
                if enospc_hit or self._is_enospc_flagged():
                    if not enospc_hit:
                        self._handle_enospc(task_id, run_epoch)
                    return

                now_mono = self._monotonic()
                if now_mono - last_disk_check >= self.disk_check_interval_sec:
                    last_disk_check = now_mono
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

                if not self.dispatcher.any_endpoint_available(endpoint_ids, task_id=task_id):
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
            if self.limiter_pool is not None and active_limiter_eids:
                with self._runner_state_lock:
                    still_owner = (self._active_task_id, self._active_run_epoch) in (
                        (task_id, run_epoch),
                        (None, None),
                    )
                if self._limiter_accepts_owner() or still_owner:
                    for eid in active_limiter_eids:
                        self._set_limiter_main_active(False, endpoint_id=eid, owner=owner_token)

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
        _secret_sink: list[str] | None = None,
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
        tiles = build_tiles(frame_w, frame_h, tile_mode, tile_overlap)
        tile = tiles[lease.tile_index]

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
                error_message=_scrub_secret_text(str(exc), None) or "凭据校验失败",
                cooldown_sec=cooldown_sec,
            )
            return

        if api_key and _secret_sink is not None:
            _secret_sink.append(api_key)

        try:
            image_url, sent_size = await asyncio.to_thread(
                _prepare_tile_data_url,
                frame_path,
                tile,
                max_image_edge=max_image_edge,
            )
        except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
            if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
                raise
            self.dispatcher.commit_failure_or_retry(
                lease,
                error_code="MISSING_FILE",
                error_message=_scrub_secret_text(f"读取保留帧失败: {exc}", api_key)
                or "读取保留帧失败",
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
            err_msg = _scrub_secret_text(call_result.error_message, api_key) or "请求失败"
            raw_excerpt = _scrub_secret_text(call_result.raw_response_excerpt, api_key)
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
                    raw_response_excerpt=raw_excerpt,
                    record_endpoint_failure=(
                        err_code.startswith("HTTP_")
                        or err_code in ("INVALID_RESPONSE", "REQUEST_ERROR")
                    ),
                    cooldown_sec=cooldown_sec,
                )
            return

        try:
            parser = get_parser(parser_profile, mode=mode)
            parsed = parser.parse(call_result.content or "", target_names)
        except ParserError as exc:
            self.dispatcher.commit_failure_or_retry(
                lease,
                error_code="PARSE_ERROR",
                error_message=_scrub_secret_text(str(exc), api_key) or "响应解析失败",
                max_retries=max_retries,
                raw_response_excerpt=_scrub_secret_text(call_result.raw_response_excerpt, api_key),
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
            raw_response_excerpt=_scrub_secret_text(call_result.raw_response_excerpt, api_key),
            detections=detections,
            judgments=judgments,
        )

    async def run_sample_test(
        self,
        *,
        video_paths: Sequence[str],
        target_ids: Sequence[str],
        endpoint_ids: Sequence[str],
        frame_interval_sec: float = 2.0,
        sample_count: int = 5,
        tile_mode: str = "FULL",
        tile_overlap: float = 0.15,
        batch_size: int = 8,
        allow_mixed_endpoints: bool = False,
        coord_space: str = "normalized",
        blank_filter: Mapping[str, Any] | None = None,
        guardrails: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Extract 5-10 frames to tmp, run proposed task config, guarantee ZERO DB writes."""
        unique_target_ids = list(dict.fromkeys(str(tid) for tid in target_ids if str(tid)))
        unique_endpoint_ids = list(dict.fromkeys(str(eid) for eid in endpoint_ids if str(eid)))
        if not unique_target_ids:
            raise InvalidTaskConfigError("至少需要选择 1 个目标")
        if not unique_endpoint_ids:
            raise InvalidTaskConfigError("至少需要选择 1 个模型节点")

        clamped_sample_count = max(1, min(10, int(sample_count)))

        # Strictly read-only DB snapshot: ZERO writes to any of the 9 SQLite business tables.
        with self.database.read_snapshot() as conn:
            allowed_roots = get_setting(conn, "allowed_video_roots", [])
            targets = get_targets_by_ids(conn, unique_target_ids)
            endpoints = get_endpoints_by_ids(conn, unique_endpoint_ids)
            default_blank = get_setting(conn, "blank_filter", {}) or {}
            inference_defaults = get_setting(conn, "inference_defaults", {}) or {}

        if len(targets) != len(unique_target_ids):
            found = {str(t["target_id"]) for t in targets}
            missing = [tid for tid in unique_target_ids if tid not in found]
            raise InvalidTaskConfigError(f"存在未找到的目标 ID: {missing}")

        if len(endpoints) != len(unique_endpoint_ids):
            found = {str(ep["endpoint_id"]) for ep in endpoints}
            missing = [eid for eid in unique_endpoint_ids if eid not in found]
            raise InvalidTaskConfigError(f"存在未找到的模型节点 ID: {missing}")

        mode, warnings = validate_task_endpoints(
            endpoints, allow_mixed_endpoints=allow_mixed_endpoints
        )
        resolved_videos = collect_video_paths(video_paths, allowed_roots)
        if not resolved_videos:
            raise InvalidTaskConfigError("未扫描到任何支持的视频文件")

        blank_config = BlankFilterConfig.from_settings(
            blank_filter if blank_filter is not None else default_blank
        )
        gr_src = dict(guardrails) if guardrails is not None else {}
        guardrail_config = GuardrailConfig(
            min_box_px=float(gr_src.get("min_box_px", inference_defaults.get("min_box_px", 8.0))),
            max_box_coverage=float(
                gr_src.get("max_box_coverage", inference_defaults.get("max_box_coverage", 0.95))
            ),
            full_tile_coverage=float(
                gr_src.get(
                    "full_tile_coverage", inference_defaults.get("full_tile_coverage", 0.95)
                )
            ),
            coord_space=coord_space,
        )
        nms_iou = float(gr_src.get("nms_iou", inference_defaults.get("nms_iou", 0.50)))

        frozen_targets = [
            {
                "target_id": str(t["target_id"]),
                "name": str(t["name"]),
                "group_name": str(t.get("group_name") or "默认分组"),
                "description": str(t.get("description") or ""),
            }
            for t in sorted(
                targets,
                key=lambda item: (
                    str(item.get("group_name") or "默认分组"),
                    str(item["target_id"]),
                ),
            )
        ]
        targets_by_id = {t["target_id"]: t for t in frozen_targets}
        target_name_by_id = {t["target_id"]: t["name"] for t in frozen_targets}
        batch_plan = build_batch_plan(frozen_targets, batch_size, plan_version=1)

        probed_candidates: list[tuple[Path, Any, int]] = []
        failed_probe_paths: list[str] = []
        for path in resolved_videos:
            try:
                probe = await probe_video(path, semaphore=self._ffmpeg_sem)
            except VideoProbeError:
                failed_probe_paths.append(str(path))
                continue
            timestamps = compute_sample_timestamps_ms(probe.duration_ms, frame_interval_sec)
            for ts_ms in timestamps:
                probed_candidates.append((path, probe, ts_ms))

        if not probed_candidates:
            raise InvalidTaskConfigError("所有选中视频均无法探测有效视频流")

        chosen_samples = _pick_evenly_spaced_items(probed_candidates, clamped_sample_count)
        sample_dir = self.config.tmp_dir / f"sample_test_{uuid.uuid4().hex[:12]}"
        sample_dir.mkdir(parents=True, exist_ok=True)

        async def _eval_endpoint_on_frame(
            frame_path: Path,
            width: int,
            height: int,
            endpoint: dict[str, Any],
        ) -> dict[str, Any]:
            ep_id = str(endpoint["endpoint_id"])
            ep_name = str(endpoint["name"])
            ep_mode = str(endpoint["mode"])
            ep_model = str(endpoint["model"])
            parser_profile = str(endpoint["parser_profile"])
            max_conc = max(1, int(endpoint.get("max_concurrency", 4)))
            max_image_edge = int(endpoint.get("max_image_edge", 0))
            timeout_sec = float(endpoint.get("timeout_sec", 60))

            start_t = self._monotonic()
            try:
                api_key = self._api_key_provider(endpoint)
            except Exception as exc:
                return {
                    "endpoint_id": ep_id,
                    "endpoint_name": ep_name,
                    "model": ep_model,
                    "mode": ep_mode,
                    "parser_profile": parser_profile,
                    "ok": False,
                    "error_code": "CREDENTIAL_MISMATCH",
                    "error_message": str(exc) or "端点凭据校验失败（fail-closed）",
                    "latency_ms": max(0, round((self._monotonic() - start_t) * 1000)),
                    "detections": [],
                    "valid_detections": [],
                    "filtered_detections": [],
                    "suppressed_detections": [],
                    "judgments": [],
                    "raw_text": "",
                    "batches": [],
                }

            tiles = build_tiles(width, height, tile_mode, tile_overlap)

            async def _run_batch(tile: TileSpec, entry: dict[str, Any]) -> dict[str, Any]:
                b_targets = [
                    targets_by_id[tid] for tid in entry["target_ids"] if tid in targets_by_id
                ]
                t_names = [str(t["name"]) for t in b_targets]
                image_url, sent_size = await asyncio.to_thread(
                    _prepare_tile_data_url,
                    frame_path,
                    tile,
                    max_image_edge=max_image_edge,
                )
                prompt = build_batch_prompt(
                    b_targets,
                    mode=ep_mode,
                    parser_profile=parser_profile,
                    coord_space=guardrail_config.coord_space,
                )
                if self.limiter_pool is not None:
                    async with self.limiter_pool.acquire(
                        ep_id, max_conc, TrafficClass.SAMPLE_TEST
                    ):
                        call_res = await self.openai_client.call_vision(
                            base_url=str(endpoint["base_url"]),
                            model=ep_model,
                            image_url=image_url,
                            prompt=prompt,
                            timeout_sec=timeout_sec,
                            api_key=api_key,
                        )
                else:
                    call_res = await self.openai_client.call_vision(
                        base_url=str(endpoint["base_url"]),
                        model=ep_model,
                        image_url=image_url,
                        prompt=prompt,
                        timeout_sec=timeout_sec,
                        api_key=api_key,
                    )

                raw_text = (
                    call_res.content
                    if call_res.ok and call_res.content is not None
                    else (call_res.raw_response_excerpt or "")
                )
                raw_text = _scrub_secret_text(raw_text, api_key) or ""
                if not call_res.ok:
                    err_code = call_res.error_code or "REQUEST_ERROR"
                    err_msg = _scrub_secret_text(call_res.error_message, api_key) or "请求失败"
                    return {
                        "tile_index": tile.tile_index,
                        "batch_index": int(entry["batch_index"]),
                        "ok": False,
                        "finish_reason": call_res.finish_reason,
                        "error_code": err_code,
                        "error_message": err_msg,
                        "latency_ms": call_res.latency_ms,
                        "prompt_tokens": call_res.prompt_tokens,
                        "completion_tokens": call_res.completion_tokens,
                        "raw_text": raw_text,
                        "evaluated_detections": [],
                        "judgments": [
                            ViewJudgment(
                                target_id=str(t["target_id"]),
                                status="UNJUDGED",
                                reason=err_code,
                            )
                            for t in b_targets
                        ],
                    }

                try:
                    parser = get_parser(parser_profile, mode=ep_mode)
                    parsed = parser.parse(call_res.content or "", t_names)
                except ParserError as exc:
                    return {
                        "tile_index": tile.tile_index,
                        "batch_index": int(entry["batch_index"]),
                        "ok": False,
                        "finish_reason": call_res.finish_reason,
                        "error_code": "PARSE_ERROR",
                        "error_message": _scrub_secret_text(str(exc), api_key) or "解析失败",
                        "latency_ms": call_res.latency_ms,
                        "prompt_tokens": call_res.prompt_tokens,
                        "completion_tokens": call_res.completion_tokens,
                        "raw_text": raw_text,
                        "evaluated_detections": [],
                        "judgments": [
                            ViewJudgment(
                                target_id=str(t["target_id"]),
                                status="UNJUDGED",
                                reason="PARSE_ERROR",
                            )
                            for t in b_targets
                        ],
                    }

                if parsed.mode == "CLASSIFICATION":
                    name_to_id = {str(t["name"]): str(t["target_id"]) for t in b_targets}
                    judgments = [
                        ViewJudgment(
                            target_id=name_to_id[name],
                            status="POSITIVE" if present else "NEGATIVE",
                            reason=None,
                        )
                        for name, present in (parsed.classifications or {}).items()
                    ]
                    eval_dets = []
                else:
                    eval_dets, judgments = evaluate_detection_batch(
                        parsed.detections,
                        batch_targets=b_targets,
                        tile=tile,
                        sent_size=sent_size,
                        frame_size=(width, height),
                        config=guardrail_config,
                    )

                return {
                    "tile_index": tile.tile_index,
                    "batch_index": int(entry["batch_index"]),
                    "ok": True,
                    "finish_reason": call_res.finish_reason,
                    "error_code": None,
                    "error_message": None,
                    "latency_ms": call_res.latency_ms,
                    "prompt_tokens": call_res.prompt_tokens,
                    "completion_tokens": call_res.completion_tokens,
                    "raw_text": raw_text,
                    "evaluated_detections": eval_dets,
                    "judgments": judgments,
                }

            batch_outcomes = await asyncio.gather(
                *(_run_batch(tile, entry) for tile in tiles for entry in batch_plan)
            )
            batch_outcomes.sort(key=lambda item: (item["tile_index"], item["batch_index"]))

            all_dets: list[dict[str, Any]] = []
            view_grid: dict[tuple[str, int], tuple[str, str | None]] = {}
            batches_out: list[dict[str, Any]] = []
            next_det_id = 1
            for outcome in batch_outcomes:
                t_idx = int(outcome["tile_index"])
                for det in outcome["evaluated_detections"]:
                    tid = str(det.target_id)
                    all_dets.append(
                        {
                            "detection_id": next_det_id,
                            "tile_index": t_idx,
                            "target_id": tid,
                            "target_name": target_name_by_id.get(tid, tid),
                            "x": det.x,
                            "y": det.y,
                            "w": det.w,
                            "h": det.h,
                            "confidence": det.confidence,
                            "touches_tile_edge": det.touches_tile_edge,
                            "filtered_reason": det.filtered_reason,
                            "suppressed_by": None,
                            "actual_model": ep_model,
                            "actual_parser_profile": parser_profile,
                            "max_image_edge": max_image_edge,
                        }
                    )
                    next_det_id += 1
                for j in outcome["judgments"]:
                    view_grid[(j.target_id, t_idx)] = (j.status, j.reason)
                batches_out.append(
                    {
                        "tile_index": t_idx,
                        "batch_index": outcome["batch_index"],
                        "ok": outcome["ok"],
                        "finish_reason": outcome["finish_reason"],
                        "error_code": outcome["error_code"],
                        "error_message": outcome["error_message"],
                        "latency_ms": outcome["latency_ms"],
                        "prompt_tokens": outcome["prompt_tokens"],
                        "completion_tokens": outcome["completion_tokens"],
                        "raw_text": outcome["raw_text"],
                    }
                )

            if all_dets:
                suppression_map = run_cross_tile_nms(
                    [
                        NMSBox(
                            detection_id=int(d["detection_id"]),
                            target_id=str(d["target_id"]),
                            tile_index=int(d["tile_index"]),
                            x=float(d["x"]),
                            y=float(d["y"]),
                            w=float(d["w"]),
                            h=float(d["h"]),
                            confidence=d["confidence"],
                            touches_tile_edge=bool(d["touches_tile_edge"]),
                            actual_model=d["actual_model"],
                            actual_parser_profile=d["actual_parser_profile"],
                            max_image_edge=d["max_image_edge"],
                            filtered_reason=d["filtered_reason"],
                        )
                        for d in all_dets
                    ],
                    iou_threshold=nms_iou,
                    same_spec_comparable=True,
                )
                for det in all_dets:
                    det["suppressed_by"] = suppression_map.get(int(det["detection_id"]))

            per_target, hit_cnt, partial_cov = _aggregate_in_memory_judgments(
                frozen_targets, view_grid, num_tiles=len(tiles)
            )
            valid_dets = [
                d for d in all_dets if d["filtered_reason"] is None and d["suppressed_by"] is None
            ]
            filtered_dets = [d for d in all_dets if d["filtered_reason"] is not None]
            suppressed_dets = [
                d
                for d in all_dets
                if d["filtered_reason"] is None and d["suppressed_by"] is not None
            ]
            combined_raw = (
                str(batches_out[0]["raw_text"])
                if len(batches_out) == 1
                else "\n\n".join(
                    f"[tile {b['tile_index']} / batch {b['batch_index']}]\n{b['raw_text']}"
                    for b in batches_out
                )
            )
            first_err = next((b for b in batches_out if not b["ok"]), None)
            return {
                "endpoint_id": ep_id,
                "endpoint_name": ep_name,
                "model": ep_model,
                "mode": ep_mode,
                "parser_profile": parser_profile,
                "ok": all(b["ok"] for b in batches_out),
                "error_code": first_err["error_code"] if first_err else None,
                "error_message": first_err["error_message"] if first_err else None,
                "latency_ms": max(0, round((self._monotonic() - start_t) * 1000)),
                "hit_target_count": hit_cnt,
                "has_partial_coverage": partial_cov,
                "detections": all_dets,
                "valid_detections": valid_dets,
                "filtered_detections": filtered_dets,
                "suppressed_detections": suppressed_dets,
                "judgments": per_target,
                "raw_text": combined_raw,
                "batches": batches_out,
            }

        frames_out: list[dict[str, Any]] = []
        retained_count = 0
        skipped_blank_count = 0
        try:
            for idx, (vpath, probe, target_t_ms) in enumerate(chosen_samples):
                file_name = f"sample_{idx:03d}.jpg"
                tmp_jpg = sample_dir / file_name
                try:
                    extracted = await extract_frame_to_tmp(
                        video_path=vpath,
                        stream_index=probe.stream_index,
                        target_t_ms=target_t_ms,
                        stream_start_ms=probe.stream_start_ms,
                        tmp_jpg_path=tmp_jpg,
                        semaphore=self._ffmpeg_sem,
                    )
                except (FrameExtractionError, OSError) as exc:
                    if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
                        raise
                    frames_out.append(
                        {
                            "sample_index": idx,
                            "source_path": str(vpath),
                            "file_name": file_name,
                            "target_t_ms": target_t_ms,
                            "actual_pts_ms": None,
                            "width": 0,
                            "height": 0,
                            "preprocess_status": "EXTRACT_FAILED",
                            "error_message": str(exc),
                            "blank_metrics": None,
                            "image_url": None,
                            "endpoint_results": [],
                        }
                    )
                    continue

                blank_res, _ = await asyncio.to_thread(
                    _analyze_extracted_frame, extracted.tmp_path, blank_config
                )
                image_data_url = await asyncio.to_thread(
                    _encode_jpeg_file_data_url, extracted.tmp_path
                )
                blank_metrics = {
                    "is_blank": blank_res.is_blank,
                    "reasons": list(blank_res.reasons),
                    "luma_mean": round(blank_res.luma_mean, 3),
                    "luma_std": round(blank_res.luma_std, 3),
                    "luma_range": round(blank_res.luma_range, 3),
                    "max_block_std": round(blank_res.max_block_std, 3),
                    "version": blank_res.version,
                }
                if blank_res.is_blank:
                    skipped_blank_count += 1
                    extracted.tmp_path.unlink(missing_ok=True)
                    frames_out.append(
                        {
                            "sample_index": idx,
                            "source_path": str(vpath),
                            "file_name": file_name,
                            "target_t_ms": target_t_ms,
                            "actual_pts_ms": extracted.actual_pts_ms,
                            "width": extracted.width,
                            "height": extracted.height,
                            "preprocess_status": "SKIPPED_BLANK",
                            "blank_metrics": blank_metrics,
                            "image_url": image_data_url,
                            "endpoint_results": [],
                        }
                    )
                    continue

                retained_count += 1
                ep_results = await asyncio.gather(
                    *(
                        _eval_endpoint_on_frame(
                            extracted.tmp_path,
                            extracted.width,
                            extracted.height,
                            ep,
                        )
                        for ep in endpoints
                    )
                )
                extracted.tmp_path.unlink(missing_ok=True)
                frames_out.append(
                    {
                        "sample_index": idx,
                        "source_path": str(vpath),
                        "file_name": file_name,
                        "target_t_ms": target_t_ms,
                        "actual_pts_ms": extracted.actual_pts_ms,
                        "width": extracted.width,
                        "height": extracted.height,
                        "preprocess_status": "RETAINED",
                        "blank_metrics": blank_metrics,
                        "image_url": image_data_url,
                        "endpoint_results": list(ep_results),
                    }
                )
        finally:
            shutil.rmtree(sample_dir, ignore_errors=True)

        return {
            "sample_count": len(chosen_samples),
            "extracted_count": len(frames_out),
            "retained_count": retained_count,
            "skipped_blank_count": skipped_blank_count,
            "mode": mode,
            "tile_mode": tile_mode,
            "tile_overlap": float(tile_overlap),
            "batch_size": int(batch_size),
            "batches_per_view": len(batch_plan),
            "warnings": warnings,
            "failed_probe_paths": failed_probe_paths,
            "targets": frozen_targets,
            "frames": frames_out,
        }
