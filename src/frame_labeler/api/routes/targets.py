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
VALID_HEADER_MODES = frozenset({"auto", "header", "headerless"})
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
    "is_archived": "archived",
    "归档": "archived",
    "是否归档": "archived",
}

_ARCHIVED_TRUE_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "y", "是", "已归档"})
_ARCHIVED_FALSE_VALUES: frozenset[str] = frozenset(
    {"", "0", "false", "no", "n", "否", "正常", "active"}
)
_FATAL_HEADER_ERROR_REASONS: frozenset[str] = frozenset(
    {"UNKNOWN_HEADER_COLUMN", "DUPLICATE_HEADER_COLUMN", "MISSING_NAME_COLUMN"}
)
_UNAMBIGUOUS_SCHEMA_HEADERS: frozenset[str] = frozenset(
    {"target_id", "target_name", "group_name", "is_archived"}
)


def _has_forbidden_single_line_chars(value: str) -> bool:
    for ch in value:
        code = ord(ch)
        if (
            code < 0x20
            or code == 0x7F
            or (0x80 <= code <= 0x9F and code != 0x85)
            or code in (0xFFFE, 0xFFFF)
        ):
            return True
    return False


def _split_lines_lf(text: str) -> list[str]:
    """Split text strictly on CR/LF breaks so Unicode U+2028/U+2029/U+0085 never split rows."""
    return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")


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
    archived: bool = False
    has_group_name: bool = True
    has_description: bool = True
    has_archived: bool = False


@dataclass(frozen=True)
class _HeaderInspection:
    status: str  # "valid" | "error" | "none"
    mapping: dict[str, int] | None = None
    error_reason: str | None = None
    error_message: str | None = None
    columns: tuple[str, ...] = ()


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


def _resolve_header_mode(header_mode_value: Any) -> str:
    chosen = str(header_mode_value).strip().lower() if header_mode_value is not None else "auto"
    if not chosen:
        chosen = "auto"
    if chosen not in VALID_HEADER_MODES:
        raise HTTPException(
            status_code=400,
            detail=f"不支持的表头模式: {chosen}（仅支持 auto / header / headerless）",
        )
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


def _inspect_header_row(
    cells: list[str],
    *,
    require_header: bool = False,
) -> _HeaderInspection:
    if not cells:
        return _HeaderInspection(status="none")
    raw_cells = [cell.strip().lstrip("\ufeff") for cell in cells]
    while raw_cells and raw_cells[-1] == "":
        raw_cells.pop()
    if not raw_cells:
        return _HeaderInspection(status="none")

    if len(raw_cells) == 1:
        canonical = _HEADER_ALIASES.get(raw_cells[0].lower())
        if canonical == "name":
            return _HeaderInspection(status="valid", mapping={"name": 0})
        if not require_header:
            return _HeaderInspection(status="none")
        if canonical is None:
            return _HeaderInspection(
                status="error",
                error_reason="UNKNOWN_HEADER_COLUMN",
                error_message=f"表头包含未识别的扩展列: {raw_cells[0]}",
                columns=(raw_cells[0],),
            )
        return _HeaderInspection(
            status="error",
            error_reason="MISSING_NAME_COLUMN",
            error_message="表头缺少必需的目标名称列 (name)",
            columns=(),
        )

    mapping: dict[str, int] = {}
    unknown_cols: list[str] = []
    duplicate_cols: list[str] = []
    for index, raw_cell in enumerate(raw_cells):
        token = raw_cell.lower()
        canonical = _HEADER_ALIASES.get(token)
        if canonical is None:
            unknown_cols.append(raw_cell or "(空列名)")
            continue
        if canonical in mapping:
            duplicate_cols.append(raw_cell)
            continue
        mapping[canonical] = index

    has_name = "name" in mapping
    recognized_total = len(mapping) + len(duplicate_cols)
    if has_name and not unknown_cols and not duplicate_cols:
        return _HeaderInspection(status="valid", mapping=mapping)

    first_is_unambiguous_schema_col = raw_cells[0].lower() in _UNAMBIGUOUS_SCHEMA_HEADERS
    looks_like_header = (
        has_name
        or len(mapping) >= 2
        or (recognized_total >= 2 and bool(duplicate_cols))
        or (first_is_unambiguous_schema_col and bool(unknown_cols))
    )
    if not looks_like_header and not require_header:
        return _HeaderInspection(status="none")

    if duplicate_cols:
        return _HeaderInspection(
            status="error",
            error_reason="DUPLICATE_HEADER_COLUMN",
            error_message=f"表头包含重复列: {', '.join(duplicate_cols)}",
            columns=tuple(duplicate_cols),
        )
    if unknown_cols:
        return _HeaderInspection(
            status="error",
            error_reason="UNKNOWN_HEADER_COLUMN",
            error_message=f"表头包含未识别的扩展列: {', '.join(unknown_cols)}",
            columns=tuple(unknown_cols),
        )
    return _HeaderInspection(
        status="error",
        error_reason="MISSING_NAME_COLUMN",
        error_message="表头缺少必需的目标名称列 (name)",
        columns=(),
    )


