"""Bad-frame local-contrast filter (M5-04) and deterministic 64-bit dHash dedup (M5-05)."""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image, ImageStat

BLANK_FILTER_ANALYSIS_MAX_EDGE = 640
BLANK_FILTER_GRID_SIZE = 8
DEFAULT_BLANK_FILTER_VERSION = "blank-v1"
DEFAULT_DEDUP_VERSION = "dhash64-v1"

BLANK_FILTER_PRESETS: dict[str, dict[str, float]] = {
    "loose": {
        "solid_std_max": 4.0,
        "solid_range_max": 12.0,
        "solid_block_std_max": 5.0,
        "black_mean_max": 10.0,
        "black_std_max": 8.0,
        "white_mean_min": 250.0,
        "white_std_max": 8.0,
    },
    "standard": {
        "solid_std_max": 6.0,
        "solid_range_max": 18.0,
        "solid_block_std_max": 8.0,
        "black_mean_max": 15.0,
        "black_std_max": 12.0,
        "white_mean_min": 245.0,
        "white_std_max": 12.0,
    },
    "strict": {
        "solid_std_max": 9.0,
        "solid_range_max": 24.0,
        "solid_block_std_max": 11.0,
        "black_mean_max": 22.0,
        "black_std_max": 16.0,
        "white_mean_min": 238.0,
        "white_std_max": 16.0,
    },
}

DEDUP_PRESETS: dict[str, int] = {
    "loose": 4,
    "standard": 6,
    "strict": 10,
}

DEDUP_SCOPES: frozenset[str] = frozenset({"TASK", "GLOBAL"})
_HEX_CHARS: frozenset[str] = frozenset("0123456789abcdefABCDEF")


