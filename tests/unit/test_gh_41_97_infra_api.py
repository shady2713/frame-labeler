"""Regression tests for GitHub issues #41, #42, #63, #64, #65, #66, #67, #68, #69, #71, #72, #76."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import shlex
import shutil
import socket
import sqlite3
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from frame_labeler import SERVICE_NAME
from frame_labeler.__main__ import configure_server_logging
from frame_labeler.__main__ import main as cli_main
from frame_labeler.api.app import (
    LOCK_FD_ENV_VAR,
    LOCK_FILE_NAME,
    DataDirLock,
    create_app,
)
from frame_labeler.api.routes.system import (
    compute_data_dir_id,
    list_pending_frame_cleanups,
    record_pending_frame_cleanup,
)
from frame_labeler.config import Config, utc_now, validate_data_dir
from frame_labeler.db.connection import Database
from frame_labeler.db.migrations import V1_SETTINGS, migrate
from frame_labeler.scheduler.recovery import (
    ORPHAN_CLEANUP_SUSPENDED_SETTING_KEY,
    PENDING_FRAME_CLEANUPS_SETTING_KEY,
    _probe_frame_file,
    recover_startup,
)
from frame_labeler.security.paths import collect_video_paths, validate_video_file
from frame_labeler.security.secrets import SecretBindingError, SecretStore

ROOT = Path(__file__).resolve().parents[2]
SOURCE_DIR = ROOT / "src"
CSRF_HEADERS = {"Origin": "http://testserver", "X-Requested-With": SERVICE_NAME}


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _executable(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + body, encoding="utf-8")
    path.chmod(0o755)


def _seed_task_with_frame(
    db: Database,
    *,
    task_id: str,
    frame_id: int,
    file_name: str,
    task_status: str = "COMPLETED",
    preprocess_status: str = "RETAINED",
) -> None:
    now = utc_now()
    with db.write_tx() as conn:
        conn.execute(
            """
            INSERT INTO tasks (
                task_id, name, status, snapshot_json, endpoint_ids_json, created_at, updated_at
            ) VALUES (?, ?, ?, '{}', '[]', ?, ?)
            """,
            (task_id, f"Task {task_id}", task_status, now, now),
        )
        conn.execute(
            """
            INSERT INTO videos (
                video_id, task_id, sort_order, source_path, status, created_at, updated_at
            ) VALUES (?, ?, 0, '/videos/sample.mp4', 'DONE', ?, ?)
            """,
            (f"vid_{task_id}", task_id, now, now),
        )
        conn.execute(
            """
            INSERT INTO frames (
                frame_id, task_id, video_id, frame_index_in_video, target_t_ms,
                file_name, preprocess_status, created_at, updated_at
            ) VALUES (?, ?, ?, 0, 0, ?, ?, ?, ?)
            """,
            (frame_id, task_id, f"vid_{task_id}", file_name, preprocess_status, now, now),
        )


# ---------------------------------------------------------------------------
# Issue #41: Missing DB persists orphan cleanup suspension across restarts
# ---------------------------------------------------------------------------


def test_gh_41_missing_db_preserves_historical_frames_across_multiple_restarts_and_backup_restore(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    config = Config(data_dir=data_dir)
    config.prepare_directories()

    hist_dir = config.frames_dir / "historic_synthetic"
    hist_dir.mkdir(parents=True, exist_ok=True)
    hist_frame = hist_dir / "frame.jpg"
    Image.new("RGB", (32, 32), "navy").save(hist_frame, format="JPEG")
    orig_hash = _sha256(hist_frame)

    # Boot 1, 2, 3 without restoring DB: file path, count, and SHA-256 stay identical.
    for _ in range(3):
        with TestClient(create_app(config)) as client:
            assert client.get("/api/health").status_code == 200
            settings_body = client.get("/api/settings").json()
            assert set(settings_body.keys()) == set(V1_SETTINGS.keys())
            assert ORPHAN_CLEANUP_SUSPENDED_SETTING_KEY not in settings_body
        assert hist_frame.exists()
        assert _sha256(hist_frame) == orig_hash
        assert [p.name for p in hist_dir.iterdir()] == ["frame.jpg"]

    # Internal suspension flag is persisted in SQLite settings.
    db_check = Database(config.database_path)
    try:
        with db_check.read_snapshot() as conn:
            row = conn.execute(
                "SELECT value_json FROM settings WHERE key = ?",
                (ORPHAN_CLEANUP_SUSPENDED_SETTING_KEY,),
            ).fetchone()
            assert row is not None and json.loads(row[0]) is True
    finally:
        db_check.close()

    # Restore a real backup DB matching historic_synthetic (without suspension flag)
    # alongside a genuine orphan file -> historic frame preserved, orphan cleaned.
    backup_db_path = tmp_path / "backup.sqlite"
    backup_db = Database(backup_db_path)
    try:
        migrate(backup_db)
        _seed_task_with_frame(
            backup_db,
            task_id="historic_synthetic",
            frame_id=10,
            file_name="frame.jpg",
        )
        backup_db.checkpoint()
    finally:
        backup_db.close()

    for suffix in ("", "-wal", "-shm"):
        candidate = Path(f"{config.database_path}{suffix}")
        candidate.unlink(missing_ok=True)
    shutil.copy2(backup_db_path, config.database_path)

    orphan_dir = config.frames_dir / "stale_orphan"
    orphan_dir.mkdir(parents=True, exist_ok=True)
    orphan_file = orphan_dir / "junk.jpg"
    orphan_file.write_bytes(b"orphan")

    with TestClient(create_app(config)) as client:
        assert client.get("/api/health").status_code == 200
        with client.app.state.database.read_snapshot() as conn:
            frame_row = conn.execute(
                "SELECT preprocess_status FROM frames WHERE frame_id = 10"
            ).fetchone()
            assert frame_row is not None and frame_row["preprocess_status"] == "RETAINED"
    assert hist_frame.exists()
    assert _sha256(hist_frame) == orig_hash
    assert not orphan_file.exists()


def test_gh_41_normal_fresh_db_does_not_suspend_orphan_cleanup(tmp_path: Path) -> None:
    config = Config(data_dir=tmp_path / "clean_data")
    with TestClient(create_app(config)) as client:
        with client.app.state.database.read_snapshot() as conn:
            row = conn.execute(
                "SELECT value_json FROM settings WHERE key = ?",
                (ORPHAN_CLEANUP_SUSPENDED_SETTING_KEY,),
            ).fetchone()
            assert row is None

    orphan_dir = config.frames_dir / "orphan_task"
    orphan_dir.mkdir(parents=True, exist_ok=True)
    orphan_file = orphan_dir / "junk.jpg"
    orphan_file.write_bytes(b"orphan")

    with TestClient(create_app(config)):
        pass
    assert not orphan_file.exists()


# ---------------------------------------------------------------------------
# Issue #42: Transient OS errnos (ESTALE, ETIMEDOUT, etc.) never drop frames
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "transient_errno",
    [
        errno.ESTALE,
        errno.ETIMEDOUT,
        errno.EIO,
        errno.EACCES,
        errno.EINTR,
    ],
)
def test_gh_42_transient_io_errnos_preserve_retained_frames_across_rounds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    transient_errno: int,
) -> None:
    config = Config(data_dir=tmp_path / f"data_{transient_errno}")
    config.prepare_directories()
    db = Database(config.database_path)
    migrate(db)
    _seed_task_with_frame(db, task_id="t1", frame_id=1, file_name="frame.jpg")

    task_dir = config.frames_dir / "t1"
    task_dir.mkdir(parents=True, exist_ok=True)
    frame_path = task_dir / "frame.jpg"
    Image.new("RGB", (32, 32), "teal").save(frame_path, format="JPEG")
    orig_hash = _sha256(frame_path)

    real_open = Image.open

    def _inject_transient(path: Any, *args: Any, **kwargs: Any) -> Any:
        if Path(path).name == "frame.jpg":
            raise OSError(transient_errno, "simulated transient storage failure")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(Image, "open", _inject_transient)
    try:
        for _ in range(3):
            report = recover_startup(config, db, db_existed_before_startup=True)
            assert report.missing_frames == 0
            assert frame_path.exists()
            assert _sha256(frame_path) == orig_hash
            with db.read_snapshot() as conn:
                status = conn.execute(
                    "SELECT preprocess_status FROM frames WHERE frame_id = 1"
                ).fetchone()[0]
                assert status == "RETAINED"

        # Once transient fault clears, re-verification succeeds cleanly.
        monkeypatch.setattr(Image, "open", real_open)
        report_ok = recover_startup(config, db, db_existed_before_startup=True)
        assert report_ok.missing_frames == 0
        assert frame_path.exists()
        assert _sha256(frame_path) == orig_hash
    finally:
        db.close()


def test_gh_42_task_dir_stat_transient_error_and_confirmed_missing_corrupt_controls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = Config(data_dir=tmp_path / "data")
    config.prepare_directories()
    db = Database(config.database_path)
    migrate(db)
    now = utc_now()
    with db.write_tx() as conn:
        conn.execute(
            """
            INSERT INTO tasks (
                task_id, name, status, snapshot_json, endpoint_ids_json, created_at, updated_at
            ) VALUES ('t1', 'T1', 'COMPLETED', '{}', '[]', ?, ?)
            """,
            (now, now),
        )
        conn.execute(
            """
            INSERT INTO videos (
                video_id, task_id, sort_order, source_path, status, created_at, updated_at
            ) VALUES ('v1', 't1', 0, '/videos/a.mp4', 'DONE', ?, ?)
            """,
            (now, now),
        )
        conn.execute(
            """
            INSERT INTO frames (
                frame_id, task_id, video_id, frame_index_in_video, target_t_ms,
                file_name, preprocess_status, created_at, updated_at
            ) VALUES
                (1, 't1', 'v1', 0, 0, 'missing.jpg', 'RETAINED', ?, ?),
                (2, 't1', 'v1', 1, 1000, 'truncated.jpg', 'RETAINED', ?, ?),
                (3, 't1', 'v1', 2, 2000, 'valid.jpg', 'RETAINED', ?, ?)
            """,
            (now, now, now, now, now, now),
        )

    task_dir = config.frames_dir / "t1"
    task_dir.mkdir(parents=True, exist_ok=True)
    valid_path = task_dir / "valid.jpg"
    Image.new("RGB", (32, 32), "orange").save(valid_path, format="JPEG")
    truncated_path = task_dir / "truncated.jpg"
    truncated_path.write_bytes(valid_path.read_bytes()[:40])

    # Verify task_dir lstat ESTALE returns TRANSIENT_IO (task_dir check is inside try).
    real_lstat = os.lstat

    def _stale_task_dir(path: Any, *args: Any, **kwargs: Any) -> Any:
        if Path(path) == task_dir:
            raise OSError(errno.ESTALE, "stale NFS handle")
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", _stale_task_dir)
    assert _probe_frame_file(task_dir, "valid.jpg") == "TRANSIENT_IO"
    monkeypatch.setattr(os, "lstat", real_lstat)

    try:
        # Round 1: confirmed missing + confirmed truncated become MISSING_FILE; valid stays.
        r1 = recover_startup(config, db, db_existed_before_startup=True)
        assert r1.missing_frames == 2
        with db.read_snapshot() as conn:
            statuses = dict(
                conn.execute("SELECT frame_id, preprocess_status FROM frames").fetchall()
            )
            assert statuses == {1: "MISSING_FILE", 2: "MISSING_FILE", 3: "RETAINED"}
        assert valid_path.exists()

        # Round 2: confirmed truncated file is removed while valid.jpg remains.
        recover_startup(config, db, db_existed_before_startup=True)
        assert not truncated_path.exists()
        assert valid_path.exists()
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Issue #64: Headerless ID target import and explicit header_mode
# ---------------------------------------------------------------------------


def test_gh_64_headerless_id_rows_and_explicit_header_mode(tmp_path: Path) -> None:
    app = create_app(Config(data_dir=tmp_path / "data"))
    with TestClient(app) as client:
        # Headerless CSV starting with ID,证件 succeeds in auto mode.
        r_csv = client.post(
            "/api/targets/import",
            headers=CSRF_HEADERS,
            json={"content": "ID,证件\n护照,证件\n", "format": "auto"},
        )
        assert r_csv.status_code == 200
        body_csv = r_csv.json()
        assert body_csv["committed"] is True
        assert body_csv["added_count"] == 2
        assert {item["name"] for item in body_csv["added"]} == {"ID", "护照"}

        # Headerless TSV starting with ID\t证件 succeeds in auto mode (dry_run preview).
        r_tsv = client.post(
            "/api/targets/import",
            headers=CSRF_HEADERS,
            json={"content": "ID\t证件\n驾照\t证件\n", "format": "txt", "dry_run": True},
        )
        assert r_tsv.status_code == 200
        body_tsv = r_tsv.json()
        assert body_tsv["error_count"] == 0
        assert body_tsv["added_count"] == 1
        assert body_tsv["conflict_count"] == 1

        # Explicit header_mode=headerless imports header-like rows as literal data via JSON,
        # query parameter, and multipart form.
        r_hl_json = client.post(
            "/api/targets/import",
            headers=CSRF_HEADERS,
            json={
                "content": "name,group_name\n卡车,车辆\n",
                "format": "csv",
                "header_mode": "headerless",
            },
        )
        assert r_hl_json.status_code == 200
        assert r_hl_json.json()["committed"] is True
        assert {item["name"] for item in r_hl_json.json()["added"]} == {"name", "卡车"}

        r_hl_form = client.post(
            "/api/targets/import",
            headers=CSRF_HEADERS,
            files={
                "file": ("targets.txt", "名称\t分组\n巴士\t车辆\n".encode("utf-8"), "text/plain")
            },
            data={"header_mode": "headerless"},
        )
        assert r_hl_form.status_code == 200
        assert r_hl_form.json()["committed"] is True
        assert {item["name"] for item in r_hl_form.json()["added"]} == {"名称", "巴士"}

        r_hl_query = client.post(
            "/api/targets/import?header_mode=headerless&dry_run=true",
            headers=CSRF_HEADERS,
            content="ID,分组\n",
            # Use text/csv raw body
        )
        assert r_hl_query.status_code == 400  # non-JSON without text/csv content-type
        r_hl_raw = client.post(
            "/api/targets/import?header_mode=headerless&dry_run=true",
            headers={**CSRF_HEADERS, "Content-Type": "text/csv"},
            content="ID,分组\n",
        )
        assert r_hl_raw.status_code == 200
        assert r_hl_raw.json()["error_count"] == 0
        assert r_hl_raw.json()["conflict_count"] == 1

        # Explicit header_mode=header rejects headerless data cleanly.
        r_req_bad = client.post(
            "/api/targets/import",
            headers=CSRF_HEADERS,
            json={"content": "ID,证件\n护照,证件\n", "header_mode": "header"},
        )
        assert r_req_bad.status_code == 200
        assert r_req_bad.json()["committed"] is False
        assert r_req_bad.json()["errors"][0]["reason"] == "UNKNOWN_HEADER_COLUMN"

        # Explicit header_mode=header accepts valid structured header.
        r_req_ok = client.post(
            "/api/targets/import",
            headers=CSRF_HEADERS,
            json={"content": "name,group_name\n火车,车辆\n", "header_mode": "header"},
        )
        assert r_req_ok.status_code == 200
        assert r_req_ok.json()["committed"] is True
        assert r_req_ok.json()["added_count"] == 1

        # Invalid header_mode -> 400.
        r_bad_mode = client.post(
            "/api/targets/import",
            headers=CSRF_HEADERS,
            json={"content": "a\n", "header_mode": "bogus"},
        )
        assert r_bad_mode.status_code == 400


# ---------------------------------------------------------------------------
# Issue #65 + #55 contract + #66: Endpoint secret rebind, rollback, limiter, expected_fields
# ---------------------------------------------------------------------------


def test_gh_65_post_replace_chmod_error_still_updates_secret_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SecretStore(tmp_path / "secrets.json")
    real_chmod = os.chmod

    def _fail_chmod(path: Any, mode: int, *args: Any, **kwargs: Any) -> None:
        if Path(path) == store.path:
            raise OSError(errno.EPERM, "chmod blocked after replace")
        real_chmod(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "chmod", _fail_chmod)
    store.set_api_key("ep_1", "sk-post-replace-ok", "http://127.0.0.1:8000/v1", 1)
    assert "sk-post-replace-ok" in store.known_secrets()
    assert store.get_bound_api_key("ep_1", "http://127.0.0.1:8000/v1", 1) == "sk-post-replace-ok"


def test_gh_65_rebind_oserror_rolls_back_cleanly_or_reports_partial_state_without_leaks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(Config(data_dir=tmp_path / "data"))
    secret_val = "sk-super-secret-do-not-expose-65"
    with TestClient(app) as client:
        created = client.post(
            "/api/endpoints",
            headers=CSRF_HEADERS,
            json={
                "name": "node-65",
                "base_url": "http://127.0.0.1:8000/v1",
                "model": "vl-v1",
                "max_concurrency": 4,
                "api_key": secret_val,
            },
        ).json()
        ep_id = created["endpoint_id"]
        store: SecretStore = app.state.secret_store

        # 1. Rebind ENOSPC -> DB rolls back to v1, limiter reverts to 4, old secret still valid!
        real_rebind = store.rebind_api_key_version

        def _fail_rebind_enospc(*args: Any, **kwargs: Any) -> bool:
            raise OSError(errno.ENOSPC, f"no space writing {store.path}")

        monkeypatch.setattr(store, "rebind_api_key_version", _fail_rebind_enospc)
        r_enospc = client.put(
            f"/api/endpoints/{ep_id}",
            headers=CSRF_HEADERS,
            json={"model": "vl-v2", "max_concurrency": 8},
        )
        monkeypatch.setattr(store, "rebind_api_key_version", real_rebind)
        assert r_enospc.status_code == 507
        body_enospc = r_enospc.json()
        assert body_enospc["error_code"] == "ENOSPC"
        assert body_enospc["detail"]["rolled_back"] is True
        assert body_enospc["detail"]["config_version"] == 1
        assert secret_val not in r_enospc.text
        assert str(store.path) not in r_enospc.text
        assert app.state.enospc is True
        assert app.state.limiter_pool.snapshot(ep_id).max_concurrency == 4

        cur = client.get(f"/api/endpoints/{ep_id}").json()
        assert cur["config_version"] == 1
        assert cur["model"] == "vl-v1"
        assert cur["max_concurrency"] == 4
        assert store.get_bound_api_key(ep_id, "http://127.0.0.1:8000/v1", 1) == secret_val

        # Retry succeeds cleanly after fault clears.
        r_retry = client.put(
            f"/api/endpoints/{ep_id}",
            headers=CSRF_HEADERS,
            json={"model": "vl-v2", "max_concurrency": 6},
        )
        assert r_retry.status_code == 200
        assert r_retry.json()["config_version"] == 2
        assert store.get_bound_api_key(ep_id, "http://127.0.0.1:8000/v1", 2) == secret_val

        # 2. Rebind OSError where DB rollback ALSO fails -> 500 stating v3 saved & reconfigure key.
        real_write_tx = app.state.database.write_tx
        write_calls = {"count": 0}

        def _fail_second_write_tx() -> Any:
            write_calls["count"] += 1
            if write_calls["count"] >= 2:
                raise sqlite3.OperationalError("simulated rollback db error")
            return real_write_tx()

        def _fail_rebind_eacces(*args: Any, **kwargs: Any) -> bool:
            raise OSError(errno.EACCES, f"denied {store.path}")

        monkeypatch.setattr(app.state.database, "write_tx", _fail_second_write_tx)
        monkeypatch.setattr(store, "rebind_api_key_version", _fail_rebind_eacces)
        r_partial = client.put(
            f"/api/endpoints/{ep_id}",
            headers=CSRF_HEADERS,
            json={"model": "vl-v3", "max_concurrency": 2},
        )
        monkeypatch.setattr(app.state.database, "write_tx", real_write_tx)
        monkeypatch.setattr(store, "rebind_api_key_version", real_rebind)
        assert r_partial.status_code == 500
        body_partial = r_partial.json()
        assert "v3" in body_partial["message"]
        assert body_partial["detail"]["config_saved"] is True
        assert body_partial["detail"]["secret_bound"] is False
        assert body_partial["detail"]["rolled_back"] is False
        assert secret_val not in r_partial.text
        assert str(store.path) not in r_partial.text
        assert app.state.limiter_pool.snapshot(ep_id).max_concurrency == 2

        # 3. set_api_key OSError in Step 3 -> 507 stating v4 saved & reconfigure key.
        real_set_key = store.set_api_key

        def _fail_set_enospc(*args: Any, **kwargs: Any) -> None:
            raise OSError(errno.ENOSPC, f"disk full {store.path}")

        monkeypatch.setattr(store, "set_api_key", _fail_set_enospc)
        r_set_fail = client.put(
            f"/api/endpoints/{ep_id}",
            headers=CSRF_HEADERS,
            json={"max_concurrency": 3, "api_key": "sk-new-secret-never-leak"},
        )
        monkeypatch.setattr(store, "set_api_key", real_set_key)
        assert r_set_fail.status_code == 507
        assert "v4" in r_set_fail.json()["message"]
        assert r_set_fail.json()["detail"]["config_saved"] is True
        assert "sk-new-secret-never-leak" not in r_set_fail.text
        assert str(store.path) not in r_set_fail.text
        assert app.state.limiter_pool.snapshot(ep_id).max_concurrency == 3


def test_gh_55_contract_limiter_updated_immediately_after_step2_with_version_when_supported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(Config(data_dir=tmp_path / "data"))
    with TestClient(app) as client:
        created = client.post(
            "/api/endpoints",
            headers=CSRF_HEADERS,
            json={
                "name": "node-55",
                "base_url": "http://127.0.0.1:8000/v1",
                "model": "vl-v1",
                "max_concurrency": 6,
                "api_key": "sk-test-55",
            },
        ).json()
        ep_id = created["endpoint_id"]

        events: list[tuple[str, Any]] = []

        class VersionedLimiterStub:
            def set_limit(
                self, eid: str, max_concurrency: int, *, version: int | None = None
            ) -> None:
                events.append(("set_limit", (eid, max_concurrency, version)))

        app.state.limiter_pool = VersionedLimiterStub()
        real_rebind = app.state.secret_store.rebind_api_key_version

        def _trace_rebind(*args: Any, **kwargs: Any) -> bool:
            events.append(("rebind", kwargs.get("new_config_version")))
            return real_rebind(*args, **kwargs)

        monkeypatch.setattr(app.state.secret_store, "rebind_api_key_version", _trace_rebind)
        resp = client.put(
            f"/api/endpoints/{ep_id}",
            headers=CSRF_HEADERS,
            json={"max_concurrency": 2},
        )
        assert resp.status_code == 200
        # First set_limit happens immediately after Step 2, BEFORE Step 3 rebind!
        assert events[0] == ("set_limit", (ep_id, 2, 2))
        assert events[1] == ("rebind", 2)


def test_gh_66_endpoint_expected_fields_allows_disjoint_and_blocks_stale_overwrite(
    tmp_path: Path,
) -> None:
    app = create_app(Config(data_dir=tmp_path / "data"))
    with TestClient(app) as client:
        ep = client.post(
            "/api/endpoints",
            headers=CSRF_HEADERS,
            json={
                "name": "Node-A",
                "base_url": "http://127.0.0.1:8000/v1",
                "model": "demo",
                "enabled": True,
            },
        ).json()
        ep_id = ep["endpoint_id"]

        # Window A disables endpoint.
        r_a = client.put(
            f"/api/endpoints/{ep_id}",
            headers=CSRF_HEADERS,
            json={
                "enabled": False,
                "expected_config_version": 1,
                "expected_fields": {"enabled": True},
            },
        )
        assert r_a.status_code == 200
        assert r_a.json()["enabled"] is False
        assert r_a.json()["config_version"] == 1

        # Window B renames only -> disjoint edit succeeds without re-enabling!
        r_b = client.put(
            f"/api/endpoints/{ep_id}",
            headers=CSRF_HEADERS,
            json={
                "name": "Node-A-Renamed",
                "expected_config_version": 1,
                "expected_fields": {"name": "Node-A"},
            },
        )
        assert r_b.status_code == 200
        assert r_b.json()["name"] == "Node-A-Renamed"
        assert r_b.json()["enabled"] is False
        assert r_b.json()["config_version"] == 1

        # Stale window C tries to submit old enabled=True expectation -> 409!
        r_c = client.put(
            f"/api/endpoints/{ep_id}",
            headers=CSRF_HEADERS,
            json={
                "name": "Node-C",
                "enabled": True,
                "expected_config_version": 1,
                "expected_fields": {"enabled": True},
            },
        )
        assert r_c.status_code == 409
        cur = client.get(f"/api/endpoints/{ep_id}").json()
        assert cur["name"] == "Node-A-Renamed"
        assert cur["enabled"] is False

        # Unknown expected_fields key -> 422.
        r_bad = client.put(
            f"/api/endpoints/{ep_id}",
            headers=CSRF_HEADERS,
            json={"name": "Node-D", "expected_fields": {"model": "demo"}},
        )
        assert r_bad.status_code == 422


# ---------------------------------------------------------------------------
# Issue #63 & #76: Settings optimistic concurrency + canonical video eligibility/dedup
# ---------------------------------------------------------------------------


def test_gh_63_settings_expected_values_preserves_disjoint_and_rejects_conflicts(
    tmp_path: Path,
) -> None:
    app = create_app(Config(data_dir=tmp_path / "data"))
    with TestClient(app) as client:
        init = client.put(
            "/api/settings",
            headers=CSRF_HEADERS,
            json={"min_free_disk_gb": 0.1, "default_frame_interval_sec": 5.0},
        )
        assert init.status_code == 200

        # Window A updates min_free_disk_gb 0.1 -> 4.0 (float tolerance verified).
        r_a = client.put(
            "/api/settings",
            headers=CSRF_HEADERS,
            json={
                "min_free_disk_gb": 4.0,
                "expected_values": {"min_free_disk_gb": 0.1 + 1e-12},
            },
        )
        assert r_a.status_code == 200
        assert r_a.json()["min_free_disk_gb"] == 4.0

        # Window B updates only default_frame_interval_sec 5.0 -> 3.0 -> both preserved!
        r_b = client.put(
            "/api/settings",
            headers=CSRF_HEADERS,
            json={
                "default_frame_interval_sec": 3.0,
                "expected_values": {"default_frame_interval_sec": 5.0},
            },
        )
        assert r_b.status_code == 200
        assert r_b.json()["min_free_disk_gb"] == 4.0
        assert r_b.json()["default_frame_interval_sec"] == 3.0

        # Stale Window C submits old threshold expectation -> 409 listing conflicting field!
        r_c = client.put(
            "/api/settings",
            headers=CSRF_HEADERS,
            json={
                "min_free_disk_gb": 0.1,
                "expected_values": {
                    "min_free_disk_gb": 0.1,
                    "inference_defaults": {"batch_size": 99},
                },
            },
        )
        assert r_c.status_code == 409
        body_c = r_c.json()
        assert body_c["error_code"] == "CONFLICT"
        assert set(body_c["detail"]["conflicting_fields"]) == {
            "min_free_disk_gb",
            "inference_defaults.batch_size",
        }

        # GET /api/settings remains exact V1_SETTINGS keys and values intact.
        final = client.get("/api/settings").json()
        assert set(final.keys()) == set(V1_SETTINGS.keys())
        assert final["min_free_disk_gb"] == 4.0
        assert final["default_frame_interval_sec"] == 3.0


def test_gh_76_canonical_video_eligibility_dedup_and_validate_video_file_ebadf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "videos"
    sub = root / "sub"
    other = root / "other"
    outside = tmp_path / "outside"
    for d in (sub, other, outside):
        d.mkdir(parents=True, exist_ok=True)

    v1 = sub / "clip1.mp4"
    v2 = other / "clip2.mov"
    evil = outside / "secret.mp4"
    v1.write_bytes(b"mp4")
    v2.write_bytes(b"mov")
    evil.write_bytes(b"evil")

    # Extensionless symlink to allowed video + duplicate symlink to v1 + escaping symlink.
    (sub / "alias_no_ext").symlink_to(v2)
    (sub / "a_dup_link.mp4").symlink_to(v1)
    (sub / "escape_link.mp4").symlink_to(evil)

    app = create_app(Config(data_dir=tmp_path / "data"))
    with TestClient(app) as client:
        r_set = client.put(
            "/api/settings",
            headers=CSRF_HEADERS,
            json={"allowed_video_roots": [str(root)]},
        )
        assert r_set.status_code == 200

        browse_sub = client.get("/api/fs/browse", params={"path": str(sub)}).json()
        collected_sub = collect_video_paths([sub], [root])
        assert {item["path"] for item in browse_sub["videos"]} == {str(p) for p in collected_sub}
        assert browse_sub["video_count"] == len(collected_sub) == 2
        assert browse_sub["recursive_video_count"] == 2
        # Non-symlink file name wins over earlier-sorting symlink alias for same canonical file.
        by_path = {item["path"]: item for item in browse_sub["videos"]}
        assert by_path[str(v1.resolve())]["name"] == "clip1.mp4"
        assert by_path[str(v2.resolve())]["name"] == "alias_no_ext"

        browse_root = client.get("/api/fs/browse", params={"path": str(root)}).json()
        collected_root = collect_video_paths([root], [root])
        assert browse_root["recursive_video_count"] == len(collected_root) == 2

    # validate_video_file does NOT swallow EBADF/EIO into FileNotFoundError.
    v1_resolved = v1.resolve()
    real_stat = os.stat

    def _raise_ebadf(path: Any, *args: Any, **kwargs: Any) -> Any:
        if Path(path) == v1_resolved:
            raise OSError(errno.EBADF, "bad file descriptor")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", _raise_ebadf)
    with pytest.raises(OSError) as exc_info:
        validate_video_file(v1, [root])
    assert not isinstance(exc_info.value, FileNotFoundError)
    assert exc_info.value.errno == errno.EBADF
    monkeypatch.setattr(os, "stat", real_stat)

    with pytest.raises(FileNotFoundError):
        validate_video_file(sub / "nonexistent.mp4", [root])
    with pytest.raises(FileNotFoundError):
        validate_video_file(sub, [root])


# ---------------------------------------------------------------------------
# Issue #67 & #68: data_dir_id conflict detection & ENOSPC retryable shutdown
# ---------------------------------------------------------------------------


def test_gh_67_launcher_rejects_different_data_dir_on_same_port_running_and_shutting_down(
    tmp_path: Path,
) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    shutil.copytree(ROOT / "scripts", project / "scripts")
    tools_dir = tmp_path / "tools"
    browser_log = tmp_path / "browser.log"
    dialog_log = tmp_path / "dialog.log"
    starts_log = tmp_path / "starts.log"
    home = tmp_path / "home"
    home.mkdir()
    dir_a = tmp_path / "data_a"
    dir_b = tmp_path / "data_b"
    dir_a.mkdir()
    dir_b.mkdir()
    env_file = tmp_path / "launcher.env"
    port = _free_port()
    env_file.write_text(
        f"HOST=127.0.0.1\nPORT={port}\nDATA_DIR={shlex.quote(str(dir_b))}\n",
        encoding="utf-8",
    )

    _executable(tools_dir / "xdg-open", 'printf "%s\\n" "$1" >> "$BROWSER_LOG"\n')
    _executable(tools_dir / "zenity", 'printf "%s\\n" "$@" >> "$DIALOG_LOG"\n')
    _executable(
        project / ".venv/bin/python",
        'printf "%s\\n" "$$" >> "$STARTS_LOG"\nexit 0\n',
    )

    id_a = compute_data_dir_id(dir_a)
    mode = {"code": 200, "body": {"service": SERVICE_NAME, "pid": 123, "data_dir_id": id_a}}

    class MockHealthHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            raw = json.dumps(mode["body"]).encode("utf-8")
            self.send_response(mode["code"])
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", port), MockHealthHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    env = {
        **os.environ,
        "HOME": str(home),
        "PATH": str(tools_dir) + os.pathsep + os.environ["PATH"],
        "BROWSER_LOG": str(browser_log),
        "DIALOG_LOG": str(dialog_log),
        "STARTS_LOG": str(starts_log),
        "LAUNCHER_ENV_FILE": str(env_file),
        "FRAME_LABELER_NO_BROWSER": "0",
    }
    try:
        # 1. Running instance from DATA_DIR A -> B fails fast with DATA_DIR conflict!
        r1 = subprocess.run(
            [project / "scripts/launch_frame_labeler.sh"],
            env=env,
            capture_output=True,
            text=True,
            timeout=6,
        )
        assert r1.returncode != 0
        assert "DATA_DIR" in r1.stderr
        assert not browser_log.exists()
        assert not starts_log.exists()

        # 2. Shutting-down (503) instance from DATA_DIR A -> B also fails fast!
        mode["code"] = 503
        mode["body"] = {
            "service": SERVICE_NAME,
            "pid": 123,
            "status": "shutting_down",
            "data_dir_id": id_a,
        }
        r2 = subprocess.run(
            [project / "scripts/launch_frame_labeler.sh"],
            env=env,
            capture_output=True,
            text=True,
            timeout=6,
        )
        assert r2.returncode != 0
        assert "DATA_DIR" in r2.stderr
        assert not browser_log.exists()

        # 3. Same DATA_DIR B with retryable shutdown (503 + shutdown_retryable=True) -> fails fast!
        id_b = compute_data_dir_id(dir_b)
        mode["code"] = 503
        mode["body"] = {
            "service": SERVICE_NAME,
            "pid": 456,
            "status": "shutting_down",
            "shutdown_retryable": True,
            "data_dir_id": id_b,
        }
        r3 = subprocess.run(
            [project / "scripts/launch_frame_labeler.sh"],
            env=env,
            capture_output=True,
            text=True,
            timeout=6,
        )
        assert r3.returncode != 0
        assert "可重试停服" in r3.stderr
        assert not browser_log.exists()
    finally:
        server.shutdown()
        server.server_close()


def test_gh_68_shutdown_enospc_returns_507_with_report_and_retryable_health(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shutdown_called: list[int] = []
    config = Config(data_dir=tmp_path / "data")
    app = create_app(config, request_shutdown=lambda: shutdown_called.append(1))
    with TestClient(app) as client:
        _seed_task_with_frame(
            app.state.database,
            task_id="t_run",
            frame_id=1,
            file_name="f.jpg",
            task_status="RUNNING",
        )
        real_checkpoint = app.state.database.checkpoint

        def _fail_enospc() -> None:
            raise sqlite3.OperationalError("database or disk is full")

        monkeypatch.setattr(app.state.database, "checkpoint", _fail_enospc)
        r_507 = client.post("/api/system/shutdown", headers=CSRF_HEADERS)
        assert r_507.status_code == 507
        body = r_507.json()
        assert body["error_code"] == "ENOSPC"
        assert body["detail"]["paused_tasks"] == 1
        assert body["detail"]["shutdown_retryable"] is True
        assert "1" in body["message"]
        assert shutdown_called == []

        # /api/health reports 503 + shutdown_retryable=True + data_dir_id.
        h = client.get("/api/health")
        assert h.status_code == 503
        assert h.json()["status"] == "shutting_down"
        assert h.json()["shutdown_retryable"] is True
        assert h.json()["data_dir_id"] == compute_data_dir_id(config.data_dir)

        # Retry after freeing space succeeds and arms shutdown callback.
        monkeypatch.setattr(app.state.database, "checkpoint", real_checkpoint)
        r_ok = client.post("/api/system/shutdown", headers=CSRF_HEADERS)
        assert r_ok.status_code == 200
        assert r_ok.json()["status"] == "shutting_down"
        assert shutdown_called == [1]

        # After shutdown_requested=True, health 503 omits shutdown_retryable.
        h2 = client.get("/api/health")
        assert h2.status_code == 503
        assert "shutdown_retryable" not in h2.json()


# ---------------------------------------------------------------------------
# Issue #69: Pending frame cleanups survive restart & resilient startup scan
# ---------------------------------------------------------------------------


def test_gh_69_pending_frame_cleanups_persist_across_restart_and_unreadable_dir_does_not_crash(
    tmp_path: Path,
) -> None:
    if os.geteuid() == 0:
        pytest.skip("root bypasses chmod 0o500 permission checks")

    config = Config(data_dir=tmp_path / "data")
    locked_task_dir = config.frames_dir / "t_locked"
    other_orphan_dir = config.frames_dir / "t_other_orphan"
    unreadable_dir = config.frames_dir / "t_unreadable"

    with TestClient(create_app(config)) as client:
        locked_task_dir.mkdir(parents=True, exist_ok=True)
        (locked_task_dir / "frame.jpg").write_bytes(b"img")
        record_pending_frame_cleanup(
            client.app.state,
            task_id="t_locked",
            remaining_path=str(locked_task_dir),
            error="permission denied",
        )
        # Internal setting not leaked to GET /api/settings.
        settings_body = client.get("/api/settings").json()
        assert PENDING_FRAME_CLEANUPS_SETTING_KEY not in settings_body
        assert len(list_pending_frame_cleanups(client.app.state)) == 1

    other_orphan_dir.mkdir(parents=True, exist_ok=True)
    (other_orphan_dir / "stale.jpg").write_bytes(b"stale")
    unreadable_dir.mkdir(parents=True, exist_ok=True)
    (unreadable_dir / "x.jpg").write_bytes(b"x")

    locked_task_dir.chmod(0o500)
    unreadable_dir.chmod(0o000)
    try:
        # Restart while t_locked & t_unreadable cannot be removed: startup succeeds,
        # other_orphan_dir is cleaned, and t_locked remains hydrated in status!
        with TestClient(create_app(config)) as client:
            status = client.get("/api/system/status").json()
            assert [item["task_id"] for item in status["pending_frame_cleanups"]] == ["t_locked"]
            assert not (other_orphan_dir / "stale.jpg").exists()
    finally:
        locked_task_dir.chmod(0o700)
        unreadable_dir.chmod(0o700)

    # Restore permissions and restart: startup reconciles & clears persisted record completely!
    with TestClient(create_app(config)) as client:
        status = client.get("/api/system/status").json()
        assert status["pending_frame_cleanups"] == []
        assert not locked_task_dir.exists()
        with client.app.state.database.read_snapshot() as conn:
            row = conn.execute(
                "SELECT value_json FROM settings WHERE key = ?",
                (PENDING_FRAME_CLEANUPS_SETTING_KEY,),
            ).fetchone()
            assert row is None


# ---------------------------------------------------------------------------
# Issue #71: Reject invalid DATA_DIR before lock/log, export ALLOWED_HOSTS, FD cleanup
# ---------------------------------------------------------------------------


def test_gh_71_invalid_data_dir_rejected_before_creating_lock_or_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "fake_home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    with pytest.raises(ValueError, match="DATA_DIR"):
        validate_data_dir(Path("/"))
    with pytest.raises(ValueError, match="DATA_DIR"):
        validate_data_dir(fake_home)

    with pytest.raises(ValueError, match="DATA_DIR"):
        DataDirLock.acquire(fake_home)
    with pytest.raises(ValueError, match="DATA_DIR"):
        configure_server_logging(Config(data_dir=fake_home))

    monkeypatch.setenv("DATA_DIR", str(fake_home))
    assert cli_main() == 1
    assert not (fake_home / LOCK_FILE_NAME).exists()
    assert not (fake_home / "logs").exists()


def test_gh_71_adopt_env_fd_marks_cloexec_on_early_return_and_unlocks_on_post_flock_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Early return (missing lock file): FD still marked non-inheritable and NOT closed.
    dummy_file = tmp_path / "dummy.lock"
    dummy_file.write_text("", encoding="utf-8")
    fd = os.open(dummy_file, os.O_RDWR)
    try:
        os.set_inheritable(fd, True)
        monkeypatch.setenv(LOCK_FD_ENV_VAR, str(fd))
        assert DataDirLock._try_adopt_env_fd(tmp_path / "nonexistent.lock") is None
        assert LOCK_FD_ENV_VAR not in os.environ
        assert os.get_inheritable(fd) is False
    finally:
        os.close(fd)

    # Post-flock error unlocks FD so lock isn't left stranded.
    lock_dir = tmp_path / "lock_dir"
    lock_dir.mkdir()
    lock_path = lock_dir / LOCK_FILE_NAME
    fd2 = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        monkeypatch.setenv(LOCK_FD_ENV_VAR, str(fd2))
        real_set_inheritable = os.set_inheritable
        calls = {"n": 0}

        def _fail_second_set_inheritable(target_fd: int, inheritable: bool) -> None:
            calls["n"] += 1
            if calls["n"] >= 2:
                raise RuntimeError("simulated post-flock failure")
            real_set_inheritable(target_fd, inheritable)

        monkeypatch.setattr(os, "set_inheritable", _fail_second_set_inheritable)
        with pytest.raises(RuntimeError, match="simulated post-flock failure"):
            DataDirLock._try_adopt_env_fd(lock_path)
        monkeypatch.setattr(os, "set_inheritable", real_set_inheritable)

        # Because post-flock error unlocked fd2, a fresh flock from another FD succeeds!
        probe_fd = os.open(lock_path, os.O_RDWR)
        try:
            fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(probe_fd, fcntl.LOCK_UN)
        finally:
            os.close(probe_fd)
    finally:
        os.close(fd2)


def test_gh_71_launcher_exports_allowed_hosts_from_plain_assignment(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    shutil.copytree(ROOT / "scripts", project / "scripts")
    tools_dir = tmp_path / "tools"
    home = tmp_path / "home"
    home.mkdir()
    data_dir = tmp_path / "data"
    env_file = tmp_path / "launcher.env"
    captured = tmp_path / "captured_allowed_hosts.txt"
    port = _free_port()

    _executable(tools_dir / "curl", "exit 7\n")
    _executable(
        project / ".venv/bin/python",
        """
