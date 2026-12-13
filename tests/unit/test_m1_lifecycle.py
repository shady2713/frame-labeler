import errno
import os
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient
from PIL import Image

from frame_labeler import SERVICE_NAME, __version__
from frame_labeler.api import app as app_module
from frame_labeler.api.app import create_app
from frame_labeler.api.routes import system
from frame_labeler.config import Config, utc_now
from frame_labeler.db.connection import Database

SOURCE_DIR = Path(__file__).resolve().parents[2] / "src"
CSRF_HEADERS = {"Origin": "http://testserver", "X-Requested-With": SERVICE_NAME}


def _seed_task(conn, task_id, status):
    now = utc_now()
    conn.execute(
        """
        INSERT INTO tasks (task_id, name, status, run_epoch, snapshot_json, endpoint_ids_json,
                           created_at, updated_at)
        VALUES (?, ?, ?, 3, '{}', '["node"]', ?, ?)
        """,
        (task_id, f"任务 {task_id}", status, now, now),
    )
    conn.execute(
        """
        INSERT INTO videos (video_id, task_id, sort_order, source_path, status,
                            created_at, updated_at)
        VALUES (?, ?, 0, '/untouched-source.mp4', 'DONE', ?, ?)
        """,
        (task_id, task_id, now, now),
    )


def _seed_frame(conn, task_id, frame_id, file_name, status="RETAINED"):
    now = utc_now()
    conn.execute(
        """
        INSERT INTO frames (frame_id, task_id, video_id, frame_index_in_video, file_name,
                            target_t_ms, preprocess_status, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?)
        """,
        (frame_id, task_id, task_id, frame_id, file_name, status, now, now),
    )


def _seed_batches(conn):
    now = utc_now()
    conn.execute(
        """
        INSERT INTO endpoints (endpoint_id, name, base_url, model, mode, parser_profile,
                               created_at, updated_at)
        VALUES ('node', 'node', 'http://localhost/v1', 'test-model', 'DETECTION', 'test', ?, ?)
        """,
        (now, now),
    )
    conn.executemany(
        """
        INSERT INTO frame_batches (
            batch_id, task_id, frame_id, tile_index, batch_index, target_ids_json, result_revision,
            is_active, status, lease_version, attempt_id, endpoint_id, leased_at, reclaim_count,
            retry_count, created_at, updated_at
        )
        VALUES (?, 'active', ?, 0, ?, '["target"]', ?, ?, ?, 4, 'attempt', 'node', ?, 2, 1, ?, ?)
        """,
        [
            (1, 1, 0, 1, 1, "RUNNING", now, now, now),
            (2, 1, 1, 1, 1, "SUCCEEDED", now, now, now),
            (3, 1, 0, 2, 0, "RUNNING", now, now, now),
            (4, 2, 0, 1, 1, "RUNNING", now, now, now),
        ],
    )


def _assert_reclaimed(conn):
    rows = conn.execute(
        """
        SELECT batch_id, status, lease_version, attempt_id, endpoint_id, leased_at,
               reclaim_count, retry_count
        FROM frame_batches ORDER BY batch_id
        """
    ).fetchall()
    for index in (0, 3):
        assert tuple(rows[index]) == (index + 1, "PENDING", 5, None, None, None, 3, 1)
    assert tuple(rows[1]) == (2, "SUCCEEDED", 4, "attempt", "node", rows[1]["leased_at"], 2, 1)
    assert tuple(rows[2]) == (3, "RUNNING", 4, "attempt", "node", rows[2]["leased_at"], 2, 1)
    assert rows[1]["leased_at"] and rows[2]["leased_at"]


def _wait_for_health(child, port, log_path):
    with httpx.Client(trust_env=False, timeout=0.5) as client:
        for _ in range(100):
            if child.poll() is not None:
                pytest.fail(log_path.read_text())
            try:
                response = client.get(f"http://127.0.0.1:{port}/api/health")
                if response.status_code == 200:
                    return response.json()
            except httpx.TransportError:
                pass
            time.sleep(0.05)
    pytest.fail(f"Service did not become ready. {log_path.read_text()}")


