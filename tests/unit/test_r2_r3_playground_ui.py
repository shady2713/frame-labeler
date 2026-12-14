"""Black-box acceptance and regression tests for R2 model-unavailable alert and R3 playground UI."""

from __future__ import annotations

import ast
import importlib.util
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
JS_ROOT = REPO_ROOT / "src" / "frame_labeler" / "web" / "js"

_FRONTEND_HELPER_PATH = Path(__file__).with_name("test_audit_fixes_frontend.py")
_SPEC = importlib.util.spec_from_file_location("_audit_fe_helper_r2_r3", _FRONTEND_HELPER_PATH)
assert _SPEC and _SPEC.loader
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)
_run_node_test = _MOD._run_node_test

R2_R3_JS_FILES = [
    JS_ROOT / "components" / "bbox_tracker.js",
    JS_ROOT / "components" / "bbox_viewer.js",
    JS_ROOT / "pages" / "playground.js",
]


def test_r2_r3_static_redlines_and_syntax() -> None:
    """Enforce zero HTML/eval sinks, LF-only, zero emoji, valid JS syntax, and Py3.10 AST."""
    forbidden = (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "document.write",
        "eval(",
        "new Function",
    )
    for path in R2_R3_JS_FILES:
        assert path.exists(), f"Missing expected JS file: {path}"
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


