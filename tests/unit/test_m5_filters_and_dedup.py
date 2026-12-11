"""Unit tests for M5-04 bad-frame local-contrast filter and M5-05 64-bit dHash dedup."""

from __future__ import annotations

import json
import random
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from frame_labeler.db.connection import Database
from frame_labeler.db.migrations import V1_SETTINGS, migrate
from frame_labeler.media.filters import (
    BLANK_FILTER_PRESETS,
    DEDUP_PRESETS,
    BlankFilterConfig,
    DedupConfig,
    DHashDedupIndex,
    compute_blank_metrics,
    compute_dhash64,
    evaluate_blank_file,
    evaluate_blank_frame,
    hamming_distance,
)

PHASE0_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "phase0_model"


def test_m5_04_phase0_fixtures_100pct_blank_intercept_and_zero_false_kills() -> None:
    manifest = json.loads((PHASE0_FIXTURES / "manifest.json").read_text(encoding="utf-8"))
    standard_cfg = BlankFilterConfig.from_settings(V1_SETTINGS["blank_filter"])
    assert standard_cfg.version == "blank-v1"

    blank_count = 0
    valid_count = 0
    results_by_id = {}
    for entry in manifest["frames"]:
        res = evaluate_blank_file(PHASE0_FIXTURES / entry["file"], standard_cfg)
        results_by_id[entry["id"]] = res
        assert res.version == "blank-v1"
        if entry["expected_blank"] is True:
            blank_count += 1
            assert res.is_blank is True, entry["id"]
            assert len(res.reasons) >= 1, entry["id"]
        else:
            valid_count += 1
            assert res.is_blank is False, (entry["id"], res)
            assert res.reasons == (), entry["id"]

    assert blank_count == 4
    assert valid_count == 7

    # Exact reason verification on all four bad-frame fixtures.
    assert results_by_id["pure_black"].reasons == ("SOLID", "BLACK")
    assert results_by_id["pure_white"].reasons == ("SOLID", "WHITE")
    assert results_by_id["solid_gray"].reasons == ("SOLID",)
    assert results_by_id["solid_blue"].reasons == ("SOLID",)

    # Prove local-contrast protection (max_block_std > solid_block_std_max) is what saves
    # flat_tiny_target and low_light_target from global solid/black thresholds.
    flat = results_by_id["flat_tiny_target"]
    assert flat.luma_std <= standard_cfg.solid_std_max
    assert flat.luma_range <= standard_cfg.solid_range_max
    assert flat.max_block_std > standard_cfg.solid_block_std_max

    dark = results_by_id["low_light_target"]
    assert dark.luma_mean <= standard_cfg.black_mean_max
    assert dark.luma_std <= standard_cfg.black_std_max
    assert dark.max_block_std > standard_cfg.solid_block_std_max

    # Disabling local-contrast protection (solid_block_std_max=255) WOULD classify both as blank.
    no_local_guard = BlankFilterConfig.from_preset("standard", solid_block_std_max=255.0)
    flat_unguarded = evaluate_blank_file(PHASE0_FIXTURES / "flat_tiny_target.png", no_local_guard)
    dark_unguarded = evaluate_blank_file(PHASE0_FIXTURES / "low_light_target.png", no_local_guard)
    assert flat_unguarded.is_blank is True and "SOLID" in flat_unguarded.reasons
    assert dark_unguarded.is_blank is True and "BLACK" in dark_unguarded.reasons


