"""Wave 1C M7 integration: M5 blank/dedup, 200-target multi-node stress, and crash resilience."""

from __future__ import annotations

import asyncio
import os
import stat
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest

from frame_labeler import SERVICE_NAME
from frame_labeler.api.app import create_app
from frame_labeler.config import Config, utc_now
from frame_labeler.db.repositories import set_setting
from frame_labeler.inference.openai_client import OpenAIVisionClient
from frame_labeler.scheduler.recovery import recover_startup

CSRF_HEADERS = {
    "Origin": "http://testserver",
    "X-Requested-With": SERVICE_NAME,
}


def _make_blank_dup_distinct_video(path: Path, *, size: str = "320x240") -> Path:
    """Create an 8s video: testsrc(2s) + black(2s) + testsrc(2s dup!) + smptebars(2s)."""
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
            f"color=c=black:duration=2.0:size={size}:rate=10",
            "-f",
            "lavfi",
            "-i",
            f"testsrc=duration=2.0:size={size}:rate=10",
            "-f",
            "lavfi",
            "-i",
            f"smptebars=duration=2.0:size={size}:rate=10",
            "-filter_complex",
            "[0:v][1:v][2:v][3:v]concat=n=4:v=1:a=0[v]",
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


def _make_two_distinct_scenes_video(path: Path, *, size: str = "256x256") -> Path:
    """Create a 4s video with 2 distinct scenes -> 2 retained frames under default dedup."""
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
            f"smptebars=duration=2.0:size={size}:rate=10",
            "-filter_complex",
            "[0:v][1:v]concat=n=2:v=1:a=0[v]",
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
    conn: Any,
    endpoint_id: str,
    *,
    base_url: str,
    max_concurrency: int = 4,
    model: str = "wevisone-vl-4b",
    parser_profile: str = "json_bbox",
) -> None:
    now = utc_now()
    conn.execute(
        """
        INSERT INTO endpoints (
            endpoint_id, name, base_url, model, mode, parser_profile,
            max_concurrency, timeout_sec, max_image_edge, config_version,
            enabled, archived, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, 'DETECTION', ?, ?, 30, 0, 1, 1, 0, ?, ?)
        """,
        (
            endpoint_id,
            f"Node-{endpoint_id}",
            base_url,
            model,
            parser_profile,
            max_concurrency,
            now,
            now,
        ),
    )


