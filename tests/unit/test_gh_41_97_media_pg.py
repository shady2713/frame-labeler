"""Regression tests for GitHub Issues #43, #54, #55, #58, #72, #73, #74, and #75."""

from __future__ import annotations

import asyncio
import errno
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import threading
from http import HTTPStatus
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from PIL import Image
from starlette.exceptions import HTTPException

from frame_labeler import SERVICE_NAME
from frame_labeler.api.routes.playground import router as playground_router
from frame_labeler.config import Config, utc_now
from frame_labeler.db.connection import Database
from frame_labeler.db.migrations import migrate
from frame_labeler.inference.guardrails import (
    GuardrailConfig,
    build_tile_regions,
    evaluate_detection_batch,
)
from frame_labeler.inference.limiter import EndpointLimiterPool, TrafficClass
from frame_labeler.inference.openai_client import OpenAIVisionClient
from frame_labeler.inference.parsers import ParserError, get_parser
from frame_labeler.inference.prompts import build_batch_prompt, build_detection_prompt
from frame_labeler.media.extractor import (
    compute_sample_timestamps_ms,
    extract_frame_to_tmp,
    run_in_thread_drain_on_cancel,
)
from frame_labeler.media.video_probe import (
    VideoProbeError,
    _parse_hms_duration,
    parse_ffprobe_output,
    probe_video,
)
from frame_labeler.playground import service as playground_service_module
from frame_labeler.playground.service import (
    PlaygroundService,
    PlaygroundStorageQuotaError,
    PlaygroundTooManySessionsError,
    PlaygroundValidationError,
)
from frame_labeler.scheduler.batching import DEFAULT_GROUP_NAME, build_batch_plan
from frame_labeler.security.csrf import CSRFMiddleware

ROOT = Path(__file__).resolve().parents[2]
PROBE_SCRIPT = ROOT / "scripts" / "phase0_probe_model.py"
SAMPLE_IMAGE = ROOT / "tests" / "fixtures" / "phase0_model" / "single_small_target.png"
CSRF_HEADERS = {"Origin": "http://testserver", "X-Requested-With": SERVICE_NAME}


