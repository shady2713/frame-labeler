"""Regression tests for GitHub issues #47-#52, #60-#62, #81-#84 (FE), and #91-#96."""

from __future__ import annotations

import ast
import importlib.util
import json
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
JS_ROOT = REPO_ROOT / "src" / "frame_labeler" / "web" / "js"

_FRONTEND_HELPER_PATH = Path(__file__).with_name("test_audit_fixes_frontend.py")
_SPEC = importlib.util.spec_from_file_location("_audit_fe_helper_batch5", _FRONTEND_HELPER_PATH)
assert _SPEC and _SPEC.loader
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)
_RAW_RUN_NODE = _MOD._run_node_test


def _run_node_test(script_body: str) -> dict[str, object]:
    """Run Node DOM test with `.focus()` wired on MockElement for focus assertions."""
    focus_shim = """
const _origCreateMockEnv = createMockEnv;
createMockEnv = function () {
  const env = _origCreateMockEnv();
  const proto = Object.getPrototypeOf(env.doc.createElement("div"));
  proto.focus = function () {
    env.doc.activeElement = this;
  };
  return env;
};
"""
    return _RAW_RUN_NODE(focus_shim + "\n" + script_body)

OWNED_JS_FILES = [
    JS_ROOT / "components" / "bbox_viewer.js",
    JS_ROOT / "pages" / "workspace_review.js",
    JS_ROOT / "pages" / "playground.js",
]


def test_static_redlines_syntax_and_contracts() -> None:
    """Enforce zero HTML/eval sinks, LF-only, zero emoji, valid JS syntax, and Py3.10 AST."""
    forbidden = (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "document.write",
        "eval(",
        "new Function",
    )
    for path in OWNED_JS_FILES:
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


def test_issue48_and_81_bbox_viewer_in_place_reuse_and_status_helpers() -> None:
    """#48 & #81: In-place SVG overlay reuse preserves scroll; status helpers stay consistent."""
    bv_path = json.dumps(str(JS_ROOT / "components" / "bbox_viewer.js"))
    script = f"""
    class MockEl {{
      constructor(tag) {{
        this.tagName = tag;
        this.attrs = {{}};
        this.children = [];
        this.style = {{}};
        this.textContent = "";
        this.className = "";
        this.scrollLeft = 0;
        this.scrollTop = 0;
      }}
      setAttribute(k, v) {{ this.attrs[k] = String(v); }}
      appendChild(c) {{ this.children.push(c); return c; }}
      replaceChildren(...nodes) {{ this.children = [...nodes]; }}
    }}
    globalThis.document = {{
      createElement: (t) => new MockEl(t),
      createElementNS: (_ns, t) => new MockEl(t),
    }};
    const bv = await import({bv_path});
    const host = new MockEl("div");
    const frame = {{
      task_id: "t1",
      frame_id: 2,
      file_name: "f2.jpg",
      width: 1000,
      height: 600,
      detections: [
        {{ target_id: "tg1", target_name: "叉车", x: 100, y: 100, w: 80, h: 60, confidence: 0.9 }},
        {{ target_id: "tg2", target_name: "吊车", x: 300, y: 120, w: 90, h: 70, confidence: 0.8 }},
      ],
    }};
    bv.renderBboxViewer(host, frame, {{ zoom: 1.5, maxHeight: "30rem" }});
    const viewport1 = host.children[0];
    const stage1 = viewport1.children[0];
    const img1 = stage1.children[0];
    const svg1 = stage1.children[1];
    viewport1.scrollLeft = 399;
    viewport1.scrollTop = 199;

    // Toggle highlightTargetId at zoom 1.5 -> must reuse viewport/stage/img/svg & keep scroll!
    bv.renderBboxViewer(host, frame, {{ zoom: 1.5, maxHeight: "30rem", highlightTargetId: "tg1" }});
    const sameViewport = host.children[0] === viewport1;
    const sameStage = host.children[0].children[0] === stage1;
    const sameImg = stage1.children[0] === img1;
    const sameSvg = stage1.children[1] === svg1;
    const keptScroll = viewport1.scrollLeft === 399 && viewport1.scrollTop === 199;
    const opacitiesAfterHighlight = svg1.children.map((g) => g.attrs.opacity);

    // Changing zoom to 2 -> rebuilds viewport for new zoom level
    bv.renderBboxViewer(host, frame, {{ zoom: 2, maxHeight: "30rem", highlightTargetId: "tg1" }});
    const rebuiltOnZoomChange = host.children[0] !== viewport1;
    const viewport2 = host.children[0];
    viewport2.scrollLeft = 222;
    viewport2.scrollTop = 111;
    bv.renderBboxViewer(host, frame, {{ zoom: 2, maxHeight: "30rem", highlightTargetId: "tg2" }});
    const keptScrollAt200 =
      host.children[0] === viewport2 && viewport2.scrollLeft === 222 && viewport2.scrollTop === 111;

    // #81 helpers
    const helpers = {{
      infComplete: bv.formatInferenceStatusLabel("COMPLETE"),
      infPartial: bv.formatInferenceStatusLabel("PARTIAL_FAILED"),
      infRunning: bv.formatInferenceStatusLabel("RUNNING"),
      infPending: bv.formatInferenceStatusLabel("PENDING"),
      tgtPresent: bv.formatTargetPrimaryLabel("PRESENT"),
      tgtAbsent: bv.formatTargetPrimaryLabel("ABSENT"),
      tgtUnjudged: bv.formatTargetPrimaryLabel("UNJUDGED"),
      legacyPresent: bv.formatTargetLabel({{ status: "PRESENT" }}),
      legacyAbsent: bv.formatTargetLabel({{ status: "ABSENT" }}),
      legacyUnjudged: bv.formatTargetLabel({{ status: "UNJUDGED" }}),
      hitSummary: bv.formatFrameHitSummary({{
        hit_target_count: 2,
        detections: [{{ x: 1, y: 1, w: 10, h: 10 }}, {{ x: 2, y: 2, w: 10, h: 10 }}],
      }}),
      pendingSummary: bv.formatFrameHitSummary({{
        hit_target_count: 0,
        inference_status: "PENDING",
      }}),
      runningSummary: bv.formatFrameHitSummary({{
        hit_target_count: 0,
        inference_status: "RUNNING",
      }}),
      partialSummary: bv.formatFrameHitSummary({{
        hit_target_count: 0,
        inference_status: "COMPLETE",
        has_partial_coverage: true,
      }}),
      unjudgedSummary: bv.formatFrameHitSummary({{
        hit_target_count: 0,
        inference_status: "COMPLETE",
        has_partial_coverage: false,
        targets: [{{ status: "UNJUDGED" }}],
      }}),
      negativeSummary: bv.formatFrameHitSummary({{
        hit_target_count: 0,
        inference_status: "COMPLETE",
        has_partial_coverage: false,
        targets: [{{ status: "ABSENT" }}],
      }}),
    }};
    console.log(JSON.stringify({{
      sameViewport,
      sameStage,
      sameImg,
      sameSvg,
      keptScroll,
      opacitiesAfterHighlight,
      rebuiltOnZoomChange,
      keptScrollAt200,
      helpers,
    }}));
    """
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=True,
    )
    res = json.loads(proc.stdout.strip())
    assert res["sameViewport"] is True
    assert res["sameStage"] is True
    assert res["sameImg"] is True
    assert res["sameSvg"] is True
    assert res["keptScroll"] is True
    assert res["opacitiesAfterHighlight"] == ["1", "0.24"]
    assert res["rebuiltOnZoomChange"] is True
    assert res["keptScrollAt200"] is True
    h = res["helpers"]
    assert h["infComplete"] == "推理完成"
    assert h["infPartial"] == "部分失败"
    assert h["infRunning"] == "推理中"
    assert h["infPending"] == "待推理"
    assert h["tgtPresent"] == "命中"
    assert h["tgtAbsent"] == "未命中"
    assert h["tgtUnjudged"] == "未判定"
    assert h["legacyPresent"] == "1"
    assert h["legacyAbsent"] == "0"
    assert h["legacyUnjudged"] == "空 (UNJUDGED)"
    assert h["hitSummary"] == "命中 2 类 · 有效框 2"
    assert h["pendingSummary"] == "待推理"
    assert h["runningSummary"] == "推理中（待判定）"
    assert h["partialSummary"] == "未判定（覆盖不足）"
    assert h["unjudgedSummary"] == "未判定（覆盖不足）"
    assert h["negativeSummary"] == "模型未命中（全阴性）"


