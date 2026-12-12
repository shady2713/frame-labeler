import base64
import io
import json
import os
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import quote

import pytest
from PIL import Image, ImageChops

from frame_labeler.inference.guardrails import TileRegion
from frame_labeler.inference.openai_client import prepare_tile_image_url

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/phase0_probe_model.py"
FIXTURES = ROOT / "tests/fixtures/phase0_model"
SAMPLE = FIXTURES / "single_small_target.png"
CASES = json.loads((FIXTURES / "synthetic_responses.json").read_text(encoding="utf-8"))


def completion(content="[]", finish_reason="stop", **fields):
    return {
        **fields,
        "choices": [{"finish_reason": finish_reason, "message": {"content": content}}],
    }


@pytest.fixture
def openai_server():
    servers = []

    def start(respond):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                request = {
                    "path": self.path,
                    "headers": dict(self.headers.items()),
                    "body": body,
                    "payload": json.loads(body),
                }
                requests.append(request)
                status, response = respond(len(requests) - 1, request)
                data = json.dumps(response, ensure_ascii=True).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        servers.append((server, thread))
        thread.start()
        return f"http://127.0.0.1:{server.server_port}/v1", requests

    yield start
    for server, thread in servers:
        server.shutdown()
        server.server_close()
        thread.join()


