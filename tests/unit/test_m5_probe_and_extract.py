"""Unit tests for M5-01/M5-02/M5-03: video probe, source-swap verification, and extraction."""

from __future__ import annotations

import errno
import json
import os
import stat
import subprocess
from pathlib import Path

import pytest
from PIL import Image

from frame_labeler.config import Config
from frame_labeler.db.connection import Database
from frame_labeler.db.migrations import migrate
from frame_labeler.db.repositories import set_setting
from frame_labeler.media import extractor as extractor_module
from frame_labeler.media.extractor import (
    FrameExtractionError,
    build_frame_filename,
    compute_sample_timestamps_ms,
    extract_frame_to_tmp,
    parse_showinfo_pts_ms,
    persist_frame_immutable,
)
from frame_labeler.media.video_probe import (
    VideoProbeError,
    compute_file_fingerprint,
    parse_ffprobe_output,
    probe_video,
    take_stat_snapshot,
    verify_post_extract_stat,
    verify_source_unchanged,
)
from frame_labeler.scheduler import engine as engine_module
from frame_labeler.scheduler.engine import TaskEngine


def _make_corner_marker_mp4(
    path: Path, *, duration: float = 3.0, bg_color: str = "blue"
) -> Path:
    """Generate a 160x120 MP4 with a distinct 40x20 red marker in the top-left corner."""
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c={bg_color}:s=160x120:d={duration}:r=10,"
            "drawbox=x=0:y=0:w=40:h=20:color=red:t=fill",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(path),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    return path


def _find_red_marker_bbox(image: Image.Image) -> tuple[int, int, int, int]:
    pixels = image.load()
    assert pixels is not None
    reds = [
        (x, y)
        for x in range(image.width)
        for y in range(image.height)
        if pixels[x, y][0] > 180 and pixels[x, y][2] < 80
    ]
    assert reds, "expected red orientation marker pixels in extracted frame"
    xs = [x for x, _ in reds]
    ys = [y for _, y in reds]
    return min(xs), min(ys), max(xs), max(ys)


@pytest.mark.asyncio
async def test_m5_01_real_ffmpeg_attached_pic_exclusion_and_cover_only_rejection(
    tmp_path: Path,
) -> None:
    base = _make_corner_marker_mp4(tmp_path / "base.mp4", duration=2.0)
    cover = tmp_path / "cover.jpg"
    Image.new("RGB", (64, 64), (255, 0, 255)).save(cover, "JPEG")

    # Video containing a primary H.264 stream plus an MJPEG attached_pic cover stream.
    with_cover = tmp_path / "with_cover.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(base),
            "-i",
            str(cover),
            "-map",
            "0:v:0",
            "-map",
            "1:v:0",
            "-c:v:0",
            "copy",
            "-c:v:1",
            "mjpeg",
            "-disposition:v:1",
            "attached_pic",
            str(with_cover),
        ],
        check=True,
        capture_output=True,
    )

    before_fp = compute_file_fingerprint(with_cover)
    probe = await probe_video(with_cover)
    assert (probe.raw_width, probe.raw_height) == (160, 120)
    assert probe.duration_ms >= 1500
    assert probe.stream_index == 0

    extracted = await extract_frame_to_tmp(
        video_path=with_cover,
        stream_index=probe.stream_index,
        target_t_ms=1000,
        stream_start_ms=probe.stream_start_ms,
        tmp_jpg_path=tmp_path / "tmp" / "from_cover_video.jpg",
    )
    assert (extracted.width, extracted.height) == (160, 120)
    # Original source file remains strictly read-only.
    assert compute_file_fingerprint(with_cover) == before_fp

    # Audio-only MP4 with an attached_pic cover image MUST be rejected (no primary video stream).
    cover_only = tmp_path / "cover_only.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-t",
            "2",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=44100:cl=mono",
            "-i",
            str(cover),
            "-map",
            "0:a:0",
            "-map",
            "1:v:0",
            "-c:a",
            "aac",
            "-c:v",
            "mjpeg",
            "-disposition:v:0",
            "attached_pic",
            "-t",
            "2",
            str(cover_only),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    with pytest.raises(VideoProbeError):
        await probe_video(cover_only)