def test_analyze_run_failure_unit_cases() -> None:
    """analyzeRunFailure handles HTTP 200 failures, CREDENTIAL_MISMATCH, HTTP 503/400, dedup."""
    res = _run_node_test(
        r"""
        const { analyzeRunFailure } = await import(`${WEB_JS_DIR}/pages/playground.js`);

        const emptyCase = analyzeRunFailure({ results: [] }, null);
        const allOkCase = analyzeRunFailure({
          results: [{ endpoint_id: "ep1", ok: true, frames: [{ file_name: "f0.jpg", ok: true }] }],
        });
        const mockedOkEmptyFrames = analyzeRunFailure({
          results: [{ endpoint_id: "ep1", ok: true, frames: [] }],
        });

        const allConnErr = analyzeRunFailure({
          results: [
            {
              endpoint_id: "ep1",
              endpoint_name: "Colab-L4-WeVisOne-4B",
              ok: false,
              error_code: "CONNECTION_ERROR",
              error_message: "节点连接失败: connection refused",
              frames: [
                {
                  file_name: "f0.jpg",
                  ok: false,
                  error_code: "CONNECTION_ERROR",
                  error_message: "节点连接失败: connection refused",
                },
                {
                  file_name: "f1.jpg",
                  ok: false,
                  error_code: "CONNECTION_ERROR",
                  error_message: "节点连接失败: connection refused",
                },
                {
                  file_name: "f2.jpg",
                  ok: false,
                  error_code: "TIMEOUT",
                  error_message: "请求超时 30s",
                },
              ],
            },
          ],
        });

        const credMismatchEmptyFrames = analyzeRunFailure({
          results: [
            {
              endpoint_id: "ep_cred",
              endpoint_name: "AuthNode",
              ok: false,
              error_code: "CREDENTIAL_MISMATCH",
              error_message: "API Key 无效",
              frames: [],
            },
          ],
        });

        const partialTimeout = analyzeRunFailure({
          results: [
            {
              endpoint_id: "ep_ok",
              endpoint_name: "GoodNode",
              ok: true,
              frames: [{ file_name: "f0.jpg", ok: true }],
            },
            {
              endpoint_id: "ep_bad",
              endpoint_name: "SlowNode",
              ok: false,
              error_code: "TIMEOUT",
              error_message: "gateway timeout",
              frames: [
                {
                  file_name: "f0.jpg", ok: false,
                  error_code: "TIMEOUT", error_message: "gateway timeout",
                },
              ],
            },
          ],
        });

        const partialParseOnly = analyzeRunFailure({
          results: [
            {
              endpoint_id: "ep_ok",
              endpoint_name: "GoodNode",
              ok: true,
              frames: [{ file_name: "f0.jpg", ok: true }],
            },
            {
              endpoint_id: "ep_parse",
              endpoint_name: "ParseNode",
              ok: false,
              error_code: "PARSE_ERROR",
              error_message: "invalid json",
              frames: [
                {
                  file_name: "f0.jpg", ok: false,
                  error_code: "PARSE_ERROR", error_message: "invalid json",
                },
              ],
            },
          ],
        });

        const singleNodePartialTruncated = analyzeRunFailure({
          results: [
            {
              endpoint_id: "ep1",
              endpoint_name: "Colab-L4-WeVisOne-4B",
              ok: false,
              error_code: "TRUNCATED",
              error_message: "模型输出因达到长度上限被截断（finish_reason=length）",
              frames: [
                { file_name: "f0.jpg", ok: true },
                {
                  file_name: "f1.jpg",
                  ok: false,
                  error_code: "TRUNCATED",
                  error_message: "模型输出因达到长度上限被截断（finish_reason=length）",
                },
              ],
            },
          ],
        });

        const singleNodeAllTruncated = analyzeRunFailure({
          results: [
            {
              endpoint_id: "ep1",
              endpoint_name: "Colab-L4-WeVisOne-4B",
              ok: false,
              error_code: "TRUNCATED",
              error_message: "模型输出因达到长度上限被截断（finish_reason=length）",
              frames: [
                {
                  file_name: "f0.jpg",
                  ok: false,
                  error_code: "TRUNCATED",
                  error_message: "模型输出因达到长度上限被截断（finish_reason=length）",
                },
              ],
            },
          ],
        });

        const err503 = analyzeRunFailure(null, {
          status: 503, message: "HTTP 503 Service Unavailable",
        });
        const err429 = analyzeRunFailure(null, { status: 429, message: "Too Many Requests" });
        const errNet = analyzeRunFailure(null, { status: 0, message: "Failed to fetch" });
        const err400 = analyzeRunFailure(null, { status: 400, message: "无效参数" });

        console.log(JSON.stringify({
          emptyCase,
          allOkCase,
          mockedOkEmptyFrames,
          allConnErr,
          credMismatchEmptyFrames,
          partialTimeout,
          partialParseOnly,
          singleNodePartialTruncated,
          singleNodeAllTruncated,
          err503,
          err429,
          errNet,
          err400,
        }));
        """
    )

    assert res["emptyCase"]["hasFailure"] is False
    assert res["emptyCase"]["tone"] is None
    assert res["allOkCase"]["hasFailure"] is False
    assert res["mockedOkEmptyFrames"]["hasFailure"] is False

    conn = res["allConnErr"]
    assert conn["hasFailure"] is True
    assert conn["allFailed"] is True
    assert conn["partialFailed"] is False
    assert conn["modelUnavailable"] is True
    assert conn["tone"] == "danger"
    assert "当前模型不可用" in conn["title"]
    assert "Colab-L4-WeVisOne-4B" in conn["shortReason"]
    assert "CONNECTION_ERROR" in conn["shortReason"]
    assert "节点连接失败: connection refused" in conn["detail"]
    # Deduplicated errorCodes & errorMessages
    assert conn["failedEndpoints"][0]["errorCodes"] == ["CONNECTION_ERROR", "TIMEOUT"]
    assert conn["failedEndpoints"][0]["errorMessages"] == [
        "节点连接失败: connection refused",
        "请求超时 30s",
    ]

    cred = res["credMismatchEmptyFrames"]
    assert cred["hasFailure"] is True
    assert cred["allFailed"] is True
    assert cred["modelUnavailable"] is True
    assert cred["tone"] == "danger"
    assert cred["failedEndpoints"][0]["errorCodes"] == ["CREDENTIAL_MISMATCH"]

    part_to = res["partialTimeout"]
    assert part_to["hasFailure"] is True
    assert part_to["allFailed"] is False
    assert part_to["partialFailed"] is True
    assert part_to["modelUnavailable"] is True
    assert part_to["tone"] == "warning"
    assert "部分模型节点测试失败" in part_to["title"]
    assert len(part_to["failedEndpoints"]) == 1
    assert part_to["failedEndpoints"][0]["endpointId"] == "ep_bad"

    part_parse = res["partialParseOnly"]
    assert part_parse["hasFailure"] is True
    assert part_parse["partialFailed"] is True
    assert part_parse["modelUnavailable"] is False
    assert part_parse["tone"] == "warning"
    assert part_parse["title"] == "部分模型节点测试失败"

    single_part_trunc = res["singleNodePartialTruncated"]
    assert single_part_trunc["hasFailure"] is True
    assert single_part_trunc["partialFailed"] is True
    assert single_part_trunc["modelUnavailable"] is False
    assert single_part_trunc["tone"] == "warning"
    assert single_part_trunc["title"] == "部分采样帧推理失败"
    assert "1/2 帧" in single_part_trunc["shortReason"]
    assert "其余采样帧已返回结果" in single_part_trunc["detail"]
    assert "其余节点已返回结果" not in single_part_trunc["detail"]
    assert "测试节点连通性" not in single_part_trunc["detail"]

    single_all_trunc = res["singleNodeAllTruncated"]
    assert single_all_trunc["hasFailure"] is True
    assert single_all_trunc["allFailed"] is True
    assert single_all_trunc["modelUnavailable"] is False
    assert single_all_trunc["tone"] == "danger"
    assert "长度上限" in single_all_trunc["title"]
    assert "当前模型不可用" not in single_all_trunc["title"]

    assert res["err503"]["hasFailure"] is True
    assert res["err503"]["allFailed"] is True
    assert res["err503"]["modelUnavailable"] is True
    assert res["err503"]["tone"] == "danger"
    assert "当前模型不可用" in res["err503"]["title"]

    assert res["err429"]["modelUnavailable"] is True
    assert res["errNet"]["modelUnavailable"] is True

    assert res["err400"]["hasFailure"] is True
    assert res["err400"]["allFailed"] is True
    assert res["err400"]["modelUnavailable"] is False
    assert res["err400"]["tone"] == "danger"
    assert res["err400"]["title"] == "测试运行失败"