def run_probe(tmp_path, *args, base_url=None, env=None, prefix="probe"):
    output = tmp_path / prefix
    command = [sys.executable, "-B", str(SCRIPT), "--output-prefix", str(output)]
    if base_url is not None:
        command += ["--base-url", base_url]
    result = subprocess.run(
        [*command, *map(str, args)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    raw_json = output.with_suffix(".json").read_bytes()
    raw_markdown = output.with_suffix(".md").read_bytes()
    assert b"\r" not in raw_json + raw_markdown
    return json.loads(raw_json), raw_markdown.decode("utf-8"), result


def empty_for_profile(profile, targets):
    if profile == "json_cls":
        return completion(json.dumps(dict.fromkeys(targets, False)))
    return completion("None" if profile == "wevisone_token" else "[]")


@pytest.mark.parametrize("case", CASES, ids=[case["id"] for case in CASES])
def test_synthetic_responses_over_http(case, openai_server, tmp_path):
    targets, profile = case["targets"], case["profile"]
    tile_index = case["tile_index"]
    retries = int(case["id"].startswith("c09_"))
    responses = [empty_for_profile(profile, targets)] * tile_index + [case["response"]] * (
        retries + 1
    )
    tile_count = {"FULL": 1, "GRID_2X2": 4, "GRID_3X3": 9}[case["tile_mode"]]
    responses += [empty_for_profile(profile, targets)] * (tile_count - tile_index - 1)

    def respond(index, _request):
        actual_case = tile_index <= index <= tile_index + retries
        return case["http_status"] if actual_case else 200, responses[index]

    url, requests = openai_server(respond)
    target_args = [part for target in targets for part in ("--target", target)]
    report, _, _ = run_probe(
        tmp_path,
        "--profile",
        profile,
        "--tile-mode",
        case["tile_mode"],
        "--retries",
        retries,
        *target_args,
        *case["options"],
        SAMPLE,
        base_url=url,
    )
    assert report["verification_status"] == "UNVERIFIED_SYNTHETIC"
    assert len(requests) == len(responses)
    scenario = report["scenarios"][0]
    frame = scenario["frames"][0]
    batch = frame["batches"][tile_index]
    expected = case["expected"]
    assert batch["error"] == expected["error"]
    assert batch["judgments"] == expected["judgments"]
    assert [attempt["error"] for attempt in batch["attempts"]] == [expected["error"]] * (
        retries + 1
    )
    assert all(attempt["http_status"] == case["http_status"] for attempt in batch["attempts"])
    assert all(attempt["raw_response"] == case["response"] for attempt in batch["attempts"])
    assert [
        box["filtered_reason"] for box in batch["detections"] if box["filtered_reason"] is not None
    ] == expected["filtered"]
    if expected["bbox"] is not None:
        assert batch["detections"][0]["bbox"] == pytest.approx(expected["bbox"])
        assert batch["detections"][0]["touches_tile_edge"] is expected["touches_tile_edge"]
    if expected["error"]:
        assert frame["status"] == "FAILED"
        assert all(state["label"] is None for state in frame["judgments"].values())
        assert scenario["metrics"]["frames_completed"] == 0
    if case["id"] == "c08_positive_and_filtered_only":
        assert frame["status"] == "COMPLETED"
        assert frame["fully_judged"] is False
        assert {name: state["label"] for name, state in frame["judgments"].items()} == {
            "A": 1,
            "B": None,
        }
    if case["id"] == "local_clip_pixels_before_offset":
        assert batch["sent_size"] == [208, 156]
        assert batch["tile_extent"] == [352, 264, 768, 576]


def test_payload_order_grid_geometry_and_batch_matrix(openai_server, tmp_path):
    url, requests = openai_server(lambda *_: (200, completion()))
    report, _, _ = run_probe(
        tmp_path,
        "--profile",
        "json_bbox",
        "--model",
        "probe-model",
        "--tile-mode",
        "FULL",
        "--tile-mode",
        "GRID_2X2",
        "--tile-mode",
        "GRID_3X3",
        "--batch-size",
        2,
        "--batch-size",
        3,
        "--max-image-edge",
        200,
        "--target",
        "A",
        "--target",
        "B",
        "--target",
        "C",
        SAMPLE,
        base_url=url,
    )
    extents = {
        "FULL": [(0, 0, 768, 576)],
        "GRID_2X2": [(x, y, x + 416, y + 312) for y in (0, 264) for x in (0, 352)],
        "GRID_3X3": [(x, y, x + 285, y + 214) for y in (0, 181, 362) for x in (0, 242, 483)],
    }
    assert report["configuration"]["overlap"] == 0.15
    assert report["configuration"]["image_format"] == "jpeg"
    assert report["configuration"]["sent_image_format"] == "JPEG"
    assert report["configuration"]["sent_image_mime_type"] == "image/jpeg"
    assert report["configuration"]["jpeg_quality"] == 92
    assert report["configuration"]["matches_production_encoding"] is True
    assert report["configuration"]["production_deviation"] is None
    assert report["configuration"]["encoding_deviations"] == []
    assert len(requests) == 42
    request_iter = iter(requests)
    for scenario in report["scenarios"]:
        mode, size = scenario["tile_mode"], scenario["batch_size"]
        batches = scenario["frames"][0]["batches"]
        assert len(batches) == len(extents[mode]) * (2 if size == 2 else 1)
        for batch in batches:
            expected_extent = extents[mode][batch["tile_index"]]
            assert batch["tile_extent"] == list(expected_extent)
            request = next(request_iter)
            payload = request["payload"]
            assert request["path"] == "/v1/chat/completions"
            assert payload["model"] == "probe-model"
            assert payload["stream"] is False
            assert len(payload["messages"]) == 1
            message = payload["messages"][0]
            assert message["role"] == "user"
            assert [item["type"] for item in message["content"]] == ["image_url", "text"]
            image_content, text_content = message["content"]
            sent_url = image_content["image_url"]["url"]
            encoding, image_data = sent_url.split(",", 1)
            assert encoding == "data:image/jpeg;base64"
            sent_size = (200, 150)
            tile_region = TileRegion(
                tile_index=batch["tile_index"],
                left=expected_extent[0],
                top=expected_extent[1],
                width=expected_extent[2] - expected_extent[0],
                height=expected_extent[3] - expected_extent[1],
                is_grid=mode != "FULL",
            )
            prod_url, prod_size = prepare_tile_image_url(SAMPLE, tile_region, max_image_edge=200)
            assert prod_size == sent_size
            assert sent_url == prod_url
            with Image.open(io.BytesIO(base64.b64decode(image_data))) as sent:
                assert sent.format == "JPEG"
                assert sent.size == sent_size
            # Targets are batched consecutively, even when the last batch is shorter.
            targets = (
                ["A", "B", "C"]
                if size == 3
                else (["A", "B"] if batch["batch_index"] == 0 else ["C"])
            )
            assert batch["targets"] == targets
            assert text_content["text"].splitlines()[0] == "Targets: " + json.dumps(targets)
    assert next(request_iter, None) is None


def test_image_format_png_opt_in_records_deviation(openai_server, tmp_path):
    url, requests = openai_server(lambda *_: (200, completion()))
    report, markdown, _ = run_probe(
        tmp_path,
        "--profile",
        "json_bbox",
        "--image-format",
        "png",
        "--max-image-edge",
        200,
        "--target",
        "A",
        SAMPLE,
        base_url=url,
    )
    assert len(requests) == 1
    cfg = report["configuration"]
    assert cfg["image_format"] == "png"
    assert cfg["sent_image_format"] == "PNG"
    assert cfg["sent_image_mime_type"] == "image/png"
    assert cfg["jpeg_quality"] is None
    assert cfg["matches_production_encoding"] is False
    assert cfg["production_deviation"] is not None
    assert "png" in cfg["production_deviation"].lower()
    assert len(cfg["encoding_deviations"]) == 1
    assert "matches_production_encoding=False" in markdown
    assert "Production encoding deviation" in markdown
    assert "DEVIATION:" in markdown

    image_content = requests[0]["payload"]["messages"][0]["content"][0]
    encoding, image_data = image_content["image_url"]["url"].split(",", 1)
    assert encoding == "data:image/png;base64"
    sent_size = (200, 150)
    with Image.open(SAMPLE) as original:
        expected_image = original.convert("RGB").resize(sent_size, Image.Resampling.BILINEAR)
    with Image.open(io.BytesIO(base64.b64decode(image_data))) as sent:
        assert sent.format == "PNG"
        assert sent.size == sent_size
        assert ImageChops.difference(sent, expected_image).getbbox() is None


def test_blank_filter_comparison_and_requests(openai_server, tmp_path):
    url, requests = openai_server(lambda *_: (200, completion()))
    report, markdown, _ = run_probe(tmp_path, "--profile", "json_bbox", base_url=url)
    comparison = report["blank_filter_comparison"]
    rows = {row["frame_id"]: row for row in comparison["frames"]}
    assert len(rows) == 11
    assert len(requests) == 7
    assert comparison["cohorts"] == {
        "blank_intercept": {"total": 4, "off": 0, "on": 4, "off_rate": 0.0, "on_rate": 1.0},
        "valid_retained": {"total": 7, "off": 7, "on": 7, "off_rate": 1.0, "on_rate": 1.0},
    }
    for frame_id, mean, reasons in (
        ("pure_black", 0, ["SOLID", "BLACK"]),
        ("pure_white", 255, ["SOLID", "WHITE"]),
        ("solid_gray", 110, ["SOLID"]),
        ("solid_blue", 63, ["SOLID"]),
    ):
        row = rows[frame_id]
        assert row["expected_blank"] is True
        assert row["filter_off"] == "RETAINED"
        assert row["filter_on"] == "SKIPPED_BLANK"
        assert row["reasons"] == reasons
        assert row["metrics"] == {
            "size": [640, 480],
            "luma_mean": mean,
            "luma_std": 0.0,
            "p01": mean,
            "p99": mean,
            "luma_range": 0,
            "max_block_std": 0.0,
        }
    limits = report["configuration"]["blank_filter_thresholds"]
    flat = rows["flat_tiny_target"]["metrics"]
    assert flat["luma_std"] <= limits["solid_std_max"]
    assert flat["luma_range"] == flat["p99"] - flat["p01"] <= limits["solid_range_max"]
    assert flat["max_block_std"] > limits["solid_block_std_max"]
    dark = rows["low_light_target"]["metrics"]
    assert dark["luma_mean"] <= limits["black_mean_max"]
    assert dark["luma_std"] <= limits["black_std_max"]
    assert dark["max_block_std"] > limits["solid_block_std_max"]
    assert (
        rows["flat_tiny_target"]["filter_on"] == rows["low_light_target"]["filter_on"] == "RETAINED"
    )

    off, _, _ = run_probe(
        tmp_path, "--profile", "json_bbox", "--no-blank-filter", base_url=url, prefix="off"
    )
    assert len(requests) == 18
    assert off["scenarios"][0]["metrics"]["frames_skipped_blank"] == 0
    assert off["blank_filter_comparison"] == comparison
    assert "4/4 (100.0%)" in markdown
    assert "7/7 (100.0%)" in markdown

    sensitive, _, _ = run_probe(
        tmp_path,
        "--profile",
        "json_bbox",
        "--solid-block-std-max",
        255,
        base_url=url,
        prefix="threshold",
    )
    sensitive_rows = {
        row["frame_id"]: row for row in sensitive["blank_filter_comparison"]["frames"]
    }
    assert sensitive_rows["flat_tiny_target"]["reasons"] == ["SOLID"]
    assert sensitive_rows["low_light_target"]["reasons"] == ["SOLID", "BLACK"]


def test_reports_redact_echoes_and_measure_actual_request_bodies(openai_server, tmp_path):
    fake_secret = 'unit-key-5w#!|"'
    env = {**os.environ, "PHASE0_TEST_TOKEN": fake_secret}

    def respond(index, request):
        if index == 0:
            return 429, {
                "message": request["headers"]["Authorization"],
                fake_secret: quote(fake_secret, safe=""),
            }
        return 200, completion(bearer_echo=fake_secret)

    url, requests = openai_server(respond)
    report, markdown, result = run_probe(
        tmp_path,
        "--profile",
        "json_bbox",
        "--model",
        f"probe-{fake_secret}",
        "--api-key-env",
        "PHASE0_TEST_TOKEN",
        "--retries",
        1,
        "--apc",
        "on",
        "--cache-state",
        "warm",
        "--server-version",
        "test-vllm",
        "--target",
        "A",
        SAMPLE,
        base_url=url,
        env=env,
    )
    assert len(requests) == 2
    assert all(
        request["headers"]["Authorization"] == "Bearer " + fake_secret for request in requests
    )
    assert result.stdout == result.stderr == ""
    for output in (json.dumps(report), markdown):
        assert fake_secret not in output
        assert quote(fake_secret, safe="") not in output
        assert json.dumps(fake_secret)[1:-1] not in output
        assert "[REDACTED]" in output
    assert report["verification_status"] == "UNVERIFIED_SYNTHETIC"
    assert 'verification_status: "UNVERIFIED_SYNTHETIC"' in markdown
    assert report["configuration"]["model"] == "probe-[REDACTED]"
    assert report["configuration"]["server_version"] == "test-vllm"

    scenario = report["scenarios"][0]
    frame = scenario["frames"][0]
    attempts = frame["batches"][0]["attempts"]
    assert attempts[0]["error"] == "HTTP_429"
    assert attempts[0]["raw_response"] == {
        "message": "Bearer [REDACTED]",
        "[REDACTED]": "[REDACTED]",
    }
    assert attempts[1]["error"] is None
    assert frame["status"] == "COMPLETED"
    metrics = scenario["metrics"]
    upload_bytes = sum(len(request["body"]) for request in requests)
    assert metrics["requests_attempted"] == 2
    assert metrics["frames_completed"] == metrics["frames_fully_judged"] == 1
    assert metrics["upload_bytes"] == metrics["attempted_upload_bytes"] == upload_bytes
    assert metrics["completed_frames_per_minute"] == pytest.approx(60 / metrics["elapsed_seconds"])
    assert metrics["upload_bandwidth_mb_s"] == pytest.approx(
        upload_bytes / 1e6 / metrics["elapsed_seconds"]
    )
    low, high = sorted(attempt["elapsed_seconds"] for attempt in attempts)
    assert low > 0
    assert metrics["request_latency_p50_seconds"] == pytest.approx(low + (high - low) * 0.5)
    assert metrics["request_latency_p95_seconds"] == pytest.approx(low + (high - low) * 0.95)
    assert "HTTP P95 (s)" in markdown
    assert "Upload MB/s" in markdown


def test_unconfirmed_exhaustiveness_keeps_omitted_targets_unjudged(openai_server, tmp_path):
    url, _ = openai_server(
        lambda *_: (200, completion('[{"target":"A","bbox":[100,100,200,200]}]'))
    )
    report, _, _ = run_probe(
        tmp_path,
        "--profile",
        "json_bbox",
        "--no-assume-exhaustive",
        "--target",
        "A",
        "--target",
        "B",
        SAMPLE,
        base_url=url,
    )
    entry = report["scenarios"][0]["frames"][0]
    assert entry["batches"][0]["judgments"] == {
        "A": {"status": "POSITIVE", "reason": None},
        "B": {"status": "UNJUDGED", "reason": "UNCONFIRMED_EXHAUSTIVENESS"},
    }
    assert entry["judgments"]["B"]["label"] is None


def test_incomplete_grid_coverage_keeps_partial_positive(openai_server, tmp_path):
    def respond(index, _request):
        if index == 0:
            return 200, completion('[{"target":"A","bbox":[100,100,200,200]}]')
        return 200, completion(finish_reason="length" if index == 3 else "stop")

    url, _ = openai_server(respond)
    report, _, _ = run_probe(
        tmp_path,
        "--profile",
        "json_bbox",
        "--tile-mode",
        "GRID_2X2",
        "--target",
        "A",
        "--target",
        "B",
        SAMPLE,
        base_url=url,
    )
    frame = report["scenarios"][0]["frames"][0]
    assert frame["judgments"] == {
        "A": {"status": "PRESENT", "label": 1, "partial_coverage": True},
        "B": {"status": "UNJUDGED", "label": None, "partial_coverage": False},
    }
    assert frame["fully_judged"] is False
    assert frame["status"] == "FAILED"


def test_standalone_mock_and_absent_latency_samples(tmp_path):
    report, markdown, _ = run_probe(tmp_path, FIXTURES / "pure_black.png", "--target", "A")
    metrics = report["scenarios"][0]["metrics"]
    assert report["verification_status"] == "UNVERIFIED_SYNTHETIC"
    assert metrics["requests_attempted"] == metrics["upload_bytes"] == 0
    assert metrics["request_latency_p50_seconds"] is None
    assert metrics["request_latency_p95_seconds"] is None
    assert "N/A" in markdown

    live_mock, _, _ = run_probe(
        tmp_path, SAMPLE, "--target", "A", "--profile", "json_cls", prefix="mock"
    )
    frame = live_mock["scenarios"][0]["frames"][0]
    assert frame["status"] == "COMPLETED"
    assert frame["judgments"]["A"]["label"] == 0


def test_similar_frames_are_distinct_with_small_pixel_change():
    with (
        Image.open(FIXTURES / "similar_a.png") as frame_a,
        Image.open(FIXTURES / "similar_b.png") as frame_b,
    ):
        left, top, right, bottom = ImageChops.difference(frame_a, frame_b).getbbox()
        assert 0 < right - left <= 20
        assert 0 < bottom - top <= 15


def test_calibrated_wevisone_ref_box_over_http(openai_server, tmp_path):
    content = (
        "<ref>white van</ref><box><100><110><210><230>,<500><500><600><600></box>, "
        "<ref>helicopter</ref><box>none</box>"
    )
    url, requests = openai_server(lambda *_: (200, completion(content)))
    report, _, _ = run_probe(
        tmp_path,
        "--profile",
        "wevisone_token",
        "--tile-mode",
        "FULL",
        "--target",
        "white van",
        "--target",
        "helicopter",
        SAMPLE,
        base_url=url,
    )
    assert len(requests) == 1
    sent_text = requests[0]["payload"]["messages"][0]["content"][1]["text"]
    assert sent_text == (
        "Locate all the instances that match the following description: white van. helicopter."
    )
    frame = report["scenarios"][0]["frames"][0]
    assert frame["status"] == "COMPLETED"
    assert frame["fully_judged"] is True
    assert frame["judgments"] == {
        "white van": {"status": "PRESENT", "label": 1, "partial_coverage": False},
        "helicopter": {"status": "ABSENT", "label": 0, "partial_coverage": False},
    }
    valid_boxes = [
        det for det in frame["batches"][0]["detections"] if det["filtered_reason"] is None
    ]
    assert len(valid_boxes) == 2
