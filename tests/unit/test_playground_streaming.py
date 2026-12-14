"""Regression tests for Playground progressive NDJSON streaming and cancellation."""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from frame_labeler import SERVICE_NAME
from frame_labeler.api.app import create_app
from frame_labeler.config import Config, utc_now
from frame_labeler.db.connection import Database
from frame_labeler.db.migrations import migrate
from frame_labeler.inference.openai_client import OpenAIVisionClient
from frame_labeler.playground.service import FrameMeta, PlaygroundService, PlaygroundSession

CSRF_HEADERS = {"Origin": "http://testserver", "X-Requested-With": SERVICE_NAME}

_FRONTEND_HELPER_PATH = Path(__file__).with_name("test_audit_fixes_frontend.py")
_SPEC = importlib.util.spec_from_file_location("_audit_fe_helper_stream", _FRONTEND_HELPER_PATH)
assert _SPEC and _SPEC.loader
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)
_run_node_test = _MOD._run_node_test


def _setup_env(tmp_path: Path, *, max_concurrency: int = 4) -> tuple[Config, Database]:
    config = Config(data_dir=tmp_path / "data")
    config.prepare_directories()
    db = Database(config.database_path)
    migrate(db)
    now = utc_now()
    with db.write_tx() as conn:
        conn.execute(
            """
            INSERT INTO endpoints (
                endpoint_id, name, base_url, model, mode, parser_profile,
                max_concurrency, timeout_sec, max_image_edge, config_version,
                enabled, archived, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, 30, 0, 1, 1, 0, ?, ?)
            """,
            (
                "ep_stream",
                "StreamNode",
                "http://fake-stream.local/v1",
                "demo-vl",
                "DETECTION",
                "json_bbox",
                max_concurrency,
                now,
                now,
            ),
        )
    return config, db


def _seed_multi_frame_session(
    service: PlaygroundService,
    *,
    session_id: str = "pg_stream_test",
    num_frames: int = 3,
) -> PlaygroundSession:
    sdir = service.config.playground_tmp_dir / session_id
    sdir.mkdir(parents=True, exist_ok=True)
    frames: dict[str, FrameMeta] = {}
    total_bytes = 0
    for idx in range(num_frames):
        fname = f"frame_{idx:03d}.jpg"
        fpath = sdir / fname
        img = Image.new("RGB", (320, 180), color=(40 + idx * 30, 80, 120))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=85)
        raw = buf.getvalue()
        fpath.write_bytes(raw)
        total_bytes += len(raw)
        frames[fname] = FrameMeta(
            frame_index=idx,
            file_name=fname,
            width=320,
            height=180,
            target_t_ms=(idx + 1) * 1000,
            actual_pts_ms=(idx + 1) * 1000,
            size_bytes=len(raw),
        )
    now_mono = time.monotonic()
    sess = PlaygroundSession(
        session_id=session_id,
        session_dir=sdir,
        media_type="VIDEO",
        original_filename="demo.mp4",
        created_at=now_mono,
        created_at_iso=utc_now(),
        last_accessed_at=now_mono,
        size_bytes=total_bytes,
        registered_frames=frames,
    )
    service._sessions[session_id] = sess
    return sess


