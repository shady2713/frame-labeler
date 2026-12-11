import logging
import sqlite3
from collections.abc import Callable
from contextlib import asynccontextmanager
from http import HTTPStatus
from pathlib import Path
from threading import Lock

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException

from frame_labeler import SERVICE_NAME, __version__
from frame_labeler.api.routes.system import is_disk_full, router
from frame_labeler.api.routes.tasks import router as tasks_router
from frame_labeler.config import Config
from frame_labeler.db.connection import Database
from frame_labeler.db.migrations import migrate
from frame_labeler.scheduler.engine import TaskEngine
from frame_labeler.scheduler.recovery import recover_startup
from frame_labeler.security.csrf import CSRFMiddleware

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
        task_engine = TaskEngine(
            config,
            database,
            on_enospc=lambda: setattr(app.state, "enospc", True),
        )
        try:
            migrate(database)
            recover_startup(config, database)
            app.state.database = database
            app.state.task_engine = task_engine
            app.state.enospc = False
            app.state.shutdown_requested = False
            yield
        finally:
            await task_engine.shutdown()
            database.close()

    app = FastAPI(title=SERVICE_NAME, version=__version__, lifespan=lifespan)
    app.state.config = config
    app.state.request_shutdown = request_shutdown
    app.state.shutdown_lock = Lock()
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
            request.app.state.enospc = True
            return error_response(507, "ENOSPC", "磁盘已满")
        logger.error("Request failed", exc_info=error)
        return error_response(500, "INTERNAL_SERVER_ERROR", "服务处理请求失败")

    app.include_router(router)
    app.include_router(tasks_router)
    app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
    return app