def test_m5_01_parse_ffprobe_disposition_variants_and_hms_duration_fallback() -> None:
    payload = {
        "format": {"start_time": "3.500"},
        "streams": [
            {
                "index": 0,
                "codec_type": "video",
                "width": 320,
                "height": 240,
                "disposition": {"attached_pic": "1", "default": "1"},
            },
            {
                "index": 1,
                "codec_type": "video",
                "width": 1280,
                "height": 720,
                "disposition": {"attached_pic": "0", "default": "0"},
                "tags": {"DURATION": "00:00:08.250000000", "rotate": "90"},
            },
        ],
    }
    probe = parse_ffprobe_output(payload)
    assert probe.stream_index == 1
    assert probe.stream_start_ms == 3500
    assert probe.duration_ms == 8250
    assert (probe.raw_width, probe.raw_height) == (1280, 720)
    assert probe.rotation_deg == 90


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("deg", "expected_size", "expected_corner"),
    [
        (0, (160, 120), "top-left"),
        (90, (120, 160), "bottom-left"),
        (180, (160, 120), "bottom-right"),
        (270, (120, 160), "top-right"),
    ],
)
async def test_m5_03_real_ffmpeg_all_four_rotations_bake_upright_pixels(
    tmp_path: Path,
    deg: int,
    expected_size: tuple[int, int],
    expected_corner: str,
) -> None:
    base = _make_corner_marker_mp4(tmp_path / f"base_{deg}.mp4", duration=2.0)
    rotated = tmp_path / f"rot_{deg}.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-display_rotation",
            str(deg),
            "-i",
            str(base),
            "-c",
            "copy",
            str(rotated),
        ],
        check=True,
        capture_output=True,
    )

    probe = await probe_video(rotated)
    assert (probe.raw_width, probe.raw_height) == (160, 120)
    assert probe.rotation_deg == deg

    extracted = await extract_frame_to_tmp(
        video_path=rotated,
        stream_index=probe.stream_index,
        target_t_ms=1000,
        stream_start_ms=probe.stream_start_ms,
        tmp_jpg_path=tmp_path / "tmp" / f"upright_{deg}.jpg",
    )
    assert (extracted.width, extracted.height) == expected_size

    with Image.open(extracted.tmp_path) as img:
        assert img.size == expected_size
        assert dict(img.getexif()) == {}
        x1, y1, x2, y2 = _find_red_marker_bbox(img)

    cx = (x1 + x2) / 2.0
    cy = (y1 + y2) / 2.0
    half_w = expected_size[0] / 2.0
    half_h = expected_size[1] / 2.0
    if expected_corner == "top-left":
        assert cx < half_w and cy < half_h
    elif expected_corner == "bottom-left":
        assert cx < half_w and cy > half_h
    elif expected_corner == "bottom-right":
        assert cx > half_w and cy > half_h
    elif expected_corner == "top-right":
        assert cx > half_w and cy < half_h


@pytest.mark.asyncio
async def test_m5_03_real_ffmpeg_nonzero_start_vfr_pts_normalization(tmp_path: Path) -> None:
    frames_dir = tmp_path / "vfr_src"
    frames_dir.mkdir()
    durations = [0.4, 1.1, 0.3, 1.4, 0.8]
    concat_lines: list[str] = []
    for idx, dur in enumerate(durations):
        fp = frames_dir / f"f{idx}.png"
        Image.new("RGB", (160, 120), (30 + idx * 50, 110, 220 - idx * 35)).save(fp)
        concat_lines.append(f"file '{fp}'")
        concat_lines.append(f"duration {dur}")
    concat_lines.append(f"file '{frames_dir / 'f4.png'}'")
    concat_txt = tmp_path / "concat.txt"
    concat_txt.write_text("\n".join(concat_lines), encoding="utf-8")

    vfr_ts = tmp_path / "vfr_nonzero.ts"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_txt),
            "-fps_mode",
            "vfr",
            "-output_ts_offset",
            "15.0",
            "-c:v",
            "libx264",
            "-g",
            "1",
            "-pix_fmt",
            "yuv420p",
            str(vfr_ts),
        ],
        check=True,
        capture_output=True,
    )

    probe = await probe_video(vfr_ts)
    assert probe.stream_start_ms >= 15000
    assert 3500 <= probe.duration_ms <= 5000

    pts_values: list[int] = []
    for target_ms in (200, 1200, 2200, 3500):
        extracted = await extract_frame_to_tmp(
            video_path=vfr_ts,
            stream_index=probe.stream_index,
            target_t_ms=target_ms,
            stream_start_ms=probe.stream_start_ms,
            tmp_jpg_path=tmp_path / "tmp" / f"vfr_{target_ms}.jpg",
        )
        assert (extracted.width, extracted.height) == (160, 120)
        assert extracted.actual_pts_ms is not None
        # Must be normalized relative to stream_start_ms (NOT >= 15000ms).
        assert 0 <= extracted.actual_pts_ms <= probe.duration_ms + 500
        pts_values.append(extracted.actual_pts_ms)

    assert pts_values == sorted(pts_values)
    assert pts_values[-1] > pts_values[0]


