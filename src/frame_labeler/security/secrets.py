"""Fail-closed bound API key storage (0600 atomic secrets.json) and log scrubbing."""

from __future__ import annotations

import errno
import json
import logging
import os
import re
import stat
import traceback
import uuid
from collections.abc import Iterable
from pathlib import Path
from threading import RLock
from typing import Any
from urllib.parse import urlsplit

REDACTED = "***REDACTED***"

_AUTH_HEADER_RE = re.compile(
    r"(?i)(\bauthorization['\"]?[ \t]*[:=][ \t]*['\"]?[ \t]*"
    r"(?:(?:bearer|basic|token|api[-_]?key)[ \t]+)?)"
    r"([^\s'\",;\]\}]+)"
)
_BEARER_TOKEN_RE = re.compile(r"(?i)(\bbearer\s+)([^\s'\",;\]\}]+)")
_PRINTABLE_ASCII_API_KEY_RE = re.compile(r"^[!-~]+$")


def validate_api_key(api_key: str) -> str:
    """Validate and normalize a non-empty printable ASCII API key."""
    if not isinstance(api_key, str):
        raise ValueError("api_key 必须为字符串")
    if any(ch in api_key for ch in ("\r", "\n", "\x00")):
        raise ValueError("api_key 不能包含换行符或空字符")
    cleaned = api_key.strip()
    if not cleaned:
        raise ValueError("api_key 不能为空")
    if not _PRINTABLE_ASCII_API_KEY_RE.fullmatch(cleaned):
        raise ValueError("api_key 仅允许可见 ASCII 字符且不能包含空白或控制字符")
    return cleaned


class SecretBindingError(RuntimeError):
    """Raised fail-closed when a stored endpoint secret mismatches base_url or config_version."""

    error_code = "SECRET_BINDING_MISMATCH"


def normalize_base_url(url: str) -> str:
    """Canonicalize an OpenAI-compatible HTTP(S) base_url.

    Enforces http/https scheme, non-empty host, valid port, no whitespace/control chars,
    no embedded userinfo, no query/fragment, canonical lowercase scheme/host, omission of
    default ports (80/443), and no trailing slash.
    """
    if not isinstance(url, str):
        raise ValueError("base_url 必须是字符串")

    stripped = url.strip()
    if not stripped:
        raise ValueError("base_url 不能为空")
    if any(ch.isspace() or ord(ch) < 32 or 127 <= ord(ch) <= 159 for ch in stripped):
        raise ValueError("base_url 不能包含空白或控制字符")
    if "\\" in stripped:
        raise ValueError("base_url 不能包含反斜杠")
    if "?" in stripped or "#" in stripped:
        raise ValueError("base_url 不能包含查询参数或锚点片段")

    parsed = urlsplit(stripped)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError("base_url 仅支持 http 或 https 协议")

    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("base_url 禁止嵌入用户名或密码凭据")
    if parsed.query or parsed.fragment:
        raise ValueError("base_url 不能包含查询参数或锚点片段")

    host = parsed.hostname
    if not host:
        raise ValueError("base_url 缺少有效主机名")
    host = host.lower()

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("base_url 端口非法") from exc
    if port == 0:
        raise ValueError("base_url 端口不能为 0")

    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        port = None

    host_part = f"[{host}]" if ":" in host else host
    if ":" not in host:
        try:
            host.encode("idna")
        except UnicodeError as exc:
            raise ValueError("base_url 主机名格式非法") from exc
    netloc = f"{host_part}:{port}" if port is not None else host_part
    path = parsed.path.rstrip("/")
    canonical = f"{scheme}://{netloc}{path}"
    try:
        # Ensure downstream httpx URL parser accepts the canonicalized base_url.
        import httpx

        httpx.URL(canonical)
    except Exception as exc:
        raise ValueError("base_url 格式非法") from exc
    return canonical


def _validate_config_version(config_version: int) -> int:
    if type(config_version) is not int or config_version < 1:
        raise ValueError("config_version 必须是 >= 1 的整数")
    return config_version


def _fsync_parent_dir(directory: Path) -> None:
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    try:
        dir_fd = os.open(directory, flags)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


