"""Target library CRUD, grouping, archiving, and UTF-8 CSV/TXT bulk import/export routes."""

from __future__ import annotations

import csv
import io
import json
import sqlite3
import uuid
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field, field_validator
from starlette.datastructures import UploadFile

from frame_labeler.config import utc_now

router = APIRouter(prefix="/api", tags=["targets"])

DEFAULT_GROUP_NAME = "默认分组"
MAX_NAME_LENGTH = 200
MAX_GROUP_NAME_LENGTH = 100
MAX_DESCRIPTION_LENGTH = 1000
MAX_IMPORT_BYTES = 10 * 1024 * 1024  # 10 MB safety cap for CSV/TXT uploads

VALID_CONFLICT_STRATEGIES = frozenset({"skip", "update", "error"})
VALID_IMPORT_FORMATS = frozenset({"auto", "csv", "txt"})
RESERVED_TARGET_NAMES: frozenset[str] = frozenset(
    {"file_name", "split", "video_id", "partial_coverage"}
)

_HEADER_ALIASES: dict[str, str] = {
    "target_id": "target_id",
    "id": "target_id",
    "name": "name",
    "target_name": "name",
    "名称": "name",
    "目标名称": "name",
    "group_name": "group_name",
    "group": "group_name",
    "分组": "group_name",
    "业务分组": "group_name",
    "description": "description",
    "desc": "description",
    "描述": "description",
    "外观描述": "description",
    "archived": "archived",
    "归档": "archived",
}


def _has_forbidden_single_line_chars(value: str) -> bool:
    return any(ch in value for ch in ("\x00", "\r", "\n"))


def _normalize_name(value: str) -> str:
    if _has_forbidden_single_line_chars(value):
        raise ValueError("目标名称不能包含换行符或空字符")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("目标名称不能为空")
    if len(cleaned) > MAX_NAME_LENGTH:
        raise ValueError(f"目标名称长度不能超过 {MAX_NAME_LENGTH} 个字符")
    if cleaned in RESERVED_TARGET_NAMES:
        raise ValueError(f"目标名称不能使用导出保留列名: {cleaned}")
    return cleaned


def _normalize_group_name(value: str | None) -> str:
    if value is None:
        return DEFAULT_GROUP_NAME
    if _has_forbidden_single_line_chars(value):
        raise ValueError("分组名称不能包含换行符或空字符")
    cleaned = value.strip()
    if not cleaned:
        return DEFAULT_GROUP_NAME
    if len(cleaned) > MAX_GROUP_NAME_LENGTH:
        raise ValueError(f"分组名称长度不能超过 {MAX_GROUP_NAME_LENGTH} 个字符")
    return cleaned


def _normalize_description(value: str | None) -> str:
    if value is None:
        return ""
    if "\x00" in value:
        raise ValueError("目标描述不能包含空字符")
    cleaned = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(cleaned) > MAX_DESCRIPTION_LENGTH:
        raise ValueError(f"目标描述长度不能超过 {MAX_DESCRIPTION_LENGTH} 个字符")
    return cleaned


class TargetCreateRequest(BaseModel):
    name: str = Field(min_length=1)
    group_name: str | None = DEFAULT_GROUP_NAME
    description: str | None = ""

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        return _normalize_name(value)

    @field_validator("group_name")
    @classmethod
    def validate_group_name(cls, value: str | None) -> str:
        return _normalize_group_name(value)

    @field_validator("description")
    @classmethod
    def validate_description(cls, value: str | None) -> str:
        return _normalize_description(value)


