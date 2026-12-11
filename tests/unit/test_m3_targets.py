"""Unit tests for M3: 200+ target library CRUD, grouping, archiving, bulk import & export."""

from __future__ import annotations

import csv
import io
import json
import re
import sqlite3
import time
from contextlib import asynccontextmanager
from http import HTTPStatus
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException

from frame_labeler import SERVICE_NAME
from frame_labeler.api.routes.targets import router as targets_router
from frame_labeler.config import Config, utc_now
from frame_labeler.db.connection import Database
from frame_labeler.db.migrations import migrate
from frame_labeler.db.repositories import (
    build_task_labels_csv_rows,
    get_frame_detail,
    get_targets_by_ids,
)
from frame_labeler.scheduler.batching import build_task_snapshot
from frame_labeler.scheduler.state_machine import TaskStateMachine
from frame_labeler.security.csrf import CSRFMiddleware

CSRF_HEADERS = {"Origin": "http://testserver", "X-Requested-With": SERVICE_NAME}
REPO_ROOT = Path(__file__).resolve().parents[2]
TARGETS_JS_PATH = REPO_ROOT / "src" / "frame_labeler" / "web" / "js" / "pages" / "targets.js"


def _create_targets_test_app(data_dir: Path) -> FastAPI:
    """Create an isolated FastAPI app mounting CSRFMiddleware + targets.router."""
    config = Config(data_dir=data_dir)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        config.prepare_directories()
        database = Database(config.database_path)
        try:
            migrate(database)
            app.state.database = database
            yield
        finally:
            database.close()

    app = FastAPI(title=SERVICE_NAME, lifespan=lifespan)
    app.state.config = config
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
    async def validation_error(request: Request, error: RequestValidationError) -> JSONResponse:
        details = [
            {key: item[key] for key in ("loc", "msg", "type")}
            for item in error.errors()
        ]
        return JSONResponse(
            {"error_code": "VALIDATION_ERROR", "message": "请求参数校验失败", "detail": details},
            status_code=422,
        )

    @app.exception_handler(sqlite3.Error)
    async def db_error(request: Request, error: sqlite3.Error) -> JSONResponse:
        return JSONResponse(
            {"error_code": "INTERNAL_SERVER_ERROR", "message": "数据库操作失败", "detail": None},
            status_code=500,
        )

    app.include_router(targets_router)
    return app


def test_m3_csrf_enforcement_on_mutating_routes(tmp_path: Path) -> None:
    app = _create_targets_test_app(tmp_path / "data")
    with TestClient(app) as client:
        assert client.get("/api/targets").status_code == 200
        assert client.get("/api/targets/export").status_code == 200

        # Mutating calls without CSRF headers must be blocked with 403.
        assert client.post("/api/targets", json={"name": "挖掘机"}).status_code == 403
        assert (
            client.post(
                "/api/targets/import",
                json={"content": "挖掘机", "format": "txt"},
            ).status_code
            == 403
        )
        assert client.put("/api/targets/t_nonexistent", json={"name": "挖掘机"}).status_code == 403