def test_playground_r2_prominent_alert_toast_hud_settings_and_clear_lifecycle() -> None:
    """Verify R2 banner, toast, HUD, openSettings, dismiss, and clear lifecycle in fake DOM."""
    res = _run_node_test(
        r"""
        const { doc, win } = createMockEnv();
        globalThis.URL = {
          createObjectURL: () => "blob:vid_r2",
          revokeObjectURL: () => {},
        };
        const container = doc.createElement("div");
        doc.body.appendChild(container);
        const { mount } = await import(`${WEB_JS_DIR}/pages/playground.js`);

        const toasts = [];
        let openSettingsCalls = 0;
        let runMode = "all_conn_err"; // "all_conn_err" | "pending" | "ok" | "err_400"
        let pendingRunDef = null;

        const ctrl = mount(container, {
          openSettings: () => {
            openSettingsCalls += 1;
          },
          showToast: (msg, type, opts) => {
            toasts.push({ msg, type, opts });
          },
          apiFetch: async (url, opts = {}) => {
            if (url === "/api/endpoints") {
              return {
                items: [
                  {
                    endpoint_id: "ep_wv",
                    name: "Colab-L4-WeVisOne-4B",
                    mode: "DETECTION",
                    model: "WeVisOne-VL-4B",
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
            if (url.startsWith("/api/playground/sessions/") && opts.method === "DELETE") return {};
            if (url === "/api/playground/upload") {
              return {
                session_id: "s_r2",
                media_type: "VIDEO",
                original_filename: "traffic.mp4",
                frame_count: 2,
                size_bytes: 2048,
                frames: [
                  {
                    frame_index: 0, file_name: "f0.jpg", width: 640, height: 360,
                    target_t_ms: 1000, actual_pts_ms: 1000, image_url: "/f0",
                  },
                  {
                    frame_index: 1, file_name: "f1.jpg", width: 640, height: 360,
                    target_t_ms: 3000, actual_pts_ms: 3000, image_url: "/f1",
                  },
                ],
              };
            }
            if (url === "/api/playground/run") {
              if (runMode === "pending") {
                pendingRunDef = deferred();
                return pendingRunDef.promise;
              }
              if (runMode === "err_400") {
                const err = new Error("参数配置错误");
                err.status = 400;
                throw err;
              }
              if (runMode === "ok") {
                return {
                  mode: "TARGET_SIMULATION",
                  tile_mode: "FULL",
                  frames: [
                    {
                      file_name: "f0.jpg", width: 640, height: 360,
                      actual_pts_ms: 1000, image_url: "/f0",
                    },
                    {
                      file_name: "f1.jpg", width: 640, height: 360,
                      actual_pts_ms: 3000, image_url: "/f1",
                    },
                  ],
                  results: [
                    {
                      endpoint_id: "ep_wv",
                      endpoint_name: "Colab-L4-WeVisOne-4B",
                      ok: true,
                      model: "WeVisOne-VL-4B",
                      mode: "DETECTION",
                      parser_profile: "wevisone_token",
                      frames: [
                        {
                          file_name: "f0.jpg", ok: true, width: 640, height: 360,
                          actual_pts_ms: 1000, detections: [],
                        },
                        {
                          file_name: "f1.jpg", ok: true, width: 640, height: 360,
                          actual_pts_ms: 3000, detections: [],
                        },
                      ],
                    },
                  ],
                };
              }
              return {
                mode: "TARGET_SIMULATION",
                tile_mode: "FULL",
                frames: [
                  {
                    file_name: "f0.jpg", width: 640, height: 360,
                    actual_pts_ms: 1000, image_url: "/f0",
                  },
                  {
                    file_name: "f1.jpg", width: 640, height: 360,
                    actual_pts_ms: 3000, image_url: "/f1",
                  },
                ],
                results: [
                  {
                    endpoint_id: "ep_wv",
                    endpoint_name: "Colab-L4-WeVisOne-4B",
                    ok: false,
                    error_code: "CONNECTION_ERROR",
                    error_message: "节点连接失败: connection refused",
                    model: "WeVisOne-VL-4B",
                    mode: "DETECTION",
                    parser_profile: "wevisone_token",
                    frames: [
                      {
                        file_name: "f0.jpg", ok: false, error_code: "CONNECTION_ERROR",
                        error_message: "节点连接失败: connection refused", width: 640, height: 360,
                        actual_pts_ms: 1000, detections: [],
                      },
                      {
                        file_name: "f1.jpg", ok: false, error_code: "CONNECTION_ERROR",
                        error_message: "节点连接失败: connection refused", width: 640, height: 360,
                        actual_pts_ms: 3000, detections: [],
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
        fileInp.files = [{ name: "traffic.mp4", size: 2048 }];
        fileInp.dispatchEvent({ type: "change" });

        // 1. Run -> HTTP 200 with all nodes CONNECTION_ERROR
        findByText(container, "button", "开始测试").click();
        await flushMicrotasks();

        const pgRoot = container.querySelector(".pg-root");
        const firstNotice = container.querySelector(".notice");
        const alertBanner = container.querySelector(".pg-model-alert");
        const hudLeft = container.querySelector(".pg-stage-hud");
        const settingsBtn = findByText(alertBanner, "button", "前往设置检查节点");
        const dismissBtn = findByText(alertBanner, "button", "关闭提醒");

        const bannerStateOnFail = {
          exists: Boolean(alertBanner),
          notNoticeClass: !alertBanner.classList.contains("notice"),
          firstNoticeStillErrorNotice: firstNotice !== alertBanner && firstNotice.tagName === "P",
          beforeStudioGrid:
            pgRoot.children.indexOf(alertBanner) <
            pgRoot.children.indexOf(container.querySelector(".pg-studio-grid")),
          role: alertBanner.getAttribute("role"),
          ariaLive: alertBanner.getAttribute("aria-live"),
          hidden: alertBanner.hidden,
          tone: alertBanner.dataset.tone,
          titleText: alertBanner.querySelector(".pg-model-alert-title")?.textContent || "",
          detailText: alertBanner.querySelector(".pg-model-alert-detail")?.textContent || "",
          settingsBtnVisible: !settingsBtn.hidden,
        };
        const hudToneOnFail = hudLeft.dataset.tone;
        const hudTextOnFail = hudLeft.textContent;
        const toastOnFail = toasts[toasts.length - 1] || null;

        // 2. Click "前往设置检查节点" -> invokes openSettings
        settingsBtn.click();

        // 3. Click "关闭提醒" -> hides banner
        dismissBtn.click();
        const hiddenAfterDismiss = alertBanner.hidden;

        // 4. Re-trigger failure -> banner reappears; start pending run -> clears banner
        findByText(container, "button", "开始测试").click();
        await flushMicrotasks();
        const shownAgain = !alertBanner.hidden;

        runMode = "pending";
        findByText(container, "button", "开始测试").click();
        const hiddenWhenNewRunStarts = alertBanner.hidden;
        pendingRunDef.resolve({
          mode: "TARGET_SIMULATION",
          tile_mode: "FULL",
          frames: [
            {
              file_name: "f0.jpg", width: 640, height: 360,
              actual_pts_ms: 1000, image_url: "/f0",
            },
          ],
          results: [
            {
              endpoint_id: "ep_wv", ok: true, mode: "DETECTION",
              frames: [{ file_name: "f0.jpg", ok: true, detections: [] }],
            },
          ],
        });
        await flushMicrotasks();
        const hiddenAfterSuccessRun = alertBanner.hidden;

        // 5. Trigger HTTP 400 runError -> banner shows, but "前往设置检查节点" button is hidden
        runMode = "err_400";
        findByText(container, "button", "开始测试").click();
        await flushMicrotasks();
        const settingsHiddenOn400 = settingsBtn.hidden;
        const bannerShownOn400 = !alertBanner.hidden;

        // 6. Upload clears banner
        findByText(container, "button", "上传素材").click();
        await flushMicrotasks();
        const hiddenAfterUpload = alertBanner.hidden;

        // 7. Re-fail then pick new file -> clears banner
        runMode = "all_conn_err";
        findByText(container, "button", "开始测试").click();
        await flushMicrotasks();
        const shownBeforePick = !alertBanner.hidden;
        fileInp.files = [{ name: "traffic2.mp4", size: 1024 }];
        fileInp.dispatchEvent({ type: "change" });
        const hiddenAfterFilePick = alertBanner.hidden;

        // 8. Re-upload + re-fail then reset/clear session -> clears banner
        findByText(container, "button", "开始测试").click();
        await flushMicrotasks();
        const shownBeforeReset = !alertBanner.hidden;
        findByText(container, "button", "清理当前会话").click();
        await flushMicrotasks();
        const hiddenAfterReset = alertBanner.hidden;

        ctrl.destroy();

        // 9. Verify hash fallback when ctx.openSettings is omitted
        const container2 = doc.createElement("div");
        doc.body.appendChild(container2);
        win.location.hash = "#playground";
        const ctrl2 = mount(container2, {
          showToast() {},
          apiFetch: async (url) => {
            if (url === "/api/endpoints") {
              return {
                items: [
                  {
                    endpoint_id: "ep1", name: "N1", mode: "DETECTION",
                    enabled: true, archived: false,
                  },
                ],
              };
            }
            if (url === "/api/targets") return { items: [] };
            if (url === "/api/settings") return {};
            if (url === "/api/playground/upload") {
              return {
                session_id: "s2", media_type: "IMAGE", original_filename: "a.jpg",
                frame_count: 1, size_bytes: 100,
                frames: [
                  {
                    frame_index: 0, file_name: "a.jpg",
                    width: 100, height: 100, image_url: "/a",
                  },
                ],
              };
            }
            if (url === "/api/playground/run") {
              return {
                mode: "TARGET_SIMULATION", tile_mode: "FULL",
                frames: [{ file_name: "a.jpg", width: 100, height: 100 }],
                results: [
                  {
                    endpoint_id: "ep1", endpoint_name: "N1", ok: false,
                    error_code: "CONNECTION_ERROR",
                    frames: [{ file_name: "a.jpg", ok: false, error_code: "CONNECTION_ERROR" }],
                  },
                ],
              };
            }
            return {};
          },
        });
        await flushMicrotasks();
        const f2 = container2.querySelectorAll("input").find((i) => i.type === "file");
        const kw2 = container2
          .querySelectorAll("textarea")
          .find((t) => t.placeholder.includes("测试目标词"));
        kw2.value = "car";
        f2.files = [{ name: "a.jpg", size: 100 }];
        f2.dispatchEvent({ type: "change" });
        findByText(container2, "button", "开始测试").click();
        await flushMicrotasks();
        const alert2 = container2.querySelector(".pg-model-alert");
        findByText(alert2, "button", "前往设置检查节点").click();
        const fallbackHash = win.location.hash;
        ctrl2.destroy();

        console.log(JSON.stringify({
          bannerStateOnFail,
          hudToneOnFail,
          hudTextOnFail,
          toastOnFail,
          openSettingsCalls,
          hiddenAfterDismiss,
          shownAgain,
          hiddenWhenNewRunStarts,
          hiddenAfterSuccessRun,
          settingsHiddenOn400,
          bannerShownOn400,
          hiddenAfterUpload,
          shownBeforePick,
          hiddenAfterFilePick,
          shownBeforeReset,
          hiddenAfterReset,
          fallbackHash,
        }));
        """
    )

    b = res["bannerStateOnFail"]
    assert b["exists"] is True
    assert b["notNoticeClass"] is True
    assert b["firstNoticeStillErrorNotice"] is True
    assert b["beforeStudioGrid"] is True
    assert b["role"] == "alert"
    assert b["ariaLive"] == "assertive"
    assert b["hidden"] is False
    assert b["tone"] == "danger"
    assert "当前模型不可用" in b["titleText"]
    assert "Colab-L4-WeVisOne-4B" in b["detailText"]
    assert "CONNECTION_ERROR" in b["detailText"]
    assert "节点连接失败: connection refused" in b["detailText"]
    assert b["settingsBtnVisible"] is True

    assert res["hudToneOnFail"] == "error"
    assert "当前模型不可用" in res["hudTextOnFail"]
    assert res["toastOnFail"]["type"] == "error"
    assert "当前模型不可用" in res["toastOnFail"]["msg"]
    assert res["openSettingsCalls"] == 1
    assert res["hiddenAfterDismiss"] is True
    assert res["shownAgain"] is True
    assert res["hiddenWhenNewRunStarts"] is True
    assert res["hiddenAfterSuccessRun"] is True
    assert res["bannerShownOn400"] is True
    assert res["settingsHiddenOn400"] is True
    assert res["hiddenAfterUpload"] is True
    assert res["shownBeforePick"] is True
    assert res["hiddenAfterFilePick"] is True
    assert res["shownBeforeReset"] is True
    assert res["hiddenAfterReset"] is True
    assert res["fallbackHash"] == "#settings"


