import errno
import fcntl
import logging
import os
import sqlite3
import stat
from collections.abc import Callable
from contextlib import asynccontextmanager
from http import HTTPStatus
from pathlib import Path
from threading import Lock
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException

from frame_labeler import SERVICE_NAME, __version__
from frame_labeler.api.routes.endpoints import router as endpoints_router
from frame_labeler.api.routes.exports import router as exports_router
from frame_labeler.api.routes.playground import router as playground_router
from frame_labeler.api.routes.review import router as review_router
from frame_labeler.api.routes.settings import router as settings_router
from frame_labeler.api.routes.system import (
    hydrate_pending_frame_cleanups,
    is_disk_full,
    mark_enospc,
    router,
)
from frame_labeler.api.routes.targets import router as targets_router
from frame_labeler.api.routes.tasks import router as tasks_router
from frame_labeler.config import Config, validate_data_dir
from frame_labeler.db.connection import Database
from frame_labeler.db.migrations import migrate
from frame_labeler.inference.limiter import EndpointLimiterPool
from frame_labeler.playground.service import PlaygroundService
from frame_labeler.scheduler.engine import TaskEngine
from frame_labeler.scheduler.recovery import recover_startup
from frame_labeler.security.csrf import CSRFMiddleware
from frame_labeler.security.secrets import SecretBindingError, SecretScrubFilter, SecretStore

WEB_DIR = Path(__file__).resolve().parents[1] / "web"
LOCK_FILE_NAME = "frame-labeler.lock"
LOCK_FD_ENV_VAR = "FRAME_LABELER_LOCK_FD"
logger = logging.getLogger(__name__)


class DataDirLockError(RuntimeError):
    """Raised when another service instance already holds the data-directory lock."""


class RevalidatingStaticFiles(StaticFiles):
    """Serve buildless frontend assets with Cache-Control: no-cache for ETag revalidation."""

    async def get_response(self, path: str, scope: Any) -> Response:
        response = await super().get_response(path, scope)
        response.headers.setdefault("Cache-Control", "no-cache")
        return response