def test_m5_04_synthetic_flat_sea_and_low_light_small_targets_retained() -> None:
    # 1920x1080 calm gray sea with a tiny 20x14 bright boat -> MUST be retained.
    calm_sea = Image.new("RGB", (1920, 1080), (118, 122, 124))
    ImageDraw.Draw(calm_sea).rectangle((610, 420, 630, 434), fill=(250, 250, 245))
    sea_res = evaluate_blank_frame(calm_sea)
    assert sea_res.is_blank is False
    assert sea_res.max_block_std > 8.0

    # 1280x720 very dark night scene with a small lit vehicle -> MUST be retained.
    night = Image.new("RGB", (1280, 720), (5, 6, 8))
    ImageDraw.Draw(night).rectangle((800, 300, 822, 318), fill=(180, 170, 140))
    night_res = evaluate_blank_frame(night)
    assert night_res.is_blank is False
    assert night_res.luma_mean < 15.0
    assert night_res.max_block_std > 8.0

    # Pure solid frames across colors and slight compression-like 1-step jitter -> intercepted.
    for rgb in ((0, 0, 0), (255, 255, 255), (128, 128, 128), (12, 180, 40), (250, 250, 250)):
        solid = Image.new("RGB", (640, 360), rgb)
        res = evaluate_blank_frame(solid)
        assert res.is_blank is True, rgb


def test_m5_04_small_images_modes_presets_overrides_and_disabled() -> None:
    # Small images & exotic aspect ratios / modes never crash.
    for size, mode in (
        ((1, 1), "RGB"),
        ((3, 5), "L"),
        ((7, 7), "RGBA"),
        ((64, 64), "P"),
        ((1000, 2), "RGB"),
    ):
        img = Image.new(mode, size, 0)
        res = evaluate_blank_frame(img)
        assert res.is_blank is True
        assert res.luma_std == 0.0
        assert res.max_block_std == 0.0

    # Presets loose / standard / strict resolve to distinct documented thresholds.
    loose_cfg = BlankFilterConfig.from_settings({"preset": "loose"})
    std_cfg = BlankFilterConfig.from_settings({"preset": "standard"})
    strict_cfg = BlankFilterConfig.from_settings({"preset": "strict"})
    assert loose_cfg.solid_std_max == BLANK_FILTER_PRESETS["loose"]["solid_std_max"]
    assert std_cfg.solid_std_max == BLANK_FILTER_PRESETS["standard"]["solid_std_max"]
    assert strict_cfg.solid_std_max == BLANK_FILTER_PRESETS["strict"]["solid_std_max"]
    assert loose_cfg.solid_std_max < std_cfg.solid_std_max < strict_cfg.solid_std_max

    # Borderline dark frame (mean=18, std=0): passes loose/standard, caught by strict & custom.
    borderline_dark = Image.new("L", (128, 128), 18)
    assert evaluate_blank_frame(borderline_dark, loose_cfg).reasons == ("SOLID",)
    assert "BLACK" not in evaluate_blank_frame(borderline_dark, std_cfg).reasons
    assert "BLACK" in evaluate_blank_frame(borderline_dark, strict_cfg).reasons

    custom_cfg = BlankFilterConfig.from_settings(
        {"preset": "standard", "black_mean_max": 20.0, "version": "blank-v2"}
    )
    custom_res = evaluate_blank_frame(borderline_dark, custom_cfg)
    assert custom_res.is_blank is True
    assert "BLACK" in custom_res.reasons
    assert custom_res.version == "blank-v2"

    # Disabled filter returns is_blank=False with empty reasons while still measuring luma stats.
    disabled_res = evaluate_blank_frame(
        Image.new("RGB", (64, 64), (0, 0, 0)),
        {"enabled": False},
    )
    assert disabled_res.is_blank is False
    assert disabled_res.reasons == ()
    assert disabled_res.luma_mean == 0.0

    # Invalid settings rejected cleanly.
    with pytest.raises(ValueError):
        BlankFilterConfig.from_settings({"preset": "unknown"})
    with pytest.raises(ValueError):
        BlankFilterConfig(black_mean_max=250.0, white_mean_min=245.0)
    with pytest.raises(ValueError):
        BlankFilterConfig.from_settings({"enabled": "yes"})
    with pytest.raises(ValueError):
        compute_blank_metrics(Image.new("RGB", (10, 10)), grid_size=0)


