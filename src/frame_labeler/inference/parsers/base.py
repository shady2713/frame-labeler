"""Parser protocol, strict JSON utilities, and structured parse results."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

_JSON_FENCE_PATTERN = re.compile(r"```(?:json)?\s*\n(.*?)\n```", re.DOTALL | re.IGNORECASE)


class ParserError(ValueError):
    """Raised when model output fails strict syntax or schema validation."""

    error_code = "PARSE_ERROR"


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


class ResponseParser(Protocol):
    profile: str
    mode: str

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
    try:
        return json.loads(
            text,
            object_pairs_hook=_require_unique_keys,
            parse_constant=_reject_json_constant,
        )
    except ParserError:
        raise
    except (ValueError, RecursionError) as exc:
        raise ParserError(f"JSON 语法错误: {exc}") from exc


def strip_markdown_code_fence(text: str) -> str:
    """Strip an outer ```json ... ``` fence only when it wraps the entire content."""
    stripped = text.strip()
    match = _JSON_FENCE_PATTERN.fullmatch(stripped)
    return match.group(1).strip() if match else stripped


class JsonClassificationParser:
    """Strict exhaustive boolean JSON parser for CLASSIFICATION mode."""

    profile = "json_cls"
    mode = "CLASSIFICATION"

    def parse(self, content: str, expected_target_names: Sequence[str]) -> ParsedBatchResult:
        if not isinstance(content, str):
            raise ParserError("分类输出必须为字符串")
        payload = strict_json_loads(strip_markdown_code_fence(content))
        if not isinstance(payload, dict):
            raise ParserError("分类输出必须为 JSON 对象")

        expected_set = set(expected_target_names)
        if set(payload.keys()) != expected_set:
            missing = sorted(expected_set - set(payload.keys()))
            extra = sorted(set(payload.keys()) - expected_set)
            raise ParserError(
                f"分类输出目标集合不匹配（缺失: {missing}, 多余: {extra}）"
            )

        classifications: dict[str, bool] = {}
        for name, value in payload.items():
            if type(value) is not bool:
                raise ParserError(f"分类目标 {name} 的值必须为布尔型")
            classifications[name] = value

        return ParsedBatchResult(mode=self.mode, classifications=classifications)
