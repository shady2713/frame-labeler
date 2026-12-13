import { apiFetch as defaultApiFetch } from "../api.js";
import {
  formatPtsMs,
  formatTargetLabel,
  renderBboxViewer,
} from "../components/bbox_viewer.js";
import { createDirPicker } from "../components/dir_picker.js";
import {
  confirmDialog as defaultConfirmDialog,
  showToast as defaultShowToast,
} from "../components/toast.js";

const ACTIVE_STATUSES = new Set(["PREPROCESSING", "RUNNING"]);
const TASKS_STYLE_ID = "fl-tasks-styles";

const TASKS_SCOPED_CSS = `
.fl-tasks-workbench {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 22rem;
  gap: 1.1rem;
  align-items: start;
}

.fl-tasks-main {
  min-width: 0;
  display: grid;
  gap: 1rem;
}

.fl-tasks-aside {
  position: sticky;
  top: 72px;
  align-self: start;
  display: grid;
  gap: 12px;
  min-width: 0;
  max-height: calc(100vh - 88px);
  overflow-y: auto;
}

.fl-tasks-summary-list {
  display: grid;
  gap: 0.25rem;
  margin: 0;
  padding: 0;
  list-style: none;
  font-size: 0.84rem;
}

.fl-tasks-summary-row {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 0.5rem;
  padding: 0.34rem 0;
  border-bottom: 1px solid var(--line);
}

.fl-tasks-summary-row:last-child {
  border-bottom: none;
}

.fl-tasks-summary-key {
  color: var(--muted);
  white-space: nowrap;
}

.fl-tasks-summary-val {
  font-weight: 620;
  color: var(--ink);
  text-align: right;
  overflow-wrap: anywhere;
  font-variant-numeric: tabular-nums;
}

.fl-tasks-summary-val[data-missing="true"] {
  color: var(--warn-ink);
}

.fl-tasks-summary-val[data-error="true"] {
  color: var(--danger);
}

.fl-tasks-est-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 0.55rem;
}

.fl-tasks-est-grid .fl-stat-card {
  padding: 0.6rem 0.75rem;
}

.fl-tasks-est-grid .fl-stat-value {
  font-size: 1.12rem;
}

.fl-tasks-aside-actions {
  display: grid;
  gap: 0.55rem;
  padding-top: 0.72rem;
  border-top: 1px solid var(--line);
}

.fl-tasks-sample-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.45rem;
  padding-top: 0.55rem;
  border-top: 1px solid var(--line);
}

.fl-tasks-sample-row button {
  flex: 1 1 100%;
  white-space: nowrap;
}

.fl-task-name-link {
  border: none;
  background: transparent;
  padding: 0;
  height: auto;
  color: var(--ink);
  font-weight: 600;
  font-size: inherit;
  text-align: left;
  cursor: pointer;
}

.fl-task-name-link:hover:enabled {
  background: transparent;
  border-color: transparent;
  color: var(--ink);
  text-decoration: underline;
}

.fl-history-jump-btn {
  border-color: var(--line-strong);
  background: var(--paper);
  color: var(--ink);
  font-weight: 500;
}

.fl-history-jump-btn:hover:enabled {
  border-color: #a1a1aa;
  background: var(--surface-subtle);
  color: var(--ink);
}

@media (max-width: 1220px) {
  .fl-tasks-workbench {
    grid-template-columns: minmax(0, 1fr) 19rem;
    gap: 0.9rem;
  }
}

@media (max-width: 980px) {
  .fl-tasks-workbench {
    grid-template-columns: minmax(0, 1fr);
  }

  .fl-tasks-aside {
    position: static;
    max-height: none;
    overflow-y: visible;
  }
}
`;

function ensureTasksStyles() {
  if (document.getElementById(TASKS_STYLE_ID)) {
    return;
  }
  const style = document.createElement("style");
  style.id = TASKS_STYLE_ID;
  style.textContent = TASKS_SCOPED_CSS;
  document.head.appendChild(style);
}

const DEDUP_PRESETS = {
  loose: 4,
  standard: 6,
  strict: 10,
};

function deriveDedupPreset(maxHamming) {
  for (const [presetName, value] of Object.entries(DEDUP_PRESETS)) {
    if (Number(maxHamming) === value) {
      return presetName;
    }
  }
  return "custom";
}