class SecretStore:
    """Thread-safe local secrets.json store with 0600 atomic writes and fail-closed binding."""

    def __init__(self, secrets_path: Path | str) -> None:
        # Preserve the final path component without resolving symlinks so symlink rejection works.
        self.path = Path(os.path.abspath(os.path.expanduser(str(secrets_path))))
        self._lock = RLock()
        self._cached_stat: tuple[int, int, int] | None = None
        self._cached_secrets: set[str] = set()

    def _ensure_not_symlink(self) -> None:
        if self.path.is_symlink():
            raise SecretBindingError("secrets.json 不能为符号链接（fail-closed）")

    def _load_payload(self, *, strict: bool = True) -> dict[str, Any]:
        if self.path.is_symlink():
            if strict:
                raise SecretBindingError("secrets.json 不能为符号链接（fail-closed）")
            return {"endpoints": {}}

        flags = os.O_RDONLY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        if hasattr(os, "O_CLOEXEC"):
            flags |= os.O_CLOEXEC
        if hasattr(os, "O_NONBLOCK"):
            flags |= os.O_NONBLOCK

        try:
            fd = os.open(self.path, flags)
        except FileNotFoundError:
            return {"endpoints": {}}
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                if strict:
                    raise SecretBindingError("secrets.json 不能为符号链接（fail-closed）") from exc
                return {"endpoints": {}}
            if strict:
                raise SecretBindingError(
                    "secrets.json 读取或解析失败，已拒绝读取凭据（fail-closed）"
                ) from exc
            return {"endpoints": {}}

        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                if strict:
                    raise SecretBindingError(
                        "secrets.json 必须为普通文件，已拒绝读取凭据（fail-closed）"
                    )
                return {"endpoints": {}}

            if os.name == "posix":
                if (st.st_mode & 0o077) != 0:
                    if strict:
                        raise SecretBindingError(
                            "secrets.json 文件权限过于宽松（仅允许当前用户读写），"
                            "请在本机执行 chmod 600 secrets.json 修复后重试（fail-closed）"
                        )
                    return {"endpoints": {}}
                if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
                    if strict:
                        raise SecretBindingError(
                            "secrets.json 文件归属用户与当前服务进程不一致，"
                            "请在本机修正文件归属并执行 chmod 600 secrets.json "
                            "后重试（fail-closed）"
                        )
                    return {"endpoints": {}}

            with os.fdopen(fd, "r", encoding="utf-8") as fp:
                fd = -1
                raw = fp.read()
        except SecretBindingError:
            raise
        except (OSError, ValueError) as exc:
            if strict:
                raise SecretBindingError(
                    "secrets.json 读取或解析失败，已拒绝读取凭据（fail-closed）"
                ) from exc
            return {"endpoints": {}}
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass

        try:
            data = json.loads(raw)
        except ValueError as exc:
            if strict:
                raise SecretBindingError(
                    "secrets.json 读取或解析失败，已拒绝读取凭据（fail-closed）"
                ) from exc
            return {"endpoints": {}}

        if not isinstance(data, dict) or not isinstance(data.get("endpoints"), dict):
            if strict:
                raise SecretBindingError(
                    "secrets.json 结构非法，已拒绝读取凭据（fail-closed）"
                )
            return {"endpoints": {}}

        return data

    def _update_cache_locked(self, payload: dict[str, Any]) -> None:
        secrets: set[str] = set()
        endpoints = payload.get("endpoints")
        if isinstance(endpoints, dict):
            for record in endpoints.values():
                if isinstance(record, dict):
                    key = record.get("api_key")
                    if isinstance(key, str) and key:
                        secrets.add(key)
        self._cached_secrets = secrets
        try:
            st = os.stat(self.path)
            self._cached_stat = (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            self._cached_stat = None

    def _atomic_write_locked(self, payload: dict[str, Any]) -> None:
        self._ensure_not_symlink()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        encoded = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode(
            "utf-8"
        )
        tmp_path = self.path.parent / f".{self.path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW

        fd = os.open(tmp_path, flags, 0o600)
        try:
            try:
                os.fchmod(fd, 0o600)
            except (AttributeError, OSError):
                pass
            view = memoryview(encoded)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
            os.fsync(fd)
        except BaseException:
            os.close(fd)
            tmp_path.unlink(missing_ok=True)
            raise
        else:
            os.close(fd)

        try:
            os.replace(tmp_path, self.path)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        _fsync_parent_dir(self.path.parent)
        self._update_cache_locked(payload)

    def set_api_key(
        self,
        endpoint_id: str,
        api_key: str,
        base_url: str,
        config_version: int,
    ) -> None:
        """Bind and atomically persist an endpoint API key with 0600 permissions."""
        if not isinstance(endpoint_id, str) or not endpoint_id.strip():
            raise ValueError("endpoint_id 不能为空")
        cleaned_key = validate_api_key(api_key)
        normalized_url = normalize_base_url(base_url)
        version = _validate_config_version(config_version)

        with self._lock:
            payload = self._load_payload(strict=True)
            endpoints = dict(payload["endpoints"])
            endpoints[endpoint_id] = {
                "api_key": cleaned_key,
                "bound_base_url": normalized_url,
                "config_version": version,
            }
            self._atomic_write_locked({"endpoints": endpoints})

    def delete_api_key(self, endpoint_id: str) -> bool:
        """Atomically remove an endpoint API key and fsync secrets.json."""
        with self._lock:
            self._ensure_not_symlink()
            if not self.path.exists():
                self._cached_secrets.clear()
                self._cached_stat = None
                return False
            payload = self._load_payload(strict=True)
            endpoints = dict(payload["endpoints"])
            if endpoint_id not in endpoints:
                self._update_cache_locked(payload)
                return False
            del endpoints[endpoint_id]
            self._atomic_write_locked({"endpoints": endpoints})
            return True

    def validate_store(self) -> None:
        """Strictly validate secrets.json (reject symlinks/corrupt JSON) before DB mutations."""
        with self._lock:
            self._load_payload(strict=True)

    def has_api_key(self, endpoint_id: str) -> bool:
        """Return True if endpoint_id has a non-empty secret entry stored."""
        with self._lock:
            if self.path.is_symlink() or not self.path.exists():
                return False
            payload = self._load_payload(strict=False)
            record = payload["endpoints"].get(endpoint_id)
            return isinstance(record, dict) and isinstance(record.get("api_key"), str) and bool(
                record["api_key"]
            )

    def get_bound_api_key(
        self,
        endpoint_id: str,
        base_url: str,
        config_version: int,
    ) -> str | None:
        """Return API key ONLY if bound_base_url and config_version match; else fail-closed."""
        target_url = normalize_base_url(base_url)
        expected_version = _validate_config_version(config_version)

        with self._lock:
            if not self.path.exists():
                self._ensure_not_symlink()
                return None
            payload = self._load_payload(strict=True)
            self._update_cache_locked(payload)
            record = payload["endpoints"].get(endpoint_id)
            if record is None:
                return None
            if not isinstance(record, dict):
                raise SecretBindingError(
                    f"节点 {endpoint_id} 凭据记录结构异常，已 fail-closed 拒发"
                )

            api_key = record.get("api_key")
            raw_bound_url = record.get("bound_base_url")
            bound_version = record.get("config_version")

            if not isinstance(api_key, str) or not api_key:
                raise SecretBindingError(
                    f"节点 {endpoint_id} 凭据缺少有效密钥，已 fail-closed 拒发"
                )
            if not isinstance(raw_bound_url, str):
                raise SecretBindingError(
                    f"节点 {endpoint_id} 凭据缺少 bound_base_url，已 fail-closed 拒发"
                )
            try:
                bound_url = normalize_base_url(raw_bound_url)
            except ValueError as exc:
                raise SecretBindingError(
                    f"节点 {endpoint_id} 凭据 bound_base_url 非法，已 fail-closed 拒发"
                ) from exc

            if bound_url != target_url or type(bound_version) is not int or (
                bound_version != expected_version
            ):
                raise SecretBindingError(
                    f"节点 {endpoint_id} 凭据与当前 base_url 或 config_version 不匹配，"
                    "已 fail-closed 拒发"
                )
            return api_key

    def rebind_api_key_version(
        self,
        endpoint_id: str,
        base_url: str,
        expected_old_version: int,
        new_config_version: int,
    ) -> bool:
        """Rebind an existing secret to a bumped config_version when base_url is unchanged.

        Verifies the existing secret already matches (base_url, expected_old_version) before
        updating to new_config_version; refuses to rebind mismatched credentials (fail-closed).
        """
        target_url = normalize_base_url(base_url)
        old_ver = _validate_config_version(expected_old_version)
        new_ver = _validate_config_version(new_config_version)

        with self._lock:
            if not self.path.exists():
                self._ensure_not_symlink()
                return False
            payload = self._load_payload(strict=True)
            endpoints = dict(payload["endpoints"])
            record = endpoints.get(endpoint_id)
            if record is None:
                return False
            if not isinstance(record, dict):
                raise SecretBindingError(
                    f"节点 {endpoint_id} 原凭据记录损坏，拒绝自动延续绑定"
                )
            api_key = record.get("api_key")
            raw_bound_url = record.get("bound_base_url")
            bound_version = record.get("config_version")
            if (
                not isinstance(api_key, str)
                or not api_key
                or not isinstance(raw_bound_url, str)
                or type(bound_version) is not int
            ):
                raise SecretBindingError(
                    f"节点 {endpoint_id} 原凭据不完整，拒绝自动延续绑定"
                )
            try:
                bound_url = normalize_base_url(raw_bound_url)
            except ValueError as exc:
                raise SecretBindingError(
                    f"节点 {endpoint_id} 原凭据地址非法，拒绝自动延续绑定"
                ) from exc
            if bound_url != target_url or bound_version != old_ver:
                raise SecretBindingError(
                    f"节点 {endpoint_id} 原凭据与旧配置不匹配，拒绝自动延续绑定（fail-closed）"
                )

            endpoints[endpoint_id] = {
                "api_key": api_key,
                "bound_base_url": target_url,
                "config_version": new_ver,
            }
            self._atomic_write_locked({"endpoints": endpoints})
            return True

    def known_secrets(self) -> set[str]:
        """Return currently stored non-empty API keys for log scrubbing without raising."""
        with self._lock:
            try:
                if self.path.is_symlink() or not self.path.exists():
                    self._cached_secrets = set()
                    self._cached_stat = None
                    return set()
                st = os.stat(self.path)
                sig = (st.st_mtime_ns, st.st_size, st.st_ino)
                if sig != self._cached_stat:
                    payload = self._load_payload(strict=False)
                    self._update_cache_locked(payload)
            except OSError:
                return set(self._cached_secrets)
            return set(self._cached_secrets)


class SecretScrubFilter(logging.Filter):
    """Logging filter scrubbing Authorization/Bearer headers and known SecretStore keys."""

    def __init__(
        self,
        secret_store: SecretStore | None = None,
        *,
        extra_secrets: Iterable[str] = (),
    ) -> None:
        super().__init__()
        self._secret_store = secret_store
        self._extra_secrets = tuple(s for s in extra_secrets if isinstance(s, str) and s)

    def _collect_secrets(self) -> list[str]:
        found: set[str] = set(self._extra_secrets)
        if self._secret_store is not None:
            found.update(self._secret_store.known_secrets())
        return sorted(found, key=len, reverse=True)

    def scrub_text(self, text: str) -> str:
        result = _AUTH_HEADER_RE.sub(rf"\1{REDACTED}", text)
        result = _BEARER_TOKEN_RE.sub(rf"\1{REDACTED}", result)
        for secret in self._collect_secrets():
            if secret in result:
                result = result.replace(secret, REDACTED)
        return result

    def _scrub_value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.scrub_text(value)
        if isinstance(value, tuple):
            return tuple(self._scrub_value(item) for item in value)
        if isinstance(value, list):
            return [self._scrub_value(item) for item in value]
        if isinstance(value, dict):
            return {k: self._scrub_value(v) for k, v in value.items()}
        if isinstance(value, BaseException):
            return self.scrub_text(str(value))
        return value

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if record.args:
                if (
                    record.name == "uvicorn.access"
                    and isinstance(record.args, tuple)
                    and len(record.args) == 5
                ):
                    # uvicorn.logging.AccessFormatter unpacks the 5-tuple record.args directly.
                    record.msg = self._scrub_value(record.msg)
                    record.args = self._scrub_value(record.args)
                else:
                    try:
                        formatted = record.getMessage()
                    except Exception:
                        record.msg = self._scrub_value(record.msg)
                        record.args = self._scrub_value(record.args)
                    else:
                        record.msg = self.scrub_text(formatted)
                        record.args = ()
            else:
                if isinstance(record.msg, str):
                    record.msg = self.scrub_text(record.msg)
                elif record.msg is not None:
                    record.msg = self.scrub_text(str(record.msg))

            if record.exc_info and record.exc_info != (None, None, None):
                if isinstance(record.exc_info, BaseException):
                    formatted_exc = "".join(
                        traceback.format_exception(
                            type(record.exc_info),
                            record.exc_info,
                            record.exc_info.__traceback__,
                        )
                    ).rstrip("\n")
                else:
                    formatted_exc = "".join(traceback.format_exception(*record.exc_info)).rstrip(
                        "\n"
                    )
                record.exc_text = self.scrub_text(formatted_exc)
                record.exc_info = None
            elif isinstance(record.exc_text, str):
                record.exc_text = self.scrub_text(record.exc_text)

            if isinstance(record.stack_info, str):
                record.stack_info = self.scrub_text(record.stack_info)
        except Exception:
            # Never break application logging from inside a scrubbing filter.
            pass
        return True
