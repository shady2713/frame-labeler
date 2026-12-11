"""Comprehensive regression tests for GitHub Issues Partition B (#8, #9 media, #29)."""

from __future__ import annotations

import base64
import errno
import importlib.util
import io
import json
import os
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import ModuleType
from typing import Any

import pytest
from PIL import Image

from frame_labeler.inference.guardrails import (
    GuardrailConfig,
    TileRegion,
    build_tile_regions,
    evaluate_detection_batch,
)
from frame_labeler.inference.openai_client import prepare_tile_image_url
from frame_labeler.inference.parsers import (
    JsonBboxParser,
    JsonClassificationParser,
    ParserError,
    WeVisOneTokenParser,
    get_parser,
)
from frame_labeler.media import video_probe as video_probe_module
from frame_labeler.media.extractor import compute_sample_timestamps_ms, extract_frame_to_tmp
from frame_labeler.media.video_probe import (
    SourceCheckResult,
    VideoProbeError,
    compute_file_fingerprint,
    parse_ffprobe_output,
    probe_video,
    take_stat_snapshot,
    verify_post_extract_stat,
    verify_post_extract_status,
    verify_source_and_snapshot,
    verify_source_status,
    verify_source_unchanged,
)

ROOT = Path(__file__).resolve().parents[2]
PROBE_SCRIPT = ROOT / "scripts" / "phase0_probe_model.py"
SAMPLE_IMAGE = ROOT / "tests" / "fixtures" / "phase0_model" / "single_small_target.png"


def _load_phase0_probe_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("phase0_probe_model_gh_b", PROBE_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _start_mock_openai_server(
    respond: Any,
) -> tuple[str, list[dict[str, Any]], ThreadingHTTPServer, Thread]:
    requests: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            req = {
                "path": self.path,
                "headers": dict(self.headers.items()),
                "body": body,
                "payload": json.loads(body),
            }
            requests.append(req)
            status, response = respond(len(requests) - 1, req)
            data = json.dumps(response, ensure_ascii=True).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    return f"http://127.0.0.1:{server.server_port}/v1", requests, server, thread


def _run_probe_cli(tmp_path: Path, *args: object, base_url: str, prefix: str = "probe") -> tuple:
    output = tmp_path / prefix
    cmd = [
        sys.executable,
        "-B",
        str(PROBE_SCRIPT),
        "--output-prefix",
        str(output),
        "--base-url",
        base_url,
        *map(str, args),
    ]
    res = subprocess.run(
        cmd,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    raw_json = output.with_suffix(".json").read_bytes()
    raw_md = output.with_suffix(".md").read_bytes()
    assert b"\r" not in raw_json + raw_md
    return json.loads(raw_json), raw_md.decode("utf-8")


# ---------------------------------------------------------------------------
# Issue #8: MKV with shorter video stream than audio track uses video duration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gh8_real_ffmpeg_mkv_short_video_long_audio_uses_video_stream_duration(
    tmp_path: Path,
) -> None:
    mkv_path = tmp_path / "short_video_long_audio.mkv"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=4:size=160x120:rate=10",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=44100:cl=mono",
            "-t",
            "12",
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(mkv_path),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )

    # Confirm the synthesized MKV actually reproduces the ffprobe condition from #8.
    raw_probe = json.loads(
        subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                str(mkv_path),
            ],
            text=True,
            timeout=15,
        )
    )
    assert float(raw_probe["format"]["duration"]) >= 11.5
    video_streams = [s for s in raw_probe["streams"] if s.get("codec_type") == "video"]
    assert len(video_streams) == 1
    assert video_streams[0].get("duration") is None
    assert "DURATION" in (video_streams[0].get("tags") or {})

    probe = await probe_video(mkv_path)
    assert 3800 <= probe.duration_ms <= 4200, f"expected ~4000 ms, got {probe.duration_ms}"
    assert (probe.raw_width, probe.raw_height) == (160, 120)

    timestamps = compute_sample_timestamps_ms(probe.duration_ms, 1.0)
    assert len(timestamps) == 4
    assert all(0 < ts < 4000 for ts in timestamps)

    # Every scheduled timestamp must extract a real upright frame cleanly.
    for idx, ts_ms in enumerate(timestamps):
        extracted = await extract_frame_to_tmp(
            video_path=mkv_path,
            stream_index=probe.stream_index,
            target_t_ms=ts_ms,
            stream_start_ms=probe.stream_start_ms,
            tmp_jpg_path=tmp_path / "tmp" / f"mkv_frame_{idx}.jpg",
        )
        assert (extracted.width, extracted.height) == (160, 120)


