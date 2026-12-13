"""Regression tests for Fixer 3 GitHub Issues (#44-#46, #52-#59, #69-#74, #78, #83)."""

from __future__ import annotations

import asyncio
import csv
import errno
import gc
import hashlib
import json
import os
import sqlite3
import threading
import tracemalloc
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

from frame_labeler import SERVICE_NAME
from frame_labeler.api.app import create_app
from frame_labeler.api.routes import review as review_route
from frame_labeler.config import Config, utc_now
from frame_labeler.db.connection import Database
from frame_labeler.db.migrations import migrate
from frame_labeler.db.repositories import (
    evaluate_active_batch_plan,
    planned_batch_keys_from_snapshot,
    recompute_frame_aggregates,
    set_setting,
)
from frame_labeler.export import planner as planner_module
from frame_labeler.export.planner import (
    ExportMode,
    ExportOptions,
    _fsync_directory,
    build_export_plan_from_snapshot,
    frame_file_name,
    run_task_export,
)
from frame_labeler.export.writers import verify_export_pack
from frame_labeler.inference.guardrails import ViewJudgment
from frame_labeler.inference.limiter import EndpointLimiterPool
from frame_labeler.inference.openai_client import OpenAIVisionClient
from frame_labeler.media.extractor import ExtractedFrame, FrameExtractionError
from frame_labeler.media.video_probe import FileStatSnapshot, VideoProbeError, VideoProbeResult
from frame_labeler.scheduler import engine as engine_module
from frame_labeler.scheduler.batching import (
    EndpointConfigError,
    build_task_snapshot,
    validate_task_endpoints,
)
from frame_labeler.scheduler.dispatcher import BatchDispatcher
from frame_labeler.scheduler.engine import TaskEngine
from frame_labeler.scheduler.state_machine import InvalidTaskConfigError, TaskStateMachine

CSRF_HEADERS = {
    "Origin": "http://testserver",
    "X-Requested-With": SERVICE_NAME,
}


def _prepare_db(tmp_path: Path) -> tuple[Config, Database]:
    config = Config(data_dir=tmp_path / "data")
    config.prepare_directories()
    db = Database(config.database_path)
    migrate(db)
    return config, db


def _write_jpeg(
    path: Path,
    width: int = 160,
    height: int = 120,
    color: tuple[int, int, int] = (40, 120, 180),
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (width, height), color)
    img.save(path, format="JPEG", quality=90)
    return path


def _seed_endpoint(
    conn: sqlite3.Connection,
    endpoint_id: str = "ep_1",
    *,
    name: str | None = None,
    base_url: str | None = None,
    model: str = "demo-vl",
    mode: str = "DETECTION",
    parser_profile: str = "json_bbox",
    max_concurrency: int = 4,
    config_version: int = 1,
) -> dict[str, Any]:
    now = utc_now()
    ep_name = name or f"Node-{endpoint_id}"
    ep_url = base_url or f"http://{endpoint_id}.local/v1"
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
            ep_name,
            ep_url,
            model,
            mode,
            parser_profile,
            max_concurrency,
            config_version,
            now,
            now,
        ),
    )
    return {
        "endpoint_id": endpoint_id,
        "name": ep_name,
        "base_url": ep_url,
        "model": model,
        "mode": mode,
        "parser_profile": parser_profile,
        "max_concurrency": max_concurrency,
        "timeout_sec": 30,
        "max_image_edge": 0,
        "config_version": config_version,
    }


def _seed_target(
    conn: sqlite3.Connection,
    target_id: str,
    name: str,
    *,
    group_name: str = "默认分组",
) -> dict[str, Any]:
    now = utc_now()
    conn.execute(
        """
        INSERT INTO targets (
            target_id, name, group_name, description, archived, created_at, updated_at
        )
        VALUES (?, ?, ?, '', 0, ?, ?)
        """,
        (target_id, name, group_name, now, now),
    )
    return {
        "target_id": target_id,
        "name": name,
        "group_name": group_name,
        "description": "",
    }


def _seed_task_with_frames(
    config: Config,
    db: Database,
    *,
    task_id: str = "task_1",
    status: str = "COMPLETED",
    run_epoch: int = 1,
    endpoints: list[dict[str, Any]] | None = None,
    targets: list[dict[str, Any]] | None = None,
    tile_mode: str = "FULL",
    batch_size: int = 4,
    max_retries: int = 1,
    num_frames: int = 1,
    batch_status: str = "SUCCEEDED",
    create_batches: bool = True,
) -> tuple[dict[str, Any], list[int], list[int]]:
    now = utc_now()
    video_sha = hashlib.sha256(f"video-{task_id}".encode("ascii")).hexdigest()
    frame_ids: list[int] = []
    batch_ids: list[int] = []
    with db.write_tx() as conn:
        eps = endpoints if endpoints is not None else [_seed_endpoint(conn, "ep_1")]
        tgs = targets if targets is not None else [_seed_target(conn, "t_1", "车辆")]
        snapshot = build_task_snapshot(
            mode=str(eps[0]["mode"]),
            frame_interval_sec=2.0,
            tile_mode=tile_mode,
            tile_overlap=0.15,
            batch_size=batch_size,
            endpoints=eps,
            targets=tgs,
            blank_filter={"enabled": False},
            dedup={"enabled": False},
            guardrails={},
            max_retries=max_retries,
            endpoint_cooldown_sec=60,
        )
        conn.execute(
            """
            INSERT INTO tasks (
                task_id, name, status, run_epoch, snapshot_json, endpoint_ids_json,
                allow_mixed_endpoints, estimated_requests, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
            """,
            (
                task_id,
                f"Task {task_id}",
                status,
                run_epoch,
                json.dumps(snapshot, ensure_ascii=False),
                json.dumps([ep["endpoint_id"] for ep in eps], ensure_ascii=False),
                num_frames,
                now,
                now,
            ),
        )
        video_id = f"vid_{task_id}"
        conn.execute(
            """
            INSERT INTO videos (
                video_id, task_id, sort_order, source_path, sha256,
                duration_ms, status, created_at, updated_at
            )
            VALUES (?, ?, 0, ?, ?, 5000, 'DONE', ?, ?)
            """,
            (video_id, task_id, f"/videos/{task_id}.mp4", video_sha, now, now),
        )
        tile_counts = {"FULL": 1, "GRID_2X2": 4, "GRID_3X3": 9}
        num_tiles = tile_counts[tile_mode]
        for idx in range(num_frames):
            t_ms = idx * 1000
            cur = conn.execute(
                """
                INSERT INTO frames (
                    task_id, video_id, frame_index_in_video, file_name, target_t_ms,
                    actual_pts_ms, width, height, preprocess_status, inference_status,
                    result_revision, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, 160, 120, 'RETAINED', ?, 1, ?, ?)
                """,
                (
                    task_id,
                    video_id,
                    idx,
                    f"tmp_{task_id}_{idx}.jpg",
                    t_ms,
                    t_ms,
                    "COMPLETE" if batch_status == "SUCCEEDED" else "PENDING",
                    now,
                    now,
                ),
            )
            fid = int(cur.lastrowid)
            fname = frame_file_name(video_sha, fid, t_ms)
            conn.execute("UPDATE frames SET file_name = ? WHERE frame_id = ?", (fname, fid))
            fpath = _write_jpeg(config.frames_dir / task_id / fname, 160, 120)
            os.chmod(fpath, 0o444)
            frame_ids.append(fid)

            if create_batches:
                for tile_idx in range(num_tiles):
                    for plan_entry in snapshot["batch_plan"]:
                        bcur = conn.execute(
                            """
                            INSERT INTO frame_batches (
                                task_id, frame_id, tile_index, batch_index, target_ids_json,
                                result_revision, is_active, lease_version, status,
                                retry_count, reclaim_count, endpoint_id, actual_model,
                                actual_parser_profile, created_at, updated_at
                            )
                            VALUES (?, ?, ?, ?, ?, 1, 1, 0, ?, 0, 0, ?, ?, ?, ?, ?)
                            """,
                            (
                                task_id,
                                fid,
                                tile_idx,
                                int(plan_entry["batch_index"]),
                                json.dumps(plan_entry["target_ids"], ensure_ascii=False),
                                batch_status,
                                eps[0]["endpoint_id"] if batch_status == "SUCCEEDED" else None,
                                eps[0]["model"] if batch_status == "SUCCEEDED" else None,
                                eps[0]["parser_profile"] if batch_status == "SUCCEEDED" else None,
                                now,
                                now,
                            ),
                        )
                        batch_ids.append(int(bcur.lastrowid))
    return snapshot, frame_ids, batch_ids


def _seed_hit(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    frame_id: int,
    batch_id: int,
    target_id: str = "t_1",
    tile_index: int = 0,
) -> None:
    now = utc_now()
    conn.execute(
        """
        INSERT INTO target_view_judgments (
            task_id, frame_id, tile_index, target_id, batch_id,
            result_revision, status, reason, created_at
        )
        VALUES (?, ?, ?, ?, ?, 1, 'POSITIVE', NULL, ?)
        """,
        (task_id, frame_id, tile_index, target_id, batch_id, now),
    )
    conn.execute(
        """
        INSERT INTO detections (
            task_id, frame_id, tile_index, batch_id, result_revision,
            target_id, x, y, w, h, confidence, touches_tile_edge,
            filtered_reason, suppressed_by, endpoint_id, created_at
        )
        VALUES (?, ?, ?, ?, 1, ?, 10.0, 10.0, 40.0, 30.0, 0.9, 0, NULL, NULL, 'ep_1', ?)
        """,
        (task_id, frame_id, tile_index, batch_id, target_id, now),
    )


