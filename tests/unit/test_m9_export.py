"""Unit, contract, and API tests for M9 dual-mode snapshot export (C-08, C-10, C-14, M9-01..06)."""

from __future__ import annotations

import csv
import errno
import importlib.util
import json
import os
import stat
import sys
import threading
import time
from collections import namedtuple
from pathlib import Path
from typing import Any
from zipfile import ZipFile

import httpx
import pytest
from fastapi import FastAPI
from PIL import Image

from frame_labeler import SERVICE_NAME
from frame_labeler.api.routes.exports import router as exports_router
from frame_labeler.api.routes.tasks import router as tasks_router
from frame_labeler.config import Config, utc_now
from frame_labeler.db.connection import Database
from frame_labeler.db.migrations import migrate
from frame_labeler.db.repositories import set_setting
from frame_labeler.export.planner import (
    SPLIT_ALGORITHM_VERSION,
    ExportIntegrityError,
    ExportOptions,
    acquire_export_lock,
    frame_file_name,
    run_task_export,
)
from frame_labeler.scheduler.engine import TaskEngine
from frame_labeler.security.csrf import CSRFMiddleware

ROOT = Path(__file__).resolve().parents[2]
PHASE0_SCRIPT = ROOT / "scripts/phase0_verify_cvat_pack.py"

CSRF_HEADERS = {
    "Origin": "http://testserver",
    "X-Requested-With": SERVICE_NAME,
}

_DiskUsage = namedtuple("_DiskUsage", ["total", "used", "free"])

# Deterministic video SHA-256 fixtures:
# int("00000001", 16) % 10 == 1 (< 8 -> train)
# int("00000008", 16) % 10 == 8 (>= 8 -> val)
SHA_TRAIN = "00000001" + "a" * 56
SHA_VAL = "00000008" + "b" * 56


@pytest.fixture(scope="module")
def phase0():
    spec = importlib.util.spec_from_file_location("phase0_verify_cvat_pack_m9", PHASE0_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setitem(sys.modules, spec.name, module)
        spec.loader.exec_module(module)
        yield module


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def _create_immutable_jpeg(path: Path, size: tuple[int, int] = (128, 96), color=(60, 90, 120)):
    path.parent.mkdir(parents=True, exist_ok=True)
    with Image.new("RGB", size, color) as img:
        img.save(path, format="JPEG", quality=90)
    os.chmod(path, 0o444)
    return path


def _build_test_app(tmp_path: Path) -> tuple[FastAPI, Config, Database]:
    config = Config(data_dir=tmp_path / "data")
    config.prepare_directories()
    database = Database(config.database_path)
    migrate(database)
    with database.write_tx() as conn:
        set_setting(conn, "min_free_disk_gb", 0.001)

    engine = TaskEngine(config, database)
    app = FastAPI()
    app.state.config = config
    app.state.database = database
    app.state.task_engine = engine
    app.state.active_exports = {}
    app.state.active_exports_lock = threading.Lock()
    app.state.enospc = False
    app.add_middleware(CSRFMiddleware)
    app.include_router(tasks_router)
    app.include_router(exports_router)
    return app, config, database


def _seed_endpoint(
    conn,
    *,
    endpoint_id: str = "ep_1",
    name: str = "node-wevis-1",
    mode: str = "DETECTION",
    parser_profile: str = "wevisone_token",
) -> dict[str, Any]:
    now = utc_now()
    conn.execute(
        """
        INSERT INTO endpoints (
            endpoint_id, name, base_url, model, mode, parser_profile,
            max_concurrency, timeout_sec, max_image_edge, config_version,
            enabled, archived, created_at, updated_at
        )
        VALUES (?, ?, 'http://127.0.0.1:8000/v1', 'WeVisOne-VL-4B', ?, ?, 4, 60, 0, 1, 1, 0, ?, ?)
        """,
        (endpoint_id, name, mode, parser_profile, now, now),
    )
    return {
        "endpoint_id": endpoint_id,
        "name": name,
        "base_url": "http://127.0.0.1:8000/v1",
        "model": "WeVisOne-VL-4B",
        "mode": mode,
        "parser_profile": parser_profile,
        "max_image_edge": 0,
        "config_version": 1,
    }


def _seed_task(
    conn,
    *,
    task_id: str,
    name: str,
    mode: str,
    tile_mode: str,
    targets: list[dict[str, str]],
    endpoints: list[dict[str, Any]],
    status: str = "COMPLETED",
) -> None:
    now = utc_now()
    snapshot = {
        "schema_version": 2,
        "plan_version": 1,
        "mode": mode,
        "frame_interval_sec": 2.0,
        "tile_mode": tile_mode,
        "tile_overlap": 0.15,
        "batch_size": 8,
        "endpoints": endpoints,
        "targets": targets,
        "batch_plan": [
            {
                "batch_index": 0,
                "group_name": "默认分组",
                "target_ids": [t["target_id"] for t in targets],
                "added_in_plan_version": 1,
            }
        ],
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
            name,
            status,
            json.dumps(snapshot, ensure_ascii=False),
            json.dumps([ep["endpoint_id"] for ep in endpoints]),
            now,
            now,
        ),
    )


def _seed_video(
    conn,
    *,
    video_id: str,
    task_id: str,
    sort_order: int,
    source_path: str,
    sha256: str,
) -> None:
    now = utc_now()
    conn.execute(
        """
        INSERT INTO videos (
            video_id, task_id, sort_order, source_path, sha256, status,
            created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, 'DONE', ?, ?)
        """,
        (video_id, task_id, sort_order, source_path, sha256, now, now),
    )


def _seed_frame(
    conn,
    config: Config,
    *,
    task_id: str,
    video_id: str,
    video_sha256: str,
    frame_id: int,
    frame_index_in_video: int,
    target_t_ms: int,
    actual_pts_ms: int | None,
    width: int = 128,
    height: int = 96,
    preprocess_status: str = "RETAINED",
    deleted_by_user: int = 0,
    create_file: bool = True,
) -> str:
    now = utc_now()
    fname = frame_file_name(video_sha256, frame_id, target_t_ms)
    if create_file:
        _create_immutable_jpeg(config.frames_dir / task_id / fname, size=(width, height))
    conn.execute(
        """
        INSERT INTO frames (
            frame_id, task_id, video_id, frame_index_in_video, file_name,
            target_t_ms, actual_pts_ms, width, height, preprocess_status,
            inference_status, result_revision, deleted_by_user, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'COMPLETE', 1, ?, ?, ?)
        """,
        (
            frame_id,
            task_id,
            video_id,
            frame_index_in_video,
            fname,
            target_t_ms,
            actual_pts_ms,
            width,
            height,
            preprocess_status,
            deleted_by_user,
            now,
            now,
        ),
    )
    return fname


def _seed_batch(
    conn,
    *,
    task_id: str,
    frame_id: int,
    tile_index: int = 0,
    batch_index: int = 0,
    target_ids: list[str],
    endpoint_id: str = "ep_1",
    actual_model: str = "WeVisOne-VL-4B",
    actual_parser_profile: str = "wevisone_token",
    status: str = "SUCCEEDED",
    result_revision: int = 1,
    is_active: int = 1,
) -> int:
    now = utc_now()
    cur = conn.execute(
        """
        INSERT INTO frame_batches (
            task_id, frame_id, tile_index, batch_index, target_ids_json,
            result_revision, is_active, lease_version, endpoint_id,
            actual_model, actual_parser_profile, status, retry_count,
            reclaim_count, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, 0, 0, ?, ?)
        """,
        (
            task_id,
            frame_id,
            tile_index,
            batch_index,
            json.dumps(target_ids),
            result_revision,
            is_active,
            endpoint_id,
            actual_model,
            actual_parser_profile,
            status,
            now,
            now,
        ),
    )
    return int(cur.lastrowid)


