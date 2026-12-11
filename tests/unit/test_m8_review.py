"""Unit and API tests for M8 Web Review Workspace (M8-01 ~ M8-04, C-14)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
from http import HTTPStatus
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from PIL import Image
from starlette.exceptions import HTTPException

from frame_labeler.api.routes.review import router as review_router
from frame_labeler.config import Config, utc_now
from frame_labeler.db.connection import Database
from frame_labeler.db.migrations import migrate
from frame_labeler.db.repositories import recompute_frame_aggregates
from frame_labeler.scheduler.state_machine import TaskStateMachine
from frame_labeler.security.csrf import CSRFMiddleware

CSRF_HEADERS = {
    "Origin": "http://testserver",
    "X-Requested-With": "frame-labeler",
}


def _build_review_test_app(tmp_path: Path) -> tuple[FastAPI, Config, Database]:
    config = Config(data_dir=tmp_path / "data")
    config.prepare_directories()
    db = Database(config.database_path)
    migrate(db)

    app = FastAPI()
    app.state.config = config
    app.state.database = db
    app.add_middleware(CSRFMiddleware)

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, error: HTTPException) -> JSONResponse:
        try:
            code = HTTPStatus(error.status_code).name
        except ValueError:
            code = "HTTP_ERROR"
        message = error.detail if isinstance(error.detail, str) else "请求失败"
        detail = None if isinstance(error.detail, str) else error.detail
        return JSONResponse(
            {"error_code": code, "message": message, "detail": detail},
            status_code=error.status_code,
            headers=error.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def request_error(request: Request, error: RequestValidationError) -> JSONResponse:
        details = [
            {key: item[key] for key in ("loc", "msg", "type")}
            for item in error.errors()
        ]
        return JSONResponse(
            {"error_code": "VALIDATION_ERROR", "message": "请求参数校验失败", "detail": details},
            status_code=422,
        )

    app.include_router(review_router)
    return app, config, db


def _write_immutable_jpeg(
    config: Config,
    task_id: str,
    file_name: str,
    size: tuple[int, int] = (640, 360),
    color: tuple[int, int, int] = (40, 120, 90),
) -> Path:
    task_dir = config.frames_dir / task_id
    task_dir.mkdir(parents=True, exist_ok=True)
    path = task_dir / file_name
    img = Image.new("RGB", size, color)
    img.save(path, format="JPEG", quality=90)
    os.chmod(path, 0o444)
    return path


def _seed_endpoint(
    conn: Any,
    endpoint_id: str,
    name: str,
    model: str = "tencent/WeVisOne-VL-4B",
    parser_profile: str = "wevisone_token",
) -> None:
    now = utc_now()
    conn.execute(
        """
        INSERT INTO endpoints (
            endpoint_id, name, base_url, model, mode, parser_profile,
            max_concurrency, timeout_sec, max_image_edge, config_version,
            enabled, archived, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, 'DETECTION', ?, 4, 60, 0, 1, 1, 0, ?, ?)
        """,
        (
            endpoint_id,
            name,
            f"http://{endpoint_id}.local/v1",
            model,
            parser_profile,
            now,
            now,
        ),
    )


def _seed_target(conn: Any, target_id: str, name: str, group_name: str = "工程机械") -> None:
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


def _seed_task(
    conn: Any,
    task_id: str,
    *,
    targets: list[dict[str, str]],
    endpoints: list[dict[str, Any]],
    tile_mode: str = "FULL",
    status: str = "COMPLETED",
) -> None:
    now = utc_now()
    batch_plan = [
        {
            "batch_index": 0,
            "group_name": "默认分组",
            "target_ids": [t["target_id"] for t in targets],
            "added_in_plan_version": 1,
        }
    ]
    snapshot = {
        "schema_version": 2,
        "plan_version": 1,
        "mode": "DETECTION",
        "frame_interval_sec": 2.0,
        "tile_mode": tile_mode,
        "tile_overlap": 0.15,
        "batch_size": 8,
        "guardrails": {
            "min_box_px": 8,
            "max_box_coverage": 0.95,
            "full_tile_coverage": 0.95,
            "nms_iou": 0.5,
        },
        "endpoints": endpoints,
        "targets": targets,
        "batch_plan": batch_plan,
    }
    conn.execute(
        """
        INSERT INTO tasks (
            task_id, name, status, run_epoch, snapshot_json, endpoint_ids_json,
            allow_mixed_endpoints, estimated_requests, created_at, updated_at
        )
        VALUES (?, ?, ?, 1, ?, ?, 0, 10, ?, ?)
        """,
        (
            task_id,
            f"Task {task_id}",
            status,
            json.dumps(snapshot, ensure_ascii=False),
            json.dumps([ep["endpoint_id"] for ep in endpoints], ensure_ascii=False),
            now,
            now,
        ),
    )


def _seed_video(
    conn: Any,
    video_id: str,
    task_id: str,
    sort_order: int,
    source_path: str,
) -> None:
    now = utc_now()
    conn.execute(
        """
        INSERT INTO videos (
            video_id, task_id, sort_order, source_path, sha256, status, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, 'DONE', ?, ?)
        """,
        (video_id, task_id, sort_order, source_path, f"sha_{video_id}", now, now),
    )


def _seed_frame(
    conn: Any,
    *,
    task_id: str,
    video_id: str,
    frame_index_in_video: int,
    file_name: str,
    target_t_ms: int = 1000,
    actual_pts_ms: int | None = 1005,
    width: int = 640,
    height: int = 360,
    preprocess_status: str = "RETAINED",
    inference_status: str = "COMPLETE",
    result_revision: int = 1,
    has_partial_coverage: int = 0,
    hit_target_count: int = 0,
    deleted_by_user: int = 0,
    deleted_at: str | None = None,
    reviewed_revision: int | None = None,
    reviewed_at: str | None = None,
) -> int:
    now = utc_now()
    cursor = conn.execute(
        """
        INSERT INTO frames (
            task_id, video_id, frame_index_in_video, file_name,
            target_t_ms, actual_pts_ms, width, height,
            preprocess_status, inference_status, result_revision,
            has_partial_coverage, hit_target_count,
            deleted_by_user, deleted_at, reviewed_revision, reviewed_at,
            created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            task_id,
            video_id,
            frame_index_in_video,
            file_name,
            target_t_ms,
            actual_pts_ms,
            width,
            height,
            preprocess_status,
            inference_status,
            result_revision,
            has_partial_coverage,
            hit_target_count,
            deleted_by_user,
            deleted_at,
            reviewed_revision,
            reviewed_at,
            now,
            now,
        ),
    )
    assert cursor.lastrowid is not None
    return int(cursor.lastrowid)