def test_m5_05_dhash64_determinism_and_hamming_validation() -> None:
    with Image.open(PHASE0_FIXTURES / "similar_a.png") as im_a:
        h_a1 = compute_dhash64(im_a)
        h_a2 = compute_dhash64(im_a.convert("RGBA"))
        h_a3 = compute_dhash64(im_a.convert("L"))
    with Image.open(PHASE0_FIXTURES / "similar_b.png") as im_b:
        h_b = compute_dhash64(im_b)
    with Image.open(PHASE0_FIXTURES / "low_light_target.png") as im_dark:
        h_dark = compute_dhash64(im_dark)

    assert len(h_a1) == 16 and h_a1 == h_a1.lower()
    assert h_a1 == h_a2 == h_a3
    assert hamming_distance(h_a1, h_b) <= 6
    assert hamming_distance(h_a1, h_dark) > 10

    assert hamming_distance("0000000000000000", "ffffffffffffffff") == 64
    assert hamming_distance("0000000000000000", "000000000000000f") == 4
    assert hamming_distance("a1b2c3d4e5f60718", "A1B2C3D4E5F60718") == 0

    # Small image edge case never crashes.
    assert len(compute_dhash64(Image.new("RGB", (1, 1), (10, 20, 30)))) == 16

    for bad_hash in ("", "0x00000000000000", "1234", "000000000000000g", " 000000000000000"):
        with pytest.raises(ValueError):
            hamming_distance(bad_hash, "0000000000000000")


def _brute_force_match(
    entries: list[tuple[int, str, str]],
    query_hash: str,
    max_hamming: int,
) -> tuple[int, str, int] | None:
    best: tuple[int, int, int, str] | None = None
    for order, (fid, fname, h) in enumerate(entries):
        dist = hamming_distance(query_hash, h)
        if dist <= max_hamming:
            candidate = (dist, fid, order, fname)
            if best is None or candidate < best:
                best = candidate
    if best is None:
        return None
    return best[1], best[3], best[0]


@pytest.mark.parametrize("max_hamming", [0, 1, 2, 3, 4, 5, 6, 7, 8, 10, 14])
def test_m5_05_pigeonhole_and_linear_exact_equivalence_vs_bruteforce(max_hamming: int) -> None:
    rng = random.Random(20260505 + max_hamming)
    index = DHashDedupIndex(max_hamming=max_hamming, version="dhash64-v1")
    assert index.uses_pigeonhole_index is (max_hamming <= 7)

    entries: list[tuple[int, str, str]] = []
    # Seed 150 random 64-bit hashes.
    for i in range(1, 151):
        h_int = rng.getrandbits(64)
        h_hex = f"{h_int:016x}"
        fname = f"aaaa0000_{i}_t{i * 1000}.jpg"
        entries.append((i, fname, h_hex))
        index.add(i, fname, h_hex)

    # Build targeted queries: exact matches, single-bit flips, worst-case 7-byte-spread flips,
    # boundary max_hamming and max_hamming+1 flips, plus completely random hashes.
    queries: list[str] = []
    for base_fid, _, base_hex in entries[:25]:
        base_int = int(base_hex, 16)
        queries.append(base_hex)
        # Worst-case pigeonhole spread: flip 1 bit in each of k distinct bytes!
        for k in (1, 3, 6, 7, 8, max_hamming, min(64, max_hamming + 1)):
            if k <= 8:
                bytes_chosen = rng.sample(range(8), k)
                mask = 0
                for b in bytes_chosen:
                    mask |= 1 << (b * 8 + rng.randrange(8))
            else:
                bits_chosen = rng.sample(range(64), k)
                mask = 0
                for bit in bits_chosen:
                    mask |= 1 << bit
            queries.append(f"{(base_int ^ mask):016x}")
        # Add tie-breaking collisions around base_fid.
        if base_fid == 1:
            queries.append(f"{(base_int ^ 0x0000000000000003):016x}")

    for _ in range(40):
        queries.append(f"{rng.getrandbits(64):016x}")

    for q in queries:
        expected = _brute_force_match(entries, q, max_hamming)
        actual = index.find_match(q)
        if expected is None:
            assert actual is None, (max_hamming, q, actual)
        else:
            assert actual is not None, (max_hamming, q, expected)
            assert (actual.duplicate_of, actual.duplicate_of_file_name, actual.distance) == expected
            assert actual.version == "dhash64-v1"


