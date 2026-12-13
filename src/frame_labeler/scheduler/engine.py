"""Single-active task coordinator: preprocessing + concurrent multi-endpoint inference."""

from __future__ import annotations

import asyncio
import base64
import errno
import hashlib
import inspect
import io
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar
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
from frame_labeler.media import extractor as media_extractor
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
    EndpointConfigError,
    build_batch_plan,
    validate_coord_space_compatibility,
    validate_task_endpoints,
)
from frame_labeler.scheduler.dispatcher import BatchDispatcher, BatchLease
from frame_labeler.scheduler.state_machine import (
    InvalidTaskConfigError,
    ServiceShuttingDownError,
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
DEFAULT_SOURCE_IO_RETRY_DELAYS: tuple[float, ...] = (0.15, 0.3)

_T = TypeVar("_T")
_ORIG_VERIFY_SOURCE_AND_SNAPSHOT = getattr(video_probe, "verify_source_and_snapshot", None)
_ORIG_VERIFY_SOURCE_UNCHANGED = verify_source_unchanged
_ORIG_TAKE_STAT_SNAPSHOT = take_stat_snapshot
_ORIG_VERIFY_POST_EXTRACT_STAT = verify_post_extract_stat


@dataclass(frozen=True)
class _SourceCheckOutcome:
    status: str  # "UNCHANGED", "CHANGED", or "IO_ERROR"
    snapshot: Any = None
    error: str | None = None


def _is_confirmed_missing_oserror(exc: OSError) -> bool:
    if isinstance(exc, (FileNotFoundError, NotADirectoryError)):
        return True
    return exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP)


_SOURCE_IO_ERROR_PATTERNS: tuple[str, ...] = (
    "input/output error",
    "stale file handle",
    "permission denied",
    "timed out",
    "connection timed out",
    "network is unreachable",
    "host is down",
    "transport endpoint is not connected",
    "resource temporarily unavailable",
    "device not configured",
    "no such device",
    "read-only file system",
    "i/o error",
)


def _looks_like_source_io_error_message(message: str | None) -> bool:
    if not message:
        return False
    lowered = message.lower()
    return any(pattern in lowered for pattern in _SOURCE_IO_ERROR_PATTERNS)


def _is_allowed_root_unavailable(
    source_path: Path,
    allowed_roots: Sequence[str | Path],
) -> str | None:
    """Return diagnostics when the allowed root for source_path is missing/unreadable/empty."""
    raw_source = os.path.normpath(str(source_path))
    real_source = os.path.realpath(raw_source)
    matched_roots: list[Path] = []
    for raw_root in allowed_roots:
        root_str = str(raw_root).strip()
        if not root_str or "\0" in root_str:
            continue
        norm_root = os.path.normpath(root_str)
        real_root = os.path.realpath(root_str)
        matched = False
        for cand_src, cand_root in ((raw_source, norm_root), (real_source, real_root)):
            try:
                if os.path.commonpath([cand_src, cand_root]) == cand_root:
                    matched = True
                    break
            except ValueError:
                continue
        if matched:
            matched_roots.append(Path(norm_root))

    if not matched_roots:
        return None

    unavailable_reasons: list[str] = []
    for root_path in matched_roots:
        try:
            st = os.stat(root_path)
        except OSError as exc:
            unavailable_reasons.append(f"视频根目录不可访问 ({root_path}): {exc}")
            continue
        if not stat.S_ISDIR(st.st_mode):
            unavailable_reasons.append(f"视频根目录不是目录 ({root_path})")
            continue
        try:
            with os.scandir(root_path) as entries:
                has_any = next(entries, None) is not None
        except OSError as exc:
            unavailable_reasons.append(f"视频根目录不可读取 ({root_path}): {exc}")
            continue
        if not has_any:
            unavailable_reasons.append(f"视频根目录为空（疑似挂载点掉线）: {root_path}")
            continue
        # At least one matching root is readable and populated.
        return None
    return unavailable_reasons[0] if unavailable_reasons else None


