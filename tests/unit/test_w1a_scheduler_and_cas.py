"""Unit tests for C-01, C-02, C-03, C-04, C-05, C-07, C-09, C-10, C-12 scheduler & DB contracts."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
from PIL import Image

from frame_labeler.config import Config, utc_now
from frame_labeler.db.connection import Database
from frame_labeler.db.migrations import migrate
from frame_labeler.db.repositories import (
    aggregate_frame_judgments,
    build_task_labels_csv_rows,
    recompute_frame_aggregates,
)
from frame_labeler.inference.guardrails import EvaluatedDetection, ViewJudgment
from frame_labeler.inference.openai_client import OpenAIVisionClient
from frame_labeler.scheduler.batching import (
    EndpointConfigError,
    build_batch_plan,
    build_task_snapshot,
    estimate_task_requests,
    validate_task_endpoints,
)
from frame_labeler.scheduler.dispatcher import BatchDispatcher
from frame_labeler.scheduler.engine import TaskEngine
from frame_labeler.scheduler.state_machine import TaskConflictError, TaskStateMachine


def _seed_endpoint(
    conn,
    endpoint_id: str,
    *,
    mode: str = "DETECTION",
    model: str = "demo-vl",
    parser_profile: str = "json_bbox",
    max_image_edge: int = 0,
) -> dict:
    now = utc_now()
    conn.execute(
        """
        INSERT INTO endpoints (
            endpoint_id, name, base_url, model, mode, parser_profile,
            max_concurrency, timeout_sec, max_image_edge, config_version,
            enabled, archived, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, 4, 30, ?, 1, 1, 0, ?, ?)
        """,
        (
            endpoint_id,
            f"node-{endpoint_id}",
            f"http://{endpoint_id}.local/v1",
            model,
            mode,
            parser_profile,
            max_image_edge,
            now,
            now,
        ),
    )
    return dict(
        conn.execute("SELECT * FROM endpoints WHERE endpoint_id = ?", (endpoint_id,)).fetchone()
    )


def _seed_target(conn, target_id: str, name: str, group_name: str = "默认分组") -> dict:
    now = utc_now()
    conn.execute(
        """
        INSERT INTO targets (target_id, name, group_name, description, archived,
                             created_at, updated_at)
        VALUES (?, ?, ?, '', 0, ?, ?)
        """,
        (target_id, name, group_name, now, now),
    )
    return dict(
        conn.execute("SELECT * FROM targets WHERE target_id = ?", (target_id,)).fetchone()
    )


def _seed_running_task_with_frame_and_batches(
    db: Database,
    *,
    tile_mode: str = "FULL",
    endpoint_ids: tuple[str, ...] = ("ep_a", "ep_b"),
    target_specs: tuple[tuple[str, str, str], ...] = (("t1", "A", "g1"), ("t2", "B", "g1")),
    batch_size: int = 8,
) -> tuple[str, int, dict]:
    now = utc_now()
    with db.write_tx() as conn:
        endpoints = [_seed_endpoint(conn, eid) for eid in endpoint_ids]
        targets = [_seed_target(conn, tid, name, grp) for tid, name, grp in target_specs]
        snapshot = build_task_snapshot(
            mode="DETECTION",
            frame_interval_sec=2.0,
            tile_mode=tile_mode,
            tile_overlap=0.15,
            batch_size=batch_size,
            endpoints=endpoints,
            targets=targets,
            blank_filter={},
            dedup={},
            guardrails={
                "min_box_px": 8,
                "max_box_coverage": 0.95,
                "full_tile_coverage": 0.95,
                "nms_iou": 0.50,
            },
            max_retries=2,
            endpoint_cooldown_sec=60,
        )
        task_id = "task_cas"
        conn.execute(
            """
            INSERT INTO tasks (task_id, name, status, run_epoch, snapshot_json, endpoint_ids_json,
                               created_at, updated_at)
            VALUES (?, 'CAS Task', 'RUNNING', 1, ?, ?, ?, ?)
            """,
            (
                task_id,
                json.dumps(snapshot, ensure_ascii=False),
                json.dumps(list(endpoint_ids)),
                now,
                now,
            ),
        )
        conn.execute(
            """
            INSERT INTO videos (video_id, task_id, sort_order, source_path, status,
                                created_at, updated_at)
            VALUES ('v1', ?, 0, '/fake.mp4', 'DONE', ?, ?)
            """,
            (task_id, now, now),
        )
        frame_id = conn.execute(
            """
            INSERT INTO frames (task_id, video_id, frame_index_in_video, file_name,
                                target_t_ms, width, height, preprocess_status,
                                created_at, updated_at)
            VALUES (?, 'v1', 0, 'abcdef12_1_t1000.jpg', 1000, 800, 600, 'RETAINED', ?, ?)
            """,
            (task_id, now, now),
        ).lastrowid
        num_tiles = {"FULL": 1, "GRID_2X2": 4, "GRID_3X3": 9}[tile_mode]
        for tile_idx in range(num_tiles):
            for entry in snapshot["batch_plan"]:
                conn.execute(
                    """
                    INSERT INTO frame_batches (
                        task_id, frame_id, tile_index, batch_index, target_ids_json,
                        result_revision, is_active, lease_version, status,
                        retry_count, reclaim_count, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, 1, 1, 0, 'PENDING', 0, 0, ?, ?)
                    """,
                    (
                        task_id,
                        frame_id,
                        tile_idx,
                        entry["batch_index"],
                        json.dumps(entry["target_ids"]),
                        now,
                        now,
                    ),
                )
    return task_id, int(frame_id), snapshot


def test_c01_c02_c03_all_path_cas_and_reclaim_budget_separation(tmp_path: Path) -> None:
    db = Database(tmp_path / "db.sqlite")
    try:
        migrate(db)
        task_id, frame_id, snapshot = _seed_running_task_with_frame_and_batches(db)
        clock = [100.0]
        dispatcher = BatchDispatcher(db, default_cooldown_sec=60.0, monotonic_fn=lambda: clock[0])
        ep_a, ep_b = snapshot["endpoints"]

        # Node A acquires batch #1 -> lv=1, aid=A1.
        lease_a = dispatcher.acquire_lease(
            task_id=task_id, expected_run_epoch=1, endpoint_snapshot=ep_a
        )
        assert lease_a is not None
        assert lease_a.lease_version == 1

        # C-03: Node A suffers connection error -> reclaimed with lv=2, reclaim_count=1, retry=0.
        reclaim_res = dispatcher.handle_endpoint_fault(
            lease_a, error_code="CONNECTION_ERROR", error_message="connection refused"
        )
        assert reclaim_res.applied is True
        assert reclaim_res.triggered_cooldown is True
        assert dispatcher.is_endpoint_in_cooldown("ep_a")

        with db.read_snapshot() as conn:
            row = conn.execute(
                """
                SELECT status, lease_version, attempt_id, endpoint_id, leased_at,
                       reclaim_count, retry_count
                FROM frame_batches WHERE batch_id = ?
                """,
                (lease_a.batch_id,),
            ).fetchone()
            assert tuple(row) == ("PENDING", 2, None, None, None, 1, 0)

        # Reset node A health to a NEW health_epoch so we can prove C-02 never pollutes it.
        dispatcher.reset_endpoint_health(["ep_a"])
        ep_a_epoch_after_reset = dispatcher.get_health_state("ep_a").health_epoch
        assert ep_a_epoch_after_reset > lease_a.health_epoch

        # Node B acquires batch #1 -> lv=3, aid=B1.
        lease_b = dispatcher.acquire_lease(
            task_id=task_id, expected_run_epoch=1, endpoint_snapshot=ep_b
        )
        assert lease_b is not None
        assert lease_b.batch_id == lease_a.batch_id
        assert lease_b.lease_version == 3
        assert lease_b.attempt_id != lease_a.attempt_id

        # C-01: Delayed success from stale A1 must be discarded completely (rowcount == 0).
        stale_ok = dispatcher.commit_success(
            lease_a,
            actual_model="demo-vl",
            actual_parser_profile="json_bbox",
            latency_ms=50,
            prompt_tokens=10,
            completion_tokens=5,
            raw_response_excerpt="stale",
            detections=[
                EvaluatedDetection("t1", 10.0, 10.0, 50.0, 50.0, 0.9, False, None),
            ],
            judgments=[
                ViewJudgment("t1", "POSITIVE", None),
                ViewJudgment("t2", "NEGATIVE", None),
            ],
        )
        assert stale_ok is False

        # C-02: Delayed failure, delayed timeout reclaim, AND delayed HTTP 429 from A1 must ALL
        # be discarded (rowcount == 0) with zero DB writes and zero health_epoch pollution!
        stale_fail = dispatcher.commit_failure_or_retry(
            lease_a, error_code="PARSE_ERROR", error_message="stale parse", max_retries=2
        )
        stale_timeout = dispatcher.reclaim_single_attempt_timeout(lease_a, max_retries=2)
        stale_429 = dispatcher.handle_endpoint_fault(
            lease_a, error_code="HTTP_429", error_message="stale 429"
        )
        assert stale_fail.applied is False
        assert stale_timeout.applied is False
        assert stale_429.applied is False

        # B1 must STILL be RUNNING with retry_count == 0, zero detections/judgments written,
        # and neither ep_a (new health_epoch) nor ep_b polluted!
        assert not dispatcher.is_endpoint_in_cooldown("ep_a")
        assert not dispatcher.is_endpoint_in_cooldown("ep_b")
        assert dispatcher.get_health_state("ep_a").consecutive_failures == 0
        with db.read_snapshot() as conn:
            b_row = conn.execute(
                """
                SELECT status, lease_version, attempt_id, endpoint_id, retry_count, reclaim_count
                FROM frame_batches WHERE batch_id = ?
                """,
                (lease_b.batch_id,),
            ).fetchone()
            assert tuple(b_row) == ("RUNNING", 3, lease_b.attempt_id, "ep_b", 0, 1)
            assert conn.execute("SELECT COUNT(*) FROM detections").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM target_view_judgments").fetchone()[0] == 0

        # Finally B1 commits cleanly -> exact single detection & judgments written!
        ok_b = dispatcher.commit_success(
            lease_b,
            actual_model="demo-vl",
            actual_parser_profile="json_bbox",
            latency_ms=42,
            prompt_tokens=100,
            completion_tokens=15,
            raw_response_excerpt="ok",
            detections=[
                EvaluatedDetection("t1", 100.0, 120.0, 80.0, 90.0, 0.95, False, None),
            ],
            judgments=[
                ViewJudgment("t1", "POSITIVE", None),
                ViewJudgment("t2", "NEGATIVE", None),
            ],
        )
        assert ok_b is True
        with db.read_snapshot() as conn:
            dets = conn.execute("SELECT x, y, w, h, endpoint_id FROM detections").fetchall()
            assert [tuple(r) for r in dets] == [(100.0, 120.0, 80.0, 90.0, "ep_b")]
            frame_row = conn.execute(
                "SELECT inference_status, hit_target_count, has_partial_coverage "
                "FROM frames WHERE frame_id = ?",
                (frame_id,),
            ).fetchone()
            assert tuple(frame_row) == ("COMPLETE", 1, 0)
    finally:
        db.close()


def test_c04_concurrent_single_active_task_mutex(tmp_path: Path) -> None:
    config = Config(data_dir=tmp_path)
    config.prepare_directories()
    db = Database(config.database_path)
    try:
        migrate(db)
        sm = TaskStateMachine(config, db)
        now = utc_now()
        with db.write_tx() as conn:
            for tid, status in (("task_a", "QUEUED"), ("task_b", "PAUSED")):
                conn.execute(
                    """
                    INSERT INTO tasks (task_id, name, status, run_epoch, snapshot_json,
                                       endpoint_ids_json, created_at, updated_at)
                    VALUES (?, ?, ?, 1, '{}', '[]', ?, ?)
                    """,
                    (tid, tid, status, now, now),
                )
                conn.execute(
                    """
                    INSERT INTO videos (video_id, task_id, sort_order, source_path, status,
                                        created_at, updated_at)
                    VALUES (?, ?, 0, '/v.mp4', 'DONE', ?, ?)
                    """,
                    (f"vid_{tid}", tid, now, now),
                )

        def _invoke(arg: tuple[str, str]) -> str:
            task_id, action = arg
            try:
                summary, _ = sm.start_or_resume_task(task_id, action=action)
                return f"OK:{summary['task_id']}:{summary['run_epoch']}"
            except TaskConflictError:
                return f"CONFLICT:{task_id}"

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(_invoke, [("task_a", "start"), ("task_b", "resume")]))

        oks = [o for o in outcomes if o.startswith("OK:")]
        conflicts = [o for o in outcomes if o.startswith("CONFLICT:")]
        assert len(oks) == 1
        assert len(conflicts) == 1
        assert oks[0].endswith(":2")

        with db.read_snapshot() as conn:
            active_rows = conn.execute(
                "SELECT task_id, status, run_epoch FROM tasks "
                "WHERE status IN ('PREPROCESSING', 'RUNNING')"
            ).fetchall()
            assert len(active_rows) == 1
            assert active_rows[0]["run_epoch"] == 2
    finally:
        db.close()


def test_c09_terminal_failure_writes_unjudged_never_negative(tmp_path: Path) -> None:
    db = Database(tmp_path / "db.sqlite")
    try:
        migrate(db)
        task_id, frame_id, snapshot = _seed_running_task_with_frame_and_batches(db)
        dispatcher = BatchDispatcher(db)
        ep_a = snapshot["endpoints"][0]

        for attempt_num in range(3):
            lease = dispatcher.acquire_lease(
                task_id=task_id, expected_run_epoch=1, endpoint_snapshot=ep_a
            )
            assert lease is not None
            res = dispatcher.commit_failure_or_retry(
                lease,
                error_code="TRUNCATED",
                error_message="finish_reason=length",
                max_retries=2,
                record_endpoint_failure=False,
            )
            assert res.applied is True
            assert res.new_status == ("PENDING" if attempt_num < 2 else "FAILED")

        with db.read_snapshot() as conn:
            rows = conn.execute(
                "SELECT target_id, status, reason FROM target_view_judgments "
                "ORDER BY target_id"
            ).fetchall()
            assert [tuple(r) for r in rows] == [
                ("t1", "UNJUDGED", "TRUNCATED"),
                ("t2", "UNJUDGED", "TRUNCATED"),
            ]
            _, csv_rows = build_task_labels_csv_rows(conn, task_id)
            assert csv_rows == [
                {
                    "file_name": "abcdef12_1_t1000.jpg",
                    "video_id": "v1",
                    "partial_coverage": "1",
                    "A": "",
                    "B": "",
                }
            ]
            frame_status = conn.execute(
                "SELECT inference_status, has_partial_coverage, hit_target_count "
                "FROM frames WHERE frame_id = ?",
                (frame_id,),
            ).fetchone()
            assert tuple(frame_status) == ("PARTIAL_FAILED", 1, 0)
    finally:
        db.close()


def test_c07_active_set_nms_ghost_suppression_recovery(tmp_path: Path) -> None:
    db = Database(tmp_path / "db.sqlite")
    try:
        migrate(db)
        task_id, frame_id, snapshot = _seed_running_task_with_frame_and_batches(
            db, tile_mode="GRID_2X2", target_specs=(("t1", "A", "g1"),)
        )
        dispatcher = BatchDispatcher(db)
        ep_a = snapshot["endpoints"][0]

        # Lease and commit tile 0 (larger box, wins NMS) and tile 1 (smaller overlapping box).
        lease_t0 = dispatcher.acquire_lease(
            task_id=task_id, expected_run_epoch=1, endpoint_snapshot=ep_a
        )
        assert lease_t0 is not None and lease_t0.tile_index == 0
        dispatcher.commit_success(
            lease_t0,
            actual_model="demo-vl",
            actual_parser_profile="json_bbox",
            latency_ms=10,
            prompt_tokens=10,
            completion_tokens=5,
            raw_response_excerpt="t0",
            detections=[EvaluatedDetection("t1", 100.0, 100.0, 100.0, 100.0, None, False, None)],
            judgments=[ViewJudgment("t1", "POSITIVE", None)],
        )

        lease_t1 = dispatcher.acquire_lease(
            task_id=task_id, expected_run_epoch=1, endpoint_snapshot=ep_a
        )
        assert lease_t1 is not None and lease_t1.tile_index == 1
        dispatcher.commit_success(
            lease_t1,
            actual_model="demo-vl",
            actual_parser_profile="json_bbox",
            latency_ms=10,
            prompt_tokens=10,
            completion_tokens=5,
            raw_response_excerpt="t1",
            detections=[EvaluatedDetection("t1", 102.0, 102.0, 96.0, 96.0, None, True, None)],
            judgments=[ViewJudgment("t1", "POSITIVE", None)],
        )

        with db.read_snapshot() as conn:
            dets = conn.execute(
                "SELECT detection_id, tile_index, suppressed_by FROM detections "
                "ORDER BY tile_index"
            ).fetchall()
            det0_id = dets[0]["detection_id"]
            assert dets[0]["suppressed_by"] is None
            assert dets[1]["suppressed_by"] == det0_id

        # Now supersede tile 0 batch (is_active=0, preserving original status='SUCCEEDED')
        # and create a replacement tile 0 batch that terminally FAILS -> NMS recompute MUST
        # clear det1.suppressed_by so tile 1's valid box recovers!
        now = utc_now()
        with db.write_tx() as conn:
            conn.execute(
                "UPDATE frame_batches SET is_active = 0, superseded_at = ? WHERE batch_id = ?",
                (now, lease_t0.batch_id),
            )
            conn.execute(
                """
                INSERT INTO frame_batches (
                    task_id, frame_id, tile_index, batch_index, target_ids_json,
                    result_revision, is_active, lease_version, status,
                    retry_count, reclaim_count, created_at, updated_at
                )
                VALUES (?, ?, 0, 0, '["t1"]', 2, 1, 0, 'PENDING', 0, 0, ?, ?)
                """,
                (task_id, frame_id, now, now),
            )
            recompute_frame_aggregates(conn, frame_id, ["t1"])

        # Lease and terminally fail the new tile 0 batch.
        lease_t0_v2 = dispatcher.acquire_lease(
            task_id=task_id, expected_run_epoch=1, endpoint_snapshot=ep_a
        )
        assert lease_t0_v2 is not None and lease_t0_v2.tile_index == 0
        res = dispatcher.commit_failure_or_retry(
            lease_t0_v2,
            error_code="HTTP_5XX",
            error_message="server error",
            max_retries=0,
            record_endpoint_failure=False,
        )
        assert res.applied is True and res.new_status == "FAILED"

        with db.read_snapshot() as conn:
            det1 = conn.execute(
                "SELECT suppressed_by FROM detections WHERE tile_index = 1"
            ).fetchone()
            assert det1["suppressed_by"] is None
            old_b = conn.execute(
                "SELECT status, is_active FROM frame_batches WHERE batch_id = ?",
                (lease_t0.batch_id,),
            ).fetchone()
            assert tuple(old_b) == ("SUCCEEDED", 0)
    finally:
        db.close()


def test_c10_complete_planned_grid_aggregation_and_inactive_exclusion(tmp_path: Path) -> None:
    db = Database(tmp_path / "db.sqlite")
    try:
        migrate(db)
        task_id, frame_id, snapshot = _seed_running_task_with_frame_and_batches(
            db,
            tile_mode="GRID_2X2",
            target_specs=(
                ("t1", "Case1_3Neg_1Missing", "g1"),
                ("t2", "Case2_1Pos_1Unj_2Neg", "g1"),
            ),
        )
        dispatcher = BatchDispatcher(db)
        ep_a = snapshot["endpoints"][0]

        # Seed a superseded (is_active=0) tile 3 batch with a POSITIVE judgment for t1;
        # active-batch aggregation MUST completely ignore it!
        now = utc_now()
        with db.write_tx() as conn:
            inactive_bid = conn.execute(
                """
                INSERT INTO frame_batches (
                    task_id, frame_id, tile_index, batch_index, target_ids_json,
                    result_revision, is_active, superseded_at, lease_version, status,
                    retry_count, reclaim_count, created_at, updated_at
                )
                VALUES (?, ?, 3, 0, '["t1","t2"]', 99, 0, ?, 1, 'SUCCEEDED', 0, 0, ?, ?)
                """,
                (task_id, frame_id, now, now, now),
            ).lastrowid
            conn.execute(
                """
                INSERT INTO target_view_judgments (
                    task_id, frame_id, tile_index, target_id, batch_id,
                    result_revision, status, reason, created_at
                )
                VALUES (?, ?, 3, 't1', ?, 99, 'POSITIVE', NULL, ?)
                """,
                (task_id, frame_id, inactive_bid, now),
            )

        # Commit tiles 0, 1, 2 (leaving tile 3 PENDING / missing judgment!).
        # Tile 0: t1=NEGATIVE, t2=POSITIVE
        # Tile 1: t1=NEGATIVE, t2=NEGATIVE
        # Tile 2: t1=NEGATIVE, t2=NEGATIVE
        # Tile 3: no judgment yet (missing == UNJUDGED!)
        for tile_idx in range(3):
            lease = dispatcher.acquire_lease(
                task_id=task_id, expected_run_epoch=1, endpoint_snapshot=ep_a
            )
            assert lease is not None and lease.tile_index == tile_idx
            dets = (
                [EvaluatedDetection("t2", 50.0, 50.0, 40.0, 40.0, 0.9, False, None)]
                if tile_idx == 0
                else []
            )
            judgments = [
                ViewJudgment("t1", "NEGATIVE", None),
                ViewJudgment("t2", "POSITIVE" if tile_idx == 0 else "NEGATIVE", None),
            ]
            dispatcher.commit_success(
                lease,
                actual_model="demo-vl",
                actual_parser_profile="json_bbox",
                latency_ms=10,
                prompt_tokens=10,
                completion_tokens=5,
                raw_response_excerpt="ok",
                detections=dets,
                judgments=judgments,
            )

        with db.read_snapshot() as conn:
            per_target, hit_cnt, partial = aggregate_frame_judgments(conn, frame_id, snapshot)
            by_tid = {item["target_id"]: item for item in per_target}

            # Case 1: 3 NEGATIVE + 1 missing view -> UNJUDGED ("")!
            assert by_tid["t1"]["status"] == "UNJUDGED"
            assert by_tid["t1"]["csv_value"] == ""
            assert by_tid["t1"]["partial_coverage"] is True

            # Case 2: 1 POSITIVE + 2 NEGATIVE + 1 missing view -> PRESENT ("1"), partial_coverage=1!
            assert by_tid["t2"]["status"] == "PRESENT"
            assert by_tid["t2"]["csv_value"] == "1"
            assert by_tid["t2"]["partial_coverage"] is True
            assert hit_cnt == 1
            assert partial == 1

        # Now commit tile 3 as both NEGATIVE -> t1 becomes ABSENT (0) and partial_coverage == 0!
        lease3 = dispatcher.acquire_lease(
            task_id=task_id, expected_run_epoch=1, endpoint_snapshot=ep_a
        )
        assert lease3 is not None and lease3.tile_index == 3
        dispatcher.commit_success(
            lease3,
            actual_model="demo-vl",
            actual_parser_profile="json_bbox",
            latency_ms=10,
            prompt_tokens=10,
            completion_tokens=5,
            raw_response_excerpt="ok",
            detections=[],
            judgments=[
                ViewJudgment("t1", "NEGATIVE", None),
                ViewJudgment("t2", "NEGATIVE", None),
            ],
        )

        with db.read_snapshot() as conn:
            per_target, hit_cnt, partial = aggregate_frame_judgments(conn, frame_id, snapshot)
            by_tid = {item["target_id"]: item for item in per_target}
            assert by_tid["t1"]["status"] == "ABSENT"
            assert by_tid["t1"]["csv_value"] == "0"
            assert by_tid["t2"]["status"] == "PRESENT"
            assert by_tid["t2"]["csv_value"] == "1"
            assert hit_cnt == 1
            assert partial == 0
    finally:
        db.close()


def test_c12_exact_per_group_batching_and_cross_mode_rejection() -> None:
    # 200 targets in 40 groups of 5 each, batch_size=10, GRID_3X3 (9 views).
    targets = [
        {
            "target_id": f"t_{g:02d}_{i:02d}",
            "name": f"目标_{g:02d}_{i:02d}",
            "group_name": f"分组_{g:02d}",
        }
        for g in range(40)
        for i in range(5)
    ]
    plan = build_batch_plan(targets, batch_size=10)
    assert len(plan) == 40
    assert all(len(entry["target_ids"]) == 5 for entry in plan)

    est = estimate_task_requests(
        video_durations_ms=[2000],
        frame_interval_sec=2.0,
        tile_mode="GRID_3X3",
        targets=targets,
        batch_size=10,
    )
    assert est["estimated_raw_frames"] == 1
    assert est["views_per_frame"] == 9
    assert est["batches_per_view"] == 40
    assert est["requests_per_frame"] == 360
    assert est["estimated_requests"] == 360

    # Cross-mode mixing (DETECTION + CLASSIFICATION) MUST be rejected even with allow_mixed=True.
    det_ep = {
        "endpoint_id": "e1",
        "name": "det",
        "mode": "DETECTION",
        "model": "m1",
        "parser_profile": "json_bbox",
        "max_image_edge": 0,
        "enabled": 1,
        "archived": 0,
    }
    cls_ep = {
        "endpoint_id": "e2",
        "name": "cls",
        "mode": "CLASSIFICATION",
        "model": "m1",
        "parser_profile": "json_cls",
        "max_image_edge": 0,
        "enabled": 1,
        "archived": 0,
    }
    with pytest.raises(EndpointConfigError):
        validate_task_endpoints([det_ep, cls_ep], allow_mixed_endpoints=False)
    with pytest.raises(EndpointConfigError):
        validate_task_endpoints([det_ep, cls_ep], allow_mixed_endpoints=True)

    # Same-mode different model rejected by default, allowed with warning when explicit.
    det_ep2 = {**det_ep, "endpoint_id": "e3", "name": "det2", "model": "m2"}
    with pytest.raises(EndpointConfigError):
        validate_task_endpoints([det_ep, det_ep2], allow_mixed_endpoints=False)
    mode, warnings = validate_task_endpoints([det_ep, det_ep2], allow_mixed_endpoints=True)
    assert mode == "DETECTION"
    assert len(warnings) == 1


def test_c03_pause_reclaim_does_not_increment_retry_count(tmp_path: Path) -> None:
    config = Config(data_dir=tmp_path)
    config.prepare_directories()
    db = Database(config.database_path)
    try:
        migrate(db)
        task_id, _, snapshot = _seed_running_task_with_frame_and_batches(db)
        dispatcher = BatchDispatcher(db)
        sm = TaskStateMachine(config, db)
        lease = dispatcher.acquire_lease(
            task_id=task_id, expected_run_epoch=1, endpoint_snapshot=snapshot["endpoints"][0]
        )
        assert lease is not None and lease.lease_version == 1

        paused = sm.pause_task(task_id, reason="USER_PAUSED")
        assert paused["status"] == "PAUSED"
        assert paused["run_epoch"] == 2
        with db.read_snapshot() as conn:
            row = conn.execute(
                """
                SELECT status, lease_version, attempt_id, endpoint_id, leased_at,
                       reclaim_count, retry_count
                FROM frame_batches WHERE batch_id = ?
                """,
                (lease.batch_id,),
            ).fetchone()
            assert tuple(row) == ("PENDING", 2, None, None, None, 1, 0)
    finally:
        db.close()


@pytest.mark.asyncio
async def test_c05_all_endpoints_unavailable_pause_and_manual_resume(tmp_path: Path) -> None:
    config = Config(data_dir=tmp_path)
    config.prepare_directories()
    db = Database(config.database_path)
    try:
        migrate(db)
        task_id, _, snapshot = _seed_running_task_with_frame_and_batches(
            db, endpoint_ids=("ep_a", "ep_b")
        )
        # Put task in PAUSED initially so engine.resume_task starts the runner cleanly,
        # and create the physical frame JPEG on disk so inference runs directly.
        with db.write_tx() as conn:
            conn.execute("UPDATE tasks SET status = 'PAUSED' WHERE task_id = ?", (task_id,))
        frame_dir = config.frames_dir / task_id
        frame_dir.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (800, 600), "gray").save(frame_dir / "abcdef12_1_t1000.jpg")

        endpoints_broken = True

        async def handler(request: httpx.Request) -> httpx.Response:
            if endpoints_broken:
                raise httpx.ConnectError("node down", request=request)
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "stop", "message": {"content": "[]"}}]},
            )

        client = OpenAIVisionClient(transport=httpx.MockTransport(handler))
        dispatcher = BatchDispatcher(db, default_cooldown_sec=120.0)
        engine = TaskEngine(config, db, openai_client=client, dispatcher=dispatcher)
        try:
            # First run: both ep_a and ep_b fail -> task MUST pause with ALL_ENDPOINTS_UNAVAILABLE.
            await engine.resume_task(task_id)
            await engine.wait_until_idle(timeout=10.0)

            with db.read_snapshot() as conn:
                row = conn.execute(
                    "SELECT status, pause_reason, run_epoch FROM tasks WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                assert row["status"] == "PAUSED"
                assert row["pause_reason"] == "ALL_ENDPOINTS_UNAVAILABLE"
                paused_run_epoch = int(row["run_epoch"])
                # Reclaims from endpoint disconnect must NOT increment retry_count.
                retry_cnt = conn.execute(
                    "SELECT SUM(retry_count) FROM frame_batches WHERE task_id = ?",
                    (task_id,),
                ).fetchone()[0]
                assert retry_cnt == 0

            assert dispatcher.is_endpoint_in_cooldown("ep_a")
            assert dispatcher.is_endpoint_in_cooldown("ep_b")
            ep_a_epoch_before = dispatcher.get_health_state("ep_a").health_epoch
            ep_b_epoch_before = dispatcher.get_health_state("ep_b").health_epoch

            # Operator fixes endpoints and clicks resume -> clears cooldowns, advances health_epoch
            # and run_epoch, and completes the task!
            endpoints_broken = False
            resumed = await engine.resume_task(task_id)
            assert int(resumed["run_epoch"]) == paused_run_epoch + 1
            assert not dispatcher.is_endpoint_in_cooldown("ep_a")
            assert not dispatcher.is_endpoint_in_cooldown("ep_b")
            assert dispatcher.get_health_state("ep_a").health_epoch == ep_a_epoch_before + 1
            assert dispatcher.get_health_state("ep_b").health_epoch == ep_b_epoch_before + 1

            await engine.wait_until_idle(timeout=10.0)
            with db.read_snapshot() as conn:
                final_status = conn.execute(
                    "SELECT status FROM tasks WHERE task_id = ?", (task_id,)
                ).fetchone()["status"]
                assert final_status == "COMPLETED"
        finally:
            await engine.shutdown()
            await client.aclose()
    finally:
        db.close()


def test_half_open_probe_non_endpoint_failure_stale_rollback_and_recovery(tmp_path: Path) -> None:
    db = Database(tmp_path / "db.sqlite")
    try:
        migrate(db)
        task_id, _, snapshot = _seed_running_task_with_frame_and_batches(
            db, tile_mode="GRID_2X2", endpoint_ids=("ep_a",)
        )
        clock = [100.0]
        dispatcher = BatchDispatcher(db, default_cooldown_sec=30.0, monotonic_fn=lambda: clock[0])
        ep_a = snapshot["endpoints"][0]

        # Enter cooldown at t=100 -> cooldown_until=130.
        lease0 = dispatcher.acquire_lease(
            task_id=task_id, expected_run_epoch=1, endpoint_snapshot=ep_a
        )
        assert lease0 is not None
        dispatcher.handle_endpoint_fault(
            lease0, error_code="CONNECTION_ERROR", error_message="down"
        )
        assert dispatcher.is_endpoint_in_cooldown("ep_a")

        # Advance past cooldown -> admit exactly 1 half-open probe, block concurrent 2nd acquire.
        clock[0] = 135.0
        probe1 = dispatcher.acquire_lease(
            task_id=task_id, expected_run_epoch=1, endpoint_snapshot=ep_a
        )
        assert probe1 is not None and probe1.is_half_open_probe is True
        assert (
            dispatcher.acquire_lease(
                task_id=task_id, expected_run_epoch=1, endpoint_snapshot=ep_a
            )
            is None
        )

        # Case A: Half-open probe fails with record_endpoint_failure=False (e.g. PARSE_ERROR).
        # MUST re-enter cooldown and clear half_open_in_flight (never wedge forever!).
        res1 = dispatcher.commit_failure_or_retry(
            probe1,
            error_code="PARSE_ERROR",
            error_message="bad json",
            max_retries=2,
            record_endpoint_failure=False,
        )
        assert res1.applied is True
        assert res1.triggered_cooldown is True
        assert dispatcher.is_endpoint_in_cooldown("ep_a")
        assert dispatcher.get_health_state("ep_a").half_open_in_flight is False

        # Case B: Cooldown expires again -> half-open probe suffers stale rollback (applied=False).
        # MUST clear half_open_in_flight so the endpoint is NOT wedged!
        clock[0] = 170.0
        probe2 = dispatcher.acquire_lease(
            task_id=task_id, expected_run_epoch=1, endpoint_snapshot=ep_a
        )
        assert probe2 is not None and probe2.is_half_open_probe is True
        # Reclaim in DB externally so probe2 becomes stale.
        dispatcher.reclaim_endpoint_batches(task_id, "ep_a", enter_cooldown=False)
        stale_fail = dispatcher.commit_failure_or_retry(
            probe2,
            error_code="PARSE_ERROR",
            error_message="late",
            max_retries=2,
            record_endpoint_failure=False,
        )
        assert stale_fail.applied is False
        assert dispatcher.get_health_state("ep_a").half_open_in_flight is False

        # Endpoint can immediately acquire another probe and recover full concurrency on success!
        probe3 = dispatcher.acquire_lease(
            task_id=task_id, expected_run_epoch=1, endpoint_snapshot=ep_a
        )
        assert probe3 is not None and probe3.is_half_open_probe is True
        assert (
            dispatcher.commit_success(
                probe3,
                actual_model="demo-vl",
                actual_parser_profile="json_bbox",
                latency_ms=10,
                prompt_tokens=10,
                completion_tokens=2,
                raw_response_excerpt="[]",
                detections=[],
                judgments=[
                    ViewJudgment("t1", "NEGATIVE", None),
                    ViewJudgment("t2", "NEGATIVE", None),
                ],
            )
            is True
        )
        assert not dispatcher.is_endpoint_in_cooldown("ep_a")
        assert dispatcher.get_health_state("ep_a").half_open_in_flight is False

        # Full concurrency restored: can acquire 2 concurrent leases now.
        l1 = dispatcher.acquire_lease(
            task_id=task_id, expected_run_epoch=1, endpoint_snapshot=ep_a
        )
        l2 = dispatcher.acquire_lease(
            task_id=task_id, expected_run_epoch=1, endpoint_snapshot=ep_a
        )
        assert l1 is not None and l2 is not None
        assert not l1.is_half_open_probe and not l2.is_half_open_probe
    finally:
        db.close()


def test_stale_health_epoch_does_not_reclaim_new_epoch_batches_or_bump_failed_count(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "db.sqlite")
    try:
        migrate(db)
        task_id, _, snapshot = _seed_running_task_with_frame_and_batches(
            db, tile_mode="GRID_2X2", endpoint_ids=("ep_a",)
        )
        dispatcher = BatchDispatcher(db, default_cooldown_sec=60.0)
        ep_a = snapshot["endpoints"][0]

        lease_old_1 = dispatcher.acquire_lease(
            task_id=task_id, expected_run_epoch=1, endpoint_snapshot=ep_a
        )
        lease_old_2 = dispatcher.acquire_lease(
            task_id=task_id, expected_run_epoch=1, endpoint_snapshot=ep_a
        )
        assert lease_old_1 is not None and lease_old_2 is not None
        assert lease_old_1.health_epoch == 1

        # Advance ep_a to health_epoch=2 and acquire a new batch under epoch 2.
        dispatcher.reset_endpoint_health(["ep_a"])
        lease_new = dispatcher.acquire_lease(
            task_id=task_id, expected_run_epoch=1, endpoint_snapshot=ep_a
        )
        assert lease_new is not None and lease_new.health_epoch == 2

        # Old epoch=1 lease hits endpoint fault -> only lease_old_1 is returned to PENDING;
        # lease_new (epoch=2) stays RUNNING, failed_count stays 0, and ep_a is NOT cooled down!
        res = dispatcher.handle_endpoint_fault(
            lease_old_1, error_code="CONNECTION_ERROR", error_message="stale epoch fault"
        )
        assert res.applied is True
        assert res.triggered_cooldown is False
        assert res.reclaimed_other_count == 0
        assert not dispatcher.is_endpoint_in_cooldown("ep_a")
        assert dispatcher.get_health_state("ep_a").failed_count == 0

        # Old epoch=1 lease hits commit_failure_or_retry -> failed_count STILL stays 0!
        res2 = dispatcher.commit_failure_or_retry(
            lease_old_2,
            error_code="HTTP_5XX",
            error_message="stale epoch 500",
            max_retries=2,
            record_endpoint_failure=True,
        )
        assert res2.applied is True
        assert res2.triggered_cooldown is False
        assert dispatcher.get_health_state("ep_a").failed_count == 0

        with db.read_snapshot() as conn:
            new_row = conn.execute(
                "SELECT status, attempt_id FROM frame_batches WHERE batch_id = ?",
                (lease_new.batch_id,),
            ).fetchone()
            assert tuple(new_row) == ("RUNNING", lease_new.attempt_id)
    finally:
        db.close()