# ---------------------------------------------------------------------------
# Issues #44, #45, #72: Export durability status, persistence, ENOSPC detail
# ---------------------------------------------------------------------------


def test_issue45_fsync_directory_distinguishes_synced_unsupported_and_failed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target_dir = tmp_path / "dir_test"
    target_dir.mkdir()

    # 1. Normal sync -> SYNCED
    status_ok, reason_ok = _fsync_directory(target_dir)
    assert status_ok == "SYNCED"
    assert reason_ok is None

    # 2. os.open fails -> FAILED (never silently SYNCED)
    def _open_fail(*_args: Any, **_kwargs: Any) -> int:
        raise PermissionError(errno.EACCES, "cannot open directory")

    monkeypatch.setattr(planner_module.os, "open", _open_fail)
    status_open, reason_open = _fsync_directory(target_dir)
    assert status_open == "FAILED"
    assert reason_open is not None and "打开目录失败" in reason_open

    # 3. os.fsync raises EINVAL -> UNSUPPORTED
    monkeypatch.undo()

    def _fsync_einval(_fd: int) -> None:
        raise OSError(errno.EINVAL, "fsync unsupported on fs")

    monkeypatch.setattr(planner_module.os, "fsync", _fsync_einval)
    status_unsup, reason_unsup = _fsync_directory(target_dir)
    assert status_unsup == "UNSUPPORTED"
    assert reason_unsup is not None and "不支持" in reason_unsup

    # 4. os.fsync raises EIO -> FAILED
    def _fsync_eio(_fd: int) -> None:
        raise OSError(errno.EIO, "disk I/O failure")

    monkeypatch.setattr(planner_module.os, "fsync", _fsync_eio)
    status_eio, reason_eio = _fsync_directory(target_dir)
    assert status_eio == "FAILED"
    assert reason_eio is not None and "fsync 失败" in reason_eio