def test_playground_run_stream_endpoint_ndjson_order_and_prevalidation(tmp_path: Path) -> None:
    """POST /api/playground/run/stream emits init -> frames -> endpoint_done -> done
    and returns HTTP 400/404 JSON on invalid input without leaking session holds."""
    config, db = _setup_env(tmp_path, max_concurrency=4)
    call_counter = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_counter
        call_counter += 1
        body = {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "content": json.dumps(
                            [{"target": "car", "bbox": [100, 100, 300, 300]}]
                        )
                    },
                }
            ],
            "usage": {"prompt_tokens": 50, "completion_tokens": 20},
        }
        return httpx.Response(200, json=body)

    vision_client = OpenAIVisionClient(transport=httpx.MockTransport(handler))
    service = PlaygroundService(config=config, database=db, openai_client=vision_client)

    app = create_app(config=config)
    with TestClient(app) as client:
        app.state.playground_service = service
        _seed_multi_frame_session(service, num_frames=3)
        # 1. Pre-stream validation failure returns HTTP 404 JSON, not 200 NDJSON
        bad_resp = client.post(
            "/api/playground/run/stream",
            headers=CSRF_HEADERS,
            json={
                "session_id": "pg_missing",
                "endpoint_ids": ["ep_stream"],
                "mode": "TARGET_SIMULATION",
                "targets": ["car"],
            },
        )
        assert bad_resp.status_code == 404

        # 2. Valid stream emits init, 3 frame events, endpoint_done, done
        events: list[dict[str, Any]] = []
        with client.stream(
            "POST",
            "/api/playground/run/stream",
            headers=CSRF_HEADERS,
            json={
                "session_id": "pg_stream_test",
                "endpoint_ids": ["ep_stream"],
                "mode": "TARGET_SIMULATION",
                "targets": ["car"],
                "tile_mode": "FULL",
            },
        ) as resp:
            assert resp.status_code == 200
            assert "application/x-ndjson" in resp.headers.get("content-type", "")
            for line in resp.iter_lines():
                if line.strip():
                    events.append(json.loads(line))

        types = [ev["type"] for ev in events]
        assert types[0] == "init"
        assert types.count("frame") == 3
        assert types[-2] == "endpoint_done"
        assert types[-1] == "done"
        assert call_counter == 3
        done_payload = events[-1]["payload"]
        assert len(done_payload["results"]) == 1
        assert done_payload["results"][0]["ok"] is True
        assert [f["file_name"] for f in done_payload["results"][0]["frames"]] == [
            "frame_000.jpg",
            "frame_001.jpg",
            "frame_002.jpg",
        ]

        # 3. Session refcount released cleanly after stream ends
        del_resp = client.delete("/api/playground/sessions/pg_stream_test", headers=CSRF_HEADERS)
        assert del_resp.status_code == 200


@pytest.mark.asyncio
async def test_stream_frame_priority_grid2x2_and_early_cancel_releases_session(
    tmp_path: Path,
) -> None:
    """In GRID_2X2 (4 tiles) with max_concurrency=4, frame_000 finishes before frame_001 starts,
    and closing the stream early cancels remaining tasks and releases the session hold."""
    config, db = _setup_env(tmp_path, max_concurrency=4)
    started_calls = 0
    cancelled_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal started_calls, cancelled_calls
        started_calls += 1
        call_num = started_calls
        try:
            # First 4 calls (frame_000's 4 tiles) complete quickly; later calls wait longer
            await asyncio.sleep(0.01 if call_num <= 4 else 0.5)
        except asyncio.CancelledError:
            cancelled_calls += 1
            raise
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps(
                                [{"target": "car", "bbox": [100, 100, 300, 300]}]
                            )
                        },
                    }
                ],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10},
            },
        )

    vision_client = OpenAIVisionClient(transport=httpx.MockTransport(handler))
    service = PlaygroundService(config=config, database=db, openai_client=vision_client)
    sess = _seed_multi_frame_session(service, num_frames=3)

    stream = await service.open_inference_stream(
        session_id=sess.session_id,
        endpoint_ids=["ep_stream"],
        mode="TARGET_SIMULATION",
        targets=["car"],
        tile_mode="GRID_2X2",
        tile_overlap=0.15,
    )

    init_ev = await stream.__anext__()
    assert init_ev["type"] == "init"

    first_frame_ev = await stream.__anext__()
    assert first_frame_ev["type"] == "frame"
    assert first_frame_ev["frame"]["file_name"] == "frame_000.jpg"
    assert first_frame_ev["frame"]["ok"] is True
    # Only frame_000's 4 tiles had to complete before frame_000 was yielded
    assert started_calls >= 4
    assert started_calls <= 8

    # Close stream immediately (simulating user clicking "停止分析")
    await stream.aclose()

    # Session refcount must be back to 0 so deletion succeeds immediately
    assert sess.active_ops == 0
    await service.delete_session(sess.session_id)
    assert sess.session_id not in service._sessions
    await vision_client.aclose()


