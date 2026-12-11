import json
import sqlite3

from frame_labeler.config import DEFAULT_MIN_FREE_DISK_GB, utc_now
from frame_labeler.db.connection import Database

APP_SCHEMA_VERSION = 1

V1_STATEMENTS = (
    """
    CREATE TABLE settings (
        key         TEXT PRIMARY KEY,
        value_json  TEXT NOT NULL,
        updated_at  TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE endpoints (
        endpoint_id     TEXT PRIMARY KEY,
        name            TEXT NOT NULL UNIQUE,
        base_url        TEXT NOT NULL,
        model           TEXT NOT NULL,
        mode            TEXT NOT NULL CHECK (mode IN ('DETECTION', 'CLASSIFICATION')),
        parser_profile  TEXT NOT NULL,
        max_concurrency INTEGER NOT NULL DEFAULT 4
            CHECK (max_concurrency >= 1 AND max_concurrency <= 128),
        timeout_sec     INTEGER NOT NULL DEFAULT 60 CHECK (timeout_sec >= 5 AND timeout_sec <= 600),
        max_image_edge  INTEGER NOT NULL DEFAULT 0 CHECK (max_image_edge >= 0),
        config_version  INTEGER NOT NULL DEFAULT 1,
        enabled         INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
        archived        INTEGER NOT NULL DEFAULT 0 CHECK (archived IN (0, 1)),
        created_at      TEXT NOT NULL,
        updated_at      TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX idx_endpoints_active ON endpoints (archived, enabled, mode)
    """,
    """
    CREATE TABLE targets (
        target_id    TEXT PRIMARY KEY,
        name         TEXT NOT NULL UNIQUE,
        group_name   TEXT NOT NULL DEFAULT '默认分组',
        description  TEXT NOT NULL DEFAULT '',
        archived     INTEGER NOT NULL DEFAULT 0 CHECK (archived IN (0, 1)),
        created_at   TEXT NOT NULL,
        updated_at   TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX idx_targets_group_archived ON targets (archived, group_name, name)
    """,
    """
    CREATE TABLE tasks (
        task_id               TEXT PRIMARY KEY,
        name                  TEXT NOT NULL,
        status                TEXT NOT NULL CHECK (status IN (
                                  'QUEUED', 'PREPROCESSING', 'RUNNING', 'PAUSED',
                                  'COMPLETED', 'COMPLETED_WITH_FAILURES', 'CANCELLED', 'FAILED'
                              )),
        run_epoch             INTEGER NOT NULL DEFAULT 0,
        snapshot_json         TEXT NOT NULL,
        endpoint_ids_json     TEXT NOT NULL,
        allow_mixed_endpoints INTEGER NOT NULL DEFAULT 0 CHECK (allow_mixed_endpoints IN (0, 1)),
        estimated_requests    INTEGER NOT NULL DEFAULT 0,
        pause_reason          TEXT,
        error_message         TEXT,
        created_at            TEXT NOT NULL,
        started_at            TEXT,
        completed_at          TEXT,
        updated_at            TEXT NOT NULL
    )
    """,
    """
    CREATE UNIQUE INDEX uq_tasks_single_active
        ON tasks ((1))
        WHERE status IN ('PREPROCESSING', 'RUNNING')
    """,
    """
    CREATE INDEX idx_tasks_status_created ON tasks (status, created_at DESC)
    """,
    """
    CREATE TABLE videos (
        video_id           TEXT PRIMARY KEY,
        task_id            TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
        sort_order         INTEGER NOT NULL,
        source_path        TEXT NOT NULL,
        file_dev           INTEGER,
        file_ino           INTEGER,
        file_size_bytes    INTEGER,
        mtime_ns           INTEGER,
        sha256             TEXT,
        sample_sha256      TEXT,
        stream_index       INTEGER,
        stream_start_ms    INTEGER DEFAULT 0,
        duration_ms        INTEGER,
        raw_width          INTEGER,
        raw_height         INTEGER,
        fps                REAL,
        rotation_deg       INTEGER DEFAULT 0,
        status             TEXT NOT NULL CHECK (status IN (
                               'PENDING', 'PROBING', 'EXTRACTING', 'DONE',
                               'DUPLICATE_VIDEO', 'PROBE_FAILED', 'SOURCE_CHANGED', 'ERROR'
                           )),
        failed_frame_count INTEGER NOT NULL DEFAULT 0,
        error_message      TEXT,
        created_at         TEXT NOT NULL,
        updated_at         TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX idx_videos_task_order ON videos (task_id, sort_order)
    """,
    """
    CREATE INDEX idx_videos_task_sha ON videos (task_id, sha256)
    """,
    """
    CREATE TABLE frames (
        frame_id                INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id                 TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
        video_id                TEXT NOT NULL REFERENCES videos(video_id) ON DELETE CASCADE,
        frame_index_in_video    INTEGER NOT NULL,
        file_name               TEXT NOT NULL UNIQUE,
        target_t_ms             INTEGER NOT NULL,
        actual_pts_ms           INTEGER,
        width                   INTEGER,
        height                  INTEGER,
        luma_mean               REAL,
        luma_std                REAL,
        luma_range              REAL,
        blank_filter_version    TEXT,
        dhash                   TEXT,
        duplicate_of            INTEGER REFERENCES frames(frame_id) ON DELETE SET NULL,
        duplicate_of_file_name  TEXT,
        dhash_distance          INTEGER,
        dedup_version           TEXT,
        preprocess_status       TEXT NOT NULL CHECK (preprocess_status IN (
                                    'PENDING', 'RETAINED', 'SKIPPED_BLANK', 'DUPLICATE',
                                    'EXTRACT_FAILED', 'MISSING_FILE'
                                )),
        inference_status        TEXT NOT NULL DEFAULT 'PENDING' CHECK (inference_status IN (
                                    'PENDING', 'RUNNING', 'COMPLETE', 'PARTIAL_FAILED'
                                )),
        result_revision         INTEGER NOT NULL DEFAULT 1,
        has_partial_coverage    INTEGER NOT NULL DEFAULT 0 CHECK (has_partial_coverage IN (0, 1)),
        hit_target_count        INTEGER NOT NULL DEFAULT 0,
        deleted_by_user         INTEGER NOT NULL DEFAULT 0 CHECK (deleted_by_user IN (0, 1)),
        deleted_at              TEXT,
        reviewed_revision       INTEGER,
        reviewed_at             TEXT,
        created_at              TEXT NOT NULL,
        updated_at              TEXT NOT NULL,
        UNIQUE (video_id, frame_index_in_video)
    )
    """,
    """
    CREATE INDEX idx_frames_task_preprocess ON frames (task_id, preprocess_status, frame_id)
    """,
    """
    CREATE INDEX idx_frames_task_review
        ON frames (task_id, preprocess_status, inference_status, deleted_by_user, frame_id)
    """,
    """
    CREATE INDEX idx_frames_dhash_global ON frames (preprocess_status, deleted_by_user, dhash)
    """,
    """
    CREATE TABLE frame_batches (
        batch_id              INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id               TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
        frame_id              INTEGER NOT NULL REFERENCES frames(frame_id) ON DELETE CASCADE,
        tile_index            INTEGER NOT NULL,
        batch_index           INTEGER NOT NULL,
        target_ids_json       TEXT NOT NULL,
        result_revision       INTEGER NOT NULL DEFAULT 1,
        is_active             INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
        superseded_at         TEXT,
        lease_version         INTEGER NOT NULL DEFAULT 0,
        attempt_id            TEXT,
        endpoint_id           TEXT REFERENCES endpoints(endpoint_id) ON DELETE RESTRICT,
        endpoint_config_ver   INTEGER,
        actual_model          TEXT,
        actual_parser_profile TEXT,
        status                TEXT NOT NULL
            CHECK (status IN ('PENDING', 'RUNNING', 'SUCCEEDED', 'FAILED')),
        retry_count           INTEGER NOT NULL DEFAULT 0,
        reclaim_count         INTEGER NOT NULL DEFAULT 0,
        latency_ms            INTEGER,
        prompt_tokens         INTEGER,
        completion_tokens     INTEGER,
        raw_response_excerpt  TEXT,
        error_code            TEXT,
        error_message         TEXT,
        leased_at             TEXT,
        finished_at           TEXT,
        created_at            TEXT NOT NULL,
        updated_at            TEXT NOT NULL,
        UNIQUE (task_id, frame_id, tile_index, batch_index, result_revision),
        UNIQUE (batch_id, task_id, frame_id, tile_index, result_revision)
    )
    """,
    """
    CREATE UNIQUE INDEX uq_batches_one_active
        ON frame_batches (task_id, frame_id, tile_index, batch_index)
        WHERE is_active = 1
    """,
    """
    CREATE INDEX idx_batches_dispatch
        ON frame_batches (task_id, is_active, status, frame_id, tile_index, batch_index)
    """,
    """
    CREATE INDEX idx_batches_frame_active ON frame_batches (frame_id, is_active, status)
    """,
    """
    CREATE INDEX idx_batches_endpoint ON frame_batches (task_id, is_active, endpoint_id, status)
    """,
    """
    CREATE TABLE target_view_judgments (
        judgment_id     INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id         TEXT NOT NULL,
        frame_id        INTEGER NOT NULL,
        tile_index      INTEGER NOT NULL,
        target_id       TEXT NOT NULL,
        batch_id        INTEGER NOT NULL,
        result_revision INTEGER NOT NULL,
        status          TEXT NOT NULL CHECK (status IN ('POSITIVE', 'NEGATIVE', 'UNJUDGED')),
        reason          TEXT,
        created_at      TEXT NOT NULL,
        UNIQUE (batch_id, target_id),
        FOREIGN KEY (batch_id, task_id, frame_id, tile_index, result_revision)
            REFERENCES frame_batches (batch_id, task_id, frame_id, tile_index, result_revision)
            ON DELETE CASCADE
    )
    """,
    """
    CREATE INDEX idx_judgments_frame_target ON target_view_judgments (frame_id, target_id, status)
    """,
    """
    CREATE INDEX idx_judgments_task_target
        ON target_view_judgments (task_id, target_id, status, frame_id)
    """,
    """
    CREATE TABLE detections (
        detection_id      INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id           TEXT NOT NULL,
        frame_id          INTEGER NOT NULL,
        tile_index        INTEGER NOT NULL,
        batch_id          INTEGER NOT NULL,
        result_revision   INTEGER NOT NULL,
        target_id         TEXT NOT NULL,
        x                 REAL NOT NULL,
        y                 REAL NOT NULL,
        w                 REAL NOT NULL,
        h                 REAL NOT NULL,
        confidence        REAL,
        touches_tile_edge INTEGER NOT NULL DEFAULT 0 CHECK (touches_tile_edge IN (0, 1)),
        filtered_reason   TEXT,
        suppressed_by     INTEGER REFERENCES detections(detection_id) ON DELETE SET NULL,
        endpoint_id       TEXT REFERENCES endpoints(endpoint_id) ON DELETE RESTRICT,
        created_at        TEXT NOT NULL,
        FOREIGN KEY (batch_id, task_id, frame_id, tile_index, result_revision)
            REFERENCES frame_batches (batch_id, task_id, frame_id, tile_index, result_revision)
            ON DELETE CASCADE
    )
    """,
    """
    CREATE INDEX idx_detections_frame_active
        ON detections (frame_id, target_id, filtered_reason, suppressed_by)
    """,
    """
    CREATE INDEX idx_detections_batch ON detections (batch_id)
    """,
)