class TargetUpdateRequest(BaseModel):
    name: str | None = None
    group_name: str | None = None
    description: str | None = None
    archived: bool | None = None

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _normalize_name(value)

    @field_validator("group_name")
    @classmethod
    def validate_group_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _normalize_group_name(value)

    @field_validator("description")
    @classmethod
    def validate_description(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _normalize_description(value)


@dataclass(frozen=True)
class _ParsedImportRow:
    row: int
    name: str
    group_name: str
    description: str


def _new_target_id() -> str:
    return f"t_{uuid.uuid4().hex[:12]}"


def _serialize_target(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "target_id": str(row["target_id"]),
        "name": str(row["name"]),
        "group_name": str(row["group_name"]),
        "description": str(row["description"]),
        "archived": bool(row["archived"]),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
    }


def _parse_bool_flag(value: Any, *, field_name: str, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("", "false", "0", "no", "off"):
            return False if lowered else default
        if lowered in ("true", "1", "yes", "on"):
            return True
    raise HTTPException(status_code=400, detail=f"无效的布尔参数 {field_name}: {value!r}")


def _resolve_conflict_strategy(
    mode_value: Any,
    strategy_value: Any,
) -> str:
    mode_clean = str(mode_value).strip().lower() if mode_value is not None else ""
    strat_clean = str(strategy_value).strip().lower() if strategy_value is not None else ""
    if mode_clean and strat_clean and mode_clean != strat_clean:
        raise HTTPException(
            status_code=400,
            detail=f"参数 mode ({mode_clean}) 与 conflict_strategy ({strat_clean}) 冲突",
        )
    chosen = strat_clean or mode_clean or "skip"
    if chosen not in VALID_CONFLICT_STRATEGIES:
        raise HTTPException(
            status_code=400,
            detail=f"不支持的冲突处理模式: {chosen}（仅支持 skip / update / error）",
        )
    return chosen


def _resolve_import_format(format_value: Any, filename: str | None = None) -> str:
    chosen = str(format_value).strip().lower() if format_value is not None else "auto"
    if not chosen:
        chosen = "auto"
    if chosen not in VALID_IMPORT_FORMATS:
        raise HTTPException(
            status_code=400,
            detail=f"不支持的导入格式: {chosen}（仅支持 auto / csv / txt）",
        )
    if chosen == "auto" and filename:
        lowered = filename.lower()
        if lowered.endswith(".csv"):
            return "csv"
        if lowered.endswith(".txt"):
            return "txt"
    return chosen


def _decode_utf8_bytes(raw_bytes: bytes) -> str:
    if len(raw_bytes) > MAX_IMPORT_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"导入文件超过大小上限（最大 {MAX_IMPORT_BYTES // (1024 * 1024)} MB）",
        )
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HTTPException(
            status_code=400,
            detail="文件编码无效，仅支持 UTF-8 编码的 CSV / TXT 文件",
        ) from exc
    if text.startswith("\ufeff"):
        text = text[1:]
    return text


def _detect_csv_header(cells: list[str]) -> dict[str, int] | None:
    if not cells:
        return None
    normalized = [cell.strip().lstrip("\ufeff").lower() for cell in cells]
    while normalized and normalized[-1] == "":
        normalized.pop()
    if not normalized:
        return None

    mapping: dict[str, int] = {}
    for index, token in enumerate(normalized):
        canonical = _HEADER_ALIASES.get(token)
        if canonical is None:
            return None
        if canonical in mapping:
            return None
        mapping[canonical] = index

    if "name" not in mapping:
        return None
    return mapping


def _detect_auto_format(text: str) -> str:
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        return "csv"

    first_line = lines[0]
    if not first_line.lstrip().startswith("#") and "\t" not in first_line:
        try:
            first_cells = next(csv.reader([first_line]), [])
        except csv.Error:
            first_cells = []
        if _detect_csv_header(first_cells) is not None:
            return "csv"

    in_quotes = False
    has_unquoted_comment = False
    has_unquoted_tab = False
    has_unquoted_comma = False

    for line in text.splitlines():
        if not in_quotes:
            stripped = line.lstrip()
            if not stripped:
                continue
            if stripped.startswith("#"):
                has_unquoted_comment = True
                continue

        at_field_start = not in_quotes
        idx = 0
        length = len(line)
        while idx < length:
            ch = line[idx]
            if in_quotes:
                if ch == '"':
                    if idx + 1 < length and line[idx + 1] == '"':
                        idx += 2
                        continue
                    in_quotes = False
                idx += 1
            else:
                if ch == '"' and at_field_start:
                    in_quotes = True
                    at_field_start = False
                elif ch == ",":
                    has_unquoted_comma = True
                    at_field_start = True
                elif ch == "\t":
                    has_unquoted_tab = True
                    at_field_start = False
                else:
                    at_field_start = False
                idx += 1

    if in_quotes:
        if any(line.lstrip().startswith("#") or "\t" in line for line in lines):
            return "txt"
        if any("," in line for line in lines):
            return "csv"
        return "txt"

    if has_unquoted_comment or has_unquoted_tab:
        return "txt"
    if has_unquoted_comma:
        return "csv"
    return "txt"


def _validate_parsed_fields(
    row_num: int,
    raw_name: str,
    raw_group: str | None,
    raw_desc: str | None,
    raw_line: str,
) -> tuple[_ParsedImportRow | None, dict[str, Any] | None]:
    if _has_forbidden_single_line_chars(raw_name):
        return None, {"row": row_num, "raw": raw_line, "reason": "INVALID_NAME_CHARACTERS"}
    name = raw_name.strip()
    if not name:
        return None, {"row": row_num, "raw": raw_line, "reason": "EMPTY_NAME"}
    if len(name) > MAX_NAME_LENGTH:
        return None, {"row": row_num, "raw": raw_line, "reason": "NAME_TOO_LONG"}
    if name in RESERVED_TARGET_NAMES:
        return None, {"row": row_num, "raw": raw_line, "reason": "RESERVED_NAME"}

    group_raw = raw_group if raw_group is not None else ""
    if _has_forbidden_single_line_chars(group_raw):
        return None, {"row": row_num, "raw": raw_line, "reason": "INVALID_GROUP_CHARACTERS"}
    group_name = group_raw.strip() or DEFAULT_GROUP_NAME
    if len(group_name) > MAX_GROUP_NAME_LENGTH:
        return None, {"row": row_num, "raw": raw_line, "reason": "GROUP_NAME_TOO_LONG"}

    desc_raw = raw_desc if raw_desc is not None else ""
    if "\x00" in desc_raw:
        return None, {"row": row_num, "raw": raw_line, "reason": "INVALID_DESCRIPTION_CHARACTERS"}
    description = desc_raw.replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(description) > MAX_DESCRIPTION_LENGTH:
        return None, {"row": row_num, "raw": raw_line, "reason": "DESCRIPTION_TOO_LONG"}

    return _ParsedImportRow(
        row=row_num,
        name=name,
        group_name=group_name,
        description=description,
    ), None


def _parse_csv_content(text: str) -> tuple[list[_ParsedImportRow], list[dict[str, Any]]]:
    if "\x00" in text:
        raise HTTPException(status_code=400, detail="CSV 内容包含非法空字节 (NUL)")

    reader = csv.reader(io.StringIO(text, newline=""))
    parsed_rows: list[_ParsedImportRow] = []
    errors: list[dict[str, Any]] = []
    header_map: dict[str, int] | None = None
    saw_first_non_empty = False

    try:
        for row_num, cells in enumerate(reader, start=1):
            if not any(cell.strip() for cell in cells):
                continue

            if not saw_first_non_empty:
                saw_first_non_empty = True
                detected = _detect_csv_header(cells)
                if detected is not None:
                    header_map = detected
                    continue

            raw_repr = ",".join(cells)
            if header_map is not None:
                name_idx = header_map["name"]
                group_idx = header_map.get("group_name")
                desc_idx = header_map.get("description")
                raw_name = cells[name_idx] if name_idx < len(cells) else ""
                raw_group = (
                    cells[group_idx]
                    if group_idx is not None and group_idx < len(cells)
                    else ""
                )
                raw_desc = (
                    cells[desc_idx]
                    if desc_idx is not None and desc_idx < len(cells)
                    else ""
                )
            else:
                trimmed_cells = list(cells)
                while len(trimmed_cells) > 3 and not trimmed_cells[-1].strip():
                    trimmed_cells.pop()
                raw_name = trimmed_cells[0] if len(trimmed_cells) >= 1 else ""
                raw_group = trimmed_cells[1] if len(trimmed_cells) >= 2 else ""
                raw_desc = (
                    ",".join(trimmed_cells[2:])
                    if len(trimmed_cells) > 3
                    else (trimmed_cells[2] if len(trimmed_cells) == 3 else "")
                )

            item, err = _validate_parsed_fields(row_num, raw_name, raw_group, raw_desc, raw_repr)
            if err is not None:
                errors.append(err)
            elif item is not None:
                parsed_rows.append(item)
    except csv.Error as exc:
        raise HTTPException(status_code=400, detail=f"CSV 格式解析失败: {exc}") from exc

    return parsed_rows, errors


def _parse_txt_content(text: str) -> tuple[list[_ParsedImportRow], list[dict[str, Any]]]:
    if "\x00" in text:
        raise HTTPException(status_code=400, detail="TXT 内容包含非法空字节 (NUL)")

    parsed_rows: list[_ParsedImportRow] = []
    errors: list[dict[str, Any]] = []
    header_map: dict[str, int] | None = None
    saw_first_data = False

    for row_num, raw_line in enumerate(text.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        is_tsv = "\t" in raw_line
        if is_tsv:
            parts = raw_line.split("\t")
        elif "," in raw_line:
            try:
                csv_rows = list(csv.reader([raw_line]))
                parts = csv_rows[0] if csv_rows else [raw_line]
            except csv.Error:
                errors.append({"row": row_num, "raw": raw_line, "reason": "MALFORMED_LINE"})
                continue
        else:
            parts = [stripped]

        if not saw_first_data:
            saw_first_data = True
            if len(parts) >= 2:
                detected = _detect_csv_header(parts)
                if detected is not None:
                    header_map = detected
                    continue

        if header_map is not None:
            name_idx = header_map["name"]
            group_idx = header_map.get("group_name")
            desc_idx = header_map.get("description")
            raw_name = parts[name_idx] if name_idx < len(parts) else ""
            raw_group = (
                parts[group_idx]
                if group_idx is not None and group_idx < len(parts)
                else ""
            )
            raw_desc = (
                parts[desc_idx]
                if desc_idx is not None and desc_idx < len(parts)
                else ""
            )
        else:
            trimmed_parts = list(parts)
            while len(trimmed_parts) > 3 and not trimmed_parts[-1].strip():
                trimmed_parts.pop()
            raw_name = trimmed_parts[0] if len(trimmed_parts) >= 1 else ""
            raw_group = trimmed_parts[1] if len(trimmed_parts) >= 2 else ""
            overflow_sep = "\t" if is_tsv else ","
            raw_desc = (
                overflow_sep.join(trimmed_parts[2:])
                if len(trimmed_parts) > 3
                else (trimmed_parts[2] if len(trimmed_parts) == 3 else "")
            )

        item, err = _validate_parsed_fields(row_num, raw_name, raw_group, raw_desc, raw_line)
        if err is not None:
            errors.append(err)
        elif item is not None:
            parsed_rows.append(item)

    return parsed_rows, errors


def _parse_import_payload(
    text: str,
    file_format: str,
) -> tuple[str, list[_ParsedImportRow], list[dict[str, Any]]]:
    if text.startswith("\ufeff"):
        text = text[1:]
    effective_format = _detect_auto_format(text) if file_format == "auto" else file_format
    if effective_format == "csv":
        rows, errors = _parse_csv_content(text)
    else:
        rows, errors = _parse_txt_content(text)
    return effective_format, rows, errors


def _plan_import_operations(
    parsed_rows: list[_ParsedImportRow],
    existing_by_name: dict[str, dict[str, Any]],
    conflict_strategy: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    to_add: list[dict[str, Any]] = []
    to_update: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    seen_in_file: dict[str, str | None] = {}

    for item in parsed_rows:
        if item.name in seen_in_file:
            conflicts.append(
                {
                    "row": item.row,
                    "name": item.name,
                    "reason": "DUPLICATE_IN_FILE",
                    "existing_target_id": seen_in_file[item.name],
                }
            )
            continue

        existing = existing_by_name.get(item.name)
        if existing is not None:
            existing_id = str(existing["target_id"])
            seen_in_file[item.name] = existing_id
            if conflict_strategy == "update":
                to_update.append(
                    {
                        "row": item.row,
                        "target_id": existing_id,
                        "name": item.name,
                        "group_name": item.group_name,
                        "description": item.description,
                    }
                )
            else:
                conflicts.append(
                    {
                        "row": item.row,
                        "name": item.name,
                        "reason": "DUPLICATE_IN_DB",
                        "existing_target_id": existing_id,
                    }
                )
            continue

        seen_in_file[item.name] = None
        to_add.append(
            {
                "row": item.row,
                "name": item.name,
                "group_name": item.group_name,
                "description": item.description,
            }
        )

    return to_add, to_update, conflicts


def _load_existing_targets_map(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    rows = conn.execute(
        "SELECT target_id, name, group_name, description, archived FROM targets"
    ).fetchall()
    return {str(row["name"]): dict(row) for row in rows}


def _build_groups_summary(
    rows: list[sqlite3.Row],
    *,
    include_archived: bool,
) -> list[dict[str, Any]]:
    summary: dict[str, dict[str, Any]] = {}
    for row in rows:
        gname = str(row["group_name"])
        archived = bool(row["archived"])
        bucket = summary.setdefault(
            gname,
            {
                "group_name": gname,
                "count": 0,
                "active_count": 0,
                "archived_count": 0,
            },
        )
        if archived:
            bucket["archived_count"] += 1
            if include_archived:
                bucket["count"] += 1
        else:
            bucket["active_count"] += 1
            bucket["count"] += 1

    groups = [
        bucket
        for bucket in summary.values()
        if include_archived or bucket["active_count"] > 0
    ]
    groups.sort(key=lambda item: item["group_name"])
    return groups


@router.get("/targets")
def list_targets(
    request: Request,
    group_name: str | None = Query(default=None),
    q: str | None = Query(default=None),
    include_archived: bool = Query(default=False),
) -> dict[str, Any]:
    db = request.app.state.database
    with db.read_snapshot() as conn:
        all_rows = conn.execute(
            """
            SELECT target_id, name, group_name, description, archived, created_at, updated_at
            FROM targets
            ORDER BY group_name ASC, name ASC, target_id ASC
            """
        ).fetchall()

    groups = _build_groups_summary(all_rows, include_archived=include_archived)

    group_filter = group_name.strip() if group_name is not None else ""
    needle = q.strip().casefold() if q is not None else ""

    items: list[dict[str, Any]] = []
    for row in all_rows:
        if not include_archived and bool(row["archived"]):
            continue
        if group_filter and str(row["group_name"]) != group_filter:
            continue
        if needle:
            if (
                needle not in str(row["name"]).casefold()
                and needle not in str(row["description"]).casefold()
            ):
                continue
        items.append(_serialize_target(row))

    return {
        "items": items,
        "total": len(items),
        "groups": groups,
    }


@router.post("/targets", status_code=201)
def create_target(payload: TargetCreateRequest, request: Request) -> dict[str, Any]:
    db = request.app.state.database
    now = utc_now()
    group_name = payload.group_name or DEFAULT_GROUP_NAME
    description = payload.description or ""

    with db.write_tx() as conn:
        duplicate = conn.execute(
            "SELECT target_id FROM targets WHERE name = ?",
            (payload.name,),
        ).fetchone()
        if duplicate is not None:
            raise HTTPException(
                status_code=409,
                detail=f"目标名称已存在: {payload.name}",
            )

        target_id = _new_target_id()
        while (
            conn.execute("SELECT 1 FROM targets WHERE target_id = ?", (target_id,)).fetchone()
            is not None
        ):
            target_id = _new_target_id()

        try:
            conn.execute(
                """
                INSERT INTO targets (
                    target_id, name, group_name, description, archived, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    target_id,
                    payload.name,
                    group_name,
                    description,
                    now,
                    now,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise HTTPException(
                status_code=409,
                detail=f"目标名称已存在: {payload.name}",
            ) from exc

        created = conn.execute(
            """
            SELECT target_id, name, group_name, description, archived, created_at, updated_at
            FROM targets
            WHERE target_id = ?
            """,
            (target_id,),
        ).fetchone()

    return _serialize_target(created)


@router.post("/targets/import")
async def import_targets(
    request: Request,
    mode: str | None = Query(default=None),
    conflict_strategy: str | None = Query(default=None),
    dry_run: str | None = Query(default=None),
    format: str | None = Query(default=None),
) -> dict[str, Any]:
    content_type = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    raw_text: str | None = None
    filename: str | None = None

    effective_mode = mode
    effective_strategy = conflict_strategy
    effective_dry_run: Any = dry_run
    effective_format: Any = format

    if content_type == "multipart/form-data":
        form = await request.form()
        upload = form.get("file")
        if isinstance(upload, UploadFile):
            filename = upload.filename
            try:
                raw_bytes = await upload.read()
            finally:
                await upload.close()
            raw_text = _decode_utf8_bytes(raw_bytes)
        elif form.get("content") is not None:
            content_val = form.get("content")
            if isinstance(content_val, UploadFile):
                filename = content_val.filename
                try:
                    raw_bytes = await content_val.read()
                finally:
                    await content_val.close()
                raw_text = _decode_utf8_bytes(raw_bytes)
            else:
                raw_text = str(content_val)
        else:
            raise HTTPException(status_code=400, detail="请提供待导入的 UTF-8 CSV/TXT 文件或内容")

        if form.get("mode") not in (None, ""):
            effective_mode = str(form.get("mode"))
        if form.get("conflict_strategy") not in (None, ""):
            effective_strategy = str(form.get("conflict_strategy"))
        if form.get("dry_run") not in (None, ""):
            effective_dry_run = form.get("dry_run")
        if form.get("format") not in (None, ""):
            effective_format = form.get("format")
    elif content_type in ("text/csv", "text/plain"):
        raw_bytes = await request.body()
        raw_text = _decode_utf8_bytes(raw_bytes)
        if not effective_format:
            effective_format = "csv" if content_type == "text/csv" else "txt"
    else:
        raw_bytes = await request.body()
        decoded_body = _decode_utf8_bytes(raw_bytes)
        if not decoded_body.strip():
            raise HTTPException(status_code=400, detail="请求体不能为空")
        try:
            body = json.loads(decoded_body)
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=400, detail="JSON 请求体格式无效") from exc
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="JSON 请求体必须为对象")
        if "content" not in body or not isinstance(body["content"], str):
            raise HTTPException(status_code=400, detail="缺少字符串字段 content")
        raw_text = body["content"]
        if body.get("mode") is not None:
            effective_mode = body.get("mode")
        if body.get("conflict_strategy") is not None:
            effective_strategy = body.get("conflict_strategy")
        if "dry_run" in body and body["dry_run"] is not None:
            effective_dry_run = body["dry_run"]
        if body.get("format") is not None:
            effective_format = body.get("format")

    strategy = _resolve_conflict_strategy(effective_mode, effective_strategy)
    is_dry_run = _parse_bool_flag(effective_dry_run, field_name="dry_run", default=False)
    resolved_format = _resolve_import_format(effective_format, filename=filename)

    detected_format, parsed_rows, errors = _parse_import_payload(raw_text or "", resolved_format)
    total_rows = len(parsed_rows) + len(errors)

    db = request.app.state.database
    if is_dry_run:
        with db.read_snapshot() as conn:
            existing_map = _load_existing_targets_map(conn)
        to_add, to_update, conflicts = _plan_import_operations(
            parsed_rows, existing_map, strategy
        )
        return {
            "dry_run": True,
            "committed": False,
            "format": detected_format,
            "conflict_strategy": strategy,
            "total_rows": total_rows,
            "added_count": len(to_add),
            "updated_count": len(to_update),
            "conflict_count": len(conflicts),
            "error_count": len(errors),
            "added": to_add,
            "updated": to_update,
            "conflicts": conflicts,
            "errors": errors,
        }

    with db.write_tx() as conn:
        existing_map = _load_existing_targets_map(conn)
        to_add, to_update, conflicts = _plan_import_operations(
            parsed_rows, existing_map, strategy
        )

        if strategy == "error" and (conflicts or errors):
            return {
                "dry_run": False,
                "committed": False,
                "format": detected_format,
                "conflict_strategy": strategy,
                "total_rows": total_rows,
                "added_count": 0,
                "updated_count": 0,
                "conflict_count": len(conflicts),
                "error_count": len(errors),
                "added": [],
                "updated": [],
                "conflicts": conflicts,
                "errors": errors,
            }

        now = utc_now()
        used_ids = {str(item["target_id"]) for item in existing_map.values()}
        added_report: list[dict[str, Any]] = []
        insert_params: list[tuple[str, str, str, str, str, str]] = []
        for entry in to_add:
            target_id = _new_target_id()
            while target_id in used_ids:
                target_id = _new_target_id()
            used_ids.add(target_id)
            insert_params.append(
                (
                    target_id,
                    entry["name"],
                    entry["group_name"],
                    entry["description"],
                    now,
                    now,
                )
            )
            added_report.append(
                {
                    "row": entry["row"],
                    "target_id": target_id,
                    "name": entry["name"],
                    "group_name": entry["group_name"],
                    "description": entry["description"],
                }
            )

        if insert_params:
            conn.executemany(
                """
                INSERT INTO targets (
                    target_id, name, group_name, description, archived, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, 0, ?, ?)
                """,
                insert_params,
            )

        update_params: list[tuple[str, str, str, str]] = [
            (entry["group_name"], entry["description"], now, entry["target_id"])
            for entry in to_update
        ]
        if update_params:
            conn.executemany(
                """
                UPDATE targets
                SET group_name = ?, description = ?, updated_at = ?
                WHERE target_id = ?
                """,
                update_params,
            )

    return {
        "dry_run": False,
        "committed": True,
        "format": detected_format,
        "conflict_strategy": strategy,
        "total_rows": total_rows,
        "added_count": len(added_report),
        "updated_count": len(to_update),
        "conflict_count": len(conflicts),
        "error_count": len(errors),
        "added": added_report,
        "updated": to_update,
        "conflicts": conflicts,
        "errors": errors,
    }


@router.get("/targets/export")
def export_targets(
    request: Request,
    include_archived: bool = Query(default=False),
) -> Response:
    db = request.app.state.database
    with db.read_snapshot() as conn:
        if include_archived:
            rows = conn.execute(
                """
                SELECT target_id, name, group_name, description, archived
                FROM targets
                ORDER BY group_name ASC, name ASC, target_id ASC
                """
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT target_id, name, group_name, description, archived
                FROM targets
                WHERE archived = 0
                ORDER BY group_name ASC, name ASC, target_id ASC
                """
            ).fetchall()

    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(["target_id", "name", "group_name", "description", "archived"])
    for row in rows:
        writer.writerow(
            [
                str(row["target_id"]),
                str(row["name"]),
                str(row["group_name"]),
                str(row["description"]),
                str(int(row["archived"])),
            ]
        )

    return Response(
        content=buffer.getvalue().encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="targets.csv"',
            "Cache-Control": "no-store",
        },
    )


@router.put("/targets/{target_id}")
def update_target(
    target_id: str,
    payload: TargetUpdateRequest,
    request: Request,
) -> dict[str, Any]:
    db = request.app.state.database
    now = utc_now()

    with db.write_tx() as conn:
        existing = conn.execute(
            """
            SELECT target_id, name, group_name, description, archived, created_at, updated_at
            FROM targets
            WHERE target_id = ?
            """,
            (target_id,),
        ).fetchone()
        if existing is None:
            raise HTTPException(status_code=404, detail=f"目标不存在: {target_id}")

        new_name = payload.name if payload.name is not None else str(existing["name"])
        new_group_name = (
            payload.group_name if payload.group_name is not None else str(existing["group_name"])
        )
        new_description = (
            payload.description
            if payload.description is not None
            else str(existing["description"])
        )
        new_archived = (
            int(payload.archived) if payload.archived is not None else int(existing["archived"])
        )

        if new_name != str(existing["name"]):
            conflict = conn.execute(
                "SELECT target_id FROM targets WHERE name = ? AND target_id != ?",
                (new_name, target_id),
            ).fetchone()
            if conflict is not None:
                raise HTTPException(status_code=409, detail=f"目标名称已存在: {new_name}")

        try:
            conn.execute(
                """
                UPDATE targets
                SET name = ?, group_name = ?, description = ?, archived = ?, updated_at = ?
                WHERE target_id = ?
                """,
                (new_name, new_group_name, new_description, new_archived, now, target_id),
            )
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status_code=409, detail=f"目标名称已存在: {new_name}") from exc

        updated = conn.execute(
            """
            SELECT target_id, name, group_name, description, archived, created_at, updated_at
            FROM targets
            WHERE target_id = ?
            """,
            (target_id,),
        ).fetchone()

    return _serialize_target(updated)
