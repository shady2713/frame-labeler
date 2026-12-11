"""Strict JSON bounding-box parser (json_bbox profile)."""

from __future__ import annotations

import math
from collections.abc import Sequence

from frame_labeler.inference.parsers.base import (
    ParsedBatchResult,
    ParserError,
    RawDetection,
    strict_json_loads,
    strip_markdown_code_fence,
)

_ALLOWED_RECORD_KEYS = frozenset({"target", "bbox", "confidence"})
_REQUIRED_RECORD_KEYS = frozenset({"target", "bbox"})


class JsonBboxParser:
    """Parse strict JSON arrays of {"target": str, "bbox": [x1, y1, x2, y2]}.

    Rejects malformed JSON, duplicate keys, non-standard JSON constants
    (NaN/Infinity), non-list roots, malformed records, wrong-length bboxes,
    boolean coordinates, null/nested bbox entries, and invalid confidence values.

    String coordinate values and IEEE-754 float overflows (e.g. 1e309) remain in
    RawDetection.bbox so downstream guardrails classify the record as
    INVALID_COORDS (FILTERED_ONLY:INVALID_COORDS), matching Phase 0 fixtures.
    Unknown target names are preserved for downstream UNKNOWN_TARGET auditing.
    """

    profile = "json_bbox"
    mode = "DETECTION"
    version = "json_bbox:v1"

    def parse(self, content: str, expected_target_names: Sequence[str]) -> ParsedBatchResult:
        del expected_target_names  # Target membership is audited in guardrails as UNKNOWN_TARGET.
        if not isinstance(content, str):
            raise ParserError("检测输出必须为字符串")

        stripped = strip_markdown_code_fence(content)
        if not stripped:
            raise ParserError("检测输出为空")

        payload = strict_json_loads(stripped)
        if not isinstance(payload, list):
            raise ParserError("json_bbox 输出必须为 JSON 数组")

        detections: list[RawDetection] = []
        for item in payload:
            if not isinstance(item, dict):
                raise ParserError("检测记录必须为 JSON 对象")
            keys = set(item.keys())
            if not _REQUIRED_RECORD_KEYS.issubset(keys) or not keys.issubset(_ALLOWED_RECORD_KEYS):
                raise ParserError("检测记录仅允许包含 target、bbox 及可选 confidence 字段")

            target = item["target"]
            bbox = item["bbox"]
            if not isinstance(target, str) or not target.strip():
                raise ParserError("检测记录 target 必须为非空字符串")
            if not isinstance(bbox, list) or len(bbox) != 4:
                raise ParserError("检测记录 bbox 必须为长度为 4 的数组")

            for coord in bbox:
                if isinstance(coord, bool):
                    raise ParserError("检测记录 bbox 坐标不允许布尔值")
                if coord is None or isinstance(coord, (dict, list)):
                    raise ParserError("检测记录 bbox 坐标不允许空值或嵌套结构")

            confidence_raw = item.get("confidence")
            confidence: float | None = None
            if confidence_raw is not None:
                if type(confidence_raw) not in (int, float):
                    raise ParserError("检测记录 confidence 必须为有限数值")
                try:
                    parsed_confidence = float(confidence_raw)
                except OverflowError as exc:
                    raise ParserError("检测记录 confidence 必须为有限数值") from exc
                if not math.isfinite(parsed_confidence):
                    raise ParserError("检测记录 confidence 必须为有限数值")
                confidence = parsed_confidence

            detections.append(
                RawDetection(
                    target_name=target.strip(),
                    bbox=(bbox[0], bbox[1], bbox[2], bbox[3]),
                    confidence=confidence,
                )
            )

        return ParsedBatchResult(
            mode=self.mode,
            detections=tuple(detections),
            parser_version=self.version,
        )