def test_gh8_parse_ffprobe_duration_precedence_and_tag_variants() -> None:
    def _base_stream(**overrides: Any) -> dict[str, Any]:
        stream: dict[str, Any] = {
            "index": 0,
            "codec_type": "video",
            "width": 640,
            "height": 480,
            "disposition": {"attached_pic": 0, "default": 1},
        }
        stream.update(overrides)
        return stream

    # 1. Primary stream.duration takes highest priority over stream.tags and format.duration.
    res_stream = parse_ffprobe_output(
        {
            "format": {"duration": "12.023", "tags": {"DURATION": "00:00:15.000"}},
            "streams": [
                _base_stream(duration="3.250", tags={"DURATION": "00:00:04.000"}),
            ],
        }
    )
    assert res_stream.duration_ms == 3250

    # 2. stream.tags DURATION (case-insensitive & language-suffixed) beats format.duration.
    for tag_dict, expected_ms in (
        ({"DURATION": "00:00:04.000000000"}, 4000),
        ({"duration": "00:00:04.500"}, 4500),
        ({"Duration": "00:00:05.250"}, 5250),
        ({"DURATION-eng": "00:00:04.125"}, 4125),
        ({"duration-und": "00:00:06.000"}, 6000),
        ({"DURATION": "1e308:00:00", "DURATION-eng": "00:00:04.200"}, 4200),
        ({"DURATION": "4.75"}, 4750),
    ):
        res_tag = parse_ffprobe_output(
            {
                "format": {"duration": "12.023"},
                "streams": [_base_stream(tags=tag_dict)],
            }
        )
        assert res_tag.duration_ms == expected_ms

    # 3. format.duration is used when stream.duration & stream.tags are absent or invalid.
    res_fmt = parse_ffprobe_output(
        {
            "format": {"duration": "9.500", "tags": {"DURATION": "00:00:20.000"}},
            "streams": [
                _base_stream(
                    duration="N/A",
                    tags={"DURATION": "00:00:00.000", "DURATION-eng": "1e307"},
                )
            ],
        }
    )
    assert res_fmt.duration_ms == 9500

    # 4. format.tags DURATION (and DURATION-<lang>) is final fallback.
    res_fmt_tag = parse_ffprobe_output(
        {
            "format": {"duration": "0", "tags": {"DURATION-eng": "00:00:07.800"}},
            "streams": [_base_stream()],
        }
    )
    assert res_fmt_tag.duration_ms == 7800

    # 5. All non-positive / non-finite / malformed durations raise VideoProbeError.
    for bad_payload in (
        {"format": {"duration": "0"}, "streams": [_base_stream(duration="-2.0")]},
        {
            "format": {"duration": "1e307"},
            "streams": [_base_stream(tags={"DURATION": "1e308:0:0"})],
        },
        {"format": {"tags": {"DURATION": "NaN"}}, "streams": [_base_stream()]},
        {"format": {}, "streams": [_base_stream(tags={"DURATION-": "00:00:04.000"})]},
    ):
        with pytest.raises(VideoProbeError):
            parse_ffprobe_output(bad_payload)


# ---------------------------------------------------------------------------
# Issue #9 (Media Layer): Distinguish confirmed source change vs transient I/O
# ---------------------------------------------------------------------------