def _load_phase0_probe_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("phase0_probe_model_gh4197", PROBE_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _setup_db(tmp_path: Path) -> tuple[Config, Database]:
    config = Config(data_dir=tmp_path / "data")
    config.prepare_directories()
    db = Database(config.database_path)
    migrate(db)
    return config, db


def _seed_endpoint(
    db: Database,
    *,
    endpoint_id: str,
    name: str = "Node",
    base_url: str = "http://mock.local/v1",
    model: str = "demo-vl",
    mode: str = "DETECTION",
    parser_profile: str = "json_bbox",
    max_concurrency: int = 4,
    config_version: int = 1,
) -> None:
    now = utc_now()
    with db.write_tx() as conn:
        conn.execute(
            """
            INSERT INTO endpoints (
                endpoint_id, name, base_url, model, mode, parser_profile,
                max_concurrency, timeout_sec, max_image_edge, config_version,
                enabled, archived, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, 30, 0, ?, 1, 0, ?, ?)
            """,
            (
                endpoint_id,
                name,
                base_url,
                model,
                mode,
                parser_profile,
                max_concurrency,
                config_version,
                now,
                now,
            ),
        )


def _seed_target(
    db: Database,
    *,
    target_id: str,
    name: str,
    group_name: str = "",
    description: str = "",
) -> None:
    now = utc_now()
    with db.write_tx() as conn:
        conn.execute(
            """
            INSERT INTO targets (
                target_id, name, group_name, description, archived, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, 0, ?, ?)
            """,
            (target_id, name, group_name, description, now, now),
        )


def _make_jpeg_bytes(
    size: tuple[int, int] = (200, 120),
    color: tuple[int, int, int] = (40, 120, 80),
) -> bytes:
    img = Image.new("RGB", size, color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


def _make_noisy_png_bytes(size: tuple[int, int] = (256, 256)) -> bytes:
    """Create a PNG with high-frequency stripes so JPEG encoding has predictable size."""
    img = Image.new("RGB", size)
    pixels = img.load()
    assert pixels is not None
    for y in range(size[1]):
        for x in range(size[0]):
            pixels[x, y] = ((x * 17 + y * 31) % 256, (x * 7 + y * 53) % 256, (x * 29 + y) % 256)
    buf = io.BytesIO()
    img.save(buf, format="PNG", compress_level=9)
    return buf.getvalue()


def _make_solid_png_bytes(size: tuple[int, int] = (400, 400)) -> bytes:
    """Solid-color PNG compresses tiny (~400 bytes) while JPEG expands to several KB."""
    buf = io.BytesIO()
    Image.new("RGB", size, (123, 45, 67)).save(buf, format="PNG", compress_level=9)
    return buf.getvalue()


def _chat_ok(content: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "choices": [{"finish_reason": "stop", "message": {"content": content}}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 10},
        },
    )


class _MemUpload:
    def __init__(self, filename: str, data: bytes) -> None:
        self.filename = filename
        self._buf = io.BytesIO(data)

    async def read(self, size: int = -1) -> bytes:
        return self._buf.read(size)


def _make_playground_app(
    config: Config,
    database: Database,
    service: PlaygroundService,
) -> FastAPI:
    app = FastAPI()
    app.state.config = config
    app.state.database = database
    app.state.playground_service = service
    app.state.enospc = False
    app.add_middleware(CSRFMiddleware)

    @app.exception_handler(HTTPException)
    async def http_error(_request: Request, error: HTTPException) -> JSONResponse:
        try:
            code = HTTPStatus(error.status_code).name
        except ValueError:
            code = "HTTP_ERROR"
        message = error.detail if isinstance(error.detail, str) else "请求失败"
        detail = None if isinstance(error.detail, str) else error.detail
        return JSONResponse(
            {"error_code": code, "message": message, "detail": detail},
            status_code=error.status_code,
        )

    app.include_router(playground_router)
    return app


def _dir_tree_bytes(root: Path) -> int:
    if not root.exists():
        return 0
    total = 0
    for dirpath, _dirs, files in os.walk(root):
        for fname in files:
            fpath = Path(dirpath) / fname
            if fpath.is_file() and not fpath.is_symlink():
                total += fpath.stat().st_size
    return total


# ---------------------------------------------------------------------------
# Issue #43: WeVisOne batch omission -> UNJUDGED(OMITTED_TARGET) & contradictions
# ---------------------------------------------------------------------------


def test_gh43_wevisone_answered_targets_omission_and_contradiction() -> None:
    parser = get_parser("wevisone_token", mode="DETECTION")
    tile = build_tile_regions(1000, 1000, "FULL")[0]
    batch_targets = [
        {"target_id": "t_truck", "name": "货车"},
        {"target_id": "t_helmet", "name": "安全帽"},
        {"target_id": "t_person", "name": "行人"},
    ]

    # 1. Partial response: truck positive, helmet explicit none, person omitted -> UNJUDGED.
    partial = parser.parse(
        "<ref>货车</ref><box><100><100><400><400></box>, <ref>安全帽</ref><box>none</box>",
        ["货车", "安全帽", "行人"],
    )
    assert partial.answered_targets == frozenset({"货车", "安全帽"})
    _, judgments = evaluate_detection_batch(
        partial.detections,
        batch_targets=batch_targets,
        tile=tile,
        sent_size=(1000, 1000),
        frame_size=(1000, 1000),
        config=GuardrailConfig(),
        answered_targets=partial.answered_targets,
    )
    by_id = {j.target_id: (j.status, j.reason) for j in judgments}
    assert by_id == {
        "t_truck": ("POSITIVE", None),
        "t_helmet": ("NEGATIVE", None),
        "t_person": ("UNJUDGED", "OMITTED_TARGET"),
    }

    # 2. All targets explicitly none -> all NEGATIVE.
    all_none = parser.parse(
        "<ref>货车</ref><box>none</box>, <ref>安全帽</ref><box>none</box>, "
        "<ref>行人</ref><box>None</box>",
        ["货车", "安全帽", "行人"],
    )
    assert all_none.answered_targets == frozenset({"货车", "安全帽", "行人"})
    _, j_all_none = evaluate_detection_batch(
        all_none.detections,
        batch_targets=batch_targets,
        tile=tile,
        sent_size=(1000, 1000),
        frame_size=(1000, 1000),
        config=GuardrailConfig(),
        answered_targets=all_none.answered_targets,
    )
    assert [(j.target_id, j.status, j.reason) for j in j_all_none] == [
        ("t_truck", "NEGATIVE", None),
        ("t_helmet", "NEGATIVE", None),
        ("t_person", "NEGATIVE", None),
    ]

    # 3. Partial explicit none + remaining omitted -> answered is NEGATIVE, omitted are UNJUDGED.
    part_none = parser.parse(
        "<ref>安全帽</ref><box>none</box>",
        ["货车", "安全帽", "行人"],
    )
    assert part_none.answered_targets == frozenset({"安全帽"})
    _, j_part_none = evaluate_detection_batch(
        part_none.detections,
        batch_targets=batch_targets,
        tile=tile,
        sent_size=(1000, 1000),
        frame_size=(1000, 1000),
        config=GuardrailConfig(),
        answered_targets=part_none.answered_targets,
    )
    assert {j.target_id: (j.status, j.reason) for j in j_part_none} == {
        "t_truck": ("UNJUDGED", "OMITTED_TARGET"),
        "t_helmet": ("NEGATIVE", None),
        "t_person": ("UNJUDGED", "OMITTED_TARGET"),
    }

    # 4. Contradictory answers (boxes + none or none + boxes for same canonical target) -> error.
    for contradictory in (
        "<ref>货车</ref><box><100><100><400><400></box>, <ref>货车</ref><box>none</box>",
        "<ref>货车</ref><box>none</box>, <ref> 货车 </ref><box><100><100><400><400></box>",
    ):
        with pytest.raises(ParserError) as exc_info:
            parser.parse(contradictory, ["货车", "安全帽"])
        assert exc_info.value.error_code == "PARSE_ERROR"

    # 5. Backward compat: bare "None", legacy tokens, and json_bbox keep answered_targets=None.
    assert parser.parse("None", ["货车", "安全帽"]).answered_targets is None
    assert (
        parser.parse(
            "<|object_ref_start|>货车<|object_ref_end|><|box_start|>(100,100),(400,400)<|box_end|>",
            ["货车", "安全帽"],
        ).answered_targets
        is None
    )
    json_parser = get_parser("json_bbox", mode="DETECTION")
    assert json_parser.parse("[]", ["货车"]).answered_targets is None


@pytest.mark.asyncio
async def test_gh43_playground_and_phase0_probe_mark_wevisone_omission_unjudged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, db = _setup_db(tmp_path)
    _seed_endpoint(
        db,
        endpoint_id="ep_wv",
        name="WeVisOne",
        base_url="http://wv.local/v1",
        parser_profile="wevisone_token",
    )

    content = "<ref>货车</ref><box><100><100><400><400></box>, <ref>安全帽</ref><box>none</box>"
    client_ai = OpenAIVisionClient(transport=httpx.MockTransport(lambda _r: _chat_ok(content)))
    service = PlaygroundService(config, db, openai_client=client_ai)
    try:
        up = await service.upload_media(_MemUpload("site.jpg", _make_jpeg_bytes((400, 400))))
        res = await service.run_inference(
            session_id=up["session_id"],
            endpoint_ids=["ep_wv"],
            mode="TARGET_SIMULATION",
            targets=["货车", "安全帽", "行人"],
            tile_mode="FULL",
        )
        frame = res["results"][0]["frames"][0]
        assert frame["has_partial_coverage"] is True
        by_name = {j["name"]: j for j in frame["judgments"]}
        assert by_name["货车"]["status"] == "PRESENT"
        assert by_name["货车"]["csv_value"] == "1"
        assert by_name["安全帽"]["status"] == "ABSENT"
        assert by_name["安全帽"]["csv_value"] == "0"
        assert by_name["行人"]["status"] == "UNJUDGED"
        assert by_name["行人"]["csv_value"] == ""
        assert by_name["行人"]["reasons"] == ["OMITTED_TARGET"]
    finally:
        await service.aclose()
        await client_ai.aclose()
        db.close()

    # Phase 0 probe script: verify both production and standalone parser paths.
    probe_mod = _load_phase0_probe_module()
    for use_standalone in (False, True):
        if use_standalone:
            monkeypatch.setattr(probe_mod, "_PROD_GET_PARSER", None)
        parsed, answered = probe_mod._parse_response_with_answered(
            content, "wevisone_token", ["货车", "安全帽", "行人"]
        )
        assert answered == frozenset({"货车", "安全帽"})
        tile = probe_mod.Tile(0, 0, 0, 1000, 1000, False)
        dets = [
            probe_mod.filter_detection(
                t,
                b,
                ["货车", "安全帽", "行人"],
                tile,
                (1000, 1000),
                (1000, 1000),
                "normalized",
                probe_mod.Guardrails(),
            )
            for t, b, _c in parsed
        ]
        jmap = probe_mod.detection_judgments(
            dets,
            ["货车", "安全帽", "行人"],
            True,
            answered_targets=answered,
        )
        assert jmap == {
            "货车": {"status": "POSITIVE", "reason": None},
            "安全帽": {"status": "NEGATIVE", "reason": None},
            "行人": {"status": "UNJUDGED", "reason": "OMITTED_TARGET"},
        }
        with pytest.raises(ValueError):
            probe_mod._parse_response_with_answered(
                "<ref>货车</ref><box><10><10><20><20></box>, <ref>货车</ref><box>none</box>",
                "wevisone_token",
                ["货车"],
            )
        monkeypatch.undo()


# ---------------------------------------------------------------------------
# Issue #54: Delayed video stream seeking & untrusted/invalid HMS duration tags
# ---------------------------------------------------------------------------


def test_gh54_hms_validation_and_untrusted_duration_fallback() -> None:
    # Invalid HMS values rejected strictly.
    for bad in (
        "00:00:61",
        "00:00:60",
        "00:00:60.0",
        "00:60:00",
        "00:61:10",
        "-01:00:00",
        "01.5:00:00",
        "00:01.5:00",
        "00:00:-1",
        "1e2:00:00",
        ("9" * 400) + ":00:00",
        "00:00:00.000",
    ):
        assert _parse_hms_duration(bad) is None, bad

    assert _parse_hms_duration("00:00:59.500") == pytest.approx(59.5)
    assert _parse_hms_duration("100:59:59.25") == pytest.approx(363599.25)

    base_stream = {
        "index": 0,
        "codec_type": "video",
        "width": 640,
        "height": 480,
        "disposition": {"attached_pic": 0, "default": 1},
    }

    # Repro #54: 4s container with bogus "00:00:61" stream tag falls back to 4000ms (2 frames @2s).
    res_bad_hms = parse_ffprobe_output(
        {
            "format": {"format_name": "matroska,webm", "duration": "4.000", "start_time": "0.000"},
            "streams": [{**base_stream, "tags": {"DURATION": "00:00:61"}}],
        }
    )
    assert res_bad_hms.duration_ms == 4000
    assert len(compute_sample_timestamps_ms(res_bad_hms.duration_ms, 2.0)) == 2

    # Valid HMS syntax but wildly exceeds container available duration -> untrusted -> fallback.
    res_inflated = parse_ffprobe_output(
        {
            "format": {"format_name": "matroska,webm", "duration": "4.000", "start_time": "0.000"},
            "streams": [{**base_stream, "tags": {"DURATION": "00:01:01.000"}}],
        }
    )
    assert res_inflated.duration_ms == 4000

    # Delayed Matroska video stream: audio starts at 0s, video at 2s, tags.DURATION is end PTS 5s.
    res_delayed_mkv = parse_ffprobe_output(
        {
            "format": {"format_name": "matroska,webm", "duration": "5.000", "start_time": "0.000"},
            "streams": [
                {
                    **base_stream,
                    "start_time": "2.000",
                    "tags": {"DURATION": "00:00:05.000000000"},
                }
            ],
        }
    )
    assert res_delayed_mkv.format_start_ms == 0
    assert res_delayed_mkv.stream_start_ms == 2000
    assert res_delayed_mkv.duration_ms == 3000

    # Short video + long audio in MKV (format_start_ms = -23ms AAC priming, video start = 0):
    # tags.DURATION = 4s must NOT lose 23ms!
    res_short_vid = parse_ffprobe_output(
        {
            "format": {
                "format_name": "matroska,webm",
                "duration": "12.023",
                "start_time": "-0.023",
            },
            "streams": [
                {
                    **base_stream,
                    "start_time": "0.000",
                    "tags": {"DURATION": "00:00:04.000000000"},
                }
            ],
        }
    )
    assert res_short_vid.format_start_ms == -23
    assert res_short_vid.stream_start_ms == 0
    assert res_short_vid.duration_ms == 4000
    assert len(compute_sample_timestamps_ms(res_short_vid.duration_ms, 1.0)) == 4

    # Only bogus tag and no format duration -> VideoProbeError.
    with pytest.raises(VideoProbeError):
        parse_ffprobe_output(
            {
                "format": {},
                "streams": [{**base_stream, "tags": {"DURATION": "00:00:61"}}],
            }
        )


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg/ffprobe required for delayed MKV extraction test",
)
@pytest.mark.asyncio
async def test_gh54_real_ffmpeg_delayed_mkv_rgb_colors_pts_and_playground(
    tmp_path: Path,
) -> None:
    mkv_path = tmp_path / "delayed_rgb.mkv"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=red:s=64x64:d=1:r=10",
            "-f",
            "lavfi",
            "-i",
            "color=c=green:s=64x64:d=1:r=10",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=64x64:d=1:r=10",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=44100:cl=mono:d=5",
            "-filter_complex",
            "[0:v][1:v][2:v]concat=n=3:v=1:a=0,setpts=PTS+2.0/TB[v]",
            "-map",
            "[v]",
            "-map",
            "3:a",
            "-c:v",
            "libx264",
            "-g",
            "1",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(mkv_path),
        ],
        check=True,
        timeout=30,
    )

    probe = await probe_video(mkv_path)
    assert probe.stream_start_ms == 2000
    assert probe.format_start_ms <= 0
    assert 2900 <= probe.duration_ms <= 3100, f"expected ~3000ms, got {probe.duration_ms}"

    seek_offset_ms = max(0, probe.stream_start_ms - probe.format_start_ms)
    # Extract at relative 500ms (RED), 1500ms (GREEN), 2500ms (BLUE).
    for target_ms, dominant_channel in ((500, 0), (1500, 1), (2500, 2)):
        out_jpg = tmp_path / f"frame_{target_ms}.jpg"
        extracted = await extract_frame_to_tmp(
            video_path=mkv_path,
            stream_index=probe.stream_index,
            target_t_ms=target_ms,
            stream_start_ms=probe.stream_start_ms,
            tmp_jpg_path=out_jpg,
            seek_offset_ms=seek_offset_ms,
        )
        assert extracted.actual_pts_ms is not None
        assert abs(extracted.actual_pts_ms - target_ms) <= 150
        with Image.open(out_jpg) as img:
            r, g, b = img.getpixel((32, 32))
        channels = (r, g, b)
        assert channels[dominant_channel] > 100
        for idx, val in enumerate(channels):
            if idx != dominant_channel:
                assert val < 40, f"at {target_ms}ms got RGB={channels}"

    # Verify Playground video upload also seeks with stream offset and yields RGB frames.
    config, db = _setup_db(tmp_path)
    service = PlaygroundService(config, db)
    try:
        sess = await service.upload_media(
            _MemUpload("delayed_rgb.mkv", mkv_path.read_bytes()),
            interval_sec=1.0,
            max_frames=5,
        )
        assert sess["frame_count"] == 3
        for idx, dominant_channel in enumerate((0, 1, 2)):
            frame = sess["frames"][idx]
            assert abs(frame["actual_pts_ms"] - (500 + idx * 1000)) <= 150
            fpath = service.get_frame_path(sess["session_id"], frame["file_name"])
            with Image.open(fpath) as img:
                rgb = img.getpixel((32, 32))
            assert rgb[dominant_channel] > 100
            for c_idx, val in enumerate(rgb):
                if c_idx != dominant_channel:
                    assert val < 40
    finally:
        await service.aclose()
        db.close()


