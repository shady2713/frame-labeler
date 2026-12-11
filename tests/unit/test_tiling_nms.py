"""Unit tests for M6-03/M6-04 tiling geometry, local-clip mapping, guardrails, and NMS (C-07)."""

from __future__ import annotations

import itertools
import json
import math
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from frame_labeler.db.connection import Database
from frame_labeler.db.migrations import migrate
from frame_labeler.db.repositories import recompute_frame_aggregates
from frame_labeler.inference.guardrails import (
    GuardrailConfig,
    build_tile_regions,
    evaluate_detection,
    evaluate_detection_batch,
)
from frame_labeler.inference.parsers.base import RawDetection
from frame_labeler.media.tiling import (
    NMSBox,
    TileSpec,
    build_tiles,
    compute_iou,
    crop_tile,
    map_box_local_clip_then_offset,
    prepare_view_image,
    run_cross_tile_nms,
)


@pytest.mark.parametrize(
    ("width", "height", "mode", "overlap", "expected_count"),
    [
        (768, 576, "FULL", 0.15, 1),
        (768, 576, "GRID_2X2", 0.15, 4),
        (768, 576, "GRID_3X3", 0.15, 9),
        (3840, 2160, "GRID_2X2", 0.15, 4),
        (3840, 2160, "GRID_3X3", 0.25, 9),
        (1001, 777, "GRID_3X3", 0.0, 9),
        (1001, 777, "GRID_2X2", 0.4, 4),
        (5, 5, "GRID_3X3", 0.15, 9),
    ],
)
def test_m6_03_build_tiles_geometry_and_full_coverage(
    width: int,
    height: int,
    mode: str,
    overlap: float,
    expected_count: int,
) -> None:
    tiles = build_tiles(width, height, mode, overlap)
    assert len(tiles) == expected_count

    # Verify exact Phase 0 reference geometry on 768x576 @ 0.15 overlap.
    if (width, height, overlap) == (768, 576, 0.15):
        if mode == "GRID_2X2":
            assert [t.crop_box for t in tiles] == [
                (0, 0, 416, 312),
                (352, 0, 768, 312),
                (0, 264, 416, 576),
                (352, 264, 768, 576),
            ]
        elif mode == "GRID_3X3":
            assert [t.crop_box for t in tiles] == [
                (x, y, x + 285, y + 214)
                for y in (0, 181, 362)
                for x in (0, 242, 483)
            ]

    # Verify tile_regions wrapper in guardrails.py matches build_tiles 1:1.
    regions = build_tile_regions(width, height, mode, overlap)
    assert [(r.tile_index, r.crop_box, r.is_grid) for r in regions] == [
        (t.tile_index, t.crop_box, t.is_grid) for t in tiles
    ]

    # Every tile stays strictly inside [0, width] x [0, height] and row/col match tile_index.
    cols = 1 if mode == "FULL" else (2 if mode == "GRID_2X2" else 3)
    for idx, t in enumerate(tiles):
        assert t.tile_index == idx
        assert t.row == idx // cols
        assert t.col == idx % cols
        assert 0 <= t.x0 < t.x1 <= width
        assert 0 <= t.y0 < t.y1 <= height
        assert t.frame_width == width and t.frame_height == height
        assert t.is_grid is (mode != "FULL")

    # Verify complete pixel coverage with zero gaps across rows and columns.
    xs = sorted({t.x0 for t in tiles})
    ys = sorted({t.y0 for t in tiles})
    tw = tiles[0].width
    th = tiles[0].height
    assert xs[0] == 0 and xs[-1] + tw == width
    assert ys[0] == 0 and ys[-1] + th == height
    for prev_x, next_x in zip(xs, xs[1:]):
        assert prev_x + tw >= next_x
    for prev_y, next_y in zip(ys, ys[1:]):
        assert prev_y + th >= next_y


def test_m6_03_build_tiles_validation() -> None:
    with pytest.raises(ValueError):
        build_tiles(0, 100, "FULL")
    with pytest.raises(ValueError):
        build_tiles(True, 100, "FULL")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        build_tiles(100, 100, "GRID_4X4")
    with pytest.raises(ValueError):
        build_tiles(100, 100, "GRID_2X2", -0.01)
    with pytest.raises(ValueError):
        build_tiles(100, 100, "GRID_2X2", 0.41)
    with pytest.raises(ValueError):
        build_tiles(100, 100, "GRID_2X2", float("nan"))


