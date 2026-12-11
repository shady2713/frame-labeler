"""Strict exhaustive boolean JSON parser (json_cls profile)."""

from __future__ import annotations

from collections.abc import Sequence

from frame_labeler.inference.parsers.base import (
    ParsedBatchResult,
    ParserError,
    strict_json_loads,
    strip_markdown_code_fence,
)


class JsonClassificationParser:
    """Strict exhaustive boolean JSON parser for CLASSIFICATION mode.

    Enforces C-09: every target in the current batch MUST appear as a key with a
    strict Python bool value. Missing or unexpected extra keys raise ParserError
    instead of guessing False.
    """

    profile = "json_cls"
    mode = "CLASSIFICATION"
    version = "json_cls:v1"

    def parse(self, content: str, expected_target_names: Sequence[str]) -> ParsedBatchResult:
        if not isinstance(content, str):
            raise ParserError("分类输出必须为字符串")

        stripped = strip_markdown_code_fence(content)
        if not stripped:
            raise ParserError("分类输出为空")

        payload = strict_json_loads(stripped)
        if not isinstance(payload, dict):
            raise ParserError("分类输出必须为 JSON 对象")

        expected_ordered = list(dict.fromkeys(str(name) for name in expected_target_names))
        expected_set = set(expected_ordered)
        payload_keys = set(payload.keys())
        if payload_keys != expected_set:
            missing = sorted(expected_set - payload_keys)
            extra = sorted(payload_keys - expected_set)
            raise ParserError(
                f"分类输出目标集合不匹配（缺失: {missing}, 多余: {extra}）"
            )

        classifications: dict[str, bool] = {}
        for name in expected_ordered:
            value = payload[name]
            if type(value) is not bool:
                raise ParserError(f"分类目标 {name} 的值必须为布尔型")
            classifications[name] = value

        return ParsedBatchResult(
            mode=self.mode,
            classifications=classifications,
            parser_version=self.version,
        )
