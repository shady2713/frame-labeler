"""Regression tests covering GitHub UI issues #32 through #40."""

from __future__ import annotations

import importlib.util
from pathlib import Path

from fastapi.testclient import TestClient

from frame_labeler import SERVICE_NAME
from frame_labeler.api.app import create_app
from frame_labeler.config import Config

_FRONTEND_HELPER_PATH = Path(__file__).with_name("test_audit_fixes_frontend.py")
_SPEC = importlib.util.spec_from_file_location("_audit_fe_helper", _FRONTEND_HELPER_PATH)
assert _SPEC and _SPEC.loader
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)
_run_node_test = _MOD._run_node_test

CSRF_HEADERS = {
    "Origin": "http://testserver",
    "X-Requested-With": SERVICE_NAME,
}


def test_issue37_corrupt_jpeg_upload_returns_clean_chinese_without_temp_path(
    tmp_path: Path,
) -> None:
    """#37: Corrupt JPEG upload returns 400 with clean Chinese text and zero server temp paths."""
    app = create_app(Config(data_dir=tmp_path / "data"))
    with TestClient(app) as client:
        resp = client.post(
            "/api/playground/upload",
            files={"file": ("broken.jpg", b"\xff\xd8\xff\xe0not-a-valid-jpeg", "image/jpeg")},
            headers=CSRF_HEADERS,
        )
    assert resp.status_code == 400
    msg = str(resp.json().get("message", ""))
    assert "无法解码上传图像" in msg
    assert "/tmp" not in msg
    assert ".upload_raw" not in msg
    assert "cannot identify image file" not in msg.lower()