def test_gh9_verify_source_status_unchanged_and_mtime_touch(tmp_path: Path) -> None:
    video_file = tmp_path / "clip.mp4"
    video_file.write_bytes(b"frame-data-" * 16384)
    fp = compute_file_fingerprint(video_file)

    res = verify_source_status(
        video_file,
        expected_dev=fp.file_dev,
        expected_ino=fp.file_ino,
        expected_size=fp.file_size_bytes,
        expected_mtime_ns=fp.mtime_ns,
        expected_sample_sha256=fp.sample_sha256,
        expected_sha256=fp.sha256,
    )
    assert res == SourceCheckResult(status="UNCHANGED", snapshot=fp.stat_snapshot, error=None)

    # Touch mtime without modifying content -> full SHA-256 fallback confirms UNCHANGED.
    st_now = os.stat(video_file)
    os.utime(video_file, ns=(st_now.st_atime_ns, st_now.st_mtime_ns + 3_000_000_000))
    res_touched = verify_source_status(
        video_file,
        expected_dev=fp.file_dev,
        expected_ino=fp.file_ino,
        expected_size=fp.file_size_bytes,
        expected_mtime_ns=fp.mtime_ns,
        expected_sample_sha256=fp.sample_sha256,
        expected_sha256=fp.sha256,
    )
    assert res_touched.status == "UNCHANGED"
    assert res_touched.snapshot == take_stat_snapshot(video_file)
    assert res_touched.error is None


def test_gh9_verify_source_status_confirmed_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    video_file = tmp_path / "source.mp4"
    original_bytes = bytearray(b"X" * (256 * 1024))
    video_file.write_bytes(original_bytes)
    fp = compute_file_fingerprint(video_file)

    kwargs = {
        "expected_dev": fp.file_dev,
        "expected_ino": fp.file_ino,
        "expected_size": fp.file_size_bytes,
        "expected_mtime_ns": fp.mtime_ns,
        "expected_sample_sha256": fp.sample_sha256,
        "expected_sha256": fp.sha256,
    }

    # 1. Missing file (ENOENT) -> CHANGED.
    missing = tmp_path / "missing.mp4"
    res_missing = verify_source_status(missing, **kwargs)
    assert res_missing.status == "CHANGED"
    assert res_missing.snapshot is None
    assert res_missing.error

    # 2. ENOTDIR (regular file used as parent directory) -> CHANGED.
    res_enotdir = verify_source_status(video_file / "child.mp4", **kwargs)
    assert res_enotdir.status == "CHANGED"
    assert res_enotdir.snapshot is None

    # 3. Symlink detected via lstat -> CHANGED.
    link = tmp_path / "link.mp4"
    os.symlink(video_file, link)
    res_link = verify_source_status(link, **kwargs)
    assert res_link.status == "CHANGED"
    assert res_link.snapshot is None

    # 4. Non-regular file (directory) -> CHANGED.
    subdir = tmp_path / "dir_not_file.mp4"
    subdir.mkdir()
    res_dir = verify_source_status(subdir, **kwargs)
    assert res_dir.status == "CHANGED"
    assert res_dir.snapshot is None

    # 5. ELOOP from O_NOFOLLOW race -> CHANGED.
    def raise_eloop(_path: Path) -> Any:
        raise OSError(errno.ELOOP, "Too many levels of symbolic links")

    monkeypatch.setattr(video_probe_module, "_open_regular_nofollow", raise_eloop)
    res_eloop = verify_source_status(video_file, **kwargs)
    assert res_eloop.status == "CHANGED"
    assert res_eloop.snapshot is None
    monkeypatch.undo()

    # 6. FileNotFoundError without explicit errno -> CHANGED.
    def raise_fnf(_path: Path) -> Any:
        raise FileNotFoundError("vanished without errno")

    monkeypatch.setattr(video_probe_module, "_lstat_regular_snapshot", raise_fnf)
    res_fnf = verify_source_status(video_file, **kwargs)
    assert res_fnf.status == "CHANGED"
    assert res_fnf.snapshot is None
    monkeypatch.undo()

    # 7. Equal-length same-mtime content swap -> CHANGED.
    swapped = bytearray(original_bytes)
    swapped[128 * 1024] = ord("Q")
    with video_file.open("r+b") as handle:
        handle.seek(0)
        handle.write(swapped)
    os.utime(video_file, ns=(os.stat(video_file).st_atime_ns, fp.mtime_ns))
    res_swapped = verify_source_status(video_file, **kwargs)
    assert res_swapped.status == "CHANGED"
    assert res_swapped.snapshot is None
    assert verify_source_and_snapshot(video_file, **kwargs) is None
    assert verify_source_unchanged(video_file, **kwargs) is False