# ---------------------------------------------------------------------------
# Issue #55: EndpointLimiterPool versioned set_limit rejects stale overwrites
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gh55_limiter_set_limit_version_prevents_stale_overwrite() -> None:
    pool = EndpointLimiterPool()

    # Order 1: Newer update (version=2, limit=2) wins over late cold-start (version=1, limit=6).
    pool.set_limit("ep_race_1", 2, version=2)
    pool.set_limit("ep_race_1", 6, version=1)
    assert pool.snapshot("ep_race_1").max_concurrency == 2

    # Verify actual runtime enforcement stays capped at 2.
    entered = [asyncio.Event() for _ in range(3)]
    release = asyncio.Event()

    async def _worker(idx: int) -> None:
        async with pool.acquire("ep_race_1", 6, TrafficClass.MAIN_TASK):
            entered[idx].set()
            await release.wait()

    tasks = [asyncio.create_task(_worker(i)) for i in range(3)]
    await asyncio.wait_for(entered[0].wait(), timeout=1.0)
    await asyncio.wait_for(entered[1].wait(), timeout=1.0)
    await asyncio.sleep(0.02)
    assert not entered[2].is_set()
    assert pool.snapshot("ep_race_1").in_flight_total == 2

    # Newer version=3 increases limit to 3 -> queued 3rd worker wakes immediately.
    pool.set_limit("ep_race_1", 3, version=3)
    await asyncio.wait_for(entered[2].wait(), timeout=1.0)
    assert pool.snapshot("ep_race_1").in_flight_total == 3

    release.set()
    await asyncio.gather(*tasks)

    # Order 2: Cold-start init (version=1, limit=6) first, then update (version=2, limit=2).
    pool.set_limit("ep_race_2", 6, version=1)
    assert pool.snapshot("ep_race_2").max_concurrency == 6
    pool.set_limit("ep_race_2", 2, version=2)
    assert pool.snapshot("ep_race_2").max_concurrency == 2
    # Idempotent same-version update succeeds; older version=1 ignored.
    pool.set_limit("ep_race_2", 2, version=2)
    pool.set_limit("ep_race_2", 5, version=1)
    assert pool.snapshot("ep_race_2").max_concurrency == 2

    # Unversioned set_limit preserves legacy unconditional behavior.
    pool.set_limit("ep_race_2", 4)
    assert pool.snapshot("ep_race_2").max_concurrency == 4

    # Invalid versions rejected.
    for bad_ver in (True, -1, "2"):
        with pytest.raises(ValueError):
            pool.set_limit("ep_race_2", 2, version=bad_ver)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Issue #58: Cancel drains worker threads before releasing active_ops / rmtree
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gh58_cancel_drains_reader_thread_before_session_delete(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Direct unit test of run_in_thread_drain_on_cancel with repeated cancellations & errors.
    started = threading.Event()
    release = threading.Event()
    exited = threading.Event()

    def _blocking_work(should_fail: bool = False) -> str:
        started.set()
        release.wait(timeout=5.0)
        exited.set()
        if should_fail:
            raise ValueError("decode error after cancel")
        return "done"

    t_drain = asyncio.create_task(run_in_thread_drain_on_cancel(_blocking_work, False))
    await asyncio.wait_for(asyncio.get_running_loop().run_in_executor(None, started.wait, 5.0), 5.0)
    # Repeated cancellations while worker thread is still running.
    t_drain.cancel()
    await asyncio.sleep(0.02)
    t_drain.cancel()
    await asyncio.sleep(0.02)
    assert not t_drain.done()
    assert not exited.is_set()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await t_drain
    assert exited.is_set()

    # Worker raising decode exception during post-cancel drain still propagates CancelledError.
    started.clear()
    release.clear()
    exited.clear()
    t_err = asyncio.create_task(run_in_thread_drain_on_cancel(_blocking_work, True))
    await asyncio.wait_for(asyncio.get_running_loop().run_in_executor(None, started.wait, 5.0), 5.0)
    t_err.cancel()
    await asyncio.sleep(0.02)
    assert not t_err.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await t_err
    assert exited.is_set()

    # Full Playground repro: pause JPEG decode thread at barrier, cancel inference, delete session.
    config, db = _setup_db(tmp_path)
    _seed_endpoint(db, endpoint_id="ep1", name="Node1")
    client_ai = OpenAIVisionClient(transport=httpx.MockTransport(lambda _r: _chat_ok("ok")))
    service = PlaygroundService(config, db, openai_client=client_ai)
    try:
        up = await service.upload_media(_MemUpload("a.jpg", _make_jpeg_bytes()))
        sid = up["session_id"]
        session = service._sessions[sid]
        session_dir = session.session_dir

        real_prepare = playground_service_module.prepare_tile_image_url
        barrier = threading.Barrier(2, timeout=5.0)
        read_succeeded = threading.Event()
        read_failed: list[BaseException] = []

        def _paused_prepare(path: Path, tile: Any, **kwargs: Any) -> Any:
            barrier.wait()
            # Block until test releases barrier after cancelling run_inference and starting delete.
            barrier.wait()
            try:
                res = real_prepare(path, tile, **kwargs)
                read_succeeded.set()
                return res
            except BaseException as exc:
                read_failed.append(exc)
                raise

        monkeypatch.setattr(playground_service_module, "prepare_tile_image_url", _paused_prepare)

        run_task = asyncio.create_task(
            service.run_inference(
                session_id=sid,
                endpoint_ids=["ep1"],
                mode="TARGET_SIMULATION",
                targets=["车辆"],
                tile_mode="FULL",
            )
        )
        # Wait until worker thread actually entered _paused_prepare.
        await asyncio.get_running_loop().run_in_executor(None, barrier.wait)

        # Cancel run_inference (twice!) AND concurrently trigger session deletion.
        run_task.cancel()
        delete_task = asyncio.create_task(service.delete_session(sid))
        await asyncio.sleep(0.05)
        run_task.cancel()
        await asyncio.sleep(0.05)

        # Worker thread is still alive: active_ops MUST remain >= 1 and directory MUST exist!
        assert session.active_ops >= 1
        assert session_dir.exists()
        assert not run_task.done()
        assert not delete_task.done()

        # Release worker thread: decode succeeds cleanly, THEN active_ops -> 0 and dir is deleted!
        await asyncio.get_running_loop().run_in_executor(None, barrier.wait)
        with pytest.raises(asyncio.CancelledError):
            await run_task
        await asyncio.wait_for(delete_task, timeout=5.0)
        assert read_succeeded.is_set()
        assert read_failed == []
        assert session.active_ops == 0
        assert not session_dir.exists()
        assert sid not in service._sessions
    finally:
        await service.aclose()
        await client_ai.aclose()
        db.close()


# ---------------------------------------------------------------------------
# Issue #73: WeVisOne coord_space validation + Playground group batching parity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gh73_wevisone_pixels_rejected_and_playground_group_batching_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. prompts.py: wevisone_token prompt unchanged (no description) and rejects pixels.
    targets_sample = [
        {"target_id": "t1", "name": "货车", "description": "heavy truck"},
        {"target_id": "t2", "name": "安全帽", "description": "hard hat"},
    ]
    assert (
        build_detection_prompt(
            targets_sample, parser_profile="wevisone_token", coord_space="normalized"
        )
        == "Locate all the instances that match the following description: 货车. 安全帽."
    )
    with pytest.raises(ValueError, match="wevisone_token"):
        build_detection_prompt(
            targets_sample, parser_profile="wevisone_token", coord_space="pixels"
        )
    with pytest.raises(ValueError, match="wevisone_token"):
        build_batch_prompt(
            targets_sample,
            mode="DETECTION",
            parser_profile="wevisone_token",
            coord_space="pixels",
        )

    # 2. Phase 0 script rejects wevisone_token + pixels in both prod & standalone + CLI.
    probe_mod = _load_phase0_probe_module()
    with pytest.raises(ValueError, match="wevisone_token"):
        probe_mod.make_prompt("wevisone_token", ["A"], "pixels")
    monkeypatch.setattr(probe_mod, "_PROD_BUILD_BATCH_PROMPT", None)
    with pytest.raises(ValueError, match="wevisone_token"):
        probe_mod.make_prompt("wevisone_token", ["A"], "pixels")
    monkeypatch.undo()

    cli_res = subprocess.run(
        [
            sys.executable,
            "-B",
            str(PROBE_SCRIPT),
            "--profile",
            "wevisone_token",
            "--coord-space",
            "pixels",
            "--target",
            "A",
            str(SAMPLE_IMAGE),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert cli_res.returncode != 0
    assert "wevisone_token" in cli_res.stderr

    # 3. Playground HTTP 400 on wevisone_token + pixels, AND strict group batching parity.
    config, db = _setup_db(tmp_path)
    _seed_endpoint(
        db,
        endpoint_id="ep_wv",
        name="WV",
        base_url="http://wv.local/v1",
        parser_profile="wevisone_token",
    )
    _seed_endpoint(
        db,
        endpoint_id="ep_json",
        name="JB",
        base_url="http://jb.local/v1",
        parser_profile="json_bbox",
    )
    # Seed 2 distinct groups plus an empty-group target (normalizes to DEFAULT_GROUP_NAME).
    _seed_target(db, target_id="t_b2", name="推土机", group_name="B组")
    _seed_target(db, target_id="t_a1", name="挖掘机", group_name="A组")
    _seed_target(db, target_id="t_b1", name="起重机", group_name="B组")
    _seed_target(db, target_id="t_a2", name="装载机", group_name="A组")
    _seed_target(db, target_id="t_def", name="安全帽", group_name="")

    seen_batches: list[list[str]] = []

    def _capture_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        text = body["messages"][-1]["content"][1]["text"]
        first_line = text.splitlines()[0]
        names = json.loads(first_line.removeprefix("Targets: "))
        seen_batches.append(names)
        return _chat_ok("[]")

    client_ai = OpenAIVisionClient(transport=httpx.MockTransport(_capture_handler))
    service = PlaygroundService(config, db, openai_client=client_ai)
    app = _make_playground_app(config, db, service)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            up = await client.post(
                "/api/playground/upload",
                files={"file": ("img.jpg", _make_jpeg_bytes((200, 200)), "image/jpeg")},
                headers=CSRF_HEADERS,
            )
            assert up.status_code == 200
            sid = up.json()["session_id"]

            # Reject wevisone_token + pixels with HTTP 400.
            bad_resp = await client.post(
                "/api/playground/run",
                json={
                    "session_id": sid,
                    "endpoint_ids": ["ep_wv"],
                    "mode": "TARGET_SIMULATION",
                    "target_ids": ["t_a1"],
                    "coord_space": "pixels",
                },
                headers=CSRF_HEADERS,
            )
            assert bad_resp.status_code == 400
            assert "wevisone_token" in bad_resp.json()["message"]

            # Compare Playground batches against build_batch_plan with batch_size=8 for both units.
            expected_targets = [
                {"target_id": "t_a1", "name": "挖掘机", "group_name": "A组"},
                {"target_id": "t_a2", "name": "装载机", "group_name": "A组"},
                {"target_id": "t_b1", "name": "起重机", "group_name": "B组"},
                {"target_id": "t_b2", "name": "推土机", "group_name": "B组"},
                {"target_id": "t_def", "name": "安全帽", "group_name": DEFAULT_GROUP_NAME},
            ]
            name_by_id = {t["target_id"]: t["name"] for t in expected_targets}
            expected_plan = build_batch_plan(expected_targets, 8)
            expected_batch_names = [
                [name_by_id[tid] for tid in entry["target_ids"]] for entry in expected_plan
            ]
            # 3 separate groups -> 3 batches even with batch_size=8!
            assert len(expected_batch_names) == 3

            for coord_space in ("normalized", "pixels"):
                seen_batches.clear()
                ok_resp = await client.post(
                    "/api/playground/run",
                    json={
                        "session_id": sid,
                        "endpoint_ids": ["ep_json"],
                        "mode": "TARGET_SIMULATION",
                        "target_ids": ["t_b2", "t_a1", "t_b1", "t_a2", "t_def"],
                        "batch_size": 8,
                        "coord_space": coord_space,
                        "tile_mode": "FULL",
                    },
                    headers=CSRF_HEADERS,
                )
                assert ok_resp.status_code == 200, ok_resp.text
                # Every batch matches build_batch_plan strictly within groups (never mixed).
                assert sorted(seen_batches) == sorted(expected_batch_names)
                resolved_by_id = {t["target_id"]: t for t in ok_resp.json()["targets"]}
                assert resolved_by_id["t_def"]["group_name"] == DEFAULT_GROUP_NAME
    finally:
        await service.aclose()
        await client_ai.aclose()
        db.close()


# ---------------------------------------------------------------------------
# Issue #74: Post-limiter view preparation, single-flight dedup & ref-counted eviction
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gh74_post_limiter_view_cache_dedup_and_no_error_caching(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, db = _setup_db(tmp_path)
    _seed_endpoint(
        db,
        endpoint_id="ep_slow",
        name="SlowNode",
        base_url="http://slow.local/v1",
        max_concurrency=2,
    )
    limiter = EndpointLimiterPool()

    # 1. TARGET_SIMULATION: 4 tiles (GRID_2X2) x 3 batches (24 targets, batch_size=8) = 12 requests
    #    must only encode 4 unique views, ALWAYS inside limiter slot!
    real_prepare = playground_service_module.prepare_tile_image_url
    prepare_calls: list[tuple[str, tuple[int, int, int, int], int]] = []
    pre_limiter_violations: list[int] = []
    in_flight_prep = 0
    peak_prep = 0

    def _tracked_prepare(frame_file: Path, tile: Any, *, max_image_edge: int = 0) -> Any:
        nonlocal in_flight_prep, peak_prep
        snap = limiter.snapshot("ep_slow")
        if snap.in_flight_total < 1:
            pre_limiter_violations.append(snap.in_flight_total)
        in_flight_prep += 1
        peak_prep = max(peak_prep, in_flight_prep)
        try:
            prepare_calls.append((frame_file.name, tile.crop_box, max_image_edge))
            return real_prepare(frame_file, tile, max_image_edge=max_image_edge)
        finally:
            in_flight_prep -= 1

    monkeypatch.setattr(playground_service_module, "prepare_tile_image_url", _tracked_prepare)

    delivered_targets: set[str] = set()

    async def _slow_vision(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        text = body["messages"][-1]["content"][1]["text"]
        if text.startswith("Targets: "):
            names = json.loads(text.splitlines()[0].removeprefix("Targets: "))
            delivered_targets.update(names)
        await asyncio.sleep(0.015)
        return _chat_ok("[]")

    client_ai = OpenAIVisionClient(transport=httpx.MockTransport(_slow_vision))
    service = PlaygroundService(config, db, limiter=limiter, openai_client=client_ai)
    try:
        up = await service.upload_media(_MemUpload("wide.jpg", _make_jpeg_bytes((400, 400))))
        sid = up["session_id"]
        target_words = [f"obj_{i:02d}" for i in range(24)]

        res = await service.run_inference(
            session_id=sid,
            endpoint_ids=["ep_slow"],
            mode="TARGET_SIMULATION",
            targets=target_words,
            tile_mode="GRID_2X2",
            batch_size=8,
        )
        frame = res["results"][0]["frames"][0]
        assert frame["ok"] is True
        assert len(frame["batches"]) == 12
        # Ordering preserved strictly by (tile_index, batch_index).
        assert [(b["tile_index"], b["batch_index"]) for b in frame["batches"]] == [
            (tile_i, batch_i) for tile_i in range(4) for batch_i in range(3)
        ]
        assert delivered_targets == set(target_words)
        assert pre_limiter_violations == []
        # 4 unique tiles encoded ONCE each (not 12 times!).
        assert len(prepare_calls) == 4
        assert peak_prep <= 2

        # 2. FREE_PROMPT also acquires limiter BEFORE preparing image.
        prepare_calls.clear()
        pre_limiter_violations.clear()
        free_res = await service.run_inference(
            session_id=sid,
            endpoint_ids=["ep_slow"],
            mode="FREE_PROMPT",
            prompt="describe image",
        )
        assert free_res["results"][0]["ok"] is True
        assert pre_limiter_violations == []
        assert len(prepare_calls) == 1

        # 3. FRAME_READ_ERROR is NEVER cached across batches of the same view.
        _seed_endpoint(
            db,
            endpoint_id="ep_seq",
            name="SeqNode",
            base_url="http://seq.local/v1",
            max_concurrency=1,
        )
        flaky_attempts = [0]

        def _fail_first_prepare(frame_file: Path, tile: Any, *, max_image_edge: int = 0) -> Any:
            flaky_attempts[0] += 1
            if flaky_attempts[0] == 1:
                raise OSError(errno.EIO, "transient read error")
            return real_prepare(frame_file, tile, max_image_edge=max_image_edge)

        monkeypatch.setattr(
            playground_service_module, "prepare_tile_image_url", _fail_first_prepare
        )
        flaky_res = await service.run_inference(
            session_id=sid,
            endpoint_ids=["ep_seq"],
            mode="TARGET_SIMULATION",
            targets=["t1", "t2"],
            tile_mode="FULL",
            batch_size=1,
        )
        batches = flaky_res["results"][0]["frames"][0]["batches"]
        assert flaky_attempts[0] == 2
        assert batches[0]["ok"] is False and batches[0]["error_code"] == "FRAME_READ_ERROR"
        assert batches[1]["ok"] is True
    finally:
        await service.aclose()
        await client_ai.aclose()
        db.close()


# ---------------------------------------------------------------------------
# Issue #75 & #72: Zero-overdraft quotas, deletion accounting/retry, ENOSPC detail=None
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gh75_image_upload_zero_overdraft_and_quota_rejection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, db = _setup_db(tmp_path)
    # Noisy PNG has substantial raw & JPEG sizes; pick quota strictly between max(raw, jpg) and sum.
    raw_png = _make_noisy_png_bytes((180, 180))
    # Measure exact baked JPEG size first in an isolated temp path.
    probe_raw = tmp_path / "probe.png"
    probe_raw.write_bytes(raw_png)
    _, _, probe_jpeg_bytes = playground_service_module._encode_uploaded_image_to_bytes(
        probe_raw, max_image_pixels=10_000_000
    )
    raw_size = len(raw_png)
    baked_size = len(probe_jpeg_bytes)
    # Quota fits max(raw, baked) + 512 bytes, but is strictly smaller than raw + baked!
    tight_quota = max(raw_size, baked_size) + 512
    assert tight_quota < raw_size + baked_size

    observed_disk_peaks: list[int] = []
    real_write_bytes = playground_service_module._write_bytes_to_path

    def _spy_write(dest_path: Path, data: bytes) -> None:
        observed_disk_peaks.append(_dir_tree_bytes(config.playground_tmp_dir))
        real_write_bytes(dest_path, data)
        observed_disk_peaks.append(_dir_tree_bytes(config.playground_tmp_dir))

    monkeypatch.setattr(playground_service_module, "_write_bytes_to_path", _spy_write)

    service = PlaygroundService(config, db, max_storage_bytes=tight_quota)
    try:
        sess = await service.upload_media(_MemUpload("noisy.png", raw_png))
        assert sess["frame_count"] == 1
        assert sess["size_bytes"] == baked_size
        # Before writing frame_000.jpg, raw file was already deleted (0 bytes on disk!).
        assert observed_disk_peaks[0] == 0
        assert max(observed_disk_peaks) == baked_size <= tight_quota
        assert service._current_used_bytes() == baked_size
    finally:
        await service.aclose()

    # Solid PNG compresses tiny (<500B), while baked JPEG is larger (~2KB).
    # Set quota between raw_solid and baked_solid -> MUST fail 507 BEFORE writing dest_path!
    solid_png = _make_solid_png_bytes((400, 400))
    solid_raw = tmp_path / "solid.png"
    solid_raw.write_bytes(solid_png)
    _, _, solid_jpeg = playground_service_module._encode_uploaded_image_to_bytes(
        solid_raw, max_image_pixels=10_000_000
    )
    assert len(solid_png) < len(solid_jpeg)
    tiny_quota = len(solid_png) + 100
    assert tiny_quota < len(solid_jpeg)

    write_called = [False]

    def _forbid_write(dest_path: Path, data: bytes) -> None:
        write_called[0] = True
        real_write_bytes(dest_path, data)

    monkeypatch.setattr(playground_service_module, "_write_bytes_to_path", _forbid_write)
    service2 = PlaygroundService(config, db, max_storage_bytes=tiny_quota)
    try:
        service2.clear_tmp_dir()
        with pytest.raises(PlaygroundStorageQuotaError):
            await service2.upload_media(_MemUpload("solid.png", solid_png))
        assert write_called[0] is False
        assert _dir_tree_bytes(config.playground_tmp_dir) == 0
        assert service2._current_used_bytes() == 0
    finally:
        await service2.aclose()
        db.close()


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg/ffprobe required for video zero-overdraft quota test",
)
@pytest.mark.asyncio
async def test_gh75_video_upload_zero_overdraft_under_tight_quota(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, db = _setup_db(tmp_path)
    vid_path = tmp_path / "clip.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=4:size=160x120:rate=10",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(vid_path),
        ],
        check=True,
        timeout=30,
    )
    vid_bytes = vid_path.read_bytes()

    # Measure total extracted frame size with generous quota first.
    probe_service = PlaygroundService(config, db)
    try:
        full_sess = await probe_service.upload_media(
            _MemUpload("clip.mp4", vid_bytes), interval_sec=1.0, max_frames=4
        )
        frame_sizes = [f["size_bytes"] for f in full_sess["frames"]]
        assert len(frame_sizes) == 4
        await probe_service.delete_session(full_sess["session_id"])
    finally:
        await probe_service.aclose()

    # Tight quota allows raw video + first frame, but NOT raw video + all 4 frames.
    tight_quota = len(vid_bytes) + frame_sizes[0] + 64
    assert tight_quota < len(vid_bytes) + sum(frame_sizes)

    disk_samples: list[int] = []
    real_write = playground_service_module._write_bytes_to_path

    def _spy_video_write(dest_path: Path, data: bytes) -> None:
        real_write(dest_path, data)
        disk_samples.append(_dir_tree_bytes(config.playground_tmp_dir))

    monkeypatch.setattr(playground_service_module, "_write_bytes_to_path", _spy_video_write)
    tight_service = PlaygroundService(config, db, max_storage_bytes=tight_quota)
    try:
        with pytest.raises(PlaygroundStorageQuotaError):
            await tight_service.upload_media(
                _MemUpload("clip.mp4", vid_bytes), interval_sec=1.0, max_frames=4
            )
        # Disk usage NEVER exceeded tight_quota at any write point!
        assert disk_samples
        assert max(disk_samples) <= tight_quota
        # After rollback cleanup, zero bytes remain on disk and in accounting.
        assert _dir_tree_bytes(config.playground_tmp_dir) == 0
        assert tight_service._current_used_bytes() == 0
    finally:
        await tight_service.aclose()
        db.close()


@pytest.mark.asyncio
async def test_gh75_and_gh72_deletion_failure_accounting_retry_and_enospc_detail_none(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, db = _setup_db(tmp_path)
    img_bytes = _make_jpeg_bytes((160, 120))
    service = PlaygroundService(config, db, max_sessions=1)
    app = _make_playground_app(config, db, service)
    real_rmtree = shutil.rmtree

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            up = await client.post(
                "/api/playground/upload",
                files={"file": ("a.jpg", img_bytes, "image/jpeg")},
                headers=CSRF_HEADERS,
            )
            assert up.status_code == 200
            sid = up.json()["session_id"]
            sdir = config.playground_tmp_dir / sid
            orig_bytes = up.json()["size_bytes"]
            assert service._current_used_bytes() == orig_bytes

            # 1. Inject rmtree PermissionError -> HTTP 500, session retained & quota accounted!
            def _failing_rmtree(path: Any, *args: Any, **kwargs: Any) -> None:
                raise PermissionError(errno.EACCES, "simulated rmtree failure", str(path))

            monkeypatch.setattr(playground_service_module.shutil, "rmtree", _failing_rmtree)

            r_fail = await client.delete(f"/api/playground/sessions/{sid}", headers=CSRF_HEADERS)
            assert r_fail.status_code == 500
            assert "deleted" not in r_fail.json()
            assert str(sdir) not in r_fail.text
            assert sid in service._sessions
            assert service._sessions[sid].deleting is True
            assert service._sessions[sid]._delete_task is None
            assert service._current_used_bytes() == orig_bytes

            # 2. Attempting a new upload when max_sessions=1 fails cleanly (429) without looping!
            with pytest.raises(PlaygroundTooManySessionsError):
                await asyncio.wait_for(
                    service.upload_media(_MemUpload("b.jpg", img_bytes)), timeout=2.0
                )

            # 3. Restore rmtree and issue two concurrent DELETE retries -> succeeds once, 0 bytes!
            monkeypatch.setattr(playground_service_module.shutil, "rmtree", real_rmtree)
            r1, r2 = await asyncio.gather(
                client.delete(f"/api/playground/sessions/{sid}", headers=CSRF_HEADERS),
                client.delete(f"/api/playground/sessions/{sid}", headers=CSRF_HEADERS),
            )
            assert r1.status_code == 200 and r1.json() == {"session_id": sid, "deleted": True}
            # Concurrent second DELETE joins the same delete task (200) or sees 404 after pop.
            assert r2.status_code in (200, 404)
            assert not sdir.exists()
            assert sid not in service._sessions
            assert service._current_used_bytes() == 0

            # 4. Failed upload cleanup error tracks residual bytes until next cleanup succeeds.
            monkeypatch.setattr(playground_service_module.shutil, "rmtree", _failing_rmtree)
            with pytest.raises(PlaygroundValidationError):
                await service.upload_media(_MemUpload("corrupt.jpg", b"not-a-valid-jpeg-payload"))
            # Residual directory still exists and its bytes are tracked in _current_used_bytes().
            assert len(service._residual_failed_dirs) == 1
            assert service._current_used_bytes() >= 0
            monkeypatch.setattr(playground_service_module.shutil, "rmtree", real_rmtree)
            await service.cleanup_expired_sessions()
            assert service._residual_failed_dirs == {}
            assert service._current_used_bytes() == 0

            # 5. Issue #72: ENOSPC on upload returns 507 with detail=None (no OS path leaked).
            def _enospc_bake(*_args: Any, **_kwargs: Any) -> tuple[int, int, int]:
                raise OSError(errno.ENOSPC, "No space left on device: /secret/host/path")

            monkeypatch.setattr(playground_service_module, "_bake_uploaded_image", _enospc_bake)
            r_enospc = await client.post(
                "/api/playground/upload",
                files={"file": ("diskfull.jpg", img_bytes, "image/jpeg")},
                headers=CSRF_HEADERS,
            )
            assert r_enospc.status_code == 507
            body = r_enospc.json()
            assert body["error_code"] == "ENOSPC"
            assert body["detail"] is None
            assert "/secret/host/path" not in r_enospc.text
    finally:
        await service.aclose()
        db.close()
