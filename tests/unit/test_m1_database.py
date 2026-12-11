import json
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager

import pytest
from fastapi.testclient import TestClient

from frame_labeler.api.app import create_app
from frame_labeler.config import Config, utc_now
from frame_labeler.db import migrations
from frame_labeler.db.connection import Database

TABLES = {
    "settings", "endpoints", "targets", "tasks", "videos", "frames", "frame_batches",
    "target_view_judgments", "detections",
}
SEEDS = {
    "allowed_video_roots": [],
    "min_free_disk_gb": 10.0,
    "default_frame_interval_sec": 2.0,
    "blank_filter": {
        "enabled": True, "preset": "standard", "solid_std_max": 6.0, "solid_range_max": 18.0,
        "solid_block_std_max": 8.0, "black_mean_max": 15.0, "black_std_max": 12.0,
        "white_mean_min": 245.0, "white_std_max": 12.0, "version": "blank-v1",
    },
    "dedup": {
        "enabled": True, "scope": "TASK", "preset": "standard", "max_hamming": 6,
        "version": "dhash64-v1",
    },
    "inference_defaults": {
        "batch_size": 8, "tile_mode": "FULL", "tile_overlap": 0.15, "nms_iou": 0.50,
        "min_box_px": 8, "max_box_coverage": 0.95, "full_tile_coverage": 0.95,
        "max_retries": 2, "endpoint_cooldown_sec": 60,
    },
}


@pytest.fixture
def database(tmp_path):
    database = Database(tmp_path / "with # and ?.sqlite")
    try:
        migrations.migrate(database)
        yield database
    finally:
        database.close()


def _task(conn, task_id, status="PAUSED"):
    now = utc_now()
    conn.execute(
        """
        INSERT INTO tasks (task_id, name, status, snapshot_json, endpoint_ids_json,
                           created_at, updated_at)
        VALUES (?, ?, ?, '{}', '[]', ?, ?)
        """,
        (task_id, task_id, status, now, now),
    )


def _frame(conn, task_id, frame_id, *, duplicate_of=None, duplicate_name=None):
    now = utc_now()
    conn.execute(
        """
        INSERT OR IGNORE INTO videos (video_id, task_id, sort_order, source_path,
                                      status, created_at, updated_at)
        VALUES (?, ?, 0, '/source.mp4', 'DONE', ?, ?)
        """,
        (task_id, task_id, now, now),
    )
    conn.execute(
        """
        INSERT INTO frames (frame_id, task_id, video_id, frame_index_in_video, file_name,
                            target_t_ms, preprocess_status, duplicate_of,
                            duplicate_of_file_name, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)
        """,
        (
            frame_id, task_id, task_id, frame_id, f"frame-{frame_id}.jpg",
            "DUPLICATE" if duplicate_of else "RETAINED", duplicate_of, duplicate_name, now, now,
        ),
    )


def _batch(conn, *, revision=1, active=1):
    now = utc_now()
    return conn.execute(
        """
        INSERT INTO frame_batches (task_id, frame_id, tile_index, batch_index, target_ids_json,
                                   result_revision, is_active, status, created_at, updated_at)
        VALUES ('source', 1, 0, 0, '["target"]', ?, ?, 'PENDING', ?, ?)
        """,
        (revision, active, now, now),
    ).lastrowid


