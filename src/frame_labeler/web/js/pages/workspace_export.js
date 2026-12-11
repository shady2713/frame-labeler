import { apiFetch as defaultApiFetch } from "../api.js";
import { showToast as defaultShowToast } from "../components/toast.js";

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

  const refreshHistoryBtn = document.createElement("button");
  refreshHistoryBtn.type = "button";
  refreshHistoryBtn.textContent = "刷新导出历史";
  formHead.appendChild(formTitleGroup);
  formHead.appendChild(refreshHistoryBtn);
  formBlock.appendChild(formHead);

  const taskSummaryLine = document.createElement("p");
  taskSummaryLine.className = "muted-note";
  formBlock.appendChild(taskSummaryLine);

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
  }

  const preannCard = makeRadioCard({
    name: `fl-export-mode-${radioNameSuffix}`,
    value: "CVAT_PREANNOTATION",
    checked: true,
    title: "CVAT 预标注包（默认）",
    description:
      "纳入未被人工删除且至少命中 1 个所选目标的保留帧；生成 incomplete_review.csv 列出未判完及 FILTERED_ONLY 明细，供 CVAT 人工精修。",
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
      "仅纳入全部所选目标 × 计划视图零 UNJUDGED、零 FILTERED_ONLY、无缺失视图且至少命中 1 类的保留帧。仅保证模型覆盖完整性，用于训练前仍需人工复核或 CVAT 精修。",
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
    "导出期间持有实体帧保护锁（阻止并发删除任务），在暂存目录完成全量自检后原子发布。";
  actionRow.appendChild(exportBtn);
  actionRow.appendChild(actionNote);
  formBlock.appendChild(actionRow);

  // --- Section 2: Active / Selected Export Result ---
  const resultBlock = document.createElement("div");
  resultBlock.className = "fl-block";
  resultBlock.hidden = true;
  workspaceBody.appendChild(resultBlock);

  const resultHead = document.createElement("div");
  resultHead.className = "fl-section-head";
  resultHead.style.marginBottom = "0";
  const resultTitle = document.createElement("h3");
  resultTitle.textContent = "导出结果与产物路径";
  const resultBadges = document.createElement("div");
  resultBadges.className = "fl-action-row";
  resultHead.appendChild(resultTitle);
  resultHead.appendChild(resultBadges);
  resultBlock.appendChild(resultHead);

  const resultStats = document.createElement("div");
  resultStats.className = "fl-funnel-grid";
  resultBlock.appendChild(resultStats);

  const artifactsList = document.createElement("dl");
  artifactsList.className = "system-details";
  artifactsList.style.marginTop = "0";
  resultBlock.appendChild(artifactsList);

  const readmeTitle = document.createElement("strong");
  readmeTitle.textContent = "导出摘要（README.txt）";
  resultBlock.appendChild(readmeTitle);

  const readmePre = document.createElement("pre");
  readmePre.className = "fl-raw-pre";
  resultBlock.appendChild(readmePre);

  // --- Section 3: Export History ---
  const historyBlock = document.createElement("div");
  historyBlock.className = "fl-block";
  workspaceBody.appendChild(historyBlock);

  const historyHead = document.createElement("div");
  historyHead.className = "fl-section-head";
  historyHead.style.marginBottom = "0";
  const historyTitle = document.createElement("h3");
  historyTitle.textContent = "历史导出记录";
  const historyCountNote = document.createElement("span");
  historyCountNote.className = "muted-note";
  historyCountNote.textContent = "0 条记录";
  historyHead.appendChild(historyTitle);
  historyHead.appendChild(historyCountNote);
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
      updateExportButtonState();
    });

    const clearBtn = document.createElement("button");
    clearBtn.type = "button";
    clearBtn.textContent = "清空";
    clearBtn.addEventListener("click", () => {
      selectedTargetIds.clear();
      renderTargetSubsetSelector();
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

    resultTitle.textContent = `导出快照 ${selectedExport.export_id}`;
    resultBadges.replaceChildren();
    resultBadges.appendChild(
      makeBadge(
        EXPORT_MODE_LABELS[selectedExport.mode] || selectedExport.mode,
        selectedExport.mode === "STRICT_COMPLETE" ? "ok" : "info"
      )
    );
    resultBadges.appendChild(
      makeBadge(
        SPLIT_MODE_LABELS[selectedExport.split_mode] || selectedExport.split_mode,
        "default"
      )
    );
    if (selectedExport.task_mode === "DETECTION") {
      resultBadges.appendChild(
        makeBadge(
          `CVAT 往返: ${selectedExport.cvat_roundtrip || "UNVERIFIED"}`,
          "warn"
        )
      );
    } else {
      resultBadges.appendChild(makeBadge("纯分类导出", "default"));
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
        "覆盖不完整帧数",
        selectedExport.incomplete_frame_count ?? 0,
        selectedExport.mode === "CVAT_PREANNOTATION"
          ? "明细见 incomplete_review.csv"
          : "严格包已排除所有不完整帧"
      )
    );
    resultStats.appendChild(
      makeStatCard(
        "人工删除排除",
        selectedExport.deleted_frame_count ?? 0,
        "复核删帧均未纳入本次快照"
      )
    );
    const classSub =
      selectedExport.task_mode === "DETECTION"
        ? `忽略 0 命中 ${selectedExport.omitted_target_count ?? 0} 类 · 框数 ${selectedExport.box_count ?? 0}`
        : `忽略 0 命中 ${selectedExport.omitted_target_count ?? 0} 类`;
    resultStats.appendChild(
      makeStatCard("导出类别数", selectedExport.exported_target_count ?? 0, classSub)
    );

    const art = selectedExport.artifacts || {};
    const artifactRows = [
      ["导出根目录", selectedExport.export_dir],
      ["CVAT YOLO ZIP（一键导入）", art.cvat_yolo_ultralytics_zip],
      ["COCO 1.0 标注（annotations_coco.json）", art.annotations_coco_json],
      ["COCO train 子集", art.annotations_coco_train_json],
      ["COCO val 子集", art.annotations_coco_val_json],
      ["YOLO 目录（yolo/）", art.yolo_dir],
      ["未覆盖复核清单（incomplete_review.csv）", art.incomplete_review_csv],
      ["多标签文件（labels.csv）", art.labels_csv],
      ["溯源文件（sources.csv）", art.sources_csv],
      ["类别映射表（class_map.json）", art.class_map_json],
      ["原图目录（images/）", art.images_dir],
    ].filter(([, value]) => Boolean(value));

    artifactsList.replaceChildren();
    for (const [labelText, pathValue] of artifactRows) {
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
      dirTd.style.overflowWrap = "anywhere";
      dirTd.textContent = item.export_dir || "—";
      tr.appendChild(dirTd);

      const opTd = document.createElement("td");
      const viewBtn = document.createElement("button");
      viewBtn.type = "button";
      viewBtn.textContent =
        selectedExport && selectedExport.export_id === item.export_id ? "当前查看" : "查看详情";
      viewBtn.addEventListener("click", () => {
        renderSelectedExport(item);
        renderHistoryTable();
      });
      opTd.appendChild(viewBtn);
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
      `当前任务：${taskName}（${currentTaskId}）· 模式 ${mode} · 保留帧 ${retained} · 冻结目标 ${targetCount}`;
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