def test_m6_03_crop_tile_and_prepare_view_image() -> None:
    img = Image.new("RGB", (768, 576), (10, 20, 30))
    ImageDraw.Draw(img).rectangle((400, 300, 420, 320), fill=(255, 0, 0))
    tile = build_tiles(768, 576, "GRID_2X2", 0.15)[3]  # (352, 264, 768, 576), 416x312

    cropped = crop_tile(img, tile)
    assert cropped.size == (416, 312)
    # Pixel (400, 300) in frame maps to (48, 36) in tile 3.
    assert cropped.getpixel((48, 36)) == (255, 0, 0)

    # max_image_edge=0 preserves original tile size.
    sent_orig, sw0, sh0 = prepare_view_image(img, tile, max_image_edge=0)
    assert (sw0, sh0) == (416, 312) and sent_orig.size == (416, 312)

    # max_image_edge > longest never upscales.
    sent_no_up, sw1, sh1 = prepare_view_image(img, tile, max_image_edge=1024)
    assert (sw1, sh1) == (416, 312) and sent_no_up.size == (416, 312)

    # max_image_edge=208 downscales exactly 2x -> (208, 156).
    sent_half, sw2, sh2 = prepare_view_image(img, tile, max_image_edge=208)
    assert (sw2, sh2) == (208, 156) and sent_half.size == (208, 156)

    with pytest.raises(ValueError):
        prepare_view_image(img, tile, max_image_edge=-1)
    with pytest.raises(ValueError):
        crop_tile(Image.new("RGB", (100, 100)), tile)


def test_m6_03_seam_straddling_and_local_clip_before_offset_accuracy() -> None:
    frame_w, frame_h = 3840, 2160
    # Synthetic small target (30x24 px) straddling the vertical seam in GRID_2X2.
    # Tile 0: [0, 2076], Tile 1: [1764, 3840], overlap zone is [1764, 2076].
    tiles_2x2 = build_tiles(frame_w, frame_h, "GRID_2X2", 0.15)
    t0, t1 = tiles_2x2[0], tiles_2x2[1]
    gt_x1, gt_y1, gt_x2, gt_y2 = 1900.0, 500.0, 1930.0, 524.0

    for tile in (t0, t1):
        # Normalized 0..1000 coordinates for GT inside this tile.
        nx1 = (gt_x1 - tile.x0) / tile.width * 1000.0
        ny1 = (gt_y1 - tile.y0) / tile.height * 1000.0
        nx2 = (gt_x2 - tile.x0) / tile.width * 1000.0
        ny2 = (gt_y2 - tile.y0) / tile.height * 1000.0
        mapped_norm = map_box_local_clip_then_offset(
            (round(nx1), round(ny1), round(nx2), round(ny2)),
            tile=tile,
            coord_space="normalized",
        )
        assert mapped_norm is not None
        # Even with integer quantization of 0..1000, error stays within ~1.1px; exact float <= 1e-6.
        mapped_exact = map_box_local_clip_then_offset(
            (nx1, ny1, nx2, ny2),
            tile=tile,
            coord_space="normalized",
        )
        assert mapped_exact is not None
        assert mapped_exact.global_xyxy == pytest.approx((gt_x1, gt_y1, gt_x2, gt_y2), abs=1e-6)
        assert abs(mapped_norm.x - gt_x1) <= 1.1 and abs(mapped_norm.y - gt_y1) <= 1.1
        assert mapped_exact.touches_tile_edge is False

        # Sent-pixel coordinates with max_image_edge=1024 downscaling: error <= 1px.
        longest = max(tile.width, tile.height)
        sent_w = round(tile.width * 1024 / longest)
        sent_h = round(tile.height * 1024 / longest)
        px1 = (gt_x1 - tile.x0) / tile.width * sent_w
        py1 = (gt_y1 - tile.y0) / tile.height * sent_h
        px2 = (gt_x2 - tile.x0) / tile.width * sent_w
        py2 = (gt_y2 - tile.y0) / tile.height * sent_h
        mapped_px = map_box_local_clip_then_offset(
            (px1, py1, px2, py2),
            tile=tile,
            sent_size=(sent_w, sent_h),
            coord_space="pixels",
        )
        assert mapped_px is not None
        assert mapped_px.global_xyxy == pytest.approx((gt_x1, gt_y1, gt_x2, gt_y2), abs=1.0)

    # CRITICAL M6-03: Out-of-tile prediction (<= 5% overflow) MUST clip to tile local bounds FIRST
    # and NEVER spill into unseen adjacent tile!
    tiles_3x3 = build_tiles(768, 576, "GRID_3X3", 0.15)
    center_tile = tiles_3x3[4]  # (242, 181, 527, 395), 285x214
    clipped = map_box_local_clip_then_offset(
        (-30, -25, 1035, 1040),
        tile=center_tile,
        coord_space="normalized",
    )
    assert clipped is not None
    # Strictly confined to center_tile bounds [242, 527] x [181, 395].
    assert clipped.global_xyxy == pytest.approx(center_tile.crop_box)
    assert clipped.touches_tile_edge is True

    # Prediction wholly outside right edge (within 5% tolerance: 1005..1040) collapses locally
    # to x1=tw, x2=tw -> rejected as None (NEVER placed at tx1..tx1+35 in unseen right tile!).
    assert (
        map_box_local_clip_then_offset(
            (1005, 200, 1040, 400),
            tile=center_tile,
            coord_space="normalized",
        )
        is None
    )
    assert (
        map_box_local_clip_then_offset(
            (-45, 200, -5, 400),
            tile=center_tile,
            coord_space="normalized",
        )
        is None
    )

    # Severe overflow (> 5% outside) rejected as None.
    assert map_box_local_clip_then_offset((-51, 100, 500, 500), tile=center_tile) is None
    assert map_box_local_clip_then_offset((100, 100, 1051, 500), tile=center_tile) is None
    assert (
        map_box_local_clip_then_offset(
            (-11, 10, 100, 100),
            tile=center_tile,
            sent_size=(200, 150),
            coord_space="pixels",
        )
        is None
    )
    assert (
        map_box_local_clip_then_offset(
            (10, 10, 211, 100),
            tile=center_tile,
            sent_size=(200, 150),
            coord_space="pixels",
        )
        is None
    )

    # Invalid types / non-finite / inverted boxes -> None.
    for bad in (
        (True, 0, 100, 100),
        (0, math.nan, 100, 100),
        (0, 0, math.inf, 100),
        (300, 100, 200, 200),
        (100, 300, 200, 200),
    ):
        assert map_box_local_clip_then_offset(bad, tile=center_tile) is None