def test_c15_actual_process_kill_and_recovery_before_first_request(tmp_path):
    config = Config(data_dir=tmp_path / "runtime")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    log_path = tmp_path / "server.log"
    env = {
        **os.environ,
        "HOST": "127.0.0.1",
        "PORT": str(port),
        "DATA_DIR": str(config.data_dir),
        "PYTHONPATH": str(SOURCE_DIR),
    }
    with log_path.open("w") as log:
        child = subprocess.Popen(
            [sys.executable, "-m", "frame_labeler"], env=env,
            stdout=log, stderr=subprocess.STDOUT,
        )
        try:
            assert _wait_for_health(child, port, log_path)["pid"] == child.pid
            db = Database(config.database_path)
            try:
                with db.write_tx() as conn:
                    _seed_task(conn, "active", "RUNNING")
                    _seed_task(conn, "cancelled", "CANCELLED")
                    _seed_task(conn, "finished", "COMPLETED")
                    _seed_frame(conn, "active", 1, "valid.jpg")
                    _seed_frame(conn, "active", 2, "missing.jpg")
                    _seed_frame(conn, "active", 3, "truncated.jpg")
                    _seed_frame(conn, "active", 4, "skipped.jpg", "SKIPPED_BLANK")
                    _seed_frame(conn, "cancelled", 5, "cancelled.jpg")
                    _seed_frame(conn, "finished", 6, "finished.jpg")
                    _seed_batches(conn)

                retained = config.frames_dir / "active"
                retained.mkdir()
                Image.new("RGB", (32, 32), "green").save(retained / "valid.jpg")
                Image.new("RGB", (32, 32), "red").save(retained / "missing.jpg")
                (retained / "missing.jpg").unlink()
                (retained / "truncated.jpg").write_bytes(
                    (retained / "valid.jpg").read_bytes()[:-12]
                )
                (retained / "skipped.jpg").touch()
                (retained / "orphan.jpg").touch()
                orphan_dir = config.frames_dir / "unknown-task"
                orphan_dir.mkdir()
                (orphan_dir / "another-orphan.jpg").touch()
                for directory in (
                    config.tmp_dir, config.playground_tmp_dir, config.exports_dir / ".staging-1",
                ):
                    directory.mkdir(exist_ok=True)
                    (directory / ".residue").touch()

                published = config.exports_dir / "export-committed"
                published.mkdir()
                (published / "labels.csv").touch()
                external = tmp_path / "untouched.jpg"
                external.touch()
                if os.name == "posix":
                    (retained / "link.jpg").symlink_to(external)
                    (config.exports_dir / ".staging-link").symlink_to(published)
                child.kill()
                assert child.wait(timeout=5) != 0
            finally:
                db.close()
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)

    with TestClient(create_app(config)) as client:
        status = client.get("/api/system/status").json()
        assert status["active_task"] is None
        assert status["restart_paused_tasks"] == [
            {"task_id": "active", "name": "任务 active", "run_epoch": 4}
        ]
        assert status["missing_frames"] == 3
        assert list(config.tmp_dir.iterdir()) == list(config.playground_tmp_dir.iterdir()) == []
        assert list(config.exports_dir.glob(".staging-*")) == []
        assert (published / "labels.csv").exists()
        assert external.exists()
        assert {entry.name for entry in retained.iterdir()} == {"valid.jpg", "truncated.jpg"}
        assert not list(orphan_dir.iterdir())
        with client.app.state.database.read_snapshot() as conn:
            task = conn.execute(
                "SELECT status, pause_reason, run_epoch FROM tasks WHERE task_id = 'active'"
            ).fetchone()
            assert tuple(task) == ("PAUSED", "SERVER_RESTARTED", 4)
            statuses = conn.execute(
                "SELECT frame_id, preprocess_status FROM frames ORDER BY frame_id"
            )
            assert dict(map(tuple, statuses)) == {
                1: "RETAINED", 2: "MISSING_FILE", 3: "MISSING_FILE", 4: "SKIPPED_BLANK",
                5: "RETAINED", 6: "MISSING_FILE",
            }
            _assert_reclaimed(conn)
            # Apply the dispatch/export retention and active-batch predicates.
            assert [row[0] for row in conn.execute(
                """
                SELECT batch_id FROM frame_batches JOIN frames USING (frame_id)
                WHERE frames.preprocess_status = 'RETAINED'
                  AND frame_batches.is_active = 1 AND frame_batches.status = 'PENDING'
                """
            )] == [1]

    with TestClient(create_app(config)) as client:
        assert not (retained / "truncated.jpg").exists()
        with client.app.state.database.read_snapshot() as conn:
            _assert_reclaimed(conn)
            assert conn.execute(
                "SELECT run_epoch FROM tasks WHERE task_id = 'active'"
            ).fetchone()[0] == 4


