"""Regression tests for GitHub Issues Partition A (#1, #2, #3, #4, #5, #21, #22, #23, #26)."""

from __future__ import annotations

import csv
import fcntl
import hashlib
import io
import json
import os
import shlex
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from frame_labeler import SERVICE_NAME
from frame_labeler.api.app import (
    LOCK_FD_ENV_VAR,
    LOCK_FILE_NAME,
    DataDirLock,
    DataDirLockError,
    create_app,
)
from frame_labeler.config import Config, utc_now
from frame_labeler.db.connection import Database
from frame_labeler.media.filters import BLANK_FILTER_PRESETS, DEDUP_PRESETS
from frame_labeler.scheduler.dispatcher import BatchDispatcher
from frame_labeler.security.paths import collect_video_paths
from frame_labeler.security.secrets import SecretBindingError, SecretStore

ROOT = Path(__file__).resolve().parents[2]
SOURCE_DIR = ROOT / "src"
CSRF_HEADERS = {"Origin": "http://testserver", "X-Requested-With": SERVICE_NAME}


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_health(child: subprocess.Popen[str], port: int, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    with httpx.Client(trust_env=False, timeout=0.5) as client:
        while time.monotonic() < deadline:
            if child.poll() is not None:
                stdout, stderr = child.communicate(timeout=2)
                pytest.fail(
                    f"Server exited prematurely with code {child.returncode}.\n"
                    f"stdout={stdout}\nstderr={stderr}"
                )
            try:
                resp = client.get(f"http://127.0.0.1:{port}/api/health")
                if resp.status_code == 200:
                    return resp.json()
            except httpx.TransportError:
                pass
            time.sleep(0.05)
    pytest.fail(f"Server on port {port} did not become healthy within {timeout}s")


def _shutdown_server(port: int, child: subprocess.Popen[str]) -> None:
    url = f"http://127.0.0.1:{port}"
    try:
        with httpx.Client(trust_env=False, timeout=3.0) as client:
            resp = client.post(
                f"{url}/api/system/shutdown",
                headers={"Origin": url, "X-Requested-With": SERVICE_NAME},
            )
            assert resp.status_code == 200
        child.wait(timeout=8.0)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5.0)


def _executable(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + body, encoding="utf-8")
    path.chmod(0o755)


# ---------------------------------------------------------------------------
# Issue #1: Process-level and lifespan-level exclusive data_dir flock
# ---------------------------------------------------------------------------


