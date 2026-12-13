"""Strict video root whitelist and symlink/traversal path validation."""

from __future__ import annotations

import errno
import os
import stat
from collections.abc import Iterable, Sequence
from pathlib import Path

VIDEO_EXTENSIONS: frozenset[str] = frozenset({".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v"})


class PathAccessDenied(PermissionError):
    """Raised when a path escapes the configured allowed video roots."""

    error_code = "FORBIDDEN"


def normalize_roots(allowed_roots: Iterable[str | Path]) -> list[str]:
    """Resolve configured root directories via realpath, discarding empty entries."""
    normalized: list[str] = []
    seen: set[str] = set()
    for root in allowed_roots:
        raw = str(root).strip()
        if not raw or "\0" in raw:
            continue
        real_root = os.path.realpath(raw)
        if real_root not in seen:
            seen.add(real_root)
            normalized.append(real_root)
    return normalized


def is_supported_video(path: str | Path) -> bool:
    """Return True if path has a whitelisted video extension (case-insensitive)."""
    return Path(path).suffix.lower() in VIDEO_EXTENSIONS


def _is_within_root(real_path: str, real_root: str) -> bool:
    try:
        return os.path.commonpath([real_path, real_root]) == real_root
    except ValueError:
        return False


def validate_path_in_roots(path: str | Path, allowed_roots: Sequence[str | Path]) -> Path:
    """Resolve symlinks and '..' via realpath and enforce allowed_video_roots."""
    roots = normalize_roots(allowed_roots)
    if not roots:
        raise PathAccessDenied("未配置允许的视频根目录白名单")

    raw = str(path)
    if not raw or "\0" in raw:
        raise PathAccessDenied("路径非法")

    real_path = os.path.realpath(raw)
    if not any(_is_within_root(real_path, root) for root in roots):
        raise PathAccessDenied("路径超出允许的视频根目录白名单")
    return Path(real_path)


def validate_video_file(path: str | Path, allowed_roots: Sequence[str | Path]) -> Path:
    """Validate that a video file resolves inside allowed roots and has a supported extension."""
    real_path = validate_path_in_roots(path, allowed_roots)
    try:
        st = os.stat(real_path)
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise FileNotFoundError(f"视频文件不存在: {path}") from exc
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            raise FileNotFoundError(f"视频文件不存在: {path}") from exc
        raise
    if not stat.S_ISREG(st.st_mode):
        raise FileNotFoundError(f"视频文件不存在: {path}")
    if not is_supported_video(real_path):
        raise ValueError(f"不支持的视频格式: {real_path.name}")
    return real_path


def collect_video_paths(
    inputs: Sequence[str | Path],
    allowed_roots: Sequence[str | Path],
) -> list[Path]:
    """Resolve files and recursively scan whitelisted directories for supported videos.

    Every explicitly provided input must resolve inside allowed_roots (else 403).
    During recursive directory scanning, every discovered file and subdirectory is
    re-verified with realpath so symlinks escaping allowed_roots are never followed
    or returned, and symlink cycles are avoided.
    """
    roots = normalize_roots(allowed_roots)
    if not roots:
        raise PathAccessDenied("未配置允许的视频根目录白名单")

    collected: list[Path] = []
    seen_files: set[str] = set()

    def _within_any(real_candidate: str) -> bool:
        return any(_is_within_root(real_candidate, root) for root in roots)

    def _scan_dir(real_dir: Path, visited_dirs: set[tuple[int, int]]) -> None:
        try:
            st = os.stat(real_dir)
        except OSError:
            return
        key = (st.st_dev, st.st_ino)
        if key in visited_dirs:
            return
        visited_dirs.add(key)

        try:
            entries = sorted(os.scandir(real_dir), key=lambda entry: entry.name)
        except OSError:
            return

        for entry in entries:
            candidate_real = os.path.realpath(entry.path)
            if not _within_any(candidate_real):
                continue
            try:
                cand_st = os.stat(candidate_real)
            except OSError:
                continue
            candidate_path = Path(candidate_real)
            if stat.S_ISDIR(cand_st.st_mode):
                _scan_dir(candidate_path, visited_dirs)
            elif stat.S_ISREG(cand_st.st_mode) and is_supported_video(candidate_path):
                if candidate_real not in seen_files:
                    seen_files.add(candidate_real)
                    collected.append(candidate_path)

    for raw_input in inputs:
        real_input = validate_path_in_roots(raw_input, roots)
        if real_input.is_dir():
            _scan_dir(real_input, set())
        elif real_input.is_file():
            if not is_supported_video(real_input):
                raise ValueError(f"不支持的视频格式: {real_input.name}")
            real_str = str(real_input)
            if real_str not in seen_files:
                seen_files.add(real_str)
                collected.append(real_input)
        else:
            raise FileNotFoundError(f"路径不存在: {raw_input}")

    return collected
