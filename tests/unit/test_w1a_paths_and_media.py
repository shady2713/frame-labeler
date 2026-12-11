"""Unit tests for M2-01 path security and M5-01/M5-02/M5-03 media probe & extraction."""

from __future__ import annotations

import asyncio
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
from frame_labeler.media import video_probe as probe_module
from frame_labeler.media.extractor import (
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
    verify_source_unchanged,
)
from frame_labeler.scheduler import engine as engine_module
from frame_labeler.scheduler.engine import TaskEngine
from frame_labeler.security.paths import (
    PathAccessDenied,
    collect_video_paths,
    validate_path_in_roots,
    validate_video_file,
)


def _generate_synthetic_mp4(path: Path, *, duration: float = 4.0, size: str = "160x120") -> Path:
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"testsrc=duration={duration}:size={size}:rate=10",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(path),
        ],
        check=True,
        capture_output=True,
    )
    return path


def test_m2_01_empty_whitelist_rejects_all_paths(tmp_path: Path) -> None:
    video = tmp_path / "sample.mp4"
    video.write_bytes(b"dummy")
    with pytest.raises(PathAccessDenied):
        validate_path_in_roots(video, [])
    with pytest.raises(PathAccessDenied):
        collect_video_paths([video], [])


def test_m2_01_blocks_parent_traversal_and_symlink_escape(tmp_path: Path) -> None:
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()

    safe_video = allowed / "drone.MP4"
    safe_video.write_bytes(b"ok")
    secret_video = outside / "secret.mp4"
    secret_video.write_bytes(b"secret")

    # Direct '..' traversal escapes allowed root -> 403 PathAccessDenied.
    traversal = allowed / ".." / "outside" / "secret.mp4"
    with pytest.raises(PathAccessDenied):
        validate_path_in_roots(traversal, [allowed])

    # Symlink inside allowed root pointing outside -> 403 PathAccessDenied.
    escaping_link = allowed / "escape.mp4"
    escaping_link.symlink_to(secret_video)
    with pytest.raises(PathAccessDenied):
        validate_video_file(escaping_link, [allowed])
    with pytest.raises(PathAccessDenied):
        collect_video_paths([escaping_link], [allowed])

    # Broken symlink pointing outside allowed root must STILL be rejected as PathAccessDenied.
    dangling_escape = allowed / "dangling.mp4"
    dangling_escape.symlink_to(outside / "missing.mp4")
    with pytest.raises(PathAccessDenied):
        validate_video_file(dangling_escape, [allowed])

    # Directory scan returns safe_video, ignores non-videos and escaping symlinks, avoids cycles.
    (allowed / "notes.txt").write_text("not video", encoding="utf-8")
    loop_link = allowed / "self_loop"
    loop_link.symlink_to(allowed)
    collected = collect_video_paths([allowed], [allowed])
    assert collected == [safe_video.resolve()]


def test_m5_01_ffprobe_excludes_attached_pic_and_reads_rotation() -> None:
    payload = {
        "format": {"duration": "12.5", "start_time": "1.25"},
        "streams": [
            {
                "index": 0,
                "codec_type": "video",
                "width": 640,
                "height": 480,
                "disposition": {"attached_pic": 1, "default": 1},
            },
            {
                "index": 1,
                "codec_type": "audio",
            },
            {
                "index": 2,
                "codec_type": "video",
                "width": 1920,
                "height": 1080,
                "start_time": "2.500",
                "duration": "10.000",
                "avg_frame_rate": "30000/1001",
                "disposition": {"attached_pic": 0, "default": 1},
                "side_data_list": [{"side_data_type": "Display Matrix", "rotation": -90}],
            },
        ],
    }
    result = parse_ffprobe_output(payload)
    assert result.stream_index == 2
    assert result.stream_start_ms == 2500
    assert result.duration_ms == 10000
    assert (result.raw_width, result.raw_height) == (1920, 1080)
    assert result.rotation_deg == 270
    assert result.fps is not None and abs(result.fps - 29.97) < 0.01

    with pytest.raises(VideoProbeError):
        parse_ffprobe_output({"streams": [payload["streams"][0]], "format": {}})