def test_m6_03_touches_tile_edge_distinguishes_internal_seam_from_outer_border() -> None:
    tiles = build_tiles(768, 576, "GRID_2X2", 0.15)
    top_left = tiles[0]  # (0, 0, 416, 312) — left/top are OUTER borders; right/bottom are SEAMS.

    # Flush against outer top-left border -> NOT touching an internal seam!
    outer_corner = map_box_local_clip_then_offset(
        (0, 0, 100, 100),
        tile=top_left,
        sent_size=(416, 312),
        coord_space="pixels",
    )
    assert outer_corner is not None
    assert outer_corner.touches_tile_edge is False

    # Within 2px of right internal seam -> touches_tile_edge is True!
    near_right_seam = map_box_local_clip_then_offset(
        (350, 50, 414.5, 120),
        tile=top_left,
        sent_size=(416, 312),
        coord_space="pixels",
    )
    assert near_right_seam is not None
    assert near_right_seam.touches_tile_edge is True

    # 3px away from right internal seam -> touches_tile_edge is False!
    away_from_seam = map_box_local_clip_then_offset(
        (350, 50, 412.5, 120),
        tile=top_left,
        sent_size=(416, 312),
        coord_space="pixels",
    )
    assert away_from_seam is not None
    assert away_from_seam.touches_tile_edge is False

    # FULL mode NEVER sets touches_tile_edge even at every border.
    full_tile = build_tiles(768, 576, "FULL")[0]
    full_box = map_box_local_clip_then_offset((0, 0, 1000, 1000), tile=full_tile)
    assert full_box is not None
    assert full_box.touches_tile_edge is False


