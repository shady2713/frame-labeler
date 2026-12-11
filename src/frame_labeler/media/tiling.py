"""Deterministic tiling grids, tile-local coordinate clipping, and cross-tile NMS (M6-03/04)."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from PIL import Image

GRID_COUNTS: dict[str, int] = {"FULL": 1, "GRID_2X2": 2, "GRID_3X3": 3}
TILE_EDGE_TOLERANCE_PX: float = 2.0
NORMALIZED_AXIS_EXTENT: float = 1000.0
OUT_OF_BOUNDS_TOLERANCE_RATIO: float = 0.05


@dataclass(frozen=True)
class TileSpec:
    """Deterministic tile specification in landed upright JPEG pixel coordinates."""

    tile_index: int
    row: int
    col: int
    x0: int
    y0: int
    width: int
    height: int
    frame_width: int
    frame_height: int
    is_grid: bool

    @property
    def x1(self) -> int:
        return self.x0 + self.width

    @property
    def y1(self) -> int:
        return self.y0 + self.height

    @property
    def left(self) -> int:
        return self.x0

    @property
    def top(self) -> int:
        return self.y0

    @property
    def crop_box(self) -> tuple[int, int, int, int]:
        return (self.x0, self.y0, self.x0 + self.width, self.y0 + self.height)

    @property
    def extent(self) -> tuple[int, int, int, int]:
        return self.crop_box


@dataclass(frozen=True)
class MappedBox:
    """Validated box mapped from tile-local coordinates into landed JPEG coordinates."""

    local_x1: float
    local_y1: float
    local_x2: float
    local_y2: float
    x: float
    y: float
    w: float
    h: float
    touches_tile_edge: bool

    @property
    def local_xyxy(self) -> tuple[float, float, float, float]:
        return (self.local_x1, self.local_y1, self.local_x2, self.local_y2)

    @property
    def global_xywh(self) -> tuple[float, float, float, float]:
        return (self.x, self.y, self.w, self.h)

    @property
    def global_xyxy(self) -> tuple[float, float, float, float]:
        return (self.x, self.y, self.x + self.w, self.y + self.h)


@dataclass(frozen=True)
class NMSBox:
    """Detection box input for active-set cross-tile NMS."""

    detection_id: int
    target_id: str
    tile_index: int
    x: float
    y: float
    w: float
    h: float
    confidence: float | None = None
    touches_tile_edge: bool | int = False
    actual_model: str | None = None
    actual_parser_profile: str | None = None
    max_image_edge: int | None = None
    filtered_reason: str | None = None


def build_tiles(
    width: int,
    height: int,
    tile_mode: str = "FULL",
    overlap: float = 0.15,
) -> list[TileSpec]:
    """Compute FULL / GRID_2X2 / GRID_3X3 tile specifications per TECHNICAL_DESIGN.md 4.3.1."""
    if type(width) is not int or type(height) is not int or width <= 0 or height <= 0:
        raise ValueError("frame dimensions must be positive integers")
    if tile_mode not in GRID_COUNTS:
        raise ValueError(f"Unsupported tile_mode: {tile_mode}")
    if isinstance(overlap, bool) or not isinstance(overlap, (int, float)):
        raise ValueError("overlap must be a finite float within [0.0, 0.4]")
    try:
        overlap_f = float(overlap)
    except OverflowError as exc:
        raise ValueError("overlap must be within [0.0, 0.4]") from exc
    if not math.isfinite(overlap_f) or not (0.0 <= overlap_f <= 0.4):
        raise ValueError("overlap must be within [0.0, 0.4]")

    cols = GRID_COUNTS[tile_mode]
    if cols == 1:
        return [
            TileSpec(
                tile_index=0,
                row=0,
                col=0,
                x0=0,
                y0=0,
                width=width,
                height=height,
                frame_width=width,
                frame_height=height,
                is_grid=False,
            )
        ]

    denom = cols - (cols - 1) * overlap_f
    tile_w = min(width, math.ceil(width / denom))
    tile_h = min(height, math.ceil(height / denom))
    stride_x = (width - tile_w) / (cols - 1)
    stride_y = (height - tile_h) / (cols - 1)

    tiles: list[TileSpec] = []
    for row in range(cols):
        y0 = min(height - tile_h, max(0, round(row * stride_y)))
        for col in range(cols):
            x0 = min(width - tile_w, max(0, round(col * stride_x)))
            tiles.append(
                TileSpec(
                    tile_index=row * cols + col,
                    row=row,
                    col=col,
                    x0=x0,
                    y0=y0,
                    width=tile_w,
                    height=tile_h,
                    frame_width=width,
                    frame_height=height,
                    is_grid=True,
                )
            )
    return tiles


def _tile_origin_and_size(tile: Any) -> tuple[int, int, int, int, bool]:
    x0 = int(tile.x0 if hasattr(tile, "x0") else tile.left)
    y0 = int(tile.y0 if hasattr(tile, "y0") else tile.top)
    tw = int(tile.width)
    th = int(tile.height)
    is_grid = bool(tile.is_grid)
    return x0, y0, tw, th, is_grid


def crop_tile(image: Image.Image, tile: TileSpec | Any) -> Image.Image:
    """Crop the exact tile region from a landed upright image."""
    x0, y0, tw, th, _ = _tile_origin_and_size(tile)
    x1 = x0 + tw
    y1 = y0 + th
    if x0 < 0 or y0 < 0 or tw <= 0 or th <= 0 or x1 > image.width or y1 > image.height:
        raise ValueError(
            f"Tile crop box ({x0}, {y0}, {x1}, {y1}) exceeds image bounds {image.size}"
        )
    return image.crop((x0, y0, x1, y1))


def prepare_view_image(
    image: Image.Image,
    tile: TileSpec | Any,
    max_image_edge: int = 0,
) -> tuple[Image.Image, int, int]:
    """Crop a tile view and optionally downscale to max_image_edge preserving aspect ratio.

    Returns (sent_image, sent_w, sent_h). Never upscales when max(tw, th) <= max_image_edge.
    """
    if type(max_image_edge) is not int or max_image_edge < 0:
        raise ValueError("max_image_edge must be a non-negative integer")

    cropped = crop_tile(image, tile)
    width, height = cropped.size
    longest = max(width, height)
    if max_image_edge > 0 and longest > max_image_edge:
        sent_w = max(1, round(width * max_image_edge / longest))
        sent_h = max(1, round(height * max_image_edge / longest))
        sent_image = cropped.resize((sent_w, sent_h), Image.Resampling.BILINEAR)
        return sent_image, sent_image.width, sent_image.height
    return cropped, width, height


def is_touching_internal_tile_edge(
    local_x1: float,
    local_y1: float,
    local_x2: float,
    local_y2: float,
    *,
    tile: TileSpec | Any,
    frame_size: tuple[int, int],
    edge_tolerance_px: float = TILE_EDGE_TOLERANCE_PX,
) -> bool:
    """Return True iff is_grid and box lies within tolerance of an INTERNAL tile seam edge.

    Boxes flush against the outer frame border (x=0, y=0, x=W, y=H) are NOT seam-truncated.
    """
    x0, y0, tw, th, is_grid = _tile_origin_and_size(tile)
    if not is_grid:
        return False
    frame_w, frame_h = frame_size
    return (
        (x0 > 0 and local_x1 <= edge_tolerance_px)
        or (y0 > 0 and local_y1 <= edge_tolerance_px)
        or (x0 + tw < frame_w and (tw - local_x2) <= edge_tolerance_px)
        or (y0 + th < frame_h and (th - local_y2) <= edge_tolerance_px)
    )


def map_box_local_clip_then_offset(
    raw_bbox: Sequence[object],
    *,
    tile: TileSpec | Any,
    sent_size: tuple[int, int] | None = None,
    frame_size: tuple[int, int] | None = None,
    coord_space: str = "normalized",
    edge_tolerance_px: float = TILE_EDGE_TOLERANCE_PX,
) -> MappedBox | None:
    """Validate and clip box to tile-local [0, tw] x [0, th] BEFORE adding tile offset (tx0, ty0).

    - Normalized mode ('normalized'): axis extent is [0, 1000]; rejects < -50 or > 1050.
    - Pixel mode ('pixels'): axis extent is [0, sent_w] x [0, sent_h]; rejects > 5% outside.
    - Clips to tile-local [0, tw] x [0, th] FIRST and verifies local x2 > x1 and y2 > y1,
      guaranteeing a model prediction can never spill into an unseen adjacent tile.
    - Then adds (tx0, ty0), clamps to landed JPEG [0, W] x [0, H], and computes touches_tile_edge.
    """
    if coord_space not in ("normalized", "pixels"):
        raise ValueError(f"Unsupported coord_space: {coord_space}")
    if len(raw_bbox) != 4:
        return None

    x0, y0, tw, th, _ = _tile_origin_and_size(tile)
    if tw <= 0 or th <= 0:
        return None

    if frame_size is None:
        if hasattr(tile, "frame_width") and hasattr(tile, "frame_height"):
            frame_w_int = int(tile.frame_width)
            frame_h_int = int(tile.frame_height)
        else:
            raise ValueError("frame_size is required when tile does not define frame dimensions")
    else:
        frame_w_int, frame_h_int = int(frame_size[0]), int(frame_size[1])
    if frame_w_int <= 0 or frame_h_int <= 0:
        return None

    if coord_space == "normalized":
        axis_w = NORMALIZED_AXIS_EXTENT
        axis_h = NORMALIZED_AXIS_EXTENT
    else:
        if sent_size is None:
            sent_w, sent_h = tw, th
        else:
            sent_w, sent_h = int(sent_size[0]), int(sent_size[1])
        if sent_w <= 0 or sent_h <= 0:
            return None
        axis_w = float(sent_w)
        axis_h = float(sent_h)

    axis_extents = (axis_w, axis_h, axis_w, axis_h)
    tile_extents = (float(tw), float(th), float(tw), float(th))

    local_coords: list[float] = []
    for raw_val, axis_extent, tile_extent in zip(raw_bbox, axis_extents, tile_extents):
        if type(raw_val) not in (int, float):
            return None
        try:
            num = float(raw_val)
        except OverflowError:
            return None
        if not math.isfinite(num):
            return None
        margin = OUT_OF_BOUNDS_TOLERANCE_RATIO * axis_extent
        if num < -margin or num > axis_extent + margin:
            return None
        clipped_axis = min(max(num, 0.0), axis_extent)
        local_val = clipped_axis * tile_extent / axis_extent
        local_coords.append(min(max(local_val, 0.0), tile_extent))

    lx1, ly1, lx2, ly2 = local_coords
    if lx2 <= lx1 or ly2 <= ly1:
        return None

    frame_w = float(frame_w_int)
    frame_h = float(frame_h_int)
    gx1 = min(max(lx1 + x0, 0.0), frame_w)
    gy1 = min(max(ly1 + y0, 0.0), frame_h)
    gx2 = min(max(lx2 + x0, 0.0), frame_w)
    gy2 = min(max(ly2 + y0, 0.0), frame_h)

    bw = gx2 - gx1
    bh = gy2 - gy1
    if bw <= 0.0 or bh <= 0.0:
        return None

    touches_edge = is_touching_internal_tile_edge(
        lx1,
        ly1,
        lx2,
        ly2,
        tile=tile,
        frame_size=(frame_w_int, frame_h_int),
        edge_tolerance_px=edge_tolerance_px,
    )
    return MappedBox(
        local_x1=lx1,
        local_y1=ly1,
        local_x2=lx2,
        local_y2=ly2,
        x=gx1,
        y=gy1,
        w=bw,
        h=bh,
        touches_tile_edge=touches_edge,
    )


def compute_iou(
    box_a: tuple[float, float, float, float],
    box_b: tuple[float, float, float, float],
) -> float:
    """Compute Intersection-over-Union between two (x, y, w, h) bounding boxes."""
    ax, ay, aw, ah = box_a
    bx, by, bw, bh = box_b
    if aw <= 0.0 or ah <= 0.0 or bw <= 0.0 or bh <= 0.0:
        return 0.0
    inter_x1 = max(ax, bx)
    inter_y1 = max(ay, by)
    inter_x2 = min(ax + aw, bx + bw)
    inter_y2 = min(ay + ah, by + bh)
    inter_w = max(0.0, inter_x2 - inter_x1)
    inter_h = max(0.0, inter_y2 - inter_y1)
    inter_area = inter_w * inter_h
    if inter_area <= 0.0:
        return 0.0
    union_area = aw * ah + bw * bh - inter_area
    return (inter_area / union_area) if union_area > 0.0 else 0.0


def _read_field(item: Any, name: str, default: Any = None) -> Any:
    if hasattr(item, "keys") and callable(item.keys):
        keys = item.keys()
        return item[name] if name in keys else default
    return getattr(item, name, default)


def _valid_confidence(value: Any) -> float | None:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        parsed = float(value)
    except OverflowError:
        return None
    return parsed if math.isfinite(parsed) else None


@dataclass(frozen=True)
class _NormalizedNMSItem:
    detection_id: int
    target_id: str
    tile_index: int
    x: float
    y: float
    w: float
    h: float
    confidence: float | None
    touches_tile_edge: int
    model_spec: tuple[Any, Any, Any]
    filtered_reason: str | None


def run_cross_tile_nms(
    boxes: Sequence[NMSBox | Any],
    iou_threshold: float = 0.50,
    *,
    same_spec_comparable: bool | None = None,
) -> dict[int, int | None]:
    """Run deterministic per-target cross-tile NMS per TECHNICAL_DESIGN.md 4.3.4.

    Priority rules within each target_id group (valid boxes with filtered_reason is None):
      1. If all compared boxes have non-None finite confidence AND come from the same-spec
         model (or same_spec_comparable=True): higher confidence wins;
      2. Otherwise (or on confidence tie): touches_tile_edge == 0 wins over 1;
      3. Larger area (w * h) wins;
      4. Deterministic fallback: tile_index ASC, detection_id ASC.

    Returns a mapping {detection_id: winner_detection_id | None}. Filtered boxes are never
    suppressed and never suppress other boxes (mapped to None).
    """
    if isinstance(iou_threshold, bool) or not isinstance(iou_threshold, (int, float)):
        raise ValueError("iou_threshold must be a finite float within (0.0, 1.0]")
    try:
        iou_thr = float(iou_threshold)
    except OverflowError as exc:
        raise ValueError("iou_threshold must be within (0.0, 1.0]") from exc
    if not math.isfinite(iou_thr) or not (0.0 < iou_thr <= 1.0):
        raise ValueError("iou_threshold must be within (0.0, 1.0]")

    result: dict[int, int | None] = {}
    valid_by_target: dict[str, list[_NormalizedNMSItem]] = {}

    for raw in boxes:
        det_id = int(_read_field(raw, "detection_id"))
        if det_id in result:
            raise ValueError(f"Duplicate detection_id in NMS input: {det_id}")
        result[det_id] = None

        filtered_reason = _read_field(raw, "filtered_reason", None)
        if filtered_reason is not None:
            continue

        target_id = str(_read_field(raw, "target_id", ""))
        item = _NormalizedNMSItem(
            detection_id=det_id,
            target_id=target_id,
            tile_index=int(_read_field(raw, "tile_index", 0)),
            x=float(_read_field(raw, "x")),
            y=float(_read_field(raw, "y")),
            w=float(_read_field(raw, "w")),
            h=float(_read_field(raw, "h")),
            confidence=_valid_confidence(_read_field(raw, "confidence", None)),
            touches_tile_edge=1 if bool(_read_field(raw, "touches_tile_edge", False)) else 0,
            model_spec=(
                _read_field(raw, "actual_model", None),
                _read_field(raw, "actual_parser_profile", None),
                _read_field(raw, "max_image_edge", None),
            ),
            filtered_reason=None,
        )
        valid_by_target.setdefault(target_id, []).append(item)

    for target_items in valid_by_target.values():
        if len(target_items) < 2:
            continue

        item_count = len(target_items)
        boxes_xywh = [(item.x, item.y, item.w, item.h) for item in target_items]
        visited = [False] * item_count

        for start_idx in range(item_count):
            if visited[start_idx]:
                continue
            component: list[_NormalizedNMSItem] = []
            stack = [start_idx]
            visited[start_idx] = True
            while stack:
                idx = stack.pop()
                component.append(target_items[idx])
                box_a = boxes_xywh[idx]
                for other_idx in range(item_count):
                    if (
                        not visited[other_idx]
                        and compute_iou(box_a, boxes_xywh[other_idx]) >= iou_thr
                    ):
                        visited[other_idx] = True
                        stack.append(other_idx)

            if len(component) < 2:
                continue

            all_have_conf = all(item.confidence is not None for item in component)
            if same_spec_comparable is False:
                comparable_conf = False
            elif same_spec_comparable is True:
                comparable_conf = all_have_conf
            else:
                all_known_spec = all(
                    item.model_spec[0] is not None
                    and item.model_spec[0] != ""
                    and item.model_spec[1] is not None
                    and item.model_spec[1] != ""
                    for item in component
                )
                model_specs = {item.model_spec for item in component}
                comparable_conf = all_have_conf and all_known_spec and len(model_specs) == 1

            if comparable_conf:
                ordered = sorted(
                    component,
                    key=lambda item: (
                        -(item.confidence if item.confidence is not None else 0.0),
                        item.touches_tile_edge,
                        -(item.w * item.h),
                        item.tile_index,
                        item.detection_id,
                    ),
                )
            else:
                ordered = sorted(
                    component,
                    key=lambda item: (
                        item.touches_tile_edge,
                        -(item.w * item.h),
                        item.tile_index,
                        item.detection_id,
                    ),
                )

            winners: list[_NormalizedNMSItem] = []
            for candidate in ordered:
                cand_box = (candidate.x, candidate.y, candidate.w, candidate.h)
                winner_id: int | None = None
                for winner in winners:
                    win_box = (winner.x, winner.y, winner.w, winner.h)
                    if compute_iou(cand_box, win_box) >= iou_thr:
                        winner_id = winner.detection_id
                        break
                if winner_id is not None:
                    result[candidate.detection_id] = winner_id
                else:
                    winners.append(candidate)

    return result


__all__ = [
    "GRID_COUNTS",
    "NORMALIZED_AXIS_EXTENT",
    "OUT_OF_BOUNDS_TOLERANCE_RATIO",
    "TILE_EDGE_TOLERANCE_PX",
    "MappedBox",
    "NMSBox",
    "TileSpec",
    "build_tiles",
    "compute_iou",
    "crop_tile",
    "is_touching_internal_tile_edge",
    "map_box_local_clip_then_offset",
    "prepare_view_image",
    "run_cross_tile_nms",
]