def test_frontend_progressive_streaming_autoseek_and_stop_cancel() -> None:
    """Verify apiFetchStream NDJSON chunking and playground progressive overlay + cancel."""
    js_path = Path(__file__).resolve().parents[2] / "src/frame_labeler/web/js/api.js"
    res_check = subprocess.run(["node", "--check", str(js_path)], capture_output=True, text=True)
    assert res_check.returncode == 0, res_check.stderr

    res = _run_node_test(
        r"""
        const { doc } = createMockEnv();
        globalThis.URL.createObjectURL = () => "blob:vid_stream";
        globalThis.URL.revokeObjectURL = () => {};
        const origFetch = globalThis.fetch;
        const origWindow = globalThis.window;

        // 1. Test apiFetchStream with split UTF-8 NDJSON chunks
        globalThis.window = {
          location: {
            href: "http://127.0.0.1:18940/#playground",
            origin: "http://127.0.0.1:18940",
          },
        };
        const enc = new TextEncoder();
        const rawStream =
          JSON.stringify({ type: "init", frames: [{ file_name: "f0.jpg" }] }) + "\n" +
          JSON.stringify({
            type: "frame", frame_index: 0, frame: { file_name: "f0.jpg", ok: true },
          }) + "\n" +
          JSON.stringify({ type: "done", payload: { ok: true, count: 1 } }) + "\n";
        const chunks = [
          enc.encode(rawStream.slice(0, 17)),
          enc.encode(rawStream.slice(17, 73)),
          enc.encode(rawStream.slice(73)),
        ];
        globalThis.fetch = async () => ({
          ok: true,
          status: 200,
          body: {
            getReader() {
              let i = 0;
              return {
                async read() {
                  if (i < chunks.length) return { done: false, value: chunks[i++] };
                  return { done: true, value: undefined };
                },
                releaseLock() {},
              };
            },
          },
        });
        const { apiFetchStream } = await import(`${WEB_JS_DIR}/api.js`);
        const parsedEvents = [];
        const finalRes = await apiFetchStream(
          "/api/playground/run/stream",
          { method: "POST" },
          (ev) => { parsedEvents.push(ev.type); }
        );
        globalThis.fetch = origFetch;
        globalThis.window = origWindow;

        // 2. Progressive UI: frame_000 shows overlay immediately, stop retains frame_000
        const container = doc.createElement("div");
        doc.body.appendChild(container);
        const { mount } = await import(`${WEB_JS_DIR}/pages/playground.js`);
        const toasts = [];
        let emitStreamEvent = null;
        let streamReject = null;
        let capturedSignal = null;

        const ctrl = mount(container, {
          showToast(msg, type) {
            toasts.push({ msg, type });
          },
          apiFetch: async (url) => {
            if (url === "/api/endpoints") {
              return {
                items: [
                  {
                    endpoint_id: "ep1", name: "Colab-L4", mode: "DETECTION",
                    model: "m", parser_profile: "wevisone_token",
                    max_concurrency: 4, enabled: true, archived: false,
                  },
                ],
              };
            }
            if (url === "/api/targets") return { items: [] };
            if (url === "/api/settings") return {};
            if (url === "/api/playground/upload") {
              return {
                session_id: "s_stream",
                media_type: "VIDEO",
                original_filename: "drone.mp4",
                frame_count: 2,
                size_bytes: 2048,
                frames: [
                  {
                    frame_index: 0, file_name: "f0.jpg", width: 640, height: 360,
                    target_t_ms: 1000, actual_pts_ms: 1000, image_url: "/f0",
                  },
                  {
                    frame_index: 1, file_name: "f1.jpg", width: 640, height: 360,
                    target_t_ms: 3000, actual_pts_ms: 3000, image_url: "/f1",
                  },
                ],
              };
            }
            return {};
          },
          apiFetchStream: async (_url, opts, onEvent) => {
            emitStreamEvent = onEvent;
            capturedSignal = opts.signal;
            return new Promise((_resolve, reject) => {
              streamReject = reject;
              if (capturedSignal) {
                capturedSignal.addEventListener("abort", () => {
                  const err = new Error("Aborted");
                  err.name = "AbortError";
                  reject(err);
                });
              }
            });
          },
        });
        await flushMicrotasks();

        const fileInp = container.querySelectorAll("input").find((i) => i.type === "file");
        const kwArea = container
          .querySelectorAll("textarea")
          .find((t) => t.placeholder.includes("测试目标词"));
        kwArea.value = "car";
        fileInp.files = [{ name: "drone.mp4", size: 2048 }];
        fileInp.dispatchEvent({ type: "change" });

        const videoEl = container.querySelector("video");
        videoEl.paused = true;
        videoEl.currentTime = 0;

        findByText(container, "button", "开始测试").click();
        await flushMicrotasks();

        const stopBtn = findByText(container, "button", "停止分析");
        const stopVisibleWhileRunning = Boolean(stopBtn && !stopBtn.hidden);

        // Deliver init + frame_000 while frame_001 is still pending
        emitStreamEvent({
          type: "init",
          session_id: "s_stream",
          mode: "TARGET_SIMULATION",
          tile_mode: "GRID_2X2",
          tile_overlap: 0.15,
          frames: [
            { frame_index: 0, file_name: "f0.jpg", width: 640, height: 360, actual_pts_ms: 1000 },
            { frame_index: 1, file_name: "f1.jpg", width: 640, height: 360, actual_pts_ms: 3000 },
          ],
          targets: [{ target_id: "custom_1", name: "car" }],
          endpoints: [
            {
              endpoint_id: "ep1", endpoint_name: "Colab-L4",
              model: "m", mode: "DETECTION", parser_profile: "wevisone_token",
            },
          ],
        });
        emitStreamEvent({
          type: "frame",
          endpoint_id: "ep1",
          frame_index: 0,
          frame: {
            frame_index: 0, file_name: "f0.jpg", ok: true, width: 640, height: 360,
            actual_pts_ms: 1000, latency_ms: 420,
            detections: [
              { target_id: "custom_1", target_name: "car", x: 100, y: 120, w: 50, h: 30 },
            ],
            valid_detections: [
              { target_id: "custom_1", target_name: "car", x: 100, y: 120, w: 50, h: 30 },
            ],
            filtered_detections: [],
            suppressed_detections: [],
            judgments: [],
          },
        });

        const svgOverlay = container.querySelector(".pg-video-svg-overlay");
        const hudLeft = container.querySelector(".pg-stage-hud");
        const markers = container.querySelectorAll(".pg-timeline-marker");
        const midStreamState = {
          videoTimeAutoMovedToSec: videoEl.currentTime,
          boxCountWhileRunning: svgOverlay.querySelectorAll("g").length,
          hudTextWhileRunning: hudLeft.textContent,
          marker0Tone: markers[0]?.dataset?.tone,
          marker1Tone: markers[1]?.dataset?.tone,
        };

        // User clicks 停止分析 -> aborts stream cleanly without danger alert and keeps frame_000
        stopBtn.click();
        await flushMicrotasks();

        const alertBanner = container.querySelector(".pg-model-alert");
        const afterAbortState = {
          signalAborted: Boolean(capturedSignal?.aborted),
          stopBtnHiddenAfterAbort: stopBtn.hidden,
          alertHiddenAfterAbort: alertBanner.hidden,
          retainedBoxCount: svgOverlay.querySelectorAll("g").length,
          lastToast: toasts[toasts.length - 1] || null,
        };

        ctrl.destroy();
        void streamReject;
        console.log(JSON.stringify({
          parsedEvents,
          finalRes,
          stopVisibleWhileRunning,
          midStreamState,
          afterAbortState,
        }));
        """
    )

    assert res["parsedEvents"] == ["init", "frame", "done"]
    assert res["finalRes"] == {"ok": True, "count": 1}
    assert res["stopVisibleWhileRunning"] is True

    mid = res["midStreamState"]
    assert mid["videoTimeAutoMovedToSec"] == 1.0
    assert mid["boxCountWhileRunning"] == 1
    assert "后台分析 1/2" in mid["hudTextWhileRunning"]
    assert mid["marker0Tone"] == "hit"
    assert mid["marker1Tone"] == "pending"

    after = res["afterAbortState"]
    assert after["signalAborted"] is True
    assert after["stopBtnHiddenAfterAbort"] is True
    assert after["alertHiddenAfterAbort"] is True
    assert after["retainedBoxCount"] == 1
    assert after["lastToast"]["type"] == "info"
    assert "1/2" in after["lastToast"]["msg"]
