"""Read-only ffprobe inspection, SHA-256 fingerprinting, and source-change detection."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

HASH_CHUNK_BYTES = 1024 * 1024
SAMPLE_CHUNK_BYTES = 64 * 1024
DEFAULT_PROBE_TIMEOUT_SEC = 30.0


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


def take_stat_snapshot(path: Path) -> FileStatSnapshot:
    st = os.stat(path)
    return FileStatSnapshot(
        file_dev=st.st_dev,
        file_ino=st.st_ino,
        file_size_bytes=st.st_size,
        mtime_ns=st.st_mtime_ns,
    )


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
    """Stream-hash the entire file in 1 MiB chunks without modifying it."""
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(HASH_CHUNK_BYTES)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def compute_file_fingerprint(path: Path) -> FileFingerprint:
    """Read-only fingerprint combining stat metadata, full SHA-256, and sample SHA-256."""
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        st_before = os.fstat(handle.fileno())
        while True:
            chunk = handle.read(HASH_CHUNK_BYTES)
            if not chunk:
                break
            hasher.update(chunk)
        sample_digest = _sample_sha256_from_handle(handle, st_before.st_size)
        st_after = os.fstat(handle.fileno())
        if (
            st_before.st_size != st_after.st_size
            or st_before.st_mtime_ns != st_after.st_mtime_ns
        ):
            raise VideoProbeError("视频文件在校验期间发生变化")

    return FileFingerprint(
        file_dev=st_before.st_dev,
        file_ino=st_before.st_ino,
        file_size_bytes=st_before.st_size,
        mtime_ns=st_before.st_mtime_ns,
        sha256=hasher.hexdigest(),
        sample_sha256=sample_digest,
    )


def verify_source_unchanged(
    path: Path,
    *,
    expected_dev: int | None,
    expected_ino: int | None,
    expected_size: int | None,
    expected_mtime_ns: int | None,
    expected_sample_sha256: str | None,
    expected_sha256: str | None,
) -> bool:
    """Pre-extraction source integrity verification.

    Checks (dev, ino, size, mtime_ns) + sample_sha256; if either changed,
    falls back to verifying the full SHA-256 against expected_sha256.
    """
    try:
        current_stat = take_stat_snapshot(path)
    except OSError:
        return False

    try:
        current_sample = compute_sample_sha256(path)
    except OSError:
        return False

    if (
        stat_matches(
            current_stat, expected_dev, expected_ino, expected_size, expected_mtime_ns
        )
        and expected_sample_sha256 is not None
        and current_sample == expected_sample_sha256
    ):
        return True

    if expected_sha256 is None:
        return False
    try:
        return compute_full_sha256(path) == expected_sha256
    except OSError:
        return False


def _parse_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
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
        return num / den
    parsed = _parse_float(value)
    return parsed if parsed is not None and parsed > 0 else None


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
        and not (
            isinstance(stream.get("disposition"), dict)
            and stream["disposition"].get("attached_pic") == 1
        )
    ]
    if not candidates:
        raise VideoProbeError("未找到有效主视频流")

    selected = next(
        (
            stream
            for stream in candidates
            if isinstance(stream.get("disposition"), dict)
            and stream["disposition"].get("default") == 1
        ),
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

    duration_sec = _parse_float(selected.get("duration"))
    if duration_sec is None or duration_sec <= 0:
        duration_sec = _parse_float(fmt_dict.get("duration"))
    if duration_sec is None or duration_sec <= 0:
        raise VideoProbeError("无法解析有效视频时长")
    duration_ms = max(1, round(duration_sec * 1000.0))

    start_sec = _parse_float(selected.get("start_time"))
    if start_sec is None:
        start_sec = _parse_float(fmt_dict.get("start_time"))
    stream_start_ms = round(start_sec * 1000.0) if start_sec is not None else 0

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
    )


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
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]

    async def _execute() -> tuple[int, bytes, bytes]:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
        except asyncio.TimeoutError as exc:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.communicate()
            raise VideoProbeError(f"ffprobe 超时（>{timeout_sec}s）") from exc
        except BaseException:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.communicate()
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