def test_c15_pauses_preprocessing_during_startup(tmp_path):
    config = Config(data_dir=tmp_path)
    with TestClient(create_app(config)) as client:
        with client.app.state.database.write_tx() as conn:
            _seed_task(conn, "active", "PREPROCESSING")
    with TestClient(create_app(config)) as client:
        assert client.get("/api/system/status").json()["restart_paused_tasks"] == [
            {"task_id": "active", "name": "任务 active", "run_epoch": 4}
        ]


@pytest.mark.parametrize("mutating_method", ["POST", "PUT", "DELETE"])
@pytest.mark.parametrize(("headers", "expected"), [
    ({"Origin": "http://testserver:8765", "X-Requested-With": SERVICE_NAME}, 200),
    ({"Referer": "http://testserver:8765/settings?q=1", "X-Requested-With": SERVICE_NAME}, 200),
    ({
        "Origin": "http://testserver:8765", "Referer": "http://testserver:8765/settings",
        "X-Requested-With": SERVICE_NAME,
    }, 200),
    ({"Origin": "http://another-host:8765", "X-Requested-With": SERVICE_NAME}, 403),
    ({"Origin": "http://testserver", "X-Requested-With": SERVICE_NAME}, 403),
    ({"Origin": "http://testserver:8766", "X-Requested-With": SERVICE_NAME}, 403),
    ({"Origin": "https://testserver:8765", "X-Requested-With": SERVICE_NAME}, 403),
    ({"Origin": "http://testserver:8765/settings", "X-Requested-With": SERVICE_NAME}, 403),
    ({"Origin": "http://testserver:8765", "Referer": "http://another-host:8765/",
      "X-Requested-With": SERVICE_NAME}, 403),
    ({"Origin": "null", "Referer": "http://testserver:8765/", "X-Requested-With": SERVICE_NAME},
     403),
    ({"Referer": "http://another-host:8765/settings", "X-Requested-With": SERVICE_NAME}, 403),
    ({"Origin": "http://testserver:8765"}, 403),
    ({"Origin": "http://testserver:8765", "X-Requested-With": "other"}, 403),
    ({"X-Requested-With": SERVICE_NAME}, 403),
])
def test_c16_csrf_on_all_mutating_methods(
    tmp_path, mutating_method, headers, expected, monkeypatch
):
    router = APIRouter()

    @router.api_route("/api/check", methods=["POST", "PUT", "DELETE"])
    def check():
        return {"reached": True}

    monkeypatch.setattr(app_module, "router", router)
    app = create_app(Config(data_dir=tmp_path))
    with TestClient(app, base_url="http://testserver:8765") as client:
        response = client.request(mutating_method, "/api/check", headers=headers)
    assert response.status_code == expected
    if expected == 403:
        assert set(response.json()) == {"error_code", "message", "detail"}
        assert response.json()["error_code"] == "FORBIDDEN"
    else:
        assert response.json() == {"reached": True}


def test_c16_rejects_ambiguous_source_and_blocks_shutdown(tmp_path):
    shutdown_calls = []
    app = create_app(Config(data_dir=tmp_path), request_shutdown=lambda: shutdown_calls.append(1))
    with TestClient(app) as client:
        responses = [
            client.post("/api/system/shutdown", headers={
                **CSRF_HEADERS, "Origin": "http://cross-site.test",
            }),
            client.post("/api/system/shutdown", headers={"Origin": "http://testserver"}),
            client.post("/api/system/shutdown", headers=[
                *CSRF_HEADERS.items(), ("origin", "http://cross-site.test"),
            ]),
            client.post("/api/system/shutdown", headers=[
                *CSRF_HEADERS.items(), ("host", "testserver"), ("host", "cross-site.test"),
            ]),
        ]
        assert [response.status_code for response in responses] == [403] * 4
        assert not shutdown_calls
        assert client.get("/api/system/status").json()["status"] == "running"