def test_m5_02_equal_length_same_mtime_content_swap_detected(tmp_path: Path) -> None:
    # 256 KiB file exercises head/mid/tail 64 KiB sample slices + full SHA-256 fallback.
    video_file = tmp_path / "clip.mp4"
    original_bytes = bytearray(b"A" * (256 * 1024))
    video_file.write_bytes(original_bytes)
    orig_fp = compute_file_fingerprint(video_file)
    orig_stat = os.stat(video_file)

    assert verify_source_unchanged(
        video_file,
        expected_dev=orig_fp.file_dev,
        expected_ino=orig_fp.file_ino,
        expected_size=orig_fp.file_size_bytes,
        expected_mtime_ns=orig_fp.mtime_ns,
        expected_sample_sha256=orig_fp.sample_sha256,
        expected_sha256=orig_fp.sha256,
    )

    # Touch mtime without changing bytes -> full SHA-256 fallback confirms unchanged.
    os.utime(video_file, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns + 5_000_000_000))
    assert verify_source_unchanged(
        video_file,
        expected_dev=orig_fp.file_dev,
        expected_ino=orig_fp.file_ino,
        expected_size=orig_fp.file_size_bytes,
        expected_mtime_ns=orig_fp.mtime_ns,
        expected_sample_sha256=orig_fp.sample_sha256,
        expected_sha256=orig_fp.sha256,
    )

    # Equal-length overwrite in middle slice + restore exact mtime_ns (same ino/size/mtime).
    swapped = bytearray(original_bytes)
    swapped[128 * 1024] = ord("Z")
    with video_file.open("r+b") as handle:
        handle.seek(0)
        handle.write(swapped)
    os.utime(video_file, ns=(orig_stat.st_atime_ns, orig_fp.mtime_ns))

    after_stat = take_stat_snapshot(video_file)
    assert after_stat == orig_fp.stat_snapshot
    # sample_sha256 detects the equal-size same-mtime swap and full sha256 confirms mismatch.
    assert not verify_source_unchanged(
        video_file,
        expected_dev=orig_fp.file_dev,
        expected_ino=orig_fp.file_ino,
        expected_size=orig_fp.file_size_bytes,
        expected_mtime_ns=orig_fp.mtime_ns,
        expected_sample_sha256=orig_fp.sample_sha256,
        expected_sha256=orig_fp.sha256,
    )
    assert not verify_post_extract_stat(
        video_file,
        orig_fp.stat_snapshot,
        expected_sample_sha256=orig_fp.sample_sha256,
    )


def test_m5_02_post_extract_stat_detects_atomic_replace_and_deletion(tmp_path: Path) -> None:
    target = tmp_path / "source.mp4"
    target.write_bytes(b"video-content-001")
    pre_stat = take_stat_snapshot(target)
    assert verify_post_extract_stat(target, pre_stat)

    # Atomic replace with same-length file changes inode -> detected immediately.
    replacement = tmp_path / "replacement.mp4"
    replacement.write_bytes(b"video-content-002")
    os.utime(replacement, ns=(os.stat(target).st_atime_ns, pre_stat.mtime_ns))
    os.replace(replacement, target)
    assert not verify_post_extract_stat(target, pre_stat)

    # Deletion -> detected cleanly without raising.
    target.unlink()
    assert not verify_post_extract_stat(target, pre_stat)