def test_c13_v1_tables_defaults_and_connection_pragmas(database):
    with database.write_tx() as conn:
        for pragma, expected in {
            "journal_mode": "wal", "synchronous": 1, "foreign_keys": 1,
            "busy_timeout": 10000, "temp_store": 2, "user_version": 1,
        }.items():
            assert conn.execute(f"PRAGMA {pragma}").fetchone()[0] == expected
        tables = conn.execute(
            "SELECT name FROM sqlite_schema WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )
        assert {name for (name,) in tables} == TABLES
        settings = conn.execute("SELECT key, value_json, updated_at FROM settings").fetchall()
        assert {key: json.loads(value) for key, value, _ in settings} == SEEDS
        assert all(
            re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z", stamp)
            for _, _, stamp in settings
        )
        conn.execute("UPDATE settings SET value_json = '[\"/my-videos\"]' "
                     "WHERE key = 'allowed_video_roots'")
    migrations.migrate(database)
    with database.read_snapshot() as conn:
        assert conn.execute(
            "SELECT value_json FROM settings WHERE key = 'allowed_video_roots'"
        ).fetchone()[0] == '["/my-videos"]'


@pytest.mark.parametrize("failure_at", [4, -1])
def test_c13_migration_failure_rolls_back_ddl_seed_and_version(tmp_path, monkeypatch, failure_at):
    db = Database(tmp_path / "db.sqlite")
    try:
        if failure_at >= 0:
            statements = migrations.V1_STATEMENTS
            broken = (
                *statements[:failure_at],
                "CREATE TABLE COLUMN MALFORMED",
                *statements[failure_at:],
            )
            monkeypatch.setattr(migrations, "V1_STATEMENTS", broken)
        else:
            run_v1 = migrations.migrate_v1

            def fail_after_seed(connection):
                run_v1(connection)
                connection.execute("CREATE TABLE COLUMN MALFORMED")

            monkeypatch.setattr(migrations, "migrate_v1", fail_after_seed)

        with pytest.raises(sqlite3.OperationalError, match="syntax error"):
            migrations.migrate(db)
        with db.read_snapshot() as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
            assert conn.execute("SELECT name FROM sqlite_schema").fetchall() == []

        monkeypatch.undo()
        migrations.migrate(db)
        with db.read_snapshot() as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM settings").fetchone()[0] == len(SEEDS)
    finally:
        db.close()


def test_c13_startup_refuses_unknown_schema_before_recovery(tmp_path):
    config = Config(data_dir=tmp_path)
    config.prepare_directories()
    residue = config.tmp_dir / "retain-on-rejected-startup"
    residue.touch()
    with closing(sqlite3.connect(config.database_path)) as conn:
        conn.execute("PRAGMA user_version = 99")
        conn.execute("CREATE TABLE future_data (id INTEGER)")
    with pytest.raises(migrations.UnsupportedSchemaVersion, match="99.*version 1"):
        with TestClient(create_app(config)):
            pytest.fail("An unknown schema must prevent startup")
    assert residue.exists()
    with closing(sqlite3.connect(config.database_path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 99
        assert conn.execute("SELECT name FROM sqlite_schema").fetchall() == [("future_data",)]


def test_c13_user_version_rolls_back_with_tables_and_seeds(tmp_path, monkeypatch):
    db = Database(tmp_path / "db.sqlite")
    try:
        write_tx = db.write_tx

        @contextmanager
        def fail_before_commit():
            with write_tx() as conn:
                yield conn
                assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
                assert conn.execute("SELECT COUNT(*) FROM settings").fetchone()[0] == len(SEEDS)
                raise RuntimeError("injected before commit")

        monkeypatch.setattr(db, "write_tx", fail_before_commit)
        with pytest.raises(RuntimeError, match="injected before commit"):
            migrations.migrate(db)
        with db.read_snapshot() as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
            assert conn.execute("SELECT name FROM sqlite_schema").fetchall() == []
    finally:
        db.close()


@pytest.mark.parametrize("child", ["target_view_judgments", "detections"])
def test_c13_cross_task_dedup_and_five_column_child_foreign_key(database, child):
    with database.write_tx() as conn:
        _task(conn, "source")
        _task(conn, "other")
        _frame(conn, "source", 1)
        _frame(conn, "source", 2)
        _frame(conn, "other", 3, duplicate_of=1, duplicate_name="frame-1.jpg")
        batch_id = _batch(conn)
        key = (batch_id, "source", 1, 0, 1)
        extra_columns, extra_values = (
            ("status", "'POSITIVE'") if child == "target_view_judgments"
            else ("x, y, w, h", "0, 0, 1, 1")
        )
        insert = f"""
            INSERT INTO {child} (
                batch_id, task_id, frame_id, tile_index, result_revision, target_id,
                created_at, {extra_columns}
            ) VALUES (?, ?, ?, ?, ?, 'target', ?, {extra_values})
        """
        for index, mismatch in enumerate((batch_id + 1, "other", 2, 3, 2)):
            wrong_key = (*key[:index], mismatch, *key[index + 1:])
            with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
                conn.execute(insert, (*wrong_key, utc_now()))

        conn.execute(insert, (*key, utc_now()))
        conn.execute("DELETE FROM tasks WHERE task_id = 'source'")
        assert tuple(conn.execute(
            "SELECT duplicate_of, duplicate_of_file_name FROM frames WHERE frame_id = 3"
        ).fetchone()) == (None, "frame-1.jpg")
        assert conn.execute(f"SELECT COUNT(*) FROM {child}").fetchone()[0] == 0
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("active_status", ["RUNNING", "PREPROCESSING"])
def test_single_active_task_index_checks_inserts_and_transitions(database, active_status):
    with database.write_tx() as conn:
        _task(conn, "first", active_status)
        _task(conn, "queued", "QUEUED")
        _task(conn, "paused")
        for status in ("RUNNING", "PREPROCESSING"):
            with pytest.raises(sqlite3.IntegrityError, match="uq_tasks_single_active"):
                _task(conn, "second", status)
            with pytest.raises(sqlite3.IntegrityError, match="uq_tasks_single_active"):
                conn.execute("UPDATE tasks SET status = ? WHERE task_id = 'queued'", (status,))

        conn.execute("UPDATE tasks SET status = 'PAUSED' WHERE task_id = 'first'")
        conn.execute("UPDATE tasks SET status = 'PREPROCESSING' WHERE task_id = 'queued'")
        conn.execute("UPDATE tasks SET status = 'RUNNING' WHERE task_id = 'queued'")
        assert conn.execute(
            "SELECT task_id FROM tasks WHERE status IN ('RUNNING', 'PREPROCESSING')"
        ).fetchone()[0] == "queued"


def test_single_active_batch_index_retains_superseded_revisions(database):
    with database.write_tx() as conn:
        _task(conn, "source")
        _frame(conn, "source", 1)
        first = _batch(conn)
        with pytest.raises(sqlite3.IntegrityError):
            _batch(conn, revision=2)
        with pytest.raises(sqlite3.IntegrityError):
            _batch(conn, active=0)
        conn.execute("UPDATE frame_batches SET is_active = 0 WHERE batch_id = ?", (first,))
        _batch(conn, revision=2)
        assert [tuple(row) for row in conn.execute(
            "SELECT result_revision, is_active FROM frame_batches ORDER BY result_revision"
        )] == [(1, 0), (2, 1)]


def test_single_writer_serializes_threads_and_keeps_read_snapshot(database):
    def increment(_):
        with database.write_tx() as conn:
            value = conn.execute(
                "SELECT value_json FROM settings WHERE key = 'min_free_disk_gb'"
            ).fetchone()[0]
            conn.execute(
                "UPDATE settings SET value_json = ? WHERE key = 'min_free_disk_gb'",
                (str(float(value) + 1),),
            )

    query = "SELECT value_json FROM settings WHERE key = 'min_free_disk_gb'"
    with database.read_snapshot() as reader:
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(increment, range(24)))
        assert reader.execute(query).fetchone()[0] == "10.0"
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            reader.execute("DELETE FROM settings")
    with database.read_snapshot() as reader:
        assert reader.execute(query).fetchone()[0] == "34.0"