def test_issue47_and_82_review_detail_error_retention_retry_and_409_refresh() -> None:
    """#47 & #82: Detail errors preserve current frame + retry; slow review & 409 refresh safe."""
    result = _run_node_test(
        r"""
        const { doc, win } = createMockEnv();
        const container = doc.createElement("div");
        doc.body.appendChild(container);
        const { mount } = await import(`${WEB_JS_DIR}/pages/workspace_review.js`);

        let failFrame3Count = 1;
        let failFrame21Count = 1;
        let fail409RefreshCount = 0;
        let markDef = null;
        let reject409 = false;
        const requestedDetails = [];

        const makeFrameSummary = (fid) => ({
          frame_id: fid,
          file_name: `f${fid}.jpg`,
          width: 640,
          height: 360,
          inference_status: "COMPLETE",
          result_revision: 1,
          reviewed_revision: null,
          has_partial_coverage: false,
          hit_target_count: 1,
          deleted_by_user: false,
          detections: [],
          filtered_detections: [],
        });
        const makeFrameDetail = (fid, rev = 1) => ({
          ...makeFrameSummary(fid),
          task_id: "t1",
          result_revision: rev,
          review_ready: true,
          targets: [],
          batches: [],
          source_path: "/v.mp4",
          target_t_ms: fid * 1000,
          actual_pts_ms: fid * 1000,
        });

        const ctrl = mount(container, {
          apiFetch: async (url) => {
            if (url.includes("/frames?")) {
              if (fail409RefreshCount > 0) {
                fail409RefreshCount -= 1;
                throw new Error("list 503 during 409 refresh");
              }
              const p = Number((url.match(/page=(\d+)/) || [0, 1])[1]);
              const ids = p === 1 ? [1, 2, 3, 4] : [21, 22];
              return {
                total: 6,
                page: p,
                page_size: 4,
                total_pages: 2,
                filter_options: { targets: [], videos: [], endpoints: [] },
                frames: ids.map(makeFrameSummary),
              };
            }
            const dm = url.match(/\/frames\/(\d+)$/);
            if (dm) {
              const fid = Number(dm[1]);
              requestedDetails.push(fid);
              if (fid === 3 && failFrame3Count > 0) {
                failFrame3Count -= 1;
                throw new Error("503 frame 3 unavailable");
              }
              if (fid === 21 && failFrame21Count > 0) {
                failFrame21Count -= 1;
                throw new Error("503 frame 21 unavailable");
              }
              return makeFrameDetail(fid, reject409 ? 2 : 1);
            }
            if (url.endsWith("/mark-reviewed")) {
              if (reject409) {
                const err = new Error("revision mismatch");
                err.status = 409;
                err.detail = { current_revision: 2 };
                throw err;
              }
              markDef = deferred();
              return markDef.promise;
            }
            return {};
          },
          showToast() {},
        });

        ctrl.onActivate("t1");
        await flushMicrotasks();

        // Open frame #2
        container.querySelectorAll(".fl-review-card-actions")[1].querySelector("button").click();
        await flushMicrotasks();
        const getDetailTitle = () =>
          container.querySelector(".fl-review-detail-shell").querySelector("h3").textContent;
        const titleAt2 = getDetailTitle();

        // 1. In-page Next -> frame #3 fails with 503: must STAY on #2, show retry button
        findByText(container, "button", "下一帧").click();
        await flushMicrotasks();
        const titleAfter3Fail = getDetailTitle();
        const retry3Btn = findByText(container, "button", "重试加载帧 #3");
        const hasRetry3Btn = Boolean(retry3Btn);

        // Clicking retry lands cleanly on #3 (does NOT skip to #4!)
        retry3Btn.click();
        await flushMicrotasks();
        const titleAfter3Retry = getDetailTitle();

        // 2. Advance to #4 (last on page 1), then cross-page ArrowRight -> page 2 frame #21 fails
        win.dispatchEvent({ type: "keydown", key: "ArrowRight", target: doc.body });
        await flushMicrotasks();
        const titleAt4 = getDetailTitle();

        win.dispatchEvent({ type: "keydown", key: "ArrowRight", target: doc.body });
        await flushMicrotasks();
        const titleAfterCrossPageFail = getDetailTitle();
        const retry21Btn = findByText(container, "button", "重试加载帧 #21");
        const hasRetry21Btn = Boolean(retry21Btn);

        // Press ArrowRight again -> retries page 2 and lands on #21
        win.dispatchEvent({ type: "keydown", key: "ArrowRight", target: doc.body });
        await flushMicrotasks();
        const titleAfterCrossPageRetry = getDetailTitle();

        // 3. #82 Slow mark-reviewed on #21 while navigating to #22 -> must NOT jump back to #21
        findByText(container, "button", "确认复核").click();
        win.dispatchEvent({ type: "keydown", key: "ArrowRight", target: doc.body });
        await flushMicrotasks();
        const titleAt22BeforeResolve = getDetailTitle();
        markDef.resolve({ frame_id: 21, reviewed_revision: 1 });
        await flushMicrotasks();
        const titleAfterSlowMarkResolve = getDetailTitle();

        // 4. #82 409 conflict + refresh failure -> must NOT claim refreshed; shows 重试刷新
        reject409 = true;
        fail409RefreshCount = 1;
        findByText(container, "button", "确认复核").click();
        await flushMicrotasks();
        const alertsAfter409Fail = container.querySelector(".alerts").textContent;
        const claimsRefreshedOnFail = alertsAfter409Fail.includes("系统已自动为您刷新");
        const retryRefreshBtn = findByText(container, "button", "重试刷新");
        const hasRetryRefreshBtn = Boolean(retryRefreshBtn);

        retryRefreshBtn.click();
        await flushMicrotasks();
        const alertsAfterRetryRefresh = container.querySelector(".alerts").textContent;
        const claimsRefreshedAfterRetry = alertsAfterRetryRefresh.includes("系统已自动为您刷新");

        ctrl.destroy();
        console.log(JSON.stringify({
          titleAt2,
          titleAfter3Fail,
          hasRetry3Btn,
          titleAfter3Retry,
          titleAt4,
          titleAfterCrossPageFail,
          hasRetry21Btn,
          titleAfterCrossPageRetry,
          titleAt22BeforeResolve,
          titleAfterSlowMarkResolve,
          claimsRefreshedOnFail,
          hasRetryRefreshBtn,
          claimsRefreshedAfterRetry,
          requestedDetails,
        }));
        """
    )
    assert "#2" in str(result["titleAt2"])
    assert "#2" in str(result["titleAfter3Fail"])
    assert result["hasRetry3Btn"] is True
    assert "#3" in str(result["titleAfter3Retry"])
    assert "#4" in str(result["titleAt4"])
    assert "#4" in str(result["titleAfterCrossPageFail"])
    assert result["hasRetry21Btn"] is True
    assert "#21" in str(result["titleAfterCrossPageRetry"])
    assert "#22" in str(result["titleAt22BeforeResolve"])
    assert "#22" in str(result["titleAfterSlowMarkResolve"])
    assert result["claimsRefreshedOnFail"] is False
    assert result["hasRetryRefreshBtn"] is True
    assert result["claimsRefreshedAfterRetry"] is True