V1_SETTINGS = {
    "allowed_video_roots": [],
    "min_free_disk_gb": DEFAULT_MIN_FREE_DISK_GB,
    "default_frame_interval_sec": 2.0,
    "blank_filter": {
        "enabled": True,
        "preset": "standard",
        "solid_std_max": 6.0,
        "solid_range_max": 18.0,
        "solid_block_std_max": 8.0,
        "black_mean_max": 15.0,
        "black_std_max": 12.0,
        "white_mean_min": 245.0,
        "white_std_max": 12.0,
        "version": "blank-v1",
    },
    "dedup": {
        "enabled": True,
        "scope": "TASK",
        "preset": "standard",
        "max_hamming": 6,
        "version": "dhash64-v1",
    },
    "inference_defaults": {
        "batch_size": 8,
        "tile_mode": "FULL",
        "tile_overlap": 0.15,
        "nms_iou": 0.50,
        "min_box_px": 8,
        "max_box_coverage": 0.95,
        "full_tile_coverage": 0.95,
        "max_retries": 2,
        "endpoint_cooldown_sec": 60,
    },
}


class UnsupportedSchemaVersion(RuntimeError):
    """The database was created by a newer version of the application."""


def migrate_v1(connection: sqlite3.Connection) -> None:
    for statement in V1_STATEMENTS:
        connection.execute(statement)

    now = utc_now()
    connection.executemany(
        "INSERT INTO settings (key, value_json, updated_at) VALUES (?, ?, ?)",
        [(key, json.dumps(value), now) for key, value in V1_SETTINGS.items()],
    )


def migrate(database: Database) -> None:
    migrations = {1: migrate_v1}
    while True:
        with database.write_tx() as connection:
            current = connection.execute("PRAGMA user_version").fetchone()[0]
            if current > APP_SCHEMA_VERSION:
                raise UnsupportedSchemaVersion(
                    f"Database schema version {current} is newer than supported "
                    f"version {APP_SCHEMA_VERSION}. Upgrade frame-labeler before starting."
                )
            if current == APP_SCHEMA_VERSION:
                return

            next_version = current + 1
            migrations[next_version](connection)
            if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise sqlite3.IntegrityError(f"Foreign key check failed for v{next_version}")
            connection.execute(f"PRAGMA user_version = {next_version}")