def _callable_accepts_kwarg(fn: Callable[..., Any], kwarg_name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return kwarg_name in sig.parameters or any(
        param.kind == inspect.Parameter.VAR_KEYWORD for param in sig.parameters.values()
    )


async def _fallback_run_in_thread_drain_on_cancel(
    func: Callable[..., _T], /, *args: Any, **kwargs: Any
) -> _T:
    task = asyncio.create_task(asyncio.to_thread(func, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await task
        except BaseException:
            pass
        raise


async def _run_in_thread_drain_on_cancel(
    func: Callable[..., _T], /, *args: Any, **kwargs: Any
) -> _T:
    impl = getattr(media_extractor, "run_in_thread_drain_on_cancel", None)
    if callable(impl):
        return await impl(func, *args, **kwargs)
    return await _fallback_run_in_thread_drain_on_cancel(func, *args, **kwargs)


def _evaluate_detection_batch_compat(
    parsed: Any,
    *,
    batch_targets: Sequence[Mapping[str, Any]],
    tile: TileSpec,
    sent_size: tuple[int, int],
    frame_size: tuple[int, int],
    config: GuardrailConfig,
) -> tuple[list[Any], list[ViewJudgment]]:
    kwargs: dict[str, Any] = {
        "batch_targets": batch_targets,
        "tile": tile,
        "sent_size": sent_size,
        "frame_size": frame_size,
        "config": config,
    }
    if _callable_accepts_kwarg(evaluate_detection_batch, "answered_targets"):
        kwargs["answered_targets"] = getattr(parsed, "answered_targets", None)
    return evaluate_detection_batch(parsed.detections, **kwargs)


async def _extract_frame_to_tmp_compat(
    *,
    video_path: Path,
    stream_index: int,
    target_t_ms: int,
    stream_start_ms: int,
    tmp_jpg_path: Path,
    semaphore: asyncio.Semaphore | None = None,
    seek_offset_ms: int = 0,
) -> Any:
    kwargs: dict[str, Any] = {
        "video_path": video_path,
        "stream_index": stream_index,
        "target_t_ms": target_t_ms,
        "stream_start_ms": stream_start_ms,
        "tmp_jpg_path": tmp_jpg_path,
        "semaphore": semaphore,
    }
    if _callable_accepts_kwarg(extract_frame_to_tmp, "seek_offset_ms"):
        kwargs["seek_offset_ms"] = seek_offset_ms
    return await extract_frame_to_tmp(**kwargs)


def _compute_seek_offset_ms(probe: Any) -> int:
    stream_start = int(getattr(probe, "stream_start_ms", 0) or 0)
    format_start = int(getattr(probe, "format_start_ms", 0) or 0)
    return max(0, stream_start - format_start)


def _fallback_lstat_regular_snapshot(path: Path) -> Any | None:
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None
    return video_probe.FileStatSnapshot(
        file_dev=st.st_dev,
        file_ino=st.st_ino,
        file_size_bytes=st.st_size,
        mtime_ns=st.st_mtime_ns,
    )


def _fallback_open_regular_nofollow(path: Path) -> Any:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(os.fspath(path), flags)
    try:
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def _fallback_sample_sha256_from_handle(handle: Any, file_size: int) -> str:
    hasher = hashlib.sha256()
    hasher.update(str(file_size).encode("ascii"))
    hasher.update(b":")
    if file_size <= 0:
        return hasher.hexdigest()
    chunk_bytes = getattr(video_probe, "SAMPLE_CHUNK_BYTES", 64 * 1024)
    offsets = (
        0,
        max(0, (file_size - chunk_bytes) // 2),
        max(0, file_size - chunk_bytes),
    )
    for offset in offsets:
        handle.seek(offset)
        hasher.update(handle.read(chunk_bytes))
    return hasher.hexdigest()


def _fallback_verify_source_status(
    path: Path,
    *,
    expected_dev: int | None,
    expected_ino: int | None,
    expected_size: int | None,
    expected_mtime_ns: int | None,
    expected_sample_sha256: str | None,
    expected_sha256: str | None,
) -> _SourceCheckOutcome:
    target_path = Path(path)
    hash_chunk = getattr(video_probe, "HASH_CHUNK_BYTES", 1024 * 1024)
    try:
        if _fallback_lstat_regular_snapshot(target_path) is None:
            return _SourceCheckOutcome("CHANGED", None, "源视频为符号链接或非常规文件")
        with _fallback_open_regular_nofollow(target_path) as handle:
            fstat_before = os.fstat(handle.fileno())
            if not stat.S_ISREG(fstat_before.st_mode):
                return _SourceCheckOutcome("CHANGED", None, "源视频非常规文件")
            st_before = video_probe.FileStatSnapshot(
                file_dev=fstat_before.st_dev,
                file_ino=fstat_before.st_ino,
                file_size_bytes=fstat_before.st_size,
                mtime_ns=fstat_before.st_mtime_ns,
            )
            if _fallback_lstat_regular_snapshot(target_path) != st_before:
                return _SourceCheckOutcome("CHANGED", None, "源视频在校验期间发生变更")

            current_sample = _fallback_sample_sha256_from_handle(handle, st_before.file_size_bytes)
            fstat_mid = os.fstat(handle.fileno())
            st_mid = video_probe.FileStatSnapshot(
                file_dev=fstat_mid.st_dev,
                file_ino=fstat_mid.st_ino,
                file_size_bytes=fstat_mid.st_size,
                mtime_ns=fstat_mid.st_mtime_ns,
            )
            if st_mid != st_before or _fallback_lstat_regular_snapshot(target_path) != st_before:
                return _SourceCheckOutcome("CHANGED", None, "源视频在抽样校验期间发生变更")

            if (
                video_probe.stat_matches(
                    st_before, expected_dev, expected_ino, expected_size, expected_mtime_ns
                )
                and expected_sample_sha256 is not None
                and current_sample == expected_sample_sha256
            ):
                return _SourceCheckOutcome("UNCHANGED", st_before, None)

            if expected_sha256 is None:
                return _SourceCheckOutcome("CHANGED", None, "源视频指纹不匹配")

            handle.seek(0)
            hasher = hashlib.sha256()
            while True:
                chunk = handle.read(hash_chunk)
                if not chunk:
                    break
                hasher.update(chunk)
            fstat_after = os.fstat(handle.fileno())
            st_after = video_probe.FileStatSnapshot(
                file_dev=fstat_after.st_dev,
                file_ino=fstat_after.st_ino,
                file_size_bytes=fstat_after.st_size,
                mtime_ns=fstat_after.st_mtime_ns,
            )
            if st_after != st_before or _fallback_lstat_regular_snapshot(target_path) != st_before:
                return _SourceCheckOutcome("CHANGED", None, "源视频在哈希校验期间发生变更")
            if hasher.hexdigest() == expected_sha256:
                return _SourceCheckOutcome("UNCHANGED", st_before, None)
            return _SourceCheckOutcome("CHANGED", None, "源视频内容哈希已变更")
    except OSError as exc:
        if _is_confirmed_missing_oserror(exc):
            return _SourceCheckOutcome("CHANGED", None, str(exc))
        return _SourceCheckOutcome("IO_ERROR", None, str(exc))


def _fallback_verify_post_extract_status(
    path: Path,
    pre_stat: Any,
    *,
    expected_sample_sha256: str | None = None,
) -> _SourceCheckOutcome:
    try:
        post_stat = _fallback_lstat_regular_snapshot(path)
    except OSError as exc:
        if _is_confirmed_missing_oserror(exc):
            return _SourceCheckOutcome("CHANGED", None, str(exc))
        return _SourceCheckOutcome("IO_ERROR", None, str(exc))
    if post_stat is None or not video_probe.stat_matches(
        post_stat,
        pre_stat.file_dev,
        pre_stat.file_ino,
        pre_stat.file_size_bytes,
        pre_stat.mtime_ns,
    ):
        return _SourceCheckOutcome("CHANGED", None, "抽帧期间源视频状态已变更")
    if expected_sample_sha256 is not None:
        try:
            with _fallback_open_regular_nofollow(path) as handle:
                fstat_before = os.fstat(handle.fileno())
                if not stat.S_ISREG(fstat_before.st_mode):
                    return _SourceCheckOutcome("CHANGED", None, "源视频非常规文件")
                fd_stat = video_probe.FileStatSnapshot(
                    file_dev=fstat_before.st_dev,
                    file_ino=fstat_before.st_ino,
                    file_size_bytes=fstat_before.st_size,
                    mtime_ns=fstat_before.st_mtime_ns,
                )
                if fd_stat != pre_stat:
                    return _SourceCheckOutcome("CHANGED", None, "抽帧期间源视频句柄状态已变更")
                sample_digest = _fallback_sample_sha256_from_handle(handle, fd_stat.file_size_bytes)
                fstat_after = os.fstat(handle.fileno())
                fd_after = video_probe.FileStatSnapshot(
                    file_dev=fstat_after.st_dev,
                    file_ino=fstat_after.st_ino,
                    file_size_bytes=fstat_after.st_size,
                    mtime_ns=fstat_after.st_mtime_ns,
                )
                if fd_after != pre_stat:
                    return _SourceCheckOutcome("CHANGED", None, "抽帧后校验期间源视频发生变化")
            if _fallback_lstat_regular_snapshot(path) != pre_stat:
                return _SourceCheckOutcome("CHANGED", None, "抽帧后路径状态发生变化")
        except OSError as exc:
            if _is_confirmed_missing_oserror(exc):
                return _SourceCheckOutcome("CHANGED", None, str(exc))
            return _SourceCheckOutcome("IO_ERROR", None, str(exc))
        if sample_digest != expected_sample_sha256:
            return _SourceCheckOutcome("CHANGED", None, "抽帧期间源视频内容已被替换")
    return _SourceCheckOutcome("UNCHANGED", post_stat, None)


def _verify_source_status_compat(
    path: Path,
    *,
    expected_dev: int | None,
    expected_ino: int | None,
    expected_size: int | None,
    expected_mtime_ns: int | None,
    expected_sample_sha256: str | None,
    expected_sha256: str | None,
) -> _SourceCheckOutcome:
    if (
        take_stat_snapshot is not _ORIG_TAKE_STAT_SNAPSHOT
        or verify_source_unchanged is not _ORIG_VERIFY_SOURCE_UNCHANGED
    ):
        try:
            unchanged = verify_source_unchanged(
                path,
                expected_dev=expected_dev,
                expected_ino=expected_ino,
                expected_size=expected_size,
                expected_mtime_ns=expected_mtime_ns,
                expected_sample_sha256=expected_sample_sha256,
                expected_sha256=expected_sha256,
            )
        except OSError as exc:
            if _is_confirmed_missing_oserror(exc):
                return _SourceCheckOutcome("CHANGED", None, str(exc))
            return _SourceCheckOutcome("IO_ERROR", None, str(exc))
        if not unchanged:
            return _SourceCheckOutcome("CHANGED", None, "源视频文件已变更")
        try:
            snap = take_stat_snapshot(path)
        except OSError as exc:
            if _is_confirmed_missing_oserror(exc):
                return _SourceCheckOutcome("CHANGED", None, f"抽帧前读取源视频状态失败: {exc}")
            return _SourceCheckOutcome("IO_ERROR", None, str(exc))
        return _SourceCheckOutcome("UNCHANGED", snap, None)

    verify_status_fn = getattr(video_probe, "verify_source_status", None)
    verify_and_snap_fn = getattr(video_probe, "verify_source_and_snapshot", None)
    if callable(verify_status_fn) and verify_and_snap_fn is _ORIG_VERIFY_SOURCE_AND_SNAPSHOT:
        res = verify_status_fn(
            path,
            expected_dev=expected_dev,
            expected_ino=expected_ino,
            expected_size=expected_size,
            expected_mtime_ns=expected_mtime_ns,
            expected_sample_sha256=expected_sample_sha256,
            expected_sha256=expected_sha256,
        )
        return _SourceCheckOutcome(
            status=str(res.status),
            snapshot=getattr(res, "snapshot", None),
            error=getattr(res, "error", None),
        )

    if callable(verify_and_snap_fn) and verify_and_snap_fn is not _ORIG_VERIFY_SOURCE_AND_SNAPSHOT:
        try:
            snap = verify_and_snap_fn(
                path,
                expected_dev=expected_dev,
                expected_ino=expected_ino,
                expected_size=expected_size,
                expected_mtime_ns=expected_mtime_ns,
                expected_sample_sha256=expected_sample_sha256,
                expected_sha256=expected_sha256,
            )
        except OSError as exc:
            if _is_confirmed_missing_oserror(exc):
                return _SourceCheckOutcome("CHANGED", None, str(exc))
            return _SourceCheckOutcome("IO_ERROR", None, str(exc))
        if snap is None:
            return _SourceCheckOutcome("CHANGED", None, "源视频文件已变更")
        return _SourceCheckOutcome("UNCHANGED", snap, None)

    return _fallback_verify_source_status(
        path,
        expected_dev=expected_dev,
        expected_ino=expected_ino,
        expected_size=expected_size,
        expected_mtime_ns=expected_mtime_ns,
        expected_sample_sha256=expected_sample_sha256,
        expected_sha256=expected_sha256,
    )


def _verify_post_extract_status_compat(
    path: Path,
    pre_stat: Any,
    *,
    expected_sample_sha256: str | None = None,
) -> _SourceCheckOutcome:
    if verify_post_extract_stat is not _ORIG_VERIFY_POST_EXTRACT_STAT:
        try:
            ok = verify_post_extract_stat(
                path,
                pre_stat,
                expected_sample_sha256=expected_sample_sha256,
            )
        except OSError as exc:
            if _is_confirmed_missing_oserror(exc):
                return _SourceCheckOutcome("CHANGED", None, str(exc))
            return _SourceCheckOutcome("IO_ERROR", None, str(exc))
        return _SourceCheckOutcome("UNCHANGED", pre_stat, None) if ok else _SourceCheckOutcome(
            "CHANGED", None, "抽帧期间源视频被替换"
        )

    post_status_fn = getattr(video_probe, "verify_post_extract_status", None)
    if callable(post_status_fn):
        accepts_sample = False
        try:
            sig = inspect.signature(post_status_fn)
            accepts_sample = "expected_sample_sha256" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
        except (TypeError, ValueError):
            accepts_sample = False
        if accepts_sample:
            res = post_status_fn(
                path,
                pre_stat,
                expected_sample_sha256=expected_sample_sha256,
            )
            return _SourceCheckOutcome(
                status=str(res.status),
                snapshot=getattr(res, "snapshot", None),
                error=getattr(res, "error", None),
            )
        res = post_status_fn(path, pre_stat)
        outcome = _SourceCheckOutcome(
            status=str(res.status),
            snapshot=getattr(res, "snapshot", None),
            error=getattr(res, "error", None),
        )
        if outcome.status != "UNCHANGED" or expected_sample_sha256 is None:
            return outcome
        return _fallback_verify_post_extract_status(
            path,
            pre_stat,
            expected_sample_sha256=expected_sample_sha256,
        )

    return _fallback_verify_post_extract_status(
        path,
        pre_stat,
        expected_sample_sha256=expected_sample_sha256,
    )


async def _gather_structured(coros: Sequence[Awaitable[_T]]) -> list[_T]:
    """Run coroutines concurrently, cancelling and draining all siblings before aborting."""
    tasks: list[asyncio.Task[_T]] = [asyncio.create_task(coro) for coro in coros]
    try:
        return list(await asyncio.gather(*tasks))
    except BaseException:
        for task in tasks:
            if not task.done():
                task.cancel()
        pending = [task for task in tasks if not task.done()]
        while pending:
            try:
                await asyncio.gather(*pending, return_exceptions=True)
            except asyncio.CancelledError:
                for task in pending:
                    if not task.done():
                        task.cancel()
            pending = [task for task in tasks if not task.done()]
        raise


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
        source_io_retry_delays: Sequence[float] = DEFAULT_SOURCE_IO_RETRY_DELAYS,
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
        self.source_io_retry_delays = tuple(max(0.0, float(d)) for d in source_io_retry_delays)
        self._monotonic = monotonic_fn
        self._runner_task: asyncio.Task[None] | None = None
        self._active_task_id: str | None = None
        self._active_run_epoch: int | None = None
        self._lifecycle_lock: asyncio.Lock | None = None
        self._lifecycle_lock_loop: asyncio.AbstractEventLoop | None = None
        self._runner_state_lock = threading.Lock()
        self._runners_by_task: dict[str, set[asyncio.Task[None]]] = {}
        self._video_seek_offsets: dict[str, int] = {}
        self._shutting_down = False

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

    @property
    def is_shutting_down(self) -> bool:
        with self._runner_state_lock:
            return self._shutting_down

    def _ensure_not_shutting_down(self) -> None:
        if self.is_shutting_down:
            raise ServiceShuttingDownError("服务正在停服，拒绝启动或继续任务")

    async def start_task(self, task_id: str) -> dict[str, Any]:
        async with self._get_lifecycle_lock():
            self._ensure_not_shutting_down()
            summary, reset_cooldowns = self.state_machine.start_or_resume_task(
                task_id, action="start", enospc_active=self._is_enospc_flagged()
            )
            try:
                await self.stop_active_runner()
                self.dispatcher.clear_config_mismatch(summary["endpoint_ids"])
                self.dispatcher.clear_task_affinity(summary["endpoint_ids"])
                if reset_cooldowns:
                    self.dispatcher.reset_endpoint_health(summary["endpoint_ids"])
                self._launch_runner(task_id, int(summary["run_epoch"]))
            except BaseException:
                try:
                    self.state_machine.pause_task(
                        task_id,
                        reason="RUNNER_LAUNCH_ABORTED",
                        expected_run_epoch=int(summary["run_epoch"]),
                    )
                except Exception:
                    pass
                raise
            return summary

    async def resume_task(self, task_id: str) -> dict[str, Any]:
        async with self._get_lifecycle_lock():
            self._ensure_not_shutting_down()
            summary, reset_cooldowns = self.state_machine.start_or_resume_task(
                task_id, action="resume", enospc_active=self._is_enospc_flagged()
            )
            try:
                await self.stop_active_runner()
                self.dispatcher.clear_config_mismatch(summary["endpoint_ids"])
                self.dispatcher.clear_task_affinity(summary["endpoint_ids"])
                if reset_cooldowns:
                    self.dispatcher.reset_endpoint_health(summary["endpoint_ids"])
                self._launch_runner(task_id, int(summary["run_epoch"]))
            except BaseException:
                try:
                    self.state_machine.pause_task(
                        task_id,
                        reason="RUNNER_LAUNCH_ABORTED",
                        expected_run_epoch=int(summary["run_epoch"]),
                    )
                except Exception:
                    pass
                raise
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
            if not done_runner.cancelled():
                exc = done_runner.exception()
                if exc is not None:
                    logger.error("Task runner %s exited with uncaught error: %s", tid, exc)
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
        try:
            for task in pending:
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception as exc:
                    logger.error("Drained task runner exited with error: %s", exc)
        finally:
            with self._runner_state_lock:
                if self._runner_task is runner:
                    self._runner_task = None
                    self._active_task_id = None
                    self._active_run_epoch = None

    async def wait_until_idle(self, timeout: float | None = None) -> None:
        runner = self._runner_task
        if runner is not None and not runner.done():
            await asyncio.wait_for(asyncio.shield(runner), timeout=timeout)

    async def begin_shutdown(
        self, *, pause_fn: Callable[[], Any] | None = None
    ) -> Any:
        """Atomically gate start/resume, pause active work, and drain runners under lock."""
        async with self._get_lifecycle_lock():
            with self._runner_state_lock:
                self._shutting_down = True
            try:
                report = await asyncio.to_thread(pause_fn) if pause_fn is not None else None
            finally:
                await self.stop_active_runner()
            return report

    async def shutdown(self) -> None:
        async with self._get_lifecycle_lock():
            with self._runner_state_lock:
                self._shutting_down = True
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
                try:
                    self.state_machine.fail_task(
                        task_id, expected_run_epoch=run_epoch, error_message=str(exc)
                    )
                except Exception as fail_exc:
                    logger.error(
                        "Failed to persist FAILED status for task %s: %s", task_id, fail_exc
                    )
        except Exception as exc:
            if _is_disk_full_error(exc):
                self._handle_enospc(task_id, run_epoch)
            else:
                logger.exception("Task %s failed unexpectedly", task_id)
                try:
                    self.state_machine.fail_task(
                        task_id, expected_run_epoch=run_epoch, error_message=str(exc)
                    )
                except Exception as fail_exc:
                    logger.error(
                        "Failed to persist FAILED status for task %s: %s", task_id, fail_exc
                    )
        finally:
            with self._runner_state_lock:
                if self._active_task_id == task_id and self._active_run_epoch == run_epoch:
                    self._active_task_id = None
                    self._active_run_epoch = None

    def _pause_for_reason(self, task_id: str, run_epoch: int, reason: str) -> None:
        try:
            self.state_machine.pause_task(task_id, reason=reason, expected_run_epoch=run_epoch)
        except TaskConflictError:
            pass

    async def _run_source_check_with_retry(
        self,
        check_fn: Callable[[], _SourceCheckOutcome],
        *,
        task_id: str,
        run_epoch: int,
    ) -> _SourceCheckOutcome:
        outcome = await asyncio.to_thread(check_fn)
        if outcome.status != "IO_ERROR":
            return outcome
        for delay in self.source_io_retry_delays:
            if not self._is_epoch_active(task_id, run_epoch, ("PREPROCESSING",)):
                return outcome
            if delay > 0:
                await asyncio.sleep(delay)
            outcome = await asyncio.to_thread(check_fn)
            if outcome.status != "IO_ERROR":
                return outcome
        return outcome

    def _pause_for_source_io_error(
        self,
        task_id: str,
        run_epoch: int,
        video_id: str,
        *,
        keep_status: str,
        error_message: str | None,
    ) -> None:
        self._mark_video_status(
            video_id,
            keep_status,
            f"源视频瞬时读取失败（可修复后继续任务）: {error_message or 'I/O error'}",
        )
        self._pause_for_reason(task_id, run_epoch, "SOURCE_IO_ERROR")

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
        ready_videos_count = sum(
            1 for v in videos if v["status"] in ("DONE", "DUPLICATE_VIDEO")
        )
        io_blocked_videos: list[tuple[str, str, str]] = []

        for video in videos:
            if not self._is_epoch_active(task_id, run_epoch, ("PREPROCESSING",)):
                return False
            if self._pause_for_low_disk_if_needed(task_id, run_epoch):
                return False

            if video["status"] not in ("PENDING", "PROBING", "EXTRACTING"):
                continue

            video_id = str(video["video_id"])
            source_path = Path(video["source_path"])
            keep_io_status = (
                "EXTRACTING"
                if video["sha256"] is not None and video["duration_ms"] is not None
                else "PENDING"
            )

            real_video_path: Path | None = None
            val_io_error: str | None = None
            val_missing_error: str | None = None
            for attempt_idx in range(len(self.source_io_retry_delays) + 1):
                try:
                    real_video_path = await asyncio.to_thread(
                        validate_video_file, source_path, allowed_roots
                    )
                    val_io_error = None
                    val_missing_error = None
                    break
                except (PathAccessDenied, ValueError) as exc:
                    self._mark_video_status(
                        video_id,
                        "SOURCE_CHANGED" if video["sha256"] else "PROBE_FAILED",
                        str(exc),
                    )
                    real_video_path = None
                    val_io_error = None
                    val_missing_error = None
                    break
                except OSError as exc:
                    if _is_disk_full_error(exc):
                        raise
                    if _is_confirmed_missing_oserror(exc):
                        val_missing_error = str(exc)
                        val_io_error = None
                    else:
                        val_io_error = str(exc)
                        val_missing_error = None
                    if attempt_idx < len(self.source_io_retry_delays):
                        if not self._is_epoch_active(task_id, run_epoch, ("PREPROCESSING",)):
                            return False
                        delay = self.source_io_retry_delays[attempt_idx]
                        if delay > 0:
                            await asyncio.sleep(delay)

            if val_missing_error is not None:
                root_unavail = await asyncio.to_thread(
                    _is_allowed_root_unavailable, source_path, allowed_roots
                )
                if root_unavail is not None:
                    val_io_error = f"{root_unavail} ({val_missing_error})"
                else:
                    self._mark_video_status(
                        video_id,
                        "SOURCE_CHANGED" if video["sha256"] else "PROBE_FAILED",
                        val_missing_error,
                    )
                    continue

            if val_io_error is not None:
                io_blocked_videos.append((video_id, keep_io_status, val_io_error))
                continue
            if real_video_path is None:
                continue

            video_seek_offset_ms = 0
            # Probe if not probed yet; verify unchanged if resuming an EXTRACTING video.
            if video["sha256"] is None or video["duration_ms"] is None:
                self._mark_video_status(video_id, "PROBING", None)
                fingerprint = None
                fp_io_error: str | None = None
                fp_missing_error: str | None = None
                for attempt_idx in range(len(self.source_io_retry_delays) + 1):
                    try:
                        fingerprint = await asyncio.to_thread(
                            compute_file_fingerprint, real_video_path
                        )
                        fp_io_error = None
                        fp_missing_error = None
                        break
                    except VideoProbeError as exc:
                        root_unavail = await asyncio.to_thread(
                            _is_allowed_root_unavailable, source_path, allowed_roots
                        )
                        if root_unavail is not None or _looks_like_source_io_error_message(
                            str(exc)
                        ):
                            fp_io_error = root_unavail or str(exc)
                            if attempt_idx < len(self.source_io_retry_delays):
                                if not self._is_epoch_active(
                                    task_id, run_epoch, ("PREPROCESSING",)
                                ):
                                    return False
                                delay = self.source_io_retry_delays[attempt_idx]
                                if delay > 0:
                                    await asyncio.sleep(delay)
                                continue
                            break
                        self._mark_video_status(video_id, "PROBE_FAILED", str(exc))
                        fingerprint = None
                        fp_io_error = None
                        fp_missing_error = None
                        break
                    except OSError as exc:
                        if _is_disk_full_error(exc):
                            raise
                        if _is_confirmed_missing_oserror(exc):
                            fp_missing_error = str(exc)
                            fp_io_error = None
                        else:
                            fp_io_error = str(exc)
                            fp_missing_error = None
                        if attempt_idx < len(self.source_io_retry_delays):
                            if not self._is_epoch_active(task_id, run_epoch, ("PREPROCESSING",)):
                                return False
                            delay = self.source_io_retry_delays[attempt_idx]
                            if delay > 0:
                                await asyncio.sleep(delay)

                if fp_missing_error is not None:
                    root_unavail = await asyncio.to_thread(
                        _is_allowed_root_unavailable, source_path, allowed_roots
                    )
                    if root_unavail is not None:
                        fp_io_error = f"{root_unavail} ({fp_missing_error})"
                    else:
                        self._mark_video_status(video_id, "PROBE_FAILED", fp_missing_error)
                        continue

                if fp_io_error is not None:
                    io_blocked_videos.append((video_id, "PENDING", fp_io_error))
                    continue
                if fingerprint is None:
                    continue

                if fingerprint.sha256 in seen_sha256:
                    self._save_video_fingerprint(
                        video_id, fingerprint, status="DUPLICATE_VIDEO"
                    )
                    ready_videos_count += 1
                    continue

                probe = None
                probe_io_error: str | None = None
                probe_terminal_error: str | None = None
                for attempt_idx in range(len(self.source_io_retry_delays) + 1):
                    try:
                        probe = await probe_video(real_video_path, semaphore=self._ffmpeg_sem)
                        probe_io_error = None
                        probe_terminal_error = None
                        break
                    except OSError as exc:
                        if _is_disk_full_error(exc):
                            raise
                        root_unavail = await asyncio.to_thread(
                            _is_allowed_root_unavailable, source_path, allowed_roots
                        )
                        if _is_confirmed_missing_oserror(exc) and root_unavail is None:
                            probe_terminal_error = str(exc)
                            probe_io_error = None
                            break
                        probe_io_error = root_unavail or str(exc)
                        if attempt_idx < len(self.source_io_retry_delays):
                            if not self._is_epoch_active(task_id, run_epoch, ("PREPROCESSING",)):
                                return False
                            delay = self.source_io_retry_delays[attempt_idx]
                            if delay > 0:
                                await asyncio.sleep(delay)
                    except VideoProbeError as exc:
                        err_text = str(exc)
                        msg_is_io = _looks_like_source_io_error_message(err_text)
                        root_unavail = await asyncio.to_thread(
                            _is_allowed_root_unavailable, source_path, allowed_roots
                        )
                        src_check = await asyncio.to_thread(
                            _verify_source_status_compat,
                            real_video_path,
                            expected_dev=fingerprint.file_dev,
                            expected_ino=fingerprint.file_ino,
                            expected_size=fingerprint.file_size_bytes,
                            expected_mtime_ns=fingerprint.mtime_ns,
                            expected_sample_sha256=fingerprint.sample_sha256,
                            expected_sha256=fingerprint.sha256,
                        )
                        if msg_is_io or root_unavail is not None or src_check.status == "IO_ERROR":
                            probe_io_error = root_unavail or src_check.error or err_text
                            if attempt_idx < len(self.source_io_retry_delays):
                                if not self._is_epoch_active(
                                    task_id, run_epoch, ("PREPROCESSING",)
                                ):
                                    return False
                                delay = self.source_io_retry_delays[attempt_idx]
                                if delay > 0:
                                    await asyncio.sleep(delay)
                                continue
                            break
                        probe_terminal_error = err_text
                        probe_io_error = None
                        break

                if probe_io_error is not None:
                    io_blocked_videos.append((video_id, "PENDING", probe_io_error))
                    continue
                if probe is None:
                    self._save_video_fingerprint(
                        video_id,
                        fingerprint,
                        status="PROBE_FAILED",
                        error_message=probe_terminal_error or "视频探测失败",
                    )
                    continue

                seen_sha256.add(fingerprint.sha256)
                self._save_video_probe(video_id, fingerprint, probe)
                video_seek_offset_ms = _compute_seek_offset_ms(probe)
                self._video_seek_offsets[video_id] = video_seek_offset_ms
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
                resume_check = await self._run_source_check_with_retry(
                    lambda p=real_video_path, v=video: _verify_source_status_compat(
                        p,
                        expected_dev=v["file_dev"],
                        expected_ino=v["file_ino"],
                        expected_size=v["file_size_bytes"],
                        expected_mtime_ns=v["mtime_ns"],
                        expected_sample_sha256=v["sample_sha256"],
                        expected_sha256=v["sha256"],
                    ),
                    task_id=task_id,
                    run_epoch=run_epoch,
                )
                if resume_check.status == "IO_ERROR":
                    io_blocked_videos.append(
                        (video_id, "EXTRACTING", resume_check.error or "I/O error")
                    )
                    continue
                if resume_check.status != "UNCHANGED":
                    root_unavail = await asyncio.to_thread(
                        _is_allowed_root_unavailable, source_path, allowed_roots
                    )
                    if root_unavail is not None:
                        io_blocked_videos.append((video_id, "EXTRACTING", root_unavail))
                        continue
                    self._mark_video_status(
                        video_id,
                        "SOURCE_CHANGED",
                        resume_check.error or "源视频文件已变更",
                    )
                    continue
                if resume_check.snapshot is not None:
                    snap = resume_check.snapshot
                    if (
                        video["file_dev"] != snap.file_dev
                        or video["file_ino"] != snap.file_ino
                        or video["file_size_bytes"] != snap.file_size_bytes
                        or video["mtime_ns"] != snap.mtime_ns
                    ):
                        video["file_dev"] = snap.file_dev
                        video["file_ino"] = snap.file_ino
                        video["file_size_bytes"] = snap.file_size_bytes
                        video["mtime_ns"] = snap.mtime_ns
                        with self.database.write_tx() as conn:
                            conn.execute(
                                """
                                UPDATE videos
                                SET file_dev = ?, file_ino = ?, file_size_bytes = ?,
                                    mtime_ns = ?, updated_at = ?
                                WHERE video_id = ?
                                """,
                                (
                                    snap.file_dev,
                                    snap.file_ino,
                                    snap.file_size_bytes,
                                    snap.mtime_ns,
                                    utc_now(),
                                    video_id,
                                ),
                            )
                if video_id in self._video_seek_offsets:
                    video_seek_offset_ms = self._video_seek_offsets[video_id]
                elif _callable_accepts_kwarg(extract_frame_to_tmp, "seek_offset_ms"):
                    try:
                        resumed_probe = await probe_video(
                            real_video_path, semaphore=self._ffmpeg_sem
                        )
                        video_seek_offset_ms = _compute_seek_offset_ms(resumed_probe)
                    except (VideoProbeError, OSError):
                        video_seek_offset_ms = 0
                    self._video_seek_offsets[video_id] = video_seek_offset_ms

            timestamps_ms = compute_sample_timestamps_ms(
                int(video["duration_ms"]), frame_interval_sec
            )
            failed_count = int(video["failed_frame_count"] or 0)
            video_aborted = False
            video_io_error: str | None = None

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

                pre_check = await self._run_source_check_with_retry(
                    lambda p=real_video_path, v=video: _verify_source_status_compat(
                        p,
                        expected_dev=v["file_dev"],
                        expected_ino=v["file_ino"],
                        expected_size=v["file_size_bytes"],
                        expected_mtime_ns=v["mtime_ns"],
                        expected_sample_sha256=v["sample_sha256"],
                        expected_sha256=v["sha256"],
                    ),
                    task_id=task_id,
                    run_epoch=run_epoch,
                )
                if pre_check.status == "IO_ERROR":
                    video_io_error = pre_check.error or "I/O error"
                    video_aborted = True
                    break
                if pre_check.status != "UNCHANGED" or pre_check.snapshot is None:
                    root_unavail = await asyncio.to_thread(
                        _is_allowed_root_unavailable, source_path, allowed_roots
                    )
                    if root_unavail is not None:
                        video_io_error = root_unavail
                        video_aborted = True
                        break
                    self._mark_video_status(
                        video_id,
                        "SOURCE_CHANGED",
                        pre_check.error or "抽帧前校验源视频已变更",
                    )
                    video_aborted = True
                    break
                pre_stat = pre_check.snapshot

                tmp_jpg = self.config.tmp_dir / f"{task_id}_{frame_id}_{uuid.uuid4().hex[:8]}.jpg"
                extracted_tmp_path: Path | None = None
                try:
                    extracted = None
                    extract_io_error: str | None = None
                    extract_source_changed: str | None = None
                    extract_frame_error: str | None = None
                    for attempt_idx in range(len(self.source_io_retry_delays) + 1):
                        try:
                            extracted = await _extract_frame_to_tmp_compat(
                                video_path=real_video_path,
                                stream_index=int(video["stream_index"]),
                                target_t_ms=target_t_ms,
                                stream_start_ms=int(video["stream_start_ms"] or 0),
                                tmp_jpg_path=tmp_jpg,
                                semaphore=self._ffmpeg_sem,
                                seek_offset_ms=video_seek_offset_ms,
                            )
                            extract_io_error = None
                            extract_source_changed = None
                            extract_frame_error = None
                            break
                        except (OSError, FrameExtractionError) as exc:
                            if _is_disk_full_error(exc):
                                raise
                            tmp_jpg.unlink(missing_ok=True)
                            err_text = str(exc)
                            msg_is_io = (
                                (
                                    isinstance(exc, OSError)
                                    and not _is_confirmed_missing_oserror(exc)
                                )
                                or _looks_like_source_io_error_message(err_text)
                            )
                            root_unavail = await asyncio.to_thread(
                                _is_allowed_root_unavailable, source_path, allowed_roots
                            )
                            src_check = await asyncio.to_thread(
                                _verify_source_status_compat,
                                real_video_path,
                                expected_dev=video["file_dev"],
                                expected_ino=video["file_ino"],
                                expected_size=video["file_size_bytes"],
                                expected_mtime_ns=video["mtime_ns"],
                                expected_sample_sha256=video["sample_sha256"],
                                expected_sha256=video["sha256"],
                            )
                            if (
                                msg_is_io
                                or root_unavail is not None
                                or src_check.status == "IO_ERROR"
                            ):
                                extract_io_error = root_unavail or src_check.error or err_text
                                if attempt_idx < len(self.source_io_retry_delays):
                                    if not self._is_epoch_active(
                                        task_id, run_epoch, ("PREPROCESSING",)
                                    ):
                                        return False
                                    delay = self.source_io_retry_delays[attempt_idx]
                                    if delay > 0:
                                        await asyncio.sleep(delay)
                                    continue
                                break
                            if src_check.status == "CHANGED":
                                extract_source_changed = src_check.error or "抽帧期间源视频已变更"
                                break
                            extract_frame_error = (
                                f"连续抽帧失败: {exc}" if isinstance(exc, OSError) else err_text
                            )
                            break

                    if extract_io_error is not None:
                        video_io_error = extract_io_error
                        video_aborted = True
                        break
                    if extract_source_changed is not None:
                        self._mark_video_status(
                            video_id, "SOURCE_CHANGED", extract_source_changed
                        )
                        video_aborted = True
                        break
                    if extracted is None:
                        failed_count = self._record_frame_extract_failure(
                            video_id, frame_id, failed_count
                        )
                        if failed_count >= MAX_FAILED_FRAMES_PER_VIDEO:
                            self._mark_video_status(
                                video_id, "ERROR", extract_frame_error or "连续抽帧失败"
                            )
                            video_aborted = True
                            break
                        continue

                    extracted_tmp_path = extracted.tmp_path

                    # Post-extraction stat + sample-hash verification against in-place replacement.
                    post_check = await self._run_source_check_with_retry(
                        lambda p=real_video_path, s=pre_stat, v=video: (
                            _verify_post_extract_status_compat(
                                p,
                                s,
                                expected_sample_sha256=v["sample_sha256"],
                            )
                        ),
                        task_id=task_id,
                        run_epoch=run_epoch,
                    )
                    if post_check.status == "IO_ERROR":
                        video_io_error = post_check.error or "I/O error"
                        video_aborted = True
                        break
                    if post_check.status != "UNCHANGED":
                        root_unavail = await asyncio.to_thread(
                            _is_allowed_root_unavailable, source_path, allowed_roots
                        )
                        if root_unavail is not None:
                            video_io_error = root_unavail
                            video_aborted = True
                            break
                        self._mark_video_status(
                            video_id,
                            "SOURCE_CHANGED",
                            post_check.error or "抽帧期间源视频被替换",
                        )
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
                            committed_dup = self._commit_duplicate_frame(
                                frame_id=frame_id,
                                width=extracted.width,
                                height=extracted.height,
                                actual_pts_ms=extracted.actual_pts_ms,
                                blank_result=blank_result,
                                dhash=dhash,
                                match=dup_match,
                            )
                            if committed_dup:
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

            if video_io_error is not None:
                io_blocked_videos.append((video_id, "EXTRACTING", video_io_error))
            elif not video_aborted:
                self._mark_video_status(video_id, "DONE", None)
                ready_videos_count += 1

        if io_blocked_videos:
            if ready_videos_count == 0:
                for blocked_vid, keep_status, io_err in io_blocked_videos:
                    self._mark_video_status(
                        blocked_vid,
                        keep_status,
                        f"源视频瞬时读取失败（可修复后继续任务）: {io_err or 'I/O error'}",
                    )
                self._pause_for_reason(task_id, run_epoch, "SOURCE_IO_ERROR")
                return False
            for blocked_vid, _keep_status, io_err in io_blocked_videos:
                self._mark_video_status(
                    blocked_vid,
                    "ERROR",
                    f"SOURCE_IO_ERROR: {io_err or 'I/O error'}",
                )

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
    ) -> bool:
        now = utc_now()
        with self.database.write_tx() as conn:
            ref_exists = conn.execute(
                "SELECT 1 FROM frames WHERE frame_id = ? AND preprocess_status = 'RETAINED'",
                (match.duplicate_of,),
            ).fetchone()
            if ref_exists is None:
                return False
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
        return True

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

        def _on_attempt_done(
            done_task: asyncio.Task[None], eid: str, lease: BatchLease
        ) -> None:
            in_flight.discard(done_task)
            per_endpoint_in_flight[eid] = max(0, per_endpoint_in_flight[eid] - 1)
            self.dispatcher.release_lease_tracking(lease)
            wake_event.set()

        enospc_hit = False
        batch_write_error = False
        write_back_reclaim_counts: dict[int, int] = {}
        max_write_back_reclaims = max(2, max_retries + 1)

        live_max_conc_by_id: dict[str, int] = {}
        live_ver_by_id: dict[str, int] = {}
        with self.database.read_snapshot() as conn:
            for live_ep in get_endpoints_by_ids(conn, endpoint_ids):
                live_eid = str(live_ep["endpoint_id"])
                live_max_conc_by_id[live_eid] = max(
                    1, int(live_ep.get("max_concurrency", 4))
                )
                live_ver_by_id[live_eid] = int(live_ep.get("config_version", 1))

        def _pause_for_batch_write_error(secret_val: str | None) -> None:
            nonlocal enospc_hit, batch_write_error
            batch_write_error = True
            try:
                self.state_machine.pause_task(
                    task_id,
                    reason="BATCH_WRITE_ERROR",
                    expected_run_epoch=run_epoch,
                )
            except Exception as pause_exc:
                if _is_disk_full_error(pause_exc):
                    enospc_hit = True
                    self._handle_enospc(task_id, run_epoch)
                else:
                    logger.error(
                        "Failed to pause task %s on BATCH_WRITE_ERROR: %s",
                        task_id,
                        _scrub_secret_text(str(pause_exc), secret_val),
                    )
            wake_event.set()

        async def _execute_attempt(lease: BatchLease, endpoint: dict[str, Any]) -> None:
            nonlocal enospc_hit, batch_write_error
            attempt_secrets: list[str] = []
            ep_id = str(endpoint["endpoint_id"])
            limiter_conc = live_max_conc_by_id.get(
                ep_id, max(1, int(endpoint.get("max_concurrency", 4)))
            )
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
                    limiter_max_concurrency=limiter_conc,
                    _secret_sink=attempt_secrets,
                )
                write_back_reclaim_counts.pop(lease.batch_id, None)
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
                    await asyncio.to_thread(
                        self.dispatcher.commit_failure_or_retry,
                        lease,
                        error_code="INTERNAL_ERROR",
                        error_message=safe_msg[:500],
                        max_retries=max_retries,
                        record_endpoint_failure=False,
                        cooldown_sec=cooldown_sec,
                    )
                    write_back_reclaim_counts.pop(lease.batch_id, None)
                except Exception as commit_exc:
                    if _is_disk_full_error(commit_exc):
                        enospc_hit = True
                        self._handle_enospc(task_id, run_epoch)
                        wake_event.set()
                        return
                    logger.error(
                        "Failed to commit INTERNAL_ERROR for batch %s: %s",
                        lease.batch_id,
                        _scrub_secret_text(str(commit_exc), secret_val),
                    )
                    reclaim_outcome: bool | None = None
                    for reclaim_try in range(2):
                        if reclaim_try > 0:
                            await asyncio.sleep(0.05)
                        try:
                            reclaim_outcome = await asyncio.to_thread(
                                self.dispatcher.reclaim_single_lease, lease
                            )
                            break
                        except Exception as reclaim_exc:
                            if _is_disk_full_error(reclaim_exc):
                                enospc_hit = True
                                self._handle_enospc(task_id, run_epoch)
                                wake_event.set()
                                return
                            logger.error(
                                "Failed CAS reclaim for batch %s (attempt %d): %s",
                                lease.batch_id,
                                reclaim_try + 1,
                                _scrub_secret_text(str(reclaim_exc), secret_val),
                            )
                    if reclaim_outcome is True:
                        wb_count = write_back_reclaim_counts.get(lease.batch_id, 0) + 1
                        write_back_reclaim_counts[lease.batch_id] = wb_count
                        if wb_count >= max_write_back_reclaims:
                            logger.error(
                                "Batch %s hit consecutive write-back reclaim cap (%d/%d); "
                                "pausing task %s with BATCH_WRITE_ERROR",
                                lease.batch_id,
                                wb_count,
                                max_write_back_reclaims,
                                task_id,
                            )
                            _pause_for_batch_write_error(secret_val)
                    elif reclaim_outcome is False:
                        already_committed_terminal = False
                        still_owned_or_unknown = False
                        try:
                            with self.database.read_snapshot() as rconn:
                                brow = rconn.execute(
                                    """
                                    SELECT status, is_active, attempt_id
                                    FROM frame_batches
                                    WHERE batch_id = ?
                                    """,
                                    (lease.batch_id,),
                                ).fetchone()
                            if (
                                brow is None
                                or int(brow["is_active"]) != 1
                                or str(brow["status"]) in ("SUCCEEDED", "FAILED")
                            ):
                                already_committed_terminal = True
                            elif (
                                str(brow["status"]) == "RUNNING"
                                and brow["attempt_id"] == lease.attempt_id
                            ):
                                still_owned_or_unknown = True
                        except Exception:
                            still_owned_or_unknown = True
                        if already_committed_terminal:
                            write_back_reclaim_counts.pop(lease.batch_id, None)
                        elif still_owned_or_unknown:
                            _pause_for_batch_write_error(secret_val)
                    else:
                        _pause_for_batch_write_error(secret_val)
            finally:
                self.dispatcher.release_lease_tracking(lease)

        active_limiter_eids: list[str] = []
        owner_token = f"{task_id}:{run_epoch}"
        last_disk_check = -1e9
        try:
            if self.limiter_pool is not None:
                set_limit_accepts_ver = _callable_accepts_kwarg(
                    self.limiter_pool.set_limit, "version"
                )
                for eid in endpoint_ids:
                    if eid in live_max_conc_by_id:
                        if set_limit_accepts_ver:
                            self.limiter_pool.set_limit(
                                eid, live_max_conc_by_id[eid], version=live_ver_by_id[eid]
                            )
                        else:
                            self.limiter_pool.set_limit(eid, live_max_conc_by_id[eid])
                    self._set_limiter_main_active(True, endpoint_id=eid, owner=owner_token)
                    active_limiter_eids.append(eid)

            while self._is_epoch_active(task_id, run_epoch, ("RUNNING",)):
                if enospc_hit or self._is_enospc_flagged():
                    if not enospc_hit:
                        self._handle_enospc(task_id, run_epoch)
                    return

                if batch_write_error:
                    try:
                        self.state_machine.pause_task(
                            task_id,
                            reason="BATCH_WRITE_ERROR",
                            expected_run_epoch=run_epoch,
                        )
                    except TaskConflictError:
                        pass
                    return

                now_mono = self._monotonic()
                if now_mono - last_disk_check >= self.disk_check_interval_sec:
                    last_disk_check = now_mono
                    if self._pause_for_low_disk_if_needed(task_id, run_epoch):
                        return

                dispatched_any = False
                snap_fn = (
                    getattr(self.limiter_pool, "snapshot", None)
                    if self.limiter_pool is not None
                    else None
                )
                for eid in endpoint_ids:
                    ep = endpoint_by_id[eid]
                    snapshot_max_conc = max(1, int(ep.get("max_concurrency", 4)))
                    live_max_conc = live_max_conc_by_id.get(eid)
                    max_conc = (
                        min(snapshot_max_conc, live_max_conc)
                        if live_max_conc is not None
                        else snapshot_max_conc
                    )
                    if callable(snap_fn):
                        pool_cap = int(snap_fn(eid).max_concurrency)
                        if pool_cap > 0:
                            max_conc = min(max_conc, pool_cap)
                    while per_endpoint_in_flight[eid] < max_conc:
                        if batch_write_error or enospc_hit:
                            break
                        lease = self.dispatcher.acquire_lease(
                            task_id=task_id,
                            expected_run_epoch=run_epoch,
                            endpoint_snapshot=ep,
                        )
                        if lease is None:
                            break
                        dispatched_any = True
                        per_endpoint_in_flight[eid] += 1
                        try:
                            attempt_task = asyncio.create_task(_execute_attempt(lease, ep))
                            in_flight.add(attempt_task)
                            attempt_task.add_done_callback(
                                lambda t, ep_id=eid, b_lease=lease: _on_attempt_done(
                                    t, ep_id, b_lease
                                )
                            )
                        except BaseException:
                            per_endpoint_in_flight[eid] = max(
                                0, per_endpoint_in_flight[eid] - 1
                            )
                            self.dispatcher.release_lease_tracking(lease)
                            raise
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

                    with self.database.read_snapshot() as conn:
                        status_counts = dict(
                            conn.execute(
                                """
                                SELECT fb.status, COUNT(*)
                                FROM frame_batches fb
                                JOIN frames f ON f.frame_id = fb.frame_id
                                WHERE fb.task_id = ?
                                  AND fb.is_active = 1
                                  AND f.preprocess_status = 'RETAINED'
                                  AND fb.status IN ('PENDING', 'RUNNING')
                                GROUP BY fb.status
                                """,
                                (task_id,),
                            ).fetchall()
                        )
                    running_orphans = int(status_counts.get("RUNNING", 0))
                    if running_orphans > 0:
                        logger.error(
                            "Detected %d orphaned RUNNING batches for task %s with no live "
                            "coroutines; pausing with BATCH_WRITE_ERROR",
                            running_orphans,
                            task_id,
                        )
                        try:
                            self.state_machine.pause_task(
                                task_id,
                                reason="BATCH_WRITE_ERROR",
                                expected_run_epoch=run_epoch,
                            )
                        except TaskConflictError:
                            pass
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
            try:
                if in_flight:
                    pending_tasks = list(in_flight)
                    for task in pending_tasks:
                        task.cancel()
                    cancelled_exc: asyncio.CancelledError | None = None
                    while pending_tasks:
                        try:
                            await asyncio.gather(*pending_tasks, return_exceptions=True)
                            pending_tasks = [t for t in pending_tasks if not t.done()]
                        except asyncio.CancelledError as exc:
                            cancelled_exc = exc
                            for task in pending_tasks:
                                if not task.done():
                                    task.cancel()
                    if cancelled_exc is not None:
                        raise cancelled_exc
            finally:
                if self.limiter_pool is not None and active_limiter_eids:
                    with self._runner_state_lock:
                        still_owner = (self._active_task_id, self._active_run_epoch) in (
                            (task_id, run_epoch),
                            (None, None),
                        )
                    if self._limiter_accepts_owner() or still_owner:
                        for eid in active_limiter_eids:
                            self._set_limiter_main_active(
                                False, endpoint_id=eid, owner=owner_token
                            )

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
        limiter_max_concurrency: int | None = None,
        _secret_sink: list[str] | None = None,
    ) -> None:
        with self.database.read_snapshot() as conn:
            frame_row = conn.execute(
                "SELECT file_name, width, height FROM frames WHERE frame_id = ?",
                (lease.frame_id,),
            ).fetchone()
        if frame_row is None or not frame_row["width"] or not frame_row["height"]:
            await asyncio.to_thread(
                self.dispatcher.commit_failure_or_retry,
                lease,
                error_code="MISSING_FRAME",
                error_message="帧记录或尺寸缺失",
                max_retries=0,
                record_endpoint_failure=False,
                cooldown_sec=cooldown_sec,
                reenter_cooldown_on_probe=False,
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
            api_key = await asyncio.to_thread(self._api_key_provider, endpoint)
        except Exception as exc:
            await asyncio.to_thread(
                self.dispatcher.handle_endpoint_fault,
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
            await asyncio.to_thread(
                self.dispatcher.commit_failure_or_retry,
                lease,
                error_code="MISSING_FILE",
                error_message=_scrub_secret_text(f"读取保留帧失败: {exc}", api_key)
                or "读取保留帧失败",
                max_retries=0,
                record_endpoint_failure=False,
                cooldown_sec=cooldown_sec,
                reenter_cooldown_on_probe=False,
            )
            return

        prompt = build_batch_prompt(
            batch_targets,
            mode=mode,
            parser_profile=parser_profile,
            coord_space=guardrail_config.coord_space,
        )

        endpoint_id = str(endpoint["endpoint_id"])
        max_conc = max(
            1,
            int(
                limiter_max_concurrency
                if limiter_max_concurrency is not None
                else endpoint.get("max_concurrency", 4)
            ),
        )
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
                await asyncio.to_thread(
                    self.dispatcher.handle_endpoint_fault,
                    lease,
                    error_code=err_code,
                    error_message=err_msg,
                    cooldown_sec=cooldown_sec,
                )
            elif err_code == "TIMEOUT":
                await asyncio.to_thread(
                    self.dispatcher.reclaim_single_attempt_timeout,
                    lease,
                    max_retries=max_retries,
                    error_message=err_msg,
                    cooldown_sec=cooldown_sec,
                )
            else:
                await asyncio.to_thread(
                    self.dispatcher.commit_failure_or_retry,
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
            await asyncio.to_thread(
                self.dispatcher.commit_failure_or_retry,
                lease,
                error_code="PARSE_ERROR",
                error_message=_scrub_secret_text(str(exc), api_key) or "响应解析失败",
                max_retries=max_retries,
                raw_response_excerpt=_scrub_secret_text(call_result.raw_response_excerpt, api_key),
                record_endpoint_failure=False,
                cooldown_sec=cooldown_sec,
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
            detections, judgments = _evaluate_detection_batch_compat(
                parsed,
                batch_targets=batch_targets,
                tile=tile,
                sent_size=sent_size,
                frame_size=(frame_w, frame_h),
                config=guardrail_config,
            )

        await asyncio.to_thread(
            self.dispatcher.commit_success,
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

        archived_targets = [
            str(t.get("name") or t["target_id"])
            for t in targets
            if int(t.get("archived", 0)) == 1
        ]
        if archived_targets:
            raise InvalidTaskConfigError(f"已归档目标无法用于任务或试测: {archived_targets}")

        if len(endpoints) != len(unique_endpoint_ids):
            found = {str(ep["endpoint_id"]) for ep in endpoints}
            missing = [eid for eid in unique_endpoint_ids if eid not in found]
            raise InvalidTaskConfigError(f"存在未找到的模型节点 ID: {missing}")

        mode, warnings = validate_task_endpoints(
            endpoints, allow_mixed_endpoints=allow_mixed_endpoints
        )
        try:
            validate_coord_space_compatibility(endpoints, coord_space)
        except EndpointConfigError as exc:
            raise InvalidTaskConfigError(str(exc)) from exc
        resolved_videos = await _run_in_thread_drain_on_cancel(
            collect_video_paths, video_paths, allowed_roots
        )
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
            *,
            frame_tile_cache: dict[tuple[int, int], tuple[str, tuple[int, int]]],
            frame_tile_locks: dict[tuple[int, int], asyncio.Lock],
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
            local_sem = asyncio.Semaphore(max_conc) if self.limiter_pool is None else None

            async def _get_or_prepare_tile(tile: TileSpec) -> tuple[str, tuple[int, int]]:
                cache_key = (tile.tile_index, max_image_edge)
                cached = frame_tile_cache.get(cache_key)
                if cached is not None:
                    return cached
                lock = frame_tile_locks.setdefault(cache_key, asyncio.Lock())
                async with lock:
                    cached = frame_tile_cache.get(cache_key)
                    if cached is not None:
                        return cached
                    prepared = await _run_in_thread_drain_on_cancel(
                        _prepare_tile_data_url,
                        frame_path,
                        tile,
                        max_image_edge=max_image_edge,
                    )
                    frame_tile_cache[cache_key] = prepared
                    return prepared

            async def _run_batch(tile: TileSpec, entry: dict[str, Any]) -> dict[str, Any]:
                b_targets = [
                    targets_by_id[tid] for tid in entry["target_ids"] if tid in targets_by_id
                ]
                t_names = [str(t["name"]) for t in b_targets]
                batch_start = self._monotonic()

                def _batch_error_result(
                    *,
                    err_code: str,
                    err_msg: str,
                    finish_reason: str | None = None,
                    latency_ms: int | None = None,
                    prompt_tokens: int | None = None,
                    completion_tokens: int | None = None,
                    raw_text: str = "",
                ) -> dict[str, Any]:
                    safe_msg = _scrub_secret_text(err_msg, api_key) or err_code
                    return {
                        "tile_index": tile.tile_index,
                        "batch_index": int(entry["batch_index"]),
                        "ok": False,
                        "finish_reason": finish_reason,
                        "error_code": err_code,
                        "error_message": safe_msg,
                        "latency_ms": (
                            latency_ms
                            if latency_ms is not None
                            else max(0, round((self._monotonic() - batch_start) * 1000))
                        ),
                        "prompt_tokens": prompt_tokens,
                        "completion_tokens": completion_tokens,
                        "raw_text": _scrub_secret_text(raw_text, api_key) or "",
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

                async def _prepare_and_call() -> tuple[
                    tuple[int, int] | None, Any | None, dict[str, Any] | None
                ]:
                    try:
                        image_url, sent_size = await _get_or_prepare_tile(tile)
                    except (
                        OSError,
                        SyntaxError,
                        ValueError,
                        Image.DecompressionBombError,
                    ) as exc:
                        if _is_disk_full_error(exc):
                            raise
                        return (
                            None,
                            None,
                            _batch_error_result(
                                err_code="FRAME_READ_ERROR",
                                err_msg=f"读取或解码试测帧失败: {exc}",
                            ),
                        )
                    except Exception as exc:
                        if _is_disk_full_error(exc):
                            raise
                        return (
                            None,
                            None,
                            _batch_error_result(
                                err_code="INTERNAL_ERROR",
                                err_msg=f"准备试测图像失败: {exc}",
                            ),
                        )

                    try:
                        prompt = build_batch_prompt(
                            b_targets,
                            mode=ep_mode,
                            parser_profile=parser_profile,
                            coord_space=guardrail_config.coord_space,
                        )
                        call_res = await self.openai_client.call_vision(
                            base_url=str(endpoint["base_url"]),
                            model=ep_model,
                            image_url=image_url,
                            prompt=prompt,
                            timeout_sec=timeout_sec,
                            api_key=api_key,
                        )
                    except Exception as exc:
                        if _is_disk_full_error(exc):
                            raise
                        return (
                            None,
                            None,
                            _batch_error_result(
                                err_code="REQUEST_ERROR",
                                err_msg=f"试测推理调用异常: {exc}",
                            ),
                        )
                    return sent_size, call_res, None

                if self.limiter_pool is not None:
                    async with self.limiter_pool.acquire(
                        ep_id, max_conc, TrafficClass.SAMPLE_TEST
                    ):
                        sent_size, call_res, early_err = await _prepare_and_call()
                else:
                    assert local_sem is not None
                    async with local_sem:
                        sent_size, call_res, early_err = await _prepare_and_call()

                if early_err is not None:
                    return early_err
                assert sent_size is not None and call_res is not None

                raw_text = (
                    call_res.content
                    if call_res.ok and call_res.content is not None
                    else (call_res.raw_response_excerpt or "")
                )
                raw_text = _scrub_secret_text(raw_text, api_key) or ""
                if not call_res.ok:
                    err_code = call_res.error_code or "REQUEST_ERROR"
                    err_msg = _scrub_secret_text(call_res.error_message, api_key) or "请求失败"
                    return _batch_error_result(
                        err_code=err_code,
                        err_msg=err_msg,
                        finish_reason=call_res.finish_reason,
                        latency_ms=call_res.latency_ms,
                        prompt_tokens=call_res.prompt_tokens,
                        completion_tokens=call_res.completion_tokens,
                        raw_text=raw_text,
                    )

                try:
                    parser = get_parser(parser_profile, mode=ep_mode)
                    parsed = parser.parse(call_res.content or "", t_names)
                except ParserError as exc:
                    return _batch_error_result(
                        err_code="PARSE_ERROR",
                        err_msg=str(exc) or "解析失败",
                        finish_reason=call_res.finish_reason,
                        latency_ms=call_res.latency_ms,
                        prompt_tokens=call_res.prompt_tokens,
                        completion_tokens=call_res.completion_tokens,
                        raw_text=raw_text,
                    )
                except Exception as exc:
                    return _batch_error_result(
                        err_code="INTERNAL_ERROR",
                        err_msg=f"试测解析异常: {exc}",
                        finish_reason=call_res.finish_reason,
                        latency_ms=call_res.latency_ms,
                        prompt_tokens=call_res.prompt_tokens,
                        completion_tokens=call_res.completion_tokens,
                        raw_text=raw_text,
                    )

                try:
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
                        eval_dets, judgments = _evaluate_detection_batch_compat(
                            parsed,
                            batch_targets=b_targets,
                            tile=tile,
                            sent_size=sent_size,
                            frame_size=(width, height),
                            config=guardrail_config,
                        )
                except Exception as exc:
                    return _batch_error_result(
                        err_code="INTERNAL_ERROR",
                        err_msg=f"试测护栏评估异常: {exc}",
                        finish_reason=call_res.finish_reason,
                        latency_ms=call_res.latency_ms,
                        prompt_tokens=call_res.prompt_tokens,
                        completion_tokens=call_res.completion_tokens,
                        raw_text=raw_text,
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

            batch_outcomes = await _gather_structured(
                [_run_batch(tile, entry) for tile in tiles for entry in batch_plan]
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
                    extracted = await _extract_frame_to_tmp_compat(
                        video_path=vpath,
                        stream_index=probe.stream_index,
                        target_t_ms=target_t_ms,
                        stream_start_ms=probe.stream_start_ms,
                        tmp_jpg_path=tmp_jpg,
                        semaphore=self._ffmpeg_sem,
                        seek_offset_ms=_compute_seek_offset_ms(probe),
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

                blank_res, _ = await _run_in_thread_drain_on_cancel(
                    _analyze_extracted_frame, extracted.tmp_path, blank_config
                )
                image_data_url = await _run_in_thread_drain_on_cancel(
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
                frame_tile_cache: dict[tuple[int, int], tuple[str, tuple[int, int]]] = {}
                frame_tile_locks: dict[tuple[int, int], asyncio.Lock] = {}
                ep_results = await _gather_structured(
                    [
                        _eval_endpoint_on_frame(
                            extracted.tmp_path,
                            extracted.width,
                            extracted.height,
                            ep,
                            frame_tile_cache=frame_tile_cache,
                            frame_tile_locks=frame_tile_locks,
                        )
                        for ep in endpoints
                    ]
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
            await asyncio.to_thread(shutil.rmtree, sample_dir, True)

        extract_failed_count = sum(
            1 for item in frames_out if item.get("preprocess_status") == "EXTRACT_FAILED"
        )
        return {
            "sample_count": len(chosen_samples),
            "extracted_count": retained_count + skipped_blank_count,
            "extract_failed_count": extract_failed_count,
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
