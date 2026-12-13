"""Parser protocol, strict JSON utilities, and structured parse results."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

SUPPORTED_MODES: frozenset[str] = frozenset({"DETECTION", "CLASSIFICATION"})

_JSON_FENCE_PATTERN = re.compile(
    r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n[ \t]*```",
    re.DOTALL | re.IGNORECASE,
)


class ParserError(ValueError):
    """Raised when model output fails strict syntax or schema validation."""

    error_code = "PARSE_ERROR"


# Alias preserved for callers importing ParseError instead of ParserError.
ParseError = ParserError


@dataclass(frozen=True)
class RawDetection:
    target_name: str
    bbox: tuple[object, object, object, object]
    confidence: float | None = None


@dataclass(frozen=True)
class ParsedBatchResult:
    mode: str
    detections: tuple[RawDetection, ...] = ()
    classifications: dict[str, bool] | None = None
    parser_version: str | None = None
    answered_targets: frozenset[str] | None = None


class ResponseParser(Protocol):
    profile: str
    mode: str
    version: str

    def parse(self, content: str, expected_target_names: Sequence[str]) -> ParsedBatchResult:
        ...


def _require_unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ParserError(f"重复的 JSON 键: {key}")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> None:
    raise ParserError(f"非标准 JSON 数值常量: {value}")


def strict_json_loads(text: str) -> object:
    """Parse strict RFC-8259 JSON rejecting duplicate keys and NaN/Infinity literals."""
    if not isinstance(text, str):
        raise ParserError("JSON 输入必须为字符串")
    try:
        return json.loads(
            text,
            object_pairs_hook=_require_unique_keys,
            parse_constant=_reject_json_constant,
        )
    except ParserError:
        raise
    except (ValueError, TypeError, RecursionError) as exc:
        raise ParserError(f"JSON 语法错误: {exc}") from exc


def strip_markdown_code_fence(text: str) -> str:
    """Strip a single outer ```json ... ``` fence only when it wraps the entire content."""
    stripped = text.strip()
    match = _JSON_FENCE_PATTERN.fullmatch(stripped)
    return match.group(1).strip() if match else stripped