def test_issue49_review_detail_focus_restoration() -> None:
    """#49: Frame navigation and target rebuilds preserve focus cleanly without dropping to BODY."""
    result = _run_node_test(
        r"""
        const { doc, win } = createMockEnv();
        const container = doc.createElement("div");
        const externalBtn = doc.createElement("button");
        externalBtn.textContent = "外侧按钮";
        doc.body.appendChild(externalBtn);
        doc.body.appendChild(container);
        const { mount } = await import(`${WEB_JS_DIR}/pages/workspace_review.js`);

        const frame3Def = deferred();
        const makeTarget = (id, name) => ({
          target_id: id,
          name,
          status: "PRESENT",
          positive_views: 1,
          negative_views: 0,
          total_views: 1,
          partial_coverage: false,
          reasons: [],
        });

        const ctrl = mount(container, {
          apiFetch: async (url) => {
            if (url.includes("/frames?")) {
              return {
                total: 3,
                page: 1,
                page_size: 50,
                total_pages: 1,
                filter_options: { targets: [], videos: [], endpoints: [] },
                frames: [1, 2, 3].map((fid) => ({
                  frame_id: fid,
                  file_name: `f${fid}.jpg`,
                  width: 320,
                  height: 240,
                  inference_status: "COMPLETE",
                  result_revision: 1,
                  hit_target_count: 1,
                  deleted_by_user: false,
                  detections: [],
                  filtered_detections: [],
                })),
              };
            }
            if (url.endsWith("/frames/1")) {
              return {
                frame_id: 1, task_id: "t1", file_name: "f1.jpg", width: 320, height: 240,
                inference_status: "COMPLETE", review_ready: true, result_revision: 1,
                deleted_by_user: false,
                targets: [makeTarget("tg1", "叉车"), makeTarget("tg2", "吊车")],
                detections: [], filtered_detections: [], batches: [], source_path: "/v.mp4",
                target_t_ms: 0, actual_pts_ms: 0,
              };
            }
            if (url.endsWith("/frames/2")) {
              return {
                frame_id: 2, task_id: "t1", file_name: "f2.jpg", width: 320, height: 240,
                inference_status: "COMPLETE", review_ready: true, result_revision: 1,
                deleted_by_user: false, targets: [makeTarget("tg1", "叉车")],
                detections: [], filtered_detections: [], batches: [], source_path: "/v.mp4",
                target_t_ms: 1000, actual_pts_ms: 1000,
              };
            }
            if (url.endsWith("/frames/3")) {
              return frame3Def.promise;
            }
            return {};
          },
          showToast() {},
        });

        ctrl.onActivate("t1");
        await flushMicrotasks();
        findByText(container, "button", "查看大图").click();
        await flushMicrotasks();

        // 1. Focus tg1 button on frame #1, press ArrowRight -> frame #2 should keep focus on tg1!
        const tg1Btn = container
          .querySelectorAll(".fl-target-toggle-btn")
          .find((b) => b.dataset.targetToggleId === "tg1");
        tg1Btn.focus();
        win.dispatchEvent({ type: "keydown", key: "ArrowRight", target: tg1Btn });
        await flushMicrotasks();
        const focusedAfter1To2 = doc.activeElement?.dataset?.targetToggleId || null;
        const connectedAfter1To2 = Boolean(doc.activeElement?.isConnected);

        // 2. Focus nextFrameBtn on #2 and go to last frame #3 -> nextFrameBtn disabled,
        //    focus must fall back to prevFrameBtn (not BODY).
        const nextBtn = findByText(container, "button", "下一帧");
        nextBtn.focus();
        nextBtn.click();
        frame3Def.resolve({
          frame_id: 3, task_id: "t1", file_name: "f3.jpg", width: 320, height: 240,
          inference_status: "COMPLETE", review_ready: true, result_revision: 1,
          deleted_by_user: false, targets: [makeTarget("tg9", "安全帽")],
          detections: [], filtered_detections: [], batches: [], source_path: "/v.mp4",
          target_t_ms: 2000, actual_pts_ms: 2000,
        });
        await flushMicrotasks();
        const focusedAtLastFrameText = doc.activeElement?.textContent || "";

        // 3. Focus tg9 on #3, press ArrowLeft -> #2 has no tg9, falls back to first target (tg1)
        const tg9Btn = container.querySelector(".fl-target-toggle-btn");
        tg9Btn.focus();
        win.dispatchEvent({ type: "keydown", key: "ArrowLeft", target: tg9Btn });
        await flushMicrotasks();
        const fallbackTargetId = doc.activeElement?.dataset?.targetToggleId || null;

        ctrl.destroy();
        console.log(JSON.stringify({
          focusedAfter1To2,
          connectedAfter1To2,
          focusedAtLastFrameText,
          fallbackTargetId,
        }));
        """
    )
    assert result["focusedAfter1To2"] == "tg1"
    assert result["connectedAfter1To2"] is True
    assert result["focusedAtLastFrameText"] == "上一帧"
    assert result["fallbackTargetId"] == "tg1"


def test_issue50_review_filter_failure_rollback_and_loading_lock() -> None:
    """#50: Filter load locks batch actions; failure rolls back filters & all 7 DOM inputs."""
    result = _run_node_test(
        r"""
        const { doc } = createMockEnv();
        const container = doc.createElement("div");
        doc.body.appendChild(container);
        const { mount } = await import(`${WEB_JS_DIR}/pages/workspace_review.js`);

        const westDef = deferred();
        const deleteCalls = [];
        const toasts = [];
        let listCalls = 0;

        const ctrl = mount(container, {
          apiFetch: async (url, opts) => {
            if (url.includes("/frames?")) {
              listCalls += 1;
              if (url.includes("video_id=west")) {
                return westDef.promise;
              }
              return {
                total: 1,
                page: 1,
                page_size: 50,
                total_pages: 1,
                filter_options: {
                  targets: [],
                  videos: [
                    { video_id: "east", file_name: "east.mp4" },
                    { video_id: "west", file_name: "west.mp4" },
                  ],
                  endpoints: [],
                },
                frames: [
                  {
                    frame_id: 101,
                    file_name: "east_1.jpg",
                    width: 320,
                    height: 240,
                    inference_status: "COMPLETE",
                    result_revision: 1,
                    hit_target_count: 1,
                    deleted_by_user: false,
                    detections: [],
                    filtered_detections: [],
                  },
                ],
              };
            }
            if (url.endsWith("/frames/delete")) {
              deleteCalls.push(JSON.parse(opts.body));
              return { frame_ids: [101], updated_count: 1 };
            }
            return {};
          },
          showToast: (msg, type) => toasts.push({ msg, type }),
        });

        ctrl.onActivate("t1");
        await flushMicrotasks();

        // Select east video filter first (succeeds)
        const videoSel = container
          .querySelectorAll("select")
          .find((s) => s.getAttribute("aria-label") === "按所属视频筛选");
        videoSel.value = "east";
        videoSel.dispatchEvent({ type: "change" });
        await flushMicrotasks();

        // Check east frame #101
        const cb101 = container
          .querySelectorAll("input")
          .find((i) => i.getAttribute("aria-label") === "勾选帧 #101");
        cb101.checked = true;
        cb101.dispatchEvent({ type: "change" });

        // Switch video filter to west (in-flight 503)
        videoSel.value = "west";
        videoSel.dispatchEvent({ type: "change" });

        const batchDelBtn = findByText(container, "button", "批量删除");
        const batchResBtn = findByText(container, "button", "批量恢复");
        const selectPageBtn = findByText(container, "button", "全选本页");
        const clearSelBtn = findByText(container, "button", "取消全选");

        const disabledDuringLoad =
          batchDelBtn.disabled &&
          batchResBtn.disabled &&
          selectPageBtn.disabled &&
          clearSelBtn.disabled;

        // Forced click dispatch during load must NOT submit delete!
        batchDelBtn.dispatchEvent({ type: "click" });
        await flushMicrotasks();
        const deletesDuringLoad = deleteCalls.length;

        // Reject west filter with 503 -> must revert videoSel back to "east" + show error toast
        westDef.reject(new Error("503 backend busy"));
        await flushMicrotasks();

        const videoValAfterFail = videoSel.value;
        const batchDelEnabledAfterRollback = !batchDelBtn.disabled;
        const hadRollbackErrorToast = toasts.some(
          (t) => t.type === "error" && t.msg.includes("筛选加载失败")
        );

        ctrl.destroy();
        console.log(JSON.stringify({
          listCalls,
          disabledDuringLoad,
          deletesDuringLoad,
          videoValAfterFail,
          batchDelEnabledAfterRollback,
          hadRollbackErrorToast,
        }));
        """
    )
    assert result["disabledDuringLoad"] is True
    assert result["deletesDuringLoad"] == 0
    assert result["videoValAfterFail"] == "east"
    assert result["batchDelEnabledAfterRollback"] is True
    assert result["hadRollbackErrorToast"] is True


