"""Model endpoint pool CRUD, crash-safe bound secrets, soft retirement, and connectivity probe."""

from __future__ import annotations

import errno
import inspect
import json
import logging
import socket
import sqlite3
import time
import uuid
from contextlib import asynccontextmanager
from threading import Lock
from typing import Any, Literal

import httpx
from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from frame_labeler.api.routes.system import is_disk_full, mark_enospc
from frame_labeler.config import utc_now
from frame_labeler.security.secrets import (
    SecretBindingError,
    SecretStore,
    normalize_base_url,
    validate_api_key,
)

router = APIRouter(prefix="/api", tags=["endpoints"])
logger = logging.getLogger(__name__)
_ENDPOINT_MUTATION_LOCK_INIT_GUARD = Lock()
_EXPECTED_ENDPOINT_FIELD_KEYS: frozenset[str] = frozenset({"name", "enabled"})

EndpointMode = Literal["DETECTION", "CLASSIFICATION"]

DETECTION_PARSERS: frozenset[str] = frozenset({"wevisone_token", "json_bbox"})
CLASSIFICATION_PARSERS: frozenset[str] = frozenset({"json_cls"})


def _strict_int(value: Any) -> int:
    if type(value) is not int:
        raise ValueError("必须为整数")
    return value


def _strict_bool(value: Any) -> bool:
    if type(value) is not bool:
        raise ValueError("必须为布尔值")
    return value


def _validate_mode_parser_pair(mode: str, parser_profile: str) -> None:
    if mode == "DETECTION" and parser_profile not in DETECTION_PARSERS:
        raise ValueError(
            f"DETECTION 模式仅支持解析器 {sorted(DETECTION_PARSERS)}，收到: {parser_profile}"
        )
    if mode == "CLASSIFICATION" and parser_profile not in CLASSIFICATION_PARSERS:
        raise ValueError(
            f"CLASSIFICATION 模式仅支持解析器 {sorted(CLASSIFICATION_PARSERS)}，"
            f"收到: {parser_profile}"
        )


def _default_parser_for_mode(mode: str) -> str:
    return "json_bbox" if mode == "DETECTION" else "json_cls"


class EndpointCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    base_url: str = Field(min_length=1, max_length=1024)
    model: str = Field(min_length=1, max_length=200)
    mode: EndpointMode = "DETECTION"
    parser_profile: str | None = Field(default=None, min_length=1, max_length=64)
    max_concurrency: int = Field(default=4, ge=1, le=128)
    timeout_sec: int = Field(default=60, ge=5, le=600)
    max_image_edge: int = Field(default=0, ge=0, le=16384)
    enabled: bool = True
    api_key: str | None = Field(default=None, max_length=4096)

    @field_validator("name", "model", mode="before")
    @classmethod
    def _strip_required_str(cls, v: Any) -> str:
        if not isinstance(v, str):
            raise ValueError("必须为字符串")
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("不能为空")
        return cleaned

    @field_validator("base_url", mode="before")
    @classmethod
    def _normalize_url(cls, v: Any) -> str:
        return normalize_base_url(v)

    @field_validator("parser_profile", mode="before")
    @classmethod
    def _strip_optional_parser(cls, v: Any) -> str | None:
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("parser_profile 必须为字符串")
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("parser_profile 不能为空")
        return cleaned

    @field_validator("max_concurrency", "timeout_sec", "max_image_edge", mode="before")
    @classmethod
    def _check_ints(cls, v: Any) -> int:
        return _strict_int(v)

    @field_validator("enabled", mode="before")
    @classmethod
    def _check_enabled(cls, v: Any) -> bool:
        return _strict_bool(v)

    @field_validator("api_key", mode="before")
    @classmethod
    def _clean_api_key(cls, v: Any) -> str | None:
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("api_key 必须为字符串")
        if any(ch in v for ch in ("\r", "\n", "\x00")):
            raise ValueError("api_key 不能包含换行符或空字符")
        cleaned = v.strip()
        if not cleaned:
            return None
        return validate_api_key(cleaned)

    @model_validator(mode="after")
    def _finalize_parser(self) -> "EndpointCreateRequest":
        if self.parser_profile is None:
            self.parser_profile = _default_parser_for_mode(self.mode)
        _validate_mode_parser_pair(self.mode, self.parser_profile)
        return self


class EndpointUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=120)
    base_url: str | None = Field(default=None, min_length=1, max_length=1024)
    model: str | None = Field(default=None, min_length=1, max_length=200)
    mode: EndpointMode | None = None
    parser_profile: str | None = Field(default=None, min_length=1, max_length=64)
    max_concurrency: int | None = Field(default=None, ge=1, le=128)
    timeout_sec: int | None = Field(default=None, ge=5, le=600)
    max_image_edge: int | None = Field(default=None, ge=0, le=16384)
    enabled: bool | None = None
    api_key: str | None = Field(default=None, max_length=4096)
    clear_api_key: bool = False
    expected_config_version: int | None = Field(default=None, ge=1)
    expected_fields: dict[str, Any] | None = None

    @field_validator("name", "model", "parser_profile", mode="before")
    @classmethod
    def _strip_optional_str(cls, v: Any) -> str | None:
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("必须为字符串")
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("不能为空")
        return cleaned

    @field_validator("base_url", mode="before")
    @classmethod
    def _normalize_optional_url(cls, v: Any) -> str | None:
        if v is None:
            return None
        return normalize_base_url(v)

    @field_validator(
        "max_concurrency", "timeout_sec", "max_image_edge", "expected_config_version", mode="before"
    )
    @classmethod
    def _check_optional_ints(cls, v: Any) -> int | None:
        return None if v is None else _strict_int(v)

    @field_validator("enabled", "clear_api_key", mode="before")
    @classmethod
    def _check_optional_bools(cls, v: Any) -> bool | None:
        return None if v is None else _strict_bool(v)

    @field_validator("api_key", mode="before")
    @classmethod
    def _clean_api_key(cls, v: Any) -> str | None:
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("api_key 必须为字符串")
        if any(ch in v for ch in ("\r", "\n", "\x00")):
            raise ValueError("api_key 不能包含换行符或空字符")
        cleaned = v.strip()
        if not cleaned:
            return None
        return validate_api_key(cleaned)

    @field_validator("expected_fields", mode="before")
    @classmethod
    def _check_expected_fields(cls, v: Any) -> dict[str, Any] | None:
        if v is None:
            return None
        if not isinstance(v, dict):
            raise ValueError("expected_fields 必须为对象")
        cleaned: dict[str, Any] = {}
        for key, raw_val in v.items():
            if not isinstance(key, str) or key not in _EXPECTED_ENDPOINT_FIELD_KEYS:
                raise ValueError(f"expected_fields 不支持的字段: {key}")
            if key == "name":
                if not isinstance(raw_val, str):
                    raise ValueError("expected_fields.name 必须为字符串")
                cleaned["name"] = raw_val.strip()
            elif key == "enabled":
                cleaned["enabled"] = _strict_bool(raw_val)
        return cleaned

    @model_validator(mode="after")
    def _validate_combination(self) -> "EndpointUpdateRequest":
        non_nullable = (
            "name",
            "base_url",
            "model",
            "mode",
            "parser_profile",
            "max_concurrency",
            "timeout_sec",
            "max_image_edge",
            "enabled",
            "clear_api_key",
        )
        for field_name in non_nullable:
            if field_name in self.model_fields_set and getattr(self, field_name) is None:
                raise ValueError(f"字段 {field_name} 不能为 null")
        if self.clear_api_key and self.api_key is not None:
            raise ValueError("不能同时提供新的 api_key 并设置 clear_api_key=true")
        return self


def get_secret_store(request: Request) -> SecretStore:
    store = getattr(request.app.state, "secret_store", None)
    if store is None:
        store = SecretStore(request.app.state.config.data_dir / "secrets.json")
        request.app.state.secret_store = store
    return store


def _get_endpoint_mutation_lock(request: Request) -> Lock:
    lock = getattr(request.app.state, "endpoint_mutation_lock", None)
    if lock is None:
        with _ENDPOINT_MUTATION_LOCK_INIT_GUARD:
            lock = getattr(request.app.state, "endpoint_mutation_lock", None)
            if lock is None:
                lock = Lock()
                request.app.state.endpoint_mutation_lock = lock
    return lock


def _serialize_endpoint(
    row: sqlite3.Row | dict[str, Any], secret_store: SecretStore
) -> dict[str, Any]:
    endpoint_id = str(row["endpoint_id"])
    return {
        "endpoint_id": endpoint_id,
        "name": str(row["name"]),
        "base_url": str(row["base_url"]),
        "model": str(row["model"]),
        "mode": str(row["mode"]),
        "parser_profile": str(row["parser_profile"]),
        "max_concurrency": int(row["max_concurrency"]),
        "timeout_sec": int(row["timeout_sec"]),
        "max_image_edge": int(row["max_image_edge"]),
        "config_version": int(row["config_version"]),
        "enabled": bool(row["enabled"]),
        "archived": bool(row["archived"]),
        "has_api_key": secret_store.has_api_key(endpoint_id),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
    }


def _fetch_endpoint_row(conn: sqlite3.Connection, endpoint_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM endpoints WHERE endpoint_id = ?",
        (endpoint_id,),
    ).fetchone()


def _canonical_stored_url(raw_url: str) -> str:
    try:
        return normalize_base_url(raw_url)
    except ValueError:
        return raw_url.strip().rstrip("/")


def _find_endpoint_references(conn: sqlite3.Connection, endpoint_id: str) -> dict[str, int]:
    task_refs = 0
    for row in conn.execute("SELECT endpoint_ids_json, snapshot_json FROM tasks").fetchall():
        referenced = False
        try:
            ep_ids = json.loads(row["endpoint_ids_json"] or "[]")
            if isinstance(ep_ids, list) and endpoint_id in ep_ids:
                referenced = True
        except ValueError:
            pass
        if not referenced:
            try:
                snapshot = json.loads(row["snapshot_json"] or "{}")
                snap_eps = snapshot.get("endpoints") if isinstance(snapshot, dict) else None
                if isinstance(snap_eps, list) and any(
                    isinstance(ep, dict) and ep.get("endpoint_id") == endpoint_id
                    for ep in snap_eps
                ):
                    referenced = True
            except ValueError:
                pass
        if referenced:
            task_refs += 1

    batch_refs = int(
        conn.execute(
            "SELECT COUNT(*) FROM frame_batches WHERE endpoint_id = ?",
            (endpoint_id,),
        ).fetchone()[0]
    )
    detection_refs = int(
        conn.execute(
            "SELECT COUNT(*) FROM detections WHERE endpoint_id = ?",
            (endpoint_id,),
        ).fetchone()[0]
    )
    return {
        "tasks": task_refs,
        "frame_batches": batch_refs,
        "detections": detection_refs,
    }


