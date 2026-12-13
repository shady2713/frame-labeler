import errno
import json
import logging
import os
import shutil
import stat
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image, UnidentifiedImageError

from frame_labeler.config import Config, utc_now
from frame_labeler.db.connection import Database
from frame_labeler.db.repositories import set_setting

logger = logging.getLogger(__name__)

ORPHAN_CLEANUP_SUSPENDED_SETTING_KEY = "_orphan_cleanup_suspended"
PENDING_FRAME_CLEANUPS_SETTING_KEY = "_pending_frame_cleanups"

_CONFIRMED_MISSING_ERRNOS = frozenset(
    {
        errno.ENOENT,
        errno.ENOTDIR,
        errno.ELOOP,
        errno.EISDIR,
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
    if not _is_path_component(file_name):
        return "MISSING_OR_CORRUPT"
    path = task_dir / file_name
    try:
        dir_st = os.lstat(task_dir)
        if stat.S_ISLNK(dir_st.st_mode) or not stat.S_ISDIR(dir_st.st_mode):
            return "MISSING_OR_CORRUPT"
        file_st = os.lstat(path)
        if stat.S_ISLNK(file_st.st_mode) or not stat.S_ISREG(file_st.st_mode):
            return "MISSING_OR_CORRUPT"
    except (PermissionError, TimeoutError, BlockingIOError, InterruptedError, ConnectionError):
        return "TRANSIENT_IO"
    except OSError as exc:
        if isinstance(exc, (FileNotFoundError, NotADirectoryError, IsADirectoryError)) or (
            exc.errno in _CONFIRMED_MISSING_ERRNOS
        ):
            return "MISSING_OR_CORRUPT"
        return "TRANSIENT_IO"
    try:
        # Draft downscale still reads the full JPEG bitstream (catching truncated data)
        # while avoiding uncompressed 4K RGB allocation during startup reconciliation.
        with Image.open(path) as image:
            image.draft("L", (1, 1))
            image.load()
    except (UnidentifiedImageError, SyntaxError, ValueError, Image.DecompressionBombError):
        return "MISSING_OR_CORRUPT"
    except (PermissionError, TimeoutError, BlockingIOError, InterruptedError, ConnectionError):
        return "TRANSIENT_IO"
    except OSError as exc:
        if (
            exc.errno is None
            or isinstance(exc, (FileNotFoundError, NotADirectoryError, IsADirectoryError))
            or exc.errno in _CONFIRMED_MISSING_ERRNOS
        ):
            return "MISSING_OR_CORRUPT"
        return "TRANSIENT_IO"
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


def load_pending_frame_cleanups_from_db(conn: Any) -> dict[str, dict[str, Any]]:
    """Load persisted pending frame cleanup entries from internal SQLite settings."""
    row = conn.execute(
        "SELECT value_json FROM settings WHERE key = ?",
        (PENDING_FRAME_CLEANUPS_SETTING_KEY,),
    ).fetchone()
    if row is None:
        return {}
    try:
        raw = json.loads(row[0])
    except (TypeError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for task_id, item in raw.items():
        if not isinstance(task_id, str) or not task_id or not isinstance(item, dict):
            continue
        result[task_id] = {
            "task_id": task_id,
            "cleanup_status": str(item.get("cleanup_status") or "FAILED"),
            "remaining_path": (
                str(item["remaining_path"]) if item.get("remaining_path") is not None else None
            ),
            "error": str(item["error"]) if item.get("error") is not None else None,
            "failed_at": str(item.get("failed_at") or utc_now()),
        }
    return result


def save_pending_frame_cleanups_to_db(conn: Any, pending: dict[str, dict[str, Any]]) -> None:
    """Persist pending frame cleanups or remove the internal key completely when empty."""
    if pending:
        set_setting(conn, PENDING_FRAME_CLEANUPS_SETTING_KEY, pending)
    else:
        conn.execute(
            "DELETE FROM settings WHERE key = ?",
            (PENDING_FRAME_CLEANUPS_SETTING_KEY,),
        )


def _reconcile_pending_frame_cleanups(
    config: Config,
    database: Database,
    pending: dict[str, dict[str, Any]],
    existing_task_ids: set[str],
) -> set[str]:
    """Retry persisted pending task frame directory removals safely during startup."""
    if not pending:
        return set()

    updated_pending: dict[str, dict[str, Any]] = {k: dict(v) for k, v in pending.items()}
    changed = False

    try:
        frames_root_is_symlink = config.frames_dir.is_symlink()
        resolved_root = config.frames_dir.resolve()
    except OSError as exc:
        logger.warning(
            "Startup pending frame cleanup could not inspect frames root %s: %s",
            config.frames_dir,
            exc,
        )
        return set(updated_pending.keys())

    for task_id, entry in list(updated_pending.items()):
        if task_id in existing_task_ids:
            updated_pending.pop(task_id, None)
            changed = True
            continue
        if not _is_path_component(task_id):
            updated_pending.pop(task_id, None)
            changed = True
            continue

        target_dir = config.frames_dir / task_id
        if frames_root_is_symlink:
            new_err = "帧根目录为符号链接，拒绝执行清理"
            if entry.get("error") != new_err:
                entry["error"] = new_err
                entry["remaining_path"] = str(target_dir)
                changed = True
            continue

        try:
            st = os.lstat(target_dir)
        except FileNotFoundError:
            updated_pending.pop(task_id, None)
            changed = True
            continue
        except OSError as exc:
            logger.warning(
                "Startup pending frame cleanup failed to inspect %s: %s", target_dir, exc
            )
            new_err = f"{target_dir}: {exc}"
            if entry.get("error") != new_err:
                entry["error"] = new_err
                entry["remaining_path"] = str(target_dir)
                changed = True
            continue

        if stat.S_ISLNK(st.st_mode):
            new_err = "任务帧目录为符号链接，已跳过删除以保护外部目标"
            logger.warning(
                "Startup pending frame cleanup skipped symlink directory %s", target_dir
            )
            if entry.get("error") != new_err:
                entry["error"] = new_err
                entry["remaining_path"] = str(target_dir)
                changed = True
            continue

        try:
            resolved_dir = target_dir.resolve()
            outside = (
                os.path.commonpath([str(resolved_dir), str(resolved_root)]) != str(resolved_root)
                or resolved_dir == resolved_root
            )
        except (OSError, ValueError) as exc:
            logger.warning(
                "Startup pending frame cleanup failed boundary check for %s: %s",
                target_dir,
                exc,
            )
            new_err = f"{target_dir}: {exc}"
            if entry.get("error") != new_err:
                entry["error"] = new_err
                entry["remaining_path"] = str(target_dir)
                changed = True
            continue

        if outside:
            new_err = "任务帧目录超出允许边界，拒绝执行清理"
            if entry.get("error") != new_err:
                entry["error"] = new_err
                entry["remaining_path"] = str(target_dir)
                changed = True
            continue

        errors: list[str] = []

        def _record_error(_func: Any, path: str, exc_info: Any) -> None:
            exc = exc_info[1] if isinstance(exc_info, tuple) and len(exc_info) > 1 else exc_info
            errors.append(f"{path}: {exc}")

        if stat.S_ISDIR(st.st_mode):
            try:
                shutil.rmtree(target_dir, onerror=_record_error)
            except OSError as exc:
                errors.append(f"{target_dir}: {exc}")
        else:
            try:
                target_dir.unlink(missing_ok=True)
            except OSError as exc:
                errors.append(f"{target_dir}: {exc}")

        still_present = False
        try:
            os.lstat(target_dir)
            still_present = True
        except FileNotFoundError:
            still_present = False
        except OSError as exc:
            still_present = True
            errors.append(f"{target_dir}: {exc}")

        if not still_present and not errors:
            updated_pending.pop(task_id, None)
            changed = True
        else:
            err_msg = "; ".join(errors[:5]) if errors else "物理帧目录清理后仍有残留"
            logger.warning(
                "Startup pending frame cleanup could not remove %s: %s", target_dir, err_msg
            )
            if (
                entry.get("error") != err_msg
                or entry.get("remaining_path") != str(target_dir)
                or entry.get("cleanup_status") != "FAILED"
            ):
                entry["cleanup_status"] = "FAILED"
                entry["remaining_path"] = str(target_dir)
                entry["error"] = err_msg
                changed = True

    if changed:
        with database.write_tx() as conn:
            save_pending_frame_cleanups_to_db(conn, updated_pending)

    return set(updated_pending.keys())


def _has_existing_frame_files(frames_dir: Path) -> bool:
    try:
        entries = list(frames_dir.iterdir())
    except OSError:
        return False
    for entry in entries:
        try:
            if entry.is_symlink():
                continue
            if entry.is_file():
                return True
            if entry.is_dir():
                for child in entry.iterdir():
                    try:
                        if not child.is_symlink() and child.is_file():
                            return True
                    except OSError:
                        continue
        except OSError:
            continue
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
        existing_task_ids = {
            str(row[0]) for row in connection.execute("SELECT task_id FROM tasks").fetchall()
        }
        task_count = len(existing_task_ids)
        suspended_row = connection.execute(
            "SELECT value_json FROM settings WHERE key = ?",
            (ORPHAN_CLEANUP_SUSPENDED_SETTING_KEY,),
        ).fetchone()
        pending_cleanups = load_pending_frame_cleanups_from_db(connection)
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

    orphan_cleanup_suspended = False
    if suspended_row is not None:
        try:
            orphan_cleanup_suspended = bool(json.loads(suspended_row[0]))
        except (TypeError, ValueError):
            orphan_cleanup_suspended = True

    retained_paths = {(row["task_id"], row["file_name"]) for row in retained}
    missing_paths = {(row["task_id"], row["file_name"]) for row in missing_rows}

    if (
        not db_existed_before_startup
        and task_count == 0
        and not retained_paths
        and _has_existing_frame_files(config.frames_dir)
    ):
        with database.write_tx() as conn:
            set_setting(conn, ORPHAN_CLEANUP_SUSPENDED_SETTING_KEY, True)
        logger.error(
            "Startup aborted orphan frame cleanup: database was freshly created with 0 tasks "
            "while historical frame files already exist under %s; persisted %s=true",
            config.frames_dir,
            ORPHAN_CLEANUP_SUSPENDED_SETTING_KEY,
        )
    elif orphan_cleanup_suspended:
        logger.warning(
            "Startup skipped orphan frame cleanup because %s is set in database settings; "
            "historical frame files under %s remain preserved",
            ORPHAN_CLEANUP_SUSPENDED_SETTING_KEY,
            config.frames_dir,
        )
    else:
        remaining_pending_task_ids = _reconcile_pending_frame_cleanups(
            config, database, pending_cleanups, existing_task_ids
        )
        try:
            frame_entries = list(config.frames_dir.iterdir())
        except OSError as exc:
            logger.warning(
                "Startup orphan cleanup could not scan %s: %s", config.frames_dir, exc
            )
            frame_entries = []

        for task_dir in frame_entries:
            if task_dir.name in remaining_pending_task_ids:
                continue
            try:
                if task_dir.is_symlink():
                    task_dir.unlink()
                elif task_dir.is_dir():
                    try:
                        child_entries = list(task_dir.iterdir())
                    except OSError as exc:
                        logger.warning(
                            "Startup orphan cleanup could not read directory %s: %s",
                            task_dir,
                            exc,
                        )
                        continue
                    for entry in child_entries:
                        try:
                            key = (task_dir.name, entry.name)
                            if entry.is_symlink():
                                _remove(entry)
                                continue
                            if key in retained_paths:
                                continue
                            # Protect MISSING_FILE paths if the operator restored a valid JPEG
                            # on disk (still removes confirmed-corrupt files such as truncated
                            # JPEGs).
                            if (
                                key in missing_paths
                                and _probe_frame_file(task_dir, entry.name) != "MISSING_OR_CORRUPT"
                            ):
                                continue
                            _remove(entry)
                        except OSError as exc:
                            logger.warning(
                                "Startup orphan cleanup failed to remove %s: %s",
                                entry,
                                exc,
                            )
                else:
                    _remove(task_dir)
            except OSError as exc:
                logger.warning(
                    "Startup orphan cleanup failed on %s: %s",
                    task_dir,
                    exc,
                )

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
