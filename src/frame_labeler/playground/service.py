"""Isolated Model Playground service with EXIF baking, quota/refcount protection, and NMS parity."""

from __future__ import annotations

import asyncio
import errno
import io
import json
import logging
import math
import os
import re
import shutil
import stat
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, TypeVar
from urllib.parse import quote, quote_plus

from PIL import Image, ImageOps

from frame_labeler.config import Config, utc_now
from frame_labeler.db.connection import Database
from frame_labeler.db.repositories import (
    get_endpoints_by_ids,
    get_setting,
    get_targets_by_ids,
)
from frame_labeler.inference.guardrails import (
    GuardrailConfig,
    TileRegion,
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
    compute_sample_timestamps_ms,
    extract_frame_bytes,
    extract_frame_to_tmp,
    run_in_thread_drain_on_cancel,
)
from frame_labeler.media.tiling import NMSBox, run_cross_tile_nms
from frame_labeler.media.video_probe import VideoProbeError, probe_video
from frame_labeler.scheduler.batching import DEFAULT_GROUP_NAME, build_batch_plan
from frame_labeler.security.paths import VIDEO_EXTENSIONS
from frame_labeler.security.secrets import SecretStore

logger = logging.getLogger(__name__)
_T = TypeVar("_T")


def _is_disk_full_error(exc: BaseException) -> bool:
    return isinstance(exc, OSError) and exc.errno == errno.ENOSPC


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

IMAGE_EXTENSIONS: frozenset[str] = frozenset({".jpg", ".jpeg", ".png", ".webp"})
DEFAULT_MAX_IMAGE_BYTES = 30 * 1024 * 1024
DEFAULT_MAX_VIDEO_BYTES = 500 * 1024 * 1024
DEFAULT_MAX_STORAGE_BYTES = 2 * 1024 * 1024 * 1024
DEFAULT_MAX_SESSIONS = 5
DEFAULT_SESSION_TTL_SEC = 2 * 3600.0
DEFAULT_MAX_IMAGE_PIXELS = 100_000_000
DEFAULT_VIDEO_INTERVAL_SEC = 2.0
DEFAULT_VIDEO_MAX_FRAMES = 8
MIN_VIDEO_INTERVAL_SEC = 0.5
MAX_VIDEO_INTERVAL_SEC = 3600.0
MIN_VIDEO_MAX_FRAMES = 1
MAX_VIDEO_MAX_FRAMES = 30
UPLOAD_CHUNK_BYTES = 1024 * 1024

# Enforce the documented 100 MP decompression-bomb ceiling explicitly.
Image.MAX_IMAGE_PIXELS = DEFAULT_MAX_IMAGE_PIXELS


class PlaygroundError(RuntimeError):
    """Base error for isolated Model Playground operations."""


class PlaygroundValidationError(PlaygroundError):
    """Invalid user input, media format, or endpoint configuration (HTTP 400)."""


class PlaygroundForbiddenError(PlaygroundError):
    """Blocked path traversal, symlink escape, or unauthorized file access (HTTP 403)."""


class PlaygroundNotFoundError(PlaygroundError):
    """Session or registered frame not found (HTTP 404)."""


class PlaygroundSessionDeletingError(PlaygroundError):
    """Session is currently being deleted and rejects new operations (HTTP 409)."""


class PlaygroundPayloadTooLargeError(PlaygroundError):
    """Uploaded image (>30 MB) or video (>500 MB) exceeds limit (HTTP 413)."""


class PlaygroundTooManySessionsError(PlaygroundError):
    """Maximum active session count reached and all sessions are busy (HTTP 429)."""


class PlaygroundStorageQuotaError(PlaygroundError):
    """playground_tmp/ storage quota reached and no idle session can be evicted (HTTP 507)."""


class PlaygroundCredentialError(PlaygroundError):
    """Bound endpoint API key failed fail-closed validation."""


class AsyncUploadStream(Protocol):
    """Minimal protocol satisfied by FastAPI UploadFile and test upload doubles."""

    filename: str | None

    async def read(self, size: int = -1) -> bytes:
        ...


@dataclass(frozen=True)
class FrameMeta:
    """Metadata for one EXIF-baked or ffmpeg-extracted frame registered in a session."""

    file_name: str
    frame_index: int
    width: int
    height: int
    target_t_ms: int | None
    actual_pts_ms: int | None
    size_bytes: int


@dataclass
class PlaygroundSession:
    """In-memory descriptor and refcount state for one playground_tmp/ session."""

    session_id: str
    media_type: str
    original_filename: str
    session_dir: Path
    created_at: float
    created_at_iso: str
    last_accessed_at: float
    size_bytes: int
    registered_frames: dict[str, FrameMeta]
    active_ops: int = 0
    deleting: bool = False
    _idle_waiters: list[asyncio.Future[None]] = field(default_factory=list, repr=False)
    _delete_task: asyncio.Task[None] | None = field(default=None, repr=False)


@dataclass
class _PendingUpload:
    upload_id: str
    session_dir: Path
    bytes_written: int = 0


def _is_safe_component(value: str) -> bool:
    if not value or value in (".", ".."):
        return False
    if "/" in value or "\\" in value or "\0" in value:
        return False
    return Path(value).name == value


_AUTH_HEADER_RE = re.compile(
    r"(?i)(\bauthorization['\"]?\s*[:=]\s*['\"]?\s*(?:(?:bearer|basic|token|api[-_]?key)\s+)?)([^\s'\",;\]\}]+)"
)
_BEARER_TOKEN_RE = re.compile(r"(?i)(\bbearer\s+)([^\s'\",;\]\}]+)")


def _scrub_secret(text: str | None, secret: str | None) -> str | None:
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