class DataDirLock:
    """Exclusive non-blocking flock guard for a frame-labeler data directory."""

    def __init__(self, lock_path: Path, fd: int) -> None:
        self.lock_path = lock_path
        self._fd: int | None = fd
        self._release_lock = Lock()

    @property
    def is_held(self) -> bool:
        return self._fd is not None

    @classmethod
    def _try_adopt_env_fd(cls, lock_path: Path) -> "DataDirLock | None":
        raw_fd = os.environ.get(LOCK_FD_ENV_VAR)
        if raw_fd is None:
            return None
        try:
            inherited_fd = int(raw_fd.strip())
        except ValueError:
            os.environ.pop(LOCK_FD_ENV_VAR, None)
            return None
        if inherited_fd < 3:
            os.environ.pop(LOCK_FD_ENV_VAR, None)
            return None

        os.environ.pop(LOCK_FD_ENV_VAR, None)
        try:
            os.set_inheritable(inherited_fd, False)
        except OSError:
            pass

        try:
            path_stat = os.lstat(lock_path)
        except OSError:
            return None
        if stat.S_ISLNK(path_stat.st_mode):
            raise DataDirLockError(f"数据目录锁文件不能为符号链接: {lock_path}")
        if not stat.S_ISREG(path_stat.st_mode):
            return None

        try:
            fd_stat = os.fstat(inherited_fd)
        except OSError:
            return None

        if not stat.S_ISREG(fd_stat.st_mode) or (
            (fd_stat.st_dev, fd_stat.st_ino) != (path_stat.st_dev, path_stat.st_ino)
        ):
            return None

        try:
            fcntl.flock(inherited_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                raise DataDirLockError(
                    f"数据目录 {lock_path.parent} 已有运行中的 frame-labeler 服务实例"
                    f"（锁文件: {lock_path}），已拒绝重复启动。"
                ) from exc
            raise

        try:
            os.set_inheritable(inherited_fd, False)
            try:
                os.fchmod(inherited_fd, 0o600)
            except OSError:
                pass
        except BaseException:
            try:
                fcntl.flock(inherited_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            raise
        return cls(lock_path, inherited_fd)

    @classmethod
    def acquire(cls, data_dir: Path) -> "DataDirLock":
        validate_data_dir(data_dir)
        resolved_dir = Path(data_dir).expanduser().resolve()
        lock_path = resolved_dir / LOCK_FILE_NAME

        adopted = cls._try_adopt_env_fd(lock_path)
        if adopted is not None:
            return adopted

        resolved_dir.mkdir(parents=True, exist_ok=True)
        if lock_path.is_symlink():
            raise DataDirLockError(f"数据目录锁文件不能为符号链接: {lock_path}")

        flags = os.O_RDWR | os.O_CREAT
        if hasattr(os, "O_CLOEXEC"):
            flags |= os.O_CLOEXEC
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW

        try:
            fd = os.open(lock_path, flags, 0o600)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise DataDirLockError(f"数据目录锁文件不能为符号链接: {lock_path}") from exc
            raise

        try:
            os.set_inheritable(fd, False)
            fd_stat = os.fstat(fd)
            if not stat.S_ISREG(fd_stat.st_mode):
                raise DataDirLockError(f"数据目录锁文件类型非法: {lock_path}")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                    raise DataDirLockError(
                        f"数据目录 {resolved_dir} 已有运行中的 frame-labeler 服务实例"
                        f"（锁文件: {lock_path}），已拒绝重复启动。"
                    ) from exc
                raise
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
        except BaseException:
            os.close(fd)
            raise

        return cls(lock_path, fd)

    def release(self) -> None:
        with self._release_lock:
            fd = self._fd
            if fd is None:
                return
            self._fd = None
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass


def error_response(
    status: int, code: str, message: str, detail=None, *, headers: dict | None = None
) -> JSONResponse:
    return JSONResponse(
        {"error_code": code, "message": message, "detail": detail},
        status_code=status,
        headers=headers,
    )


def create_app(
    config: Config | None = None,
    *,
    request_shutdown: Callable[[], None] | None = None,
    data_dir_lock: DataDirLock | None = None,
) -> FastAPI:
    config = config or Config.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        owned_lock: DataDirLock | None = None
        if data_dir_lock is not None:
            if not data_dir_lock.is_held or data_dir_lock.lock_path != (
                config.data_dir / LOCK_FILE_NAME
            ):
                raise DataDirLockError(f"数据目录锁状态无效: {config.data_dir}")
        else:
            owned_lock = DataDirLock.acquire(config.data_dir)

        database: Database | None = None
        task_engine: TaskEngine | None = None
        playground_service: PlaygroundService | None = None
        scrub_filter: SecretScrubFilter | None = None
        attached_filter_targets: list[logging.Filterer] = []
        try:
            config.prepare_directories()
            try:
                db_existed_before_startup = config.database_path.stat().st_size > 0
            except OSError:
                db_existed_before_startup = False
            database = Database(config.database_path)
            migrate(database)
            recover_startup(
                config,
                database,
                db_existed_before_startup=db_existed_before_startup,
            )
            hydrate_pending_frame_cleanups(app.state, database)

            existing_store = getattr(app.state, "secret_store", None)
            secret_store = (
                existing_store
                if existing_store is not None
                else SecretStore(config.data_dir / "secrets.json")
            )
            scrub_filter = SecretScrubFilter(secret_store)
            seen_targets: set[int] = set()
            for candidate_logger in (
                logging.getLogger(),
                logging.getLogger("frame_labeler"),
                logging.getLogger("uvicorn"),
                logging.getLogger("uvicorn.error"),
                logging.getLogger("uvicorn.access"),
            ):
                if id(candidate_logger) not in seen_targets:
                    seen_targets.add(id(candidate_logger))
                    candidate_logger.addFilter(scrub_filter)
                    attached_filter_targets.append(candidate_logger)
                for handler in list(candidate_logger.handlers):
                    if id(handler) not in seen_targets:
                        seen_targets.add(id(handler))
                        handler.addFilter(scrub_filter)
                        attached_filter_targets.append(handler)
            if logging.lastResort is not None and id(logging.lastResort) not in seen_targets:
                seen_targets.add(id(logging.lastResort))
                logging.lastResort.addFilter(scrub_filter)
                attached_filter_targets.append(logging.lastResort)

            existing_limiter = getattr(app.state, "limiter_pool", None)
            limiter_pool = (
                existing_limiter if existing_limiter is not None else EndpointLimiterPool()
            )

            def _resolve_task_api_key(endpoint: dict[str, Any]) -> str | None:
                return secret_store.get_bound_api_key(
                    str(endpoint["endpoint_id"]),
                    str(endpoint["base_url"]),
                    int(endpoint.get("config_version", 1)),
                )

            task_engine = TaskEngine(
                config,
                database,
                on_enospc=lambda: mark_enospc(app.state, config.data_dir),
                enospc_provider=lambda: bool(getattr(app.state, "enospc", False)),
                limiter_pool=limiter_pool,
                api_key_provider=_resolve_task_api_key,
            )

            playground_service = PlaygroundService(
                config,
                database,
                limiter=limiter_pool,
                api_key_resolver=secret_store.get_bound_api_key,
            )
            playground_service.start_cleanup_loop()

            app.state.database = database
            app.state.secret_store = secret_store
            app.state.limiter_pool = limiter_pool
            app.state.task_engine = task_engine
            app.state.playground_service = playground_service
            if getattr(app.state, "active_exports", None) is None:
                app.state.active_exports = {}
            if getattr(app.state, "active_exports_lock", None) is None:
                app.state.active_exports_lock = Lock()
            if getattr(app.state, "endpoint_mutation_lock", None) is None:
                app.state.endpoint_mutation_lock = Lock()
            app.state.enospc = False
            app.state.enospc_free_bytes = None
            app.state.shutdown_requested = False
            yield
        finally:
            try:
                if playground_service is not None:
                    await playground_service.aclose()
            finally:
                try:
                    if task_engine is not None:
                        await task_engine.shutdown()
                finally:
                    try:
                        if scrub_filter is not None:
                            for target in attached_filter_targets:
                                target.removeFilter(scrub_filter)
                    finally:
                        try:
                            if database is not None:
                                database.close()
                        finally:
                            if owned_lock is not None:
                                owned_lock.release()

    app = FastAPI(title=SERVICE_NAME, version=__version__, lifespan=lifespan)
    app.state.config = config
    app.state.request_shutdown = request_shutdown
    app.state.shutdown_lock = Lock()
    app.state.active_exports = {}
    app.state.active_exports_lock = Lock()
    app.state.endpoint_mutation_lock = Lock()
    app.add_middleware(
        CSRFMiddleware,
        bind_host=config.host,
        extra_allowed_hosts=config.allowed_hosts,
    )

    @app.exception_handler(SecretBindingError)
    async def secret_binding_error(request: Request, error: SecretBindingError) -> JSONResponse:
        return error_response(409, SecretBindingError.error_code, str(error))

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, error: HTTPException) -> JSONResponse:
        try:
            code = HTTPStatus(error.status_code).name
        except ValueError:
            code = "HTTP_ERROR"
        message = error.detail if isinstance(error.detail, str) else "请求失败"
        detail = None if isinstance(error.detail, str) else error.detail
        return error_response(error.status_code, code, message, detail, headers=error.headers)

    @app.exception_handler(RequestValidationError)
    async def request_error(request: Request, error: RequestValidationError) -> JSONResponse:
        details = [
            {key: item[key] for key in ("loc", "msg", "type")}
            for item in error.errors()
        ]
        return error_response(422, "VALIDATION_ERROR", "请求参数校验失败", details)

    @app.exception_handler(Exception)
    @app.exception_handler(OSError)
    @app.exception_handler(sqlite3.Error)
    async def server_error(request: Request, error: Exception) -> JSONResponse:
        if is_disk_full(error):
            mark_enospc(request.app.state, request.app.state.config.data_dir)
            return error_response(507, "ENOSPC", "磁盘已满")
        logger.error("Request failed", exc_info=error)
        return error_response(500, "INTERNAL_SERVER_ERROR", "服务处理请求失败")

    app.include_router(router)
    app.include_router(settings_router)
    app.include_router(endpoints_router)
    app.include_router(targets_router)
    app.include_router(playground_router)
    app.include_router(tasks_router)
    app.include_router(review_router)
    app.include_router(exports_router)
    app.mount("/", RevalidatingStaticFiles(directory=WEB_DIR, html=True), name="web")
    return app
