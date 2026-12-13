import {
  apiFetch as defaultApiFetch,
  subscribeEvents as defaultSubscribeEvents,
} from "../api.js";
import * as bboxViewer from "../components/bbox_viewer.js";
import {
  confirmDialog as defaultConfirmDialog,
  showToast as defaultShowToast,
} from "../components/toast.js";
import { mount as mountExport } from "./workspace_export.js";
import { mount as mountReview } from "./workspace_review.js";

const { formatPtsMs, renderBboxViewer } = bboxViewer;

const INFERENCE_STATUS_LABELS = {
  PENDING: "待推理",
  RUNNING: "推理中",
  COMPLETE: "已完成",
  PARTIAL_FAILED: "部分失败",
  FAILED: "推理失败",
  MISSING_FILE: "文件缺失",
};

function formatInferenceStatus(status) {
  if (typeof bboxViewer.formatInferenceStatusLabel === "function") {
    return bboxViewer.formatInferenceStatusLabel(status);
  }
  const key = String(status || "").toUpperCase();
  return INFERENCE_STATUS_LABELS[key] || (key ? `状态未知 (${key})` : "状态未知");
}

function formatTargetPrimary(status) {
  if (typeof bboxViewer.formatTargetPrimaryLabel === "function") {
    return bboxViewer.formatTargetPrimaryLabel(status);
  }
  if (status === "PRESENT") {
    return "命中";
  }
  if (status === "ABSENT") {
    return "未命中";
  }
  return "未判定";
}

function formatTargetRawValue(status) {
  if (status === "PRESENT") {
    return "1";
  }
  if (status === "ABSENT") {
    return "0";
  }
  return "空";
}

function formatPreviewFrameSummary(frame) {
  if (typeof bboxViewer.formatFrameHitSummary === "function") {
    return bboxViewer.formatFrameHitSummary(frame);
  }
  const hits = Number(frame?.hit_target_count || 0);
  const status = String(frame?.inference_status || "").toUpperCase();
  if (hits > 0) {
    return `命中 ${hits} 类`;
  }
  if (status === "PENDING") {
    return "待推理";
  }
  if (status === "RUNNING") {
    return "推理中";
  }
  if (status === "PARTIAL_FAILED" || status === "FAILED" || frame?.has_partial_coverage) {
    return "未判定";
  }
  return "模型未命中";
}

const ACTIVE_STATUSES = new Set(["PREPROCESSING", "RUNNING"]);
const QUIESCENT_STATUSES = new Set(["PAUSED", "COMPLETED", "COMPLETED_WITH_FAILURES"]);
const TERMINAL_STATUSES = new Set([
  "COMPLETED",
  "COMPLETED_WITH_FAILURES",
  "CANCELLED",
  "FAILED",
]);

const TASK_STATUS_META = {
  QUEUED: ["待启动", "default"],
  PREPROCESSING: ["预处理中", "info"],
  RUNNING: ["推理中", "info"],
  PAUSED: ["已暂停", "warn"],
  COMPLETED: ["已完成", "ok"],
  COMPLETED_WITH_FAILURES: ["完成（含失败）", "warn"],
  CANCELLED: ["已取消", "default"],
  FAILED: ["已失败", "danger"],
};

const EP_STATUS_META = {
  HEALTHY: ["健康", "ok"],
  COOLDOWN: ["冷却中", "danger"],
  HALF_OPEN: ["半开探测", "warn"],
  CONFIG_MISMATCH: ["配置漂移/停用", "danger"],
};

const VIDEO_STATUS_META = {
  PENDING: ["等待中", "default"],
  PROBING: ["探测中", "info"],
  EXTRACTING: ["抽帧中", "info"],
  DONE: ["已完成", "ok"],
  DUPLICATE_VIDEO: ["重复视频跳过", "warn"],
  PROBE_FAILED: ["探测失败", "danger"],
  SOURCE_CHANGED: ["源视频已变更", "danger"],
  ERROR: ["抽帧错误", "danger"],
};

function makeBadge(text, tone = "default") {
  const span = document.createElement("span");
  span.className = "fl-status-badge";
  if (tone !== "default") {
    span.dataset.tone = tone;
  }
  span.textContent = String(text);
  return span;
}

function makeStatCard(labelText) {
  const card = document.createElement("div");
  card.className = "fl-stat-card";
  const header = document.createElement("div");
  header.className = "fl-stat-card-kpi";
  const body = document.createElement("div");
  body.className = "fl-kpi-body";
  const label = document.createElement("span");
  label.className = "fl-stat-label";
  label.textContent = labelText;
  const value = document.createElement("span");
  value.className = "fl-stat-value";
  value.textContent = "—";
  const sub = document.createElement("span");
  sub.className = "fl-stat-sub";
  sub.textContent = "";
  body.appendChild(label);
  body.appendChild(value);
  body.appendChild(sub);
  header.appendChild(body);
  card.appendChild(header);
  return { card, value, sub };
}

function formatDurationMs(ms) {
  if (ms === null || ms === undefined) {
    return "—";
  }
  return `${(Number(ms) / 1000).toFixed(1)} s`;
}

