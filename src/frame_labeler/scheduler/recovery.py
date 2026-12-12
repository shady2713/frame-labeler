import errno
import logging
import os
import shutil
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, UnidentifiedImageError

from frame_labeler.config import Config, utc_now
from frame_labeler.db.connection import Database

logger = logging.getLogger(__name__)

_TRANSIENT_IO_ERRNOS = frozenset(
    {
        errno.EACCES,
        errno.EPERM,
        errno.EIO,
        errno.EBUSY,
        errno.EAGAIN,
        errno.EMFILE,
        errno.ENFILE,
        errno.ENOMEM,
    }
)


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


def _probe_frame_file(task_dir: Path, file_name: str) -> str:
    """Return 'OK', 'MISSING_OR_CORRUPT', or 'TRANSIENT_IO' for a stored frame file."""
    if not _is_path_component(file_name) or task_dir.is_symlink():
        return "MISSING_OR_CORRUPT"
    path = task_dir / file_name
    try:
        if path.is_symlink() or not path.is_file():
            return "MISSING_OR_CORRUPT"
    except OSError as exc:
        if exc.errno in _TRANSIENT_IO_ERRNOS:
            return "TRANSIENT_IO"
        return "MISSING_OR_CORRUPT"
    try:
        # Draft downscale still reads the full JPEG bitstream (catching truncated data)
        # while avoiding uncompressed 4K RGB allocation during startup reconciliation.
        with Image.open(path) as image:
            image.draft("L", (1, 1))
            image.load()
    except (UnidentifiedImageError, SyntaxError, ValueError, Image.DecompressionBombError):
        return "MISSING_OR_CORRUPT"
    except PermissionError:
        return "TRANSIENT_IO"
    except FileNotFoundError:
        return "MISSING_OR_CORRUPT"
    except OSError as exc:
        if exc.errno in _TRANSIENT_IO_ERRNOS:
            return "TRANSIENT_IO"
        return "MISSING_OR_CORRUPT"
    return "OK"


def _readable_frame(task_dir: Path, file_name: str) -> bool:
    return _probe_frame_file(task_dir, file_name) == "OK"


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


def _has_existing_frame_files(frames_dir: Path) -> bool:
    for entry in frames_dir.iterdir():
        if entry.is_symlink():
            continue
        if entry.is_file():
            return True
        if entry.is_dir():
            for child in entry.iterdir():
                if not child.is_symlink() and child.is_file():
                    return True
    return False


def recover_startup(
    config: Config,
    database: Database,
    *,
    db_existed_before_startup: bool = True,
) -> RecoveryReport:
    """Reconcile the managed data directory before accepting requests."""
    for directory in (config.tmp_dir, config.playground_tmp_dir):
        for entry in directory.iterdir():
            _remove(entry)
    for entry in config.exports_dir.glob(".staging-*"):
        _remove(entry)

    with database.read_snapshot() as connection:
        task_count = int(connection.execute("SELECT COUNT(*) FROM tasks").fetchone()[0])
        retained = connection.execute(
            """
            SELECT frames.frame_id, frames.task_id, frames.file_name, tasks.status
            FROM frames JOIN tasks USING (task_id)
            WHERE frames.preprocess_status = 'RETAINED'
            """
        ).fetchall()
        missing_rows = connection.execute(
            """
            SELECT frames.task_id, frames.file_name
            FROM frames JOIN tasks USING (task_id)
            WHERE frames.preprocess_status = 'MISSING_FILE'
            """
        ).fetchall()

    retained_paths = {(row["task_id"], row["file_name"]) for row in retained}
    missing_paths = {(row["task_id"], row["file_name"]) for row in missing_rows}

    if (
        not db_existed_before_startup
        and task_count == 0
        and not retained_paths
        and _has_existing_frame_files(config.frames_dir)
    ):
        logger.error(
            "Startup aborted orphan frame cleanup: database was freshly created with 0 tasks "
            "while historical frame files already exist under %s",
            config.frames_dir,
        )
    else:
        for task_dir in config.frames_dir.iterdir():
            if task_dir.is_symlink():
                task_dir.unlink()
            elif task_dir.is_dir():
                for entry in task_dir.iterdir():
                    key = (task_dir.name, entry.name)
                    if entry.is_symlink():
                        _remove(entry)
                        continue
                    if key in retained_paths:
                        continue
                    # Protect MISSING_FILE paths if the operator restored a valid JPEG on disk
                    # (still removes confirmed-corrupt files such as truncated JPEGs).
                    if (
                        key in missing_paths
                        and _probe_frame_file(task_dir, entry.name) != "MISSING_OR_CORRUPT"
                    ):
                        continue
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
            if not _is_path_component(task_id):
                return frame_id
            probe = _probe_frame_file(config.frames_dir / task_id, file_name)
            if probe == "MISSING_OR_CORRUPT":
                return frame_id
            if probe == "TRANSIENT_IO":
                logger.warning(
                    "Transient I/O error reading retained frame %s (%s/%s); skipping MISSING_FILE",
                    frame_id,
                    task_id,
                    file_name,
                )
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