@pytest.mark.asyncio
async def test_issue44_45_72_durability_persistence_unsupported_legacy_and_enospc(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = Config(data_dir=tmp_path / "data")
    app = create_app(config)

    async with app.router.lifespan_context(app):
        db = app.state.database
        _, fids, bids = _seed_task_with_frames(config, db, task_id="task_dur", status="COMPLETED")
        with db.write_tx() as conn:
            _seed_hit(conn, task_id="task_dur", frame_id=fids[0], batch_id=bids[0])

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. Normal export -> syncs subdirs + exports_dir -> PUBLISHED
            synced_dirs: list[Path] = []
            real_fsync = planner_module._fsync_directory

            def _track_fsync(directory: Path) -> tuple[str, str | None]:
                synced_dirs.append(directory)
                return real_fsync(directory)

            monkeypatch.setattr(planner_module, "_fsync_directory", _track_fsync)
            r_ok = await client.post(
                "/api/tasks/task_dur/exports",
                headers=CSRF_HEADERS,
                json={"mode": "STRICT_COMPLETE"},
            )
            assert r_ok.status_code == 201
            b_ok = r_ok.json()
            assert b_ok["publish_status"] == "PUBLISHED"
            assert b_ok["durability_confirmed"] is True
            assert b_ok["durability_warning"] is None
            assert config.exports_dir in synced_dirs
            assert Path(b_ok["export_dir"]) in synced_dirs
            assert (Path(b_ok["export_dir"]) / "images") in synced_dirs

            # 2. Unsupported fsync -> PUBLISHED_UNCONFIRMED_DURABILITY with unsupported warning
            monkeypatch.setattr(
                planner_module,
                "_fsync_directory",
                lambda d: ("UNSUPPORTED", f"EINVAL on {d}"),
            )
            r_unsup = await client.post(
                "/api/tasks/task_dur/exports",
                headers=CSRF_HEADERS,
                json={"mode": "STRICT_COMPLETE"},
            )
            assert r_unsup.status_code == 201
            b_unsup = r_unsup.json()
            assert b_unsup["publish_status"] == "PUBLISHED_UNCONFIRMED_DURABILITY"
            assert b_unsup["durability_confirmed"] is False
            assert "不支持" in (b_unsup["durability_warning"] or "")
            assert verify_export_pack(Path(b_unsup["export_dir"]), task_mode="DETECTION")["ok"]

            # 3. Failed fsync -> PUBLISHED_UNCONFIRMED_DURABILITY with distinct failure warning
            monkeypatch.setattr(
                planner_module,
                "_fsync_directory",
                lambda d: ("FAILED", f"EIO on {d}"),
            )
            r_fail = await client.post(
                "/api/tasks/task_dur/exports",
                headers=CSRF_HEADERS,
                json={"mode": "STRICT_COMPLETE"},
            )
            assert r_fail.status_code == 201
            b_fail = r_fail.json()
            assert b_fail["publish_status"] == "PUBLISHED_UNCONFIRMED_DURABILITY"
            assert b_fail["durability_confirmed"] is False
            assert "同步失败" in (b_fail["durability_warning"] or "")
            assert b_fail["durability_warning"] != b_unsup["durability_warning"]
            assert verify_export_pack(Path(b_fail["export_dir"]), task_mode="DETECTION")["ok"]

            # 4. Seed legacy export directory with no DB durability record
            legacy_id = "export-20250101-000000-legacy01"
            legacy_dir = config.exports_dir / legacy_id
            legacy_dir.mkdir(parents=True)
            (legacy_dir / "export_manifest.json").write_text(
                json.dumps(
                    {
                        "export_id": legacy_id,
                        "task_id": "task_dur",
                        "created_at": "2025-01-01T00:00:00.000000Z",
                        "export_dir": str(legacy_dir),
                    }
                ),
                encoding="utf-8",
            )
            (legacy_dir / "README.txt").write_text("legacy\n", encoding="utf-8")

            # Internal setting key MUST NOT leak in GET /api/settings
            settings_resp = await client.get("/api/settings")
            assert settings_resp.status_code == 200
            assert "_export_durability_status" not in settings_resp.json()

            # 5. GET history returns exact persisted statuses and legacy unknown
            hist = (await client.get("/api/tasks/task_dur/exports")).json()["items"]
            by_id = {item["export_id"]: item for item in hist}
            assert by_id[b_ok["export_id"]]["publish_status"] == "PUBLISHED"
            assert by_id[b_ok["export_id"]]["durability_confirmed"] is True
            assert by_id[b_ok["export_id"]]["durability_warning"] is None

            assert by_id[b_unsup["export_id"]]["publish_status"] == (
                "PUBLISHED_UNCONFIRMED_DURABILITY"
            )
            assert by_id[b_unsup["export_id"]]["durability_confirmed"] is False
            assert (
                by_id[b_unsup["export_id"]]["durability_warning"]
                == b_unsup["durability_warning"]
            )

            assert by_id[b_fail["export_id"]]["publish_status"] == (
                "PUBLISHED_UNCONFIRMED_DURABILITY"
            )
            assert by_id[b_fail["export_id"]]["durability_confirmed"] is False
            assert by_id[b_fail["export_id"]]["durability_warning"] == b_fail["durability_warning"]

            assert by_id[legacy_id]["publish_status"] == "PUBLISHED_UNKNOWN_DURABILITY"
            assert by_id[legacy_id]["durability_confirmed"] is None
            assert by_id[legacy_id]["durability_warning"] is None

            # 6. Issue #72: ENOSPC 507 response MUST return detail=None (no raw OS path leak)
            import frame_labeler.export.yolo as yolo_mod

            def _enospc_zip(*_args: Any, **_kwargs: Any) -> None:
                raise OSError(errno.ENOSPC, "No space left on device: /secret/internal/path")

            monkeypatch.setattr(yolo_mod, "write_yolo_zip", _enospc_zip)
            r_507 = await client.post(
                "/api/tasks/task_dur/exports",
                headers=CSRF_HEADERS,
                json={"mode": "STRICT_COMPLETE"},
            )
            assert r_507.status_code == 507
            body_507 = r_507.json()
            assert body_507["error_code"] == "ENOSPC"
            assert body_507["detail"] is None
            assert "/secret/internal/path" not in r_507.text

    # 7. Simulate full service restart: create a brand-new app against same config/DB!
    app_restarted = create_app(config)
    async with app_restarted.router.lifespan_context(app_restarted):
        transport2 = httpx.ASGITransport(app=app_restarted)
        async with httpx.AsyncClient(
            transport=transport2, base_url="http://testserver"
        ) as client2:
            hist2 = (await client2.get("/api/tasks/task_dur/exports")).json()["items"]
            by_id2 = {item["export_id"]: item for item in hist2}
            assert by_id2[b_fail["export_id"]]["publish_status"] == (
                "PUBLISHED_UNCONFIRMED_DURABILITY"
            )
            assert by_id2[b_fail["export_id"]]["durability_confirmed"] is False
            assert by_id2[b_fail["export_id"]]["durability_warning"] == b_fail["durability_warning"]
            assert by_id2[legacy_id]["publish_status"] == "PUBLISHED_UNKNOWN_DURABILITY"


# ---------------------------------------------------------------------------
# Issue #59: Streaming incomplete_review.csv and O(1) memory w.r.t. views
# ---------------------------------------------------------------------------


def test_issue59_streaming_incomplete_review_memory_and_bitmask_validation(
    tmp_path: Path,
) -> None:
    config, db = _prepare_db(tmp_path)
    try:
        num_frames = 40
        num_targets = 15

        def _seed_gapped_task(task_id: str, tile_mode: str, num_tiles: int) -> None:
            with db.write_tx() as conn:
                if task_id == "task_gap_full":
                    ep = _seed_endpoint(conn, "ep_1")
                    tgs = [
                        _seed_target(conn, f"t_{i:02d}", f"类_{i:02d}")
                        for i in range(num_targets)
                    ]
                else:
                    ep = dict(
                        conn.execute(
                            "SELECT * FROM endpoints WHERE endpoint_id = 'ep_1'"
                        ).fetchone()
                    )
                    tgs = [
                        dict(r)
                        for r in conn.execute(
                            "SELECT * FROM targets ORDER BY target_id ASC"
                        ).fetchall()
                    ]
            _, fids, bids = _seed_task_with_frames(
                config,
                db,
                task_id=task_id,
                status="COMPLETED_WITH_FAILURES",
                endpoints=[ep],
                targets=tgs,
                tile_mode=tile_mode,
                batch_size=num_targets,
                num_frames=num_frames,
                batch_status="SUCCEEDED",
            )
            now = utc_now()
            with db.write_tx() as conn:
                judgments: list[tuple[Any, ...]] = []
                dets: list[tuple[Any, ...]] = []
                for f_idx, fid in enumerate(fids):
                    for tile_idx in range(num_tiles):
                        bid = bids[f_idx * num_tiles + tile_idx]
                        for t_idx in range(num_targets):
                            tid = f"t_{t_idx:02d}"
                            if t_idx == 0 and tile_idx == 0:
                                judgments.append(
                                    (task_id, fid, tile_idx, tid, bid, 1, "POSITIVE", None, now)
                                )
                            else:
                                judgments.append(
                                    (
                                        task_id,
                                        fid,
                                        tile_idx,
                                        tid,
                                        bid,
                                        1,
                                        "UNJUDGED",
                                        "TIMEOUT",
                                        now,
                                    )
                                )
                        if tile_idx == 0:
                            dets.append(
                                (
                                    task_id,
                                    fid,
                                    0,
                                    bid,
                                    1,
                                    "t_00",
                                    10.0,
                                    10.0,
                                    30.0,
                                    30.0,
                                    0.9,
                                    0,
                                    None,
                                    None,
                                    "ep_1",
                                    now,
                                )
                            )
                conn.executemany(
                    """
                    INSERT INTO target_view_judgments (
                        task_id, frame_id, tile_index, target_id, batch_id,
                        result_revision, status, reason, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    judgments,
                )
                conn.executemany(
                    """
                    INSERT INTO detections (
                        task_id, frame_id, tile_index, batch_id, result_revision,
                        target_id, x, y, w, h, confidence, touches_tile_edge,
                        filtered_reason, suppressed_by, endpoint_id, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    dets,
                )

        _seed_gapped_task("task_gap_full", "FULL", 1)
        _seed_gapped_task("task_gap_grid", "GRID_3X3", 9)

        opts = ExportOptions(
            mode=ExportMode.CVAT_PREANNOTATION, omit_zero_hit=False, page_size=10
        )

        def _measure(task_id: str, csv_path: Path) -> tuple[Any, int]:
            gc.collect()
            tracemalloc.start()
            try:
                with db.read_snapshot() as conn:
                    plan = build_export_plan_from_snapshot(
                        conn,
                        config,
                        task_id,
                        opts,
                        incomplete_review_path=csv_path,
                    )
                gc.collect()
                current_bytes, _ = tracemalloc.get_traced_memory()
                return plan, current_bytes
            finally:
                tracemalloc.stop()

        csv_full = tmp_path / "full_inc.csv"
        csv_grid = tmp_path / "grid_inc.csv"
        plan_full, mem_full = _measure("task_gap_full", csv_full)
        plan_grid, mem_grid = _measure("task_gap_grid", csv_grid)

        assert all(item.gaps == () for item in plan_full.frames)
        assert all(item.gaps == () for item in plan_grid.frames)
        assert all(item.has_gaps is True for item in plan_full.frames)
        assert all(item.has_gaps is True for item in plan_grid.frames)
        # In GRID_3X3, t_00 is PRESENT on view 0 and UNJUDGED on views 1..8 -> partial_coverage=True
        assert all(item.partial_coverage is False for item in plan_full.frames)
        assert all(item.partial_coverage is True for item in plan_grid.frames)

        with csv_full.open(encoding="utf-8", newline="") as f:
            rows_full = list(csv.reader(f))
        with csv_grid.open(encoding="utf-8", newline="") as f:
            rows_grid = list(csv.reader(f))
        assert len(rows_full) - 1 == 40 * (15 * 1 - 1)  # 560
        assert len(rows_grid) - 1 == 40 * (15 * 9 - 1)  # 5360

        # Memory retained in ExportPlan MUST NOT grow proportionally with 9x views!
        assert mem_grid < max(mem_full * 2.0, mem_full + 128 * 1024)

        # Full export + self-check (streaming bitmask validator) passes cleanly!
        active_exports: dict[str, int] = {}
        export_lock = threading.Lock()
        res = run_task_export(
            config=config,
            database=db,
            task_id="task_gap_grid",
            active_exports=active_exports,
            export_lock=export_lock,
            options=opts,
        )
        assert res.manifest["incomplete_frame_count"] == 40
        assert verify_export_pack(res.export_dir, task_mode="DETECTION")["ok"] is True

        # Duplicate (file_name, target_id, view_index) row MUST be rejected by bitmask validator
        inc_csv = res.export_dir / "incomplete_review.csv"
        os.chmod(inc_csv, 0o644)
        existing_lines = inc_csv.read_text(encoding="utf-8").splitlines()
        inc_csv.write_text("\n".join([*existing_lines, existing_lines[1]]) + "\n", encoding="utf-8")
        bad_report = verify_export_pack(res.export_dir, task_mode="DETECTION")
        assert bad_report["ok"] is False
        assert any("Duplicate" in err for err in bad_report["errors"])
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Issue #46: Transient probe/extract/mount I/O, multi-video isolation, retry route
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _FakeSourceStatus:
    status: str
    snapshot: FileStatSnapshot | None = None
    error: str | None = None


@pytest.mark.asyncio
async def test_issue46_transient_probe_extract_and_empty_mount_io_handling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, db = _prepare_db(tmp_path)
    try:
        video_root = tmp_path / "videos"
        video_root.mkdir()
        clip = video_root / "clip1.mp4"
        clip.write_bytes(b"synthetic-mp4-data" * 32)
        now = utc_now()

        with db.write_tx() as conn:
            set_setting(conn, "allowed_video_roots", [str(video_root)])
            ep = _seed_endpoint(conn, "ep_1")
            t1 = _seed_target(conn, "t_1", "车辆")
            snapshot = build_task_snapshot(
                mode="DETECTION",
                frame_interval_sec=2.0,
                tile_mode="FULL",
                tile_overlap=0.15,
                batch_size=4,
                endpoints=[ep],
                targets=[t1],
                blank_filter={"enabled": False},
                dedup={"enabled": False},
                guardrails={},
                max_retries=0,
                endpoint_cooldown_sec=60,
            )
            conn.execute(
                """
                INSERT INTO tasks (
                    task_id, name, status, run_epoch, snapshot_json, endpoint_ids_json,
                    allow_mixed_endpoints, estimated_requests, created_at, updated_at
                )
                VALUES ('task_io46', 'IO46', 'PREPROCESSING', 1, ?, '["ep_1"]', 0, 1, ?, ?)
                """,
                (json.dumps(snapshot, ensure_ascii=False), now, now),
            )
            conn.execute(
                """
                INSERT INTO videos (
                    video_id, task_id, sort_order, source_path, status, created_at, updated_at
                )
                VALUES ('v1', 'task_io46', 0, ?, 'PENDING', ?, ?)
                """,
                (str(clip), now, now),
            )

        # Case A: Single injected ffprobe Input/output error recovers on retry -> DONE
        probe_calls = [0]

        async def _flaky_probe(_path: Path, **_kw: Any) -> VideoProbeResult:
            probe_calls[0] += 1
            if probe_calls[0] == 1:
                raise VideoProbeError("ffprobe failed: Input/output error")
            return VideoProbeResult(0, 0, 1000, 160, 120, 10.0, 0)

        extract_calls = [0]

        async def _flaky_extract(*, tmp_jpg_path: Path, **_kw: Any) -> ExtractedFrame:
            extract_calls[0] += 1
            if extract_calls[0] == 1:
                raise FrameExtractionError("ffmpeg failed: Stale file handle")
            _write_jpeg(tmp_jpg_path, 160, 120)
            return ExtractedFrame(tmp_path=tmp_jpg_path, width=160, height=120, actual_pts_ms=0)

        monkeypatch.setattr(engine_module, "probe_video", _flaky_probe)
        monkeypatch.setattr(engine_module, "extract_frame_to_tmp", _flaky_extract)

        engine = TaskEngine(config, db, source_io_retry_delays=(0.01, 0.01))
        try:
            ok = await engine._run_preprocessing("task_io46", 1, snapshot)
            assert ok is True
            assert probe_calls[0] == 2
            assert extract_calls[0] == 2
            with db.read_snapshot() as conn:
                vrow = conn.execute(
                    "SELECT status, failed_frame_count FROM videos WHERE video_id = 'v1'"
                ).fetchone()
            assert vrow["status"] == "DONE"
            assert vrow["failed_frame_count"] == 0

            # Case B: Unmounted empty root -> PAUSED + SOURCE_IO_ERROR (NOT SOURCE_CHANGED)
            empty_mount = tmp_path / "nas_mount"
            empty_mount.mkdir()
            with db.write_tx() as conn:
                conn.execute("UPDATE tasks SET status = 'COMPLETED' WHERE task_id = 'task_io46'")
                set_setting(conn, "allowed_video_roots", [str(empty_mount)])
                conn.execute(
                    """
                    INSERT INTO tasks (
                        task_id, name, status, run_epoch, snapshot_json, endpoint_ids_json,
                        allow_mixed_endpoints, estimated_requests, created_at, updated_at
                    )
                    VALUES ('task_mnt', 'Mount', 'PREPROCESSING', 1, ?, '["ep_1"]', 0, 1, ?, ?)
                    """,
                    (json.dumps(snapshot, ensure_ascii=False), now, now),
                )
                conn.execute(
                    """
                    INSERT INTO videos (
                        video_id, task_id, sort_order, source_path, sha256, duration_ms,
                        stream_index, stream_start_ms, status, created_at, updated_at
                    )
                    VALUES ('v_mnt', 'task_mnt', 0, ?, ?, 1000, 0, 0, 'EXTRACTING', ?, ?)
                    """,
                    (str(empty_mount / "clip.mp4"), "a" * 64, now, now),
                )
            ok_mnt = await engine._run_preprocessing("task_mnt", 1, snapshot)
            assert ok_mnt is False
            with db.read_snapshot() as conn:
                t_mnt = conn.execute(
                    "SELECT status, pause_reason FROM tasks WHERE task_id = 'task_mnt'"
                ).fetchone()
                v_mnt = conn.execute(
                    "SELECT status FROM videos WHERE video_id = 'v_mnt'"
                ).fetchone()
            assert tuple(t_mnt) == ("PAUSED", "SOURCE_IO_ERROR")
            assert v_mnt["status"] == "EXTRACTING"

            # Case C: Confirmed readable genuinely invalid media -> PROBE_FAILED (no retry loop)
            invalid_clip = video_root / "not_a_video.mp4"
            invalid_clip.write_bytes(b"definitely-not-a-valid-video" * 16)
            invalid_calls = [0]

            async def _invalid_probe(_path: Path, **_kw: Any) -> VideoProbeResult:
                invalid_calls[0] += 1
                raise VideoProbeError("未找到有效主视频流")

            monkeypatch.setattr(engine_module, "probe_video", _invalid_probe)
            with db.write_tx() as conn:
                set_setting(conn, "allowed_video_roots", [str(video_root)])
                conn.execute(
                    """
                    INSERT INTO tasks (
                        task_id, name, status, run_epoch, snapshot_json, endpoint_ids_json,
                        allow_mixed_endpoints, estimated_requests, created_at, updated_at
                    )
                    VALUES ('task_badm', 'BadMedia', 'PREPROCESSING', 1, ?, '["ep_1"]', 0, 1, ?, ?)
                    """,
                    (json.dumps(snapshot, ensure_ascii=False), now, now),
                )
                conn.execute(
                    """
                    INSERT INTO videos (
                        video_id, task_id, sort_order, source_path, status, created_at, updated_at
                    )
                    VALUES ('v_badm', 'task_badm', 0, ?, 'PENDING', ?, ?)
                    """,
                    (str(invalid_clip), now, now),
                )
            ok_badm = await engine._run_preprocessing("task_badm", 1, snapshot)
            assert ok_badm is True
            assert invalid_calls[0] == 1
            with db.read_snapshot() as conn:
                v_badm = conn.execute(
                    "SELECT status FROM videos WHERE video_id = 'v_badm'"
                ).fetchone()
            assert v_badm["status"] == "PROBE_FAILED"

            # Case D: Persistent ffprobe Permission denied -> PAUSED + SOURCE_IO_ERROR (PENDING)
            async def _perm_probe(_path: Path, **_kw: Any) -> VideoProbeResult:
                raise VideoProbeError("ffprobe failed: Permission denied")

            monkeypatch.setattr(engine_module, "probe_video", _perm_probe)
            with db.write_tx() as conn:
                conn.execute("UPDATE tasks SET status = 'COMPLETED' WHERE task_id = 'task_badm'")
                conn.execute(
                    """
                    INSERT INTO tasks (
                        task_id, name, status, run_epoch, snapshot_json, endpoint_ids_json,
                        allow_mixed_endpoints, estimated_requests, created_at, updated_at
                    )
                    VALUES ('task_perm', 'PermIO', 'PREPROCESSING', 1, ?, '["ep_1"]', 0, 1, ?, ?)
                    """,
                    (json.dumps(snapshot, ensure_ascii=False), now, now),
                )
                conn.execute(
                    """
                    INSERT INTO videos (
                        video_id, task_id, sort_order, source_path, status, created_at, updated_at
                    )
                    VALUES ('v_perm', 'task_perm', 0, ?, 'PENDING', ?, ?)
                    """,
                    (str(clip), now, now),
                )
            ok_perm = await engine._run_preprocessing("task_perm", 1, snapshot)
            assert ok_perm is False
            with db.read_snapshot() as conn:
                t_perm = conn.execute(
                    "SELECT status, pause_reason FROM tasks WHERE task_id = 'task_perm'"
                ).fetchone()
                v_perm = conn.execute(
                    "SELECT status FROM videos WHERE video_id = 'v_perm'"
                ).fetchone()
            assert tuple(t_perm) == ("PAUSED", "SOURCE_IO_ERROR")
            assert v_perm["status"] == "PENDING"
        finally:
            await engine.shutdown()
    finally:
        db.close()


@pytest.mark.asyncio
async def test_issue46_multi_video_isolates_io_error_and_retry_route_resumes_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = Config(data_dir=tmp_path / "data")
    app = create_app(config)

    async with app.router.lifespan_context(app):
        db = app.state.database
        engine = app.state.task_engine
        engine.source_io_retry_delays = (0.01, 0.01)

        async def _ok_vision(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "stop", "message": {"content": "[]"}}]},
            )

        await engine.openai_client.aclose()
        engine.openai_client = OpenAIVisionClient(transport=httpx.MockTransport(_ok_vision))
        engine._api_key_provider = lambda _ep: None

        video_root = tmp_path / "videos"
        video_root.mkdir()
        v1_path = video_root / "bad_io.mp4"
        v2_path = video_root / "healthy.mp4"
        v1_path.write_bytes(b"v1-bytes" * 32)
        v2_path.write_bytes(b"v2-bytes" * 32)
        now = utc_now()

        with db.write_tx() as conn:
            set_setting(conn, "allowed_video_roots", [str(video_root)])
            ep = _seed_endpoint(conn, "ep_1")
            t1 = _seed_target(conn, "t_1", "车辆")
            snapshot = build_task_snapshot(
                mode="DETECTION",
                frame_interval_sec=2.0,
                tile_mode="FULL",
                tile_overlap=0.15,
                batch_size=4,
                endpoints=[ep],
                targets=[t1],
                blank_filter={"enabled": False},
                dedup={"enabled": False},
                guardrails={},
                max_retries=0,
                endpoint_cooldown_sec=60,
            )
            conn.execute(
                """
                INSERT INTO tasks (
                    task_id, name, status, run_epoch, snapshot_json, endpoint_ids_json,
                    allow_mixed_endpoints, estimated_requests, created_at, updated_at
                )
                VALUES ('task_multi46', 'Multi46', 'QUEUED', 0, ?, '["ep_1"]', 0, 2, ?, ?)
                """,
                (json.dumps(snapshot, ensure_ascii=False), now, now),
            )
            conn.execute(
                """
                INSERT INTO videos (
                    video_id, task_id, sort_order, source_path, status, created_at, updated_at
                )
                VALUES ('v_bad', 'task_multi46', 0, ?, 'PENDING', ?, ?),
                       ('v_ok', 'task_multi46', 1, ?, 'PENDING', ?, ?)
                """,
                (str(v1_path), now, now, str(v2_path), now, now),
            )

        v1_broken = [True]

        async def _probe_stub(path: Path, **_kw: Any) -> VideoProbeResult:
            if path.name == "bad_io.mp4" and v1_broken[0]:
                raise VideoProbeError("ffprobe: Input/output error")
            return VideoProbeResult(0, 0, 1000, 160, 120, 10.0, 0)

        async def _extract_stub(*, tmp_jpg_path: Path, **_kw: Any) -> ExtractedFrame:
            _write_jpeg(tmp_jpg_path, 160, 120)
            return ExtractedFrame(tmp_path=tmp_jpg_path, width=160, height=120, actual_pts_ms=0)

        monkeypatch.setattr(engine_module, "probe_video", _probe_stub)
        monkeypatch.setattr(engine_module, "extract_frame_to_tmp", _extract_stub)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Start task: v_bad isolated as ERROR(SOURCE_IO_ERROR), v_ok runs to inference!
            r_start = await client.post("/api/tasks/task_multi46/start", headers=CSRF_HEADERS)
            assert r_start.status_code == 200
            await engine.wait_until_idle(timeout=5.0)

            task_after = (await client.get("/api/tasks/task_multi46")).json()
            assert task_after["status"] == "COMPLETED_WITH_FAILURES"
            v_map = {v["video_id"]: v for v in task_after["videos"]}
            assert v_map["v_bad"]["status"] == "ERROR"
            assert "SOURCE_IO_ERROR" in (v_map["v_bad"]["error_message"] or "")
            assert v_map["v_ok"]["status"] == "DONE"
            assert task_after["counts"]["frames"]["RETAINED"] == 1

            # Retrying DONE video -> 409
            r_done_retry = await client.post(
                "/api/tasks/task_multi46/videos/v_ok/retry", headers=CSRF_HEADERS
            )
            assert r_done_retry.status_code == 409

            # Fix v_bad I/O, call quiescent retry route, then resume!
            v1_broken[0] = False
            r_retry = await client.post(
                "/api/tasks/task_multi46/videos/v_bad/retry", headers=CSRF_HEADERS
            )
            assert r_retry.status_code == 200
            retry_body = r_retry.json()
            assert retry_body["status"] == "PAUSED"
            assert retry_body["video"]["status"] == "PENDING"

            r_res = await client.post("/api/tasks/task_multi46/resume", headers=CSRF_HEADERS)
            assert r_res.status_code == 200
            await engine.wait_until_idle(timeout=5.0)

            task_final = (await client.get("/api/tasks/task_multi46")).json()
            assert task_final["status"] == "COMPLETED"
            v_map2 = {v["video_id"]: v for v in task_final["videos"]}
            assert v_map2["v_bad"]["status"] == "DONE"
            assert v_map2["v_ok"]["status"] == "DONE"
            # Exactly 2 retained frames total (1 from v_ok, 1 from v_bad, zero duplicates)
            assert task_final["counts"]["frames"]["RETAINED"] == 2