export function mount(container, ctx = {}) {
  const apiFetch = ctx.apiFetch ?? defaultApiFetch;
  const subscribeEvents = ctx.subscribeEvents ?? defaultSubscribeEvents;
  const showToast = ctx.showToast ?? ctx.toast?.showToast ?? defaultShowToast;
  const confirmDialog = ctx.confirmDialog ?? ctx.toast?.confirmDialog ?? defaultConfirmDialog;

  let destroyed = false;
  let streamPaused = false;
  let tasksList = [];
  let selectedTaskId = null;
  let currentMonitor = null;
  let activeTab = "monitor";
  let selectedFrameId = null;
  let currentFrameDetail = null;
  let lastFrameSyncKey = "";
  let lastReviewMonitorSyncKey = "";

  let tasksSeq = 0;
  let monitorSeq = 0;
  let framesSeq = 0;
  let detailSeq = 0;

  let lastBannersKey = null;
  let lastRerunOptionsKey = null;

  let previewPage = 1;
  const previewPageSize = 50;
  let requestedPreviewPage = 1;
  let previewTotal = 0;
  let previewTotalPages = 0;

  let closeSse = null;
  let fallbackPollTimer = null;
  let pollGen = 0;
  let pollInFlight = false;
  let appendDrawerOpen = false;
  let appendDrawerTaskId = null;
  let appendDrawerSeq = 0;
  let appendCandidates = [];
  const appendSelectedIds = new Set();
  const busyActionTaskIds = new Set();
  let reviewDetailActive = false;

  const customTabs = new Map();

  container.replaceChildren();
  const root = document.createElement("div");
  root.className = "fl-stack";
  container.appendChild(root);

  // --- Card 1: Top Control & Alert Header ---
  const headerCard = document.createElement("section");
  headerCard.className = "panel";
  root.appendChild(headerCard);

  const toolbar = document.createElement("div");
  toolbar.className = "workspace-toolbar";
  toolbar.style.marginBottom = "0";

  const titleGroup = document.createElement("div");
  titleGroup.className = "fl-action-row";
  const heading = document.createElement("h2");
  heading.textContent = "任务监控与工作区";
  const taskStatusBadge = makeBadge("未选择", "default");
  const streamBadge = makeBadge("未连接", "default");
  titleGroup.appendChild(heading);
  titleGroup.appendChild(taskStatusBadge);
  titleGroup.appendChild(streamBadge);
  toolbar.appendChild(titleGroup);

  const controls = document.createElement("div");
  controls.className = "workspace-controls";

  const selectLabel = document.createElement("label");
  selectLabel.className = "inline-field";
  const selectSpan = document.createElement("span");
  selectSpan.textContent = "当前任务";
  const taskSelect = document.createElement("select");
  taskSelect.id = "ws-task-select";
  selectLabel.appendChild(selectSpan);
  selectLabel.appendChild(taskSelect);

  const refreshBtn = document.createElement("button");
  refreshBtn.type = "button";
  refreshBtn.textContent = "刷新";
  const startBtn = document.createElement("button");
  startBtn.type = "button";
  startBtn.textContent = "启动";
  startBtn.disabled = true;
  const pauseBtn = document.createElement("button");
  pauseBtn.type = "button";
  pauseBtn.textContent = "暂停";
  pauseBtn.disabled = true;
  const resumeBtn = document.createElement("button");
  resumeBtn.type = "button";
  resumeBtn.textContent = "继续";
  resumeBtn.disabled = true;
  const cancelBtn = document.createElement("button");
  cancelBtn.type = "button";
  cancelBtn.textContent = "取消";
  cancelBtn.disabled = true;

  controls.appendChild(selectLabel);
  controls.appendChild(refreshBtn);
  controls.appendChild(startBtn);
  controls.appendChild(pauseBtn);
  controls.appendChild(resumeBtn);
  controls.appendChild(cancelBtn);
  toolbar.appendChild(controls);
  headerCard.appendChild(toolbar);

  const bannersHost = document.createElement("div");
  bannersHost.className = "alerts";
  headerCard.appendChild(bannersHost);

  // Steady-state mutations bar
  const steadyBar = document.createElement("div");
  steadyBar.className = "fl-steady-bar";

  const steadyLabel = document.createElement("span");
  steadyLabel.className = "muted-note";
  steadyLabel.textContent = "停稳态变更：";
  steadyBar.appendChild(steadyLabel);

  const retryFailedBtn = document.createElement("button");
  retryFailedBtn.type = "button";
  retryFailedBtn.textContent = "仅重试失败批次";
  retryFailedBtn.disabled = true;
  steadyBar.appendChild(retryFailedBtn);

  const rerunSelect = document.createElement("select");
  rerunSelect.setAttribute("aria-label", "选择要重跑的模型节点");
  const rerunBtn = document.createElement("button");
  rerunBtn.type = "button";
  rerunBtn.textContent = "按节点重跑";
  rerunBtn.disabled = true;
  steadyBar.appendChild(rerunSelect);
  steadyBar.appendChild(rerunBtn);

  const appendToggleBtn = document.createElement("button");
  appendToggleBtn.type = "button";
  appendToggleBtn.textContent = "追加目标";
  appendToggleBtn.disabled = true;
  steadyBar.appendChild(appendToggleBtn);

  const steadyHint = document.createElement("span");
  steadyHint.className = "muted-note";
  steadyBar.appendChild(steadyHint);

  headerCard.appendChild(steadyBar);

  // Inline Append Targets Drawer
  const appendDrawer = document.createElement("div");
  appendDrawer.className = "fl-append-drawer";
  appendDrawer.hidden = true;
  headerCard.appendChild(appendDrawer);

  // --- Card 2: Workspace Tabs (Monitor / Frame Preview + Wave 2 Extension Hooks) ---
  const mainCard = document.createElement("section");
  mainCard.className = "panel";
  root.appendChild(mainCard);

  const tabStrip = document.createElement("div");
  tabStrip.className = "fl-tab-strip";
  tabStrip.setAttribute("role", "tablist");
  tabStrip.setAttribute("aria-label", "任务工作区分区");
  mainCard.appendChild(tabStrip);

  const tabIdPrefix = `ws-${Math.random().toString(36).slice(2, 7)}`;

  const monitorTabBtn = document.createElement("button");
  monitorTabBtn.type = "button";
  monitorTabBtn.id = `${tabIdPrefix}-tab-monitor`;
  monitorTabBtn.className = "fl-tab-btn";
  monitorTabBtn.dataset.workspaceTab = "monitor";
  monitorTabBtn.setAttribute("role", "tab");
  monitorTabBtn.setAttribute("aria-selected", "true");
  monitorTabBtn.setAttribute("aria-controls", `${tabIdPrefix}-panel-monitor`);
  monitorTabBtn.tabIndex = 0;
  monitorTabBtn.textContent = "进度与节点监控";

  const previewTabBtn = document.createElement("button");
  previewTabBtn.type = "button";
  previewTabBtn.id = `${tabIdPrefix}-tab-preview`;
  previewTabBtn.className = "fl-tab-btn";
  previewTabBtn.dataset.workspaceTab = "preview";
  previewTabBtn.setAttribute("role", "tab");
  previewTabBtn.setAttribute("aria-selected", "false");
  previewTabBtn.setAttribute("aria-controls", `${tabIdPrefix}-panel-preview`);
  previewTabBtn.tabIndex = -1;
  previewTabBtn.textContent = "保留帧带框预览";

  tabStrip.appendChild(monitorTabBtn);
  tabStrip.appendChild(previewTabBtn);

  const tabBodiesHost = document.createElement("div");
  mainCard.appendChild(tabBodiesHost);

  // Tab Panel 1: Monitor
  const monitorPane = document.createElement("div");
  monitorPane.id = `${tabIdPrefix}-panel-monitor`;
  monitorPane.className = "fl-stack";
  monitorPane.dataset.workspacePane = "monitor";
  monitorPane.setAttribute("role", "tabpanel");
  monitorPane.setAttribute("aria-labelledby", monitorTabBtn.id);
  monitorPane.tabIndex = 0;
  tabBodiesHost.appendChild(monitorPane);

  const funnelGrid = document.createElement("div");
  funnelGrid.className = "fl-funnel-grid";
  const statusCard = makeStatCard("任务状态 / 方案版本");
  const videoCard = makeStatCard("视频预处理进度");
  const frameCard = makeStatCard("抽帧过滤漏斗");
  const batchCard = makeStatCard("活跃批次进度");
  const progressTrack = document.createElement("div");
  progressTrack.className = "fl-progress-track";
  const progressFill = document.createElement("div");
  progressFill.className = "fl-progress-fill";
  progressFill.style.width = "0%";
  progressTrack.appendChild(progressFill);
  batchCard.card.appendChild(progressTrack);
  const inlineRetryFailedBtn = document.createElement("button");
  inlineRetryFailedBtn.type = "button";
  inlineRetryFailedBtn.className = "btn-primary";
  inlineRetryFailedBtn.style.marginTop = "0.45rem";
  inlineRetryFailedBtn.style.justifySelf = "start";
  inlineRetryFailedBtn.hidden = true;
  inlineRetryFailedBtn.textContent = "重试失败批次";
  inlineRetryFailedBtn.addEventListener("click", () => runTaskAction("retry-failed"));
  batchCard.card.appendChild(inlineRetryFailedBtn);
  funnelGrid.appendChild(statusCard.card);
  funnelGrid.appendChild(videoCard.card);
  funnelGrid.appendChild(frameCard.card);
  funnelGrid.appendChild(batchCard.card);
  monitorPane.appendChild(funnelGrid);

  const epSection = document.createElement("div");
  const epSectionTitle = document.createElement("h3");
  epSectionTitle.textContent = "模型节点实时状态（速率 / 在途并发 / 冷却 / 配置漂移）";
  epSectionTitle.style.marginBottom = "0.65rem";
  epSection.appendChild(epSectionTitle);
  const epMonitorGrid = document.createElement("div");
  epMonitorGrid.className = "fl-endpoint-monitor-grid";
  epSection.appendChild(epMonitorGrid);
  monitorPane.appendChild(epSection);

  const videoSection = document.createElement("div");
  const videoSectionTitle = document.createElement("h3");
  videoSectionTitle.textContent = "任务视频处理清单";
  videoSectionTitle.style.marginBottom = "0.5rem";
  videoSection.appendChild(videoSectionTitle);
  const videoTableWrap = document.createElement("div");
  videoTableWrap.className = "fl-table-scroll";
  const videoTable = document.createElement("table");
  videoTable.className = "data-table";
  const videoThead = document.createElement("thead");
  const vHeadRow = document.createElement("tr");
  for (const col of ["序号", "源视频路径", "状态", "时长 / 分辨率", "失败帧", "说明"]) {
    const th = document.createElement("th");
    th.textContent = col;
    if (col !== "源视频路径") {
      th.style.whiteSpace = "nowrap";
    }
    vHeadRow.appendChild(th);
  }
  videoThead.appendChild(vHeadRow);
  videoTable.appendChild(videoThead);
  const videoTbody = document.createElement("tbody");
  videoTable.appendChild(videoTbody);
  videoTableWrap.appendChild(videoTable);
  videoSection.appendChild(videoTableWrap);
  monitorPane.appendChild(videoSection);

  // Tab Panel 2: Frame Preview (reusing bbox_viewer.js)
  const previewPane = document.createElement("div");
  previewPane.id = `${tabIdPrefix}-panel-preview`;
  previewPane.dataset.workspacePane = "preview";
  previewPane.setAttribute("role", "tabpanel");
  previewPane.setAttribute("aria-labelledby", previewTabBtn.id);
  previewPane.tabIndex = 0;
  previewPane.hidden = true;
  tabBodiesHost.appendChild(previewPane);

  const previewGrid = document.createElement("div");
  previewGrid.className = "workspace-grid";
  previewGrid.style.marginTop = "0";
  previewGrid.style.paddingTop = "0";
  previewGrid.style.borderTop = "none";

  const frameSidebar = document.createElement("aside");
  frameSidebar.className = "frame-sidebar";
  const frameSideBar = document.createElement("div");
  frameSideBar.className = "section-bar";
  const frameSideTitle = document.createElement("h3");
  frameSideTitle.textContent = "保留帧";
  const frameCountEl = document.createElement("span");
  frameCountEl.className = "muted-note";
  frameCountEl.textContent = "0 帧";
  frameSideBar.appendChild(frameSideTitle);
  frameSideBar.appendChild(frameCountEl);
  frameSidebar.appendChild(frameSideBar);

  const frameListEl = document.createElement("ul");
  frameListEl.className = "frame-list";
  frameSidebar.appendChild(frameListEl);

  const previewPager = document.createElement("div");
  previewPager.className = "section-bar";
  previewPager.style.marginTop = "0.55rem";
  previewPager.style.marginBottom = "0";
  previewPager.hidden = true;

  const previewPrevBtn = document.createElement("button");
  previewPrevBtn.type = "button";
  previewPrevBtn.textContent = "上一页";
  previewPrevBtn.style.padding = "0.28rem 0.55rem";
  previewPrevBtn.style.fontSize = "0.82rem";

  const previewPageInfo = document.createElement("span");
  previewPageInfo.className = "muted-note";
  previewPageInfo.style.fontSize = "0.8rem";

  const previewNextBtn = document.createElement("button");
  previewNextBtn.type = "button";
  previewNextBtn.textContent = "下一页";
  previewNextBtn.style.padding = "0.28rem 0.55rem";
  previewNextBtn.style.fontSize = "0.82rem";

  previewPager.appendChild(previewPrevBtn);
  previewPager.appendChild(previewPageInfo);
  previewPager.appendChild(previewNextBtn);
  frameSidebar.appendChild(previewPager);

  const frameDetailPane = document.createElement("div");
  frameDetailPane.className = "frame-preview-pane";
  const detailBar = document.createElement("div");
  detailBar.className = "section-bar";
  const frameTitleEl = document.createElement("h3");
  frameTitleEl.textContent = "未选择帧";
  const showFilteredLabel = document.createElement("label");
  showFilteredLabel.className = "checkbox-label";
  const showFilteredCheckbox = document.createElement("input");
  showFilteredCheckbox.type = "checkbox";
  const showFilteredSpan = document.createElement("span");
  showFilteredSpan.textContent = "显示被护栏过滤框";
  showFilteredLabel.appendChild(showFilteredCheckbox);
  showFilteredLabel.appendChild(showFilteredSpan);
  detailBar.appendChild(frameTitleEl);
  detailBar.appendChild(showFilteredLabel);
  frameDetailPane.appendChild(detailBar);

  const frameMetaEl = document.createElement("p");
  frameMetaEl.className = "muted-note frame-meta-line";
  frameDetailPane.appendChild(frameMetaEl);

  const bboxHost = document.createElement("div");
  frameDetailPane.appendChild(bboxHost);

  const targetWrap = document.createElement("div");
  targetWrap.className = "target-table-wrap";
  const targetWrapTitle = document.createElement("h3");
  targetWrapTitle.textContent = "逐目标三态结论（1 / 0 / 空）";
  targetWrap.appendChild(targetWrapTitle);
  const targetTable = document.createElement("table");
  targetTable.className = "data-table";
  const targetThead = document.createElement("thead");
  const tHeadRow = document.createElement("tr");
  for (const col of ["目标名称", "分组", "帧级标签", "视图覆盖", "说明 / 原因"]) {
    const th = document.createElement("th");
    th.textContent = col;
    tHeadRow.appendChild(th);
  }
  targetThead.appendChild(tHeadRow);
  targetTable.appendChild(targetThead);
  const targetTbody = document.createElement("tbody");
  targetTable.appendChild(targetTbody);
  targetWrap.appendChild(targetTable);
  frameDetailPane.appendChild(targetWrap);

  previewGrid.appendChild(frameSidebar);
  previewGrid.appendChild(frameDetailPane);
  previewPane.appendChild(previewGrid);

  function setStreamState(text, tone) {
    streamBadge.textContent = text;
    if (tone === "default") {
      delete streamBadge.dataset.tone;
    } else {
      streamBadge.dataset.tone = tone;
    }
  }

  function stopFallbackPolling() {
    pollGen += 1;
    pollInFlight = false;
    if (fallbackPollTimer !== null) {
      window.clearInterval(fallbackPollTimer);
      fallbackPollTimer = null;
    }
  }

  function stopStream() {
    if (closeSse) {
      closeSse();
      closeSse = null;
    }
    stopFallbackPolling();
  }

  function startFallbackPolling(taskId) {
    if (fallbackPollTimer !== null || destroyed || streamPaused) {
      return;
    }
    const seq = monitorSeq;
    const gen = ++pollGen;
    pollInFlight = false;
    setStreamState("轮询回退中", "warn");
    fallbackPollTimer = window.setInterval(async () => {
      if (
        destroyed ||
        streamPaused ||
        selectedTaskId !== taskId ||
        seq !== monitorSeq ||
        gen !== pollGen
      ) {
        stopFallbackPolling();
        return;
      }
      if (pollInFlight) {
        return;
      }
      pollInFlight = true;
      try {
        const payload = await apiFetch(`/api/tasks/${encodeURIComponent(taskId)}/monitor`);
        if (
          !destroyed &&
          !streamPaused &&
          selectedTaskId === taskId &&
          seq === monitorSeq &&
          gen === pollGen
        ) {
          setStreamState("轮询回退中", "warn");
          applyMonitorPayload(payload);
        }
      } catch (err) {
        if (
          !destroyed &&
          !streamPaused &&
          selectedTaskId === taskId &&
          seq === monitorSeq &&
          gen === pollGen
        ) {
          if (err && err.status === 404) {
            stopStream();
            showToast("当前任务已被删除", "warning");
            loadTasks();
          } else {
            setStreamState("连接中断", "danger");
          }
        }
      } finally {
        if (gen === pollGen) {
          pollInFlight = false;
        }
      }
    }, 2500);
  }

  function connectStream(taskId) {
    stopStream();
    if (!taskId || destroyed || streamPaused) {
      setStreamState("未连接", "default");
      return;
    }

    const seq = monitorSeq;
    try {
      closeSse = subscribeEvents(`/api/tasks/${encodeURIComponent(taskId)}/events`, {
        monitor(event) {
          if (destroyed || streamPaused || selectedTaskId !== taskId || seq !== monitorSeq) {
            return;
          }
          stopFallbackPolling();
          setStreamState("SSE 实时推送", "ok");
          try {
            const payload = JSON.parse(event.data);
            applyMonitorPayload(payload);
          } catch {
            // Ignore malformed SSE payload
          }
        },
        deleted() {
          if (destroyed || streamPaused || selectedTaskId !== taskId || seq !== monitorSeq) {
            return;
          }
          stopStream();
          showToast("当前任务已被删除", "warning");
          loadTasks();
        },
        error() {
          if (destroyed || streamPaused || selectedTaskId !== taskId || seq !== monitorSeq) {
            return;
          }
          startFallbackPolling(taskId);
        },
      });
    } catch {
      startFallbackPolling(taskId);
    }
  }

  function buildMonitorSyncKey(monitor) {
    if (!monitor) {
      return "";
    }
    return (
      `${monitor.task_id}:${monitor.status ?? ""}:${monitor.run_epoch ?? ""}:` +
      `${monitor.funnel?.frames_retained ?? 0}:${monitor.funnel?.frames_complete ?? 0}:` +
      `${monitor.funnel?.batches_succeeded ?? 0}:${monitor.funnel?.batches_failed ?? 0}:` +
      `${monitor.plan_version ?? 1}`
    );
  }

  function syncSteadyBarVisibility() {
    const inReviewDetail = activeTab === "review" && reviewDetailActive;
    const hideSteady = inReviewDetail || activeTab === "review" || activeTab === "export";
    headerCard.hidden = false;
    if (inReviewDetail) {
      headerCard.classList.add("fl-ws-header-compact");
    } else {
      headerCard.classList.remove("fl-ws-header-compact");
    }
    heading.hidden = inReviewDetail;
    streamBadge.hidden = inReviewDetail;
    refreshBtn.hidden = inReviewDetail;
    startBtn.hidden = inReviewDetail;
    pauseBtn.hidden = inReviewDetail;
    resumeBtn.hidden = inReviewDetail;
    cancelBtn.hidden = inReviewDetail;
    bannersHost.hidden = inReviewDetail;
    steadyBar.hidden = hideSteady;
    if (hideSteady) {
      appendDrawer.hidden = true;
    }
  }

  function switchTab(tabId, options = {}) {
    activeTab = tabId;
    const tabs = [...tabStrip.querySelectorAll(".fl-tab-btn")];
    for (const btn of tabs) {
      const selected = btn.dataset.workspaceTab === tabId;
      btn.setAttribute("aria-selected", String(selected));
      btn.tabIndex = selected ? 0 : -1;
    }
    monitorPane.hidden = tabId !== "monitor";
    previewPane.hidden = tabId !== "preview";
    if (tabId === "review") {
      lastReviewMonitorSyncKey = buildMonitorSyncKey(currentMonitor);
    }
    for (const [id, entry] of customTabs.entries()) {
      entry.pane.hidden = id !== tabId;
      if (id === tabId && typeof entry.onActivate === "function") {
        entry.onActivate(selectedTaskId, currentMonitor, options.tabOptions || null);
      }
    }
    syncSteadyBarVisibility();
    if (tabId === "preview" && selectedTaskId) {
      loadTaskFrames(selectedTaskId);
    }
  }

  tabStrip.addEventListener("keydown", (event) => {
    const tabs = [...tabStrip.querySelectorAll(".fl-tab-btn")];
    if (!tabs.length) {
      return;
    }
    const currentIdx = tabs.indexOf(document.activeElement);
    if (currentIdx < 0) {
      return;
    }
    let nextIdx = -1;
    if (event.key === "ArrowRight" || event.key === "ArrowDown") {
      nextIdx = (currentIdx + 1) % tabs.length;
    } else if (event.key === "ArrowLeft" || event.key === "ArrowUp") {
      nextIdx = (currentIdx - 1 + tabs.length) % tabs.length;
    } else if (event.key === "Home") {
      nextIdx = 0;
    } else if (event.key === "End") {
      nextIdx = tabs.length - 1;
    } else if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      event.stopPropagation();
      const targetTabId = tabs[currentIdx].dataset.workspaceTab;
      if (targetTabId) {
        switchTab(targetTabId);
        tabs[currentIdx].focus();
      }
      return;
    }
    if (nextIdx >= 0) {
      event.preventDefault();
      event.stopPropagation();
      tabs[nextIdx].focus();
    }
  });

  function renderBanners(monitor) {
    const bannerSpecs = [];
    if (monitor) {
      if (monitor.status === "PAUSED" && monitor.pause_reason === "SERVER_RESTARTED") {
        bannerSpecs.push({
          text: "服务重启对账已将该任务安全置为暂停，已提交批次不会重复推理，滞留租约已回池。",
          tone: "warn",
          action: "resume",
        });
      } else if (monitor.status === "PAUSED" && monitor.pause_reason === "SERVER_SHUTDOWN") {
        bannerSpecs.push({
          text: "服务优雅停服已将该任务安全置为暂停，可一键继续无损恢复未完成批次。",
          tone: "warn",
          action: "resume",
        });
      } else if (monitor.status === "PAUSED" && monitor.pause_reason === "SOURCE_IO_ERROR") {
        bannerSpecs.push({
          text: "源视频目录出现瞬时 I/O 读取失败，任务已安全暂停且未丢弃该视频，确认存储恢复后可点击“继续”。",
          tone: "danger",
          action: "resume",
        });
      } else if (monitor.status === "PAUSED" && monitor.pause_reason === "BATCH_WRITE_ERROR") {
        bannerSpecs.push({
          text: "批次结果写回数据库连续异常，任务已自动暂停并回收租约，排查后可点击“继续”恢复。",
          tone: "danger",
          action: "resume",
        });
      }

      if (
        monitor.pause_reason === "LOW_DISK_SPACE" ||
        monitor.pause_reason === "ENOSPC" ||
        monitor.system?.disk_warning
      ) {
        const isFull =
          monitor.pause_reason === "ENOSPC" || monitor.system?.disk_warning === "ENOSPC";
        bannerSpecs.push({
          text: isFull
            ? "检测到磁盘已满（ENOSPC），已自动清理暂存并中止派发，请释放空间后再继续。"
            : `磁盘可用空间不足（当前 ${monitor.system?.disk_free_gb ?? "—"} GB，阈值 ${monitor.system?.min_free_disk_gb ?? "—"} GB），任务已自动暂停。`,
          tone: "danger",
          action: null,
        });
      }

      if (monitor.status === "PAUSED" && monitor.pause_reason === "ALL_ENDPOINTS_UNAVAILABLE") {
        bannerSpecs.push({
          text: "任务内所有模型节点均进入冷却或配置漂移不可用，任务已自动暂停。修复节点后点击“继续”可重置冷却并恢复。",
          tone: "danger",
          action: null,
        });
      }

      const drifted = (monitor.endpoints || []).filter((ep) => ep.config_drift);
      if (drifted.length) {
        const names = drifted.map((ep) => ep.name || ep.endpoint_id).join("、");
        bannerSpecs.push({
          text: `检测到节点配置漂移或停用（${names}）：与任务冻结快照不一致，调度器已拒绝向其派发新批次。`,
          tone: "danger",
          action: null,
        });
      }

      const missingCount = monitor.funnel?.frames_missing_file ?? 0;
      if (missingCount > 0) {
        bannerSpecs.push({
          text: `该任务有 ${missingCount} 张保留帧物理文件缺失或损坏（MISSING_FILE），已自动排除派发与导出。`,
          tone: "warn",
          action: null,
        });
      }

      if (monitor.error_message) {
        bannerSpecs.push({
          text: `任务错误：${monitor.error_message}`,
          tone: "danger",
          action: null,
        });
      }
    }

    const bannersKey = JSON.stringify(bannerSpecs);
    if (bannersKey === lastBannersKey) {
      return;
    }
    lastBannersKey = bannersKey;
    bannersHost.replaceChildren();

    for (const spec of bannerSpecs) {
      const box = document.createElement("div");
      box.className = "notice fl-banner-row";
      if (spec.tone === "danger") {
        box.dataset.tone = "danger";
      } else if (spec.tone === "info") {
        box.dataset.tone = "info";
      }
      const span = document.createElement("span");
      span.textContent = spec.text;
      box.appendChild(span);
      if (spec.action === "resume") {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "btn-primary";
        btn.textContent = "确认并继续任务";
        btn.addEventListener("click", () => runTaskAction("resume"));
        box.appendChild(btn);
      }
      bannersHost.appendChild(box);
    }
  }

  function updateControlsState(monitor) {
    const status = monitor?.status ?? "";
    const isActive = ACTIVE_STATUSES.has(status);
    const isQuiescent = QUIESCENT_STATUSES.has(status);
    const isTerminal = TERMINAL_STATUSES.has(status);
    const failedCount = monitor?.counts?.batches?.FAILED ?? monitor?.funnel?.batches_failed ?? 0;

    if (monitor) {
      heading.textContent = monitor.name || "任务监控与工作区";
      const [stLabel, stTone] = TASK_STATUS_META[status] || [status || "未知", "default"];
      taskStatusBadge.textContent = stLabel;
      if (stTone !== "default") {
        taskStatusBadge.dataset.tone = stTone;
      } else {
        delete taskStatusBadge.dataset.tone;
      }
    } else {
      heading.textContent = "任务监控与工作区";
      taskStatusBadge.textContent = "未选择";
      delete taskStatusBadge.dataset.tone;
    }

    startBtn.disabled = status !== "QUEUED";
    startBtn.className = status === "QUEUED" ? "btn-primary" : "";
    pauseBtn.disabled = !isActive;
    resumeBtn.disabled = status !== "PAUSED";
    resumeBtn.className = status === "PAUSED" ? "btn-primary" : "";
    cancelBtn.disabled = !monitor || isTerminal;
    cancelBtn.className = monitor && !isTerminal ? "danger" : "";

    const canRetryFailed = isQuiescent && failedCount > 0;
    retryFailedBtn.disabled = !canRetryFailed;
    retryFailedBtn.className = canRetryFailed ? "btn-primary" : "";
    retryFailedBtn.textContent = failedCount > 0 ? `重试失败批次 (${failedCount})` : "仅重试失败批次";
    inlineRetryFailedBtn.hidden = !canRetryFailed;
    inlineRetryFailedBtn.disabled = !canRetryFailed;
    inlineRetryFailedBtn.textContent = `重试失败批次 (${failedCount})`;
    appendToggleBtn.disabled = !isQuiescent;

    const endpoints = Array.isArray(monitor?.endpoints) ? monitor.endpoints : [];
    const rerunOptions = endpoints.map((ep) => ({
      value: String(ep.endpoint_id),
      label: `${ep.name || ep.endpoint_id} (${ep.endpoint_id})`,
    }));
    const rerunOptionsKey = JSON.stringify(rerunOptions);
    if (rerunOptionsKey !== lastRerunOptionsKey) {
      lastRerunOptionsKey = rerunOptionsKey;
      const prevRerunVal = rerunSelect.value;
      rerunSelect.replaceChildren();
      if (!rerunOptions.length) {
        const opt = document.createElement("option");
        opt.value = "";
        opt.textContent = "无可重跑节点";
        rerunSelect.appendChild(opt);
        rerunSelect.value = "";
      } else {
        let matched = false;
        for (const item of rerunOptions) {
          const opt = document.createElement("option");
          opt.value = item.value;
          opt.textContent = item.label;
          if (item.value === prevRerunVal) {
            opt.selected = true;
            matched = true;
          }
          rerunSelect.appendChild(opt);
        }
        if (!matched) {
          rerunSelect.value = rerunOptions[0].value;
        }
      }
    }
    if (!rerunOptions.length) {
      rerunSelect.disabled = true;
      rerunBtn.disabled = true;
    } else {
      rerunSelect.disabled = !isQuiescent;
      rerunBtn.disabled = !isQuiescent;
    }

    if (!monitor) {
      steadyHint.textContent = "";
      appendDrawerSeq += 1;
      appendDrawer.hidden = true;
      appendDrawerOpen = false;
      appendDrawerTaskId = null;
    } else if (isActive) {
      steadyHint.textContent = "任务运行中，需先暂停后才可执行重试、按节点重跑或追加目标。";
      appendDrawerSeq += 1;
      appendDrawer.hidden = true;
      appendDrawerOpen = false;
      appendDrawerTaskId = null;
    } else if (isQuiescent) {
      steadyHint.textContent = "当前处于停稳态，可执行幂等追加目标与定向重跑。";
    } else {
      steadyHint.textContent = `当前状态 ${status} 不支持停稳态变更。`;
      appendDrawerSeq += 1;
      appendDrawer.hidden = true;
      appendDrawerOpen = false;
      appendDrawerTaskId = null;
    }
  }

  function renderMonitorTab(monitor) {
    if (!monitor) {
      statusCard.value.textContent = "暂无任务";
      statusCard.sub.textContent = "请在“任务与试测”页创建新任务";
      videoCard.value.textContent = "—";
      videoCard.sub.textContent = "";
      frameCard.value.textContent = "—";
      frameCard.sub.textContent = "";
      batchCard.value.textContent = "—";
      batchCard.sub.textContent = "";
      progressFill.style.width = "0%";
      epMonitorGrid.replaceChildren();
      videoTbody.replaceChildren();
      return;
    }

    const [stLabel] = TASK_STATUS_META[monitor.status] || [monitor.status, "default"];
    statusCard.value.textContent = stLabel;
    statusCard.sub.textContent =
      `epoch ${monitor.run_epoch} · 方案 v${monitor.plan_version ?? 1} · ` +
      `${monitor.mode ?? "DETECTION"} / ${monitor.tile_mode ?? "FULL"} · ` +
      `${monitor.target_count ?? 0} 目标`;

    const f = monitor.funnel || {};
    videoCard.value.textContent = `${f.videos_done ?? 0} / ${f.videos_total ?? 0}`;
    videoCard.sub.textContent =
      `处理中 ${f.videos_active ?? 0} · 重复跳过 ${f.videos_duplicate ?? 0} · 异常 ${f.videos_failed ?? 0}`;

    frameCard.value.textContent = `保留 ${f.frames_retained ?? 0} / ${f.frames_total ?? 0}`;
    frameCard.sub.textContent =
      `坏帧 ${f.frames_skipped_blank ?? 0} · 去重 ${f.frames_duplicate ?? 0} · ` +
      `完工 ${f.frames_complete ?? 0} · 缺文件 ${f.frames_missing_file ?? 0}`;

    const totalBatches = f.batches_total ?? 0;
    const succeededBatches = f.batches_succeeded ?? 0;
    const failedBatches = f.batches_failed ?? 0;
    const doneBatches = succeededBatches + failedBatches;
    const pct =
      totalBatches <= 0
        ? 0
        : doneBatches >= totalBatches
          ? 100
          : Math.min(99, Math.floor((doneBatches / totalBatches) * 100));
    batchCard.value.textContent = `已处理 ${doneBatches}/${totalBatches} (${pct}%)`;
    const tailParts = [];
    if ((f.batches_running ?? 0) > 0) {
      tailParts.push(`运行 ${f.batches_running}`);
    }
    if ((f.batches_pending ?? 0) > 0) {
      tailParts.push(`待派 ${f.batches_pending}`);
    }
    tailParts.push(`预估 ${monitor.estimated_requests ?? 0}`);
    batchCard.sub.textContent =
      `已处理 ${doneBatches}/${totalBatches}、成功 ${succeededBatches}、失败 ${failedBatches}` +
      (tailParts.length ? ` · ${tailParts.join(" · ")}` : "");
    progressFill.style.width = `${pct}%`;

    // Endpoints live telemetry cards
    epMonitorGrid.replaceChildren();
    const endpoints = Array.isArray(monitor.endpoints) ? monitor.endpoints : [];
    if (!endpoints.length) {
      const empty = document.createElement("p");
      empty.className = "muted-note";
      empty.textContent = "该任务无绑定模型节点。";
      epMonitorGrid.appendChild(empty);
    } else {
      for (const ep of endpoints) {
        const card = document.createElement("article");
        card.className = "fl-endpoint-monitor-card";
        card.dataset.health = ep.status || "HEALTHY";

        const head = document.createElement("div");
        head.className = "fl-section-head";
        head.style.marginBottom = "0";
        const nameEl = document.createElement("strong");
        nameEl.textContent = ep.name || ep.endpoint_id;
        head.appendChild(nameEl);
        const [epLabel, epTone] = EP_STATUS_META[ep.status] || [ep.status, "default"];
        head.appendChild(makeBadge(epLabel, epTone));
        card.appendChild(head);

        const specLine = document.createElement("div");
        specLine.className = "fl-ep-meta";
        specLine.textContent =
          `${ep.model || "—"} · ${ep.parser_profile || "—"} · ` +
          `快照 v${ep.snapshot_config_version ?? "?"} / 当前 v${ep.current_config_version ?? "?"}`;
        card.appendChild(specLine);

        const metricLine = document.createElement("div");
        metricLine.style.fontSize = "0.86rem";
        metricLine.textContent =
          `并发 ${ep.in_flight ?? 0}/${ep.max_concurrency ?? "?"} · ` +
          `速率 ${ep.batches_per_min ?? 0} 批/分 · ` +
          `均耗 ${ep.avg_latency_ms !== null && ep.avg_latency_ms !== undefined ? `${ep.avg_latency_ms} ms` : "—"}`;
        card.appendChild(metricLine);

        const countLine = document.createElement("div");
        countLine.className = "fl-ep-meta";
        const cdText =
          ep.cooldown_remaining_sec > 0 ? ` · 冷却剩余 ${ep.cooldown_remaining_sec}s` : "";
        countLine.textContent =
          `成功 ${ep.succeeded_count ?? 0} · 失败 ${ep.failed_count ?? 0} · ` +
          `健康代次 #${ep.health_epoch ?? 1}${cdText}`;
        card.appendChild(countLine);

        if (ep.last_error) {
          const errLine = document.createElement("div");
          errLine.className = "fl-ep-meta";
          errLine.style.color = "var(--danger)";
          errLine.textContent = `最近异常：${ep.last_error}`;
          card.appendChild(errLine);
        }

        epMonitorGrid.appendChild(card);
      }
    }

    // Videos table
    videoTbody.replaceChildren();
    const videos = Array.isArray(monitor.videos) ? monitor.videos : [];
    if (!videos.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 6;
      td.className = "muted-note";
      td.textContent = "暂无视频记录。";
      tr.appendChild(td);
      videoTbody.appendChild(tr);
      return;
    }

    for (const video of videos) {
      const tr = document.createElement("tr");
      const idxTd = document.createElement("td");
      idxTd.textContent = String(Number(video.sort_order ?? 0) + 1);
      tr.appendChild(idxTd);

      const pathTd = document.createElement("td");
      pathTd.textContent = video.source_path;
      pathTd.style.overflowWrap = "anywhere";
      tr.appendChild(pathTd);

      const stTd = document.createElement("td");
      const [vLabel, vTone] = VIDEO_STATUS_META[video.status] || [video.status, "default"];
      stTd.appendChild(makeBadge(vLabel, vTone));
      tr.appendChild(stTd);

      const dimTd = document.createElement("td");
      const resStr =
        video.raw_width && video.raw_height ? `${video.raw_width}x${video.raw_height}` : "—";
      dimTd.textContent = `${formatDurationMs(video.duration_ms)} / ${resStr}`;
      tr.appendChild(dimTd);

      const failTd = document.createElement("td");
      failTd.textContent = String(video.failed_frame_count ?? 0);
      tr.appendChild(failTd);

      const errTd = document.createElement("td");
      errTd.textContent = video.error_message || "—";
      tr.appendChild(errTd);

      videoTbody.appendChild(tr);
    }
  }

  function applyMonitorPayload(monitor, { skipPreviewSync = false, allowEpochReset = false } = {}) {
    if (
      !allowEpochReset &&
      currentMonitor &&
      monitor &&
      currentMonitor.task_id === monitor.task_id &&
      typeof currentMonitor.run_epoch === "number" &&
      typeof monitor.run_epoch === "number" &&
      monitor.run_epoch < currentMonitor.run_epoch
    ) {
      return;
    }
    currentMonitor = monitor;
    renderBanners(monitor);
    updateControlsState(monitor);
    renderMonitorTab(monitor);

    // Sync select option label for current task.
    const opt = [...taskSelect.options].find((o) => o.value === monitor.task_id);
    if (opt) {
      opt.textContent = `${monitor.name} [${monitor.status}]`;
    }

    const syncKey = buildMonitorSyncKey(monitor);
    if (activeTab === "preview" && syncKey !== lastFrameSyncKey) {
      lastFrameSyncKey = syncKey;
      if (!skipPreviewSync) {
        loadTaskFrames(monitor.task_id, requestedPreviewPage);
      }
    }
    if (activeTab === "review" && syncKey !== lastReviewMonitorSyncKey) {
      lastReviewMonitorSyncKey = syncKey;
      const reviewEntry = customTabs.get("review");
      if (typeof reviewEntry?.onMonitorUpdate === "function") {
        reviewEntry.onMonitorUpdate(monitor.task_id, monitor);
      }
    }
  }

  function renderTargetTable(frameDetail) {
    targetTbody.replaceChildren();
    const targets = Array.isArray(frameDetail?.targets) ? frameDetail.targets : [];
    if (!targets.length) {
      const row = document.createElement("tr");
      const cell = document.createElement("td");
      cell.colSpan = 5;
      cell.className = "muted-note";
      cell.textContent = "暂无目标判定数据。";
      row.appendChild(cell);
      targetTbody.appendChild(row);
      return;
    }

    for (const target of targets) {
      const row = document.createElement("tr");
      const nameCell = document.createElement("td");
      nameCell.textContent = target.name;
      row.appendChild(nameCell);

      const groupCell = document.createElement("td");
      groupCell.textContent = target.group_name || "—";
      row.appendChild(groupCell);

      const labelCell = document.createElement("td");
      const pill = document.createElement("span");
      pill.className = "label-pill";
      pill.dataset.state = target.status;
      pill.textContent = formatTargetPrimary(target.status);
      pill.title = `原值 ${formatTargetRawValue(target.status)}`;
      labelCell.appendChild(pill);
      row.appendChild(labelCell);

      const covCell = document.createElement("td");
      const judged = Number(target.positive_views) + Number(target.negative_views);
      covCell.textContent = `${judged}/${target.total_views}${target.partial_coverage ? "（不完整）" : ""}`;
      row.appendChild(covCell);

      const reasonCell = document.createElement("td");
      reasonCell.textContent = target.reasons?.length ? target.reasons.join("; ") : "—";
      row.appendChild(reasonCell);
      targetTbody.appendChild(row);
    }
  }

  function renderFrameDetail(detail) {
    currentFrameDetail = detail;
    if (!detail) {
      frameTitleEl.textContent = "未选择帧";
      frameMetaEl.textContent = "";
      renderBboxViewer(bboxHost, null);
      renderTargetTable(null);
      return;
    }
    frameTitleEl.textContent = `帧 #${detail.frame_id} · ${detail.file_name}`;
    frameMetaEl.textContent =
      `落盘尺寸: ${detail.width}x${detail.height} | 目标时刻: ${detail.target_t_ms} ms | ` +
      `实测 PTS: ${formatPtsMs(detail.actual_pts_ms)} | 推理状态: ${formatInferenceStatus(detail.inference_status)} | ` +
      `修订: v${detail.result_revision}`;
    renderBboxViewer(bboxHost, detail, { showFiltered: showFilteredCheckbox.checked });
    renderTargetTable(detail);
  }

  function updatePreviewPager() {
    const showPager = previewTotal > previewPageSize;
    previewPager.hidden = !showPager;
    if (!showPager) {
      return;
    }
    const totalPages = Math.max(
      1,
      previewTotalPages || Math.ceil(previewTotal / previewPageSize)
    );
    previewPageInfo.textContent = `第 ${previewPage} / ${totalPages} 页`;
    previewPrevBtn.disabled = previewPage <= 1;
    previewNextBtn.disabled = previewPage >= totalPages;
  }

  async function loadFrameDetail(taskId, frameId) {
    const seq = ++detailSeq;
    selectedFrameId = frameId;
    for (const btn of frameListEl.querySelectorAll(".frame-item-btn")) {
      if (Number(btn.dataset.frameId) === Number(frameId)) {
        btn.setAttribute("aria-current", "true");
      } else {
        btn.removeAttribute("aria-current");
      }
    }
    try {
      const detail = await apiFetch(
        `/api/tasks/${encodeURIComponent(taskId)}/frames/${encodeURIComponent(frameId)}`
      );
      if (
        destroyed ||
        seq !== detailSeq ||
        selectedTaskId !== taskId ||
        Number(selectedFrameId) !== Number(frameId)
      ) {
        return;
      }
      renderFrameDetail(detail);
    } catch (error) {
      if (!destroyed && seq === detailSeq) {
        showToast(error.message || "加载帧详情失败", "error");
      }
    }
  }

  async function loadTaskFrames(taskId, requestedPage = previewPage) {
    const seq = ++framesSeq;
    if (!taskId) {
      detailSeq += 1;
      selectedFrameId = null;
      previewPage = 1;
      requestedPreviewPage = 1;
      previewTotal = 0;
      previewTotalPages = 0;
      frameListEl.replaceChildren();
      frameCountEl.textContent = "0 / 0 帧";
      updatePreviewPager();
      renderFrameDetail(null);
      return;
    }
    const targetPage = Math.max(1, Number(requestedPage) || 1);
    requestedPreviewPage = targetPage;
    try {
      const params = new URLSearchParams({
        page: String(targetPage),
        page_size: String(previewPageSize),
      });
      const data = await apiFetch(
        `/api/tasks/${encodeURIComponent(taskId)}/frames?${params.toString()}`
      );
      if (destroyed || seq !== framesSeq || selectedTaskId !== taskId) {
        return;
      }
      const frames = Array.isArray(data.items)
        ? data.items
        : Array.isArray(data.frames)
          ? data.frames
          : [];
      const total = Number(data.total ?? frames.length);
      const effectivePageSize = Number(data.page_size ?? previewPageSize) || previewPageSize;
      const totalPages =
        Number(data.total_pages) ||
        (effectivePageSize > 0 ? Math.ceil(total / effectivePageSize) : 0);

      if (!frames.length && targetPage > 1 && total > 0) {
        const clampedPage = Math.max(1, totalPages);
        if (clampedPage !== targetPage) {
          await loadTaskFrames(taskId, clampedPage);
          return;
        }
      }

      previewPage = Number(data.page ?? targetPage) || targetPage;
      previewTotal = total;
      previewTotalPages = totalPages;

      frameListEl.replaceChildren();
      frameCountEl.textContent = `${frames.length} / ${data.total ?? frames.length} 帧`;
      updatePreviewPager();

      if (!frames.length) {
        detailSeq += 1;
        selectedFrameId = null;
        const li = document.createElement("li");
        li.className = "muted-note";
        li.textContent = "该任务暂无保留帧。";
        frameListEl.appendChild(li);
        renderFrameDetail(null);
        return;
      }

      const stillExists = frames.some((f) => f.frame_id === selectedFrameId);
      const nextFrameId = stillExists ? selectedFrameId : frames[0].frame_id;
      for (const frame of frames) {
        const li = document.createElement("li");
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "frame-item-btn";
        btn.dataset.frameId = String(frame.frame_id);
        if (frame.frame_id === nextFrameId) {
          btn.setAttribute("aria-current", "true");
        }
        const t = document.createElement("span");
        t.textContent = `#${frame.frame_id} · ${frame.file_name}`;
        btn.appendChild(t);
        const sub = document.createElement("span");
        sub.className = "frame-item-sub";
        sub.textContent =
          `${formatInferenceStatus(frame.inference_status)} · ${formatPreviewFrameSummary(frame)} · ${formatPtsMs(frame.actual_pts_ms)}`;
        btn.appendChild(sub);
        btn.addEventListener("click", () => loadFrameDetail(taskId, frame.frame_id));
        li.appendChild(btn);
        frameListEl.appendChild(li);
      }
      await loadFrameDetail(taskId, nextFrameId);
    } catch (error) {
      if (!destroyed && seq === framesSeq) {
        showToast(error.message || "加载保留帧列表失败", "error");
      }
    }
  }

  async function renderAppendDrawer() {
    appendDrawer.replaceChildren();
    if (!appendDrawerOpen || !selectedTaskId || (appendDrawerTaskId && appendDrawerTaskId !== selectedTaskId)) {
      appendDrawer.hidden = true;
      return;
    }
    const drawerTaskId = appendDrawerTaskId || selectedTaskId;
    appendDrawer.hidden = false;

    const head = document.createElement("div");
    head.className = "fl-section-head";
    head.style.marginBottom = "0";
    const title = document.createElement("strong");
    title.textContent = "向停稳态任务追加新目标（不重切已有批次，仅补建新批次）";
    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.textContent = "关闭";
    closeBtn.addEventListener("click", () => {
      appendDrawerOpen = false;
      appendDrawerTaskId = null;
      renderAppendDrawer();
    });
    head.appendChild(title);
    head.appendChild(closeBtn);
    appendDrawer.appendChild(head);

    if (!appendCandidates.length) {
      const empty = document.createElement("p");
      empty.className = "muted-note";
      empty.textContent = "对象库中所有未归档目标均已包含在当前任务快照中。";
      appendDrawer.appendChild(empty);
      return;
    }

    let submittingAppend = false;
    const listBox = document.createElement("div");
    listBox.className = "fl-group-members";
    listBox.style.maxHeight = "12rem";
    listBox.style.overflowY = "auto";
    for (const target of appendCandidates) {
      const lbl = document.createElement("label");
      lbl.className = "checkbox-label";
      lbl.style.color = "inherit";
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.checked = appendSelectedIds.has(target.target_id);
      cb.addEventListener("change", () => {
        if (cb.checked) {
          appendSelectedIds.add(target.target_id);
        } else {
          appendSelectedIds.delete(target.target_id);
        }
        submitAppendBtn.disabled = submittingAppend || appendSelectedIds.size === 0;
      });
      const txt = document.createElement("span");
      txt.textContent = `${target.name}（${target.group_name || "默认分组"}）`;
      lbl.appendChild(cb);
      lbl.appendChild(txt);
      listBox.appendChild(lbl);
    }
    appendDrawer.appendChild(listBox);

    const actions = document.createElement("div");
    actions.className = "fl-action-row";
    const submitAppendBtn = document.createElement("button");
    submitAppendBtn.type = "button";
    submitAppendBtn.className = "btn-primary";
    submitAppendBtn.textContent = "确认追加所选目标";
    submitAppendBtn.disabled = appendSelectedIds.size === 0;
    submitAppendBtn.addEventListener("click", async () => {
      const taskId = drawerTaskId;
      if (submittingAppend || !taskId || selectedTaskId !== taskId || !appendSelectedIds.size) {
        return;
      }
      submittingAppend = true;
      submitAppendBtn.disabled = true;
      try {
        const res = await apiFetch(
          `/api/tasks/${encodeURIComponent(taskId)}/append-targets`,
          {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ target_ids: [...appendSelectedIds] }),
          }
        );
        if (destroyed || selectedTaskId !== taskId) {
          return;
        }
        showToast(
          `已追加 ${res.added_targets} 个目标，新增 ${res.added_batches} 个待执行批次`,
          "success"
        );
        appendDrawerSeq += 1;
        appendDrawerOpen = false;
        appendDrawerTaskId = null;
        appendSelectedIds.clear();
        renderAppendDrawer();
        await selectAndMonitorTask(taskId);
      } catch (err) {
        submittingAppend = false;
        if (!destroyed && selectedTaskId === taskId) {
          showToast(err.message || "追加目标失败", "error");
          submitAppendBtn.disabled = appendSelectedIds.size === 0;
        }
      }
    });
    actions.appendChild(submitAppendBtn);
    appendDrawer.appendChild(actions);
  }

  async function openAppendTargetsDrawer() {
    if (!selectedTaskId || !QUIESCENT_STATUSES.has(currentMonitor?.status)) {
      return;
    }
    const taskId = selectedTaskId;
    const seq = ++appendDrawerSeq;
    try {
      const [taskDetail, targetsResp] = await Promise.all([
        apiFetch(`/api/tasks/${encodeURIComponent(taskId)}`),
        apiFetch("/api/targets?include_archived=false"),
      ]);
      if (
        destroyed ||
        seq !== appendDrawerSeq ||
        selectedTaskId !== taskId ||
        !QUIESCENT_STATUSES.has(currentMonitor?.status)
      ) {
        return;
      }
      const existingIds = new Set(
        (taskDetail.snapshot?.targets || []).map((t) => t.target_id)
      );
      const allTargets = Array.isArray(targetsResp.items) ? targetsResp.items : [];
      appendCandidates = allTargets.filter((t) => !t.archived && !existingIds.has(t.target_id));
      appendSelectedIds.clear();
      appendDrawerTaskId = taskId;
      appendDrawerOpen = true;
      renderAppendDrawer();
    } catch (error) {
      if (!destroyed && seq === appendDrawerSeq && selectedTaskId === taskId) {
        showToast(error.message || "加载可追加目标失败", "error");
      }
    }
  }

  async function runTaskAction(action, body = null) {
    if (!selectedTaskId || busyActionTaskIds.has(selectedTaskId)) {
      return;
    }
    const taskId = selectedTaskId;
    busyActionTaskIds.add(taskId);
    try {
      const opts = { method: "POST" };
      if (body !== null) {
        opts.headers = { "Content-Type": "application/json" };
        opts.body = JSON.stringify(body);
      }
      const res = await apiFetch(
        `/api/tasks/${encodeURIComponent(taskId)}/${action}`,
        opts
      );
      if (destroyed || selectedTaskId !== taskId) {
        return;
      }
      if (action === "retry-failed") {
        showToast(`已重置 ${res.retried_batches ?? 0} 个失败批次`, "success");
      } else if (action === "rerun-endpoint") {
        showToast(`已作废并重建 ${res.rerun_batches ?? 0} 个节点批次，已同步重算 NMS`, "success");
      } else {
        showToast("任务操作已执行", "success");
      }
      await loadTasks(taskId);
    } catch (error) {
      if (!destroyed && selectedTaskId === taskId) {
        showToast(error.message || "任务操作失败", "error");
      }
    } finally {
      busyActionTaskIds.delete(taskId);
    }
  }

  async function selectAndMonitorTask(taskId) {
    const seq = ++monitorSeq;
    const normalizedTaskId = taskId || null;
    const isTaskSwitch = normalizedTaskId !== selectedTaskId;
    framesSeq += 1;
    detailSeq += 1;
    appendDrawerSeq += 1;
    stopStream();

    selectedTaskId = normalizedTaskId;
    selectedFrameId = null;
    previewPage = 1;
    requestedPreviewPage = 1;
    previewTotal = 0;
    previewTotalPages = 0;
    lastFrameSyncKey = "";
    lastReviewMonitorSyncKey = "";
    appendDrawerOpen = false;
    appendDrawerTaskId = null;
    renderAppendDrawer();
    updatePreviewPager();

    if (isTaskSwitch || !selectedTaskId) {
      currentMonitor = null;
      renderBanners(null);
      updateControlsState(null);
      renderMonitorTab(null);
      renderFrameDetail(null);
      frameListEl.replaceChildren();
      frameCountEl.textContent = "0 / 0 帧";
      if (!selectedTaskId) {
        customTabs.get(activeTab)?.onActivate?.(null, null);
        return;
      }
      customTabs.get(activeTab)?.onActivate?.(selectedTaskId, null);
    }

    try {
      const monitor = await apiFetch(`/api/tasks/${encodeURIComponent(selectedTaskId)}/monitor`);
      if (destroyed || seq !== monitorSeq || selectedTaskId !== normalizedTaskId) {
        return;
      }
      applyMonitorPayload(monitor, {
        skipPreviewSync: activeTab === "preview",
        allowEpochReset: true,
      });
      connectStream(selectedTaskId);
      if (activeTab === "preview") {
        await loadTaskFrames(selectedTaskId, 1);
      } else {
        customTabs.get(activeTab)?.onActivate?.(selectedTaskId, currentMonitor);
      }
    } catch (error) {
      if (!destroyed && seq === monitorSeq && selectedTaskId === normalizedTaskId) {
        showToast(error.message || "加载任务监控数据失败", "error");
        if (!(error && error.status === 404)) {
          startFallbackPolling(selectedTaskId);
        }
      }
    }
  }

  async function loadTasks(requestedTaskId = null) {
    const seq = ++tasksSeq;
    try {
      const data = await apiFetch("/api/tasks");
      if (destroyed || seq !== tasksSeq) {
        return;
      }
      tasksList = Array.isArray(data.items) ? data.items : [];
      taskSelect.replaceChildren();

      if (!tasksList.length) {
        const opt = document.createElement("option");
        opt.value = "";
        opt.textContent = "暂无任务";
        taskSelect.appendChild(opt);
        await selectAndMonitorTask(null);
        return;
      }

      let nextId = requestedTaskId || selectedTaskId;
      if (!nextId || !tasksList.some((item) => item.task_id === nextId)) {
        const active = tasksList.find((item) => ACTIVE_STATUSES.has(item.status));
        nextId = active ? active.task_id : tasksList[0].task_id;
      }

      for (const item of tasksList) {
        const opt = document.createElement("option");
        opt.value = item.task_id;
        opt.textContent = `${item.name} [${item.status}]`;
        if (item.task_id === nextId) {
          opt.selected = true;
        }
        taskSelect.appendChild(opt);
      }
      taskSelect.value = nextId;

      await selectAndMonitorTask(nextId);
    } catch (error) {
      if (!destroyed && seq === tasksSeq) {
        showToast(error.message || "加载任务列表失败", "error");
      }
    }
  }

  taskSelect.addEventListener("change", () => {
    tasksSeq += 1;
    selectAndMonitorTask(taskSelect.value || null);
  });
  previewPrevBtn.addEventListener("click", () => {
    if (selectedTaskId && previewPage > 1) {
      loadTaskFrames(selectedTaskId, previewPage - 1);
    }
  });
  previewNextBtn.addEventListener("click", () => {
    const totalPages = Math.max(
      1,
      previewTotalPages || Math.ceil(previewTotal / previewPageSize)
    );
    if (selectedTaskId && previewPage < totalPages) {
      loadTaskFrames(selectedTaskId, previewPage + 1);
    }
  });
  refreshBtn.addEventListener("click", () => loadTasks(selectedTaskId));
  startBtn.addEventListener("click", () => runTaskAction("start"));
  pauseBtn.addEventListener("click", () => runTaskAction("pause"));
  resumeBtn.addEventListener("click", () => runTaskAction("resume"));
  cancelBtn.addEventListener("click", async () => {
    const taskId = selectedTaskId;
    if (!taskId) {
      return;
    }
    const ok = await confirmDialog(
      "取消任务",
      "确定取消当前任务？已提交结果保留，未完成批次将停止执行。",
      "确认取消",
      { danger: true }
    );
    if (!destroyed && ok && selectedTaskId === taskId) {
      await runTaskAction("cancel");
    }
  });
  retryFailedBtn.addEventListener("click", () => runTaskAction("retry-failed"));
  rerunBtn.addEventListener("click", async () => {
    const taskId = selectedTaskId;
    const eid = rerunSelect.value;
    if (!taskId || !eid) {
      return;
    }
    const ok = await confirmDialog(
      "按节点重跑",
      `确定将节点 ${eid} 在当前任务下产出的活跃批次标为作废并重新排队？受影响帧的跨块 NMS 将在同事务中立即重算。`,
      "确认重跑"
    );
    if (!destroyed && ok && selectedTaskId === taskId) {
      await runTaskAction("rerun-endpoint", { endpoint_id: eid });
    }
  });
  appendToggleBtn.addEventListener("click", () => {
    if (appendDrawerOpen) {
      appendDrawerSeq += 1;
      appendDrawerOpen = false;
      appendDrawerTaskId = null;
      renderAppendDrawer();
    } else {
      openAppendTargetsDrawer();
    }
  });
  monitorTabBtn.addEventListener("click", () => switchTab("monitor"));
  previewTabBtn.addEventListener("click", () => switchTab("preview"));
  showFilteredCheckbox.addEventListener("change", () => {
    if (currentFrameDetail) {
      renderBboxViewer(bboxHost, currentFrameDetail, {
        showFiltered: showFilteredCheckbox.checked,
      });
    }
  });

  function registerTab(tabId, label, mountFn) {
    if (customTabs.has(tabId)) {
      return;
    }
    const btn = document.createElement("button");
    btn.type = "button";
    btn.id = `${tabIdPrefix}-tab-${tabId}`;
    btn.className = "fl-tab-btn";
    btn.dataset.workspaceTab = tabId;
    btn.setAttribute("role", "tab");
    btn.setAttribute("aria-selected", "false");
    btn.setAttribute("aria-controls", `${tabIdPrefix}-panel-${tabId}`);
    btn.tabIndex = -1;
    btn.textContent = label;
    btn.addEventListener("click", () => switchTab(tabId));
    tabStrip.appendChild(btn);

    const pane = document.createElement("div");
    pane.id = `${tabIdPrefix}-panel-${tabId}`;
    pane.dataset.workspacePane = tabId;
    pane.setAttribute("role", "tabpanel");
    pane.setAttribute("aria-labelledby", btn.id);
    pane.tabIndex = 0;
    pane.hidden = true;
    tabBodiesHost.appendChild(pane);

    const childCtx = {
      ...ctx,
      onDetailModeChange(isDetail) {
        reviewDetailActive = Boolean(isDetail);
        syncSteadyBarVisibility();
      },
      openReviewTab(tabOptions = null) {
        switchTab("review", { tabOptions });
      },
    };
    const hooks = typeof mountFn === "function" ? mountFn(pane, childCtx) : null;
    customTabs.set(tabId, {
      btn,
      pane,
      onActivate: hooks?.onActivate,
      onMonitorUpdate: hooks?.onMonitorUpdate,
      destroy: hooks?.destroy,
    });
  }

  registerTab("review", "复核", mountReview);
  registerTab("export", "联合导出", mountExport);

  loadTasks(ctx.initialTaskId ?? null);

  return {
    refresh: (taskId = null) => loadTasks(taskId),
    pauseStream() {
      streamPaused = true;
      stopStream();
      setStreamState("未连接", "default");
    },
    resumeStream(connectNow = true) {
      streamPaused = false;
      if (connectNow && selectedTaskId && !destroyed) {
        connectStream(selectedTaskId);
      }
    },
    registerTab,
    destroy() {
      destroyed = true;
      streamPaused = true;
      stopStream();
      for (const entry of customTabs.values()) {
        if (typeof entry.destroy === "function") {
          entry.destroy();
        }
      }
    },
  };
}