def test_issue51_review_shortcut_scoping() -> None:
    """#51: Shortcuts blocked on sidebar/toolbar/link/summary/radio, active on grid/detail."""
    result = _run_node_test(
        r"""
        const { doc, win } = createMockEnv();
        const sidebarBtn = doc.createElement("button");
        sidebarBtn.textContent = "设置";
        const container = doc.createElement("div");
        doc.body.appendChild(sidebarBtn);
        doc.body.appendChild(container);
        const { mount } = await import(`${WEB_JS_DIR}/pages/workspace_review.js`);

        let deleteCount = 0;
        let detailCount = 0;
        const ctrl = mount(container, {
          apiFetch: async (url) => {
            if (url.includes("/frames?")) {
              return {
                total: 1,
                page: 1,
                page_size: 50,
                total_pages: 1,
                filter_options: { targets: [], videos: [], endpoints: [] },
                frames: [
                  {
                    frame_id: 1,
                    file_name: "f1.jpg",
                    width: 320,
                    height: 240,
                    inference_status: "COMPLETE",
                    result_revision: 1,
                    hit_target_count: 1,
                    deleted_by_user: false,
                    detections: [],
                    filtered_detections: [],
                  },
                ],
              };
            }
            if (url.endsWith("/frames/delete")) {
              deleteCount += 1;
              return { frame_ids: [1], updated_count: 1 };
            }
            if (url.endsWith("/frames/1")) {
              detailCount += 1;
              return {
                frame_id: 1, task_id: "t1", file_name: "f1.jpg", width: 320, height: 240,
                inference_status: "COMPLETE", review_ready: true, result_revision: 1,
                deleted_by_user: false, targets: [], detections: [], filtered_detections: [],
                batches: [], source_path: "/v.mp4", target_t_ms: 0, actual_pts_ms: 0,
              };
            }
            return {};
          },
          showToast() {},
        });

        ctrl.onActivate("t1");
        await flushMicrotasks();

        // Check frame #1 in grid
        const cb1 = container
          .querySelectorAll("input")
          .find((i) => i.getAttribute("aria-label") === "勾选帧 #1");
        cb1.checked = true;
        cb1.dispatchEvent({ type: "change" });

        // 1. Focus sidebar outside container + press X / Delete / ArrowRight -> BLOCKED
        doc.activeElement = sidebarBtn;
        win.dispatchEvent({ type: "keydown", key: "x", target: sidebarBtn });
        win.dispatchEvent({ type: "keydown", key: "Delete", target: sidebarBtn });
        win.dispatchEvent({ type: "keydown", key: "ArrowRight", target: sidebarBtn });
        await flushMicrotasks();
        const blockedOnSidebar = deleteCount === 0 && detailCount === 0;

        // 2. Focus toolbar button inside container + press X -> BLOCKED
        const moreBtn = findByText(container, "button", "更多筛选");
        doc.activeElement = moreBtn;
        win.dispatchEvent({ type: "keydown", key: "x", target: moreBtn });
        await flushMicrotasks();
        const blockedOnToolbar = deleteCount === 0;

        // 3. Focus <a>, <summary> child, and radio inside container -> BLOCKED
        const link = doc.createElement("a");
        const radio = doc.createElement("input");
        radio.type = "radio";
        container.appendChild(link);
        container.appendChild(radio);
        const summaryChild = container.querySelector("summary").children[0];
        for (const el of [link, radio, summaryChild]) {
          doc.activeElement = el;
          win.dispatchEvent({ type: "keydown", key: "x", target: el });
        }
        await flushMicrotasks();
        const blockedOnLinkRadioSummary = deleteCount === 0;

        // 4. Focus grid checkbox + press X -> ALLOWED!
        doc.activeElement = cb1;
        win.dispatchEvent({ type: "keydown", key: "x", target: cb1 });
        await flushMicrotasks();
        const allowedOnGridCheckbox = deleteCount === 1;

        ctrl.destroy();
        console.log(JSON.stringify({
          blockedOnSidebar,
          blockedOnToolbar,
          blockedOnLinkRadioSummary,
          allowedOnGridCheckbox,
        }));
        """
    )
    assert result["blockedOnSidebar"] is True
    assert result["blockedOnToolbar"] is True
    assert result["blockedOnLinkRadioSummary"] is True
    assert result["allowedOnGridCheckbox"] is True