def _seed_judgment(
    conn,
    *,
    task_id: str,
    frame_id: int,
    tile_index: int,
    target_id: str,
    batch_id: int,
    status: str,
    reason: str | None = None,
    result_revision: int = 1,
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
    conn,
    *,
    task_id: str,
    frame_id: int,
    tile_index: int,
    batch_id: int,
    target_id: str,
    xywh: tuple[float, float, float, float],
    endpoint_id: str = "ep_1",
    filtered_reason: str | None = None,
    suppressed_by: int | None = None,
    result_revision: int = 1,
) -> int:
    x, y, w, h = xywh
    cur = conn.execute(
        """
        INSERT INTO detections (
            task_id, frame_id, tile_index, batch_id, result_revision, target_id,
            x, y, w, h, filtered_reason, suppressed_by, endpoint_id, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
            filtered_reason,
            suppressed_by,
            endpoint_id,
            utc_now(),
        ),
    )
    return int(cur.lastrowid)


@pytest.mark.asyncio
async def test_c08_filtered_only_dual_mode_active_only_and_phase0_contract(
    tmp_path: Path, phase0: Any
) -> None:
    app, config, db = _build_test_app(tmp_path)
    targets = [
        {"target_id": "t_exc", "name": "挖掘机", "group_name": "机械", "description": ""},
        {"target_id": "t_crane", "name": "塔吊", "group_name": "机械", "description": ""},
        {"target_id": "t_zero", "name": "未命中目标", "group_name": "其他", "description": ""},
    ]
    tids = [t["target_id"] for t in targets]

    with db.write_tx() as conn:
        ep = _seed_endpoint(conn, endpoint_id="ep_1", name="node-5090d2")
        _seed_task(
            conn,
            task_id="task_c08",
            name="C-08 导出测试",
            mode="DETECTION",
            tile_mode="FULL",
            targets=targets,
            endpoints=[ep],
        )
        _seed_video(
            conn,
            video_id="vid_1",
            task_id="task_c08",
            sort_order=0,
            source_path="/videos/site_a/flight.mp4",
            sha256=SHA_TRAIN,
        )

        # Frame 1: Complete multi-target + superseded inactive batch + suppressed NMS box
        f1 = _seed_frame(
            conn,
            config,
            task_id="task_c08",
            video_id="vid_1",
            video_sha256=SHA_TRAIN,
            frame_id=1,
            frame_index_in_video=0,
            target_t_ms=1000,
            actual_pts_ms=1012,
        )
        # Superseded inactive batch claiming t_zero was POSITIVE (MUST BE IGNORED!)
        old_b = _seed_batch(
            conn,
            task_id="task_c08",
            frame_id=1,
            target_ids=tids,
            result_revision=1,
            is_active=0,
            actual_parser_profile="legacy_parser",
        )
        _seed_judgment(
            conn,
            task_id="task_c08",
            frame_id=1,
            tile_index=0,
            target_id="t_zero",
            batch_id=old_b,
            status="POSITIVE",
            result_revision=1,
        )
        _seed_detection(
            conn,
            task_id="task_c08",
            frame_id=1,
            tile_index=0,
            batch_id=old_b,
            target_id="t_zero",
            xywh=(10, 10, 20, 20),
            result_revision=1,
        )
        # Active batch on Frame 1
        b1 = _seed_batch(
            conn,
            task_id="task_c08",
            frame_id=1,
            target_ids=tids,
            result_revision=2,
            is_active=1,
            actual_parser_profile="wevisone_token",
        )
        _seed_judgment(
            conn,
            task_id="task_c08",
            frame_id=1,
            tile_index=0,
            target_id="t_exc",
            batch_id=b1,
            status="POSITIVE",
            result_revision=2,
        )
        _seed_judgment(
            conn,
            task_id="task_c08",
            frame_id=1,
            tile_index=0,
            target_id="t_crane",
            batch_id=b1,
            status="POSITIVE",
            result_revision=2,
        )
        _seed_judgment(
            conn,
            task_id="task_c08",
            frame_id=1,
            tile_index=0,
            target_id="t_zero",
            batch_id=b1,
            status="NEGATIVE",
            result_revision=2,
        )
        winner_id = _seed_detection(
            conn,
            task_id="task_c08",
            frame_id=1,
            tile_index=0,
            batch_id=b1,
            target_id="t_exc",
            xywh=(12.0, 14.0, 30.0, 24.0),
            result_revision=2,
        )
        # Suppressed box MUST NOT be exported
        _seed_detection(
            conn,
            task_id="task_c08",
            frame_id=1,
            tile_index=0,
            batch_id=b1,
            target_id="t_exc",
            xywh=(13.0, 15.0, 28.0, 22.0),
            suppressed_by=winner_id,
            result_revision=2,
        )
        _seed_detection(
            conn,
            task_id="task_c08",
            frame_id=1,
            tile_index=0,
            batch_id=b1,
            target_id="t_crane",
            xywh=(70.0, 10.0, 25.0, 60.0),
            result_revision=2,
        )

        # Frame 2 (C-08): t_exc valid box, t_crane FILTERED_ONLY:TOO_SMALL, actual_pts_ms=None
        f2 = _seed_frame(
            conn,
            config,
            task_id="task_c08",
            video_id="vid_1",
            video_sha256=SHA_TRAIN,
            frame_id=2,
            frame_index_in_video=1,
            target_t_ms=3000,
            actual_pts_ms=None,
        )
        b2 = _seed_batch(
            conn,
            task_id="task_c08",
            frame_id=2,
            target_ids=tids,
            actual_parser_profile="wevisone_token",
        )
        _seed_judgment(
            conn,
            task_id="task_c08",
            frame_id=2,
            tile_index=0,
            target_id="t_exc",
            batch_id=b2,
            status="POSITIVE",
        )
        _seed_judgment(
            conn,
            task_id="task_c08",
            frame_id=2,
            tile_index=0,
            target_id="t_crane",
            batch_id=b2,
            status="UNJUDGED",
            reason="FILTERED_ONLY:TOO_SMALL",
        )
        _seed_judgment(
            conn,
            task_id="task_c08",
            frame_id=2,
            tile_index=0,
            target_id="t_zero",
            batch_id=b2,
            status="NEGATIVE",
        )
        _seed_detection(
            conn,
            task_id="task_c08",
            frame_id=2,
            tile_index=0,
            batch_id=b2,
            target_id="t_exc",
            xywh=(20.0, 20.0, 40.0, 30.0),
        )
        # Filtered box MUST NOT be exported
        _seed_detection(
            conn,
            task_id="task_c08",
            frame_id=2,
            tile_index=0,
            batch_id=b2,
            target_id="t_crane",
            xywh=(5.0, 5.0, 4.0, 4.0),
            filtered_reason="TOO_SMALL",
        )

        # Frame 3: deleted_by_user=1 -> MUST be excluded and counted
        _seed_frame(
            conn,
            config,
            task_id="task_c08",
            video_id="vid_1",
            video_sha256=SHA_TRAIN,
            frame_id=3,
            frame_index_in_video=2,
            target_t_ms=5000,
            actual_pts_ms=5000,
            deleted_by_user=1,
        )
        # Frame 4: all NEGATIVE -> MUST be excluded
        _seed_frame(
            conn,
            config,
            task_id="task_c08",
            video_id="vid_1",
            video_sha256=SHA_TRAIN,
            frame_id=4,
            frame_index_in_video=3,
            target_t_ms=7000,
            actual_pts_ms=7000,
        )
        b4 = _seed_batch(conn, task_id="task_c08", frame_id=4, target_ids=tids)
        for tid in tids:
            _seed_judgment(
                conn,
                task_id="task_c08",
                frame_id=4,
                tile_index=0,
                target_id=tid,
                batch_id=b4,
                status="NEGATIVE",
            )
        # Frame 5: MISSING_FILE -> MUST be excluded
        _seed_frame(
            conn,
            config,
            task_id="task_c08",
            video_id="vid_1",
            video_sha256=SHA_TRAIN,
            frame_id=5,
            frame_index_in_video=4,
            target_t_ms=9000,
            actual_pts_ms=9000,
            preprocess_status="MISSING_FILE",
            create_file=False,
        )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 1. CVAT_PREANNOTATION (default)
        resp = await client.post(
            "/api/tasks/task_c08/exports",
            headers=CSRF_HEADERS,
            json={"mode": "CVAT_PREANNOTATION", "omit_zero_hit": True, "split_mode": "NONE"},
        )
        assert resp.status_code == 201, resp.text
        pre = resp.json()
        assert pre["frame_count"] == 2
        assert pre["incomplete_frame_count"] == 1
        assert pre["deleted_frame_count"] == 1
        assert pre["box_count"] == 3  # 2 on f1 (suppressed excluded) + 1 on f2 (filtered excluded)
        assert pre["cvat_roundtrip"] == "UNVERIFIED"
        assert "UNVERIFIED" in pre["readme_text"]

        pre_dir = Path(pre["export_dir"])
        # Cross-verify against frozen Phase 0 static verifier & YOLO roundtrip comparator!
        assert phase0.verify_cvat_pack_static(pre_dir) == {
            "ok": True,
            "errors": [],
            "frame_count": 2,
        }
        rt = phase0.compare_cvat_roundtrip(pre_dir, pre_dir / "cvat_yolo_ultralytics.zip")
        assert rt["ok"] is True

        labels = {row["file_name"]: row for row in _read_csv(pre_dir / "labels.csv")}
        assert set(labels) == {f1, f2}
        assert labels[f1]["挖掘机"] == "1"
        assert labels[f1]["塔吊"] == "1"
        assert labels[f1]["partial_coverage"] == "0"
        assert labels[f2]["挖掘机"] == "1"
        assert labels[f2]["塔吊"] == ""  # C-08: NEVER "0"!
        assert labels[f2]["partial_coverage"] == "0"
        assert "未命中目标" not in labels[f1]

        sources = {row["file_name"]: row for row in _read_csv(pre_dir / "sources.csv")}
        assert sources[f1]["actual_pts_ms"] == "1012"
        assert sources[f2]["actual_pts_ms"] == ""
        assert json.loads(sources[f1]["model_nodes"]) == ["node-5090d2"]
        assert json.loads(sources[f1]["parser_versions"]) == ["wevisone_token"]
        assert "legacy_parser" not in sources[f1]["parser_versions"]

        review_rows = _read_csv(pre_dir / "incomplete_review.csv")
        assert review_rows == [
            {
                "file_name": f2,
                "target_id": "t_crane",
                "target_name": "塔吊",
                "view_index": "0",
                "reason": "FILTERED_ONLY:TOO_SMALL",
            }
        ]

        class_map = _read_json(pre_dir / "class_map.json")
        assert class_map["split_algorithm_version"] == SPLIT_ALGORITHM_VERSION
        assert class_map["omitted_zero_hit_targets"] == [
            {"target_id": "t_zero", "name": "未命中目标"}
        ]
        assert class_map["exported_classes"] == [
            {"yolo_class_id": 0, "coco_category_id": 1, "target_id": "t_exc", "name": "挖掘机"},
            {"yolo_class_id": 1, "coco_category_id": 2, "target_id": "t_crane", "name": "塔吊"},
        ]
        yaml_bytes = (pre_dir / "yolo" / "data.yaml").read_bytes()
        assert "挖掘机".encode("utf-8") in yaml_bytes
        assert b"\\u" not in yaml_bytes
        with ZipFile(pre_dir / "cvat_yolo_ultralytics.zip") as archive:
            assert archive.testzip() is None
            assert set(archive.namelist()) == {
                "data.yaml",
                "train.txt",
                f"images/train/{f1}",
                f"images/train/{f2}",
                f"labels/train/{Path(f1).stem}.txt",
                f"labels/train/{Path(f2).stem}.txt",
            }
        # Multi-target frame f1 is exported exactly once under images/
        assert sorted(p.name for p in (pre_dir / "images").iterdir()) == sorted([f1, f2])

        # Permissions check: metadata 0o444, dirs 0o755, source frames untouched 0o444
        assert stat.S_IMODE(pre_dir.stat().st_mode) == 0o755
        assert stat.S_IMODE((pre_dir / "images").stat().st_mode) == 0o755
        assert stat.S_IMODE((pre_dir / "labels.csv").stat().st_mode) == 0o444
        assert stat.S_IMODE((pre_dir / "annotations_coco.json").stat().st_mode) == 0o444
        assert stat.S_IMODE((pre_dir / "cvat_yolo_ultralytics.zip").stat().st_mode) == 0o444
        assert stat.S_IMODE((pre_dir / "export_manifest.json").stat().st_mode) == 0o444
        assert stat.S_IMODE((config.frames_dir / "task_c08" / f1).stat().st_mode) == 0o444

        # 2. STRICT_COMPLETE MUST EXCLUDE Frame 2 (C-08)!
        resp_strict = await client.post(
            "/api/tasks/task_c08/exports",
            headers=CSRF_HEADERS,
            json={"mode": "STRICT_COMPLETE", "omit_zero_hit": True, "split_mode": "NONE"},
        )
        assert resp_strict.status_code == 201, resp_strict.text
        strict = resp_strict.json()
        assert strict["frame_count"] == 1
        assert strict["incomplete_frame_count"] == 0
        assert strict["deleted_frame_count"] == 1
        assert strict["artifacts"]["incomplete_review_csv"] is None
        strict_dir = Path(strict["export_dir"])
        assert not (strict_dir / "incomplete_review.csv").exists()
        assert {p.name for p in (strict_dir / "images").iterdir()} == {f1}
        assert "用于训练前仍需人工复核或 CVAT 精修" in strict["readme_text"]
        assert phase0.verify_cvat_pack_static(strict_dir) == {
            "ok": True,
            "errors": [],
            "frame_count": 1,
        }

    db.close()


@pytest.mark.asyncio
async def test_c10_grid_2x2_partial_coverage_and_missing_views(
    tmp_path: Path, phase0: Any
) -> None:
    app, config, db = _build_test_app(tmp_path)
    targets = [
        {"target_id": "t_a", "name": "车辆", "group_name": "交通", "description": ""},
        {"target_id": "t_b", "name": "塔吊", "group_name": "机械", "description": ""},
    ]
    tids = ["t_a", "t_b"]

    with db.write_tx() as conn:
        ep = _seed_endpoint(conn)
        _seed_task(
            conn,
            task_id="task_c10",
            name="C-10 2x2 网格测试",
            mode="DETECTION",
            tile_mode="GRID_2X2",
            targets=targets,
            endpoints=[ep],
        )
        _seed_video(
            conn,
            video_id="vid_1",
            task_id="task_c10",
            sort_order=0,
            source_path="/videos/grid.mp4",
            sha256=SHA_TRAIN,
        )

        # Frame 1 (C-10 case 2): t_a has 1 POSITIVE + 1 UNJUDGED(TIMEOUT) + 2 NEGATIVE;
        # t_b has 3 NEGATIVE + 1 MISSING_VIEW (tile 3 omitted)
        f1 = _seed_frame(
            conn,
            config,
            task_id="task_c10",
            video_id="vid_1",
            video_sha256=SHA_TRAIN,
            frame_id=1,
            frame_index_in_video=0,
            target_t_ms=500,
            actual_pts_ms=500,
        )
        for tile_idx in range(4):
            bid = _seed_batch(
                conn,
                task_id="task_c10",
                frame_id=1,
                tile_index=tile_idx,
                target_ids=tids,
                status="FAILED" if tile_idx == 1 else "SUCCEEDED",
            )
            if tile_idx == 0:
                _seed_judgment(
                    conn,
                    task_id="task_c10",
                    frame_id=1,
                    tile_index=0,
                    target_id="t_a",
                    batch_id=bid,
                    status="POSITIVE",
                )
                _seed_detection(
                    conn,
                    task_id="task_c10",
                    frame_id=1,
                    tile_index=0,
                    batch_id=bid,
                    target_id="t_a",
                    xywh=(10.0, 10.0, 20.0, 20.0),
                )
                _seed_judgment(
                    conn,
                    task_id="task_c10",
                    frame_id=1,
                    tile_index=0,
                    target_id="t_b",
                    batch_id=bid,
                    status="NEGATIVE",
                )
            elif tile_idx == 1:
                _seed_judgment(
                    conn,
                    task_id="task_c10",
                    frame_id=1,
                    tile_index=1,
                    target_id="t_a",
                    batch_id=bid,
                    status="UNJUDGED",
                    reason="TIMEOUT",
                )
                _seed_judgment(
                    conn,
                    task_id="task_c10",
                    frame_id=1,
                    tile_index=1,
                    target_id="t_b",
                    batch_id=bid,
                    status="NEGATIVE",
                )
            elif tile_idx == 2:
                _seed_judgment(
                    conn,
                    task_id="task_c10",
                    frame_id=1,
                    tile_index=2,
                    target_id="t_a",
                    batch_id=bid,
                    status="NEGATIVE",
                )
                _seed_judgment(
                    conn,
                    task_id="task_c10",
                    frame_id=1,
                    tile_index=2,
                    target_id="t_b",
                    batch_id=bid,
                    status="NEGATIVE",
                )
            else:
                # tile 3: t_a NEGATIVE, t_b intentionally MISSING ROW -> MISSING_VIEW
                _seed_judgment(
                    conn,
                    task_id="task_c10",
                    frame_id=1,
                    tile_index=3,
                    target_id="t_a",
                    batch_id=bid,
                    status="NEGATIVE",
                )

        # Frame 2 (C-10 case 1 only): 3 NEGATIVE + 1 MISSING_VIEW on t_a -> 0 hits
        _seed_frame(
            conn,
            config,
            task_id="task_c10",
            video_id="vid_1",
            video_sha256=SHA_TRAIN,
            frame_id=2,
            frame_index_in_video=1,
            target_t_ms=1500,
            actual_pts_ms=1500,
        )
        for tile_idx in range(4):
            bid = _seed_batch(
                conn, task_id="task_c10", frame_id=2, tile_index=tile_idx, target_ids=tids
            )
            if tile_idx < 3:
                _seed_judgment(
                    conn,
                    task_id="task_c10",
                    frame_id=2,
                    tile_index=tile_idx,
                    target_id="t_a",
                    batch_id=bid,
                    status="NEGATIVE",
                )
            _seed_judgment(
                conn,
                task_id="task_c10",
                frame_id=2,
                tile_index=tile_idx,
                target_id="t_b",
                batch_id=bid,
                status="NEGATIVE",
            )

        # Frame 3: Complete across all 4 tiles (t_a POSITIVE tile 0; t_b all NEGATIVE)
        f3 = _seed_frame(
            conn,
            config,
            task_id="task_c10",
            video_id="vid_1",
            video_sha256=SHA_TRAIN,
            frame_id=3,
            frame_index_in_video=2,
            target_t_ms=2500,
            actual_pts_ms=2500,
        )
        for tile_idx in range(4):
            bid = _seed_batch(
                conn, task_id="task_c10", frame_id=3, tile_index=tile_idx, target_ids=tids
            )
            _seed_judgment(
                conn,
                task_id="task_c10",
                frame_id=3,
                tile_index=tile_idx,
                target_id="t_a",
                batch_id=bid,
                status="POSITIVE" if tile_idx == 0 else "NEGATIVE",
            )
            if tile_idx == 0:
                _seed_detection(
                    conn,
                    task_id="task_c10",
                    frame_id=3,
                    tile_index=0,
                    batch_id=bid,
                    target_id="t_a",
                    xywh=(30.0, 30.0, 24.0, 18.0),
                )
            _seed_judgment(
                conn,
                task_id="task_c10",
                frame_id=3,
                tile_index=tile_idx,
                target_id="t_b",
                batch_id=bid,
                status="NEGATIVE",
            )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # Keep zero-hit t_b visible in labels.csv so we can assert t_b="" (never "0") on f1
        resp = await client.post(
            "/api/tasks/task_c10/exports",
            headers=CSRF_HEADERS,
            json={"mode": "CVAT_PREANNOTATION", "omit_zero_hit": False, "split_mode": "NONE"},
        )
        assert resp.status_code == 201, resp.text
        pre_dir = Path(resp.json()["export_dir"])
        assert phase0.verify_cvat_pack_static(pre_dir) == {
            "ok": True,
            "errors": [],
            "frame_count": 2,
        }

        labels = {row["file_name"]: row for row in _read_csv(pre_dir / "labels.csv")}
        assert set(labels) == {f1, f3}
        assert labels[f1]["车辆"] == "1"
        assert labels[f1]["塔吊"] == ""  # 3 NEGATIVE + 1 MISSING_VIEW -> empty, NEVER "0"
        assert labels[f1]["partial_coverage"] == "1"  # C-10!
        assert labels[f3]["partial_coverage"] == "0"
        assert labels[f3]["塔吊"] == "0"

        gaps = {
            (r["file_name"], r["target_id"], r["view_index"], r["reason"])
            for r in _read_csv(pre_dir / "incomplete_review.csv")
        }
        assert gaps == {
            (f1, "t_a", "1", "TIMEOUT"),
            (f1, "t_b", "3", "MISSING_VIEW"),
        }

        # Strict mode excludes Frame 1 and Frame 2, keeps only Frame 3
        resp_strict = await client.post(
            "/api/tasks/task_c10/exports",
            headers=CSRF_HEADERS,
            json={"mode": "STRICT_COMPLETE", "omit_zero_hit": True, "split_mode": "NONE"},
        )
        assert resp_strict.status_code == 201, resp_strict.text
        strict_dir = Path(resp_strict.json()["export_dir"])
        assert {p.name for p in (strict_dir / "images").iterdir()} == {f3}
        assert phase0.verify_cvat_pack_static(strict_dir) == {
            "ok": True,
            "errors": [],
            "frame_count": 1,
        }

    db.close()


@pytest.mark.asyncio
async def test_c14_concurrent_delete_409_during_active_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase0: Any
) -> None:
    app, config, db = _build_test_app(tmp_path)
    targets = [{"target_id": "t_a", "name": "挖掘机", "group_name": "机械", "description": ""}]
    with db.write_tx() as conn:
        ep = _seed_endpoint(conn)
        _seed_task(
            conn,
            task_id="task_lock",
            name="导出锁测试",
            mode="DETECTION",
            tile_mode="FULL",
            targets=targets,
            endpoints=[ep],
        )
        _seed_video(
            conn,
            video_id="vid_1",
            task_id="task_lock",
            sort_order=0,
            source_path="/videos/lock.mp4",
            sha256=SHA_TRAIN,
        )
        f1 = _seed_frame(
            conn,
            config,
            task_id="task_lock",
            video_id="vid_1",
            video_sha256=SHA_TRAIN,
            frame_id=1,
            frame_index_in_video=0,
            target_t_ms=100,
            actual_pts_ms=100,
        )
        b1 = _seed_batch(conn, task_id="task_lock", frame_id=1, target_ids=["t_a"])
        _seed_judgment(
            conn,
            task_id="task_lock",
            frame_id=1,
            tile_index=0,
            target_id="t_a",
            batch_id=b1,
            status="POSITIVE",
        )
        _seed_detection(
            conn,
            task_id="task_lock",
            frame_id=1,
            tile_index=0,
            batch_id=b1,
            target_id="t_a",
            xywh=(10.0, 10.0, 20.0, 20.0),
        )

    entered = threading.Event()
    release = threading.Event()

    import frame_labeler.export.writers as writers_mod

    orig_write_images = writers_mod.write_images

    def _paused_write_images(images_dir: Path, plan: Any) -> None:
        entered.set()
        assert release.wait(timeout=5.0)
        orig_write_images(images_dir, plan)

    monkeypatch.setattr(writers_mod, "write_images", _paused_write_images)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        import asyncio

        export_task = asyncio.create_task(
            client.post("/api/tasks/task_lock/exports", headers=CSRF_HEADERS, json={})
        )
        # Wait until the threadpool export has acquired active_exports and reached write_images
        assert await asyncio.to_thread(entered.wait, 5.0)
        assert app.state.active_exports.get("task_lock") == 1

        # While export holds active_exports["task_lock"], DELETE MUST return 409 & preserve frames
        del_resp = await client.delete("/api/tasks/task_lock", headers=CSRF_HEADERS)
        assert del_resp.status_code == 409
        assert (config.frames_dir / "task_lock" / f1).is_file()

        release.set()
        export_resp = await export_task
        assert export_resp.status_code == 201, export_resp.text
        assert "task_lock" not in app.state.active_exports
        assert phase0.verify_cvat_pack_static(Path(export_resp.json()["export_dir"]))["ok"]

        # Once export completes and lock releases, DELETE succeeds with 204
        del_after = await client.delete("/api/tasks/task_lock", headers=CSRF_HEADERS)
        assert del_after.status_code == 204

    db.close()


def test_c14_wal_snapshot_isolation_under_concurrent_review_delete(
    tmp_path: Path, phase0: Any
) -> None:
    app, config, db = _build_test_app(tmp_path)
    targets = [{"target_id": "t_a", "name": "挖掘机", "group_name": "机械", "description": ""}]
    frame_names: list[str] = []
    with db.write_tx() as conn:
        ep = _seed_endpoint(conn)
        _seed_task(
            conn,
            task_id="task_snap",
            name="快照一致性测试",
            mode="DETECTION",
            tile_mode="FULL",
            targets=targets,
            endpoints=[ep],
        )
        _seed_video(
            conn,
            video_id="vid_1",
            task_id="task_snap",
            sort_order=0,
            source_path="/videos/snap.mp4",
            sha256=SHA_TRAIN,
        )
        for idx in range(1, 4):
            fname = _seed_frame(
                conn,
                config,
                task_id="task_snap",
                video_id="vid_1",
                video_sha256=SHA_TRAIN,
                frame_id=idx,
                frame_index_in_video=idx - 1,
                target_t_ms=idx * 1000,
                actual_pts_ms=idx * 1000,
            )
            frame_names.append(fname)
            bid = _seed_batch(conn, task_id="task_snap", frame_id=idx, target_ids=["t_a"])
            _seed_judgment(
                conn,
                task_id="task_snap",
                frame_id=idx,
                tile_index=0,
                target_id="t_a",
                batch_id=bid,
                status="POSITIVE",
            )
            _seed_detection(
                conn,
                task_id="task_snap",
                frame_id=idx,
                tile_index=0,
                batch_id=bid,
                target_id="t_a",
                xywh=(10.0, 10.0, 20.0, 20.0),
            )

    pages_seen: list[list[int]] = []

    def _mutate_during_snapshot(page_index: int, page_frame_ids: list[int]) -> None:
        pages_seen.append(list(page_frame_ids))
        if page_index == 0:
            # Concurrent review delete committed AFTER WAL snapshot was pinned!
            with db.write_tx() as wconn:
                wconn.execute(
                    "UPDATE frames SET deleted_by_user = 1 WHERE frame_id = 3"
                )

    first = run_task_export(
        config=config,
        database=db,
        task_id="task_snap",
        active_exports=app.state.active_exports,
        export_lock=app.state.active_exports_lock,
        options=ExportOptions(page_size=1),
        on_snapshot_page=_mutate_during_snapshot,
    )
    assert pages_seen == [[1], [2], [3]]
    assert first.manifest["frame_count"] == 3
    assert first.manifest["deleted_frame_count"] == 0
    assert {p.name for p in (first.export_dir / "images").iterdir()} == set(frame_names)
    assert phase0.verify_cvat_pack_static(first.export_dir)["ok"]

    # Subsequent export sees the committed review delete
    second = run_task_export(
        config=config,
        database=db,
        task_id="task_snap",
        active_exports=app.state.active_exports,
        export_lock=app.state.active_exports_lock,
        options=ExportOptions(page_size=1),
    )
    assert second.manifest["frame_count"] == 2
    assert second.manifest["deleted_frame_count"] == 1
    assert {p.name for p in (second.export_dir / "images").iterdir()} == set(frame_names[:2])
    assert phase0.verify_cvat_pack_static(second.export_dir)["ok"]
    db.close()


@pytest.mark.asyncio
async def test_c14_crash_and_enospc_cleanup_staging_and_release_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, config, db = _build_test_app(tmp_path)
    targets = [{"target_id": "t_a", "name": "挖掘机", "group_name": "机械", "description": ""}]
    with db.write_tx() as conn:
        ep = _seed_endpoint(conn)
        _seed_task(
            conn,
            task_id="task_fail",
            name="崩溃清理测试",
            mode="DETECTION",
            tile_mode="FULL",
            targets=targets,
            endpoints=[ep],
        )
        _seed_video(
            conn,
            video_id="vid_1",
            task_id="task_fail",
            sort_order=0,
            source_path="/videos/fail.mp4",
            sha256=SHA_TRAIN,
        )
        _seed_frame(
            conn,
            config,
            task_id="task_fail",
            video_id="vid_1",
            video_sha256=SHA_TRAIN,
            frame_id=1,
            frame_index_in_video=0,
            target_t_ms=100,
            actual_pts_ms=100,
        )
        b1 = _seed_batch(conn, task_id="task_fail", frame_id=1, target_ids=["t_a"])
        _seed_judgment(
            conn,
            task_id="task_fail",
            frame_id=1,
            tile_index=0,
            target_id="t_a",
            batch_id=b1,
            status="POSITIVE",
        )
        _seed_detection(
            conn,
            task_id="task_fail",
            frame_id=1,
            tile_index=0,
            batch_id=b1,
            target_id="t_a",
            xywh=(10.0, 10.0, 20.0, 20.0),
        )

    # 1. Injected mid-export failure cleans up .staging-* and releases lock
    def _boom(staging_dir: Path, plan: Any) -> None:
        assert staging_dir.exists()
        assert app.state.active_exports.get("task_fail") == 1
        raise RuntimeError("simulated mid-export crash")

    with pytest.raises(RuntimeError, match="simulated mid-export crash"):
        run_task_export(
            config=config,
            database=db,
            task_id="task_fail",
            active_exports=app.state.active_exports,
            export_lock=app.state.active_exports_lock,
            on_before_publish=_boom,
        )
    assert list(config.exports_dir.iterdir()) == []
    assert "task_fail" not in app.state.active_exports

    # 1b. Corrupted staging artifact caught by self-check before atomic publish
    def _corrupt_staging(staging_dir: Path, plan: Any) -> None:
        (staging_dir / "yolo" / "data.yaml").write_text("broken\n", encoding="utf-8")

    with pytest.raises(ExportIntegrityError, match="Export self-check failed"):
        run_task_export(
            config=config,
            database=db,
            task_id="task_fail",
            active_exports=app.state.active_exports,
            export_lock=app.state.active_exports_lock,
            on_before_publish=_corrupt_staging,
        )
    assert list(config.exports_dir.iterdir()) == []
    assert "task_fail" not in app.state.active_exports

    # 2. ENOSPC during write_yolo_zip -> API returns 507, sets app.state.enospc=True, cleans staging
    import frame_labeler.export.yolo as yolo_mod

    def _raise_enospc(yolo_dir: Path, zip_path: Path) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(yolo_mod, "write_yolo_zip", _raise_enospc)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.post("/api/tasks/task_fail/exports", headers=CSRF_HEADERS, json={})
        assert resp.status_code == 507
        assert resp.json()["error_code"] == "ENOSPC"
        assert app.state.enospc is True
        assert list(config.exports_dir.iterdir()) == []
        assert "task_fail" not in app.state.active_exports

        # Subsequent delete works cleanly because export lock was released
        del_resp = await client.delete("/api/tasks/task_fail", headers=CSRF_HEADERS)
        assert del_resp.status_code == 204

    db.close()


@pytest.mark.asyncio
async def test_m9_03_and_04_zero_hit_toggle_subset_and_video_hash_split(
    tmp_path: Path, phase0: Any
) -> None:
    app, config, db = _build_test_app(tmp_path)
    targets = [
        {"target_id": "t_a", "name": "挖掘机", "group_name": "机械", "description": ""},
        {"target_id": "t_b", "name": "未命中类", "group_name": "机械", "description": ""},
        {"target_id": "t_c", "name": "塔吊", "group_name": "机械", "description": ""},
    ]
    tids = ["t_a", "t_b", "t_c"]

    with db.write_tx() as conn:
        ep = _seed_endpoint(conn)
        _seed_task(
            conn,
            task_id="task_split",
            name="分片与零命中测试",
            mode="DETECTION",
            tile_mode="FULL",
            targets=targets,
            endpoints=[ep],
        )
        _seed_video(
            conn,
            video_id="vid_train",
            task_id="task_split",
            sort_order=0,
            source_path="/videos/dir1/flight.mp4",
            sha256=SHA_TRAIN,
        )
        _seed_video(
            conn,
            video_id="vid_val",
            task_id="task_split",
            sort_order=1,
            source_path="/videos/dir2/flight.mp4",
            sha256=SHA_VAL,
        )

        # Two frames in vid_train (t_a hits), two frames in vid_val (t_c hits)
        for fid, vid, sha, hit_tid in (
            (1, "vid_train", SHA_TRAIN, "t_a"),
            (2, "vid_train", SHA_TRAIN, "t_a"),
            (3, "vid_val", SHA_VAL, "t_c"),
            (4, "vid_val", SHA_VAL, "t_c"),
        ):
            _seed_frame(
                conn,
                config,
                task_id="task_split",
                video_id=vid,
                video_sha256=sha,
                frame_id=fid,
                frame_index_in_video=fid,
                target_t_ms=fid * 500,
                actual_pts_ms=fid * 500,
            )
            bid = _seed_batch(conn, task_id="task_split", frame_id=fid, target_ids=tids)
            for tid in tids:
                _seed_judgment(
                    conn,
                    task_id="task_split",
                    frame_id=fid,
                    tile_index=0,
                    target_id=tid,
                    batch_id=bid,
                    status="POSITIVE" if tid == hit_tid else "NEGATIVE",
                )
            _seed_detection(
                conn,
                task_id="task_split",
                frame_id=fid,
                tile_index=0,
                batch_id=bid,
                target_id=hit_tid,
                xywh=(15.0, 15.0, 25.0, 25.0),
            )

        # Single-video task whose video SHA-256 hashes >= 8 (would normally be val)
        _seed_task(
            conn,
            task_id="task_single",
            name="单视频分片测试",
            mode="DETECTION",
            tile_mode="FULL",
            targets=[targets[0]],
            endpoints=[ep],
        )
        _seed_video(
            conn,
            video_id="vid_only",
            task_id="task_single",
            sort_order=0,
            source_path="/videos/only.mp4",
            sha256=SHA_VAL,
        )
        for fid in (10, 11):
            _seed_frame(
                conn,
                config,
                task_id="task_single",
                video_id="vid_only",
                video_sha256=SHA_VAL,
                frame_id=fid,
                frame_index_in_video=fid - 10,
                target_t_ms=fid * 100,
                actual_pts_ms=fid * 100,
            )
            bid = _seed_batch(conn, task_id="task_single", frame_id=fid, target_ids=["t_a"])
            _seed_judgment(
                conn,
                task_id="task_single",
                frame_id=fid,
                tile_index=0,
                target_id="t_a",
                batch_id=bid,
                status="POSITIVE",
            )
            _seed_detection(
                conn,
                task_id="task_single",
                frame_id=fid,
                tile_index=0,
                batch_id=bid,
                target_id="t_a",
                xywh=(10.0, 10.0, 20.0, 20.0),
            )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 1. Deterministic 8:2 hash split (run twice and compare)
        r1 = await client.post(
            "/api/tasks/task_split/exports",
            headers=CSRF_HEADERS,
            json={"split_mode": "VIDEO_HASH_80_20", "omit_zero_hit": True},
        )
        r2 = await client.post(
            "/api/tasks/task_split/exports",
            headers=CSRF_HEADERS,
            json={"split_mode": "VIDEO_HASH_80_20", "omit_zero_hit": True},
        )
        assert r1.status_code == 201 and r2.status_code == 201
        d1, d2 = Path(r1.json()["export_dir"]), Path(r2.json()["export_dir"])
        assert (d1 / "labels.csv").read_bytes() == (d2 / "labels.csv").read_bytes()
        assert (d1 / "annotations_coco_train.json").read_bytes() == (
            d2 / "annotations_coco_train.json"
        ).read_bytes()
        assert (d1 / "annotations_coco_val.json").read_bytes() == (
            d2 / "annotations_coco_val.json"
        ).read_bytes()
        assert r1.json()["split_counts"] == {"train": 2, "val": 2}
        assert phase0.verify_cvat_pack_static(d1) == {"ok": True, "errors": [], "frame_count": 4}

        # 2. omit_zero_hit=False keeps t_b in class_map, labels.csv, and data.yaml
        r_keep = await client.post(
            "/api/tasks/task_split/exports",
            headers=CSRF_HEADERS,
            json={"split_mode": "NONE", "omit_zero_hit": False},
        )
        assert r_keep.status_code == 201
        keep_dir = Path(r_keep.json()["export_dir"])
        cmap = _read_json(keep_dir / "class_map.json")
        assert cmap["omitted_zero_hit_targets"] == []
        assert [c["target_id"] for c in cmap["exported_classes"]] == ["t_a", "t_b", "t_c"]
        assert phase0.verify_cvat_pack_static(keep_dir)["ok"]

        # 3. target_ids subset exports only frames hitting requested subset
        r_sub = await client.post(
            "/api/tasks/task_split/exports",
            headers=CSRF_HEADERS,
            json={"target_ids": ["t_a"], "split_mode": "NONE"},
        )
        assert r_sub.status_code == 201
        assert r_sub.json()["frame_count"] == 2
        assert phase0.verify_cvat_pack_static(Path(r_sub.json()["export_dir"]))["ok"]

        # Invalid target_ids -> 400
        r_bad = await client.post(
            "/api/tasks/task_split/exports",
            headers=CSRF_HEADERS,
            json={"target_ids": ["nonexistent"]},
        )
        assert r_bad.status_code == 400
        r_empty = await client.post(
            "/api/tasks/task_split/exports",
            headers=CSRF_HEADERS,
            json={"target_ids": []},
        )
        assert r_empty.status_code == 400

        # 4. Single exported video -> all train with README note
        r_single = await client.post(
            "/api/tasks/task_single/exports",
            headers=CSRF_HEADERS,
            json={"split_mode": "VIDEO_HASH_80_20"},
        )
        assert r_single.status_code == 201
        s_data = r_single.json()
        assert s_data["split_counts"] == {"train": 2, "val": 0}
        assert "单视频全部进入 train" in s_data["readme_text"]
        s_dir = Path(s_data["export_dir"])
        assert _read_json(s_dir / "annotations_coco_val.json")["images"] == []
        assert phase0.verify_cvat_pack_static(s_dir) == {
            "ok": True,
            "errors": [],
            "frame_count": 2,
        }

    db.close()


def test_m9_01_hardlink_inode_and_exdev_copy_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase0: Any
) -> None:
    app, config, db = _build_test_app(tmp_path)
    targets = [{"target_id": "t_a", "name": "挖掘机", "group_name": "机械", "description": ""}]
    with db.write_tx() as conn:
        ep = _seed_endpoint(conn)
        _seed_task(
            conn,
            task_id="task_link",
            name="硬链接测试",
            mode="DETECTION",
            tile_mode="FULL",
            targets=targets,
            endpoints=[ep],
        )
        _seed_video(
            conn,
            video_id="vid_1",
            task_id="task_link",
            sort_order=0,
            source_path="/videos/link.mp4",
            sha256=SHA_TRAIN,
        )
        fname = _seed_frame(
            conn,
            config,
            task_id="task_link",
            video_id="vid_1",
            video_sha256=SHA_TRAIN,
            frame_id=1,
            frame_index_in_video=0,
            target_t_ms=0,
            actual_pts_ms=0,
        )
        bid = _seed_batch(conn, task_id="task_link", frame_id=1, target_ids=["t_a"])
        _seed_judgment(
            conn,
            task_id="task_link",
            frame_id=1,
            tile_index=0,
            target_id="t_a",
            batch_id=bid,
            status="POSITIVE",
        )
        _seed_detection(
            conn,
            task_id="task_link",
            frame_id=1,
            tile_index=0,
            batch_id=bid,
            target_id="t_a",
            xywh=(12.0, 12.0, 24.0, 24.0),
        )

    source_img = config.frames_dir / "task_link" / fname
    src_ino = source_img.stat().st_ino

    # Same-fs hardlink shares inode
    linked = run_task_export(
        config=config,
        database=db,
        task_id="task_link",
        active_exports=app.state.active_exports,
        export_lock=app.state.active_exports_lock,
    )
    exported_img = linked.export_dir / "images" / fname
    yolo_img = linked.export_dir / "yolo" / "images" / "train" / fname
    assert exported_img.stat().st_ino == src_ino
    assert yolo_img.stat().st_ino == src_ino
    assert stat.S_IMODE(source_img.stat().st_mode) == 0o444
    assert phase0.verify_cvat_pack_static(linked.export_dir)["ok"]

    # EXDEV fallback copies bytes cleanly
    import frame_labeler.export.writers as writers_mod

    def _cross_device(src: Any, dst: Any) -> None:
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(writers_mod.os, "link", _cross_device)
    copied = run_task_export(
        config=config,
        database=db,
        task_id="task_link",
        active_exports=app.state.active_exports,
        export_lock=app.state.active_exports_lock,
    )
    copied_img = copied.export_dir / "images" / fname
    assert copied_img.stat().st_ino != src_ino
    assert copied_img.read_bytes() == source_img.read_bytes()
    assert stat.S_IMODE(source_img.stat().st_mode) == 0o444
    assert phase0.verify_cvat_pack_static(copied.export_dir)["ok"]
    db.close()


@pytest.mark.asyncio
async def test_m9_classification_mode_and_export_history_api(tmp_path: Path) -> None:
    app, config, db = _build_test_app(tmp_path)
    targets = [
        {"target_id": "t_fire", "name": "火点", "group_name": "告警", "description": ""},
        {"target_id": "t_smoke", "name": "烟雾", "group_name": "告警", "description": ""},
    ]
    tids = ["t_fire", "t_smoke"]
    with db.write_tx() as conn:
        ep = _seed_endpoint(
            conn,
            endpoint_id="ep_cls",
            name="cls-node-1",
            mode="CLASSIFICATION",
            parser_profile="json_cls",
        )
        _seed_task(
            conn,
            task_id="task_cls",
            name="分类任务导出",
            mode="CLASSIFICATION",
            tile_mode="FULL",
            targets=targets,
            endpoints=[ep],
        )
        _seed_task(
            conn,
            task_id="task_other",
            name="其他任务",
            mode="CLASSIFICATION",
            tile_mode="FULL",
            targets=[targets[0]],
            endpoints=[ep],
        )
        _seed_video(
            conn,
            video_id="vid_cls",
            task_id="task_cls",
            sort_order=0,
            source_path="/videos/cls.mp4",
            sha256=SHA_TRAIN,
        )
        f1 = _seed_frame(
            conn,
            config,
            task_id="task_cls",
            video_id="vid_cls",
            video_sha256=SHA_TRAIN,
            frame_id=1,
            frame_index_in_video=0,
            target_t_ms=100,
            actual_pts_ms=100,
        )
        b1 = _seed_batch(
            conn,
            task_id="task_cls",
            frame_id=1,
            target_ids=tids,
            endpoint_id="ep_cls",
            actual_parser_profile="json_cls",
        )
        _seed_judgment(
            conn,
            task_id="task_cls",
            frame_id=1,
            tile_index=0,
            target_id="t_fire",
            batch_id=b1,
            status="POSITIVE",
        )
        _seed_judgment(
            conn,
            task_id="task_cls",
            frame_id=1,
            tile_index=0,
            target_id="t_smoke",
            batch_id=b1,
            status="UNJUDGED",
            reason="PARSE_ERROR",
        )

        f2 = _seed_frame(
            conn,
            config,
            task_id="task_cls",
            video_id="vid_cls",
            video_sha256=SHA_TRAIN,
            frame_id=2,
            frame_index_in_video=1,
            target_t_ms=200,
            actual_pts_ms=None,
        )
        b2 = _seed_batch(
            conn,
            task_id="task_cls",
            frame_id=2,
            target_ids=tids,
            endpoint_id="ep_cls",
            actual_parser_profile="json_cls",
        )
        _seed_judgment(
            conn,
            task_id="task_cls",
            frame_id=2,
            tile_index=0,
            target_id="t_fire",
            batch_id=b2,
            status="POSITIVE",
        )
        _seed_judgment(
            conn,
            task_id="task_cls",
            frame_id=2,
            tile_index=0,
            target_id="t_smoke",
            batch_id=b2,
            status="NEGATIVE",
        )

    # Plant a fake .staging-* directory and a manifest for another task to ensure filtering works
    fake_staging = config.exports_dir / ".staging-export-fake"
    fake_staging.mkdir()
    (fake_staging / "export_manifest.json").write_text(
        json.dumps({"task_id": "task_cls", "export_id": "staging-should-ignore"}),
        encoding="utf-8",
    )
    other_export = config.exports_dir / "export-20260101-000000-aaaaaaaa"
    other_export.mkdir()
    (other_export / "export_manifest.json").write_text(
        json.dumps({"task_id": "task_other", "export_id": "export-other"}),
        encoding="utf-8",
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        r_pre = await client.post(
            "/api/tasks/task_cls/exports",
            headers=CSRF_HEADERS,
            json={"mode": "CVAT_PREANNOTATION", "omit_zero_hit": False},
        )
        assert r_pre.status_code == 201, r_pre.text
        pre = r_pre.json()
        assert pre["task_mode"] == "CLASSIFICATION"
        assert pre["frame_count"] == 2
        assert pre["incomplete_frame_count"] == 1
        assert pre["artifacts"]["annotations_coco_json"] is None
        assert pre["artifacts"]["cvat_yolo_ultralytics_zip"] is None
        pre_dir = Path(pre["export_dir"])
        assert not (pre_dir / "annotations_coco.json").exists()
        assert not (pre_dir / "yolo").exists()
        assert not (pre_dir / "cvat_yolo_ultralytics.zip").exists()
        labels = {row["file_name"]: row for row in _read_csv(pre_dir / "labels.csv")}
        assert labels[f1]["火点"] == "1" and labels[f1]["烟雾"] == ""
        assert labels[f2]["火点"] == "1" and labels[f2]["烟雾"] == "0"

        time.sleep(0.01)
        r_strict = await client.post(
            "/api/tasks/task_cls/exports",
            headers=CSRF_HEADERS,
            json={"mode": "STRICT_COMPLETE", "omit_zero_hit": True},
        )
        assert r_strict.status_code == 201
        strict = r_strict.json()
        assert strict["frame_count"] == 1
        assert not (Path(strict["export_dir"]) / "incomplete_review.csv").exists()

        # GET /api/tasks/{id}/exports lists newest first and ignores .staging-* / other tasks
        hist = await client.get("/api/tasks/task_cls/exports")
        assert hist.status_code == 200
        items = hist.json()["items"]
        assert [item["export_id"] for item in items] == [
            strict["export_id"],
            pre["export_id"],
        ]
        assert all(item["readme_text"] for item in items)

        # Unknown task returns 404
        missing = await client.get("/api/tasks/nonexistent/exports")
        assert missing.status_code == 404

    db.close()


@pytest.mark.asyncio
async def test_m9_low_disk_507_csrf_403_integrity_and_empty_strict_pack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase0: Any
) -> None:
    app, config, db = _build_test_app(tmp_path)
    targets = [{"target_id": "t_a", "name": "挖掘机", "group_name": "机械", "description": ""}]
    with db.write_tx() as conn:
        ep = _seed_endpoint(conn)
        _seed_task(
            conn,
            task_id="task_guard",
            name="守卫测试",
            mode="DETECTION",
            tile_mode="FULL",
            targets=targets,
            endpoints=[ep],
        )
        _seed_video(
            conn,
            video_id="vid_1",
            task_id="task_guard",
            sort_order=0,
            source_path="/videos/guard.mp4",
            sha256=SHA_TRAIN,
        )
        _seed_frame(
            conn,
            config,
            task_id="task_guard",
            video_id="vid_1",
            video_sha256=SHA_TRAIN,
            frame_id=1,
            frame_index_in_video=0,
            target_t_ms=100,
            actual_pts_ms=100,
            width=64,
            height=48,
        )
        b1 = _seed_batch(conn, task_id="task_guard", frame_id=1, target_ids=["t_a"])
        # PRESENT without any detection box -> integrity violation!
        _seed_judgment(
            conn,
            task_id="task_guard",
            frame_id=1,
            tile_index=0,
            target_id="t_a",
            batch_id=b1,
            status="POSITIVE",
        )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 1. CSRF 403 without header / cross-origin
        csrf_resp = await client.post("/api/tasks/task_guard/exports", json={})
        assert csrf_resp.status_code == 403
        cross_resp = await client.post(
            "/api/tasks/task_guard/exports",
            headers={"Origin": "http://evil.example", "X-Requested-With": SERVICE_NAME},
            json={},
        )
        assert cross_resp.status_code == 403

        # 2. PRESENT without legal active box -> 409 integrity error & clean staging/lock
        no_box_resp = await client.post(
            "/api/tasks/task_guard/exports", headers=CSRF_HEADERS, json={}
        )
        assert no_box_resp.status_code == 409
        assert list(config.exports_dir.iterdir()) == []
        assert "task_guard" not in app.state.active_exports

        # 3. Out-of-bounds box -> 409 integrity error
        with db.write_tx() as conn:
            det_id = _seed_detection(
                conn,
                task_id="task_guard",
                frame_id=1,
                tile_index=0,
                batch_id=b1,
                target_id="t_a",
                xywh=(63.0, 0.0, 2.0, 4.0),
            )
        oob_resp = await client.post(
            "/api/tasks/task_guard/exports", headers=CSRF_HEADERS, json={}
        )
        assert oob_resp.status_code == 409
        assert "task_guard" not in app.state.active_exports

        # Fix box to valid, then simulate low disk space -> 507
        with db.write_tx() as conn:
            conn.execute(
                "UPDATE detections SET x = 10.0, w = 20.0 WHERE detection_id = ?",
                (det_id,),
            )
            set_setting(conn, "min_free_disk_gb", 10.0)

        import frame_labeler.export.planner as planner_mod

        monkeypatch.setattr(
            planner_mod.shutil,
            "disk_usage",
            lambda _path: _DiskUsage(total=20 * 10**9, used=15 * 10**9, free=5 * 10**9),
        )
        low_resp = await client.post(
            "/api/tasks/task_guard/exports", headers=CSRF_HEADERS, json={}
        )
        assert low_resp.status_code == 507
        assert low_resp.json()["error_code"] == "LOW_DISK_SPACE"
        assert "task_guard" not in app.state.active_exports

        # 4. Zero-eligible strict pack (when only frame is incomplete) passes Phase 0 static check
        monkeypatch.setattr(
            planner_mod.shutil,
            "disk_usage",
            lambda _path: _DiskUsage(total=50 * 10**9, used=10 * 10**9, free=40 * 10**9),
        )
        with db.write_tx() as conn:
            conn.execute(
                "UPDATE target_view_judgments SET status = 'UNJUDGED', reason = 'TIMEOUT'"
            )
        empty_resp = await client.post(
            "/api/tasks/task_guard/exports",
            headers=CSRF_HEADERS,
            json={"mode": "STRICT_COMPLETE", "omit_zero_hit": True},
        )
        assert empty_resp.status_code == 201, empty_resp.text
        assert empty_resp.json()["frame_count"] == 0
        assert phase0.verify_cvat_pack_static(Path(empty_resp.json()["export_dir"])) == {
            "ok": True,
            "errors": [],
            "frame_count": 0,
        }

    # Verify acquire_export_lock nested reference counting directly
    active_map: dict[str, int] = {}
    lock = threading.Lock()
    with acquire_export_lock(active_map, "t1", lock):
        assert active_map["t1"] == 1
        with acquire_export_lock(active_map, "t1", lock):
            assert active_map["t1"] == 2
        assert active_map["t1"] == 1
    assert "t1" not in active_map

    # Verify ExportIntegrityError class directly
    assert issubclass(ExportIntegrityError, ValueError)
    db.close()


def test_c14_staging_cleanup_preserves_0444_hardlinked_source_frame(tmp_path: Path) -> None:
    """Cleanup of a 0o555 staging tree must never chmod hardlinked 0o444 source frames."""
    from frame_labeler.export.planner import _cleanup_staging_dir

    config = Config(data_dir=tmp_path / "data")
    config.prepare_directories()

    fname = frame_file_name(SHA_TRAIN, 1, 0)
    source_frame = _create_immutable_jpeg(config.frames_dir / "task_perm" / fname)
    assert stat.S_IMODE(source_frame.stat().st_mode) == 0o444

    staging = config.exports_dir / ".staging-export-perm-test"
    images_dir = staging / "images"
    yolo_train_dir = staging / "yolo" / "images" / "train"
    images_dir.mkdir(parents=True)
    yolo_train_dir.mkdir(parents=True)

    linked_img = images_dir / fname
    linked_yolo = yolo_train_dir / fname
    os.link(source_frame, linked_img)
    os.link(source_frame, linked_yolo)
    meta_file = staging / "labels.csv"
    meta_file.write_text("file_name\n", encoding="utf-8")
    os.chmod(meta_file, 0o444)

    assert source_frame.stat().st_nlink == 3

    # Force 0o555 on staging directories so shutil.rmtree MUST invoke _handle_rmtree_error
    os.chmod(images_dir, 0o555)
    os.chmod(yolo_train_dir, 0o555)
    os.chmod(staging / "yolo" / "images", 0o555)
    os.chmod(staging / "yolo", 0o555)
    os.chmod(staging, 0o555)

    _cleanup_staging_dir(staging)

    assert not staging.exists()
    assert source_frame.is_file()
    assert stat.S_IMODE(source_frame.stat().st_mode) == 0o444
    assert source_frame.stat().st_nlink == 1
