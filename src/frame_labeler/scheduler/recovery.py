import os
import shutil
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from frame_labeler.config import Config, utc_now
from frame_labeler.db.connection import Database


@dataclass(frozen=True)
class RecoveryReport:
    missing_frames: int
    paused_tasks: int
    reclaimed_batches: int


def _remove(path: Path) -> None:
    if not path.is_symlink() and path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def _is_path_component(value: str) -> bool:
    return value not in ("", ".", "..") and Path(value).name == value and "\0" not in value


def _readable_frame(task_dir: Path, file_name: str) -> bool:
    if not _is_path_component(file_name) or task_dir.is_symlink():
        return False
    path = task_dir / file_name
    if path.is_symlink() or not path.is_file():
        return False
    try:
        # Draft downscale still reads the full JPEG bitstream (catching truncated data)
        # while avoiding uncompressed 4K RGB allocation during startup reconciliation.
        with Image.open(path) as image:
            image.draft("L", (1, 1))
            image.load()
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError):
        return False
    return True


def pause_and_reclaim(
    database: Database, reason: str, *, missing_frame_ids: list[int] | None = None
) -> RecoveryReport:
    """Invalidate outstanding work atomically while preserving committed results."""
    now = utc_now()
    with database.write_tx() as connection:
        missing_frames = 0
        if missing_frame_ids:
            missing_frames = connection.executemany(
                """
                UPDATE frames SET preprocess_status = 'MISSING_FILE', updated_at = ?
                WHERE frame_id = ? AND preprocess_status = 'RETAINED'
                """,
                [(now, frame_id) for frame_id in missing_frame_ids],
            ).rowcount
        paused_tasks = connection.execute(
            """
            UPDATE tasks
            SET status = 'PAUSED', pause_reason = ?, run_epoch = run_epoch + 1, updated_at = ?
            WHERE status IN ('PREPROCESSING', 'RUNNING')
            """,
            (reason, now),
        ).rowcount
        reclaimed_batches = connection.execute(
            """
            UPDATE frame_batches
            SET status = 'PENDING', lease_version = lease_version + 1, attempt_id = NULL,
                endpoint_id = NULL, leased_at = NULL, reclaim_count = reclaim_count + 1,
                updated_at = ?
            WHERE status = 'RUNNING' AND is_active = 1
            """,
            (now,),
        ).rowcount
    return RecoveryReport(missing_frames, paused_tasks, reclaimed_batches)


def recover_startup(config: Config, database: Database) -> RecoveryReport:
    """Reconcile the managed data directory before accepting requests."""
    for directory in (config.tmp_dir, config.playground_tmp_dir):
        for entry in directory.iterdir():
            _remove(entry)
    for entry in config.exports_dir.glob(".staging-*"):
        _remove(entry)

    with database.read_snapshot() as connection:
        retained = connection.execute(
            """
            SELECT frames.frame_id, frames.task_id, frames.file_name, tasks.status
            FROM frames JOIN tasks USING (task_id)
            WHERE frames.preprocess_status = 'RETAINED'
            """
        ).fetchall()

    retained_paths = {(row["task_id"], row["file_name"]) for row in retained}
    for task_dir in config.frames_dir.iterdir():
        if task_dir.is_symlink():
            task_dir.unlink()
        elif task_dir.is_dir():
            for entry in task_dir.iterdir():
                if (task_dir.name, entry.name) not in retained_paths or entry.is_symlink():
                    _remove(entry)
        else:
            _remove(task_dir)

    candidates = [
        (int(row["frame_id"]), str(row["task_id"]), str(row["file_name"]))
        for row in retained
        if row["status"] != "CANCELLED"
    ]
    missing: list[int] = []
    if candidates:
        def _is_missing(item: tuple[int, str, str]) -> int | None:
            frame_id, task_id, file_name = item
            if not _is_path_component(task_id) or not _readable_frame(
                config.frames_dir / task_id, file_name
            ):
                return frame_id
            return None

        if len(candidates) <= 4:
            for item in candidates:
                bad_id = _is_missing(item)
                if bad_id is not None:
                    missing.append(bad_id)
        else:
            max_workers = min(8, os.cpu_count() or 1, len(candidates))
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                for bad_id in pool.map(_is_missing, candidates):
                    if bad_id is not None:
                        missing.append(bad_id)
    return pause_and_reclaim(database, "SERVER_RESTARTED", missing_frame_ids=missing)
