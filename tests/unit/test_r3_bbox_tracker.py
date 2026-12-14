"""Black-box acceptance and regression tests for R3 BBox tracking & interpolation."""

from __future__ import annotations

import ast
import importlib.util
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
JS_ROOT = REPO_ROOT / "src" / "frame_labeler" / "web" / "js"

_FRONTEND_HELPER_PATH = Path(__file__).with_name("test_audit_fixes_frontend.py")
_SPEC = importlib.util.spec_from_file_location("_audit_fe_helper_r3", _FRONTEND_HELPER_PATH)
assert _SPEC and _SPEC.loader
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)
_run_node_test = _MOD._run_node_test

R3_JS_FILES = [
    JS_ROOT / "components" / "bbox_tracker.js",
    JS_ROOT / "components" / "bbox_viewer.js",
]


def test_r3_tracker_static_redlines_and_syntax() -> None:
    """Enforce zero HTML/eval sinks, LF-only, zero emoji, valid JS syntax, and Py3.10 AST."""
    forbidden = (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "document.write",
        "eval(",
        "new Function",
    )
    for path in R3_JS_FILES:
        assert path.exists(), f"Missing expected JS module: {path}"
        raw = path.read_bytes()
        assert b"\r\n" not in raw, f"CRLF detected in {path}"
        text = raw.decode("utf-8")
        for token in forbidden:
            assert token not in text, f"Forbidden token {token!r} in {path}"
        assert all(ord(ch) < 0x1F000 for ch in text), f"Emoji detected in {path}"
        res = subprocess.run(
            ["node", "--check", str(path)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, f"node --check failed on {path}: {res.stderr}"

    ast.parse(
        Path(__file__).read_text(encoding="utf-8"),
        filename=str(Path(__file__)),
        feature_version=(3, 10),
    )


def test_compute_box_iou_normal_disjoint_and_zero_area() -> None:
    """computeBoxIoU handles identical, overlapping, disjoint, touching, and invalid boxes."""
    res = _run_node_test(
        r"""
        const { computeBoxIoU } = await import(`${WEB_JS_DIR}/components/bbox_tracker.js`);

        const identical = computeBoxIoU(
          { x: 10, y: 20, w: 100, h: 50 },
          { x: 10, y: 20, w: 100, h: 50 }
        );
        const partial = computeBoxIoU(
          { x: 0, y: 0, w: 10, h: 10 },
          { x: 5, y: 0, w: 10, h: 10 }
        );
        const disjoint = computeBoxIoU(
          { x: 0, y: 0, w: 10, h: 10 },
          { x: 50, y: 50, w: 10, h: 10 }
        );
        const touching = computeBoxIoU(
          { x: 0, y: 0, w: 10, h: 10 },
          { x: 10, y: 0, w: 10, h: 10 }
        );
        const zeroW = computeBoxIoU(
          { x: 0, y: 0, w: 0, h: 10 },
          { x: 0, y: 0, w: 10, h: 10 }
        );
        const zeroH = computeBoxIoU(
          { x: 0, y: 0, w: 10, h: 10 },
          { x: 0, y: 0, w: 10, h: 0 }
        );
        const negArea = computeBoxIoU(
          { x: 0, y: 0, w: -5, h: 10 },
          { x: 0, y: 0, w: 10, h: 10 }
        );
        const nullCoords = computeBoxIoU(
          { x: null, y: "", w: true, h: 10 },
          { x: 0, y: 0, w: 10, h: 10 }
        );
        const nullBox = computeBoxIoU(null, { x: 0, y: 0, w: 10, h: 10 });

        console.log(JSON.stringify({
          identical,
          partial,
          disjoint,
          touching,
          zeroW,
          zeroH,
          negArea,
          nullCoords,
          nullBox,
        }));
        """
    )
    assert abs(float(res["identical"]) - 1.0) < 1e-9
    assert abs(float(res["partial"]) - (1.0 / 3.0)) < 1e-6
    assert res["disjoint"] == 0
    assert res["touching"] == 0
    assert res["zeroW"] == 0
    assert res["zeroH"] == 0
    assert res["negArea"] == 0
    assert res["nullCoords"] == 0
    assert res["nullBox"] == 0


def test_build_endpoint_track_model_association_class_gap_failure_and_guards() -> None:
    """buildEndpointTrackModel links moving boxes, enforces class separation, bridges 1-frame gaps,
    closes tracks after 2+ missed frames, skips failed frames, rejects non-finite coords, and
    falls back to sessionFrames PTS."""
    res = _run_node_test(
        r"""
        const {
          buildEndpointTrackModel,
        } = await import(`${WEB_JS_DIR}/components/bbox_tracker.js`);

        // 1. Moving boxes across 3 frames + class separation at identical coords
        const sessionA = [
          { file_name: "f0.jpg", frame_index: 0, width: 1000, height: 1000, actual_pts_ms: 1000 },
          { file_name: "f1.jpg", frame_index: 1, width: 1000, height: 1000, actual_pts_ms: 2000 },
          { file_name: "f2.jpg", frame_index: 2, width: 1000, height: 1000, actual_pts_ms: 3000 },
        ];
        const epMovingAndClass = {
          endpoint_id: "ep1",
          ok: true,
          frames: [
            {
              file_name: "f0.jpg",
              ok: true,
              detections: [
                {
                  target_id: "t_car", target_name: "car",
                  x: 100, y: 200, w: 80, h: 50, confidence: 0.9,
                },
                {
                  target_id: "t_bus", target_name: "bus",
                  x: 500, y: 500, w: 120, h: 80, confidence: 0.85,
                },
              ],
            },
            {
              file_name: "f1.jpg",
              ok: true,
              detections: [
                {
                  target_id: "t_car", target_name: "car",
                  x: 140, y: 205, w: 82, h: 50, confidence: 0.91,
                },
                // Same location as t_bus in f0, different target -> MUST NOT merge
                {
                  target_id: "t_truck", target_name: "truck",
                  x: 500, y: 500, w: 120, h: 80, confidence: 0.88,
                },
              ],
            },
            {
              file_name: "f2.jpg",
              ok: true,
              detections: [
                {
                  target_id: "t_car", target_name: "car",
                  x: 180, y: 210, w: 84, h: 52, confidence: 0.92,
                },
              ],
            },
          ],
        };
        const modelA = buildEndpointTrackModel(sessionA, epMovingAndClass);
        const carTracksA = modelA.tracks.filter((t) => t.targetId === "t_car");
        const busTracksA = modelA.tracks.filter((t) => t.targetId === "t_bus");
        const truckTracksA = modelA.tracks.filter((t) => t.targetId === "t_truck");

        // 2. 1-frame missed detection bridging (gapFrames === 2) vs closing after 2+ missed frames
        const sessionGap = [
          { file_name: "g0.jpg", frame_index: 0, width: 1000, height: 1000, actual_pts_ms: 1000 },
          { file_name: "g1.jpg", frame_index: 1, width: 1000, height: 1000, actual_pts_ms: 2000 },
          { file_name: "g2.jpg", frame_index: 2, width: 1000, height: 1000, actual_pts_ms: 3000 },
          { file_name: "g3.jpg", frame_index: 3, width: 1000, height: 1000, actual_pts_ms: 4000 },
          { file_name: "g4.jpg", frame_index: 4, width: 1000, height: 1000, actual_pts_ms: 5000 },
          { file_name: "g5.jpg", frame_index: 5, width: 1000, height: 1000, actual_pts_ms: 6000 },
        ];
        const epGap = {
          endpoint_id: "ep1",
          ok: true,
          frames: [
            {
              file_name: "g0.jpg",
              ok: true,
              detections: [
                { target_id: "t_car", target_name: "car", x: 100, y: 100, w: 60, h: 40 },
              ],
            },
            // g1 missed detection (ok: true, empty) -> gapFrames from g0 to g2 is 2 (bridged!)
            { file_name: "g1.jpg", ok: true, detections: [] },
            {
              file_name: "g2.jpg",
              ok: true,
              detections: [
                { target_id: "t_car", target_name: "car", x: 130, y: 100, w: 60, h: 40 },
              ],
            },
            // g3 and g4 both missed -> track closes, so g5 starts a new track
            { file_name: "g3.jpg", ok: true, detections: [] },
            { file_name: "g4.jpg", ok: true, detections: [] },
            {
              file_name: "g5.jpg",
              ok: true,
              detections: [
                { target_id: "t_car", target_name: "car", x: 135, y: 100, w: 60, h: 40 },
              ],
            },
          ],
        };
        const modelGap = buildEndpointTrackModel(sessionGap, epGap);

        // 3. Isolated failed frame (ok: false) skipped without breaking track
        const epIsolatedFail = {
          endpoint_id: "ep1",
          ok: true,
          frames: [
            {
              file_name: "f0.jpg",
              ok: true,
              detections: [
                { target_id: "t_car", target_name: "car", x: 200, y: 200, w: 60, h: 40 },
              ],
            },
            {
              file_name: "f1.jpg",
              ok: false,
              error_code: "TIMEOUT",
              detections: [],
            },
            {
              file_name: "f2.jpg",
              ok: true,
              detections: [
                { target_id: "t_car", target_name: "car", x: 240, y: 200, w: 60, h: 40 },
              ],
            },
          ],
        };
        const modelFailSkip = buildEndpointTrackModel(sessionA, epIsolatedFail);

        // 4. Reject invalid coords & verify sessionFrames PTS fallback + sorting
        const sessionFallback = [
          {
            file_name: "late.jpg", frame_index: 2, width: 1280, height: 720,
            target_t_ms: 3500, actual_pts_ms: null,
          },
          { file_name: "early.jpg", frame_index: 0, width: 1280, height: 720, actual_pts_ms: 1500 },
        ];
        const epFallbackAndBadCoords = {
          endpoint_id: "ep1",
          ok: true,
          frames: [
            {
              file_name: "early.jpg",
              ok: true,
              // intentionally omits actual_pts_ms, target_t_ms, width, height
              detections: [
                { target_id: "bad_null", target_name: "car", x: null, y: 10, w: 40, h: 40 },
                { target_id: "bad_empty", target_name: "car", x: 10, y: "", w: 40, h: 40 },
                { target_id: "bad_bool_w", target_name: "car", x: 10, y: 10, w: true, h: 40 },
                { target_id: "bad_bool_x", target_name: "car", x: false, y: 10, w: 40, h: 40 },
                { target_id: "bad_zero_w", target_name: "car", x: 10, y: 10, w: 0, h: 40 },
                {
                  target_id: "bad_suppressed", target_name: "car",
                  x: 10, y: 10, w: 40, h: 40, suppressed_by: 1,
                },
                {
                  target_id: "filt_1", target_name: "car",
                  x: 20, y: 20, w: 30, h: 30, filtered_reason: "TOO_SMALL",
                },
                { target_id: "good_1", target_name: "car", x: 100, y: 100, w: 50, h: 50 },
              ],
            },
            {
              file_name: "late.jpg",
              ok: true,
              detections: [
                { target_id: "good_1", target_name: "car", x: 120, y: 100, w: 50, h: 50 },
              ],
            },
          ],
        };
        const modelFallback = buildEndpointTrackModel(sessionFallback, epFallbackAndBadCoords);

        console.log(JSON.stringify({
          carTracksALen: carTracksA.length,
          carTrackAObsCount: carTracksA[0]?.observations?.length ?? 0,
          busTracksALen: busTracksA.length,
          truckTracksALen: truckTracksA.length,
          gapTrackCount: modelGap.tracks.length,
          gapTrackObsCounts: modelGap.tracks.map((t) => t.observations.map((o) => o.frameIdx)),
          failSkipTrackCount: modelFailSkip.tracks.length,
          failSkipObsCount: modelFailSkip.tracks[0]?.observations?.length ?? 0,
          fallbackOrderedNames: modelFallback.frames.map((f) => f.fileName),
          fallbackPts: modelFallback.frames.map((f) => f.ptsMs),
          fallbackDims: modelFallback.frames.map((f) => [f.width, f.height]),
          earlyValidIds: modelFallback.frames[0].validDetections.map((d) => d.target_id),
          earlyFilteredIds: modelFallback.frames[0].filteredDetections.map((d) => d.target_id),
          fallbackTrackCount: modelFallback.tracks.length,
        }));
        """
    )
    assert res["carTracksALen"] == 1
    assert res["carTrackAObsCount"] == 3
    assert res["busTracksALen"] == 1
    assert res["truckTracksALen"] == 1
    assert res["gapTrackCount"] == 2
    assert res["gapTrackObsCounts"] == [[0, 2], [5]]
    assert res["failSkipTrackCount"] == 1
    assert res["failSkipObsCount"] == 2
    assert res["fallbackOrderedNames"] == ["early.jpg", "late.jpg"]
    assert res["fallbackPts"] == [1500, 3500]
    assert res["fallbackDims"] == [[1280, 720], [1280, 720]]
    assert res["earlyValidIds"] == ["good_1"]
    assert res["earlyFilteredIds"] == ["filt_1"]
    assert res["fallbackTrackCount"] == 1


def test_evaluate_tracked_boxes_at_time_interpolation_fade_failures_and_seek() -> None:
    """evaluateTrackedBoxesAtTime covers outside, linear interpolation, fade-out/in,
    failed sampled frame suppression, bothBoundsFailed, showFiltered, and explicit-seek override."""
    res = _run_node_test(
        r"""
        const {
          buildEndpointTrackModel,
          evaluateTrackedBoxesAtTime,
        } = await import(`${WEB_JS_DIR}/components/bbox_tracker.js`);

        // 1. Empty / all-failed model
        const emptyEval = evaluateTrackedBoxesAtTime(buildEndpointTrackModel([], null), 1000);
        const allFailModel = buildEndpointTrackModel(
          [
            { file_name: "f0.jpg", frame_index: 0, width: 640, height: 360, actual_pts_ms: 1000 },
            { file_name: "f1.jpg", frame_index: 1, width: 640, height: 360, actual_pts_ms: 3000 },
          ],
          {
            endpoint_id: "ep1",
            ok: false,
            error_code: "CONNECTION_ERROR",
            frames: [
              { file_name: "f0.jpg", ok: false, error_code: "CONNECTION_ERROR", detections: [] },
              { file_name: "f1.jpg", ok: false, error_code: "CONNECTION_ERROR", detections: [] },
            ],
          }
        );
        const allFailEval = evaluateTrackedBoxesAtTime(allFailModel, 2000);

        // 2. Smooth interpolation + outside bounds + TrackedDet schema + showFiltered
        const session2 = [
          {
            file_name: "frame_000.jpg", frame_index: 0,
            width: 640, height: 360, actual_pts_ms: 1000,
          },
          {
            file_name: "frame_001.jpg", frame_index: 1,
            width: 640, height: 360, actual_pts_ms: 3000,
          },
        ];
        const ep2 = {
          endpoint_id: "ep1",
          ok: true,
          frames: [
            {
              file_name: "frame_000.jpg",
              ok: true,
              detections: [
                {
                  target_id: "t_car",
                  target_name: "car",
                  x: 100,
                  y: 200,
                  w: 40,
                  h: 20,
                  confidence: 0.8,
                  filtered_reason: null,
                  suppressed_by: null,
                },
                {
                  target_id: "t_car",
                  target_name: "car",
                  x: 10,
                  y: 10,
                  w: 5,
                  h: 5,
                  confidence: 0.3,
                  filtered_reason: "TOO_SMALL",
                  suppressed_by: null,
                },
              ],
            },
            {
              file_name: "frame_001.jpg",
              ok: true,
              detections: [
                {
                  target_id: "t_car",
                  target_name: "car",
                  x: 200,
                  y: 240,
                  w: 80,
                  h: 40,
                  confidence: 1.0,
                  filtered_reason: null,
                  suppressed_by: null,
                },
              ],
            },
          ],
        };
        const model2 = buildEndpointTrackModel(session2, ep2);
        const outsideBefore = evaluateTrackedBoxesAtTime(model2, 0, { toleranceMs: 250 });
        const outsideAfter = evaluateTrackedBoxesAtTime(model2, 4000, { toleranceMs: 250 });
        const withinEdgeTol = evaluateTrackedBoxesAtTime(model2, 800, { toleranceMs: 250 });
        const mid2000 = evaluateTrackedBoxesAtTime(model2, 2000, {
          toleranceMs: 250,
          showFiltered: true,
        });
        const quarter1500 = evaluateTrackedBoxesAtTime(model2, 1500, { toleranceMs: 250 });
        const sampled1000WithFiltered = evaluateTrackedBoxesAtTime(model2, 1000, {
          toleranceMs: 250,
          showFiltered: true,
        });
        const sampled1000NoFiltered = evaluateTrackedBoxesAtTime(model2, 1000, {
          toleranceMs: 250,
          showFiltered: false,
        });

        // 3. Explicit-seek override before <video> metadata loads (currentMs === 0)
        const seekOverride = evaluateTrackedBoxesAtTime(model2, 0, {
          toleranceMs: 250,
          isExplicitSeek: true,
          explicitSeekFrameName: "frame_001.jpg",
        });
        const pausedSeekOverride = evaluateTrackedBoxesAtTime(model2, 0, {
          toleranceMs: 250,
          isPaused: true,
          explicitSeekFrameName: "frame_000.jpg",
        });

        // 4. Unmatched track fade-out (segAlpha < 0.65) and fade-in (segAlpha > 0.35)
        const epFade = {
          endpoint_id: "ep1",
          ok: true,
          frames: [
            {
              file_name: "frame_000.jpg",
              ok: true,
              detections: [{ target_id: "t_a", target_name: "A", x: 40, y: 40, w: 50, h: 50 }],
            },
            {
              file_name: "frame_001.jpg",
              ok: true,
              detections: [{ target_id: "t_b", target_name: "B", x: 300, y: 200, w: 50, h: 50 }],
            },
          ],
        };
        const modelFade = buildEndpointTrackModel(session2, epFade);
        // segAlpha = 0.25 (1500ms): A fading out, B not faded in yet
        const fade1500 = evaluateTrackedBoxesAtTime(modelFade, 1500, { toleranceMs: 250 });
        // segAlpha = 0.50 (2000ms): A still fading out, B fading in
        const fade2000 = evaluateTrackedBoxesAtTime(modelFade, 2000, { toleranceMs: 250 });
        // segAlpha = 0.75 (2500ms): A gone, B fading in
        const fade2500 = evaluateTrackedBoxesAtTime(modelFade, 2500, { toleranceMs: 250 });

        // 5. Failed sampled frame suppression & bothBoundsFailed
        const session3 = [
          { file_name: "f0.jpg", frame_index: 0, width: 640, height: 360, actual_pts_ms: 1000 },
          { file_name: "f1.jpg", frame_index: 1, width: 640, height: 360, actual_pts_ms: 2000 },
          { file_name: "f2.jpg", frame_index: 2, width: 640, height: 360, actual_pts_ms: 3000 },
        ];
        const epMidFail = {
          endpoint_id: "ep1",
          ok: true,
          frames: [
            {
              file_name: "f0.jpg",
              ok: true,
              detections: [
                { target_id: "t_car", target_name: "car", x: 100, y: 100, w: 50, h: 50 },
              ],
            },
            { file_name: "f1.jpg", ok: false, error_code: "TIMEOUT", detections: [] },
            {
              file_name: "f2.jpg",
              ok: true,
              detections: [
                { target_id: "t_car", target_name: "car", x: 200, y: 100, w: 50, h: 50 },
              ],
            },
          ],
        };
        const modelMidFail = buildEndpointTrackModel(session3, epMidFail);
        const atFailedSampled = evaluateTrackedBoxesAtTime(modelMidFail, 2000, {
          toleranceMs: 250,
        });
        const between0And1 = evaluateTrackedBoxesAtTime(modelMidFail, 1500, { toleranceMs: 250 });

        const epTwoBoundsFail = {
          endpoint_id: "ep1",
          ok: true,
          frames: [
            { file_name: "f0.jpg", ok: false, error_code: "TIMEOUT", detections: [] },
            { file_name: "f1.jpg", ok: false, error_code: "TIMEOUT", detections: [] },
            {
              file_name: "f2.jpg",
              ok: true,
              detections: [
                { target_id: "t_car", target_name: "car", x: 200, y: 100, w: 50, h: 50 },
              ],
            },
          ],
        };
        const modelTwoFail = buildEndpointTrackModel(session3, epTwoBoundsFail);
        const bothBoundsFailEval = evaluateTrackedBoxesAtTime(modelTwoFail, 1500, {
          toleranceMs: 250,
        });

        console.log(JSON.stringify({
          emptyEval,
          allFailEval,
          outsideBefore,
          outsideAfter,
          withinEdgeTolCount: withinEdgeTol.boxes.length,
          withinEdgeTolMode: withinEdgeTol.mode,
          mid2000,
          quarter1500,
          sampled1000WithFilteredCount: sampled1000WithFiltered.boxes.length,
          sampled1000NoFilteredCount: sampled1000NoFiltered.boxes.length,
          seekOverrideMode: seekOverride.mode,
          seekOverrideFrameIdx: seekOverride.activeFrameIndex,
          seekOverrideX: seekOverride.boxes[0]?.x,
          pausedSeekMode: pausedSeekOverride.mode,
          pausedSeekFrameIdx: pausedSeekOverride.activeFrameIndex,
          pausedSeekX: pausedSeekOverride.boxes[0]?.x,
          fade1500: fade1500.boxes.map((b) => ({ id: b.target_id, opacity: b.opacity })),
          fade2000: fade2000.boxes.map((b) => ({ id: b.target_id, opacity: b.opacity })),
          fade2500: fade2500.boxes.map((b) => ({ id: b.target_id, opacity: b.opacity })),
          atFailedSampled,
          between0And1Mode: between0And1.mode,
          between0And1X: between0And1.boxes[0]?.x,
          bothBoundsFailEval,
        }));
        """
    )

    assert res["emptyEval"]["mode"] == "none"
    assert res["emptyEval"]["boxes"] == []
    assert res["allFailEval"]["mode"] == "none"
    assert res["allFailEval"]["bothBoundsFailed"] is True

    assert res["outsideBefore"]["mode"] == "outside"
    assert res["outsideBefore"]["boxes"] == []
    assert res["outsideAfter"]["mode"] == "outside"
    assert res["outsideAfter"]["boxes"] == []
    assert res["withinEdgeTolMode"] == "sampled"
    assert res["withinEdgeTolCount"] == 1

    mid = res["mid2000"]
    assert mid["mode"] == "interpolated"
    assert mid["prevFrameIndex"] == 0
    assert mid["nextFrameIndex"] == 1
    assert len(mid["boxes"]) == 1  # filtered detections must NOT appear during interpolated mode
    b = mid["boxes"][0]
    assert b["x"] == 150
    assert b["y"] == 220
    assert b["w"] == 60
    assert b["h"] == 30
    assert b["opacity"] == 1
    assert b["interpolated"] is True
    assert b["target_id"] == "t_car"
    assert b["target_name"] == "car"
    assert b["filtered_reason"] is None
    assert b["suppressed_by"] is None
    assert isinstance(b["track_id"], str) and len(b["track_id"]) > 0

    q = res["quarter1500"]["boxes"][0]
    assert q["x"] == 125
    assert q["y"] == 210
    assert q["w"] == 50
    assert q["h"] == 25
    assert q["interpolated"] is True

    assert res["sampled1000WithFilteredCount"] == 2
    assert res["sampled1000NoFilteredCount"] == 1

    assert res["seekOverrideMode"] == "sampled"
    assert res["seekOverrideFrameIdx"] == 1
    assert res["seekOverrideX"] == 200
    assert res["pausedSeekMode"] == "sampled"
    assert res["pausedSeekFrameIdx"] == 0
    assert res["pausedSeekX"] == 100

    # Fade-out / fade-in checks
    assert [x["id"] for x in res["fade1500"]] == ["t_a"]
    assert 0.55 < res["fade1500"][0]["opacity"] < 0.70
    assert [x["id"] for x in res["fade2000"]] == ["t_a", "t_b"]
    assert 0.15 < res["fade2000"][0]["opacity"] < 0.35
    assert 0.15 < res["fade2000"][1]["opacity"] < 0.35
    assert [x["id"] for x in res["fade2500"]] == ["t_b"]
    assert 0.55 < res["fade2500"][0]["opacity"] < 0.70

    # Failed sampled frame suppression & bothBoundsFailed
    assert res["atFailedSampled"]["failedSampledFrame"] is True
    assert res["atFailedSampled"]["boxes"] == []
    assert res["between0And1Mode"] == "interpolated"
    assert res["between0And1X"] == 125
    assert res["bothBoundsFailEval"]["mode"] == "interpolated"
    assert res["bothBoundsFailEval"]["bothBoundsFailed"] is True
    assert res["bothBoundsFailEval"]["boxes"] == []


def test_bbox_viewer_supports_per_detection_opacity_without_breaking_defaults() -> None:
    """bbox_viewer.js respects det.opacity when provided and preserves default '1'/'0.24'."""
    res = _run_node_test(
        r"""
        const { doc } = createMockEnv();
        const {
          renderBboxOverlayIntoSvg,
        } = await import(`${WEB_JS_DIR}/components/bbox_viewer.js`);

        const svg = doc.createElementNS("http://www.w3.org/2000/svg", "svg");
        const dets = [
          { target_id: "t1", target_name: "car", x: 10, y: 10, w: 40, h: 40 },
          { target_id: "t2", target_name: "bus", x: 80, y: 10, w: 40, h: 40, opacity: 0.5 },
          { target_id: "t3", target_name: "van", x: 150, y: 10, w: 40, h: 40, opacity: null },
          { target_id: "t4", target_name: "suv", x: 220, y: 10, w: 40, h: 40, opacity: "" },
        ];
        renderBboxOverlayIntoSvg(svg, 640, 360, dets, {});
        const defaultOpacities = svg.children.map((g) => g.getAttribute("opacity"));

        renderBboxOverlayIntoSvg(svg, 640, 360, dets, { highlightTargetId: "t1" });
        const dimmedOpacities = svg.children.map((g) => g.getAttribute("opacity"));

        console.log(JSON.stringify({ defaultOpacities, dimmedOpacities }));
        """
    )
    assert res["defaultOpacities"] == ["1", "0.500", "1", "1"]
    assert res["dimmedOpacities"] == ["1", "0.12", "0.24", "0.24"]