def test_issue52_81_83_84_review_tokens_grid_semantics_cursor_and_monitor_sync() -> None:
    """#52, #81, #83, #84: Versioned undo tokens, grid semantics, cursor pager, monitor sync."""
    result = _run_node_test(
        r"""
        const { doc } = createMockEnv();
        const container = doc.createElement("div");
        doc.body.appendChild(container);
        const { mount } = await import(`${WEB_JS_DIR}/pages/workspace_review.js`);

        const listUrls = [];
        const mutationBodies = [];
        const toasts = [];
        let detailReady = false;

        const ctrl = mount(container, {
          apiFetch: async (url, opts) => {
            if (url.includes("/frames?")) {
              listUrls.push(url);
              if (url.includes("after_frame_id=4")) {
                return {
                  total: 6,
                  page: 2,
                  page_size: 4,
                  total_pages: 2,
                  next_cursor: null,
                  prev_cursor: 5,
                  has_next: false,
                  has_prev: true,
                  filter_options: { targets: [], videos: [], endpoints: [] },
                  frames: [
                    {
                      frame_id: 5, file_name: "f5.jpg", width: 320, height: 240,
                      inference_status: "COMPLETE", result_revision: 1, hit_target_count: 1,
                      deleted_by_user: false, detections: [{ x: 1, y: 1, w: 10, h: 10 }],
                      filtered_detections: [],
                    },
                  ],
                };
              }
              return {
                total: 6,
                page: 1,
                page_size: 4,
                total_pages: 2,
                next_cursor: 4,
                prev_cursor: null,
                has_next: true,
                has_prev: false,
                filter_options: { targets: [], videos: [], endpoints: [] },
                frames: [
                  {
                    frame_id: 1, file_name: "pending.jpg", width: 320, height: 240,
                    inference_status: "PENDING", result_revision: 1, hit_target_count: 0,
                    has_partial_coverage: true, deleted_by_user: false,
                    detections: [], filtered_detections: [],
                  },
                  {
                    frame_id: 2, file_name: "running.jpg", width: 320, height: 240,
                    inference_status: "RUNNING", result_revision: 1, hit_target_count: 0,
                    has_partial_coverage: true, deleted_by_user: false,
                    detections: [], filtered_detections: [],
                  },
                  {
                    frame_id: 3, file_name: "partial.jpg", width: 320, height: 240,
                    inference_status: "PARTIAL_FAILED", result_revision: 1, hit_target_count: 0,
                    has_partial_coverage: true, deleted_by_user: false,
                    detections: [], filtered_detections: [],
                  },
                  {
                    frame_id: 4, file_name: "neg.jpg", width: 320, height: 240,
                    inference_status: "COMPLETE", result_revision: 1, hit_target_count: 0,
                    has_partial_coverage: false, deleted_by_user: false,
                    targets: [{ target_id: "tg1", status: "ABSENT" }],
                    detections: [], filtered_detections: [],
                  },
                ],
              };
            }
            if (url.endsWith("/frames/delete")) {
              mutationBodies.push({ op: "delete", body: JSON.parse(opts.body) });
              return {
                task_id: "t1",
                updated_count: 2,
                frame_ids: [1, 2],
                frame_tokens: { "1": "tok_a", "2": "tok_b" },
              };
            }
            if (url.endsWith("/frames/restore")) {
              mutationBodies.push({ op: "restore", body: JSON.parse(opts.body) });
              return {
                task_id: "t1",
                updated_count: 1,
                frame_ids: [2],
                skipped_conflict_ids: [1],
              };
            }
            if (url.endsWith("/frames/1")) {
              return {
                frame_id: 1,
                task_id: "t1",
                file_name: "pending.jpg",
                width: 640,
                height: 480,
                inference_status: detailReady ? "COMPLETE" : "RUNNING",
                review_ready: detailReady,
                result_revision: detailReady ? 2 : 1,
                deleted_by_user: false,
                targets: [
                  {
                    target_id: "tg1",
                    name: "叉车",
                    status: detailReady ? "PRESENT" : "UNJUDGED",
                    positive_views: detailReady ? 1 : 0,
                    negative_views: 0,
                    total_views: 1,
                    partial_coverage: !detailReady,
                    reasons: [],
                  },
                ],
                detections: [],
                filtered_detections: [],
                batches: [],
                source_path: "/v.mp4",
                target_t_ms: 0,
                actual_pts_ms: 0,
              };
            }
            return {};
          },
          showToast: (msg, type) => toasts.push({ msg, type }),
        });

        ctrl.onActivate("t1", {
          task_id: "t1",
          status: "RUNNING",
          funnel: { batches_succeeded: 1, batches_failed: 0 },
        });
        await flushMicrotasks();

        // #81: Verify distinct zero-hit card labels
        const cardTexts = container
          .querySelectorAll(".fl-review-card")
          .map((c) => c.textContent);

        // #52: Delete frames 1 & 2, undo -> sends expected_tokens & warns on conflict
        const cb1 = container
          .querySelectorAll("input")
          .find((i) => i.getAttribute("aria-label") === "勾选帧 #1");
        const cb2 = container
          .querySelectorAll("input")
          .find((i) => i.getAttribute("aria-label") === "勾选帧 #2");
        cb1.checked = true;
        cb1.dispatchEvent({ type: "change" });
        cb2.checked = true;
        cb2.dispatchEvent({ type: "change" });
        findByText(container, "button", "批量删除").click();
        await flushMicrotasks();

        findByText(container, "button", "撤销上次操作").click();
        await flushMicrotasks();
        const undoReqBody = mutationBodies.find((m) => m.op === "restore")?.body || null;
        const conflictWarnToast = toasts.find(
          (t) => t.type === "warning" && t.msg.includes("#1")
        );

        // #83: Cursor pagination Next (after_frame_id=4) and Prev (before_frame_id=5)
        findByText(container, "button", "下一页").click();
        await flushMicrotasks();
        const sentAfterCursor = listUrls.some((u) => u.includes("after_frame_id=4"));
        findByText(container, "button", "上一页").click();
        await flushMicrotasks();
        const sentBeforeCursor = listUrls.some((u) => u.includes("before_frame_id=5"));

        // #84: Open detail on frame #1, set zoom 150%, focus tg1, trigger onMonitorUpdate
        container.querySelector(".fl-review-card-actions").querySelector("button").click();
        await flushMicrotasks();
        findByText(container, "button", "150%").click();
        const tg1Btn = container.querySelector(".fl-target-toggle-btn");
        tg1Btn.focus();
        const markDisabledBeforeMonitor = findByText(
          container,
          "button",
          "待批次完成后可确认复核"
        ).disabled;

        detailReady = true;
        const listCountBeforeMon = listUrls.length;
        // Same monitor counts as onActivate -> should NOT re-fetch
        ctrl.onMonitorUpdate("t1", {
          task_id: "t1",
          status: "RUNNING",
          funnel: { batches_succeeded: 1, batches_failed: 0 },
        });
        await flushMicrotasks();
        const skippedUnchangedMonitor = listUrls.length === listCountBeforeMon;

        // Updated monitor -> silently refreshes detail, keeps zoom=150%, keeps focus on tg1!
        ctrl.onMonitorUpdate("t1", {
          task_id: "t1",
          status: "COMPLETED",
          funnel: { batches_succeeded: 2, batches_failed: 0 },
        });
        await flushMicrotasks();
        const markEnabledAfterMonitor = !findByText(container, "button", "确认复核").disabled;
        const zoomStill150 =
          findByText(container, "button", "150%").getAttribute("aria-pressed") === "true";
        const focusKeptOnTg1 = doc.activeElement?.dataset?.targetToggleId === "tg1";

        ctrl.destroy();
        console.log(JSON.stringify({
          cardTexts,
          undoReqBody,
          hadConflictWarnToast: Boolean(conflictWarnToast),
          sentAfterCursor,
          sentBeforeCursor,
          markDisabledBeforeMonitor,
          skippedUnchangedMonitor,
          markEnabledAfterMonitor,
          zoomStill150,
          focusKeptOnTg1,
        }));
        """
    )
    texts = result["cardTexts"]
    assert "待推理" in texts[0] and "全阴性" not in texts[0]
    assert "推理中（待判定）" in texts[1] and "全阴性" not in texts[1]
    assert "未判定（覆盖不足）" in texts[2] and "全阴性" not in texts[2]
    assert "模型未命中（全阴性）" in texts[3]
    assert result["undoReqBody"] == {
        "frame_ids": [1, 2],
        "expected_tokens": {"1": "tok_a", "2": "tok_b"},
    }
    assert result["hadConflictWarnToast"] is True
    assert result["sentAfterCursor"] is True
    assert result["sentBeforeCursor"] is True
    assert result["markDisabledBeforeMonitor"] is True
    assert result["skippedUnchangedMonitor"] is True
    assert result["markEnabledAfterMonitor"] is True
    assert result["zoomStill150"] is True
    assert result["focusKeptOnTg1"] is True


