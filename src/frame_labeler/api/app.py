import logging
import sqlite3
from collections.abc import Callable
from contextlib import asynccontextmanager
from http import HTTPStatus
from pathlib import Path
from threading import Lock
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException

from frame_labeler import SERVICE_NAME, __version__
from frame_labeler.api.routes.endpoints import router as endpoints_router
from frame_labeler.api.routes.exports import router as exports_router
from frame_labeler.api.routes.playground import router as playground_router
from frame_labeler.api.routes.review import router as review_router
from frame_labeler.api.routes.settings import router as settings_router
from frame_labeler.api.routes.system import is_disk_full, mark_enospc, router
from frame_labeler.api.routes.targets import router as targets_router
from frame_labeler.api.routes.tasks import router as tasks_router
from frame_labeler.config import Config
from frame_labeler.db.connection import Database
from frame_labeler.db.migrations import migrate
from frame_labeler.inference.limiter import EndpointLimiterPool
from frame_labeler.playground.service import PlaygroundService
from frame_labeler.scheduler.engine import TaskEngine
from frame_labeler.scheduler.recovery import recover_startup
from frame_labeler.security.csrf import CSRFMiddleware
from frame_labeler.security.secrets import SecretScrubFilter, SecretStore

WEB_DIR = Path(__file__).resolve().parents[1] / "web"
logger = logging.getLogger(__name__)


def error_response(
    status: int, code: str, message: str, detail=None, *, headers: dict | None = None
) -> JSONResponse:
    return JSONResponse(
        {"error_code": code, "message": message, "detail": detail},
        status_code=status,
        headers=headers,
    )


def create_app(
    config: Config | None = None, *, request_shutdown: Callable[[], None] | None = None
) -> FastAPI:
    config = config or Config.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        config.prepare_directories()
        database = Database(config.database_path)
        task_engine: TaskEngine | None = None
        playground_service: PlaygroundService | None = None
        scrub_filter: SecretScrubFilter | None = None
        attached_filter_targets: list[logging.Filterer] = []
        try:
            migrate(database)
            recover_startup(config, database)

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
            if playground_service is not None:
                await playground_service.aclose()
            if task_engine is not None:
                await task_engine.shutdown()
            if scrub_filter is not None:
                for target in attached_filter_targets:
                    target.removeFilter(scrub_filter)
            database.close()

    app = FastAPI(title=SERVICE_NAME, version=__version__, lifespan=lifespan)
    app.state.config = config
    app.state.request_shutdown = request_shutdown
    app.state.shutdown_lock = Lock()
    app.state.active_exports = {}
    app.state.active_exports_lock = Lock()
    app.state.endpoint_mutation_lock = Lock()
    app.add_middleware(CSRFMiddleware)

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
    app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
    return app