def test_playground_r3_video_playback_smooth_interpolation_and_mode_bypass() -> None:
    """Video playback across intermediate timestamps renders interpolated SVG rects without flicker,
    while t=0.0s preserves #61 hide behavior and FREE_PROMPT / CLASSIFICATION bypass tracking."""
    res = _run_node_test(
        r"""
        const { doc } = createMockEnv();
        globalThis.URL = {
          createObjectURL: () => "blob:vid_r3",
          revokeObjectURL: () => {},
        };
        const container = doc.createElement("div");
        doc.body.appendChild(container);
        const { mount } = await import(`${WEB_JS_DIR}/pages/playground.js`);

        let runKind = "detection"; // "detection" | "free_prompt" | "classification"

        const ctrl = mount(container, {
          showToast() {},
          apiFetch: async (url) => {
            if (url === "/api/endpoints") {
              return {
                items: [
                  {
                    endpoint_id: "ep1",
                    name: "NodeDet",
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
                session_id: "s_r3",
                media_type: "VIDEO",
                original_filename: "drone.mp4",
                frame_count: 2,
                size_bytes: 2048,
                frames: [
                  {
                    frame_index: 0, file_name: "frame_000.jpg", width: 640, height: 360,
                    target_t_ms: 1000, actual_pts_ms: 1000, image_url: "/f0",
                  },
                  {
                    frame_index: 1, file_name: "frame_001.jpg", width: 640, height: 360,
                    target_t_ms: 3000, actual_pts_ms: 3000, image_url: "/f1",
                  },
                ],
              };
            }
            if (url === "/api/playground/run") {
              if (runKind === "free_prompt") {
                return {
                  mode: "FREE_PROMPT",
                  tile_mode: "FULL",
                  frames: [
                    {
                      file_name: "frame_000.jpg", width: 640, height: 360,
                      actual_pts_ms: 1000, image_url: "/f0",
                    },
                    {
                      file_name: "frame_001.jpg", width: 640, height: 360,
                      actual_pts_ms: 3000, image_url: "/f1",
                    },
                  ],
                  results: [
                    {
                      endpoint_id: "ep1", endpoint_name: "NodeDet", ok: true, model: "m",
                      mode: "DETECTION", parser_profile: "wevisone_token",
                      frames: [
                        {
                          file_name: "frame_000.jpg", ok: true, width: 640, height: 360,
                          detections: [], raw_text: "有一辆车",
                        },
                        {
                          file_name: "frame_001.jpg", ok: true, width: 640, height: 360,
                          detections: [], raw_text: "车在移动",
                        },
                      ],
                    },
                  ],
                };
              }
              if (runKind === "classification") {
                return {
                  mode: "TARGET_SIMULATION",
                  tile_mode: "FULL",
                  frames: [
                    {
                      file_name: "frame_000.jpg", width: 640, height: 360,
                      actual_pts_ms: 1000, image_url: "/f0",
                    },
                    {
                      file_name: "frame_001.jpg", width: 640, height: 360,
                      actual_pts_ms: 3000, image_url: "/f1",
                    },
                  ],
                  results: [
                    {
                      endpoint_id: "ep1", endpoint_name: "NodeCls", ok: true, model: "m",
                      mode: "CLASSIFICATION", parser_profile: "json_cls",
                      frames: [
                        {
                          file_name: "frame_000.jpg", ok: true, width: 640, height: 360,
                          detections: [
                            { target_id: "t1", target_name: "car", x: 10, y: 10, w: 30, h: 30 },
                          ],
                          judgments: [{ target_id: "t1", name: "car", status: "PRESENT" }],
                        },
                        {
                          file_name: "frame_001.jpg", ok: true, width: 640, height: 360,
                          detections: [],
                          judgments: [{ target_id: "t1", name: "car", status: "ABSENT" }],
                        },
                      ],
                    },
                  ],
                };
              }
              return {
                mode: "TARGET_SIMULATION",
                tile_mode: "FULL",
                frames: [
                  {
                    file_name: "frame_000.jpg", width: 640, height: 360,
                    actual_pts_ms: 1000, image_url: "/f0",
                  },
                  {
                    file_name: "frame_001.jpg", width: 640, height: 360,
                    actual_pts_ms: 3000, image_url: "/f1",
                  },
                ],
                results: [
                  {
                    endpoint_id: "ep1", endpoint_name: "NodeDet", ok: true, model: "m",
                    mode: "DETECTION", parser_profile: "wevisone_token",
                    frames: [
                      {
                        file_name: "frame_000.jpg", ok: true, width: 640, height: 360,
                        actual_pts_ms: 1000,
                        detections: [
                          {
                            target_id: "t1", target_name: "car", x: 100, y: 100, w: 60, h: 40,
                            confidence: 0.9, filtered_reason: null, suppressed_by: null,
                          },
                        ],
                      },
                      {
                        file_name: "frame_001.jpg", ok: true, width: 640, height: 360,
                        actual_pts_ms: 3000,
                        detections: [
                          {
                            target_id: "t1", target_name: "car", x: 200, y: 140, w: 80, h: 60,
                            confidence: 0.95, filtered_reason: null, suppressed_by: null,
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

        // 1. Run DETECTION
        findByText(container, "button", "开始测试").click();
        await flushMicrotasks();

        const videoEl = container.querySelector("video");
        const svgOverlay = container.querySelector(".pg-video-svg-overlay");
        const hudLeft = container.querySelector(".pg-stage-hud");

        const sampleAt = (sec, paused = false) => {
          videoEl.paused = paused;
          videoEl.currentTime = sec;
          videoEl.dispatchEvent({ type: "timeupdate" });
          const groups = svgOverlay.querySelectorAll("g");
          const firstRect = groups[0]?.querySelector("rect") || null;
          return {
            count: groups.length,
            opacity: groups[0]?.getAttribute("opacity") ?? null,
            rect: firstRect
              ? {
                  x: Number(firstRect.getAttribute("x")),
                  y: Number(firstRect.getAttribute("y")),
                  w: Number(firstRect.getAttribute("width")),
                  h: Number(firstRect.getAttribute("height")),
                }
              : null,
            hudTone: hudLeft.dataset.tone,
            hudText: hudLeft.textContent,
          };
        };

        // #61 contract: t=0.0s must hide overlay
        const at0 = sampleAt(0.0, true);
        const at1 = sampleAt(1.0, false);
        const at1_5 = sampleAt(1.5, false);
        const at2_0 = sampleAt(2.0, false);
        const at2_5 = sampleAt(2.5, false);
        const at3_0 = sampleAt(3.0, false);
        const at4_0 = sampleAt(4.0, false);

        // 2. FREE_PROMPT bypasses tracking
        runKind = "free_prompt";
        findByText(container, "button", "自由提示词").click();
        const promptArea = container
          .querySelectorAll("textarea")
          .find((t) => t.placeholder.includes("自定义提示词"));
        promptArea.value = "描述画面";
        findByText(container, "button", "开始测试").click();
        await flushMicrotasks();
        const freeAt1 = sampleAt(1.0, false);
        const freeAt2 = sampleAt(2.0, false);

        // 3. CLASSIFICATION bypasses tracking
        runKind = "classification";
        findByText(container, "button", "目标识别模拟").click();
        findByText(container, "button", "开始测试").click();
        await flushMicrotasks();
        const clsAt1 = sampleAt(1.0, false);
        const clsAt2 = sampleAt(2.0, false);

        ctrl.destroy();
        console.log(JSON.stringify({
          at0,
          at1,
          at1_5,
          at2_0,
          at2_5,
          at3_0,
          at4_0,
          freeAt1,
          freeAt2,
          clsAt1,
          clsAt2,
        }));
        """
    )

    assert res["at0"]["count"] == 0
    assert "非采样时刻" in res["at0"]["hudText"]
    assert "已隐藏叠框" in res["at0"]["hudText"]

    assert res["at1"]["count"] == 1
    assert res["at1"]["rect"] == {"x": 100, "y": 100, "w": 60, "h": 40}

    assert res["at1_5"]["count"] == 1
    assert res["at1_5"]["rect"] == {"x": 125, "y": 110, "w": 65, "h": 45}

    assert res["at2_0"]["count"] == 1
    assert res["at2_0"]["rect"] == {"x": 150, "y": 120, "w": 70, "h": 50}
    assert res["at2_0"]["opacity"] == "1"
    assert res["at2_0"]["hudTone"] == "hit"
    assert "平滑跟踪 1 框" in res["at2_0"]["hudText"]

    assert res["at2_5"]["count"] == 1
    assert res["at2_5"]["rect"] == {"x": 175, "y": 130, "w": 75, "h": 55}

    assert res["at3_0"]["count"] == 1
    assert res["at3_0"]["rect"] == {"x": 200, "y": 140, "w": 80, "h": 60}

    assert res["at4_0"]["count"] == 0

    # FREE_PROMPT & CLASSIFICATION bypass tracking
    assert res["freeAt1"]["count"] == 0
    assert res["freeAt2"]["count"] == 0
    assert "非采样时刻" in res["freeAt2"]["hudText"]

    assert res["clsAt1"]["count"] == 0
    assert "命中 1 类" in res["clsAt1"]["hudText"]
    assert res["clsAt2"]["count"] == 0
    assert "非采样时刻" in res["clsAt2"]["hudText"]


