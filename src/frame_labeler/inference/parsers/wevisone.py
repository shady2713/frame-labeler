"""Strict WeVisOne token bounding-box parser (wevisone_token profile).

Pre-5090D2 calibration candidate grammar aligned with Phase 0 synthetic fixtures
(`scripts/phase0_probe_model.py` and `tests/fixtures/phase0_model/synthetic_responses.json`).
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence

from frame_labeler.inference.parsers.base import (
    ParsedBatchResult,
    ParserError,
    RawDetection,
)

EMPTY_SENTINEL = "None"

_FINITE_NUMBER_PATTERN = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
_NESTED_TOKEN_DELIMITERS: tuple[str, ...] = (
    "<|object_ref_start|>",
    "<|object_ref_end|>",
    "<|box_start|>",
    "<|box_end|>",
)
_TOKEN_RECORD_PATTERN = re.compile(
    r"<\|object_ref_start\|>(?P<target>[^\r\n]+?)<\|object_ref_end\|>\s*"
    r"<\|box_start\|>[ \t]*\([ \t]*(?P<x1>[^,()<>\s]+)[ \t]*,[ \t]*(?P<y1>[^,()<>\s]+)[ \t]*\)"
    r"[ \t]*,[ \t]*"
    r"\([ \t]*(?P<x2>[^,()<>\s]+)[ \t]*,[ \t]*(?P<y2>[^,()<>\s]+)[ \t]*\)[ \t]*<\|box_end\|>"
)


def _parse_finite_coord(raw: str) -> float:
    if not _FINITE_NUMBER_PATTERN.fullmatch(raw):
        raise ParserError(f"wevisone_token 坐标不是有效有限数值: {raw!r}")
    value = float(raw)
    if not math.isfinite(value):
        raise ParserError(f"wevisone_token 坐标超出有限浮点范围: {raw!r}")
    return value


class WeVisOneTokenParser:
    """Parse strict WeVisOne token detection records or explicit 'None'."""

    profile = "wevisone_token"
    mode = "DETECTION"
    version = "wevisone_token:phase0-candidate-v1"

    def parse(self, content: str, expected_target_names: Sequence[str]) -> ParsedBatchResult:
        del expected_target_names  # Target membership is audited in guardrails as UNKNOWN_TARGET.
        if not isinstance(content, str):
            raise ParserError("检测输出必须为字符串")

        stripped = content.strip()
        if not stripped:
            raise ParserError("wevisone_token 检测输出为空")
        if stripped == EMPTY_SENTINEL:
            return ParsedBatchResult(
                mode=self.mode,
                detections=(),
                parser_version=self.version,
            )

        detections: list[RawDetection] = []
        position = 0
        length = len(stripped)
        while position < length:
            match = _TOKEN_RECORD_PATTERN.match(stripped, position)
            if match is None:
                raise ParserError("wevisone_token 输出包含无法识别或截断的语法")

            raw_target = match.group("target")
            if any(delimiter in raw_target for delimiter in _NESTED_TOKEN_DELIMITERS):
                raise ParserError("wevisone_token 目标名称不允许包含嵌套协议标记")
            target_name = raw_target.strip()
            if not target_name:
                raise ParserError("wevisone_token 目标名称不能为空")

            x1 = _parse_finite_coord(match.group("x1"))
            y1 = _parse_finite_coord(match.group("y1"))
            x2 = _parse_finite_coord(match.group("x2"))
            y2 = _parse_finite_coord(match.group("y2"))
            detections.append(
                RawDetection(
                    target_name=target_name,
                    bbox=(x1, y1, x2, y2),
                    confidence=None,
                )
            )
            position = match.end()
            while position < length and stripped[position].isspace():
                position += 1

        return ParsedBatchResult(
            mode=self.mode,
            detections=tuple(detections),
            parser_version=self.version,
        )