const STATUS_LABELS = {
  QUEUED: ["待启动", "default"],
  PREPROCESSING: ["预处理中", "info"],
  RUNNING: ["推理中", "info"],
  PAUSED: ["已暂停", "warn"],
  COMPLETED: ["已完成", "ok"],
  COMPLETED_WITH_FAILURES: ["完成（含失败）", "warn"],
  CANCELLED: ["已取消", "default"],
  FAILED: ["已失败", "danger"],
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

function makeField(labelText, inputEl, hintText = "") {
  const wrap = document.createElement("div");
  wrap.className = "fl-input-field";
  const label = document.createElement("label");
  label.textContent = labelText;
  if (inputEl.id) {
    label.htmlFor = inputEl.id;
  }
  wrap.appendChild(label);
  wrap.appendChild(inputEl);
  if (hintText) {
    const hint = document.createElement("span");
    hint.className = "muted-note";
    hint.style.fontSize = "0.78rem";
    hint.textContent = hintText;
    wrap.appendChild(hint);
  }
  return wrap;
}

function createNumberInput(id, { min, max, step, value }) {
  const input = document.createElement("input");
  input.type = "number";
  input.id = id;
  if (min !== undefined) input.min = String(min);
  if (max !== undefined) input.max = String(max);
  if (step !== undefined) input.step = String(step);
  input.value = String(value);
  return input;
}

function createSelect(id, options, selectedValue) {
  const select = document.createElement("select");
  select.id = id;
  for (const [value, label] of options) {
    const opt = document.createElement("option");
    opt.value = value;
    opt.textContent = label;
    if (value === selectedValue) {
      opt.selected = true;
    }
    select.appendChild(opt);
  }
  return select;
}

function isElementInside(containerEl, node) {
  if (!containerEl || !node) {
    return false;
  }
  if (typeof containerEl.contains === "function") {
    return containerEl.contains(node);
  }
  let cur = node;
  while (cur) {
    if (cur === containerEl) {
      return true;
    }
    cur = cur.parentNode;
  }
  return false;
}

function isFocusDropped() {
  const active = document.activeElement;
  if (!active || active === document.body || active.tagName === "BODY") {
    return true;
  }
  if (active.isConnected === false) {
    return true;
  }
  return false;
}

function formatIsoTime(iso) {
  if (!iso) {
    return "—";
  }
  return String(iso).replace("T", " ").replace(/\.\d+Z$/, "Z");
}

function evaluateEndpointSelection(selectedEndpoints) {
  if (!selectedEndpoints.length) {
    return {
      ok: false,
      crossMode: false,
      mixedSpecs: false,
      mode: null,
      message: "请至少选择 1 个已启用的模型节点。",
    };
  }
  const modes = new Set(selectedEndpoints.map((ep) => ep.mode));
  if (modes.size > 1) {
    return {
      ok: false,
      crossMode: true,
      mixedSpecs: true,
      mode: null,
      message: "严禁在同一任务中混选 DETECTION 与 CLASSIFICATION 模型节点。",
    };
  }
  const mode = [...modes][0];
  const specs = new Set(
    selectedEndpoints.map(
      (ep) => `${ep.model}||${ep.parser_profile}||${Number(ep.max_image_edge ?? 0)}`
    )
  );
  if (specs.size > 1) {
    return {
      ok: true,
      crossMode: false,
      mixedSpecs: true,
      mode,
      message:
        "所选同模式节点的 model / parser_profile / max_image_edge 不一致，各批次口径可能存在差异。",
    };
  }
  return {
    ok: true,
    crossMode: false,
    mixedSpecs: false,
    mode,
    message: "",
  };
}

export function mount(container, ctx = {}) {
  ensureTasksStyles();
  const apiFetch = ctx.apiFetch ?? defaultApiFetch;
  const showToast = ctx.showToast ?? ctx.toast?.showToast ?? defaultShowToast;
  const confirmDialog = ctx.confirmDialog ?? ctx.toast?.confirmDialog ?? defaultConfirmDialog;
  const openWorkspace = typeof ctx.openWorkspace === "function" ? ctx.openWorkspace : null;
  const openSettings =
    typeof ctx.openSettings === "function"
      ? ctx.openSettings
      : () => {
          if (typeof window !== "undefined") {
            window.location.hash = "#settings";
          }
        };

  let destroyed = false;
  let settingsCache = null;
  let targetsList = [];
  let endpointsList = [];
  let tasksList = [];
  const selectedTargetIds = new Set();
  const expandedGroups = new Set();
  const selectedEndpointIds = new Set();
  let selectedVideoPaths = [];
  let targetSearchText = "";
  let estimateTimer = null;
  let estimateSeq = 0;
  let refreshSeq = 0;
  let tasksSeq = 0;
  let submittingTask = false;
  let runningSampleTest = false;
  let sampleTestSeq = 0;
  let sampleConfigGen = 0;
  let sampleResultStale = false;
  let lastSampleData = null;
  let selectedSampleIdx = 0;
  const busyTaskRowIds = new Set();

  container.replaceChildren();

  const root = document.createElement("div");
  root.className = "fl-stack";
  container.appendChild(root);

  // --- Top Workbench: Left Config + Right Sticky Estimate & Actions ---
  const workbench = document.createElement("div");
  workbench.className = "fl-tasks-workbench";
  root.appendChild(workbench);

  // --- Left Card: Compact Task Configuration ---
  const createCard = document.createElement("section");
  createCard.className = "panel fl-tasks-main";
  workbench.appendChild(createCard);

  const createHead = document.createElement("div");
  createHead.className = "fl-section-head";
  createHead.style.marginBottom = "0";
  const createTitle = document.createElement("h2");
  createTitle.textContent = "新建批量任务与小样试测";
  createHead.appendChild(createTitle);

  const headActions = document.createElement("div");
  headActions.className = "fl-action-row";
  const jumpHistoryBtn = document.createElement("button");
  jumpHistoryBtn.type = "button";
  jumpHistoryBtn.className = "fl-history-jump-btn";
  jumpHistoryBtn.textContent = "历史任务 (0)";
  jumpHistoryBtn.hidden = true;
  const reloadBtn = document.createElement("button");
  reloadBtn.type = "button";
  reloadBtn.textContent = "刷新目录/对象/节点";
  const resetDefaultsBtn = document.createElement("button");
  resetDefaultsBtn.type = "button";
  resetDefaultsBtn.textContent = "重置为全局默认";
  headActions.appendChild(jumpHistoryBtn);
  headActions.appendChild(reloadBtn);
  headActions.appendChild(resetDefaultsBtn);
  createHead.appendChild(headActions);
  createCard.appendChild(createHead);

  const formNotice = document.createElement("p");
  formNotice.className = "notice";
  formNotice.hidden = true;
  createCard.appendChild(formNotice);

  // Task Name
  const nameBlock = document.createElement("div");
  nameBlock.className = "fl-block";
  nameBlock.style.marginTop = "0";
  nameBlock.style.paddingTop = "0";
  nameBlock.style.borderTop = "none";
  const nameInput = document.createElement("input");
  nameInput.type = "text";
  nameInput.id = "tk-name-input";
  nameInput.placeholder = "例如：无人机巡检批次 A（留空自动命名）";
  nameBlock.appendChild(makeField("任务名称", nameInput));
  createCard.appendChild(nameBlock);

  // Video Directory Picker + Empty-Root Settings Shortcut
  const videoBlock = document.createElement("div");
  videoBlock.className = "fl-block";
  const videoHead = document.createElement("div");
  videoHead.className = "fl-section-head";
  videoHead.style.marginBottom = "0";
  const videoTitle = document.createElement("h3");
  videoTitle.textContent = "选择服务器视频或目录（白名单内）";
  const videoSelectedBadge = document.createElement("span");
  videoSelectedBadge.className = "muted-note";
  videoSelectedBadge.textContent = "未选择视频";
  videoHead.appendChild(videoTitle);
  videoHead.appendChild(videoSelectedBadge);
  videoBlock.appendChild(videoHead);

  const emptyRootsBanner = document.createElement("div");
  emptyRootsBanner.className = "notice fl-banner-row";
  emptyRootsBanner.hidden = true;
  const emptyRootsText = document.createElement("span");
  emptyRootsText.textContent = "尚未配置允许的视频根目录白名单，配置后返回此页将自动保留已填任务草稿。";
  const goSettingsBtn = document.createElement("button");
  goSettingsBtn.type = "button";
  goSettingsBtn.className = "btn-primary";
  goSettingsBtn.textContent = "前往设置配置根目录";
  goSettingsBtn.addEventListener("click", () => openSettings());
  emptyRootsBanner.appendChild(emptyRootsText);
  emptyRootsBanner.appendChild(goSettingsBtn);
  videoBlock.appendChild(emptyRootsBanner);

  const dirPicker = createDirPicker({
    apiFetch,
    onSelectionChange(paths) {
      selectedVideoPaths = paths;
      bumpSampleConfigGen();
      scheduleEstimate();
      updateActionState();
    },
    onReload() {
      bumpSampleConfigGen();
      if (selectedVideoPaths.length > 0 && selectedTargetIds.size > 0) {
        scheduleEstimate();
      }
    },
  });
  videoBlock.appendChild(dirPicker.element);
  createCard.appendChild(videoBlock);

  // Targets Multi-Select by Group
  const targetBlock = document.createElement("div");
  targetBlock.className = "fl-block";
  const targetHead = document.createElement("div");
  targetHead.className = "fl-section-head";
  targetHead.style.marginBottom = "0";
  const targetTitle = document.createElement("h3");
  targetTitle.textContent = "选择识别目标（按业务分组切批）";
  targetHead.appendChild(targetTitle);

  const targetSummary = document.createElement("span");
  targetSummary.className = "muted-note";
  targetSummary.textContent = "已选 0 个目标";
  targetHead.appendChild(targetSummary);
  targetBlock.appendChild(targetHead);

  const targetTools = document.createElement("div");
  targetTools.className = "fl-action-row";
  const targetSearchInput = document.createElement("input");
  targetSearchInput.type = "text";
  targetSearchInput.placeholder = "搜索目标名、分组或描述...";
  targetSearchInput.style.flex = "1";
  targetSearchInput.style.minWidth = "12rem";
  targetSearchInput.style.padding = "0.42rem 0.62rem";
  targetSearchInput.style.border = "1px solid var(--line)";
  targetSearchInput.style.borderRadius = "0.42rem";
  targetSearchInput.style.font = "inherit";
  const selectAllTargetsBtn = document.createElement("button");
  selectAllTargetsBtn.type = "button";
  selectAllTargetsBtn.textContent = "全选未归档目标";
  const clearTargetsBtn = document.createElement("button");
  clearTargetsBtn.type = "button";
  clearTargetsBtn.textContent = "清空所选";
  targetTools.appendChild(targetSearchInput);
  targetTools.appendChild(selectAllTargetsBtn);
  targetTools.appendChild(clearTargetsBtn);
  targetBlock.appendChild(targetTools);

  const targetGroupsHost = document.createElement("div");
  targetGroupsHost.className = "fl-group-box";
  targetGroupsHost.style.maxHeight = "14.5rem";
  targetBlock.appendChild(targetGroupsHost);
  createCard.appendChild(targetBlock);

  // Endpoints Multi-Select
  const endpointBlock = document.createElement("div");
  endpointBlock.className = "fl-block";
  const epHead = document.createElement("div");
  epHead.className = "fl-section-head";
  epHead.style.marginBottom = "0";
  const epTitle = document.createElement("h3");
  epTitle.textContent = "选择模型节点（同模式保护与同规格校验）";
  epHead.appendChild(epTitle);
  const epSelectedNote = document.createElement("span");
  epSelectedNote.className = "muted-note";
  epSelectedNote.textContent = "已选 0 个节点";
  epHead.appendChild(epSelectedNote);
  endpointBlock.appendChild(epHead);

  const epGrid = document.createElement("div");
  epGrid.className = "fl-ep-select-grid";
  endpointBlock.appendChild(epGrid);

  const epCompatNotice = document.createElement("p");
  epCompatNotice.className = "notice";
  epCompatNotice.hidden = true;
  endpointBlock.appendChild(epCompatNotice);

  const allowMixedWrap = document.createElement("label");
  allowMixedWrap.className = "checkbox-label";
  allowMixedWrap.hidden = true;
  const allowMixedCheckbox = document.createElement("input");
  allowMixedCheckbox.type = "checkbox";
  allowMixedCheckbox.id = "tk-allow-mixed";
  const allowMixedText = document.createElement("span");
  allowMixedText.textContent = "我已知晓口径可能不一致，显式允许同模式混用不同规格节点";
  allowMixedWrap.appendChild(allowMixedCheckbox);
  allowMixedWrap.appendChild(allowMixedText);
  endpointBlock.appendChild(allowMixedWrap);
  createCard.appendChild(endpointBlock);

  // Collapsible Advanced Parameters Disclosure (shows effective values + non-default count)
  const paramBlock = document.createElement("div");
  paramBlock.className = "fl-block";
  const paramDisclosure = document.createElement("details");
  paramDisclosure.className = "fl-disclosure";
  const paramSummary = document.createElement("summary");
  const paramSummaryTitle = document.createElement("span");
  paramSummaryTitle.textContent = "高级任务参数";
  const paramSummaryMeta = document.createElement("span");
  paramSummaryMeta.className = "muted-note";
  paramSummaryMeta.style.fontSize = "0.8rem";
  paramSummaryMeta.textContent = "抽帧 2s · FULL · 8 目标/批 · 0 项非默认";
  paramSummary.appendChild(paramSummaryTitle);
  paramSummary.appendChild(paramSummaryMeta);
  paramDisclosure.appendChild(paramSummary);

  const paramDisclosureBody = document.createElement("div");
  paramDisclosureBody.className = "fl-disclosure-body";

  const intervalInput = createNumberInput("tk-interval", { min: 1, max: 3600, step: 0.5, value: 2 });
  const tileModeSelect = createSelect(
    "tk-tile-mode",
    [
      ["FULL", "整图 (FULL · 1 视图)"],
      ["GRID_2X2", "2x2 切片 (GRID_2X2 · 4 视图)"],
      ["GRID_3X3", "3x3 切片 (GRID_3X3 · 9 视图)"],
    ],
    "FULL"
  );
  const tileOverlapInput = createNumberInput("tk-overlap", { min: 0, max: 0.4, step: 0.01, value: 0.15 });
  const batchSizeInput = createNumberInput("tk-batch-size", { min: 1, max: 200, step: 1, value: 8 });
  const coordSpaceSelect = createSelect(
    "tk-coord-space",
    [
      ["normalized", "归一化 0-1000 (normalized)"],
      ["pixels", "送图像素坐标 (pixels)"],
    ],
    "normalized"
  );
  const minBoxPxInput = createNumberInput("tk-min-box-px", { min: 0, max: 4096, step: 1, value: 8 });
  const maxBoxCovInput = createNumberInput("tk-max-box-cov", { min: 0, max: 1, step: "any", value: 0.95 });
  const fullTileCovInput = createNumberInput("tk-full-tile-cov", { min: 0, max: 1, step: 0.01, value: 0.95 });
  const nmsIouInput = createNumberInput("tk-nms-iou", { min: 0, max: 1, step: "any", value: 0.5 });
  const maxRetriesInput = createNumberInput("tk-max-retries", { min: 0, max: 10, step: 1, value: 2 });
  const cooldownInput = createNumberInput("tk-cooldown-sec", { min: 1, max: 3600, step: 1, value: 60 });

  const blankEnabledSelect = createSelect(
    "tk-blank-enabled",
    [
      ["true", "启用坏帧/纯色硬过滤"],
      ["false", "关闭坏帧过滤"],
    ],
    "true"
  );
  const dedupEnabledSelect = createSelect(
    "tk-dedup-enabled",
    [
      ["true", "启用 64 位 dHash 去重"],
      ["false", "关闭画面去重"],
    ],
    "true"
  );
  const dedupScopeSelect = createSelect(
    "tk-dedup-scope",
    [
      ["TASK", "仅当前任务内 (TASK)"],
      ["GLOBAL", "全局历史保留帧 (GLOBAL)"],
    ],
    "TASK"
  );
  const dedupHammingInput = createNumberInput("tk-dedup-hamming", { min: 0, max: 64, step: 1, value: 6 });

  const paramGrid = document.createElement("div");
  paramGrid.className = "fl-param-grid";
  paramGrid.appendChild(makeField("抽帧间隔 (秒)", intervalInput));
  paramGrid.appendChild(makeField("切片视图模式", tileModeSelect));
  paramGrid.appendChild(makeField("切片重叠比例", tileOverlapInput));
  paramGrid.appendChild(makeField("单批目标数", batchSizeInput));
  paramGrid.appendChild(makeField("坐标空间", coordSpaceSelect));
  paramGrid.appendChild(makeField("最小框边长 (px)", minBoxPxInput));
  paramGrid.appendChild(makeField("整图满框阈值", maxBoxCovInput));
  paramGrid.appendChild(makeField("单块满框阈值", fullTileCovInput, "设 0 可关闭单块满框过滤"));
  paramGrid.appendChild(makeField("跨块 NMS IoU", nmsIouInput));
  paramGrid.appendChild(makeField("单批最大重试", maxRetriesInput));
  paramGrid.appendChild(makeField("节点冷却 (秒)", cooldownInput));
  paramGrid.appendChild(makeField("坏帧硬过滤", blankEnabledSelect));
  paramGrid.appendChild(makeField("画面去重", dedupEnabledSelect));
  paramGrid.appendChild(makeField("去重范围", dedupScopeSelect));
  paramGrid.appendChild(makeField("去重汉明距离", dedupHammingInput));
  paramDisclosureBody.appendChild(paramGrid);
  paramDisclosure.appendChild(paramDisclosureBody);
  paramBlock.appendChild(paramDisclosure);
  createCard.appendChild(paramBlock);

  // --- Right Sticky Card: Draft Summary, Live Estimate & Create/Pre-check Actions ---
  const asideCard = document.createElement("aside");
  asideCard.className = "panel fl-tasks-aside";
  asideCard.setAttribute("aria-label", "预计用量与创建操作");
  workbench.appendChild(asideCard);

  const asideHead = document.createElement("div");
  asideHead.className = "fl-section-head";
  asideHead.style.marginBottom = "0";
  const asideTitle = document.createElement("h2");
  asideTitle.textContent = "预计用量与创建";
  const estBtn = document.createElement("button");
  estBtn.type = "button";
  estBtn.style.padding = "0.28rem 0.6rem";
  estBtn.style.fontSize = "0.82rem";
  estBtn.textContent = "立即估算";
  asideHead.appendChild(asideTitle);
  asideHead.appendChild(estBtn);
  asideCard.appendChild(asideHead);

  // Compact selected-input summary
  const summaryList = document.createElement("ul");
  summaryList.className = "fl-tasks-summary-list";
  const sumVideoVal = document.createElement("span");
  const sumTargetVal = document.createElement("span");
  const sumEndpointVal = document.createElement("span");
  for (const [labelText, valEl] of [
    ["视频来源", sumVideoVal],
    ["识别目标", sumTargetVal],
    ["模型节点", sumEndpointVal],
  ]) {
    const li = document.createElement("li");
    li.className = "fl-tasks-summary-row";
    const keySpan = document.createElement("span");
    keySpan.className = "fl-tasks-summary-key";
    keySpan.textContent = labelText;
    valEl.className = "fl-tasks-summary-val";
    valEl.textContent = "未选择";
    li.appendChild(keySpan);
    li.appendChild(valEl);
    summaryList.appendChild(li);
  }
  asideCard.appendChild(summaryList);

  const missingNotice = document.createElement("p");
  missingNotice.className = "notice";
  missingNotice.style.padding = "0.5rem 0.65rem";
  missingNotice.style.fontSize = "0.82rem";
  missingNotice.textContent = "请先选择视频来源、识别目标与模型节点。";
  asideCard.appendChild(missingNotice);

  // Estimate metrics (2x2 compact grid)
  const estStrip = document.createElement("div");
  estStrip.className = "fl-estimate-strip fl-tasks-est-grid";
  estStrip.style.padding = "0";
  estStrip.style.border = "none";
  estStrip.style.background = "transparent";
  const estVideoVal = document.createElement("strong");
  const estFrameVal = document.createElement("strong");
  const estPlanVal = document.createElement("strong");
  const estTotalVal = document.createElement("strong");
  for (const [label, el] of [
    ["预计原始帧数", estFrameVal],
    ["预计请求数", estTotalVal],
    ["扫描视频", estVideoVal],
    ["视图 × 按组批次", estPlanVal],
  ]) {
    const cell = document.createElement("div");
    cell.className = "fl-stat-card";
    const lbl = document.createElement("span");
    lbl.className = "fl-stat-label";
    lbl.textContent = label;
    el.className = "fl-stat-value";
    el.textContent = "—";
    cell.appendChild(lbl);
    cell.appendChild(el);
    estStrip.appendChild(cell);
  }
  asideCard.appendChild(estStrip);

  const estHint = document.createElement("p");
  estHint.className = "muted-note";
  estHint.style.fontSize = "0.8rem";
  estHint.textContent = "选择视频与目标后自动按分组精确估算；实际执行先经坏帧过滤与去重。";
  asideCard.appendChild(estHint);

  // Independent Actions: Create & Start, Create Only, Sample Pre-check
  const asideActions = document.createElement("div");
  asideActions.className = "fl-tasks-aside-actions";

  const createAndStartBtn = document.createElement("button");
  createAndStartBtn.type = "button";
  createAndStartBtn.className = "btn-primary";
  createAndStartBtn.textContent = "创建并立即启动";

  const createOnlyBtn = document.createElement("button");
  createOnlyBtn.type = "button";
  createOnlyBtn.textContent = "仅创建任务";

  const sampleRow = document.createElement("div");
  sampleRow.className = "fl-tasks-sample-row";
  const sampleLabel = document.createElement("label");
  sampleLabel.className = "inline-field";
  sampleLabel.style.fontSize = "0.82rem";
  const sampleSpan = document.createElement("span");
  sampleSpan.textContent = "试测帧数";
  const sampleCountInput = createNumberInput("tk-sample-count", { min: 1, max: 10, step: 1, value: 5 });
  sampleCountInput.setAttribute("aria-label", "小样试测帧数 (1-10)");
  sampleCountInput.style.width = "3.8rem";
  sampleCountInput.style.padding = "0.34rem 0.45rem";
  sampleCountInput.style.border = "1px solid var(--line)";
  sampleCountInput.style.borderRadius = "0.42rem";
  sampleLabel.appendChild(sampleSpan);
  sampleLabel.appendChild(sampleCountInput);
  const sampleTestBtn = document.createElement("button");
  sampleTestBtn.type = "button";
  sampleTestBtn.textContent = "小样试测（零写入正式库）";
  sampleRow.appendChild(sampleLabel);
  sampleRow.appendChild(sampleTestBtn);

  asideActions.appendChild(createAndStartBtn);
  asideActions.appendChild(createOnlyBtn);
  asideActions.appendChild(sampleRow);
  asideCard.appendChild(asideActions);

  // --- Card 2: Sample Test Drawer ---
  const sampleCard = document.createElement("section");
  sampleCard.className = "panel";
  sampleCard.hidden = true;
  root.appendChild(sampleCard);

  const sampleHead = document.createElement("div");
  sampleHead.className = "fl-section-head";
  const sampleTitle = document.createElement("h2");
  sampleTitle.textContent = "小样试测结果（隔离暂存，零写入业务表）";
  sampleHead.appendChild(sampleTitle);

  const sampleHeadRight = document.createElement("div");
  sampleHeadRight.className = "fl-action-row";
  const sampleShowFilteredLabel = document.createElement("label");
  sampleShowFilteredLabel.className = "checkbox-label";
  const sampleShowFiltered = document.createElement("input");
  sampleShowFiltered.type = "checkbox";
  const sampleShowFilteredText = document.createElement("span");
  sampleShowFilteredText.textContent = "显示被护栏过滤框";
  sampleShowFilteredLabel.appendChild(sampleShowFiltered);
  sampleShowFilteredLabel.appendChild(sampleShowFilteredText);
  const closeSampleBtn = document.createElement("button");
  closeSampleBtn.type = "button";
  closeSampleBtn.textContent = "关闭试测结果";
  sampleHeadRight.appendChild(sampleShowFilteredLabel);
  sampleHeadRight.appendChild(closeSampleBtn);
  sampleHead.appendChild(sampleHeadRight);
  sampleCard.appendChild(sampleHead);

  const sampleSummaryEl = document.createElement("p");
  sampleSummaryEl.className = "muted-note";
  sampleSummaryEl.style.marginBottom = "0.75rem";
  sampleCard.appendChild(sampleSummaryEl);

  const sampleStaleNotice = document.createElement("p");
  sampleStaleNotice.className = "notice";
  sampleStaleNotice.style.marginBottom = "0.75rem";
  sampleStaleNotice.textContent =
    "配置或素材已变更，当前展示的小样试测结果已过期，请重新执行小样试测后再作为依据。";
  sampleStaleNotice.hidden = true;
  sampleCard.appendChild(sampleStaleNotice);

  const sampleFrameStrip = document.createElement("div");
  sampleFrameStrip.className = "fl-sample-strip";
  sampleFrameStrip.style.marginBottom = "0.9rem";
  sampleCard.appendChild(sampleFrameStrip);

  const sampleDetailHost = document.createElement("div");
  sampleCard.appendChild(sampleDetailHost);

  // --- Card 3: Task History ---
  const historyCard = document.createElement("section");
  historyCard.className = "panel";
  root.appendChild(historyCard);
  jumpHistoryBtn.addEventListener("click", () => {
    if (typeof historyCard.scrollIntoView === "function") {
      historyCard.scrollIntoView({ behavior: "smooth", block: "start" });
    }
  });

  const historyHead = document.createElement("div");
  historyHead.className = "fl-section-head";
  const historyTitle = document.createElement("h2");
  historyTitle.textContent = "任务清单与历史记录";
  historyHead.appendChild(historyTitle);
  const refreshTasksBtn = document.createElement("button");
  refreshTasksBtn.type = "button";
  refreshTasksBtn.textContent = "刷新任务列表";
  historyHead.appendChild(refreshTasksBtn);
  historyCard.appendChild(historyHead);

  const historyTableWrap = document.createElement("div");
  historyTableWrap.className = "fl-table-scroll";
  const historyTable = document.createElement("table");
  historyTable.className = "data-table fl-history-table";
  const historyThead = document.createElement("thead");
  const headerRow = document.createElement("tr");
  for (const col of ["任务名称", "状态", "配置口径", "帧 / 批次进度", "预估请求", "创建时间", "操作"]) {
    const th = document.createElement("th");
    th.textContent = col;
    headerRow.appendChild(th);
  }
  historyThead.appendChild(headerRow);
  historyTable.appendChild(historyThead);
  const historyTbody = document.createElement("tbody");
  historyTable.appendChild(historyTbody);
  historyTableWrap.appendChild(historyTable);
  historyCard.appendChild(historyTableWrap);

  function setFormNotice(message, tone = "warn") {
    formNotice.textContent = message || "";
    formNotice.hidden = !message;
    if (tone === "danger") {
      formNotice.dataset.tone = "danger";
    } else if (tone === "info") {
      formNotice.dataset.tone = "info";
    } else {
      delete formNotice.dataset.tone;
    }
  }

  function getDefaultParamValues(settings) {
    const inf = settings?.inference_defaults || {};
    const bf = settings?.blank_filter || {};
    const dd = settings?.dedup || {};
    return {
      interval: Number(settings?.default_frame_interval_sec ?? 2.0),
      tile_mode: String(inf.tile_mode ?? "FULL"),
      tile_overlap: Number(inf.tile_overlap ?? 0.15),
      batch_size: Number(inf.batch_size ?? 8),
      coord_space: "normalized",
      min_box_px: Number(inf.min_box_px ?? 8),
      max_box_coverage: Number(inf.max_box_coverage ?? 0.95),
      full_tile_coverage: Number(inf.full_tile_coverage ?? 0.95),
      nms_iou: Number(inf.nms_iou ?? 0.5),
      max_retries: Number(inf.max_retries ?? 2),
      cooldown: Number(inf.endpoint_cooldown_sec ?? 60),
      blank_enabled: bf.enabled === false ? "false" : "true",
      dedup_enabled: dd.enabled === false ? "false" : "true",
      dedup_scope: dd.scope === "GLOBAL" ? "GLOBAL" : "TASK",
      dedup_hamming: Number(dd.max_hamming ?? 6),
    };
  }

  function syncSampleStaleBanner() {
    sampleStaleNotice.hidden = !(lastSampleData && sampleResultStale);
    sampleCard.dataset.stale = String(Boolean(lastSampleData && sampleResultStale));
  }

  function bumpSampleConfigGen() {
    sampleConfigGen += 1;
    if (lastSampleData) {
      sampleResultStale = true;
      syncSampleStaleBanner();
    }
  }

  function parseBatchSize() {
    const raw = String(batchSizeInput.value ?? "").trim();
    if (raw === "") {
      return { ok: false, message: "单批目标数不能为空，请输入 1–200 之间的整数。" };
    }
    const num = Number(raw);
    if (!Number.isFinite(num) || !Number.isInteger(num) || num < 1 || num > 200) {
      return { ok: false, message: "单批目标数必须是 1–200 之间的整数（不支持小数）。" };
    }
    return { ok: true, value: num };
  }

  function parseExclusiveUnitRange(inputEl, label) {
    const raw = String(inputEl.value ?? "").trim();
    if (raw === "") {
      return { ok: false, message: `${label} 不能为空，允许范围 > 0 且 <= 1。` };
    }
    const num = Number(raw);
    if (!Number.isFinite(num) || num <= 0 || num > 1) {
      return { ok: false, message: `${label} 必须大于 0 且不超过 1。` };
    }
    return { ok: true, value: num };
  }

  function syncParamInvalidAttributes() {
    const batchCheck = parseBatchSize();
    if (!batchCheck.ok) {
      batchSizeInput.setAttribute("aria-invalid", "true");
    } else {
      batchSizeInput.removeAttribute("aria-invalid");
    }
    const maxCovCheck = parseExclusiveUnitRange(maxBoxCovInput, "整图满框阈值");
    if (!maxCovCheck.ok) {
      maxBoxCovInput.setAttribute("aria-invalid", "true");
    } else {
      maxBoxCovInput.removeAttribute("aria-invalid");
    }
    const nmsCheck = parseExclusiveUnitRange(nmsIouInput, "跨块 NMS IoU");
    if (!nmsCheck.ok) {
      nmsIouInput.setAttribute("aria-invalid", "true");
    } else {
      nmsIouInput.removeAttribute("aria-invalid");
    }
    return { batchCheck, maxCovCheck, nmsCheck };
  }

  function validateTaskParameters({ focusOnError = false } = {}) {
    const { batchCheck, maxCovCheck, nmsCheck } = syncParamInvalidAttributes();
    const checks = [
      [batchCheck, batchSizeInput],
      [maxCovCheck, maxBoxCovInput],
      [nmsCheck, nmsIouInput],
    ];
    for (const [check, inputEl] of checks) {
      if (!check.ok) {
        if (focusOnError) {
          paramDisclosure.open = true;
          inputEl?.focus?.();
        }
        return { ok: false, message: check.message, inputEl };
      }
    }
    return {
      ok: true,
      values: {
        batchSize: batchCheck.value,
        maxBoxCoverage: maxCovCheck.value,
        nmsIou: nmsCheck.value,
      },
    };
  }

  function updateAdvancedParamsSummary() {
    const { batchCheck } = syncParamInvalidAttributes();
    const defs = getDefaultParamValues(settingsCache);
    let nonDefaultCount = 0;
    const numDiff = (inputEl, defVal) => Math.abs(Number(inputEl.value) - Number(defVal)) > 1e-6;
    if (numDiff(intervalInput, defs.interval)) nonDefaultCount += 1;
    if (tileModeSelect.value !== defs.tile_mode) nonDefaultCount += 1;
    if (numDiff(tileOverlapInput, defs.tile_overlap)) nonDefaultCount += 1;
    if (!batchCheck.ok || batchCheck.value !== defs.batch_size) nonDefaultCount += 1;
    if (coordSpaceSelect.value !== defs.coord_space) nonDefaultCount += 1;
    if (numDiff(minBoxPxInput, defs.min_box_px)) nonDefaultCount += 1;
    if (numDiff(maxBoxCovInput, defs.max_box_coverage)) nonDefaultCount += 1;
    if (numDiff(fullTileCovInput, defs.full_tile_coverage)) nonDefaultCount += 1;
    if (numDiff(nmsIouInput, defs.nms_iou)) nonDefaultCount += 1;
    if (numDiff(maxRetriesInput, defs.max_retries)) nonDefaultCount += 1;
    if (numDiff(cooldownInput, defs.cooldown)) nonDefaultCount += 1;
    if (blankEnabledSelect.value !== defs.blank_enabled) nonDefaultCount += 1;
    if (dedupEnabledSelect.value !== defs.dedup_enabled) nonDefaultCount += 1;
    if (dedupScopeSelect.value !== defs.dedup_scope) nonDefaultCount += 1;
    if (numDiff(dedupHammingInput, defs.dedup_hamming)) nonDefaultCount += 1;

    const effInterval = intervalInput.value || "2";
    const effTile = tileModeSelect.value || "FULL";
    const effBatch = batchCheck.ok ? `${batchCheck.value} 目标/批` : "批大小无效";
    const effCoord = coordSpaceSelect.value === "pixels" ? "pixels" : "normalized";
    paramSummaryMeta.textContent =
      `抽帧 ${effInterval}s · ${effTile} · ${effBatch} · ${effCoord} · ` +
      (nonDefaultCount > 0 ? `${nonDefaultCount} 项非默认` : "全部默认");
  }

  function applySettingsDefaults(settings) {
    if (!settings) {
      return;
    }
    const defs = getDefaultParamValues(settings);
    intervalInput.value = String(defs.interval);
    tileModeSelect.value = defs.tile_mode;
    tileOverlapInput.value = String(defs.tile_overlap);
    batchSizeInput.value = String(defs.batch_size);
    coordSpaceSelect.value = defs.coord_space;
    minBoxPxInput.value = String(defs.min_box_px);
    maxBoxCovInput.value = String(defs.max_box_coverage);
    fullTileCovInput.value = String(defs.full_tile_coverage);
    nmsIouInput.value = String(defs.nms_iou);
    maxRetriesInput.value = String(defs.max_retries);
    cooldownInput.value = String(defs.cooldown);
    blankEnabledSelect.value = defs.blank_enabled;
    dedupEnabledSelect.value = defs.dedup_enabled;
    dedupScopeSelect.value = defs.dedup_scope;
    dedupHammingInput.value = String(defs.dedup_hamming);
    updateAdvancedParamsSummary();
  }

  let lastEndpointComboKey = "";

  function getSelectedEndpoints() {
    return endpointsList.filter((ep) => selectedEndpointIds.has(ep.endpoint_id));
  }

  function updateEndpointCompatUI() {
    const selected = getSelectedEndpoints();
    const comboKey = selected
      .map((ep) => `${ep.endpoint_id}@${ep.config_version ?? ""}`)
      .sort()
      .join(",");
    if (comboKey !== lastEndpointComboKey) {
      lastEndpointComboKey = comboKey;
      allowMixedCheckbox.checked = false;
    }
    epSelectedNote.textContent = `已选 ${selected.length} 个节点`;
    const check = evaluateEndpointSelection(selected);
    if (!selected.length) {
      epCompatNotice.hidden = true;
      allowMixedWrap.hidden = true;
      allowMixedCheckbox.checked = false;
      return check;
    }
    if (check.crossMode) {
      epCompatNotice.hidden = false;
      epCompatNotice.dataset.tone = "danger";
      epCompatNotice.textContent = check.message;
      allowMixedWrap.hidden = true;
      allowMixedCheckbox.checked = false;
      return check;
    }
    if (check.mixedSpecs) {
      epCompatNotice.hidden = false;
      delete epCompatNotice.dataset.tone;
      epCompatNotice.textContent = check.message;
      allowMixedWrap.hidden = false;
      return check;
    }
    epCompatNotice.hidden = true;
    allowMixedWrap.hidden = true;
    allowMixedCheckbox.checked = false;
    return check;
  }

  function updateActionState() {
    const check = updateEndpointCompatUI();
    const hasVideos = selectedVideoPaths.length > 0;
    const hasTargets = selectedTargetIds.size > 0;
    const selectedEps = getSelectedEndpoints();
    const epReady =
      check.ok && !check.crossMode && (!check.mixedSpecs || allowMixedCheckbox.checked);
    const canRun = hasVideos && hasTargets && epReady;

    videoSelectedBadge.textContent = hasVideos
      ? `已选 ${selectedVideoPaths.length} 项视频/目录`
      : "未选择视频";

    sumVideoVal.textContent = hasVideos ? `已选 ${selectedVideoPaths.length} 项` : "未选择（必填）";
    sumVideoVal.dataset.missing = String(!hasVideos);
    delete sumVideoVal.dataset.error;

    sumTargetVal.textContent = hasTargets ? `已选 ${selectedTargetIds.size} 个` : "未选择（必填）";
    sumTargetVal.dataset.missing = String(!hasTargets);
    delete sumTargetVal.dataset.error;

    if (!selectedEps.length) {
      sumEndpointVal.textContent = "未选择（必填）";
      sumEndpointVal.dataset.missing = "true";
      delete sumEndpointVal.dataset.error;
    } else if (check.crossMode) {
      sumEndpointVal.textContent = `已选 ${selectedEps.length} 个（跨模式冲突）`;
      delete sumEndpointVal.dataset.missing;
      sumEndpointVal.dataset.error = "true";
    } else if (check.mixedSpecs && !allowMixedCheckbox.checked) {
      sumEndpointVal.textContent = `已选 ${selectedEps.length} 个（需确认混用）`;
      sumEndpointVal.dataset.missing = "true";
      delete sumEndpointVal.dataset.error;
    } else {
      sumEndpointVal.textContent = `已选 ${selectedEps.length} 个（${check.mode || "DETECTION"}）`;
      delete sumEndpointVal.dataset.missing;
      delete sumEndpointVal.dataset.error;
    }

    const missingItems = [];
    if (!hasVideos) missingItems.push("视频来源");
    if (!hasTargets) missingItems.push("识别目标");
    if (!selectedEps.length) {
      missingItems.push("模型节点");
    } else if (check.crossMode) {
      missingItems.push("解除跨模式冲突");
    } else if (check.mixedSpecs && !allowMixedCheckbox.checked) {
      missingItems.push("勾选允许混用不同规格节点");
    }
    if (missingItems.length > 0) {
      missingNotice.hidden = false;
      missingNotice.textContent = `还需补全：${missingItems.join("、")}`;
      if (check.crossMode) {
        missingNotice.dataset.tone = "danger";
      } else {
        delete missingNotice.dataset.tone;
      }
    } else {
      missingNotice.hidden = true;
    }

    sampleTestBtn.disabled = !canRun || runningSampleTest || submittingTask;
    createOnlyBtn.disabled = !canRun || submittingTask;
    createAndStartBtn.disabled = !canRun || submittingTask;
    estBtn.disabled = !(hasVideos && hasTargets);
  }

  function captureTargetSelectorFocus() {
    const active = document.activeElement;
    if (!isElementInside(targetGroupsHost, active)) {
      return null;
    }
    const kind = active.dataset?.focusKind ?? active.getAttribute?.("data-focus-kind") ?? "";
    const groupName = active.dataset?.groupName ?? active.getAttribute?.("data-group-name") ?? "";
    const targetId = active.dataset?.targetId ?? active.getAttribute?.("data-target-id") ?? "";
    if (!kind) {
      return null;
    }
    return { kind, groupName, targetId };
  }

  function restoreTargetSelectorFocus(spec) {
    if (!spec) {
      return;
    }
    const nodes = [
      ...targetGroupsHost.querySelectorAll("input"),
      ...targetGroupsHost.querySelectorAll("button"),
    ];
    const getKind = (el) => el.dataset?.focusKind ?? el.getAttribute?.("data-focus-kind") ?? "";
    const getGroup = (el) => el.dataset?.groupName ?? el.getAttribute?.("data-group-name") ?? "";
    const getTarget = (el) => el.dataset?.targetId ?? el.getAttribute?.("data-target-id") ?? "";
    const match = nodes.find((el) => {
      if (getKind(el) !== spec.kind) {
        return false;
      }
      if (spec.kind === "target-check") {
        return getTarget(el) === spec.targetId;
      }
      return getGroup(el) === spec.groupName;
    });
    match?.focus?.();
  }

  function renderTargetsSelector() {
    const focusSpec = captureTargetSelectorFocus();
    targetGroupsHost.replaceChildren();
    const batchCheck = parseBatchSize();
    const batchSize = batchCheck.ok ? batchCheck.value : null;
    const query = targetSearchText.trim().toLowerCase();

    const activeTargets = targetsList.filter((t) => !t.archived);
    const activeTargetIds = new Set(activeTargets.map((t) => String(t.target_id)));
    let prunedSelection = false;
    for (const id of [...selectedTargetIds]) {
      if (!activeTargetIds.has(String(id))) {
        selectedTargetIds.delete(id);
        prunedSelection = true;
      }
    }
    if (prunedSelection) {
      bumpSampleConfigGen();
      scheduleEstimate();
    }
    const groupMap = new Map();
    for (const target of activeTargets) {
      const grp = target.group_name || "默认分组";
      if (!groupMap.has(grp)) {
        groupMap.set(grp, []);
      }
      groupMap.get(grp).push(target);
    }

    let selectedGroupCount = 0;
    let totalBatches = 0;
    for (const items of groupMap.values()) {
      const selInGroup = items.filter((t) => selectedTargetIds.has(t.target_id)).length;
      if (selInGroup > 0) {
        selectedGroupCount += 1;
        if (batchSize !== null) {
          totalBatches += Math.ceil(selInGroup / batchSize);
        }
      }
    }
    const batchDisplay = batchSize !== null ? String(totalBatches) : "—";
    targetSummary.textContent =
      `已选 ${selectedTargetIds.size} / ${activeTargets.length} 个目标` +
      `（${selectedGroupCount} 个分组，预计 ${batchDisplay} 批/视图）`;

    if (!activeTargets.length) {
      const empty = document.createElement("p");
      empty.className = "muted-note";
      empty.textContent = "对象库暂无未归档目标，请先在“对象库”页面新增或导入目标。";
      targetGroupsHost.appendChild(empty);
      return;
    }

    const sortedGroups = [...groupMap.entries()].sort((a, b) => a[0].localeCompare(b[0], "zh-CN"));
    let shownGroups = 0;

    for (const [groupName, members] of sortedGroups) {
      const filteredMembers = query
        ? members.filter(
            (t) =>
              t.name.toLowerCase().includes(query) ||
              groupName.toLowerCase().includes(query) ||
              (t.description || "").toLowerCase().includes(query)
          )
        : members;
      if (!filteredMembers.length) {
        continue;
      }
      shownGroups += 1;

      const selectedInGroup = members.filter((t) => selectedTargetIds.has(t.target_id)).length;
      const box = document.createElement("div");
      box.className = "fl-group-item";

      const header = document.createElement("div");
      header.className = "fl-group-header";

      const left = document.createElement("label");
      left.className = "checkbox-label";
      left.style.color = "inherit";
      const grpCheck = document.createElement("input");
      grpCheck.type = "checkbox";
      grpCheck.dataset.focusKind = "group-check";
      grpCheck.dataset.groupName = groupName;
      grpCheck.setAttribute("data-focus-kind", "group-check");
      grpCheck.setAttribute("data-group-name", groupName);
      grpCheck.checked = selectedInGroup === members.length && members.length > 0;
      grpCheck.indeterminate = selectedInGroup > 0 && selectedInGroup < members.length;
      grpCheck.addEventListener("change", () => {
        for (const member of members) {
          if (grpCheck.checked) {
            selectedTargetIds.add(member.target_id);
          } else {
            selectedTargetIds.delete(member.target_id);
          }
        }
        bumpSampleConfigGen();
        renderTargetsSelector();
        scheduleEstimate();
        updateActionState();
      });

      const grpTitle = document.createElement("strong");
      grpTitle.textContent = groupName;
      const grpMeta = document.createElement("span");
      grpMeta.className = "muted-note";
      const groupBatchDisplay =
        batchSize === null
          ? "—"
          : String(selectedInGroup > 0 ? Math.ceil(selectedInGroup / batchSize) : 0);
      grpMeta.textContent = `（已选 ${selectedInGroup}/${members.length}，${groupBatchDisplay} 批）`;
      left.appendChild(grpCheck);
      left.appendChild(grpTitle);
      left.appendChild(grpMeta);
      header.appendChild(left);

      const isExpanded = expandedGroups.has(groupName) || Boolean(query);
      const toggleBtn = document.createElement("button");
      toggleBtn.type = "button";
      toggleBtn.dataset.focusKind = "group-toggle";
      toggleBtn.dataset.groupName = groupName;
      toggleBtn.setAttribute("data-focus-kind", "group-toggle");
      toggleBtn.setAttribute("data-group-name", groupName);
      toggleBtn.style.padding = "0.2rem 0.55rem";
      toggleBtn.style.fontSize = "0.8rem";
      toggleBtn.textContent = isExpanded ? "收起" : "展开";
      toggleBtn.addEventListener("click", () => {
        if (expandedGroups.has(groupName)) {
          expandedGroups.delete(groupName);
        } else {
          expandedGroups.add(groupName);
        }
        renderTargetsSelector();
      });
      header.appendChild(toggleBtn);
      box.appendChild(header);

      if (isExpanded) {
        const grid = document.createElement("div");
        grid.className = "fl-group-members";
        for (const member of filteredMembers) {
          const itemLabel = document.createElement("label");
          itemLabel.className = "checkbox-label";
          itemLabel.style.color = "inherit";
          itemLabel.title = member.description || member.name;
          const cb = document.createElement("input");
          cb.type = "checkbox";
          cb.dataset.focusKind = "target-check";
          cb.dataset.targetId = String(member.target_id);
          cb.setAttribute("data-focus-kind", "target-check");
          cb.setAttribute("data-target-id", String(member.target_id));
          cb.checked = selectedTargetIds.has(member.target_id);
          cb.addEventListener("change", () => {
            if (cb.checked) {
              selectedTargetIds.add(member.target_id);
            } else {
              selectedTargetIds.delete(member.target_id);
            }
            bumpSampleConfigGen();
            renderTargetsSelector();
            scheduleEstimate();
            updateActionState();
          });
          const txt = document.createElement("span");
          txt.textContent = member.name;
          itemLabel.appendChild(cb);
          itemLabel.appendChild(txt);
          grid.appendChild(itemLabel);
        }
        box.appendChild(grid);
      }

      targetGroupsHost.appendChild(box);
    }

    if (!shownGroups) {
      const noMatch = document.createElement("p");
      noMatch.className = "muted-note";
      noMatch.textContent = "没有匹配筛选条件的目标对象。";
      targetGroupsHost.appendChild(noMatch);
    }

    restoreTargetSelectorFocus(focusSpec);
  }

  function renderEndpointsSelector() {
    epGrid.replaceChildren();
    const usable = endpointsList.filter((ep) => ep.enabled && !ep.archived);
    let prunedEndpoints = false;
    for (const id of [...selectedEndpointIds]) {
      if (!usable.some((ep) => ep.endpoint_id === id)) {
        selectedEndpointIds.delete(id);
        prunedEndpoints = true;
      }
    }
    if (prunedEndpoints) {
      bumpSampleConfigGen();
    }
    if (!usable.length) {
      const empty = document.createElement("p");
      empty.className = "muted-note";
      empty.textContent = "暂无已启用的模型节点，请先在“设置”页添加并启用节点。";
      epGrid.appendChild(empty);
      updateActionState();
      return;
    }

    for (const ep of usable) {
      const card = document.createElement("label");
      card.className = "fl-ep-card";
      const isSelected = selectedEndpointIds.has(ep.endpoint_id);
      card.dataset.selected = String(isSelected);

      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.checked = isSelected;
      cb.addEventListener("change", () => {
        if (cb.checked) {
          selectedEndpointIds.add(ep.endpoint_id);
        } else {
          selectedEndpointIds.delete(ep.endpoint_id);
        }
        card.dataset.selected = String(cb.checked);
        bumpSampleConfigGen();
        updateActionState();
      });
      card.appendChild(cb);

      const info = document.createElement("div");
      info.style.display = "grid";
      info.style.gap = "0.22rem";

      const titleRow = document.createElement("div");
      titleRow.className = "fl-action-row";
      const nameEl = document.createElement("strong");
      nameEl.textContent = ep.name;
      titleRow.appendChild(nameEl);
      titleRow.appendChild(makeBadge(ep.mode, ep.mode === "DETECTION" ? "ok" : "info"));
      info.appendChild(titleRow);

      const meta = document.createElement("span");
      meta.className = "fl-ep-meta";
      meta.textContent =
        `${ep.model} · ${ep.parser_profile} · 并发 ${ep.max_concurrency} · ` +
        `边长 ${ep.max_image_edge || "原尺寸"} · v${ep.config_version}`;
      info.appendChild(meta);

      card.appendChild(info);
      epGrid.appendChild(card);
    }
    updateActionState();
  }

  function buildTaskPayloadBase(validatedValues = null) {
    const baseBlank = settingsCache?.blank_filter || {};
    const baseDedup = settingsCache?.dedup || {};
    const maxHamming = Math.max(
      0,
      Math.min(
        64,
        Math.round(Number(dedupHammingInput.value === "" ? 6 : dedupHammingInput.value))
      )
    );
    const batchCheck = validatedValues?.batchSize ?? parseBatchSize().value ?? 8;
    const maxBoxCoverage =
      validatedValues?.maxBoxCoverage ??
      Number(
        maxBoxCovInput.value === ""
          ? (settingsCache?.inference_defaults?.max_box_coverage ?? 0.95)
          : maxBoxCovInput.value
      );
    const nmsIou =
      validatedValues?.nmsIou ??
      Number(
        nmsIouInput.value === ""
          ? (settingsCache?.inference_defaults?.nms_iou ?? 0.5)
          : nmsIouInput.value
      );
    return {
      video_paths: [...selectedVideoPaths],
      target_ids: [...selectedTargetIds],
      endpoint_ids: [...selectedEndpointIds],
      frame_interval_sec: Number(intervalInput.value || 2),
      tile_mode: tileModeSelect.value,
      tile_overlap: Number(tileOverlapInput.value === "" ? 0.15 : tileOverlapInput.value),
      batch_size: batchCheck,
      allow_mixed_endpoints: Boolean(allowMixedCheckbox.checked),
      coord_space: coordSpaceSelect.value,
      blank_filter: {
        ...baseBlank,
        enabled: blankEnabledSelect.value === "true",
      },
      dedup: {
        ...baseDedup,
        enabled: dedupEnabledSelect.value === "true",
        scope: dedupScopeSelect.value,
        preset: deriveDedupPreset(maxHamming),
        max_hamming: maxHamming,
      },
      guardrails: {
        min_box_px: Number(
          minBoxPxInput.value === ""
            ? (settingsCache?.inference_defaults?.min_box_px ?? 8)
            : minBoxPxInput.value
        ),
        max_box_coverage: maxBoxCoverage,
        full_tile_coverage: Number(
          fullTileCovInput.value === ""
            ? (settingsCache?.inference_defaults?.full_tile_coverage ?? 0.95)
            : fullTileCovInput.value
        ),
        nms_iou: nmsIou,
      },
      max_retries: Math.max(
        0,
        Math.round(Number(maxRetriesInput.value === "" ? 2 : maxRetriesInput.value))
      ),
      endpoint_cooldown_sec: Math.max(1, Math.round(Number(cooldownInput.value || 60))),
    };
  }

  function clearEstimateTimer() {
    if (estimateTimer !== null) {
      window.clearTimeout(estimateTimer);
      estimateTimer = null;
    }
  }

  function markEstimateStale(message = "参数或素材已变更，等待重新估算...") {
    estVideoVal.textContent = "—";
    estFrameVal.textContent = "—";
    estPlanVal.textContent = "—";
    estTotalVal.textContent = "—";
    estHint.textContent = message;
  }

  function resetEstimateDisplay() {
    markEstimateStale("请先勾选服务器视频和至少 1 个目标对象。");
  }

  async function runEstimate() {
    clearEstimateTimer();
    const reqId = ++estimateSeq;
    if (!selectedVideoPaths.length || !selectedTargetIds.size) {
      resetEstimateDisplay();
      return;
    }
    const batchCheck = parseBatchSize();
    if (!batchCheck.ok) {
      batchSizeInput.setAttribute("aria-invalid", "true");
      markEstimateStale(batchCheck.message);
      return;
    }
    batchSizeInput.removeAttribute("aria-invalid");

    markEstimateStale("正在探测视频时长并按分组计算批次...");
    try {
      const data = await apiFetch("/api/tasks/estimate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          video_paths: [...selectedVideoPaths],
          target_ids: [...selectedTargetIds],
          frame_interval_sec: Number(intervalInput.value || 2),
          tile_mode: tileModeSelect.value,
          batch_size: batchCheck.value,
        }),
      });
      if (destroyed || reqId !== estimateSeq) {
        return;
      }
      estVideoVal.textContent = `${data.probed_video_count}/${data.video_count}`;
      estFrameVal.textContent = `${data.estimated_raw_frames} 帧`;
      estPlanVal.textContent = `${data.views_per_frame} x ${data.batches_per_view} 批`;
      estTotalVal.textContent = `${data.estimated_requests} 次`;
      const failedCount = Array.isArray(data.failed_probe_paths)
        ? data.failed_probe_paths.length
        : 0;
      estHint.textContent =
        `${data.target_count} 个目标分布于 ${data.group_count} 个分组，` +
        `每保留帧 ${data.requests_per_frame} 次基础请求。` +
        (failedCount ? `（${failedCount} 个文件探测失败，将在预处理中隔离）` : "");
    } catch (error) {
      if (destroyed || reqId !== estimateSeq) {
        return;
      }
      markEstimateStale(`估算失败: ${error.message}`);
    }
  }

  function scheduleEstimate() {
    clearEstimateTimer();
    estimateSeq += 1;
    if (!selectedVideoPaths.length || !selectedTargetIds.size) {
      resetEstimateDisplay();
      return;
    }
    const batchCheck = parseBatchSize();
    if (!batchCheck.ok) {
      batchSizeInput.setAttribute("aria-invalid", "true");
      markEstimateStale(batchCheck.message);
      return;
    }
    markEstimateStale("参数或素材已变更，等待重新估算...");
    estimateTimer = window.setTimeout(() => {
      estimateTimer = null;
      runEstimate();
    }, 350);
  }

  function renderSampleResults() {
    const activeInStrip = isElementInside(sampleFrameStrip, document.activeElement);
    const prevSampleIdxFocus = activeInStrip
      ? (document.activeElement.dataset?.sampleIdx ??
          document.activeElement.getAttribute?.("data-sample-idx") ??
          null)
      : null;

    sampleFrameStrip.replaceChildren();
    sampleDetailHost.replaceChildren();

    if (!lastSampleData) {
      sampleResultStale = false;
      syncSampleStaleBanner();
      sampleCard.hidden = true;
      return;
    }

    sampleCard.hidden = false;
    syncSampleStaleBanner();
    const frames = Array.isArray(lastSampleData.frames) ? lastSampleData.frames : [];
    sampleSummaryEl.textContent =
      `已抽样 ${lastSampleData.extracted_count} 帧（保留 ${lastSampleData.retained_count} 帧 · ` +
      `坏帧拦截 ${lastSampleData.skipped_blank_count} 帧 · 模式 ${lastSampleData.mode} · ` +
      `切片 ${lastSampleData.tile_mode} · ${lastSampleData.batches_per_view} 批/视图）。`;

    if (!frames.length) {
      const empty = document.createElement("p");
      empty.className = "muted-note";
      empty.textContent = "小样试测未提取到任何有效帧。";
      sampleDetailHost.appendChild(empty);
      return;
    }

    if (selectedSampleIdx >= frames.length) {
      selectedSampleIdx = 0;
    }

    let focusedStripBtn = null;
    frames.forEach((frame, idx) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "fl-sample-btn";
      btn.dataset.sampleIdx = String(idx);
      btn.setAttribute("data-sample-idx", String(idx));
      if (idx === selectedSampleIdx) {
        btn.setAttribute("aria-current", "true");
      }
      const statusText =
        frame.preprocess_status === "SKIPPED_BLANK"
          ? "坏帧跳过"
          : frame.preprocess_status === "EXTRACT_FAILED"
            ? "抽帧失败"
            : "保留";
      btn.textContent = `#${idx + 1} [${statusText}] ${formatPtsMs(frame.actual_pts_ms)}`;
      btn.addEventListener("click", () => {
        selectedSampleIdx = idx;
        renderSampleResults();
        const nextBtn = sampleFrameStrip
          .querySelectorAll("button")
          .find(
            (b) => (b.dataset?.sampleIdx ?? b.getAttribute?.("data-sample-idx")) === String(idx)
          );
        nextBtn?.focus?.();
      });
      if (prevSampleIdxFocus !== null && String(idx) === String(prevSampleIdxFocus)) {
        focusedStripBtn = btn;
      }
      sampleFrameStrip.appendChild(btn);
    });
    if (focusedStripBtn) {
      focusedStripBtn?.focus?.();
    }

    const activeFrame = frames[selectedSampleIdx];
    const metaLine = document.createElement("p");
    metaLine.className = "muted-note frame-meta-line";
    metaLine.textContent =
      `来源: ${activeFrame.source_path} | 落盘尺寸: ${activeFrame.width}x${activeFrame.height} | ` +
      `目标时刻: ${activeFrame.target_t_ms} ms | 实测 PTS: ${formatPtsMs(activeFrame.actual_pts_ms)} | ` +
      `预处理状态: ${activeFrame.preprocess_status}`;
    sampleDetailHost.appendChild(metaLine);

    if (activeFrame.preprocess_status === "SKIPPED_BLANK") {
      const notice = document.createElement("p");
      notice.className = "notice";
      const bm = activeFrame.blank_metrics || {};
      notice.textContent =
        `该帧被坏帧过滤拦截（未调用模型）：原因 ${(bm.reasons || []).join(", ") || "BLANK"} · ` +
        `均值 ${bm.luma_mean ?? "—"} · 标准差 ${bm.luma_std ?? "—"} · ` +
        `动态范围 ${bm.luma_range ?? "—"} · 分块最大标准差 ${bm.max_block_std ?? "—"}`;
      sampleDetailHost.appendChild(notice);
      if (activeFrame.image_url) {
        const img = document.createElement("img");
        img.src = activeFrame.image_url;
        img.alt = activeFrame.file_name || "坏帧预览";
        img.style.maxWidth = "26rem";
        img.style.marginTop = "0.75rem";
        img.style.border = "1px solid var(--line)";
        img.style.borderRadius = "0.45rem";
        sampleDetailHost.appendChild(img);
      }
      return;
    }

    if (activeFrame.preprocess_status !== "RETAINED") {
      const err = document.createElement("p");
      err.className = "notice";
      err.dataset.tone = "danger";
      err.textContent = activeFrame.error_message || "该帧抽取失败";
      sampleDetailHost.appendChild(err);
      return;
    }

    const epResults = Array.isArray(activeFrame.endpoint_results)
      ? activeFrame.endpoint_results
      : [];
    const grid = document.createElement("div");
    grid.className = "fl-sample-grid";

    for (const epRes of epResults) {
      const card = document.createElement("article");
      card.className = "fl-sample-card";

      const head = document.createElement("div");
      head.className = "fl-section-head";
      head.style.marginBottom = "0";
      const title = document.createElement("strong");
      title.textContent = `${epRes.endpoint_name} (${epRes.model})`;
      head.appendChild(title);
      head.appendChild(
        makeBadge(
          epRes.ok ? `成功 · ${epRes.latency_ms} ms` : `失败: ${epRes.error_code || "ERROR"}`,
          epRes.ok ? "ok" : "danger"
        )
      );
      card.appendChild(head);

      if (!epRes.ok && epRes.error_message) {
        const errP = document.createElement("p");
        errP.className = "notice";
        errP.dataset.tone = "danger";
        errP.textContent = epRes.error_message;
        card.appendChild(errP);
      }

      const viewerHost = document.createElement("div");
      renderBboxViewer(
        viewerHost,
        {
          file_name: activeFrame.file_name,
          width: activeFrame.width,
          height: activeFrame.height,
          detections: epRes.detections || [],
        },
        {
          imageUrl: activeFrame.image_url,
          showFiltered: sampleShowFiltered.checked,
        }
      );
      card.appendChild(viewerHost);

      const countsNote = document.createElement("p");
      countsNote.className = "muted-note";
      countsNote.textContent =
        `有效框 ${(epRes.valid_detections || []).length} · ` +
        `被滤框 ${(epRes.filtered_detections || []).length} · ` +
        `命中目标 ${epRes.hit_target_count ?? 0}`;
      card.appendChild(countsNote);

      const judgments = Array.isArray(epRes.judgments) ? epRes.judgments : [];
      if (judgments.length) {
        const table = document.createElement("table");
        table.className = "data-table fl-sample-judgment-table";
        const tbody = document.createElement("tbody");
        for (const item of judgments) {
          const tr = document.createElement("tr");
          const tdName = document.createElement("td");
          tdName.textContent = item.name;
          const tdState = document.createElement("td");
          const pill = document.createElement("span");
          pill.className = "label-pill";
          pill.dataset.state = item.status;
          pill.textContent = formatTargetLabel(item);
          tdState.appendChild(pill);
          const tdReason = document.createElement("td");
          tdReason.textContent = item.reasons?.length ? item.reasons.join("; ") : "—";
          tr.appendChild(tdName);
          tr.appendChild(tdState);
          tr.appendChild(tdReason);
          tbody.appendChild(tr);
        }
        table.appendChild(tbody);
        card.appendChild(table);
      }

      const rawLabel = document.createElement("span");
      rawLabel.className = "fl-stat-label";
      rawLabel.textContent = "模型原始输出（纯文本转义）";
      card.appendChild(rawLabel);

      const rawPre = document.createElement("pre");
      rawPre.className = "fl-raw-pre";
      rawPre.textContent = epRes.raw_text || "(空响应)";
      card.appendChild(rawPre);

      grid.appendChild(card);
    }

    sampleDetailHost.appendChild(grid);
  }

  async function runSampleTest() {
    if (submittingTask) {
      return;
    }
    setFormNotice("");
    const validation = validateTaskParameters({ focusOnError: true });
    if (!validation.ok) {
      setFormNotice(validation.message, "danger");
      showToast(validation.message, "error");
      return;
    }
    const base = buildTaskPayloadBase(validation.values);
    const sampleCount = Math.max(1, Math.min(10, Math.round(Number(sampleCountInput.value || 5))));
    const seq = ++sampleTestSeq;
    const configGenAtStart = sampleConfigGen;
    runningSampleTest = true;
    sampleTestBtn.textContent = "正在执行小样试测...";
    updateActionState();
    try {
      const data = await apiFetch("/api/tasks/sample-test", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          video_paths: base.video_paths,
          target_ids: base.target_ids,
          endpoint_ids: base.endpoint_ids,
          frame_interval_sec: base.frame_interval_sec,
          sample_count: sampleCount,
          tile_mode: base.tile_mode,
          tile_overlap: base.tile_overlap,
          batch_size: base.batch_size,
          allow_mixed_endpoints: base.allow_mixed_endpoints,
          coord_space: base.coord_space,
          blank_filter: base.blank_filter,
          guardrails: base.guardrails,
        }),
      });
      if (destroyed || seq !== sampleTestSeq) {
        return;
      }
      if (configGenAtStart !== sampleConfigGen) {
        if (lastSampleData) {
          sampleResultStale = true;
          syncSampleStaleBanner();
        }
        setFormNotice("任务配置或素材在试测期间已变更，已忽略旧小样结果，请重新试测。", "warn");
        showToast("配置已变更，已丢弃过期小样试测结果", "warning");
        return;
      }
      sampleResultStale = false;
      lastSampleData = data;
      const sampleFrames = Array.isArray(data?.frames) ? data.frames : [];
      const firstRetainedIdx = sampleFrames.findIndex((f) => f.preprocess_status === "RETAINED");
      selectedSampleIdx = firstRetainedIdx >= 0 ? firstRetainedIdx : 0;
      renderSampleResults();
      showToast(`小样试测完成：共 ${data.extracted_count} 帧`, "success");
    } catch (error) {
      if (destroyed || seq !== sampleTestSeq) {
        return;
      }
      if (configGenAtStart !== sampleConfigGen) {
        return;
      }
      lastSampleData = null;
      sampleResultStale = false;
      renderSampleResults();
      setFormNotice(error.message || "小样试测失败", "danger");
      showToast(error.message || "小样试测失败", "error");
    } finally {
      if (seq === sampleTestSeq) {
        runningSampleTest = false;
        sampleTestBtn.textContent = "小样试测（零写入正式库）";
        if (!destroyed) {
          updateActionState();
          if (isFocusDropped()) {
            const targetFocus = !sampleTestBtn.disabled ? sampleTestBtn : closeSampleBtn;
            targetFocus?.focus?.();
          }
        }
      }
    }
  }

  async function submitCreateTask(autoStart) {
    if (submittingTask) {
      return;
    }
    setFormNotice("");
    const validation = validateTaskParameters({ focusOnError: true });
    if (!validation.ok) {
      setFormNotice(validation.message, "danger");
      showToast(validation.message, "error");
      return;
    }
    const triggerBtn = autoStart ? createAndStartBtn : createOnlyBtn;
    const taskName =
      nameInput.value.trim() || `批处理任务 ${new Date().toISOString().slice(0, 16).replace("T", " ")}`;
    const payload = {
      name: taskName,
      auto_start: Boolean(autoStart),
      ...buildTaskPayloadBase(validation.values),
    };

    submittingTask = true;
    updateActionState();
    let navigatedWorkspace = false;
    try {
      const created = await apiFetch("/api/tasks", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (destroyed) {
        return;
      }
      if (Array.isArray(created.warnings) && created.warnings.length) {
        showToast(created.warnings.join("；"), "warning");
      }
      if (autoStart) {
        if (created.started === false || created.start_error) {
          const rawStartErr = created.start_error;
          const errMsg =
            (rawStartErr && typeof rawStartErr === "object"
              ? rawStartErr.message || rawStartErr.detail || rawStartErr.error_code
              : rawStartErr) || "未能自动启动（可能存在运行中任务或处于停服保护）";
          setFormNotice(`任务“${created.name}”已创建（待启动），但自动启动失败：${errMsg}`, "warn");
          showToast(`任务已创建，但启动失败：${errMsg}`, "warning");
        } else {
          showToast(`任务“${created.name}”已创建并启动`, "success");
          if (openWorkspace) {
            navigatedWorkspace = true;
            openWorkspace(created.task_id);
          }
        }
      } else {
        showToast(`任务“${created.name}”已创建（待启动）`, "success");
      }
      await loadTasksOnly();
    } catch (error) {
      if (!destroyed) {
        setFormNotice(error.message || "创建任务失败", "danger");
        showToast(error.message || "创建任务失败", "error");
      }
    } finally {
      submittingTask = false;
      if (!destroyed) {
        updateActionState();
        if (!navigatedWorkspace && isFocusDropped()) {
          const targetFocus = !triggerBtn.disabled ? triggerBtn : nameInput;
          targetFocus?.focus?.();
        }
      }
    }
  }

  function renderTaskHistory() {
    historyTbody.replaceChildren();
    jumpHistoryBtn.hidden = tasksList.length === 0;
    jumpHistoryBtn.textContent = `已有 ${tasksList.length} 个任务`;
    if (!tasksList.length) {
      const row = document.createElement("tr");
      const cell = document.createElement("td");
      cell.colSpan = 7;
      cell.className = "muted-note";
      cell.textContent = "暂无已创建任务。";
      row.appendChild(cell);
      historyTbody.appendChild(row);
      return;
    }

    for (const task of tasksList) {
      const row = document.createElement("tr");

      const nameTd = document.createElement("td");
      const nameLink = document.createElement("button");
      nameLink.type = "button";
      nameLink.className = "fl-task-name-link";
      nameLink.textContent = task.name;
      nameLink.title = "点击进入任务工作区";
      nameLink.addEventListener("click", () => {
        if (openWorkspace) {
          openWorkspace(task.task_id);
        }
      });
      const idNote = document.createElement("div");
      idNote.className = "fl-ep-meta";
      idNote.textContent = task.task_id;
      nameTd.appendChild(nameLink);
      nameTd.appendChild(idNote);
      row.appendChild(nameTd);

      const statusTd = document.createElement("td");
      const [statusText, statusTone] = STATUS_LABELS[task.status] || [task.status, "default"];
      statusTd.appendChild(makeBadge(statusText, statusTone));
      if (task.pause_reason) {
        const reasonEl = document.createElement("div");
        reasonEl.className = "fl-ep-meta";
        reasonEl.textContent = task.pause_reason;
        statusTd.appendChild(reasonEl);
      }
      row.appendChild(statusTd);

      const snap = task.snapshot || {};
      const cfgTd = document.createElement("td");
      cfgTd.textContent =
        `${snap.mode || "DETECTION"} · ${snap.tile_mode || "FULL"} · ` +
        `${(snap.targets || []).length} 目标 · v${snap.plan_version || 1}`;
      row.appendChild(cfgTd);

      const frames = task.counts?.frames || {};
      const batches = task.counts?.batches || {};
      const progTd = document.createElement("td");
      progTd.textContent =
        `保留 ${frames.RETAINED ?? 0} 帧（坏帧 ${frames.SKIPPED_BLANK ?? 0} / 去重 ${frames.DUPLICATE ?? 0}）· ` +
        `批次 ${batches.SUCCEEDED ?? 0}/${batches.TOTAL ?? 0}`;
      row.appendChild(progTd);

      const estTd = document.createElement("td");
      estTd.textContent = `${task.estimated_requests ?? 0}`;
      row.appendChild(estTd);

      const timeTd = document.createElement("td");
      timeTd.textContent = formatIsoTime(task.created_at);
      row.appendChild(timeTd);

      const opsTd = document.createElement("td");
      const ops = document.createElement("div");
      ops.className = "fl-action-row";

      const openBtn = document.createElement("button");
      openBtn.type = "button";
      openBtn.style.padding = "0.3rem 0.6rem";
      openBtn.style.fontSize = "0.82rem";
      openBtn.textContent = "打开工作区";
      openBtn.addEventListener("click", () => {
        if (openWorkspace) {
          openWorkspace(task.task_id);
        }
      });
      ops.appendChild(openBtn);

      const isRowBusy = busyTaskRowIds.has(task.task_id);
      if (task.status === "QUEUED" || task.status === "PAUSED") {
        const runBtn = document.createElement("button");
        runBtn.type = "button";
        runBtn.style.padding = "0.3rem 0.6rem";
        runBtn.style.fontSize = "0.82rem";
        runBtn.textContent = task.status === "QUEUED" ? "启动" : "继续";
        runBtn.disabled = isRowBusy;
        runBtn.addEventListener("click", async () => {
          if (busyTaskRowIds.has(task.task_id)) {
            return;
          }
          const action = task.status === "QUEUED" ? "start" : "resume";
          const actionLabel = runBtn.textContent;
          busyTaskRowIds.add(task.task_id);
          runBtn.disabled = true;
          try {
            await apiFetch(`/api/tasks/${encodeURIComponent(task.task_id)}/${action}`, {
              method: "POST",
            });
            if (destroyed) {
              return;
            }
            showToast(`任务“${task.name}”已${actionLabel}`, "success");
            if (openWorkspace) {
              openWorkspace(task.task_id);
            } else {
              await loadTasksOnly();
            }
          } catch (err) {
            if (!destroyed) {
              showToast(err.message || "启动任务失败", "error");
            }
          } finally {
            busyTaskRowIds.delete(task.task_id);
            if (!destroyed) {
              renderTaskHistory();
            }
          }
        });
        ops.appendChild(runBtn);
      }

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "danger";
      delBtn.style.padding = "0.3rem 0.6rem";
      delBtn.style.fontSize = "0.82rem";
      delBtn.textContent = "删除";
      delBtn.disabled = ACTIVE_STATUSES.has(task.status) || isRowBusy;
      delBtn.addEventListener("click", async () => {
        if (busyTaskRowIds.has(task.task_id)) {
          return;
        }
        const ok = await confirmDialog(
          "删除任务",
          `确定删除任务“${task.name}”及其保留帧文件？该操作不可恢复（若正在导出将被拒绝）。`,
          "确认删除",
          { danger: true }
        );
        if (!ok || destroyed || busyTaskRowIds.has(task.task_id)) {
          return;
        }
        busyTaskRowIds.add(task.task_id);
        delBtn.disabled = true;
        try {
          const result = await apiFetch(`/api/tasks/${encodeURIComponent(task.task_id)}`, {
            method: "DELETE",
          });
          if (destroyed) {
            return;
          }
          if (result && result.cleanup_status === "FAILED") {
            const pathHint = result.remaining_path
              ? `（残留目录：${result.remaining_path}）`
              : "";
            const errHint = result.error ? `：${result.error}` : "";
            showToast(
              `任务“${task.name}”记录已删除，但实体帧目录清理失败${pathHint}${errHint}，可稍后重试清理。`,
              "warning",
              { durationMs: 8000 }
            );
          } else {
            showToast(`已删除任务“${task.name}”`, "success");
          }
          await loadTasksOnly();
        } catch (err) {
          if (!destroyed) {
            showToast(err.message || "删除任务失败", "error");
          }
        } finally {
          busyTaskRowIds.delete(task.task_id);
          if (!destroyed) {
            renderTaskHistory();
          }
        }
      });
      ops.appendChild(delBtn);

      opsTd.appendChild(ops);
      row.appendChild(opsTd);
      historyTbody.appendChild(row);
    }
  }

  async function loadTasksOnly() {
    const tSeq = ++tasksSeq;
    try {
      const data = await apiFetch("/api/tasks");
      if (destroyed || tSeq !== tasksSeq) {
        return;
      }
      tasksList = Array.isArray(data.items) ? data.items : [];
      renderTaskHistory();
    } catch (error) {
      if (!destroyed && tSeq === tasksSeq) {
        showToast(error.message || "加载任务列表失败", "error");
      }
    }
  }

  async function refresh(applyDefaults = false) {
    const rSeq = ++refreshSeq;
    const tSeq = ++tasksSeq;
    setFormNotice("");
    const [settingsRes, targetsRes, endpointsRes, tasksRes] = await Promise.allSettled([
      apiFetch("/api/settings"),
      apiFetch("/api/targets?include_archived=false"),
      apiFetch("/api/endpoints?include_archived=false"),
      apiFetch("/api/tasks"),
    ]);
    if (destroyed) {
      return;
    }

    const coreErrors = [];
    if (rSeq === refreshSeq) {
      if (settingsRes.status === "fulfilled") {
        const settings = settingsRes.value;
        const isInitial = settingsCache === null;
        const prevRootsJson = JSON.stringify(settingsCache?.allowed_video_roots ?? null);
        const nextRootsJson = JSON.stringify(settings?.allowed_video_roots ?? null);
        settingsCache = settings;
        const rootsArr = Array.isArray(settings?.allowed_video_roots)
          ? settings.allowed_video_roots
          : [];
        emptyRootsBanner.hidden = rootsArr.length > 0;
        if (isInitial || applyDefaults) {
          applySettingsDefaults(settings);
        } else {
          updateAdvancedParamsSummary();
        }
        if (!isInitial && prevRootsJson !== nextRootsJson) {
          dirPicker.reload();
        }
      } else {
        coreErrors.push(settingsRes.reason?.message || "加载全局设置失败");
      }

      let targetGroupsChanged = false;
      if (targetsRes.status === "fulfilled") {
        const prevGroupSig = targetsList
          .filter((t) => selectedTargetIds.has(t.target_id))
          .map((t) => `${t.target_id}:${t.group_name || ""}`)
          .sort()
          .join("|");
        targetsList = Array.isArray(targetsRes.value?.items) ? targetsRes.value.items : [];
        const nextGroupSig = targetsList
          .filter((t) => selectedTargetIds.has(t.target_id))
          .map((t) => `${t.target_id}:${t.group_name || ""}`)
          .sort()
          .join("|");
        targetGroupsChanged = prevGroupSig !== nextGroupSig;
        renderTargetsSelector();
      } else {
        coreErrors.push(targetsRes.reason?.message || "加载对象库失败");
      }

      if (endpointsRes.status === "fulfilled") {
        endpointsList = Array.isArray(endpointsRes.value?.items) ? endpointsRes.value.items : [];
        renderEndpointsSelector();
      } else {
        coreErrors.push(endpointsRes.reason?.message || "加载模型节点失败");
      }

      updateActionState();
      if (targetGroupsChanged && selectedVideoPaths.length > 0 && selectedTargetIds.size > 0) {
        scheduleEstimate();
      }
      if (coreErrors.length) {
        setFormNotice(coreErrors.join("；"), "danger");
      }
    }

    if (tSeq === tasksSeq) {
      if (tasksRes.status === "fulfilled") {
        tasksList = Array.isArray(tasksRes.value?.items) ? tasksRes.value.items : [];
        renderTaskHistory();
      } else {
        showToast(tasksRes.reason?.message || "加载任务列表失败", "error");
      }
    }
  }

  reloadBtn.addEventListener("click", () => {
    bumpSampleConfigGen();
    if (selectedVideoPaths.length > 0 && selectedTargetIds.size > 0) {
      scheduleEstimate();
    }
    dirPicker.reload();
    refresh(false);
  });
  resetDefaultsBtn.addEventListener("click", () => {
    if (settingsCache) {
      applySettingsDefaults(settingsCache);
      bumpSampleConfigGen();
      renderTargetsSelector();
      scheduleEstimate();
      showToast("已恢复为全局默认参数", "info");
    }
  });
  targetSearchInput.addEventListener("input", () => {
    targetSearchText = targetSearchInput.value;
    renderTargetsSelector();
  });
  selectAllTargetsBtn.addEventListener("click", () => {
    for (const t of targetsList) {
      if (!t.archived) {
        selectedTargetIds.add(t.target_id);
      }
    }
    bumpSampleConfigGen();
    renderTargetsSelector();
    scheduleEstimate();
    updateActionState();
  });
  clearTargetsBtn.addEventListener("click", () => {
    selectedTargetIds.clear();
    bumpSampleConfigGen();
    renderTargetsSelector();
    scheduleEstimate();
    updateActionState();
  });
  allowMixedCheckbox.addEventListener("change", () => {
    bumpSampleConfigGen();
    updateActionState();
  });
  const onEstimateParamChanged = () => {
    bumpSampleConfigGen();
    updateAdvancedParamsSummary();
    renderTargetsSelector();
    scheduleEstimate();
  };
  for (const el of [intervalInput, tileModeSelect, batchSizeInput]) {
    el.addEventListener("input", onEstimateParamChanged);
    el.addEventListener("change", onEstimateParamChanged);
  }
  const onOtherParamChanged = () => {
    bumpSampleConfigGen();
    updateAdvancedParamsSummary();
  };
  for (const el of [
    tileOverlapInput,
    coordSpaceSelect,
    minBoxPxInput,
    maxBoxCovInput,
    fullTileCovInput,
    nmsIouInput,
    maxRetriesInput,
    cooldownInput,
    blankEnabledSelect,
    dedupEnabledSelect,
    dedupScopeSelect,
    dedupHammingInput,
  ]) {
    el.addEventListener("change", onOtherParamChanged);
    el.addEventListener("input", onOtherParamChanged);
  }
  sampleCountInput.addEventListener("input", bumpSampleConfigGen);
  sampleCountInput.addEventListener("change", bumpSampleConfigGen);
  estBtn.addEventListener("click", runEstimate);
  sampleTestBtn.addEventListener("click", runSampleTest);
  sampleShowFiltered.addEventListener("change", renderSampleResults);
  closeSampleBtn.addEventListener("click", () => {
    sampleTestSeq += 1;
    runningSampleTest = false;
    sampleResultStale = false;
    sampleTestBtn.textContent = "小样试测（零写入正式库）";
    lastSampleData = null;
    renderSampleResults();
    updateActionState();
  });
  createOnlyBtn.addEventListener("click", () => submitCreateTask(false));
  createAndStartBtn.addEventListener("click", () => submitCreateTask(true));
  refreshTasksBtn.addEventListener("click", loadTasksOnly);

  refresh(true);

  return {
    refresh: () => refresh(false),
    destroy() {
      destroyed = true;
      estimateSeq += 1;
      sampleTestSeq += 1;
      clearEstimateTimer();
      dirPicker.destroy();
    },
  };
}