def test_m6_04_guardrails_full_tile_toggle_full_image_and_too_small() -> None:
    frame_size = (1000, 1000)
    tile_2x2: TileSpec = build_tiles(1000, 1000, "GRID_2X2", 0.15)[0]
    tile_full: TileSpec = build_tiles(1000, 1000, "FULL")[0]
    name_map = {"car": "t_car"}

    # Full-tile pseudo-box (96% of tile in GRID_2X2, only ~52% of whole frame):
    # filtered by default full_tile_coverage=0.95, allowed when full_tile_coverage=0!
    raw_full_tile = RawDetection(target_name="car", bbox=(20, 20, 980, 980))
    det_default = evaluate_detection(
        raw_full_tile,
        name_to_target_id=name_map,
        tile=tile_2x2,
        sent_size=(tile_2x2.width, tile_2x2.height),
        frame_size=frame_size,
        config=GuardrailConfig(full_tile_coverage=0.95),
    )
    assert det_default.filtered_reason == "FULL_TILE_BOX"

    det_disabled = evaluate_detection(
        raw_full_tile,
        name_to_target_id=name_map,
        tile=tile_2x2,
        sent_size=(tile_2x2.width, tile_2x2.height),
        frame_size=frame_size,
        config=GuardrailConfig(full_tile_coverage=0.0),
    )
    assert det_disabled.filtered_reason is None

    # FULL_IMAGE_BOX on FULL tile (>= 95% of frame).
    det_full_img = evaluate_detection(
        RawDetection(target_name="car", bbox=(10, 10, 970, 970)),
        name_to_target_id=name_map,
        tile=tile_full,
        sent_size=frame_size,
        frame_size=frame_size,
        config=GuardrailConfig(max_box_coverage=0.95),
    )
    assert det_full_img.filtered_reason == "FULL_IMAGE_BOX"

    # TOO_SMALL on either width or height (< min_box_px=8).
    det_small_w = evaluate_detection(
        RawDetection(target_name="car", bbox=(100, 100, 107, 150)),
        name_to_target_id=name_map,
        tile=tile_full,
        sent_size=frame_size,
        frame_size=frame_size,
        config=GuardrailConfig(min_box_px=8.0),
    )
    assert det_small_w.filtered_reason == "TOO_SMALL"

    # C-08 batch evaluation accepts TileSpec directly and marks filtered-only as UNJUDGED.
    _, judgments = evaluate_detection_batch(
        [raw_full_tile],
        batch_targets=[{"target_id": "t_car", "name": "car"}],
        tile=tile_2x2,
        sent_size=(tile_2x2.width, tile_2x2.height),
        frame_size=frame_size,
        config=GuardrailConfig(full_tile_coverage=0.95),
    )
    assert len(judgments) == 1
    assert judgments[0].status == "UNJUDGED"
    assert judgments[0].reason == "FILTERED_ONLY:FULL_TILE_BOX"


def test_m6_04_compute_iou_and_cross_tile_nms_priority_rules() -> None:
    assert compute_iou((0, 0, 10, 10), (0, 0, 10, 10)) == pytest.approx(1.0)
    assert compute_iou((0, 0, 10, 10), (10, 0, 10, 10)) == 0.0
    assert compute_iou((0, 0, 10, 10), (5, 0, 10, 10)) == pytest.approx(50.0 / 150.0)
    assert compute_iou((0, 0, 0, 10), (0, 0, 10, 10)) == 0.0

    # Priority 1: Same-spec comparable model + both have valid confidence -> higher confidence wins
    # even when it touches tile edge and has smaller area!
    same_spec_boxes = [
        NMSBox(
            detection_id=1,
            target_id="t1",
            tile_index=0,
            x=100,
            y=100,
            w=100,
            h=100,
            confidence=0.70,
            touches_tile_edge=False,
            actual_model="wevisone",
            actual_parser_profile="wevisone_token",
        ),
        NMSBox(
            detection_id=2,
            target_id="t1",
            tile_index=1,
            x=105,
            y=105,
            w=90,
            h=90,
            confidence=0.95,
            touches_tile_edge=True,
            actual_model="wevisone",
            actual_parser_profile="wevisone_token",
        ),
    ]
    assert run_cross_tile_nms(same_spec_boxes, iou_threshold=0.50) == {1: 2, 2: None}

    # Priority 2: Cross-model (non-comparable) OR missing confidence -> ignore confidence,
    # touches_tile_edge == 0 wins over 1 even when edge box has higher confidence & larger area!
    mixed_model_boxes = [
        NMSBox(
            detection_id=10,
            target_id="t1",
            tile_index=0,
            x=100,
            y=100,
            w=105,
            h=105,
            confidence=0.99,
            touches_tile_edge=True,
            actual_model="model-a",
            actual_parser_profile="json_bbox",
        ),
        NMSBox(
            detection_id=11,
            target_id="t1",
            tile_index=1,
            x=102,
            y=102,
            w=95,
            h=95,
            confidence=0.50,
            touches_tile_edge=False,
            actual_model="model-b",
            actual_parser_profile="json_bbox",
        ),
    ]
    assert run_cross_tile_nms(mixed_model_boxes, iou_threshold=0.50) == {10: 11, 11: None}

    # Same if explicitly marked same_spec_comparable=False or if one confidence is None.
    assert run_cross_tile_nms(
        same_spec_boxes, iou_threshold=0.50, same_spec_comparable=False
    ) == {1: None, 2: 1}

    partial_conf_boxes = [
        NMSBox(1, "t1", 0, 100, 100, 100, 100, confidence=0.99, touches_tile_edge=True),
        NMSBox(2, "t1", 1, 102, 102, 95, 95, confidence=None, touches_tile_edge=False),
    ]
    assert run_cross_tile_nms(partial_conf_boxes, iou_threshold=0.50) == {1: 2, 2: None}

    # Priority 3: Same touches_tile_edge without comparable confidence -> larger area wins.
    area_boxes = [
        NMSBox(1, "t1", 0, 100, 100, 80, 80, confidence=None, touches_tile_edge=False),
        NMSBox(2, "t1", 1, 95, 95, 95, 95, confidence=None, touches_tile_edge=False),
    ]
    assert run_cross_tile_nms(area_boxes, iou_threshold=0.50) == {1: 2, 2: None}

    # Priority 4: Exact tie on edge and area -> deterministic (tile_index ASC, detection_id ASC)
    # regardless of input list order!
    tie_boxes = [
        NMSBox(5, "t1", 1, 100, 100, 80, 80),
        NMSBox(9, "t1", 0, 100, 100, 80, 80),
        NMSBox(3, "t1", 0, 100, 100, 80, 80),
    ]
    for perm in itertools.permutations(tie_boxes):
        assert run_cross_tile_nms(list(perm), iou_threshold=0.50) == {3: None, 5: 3, 9: 3}

    # Different target_id boxes with 100% overlap NEVER suppress each other, and filtered boxes
    # NEVER suppress valid boxes.
    multi_target = [
        NMSBox(1, "t1", 0, 100, 100, 80, 80),
        NMSBox(2, "t2", 0, 100, 100, 80, 80),
        NMSBox(3, "t1", 1, 100, 100, 90, 90, filtered_reason="FULL_TILE_BOX"),
    ]
    assert run_cross_tile_nms(multi_target, iou_threshold=0.50) == {1: None, 2: None, 3: None}

    # Pure active-set ghost suppression recovery: once winner 2 leaves active set, 1 recovers.
    assert run_cross_tile_nms([area_boxes[0]], iou_threshold=0.50) == {1: None}