def test_issues_32_35_40_workspace_tabs_monitor_and_review_keyboard() -> None:
    """#32, #35, #40: Monitor 11/12 wording, WAI-ARIA tabs, review detail & keyboard."""
    result = _run_node_test(
        r"""
        const { doc, win } = createMockEnv();
        const ElProto = Object.getPrototypeOf(doc.createElement("div"));
        ElProto.focus = function () { doc.activeElement = this; };
        const container = doc.createElement("div");
        doc.body.appendChild(container);
        const { mount } = await import(`${WEB_JS_DIR}/pages/workspace.js`);

        const taskMonitor = {
          task_id: "t1",
          name: "无人机巡检",
          status: "COMPLETED_WITH_FAILURES",
          run_epoch: 1,
          plan_version: 1,
          mode: "DETECTION",
          tile_mode: "FULL",
          target_count: 4,
          estimated_requests: 12,
          counts: { batches: { SUCCEEDED: 11, FAILED: 1, TOTAL: 12 } },
          funnel: {
            videos_done: 1,
            videos_total: 1,
            frames_retained: 12,
            frames_total: 12,
            frames_complete: 11,
            batches_total: 12,
            batches_succeeded: 11,
            batches_failed: 1,
            batches_running: 0,
            batches_pending: 0,
          },
          endpoints: [],
          videos: [],
        };

        const frames = [
          {
            frame_id: 2,
            file_name: "f2.jpg",
            width: 1280,
            height: 720,
            inference_status: "COMPLETE",
            result_revision: 1,
            reviewed_revision: null,
            has_partial_coverage: false,
            hit_target_count: 1,
            deleted_by_user: false,
            detections: [{ target_id: "tg1", target_name: "叉车", x: 10, y: 10, w: 50, h: 50 }],
            filtered_detections: [
              {
                target_id: "tg2",
                target_name: "安全帽",
                tile_index: 0,
                x: 1,
                y: 1,
                w: 4,
                h: 4,
                filtered_reason: "MIN_BOX_PX",
              },
            ],
          },
        ];

        const ctrl = mount(container, {
          apiFetch: async (url) => {
            if (url === "/api/tasks") return { items: [taskMonitor] };
            if (url === "/api/tasks/t1/monitor") return taskMonitor;
            if (url.includes("/api/tasks/t1/frames?")) {
              return {
                total: 1,
                total_pages: 1,
                page: 1,
                filter_options: { targets: [], videos: [], endpoints: [] },
                frames,
              };
            }
            if (url === "/api/tasks/t1/frames/2") {
              return {
                ...frames[0],
                task_id: "t1",
                target_t_ms: 2000,
                actual_pts_ms: 2000,
                source_path: "/videos/long/path/flight.mp4",
                review_ready: true,
                targets: [
                  {
                    target_id: "tg1",
                    name: "叉车",
                    group_name: "机械",
                    status: "PRESENT",
                    positive_views: 1,
                    negative_views: 0,
                    total_views: 1,
                    partial_coverage: false,
                    reasons: [],
                  },
                  {
                    target_id: "tg2",
                    name: "安全帽",
                    group_name: "穿戴",
                    status: "UNJUDGED",
                    positive_views: 0,
                    negative_views: 0,
                    total_views: 1,
                    partial_coverage: true,
                    reasons: ["FILTERED_ONLY"],
                  },
                  {
                    target_id: "tg3",
                    name: "吊车",
                    group_name: "机械",
                    status: "ABSENT",
                    positive_views: 0,
                    negative_views: 1,
                    total_views: 1,
                    partial_coverage: false,
                    reasons: [],
                  },
                ],
                batches: [],
              };
            }
            return {};
          },
          subscribeEvents: () => () => {},
          showToast() {},
        });
        await flushMicrotasks();

        const monitorPane = container
          .querySelectorAll("div")
          .find((el) => el.dataset?.workspacePane === "monitor");
        const monitorText = monitorPane.textContent;
        const startBtn = findByText(container, "button", "启动");
        const retryBtn = findByText(container, "button", "重试失败批次");

        // Roving tabindex on tabs & aria-controls
        const tabs = container.querySelectorAll(".fl-tab-btn");
        const tabIndexesInitial = tabs.map((t) => t.tabIndex);
        const allTabsHaveControls = tabs.every((t) => Boolean(t.getAttribute("aria-controls")));
        const tabStrip = container.querySelector(".fl-tab-strip");
        doc.activeElement = tabs[0];
        tabStrip.dispatchEvent({ type: "keydown", key: "ArrowRight", stopPropagation() {} });
        const focusedAfterArrow = doc.activeElement?.dataset?.workspaceTab || null;

        // Switch to review tab & inspect frame #2
        const reviewTab = tabs.find((t) => t.dataset.workspaceTab === "review");
        reviewTab.click();
        await flushMicrotasks();

        const reviewPane = container
          .querySelectorAll("div")
          .find((el) => el.dataset?.workspacePane === "review");
        const batchHiddenInitially = reviewPane.querySelector(".fl-review-batch-strip").hidden;
        findByText(reviewPane, "button", "查看大图").click();
        await flushMicrotasks();

        const toolbarHiddenInDetail = reviewPane.querySelector(".fl-review-toolbar").hidden;
        const confirmBtn = findByText(reviewPane, "button", "确认复核");
        const targetBtns = reviewPane.querySelectorAll(".fl-target-toggle-btn");
        const primaryLabels = targetBtns.map(
          (b) => b.querySelector(".label-pill").textContent
        );
        const rawMetaText = targetBtns.map(
          (b) => b.querySelector(".fl-target-toggle-meta").textContent
        );

        // Toggle highlight via keyboard-focusable button
        targetBtns[0].click();
        const pressedAfterClick =
          reviewPane.querySelectorAll(".fl-target-toggle-btn")[0].getAttribute("aria-pressed");
        const grayBtnExists = Boolean(findByText(reviewPane, "button", "看灰框"));

        // ArrowRight while focus is on outer tab does NOT flip review frames
        doc.activeElement = reviewTab;
        win.dispatchEvent({ type: "keydown", key: "ArrowRight", target: reviewTab });
        await flushMicrotasks();

        ctrl.destroy();
        console.log(JSON.stringify({
          hasProcessed12: monitorText.includes("已处理 12/12、成功 11、失败 1"),
          startNotPrimaryWhenDisabled:
            startBtn.disabled && !startBtn.className.includes("btn-primary"),
          retryIsPrimary: !retryBtn.disabled && retryBtn.className.includes("btn-primary"),
          tabIndexesInitial,
          allTabsHaveControls,
          focusedAfterArrow,
          batchHiddenInitially,
          toolbarHiddenInDetail,
          hasConfirmReviewBtn: Boolean(confirmBtn),
          primaryLabels,
          rawMetaHas10Empty:
            rawMetaText[0].includes("原值 1") &&
            rawMetaText[1].includes("原值 空") &&
            rawMetaText[2].includes("原值 0"),
          pressedAfterClick,
          grayBtnExists,
        }));
        """
    )
    assert result["hasProcessed12"] is True
    assert result["startNotPrimaryWhenDisabled"] is True
    assert result["retryIsPrimary"] is True
    assert result["tabIndexesInitial"] == [0, -1, -1, -1]
    assert result["allTabsHaveControls"] is True
    assert result["focusedAfterArrow"] == "preview"
    assert result["batchHiddenInitially"] is True
    assert result["toolbarHiddenInDetail"] is True
    assert result["hasConfirmReviewBtn"] is True
    assert result["primaryLabels"] == ["命中", "未判定", "未命中"]
    assert result["rawMetaHas10Empty"] is True
    assert result["pressedAfterClick"] == "true"
    assert result["grayBtnExists"] is True


