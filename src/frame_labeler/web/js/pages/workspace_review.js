import { apiFetch as defaultApiFetch } from "../api.js";
import {
  formatPtsMs,
  renderBboxViewer,
} from "../components/bbox_viewer.js";
import { showToast as defaultShowToast } from "../components/toast.js";

const STYLE_ID = "fl-review-styles";
const SVG_NS = "http://www.w3.org/2000/svg";
const THUMB_SIZE = 320;

const THUMB_PALETTE = [
  "#165dff",
  "#00b42a",
  "#ff7d00",
  "#722ed1",
  "#f53f3f",
  "#0fc6c2",
  "#f5319d",
  "#9fdb1d",
];

const SCOPED_CSS = `
.fl-review-root {
  display: grid;
  gap: 0.85rem;
}

.fl-review-toolbar {
  display: grid;
  gap: 0.55rem;
  padding: 0.72rem 0.9rem;
  border: 1px solid var(--line);
  border-radius: var(--radius-md);
  background: var(--surface-subtle);
}

.fl-review-filter-primary {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.45rem 0.6rem;
}

.fl-review-filter-primary select {
  padding: 0.36rem 0.6rem;
  font-size: 0.84rem;
  max-width: 13rem;
}

.fl-review-filter-primary button {
  padding: 0.36rem 0.68rem;
  font-size: 0.83rem;
}

.fl-review-filter-spacer {
  margin-left: auto;
  display: inline-flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.45rem;
}

.fl-review-more-filters {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(11.5rem, 1fr));
  gap: 0.6rem 0.75rem;
  padding-top: 0.6rem;
  border-top: 1px solid var(--line);
  align-items: end;
}

.fl-review-bar-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.45rem 0.75rem;
}

.fl-review-batch-strip {
  padding: 0.55rem 0.82rem;
  border: 1px solid var(--ink);
  border-radius: var(--radius-md);
  background: var(--paper);
}

.fl-review-btn-group {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.38rem;
}

.fl-review-mode-btn[aria-pressed="true"],
.fl-review-zoom-btn[aria-pressed="true"] {
  border-color: var(--ink);
  background: var(--ink);
  color: #ffffff;
  font-weight: 500;
}

.fl-review-shortcut-hint {
  font-size: 0.79rem;
  color: var(--muted);
}

.fl-review-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(15.5rem, 1fr));
  gap: 0.85rem;
}

.fl-review-card {
  display: grid;
  grid-template-rows: auto auto 1fr auto;
  gap: 0.5rem;
  padding: 0.7rem;
  border: 1px solid var(--line);
  border-radius: var(--radius-md);
  background: var(--paper);
  box-shadow: var(--shadow-xs);
  transition: border-color 150ms ease, box-shadow 150ms ease, transform 150ms ease;
}

.fl-review-card:hover {
  border-color: var(--line-strong);
  box-shadow: var(--shadow-sm);
}

.fl-review-card[data-selected="true"] {
  border-color: var(--accent);
  background: var(--accent-soft);
  box-shadow: 0 0 0 1px var(--accent-border);
}

.fl-review-card[data-deleted="true"] {
  border-color: var(--danger-border);
  background: var(--danger-bg);
}

.fl-review-card-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.4rem;
}

.fl-review-thumb-wrap {
  position: relative;
  width: 100%;
  max-height: 15rem;
  aspect-ratio: 16 / 9;
  border: 1px solid rgba(15, 23, 42, 0.14);
  border-radius: var(--radius-sm);
  overflow: hidden;
  background: var(--canvas-bg);
  cursor: pointer;
}

.fl-review-card[data-deleted="true"] .fl-review-thumb-img {
  opacity: 0.42;
  filter: grayscale(0.55);
}

.fl-review-thumb-img,
.fl-review-thumb-svg {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  display: block;
}

.fl-review-thumb-img {
  object-fit: contain;
}

.fl-review-thumb-svg {
  pointer-events: none;
}

.fl-review-badges {
  display: flex;
  flex-wrap: wrap;
  gap: 0.3rem;
}

.fl-review-card-meta {
  display: grid;
  gap: 0.2rem;
  font-size: 0.8rem;
  color: var(--muted);
  overflow-wrap: anywhere;
  font-variant-numeric: tabular-nums;
}

.fl-review-card-title {
  font-size: 0.84rem;
  font-weight: 640;
  color: var(--ink);
  overflow-wrap: anywhere;
}

.fl-review-card-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.4rem;
  padding-top: 0.45rem;
  border-top: 1px solid var(--line);
}

.fl-review-card-actions button {
  padding: 0.3rem 0.62rem;
  font-size: 0.8rem;
}

.fl-review-pager {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.55rem;
  padding-top: 0.65rem;
  border-top: 1px solid var(--line);
}

.fl-review-detail-shell {
  display: grid;
  gap: 0.55rem;
}

.fl-review-detail-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.4rem 0.65rem;
  padding: 0.48rem 0.75rem;
  border: 1px solid var(--line);
  border-radius: var(--radius-md);
  background: var(--surface-subtle);
}

.fl-review-detail-bar button {
  padding: 0.32rem 0.64rem;
  font-size: 0.82rem;
}

.fl-review-detail-meta-strip {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.3rem 0.65rem;
  padding: 0 0.15rem;
}

.fl-review-detail-title-inline {
  margin: 0;
  font-size: 0.86rem;
  font-weight: 650;
  color: var(--ink);
  max-width: 24rem;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-family: var(--font-mono);
}

.fl-review-risk-group {
  display: inline-flex;
  align-items: center;
  gap: 0.35rem;
  padding-left: 0.55rem;
  border-left: 1px solid var(--line);
}

.fl-review-detail-workspace {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 23rem;
  gap: 0.9rem;
  align-items: start;
}

.fl-review-canvas-col {
  display: grid;
  gap: 0.55rem;
  min-width: 0;
}

.fl-review-canvas-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.4rem 0.75rem;
}

.fl-review-zoom-btn {
  padding: 0.24rem 0.56rem;
  font-size: 0.78rem;
}

.fl-review-targets-col {
  display: grid;
  gap: 0.5rem;
  min-width: 0;
  padding: 0.75rem 0.85rem;
  border: 1px solid var(--line);
  border-radius: var(--radius-md);
  background: var(--surface-subtle);
}

.fl-review-target-list {
  display: grid;
  gap: 0.4rem;
  max-height: calc(100vh - 20rem);
  overflow-y: auto;
  padding-right: 0.15rem;
}

.fl-review-target-item {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  align-items: center;
  gap: 0.35rem;
}

.fl-target-toggle-btn {
  width: 100%;
  height: auto;
  display: grid;
  gap: 3px;
  text-align: left;
  justify-content: stretch;
  padding: 8px 10px;
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
  background: var(--paper);
  font-weight: 500;
  font-size: 13px;
  line-height: 1.35;
}

.fl-target-toggle-btn:hover {
  border-color: var(--line-strong);
  background: var(--surface-subtle);
}

.fl-target-toggle-btn[aria-pressed="true"] {
  border-color: var(--accent);
  background: var(--accent-soft);
}

.fl-target-toggle-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.fl-target-name-wrap {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  min-width: 0;
  flex: 1;
}

.fl-target-swatch {
  width: 9px;
  height: 9px;
  border-radius: 3px;
  flex-shrink: 0;
}

.fl-target-toggle-name {
  font-weight: 600;
  color: var(--ink);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.fl-target-toggle-meta {
  font-size: 12px;
  color: var(--muted);
  overflow-wrap: anywhere;
  font-variant-numeric: tabular-nums;
}

.fl-target-gray-btn {
  height: 26px;
  padding: 0 8px;
  font-size: 12px;
  white-space: nowrap;
}

.fl-review-sub-section {
  display: grid;
  gap: 8px;
}

@media (max-width: 1260px) {
  .fl-review-detail-workspace {
    grid-template-columns: minmax(0, 1fr) 17.5rem;
    gap: 12px;
  }
}

@media (max-width: 960px) {
  .fl-review-detail-workspace {
    grid-template-columns: minmax(0, 1fr);
    gap: 10px;
  }

  .fl-review-detail-shell .bbox-stage {
    max-height: min(38vh, 290px);
  }

  .fl-review-detail-shell .bbox-viewport {
    max-height: min(39vh, 300px);
  }

  .fl-review-target-list {
    grid-template-columns: repeat(2, minmax(0, 1fr));
    max-height: none;
    overflow: visible;
    gap: 6px 8px;
  }

  .fl-review-targets-col {
    padding: 10px 12px;
    gap: 6px;
  }

  .fl-target-toggle-btn {
    padding: 6px 8px;
    font-size: 12px;
  }
}

@media (max-width: 720px) {
  .fl-review-target-list {
    grid-template-columns: minmax(0, 1fr);
  }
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

function colorForTarget(targetId) {
  let hash = 0;
  const text = String(targetId ?? "");
  for (let i = 0; i < text.length; i += 1) {
    hash = (hash * 31 + text.charCodeAt(i)) >>> 0;
  }
  return THUMB_PALETTE[hash % THUMB_PALETTE.length];
}

function makeBadge(text, tone = "default") {
  const span = document.createElement("span");
  span.className = "fl-status-badge";
  if (tone !== "default") {
    span.dataset.tone = tone;
  }
  span.textContent = String(text);
  return span;
}

function createSvgEl(tag, attrs = {}) {
  const el = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) {
    el.setAttribute(k, String(v));
  }
  return el;
}

const NON_EDITABLE_INPUT_TYPES = new Set([
  "checkbox",
  "radio",
  "button",
  "submit",
  "reset",
]);

const TERMINAL_BATCH_STATUSES = new Set(["SUCCEEDED", "FAILED"]);
const REVIEW_NOT_READY_MESSAGE =
  "该帧仍有未完成批次，待全部计划批次进入终态后可确认复核";

const INFERENCE_STATUS_LABELS = {
  COMPLETE: ["推理完成", "ok"],
  PARTIAL_FAILED: ["部分失败", "warn"],
  RUNNING: ["推理中", "info"],
  PENDING: ["待推理", "default"],
};

const TARGET_STATUS_PRIMARY = {
  PRESENT: "命中",
  ABSENT: "未命中",
  UNJUDGED: "未判定",
};

const TARGET_STATUS_RAW = {
  PRESENT: "1",
  ABSENT: "0",
  UNJUDGED: "空",
};

function formatTargetPrimary(status) {
  return TARGET_STATUS_PRIMARY[status] || "未判定";
}

function formatTargetRaw(status) {
  return TARGET_STATUS_RAW[status] || "空";
}

function isDetailReviewReady(detail) {
  if (!detail) {
    return false;
  }
  if (typeof detail.review_ready === "boolean") {
    return detail.review_ready;
  }
  const batches = Array.isArray(detail.batches) ? detail.batches : [];
  if (batches.some((b) => !TERMINAL_BATCH_STATUSES.has(String(b.status || "")))) {
    return false;
  }
  if (
    detail.inference_status === "PENDING" ||
    detail.inference_status === "RUNNING"
  ) {
    return false;
  }
  return true;
}

export function isEditableElement(target) {
  if (!target || typeof target !== "object") {
    return false;
  }
  const tag = String(target.tagName || "").toUpperCase();
  if (tag === "TEXTAREA" || tag === "SELECT") {
    return true;
  }
  if (tag === "INPUT") {
    const inputType = String(
      target.type || target.getAttribute?.("type") || "text"
    ).toLowerCase();
    return !NON_EDITABLE_INPUT_TYPES.has(inputType);
  }
  if (target.isContentEditable) {
    return true;
  }
  return false;
}

function makeFieldWrap(labelText, controlEl) {
  const wrap = document.createElement("div");
  wrap.className = "fl-input-field";
  const label = document.createElement("label");
  label.textContent = labelText;
  wrap.appendChild(label);
  wrap.appendChild(controlEl);
  return wrap;
}

function populateSelect(selectEl, items, defaultLabel, currentValue) {
  selectEl.replaceChildren();
  const emptyOpt = document.createElement("option");
  emptyOpt.value = "";
  emptyOpt.textContent = defaultLabel;
  selectEl.appendChild(emptyOpt);

  let found = currentValue === "";
  for (const item of items) {
    const opt = document.createElement("option");
    opt.value = item.value;
    opt.textContent = item.label;
    if (item.value === currentValue) {
      opt.selected = true;
      found = true;
    }
    selectEl.appendChild(opt);
  }
  if (!found) {
    selectEl.value = "";
  }
}

export function mount(container, ctx = {}) {
  ensureStyles();

  const apiFetch = ctx.apiFetch ?? defaultApiFetch;
  const showToast = ctx.showToast ?? ctx.toast?.showToast ?? defaultShowToast;

  let destroyed = false;
  let currentTaskId = null;
  let viewMode = "grid"; // "grid" | "detail"
  let page = 1;
  let pageSize = 50;
  let totalFrames = 0;
  let totalPages = 0;
  let framesList = [];
  let filterOptions = { targets: [], videos: [], endpoints: [] };

  let currentFrameId = null;
  let lastGridAnchorFrameId = null;
  let currentDetail = null;
  let highlightTargetId = null;
  let hoverHighlightTargetId = null;
  let detailZoom = 1;
  let moreFiltersOpen = false;
  let conflictNoticeText = "";
  let conflictNoticeFrameId = null;
  let isMutating = false;
  let mutationSeq = 0;
  let loadSeq = 0;
  let detailSeq = 0;

  const selectedIds = new Set();
  const undoStack = []; // Array<{ action: "delete" | "restore", frameIds: number[] }>

  const filters = {
    target_id: "",
    video_id: "",
    endpoint_id: "",
    coverage: "",
    hit_status: "ALL",
    needs_re_review: false,
    review_ready_only: false,
  };

  container.replaceChildren();
  const root = document.createElement("div");
  root.className = "fl-review-root";
  container.appendChild(root);

  // --- Toolbar: Compact Primary Filters + Collapsible Secondary Filters ---
  const toolbar = document.createElement("div");
  toolbar.className = "fl-review-toolbar";
  root.appendChild(toolbar);

  const filterPrimaryRow = document.createElement("div");
  filterPrimaryRow.className = "fl-review-filter-primary";

  const targetSelect = document.createElement("select");
  targetSelect.setAttribute("aria-label", "按目标对象筛选");
  const videoSelect = document.createElement("select");
  videoSelect.setAttribute("aria-label", "按所属视频筛选");
  const endpointSelect = document.createElement("select");
  endpointSelect.setAttribute("aria-label", "按执行模型节点筛选");

  const coverageSelect = document.createElement("select");
  coverageSelect.setAttribute("aria-label", "按覆盖状态筛选");
  for (const [val, text] of [
    ["", "全部覆盖"],
    ["COMPLETE", "覆盖完整"],
    ["INCOMPLETE", "覆盖不足 / 含失败或滤框"],
  ]) {
    const opt = document.createElement("option");
    opt.value = val;
    opt.textContent = text;
    coverageSelect.appendChild(opt);
  }

  const hitSelect = document.createElement("select");
  hitSelect.setAttribute("aria-label", "按命中与排除状态筛选");
  for (const [val, text] of [
    ["ALL", "全部帧"],
    ["HIT", "有命中"],
    ["NEGATIVE", "模型未命中（全阴性）"],
    ["DELETED", "已人工排除"],
  ]) {
    const opt = document.createElement("option");
    opt.value = val;
    opt.textContent = text;
    hitSelect.appendChild(opt);
  }

  const summaryText = document.createElement("span");
  summaryText.className = "muted-note";
  summaryText.textContent = "暂无任务";

  const reviewProgressBadge = document.createElement("span");
  reviewProgressBadge.className = "fl-status-badge";
  reviewProgressBadge.hidden = true;

  const moreFiltersBtn = document.createElement("button");
  moreFiltersBtn.type = "button";
  moreFiltersBtn.setAttribute("aria-expanded", "false");
  moreFiltersBtn.textContent = "更多筛选";

  const resetFiltersBtn = document.createElement("button");
  resetFiltersBtn.type = "button";
  resetFiltersBtn.textContent = "重置筛选";

  const refreshBtn = document.createElement("button");
  refreshBtn.type = "button";
  refreshBtn.textContent = "刷新列表";

  const modeGroup = document.createElement("div");
  modeGroup.className = "fl-review-btn-group";

  const gridModeBtn = document.createElement("button");
  gridModeBtn.type = "button";
  gridModeBtn.className = "fl-review-mode-btn";
  gridModeBtn.setAttribute("aria-pressed", "true");
  gridModeBtn.textContent = "网格缩略图";

  const detailModeBtn = document.createElement("button");
  detailModeBtn.type = "button";
  detailModeBtn.className = "fl-review-mode-btn";
  detailModeBtn.setAttribute("aria-pressed", "false");
  detailModeBtn.textContent = "大图详情";

  modeGroup.appendChild(gridModeBtn);
  modeGroup.appendChild(detailModeBtn);

  const primaryRight = document.createElement("div");
  primaryRight.className = "fl-review-filter-spacer";
  primaryRight.appendChild(summaryText);
  primaryRight.appendChild(reviewProgressBadge);
  primaryRight.appendChild(moreFiltersBtn);
  primaryRight.appendChild(resetFiltersBtn);
  primaryRight.appendChild(refreshBtn);
  primaryRight.appendChild(modeGroup);

  filterPrimaryRow.appendChild(targetSelect);
  filterPrimaryRow.appendChild(videoSelect);
  filterPrimaryRow.appendChild(coverageSelect);
  filterPrimaryRow.appendChild(primaryRight);
  toolbar.appendChild(filterPrimaryRow);

  const moreFiltersBox = document.createElement("div");
  moreFiltersBox.className = "fl-review-more-filters";
  moreFiltersBox.hidden = true;

  const reReviewLabel = document.createElement("label");
  reReviewLabel.className = "checkbox-label";
  const reReviewCheck = document.createElement("input");
  reReviewCheck.type = "checkbox";
  const reReviewSpan = document.createElement("span");
  reReviewSpan.textContent = "仅看需重看";
  reReviewLabel.appendChild(reReviewCheck);
  reReviewLabel.appendChild(reReviewSpan);

  const readyLabel = document.createElement("label");
  readyLabel.className = "checkbox-label";
  const readyCheck = document.createElement("input");
  readyCheck.type = "checkbox";
  const readySpan = document.createElement("span");
  readySpan.textContent = "仅看已就绪帧";
  readyLabel.appendChild(readyCheck);
  readyLabel.appendChild(readySpan);

  moreFiltersBox.appendChild(makeFieldWrap("执行模型节点", endpointSelect));
  moreFiltersBox.appendChild(makeFieldWrap("命中与排除状态", hitSelect));
  moreFiltersBox.appendChild(reReviewLabel);
  moreFiltersBox.appendChild(readyLabel);
  toolbar.appendChild(moreFiltersBox);

  // --- Contextual Batch Action Strip (shown only when selection or undo exists) ---
  const actionStrip = document.createElement("div");
  actionStrip.className = "fl-review-bar-row fl-review-batch-strip";
  actionStrip.hidden = true;
  root.appendChild(actionStrip);

  const batchControls = document.createElement("div");
  batchControls.className = "fl-review-btn-group";

  const batchScopeNote = document.createElement("strong");
  batchScopeNote.style.fontSize = "0.86rem";
  batchScopeNote.textContent = "已选 0 帧";

  const selectPageBtn = document.createElement("button");
  selectPageBtn.type = "button";
  selectPageBtn.textContent = "全选本页";

  const clearSelBtn = document.createElement("button");
  clearSelBtn.type = "button";
  clearSelBtn.textContent = "取消全选";

  const batchDeleteBtn = document.createElement("button");
  batchDeleteBtn.type = "button";
  batchDeleteBtn.className = "danger";
  batchDeleteBtn.textContent = "批量删除";
  batchDeleteBtn.disabled = true;

  const batchRestoreBtn = document.createElement("button");
  batchRestoreBtn.type = "button";
  batchRestoreBtn.textContent = "批量恢复";
  batchRestoreBtn.disabled = true;

  const undoBtn = document.createElement("button");
  undoBtn.type = "button";
  undoBtn.textContent = "撤销上次操作 (Z)";
  undoBtn.disabled = true;

  batchControls.appendChild(batchScopeNote);
  batchControls.appendChild(clearSelBtn);
  batchControls.appendChild(batchDeleteBtn);
  batchControls.appendChild(batchRestoreBtn);
  batchControls.appendChild(undoBtn);

  const shortcutHint = document.createElement("span");
  shortcutHint.className = "fl-review-shortcut-hint";
  const kbdDel = document.createElement("kbd");
  kbdDel.textContent = "Del";
  const kbdX = document.createElement("kbd");
  kbdX.textContent = "X";
  const kbdZ = document.createElement("kbd");
  kbdZ.textContent = "Z";
  for (const part of [
    document.createTextNode("快捷键："),
    kbdDel,
    document.createTextNode(" / "),
    kbdX,
    document.createTextNode(" 排除所选帧 · "),
    kbdZ,
    document.createTextNode(" 撤销"),
  ]) {
    shortcutHint.appendChild(part);
  }

  actionStrip.appendChild(batchControls);
  actionStrip.appendChild(shortcutHint);

  // --- Body Hosts ---
  const emptyHost = document.createElement("p");
  emptyHost.className = "muted-note";
  emptyHost.hidden = true;
  root.appendChild(emptyHost);

  const gridPane = document.createElement("div");
  gridPane.className = "fl-stack";
  root.appendChild(gridPane);

  const gridContainer = document.createElement("div");
  gridContainer.className = "fl-review-grid";
  gridPane.appendChild(gridContainer);

  const pagerBar = document.createElement("div");
  pagerBar.className = "fl-review-pager";
  const pagerLeft = document.createElement("div");
  pagerLeft.className = "fl-review-btn-group";
  const pagerInfo = document.createElement("span");
  pagerInfo.className = "muted-note";
  pagerLeft.appendChild(selectPageBtn);
  pagerLeft.appendChild(pagerInfo);
  const pagerControls = document.createElement("div");
  pagerControls.className = "fl-review-btn-group";

  const pageSizeSelect = document.createElement("select");
  pageSizeSelect.setAttribute("aria-label", "每页显示数量");
  for (const size of [20, 50, 100]) {
    const opt = document.createElement("option");
    opt.value = String(size);
    opt.textContent = `每页 ${size} 帧`;
    if (size === pageSize) {
      opt.selected = true;
    }
    pageSizeSelect.appendChild(opt);
  }

  const prevPageBtn = document.createElement("button");
  prevPageBtn.type = "button";
  prevPageBtn.textContent = "上一页";
  const nextPageBtn = document.createElement("button");
  nextPageBtn.type = "button";
  nextPageBtn.textContent = "下一页";

  pagerControls.appendChild(pageSizeSelect);
  pagerControls.appendChild(prevPageBtn);
  pagerControls.appendChild(nextPageBtn);
  pagerBar.appendChild(pagerLeft);
  pagerBar.appendChild(pagerControls);
  gridPane.appendChild(pagerBar);

  // --- Detail Pane (Same-Screen Canvas + Target Judgments + 1-Line Nav) ---
  const detailPane = document.createElement("div");
  detailPane.className = "fl-review-detail-shell";
  detailPane.hidden = true;
  root.appendChild(detailPane);

  const detailBar = document.createElement("div");
  detailBar.className = "fl-review-detail-bar";

  const detailNavGroup = document.createElement("div");
  detailNavGroup.className = "fl-review-btn-group";
  const backToGridBtn = document.createElement("button");
  backToGridBtn.type = "button";
  backToGridBtn.textContent = "返回网格";
  const prevFrameBtn = document.createElement("button");
  prevFrameBtn.type = "button";
  prevFrameBtn.textContent = "上一帧";
  const frameIndexLabel = document.createElement("span");
  frameIndexLabel.className = "muted-note";
  const nextFrameBtn = document.createElement("button");
  nextFrameBtn.type = "button";
  nextFrameBtn.textContent = "下一帧";
  const detailTitle = document.createElement("h3");
  detailTitle.className = "fl-review-detail-title-inline";
  detailTitle.textContent = "未选择帧";
  const detailBadges = document.createElement("div");
  detailBadges.className = "fl-review-badges";

  detailNavGroup.appendChild(backToGridBtn);
  detailNavGroup.appendChild(prevFrameBtn);
  detailNavGroup.appendChild(frameIndexLabel);
  detailNavGroup.appendChild(nextFrameBtn);

  const detailActionGroup = document.createElement("div");
  detailActionGroup.className = "fl-review-btn-group";

  const markReviewedBtn = document.createElement("button");
  markReviewedBtn.type = "button";
  markReviewedBtn.className = "btn-primary";
  markReviewedBtn.textContent = "确认复核";

  const riskGroup = document.createElement("div");
  riskGroup.className = "fl-review-risk-group";
  const toggleDeleteBtn = document.createElement("button");
  toggleDeleteBtn.type = "button";
  toggleDeleteBtn.className = "danger";
  toggleDeleteBtn.textContent = "删除当前帧";
  const detailUndoBtn = document.createElement("button");
  detailUndoBtn.type = "button";
  detailUndoBtn.textContent = "撤销 (Z)";
  detailUndoBtn.disabled = true;
  riskGroup.appendChild(toggleDeleteBtn);
  riskGroup.appendChild(detailUndoBtn);

  detailActionGroup.appendChild(markReviewedBtn);
  detailActionGroup.appendChild(riskGroup);

  detailBar.appendChild(detailNavGroup);
  detailBar.appendChild(detailActionGroup);
  detailPane.appendChild(detailBar);

  const detailMetaStrip = document.createElement("div");
  detailMetaStrip.className = "fl-review-detail-meta-strip";
  detailMetaStrip.appendChild(detailTitle);
  detailMetaStrip.appendChild(detailBadges);
  detailPane.appendChild(detailMetaStrip);

  const detailAlertsHost = document.createElement("div");
  detailAlertsHost.className = "alerts";
  detailAlertsHost.hidden = true;
  detailPane.appendChild(detailAlertsHost);

  // Two-column desktop workspace (Canvas left, Target Judgments right; compact stacked on <= 1220px)
  const detailWorkspace = document.createElement("div");
  detailWorkspace.className = "fl-review-detail-workspace";
  detailPane.appendChild(detailWorkspace);

  const canvasCol = document.createElement("div");
  canvasCol.className = "fl-review-canvas-col";
  detailWorkspace.appendChild(canvasCol);

  const bboxHost = document.createElement("div");
  canvasCol.appendChild(bboxHost);

  const canvasToolBar = document.createElement("div");
  canvasToolBar.className = "fl-review-canvas-bar";

  const zoomGroup = document.createElement("div");
  zoomGroup.className = "fl-review-btn-group";
  const zoomLabel = document.createElement("span");
  zoomLabel.className = "muted-note";
  zoomLabel.style.fontSize = "0.8rem";
  zoomLabel.textContent = "缩放：";
  zoomGroup.appendChild(zoomLabel);
  const zoomButtons = [1, 1.5, 2].map((level) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "fl-review-zoom-btn";
    btn.dataset.zoom = String(level);
    btn.setAttribute("aria-pressed", String(level === detailZoom));
    btn.textContent = `${Math.round(level * 100)}%`;
    btn.addEventListener("click", () => {
      detailZoom = level;
      syncZoomButtons();
      renderCanvasOnly();
    });
    zoomGroup.appendChild(btn);
    return btn;
  });

  const showFilteredLabel = document.createElement("label");
  showFilteredLabel.className = "checkbox-label";
  const showFilteredCheckbox = document.createElement("input");
  showFilteredCheckbox.type = "checkbox";
  const showFilteredText = document.createElement("span");
  showFilteredText.textContent = "显示过滤灰框";
  showFilteredLabel.appendChild(showFilteredCheckbox);
  showFilteredLabel.appendChild(showFilteredText);

  canvasToolBar.appendChild(zoomGroup);
  canvasToolBar.appendChild(showFilteredLabel);
  canvasCol.appendChild(canvasToolBar);

  // Right / Below Column: Target Judgments Summary with Keyboard Highlight Toggle
  const targetSection = document.createElement("div");
  targetSection.className = "fl-review-targets-col";
  const targetHeadRow = document.createElement("div");
  targetHeadRow.className = "fl-review-bar-row";
  const targetTitle = document.createElement("strong");
  targetTitle.style.fontSize = "0.9rem";
  targetTitle.textContent = "目标判定";
  const targetHeadRight = document.createElement("div");
  targetHeadRight.className = "fl-review-btn-group";
  const targetCountNote = document.createElement("span");
  targetCountNote.className = "muted-note";
  targetCountNote.style.fontSize = "0.8rem";
  const clearHighlightBtn = document.createElement("button");
  clearHighlightBtn.type = "button";
  clearHighlightBtn.style.padding = "0.2rem 0.5rem";
  clearHighlightBtn.style.fontSize = "0.78rem";
  clearHighlightBtn.textContent = "取消高亮";
  clearHighlightBtn.hidden = true;
  targetHeadRight.appendChild(targetCountNote);
  targetHeadRight.appendChild(clearHighlightBtn);
  targetHeadRow.appendChild(targetTitle);
  targetHeadRow.appendChild(targetHeadRight);
  targetSection.appendChild(targetHeadRow);

  const targetListEl = document.createElement("div");
  targetListEl.className = "fl-review-target-list";
  targetListEl.setAttribute("role", "group");
  targetListEl.setAttribute("aria-label", "目标判定与检测框高亮");
  targetSection.appendChild(targetListEl);
  detailWorkspace.appendChild(targetSection);

  // Nearby Collapsible Disclosure: Source Metadata, Filtered Detections & Batch Diagnostics
  const metaDisclosure = document.createElement("details");
  metaDisclosure.className = "fl-disclosure";
  const metaSummary = document.createElement("summary");
  const metaSummaryTitle = document.createElement("span");
  metaSummaryTitle.textContent = "帧元信息、过滤明细与批次诊断";
  const metaSummaryPreview = document.createElement("span");
  metaSummaryPreview.className = "muted-note";
  metaSummaryPreview.style.fontSize = "0.8rem";
  metaSummary.appendChild(metaSummaryTitle);
  metaSummary.appendChild(metaSummaryPreview);
  metaDisclosure.appendChild(metaSummary);

  const metaDisclosureBody = document.createElement("div");
  metaDisclosureBody.className = "fl-disclosure-body";
  const detailMetaLine = document.createElement("p");
  detailMetaLine.className = "muted-note frame-meta-line";
  detailMetaLine.style.marginBottom = "0";
  metaDisclosureBody.appendChild(detailMetaLine);

  // Filtered detections summary (inside disclosure)
  const filteredSection = document.createElement("div");
  filteredSection.className = "fl-review-sub-section";
  filteredSection.hidden = true;
  const filteredTitle = document.createElement("strong");
  filteredTitle.style.fontSize = "0.88rem";
  filteredTitle.textContent = "被护栏过滤的检测框（仅审计参考，不作为有效框导出）";
  filteredSection.appendChild(filteredTitle);
  const filteredTableWrap = document.createElement("div");
  filteredTableWrap.className = "fl-table-scroll";
  const filteredTable = document.createElement("table");
  filteredTable.className = "data-table";
  const filteredThead = document.createElement("thead");
  const filteredHeadTr = document.createElement("tr");
  for (const col of ["目标", "切片", "落盘坐标 (x, y, w, h)", "过滤原因"]) {
    const th = document.createElement("th");
    th.textContent = col;
    filteredHeadTr.appendChild(th);
  }
  filteredThead.appendChild(filteredHeadTr);
  filteredTable.appendChild(filteredThead);
  const filteredTbody = document.createElement("tbody");
  filteredTable.appendChild(filteredTbody);
  filteredTableWrap.appendChild(filteredTable);
  filteredSection.appendChild(filteredTableWrap);
  metaDisclosureBody.appendChild(filteredSection);

  // Active batches provenance (inside disclosure)
  const batchSection = document.createElement("div");
  batchSection.className = "fl-review-sub-section";
  const batchTitle = document.createElement("strong");
  batchTitle.style.fontSize = "0.88rem";
  batchTitle.textContent = "活跃批次执行来源与原始响应摘要（纯文本转义展示）";
  batchSection.appendChild(batchTitle);
  const batchTableWrap = document.createElement("div");
  batchTableWrap.className = "fl-table-scroll";
  const batchTable = document.createElement("table");
  batchTable.className = "data-table fl-review-batch-table";
  const batchThead = document.createElement("thead");
  const batchHeadTr = document.createElement("tr");
  for (const col of ["批次 / 切片", "执行节点", "模型 / 解析器", "状态", "耗时", "错误码 / 原始输出摘要"]) {
    const th = document.createElement("th");
    th.textContent = col;
    th.style.whiteSpace = "nowrap";
    batchHeadTr.appendChild(th);
  }
  batchThead.appendChild(batchHeadTr);
  batchTable.appendChild(batchThead);
  const batchTbody = document.createElement("tbody");
  batchTable.appendChild(batchTbody);
  batchTableWrap.appendChild(batchTable);
  batchSection.appendChild(batchTableWrap);
  metaDisclosureBody.appendChild(batchSection);

  metaDisclosure.appendChild(metaDisclosureBody);
  detailPane.appendChild(metaDisclosure);

  function syncZoomButtons() {
    for (const btn of zoomButtons) {
      btn.setAttribute("aria-pressed", String(Number(btn.dataset.zoom) === detailZoom));
    }
  }

  function getCanvasMaxHeight() {
    const w = typeof window !== "undefined" ? Number(window.innerWidth || 1440) : 1440;
    return w <= 1220 ? "min(41vh, 308px)" : "min(62vh, 34rem)";
  }

  function renderCanvasOnly() {
    if (!currentDetail) {
      renderBboxViewer(bboxHost, null);
      return;
    }
    const effectiveHighlightId =
      hoverHighlightTargetId !== null ? hoverHighlightTargetId : highlightTargetId;
    renderBboxViewer(bboxHost, currentDetail, {
      showFiltered: showFilteredCheckbox.checked,
      highlightTargetId: effectiveHighlightId,
      zoom: detailZoom,
      maxHeight: getCanvasMaxHeight(),
    });
  }

  function countSecondaryFilters() {
    let count = 0;
    if (filters.endpoint_id) count += 1;
    if (filters.hit_status && filters.hit_status !== "ALL") count += 1;
    if (filters.needs_re_review) count += 1;
    if (filters.review_ready_only) count += 1;
    return count;
  }

  function updateToolbarButtons() {
    const selCount = selectedIds.size;
    batchScopeNote.textContent =
      selCount > 0
        ? `已选 ${selCount} 帧（本页共 ${framesList.length} 帧）`
        : "可撤销上次删帧/恢复操作";
    batchDeleteBtn.disabled = isMutating || !currentTaskId || selCount === 0;
    batchRestoreBtn.disabled = isMutating || !currentTaskId || selCount === 0;
    batchDeleteBtn.textContent = selCount > 0 ? `批量删除 (${selCount})` : "批量删除";
    batchRestoreBtn.textContent = selCount > 0 ? `批量恢复 (${selCount})` : "批量恢复";

    const canUndo = !isMutating && Boolean(currentTaskId) && undoStack.length > 0;
    undoBtn.disabled = !canUndo;
    detailUndoBtn.disabled = !canUndo;
    detailUndoBtn.hidden = !canUndo;

    const showBatchBar =
      viewMode === "grid" && Boolean(currentTaskId) && (selCount > 0 || undoStack.length > 0);
    actionStrip.hidden = !showBatchBar;

    const secCount = countSecondaryFilters();
    moreFiltersBtn.setAttribute("aria-expanded", String(moreFiltersOpen));
    moreFiltersBtn.textContent = secCount > 0 ? `更多筛选 (${secCount})` : "更多筛选";
    moreFiltersBox.hidden = !moreFiltersOpen;

    gridModeBtn.setAttribute("aria-pressed", String(viewMode === "grid"));
    detailModeBtn.setAttribute("aria-pressed", String(viewMode === "detail"));

    selectPageBtn.disabled = !framesList.length || viewMode !== "grid";
    clearSelBtn.disabled = selCount === 0 || viewMode !== "grid";
  }

  function updateViewVisibility() {
    const hasTask = Boolean(currentTaskId);
    const hasFrames = framesList.length > 0;
    const isDetailVisible = hasTask && hasFrames && viewMode === "detail";

    toolbar.hidden = isDetailVisible;
    if (typeof ctx.onDetailModeChange === "function") {
      ctx.onDetailModeChange(isDetailVisible);
    }

    if (!hasTask) {
      summaryText.textContent = "暂无任务";
      reviewProgressBadge.hidden = true;
      emptyHost.hidden = false;
      emptyHost.textContent = "请先在顶部选择一个任务，再进行复核。";
      gridPane.hidden = true;
      detailPane.hidden = true;
      updateToolbarButtons();
      return;
    }

    if (!hasFrames) {
      emptyHost.hidden = false;
      emptyHost.textContent = "当前筛选条件下暂无符合要求的保留帧。";
      gridPane.hidden = true;
      detailPane.hidden = true;
      updateToolbarButtons();
      return;
    }

    emptyHost.hidden = true;
    gridPane.hidden = viewMode !== "grid";
    detailPane.hidden = viewMode !== "detail";
    updateToolbarButtons();
  }

  function renderFilterOptions() {
    populateSelect(
      targetSelect,
      (filterOptions.targets || []).map((t) => ({
        value: String(t.target_id),
        label: t.group_name ? `${t.name}（${t.group_name}）` : String(t.name),
      })),
      "全部目标",
      filters.target_id
    );
    filters.target_id = targetSelect.value;

    populateSelect(
      videoSelect,
      (filterOptions.videos || []).map((v) => ({
        value: String(v.video_id),
        label: String(v.file_name || v.source_path || v.video_id),
      })),
      "全部视频",
      filters.video_id
    );
    filters.video_id = videoSelect.value;

    populateSelect(
      endpointSelect,
      (filterOptions.endpoints || []).map((ep) => ({
        value: String(ep.endpoint_id),
        label: ep.name && ep.name !== ep.endpoint_id
          ? `${ep.name} (${ep.endpoint_id})`
          : String(ep.endpoint_id),
      })),
      "全部节点",
      filters.endpoint_id
    );
    filters.endpoint_id = endpointSelect.value;
  }

  function buildFramesQueryUrl(targetPage = page, targetPageSize = pageSize) {
    const params = new URLSearchParams();
    params.set("page", String(targetPage));
    params.set("page_size", String(targetPageSize));
    if (filters.target_id) {
      params.set("target_id", filters.target_id);
    }
    if (filters.video_id) {
      params.set("video_id", filters.video_id);
    }
    if (filters.endpoint_id) {
      params.set("endpoint_id", filters.endpoint_id);
    }
    if (filters.coverage) {
      params.set("coverage", filters.coverage);
    }
    if (filters.hit_status) {
      params.set("hit_status", filters.hit_status);
    }
    if (filters.needs_re_review) {
      params.set("needs_re_review", "true");
    }
    if (filters.review_ready_only) {
      params.set("review_ready_only", "true");
    }
    return `/api/tasks/${encodeURIComponent(currentTaskId)}/frames?${params.toString()}`;
  }

  function buildThumbOverlaySvg(frame) {
    const w = Number(frame.width || 0);
    const h = Number(frame.height || 0);
    const dets = Array.isArray(frame.detections) ? frame.detections : [];
    if (w <= 0 || h <= 0 || !dets.length) {
      return null;
    }
    const svg = createSvgEl("svg", {
      class: "fl-review-thumb-svg",
      viewBox: `0 0 ${w} ${h}`,
      preserveAspectRatio: "xMidYMid meet",
      "aria-hidden": "true",
    });
    const sw = Math.max(2, Math.min(w, h) * 0.008);
    for (const det of dets) {
      const bw = Number(det.w || 0);
      const bh = Number(det.h || 0);
      if (bw <= 0 || bh <= 0) {
        continue;
      }
      svg.appendChild(
        createSvgEl("rect", {
          x: Number(det.x || 0),
          y: Number(det.y || 0),
          width: bw,
          height: bh,
          fill: "none",
          stroke: colorForTarget(det.target_id),
          "stroke-width": sw,
        })
      );
    }
    return svg;
  }

  function renderGrid() {
    gridContainer.replaceChildren();
    summaryText.textContent =
      `共 ${totalFrames} 帧 · 第 ${totalPages > 0 ? page : 0} / ${totalPages} 页`;
    if (framesList.length > 0) {
      const reviewedInPage = framesList.filter(
        (f) =>
          !f.needs_re_review &&
          f.reviewed_revision !== null &&
          f.reviewed_revision !== undefined
      ).length;
      reviewProgressBadge.hidden = false;
      reviewProgressBadge.textContent = `本页已复核 ${reviewedInPage}/${framesList.length}`;
      if (reviewedInPage === framesList.length) {
        reviewProgressBadge.dataset.tone = "ok";
      } else if (reviewedInPage > 0) {
        reviewProgressBadge.dataset.tone = "info";
      } else {
        delete reviewProgressBadge.dataset.tone;
      }
    } else {
      reviewProgressBadge.hidden = true;
    }
    pagerInfo.textContent =
      `当前第 ${totalPages > 0 ? page : 0} / ${totalPages} 页，共匹配 ${totalFrames} 帧`;
    prevPageBtn.disabled = page <= 1;
    nextPageBtn.disabled = totalPages === 0 || page >= totalPages;

    for (const frame of framesList) {
      const fid = Number(frame.frame_id);
      const card = document.createElement("article");
      card.className = "fl-review-card";
      card.dataset.frameId = String(fid);
      card.dataset.selected = String(selectedIds.has(fid));
      card.dataset.deleted = String(Boolean(frame.deleted_by_user));

      // Top row: checkbox + frame id
      const topRow = document.createElement("div");
      topRow.className = "fl-review-card-top";

      const checkLbl = document.createElement("label");
      checkLbl.className = "checkbox-label";
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.checked = selectedIds.has(fid);
      cb.setAttribute("aria-label", `勾选帧 #${fid}`);
      cb.addEventListener("change", () => {
        if (cb.checked) {
          selectedIds.add(fid);
        } else {
          selectedIds.delete(fid);
        }
        card.dataset.selected = String(cb.checked);
        updateToolbarButtons();
      });
      const idSpan = document.createElement("span");
      idSpan.textContent = `#${fid} · v${frame.result_revision}`;
      checkLbl.appendChild(cb);
      checkLbl.appendChild(idSpan);
      topRow.appendChild(checkLbl);

      const [infLabel, infBadgeTone] = INFERENCE_STATUS_LABELS[frame.inference_status] || [
        frame.inference_status || "未知",
        "info",
      ];
      topRow.appendChild(makeBadge(infLabel, infBadgeTone));
      card.appendChild(topRow);

      // Thumbnail with lightweight SVG boxes
      const thumbWrap = document.createElement("div");
      thumbWrap.className = "fl-review-thumb-wrap";
      if (frame.width > 0 && frame.height > 0) {
        thumbWrap.style.aspectRatio = `${frame.width} / ${frame.height}`;
      }
      const img = document.createElement("img");
      img.className = "fl-review-thumb-img";
      img.src =
        `/api/tasks/${encodeURIComponent(currentTaskId)}` +
        `/frames/${encodeURIComponent(fid)}/image?thumb=${THUMB_SIZE}`;
      img.alt = frame.file_name || `帧 ${fid}`;
      img.loading = "lazy";
      img.decoding = "async";
      thumbWrap.appendChild(img);

      const miniSvg = buildThumbOverlaySvg(frame);
      if (miniSvg) {
        thumbWrap.appendChild(miniSvg);
      }
      thumbWrap.addEventListener("click", () => {
        openDetailForFrame(fid);
      });
      card.appendChild(thumbWrap);

      // Meta & status badges (prioritize review, exclusion, and coverage states)
      const metaBox = document.createElement("div");
      metaBox.className = "fl-review-card-meta";

      const badges = document.createElement("div");
      badges.className = "fl-review-badges";
      if (frame.deleted_by_user) {
        badges.appendChild(makeBadge("已人工排除", "danger"));
      }
      if (frame.needs_re_review) {
        badges.appendChild(makeBadge("需重看", "warn"));
      } else if (frame.reviewed_revision !== null && frame.reviewed_revision !== undefined) {
        badges.appendChild(makeBadge(`已复核 v${frame.reviewed_revision}`, "ok"));
      } else {
        badges.appendChild(makeBadge("待复核", "default"));
      }
      badges.appendChild(
        makeBadge(
          frame.has_partial_coverage ? "覆盖不足" : "覆盖完整",
          frame.has_partial_coverage ? "warn" : "ok"
        )
      );
      metaBox.appendChild(badges);

      const nameLine = document.createElement("div");
      nameLine.className = "fl-review-card-title";
      nameLine.textContent = frame.file_name;
      metaBox.appendChild(nameLine);

      const statLine = document.createElement("div");
      const validBoxCount = Array.isArray(frame.detections) ? frame.detections.length : 0;
      const filteredBoxCount = Array.isArray(frame.filtered_detections)
        ? frame.filtered_detections.length
        : 0;
      const hitSummary =
        Number(frame.hit_target_count || 0) > 0
          ? `命中 ${frame.hit_target_count} 类 · 有效框 ${validBoxCount}`
          : "模型未命中";
      statLine.textContent =
        hitSummary + (filteredBoxCount > 0 ? ` · 过滤框 ${filteredBoxCount}` : "");
      metaBox.appendChild(statLine);

      const ptsLine = document.createElement("div");
      ptsLine.textContent = `PTS: ${formatPtsMs(frame.actual_pts_ms)}`;
      metaBox.appendChild(ptsLine);

      card.appendChild(metaBox);

      // Card actions
      const actionsRow = document.createElement("div");
      actionsRow.className = "fl-review-card-actions";

      const inspectBtn = document.createElement("button");
      inspectBtn.type = "button";
      inspectBtn.dataset.inspectFrame = String(fid);
      inspectBtn.textContent = "查看大图";
      inspectBtn.addEventListener("click", () => {
        openDetailForFrame(fid);
      });

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      if (frame.deleted_by_user) {
        delBtn.textContent = "恢复";
        delBtn.setAttribute("aria-label", `恢复帧 #${fid}`);
        delBtn.addEventListener("click", () => {
          mutateDeleteState([fid], false);
        });
      } else {
        delBtn.className = "danger";
        delBtn.textContent = "删除";
        delBtn.setAttribute("aria-label", `排除帧 #${fid}`);
        delBtn.addEventListener("click", () => {
          mutateDeleteState([fid], true);
        });
      }

      actionsRow.appendChild(inspectBtn);
      actionsRow.appendChild(delBtn);
      card.appendChild(actionsRow);

      gridContainer.appendChild(card);
    }
  }

  function renderDetailView(options = {}) {
    const activeEl = document.activeElement;
    const focusedTargetId =
      options.restoreTargetId ??
      (activeEl && activeEl.dataset?.targetToggleId ? activeEl.dataset.targetToggleId : null);

    detailAlertsHost.replaceChildren();
    detailBadges.replaceChildren();

    const detail = currentDetail;
    const idx = framesList.findIndex((f) => Number(f.frame_id) === Number(currentFrameId));
    const displayPos = idx >= 0 ? idx + 1 : 0;
    frameIndexLabel.textContent =
      totalPages > 1
        ? `${displayPos}/${framesList.length}（第 ${page}/${totalPages} 页）`
        : `${displayPos} / ${framesList.length}`;

    const hasPrev = idx > 0 || page > 1;
    const hasNext = (idx >= 0 && idx < framesList.length - 1) || page < totalPages;
    prevFrameBtn.disabled = !hasPrev;
    nextFrameBtn.disabled = !hasNext;

    if (!detail) {
      detailTitle.textContent = "未选择帧";
      detailMetaLine.textContent = "";
      metaSummaryPreview.textContent = "";
      targetCountNote.textContent = "";
      toggleDeleteBtn.disabled = true;
      markReviewedBtn.disabled = true;
      markReviewedBtn.title = "";
      renderBboxViewer(bboxHost, null);
      targetListEl.replaceChildren();
      filteredSection.hidden = true;
      batchTbody.replaceChildren();
      return;
    }

    lastGridAnchorFrameId = Number(detail.frame_id);
    const reviewReady = isDetailReviewReady(detail);

    if (conflictNoticeText) {
      const box = document.createElement("div");
      box.className = "notice";
      box.dataset.tone = "danger";
      box.textContent = conflictNoticeText;
      detailAlertsHost.appendChild(box);
    }

    if (!reviewReady) {
      const box = document.createElement("div");
      box.className = "notice";
      box.textContent = REVIEW_NOT_READY_MESSAGE;
      detailAlertsHost.appendChild(box);
    }

    if (detail.needs_re_review) {
      const box = document.createElement("div");
      box.className = "notice";
      box.textContent =
        `结果已更新需重看：上次复核修订 v${detail.reviewed_revision}，` +
        `当前最新修订 v${detail.result_revision}。`;
      detailAlertsHost.appendChild(box);
    }

    if (detail.deleted_by_user) {
      const box = document.createElement("div");
      box.className = "notice";
      box.dataset.tone = "danger";
      box.textContent =
        "当前帧已人工排除，导出时自动跳过；物理原图仍保留，可随时恢复。";
      detailAlertsHost.appendChild(box);
    }
    detailAlertsHost.hidden = detailAlertsHost.children.length === 0;

    detailTitle.textContent = `#${detail.frame_id} · ${detail.file_name}`;
    detailTitle.title = detail.file_name || `帧 #${detail.frame_id}`;

    detailBadges.appendChild(makeBadge(`修订 v${detail.result_revision}`, "default"));
    if (detail.deleted_by_user) {
      detailBadges.appendChild(makeBadge("已人工排除", "danger"));
    }
    if (!reviewReady) {
      detailBadges.appendChild(makeBadge("批次未完成", "info"));
    } else if (detail.needs_re_review) {
      detailBadges.appendChild(makeBadge("需重看", "warn"));
    } else if (detail.reviewed_revision !== null && detail.reviewed_revision !== undefined) {
      detailBadges.appendChild(makeBadge(`已复核 v${detail.reviewed_revision}`, "ok"));
    } else {
      detailBadges.appendChild(makeBadge("待复核", "default"));
    }
    detailBadges.appendChild(
      makeBadge(
        detail.has_partial_coverage ? "覆盖不足" : "覆盖完整",
        detail.has_partial_coverage ? "warn" : "ok"
      )
    );

    const [infLabel] = INFERENCE_STATUS_LABELS[detail.inference_status] || [
      detail.inference_status || "未知",
      "default",
    ];
    const revNote =
      detail.reviewed_revision !== null && detail.reviewed_revision !== undefined
        ? `已复核 v${detail.reviewed_revision}`
        : "未复核";
    const filteredDets = Array.isArray(detail.filtered_detections)
      ? detail.filtered_detections
      : [];
    const batches = Array.isArray(detail.batches) ? detail.batches : [];
    showFilteredText.textContent =
      filteredDets.length > 0 ? `显示过滤灰框 (${filteredDets.length})` : "显示过滤灰框";

    metaSummaryPreview.textContent =
      `${detail.width ?? "—"}x${detail.height ?? "—"} · ${infLabel} (${detail.inference_status}) · ` +
      `${batches.length} 批次` +
      (filteredDets.length > 0 ? ` · ${filteredDets.length} 过滤框` : "");

    detailMetaLine.textContent =
      `落盘尺寸: ${detail.width ?? "—"}x${detail.height ?? "—"} | ` +
      `目标时刻: ${detail.target_t_ms} ms | ` +
      `实测 PTS: ${formatPtsMs(detail.actual_pts_ms)} | ` +
      `推理终态: ${infLabel} (${detail.inference_status}) | ` +
      `修订: v${detail.result_revision}（${revNote}） | ` +
      `源视频: ${detail.source_path}`;

    toggleDeleteBtn.disabled = isMutating;
    if (detail.deleted_by_user) {
      toggleDeleteBtn.className = "";
      toggleDeleteBtn.textContent = "恢复当前帧";
    } else {
      toggleDeleteBtn.className = "danger";
      toggleDeleteBtn.textContent = "删除当前帧 (X)";
    }

    const alreadyReviewedLatest =
      detail.reviewed_revision !== null &&
      detail.reviewed_revision !== undefined &&
      Number(detail.reviewed_revision) === Number(detail.result_revision);
    markReviewedBtn.disabled = isMutating || !reviewReady;
    markReviewedBtn.title = reviewReady ? "" : REVIEW_NOT_READY_MESSAGE;
    markReviewedBtn.textContent = !reviewReady
      ? "待批次完成后可确认复核"
      : alreadyReviewedLatest
        ? "已确认复核"
        : "确认复核";

    renderCanvasOnly();
    clearHighlightBtn.hidden = highlightTargetId === null;

    // Render keyboard-accessible Target Judgments list
    targetListEl.replaceChildren();
    const targets = Array.isArray(detail.targets) ? detail.targets : [];
    const filteredByTarget = new Map();
    for (const fd of filteredDets) {
      const key = String(fd.target_id);
      if (!filteredByTarget.has(key)) {
        filteredByTarget.set(key, []);
      }
      filteredByTarget.get(key).push(fd);
    }

    let hitCount = 0;
    let missCount = 0;
    let unjudgedCount = 0;
    for (const t of targets) {
      if (t.status === "PRESENT") hitCount += 1;
      else if (t.status === "ABSENT") missCount += 1;
      else unjudgedCount += 1;
    }
    targetCountNote.textContent = `命中 ${hitCount} · 未命中 ${missCount} · 未判定 ${unjudgedCount}`;

    if (!targets.length) {
      const emptyNote = document.createElement("p");
      emptyNote.className = "muted-note";
      emptyNote.textContent = "暂无目标判定记录。";
      targetListEl.appendChild(emptyNote);
    } else {
      for (const t of targets) {
        const tid = String(t.target_id);
        const isHighlighted = highlightTargetId !== null && String(highlightTargetId) === tid;
        const primaryText = formatTargetPrimary(t.status);
        const rawText = formatTargetRaw(t.status);
        const judged = Number(t.positive_views) + Number(t.negative_views);
        const covText = `${judged}/${t.total_views} 视图${t.partial_coverage ? "（覆盖不足）" : ""}`;
        const targetFiltered = filteredByTarget.get(tid) || [];
        const reasonsList = Array.isArray(t.reasons) ? t.reasons : [];
        const isFilteredOnly = reasonsList.includes("FILTERED_ONLY") || targetFiltered.length > 0;
        const filterReasons = [
          ...new Set([
            ...reasonsList,
            ...targetFiltered.map((fd) => fd.filtered_reason).filter(Boolean),
          ]),
        ];

        const itemWrap = document.createElement("div");
        itemWrap.className = "fl-review-target-item";

        const toggleBtn = document.createElement("button");
        toggleBtn.type = "button";
        toggleBtn.className = "fl-target-toggle-btn";
        toggleBtn.dataset.targetToggleId = tid;
        toggleBtn.setAttribute("aria-pressed", String(isHighlighted));
        toggleBtn.setAttribute(
          "aria-label",
          `${isHighlighted ? "取消高亮" : "高亮"}目标 ${t.name}，${primaryText}（原始值 ${rawText}），${covText}`
        );

        const topRow = document.createElement("span");
        topRow.className = "fl-target-toggle-top";
        const nameWrap = document.createElement("span");
        nameWrap.className = "fl-target-name-wrap";
        const swatch = document.createElement("span");
        swatch.className = "fl-target-swatch";
        swatch.style.background = colorForTarget(tid);
        swatch.setAttribute("aria-hidden", "true");
        const nameSpan = document.createElement("span");
        nameSpan.className = "fl-target-toggle-name";
        nameSpan.textContent = t.name;
        nameSpan.title = t.group_name ? `${t.name}（${t.group_name}）` : t.name;
        nameWrap.appendChild(swatch);
        nameWrap.appendChild(nameSpan);
        const pill = document.createElement("span");
        pill.className = "label-pill";
        pill.dataset.state = t.status;
        pill.textContent = primaryText;
        pill.title = `原始判定值: ${rawText}`;
        topRow.appendChild(nameWrap);
        topRow.appendChild(pill);

        const metaSpan = document.createElement("span");
        metaSpan.className = "fl-target-toggle-meta";
        const metaParts = [`原值 ${rawText}`, covText];
        if (filterReasons.length > 0) {
          metaParts.push(filterReasons.join(" / "));
        }
        metaSpan.textContent = metaParts.join(" · ");

        toggleBtn.appendChild(topRow);
        toggleBtn.appendChild(metaSpan);
        toggleBtn.addEventListener("mouseenter", () => {
          if (hoverHighlightTargetId !== t.target_id) {
            hoverHighlightTargetId = t.target_id;
            renderCanvasOnly();
          }
        });
        toggleBtn.addEventListener("mouseleave", () => {
          if (hoverHighlightTargetId !== null) {
            hoverHighlightTargetId = null;
            renderCanvasOnly();
          }
        });
        toggleBtn.addEventListener("click", () => {
          hoverHighlightTargetId = null;
          highlightTargetId = isHighlighted ? null : t.target_id;
          renderDetailView({ restoreTargetId: tid });
        });
        itemWrap.appendChild(toggleBtn);

        if (isFilteredOnly && targetFiltered.length > 0) {
          const grayBtn = document.createElement("button");
          grayBtn.type = "button";
          grayBtn.className = "fl-target-gray-btn";
          grayBtn.textContent = "看灰框";
          grayBtn.setAttribute("aria-label", `显示并高亮 ${t.name} 的过滤灰框`);
          grayBtn.addEventListener("click", () => {
            showFilteredCheckbox.checked = true;
            highlightTargetId = t.target_id;
            renderDetailView({ restoreTargetId: tid });
          });
          itemWrap.appendChild(grayBtn);
        }

        targetListEl.appendChild(itemWrap);
      }
    }

    // Restore keyboard focus cleanly after target list rebuild or nav button disablement
    if (focusedTargetId) {
      const targetBtn = [...targetListEl.querySelectorAll(".fl-target-toggle-btn")].find(
        (btn) => String(btn.dataset?.targetToggleId) === String(focusedTargetId)
      );
      if (targetBtn && typeof targetBtn.focus === "function") {
        targetBtn.focus();
      } else if (options.focusFallback && typeof options.focusFallback.focus === "function") {
        options.focusFallback.focus();
      }
    } else if (options.focusFallback && typeof options.focusFallback.focus === "function") {
      options.focusFallback.focus();
    } else if (activeEl === prevFrameBtn && prevFrameBtn.disabled) {
      (nextFrameBtn.disabled ? backToGridBtn : nextFrameBtn).focus?.();
    } else if (activeEl === nextFrameBtn && nextFrameBtn.disabled) {
      (prevFrameBtn.disabled ? backToGridBtn : prevFrameBtn).focus?.();
    }

    // Render filtered detections table
    filteredTbody.replaceChildren();
    if (filteredDets.length > 0) {
      filteredSection.hidden = false;
      for (const det of filteredDets) {
        const tr = document.createElement("tr");
        const tTd = document.createElement("td");
        tTd.textContent = det.target_name || det.target_id;
        tr.appendChild(tTd);

        const tileTd = document.createElement("td");
        tileTd.textContent = `tile #${det.tile_index}`;
        tr.appendChild(tileTd);

        const boxTd = document.createElement("td");
        boxTd.textContent =
          `(${Number(det.x).toFixed(1)}, ${Number(det.y).toFixed(1)}, ` +
          `${Number(det.w).toFixed(1)}, ${Number(det.h).toFixed(1)})`;
        tr.appendChild(boxTd);

        const rTd = document.createElement("td");
        rTd.textContent = det.filtered_reason || "—";
        tr.appendChild(rTd);

        filteredTbody.appendChild(tr);
      }
    } else {
      filteredSection.hidden = true;
    }

    // Render active batches provenance table
    batchTbody.replaceChildren();
    if (!batches.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 6;
      td.className = "muted-note";
      td.textContent = "暂无活跃推理批次记录。";
      tr.appendChild(td);
      batchTbody.appendChild(tr);
    } else {
      for (const b of batches) {
        const tr = document.createElement("tr");

        const idTd = document.createElement("td");
        idTd.textContent = `批 #${b.batch_index} / tile #${b.tile_index} (v${b.result_revision})`;
        tr.appendChild(idTd);

        const epTd = document.createElement("td");
        epTd.textContent = b.endpoint_name || b.endpoint_id || "未分配";
        tr.appendChild(epTd);

        const modelTd = document.createElement("td");
        const modelStr = b.actual_model || "—";
        const parserStr = b.actual_parser_profile || "—";
        modelTd.textContent = `${modelStr} / ${parserStr}`;
        tr.appendChild(modelTd);

        const stTd = document.createElement("td");
        const tone =
          b.status === "SUCCEEDED"
            ? "ok"
            : b.status === "FAILED"
              ? "danger"
              : "info";
        stTd.appendChild(makeBadge(b.status, tone));
        tr.appendChild(stTd);

        const latTd = document.createElement("td");
        latTd.textContent =
          b.latency_ms !== null && b.latency_ms !== undefined ? `${b.latency_ms} ms` : "—";
        tr.appendChild(latTd);

        const rawTd = document.createElement("td");
        if (b.error_code || b.error_message) {
          const errDiv = document.createElement("div");
          errDiv.style.color = "var(--danger)";
          errDiv.style.marginBottom = b.raw_response_excerpt ? "0.35rem" : "0";
          errDiv.textContent = [b.error_code, b.error_message].filter(Boolean).join(": ");
          rawTd.appendChild(errDiv);
        }
        if (b.raw_response_excerpt) {
          const pre = document.createElement("pre");
          pre.className = "fl-raw-pre";
          pre.textContent = String(b.raw_response_excerpt);
          rawTd.appendChild(pre);
        } else if (!b.error_code && !b.error_message) {
          rawTd.textContent = "—";
        }
        tr.appendChild(rawTd);

        batchTbody.appendChild(tr);
      }
    }

    updateToolbarButtons();
  }

  async function loadFrameDetail(frameId, { preserveConflictNotice = false } = {}) {
    if (!currentTaskId || frameId === null || frameId === undefined) {
      detailSeq += 1;
      currentFrameId = null;
      currentDetail = null;
      conflictNoticeText = "";
      conflictNoticeFrameId = null;
      renderDetailView();
      return;
    }
    const seq = ++detailSeq;
    const taskId = currentTaskId;
    const numericFrameId = Number(frameId);
    const isFrameSwitch = Number(currentDetail?.frame_id) !== numericFrameId;
    currentFrameId = numericFrameId;
    if (!preserveConflictNotice || Number(conflictNoticeFrameId) !== numericFrameId) {
      conflictNoticeText = "";
      conflictNoticeFrameId = null;
    }
    if (isFrameSwitch) {
      currentDetail = null;
      renderDetailView();
    }
    try {
      const detail = await apiFetch(
        `/api/tasks/${encodeURIComponent(taskId)}/frames/${encodeURIComponent(frameId)}`
      );
      if (destroyed || seq !== detailSeq || currentTaskId !== taskId) {
        return;
      }
      currentDetail = detail;
      renderDetailView();
    } catch (error) {
      if (!destroyed && seq === detailSeq) {
        showToast(error.message || "加载帧复核详情失败", "error");
      }
    }
  }

  async function openDetailForFrame(frameId) {
    lastGridAnchorFrameId = Number(frameId);
    viewMode = "detail";
    highlightTargetId = null;
    hoverHighlightTargetId = null;
    conflictNoticeText = "";
    conflictNoticeFrameId = null;
    updateViewVisibility();
    await loadFrameDetail(frameId);
    if (!destroyed && viewMode === "detail") {
      const targetFocus = !nextFrameBtn.disabled
        ? nextFrameBtn
        : !prevFrameBtn.disabled
          ? prevFrameBtn
          : backToGridBtn;
      targetFocus?.focus?.();
    }
  }

  async function loadFrames({
    targetPage = page,
    targetPageSize = pageSize,
    preferredFrameId = null,
    selectLastOnPage = false,
    clearSelectionOnSuccess = false,
    clearHighlightOnSuccess = false,
  } = {}) {
    if (!currentTaskId) {
      framesList = [];
      totalFrames = 0;
      totalPages = 0;
      currentFrameId = null;
      currentDetail = null;
      selectedIds.clear();
      updateViewVisibility();
      return true;
    }

    const requestedPage = Math.max(1, Number(targetPage) || 1);
    const requestedPageSize = Math.max(1, Number(targetPageSize) || pageSize);
    const seq = ++loadSeq;
    const taskId = currentTaskId;
    try {
      const data = await apiFetch(buildFramesQueryUrl(requestedPage, requestedPageSize));
      if (destroyed || seq !== loadSeq || currentTaskId !== taskId) {
        return false;
      }

      const nextTotalFrames = Number(data.total ?? 0);
      const nextTotalPages = Number(data.total_pages ?? 0);
      const nextFilterOptions = data.filter_options || {
        targets: [],
        videos: [],
        endpoints: [],
      };
      const nextFramesList = Array.isArray(data.frames)
        ? data.frames
        : Array.isArray(data.items)
          ? data.items
          : [];
      const serverPage = Number(data.page);
      const resolvedPage =
        Number.isInteger(serverPage) && serverPage >= 1 ? serverPage : requestedPage;

      // If requested page became empty after deletion/filtering, fall back to last non-empty page.
      if (!nextFramesList.length && resolvedPage > 1 && nextTotalFrames > 0) {
        const fallbackPage = Math.max(1, nextTotalPages);
        if (fallbackPage !== resolvedPage) {
          return loadFrames({
            targetPage: fallbackPage,
            targetPageSize: requestedPageSize,
            preferredFrameId,
            selectLastOnPage,
            clearSelectionOnSuccess,
            clearHighlightOnSuccess,
          });
        }
      }

      page = resolvedPage;
      pageSize = requestedPageSize;
      totalFrames = nextTotalFrames;
      totalPages = nextTotalPages;
      filterOptions = nextFilterOptions;
      framesList = nextFramesList;
      if (clearSelectionOnSuccess) {
        selectedIds.clear();
      }
      if (clearHighlightOnSuccess) {
        highlightTargetId = null;
        hoverHighlightTargetId = null;
      }

      // Prune selection to frame IDs visible on current page.
      const visibleIds = new Set(framesList.map((f) => Number(f.frame_id)));
      for (const id of [...selectedIds]) {
        if (!visibleIds.has(id)) {
          selectedIds.delete(id);
        }
      }

      renderFilterOptions();
      renderGrid();
      updateViewVisibility();

      if (viewMode === "detail" && framesList.length > 0) {
        let targetFid = preferredFrameId ?? currentFrameId;
        if (selectLastOnPage) {
          targetFid = framesList[framesList.length - 1].frame_id;
        } else if (
          targetFid === null ||
          !framesList.some((f) => Number(f.frame_id) === Number(targetFid))
        ) {
          targetFid = framesList[0].frame_id;
        }
        const shouldPreserveConflict =
          Boolean(conflictNoticeText) &&
          conflictNoticeFrameId !== null &&
          Number(targetFid) === Number(conflictNoticeFrameId);
        if (!shouldPreserveConflict) {
          conflictNoticeText = "";
          conflictNoticeFrameId = null;
        }
        await loadFrameDetail(targetFid, {
          preserveConflictNotice: shouldPreserveConflict,
        });
      } else if (!framesList.length) {
        detailSeq += 1;
        currentFrameId = null;
        currentDetail = null;
        conflictNoticeText = "";
        conflictNoticeFrameId = null;
        renderDetailView();
      }
      return true;
    } catch (error) {
      if (!destroyed && seq === loadSeq) {
        pageSizeSelect.value = String(pageSize);
        showToast(error.message || "加载复核帧列表失败", "error");
      }
      return false;
    }
  }

  async function mutateDeleteState(frameIds, deleted, { recordUndo = true } = {}) {
    if (!currentTaskId || !frameIds.length || isMutating) {
      return false;
    }
    const taskId = currentTaskId;
    const cleanIds = [...new Set(frameIds.map((id) => Number(id)).filter((id) => id > 0))];
    if (!cleanIds.length) {
      return false;
    }

    // Determine next preferred frame if deleting current frame in detail mode.
    let nextPreferred = currentFrameId;
    if (viewMode === "detail" && currentFrameId !== null && cleanIds.includes(currentFrameId)) {
      const idx = framesList.findIndex((f) => Number(f.frame_id) === Number(currentFrameId));
      if (idx >= 0) {
        if (idx + 1 < framesList.length) {
          nextPreferred = framesList[idx + 1].frame_id;
        } else if (idx - 1 >= 0) {
          nextPreferred = framesList[idx - 1].frame_id;
        }
      }
    }

    const mSeq = ++mutationSeq;
    isMutating = true;
    updateToolbarButtons();
    const endpoint = deleted ? "delete" : "restore";
    let succeeded = false;
    try {
      const res = await apiFetch(
        `/api/tasks/${encodeURIComponent(taskId)}/frames/${endpoint}`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ frame_ids: cleanIds }),
        }
      );
      if (destroyed || mSeq !== mutationSeq || currentTaskId !== taskId) {
        return false;
      }
      succeeded = true;
      const changedIds = Array.isArray(res?.frame_ids)
        ? [
            ...new Set(
              res.frame_ids
                .map((id) => Number(id))
                .filter((id) => Number.isInteger(id) && id > 0)
            ),
          ]
        : [];
      if (changedIds.length > 0) {
        if (recordUndo) {
          undoStack.push({ action: endpoint, frameIds: [...changedIds] });
        }
        for (const id of cleanIds) {
          selectedIds.delete(id);
        }
        showToast(
          deleted
            ? `已标记删除 ${changedIds.length} 帧（物理原图保留，按 Z 可撤销）`
            : `已恢复 ${changedIds.length} 帧`,
          "success"
        );
      } else {
        showToast("所选帧状态无变化", "info");
      }
      const currentChanged =
        currentFrameId !== null && changedIds.includes(Number(currentFrameId));
      await loadFrames({
        preferredFrameId:
          !currentChanged ||
          filters.hit_status === "ALL" ||
          filters.hit_status === (deleted ? "DELETED" : "HIT")
            ? currentFrameId
            : nextPreferred,
      });
    } catch (error) {
      if (!destroyed && mSeq === mutationSeq && currentTaskId === taskId) {
        showToast(error.message || (deleted ? "删除帧失败" : "恢复帧失败"), "error");
      }
    } finally {
      if (mSeq === mutationSeq) {
        isMutating = false;
      }
      if (!destroyed) {
        updateToolbarButtons();
        if (viewMode === "detail") {
          renderDetailView();
        }
      }
    }
    return succeeded;
  }

  async function undoLastMutation() {
    if (!currentTaskId || !undoStack.length || isMutating) {
      return;
    }
    const taskId = currentTaskId;
    const last = undoStack.pop();
    const nextDeleted = last.action === "restore";
    const ok = await mutateDeleteState(last.frameIds, nextDeleted, { recordUndo: false });
    if (!ok && !destroyed && currentTaskId === taskId) {
      undoStack.push(last);
      updateToolbarButtons();
    }
  }

  async function markCurrentReviewed() {
    if (!currentTaskId || !currentDetail || isMutating) {
      return;
    }
    if (!isDetailReviewReady(currentDetail)) {
      showToast(REVIEW_NOT_READY_MESSAGE, "warning");
      return;
    }
    const taskId = currentTaskId;
    const frameId = Number(currentDetail.frame_id);
    const expectedRevision = Number(currentDetail.result_revision);
    const mSeq = ++mutationSeq;
    isMutating = true;
    conflictNoticeText = "";
    conflictNoticeFrameId = null;
    updateToolbarButtons();
    markReviewedBtn.disabled = true;

    try {
      const res = await apiFetch(
        `/api/tasks/${encodeURIComponent(taskId)}/frames/${encodeURIComponent(frameId)}/mark-reviewed`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ expected_revision: expectedRevision }),
        }
      );
      if (destroyed || mSeq !== mutationSeq || currentTaskId !== taskId) {
        return;
      }
      showToast(`已确认复核帧 #${frameId}（修订 v${res.reviewed_revision}）`, "success");
      await loadFrames({ preferredFrameId: frameId });
    } catch (error) {
      if (destroyed || mSeq !== mutationSeq || currentTaskId !== taskId) {
        return;
      }
      if (error.status === 409) {
        const curRev = error.detail?.current_revision;
        const msg =
          error.message ||
          `该帧结果已更新至修订 v${curRev ?? "新版本"}，请查看最新结果后再标记已复核。`;
        conflictNoticeText = `${msg} 系统已自动为您刷新当前帧最新结果。`;
        conflictNoticeFrameId = frameId;
        showToast(msg, "warning", { durationMs: 6000 });
        await loadFrames({ preferredFrameId: frameId });
      } else {
        showToast(error.message || "标记已复核失败", "error");
      }
    } finally {
      if (mSeq === mutationSeq) {
        isMutating = false;
      }
      if (!destroyed) {
        updateToolbarButtons();
        if (viewMode === "detail") {
          renderDetailView();
        }
      }
    }
  }

  async function navigateFrame(delta) {
    if (!framesList.length) {
      return;
    }
    if (viewMode !== "detail") {
      const target = delta > 0 ? framesList[0] : framesList[framesList.length - 1];
      await openDetailForFrame(target.frame_id);
      return;
    }
    const idx = framesList.findIndex((f) => Number(f.frame_id) === Number(currentFrameId));
    const nextIdx = idx + delta;
    if (nextIdx >= 0 && nextIdx < framesList.length) {
      highlightTargetId = null;
      hoverHighlightTargetId = null;
      await loadFrameDetail(framesList[nextIdx].frame_id);
      return;
    }
    if (delta > 0 && page < totalPages) {
      await loadFrames({
        targetPage: page + 1,
        clearSelectionOnSuccess: true,
        clearHighlightOnSuccess: true,
      });
    } else if (delta < 0 && page > 1) {
      await loadFrames({
        targetPage: page - 1,
        selectLastOnPage: true,
        clearSelectionOnSuccess: true,
        clearHighlightOnSuccess: true,
      });
    }
  }

  function isReviewPaneVisible() {
    if (destroyed || !container.isConnected || container.hidden) {
      return false;
    }
    if (document.querySelector("dialog[open]")) {
      return false;
    }
    return container.getClientRects().length > 0;
  }

  function isTabControlFocused(el) {
    if (!el || typeof el !== "object") {
      return false;
    }
    if (el.getAttribute?.("role") === "tab") {
      return true;
    }
    if (typeof el.closest === "function" && el.closest('[role="tablist"]')) {
      return true;
    }
    return false;
  }

  function returnToGrid() {
    const anchorId = currentFrameId ?? lastGridAnchorFrameId;
    detailSeq += 1;
    viewMode = "grid";
    conflictNoticeText = "";
    conflictNoticeFrameId = null;
    updateViewVisibility();
    if (anchorId !== null && anchorId !== undefined) {
      const card = gridContainer.querySelector(`[data-frame-id="${anchorId}"]`);
      if (card) {
        card.scrollIntoView?.({ block: "nearest" });
        const btn =
          card.querySelector(`[data-inspect-frame="${anchorId}"]`) ||
          card.querySelector("button");
        btn?.focus?.();
      }
    }
  }

  function handleKeyDown(event) {
    if (!isReviewPaneVisible() || !currentTaskId) {
      return;
    }
    if (event.ctrlKey || event.metaKey || event.altKey) {
      return;
    }
    if (isEditableElement(event.target) || isEditableElement(document.activeElement)) {
      return;
    }
    if (isTabControlFocused(event.target) || isTabControlFocused(document.activeElement)) {
      return;
    }

    const key = event.key;
    if (key === "Escape" && viewMode === "detail") {
      event.preventDefault();
      returnToGrid();
    } else if (key === "ArrowLeft") {
      event.preventDefault();
      navigateFrame(-1);
    } else if (key === "ArrowRight") {
      event.preventDefault();
      navigateFrame(1);
    } else if (key === "Delete" || key === "x" || key === "X") {
      if (
        viewMode === "detail" &&
        !detailPane.hidden &&
        currentDetail &&
        !currentDetail.deleted_by_user
      ) {
        event.preventDefault();
        mutateDeleteState([currentDetail.frame_id], true);
      } else if (viewMode === "grid" && selectedIds.size > 0) {
        event.preventDefault();
        mutateDeleteState([...selectedIds], true);
      }
    } else if (key === "z" || key === "Z") {
      if (undoStack.length > 0) {
        event.preventDefault();
        undoLastMutation();
      }
    }
  }

  function handleResize() {
    if (!destroyed && viewMode === "detail" && currentDetail) {
      renderCanvasOnly();
    }
  }

  window.addEventListener("keydown", handleKeyDown);
  window.addEventListener("resize", handleResize);

  // --- Wire UI Events ---
  moreFiltersBtn.addEventListener("click", () => {
    moreFiltersOpen = !moreFiltersOpen;
    updateToolbarButtons();
  });

  function onFilterChanged() {
    conflictNoticeText = "";
    conflictNoticeFrameId = null;
    filters.target_id = targetSelect.value;
    filters.video_id = videoSelect.value;
    filters.endpoint_id = endpointSelect.value;
    filters.coverage = coverageSelect.value;
    filters.hit_status = hitSelect.value || "ALL";
    filters.needs_re_review = reReviewCheck.checked;
    filters.review_ready_only = readyCheck.checked;
    updateToolbarButtons();
    loadFrames({ targetPage: 1, clearSelectionOnSuccess: true });
  }

  targetSelect.addEventListener("change", onFilterChanged);
  videoSelect.addEventListener("change", onFilterChanged);
  endpointSelect.addEventListener("change", onFilterChanged);
  coverageSelect.addEventListener("change", onFilterChanged);
  hitSelect.addEventListener("change", onFilterChanged);
  reReviewCheck.addEventListener("change", onFilterChanged);
  readyCheck.addEventListener("change", onFilterChanged);

  resetFiltersBtn.addEventListener("click", () => {
    conflictNoticeText = "";
    conflictNoticeFrameId = null;
    filters.target_id = "";
    filters.video_id = "";
    filters.endpoint_id = "";
    filters.coverage = "";
    filters.hit_status = "ALL";
    filters.needs_re_review = false;
    filters.review_ready_only = false;
    targetSelect.value = "";
    videoSelect.value = "";
    endpointSelect.value = "";
    coverageSelect.value = "";
    hitSelect.value = "ALL";
    reReviewCheck.checked = false;
    readyCheck.checked = false;
    updateToolbarButtons();
    loadFrames({ targetPage: 1, clearSelectionOnSuccess: true });
  });

  refreshBtn.addEventListener("click", () => {
    conflictNoticeText = "";
    conflictNoticeFrameId = null;
    loadFrames();
  });

  gridModeBtn.addEventListener("click", () => {
    returnToGrid();
  });

  detailModeBtn.addEventListener("click", () => {
    if (!framesList.length) {
      return;
    }
    const targetFid =
      currentFrameId !== null &&
      framesList.some((f) => Number(f.frame_id) === Number(currentFrameId))
        ? currentFrameId
        : framesList[0].frame_id;
    openDetailForFrame(targetFid);
  });

  selectPageBtn.addEventListener("click", () => {
    for (const f of framesList) {
      selectedIds.add(Number(f.frame_id));
    }
    renderGrid();
    updateToolbarButtons();
  });

  clearSelBtn.addEventListener("click", () => {
    selectedIds.clear();
    renderGrid();
    updateToolbarButtons();
  });

  batchDeleteBtn.addEventListener("click", () => {
    if (selectedIds.size > 0) {
      mutateDeleteState([...selectedIds], true);
    }
  });

  batchRestoreBtn.addEventListener("click", () => {
    if (selectedIds.size > 0) {
      mutateDeleteState([...selectedIds], false);
    }
  });

  undoBtn.addEventListener("click", () => undoLastMutation());
  detailUndoBtn.addEventListener("click", () => undoLastMutation());

  pageSizeSelect.addEventListener("change", () => {
    const nextSize = Number(pageSizeSelect.value) || 50;
    loadFrames({
      targetPage: 1,
      targetPageSize: nextSize,
      clearSelectionOnSuccess: true,
    });
  });

  prevPageBtn.addEventListener("click", () => {
    if (page > 1) {
      loadFrames({ targetPage: page - 1, clearSelectionOnSuccess: true });
    }
  });

  nextPageBtn.addEventListener("click", () => {
    if (page < totalPages) {
      loadFrames({ targetPage: page + 1, clearSelectionOnSuccess: true });
    }
  });

  backToGridBtn.addEventListener("click", () => {
    returnToGrid();
  });

  prevFrameBtn.addEventListener("click", () => navigateFrame(-1));
  nextFrameBtn.addEventListener("click", () => navigateFrame(1));

  showFilteredCheckbox.addEventListener("change", () => {
    renderCanvasOnly();
  });

  clearHighlightBtn.addEventListener("click", () => {
    const prevId = highlightTargetId;
    highlightTargetId = null;
    hoverHighlightTargetId = null;
    renderDetailView({
      restoreTargetId: prevId !== null ? String(prevId) : null,
      focusFallback: targetListEl.querySelector(".fl-target-toggle-btn") || backToGridBtn,
    });
  });

  toggleDeleteBtn.addEventListener("click", () => {
    if (!currentDetail) {
      return;
    }
    mutateDeleteState([currentDetail.frame_id], !currentDetail.deleted_by_user);
  });

  markReviewedBtn.addEventListener("click", () => markCurrentReviewed());

  function onActivate(taskId, _monitor = null, tabOptions = null) {
    const normalized = taskId || null;
    if (normalized !== currentTaskId) {
      currentTaskId = normalized;
      loadSeq += 1;
      mutationSeq += 1;
      detailSeq += 1;
      isMutating = false;
      page = 1;
      totalFrames = 0;
      totalPages = 0;
      framesList = [];
      filterOptions = { targets: [], videos: [], endpoints: [] };
      viewMode = "grid";
      currentFrameId = null;
      lastGridAnchorFrameId = null;
      currentDetail = null;
      highlightTargetId = null;
      hoverHighlightTargetId = null;
      detailZoom = 1;
      syncZoomButtons();
      moreFiltersOpen = false;
      conflictNoticeText = "";
      conflictNoticeFrameId = null;
      selectedIds.clear();
      undoStack.length = 0;
      filters.target_id = "";
      filters.video_id = "";
      filters.endpoint_id = "";
      filters.coverage = "";
      filters.hit_status = "ALL";
      filters.needs_re_review = false;
      filters.review_ready_only = false;
      targetSelect.value = "";
      videoSelect.value = "";
      endpointSelect.value = "";
      coverageSelect.value = "";
      hitSelect.value = "ALL";
      reReviewCheck.checked = false;
      readyCheck.checked = false;
      renderFilterOptions();
      renderGrid();
      renderDetailView();
      updateViewVisibility();
    }
    if (tabOptions && typeof tabOptions === "object") {
      if (typeof tabOptions.coverage === "string") {
        viewMode = "grid";
        filters.coverage = tabOptions.coverage;
        coverageSelect.value = tabOptions.coverage;
        updateViewVisibility();
      }
    }
    loadFrames();
  }

  updateViewVisibility();

  return {
    onActivate,
    refresh: onActivate,
    destroy() {
      destroyed = true;
      window.removeEventListener("keydown", handleKeyDown);
      window.removeEventListener("resize", handleResize);
    },
  };
}
