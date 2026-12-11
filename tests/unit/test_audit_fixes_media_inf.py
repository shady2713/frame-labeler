"""Regression tests for Audit Fix Partition B (media, inference, parsers, limiter, Phase 0)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import math
import os
import sys
import time
from pathlib import Path
from types import ModuleType
from urllib.parse import quote, quote_plus

import httpx
import pytest
from PIL import Image

from frame_labeler.inference.guardrails import (
    GuardrailConfig,
    TileRegion,
    evaluate_detection_batch,
)
from frame_labeler.inference.limiter import (
    EndpointLimiterPool,
    TrafficClass,
    _resolve_waiter_future,
    _Waiter,
    compute_interactive_cap,
)
from frame_labeler.inference.openai_client import (
    OpenAIVisionClient,
    prepare_tile_image_url,
)
from frame_labeler.inference.parsers import (
    JsonBboxParser,
    ParserError,
    WeVisOneTokenParser,
)
from frame_labeler.media import extractor as extractor_module
from frame_labeler.media import video_probe as video_probe_module
from frame_labeler.media.extractor import (
    FrameExtractionError,
    extract_frame_to_tmp,
    parse_showinfo_pts_ms,
)
from frame_labeler.media.filters import (
    BlankFilterConfig,
    DedupConfig,
    compute_blank_metrics,
    compute_dhash64,
    compute_dhash64_file,
    evaluate_blank_file,
    evaluate_blank_frame,
)
from frame_labeler.media.tiling import (
    NMSBox,
    build_tiles,
    map_box_local_clip_then_offset,
    run_cross_tile_nms,
)
from frame_labeler.media.video_probe import (
    VideoProbeError,
    compute_file_fingerprint,
    parse_ffprobe_output,
    probe_video,
    take_stat_snapshot,
    verify_post_extract_stat,
    verify_source_and_snapshot,
    verify_source_unchanged,
)


def _load_phase0_probe_module() -> ModuleType:
    script_path = Path(__file__).resolve().parents[2] / "scripts" / "phase0_probe_model.py"
    spec = importlib.util.spec_from_file_location("phase0_probe_model_audit", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# Item 1: Unhandled OverflowError on arbitrary-precision RFC-8259 JSON ints
# ---------------------------------------------------------------------------


def test_audit_01_rfc8259_huge_json_int_in_confidence_and_bbox_never_crashes() -> None:
    huge_pos = "9" * 400
    huge_neg = "-" + ("9" * 400)
    parser = JsonBboxParser()

    for bad_conf_json in (
        f'[{{"target": "car", "bbox": [10, 10, 100, 100], "confidence": {huge_pos}}}]',
        f'[{{"target": "car", "bbox": [10, 10, 100, 100], "confidence": {huge_neg}}}]',
    ):
        with pytest.raises(ParserError) as exc_info:
            parser.parse(bad_conf_json, ["car"])
        assert exc_info.value.error_code == "PARSE_ERROR"

    # Huge RFC-8259 integers in bbox flow into guardrails as INVALID_COORDS without OverflowError.
    parsed = parser.parse(
        f'[{{"target": "car", "bbox": [10, {huge_pos}, 200, 300]}},'
        f' {{"target": "car", "bbox": [{huge_neg}, 20, 200, 300]}}]',
        ["car"],
    )
    assert len(parsed.detections) == 2

    tile = build_tiles(1000, 1000, "FULL")[0]
    assert map_box_local_clip_then_offset((10, 10**400, 200, 300), tile=tile) is None
    assert map_box_local_clip_then_offset((-(10**400), 10, 200, 300), tile=tile) is None

    dets, judgments = evaluate_detection_batch(
        parsed.detections,
        batch_targets=[{"target_id": "t_car", "name": "car"}],
        tile=tile,
        sent_size=(1000, 1000),
        frame_size=(1000, 1000),
        config=GuardrailConfig(),
    )
    assert [d.filtered_reason for d in dets] == ["INVALID_COORDS", "INVALID_COORDS"]
    assert judgments[0].status == "UNJUDGED"
    assert judgments[0].reason == "FILTERED_ONLY:INVALID_COORDS"

    # Huge integer confidence in NMSBox degrades safely to None instead of raising OverflowError.
    nms_res = run_cross_tile_nms(
        [
            NMSBox(
                detection_id=1,
                target_id="t1",
                tile_index=0,
                x=100,
                y=100,
                w=80,
                h=80,
                confidence=10**400,  # type: ignore[arg-type]
                touches_tile_edge=True,
                actual_model="m1",
                actual_parser_profile="json_bbox",
            ),
            NMSBox(
                detection_id=2,
                target_id="t1",
                tile_index=1,
                x=100,
                y=100,
                w=80,
                h=80,
                confidence=0.8,
                touches_tile_edge=False,
                actual_model="m1",
                actual_parser_profile="json_bbox",
            ),
        ],
        iou_threshold=0.5,
    )
    assert nms_res == {1: 2, 2: None}

    with pytest.raises(ValueError):
        build_tiles(100, 100, "GRID_2X2", overlap=10**400)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        run_cross_tile_nms([], iou_threshold=10**400)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Item 2: Upstream echoed api_key redaction in OpenAIVisionClient.call_vision
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_audit_02_openai_client_scrubs_echoed_api_key_variants_and_bearer() -> None:
    secret = 'sk-audit+key 5w#!|"'
    quoted_safe = quote(secret, safe="")
    quoted_plus = quote_plus(secret)
    json_escaped = json.dumps(secret, ensure_ascii=True)[1:-1]

    # 1. HTTP 429 echoing plain, URL-encoded, quote_plus, JSON-escaped, and Authorization header.
    def handler_429(_request: httpx.Request) -> httpx.Response:
        body = (
            f'{{"error": "rejected {json_escaped}", '
            f'"q": "{quoted_safe}", "qp": "{quoted_plus}", '
            f'"hdr": "Authorization: Bearer {json_escaped}", '
            f'"other": "Authorization: Bearer stray-upstream-token"}}'
        )
        return httpx.Response(429, text=body)

    client = OpenAIVisionClient(transport=httpx.MockTransport(handler_429))
    try:
        res = await client.call_vision(
            base_url="http://fake.local/v1",
            model="demo",
            image_url="data:image/jpeg;base64,AA",
            prompt="test",
            api_key=secret,
        )
    finally:
        await client.aclose()

    assert res.ok is False
    assert res.error_code == "HTTP_429"
    assert res.raw_response_excerpt is not None
    for forbidden in (secret, quoted_safe, quoted_plus, json_escaped, "stray-upstream-token"):
        assert forbidden not in res.raw_response_excerpt
        assert forbidden not in (res.error_message or "")
    assert "[REDACTED]" in res.raw_response_excerpt
    assert "[REDACTED]]" not in res.raw_response_excerpt

    # 2. HTTP 200 with finish_reason echoing secret -> scrubbed from BOTH error_message & excerpt.
    def handler_finish(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": f"err_{secret}",
                        "message": {"content": f"Authorization: Bearer {secret}"},
                    }
                ]
            },
        )

    client2 = OpenAIVisionClient(transport=httpx.MockTransport(handler_finish))
    try:
        res2 = await client2.call_vision(
            base_url="http://fake.local/v1",
            model="demo",
            image_url="data:image/jpeg;base64,AA",
            prompt="test",
            api_key=secret,
        )
    finally:
        await client2.aclose()

    assert res2.ok is False
    assert res2.error_message is not None
    assert secret not in res2.error_message
    assert "[REDACTED]" in res2.error_message
    assert res2.raw_response_excerpt is not None
    assert secret not in res2.raw_response_excerpt

    # 3. Secret straddling the 1000-char excerpt truncation boundary must NOT leak a partial prefix.
    boundary_secret = "sk-BOUNDARYSECRET-9876543210"
    prefix_padding = "x" * 990

    def handler_boundary(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text=prefix_padding + boundary_secret + "tail")

    client3 = OpenAIVisionClient(transport=httpx.MockTransport(handler_boundary))
    try:
        res3 = await client3.call_vision(
            base_url="http://fake.local/v1",
            model="demo",
            image_url="data:image/jpeg;base64,AA",
            prompt="test",
            api_key=boundary_secret,
        )
    finally:
        await client3.aclose()

    assert res3.raw_response_excerpt is not None
    assert "BOUNDARY" not in res3.raw_response_excerpt
    assert "sk-BOUND" not in res3.raw_response_excerpt
    assert "[REDACTED]" in res3.raw_response_excerpt

    # 4. HTTP 200 ok=True also scrubs raw_response_excerpt.
    def handler_ok(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": f"echo {boundary_secret}"},
                    }
                ]
            },
        )

    client4 = OpenAIVisionClient(transport=httpx.MockTransport(handler_ok))
    try:
        res4 = await client4.call_vision(
            base_url="http://fake.local/v1",
            model="demo",
            image_url="data:image/jpeg;base64,AA",
            prompt="test",
            api_key=boundary_secret,
        )
    finally:
        await client4.aclose()

    assert res4.ok is True
    assert res4.raw_response_excerpt is not None
    assert boundary_secret not in res4.raw_response_excerpt
    assert "[REDACTED]" in res4.raw_response_excerpt


# ---------------------------------------------------------------------------
# Item 3: Closed event-loop waiter cleanup & slot-leak prevention in limiter
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_audit_03_closed_loop_waiter_never_leaks_slots_or_deadlocks() -> None:
    pool = EndpointLimiterPool()
    endpoint_id = "ep_closed_loop"

    # Build a waiter on an independent event loop, then close that loop.
    dead_loop = asyncio.new_event_loop()
    dead_future: asyncio.Future[None] = dead_loop.create_future()
    dead_waiter = _Waiter(category=TrafficClass.MAIN_TASK, future=dead_future)

    holder_entered = asyncio.Event()
    release_holder = asyncio.Event()
    live_entered = asyncio.Event()

    async def holder() -> None:
        async with pool.acquire(endpoint_id, 1, TrafficClass.PLAYGROUND):
            holder_entered.set()
            await release_holder.wait()

    t_holder = asyncio.create_task(holder())
    await holder_entered.wait()

    # Manually enqueue a MAIN_TASK waiter belonging to dead_loop, then close dead_loop.
    with pool._lock:
        state = pool._endpoints[endpoint_id]
        state.main_waiters.append(dead_waiter)

    dead_loop.close()
    assert _resolve_waiter_future(dead_waiter) is False

    # Dead-loop waiter must NOT count as queued or active main waiter.
    snap = pool.snapshot(endpoint_id)
    assert snap.queued_total == 0
    assert snap.main_task_active is False

    # Enqueue a live waiter; releasing holder must immediately prune dead_waiter and wake live.
    async def live_waiter() -> None:
        async with pool.acquire(endpoint_id, 1, TrafficClass.PLAYGROUND):
            live_entered.set()

    t_live = asyncio.create_task(live_waiter())
    await asyncio.sleep(0.01)
    release_holder.set()
    await asyncio.wait_for(live_entered.wait(), timeout=1.0)
    await asyncio.gather(t_holder, t_live)
    assert pool.snapshot(endpoint_id).in_flight_total == 0
    assert pool.snapshot(endpoint_id).queued_total == 0


@pytest.mark.asyncio
async def test_audit_03_closed_loop_race_during_wake_releases_slot_and_wakes_siblings() -> None:
    pool = EndpointLimiterPool()
    endpoint_id = "ep_wake_race"

    # Create a fake loop whose is_closed() returns False during dispatch,
    # then raises RuntimeError("Event loop is closed") inside call_soon_threadsafe!
    class _ClosingRaceLoop:
        def is_closed(self) -> bool:
            return False

        def call_soon_threadsafe(self, *_args: object, **_kwargs: object) -> None:
            raise RuntimeError("Event loop is closed")

    class _ClosingRaceFuture:
        def __init__(self) -> None:
            self._loop = _ClosingRaceLoop()

        def done(self) -> bool:
            return False

        def get_loop(self) -> _ClosingRaceLoop:
            return self._loop

    holder_entered = asyncio.Event()
    release_holder = asyncio.Event()
    live_entered = asyncio.Event()

    async def holder() -> None:
        async with pool.acquire(endpoint_id, 1, TrafficClass.MAIN_TASK):
            holder_entered.set()
            await release_holder.wait()

    t_holder = asyncio.create_task(holder())
    await holder_entered.wait()

    # Put the racing dead waiter BEFORE a live waiter in main_waiters.
    racing_waiter = _Waiter(
        category=TrafficClass.MAIN_TASK,
        future=_ClosingRaceFuture(),  # type: ignore[arg-type]
    )
    with pool._lock:
        pool._endpoints[endpoint_id].main_waiters.append(racing_waiter)

    async def live_after() -> None:
        async with pool.acquire(endpoint_id, 1, TrafficClass.MAIN_TASK):
            live_entered.set()

    t_live = asyncio.create_task(live_after())
    await asyncio.sleep(0.01)

    # Releasing holder grants racing_waiter -> call_soon_threadsafe raises RuntimeError ->
    # _wake_waiters immediately reclaims slot and wakes live_after without deadlock!
    release_holder.set()
    await asyncio.wait_for(live_entered.wait(), timeout=1.0)
    await asyncio.gather(t_holder, t_live)
    assert pool.snapshot(endpoint_id).in_flight_total == 0

    # Also verify acquire() waking a dead waiter (when limit grows) does NOT leak caller's slot.
    with pool._lock:
        pool._endpoints[endpoint_id].main_waiters.append(
            _Waiter(
                category=TrafficClass.MAIN_TASK,
                future=_ClosingRaceFuture(),  # type: ignore[arg-type]
            )
        )
    async with pool.acquire(endpoint_id, 2, TrafficClass.PLAYGROUND):
        assert pool.snapshot(endpoint_id).in_flight_total == 1
    assert pool.snapshot(endpoint_id).in_flight_total == 0


# ---------------------------------------------------------------------------
# Item 4: Unhandled httpx.InvalidURL and non-ASCII api_key UnicodeEncodeError
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_audit_04_openai_client_handles_invalid_url_and_non_ascii_api_key() -> None:
    client = OpenAIVisionClient()
    try:
        for bad_url in ("http://host:notaport/v1", "http://[::1/v1"):
            res = await client.call_vision(
                base_url=bad_url,
                model="demo",
                image_url="data:image/jpeg;base64,AA",
                prompt="test",
            )
            assert res.ok is False
            assert res.error_code == "CONNECTION_ERROR"
            assert res.http_status is None

        secret_non_ascii = "sk-绝密密钥-中文token"
        res_unicode = await client.call_vision(
            base_url="http://127.0.0.1:9/v1",
            model="demo",
            image_url="data:image/jpeg;base64,AA",
            prompt="test",
            api_key=secret_non_ascii,
        )
        assert res_unicode.ok is False
        assert res_unicode.error_code == "CONNECTION_ERROR"
        assert res_unicode.error_message is not None
        assert "绝密密钥" not in res_unicode.error_message
        assert secret_non_ascii not in res_unicode.error_message
        assert res_unicode.raw_response_excerpt is None
    finally:
        await client.aclose()


# ---------------------------------------------------------------------------
# Item 5: probe_video OSError wrapping & extreme float OverflowError/inf checks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_audit_05_probe_video_wraps_oserror_and_guards_extreme_floats(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def missing_ffprobe(*_args: object, **_kwargs: object) -> object:
        raise FileNotFoundError(2, "No such file or directory", "ffprobe")

    monkeypatch.setattr(video_probe_module.asyncio, "create_subprocess_exec", missing_ffprobe)
    with pytest.raises(VideoProbeError, match="无法启动 ffprobe"):
        await probe_video(tmp_path / "video.mp4")

    # Extreme duration float (1e307 * 1000 == inf) must raise VideoProbeError, not OverflowError.
    with pytest.raises(VideoProbeError):
        parse_ffprobe_output(
            {
                "streams": [
                    {
                        "index": 0,
                        "codec_type": "video",
                        "width": 640,
                        "height": 480,
                        "duration": "1e307",
                    }
                ]
            }
        )

    # Extreme start_time, extreme HMS duration, and overflowing fps fraction must never crash/inf.
    probe = parse_ffprobe_output(
        {
            "format": {"duration": "12.5", "start_time": "1e307"},
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "width": 640,
                    "height": 480,
                    "duration": "1e307",
                    "start_time": "1e307",
                    "avg_frame_rate": "1e308/1e-308",
                    "r_frame_rate": "1e308/1e-308",
                    "tags": {"DURATION": "1e308:00:00"},
                }
            ],
        }
    )
    assert probe.duration_ms == 12500
    assert probe.stream_start_ms == 0
    assert probe.fps is None

    # Extreme pts_time (1e307 * 1000 == inf) in showinfo must return None, not OverflowError.
    assert parse_showinfo_pts_ms("[Parsed_showinfo_0] n:0 pts:1 pts_time:1e307\n", 0) is None
    assert parse_showinfo_pts_ms("[Parsed_showinfo_0] n:0 pts:1 pts_time:1.25\n", 250) == 1000


# ---------------------------------------------------------------------------
# Item 6: Source-swap TOCTOU closure via verify_source_and_snapshot
# ---------------------------------------------------------------------------


def test_audit_06_verify_source_and_snapshot_rejects_symlinks_and_returns_exact_stat(
    tmp_path: Path,
) -> None:
    real_file = tmp_path / "real_video.mp4"
    real_file.write_bytes(b"video-data-" * 8192)
    fp = compute_file_fingerprint(real_file)

    snap = verify_source_and_snapshot(
        str(real_file),
        expected_dev=fp.file_dev,
        expected_ino=fp.file_ino,
        expected_size=fp.file_size_bytes,
        expected_mtime_ns=fp.mtime_ns,
        expected_sample_sha256=fp.sample_sha256,
        expected_sha256=fp.sha256,
    )
    assert snap == fp.stat_snapshot
    assert snap == take_stat_snapshot(real_file)

    # Symlink pointing to the identical regular file MUST be rejected!
    link_path = tmp_path / "symlink_video.mp4"
    os.symlink(real_file, link_path)
    assert (
        verify_source_and_snapshot(
            link_path,
            expected_dev=fp.file_dev,
            expected_ino=fp.file_ino,
            expected_size=fp.file_size_bytes,
            expected_mtime_ns=fp.mtime_ns,
            expected_sample_sha256=fp.sample_sha256,
            expected_sha256=fp.sha256,
        )
        is None
    )
    assert (
        verify_source_unchanged(
            link_path,
            expected_dev=fp.file_dev,
            expected_ino=fp.file_ino,
            expected_size=fp.file_size_bytes,
            expected_mtime_ns=fp.mtime_ns,
            expected_sample_sha256=fp.sample_sha256,
            expected_sha256=fp.sha256,
        )
        is False
    )
    assert (
        verify_post_extract_stat(
            link_path,
            fp.stat_snapshot,
            expected_sample_sha256=fp.sample_sha256,
        )
        is False
    )

    # Touch mtime without changing bytes -> returns updated verified FileStatSnapshot.
    st_now = os.stat(real_file)
    new_mtime = st_now.st_mtime_ns + 2_000_000_000
    os.utime(real_file, ns=(st_now.st_atime_ns, new_mtime))
    snap_updated = verify_source_and_snapshot(
        real_file,
        expected_dev=fp.file_dev,
        expected_ino=fp.file_ino,
        expected_size=fp.file_size_bytes,
        expected_mtime_ns=fp.mtime_ns,
        expected_sample_sha256=fp.sample_sha256,
        expected_sha256=fp.sha256,
    )
    assert snap_updated is not None
    assert snap_updated.mtime_ns == os.stat(real_file).st_mtime_ns
    assert verify_post_extract_stat(real_file, snap_updated) is True

    # Content modification -> returns None.
    real_file.write_bytes(b"tampered-content")
    assert (
        verify_source_and_snapshot(
            real_file,
            expected_dev=fp.file_dev,
            expected_ino=fp.file_ino,
            expected_size=fp.file_size_bytes,
            expected_mtime_ns=fp.mtime_ns,
            expected_sample_sha256=fp.sample_sha256,
            expected_sha256=fp.sha256,
        )
        is None
    )


# ---------------------------------------------------------------------------
# Item 7: Temp JPEG orphan cleanup on CancelledError & bounded post-kill reap
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_audit_07_cancelled_during_measure_jpeg_unlinks_tmp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tmp_jpg = tmp_path / "tmp" / "cancel_measure.jpg"
    measure_started = asyncio.Event()

    class _FakeOkProc:
        returncode = 0

        async def communicate(self) -> tuple[bytes, bytes]:
            Image.new("RGB", (32, 32), (10, 20, 30)).save(tmp_jpg, "JPEG")
            return b"", b"[Parsed_showinfo_0] n:0 pts:0 pts_time:0.5\n"

    async def fake_exec(*_args: object, **_kwargs: object) -> _FakeOkProc:
        return _FakeOkProc()

    async def fake_to_thread(*_args: object, **_kwargs: object) -> tuple[int, int]:
        measure_started.set()
        await asyncio.sleep(10.0)
        return (32, 32)

    monkeypatch.setattr(extractor_module.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(extractor_module.asyncio, "to_thread", fake_to_thread)

    task = asyncio.create_task(
        extract_frame_to_tmp(
            video_path=tmp_path / "v.mp4",
            stream_index=0,
            target_t_ms=500,
            stream_start_ms=0,
            tmp_jpg_path=tmp_jpg,
        )
    )
    await asyncio.wait_for(measure_started.wait(), timeout=1.0)
    assert tmp_jpg.exists()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not tmp_jpg.exists()


@pytest.mark.asyncio
async def test_audit_07_bounded_post_kill_reap_in_extractor_and_video_probe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tmp_jpg = tmp_path / "tmp" / "hanging_reap.jpg"
    kill_calls: list[str] = []

    class _UnreapableProc:
        returncode: int | None = None

        def kill(self) -> None:
            kill_calls.append("killed")

        async def communicate(self) -> tuple[bytes, bytes]:
            tmp_jpg.parent.mkdir(parents=True, exist_ok=True)
            tmp_jpg.write_bytes(b"partial-frame")
            await asyncio.sleep(60.0)
            return b"", b""

    async def fake_exec(*_args: object, **_kwargs: object) -> _UnreapableProc:
        return _UnreapableProc()

    monkeypatch.setattr(extractor_module, "DEFAULT_REAP_TIMEOUT_SEC", 0.05)
    monkeypatch.setattr(extractor_module.asyncio, "create_subprocess_exec", fake_exec)

    t0 = time.monotonic()
    with pytest.raises(FrameExtractionError, match="超时"):
        await extract_frame_to_tmp(
            video_path=tmp_path / "v.mp4",
            stream_index=0,
            target_t_ms=500,
            stream_start_ms=0,
            tmp_jpg_path=tmp_jpg,
            timeout_sec=0.05,
        )
    elapsed_ext = time.monotonic() - t0
    assert elapsed_ext < 1.0
    assert kill_calls == ["killed"]
    assert not tmp_jpg.exists()

    # Same bounded post-kill reap in video_probe.probe_video.
    kill_calls.clear()
    monkeypatch.setattr(video_probe_module, "DEFAULT_REAP_TIMEOUT_SEC", 0.05)
    monkeypatch.setattr(video_probe_module.asyncio, "create_subprocess_exec", fake_exec)

    t1 = time.monotonic()
    with pytest.raises(VideoProbeError, match="超时"):
        await probe_video(tmp_path / "v.mp4", timeout_sec=0.05)
    elapsed_probe = time.monotonic() - t1
    assert elapsed_probe < 1.0
    assert kill_calls == ["killed"]

    # Interrupted during reap in extractor still unlinks tmp_jpg via finally.
    reap_started = asyncio.Event()

    class _CancelDuringReapProc:
        returncode: int | None = None
        calls = 0

        def kill(self) -> None:
            pass

        async def communicate(self) -> tuple[bytes, bytes]:
            self.calls += 1
            if self.calls == 1:
                tmp_jpg.parent.mkdir(parents=True, exist_ok=True)
                tmp_jpg.write_bytes(b"partial-reap")
                await asyncio.sleep(60.0)
            reap_started.set()
            await asyncio.sleep(60.0)
            return b"", b""

    async def fake_exec_reap(*_args: object, **_kwargs: object) -> _CancelDuringReapProc:
        return _CancelDuringReapProc()

    monkeypatch.setattr(extractor_module, "DEFAULT_REAP_TIMEOUT_SEC", 5.0)
    monkeypatch.setattr(extractor_module.asyncio, "create_subprocess_exec", fake_exec_reap)

    task = asyncio.create_task(
        extract_frame_to_tmp(
            video_path=tmp_path / "v.mp4",
            stream_index=0,
            target_t_ms=500,
            stream_start_ms=0,
            tmp_jpg_path=tmp_jpg,
            timeout_sec=0.03,
        )
    )
    await asyncio.wait_for(reap_started.wait(), timeout=1.0)
    assert tmp_jpg.exists()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not tmp_jpg.exists()


# ---------------------------------------------------------------------------
# Item 8: 16-bit & float image normalization + strict from_settings validation
# ---------------------------------------------------------------------------


def _make_16bit_scene(mode: str, *, offset: int = 0) -> Image.Image:
    width, height = 64, 64
    img = Image.new(mode, (width, height))
    pixels: list[int] = []
    for y in range(height):
        for x in range(width):
            # All values > 255 so naive Pillow .convert("L") would clamp everything to 255!
            # Straddle 8x8 block boundaries so local block contrast is also high.
            if 12 <= x < 44 and 12 <= y < 44:
                val = 52000 - ((x + offset) * 200)
            else:
                val = 6000 + ((x + y + offset) * 80)
            pixels.append(max(500, min(65000, val)))
    img.putdata(pixels)
    return img


@pytest.mark.parametrize("mode", ["I;16", "I;16L", "I;16B", "I;16N", "I"])
def test_audit_08_16bit_images_are_normalized_not_clamped(mode: str) -> None:
    scene_a = _make_16bit_scene(mode, offset=0)
    scene_b = _make_16bit_scene(mode, offset=20)

    res_a = evaluate_blank_frame(scene_a)
    assert res_a.is_blank is False
    assert res_a.luma_mean < 240.0
    assert res_a.luma_std > 10.0
    assert res_a.max_block_std > 8.0

    hash_a = compute_dhash64(scene_a)
    hash_b = compute_dhash64(scene_b)
    assert hash_a != "0000000000000000"
    assert hash_a != hash_b

    # Solid 16-bit frames must still classify accurately as blank.
    solid_black = Image.new(mode, (32, 32))
    solid_black.putdata([0] * (32 * 32))
    res_black = evaluate_blank_frame(solid_black)
    assert res_black.is_blank is True and "BLACK" in res_black.reasons

    solid_white = Image.new(mode, (32, 32))
    solid_white.putdata([65535] * (32 * 32))
    res_white = evaluate_blank_frame(solid_white)
    assert res_white.is_blank is True and "WHITE" in res_white.reasons

    solid_mid = Image.new(mode, (32, 32))
    solid_mid.putdata([32768] * (32 * 32))
    res_mid = evaluate_blank_frame(solid_mid)
    assert res_mid.is_blank is True and res_mid.reasons == ("SOLID",)
    assert 120.0 <= res_mid.luma_mean <= 135.0


def test_audit_08_16bit_png_files_32bit_int_and_float_modes(tmp_path: Path) -> None:
    # 16-bit PNG read via evaluate_blank_file & compute_dhash64_file must not be clamped.
    png_16 = tmp_path / "thermal_16bit.png"
    _make_16bit_scene("I;16").save(png_16, format="PNG")
    file_res = evaluate_blank_file(png_16)
    assert file_res.is_blank is False
    assert file_res.luma_std > 10.0
    assert compute_dhash64_file(png_16) != "0000000000000000"

    # 32-bit integer image > 65535 uses min/max normalization cleanly.
    img_i32 = Image.new("I", (32, 32))
    img_i32.putdata([100_000 + (i % 32) * 10_000 for i in range(32 * 32)])
    assert evaluate_blank_frame(img_i32).is_blank is False
    assert compute_dhash64(img_i32) != "0000000000000000"

    # Float [0.0, 1.0] image must scale to 0..255 (not clamp to solid black 0..1!).
    img_f01 = Image.new("F", (64, 64))
    img_f01.putdata(
        [0.85 if (16 <= (i % 64) < 48 and 16 <= (i // 64) < 48) else 0.1 for i in range(64 * 64)]
    )
    res_f01 = evaluate_blank_frame(img_f01)
    assert res_f01.is_blank is False
    assert res_f01.luma_std > 20.0
    assert compute_dhash64(img_f01) != "0000000000000000"

    # Float arbitrary finite range [-50.0, 250.0] and NaN/inf robustness.
    img_frange = Image.new("F", (32, 32))
    img_frange.putdata([-50.0 + (i % 32) * 10.0 for i in range(32 * 32)])
    assert evaluate_blank_frame(img_frange).is_blank is False
    assert compute_dhash64(img_frange) != "0000000000000000"

    img_fnan = Image.new("F", (16, 16))
    vals = [float("nan"), float("inf"), float("-inf")] + [
        0.1 + 0.8 * ((i % 16) / 15.0) for i in range(16 * 16 - 3)
    ]
    img_fnan.putdata(vals)
    metrics_nan = compute_blank_metrics(img_fnan)
    assert math.isfinite(metrics_nan.luma_mean)
    assert len(compute_dhash64(img_fnan)) == 16


def test_audit_08_from_settings_rejects_none_version_and_unknown_keys() -> None:
    for bad_blank in (
        {"version": None},
        {"version": ""},
        {"version": "   "},
        {"version": 123},
        {"preset": None},
        {"unknown_knob": 42},
        {"preset": "standard", "extra_field": True},
    ):
        with pytest.raises(ValueError):
            BlankFilterConfig.from_settings(bad_blank)

    for bad_dedup in (
        {"version": None},
        {"version": ""},
        {"version": "   "},
        {"version": 123},
        {"preset": None},
        {"scope": None},
        {"unknown_knob": 42},
        {"preset": "standard", "extra_field": "x"},
    ):
        with pytest.raises(ValueError):
            DedupConfig.from_settings(bad_dedup)


# ---------------------------------------------------------------------------
# Item 9: Per-IoU-connected-component comparable_conf in run_cross_tile_nms
# ---------------------------------------------------------------------------


def test_audit_09_nms_evaluates_comparable_conf_per_connected_component() -> None:
    # Component A (overlapping at 100,100): same-spec boxes with valid conf -> higher conf (id=2)
    # MUST beat non-edge larger box (id=1) even when a distant unrelated box (id=3) differs!
    comp_a = [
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
            actual_model="model-a",
            actual_parser_profile="json_bbox",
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
            actual_model="model-a",
            actual_parser_profile="json_bbox",
        ),
    ]

    # Case 1: Distant box has a DIFFERENT model.
    distant_diff_model = NMSBox(
        detection_id=3,
        target_id="t1",
        tile_index=2,
        x=600,
        y=600,
        w=50,
        h=50,
        confidence=0.80,
        touches_tile_edge=False,
        actual_model="model-b",
        actual_parser_profile="json_bbox",
    )
    assert run_cross_tile_nms([*comp_a, distant_diff_model], iou_threshold=0.50) == {
        1: 2,
        2: None,
        3: None,
    }

    # Case 2: Distant box has confidence=None.
    distant_no_conf = NMSBox(
        detection_id=4,
        target_id="t1",
        tile_index=2,
        x=600,
        y=600,
        w=50,
        h=50,
        confidence=None,
        touches_tile_edge=False,
        actual_model="model-a",
        actual_parser_profile="json_bbox",
    )
    assert run_cross_tile_nms([*comp_a, distant_no_conf], iou_threshold=0.50) == {
        1: 2,
        2: None,
        4: None,
    }

    # Case 3: When same_spec_comparable is None, missing (actual_model, actual_parser_profile)
    # must NOT be treated as comparable (non-edge box 10 wins over higher-conf edge box 11).
    unknown_spec_boxes = [
        NMSBox(
            detection_id=10,
            target_id="t1",
            tile_index=0,
            x=100,
            y=100,
            w=100,
            h=100,
            confidence=0.60,
            touches_tile_edge=False,
            actual_model=None,
            actual_parser_profile=None,
        ),
        NMSBox(
            detection_id=11,
            target_id="t1",
            tile_index=1,
            x=102,
            y=102,
            w=96,
            h=96,
            confidence=0.99,
            touches_tile_edge=True,
            actual_model=None,
            actual_parser_profile=None,
        ),
    ]
    assert run_cross_tile_nms(unknown_spec_boxes, iou_threshold=0.50) == {10: None, 11: 10}


# ---------------------------------------------------------------------------
# Item 10: Legal < and > in target names in WeVisOneTokenParser
# ---------------------------------------------------------------------------


def test_audit_10_wevisone_allows_angle_brackets_and_rejects_nested_delimiters() -> None:
    parser = WeVisOneTokenParser()
    content = (
        "<|object_ref_start|>size < 5m<|object_ref_end|><|box_start|>(10,20),(30,40)<|box_end|>\n"
        "<|object_ref_start|>temp > 80C<|object_ref_end|><|box_start|>(50,60),(70,80)<|box_end|>"
        "<|object_ref_start|><sensor><|object_ref_end|><|box_start|>(90,100),(110,120)<|box_end|>"
    )
    parsed = parser.parse(content, ["size < 5m", "temp > 80C", "<sensor>"])
    assert [d.target_name for d in parsed.detections] == ["size < 5m", "temp > 80C", "<sensor>"]

    for bad in (
        "<|object_ref_start|>A<|object_ref_start|>B<|object_ref_end|>"
        "<|box_start|>(10,10),(20,20)<|box_end|>",
        "<|object_ref_start|>A<|object_ref_end|><|object_ref_start|>B<|object_ref_end|>"
        "<|box_start|>(10,10),(20,20)<|box_end|>",
        "<|object_ref_start|>A<|box_start|>B<|object_ref_end|>"
        "<|box_start|>(10,10),(20,20)<|box_end|>",
        "<|object_ref_start|>A<|box_end|>B<|object_ref_end|>"
        "<|box_start|>(10,10),(20,20)<|box_end|>",
    ):
        with pytest.raises(ParserError) as exc_info:
            parser.parse(bad, ["A", "B"])
        assert exc_info.value.error_code == "PARSE_ERROR"


# ---------------------------------------------------------------------------
# Item 11: Overlapping set_main_task_active owners, strict int validation, set_limit authority
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_audit_11_limiter_owners_validation_and_authoritative_set_limit() -> None:
    pool = EndpointLimiterPool()

    # 1. Strict int validation rejects bool, float, NaN, inf, str, None.
    for bad in (True, False, 1.5, 2.0, float("nan"), float("inf"), "4", None, 0, -1):
        with pytest.raises(ValueError):
            compute_interactive_cap(bad)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            pool.set_limit("ep_val", bad)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            async with pool.acquire("ep_val", bad, TrafficClass.PLAYGROUND):  # type: ignore[arg-type]
                pass

    # 2. Overlapping owner tokens on same endpoint do NOT clobber each other.
    ep = "ep_owners"
    pool.set_limit(ep, 8)
    pool.set_main_task_active(True, endpoint_id=ep, owner="task-1")
    pool.set_main_task_active(True, endpoint_id=ep, owner="task-2")
    assert pool.is_main_task_active(ep) is True

    # Release task-1 while task-2 is still active -> interactive cap (floor(8*0.25)=2) stays active.
    pool.set_main_task_active(False, endpoint_id=ep, owner="task-1")
    assert pool.is_main_task_active(ep) is True
    assert pool.snapshot(ep).interactive_cap == 2

    release_pg = asyncio.Event()
    entered_pg: list[int] = []

    async def pg_worker(idx: int) -> None:
        async with pool.acquire(ep, 8, TrafficClass.PLAYGROUND):
            entered_pg.append(idx)
            await release_pg.wait()

    tasks = [asyncio.create_task(pg_worker(i)) for i in range(4)]
    await asyncio.sleep(0.02)
    assert len(entered_pg) == 2

    # Once task-2 finishes too, interactive cap lifts and remaining 2 waiters wake.
    pool.set_main_task_active(False, endpoint_id=ep, owner="task-2")
    await asyncio.sleep(0.02)
    assert len(entered_pg) == 4
    assert pool.is_main_task_active(ep) is False
    release_pg.set()
    await asyncio.gather(*tasks)

    # Overlapping global owners also do not clobber each other.
    pool.set_main_task_active(True, owner="global-1")
    pool.set_main_task_active(True, owner="global-2")
    pool.set_main_task_active(False, owner="global-1")
    assert pool.is_main_task_active() is True
    pool.set_main_task_active(False, owner="global-2")
    assert pool.is_main_task_active() is False

    # 3. Authoritative set_limit is NOT reverted by stale acquire(..., max_concurrency).
    ep_auth = "ep_auth"
    pool.set_limit(ep_auth, 5)
    assert pool.snapshot(ep_auth).max_concurrency == 5

    # Stale caller passing older max_concurrency=2 must NOT shrink limit from 5 -> 2.
    entered_auth = [asyncio.Event() for _ in range(4)]
    release_auth = asyncio.Event()

    async def stale_caller(idx: int) -> None:
        async with pool.acquire(ep_auth, 2, TrafficClass.PLAYGROUND):
            entered_auth[idx].set()
            await release_auth.wait()

    stale_tasks = [asyncio.create_task(stale_caller(i)) for i in range(4)]
    for ev in entered_auth:
        await asyncio.wait_for(ev.wait(), timeout=1.0)
    assert pool.snapshot(ep_auth).max_concurrency == 5
    assert pool.snapshot(ep_auth).in_flight_total == 4
    release_auth.set()
    await asyncio.gather(*stale_tasks)

    # A newer set_limit updates it authoritatively.
    pool.set_limit(ep_auth, 2)
    assert pool.snapshot(ep_auth).max_concurrency == 2


# ---------------------------------------------------------------------------
# Item 12: prepare_tile_image_url delegation & phase0_probe_model alignment
# ---------------------------------------------------------------------------


def test_audit_12_prepare_tile_image_url_and_phase0_probe_alignment(tmp_path: Path) -> None:
    img_path = tmp_path / "sample.jpg"
    Image.new("RGB", (200, 100), (30, 60, 90)).save(img_path, "JPEG")

    # Negative / bool max_image_edge rejected.
    full_tile = TileRegion(0, 0, 0, 200, 100, False)
    with pytest.raises(ValueError):
        prepare_tile_image_url(img_path, full_tile, max_image_edge=-1)
    with pytest.raises(ValueError):
        prepare_tile_image_url(img_path, full_tile, max_image_edge=True)  # type: ignore[arg-type]

    # Out-of-bounds crop boxes rejected even when is_grid=False.
    oob_full = TileRegion(0, 0, 0, 250, 100, False)
    oob_grid = TileRegion(1, 150, 50, 100, 100, True)
    with pytest.raises(ValueError):
        prepare_tile_image_url(img_path, oob_full)
    with pytest.raises(ValueError):
        prepare_tile_image_url(img_path, oob_grid)

    # Valid downscale works identically to prepare_view_image.
    url, size = prepare_tile_image_url(img_path, full_tile, max_image_edge=100)
    assert url.startswith("data:image/jpeg;base64,")
    assert size == (100, 50)

    # Phase 0 model probe alignment checks.
    probe = _load_phase0_probe_module()

    # 16-bit PNG normalization in blank_metrics & prepare_frames.
    png_16 = tmp_path / "phase0_16bit.png"
    _make_16bit_scene("I;16").save(png_16, format="PNG")
    metrics_direct = probe.blank_metrics(_make_16bit_scene("I;16"))
    assert metrics_direct["luma_std"] > 10.0
    assert metrics_direct["max_block_std"] > 8.0

    prepared, comparison = probe.prepare_frames(
        [probe.Frame("f16", png_16, expected_blank=False)],
        probe.BlankThresholds(),
    )
    assert prepared[0][2] is False
    assert comparison["frames"][0]["filter_on"] == "RETAINED"

    # wevisone_token accepts < and > in target names, rejects nested delimiters & bad coords.
    parsed_angles = probe.parse_content(
        "<|object_ref_start|>size < 5m<|object_ref_end|><|box_start|>(10,20),(30,40)<|box_end|>\n"
        "<|object_ref_start|>temp > 80C<|object_ref_end|><|box_start|>(50,60),(70,80)<|box_end|>",
        "wevisone_token",
        ["size < 5m", "temp > 80C"],
    )
    assert parsed_angles == [
        ("size < 5m", (10.0, 20.0, 30.0, 40.0)),
        ("temp > 80C", (50.0, 60.0, 70.0, 80.0)),
    ]

    for bad_token in (
        "<|object_ref_start|>   <|object_ref_end|><|box_start|>(10,20),(30,40)<|box_end|>",
        "<|object_ref_start|>A<|object_ref_start|>B<|object_ref_end|>"
        "<|box_start|>(10,20),(30,40)<|box_end|>",
        "<|object_ref_start|>A<|box_start|>B<|object_ref_end|>"
        "<|box_start|>(10,20),(30,40)<|box_end|>",
        "<|object_ref_start|>A<|object_ref_end|><|box_start|>(NaN,20),(30,40)<|box_end|>",
        "<|object_ref_start|>A<|object_ref_end|><|box_start|>(10,inf),(30,40)<|box_end|>",
        "<|object_ref_start|>A<|object_ref_end|><|box_start|>(10,-Infinity),(30,40)<|box_end|>",
        "<|object_ref_start|>A<|object_ref_end|><|box_start|>(10,1e309),(30,40)<|box_end|>",
        "<|object_ref_start|>A<|object_ref_end|><|box_start|>(1_000,20),(30,40)<|box_end|>",
    ):
        with pytest.raises(ValueError):
            probe.parse_content(bad_token, "wevisone_token", ["A", "B"])

    # Arbitrary-precision JSON int in map_coordinates returns None cleanly.
    tile = probe.Tile(0, 0, 0, 200, 100, False)
    mapped = probe.map_coordinates(
        [10, 10**400, 50, 80], tile, (200, 100), (200, 100), "normalized"
    )
    assert mapped is None