# ---------------------------------------------------------------------------
# Issue #53: Exact planned batch key coverage for aggregates, review, completion
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_issue53_missing_or_extra_planned_batches_block_review_and_complete(
    tmp_path: Path,
) -> None:
    config = Config(data_dir=tmp_path / "data")
    app = create_app(config)

    async with app.router.lifespan_context(app):
        db = app.state.database
        with db.write_tx() as conn:
            ep = _seed_endpoint(conn, "ep_1")
            t1 = _seed_target(conn, "t_1", "车辆")
            t2 = _seed_target(conn, "t_2", "行人")

        snapshot, fids, bids = _seed_task_with_frames(
            config,
            db,
            task_id="task_p53",
            status="RUNNING",
            run_epoch=1,
            endpoints=[ep],
            targets=[t1, t2],
            batch_size=1,
            batch_status="SUCCEEDED",
        )
        fid = fids[0]
        assert len(bids) == 2
        planned_keys = planned_batch_keys_from_snapshot(snapshot)
        assert planned_keys == frozenset({(0, 0), (0, 1)})

        # Delete batch 1 so only 1 of 2 planned batches exists!
        with db.write_tx() as conn:
            conn.execute("DELETE FROM frame_batches WHERE batch_id = ?", (bids[1],))
            agg = recompute_frame_aggregates(conn, fid)
            assert agg["inference_status"] == "RUNNING"  # NEVER COMPLETE or PARTIAL_FAILED!

            # Even if frames.inference_status is forced to PARTIAL_FAILED, review & complete block!
            conn.execute(
                "UPDATE frames SET inference_status = 'PARTIAL_FAILED' WHERE frame_id = ?",
                (fid,),
            )

        sm = TaskStateMachine(config, db)
        assert sm.complete_task("task_p53", expected_run_epoch=1) is None

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            detail = (await client.get(f"/api/tasks/task_p53/frames/{fid}")).json()
            assert detail["review_ready"] is False

            ready_list = (
                await client.get("/api/tasks/task_p53/frames?review_ready_only=true")
            ).json()
            assert ready_list["frames"] == []

            r_block = await client.post(
                f"/api/tasks/task_p53/frames/{fid}/mark-reviewed",
                headers=CSRF_HEADERS,
                json={"expected_revision": 1},
            )
            assert r_block.status_code == 409
            assert r_block.json()["detail"]["review_ready"] is False
            assert r_block.json()["detail"]["missing_planned_batches"] == 1

            # Verify helper rejects duplicate & extra keys too
            exact_dup, _, _ = evaluate_active_batch_plan(
                [(0, 0, "SUCCEEDED"), (0, 0, "SUCCEEDED")], planned_keys
            )
            assert exact_dup is False
            exact_extra, _, _ = evaluate_active_batch_plan(
                [(0, 0, "SUCCEEDED"), (0, 1, "SUCCEEDED"), (0, 9, "SUCCEEDED")], planned_keys
            )
            assert exact_extra is False

            # Restore planned batch (0, 1) as terminal FAILED -> review_ready=True, 200 OK!
            now = utc_now()
            with db.write_tx() as conn:
                conn.execute(
                    """
                    INSERT INTO frame_batches (
                        task_id, frame_id, tile_index, batch_index, target_ids_json,
                        result_revision, is_active, lease_version, status,
                        retry_count, reclaim_count, endpoint_id, created_at, updated_at
                    )
                    VALUES ('task_p53', ?, 0, 1, '["t_2"]', 1, 1, 0, 'FAILED', 1, 0, 'ep_1', ?, ?)
                    """,
                    (fid, now, now),
                )
                agg2 = recompute_frame_aggregates(conn, fid)
                assert agg2["inference_status"] == "PARTIAL_FAILED"

            detail2 = (await client.get(f"/api/tasks/task_p53/frames/{fid}")).json()
            assert detail2["review_ready"] is True

            r_ok = await client.post(
                f"/api/tasks/task_p53/frames/{fid}/mark-reviewed",
                headers=CSRF_HEADERS,
                json={"expected_revision": 1},
            )
            assert r_ok.status_code == 200
            assert r_ok.json()["reviewed_revision"] == 1

            assert sm.complete_task("task_p53", expected_run_epoch=1) == "COMPLETED_WITH_FAILURES"


