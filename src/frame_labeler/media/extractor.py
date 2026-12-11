"""Uniform ffmpeg frame extraction with rotation baking, PTS normalization, and atomic drop."""

from __future__ import annotations

import asyncio
import errno
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

DEFAULT_EXTRACT_TIMEOUT_SEC = 30.0
_SHOWINFO_PTS_PATTERN = re.compile(
    r"\bpts_time:\s*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)(?=\s|$)"
)


class FrameExtractionError(RuntimeError):
    """Raised when extracting or validating a single video frame fails."""


@dataclass(frozen=True)
class ExtractedFrame:
    tmp_path: Path
    width: int
    height: int
    actual_pts_ms: int | None


def compute_sample_timestamps_ms(duration_ms: int, frame_interval_sec: float) -> list[int]:
    """Compute uniform mid-bucket sample timestamps: count = max(1, floor(D / interval))."""
    if isinstance(duration_ms, bool) or not isinstance(duration_ms, int) or duration_ms <= 0:
        raise ValueError("duration_ms must be a positive integer")
    if (
        isinstance(frame_interval_sec, bool)
        or not isinstance(frame_interval_sec, (int, float))
        or frame_interval_sec <= 0
        or not math.isfinite(frame_interval_sec)
    ):
        raise ValueError("frame_interval_sec must be positive and finite")
    duration_sec = duration_ms / 1000.0
    count = max(1, math.floor(duration_sec / frame_interval_sec))
    return [round(duration_sec * (index + 0.5) / count * 1000.0) for index in range(count)]


def build_frame_filename(video_sha256: str, frame_id: int, target_t_ms: int) -> str:
    """Build globally unique frame filename <sha8>_<frame_id>_t<ms>.jpg."""
    return f"{video_sha256[:8]}_{frame_id}_t{target_t_ms}.jpg"


def parse_showinfo_pts_ms(stderr_text: str, stream_start_ms: int = 0) -> int | None:
    """Parse ffmpeg showinfo pts_time and normalize by subtracting stream_start_ms.

    Returns None when showinfo does not report a valid finite pts_time; never fabricates
    a timestamp from target_t_ms.
    """
    for line in stderr_text.splitlines():
        if "showinfo" not in line:
            continue
        match = _SHOWINFO_PTS_PATTERN.search(line)
        if match is None:
            continue
        try:
            pts_sec = float(match.group(1))
        except ValueError:
            continue
        if not math.isfinite(pts_sec):
            continue
        return round(pts_sec * 1000.0) - stream_start_ms
    return None


def _measure_jpeg(path: Path) -> tuple[int, int]:
    if not path.is_file() or path.stat().st_size <= 0:
        raise FrameExtractionError("抽取的临时帧文件为空或不存在")
    try:
        with Image.open(path) as image:
            image.load()
            width, height = image.size
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
        raise FrameExtractionError(f"无法解码落盘 JPEG: {exc}") from exc
    if width <= 0 or height <= 0:
        raise FrameExtractionError("解码帧尺寸无效")
    return width, height


async def extract_frame_to_tmp(
    *,
    video_path: Path,
    stream_index: int,
    target_t_ms: int,
    stream_start_ms: int,
    tmp_jpg_path: Path,
    timeout_sec: float = DEFAULT_EXTRACT_TIMEOUT_SEC,
    semaphore: asyncio.Semaphore | None = None,
) -> ExtractedFrame:
    """Extract one upright JPEG to tmp_jpg_path, baking rotation and measuring real size."""
    if isinstance(stream_index, bool) or not isinstance(stream_index, int) or stream_index < 0:
        raise ValueError("stream_index must be a non-negative integer")
    if isinstance(target_t_ms, bool) or not isinstance(target_t_ms, int) or target_t_ms < 0:
        raise ValueError("target_t_ms must be a non-negative integer")
    tmp_jpg_path.parent.mkdir(parents=True, exist_ok=True)
    target_t_sec = target_t_ms / 1000.0
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "info",
        "-ss",
        f"{target_t_sec:.6f}",
        "-i",
        str(video_path),
        "-map",
        f"0:{stream_index}",
        "-frames:v",
        "1",
        "-q:v",
        "2",
        "-copyts",
        "-vf",
        "showinfo",
        "-map_metadata",
        "-1",
        "-y",
        str(tmp_jpg_path),
    ]

    async def _execute() -> tuple[int, bytes]:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
        except asyncio.TimeoutError as exc:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.communicate()
            tmp_jpg_path.unlink(missing_ok=True)
            raise FrameExtractionError(f"单帧抽帧超时（>{timeout_sec}s）") from exc
        except BaseException:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.communicate()
            tmp_jpg_path.unlink(missing_ok=True)
            raise
        return proc.returncode or 0, stderr

    try:
        if semaphore is not None:
            async with semaphore:
                returncode, stderr = await _execute()
        else:
            returncode, stderr = await _execute()
    except OSError as exc:
        tmp_jpg_path.unlink(missing_ok=True)
        if exc.errno == errno.ENOSPC:
            raise
        raise FrameExtractionError(f"调用 ffmpeg 失败: {exc}") from exc

    stderr_text = stderr.decode("utf-8", errors="replace")
    if returncode != 0:
        tmp_jpg_path.unlink(missing_ok=True)
        if "no space left on device" in stderr_text.lower():
            raise OSError(errno.ENOSPC, "No space left on device")
        raise FrameExtractionError(
            f"ffmpeg 抽帧失败（退出码 {returncode}）: {stderr_text[-300:]}"
        )

    try:
        width, height = await asyncio.to_thread(_measure_jpeg, tmp_jpg_path)
    except Exception:
        tmp_jpg_path.unlink(missing_ok=True)
        raise

    actual_pts_ms = parse_showinfo_pts_ms(stderr_text, stream_start_ms=stream_start_ms)
    return ExtractedFrame(
        tmp_path=tmp_jpg_path,
        width=width,
        height=height,
        actual_pts_ms=actual_pts_ms,
    )


def persist_frame_immutable(tmp_jpg_path: Path, dest_path: Path) -> Path:
    """fsync + chmod 0o444 + atomic same-filesystem os.replace into frames/<task_id>/."""
    try:
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        with tmp_jpg_path.open("r+b") as handle:
            os.fsync(handle.fileno())
        os.chmod(tmp_jpg_path, 0o444)
        os.replace(tmp_jpg_path, dest_path)
    except OSError as exc:
        if exc.errno == errno.ENOSPC:
            tmp_jpg_path.unlink(missing_ok=True)
        raise
    return dest_path