@pytest.mark.parametrize(
    "transient_errno",
    [
        errno.EIO,
        errno.ESTALE,
        errno.EACCES,
        errno.EPERM,
        errno.EBUSY,
        errno.EAGAIN,
        errno.ETIMEDOUT,
        errno.ENXIO,
        errno.ENODEV,
        errno.ENETDOWN,
        errno.EHOSTUNREACH,
    ],
)
def test_gh9_verify_source_status_transient_io_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    transient_errno: int,
) -> None:
    video_file = tmp_path / "nas_clip.mp4"
    video_file.write_bytes(b"M" * (128 * 1024))
    fp = compute_file_fingerprint(video_file)
    kwargs = {
        "expected_dev": fp.file_dev,
        "expected_ino": fp.file_ino,
        "expected_size": fp.file_size_bytes,
        "expected_mtime_ns": fp.mtime_ns,
        "expected_sample_sha256": fp.sample_sha256,
        "expected_sha256": fp.sha256,
    }

    # 1. Transient error during lstat.
    def fail_lstat(_path: Path) -> Any:
        raise OSError(transient_errno, os.strerror(transient_errno))

    monkeypatch.setattr(video_probe_module, "_lstat_regular_snapshot", fail_lstat)
    res_lstat = verify_source_status(video_file, **kwargs)
    assert res_lstat.status == "IO_ERROR"
    assert res_lstat.snapshot is None
    assert res_lstat.error is not None and os.strerror(transient_errno) in res_lstat.error
    assert verify_source_and_snapshot(video_file, **kwargs) is None
    assert verify_source_unchanged(video_file, **kwargs) is False
    monkeypatch.undo()

    # 2. Transient error during open.
    def fail_open(_path: Path) -> Any:
        raise OSError(transient_errno, os.strerror(transient_errno))

    monkeypatch.setattr(video_probe_module, "_open_regular_nofollow", fail_open)
    res_open = verify_source_status(video_file, **kwargs)
    assert res_open.status == "IO_ERROR"
    assert res_open.snapshot is None
    assert res_open.error is not None and os.strerror(transient_errno) in res_open.error
    monkeypatch.undo()

    # 3. Transient error during sample hashing read.
    def fail_sample_read(_handle: Any, _file_size: int) -> str:
        raise OSError(transient_errno, os.strerror(transient_errno))

    monkeypatch.setattr(video_probe_module, "_sample_sha256_from_handle", fail_sample_read)
    res_read = verify_source_status(video_file, **kwargs)
    assert res_read.status == "IO_ERROR"
    assert res_read.snapshot is None
    assert res_read.error is not None and os.strerror(transient_errno) in res_read.error
    monkeypatch.undo()

    # 4. Transient error during full SHA-256 read (force_full_hash=True).
    real_open = video_probe_module._open_regular_nofollow

    class _FailingFullReadHandle:
        def __init__(self, inner: Any) -> None:
            self._inner = inner
            self._full_read_started = False

        def fileno(self) -> int:
            return self._inner.fileno()

        def seek(self, offset: int, whence: int = 0) -> int:
            return self._inner.seek(offset, whence)

        def read(self, size: int = -1) -> bytes:
            if size == video_probe_module.HASH_CHUNK_BYTES:
                raise OSError(transient_errno, os.strerror(transient_errno))
            return self._inner.read(size)

        def __enter__(self) -> _FailingFullReadHandle:
            self._inner.__enter__()
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> Any:
            return self._inner.__exit__(exc_type, exc, tb)

    monkeypatch.setattr(
        video_probe_module,
        "_open_regular_nofollow",
        lambda path: _FailingFullReadHandle(real_open(path)),
    )
    res_full = verify_source_status(video_file, **kwargs, force_full_hash=True)
    assert res_full.status == "IO_ERROR"
    assert res_full.snapshot is None
    assert res_full.error is not None and os.strerror(transient_errno) in res_full.error
    monkeypatch.undo()


