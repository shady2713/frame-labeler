import { apiFetch as defaultApiFetch } from "../api.js";
import {
  formatPtsMs,
  formatTargetLabel,
  renderBboxViewer,
} from "../components/bbox_viewer.js";
import { showToast as defaultShowToast } from "../components/toast.js";

const STYLE_ID = "pg-scoped-styles";

const SCOPED_CSS = `
.pg-root {
  display: grid;
  gap: 1.25rem;
}

.pg-section {
  display: grid;
  gap: 0.9rem;
  padding-top: 1.15rem;
  border-top: 1px solid var(--line);
}

.pg-section:first-child {
  padding-top: 0;
  border-top: none;
}

.pg-toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.65rem 1rem;
}

.pg-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.65rem 0.9rem;
}

.pg-field {
  display: grid;
  gap: 0.35rem;
  font-size: 0.9rem;
  color: var(--muted);
}

.pg-input,
.pg-textarea {
  width: 100%;
  padding: 0.55rem 0.72rem;
  border: 1px solid var(--line);
  border-radius: 0.42rem;
  background: var(--paper);
  color: inherit;
  font: inherit;
}

.pg-textarea {
  min-height: 4.5rem;
  resize: vertical;
}

.pg-input-sm {
  width: 6.5rem;
  padding: 0.45rem 0.6rem;
  border: 1px solid var(--line);
  border-radius: 0.42rem;
  background: var(--paper);
  color: inherit;
  font: inherit;
}

.pg-primary {
  border-color: var(--accent);
  background: var(--accent);
  color: #fff;
}

.pg-primary:hover:enabled {
  background: #1d523f;
}

.pg-mode-group {
  display: inline-flex;
  gap: 0.4rem;
}

.pg-mode-btn[aria-pressed="true"] {
  border-color: var(--accent);
  background: #eaf4ef;
  color: var(--accent);
}

.pg-endpoint-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(15rem, 1fr));
  gap: 0.55rem;
}

.pg-endpoint-card {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr);
  align-items: start;
  gap: 0.55rem;
  padding: 0.65rem 0.75rem;
  border: 1px solid var(--line);
  border-radius: 0.5rem;
  background: var(--paper);
  cursor: pointer;
}

.pg-endpoint-card[data-selected="true"] {
  border-color: var(--accent);
  background: #f3f9f5;
}

.pg-endpoint-title {
  font-weight: 650;
  color: #192a26;
  overflow-wrap: anywhere;
}

.pg-endpoint-meta {
  font-size: 0.8rem;
  color: var(--muted);
  overflow-wrap: anywhere;
}

.pg-target-picker {
  display: grid;
  gap: 0.5rem;
  padding: 0.75rem;
  border: 1px solid var(--line);
  border-radius: 0.5rem;
  background: #fafbf9;
}

.pg-target-list {
  display: flex;
  flex-wrap: wrap;
  gap: 0.4rem 0.75rem;
  max-height: 9rem;
  overflow-y: auto;
}

.pg-thumb-strip {
  display: flex;
  flex-wrap: nowrap;
  gap: 0.6rem;
  overflow-x: auto;
  padding-bottom: 0.25rem;
}

.pg-thumb-btn {
  flex: 0 0 auto;
  width: 7.5rem;
  padding: 0.35rem;
  display: grid;
  gap: 0.3rem;
  text-align: left;
  font-weight: 500;
}

.pg-thumb-btn[aria-current="true"] {
  border-color: var(--accent);
  background: #eaf4ef;
}

.pg-thumb-img {
  width: 100%;
  height: 4.25rem;
  object-fit: cover;
  border-radius: 0.28rem;
  background: #101916;
  display: block;
}

.pg-thumb-label {
  font-size: 0.76rem;
  color: var(--muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.pg-compare-summary-bar {
  position: sticky;
  top: 0.35rem;
  z-index: 4;
  display: grid;
  gap: 0.45rem;
  padding: 0.55rem 0.75rem;
  border: 1px solid var(--line);
  border-radius: 0.52rem;
  background: rgba(248, 251, 249, 0.96);
  backdrop-filter: blur(4px);
}

.pg-compare-bar-top {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.4rem 0.75rem;
}

.pg-node-chip-strip {
  display: flex;
  flex-wrap: wrap;
  gap: 0.4rem;
}

.pg-node-chip {
  display: inline-flex;
  align-items: center;
  gap: 0.4rem;
  padding: 0.32rem 0.6rem;
  border: 1px solid var(--line);
  border-radius: 0.45rem;
  background: var(--paper);
  font-size: 0.82rem;
  font-weight: 600;
}

.pg-compare-bar-top button[aria-pressed="true"] {
  border-color: var(--accent);
  background: #eaf4ef;
  color: var(--accent);
}

.pg-node-chip[aria-pressed="true"] {
  border-color: var(--accent);
  background: #e9f4ee;
}

.pg-node-chip[data-ok="false"] {
  border-color: #dfb4af;
}

.pg-node-chip[data-ok="false"][aria-pressed="true"] {
  border-color: #a93226;
  background: #fdf0ee;
}

.pg-detect-fieldset {
  border: 1px solid var(--line);
  border-radius: 0.5rem;
  padding: 0.65rem 0.8rem 0.75rem;
  margin: 0;
  background: #fafcfa;
  display: grid;
  gap: 0.55rem;
}

.pg-detect-fieldset > legend {
  padding: 0 0.35rem;
  font-size: 0.86rem;
  font-weight: 650;
  color: #1f352e;
}

.pg-upload-error {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.5rem 0.75rem;
}

.pg-compare-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(22rem, 1fr));
  gap: 0.9rem;
  align-items: start;
}

.pg-result-card {
  display: grid;
  gap: 0.6rem;
  padding: 0.85rem;
  border: 1px solid var(--line);
  border-radius: 0.6rem;
  background: #fcfdfc;
  min-width: 0;
}

.pg-result-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.45rem 0.75rem;
  min-height: 2.75rem;
}

.pg-result-header > div {
  min-width: 0;
}

.pg-result-header h3,
.pg-result-header .pg-endpoint-meta {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.pg-metrics-bar {
  display: flex;
  flex-wrap: nowrap;
  overflow: hidden;
  gap: 0.65rem;
  min-height: 1.4rem;
  font-size: 0.82rem;
  color: var(--muted);
  white-space: nowrap;
}

.pg-metrics-bar > span {
  overflow: hidden;
  text-overflow: ellipsis;
}

.pg-status-badge {
  display: inline-block;
  padding: 0.1rem 0.45rem;
  border-radius: 0.35rem;
  font-size: 0.78rem;
  font-weight: 650;
  white-space: nowrap;
  flex-shrink: 0;
}

.pg-status-badge[data-ok="true"] {
  background: #dff3e8;
  color: #16593f;
}

.pg-status-badge[data-ok="zero"] {
  background: #eef2ef;
  color: #42544b;
}

.pg-status-badge[data-ok="false"] {
  background: #fbedea;
  color: var(--danger);
}

@media (max-width: 1180px) {
  .pg-compare-grid {
    grid-template-columns: minmax(0, 1fr);
  }

  .pg-result-card[data-narrow-active="false"] {
    display: none;
  }
}

.pg-raw-pre {
  margin: 0;
  padding: 0.75rem;
  border: 1px solid var(--line);
  border-radius: 0.45rem;
  background: #f4f6f4;
  color: #192a26;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 0.82rem;
  line-height: 1.5;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  max-height: 16rem;
  overflow-y: auto;
}

.pg-table-scroll {
  overflow-x: auto;
}

.pg-table-scroll .data-table {
  min-width: 100%;
  font-size: 0.82rem;
}

.pg-table-scroll .data-table th,
.pg-table-scroll .data-table td {
  padding: 0.38rem 0.46rem;
}

.pg-table-scroll .data-table th {
  white-space: nowrap;
}

.pg-table-scroll .data-table td.pg-col-nowrap {
  white-space: nowrap;
}

.pg-table-scroll .data-table td.pg-col-wrap {
  white-space: normal;
  overflow-wrap: anywhere;
}
`;

