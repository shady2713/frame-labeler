"""Ticket 5 full vertical-loop integration tests with real ffmpeg and fake OpenAI endpoints."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

from frame_labeler import SERVICE_NAME
from frame_labeler.api.app import create_app
from frame_labeler.config import Config, utc_now
from frame_labeler.db.repositories import set_setting
from frame_labeler.inference.guardrails import EvaluatedDetection, ViewJudgment
from frame_labeler.inference.openai_client import OpenAIVisionClient
from frame_labeler.media.video_probe import compute_file_fingerprint

CSRF_HEADERS = {
    "Origin": "http://testserver",
    "X-Requested-With": SERVICE_NAME,
}


def _make_video(path: Path, *, duration: float = 6.0, size: str = "320x240") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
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


def _make_distinct_3seg_video(path: Path, *, size: str = "320x240") -> Path:
    """Generate a 6.0s video with 3 visually distinct 2.0s scenes for default dHash dedup."""
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"testsrc=duration=2.0:size={size}:rate=10",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=duration=2.0:size={size}:rate=10",
            "-f",
            "lavfi",
            "-i",
            f"smptebars=duration=2.0:size={size}:rate=10",
            "-filter_complex",
            "[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]",
            "-map",
            "[v]",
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


def _seed_endpoint(
    conn,
    endpoint_id: str,
    *,
    base_url: str,
    mode: str = "DETECTION",
    model: str = "fake-vl",
    parser_profile: str = "json_bbox",
    max_concurrency: int = 2,
) -> None:
    now = utc_now()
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
            endpoint_id,
            f"Node-{endpoint_id}",
            base_url,
            model,
            mode,
            parser_profile,
            max_concurrency,
            now,
            now,
        ),
    )


def _seed_target(conn, target_id: str, name: str, group_name: str) -> None:
    now = utc_now()
    conn.execute(
        """
        INSERT INTO targets (target_id, name, group_name, description, archived,
                             created_at, updated_at)
        VALUES (?, ?, ?, '', 0, ?, ?)
        """,
        (target_id, name, group_name, now, now),
    )


@pytest.mark.asyncio
async def test_ticket5_full_vertical_loop_failover_stale_callback_pause_resume(
    tmp_path: Path,
) -> None:
    video_root = tmp_path / "videos"
    video_path = _make_distinct_3seg_video(video_root / "flight_01.mp4", size="320x240")
    before_fp = compute_file_fingerprint(video_path)

    config = Config(data_dir=tmp_path / "data")
    app = create_app(config)

    # Track calls received by our fake OpenAI endpoints.
    received_calls: list[dict[str, Any]] = []
    first_ep_a_failed = False
    pause_gate = asyncio.Event()
    first_success_seen = asyncio.Event()
    allow_remaining = asyncio.Event()
    ep_b_success_count = 0

    async def fake_handler(request: httpx.Request) -> httpx.Response:
        nonlocal first_ep_a_failed, ep_b_success_count
        body = json.loads(request.content.decode("utf-8"))
        # Verify image_url strictly precedes text in EVERY request!
        user_content = body["messages"][-1]["content"]
        assert user_content[0]["type"] == "image_url"
        assert user_content[1]["type"] == "text"
        prompt_text = user_content[1]["text"]
        host = request.url.host
        received_calls.append({"host": host, "prompt": prompt_text})

        # Inject 1 node failure on ep_a so ep_a cools down and ep_b takes over!
        if host == "ep-a.fake" and not first_ep_a_failed:
            first_ep_a_failed = True
            raise httpx.ConnectError("simulated node A disconnect", request=request)

        # Pause mid-run after the first successful batch so we test pause/resume idempotency.
        if host == "ep-b.fake" and ep_b_success_count >= 1 and not allow_remaining.is_set():
            pause_gate.set()
            await allow_remaining.wait()

        # Return deterministic detections:
        # - "挖掘机": clear positive [100, 125, 500, 625] -> on 320x240 = x=32, y=30, w=128, h=120
        # - "安全帽": tiny <8px filtered-only [100, 100, 110, 110] -> w=3.2px, h=2.4px -> TOO_SMALL
        # - "吊车": absent (clear negative)
        detections = []
        if "挖掘机" in prompt_text:
            detections.append(
                {"target": "挖掘机", "bbox": [100, 125, 500, 625], "confidence": 0.92}
            )
        if "安全帽" in prompt_text:
            detections.append(
                {"target": "安全帽", "bbox": [100, 100, 110, 110], "confidence": 0.65}
            )

        if host == "ep-b.fake":
            ep_b_success_count += 1
            if ep_b_success_count == 1:
                first_success_seen.set()

        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps(detections, ensure_ascii=False)},
                    }
                ],
                "usage": {"prompt_tokens": 200, "completion_tokens": 30},
            },
        )

    async with app.router.lifespan_context(app):
        # Inject fake transport into the app's TaskEngine OpenAIVisionClient.
        engine = app.state.task_engine
        await engine.openai_client.aclose()
        engine.openai_client = OpenAIVisionClient(transport=httpx.MockTransport(fake_handler))

        db = app.state.database
        with db.write_tx() as conn:
            set_setting(conn, "allowed_video_roots", [str(video_root)])
            _seed_endpoint(conn, "ep_a", base_url="http://ep-a.fake/v1", max_concurrency=1)
            _seed_endpoint(conn, "ep_b", base_url="http://ep-b.fake/v1", max_concurrency=1)
            _seed_target(conn, "t_pos", "挖掘机", "工程机械")
            _seed_target(conn, "t_neg", "吊车", "工程机械")
            _seed_target(conn, "t_tiny", "安全帽", "劳保装备")

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. Estimate must match 3 frames * 1 view * 2 groups = 6 requests!
            est_resp = await client.post(
                "/api/tasks/estimate",
                headers=CSRF_HEADERS,
                json={
                    "video_paths": [str(video_path)],
                    "target_ids": ["t_pos", "t_neg", "t_tiny"],
                    "frame_interval_sec": 2.0,
                    "tile_mode": "FULL",
                    "batch_size": 8,
                },
            )
            assert est_resp.status_code == 200
            est = est_resp.json()
            assert est["estimated_raw_frames"] == 3
            assert est["batches_per_view"] == 2
            assert est["estimated_requests"] == 6

            # 2. Create task.
            create_resp = await client.post(
                "/api/tasks",
                headers=CSRF_HEADERS,
                json={
                    "name": "Ticket5 闭环测试",
                    "video_paths": [str(video_path)],
                    "target_ids": ["t_pos", "t_neg", "t_tiny"],
                    "endpoint_ids": ["ep_a", "ep_b"],
                    "frame_interval_sec": 2.0,
                    "tile_mode": "FULL",
                    "batch_size": 8,
                    "endpoint_cooldown_sec": 60,
                },
            )
            assert create_resp.status_code == 201
            task = create_resp.json()
            task_id = task["task_id"]
            assert task["estimated_requests"] == 6

            # 3. Start task -> ep_a fails once, ep_b completes 1 batch, then hits pause_gate.
            start_resp = await client.post(f"/api/tasks/{task_id}/start", headers=CSRF_HEADERS)
            assert start_resp.status_code == 200
            await asyncio.wait_for(first_success_seen.wait(), timeout=15.0)
            await asyncio.wait_for(pause_gate.wait(), timeout=15.0)

            # Verify ep_a entered cooldown and reclaimed without incrementing retry_count!
            assert engine.dispatcher.is_endpoint_in_cooldown("ep_a")
            with db.read_snapshot() as conn:
                retry_sum = conn.execute(
                    "SELECT SUM(retry_count), SUM(reclaim_count) FROM frame_batches "
                    "WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                assert retry_sum[0] == 0
                assert retry_sum[1] >= 1

                # Simulate a delayed stale callback from ep_a for a batch now owned by ep_b or
                # already committed -> MUST be discarded (returns False) with zero corruption!
                any_batch = conn.execute(
                    "SELECT batch_id, frame_id, tile_index, batch_index, target_ids_json, "
                    "result_revision, lease_version FROM frame_batches WHERE task_id = ? LIMIT 1",
                    (task_id,),
                ).fetchone()
            from frame_labeler.scheduler.dispatcher import BatchLease

            stale_lease = BatchLease(
                batch_id=int(any_batch["batch_id"]),
                task_id=task_id,
                frame_id=int(any_batch["frame_id"]),
                tile_index=int(any_batch["tile_index"]),
                batch_index=int(any_batch["batch_index"]),
                target_ids=tuple(json.loads(any_batch["target_ids_json"])),
                result_revision=int(any_batch["result_revision"]),
                lease_version=0,  # Stale lease_version!
                attempt_id="stale-ep-a-attempt",
                endpoint_id="ep_a",
                endpoint_config_ver=1,
                health_epoch=1,
            )
            assert (
                engine.dispatcher.commit_success(
                    stale_lease,
                    actual_model="fake-vl",
                    actual_parser_profile="json_bbox",
                    latency_ms=999,
                    prompt_tokens=1,
                    completion_tokens=1,
                    raw_response_excerpt="stale",
                    detections=[
                        EvaluatedDetection("t_pos", 1.0, 1.0, 20.0, 20.0, 0.5, False, None)
                    ],
                    judgments=[ViewJudgment("t_pos", "POSITIVE", None)],
                )
                is False
            )

            # 4. Pause task mid-run!
            pause_resp = await client.post(f"/api/tasks/{task_id}/pause", headers=CSRF_HEADERS)
            assert pause_resp.status_code == 200
            assert pause_resp.json()["status"] == "PAUSED"

            with db.read_snapshot() as conn:
                succeeded_before_resume = conn.execute(
                    "SELECT batch_id FROM frame_batches "
                    "WHERE task_id = ? AND status = 'SUCCEEDED'",
                    (task_id,),
                ).fetchall()
                succeeded_ids_before = {r["batch_id"] for r in succeeded_before_resume}
                assert len(succeeded_ids_before) >= 1

            calls_before_resume = len(received_calls)
            allow_remaining.set()

            # 5. Resume task -> already-committed batches MUST NOT re-run; remaining finish!
            resume_resp = await client.post(f"/api/tasks/{task_id}/resume", headers=CSRF_HEADERS)
            assert resume_resp.status_code == 200
            await engine.wait_until_idle(timeout=15.0)

            monitor_resp = await client.get(f"/api/tasks/{task_id}/monitor")
            assert monitor_resp.status_code == 200
            monitor = monitor_resp.json()
            assert monitor["status"] == "COMPLETED"
            assert monitor["counts"]["frames"]["RETAINED"] == 3
            assert monitor["counts"]["batches"]["SUCCEEDED"] == 6
            assert monitor["counts"]["batches"]["FAILED"] == 0

            # Exactly (6 - len(succeeded_ids_before)) new requests after resume (no rerun!).
            calls_after_resume = len(received_calls) - calls_before_resume
            assert calls_after_resume == 6 - len(succeeded_ids_before)

            # 6. Verify frame preview APIs, landed coordinates, 0444 immutability, and 1/0/""!
            frames_resp = await client.get(f"/api/tasks/{task_id}/frames")
            assert frames_resp.status_code == 200
            frames = frames_resp.json()["items"]
            assert len(frames) == 3

            for frame in frames:
                assert (frame["width"], frame["height"]) == (320, 240)
                assert frame["inference_status"] == "COMPLETE"
                assert frame["has_partial_coverage"] is True
                assert frame["hit_target_count"] == 1

                # Check physical frame file is 0444 immutable.
                f_path = config.frames_dir / task_id / frame["file_name"]
                assert stat.S_IMODE(os.stat(f_path).st_mode) == 0o444

                # Check image serving endpoint returns valid 320x240 JPEG.
                img_resp = await client.get(
                    f"/api/tasks/{task_id}/frames/{frame['frame_id']}/image"
                )
                assert img_resp.status_code == 200
                assert img_resp.headers["content-type"] == "image/jpeg"

                detail_resp = await client.get(f"/api/tasks/{task_id}/frames/{frame['frame_id']}")
                assert detail_resp.status_code == 200
                detail = detail_resp.json()

                targets_by_id = {t["target_id"]: t for t in detail["targets"]}
                assert targets_by_id["t_pos"]["status"] == "PRESENT"
                assert targets_by_id["t_pos"]["csv_value"] == "1"
                assert targets_by_id["t_neg"]["status"] == "ABSENT"
                assert targets_by_id["t_neg"]["csv_value"] == "0"
                assert targets_by_id["t_tiny"]["status"] == "UNJUDGED"
                assert targets_by_id["t_tiny"]["csv_value"] == ""
                assert targets_by_id["t_tiny"]["reasons"] == ["FILTERED_ONLY:TOO_SMALL"]

                valid_dets = [d for d in detail["detections"] if d["filtered_reason"] is None]
                filtered_dets = [
                    d for d in detail["detections"] if d["filtered_reason"] is not None
                ]
                assert len(valid_dets) == 1
                assert valid_dets[0]["target_id"] == "t_pos"
                assert [
                    valid_dets[0]["x"],
                    valid_dets[0]["y"],
                    valid_dets[0]["w"],
                    valid_dets[0]["h"],
                ] == pytest.approx([32.0, 30.0, 128.0, 120.0], abs=1e-6)
                assert len(filtered_dets) == 1
                assert filtered_dets[0]["filtered_reason"] == "TOO_SMALL"

            # Verify labels preview CSV rows strictly output 1 / 0 / "".
            labels_resp = await client.get(f"/api/tasks/{task_id}/labels-preview")
            assert labels_resp.status_code == 200
            labels = labels_resp.json()
            assert len(labels["rows"]) == 3
            for row in labels["rows"]:
                assert row["挖掘机"] == "1"
                assert row["吊车"] == "0"
                assert row["安全帽"] == ""
                assert row["partial_coverage"] == "1"

    # Original video file is strictly untouched!
    assert compute_file_fingerprint(video_path) == before_fp


@pytest.mark.asyncio
async def test_c12_fault_free_estimate_equals_plan_equals_received_requests(
    tmp_path: Path,
) -> None:
    video_root = tmp_path / "videos"
    # 2s video at interval=2.0s -> exactly 1 raw frame.
    video_path = _make_video(video_root / "short.mp4", duration=2.0, size="160x120")

    config = Config(data_dir=tmp_path / "data")
    app = create_app(config)
    received_count = 0

    async def fast_handler(request: httpx.Request) -> httpx.Response:
        nonlocal received_count
        body = json.loads(request.content.decode("utf-8"))
        content = body["messages"][-1]["content"]
        assert content[0]["type"] == "image_url"
        assert content[1]["type"] == "text"
        received_count += 1
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "[]"}}]},
        )

    async with app.router.lifespan_context(app):
        engine = app.state.task_engine
        await engine.openai_client.aclose()
        engine.openai_client = OpenAIVisionClient(transport=httpx.MockTransport(fast_handler))

        target_ids: list[str] = []
        with app.state.database.write_tx() as conn:
            set_setting(conn, "allowed_video_roots", [str(video_root)])
            _seed_endpoint(conn, "ep_1", base_url="http://ep1.fake/v1", max_concurrency=16)
            for g in range(40):
                for i in range(5):
                    tid = f"t_{g:02d}_{i:02d}"
                    target_ids.append(tid)
                    _seed_target(conn, tid, f"目标_{g:02d}_{i:02d}", f"分组_{g:02d}")

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            est = (
                await client.post(
                    "/api/tasks/estimate",
                    headers=CSRF_HEADERS,
                    json={
                        "video_paths": [str(video_path)],
                        "target_ids": target_ids,
                        "frame_interval_sec": 2.0,
                        "tile_mode": "GRID_3X3",
                        "batch_size": 10,
                    },
                )
            ).json()
            assert est["batches_per_view"] == 40
            assert est["views_per_frame"] == 9
            assert est["estimated_requests"] == 360

            created = (
                await client.post(
                    "/api/tasks",
                    headers=CSRF_HEADERS,
                    json={
                        "name": "C12 200-Target Exact Parity",
                        "video_paths": [str(video_path)],
                        "target_ids": target_ids,
                        "endpoint_ids": ["ep_1"],
                        "frame_interval_sec": 2.0,
                        "tile_mode": "GRID_3X3",
                        "batch_size": 10,
                    },
                )
            ).json()
            task_id = created["task_id"]
            assert created["estimated_requests"] == 360
            assert len(created["snapshot"]["batch_plan"]) == 40

            await client.post(f"/api/tasks/{task_id}/start", headers=CSRF_HEADERS)
            await engine.wait_until_idle(timeout=30.0)

            monitor = (await client.get(f"/api/tasks/{task_id}/monitor")).json()
            assert monitor["status"] == "COMPLETED"
            assert monitor["counts"]["batches"]["SUCCEEDED"] == 360
            assert received_count == 360


@pytest.mark.asyncio
async def test_api_guards_cross_mode_400_whitelist_403_single_active_409_and_web_assets(
    tmp_path: Path,
) -> None:
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    video_ok = _make_video(allowed / "ok.mp4", duration=2.0, size="160x120")
    video_out = _make_video(outside / "out.mp4", duration=2.0, size="160x120")
    escape_link = allowed / "escape.mp4"
    escape_link.symlink_to(video_out)

    config = Config(data_dir=tmp_path / "data")
    shutdown_called: list[int] = []
    app = create_app(config, request_shutdown=lambda: shutdown_called.append(1))

    async with app.router.lifespan_context(app):
        db = app.state.database
        with db.write_tx() as conn:
            _seed_endpoint(conn, "ep_det", base_url="http://det.fake/v1", mode="DETECTION")
            _seed_endpoint(
                conn,
                "ep_cls",
                base_url="http://cls.fake/v1",
                mode="CLASSIFICATION",
                parser_profile="json_cls",
            )
            _seed_target(conn, "t1", "目标A", "默认分组")

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Empty allowed_video_roots -> 403!
            r_empty = await client.post(
                "/api/tasks/estimate",
                headers=CSRF_HEADERS,
                json={"video_paths": [str(video_ok)], "target_ids": ["t1"]},
            )
            assert r_empty.status_code == 403

            with db.write_tx() as conn:
                set_setting(conn, "allowed_video_roots", [str(allowed)])

            # Symlink escape -> 403!
            r_escape = await client.post(
                "/api/tasks/estimate",
                headers=CSRF_HEADERS,
                json={"video_paths": [str(escape_link)], "target_ids": ["t1"]},
            )
            assert r_escape.status_code == 403

            # Mixing DETECTION + CLASSIFICATION -> 400!
            r_mix = await client.post(
                "/api/tasks",
                headers=CSRF_HEADERS,
                json={
                    "name": "mixed",
                    "video_paths": [str(video_ok)],
                    "target_ids": ["t1"],
                    "endpoint_ids": ["ep_det", "ep_cls"],
                    "allow_mixed_endpoints": True,
                },
            )
            assert r_mix.status_code == 400

            # Single-active conflict via API -> 409!
            t_a = (
                await client.post(
                    "/api/tasks",
                    headers=CSRF_HEADERS,
                    json={
                        "name": "Task A",
                        "video_paths": [str(video_ok)],
                        "target_ids": ["t1"],
                        "endpoint_ids": ["ep_det"],
                    },
                )
            ).json()["task_id"]
            t_b = (
                await client.post(
                    "/api/tasks",
                    headers=CSRF_HEADERS,
                    json={
                        "name": "Task B",
                        "video_paths": [str(video_ok)],
                        "target_ids": ["t1"],
                        "endpoint_ids": ["ep_det"],
                    },
                )
            ).json()["task_id"]

            # Hold task A in RUNNING state and try to start task B -> 409 CONFLICT.
            with db.write_tx() as conn:
                conn.execute("UPDATE tasks SET status = 'RUNNING' WHERE task_id = ?", (t_a,))
            r_conflict = await client.post(f"/api/tasks/{t_b}/start", headers=CSRF_HEADERS)
            assert r_conflict.status_code == 409

            # Verify vertical-slice web assets serve cleanly with zero banned DOM APIs.
            for asset in ("/", "/styles/app.css", "/js/main.js", "/js/components/bbox_viewer.js"):
                resp = await client.get(asset)
                assert resp.status_code == 200
                text = resp.text
                for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML"):
                    assert banned not in text
            viewer_js = (await client.get("/js/components/bbox_viewer.js")).text
            assert "PTS 未知" in viewer_js

            # Also verify frame detail returns actual_pts_ms=None cleanly (not forged).
            with db.write_tx() as conn:
                now = utc_now()
                vid = conn.execute(
                    "SELECT video_id FROM videos WHERE task_id = ? LIMIT 1", (t_a,)
                ).fetchone()["video_id"]
                fid = conn.execute(
                    """
                    INSERT INTO frames (task_id, video_id, frame_index_in_video, file_name,
                                        target_t_ms, actual_pts_ms, width, height,
                                        preprocess_status, created_at, updated_at)
                    VALUES (?, ?, 0, 'aaaaaaaa_99_t1000.jpg', 1000, NULL, 160, 120,
                            'RETAINED', ?, ?)
                    """,
                    (t_a, vid, now, now),
                ).lastrowid
                fdir = config.frames_dir / t_a
                fdir.mkdir(parents=True, exist_ok=True)
                Image.new("RGB", (160, 120), "gray").save(fdir / "aaaaaaaa_99_t1000.jpg")

            detail = (await client.get(f"/api/tasks/{t_a}/frames/{fid}")).json()
            assert detail["actual_pts_ms"] is None

            # Graceful shutdown pauses active task and checkpoints WAL cleanly.
            shut = await client.post("/api/system/shutdown", headers=CSRF_HEADERS)
            assert shut.status_code == 200
            assert shut.json()["paused_tasks"] == 1
            assert shutdown_called == [1]