@router.get("/endpoints")
def list_endpoints(
    request: Request,
    include_archived: bool = Query(default=False),
) -> dict[str, Any]:
    db = request.app.state.database
    secret_store = get_secret_store(request)
    with db.read_snapshot() as conn:
        if include_archived:
            rows = conn.execute(
                "SELECT * FROM endpoints ORDER BY archived ASC, created_at ASC, endpoint_id ASC"
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM endpoints
                WHERE archived = 0
                ORDER BY created_at ASC, endpoint_id ASC
                """
            ).fetchall()
    return {"items": [_serialize_endpoint(row, secret_store) for row in rows]}


@router.get("/endpoints/{endpoint_id}")
def get_endpoint(endpoint_id: str, request: Request) -> dict[str, Any]:
    db = request.app.state.database
    secret_store = get_secret_store(request)
    with db.read_snapshot() as conn:
        row = _fetch_endpoint_row(conn, endpoint_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"模型节点不存在: {endpoint_id}")
    return _serialize_endpoint(row, secret_store)


@router.post("/endpoints", status_code=201)
def create_endpoint(payload: EndpointCreateRequest, request: Request) -> dict[str, Any]:
    db = request.app.state.database
    secret_store = get_secret_store(request)
    endpoint_id = f"ep_{uuid.uuid4().hex[:12]}"
    now = utc_now()
    parser_profile = payload.parser_profile or _default_parser_for_mode(payload.mode)

    with _get_endpoint_mutation_lock(request):
        if payload.api_key is not None:
            secret_store.validate_store()
        try:
            with db.write_tx() as conn:
                conn.execute(
                    """
                    INSERT INTO endpoints (
                        endpoint_id, name, base_url, model, mode, parser_profile,
                        max_concurrency, timeout_sec, max_image_edge, config_version,
                        enabled, archived, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, 0, ?, ?)
                    """,
                    (
                        endpoint_id,
                        payload.name,
                        payload.base_url,
                        payload.model,
                        payload.mode,
                        parser_profile,
                        payload.max_concurrency,
                        payload.timeout_sec,
                        payload.max_image_edge,
                        1 if payload.enabled else 0,
                        now,
                        now,
                    ),
                )
                created_row = _fetch_endpoint_row(conn, endpoint_id)
        except sqlite3.IntegrityError as exc:
            raise HTTPException(
                status_code=409, detail=f"模型节点名称已存在: {payload.name}"
            ) from exc

        if payload.api_key is not None:
            try:
                secret_store.set_api_key(endpoint_id, payload.api_key, payload.base_url, 1)
            except BaseException:
                # Roll back DB insert so we never leave an endpoint without its requested key.
                try:
                    with db.write_tx() as conn:
                        conn.execute(
                            "DELETE FROM endpoints WHERE endpoint_id = ?", (endpoint_id,)
                        )
                except Exception:
                    pass
                raise

        assert created_row is not None
        return _serialize_endpoint(created_row, secret_store)


def _sync_limiter_limit(
    request: Request,
    endpoint_id: str,
    max_concurrency: int,
    *,
    version: int | None = None,
) -> None:
    limiter_pool = getattr(request.app.state, "limiter_pool", None)
    set_limit = getattr(limiter_pool, "set_limit", None)
    if not callable(set_limit):
        return
    if version is not None:
        try:
            params = inspect.signature(set_limit).parameters
            accepts_version = "version" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
        except (TypeError, ValueError):
            accepts_version = False
        if accepts_version:
            set_limit(endpoint_id, max_concurrency, version=version)
            return
    set_limit(endpoint_id, max_concurrency)


def _check_expected_fields_match(
    row: sqlite3.Row | dict[str, Any],
    expected_fields: dict[str, Any] | None,
) -> None:
    if not expected_fields:
        return
    mismatched: list[str] = []
    for key, expected_val in expected_fields.items():
        if key == "name":
            actual_val: Any = str(row["name"])
        elif key == "enabled":
            actual_val = bool(row["enabled"])
        else:
            continue
        if actual_val != expected_val:
            mismatched.append(key)
    if mismatched:
        fields_text = ", ".join(mismatched)
        raise HTTPException(
            status_code=409,
            detail=(
                f"模型节点字段（{fields_text}）已被其他操作修改，"
                "请刷新核对后再保存以免覆盖他人修改"
            ),
        )


def _compensate_deleted_secret(
    db: Any,
    secret_store: SecretStore,
    *,
    endpoint_id: str,
    old_url: str,
    old_ver: int,
    saved_old_key: str,
) -> bool:
    """Restore saved_old_key ONLY when DB is confirmed unchanged at (old_url, old_ver).

    Returns True when the credential remains cleared and recovery failed; returns False when
    the old credential was restored cleanly or DB already advanced past (old_url, old_ver).
    """
    try:
        with db.read_snapshot() as check_conn:
            current_row = _fetch_endpoint_row(check_conn, endpoint_id)
    except sqlite3.Error:
        return True

    if current_row is None:
        return False

    current_url = _canonical_stored_url(str(current_row["base_url"]))
    current_ver = int(current_row["config_version"])
    if current_url != old_url or current_ver != old_ver:
        return False

    try:
        secret_store.set_api_key(endpoint_id, saved_old_key, old_url, old_ver)
    except Exception:
        return True
    return False


@router.put("/endpoints/{endpoint_id}")
def update_endpoint(
    endpoint_id: str,
    payload: EndpointUpdateRequest,
    request: Request,
) -> Any:
    """Update endpoint using the crash-safe 3-step bound-secret sequence."""
    db = request.app.state.database
    secret_store = get_secret_store(request)

    with _get_endpoint_mutation_lock(request):
        with db.read_snapshot() as conn:
            existing_row = _fetch_endpoint_row(conn, endpoint_id)
            if existing_row is None:
                raise HTTPException(status_code=404, detail=f"模型节点不存在: {endpoint_id}")
            existing = dict(existing_row)
            if (
                payload.expected_config_version is not None
                and int(existing["config_version"]) != payload.expected_config_version
            ):
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"模型节点配置版本已变更为 v{existing['config_version']}，"
                        "请刷新后再保存以免覆盖他人修改或误清密钥"
                    ),
                )
            _check_expected_fields_match(existing, payload.expected_fields)

            new_name = payload.name if payload.name is not None else str(existing["name"])
            new_url = (
                payload.base_url
                if payload.base_url is not None
                else _canonical_stored_url(str(existing["base_url"]))
            )
            new_model = payload.model if payload.model is not None else str(existing["model"])
            new_mode = payload.mode if payload.mode is not None else str(existing["mode"])
            new_parser = (
                payload.parser_profile
                if payload.parser_profile is not None
                else str(existing["parser_profile"])
            )
            new_conc = (
                payload.max_concurrency
                if payload.max_concurrency is not None
                else int(existing["max_concurrency"])
            )
            new_timeout = (
                payload.timeout_sec
                if payload.timeout_sec is not None
                else int(existing["timeout_sec"])
            )
            new_edge = (
                payload.max_image_edge
                if payload.max_image_edge is not None
                else int(existing["max_image_edge"])
            )
            new_enabled = (
                payload.enabled if payload.enabled is not None else bool(existing["enabled"])
            )

            if bool(existing["archived"]) and new_enabled:
                raise HTTPException(status_code=400, detail="已归档退役的模型节点不可重新启用")

            try:
                _validate_mode_parser_pair(new_mode, new_parser)
            except ValueError as exc:
                return JSONResponse(
                    {
                        "error_code": "VALIDATION_ERROR",
                        "message": str(exc),
                        "detail": [
                            {
                                "loc": ["body", "parser_profile"],
                                "msg": str(exc),
                                "type": "value_error",
                            }
                        ],
                    },
                    status_code=422,
                )

            if new_name != str(existing["name"]):
                dup = conn.execute(
                    "SELECT 1 FROM endpoints WHERE name = ? AND endpoint_id != ?",
                    (new_name, endpoint_id),
                ).fetchone()
                if dup is not None:
                    raise HTTPException(status_code=409, detail=f"模型节点名称已存在: {new_name}")

        old_name = str(existing["name"])
        old_url = _canonical_stored_url(str(existing["base_url"]))
        old_model = str(existing["model"])
        old_mode = str(existing["mode"])
        old_parser = str(existing["parser_profile"])
        old_conc = int(existing["max_concurrency"])
        old_timeout = int(existing["timeout_sec"])
        old_edge = int(existing["max_image_edge"])
        old_enabled = bool(existing["enabled"])
        old_ver = int(existing["config_version"])

        url_changed = new_url != old_url
        semantic_changed = (
            url_changed
            or new_model != old_model
            or new_mode != old_mode
            or new_parser != old_parser
            or new_conc != old_conc
            or new_timeout != old_timeout
            or new_edge != old_edge
            or payload.api_key is not None
            or payload.clear_api_key
        )
        metadata_changed = (new_name != old_name) or (new_enabled != old_enabled)

        if not semantic_changed and not metadata_changed:
            return _serialize_endpoint(existing, secret_store)

        if not semantic_changed:
            now = utc_now()
            try:
                with db.write_tx() as conn:
                    current_row = _fetch_endpoint_row(conn, endpoint_id)
                    if current_row is None:
                        raise HTTPException(
                            status_code=404, detail=f"模型节点不存在: {endpoint_id}"
                        )
                    if int(current_row["config_version"]) != old_ver:
                        raise HTTPException(
                            status_code=409, detail="模型节点已被并发更新，请刷新后重试"
                        )
                    _check_expected_fields_match(current_row, payload.expected_fields)
                    eff_name = (
                        payload.name if payload.name is not None else str(current_row["name"])
                    )
                    eff_enabled = (
                        payload.enabled
                        if payload.enabled is not None
                        else bool(current_row["enabled"])
                    )
                    if bool(current_row["archived"]) and eff_enabled:
                        raise HTTPException(
                            status_code=400, detail="已归档退役的模型节点不可重新启用"
                        )
                    updated_count = conn.execute(
                        """
                        UPDATE endpoints
                        SET name = ?,
                            enabled = ?,
                            updated_at = ?
                        WHERE endpoint_id = ? AND config_version = ?
                        """,
                        (
                            eff_name,
                            1 if eff_enabled else 0,
                            now,
                            endpoint_id,
                            old_ver,
                        ),
                    ).rowcount
                    if updated_count != 1:
                        raise HTTPException(
                            status_code=409, detail="模型节点已被并发更新，请刷新后重试"
                        )
                    updated_row = _fetch_endpoint_row(conn, endpoint_id)
            except sqlite3.IntegrityError as exc:
                raise HTTPException(
                    status_code=409, detail=f"模型节点名称已存在: {new_name}"
                ) from exc

            assert updated_row is not None
            return _serialize_endpoint(updated_row, secret_store)

        # Pre-validate secret store integrity and preserved secret binding BEFORE mutating DB
        # config_version so any corrupt/symlinked store or binding mismatch fails closed with 409.
        had_key = False
        if not url_changed and payload.api_key is None and not payload.clear_api_key:
            try:
                preserved_key = secret_store.get_bound_api_key(endpoint_id, old_url, old_ver)
            except SecretBindingError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            had_key = preserved_key is not None
        else:
            if payload.api_key is not None:
                secret_store.validate_store()
            had_key = secret_store.has_api_key(endpoint_id)

        saved_old_key: str | None = None
        if (url_changed or payload.clear_api_key) and had_key:
            try:
                saved_old_key = secret_store.get_bound_api_key(endpoint_id, old_url, old_ver)
            except SecretBindingError:
                saved_old_key = None

        # Step 1: If base_url changed or clear_api_key is requested, delete old secret + fsync FIRST
        # so any crash before or after DB commit can NEVER send the old key to the new base_url.
        deleted_old_secret = False
        if url_changed or payload.clear_api_key:
            deleted_old_secret = secret_store.delete_api_key(endpoint_id)

        # Step 2: Atomically update endpoints table and increment config_version inside write_tx().
        now = utc_now()
        try:
            with db.write_tx() as conn:
                if payload.expected_fields:
                    current_row = _fetch_endpoint_row(conn, endpoint_id)
                    if current_row is None:
                        raise HTTPException(
                            status_code=404, detail=f"模型节点不存在: {endpoint_id}"
                        )
                    if int(current_row["config_version"]) != old_ver:
                        raise HTTPException(
                            status_code=409, detail="模型节点已被并发更新，请刷新后重试"
                        )
                    _check_expected_fields_match(current_row, payload.expected_fields)
                updated_count = conn.execute(
                    """
                    UPDATE endpoints
                    SET name = ?,
                        base_url = ?,
                        model = ?,
                        mode = ?,
                        parser_profile = ?,
                        max_concurrency = ?,
                        timeout_sec = ?,
                        max_image_edge = ?,
                        config_version = config_version + 1,
                        enabled = ?,
                        updated_at = ?
                    WHERE endpoint_id = ? AND config_version = ?
                    """,
                    (
                        new_name,
                        new_url,
                        new_model,
                        new_mode,
                        new_parser,
                        new_conc,
                        new_timeout,
                        new_edge,
                        1 if new_enabled else 0,
                        now,
                        endpoint_id,
                        old_ver,
                    ),
                ).rowcount
                if updated_count != 1:
                    raise HTTPException(
                        status_code=409, detail="模型节点已被并发更新，请刷新后重试"
                    )
                updated_row = _fetch_endpoint_row(conn, endpoint_id)
        except (sqlite3.Error, HTTPException) as exc:
            restore_failed = False
            if deleted_old_secret and saved_old_key is not None:
                restore_failed = _compensate_deleted_secret(
                    db,
                    secret_store,
                    endpoint_id=endpoint_id,
                    old_url=old_url,
                    old_ver=old_ver,
                    saved_old_key=saved_old_key,
                )
            if isinstance(exc, sqlite3.IntegrityError):
                detail = f"模型节点名称已存在: {new_name}"
                if restore_failed:
                    detail = f"{detail}；原凭据已清除且恢复失败，请重新配置 API Key"
                raise HTTPException(status_code=409, detail=detail) from exc
            if isinstance(exc, HTTPException):
                if restore_failed and isinstance(exc.detail, str):
                    raise HTTPException(
                        status_code=exc.status_code,
                        detail=f"{exc.detail}；原凭据已清除且恢复失败，请重新配置 API Key",
                        headers=exc.headers,
                    ) from exc
                raise
            if is_disk_full(exc):
                if restore_failed:
                    mark_enospc(request.app.state, request.app.state.config.data_dir)
                    return JSONResponse(
                        {
                            "error_code": "ENOSPC",
                            "message": "磁盘已满；原凭据已清除且恢复失败，请重新配置 API Key",
                            "detail": None,
                        },
                        status_code=507,
                    )
                raise
            if restore_failed:
                raise HTTPException(
                    status_code=500,
                    detail="更新模型节点失败；原凭据已清除且恢复失败，请重新配置 API Key",
                ) from exc
            raise

        assert updated_row is not None
        new_ver = int(updated_row["config_version"])
        _sync_limiter_limit(request, endpoint_id, new_conc, version=new_ver)

        # Step 3: Bind new secret or rebind preserved secret (only when base_url is unchanged).
        if payload.api_key is not None:
            try:
                secret_store.set_api_key(endpoint_id, payload.api_key, new_url, new_ver)
            except (OSError, SecretBindingError) as exc:
                _sync_limiter_limit(request, endpoint_id, new_conc, version=new_ver)
                if isinstance(exc, OSError) and is_disk_full(exc):
                    mark_enospc(request.app.state, request.app.state.config.data_dir)
                    return JSONResponse(
                        {
                            "error_code": "ENOSPC",
                            "message": (
                                f"磁盘已满，凭据写入失败；节点配置已保存为 v{new_ver}，"
                                "请释放空间后重新配置 API Key"
                            ),
                            "detail": {
                                "endpoint_id": endpoint_id,
                                "config_version": new_ver,
                                "config_saved": True,
                                "secret_bound": False,
                            },
                        },
                        status_code=507,
                    )
                logger.error(
                    "Failed to write API key for endpoint %s at v%s",
                    endpoint_id,
                    new_ver,
                    exc_info=exc,
                )
                return JSONResponse(
                    {
                        "error_code": "INTERNAL_SERVER_ERROR",
                        "message": (
                            f"凭据写入失败；节点配置已保存为 v{new_ver}，请重新配置 API Key"
                        ),
                        "detail": {
                            "endpoint_id": endpoint_id,
                            "config_version": new_ver,
                            "config_saved": True,
                            "secret_bound": False,
                        },
                    },
                    status_code=500,
                )
        elif not url_changed and not payload.clear_api_key and had_key:
            try:
                secret_store.rebind_api_key_version(
                    endpoint_id,
                    new_url,
                    expected_old_version=old_ver,
                    new_config_version=new_ver,
                )
            except SecretBindingError as exc:
                _sync_limiter_limit(request, endpoint_id, new_conc, version=new_ver)
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"节点配置已保存为 v{new_ver}，但凭据重绑定失败（{exc}），"
                        "请重新配置 API Key"
                    ),
                ) from exc
            except OSError as exc:
                still_bound_to_old = False
                try:
                    still_bound_to_old = (
                        secret_store.get_bound_api_key(endpoint_id, old_url, old_ver) is not None
                    )
                except (SecretBindingError, OSError):
                    still_bound_to_old = False

                rolled_back = False
                if still_bound_to_old:
                    try:
                        with db.write_tx() as conn:
                            rb_count = conn.execute(
                                """
                                UPDATE endpoints
                                SET name = ?,
                                    base_url = ?,
                                    model = ?,
                                    mode = ?,
                                    parser_profile = ?,
                                    max_concurrency = ?,
                                    timeout_sec = ?,
                                    max_image_edge = ?,
                                    config_version = ?,
                                    enabled = ?,
                                    updated_at = ?
                                WHERE endpoint_id = ? AND config_version = ?
                                """,
                                (
                                    old_name,
                                    str(existing["base_url"]),
                                    old_model,
                                    old_mode,
                                    old_parser,
                                    old_conc,
                                    old_timeout,
                                    old_edge,
                                    old_ver,
                                    1 if old_enabled else 0,
                                    str(existing["updated_at"]),
                                    endpoint_id,
                                    new_ver,
                                ),
                            ).rowcount
                            rolled_back = rb_count == 1
                    except (sqlite3.Error, OSError):
                        rolled_back = False

                if rolled_back:
                    _sync_limiter_limit(request, endpoint_id, old_conc)
                    if is_disk_full(exc):
                        mark_enospc(request.app.state, request.app.state.config.data_dir)
                        return JSONResponse(
                            {
                                "error_code": "ENOSPC",
                                "message": (
                                    "磁盘已满，凭据重绑定失败；节点配置已回滚至 "
                                    f"v{old_ver}，原凭据保持有效"
                                ),
                                "detail": {
                                    "endpoint_id": endpoint_id,
                                    "config_version": old_ver,
                                    "rolled_back": True,
                                },
                            },
                            status_code=507,
                        )
                    logger.error(
                        "Failed to rebind API key for endpoint %s; rolled back DB to v%s",
                        endpoint_id,
                        old_ver,
                        exc_info=exc,
                    )
                    return JSONResponse(
                        {
                            "error_code": "INTERNAL_SERVER_ERROR",
                            "message": (
                                "凭据重绑定写入失败；节点配置已回滚至 "
                                f"v{old_ver}，原凭据保持有效"
                            ),
                            "detail": {
                                "endpoint_id": endpoint_id,
                                "config_version": old_ver,
                                "rolled_back": True,
                            },
                        },
                        status_code=500,
                    )

                _sync_limiter_limit(request, endpoint_id, new_conc, version=new_ver)
                if is_disk_full(exc):
                    mark_enospc(request.app.state, request.app.state.config.data_dir)
                    return JSONResponse(
                        {
                            "error_code": "ENOSPC",
                            "message": (
                                "磁盘已满，凭据重绑定失败且未能回滚；节点配置已保存为 "
                                f"v{new_ver}，请释放空间后重新配置 API Key"
                            ),
                            "detail": {
                                "endpoint_id": endpoint_id,
                                "config_version": new_ver,
                                "config_saved": True,
                                "secret_bound": False,
                                "rolled_back": False,
                            },
                        },
                        status_code=507,
                    )
                logger.error(
                    "Failed to rebind API key for endpoint %s at v%s and rollback did not complete",
                    endpoint_id,
                    new_ver,
                    exc_info=exc,
                )
                return JSONResponse(
                    {
                        "error_code": "INTERNAL_SERVER_ERROR",
                        "message": (
                            "凭据重绑定失败且未能回滚；节点配置已保存为 "
                            f"v{new_ver}，请重新配置 API Key"
                        ),
                        "detail": {
                            "endpoint_id": endpoint_id,
                            "config_version": new_ver,
                            "config_saved": True,
                            "secret_bound": False,
                            "rolled_back": False,
                        },
                    },
                    status_code=500,
                )

        updated = _serialize_endpoint(updated_row, secret_store)
        _sync_limiter_limit(request, endpoint_id, updated["max_concurrency"], version=new_ver)
        return updated


@router.post("/endpoints/{endpoint_id}/archive")
def archive_endpoint(endpoint_id: str, request: Request) -> dict[str, Any]:
    """Soft-retire an endpoint (archived = 1, enabled = 0) while preserving historical lineage."""
    db = request.app.state.database
    secret_store = get_secret_store(request)
    now = utc_now()

    with _get_endpoint_mutation_lock(request):
        with db.write_tx() as conn:
            row = _fetch_endpoint_row(conn, endpoint_id)
            if row is None:
                raise HTTPException(status_code=404, detail=f"模型节点不存在: {endpoint_id}")
            conn.execute(
                """
                UPDATE endpoints
                SET archived = 1, enabled = 0, updated_at = ?
                WHERE endpoint_id = ?
                """,
                (now, endpoint_id),
            )
            updated = _fetch_endpoint_row(conn, endpoint_id)

        assert updated is not None
        return _serialize_endpoint(updated, secret_store)


@router.delete("/endpoints/{endpoint_id}", status_code=204)
def delete_endpoint(endpoint_id: str, request: Request) -> Response:
    """Hard-delete an unreferenced endpoint; return 409 guiding archive if referenced anywhere."""
    db = request.app.state.database
    secret_store = get_secret_store(request)

    with _get_endpoint_mutation_lock(request):
        if secret_store.path.is_symlink() or secret_store.path.exists():
            secret_store.validate_store()
        try:
            with db.write_tx() as conn:
                row = _fetch_endpoint_row(conn, endpoint_id)
                if row is None:
                    raise HTTPException(status_code=404, detail=f"模型节点不存在: {endpoint_id}")
                refs = _find_endpoint_references(conn, endpoint_id)
                if any(count > 0 for count in refs.values()):
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "该模型节点已被历史任务或推理记录引用（"
                            f"tasks={refs['tasks']}, frame_batches={refs['frame_batches']}, "
                            f"detections={refs['detections']}），禁止物理删除，"
                            "请改用“归档退役”（archive）保留溯源"
                        ),
                    )
                conn.execute("DELETE FROM endpoints WHERE endpoint_id = ?", (endpoint_id,))
        except sqlite3.IntegrityError as exc:
            raise HTTPException(
                status_code=409,
                detail="该模型节点存在数据库外键引用，禁止物理删除，请改用“归档退役”（archive）保留溯源",
            ) from exc

        secret_store.delete_api_key(endpoint_id)
        return Response(status_code=204)


@asynccontextmanager
async def _optional_limiter_slot(
    limiter_pool: Any,
    endpoint_id: str,
    max_concurrency: int,
):
    if limiter_pool is None:
        yield
        return
    async with limiter_pool.acquire(endpoint_id, max_concurrency, "CONNECTIVITY_TEST"):
        yield


def _classify_request_error(exc: httpx.RequestError, timeout_sec: float) -> tuple[str, str]:
    if isinstance(exc, httpx.TimeoutException):
        return (
            "TIMEOUT",
            f"连接或响应超时（>{timeout_sec:g} 秒），请检查模型服务负载与网络延迟",
        )

    chain_text_parts: list[str] = []
    cur: BaseException | None = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, ConnectionRefusedError) or (
            isinstance(cur, OSError) and cur.errno == errno.ECONNREFUSED
        ):
            return (
                "CONNECTION_REFUSED",
                "连接被拒绝：请确认模型服务已启动且监听地址与端口正确",
            )
        if isinstance(cur, socket.gaierror):
            return (
                "DNS_ERROR",
                "域名解析失败或网络不可达：请检查 base_url 主机名与 DNS 配置",
            )
        chain_text_parts.append(str(cur).lower())
        cur = cur.__cause__ or cur.__context__

    combined = " ".join(chain_text_parts)
    if any(
        token in combined
        for token in ("connection refused", "actively refused", "econnrefused")
    ):
        return (
            "CONNECTION_REFUSED",
            "连接被拒绝：请确认模型服务已启动且监听地址与端口正确",
        )
    if any(
        token in combined
        for token in (
            "name or service not known",
            "nodename nor servname",
            "temporary failure in name resolution",
            "getaddrinfo",
            "dns",
            "no address associated",
        )
    ):
        return (
            "DNS_ERROR",
            "域名解析失败或网络不可达：请检查 base_url 主机名与 DNS 配置",
        )
    return (
        "NETWORK_ERROR",
        f"网络连接失败（{type(exc).__name__}）：请检查地址可达性与防火墙策略",
    )


def _classify_http_failure(
    status_code: int, *, model: str, fallback: bool = False
) -> tuple[str, str]:
    if status_code in (401, 403):
        return (
            "AUTH_FAILED",
            f"鉴权失败（HTTP {status_code}）：API Key 无效、已过期或无访问权限",
        )
    if status_code == 404:
        detail = (
            f"模型不存在或接口路径错误（HTTP 404）：未找到模型 '{model}'"
            if fallback
            else f"接口路径或模型不存在（HTTP 404）：请检查 base_url 与模型名 '{model}'"
        )
        return ("MODEL_NOT_FOUND", detail)
    if status_code == 429:
        return (
            "RATE_LIMITED",
            "节点触发限流（HTTP 429）：请求过于频繁，请稍后重试或调低并发上限",
        )
    return (
        "HTTP_ERROR",
        f"模型节点返回异常 HTTP 状态码（HTTP {status_code}）",
    )


async def _probe_chat_completions(
    client: httpx.AsyncClient,
    *,
    base_url: str,
    model: str,
    headers: dict[str, str],
    timeout_sec: float,
) -> tuple[bool, str | None, int | None, str]:
    url = f"{base_url}/chat/completions"
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 1,
        "temperature": 0,
        "stream": False,
    }
    try:
        resp = await client.post(url, json=payload, headers=headers, timeout=timeout_sec)
    except (httpx.InvalidURL, UnicodeEncodeError):
        return False, "INVALID_URL", None, "base_url 地址格式非法，请检查配置"
    except httpx.RequestError as exc:
        code, msg = _classify_request_error(exc, timeout_sec)
        return False, code, None, msg

    if resp.status_code != 200:
        code, msg = _classify_http_failure(resp.status_code, model=model, fallback=True)
        return False, code, resp.status_code, msg

    try:
        body = resp.json()
    except ValueError:
        return (
            False,
            "INVALID_RESPONSE",
            200,
            "chat/completions 返回非 JSON 响应（HTTP 200），请检查 base_url",
        )
    choices = body.get("choices") if isinstance(body, dict) else None
    if not isinstance(choices, list) or not choices:
        return (
            False,
            "INVALID_RESPONSE",
            200,
            "chat/completions 响应缺少 choices 字段（HTTP 200）",
        )
    return True, None, 200, f"连通成功：模型 '{model}' 可正常响应 chat/completions"


@router.post("/endpoints/{endpoint_id}/test")
async def test_endpoint_connectivity(endpoint_id: str, request: Request) -> dict[str, Any]:
    """Run a lightweight OpenAI connectivity probe sharing the endpoint concurrency limiter."""
    db = request.app.state.database
    secret_store = get_secret_store(request)

    with db.read_snapshot() as conn:
        row = _fetch_endpoint_row(conn, endpoint_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"模型节点不存在: {endpoint_id}")

    endpoint = dict(row)
    base_url = _canonical_stored_url(str(endpoint["base_url"]))
    model = str(endpoint["model"])
    config_version = int(endpoint["config_version"])
    max_concurrency = int(endpoint["max_concurrency"])
    timeout_sec = float(endpoint["timeout_sec"])

    # Fail-closed bound secret check BEFORE acquiring network resources or sending any request.
    try:
        api_key = secret_store.get_bound_api_key(endpoint_id, base_url, config_version)
    except SecretBindingError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    headers: dict[str, str] = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    limiter_pool = getattr(request.app.state, "limiter_pool", None)
    custom_client = getattr(request.app.state, "endpoint_test_client", None)
    custom_transport = getattr(request.app.state, "endpoint_test_transport", None)

    start = time.monotonic()
    ok = False
    error_code: str | None = None
    http_status: int | None = None
    message = ""
    probe_method = "GET /models"
    available_models: list[str] | None = None

    async with _optional_limiter_slot(limiter_pool, endpoint_id, max_concurrency):
        owns_client = custom_client is None
        client = custom_client or httpx.AsyncClient(
            transport=custom_transport,
            trust_env=False,
        )
        try:
            try:
                resp = await client.get(
                    f"{base_url}/models",
                    headers=headers,
                    timeout=timeout_sec,
                )
            except (httpx.InvalidURL, UnicodeEncodeError):
                error_code = "INVALID_URL"
                message = "base_url 地址格式非法，请检查配置"
            except httpx.RequestError as exc:
                error_code, message = _classify_request_error(exc, timeout_sec)
            else:
                if resp.status_code == 200:
                    try:
                        data = resp.json()
                    except ValueError:
                        error_code = "INVALID_RESPONSE"
                        http_status = 200
                        message = (
                            "节点 /models 返回非 JSON 格式（HTTP 200），"
                            "请检查 base_url 是否指向 /v1"
                        )
                    else:
                        items = data.get("data") if isinstance(data, dict) else None
                        if not isinstance(items, list):
                            error_code = "INVALID_RESPONSE"
                            http_status = 200
                            message = "节点 /models 响应缺少 data 列表（HTTP 200），请检查 base_url"
                        else:
                            model_ids = [
                                item["id"]
                                for item in items
                                if isinstance(item, dict) and isinstance(item.get("id"), str)
                            ]
                            available_models = model_ids[:20]
                            if model in model_ids:
                                ok = True
                                http_status = 200
                                message = f"连通成功：已确认模型 '{model}' 在线可用"
                            else:
                                error_code = "MODEL_NOT_FOUND"
                                http_status = 404
                                sample = (
                                    f"（可用模型: {', '.join(model_ids[:5])}）"
                                    if model_ids
                                    else "（节点未返回任何模型）"
                                )
                                message = f"模型不存在（HTTP 404）：未找到模型 '{model}'{sample}"
                elif resp.status_code in (404, 405):
                    probe_method = "POST /chat/completions"
                    ok, error_code, http_status, message = await _probe_chat_completions(
                        client,
                        base_url=base_url,
                        model=model,
                        headers=headers,
                        timeout_sec=timeout_sec,
                    )
                else:
                    http_status = resp.status_code
                    error_code, message = _classify_http_failure(
                        resp.status_code, model=model, fallback=False
                    )
        finally:
            if owns_client:
                await client.aclose()

    latency_ms = max(0, round((time.monotonic() - start) * 1000))
    return {
        "endpoint_id": endpoint_id,
        "ok": ok,
        "error_code": error_code,
        "http_status": http_status,
        "message": message,
        "latency_ms": latency_ms,
        "model": model,
        "base_url": base_url,
        "config_version": config_version,
        "probe_method": probe_method,
        "available_models": available_models,
    }