def _detect_csv_header(cells: list[str]) -> dict[str, int] | None:
    inspection = _inspect_header_row(cells)
    return inspection.mapping if inspection.status == "valid" else None


def _detect_auto_format(text: str, *, header_mode: str = "auto") -> str:
    lines = [line for line in _split_lines_lf(text) if line.strip()]
    if not lines:
        return "csv"

    first_line = lines[0]
    if (
        header_mode != "headerless"
        and not first_line.lstrip().startswith("#")
        and "\t" not in first_line
    ):
        try:
            first_cells = next(csv.reader([first_line]), [])
        except csv.Error:
            first_cells = []
        if (
            _inspect_header_row(
                first_cells, require_header=(header_mode == "header")
            ).status
            != "none"
        ):
            return "csv"

    in_quotes = False
    has_unquoted_comment = False
    has_unquoted_tab = False
    has_unquoted_comma = False

    for line in _split_lines_lf(text):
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
    *,
    raw_archived: str | None = None,
    has_group_name: bool = True,
    has_description: bool = True,
    has_archived: bool = False,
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

    archived = False
    effective_has_archived = has_archived
    if has_archived:
        archived_raw = raw_archived if raw_archived is not None else ""
        if _has_forbidden_single_line_chars(archived_raw):
            return None, {
                "row": row_num,
                "raw": raw_line,
                "reason": "INVALID_ARCHIVED",
                "message": "归档状态值包含非法字符",
            }
        archived_token = archived_raw.strip().lower()
        if archived_token == "":
            # Empty cell keeps default False on insert and preserves status on update.
            effective_has_archived = False
            archived = False
        elif archived_token in _ARCHIVED_TRUE_VALUES:
            archived = True
        elif archived_token in _ARCHIVED_FALSE_VALUES:
            archived = False
        else:
            return None, {
                "row": row_num,
                "raw": raw_line,
                "reason": "INVALID_ARCHIVED",
                "message": f"无法识别的归档状态值: {archived_raw.strip()}",
            }

    return _ParsedImportRow(
        row=row_num,
        name=name,
        group_name=group_name,
        description=description,
        archived=archived,
        has_group_name=has_group_name,
        has_description=has_description,
        has_archived=effective_has_archived,
    ), None


