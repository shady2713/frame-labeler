"""Response parser registry."""

from __future__ import annotations

from frame_labeler.inference.parsers.base import (
    JsonClassificationParser,
    ParsedBatchResult,
    ParserError,
    RawDetection,
    ResponseParser,
)
from frame_labeler.inference.parsers.json_bbox import JsonBboxParser

_PARSERS: dict[str, ResponseParser] = {
    "json_bbox": JsonBboxParser(),
    "json_cls": JsonClassificationParser(),
}


def register_parser(parser: ResponseParser) -> None:
    _PARSERS[parser.profile] = parser


def get_parser(profile: str) -> ResponseParser:
    parser = _PARSERS.get(profile)
    if parser is None:
        raise ParserError(f"不支持的解析器配置: {profile}")
    return parser


__all__ = [
    "JsonBboxParser",
    "JsonClassificationParser",
    "ParsedBatchResult",
    "ParserError",
    "RawDetection",
    "ResponseParser",
    "get_parser",
    "register_parser",
]