def test_m5_03_uniform_timestamp_formula_and_unknown_pts_never_forged() -> None:
    # 6s / 2s -> count=3, midpoints at 1s, 3s, 5s.
    assert compute_sample_timestamps_ms(6000, 2.0) == [1000, 3000, 5000]
    # Short video (< interval) -> count=1, midpoint at duration / 2.
    assert compute_sample_timestamps_ms(1200, 5.0) == [600]

    # Valid showinfo PTS subtracts stream_start_ms, including scientific notation from %.6g.
    stderr_ok = "[Parsed_showinfo_0 @ 0x1] n:0 pts:135000 pts_time:15.500 fmt:yuv420p"
    assert parse_showinfo_pts_ms(stderr_ok, stream_start_ms=11400) == 4100
    stderr_sci_small = "[Parsed_showinfo_0 @ 0x1] n:0 pts:1 pts_time:1.11111e-05 duration:1"
    assert parse_showinfo_pts_ms(stderr_sci_small, stream_start_ms=0) == 0
    stderr_sci_large = "[Parsed_showinfo_0 @ 0x1] n:0 pts:1 pts_time:1.25e+01"
    assert parse_showinfo_pts_ms(stderr_sci_large, stream_start_ms=500) == 12000

    # Missing, NOPTS, or malformed showinfo returns None (never forged to target_t_ms).
    nopts_line = "[Parsed_showinfo_0 @ 0x1] n:0 pts:NOPTS pts_time:NOPTS"
    assert parse_showinfo_pts_ms(nopts_line, 0) is None
    assert parse_showinfo_pts_ms("[Parsed_showinfo_0 @ 0x1] pts_time:12abc ", 0) is None
    assert parse_showinfo_pts_ms("ffmpeg finished without showinfo", 0) is None


@pytest.mark.asyncio
async def test_m5_01_02_03_real_ffmpeg_rotation_pts_readonly_and_immutable(tmp_path: Path) -> None:
    src = _generate_synthetic_mp4(tmp_path / "src.mp4", duration=4.0, size="160x120")

    # Create a 90-degree Display Matrix rotated MP4.
    rotated = tmp_path / "rotated90.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-display_rotation",
            "90",
            "-i",
            str(src),
            "-c",
            "copy",
            str(rotated),
        ],
        check=True,
        capture_output=True,
    )

    # Record original fingerprint to prove strict read-only handling.
    before_fp = compute_file_fingerprint(rotated)
    probe = await probe_video(rotated)
    assert (probe.raw_width, probe.raw_height) == (160, 120)
    assert probe.rotation_deg == 90

    tmp_jpg = tmp_path / "tmp" / "frame.jpg"
    extracted = await extract_frame_to_tmp(
        video_path=rotated,
        stream_index=probe.stream_index,
        target_t_ms=2000,
        stream_start_ms=probe.stream_start_ms,
        tmp_jpg_path=tmp_jpg,
    )
    # Rotation baked into upright (120, 160) pixels with stripped EXIF.
    assert (extracted.width, extracted.height) == (120, 160)
    assert extracted.actual_pts_ms is not None
    assert abs(extracted.actual_pts_ms - 2000) <= 250
    with Image.open(extracted.tmp_path) as img:
        assert img.size == (120, 160)
        assert dict(img.getexif()) == {}

    # Immutable persistence: 0444 permissions and canonical filename.
    dest_name = build_frame_filename(before_fp.sha256, 7, 2000)
    assert dest_name == f"{before_fp.sha256[:8]}_7_t2000.jpg"
    dest = tmp_path / "frames" / "task_1" / dest_name
    persist_frame_immutable(extracted.tmp_path, dest)
    assert not extracted.tmp_path.exists()
    assert dest.is_file()
    assert stat.S_IMODE(os.stat(dest).st_mode) == 0o444

    # Original video file was strictly read-only.
    after_fp = compute_file_fingerprint(rotated)
    assert before_fp == after_fp

    # Non-zero stream_start_ms video (MPEG-TS offset by 10s).
    offset_ts = tmp_path / "offset.ts"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=4:size=160x120:rate=10",
            "-output_ts_offset",
            "10.0",
            "-c:v",
            "mpeg2video",
            str(offset_ts),
        ],
        check=True,
        capture_output=True,
    )
    ts_probe = await probe_video(offset_ts)
    assert ts_probe.stream_start_ms >= 9000
    ts_extracted = await extract_frame_to_tmp(
        video_path=offset_ts,
        stream_index=ts_probe.stream_index,
        target_t_ms=2000,
        stream_start_ms=ts_probe.stream_start_ms,
        tmp_jpg_path=tmp_path / "tmp" / "ts_frame.jpg",
    )
    assert ts_extracted.actual_pts_ms is not None
    # Normalized relative to stream_start_ms (around ~2000-3000ms, NOT >= 10000ms).
    assert 0 <= ts_extracted.actual_pts_ms < 6000

    # Source change detection catches modified video content.
    assert verify_source_unchanged(
        src,
        expected_dev=compute_file_fingerprint(src).file_dev,
        expected_ino=compute_file_fingerprint(src).file_ino,
        expected_size=compute_file_fingerprint(src).file_size_bytes,
        expected_mtime_ns=compute_file_fingerprint(src).mtime_ns,
        expected_sample_sha256=compute_file_fingerprint(src).sample_sha256,
        expected_sha256=compute_file_fingerprint(src).sha256,
    )
    fp_orig = compute_file_fingerprint(src)
    src.write_bytes(b"replaced-video-content")
    assert not verify_source_unchanged(
        src,
        expected_dev=fp_orig.file_dev,
        expected_ino=fp_orig.file_ino,
        expected_size=fp_orig.file_size_bytes,
        expected_mtime_ns=fp_orig.mtime_ns,
        expected_sample_sha256=fp_orig.sample_sha256,
        expected_sha256=fp_orig.sha256,
    )


