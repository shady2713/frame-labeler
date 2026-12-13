import { apiFetch as defaultApiFetch } from "../api.js";
import { showToast as defaultShowToast } from "../components/toast.js";

const EXPORT_STYLE_ID = "fl-export-styles";

const EXPORT_SCOPED_CSS = `
.fl-export-summary-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.42rem 0.75rem;
  padding: 0.58rem 0.85rem;
  border: 1px solid var(--line);
  border-radius: var(--radius-md);
  background: var(--surface-subtle);
  font-size: 0.85rem;
}

.fl-export-status-strip {
  display: grid;
  gap: 0.5rem;
  padding: 0.82rem 0.95rem;
  border: 1px solid var(--ok-border);
  border-radius: var(--radius-md);
  background: var(--ok-bg);
}

.fl-export-primary-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.5rem 0.65rem;
}

.fl-export-artifact-list {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(17.5rem, 1fr));
  gap: 0.55rem 0.7rem;
}

.fl-export-artifact-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.55rem;
  padding: 0.56rem 0.75rem;
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
  background: var(--paper);
  min-width: 0;
  transition: border-color 140ms ease, background-color 140ms ease;
}

.fl-export-artifact-row:hover {
  border-color: var(--line-strong);
  background: var(--surface-subtle);
}

.fl-export-artifact-info {
  display: grid;
  gap: 0.14rem;
  min-width: 0;
}

.fl-export-artifact-name {
  font-family: var(--font-mono);
  font-size: 0.83rem;
  font-weight: 640;
  color: var(--ink);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.fl-export-artifact-role {
  font-size: 0.76rem;
  color: var(--muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.fl-export-artifact-row button {
  height: 26px;
  padding: 0 10px;
  font-size: 12px;
  white-space: nowrap;
  flex-shrink: 0;
}
`;

function ensureExportStyles() {
  if (document.getElementById(EXPORT_STYLE_ID)) {
    return;
  }
  const style = document.createElement("style");
  style.id = EXPORT_STYLE_ID;
  style.textContent = EXPORT_SCOPED_CSS;
  document.head.appendChild(style);
}

function shortPathName(fullPath) {
  const cleaned = String(fullPath || "").replace(/\/+$/, "");
  if (!cleaned) {
    return "—";
  }
  const parts = cleaned.split("/");
  return parts[parts.length - 1] || cleaned;
}

function flashCopyButton(btn) {
  if (!btn || btn.dataset.copyFlashing === "true") {
    return;
  }
  const original = btn.textContent;
  btn.dataset.copyFlashing = "true";
  btn.textContent = "已复制";
  window.setTimeout(() => {
    btn.textContent = original;
    delete btn.dataset.copyFlashing;
  }, 1400);
}

async function copyPathText(fullPath, label, showToast, triggerBtn = null) {
  const value = String(fullPath || "");
  if (!value) {
    return false;
  }
  try {
    if (navigator?.clipboard && typeof navigator.clipboard.writeText === "function") {
      await navigator.clipboard.writeText(value);
      flashCopyButton(triggerBtn);
      showToast(`已复制${label}完整路径`, "success");
      return true;
    }
  } catch {
    // Fallback below
  }
  try {
    const ta = document.createElement("textarea");
    ta.value = value;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    let ok = false;
    try {
      ta.select();
      ok = typeof document.execCommand === "function" && document.execCommand("copy");
    } finally {
      ta.remove();
    }
    if (ok) {
      flashCopyButton(triggerBtn);
      showToast(`已复制${label}完整路径`, "success");
      return true;
    }
  } catch {
    // Fallback notice below
  }
  showToast(`路径：${value}`, "info", { durationMs: 6000 });
  return false;
}

const EXPORT_MODE_LABELS = {
  CVAT_PREANNOTATION: "CVAT 预标注包",
  STRICT_COMPLETE: "模型全覆盖严格包",
};