# ---------------------------------------------------------------------------
# Issue #56: acquire_lease re-checks cooldown/epoch & CAS-rolls back cleanly
# ---------------------------------------------------------------------------


def test_issue56_acquire_lease_rechecks_cooldown_and_cas_rolls_back(tmp_path: Path) -> None:
    config, db = _prepare_db(tmp_path)
    try:
        snapshot, _, batch_ids = _seed_task_with_frames(
            config,
            db,
            task_id="task_cd56",
            status="RUNNING",
            run_epoch=1,
            batch_status="PENDING",
        )
        ep_snap = snapshot["endpoints"][0]
        clock = [100.0]
        dispatcher = BatchDispatcher(db, default_cooldown_sec=60.0, monotonic_fn=lambda: clock[0])

        # Interleave: after acquire_lease's write_tx commits RUNNING, another batch triggers
        # cooldown BEFORE acquire_lease acquires self._lock to register the lease!
        real_write_tx = db.write_tx
        injected = [False]

        @contextmanager
        def _interleaved_write_tx():
            with real_write_tx() as conn:
                yield conn
            if not injected[0]:
                injected[0] = True
                state = dispatcher.get_health_state("ep_1")
                state.health_epoch += 1
                state.cooldown_until = clock[0] + 60.0
                state.half_open_in_flight = False

        db.write_tx = _interleaved_write_tx  # type: ignore[method-assign]
        lease = dispatcher.acquire_lease(
            task_id="task_cd56", expected_run_epoch=1, endpoint_snapshot=ep_snap
        )
        db.write_tx = real_write_tx  # type: ignore[method-assign]

        assert lease is None
        state = dispatcher.get_health_state("ep_1")
        assert state.in_flight == 0
        assert state.owned_views == set()
        assert dispatcher.is_endpoint_in_cooldown("ep_1") is True

        with db.read_snapshot() as conn:
            brow = conn.execute(
                "SELECT status, reclaim_count, attempt_id, endpoint_id FROM frame_batches "
                "WHERE batch_id = ?",
                (batch_ids[0],),
            ).fetchone()
        assert brow["status"] == "PENDING"
        assert brow["reclaim_count"] == 0
        assert brow["attempt_id"] is None
        assert brow["endpoint_id"] is None

        # After cooldown expires, controlled half-open probe succeeds and clears cooldown!
        clock[0] = 170.0
        probe = dispatcher.acquire_lease(
            task_id="task_cd56", expected_run_epoch=1, endpoint_snapshot=ep_snap
        )
        assert probe is not None and probe.is_half_open_probe is True
        assert dispatcher.commit_success(
            probe,
            actual_model="demo-vl",
            actual_parser_profile="json_bbox",
            latency_ms=10,
            prompt_tokens=1,
            completion_tokens=1,
            raw_response_excerpt="[]",
            detections=[],
            judgments=[ViewJudgment("t_1", "NEGATIVE", None)],
        )
        assert dispatcher.is_endpoint_in_cooldown("ep_1") is False
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Issue #57: Persistent write-back failures bounded even when reclaim succeeds
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_issue57_persistent_write_back_failure_bounded_and_pauses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, db = _prepare_db(tmp_path)
    try:
        _, _, batch_ids = _seed_task_with_frames(
            config,
            db,
            task_id="task_wb57",
            status="QUEUED",
            run_epoch=0,
            max_retries=1,
            batch_status="PENDING",
        )
        attempts = [0]

        async def _ok_handler(_req: httpx.Request) -> httpx.Response:
            attempts[0] += 1
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "stop", "message": {"content": "[]"}}]},
            )

        engine = TaskEngine(
            config,
            db,
            openai_client=OpenAIVisionClient(transport=httpx.MockTransport(_ok_handler)),
            api_key_provider=lambda _ep: None,
        )
        try:
            def _boom_commit(*_args: Any, **_kwargs: Any) -> Any:
                raise sqlite3.OperationalError("simulated persistent write failure")

            monkeypatch.setattr(engine.dispatcher, "commit_success", _boom_commit)
            monkeypatch.setattr(engine.dispatcher, "commit_failure_or_retry", _boom_commit)

            await engine.start_task("task_wb57")
            await engine.wait_until_idle(timeout=5.0)

            assert attempts[0] == 2  # max(2, max_retries + 1) == 2, NEVER unbounded!
            with db.read_snapshot() as conn:
                trow = conn.execute(
                    "SELECT status, pause_reason FROM tasks WHERE task_id = 'task_wb57'"
                ).fetchone()
                brow = conn.execute(
                    "SELECT status, retry_count, reclaim_count FROM frame_batches "
                    "WHERE batch_id = ?",
                    (batch_ids[0],),
                ).fetchone()
            assert tuple(trow) == ("PAUSED", "BATCH_WRITE_ERROR")
            assert brow["status"] == "PENDING"
            assert brow["retry_count"] == 0
            assert brow["reclaim_count"] == 2

            # Part B: commit_success commits to DB then raises post-commit error;
            # commit_failure_or_retry raises, reclaim_single_lease returns False because
            # batch is already terminal SUCCEEDED -> task completes cleanly (no BATCH_WRITE_ERROR)!
            real_commit_success = BatchDispatcher.commit_success

            def _commit_then_raise(self_disp: Any, lease: Any, **kwargs: Any) -> bool:
                applied = real_commit_success(self_disp, lease, **kwargs)
                assert applied is True
                raise RuntimeError("post-commit transient failure")

            monkeypatch.setattr(
                engine.dispatcher,
                "commit_success",
                lambda lease, **kw: _commit_then_raise(engine.dispatcher, lease, **kw),
            )
            await engine.resume_task("task_wb57")
            await engine.wait_until_idle(timeout=5.0)
            with db.read_snapshot() as conn:
                t_final = conn.execute(
                    "SELECT status, pause_reason FROM tasks WHERE task_id = 'task_wb57'"
                ).fetchone()
            assert tuple(t_final) == ("COMPLETED", None)
        finally:
            await engine.shutdown()
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Issue #69: cleanup_task_frames_dir catches OSError across all path checks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_issue69_cleanup_task_frames_dir_unified_oserror_handling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = Config(data_dir=tmp_path / "data")
    app = create_app(config)

    async with app.router.lifespan_context(app):
        db = app.state.database
        _seed_task_with_frames(config, db, task_id="task_cln69", status="COMPLETED")

        real_exists = Path.exists

        def _boom_exists(self: Path) -> bool:
            if self.name == "task_cln69":
                raise PermissionError(errno.EACCES, "stat denied on dir")
            return real_exists(self)

        monkeypatch.setattr(Path, "exists", _boom_exists)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.delete("/api/tasks/task_cln69", headers=CSRF_HEADERS)
            assert resp.status_code == 200
            body = resp.json()
            assert body["deleted"] is True
            assert body["cleanup_status"] == "FAILED"
            assert "stat denied" in (body["error"] or "")

            sys_status = (await client.get("/api/system/status")).json()
            assert [p["task_id"] for p in sys_status["pending_frame_cleanups"]] == ["task_cln69"]

            # Restore Path.exists and verify retry cleanup succeeds!
            monkeypatch.setattr(Path, "exists", real_exists)
            r_retry = await client.post("/api/system/cleanup-pending", headers=CSRF_HEADERS)
            assert r_retry.status_code == 200
            assert r_retry.json()["cleaned"] == ["task_cln69"]


