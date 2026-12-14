"""Strict WeVisOne token bounding-box parser (wevisone_token profile).

Supports the calibrated native `tencent/WeVisOne-VL-4B` output grammar:
    <ref>{target}</ref><box><x1><y1><x2><y2>,<x1><y1><x2><y2></box>,
    <ref>{target2}</ref><box>none</box>
as well as backward-compatible Phase 0 legacy token records and bare `None`.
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
_LEGACY_NESTED_DELIMITERS: tuple[str, ...] = (
    "<|object_ref_start|>",
    "<|object_ref_end|>",
    "<|box_start|>",
    "<|box_end|>",
)
_REF_BOX_NESTED_DELIMITERS: tuple[str, ...] = (
    "<ref>",
    "</ref>",
    "<box>",
    "</box>",
    *_LEGACY_NESTED_DELIMITERS,
)
_REF_BOX_RECORD_PATTERN = re.compile(
    r"<ref>(?P<target>[^\r\n]+?)</ref>[ \t\r\n]*<box>(?P<body>.*?)</box>",
    re.DOTALL,
)
_REF_BOX_QUAD_PATTERN = re.compile(
    r"<(?P<x1>[^<> \t\r\n,]+)>[ \t]*"
    r"<(?P<y1>[^<> \t\r\n,]+)>[ \t]*"
    r"<(?P<x2>[^<> \t\r\n,]+)>[ \t]*"
    r"<(?P<y2>[^<> \t\r\n,]+)>"
)
_LEGACY_RECORD_PATTERN = re.compile(
    r"<\|object_ref_start\|>(?P<target>[^\r\n]+?)<\|object_ref_end\|>\s*"
    r"<\|box_start\|>[ \t]*\([ \t]*(?P<x1>[^,()<>\s]+)[ \t]*,[ \t]*(?P<y1>[^,()<>\s]+)[ \t]*\)"
    r"[ \t]*,[ \t]*"
    r"\([ \t]*(?P<x2>[^,()<>\s]+)[ \t]*,[ \t]*(?P<y2>[^,()<>\s]+)[ \t]*\)[ \t]*<\|box_end\|>"
)
_TRAILING_EOS_TOKENS_PATTERN = re.compile(r"(?:\s*(?:<\|im_end\|>|<\|endoftext\|>))+\s*$")


def _parse_finite_coord(raw: str) -> float:
    if not _FINITE_NUMBER_PATTERN.fullmatch(raw):
        raise ParserError(f"wevisone_token 坐标不是有效有限数值: {raw!r}")
    value = float(raw)
    if not math.isfinite(value):
        raise ParserError(f"wevisone_token 坐标超出有限浮点范围: {raw!r}")
    return value


def _parse_ref_box_records(
    stripped: str,
    expected_target_names: Sequence[str],
) -> tuple[list[RawDetection], frozenset[str]]:
    expected_set = {str(name).strip() for name in expected_target_names if str(name).strip()}
    detections: list[RawDetection] = []
    positive_targets: set[str] = set()
    absent_targets: set[str] = set()
    position = 0
    length = len(stripped)

    while position < length:
        match = _REF_BOX_RECORD_PATTERN.match(stripped, position)
        if match is None:
            raise ParserError("wevisone_token 输出包含无法识别或截断的语法")

        raw_target = match.group("target")
        if any(delimiter in raw_target for delimiter in _REF_BOX_NESTED_DELIMITERS):
            raise ParserError("wevisone_token 目标名称不允许包含嵌套协议标记")
        target_name = raw_target.strip()
        if not target_name:
            raise ParserError("wevisone_token 目标名称不能为空")

        raw_body = match.group("body")
        if any(delimiter in raw_body for delimiter in _REF_BOX_NESTED_DELIMITERS):
            raise ParserError("wevisone_token 框体不允许包含嵌套协议标记")
        body = raw_body.strip()
        if not body:
            raise ParserError("wevisone_token 框体不能为空")

        if body.lower() == "none":
            if expected_set and target_name not in expected_set:
                raise ParserError(f"wevisone_token 空框记录包含未知目标: {target_name!r}")
            if target_name in positive_targets:
                raise ParserError(
                    f"wevisone_token 目标同时包含坐标框与 none 矛盾回答: {target_name!r}"
                )
            absent_targets.add(target_name)
        else:
            if target_name in absent_targets:
                raise ParserError(
                    f"wevisone_token 目标同时包含坐标框与 none 矛盾回答: {target_name!r}"
                )
            bpos = 0
            blen = len(body)
            while bpos < blen:
                qmatch = _REF_BOX_QUAD_PATTERN.match(body, bpos)
                if qmatch is None:
                    raise ParserError("wevisone_token 坐标框语法无效或被截断")
                x1 = _parse_finite_coord(qmatch.group("x1"))
                y1 = _parse_finite_coord(qmatch.group("y1"))
                x2 = _parse_finite_coord(qmatch.group("x2"))
                y2 = _parse_finite_coord(qmatch.group("y2"))
                detections.append(
                    RawDetection(
                        target_name=target_name,
                        bbox=(x1, y1, x2, y2),
                        confidence=None,
                    )
                )
                bpos = qmatch.end()
                while bpos < blen and body[bpos].isspace():
                    bpos += 1
                if bpos < blen:
                    if body[bpos] != ",":
                        raise ParserError("wevisone_token 多个坐标框之间必须以逗号分隔")
                    bpos += 1
                    while bpos < blen and body[bpos].isspace():
                        bpos += 1
                    if bpos >= blen:
                        raise ParserError("wevisone_token 坐标框列表尾部存在多余逗号")
            positive_targets.add(target_name)

        position = match.end()
        while position < length and stripped[position].isspace():
            position += 1
        if position < length and stripped[position] == ",":
            position += 1
            while position < length and stripped[position].isspace():
                position += 1
            if position >= length:
                raise ParserError("wevisone_token 记录尾部存在多余逗号")

    return detections, frozenset(positive_targets | absent_targets)


def _parse_legacy_token_records(stripped: str) -> list[RawDetection]:
    detections: list[RawDetection] = []
    position = 0
    length = len(stripped)
    while position < length:
        match = _LEGACY_RECORD_PATTERN.match(stripped, position)
        if match is None:
            raise ParserError("wevisone_token 输出包含无法识别或截断的语法")

        raw_target = match.group("target")
        if any(delimiter in raw_target for delimiter in _LEGACY_NESTED_DELIMITERS):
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
    return detections


class WeVisOneTokenParser:
    """Parse strict WeVisOne token detection records or explicit absent markers."""

    profile = "wevisone_token"
    mode = "DETECTION"
    version = "wevisone_token:v1"

    def parse(self, content: str, expected_target_names: Sequence[str]) -> ParsedBatchResult:
        if not isinstance(content, str):
            raise ParserError("检测输出必须为字符串")

        stripped = _TRAILING_EOS_TOKENS_PATTERN.sub("", content).strip()
        if not stripped:
            raise ParserError("wevisone_token 检测输出为空")
        if "<|im_end|>" in stripped or "<|endoftext|>" in stripped:
            raise ParserError("wevisone_token 输出包含无法识别或截断的语法")
        if stripped == EMPTY_SENTINEL:
            return ParsedBatchResult(
                mode=self.mode,
                detections=(),
                parser_version=self.version,
            )

        answered_targets: frozenset[str] | None = None
        if stripped.startswith("<ref>"):
            detections, answered_targets = _parse_ref_box_records(stripped, expected_target_names)
        elif stripped.startswith("<|object_ref_start|>"):
            detections = _parse_legacy_token_records(stripped)
        else:
            raise ParserError("wevisone_token 输出包含无法识别或截断的语法")

        return ParsedBatchResult(
            mode=self.mode,
            detections=tuple(detections),
            parser_version=self.version,
            answered_targets=answered_targets,
        )