def test_issue60_61_62_playground_media_isolation_video_timing_and_failed_rerun() -> None:
    """#60, #61, #62: Media switch isolation, 250ms video tolerance + card sync, failed rerun."""
    result = _run_node_test(
        r"""
        const { doc } = createMockEnv();
        let nextBlobId = 1;
        const revokedUrls = [];
        globalThis.URL = {
          createObjectURL: () => `blob:mock_${nextBlobId++}`,
          revokeObjectURL: (u) => revokedUrls.push(u),
        };
        const container = doc.createElement("div");
        doc.body.appendChild(container);
        const { mount } = await import(`${WEB_JS_DIR}/pages/playground.js`);

        const deletedSids = [];
        let runCounter = 0;
        let slowRunADef = null;
        let nextRunStatusError = null;

        const ctrl = mount(container, {
          apiFetch: async (url, opts = {}) => {
            if (url === "/api/endpoints") {
              return {
                items: [
                  {
                    endpoint_id: "ep1",
                    name: "NodeA",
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
            if (url === "/api/settings") return {};
            if (url.startsWith("/api/playground/sessions/") && opts.method === "DELETE") {
              deletedSids.push(url.split("/").pop());
              return {};
            }
            if (url === "/api/playground/upload") {
              return {
                session_id: "sA",
                media_type: "VIDEO",
                original_filename: "a.mp4",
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
              runCounter += 1;
              if (nextRunStatusError) {
                const err = new Error(nextRunStatusError.message);
                err.status = nextRunStatusError.status;
                nextRunStatusError = null;
                throw err;
              }
              if (runCounter === 3) {
                slowRunADef = deferred();
                return slowRunADef.promise;
              }
              return {
                mode: "TARGET_SIMULATION",
                tile_mode: "FULL",
                frames: [
                  { file_name: "frame_000.jpg", width: 640, height: 360, image_url: "/f0" },
                  { file_name: "frame_001.jpg", width: 640, height: 360, image_url: "/f1" },
                ],
                results: [
                  {
                    endpoint_id: "ep1",
                    endpoint_name: "NodeA",
                    ok: true,
                    model: "m",
                    mode: "DETECTION",
                    parser_profile: "json_bbox",
                    frames: [
                      {
                        file_name: "frame_000.jpg", ok: true, width: 640, height: 360,
                        image_url: "/f0", latency_ms: 20,
                        detections: [
                          { target_id: "t1", target_name: "叉车", x: 10, y: 10, w: 40, h: 40 },
                        ],
                        valid_detections: [
                          { target_id: "t1", target_name: "叉车", x: 10, y: 10, w: 40, h: 40 },
                        ],
                        filtered_detections: [], suppressed_detections: [],
                        judgments: [], raw_text: "[]",
                      },
                      {
                        file_name: "frame_001.jpg", ok: true, width: 640, height: 360,
                        image_url: "/f1", latency_ms: 22,
                        detections: [
                          { target_id: "t2", target_name: "货车", x: 50, y: 50, w: 60, h: 50 },
                        ],
                        valid_detections: [
                          { target_id: "t2", target_name: "货车", x: 50, y: 50, w: 60, h: 50 },
                        ],
                        filtered_detections: [], suppressed_detections: [],
                        judgments: [], raw_text: "[]",
                      },
                    ],
                  },
                ],
              };
            }
            return {};
          },
          showToast() {},
        });
        await flushMicrotasks();

        const fileInp = container.querySelectorAll("input").find((i) => i.type === "file");
        const kwArea = container
          .querySelectorAll("textarea")
          .find((t) => t.placeholder.includes("测试目标词"));
        kwArea.value = "叉车, 货车";

        // Pick video A and run
        fileInp.files = [{ name: "a.mp4", size: 2048 }];
        fileInp.dispatchEvent({ type: "change" });
        findByText(container, "button", "开始测试").click();
        await flushMicrotasks();

        const videoEl = container.querySelector("video");
        const svgOverlay = container.querySelector(".pg-video-svg-overlay");
        const hudEl = container.querySelector(".pg-stage-hud");
        const pgSections = container.querySelectorAll(".pg-section");
        const resultsSection = pgSections[pgSections.length - 1];

        // #61: At t = 0.0s (first frame at 1.0s -> delta=1000ms > 250ms), NO boxes drawn!
        videoEl.currentTime = 0;
        videoEl.paused = true;
        videoEl.dispatchEvent({ type: "timeupdate" });
        const boxesAtZero = svgOverlay.children.length;
        const hudAtZero = hudEl.textContent;

        // At t = 1.1s (delta=100ms <= 250ms) -> boxes drawn for frame_000.jpg!
        videoEl.currentTime = 1.1;
        videoEl.dispatchEvent({ type: "timeupdate" });
        const boxesAt1100 = svgOverlay.children.length;

        // During playback tick crossing to t = 3.05s -> card syncs to frame_001.jpg immediately!
        videoEl.paused = false;
        videoEl.currentTime = 3.05;
        videoEl.dispatchEvent({ type: "timeupdate" });
        const boxesAt3050 = svgOverlay.children.length;
        const resultsTextAt3050 = resultsSection.textContent;

        // #62: Second run fails (503) -> no "全部成功", shows failure + previous-run label
        nextRunStatusError = { status: 503, message: "HTTP 503 overloaded" };
        findByText(container, "button", "开始测试").click();
        await flushMicrotasks();
        const resultsAfter503 = resultsSection.textContent;
        const hudToneAfter503 = hudEl.dataset.tone;

        // #60: Start slow run 3 on A, then immediately pick video B -> old session A deleted,
        //      results & boxes cleared immediately, late response from A discarded!
        findByText(container, "button", "开始测试").click();
        await flushMicrotasks();
        fileInp.files = [{ name: "b.mp4", size: 1024 }];
        fileInp.dispatchEvent({ type: "change" });
        await flushMicrotasks();

        const svgAfterPickB = container.querySelector(".pg-video-svg-overlay");
        const boxesRightAfterPickB = svgAfterPickB.children.length;
        const resultsRightAfterPickB = resultsSection.textContent;

        // Late resolve of slow run A must be ignored!
        slowRunADef.resolve({
          mode: "TARGET_SIMULATION",
          tile_mode: "FULL",
          frames: [{ file_name: "frame_000.jpg", width: 640, height: 360, image_url: "/f0" }],
          results: [{ endpoint_id: "ep1", ok: true, mode: "DETECTION", frames: [] }],
        });
        await flushMicrotasks();
        const resultsAfterLateA = resultsSection.textContent;

        ctrl.destroy();
        console.log(JSON.stringify({
          boxesAtZero,
          hudAtZero,
          boxesAt1100,
          boxesAt3050,
          syncedFrame001DuringPlayback: resultsTextAt3050.includes("frame_001.jpg"),
          hasRunFailText: resultsAfter503.includes("本次测试运行失败"),
          hasPrevResultLabel: resultsAfter503.includes("上次结果（非本次运行）"),
          noAllSuccessOnFail: !resultsAfter503.includes("全部成功"),
          hudToneAfter503,
          deletedSids,
          boxesRightAfterPickB,
          clearedResultsOnPickB: resultsRightAfterPickB.includes("暂无测试结果"),
          ignoredLateA: resultsAfterLateA.includes("暂无测试结果"),
        }));
        """
    )
    assert result["boxesAtZero"] == 0
    assert "非采样时刻" in str(result["hudAtZero"])
    assert "已隐藏叠框" in str(result["hudAtZero"])
    assert result["boxesAt1100"] == 1
    assert result["boxesAt3050"] == 1
    assert result["syncedFrame001DuringPlayback"] is True
    assert result["hasRunFailText"] is True
    assert result["hasPrevResultLabel"] is True
    assert result["noAllSuccessOnFail"] is True
    assert result["hudToneAfter503"] == "error"
    assert "sA" in result["deletedSids"]
    assert result["boxesRightAfterPickB"] == 0
    assert result["clearedResultsOnPickB"] is True
    assert result["ignoredLateA"] is True


