"""Unit tests for M6-01/M6-02/M6-04/M6-05 inference client, parsers, and C-08/C-09 guardrails."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from frame_labeler.inference.guardrails import (
    GuardrailConfig,
    build_tile_regions,
    evaluate_detection_batch,
)
from frame_labeler.inference.openai_client import (
    OpenAIVisionClient,
    build_vision_payload,
    validate_chat_completion_response,
)
from frame_labeler.inference.parsers import ParserError, get_parser

FIXTURE_PATH = (
    Path(__file__).resolve().parents[1] / "fixtures" / "phase0_model" / "synthetic_responses.json"
)


def test_m6_01_payload_puts_image_url_strictly_before_text() -> None:
    payload = build_vision_payload(
        model="demo-vl",
        image_url="data:image/jpeg;base64,AAAA",
        prompt="Locate targets",
    )
    content = payload["messages"][-1]["content"]
    assert len(content) == 2
    assert content[0]["type"] == "image_url"
    assert content[0]["image_url"]["url"] == "data:image/jpeg;base64,AAAA"
    assert content[1]["type"] == "text"
    assert content[1]["text"] == "Locate targets"


@pytest.mark.parametrize(
    ("status_code", "body", "expected_code"),
    [
        (201, {"choices": [{"finish_reason": "stop", "message": {"content": "[]"}}]}, "HTTP_201"),
        (429, {"error": "rate limit"}, "HTTP_429"),
        (502, {"error": "bad gateway"}, "HTTP_5XX"),
        (200, {"choices": []}, "INVALID_RESPONSE"),
        (200, {"choices": [None]}, "INVALID_RESPONSE"),
        (
            200,
            {"choices": [{"finish_reason": "length", "message": {"content": "[]"}}]},
            "TRUNCATED",
        ),
        (
            200,
            {"choices": [{"finish_reason": "content_filter", "message": {"content": "[]"}}]},
            "CONTENT_FILTER",
        ),
        (
            200,
            {"choices": [{"finish_reason": None, "message": {"content": "[]"}}]},
            "INVALID_FINISH_REASON",
        ),
        (
            200,
            {"choices": [{"finish_reason": "tool_calls", "message": {"content": "[]"}}]},
            "INVALID_FINISH_REASON",
        ),
        (
            200,
            {"choices": [{"finish_reason": "stop", "message": {"content": None}}]},
            "PARSE_ERROR",
        ),
    ],
)
def test_m6_01_c09_strict_http_and_finish_reason_rejection(
    status_code: int, body: dict, expected_code: str
) -> None:
    result = validate_chat_completion_response(
        status_code, json.dumps(body), latency_ms=15
    )
    assert result.ok is False
    assert result.error_code == expected_code


@pytest.mark.asyncio
async def test_m6_01_openai_client_sends_image_before_text_over_http() -> None:
    seen_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_payloads.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": "[]"}}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 2},
            },
        )

    client = OpenAIVisionClient(transport=httpx.MockTransport(handler))
    try:
        res = await client.call_vision(
            base_url="http://fake-node.local/v1",
            model="test-vl",
            image_url="data:image/jpeg;base64,TEST",
            prompt="Find objects",
            timeout_sec=10.0,
        )
    finally:
        await client.aclose()

    assert res.ok is True
    assert res.content == "[]"
    assert res.prompt_tokens == 120
    assert res.completion_tokens == 2
    assert len(seen_payloads) == 1
    user_content = seen_payloads[0]["messages"][-1]["content"]
    assert user_content[0]["type"] == "image_url"
    assert user_content[1]["type"] == "text"


def _parse_fixture_options(options: list[str]) -> tuple[str, float, int]:
    coord_space = "normalized"
    full_tile_coverage = 0.95
    max_image_edge = 0
    idx = 0
    while idx < len(options):
        flag = options[idx]
        if flag == "--coord-space":
            coord_space = options[idx + 1]
            idx += 2
        elif flag == "--full-tile-coverage":
            full_tile_coverage = float(options[idx + 1])
            idx += 2
        elif flag == "--max-image-edge":
            max_image_edge = int(options[idx + 1])
            idx += 2
        else:
            idx += 1
    return coord_space, full_tile_coverage, max_image_edge


def test_phase0_synthetic_fixture_cases_for_json_bbox_and_json_cls() -> None:
    cases = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    frame_size = (768, 576)

    tested = 0
    for case in cases:
        profile = case["profile"]
        if profile not in ("json_bbox", "json_cls"):
            continue
        tested += 1
        targets = case["targets"]
        batch_targets = [
            {"target_id": name, "name": name, "group_name": "g", "description": ""}
            for name in targets
        ]
        coord_space, full_tile_cov, max_edge = _parse_fixture_options(case["options"])
        tiles = build_tile_regions(frame_size[0], frame_size[1], case["tile_mode"], 0.15)
        tile = tiles[case["tile_index"]]

        if max_edge > 0 and max(tile.width, tile.height) > max_edge:
            longest = max(tile.width, tile.height)
            sent_size = (
                max(1, round(tile.width * max_edge / longest)),
                max(1, round(tile.height * max_edge / longest)),
            )
        else:
            sent_size = (tile.width, tile.height)

        expected = case["expected"]
        call_res = validate_chat_completion_response(
            case["http_status"], json.dumps(case["response"]), latency_ms=1
        )
        if not call_res.ok:
            assert call_res.error_code == expected["error"], case["id"]
            continue

        parser = get_parser(profile)
        try:
            parsed = parser.parse(call_res.content or "", targets)
        except ParserError as exc:
            assert exc.error_code == expected["error"], case["id"]
            continue

        assert expected["error"] is None, case["id"]
        if parsed.mode == "CLASSIFICATION":
            actual_judgments = {
                name: {"status": "POSITIVE" if val else "NEGATIVE", "reason": None}
                for name, val in (parsed.classifications or {}).items()
            }
            assert actual_judgments == expected["judgments"], case["id"]
            continue

        eval_dets, judgments = evaluate_detection_batch(
            parsed.detections,
            batch_targets=batch_targets,
            tile=tile,
            sent_size=sent_size,
            frame_size=frame_size,
            config=GuardrailConfig(
                min_box_px=8.0,
                max_box_coverage=0.95,
                full_tile_coverage=full_tile_cov,
                coord_space=coord_space,
            ),
        )
        actual_judgments = {
            j.target_id: {"status": j.status, "reason": j.reason} for j in judgments
        }
        assert actual_judgments == expected["judgments"], case["id"]
        actual_filtered = [d.filtered_reason for d in eval_dets if d.filtered_reason is not None]
        assert actual_filtered == expected["filtered"], case["id"]

        valid_dets = [d for d in eval_dets if d.filtered_reason is None]
        if expected["bbox"] is None:
            assert valid_dets == [], case["id"]
        else:
            assert len(valid_dets) == 1, case["id"]
            d = valid_dets[0]
            got_xyxy = [d.x, d.y, d.x + d.w, d.y + d.h]
            assert got_xyxy == pytest.approx(expected["bbox"], abs=1e-6), case["id"]
            assert d.touches_tile_edge is expected["touches_tile_edge"], case["id"]

    assert tested >= 20


def test_c08_filtered_only_multiple_reasons_never_negative() -> None:
    parser = get_parser("json_bbox")
    raw = parser.parse(
        json.dumps(
            [
                {"target": "挖掘机", "bbox": [100, 100, 300, 300]},
                {"target": "安全帽", "bbox": [100, 100, 104, 104]},
                {"target": "安全帽", "bbox": [300, 300, 200, 200]},
            ],
            ensure_ascii=False,
        ),
        ["挖掘机", "安全帽", "吊车"],
    )
    tile = build_tile_regions(1000, 1000, "FULL")[0]
    dets, judgments = evaluate_detection_batch(
        raw.detections,
        batch_targets=[
            {"target_id": "t_excavator", "name": "挖掘机"},
            {"target_id": "t_helmet", "name": "安全帽"},
            {"target_id": "t_crane", "name": "吊车"},
        ],
        tile=tile,
        sent_size=(1000, 1000),
        frame_size=(1000, 1000),
        config=GuardrailConfig(min_box_px=8.0, max_box_coverage=0.95, full_tile_coverage=0.95),
    )
    by_tid = {j.target_id: j for j in judgments}
    assert by_tid["t_excavator"].status == "POSITIVE"
    assert by_tid["t_crane"].status == "NEGATIVE"
    # CRITICAL C-08: filtered-only target MUST be UNJUDGED with sorted reasons, NEVER NEGATIVE!
    assert by_tid["t_helmet"].status == "UNJUDGED"
    assert by_tid["t_helmet"].reason == "FILTERED_ONLY:INVALID_COORDS,TOO_SMALL"
    assert len([d for d in dets if d.filtered_reason is not None]) == 2


def test_c09_classification_missing_target_raises_parse_error() -> None:
    parser = get_parser("json_cls")
    with pytest.raises(ParserError):
        parser.parse('{"A": true, "B": false}', ["A", "B", "C"])
    with pytest.raises(ParserError):
        parser.parse('{"A": 1, "B": false}', ["A", "B"])
    parsed = parser.parse('{"A": true, "B": false}', ["A", "B"])
    assert parsed.classifications == {"A": True, "B": False}


def test_unknown_target_matching_real_target_id_does_not_collide() -> None:
    parser = get_parser("json_bbox")
    tile = build_tile_regions(1000, 1000, "FULL")[0]
    batch_targets = [{"target_id": "t1", "name": "挖掘机"}]

    # Case 1: Model outputs the raw target_id "t1" instead of name "挖掘机" -> UNKNOWN_TARGET
    # (NOT FILTERED_ONLY:UNKNOWN_TARGET).
    raw_only_id = parser.parse('[{"target": "t1", "bbox": [100, 100, 300, 300]}]', ["挖掘机"])
    dets1, judgments1 = evaluate_detection_batch(
        raw_only_id.detections,
        batch_targets=batch_targets,
        tile=tile,
        sent_size=(1000, 1000),
        frame_size=(1000, 1000),
        config=GuardrailConfig(),
    )
    assert len(dets1) == 1 and dets1[0].filtered_reason == "UNKNOWN_TARGET"
    assert judgments1[0].target_id == "t1"
    assert judgments1[0].status == "UNJUDGED"
    assert judgments1[0].reason == "UNKNOWN_TARGET"

    # Case 2: Model outputs valid "挖掘机" AND hallucinated "t1" -> t1 must be POSITIVE with
    # reason=None (NOT HAS_FILTERED_EXTRA).
    raw_both = parser.parse(
        json.dumps(
            [
                {"target": "挖掘机", "bbox": [100, 100, 300, 300]},
                {"target": "t1", "bbox": [400, 400, 600, 600]},
            ],
            ensure_ascii=False,
        ),
        ["挖掘机"],
    )
    _, judgments2 = evaluate_detection_batch(
        raw_both.detections,
        batch_targets=batch_targets,
        tile=tile,
        sent_size=(1000, 1000),
        frame_size=(1000, 1000),
        config=GuardrailConfig(),
    )
    assert judgments2[0].target_id == "t1"
    assert judgments2[0].status == "POSITIVE"
    assert judgments2[0].reason is None