const SPLIT_MODE_LABELS = {
  NONE: "不拆分（整包导入 CVAT）",
  VIDEO_HASH_80_20: "按视频哈希 8:2 划分 train/val",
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

function makeStatCard(labelText, valueText, subText = "") {
  const card = document.createElement("div");
  card.className = "fl-stat-card";
  const label = document.createElement("span");
  label.className = "fl-stat-label";
  label.textContent = labelText;
  const value = document.createElement("span");
  value.className = "fl-stat-value";
  value.textContent = String(valueText);
  const sub = document.createElement("span");
  sub.className = "fl-stat-sub";
  sub.textContent = String(subText);
  card.appendChild(label);
  card.appendChild(value);
  card.appendChild(sub);
  return card;
}

function makeRadioCard({ name, value, checked, title, description, onChange }) {
  const label = document.createElement("label");
  label.className = "fl-ep-card";
  label.dataset.selected = String(Boolean(checked));

  const input = document.createElement("input");
  input.type = "radio";
  input.name = name;
  input.value = value;
  input.checked = Boolean(checked);
  input.addEventListener("change", () => {
    if (typeof onChange === "function") {
      onChange(value);
    }
  });

  const body = document.createElement("div");
  const strong = document.createElement("strong");
  strong.textContent = title;
  const desc = document.createElement("div");
  desc.className = "fl-ep-meta";
  desc.textContent = description;
  body.appendChild(strong);
  body.appendChild(desc);

  label.appendChild(input);
  label.appendChild(body);
  return { label, input };
}

function formatSplitCounts(splitCounts) {
  if (!splitCounts || typeof splitCounts !== "object") {
    return "—";
  }
  const entries = Object.entries(splitCounts);
  if (!entries.length) {
    return "—";
  }
  return entries.map(([k, v]) => `${k}=${v}`).join(", ");
}

function formatTimestamp(isoString) {
  if (!isoString) {
    return "—";
  }
  const parsed = new Date(isoString);
  if (Number.isNaN(parsed.getTime())) {
    return String(isoString);
  }
  return parsed.toLocaleString("zh-CN", { hour12: false });
}

export function mount(container, ctx = {}) {
  ensureExportStyles();
  const apiFetch = ctx.apiFetch ?? defaultApiFetch;
  const showToast = ctx.showToast ?? ctx.toast?.showToast ?? defaultShowToast;

  let destroyed = false;
  let currentTaskId = null;
  let currentTaskSummary = null;
  let currentMonitor = null;
  let historyItems = [];
  let selectedExport = null;
  const exportingTaskIds = new Set();
  let loadSeq = 0;

  let selectedMode = "CVAT_PREANNOTATION";
  let selectedSplitMode = "NONE";
  let omitZeroHit = true;
  let useTargetSubset = false;
  let initializedTargetTaskId = null;
  const selectedTargetIds = new Set();

  container.replaceChildren();
  const root = document.createElement("div");
  root.className = "fl-stack";
  container.appendChild(root);

  const emptyNotice = document.createElement("p");
  emptyNotice.className = "muted-note";
  emptyNotice.textContent = "请先在顶部选择一个任务后执行多目标联合导出。";
  root.appendChild(emptyNotice);

  const workspaceBody = document.createElement("div");
  workspaceBody.className = "fl-stack";
  workspaceBody.hidden = true;
  root.appendChild(workspaceBody);

  // --- Section 1: Export Form ---
  const formBlock = document.createElement("div");
  formBlock.className = "fl-block";
  workspaceBody.appendChild(formBlock);

  const formHead = document.createElement("div");
  formHead.className = "fl-section-head";
  formHead.style.marginBottom = "0";
  const formTitleGroup = document.createElement("div");
  formTitleGroup.className = "fl-action-row";
  const formTitle = document.createElement("h3");
  formTitle.textContent = "多目标联合快照导出";
  const taskModeBadge = makeBadge("DETECTION", "info");
  formTitleGroup.appendChild(formTitle);
  formTitleGroup.appendChild(taskModeBadge);

  const taskSummaryLine = document.createElement("p");
  taskSummaryLine.className = "muted-note";
  formHead.appendChild(formTitleGroup);
  formHead.appendChild(taskSummaryLine);
  formBlock.appendChild(formHead);

  const configSummaryBar = document.createElement("div");
  configSummaryBar.className = "fl-export-summary-bar";
  formBlock.appendChild(configSummaryBar);

  function renderConfigSummary() {
    const frozenTargets = Array.isArray(currentTaskSummary?.snapshot?.targets)
      ? currentTaskSummary.snapshot.targets
      : [];
    const targetDesc = useTargetSubset
      ? `自定义子集 ${selectedTargetIds.size}/${frozenTargets.length} 类`
      : `全部 ${frozenTargets.length || currentMonitor?.target_count || 0} 类`;
    const omitDesc = omitZeroHit ? "忽略 0 命中" : "保留 0 命中";
    configSummaryBar.textContent =
      `当前配置：${EXPORT_MODE_LABELS[selectedMode] || selectedMode} · ` +
      `${SPLIT_MODE_LABELS[selectedSplitMode] || selectedSplitMode} · ` +
      `类别：${targetDesc}（${omitDesc}）`;
  }

  // Mode radio group
  const modeGroupTitle = document.createElement("strong");
  modeGroupTitle.textContent = "导出模式";
  formBlock.appendChild(modeGroupTitle);

  const modeGrid = document.createElement("div");
  modeGrid.className = "fl-ep-select-grid";
  formBlock.appendChild(modeGrid);

  const radioNameSuffix = Math.random().toString(36).slice(2, 8);
  const modeCards = [];
  function syncModeCards() {
    for (const item of modeCards) {
      item.input.checked = item.input.value === selectedMode;
      item.label.dataset.selected = String(item.input.checked);
    }
    renderConfigSummary();
  }

  const preannCard = makeRadioCard({
    name: `fl-export-mode-${radioNameSuffix}`,
    value: "CVAT_PREANNOTATION",
    checked: true,
    title: "CVAT 预标注包（默认）",
    description:
      "纳入规则：未被人工排除且至少命中 1 个所选目标的保留帧；自动生成 incomplete_review.csv 列出覆盖不足与滤框未决明细，供 CVAT 精修。",
    onChange(val) {
      selectedMode = val;
      syncModeCards();
    },
  });
  const strictCard = makeRadioCard({
    name: `fl-export-mode-${radioNameSuffix}`,
    value: "STRICT_COMPLETE",
    checked: false,
    title: "模型全覆盖严格包",
    description:
      "纳入规则：仅纳入所选目标 × 计划视图全部完成、零未判定、零滤框未决且至少命中 1 类的保留帧。仅保证模型覆盖完整，训练前仍需人工复核。",
    onChange(val) {
      selectedMode = val;
      syncModeCards();
    },
  });
  modeCards.push(preannCard, strictCard);
  modeGrid.appendChild(preannCard.label);
  modeGrid.appendChild(strictCard.label);

  // Split mode radio group
  const splitGroupTitle = document.createElement("strong");
  splitGroupTitle.textContent = "数据集划分模式";
  formBlock.appendChild(splitGroupTitle);

  const splitGrid = document.createElement("div");
  splitGrid.className = "fl-ep-select-grid";
  formBlock.appendChild(splitGrid);

  const splitCards = [];
  function syncSplitCards() {
    for (const item of splitCards) {
      item.input.checked = item.input.value === selectedSplitMode;
      item.label.dataset.selected = String(item.input.checked);
    }
    renderConfigSummary();
  }

  const noneSplitCard = makeRadioCard({
    name: `fl-export-split-${radioNameSuffix}`,
    value: "NONE",
    checked: true,
    title: "不拆分（整包导入 CVAT）",
    description:
      "所有导出帧在 labels.csv 记为 split=all，YOLO 整包写入 images/train/ 与 train.txt，适合整包导入 CVAT。",
    onChange(val) {
      selectedSplitMode = val;
      syncSplitCards();
    },
  });
  const hashSplitCard = makeRadioCard({
    name: `fl-export-split-${radioNameSuffix}`,
    value: "VIDEO_HASH_80_20",
    checked: false,
    title: "按视频哈希 8:2 划分 train/val",
    description:
      "按原视频 SHA-256（video-sha256-mod10-v1）确定性分片，同一视频全部帧落在同一分片；单视频全部进入 train。",
    onChange(val) {
      selectedSplitMode = val;
      syncSplitCards();
    },
  });
  splitCards.push(noneSplitCard, hashSplitCard);
  splitGrid.appendChild(noneSplitCard.label);
  splitGrid.appendChild(hashSplitCard.label);

  // Additional options: omit zero hit & optional target subset
  const optionRow = document.createElement("div");
  optionRow.className = "fl-action-row";

  const omitLabel = document.createElement("label");
  omitLabel.className = "checkbox-label";
  const omitCheckbox = document.createElement("input");
  omitCheckbox.type = "checkbox";
  omitCheckbox.checked = true;
  omitCheckbox.addEventListener("change", () => {
    omitZeroHit = omitCheckbox.checked;
    renderConfigSummary();
  });
  const omitSpan = document.createElement("span");
  omitSpan.textContent = "忽略 0 命中目标（默认开启，class_map.json 仍完整保留被忽略目标）";
  omitLabel.appendChild(omitCheckbox);
  omitLabel.appendChild(omitSpan);

  const subsetLabel = document.createElement("label");
  subsetLabel.className = "checkbox-label";
  const subsetCheckbox = document.createElement("input");
  subsetCheckbox.type = "checkbox";
  subsetCheckbox.checked = false;
  subsetCheckbox.addEventListener("change", () => {
    useTargetSubset = subsetCheckbox.checked;
    targetSubsetBox.hidden = !useTargetSubset;
    renderConfigSummary();
    updateExportButtonState();
  });
  const subsetSpan = document.createElement("span");
  subsetSpan.textContent = "自定义导出目标子集";
  subsetLabel.appendChild(subsetCheckbox);
  subsetLabel.appendChild(subsetSpan);

  optionRow.appendChild(omitLabel);
  optionRow.appendChild(subsetLabel);
  formBlock.appendChild(optionRow);

  const targetSubsetBox = document.createElement("div");
  targetSubsetBox.className = "fl-append-drawer";
  targetSubsetBox.style.marginTop = "0";
  targetSubsetBox.hidden = true;
  formBlock.appendChild(targetSubsetBox);

  const actionRow = document.createElement("div");
  actionRow.className = "fl-action-row";
  const exportBtn = document.createElement("button");
  exportBtn.type = "button";
  exportBtn.className = "btn-primary";
  exportBtn.textContent = "开始联合快照导出";
  const actionNote = document.createElement("span");
  actionNote.className = "muted-note";
  actionNote.textContent =
    "导出期间持有实体帧保护锁，完成全量自检后原子发布。";
  actionRow.appendChild(exportBtn);
  actionRow.appendChild(actionNote);
  formBlock.appendChild(actionRow);

  // --- Section 2: Active / Selected Export Result (ZIP + Coverage + Follow-ups First) ---
  const resultBlock = document.createElement("div");
  resultBlock.className = "fl-block";
  resultBlock.hidden = true;
  workspaceBody.appendChild(resultBlock);

  const resultStatusStrip = document.createElement("div");
  resultStatusStrip.className = "fl-export-status-strip";
  resultBlock.appendChild(resultStatusStrip);

  const resultHead = document.createElement("div");
  resultHead.className = "fl-section-head";
  resultHead.style.marginBottom = "0";
  const resultTitle = document.createElement("h3");
  resultTitle.textContent = "导出快照";
  const resultBadges = document.createElement("div");
  resultBadges.className = "fl-action-row";
  resultHead.appendChild(resultTitle);
  resultHead.appendChild(resultBadges);
  resultStatusStrip.appendChild(resultHead);

  const resultClarifyLine = document.createElement("p");
  resultClarifyLine.className = "muted-note";
  resultClarifyLine.style.fontSize = "0.84rem";
  resultStatusStrip.appendChild(resultClarifyLine);

  const primaryActionsRow = document.createElement("div");
  primaryActionsRow.className = "fl-export-primary-actions";
  resultStatusStrip.appendChild(primaryActionsRow);

  const resultStats = document.createElement("div");
  resultStats.className = "fl-funnel-grid";
  resultBlock.appendChild(resultStats);

  const artifactsCompactGrid = document.createElement("div");
  artifactsCompactGrid.className = "fl-export-artifact-list";
  resultBlock.appendChild(artifactsCompactGrid);

  const fullPathsDisclosure = document.createElement("details");
  fullPathsDisclosure.className = "fl-disclosure";
  const fullPathsSummary = document.createElement("summary");
  fullPathsSummary.textContent = "展开查看全部完整绝对路径";
  fullPathsDisclosure.appendChild(fullPathsSummary);
  const fullPathsBody = document.createElement("div");
  fullPathsBody.className = "fl-disclosure-body";
  const artifactsList = document.createElement("dl");
  artifactsList.className = "system-details";
  artifactsList.style.marginTop = "0";
  fullPathsBody.appendChild(artifactsList);
  fullPathsDisclosure.appendChild(fullPathsBody);
  resultBlock.appendChild(fullPathsDisclosure);

  const readmeDisclosure = document.createElement("details");
  readmeDisclosure.className = "fl-disclosure";
  const readmeSummary = document.createElement("summary");
  readmeSummary.textContent = "导出摘要（README.txt）";
  readmeDisclosure.appendChild(readmeSummary);
  const readmeBody = document.createElement("div");
  readmeBody.className = "fl-disclosure-body";
  const readmePre = document.createElement("pre");
  readmePre.className = "fl-raw-pre";
  readmeBody.appendChild(readmePre);
  readmeDisclosure.appendChild(readmeBody);
  resultBlock.appendChild(readmeDisclosure);

  // --- Section 3: Export History (with Refresh History right next to History) ---
  const historyBlock = document.createElement("div");
  historyBlock.className = "fl-block";
  workspaceBody.appendChild(historyBlock);

  const historyHead = document.createElement("div");
  historyHead.className = "fl-section-head";
  historyHead.style.marginBottom = "0";
  const historyTitleGroup = document.createElement("div");
  historyTitleGroup.className = "fl-action-row";
  const historyTitle = document.createElement("h3");
  historyTitle.textContent = "历史导出记录";
  const historyCountNote = document.createElement("span");
  historyCountNote.className = "muted-note";
  historyCountNote.textContent = "0 条记录";
  historyTitleGroup.appendChild(historyTitle);
  historyTitleGroup.appendChild(historyCountNote);
  const refreshHistoryBtn = document.createElement("button");
  refreshHistoryBtn.type = "button";
  refreshHistoryBtn.textContent = "刷新导出历史";
  historyHead.appendChild(historyTitleGroup);
  historyHead.appendChild(refreshHistoryBtn);
  historyBlock.appendChild(historyHead);

  const historyScroll = document.createElement("div");
  historyScroll.className = "fl-table-scroll";
  const historyTable = document.createElement("table");
  historyTable.className = "data-table";
  const historyThead = document.createElement("thead");
  const headRow = document.createElement("tr");
  for (const col of [
    "导出时间",
    "导出模式",
    "划分方式",
    "帧数 / 不完整 / 人工删",
    "输出路径",
    "操作",
  ]) {
    const th = document.createElement("th");
    th.textContent = col;
    headRow.appendChild(th);
  }
  historyThead.appendChild(headRow);
  historyTable.appendChild(historyThead);
  const historyTbody = document.createElement("tbody");
  historyTable.appendChild(historyTbody);
  historyScroll.appendChild(historyTable);
  historyBlock.appendChild(historyScroll);

  function updateExportButtonState() {
    const isCurrentExporting = Boolean(currentTaskId) && exportingTaskIds.has(currentTaskId);
    const subsetEmpty = useTargetSubset && selectedTargetIds.size === 0;
    exportBtn.disabled = !currentTaskId || !currentTaskSummary || isCurrentExporting || subsetEmpty;
    exportBtn.textContent = isCurrentExporting ? "正在构建并自检导出快照..." : "开始联合快照导出";
    refreshHistoryBtn.disabled = !currentTaskId || isCurrentExporting;
  }

  function renderTargetSubsetSelector() {
    targetSubsetBox.replaceChildren();
    const frozenTargets = Array.isArray(currentTaskSummary?.snapshot?.targets)
      ? currentTaskSummary.snapshot.targets
      : [];

    const bar = document.createElement("div");
    bar.className = "fl-section-head";
    bar.style.marginBottom = "0";
    const info = document.createElement("span");
    info.className = "muted-note";
    info.textContent = `已选 ${selectedTargetIds.size} / ${frozenTargets.length} 个任务冻结目标`;
    const btns = document.createElement("div");
    btns.className = "fl-action-row";

    const selectAllBtn = document.createElement("button");
    selectAllBtn.type = "button";
    selectAllBtn.textContent = "全选";
    selectAllBtn.addEventListener("click", () => {
      for (const target of frozenTargets) {
        selectedTargetIds.add(target.target_id);
      }
      renderTargetSubsetSelector();
      renderConfigSummary();
      updateExportButtonState();
    });

    const clearBtn = document.createElement("button");
    clearBtn.type = "button";
    clearBtn.textContent = "清空";
    clearBtn.addEventListener("click", () => {
      selectedTargetIds.clear();
      renderTargetSubsetSelector();
      renderConfigSummary();
      updateExportButtonState();
    });

    btns.appendChild(selectAllBtn);
    btns.appendChild(clearBtn);
    bar.appendChild(info);
    bar.appendChild(btns);
    targetSubsetBox.appendChild(bar);

    if (!frozenTargets.length) {
      const empty = document.createElement("p");
      empty.className = "muted-note";
      empty.textContent = "当前任务暂无冻结目标信息。";
      targetSubsetBox.appendChild(empty);
      return;
    }

    const listEl = document.createElement("div");
    listEl.className = "fl-group-members";
    listEl.style.maxHeight = "11rem";
    listEl.style.overflowY = "auto";

    for (const target of frozenTargets) {
      const lbl = document.createElement("label");
      lbl.className = "checkbox-label";
      lbl.style.color = "inherit";
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.checked = selectedTargetIds.has(target.target_id);
      cb.addEventListener("change", () => {
        if (cb.checked) {
          selectedTargetIds.add(target.target_id);
        } else {
          selectedTargetIds.delete(target.target_id);
        }
        info.textContent = `已选 ${selectedTargetIds.size} / ${frozenTargets.length} 个任务冻结目标`;
        renderConfigSummary();
        updateExportButtonState();
      });
      const text = document.createElement("span");
      text.textContent = `${target.name}（${target.group_name || "默认分组"}）`;
      lbl.appendChild(cb);
      lbl.appendChild(text);
      listEl.appendChild(lbl);
    }
    targetSubsetBox.appendChild(listEl);
  }

  function renderSelectedExport(item) {
    selectedExport = item || null;
    if (!selectedExport) {
      resultBlock.hidden = true;
      return;
    }
    resultBlock.hidden = false;

    const rawIncomplete = selectedExport.incomplete_frame_count;
    const parsedIncomplete = rawIncomplete === null || rawIncomplete === undefined ? 0 : Number(rawIncomplete);
    const incompleteInvalid = !Number.isFinite(parsedIncomplete) || parsedIncomplete < 0;
    const incompleteCount = incompleteInvalid ? 0 : parsedIncomplete;
    const durabilityUnconfirmed =
      selectedExport.durability_confirmed === false || Boolean(selectedExport.durability_warning);
    const cvatStatus = selectedExport.cvat_roundtrip || "UNVERIFIED";

    resultTitle.textContent = `快照 ${selectedExport.export_id}`;
    resultBadges.replaceChildren();
    resultBadges.appendChild(
      makeBadge(
        durabilityUnconfirmed ? "产物已发布（落盘同步待确认）" : "产物已发布",
        durabilityUnconfirmed ? "warn" : "ok"
      )
    );
    resultBadges.appendChild(
      makeBadge(
        EXPORT_MODE_LABELS[selectedExport.mode] || selectedExport.mode,
        selectedExport.mode === "STRICT_COMPLETE" ? "ok" : "info"
      )
    );
    resultBadges.appendChild(
      makeBadge(
        incompleteInvalid
          ? "覆盖统计异常"
          : incompleteCount > 0
            ? `覆盖不足 ${incompleteCount} 帧`
            : "覆盖完整",
        incompleteInvalid || incompleteCount > 0 ? "warn" : "ok"
      )
    );
    if (selectedExport.task_mode === "DETECTION") {
      resultBadges.appendChild(
        makeBadge(
          cvatStatus === "VERIFIED"
            ? "CVAT 往返：已实机验收"
            : `CVAT 往返：未实机验收 (${cvatStatus})`,
          cvatStatus === "VERIFIED" ? "ok" : "default"
        )
      );
    } else {
      resultBadges.appendChild(makeBadge("纯分类导出", "default"));
    }

    const clarifyParts = [
      `发布状态：快照已写入并自检通过（${SPLIT_MODE_LABELS[selectedExport.split_mode] || selectedExport.split_mode}）。`,
      incompleteCount > 0
        ? `覆盖风险：含 ${incompleteCount} 帧未判完或滤框未决，请核查 incomplete_review.csv。`
        : "覆盖风险：本次导出帧全部达到目标与视图全覆盖。",
    ];
    if (selectedExport.task_mode === "DETECTION") {
      clarifyParts.push(
        cvatStatus === "VERIFIED"
          ? "往返验收：已在目标 CVAT 实例完成导入再导出验证。"
          : "往返验收：当前仅代表本地静态打包自检通过，目标 CVAT 实例实机导入往返标记为 UNVERIFIED。"
      );
    }
    resultClarifyLine.textContent = clarifyParts.join(" ");

    const art = selectedExport.artifacts || {};
    primaryActionsRow.replaceChildren();
    if (art.cvat_yolo_ultralytics_zip) {
      const zipBtn = document.createElement("button");
      zipBtn.type = "button";
      zipBtn.className = "btn-primary";
      zipBtn.dataset.copyPath = String(art.cvat_yolo_ultralytics_zip);
      zipBtn.textContent = `复制 CVAT ZIP 路径（${shortPathName(art.cvat_yolo_ultralytics_zip)}）`;
      zipBtn.addEventListener("click", () =>
        copyPathText(art.cvat_yolo_ultralytics_zip, "CVAT ZIP ", showToast, zipBtn)
      );
      primaryActionsRow.appendChild(zipBtn);
    }
    if (selectedExport.export_dir) {
      const dirBtn = document.createElement("button");
      dirBtn.type = "button";
      if (!art.cvat_yolo_ultralytics_zip) {
        dirBtn.className = "btn-primary";
      }
      dirBtn.dataset.copyPath = String(selectedExport.export_dir);
      dirBtn.textContent = "复制导出目录路径";
      dirBtn.addEventListener("click", () =>
        copyPathText(selectedExport.export_dir, "导出目录", showToast, dirBtn)
      );
      primaryActionsRow.appendChild(dirBtn);
    }
    if (incompleteCount > 0) {
      if (art.incomplete_review_csv) {
        const incBtn = document.createElement("button");
        incBtn.type = "button";
        incBtn.dataset.copyPath = String(art.incomplete_review_csv);
        incBtn.textContent = "复制复核清单 (incomplete_review.csv)";
        incBtn.addEventListener("click", () =>
          copyPathText(art.incomplete_review_csv, "复核清单 ", showToast)
        );
        primaryActionsRow.appendChild(incBtn);
      }
      if (typeof ctx.openReviewTab === "function") {
        const goReviewBtn = document.createElement("button");
        goReviewBtn.type = "button";
        goReviewBtn.textContent = `前往复核覆盖不足帧 (${incompleteCount})`;
        goReviewBtn.addEventListener("click", () => {
          ctx.openReviewTab({ coverage: "INCOMPLETE" });
        });
        primaryActionsRow.appendChild(goReviewBtn);
      }
    }

    resultStats.replaceChildren();
    resultStats.appendChild(
      makeStatCard(
        "导出帧数",
        selectedExport.frame_count ?? 0,
        `分片：${formatSplitCounts(selectedExport.split_counts)}`
      )
    );
    resultStats.appendChild(
      makeStatCard(
        "覆盖不足帧数",
        incompleteCount,
        selectedExport.mode === "CVAT_PREANNOTATION"
          ? "明细见 incomplete_review.csv"
          : "严格包已排除所有覆盖不足帧"
      )
    );
    resultStats.appendChild(
      makeStatCard(
        "人工排除帧数",
        selectedExport.deleted_frame_count ?? 0,
        "复核排除帧均未纳入本次快照"
      )
    );
    const classSub =
      selectedExport.task_mode === "DETECTION"
        ? `忽略 0 命中 ${selectedExport.omitted_target_count ?? 0} 类 · 框数 ${selectedExport.box_count ?? 0}`
        : `忽略 0 命中 ${selectedExport.omitted_target_count ?? 0} 类`;
    resultStats.appendChild(
      makeStatCard("导出类别数", selectedExport.exported_target_count ?? 0, classSub)
    );

    const artifactSpecs = [
      ["导出根目录", selectedExport.export_dir],
      ["CVAT 一键导入 ZIP", art.cvat_yolo_ultralytics_zip],
      ["COCO 1.0 标注", art.annotations_coco_json],
      ["COCO train 子集", art.annotations_coco_train_json],
      ["COCO val 子集", art.annotations_coco_val_json],
      ["YOLO 目录", art.yolo_dir],
      ["覆盖不足复核清单", art.incomplete_review_csv],
      ["多标签总表", art.labels_csv],
      ["原视频溯源表", art.sources_csv],
      ["类别映射表", art.class_map_json],
      ["导出原图目录", art.images_dir],
      ["导出说明 (README.txt)", art.readme_txt],
    ].filter(([, value]) => Boolean(value));

    artifactsCompactGrid.replaceChildren();
    for (const [roleLabel, pathValue] of artifactSpecs) {
      const row = document.createElement("div");
      row.className = "fl-export-artifact-row";
      const info = document.createElement("div");
      info.className = "fl-export-artifact-info";
      const nameEl = document.createElement("span");
      nameEl.className = "fl-export-artifact-name";
      nameEl.textContent = shortPathName(pathValue);
      nameEl.title = String(pathValue);
      const roleEl = document.createElement("span");
      roleEl.className = "fl-export-artifact-role";
      roleEl.textContent = roleLabel;
      info.appendChild(nameEl);
      info.appendChild(roleEl);

      const copyBtn = document.createElement("button");
      copyBtn.type = "button";
      copyBtn.dataset.copyPath = String(pathValue);
      copyBtn.textContent = "复制路径";
      copyBtn.setAttribute("aria-label", `复制 ${shortPathName(pathValue)} 完整路径`);
      copyBtn.addEventListener("click", () =>
        copyPathText(pathValue, ` ${shortPathName(pathValue)} `, showToast, copyBtn)
      );
      row.appendChild(info);
      row.appendChild(copyBtn);
      artifactsCompactGrid.appendChild(row);
    }

    artifactsList.replaceChildren();
    for (const [labelText, pathValue] of artifactSpecs) {
      const cell = document.createElement("div");
      const dt = document.createElement("dt");
      dt.textContent = labelText;
      const dd = document.createElement("dd");
      dd.textContent = String(pathValue);
      cell.appendChild(dt);
      cell.appendChild(dd);
      artifactsList.appendChild(cell);
    }

    readmePre.textContent = selectedExport.readme_text || "（未读取到 README.txt 内容）";
  }

  function renderHistoryTable() {
    historyTbody.replaceChildren();
    historyCountNote.textContent = `${historyItems.length} 条记录`;

    if (!historyItems.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 6;
      td.className = "muted-note";
      td.textContent = "该任务尚无已发布的导出快照。";
      tr.appendChild(td);
      historyTbody.appendChild(tr);
      return;
    }

    for (const item of historyItems) {
      const tr = document.createElement("tr");

      const timeTd = document.createElement("td");
      timeTd.textContent = formatTimestamp(item.created_at);
      tr.appendChild(timeTd);

      const modeTd = document.createElement("td");
      modeTd.appendChild(
        makeBadge(
          EXPORT_MODE_LABELS[item.mode] || item.mode,
          item.mode === "STRICT_COMPLETE" ? "ok" : "info"
        )
      );
      tr.appendChild(modeTd);

      const splitTd = document.createElement("td");
      splitTd.textContent = SPLIT_MODE_LABELS[item.split_mode] || item.split_mode;
      tr.appendChild(splitTd);

      const countTd = document.createElement("td");
      countTd.textContent =
        `${item.frame_count ?? 0} / ${item.incomplete_frame_count ?? 0} / ${item.deleted_frame_count ?? 0}`;
      tr.appendChild(countTd);

      const dirTd = document.createElement("td");
      const dirSpan = document.createElement("span");
      dirSpan.style.fontFamily = "ui-monospace, SFMono-Regular, Menlo, monospace";
      dirSpan.style.fontSize = "0.82rem";
      dirSpan.textContent = shortPathName(item.export_dir);
      dirSpan.title = item.export_dir || "";
      dirTd.appendChild(dirSpan);
      tr.appendChild(dirTd);

      const opTd = document.createElement("td");
      const opGroup = document.createElement("div");
      opGroup.className = "fl-action-row";
      const viewBtn = document.createElement("button");
      viewBtn.type = "button";
      viewBtn.textContent =
        selectedExport && selectedExport.export_id === item.export_id ? "当前查看" : "查看详情";
      viewBtn.addEventListener("click", () => {
        renderSelectedExport(item);
        renderHistoryTable();
      });
      opGroup.appendChild(viewBtn);
      if (item.export_dir) {
        const cpBtn = document.createElement("button");
        cpBtn.type = "button";
        cpBtn.dataset.copyPath = String(item.export_dir);
        cpBtn.textContent = "复制路径";
        cpBtn.addEventListener("click", () =>
          copyPathText(item.export_dir, "导出目录", showToast, cpBtn)
        );
        opGroup.appendChild(cpBtn);
      }
      opTd.appendChild(opGroup);
      tr.appendChild(opTd);

      historyTbody.appendChild(tr);
    }
  }

  function renderTaskHeader() {
    const mode =
      currentTaskSummary?.snapshot?.mode || currentMonitor?.mode || "DETECTION";
    taskModeBadge.textContent = mode;
    taskModeBadge.dataset.tone = mode === "DETECTION" ? "info" : "default";

    const taskName = currentTaskSummary?.name || currentMonitor?.name || currentTaskId || "";
    const retained =
      currentMonitor?.funnel?.frames_retained ??
      currentTaskSummary?.counts?.frames?.RETAINED ??
      "—";
    const targetCount =
      currentTaskSummary?.snapshot?.targets?.length ?? currentMonitor?.target_count ?? "—";
    taskSummaryLine.textContent =
      `当前任务：${taskName} · 模式 ${mode} · 保留帧 ${retained} · 冻结目标 ${targetCount}`;
    renderConfigSummary();
  }

  function resetTargetSubsetState() {
    initializedTargetTaskId = null;
    selectedTargetIds.clear();
    useTargetSubset = false;
    subsetCheckbox.checked = false;
    targetSubsetBox.hidden = true;
  }

  async function loadTaskExportState(taskId, monitor = null) {
    const seq = ++loadSeq;
    const normalizedTaskId = taskId || null;
    const isTaskSwitch = !normalizedTaskId || normalizedTaskId !== currentTaskId;
    if (isTaskSwitch) {
      currentMonitor = monitor || null;
      currentTaskSummary = null;
      selectedExport = null;
      historyItems = [];
      resetTargetSubsetState();
    } else if (monitor) {
      currentMonitor = monitor;
    }
    currentTaskId = normalizedTaskId;

    if (!currentTaskId) {
      emptyNotice.hidden = false;
      workspaceBody.hidden = true;
      currentTaskSummary = null;
      historyItems = [];
      renderSelectedExport(null);
      renderHistoryTable();
      renderTargetSubsetSelector();
      updateExportButtonState();
      return;
    }

    emptyNotice.hidden = true;
    workspaceBody.hidden = false;
    if (isTaskSwitch) {
      renderTaskHeader();
      renderSelectedExport(null);
      renderHistoryTable();
      renderTargetSubsetSelector();
    }
    updateExportButtonState();

    try {
      const [taskDetail, exportsResp] = await Promise.all([
        apiFetch(`/api/tasks/${encodeURIComponent(currentTaskId)}`),
        apiFetch(`/api/tasks/${encodeURIComponent(currentTaskId)}/exports`),
      ]);
      if (destroyed || seq !== loadSeq || currentTaskId !== normalizedTaskId) {
        return;
      }

      currentTaskSummary = taskDetail;
      const frozenTargets = Array.isArray(taskDetail?.snapshot?.targets)
        ? taskDetail.snapshot.targets
        : [];
      const validIds = new Set(frozenTargets.map((target) => target.target_id));
      if (initializedTargetTaskId !== normalizedTaskId) {
        selectedTargetIds.clear();
        for (const target of frozenTargets) {
          selectedTargetIds.add(target.target_id);
        }
        initializedTargetTaskId = normalizedTaskId;
      } else {
        for (const id of [...selectedTargetIds]) {
          if (!validIds.has(id)) {
            selectedTargetIds.delete(id);
          }
        }
      }

      historyItems = Array.isArray(exportsResp?.items) ? exportsResp.items : [];
      renderTaskHeader();
      renderTargetSubsetSelector();

      if (selectedExport) {
        const match = historyItems.find(
          (item) => item.export_id === selectedExport.export_id
        );
        if (!match && historyItems.length > 0) {
          showToast(`原查看的导出快照 ${selectedExport.export_id} 已不存在，已切换至最新快照`, "info");
        }
        renderSelectedExport(match || historyItems[0] || null);
      } else {
        renderSelectedExport(historyItems[0] || null);
      }
      renderHistoryTable();
      updateExportButtonState();
    } catch (error) {
      if (!destroyed && seq === loadSeq) {
        showToast(error.message || "加载导出历史失败", "error");
      }
    }
  }

  async function triggerExport() {
    if (!currentTaskId || !currentTaskSummary || exportingTaskIds.has(currentTaskId)) {
      return;
    }
    const taskId = currentTaskId;
    const payload = {
      mode: selectedMode,
      omit_zero_hit: omitZeroHit,
      split_mode: selectedSplitMode,
    };
    if (useTargetSubset) {
      payload.target_ids = [...selectedTargetIds];
    }

    exportingTaskIds.add(taskId);
    updateExportButtonState();
    try {
      const created = await apiFetch(
        `/api/tasks/${encodeURIComponent(taskId)}/exports`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        }
      );
      if (destroyed) {
        return;
      }
      const taskPrefix = currentTaskId !== taskId ? `任务 ${taskId} ` : "";
      if (created.durability_confirmed === false || created.durability_warning) {
        showToast(
          `${taskPrefix}${created.durability_warning || "导出目录已发布，但父目录持久化同步未确认。"}`,
          "warning",
          { durationMs: 8000 }
        );
      } else {
        showToast(
          `${taskPrefix}导出成功：共导出 ${created.frame_count ?? 0} 帧（${EXPORT_MODE_LABELS[created.mode] || created.mode}）`,
          "success"
        );
      }
      if (currentTaskId !== taskId) {
        return;
      }
      loadSeq += 1;
      selectedExport = created;
      historyItems = [
        created,
        ...historyItems.filter((item) => item.export_id !== created.export_id),
      ];
      renderSelectedExport(created);
      renderHistoryTable();
    } catch (error) {
      if (!destroyed) {
        const taskPrefix = currentTaskId !== taskId ? `任务 ${taskId} ` : "";
        showToast(`${taskPrefix}${error.message || "导出失败"}`, "error");
      }
    } finally {
      exportingTaskIds.delete(taskId);
      if (!destroyed) {
        updateExportButtonState();
      }
    }
  }

  exportBtn.addEventListener("click", triggerExport);
  refreshHistoryBtn.addEventListener("click", () => {
    if (currentTaskId) {
      loadTaskExportState(currentTaskId, currentMonitor);
    }
  });

  updateExportButtonState();

  return {
    onActivate(taskId, monitor = null) {
      return loadTaskExportState(taskId || null, monitor);
    },
    refresh(taskId = null, monitor = null) {
      const targetTaskId = taskId ?? currentTaskId;
      const nextMonitor =
        targetTaskId === currentTaskId ? (monitor ?? currentMonitor) : monitor;
      return loadTaskExportState(targetTaskId, nextMonitor);
    },
    destroy() {
      destroyed = true;
    },
  };
}
