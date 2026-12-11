"""Tile-local coordinate clipping, anti-hallucination guardrails, and batch judgments."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from frame_labeler.inference.parsers.base import RawDetection

GRID_COUNTS: dict[str, int] = {"FULL": 1, "GRID_2X2": 2, "GRID_3X3": 3}
TILE_EDGE_TOLERANCE_PX = 2.0


@dataclass(frozen=True)
class TileRegion:
    tile_index: int
    left: int
    top: int
    width: int
    height: int
    is_grid: bool

    @property
    def crop_box(self) -> tuple[int, int, int, int]:
        return (self.left, self.top, self.left + self.width, self.top + self.height)


@dataclass(frozen=True)
class GuardrailConfig:
    min_box_px: float = 8.0
    max_box_coverage: float = 0.95
    full_tile_coverage: float = 0.95
    coord_space: str = "normalized"


@dataclass(frozen=True)
class EvaluatedDetection:
    target_id: str
    x: float
    y: float
    w: float
    h: float
    confidence: float | None
    touches_tile_edge: bool
    filtered_reason: str | None


@dataclass(frozen=True)
class ViewJudgment:
    target_id: str
    status: str
    reason: str | None = None


def build_tile_regions(
    frame_width: int,
    frame_height: int,
    tile_mode: str = "FULL",
    tile_overlap: float = 0.15,
) -> list[TileRegion]:
    """Compute deterministic FULL / GRID_2X2 / GRID_3X3 tile regions in landed JPEG coordinates."""
    if frame_width <= 0 or frame_height <= 0:
        raise ValueError("frame dimensions must be positive")
    if tile_mode not in GRID_COUNTS:
        raise ValueError(f"Unsupported tile_mode: {tile_mode}")
    if not (0.0 <= tile_overlap <= 0.4):
        raise ValueError("tile_overlap must be within [0.0, 0.4]")

    cols = GRID_COUNTS[tile_mode]
    if cols == 1:
        return [TileRegion(0, 0, 0, frame_width, frame_height, False)]

    denom = cols - (cols - 1) * tile_overlap
    tile_w = min(frame_width, math.ceil(frame_width / denom))
    tile_h = min(frame_height, math.ceil(frame_height / denom))
    stride_x = (frame_width - tile_w) / (cols - 1)
    stride_y = (frame_height - tile_h) / (cols - 1)

    regions: list[TileRegion] = []
    for row in range(cols):
        top = min(frame_height - tile_h, max(0, round(row * stride_y)))
        for col in range(cols):
            left = min(frame_width - tile_w, max(0, round(col * stride_x)))
            regions.append(
                TileRegion(
                    tile_index=row * cols + col,
                    left=left,
                    top=top,
                    width=tile_w,
                    height=tile_h,
                    is_grid=True,
                )
            )
    return regions


def _at_least(value: float, threshold: float) -> bool:
    return value >= threshold or math.isclose(value, threshold, rel_tol=1e-12)


def map_and_clip_box(
    raw_bbox: tuple[object, object, object, object],
    *,
    tile: TileRegion,
    sent_size: tuple[int, int],
    frame_size: tuple[int, int],
    coord_space: str = "normalized",
) -> tuple[tuple[float, float, float, float], tuple[float, float, float, float]] | None:
    """Validate and clip box to tile-local [0, tw] x [0, th] BEFORE adding tile offset.

    Returns ((local_x1, local_y1, local_x2, local_y2), (x, y, w, h)) in landed JPEG pixels,
    or None if coordinates are invalid, non-finite, severely out-of-range, or degenerate.
    """
    if len(raw_bbox) != 4:
        return None

    sent_w, sent_h = (1000.0, 1000.0) if coord_space == "normalized" else (
        float(sent_size[0]),
        float(sent_size[1]),
    )
    if sent_w <= 0 or sent_h <= 0:
        return None

    axis_extents = (sent_w, sent_h, sent_w, sent_h)
    tile_extents = (float(tile.width), float(tile.height), float(tile.width), float(tile.height))

    local_coords: list[float] = []
    for value, axis_extent, tile_extent in zip(raw_bbox, axis_extents, tile_extents):
        if type(value) not in (int, float):
            return None
        num = float(value)
        if not math.isfinite(num):
            return None
        # Reject severe overflow beyond 5% tolerance ([-50, 1050] in normalized space).
        if not (-0.05 * axis_extent <= num <= 1.05 * axis_extent):
            return None
        clipped_sent = min(max(num, 0.0), axis_extent)
        local_val = clipped_sent * tile_extent / axis_extent
        local_coords.append(min(max(local_val, 0.0), tile_extent))

    lx1, ly1, lx2, ly2 = local_coords
    if lx2 <= lx1 or ly2 <= ly1:
        return None

    frame_w, frame_h = float(frame_size[0]), float(frame_size[1])
    gx1 = min(max(lx1 + tile.left, 0.0), frame_w)
    gy1 = min(max(ly1 + tile.top, 0.0), frame_h)
    gx2 = min(max(lx2 + tile.left, 0.0), frame_w)
    gy2 = min(max(ly2 + tile.top, 0.0), frame_h)

    bw = gx2 - gx1
    bh = gy2 - gy1
    if bw <= 0.0 or bh <= 0.0:
        return None

    return (lx1, ly1, lx2, ly2), (gx1, gy1, bw, bh)


def evaluate_detection(
    raw: RawDetection,
    *,
    name_to_target_id: Mapping[str, str],
    tile: TileRegion,
    sent_size: tuple[int, int],
    frame_size: tuple[int, int],
    config: GuardrailConfig,
) -> EvaluatedDetection:
    """Apply sequential guardrails to one parsed detection record."""
    target_id = name_to_target_id.get(raw.target_name)
    if target_id is None:
        return EvaluatedDetection(
            target_id=raw.target_name,
            x=0.0,
            y=0.0,
            w=0.0,
            h=0.0,
            confidence=raw.confidence,
            touches_tile_edge=False,
            filtered_reason="UNKNOWN_TARGET",
        )

    mapped = map_and_clip_box(
        raw.bbox,
        tile=tile,
        sent_size=sent_size,
        frame_size=frame_size,
        coord_space=config.coord_space,
    )
    if mapped is None:
        return EvaluatedDetection(
            target_id=target_id,
            x=0.0,
            y=0.0,
            w=0.0,
            h=0.0,
            confidence=raw.confidence,
            touches_tile_edge=False,
            filtered_reason="INVALID_COORDS",
        )

    (lx1, ly1, lx2, ly2), (gx, gy, bw, bh) = mapped
    frame_w, frame_h = frame_size
    touches_edge = tile.is_grid and (
        (tile.left > 0 and lx1 <= TILE_EDGE_TOLERANCE_PX)
        or (tile.top > 0 and ly1 <= TILE_EDGE_TOLERANCE_PX)
        or (tile.left + tile.width < frame_w and tile.width - lx2 <= TILE_EDGE_TOLERANCE_PX)
        or (tile.top + tile.height < frame_h and tile.height - ly2 <= TILE_EDGE_TOLERANCE_PX)
    )

    filtered_reason: str | None = None
    if _at_least(bw, frame_w * config.max_box_coverage) and _at_least(
        bh, frame_h * config.max_box_coverage
    ):
        filtered_reason = "FULL_IMAGE_BOX"
    elif (
        tile.is_grid
        and config.full_tile_coverage > 0
        and _at_least(bw, tile.width * config.full_tile_coverage)
        and _at_least(bh, tile.height * config.full_tile_coverage)
    ):
        filtered_reason = "FULL_TILE_BOX"
    elif not _at_least(bw, config.min_box_px) or not _at_least(bh, config.min_box_px):
        filtered_reason = "TOO_SMALL"

    return EvaluatedDetection(
        target_id=target_id,
        x=gx,
        y=gy,
        w=bw,
        h=bh,
        confidence=raw.confidence,
        touches_tile_edge=touches_edge,
        filtered_reason=filtered_reason,
    )


def evaluate_detection_batch(
    raw_detections: Sequence[RawDetection],
    *,
    batch_targets: Sequence[Mapping[str, Any]],
    tile: TileRegion,
    sent_size: tuple[int, int],
    frame_size: tuple[int, int],
    config: GuardrailConfig,
) -> tuple[list[EvaluatedDetection], list[ViewJudgment]]:
    """Evaluate all detections in a finished batch and produce strict 3-state judgments.

    CRITICAL: A target with 0 valid boxes and >= 1 filtered box MUST be judged as
    UNJUDGED with reason 'FILTERED_ONLY:<sorted_reasons>' — NEVER NEGATIVE.
    """
    name_to_target_id: dict[str, str] = {}
    ordered_target_ids: list[str] = []
    for target in batch_targets:
        tid = str(target["target_id"])
        name = str(target["name"])
        name_to_target_id[name] = tid
        ordered_target_ids.append(tid)

    evaluated = [
        evaluate_detection(
            raw,
            name_to_target_id=name_to_target_id,
            tile=tile,
            sent_size=sent_size,
            frame_size=frame_size,
            config=config,
        )
        for raw in raw_detections
    ]

    has_unknown_target = any(det.filtered_reason == "UNKNOWN_TARGET" for det in evaluated)

    judgments: list[ViewJudgment] = []
    for target_id in ordered_target_ids:
        target_dets = [
            det
            for det in evaluated
            if det.filtered_reason != "UNKNOWN_TARGET" and det.target_id == target_id
        ]
        has_valid = any(det.filtered_reason is None for det in target_dets)
        filtered_reasons = sorted(
            {det.filtered_reason for det in target_dets if det.filtered_reason is not None}
        )
        if has_valid:
            reason = "HAS_FILTERED_EXTRA" if filtered_reasons else None
            judgments.append(ViewJudgment(target_id=target_id, status="POSITIVE", reason=reason))
        elif filtered_reasons:
            judgments.append(
                ViewJudgment(
                    target_id=target_id,
                    status="UNJUDGED",
                    reason="FILTERED_ONLY:" + ",".join(filtered_reasons),
                )
            )
        elif has_unknown_target:
            judgments.append(
                ViewJudgment(
                    target_id=target_id,
                    status="UNJUDGED",
                    reason="UNKNOWN_TARGET",
                )
            )
        else:
            judgments.append(ViewJudgment(target_id=target_id, status="NEGATIVE", reason=None))

    return evaluated, judgments