def test_m5_05_deterministic_tie_breaking_presets_and_no_drift_chaining() -> None:
    # Presets match settings defaults: loose=4, standard=6, strict=10.
    assert DHashDedupIndex(preset="loose").max_hamming == DEDUP_PRESETS["loose"] == 4
    assert DHashDedupIndex(preset="standard").max_hamming == DEDUP_PRESETS["standard"] == 6
    assert DHashDedupIndex(preset="strict").max_hamming == DEDUP_PRESETS["strict"] == 10
    assert DedupConfig.from_settings({"preset": "strict"}).max_hamming == 10

    # Tie-breaking: smallest distance wins; equal distance picks smallest frame_id ASC
    # regardless of insertion order.
    idx = DHashDedupIndex(max_hamming=4, version="dhash64-v1")
    idx.add(20, "f20.jpg", "0000000000000003")  # dist 2 from 0
    idx.add(5, "f05.jpg", "000000000000000c")  # dist 2 from 0, smaller frame_id
    idx.add(30, "f30.jpg", "0000000000000001")  # dist 1 from 0 (smallest distance!)

    match_smallest_dist = idx.find_match("0000000000000000")
    assert match_smallest_dist is not None
    assert match_smallest_dist.duplicate_of == 30
    assert match_smallest_dist.distance == 1

    # Query equidistant (dist 2) from frame 20 and frame 5, dist 3 from frame 30 -> frame 5 wins!
    idx2 = DHashDedupIndex(max_hamming=4, version="dhash64-v1")
    idx2.add(20, "f20.jpg", "0000000000000003")
    idx2.add(5, "f05.jpg", "000000000000000c")
    tie_match = idx2.find_match("0000000000000000")
    assert tie_match is not None
    assert tie_match.duplicate_of == 5
    assert tie_match.duplicate_of_file_name == "f05.jpg"
    assert tie_match.distance == 2

    # check_and_add must NOT add duplicates into the index (no transitive drift chain A~B~C).
    chain_idx = DHashDedupIndex(max_hamming=2, version="dhash64-v1")
    assert chain_idx.check_and_add(1, "f1.jpg", "0000000000000000") is None
    m_b = chain_idx.check_and_add(2, "f2.jpg", "0000000000000003")  # dist 2 from f1 -> dup
    assert m_b is not None and m_b.duplicate_of == 1
    assert len(chain_idx) == 1
    # f3 is dist 2 from f2, but dist 4 from f1 -> must be RETAINED, not chained through f2!
    assert chain_idx.check_and_add(3, "f3.jpg", "000000000000000f") is None
    assert len(chain_idx) == 2