# ---------------------------------------------------------------------------
# Issue #70: Prioritize partial-progress frames beyond LIMIT 512 candidates
# ---------------------------------------------------------------------------


def test_issue70_acquire_lease_prioritizes_partial_frame_beyond_512(tmp_path: Path) -> None:
    config, db = _prepare_db(tmp_path)
    try:
        with db.write_tx() as conn:
            ep = _seed_endpoint(conn, "ep_1")
            t1 = _seed_target(conn, "t_1", "车辆")
            t2 = _seed_target(conn, "t_2", "行人")
            snapshot = build_task_snapshot(
                mode="DETECTION",
                frame_interval_sec=2.0,
                tile_mode="FULL",
                tile_overlap=0.15,
                batch_size=1,
                endpoints=[ep],
                targets=[t1, t2],
                blank_filter={"enabled": False},
                dedup={"enabled": False},
                guardrails={},
                max_retries=1,
                endpoint_cooldown_sec=60,
            )
            now = utc_now()
            video_sha = "1" * 64
            conn.execute(
                """
                INSERT INTO tasks (
                    task_id, name, status, run_epoch, snapshot_json, endpoint_ids_json,
                    allow_mixed_endpoints, estimated_requests, created_at, updated_at
                )
                VALUES ('task_70', 'Task70', 'RUNNING', 1, ?, '["ep_1"]', 0, 1100, ?, ?)
                """,
                (json.dumps(snapshot, ensure_ascii=False), now, now),
            )
            conn.execute(
                """
                INSERT INTO videos (
                    video_id, task_id, sort_order, source_path, sha256,
                    duration_ms, status, created_at, updated_at
                )
                VALUES ('vid_70', 'task_70', 0, '/v/70.mp4', ?, 5000, 'DONE', ?, ?)
                """,
                (video_sha, now, now),
            )
            num_frames = 540
            frame_rows = [
                (
                    "task_70",
                    "vid_70",
                    idx,
                    f"11111111_{idx + 1}_t{idx * 1000}.jpg",
                    idx * 1000,
                    idx * 1000,
                    160,
                    120,
                    "RETAINED",
                    "PENDING",
                    1,
                    now,
                    now,
                )
                for idx in range(num_frames)
            ]
            conn.executemany(
                """
                INSERT INTO frames (
                    task_id, video_id, frame_index_in_video, file_name, target_t_ms,
                    actual_pts_ms, width, height, preprocess_status, inference_status,
                    result_revision, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                frame_rows,
            )
            all_fids = [
                int(r[0])
                for r in conn.execute(
                    "SELECT frame_id FROM frames WHERE task_id = 'task_70' ORDER BY frame_id ASC"
                ).fetchall()
            ]
            last_fid = all_fids[-1]
            batch_inserts = []
            for fid in all_fids:
                b0_status = "SUCCEEDED" if fid == last_fid else "PENDING"
                batch_inserts.append(
                    ("task_70", fid, 0, 0, '["t_1"]', 1, 1, 0, b0_status, 0, 0, now, now)
                )
                batch_inserts.append(
                    ("task_70", fid, 0, 1, '["t_2"]', 1, 1, 0, "PENDING", 0, 0, now, now)
                )
            conn.executemany(
                """
                INSERT INTO frame_batches (
                    task_id, frame_id, tile_index, batch_index, target_ids_json,
                    result_revision, is_active, lease_version, status,
                    retry_count, reclaim_count, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                batch_inserts,
            )

        dispatcher = BatchDispatcher(db)
        ep_snap = snapshot["endpoints"][0]

        # First lease MUST pick the partial-progress frame (last_fid, batch_index=1)!
        first_lease = dispatcher.acquire_lease(
            task_id="task_70", expected_run_epoch=1, endpoint_snapshot=ep_snap
        )
        assert first_lease is not None
        assert first_lease.frame_id == last_fid
        assert first_lease.batch_index == 1
        assert dispatcher.commit_success(
            first_lease,
            actual_model="demo-vl",
            actual_parser_profile="json_bbox",
            latency_ms=5,
            prompt_tokens=1,
            completion_tokens=1,
            raw_response_excerpt="[]",
            detections=[],
            judgments=[ViewJudgment("t_2", "NEGATIVE", None)],
        )

        # Next lease picks first unstarted frame (all_fids[0], batch_index=0) without starvation!
        second_lease = dispatcher.acquire_lease(
            task_id="task_70", expected_run_epoch=1, endpoint_snapshot=ep_snap
        )
        assert second_lease is not None
        assert second_lease.frame_id == all_fids[0]
        assert second_lease.batch_index == 0
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Issue #78: Atomic server-side auto_start on POST /api/tasks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_issue78_create_task_auto_start_and_conflict_feedback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = Config(data_dir=tmp_path / "data")
    app = create_app(config)

    async with app.router.lifespan_context(app):
        db = app.state.database
        engine = app.state.task_engine
        video_root = tmp_path / "videos"
        video_root.mkdir()
        clip = video_root / "clip.mp4"
        clip.write_bytes(b"mp4-content" * 16)

        with db.write_tx() as conn:
            set_setting(conn, "allowed_video_roots", [str(video_root)])
            _seed_endpoint(conn, "ep_1")
            _seed_target(conn, "t_1", "车辆")

        from frame_labeler.api.routes import tasks as tasks_route

        async def _fake_probe(*_args: Any, **_kwargs: Any) -> VideoProbeResult:
            return VideoProbeResult(0, 0, 2000, 160, 120, 10.0, 0)

        monkeypatch.setattr(tasks_route, "probe_video", _fake_probe)

        blocker = asyncio.Event()
        started_ev = asyncio.Event()

        async def _blocking_run(_task_id: str, _epoch: int) -> None:
            started_ev.set()
            await blocker.wait()

        monkeypatch.setattr(engine, "_run_task", _blocking_run)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            base_payload = {
                "name": "QueuedOnly",
                "video_paths": [str(clip)],
                "target_ids": ["t_1"],
                "endpoint_ids": ["ep_1"],
            }
            # 1. Default auto_start=False -> stays QUEUED
            r_def = await client.post("/api/tasks", headers=CSRF_HEADERS, json=base_payload)
            assert r_def.status_code == 201
            b_def = r_def.json()
            assert b_def["status"] == "QUEUED"
            assert b_def["auto_start_requested"] is False
            assert b_def["started"] is False
            assert b_def["start_error"] is None

            # 2. auto_start=True -> created and started atomically server-side
            r_auto = await client.post(
                "/api/tasks",
                headers=CSRF_HEADERS,
                json={**base_payload, "name": "AutoStarted", "auto_start": True},
            )
            assert r_auto.status_code == 201
            b_auto = r_auto.json()
            assert b_auto["auto_start_requested"] is True
            assert b_auto["started"] is True
            assert b_auto["start_error"] is None
            assert b_auto["status"] in ("PREPROCESSING", "RUNNING")
            await asyncio.wait_for(started_ev.wait(), timeout=5.0)

            # 3. auto_start=True while another task is active -> 201 QUEUED + 409 start_error
            r_conf = await client.post(
                "/api/tasks",
                headers=CSRF_HEADERS,
                json={**base_payload, "name": "ConflictAuto", "auto_start": True},
            )
            assert r_conf.status_code == 201
            b_conf = r_conf.json()
            assert b_conf["status"] == "QUEUED"
            assert b_conf["auto_start_requested"] is True
            assert b_conf["started"] is False
            assert b_conf["start_error"] is not None
            assert b_conf["start_error"]["status_code"] == 409
            assert b_conf["start_error"]["error_code"] == "CONFLICT"

            blocker.set()
            await engine.stop_active_runner()


# ---------------------------------------------------------------------------
# Issues #52 & #83: Review delete version tokens & SQL pushdown + keyset pagination
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_issue52_stale_undo_token_skips_modified_frames(tmp_path: Path) -> None:
    config = Config(data_dir=tmp_path / "data")
    app = create_app(config)

    async with app.router.lifespan_context(app):
        db = app.state.database
        _, fids, _ = _seed_task_with_frames(
            config, db, task_id="task_tok52", status="COMPLETED", num_frames=2
        )
        f1, f2 = fids

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Window A deletes [f1, f2]
            r_del_a = await client.post(
                "/api/tasks/task_tok52/frames/delete",
                headers=CSRF_HEADERS,
                json={"frame_ids": [f1, f2]},
            )
            assert r_del_a.status_code == 200
            tok_a = r_del_a.json()["frame_tokens"]
            assert str(f1) in tok_a and str(f2) in tok_a
            assert r_del_a.json()["skipped_conflict_ids"] == []

            # Window B restores f1 and re-deletes f1
            r_res_b = await client.post(
                "/api/tasks/task_tok52/frames/restore",
                headers=CSRF_HEADERS,
                json={"frame_ids": [f1]},
            )
            assert r_res_b.status_code == 200
            r_del_b = await client.post(
                "/api/tasks/task_tok52/frames/delete",
                headers=CSRF_HEADERS,
                json={"frame_ids": [f1]},
            )
            assert r_del_b.status_code == 200
            assert r_del_b.json()["frame_tokens"][str(f1)] != tok_a[str(f1)]

            # Window A sends stale undo with expected_tokens -> f1 skipped, f2 restored!
            r_undo = await client.post(
                "/api/tasks/task_tok52/frames/restore",
                headers=CSRF_HEADERS,
                json={
                    "frame_ids": [f1, f2],
                    "expected_tokens": {str(f1): tok_a[str(f1)], str(f2): tok_a[str(f2)]},
                },
            )
            assert r_undo.status_code == 200
            u_body = r_undo.json()
            assert u_body["updated_count"] == 1
            assert u_body["frame_ids"] == [f2]
            assert u_body["skipped_conflict_ids"] == [f1]

            with db.read_snapshot() as conn:
                states = dict(
                    conn.execute(
                        "SELECT frame_id, deleted_by_user FROM frames WHERE task_id = 'task_tok52'"
                    ).fetchall()
                )
            assert states == {f1: 1, f2: 0}


@pytest.mark.asyncio
async def test_issue83_keyset_pagination_no_skip_and_page_only_aggregation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = Config(data_dir=tmp_path / "data")
    app = create_app(config)

    async with app.router.lifespan_context(app):
        db = app.state.database
        _, fids, bids = _seed_task_with_frames(
            config, db, task_id="task_pg83", status="COMPLETED", num_frames=101
        )
        with db.write_tx() as conn:
            for fid, bid in zip(fids, bids):
                _seed_hit(conn, task_id="task_pg83", frame_id=fid, batch_id=bid)
            conn.execute(
                "UPDATE frames SET hit_target_count = 1 WHERE task_id = 'task_pg83'"
            )

        agg_calls = [0]
        real_agg = review_route._aggregate_frame_from_grid

        def _counting_agg(*args: Any, **kwargs: Any) -> Any:
            agg_calls[0] += 1
            return real_agg(*args, **kwargs)

        monkeypatch.setattr(review_route, "_aggregate_frame_from_grid", _counting_agg)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Page 1 (50 items): ONLY aggregates 50 frames (NOT all 101!)
            agg_calls[0] = 0
            p1 = (
                await client.get("/api/tasks/task_pg83/frames?hit_status=HIT&page=1&page_size=50")
            ).json()
            assert p1["total"] == 101
            assert len(p1["frames"]) == 50
            assert agg_calls[0] == 50
            assert p1["has_prev"] is False
            assert p1["prev_cursor"] is None
            assert p1["has_next"] is True
            assert p1["next_cursor"] == fids[49]

            # Concurrent user B deletes frame 0 (first frame on page 1)
            r_del = await client.post(
                "/api/tasks/task_pg83/frames/delete",
                headers=CSRF_HEADERS,
                json={"frame_ids": [fids[0]]},
            )
            assert r_del.status_code == 200

            # User A fetches page 2 with after_frame_id=next_cursor -> starts at fids[50] (no skip!)
            agg_calls[0] = 0
            p2 = (
                await client.get(
                    f"/api/tasks/task_pg83/frames?hit_status=HIT&page_size=50"
                    f"&after_frame_id={p1['next_cursor']}"
                )
            ).json()
            assert p2["total"] == 100
            assert [f["frame_id"] for f in p2["frames"]] == fids[50:100]
            assert agg_calls[0] == 50
            assert p2["has_next"] is True
            assert p2["has_prev"] is True
            assert p2["next_cursor"] == fids[99]
            assert p2["prev_cursor"] == fids[50]

            # Page 3 with after_frame_id -> remaining 1 frame (fids[100])
            agg_calls[0] = 0
            p3 = (
                await client.get(
                    f"/api/tasks/task_pg83/frames?hit_status=HIT&page_size=50"
                    f"&after_frame_id={p2['next_cursor']}"
                )
            ).json()
            assert [f["frame_id"] for f in p3["frames"]] == [fids[100]]
            assert agg_calls[0] == 1
            assert p3["has_next"] is False
            assert p3["next_cursor"] is None
            assert p3["has_prev"] is True

            # Navigate backward with before_frame_id=fids[50] -> fids[1:50] in ascending order!
            p_back = (
                await client.get(
                    f"/api/tasks/task_pg83/frames?hit_status=HIT&page_size=50"
                    f"&before_frame_id={p2['prev_cursor']}"
                )
            ).json()
            assert [f["frame_id"] for f in p_back["frames"]] == fids[1:50]
            assert p_back["has_prev"] is False
            assert p_back["has_next"] is True

            # Mutually exclusive after_frame_id + before_frame_id -> 422
            bad_cur = await client.get(
                f"/api/tasks/task_pg83/frames?after_frame_id={fids[10]}&before_frame_id={fids[20]}"
            )
            assert bad_cur.status_code == 422


# ---------------------------------------------------------------------------
# Issues #73, #74, #58, #55, #43, #54: Cross-contracts & sample test efficiency
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_issue73_reject_wevisone_token_with_pixels(tmp_path: Path) -> None:
    config = Config(data_dir=tmp_path / "data")
    app = create_app(config)

    ep_wevis = {
        "endpoint_id": "ep_wv",
        "name": "WeVis",
        "base_url": "http://wv.local/v1",
        "model": "WeVisOne",
        "mode": "DETECTION",
        "parser_profile": "wevisone_token",
        "max_concurrency": 2,
        "timeout_sec": 30,
        "max_image_edge": 0,
        "config_version": 1,
        "enabled": 1,
        "archived": 0,
    }
    with pytest.raises(EndpointConfigError):
        validate_task_endpoints([ep_wevis], coord_space="pixels")
    with pytest.raises(EndpointConfigError):
        build_task_snapshot(
            mode="DETECTION",
            frame_interval_sec=2.0,
            tile_mode="FULL",
            tile_overlap=0.15,
            batch_size=4,
            endpoints=[ep_wevis],
            targets=[{"target_id": "t_1", "name": "车辆"}],
            blank_filter={},
            dedup={},
            guardrails={},
            max_retries=1,
            endpoint_cooldown_sec=60,
            coord_space="pixels",
        )
    # normalized stays valid
    validate_task_endpoints([ep_wevis], coord_space="normalized")

    async with app.router.lifespan_context(app):
        db = app.state.database
        video_root = tmp_path / "videos"
        video_root.mkdir()
        clip = video_root / "c.mp4"
        clip.write_bytes(b"mp4" * 16)
        with db.write_tx() as conn:
            set_setting(conn, "allowed_video_roots", [str(video_root)])
            _seed_endpoint(conn, "ep_wv", parser_profile="wevisone_token")
            _seed_target(conn, "t_1", "车辆")

        with pytest.raises(InvalidTaskConfigError):
            await app.state.task_engine.run_sample_test(
                video_paths=[str(clip)],
                target_ids=["t_1"],
                endpoint_ids=["ep_wv"],
                coord_space="pixels",
            )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r_create = await client.post(
                "/api/tasks",
                headers=CSRF_HEADERS,
                json={
                    "name": "BadPix",
                    "video_paths": [str(clip)],
                    "target_ids": ["t_1"],
                    "endpoint_ids": ["ep_wv"],
                    "coord_space": "pixels",
                },
            )
            assert r_create.status_code == 400

            r_sample = await client.post(
                "/api/tasks/sample-test",
                headers=CSRF_HEADERS,
                json={
                    "video_paths": [str(clip)],
                    "target_ids": ["t_1"],
                    "endpoint_ids": ["ep_wv"],
                    "coord_space": "pixels",
                },
            )
            assert r_sample.status_code == 400


@pytest.mark.asyncio
async def test_issue74_58_sample_test_caches_tile_encoding_and_drains_worker_on_cancel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, db = _prepare_db(tmp_path)
    try:
        video_root = tmp_path / "videos"
        video_root.mkdir()
        clip = video_root / "clip.mp4"
        clip.write_bytes(b"mp4" * 16)
        with db.write_tx() as conn:
            set_setting(conn, "allowed_video_roots", [str(video_root)])
            _seed_endpoint(conn, "ep_1", max_concurrency=2)
            for idx in range(6):
                _seed_target(conn, f"t_{idx}", f"目标_{idx}")

        async def _fake_probe(*_args: Any, **_kwargs: Any) -> VideoProbeResult:
            return VideoProbeResult(0, 0, 2000, 160, 120, 10.0, 0)

        async def _fake_extract(*, tmp_jpg_path: Path, **_kwargs: Any) -> ExtractedFrame:
            _write_jpeg(tmp_jpg_path, 160, 120)
            return ExtractedFrame(tmp_path=tmp_jpg_path, width=160, height=120, actual_pts_ms=0)

        monkeypatch.setattr(engine_module, "probe_video", _fake_probe)
        monkeypatch.setattr(engine_module, "extract_frame_to_tmp", _fake_extract)

        async def _ok_vision(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "stop", "message": {"content": "[]"}}]},
            )

        real_prep = engine_module._prepare_tile_data_url
        prep_calls = [0]

        def _counting_prep(image_path: Path, tile: Any, **kwargs: Any) -> Any:
            prep_calls[0] += 1
            return real_prep(image_path, tile, **kwargs)

        monkeypatch.setattr(engine_module, "_prepare_tile_data_url", _counting_prep)

        engine = TaskEngine(
            config,
            db,
            openai_client=OpenAIVisionClient(transport=httpx.MockTransport(_ok_vision)),
            limiter_pool=EndpointLimiterPool(),
            api_key_provider=lambda _ep: None,
        )
        try:
            # 6 targets with batch_size=1 -> 6 batches on SAME (frame, tile) -> encoded ONLY ONCE!
            res = await engine.run_sample_test(
                video_paths=[str(clip)],
                target_ids=[f"t_{idx}" for idx in range(6)],
                endpoint_ids=["ep_1"],
                sample_count=1,
                batch_size=1,
                blank_filter={"enabled": False},
            )
            assert prep_calls[0] == 1
            assert len(res["frames"][0]["endpoint_results"][0]["batches"]) == 6

            # Cancel while worker thread is blocked in _prepare_tile_data_url -> thread drains
            # BEFORE sample_dir is removed!
            entered_thread = threading.Event()
            release_thread = threading.Event()
            file_still_existed_on_exit = [False]

            def _blocking_prep(image_path: Path, tile: Any, **kwargs: Any) -> Any:
                entered_thread.set()
                release_thread.wait(timeout=5.0)
                file_still_existed_on_exit[0] = image_path.is_file()
                return real_prep(image_path, tile, **kwargs)

            monkeypatch.setattr(engine_module, "_prepare_tile_data_url", _blocking_prep)

            task = asyncio.create_task(
                engine.run_sample_test(
                    video_paths=[str(clip)],
                    target_ids=["t_0"],
                    endpoint_ids=["ep_1"],
                    sample_count=1,
                    blank_filter={"enabled": False},
                )
            )
            await asyncio.to_thread(entered_thread.wait, 5.0)
            task.cancel()
            await asyncio.sleep(0.05)
            # Worker thread is still alive so sample_dir MUST still exist!
            assert any(p.name.startswith("sample_test_") for p in config.tmp_dir.iterdir())
            release_thread.set()
            with pytest.raises(asyncio.CancelledError):
                await task

            assert file_still_existed_on_exit[0] is True
            assert list(config.tmp_dir.iterdir()) == []
        finally:
            await engine.shutdown()
    finally:
        db.close()