@pytest.mark.asyncio
async def test_m5_02_engine_detects_equal_size_same_mtime_swap_and_mid_extraction_swap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    video_root = tmp_path / "videos"
    video_root.mkdir()
    v_resumed = _make_corner_marker_mp4(
        video_root / "resumed.mp4", duration=2.0, bg_color="blue"
    )
    v_midswap = _make_corner_marker_mp4(
        video_root / "midswap.mp4", duration=2.0, bg_color="green"
    )
    v_healthy = _make_corner_marker_mp4(
        video_root / "healthy.mp4", duration=2.0, bg_color="purple"
    )

    # Record original fingerprint for v_resumed, then overwrite equal-size bytes + restore mtime.
    resumed_fp = compute_file_fingerprint(v_resumed)
    raw = bytearray(v_resumed.read_bytes())
    raw[0] ^= 0xFF
    with v_resumed.open("r+b") as handle:
        handle.seek(0)
        handle.write(raw)
    os.utime(v_resumed, ns=(os.stat(v_resumed).st_atime_ns, resumed_fp.mtime_ns))

    config = Config(data_dir=tmp_path / "data")
    config.prepare_directories()
    db = Database(config.database_path)
    try:
        migrate(db)
        snapshot = {
            "schema_version": 2,
            "plan_version": 1,
            "mode": "DETECTION",
            "frame_interval_sec": 2.0,
            "tile_mode": "FULL",
            "tile_overlap": 0.15,
            "batch_size": 8,
            "endpoints": [],
            "targets": [],
            "batch_plan": [],
        }
        now = "2026-01-01T00:00:00.000000Z"
        with db.write_tx() as conn:
            set_setting(conn, "allowed_video_roots", [str(video_root)])
            conn.execute(
                """
                INSERT INTO tasks (task_id, name, status, run_epoch, snapshot_json,
                                   endpoint_ids_json, created_at, updated_at)
                VALUES ('t_swap', 'swap test', 'PREPROCESSING', 1, ?, '[]', ?, ?)
                """,
                (json.dumps(snapshot), now, now),
            )
            # v1 already probed before pause; v2 will be swapped mid-extraction; v3 is healthy.
            conn.execute(
                """
                INSERT INTO videos (
                    video_id, task_id, sort_order, source_path,
                    file_dev, file_ino, file_size_bytes, mtime_ns,
                    sha256, sample_sha256, stream_index, stream_start_ms,
                    duration_ms, raw_width, raw_height, status, created_at, updated_at
                )
                VALUES ('v1', 't_swap', 0, ?, ?, ?, ?, ?, ?, ?, 0, 0, 2000, 160, 120,
                        'EXTRACTING', ?, ?)
                """,
                (
                    str(v_resumed),
                    resumed_fp.file_dev,
                    resumed_fp.file_ino,
                    resumed_fp.file_size_bytes,
                    resumed_fp.mtime_ns,
                    resumed_fp.sha256,
                    resumed_fp.sample_sha256,
                    now,
                    now,
                ),
            )
            conn.executemany(
                """
                INSERT INTO videos (video_id, task_id, sort_order, source_path, status,
                                    created_at, updated_at)
                VALUES (?, 't_swap', ?, ?, 'PENDING', ?, ?)
                """,
                [("v2", 1, str(v_midswap), now, now), ("v3", 2, str(v_healthy), now, now)],
            )

        real_extract = engine_module.extract_frame_to_tmp

        async def swap_mid_extract(*, video_path: Path, **kwargs):
            result = await real_extract(video_path=video_path, **kwargs)
            if video_path.name == "midswap.mp4":
                # Atomically replace source file while extraction finishes.
                replacement = video_root / "midswap_new.tmp"
                replacement.write_bytes(video_path.read_bytes())
                os.replace(replacement, video_path)
            return result

        monkeypatch.setattr(engine_module, "extract_frame_to_tmp", swap_mid_extract)

        engine = TaskEngine(config, db)
        try:
            still_running = await engine._run_preprocessing("t_swap", 1, snapshot)
            assert still_running is True
            with db.read_snapshot() as conn:
                statuses = dict(
                    conn.execute(
                        "SELECT video_id, status FROM videos WHERE task_id = 't_swap'"
                    ).fetchall()
                )
                assert statuses == {
                    "v1": "SOURCE_CHANGED",
                    "v2": "SOURCE_CHANGED",
                    "v3": "DONE",
                }
                retained = conn.execute(
                    "SELECT video_id FROM frames WHERE task_id = 't_swap' "
                    "AND preprocess_status = 'RETAINED'"
                ).fetchall()
                assert [r["video_id"] for r in retained] == ["v3"]
            # Mid-extraction temp file for swapped v2 was cleaned up.
            assert list(config.tmp_dir.iterdir()) == []
        finally:
            await engine.shutdown()
    finally:
        db.close()


