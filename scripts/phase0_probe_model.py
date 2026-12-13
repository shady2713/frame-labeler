#!/usr/bin/env python3
"""Probe OpenAI-compatible vision endpoints with Pillow and httpx."""

from __future__ import annotations

import argparse
import base64
import io
import ipaddress
import json
import math
import os
import re
import sys
import time
from collections.abc import Callable
from collections.abc import Set as AbstractSet
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus

import httpx
from PIL import Image, ImageStat

FIXTURE_MANIFEST = Path(__file__).resolve().parents[1] / "tests/fixtures/phase0_model/manifest.json"
GRID_SIZES = {"FULL": 1, "GRID_2X2": 2, "GRID_3X3": 3}
PROFILES = ("wevisone_token", "json_bbox", "json_cls")
IMAGE_FORMATS = ("jpeg", "png")
PRODUCTION_IMAGE_FORMAT = "jpeg"
PRODUCTION_JPEG_QUALITY = 92
TOKEN_TARGET = "<|object_ref_start|>{target}<|object_ref_end|>"
TOKEN_BOX = "<|box_start|>({x1},{y1}),({x2},{y2})<|box_end|>"
_FINITE_NUMBER_PATTERN = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
_NESTED_TOKEN_DELIMITERS = (
    "<|object_ref_start|>",
    "<|object_ref_end|>",
    "<|box_start|>",
    "<|box_end|>",
)
_REF_BOX_NESTED_DELIMITERS = (
    "<ref>",
    "</ref>",
    "<box>",
    "</box>",
    *_NESTED_TOKEN_DELIMITERS,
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
TOKEN_BOX_PATTERN = re.compile(
    r"<\|object_ref_start\|>(?P<target>[^\r\n]+?)<\|object_ref_end\|>\s*"
    r"<\|box_start\|>[ \t]*\([ \t]*(?P<x1>[^,()<>\s]+)[ \t]*,[ \t]*(?P<y1>[^,()<>\s]+)[ \t]*\)"
    r"[ \t]*,[ \t]*"
    r"\([ \t]*(?P<x2>[^,()<>\s]+)[ \t]*,[ \t]*(?P<y2>[^,()<>\s]+)[ \t]*\)[ \t]*<\|box_end\|>"
)
JSON_FENCE = re.compile(
    r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n[ \t]*```", re.DOTALL | re.IGNORECASE
)
_BBOX_REQUIRED_KEYS = frozenset({"target", "bbox"})
_BBOX_ALLOWED_KEYS = frozenset({"target", "bbox", "confidence"})


def _load_production_helpers() -> tuple[
    Callable[..., Any] | None,
    Callable[..., Any] | None,
    Callable[..., Any] | None,
]:
    """Reuse production parsers, prompts, and view preparation when importable."""
    try:
        from frame_labeler.inference.parsers import get_parser
        from frame_labeler.inference.prompts import build_batch_prompt
        from frame_labeler.media.tiling import prepare_view_image

        return get_parser, prepare_view_image, build_batch_prompt
    except ImportError:
        repo_src = Path(__file__).resolve().parents[1] / "src"
        if (repo_src / "frame_labeler").is_dir():
            repo_src_str = str(repo_src)
            if repo_src_str not in sys.path:
                sys.path.insert(0, repo_src_str)
            try:
                from frame_labeler.inference.parsers import get_parser
                from frame_labeler.inference.prompts import build_batch_prompt
                from frame_labeler.media.tiling import prepare_view_image

                return get_parser, prepare_view_image, build_batch_prompt
            except ImportError:
                return None, None, None
        return None, None, None


_PROD_GET_PARSER, _PROD_PREPARE_VIEW_IMAGE, _PROD_BUILD_BATCH_PROMPT = _load_production_helpers()


@dataclass(frozen=True)
class Frame:
    frame_id: str
    path: Path
    expected_blank: bool | None = None
    expected_targets: tuple[str, ...] | None = None
    tags: tuple[str, ...] = ()


@dataclass(frozen=True)
class Tile:
    index: int
    left: int
    top: int
    width: int
    height: int
    is_grid: bool

    @property
    def extent(self) -> tuple[int, int, int, int]:
        return self.left, self.top, self.left + self.width, self.top + self.height


@dataclass(frozen=True)
class BlankThresholds:
    solid_std_max: float = 6.0
    solid_range_max: float = 18.0
    solid_block_std_max: float = 8.0
    black_mean_max: float = 15.0
    black_std_max: float = 12.0
    white_mean_min: float = 245.0
    white_std_max: float = 12.0


@dataclass(frozen=True)
class Guardrails:
    max_box_coverage: float = 0.95
    full_tile_coverage: float = 0.95
    min_box_px: float = 8.0


def require_unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def reject_json_constant(_value: str) -> None:
    raise ValueError("non-standard JSON number")


def strict_json(text: str) -> object:
    return json.loads(
        text, object_pairs_hook=require_unique_keys, parse_constant=reject_json_constant
    )


def load_manifest(path: Path) -> tuple[str, tuple[str, ...], list[Frame]]:
    manifest = strict_json(path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("source") not in ("real", "synthetic"):
        raise ValueError("manifest source must be real or synthetic")
    targets = manifest.get("targets", [])
    entries = manifest.get("frames")
    if not isinstance(targets, list) or not isinstance(entries, list) or not entries:
        raise ValueError("manifest requires a frames list and accepts a targets list")
    frames = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise TypeError("invalid manifest frame")
        frame_id, filename = entry.get("id"), entry.get("file")
        expected_blank, expected_targets = (
            entry.get("expected_blank"),
            entry.get("expected_targets"),
        )
        tags = entry.get("tags", [])
        if (
            not isinstance(frame_id, str)
            or not frame_id
            or not isinstance(filename, str)
            or not filename
        ):
            raise ValueError("invalid manifest frame id or file")
        if expected_blank is not None and type(expected_blank) is not bool:
            raise ValueError("invalid manifest expected_blank")
        if expected_targets is not None and (
            not isinstance(expected_targets, list)
            or not all(isinstance(target, str) for target in expected_targets)
        ):
            raise ValueError("invalid manifest expected_targets")
        if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
            raise ValueError("invalid manifest tags")
        frames.append(
            Frame(
                frame_id,
                path.parent / filename,
                expected_blank,
                None if expected_targets is None else tuple(dict.fromkeys(expected_targets)),
                tuple(tags),
            )
        )
    return manifest["source"], tuple(targets), frames


def resize_to_edge(image: Image.Image, edge: int, *, upscale: bool = False) -> Image.Image:
    longest = max(image.size)
    if edge == 0 or edge == longest or (edge > longest and not upscale):
        return image
    size = tuple(max(1, round(length * edge / longest)) for length in image.size)
    return image.resize(size, Image.Resampling.BILINEAR)


def histogram_percentile(histogram: list[int], percentile: int) -> int:
    """Return the nearest-rank percentile of an 8-bit image histogram."""
    rank = math.ceil(sum(histogram) * percentile / 100)
    count = 0
    for level, frequency in enumerate(histogram):
        count += frequency
        if count >= rank:
            return level
    raise ValueError("empty histogram")


def _is_high_depth_mode(mode: str) -> bool:
    return mode == "F" or mode == "I" or mode.startswith("I;16")


def _normalize_high_depth_to_gray8(image: Image.Image) -> Image.Image:
    """Scale high-bit-depth integer (I;16*/I) and float (F) images cleanly to 8-bit 'L'."""
    mode = image.mode
    if mode == "F":
        lo, hi = image.getextrema()
        if math.isfinite(lo) and math.isfinite(hi):
            if 0.0 <= lo and hi <= 1.0:
                return image.point(lambda v: v * 255.0 + 0.5).convert("L")
            if hi > lo:
                scale = 255.0 / (hi - lo)
                offset = -lo * scale + 0.5
                return image.point(lambda v: v * scale + offset).convert("L")
            return Image.new("L", image.size, max(0, min(255, round(lo))))

        pixels = list(image.getdata())
        finite = [v for v in pixels if math.isfinite(v)]
        if not finite:
            buf = bytes(255 if (not math.isnan(v) and v > 0.0) else 0 for v in pixels)
            return Image.frombytes("L", image.size, buf)
        f_lo, f_hi = min(finite), max(finite)

        def _map_float_pixel(val: float) -> int:
            if math.isnan(val):
                return 0
            if math.isinf(val):
                return 255 if val > 0.0 else 0
            if 0.0 <= f_lo and f_hi <= 1.0:
                return min(255, max(0, round(val * 255.0)))
            if f_hi > f_lo:
                return min(255, max(0, round((val - f_lo) * 255.0 / (f_hi - f_lo))))
            return max(0, min(255, round(f_lo)))

        return Image.frombytes("L", image.size, bytes(_map_float_pixel(v) for v in pixels))

    if mode in ("I", "I;16", "I;16L", "I;16B"):
        im_i = image if mode == "I" else image.convert("I")
        lo_i, hi_i = im_i.getextrema()
        if 0 <= lo_i and hi_i <= 65535:
            scale = 255.0 / 65535.0
            return im_i.point(lambda v: v * scale + 0.5).convert("L")
        if hi_i > lo_i:
            scale = 255.0 / (hi_i - lo_i)
            offset = -lo_i * scale + 0.5
            return im_i.point(lambda v: v * scale + offset).convert("L")
        return Image.new("L", image.size, 0 if lo_i < 0 else 255)

    pixels_i = list(image.getdata())
    lo_i, hi_i = min(pixels_i), max(pixels_i)
    if 0 <= lo_i and hi_i <= 65535:
        scale = 255.0 / 65535.0
        buf = bytes(min(255, max(0, round(v * scale))) for v in pixels_i)
        return Image.frombytes("L", image.size, buf)
    if hi_i > lo_i:
        scale = 255.0 / (hi_i - lo_i)
        buf = bytes(min(255, max(0, round((v - lo_i) * scale))) for v in pixels_i)
        return Image.frombytes("L", image.size, buf)
    return Image.new("L", image.size, 0 if lo_i < 0 else 255)


def blank_metrics(image: Image.Image) -> dict:
    if _is_high_depth_mode(image.mode):
        working = _normalize_high_depth_to_gray8(image)
        gray = resize_to_edge(working, 640, upscale=False)
    else:
        working = image if image.mode in ("RGB", "L") else image.convert("RGB")
        resized = resize_to_edge(working, 640, upscale=False)
        gray = resized if resized.mode == "L" else resized.convert("L")
    histogram = gray.histogram()
    stats = ImageStat.Stat(histogram)
    p01 = histogram_percentile(histogram, 1)
    p99 = histogram_percentile(histogram, 99)
    columns, rows = min(8, gray.width), min(8, gray.height)
    max_block_std = 0.0
    for row in range(rows):
        for column in range(columns):
            block = gray.crop(
                (
                    column * gray.width // columns,
                    row * gray.height // rows,
                    (column + 1) * gray.width // columns,
                    (row + 1) * gray.height // rows,
                )
            )
            max_block_std = max(max_block_std, ImageStat.Stat(block).stddev[0])
    return {
        "size": list(gray.size),
        "luma_mean": stats.mean[0],
        "luma_std": stats.stddev[0],
        "p01": p01,
        "p99": p99,
        "luma_range": p99 - p01,
        "max_block_std": max_block_std,
    }


def blank_reasons(metrics: dict, limits: BlankThresholds) -> list[str]:
    if metrics["max_block_std"] > limits.solid_block_std_max:
        return []
    reasons = []
    mean, std = metrics["luma_mean"], metrics["luma_std"]
    if std <= limits.solid_std_max and metrics["luma_range"] <= limits.solid_range_max:
        reasons.append("SOLID")
    if mean <= limits.black_mean_max and std <= limits.black_std_max:
        reasons.append("BLACK")
    if mean >= limits.white_mean_min and std <= limits.white_std_max:
        reasons.append("WHITE")
    return reasons


def prepare_frames(frames: list[Frame], limits: BlankThresholds) -> tuple[list, dict]:
    prepared = []
    comparison = []
    for frame in frames:
        with Image.open(frame.path) as opened:
            opened.load()
            if _is_high_depth_mode(opened.mode):
                image = _normalize_high_depth_to_gray8(opened).convert("RGB")
            else:
                image = opened.convert("RGB")
        metrics = blank_metrics(image)
        reasons = blank_reasons(metrics, limits)
        comparison.append(
            {
                "frame_id": frame.frame_id,
                "file": frame.path.name,
                "tags": frame.tags,
                "expected_blank": frame.expected_blank,
                "filter_off": "RETAINED",
                "filter_on": "SKIPPED_BLANK" if reasons else "RETAINED",
                "reasons": reasons,
                "metrics": metrics,
            }
        )
        prepared.append((frame, image, bool(reasons)))

    cohorts = {}
    for name, expected in (("blank_intercept", True), ("valid_retained", False)):
        rows = [row for row in comparison if row["expected_blank"] is expected]
        cohorts[name] = {
            "total": len(rows),
            "off": sum((row["filter_off"] == "SKIPPED_BLANK") == expected for row in rows),
            "on": sum((row["filter_on"] == "SKIPPED_BLANK") == expected for row in rows),
        }
    for cohort in cohorts.values():
        for mode in ("off", "on"):
            cohort[f"{mode}_rate"] = cohort[mode] / cohort["total"] if cohort["total"] else None
    return prepared, {"frames": comparison, "cohorts": cohorts}


def make_tiles(width: int, height: int, mode: str, overlap: float = 0.15) -> list[Tile]:
    count = GRID_SIZES[mode]
    if count == 1:
        return [Tile(0, 0, 0, width, height, False)]
    denominator = count - (count - 1) * overlap
    tw = min(width, math.ceil(width / denominator))
    th = min(height, math.ceil(height / denominator))
    stride_x, stride_y = (width - tw) / (count - 1), (height - th) / (count - 1)
    return [
        Tile(
            row * count + column,
            min(width - tw, max(0, round(column * stride_x))),
            min(height - th, max(0, round(row * stride_y))),
            tw,
            th,
            True,
        )
        for row in range(count)
        for column in range(count)
    ]


def prepare_sent_view(image: Image.Image, tile: Tile, max_image_edge: int) -> Image.Image:
    """Prepare a cropped and optionally downscaled view matching production tiling."""
    if _PROD_PREPARE_VIEW_IMAGE is not None:
        sent_image, _, _ = _PROD_PREPARE_VIEW_IMAGE(image, tile, max_image_edge=max_image_edge)
        return sent_image
    return resize_to_edge(image.crop(tile.extent), max_image_edge)


def make_image_url(
    image: Image.Image,
    *,
    image_format: str = PRODUCTION_IMAGE_FORMAT,
    jpeg_quality: int = PRODUCTION_JPEG_QUALITY,
) -> str:
    fmt = image_format.lower()
    buffer = io.BytesIO()
    if fmt == "jpeg":
        rgb_image = image if image.mode == "RGB" else image.convert("RGB")
        rgb_image.save(buffer, format="JPEG", quality=jpeg_quality)
        return "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")
    if fmt == "png":
        image.save(buffer, "PNG", compress_level=1)
        return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")
    raise ValueError(f"unsupported image format: {image_format!r}")


def make_prompt(profile: str, targets: list[str], coord_space: str) -> str:
    if _PROD_BUILD_BATCH_PROMPT is not None:
        mode = "CLASSIFICATION" if profile == "json_cls" else "DETECTION"
        return _PROD_BUILD_BATCH_PROMPT(
            [{"name": name} for name in targets],
            mode=mode,
            parser_profile=profile,
            coord_space=coord_space,
        )
    if coord_space not in ("normalized", "pixels"):
        raise ValueError(f"不支持的坐标空间: {coord_space}")
    target_list = json.dumps(targets, ensure_ascii=False)
    if profile == "json_cls":
        return (
            f"Targets: {target_list}\n"
            "Return only one JSON object mapping every listed target name to true or false, "
            "using the exact target names with no omissions or extra keys."
        )
    if profile == "wevisone_token":
        if coord_space == "pixels":
            raise ValueError("wevisone_token 仅支持归一化坐标 (normalized)，不支持 pixels 坐标空间")
        desc = ". ".join(targets)
        if desc:
            desc += "."
        return f"Locate all the instances that match the following description: {desc}"
    units = "normalized to 0-1000" if coord_space == "normalized" else "in sent-image pixels"
    prompt = (
        f"Targets: {target_list}\n"
        "Locate all instances of the listed targets in this image. "
        "Use the exact target names and [x1, y1, x2, y2] top-left, "
        f"bottom-right coordinates {units}. "
    )
    return prompt + (
        'Return only a JSON array of {"target": "<exact_name>", "bbox": [x1, y1, x2, y2]} '
        "objects, or [] when no listed targets are present."
    )


def make_payload(model: str, image_url: str, prompt: str, max_tokens: int) -> dict:
    return {
        "model": model,
        "temperature": 0,
        "max_tokens": max_tokens,
        "stream": False,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": image_url}},
                    {"type": "text", "text": prompt},
                ],
            }
        ],
    }


def _parse_token_coord(raw: str) -> float:
    if not _FINITE_NUMBER_PATTERN.fullmatch(raw):
        raise ValueError(f"invalid token coordinate: {raw!r}")
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError(f"non-finite token coordinate: {raw!r}")
    return value


def _parse_response_standalone_with_answered(
    content: str, profile: str, targets: list[str]
) -> tuple[
    list[tuple[str, tuple[object, object, object, object], float | None]] | dict[str, bool],
    frozenset[str] | None,
]:
    if not isinstance(content, str):
        raise ValueError("response content must be a string")
    stripped = content.strip()
    if profile == "wevisone_token":
        if not stripped:
            raise ValueError("empty token response")
        if stripped == "None":
            return [], None
        records: list[tuple[str, tuple[object, object, object, object], float | None]] = []
        if stripped.startswith("<ref>"):
            expected_set = {str(name).strip() for name in targets if str(name).strip()}
            positive_targets: set[str] = set()
            absent_targets: set[str] = set()
            position = 0
            length = len(stripped)
            while position < length:
                match = _REF_BOX_RECORD_PATTERN.match(stripped, position)
                if match is None:
                    raise ValueError("unrecognized ref/box token syntax")
                raw_target = match["target"]
                if any(delimiter in raw_target for delimiter in _REF_BOX_NESTED_DELIMITERS):
                    raise ValueError("nested delimiter in ref target")
                target_name = raw_target.strip()
                if not target_name:
                    raise ValueError("empty ref target")
                raw_body = match["body"]
                if any(delimiter in raw_body for delimiter in _REF_BOX_NESTED_DELIMITERS):
                    raise ValueError("nested delimiter in box body")
                body = raw_body.strip()
                if not body:
                    raise ValueError("empty box body")
                if body.lower() == "none":
                    if expected_set and target_name not in expected_set:
                        raise ValueError(f"unknown target in none box: {target_name!r}")
                    if target_name in positive_targets:
                        raise ValueError(
                            f"contradictory ref/box answer for target: {target_name!r}"
                        )
                    absent_targets.add(target_name)
                else:
                    if target_name in absent_targets:
                        raise ValueError(
                            f"contradictory ref/box answer for target: {target_name!r}"
                        )
                    bpos = 0
                    blen = len(body)
                    while bpos < blen:
                        qmatch = _REF_BOX_QUAD_PATTERN.match(body, bpos)
                        if qmatch is None:
                            raise ValueError("invalid ref/box coordinates")
                        coords = (
                            _parse_token_coord(qmatch["x1"]),
                            _parse_token_coord(qmatch["y1"]),
                            _parse_token_coord(qmatch["x2"]),
                            _parse_token_coord(qmatch["y2"]),
                        )
                        records.append((target_name, coords, None))
                        bpos = qmatch.end()
                        while bpos < blen and body[bpos].isspace():
                            bpos += 1
                        if bpos < blen:
                            if body[bpos] != ",":
                                raise ValueError("missing comma between ref/box quads")
                            bpos += 1
                            while bpos < blen and body[bpos].isspace():
                                bpos += 1
                            if bpos >= blen:
                                raise ValueError("trailing comma in ref/box quads")
                    positive_targets.add(target_name)
                position = match.end()
                while position < length and stripped[position].isspace():
                    position += 1
                if position < length and stripped[position] == ",":
                    position += 1
                    while position < length and stripped[position].isspace():
                        position += 1
                    if position >= length:
                        raise ValueError("trailing comma in ref/box records")
            return records, frozenset(positive_targets | absent_targets)
        if not stripped.startswith("<|object_ref_start|>"):
            raise ValueError("unrecognized token syntax")
        position = 0
        while position < len(stripped):
            match = TOKEN_BOX_PATTERN.match(stripped, position)
            if match is None:
                raise ValueError("unrecognized token syntax")
            raw_target = match["target"]
            if any(delimiter in raw_target for delimiter in _NESTED_TOKEN_DELIMITERS):
                raise ValueError("nested delimiter in token target")
            target_name = raw_target.strip()
            if not target_name:
                raise ValueError("empty token target")
            coords = (
                _parse_token_coord(match["x1"]),
                _parse_token_coord(match["y1"]),
                _parse_token_coord(match["x2"]),
                _parse_token_coord(match["y2"]),
            )
            records.append((target_name, coords, None))
            position = match.end()
            while position < len(stripped) and stripped[position].isspace():
                position += 1
        if not records:
            raise ValueError("empty token response")
        return records, None

    if profile not in ("json_bbox", "json_cls"):
        raise ValueError(f"unsupported profile: {profile!r}")

    fenced = JSON_FENCE.fullmatch(stripped)
    body = fenced[1].strip() if fenced else stripped
    if not body:
        raise ValueError("empty JSON response")
    result = strict_json(body)
    if profile == "json_cls":
        expected_ordered = list(dict.fromkeys(str(name) for name in targets))
        if (
            not isinstance(result, dict)
            or set(result.keys()) != set(expected_ordered)
            or not all(type(value) is bool for value in result.values())
        ):
            raise ValueError("classification requires one boolean per target")
        return {name: result[name] for name in expected_ordered}, None

    if not isinstance(result, list):
        raise ValueError("bounding box response must be a list")
    records = []
    for record in result:
        if not isinstance(record, dict):
            raise ValueError("bounding box record must be an object")
        keys = set(record.keys())
        if not _BBOX_REQUIRED_KEYS.issubset(keys) or not keys.issubset(_BBOX_ALLOWED_KEYS):
            raise ValueError("bounding box record requires target, bbox, and optional confidence")
        target, bbox = record["target"], record["bbox"]
        if (
            not isinstance(target, str)
            or not target.strip()
            or not isinstance(bbox, list)
            or len(bbox) != 4
        ):
            raise ValueError("invalid bounding box record")
        for coord in bbox:
            if isinstance(coord, bool) or coord is None or isinstance(coord, (dict, list)):
                raise ValueError("invalid bounding box coordinate type")
        confidence_raw = record.get("confidence")
        confidence: float | None = None
        if confidence_raw is not None:
            if type(confidence_raw) not in (int, float):
                raise ValueError("confidence must be a finite number")
            try:
                parsed_confidence = float(confidence_raw)
            except OverflowError as exc:
                raise ValueError("confidence must be a finite number") from exc
            if not math.isfinite(parsed_confidence):
                raise ValueError("confidence must be a finite number")
            confidence = parsed_confidence
        records.append((target.strip(), (bbox[0], bbox[1], bbox[2], bbox[3]), confidence))
    return records, None


def _parse_response_standalone(
    content: str, profile: str, targets: list[str]
) -> list[tuple[str, tuple[object, object, object, object], float | None]] | dict[str, bool]:
    parsed, _answered = _parse_response_standalone_with_answered(content, profile, targets)
    return parsed


def _parse_response_with_answered(
    content: str, profile: str, targets: list[str]
) -> tuple[
    list[tuple[str, tuple[object, object, object, object], float | None]] | dict[str, bool],
    frozenset[str] | None,
]:
    if _PROD_GET_PARSER is not None:
        parser = _PROD_GET_PARSER(profile)
        parsed = parser.parse(content, targets)
        if parsed.mode == "CLASSIFICATION":
            return dict(parsed.classifications or {}), None
        return (
            [(det.target_name, det.bbox, det.confidence) for det in parsed.detections],
            parsed.answered_targets,
        )
    return _parse_response_standalone_with_answered(content, profile, targets)


def parse_response(
    content: str, profile: str, targets: list[str]
) -> list[tuple[str, tuple[object, object, object, object], float | None]] | dict[str, bool]:
    """Parse model content using production parsers when importable, else standalone parity."""
    parsed, _answered = _parse_response_with_answered(content, profile, targets)
    return parsed


def parse_content(content: str, profile: str, targets: list[str]) -> list | dict:
    parsed = parse_response(content, profile, targets)
    if isinstance(parsed, dict):
        return parsed
    return [(target, bbox) for target, bbox, _confidence in parsed]


def map_coordinates(
    coordinates: list | tuple,
    tile: Tile,
    sent_size: tuple[int, int],
    frame_size: tuple[int, int],
    coord_space: str,
) -> tuple[tuple[float, ...], tuple[float, ...]] | None:
    sent_w, sent_h = (1000, 1000) if coord_space == "normalized" else sent_size
    local = []
    for value, axis_extent, tile_extent in zip(
        coordinates,
        (sent_w, sent_h, sent_w, sent_h),
        (tile.width, tile.height, tile.width, tile.height),
    ):
        # The pixel-space tolerance is the normalized 5% tolerance on each axis.
        if type(value) not in (int, float):
            return None
        try:
            num = float(value)
        except OverflowError:
            return None
        if not math.isfinite(num) or not -0.05 * axis_extent <= num <= 1.05 * axis_extent:
            return None
        clipped = min(max(num, 0.0), axis_extent)
        local.append(clipped * tile_extent / axis_extent)
    if local[2] <= local[0] or local[3] <= local[1]:
        return None

    width, height = frame_size
    mapped = tuple(
        min(max(value + offset, 0), upper)
        for value, offset, upper in zip(
            local, (tile.left, tile.top, tile.left, tile.top), (width, height, width, height)
        )
    )
    return tuple(local), mapped


def at_least(value: float, threshold: float) -> bool:
    # Inverse scaling and subtraction can move an exact boundary by a few ULPs.
    return value >= threshold or math.isclose(value, threshold, rel_tol=1e-12)


def filter_detection(
    target: str,
    coordinates: list | tuple,
    targets: list[str],
    tile: Tile,
    sent_size: tuple[int, int],
    frame_size: tuple[int, int],
    coord_space: str,
    limits: Guardrails,
    confidence: float | None = None,
) -> dict:
    detection = {
        "target": target,
        "bbox": None,
        "confidence": confidence,
        "touches_tile_edge": False,
        "filtered_reason": None,
    }
    if target not in targets:
        detection["filtered_reason"] = "UNKNOWN_TARGET"
        return detection
    mapped = map_coordinates(coordinates, tile, sent_size, frame_size, coord_space)
    if mapped is None:
        detection["filtered_reason"] = "INVALID_COORDS"
        return detection

    (x1, y1, x2, y2), bbox = mapped
    bw, bh = x2 - x1, y2 - y1
    width, height = frame_size
    detection["bbox"] = bbox
    detection["touches_tile_edge"] = tile.is_grid and (
        (tile.left > 0 and x1 <= 2)
        or (tile.top > 0 and y1 <= 2)
        or (tile.left + tile.width < width and tile.width - x2 <= 2)
        or (tile.top + tile.height < height and tile.height - y2 <= 2)
    )
    if at_least(bw, width * limits.max_box_coverage) and at_least(
        bh, height * limits.max_box_coverage
    ):
        detection["filtered_reason"] = "FULL_IMAGE_BOX"
    elif (
        tile.is_grid
        and limits.full_tile_coverage > 0
        and at_least(bw, tile.width * limits.full_tile_coverage)
        and at_least(bh, tile.height * limits.full_tile_coverage)
    ):
        detection["filtered_reason"] = "FULL_TILE_BOX"
    elif not at_least(bw, limits.min_box_px) or not at_least(bh, limits.min_box_px):
        detection["filtered_reason"] = "TOO_SMALL"
    return detection


def judgment(status: str, reason: str | None = None) -> dict:
    return {"status": status, "reason": reason}


def detection_judgments(
    detections: list[dict],
    targets: list[str],
    exhaustive: bool,
    *,
    answered_targets: AbstractSet[str] | None = None,
) -> dict:
    unknown_target = any(box["filtered_reason"] == "UNKNOWN_TARGET" for box in detections)
    result = {}
    for target in targets:
        reasons = {box["filtered_reason"] for box in detections if box["target"] == target}
        if None in reasons:
            has_extra_filtered = any(r is not None for r in reasons)
            reason_val = "HAS_FILTERED_EXTRA" if has_extra_filtered else None
            result[target] = judgment("POSITIVE", reason_val)
        elif reasons:
            result[target] = judgment("UNJUDGED", "FILTERED_ONLY:" + ",".join(sorted(reasons)))
        elif unknown_target:
            result[target] = judgment("UNJUDGED", "UNKNOWN_TARGET")
        elif answered_targets is not None and target not in answered_targets:
            result[target] = judgment("UNJUDGED", "OMITTED_TARGET")
        elif exhaustive:
            result[target] = judgment("NEGATIVE")
        else:
            result[target] = judgment("UNJUDGED", "UNCONFIRMED_EXHAUSTIVENESS")
    return result


def decode_response(status: int, raw: object) -> tuple[str | None, str | None, str | None]:
    """Return finish reason, assistant content and a stable error code."""
    choices = raw.get("choices") if isinstance(raw, dict) else None
    first = choices[0] if isinstance(choices, list) and choices else None
    finish = first.get("finish_reason") if isinstance(first, dict) else None
    reason = finish if isinstance(finish, str) else None
    if status != 200:
        if 500 <= status <= 599:
            return reason, None, "HTTP_5XX"
        return reason, None, f"HTTP_{status}"
    if not isinstance(first, dict):
        return reason, None, "INVALID_RESPONSE"
    if finish != "stop":
        error = {"length": "TRUNCATED", "content_filter": "CONTENT_FILTER"}.get(
            reason, "INVALID_FINISH_REASON"
        )
        return reason, None, error
    message = first.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str):
        return reason, None, "PARSE_ERROR"
    return reason, content, None


def request_once(client: httpx.Client, url: str, body: bytes) -> tuple[dict, str | None]:
    attempt = {
        "elapsed_seconds": 0.0,
        "attempted_upload_bytes": len(body),
        "upload_bytes": 0,
        "http_status": None,
        "finish_reason": None,
        "raw_response": None,
        "error": None,
    }
    start = time.perf_counter()
    try:
        response = client.post(url, content=body)
    except httpx.TimeoutException:
        attempt["error"] = "TIMEOUT"
        return attempt, None
    except httpx.RequestError:
        attempt["error"] = "TRANSPORT_ERROR"
        return attempt, None
    finally:
        attempt["elapsed_seconds"] = time.perf_counter() - start

    raw = response.text
    try:
        raw = strict_json(raw)
    except (ValueError, RecursionError):
        pass
    finish, content, error = decode_response(response.status_code, raw)
    attempt.update(
        http_status=response.status_code,
        finish_reason=finish,
        raw_response=raw,
        error=error,
        upload_bytes=len(body),
    )
    return attempt, content


def probe_batch(
    client: httpx.Client,
    url: str,
    image_url: str,
    targets: list[str],
    tile: Tile,
    sent_size: tuple[int, int],
    frame_size: tuple[int, int],
    args: argparse.Namespace,
    limits: Guardrails,
    exhaustive: bool,
) -> dict:
    prompt = make_prompt(args.profile, targets, args.coord_space)
    payload = make_payload(args.model, image_url, prompt, args.max_tokens)
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    attempts = []
    for _ in range(args.retries + 1):
        attempt, content = request_once(client, url, body)
        attempts.append(attempt)
        if attempt["error"] is not None:
            continue
        try:
            parsed, answered_targets = _parse_response_with_answered(
                content, args.profile, targets
            )
        except (TypeError, ValueError, RecursionError):
            attempt["error"] = "PARSE_ERROR"
            continue

        if isinstance(parsed, dict):
            judgments = {
                target: judgment("POSITIVE" if present else "NEGATIVE")
                for target, present in parsed.items()
            }
            detections = []
        else:
            detections = [
                filter_detection(
                    target,
                    bbox,
                    targets,
                    tile,
                    sent_size,
                    frame_size,
                    args.coord_space,
                    limits,
                    confidence=confidence,
                )
                for target, bbox, confidence in parsed
            ]
            judgments = detection_judgments(
                detections, targets, exhaustive, answered_targets=answered_targets
            )
        return {
            "error": None,
            "attempts": attempts,
            "judgments": judgments,
            "detections": detections,
        }

    error = attempts[-1]["error"]
    return {
        "error": error,
        "attempts": attempts,
        "judgments": {target: judgment("UNJUDGED", error) for target in targets},
        "detections": [],
    }


def aggregate_frame(targets: tuple[str, ...], view_count: int, batches: list[dict]) -> dict:
    states = {target: [] for target in targets}
    for batch in batches:
        for target, view in batch["judgments"].items():
            states[target].append(view["status"])
    result = {}
    for target, views in states.items():
        positive = "POSITIVE" in views
        negative = views.count("NEGATIVE")
        judged = views.count("POSITIVE") + negative
        if positive:
            status, label = "PRESENT", 1
        elif negative == view_count:
            status, label = "ABSENT", 0
        else:
            status, label = "UNJUDGED", None
        result[target] = {
            "status": status,
            "label": label,
            "partial_coverage": positive and judged < view_count,
        }
    return result


def check_frame(
    client: httpx.Client,
    url: str,
    image: Image.Image,
    targets: tuple[str, ...],
    mode: str,
    batch_size: int,
    args: argparse.Namespace,
    limits: Guardrails,
    exhaustive: bool,
) -> dict:
    batches = []
    tiles = make_tiles(*image.size, mode, args.overlap)
    image_format = getattr(args, "image_format", PRODUCTION_IMAGE_FORMAT)
    for tile in tiles:
        sent = prepare_sent_view(image, tile, args.max_image_edge)
        image_url = make_image_url(sent, image_format=image_format)
        for index, start in enumerate(range(0, len(targets), batch_size)):
            selected = list(targets[start : start + batch_size])
            batch = probe_batch(
                client,
                url,
                image_url,
                selected,
                tile,
                sent.size,
                image.size,
                args,
                limits,
                exhaustive,
            )
            batch.update(
                tile_index=tile.index,
                tile_extent=tile.extent,
                sent_size=sent.size,
                batch_index=index,
                targets=selected,
            )
            batches.append(batch)

    judgments = aggregate_frame(targets, len(tiles), batches)
    return {
        "status": "COMPLETED" if all(batch["error"] is None for batch in batches) else "FAILED",
        "fully_judged": all(
            item["status"] != "UNJUDGED" and not item["partial_coverage"]
            for item in judgments.values()
        ),
        "judgments": judgments,
        "batches": batches,
    }


def latency_percentile(sorted_values: list[float], p: float) -> float | None:
    if not sorted_values:
        return None
    index = p * (len(sorted_values) - 1)
    lower, upper = math.floor(index), math.ceil(index)
    return sorted_values[lower] + (sorted_values[upper] - sorted_values[lower]) * (index - lower)


def run_scenario(
    client: httpx.Client,
    url: str,
    prepared: list,
    targets: tuple[str, ...],
    mode: str,
    batch_size: int,
    args: argparse.Namespace,
    limits: Guardrails,
    exhaustive: bool,
) -> dict:
    frames = []
    expected_hits = observed_hits = 0
    start = time.perf_counter()
    for frame, image, is_blank in prepared:
        if args.blank_filter and is_blank:
            result = {
                "status": "SKIPPED_BLANK",
                "fully_judged": False,
                "batches": [],
                "judgments": aggregate_frame(targets, GRID_SIZES[mode] ** 2, []),
            }
        else:
            result = check_frame(
                client, url, image, targets, mode, batch_size, args, limits, exhaustive
            )
        result.update(
            frame_id=frame.frame_id, frame_size=image.size, expected_targets=frame.expected_targets
        )
        frames.append(result)
        if frame.expected_targets is not None:
            selected_truth = set(targets).intersection(frame.expected_targets)
            expected_hits += len(selected_truth)
            observed_hits += sum(
                result["judgments"][target]["label"] == 1 for target in selected_truth
            )
    elapsed = time.perf_counter() - start

    attempts = [
        attempt for frame in frames for batch in frame["batches"] for attempt in batch["attempts"]
    ]
    latencies = sorted(attempt["elapsed_seconds"] for attempt in attempts)
    completed = sum(frame["status"] == "COMPLETED" for frame in frames)
    upload_bytes = sum(attempt["upload_bytes"] for attempt in attempts)
    return {
        "tile_mode": mode,
        "batch_size": batch_size,
        "frames": frames,
        "metrics": {
            "elapsed_seconds": elapsed,
            "requests_attempted": len(attempts),
            "frames_completed": completed,
            "frames_fully_judged": sum(frame["fully_judged"] for frame in frames),
            "frames_failed": sum(frame["status"] == "FAILED" for frame in frames),
            "frames_skipped_blank": sum(frame["status"] == "SKIPPED_BLANK" for frame in frames),
            "completed_frames_per_minute": completed * 60 / elapsed,
            "request_latency_p50_seconds": latency_percentile(latencies, 0.50),
            "request_latency_p95_seconds": latency_percentile(latencies, 0.95),
            "upload_bytes": upload_bytes,
            "attempted_upload_bytes": sum(
                attempt["attempted_upload_bytes"] for attempt in attempts
            ),
            "upload_bandwidth_mb_s": upload_bytes / 1_000_000 / elapsed,
            "annotated_positive_targets": expected_hits,
            "observed_positive_targets": observed_hits,
            "annotated_target_recall": observed_hits / expected_hits if expected_hits else None,
        },
    }


def mock_transport(profile: str) -> httpx.MockTransport:
    def empty_response(request: httpx.Request) -> httpx.Response:
        if profile == "json_cls":
            prompt = json.loads(request.content)["messages"][0]["content"][1]["text"]
            selected_targets = json.loads(prompt.splitlines()[0].removeprefix("Targets: "))
            content = json.dumps(dict.fromkeys(selected_targets, False))
        else:
            content = "None" if profile == "wevisone_token" else "[]"
        return httpx.Response(
            200, json={"choices": [{"finish_reason": "stop", "message": {"content": content}}]}
        )

    return httpx.MockTransport(empty_response)


def redact_report(report: object, api_key: str | None) -> object:
    pattern = None
    if api_key:
        variants = {
            api_key,
            quote(api_key, safe=""),
            quote_plus(api_key),
            json.dumps(api_key, ensure_ascii=True)[1:-1],
        }
        pattern = re.compile(
            "|".join(re.escape(value) for value in sorted(variants, key=len, reverse=True))
        )

    def scrub(value: object, redact_keys: bool = False) -> object:
        if isinstance(value, dict):
            return {
                scrub(key) if redact_keys else key: scrub(
                    item, redact_keys or key in ("raw_response", "judgments")
                )
                for key, item in value.items()
            }
        if isinstance(value, (list, tuple)):
            return [scrub(item, redact_keys) for item in value]
        if isinstance(value, float) and not math.isfinite(value):
            return str(value)
        if isinstance(value, str) and pattern:
            return pattern.sub("[REDACTED]", value)
        return value

    return scrub(report)


def md_cell(value: object) -> str:
    return escape(str(value)).replace("|", r"\|").replace("\r", " ").replace("\n", " ")


def md_number(value: float | None) -> str:
    return "N/A" if value is None else f"{value:.6g}"


def markdown_report(report: dict) -> str:
    cfg = report["configuration"]
    lines = [
        "# Phase 0 model probe",
        "",
        f'verification_status: "{report["verification_status"]}"',
        "",
        f"- Run time (UTC) — {report['generated_at']}",
        f"- Endpoint — {md_cell(cfg['endpoint'])}",
        f"- Model — {md_cell(cfg['model'])}",
        f"- Model version — {md_cell(cfg['model_version'])}",
        f"- vLLM version — {md_cell(cfg['server_version'])}",
        f"- vLLM APC / cache state — {cfg['apc']} / {cfg['cache_state']}",
        f"- Parser / coordinates — {cfg['profile']} / {cfg['coord_space']}",
        f"- Parser backend — {md_cell(cfg['parser_backend'])}",
        (
            f"- Sent image encoding — {cfg['sent_image_format']} ({cfg['sent_image_mime_type']}, "
            f"quality={cfg['jpeg_quality']}, "
            f"matches_production_encoding={cfg['matches_production_encoding']})"
            if cfg["image_format"] == "jpeg"
            else (
                f"- Sent image encoding — {cfg['sent_image_format']} "
                f"({cfg['sent_image_mime_type']}, "
                f"matches_production_encoding={cfg['matches_production_encoding']})"
            )
        ),
        *(
            [f"- Production encoding deviation — {md_cell(cfg['production_deviation'])}"]
            if cfg.get("production_deviation")
            else []
        ),
        f"- Treat detection responses as exhaustive — {cfg['exhaustive_detection']}",
        f"- Bad-frame filter during requests — {cfg['blank_filter']}",
        "",
        "## Throughput and target recall",
        "",
        (
            "| View | Batch size | Completed / fully judged | Attempts | Frames/min | "
            "HTTP P50 (s) | HTTP P95 (s) | Upload bytes | Upload MB/s | Annotated target recall |"
        ),
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for scenario in report["scenarios"]:
        metrics = scenario["metrics"]
        cells = [
            scenario["tile_mode"],
            scenario["batch_size"],
            f"{metrics['frames_completed']} / {metrics['frames_fully_judged']}",
            metrics["requests_attempted"],
            md_number(metrics["completed_frames_per_minute"]),
            md_number(metrics["request_latency_p50_seconds"]),
            md_number(metrics["request_latency_p95_seconds"]),
            metrics["upload_bytes"],
            md_number(metrics["upload_bandwidth_mb_s"]),
            md_number(metrics["annotated_target_recall"]),
        ]
        lines.append("| " + " | ".join(map(str, cells)) + " |")
    lines += [
        "",
        report["measurement_notes"],
        "",
        "## Bad-frame filter comparison",
        "",
        "| Cohort | Filter off | Filter on |",
        "| --- | ---: | ---: |",
    ]
    comparison = report["blank_filter_comparison"]
    for label, cohort in comparison["cohorts"].items():
        total = cohort["total"]
        off = f"{cohort['off']}/{total} ({cohort['off_rate']:.1%})" if total else "N/A"
        on = f"{cohort['on']}/{total} ({cohort['on_rate']:.1%})" if total else "N/A"
        lines.append(f"| {label} | {off} | {on} |")

    lines += [
        "",
        (
            "| Frame | Expected blank | Filter off | Filter on | Reasons | "
            "luma_mean | luma_std | p99 – p01 | max_block_std |"
        ),
        "| --- | --- | --- | --- | --- | ---: | ---: | ---: | ---: |",
    ]
    for frame in comparison["frames"]:
        metrics = frame["metrics"]
        cells = [
            md_cell(frame["frame_id"]),
            md_cell(frame["expected_blank"]),
            frame["filter_off"],
            frame["filter_on"],
            ", ".join(frame["reasons"]),
            md_number(metrics["luma_mean"]),
            md_number(metrics["luma_std"]),
            metrics["luma_range"],
            md_number(metrics["max_block_std"]),
        ]
        lines.append("| " + " | ".join(map(str, cells)) + " |")
    lines += [
        "",
        "See the companion JSON report for the full settings, per-request responses and judgments.",
        "",
    ]
    return "\n".join(lines)


def endpoint_url(base_url: str) -> tuple[str, bool]:
    try:
        url = httpx.URL(base_url)
    except (httpx.InvalidURL, ValueError):
        raise ValueError("invalid OpenAI base URL") from None
    if (
        url.scheme not in ("http", "https")
        or not url.host
        or url.userinfo
        or url.query
        or url.fragment
    ):
        raise ValueError("base URL must be HTTP(S) without credentials, query or fragment")
    url = url.copy_with(path=url.path.rstrip("/") + "/chat/completions")
    host = url.host.rstrip(".").lower()
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host == "localhost"
    return str(url), loopback


def arguments() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Phase 0 OpenAI vision probe. Defaults to an in-process synthetic no-hit model."
        ),
    )
    parser.add_argument(
        "images", nargs="*", type=Path, help="real input images, in measurement order"
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        help="JSON with source (real/synthetic), targets, and frames (id, file, optional truth)",
    )
    parser.add_argument("--target", action="append", help="target name; repeat for each target")
    parser.add_argument("--base-url", help="OpenAI API root, e.g. http://host:8000/v1")
    parser.add_argument("--model", default="tencent/WeVisOne-VL-4B")
    parser.add_argument("--api-key-env", help="environment variable containing the bearer token")
    parser.add_argument(
        "--synthetic", action="store_true", help="flag a fake endpoint or synthetic inputs"
    )
    parser.add_argument("--profile", choices=PROFILES, default="wevisone_token")
    parser.add_argument("--coord-space", choices=("normalized", "pixels"), default="normalized")
    parser.add_argument(
        "--assume-exhaustive",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "assume complete detection lists for this experiment "
            "(default for loopback and built-in mocks)"
        ),
    )
    parser.add_argument(
        "--tile-mode", action="append", choices=GRID_SIZES, help="repeat to compare modes"
    )
    parser.add_argument(
        "--batch-size", type=int, action="append", help="repeat to compare batch sizes"
    )
    parser.add_argument("--overlap", type=float, default=0.15)
    parser.add_argument(
        "--max-image-edge", type=int, default=0, help="0 sends original view dimensions"
    )
    parser.add_argument(
        "--image-format",
        choices=IMAGE_FORMATS,
        default=PRODUCTION_IMAGE_FORMAT,
        help=(
            "sent view image encoding (default: jpeg quality=92 matching production; "
            "png is an explicit lossless opt-in deviation recorded in the report)"
        ),
    )
    parser.add_argument("--max-tokens", type=int, default=2048)
    parser.add_argument("--timeout", type=float, default=60)
    parser.add_argument(
        "--retries", type=int, default=0, help="additional attempts per failed batch"
    )
    parser.add_argument("--model-version")
    parser.add_argument("--server-version", help="deployed vLLM version")
    parser.add_argument(
        "--apc", choices=("on", "off", "unknown"), default="unknown", help="reported APC setting"
    )
    parser.add_argument("--cache-state", choices=("cold", "warm", "unknown"), default="unknown")
    parser.add_argument("--blank-filter", action=argparse.BooleanOptionalAction, default=True)
    for name, default in asdict(BlankThresholds()).items():
        parser.add_argument("--" + name.replace("_", "-"), type=float, default=default)
    for name, default in asdict(Guardrails()).items():
        parser.add_argument("--" + name.replace("_", "-"), type=float, default=default)
    parser.add_argument("--output-prefix", type=Path, default=Path("phase0_model_probe"))
    return parser


def validate_settings(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    if (
        args.max_image_edge < 0
        or args.max_tokens < 1
        or args.retries < 0
        or not math.isfinite(args.timeout)
        or args.timeout <= 0
        or not 0 <= args.overlap <= 0.4
    ):
        parser.error("invalid image edge, token limit, retries, timeout or overlap")
    if (
        not 0 < args.max_box_coverage <= 1
        or not 0 <= args.full_tile_coverage <= 1
        or not math.isfinite(args.min_box_px)
        or args.min_box_px < 0
    ):
        parser.error("invalid guardrail thresholds")
    if any(not 0 <= getattr(args, name) <= 255 for name in asdict(BlankThresholds())):
        parser.error("bad-frame thresholds must be in [0, 255]")
    if args.batch_size and min(args.batch_size) < 1:
        parser.error("batch sizes must be positive")
    if args.images and args.manifest:
        parser.error("choose positional images or --manifest")
    if args.api_key_env and args.base_url is None:
        parser.error("--api-key-env requires --base-url")
    if args.profile == "wevisone_token" and args.coord_space == "pixels":
        parser.error("wevisone_token 仅支持归一化坐标 (normalized)，不支持 pixels 坐标空间")


def main(argv: list[str] | None = None) -> int:
    parser = arguments()
    args = parser.parse_args(argv)
    validate_settings(args, parser)
    api_key = os.environ.get(args.api_key_env) if args.api_key_env else None
    if args.api_key_env and (not api_key or not re.fullmatch(r"[!-~]+", api_key)):
        parser.error("configured API key environment variable is empty or invalid")

    try:
        if args.images:
            source, manifest_targets = "real", ()
            frames = [Frame(str(index), path) for index, path in enumerate(args.images, start=1)]
        else:
            source, manifest_targets, frames = load_manifest(args.manifest or FIXTURE_MANIFEST)
        if args.base_url is None:
            url, local = "http://phase0.invalid/v1/chat/completions", True
        else:
            url, local = endpoint_url(args.base_url)
    except (OSError, TypeError, ValueError, RecursionError):
        parser.error("could not read the input manifest or use the specified base URL")

    targets = tuple(args.target or manifest_targets)
    if (
        not targets
        or not all(
            isinstance(target, str) and target and target == target.strip() for target in targets
        )
        or len(set(targets)) != len(targets)
    ):
        parser.error("provide unique, nonempty targets with --target or the manifest")
    if len({frame.frame_id for frame in frames}) != len(frames):
        parser.error("manifest frame IDs must be unique")

    synthetic = args.synthetic or source == "synthetic" or local
    exhaustive = args.assume_exhaustive if args.assume_exhaustive is not None else local
    thresholds = BlankThresholds(
        **{name: getattr(args, name) for name in asdict(BlankThresholds())}
    )
    limits = Guardrails(**{name: getattr(args, name) for name in asdict(Guardrails())})
    try:
        prepared, blank_comparison = prepare_frames(frames, thresholds)
    except (OSError, ValueError, Image.DecompressionBombError):
        parser.error("could not decode one or more input images")

    image_format = args.image_format
    matches_prod_encoding = image_format == PRODUCTION_IMAGE_FORMAT
    sent_mime = "image/jpeg" if image_format == "jpeg" else "image/png"
    production_deviation = (
        None
        if matches_prod_encoding
        else (
            f"image_format={image_format} deviates from production "
            f"{PRODUCTION_IMAGE_FORMAT.upper()} (quality={PRODUCTION_JPEG_QUALITY})"
        )
    )
    encoding_deviations = (
        []
        if matches_prod_encoding
        else [
            f"image_format={image_format}: lossless PNG used instead of production "
            f"JPEG quality={PRODUCTION_JPEG_QUALITY}; upload bytes and bandwidth do not "
            "directly represent production traffic"
        ]
    )
    encoding_note = (
        f"Upload MB/s is JSON body bytes (including base64 JPEG quality={PRODUCTION_JPEG_QUALITY}, "
        "matching production) for attempts with an HTTP response per scenario second "
        if matches_prod_encoding
        else (
            "DEVIATION: sent views use lossless PNG (--image-format png) instead of production "
            f"JPEG (quality={PRODUCTION_JPEG_QUALITY}); upload bytes and bandwidth do not "
            "directly represent production traffic. "
            "Upload MB/s is JSON body bytes (including base64 PNG) for attempts "
            "with an HTTP response per scenario second "
        )
    )

    report = {
        "verification_status": "UNVERIFIED_SYNTHETIC" if synthetic else "UNVERIFIED",
        "generated_at": datetime.now(timezone.utc).isoformat(),  # noqa: UP017 - Python 3.10.
        "configuration": {
            "endpoint": url if args.base_url is not None else "in-process empty-response mock",
            "input_source": source,
            "model": args.model,
            "model_version": args.model_version,
            "server_version": args.server_version,
            "apc": args.apc,
            "cache_state": args.cache_state,
            "profile": args.profile,
            "parser_backend": (
                "production" if _PROD_GET_PARSER is not None else "standalone_aligned"
            ),
            "coord_space": args.coord_space,
            "exhaustive_detection": exhaustive,
            "targets": targets,
            "overlap": args.overlap,
            "max_image_edge": args.max_image_edge,
            "image_format": image_format,
            "sent_image_format": image_format.upper(),
            "sent_image_mime_type": sent_mime,
            "jpeg_quality": PRODUCTION_JPEG_QUALITY if image_format == "jpeg" else None,
            "matches_production_encoding": matches_prod_encoding,
            "production_deviation": production_deviation,
            "encoding_deviations": encoding_deviations,
            "max_tokens": args.max_tokens,
            "timeout_seconds": args.timeout,
            "retries": args.retries,
            "guardrails": asdict(limits),
            "blank_filter": args.blank_filter,
            "blank_filter_thresholds": asdict(thresholds),
            "blank_filter_version": "phase0-candidate-v1",
        },
        "measurement_notes": (
            "Scenarios run sequentially. Elapsed time covers view preparation, "
            "request attempts and aggregation, after shared image decoding and "
            "bad-frame measurement. "
            "A completed frame has successful responses for every planned batch. "
            + encoding_note
            + "(1 MB = 1,000,000 bytes). Attempted bytes include transport failures. "
            "Request latencies include response reads and failed attempts."
        ),
        "blank_filter_comparison": blank_comparison,
    }
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    transport = mock_transport(args.profile) if args.base_url is None else None
    with httpx.Client(
        headers=headers, transport=transport, timeout=args.timeout, trust_env=False
    ) as client:
        report["scenarios"] = [
            run_scenario(client, url, prepared, targets, mode, size, args, limits, exhaustive)
            for mode in dict.fromkeys(args.tile_mode or ["FULL"])
            for size in dict.fromkeys(args.batch_size or [len(targets)])
        ]

    # Render both formats from the same sanitized data.
    try:
        sanitized = redact_report(report, api_key)
        markdown = markdown_report(sanitized)
        prefix = args.output_prefix
        prefix.parent.mkdir(parents=True, exist_ok=True)
        Path(f"{prefix}.json").write_text(
            json.dumps(sanitized, indent=2, allow_nan=False) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        Path(f"{prefix}.md").write_text(
            markdown,
            encoding="utf-8",
            errors="backslashreplace",
            newline="\n",
        )
    except (OSError, ValueError, RecursionError):
        parser.error("could not write probe reports")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
