"""Pluggable response parser registry with strict profile/mode validation."""

from __future__ import annotations

from frame_labeler.inference.parsers.base import (
    SUPPORTED_MODES,
    ParsedBatchResult,
    ParseError,
    ParserError,
    RawDetection,
    ResponseParser,
)
from frame_labeler.inference.parsers.json_bbox import JsonBboxParser
from frame_labeler.inference.parsers.json_cls import JsonClassificationParser
from frame_labeler.inference.parsers.wevisone import WeVisOneTokenParser

SUPPORTED_PROFILES: tuple[str, ...] = ("wevisone_token", "json_bbox", "json_cls")

_PARSERS: dict[str, ResponseParser] = {
    "wevisone_token": WeVisOneTokenParser(),
    "json_bbox": JsonBboxParser(),
    "json_cls": JsonClassificationParser(),
}


def register_parser(parser: ResponseParser) -> None:
    """Register or override a parser instance after validating profile and mode."""
    profile = getattr(parser, "profile", None)
    mode = getattr(parser, "mode", None)
    if not isinstance(profile, str) or not profile or profile.strip() != profile:
        raise ParserError(f"无效的解析器标识: {profile!r}")
    if mode not in SUPPORTED_MODES:
        raise ParserError(f"无效的解析模式: {mode!r}")
    _PARSERS[profile] = parser


def list_profiles(mode: str | None = None) -> tuple[str, ...]:
    """List registered parser profile names, optionally filtered by mode."""
    if mode is None:
        return tuple(_PARSERS.keys())
    if mode not in SUPPORTED_MODES:
        raise ParserError(f"不支持的解析模式: {mode}")
    return tuple(parser.profile for parser in _PARSERS.values() if parser.mode == mode)


def default_profile_for_mode(mode: str) -> str:
    """Return the default parser profile for a given endpoint mode."""
    if mode == "DETECTION":
        return "json_bbox"
    if mode == "CLASSIFICATION":
        return "json_cls"
    raise ParserError(f"不支持的解析模式: {mode}")


def get_parser(profile: str, mode: str | None = None) -> ResponseParser:
    """Resolve a registered parser and optionally verify mode compatibility."""
    if not isinstance(profile, str) or profile not in _PARSERS:
        raise ParserError(f"不支持的解析器配置: {profile}")
    parser = _PARSERS[profile]
    if mode is not None:
        if mode not in SUPPORTED_MODES:
            raise ParserError(f"不支持的解析模式: {mode}")
        if parser.mode != mode:
            raise ParserError(
                f"解析器 {profile} 仅支持 {parser.mode} 模式，与 {mode} 模式不兼容"
            )
    return parser


__all__ = [
    "JsonBboxParser",
    "JsonClassificationParser",
    "ParseError",
    "ParsedBatchResult",
    "ParserError",
    "RawDetection",
    "ResponseParser",
    "SUPPORTED_MODES",
    "SUPPORTED_PROFILES",
    "WeVisOneTokenParser",
    "default_profile_for_mode",
    "get_parser",
    "list_profiles",
    "register_parser",
]