def _seed_batch(
    conn: Any,
    *,
    task_id: str,
    frame_id: int,
    tile_index: int = 0,
    batch_index: int = 0,
    target_ids: list[str],
    result_revision: int = 1,
    is_active: int = 1,
    endpoint_id: str | None = "ep_1",
    status: str = "SUCCEEDED",
    actual_model: str | None = "tencent/WeVisOne-VL-4B",
    actual_parser_profile: str | None = "wevisone_token",
    latency_ms: int | None = 120,
    raw_response_excerpt: str | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
) -> int:
    now = utc_now()
    cursor = conn.execute(
        """
        INSERT INTO frame_batches (
            task_id, frame_id, tile_index, batch_index, target_ids_json,
            result_revision, is_active, superseded_at, lease_version,
            endpoint_id, endpoint_config_ver, actual_model, actual_parser_profile,
            status, retry_count, reclaim_count, latency_ms,
            raw_response_excerpt, error_code, error_message,
            finished_at, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, 1, ?, ?, ?, 0, 0, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            task_id,
            frame_id,
            tile_index,
            batch_index,
            json.dumps(target_ids, ensure_ascii=False),
            result_revision,
            is_active,
            now if is_active == 0 else None,
            endpoint_id,
            actual_model,
            actual_parser_profile,
            status,
            latency_ms,
            raw_response_excerpt,
            error_code,
            error_message,
            now if status in ("SUCCEEDED", "FAILED") else None,
            now,
            now,
        ),
    )
    assert cursor.lastrowid is not None
    return int(cursor.lastrowid)


def _seed_judgment(
    conn: Any,
    *,
    task_id: str,
    frame_id: int,
    tile_index: int,
    target_id: str,
    batch_id: int,
    result_revision: int,
    status: str,
    reason: str | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO target_view_judgments (
            task_id, frame_id, tile_index, target_id, batch_id,
            result_revision, status, reason, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            task_id,
            frame_id,
            tile_index,
            target_id,
            batch_id,
            result_revision,
            status,
            reason,
            utc_now(),
        ),
    )


def _seed_detection(
    conn: Any,
    *,
    task_id: str,
    frame_id: int,
    tile_index: int,
    batch_id: int,
    result_revision: int,
    target_id: str,
    x: float,
    y: float,
    w: float,
    h: float,
    confidence: float | None = 0.9,
    filtered_reason: str | None = None,
    suppressed_by: int | None = None,
    endpoint_id: str | None = "ep_1",
) -> int:
    cursor = conn.execute(
        """
        INSERT INTO detections (
            task_id, frame_id, tile_index, batch_id, result_revision,
            target_id, x, y, w, h, confidence, touches_tile_edge,
            filtered_reason, suppressed_by, endpoint_id, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
        """,
        (
            task_id,
            frame_id,
            tile_index,
            batch_id,
            result_revision,
            target_id,
            x,
            y,
            w,
            h,
            confidence,
            filtered_reason,
            suppressed_by,
            endpoint_id,
            utc_now(),
        ),
    )
    assert cursor.lastrowid is not None
    return int(cursor.lastrowid)


@pytest.mark.asyncio
async def test_c14_mark_reviewed_optimistic_lock_and_rerun_preserves_deleted(
    tmp_path: Path,
) -> None:
    """C-14 / M8-04: stale expected_revision -> 409; fresh -> 200; rerun keeps deleted_by_user."""
    app, config, db = _build_review_test_app(tmp_path)
    try:
        task_id = "task_c14"
        targets = [{"target_id": "t_exc", "name": "挖掘机", "group_name": "工程机械"}]
        endpoints = [
            {
                "endpoint_id": "ep_1",
                "name": "Node-1",
                "base_url": "http://ep_1.local/v1",
                "model": "tencent/WeVisOne-VL-4B",
                "mode": "DETECTION",
                "parser_profile": "wevisone_token",
                "max_image_edge": 0,
                "config_version": 1,
            }
        ]
        with db.write_tx() as conn:
            _seed_endpoint(conn, "ep_1", "Node-1")
            _seed_target(conn, "t_exc", "挖掘机")
            _seed_task(conn, task_id, targets=targets, endpoints=endpoints, status="COMPLETED")
            _seed_video(conn, "vid_1", task_id, 0, "/videos/flight1.mp4")
            fid = _seed_frame(
                conn,
                task_id=task_id,
                video_id="vid_1",
                frame_index_in_video=0,
                file_name="abcd1234_1_t1000.jpg",
                result_revision=4,
                reviewed_revision=2,
                reviewed_at="2026-01-01T00:00:00.000000Z",
                deleted_by_user=1,
                deleted_at="2026-01-01T00:01:00.000000Z",
                hit_target_count=1,
            )
            bid = _seed_batch(
                conn,
                task_id=task_id,
                frame_id=fid,
                target_ids=["t_exc"],
                result_revision=4,
                is_active=1,
                endpoint_id="ep_1",
                status="SUCCEEDED",
            )
            _seed_judgment(
                conn,
                task_id=task_id,
                frame_id=fid,
                tile_index=0,
                target_id="t_exc",
                batch_id=bid,
                result_revision=4,
                status="POSITIVE",
            )
            _seed_detection(
                conn,
                task_id=task_id,
                frame_id=fid,
                tile_index=0,
                batch_id=bid,
                result_revision=4,
                target_id="t_exc",
                x=10,
                y=20,
                w=80,
                h=60,
            )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Missing / non-int expected_revision -> 422
            for bad_body in (
                {},
                {"expected_revision": None},
                {"expected_revision": "4"},
                {"expected_revision": 4.5},
                {"expected_revision": True},
                {"expected_revision": 0},
                {"expected_revision": -1},
            ):
                bad_resp = await client.post(
                    f"/api/tasks/{task_id}/frames/{fid}/mark-reviewed",
                    headers=CSRF_HEADERS,
                    json=bad_body,
                )
                assert bad_resp.status_code == 422, f"Expected 422 for {bad_body}"

            # CSRF missing -> 403
            no_csrf = await client.post(
                f"/api/tasks/{task_id}/frames/{fid}/mark-reviewed",
                json={"expected_revision": 4},
            )
            assert no_csrf.status_code == 403

            # Stale client submits expected_revision=3 while DB is at v4 -> 409 CONFLICT
            stale = await client.post(
                f"/api/tasks/{task_id}/frames/{fid}/mark-reviewed",
                headers=CSRF_HEADERS,
                json={"expected_revision": 3},
            )
            assert stale.status_code == 409
            stale_body = stale.json()
            assert stale_body["error_code"] == "CONFLICT"
            assert "刷新" in stale_body["message"]
            assert stale_body["detail"]["expected_revision"] == 3
            assert stale_body["detail"]["current_revision"] == 4

            # DB reviewed_revision MUST remain untouched (2) and deleted_by_user preserved (1)
            with db.read_snapshot() as conn:
                frow = conn.execute(
                    """
                    SELECT result_revision, reviewed_revision, deleted_by_user
                    FROM frames WHERE frame_id = ?
                    """,
                    (fid,),
                ).fetchone()
                assert frow["result_revision"] == 4
                assert frow["reviewed_revision"] == 2
                assert frow["deleted_by_user"] == 1

            # Fresh client submits expected_revision=4 -> 200 OK
            ok = await client.post(
                f"/api/tasks/{task_id}/frames/{fid}/mark-reviewed",
                headers=CSRF_HEADERS,
                json={"expected_revision": 4},
            )
            assert ok.status_code == 200
            ok_body = ok.json()
            assert ok_body["result_revision"] == 4
            assert ok_body["reviewed_revision"] == 4
            assert ok_body["reviewed_at"] is not None
            assert ok_body["needs_re_review"] is False
            assert ok_body["deleted_by_user"] is True

            # Rerun bumps result_revision to 5 -> needs_re_review=True & deleted_by_user=1 kept!
            sm = TaskStateMachine(config, db)
            _, rerun_count = sm.rerun_endpoint(task_id, "ep_1")
            assert rerun_count == 1

            detail_after = (await client.get(f"/api/tasks/{task_id}/frames/{fid}")).json()
            assert detail_after["result_revision"] == 5
            assert detail_after["reviewed_revision"] == 4
            assert detail_after["needs_re_review"] is True
            assert detail_after["deleted_by_user"] is True

            # Filter needs_re_review=true surfaces this frame
            rereview_list = (
                await client.get(f"/api/tasks/{task_id}/frames?needs_re_review=true")
            ).json()
            assert [f["frame_id"] for f in rereview_list["frames"]] == [fid]

            # Old v4 submission is now rejected with 409
            stale_v4 = await client.post(
                f"/api/tasks/{task_id}/frames/{fid}/mark-reviewed",
                headers=CSRF_HEADERS,
                json={"expected_revision": 4},
            )
            assert stale_v4.status_code == 409
            assert stale_v4.json()["detail"]["current_revision"] == 5

            # Non-existent frame -> 404
            missing = await client.post(
                f"/api/tasks/{task_id}/frames/999999/mark-reviewed",
                headers=CSRF_HEADERS,
                json={"expected_revision": 1},
            )
            assert missing.status_code == 404
    finally:
        db.close()


@pytest.mark.asyncio
async def test_m8_01_multidimensional_filters_and_active_batch_isolation(
    tmp_path: Path,
) -> None:
    """M8-01: composable filters (target/video/endpoint/coverage/hit) and active-only joins."""
    app, config, db = _build_review_test_app(tmp_path)
    try:
        task_id = "task_m8_01"
        targets = [
            {"target_id": "t_exc", "name": "挖掘机", "group_name": "工程机械"},
            {"target_id": "t_crane", "name": "吊车", "group_name": "工程机械"},
            {"target_id": "t_truck", "name": "渣土车", "group_name": "车辆"},
        ]
        endpoints = [
            {
                "endpoint_id": "ep_1",
                "name": "Node-1",
                "base_url": "http://ep_1.local/v1",
                "model": "tencent/WeVisOne-VL-4B",
                "mode": "DETECTION",
                "parser_profile": "wevisone_token",
                "max_image_edge": 0,
                "config_version": 1,
            },
            {
                "endpoint_id": "ep_2",
                "name": "Node-2",
                "base_url": "http://ep_2.local/v1",
                "model": "tencent/WeVisOne-VL-4B",
                "mode": "DETECTION",
                "parser_profile": "wevisone_token",
                "max_image_edge": 0,
                "config_version": 1,
            },
        ]
        tids = ["t_exc", "t_crane", "t_truck"]

        with db.write_tx() as conn:
            _seed_endpoint(conn, "ep_1", "Node-1")
            _seed_endpoint(conn, "ep_2", "Node-2")
            _seed_endpoint(conn, "ep_old", "Retired-Node")
            for t in targets:
                _seed_target(conn, t["target_id"], t["name"], t["group_name"])
            _seed_task(conn, task_id, targets=targets, endpoints=endpoints, status="RUNNING")
            _seed_video(conn, "vid_1", task_id, 0, "/videos/v1.mp4")
            _seed_video(conn, "vid_2", task_id, 1, "/videos/v2.mp4")

            # Frame A: vid_1, ep_1 active (+ superseded ep_old batch with t_truck POSITIVE!),
            #          t_exc=PRESENT, t_crane=ABSENT, t_truck=ABSENT -> COMPLETE + HIT + reviewed v2
            fa = _seed_frame(
                conn,
                task_id=task_id,
                video_id="vid_1",
                frame_index_in_video=0,
                file_name="f_a.jpg",
                result_revision=2,
                reviewed_revision=2,
                reviewed_at=utc_now(),
            )
            ba_old = _seed_batch(
                conn,
                task_id=task_id,
                frame_id=fa,
                target_ids=tids,
                result_revision=1,
                is_active=0,
                endpoint_id="ep_old",
                status="SUCCEEDED",
            )
            _seed_judgment(
                conn,
                task_id=task_id,
                frame_id=fa,
                tile_index=0,
                target_id="t_truck",
                batch_id=ba_old,
                result_revision=1,
                status="POSITIVE",
            )
            _seed_detection(
                conn,
                task_id=task_id,
                frame_id=fa,
                tile_index=0,
                batch_id=ba_old,
                result_revision=1,
                target_id="t_truck",
                x=5,
                y=5,
                w=40,
                h=40,
                endpoint_id="ep_old",
            )
            ba_act = _seed_batch(
                conn,
                task_id=task_id,
                frame_id=fa,
                target_ids=tids,
                result_revision=2,
                is_active=1,
                endpoint_id="ep_1",
                status="SUCCEEDED",
            )
            _seed_judgment(
                conn, task_id=task_id, frame_id=fa, tile_index=0, target_id="t_exc",
                batch_id=ba_act, result_revision=2, status="POSITIVE",
            )
            _seed_judgment(
                conn, task_id=task_id, frame_id=fa, tile_index=0, target_id="t_crane",
                batch_id=ba_act, result_revision=2, status="NEGATIVE",
            )
            _seed_judgment(
                conn, task_id=task_id, frame_id=fa, tile_index=0, target_id="t_truck",
                batch_id=ba_act, result_revision=2, status="NEGATIVE",
            )
            _seed_detection(
                conn, task_id=task_id, frame_id=fa, tile_index=0, batch_id=ba_act,
                result_revision=2, target_id="t_exc", x=10, y=10, w=50, h=50, endpoint_id="ep_1",
            )
            recompute_frame_aggregates(conn, fa)

            # Frame B: vid_1, ep_2, all ABSENT -> COMPLETE + NEGATIVE + needs_re_review=True
            fb = _seed_frame(
                conn,
                task_id=task_id,
                video_id="vid_1",
                frame_index_in_video=1,
                file_name="f_b.jpg",
                result_revision=2,
                reviewed_revision=1,
                reviewed_at=utc_now(),
            )
            bb = _seed_batch(
                conn, task_id=task_id, frame_id=fb, target_ids=tids,
                result_revision=2, is_active=1, endpoint_id="ep_2", status="SUCCEEDED",
            )
            for tid in tids:
                _seed_judgment(
                    conn, task_id=task_id, frame_id=fb, tile_index=0, target_id=tid,
                    batch_id=bb, result_revision=2, status="NEGATIVE",
                )
            recompute_frame_aggregates(conn, fb)

            # Frame C: vid_2, ep_1, t_crane=UNJUDGED(FILTERED_ONLY:TOO_SMALL) -> INCOMPLETE
            #          -> INCOMPLETE! hit_target_count=0, MUST NOT be NEGATIVE!
            fc = _seed_frame(
                conn,
                task_id=task_id,
                video_id="vid_2",
                frame_index_in_video=0,
                file_name="f_c.jpg",
                result_revision=1,
            )
            bc = _seed_batch(
                conn, task_id=task_id, frame_id=fc, target_ids=tids,
                result_revision=1, is_active=1, endpoint_id="ep_1", status="SUCCEEDED",
            )
            _seed_judgment(
                conn, task_id=task_id, frame_id=fc, tile_index=0, target_id="t_exc",
                batch_id=bc, result_revision=1, status="NEGATIVE",
            )
            _seed_judgment(
                conn, task_id=task_id, frame_id=fc, tile_index=0, target_id="t_crane",
                batch_id=bc, result_revision=1, status="UNJUDGED", reason="FILTERED_ONLY:TOO_SMALL",
            )
            _seed_judgment(
                conn, task_id=task_id, frame_id=fc, tile_index=0, target_id="t_truck",
                batch_id=bc, result_revision=1, status="NEGATIVE",
            )
            _seed_detection(
                conn, task_id=task_id, frame_id=fc, tile_index=0, batch_id=bc,
                result_revision=1, target_id="t_crane", x=10, y=10, w=3, h=3,
                filtered_reason="TOO_SMALL", endpoint_id="ep_1",
            )
            recompute_frame_aggregates(conn, fc)

            # Frame D: vid_2, ep_2, t_exc=PRESENT, others TIMEOUT -> PARTIAL_FAILED + INCOMPLETE
            fd = _seed_frame(
                conn,
                task_id=task_id,
                video_id="vid_2",
                frame_index_in_video=1,
                file_name="f_d.jpg",
                result_revision=1,
            )
            bd = _seed_batch(
                conn, task_id=task_id, frame_id=fd, target_ids=tids,
                result_revision=1, is_active=1, endpoint_id="ep_2", status="FAILED",
                error_code="TIMEOUT",
            )
            _seed_judgment(
                conn, task_id=task_id, frame_id=fd, tile_index=0, target_id="t_exc",
                batch_id=bd, result_revision=1, status="POSITIVE",
            )
            _seed_judgment(
                conn, task_id=task_id, frame_id=fd, tile_index=0, target_id="t_crane",
                batch_id=bd, result_revision=1, status="UNJUDGED", reason="TIMEOUT",
            )
            _seed_judgment(
                conn, task_id=task_id, frame_id=fd, tile_index=0, target_id="t_truck",
                batch_id=bd, result_revision=1, status="UNJUDGED", reason="TIMEOUT",
            )
            recompute_frame_aggregates(conn, fd)

            # Frame E: vid_1, ep_1, t_exc=PRESENT, deleted_by_user=1 -> COMPLETE + DELETED
            fe = _seed_frame(
                conn,
                task_id=task_id,
                video_id="vid_1",
                frame_index_in_video=2,
                file_name="f_e.jpg",
                result_revision=1,
                deleted_by_user=1,
                deleted_at=utc_now(),
            )
            be = _seed_batch(
                conn, task_id=task_id, frame_id=fe, target_ids=tids,
                result_revision=1, is_active=1, endpoint_id="ep_1", status="SUCCEEDED",
            )
            _seed_judgment(
                conn, task_id=task_id, frame_id=fe, tile_index=0, target_id="t_exc",
                batch_id=be, result_revision=1, status="POSITIVE",
            )
            _seed_judgment(
                conn, task_id=task_id, frame_id=fe, tile_index=0, target_id="t_crane",
                batch_id=be, result_revision=1, status="NEGATIVE",
            )
            _seed_judgment(
                conn, task_id=task_id, frame_id=fe, tile_index=0, target_id="t_truck",
                batch_id=be, result_revision=1, status="NEGATIVE",
            )
            recompute_frame_aggregates(conn, fe)

            # Frame F: vid_1, ep_1, RUNNING -> not review-ready yet!
            ff = _seed_frame(
                conn,
                task_id=task_id,
                video_id="vid_1",
                frame_index_in_video=3,
                file_name="f_f.jpg",
                result_revision=1,
            )
            _seed_batch(
                conn, task_id=task_id, frame_id=ff, target_ids=tids,
                result_revision=1, is_active=1, endpoint_id="ep_1", status="RUNNING",
            )
            recompute_frame_aggregates(conn, ff)

            # Frame G: SKIPPED_BLANK -> never shown in review list!
            _seed_frame(
                conn,
                task_id=task_id,
                video_id="vid_1",
                frame_index_in_video=4,
                file_name="f_blank.jpg",
                preprocess_status="SKIPPED_BLANK",
            )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. Default listing: all 6 retained frames, both `frames` & `items`, filter_options
            r_all = (await client.get(f"/api/tasks/{task_id}/frames")).json()
            assert r_all["total"] == 6
            assert [f["frame_id"] for f in r_all["frames"]] == [fa, fb, fc, fd, fe, ff]
            assert [f["frame_id"] for f in r_all["items"]] == [fa, fb, fc, fd, fe, ff]
            assert len(r_all["filter_options"]["targets"]) == 3
            assert len(r_all["filter_options"]["videos"]) == 2
            assert {e["endpoint_id"] for e in r_all["filter_options"]["endpoints"]} == {
                "ep_1",
                "ep_2",
            }

            # 2. Active-batch isolation: superseded ep_old & t_truck MUST NOT leak!
            r_ep_old = (
                await client.get(f"/api/tasks/{task_id}/frames?endpoint_id=ep_old")
            ).json()
            assert r_ep_old["total"] == 0
            r_truck = (
                await client.get(f"/api/tasks/{task_id}/frames?target_id=t_truck")
            ).json()
            assert r_truck["total"] == 0
            fa_item = r_all["frames"][0]
            assert fa_item["endpoint_ids"] == ["ep_1"]
            assert fa_item["labels"]["t_truck"]["value"] == "0"
            assert [d["target_id"] for d in fa_item["detections"]] == ["t_exc"]

            # 3. review_ready_only=true excludes RUNNING Frame F; keeps COMPLETE & PARTIAL_FAILED
            r_ready = (
                await client.get(f"/api/tasks/{task_id}/frames?review_ready_only=true")
            ).json()
            assert [f["frame_id"] for f in r_ready["frames"]] == [fa, fb, fc, fd, fe]

            # 4. coverage=COMPLETE vs coverage=INCOMPLETE (FILTERED_ONLY Frame C is INCOMPLETE!)
            r_comp = (
                await client.get(f"/api/tasks/{task_id}/frames?coverage=COMPLETE")
            ).json()
            assert [f["frame_id"] for f in r_comp["frames"]] == [fa, fb, fe]
            r_incomp = (
                await client.get(f"/api/tasks/{task_id}/frames?coverage=INCOMPLETE")
            ).json()
            assert [f["frame_id"] for f in r_incomp["frames"]] == [fc, fd, ff]

            # 5. hit_status: HIT, NEGATIVE (no FILTERED_ONLY Frame C), DELETED, include_deleted
            r_hit = (await client.get(f"/api/tasks/{task_id}/frames?hit_status=HIT")).json()
            assert [f["frame_id"] for f in r_hit["frames"]] == [fa, fd]

            r_neg = (
                await client.get(f"/api/tasks/{task_id}/frames?hit_status=NEGATIVE")
            ).json()
            assert [f["frame_id"] for f in r_neg["frames"]] == [fb]

            r_del = (
                await client.get(f"/api/tasks/{task_id}/frames?hit_status=DELETED")
            ).json()
            assert [f["frame_id"] for f in r_del["frames"]] == [fe]

            r_no_del = (
                await client.get(f"/api/tasks/{task_id}/frames?include_deleted=false")
            ).json()
            assert fe not in [f["frame_id"] for f in r_no_del["frames"]]
            assert r_no_del["total"] == 5

            # 6. Multi-dimensional composable filters
            r_combo1 = (
                await client.get(
                    f"/api/tasks/{task_id}/frames"
                    "?target_id=t_exc&video_id=vid_2&endpoint_id=ep_2&coverage=INCOMPLETE&hit_status=HIT"
                )
            ).json()
            assert [f["frame_id"] for f in r_combo1["frames"]] == [fd]

            r_combo2 = (
                await client.get(
                    f"/api/tasks/{task_id}/frames"
                    "?video_id=vid_1&endpoint_id=ep_2&hit_status=NEGATIVE&needs_re_review=true"
                )
            ).json()
            assert [f["frame_id"] for f in r_combo2["frames"]] == [fb]

            # 7. Pagination (page/page_size AND backward-compatible offset/limit)
            p1 = (await client.get(f"/api/tasks/{task_id}/frames?page=1&page_size=2")).json()
            p2 = (await client.get(f"/api/tasks/{task_id}/frames?page=2&page_size=2")).json()
            assert p1["total"] == 6
            assert p1["total_pages"] == 3
            assert [f["frame_id"] for f in p1["frames"]] == [fa, fb]
            assert [f["frame_id"] for f in p2["frames"]] == [fc, fd]

            legacy_p = (
                await client.get(f"/api/tasks/{task_id}/frames?limit=2&offset=2")
            ).json()
            assert [f["frame_id"] for f in legacy_p["items"]] == [fc, fd]

            # 8. inference_status filter (single & comma-separated), needs_re_review=false, 404/422
            r_inf_pf = (
                await client.get(f"/api/tasks/{task_id}/frames?inference_status=PARTIAL_FAILED")
            ).json()
            assert [f["frame_id"] for f in r_inf_pf["frames"]] == [fd]

            r_inf_multi = (
                await client.get(
                    f"/api/tasks/{task_id}/frames?inference_status=COMPLETE,PARTIAL_FAILED"
                )
            ).json()
            assert [f["frame_id"] for f in r_inf_multi["frames"]] == [fa, fb, fc, fd, fe]

            r_no_rereview = (
                await client.get(f"/api/tasks/{task_id}/frames?needs_re_review=false")
            ).json()
            assert fb not in [f["frame_id"] for f in r_no_rereview["frames"]]
            assert r_no_rereview["total"] == 5

            assert (await client.get("/api/tasks/no_such_task/frames")).status_code == 404
            assert (await client.get("/api/tasks/no_such_task/frames/1")).status_code == 404

            bad_cov = await client.get(f"/api/tasks/{task_id}/frames?coverage=BOGUS")
            assert bad_cov.status_code == 422
            bad_hit = await client.get(f"/api/tasks/{task_id}/frames?hit_status=BOGUS")
            assert bad_hit.status_code == 422
            bad_inf = await client.get(f"/api/tasks/{task_id}/frames?inference_status=BOGUS")
            assert bad_inf.status_code == 422
    finally:
        db.close()


@pytest.mark.asyncio
async def test_m8_02_detail_pts_none_detections_and_immutable_thumb(tmp_path: Path) -> None:
    """M8-02: detail fields, actual_pts_ms=None, active detections, ?thumb=320 on 0o444 source."""
    app, config, db = _build_review_test_app(tmp_path)
    try:
        task_id = "task_m8_02"
        targets = [
            {"target_id": "t_exc", "name": "挖掘机", "group_name": "工程机械"},
            {"target_id": "t_tiny", "name": "小目标", "group_name": "工程机械"},
        ]
        endpoints = [
            {
                "endpoint_id": "ep_1",
                "name": "Node-1",
                "base_url": "http://ep_1.local/v1",
                "model": "tencent/WeVisOne-VL-4B",
                "mode": "DETECTION",
                "parser_profile": "wevisone_token",
                "max_image_edge": 0,
                "config_version": 1,
            }
        ]

        img_path = _write_immutable_jpeg(config, task_id, "img_640x360.jpg", size=(640, 360))
        orig_stat = os.stat(img_path)
        orig_sha = hashlib.sha256(img_path.read_bytes()).hexdigest()
        assert stat.S_IMODE(orig_stat.st_mode) == 0o444

        # Create a symlink frame file to test symlink rejection
        outside_file = tmp_path / "secret.jpg"
        Image.new("RGB", (100, 100), "red").save(outside_file, format="JPEG")
        symlink_path = config.frames_dir / task_id / "evil_link.jpg"
        symlink_path.symlink_to(outside_file)

        with db.write_tx() as conn:
            _seed_endpoint(conn, "ep_1", "Node-1")
            for t in targets:
                _seed_target(conn, t["target_id"], t["name"], t["group_name"])
            _seed_task(conn, task_id, targets=targets, endpoints=endpoints, status="COMPLETED")
            _seed_video(conn, "vid_1", task_id, 0, "/videos/v1.mp4")

            fid = _seed_frame(
                conn,
                task_id=task_id,
                video_id="vid_1",
                frame_index_in_video=0,
                file_name="img_640x360.jpg",
                actual_pts_ms=None,
                width=640,
                height=360,
                result_revision=2,
            )
            fid_missing = _seed_frame(
                conn,
                task_id=task_id,
                video_id="vid_1",
                frame_index_in_video=1,
                file_name="gone.jpg",
                preprocess_status="MISSING_FILE",
            )
            fid_symlink = _seed_frame(
                conn,
                task_id=task_id,
                video_id="vid_1",
                frame_index_in_video=2,
                file_name="evil_link.jpg",
                preprocess_status="RETAINED",
            )

            # Superseded batch (MUST NOT appear in detail!)
            b_old = _seed_batch(
                conn,
                task_id=task_id,
                frame_id=fid,
                target_ids=["t_exc", "t_tiny"],
                result_revision=1,
                is_active=0,
                endpoint_id="ep_1",
                raw_response_excerpt="OLD_SUPERSEDED_EXCERPT",
            )
            _seed_detection(
                conn,
                task_id=task_id,
                frame_id=fid,
                tile_index=0,
                batch_id=b_old,
                result_revision=1,
                target_id="t_exc",
                x=1,
                y=1,
                w=20,
                h=20,
            )

            # Active batch with valid, suppressed, and filtered detections
            b_act = _seed_batch(
                conn,
                task_id=task_id,
                frame_id=fid,
                target_ids=["t_exc", "t_tiny"],
                result_revision=2,
                is_active=1,
                endpoint_id="ep_1",
                latency_ms=145,
                raw_response_excerpt="<script>alert(1)</script> raw-excerpt",
            )
            _seed_judgment(
                conn, task_id=task_id, frame_id=fid, tile_index=0, target_id="t_exc",
                batch_id=b_act, result_revision=2, status="POSITIVE",
            )
            _seed_judgment(
                conn,
                task_id=task_id,
                frame_id=fid,
                tile_index=0,
                target_id="t_tiny",
                batch_id=b_act,
                result_revision=2,
                status="UNJUDGED",
                reason="FILTERED_ONLY:TOO_SMALL",
            )
            det_valid = _seed_detection(
                conn, task_id=task_id, frame_id=fid, tile_index=0, batch_id=b_act,
                result_revision=2, target_id="t_exc", x=100, y=50, w=200, h=120, confidence=0.92,
            )
            _seed_detection(
                conn, task_id=task_id, frame_id=fid, tile_index=0, batch_id=b_act,
                result_revision=2, target_id="t_exc", x=102, y=52, w=198, h=118, confidence=0.70,
                suppressed_by=det_valid,
            )
            _seed_detection(
                conn, task_id=task_id, frame_id=fid, tile_index=0, batch_id=b_act,
                result_revision=2, target_id="t_tiny", x=10, y=10, w=4, h=4,
                filtered_reason="TOO_SMALL",
            )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            detail_resp = await client.get(f"/api/tasks/{task_id}/frames/{fid}")
            assert detail_resp.status_code == 200
            detail = detail_resp.json()

            assert (detail["width"], detail["height"]) == (640, 360)
            assert detail["actual_pts_ms"] is None
            assert detail["result_revision"] == 2
            assert detail["reviewed_revision"] is None
            assert detail["needs_re_review"] is False
            assert detail["deleted_by_user"] is False

            # Backward-compatible `detections` includes all 3 active rows (excluding superseded!)
            assert len(detail["detections"]) == 3
            assert len(detail["valid_detections"]) == 1
            assert detail["valid_detections"][0]["detection_id"] == det_valid
            assert len(detail["filtered_detections"]) == 1
            assert detail["filtered_detections"][0]["filtered_reason"] == "TOO_SMALL"
            assert len(detail["suppressed_detections"]) == 1
            assert detail["suppressed_detections"][0]["suppressed_by"] == det_valid

            # Labels map & targets list
            assert detail["labels"]["t_exc"]["value"] == "1"
            assert detail["labels"]["t_exc"]["status"] == "PRESENT"
            assert detail["labels"]["t_tiny"]["value"] == ""
            assert detail["labels"]["t_tiny"]["status"] == "UNJUDGED"
            assert detail["labels"]["t_tiny"]["reasons"] == ["FILTERED_ONLY:TOO_SMALL"]

            # Active batch provenance only (no OLD_SUPERSEDED_EXCERPT)
            assert len(detail["batches"]) == 1
            b0 = detail["batches"][0]
            assert b0["endpoint_id"] == "ep_1"
            assert b0["actual_model"] == "tencent/WeVisOne-VL-4B"
            assert b0["actual_parser_profile"] == "wevisone_token"
            assert b0["latency_ms"] == 145
            assert b0["raw_response_excerpt"] == "<script>alert(1)</script> raw-excerpt"

            # Full original JPEG serving
            full_img_resp = await client.get(f"/api/tasks/{task_id}/frames/{fid}/image")
            assert full_img_resp.status_code == 200
            assert full_img_resp.headers["content-type"] == "image/jpeg"
            with Image.open(io.BytesIO(full_img_resp.content)) as im_full:
                assert im_full.size == (640, 360)

            # Thumbnail ?thumb=320 preserves 16:9 aspect ratio -> 320x180
            thumb_resp = await client.get(f"/api/tasks/{task_id}/frames/{fid}/image?thumb=320")
            assert thumb_resp.status_code == 200
            assert thumb_resp.headers["content-type"] == "image/jpeg"
            with Image.open(io.BytesIO(thumb_resp.content)) as im_thumb:
                assert im_thumb.size == (320, 180)
                assert max(im_thumb.size) <= 320

            # Clamping lower bound (thumb=16 -> clamped to 64 -> 64x36)
            tiny_thumb = await client.get(f"/api/tasks/{task_id}/frames/{fid}/image?thumb=16")
            assert tiny_thumb.status_code == 200
            with Image.open(io.BytesIO(tiny_thumb.content)) as im_tiny:
                assert im_tiny.size == (64, 36)

            # Clamping upper bound (thumb=4096 -> clamped to 1024; does not upscale 640x360)
            big_thumb = await client.get(f"/api/tasks/{task_id}/frames/{fid}/image?thumb=4096")
            assert big_thumb.status_code == 200
            with Image.open(io.BytesIO(big_thumb.content)) as im_big:
                assert im_big.size == (640, 360)

            # Immutable 0o444 source file untouched (mode, mtime, exact bytes)
            after_stat = os.stat(img_path)
            assert stat.S_IMODE(after_stat.st_mode) == 0o444
            assert after_stat.st_mtime_ns == orig_stat.st_mtime_ns
            assert hashlib.sha256(img_path.read_bytes()).hexdigest() == orig_sha

            # MISSING_FILE, symlink -> 404; invalid thumb<=0 -> 422
            missing_img = await client.get(f"/api/tasks/{task_id}/frames/{fid_missing}/image")
            assert missing_img.status_code == 404
            symlink_img = await client.get(f"/api/tasks/{task_id}/frames/{fid_symlink}/image")
            assert symlink_img.status_code == 404
            bad_thumb = await client.get(f"/api/tasks/{task_id}/frames/{fid}/image?thumb=0")
            assert bad_thumb.status_code == 422
    finally:
        db.close()


@pytest.mark.asyncio
async def test_m8_03_delete_restore_batch_preserves_physical_files_and_csrf(
    tmp_path: Path,
) -> None:
    """M8-03: single/batch delete & restore, physical files preserved, cross-task 404, CSRF 403."""
    app, config, db = _build_review_test_app(tmp_path)
    try:
        targets = [{"target_id": "t_exc", "name": "挖掘机", "group_name": "工程机械"}]
        endpoints = [
            {
                "endpoint_id": "ep_1",
                "name": "Node-1",
                "base_url": "http://ep_1.local/v1",
                "model": "tencent/WeVisOne-VL-4B",
                "mode": "DETECTION",
                "parser_profile": "wevisone_token",
                "max_image_edge": 0,
                "config_version": 1,
            }
        ]
        f1_path = _write_immutable_jpeg(config, "task_a", "a_1.jpg")
        f2_path = _write_immutable_jpeg(config, "task_a", "a_2.jpg")
        _write_immutable_jpeg(config, "task_b", "b_1.jpg")

        with db.write_tx() as conn:
            _seed_endpoint(conn, "ep_1", "Node-1")
            _seed_target(conn, "t_exc", "挖掘机")
            _seed_task(conn, "task_a", targets=targets, endpoints=endpoints)
            _seed_task(conn, "task_b", targets=targets, endpoints=endpoints)
            _seed_video(conn, "vid_a", "task_a", 0, "/videos/a.mp4")
            _seed_video(conn, "vid_b", "task_b", 0, "/videos/b.mp4")
            f1 = _seed_frame(
                conn,
                task_id="task_a",
                video_id="vid_a",
                frame_index_in_video=0,
                file_name="a_1.jpg",
            )
            f2 = _seed_frame(
                conn,
                task_id="task_a",
                video_id="vid_a",
                frame_index_in_video=1,
                file_name="a_2.jpg",
            )
            fb = _seed_frame(
                conn,
                task_id="task_b",
                video_id="vid_b",
                frame_index_in_video=0,
                file_name="b_1.jpg",
            )
            for tid_task, fid in (("task_a", f1), ("task_a", f2), ("task_b", fb)):
                bid = _seed_batch(conn, task_id=tid_task, frame_id=fid, target_ids=["t_exc"])
                _seed_judgment(
                    conn, task_id=tid_task, frame_id=fid, tile_index=0, target_id="t_exc",
                    batch_id=bid, result_revision=1, status="POSITIVE",
                )
                recompute_frame_aggregates(conn, fid)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # CSRF enforcement (missing headers & cross-origin -> 403)
            assert (
                await client.post("/api/tasks/task_a/frames/delete", json={"frame_ids": [f1]})
            ).status_code == 403
            assert (
                await client.post(
                    "/api/tasks/task_a/frames/restore",
                    headers={"Origin": "http://evil.example", "X-Requested-With": "frame-labeler"},
                    json={"frame_ids": [f1]},
                )
            ).status_code == 403

            # Validation errors -> 422
            for bad_ids in ([], [0], [-2], [True], ["1"], list(range(1, 502))):
                resp = await client.post(
                    "/api/tasks/task_a/frames/delete",
                    headers=CSRF_HEADERS,
                    json={"frame_ids": bad_ids},
                )
                assert resp.status_code == 422, f"Expected 422 for payload len={len(bad_ids)}"

            # Cross-task frame ID -> 404 and unknown task -> 404
            cross = await client.post(
                "/api/tasks/task_a/frames/delete",
                headers=CSRF_HEADERS,
                json={"frame_ids": [f1, fb]},
            )
            assert cross.status_code == 404
            unknown_task = await client.post(
                "/api/tasks/no_such_task/frames/delete",
                headers=CSRF_HEADERS,
                json={"frame_ids": [f1]},
            )
            assert unknown_task.status_code == 404

            # Batch delete with duplicate ID -> deduplicated to 2, physical files preserved!
            del_resp = await client.post(
                "/api/tasks/task_a/frames/delete",
                headers=CSRF_HEADERS,
                json={"frame_ids": [f1, f2, f1]},
            )
            assert del_resp.status_code == 200
            del_body = del_resp.json()
            assert del_body["updated_count"] == 2
            assert del_body["frame_ids"] == [f1, f2]
            assert del_body["deleted_by_user"] is True

            assert f1_path.is_file() and stat.S_IMODE(os.stat(f1_path).st_mode) == 0o444
            assert f2_path.is_file() and stat.S_IMODE(os.stat(f2_path).st_mode) == 0o444

            hits_after_del = (
                await client.get("/api/tasks/task_a/frames?hit_status=HIT")
            ).json()
            assert hits_after_del["total"] == 0
            dels_after_del = (
                await client.get("/api/tasks/task_a/frames?hit_status=DELETED")
            ).json()
            assert [f["frame_id"] for f in dels_after_del["frames"]] == [f1, f2]
            assert all(f["deleted_at"] is not None for f in dels_after_del["frames"])

            # Restore single frame f1
            res_resp = await client.post(
                "/api/tasks/task_a/frames/restore",
                headers=CSRF_HEADERS,
                json={"frame_ids": [f1]},
            )
            assert res_resp.status_code == 200
            assert res_resp.json()["updated_count"] == 1
            assert res_resp.json()["deleted_by_user"] is False

            hits_after_res = (
                await client.get("/api/tasks/task_a/frames?hit_status=HIT")
            ).json()
            assert [f["frame_id"] for f in hits_after_res["frames"]] == [f1]
            assert hits_after_res["frames"][0]["deleted_at"] is None
    finally:
        db.close()


@pytest.mark.asyncio
async def test_m8_01_grid_2x2_missing_view_coverage_and_negative_guard(tmp_path: Path) -> None:
    """M8-01 + C-10: GRID_2X2 missing tile view -> INCOMPLETE and never falsely NEGATIVE."""
    app, _, db = _build_review_test_app(tmp_path)
    try:
        task_id = "task_grid2x2"
        targets = [{"target_id": "t_exc", "name": "挖掘机", "group_name": "工程机械"}]
        endpoints = [
            {
                "endpoint_id": "ep_1",
                "name": "Node-1",
                "base_url": "http://ep_1.local/v1",
                "model": "tencent/WeVisOne-VL-4B",
                "mode": "DETECTION",
                "parser_profile": "wevisone_token",
                "max_image_edge": 0,
                "config_version": 1,
            }
        ]
        with db.write_tx() as conn:
            _seed_endpoint(conn, "ep_1", "Node-1")
            _seed_target(conn, "t_exc", "挖掘机")
            _seed_task(
                conn,
                task_id,
                targets=targets,
                endpoints=endpoints,
                tile_mode="GRID_2X2",
                status="COMPLETED_WITH_FAILURES",
            )
            _seed_video(conn, "vid_1", task_id, 0, "/videos/grid.mp4")

            # Frame 1: 3 NEGATIVE tiles + 1 missing view (tile 3) -> INCOMPLETE, NOT NEGATIVE
            f_missing = _seed_frame(
                conn, task_id=task_id, video_id="vid_1", frame_index_in_video=0, file_name="g1.jpg"
            )
            for ti in range(3):
                bid = _seed_batch(
                    conn, task_id=task_id, frame_id=f_missing, tile_index=ti, target_ids=["t_exc"]
                )
                _seed_judgment(
                    conn, task_id=task_id, frame_id=f_missing, tile_index=ti, target_id="t_exc",
                    batch_id=bid, result_revision=1, status="NEGATIVE",
                )
            recompute_frame_aggregates(conn, f_missing)

            # Frame 2: 1 POSITIVE + 2 NEGATIVE + 1 missing view -> HIT + INCOMPLETE
            f_pos_part = _seed_frame(
                conn, task_id=task_id, video_id="vid_1", frame_index_in_video=1, file_name="g2.jpg"
            )
            for ti, st in ((0, "POSITIVE"), (1, "NEGATIVE"), (2, "NEGATIVE")):
                bid = _seed_batch(
                    conn, task_id=task_id, frame_id=f_pos_part, tile_index=ti, target_ids=["t_exc"]
                )
                _seed_judgment(
                    conn, task_id=task_id, frame_id=f_pos_part, tile_index=ti, target_id="t_exc",
                    batch_id=bid, result_revision=1, status=st,
                )
            recompute_frame_aggregates(conn, f_pos_part)

            # Frame 3: all 4 tiles NEGATIVE -> COMPLETE + NEGATIVE
            f_full_neg = _seed_frame(
                conn, task_id=task_id, video_id="vid_1", frame_index_in_video=2, file_name="g3.jpg"
            )
            for ti in range(4):
                bid = _seed_batch(
                    conn, task_id=task_id, frame_id=f_full_neg, tile_index=ti, target_ids=["t_exc"]
                )
                _seed_judgment(
                    conn, task_id=task_id, frame_id=f_full_neg, tile_index=ti, target_id="t_exc",
                    batch_id=bid, result_revision=1, status="NEGATIVE",
                )
            recompute_frame_aggregates(conn, f_full_neg)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            neg = (await client.get(f"/api/tasks/{task_id}/frames?hit_status=NEGATIVE")).json()
            assert [f["frame_id"] for f in neg["frames"]] == [f_full_neg]

            comp = (await client.get(f"/api/tasks/{task_id}/frames?coverage=COMPLETE")).json()
            assert [f["frame_id"] for f in comp["frames"]] == [f_full_neg]

            incomp = (await client.get(f"/api/tasks/{task_id}/frames?coverage=INCOMPLETE")).json()
            assert [f["frame_id"] for f in incomp["frames"]] == [f_missing, f_pos_part]

            hits = (await client.get(f"/api/tasks/{task_id}/frames?hit_status=HIT")).json()
            assert [f["frame_id"] for f in hits["frames"]] == [f_pos_part]
            assert hits["frames"][0]["has_partial_coverage"] is True
            assert hits["frames"][0]["labels"]["t_exc"]["partial_coverage"] is True
            assert "MISSING_VIEW" in hits["frames"][0]["labels"]["t_exc"]["reasons"]
    finally:
        db.close()


def test_m8_frontend_security_and_contract_checks() -> None:
    """Ensure workspace_review.js obeys zero-innerHTML, LF, no-emoji, and M8 UI contracts."""
    js_path = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "frame_labeler"
        / "web"
        / "js"
        / "pages"
        / "workspace_review.js"
    )
    raw_bytes = js_path.read_bytes()
    assert b"\r\n" not in raw_bytes, "workspace_review.js must use LF line endings"
    source = raw_bytes.decode("utf-8")

    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
        assert forbidden not in source, f"Forbidden DOM sink found: {forbidden}"

    assert "export function mount(" in source
    assert 'from "../components/bbox_viewer.js"' in source
    assert "renderBboxViewer" in source
    assert "formatPtsMs" in source
    assert "expected_revision" in source
    assert "/mark-reviewed" in source
    assert "error.status === 409" in source
    assert "ArrowLeft" in source and "ArrowRight" in source
    assert '"Delete"' in source
    assert "thumb=" in source
    assert "onActivate" in source and "destroy()" in source
    assert all(ord(ch) < 0x1F000 for ch in source), "No emoji allowed in workspace_review.js"