def _parse_csv_content(
    text: str,
    *,
    header_mode: str = "auto",
) -> tuple[list[_ParsedImportRow], list[dict[str, Any]]]:
    if "\x00" in text:
        raise HTTPException(status_code=400, detail="CSV 内容包含非法空字节 (NUL)")

    reader = csv.reader(io.StringIO(text, newline=""))
    parsed_rows: list[_ParsedImportRow] = []
    errors: list[dict[str, Any]] = []
    header_map: dict[str, int] | None = None
    header_col_count = 0
    saw_first_non_empty = False

    try:
        for row_num, cells in enumerate(reader, start=1):
            if not any(cell.strip() for cell in cells):
                continue

            raw_repr = ",".join(cells)
            if not saw_first_non_empty:
                saw_first_non_empty = True
                if header_mode != "headerless":
                    header_info = _inspect_header_row(
                        cells, require_header=(header_mode == "header")
                    )
                    if header_info.status == "valid":
                        header_map = header_info.mapping
                        header_col_count = (max(header_map.values()) + 1) if header_map else 0
                        continue
                    if header_info.status == "error":
                        return [], [
                            {
                                "row": row_num,
                                "raw": raw_repr,
                                "reason": header_info.error_reason,
                                "message": header_info.error_message,
                                "columns": list(header_info.columns),
                            }
                        ]

            if header_map is not None:
                if any(cell.strip() for cell in cells[header_col_count:]):
                    errors.append(
                        {
                            "row": row_num,
                            "raw": raw_repr,
                            "reason": "EXTRA_COLUMNS",
                            "message": (
                                f"第 {row_num} 行存在超出表头列数"
                                f"（{header_col_count} 列）的未映射数据"
                            ),
                        }
                    )
                    continue
                name_idx = header_map["name"]
                group_idx = header_map.get("group_name")
                desc_idx = header_map.get("description")
                archived_idx = header_map.get("archived")
                has_group = group_idx is not None and group_idx < len(cells)
                has_desc = desc_idx is not None and desc_idx < len(cells)
                has_archived = archived_idx is not None and archived_idx < len(cells)
                raw_name = cells[name_idx] if name_idx < len(cells) else ""
                raw_group = cells[group_idx] if has_group and group_idx is not None else None
                raw_desc = cells[desc_idx] if has_desc and desc_idx is not None else None
                raw_archived = (
                    cells[archived_idx] if has_archived and archived_idx is not None else None
                )
            else:
                trimmed_cells = list(cells)
                while len(trimmed_cells) > 3 and not trimmed_cells[-1].strip():
                    trimmed_cells.pop()
                has_group = len(trimmed_cells) >= 2
                has_desc = len(trimmed_cells) >= 3
                has_archived = False
                raw_name = trimmed_cells[0] if len(trimmed_cells) >= 1 else ""
                raw_group = trimmed_cells[1] if has_group else None
                raw_desc = (
                    ",".join(trimmed_cells[2:])
                    if len(trimmed_cells) > 3
                    else (trimmed_cells[2] if len(trimmed_cells) == 3 else None)
                )
                raw_archived = None

            item, err = _validate_parsed_fields(
                row_num,
                raw_name,
                raw_group,
                raw_desc,
                raw_repr,
                raw_archived=raw_archived,
                has_group_name=has_group,
                has_description=has_desc,
                has_archived=has_archived,
            )
            if err is not None:
                errors.append(err)
            elif item is not None:
                parsed_rows.append(item)
    except csv.Error as exc:
        raise HTTPException(status_code=400, detail=f"CSV 格式解析失败: {exc}") from exc

    return parsed_rows, errors


