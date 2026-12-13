"""Tile-local coordinate clipping, anti-hallucination guardrails, and batch judgments."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from typing import Any

from frame_labeler.inference.parsers.base import RawDetection
from frame_labeler.media.tiling import (
    GRID_COUNTS as GRID_COUNTS,
)
from frame_labeler.media.tiling import (
    TILE_EDGE_TOLERANCE_PX,
    TileSpec,
    build_tiles,
    map_box_local_clip_then_offset,
)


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
    return [
        TileRegion(
            tile_index=spec.tile_index,
            left=spec.x0,
            top=spec.y0,
            width=spec.width,
            height=spec.height,
            is_grid=spec.is_grid,
        )
        for spec in build_tiles(frame_width, frame_height, tile_mode, tile_overlap)
    ]


def _at_least(value: float, threshold: float) -> bool:
    return value >= threshold or math.isclose(value, threshold, rel_tol=1e-12)


def map_and_clip_box(
    raw_bbox: tuple[object, object, object, object],
    *,
    tile: TileRegion | TileSpec,
    sent_size: tuple[int, int],
    frame_size: tuple[int, int],
    coord_space: str = "normalized",
) -> tuple[tuple[float, float, float, float], tuple[float, float, float, float]] | None:
    """Validate and clip box to tile-local [0, tw] x [0, th] BEFORE adding tile offset.

    Returns ((local_x1, local_y1, local_x2, local_y2), (x, y, w, h)) in landed JPEG pixels,
    or None if coordinates are invalid, non-finite, severely out-of-range, or degenerate.
    """
    mapped = map_box_local_clip_then_offset(
        raw_bbox,
        tile=tile,
        sent_size=sent_size,
        frame_size=frame_size,
        coord_space=coord_space,
        edge_tolerance_px=TILE_EDGE_TOLERANCE_PX,
    )
    if mapped is None:
        return None
    return mapped.local_xyxy, mapped.global_xywh


def evaluate_detection(
    raw: RawDetection,
    *,
    name_to_target_id: Mapping[str, str],
    tile: TileRegion | TileSpec,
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

    mapped = map_box_local_clip_then_offset(
        raw.bbox,
        tile=tile,
        sent_size=sent_size,
        frame_size=frame_size,
        coord_space=config.coord_space,
        edge_tolerance_px=TILE_EDGE_TOLERANCE_PX,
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

    gx, gy, bw, bh = mapped.global_xywh
    frame_w, frame_h = frame_size
    touches_edge = mapped.touches_tile_edge

    filtered_reason: str | None = None
    if (
        config.max_box_coverage > 0
        and _at_least(bw, frame_w * config.max_box_coverage)
        and _at_least(bh, frame_h * config.max_box_coverage)
    ):
        filtered_reason = "FULL_IMAGE_BOX"
    elif (
        tile.is_grid
        and config.full_tile_coverage > 0
        and _at_least(bw, tile.width * config.full_tile_coverage)
        and _at_least(bh, tile.height * config.full_tile_coverage)
    ):
        filtered_reason = "FULL_TILE_BOX"
    elif config.min_box_px > 0 and (
        not _at_least(bw, config.min_box_px) or not _at_least(bh, config.min_box_px)
    ):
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
    tile: TileRegion | TileSpec,
    sent_size: tuple[int, int],
    frame_size: tuple[int, int],
    config: GuardrailConfig,
    answered_targets: AbstractSet[str] | None = None,
) -> tuple[list[EvaluatedDetection], list[ViewJudgment]]:
    """Evaluate all detections in a finished batch and produce strict 3-state judgments.

    CRITICAL: A target with 0 valid boxes and >= 1 filtered box MUST be judged as
    UNJUDGED with reason 'FILTERED_ONLY:<sorted_reasons>' — NEVER NEGATIVE.
    When ``answered_targets`` is provided, targets absent from it are judged as
    UNJUDGED with reason 'OMITTED_TARGET' rather than NEGATIVE.
    """
    name_to_target_id: dict[str, str] = {}
    ordered_targets: list[tuple[str, str]] = []
    for target in batch_targets:
        tid = str(target["target_id"])
        name = str(target["name"])
        name_to_target_id[name] = tid
        ordered_targets.append((tid, name))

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
    for target_id, name in ordered_targets:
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
        elif answered_targets is not None and name not in answered_targets:
            judgments.append(
                ViewJudgment(
                    target_id=target_id,
                    status="UNJUDGED",
                    reason="OMITTED_TARGET",
                )
            )
        else:
            judgments.append(ViewJudgment(target_id=target_id, status="NEGATIVE", reason=None))

    return evaluated, judgments