def test_c07_active_set_nms_ghost_suppression_recovery_in_db(tmp_path: Path) -> None:
    """Verify C-07: invalidating tile 0 batch + failing new tile 0 batch recovers tile 1 box."""
    db = Database(tmp_path / "c07.sqlite")
    try:
        migrate(db)
        now = "2026-01-01T00:00:00.000000Z"
        snapshot = {
            "schema_version": 2,
            "plan_version": 1,
            "mode": "DETECTION",
            "tile_mode": "GRID_2X2",
            "tile_overlap": 0.15,
            "guardrails": {"nms_iou": 0.50},
            "targets": [{"target_id": "t1", "name": "drone", "group_name": "g1"}],
            "batch_plan": [{"batch_index": 0, "group_name": "g1", "target_ids": ["t1"]}],
        }
        with db.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO endpoints (
                    endpoint_id, name, base_url, model, mode, parser_profile,
                    created_at, updated_at
                )
                VALUES ('ep1', 'ep1', 'http://127.0.0.1:9000/v1', 'm1',
                        'DETECTION', 'wevisone_token', ?, ?)
                """,
                (now, now),
            )
            conn.execute(
                """
                INSERT INTO tasks (task_id, name, status, snapshot_json, endpoint_ids_json,
                                   created_at, updated_at)
                VALUES ('task_1', 'c07', 'RUNNING', ?, '["ep1"]', ?, ?)
                """,
                (json.dumps(snapshot), now, now),
            )
            conn.execute(
                """
                INSERT INTO videos (video_id, task_id, sort_order, source_path, status,
                                    created_at, updated_at)
                VALUES ('vid_1', 'task_1', 0, '/v.mp4', 'DONE', ?, ?)
                """,
                (now, now),
            )
            frame_id = int(
                conn.execute(
                    """
                    INSERT INTO frames (
                        task_id, video_id, frame_index_in_video, file_name, target_t_ms,
                        width, height, preprocess_status, created_at, updated_at
                    )
                    VALUES ('task_1', 'vid_1', 0, 'abcd1234_1_t1000.jpg', 1000,
                            768, 576, 'RETAINED', ?, ?)
                    """,
                    (now, now),
                ).lastrowid
            )
            b0 = int(
                conn.execute(
                    """
                    INSERT INTO frame_batches (
                        task_id, frame_id, tile_index, batch_index, target_ids_json,
                        result_revision, is_active, endpoint_id, actual_model,
                        actual_parser_profile, status, created_at, updated_at
                    )
                    VALUES ('task_1', ?, 0, 0, '["t1"]', 1, 1, 'ep1', 'm1',
                            'wevisone_token', 'SUCCEEDED', ?, ?)
                    """,
                    (frame_id, now, now),
                ).lastrowid
            )
            b1 = int(
                conn.execute(
                    """
                    INSERT INTO frame_batches (
                        task_id, frame_id, tile_index, batch_index, target_ids_json,
                        result_revision, is_active, endpoint_id, actual_model,
                        actual_parser_profile, status, created_at, updated_at
                    )
                    VALUES ('task_1', ?, 1, 0, '["t1"]', 1, 1, 'ep1', 'm1',
                            'wevisone_token', 'SUCCEEDED', ?, ?)
                    """,
                    (frame_id, now, now),
                ).lastrowid
            )
            # Tile 0 box A (not touching edge) suppresses Tile 1 box B (touching edge).
            det_a = int(
                conn.execute(
                    """
                    INSERT INTO detections (
                        task_id, frame_id, tile_index, batch_id, result_revision, target_id,
                        x, y, w, h, confidence, touches_tile_edge, endpoint_id, created_at
                    )
                    VALUES ('task_1', ?, 0, ?, 1, 't1', 360, 100, 60, 60, NULL, 0, 'ep1', ?)
                    """,
                    (frame_id, b0, now),
                ).lastrowid
            )
            det_b = int(
                conn.execute(
                    """
                    INSERT INTO detections (
                        task_id, frame_id, tile_index, batch_id, result_revision, target_id,
                        x, y, w, h, confidence, touches_tile_edge, endpoint_id, created_at
                    )
                    VALUES ('task_1', ?, 1, ?, 1, 't1', 362, 101, 58, 58, NULL, 1, 'ep1', ?)
                    """,
                    (frame_id, b1, now),
                ).lastrowid
            )
            conn.executemany(
                """
                INSERT INTO target_view_judgments (
                    task_id, frame_id, tile_index, target_id, batch_id, result_revision,
                    status, created_at
                )
                VALUES ('task_1', ?, ?, 't1', ?, 1, 'POSITIVE', ?)
                """,
                [(frame_id, 0, b0, now), (frame_id, 1, b1, now)],
            )
            recompute_frame_aggregates(conn, frame_id, ["t1"])

            # Verify B is initially suppressed by A.
            sup_before = conn.execute(
                "SELECT suppressed_by FROM detections WHERE detection_id = ?", (det_b,)
            ).fetchone()["suppressed_by"]
            assert sup_before == det_a

            # Supersede tile 0 batch (is_active = 0, preserving original status='SUCCEEDED')
            # and create new revision 2 batch that terminates as FAILED.
            conn.execute(
                "UPDATE frame_batches SET is_active = 0, superseded_at = ? WHERE batch_id = ?",
                (now, b0),
            )
            b0_new = int(
                conn.execute(
                    """
                    INSERT INTO frame_batches (
                        task_id, frame_id, tile_index, batch_index, target_ids_json,
                        result_revision, is_active, endpoint_id, actual_model,
                        actual_parser_profile, status, error_code, created_at, updated_at
                    )
                    VALUES ('task_1', ?, 0, 0, '["t1"]', 2, 1, 'ep1', 'm1',
                            'wevisone_token', 'FAILED', 'TIMEOUT', ?, ?)
                    """,
                    (frame_id, now, now),
                ).lastrowid
            )
            conn.execute(
                """
                INSERT INTO target_view_judgments (
                    task_id, frame_id, tile_index, target_id, batch_id, result_revision,
                    status, reason, created_at
                )
                VALUES ('task_1', ?, 0, 't1', ?, 2, 'UNJUDGED', 'TIMEOUT', ?)
                """,
                (frame_id, b0_new, now),
            )
            recompute_frame_aggregates(conn, frame_id, ["t1"])

            # B immediately recovers (suppressed_by IS NULL) — zero ghost suppression!
            sup_after = conn.execute(
                "SELECT suppressed_by FROM detections WHERE detection_id = ?", (det_b,)
            ).fetchone()["suppressed_by"]
            assert sup_after is None
    finally:
        db.close()