def test_issues_33_34_36_37_38_39_pages_contracts() -> None:
    """#33, #34, #36, #37, #38, #39: Tasks, Playground, Export, Settings, and Targets contracts."""
    result = _run_node_test(
        r"""
        const { doc } = createMockEnv();

        // --- #33 Tasks: sticky aside summary, missing feedback, non-default count, empty roots ---
        const tasksEl = doc.createElement("div");
        doc.body.appendChild(tasksEl);
        const { mount: mountTasks } = await import(`${WEB_JS_DIR}/pages/tasks.js`);
        let settingsOpened = false;
        const tkCtrl = mountTasks(tasksEl, {
          apiFetch: async (url) => {
            if (url === "/api/settings") {
              return {
                allowed_video_roots: [],
                default_frame_interval_sec: 2,
                inference_defaults: { tile_mode: "FULL", batch_size: 8 },
                blank_filter: { enabled: true },
                dedup: { enabled: true, scope: "TASK", max_hamming: 6 },
              };
            }
            if (url.startsWith("/api/targets")) return { items: [] };
            if (url.startsWith("/api/endpoints")) return { items: [] };
            if (url === "/api/tasks") return { items: [] };
            if (url.startsWith("/api/browse")) return { roots: [], entries: [] };
            return {};
          },
          openSettings: () => { settingsOpened = true; },
          showToast() {},
        });
        await flushMicrotasks();
        const goSetBtn = findByText(tasksEl, "button", "前往设置配置根目录");
        goSetBtn.click();
        const tkName = tasksEl.querySelector("#tk-name-input");
        tkName.value = "草稿名称";
        const tkInterval = tasksEl.querySelector("#tk-interval");
        tkInterval.value = "5";
        tkInterval.dispatchEvent({ type: "change" });
        const advSummary = tasksEl.querySelector("summary").textContent;
        await tkCtrl.refresh();
        const draftPreserved = tkName.value === "草稿名称";
        const asideText = tasksEl.querySelector("aside").textContent;
        tkCtrl.destroy();

        // --- #34 & #37 Playground: video-only opts, aligned failed card, exclusive states ---
        const pgEl = doc.createElement("div");
        doc.body.appendChild(pgEl);
        const { mount: mountPg } = await import(`${WEB_JS_DIR}/pages/playground.js`);
        const runDef = deferred();
        const pgCtrl = mountPg(pgEl, {
          apiFetch: async (url) => {
            if (url === "/api/endpoints") {
              return {
                items: [
                  {
                    endpoint_id: "epA",
                    name: "NodeA",
                    mode: "DETECTION",
                    model: "m",
                    parser_profile: "json_bbox",
                    max_concurrency: 2,
                    enabled: true,
                    archived: false,
                  },
                  {
                    endpoint_id: "epB",
                    name: "NodeB",
                    mode: "DETECTION",
                    model: "m",
                    parser_profile: "json_bbox",
                    max_concurrency: 2,
                    enabled: true,
                    archived: false,
                  },
                ],
              };
            }
            if (url === "/api/targets") return { items: [] };
            if (url === "/api/playground/upload") {
              return {
                session_id: "s1",
                media_type: "IMAGE",
                original_filename: "a.jpg",
                frame_count: 1,
                size_bytes: 123,
                frames: [
                  {
                    frame_index: 0,
                    file_name: "frame_000.jpg",
                    width: 640,
                    height: 360,
                    image_url: "/img",
                  },
                ],
              };
            }
            if (url === "/api/playground/run") return runDef.promise;
            return {};
          },
          showToast() {},
        });
        await flushMicrotasks();
        const pgFile = pgEl.querySelectorAll("input").find((i) => i.type === "file");
        const intervalInp = pgEl.querySelectorAll("input").find((i) => i.value === "2.0");
        const videoOptHiddenForImg = intervalInp.parentNode.parentNode.hidden;
        pgFile.files = [{ name: "a.jpg" }];
        pgFile.dispatchEvent({ type: "change" });
        findByText(pgEl, "button", "上传素材").click();
        await flushMicrotasks();
        // Select both epA and epB
        for (const card of pgEl.querySelectorAll(".pg-endpoint-card")) {
          const cb = card.querySelector("input");
          if (cb && !cb.checked) { cb.checked = true; cb.dispatchEvent({ type: "change" }); }
        }
        const kwInput = pgEl
          .querySelectorAll("textarea")
          .find((t) => t.placeholder.includes("测试目标词"));
        kwInput.value = "叉车";
        findByText(pgEl, "button", "开始测试").click();
        const pgSections = pgEl.querySelectorAll(".pg-section");
        const duringRunText = pgSections[pgSections.length - 1]?.textContent || pgEl.textContent;
        const noEmptyDuringRun =
          !duringRunText.includes("暂无测试结果") && duringRunText.includes("运行中");
        runDef.resolve({
          mode: "TARGET_SIMULATION",
          tile_mode: "FULL",
          frames: [{ file_name: "frame_000.jpg", width: 640, height: 360, image_url: "/img" }],
          results: [
            {
              endpoint_id: "epA",
              endpoint_name: "NodeA",
              ok: true,
              model: "m",
              mode: "DETECTION",
              parser_profile: "json_bbox",
              frames: [
                {
                  file_name: "frame_000.jpg",
                  ok: true,
                  width: 640,
                  height: 360,
                  image_url: "/img",
                  latency_ms: 40,
                  detections: [],
                  valid_detections: [],
                  filtered_detections: [],
                  suppressed_detections: [],
                  judgments: [],
                  raw_text: "[]",
                },
              ],
            },
            {
              endpoint_id: "epB",
              endpoint_name: "NodeB",
              ok: false,
              error_code: "HTTP_5XX",
              error_message: "HTTP 503 Service Unavailable",
              model: "m",
              mode: "DETECTION",
              parser_profile: "json_bbox",
              frames: [
                {
                  file_name: "frame_000.jpg",
                  ok: false,
                  error_code: "HTTP_5XX",
                  error_message: "HTTP 503 Service Unavailable",
                  width: 640,
                  height: 360,
                  image_url: "/img",
                  latency_ms: 12,
                  detections: [],
                  valid_detections: [],
                  filtered_detections: [],
                  suppressed_detections: [],
                  judgments: [],
                  raw_text: "",
                },
              ],
            },
          ],
        });
        await flushMicrotasks();
        const pgCards = pgEl.querySelectorAll(".pg-result-card");
        const failedCardChildren = pgCards[1].children.map((c) => c.className);
        const viewerBeforeNoticeOnFailed =
          failedCardChildren.indexOf("pg-viewer-host") >= 0 &&
          failedCardChildren.indexOf("pg-viewer-host") < failedCardChildren.indexOf("notice");
        const partialFailShown = pgEl.textContent.includes("部分失败");
        const zeroHitShown = pgEl.textContent.includes("成功 · 零命中");
        pgCtrl.destroy();

        // --- #36 Export: >120 char ZIP path copy, persistent status, subset preserved ---
        const expEl = doc.createElement("div");
        doc.body.appendChild(expEl);
        const { mount: mountExp } = await import(`${WEB_JS_DIR}/pages/workspace_export.js`);
        const longZipPath =
          "/very/long/export/root/" + "segment_".repeat(16) + "cvat_yolo_ultralytics.zip";
        let openedReviewCov = null;
        const expCtrl = mountExp(expEl, {
          apiFetch: async (url) => {
            if (url === "/api/tasks/t1") {
              return {
                task_id: "t1",
                name: "T1",
                snapshot: {
                  mode: "DETECTION",
                  targets: [
                    { target_id: "a", name: "A", group_name: "G" },
                    { target_id: "b", name: "B", group_name: "G" },
                  ],
                },
                counts: { frames: { RETAINED: 8 } },
              };
            }
            if (url === "/api/tasks/t1/exports") {
              return {
                items: [
                  {
                    export_id: "exp_001",
                    mode: "CVAT_PREANNOTATION",
                    split_mode: "NONE",
                    task_mode: "DETECTION",
                    frame_count: 8,
                    incomplete_frame_count: 3,
                    deleted_frame_count: 1,
                    exported_target_count: 2,
                    cvat_roundtrip: "UNVERIFIED",
                    export_dir: "/very/long/export/root/" + "segment_".repeat(15) + "exp_001",
                    artifacts: {
                      cvat_yolo_ultralytics_zip: longZipPath,
                      incomplete_review_csv: "/very/long/export/root/incomplete_review.csv",
                    },
                    readme_text: "ok",
                  },
                ],
              };
            }
            return {};
          },
          openReviewTab: (opts) => { openedReviewCov = opts?.coverage || null; },
          showToast() {},
        });
        await expCtrl.onActivate("t1", null);
        const zipCopyBtn = expEl
          .querySelectorAll("button")
          .find((b) => b.dataset?.copyPath === longZipPath);
        const goIncReview = findByText(expEl, "button", "前往复核覆盖不足帧");
        goIncReview.click();
        expCtrl.destroy();

        // --- #37 & #38 Settings: 2 direct endpoint actions, 1-place feedback, inline error ---
        const setEl = doc.createElement("div");
        doc.body.appendChild(setEl);
        const { mount: mountSet } = await import(`${WEB_JS_DIR}/pages/settings.js`);
        const setToasts = [];
        let shutdownPosts = 0;
        let settingsPuts = 0;
        const setCtrl = mountSet(setEl, {
          apiFetch: async (url, opts) => {
            if (url === "/api/system/status") {
              return {
                pid: 99,
                status: "running",
                host: "127.0.0.1",
                port: 8000,
                disk_free_gb: 50,
                min_free_disk_gb: 10,
                data_dir: "/d",
              };
            }
            if (url === "/api/system/shutdown") { shutdownPosts += 1; return { ok: true }; }
            if (url === "/api/settings" && opts?.method === "PUT") {
              settingsPuts += 1;
              return {};
            }
            if (url === "/api/settings") {
              return {
                allowed_video_roots: [],
                min_free_disk_gb: 10,
                default_frame_interval_sec: 2,
                blank_filter: {
                  enabled: true,
                  preset: "standard",
                  solid_std_max: 6,
                  solid_range_max: 18,
                  solid_block_std_max: 8,
                  black_mean_max: 15,
                  black_std_max: 12,
                  white_mean_min: 245,
                  white_std_max: 12,
                },
                dedup: { enabled: true, scope: "TASK", preset: "standard", max_hamming: 6 },
                inference_defaults: {
                  batch_size: 8,
                  tile_mode: "FULL",
                  tile_overlap: 0.15,
                  nms_iou: 0.5,
                  min_box_px: 8,
                  max_box_coverage: 0.95,
                  full_tile_coverage: 0.95,
                  max_retries: 2,
                  endpoint_cooldown_sec: 60,
                },
              };
            }
            if (url.startsWith("/api/endpoints") && url.endsWith("/test")) {
              return { ok: true, http_status: 200, latency_ms: 25, message: "连通正常" };
            }
            if (url.startsWith("/api/endpoints")) {
              return {
                items: [
                  {
                    endpoint_id: "e1",
                    name: "N1",
                    base_url: "http://127.0.0.1:8000/v1",
                    model: "m",
                    mode: "DETECTION",
                    parser_profile: "json_bbox",
                    max_concurrency: 2,
                    timeout_sec: 30,
                    max_image_edge: 0,
                    config_version: 1,
                    enabled: true,
                    archived: false,
                    has_api_key: false,
                  },
                ],
              };
            }
            if (url.startsWith("/api/browse")) return { roots: [], entries: [] };
            return {};
          },
          confirmDialog: async () => false,
          showToast: (msg, type) => setToasts.push({ msg, type }),
        });
        await flushMicrotasks();
        const directEpBtns = setEl
          .querySelector(".fl-ep-ops")
          .children.filter((c) => c.tagName === "BUTTON");
        const hasMoreDetails = Boolean(setEl.querySelector(".fl-ep-more"));
        const thresholdsCollapsed = !setEl.querySelector(".fl-disclosure").open;
        // Cancel shutdown sends 0 requests
        findByText(setEl, "button", "停止服务").click();
        await flushMicrotasks();
        // Test connectivity success -> 0 success toasts, inline diagnostic updated
        const toastsBeforeTest = setToasts.length;
        findByText(setEl, "button", "测试连通").click();
        await flushMicrotasks();
        const successToastsAfterTest = setToasts
          .slice(toastsBeforeTest)
          .filter((t) => t.type === "success").length;
        const inlineProbeText = setEl.querySelector(".fl-probe-result").textContent;
        // Clear disk threshold -> inline aria-invalid + aria-describedby + 0 PUTs
        const minDiskInp = setEl.querySelector("#fl-min-disk");
        minDiskInp.value = "";
        setEl.querySelector("form").dispatchEvent({ type: "submit" });
        await flushMicrotasks();
        const diskInvalidAttr = minDiskInp.getAttribute("aria-invalid");
        const diskErrId = minDiskInp.getAttribute("aria-describedby");
        const diskErrText = diskErrId
          ? diskErrId
              .split(/\s+/)
              .filter(Boolean)
              .map((id) => setEl.querySelector(`#${id}`)?.textContent || "")
              .join(" ")
          : "";
        setCtrl.destroy();

        // --- #39 Targets: 3 status tabs, neutral archive button, recovery banner ---
        const ElProto = Object.getPrototypeOf(doc.createElement("div"));
        const origSetAttr = ElProto.setAttribute;
        ElProto.setAttribute = function (k, v) {
          origSetAttr.call(this, k, v);
          if (k === "hidden") this.hidden = true;
          if (k.startsWith("data-")) {
            const camel = k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
            this.dataset[camel] = String(v);
          }
        };
        ElProto.append = function (...nodes) {
          for (const n of nodes) {
            if (typeof n === "string") this.appendChild(doc.createTextNode(n));
            else if (n && n.tagName === "#FRAGMENT") {
              for (const ch of [...n.children]) this.appendChild(ch);
            } else if (n) this.appendChild(n);
          }
        };
        const origReplace = ElProto.replaceChildren;
        ElProto.replaceChildren = function (...nodes) {
          const expanded = [];
          for (const n of nodes) {
            if (n && n.tagName === "#FRAGMENT") expanded.push(...n.children);
            else expanded.push(n);
          }
          return origReplace.call(this, ...expanded);
        };
        ElProto.closest = function (sel) {
          let cur = this;
          while (cur) {
            if (cur.tagName === "BUTTON") {
              if (sel === "button[data-action]" && cur.getAttribute("data-action")) {
                return cur;
              }
              if (sel === "button[data-group]" && cur.getAttribute("data-group") !== null) {
                return cur;
              }
              if (sel === "button[data-status-view]" && cur.getAttribute("data-status-view")) {
                return cur;
              }
            }
            cur = cur.parentNode;
          }
          return null;
        };
        doc.createDocumentFragment = () => {
          const f = doc.createElement("div");
          f.tagName = "#FRAGMENT";
          return f;
        };
        const tgEl = doc.createElement("div");
        doc.body.appendChild(tgEl);
        const { mount: mountTg } = await import(`${WEB_JS_DIR}/pages/targets.js`);
        let archivedFlag = false;
        const tgCtrl = mountTg(tgEl, {
          apiFetch: async (url, opts) => {
            if (url === "/api/targets/t_1" && opts?.method === "PUT") {
              archivedFlag = JSON.parse(opts.body).archived;
              return { target_id: "t_1", name: "叉车", archived: archivedFlag };
            }
            if (url.startsWith("/api/targets")) {
              return {
                items: [
                  {
                    target_id: "t_1",
                    name: "叉车",
                    group_name: "机械",
                    description: "forklift",
                    archived: archivedFlag,
                  },
                  {
                    target_id: "t_2",
                    name: "安全帽",
                    group_name: "穿戴",
                    description: "helmet",
                    archived: true,
                  },
                ],
                groups: [],
              };
            }
            return {};
          },
          toast: { showToast() {} },
        });
        await flushMicrotasks();
        const statusTextsBefore = tgEl
          .querySelectorAll(".targets-status-tab")
          .map((b) => b.textContent);
        const archiveBtn = tgEl
          .querySelectorAll("button")
          .find((b) => b.getAttribute("data-action") === "toggle-archive");
        const archiveAriaLabel = archiveBtn.getAttribute("aria-label");
        const archiveNotDanger = !archiveBtn.className.includes("danger");
        tgEl.querySelector("tbody").dispatchEvent({ type: "click", target: archiveBtn });
        await flushMicrotasks();
        const recoveryBannerVisible = !tgEl.querySelector(".targets-archive-banner").hidden;
        const statusTextsAfterArchive = tgEl
          .querySelectorAll(".targets-status-tab")
          .map((b) => b.textContent);
        findByText(tgEl, "button", "立即恢复").click();
        await flushMicrotasks();
        const statusTextsAfterRestore = tgEl
          .querySelectorAll(".targets-status-tab")
          .map((b) => b.textContent);
        tgCtrl.destroy();

        console.log(JSON.stringify({
          settingsOpened,
          advHasNonDefault1: advSummary.includes("1 项非默认"),
          draftPreserved,
          asideHasMissing: asideText.includes("还需补全"),
          videoOptHiddenForImg,
          noEmptyDuringRun,
          viewerBeforeNoticeOnFailed,
          partialFailShown,
          zeroHitShown,
          hasZipCopyBtn: Boolean(zipCopyBtn),
          openedReviewCov,
          directEpBtnCount: directEpBtns.length,
          hasMoreDetails,
          thresholdsCollapsed,
          shutdownPosts,
          successToastsAfterTest,
          inlineProbeHas25ms: inlineProbeText.includes("25 ms"),
          settingsPuts,
          diskInvalidAttr,
          diskErrHasRange: diskErrText.includes("0–100000"),
          statusTextsBefore,
          archiveAriaLabel,
          archiveNotDanger,
          recoveryBannerVisible,
          statusTextsAfterArchive,
          statusTextsAfterRestore,
        }));
        """
    )
    assert result["settingsOpened"] is True
    assert result["advHasNonDefault1"] is True
    assert result["draftPreserved"] is True
    assert result["asideHasMissing"] is True
    assert result["videoOptHiddenForImg"] is True
    assert result["noEmptyDuringRun"] is True
    assert result["viewerBeforeNoticeOnFailed"] is True
    assert result["partialFailShown"] is True
    assert result["zeroHitShown"] is True
    assert result["hasZipCopyBtn"] is True
    assert result["openedReviewCov"] == "INCOMPLETE"
    assert result["directEpBtnCount"] == 2
    assert result["hasMoreDetails"] is True
    assert result["thresholdsCollapsed"] is True
    assert result["shutdownPosts"] == 0
    assert result["successToastsAfterTest"] == 0
    assert result["inlineProbeHas25ms"] is True
    assert result["settingsPuts"] == 0
    assert result["diskInvalidAttr"] == "true"
    assert result["diskErrHasRange"] is True
    assert result["statusTextsBefore"] == ["正常 (1)", "已归档 (1)", "全部 (2)"]
    assert result["archiveAriaLabel"] == "归档目标 叉车"
    assert result["archiveNotDanger"] is True
    assert result["recoveryBannerVisible"] is True
    assert result["statusTextsAfterArchive"] == ["正常 (0)", "已归档 (2)", "全部 (2)"]
    assert result["statusTextsAfterRestore"] == ["正常 (1)", "已归档 (1)", "全部 (2)"]
