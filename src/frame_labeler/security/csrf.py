from urllib.parse import urlsplit

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from frame_labeler import SERVICE_NAME

MUTATING_METHODS = {"POST", "PUT", "DELETE"}


def _matches_origin(value: str, scheme: str, host: str, *, origin: bool) -> bool:
    if any(char.isspace() or ord(char) < 32 for char in value):
        return False
    try:
        url = urlsplit(value)
        port = url.port
    except ValueError:
        return False
    if (
        url.scheme != scheme
        or url.netloc != host
        or not url.hostname
        or url.username is not None
        or port == 0
        or "\\" in value
    ):
        return False
    return value == f"{scheme}://{host}" if origin else "#" not in value


def _same_origin(headers: Headers, scheme: str) -> bool:
    hosts = headers.getlist("host")
    origins = headers.getlist("origin")
    referers = headers.getlist("referer")
    if (
        len(hosts) != 1
        or len(origins) > 1
        or len(referers) > 1
        or not (origins or referers)
        or headers.getlist("x-requested-with") != [SERVICE_NAME]
    ):
        return False

    host = hosts[0]
    return (not origins or _matches_origin(origins[0], scheme, host, origin=True)) and (
        not referers or _matches_origin(referers[0], scheme, host, origin=False)
    )


class CSRFMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] == "http"
            and scope["method"] in MUTATING_METHODS
            and not _same_origin(Headers(scope=scope), scope["scheme"])
        ):
            response = JSONResponse(
                {"error_code": "FORBIDDEN", "message": "同源请求校验失败", "detail": None},
                status_code=403,
            )
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)