def test_gh_issue1_second_instance_same_data_dir_exits_without_touching_state(
    tmp_path: Path,
) -> None:
    data_dir_a = tmp_path / "data_a"
    data_dir_b = tmp_path / "data_b"
    port_1 = _free_port()
    port_2 = _free_port()
    while port_2 == port_1:
        port_2 = _free_port()

    base_env = {**os.environ, "HOST": "127.0.0.1", "PYTHONPATH": str(SOURCE_DIR)}
    base_env.pop(LOCK_FD_ENV_VAR, None)

    proc1 = subprocess.Popen(
        [sys.executable, "-m", "frame_labeler"],
        env={**base_env, "PORT": str(port_1), "DATA_DIR": str(data_dir_a)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    proc3: subprocess.Popen[str] | None = None
    proc4: subprocess.Popen[str] | None = None
    try:
        health1 = _wait_for_health(proc1, port_1)
        assert health1["pid"] == proc1.pid

        lock_file = data_dir_a / LOCK_FILE_NAME
        assert lock_file.exists()
        assert stat.S_IMODE(lock_file.stat().st_mode) == 0o600

        # Seed active artifacts that a duplicate startup recovery would destroy/pause.
        tmp_sentinel = data_dir_a / "tmp" / "active-frame-work.tmp"
        tmp_sentinel.write_text("in-use", encoding="utf-8")
        now = utc_now()
        db = Database(data_dir_a / "db.sqlite")
        try:
            with db.write_tx() as conn:
                conn.execute(
                    """
                    INSERT INTO tasks (task_id, name, status, run_epoch, snapshot_json,
                                       endpoint_ids_json, created_at, updated_at)
                    VALUES ('t_live', 'Running Task', 'RUNNING', 2, '{}', '[]', ?, ?)
                    """,
                    (now, now),
                )
        finally:
            db.close()

        # Second instance on the SAME data_dir and a DIFFERENT port must exit non-zero
        # before touching tmp/ or running startup recovery on SQLite.
        proc2 = subprocess.run(
            [sys.executable, "-m", "frame_labeler"],
            env={**base_env, "PORT": str(port_2), "DATA_DIR": str(data_dir_a)},
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert proc2.returncode == 1
        assert "已有运行中的 frame-labeler 服务实例" in proc2.stderr
        assert tmp_sentinel.exists()
        assert tmp_sentinel.read_text(encoding="utf-8") == "in-use"

        db = Database(data_dir_a / "db.sqlite")
        try:
            with db.read_snapshot() as conn:
                row = conn.execute(
                    "SELECT status, run_epoch FROM tasks WHERE task_id = 't_live'"
                ).fetchone()
                assert tuple(row) == ("RUNNING", 2)
        finally:
            db.close()

        # An instance on a DIFFERENT data_dir starts cleanly alongside proc1.
        proc3 = subprocess.Popen(
            [sys.executable, "-m", "frame_labeler"],
            env={**base_env, "PORT": str(port_2), "DATA_DIR": str(data_dir_b)},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        health3 = _wait_for_health(proc3, port_2)
        assert health3["pid"] == proc3.pid

        # After proc1 shuts down cleanly, the same data_dir_a can start again.
        _shutdown_server(port_1, proc1)
        proc4 = subprocess.Popen(
            [sys.executable, "-m", "frame_labeler"],
            env={**base_env, "PORT": str(port_1), "DATA_DIR": str(data_dir_a)},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        health4 = _wait_for_health(proc4, port_1)
        assert health4["pid"] == proc4.pid
    finally:
        for p, proc in ((port_1, proc4), (port_2, proc3), (port_1, proc1)):
            if proc is not None and proc.poll() is None:
                _shutdown_server(p, proc)


def test_gh_issue1_lifespan_lock_adoption_symlink_and_cloexec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "app_data"
    config = Config(data_dir=data_dir)

    # Simultaneous create_app() lifespan on same data_dir raises RuntimeError (DataDirLockError)
    # without touching tmp/ or DB.
    with TestClient(create_app(config)):
        sentinel = config.tmp_dir / "keep-me.tmp"
        sentinel.write_text("alive", encoding="utf-8")
        with pytest.raises(DataDirLockError):
            with TestClient(create_app(config)):
                pass
        assert sentinel.exists()

    # Once released, same data_dir can enter lifespan again.
    with TestClient(create_app(config)) as client:
        assert client.get("/api/health").status_code == 200

    # Symlink lock file is strictly rejected.
    sym_dir = tmp_path / "sym_data"
    sym_dir.mkdir()
    outside = tmp_path / "outside.lock"
    outside.write_text("", encoding="utf-8")
    (sym_dir / LOCK_FILE_NAME).symlink_to(outside)
    with pytest.raises(DataDirLockError, match="符号链接"):
        DataDirLock.acquire(sym_dir)

    # Inherited FRAME_LABELER_LOCK_FD adoption: pops env var, marks FD non-inheritable,
    # and rejects forged unlocked FD while another FD holds the lock.
    adopt_dir = tmp_path / "adopt_data"
    adopt_dir.mkdir()
    adopt_lock_path = adopt_dir / LOCK_FILE_NAME
    fd = os.open(adopt_lock_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.set_inheritable(fd, True)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    monkeypatch.setenv(LOCK_FD_ENV_VAR, str(fd))

    adopted = DataDirLock.acquire(adopt_dir)
    try:
        assert LOCK_FD_ENV_VAR not in os.environ
        assert adopted._fd == fd
        assert os.get_inheritable(fd) is False

        # Spawned child must NOT inherit the lock FD (releasing in parent immediately frees flock).
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"])
        try:
            # Forged unlocked FD pointing to same inode while adopted holds lock must fail.
            forged_fd = os.open(adopt_lock_path, os.O_RDONLY)
            try:
                monkeypatch.setenv(LOCK_FD_ENV_VAR, str(forged_fd))
                with pytest.raises(DataDirLockError):
                    DataDirLock.acquire(adopt_dir)
            finally:
                os.close(forged_fd)

            adopted.release()
            # Even while sleeper is still alive, lock must be free because FD had O_CLOEXEC.
            reacquired = DataDirLock.acquire(adopt_dir)
            reacquired.release()
        finally:
            sleeper.kill()
            sleeper.wait(timeout=5)
    finally:
        adopted.release()


# ---------------------------------------------------------------------------
# Issue #2: No-op and display/toggle-only endpoint PUT preserves config_version
# ---------------------------------------------------------------------------


def test_gh_issue2_noop_and_metadata_only_endpoint_put_preserve_version_and_dispatch(
    tmp_path: Path,
) -> None:
    config = Config(data_dir=tmp_path / "data")
    video_root = tmp_path / "videos"
    video_root.mkdir()
    video_file = video_root / "clip.mp4"
    video_file.write_bytes(b"mp4")

    app = create_app(config)
    with TestClient(app) as client:
        now = utc_now()
        with app.state.database.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO targets (target_id, name, group_name, description, archived,
                                     created_at, updated_at)
                VALUES ('t_01', '挖掘机', '工程机械', 'excavator', 0, ?, ?)
                """,
                (now, now),
            )
            conn.execute(
                "UPDATE settings SET value_json = ?, updated_at = ? "
                "WHERE key = 'allowed_video_roots'",
                (json.dumps([str(video_root)]), now),
            )

        ep = client.post(
            "/api/endpoints",
            headers=CSRF_HEADERS,
            json={
                "name": "node-original",
                "base_url": "http://127.0.0.1:8001/v1",
                "model": "vl-4b",
                "mode": "DETECTION",
                "parser_profile": "json_bbox",
                "api_key": "sk-keep-bound-v1",
            },
        ).json()
        ep_id = ep["endpoint_id"]
        assert ep["config_version"] == 1
        orig_updated_at = ep["updated_at"]

        task = client.post(
            "/api/tasks",
            headers=CSRF_HEADERS,
            json={
                "name": "existing-task",
                "video_paths": [str(video_file)],
                "target_ids": ["t_01"],
                "endpoint_ids": [ep_id],
            },
        ).json()
        task_id = task["task_id"]
        frozen_ep = task["snapshot"]["endpoints"][0]
        assert frozen_ep["config_version"] == 1

        with app.state.database.write_tx() as conn:
            conn.execute(
                "UPDATE tasks SET status = 'RUNNING', run_epoch = 1 WHERE task_id = ?",
                (task_id,),
            )
            vid_id = conn.execute(
                "SELECT video_id FROM videos WHERE task_id = ?", (task_id,)
            ).fetchone()["video_id"]
            frame_id = conn.execute(
                """
                INSERT INTO frames (task_id, video_id, frame_index_in_video, file_name,
                                    target_t_ms, width, height, preprocess_status,
                                    created_at, updated_at)
                VALUES (?, ?, 0, 'f_1_t1000.jpg', 1000, 640, 480, 'RETAINED', ?, ?)
                """,
                (task_id, vid_id, now, now),
            ).lastrowid
            conn.execute(
                """
                INSERT INTO frame_batches (
                    task_id, frame_id, tile_index, batch_index, target_ids_json,
                    result_revision, is_active, lease_version, status,
                    retry_count, reclaim_count, created_at, updated_at
                )
                VALUES (?, ?, 0, 0, '["t_01"]', 1, 1, 0, 'PENDING', 0, 0, ?, ?)
                """,
                (task_id, frame_id, now, now),
            )

        # 1. Empty / identical no-op PUT must NOT bump config_version or updated_at.
        noop1 = client.put(f"/api/endpoints/{ep_id}", headers=CSRF_HEADERS, json={})
        assert noop1.status_code == 200
        assert noop1.json()["config_version"] == 1
        assert noop1.json()["updated_at"] == orig_updated_at

        noop2 = client.put(
            f"/api/endpoints/{ep_id}",
            headers=CSRF_HEADERS,
            json={
                "name": "node-original",
                "base_url": "HTTP://127.0.0.1:8001/v1/",
                "model": "vl-4b",
                "enabled": True,
            },
        )
        assert noop2.status_code == 200
        assert noop2.json()["config_version"] == 1
        assert noop2.json()["updated_at"] == orig_updated_at

        # 2. Renaming display name or toggling enabled must NOT bump config_version.
        renamed = client.put(
            f"/api/endpoints/{ep_id}",
            headers=CSRF_HEADERS,
            json={"name": "node-renamed-display"},
        )
        assert renamed.status_code == 200
        assert renamed.json()["name"] == "node-renamed-display"
        assert renamed.json()["config_version"] == 1

        disabled = client.put(
            f"/api/endpoints/{ep_id}",
            headers=CSRF_HEADERS,
            json={"enabled": False},
        )
        assert disabled.status_code == 200
        assert disabled.json()["enabled"] is False
        assert disabled.json()["config_version"] == 1

        reenabled = client.put(
            f"/api/endpoints/{ep_id}",
            headers=CSRF_HEADERS,
            json={"enabled": True},
        )
        assert reenabled.status_code == 200
        assert reenabled.json()["enabled"] is True
        assert reenabled.json()["config_version"] == 1

        # Existing task frozen at v1 still dispatches and resolves bound secret at v1.
        store: SecretStore = app.state.secret_store
        assert store.get_bound_api_key(ep_id, "http://127.0.0.1:8001/v1", 1) == "sk-keep-bound-v1"

        dispatcher = BatchDispatcher(app.state.database)
        lease = dispatcher.acquire_lease(
            task_id=task_id,
            expected_run_epoch=1,
            endpoint_snapshot=frozen_ep,
        )
        assert lease is not None
        assert lease.endpoint_id == ep_id

        # 3. Semantic edits MUST still bump config_version and block frozen v1 snapshot.
        expected_ver = 1
        for semantic_patch in (
            {"model": "vl-8b"},
            {"parser_profile": "wevisone_token"},
            {"max_concurrency": 6},
            {"timeout_sec": 90},
            {"max_image_edge": 1024},
            {"api_key": "sk-rotated"},
            {"clear_api_key": True},
            {"base_url": "http://127.0.0.1:8002/v1"},
        ):
            expected_ver += 1
            res = client.put(
                f"/api/endpoints/{ep_id}",
                headers=CSRF_HEADERS,
                json=semantic_patch,
            )
            assert res.status_code == 200, semantic_patch
            assert res.json()["config_version"] == expected_ver

        # Reset batch to PENDING and confirm frozen v1 snapshot is now blocked.
        with app.state.database.write_tx() as conn:
            conn.execute("UPDATE frame_batches SET status = 'PENDING'")
        blocked = dispatcher.acquire_lease(
            task_id=task_id,
            expected_run_epoch=1,
            endpoint_snapshot=frozen_ep,
        )
        assert blocked is None
        assert dispatcher.get_health_state(ep_id).config_mismatch is True


# ---------------------------------------------------------------------------
# Issue #5: Compensate deleted old credential on rolled-back DB error
# ---------------------------------------------------------------------------


def test_gh_issue5_db_failure_compensates_old_key_and_preserves_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(Config(data_dir=tmp_path / "data"))
    with TestClient(app, raise_server_exceptions=False) as client:
        ep1 = client.post(
            "/api/endpoints",
            headers=CSRF_HEADERS,
            json={
                "name": "primary-node",
                "base_url": "http://old.local:8000/v1",
                "model": "demo-vl",
                "api_key": "sk-old-valid-key",
            },
        ).json()
        ep_id = ep1["endpoint_id"]
        store: SecretStore = app.state.secret_store

        # (A) OperationalError during write_tx rolls back DB -> old credential compensated!
        real_write_tx = app.state.database.write_tx

        def fail_db_operational():
            raise sqlite3.OperationalError("simulated database locked")

        monkeypatch.setattr(app.state.database, "write_tx", fail_db_operational)
        resp_op = client.put(
            f"/api/endpoints/{ep_id}",
            headers=CSRF_HEADERS,
            json={"base_url": "http://new.local:8000/v1", "api_key": "sk-new-key"},
        )
        monkeypatch.setattr(app.state.database, "write_tx", real_write_tx)
        assert resp_op.status_code == 500
        assert store.get_bound_api_key(ep_id, "http://old.local:8000/v1", 1) == "sk-old-valid-key"
        cur = client.get(f"/api/endpoints/{ep_id}").json()
        assert cur["base_url"] == "http://old.local:8000/v1"
        assert cur["config_version"] == 1
        assert cur["has_api_key"] is True

        # (B) IntegrityError during write_tx -> 409 AND old credential restored cleanly!
        def fail_db_integrity():
            raise sqlite3.IntegrityError("UNIQUE constraint failed: endpoints.name")

        monkeypatch.setattr(app.state.database, "write_tx", fail_db_integrity)
        resp_int = client.put(
            f"/api/endpoints/{ep_id}",
            headers=CSRF_HEADERS,
            json={"base_url": "http://new.local:8000/v1", "name": "racing-name"},
        )
        monkeypatch.setattr(app.state.database, "write_tx", real_write_tx)
        assert resp_int.status_code == 409
        assert store.get_bound_api_key(ep_id, "http://old.local:8000/v1", 1) == "sk-old-valid-key"

        # (C) If DB write fails AND compensation set_api_key ALSO fails, report explicitly!
        real_set_key = store.set_api_key

        def fail_set_key(*args, **kwargs):
            raise OSError("simulated readonly secrets.json")

        monkeypatch.setattr(app.state.database, "write_tx", fail_db_operational)
        monkeypatch.setattr(store, "set_api_key", fail_set_key)
        resp_double = client.put(
            f"/api/endpoints/{ep_id}",
            headers=CSRF_HEADERS,
            json={"base_url": "http://new.local:8000/v1"},
        )
        monkeypatch.setattr(app.state.database, "write_tx", real_write_tx)
        monkeypatch.setattr(store, "set_api_key", real_set_key)
        assert resp_double.status_code == 500
        assert "原凭据已清除且恢复失败，请重新配置 API Key" in resp_double.json()["message"]
        assert not store.has_api_key(ep_id)

        # (D) Re-seed key, then simulate concurrent DB advance before UPDATE (updated_count=0):
        # MUST NOT compensate old key once DB has moved to a newer URL/version!
        store.set_api_key(ep_id, "sk-old-valid-key", "http://old.local:8000/v1", 1)

        from contextlib import contextmanager

        @contextmanager
        def advance_version_then_tx():
            with real_write_tx() as conn:
                conn.execute(
                    """
                    UPDATE endpoints
                    SET base_url = 'http://advanced.local:8000/v1', config_version = 2
                    WHERE endpoint_id = ?
                    """,
                    (ep_id,),
                )
            with real_write_tx() as conn:
                yield conn

        monkeypatch.setattr(app.state.database, "write_tx", advance_version_then_tx)
        resp_conflict = client.put(
            f"/api/endpoints/{ep_id}",
            headers=CSRF_HEADERS,
            json={"base_url": "http://another.local:8000/v1"},
        )
        monkeypatch.setattr(app.state.database, "write_tx", real_write_tx)
        assert resp_conflict.status_code == 409
        assert not store.has_api_key(ep_id)

        # (E) Real successful URL change keeps old binding closed.
        store.set_api_key(ep_id, "sk-v2-key", "http://advanced.local:8000/v1", 2)
        ok_put = client.put(
            f"/api/endpoints/{ep_id}",
            headers=CSRF_HEADERS,
            json={"base_url": "http://final.local:8000/v1"},
        )
        assert ok_put.status_code == 200
        assert ok_put.json()["config_version"] == 3
        assert ok_put.json()["has_api_key"] is False
        assert not store.has_api_key(ep_id)
        with pytest.raises(SecretBindingError):
            store.set_api_key(ep_id, "sk-v2-key", "http://advanced.local:8000/v1", 2)
            store.get_bound_api_key(ep_id, "http://final.local:8000/v1", 3)


# ---------------------------------------------------------------------------
# Issue #3: Reject structured CSV/TSV headers with extra or duplicate columns
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("content", "fmt", "expected_reason", "expected_col"),
    [
        (
            "target_id,name,group_name,description,archived,备注\n"
            "t_abc123456789,挖掘机,工程机械,yellow excavator,0,excel note\n",
            "auto",
            "UNKNOWN_HEADER_COLUMN",
            "备注",
        ),
        (
            "\ufeffname,group_name,notes\n挖掘机,工程机械,extra\n",
            "auto",
            "UNKNOWN_HEADER_COLUMN",
            "notes",
        ),
        (
            "target_id\tname\tgroup_name\t备注\nt_1\t挖掘机\t工程机械\textra\n",
            "auto",
            "UNKNOWN_HEADER_COLUMN",
            "备注",
        ),
        (
            "name,group_name,name\n挖掘机,工程机械,重复名\n",
            "csv",
            "DUPLICATE_HEADER_COLUMN",
            "name",
        ),
        (
            "名称,目标名称,分组\n挖掘机,履带挖掘机,工程机械\n",
            "csv",
            "DUPLICATE_HEADER_COLUMN",
            "目标名称",
        ),
        (
            "target_id,group_name,description\nt_1,工程机械,desc\n",
            "csv",
            "MISSING_NAME_COLUMN",
            None,
        ),
    ],
)
def test_gh_issue3_structured_header_with_extra_or_duplicate_columns_rejected(
    tmp_path: Path,
    content: str,
    fmt: str,
    expected_reason: str,
    expected_col: str | None,
) -> None:
    app = create_app(Config(data_dir=tmp_path / "data"))
    with TestClient(app) as client:
        for dry_run in (True, False):
            for strategy in ("skip", "update", "error"):
                resp = client.post(
                    "/api/targets/import",
                    headers=CSRF_HEADERS,
                    json={
                        "content": content,
                        "format": fmt,
                        "conflict_strategy": strategy,
                        "dry_run": dry_run,
                    },
                )
                assert resp.status_code == 200
                body = resp.json()
                assert body["committed"] is False
                assert body["added_count"] == 0
                assert body["updated_count"] == 0
                assert body["error_count"] == 1
                assert body["errors"][0]["reason"] == expected_reason
                if expected_col is not None:
                    assert expected_col in body["errors"][0]["columns"]
                    assert expected_col in body["errors"][0]["message"]

        # DB must remain completely empty (no header names or target_ids imported).
        assert client.get("/api/targets?include_archived=true").json()["total"] == 0

        # Headerless CSV & TXT still import cleanly.
        hl = client.post(
            "/api/targets/import",
            headers=CSRF_HEADERS,
            json={"content": "挖掘机,分组,yellow excavator\n塔吊\n", "format": "auto"},
        )
        assert hl.status_code == 200
        assert hl.json()["committed"] is True
        assert hl.json()["added_count"] == 2


# ---------------------------------------------------------------------------
# Issue #4: Name-only and partial-column updates preserve absent fields
# ---------------------------------------------------------------------------


def test_gh_issue4_partial_and_name_only_updates_preserve_absent_fields(tmp_path: Path) -> None:
    app = create_app(Config(data_dir=tmp_path / "data"))
    with TestClient(app) as client:
        created = client.post(
            "/api/targets",
            headers=CSRF_HEADERS,
            json={
                "name": "挖掘机",
                "group_name": "工程机械",
                "description": "yellow crawler excavator",
            },
        ).json()
        tid = created["target_id"]
        archived_ep = client.put(
            f"/api/targets/{tid}",
            headers=CSRF_HEADERS,
            json={"archived": True},
        ).json()
        orig_updated_at = archived_ep["updated_at"]

        # 1. Name-only TXT and name-only headered CSV under update strategy must preserve
        #    group_name, description, and archived, reporting unchanged rather than mutating.
        for payload in (
            {"content": "挖掘机\n", "format": "txt", "conflict_strategy": "update"},
            {"content": "name\n挖掘机\n", "format": "csv", "conflict_strategy": "update"},
        ):
            preview = client.post(
                "/api/targets/import",
                headers=CSRF_HEADERS,
                json={**payload, "dry_run": True},
            ).json()
            assert preview["updated_count"] == 0
            assert preview["unchanged_count"] == 1
            assert preview["unchanged"][0]["reason"] == "NO_CHANGES"

            commit = client.post(
                "/api/targets/import",
                headers=CSRF_HEADERS,
                json={**payload, "dry_run": False},
            ).json()
            assert commit["committed"] is True
            assert commit["updated_count"] == 0
            assert commit["unchanged_count"] == 1

        after_noop = client.get("/api/targets?include_archived=true").json()["items"][0]
        assert after_noop["group_name"] == "工程机械"
        assert after_noop["description"] == "yellow crawler excavator"
        assert after_noop["archived"] is True
        assert after_noop["updated_at"] == orig_updated_at

        # 2. Providing ONLY description column updates description while preserving group/archived.
        desc_only = client.post(
            "/api/targets/import",
            headers=CSRF_HEADERS,
            json={
                "content": "name,description\n挖掘机,new visual alias\n新目标,brand new desc\n",
                "format": "csv",
                "conflict_strategy": "update",
                "dry_run": False,
            },
        ).json()
        assert desc_only["committed"] is True
        assert desc_only["updated_count"] == 1
        assert desc_only["added_count"] == 1
        assert desc_only["updated"][0]["changed_fields"] == ["description"]
        assert desc_only["updated"][0]["group_name"] == "工程机械"
        assert desc_only["updated"][0]["archived"] is True

        by_name = {
            item["name"]: item
            for item in client.get("/api/targets?include_archived=true").json()["items"]
        }
        assert by_name["挖掘机"]["group_name"] == "工程机械"
        assert by_name["挖掘机"]["description"] == "new visual alias"
        assert by_name["挖掘机"]["archived"] is True
        # New target with absent group_name still gets default group.
        assert by_name["新目标"]["group_name"] == "默认分组"
        assert by_name["新目标"]["description"] == "brand new desc"
        assert by_name["新目标"]["archived"] is False

        # 3. 2-column headerless update changes group_name while preserving description & archived.
        two_col = client.post(
            "/api/targets/import",
            headers=CSRF_HEADERS,
            json={
                "content": "挖掘机,特种机械\n",
                "format": "csv",
                "conflict_strategy": "update",
                "dry_run": False,
            },
        ).json()
        assert two_col["updated_count"] == 1
        assert two_col["updated"][0]["changed_fields"] == ["group_name"]
        by_name = {
            item["name"]: item
            for item in client.get("/api/targets?include_archived=true").json()["items"]
        }
        assert by_name["挖掘机"]["group_name"] == "特种机械"
        assert by_name["挖掘机"]["description"] == "new visual alias"
        assert by_name["挖掘机"]["archived"] is True


# ---------------------------------------------------------------------------
# Issue #21: Archived target state preserved across CSV export/import roundtrip
# ---------------------------------------------------------------------------


def test_gh_issue21_archived_column_roundtrip_aliases_and_validation(tmp_path: Path) -> None:
    app1 = create_app(Config(data_dir=tmp_path / "db1"))
    with TestClient(app1) as client1:
        client1.post(
            "/api/targets",
            headers=CSRF_HEADERS,
            json={"name": "活动目标", "group_name": "工程机械", "description": "active item"},
        )
        t_arch = client1.post(
            "/api/targets",
            headers=CSRF_HEADERS,
            json={"name": "归档目标", "group_name": "工程机械", "description": "retired item"},
        ).json()
        client1.put(
            f"/api/targets/{t_arch['target_id']}",
            headers=CSRF_HEADERS,
            json={"archived": True},
        )
        export_bytes = client1.get("/api/targets/export?include_archived=true").content
        exported = list(csv.reader(io.StringIO(export_bytes.decode("utf-8"), newline="")))
        assert exported[0] == ["target_id", "name", "group_name", "description", "archived"]

    # Import exported CSV into fresh DB 2.
    app2 = create_app(Config(data_dir=tmp_path / "db2"))
    with TestClient(app2) as client2:
        preview = client2.post(
            "/api/targets/import?dry_run=true",
            headers=CSRF_HEADERS,
            files={"file": ("targets.csv", export_bytes, "text/csv")},
        ).json()
        assert preview["added_count"] == 2
        assert preview["error_count"] == 0
        preview_map = {item["name"]: item["archived"] for item in preview["added"]}
        assert preview_map == {"活动目标": False, "归档目标": True}

        commit = client2.post(
            "/api/targets/import?dry_run=false",
            headers=CSRF_HEADERS,
            files={"file": ("targets.csv", export_bytes, "text/csv")},
        ).json()
        assert commit["committed"] is True
        assert commit["added_count"] == 2

        active_only = client2.get("/api/targets").json()["items"]
        assert [item["name"] for item in active_only] == ["活动目标"]

        all_items = {
            item["name"]: item["archived"]
            for item in client2.get("/api/targets?include_archived=true").json()["items"]
        }
        assert all_items == {"活动目标": False, "归档目标": True}

        # Case-insensitive aliases and invalid archived values.
        alias_csv = "\n".join(
            [
                "name,archived",
                "t_true_1,TRUE",
                "t_true_2,Yes",
                "t_true_3,已归档",
                "t_true_4,是",
                "t_false_1,FALSE",
                "t_false_2,active",
                "t_false_3,正常",
                "t_false_4,",
                "t_bad_1,maybe",
                "t_bad_2,2",
            ]
        )
        alias_res = client2.post(
            "/api/targets/import",
            headers=CSRF_HEADERS,
            json={"content": alias_csv, "format": "csv", "conflict_strategy": "skip"},
        ).json()
        assert alias_res["added_count"] == 8
        assert alias_res["error_count"] == 2
        assert all(err["reason"] == "INVALID_ARCHIVED" for err in alias_res["errors"])
        alias_map = {item["name"]: item["archived"] for item in alias_res["added"]}
        assert alias_map == {
            "t_true_1": True,
            "t_true_2": True,
            "t_true_3": True,
            "t_true_4": True,
            "t_false_1": False,
            "t_false_2": False,
            "t_false_3": False,
            "t_false_4": False,
        }

        # Updating archived status via CSV preserves group_name and description.
        unarchive = client2.post(
            "/api/targets/import",
            headers=CSRF_HEADERS,
            json={
                "content": "name,archived\n归档目标,0\n",
                "format": "csv",
                "conflict_strategy": "update",
            },
        ).json()
        assert unarchive["updated_count"] == 1
        assert unarchive["updated"][0]["changed_fields"] == ["archived"]
        restored = {
            item["name"]: item for item in client2.get("/api/targets").json()["items"]
        }["归档目标"]
        assert restored["archived"] is False
        assert restored["group_name"] == "工程机械"
        assert restored["description"] == "retired item"


# ---------------------------------------------------------------------------
# Issue #22: Nested / overlapping allowed_video_roots deduplicated in /api/fs/browse
# ---------------------------------------------------------------------------


def test_gh_issue22_nested_and_symlink_roots_deduplicate_browse_video_total(
    tmp_path: Path,
) -> None:
    parent = tmp_path / "videos_parent"
    child = parent / "nested_child"
    sibling = tmp_path / "videos_sibling"
    child.mkdir(parents=True)
    sibling.mkdir(parents=True)

    child_video = child / "clip_only.mp4"
    child_video.write_bytes(b"mp4-child")

    app = create_app(Config(data_dir=tmp_path / "data"))
    with TestClient(app) as client:
        # 1. Parent + child root sharing 1 video -> top-level total == 1 (matches task collector).
        for root_order in ([str(parent), str(child)], [str(child), str(parent)]):
            set_res = client.put(
                "/api/settings",
                headers=CSRF_HEADERS,
                json={"allowed_video_roots": root_order},
            )
            assert set_res.status_code == 200
            browse = client.get("/api/fs/browse").json()
            assert len(browse["roots"]) == 2
            assert browse["recursive_video_count"] == 1
            assert len(collect_video_paths(root_order, root_order)) == 1
            # Each root entry remains individually browsable with its own count.
            for item in browse["roots"]:
                assert item["recursive_video_count"] == 1

        # 2. Add top-level video in parent + symlink in sibling pointing to child_video.
        (parent / "top.mkv").write_bytes(b"mkv-top")
        (sibling / "linked_clip.mp4").symlink_to(child_video)
        roots_3 = [str(parent), str(child), str(sibling)]
        assert (
            client.put(
                "/api/settings",
                headers=CSRF_HEADERS,
                json={"allowed_video_roots": roots_3},
            ).status_code
            == 200
        )
        browse3 = client.get("/api/fs/browse").json()
        assert len(browse3["roots"]) == 3
        assert browse3["recursive_video_count"] == 2
        assert len(collect_video_paths(roots_3, roots_3)) == 2


# ---------------------------------------------------------------------------
# Issue #23: Launcher reacquires lock & spawns fresh server after shutdown
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Ubuntu launcher script")
def test_gh_issue23_launcher_reacquires_lock_after_shutdown_and_rejects_foreign_503(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project dir"
    project.mkdir()
    shutil.copytree(ROOT / "scripts", project / "scripts")
    tools_dir = tmp_path / "tools"
    browser_log = tmp_path / "browser.log"
    dialog_log = tmp_path / "dialog.log"
    starts_log = tmp_path / "starts.log"
    home = tmp_path / "home"
    home.mkdir()
    data_dir = tmp_path / "data dir"
    env_file = tmp_path / "launcher.env"
    port = _free_port()
    env_file.write_text(
        f"HOST=127.0.0.1\nPORT={port}\nDATA_DIR={shlex.quote(str(data_dir))}\n",
        encoding="utf-8",
    )

    _executable(tools_dir / "xdg-open", 'printf "%s\\n" "$1" >> "$BROWSER_LOG"\n')
    _executable(tools_dir / "zenity", 'printf "%s\\n" "$@" >> "$DIALOG_LOG"\n')
    _executable(
        project / ".venv/bin/python",
        """
printf '%s\\n' "$$" >> "$STARTS_LOG"
exec "$TEST_PYTHON" "$@"
""",
    )
    env = {
        **os.environ,
        "HOME": str(home),
        "PATH": str(tools_dir) + os.pathsep + os.environ["PATH"],
        "PYTHONPATH": str(SOURCE_DIR),
        "TEST_PYTHON": sys.executable,
        "BROWSER_LOG": str(browser_log),
        "DIALOG_LOG": str(dialog_log),
        "STARTS_LOG": str(starts_log),
        "LAUNCHER_ENV_FILE": str(env_file),
        "FRAME_LABELER_NO_BROWSER": "0",
    }
    env.pop(LOCK_FD_ENV_VAR, None)

    # Simulate an old instance currently shutting down: holds flock + returns 503 shutting_down
    # for ~0.6s, then stops serving and releases the flock.
    data_dir.mkdir(parents=True)
    lock_path = data_dir / LOCK_FILE_NAME
    old_lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(old_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    expected_data_dir_id = hashlib.sha256(
        str(data_dir.resolve()).encode("utf-8")
    ).hexdigest()[:16]

    class ShuttingDownHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            payload = json.dumps(
                {
                    "service": SERVICE_NAME,
                    "status": "shutting_down",
                    "data_dir_id": expected_data_dir_id,
                }
            ).encode("utf-8")
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args) -> None:
            pass

    old_server = HTTPServer(("127.0.0.1", port), ShuttingDownHandler)
    old_server_thread = threading.Thread(target=old_server.serve_forever, daemon=True)
    old_server_thread.start()

    def _finish_old_shutdown() -> None:
        time.sleep(0.6)
        old_server.shutdown()
        old_server.server_close()
        fcntl.flock(old_lock_fd, fcntl.LOCK_UN)
        os.close(old_lock_fd)

    reaper = threading.Thread(target=_finish_old_shutdown, daemon=True)
    reaper.start()

    launch_script = project / "scripts/launch_frame_labeler.sh"
    procs = [
        subprocess.Popen(
            [launch_script],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(2)
    ]
    url = f"http://127.0.0.1:{port}"
    try:
        for p in procs:
            _, stderr = p.communicate(timeout=12)
            assert p.returncode == 0, stderr

        reaper.join(timeout=5)
        # Exactly ONE fresh server process should have been spawned!
        started_pids = starts_log.read_text(encoding="utf-8").splitlines()
        assert len(started_pids) == 1
        with httpx.Client(trust_env=False, timeout=3.0) as client:
            health = client.get(f"{url}/api/health")
            assert health.status_code == 200
            assert str(health.json()["pid"]) == started_pids[0]
            # Shut down cleanly.
            stop = client.post(
                f"{url}/api/system/shutdown",
                headers={"Origin": url, "X-Requested-With": SERVICE_NAME},
            )
            assert stop.status_code == 200
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
                p.wait(timeout=5)
        if starts_log.exists():
            for pid_text in starts_log.read_text(encoding="utf-8").splitlines():
                try:
                    os.kill(int(pid_text), signal.SIGTERM)
                except ProcessLookupError:
                    pass

    # Foreign HTTP 503 (non-frame-labeler body) must still fail immediately as port conflict.
    foreign_dir = tmp_path / "foreign_case"
    foreign_dir.mkdir()
    foreign_tools = foreign_dir / "tools"
    foreign_dialog = foreign_dir / "dialog.log"
    foreign_env_file = foreign_dir / "launcher.env"
    foreign_data = foreign_dir / "data"
    foreign_env_file.write_text(
        f"HOST=127.0.0.1\nPORT=8765\nDATA_DIR={shlex.quote(str(foreign_data))}\n",
        encoding="utf-8",
    )
    _executable(foreign_tools / "curl", 'printf \'{"service":"other","status":"down"}\\n503\'')
    _executable(foreign_tools / "zenity", 'printf "%s\\n" "$@" >> "$DIALOG_LOG"\n')
    foreign_res = subprocess.run(
        [launch_script],
        env={
            **env,
            "PATH": str(foreign_tools) + os.pathsep + os.environ["PATH"],
            "DIALOG_LOG": str(foreign_dialog),
            "LAUNCHER_ENV_FILE": str(foreign_env_file),
            "FRAME_LABELER_NO_BROWSER": "1",
        },
        capture_output=True,
        text=True,
        timeout=6,
    )
    assert foreign_res.returncode != 0
    assert "端口 8765 已被其他服务占用" in foreign_dialog.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Issue #26: Canonical preset derivation on PUT /api/settings and GET /api/settings
# ---------------------------------------------------------------------------


def test_gh_issue26_settings_preset_derivation_and_partial_override(tmp_path: Path) -> None:
    app = create_app(Config(data_dir=tmp_path / "data"))
    with TestClient(app) as client:
        # 1. Named preset + partial threshold override expands preset first, applies override,
        #    and derives effective preset == "custom".
        res1 = client.put(
            "/api/settings",
            headers=CSRF_HEADERS,
            json={
                "blank_filter": {"preset": "strict", "black_mean_max": 20.0},
                "dedup": {"preset": "strict", "max_hamming": 8},
            },
        )
        assert res1.status_code == 200
        body1 = res1.json()
        assert body1["blank_filter"]["preset"] == "custom"
        assert body1["blank_filter"]["black_mean_max"] == 20.0
        for key, expected in BLANK_FILTER_PRESETS["strict"].items():
            if key != "black_mean_max":
                assert body1["blank_filter"][key] == expected
        assert body1["dedup"]["preset"] == "custom"
        assert body1["dedup"]["max_hamming"] == 8

        # GET /api/settings persists derived "custom" label.
        reloaded1 = client.get("/api/settings").json()
        assert reloaded1["blank_filter"]["preset"] == "custom"
        assert reloaded1["dedup"]["preset"] == "custom"

        # 2. Restoring thresholds to an exact named preset re-derives that preset name.
        strict_black_mean = BLANK_FILTER_PRESETS["strict"]["black_mean_max"]
        res2 = client.put(
            "/api/settings",
            headers=CSRF_HEADERS,
            json={
                "blank_filter": {"black_mean_max": strict_black_mean},
                "dedup": {"preset": "standard", "max_hamming": DEDUP_PRESETS["strict"]},
            },
        )
        assert res2.status_code == 200
        body2 = res2.json()
        assert body2["blank_filter"]["preset"] == "strict"
        assert body2["dedup"]["preset"] == "strict"
        assert body2["dedup"]["max_hamming"] == DEDUP_PRESETS["strict"]

        # 3. Full payload carrying stale preset label + tweaked threshold derives "custom".
        stale_payload = {
            **BLANK_FILTER_PRESETS["standard"],
            "enabled": True,
            "preset": "standard",
            "solid_std_max": 7.5,
            "version": "blank-v1",
        }
        res3 = client.put(
            "/api/settings",
            headers=CSRF_HEADERS,
            json={"blank_filter": stale_payload},
        )
        assert res3.status_code == 200
        assert res3.json()["blank_filter"]["preset"] == "custom"
        assert res3.json()["blank_filter"]["solid_std_max"] == 7.5

        # 4. Pre-existing mismatched preset stored directly in SQLite is normalized on GET.
        now = utc_now()
        with app.state.database.write_tx() as conn:
            conn.execute(
                "UPDATE settings SET value_json = ?, updated_at = ? WHERE key = 'dedup'",
                (
                    json.dumps(
                        {
                            "enabled": True,
                            "scope": "TASK",
                            "preset": "standard",
                            "max_hamming": 9,
                            "version": "dhash64-v1",
                        }
                    ),
                    now,
                ),
            )
        reloaded2 = client.get("/api/settings").json()
        assert reloaded2["dedup"]["max_hamming"] == 9
        assert reloaded2["dedup"]["preset"] == "custom"


def test_secret_scrub_filter_preserves_uvicorn_access_formatter_args(tmp_path: Path) -> None:
    """SecretScrubFilter must preserve uvicorn.access 5-tuple args while scrubbing secrets."""
    import logging

    from uvicorn.logging import AccessFormatter

    from frame_labeler.security.secrets import SecretScrubFilter

    store = SecretStore(tmp_path / "secrets.json")
    store.set_api_key("ep_1", "sk-live-secret-999", "http://127.0.0.1:8000/v1", 1)
    scrub_filter = SecretScrubFilter(store)

    record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='%s - "%s %s HTTP/%s" %d',
        args=("127.0.0.1:54321", "GET", "/api/test?token=sk-live-secret-999", "1.1", 200),
        exc_info=None,
    )
    assert scrub_filter.filter(record) is True
    assert isinstance(record.args, tuple) and len(record.args) == 5

    formatter = AccessFormatter(fmt='%(client_addr)s - "%(request_line)s" %(status_code)s')
    rendered = formatter.format(record)
    assert "sk-live-secret-999" not in rendered
    assert "***REDACTED***" in rendered
    assert "200" in rendered