def _dir_actual_bytes(path: Path, fallback_bytes: int = 0) -> int:
    """Compute actual regular-file bytes under path without following symlinks."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return 0
    except OSError:
        return max(0, fallback_bytes)
    if stat.S_ISLNK(st.st_mode):
        return 0
    if not stat.S_ISDIR(st.st_mode):
        return st.st_size if stat.S_ISREG(st.st_mode) else 0

    total = 0
    had_error = False

    def _on_walk_error(_exc: OSError) -> None:
        nonlocal had_error
        had_error = True

    for root, _dirs, files in os.walk(path, followlinks=False, onerror=_on_walk_error):
        for fname in files:
            fpath = os.path.join(root, fname)
            try:
                fst = os.lstat(fpath)
            except FileNotFoundError:
                continue
            except OSError:
                had_error = True
                continue
            if stat.S_ISREG(fst.st_mode):
                total += fst.st_size
    if had_error:
        return max(total, max(0, fallback_bytes))
    return total


def _remove_session_dir_strict(path: Path) -> None:
    """Remove session dir or symlink strictly, ignoring only FileNotFoundError."""
    if path.is_symlink():
        try:
            path.unlink()
        except FileNotFoundError:
            return
        return
    try:
        shutil.rmtree(path, ignore_errors=False)
    except FileNotFoundError:
        pass
    if path.exists() or path.is_symlink():
        raise OSError(errno.EIO, f"目录清理后仍残留: {path.name}")


def _write_bytes_to_path(dest_path: Path, data: bytes) -> None:
    try:
        with dest_path.open("wb") as handle:
            handle.write(data)
    except BaseException:
        dest_path.unlink(missing_ok=True)
        raise


def _encode_uploaded_image_to_bytes(
    raw_path: Path,
    *,
    max_image_pixels: int,
) -> tuple[int, int, bytes]:
    """Enforce pixel ceiling, apply ImageOps.exif_transpose, strip EXIF, encode JPEG in RAM."""
    try:
        with Image.open(raw_path, formats=("JPEG", "PNG", "WEBP")) as opened:
            orig_w, orig_h = opened.size
            if orig_w <= 0 or orig_h <= 0:
                raise PlaygroundValidationError("上传图像尺寸无效")
            if orig_w * orig_h > max_image_pixels:
                raise PlaygroundValidationError(
                    f"上传图像像素数超过上限（{orig_w}x{orig_h} > {max_image_pixels}）"
                )
            opened.load()
            transposed = ImageOps.exif_transpose(opened)
            if transposed.mode.startswith("I;16"):
                rgb = transposed.point(
                    lambda p: p * (255.0 / 65535.0), mode="L"
                ).convert("RGB")
            elif transposed.mode in ("I", "F"):
                extrema = transposed.getextrema()
                lo = float(extrema[0]) if isinstance(extrema, tuple) else 0.0
                hi = float(extrema[1]) if isinstance(extrema, tuple) else 255.0
                if hi > 255.0 or lo < 0.0:
                    span = hi - lo
                    if span > 0.0:
                        scale = 255.0 / span
                        rgb = transposed.point(
                            lambda p, _lo=lo, _s=scale: (p - _lo) * _s, mode="L"
                        ).convert("RGB")
                    else:
                        val = max(0, min(255, round(hi * (255.0 / 65535.0))))
                        rgb = Image.new("RGB", transposed.size, (val, val, val))
                else:
                    rgb = transposed.convert("L").convert("RGB")
            elif transposed.mode in ("RGBA", "LA", "PA") or (
                transposed.mode == "P" and "transparency" in transposed.info
            ):
                rgba = transposed.convert("RGBA")
                bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                rgb = Image.alpha_composite(bg, rgba).convert("RGB")
            else:
                rgb = transposed.convert("RGB")
            width, height = rgb.size
            # Omit exif parameter so all EXIF tags (including Orientation) are stripped.
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=92)
            encoded = buf.getvalue()
    except PlaygroundValidationError:
        raise
    except Image.DecompressionBombError as exc:
        raise PlaygroundValidationError("上传图像像素数超过安全上限") from exc
    except (OSError, SyntaxError, ValueError) as exc:
        if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
            raise
        raise PlaygroundValidationError(
            "无法解码上传图像，请确认文件未损坏且为有效的 JPG/PNG/WebP 图片"
        ) from exc

    if not encoded:
        raise PlaygroundValidationError("烘焙后的图像文件为空")
    return width, height, encoded


def _bake_uploaded_image(
    raw_path: Path,
    dest_path: Path,
    *,
    max_image_pixels: int,
) -> tuple[int, int, int]:
    """Enforce pixel ceiling, apply ImageOps.exif_transpose, strip EXIF, save upright JPEG."""
    try:
        width, height, encoded = _encode_uploaded_image_to_bytes(
            raw_path, max_image_pixels=max_image_pixels
        )
        _write_bytes_to_path(dest_path, encoded)
    except PlaygroundValidationError:
        dest_path.unlink(missing_ok=True)
        raise
    except OSError as exc:
        dest_path.unlink(missing_ok=True)
        if exc.errno == errno.ENOSPC:
            raise
        raise PlaygroundValidationError(
            "无法解码上传图像，请确认文件未损坏且为有效的 JPG/PNG/WebP 图片"
        ) from exc

    if not dest_path.is_file() or dest_path.stat().st_size <= 0:
        dest_path.unlink(missing_ok=True)
        raise PlaygroundValidationError("烘焙后的图像文件为空")
    return width, height, dest_path.stat().st_size


_ORIG_BAKE_UPLOADED_IMAGE = _bake_uploaded_image
_ORIG_EXTRACT_FRAME_TO_TMP = extract_frame_to_tmp


@dataclass
class _ViewCacheEntry:
    remaining_uses: int
    value: tuple[str, tuple[int, int]] | None = None
    in_flight: asyncio.Task[tuple[str, tuple[int, int]]] | None = None
    waiter_count: int = 0


class _ViewImageCache:
    """Single-flight + ref-counted per-view base64 cache keyed by (file, crop_box, max_edge)."""

    def __init__(self) -> None:
        self._entries: dict[tuple[str, tuple[int, int, int, int], int], _ViewCacheEntry] = {}

    def register(self, key: tuple[str, tuple[int, int, int, int], int], uses: int) -> None:
        if uses <= 0:
            return
        entry = self._entries.get(key)
        if entry is None:
            self._entries[key] = _ViewCacheEntry(remaining_uses=uses)
        else:
            entry.remaining_uses += uses

    async def get_or_prepare(
        self,
        key: tuple[str, tuple[int, int, int, int], int],
        loader: Callable[[], Awaitable[tuple[str, tuple[int, int]]]],
    ) -> tuple[str, tuple[int, int]]:
        entry = self._entries.get(key)
        if entry is None:
            entry = _ViewCacheEntry(remaining_uses=1)
            self._entries[key] = entry

        if entry.value is not None:
            return entry.value

        task = entry.in_flight
        if task is None:
            task = asyncio.create_task(loader())
            entry.in_flight = task

        entry.waiter_count += 1
        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError:
            entry.waiter_count = max(0, entry.waiter_count - 1)
            if entry.waiter_count == 0 and entry.in_flight is task:
                if not task.done():
                    task.cancel()
                while not task.done():
                    try:
                        await asyncio.shield(task)
                    except asyncio.CancelledError:
                        continue
                    except BaseException:
                        break
                if not task.cancelled():
                    task.exception()
                if entry.in_flight is task:
                    entry.in_flight = None
            raise
        except BaseException:
            entry.waiter_count = max(0, entry.waiter_count - 1)
            if entry.in_flight is task:
                entry.in_flight = None
            raise
        else:
            entry.waiter_count = max(0, entry.waiter_count - 1)
            if entry.in_flight is task:
                entry.in_flight = None
            if entry.remaining_uses > 0:
                entry.value = result
            return result

    def release(self, key: tuple[str, tuple[int, int, int, int], int]) -> None:
        entry = self._entries.get(key)
        if entry is None:
            return
        entry.remaining_uses = max(0, entry.remaining_uses - 1)
        if entry.remaining_uses == 0:
            entry.value = None
            if entry.in_flight is None:
                self._entries.pop(key, None)

    async def aclose(self) -> None:
        tasks = [
            entry.in_flight
            for entry in self._entries.values()
            if entry.in_flight is not None and not entry.in_flight.done()
        ]
        for task in tasks:
            task.cancel()
        pending = list(tasks)
        while pending:
            try:
                await asyncio.gather(*pending, return_exceptions=True)
            except asyncio.CancelledError:
                for task in pending:
                    if not task.done():
                        task.cancel()
            pending = [task for task in pending if not task.done()]
        self._entries.clear()


def _apply_cross_tile_nms(
    detections: list[dict[str, Any]],
    *,
    nms_iou: float,
) -> None:
    """In-memory cross-tile NMS delegating to media.tiling.run_cross_tile_nms."""
    if not detections:
        return
    suppression_map = run_cross_tile_nms(
        [
            NMSBox(
                detection_id=int(det["detection_id"]),
                target_id=str(det["target_id"]),
                tile_index=int(det["tile_index"]),
                x=float(det["x"]),
                y=float(det["y"]),
                w=float(det["w"]),
                h=float(det["h"]),
                confidence=det["confidence"],
                touches_tile_edge=bool(det["touches_tile_edge"]),
                filtered_reason=det["filtered_reason"],
            )
            for det in detections
        ],
        iou_threshold=nms_iou,
        same_spec_comparable=True,
    )
    for det in detections:
        det["suppressed_by"] = suppression_map.get(int(det["detection_id"]))


def _aggregate_playground_judgments(
    targets: Sequence[Mapping[str, Any]],
    view_grid: Mapping[tuple[str, int], tuple[str, str | None]],
    *,
    num_tiles: int,
) -> tuple[list[dict[str, Any]], int, bool]:
    """3-state grid aggregation matching db/repositories.py::aggregate_frame_judgments 1:1."""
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
                {
                    "tile_index": tile_idx,
                    "status": view_status,
                    "reason": view_reason,
                }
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


def _sum_optional_ints(values: Sequence[int | None]) -> int | None:
    present = [v for v in values if v is not None]
    return sum(present) if present else None


@dataclass(frozen=True)
class _PreparedRunPlan:
    session_id: str
    session_dir: Path
    selected_frames: list[FrameMeta]
    endpoints: list[dict[str, Any]]
    mode: str
    prompt: str | None
    system_prompt: str | None
    targets: list[dict[str, Any]]
    tile_mode: str
    tile_overlap: float
    guardrail_config: GuardrailConfig
    nms_iou: float
    batch_size: int


async def _cancel_and_drain(tasks: Sequence[asyncio.Task[Any]]) -> None:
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


class PlaygroundService:
    """Isolated Model Playground manager; strictly read-only against SQLite."""

    def __init__(
        self,
        config: Config,
        database: Database,
        *,
        limiter: EndpointLimiterPool | None = None,
        openai_client: OpenAIVisionClient | None = None,
        api_key_resolver: Callable[[str, str, int], str | None] | None = None,
        max_storage_bytes: int = DEFAULT_MAX_STORAGE_BYTES,
        max_sessions: int = DEFAULT_MAX_SESSIONS,
        ttl_sec: float = DEFAULT_SESSION_TTL_SEC,
        max_image_bytes: int = DEFAULT_MAX_IMAGE_BYTES,
        max_video_bytes: int = DEFAULT_MAX_VIDEO_BYTES,
        max_image_pixels: int = DEFAULT_MAX_IMAGE_PIXELS,
        ffmpeg_concurrency: int = 2,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_storage_bytes <= 0:
            raise ValueError("max_storage_bytes must be positive")
        if max_sessions < 1:
            raise ValueError("max_sessions must be >= 1")
        if ttl_sec <= 0:
            raise ValueError("ttl_sec must be positive")

        self.config = config
        self.database = database
        self.limiter = limiter or EndpointLimiterPool()
        self._owns_client = openai_client is None
        self.openai_client = openai_client or OpenAIVisionClient()
        self._default_secret_store: SecretStore | None = None
        if api_key_resolver is not None:
            self._api_key_resolver = api_key_resolver
        else:
            self._default_secret_store = SecretStore(self.config.data_dir / "secrets.json")
            self._api_key_resolver = self._default_secret_store.get_bound_api_key
        self.max_storage_bytes = int(max_storage_bytes)
        self.max_sessions = int(max_sessions)
        self.ttl_sec = float(ttl_sec)
        self.max_image_bytes = int(max_image_bytes)
        self.max_video_bytes = int(max_video_bytes)
        self.max_image_pixels = int(max_image_pixels)
        self._ffmpeg_sem = asyncio.Semaphore(max(1, int(ffmpeg_concurrency)))
        self._monotonic = monotonic_fn

        self._sessions: dict[str, PlaygroundSession] = {}
        self._pending_uploads: dict[str, _PendingUpload] = {}
        self._residual_failed_dirs: dict[str, tuple[Path, int]] = {}
        self._cleanup_task: asyncio.Task[None] | None = None

    @property
    def root_dir(self) -> Path:
        return self.config.playground_tmp_dir

    def start_cleanup_loop(self, interval_sec: float = 60.0) -> None:
        """Start periodic TTL cleanup task in the active event loop."""
        if self._cleanup_task is not None and not self._cleanup_task.done():
            return

        async def _loop() -> None:
            while True:
                await asyncio.sleep(max(0.1, interval_sec))
                try:
                    await self.cleanup_expired_sessions()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("Playground TTL cleanup cycle failed")

        self._cleanup_task = asyncio.create_task(_loop(), name="playground-ttl-cleanup")

    async def stop_cleanup_loop(self) -> None:
        task = self._cleanup_task
        self._cleanup_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def aclose(self) -> None:
        """Stop background cleanup, wait for pending deletions, and close owned HTTP client."""
        await self.stop_cleanup_loop()
        pending_deletes = [
            session._delete_task
            for session in list(self._sessions.values())
            if session._delete_task is not None and not session._delete_task.done()
        ]
        if pending_deletes:
            await asyncio.gather(*pending_deletes, return_exceptions=True)
        if self._owns_client:
            await self.openai_client.aclose()

    def clear_tmp_dir(self) -> None:
        """Remove all contents inside playground_tmp/ (for startup recovery)."""
        if self.root_dir.is_symlink():
            raise PlaygroundForbiddenError("禁止通过符号链接访问暂存根目录")
        self.root_dir.mkdir(parents=True, exist_ok=True)
        for entry in self.root_dir.iterdir():
            if not entry.is_symlink() and entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)
        self._sessions.clear()
        self._pending_uploads.clear()
        self._residual_failed_dirs.clear()

    def _current_used_bytes(self) -> int:
        session_bytes = sum(session.size_bytes for session in self._sessions.values())
        pending_bytes = sum(upload.bytes_written for upload in self._pending_uploads.values())
        residual_bytes = sum(size for _, size in self._residual_failed_dirs.values())
        return session_bytes + pending_bytes + residual_bytes

    async def _cleanup_residual_dirs(self) -> None:
        for dir_id, (path, prev_size) in list(self._residual_failed_dirs.items()):
            try:
                await run_in_thread_drain_on_cancel(_remove_session_dir_strict, path)
            except OSError:
                remaining = await run_in_thread_drain_on_cancel(
                    _dir_actual_bytes, path, prev_size
                )
                self._residual_failed_dirs[dir_id] = (path, remaining)
            else:
                if not path.exists() and not path.is_symlink():
                    self._residual_failed_dirs.pop(dir_id, None)

    def _is_expired(self, session: PlaygroundSession, now: float | None = None) -> bool:
        current = self._monotonic() if now is None else now
        return (current - session.last_accessed_at) >= self.ttl_sec

    def _pick_oldest_idle_session(
        self, *, exclude: set[str] | None = None
    ) -> PlaygroundSession | None:
        excluded = exclude or set()
        idle = [
            session
            for session in self._sessions.values()
            if session.active_ops == 0
            and not session.deleting
            and session.session_id not in excluded
        ]
        if not idle:
            return None
        return min(idle, key=lambda s: (s.last_accessed_at, s.created_at, s.session_id))

    def _pick_deleting_idle_session(
        self, *, exclude: set[str] | None = None
    ) -> PlaygroundSession | None:
        excluded = exclude or set()
        deleting_idle = [
            session
            for session in self._sessions.values()
            if session.deleting
            and session.active_ops == 0
            and session.session_id not in excluded
        ]
        if not deleting_idle:
            return None
        return min(deleting_idle, key=lambda s: (s.last_accessed_at, s.created_at, s.session_id))

    def _notify_if_idle(self, session: PlaygroundSession) -> None:
        if session.active_ops != 0:
            return
        waiters = session._idle_waiters
        session._idle_waiters = []
        for future in waiters:
            if not future.done():
                future.set_result(None)

    async def _finalize_session_deletion(self, session: PlaygroundSession) -> None:
        """Wait for all active_ops to finish, then strictly delete session_dir before unlinking."""
        try:
            while session.active_ops > 0:
                waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
                session._idle_waiters.append(waiter)
                await waiter
            await run_in_thread_drain_on_cancel(_remove_session_dir_strict, session.session_dir)
        except OSError:
            session.size_bytes = await run_in_thread_drain_on_cancel(
                _dir_actual_bytes, session.session_dir, session.size_bytes
            )
            session._delete_task = None
            raise
        except BaseException:
            if not session.session_dir.exists() and not session.session_dir.is_symlink():
                self._sessions.pop(session.session_id, None)
            else:
                session.size_bytes = _dir_actual_bytes(session.session_dir, session.size_bytes)
                session._delete_task = None
            raise
        else:
            if not session.session_dir.exists() and not session.session_dir.is_symlink():
                self._sessions.pop(session.session_id, None)
            else:
                session.size_bytes = await run_in_thread_drain_on_cancel(
                    _dir_actual_bytes, session.session_dir, session.size_bytes
                )
                session._delete_task = None
                raise OSError(errno.EIO, f"会话目录清理未完成: {session.session_id}")

    def _start_session_deletion(self, session: PlaygroundSession) -> asyncio.Task[None]:
        session.deleting = True
        if session._delete_task is None or session._delete_task.done():
            session._delete_task = asyncio.create_task(
                self._finalize_session_deletion(session),
                name=f"playground-delete-{session.session_id}",
            )
        return session._delete_task

    async def _try_evict_session(self, session: PlaygroundSession) -> bool:
        task = self._start_session_deletion(session)
        try:
            await asyncio.shield(task)
        except OSError as exc:
            logger.warning(
                "Failed to evict playground session %s: %s",
                session.session_id,
                exc,
            )
            return False
        return True

    async def delete_session(self, session_id: str) -> None:
        """Mark session deleting, wait for active_ops == 0, and remove session directory."""
        if not _is_safe_component(session_id):
            raise PlaygroundNotFoundError(f"测试会话不存在: {session_id}")
        session = self._sessions.get(session_id)
        if session is None:
            raise PlaygroundNotFoundError(f"测试会话不存在: {session_id}")
        delete_task = self._start_session_deletion(session)
        await asyncio.shield(delete_task)

    async def cleanup_expired_sessions(self) -> list[str]:
        """Gracefully expire sessions past TTL (mark deleting -> wait active_ops == 0 -> delete)."""
        await self._cleanup_residual_dirs()
        now = self._monotonic()
        expired = [
            session
            for session in list(self._sessions.values())
            if self._is_expired(session, now)
        ]
        if not expired:
            return []
        tasks = [self._start_session_deletion(session) for session in expired]
        outcomes = await asyncio.gather(
            *(asyncio.shield(task) for task in tasks), return_exceptions=True
        )
        deleted_ids: list[str] = []
        for session, outcome in zip(expired, outcomes):
            if isinstance(outcome, asyncio.CancelledError):
                raise outcome
            if isinstance(outcome, BaseException):
                logger.warning(
                    "Failed to clean up expired playground session %s: %s",
                    session.session_id,
                    outcome,
                )
            else:
                deleted_ids.append(session.session_id)
        return deleted_ids

    async def _evict_expired_idle_sessions(self) -> set[str]:
        await self._cleanup_residual_dirs()
        failed_ids: set[str] = set()
        now = self._monotonic()
        expired_idle = [
            session
            for session in list(self._sessions.values())
            if self._is_expired(session, now) and session.active_ops == 0
        ]
        for session in expired_idle:
            if not await self._try_evict_session(session):
                failed_ids.add(session.session_id)

        # For expired sessions still running, mark them deleting asynchronously so they
        # stop accepting new ops and clean up as soon as active_ops reaches 0.
        for session in list(self._sessions.values()):
            if self._is_expired(session, now) and not session.deleting:
                self._start_session_deletion(session)
        return failed_ids

    async def _ensure_session_slot(self) -> None:
        failed_ids = await self._evict_expired_idle_sessions()
        while len(self._sessions) + len(self._pending_uploads) >= self.max_sessions:
            deleting_idle = self._pick_deleting_idle_session(exclude=failed_ids)
            if deleting_idle is not None:
                if not await self._try_evict_session(deleting_idle):
                    failed_ids.add(deleting_idle.session_id)
                continue
            evicted = self._pick_oldest_idle_session(exclude=failed_ids)
            if evicted is None:
                raise PlaygroundTooManySessionsError(
                    f"测试台活跃会话数已达上限（{self.max_sessions}），且均在运行中，请稍后重试"
                )
            if not await self._try_evict_session(evicted):
                failed_ids.add(evicted.session_id)

    async def _ensure_storage_available(self, additional_bytes: int) -> None:
        failed_ids = await self._evict_expired_idle_sessions()
        while self._current_used_bytes() + additional_bytes > self.max_storage_bytes:
            deleting_idle = self._pick_deleting_idle_session(exclude=failed_ids)
            if deleting_idle is not None:
                if not await self._try_evict_session(deleting_idle):
                    failed_ids.add(deleting_idle.session_id)
                continue
            evicted = self._pick_oldest_idle_session(exclude=failed_ids)
            if evicted is None:
                raise PlaygroundStorageQuotaError(
                    "模型测试台暂存目录容量已达上限且无可淘汰空闲会话，请稍后重试或清理旧会话"
                )
            if not await self._try_evict_session(evicted):
                failed_ids.add(evicted.session_id)

    def list_sessions(self) -> list[dict[str, Any]]:
        """Return lightweight metadata for active non-deleting sessions."""
        return [
            self._serialize_session(session)
            for session in self._sessions.values()
            if not session.deleting
        ]

    def _serialize_frame(self, session_id: str, frame: FrameMeta) -> dict[str, Any]:
        return {
            "file_name": frame.file_name,
            "frame_index": frame.frame_index,
            "width": frame.width,
            "height": frame.height,
            "target_t_ms": frame.target_t_ms,
            "actual_pts_ms": frame.actual_pts_ms,
            "size_bytes": frame.size_bytes,
            "image_url": f"/api/playground/sessions/{session_id}/frames/{frame.file_name}",
        }

    def _serialize_session(self, session: PlaygroundSession) -> dict[str, Any]:
        frames = [
            self._serialize_frame(session.session_id, meta)
            for meta in session.registered_frames.values()
        ]
        return {
            "session_id": session.session_id,
            "media_type": session.media_type,
            "original_filename": session.original_filename,
            "created_at": session.created_at_iso,
            "size_bytes": session.size_bytes,
            "frame_count": len(frames),
            "frames": frames,
        }

    def _resolve_safe_frame_file(self, session_dir: Path, file_name: str) -> Path:
        if self.root_dir.is_symlink():
            raise PlaygroundForbiddenError("禁止通过符号链接访问暂存根目录")
        if session_dir.is_symlink():
            raise PlaygroundForbiddenError("禁止通过符号链接访问测试会话目录")
        root_resolved = self.root_dir.resolve()
        resolved_session_dir = session_dir.resolve()
        if (
            os.path.commonpath([str(resolved_session_dir), str(root_resolved)])
            != str(root_resolved)
            or resolved_session_dir == root_resolved
        ):
            raise PlaygroundForbiddenError("非法的测试会话目录路径")
        candidate = resolved_session_dir / file_name
        if candidate.is_symlink():
            raise PlaygroundForbiddenError("禁止通过符号链接访问帧文件")
        resolved = candidate.resolve()
        if (
            os.path.commonpath([str(resolved), str(resolved_session_dir)])
            != str(resolved_session_dir)
        ):
            raise PlaygroundForbiddenError("非法的跨目录帧访问")
        if not resolved.is_file():
            raise PlaygroundNotFoundError(f"帧文件不存在: {file_name}")
        return resolved

    def get_frame_path(self, session_id: str, file_name: str) -> Path:
        """Strictly validate session_id and file_name against registered_frames allowlist."""
        if not _is_safe_component(session_id):
            raise PlaygroundForbiddenError("非法的测试会话标识")
        if not _is_safe_component(file_name):
            raise PlaygroundForbiddenError("非法的帧文件名")

        session = self._sessions.get(session_id)
        if session is None:
            raise PlaygroundNotFoundError(f"测试会话不存在: {session_id}")
        if session.deleting:
            raise PlaygroundSessionDeletingError("该测试会话正在清理中，拒绝读取帧图像")
        if self._is_expired(session):
            self._start_session_deletion(session)
            raise PlaygroundNotFoundError("测试会话已过期")

        if file_name not in session.registered_frames:
            raise PlaygroundNotFoundError(f"帧文件未在该会话中登记: {file_name}")

        return self._resolve_safe_frame_file(session.session_dir, file_name)

    @asynccontextmanager
    async def _hold_session(self, session_id: str) -> AsyncIterator[PlaygroundSession]:
        if not _is_safe_component(session_id):
            raise PlaygroundNotFoundError(f"测试会话不存在: {session_id}")
        session = self._sessions.get(session_id)
        if session is None:
            raise PlaygroundNotFoundError(f"测试会话不存在: {session_id}")
        if session.deleting:
            raise PlaygroundSessionDeletingError("该测试会话正在清理中，拒绝新请求")
        if self._is_expired(session):
            self._start_session_deletion(session)
            raise PlaygroundNotFoundError("测试会话已过期")

        session.active_ops += 1
        session.last_accessed_at = self._monotonic()
        try:
            yield session
        finally:
            session.active_ops = max(0, session.active_ops - 1)
            self._notify_if_idle(session)

    async def read_frame_bytes(self, session_id: str, file_name: str) -> bytes:
        """Read a registered frame's JPEG bytes under session active_ops refcount protection."""
        if not _is_safe_component(session_id):
            raise PlaygroundForbiddenError("非法的测试会话标识")
        if not _is_safe_component(file_name):
            raise PlaygroundForbiddenError("非法的帧文件名")

        async with self._hold_session(session_id):
            frame_path = self.get_frame_path(session_id, file_name)
            return await run_in_thread_drain_on_cancel(frame_path.read_bytes)

    async def upload_media(
        self,
        upload: AsyncUploadStream,
        *,
        interval_sec: float = DEFAULT_VIDEO_INTERVAL_SEC,
        max_frames: int = DEFAULT_VIDEO_MAX_FRAMES,
    ) -> dict[str, Any]:
        """Stream an uploaded image (EXIF-baked) or short video (ffmpeg-extracted) to a session."""
        raw_name = str(upload.filename or "").strip()
        original_filename = Path(raw_name).name if raw_name else ""
        ext = Path(original_filename).suffix.lower()
        if ext in IMAGE_EXTENSIONS:
            media_type = "IMAGE"
            max_file_bytes = self.max_image_bytes
        elif ext in VIDEO_EXTENSIONS:
            media_type = "VIDEO"
            max_file_bytes = self.max_video_bytes
            if (
                not math.isfinite(interval_sec)
                or interval_sec < MIN_VIDEO_INTERVAL_SEC
                or interval_sec > MAX_VIDEO_INTERVAL_SEC
            ):
                raise PlaygroundValidationError(
                    f"抽帧间隔必须在 {MIN_VIDEO_INTERVAL_SEC}–{MAX_VIDEO_INTERVAL_SEC} 秒范围内"
                )
            if (
                isinstance(max_frames, bool)
                or not isinstance(max_frames, int)
                or max_frames < MIN_VIDEO_MAX_FRAMES
                or max_frames > MAX_VIDEO_MAX_FRAMES
            ):
                raise PlaygroundValidationError(
                    f"最大抽帧数必须在 {MIN_VIDEO_MAX_FRAMES}–{MAX_VIDEO_MAX_FRAMES} 范围内"
                )
        else:
            raise PlaygroundValidationError(
                f"不支持的文件格式: {original_filename or '(空文件名)'}"
            )

        if self.root_dir.is_symlink():
            raise PlaygroundForbiddenError("禁止通过符号链接访问暂存根目录")
        self.root_dir.mkdir(parents=True, exist_ok=True)
        await self._ensure_session_slot()

        session_id = f"pg_{uuid.uuid4().hex[:16]}"
        session_dir = self.root_dir / session_id
        pending = _PendingUpload(upload_id=session_id, session_dir=session_dir)
        self._pending_uploads[session_id] = pending

        raw_path = session_dir / f".upload_raw{ext}"
        committed = False
        try:
            session_dir.mkdir(parents=True, exist_ok=False)
            total_written = 0
            with raw_path.open("wb") as handle:
                while True:
                    chunk = await upload.read(UPLOAD_CHUNK_BYTES)
                    if not chunk:
                        break
                    next_total = total_written + len(chunk)
                    if next_total > max_file_bytes:
                        limit_mb = max_file_bytes // (1024 * 1024)
                        raise PlaygroundPayloadTooLargeError(
                            f"上传文件超过大小上限（最大 {limit_mb} MB）"
                        )
                    chunk_len = len(chunk)
                    await self._ensure_storage_available(chunk_len)
                    # Reserve quota synchronously BEFORE yielding to thread-pool write.
                    pending.bytes_written += chunk_len
                    try:
                        await run_in_thread_drain_on_cancel(handle.write, chunk)
                    except BaseException:
                        pending.bytes_written = max(0, pending.bytes_written - chunk_len)
                        raise
                    total_written = next_total

            if total_written == 0:
                raise PlaygroundValidationError("上传文件为空")

            registered_frames: dict[str, FrameMeta] = {}
            if media_type == "IMAGE":
                file_name = "frame_000.jpg"
                dest_path = session_dir / file_name
                if _bake_uploaded_image is _ORIG_BAKE_UPLOADED_IMAGE:
                    try:
                        width, height, baked_bytes = await run_in_thread_drain_on_cancel(
                            _encode_uploaded_image_to_bytes,
                            raw_path,
                            max_image_pixels=self.max_image_pixels,
                        )
                    finally:
                        raw_path.unlink(missing_ok=True)
                        if not raw_path.exists():
                            pending.bytes_written = 0

                    baked_size = len(baked_bytes)
                    await self._ensure_storage_available(baked_size)
                    pending.bytes_written += baked_size
                    try:
                        await run_in_thread_drain_on_cancel(
                            _write_bytes_to_path, dest_path, baked_bytes
                        )
                    except BaseException:
                        dest_path.unlink(missing_ok=True)
                        pending.bytes_written = max(0, pending.bytes_written - baked_size)
                        raise
                else:
                    try:
                        width, height, baked_size = await run_in_thread_drain_on_cancel(
                            _bake_uploaded_image,
                            raw_path,
                            dest_path,
                            max_image_pixels=self.max_image_pixels,
                        )
                    finally:
                        raw_path.unlink(missing_ok=True)

                    extra_bytes = baked_size - pending.bytes_written
                    if extra_bytes > 0:
                        await self._ensure_storage_available(extra_bytes)
                    pending.bytes_written = baked_size

                registered_frames[file_name] = FrameMeta(
                    file_name=file_name,
                    frame_index=0,
                    width=width,
                    height=height,
                    target_t_ms=None,
                    actual_pts_ms=None,
                    size_bytes=baked_size,
                )
            else:
                extracted_total_bytes = 0
                try:
                    try:
                        probe = await probe_video(raw_path, semaphore=self._ffmpeg_sem)
                    except VideoProbeError as exc:
                        raise PlaygroundValidationError(
                            "视频探测失败，请确认文件未损坏且包含有效视频流"
                        ) from exc

                    timestamps_ms = compute_sample_timestamps_ms(
                        probe.duration_ms, float(interval_sec)
                    )[:max_frames]
                    seek_offset_ms = max(0, probe.stream_start_ms - probe.format_start_ms)

                    for idx, target_t_ms in enumerate(timestamps_ms):
                        file_name = f"frame_{idx:03d}.jpg"
                        frame_path = session_dir / file_name
                        if extract_frame_to_tmp is _ORIG_EXTRACT_FRAME_TO_TMP:
                            try:
                                extracted_mem = await extract_frame_bytes(
                                    video_path=raw_path,
                                    stream_index=probe.stream_index,
                                    target_t_ms=target_t_ms,
                                    stream_start_ms=probe.stream_start_ms,
                                    seek_offset_ms=seek_offset_ms,
                                    semaphore=self._ffmpeg_sem,
                                )
                            except OSError as exc:
                                if exc.errno == errno.ENOSPC:
                                    raise
                                raise PlaygroundValidationError(
                                    "视频抽帧失败，请确认视频编码完好后重新选择文件"
                                ) from exc
                            except FrameExtractionError as exc:
                                raise PlaygroundValidationError(
                                    "视频抽帧失败，请确认视频编码完好后重新选择文件"
                                ) from exc

                            frame_size = len(extracted_mem.jpeg_bytes)
                            await self._ensure_storage_available(frame_size)
                            pending.bytes_written += frame_size
                            try:
                                await run_in_thread_drain_on_cancel(
                                    _write_bytes_to_path,
                                    frame_path,
                                    extracted_mem.jpeg_bytes,
                                )
                            except BaseException:
                                frame_path.unlink(missing_ok=True)
                                pending.bytes_written = max(
                                    0, pending.bytes_written - frame_size
                                )
                                raise
                            extracted_total_bytes += frame_size
                            width = extracted_mem.width
                            height = extracted_mem.height
                            actual_pts_ms = extracted_mem.actual_pts_ms
                        else:
                            try:
                                extracted = await extract_frame_to_tmp(
                                    video_path=raw_path,
                                    stream_index=probe.stream_index,
                                    target_t_ms=target_t_ms,
                                    stream_start_ms=probe.stream_start_ms,
                                    tmp_jpg_path=frame_path,
                                    seek_offset_ms=seek_offset_ms,
                                    semaphore=self._ffmpeg_sem,
                                )
                            except OSError as exc:
                                if exc.errno == errno.ENOSPC:
                                    raise
                                raise PlaygroundValidationError(
                                    "视频抽帧失败，请确认视频编码完好后重新选择文件"
                                ) from exc
                            except FrameExtractionError as exc:
                                raise PlaygroundValidationError(
                                    "视频抽帧失败，请确认视频编码完好后重新选择文件"
                                ) from exc

                            frame_size = frame_path.stat().st_size
                            await self._ensure_storage_available(frame_size)
                            extracted_total_bytes += frame_size
                            pending.bytes_written = total_written + extracted_total_bytes
                            width = extracted.width
                            height = extracted.height
                            actual_pts_ms = extracted.actual_pts_ms

                        registered_frames[file_name] = FrameMeta(
                            file_name=file_name,
                            frame_index=idx,
                            width=width,
                            height=height,
                            target_t_ms=target_t_ms,
                            actual_pts_ms=actual_pts_ms,
                            size_bytes=frame_size,
                        )
                finally:
                    raw_path.unlink(missing_ok=True)
                    if not raw_path.exists():
                        pending.bytes_written = extracted_total_bytes

                if not registered_frames:
                    raise PlaygroundValidationError("未能从上传视频中抽取任何有效帧")

            final_size = sum(meta.size_bytes for meta in registered_frames.values())
            extra_final = final_size - pending.bytes_written
            if extra_final > 0:
                await self._ensure_storage_available(extra_final)
            pending.bytes_written = final_size

            now = self._monotonic()
            session = PlaygroundSession(
                session_id=session_id,
                media_type=media_type,
                original_filename=original_filename,
                session_dir=session_dir,
                created_at=now,
                created_at_iso=utc_now(),
                last_accessed_at=now,
                size_bytes=final_size,
                registered_frames=registered_frames,
            )
            self._sessions[session_id] = session
            self._pending_uploads.pop(session_id, None)
            committed = True
            return self._serialize_session(session)
        finally:
            if not committed:
                try:
                    if session_dir.is_symlink() or session_dir.exists():
                        await run_in_thread_drain_on_cancel(
                            _remove_session_dir_strict, session_dir
                        )
                except OSError as cleanup_exc:
                    logger.warning(
                        "Failed to remove uncommitted playground directory %s: %s",
                        session_dir,
                        cleanup_exc,
                    )
                    residual_bytes = await run_in_thread_drain_on_cancel(
                        _dir_actual_bytes, session_dir, pending.bytes_written
                    )
                    self._residual_failed_dirs[session_id] = (session_dir, residual_bytes)
                except asyncio.CancelledError:
                    if session_dir.is_symlink() or session_dir.exists():
                        residual_bytes = _dir_actual_bytes(session_dir, pending.bytes_written)
                        self._residual_failed_dirs[session_id] = (session_dir, residual_bytes)
                    self._pending_uploads.pop(session_id, None)
                    raise
                else:
                    if session_dir.is_symlink() or session_dir.exists():
                        residual_bytes = await run_in_thread_drain_on_cancel(
                            _dir_actual_bytes, session_dir, pending.bytes_written
                        )
                        self._residual_failed_dirs[session_id] = (session_dir, residual_bytes)
            self._pending_uploads.pop(session_id, None)

    def _resolve_targets_for_simulation(
        self,
        *,
        db_targets: Sequence[Mapping[str, Any]],
        custom_targets: Sequence[str | Mapping[str, Any]] | None,
    ) -> list[dict[str, Any]]:
        resolved: list[dict[str, Any]] = []
        seen_names: set[str] = set()

        for row in db_targets:
            name = str(row["name"]).strip()
            if not name or name in seen_names:
                continue
            seen_names.add(name)
            raw_group = str(row.get("group_name") or "").strip()
            resolved.append(
                {
                    "target_id": str(row["target_id"]),
                    "name": name,
                    "group_name": raw_group or DEFAULT_GROUP_NAME,
                    "description": str(row.get("description") or ""),
                }
            )

        custom_idx = 0
        for item in custom_targets or ():
            if isinstance(item, str):
                name = item.strip()
                desc = ""
                custom_group = "自定义"
            elif isinstance(item, Mapping):
                name = str(item.get("name") or "").strip()
                desc = str(item.get("description") or "").strip()
                custom_group = str(item.get("group_name") or "").strip() or "自定义"
            else:
                raise PlaygroundValidationError("targets 条目必须为字符串或对象")
            if not name or name in seen_names:
                continue
            seen_names.add(name)
            custom_idx += 1
            resolved.append(
                {
                    "target_id": f"custom_{custom_idx}",
                    "name": name,
                    "group_name": custom_group,
                    "description": desc,
                }
            )

        if not resolved:
            raise PlaygroundValidationError("目标识别模拟模式至少需要提供 1 个目标词或对象库目标")
        return resolved

    def _resolve_endpoint_api_key(self, endpoint: Mapping[str, Any]) -> str | None:
        endpoint_id = str(endpoint["endpoint_id"])
        base_url = str(endpoint["base_url"])
        config_version = int(endpoint.get("config_version", 1))
        return self._api_key_resolver(endpoint_id, base_url, config_version)

    async def _run_free_prompt_frame(
        self,
        *,
        session_id: str,
        session_dir: Path,
        frame: FrameMeta,
        endpoint: Mapping[str, Any],
        api_key: str | None,
        prompt: str,
        system_prompt: str | None,
    ) -> dict[str, Any]:
        endpoint_id = str(endpoint["endpoint_id"])
        max_concurrency = max(1, int(endpoint.get("max_concurrency", 4)))
        max_image_edge = int(endpoint.get("max_image_edge", 0))
        timeout_sec = float(endpoint.get("timeout_sec", 60))
        tile = TileRegion(0, 0, 0, frame.width, frame.height, False)
        frame_start = time.monotonic()

        def _free_prompt_error(err_code: str, err_msg: str) -> dict[str, Any]:
            return {
                **self._serialize_frame(session_id, frame),
                "ok": False,
                "finish_reason": None,
                "error_code": err_code,
                "error_message": _scrub_secret(err_msg, api_key) or err_code,
                "latency_ms": max(0, round((time.monotonic() - frame_start) * 1000)),
                "prompt_tokens": None,
                "completion_tokens": None,
                "raw_text": "",
            }

        async with self.limiter.acquire(endpoint_id, max_concurrency, TrafficClass.PLAYGROUND):
            try:
                frame_file = self._resolve_safe_frame_file(session_dir, frame.file_name)
                image_url, _ = await run_in_thread_drain_on_cancel(
                    prepare_tile_image_url,
                    frame_file,
                    tile,
                    max_image_edge=max_image_edge,
                )
            except (
                OSError,
                SyntaxError,
                ValueError,
                Image.DecompressionBombError,
                PlaygroundError,
            ) as exc:
                if _is_disk_full_error(exc):
                    raise
                return _free_prompt_error("FRAME_READ_ERROR", f"读取或解码测试图像失败: {exc}")
            except Exception as exc:
                if _is_disk_full_error(exc):
                    raise
                return _free_prompt_error("INTERNAL_ERROR", f"准备测试图像失败: {exc}")

            try:
                call_result = await self.openai_client.call_vision(
                    base_url=str(endpoint["base_url"]),
                    model=str(endpoint["model"]),
                    image_url=image_url,
                    prompt=prompt,
                    timeout_sec=timeout_sec,
                    api_key=api_key,
                    system_prompt=system_prompt,
                )
            except Exception as exc:
                if _is_disk_full_error(exc):
                    raise
                return _free_prompt_error("REQUEST_ERROR", f"模型推理调用异常: {exc}")

        raw_text = (
            call_result.content
            if call_result.ok and call_result.content is not None
            else (call_result.raw_response_excerpt or "")
        )
        raw_text = _scrub_secret(raw_text, api_key) or ""
        err_msg = _scrub_secret(call_result.error_message, api_key)

        return {
            **self._serialize_frame(session_id, frame),
            "ok": call_result.ok,
            "finish_reason": call_result.finish_reason,
            "error_code": call_result.error_code,
            "error_message": err_msg,
            "latency_ms": call_result.latency_ms,
            "prompt_tokens": call_result.prompt_tokens,
            "completion_tokens": call_result.completion_tokens,
            "raw_text": raw_text,
        }

    async def _run_target_simulation_frame(
        self,
        *,
        session_id: str,
        session_dir: Path,
        frame: FrameMeta,
        endpoint: Mapping[str, Any],
        api_key: str | None,
        targets: list[dict[str, Any]],
        tile_mode: str,
        tile_overlap: float,
        guardrail_config: GuardrailConfig,
        nms_iou: float,
        batch_size: int,
    ) -> dict[str, Any]:
        endpoint_id = str(endpoint["endpoint_id"])
        ep_mode = str(endpoint["mode"])
        parser_profile = str(endpoint["parser_profile"])
        max_concurrency = max(1, int(endpoint.get("max_concurrency", 4)))
        max_image_edge = int(endpoint.get("max_image_edge", 0))
        timeout_sec = float(endpoint.get("timeout_sec", 60))

        tiles = build_tile_regions(frame.width, frame.height, tile_mode, tile_overlap)
        target_by_id = {str(t["target_id"]): t for t in targets}
        batch_plan = build_batch_plan(targets, batch_size)
        target_batches: list[tuple[int, list[dict[str, Any]]]] = [
            (
                int(entry["batch_index"]),
                [target_by_id[str(tid)] for tid in entry["target_ids"]],
            )
            for entry in batch_plan
        ]
        target_name_by_id = {str(t["target_id"]): str(t["name"]) for t in targets}

        view_cache = _ViewImageCache()
        for tile in tiles:
            view_cache.register(
                (frame.file_name, tile.crop_box, max_image_edge),
                len(target_batches),
            )

        frame_start = time.monotonic()

        async def _execute_tile_batch(
            tile: TileRegion, batch_index: int, batch_targets: list[dict[str, Any]]
        ) -> dict[str, Any]:
            target_names = [str(t["name"]) for t in batch_targets]
            view_key = (frame.file_name, tile.crop_box, max_image_edge)
            batch_start = time.monotonic()

            def _batch_error(
                *,
                err_code: str,
                err_msg: str,
                finish_reason: str | None = None,
                latency_ms: int | None = None,
                prompt_tokens: int | None = None,
                completion_tokens: int | None = None,
                raw_text: str = "",
            ) -> dict[str, Any]:
                safe_msg = _scrub_secret(err_msg, api_key) or err_code
                return {
                    "tile_index": tile.tile_index,
                    "batch_index": batch_index,
                    "ok": False,
                    "finish_reason": finish_reason,
                    "error_code": err_code,
                    "error_message": safe_msg,
                    "latency_ms": (
                        latency_ms
                        if latency_ms is not None
                        else max(0, round((time.monotonic() - batch_start) * 1000))
                    ),
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "raw_text": _scrub_secret(raw_text, api_key) or "",
                    "evaluated_detections": [],
                    "judgments": [
                        ViewJudgment(
                            target_id=str(t["target_id"]),
                            status="UNJUDGED",
                            reason=err_code,
                        )
                        for t in batch_targets
                    ],
                }

            released = False
            try:
                try:
                    prompt = build_batch_prompt(
                        batch_targets,
                        mode=ep_mode,
                        parser_profile=parser_profile,
                        coord_space=guardrail_config.coord_space,
                    )
                except Exception as exc:
                    if _is_disk_full_error(exc):
                        raise
                    return _batch_error(
                        err_code="REQUEST_ERROR",
                        err_msg=f"构造提示词失败: {exc}",
                    )

                async with self.limiter.acquire(
                    endpoint_id, max_concurrency, TrafficClass.PLAYGROUND
                ):
                    try:
                        async def _load_view() -> tuple[str, tuple[int, int]]:
                            frame_file = self._resolve_safe_frame_file(
                                session_dir, frame.file_name
                            )
                            return await run_in_thread_drain_on_cancel(
                                prepare_tile_image_url,
                                frame_file,
                                tile,
                                max_image_edge=max_image_edge,
                            )

                        image_url, sent_size = await view_cache.get_or_prepare(
                            view_key, _load_view
                        )
                    except (
                        OSError,
                        SyntaxError,
                        ValueError,
                        Image.DecompressionBombError,
                        PlaygroundError,
                    ) as exc:
                        if _is_disk_full_error(exc):
                            raise
                        return _batch_error(
                            err_code="FRAME_READ_ERROR",
                            err_msg=f"读取或解码测试图像失败: {exc}",
                        )
                    except Exception as exc:
                        if _is_disk_full_error(exc):
                            raise
                        return _batch_error(
                            err_code="INTERNAL_ERROR",
                            err_msg=f"准备测试切片图像失败: {exc}",
                        )

                    try:
                        call_result = await self.openai_client.call_vision(
                            base_url=str(endpoint["base_url"]),
                            model=str(endpoint["model"]),
                            image_url=image_url,
                            prompt=prompt,
                            timeout_sec=timeout_sec,
                            api_key=api_key,
                        )
                    except Exception as exc:
                        if _is_disk_full_error(exc):
                            raise
                        return _batch_error(
                            err_code="REQUEST_ERROR",
                            err_msg=f"模型推理调用异常: {exc}",
                        )
                    finally:
                        image_url = ""

                view_cache.release(view_key)
                released = True

                raw_text = (
                    call_result.content
                    if call_result.ok and call_result.content is not None
                    else (call_result.raw_response_excerpt or "")
                )
                raw_text = _scrub_secret(raw_text, api_key) or ""

                if not call_result.ok:
                    err_code = call_result.error_code or "REQUEST_ERROR"
                    err_msg = _scrub_secret(call_result.error_message, api_key) or "请求失败"
                    return _batch_error(
                        err_code=err_code,
                        err_msg=err_msg,
                        finish_reason=call_result.finish_reason,
                        latency_ms=call_result.latency_ms,
                        prompt_tokens=call_result.prompt_tokens,
                        completion_tokens=call_result.completion_tokens,
                        raw_text=raw_text,
                    )

                try:
                    parser = get_parser(parser_profile, mode=ep_mode)
                    parsed = parser.parse(call_result.content or "", target_names)
                except ParserError as exc:
                    return _batch_error(
                        err_code="PARSE_ERROR",
                        err_msg=str(exc) or "响应解析失败",
                        finish_reason=call_result.finish_reason,
                        latency_ms=call_result.latency_ms,
                        prompt_tokens=call_result.prompt_tokens,
                        completion_tokens=call_result.completion_tokens,
                        raw_text=raw_text,
                    )
                except Exception as exc:
                    return _batch_error(
                        err_code="INTERNAL_ERROR",
                        err_msg=f"响应解析异常: {exc}",
                        finish_reason=call_result.finish_reason,
                        latency_ms=call_result.latency_ms,
                        prompt_tokens=call_result.prompt_tokens,
                        completion_tokens=call_result.completion_tokens,
                        raw_text=raw_text,
                    )

                try:
                    if parsed.mode == "CLASSIFICATION":
                        name_to_id = {
                            str(t["name"]): str(t["target_id"]) for t in batch_targets
                        }
                        judgments = [
                            ViewJudgment(
                                target_id=name_to_id[name],
                                status="POSITIVE" if present else "NEGATIVE",
                                reason=None,
                            )
                            for name, present in (parsed.classifications or {}).items()
                        ]
                        evaluated_dets = []
                    else:
                        evaluated_dets, judgments = evaluate_detection_batch(
                            parsed.detections,
                            batch_targets=batch_targets,
                            tile=tile,
                            sent_size=sent_size,
                            frame_size=(frame.width, frame.height),
                            config=guardrail_config,
                            answered_targets=parsed.answered_targets,
                        )
                except Exception as exc:
                    return _batch_error(
                        err_code="INTERNAL_ERROR",
                        err_msg=f"护栏评估异常: {exc}",
                        finish_reason=call_result.finish_reason,
                        latency_ms=call_result.latency_ms,
                        prompt_tokens=call_result.prompt_tokens,
                        completion_tokens=call_result.completion_tokens,
                        raw_text=raw_text,
                    )

                return {
                    "tile_index": tile.tile_index,
                    "batch_index": batch_index,
                    "ok": True,
                    "finish_reason": call_result.finish_reason,
                    "error_code": None,
                    "error_message": None,
                    "latency_ms": call_result.latency_ms,
                    "prompt_tokens": call_result.prompt_tokens,
                    "completion_tokens": call_result.completion_tokens,
                    "raw_text": raw_text,
                    "evaluated_detections": evaluated_dets,
                    "judgments": judgments,
                }
            finally:
                if not released:
                    view_cache.release(view_key)

        batch_jobs = [
            _execute_tile_batch(tile, batch_idx, batch_targets)
            for tile in tiles
            for batch_idx, batch_targets in target_batches
        ]
        try:
            batch_outcomes = await _gather_structured(batch_jobs)
        finally:
            await view_cache.aclose()
        batch_outcomes.sort(key=lambda item: (item["tile_index"], item["batch_index"]))

        all_detections: list[dict[str, Any]] = []
        view_grid: dict[tuple[str, int], tuple[str, str | None]] = {}
        view_judgments_flat: list[dict[str, Any]] = []
        batch_summaries: list[dict[str, Any]] = []
        next_det_id = 1

        for outcome in batch_outcomes:
            tile_idx = int(outcome["tile_index"])
            for det in outcome["evaluated_detections"]:
                tid = str(det.target_id)
                all_detections.append(
                    {
                        "detection_id": next_det_id,
                        "tile_index": tile_idx,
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
                    }
                )
                next_det_id += 1

            for judgment in outcome["judgments"]:
                view_grid[(judgment.target_id, tile_idx)] = (judgment.status, judgment.reason)
                view_judgments_flat.append(
                    {
                        "tile_index": tile_idx,
                        "target_id": judgment.target_id,
                        "target_name": target_name_by_id.get(
                            judgment.target_id, judgment.target_id
                        ),
                        "status": judgment.status,
                        "reason": judgment.reason,
                    }
                )

            batch_summaries.append(
                {
                    "tile_index": tile_idx,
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

        _apply_cross_tile_nms(all_detections, nms_iou=nms_iou)
        judgments, hit_target_count, has_partial_coverage = _aggregate_playground_judgments(
            targets, view_grid, num_tiles=len(tiles)
        )

        valid_detections = [
            d for d in all_detections if d["filtered_reason"] is None and d["suppressed_by"] is None
        ]
        filtered_detections = [d for d in all_detections if d["filtered_reason"] is not None]
        suppressed_detections = [
            d
            for d in all_detections
            if d["filtered_reason"] is None and d["suppressed_by"] is not None
        ]

        if len(batch_summaries) == 1:
            combined_raw_text = str(batch_summaries[0]["raw_text"])
        else:
            combined_raw_text = "\n\n".join(
                f"[tile {b['tile_index']} / batch {b['batch_index']}]\n{b['raw_text']}"
                for b in batch_summaries
            )

        frame_latency_ms = max(0, round((time.monotonic() - frame_start) * 1000))
        all_ok = all(b["ok"] for b in batch_summaries)
        first_error = next((b for b in batch_summaries if not b["ok"]), None)
        finish_reason = (
            batch_summaries[0]["finish_reason"]
            if len(batch_summaries) == 1
            else (
                "stop"
                if all(b["finish_reason"] == "stop" for b in batch_summaries)
                else (first_error["finish_reason"] if first_error else None)
            )
        )

        return {
            **self._serialize_frame(session_id, frame),
            "ok": all_ok,
            "finish_reason": finish_reason,
            "error_code": first_error["error_code"] if first_error else None,
            "error_message": first_error["error_message"] if first_error else None,
            "latency_ms": frame_latency_ms,
            "total_call_latency_ms": sum(int(b["latency_ms"]) for b in batch_summaries),
            "prompt_tokens": _sum_optional_ints([b["prompt_tokens"] for b in batch_summaries]),
            "completion_tokens": _sum_optional_ints(
                [b["completion_tokens"] for b in batch_summaries]
            ),
            "raw_text": combined_raw_text,
            "tile_mode": tile_mode,
            "tile_count": len(tiles),
            "hit_target_count": hit_target_count,
            "has_partial_coverage": has_partial_coverage,
            "detections": all_detections,
            "valid_detections": valid_detections,
            "filtered_detections": filtered_detections,
            "suppressed_detections": suppressed_detections,
            "judgments": judgments,
            "view_judgments": view_judgments_flat,
            "batches": batch_summaries,
        }

    async def _run_single_endpoint(
        self,
        *,
        session_id: str,
        session_dir: Path,
        frames: list[FrameMeta],
        endpoint: Mapping[str, Any],
        mode: str,
        prompt: str | None,
        system_prompt: str | None,
        targets: list[dict[str, Any]],
        tile_mode: str,
        tile_overlap: float,
        guardrail_config: GuardrailConfig,
        nms_iou: float,
        batch_size: int,
        on_frame_complete: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        ep_start = time.monotonic()
        endpoint_id = str(endpoint["endpoint_id"])
        base_summary = {
            "endpoint_id": endpoint_id,
            "endpoint_name": str(endpoint["name"]),
            "model": str(endpoint["model"]),
            "mode": str(endpoint["mode"]),
            "parser_profile": str(endpoint["parser_profile"]),
        }

        try:
            api_key = self._resolve_endpoint_api_key(endpoint)
        except Exception as exc:
            return {
                **base_summary,
                "ok": False,
                "error_code": "CREDENTIAL_MISMATCH",
                "error_message": str(exc) or "端点凭据校验失败（fail-closed）",
                "latency_ms": max(0, round((time.monotonic() - ep_start) * 1000)),
                "prompt_tokens": None,
                "completion_tokens": None,
                "frames": [],
            }

        async def _execute_one_frame(frame: FrameMeta) -> dict[str, Any]:
            if mode == "FREE_PROMPT":
                assert prompt is not None
                return await self._run_free_prompt_frame(
                    session_id=session_id,
                    session_dir=session_dir,
                    frame=frame,
                    endpoint=endpoint,
                    api_key=api_key,
                    prompt=prompt,
                    system_prompt=system_prompt,
                )
            return await self._run_target_simulation_frame(
                session_id=session_id,
                session_dir=session_dir,
                frame=frame,
                endpoint=endpoint,
                api_key=api_key,
                targets=targets,
                tile_mode=tile_mode,
                tile_overlap=tile_overlap,
                guardrail_config=guardrail_config,
                nms_iou=nms_iou,
                batch_size=batch_size,
            )

        tiles_per_frame = (
            1
            if mode == "FREE_PROMPT" or tile_mode == "FULL"
            else (4 if tile_mode == "GRID_2X2" else 9)
        )
        max_concurrency = max(1, int(endpoint.get("max_concurrency", 4)))
        max_frames_in_flight = max(1, max_concurrency // tiles_per_frame)

        results_by_pos: list[dict[str, Any] | None] = [None] * len(frames)
        in_flight: dict[asyncio.Task[dict[str, Any]], int] = {}
        next_pos = 0

        def _schedule_more() -> None:
            nonlocal next_pos
            while next_pos < len(frames) and len(in_flight) < max_frames_in_flight:
                pos = next_pos
                next_pos += 1
                task = asyncio.create_task(_execute_one_frame(frames[pos]))
                in_flight[task] = pos

        try:
            _schedule_more()
            while in_flight:
                done, _ = await asyncio.wait(
                    in_flight.keys(),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                completed_pairs: list[tuple[int, dict[str, Any]]] = []
                for task in done:
                    pos = in_flight.pop(task)
                    frame_res = task.result()
                    results_by_pos[pos] = frame_res
                    completed_pairs.append((pos, frame_res))
                # Start next frames immediately so GPU stays saturated while streaming
                _schedule_more()
                completed_pairs.sort(key=lambda item: item[0])
                if on_frame_complete is not None:
                    for _pos, frame_res in completed_pairs:
                        await on_frame_complete(endpoint_id, frame_res)
        except BaseException:
            await _cancel_and_drain(list(in_flight.keys()))
            raise

        frame_list = [res for res in results_by_pos if res is not None]
        first_err = next((f for f in frame_list if not f["ok"]), None)
        return {
            **base_summary,
            "ok": all(f["ok"] for f in frame_list),
            "error_code": first_err["error_code"] if first_err else None,
            "error_message": first_err["error_message"] if first_err else None,
            "latency_ms": max(0, round((time.monotonic() - ep_start) * 1000)),
            "prompt_tokens": _sum_optional_ints([f["prompt_tokens"] for f in frame_list]),
            "completion_tokens": _sum_optional_ints([f["completion_tokens"] for f in frame_list]),
            "frames": frame_list,
        }

    def _validate_run_inputs(
        self,
        *,
        endpoint_ids: Sequence[str],
        mode: str,
        prompt: str | None,
        tile_mode: str | None,
        tile_overlap: float | None,
        coord_space: str,
        target_ids: Sequence[str] | None,
    ) -> tuple[list[str], str | None, list[str]]:
        if mode not in ("FREE_PROMPT", "TARGET_SIMULATION"):
            raise PlaygroundValidationError(f"不支持的测试模式: {mode}")

        dedup_endpoint_ids = list(dict.fromkeys(str(eid) for eid in endpoint_ids if str(eid)))
        if not dedup_endpoint_ids:
            raise PlaygroundValidationError("请至少选择 1 个模型节点")

        clean_prompt: str | None = None
        if mode == "FREE_PROMPT":
            clean_prompt = (prompt or "").strip()
            if not clean_prompt:
                raise PlaygroundValidationError("自由提示词模式必须填写非空提示词")
        else:
            if tile_mode is not None and tile_mode not in ("FULL", "GRID_2X2", "GRID_3X3"):
                raise PlaygroundValidationError(f"不支持的切片模式: {tile_mode}")
            if tile_overlap is not None and (
                isinstance(tile_overlap, bool)
                or not isinstance(tile_overlap, (int, float))
                or not math.isfinite(tile_overlap)
                or not (0.0 <= float(tile_overlap) <= 0.4)
            ):
                raise PlaygroundValidationError("tile_overlap 必须在 [0.0, 0.4] 范围内")
            if coord_space not in ("normalized", "pixels"):
                raise PlaygroundValidationError(f"不支持的坐标空间: {coord_space}")

        dedup_target_ids = list(dict.fromkeys(str(tid) for tid in (target_ids or ()) if str(tid)))
        return dedup_endpoint_ids, clean_prompt, dedup_target_ids

    def _prepare_run_plan_for_session(
        self,
        *,
        session: PlaygroundSession,
        dedup_endpoint_ids: list[str],
        mode: str,
        clean_prompt: str | None,
        system_prompt: str | None,
        targets: Sequence[str | Mapping[str, Any]] | None,
        dedup_target_ids: list[str],
        tile_mode: str | None,
        tile_overlap: float | None,
        coord_space: str,
        batch_size: int | None,
        guardrails: Mapping[str, Any] | None,
        frame_names: Sequence[str] | None,
    ) -> _PreparedRunPlan:
        if frame_names is not None:
            selected_names = list(dict.fromkeys(str(name) for name in frame_names))
            if not selected_names:
                raise PlaygroundValidationError("frame_names 不能为空列表")
            selected_frames: list[FrameMeta] = []
            for fname in selected_names:
                if not _is_safe_component(fname):
                    raise PlaygroundForbiddenError(f"非法的帧文件名: {fname}")
                meta = session.registered_frames.get(fname)
                if meta is None:
                    raise PlaygroundNotFoundError(f"帧文件未在该会话中登记: {fname}")
                selected_frames.append(meta)
        else:
            selected_frames = list(session.registered_frames.values())

        # STRICT ISOLATION: only read via read_snapshot() (?mode=ro).
        with self.database.read_snapshot() as conn:
            endpoints = get_endpoints_by_ids(conn, dedup_endpoint_ids)
            db_targets = (
                get_targets_by_ids(conn, dedup_target_ids)
                if mode == "TARGET_SIMULATION" and dedup_target_ids
                else []
            )
            inference_defaults = get_setting(conn, "inference_defaults", {}) or {}

        if len(endpoints) != len(dedup_endpoint_ids):
            found = {str(ep["endpoint_id"]) for ep in endpoints}
            missing = [eid for eid in dedup_endpoint_ids if eid not in found]
            raise PlaygroundValidationError(f"存在未找到的模型节点 ID: {missing}")

        inactive = [
            str(ep["name"])
            for ep in endpoints
            if int(ep.get("archived", 0)) == 1 or int(ep.get("enabled", 1)) != 1
        ]
        if inactive:
            raise PlaygroundValidationError(f"以下模型节点未启用或已归档: {inactive}")

        resolved_targets: list[dict[str, Any]] = []
        if mode == "TARGET_SIMULATION":
            if coord_space == "pixels" and any(
                str(ep.get("parser_profile", "")) == "wevisone_token" for ep in endpoints
            ):
                raise PlaygroundValidationError(
                    "wevisone_token 仅支持归一化坐标 (normalized)，不支持 pixels 坐标空间"
                )
            if len(db_targets) != len(dedup_target_ids):
                found_tids = {str(t["target_id"]) for t in db_targets}
                missing_tids = [tid for tid in dedup_target_ids if tid not in found_tids]
                raise PlaygroundValidationError(f"存在未找到的目标 ID: {missing_tids}")
            resolved_targets = self._resolve_targets_for_simulation(
                db_targets=db_targets,
                custom_targets=targets,
            )

        effective_tile_mode = (
            tile_mode
            if tile_mode is not None
            else str(inference_defaults.get("tile_mode", "FULL"))
        )
        effective_tile_overlap_raw = (
            tile_overlap
            if tile_overlap is not None
            else inference_defaults.get("tile_overlap", 0.15)
        )
        if effective_tile_mode not in ("FULL", "GRID_2X2", "GRID_3X3"):
            raise PlaygroundValidationError(f"不支持的切片模式: {effective_tile_mode}")
        try:
            effective_tile_overlap = float(effective_tile_overlap_raw)
        except (TypeError, ValueError, OverflowError) as exc:
            raise PlaygroundValidationError("tile_overlap 必须是有限数值") from exc
        if (
            isinstance(effective_tile_overlap_raw, bool)
            or not math.isfinite(effective_tile_overlap)
            or not (0.0 <= effective_tile_overlap <= 0.4)
        ):
            raise PlaygroundValidationError("tile_overlap 必须在 [0.0, 0.4] 范围内")

        def _parse_gr_float(
            name: str,
            raw_val: Any,
            *,
            low: float,
            high: float,
            inclusive_low: bool = True,
        ) -> float:
            if isinstance(raw_val, bool):
                raise PlaygroundValidationError(f"{name} 必须是有效数值")
            try:
                parsed_val = float(raw_val)
            except (TypeError, ValueError, OverflowError) as exc:
                raise PlaygroundValidationError(f"{name} 必须是有限数值") from exc
            low_ok = parsed_val >= low if inclusive_low else parsed_val > low
            if not math.isfinite(parsed_val) or not (low_ok and parsed_val <= high):
                bracket = "[" if inclusive_low else "("
                raise PlaygroundValidationError(f"{name} 必须在 {bracket}{low}, {high}] 范围内")
            return parsed_val

        gr_src = guardrails or {}
        min_box_px = _parse_gr_float(
            "min_box_px",
            gr_src.get("min_box_px", inference_defaults.get("min_box_px", 8.0)),
            low=0.0,
            high=10000.0,
        )
        max_box_coverage = _parse_gr_float(
            "max_box_coverage",
            gr_src.get("max_box_coverage", inference_defaults.get("max_box_coverage", 0.95)),
            low=0.0,
            high=1.0,
            inclusive_low=False,
        )
        full_tile_coverage = _parse_gr_float(
            "full_tile_coverage",
            gr_src.get("full_tile_coverage", inference_defaults.get("full_tile_coverage", 0.95)),
            low=0.0,
            high=1.0,
        )
        nms_iou = _parse_gr_float(
            "nms_iou",
            gr_src.get("nms_iou", inference_defaults.get("nms_iou", 0.50)),
            low=0.0,
            high=1.0,
            inclusive_low=False,
        )
        guardrail_config = GuardrailConfig(
            min_box_px=min_box_px,
            max_box_coverage=max_box_coverage,
            full_tile_coverage=full_tile_coverage,
            coord_space=coord_space,
        )
        effective_batch_size = int(
            batch_size if batch_size is not None else inference_defaults.get("batch_size", 8)
        )
        effective_batch_size = max(1, effective_batch_size)

        return _PreparedRunPlan(
            session_id=session.session_id,
            session_dir=session.session_dir,
            selected_frames=selected_frames,
            endpoints=[dict(ep) for ep in endpoints],
            mode=mode,
            prompt=clean_prompt,
            system_prompt=system_prompt,
            targets=resolved_targets,
            tile_mode=effective_tile_mode,
            tile_overlap=effective_tile_overlap,
            guardrail_config=guardrail_config,
            nms_iou=nms_iou,
            batch_size=effective_batch_size,
        )

    async def run_inference(
        self,
        *,
        session_id: str,
        endpoint_ids: Sequence[str],
        mode: str,
        prompt: str | None = None,
        system_prompt: str | None = None,
        targets: Sequence[str | Mapping[str, Any]] | None = None,
        target_ids: Sequence[str] | None = None,
        tile_mode: str | None = None,
        tile_overlap: float | None = None,
        coord_space: str = "normalized",
        batch_size: int | None = None,
        guardrails: Mapping[str, Any] | None = None,
        frame_names: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Run FREE_PROMPT or TARGET_SIMULATION concurrently across 1..N endpoints."""
        dedup_endpoint_ids, clean_prompt, dedup_target_ids = self._validate_run_inputs(
            endpoint_ids=endpoint_ids,
            mode=mode,
            prompt=prompt,
            tile_mode=tile_mode,
            tile_overlap=tile_overlap,
            coord_space=coord_space,
            target_ids=target_ids,
        )

        async with self._hold_session(session_id) as session:
            plan = self._prepare_run_plan_for_session(
                session=session,
                dedup_endpoint_ids=dedup_endpoint_ids,
                mode=mode,
                clean_prompt=clean_prompt,
                system_prompt=system_prompt,
                targets=targets,
                dedup_target_ids=dedup_target_ids,
                tile_mode=tile_mode,
                tile_overlap=tile_overlap,
                coord_space=coord_space,
                batch_size=batch_size,
                guardrails=guardrails,
                frame_names=frame_names,
            )

            results = await _gather_structured(
                [
                    self._run_single_endpoint(
                        session_id=plan.session_id,
                        session_dir=plan.session_dir,
                        frames=plan.selected_frames,
                        endpoint=endpoint,
                        mode=plan.mode,
                        prompt=plan.prompt,
                        system_prompt=plan.system_prompt,
                        targets=plan.targets,
                        tile_mode=plan.tile_mode,
                        tile_overlap=plan.tile_overlap,
                        guardrail_config=plan.guardrail_config,
                        nms_iou=plan.nms_iou,
                        batch_size=plan.batch_size,
                    )
                    for endpoint in plan.endpoints
                ]
            )

            return {
                "session_id": plan.session_id,
                "mode": plan.mode,
                "tile_mode": plan.tile_mode if plan.mode == "TARGET_SIMULATION" else "FULL",
                "tile_overlap": plan.tile_overlap if plan.mode == "TARGET_SIMULATION" else 0.0,
                "frames": [self._serialize_frame(plan.session_id, f) for f in plan.selected_frames],
                "targets": plan.targets,
                "results": list(results),
            }

    async def open_inference_stream(
        self,
        *,
        session_id: str,
        endpoint_ids: Sequence[str],
        mode: str,
        prompt: str | None = None,
        system_prompt: str | None = None,
        targets: Sequence[str | Mapping[str, Any]] | None = None,
        target_ids: Sequence[str] | None = None,
        tile_mode: str | None = None,
        tile_overlap: float | None = None,
        coord_space: str = "normalized",
        batch_size: int | None = None,
        guardrails: Mapping[str, Any] | None = None,
        frame_names: Sequence[str] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Validate inputs before streaming, then yield progressive frame/endpoint events."""
        dedup_endpoint_ids, clean_prompt, dedup_target_ids = self._validate_run_inputs(
            endpoint_ids=endpoint_ids,
            mode=mode,
            prompt=prompt,
            tile_mode=tile_mode,
            tile_overlap=tile_overlap,
            coord_space=coord_space,
            target_ids=target_ids,
        )

        hold_cm = self._hold_session(session_id)
        session = await hold_cm.__aenter__()
        try:
            plan = self._prepare_run_plan_for_session(
                session=session,
                dedup_endpoint_ids=dedup_endpoint_ids,
                mode=mode,
                clean_prompt=clean_prompt,
                system_prompt=system_prompt,
                targets=targets,
                dedup_target_ids=dedup_target_ids,
                tile_mode=tile_mode,
                tile_overlap=tile_overlap,
                coord_space=coord_space,
                batch_size=batch_size,
                guardrails=guardrails,
                frame_names=frame_names,
            )
        except BaseException as exc:
            await hold_cm.__aexit__(type(exc), exc, exc.__traceback__)
            raise

        async def _event_stream() -> AsyncIterator[dict[str, Any]]:
            queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
            endpoint_tasks: list[asyncio.Task[dict[str, Any]]] = []
            ep_results: list[dict[str, Any] | None] = [None] * len(plan.endpoints)
            serialized_frames = [
                self._serialize_frame(plan.session_id, f) for f in plan.selected_frames
            ]
            effective_tile_mode = plan.tile_mode if plan.mode == "TARGET_SIMULATION" else "FULL"
            effective_tile_overlap = plan.tile_overlap if plan.mode == "TARGET_SIMULATION" else 0.0

            async def _on_frame(ep_id: str, frame_res: dict[str, Any]) -> None:
                await queue.put(
                    (
                        "event",
                        {
                            "type": "frame",
                            "endpoint_id": ep_id,
                            "frame_index": frame_res.get("frame_index"),
                            "frame": frame_res,
                        },
                    )
                )

            async def _run_ep(idx: int, endpoint: Mapping[str, Any]) -> dict[str, Any]:
                try:
                    res = await self._run_single_endpoint(
                        session_id=plan.session_id,
                        session_dir=plan.session_dir,
                        frames=plan.selected_frames,
                        endpoint=endpoint,
                        mode=plan.mode,
                        prompt=plan.prompt,
                        system_prompt=plan.system_prompt,
                        targets=plan.targets,
                        tile_mode=plan.tile_mode,
                        tile_overlap=plan.tile_overlap,
                        guardrail_config=plan.guardrail_config,
                        nms_iou=plan.nms_iou,
                        batch_size=plan.batch_size,
                        on_frame_complete=_on_frame,
                    )
                    ep_results[idx] = res
                    await queue.put(
                        (
                            "event",
                            {
                                "type": "endpoint_done",
                                "endpoint_id": str(endpoint["endpoint_id"]),
                                "result": res,
                            },
                        )
                    )
                    return res
                except BaseException as exc:
                    await queue.put(("error", exc))
                    raise
                finally:
                    await queue.put(("ep_finished", idx))

            try:
                yield {
                    "type": "init",
                    "session_id": plan.session_id,
                    "mode": plan.mode,
                    "tile_mode": effective_tile_mode,
                    "tile_overlap": effective_tile_overlap,
                    "frames": serialized_frames,
                    "targets": plan.targets,
                    "endpoints": [
                        {
                            "endpoint_id": str(ep["endpoint_id"]),
                            "endpoint_name": str(ep["name"]),
                            "model": str(ep["model"]),
                            "mode": str(ep["mode"]),
                            "parser_profile": str(ep["parser_profile"]),
                        }
                        for ep in plan.endpoints
                    ],
                }

                for idx, ep in enumerate(plan.endpoints):
                    endpoint_tasks.append(asyncio.create_task(_run_ep(idx, ep)))

                remaining = len(endpoint_tasks)
                while remaining > 0:
                    kind, item = await queue.get()
                    if kind == "event":
                        yield item
                    elif kind == "error":
                        raise item
                    elif kind == "ep_finished":
                        remaining -= 1

                final_results = [r for r in ep_results if r is not None]
                yield {
                    "type": "done",
                    "payload": {
                        "session_id": plan.session_id,
                        "mode": plan.mode,
                        "tile_mode": effective_tile_mode,
                        "tile_overlap": effective_tile_overlap,
                        "frames": serialized_frames,
                        "targets": plan.targets,
                        "results": final_results,
                    },
                }
            finally:
                await _cancel_and_drain(endpoint_tasks)
                await hold_cm.__aexit__(None, None, None)

        return _event_stream()