function ensureStyles() {
  if (document.getElementById(STYLE_ID)) {
    return;
  }
  const style = document.createElement("style");
  style.id = STYLE_ID;
  style.textContent = SCOPED_CSS;
  document.head.appendChild(style);
}

function el(tag, props = {}, children = []) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === undefined || value === null) {
      continue;
    }
    if (key === "className") {
      node.className = value;
    } else if (key === "textContent") {
      node.textContent = String(value);
    } else if (key === "dataset") {
      for (const [dk, dv] of Object.entries(value)) {
        node.dataset[dk] = String(dv);
      }
    } else if (key in node && key !== "list") {
      node[key] = value;
    } else {
      node.setAttribute(key, String(value));
    }
  }
  for (const child of children) {
    if (child === null || child === undefined) {
      continue;
    }
    node.appendChild(typeof child === "string" ? document.createTextNode(child) : child);
  }
  return node;
}

function extractItems(payload) {
  if (Array.isArray(payload)) {
    return payload;
  }
  if (payload && Array.isArray(payload.items)) {
    return payload.items;
  }
  return [];
}

function formatBytes(bytes) {
  const num = Number(bytes || 0);
  if (num < 1024) {
    return `${num} B`;
  }
  if (num < 1024 * 1024) {
    return `${(num / 1024).toFixed(1)} KB`;
  }
  return `${(num / (1024 * 1024)).toFixed(2)} MB`;
}

function parseCustomTargetWords(text) {
  return text
    .split(/[\n,，;；]+/)
    .map((item) => item.trim())
    .filter((item) => item.length > 0);
}

function formatTokens(promptTokens, completionTokens) {
  if (promptTokens === null || promptTokens === undefined) {
    if (completionTokens === null || completionTokens === undefined) {
      return "Token: —";
    }
  }
  const pt = promptTokens ?? "—";
  const ct = completionTokens ?? "—";
  return `Token: 输入 ${pt} / 输出 ${ct}`;
}

const COORD_SPACE_HINTS = {
  normalized: "归一化坐标（0–1000）：模型输出相对比例，系统按正立烘焙尺寸自动映射回像素坐标。",
  pixels: "送图像素坐标（pixels）：模型直接输出送图实际分辨率像素坐标，适用于像素坐标协议模型。",
};