def _seed_target(conn: Any, target_id: str, name: str, group_name: str) -> None:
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
async def test_m5_04_m5_05_real_task_blank_skip_dedup_and_c13_cross_task_delete(
    tmp_path: Path,
) -> None:
    """Real task run skips blank & duplicate frames with ZERO model calls and preserves lineage."""
    video_root = tmp_path / "videos"
    video_path = _make_blank_dup_distinct_video(video_root / "flight_mixed.mp4")
    config = Config(data_dir=tmp_path / "data")
    app = create_app(config)

    model_calls: list[str] = []

    async def fast_handler(request: httpx.Request) -> httpx.Response:
        model_calls.append(str(request.url))
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "[]"}}]},
        )

    async with app.router.lifespan_context(app):
        engine = app.state.task_engine
        await engine.openai_client.aclose()
        engine.openai_client = OpenAIVisionClient(transport=httpx.MockTransport(fast_handler))

        db = app.state.database
        with db.write_tx() as conn:
            set_setting(conn, "allowed_video_roots", [str(video_root)])
            _seed_endpoint(conn, "ep_1", base_url="http://ep1.fake/v1", max_concurrency=4)
            _seed_target(conn, "t_1", "挖掘机", "工程机械")

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Task A: default TASK scope dedup + blank filter enabled.
            task_a = (
                await client.post(
                    "/api/tasks",
                    headers=CSRF_HEADERS,
                    json={
                        "name": "M5 Blank+Dedup Task A",
                        "video_paths": [str(video_path)],
                        "target_ids": ["t_1"],
                        "endpoint_ids": ["ep_1"],
                        "frame_interval_sec": 2.0,
                        "tile_mode": "FULL",
                    },
                )
            ).json()["task_id"]

            await client.post(f"/api/tasks/{task_a}/start", headers=CSRF_HEADERS)
            await engine.wait_until_idle(timeout=15.0)

            mon_a = (await client.get(f"/api/tasks/{task_a}/monitor")).json()
            assert mon_a["status"] == "COMPLETED"
            assert mon_a["funnel"]["frames_retained"] == 2
            assert mon_a["funnel"]["frames_skipped_blank"] == 1
            assert mon_a["funnel"]["frames_duplicate"] == 1
            # ONLY the 2 retained frames hit the model (ZERO calls for blank or duplicate!).
            assert len(model_calls) == 2

            with db.read_snapshot() as conn:
                rows = conn.execute(
                    """
                    SELECT frame_id, frame_index_in_video, file_name, preprocess_status,
                           luma_mean, luma_std, luma_range, blank_filter_version,
                           dhash, duplicate_of, duplicate_of_file_name, dhash_distance,
                           dedup_version
                    FROM frames
                    WHERE task_id = ?
                    ORDER BY frame_index_in_video ASC
                    """,
                    (task_a,),
                ).fetchall()
                assert len(rows) == 4
                assert rows[0]["preprocess_status"] == "RETAINED"
                assert rows[0]["dhash"] is not None
                assert rows[1]["preprocess_status"] == "SKIPPED_BLANK"
                assert rows[1]["blank_filter_version"] == "blank-v1"
                assert rows[1]["luma_mean"] is not None and rows[1]["luma_mean"] <= 15.0
                assert rows[2]["preprocess_status"] == "DUPLICATE"
                assert rows[2]["duplicate_of"] == rows[0]["frame_id"]
                assert rows[2]["duplicate_of_file_name"] == rows[0]["file_name"]
                assert rows[2]["dhash_distance"] is not None and rows[2]["dhash_distance"] <= 6
                assert rows[2]["dedup_version"] == "dhash64-v1"
                assert rows[3]["preprocess_status"] == "RETAINED"

            # Only the 2 retained frames exist on disk (0444); skipped/dup files were deleted!
            disk_files = sorted(p.name for p in (config.frames_dir / task_a).iterdir())
            assert disk_files == sorted([rows[0]["file_name"], rows[3]["file_name"]])
            for fname in disk_files:
                assert stat.S_IMODE(os.stat(config.frames_dir / task_a / fname).st_mode) == 0o444
            assert list(config.tmp_dir.iterdir()) == []

            # Task B: GLOBAL dedup scope -> matches Task A's retained frames -> ZERO new calls!
            calls_before_b = len(model_calls)
            task_b = (
                await client.post(
                    "/api/tasks",
                    headers=CSRF_HEADERS,
                    json={
                        "name": "M5 Global Dedup Task B",
                        "video_paths": [str(video_path)],
                        "target_ids": ["t_1"],
                        "endpoint_ids": ["ep_1"],
                        "frame_interval_sec": 2.0,
                        "tile_mode": "FULL",
                        "dedup": {"enabled": True, "scope": "GLOBAL", "max_hamming": 6},
                    },
                )
            ).json()["task_id"]

            await client.post(f"/api/tasks/{task_b}/start", headers=CSRF_HEADERS)
            await engine.wait_until_idle(timeout=15.0)
            mon_b = (await client.get(f"/api/tasks/{task_b}/monitor")).json()
            assert mon_b["status"] == "COMPLETED"
            assert mon_b["funnel"]["frames_retained"] == 0
            assert mon_b["funnel"]["frames_skipped_blank"] == 1
            assert mon_b["funnel"]["frames_duplicate"] == 3
            assert len(model_calls) == calls_before_b  # ZERO model calls!

            # C-13: Delete Task A -> succeeds 204, Task B duplicate_of becomes NULL while
            # immutable duplicate_of_file_name is preserved!
            del_a = await client.delete(f"/api/tasks/{task_a}", headers=CSRF_HEADERS)
            assert del_a.status_code == 204
            with db.read_snapshot() as conn:
                b_dups = conn.execute(
                    """
                    SELECT duplicate_of, duplicate_of_file_name
                    FROM frames
                    WHERE task_id = ? AND preprocess_status = 'DUPLICATE'
                    """,
                    (task_b,),
                ).fetchall()
                assert len(b_dups) == 3
                assert all(r["duplicate_of"] is None for r in b_dups)
                assert all(
                    r["duplicate_of_file_name"] in (rows[0]["file_name"], rows[3]["file_name"])
                    for r in b_dups
                )