def test_health_static_status_and_json_errors(tmp_path, monkeypatch):
    config = Config(host="192.168.50.10", port=8767, data_dir=tmp_path)
    router = APIRouter()
    router.include_router(system.router)
    monkeypatch.setattr(system.shutil, "disk_usage", lambda _: SimpleNamespace(free=5_000_000_000))

    @router.get("/api/validated")
    def validated(count: int):
        return {"count": count}

    @router.post("/api/space")
    def disk_error():
        raise OSError(errno.ENOSPC, "no space")

    monkeypatch.setattr(app_module, "router", router)
    with TestClient(create_app(config)) as client:
        assert client.get("/api/health").json() == {
            "service": SERVICE_NAME,
            "version": __version__,
            "pid": os.getpid(),
            "data_dir_id": system.compute_data_dir_id(config.data_dir),
        }
        status = client.get("/api/system/status").json()
        assert (status["host"], status["port"], status["data_dir"]) == (
            config.host, config.port, str(config.data_dir),
        )
        assert status["disk_free_bytes"] == 5_000_000_000
        assert status["disk_free_gb"] == 5
        assert status["min_free_disk_gb"] == 10
        assert status["disk_warning"] == "LOW_DISK_SPACE"
        assert "frame-labeler" in client.get("/").text
        for asset in ("/styles/app.css", "/js/main.js", "/js/api.js"):
            assert client.get(asset).status_code == 200
        assert client.get("/api/unknown").json()["error_code"] == "NOT_FOUND"
        validation = client.get("/api/validated?count=x")
        assert validation.status_code == 422
        assert set(validation.json()) == {"error_code", "message", "detail"}
        outage = client.post("/api/space", headers=CSRF_HEADERS)
        assert outage.status_code == 507
        assert outage.json()["error_code"] == "ENOSPC"
        assert client.get("/api/system/status").json()["disk_warning"] == "ENOSPC"


def test_status_reports_disk_full_even_when_database_is_unavailable(tmp_path, monkeypatch):
    def sqlite_disk_error(_):
        raise sqlite3.OperationalError("database or disk is full")

    with TestClient(create_app(Config(data_dir=tmp_path))) as client:
        monkeypatch.setattr(system, "_database_status", sqlite_disk_error)
        response = client.get("/api/system/status")
        assert response.status_code == 200
        assert response.json()["disk_warning"] == "ENOSPC"
        assert response.json()["active_task"] is None


def test_shutdown_pauses_reclaims_and_checkpoints_before_exit(tmp_path, monkeypatch):
    config = Config(data_dir=tmp_path)
    events = []

    def request_shutdown():
        assert (tmp_path / "db.sqlite-wal").stat().st_size == 0
        events.append("exit")

    app = create_app(config, request_shutdown=request_shutdown)
    with TestClient(app) as client:
        db = app.state.database
        with db.write_tx() as conn:
            _seed_task(conn, "active", "RUNNING")
            _seed_frame(conn, "active", 1, "valid.jpg")
            _seed_frame(conn, "active", 2, "another.jpg")
            _seed_batches(conn)

        checkpoint = db.checkpoint

        def verified_checkpoint():
            with db.read_snapshot() as conn:
                row = conn.execute("SELECT status, run_epoch, pause_reason FROM tasks").fetchone()
                assert tuple(row) == ("PAUSED", 4, "SERVER_SHUTDOWN")
                _assert_reclaimed(conn)
            checkpoint()
            events.append("checkpoint")

        monkeypatch.setattr(db, "checkpoint", verified_checkpoint)
        response = client.post("/api/system/shutdown", headers=CSRF_HEADERS)
        assert response.status_code == 200
        assert response.json() == {
            "status": "shutting_down", "missing_frames": 0, "paused_tasks": 1,
            "reclaimed_batches": 2,
        }
        assert events == ["checkpoint", "exit"]
        assert client.get("/api/system/status").json()["status"] == "shutting_down"
        assert client.post("/api/system/shutdown", headers=CSRF_HEADERS).status_code == 200
        assert events == ["checkpoint", "exit"]


def test_shutdown_does_not_signal_exit_when_checkpoint_fails(tmp_path, monkeypatch):
    shutdown_calls = []
    app = create_app(Config(data_dir=tmp_path), request_shutdown=lambda: shutdown_calls.append(1))
    with TestClient(app) as client:
        db = app.state.database
        with db.write_tx() as conn:
            _seed_task(conn, "active", "PREPROCESSING")
        real_checkpoint = db.checkpoint

        def blocked_checkpoint():
            raise sqlite3.OperationalError("checkpoint busy")

        monkeypatch.setattr(db, "checkpoint", blocked_checkpoint)
        response = client.post("/api/system/shutdown", headers=CSRF_HEADERS)
        assert response.status_code == 503
        assert not shutdown_calls
        assert not app.state.shutdown_requested
        with db.read_snapshot() as conn:
            assert conn.execute("SELECT run_epoch FROM tasks").fetchone()[0] == 4
        monkeypatch.setattr(db, "checkpoint", real_checkpoint)
        assert client.post("/api/system/shutdown", headers=CSRF_HEADERS).status_code == 200
        assert shutdown_calls == [1]