function sanitizeUploadErrorMessage(rawMessage) {
  const text = String(rawMessage || "").trim();
  if (!text) {
    return "素材上传或解码失败，请重新选择完好的图片或短视频文件。";
  }
  if (/cannot identify image file|image file is truncated|\/tmp\/|\/var\/|\.upload_raw/i.test(text)) {
    return "无法解码上传图像，请确认文件未损坏且为有效的 JPG/PNG/WebP 图片。";
  }
  return (
    text
      .replace(/(^|[\s:'"(])\/[^\s'"()]+['"]?/g, "$1")
      .replace(/\s{2,}/g, " ")
      .trim() || "素材上传失败，请重新选择文件。"
  );
}

function isVideoFileName(name) {
  return /\.(mp4|mov|mkv|avi|webm|m4v)$/i.test(String(name || ""));
}

export function mount(container, ctx = {}) {
  ensureStyles();
  const apiFetch = ctx.apiFetch ?? defaultApiFetch;
  const showToast = ctx.showToast ?? ctx.toast?.showToast ?? defaultShowToast;

  const state = {
    session: null,
    selectedFrameName: null,
    endpoints: Array.isArray(ctx.endpoints) ? ctx.endpoints : [],
    selectedEndpointIds: new Set(),
    targets: Array.isArray(ctx.targets) ? ctx.targets : [],
    selectedTargetIds: new Set(),
    targetSearch: "",
    mode: "TARGET_SIMULATION",
    promptText: "",
    customTargetsText: "",
    tileMode: "FULL",
    tileOverlap: 0.15,
    coordSpace: "normalized",
    showFiltered: true,
    zoom: 1,
    activeNarrowEndpointId: null,
    uploading: false,
    clearing: false,
    running: false,
    pendingUnuploadedFile: false,
    lastRun: null,
    errorMessage: "",
    uploadErrorMessage: "",
    infoMessage: "",
  };

  container.replaceChildren();
  const root = el("div", { className: "pg-root" });
  container.appendChild(root);

  const errorNotice = el("p", { className: "notice", hidden: true });
  const infoNotice = el("p", { className: "muted-note", hidden: true });
  root.appendChild(errorNotice);
  root.appendChild(infoNotice);

  function setError(message) {
    state.errorMessage = message ? String(message) : "";
    errorNotice.textContent = state.errorMessage;
    errorNotice.hidden = !state.errorMessage;
  }

  function setInfo(message) {
    state.infoMessage = message ? String(message) : "";
    infoNotice.textContent = state.infoMessage;
    infoNotice.hidden = !state.infoMessage;
  }

  // --- Section 1: Upload & Session Frames ---
  const fileInput = el("input", {
    type: "file",
    accept: ".jpg,.jpeg,.png,.webp,.mp4,.mov,.mkv,.avi,.webm,.m4v",
    "aria-label": "选择测试图片或短视频文件",
  });
  const intervalInput = el("input", {
    className: "pg-input-sm",
    type: "number",
    min: "0.5",
    max: "3600",
    step: "0.5",
    value: "2.0",
  });
  const maxFramesInput = el("input", {
    className: "pg-input-sm",
    type: "number",
    min: "1",
    max: "30",
    step: "1",
    value: "8",
  });
  const videoOptionsGroup = el("div", { className: "pg-row", hidden: true }, [
    el("label", { className: "inline-field" }, [
      el("span", { textContent: "视频抽帧间隔(秒)" }),
      intervalInput,
    ]),
    el("label", { className: "inline-field" }, [
      el("span", { textContent: "最大帧数" }),
      maxFramesInput,
    ]),
  ]);

  function syncVideoOptionsVisibility() {
    const pickedFile = fileInput.files?.[0];
    const showVideoOpts = pickedFile
      ? isVideoFileName(pickedFile.name)
      : state.session?.media_type === "VIDEO";
    videoOptionsGroup.hidden = !showVideoOpts;
  }

  const uploadBtn = el("button", {
    type: "button",
    className: "pg-primary",
    textContent: "上传素材",
  });
  const clearSessionBtn = el("button", {
    type: "button",
    className: "danger",
    textContent: "清理当前会话",
    disabled: true,
  });

  const uploadErrorText = el("span");
  const reselectFileBtn = el("button", {
    type: "button",
    textContent: "重新选择文件",
  });
  reselectFileBtn.addEventListener("click", () => {
    fileInput.value = "";
    setUploadError("");
    syncVideoOptionsVisibility();
    fileInput.focus?.();
    if (typeof fileInput.click === "function") {
      fileInput.click();
    }
  });
  const uploadErrorBox = el(
    "div",
    {
      className: "notice pg-upload-error",
      role: "alert",
      dataset: { tone: "danger" },
      hidden: true,
    },
    [uploadErrorText, reselectFileBtn]
  );

  function setUploadError(message) {
    state.uploadErrorMessage = message ? sanitizeUploadErrorMessage(message) : "";
    uploadErrorText.textContent = state.uploadErrorMessage;
    uploadErrorBox.hidden = !state.uploadErrorMessage;
  }

  const sessionMetaLine = el("p", {
    className: "muted-note",
    textContent: "尚未上传测试素材。支持单张图片（自动 EXIF 方向烘焙，<= 30 MB）或短视频（<= 500 MB）。",
  });
  const thumbStrip = el("div", { className: "pg-thumb-strip", hidden: true });
  const rawPreviewHost = el("div");

  const uploadSection = el("section", { className: "pg-section" }, [
    el("div", { className: "pg-toolbar" }, [
      el("h2", { textContent: "测试素材上传" }),
      el("div", { className: "pg-row" }, [clearSessionBtn]),
    ]),
    el("div", { className: "pg-row" }, [fileInput, videoOptionsGroup, uploadBtn]),
    uploadErrorBox,
    sessionMetaLine,
    thumbStrip,
    rawPreviewHost,
  ]);
  root.appendChild(uploadSection);

  // --- Section 2: Endpoints & Mode Configuration ---
  const refreshEndpointsBtn = el("button", { type: "button", textContent: "刷新节点" });
  const endpointGrid = el("div", { className: "pg-endpoint-grid" });
  const endpointHint = el("p", { className: "muted-note", hidden: true });

  const modeTargetBtn = el("button", {
    type: "button",
    className: "pg-mode-btn",
    textContent: "目标识别模拟",
  });
  modeTargetBtn.setAttribute("aria-pressed", "true");
  const modeFreeBtn = el("button", {
    type: "button",
    className: "pg-mode-btn",
    textContent: "自由提示词",
  });
  modeFreeBtn.setAttribute("aria-pressed", "false");

  // Free prompt controls
  const promptTextarea = el("textarea", {
    className: "pg-textarea",
    placeholder: "输入自定义提示词，例如：请描述图片中的关键目标与所在位置。",
  });
  const freePromptBox = el("div", { className: "pg-field", hidden: true }, [
    el("label", { textContent: "自定义提示词" }),
    promptTextarea,
  ]);

  // Target simulation controls
  const customTargetsTextarea = el("textarea", {
    className: "pg-textarea",
    placeholder: "输入测试目标词（逗号、分号或换行分隔），例如：挖掘机, 安全帽, 吊车",
  });
  const targetSearchInput = el("input", {
    className: "pg-input",
    type: "search",
    placeholder: "搜索对象库目标名称或分组...",
  });
  const targetPickerList = el("div", { className: "pg-target-list" });
  const targetPickerCount = el("span", { className: "muted-note", textContent: "已选对象库目标: 0" });
  const clearTargetsBtn = el("button", {
    type: "button",
    textContent: "清空已选",
    disabled: true,
  });

  const tileModeSelect = el("select", {}, [
    el("option", { value: "FULL", textContent: "整图 (FULL)" }),
    el("option", { value: "GRID_2X2", textContent: "2x2 切片 (GRID_2X2)" }),
    el("option", { value: "GRID_3X3", textContent: "3x3 切片 (GRID_3X3)" }),
  ]);
  const tileOverlapInput = el("input", {
    className: "pg-input-sm",
    type: "number",
    min: "0",
    max: "0.4",
    step: "0.05",
    value: "0.15",
  });
  const coordSpaceSelect = el(
    "select",
    { id: "pg-coord-space", "aria-label": "坐标空间" },
    [
      el("option", { value: "normalized", textContent: "归一化 0-1000 (normalized)" }),
      el("option", { value: "pixels", textContent: "送图像素坐标 (pixels)" }),
    ]
  );
  coordSpaceSelect.value = state.coordSpace;
  const coordSpaceHint = el("p", {
    className: "muted-note",
    style: "font-size: 0.8rem",
    textContent: COORD_SPACE_HINTS[state.coordSpace],
  });
  const showFilteredCheckbox = el("input", { type: "checkbox", checked: true });
  const paramErrorNote = el("p", {
    className: "fl-field-error",
    role: "alert",
    hidden: true,
  });

  function setParamError(message) {
    paramErrorNote.textContent = message || "";
    paramErrorNote.hidden = !message;
  }

  const detectParamsFieldset = el("fieldset", { className: "pg-detect-fieldset" }, [
    el("legend", { textContent: "检测参数（切片、坐标基准与护栏）" }),
    el("div", { className: "pg-row" }, [
      el("label", { className: "inline-field" }, [
        el("span", { textContent: "切片模式" }),
        tileModeSelect,
      ]),
      el("label", { className: "inline-field" }, [
        el("span", { textContent: "重叠比例 (0–0.4)" }),
        tileOverlapInput,
      ]),
      el("label", { className: "inline-field" }, [
        el("span", { textContent: "坐标空间" }),
        coordSpaceSelect,
      ]),
      el("label", { className: "checkbox-label" }, [
        showFilteredCheckbox,
        el("span", { textContent: "显示被护栏过滤框" }),
      ]),
    ]),
    coordSpaceHint,
    paramErrorNote,
  ]);

  const targetSimBox = el("div", { className: "pg-section" }, [
    el("div", { className: "pg-field" }, [
      el("label", { textContent: "自定义测试目标词" }),
      customTargetsTextarea,
    ]),
    el("div", { className: "pg-target-picker" }, [
      el("div", { className: "pg-toolbar" }, [
        el("strong", { textContent: "从对象库快捷选取（只读）" }),
        el("div", { className: "pg-row" }, [targetPickerCount, clearTargetsBtn]),
      ]),
      targetSearchInput,
      targetPickerList,
    ]),
    detectParamsFieldset,
  ]);

  const runBtn = el("button", {
    type: "button",
    className: "pg-primary",
    textContent: "开始测试",
    disabled: true,
  });

  const configSection = el("section", { className: "pg-section" }, [
    el("div", { className: "pg-toolbar" }, [
      el("h2", { textContent: "模型节点与测试模式" }),
      refreshEndpointsBtn,
    ]),
    endpointHint,
    endpointGrid,
    el("div", { className: "pg-toolbar" }, [
      el("div", { className: "pg-mode-group" }, [modeTargetBtn, modeFreeBtn]),
      runBtn,
    ]),
    freePromptBox,
    targetSimBox,
  ]);
  root.appendChild(configSection);

  // --- Section 3: Comparison Results (Pinned Summary + Aligned Cards + Collapsible Diagnostics) ---
  const resultsSummary = el("span", { className: "muted-note", textContent: "暂无测试结果" });
  const compareSummaryBar = el("div", { className: "pg-compare-summary-bar", hidden: true });
  const compareGrid = el("div", { className: "pg-compare-grid" });
  const resultsSection = el("section", { className: "pg-section" }, [
    el("div", { className: "pg-toolbar" }, [
      el("h2", { textContent: "多节点并排对比结果" }),
      resultsSummary,
    ]),
    compareSummaryBar,
    compareGrid,
  ]);
  root.appendChild(resultsSection);

  function updateControlsState() {
    uploadBtn.disabled = state.uploading || state.running || state.clearing;
    uploadBtn.textContent = state.uploading ? "上传处理中..." : "上传素材";
    clearSessionBtn.disabled = !state.session || state.running || state.uploading || state.clearing;
    clearSessionBtn.textContent = state.clearing ? "清理中..." : "清理当前会话";
    runBtn.disabled =
      state.running ||
      state.uploading ||
      state.clearing ||
      !state.session ||
      state.selectedEndpointIds.size === 0;
    runBtn.textContent = state.running ? "并发测试运行中..." : "开始测试";
  }

  function renderModeVisibility() {
    const isFree = state.mode === "FREE_PROMPT";
    modeTargetBtn.setAttribute("aria-pressed", String(!isFree));
    modeFreeBtn.setAttribute("aria-pressed", String(isFree));
    freePromptBox.hidden = !isFree;
    targetSimBox.hidden = isFree;
  }

  function renderEndpoints() {
    endpointGrid.replaceChildren();
    const enabled = state.endpoints.filter((ep) => ep.enabled && !ep.archived);
    const validIds = new Set(enabled.map((ep) => String(ep.endpoint_id)));
    for (const id of [...state.selectedEndpointIds]) {
      if (!validIds.has(id)) {
        state.selectedEndpointIds.delete(id);
      }
    }
    if (state.selectedEndpointIds.size === 0 && enabled.length > 0) {
      state.selectedEndpointIds.add(String(enabled[0].endpoint_id));
    }

    if (!enabled.length) {
      endpointHint.textContent = "暂无已启用的模型节点，请先在设置页添加并启用模型节点。";
      endpointHint.hidden = false;
      updateControlsState();
      return;
    }
    endpointHint.hidden = true;

    for (const ep of enabled) {
      const epId = String(ep.endpoint_id);
      const checked = state.selectedEndpointIds.has(epId);
      const checkbox = el("input", { type: "checkbox", checked });
      const card = el(
        "label",
        { className: "pg-endpoint-card", dataset: { selected: String(checked) } },
        [
          checkbox,
          el("div", {}, [
            el("div", { className: "pg-endpoint-title", textContent: ep.name || epId }),
            el("div", {
              className: "pg-endpoint-meta",
              textContent: `${ep.model || "—"} · ${ep.mode || "—"} · ${ep.parser_profile || "—"} · 并发 ${ep.max_concurrency ?? "—"}`,
            }),
          ]),
        ]
      );
      checkbox.addEventListener("change", () => {
        if (checkbox.checked) {
          state.selectedEndpointIds.add(epId);
        } else {
          state.selectedEndpointIds.delete(epId);
        }
        card.dataset.selected = String(checkbox.checked);
        updateControlsState();
      });
      endpointGrid.appendChild(card);
    }
    updateControlsState();
  }

  function renderTargetPicker() {
    targetPickerList.replaceChildren();
    const activeTargets = state.targets.filter((t) => !t.archived);
    const activeTargetIds = new Set(activeTargets.map((t) => String(t.target_id)));
    for (const id of [...state.selectedTargetIds]) {
      if (!activeTargetIds.has(String(id))) {
        state.selectedTargetIds.delete(id);
      }
    }
    targetPickerCount.textContent = `已选对象库目标: ${state.selectedTargetIds.size}`;
    clearTargetsBtn.disabled = state.selectedTargetIds.size === 0;
    const query = state.targetSearch.trim().toLowerCase();
    const filtered = query
      ? activeTargets.filter((t) => {
          const name = String(t.name || "").toLowerCase();
          const group = String(t.group_name || "").toLowerCase();
          const desc = String(t.description || "").toLowerCase();
          return name.includes(query) || group.includes(query) || desc.includes(query);
        })
      : activeTargets;

    if (!filtered.length) {
      targetPickerList.appendChild(
        el("span", {
          className: "muted-note",
          textContent: activeTargets.length ? "无匹配对象库目标。" : "对象库为空或尚未加载。",
        })
      );
      return;
    }

    for (const target of filtered.slice(0, 120)) {
      const tid = String(target.target_id);
      const checkbox = el("input", {
        type: "checkbox",
        checked: state.selectedTargetIds.has(tid),
      });
      checkbox.addEventListener("change", () => {
        if (checkbox.checked) {
          state.selectedTargetIds.add(tid);
        } else {
          state.selectedTargetIds.delete(tid);
        }
        targetPickerCount.textContent = `已选对象库目标: ${state.selectedTargetIds.size}`;
        clearTargetsBtn.disabled = state.selectedTargetIds.size === 0;
      });
      const labelText = target.group_name
        ? `${target.name} (${target.group_name})`
        : String(target.name);
      targetPickerList.appendChild(
        el("label", { className: "checkbox-label" }, [checkbox, el("span", { textContent: labelText })])
      );
    }
  }

  function getSelectedSessionFrame() {
    if (!state.session || !Array.isArray(state.session.frames) || !state.session.frames.length) {
      return null;
    }
    return (
      state.session.frames.find((f) => f.file_name === state.selectedFrameName) ??
      state.session.frames[0]
    );
  }

  let renderedThumbSessionId = null;
  let destroyed = false;
  let metadataSeq = 0;

  function bestEffortDeleteSession(sid) {
    if (!sid) {
      return;
    }
    apiFetch(`/api/playground/sessions/${encodeURIComponent(sid)}`, {
      method: "DELETE",
    }).catch(() => {});
  }

  function renderRawPreviewOnly() {
    rawPreviewHost.replaceChildren();
    if (!state.session) {
      return;
    }
    const activeFrame = getSelectedSessionFrame();
    if (!state.lastRun && activeFrame) {
      const caption = el("p", {
        className: "muted-note",
        textContent:
          `正立坐标基准预览: ${activeFrame.file_name} (${activeFrame.width}x${activeFrame.height})` +
          (activeFrame.target_t_ms !== null && activeFrame.target_t_ms !== undefined
            ? ` · PTS: ${formatPtsMs(activeFrame.actual_pts_ms)}`
            : ""),
      });
      const stageWrap = el("div");
      renderBboxViewer(
        stageWrap,
        {
          file_name: activeFrame.file_name,
          width: activeFrame.width,
          height: activeFrame.height,
          detections: [],
        },
        { imageUrl: activeFrame.image_url, showFiltered: false }
      );
      rawPreviewHost.appendChild(caption);
      rawPreviewHost.appendChild(stageWrap);
    }
  }

  function syncThumbSelectionInPlace() {
    for (const btn of thumbStrip.querySelectorAll(".pg-thumb-btn")) {
      if (btn.dataset.frameName === state.selectedFrameName) {
        btn.setAttribute("aria-current", "true");
      } else {
        btn.removeAttribute("aria-current");
      }
    }
  }

  function renderSessionFrames() {
    if (!state.session) {
      renderedThumbSessionId = null;
      thumbStrip.replaceChildren();
      rawPreviewHost.replaceChildren();
      sessionMetaLine.textContent =
        "尚未上传测试素材。支持单张图片（自动 EXIF 方向烘焙，<= 30 MB）或短视频（<= 500 MB）。";
      thumbStrip.hidden = true;
      updateControlsState();
      return;
    }

    const frames = state.session.frames || [];
    const activeFrame = getSelectedSessionFrame();
    if (activeFrame) {
      state.selectedFrameName = activeFrame.file_name;
    }

    sessionMetaLine.textContent =
      `会话 ${state.session.session_id} · ${state.session.media_type} · ${state.session.original_filename} · ` +
      `${frames.length} 帧 · 占用 ${formatBytes(state.session.size_bytes)}`;

    if (renderedThumbSessionId !== state.session.session_id) {
      renderedThumbSessionId = state.session.session_id;
      thumbStrip.replaceChildren();
      if (frames.length > 1) {
        thumbStrip.hidden = false;
        for (const frame of frames) {
          const img = el("img", {
            className: "pg-thumb-img",
            src: frame.image_url,
            alt: frame.file_name,
            loading: "lazy",
          });
          const label =
            frame.target_t_ms !== null && frame.target_t_ms !== undefined
              ? `#${frame.frame_index + 1} · ${(frame.target_t_ms / 1000).toFixed(1)}s`
              : `#${frame.frame_index + 1} · ${frame.file_name}`;
          const btn = el(
            "button",
            {
              type: "button",
              className: "pg-thumb-btn",
              dataset: { frameName: frame.file_name },
            },
            [img, el("span", { className: "pg-thumb-label", textContent: label })]
          );
          btn.addEventListener("click", () => {
            if (state.selectedFrameName === frame.file_name) {
              return;
            }
            state.selectedFrameName = frame.file_name;
            syncThumbSelectionInPlace();
            renderRawPreviewOnly();
            renderResults();
          });
          thumbStrip.appendChild(btn);
        }
      } else {
        thumbStrip.hidden = true;
      }
    }

    syncThumbSelectionInPlace();
    renderRawPreviewOnly();
    updateControlsState();
  }

  function renderDetectionRows(frameResult) {
    const detections = Array.isArray(frameResult.detections) ? frameResult.detections : [];
    const table = el("table", { className: "data-table" }, [
      el("thead", {}, [
        el("tr", {}, [
          el("th", { textContent: "目标" }),
          el("th", { textContent: "状态 / 过滤原因" }),
          el("th", { textContent: "坐标 (x, y, w, h)" }),
          el("th", { textContent: "置信度" }),
          el("th", { textContent: "切片" }),
        ]),
      ]),
    ]);
    const tbody = el("tbody");
    if (!detections.length) {
      tbody.appendChild(
        el("tr", {}, [
          el("td", {
            colSpan: 5,
            className: "muted-note",
            textContent: "无检测框记录。",
          }),
        ])
      );
    } else {
      for (const det of detections) {
        let statusText = "有效";
        if (det.filtered_reason) {
          statusText = `已过滤: ${det.filtered_reason}`;
        } else if (det.suppressed_by !== null && det.suppressed_by !== undefined) {
          statusText = `NMS 抑制 (#${det.suppressed_by})`;
        } else if (det.touches_tile_edge) {
          statusText = "有效 (触切片边)";
        }
        const coordText = `${Number(det.x).toFixed(1)}, ${Number(det.y).toFixed(1)}, ${Number(det.w).toFixed(1)}, ${Number(det.h).toFixed(1)}`;
        const confText =
          det.confidence !== null && det.confidence !== undefined
            ? Number(det.confidence).toFixed(3)
            : "—";
        tbody.appendChild(
          el("tr", {}, [
            el("td", { className: "pg-col-nowrap", textContent: det.target_name || det.target_id }),
            el("td", { className: "pg-col-wrap", textContent: statusText }),
            el("td", { className: "pg-col-wrap", textContent: coordText }),
            el("td", { className: "pg-col-nowrap", textContent: confText }),
            el("td", { className: "pg-col-nowrap", textContent: String(det.tile_index ?? 0) }),
          ])
        );
      }
    }
    table.appendChild(tbody);
    return el("div", { className: "pg-table-scroll" }, [table]);
  }

  function renderJudgmentTable(frameResult) {
    const judgments = Array.isArray(frameResult.judgments) ? frameResult.judgments : [];
    const table = el("table", { className: "data-table" }, [
      el("thead", {}, [
        el("tr", {}, [
          el("th", { textContent: "目标" }),
          el("th", { textContent: "判定" }),
          el("th", { textContent: "视图覆盖" }),
          el("th", { textContent: "原因" }),
        ]),
      ]),
    ]);
    const tbody = el("tbody");
    for (const item of judgments) {
      const pill = el("span", {
        className: "label-pill",
        dataset: { state: item.status },
        textContent: formatTargetLabel(item),
      });
      const judged = Number(item.positive_views || 0) + Number(item.negative_views || 0);
      const cov = `${judged}/${item.total_views ?? 1}${item.partial_coverage ? "（不完整）" : ""}`;
      tbody.appendChild(
        el("tr", {}, [
          el("td", { className: "pg-col-nowrap", textContent: item.name || item.target_id }),
          el("td", { className: "pg-col-nowrap" }, [pill]),
          el("td", { className: "pg-col-nowrap", textContent: cov }),
          el("td", { className: "pg-col-wrap", textContent: item.reasons?.length ? item.reasons.join("; ") : "—" }),
        ])
      );
    }
    table.appendChild(tbody);
    return el("div", { className: "pg-table-scroll" }, [table]);
  }

  function renderResults() {
    compareGrid.replaceChildren();
    compareSummaryBar.replaceChildren();

    const activeSessionFrame = getSelectedSessionFrame();
    const activeFrameName =
      state.selectedFrameName ??
      (state.lastRun?.frames?.[0]?.file_name || activeSessionFrame?.file_name || null);

    if (state.running) {
      compareSummaryBar.hidden = true;
      const nodeCount = state.selectedEndpointIds.size;
      resultsSummary.textContent = `运行中：正在并发试测 ${nodeCount} 个节点（${activeFrameName || "当前素材"}）...`;
      compareGrid.appendChild(
        el("div", { className: "notice", dataset: { tone: "info" }, role: "status" }, [
          el("span", {
            textContent: `正在向 ${nodeCount} 个模型节点并发发送请求，结果返回后将按同帧对齐展示...`,
          }),
        ])
      );
      return;
    }

    if (!state.lastRun || !Array.isArray(state.lastRun.results)) {
      compareSummaryBar.hidden = true;
      resultsSummary.textContent = "暂无测试结果";
      compareGrid.appendChild(
        el("p", {
          className: "muted-note",
          textContent: "上传素材并选择至少 1 个模型节点后，点击“开始测试”查看并排对比结果。",
        })
      );
      return;
    }

    const run = state.lastRun;
    const epEntries = run.results.map((epResult) => {
      const frameResult =
        (epResult.frames || []).find((f) => f.file_name === activeFrameName) ??
        (epResult.frames || [])[0] ??
        null;
      const cardOk = frameResult ? Boolean(frameResult.ok) : Boolean(epResult.ok);
      const cardErrCode = frameResult ? frameResult.error_code : epResult.error_code;
      const validCnt = Array.isArray(frameResult?.valid_detections)
        ? frameResult.valid_detections.length
        : Array.isArray(frameResult?.detections)
          ? frameResult.detections.filter(
              (d) =>
                (d.filtered_reason === null || d.filtered_reason === undefined) &&
                (d.suppressed_by === null || d.suppressed_by === undefined)
            ).length
          : 0;
      const positiveJudgmentCnt = Array.isArray(frameResult?.judgments)
        ? frameResult.judgments.filter(
            (j) => j.status === "PRESENT" || j.status === "POSITIVE"
          ).length
        : 0;
      const isClassification = epResult.mode === "CLASSIFICATION";
      const latencyMs = frameResult ? frameResult.latency_ms : epResult.latency_ms;
      return {
        epResult,
        frameResult,
        cardOk,
        cardErrCode,
        validCnt,
        positiveJudgmentCnt,
        isClassification,
        latencyMs,
      };
    });

    const okCount = epEntries.filter((e) => e.cardOk).length;
    const failCount = epEntries.length - okCount;
    const runStatusText =
      failCount === 0
        ? `全部成功（${okCount}/${epEntries.length}）`
        : okCount > 0
          ? `部分失败（成功 ${okCount} / 失败 ${failCount}）`
          : `全部失败（0/${epEntries.length} 成功）`;
    resultsSummary.textContent =
      `${runStatusText} · ${run.mode === "FREE_PROMPT" ? "自由提示词" : `目标模拟 (${run.tile_mode})`} · ` +
      `当前帧: ${activeFrameName || "—"}`;

    if (
      !state.activeNarrowEndpointId ||
      !epEntries.some((e) => String(e.epResult.endpoint_id) === String(state.activeNarrowEndpointId))
    ) {
      state.activeNarrowEndpointId = epEntries[0] ? String(epEntries[0].epResult.endpoint_id) : null;
    }

    // Pinned Top Comparison Summary Bar (frame + zoom + all node summaries/switchers)
    compareSummaryBar.hidden = false;
    const barTop = el("div", { className: "pg-compare-bar-top" });
    const frameIndicator = el("strong", {
      style: "font-size: 0.86rem",
      textContent: `当前帧：${activeFrameName || "—"}${
        activeSessionFrame ? ` (${activeSessionFrame.width}x${activeSessionFrame.height})` : ""
      } · ${runStatusText}`,
    });
    const zoomControls = el("div", { className: "pg-row" }, [
      el("span", { className: "muted-note", style: "font-size: 0.8rem", textContent: "缩放：" }),
      ...[1, 1.5, 2].map((lvl) => {
        const zBtn = el("button", {
          type: "button",
          className: "fl-review-zoom-btn",
          style: "padding: 0.2rem 0.48rem; font-size: 0.78rem",
          textContent: `${Math.round(lvl * 100)}%`,
        });
        zBtn.setAttribute("aria-pressed", String(state.zoom === lvl));
        zBtn.addEventListener("click", () => {
          state.zoom = lvl;
          renderResults();
        });
        return zBtn;
      }),
    ]);
    barTop.appendChild(frameIndicator);
    barTop.appendChild(zoomControls);
    compareSummaryBar.appendChild(barTop);

    const chipStrip = el("div", {
      className: "pg-node-chip-strip",
      role: "group",
      "aria-label": "对比节点摘要与切换",
    });
    for (const entry of epEntries) {
      const epId = String(entry.epResult.endpoint_id);
      const isSelectedNarrow = epId === String(state.activeNarrowEndpointId);
      const hasHit = entry.isClassification
        ? entry.positiveJudgmentCnt > 0
        : entry.validCnt > 0;
      const chipStatusText = !entry.cardOk
        ? `失败 (${entry.cardErrCode || "ERROR"})`
        : run.mode === "TARGET_SIMULATION"
          ? hasHit
            ? entry.isClassification
              ? `命中 ${entry.positiveJudgmentCnt} 类`
              : `命中 ${entry.validCnt} 框`
            : "成功 · 零命中"
          : "成功";
      const chipTone = !entry.cardOk
        ? "false"
        : run.mode === "TARGET_SIMULATION" && !hasHit
          ? "zero"
          : "true";
      const chip = el(
        "button",
        {
          type: "button",
          className: "pg-node-chip",
          dataset: { endpointId: epId, ok: String(entry.cardOk) },
        },
        [
          el("span", { textContent: entry.epResult.endpoint_name || epId }),
          el("span", {
            className: "pg-status-badge",
            dataset: { ok: chipTone },
            textContent: chipStatusText,
          }),
          el("span", {
            className: "muted-note",
            style: "font-size: 0.78rem; font-weight: 500",
            textContent: `${entry.latencyMs ?? 0} ms`,
          }),
        ]
      );
      chip.setAttribute("aria-pressed", String(isSelectedNarrow));
      chip.addEventListener("click", () => {
        state.activeNarrowEndpointId = epId;
        renderResults();
      });
      chipStrip.appendChild(chip);
    }
    compareSummaryBar.appendChild(chipStrip);

    for (const entry of epEntries) {
      const {
        epResult,
        frameResult,
        cardOk,
        cardErrCode,
        validCnt,
        positiveJudgmentCnt,
        isClassification,
        latencyMs,
      } = entry;
      const epId = String(epResult.endpoint_id);
      const isNarrowActive = epId === String(state.activeNarrowEndpointId);
      const card = el("article", {
        className: "pg-result-card",
        dataset: { endpointId: epId, narrowActive: String(isNarrowActive) },
      });

      const hasHit = isClassification ? positiveJudgmentCnt > 0 : validCnt > 0;
      const badgeText = !cardOk
        ? `失败 · ${cardErrCode || "ERROR"}`
        : run.mode === "TARGET_SIMULATION"
          ? hasHit
            ? isClassification
              ? `成功 · 命中 ${positiveJudgmentCnt} 类`
              : `成功 · 命中 ${validCnt} 框`
            : "成功 · 零命中"
          : "成功";
      const badgeTone = !cardOk
        ? "false"
        : run.mode === "TARGET_SIMULATION" && !hasHit
          ? "zero"
          : "true";

      const badge = el("span", {
        className: "pg-status-badge",
        dataset: { ok: badgeTone },
        textContent: badgeText,
      });
      card.appendChild(
        el("div", { className: "pg-result-header" }, [
          el("div", {}, [
            el("h3", { textContent: epResult.endpoint_name || epResult.endpoint_id }),
            el("p", {
              className: "pg-endpoint-meta",
              textContent: `${epResult.model} · ${epResult.mode} (${epResult.parser_profile})`,
            }),
          ]),
          badge,
        ])
      );

      const pTokens = frameResult ? frameResult.prompt_tokens : epResult.prompt_tokens;
      const cTokens = frameResult ? frameResult.completion_tokens : epResult.completion_tokens;
      const finishReason = frameResult?.finish_reason ?? "—";

      card.appendChild(
        el("div", { className: "pg-metrics-bar" }, [
          el("span", { textContent: `耗时: ${latencyMs ?? 0} ms` }),
          el("span", { textContent: formatTokens(pTokens, cTokens) }),
          el("span", { textContent: `finish: ${finishReason}` }),
        ])
      );

      // Canvas ALWAYS rendered immediately after fixed header+metrics so succeeded & failed cards align at top (<= 4px).
      const imageSourceFrame = frameResult || activeSessionFrame;
      if (imageSourceFrame && imageSourceFrame.width > 0 && imageSourceFrame.height > 0) {
        const viewerHost = el("div", { className: "pg-viewer-host" });
        renderBboxViewer(
          viewerHost,
          {
            file_name: imageSourceFrame.file_name,
            width: imageSourceFrame.width,
            height: imageSourceFrame.height,
            detections:
              cardOk && Array.isArray(frameResult?.detections) ? frameResult.detections : [],
          },
          {
            imageUrl: imageSourceFrame.image_url,
            showFiltered: state.showFiltered,
            zoom: state.zoom,
            maxHeight: "24rem",
          }
        );
        card.appendChild(viewerHost);
      }

      // Error explanation placed BELOW the aligned image so it never pushes the canvas downward.
      const errMsg = frameResult ? frameResult.error_message : epResult.error_message;
      if (errMsg || !cardOk) {
        card.appendChild(
          el("p", {
            className: "notice",
            dataset: { tone: "danger" },
            textContent: errMsg || `请求失败（${cardErrCode || "ERROR"}），原图仅供同帧对照。`,
          })
        );
      }

      if (frameResult) {
        if (run.mode === "TARGET_SIMULATION") {
          const filteredCnt = (frameResult.filtered_detections || []).length;
          const suppressedCnt = (frameResult.suppressed_detections || []).length;
          card.appendChild(
            el("p", {
              className: "muted-note",
              style: "font-size: 0.82rem",
              textContent:
                `尺寸 ${frameResult.width}x${frameResult.height} · 有效框 ${validCnt} · ` +
                `过滤框 ${filteredCnt} · NMS 抑制 ${suppressedCnt}` +
                (frameResult.target_t_ms !== null && frameResult.target_t_ms !== undefined
                  ? ` · PTS: ${formatPtsMs(frameResult.actual_pts_ms)}`
                  : ""),
            })
          );

          const diagDisclosure = el("details", { className: "fl-disclosure" }, [
            el("summary", {
              textContent: `逐目标判定与检测框明细（有效 ${validCnt} · 过滤 ${filteredCnt}）`,
            }),
            el("div", { className: "fl-disclosure-body" }, [
              renderJudgmentTable(frameResult),
              renderDetectionRows(frameResult),
            ]),
          ]);
          card.appendChild(diagDisclosure);
        }

        const rawPre = el("pre", { className: "pg-raw-pre" });
        // SECURITY: strictly assign textContent to block XSS from raw model text.
        rawPre.textContent =
          frameResult.raw_text !== undefined && frameResult.raw_text !== null && frameResult.raw_text !== ""
            ? String(frameResult.raw_text)
            : "(无原始响应文本)";
        const rawDisclosure = el("details", { className: "fl-disclosure" }, [
          el("summary", { textContent: "模型原始输出（纯文本）" }),
          el("div", { className: "fl-disclosure-body" }, [rawPre]),
        ]);
        if (run.mode === "FREE_PROMPT") {
          rawDisclosure.open = true;
        }
        card.appendChild(rawDisclosure);
      }

      compareGrid.appendChild(card);
    }
  }

  async function loadMetadata() {
    const seq = ++metadataSeq;
    const [epRes, tgtRes] = await Promise.allSettled([
      apiFetch("/api/endpoints"),
      apiFetch("/api/targets"),
    ]);
    if (destroyed || seq !== metadataSeq) {
      return;
    }
    const failures = [];
    if (epRes.status === "fulfilled") {
      state.endpoints = extractItems(epRes.value);
    } else {
      failures.push(epRes.reason?.message || "加载模型节点失败");
    }
    if (tgtRes.status === "fulfilled") {
      state.targets = extractItems(tgtRes.value);
    } else {
      failures.push(tgtRes.reason?.message || "加载目标对象库失败");
    }
    renderEndpoints();
    renderTargetPicker();
    if (failures.length) {
      const msg = failures.join("；");
      setError(msg);
      showToast(msg, "error");
    }
  }

  async function handleUpload() {
    if (state.uploading || state.running || state.clearing) {
      return;
    }
    const file = fileInput.files?.[0];
    if (!file) {
      setUploadError("请先选择要上传的图片或短视频文件。");
      return;
    }
    const isVideoUpload = isVideoFileName(file.name);
    const form = new FormData();
    form.append("file", file);
    if (isVideoUpload) {
      const rawInterval = String(intervalInput.value ?? "").trim();
      const parsedInterval = Number(rawInterval);
      if (!rawInterval || !Number.isFinite(parsedInterval) || parsedInterval < 0.5 || parsedInterval > 3600) {
        setUploadError("视频抽帧间隔必须在 0.5–3600 秒之间。");
        return;
      }
      const rawMaxFrames = String(maxFramesInput.value ?? "").trim();
      const parsedMaxFrames = Number(rawMaxFrames);
      if (
        !rawMaxFrames ||
        !Number.isInteger(parsedMaxFrames) ||
        parsedMaxFrames < 1 ||
        parsedMaxFrames > 30
      ) {
        setUploadError("最大帧数必须是 1–30 之间的整数。");
        return;
      }
      form.append("interval_sec", String(parsedInterval));
      form.append("max_frames", String(parsedMaxFrames));
    }

    const previousSid = state.session?.session_id ?? null;
    const pickedAtUploadStart = fileInput.files?.[0] || null;
    setError("");
    setUploadError("");
    setInfo("");
    state.uploading = true;
    state.pendingUnuploadedFile = false;
    updateControlsState();
    try {
      const uploaded = await apiFetch("/api/playground/upload", {
        method: "POST",
        body: form,
      });
      if (destroyed) {
        bestEffortDeleteSession(uploaded?.session_id);
        return;
      }
      const pickedNow = fileInput.files?.[0] || null;
      if (pickedNow && pickedAtUploadStart && pickedNow !== pickedAtUploadStart) {
        bestEffortDeleteSession(uploaded?.session_id);
        state.pendingUnuploadedFile = true;
        setInfo("上传期间已更换待传文件，请重新点击“上传素材”后再开始测试。");
        return;
      }
      state.session = uploaded;
      state.selectedFrameName = uploaded.frames?.[0]?.file_name ?? null;
      state.lastRun = null;
      state.pendingUnuploadedFile = false;
      if (previousSid && previousSid !== uploaded.session_id) {
        bestEffortDeleteSession(previousSid);
      }
      syncVideoOptionsVisibility();
      setInfo(`素材已上传并完成预处理：共 ${uploaded.frame_count} 帧。`);
      renderSessionFrames();
      renderResults();
    } catch (error) {
      if (!destroyed) {
        setUploadError(error.message || "素材上传失败");
      }
    } finally {
      state.uploading = false;
      if (!destroyed) {
        updateControlsState();
      }
    }
  }

  function clearLocalSessionState(infoText, toastType = "info") {
    state.session = null;
    state.selectedFrameName = null;
    state.lastRun = null;
    state.activeNarrowEndpointId = null;
    fileInput.value = "";
    syncVideoOptionsVisibility();
    setError("");
    setUploadError("");
    setParamError("");
    setInfo(infoText);
    showToast(infoText, toastType);
    renderSessionFrames();
    renderResults();
  }

  async function handleClearSession() {
    if (!state.session || state.clearing || state.running || state.uploading) {
      return;
    }
    const sid = state.session.session_id;
    setError("");
    state.clearing = true;
    updateControlsState();
    try {
      await apiFetch(`/api/playground/sessions/${encodeURIComponent(sid)}`, {
        method: "DELETE",
      });
      if (destroyed) {
        return;
      }
      if (state.session?.session_id === sid) {
        clearLocalSessionState(`会话 ${sid} 已清理。`, "info");
      }
    } catch (error) {
      if (destroyed) {
        return;
      }
      if (error && error.status === 404) {
        if (state.session?.session_id === sid) {
          clearLocalSessionState(`会话 ${sid} 已过期或不存在，已清理本地状态。`, "info");
        }
      } else {
        setError(error.message || "清理会话失败");
      }
    } finally {
      state.clearing = false;
      if (!destroyed) {
        updateControlsState();
      }
    }
  }

  async function handleRun() {
    if (state.running || state.uploading || state.clearing) {
      return;
    }
    if (state.pendingUnuploadedFile) {
      setError("已选择新素材但尚未上传，请先点击“上传素材”再开始测试。");
      return;
    }
    if (!state.session) {
      setError("请先上传测试素材。");
      return;
    }
    const endpointIds = [...state.selectedEndpointIds];
    if (!endpointIds.length) {
      setError("请至少勾选 1 个已启用的模型节点。");
      return;
    }

    const payload = {
      session_id: state.session.session_id,
      endpoint_ids: endpointIds,
      mode: state.mode,
    };

    if (state.mode === "FREE_PROMPT") {
      const prompt = promptTextarea.value.trim();
      if (!prompt) {
        setError("请输入自由提示词。");
        return;
      }
      payload.prompt = prompt;
    } else {
      const customWords = parseCustomTargetWords(customTargetsTextarea.value);
      const targetIds = [...state.selectedTargetIds];
      if (!customWords.length && !targetIds.length) {
        setError("请输入至少 1 个测试目标词或从对象库勾选目标。");
        return;
      }
      const rawOverlap = String(tileOverlapInput.value ?? "").trim();
      const parsedOverlap = Number(rawOverlap);
      if (
        !rawOverlap ||
        !Number.isFinite(parsedOverlap) ||
        parsedOverlap < 0 ||
        parsedOverlap > 0.4
      ) {
        setParamError("切片重叠比例必须在 0–0.4 之间（如需关闭重叠请显式输入 0）。");
        tileOverlapInput.focus?.();
        return;
      }
      setParamError("");
      payload.targets = customWords;
      payload.target_ids = targetIds;
      payload.tile_mode = tileModeSelect.value || "FULL";
      payload.tile_overlap = parsedOverlap;
      const coordSpace = coordSpaceSelect.value === "pixels" ? "pixels" : "normalized";
      state.coordSpace = coordSpace;
      payload.coord_space = coordSpace;
    }

    setError("");
    setParamError("");
    setInfo("");
    state.running = true;
    updateControlsState();
    renderResults();
    try {
      const runResult = await apiFetch("/api/playground/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (destroyed) {
        return;
      }
      if (state.session?.session_id !== payload.session_id) {
        return;
      }
      state.lastRun = runResult;
      renderSessionFrames();
    } catch (error) {
      if (!destroyed && state.session?.session_id === payload.session_id) {
        setError(error.message || "测试运行失败");
      }
    } finally {
      state.running = false;
      if (!destroyed) {
        updateControlsState();
        renderResults();
      }
    }
  }

  fileInput.addEventListener("change", () => {
    setUploadError("");
    if (fileInput.files?.[0]) {
      state.pendingUnuploadedFile = true;
    }
    syncVideoOptionsVisibility();
  });
  tileOverlapInput.addEventListener("input", () => setParamError(""));
  uploadBtn.addEventListener("click", handleUpload);
  clearSessionBtn.addEventListener("click", handleClearSession);
  clearTargetsBtn.addEventListener("click", () => {
    state.selectedTargetIds.clear();
    renderTargetPicker();
  });
  refreshEndpointsBtn.addEventListener("click", loadMetadata);
  runBtn.addEventListener("click", handleRun);

  modeTargetBtn.addEventListener("click", () => {
    state.mode = "TARGET_SIMULATION";
    renderModeVisibility();
  });
  modeFreeBtn.addEventListener("click", () => {
    state.mode = "FREE_PROMPT";
    renderModeVisibility();
  });
  targetSearchInput.addEventListener("input", () => {
    state.targetSearch = targetSearchInput.value;
    renderTargetPicker();
  });
  coordSpaceSelect.addEventListener("change", () => {
    state.coordSpace = coordSpaceSelect.value === "pixels" ? "pixels" : "normalized";
    coordSpaceHint.textContent = COORD_SPACE_HINTS[state.coordSpace];
  });
  showFilteredCheckbox.addEventListener("change", () => {
    state.showFiltered = showFilteredCheckbox.checked;
    renderResults();
  });

  syncVideoOptionsVisibility();
  renderModeVisibility();
  renderEndpoints();
  renderTargetPicker();
  renderSessionFrames();
  renderResults();
  loadMetadata();

  function cleanup() {
    destroyed = true;
    metadataSeq += 1;
    const activeSid = state.session?.session_id ?? null;
    state.session = null;
    state.selectedFrameName = null;
    state.lastRun = null;
    renderedThumbSessionId = null;
    bestEffortDeleteSession(activeSid);
    container.replaceChildren();
  }

  return {
    refresh: loadMetadata,
    unmount: cleanup,
    destroy: cleanup,
  };
}
