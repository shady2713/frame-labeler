import ipaddress
from collections.abc import Iterable
from urllib.parse import urlsplit

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from frame_labeler import SERVICE_NAME

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
DEFAULT_PORTS: dict[str, int] = {"http": 80, "https": 443}
_WILDCARD_BIND_HOSTS = frozenset({"0.0.0.0", "::", ""})
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def _normalize_hostname(host: str) -> str:
    cleaned = host.strip().lower()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    return cleaned


def build_allowed_hosts(
    bind_host: str, extra_hosts: Iterable[str] = ()
) -> tuple[frozenset[str], bool]:
    """Compute allowed Host header hostnames and whether numeric IP literals are allowed."""
    normalized_bind = _normalize_hostname(bind_host)
    allowed = {_normalize_hostname(item) for item in extra_hosts if item and item.strip()}
    allow_ip_literals = normalized_bind in _WILDCARD_BIND_HOSTS
    if normalized_bind in ("127.0.0.1", "localhost"):
        allowed.update({"127.0.0.1", "localhost"})
    elif normalized_bind == "::1":
        allowed.update({"::1", "localhost"})
    elif allow_ip_literals:
        allowed.add("localhost")
    else:
        allowed.add(normalized_bind)
    return frozenset(allowed), allow_ip_literals


def _is_ip_literal(hostname: str) -> bool:
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        return False
    return True


def _host_allowed(
    headers: Headers,
    scheme: str,
    *,
    allowed_hosts: frozenset[str],
    allow_ip_literals: bool,
    is_testclient: bool,
) -> bool:
    hosts = headers.getlist("host")
    if len(hosts) != 1:
        return False
    expected = _parse_authority(hosts[0], scheme)
    if expected is None:
        return False
    hostname = expected[1]
    if is_testclient and hostname == "testserver":
        return True
    if hostname in allowed_hosts:
        return True
    if allow_ip_literals and _is_ip_literal(hostname):
        return True
    return False


def _has_invalid_header_chars(value: str) -> bool:
    return any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)


def _parse_authority(host: str, scheme: str) -> tuple[str, str, int] | None:
    scheme_norm = scheme.lower()
    default_port = DEFAULT_PORTS.get(scheme_norm)
    if default_port is None or not host or _has_invalid_header_chars(host):
        return None
    if any(ch in host for ch in ("\\", "/", "?", "#", "@")):
        return None
    try:
        parsed = urlsplit(f"{scheme_norm}://{host}")
        port = parsed.port
    except ValueError:
        return None
    if (
        not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
        or parsed.netloc.endswith(":")
        or port == 0
    ):
        return None
    effective_port = default_port if port is None else port
    return (scheme_norm, parsed.hostname.lower(), effective_port)


def _matches_origin(
    value: str, expected: tuple[str, str, int], *, origin: bool
) -> bool:
    if not value or _has_invalid_header_chars(value) or "\\" in value:
        return False
    if origin:
        if "?" in value or "#" in value:
            return False
    elif "#" in value:
        return False

    try:
        url = urlsplit(value)
        port = url.port
    except ValueError:
        return False

    scheme_norm = url.scheme.lower()
    default_port = DEFAULT_PORTS.get(scheme_norm)
    if (
        default_port is None
        or not url.hostname
        or url.username is not None
        or url.password is not None
        or "@" in url.netloc
        or url.netloc.endswith(":")
        or port == 0
    ):
        return False
    if origin and (url.path or url.query or url.fragment):
        return False

    effective_port = default_port if port is None else port
    return (scheme_norm, url.hostname.lower(), effective_port) == expected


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

    expected = _parse_authority(hosts[0], scheme)
    if expected is None:
        return False
    return (not origins or _matches_origin(origins[0], expected, origin=True)) and (
        not referers or _matches_origin(referers[0], expected, origin=False)
    )


class CSRFMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        *,
        bind_host: str = "127.0.0.1",
        extra_allowed_hosts: Iterable[str] = (),
    ):
        self.app = app
        self.allowed_hosts, self.allow_ip_literals = build_allowed_hosts(
            bind_host, extra_allowed_hosts
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = Headers(scope=scope)
            client = scope.get("client")
            server = scope.get("server")
            # Starlette TestClient sets client[0]=="testclient"; httpx.ASGITransport sets
            # server[0]=="testserver" (real uvicorn sockets always populate numeric getsockname IP).
            is_testclient = bool(
                (client and client[0] == "testclient")
                or (server and server[0] == "testserver")
            )
            if not _host_allowed(
                headers,
                scope["scheme"],
                allowed_hosts=self.allowed_hosts,
                allow_ip_literals=self.allow_ip_literals,
                is_testclient=is_testclient,
            ):
                response = JSONResponse(
                    {"error_code": "FORBIDDEN", "message": "非法的 Host 请求头", "detail": None},
                    status_code=403,
                )
                await response(scope, receive, send)
                return

            if scope["method"].upper() not in SAFE_METHODS and not _same_origin(
                headers, scope["scheme"]
            ):
                response = JSONResponse(
                    {"error_code": "FORBIDDEN", "message": "同源请求校验失败", "detail": None},
                    status_code=403,
                )
                await response(scope, receive, send)
                return

        await self.app(scope, receive, send)