def test_playground_pre_metadata_seek_aligns_selection_thumbs_overlay_and_results() -> None:
    """Gate 2 regression: pre-metadata seekVideoToFrame (currentTime === 0, paused === true)
    keeps selectedFrameName, thumbs, svgOverlay, and renderResults aligned to the sought frame."""
    res = _run_node_test(
        r"""
        const { doc } = createMockEnv();
        globalThis.URL = {
          createObjectURL: () => "blob:vid_premeta",
          revokeObjectURL: () => {},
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
                    name: "NodeDet",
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
                session_id: "s_premeta",
                media_type: "VIDEO",
                original_filename: "drone.mp4",
                frame_count: 3,
                size_bytes: 2048,
                frames: [
                  {
                    frame_index: 0, file_name: "frame_000.jpg", width: 640, height: 360,
                    target_t_ms: 1000, actual_pts_ms: 1000, image_url: "/f0",
                  },
                  {
                    frame_index: 1, file_name: "frame_001.jpg", width: 640, height: 360,
                    target_t_ms: 3000, actual_pts_ms: 3000, image_url: "/f1",
                  },
                  {
                    frame_index: 2, file_name: "frame_002.jpg", width: 640, height: 360,
                    target_t_ms: 5000, actual_pts_ms: 5000, image_url: "/f2",
                  },
                ],
              };
            }
            if (url === "/api/playground/run") {
              return {
                mode: "TARGET_SIMULATION",
                tile_mode: "FULL",
                frames: [
                  {
                    file_name: "frame_000.jpg", width: 640, height: 360,
                    actual_pts_ms: 1000, image_url: "/f0",
                  },
                  {
                    file_name: "frame_001.jpg", width: 640, height: 360,
                    actual_pts_ms: 3000, image_url: "/f1",
                  },
                  {
                    file_name: "frame_002.jpg", width: 640, height: 360,
                    actual_pts_ms: 5000, image_url: "/f2",
                  },
                ],
                results: [
                  {
                    endpoint_id: "ep1",
                    endpoint_name: "NodeDet",
                    ok: true,
                    model: "m",
                    mode: "DETECTION",
                    parser_profile: "wevisone_token",
                    frames: [
                      {
                        file_name: "frame_000.jpg", ok: true, width: 640, height: 360,
                        actual_pts_ms: 1000,
                        detections: [
                          { target_id: "t1", target_name: "car", x: 50, y: 50, w: 40, h: 40 },
                        ],
                      },
                      {
                        file_name: "frame_001.jpg", ok: true, width: 640, height: 360,
                        actual_pts_ms: 3000,
                        detections: [
                          { target_id: "t1", target_name: "car", x: 320, y: 180, w: 80, h: 60 },
                        ],
                      },
                      {
                        file_name: "frame_002.jpg", ok: true, width: 640, height: 360,
                        actual_pts_ms: 5000,
                        detections: [
                          { target_id: "t1", target_name: "car", x: 420, y: 220, w: 90, h: 70 },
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
        const pgSections = container.querySelectorAll(".pg-section");
        const resultsSection = pgSections[pgSections.length - 1];
        const thumbBtns = container.querySelectorAll(".pg-thumb-btn");
        const nextKfBtn = container
          .querySelectorAll("button")
          .find((b) => b.getAttribute("aria-label") === "下一关键帧");

        // Simulate pre-metadata <video>: paused === true and currentTime stays 0 on set
        videoEl.paused = true;
        Object.defineProperty(videoEl, "currentTime", {
          get() { return 0; },
          set() {},
          configurable: true,
        });

        const snapshot = () => {
          const rect = svgOverlay.querySelector("rect");
          return {
            thumbCurrents: thumbBtns.map((b) => b.getAttribute("aria-current")),
            overlayCount: svgOverlay.querySelectorAll("g").length,
            overlayRect: rect
              ? {
                  x: Number(rect.getAttribute("x")),
                  y: Number(rect.getAttribute("y")),
                  w: Number(rect.getAttribute("width")),
                  h: Number(rect.getAttribute("height")),
                }
              : null,
            resultsText: resultsSection.textContent,
          };
        };

        // 1. Seek directly to frame_001.jpg via thumbnail click while video.currentTime remains 0
        thumbBtns[1].click();
        const afterSeekTo1 = snapshot();

        // 2. Step +1 via 下一关键帧 -> confirms selection stayed on frame_001 and advances to 002
        nextKfBtn.click();
        const afterStepTo2 = snapshot();

        ctrl.destroy();
        console.log(JSON.stringify({ afterSeekTo1, afterStepTo2 }));
        """
    )

    s1 = res["afterSeekTo1"]
    assert s1["thumbCurrents"] == [None, "true", None]
    assert s1["overlayCount"] == 1
    assert s1["overlayRect"] == {"x": 320, "y": 180, "w": 80, "h": 60}
    assert "当前帧: frame_001.jpg" in s1["resultsText"]
    assert "当前帧: frame_000.jpg" not in s1["resultsText"]

    s2 = res["afterStepTo2"]
    assert s2["thumbCurrents"] == [None, None, "true"]
    assert s2["overlayCount"] == 1
    assert s2["overlayRect"] == {"x": 420, "y": 220, "w": 90, "h": 70}
    assert "当前帧: frame_002.jpg" in s2["resultsText"]
    assert "当前帧: frame_001.jpg" not in s2["resultsText"]