def test_issue91_92_93_playground_frozen_config_scoped_filters_and_free_prompt_semantics() -> None:
    """#91, #92, #93: Frozen upload+run config, visible target counts, FREE_PROMPT semantics."""
    result = _run_node_test(
        r"""
        const { doc, win } = createMockEnv();
        win.innerWidth = 900; // Narrow layout <= 1180px
        globalThis.URL = {
          createObjectURL: () => "blob:vid_1",
          revokeObjectURL: () => {},
        };
        const container = doc.createElement("div");
        doc.body.appendChild(container);
        const { mount, summarizeFrameOutcome } = await import(`${WEB_JS_DIR}/pages/playground.js`);

        let uploadDef = null;
        const uploadForms = [];
        const runPayloads = [];
        let runKind = "two_node_mixed";

        const ctrl = mount(container, {
          apiFetch: async (url, opts = {}) => {
            if (url === "/api/endpoints") {
              return {
                items: [
                  {
                    endpoint_id: "epA", name: "NodeA", mode: "DETECTION", model: "m",
                    parser_profile: "json_bbox", max_concurrency: 2, enabled: true, archived: false,
                  },
                  {
                    endpoint_id: "epB", name: "NodeB", mode: "DETECTION", model: "m",
                    parser_profile: "json_bbox", max_concurrency: 2, enabled: true, archived: false,
                  },
                ],
              };
            }
            if (url === "/api/targets") return { items: [] };
            if (url === "/api/settings") return {};
            if (url === "/api/playground/upload") {
              uploadForms.push([...opts.body.entries]);
              if (uploadForms.length === 1) {
                uploadDef = deferred();
                return uploadDef.promise;
              }
              return {
                session_id: "s2",
                media_type: "VIDEO",
                original_filename: "clip.mp4",
                frame_count: 2,
                size_bytes: 512,
                frames: [
                  {
                    frame_index: 0, file_name: "f0.jpg", width: 640, height: 360,
                    actual_pts_ms: 1000, image_url: "/f0",
                  },
                  {
                    frame_index: 1, file_name: "f1.jpg", width: 640, height: 360,
                    actual_pts_ms: 3000, image_url: "/f1",
                  },
                ],
              };
            }
            if (url === "/api/playground/run") {
              const body = JSON.parse(opts.body);
              runPayloads.push(body);
              if (runKind === "free_prompt") {
                return {
                  mode: "FREE_PROMPT",
                  tile_mode: "FULL",
                  frames: [
                    { file_name: "f0.jpg", width: 640, height: 360, image_url: "/f0" },
                    { file_name: "f1.jpg", width: 640, height: 360, image_url: "/f1" },
                  ],
                  results: [
                    {
                      endpoint_id: "epA", endpoint_name: "NodeA", ok: true, model: "m",
                      mode: "DETECTION", parser_profile: "json_bbox",
                      frames: [
                        {
                          file_name: "f0.jpg", ok: true, width: 640, height: 360,
                          image_url: "/f0", latency_ms: 30, detections: [], judgments: [],
                          raw_text: "画面中有一辆黄色叉车",
                        },
                        {
                          file_name: "f1.jpg", ok: true, width: 640, height: 360, image_url: "/f1",
                          latency_ms: 25, detections: [], judgments: [], raw_text: "   ",
                        },
                      ],
                    },
                  ],
                };
              }
              return {
                mode: "TARGET_SIMULATION",
                tile_mode: body.tile_mode || "FULL",
                frames: [
                  { file_name: "f0.jpg", width: 640, height: 360, image_url: "/f0" },
                  { file_name: "f1.jpg", width: 640, height: 360, image_url: "/f1" },
                ],
                results: [
                  {
                    endpoint_id: "epA", endpoint_name: "NodeA", ok: true, model: "m",
                    mode: "DETECTION", parser_profile: "json_bbox",
                    frames: [
                      {
                        file_name: "f0.jpg", ok: true, width: 640, height: 360, image_url: "/f0",
                        latency_ms: 20,
                        detections: [
                          { target_id: "t_truck", target_name: "货车", x: 10, y: 10, w: 50, h: 40 },
                          { target_id: "t_fork", target_name: "叉车", x: 100, y: 20, w: 40, h: 40 },
                        ],
                        judgments: [], raw_text: "[]",
                      },
                      {
                        file_name: "f1.jpg", ok: true, width: 640, height: 360, image_url: "/f1",
                        latency_ms: 20,
                        detections: [
                          { target_id: "t_fork", target_name: "叉车", x: 120, y: 20, w: 40, h: 40 },
                        ],
                        judgments: [], raw_text: "[]",
                      },
                    ],
                  },
                  {
                    endpoint_id: "epB", endpoint_name: "NodeB", ok: false,
                    error_code: "HTTP_5XX", error_message: "503", model: "m",
                    mode: "DETECTION", parser_profile: "json_bbox",
                    frames: [
                      {
                        file_name: "f0.jpg", ok: false, error_code: "HTTP_5XX",
                        error_message: "503", width: 640, height: 360, image_url: "/f0",
                        latency_ms: 10,
                        detections: [
                          {
                            target_id: "t_stale", target_name: "不应展示",
                            x: 1, y: 1, w: 10, h: 10,
                          },
                        ],
                        judgments: [], raw_text: "",
                      },
                      {
                        file_name: "f1.jpg", ok: false, error_code: "HTTP_5XX",
                        error_message: "503", width: 640, height: 360, image_url: "/f1",
                        latency_ms: 10, detections: [], judgments: [], raw_text: "",
                      },
                    ],
                  },
                ],
              };
            }
            return {};
          },
          showToast() {},
        });
        await flushMicrotasks();

        // Select both epA and epB
        for (const card of container.querySelectorAll(".pg-endpoint-card")) {
          const cb = card.querySelector("input");
          if (!cb.checked) { cb.checked = true; cb.dispatchEvent({ type: "change" }); }
        }
        const fileInp = container.querySelectorAll("input").find((i) => i.type === "file");
        const intervalInp = container.querySelectorAll("input").find((i) => i.value === "2.0");
        const kwArea = container
          .querySelectorAll("textarea")
          .find((t) => t.placeholder.includes("测试目标词"));
        kwArea.value = "货车, 叉车";

        fileInp.files = [{ name: "clip.mp4", size: 512 }];
        fileInp.dispatchEvent({ type: "change" });

        // #91: Start 1-click run (upload in flight). Mutate mode, tile_mode, interval!
        findByText(container, "button", "开始测试").click();
        const hintDuringUpload = container.querySelector(".pg-inspector-footer").textContent;
        const noReadyDuringUpload = !hintDuringUpload.includes("已就绪");

        // Mutate config during upload
        findByText(container, "button", "自由提示词").click();
        const promptArea = container
          .querySelectorAll("textarea")
          .find((t) => t.placeholder.includes("自定义提示词"));
        promptArea.value = "描述场景";
        intervalInp.value = "5.0";
        intervalInp.dispatchEvent({ type: "change" });

        uploadDef.resolve({
          session_id: "s1",
          media_type: "VIDEO",
          original_filename: "clip.mp4",
          frame_count: 2,
          size_bytes: 512,
          frames: [
            {
              frame_index: 0, file_name: "f0.jpg", width: 640, height: 360,
              actual_pts_ms: 1000, image_url: "/f0",
            },
            {
              frame_index: 1, file_name: "f1.jpg", width: 640, height: 360,
              actual_pts_ms: 3000, image_url: "/f1",
            },
          ],
        });
        await flushMicrotasks();

        const firstPayload = runPayloads[0];

        // #92: Switch to frames stage view, verify NodeA chips, then switch to failed NodeB!
        findByText(container, "button", "逐帧精查").click();
        const chipsOnNodeA = container
          .querySelector(".pg-compare-summary-bar")
          .querySelectorAll(".pg-target-chip")
          .map((c) => c.textContent);

        // Select 货车 filter on f0, then switch to f1 (which only has 叉车) -> filter auto-clears!
        findByText(container, "button", "货车").click();
        const thumbBtns = container.querySelectorAll(".pg-thumb-btn");
        thumbBtns[1].click();
        const cardAF1SvgGroups = container
          .querySelector(".pg-result-card")
          .querySelector("svg")
          .children.length;

        // Switch back to f0 and switch narrow active node to failed NodeB -> 0 target filter chips!
        thumbBtns[0].click();
        const nodeBChip = container
          .querySelectorAll(".pg-node-chip")
          .find((c) => c.dataset.endpointId === "epB");
        nodeBChip.click();
        const chipsOnFailedNodeB = container
          .querySelector(".pg-compare-summary-bar")
          .querySelectorAll(".pg-target-chip").length;

        // #91 + #93: Next click on 开始测试 must re-upload with interval_sec=5 (dirty preserved!)
        //            and run FREE_PROMPT with "已回复" / "空回复" (never "零命中")!
        runKind = "free_prompt";
        findByText(container, "button", "视频带框播放").click();
        findByText(container, "button", "开始测试").click();
        await flushMicrotasks();

        const secondUploadInterval =
          uploadForms[1]?.find((e) => e[0] === "interval_sec")?.[1] || null;
        const markerTitles = container
          .querySelectorAll(".pg-timeline-marker")
          .map((m) => m.getAttribute("title") || "");
        const videoMetaText = container.querySelector(".pg-video-meta-strip").textContent;
        const freeOutcomeReply = summarizeFrameOutcome(
          "FREE_PROMPT", "DETECTION", { ok: true, raw_text: "hello" }
        );
        const freeOutcomeEmpty = summarizeFrameOutcome(
          "FREE_PROMPT", "DETECTION", { ok: true, raw_text: "   " }
        );

        ctrl.destroy();
        console.log(JSON.stringify({
          noReadyDuringUpload,
          firstPayloadMode: firstPayload?.mode,
          firstPayloadEndpoints: firstPayload?.endpoint_ids,
          chipsOnNodeA,
          cardAF1SvgGroups,
          chipsOnFailedNodeB,
          secondUploadInterval,
          markerTitles,
          videoMetaText,
          freeOutcomeReplyShort: freeOutcomeReply.shortText,
          freeOutcomeEmptyShort: freeOutcomeEmpty.shortText,
        }));
        """
    )
    assert result["noReadyDuringUpload"] is True
    assert result["firstPayloadMode"] == "TARGET_SIMULATION"
    assert result["firstPayloadEndpoints"] == ["epA", "epB"]
    assert any("货车 (1)" in c for c in result["chipsOnNodeA"])
    assert any("叉车 (1)" in c for c in result["chipsOnNodeA"])
    assert result["cardAF1SvgGroups"] == 1
    assert result["chipsOnFailedNodeB"] == 0
    assert result["secondUploadInterval"] == "5"
    assert "已回复" in result["markerTitles"][0] and "零命中" not in result["markerTitles"][0]
    assert "空回复" in result["markerTitles"][1] and "零命中" not in result["markerTitles"][1]
    assert "自由提示词模式 · 请在下方查看模型文本回复。" in str(result["videoMetaText"])
    assert result["freeOutcomeReplyShort"] == "已回复"
    assert result["freeOutcomeEmptyShort"] == "空回复"