@pytest.mark.asyncio
async def test_200_target_multi_endpoint_concurrent_stress_and_exact_counts(
    tmp_path: Path,
) -> None:
    """200 targets (40 groups x 5, batch_size=10) x 2 nodes (conc 4 each) true concurrency test."""
    video_root = tmp_path / "videos"
    video_path = _make_two_distinct_scenes_video(video_root / "stress.mp4")
    config = Config(data_dir=tmp_path / "data")
    app = create_app(config)

    # 2 retained frames x GRID_2X2 (4 views) x 40 batches/view = 320 exact requests!
    in_flight_global = 0
    peak_in_flight_global = 0
    in_flight_by_host: dict[str, int] = {"ep1.fake": 0, "ep2.fake": 0}
    peak_by_host: dict[str, int] = {"ep1.fake": 0, "ep2.fake": 0}
    total_by_host: dict[str, int] = {"ep1.fake": 0, "ep2.fake": 0}

    async def stress_handler(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight_global, peak_in_flight_global
        host = str(request.url.host)
        in_flight_global += 1
        in_flight_by_host[host] += 1
        peak_in_flight_global = max(peak_in_flight_global, in_flight_global)
        peak_by_host[host] = max(peak_by_host[host], in_flight_by_host[host])
        total_by_host[host] += 1
        try:
            # Brief async sleep to overlap concurrent requests across both nodes cleanly.
            await asyncio.sleep(0.015)
            return httpx.Response(
                200,
                json={
                    "choices": [{"finish_reason": "stop", "message": {"content": "[]"}}],
                    "usage": {"prompt_tokens": 120, "completion_tokens": 4},
                },
            )
        finally:
            in_flight_global -= 1
            in_flight_by_host[host] -= 1

    async with app.router.lifespan_context(app):
        engine = app.state.task_engine
        await engine.openai_client.aclose()
        engine.openai_client = OpenAIVisionClient(transport=httpx.MockTransport(stress_handler))

        target_ids: list[str] = []
        with app.state.database.write_tx() as conn:
            set_setting(conn, "allowed_video_roots", [str(video_root)])
            _seed_endpoint(conn, "ep_1", base_url="http://ep1.fake/v1", max_concurrency=4)
            _seed_endpoint(conn, "ep_2", base_url="http://ep2.fake/v1", max_concurrency=4)
            for grp in range(40):
                for idx in range(5):
                    tid = f"t_{grp:02d}_{idx:02d}"
                    target_ids.append(tid)
                    _seed_target(conn, tid, f"目标_{grp:02d}_{idx:02d}", f"分组_{grp:02d}")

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
                        "tile_mode": "GRID_2X2",
                        "batch_size": 10,
                    },
                )
            ).json()
            assert est["estimated_raw_frames"] == 2
            assert est["views_per_frame"] == 4
            assert est["batches_per_view"] == 40
            assert est["estimated_requests"] == 320

            created = (
                await client.post(
                    "/api/tasks",
                    headers=CSRF_HEADERS,
                    json={
                        "name": "200-Target Multi-Node Stress",
                        "video_paths": [str(video_path)],
                        "target_ids": target_ids,
                        "endpoint_ids": ["ep_1", "ep_2"],
                        "frame_interval_sec": 2.0,
                        "tile_mode": "GRID_2X2",
                        "batch_size": 10,
                    },
                )
            ).json()
            task_id = created["task_id"]
            assert len(created["snapshot"]["batch_plan"]) == 40
            assert created["estimated_requests"] == 320

            await client.post(f"/api/tasks/{task_id}/start", headers=CSRF_HEADERS)
            await engine.wait_until_idle(timeout=30.0)

            mon = (await client.get(f"/api/tasks/{task_id}/monitor")).json()
            assert mon["status"] == "COMPLETED"
            assert mon["funnel"]["frames_retained"] == 2
            assert mon["funnel"]["batches_total"] == 320
            assert mon["funnel"]["batches_succeeded"] == 320
            assert mon["funnel"]["batches_failed"] == 0

            # Exact request count parity: 320 total across the 2 nodes!
            assert total_by_host["ep1.fake"] + total_by_host["ep2.fake"] == 320
            assert total_by_host["ep1.fake"] > 0 and total_by_host["ep2.fake"] > 0

            # True multi-endpoint concurrency proof: peak > 4 (exceeds single node) and <= 8!
            assert peak_in_flight_global > 4, f"Expected peak > 4, got {peak_in_flight_global}"
            assert peak_in_flight_global <= 8
            assert peak_by_host["ep1.fake"] <= 4
            assert peak_by_host["ep2.fake"] <= 4
            assert app.state.limiter_pool.snapshot("ep_1").peak_in_flight <= 4
            assert app.state.limiter_pool.snapshot("ep_2").peak_in_flight <= 4

            # Verify throughput metrics populated cleanly in monitor.
            ep_metrics = {e["endpoint_id"]: e for e in mon["endpoints"]}
            assert ep_metrics["ep_1"]["succeeded_count"] == total_by_host["ep1.fake"]
            assert ep_metrics["ep_2"]["succeeded_count"] == total_by_host["ep2.fake"]
            assert ep_metrics["ep_1"]["batches_per_min"] > 0
            assert ep_metrics["ep_2"]["batches_per_min"] > 0