def test_gh9_verify_post_extract_status_classification_and_compat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    video_file = tmp_path / "post_clip.mp4"
    video_file.write_bytes(b"post-extract-payload-" * 4096)
    fp = compute_file_fingerprint(video_file)
    pre_stat = fp.stat_snapshot

    # Unchanged (without and with expected_sample_sha256).
    ok_basic = verify_post_extract_status(video_file, pre_stat)
    assert ok_basic == SourceCheckResult(status="UNCHANGED", snapshot=pre_stat, error=None)
    ok_sample = verify_post_extract_status(
        video_file, pre_stat, expected_sample_sha256=fp.sample_sha256
    )
    assert ok_sample == SourceCheckResult(status="UNCHANGED", snapshot=pre_stat, error=None)
    assert verify_post_extract_stat(video_file, pre_stat, expected_sample_sha256=fp.sample_sha256)

    # Transient I/O error on lstat -> IO_ERROR (legacy wrapper still returns False).
    def fail_lstat_eio(_path: Path) -> Any:
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(video_probe_module, "_lstat_regular_snapshot", fail_lstat_eio)
    io_res = verify_post_extract_status(
        video_file, pre_stat, expected_sample_sha256=fp.sample_sha256
    )
    assert io_res.status == "IO_ERROR"
    assert io_res.snapshot is None
    assert io_res.error is not None and "Input/output error" in io_res.error
    assert not verify_post_extract_stat(
        video_file, pre_stat, expected_sample_sha256=fp.sample_sha256
    )
    monkeypatch.undo()

    # Transient I/O error during sample read -> IO_ERROR.
    def fail_sample_estale(_handle: Any, _size: int) -> str:
        raise OSError(errno.ESTALE, "Stale file handle")

    monkeypatch.setattr(video_probe_module, "_sample_sha256_from_handle", fail_sample_estale)
    io_read = verify_post_extract_status(
        video_file, pre_stat, expected_sample_sha256=fp.sample_sha256
    )
    assert io_read.status == "IO_ERROR"
    assert io_read.snapshot is None
    assert io_read.error is not None and "Stale file handle" in io_read.error
    monkeypatch.undo()

    # Sample hash mismatch -> CHANGED.
    bad_sample = verify_post_extract_status(
        video_file, pre_stat, expected_sample_sha256="0" * 64
    )
    assert bad_sample.status == "CHANGED"
    assert bad_sample.snapshot is None

    # Atomic replacement -> CHANGED.
    replacement = tmp_path / "replacement.mp4"
    replacement.write_bytes(b"different-file")
    os.replace(replacement, video_file)
    replaced = verify_post_extract_status(video_file, pre_stat)
    assert replaced.status == "CHANGED"
    assert replaced.snapshot is None
    assert not verify_post_extract_stat(video_file, pre_stat)

    # File deleted (ENOENT) -> CHANGED.
    video_file.unlink()
    deleted = verify_post_extract_status(video_file, pre_stat)
    assert deleted.status == "CHANGED"
    assert deleted.snapshot is None


