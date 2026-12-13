import io
import logging
import logging.handlers
import os
import socket
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import uvicorn

from frame_labeler.api.app import DataDirLock, DataDirLockError, create_app
from frame_labeler.config import Config, validate_data_dir

LOG_MAX_BYTES = 10 * 1024 * 1024
LOG_BACKUP_COUNT = 5
LOG_FORMAT = "%(asctime)s %(levelname)s [%(name)s] %(message)s"
_SERVER_LOGGER_NAMES = ("frame_labeler", "uvicorn", "uvicorn.error", "uvicorn.access")


def _stream_targets_path(stream: Any, target_path: Path) -> bool:
    if stream is None or not hasattr(stream, "fileno"):
        return False
    try:
        stream_stat = os.fstat(stream.fileno())
        target_stat = os.stat(target_path)
    except (OSError, ValueError, io.UnsupportedOperation):
        return False
    return stream_stat.st_dev == target_stat.st_dev and stream_stat.st_ino == target_stat.st_ino


def configure_server_logging(
    config: Config,
) -> tuple[logging.handlers.RotatingFileHandler, Callable[[], None]]:
    """Attach a size-rotating server.log handler across frame_labeler and uvicorn loggers."""
    validate_data_dir(config.data_dir)
    logs_dir = config.data_dir / "logs"
    if logs_dir.is_symlink():
        raise ValueError(f"Application log directory cannot be a symbolic link: {logs_dir}")
    logs_dir.mkdir(parents=True, exist_ok=True)

    log_path = logs_dir / "server.log"
    if log_path.is_symlink():
        raise ValueError(f"Server log file cannot be a symbolic link: {log_path}")

    formatter = logging.Formatter(LOG_FORMAT)
    file_handler = logging.handlers.RotatingFileHandler(
        log_path,
        maxBytes=LOG_MAX_BYTES,
        backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)

    saved_states: list[tuple[logging.Logger, list[logging.Handler], int, bool]] = []
    extra_handlers: list[tuple[logging.Logger, logging.Handler]] = []
    stderr_is_log_file = _stream_targets_path(sys.stderr, log_path)

    for logger_name in _SERVER_LOGGER_NAMES:
        target_logger = logging.getLogger(logger_name)
        saved_states.append(
            (
                target_logger,
                list(target_logger.handlers),
                target_logger.level,
                target_logger.propagate,
            )
        )
        if logger_name == "frame_labeler" and target_logger.level == logging.NOTSET:
            target_logger.setLevel(logging.INFO)
        if logger_name in ("frame_labeler", "uvicorn.error"):
            target_logger.propagate = False

        # Avoid duplicate lines when stdout/stderr is already redirected to server.log.
        for existing in list(target_logger.handlers):
            if (
                isinstance(existing, logging.StreamHandler)
                and not isinstance(existing, logging.FileHandler)
                and _stream_targets_path(getattr(existing, "stream", None), log_path)
            ):
                target_logger.removeHandler(existing)

        target_logger.addHandler(file_handler)

        if logger_name in ("frame_labeler", "uvicorn.error") and not stderr_is_log_file:
            has_stderr = any(
                isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
                for h in target_logger.handlers
            )
            if not has_stderr:
                stderr_handler = logging.StreamHandler(sys.stderr)
                stderr_handler.setFormatter(formatter)
                target_logger.addHandler(stderr_handler)
                extra_handlers.append((target_logger, stderr_handler))

    def cleanup() -> None:
        for target_logger, handler in extra_handlers:
            target_logger.removeHandler(handler)
            handler.close()
        for target_logger, original_handlers, original_level, original_propagate in saved_states:
            target_logger.removeHandler(file_handler)
            target_logger.handlers[:] = original_handlers
            target_logger.setLevel(original_level)
            target_logger.propagate = original_propagate
        file_handler.close()

    return file_handler, cleanup


def main() -> int:
    config = Config.from_env()
    try:
        validate_data_dir(config.data_dir)
        data_dir_lock = DataDirLock.acquire(config.data_dir)
    except (DataDirLockError, ValueError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1

    try:
        def request_shutdown() -> None:
            server.should_exit = True

        app = create_app(
            config,
            request_shutdown=request_shutdown,
            data_dir_lock=data_dir_lock,
        )
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                host=config.host,
                port=config.port,
                workers=1,
                lifespan="on",
                proxy_headers=False,
                timeout_graceful_shutdown=10,
            )
        )
        _, cleanup_logging = configure_server_logging(config)
        try:
            if config.host == "::":
                # Keep the launcher IPv4 loopback probe reachable for the IPv6 wildcard.
                with socket.create_server(
                    ("::", config.port), family=socket.AF_INET6, dualstack_ipv6=True
                ) as listener:
                    server.run(sockets=[listener])
            else:
                server.run()
        finally:
            cleanup_logging()
        return 0 if server.started else 1
    finally:
        data_dir_lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