def _parse_txt_content(
    text: str,
    *,
    header_mode: str = "auto",
) -> tuple[list[_ParsedImportRow], list[dict[str, Any]]]:
    if "\x00" in text:
        raise HTTPException(status_code=400, detail="TXT 内容包含非法空字节 (NUL)")

    parsed_rows: list[_ParsedImportRow] = []
    errors: list[dict[str, Any]] = []
    header_map: dict[str, int] | None = None
    header_col_count = 0
    header_is_tsv = False
    saw_first_data = False

    for row_num, raw_line in enumerate(_split_lines_lf(text), start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        is_tsv = header_is_tsv or ("\t" in raw_line)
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
            if header_mode != "headerless":
                header_info = _inspect_header_row(
                    parts, require_header=(header_mode == "header")
                )
                if header_info.status == "valid":
                    header_map = header_info.mapping
                    header_col_count = (max(header_map.values()) + 1) if header_map else 0
                    header_is_tsv = "\t" in raw_line
                    continue
                if header_info.status == "error":
                    return [], [
                        {
                            "row": row_num,
                            "raw": raw_line,
                            "reason": header_info.error_reason,
                            "message": header_info.error_message,
                            "columns": list(header_info.columns),
                        }
                    ]

        if header_map is not None:
            if any(part.strip() for part in parts[header_col_count:]):
                errors.append(
                    {
                        "row": row_num,
                        "raw": raw_line,
                        "reason": "EXTRA_COLUMNS",
                        "message": (
                            f"第 {row_num} 行存在超出表头列数"
                            f"（{header_col_count} 列）的未映射数据"
                        ),
                    }
                )
                continue
            name_idx = header_map["name"]
            group_idx = header_map.get("group_name")
            desc_idx = header_map.get("description")
            archived_idx = header_map.get("archived")
            has_group = group_idx is not None and group_idx < len(parts)
            has_desc = desc_idx is not None and desc_idx < len(parts)
            has_archived = archived_idx is not None and archived_idx < len(parts)
            raw_name = parts[name_idx] if name_idx < len(parts) else ""
            raw_group = parts[group_idx] if has_group and group_idx is not None else None
            raw_desc = parts[desc_idx] if has_desc and desc_idx is not None else None
            raw_archived = (
                parts[archived_idx] if has_archived and archived_idx is not None else None
            )
        else:
            trimmed_parts = list(parts)
            while len(trimmed_parts) > 3 and not trimmed_parts[-1].strip():
                trimmed_parts.pop()
            has_group = len(trimmed_parts) >= 2
            has_desc = len(trimmed_parts) >= 3
            has_archived = False
            raw_name = trimmed_parts[0] if len(trimmed_parts) >= 1 else ""
            raw_group = trimmed_parts[1] if has_group else None
            overflow_sep = "\t" if is_tsv else ","
            raw_desc = (
                overflow_sep.join(trimmed_parts[2:])
                if len(trimmed_parts) > 3
                else (trimmed_parts[2] if len(trimmed_parts) == 3 else None)
            )
            raw_archived = None

        item, err = _validate_parsed_fields(
            row_num,
            raw_name,
            raw_group,
            raw_desc,
            raw_line,
            raw_archived=raw_archived,
            has_group_name=has_group,
            has_description=has_desc,
            has_archived=has_archived,
        )
        if err is not None:
            errors.append(err)
        elif item is not None:
            parsed_rows.append(item)

    return parsed_rows, errors


def _parse_import_payload(
    text: str,
    file_format: str,
    *,
    header_mode: str = "auto",
) -> tuple[str, list[_ParsedImportRow], list[dict[str, Any]]]:
    if text.startswith("\ufeff"):
        text = text[1:]
    effective_format = (
        _detect_auto_format(text, header_mode=header_mode)
        if file_format == "auto"
        else file_format
    )
    if effective_format == "csv":
        rows, errors = _parse_csv_content(text, header_mode=header_mode)
    else:
        rows, errors = _parse_txt_content(text, header_mode=header_mode)
    return effective_format, rows, errors


def _plan_import_operations(
    parsed_rows: list[_ParsedImportRow],
    existing_by_name: dict[str, dict[str, Any]],
    conflict_strategy: str,
) -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
]:
    to_add: list[dict[str, Any]] = []
    to_update: list[dict[str, Any]] = []
    unchanged: list[dict[str, Any]] = []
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
                existing_group = str(existing["group_name"])
                existing_desc = str(existing["description"])
                existing_archived = bool(existing["archived"])
                eff_group = item.group_name if item.has_group_name else existing_group
                eff_desc = item.description if item.has_description else existing_desc
                eff_archived = item.archived if item.has_archived else existing_archived
                changed_fields: list[str] = []
                if eff_group != existing_group:
                    changed_fields.append("group_name")
                if eff_desc != existing_desc:
                    changed_fields.append("description")
                if eff_archived != existing_archived:
                    changed_fields.append("archived")
                if not changed_fields:
                    unchanged.append(
                        {
                            "row": item.row,
                            "target_id": existing_id,
                            "name": item.name,
                            "group_name": eff_group,
                            "description": eff_desc,
                            "archived": eff_archived,
                            "reason": "NO_CHANGES",
                        }
                    )
                else:
                    to_update.append(
                        {
                            "row": item.row,
                            "target_id": existing_id,
                            "name": item.name,
                            "group_name": eff_group,
                            "description": eff_desc,
                            "archived": eff_archived,
                            "changed_fields": changed_fields,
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
                "archived": item.archived,
            }
        )

    return to_add, to_update, unchanged, conflicts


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
    header_mode: str | None = Query(default=None),
) -> dict[str, Any]:
    content_type = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    raw_text: str | None = None
    filename: str | None = None

    effective_mode = mode
    effective_strategy = conflict_strategy
    effective_dry_run: Any = dry_run
    effective_format: Any = format
    effective_header_mode: Any = header_mode

    if content_type == "multipart/form-data":
        form = await request.form()
        upload = form.get("file")
        if isinstance(upload, UploadFile):
            filename = upload.filename
            try:
                raw_bytes = await upload.read(MAX_IMPORT_BYTES + 1)
            finally:
                await upload.close()
            raw_text = _decode_utf8_bytes(raw_bytes)
        elif form.get("content") is not None:
            content_val = form.get("content")
            if isinstance(content_val, UploadFile):
                filename = content_val.filename
                try:
                    raw_bytes = await content_val.read(MAX_IMPORT_BYTES + 1)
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
        if form.get("header_mode") not in (None, ""):
            effective_header_mode = form.get("header_mode")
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
        if body.get("header_mode") is not None:
            effective_header_mode = body.get("header_mode")

    strategy = _resolve_conflict_strategy(effective_mode, effective_strategy)
    is_dry_run = _parse_bool_flag(effective_dry_run, field_name="dry_run", default=False)
    resolved_format = _resolve_import_format(effective_format, filename=filename)
    resolved_header_mode = _resolve_header_mode(effective_header_mode)

    detected_format, parsed_rows, errors = _parse_import_payload(
        raw_text or "", resolved_format, header_mode=resolved_header_mode
    )
    total_rows = len(parsed_rows) + len(errors)
    has_fatal_header_error = any(
        err.get("reason") in _FATAL_HEADER_ERROR_REASONS for err in errors
    )

    if has_fatal_header_error:
        return {
            "dry_run": is_dry_run,
            "committed": False,
            "format": detected_format,
            "header_mode": resolved_header_mode,
            "conflict_strategy": strategy,
            "total_rows": total_rows,
            "added_count": 0,
            "updated_count": 0,
            "unchanged_count": 0,
            "conflict_count": 0,
            "error_count": len(errors),
            "added": [],
            "updated": [],
            "unchanged": [],
            "conflicts": [],
            "errors": errors,
        }

    db = request.app.state.database
    if is_dry_run:
        with db.read_snapshot() as conn:
            existing_map = _load_existing_targets_map(conn)
        to_add, to_update, unchanged, conflicts = _plan_import_operations(
            parsed_rows, existing_map, strategy
        )
        return {
            "dry_run": True,
            "committed": False,
            "format": detected_format,
            "header_mode": resolved_header_mode,
            "conflict_strategy": strategy,
            "total_rows": total_rows,
            "added_count": len(to_add),
            "updated_count": len(to_update),
            "unchanged_count": len(unchanged),
            "conflict_count": len(conflicts),
            "error_count": len(errors),
            "added": to_add,
            "updated": to_update,
            "unchanged": unchanged,
            "conflicts": conflicts,
            "errors": errors,
        }

    with db.write_tx() as conn:
        existing_map = _load_existing_targets_map(conn)
        to_add, to_update, unchanged, conflicts = _plan_import_operations(
            parsed_rows, existing_map, strategy
        )

        if strategy == "error" and (conflicts or errors):
            return {
                "dry_run": False,
                "committed": False,
                "format": detected_format,
                "header_mode": resolved_header_mode,
                "conflict_strategy": strategy,
                "total_rows": total_rows,
                "added_count": 0,
                "updated_count": 0,
                "unchanged_count": 0,
                "conflict_count": len(conflicts),
                "error_count": len(errors),
                "added": [],
                "updated": [],
                "unchanged": [],
                "conflicts": conflicts,
                "errors": errors,
            }

        now = utc_now()
        used_ids = {str(item["target_id"]) for item in existing_map.values()}
        added_report: list[dict[str, Any]] = []
        insert_params: list[tuple[str, str, str, str, int, str, str]] = []
        for entry in to_add:
            target_id = _new_target_id()
            while target_id in used_ids:
                target_id = _new_target_id()
            used_ids.add(target_id)
            archived_flag = bool(entry.get("archived", False))
            insert_params.append(
                (
                    target_id,
                    entry["name"],
                    entry["group_name"],
                    entry["description"],
                    1 if archived_flag else 0,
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
                    "archived": archived_flag,
                }
            )

        if insert_params:
            conn.executemany(
                """
                INSERT INTO targets (
                    target_id, name, group_name, description, archived, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                insert_params,
            )

        update_params: list[tuple[str, str, int, str, str]] = [
            (
                entry["group_name"],
                entry["description"],
                1 if bool(entry.get("archived", False)) else 0,
                now,
                entry["target_id"],
            )
            for entry in to_update
        ]
        if update_params:
            conn.executemany(
                """
                UPDATE targets
                SET group_name = ?, description = ?, archived = ?, updated_at = ?
                WHERE target_id = ?
                """,
                update_params,
            )

    return {
        "dry_run": False,
        "committed": True,
        "format": detected_format,
        "header_mode": resolved_header_mode,
        "conflict_strategy": strategy,
        "total_rows": total_rows,
        "added_count": len(added_report),
        "updated_count": len(to_update),
        "unchanged_count": len(unchanged),
        "conflict_count": len(conflicts),
        "error_count": len(errors),
        "added": added_report,
        "updated": to_update,
        "unchanged": unchanged,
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