def test_m5_05_c13_task_vs_global_scope_and_cross_task_delete_fk(tmp_path: Path) -> None:
    db = Database(tmp_path / "dedup.sqlite")
    try:
        migrate(db)
        now = "2026-01-01T00:00:00.000000Z"
        h_retained = "1234567890abcdef"
        h_deleted = "fedcba0987654321"
        h_blank = "0000000000000000"

        with db.write_tx() as conn:
            for tid in ("task_a", "task_b"):
                conn.execute(
                    """
                    INSERT INTO tasks (task_id, name, status, snapshot_json, endpoint_ids_json,
                                       created_at, updated_at)
                    VALUES (?, ?, 'COMPLETED', '{}', '[]', ?, ?)
                    """,
                    (tid, tid, now, now),
                )
                conn.execute(
                    """
                    INSERT INTO videos (video_id, task_id, sort_order, source_path, status,
                                        created_at, updated_at)
                    VALUES (?, ?, 0, '/v.mp4', 'DONE', ?, ?)
                    """,
                    (f"vid_{tid}", tid, now, now),
                )

            # Task A frames: 1 retained, 1 deleted by user, 1 skipped blank.
            cur = conn.execute(
                """
                INSERT INTO frames (
                    task_id, video_id, frame_index_in_video, file_name, target_t_ms,
                    dhash, preprocess_status, deleted_by_user, created_at, updated_at
                )
                VALUES ('task_a', 'vid_task_a', 0, 'aaaaaaaa_1_t1000.jpg', 1000,
                        ?, 'RETAINED', 0, ?, ?)
                """,
                (h_retained, now, now),
            )
            task_a_fid = int(cur.lastrowid)
            conn.execute(
                """
                INSERT INTO frames (
                    task_id, video_id, frame_index_in_video, file_name, target_t_ms,
                    dhash, preprocess_status, deleted_by_user, created_at, updated_at
                )
                VALUES ('task_a', 'vid_task_a', 1, 'aaaaaaaa_2_t2000.jpg', 2000,
                        ?, 'RETAINED', 1, ?, ?)
                """,
                (h_deleted, now, now),
            )
            conn.execute(
                """
                INSERT INTO frames (
                    task_id, video_id, frame_index_in_video, file_name, target_t_ms,
                    dhash, preprocess_status, deleted_by_user, created_at, updated_at
                )
                VALUES ('task_a', 'vid_task_a', 2, 'aaaaaaaa_3_t3000.jpg', 3000,
                        ?, 'SKIPPED_BLANK', 0, ?, ?)
                """,
                (h_blank, now, now),
            )

        with db.read_snapshot() as conn:
            # TASK scope for task_b is completely isolated from task_a.
            task_idx = DHashDedupIndex.from_database(
                conn, scope="TASK", task_id="task_b", max_hamming=6
            )
            assert len(task_idx) == 0
            assert task_idx.find_match(h_retained) is None

            # GLOBAL scope sees ONLY task_a's retained non-deleted frame (ignores deleted & blank).
            global_idx = DHashDedupIndex.from_database(conn, scope="GLOBAL", max_hamming=6)
            assert len(global_idx) == 1
            match = global_idx.find_match(h_retained)
            assert match is not None
            assert match.duplicate_of == task_a_fid
            assert match.duplicate_of_file_name == "aaaaaaaa_1_t1000.jpg"
            assert match.distance == 0
            assert global_idx.find_match(h_deleted) is None
            assert global_idx.find_match(h_blank) is None

        # C-13: Record task_b duplicate pointing to task_a frame; deleting task_a MUST succeed,
        # set duplicate_of = NULL, and preserve immutable duplicate_of_file_name!
        with db.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO frames (
                    task_id, video_id, frame_index_in_video, file_name, target_t_ms,
                    dhash, duplicate_of, duplicate_of_file_name, dhash_distance,
                    dedup_version, preprocess_status, created_at, updated_at
                )
                VALUES ('task_b', 'vid_task_b', 0, 'bbbbbbbb_4_t1000.jpg', 1000,
                        ?, ?, ?, 0, 'dhash64-v1', 'DUPLICATE', ?, ?)
                """,
                (h_retained, match.duplicate_of, match.duplicate_of_file_name, now, now),
            )
            conn.execute("DELETE FROM tasks WHERE task_id = 'task_a'")

        with db.read_snapshot() as conn:
            row = conn.execute(
                """
                SELECT duplicate_of, duplicate_of_file_name, dhash_distance, dedup_version
                FROM frames
                WHERE task_id = 'task_b'
                """
            ).fetchone()
            assert row is not None
            assert row["duplicate_of"] is None
            assert row["duplicate_of_file_name"] == "aaaaaaaa_1_t1000.jpg"
            assert row["dhash_distance"] == 0
            assert row["dedup_version"] == "dhash64-v1"
    finally:
        db.close()