printf '%s\\n' "${ALLOWED_HOSTS-__UNSET__}" > "$CAPTURED_HOSTS"
exit 1
""",
    )

    # 1. Plain assignment (no export) in launcher.env -> forwarded to child server!
    env_file.write_text(
        f"HOST=127.0.0.1\nPORT={port}\nDATA_DIR={shlex.quote(str(data_dir))}\n"
        "ALLOWED_HOSTS=lab.local,192.168.1.50\n",
        encoding="utf-8",
    )
    base_env = {
        **os.environ,
        "HOME": str(home),
        "DISPLAY": "",
        "WAYLAND_DISPLAY": "",
        "PATH": str(tools_dir) + os.pathsep + os.environ["PATH"],
        "LAUNCHER_ENV_FILE": str(env_file),
        "CAPTURED_HOSTS": str(captured),
        "FRAME_LABELER_NO_BROWSER": "1",
    }
    base_env.pop("ALLOWED_HOSTS", None)
    subprocess.run(
        [project / "scripts/launch_frame_labeler.sh"],
        env=base_env,
        capture_output=True,
        text=True,
        timeout=6,
    )
    assert captured.read_text(encoding="utf-8").strip() == "lab.local,192.168.1.50"

    # 2. Unset in launcher.env and environment -> stays unset in child!
    env_file.write_text(
        f"HOST=127.0.0.1\nPORT={port}\nDATA_DIR={shlex.quote(str(data_dir))}\n",
        encoding="utf-8",
    )
    subprocess.run(
        [project / "scripts/launch_frame_labeler.sh"],
        env=base_env,
        capture_output=True,
        text=True,
        timeout=6,
    )
    assert captured.read_text(encoding="utf-8").strip() == "__UNSET__"


# ---------------------------------------------------------------------------
# Issue #72: Strict local secrets.json mode/owner/file-type verification
# ---------------------------------------------------------------------------


def test_gh_72_secret_store_enforces_0600_owner_and_regular_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret_val = "sk-fixture-secret-72"
    secrets_path = tmp_path / "secrets.json"
    secrets_path.write_text(
        json.dumps(
            {
                "endpoints": {
                    "ep_1": {
                        "api_key": secret_val,
                        "bound_base_url": "http://127.0.0.1:8000/v1",
                        "config_version": 1,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    store = SecretStore(secrets_path)

    # 1. Mode 0644 -> strict fails closed with chmod 600 hint & no path/secret leak.
    secrets_path.chmod(0o644)
    with pytest.raises(SecretBindingError) as exc_mode:
        store.get_bound_api_key("ep_1", "http://127.0.0.1:8000/v1", 1)
    msg = str(exc_mode.value)
    assert "chmod 600" in msg
    assert str(secrets_path) not in msg
    assert secret_val not in msg
    # Non-strict helpers return safely without raising.
    assert store.has_api_key("ep_1") is False
    assert store.known_secrets() == set()

    # 2. Mode 0600 -> succeeds cleanly.
    secrets_path.chmod(0o600)
    assert store.get_bound_api_key("ep_1", "http://127.0.0.1:8000/v1", 1) == secret_val
    assert store.has_api_key("ep_1") is True
    assert store.known_secrets() == {secret_val}

    # 3. Wrong owner uid -> strict fails closed without path/secret leak.
    monkeypatch.setattr(os, "geteuid", lambda: os.stat(secrets_path).st_uid + 1)
    with pytest.raises(SecretBindingError) as exc_uid:
        store.get_bound_api_key("ep_1", "http://127.0.0.1:8000/v1", 1)
    uid_msg = str(exc_uid.value)
    assert "chmod 600" in uid_msg
    assert str(secrets_path) not in uid_msg
    assert secret_val not in uid_msg
    assert store.has_api_key("ep_1") is False
    monkeypatch.undo()

    # 4. Non-regular file (directory & FIFO) rejected immediately without blocking!
    dir_store = SecretStore(tmp_path / "dir_secrets.json")
    dir_store.path.mkdir()
    with pytest.raises(SecretBindingError):
        dir_store.validate_store()
    assert dir_store.has_api_key("ep_1") is False

    fifo_store = SecretStore(tmp_path / "fifo_secrets.json")
    os.mkfifo(fifo_store.path, 0o600)
    with pytest.raises(SecretBindingError):
        fifo_store.validate_store()
    assert fifo_store.has_api_key("ep_1") is False
