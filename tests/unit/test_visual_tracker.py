"""Unit and integration tests for pixel-level visual tracking in Playground."""

from __future__ import annotations

import ast
import importlib.util
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
JS_ROOT = REPO_ROOT / "src" / "frame_labeler" / "web" / "js"

_FRONTEND_HELPER_PATH = Path(__file__).with_name("test_audit_fixes_frontend.py")
_SPEC = importlib.util.spec_from_file_location("_audit_fe_helper_vt", _FRONTEND_HELPER_PATH)
assert _SPEC and _SPEC.loader
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)
_run_node_test = _MOD._run_node_test


def test_visual_tracker_static_redlines_and_syntax() -> None:
    """Ensure visual_tracker.js satisfies syntax, LF-only, zero HTML sinks, and zero emoji."""
    path = JS_ROOT / "components" / "visual_tracker.js"
    assert path.exists()
    raw = path.read_bytes()
    assert b"\r\n" not in raw
    text = raw.decode("utf-8")
    for forbidden in (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "document.write",
        "eval(",
        "new Function",
    ):
        assert forbidden not in text
    assert all(ord(ch) < 0x1F000 for ch in text)
    res = subprocess.run(["node", "--check", str(path)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    ast.parse(
        Path(__file__).read_text(encoding="utf-8"),
        filename=str(Path(__file__)),
        feature_version=(3, 10),
    )


def test_visual_tracker_curved_motion_camera_pan_and_disappearance() -> None:
    """VisualBoxTracker locks onto a curved-path car under drone pan and drops occluded/exited."""
    res = _run_node_test(
        r"""
        const {
          VisualBoxTracker,
          estimateCameraMotion,
        } = await import(`${WEB_JS_DIR}/components/visual_tracker.js`);

        const W = 320;
        const H = 180;
        const frameW = 1920;
        const frameH = 1080;
        const sx = W / frameW;
        const sy = H / frameH;

        // Deterministic textured background (roads + buildings) shifted by camera (camX, camY)
        function renderScene(camX, camY, cars) {
          const gray = new Uint8Array(W * H);
          for (let y = 0; y < H; y += 1) {
            const wy = y - camY;
            for (let x = 0; x < W; x += 1) {
              const wx = x - camX;
              const v =
                110 +
                Math.round(28 * Math.sin(wx * 0.21) * Math.cos(wy * 0.19)) +
                Math.round(18 * Math.sin((wx + wy) * 0.37)) +
                ((Math.floor(wx / 9) + Math.floor(wy / 9)) % 2 === 0 ? 12 : -12);
              gray[y * W + x] = Math.max(20, Math.min(235, v));
            }
          }
          // Draw distinct vehicle patterns (bright roof + dark windshield + border)
          for (const car of cars) {
            if (!car.visible) continue;
            const x0 = Math.round(car.cx - car.bw / 2);
            const y0 = Math.round(car.cy - car.bh / 2);
            const x1 = Math.round(car.cx + car.bw / 2);
            const y1 = Math.round(car.cy + car.bh / 2);
            for (let y = y0; y <= y1; y += 1) {
              if (y < 0 || y >= H) continue;
              for (let x = x0; x <= x1; x += 1) {
                if (x < 0 || x >= W) continue;
                const relX = (x - car.cx) / Math.max(1, car.bw / 2);
                const relY = (y - car.cy) / Math.max(1, car.bh / 2);
                let val = car.bodyLum;
                if (relX > 0.15 && relX < 0.65 && Math.abs(relY) < 0.65) {
                  val = 30; // dark windshield
                } else if (Math.abs(relX) > 0.8 || Math.abs(relY) > 0.8) {
                  val = 20; // crisp dark outline
                }
                gray[y * W + x] = val;
              }
            }
          }
          return gray;
        }

        // Car 1 follows curved overpass ramp while camera pans (-1.5, +0.6) px/step
        // Car 2 vanishes (occluded under bridge) at step 8
        // Car 3 exits bottom edge of screen around step 10
        const steps = 16;
        const dtMs = 50;
        const tracker = new VisualBoxTracker({ maxWorkWidth: W });

        function stateAt(step) {
          const camX = -1.5 * step;
          const camY = 0.6 * step;
          const t = step / steps;
          const car1 = {
            id: "c1",
            cx: 80 + step * 4.2 + camX,
            cy: 90 - 22 * Math.sin(t * Math.PI) + camY,
            bw: 22,
            bh: 12,
            bodyLum: 235,
            visible: true,
          };
          const car2 = {
            id: "c2",
            cx: 210 - step * 1.2 + camX,
            cy: 60 + step * 0.5 + camY,
            bw: 16,
            bh: 10,
            bodyLum: 220,
            visible: step < 8,
          };
          const car3 = {
            id: "c3",
            cx: 150 + camX,
            cy: 138 + step * 4.8 + camY,
            bw: 20,
            bh: 14,
            bodyLum: 240,
            visible: true,
          };
          return { camX, camY, cars: [car1, car2, car3] };
        }

        const s0 = stateAt(0);
        const g0 = renderScene(s0.camX, s0.camY, s0.cars);
        const initDets = s0.cars.map((c) => ({
          target_id: c.id,
          target_name: "car",
          x: (c.cx - c.bw / 2) / sx,
          y: (c.cy - c.bh / 2) / sy,
          w: c.bw / sx,
          h: c.bh / sy,
          confidence: 0.9,
        }));
        tracker.anchorFromGray(g0, W, H, frameW, frameH, 1000, initDets, { frameIndex: 0 });

        let maxCar1ErrWorkPx = 0;
        let car2AliveAtStep12 = null;
        let car3AliveAtStep15 = null;
        let camEstStep1 = null;

        for (let step = 1; step <= steps; step += 1) {
          const st = stateAt(step);
          const g = renderScene(st.camX, st.camY, st.cars);
          if (step === 1) {
            camEstStep1 = estimateCameraMotion(g0, g, W, H, 8);
          }
          const boxes = tracker.stepFromGray(g, W, H, 1000 + step * dtMs);
          const b1 = boxes.find((b) => b.target_id === "c1");
          if (b1) {
            const predCx = (b1.x + b1.w / 2) * sx;
            const predCy = (b1.y + b1.h / 2) * sy;
            const err = Math.hypot(predCx - st.cars[0].cx, predCy - st.cars[0].cy);
            if (err > maxCar1ErrWorkPx) maxCar1ErrWorkPx = err;
          } else {
            maxCar1ErrWorkPx = 999;
          }
          if (step === 12) {
            car2AliveAtStep12 = boxes.some((b) => b.target_id === "c2");
          }
          if (step === 15) {
            car3AliveAtStep15 = boxes.some((b) => b.target_id === "c3");
          }
        }

        const histMid = tracker.lookupHistory(1000 + 8 * dtMs, 120);
        console.log(JSON.stringify({
          camDx: camEstStep1.globalDx,
          camDy: camEstStep1.globalDy,
          maxCar1ErrWorkPx,
          car2AliveAtStep12,
          car3AliveAtStep15,
          histHit: Boolean(histMid && histMid.boxes.length > 0),
        }));
        """
    )

    assert abs(float(res["camDx"]) - (-1.5)) < 0.75
    assert abs(float(res["camDy"]) - 0.6) < 0.75
    assert float(res["maxCar1ErrWorkPx"]) < 2.2
    assert res["car2AliveAtStep12"] is False
    assert res["car3AliveAtStep15"] is False
    assert res["histHit"] is True


def test_playground_visual_tracker_integration_and_sampled_only_toggle() -> None:
    """Playground tracks real canvas pixels when video is ready and respects sampled-only toggle."""
    res = _run_node_test(
        r"""
        const { doc } = createMockEnv();
        globalThis.URL = {
          createObjectURL: () => "blob:vid_vt_ui",
          revokeObjectURL: () => {},
        };

        // Enhance mock document.createElement("canvas") to deliver moving synthetic RGBA frames
        const origCreateElement = doc.createElement.bind(doc);
        let activeVideo = null;
        doc.createElement = (tag) => {
          const node = origCreateElement(tag);
          if (String(tag).toLowerCase() === "canvas") {
            node.width = 0;
            node.height = 0;
            node.getContext = () => ({
              drawImage(src) {
                activeVideo = src;
              },
              getImageData(_x, _y, w, h) {
                const sec = Number(activeVideo?.currentTime || 0);
                // Car moves +30 work-px/sec horizontally from t=1.0s (cx=80)
                const cx = 80 + Math.max(0, sec - 1.0) * 30;
                const cy = 90;
                const data = new Uint8ClampedArray(w * h * 4);
                for (let y = 0; y < h; y += 1) {
                  for (let x = 0; x < w; x += 1) {
                    const idx = (y * w + x) * 4;
                    let v =
                      105 +
                      Math.round(22 * Math.sin(x * 0.25) * Math.cos(y * 0.23));
                    if (Math.abs(x - cx) <= 10 && Math.abs(y - cy) <= 6) {
                      v = Math.abs(x - cx) >= 8 || Math.abs(y - cy) >= 5 ? 20 : 235;
                    }
                    data[idx] = v;
                    data[idx + 1] = v;
                    data[idx + 2] = v;
                    data[idx + 3] = 255;
                  }
                }
                return { data };
              },
            });
          }
          return node;
        };

        const container = doc.createElement("div");
        doc.body.appendChild(container);
        const { mount } = await import(`${WEB_JS_DIR}/pages/playground.js`);

        const ctrl = mount(container, {
          showToast() {},
          apiFetch: async (url) => {
            if (url === "/api/endpoints") {
              return {
                items: [
                  {
                    endpoint_id: "ep1",
                    name: "Colab-L4",
                    mode: "DETECTION",
                    model: "m",
                    parser_profile: "wevisone_token",
                    max_concurrency: 2,
                    enabled: true,
                    archived: false,
                  },
                ],
              };
            }
            if (url === "/api/targets") return { items: [] };
            if (url === "/api/settings") return {};
            if (url === "/api/playground/upload") {
              return {
                session_id: "s_vt",
                media_type: "VIDEO",
                original_filename: "drone.mp4",
                frame_count: 2,
                size_bytes: 2048,
                frames: [
                  {
                    frame_index: 0, file_name: "f0.jpg", width: 320, height: 180,
                    target_t_ms: 1000, actual_pts_ms: 1000, image_url: "/f0",
                  },
                  {
                    frame_index: 1, file_name: "f1.jpg", width: 320, height: 180,
                    target_t_ms: 3000, actual_pts_ms: 3000, image_url: "/f1",
                  },
                ],
              };
            }
            if (url === "/api/playground/run") {
              return {
                mode: "TARGET_SIMULATION",
                tile_mode: "FULL",
                frames: [
                  { file_name: "f0.jpg", width: 320, height: 180, actual_pts_ms: 1000 },
                  { file_name: "f1.jpg", width: 320, height: 180, actual_pts_ms: 3000 },
                ],
                results: [
                  {
                    endpoint_id: "ep1",
                    endpoint_name: "Colab-L4",
                    ok: true,
                    model: "m",
                    mode: "DETECTION",
                    parser_profile: "wevisone_token",
                    frames: [
                      {
                        file_name: "f0.jpg", ok: true, width: 320, height: 180,
                        actual_pts_ms: 1000,
                        detections: [
                          {
                            target_id: "t1", target_name: "car",
                            x: 70, y: 84, w: 20, h: 12, confidence: 0.9,
                          },
                        ],
                      },
                      {
                        file_name: "f1.jpg", ok: true, width: 320, height: 180,
                        actual_pts_ms: 3000,
                        detections: [
                          {
                            target_id: "t1", target_name: "car",
                            x: 130, y: 84, w: 20, h: 12, confidence: 0.9,
                          },
                        ],
                      },
                    ],
                  },
                ],
              };
            }
            return {};
          },
        });
        await flushMicrotasks();

        const fileInp = container.querySelectorAll("input").find((i) => i.type === "file");
        const kwArea = container
          .querySelectorAll("textarea")
          .find((t) => t.placeholder.includes("测试目标词"));
        kwArea.value = "car";
        fileInp.files = [{ name: "drone.mp4", size: 2048 }];
        fileInp.dispatchEvent({ type: "change" });

        findByText(container, "button", "开始测试").click();
        await flushMicrotasks();

        const videoEl = container.querySelector("video");
        const svgOverlay = container.querySelector(".pg-video-svg-overlay");
        const hudLeft = container.querySelector(".pg-stage-hud");
        const trackBtn = findByText(container, "button", "跟踪: 视觉");

        videoEl.readyState = 4;
        videoEl.videoWidth = 320;
        videoEl.videoHeight = 180;
        videoEl.seeking = false;
        videoEl.paused = false;

        // Play through t=1.0s -> 1.5s in 50ms steps
        for (let step = 0; step <= 10; step += 1) {
          videoEl.currentTime = 1.0 + step * 0.05;
          videoEl.dispatchEvent({ type: "timeupdate" });
        }
        const firstGroup = svgOverlay.querySelectorAll("g")[0] || null;
        const rectAt1_5 = firstGroup ? firstGroup.querySelector("rect") : null;
        const visualAt1_5 = {
          x: rectAt1_5 ? Number(rectAt1_5.getAttribute("x")) : null,
          y: rectAt1_5 ? Number(rectAt1_5.getAttribute("y")) : null,
          hudText: hudLeft.textContent,
        };

        // Switch to sampled-only mode at t=1.5s -> overlay must hide
        trackBtn.click();
        const sampledOnlyAt1_5 = {
          btnText: trackBtn.textContent,
          count: svgOverlay.querySelectorAll("g").length,
          hudText: hudLeft.textContent,
        };

        // Switch back to visual mode and pause at t=1.5s -> cached visual track restores
        trackBtn.click();
        videoEl.paused = true;
        videoEl.dispatchEvent({ type: "pause" });
        const restoredCount = svgOverlay.querySelectorAll("g").length;

        ctrl.destroy();
        console.log(JSON.stringify({
          visualAt1_5,
          sampledOnlyAt1_5,
          restoredCount,
        }));
        """
    )

    # At t=1.5s, car moved +15px from x=70 to x=85
    assert res["visualAt1_5"]["x"] is not None
    assert abs(float(res["visualAt1_5"]["x"]) - 85.0) < 2.5
    assert abs(float(res["visualAt1_5"]["y"]) - 84.0) < 2.0
    assert "视觉跟踪" in res["visualAt1_5"]["hudText"]
    assert res["sampledOnlyAt1_5"]["btnText"] == "跟踪: 仅采样帧"
    assert res["sampledOnlyAt1_5"]["count"] == 0
    assert "仅采样帧模式" in res["sampledOnlyAt1_5"]["hudText"]
    assert res["restoredCount"] == 1