@pytest.mark.asyncio
async def test_m5_03_enospc_cleans_tmp_in_extract_and_persist(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tmp_jpg = tmp_path / "tmp" / "enospc_frame.jpg"

    class FakeEnospcProc:
        returncode = 1

        async def communicate(self) -> tuple[bytes, bytes]:
            tmp_jpg.write_bytes(b"partial-jpeg")
            return b"", b"av_interleaved_write_frame(): No space left on device\n"

    async def fake_exec(*_args, **_kwargs):
        return FakeEnospcProc()

    monkeypatch.setattr(extractor_module.asyncio, "create_subprocess_exec", fake_exec)
    with pytest.raises(OSError) as exc_info:
        await extract_frame_to_tmp(
            video_path=tmp_path / "v.mp4",
            stream_index=0,
            target_t_ms=500,
            stream_start_ms=0,
            tmp_jpg_path=tmp_jpg,
        )
    assert exc_info.value.errno == errno.ENOSPC
    assert not tmp_jpg.exists()

    # persist_frame_immutable fsync -> chmod 0o444 -> os.replace; cleans tmp on ENOSPC.
    tmp_ok = tmp_path / "tmp" / "valid.jpg"
    Image.new("RGB", (16, 16), (10, 20, 30)).save(tmp_ok, "JPEG")
    dest_ok = tmp_path / "frames" / "task_1" / build_frame_filename("deadbeef00000000", 1, 500)

    call_order: list[str] = []
    real_fsync = os.fsync
    real_chmod = os.chmod
    real_replace = os.replace

    def traced_fsync(fd: int) -> None:
        call_order.append("fsync")
        real_fsync(fd)

    def traced_chmod(path: Path | str, mode: int) -> None:
        call_order.append(f"chmod:{oct(mode)}")
        real_chmod(path, mode)

    def traced_replace(src: Path | str, dst: Path | str) -> None:
        call_order.append("replace")
        real_replace(src, dst)

    monkeypatch.setattr(extractor_module.os, "fsync", traced_fsync)
    monkeypatch.setattr(extractor_module.os, "chmod", traced_chmod)
    monkeypatch.setattr(extractor_module.os, "replace", traced_replace)

    persist_frame_immutable(tmp_ok, dest_ok)
    assert call_order == ["fsync", "chmod:0o444", "replace"]
    assert not tmp_ok.exists()
    assert stat.S_IMODE(os.stat(dest_ok).st_mode) == 0o444

    # ENOSPC during persist cleans up tmp_jpg without leaving orphan residue.
    tmp_full = tmp_path / "tmp" / "disk_full.jpg"
    Image.new("RGB", (16, 16), (10, 20, 30)).save(tmp_full, "JPEG")

    def fail_fsync(_fd: int) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(extractor_module.os, "fsync", fail_fsync)
    with pytest.raises(OSError) as persist_exc:
        persist_frame_immutable(tmp_full, tmp_path / "frames" / "task_1" / "never.jpg")
    assert persist_exc.value.errno == errno.ENOSPC
    assert not tmp_full.exists()


@pytest.mark.asyncio
async def test_m5_03_validation_and_corrupt_jpeg_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValueError):
        compute_sample_timestamps_ms(0, 2.0)
    with pytest.raises(ValueError):
        compute_sample_timestamps_ms(True, 2.0)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        compute_sample_timestamps_ms(1000, False)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        await extract_frame_to_tmp(
            video_path=tmp_path / "v.mp4",
            stream_index=-1,
            target_t_ms=0,
            stream_start_ms=0,
            tmp_jpg_path=tmp_path / "x.jpg",
        )
    with pytest.raises(ValueError):
        await extract_frame_to_tmp(
            video_path=tmp_path / "v.mp4",
            stream_index=0,
            target_t_ms=-10,
            stream_start_ms=0,
            tmp_jpg_path=tmp_path / "x.jpg",
        )

    assert parse_showinfo_pts_ms("[Parsed_showinfo_0] pts_time:nan", 0) is None

    # Corrupt output JPEG must be rejected and unlinked.
    bad_tmp = tmp_path / "tmp" / "corrupt.jpg"

    class FakeCorruptProc:
        returncode = 0

        async def communicate(self) -> tuple[bytes, bytes]:
            bad_tmp.write_bytes(b"not-a-valid-jpeg")
            return b"", b"[Parsed_showinfo_0] n:0 pts:100 pts_time:1.0\n"

    async def fake_corrupt_exec(*_args, **_kwargs):
        return FakeCorruptProc()

    monkeypatch.setattr(extractor_module.asyncio, "create_subprocess_exec", fake_corrupt_exec)
    with pytest.raises(FrameExtractionError):
        await extract_frame_to_tmp(
            video_path=tmp_path / "v.mp4",
            stream_index=0,
            target_t_ms=1000,
            stream_start_ms=0,
            tmp_jpg_path=bad_tmp,
        )
    assert not bad_tmp.exists()