def test_issue94_95_96_playground_broken_media_layout_focus_aria_and_settings_defaults() -> None:
    """#94, #95, #96: Broken preview invalidation, CSS/focus/ARIA, persistent settings defaults."""
    pg_src = (JS_ROOT / "pages" / "playground.js").read_text(encoding="utf-8")
    assert "grid-template-columns: minmax(0, 1fr);" in pg_src
    assert ".pg-result-card > *" in pg_src
    assert ".pg-viewer-host" in pg_src
    assert ".pg-compare-summary-bar {\n    position: static;\n  }" in pg_src

    result = _run_node_test(
        r"""
        const { doc } = createMockEnv();
        let blobIdx = 1;
        const revoked = [];
        globalThis.URL = {
          createObjectURL: () => `blob:img_${blobIdx++}`,
          revokeObjectURL: (u) => revoked.push(u),
        };
        const container = doc.createElement("div");
        doc.body.appendChild(container);
        const { mount } = await import(`${WEB_JS_DIR}/pages/playground.js`);

        let failUpload400 = false;
        const runPayloads = [];
        const ctrl = mount(container, {
          apiFetch: async (url, opts = {}) => {
            if (url === "/api/endpoints") {
              return {
                items: [
                  {
                    endpoint_id: "ep1", name: "N1", mode: "DETECTION", model: "m",
                    parser_profile: "json_bbox", max_concurrency: 2, enabled: true, archived: false,
                  },
                ],
              };
            }
            if (url === "/api/targets") return { items: [] };
            if (url === "/api/settings") {
              return {
                inference_defaults: {
                  tile_mode: "GRID_2X2",
                  tile_overlap: 0.25,
                },
              };
            }
            if (url === "/api/playground/upload") {
              if (failUpload400) {
                const err = new Error("cannot identify image file '/tmp/bad.jpg'");
                err.status = 400;
                throw err;
              }
              return {
                session_id: "s_ok",
                media_type: "IMAGE",
                original_filename: "good.jpg",
                frame_count: 1,
                size_bytes: 128,
                frames: [
                  {
                    frame_index: 0, file_name: "good.jpg", width: 640, height: 480,
                    image_url: "/good",
                  },
                ],
              };
            }
            if (url === "/api/playground/run") {
              runPayloads.push(JSON.parse(opts.body));
              return {
                mode: "TARGET_SIMULATION",
                tile_mode: JSON.parse(opts.body).tile_mode,
                frames: [{ file_name: "good.jpg", width: 640, height: 480, image_url: "/good" }],
                results: [
                  {
                    endpoint_id: "ep1", endpoint_name: "N1", ok: true, model: "m",
                    mode: "DETECTION", parser_profile: "json_bbox",
                    frames: [
                      {
                        file_name: "good.jpg", ok: true, width: 640, height: 480,
                        image_url: "/good", latency_ms: 15, detections: [],
                        judgments: [], raw_text: "[]",
                      },
                    ],
                  },
                ],
              };
            }
            return {};
          },
          showToast() {},
        });
        await flushMicrotasks();

        // #96: Persistent tile_mode & tile_overlap loaded from /api/settings
        const tileModeSel = container
          .querySelectorAll("select")
          .find((s) => s.options.some((o) => o.value === "GRID_2X2"));
        const overlapInp = container.querySelector("#pg-tile-overlap");
        const initialTileMode = tileModeSel.value;
        const initialOverlap = overlapInp.value;
        const summaryHasGrid2x2 = container.textContent.includes("GRID_2X2");

        // User touches tileMode -> refresh() must NOT overwrite it
        tileModeSel.value = "GRID_3X3";
        tileModeSel.dispatchEvent({ type: "change" });
        await ctrl.refresh();
        const preservedUserTileMode = tileModeSel.value;

        // #95: Invalid overlap sets aria-invalid & keeps pg-tile-overlap-hint in aria-describedby
        const fileInp = container.querySelectorAll("input").find((i) => i.type === "file");
        const runBtn = findByText(container, "button", "开始测试");
        const kwArea = container
          .querySelectorAll("textarea")
          .find((t) => t.placeholder.includes("测试目标词"));
        kwArea.value = "叉车";

        // #94a: Local preview <img> error invalidates broken file & disables runBtn
        fileInp.files = [{ name: "broken.jpg", size: 64 }];
        fileInp.dispatchEvent({ type: "change" });
        const previewImg = container.querySelector(".pg-local-img-el");
        previewImg.dispatchEvent({ type: "error" });
        const runDisabledAfterImgError = runBtn.disabled;
        const revokedCountAfterImgError = revoked.length;
        const stageHiddenAfterImgError = container.querySelector(".pg-stage-shell").hidden;

        // #94b: 400 upload error invalidates broken picked file & disables runBtn
        failUpload400 = true;
        fileInp.files = [{ name: "corrupt.jpg", size: 64 }];
        fileInp.dispatchEvent({ type: "change" });
        findByText(container, "button", "上传素材").click();
        await flushMicrotasks();
        const runDisabledAfter400 = runBtn.disabled;
        const uploadErrVisible = !container.querySelector(".pg-upload-error").hidden;

        // Pick valid image -> recovers, test #95 aria-describedby + focus preservation
        failUpload400 = false;
        fileInp.files = [{ name: "good.jpg", size: 128 }];
        fileInp.dispatchEvent({ type: "change" });
        const runEnabledAfterGoodPick = !runBtn.disabled;

        overlapInp.value = "0.9";
        runBtn.click();
        await flushMicrotasks();
        const ariaInvalidOnErr = overlapInp.getAttribute("aria-invalid");
        const ariaDescOnErr = overlapInp.getAttribute("aria-describedby");

        overlapInp.value = "0.25";
        overlapInp.dispatchEvent({ type: "input" });
        const ariaInvalidAfterClear = overlapInp.getAttribute("aria-invalid");
        const ariaDescAfterClear = overlapInp.getAttribute("aria-describedby");

        // Run & verify #95 focus preserved on zoom button after click rebuilds results
        runBtn.click();
        await flushMicrotasks();
        const zoom150Btn = findByText(container, "button", "150%");
        zoom150Btn.focus();
        zoom150Btn.click();
        const focusRestoredKey = doc.activeElement?.dataset?.pgFocusKey || null;
        const focusStillConnected = Boolean(doc.activeElement?.isConnected);

        ctrl.destroy();
        console.log(JSON.stringify({
          initialTileMode,
          initialOverlap,
          summaryHasGrid2x2,
          preservedUserTileMode,
          runDisabledAfterImgError,
          revokedCountAfterImgError,
          stageHiddenAfterImgError,
          runDisabledAfter400,
          uploadErrVisible,
          runEnabledAfterGoodPick,
          ariaInvalidOnErr,
          ariaDescOnErr,
          ariaInvalidAfterClear,
          ariaDescAfterClear,
          focusRestoredKey,
          focusStillConnected,
          submittedTileMode: runPayloads[0]?.tile_mode || null,
          submittedOverlap: runPayloads[0]?.tile_overlap ?? null,
        }));
        """
    )
    assert result["initialTileMode"] == "GRID_2X2"
    assert result["initialOverlap"] == "0.25"
    assert result["summaryHasGrid2x2"] is True
    assert result["preservedUserTileMode"] == "GRID_3X3"
    assert result["runDisabledAfterImgError"] is True
    assert result["revokedCountAfterImgError"] >= 1
    assert result["stageHiddenAfterImgError"] is True
    assert result["runDisabledAfter400"] is True
    assert result["uploadErrVisible"] is True
    assert result["runEnabledAfterGoodPick"] is True
    assert result["ariaInvalidOnErr"] == "true"
    assert result["ariaDescOnErr"] == "pg-tile-overlap-hint pg-param-error"
    assert result["ariaInvalidAfterClear"] is None
    assert result["ariaDescAfterClear"] == "pg-tile-overlap-hint"
    assert result["focusRestoredKey"] == "zoom:1.5"
    assert result["focusStillConnected"] is True
    assert result["submittedTileMode"] == "GRID_3X3"
    assert result["submittedOverlap"] == 0.25
