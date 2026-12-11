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
  const apiFetch = ctx.apiFetch ?? defaultApiFetch;
  const showToast = ctx.showToast ?? ctx.toast?.showToast ?? defaultShowToast;
  const confirmDialog = ctx.confirmDialog ?? ctx.toast?.confirmDialog ?? defaultConfirmDialog;
  const openWorkspace = typeof ctx.openWorkspace === "function" ? ctx.openWorkspace : null;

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
  let lastSampleData = null;
  let selectedSampleIdx = 0;
  const busyTaskRowIds = new Set();

  container.replaceChildren();

  const root = document.createElement("div");
  root.className = "fl-stack";
  container.appendChild(root);

  // --- Card 1: Create Task & Sample Test ---
  const createCard = document.createElement("section");
  createCard.className = "panel";
  root.appendChild(createCard);

  const createHead = document.createElement("div");
  createHead.className = "fl-section-head";
  const createTitle = document.createElement("h2");
  createTitle.textContent = "新建批量任务与小样试测";
  createHead.appendChild(createTitle);

  const headActions = document.createElement("div");
  headActions.className = "fl-action-row";
  const reloadBtn = document.createElement("button");
  reloadBtn.type = "button";
  reloadBtn.textContent = "刷新目录/对象/节点";
  const resetDefaultsBtn = document.createElement("button");
  resetDefaultsBtn.type = "button";
  resetDefaultsBtn.textContent = "重置为全局默认";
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
  const nameInput = document.createElement("input");
  nameInput.type = "text";
  nameInput.id = "tk-name-input";
  nameInput.placeholder = "例如：无人机巡检批次 A";
  nameBlock.appendChild(makeField("任务名称", nameInput));
  createCard.appendChild(nameBlock);

  // Video Directory Picker
  const videoBlock = document.createElement("div");
  videoBlock.className = "fl-block";
  const videoTitle = document.createElement("h3");
  videoTitle.textContent = "选择服务器视频或目录（白名单内）";
  videoBlock.appendChild(videoTitle);
  const dirPicker = createDirPicker({
    apiFetch,
    onSelectionChange(paths) {
      selectedVideoPaths = paths;
      scheduleEstimate();
      updateActionState();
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
  targetSearchInput.style.minWidth = "13rem";
  targetSearchInput.style.padding = "0.45rem 0.65rem";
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

  // Parameters Grid
  const paramBlock = document.createElement("div");
  paramBlock.className = "fl-block";
  const paramTitle = document.createElement("h3");
  paramTitle.textContent = "任务参数（初始化自全局设置）";
  paramBlock.appendChild(paramTitle);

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
  const maxBoxCovInput = createNumberInput("tk-max-box-cov", { min: 0.01, max: 1, step: 0.01, value: 0.95 });
  const fullTileCovInput = createNumberInput("tk-full-tile-cov", { min: 0, max: 1, step: 0.01, value: 0.95 });
  const nmsIouInput = createNumberInput("tk-nms-iou", { min: 0.01, max: 1, step: 0.01, value: 0.5 });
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
  paramBlock.appendChild(paramGrid);
  createCard.appendChild(paramBlock);

  // Live Estimate Strip
  const estBlock = document.createElement("div");
  estBlock.className = "fl-block";
  const estHead = document.createElement("div");
  estHead.className = "fl-section-head";
  estHead.style.marginBottom = "0";
  const estTitle = document.createElement("h3");
  estTitle.textContent = "实时请求量估算（按实际分组批次数计算）";
  estHead.appendChild(estTitle);
  const estBtn = document.createElement("button");
  estBtn.type = "button";
  estBtn.textContent = "立即估算";
  estHead.appendChild(estBtn);
  estBlock.appendChild(estHead);

  const estStrip = document.createElement("div");
  estStrip.className = "fl-estimate-strip";
  const estVideoVal = document.createElement("strong");
  const estFrameVal = document.createElement("strong");
  const estPlanVal = document.createElement("strong");
  const estTotalVal = document.createElement("strong");
  for (const [label, el] of [
    ["扫描视频数", estVideoVal],
    ["原始抽帧上界", estFrameVal],
    ["视图 x 按组批次数", estPlanVal],
    ["最大预计基础请求量", estTotalVal],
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
  estBlock.appendChild(estStrip);
  const estHint = document.createElement("p");
  estHint.className = "muted-note";
  estHint.textContent = "选择视频与目标后将自动按各分组 ceil(N_g / batch_size) 之和精确估算；实际执行会先经过坏帧过滤与画面去重。";
  estBlock.appendChild(estHint);
  createCard.appendChild(estBlock);

  // Submit & Sample Test Bar
  const footer = document.createElement("div");
  footer.className = "panel-footer";
  footer.style.marginTop = "1.1rem";

  const sampleControls = document.createElement("div");
  sampleControls.className = "fl-action-row";
  sampleControls.style.marginRight = "auto";
  const sampleLabel = document.createElement("label");
  sampleLabel.className = "inline-field";
  const sampleSpan = document.createElement("span");
  sampleSpan.textContent = "小样帧数 (5-10)";
  const sampleCountInput = createNumberInput("tk-sample-count", { min: 1, max: 10, step: 1, value: 5 });
  sampleCountInput.style.width = "4.5rem";
  sampleCountInput.style.padding = "0.42rem 0.5rem";
  sampleCountInput.style.border = "1px solid var(--line)";
  sampleCountInput.style.borderRadius = "0.42rem";
  sampleLabel.appendChild(sampleSpan);
  sampleLabel.appendChild(sampleCountInput);
  const sampleTestBtn = document.createElement("button");
  sampleTestBtn.type = "button";
  sampleTestBtn.textContent = "小样试测（零写入正式库）";
  sampleControls.appendChild(sampleLabel);
  sampleControls.appendChild(sampleTestBtn);

  const createOnlyBtn = document.createElement("button");
  createOnlyBtn.type = "button";
  createOnlyBtn.textContent = "仅创建任务";
  const createAndStartBtn = document.createElement("button");
  createAndStartBtn.type = "button";
  createAndStartBtn.className = "btn-primary";
  createAndStartBtn.textContent = "创建并立即启动";

  footer.appendChild(sampleControls);
  footer.appendChild(createOnlyBtn);
  footer.appendChild(createAndStartBtn);
  createCard.appendChild(footer);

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

  function applySettingsDefaults(settings) {
    if (!settings) {
      return;
    }
    const inf = settings.inference_defaults || {};
    const bf = settings.blank_filter || {};
    const dd = settings.dedup || {};
    intervalInput.value = String(settings.default_frame_interval_sec ?? 2.0);
    tileModeSelect.value = String(inf.tile_mode ?? "FULL");
    tileOverlapInput.value = String(inf.tile_overlap ?? 0.15);
    batchSizeInput.value = String(inf.batch_size ?? 8);
    minBoxPxInput.value = String(inf.min_box_px ?? 8);
    maxBoxCovInput.value = String(inf.max_box_coverage ?? 0.95);
    fullTileCovInput.value = String(inf.full_tile_coverage ?? 0.95);
    nmsIouInput.value = String(inf.nms_iou ?? 0.5);
    maxRetriesInput.value = String(inf.max_retries ?? 2);
    cooldownInput.value = String(inf.endpoint_cooldown_sec ?? 60);
    blankEnabledSelect.value = bf.enabled === false ? "false" : "true";
    dedupEnabledSelect.value = dd.enabled === false ? "false" : "true";
    dedupScopeSelect.value = dd.scope === "GLOBAL" ? "GLOBAL" : "TASK";
    dedupHammingInput.value = String(dd.max_hamming ?? 6);
  }

  function getSelectedEndpoints() {
    return endpointsList.filter((ep) => selectedEndpointIds.has(ep.endpoint_id));
  }

  function updateEndpointCompatUI() {
    const selected = getSelectedEndpoints();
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
    const epReady =
      check.ok && !check.crossMode && (!check.mixedSpecs || allowMixedCheckbox.checked);
    const canRun = hasVideos && hasTargets && epReady;
    sampleTestBtn.disabled = !canRun || runningSampleTest || submittingTask;
    createOnlyBtn.disabled = !canRun || submittingTask;
    createAndStartBtn.disabled = !canRun || submittingTask;
    estBtn.disabled = !(hasVideos && hasTargets);
  }

  function renderTargetsSelector() {
    targetGroupsHost.replaceChildren();
    const batchSize = Math.max(1, Number(batchSizeInput.value || 8));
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
        totalBatches += Math.ceil(selInGroup / batchSize);
      }
    }
    targetSummary.textContent =
      `已选 ${selectedTargetIds.size} / ${activeTargets.length} 个目标` +
      `（${selectedGroupCount} 个分组，预计 ${totalBatches} 批/视图）`;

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
        renderTargetsSelector();
        scheduleEstimate();
        updateActionState();
      });

      const grpTitle = document.createElement("strong");
      grpTitle.textContent = groupName;
      const grpMeta = document.createElement("span");
      grpMeta.className = "muted-note";
      const batchesForGroup = selectedInGroup > 0 ? Math.ceil(selectedInGroup / batchSize) : 0;
      grpMeta.textContent = `（已选 ${selectedInGroup}/${members.length}，${batchesForGroup} 批）`;
      left.appendChild(grpCheck);
      left.appendChild(grpTitle);
      left.appendChild(grpMeta);
      header.appendChild(left);

      const isExpanded = expandedGroups.has(groupName) || Boolean(query);
      const toggleBtn = document.createElement("button");
      toggleBtn.type = "button";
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
          cb.checked = selectedTargetIds.has(member.target_id);
          cb.addEventListener("change", () => {
            if (cb.checked) {
              selectedTargetIds.add(member.target_id);
            } else {
              selectedTargetIds.delete(member.target_id);
            }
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
  }

  function renderEndpointsSelector() {
    epGrid.replaceChildren();
    const usable = endpointsList.filter((ep) => ep.enabled && !ep.archived);
    for (const id of [...selectedEndpointIds]) {
      if (!usable.some((ep) => ep.endpoint_id === id)) {
        selectedEndpointIds.delete(id);
      }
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

  function buildTaskPayloadBase() {
    const baseBlank = settingsCache?.blank_filter || {};
    const baseDedup = settingsCache?.dedup || {};
    const maxHamming = Math.max(
      0,
      Math.min(
        64,
        Math.round(Number(dedupHammingInput.value === "" ? 6 : dedupHammingInput.value))
      )
    );
    return {
      video_paths: [...selectedVideoPaths],
      target_ids: [...selectedTargetIds],
      endpoint_ids: [...selectedEndpointIds],
      frame_interval_sec: Number(intervalInput.value || 2),
      tile_mode: tileModeSelect.value,
      tile_overlap: Number(tileOverlapInput.value === "" ? 0.15 : tileOverlapInput.value),
      batch_size: Math.max(1, Math.round(Number(batchSizeInput.value || 8))),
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
        min_box_px: Number(minBoxPxInput.value === "" ? 8 : minBoxPxInput.value),
        max_box_coverage: Number(maxBoxCovInput.value || 0.95),
        full_tile_coverage: Number(fullTileCovInput.value === "" ? 0.95 : fullTileCovInput.value),
        nms_iou: Number(nmsIouInput.value || 0.5),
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

  function resetEstimateDisplay() {
    estVideoVal.textContent = "—";
    estFrameVal.textContent = "—";
    estPlanVal.textContent = "—";
    estTotalVal.textContent = "—";
    estHint.textContent = "请先勾选服务器视频和至少 1 个目标对象。";
  }

  async function runEstimate() {
    clearEstimateTimer();
    const reqId = ++estimateSeq;
    if (!selectedVideoPaths.length || !selectedTargetIds.size) {
      resetEstimateDisplay();
      return;
    }

    estHint.textContent = "正在探测视频时长并按分组计算批次...";
    try {
      const data = await apiFetch("/api/tasks/estimate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          video_paths: [...selectedVideoPaths],
          target_ids: [...selectedTargetIds],
          frame_interval_sec: Number(intervalInput.value || 2),
          tile_mode: tileModeSelect.value,
          batch_size: Math.max(1, Math.round(Number(batchSizeInput.value || 8))),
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
      estVideoVal.textContent = "—";
      estFrameVal.textContent = "—";
      estPlanVal.textContent = "—";
      estTotalVal.textContent = "—";
      estHint.textContent = `估算失败: ${error.message}`;
    }
  }

  function scheduleEstimate() {
    clearEstimateTimer();
    estimateSeq += 1;
    if (!selectedVideoPaths.length || !selectedTargetIds.size) {
      resetEstimateDisplay();
      return;
    }
    estimateTimer = window.setTimeout(() => {
      estimateTimer = null;
      runEstimate();
    }, 350);
  }

  function renderSampleResults() {
    sampleFrameStrip.replaceChildren();
    sampleDetailHost.replaceChildren();

    if (!lastSampleData) {
      sampleCard.hidden = true;
      return;
    }

    sampleCard.hidden = false;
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

    frames.forEach((frame, idx) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "fl-sample-btn";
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
      });
      sampleFrameStrip.appendChild(btn);
    });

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
    const base = buildTaskPayloadBase();
    const sampleCount = Math.max(1, Math.min(10, Math.round(Number(sampleCountInput.value || 5))));
    const seq = ++sampleTestSeq;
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
      setFormNotice(error.message || "小样试测失败", "danger");
      showToast(error.message || "小样试测失败", "error");
    } finally {
      if (seq === sampleTestSeq) {
        runningSampleTest = false;
        sampleTestBtn.textContent = "小样试测（零写入正式库）";
        if (!destroyed) {
          updateActionState();
        }
      }
    }
  }

  async function submitCreateTask(autoStart) {
    if (submittingTask) {
      return;
    }
    setFormNotice("");
    const taskName =
      nameInput.value.trim() || `批处理任务 ${new Date().toISOString().slice(0, 16).replace("T", " ")}`;
    const payload = {
      name: taskName,
      ...buildTaskPayloadBase(),
    };

    submittingTask = true;
    updateActionState();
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
        try {
          await apiFetch(`/api/tasks/${encodeURIComponent(created.task_id)}/start`, {
            method: "POST",
          });
          if (destroyed) {
            return;
          }
          showToast(`任务“${created.name}”已创建并启动`, "success");
          if (openWorkspace) {
            openWorkspace(created.task_id);
          }
        } catch (startErr) {
          if (!destroyed) {
            showToast(`任务已创建，但启动失败：${startErr.message}`, "warning");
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
      }
    }
  }

  function renderTaskHistory() {
    historyTbody.replaceChildren();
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
      const nameStrong = document.createElement("strong");
      nameStrong.textContent = task.name;
      const idNote = document.createElement("div");
      idNote.className = "fl-ep-meta";
      idNote.textContent = task.task_id;
      nameTd.appendChild(nameStrong);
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
    try {
      const [settings, targetsData, endpointsData, tasksData] = await Promise.all([
        apiFetch("/api/settings"),
        apiFetch("/api/targets?include_archived=false"),
        apiFetch("/api/endpoints?include_archived=false"),
        apiFetch("/api/tasks"),
      ]);
      if (destroyed) {
        return;
      }
      if (rSeq === refreshSeq) {
        const isInitial = settingsCache === null;
        const prevRootsJson = JSON.stringify(settingsCache?.allowed_video_roots ?? null);
        const nextRootsJson = JSON.stringify(settings?.allowed_video_roots ?? null);
        settingsCache = settings;
        if (isInitial || applyDefaults) {
          applySettingsDefaults(settings);
        }
        if (!isInitial && prevRootsJson !== nextRootsJson) {
          dirPicker.reload();
        }
        targetsList = Array.isArray(targetsData.items) ? targetsData.items : [];
        endpointsList = Array.isArray(endpointsData.items) ? endpointsData.items : [];
        renderTargetsSelector();
        renderEndpointsSelector();
        updateActionState();
      }
      if (tSeq === tasksSeq) {
        tasksList = Array.isArray(tasksData.items) ? tasksData.items : [];
        renderTaskHistory();
      }
    } catch (error) {
      if (!destroyed && rSeq === refreshSeq) {
        setFormNotice(error.message || "加载任务配置数据失败", "danger");
      }
    }
  }

  reloadBtn.addEventListener("click", () => {
    dirPicker.reload();
    refresh(false);
  });
  resetDefaultsBtn.addEventListener("click", () => {
    if (settingsCache) {
      applySettingsDefaults(settingsCache);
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
    renderTargetsSelector();
    scheduleEstimate();
    updateActionState();
  });
  clearTargetsBtn.addEventListener("click", () => {
    selectedTargetIds.clear();
    renderTargetsSelector();
    scheduleEstimate();
    updateActionState();
  });
  allowMixedCheckbox.addEventListener("change", updateActionState);
  for (const el of [intervalInput, tileModeSelect, batchSizeInput]) {
    el.addEventListener("change", () => {
      renderTargetsSelector();
      scheduleEstimate();
    });
  }
  estBtn.addEventListener("click", runEstimate);
  sampleTestBtn.addEventListener("click", runSampleTest);
  sampleShowFiltered.addEventListener("change", renderSampleResults);
  closeSampleBtn.addEventListener("click", () => {
    sampleTestSeq += 1;
    runningSampleTest = false;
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
