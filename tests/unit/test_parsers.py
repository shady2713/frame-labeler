"""Comprehensive unit tests for pluggable parsers, registry, Phase 0 fixtures, and prompts."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from frame_labeler.inference.guardrails import (
    GuardrailConfig,
    build_tile_regions,
    evaluate_detection_batch,
)
from frame_labeler.inference.openai_client import validate_chat_completion_response
from frame_labeler.inference.parsers import (
    SUPPORTED_MODES,
    SUPPORTED_PROFILES,
    JsonBboxParser,
    JsonClassificationParser,
    ParsedBatchResult,
    ParseError,
    ParserError,
    RawDetection,
    WeVisOneTokenParser,
    default_profile_for_mode,
    get_parser,
    list_profiles,
    register_parser,
)
from frame_labeler.inference.prompts import (
    build_batch_prompt,
    build_chat_messages,
    build_classification_prompt,
    build_detection_prompt,
)

FIXTURE_PATH = (
    Path(__file__).resolve().parents[1] / "fixtures" / "phase0_model" / "synthetic_responses.json"
)
SYNTHETIC_CASES = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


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


# ---------------------------------------------------------------------------
# Registry and mode-compatibility checks
# ---------------------------------------------------------------------------


def test_registry_exports_profiles_versions_and_mode_compatibility() -> None:
    assert SUPPORTED_PROFILES == ("wevisone_token", "json_bbox", "json_cls")
    assert SUPPORTED_MODES == frozenset({"DETECTION", "CLASSIFICATION"})
    assert ParseError is ParserError

    wevisone = get_parser("wevisone_token")
    json_bbox = get_parser("json_bbox")
    json_cls = get_parser("json_cls")

    assert isinstance(wevisone, WeVisOneTokenParser)
    assert isinstance(json_bbox, JsonBboxParser)
    assert isinstance(json_cls, JsonClassificationParser)

    assert wevisone.mode == "DETECTION"
    assert wevisone.version == "wevisone_token:v1"
    assert json_bbox.mode == "DETECTION"
    assert json_bbox.version == "json_bbox:v1"
    assert json_cls.mode == "CLASSIFICATION"
    assert json_cls.version == "json_cls:v1"

    assert get_parser("wevisone_token", mode="DETECTION") is wevisone
    assert get_parser("json_bbox", mode="DETECTION") is json_bbox
    assert get_parser("json_cls", mode="CLASSIFICATION") is json_cls

    assert list_profiles() == ("wevisone_token", "json_bbox", "json_cls")
    assert list_profiles("DETECTION") == ("wevisone_token", "json_bbox")
    assert list_profiles("CLASSIFICATION") == ("json_cls",)
    assert default_profile_for_mode("DETECTION") == "json_bbox"
    assert default_profile_for_mode("CLASSIFICATION") == "json_cls"


@pytest.mark.parametrize(
    ("profile", "mode"),
    [
        ("json_cls", "DETECTION"),
        ("wevisone_token", "CLASSIFICATION"),
        ("json_bbox", "CLASSIFICATION"),
        ("unknown_profile", None),
        ("unknown_profile", "DETECTION"),
        ("", None),
        ("json_bbox", "UNKNOWN_MODE"),
        ("json_cls", "SEGMENTATION"),
    ],
)
def test_registry_rejects_mismatched_or_unknown_profile_and_mode(
    profile: str, mode: str | None
) -> None:
    with pytest.raises(ParserError) as exc_info:
        get_parser(profile, mode=mode)
    assert exc_info.value.error_code == "PARSE_ERROR"


def test_registry_helpers_reject_invalid_modes_and_custom_registration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import frame_labeler.inference.parsers as parsers_pkg

    with pytest.raises(ParserError):
        list_profiles("INVALID")
    with pytest.raises(ParserError):
        default_profile_for_mode("INVALID")

    snapshot = dict(parsers_pkg._PARSERS)
    monkeypatch.setattr(parsers_pkg, "_PARSERS", snapshot)

    class _CustomParser:
        profile = "custom_det"
        mode = "DETECTION"
        version = "custom_det:v1"

        def parse(self, content: str, expected_target_names: list[str]) -> ParsedBatchResult:
            del content, expected_target_names
            return ParsedBatchResult(mode=self.mode, detections=(), parser_version=self.version)

    custom = _CustomParser()
    register_parser(custom)
    assert get_parser("custom_det", mode="DETECTION") is custom
    assert "custom_det" in list_profiles("DETECTION")

    class _BadModeParser:
        profile = "bad_mode"
        mode = "INVALID"
        version = "bad:v1"

        def parse(self, content: str, expected_target_names: list[str]) -> ParsedBatchResult:
            del content, expected_target_names
            return ParsedBatchResult(mode=self.mode)

    with pytest.raises(ParserError):
        register_parser(_BadModeParser())


# ---------------------------------------------------------------------------
# Phase 0 synthetic fixture full replay (ALL profiles including wevisone_token)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case", SYNTHETIC_CASES, ids=[case["id"] for case in SYNTHETIC_CASES])
def test_phase0_synthetic_fixture_full_replay_all_profiles(case: dict) -> None:
    profile = case["profile"]
    mode = "CLASSIFICATION" if profile == "json_cls" else "DETECTION"
    targets = case["targets"]
    batch_targets = [
        {"target_id": name, "name": name, "group_name": "g", "description": ""} for name in targets
    ]
    frame_size = (768, 576)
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
        return

    parser = get_parser(profile, mode=mode)
    try:
        parsed = parser.parse(call_res.content or "", targets)
    except ParserError as exc:
        assert exc.error_code == expected["error"], case["id"]
        return

    assert expected["error"] is None, case["id"]
    assert parsed.parser_version == parser.version

    if parsed.mode == "CLASSIFICATION":
        actual_judgments = {
            name: {"status": "POSITIVE" if val else "NEGATIVE", "reason": None}
            for name, val in (parsed.classifications or {}).items()
        }
        assert actual_judgments == expected["judgments"], case["id"]
        return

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
        det = valid_dets[0]
        got_xyxy = [det.x, det.y, det.x + det.w, det.y + det.h]
        assert got_xyxy == pytest.approx(expected["bbox"], abs=1e-6), case["id"]
        assert det.touches_tile_edge is expected["touches_tile_edge"], case["id"]


# ---------------------------------------------------------------------------
# WeVisOneTokenParser tests
# ---------------------------------------------------------------------------


def test_wevisone_token_explicit_none_and_multiple_records_with_chinese_names() -> None:
    parser = get_parser("wevisone_token", mode="DETECTION")

    empty = parser.parse("  None\n", ["挖掘机", "安全帽"])
    assert empty.mode == "DETECTION"
    assert empty.detections == ()
    assert empty.parser_version == "wevisone_token:v1"

    multi = parser.parse(
        "<|object_ref_start|>挖掘机<|object_ref_end|>"
        "<|box_start|>(10.5, 20.25), (300, 400.75)<|box_end|>\n"
        "<|object_ref_start|>挖掘机<|object_ref_end|> "
        "<|box_start|>(500,600),(700,800)<|box_end|>"
        "<|object_ref_start|>施工车辆 (货车)<|object_ref_end|>\n"
        "<|box_start|>(12,34),(56,78)<|box_end|>",
        ["挖掘机", "施工车辆 (货车)"],
    )
    assert multi.detections == (
        RawDetection(target_name="挖掘机", bbox=(10.5, 20.25, 300.0, 400.75), confidence=None),
        RawDetection(target_name="挖掘机", bbox=(500.0, 600.0, 700.0, 800.0), confidence=None),
        RawDetection(target_name="施工车辆 (货车)", bbox=(12.0, 34.0, 56.0, 78.0), confidence=None),
    )


def test_wevisone_token_preserves_unknown_target_for_guardrails() -> None:
    parser = get_parser("wevisone_token", mode="DETECTION")
    parsed = parser.parse(
        "<|object_ref_start|>幻觉目标<|object_ref_end|><|box_start|>(100,100),(300,300)<|box_end|>",
        ["挖掘机"],
    )
    assert len(parsed.detections) == 1
    assert parsed.detections[0].target_name == "幻觉目标"

    tile = build_tile_regions(1000, 1000, "FULL")[0]
    dets, judgments = evaluate_detection_batch(
        parsed.detections,
        batch_targets=[{"target_id": "t_exc", "name": "挖掘机"}],
        tile=tile,
        sent_size=(1000, 1000),
        frame_size=(1000, 1000),
        config=GuardrailConfig(),
    )
    assert dets[0].filtered_reason == "UNKNOWN_TARGET"
    assert judgments[0].status == "UNJUDGED"
    assert judgments[0].reason == "UNKNOWN_TARGET"


@pytest.mark.parametrize(
    "bad_content",
    [
        "",
        "   \n\t ",
        "none",
        "NONE",
        "None.",
        "None found",
        "[]",
        "A is present",
        "Detected: <|object_ref_start|>A<|object_ref_end|><|box_start|>(10,10),(20,20)<|box_end|>",
        "<|object_ref_start|>A<|object_ref_end|><|box_start|>(10,10),(20,20)<|box_end|> trailing",
        "<|object_ref_start|>A<|object_ref_end|><|box_start|>(10,10),(20,20)<|box_end|> mid "
        "<|object_ref_start|>B<|object_ref_end|><|box_start|>(30,30),(40,40)<|box_end|>",
        "```text\n<|object_ref_start|>A<|object_ref_end|><|box_start|>(10,10),(20,20)<|box_end|>\n```",
        "<|object_ref_start|>A<|object_ref_end|><|box_start|>(10,10),(20,20)",
        "<|object_ref_start|>A<|object_ref_end|>",
        "<|box_start|>(10,10),(20,20)<|box_end|>",
        "<|object_ref_start|>   <|object_ref_end|><|box_start|>(10,10),(20,20)<|box_end|>",
        "<|object_ref_start|>A<|object_ref_end|><|box_start|>(10,10)<|box_end|>",
        "<|object_ref_start|>A<|object_ref_end|><|box_start|>(10,10),(20)<|box_end|>",
        "<|object_ref_start|>A<|object_ref_end|><|box_start|>(10,10),(20,20),(30,30)<|box_end|>",
        "<|object_ref_start|>A<|object_ref_end|><|box_start|>(10,NaN),(20,20)<|box_end|>",
        "<|object_ref_start|>A<|object_ref_end|><|box_start|>(10,inf),(20,20)<|box_end|>",
        "<|object_ref_start|>A<|object_ref_end|><|box_start|>(10,-Infinity),(20,20)<|box_end|>",
        "<|object_ref_start|>A<|object_ref_end|><|box_start|>(10,1e309),(20,20)<|box_end|>",
        "<|object_ref_start|>A<|object_ref_end|><|box_start|>(1_000,10),(20,20)<|box_end|>",
        "<|object_ref_start|>A<|object_ref_end|><|box_start|>(10,abc),(20,20)<|box_end|>",
        "<|object_ref_start|>A<|object_ref_end|><|box_start|>(10,\n10),(20,20)<|box_end|>",
    ],
)
def test_wevisone_token_rejects_malformed_truncated_prose_and_nonfinite(bad_content: str) -> None:
    parser = get_parser("wevisone_token", mode="DETECTION")
    with pytest.raises(ParserError) as exc_info:
        parser.parse(bad_content, ["A", "B"])
    assert exc_info.value.error_code == "PARSE_ERROR"


def test_wevisone_token_rejects_non_string() -> None:
    parser = get_parser("wevisone_token", mode="DETECTION")
    with pytest.raises(ParserError):
        parser.parse(None, ["A"])  # type: ignore[arg-type]


def test_wevisone_token_calibrated_ref_box_records_multi_box_and_none() -> None:
    parser = get_parser("wevisone_token", mode="DETECTION")

    absent_only = parser.parse(
        "<ref>helicopter</ref><box>none</box>, <ref>sailboat</ref><box>None</box>",
        ["helicopter", "sailboat"],
    )
    assert absent_only.mode == "DETECTION"
    assert absent_only.detections == ()
    assert absent_only.parser_version == "wevisone_token:v1"

    mixed = parser.parse(
        "<ref>white van</ref><box><157><876><187><904>,<616><563><650><582></box>, "
        "<ref>白色面包车</ref><box><10><20><30><40></box>, "
        "<ref>直升机</ref><box>none</box>",
        ["white van", "白色面包车", "直升机"],
    )
    assert mixed.detections == (
        RawDetection(target_name="white van", bbox=(157.0, 876.0, 187.0, 904.0), confidence=None),
        RawDetection(target_name="white van", bbox=(616.0, 563.0, 650.0, 582.0), confidence=None),
        RawDetection(target_name="白色面包车", bbox=(10.0, 20.0, 30.0, 40.0), confidence=None),
    )

    unknown_with_box = parser.parse(
        "<ref>幻觉目标</ref><box><100><100><300><300></box>",
        ["挖掘机"],
    )
    assert len(unknown_with_box.detections) == 1
    assert unknown_with_box.detections[0].target_name == "幻觉目标"


@pytest.mark.parametrize(
    "bad_ref_content",
    [
        "<ref>unknown</ref><box>none</box>",
        "<ref>   </ref><box>none</box>",
        "<ref>A</ref><box></box>",
        "<ref>A</ref><box>none, <10><20><30><40></box>",
        "<ref>A</ref><box><10><20><30></box>",
        "<ref>A</ref><box><10><20><30><40><50></box>",
        "<ref>A</ref><box><10><20><30><40>,</box>",
        "<ref>A</ref><box>,<10><20><30><40></box>",
        "<ref>A</ref><box><10><NaN><30><40></box>",
        "<ref>A</ref><box><10><inf><30><40></box>",
        "<ref>A</ref><box><10><20><30><40></box>,",
        "<ref>A</ref><box><10><20><30><40></box> trailing",
        "<ref>A</ref><box><10><20><30><40></box>, <ref>B</ref><box><1><2><3>",
        "<ref>A<ref></ref><box>none</box>",
        "<ref>A</ref><box><box>none</box></box>",
        (
            "<ref>A</ref><box>none</box> "
            "<|object_ref_start|>B<|object_ref_end|><|box_start|>(1,2),(3,4)<|box_end|>"
        ),
    ],
)
def test_wevisone_token_calibrated_ref_box_rejects_malformed(bad_ref_content: str) -> None:
    parser = get_parser("wevisone_token", mode="DETECTION")
    with pytest.raises(ParserError) as exc_info:
        parser.parse(bad_ref_content, ["A", "B"])
    assert exc_info.value.error_code == "PARSE_ERROR"


def test_wevisone_token_strips_trailing_eos_tokens_cleanly() -> None:
    """Gate 2 regression: valid outputs terminated with <|im_end|> or <|endoftext|> parse."""
    parser = get_parser("wevisone_token", mode="DETECTION")

    ref_im_end = parser.parse(
        "<ref>car</ref><box><10><20><30><40></box><|im_end|>",
        ["car"],
    )
    assert ref_im_end.mode == "DETECTION"
    assert ref_im_end.detections == (
        RawDetection(target_name="car", bbox=(10.0, 20.0, 30.0, 40.0), confidence=None),
    )

    ref_endoftext = parser.parse(
        "<ref>truck</ref><box><100><200><300><400></box><|endoftext|>",
        ["truck"],
    )
    assert ref_endoftext.detections == (
        RawDetection(target_name="truck", bbox=(100.0, 200.0, 300.0, 400.0), confidence=None),
    )

    none_im_end = parser.parse("None<|im_end|>", ["car"])
    assert none_im_end.mode == "DETECTION"
    assert none_im_end.detections == ()

    legacy_im_end = parser.parse(
        "<|object_ref_start|>car<|object_ref_end|><|box_start|>(10,20),(30,40)<|box_end|><|im_end|>",
        ["car"],
    )
    assert legacy_im_end.detections == (
        RawDetection(target_name="car", bbox=(10.0, 20.0, 30.0, 40.0), confidence=None),
    )


@pytest.mark.parametrize(
    "bad_eos_content",
    [
        "<|im_end|>",
        "<ref>A</ref><box><1><2><3><4></box><|im_end|> trailing",
        "<ref>A</ref><box><1><2><3><4></box><|im_end|>, <ref>B</ref><box>none</box>",
    ],
)
def test_wevisone_token_rejects_empty_trailing_and_midstring_eos(bad_eos_content: str) -> None:
    """Gate 2 regression: lone EOS, trailing text after EOS, or mid-string EOS must fail."""
    parser = get_parser("wevisone_token", mode="DETECTION")
    with pytest.raises(ParserError) as exc_info:
        parser.parse(bad_eos_content, ["A", "B"])
    assert exc_info.value.error_code == "PARSE_ERROR"


# ---------------------------------------------------------------------------
# JsonClassificationParser tests (including C-09 strictness)
# ---------------------------------------------------------------------------


def test_json_cls_accepts_raw_fenced_and_chinese_targets() -> None:
    parser = get_parser("json_cls", mode="CLASSIFICATION")

    raw = parser.parse('{"安全帽": false, "挖掘机": true}', ["挖掘机", "安全帽"])
    assert raw.mode == "CLASSIFICATION"
    assert raw.classifications == {"挖掘机": True, "安全帽": False}
    assert list(raw.classifications.keys()) == ["挖掘机", "安全帽"]
    assert raw.parser_version == "json_cls:v1"

    fenced = parser.parse(
        '```json\n{"挖掘机": false, "安全帽": true}\n```',
        ["挖掘机", "安全帽"],
    )
    assert fenced.classifications == {"挖掘机": False, "安全帽": True}

    plain_fenced = parser.parse(
        '```\r\n{"A": true}\r\n```',
        ["A"],
    )
    assert plain_fenced.classifications == {"A": True}


@pytest.mark.parametrize(
    ("content", "targets"),
    [
        ("", ["A"]),
        ("   \n  ", ["A"]),
        ("A is present", ["A"]),
        ('{"A": true}', ["A", "B"]),  # C-09: missing B MUST fail, never guess False
        ('{"A": true, "B": false, "C": false}', ["A", "B"]),  # unexpected extra key
        ('{"A": 1, "B": false}', ["A", "B"]),
        ('{"A": 0, "B": false}', ["A", "B"]),
        ('{"A": "true", "B": false}', ["A", "B"]),
        ('{"A": "false", "B": false}', ["A", "B"]),
        ('{"A": null, "B": false}', ["A", "B"]),
        ('{"A": [], "B": false}', ["A", "B"]),
        ('{"A": {}, "B": false}', ["A", "B"]),
        ('{"A": true, "A": false}', ["A"]),  # duplicate keys
        ('{"A": NaN}', ["A"]),
        ('{"A": Infinity}', ["A"]),
        ('{"A": -Infinity}', ["A"]),
        ('{"A": true} trailing', ["A"]),
        ('Here:\n```json\n{"A": true}\n```', ["A"]),
        ('```json\n{"A": true}\n```\nDone', ["A"]),
        ('```json\n{"A": true}\n```\n```json\n{"A": true}\n```', ["A"]),
        ('[{"A": true}]', ["A"]),
        ("true", ["A"]),
        ("null", ["A"]),
        ('{"A": true,}', ["A"]),
    ],
)
def test_json_cls_rejects_c09_missing_non_bool_duplicates_and_garbage(
    content: str, targets: list[str]
) -> None:
    parser = get_parser("json_cls", mode="CLASSIFICATION")
    with pytest.raises(ParserError) as exc_info:
        parser.parse(content, targets)
    assert exc_info.value.error_code == "PARSE_ERROR"


def test_json_cls_rejects_non_string() -> None:
    parser = get_parser("json_cls", mode="CLASSIFICATION")
    with pytest.raises(ParserError):
        parser.parse(123, ["A"])  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# JsonBboxParser tests
# ---------------------------------------------------------------------------


def test_json_bbox_accepts_empty_fenced_confidence_and_chinese_targets() -> None:
    parser = get_parser("json_bbox", mode="DETECTION")

    empty = parser.parse("[]", ["挖掘机"])
    assert empty.mode == "DETECTION"
    assert empty.detections == ()
    assert empty.parser_version == "json_bbox:v1"

    fenced = parser.parse(
        '```json\n'
        '[{"target": "挖掘机", "bbox": [10, 20.5, 300, 400.25], "confidence": 0.92},'
        ' {"target": "安全帽", "bbox": [1, 2, 30, 40], "confidence": null}]\n'
        '```',
        ["挖掘机", "安全帽"],
    )
    assert fenced.detections == (
        RawDetection(target_name="挖掘机", bbox=(10, 20.5, 300, 400.25), confidence=0.92),
        RawDetection(target_name="安全帽", bbox=(1, 2, 30, 40), confidence=None),
    )


def test_json_bbox_preserves_unknown_target_and_phase0_guardrail_handoff() -> None:
    parser = get_parser("json_bbox", mode="DETECTION")
    parsed = parser.parse(
        '['
        '{"target": "未知设备", "bbox": [100, 100, 300, 300]},'
        '{"target": "挖掘机", "bbox": ["10", 20, 300, 400]},'
        '{"target": "安全帽", "bbox": [0, 1e309, 300, 400]}'
        ']',
        ["挖掘机", "安全帽"],
    )
    assert [det.target_name for det in parsed.detections] == ["未知设备", "挖掘机", "安全帽"]

    tile = build_tile_regions(1000, 1000, "FULL")[0]
    dets, judgments = evaluate_detection_batch(
        parsed.detections,
        batch_targets=[
            {"target_id": "t_exc", "name": "挖掘机"},
            {"target_id": "t_helmet", "name": "安全帽"},
        ],
        tile=tile,
        sent_size=(1000, 1000),
        frame_size=(1000, 1000),
        config=GuardrailConfig(),
    )
    assert [d.filtered_reason for d in dets] == [
        "UNKNOWN_TARGET",
        "INVALID_COORDS",
        "INVALID_COORDS",
    ]
    by_tid = {j.target_id: j for j in judgments}
    assert by_tid["t_exc"].status == "UNJUDGED"
    assert by_tid["t_exc"].reason == "FILTERED_ONLY:INVALID_COORDS"
    assert by_tid["t_helmet"].status == "UNJUDGED"
    assert by_tid["t_helmet"].reason == "FILTERED_ONLY:INVALID_COORDS"


@pytest.mark.parametrize(
    "bad_content",
    [
        "",
        "   ",
        "None",
        "No targets detected.",
        "{}",
        '{"target": "A", "bbox": [0, 0, 10, 10]}',
        "[123]",
        '[{"target": "A"}]',
        '[{"bbox": [0, 0, 10, 10]}]',
        '[{"target": "A", "bbox": [0, 0, 10, 10], "extra": 1}]',
        '[{"target": "", "bbox": [0, 0, 10, 10]}]',
        '[{"target": "   ", "bbox": [0, 0, 10, 10]}]',
        '[{"target": 123, "bbox": [0, 0, 10, 10]}]',
        '[{"target": "A", "bbox": [0, 0, 10]}]',
        '[{"target": "A", "bbox": [0, 0, 10, 10, 20]}]',
        '[{"target": "A", "bbox": {"x1": 0, "y1": 0, "x2": 10, "y2": 10}}]',
        '[{"target": "A", "bbox": [true, 0, 10, 10]}]',
        '[{"target": "A", "bbox": [0, false, 10, 10]}]',
        '[{"target": "A", "bbox": [null, 0, 10, 10]}]',
        '[{"target": "A", "bbox": [[1], 0, 10, 10]}]',
        '[{"target": "A", "bbox": [{}, 0, 10, 10]}]',
        '[{"target": "A", "bbox": [0, NaN, 10, 10]}]',
        '[{"target": "A", "bbox": [0, Infinity, 10, 10]}]',
        '[{"target": "A", "bbox": [0, -Infinity, 10, 10]}]',
        '[{"target": "A", "target": "B", "bbox": [0, 0, 10, 10]}]',
        '[{"target": "A", "bbox": [0, 0, 10, 10], "confidence": true}]',
        '[{"target": "A", "bbox": [0, 0, 10, 10], "confidence": "0.9"}]',
        '[{"target": "A", "bbox": [0, 0, 10, 10], "confidence": NaN}]',
        '[{"target": "A", "bbox": [0, 0, 10, 10], "confidence": 1e309}]',
        "[] trailing prose",
        'Result:\n```json\n[]\n```',
        '```json\n[]\n```\nNote: empty',
        '```python\n[]\n```',
        '```json\n[]\n```\n```json\n[]\n```',
        "```json\n\n```",
    ],
)
def test_json_bbox_rejects_malformed_bool_coords_duplicates_and_prose(bad_content: str) -> None:
    parser = get_parser("json_bbox", mode="DETECTION")
    with pytest.raises(ParserError) as exc_info:
        parser.parse(bad_content, ["A"])
    assert exc_info.value.error_code == "PARSE_ERROR"


def test_json_bbox_rejects_non_string() -> None:
    parser = get_parser("json_bbox", mode="DETECTION")
    with pytest.raises(ParserError):
        parser.parse([], ["A"])  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Prompt builder tests
# ---------------------------------------------------------------------------


def test_prompt_builders_cover_all_profiles_chinese_names_and_descriptions() -> None:
    targets = [
        {"target_id": "t_1", "name": "挖掘机", "description": "excavator, yellow arm"},
        {"target_id": "t_2", "name": "安全帽", "description": ""},
        {"target_id": "t_3", "name": "吊车", "description": "tower or mobile crane"},
    ]

    wevisone_prompt = build_detection_prompt(targets, parser_profile="wevisone_token")
    assert (
        wevisone_prompt
        == "Locate all the instances that match the following description: 挖掘机. 安全帽. 吊车."
    )

    bbox_prompt = build_detection_prompt(
        targets, parser_profile="json_bbox", coord_space="pixels"
    )
    assert bbox_prompt.startswith('Targets: ["挖掘机", "安全帽", "吊车"]')
    assert "in sent-image pixels" in bbox_prompt
    assert "JSON array" in bbox_prompt
    assert "or []" in bbox_prompt

    cls_prompt = build_classification_prompt(targets)
    assert cls_prompt.startswith('Targets: ["挖掘机", "安全帽", "吊车"]')
    assert "- 挖掘机: excavator, yellow arm" in cls_prompt
    assert "true or false" in cls_prompt
    assert "no omissions" in cls_prompt

    assert build_batch_prompt(targets, mode="DETECTION") == build_detection_prompt(
        targets, parser_profile="json_bbox"
    )
    assert build_batch_prompt(
        targets, mode="DETECTION", parser_profile="wevisone_token"
    ) == wevisone_prompt
    assert build_batch_prompt(targets, mode="CLASSIFICATION") == cls_prompt
    assert build_batch_prompt(
        targets, mode="CLASSIFICATION", parser_profile="json_cls"
    ) == cls_prompt


def test_prompt_builders_enforce_profile_mode_and_coord_space_contracts() -> None:
    targets = [{"target_id": "t_1", "name": "挖掘机"}]

    with pytest.raises(ParserError):
        build_detection_prompt(targets, parser_profile="json_cls")
    with pytest.raises(ParserError):
        build_batch_prompt(targets, mode="DETECTION", parser_profile="json_cls")
    with pytest.raises(ParserError):
        build_batch_prompt(targets, mode="CLASSIFICATION", parser_profile="wevisone_token")
    with pytest.raises(ParserError):
        build_batch_prompt(targets, mode="CLASSIFICATION", parser_profile="json_bbox")
    with pytest.raises(ValueError):
        build_detection_prompt(targets, parser_profile="json_bbox", coord_space="invalid")


def test_build_chat_messages_keeps_image_strictly_before_text() -> None:
    msgs = build_chat_messages(
        "data:image/jpeg;base64,ABC",
        "Targets: [\"挖掘机\"]",
        system_prompt="Be strict.",
    )
    assert len(msgs) == 2
    assert msgs[0] == {"role": "system", "content": "Be strict."}
    assert msgs[1]["role"] == "user"
    assert msgs[1]["content"] == [
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,ABC"}},
        {"type": "text", "text": 'Targets: ["挖掘机"]'},
    ]