def test_m3_01_crud_immutable_id_unique_409_and_snapshot_isolation(tmp_path: Path) -> None:
    app = _create_targets_test_app(tmp_path / "data")
    with TestClient(app) as client:
        # Create with defaults (omitted group_name/description + whitespace trimming)
        res = client.post(
            "/api/targets",
            json={"name": "  挖掘机  "},
            headers=CSRF_HEADERS,
        )
        assert res.status_code == 201
        created = res.json()
        assert re.fullmatch(r"t_[0-9a-f]{12}", created["target_id"])
        assert created["name"] == "挖掘机"
        assert created["group_name"] == "默认分组"
        assert created["description"] == ""
        assert created["archived"] is False
        assert created["created_at"].endswith("Z")
        assert created["updated_at"].endswith("Z")

        # Blank or control-char names are rejected with 422
        assert (
            client.post("/api/targets", json={"name": "   "}, headers=CSRF_HEADERS).status_code
            == 422
        )
        assert (
            client.post("/api/targets", json={"name": "a\nb"}, headers=CSRF_HEADERS).status_code
            == 422
        )

        # Duplicate name returns 409 CONFLICT (never 500)
        dup_res = client.post(
            "/api/targets",
            json={"name": "挖掘机", "group_name": "工程机械"},
            headers=CSRF_HEADERS,
        )
        assert dup_res.status_code == 409
        assert dup_res.json()["error_code"] == "CONFLICT"

        # Explicit null group_name / description also fall back cleanly to defaults
        null_res = client.post(
            "/api/targets",
            json={"name": "默认测试", "group_name": None, "description": None},
            headers=CSRF_HEADERS,
        )
        assert null_res.status_code == 201
        null_target = null_res.json()
        assert null_target["group_name"] == "默认分组"
        assert null_target["description"] == ""

        # PUT with whitespace-only group_name resets cleanly to '默认分组'
        reset_group = client.put(
            f"/api/targets/{null_target['target_id']}",
            json={"group_name": "   ", "archived": True},
            headers=CSRF_HEADERS,
        )
        assert reset_group.status_code == 200
        assert reset_group.json()["group_name"] == "默认分组"
        assert reset_group.json()["archived"] is True

        # Create second target with explicit group and description
        res2 = client.post(
            "/api/targets",
            json={
                "name": "塔吊",
                "group_name": "建筑设备",
                "description": "tower crane",
            },
            headers=CSRF_HEADERS,
        )
        assert res2.status_code == 201
        target2 = res2.json()

        # PUT updates fields while keeping target_id strictly immutable even if body passes one
        tid1 = created["target_id"]
        put_res = client.put(
            f"/api/targets/{tid1}",
            json={
                "target_id": "t_forged_999999",
                "name": "履带挖掘机",
                "group_name": "工程机械",
                "description": "yellow crawler excavator",
            },
            headers=CSRF_HEADERS,
        )
        assert put_res.status_code == 200
        updated1 = put_res.json()
        assert updated1["target_id"] == tid1
        assert updated1["name"] == "履带挖掘机"
        assert updated1["group_name"] == "工程机械"
        assert updated1["description"] == "yellow crawler excavator"
        assert updated1["archived"] is False

        # Missing target -> 404
        assert (
            client.put(
                "/api/targets/t_doesnotexist",
                json={"name": "不存在"},
                headers=CSRF_HEADERS,
            ).status_code
            == 404
        )

        # Renaming to an existing target name -> 409
        rename_conflict = client.put(
            f"/api/targets/{target2['target_id']}",
            json={"name": "履带挖掘机"},
            headers=CSRF_HEADERS,
        )
        assert rename_conflict.status_code == 409

        # Keeping its own name while editing description succeeds
        same_name_ok = client.put(
            f"/api/targets/{target2['target_id']}",
            json={"name": "塔吊", "description": "tall yellow tower crane"},
            headers=CSRF_HEADERS,
        )
        assert same_name_ok.status_code == 200
        assert same_name_ok.json()["description"] == "tall yellow tower crane"

        # Seed a historical task whose frozen snapshot references tid1 ("履带挖掘机")
        db: Database = app.state.database
        now = utc_now()
        with db.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO endpoints (
                    endpoint_id, name, base_url, model, mode, parser_profile, created_at, updated_at
                )
                VALUES ('ep_hist', 'hist-node', 'http://127.0.0.1:9000/v1', 'm', 'DETECTION',
                        'json_bbox', ?, ?)
                """,
                (now, now),
            )
            ep_row = dict(
                conn.execute("SELECT * FROM endpoints WHERE endpoint_id = 'ep_hist'").fetchone()
            )
            targets_for_task = get_targets_by_ids(conn, [tid1])

        snapshot = build_task_snapshot(
            mode="DETECTION",
            frame_interval_sec=2.0,
            tile_mode="FULL",
            tile_overlap=0.15,
            batch_size=8,
            endpoints=[ep_row],
            targets=targets_for_task,
            blank_filter={},
            dedup={},
            guardrails={},
            max_retries=2,
            endpoint_cooldown_sec=60,
        )
        sm = TaskStateMachine(app.state.config, db)
        task = sm.create_task(
            name="历史任务快照测试",
            snapshot=snapshot,
            endpoint_ids=["ep_hist"],
            allow_mixed_endpoints=False,
            estimated_requests=1,
            video_paths=[Path("/readonly/drone.mp4")],
        )
        task_id = task["task_id"]

        with db.write_tx() as conn:
            video_id = conn.execute(
                "SELECT video_id FROM videos WHERE task_id = ?", (task_id,)
            ).fetchone()["video_id"]
            conn.execute(
                """
                INSERT INTO frames (
                    frame_id, task_id, video_id, frame_index_in_video, file_name,
                    target_t_ms, width, height, preprocess_status, inference_status,
                    created_at, updated_at
                )
                VALUES (1, ?, ?, 0, 'abcd1234_1_t1000.jpg', 1000, 1920, 1080, 'RETAINED',
                        'COMPLETE', ?, ?)
                """,
                (task_id, video_id, now, now),
            )
            conn.execute(
                """
                INSERT INTO frame_batches (
                    batch_id, task_id, frame_id, tile_index, batch_index, target_ids_json,
                    result_revision, is_active, status, endpoint_id, created_at, updated_at
                )
                VALUES (1, ?, 1, 0, 0, ?, 1, 1, 'SUCCEEDED', 'ep_hist', ?, ?)
                """,
                (task_id, json.dumps([tid1]), now, now),
            )
            conn.execute(
                """
                INSERT INTO target_view_judgments (
                    task_id, frame_id, tile_index, target_id, batch_id, result_revision,
                    status, reason, created_at
                )
                VALUES (?, 1, 0, ?, 1, 1, 'POSITIVE', NULL, ?)
                """,
                (task_id, tid1, now),
            )
            conn.execute(
                """
                INSERT INTO detections (
                    task_id, frame_id, tile_index, batch_id, result_revision, target_id,
                    x, y, w, h, confidence, touches_tile_edge, filtered_reason, endpoint_id,
                    created_at
                )
                VALUES (?, 1, 0, 1, 1, ?, 100.0, 200.0, 80.0, 60.0, 0.9, 0, NULL, 'ep_hist', ?)
                """,
                (task_id, tid1, now),
            )

        # Now rename and archive tid1 in the target library
        arch_res = client.put(
            f"/api/targets/{tid1}",
            json={"name": "旧型号挖掘机", "archived": True},
            headers=CSRF_HEADERS,
        )
        assert arch_res.status_code == 200
        assert arch_res.json()["archived"] is True
        assert arch_res.json()["target_id"] == tid1

        # Archived target is hidden from default list, visible with include_archived=true
        default_list = client.get("/api/targets").json()
        assert [item["target_id"] for item in default_list["items"]] == [target2["target_id"]]
        assert all(g["group_name"] != "工程机械" for g in default_list["groups"])

        with_archived = client.get("/api/targets?include_archived=true").json()
        assert {item["target_id"] for item in with_archived["items"]} == {
            tid1,
            target2["target_id"],
            null_target["target_id"],
        }

        # Creating a new target with an archived target's name still yields 409 (global UNIQUE)
        assert (
            client.post(
                "/api/targets",
                json={"name": "旧型号挖掘机"},
                headers=CSRF_HEADERS,
            ).status_code
            == 409
        )

        # Historical task snapshot and frame results MUST retain original name ("履带挖掘机")
        with db.read_snapshot() as conn:
            raw_snap = json.loads(
                conn.execute(
                    "SELECT snapshot_json FROM tasks WHERE task_id = ?", (task_id,)
                ).fetchone()["snapshot_json"]
            )
            assert raw_snap["targets"][0]["target_id"] == tid1
            assert raw_snap["targets"][0]["name"] == "履带挖掘机"

            detail = get_frame_detail(conn, task_id, 1)
            assert detail is not None
            assert detail["targets"][0]["name"] == "履带挖掘机"
            assert detail["targets"][0]["status"] == "PRESENT"
            assert detail["detections"][0]["target_name"] == "履带挖掘机"

            columns, rows = build_task_labels_csv_rows(conn, task_id)
            assert "履带挖掘机" in columns
            assert "旧型号挖掘机" not in columns
            assert rows[0]["履带挖掘机"] == "1"

        # Restore archived target -> visible in default list again with preserved fields
        restore_res = client.put(
            f"/api/targets/{tid1}",
            json={"archived": False},
            headers=CSRF_HEADERS,
        )
        assert restore_res.status_code == 200
        assert restore_res.json()["archived"] is False
        assert restore_res.json()["name"] == "旧型号挖掘机"
        restored_ids = {item["target_id"] for item in client.get("/api/targets").json()["items"]}
        assert tid1 in restored_ids


def test_m3_02_bulk_import_250_targets_performance_and_roundtrip(tmp_path: Path) -> None:
    app = _create_targets_test_app(tmp_path / "data_main")
    groups = [
        "工程机械",
        "交通工具",
        "电力设施",
        "建筑结构",
        "农林设备",
        "水域船只",
        "人员装备",
        "市政设施",
        "应急救援",
        "航空器具",
    ]
    csv_lines = ["name,group_name,description"]
    for idx in range(250):
        gname = groups[idx % len(groups)]
        cname = f"目标类别_{idx:03d}_无人机视角"
        desc = f"uav target {idx:03d}, alias-{idx}"
        csv_lines.append(f'{cname},{gname},"{desc}"')
    # Include UTF-8 BOM + CRLF line endings to test real-world Excel CSV
    bom_csv_bytes = ("\ufeff" + "\r\n".join(csv_lines) + "\r\n").encode("utf-8")

    with TestClient(app) as client:
        # 1. Dry-run preview via multipart/form-data + query param
        preview_res = client.post(
            "/api/targets/import?dry_run=true",
            files={"file": ("targets_250.csv", bom_csv_bytes, "text/csv")},
            headers=CSRF_HEADERS,
        )
        assert preview_res.status_code == 200
        preview = preview_res.json()
        assert preview["dry_run"] is True
        assert preview["committed"] is False
        assert preview["total_rows"] == 250
        assert preview["added_count"] == 250
        assert preview["updated_count"] == 0
        assert preview["conflict_count"] == 0
        assert preview["error_count"] == 0
        assert len(preview["added"]) == 250
        # Dry-run MUST leave database empty
        assert client.get("/api/targets").json()["total"] == 0

        # 2. Commit 250 targets in a single atomic transaction well under 1.0s
        started = time.perf_counter()
        commit_res = client.post(
            "/api/targets/import",
            files={"file": ("targets_250.csv", bom_csv_bytes, "text/csv")},
            data={"dry_run": "false", "mode": "skip"},
            headers=CSRF_HEADERS,
        )
        elapsed = time.perf_counter() - started
        assert commit_res.status_code == 200
        assert elapsed < 1.0, f"Importing 250 targets took {elapsed:.3f}s (must be < 1.0s)"
        report = commit_res.json()
        assert report["dry_run"] is False
        assert report["committed"] is True
        assert report["total_rows"] == 250
        assert report["added_count"] == 250
        assert report["conflict_count"] == 0
        assert report["error_count"] == 0

        listed = client.get("/api/targets").json()
        assert listed["total"] == 250
        assert len(listed["groups"]) == 10
        assert all(g["count"] == 25 for g in listed["groups"])
        # Quoted comma inside description survived intact
        sample_item = next(
            item for item in listed["items"] if item["name"] == "目标类别_000_无人机视角"
        )
        assert sample_item["description"] == "uav target 000, alias-0"

        # 3. Export CSV contract check (UTF-8, Content-Disposition, LF-only, exact header)
        export_res = client.get("/api/targets/export")
        assert export_res.status_code == 200
        assert export_res.headers["content-type"].lower() == "text/csv; charset=utf-8"
        assert (
            export_res.headers["content-disposition"]
            == 'attachment; filename="targets.csv"'
        )
        export_bytes = export_res.content
        assert b"\r\n" not in export_bytes
        export_text = export_bytes.decode("utf-8")
        exported_rows = list(csv.reader(io.StringIO(export_text, newline="")))
        assert exported_rows[0] == ["target_id", "name", "group_name", "description", "archived"]
        assert len(exported_rows) == 251
        assert all(row[4] == "0" for row in exported_rows[1:])

        # Re-importing exported CSV into same DB with mode=skip reports all 250 as DB conflicts
        reimport_skip = client.post(
            "/api/targets/import",
            files={"file": ("targets.csv", export_bytes, "text/csv")},
            data={"mode": "skip"},
            headers=CSRF_HEADERS,
        ).json()
        assert reimport_skip["added_count"] == 0
        assert reimport_skip["conflict_count"] == 250
        assert all(
            c["reason"] == "DUPLICATE_IN_DB" and c["existing_target_id"].startswith("t_")
            for c in reimport_skip["conflicts"]
        )

    # 4. Full roundtrip: import exact exported CSV into a completely fresh DB
    app2 = _create_targets_test_app(tmp_path / "data_roundtrip")
    with TestClient(app2) as client2:
        rt_res = client2.post(
            "/api/targets/import",
            files={"file": ("targets.csv", export_bytes, "text/csv")},
            headers=CSRF_HEADERS,
        )
        assert rt_res.status_code == 200
        rt_report = rt_res.json()
        assert rt_report["added_count"] == 250
        assert rt_report["conflict_count"] == 0
        assert rt_report["error_count"] == 0

        items2 = client2.get("/api/targets").json()["items"]
        assert len(items2) == 250
        expected_triples = [(r[1], r[2], r[3]) for r in exported_rows[1:]]
        actual_triples = [(i["name"], i["group_name"], i["description"]) for i in items2]
        assert actual_triples == expected_triples


def test_m3_02_import_conflict_modes_txt_headerless_and_invalid_utf8(tmp_path: Path) -> None:
    app = _create_targets_test_app(tmp_path / "data")
    with TestClient(app) as client:
        # Seed 1 existing target
        existing = client.post(
            "/api/targets",
            json={
                "name": "挖掘机",
                "group_name": "工程机械",
                "description": "original excavator",
            },
            headers=CSRF_HEADERS,
        ).json()
        orig_id = existing["target_id"]
        orig_created = existing["created_at"]

        # Mixed TXT: comments, blank lines, single name, tab-separated, comma-separated,
        # DB duplicate, intra-file duplicate, and empty-name error row.
        txt_payload = "\n".join(
            [
                "# 无人机目标清单注释行",
                "",
                "挖掘机\t重型机械\tupdated excavator",
                "推土机\t工程机械\tbulldozer",
                "推土机\t工程机械\tduplicate inside file",
                "吊车,建筑设备,\"mobile crane, white\"",
                "独立单列目标",
                ",缺失名称分组,bad row",
            ]
        )

        # (A) mode="error": reports conflicts/errors and commits ZERO rows
        err_res = client.post(
            "/api/targets/import",
            json={
                "content": txt_payload,
                "format": "txt",
                "mode": "error",
                "dry_run": False,
            },
            headers=CSRF_HEADERS,
        )
        assert err_res.status_code == 200
        err_report = err_res.json()
        assert err_report["committed"] is False
        assert err_report["added_count"] == 0
        assert err_report["updated_count"] == 0
        assert err_report["conflict_count"] == 2
        assert err_report["error_count"] == 1
        reasons = {c["name"]: c["reason"] for c in err_report["conflicts"]}
        assert reasons == {"挖掘机": "DUPLICATE_IN_DB", "推土机": "DUPLICATE_IN_FILE"}
        db_conflict = next(c for c in err_report["conflicts"] if c["name"] == "挖掘机")
        assert db_conflict["existing_target_id"] == orig_id
        assert err_report["errors"][0]["reason"] == "EMPTY_NAME"
        # DB still has ONLY the 1 seeded target, unchanged
        after_err = client.get("/api/targets").json()["items"]
        assert len(after_err) == 1
        assert after_err[0]["description"] == "original excavator"

        # (B) mode="skip": inserts valid non-conflicting targets, skips DB + intra-file dupes
        skip_res = client.post(
            "/api/targets/import",
            json={
                "content": txt_payload,
                "format": "txt",
                "conflict_strategy": "skip",
                "dry_run": False,
            },
            headers=CSRF_HEADERS,
        )
        assert skip_res.status_code == 200
        skip_report = skip_res.json()
        assert skip_report["committed"] is True
        assert skip_report["total_rows"] == 6
        assert skip_report["added_count"] == 3
        assert skip_report["updated_count"] == 0
        assert skip_report["conflict_count"] == 2
        assert skip_report["error_count"] == 1
        added_names = {item["name"] for item in skip_report["added"]}
        assert added_names == {"推土机", "吊车", "独立单列目标"}

        by_name = {item["name"]: item for item in client.get("/api/targets").json()["items"]}
        assert by_name["吊车"]["description"] == "mobile crane, white"
        assert by_name["独立单列目标"]["group_name"] == "默认分组"
        assert by_name["挖掘机"]["description"] == "original excavator"

        # (C) mode="update": updates existing DB target while preserving immutable target_id,
        # and still flags intra-file duplicates in conflicts.
        update_csv = "\n".join(
            [
                "挖掘机,特种工程,heavy yellow excavator",
                "挖掘机,另一组,second occurrence in same file",
                "装载机,工程机械,wheel loader",
            ]
        )
        upd_res = client.post(
            "/api/targets/import",
            json={
                "content": update_csv,
                "format": "csv",
                "conflict_strategy": "update",
                "dry_run": False,
            },
            headers=CSRF_HEADERS,
        )
        assert upd_res.status_code == 200
        upd_report = upd_res.json()
        assert upd_report["committed"] is True
        assert upd_report["added_count"] == 1
        assert upd_report["updated_count"] == 1
        assert upd_report["conflict_count"] == 1
        assert upd_report["updated"][0]["target_id"] == orig_id
        assert upd_report["conflicts"][0]["reason"] == "DUPLICATE_IN_FILE"
        assert upd_report["conflicts"][0]["existing_target_id"] == orig_id

        by_name = {item["name"]: item for item in client.get("/api/targets").json()["items"]}
        assert by_name["挖掘机"]["target_id"] == orig_id
        assert by_name["挖掘机"]["created_at"] == orig_created
        assert by_name["挖掘机"]["group_name"] == "特种工程"
        assert by_name["挖掘机"]["description"] == "heavy yellow excavator"
        assert "装载机" in by_name

        # (D) mode="error" with ZERO conflicts commits cleanly
        clean_err_res = client.post(
            "/api/targets/import",
            json={"content": "压路机,工程机械,road roller", "format": "csv", "mode": "error"},
            headers=CSRF_HEADERS,
        )
        assert clean_err_res.status_code == 200
        assert clean_err_res.json()["committed"] is True
        assert clean_err_res.json()["added_count"] == 1

        # (E) Invalid non-UTF-8 uploads cleanly rejected with 400
        gbk_bytes = "名称,分组,描述\n挖掘机,工程机械,测试\n".encode("gbk")
        bad_gbk = client.post(
            "/api/targets/import",
            files={"file": ("gbk.csv", gbk_bytes, "text/csv")},
            headers=CSRF_HEADERS,
        )
        assert bad_gbk.status_code == 400

        bad_raw = client.post(
            "/api/targets/import",
            files={"file": ("corrupt.txt", b"\xff\xfe\x80\x81", "text/plain")},
            headers=CSRF_HEADERS,
        )
        assert bad_raw.status_code == 400

        # Invalid conflict_strategy -> 400
        bad_mode = client.post(
            "/api/targets/import",
            json={"content": "a", "mode": "overwrite"},
            headers=CSRF_HEADERS,
        )
        assert bad_mode.status_code == 400

        # Conflicting mode vs conflict_strategy -> 400
        mismatch_mode = client.post(
            "/api/targets/import",
            json={"content": "a", "mode": "skip", "conflict_strategy": "update"},
            headers=CSRF_HEADERS,
        )
        assert mismatch_mode.status_code == 400

        # Headerless UTF-8 BOM CSV with 1, 2, and 3 columns + TXT with header row
        headerless_bom_csv = (
            "\ufeff独行目标\n双列目标,自定义组\n三列目标,自定义组,three col desc\n"
        ).encode("utf-8")
        hl_res = client.post(
            "/api/targets/import?mode=skip&dry_run=false",
            files={"file": ("headerless.csv", headerless_bom_csv, "text/csv")},
            headers=CSRF_HEADERS,
        )
        assert hl_res.status_code == 200
        assert hl_res.json()["added_count"] == 3

        txt_with_header = "name\tgroup_name\tdescription\n带表头TXT目标\t农林设备\ttractor\n"
        th_res = client.post(
            "/api/targets/import",
            files={"file": ("list.txt", txt_with_header.encode("utf-8"), "text/plain")},
            data={"dry_run": "false"},
            headers=CSRF_HEADERS,
        )
        assert th_res.status_code == 200
        assert th_res.json()["added_count"] == 1
        assert th_res.json()["added"][0]["name"] == "带表头TXT目标"

        # Auto-format detection when comma line is followed by # comment line -> txt
        mixed_auto = "自动检测目标A,交通工具,auto a\n# comment line\n自动检测目标B\n"
        auto_res = client.post(
            "/api/targets/import",
            json={"content": mixed_auto, "format": "auto"},
            headers=CSRF_HEADERS,
        )
        assert auto_res.status_code == 200
        assert auto_res.json()["format"] == "txt"
        assert auto_res.json()["added_count"] == 2


def test_m3_03_group_filter_search_ordering_and_archive_toggle(tmp_path: Path) -> None:
    app = _create_targets_test_app(tmp_path / "data")
    with TestClient(app) as client:
        seed = [
            {"name": "重型卡车", "group_name": "交通工具", "description": "Heavy Truck 100%"},
            {"name": "小轿车", "group_name": "交通工具", "description": "sedan_car"},
            {"name": "挖掘机", "group_name": "工程机械", "description": "Yellow Excavator"},
            {"name": "推土机", "group_name": "工程机械", "description": "Bulldozer"},
            {"name": "废弃信号塔", "group_name": "电力设施", "description": "Old Pylon"},
        ]
        created = {}
        for item in seed:
            res = client.post("/api/targets", json=item, headers=CSRF_HEADERS)
            assert res.status_code == 201
            created[item["name"]] = res.json()

        # Archive one target in 电力设施 and one in 工程机械
        assert (
            client.put(
                f"/api/targets/{created['废弃信号塔']['target_id']}",
                json={"archived": True},
                headers=CSRF_HEADERS,
            ).status_code
            == 200
        )
        assert (
            client.put(
                f"/api/targets/{created['推土机']['target_id']}",
                json={"archived": True},
                headers=CSRF_HEADERS,
            ).status_code
            == 200
        )

        # Default list excludes archived, ordered by (group_name ASC, name ASC)
        res = client.get("/api/targets").json()
        pairs = [(item["group_name"], item["name"]) for item in res["items"]]
        assert pairs == sorted(pairs)
        assert len(pairs) == 3
        # Distinct groups excludes 电力设施 (0 active) and reports active count for 工程机械
        group_map = {g["group_name"]: g for g in res["groups"]}
        assert set(group_map.keys()) == {"交通工具", "工程机械"}
        assert group_map["交通工具"]["count"] == 2
        assert group_map["工程机械"]["count"] == 1
        assert group_map["工程机械"]["active_count"] == 1
        assert group_map["工程机械"]["archived_count"] == 1

        # Group filter narrows items while preserving full groups summary list
        by_group = client.get("/api/targets", params={"group_name": "交通工具"}).json()
        assert {item["name"] for item in by_group["items"]} == {"重型卡车", "小轿车"}
        assert len(by_group["groups"]) == 2

        # Case-insensitive search matches description & name and treats % and _ literally
        by_desc = client.get("/api/targets", params={"q": "excavator"}).json()
        assert [item["name"] for item in by_desc["items"]] == ["挖掘机"]

        by_percent = client.get("/api/targets", params={"q": "100%"}).json()
        assert [item["name"] for item in by_percent["items"]] == ["重型卡车"]

        by_underscore = client.get("/api/targets", params={"q": "sedan_car"}).json()
        assert [item["name"] for item in by_underscore["items"]] == ["小轿车"]

        by_name = client.get("/api/targets", params={"q": "卡车"}).json()
        assert [item["name"] for item in by_name["items"]] == ["重型卡车"]

        # include_archived=true reveals archived targets and groups, works with q + group_name
        all_res = client.get("/api/targets", params={"include_archived": "true"}).json()
        assert all_res["total"] == 5
        assert {g["group_name"] for g in all_res["groups"]} == {
            "交通工具",
            "工程机械",
            "电力设施",
        }

        arch_search = client.get(
            "/api/targets",
            params={"include_archived": "true", "group_name": "工程机械", "q": "DOZER"},
        ).json()
        assert [item["name"] for item in arch_search["items"]] == ["推土机"]

        # Export respects include_archived flag
        exp_active = list(
            csv.reader(io.StringIO(client.get("/api/targets/export").text, newline=""))
        )
        assert len(exp_active) == 4  # header + 3 active
        exp_all = list(
            csv.reader(
                io.StringIO(
                    client.get("/api/targets/export?include_archived=true").text,
                    newline="",
                )
            )
        )
        assert len(exp_all) == 6  # header + 5 total
        archived_col = {row[1]: row[4] for row in exp_all[1:]}
        assert archived_col["推土机"] == "1"
        assert archived_col["挖掘机"] == "0"


def test_m3_targets_frontend_hygiene_contract() -> None:
    raw_bytes = TARGETS_JS_PATH.read_bytes()
    assert b"\r\n" not in raw_bytes
    assert b"\r" not in raw_bytes
    text = raw_bytes.decode("utf-8")

    assert "export function mount(" in text
    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML"):
        assert forbidden not in text
    # Zero emoji / pictograph characters
    for ch in text:
        code = ord(ch)
        assert not (
            0x1F300 <= code <= 0x1FAFF
            or 0x2600 <= code <= 0x27BF
        ), f"Unexpected emoji/symbol U+{code:04X} in targets.js"