def _require_bool(value: Any, field_name: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{field_name} must be a boolean")
    return value


def _require_finite_float(
    value: Any,
    field_name: str,
    *,
    min_value: float = 0.0,
    max_value: float = 255.0,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a finite number")
    try:
        parsed = float(value)
    except OverflowError as exc:
        raise ValueError(f"{field_name} must be within [{min_value}, {max_value}]") from exc
    if not math.isfinite(parsed) or not (min_value <= parsed <= max_value):
        raise ValueError(f"{field_name} must be within [{min_value}, {max_value}]")
    return parsed


def _require_int_in_range(value: Any, field_name: str, *, min_value: int, max_value: int) -> int:
    if type(value) is not int:
        raise ValueError(f"{field_name} must be an integer")
    if not (min_value <= value <= max_value):
        raise ValueError(f"{field_name} must be within [{min_value}, {max_value}]")
    return value


@dataclass(frozen=True)
class BlankFilterConfig:
    """Thresholds and metadata for bad-frame / solid-frame hard filtering."""

    enabled: bool = True
    preset: str = "standard"
    solid_std_max: float = 6.0
    solid_range_max: float = 18.0
    solid_block_std_max: float = 8.0
    black_mean_max: float = 15.0
    black_std_max: float = 12.0
    white_mean_min: float = 245.0
    white_std_max: float = 12.0
    version: str = DEFAULT_BLANK_FILTER_VERSION

    def __post_init__(self) -> None:
        _require_bool(self.enabled, "enabled")
        if self.preset not in (*BLANK_FILTER_PRESETS.keys(), "custom"):
            raise ValueError(f"Unsupported blank_filter preset: {self.preset}")
        for attr in (
            "solid_std_max",
            "solid_range_max",
            "solid_block_std_max",
            "black_mean_max",
            "black_std_max",
            "white_mean_min",
            "white_std_max",
        ):
            _require_finite_float(getattr(self, attr), attr)
        if self.black_mean_max >= self.white_mean_min:
            raise ValueError("black_mean_max must be strictly less than white_mean_min")
        if not isinstance(self.version, str) or not self.version.strip():
            raise ValueError("version must be a non-empty string")

    @classmethod
    def from_preset(
        cls,
        preset: str = "standard",
        *,
        enabled: bool = True,
        version: str = DEFAULT_BLANK_FILTER_VERSION,
        **overrides: float,
    ) -> "BlankFilterConfig":
        if preset == "custom":
            base = dict(BLANK_FILTER_PRESETS["standard"])
        elif preset in BLANK_FILTER_PRESETS:
            base = dict(BLANK_FILTER_PRESETS[preset])
        else:
            raise ValueError(f"Unsupported blank_filter preset: {preset}")

        valid_keys = set(BLANK_FILTER_PRESETS["standard"].keys())
        unknown = set(overrides.keys()) - valid_keys
        if unknown:
            raise ValueError(f"Unknown blank_filter threshold override(s): {sorted(unknown)}")
        base.update(overrides)
        return cls(
            enabled=enabled,
            preset=preset,
            version=version,
            **base,
        )

    @classmethod
    def from_settings(
        cls,
        raw: Mapping[str, Any] | "BlankFilterConfig" | None = None,
    ) -> "BlankFilterConfig":
        if raw is None:
            return cls()
        if isinstance(raw, cls):
            return raw
        if not isinstance(raw, Mapping):
            raise TypeError("blank_filter settings must be a mapping or BlankFilterConfig")

        allowed_keys = frozenset(
            {"enabled", "preset", "version", *BLANK_FILTER_PRESETS["standard"].keys()}
        )
        unknown = set(raw.keys()) - allowed_keys
        if unknown:
            raise ValueError(f"Unknown blank_filter setting(s): {sorted(unknown)}")

        raw_preset = raw.get("preset", "standard")
        if not isinstance(raw_preset, str):
            raise ValueError("preset must be a string")
        preset = raw_preset
        if preset == "custom":
            base = dict(BLANK_FILTER_PRESETS["standard"])
        elif preset in BLANK_FILTER_PRESETS:
            base = dict(BLANK_FILTER_PRESETS[preset])
        else:
            raise ValueError(f"Unsupported blank_filter preset: {preset}")

        enabled = _require_bool(raw.get("enabled", True), "enabled")
        raw_version = raw.get("version", DEFAULT_BLANK_FILTER_VERSION)
        if not isinstance(raw_version, str) or not raw_version.strip():
            raise ValueError("version must be a non-empty string")
        version = raw_version
        merged: dict[str, float] = {}
        for key, default_val in base.items():
            raw_val = raw.get(key, default_val)
            merged[key] = _require_finite_float(raw_val, key)

        return cls(
            enabled=enabled,
            preset=preset,
            version=version,
            **merged,
        )


@dataclass(frozen=True)
class BlankMetrics:
    """Grayscale global and 8x8 local-contrast statistics computed on <=640px frame."""

    luma_mean: float
    luma_std: float
    p01: int
    p99: int
    luma_range: float
    max_block_std: float


@dataclass(frozen=True)
class BlankFilterResult:
    """Structured result of bad-frame / solid-frame hard filtering."""

    is_blank: bool
    reasons: tuple[str, ...]
    luma_mean: float
    luma_std: float
    luma_range: float
    max_block_std: float
    version: str


def _histogram_percentile(histogram: list[int], percentile: int) -> int:
    total = sum(histogram)
    if total <= 0:
        raise ValueError("empty histogram")
    rank = max(1, math.ceil(total * percentile / 100.0))
    cumulative = 0
    for level, frequency in enumerate(histogram):
        cumulative += frequency
        if cumulative >= rank:
            return level
    return len(histogram) - 1


def _is_high_depth_mode(mode: str) -> bool:
    return mode == "F" or mode == "I" or mode.startswith("I;16")


def _normalize_high_depth_to_gray8(image: Image.Image) -> Image.Image:
    """Scale high-bit-depth integer (I;16*/I) and float (F) images cleanly to 8-bit 'L'."""
    mode = image.mode
    if mode == "F":
        lo, hi = image.getextrema()
        if math.isfinite(lo) and math.isfinite(hi):
            if 0.0 <= lo and hi <= 1.0:
                return image.point(lambda v: v * 255.0 + 0.5).convert("L")
            if hi > lo:
                scale = 255.0 / (hi - lo)
                offset = -lo * scale + 0.5
                return image.point(lambda v: v * scale + offset).convert("L")
            return Image.new("L", image.size, max(0, min(255, round(lo))))

        pixels = list(image.getdata())
        finite = [v for v in pixels if math.isfinite(v)]
        if not finite:
            buf = bytes(255 if (not math.isnan(v) and v > 0.0) else 0 for v in pixels)
            return Image.frombytes("L", image.size, buf)
        f_lo, f_hi = min(finite), max(finite)

        def _map_float_pixel(val: float) -> int:
            if math.isnan(val):
                return 0
            if math.isinf(val):
                return 255 if val > 0.0 else 0
            if 0.0 <= f_lo and f_hi <= 1.0:
                return min(255, max(0, round(val * 255.0)))
            if f_hi > f_lo:
                return min(255, max(0, round((val - f_lo) * 255.0 / (f_hi - f_lo))))
            return max(0, min(255, round(f_lo)))

        return Image.frombytes("L", image.size, bytes(_map_float_pixel(v) for v in pixels))

    if mode in ("I", "I;16", "I;16L", "I;16B"):
        im_i = image if mode == "I" else image.convert("I")
        lo_i, hi_i = im_i.getextrema()
        if 0 <= lo_i and hi_i <= 65535:
            scale = 255.0 / 65535.0
            return im_i.point(lambda v: v * scale + 0.5).convert("L")
        if hi_i > lo_i:
            scale = 255.0 / (hi_i - lo_i)
            offset = -lo_i * scale + 0.5
            return im_i.point(lambda v: v * scale + offset).convert("L")
        return Image.new("L", image.size, 0 if lo_i < 0 else 255)

    # Fallback for I;16N or other I;16* variants where Pillow's convert("I") clamps at 255.
    pixels_i = list(image.getdata())
    lo_i, hi_i = min(pixels_i), max(pixels_i)
    if 0 <= lo_i and hi_i <= 65535:
        scale = 255.0 / 65535.0
        buf = bytes(min(255, max(0, round(v * scale))) for v in pixels_i)
        return Image.frombytes("L", image.size, buf)
    if hi_i > lo_i:
        scale = 255.0 / (hi_i - lo_i)
        buf = bytes(min(255, max(0, round((v - lo_i) * scale))) for v in pixels_i)
        return Image.frombytes("L", image.size, buf)
    return Image.new("L", image.size, 0 if lo_i < 0 else 255)


def _prepare_blank_analysis_gray(
    image: Image.Image,
    *,
    max_edge: int = BLANK_FILTER_ANALYSIS_MAX_EDGE,
) -> Image.Image:
    width, height = image.size
    if width <= 0 or height <= 0:
        raise ValueError("image dimensions must be positive")
    if max_edge <= 0:
        raise ValueError("max_edge must be positive")

    if _is_high_depth_mode(image.mode):
        working = _normalize_high_depth_to_gray8(image)
    else:
        working = image if image.mode in ("RGB", "L") else image.convert("RGB")
    longest = max(width, height)
    if longest > max_edge:
        resized_w = max(1, round(width * max_edge / longest))
        resized_h = max(1, round(height * max_edge / longest))
        working = working.resize((resized_w, resized_h), Image.Resampling.BILINEAR)
    return working if working.mode == "L" else working.convert("L")


def compute_blank_metrics(
    image: Image.Image,
    *,
    max_edge: int = BLANK_FILTER_ANALYSIS_MAX_EDGE,
    grid_size: int = BLANK_FILTER_GRID_SIZE,
) -> BlankMetrics:
    """Resize decoded image to max edge 640px (BILINEAR) and compute global + 8x8 block stats."""
    if grid_size <= 0:
        raise ValueError("grid_size must be positive")
    gray = _prepare_blank_analysis_gray(image, max_edge=max_edge)
    histogram = gray.histogram()
    stats = ImageStat.Stat(histogram)
    p01 = _histogram_percentile(histogram, 1)
    p99 = _histogram_percentile(histogram, 99)
    luma_range = float(p99 - p01)

    cols = min(grid_size, gray.width)
    rows = min(grid_size, gray.height)
    max_block_std = 0.0
    for row in range(rows):
        y0 = row * gray.height // rows
        y1 = (row + 1) * gray.height // rows
        for col in range(cols):
            x0 = col * gray.width // cols
            x1 = (col + 1) * gray.width // cols
            block = gray.crop((x0, y0, x1, y1))
            block_std = float(ImageStat.Stat(block).stddev[0])
            if block_std > max_block_std:
                max_block_std = block_std

    return BlankMetrics(
        luma_mean=float(stats.mean[0]),
        luma_std=float(stats.stddev[0]),
        p01=p01,
        p99=p99,
        luma_range=luma_range,
        max_block_std=max_block_std,
    )


def evaluate_blank_frame(
    image: Image.Image,
    config: BlankFilterConfig | Mapping[str, Any] | None = None,
) -> BlankFilterResult:
    """Evaluate a decoded PIL image against blank-frame thresholds with local-contrast protection.

    A frame is classified as blank (SKIPPED_BLANK) ONLY when:
      1. config.enabled is True, AND
      2. max_block_std <= solid_block_std_max (lacks localized target contrast), AND
      3. at least one of SOLID / BLACK / WHITE global rules triggers.
    """
    resolved = BlankFilterConfig.from_settings(config)
    metrics = compute_blank_metrics(image)

    if not resolved.enabled or metrics.max_block_std > resolved.solid_block_std_max:
        return BlankFilterResult(
            is_blank=False,
            reasons=(),
            luma_mean=metrics.luma_mean,
            luma_std=metrics.luma_std,
            luma_range=metrics.luma_range,
            max_block_std=metrics.max_block_std,
            version=resolved.version,
        )

    reasons: list[str] = []
    if (
        metrics.luma_std <= resolved.solid_std_max
        and metrics.luma_range <= resolved.solid_range_max
    ):
        reasons.append("SOLID")
    if (
        metrics.luma_mean <= resolved.black_mean_max
        and metrics.luma_std <= resolved.black_std_max
    ):
        reasons.append("BLACK")
    if (
        metrics.luma_mean >= resolved.white_mean_min
        and metrics.luma_std <= resolved.white_std_max
    ):
        reasons.append("WHITE")

    return BlankFilterResult(
        is_blank=bool(reasons),
        reasons=tuple(reasons),
        luma_mean=metrics.luma_mean,
        luma_std=metrics.luma_std,
        luma_range=metrics.luma_range,
        max_block_std=metrics.max_block_std,
        version=resolved.version,
    )


def evaluate_blank_file(
    image_path: Path,
    config: BlankFilterConfig | Mapping[str, Any] | None = None,
) -> BlankFilterResult:
    """Open an image file read-only and evaluate it with the bad-frame filter."""
    with Image.open(image_path) as opened:
        opened.load()
        return evaluate_blank_frame(opened, config=config)


def _parse_dhash64_int(value: str) -> int:
    if not isinstance(value, str) or len(value) != 16 or any(ch not in _HEX_CHARS for ch in value):
        raise ValueError(f"dHash must be a 16-character hexadecimal string, got {value!r}")
    return int(value, 16)


def compute_dhash64(image: Image.Image) -> str:
    """Compute a deterministic 64-bit horizontal difference hash (16-char lowercase hex).

    Converts image to grayscale 'L' (scaling 16-bit/float modes cleanly first), resizes
    to 9x8 using LANCZOS resampling, and sets each of the 64 bits (row-major, MSB-first)
    to 1 iff pixel(x, y) < pixel(x + 1, y).
    """
    width, height = image.size
    if width <= 0 or height <= 0:
        raise ValueError("image dimensions must be positive")
    if _is_high_depth_mode(image.mode):
        gray = _normalize_high_depth_to_gray8(image)
    else:
        working = image if image.mode in ("RGB", "L") else image.convert("RGB")
        gray = working if working.mode == "L" else working.convert("L")
    reduced = gray.resize((9, 8), Image.Resampling.LANCZOS)
    pixels = list(reduced.getdata())

    bits = 0
    for row_idx in range(8):
        offset = row_idx * 9
        for col_idx in range(8):
            bit = 1 if pixels[offset + col_idx] < pixels[offset + col_idx + 1] else 0
            bits = (bits << 1) | bit
    return f"{bits:016x}"


def compute_dhash64_file(image_path: Path) -> str:
    """Open an image file read-only and compute its deterministic 64-bit dHash."""
    with Image.open(image_path) as opened:
        opened.load()
        return compute_dhash64(opened)


def hamming_distance(h1: str, h2: str) -> int:
    """Compute exact 64-bit Hamming distance between two 16-char hex dHash strings."""
    int1 = _parse_dhash64_int(h1)
    int2 = _parse_dhash64_int(h2)
    return (int1 ^ int2).bit_count()


@dataclass(frozen=True)
class DedupConfig:
    """Configuration for deterministic 64-bit dHash frame deduplication."""

    enabled: bool = True
    scope: str = "TASK"
    preset: str = "standard"
    max_hamming: int = 6
    version: str = DEFAULT_DEDUP_VERSION

    def __post_init__(self) -> None:
        _require_bool(self.enabled, "enabled")
        if self.scope not in DEDUP_SCOPES:
            raise ValueError(f"Unsupported dedup scope: {self.scope}")
        if self.preset not in (*DEDUP_PRESETS.keys(), "custom"):
            raise ValueError(f"Unsupported dedup preset: {self.preset}")
        _require_int_in_range(self.max_hamming, "max_hamming", min_value=0, max_value=64)
        if not isinstance(self.version, str) or not self.version.strip():
            raise ValueError("version must be a non-empty string")

    @classmethod
    def from_preset(
        cls,
        preset: str = "standard",
        *,
        enabled: bool = True,
        scope: str = "TASK",
        max_hamming: int | None = None,
        version: str = DEFAULT_DEDUP_VERSION,
    ) -> "DedupConfig":
        if preset == "custom":
            default_hamming = DEDUP_PRESETS["standard"]
        elif preset in DEDUP_PRESETS:
            default_hamming = DEDUP_PRESETS[preset]
        else:
            raise ValueError(f"Unsupported dedup preset: {preset}")
        resolved_hamming = default_hamming if max_hamming is None else max_hamming
        return cls(
            enabled=enabled,
            scope=scope,
            preset=preset,
            max_hamming=resolved_hamming,
            version=version,
        )

    @classmethod
    def from_settings(
        cls,
        raw: Mapping[str, Any] | "DedupConfig" | None = None,
    ) -> "DedupConfig":
        if raw is None:
            return cls()
        if isinstance(raw, cls):
            return raw
        if not isinstance(raw, Mapping):
            raise TypeError("dedup settings must be a mapping or DedupConfig")

        allowed_keys = frozenset({"enabled", "scope", "preset", "max_hamming", "version"})
        unknown = set(raw.keys()) - allowed_keys
        if unknown:
            raise ValueError(f"Unknown dedup setting(s): {sorted(unknown)}")

        raw_preset = raw.get("preset", "standard")
        if not isinstance(raw_preset, str):
            raise ValueError("preset must be a string")
        preset = raw_preset
        if preset == "custom":
            default_hamming = DEDUP_PRESETS["standard"]
        elif preset in DEDUP_PRESETS:
            default_hamming = DEDUP_PRESETS[preset]
        else:
            raise ValueError(f"Unsupported dedup preset: {preset}")

        enabled = _require_bool(raw.get("enabled", True), "enabled")
        raw_scope = raw.get("scope", "TASK")
        if not isinstance(raw_scope, str):
            raise ValueError("scope must be a string")
        scope = raw_scope
        max_hamming = _require_int_in_range(
            raw.get("max_hamming", default_hamming),
            "max_hamming",
            min_value=0,
            max_value=64,
        )
        raw_version = raw.get("version", DEFAULT_DEDUP_VERSION)
        if not isinstance(raw_version, str) or not raw_version.strip():
            raise ValueError("version must be a non-empty string")
        version = raw_version
        return cls(
            enabled=enabled,
            scope=scope,
            preset=preset,
            max_hamming=max_hamming,
            version=version,
        )


@dataclass(frozen=True)
class DedupMatch:
    """Matched retained frame for a duplicate candidate."""

    duplicate_of: int
    duplicate_of_file_name: str
    distance: int
    version: str


@dataclass(frozen=True)
class _IndexedFrame:
    frame_id: int
    file_name: str
    dhash: str
    hash_int: int
    insertion_order: int


class DHashDedupIndex:
    """Deterministic 64-bit dHash index with exact 8-byte pigeonhole bucketing for max_hamming<=7.

    For max_hamming <= 7:
      Any two 64-bit hashes with Hamming distance <= 7 MUST agree on at least one of
      their 8 disjoint 8-bit bytes (pigeonhole principle), guaranteeing zero false negatives.
    For max_hamming >= 8:
      Performs an exact linear scan over all indexed retained frames.

    Tie-breaking when multiple retained frames match:
      1. Smallest Hamming distance,
      2. Earliest frame_id ASC (and earliest insertion order if frame_id ties).
    """

    def __init__(
        self,
        max_hamming: int | None = None,
        version: str = DEFAULT_DEDUP_VERSION,
        *,
        preset: str | None = None,
    ) -> None:
        if max_hamming is None:
            if preset is None:
                resolved_hamming = DEDUP_PRESETS["standard"]
            elif preset == "custom":
                resolved_hamming = DEDUP_PRESETS["standard"]
            elif preset in DEDUP_PRESETS:
                resolved_hamming = DEDUP_PRESETS[preset]
            else:
                raise ValueError(f"Unsupported dedup preset: {preset}")
        else:
            resolved_hamming = _require_int_in_range(
                max_hamming, "max_hamming", min_value=0, max_value=64
            )
        if not isinstance(version, str) or not version.strip():
            raise ValueError("version must be a non-empty string")

        self.max_hamming: int = resolved_hamming
        self.version: str = version
        self._entries: list[_IndexedFrame] = []
        self._use_buckets: bool = self.max_hamming <= 7
        self._buckets: tuple[dict[int, list[int]], ...] = tuple({} for _ in range(8))

    @property
    def uses_pigeonhole_index(self) -> bool:
        """True when exact 8-byte pigeonhole bucketing is active (max_hamming <= 7)."""
        return self._use_buckets

    def __len__(self) -> int:
        return len(self._entries)

    @classmethod
    def from_config(
        cls,
        config: DedupConfig | Mapping[str, Any] | None = None,
    ) -> "DHashDedupIndex":
        resolved = DedupConfig.from_settings(config)
        return cls(max_hamming=resolved.max_hamming, version=resolved.version)

    @classmethod
    def from_database(
        cls,
        conn: sqlite3.Connection,
        *,
        scope: str = "TASK",
        task_id: str | None = None,
        max_hamming: int = 6,
        version: str = DEFAULT_DEDUP_VERSION,
        exclude_frame_id: int | None = None,
    ) -> "DHashDedupIndex":
        """Load retained frames from SQLite in deterministic frame_id ASC order."""
        if scope not in DEDUP_SCOPES:
            raise ValueError(f"Unsupported dedup scope: {scope}")
        if scope == "TASK" and not task_id:
            raise ValueError("task_id is required when dedup scope is 'TASK'")

        index = cls(max_hamming=max_hamming, version=version)
        if scope == "TASK":
            rows = conn.execute(
                """
                SELECT frame_id, file_name, dhash
                FROM frames
                WHERE task_id = ?
                  AND preprocess_status = 'RETAINED'
                  AND deleted_by_user = 0
                  AND dhash IS NOT NULL
                ORDER BY frame_id ASC
                """,
                (task_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT frame_id, file_name, dhash
                FROM frames
                WHERE preprocess_status = 'RETAINED'
                  AND deleted_by_user = 0
                  AND dhash IS NOT NULL
                ORDER BY frame_id ASC
                """
            ).fetchall()

        for row in rows:
            frame_id = int(row["frame_id"])
            if exclude_frame_id is not None and frame_id == exclude_frame_id:
                continue
            index.add(frame_id, str(row["file_name"]), str(row["dhash"]))
        return index

    def add(self, frame_id: int, file_name: str, dhash: str) -> None:
        """Index one retained frame."""
        if type(frame_id) is not int:
            raise ValueError("frame_id must be an integer")
        if not isinstance(file_name, str) or not file_name:
            raise ValueError("file_name must be a non-empty string")
        hash_int = _parse_dhash64_int(dhash)
        normalized_hex = f"{hash_int:016x}"
        entry_idx = len(self._entries)
        self._entries.append(
            _IndexedFrame(
                frame_id=frame_id,
                file_name=file_name,
                dhash=normalized_hex,
                hash_int=hash_int,
                insertion_order=entry_idx,
            )
        )
        if self._use_buckets:
            for band in range(8):
                byte_val = (hash_int >> (band * 8)) & 0xFF
                self._buckets[band].setdefault(byte_val, []).append(entry_idx)

    def find_match(self, dhash: str) -> DedupMatch | None:
        """Find the best retained frame within max_hamming, or None if unique."""
        query_int = _parse_dhash64_int(dhash)
        if not self._entries:
            return None

        best_entry: _IndexedFrame | None = None
        best_key: tuple[int, int, int] | None = None

        if self._use_buckets:
            candidate_indices: set[int] = set()
            for band in range(8):
                byte_val = (query_int >> (band * 8)) & 0xFF
                bucket = self._buckets[band].get(byte_val)
                if bucket:
                    candidate_indices.update(bucket)
            candidates = (self._entries[idx] for idx in candidate_indices)
        else:
            candidates = iter(self._entries)

        max_h = self.max_hamming
        for entry in candidates:
            dist = (query_int ^ entry.hash_int).bit_count()
            if dist <= max_h:
                rank_key = (dist, entry.frame_id, entry.insertion_order)
                if best_key is None or rank_key < best_key:
                    best_key = rank_key
                    best_entry = entry

        if best_entry is None or best_key is None:
            return None
        return DedupMatch(
            duplicate_of=best_entry.frame_id,
            duplicate_of_file_name=best_entry.file_name,
            distance=best_key[0],
            version=self.version,
        )

    def check_and_add(self, frame_id: int, file_name: str, dhash: str) -> DedupMatch | None:
        """Check against retained frames; add to index ONLY when no duplicate match exists."""
        match = self.find_match(dhash)
        if match is not None:
            return match
        self.add(frame_id, file_name, dhash)
        return None


__all__ = [
    "BLANK_FILTER_ANALYSIS_MAX_EDGE",
    "BLANK_FILTER_GRID_SIZE",
    "BLANK_FILTER_PRESETS",
    "DEDUP_PRESETS",
    "DEDUP_SCOPES",
    "DEFAULT_BLANK_FILTER_VERSION",
    "DEFAULT_DEDUP_VERSION",
    "BlankFilterConfig",
    "BlankFilterResult",
    "BlankMetrics",
    "DHashDedupIndex",
    "DedupConfig",
    "DedupMatch",
    "compute_blank_metrics",
    "compute_dhash64",
    "compute_dhash64_file",
    "evaluate_blank_file",
    "evaluate_blank_frame",
    "hamming_distance",
]