@pytest.mark.asyncio
async def test_issue55_54_43_engine_cross_contract_wiring(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, db = _prepare_db(tmp_path)
    try:
        # 1. Verify #55: limiter_pool.set_limit called directly with version even when
        #    snapshot().max_concurrency != 0.
        set_limit_calls: list[tuple[str, int, int | None]] = []

        class _VersionedLimiter(EndpointLimiterPool):
            def set_limit(
                self, endpoint_id: str, max_concurrency: int, *, version: int | None = None
            ) -> None:
                set_limit_calls.append((endpoint_id, max_concurrency, version))
                super().set_limit(endpoint_id, max_concurrency)

        limiter = _VersionedLimiter()
        # Pre-populate limiter with stale non-zero limit so snapshot().max_concurrency != 0
        limiter.set_limit("ep_1", 8, version=1)
        set_limit_calls.clear()

        with db.write_tx() as conn:
            ep = _seed_endpoint(conn, "ep_1", max_concurrency=3, config_version=4)
            t1 = _seed_target(conn, "t_1", "车辆")
        _seed_task_with_frames(
            config,
            db,
            task_id="task_w55",
            status="QUEUED",
            run_epoch=0,
            endpoints=[ep],
            targets=[t1],
            batch_status="PENDING",
        )

        # 2. Verify #43: answered_targets passed into evaluate_detection_batch
        seen_answered: list[Any] = []
        real_eval = engine_module.evaluate_detection_batch

        def _spy_eval(
            raw_detections: Any,
            *,
            answered_targets: Any = None,
            **kwargs: Any,
        ) -> Any:
            seen_answered.append(answered_targets)
            return real_eval(raw_detections, **kwargs)

        monkeypatch.setattr(engine_module, "evaluate_detection_batch", _spy_eval)

        async def _ok_vision(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "stop", "message": {"content": "[]"}}]},
            )

        engine = TaskEngine(
            config,
            db,
            openai_client=OpenAIVisionClient(transport=httpx.MockTransport(_ok_vision)),
            limiter_pool=limiter,
            api_key_provider=lambda _ep: None,
        )
        try:
            await engine.start_task("task_w55")
            await engine.wait_until_idle(timeout=5.0)
            assert ("ep_1", 3, 4) in set_limit_calls
            assert len(seen_answered) == 1

            # 3. Verify #54: seek_offset_ms = max(0, stream_start_ms - format_start_ms)
            video_root = tmp_path / "videos"
            video_root.mkdir()
            clip = video_root / "offset.mp4"
            clip.write_bytes(b"offset-mp4" * 16)
            with db.write_tx() as conn:
                set_setting(conn, "allowed_video_roots", [str(video_root)])

            @dataclass(frozen=True)
            class _ProbeWithFormatStart:
                stream_index: int = 0
                stream_start_ms: int = 5200
                format_start_ms: int = 5000
                duration_ms: int = 2000
                raw_width: int = 160
                raw_height: int = 120
                fps: float = 10.0
                rotation_deg: int = 0

            seen_offsets: list[int] = []

            async def _probe_off(*_a: Any, **_kw: Any) -> Any:
                return _ProbeWithFormatStart()

            async def _extract_off(
                *, tmp_jpg_path: Path, seek_offset_ms: int = 0, **_kw: Any
            ) -> ExtractedFrame:
                seen_offsets.append(seek_offset_ms)
                _write_jpeg(tmp_jpg_path, 160, 120)
                return ExtractedFrame(
                    tmp_path=tmp_jpg_path, width=160, height=120, actual_pts_ms=0
                )

            monkeypatch.setattr(engine_module, "probe_video", _probe_off)
            monkeypatch.setattr(engine_module, "extract_frame_to_tmp", _extract_off)

            await engine.run_sample_test(
                video_paths=[str(clip)],
                target_ids=["t_1"],
                endpoint_ids=["ep_1"],
                sample_count=1,
                blank_filter={"enabled": False},
            )
            assert seen_offsets == [200]
        finally:
            await engine.shutdown()
    finally:
        db.close()