@pytest.mark.asyncio
async def test_resilience_source_swap_and_restart_recovery_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify M5-02 mid-extract source-swap isolation + C-15 crash recovery + no-rerun resume."""
    video_root = tmp_path / "videos"
    vid_swap = _make_two_distinct_scenes_video(video_root / "v1_swap.mp4", size="256x256")
    vid_good = _make_two_distinct_scenes_video(video_root / "v2_good.mp4", size="320x240")
    config = Config(data_dir=tmp_path / "data")
    app = create_app(config)

    received_batches = 0
    pause_after_first = asyncio.Event()
    block_second = asyncio.Event()

    async def slow_handler(request: httpx.Request) -> httpx.Response:
        nonlocal received_batches
        received_batches += 1
        if received_batches == 2 and not block_second.is_set():
            pause_after_first.set()
            await block_second.wait()
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "[]"}}]},
        )

    async with app.router.lifespan_context(app):
        engine = app.state.task_engine
        await engine.openai_client.aclose()
        engine.openai_client = OpenAIVisionClient(transport=httpx.MockTransport(slow_handler))

        from frame_labeler.scheduler import engine as engine_mod

        real_extract = engine_mod.extract_frame_to_tmp
        swapped_once = False

        async def swap_v1_mid_extract(*, video_path: Path, **kwargs: Any) -> Any:
            nonlocal swapped_once
            res = await real_extract(video_path=video_path, **kwargs)
            if video_path.name == "v1_swap.mp4" and not swapped_once:
                swapped_once = True
                tmp_rep = video_root / "v1_replacement.tmp"
                tmp_rep.write_bytes(video_path.read_bytes())
                os.replace(tmp_rep, video_path)
            return res

        monkeypatch.setattr(engine_mod, "extract_frame_to_tmp", swap_v1_mid_extract)

        db = app.state.database
        with db.write_tx() as conn:
            set_setting(conn, "allowed_video_roots", [str(video_root)])
            _seed_endpoint(conn, "ep_1", base_url="http://ep1.fake/v1", max_concurrency=1)
            _seed_target(conn, "t_1", "挖掘机", "工程机械")
            _seed_target(conn, "t_2", "安全帽", "劳保装备")

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            task_id = (
                await client.post(
                    "/api/tasks",
                    headers=CSRF_HEADERS,
                    json={
                        "name": "Source Swap + Restart Recovery",
                        "video_paths": [str(vid_swap), str(vid_good)],
                        "target_ids": ["t_1", "t_2"],
                        "endpoint_ids": ["ep_1"],
                        "frame_interval_sec": 2.0,
                        "tile_mode": "FULL",
                    },
                )
            ).json()["task_id"]

            # Start task: v1_swap gets isolated as SOURCE_CHANGED; v2_good yields 2 retained
            # frames x 2 batches = 4 batches. After batch 1 succeeds, batch 2 blocks on gate.
            await client.post(f"/api/tasks/{task_id}/start", headers=CSRF_HEADERS)
            await asyncio.wait_for(pause_after_first.wait(), timeout=20.0)

            # Simulate SIGKILL: stop runner abruptly WITHOUT graceful pause, plant orphan + tmp!
            await engine.stop_active_runner()
            (config.tmp_dir / "crashed_extract.jpg").write_bytes(b"partial")
            (config.frames_dir / task_id / "orphan_uncommitted.jpg").write_bytes(b"orphan")

            # Run C-15 startup bidirectional reconciliation!
            report = recover_startup(config, db)
            assert report.paused_tasks == 1
            assert report.reclaimed_batches >= 1
            assert list(config.tmp_dir.iterdir()) == []
            assert not (config.frames_dir / task_id / "orphan_uncommitted.jpg").exists()

            mon_after_crash = (await client.get(f"/api/tasks/{task_id}/monitor")).json()
            assert mon_after_crash["status"] == "PAUSED"
            assert mon_after_crash["pause_reason"] == "SERVER_RESTARTED"
            v_status = {Path(v["source_path"]).name: v["status"] for v in mon_after_crash["videos"]}
            assert v_status == {"v1_swap.mp4": "SOURCE_CHANGED", "v2_good.mp4": "DONE"}

            with db.read_snapshot() as conn:
                succeeded_before = conn.execute(
                    "SELECT COUNT(*) FROM frame_batches WHERE task_id = ? AND status = 'SUCCEEDED'",
                    (task_id,),
                ).fetchone()[0]
                retry_sum = conn.execute(
                    "SELECT SUM(retry_count) FROM frame_batches WHERE task_id = ?",
                    (task_id,),
                ).fetchone()[0]
                assert succeeded_before == 1
                assert retry_sum == 0

            # Resume after restart -> completes remaining 3 batches without re-running batch 1!
            calls_before_resume = received_batches
            block_second.set()
            res = await client.post(f"/api/tasks/{task_id}/resume", headers=CSRF_HEADERS)
            assert res.status_code == 200
            await engine.wait_until_idle(timeout=20.0)

            mon_final = (await client.get(f"/api/tasks/{task_id}/monitor")).json()
            # v1_swap was SOURCE_CHANGED -> COMPLETED_WITH_FAILURES!
            assert mon_final["status"] == "COMPLETED_WITH_FAILURES"
            assert mon_final["counts"]["batches"]["SUCCEEDED"] == 4
            assert received_batches - calls_before_resume == 3