def test_m5_03_reserve_frame_reuses_frame_id_on_retry(tmp_path: Path) -> None:
    config = Config(data_dir=tmp_path / "data")
    config.prepare_directories()
    db = Database(config.database_path)
    try:
        migrate(db)
        with db.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO tasks (task_id, name, status, snapshot_json, endpoint_ids_json,
                                   created_at, updated_at)
                VALUES ('t1', 'task', 'PREPROCESSING', '{}', '[]',
                        '2026-01-01T00:00:00.000000Z', '2026-01-01T00:00:00.000000Z')
                """
            )
            conn.execute(
                """
                INSERT INTO videos (video_id, task_id, sort_order, source_path, status,
                                    created_at, updated_at)
                VALUES ('v1', 't1', 0, '/x.mp4', 'EXTRACTING',
                        '2026-01-01T00:00:00.000000Z', '2026-01-01T00:00:00.000000Z')
                """
            )

        engine = TaskEngine(config, db)
        sha = "abcdef1234567890"
        fid1, fname1, st1 = engine._reserve_or_reuse_frame(
            task_id="t1",
            video_id="v1",
            video_sha256=sha,
            frame_index_in_video=0,
            target_t_ms=1000,
        )
        assert st1 == "PENDING"
        assert fname1 == f"abcdef12_{fid1}_t1000.jpg"

        engine._record_frame_extract_failure("v1", fid1, 0)

        # Retry reuses the exact same frame_id without hitting UNIQUE(video_id, frame_index).
        fid2, fname2, st2 = engine._reserve_or_reuse_frame(
            task_id="t1",
            video_id="v1",
            video_sha256=sha,
            frame_index_in_video=0,
            target_t_ms=1000,
        )
        assert fid2 == fid1
        assert fname2 == fname1
        assert st2 == "EXTRACT_FAILED"
    finally:
        db.close()


@pytest.mark.asyncio
async def test_m5_03_cancellation_kills_ffmpeg_and_ffprobe_subprocesses_and_cleans_tmp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []

    class FakeProc:
        def __init__(self, label: str, tmp_file: Path | None = None) -> None:
            self.label = label
            self.tmp_file = tmp_file
            self.returncode: int | None = None
            self.started = asyncio.Event()
            self.killed = False

        async def communicate(self) -> tuple[bytes, bytes]:
            if self.killed:
                events.append(f"{self.label}:reaped")
                return b"", b""
            if self.tmp_file is not None:
                self.tmp_file.write_bytes(b"partial-tmp")
            self.started.set()
            await asyncio.sleep(60)
            return b"", b""

        def kill(self) -> None:
            self.killed = True
            self.returncode = -9
            events.append(f"{self.label}:killed")

    tmp_jpg = tmp_path / "tmp" / "cancel.jpg"
    extract_proc = FakeProc("ffmpeg", tmp_jpg)

    async def fake_exec_ffmpeg(*_args, **_kwargs):
        return extract_proc

    monkeypatch.setattr(extractor_module.asyncio, "create_subprocess_exec", fake_exec_ffmpeg)
    task = asyncio.create_task(
        extract_frame_to_tmp(
            video_path=tmp_path / "v.mp4",
            stream_index=0,
            target_t_ms=1000,
            stream_start_ms=0,
            tmp_jpg_path=tmp_jpg,
        )
    )
    await extract_proc.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert extract_proc.killed is True
    assert not tmp_jpg.exists()
    assert "ffmpeg:killed" in events and "ffmpeg:reaped" in events

    probe_proc = FakeProc("ffprobe")

    async def fake_exec_ffprobe(*_args, **_kwargs):
        return probe_proc

    monkeypatch.setattr(probe_module.asyncio, "create_subprocess_exec", fake_exec_ffprobe)
    ptask = asyncio.create_task(probe_video(tmp_path / "v.mp4"))
    await probe_proc.started.wait()
    ptask.cancel()
    with pytest.raises(asyncio.CancelledError):
        await ptask
    assert probe_proc.killed is True
    assert "ffprobe:killed" in events and "ffprobe:reaped" in events


@pytest.mark.asyncio
async def test_m5_02_pre_stat_oserror_marks_video_source_changed_without_failing_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    video_root = tmp_path / "videos"
    video_root.mkdir()
    v1 = _generate_synthetic_mp4(video_root / "v1.mp4", duration=2.0, size="160x120")
    v2 = _generate_synthetic_mp4(video_root / "v2.mp4", duration=2.0, size="192x120")

    config = Config(data_dir=tmp_path / "data")
    config.prepare_directories()
    db = Database(config.database_path)
    try:
        migrate(db)
        with db.write_tx() as conn:
            set_setting(conn, "allowed_video_roots", [str(video_root)])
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
            conn.execute(
                """
                INSERT INTO tasks (task_id, name, status, run_epoch, snapshot_json,
                                   endpoint_ids_json, created_at, updated_at)
                VALUES ('t_stat', 'stat race', 'PREPROCESSING', 1, ?, '[]',
                        '2026-01-01T00:00:00.000000Z', '2026-01-01T00:00:00.000000Z')
                """,
                (json.dumps(snapshot),),
            )
            conn.executemany(
                """
                INSERT INTO videos (video_id, task_id, sort_order, source_path, status,
                                    created_at, updated_at)
                VALUES (?, 't_stat', ?, ?, 'PENDING',
                        '2026-01-01T00:00:00.000000Z', '2026-01-01T00:00:00.000000Z')
                """,
                [("v1", 0, str(v1)), ("v2", 1, str(v2))],
            )

        real_take_stat = engine_module.take_stat_snapshot

        def flaky_take_stat(path: Path):
            if path.name == "v1.mp4":
                raise FileNotFoundError("vanished between verify and stat")
            return real_take_stat(path)

        monkeypatch.setattr(engine_module, "take_stat_snapshot", flaky_take_stat)
        engine = TaskEngine(config, db)
        try:
            still_running = await engine._run_preprocessing("t_stat", 1, snapshot)
            assert still_running is True
            with db.read_snapshot() as conn:
                statuses = dict(
                    conn.execute(
                        "SELECT video_id, status FROM videos WHERE task_id = 't_stat'"
                    ).fetchall()
                )
                assert statuses == {"v1": "SOURCE_CHANGED", "v2": "DONE"}
        finally:
            await engine.shutdown()
    finally:
        db.close()
