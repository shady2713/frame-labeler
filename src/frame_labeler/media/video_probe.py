"""Read-only ffprobe inspection, SHA-256 fingerprinting, and source-change detection."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import math
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

HASH_CHUNK_BYTES = 1024 * 1024
SAMPLE_CHUNK_BYTES = 64 * 1024
DEFAULT_PROBE_TIMEOUT_SEC = 30.0
DEFAULT_REAP_TIMEOUT_SEC = 5.0


class VideoProbeError(RuntimeError):
    """Raised when ffprobe fails or a video has no usable primary video stream."""


@dataclass(frozen=True)
class FileStatSnapshot:
    file_dev: int
    file_ino: int
    file_size_bytes: int
    mtime_ns: int


@dataclass(frozen=True)
class FileFingerprint:
    file_dev: int
    file_ino: int
    file_size_bytes: int
    mtime_ns: int
    sha256: str
    sample_sha256: str

    @property
    def stat_snapshot(self) -> FileStatSnapshot:
        return FileStatSnapshot(
            file_dev=self.file_dev,
            file_ino=self.file_ino,
            file_size_bytes=self.file_size_bytes,
            mtime_ns=self.mtime_ns,
        )


@dataclass(frozen=True)
class VideoProbeResult:
    stream_index: int
    stream_start_ms: int
    duration_ms: int
    raw_width: int
    raw_height: int
    fps: float | None
    rotation_deg: int
    format_start_ms: int = 0


@dataclass(frozen=True)
class SourceCheckResult:
    status: Literal["UNCHANGED", "CHANGED", "IO_ERROR"]
    snapshot: FileStatSnapshot | None = None
    error: str | None = None


_IDENTITY_CHANGE_ERRNOS: frozenset[int] = frozenset(
    {
        errno.ENOENT,
        errno.ENOTDIR,
        errno.ELOOP,
        errno.EISDIR,
    }
)


def _is_identity_change_oserror(exc: OSError) -> bool:
    if isinstance(exc, (FileNotFoundError, NotADirectoryError, IsADirectoryError)):
        return True
    return exc.errno in _IDENTITY_CHANGE_ERRNOS


def _result_from_oserror(exc: OSError) -> SourceCheckResult:
    if _is_identity_change_oserror(exc):
        return SourceCheckResult(status="CHANGED", snapshot=None, error=str(exc))
    return SourceCheckResult(status="IO_ERROR", snapshot=None, error=str(exc))


def _snapshot_from_stat_result(st: os.stat_result) -> FileStatSnapshot:
    return FileStatSnapshot(
        file_dev=st.st_dev,
        file_ino=st.st_ino,
        file_size_bytes=st.st_size,
        mtime_ns=st.st_mtime_ns,
    )


def take_stat_snapshot(path: Path) -> FileStatSnapshot:
    return _snapshot_from_stat_result(os.stat(path))


def stat_matches(
    actual: FileStatSnapshot,
    expected_dev: int | None,
    expected_ino: int | None,
    expected_size: int | None,
    expected_mtime_ns: int | None,
) -> bool:
    return (
        actual.file_dev == expected_dev
        and actual.file_ino == expected_ino
        and actual.file_size_bytes == expected_size
        and actual.mtime_ns == expected_mtime_ns
    )


def _lstat_regular_snapshot(path: Path) -> FileStatSnapshot | None:
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None
    return _snapshot_from_stat_result(st)


def _open_regular_nofollow(path: Path) -> Any:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(os.fspath(path), flags)
    try:
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def verify_post_extract_status(
    video_path: str | Path,
    pre_stat: FileStatSnapshot,
    *,
    expected_sample_sha256: str | None = None,
) -> SourceCheckResult:
    """Post-extraction check classifying unchanged, confirmed change, and transient I/O errors."""
    target_path = Path(video_path)
    try:
        post_stat = _lstat_regular_snapshot(target_path)
    except OSError as exc:
        return _result_from_oserror(exc)
    if post_stat is None:
        return SourceCheckResult(
            status="CHANGED",
            snapshot=None,
            error="源视频不是常规文件或为符号链接",
        )
    if not stat_matches(
        post_stat,
        pre_stat.file_dev,
        pre_stat.file_ino,
        pre_stat.file_size_bytes,
        pre_stat.mtime_ns,
    ):
        return SourceCheckResult(
            status="CHANGED",
            snapshot=None,
            error="抽帧期间源视频元数据发生变化",
        )
    if expected_sample_sha256 is not None:
        try:
            with _open_regular_nofollow(target_path) as handle:
                fstat_before = os.fstat(handle.fileno())
                if not stat.S_ISREG(fstat_before.st_mode):
                    return SourceCheckResult(
                        status="CHANGED",
                        snapshot=None,
                        error="源视频不是常规文件",
                    )
                fd_stat = _snapshot_from_stat_result(fstat_before)
                if fd_stat != pre_stat:
                    return SourceCheckResult(
                        status="CHANGED",
                        snapshot=None,
                        error="抽帧期间源视频状态发生变化",
                    )
                sample_digest = _sample_sha256_from_handle(handle, fd_stat.file_size_bytes)
                fd_after = _snapshot_from_stat_result(os.fstat(handle.fileno()))
                if fd_after != pre_stat:
                    return SourceCheckResult(
                        status="CHANGED",
                        snapshot=None,
                        error="抽帧后校验期间源视频状态发生变化",
                    )
            if _lstat_regular_snapshot(target_path) != pre_stat:
                return SourceCheckResult(
                    status="CHANGED",
                    snapshot=None,
                    error="抽帧后校验期间源视频被替换",
                )
        except OSError as exc:
            return _result_from_oserror(exc)
        if sample_digest != expected_sample_sha256:
            return SourceCheckResult(
                status="CHANGED",
                snapshot=None,
                error="抽帧后源视频抽样哈希不匹配",
            )
    return SourceCheckResult(status="UNCHANGED", snapshot=post_stat, error=None)


def verify_post_extract_stat(
    path: Path,
    pre_stat: FileStatSnapshot,
    *,
    expected_sample_sha256: str | None = None,
) -> bool:
    """Post-extraction check that source stat (and optional sample hash) did not change."""
    return (
        verify_post_extract_status(
            path,
            pre_stat,
            expected_sample_sha256=expected_sample_sha256,
        ).status
        == "UNCHANGED"
    )


def _sample_sha256_from_handle(handle: Any, file_size: int) -> str:
    hasher = hashlib.sha256()
    hasher.update(str(file_size).encode("ascii"))
    hasher.update(b":")
    if file_size <= 0:
        return hasher.hexdigest()

    offsets = (
        0,
        max(0, (file_size - SAMPLE_CHUNK_BYTES) // 2),
        max(0, file_size - SAMPLE_CHUNK_BYTES),
    )
    for offset in offsets:
        handle.seek(offset)
        hasher.update(handle.read(SAMPLE_CHUNK_BYTES))
    return hasher.hexdigest()


def compute_sample_sha256(path: Path) -> str:
    """Compute a fast deterministic SHA-256 over head/mid/tail 64KB slices."""
    with path.open("rb") as handle:
        st = os.fstat(handle.fileno())
        return _sample_sha256_from_handle(handle, st.st_size)


def compute_full_sha256(path: Path) -> str:
    """Stream-hash the entire regular file in 1 MiB chunks without following symlinks."""
    try:
        pre_stat = _lstat_regular_snapshot(path)
    except OSError as exc:
        if _is_identity_change_oserror(exc):
            raise VideoProbeError("视频文件不可用或为符号链接") from exc
        raise
    if pre_stat is None:
        raise VideoProbeError("源视频不是常规文件或为符号链接")

    hasher = hashlib.sha256()
    try:
        with _open_regular_nofollow(path) as handle:
            st_open = os.fstat(handle.fileno())
            if not stat.S_ISREG(st_open.st_mode):
                raise VideoProbeError("源视频不是常规文件或为符号链接")
            while True:
                chunk = handle.read(HASH_CHUNK_BYTES)
                if not chunk:
                    break
                hasher.update(chunk)
    except OSError as exc:
        if _is_identity_change_oserror(exc):
            raise VideoProbeError("视频文件在校验期间发生变化或为符号链接") from exc
        raise
    return hasher.hexdigest()


def compute_file_fingerprint(path: Path) -> FileFingerprint:
    """Read-only fingerprint combining stat metadata, full SHA-256, and sample SHA-256."""
    try:
        lstat_before = _lstat_regular_snapshot(path)
    except OSError as exc:
        if _is_identity_change_oserror(exc):
            raise VideoProbeError("视频文件不可用或为符号链接") from exc
        raise
    if lstat_before is None:
        raise VideoProbeError("源视频不是常规文件或为符号链接")

    hasher = hashlib.sha256()
    try:
        with _open_regular_nofollow(path) as handle:
            fstat_before = os.fstat(handle.fileno())
            if not stat.S_ISREG(fstat_before.st_mode):
                raise VideoProbeError("源视频不是常规文件或为符号链接")
            st_before = _snapshot_from_stat_result(fstat_before)
            while True:
                chunk = handle.read(HASH_CHUNK_BYTES)
                if not chunk:
                    break
                hasher.update(chunk)
            sample_digest = _sample_sha256_from_handle(handle, st_before.file_size_bytes)
            st_after = _snapshot_from_stat_result(os.fstat(handle.fileno()))
            if st_before != st_after:
                raise VideoProbeError("视频文件在校验期间发生变化")
    except OSError as exc:
        if _is_identity_change_oserror(exc):
            raise VideoProbeError("视频文件在校验期间发生变化或为符号链接") from exc
        raise
    try:
        path_stat = _lstat_regular_snapshot(path)
    except OSError as exc:
        if _is_identity_change_oserror(exc):
            raise VideoProbeError("视频文件在校验期间发生变化") from exc
        raise
    if path_stat is None or path_stat != st_before:
        raise VideoProbeError("视频文件在校验期间被替换")

    return FileFingerprint(
        file_dev=st_before.file_dev,
        file_ino=st_before.file_ino,
        file_size_bytes=st_before.file_size_bytes,
        mtime_ns=st_before.mtime_ns,
        sha256=hasher.hexdigest(),
        sample_sha256=sample_digest,
    )


def verify_source_status(
    video_path: str | Path,
    *,
    expected_dev: int | None,
    expected_ino: int | None,
    expected_size: int | None,
    expected_mtime_ns: int | None,
    expected_sample_sha256: str | None,
    expected_sha256: str | None,
    force_full_hash: bool = False,
) -> SourceCheckResult:
    """Atomically verify source integrity on a single no-follow FD with structured status.

    Distinguishes confirmed source identity changes ("CHANGED": missing file, symlink,
    non-regular file, or stat/hash mismatch) from transient/non-identity I/O errors
    ("IO_ERROR": e.g. EIO, ESTALE, EACCES, ETIMEDOUT, or read failure during hashing).
    """
    target_path = Path(video_path)
    try:
        if _lstat_regular_snapshot(target_path) is None:
            return SourceCheckResult(
                status="CHANGED",
                snapshot=None,
                error="源视频不是常规文件或为符号链接",
            )
        with _open_regular_nofollow(target_path) as handle:
            fstat_before = os.fstat(handle.fileno())
            if not stat.S_ISREG(fstat_before.st_mode):
                return SourceCheckResult(
                    status="CHANGED",
                    snapshot=None,
                    error="源视频不是常规文件",
                )
            st_before = _snapshot_from_stat_result(fstat_before)
            if _lstat_regular_snapshot(target_path) != st_before:
                return SourceCheckResult(
                    status="CHANGED",
                    snapshot=None,
                    error="源视频在校验期间发生变化",
                )

            current_sample = _sample_sha256_from_handle(handle, st_before.file_size_bytes)
            st_after_sample = _snapshot_from_stat_result(os.fstat(handle.fileno()))
            if st_after_sample != st_before or _lstat_regular_snapshot(target_path) != st_before:
                return SourceCheckResult(
                    status="CHANGED",
                    snapshot=None,
                    error="源视频在校验期间发生变化",
                )

            if (
                not force_full_hash
                and stat_matches(
                    st_before, expected_dev, expected_ino, expected_size, expected_mtime_ns
                )
                and expected_sample_sha256 is not None
                and current_sample == expected_sample_sha256
            ):
                return SourceCheckResult(status="UNCHANGED", snapshot=st_before, error=None)

            if expected_sha256 is None:
                return SourceCheckResult(
                    status="CHANGED",
                    snapshot=None,
                    error="源视频元数据或抽样哈希不匹配",
                )

            handle.seek(0)
            hasher = hashlib.sha256()
            while True:
                chunk = handle.read(HASH_CHUNK_BYTES)
                if not chunk:
                    break
                hasher.update(chunk)
            st_after_full = _snapshot_from_stat_result(os.fstat(handle.fileno()))
            if st_after_full != st_before or _lstat_regular_snapshot(target_path) != st_before:
                return SourceCheckResult(
                    status="CHANGED",
                    snapshot=None,
                    error="源视频在校验期间发生变化",
                )
            if hasher.hexdigest() == expected_sha256:
                return SourceCheckResult(status="UNCHANGED", snapshot=st_before, error=None)
            return SourceCheckResult(
                status="CHANGED",
                snapshot=None,
                error="源视频内容哈希不匹配",
            )
    except OSError as exc:
        return _result_from_oserror(exc)


def verify_source_and_snapshot(
    path: str | Path,
    *,
    expected_dev: int | None,
    expected_ino: int | None,
    expected_size: int | None,
    expected_mtime_ns: int | None,
    expected_sample_sha256: str | None,
    expected_sha256: str | None,
    force_full_hash: bool = False,
) -> FileStatSnapshot | None:
    """Atomically verify source integrity on a single no-follow FD and return its snapshot.

    Rejects symlinks and non-regular files, verifies (dev, ino, size, mtime_ns) and
    sample_sha256 on the same open descriptor, falling back to full SHA-256 verification
    against expected_sha256 when metadata/sample changed. Returns the verified
    FileStatSnapshot on match, or None on mismatch, symlink, or I/O error.
    """
    result = verify_source_status(
        path,
        expected_dev=expected_dev,
        expected_ino=expected_ino,
        expected_size=expected_size,
        expected_mtime_ns=expected_mtime_ns,
        expected_sample_sha256=expected_sample_sha256,
        expected_sha256=expected_sha256,
        force_full_hash=force_full_hash,
    )
    return result.snapshot if result.status == "UNCHANGED" else None


def verify_source_unchanged(
    path: str | Path,
    *,
    expected_dev: int | None,
    expected_ino: int | None,
    expected_size: int | None,
    expected_mtime_ns: int | None,
    expected_sample_sha256: str | None,
    expected_sha256: str | None,
    force_full_hash: bool = False,
) -> bool:
    """Pre-extraction source integrity verification."""
    return (
        verify_source_and_snapshot(
            path,
            expected_dev=expected_dev,
            expected_ino=expected_ino,
            expected_size=expected_size,
            expected_mtime_ns=expected_mtime_ns,
            expected_sample_sha256=expected_sample_sha256,
            expected_sha256=expected_sha256,
            force_full_hash=force_full_hash,
        )
        is not None
    )


def _parse_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(parsed):
        return None
    return parsed


def _parse_fps(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    if "/" in value:
        num_str, den_str = value.split("/", 1)
        num = _parse_float(num_str)
        den = _parse_float(den_str)
        if num is None or den is None or den <= 0 or num <= 0:
            return None
        fps = num / den
        return fps if math.isfinite(fps) and fps > 0 else None
    parsed = _parse_float(value)
    return parsed if parsed is not None and math.isfinite(parsed) and parsed > 0 else None


def _extract_rotation_deg(stream: dict[str, Any]) -> int:
    side_data = stream.get("side_data_list")
    if isinstance(side_data, list):
        for item in side_data:
            if isinstance(item, dict) and "rotation" in item:
                rot = _parse_float(item.get("rotation"))
                if rot is not None:
                    return int(round(rot)) % 360

    tags = stream.get("tags")
    if isinstance(tags, dict):
        for key in ("rotate", "ROTATE"):
            if key in tags:
                rot = _parse_float(tags.get(key))
                if rot is not None:
                    return int(round(rot)) % 360
    return 0


def _is_disposition_flag(stream: dict[str, Any], flag_name: str) -> bool:
    disposition = stream.get("disposition")
    if not isinstance(disposition, dict):
        return False
    raw = disposition.get(flag_name)
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int):
        return raw == 1
    if isinstance(raw, str):
        return raw.strip() == "1"
    return False


_HMS_INT_RE = re.compile(r"^[0-9]+$")
_HMS_SEC_RE = re.compile(r"^(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)$")


def _parse_hms_duration(value: Any) -> float | None:
    if not isinstance(value, str):
        return None
    parts = value.strip().split(":")
    if len(parts) != 3:
        return None
    hours_str, minutes_str, seconds_str = parts
    if not _HMS_INT_RE.fullmatch(hours_str) or not _HMS_INT_RE.fullmatch(minutes_str):
        return None
    if not _HMS_SEC_RE.fullmatch(seconds_str):
        return None
    try:
        hours = int(hours_str)
        minutes = int(minutes_str)
        seconds = float(seconds_str)
    except (ValueError, OverflowError):
        return None
    if hours < 0 or not (0 <= minutes <= 59):
        return None
    if not math.isfinite(seconds) or not (0.0 <= seconds < 60.0):
        return None
    try:
        total = float(hours) * 3600.0 + float(minutes) * 60.0 + seconds
    except OverflowError:
        return None
    return total if math.isfinite(total) and total > 0 else None


def _seconds_to_ms(value: float | None, *, require_positive: bool = False) -> int | None:
    if value is None:
        return None
    if require_positive and value <= 0:
        return None
    ms_float = value * 1000.0
    if not math.isfinite(ms_float):
        return None
    return max(1, round(ms_float)) if require_positive else round(ms_float)


def _parse_duration_tags_ms(tags: Any) -> int | None:
    """Extract a positive finite duration (ms) from DURATION / DURATION-<lang> tag entries."""
    if not isinstance(tags, dict):
        return None
    exact_keys: list[str] = []
    lang_keys: list[str] = []
    for key in tags:
        if not isinstance(key, str):
            continue
        lowered = key.lower()
        if lowered == "duration":
            exact_keys.append(key)
        elif lowered.startswith("duration-") and len(lowered) > len("duration-"):
            lang_keys.append(key)
    exact_keys.sort(key=lambda k: (0 if k == "DURATION" else 1 if k == "duration" else 2, k))
    lang_keys.sort()
    for key in (*exact_keys, *lang_keys):
        raw = tags.get(key)
        parsed = _parse_hms_duration(raw)
        if parsed is None:
            parsed = _parse_float(raw)
        duration_ms = _seconds_to_ms(parsed, require_positive=True)
        if duration_ms is not None:
            return duration_ms
    return None


def parse_ffprobe_output(payload: dict[str, Any]) -> VideoProbeResult:
    """Select the primary non-attached-pic video stream and extract metadata."""
    streams = payload.get("streams")
    fmt = payload.get("format")
    if not isinstance(streams, list):
        raise VideoProbeError("ffprobe 输出缺少 streams 字段")
    fmt_dict = fmt if isinstance(fmt, dict) else {}

    candidates = [
        stream
        for stream in streams
        if isinstance(stream, dict)
        and stream.get("codec_type") == "video"
        and not _is_disposition_flag(stream, "attached_pic")
    ]
    if not candidates:
        raise VideoProbeError("未找到有效主视频流")

    selected = next(
        (stream for stream in candidates if _is_disposition_flag(stream, "default")),
        candidates[0],
    )

    raw_index = selected.get("index")
    if not isinstance(raw_index, int) or isinstance(raw_index, bool) or raw_index < 0:
        raise VideoProbeError("主视频流索引无效")

    raw_width = selected.get("width")
    raw_height = selected.get("height")
    if (
        not isinstance(raw_width, int)
        or isinstance(raw_width, bool)
        or not isinstance(raw_height, int)
        or isinstance(raw_height, bool)
        or raw_width <= 0
        or raw_height <= 0
    ):
        raise VideoProbeError("主视频流宽高无效")

    raw_format_start_ms = _seconds_to_ms(_parse_float(fmt_dict.get("start_time")))
    format_start_ms = raw_format_start_ms if raw_format_start_ms is not None else 0

    stream_start_ms = _seconds_to_ms(_parse_float(selected.get("start_time")))
    if stream_start_ms is None:
        stream_start_ms = format_start_ms

    stream_offset_ms = max(0, stream_start_ms - format_start_ms)
    format_duration_ms = _seconds_to_ms(
        _parse_float(fmt_dict.get("duration")), require_positive=True
    )
    format_available_ms: int | None = None
    if format_duration_ms is not None and format_duration_ms > stream_offset_ms:
        format_available_ms = format_duration_ms - stream_offset_ms

    raw_format_name = fmt_dict.get("format_name")
    format_name = raw_format_name.lower() if isinstance(raw_format_name, str) else ""
    is_matroska_or_webm = "matroska" in format_name or "webm" in format_name
    mkv_tag_offset_ms = max(0, stream_start_ms - max(0, format_start_ms))

    duration_ms = _seconds_to_ms(_parse_float(selected.get("duration")), require_positive=True)
    if duration_ms is None:
        tag_duration_ms = _parse_duration_tags_ms(selected.get("tags"))
        if tag_duration_ms is not None:
            if is_matroska_or_webm and mkv_tag_offset_ms > 0:
                adjusted_ms = tag_duration_ms - mkv_tag_offset_ms
                tag_duration_ms = adjusted_ms if adjusted_ms > 0 else None
            if (
                tag_duration_ms is not None
                and format_available_ms is not None
                and tag_duration_ms > format_available_ms + 1000
            ):
                tag_duration_ms = None
            duration_ms = tag_duration_ms
    if duration_ms is None:
        duration_ms = (
            format_available_ms if format_available_ms is not None else format_duration_ms
        )
    if duration_ms is None:
        fmt_tag_duration_ms = _parse_duration_tags_ms(fmt_dict.get("tags"))
        if fmt_tag_duration_ms is not None:
            if is_matroska_or_webm and mkv_tag_offset_ms > 0:
                adjusted_ms = fmt_tag_duration_ms - mkv_tag_offset_ms
                fmt_tag_duration_ms = adjusted_ms if adjusted_ms > 0 else None
            duration_ms = fmt_tag_duration_ms
    if duration_ms is None:
        raise VideoProbeError("无法解析有效视频时长")

    fps = _parse_fps(selected.get("avg_frame_rate")) or _parse_fps(selected.get("r_frame_rate"))
    rotation_deg = _extract_rotation_deg(selected)

    return VideoProbeResult(
        stream_index=raw_index,
        stream_start_ms=stream_start_ms,
        duration_ms=duration_ms,
        raw_width=raw_width,
        raw_height=raw_height,
        fps=fps,
        rotation_deg=rotation_deg,
        format_start_ms=format_start_ms,
    )


async def _kill_and_reap(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(proc.communicate(), timeout=DEFAULT_REAP_TIMEOUT_SEC)
        except (asyncio.TimeoutError, ProcessLookupError, OSError):
            pass


async def probe_video(
    path: Path,
    *,
    timeout_sec: float = DEFAULT_PROBE_TIMEOUT_SEC,
    semaphore: asyncio.Semaphore | None = None,
) -> VideoProbeResult:
    """Run ffprobe asynchronously on a read-only video file."""
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-protocol_whitelist",
        "file",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        "-i",
        f"file:{os.fspath(path)}",
    ]

    async def _execute() -> tuple[int, bytes, bytes]:
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            raise VideoProbeError(f"无法启动 ffprobe: {exc}") from exc
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
        except asyncio.TimeoutError as exc:
            await _kill_and_reap(proc)
            raise VideoProbeError(f"ffprobe 超时（>{timeout_sec}s）") from exc
        except BaseException:
            await _kill_and_reap(proc)
            raise
        return proc.returncode or 0, stdout, stderr

    if semaphore is not None:
        async with semaphore:
            returncode, stdout, stderr = await _execute()
    else:
        returncode, stdout, stderr = await _execute()

    if returncode != 0:
        detail = stderr.decode("utf-8", errors="replace").strip()[:300]
        raise VideoProbeError(f"ffprobe 执行失败（退出码 {returncode}）: {detail}")

    try:
        payload = json.loads(stdout.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise VideoProbeError("ffprobe 输出不是有效 JSON") from exc

    if not isinstance(payload, dict):
        raise VideoProbeError("ffprobe 输出结构无效")
    return parse_ffprobe_output(payload)
