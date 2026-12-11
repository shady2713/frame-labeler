"""Prompt and message builders enforcing image-before-text ordering for APC."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any


def _format_target_lines(targets: Sequence[Mapping[str, Any]]) -> tuple[list[str], str]:
    names = [str(target["name"]) for target in targets]
    hints = []
    for target in targets:
        name = str(target["name"])
        desc = str(target.get("description") or "").strip()
        if desc:
            hints.append(f"- {name}: {desc}")
    hint_block = ("\nTarget descriptions:\n" + "\n".join(hints)) if hints else ""
    return names, hint_block


def build_detection_prompt(
    targets: Sequence[Mapping[str, Any]],
    *,
    parser_profile: str = "json_bbox",
    coord_space: str = "normalized",
) -> str:
    """Build a deterministic detection prompt for a target batch."""
    names, hint_block = _format_target_lines(targets)
    target_list = json.dumps(names, ensure_ascii=False)
    units = "normalized to 0-1000" if coord_space == "normalized" else "in sent-image pixels"
    base = (
        f"Targets: {target_list}{hint_block}\n"
        "Locate all instances of the listed targets in this image. "
        "Use the exact target names and [x1, y1, x2, y2] top-left, "
        f"bottom-right coordinates {units}. "
    )
    if parser_profile == "wevisone_token":
        return base + (
            "Return only <|object_ref_start|>{target}<|object_ref_end|>"
            "<|box_start|>({x1},{y1}),({x2},{y2})<|box_end|> records, "
            "or None when no listed targets are present."
        )
    return base + (
        'Return only a JSON array of {"target": "<exact_name>", "bbox": [x1, y1, x2, y2]} '
        "objects, or [] when no listed targets are present."
    )


def build_classification_prompt(targets: Sequence[Mapping[str, Any]]) -> str:
    """Build a strict exhaustive boolean JSON classification prompt."""
    names, hint_block = _format_target_lines(targets)
    target_list = json.dumps(names, ensure_ascii=False)
    return (
        f"Targets: {target_list}{hint_block}\n"
        "Return only one JSON object mapping every listed target name to true or false, "
        "using the exact target names with no omissions."
    )


def build_batch_prompt(
    targets: Sequence[Mapping[str, Any]],
    *,
    mode: str,
    parser_profile: str = "json_bbox",
    coord_space: str = "normalized",
) -> str:
    if mode == "CLASSIFICATION" or parser_profile == "json_cls":
        return build_classification_prompt(targets)
    return build_detection_prompt(
        targets, parser_profile=parser_profile, coord_space=coord_space
    )


def build_chat_messages(
    image_url: str,
    prompt: str,
    *,
    system_prompt: str | None = None,
) -> list[dict[str, Any]]:
    """Build OpenAI chat messages with image_url strictly before text prompt."""
    messages: list[dict[str, Any]] = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append(
        {
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": image_url}},
                {"type": "text", "text": prompt},
            ],
        }
    )
    return messages