def test_gh9_real_temporary_permission_loss_recovers_as_io_error(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root bypasses chmod 000 permission checks")
    video_file = tmp_path / "perm_clip.mp4"
    video_file.write_bytes(b"temporary-chmod-test-" * 4096)
    fp = compute_file_fingerprint(video_file)

    try:
        os.chmod(video_file, 0o000)
        res_pre = verify_source_status(
            video_file,
            expected_dev=fp.file_dev,
            expected_ino=fp.file_ino,
            expected_size=fp.file_size_bytes,
            expected_mtime_ns=fp.mtime_ns,
            expected_sample_sha256=fp.sample_sha256,
            expected_sha256=fp.sha256,
        )
        assert res_pre.status == "IO_ERROR"
        assert res_pre.snapshot is None
        assert res_pre.error

        res_post = verify_post_extract_status(
            video_file, fp.stat_snapshot, expected_sample_sha256=fp.sample_sha256
        )
        assert res_post.status == "IO_ERROR"
        assert res_post.snapshot is None
    finally:
        os.chmod(video_file, 0o644)

    res_recovered = verify_source_status(
        video_file,
        expected_dev=fp.file_dev,
        expected_ino=fp.file_ino,
        expected_size=fp.file_size_bytes,
        expected_mtime_ns=fp.mtime_ns,
        expected_sample_sha256=fp.sample_sha256,
        expected_sha256=fp.sha256,
    )
    assert res_recovered.status == "UNCHANGED"
    assert res_recovered.snapshot == fp.stat_snapshot


# ---------------------------------------------------------------------------
# Issue #29: Phase 0 probe aligns response parsing & image encoding with prod
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("use_standalone_fallback", [False, True])
def test_gh29_parse_parity_with_production_including_confidence(
    monkeypatch: pytest.MonkeyPatch,
    use_standalone_fallback: bool,
) -> None:
    probe = _load_phase0_probe_module()
    if use_standalone_fallback:
        monkeypatch.setattr(probe, "_PROD_GET_PARSER", None)
    else:
        assert probe._PROD_GET_PARSER is not None

    valid_json_bbox_cases = [
        ('[{"target": "A", "bbox": [100, 110, 210, 230], "confidence": 0.8}]', ["A", "B"]),
        ('[{"target": "A", "bbox": [100, 110, 210, 230], "confidence": 1}]', ["A"]),
        ('[{"target": "A", "bbox": [100, 110, 210, 230], "confidence": 0}]', ["A"]),
        ('[{"target": "A", "bbox": [100, 110, 210, 230], "confidence": null}]', ["A"]),
        (
            '```json\n'
            '[{"target": " 挖掘机 ", "bbox": [10, 20, 300, 400], "confidence": 0.92}]\n'
            '```',
            ["挖掘机"],
        ),
        ("[]", ["A"]),
    ]
    prod_bbox = JsonBboxParser()
    for content, targets in valid_json_bbox_cases:
        prod_parsed = prod_bbox.parse(content, targets)
        probe_parsed = probe.parse_response(content, "json_bbox", targets)
        assert probe_parsed == [
            (det.target_name, det.bbox, det.confidence) for det in prod_parsed.detections
        ]

    invalid_json_bbox_cases = [
        '[{"target": "A", "bbox": [10, 10, 100, 100], "confidence": true}]',
        '[{"target": "A", "bbox": [10, 10, 100, 100], "confidence": false}]',
        '[{"target": "A", "bbox": [10, 10, 100, 100], "confidence": "0.8"}]',
        '[{"target": "A", "bbox": [10, 10, 100, 100], "confidence": NaN}]',
        '[{"target": "A", "bbox": [10, 10, 100, 100], "confidence": Infinity}]',
        '[{"target": "A", "bbox": [10, 10, 100, 100], "confidence": 1e309}]',
        '[{"target": "A", "bbox": [10, 10, 100, 100], "confidence": ' + ("9" * 400) + "}]",
        '[{"target": "A", "bbox": [10, 10, 100, 100], "score": 0.8}]',
        '[{"target": "A", "bbox": [10, 10, 100, 100], "confidence": 0.8, "extra": 1}]',
        '[{"target": "   ", "bbox": [10, 10, 100, 100]}]',
        '[{"target": "A", "bbox": [true, 10, 100, 100]}]',
        '[{"target": "A", "bbox": [null, 10, 100, 100]}]',
        '[{"target": "A", "bbox": [[1], 10, 100, 100]}]',
    ]
    for bad_content in invalid_json_bbox_cases:
        with pytest.raises(ParserError):
            prod_bbox.parse(bad_content, ["A"])
        with pytest.raises((ValueError, TypeError)):
            probe.parse_response(bad_content, "json_bbox", ["A"])

    # Also verify wevisone_token and json_cls parity.
    prod_token = WeVisOneTokenParser()
    token_content = (
        "<|object_ref_start|>A<|object_ref_end|><|box_start|>(10,20),(30,40)<|box_end|>"
    )
    prod_token_dets = prod_token.parse(token_content, ["A"]).detections
    assert probe.parse_response(token_content, "wevisone_token", ["A"]) == [
        (d.target_name, d.bbox, d.confidence) for d in prod_token_dets
    ]
    assert probe.parse_response("None", "wevisone_token", ["A"]) == []

    prod_cls = JsonClassificationParser()
    cls_content = '```json\n{"B": false, "A": true}\n```'
    assert probe.parse_response(cls_content, "json_cls", ["A", "B"]) == prod_cls.parse(
        cls_content, ["A", "B"]
    ).classifications
    with pytest.raises((ValueError, TypeError)):
        probe.parse_response('{"A": true}', "json_cls", ["A", "B"])


def test_gh29_http_probe_accepts_confidence_and_matches_production_judgments(
    tmp_path: Path,
) -> None:
    content_with_conf = '[{"target":"A","bbox":[100,110,210,230],"confidence":0.8}]'
    content_bad_conf = '[{"target":"A","bbox":[100,110,210,230],"confidence":"0.8"}]'
    responses = [
        {"choices": [{"finish_reason": "stop", "message": {"content": content_with_conf}}]},
        {"choices": [{"finish_reason": "stop", "message": {"content": content_bad_conf}}]},
    ]
    url, requests, server, thread = _start_mock_openai_server(
        lambda idx, _req: (200, responses[idx])
    )
    try:
        report_ok, md_ok = _run_probe_cli(
            tmp_path,
            "--profile",
            "json_bbox",
            "--target",
            "A",
            "--target",
            "B",
            SAMPLE_IMAGE,
            base_url=url,
            prefix="ok_conf",
        )
        report_bad, _ = _run_probe_cli(
            tmp_path,
            "--profile",
            "json_bbox",
            "--target",
            "A",
            "--target",
            "B",
            SAMPLE_IMAGE,
            base_url=url,
            prefix="bad_conf",
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    assert len(requests) == 2

    # Compare probe judgment against production JsonBboxParser + evaluate_detection_batch.
    prod_parser = get_parser("json_bbox", mode="DETECTION")
    prod_parsed = prod_parser.parse(content_with_conf, ["A", "B"])
    tile = build_tile_regions(768, 576, "FULL", 0.15)[0]
    prod_dets, prod_judgments = evaluate_detection_batch(
        prod_parsed.detections,
        batch_targets=[
            {"target_id": "A", "name": "A"},
            {"target_id": "B", "name": "B"},
        ],
        tile=tile,
        sent_size=(768, 576),
        frame_size=(768, 576),
        config=GuardrailConfig(),
    )
    prod_judgment_map = {
        j.target_id: {"status": j.status, "reason": j.reason} for j in prod_judgments
    }

    batch_ok = report_ok["scenarios"][0]["frames"][0]["batches"][0]
    assert batch_ok["error"] is None
    assert batch_ok["judgments"] == prod_judgment_map
    assert len(batch_ok["detections"]) == 1
    assert batch_ok["detections"][0]["confidence"] == pytest.approx(0.8)
    det0 = prod_dets[0]
    assert batch_ok["detections"][0]["bbox"] == pytest.approx(
        [det0.x, det0.y, det0.x + det0.w, det0.y + det0.h]
    )
    assert report_ok["configuration"]["parser_backend"] == "production"
    assert report_ok["configuration"]["matches_production_encoding"] is True
    assert "matches_production_encoding=True" in md_ok

    # Invalid confidence is rejected identically to production JsonBboxParser.
    with pytest.raises(ParserError):
        prod_parser.parse(content_bad_conf, ["A", "B"])
    batch_bad = report_bad["scenarios"][0]["frames"][0]["batches"][0]
    assert batch_bad["error"] == "PARSE_ERROR"
    assert batch_bad["judgments"] == {
        "A": {"status": "UNJUDGED", "reason": "PARSE_ERROR"},
        "B": {"status": "UNJUDGED", "reason": "PARSE_ERROR"},
    }


@pytest.mark.parametrize("use_standalone_fallback", [False, True])
@pytest.mark.parametrize(
    ("tile_mode", "max_image_edge"),
    [
        ("FULL", 0),
        ("FULL", 200),
        ("GRID_2X2", 0),
        ("GRID_2X2", 208),
    ],
)
def test_gh29_image_encoding_matches_production_prepare_tile_image_url(
    monkeypatch: pytest.MonkeyPatch,
    use_standalone_fallback: bool,
    tile_mode: str,
    max_image_edge: int,
) -> None:
    probe = _load_phase0_probe_module()
    if use_standalone_fallback:
        monkeypatch.setattr(probe, "_PROD_PREPARE_VIEW_IMAGE", None)
    else:
        assert probe._PROD_PREPARE_VIEW_IMAGE is not None

    with Image.open(SAMPLE_IMAGE) as opened:
        image = opened.convert("RGB")

    probe_tiles = probe.make_tiles(*image.size, tile_mode, 0.15)
    prod_tiles = build_tile_regions(*image.size, tile_mode, 0.15)
    assert len(probe_tiles) == len(prod_tiles)

    for probe_tile, prod_tile in zip(probe_tiles, prod_tiles):
        assert probe_tile.extent == prod_tile.crop_box
        sent_img = probe.prepare_sent_view(image, probe_tile, max_image_edge)
        probe_url = probe.make_image_url(sent_img)
        prod_url, prod_size = prepare_tile_image_url(
            SAMPLE_IMAGE,
            TileRegion(
                tile_index=prod_tile.tile_index,
                left=prod_tile.left,
                top=prod_tile.top,
                width=prod_tile.width,
                height=prod_tile.height,
                is_grid=prod_tile.is_grid,
            ),
            max_image_edge=max_image_edge,
        )
        assert sent_img.size == prod_size
        assert probe_url.startswith("data:image/jpeg;base64,")
        assert probe_url == prod_url

        # Explicit PNG opt-in preserves identical dimensions while switching MIME type.
        png_url = probe.make_image_url(sent_img, image_format="png")
        assert png_url.startswith("data:image/png;base64,")
        with Image.open(io.BytesIO(base64.b64decode(png_url.split(",", 1)[1]))) as decoded_png:
            assert decoded_png.format == "PNG"
            assert decoded_png.size == prod_size


def test_gh29_standalone_script_outside_package_preserves_parity(tmp_path: Path) -> None:
    standalone_copy = tmp_path / "isolated" / "phase0_probe_model.py"
    standalone_copy.parent.mkdir(parents=True, exist_ok=True)
    standalone_copy.write_bytes(PROBE_SCRIPT.read_bytes())

    content_with_conf = '[{"target":"A","bbox":[100,110,210,230],"confidence":0.8}]'
    url, requests, server, thread = _start_mock_openai_server(
        lambda _idx, _req: (
            200,
            {"choices": [{"finish_reason": "stop", "message": {"content": content_with_conf}}]},
        )
    )
    try:
        output = tmp_path / "standalone_out"
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        res = subprocess.run(
            [
                sys.executable,
                "-B",
                "-I",
                str(standalone_copy),
                "--output-prefix",
                str(output),
                "--base-url",
                url,
                "--profile",
                "json_bbox",
                "--target",
                "A",
                "--target",
                "B",
                str(SAMPLE_IMAGE),
            ],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert res.returncode == 0, res.stderr
        report = json.loads(output.with_suffix(".json").read_text(encoding="utf-8"))
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    assert len(requests) == 1
    sent_url = requests[0]["payload"]["messages"][0]["content"][0]["image_url"]["url"]
    prod_url, _ = prepare_tile_image_url(
        SAMPLE_IMAGE,
        TileRegion(0, 0, 0, 768, 576, False),
        max_image_edge=0,
    )
    assert sent_url == prod_url
    batch = report["scenarios"][0]["frames"][0]["batches"][0]
    assert batch["error"] is None
    assert batch["detections"][0]["confidence"] == pytest.approx(0.8)
    assert batch["judgments"] == {
        "A": {"status": "POSITIVE", "reason": None},
        "B": {"status": "NEGATIVE", "reason": None},
    }
    assert report["configuration"]["image_format"] == "jpeg"
    assert report["configuration"]["matches_production_encoding"] is True
