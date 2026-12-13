import { apiFetch as defaultApiFetch } from "../api.js";
import {
  formatFrameHitSummary,
  formatInferenceStatusLabel,
  formatPtsMs,
  formatTargetPrimaryLabel,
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

const INFERENCE_STATUS_TONES = {
  COMPLETE: "ok",
  PARTIAL_FAILED: "warn",
  RUNNING: "info",
  PENDING: "default",
};

const TARGET_STATUS_RAW = {
  PRESENT: "1",
  ABSENT: "0",
  UNJUDGED: "空",
};

function formatTargetRaw(status) {
  return TARGET_STATUS_RAW[status] || "空";
}

function isNodeInside(ancestor, node) {
  if (!ancestor || !node) {
    return false;
  }
  if (ancestor === node) {
    return true;
  }
  if (typeof ancestor.contains === "function") {
    try {
      return ancestor.contains(node);
    } catch {
      // fall back to parentNode walk
    }
  }
  let cur = node;
  while (cur) {
    if (cur === ancestor) {
      return true;
    }
    cur = cur.parentNode || null;
  }
  return false;
}

function computeMonitorSyncKey(monitor) {
  if (!monitor || typeof monitor !== "object") {
    return "";
  }
  const f = monitor.funnel || {};
  return [
    monitor.task_id ?? "",
    monitor.status ?? "",
    monitor.run_epoch ?? "",
    monitor.plan_version ?? "",
    f.frames_retained ?? "",
    f.frames_complete ?? "",
    f.batches_succeeded ?? "",
    f.batches_failed ?? "",
    f.batches_running ?? "",
    f.batches_pending ?? "",
  ].join(":");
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
  let nextCursor = null;
  let prevCursor = null;
  let hasNext = false;
  let hasPrev = false;
  let framesList = [];
  let filterOptions = { targets: [], videos: [], endpoints: [] };

  let currentFrameId = null;
  let lastGridAnchorFrameId = null;
  let currentDetail = null;
  let detailLoadError = null;
  let refreshFailedNotice = null;
  let highlightTargetId = null;
  let hoverHighlightTargetId = null;
  let detailZoom = 1;
  let moreFiltersOpen = false;
  let conflictNoticeText = "";
  let conflictNoticeFrameId = null;
  let isMutating = false;
  let isLoadingList = false;
  let mutationSeq = 0;
  let loadSeq = 0;
  let detailSeq = 0;
  let lastMonitorSyncKey = "";

  const selectedIds = new Set();
  const undoStack = []; // Array<{ action: "delete" | "restore", frameIds: number[], frameTokens: Record<string, string> | null }>

  const committedFilters = {
    target_id: "",
    video_id: "",
    endpoint_id: "",
    coverage: "",
    hit_status: "ALL",
    needs_re_review: false,
    review_ready_only: false,
  };
  const filters = { ...committedFilters };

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

  function syncFilterControlsFromState(src = committedFilters) {
    filters.target_id = src.target_id;
    filters.video_id = src.video_id;
    filters.endpoint_id = src.endpoint_id;
    filters.coverage = src.coverage;
    filters.hit_status = src.hit_status;
    filters.needs_re_review = Boolean(src.needs_re_review);
    filters.review_ready_only = Boolean(src.review_ready_only);
    targetSelect.value = filters.target_id;
    videoSelect.value = filters.video_id;
    endpointSelect.value = filters.endpoint_id;
    coverageSelect.value = filters.coverage;
    hitSelect.value = filters.hit_status;
    reReviewCheck.checked = filters.needs_re_review;
    readyCheck.checked = filters.review_ready_only;
  }

  function commitFilterState(src) {
    committedFilters.target_id = src.target_id;
    committedFilters.video_id = src.video_id;
    committedFilters.endpoint_id = src.endpoint_id;
    committedFilters.coverage = src.coverage;
    committedFilters.hit_status = src.hit_status;
    committedFilters.needs_re_review = Boolean(src.needs_re_review);
    committedFilters.review_ready_only = Boolean(src.review_ready_only);
    syncFilterControlsFromState(committedFilters);
  }

  function captureDetailFocus() {
    const activeEl = document.activeElement;
    if (!activeEl || !isNodeInside(detailPane, activeEl)) {
      return null;
    }
    const targetToggleId = activeEl.dataset?.targetToggleId
      ? String(activeEl.dataset.targetToggleId)
      : null;
    let navControl = null;
    if (activeEl === prevFrameBtn) navControl = "prev";
    else if (activeEl === nextFrameBtn) navControl = "next";
    else if (activeEl === backToGridBtn) navControl = "back";
    else if (activeEl === markReviewedBtn) navControl = "markReviewed";
    else if (activeEl === toggleDeleteBtn) navControl = "toggleDelete";
    else if (activeEl === detailUndoBtn) navControl = "detailUndo";
    else if (activeEl === clearHighlightBtn) navControl = "clearHighlight";
    else if (activeEl === showFilteredCheckbox) navControl = "showFiltered";
    return { targetToggleId, navControl };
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
    const busy = isMutating || isLoadingList;
    batchDeleteBtn.disabled = busy || !currentTaskId || selCount === 0;
    batchRestoreBtn.disabled = busy || !currentTaskId || selCount === 0;
    batchDeleteBtn.textContent = selCount > 0 ? `批量删除 (${selCount})` : "批量删除";
    batchRestoreBtn.textContent = selCount > 0 ? `批量恢复 (${selCount})` : "批量恢复";

    const hasUndo = Boolean(currentTaskId) && undoStack.length > 0;
    const canUndo = !busy && hasUndo;
    undoBtn.disabled = !canUndo;
    detailUndoBtn.disabled = !canUndo;
    detailUndoBtn.hidden = !hasUndo;

    const showBatchBar =
      viewMode === "grid" && Boolean(currentTaskId) && (selCount > 0 || undoStack.length > 0);
    actionStrip.hidden = !showBatchBar;

    const secCount = countSecondaryFilters();
    moreFiltersBtn.setAttribute("aria-expanded", String(moreFiltersOpen));
    moreFiltersBtn.textContent = secCount > 0 ? `更多筛选 (${secCount})` : "更多筛选";
    moreFiltersBox.hidden = !moreFiltersOpen;

    gridModeBtn.setAttribute("aria-pressed", String(viewMode === "grid"));
    detailModeBtn.setAttribute("aria-pressed", String(viewMode === "detail"));

    selectPageBtn.disabled = busy || !framesList.length || viewMode !== "grid";
    clearSelBtn.disabled = busy || selCount === 0 || viewMode !== "grid";
    prevPageBtn.disabled = isLoadingList || !(hasPrev || page > 1);
    nextPageBtn.disabled = isLoadingList || !(hasNext || (totalPages > 0 && page < totalPages));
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
    committedFilters.target_id = filters.target_id;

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
    committedFilters.video_id = filters.video_id;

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
    committedFilters.endpoint_id = filters.endpoint_id;
  }

  function buildFramesQueryUrl(
    targetPage = page,
    targetPageSize = pageSize,
    activeFilters = filters,
    cursorOpts = null
  ) {
    const params = new URLSearchParams();
    params.set("page", String(targetPage));
    params.set("page_size", String(targetPageSize));
    if (
      cursorOpts?.afterFrameId !== null &&
      cursorOpts?.afterFrameId !== undefined &&
      cursorOpts?.afterFrameId !== ""
    ) {
      params.set("after_frame_id", String(cursorOpts.afterFrameId));
    } else if (
      cursorOpts?.beforeFrameId !== null &&
      cursorOpts?.beforeFrameId !== undefined &&
      cursorOpts?.beforeFrameId !== ""
    ) {
      params.set("before_frame_id", String(cursorOpts.beforeFrameId));
    }
    if (activeFilters.target_id) {
      params.set("target_id", activeFilters.target_id);
    }
    if (activeFilters.video_id) {
      params.set("video_id", activeFilters.video_id);
    }
    if (activeFilters.endpoint_id) {
      params.set("endpoint_id", activeFilters.endpoint_id);
    }
    if (activeFilters.coverage) {
      params.set("coverage", activeFilters.coverage);
    }
    if (activeFilters.hit_status) {
      params.set("hit_status", activeFilters.hit_status);
    }
    if (activeFilters.needs_re_review) {
      params.set("needs_re_review", "true");
    }
    if (activeFilters.review_ready_only) {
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

  function renderGrid({ preserveFocus = false } = {}) {
    let savedGridFocus = null;
    if (preserveFocus && document.activeElement && isNodeInside(gridContainer, document.activeElement)) {
      const ae = document.activeElement;
      if (ae.dataset?.inspectFrame) {
        savedGridFocus = { kind: "inspect", frameId: String(ae.dataset.inspectFrame) };
      } else if (ae.tagName === "INPUT" && ae.type === "checkbox") {
        savedGridFocus = { kind: "checkbox", ariaLabel: ae.getAttribute?.("aria-label") || "" };
      } else if (ae.tagName === "BUTTON") {
        savedGridFocus = { kind: "button", ariaLabel: ae.getAttribute?.("aria-label") || "" };
      }
    }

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
    prevPageBtn.disabled = isLoadingList || !(hasPrev || page > 1);
    nextPageBtn.disabled = isLoadingList || !(hasNext || (totalPages > 0 && page < totalPages));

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

      const infLabel = formatInferenceStatusLabel(frame.inference_status);
      const infBadgeTone = INFERENCE_STATUS_TONES[frame.inference_status] || "info";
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
      const filteredBoxCount = Array.isArray(frame.filtered_detections)
        ? frame.filtered_detections.length
        : 0;
      const hitSummary = formatFrameHitSummary(frame);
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

    if (savedGridFocus) {
      let restoreEl = null;
      if (savedGridFocus.kind === "inspect") {
        restoreEl = [...gridContainer.querySelectorAll("button")].find(
          (b) => String(b.dataset?.inspectFrame || "") === savedGridFocus.frameId
        );
      } else if (savedGridFocus.kind === "checkbox" && savedGridFocus.ariaLabel) {
        restoreEl = [...gridContainer.querySelectorAll("input")].find(
          (i) => i.getAttribute?.("aria-label") === savedGridFocus.ariaLabel
        );
      } else if (savedGridFocus.kind === "button" && savedGridFocus.ariaLabel) {
        restoreEl = [...gridContainer.querySelectorAll("button")].find(
          (b) => b.getAttribute?.("aria-label") === savedGridFocus.ariaLabel
        );
      }
      restoreEl?.focus?.();
    }
  }

  function appendDetailNotice(text, tone = null, actionLabel = null, onAction = null) {
    const box = document.createElement("div");
    box.className = actionLabel ? "notice fl-review-bar-row" : "notice";
    if (tone) {
      box.dataset.tone = tone;
    }
    if (actionLabel && typeof onAction === "function") {
      const span = document.createElement("span");
      span.textContent = text;
      const btn = document.createElement("button");
      btn.type = "button";
      btn.textContent = actionLabel;
      btn.addEventListener("click", onAction);
      box.appendChild(span);
      box.appendChild(btn);
    } else {
      box.textContent = text;
    }
    detailAlertsHost.appendChild(box);
  }

  function renderDetailView(options = {}) {
    const liveFocus = captureDetailFocus();
    const focusSnap = options.focusSnapshot || liveFocus;
    const focusedTargetId = options.restoreTargetId ?? focusSnap?.targetToggleId ?? null;
    const focusedNavControl = options.restoreTargetId ? null : (focusSnap?.navControl ?? null);

    detailAlertsHost.replaceChildren();
    detailBadges.replaceChildren();

    if (detailLoadError) {
      appendDetailNotice(
        `加载帧 #${detailLoadError.frameId} 复核详情失败：${detailLoadError.message}`,
        "danger",
        `重试加载帧 #${detailLoadError.frameId}`,
        detailLoadError.retryFn
      );
    }

    if (refreshFailedNotice) {
      appendDetailNotice(
        refreshFailedNotice.message,
        "danger",
        "重试刷新",
        refreshFailedNotice.retryFn
      );
    }

    const detail = currentDetail;
    const idx = framesList.findIndex((f) => Number(f.frame_id) === Number(currentFrameId));
    const displayPos = idx >= 0 ? idx + 1 : 0;
    frameIndexLabel.textContent =
      totalPages > 1
        ? `${displayPos}/${framesList.length}（第 ${page}/${totalPages} 页）`
        : `${displayPos} / ${framesList.length}`;

    const hasPrevFrame = idx > 0 || hasPrev || page > 1;
    const hasNextFrame =
      (idx >= 0 && idx < framesList.length - 1) || hasNext || page < totalPages;
    prevFrameBtn.disabled = !hasPrevFrame;
    nextFrameBtn.disabled = !hasNextFrame;

    if (!detail) {
      detailAlertsHost.hidden = detailAlertsHost.children.length === 0;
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
      updateToolbarButtons();
      return;
    }

    lastGridAnchorFrameId = Number(detail.frame_id);
    const reviewReady = isDetailReviewReady(detail);

    if (conflictNoticeText) {
      appendDetailNotice(conflictNoticeText, "danger");
    }

    if (!reviewReady) {
      appendDetailNotice(REVIEW_NOT_READY_MESSAGE);
    }

    if (detail.needs_re_review) {
      appendDetailNotice(
        `结果已更新需重看：上次复核修订 v${detail.reviewed_revision}，` +
          `当前最新修订 v${detail.result_revision}。`
      );
    }

    if (detail.deleted_by_user) {
      appendDetailNotice(
        "当前帧已人工排除，导出时自动跳过；物理原图仍保留，可随时恢复。",
        "danger"
      );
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

    const infLabel = formatInferenceStatusLabel(detail.inference_status);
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

    toggleDeleteBtn.disabled = isMutating || isLoadingList;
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
    markReviewedBtn.disabled = isMutating || isLoadingList || !reviewReady;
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
        const primaryText = formatTargetPrimaryLabel(t.status);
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
    const curActive = document.activeElement;
    const canRestoreFocus =
      Boolean(options.restoreTargetId) ||
      Boolean(options.focusFallback) ||
      !curActive ||
      curActive === document.body ||
      curActive === document.documentElement ||
      curActive.isConnected === false ||
      isNodeInside(detailPane, curActive);
    if (canRestoreFocus) {
      const getFirstEnabledNav = () =>
        [nextFrameBtn, prevFrameBtn, backToGridBtn].find((b) => b && !b.disabled && !b.hidden) ||
        backToGridBtn;
      const navControlMap = {
        prev: prevFrameBtn,
        next: nextFrameBtn,
        back: backToGridBtn,
        markReviewed: markReviewedBtn,
        toggleDelete: toggleDeleteBtn,
        detailUndo: detailUndoBtn,
        clearHighlight: clearHighlightBtn,
        showFiltered: showFilteredCheckbox,
      };
      if (focusedTargetId) {
        const targetBtns = [...targetListEl.querySelectorAll(".fl-target-toggle-btn")];
        const targetBtn =
          targetBtns.find((btn) => String(btn.dataset?.targetToggleId) === String(focusedTargetId)) ||
          targetBtns[0] ||
          null;
        if (targetBtn && typeof targetBtn.focus === "function") {
          targetBtn.focus();
        } else if (
          options.focusFallback &&
          !options.focusFallback.disabled &&
          !options.focusFallback.hidden &&
          typeof options.focusFallback.focus === "function"
        ) {
          options.focusFallback.focus();
        } else {
          getFirstEnabledNav()?.focus?.();
        }
      } else if (focusedNavControl) {
        const ctrl = navControlMap[focusedNavControl] || null;
        if (ctrl && !ctrl.disabled && !ctrl.hidden) {
          ctrl.focus?.();
        } else if (focusedNavControl === "prev") {
          (nextFrameBtn.disabled ? backToGridBtn : nextFrameBtn).focus?.();
        } else if (focusedNavControl === "next") {
          (prevFrameBtn.disabled ? backToGridBtn : prevFrameBtn).focus?.();
        } else {
          getFirstEnabledNav()?.focus?.();
        }
      } else if (
        options.focusFallback &&
        !options.focusFallback.disabled &&
        !options.focusFallback.hidden &&
        typeof options.focusFallback.focus === "function"
      ) {
        options.focusFallback.focus();
      } else if (curActive === prevFrameBtn && prevFrameBtn.disabled) {
        (nextFrameBtn.disabled ? backToGridBtn : nextFrameBtn).focus?.();
      } else if (curActive === nextFrameBtn && nextFrameBtn.disabled) {
        (prevFrameBtn.disabled ? backToGridBtn : prevFrameBtn).focus?.();
      } else if (curActive === markReviewedBtn && markReviewedBtn.disabled) {
        getFirstEnabledNav()?.focus?.();
      } else if (curActive === detailUndoBtn && (detailUndoBtn.disabled || detailUndoBtn.hidden)) {
        getFirstEnabledNav()?.focus?.();
      }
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

  async function loadFrameDetail(
    frameId,
    {
      preserveConflictNotice = false,
      clearHighlightOnSuccess = false,
      focusSnapshot = null,
      silent = false,
    } = {}
  ) {
    if (!currentTaskId || frameId === null || frameId === undefined) {
      detailSeq += 1;
      currentFrameId = null;
      currentDetail = null;
      detailLoadError = null;
      refreshFailedNotice = null;
      conflictNoticeText = "";
      conflictNoticeFrameId = null;
      renderDetailView();
      return false;
    }
    const seq = ++detailSeq;
    const taskId = currentTaskId;
    const numericFrameId = Number(frameId);
    const prevFrameId = currentFrameId;
    const prevDetail = currentDetail;
    const capturedFocus = focusSnapshot ?? captureDetailFocus();
    try {
      const detail = await apiFetch(
        `/api/tasks/${encodeURIComponent(taskId)}/frames/${encodeURIComponent(frameId)}`
      );
      if (destroyed || seq !== detailSeq || currentTaskId !== taskId) {
        return false;
      }
      currentFrameId = numericFrameId;
      currentDetail = detail;
      detailLoadError = null;
      refreshFailedNotice = null;
      if (clearHighlightOnSuccess) {
        highlightTargetId = null;
        hoverHighlightTargetId = null;
      }
      if (!preserveConflictNotice || Number(conflictNoticeFrameId) !== numericFrameId) {
        conflictNoticeText = "";
        conflictNoticeFrameId = null;
      }
      renderDetailView({ focusSnapshot: capturedFocus });
      return true;
    } catch (error) {
      if (!destroyed && seq === detailSeq && currentTaskId === taskId) {
        currentFrameId = prevFrameId;
        currentDetail = prevDetail;
        const msg = error?.message || "加载帧复核详情失败";
        detailLoadError = {
          frameId: numericFrameId,
          message: msg,
          retryFn: () => {
            loadFrameDetail(numericFrameId, {
              preserveConflictNotice,
              clearHighlightOnSuccess,
              focusSnapshot: captureDetailFocus(),
            });
          },
        };
        if (!silent) {
          showToast(msg, "error");
        }
        renderDetailView({ focusSnapshot: capturedFocus });
      }
      return false;
    }
  }

  async function openDetailForFrame(frameId) {
    lastGridAnchorFrameId = Number(frameId);
    viewMode = "detail";
    highlightTargetId = null;
    hoverHighlightTargetId = null;
    detailLoadError = null;
    refreshFailedNotice = null;
    conflictNoticeText = "";
    conflictNoticeFrameId = null;
    updateViewVisibility();
    const ok = await loadFrameDetail(frameId);
    if (!destroyed && viewMode === "detail") {
      if (ok) {
        const targetFocus = !nextFrameBtn.disabled
          ? nextFrameBtn
          : !prevFrameBtn.disabled
            ? prevFrameBtn
            : backToGridBtn;
        targetFocus?.focus?.();
      } else {
        const retryBtn = detailAlertsHost.querySelector("button");
        (retryBtn || backToGridBtn)?.focus?.();
      }
    }
  }

  async function loadFrames({
    targetPage = page,
    targetPageSize = pageSize,
    cursorOpts = null,
    nextFilters = null,
    preferredFrameId = null,
    selectLastOnPage = false,
    clearSelectionOnSuccess = false,
    clearHighlightOnSuccess = false,
    focusSnapshot = null,
    silent = false,
  } = {}) {
    if (!currentTaskId) {
      framesList = [];
      totalFrames = 0;
      totalPages = 0;
      nextCursor = null;
      prevCursor = null;
      hasNext = false;
      hasPrev = false;
      currentFrameId = null;
      currentDetail = null;
      detailLoadError = null;
      refreshFailedNotice = null;
      selectedIds.clear();
      updateViewVisibility();
      return true;
    }

    const hasNextFilters = Boolean(nextFilters && typeof nextFilters === "object");
    const effectiveFilters = hasNextFilters ? nextFilters : committedFilters;
    const requestedPage = Math.max(1, Number(targetPage) || 1);
    const requestedPageSize = Math.max(1, Number(targetPageSize) || pageSize);
    const seq = ++loadSeq;
    const taskId = currentTaskId;
    const capturedFocus = focusSnapshot ?? (viewMode === "detail" ? captureDetailFocus() : null);

    if (!silent) {
      isLoadingList = true;
      updateToolbarButtons();
    }

    try {
      const data = await apiFetch(
        buildFramesQueryUrl(requestedPage, requestedPageSize, effectiveFilters, cursorOpts)
      );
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
      const rawNextCursor =
        data.next_cursor !== undefined && data.next_cursor !== null && data.next_cursor !== ""
          ? data.next_cursor
          : null;
      const rawPrevCursor =
        data.prev_cursor !== undefined && data.prev_cursor !== null && data.prev_cursor !== ""
          ? data.prev_cursor
          : null;
      const nextHasNext =
        typeof data.has_next === "boolean"
          ? data.has_next
          : nextTotalPages > 0 && resolvedPage < nextTotalPages;
      const nextHasPrev =
        typeof data.has_prev === "boolean" ? data.has_prev : resolvedPage > 1;

      // If requested page became empty after deletion/filtering, fall back to last non-empty page.
      if (!nextFramesList.length && resolvedPage > 1 && nextTotalFrames > 0) {
        const fallbackPage = Math.max(1, nextTotalPages);
        if (fallbackPage !== resolvedPage) {
          return loadFrames({
            targetPage: fallbackPage,
            targetPageSize: requestedPageSize,
            nextFilters: hasNextFilters ? { ...nextFilters } : null,
            preferredFrameId,
            selectLastOnPage,
            clearSelectionOnSuccess,
            clearHighlightOnSuccess,
            focusSnapshot: capturedFocus,
            silent,
          });
        }
      }

      // In detail view, fetch target frame detail BEFORE committing page/list/selection state
      // so a failed cross-page or refresh detail request never advances page or skips frames.
      let fetchedDetail = null;
      let targetFid = null;
      let shouldPreserveConflict = false;
      if (viewMode === "detail" && nextFramesList.length > 0) {
        targetFid = preferredFrameId ?? currentFrameId;
        if (selectLastOnPage) {
          targetFid = nextFramesList[nextFramesList.length - 1].frame_id;
        } else if (
          targetFid === null ||
          !nextFramesList.some((f) => Number(f.frame_id) === Number(targetFid))
        ) {
          targetFid = nextFramesList[0].frame_id;
        }
        shouldPreserveConflict =
          Boolean(conflictNoticeText) &&
          conflictNoticeFrameId !== null &&
          Number(targetFid) === Number(conflictNoticeFrameId);
        const dSeq = ++detailSeq;
        try {
          fetchedDetail = await apiFetch(
            `/api/tasks/${encodeURIComponent(taskId)}/frames/${encodeURIComponent(targetFid)}`
          );
        } catch (detailError) {
          if (!destroyed && seq === loadSeq && currentTaskId === taskId) {
            isLoadingList = false;
            if (hasNextFilters) {
              syncFilterControlsFromState(committedFilters);
            }
            pageSizeSelect.value = String(pageSize);
            const msg = detailError?.message || `加载帧 #${targetFid} 复核详情失败`;
            detailLoadError = {
              frameId: Number(targetFid),
              message: msg,
              retryFn: () => {
                loadFrames({
                  targetPage: requestedPage,
                  targetPageSize: requestedPageSize,
                  cursorOpts,
                  nextFilters: hasNextFilters ? { ...nextFilters } : null,
                  preferredFrameId: Number(targetFid),
                  selectLastOnPage,
                  clearSelectionOnSuccess,
                  clearHighlightOnSuccess,
                  focusSnapshot: captureDetailFocus(),
                });
              },
            };
            if (!silent) {
              showToast(msg, "error");
            }
            renderDetailView({ focusSnapshot: capturedFocus });
          }
          return false;
        }
        if (destroyed || seq !== loadSeq || dSeq !== detailSeq || currentTaskId !== taskId) {
          return false;
        }
      }

      if (hasNextFilters) {
        commitFilterState(nextFilters);
      }
      page = resolvedPage;
      pageSize = requestedPageSize;
      totalFrames = nextTotalFrames;
      totalPages = nextTotalPages;
      nextCursor = rawNextCursor;
      prevCursor = rawPrevCursor;
      hasNext = nextHasNext;
      hasPrev = nextHasPrev;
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

      if (seq === loadSeq) {
        isLoadingList = false;
      }

      renderFilterOptions();
      renderGrid({ preserveFocus: silent });
      updateViewVisibility();

      if (viewMode === "detail" && framesList.length > 0 && fetchedDetail) {
        if (!shouldPreserveConflict) {
          conflictNoticeText = "";
          conflictNoticeFrameId = null;
        }
        currentFrameId = Number(targetFid);
        currentDetail = fetchedDetail;
        detailLoadError = null;
        if (refreshFailedNotice && Number(refreshFailedNotice.frameId) === Number(targetFid)) {
          refreshFailedNotice = null;
        }
        renderDetailView({ focusSnapshot: capturedFocus });
      } else if (!framesList.length) {
        detailSeq += 1;
        currentFrameId = null;
        currentDetail = null;
        detailLoadError = null;
        refreshFailedNotice = null;
        conflictNoticeText = "";
        conflictNoticeFrameId = null;
        renderDetailView();
      }
      return true;
    } catch (error) {
      if (!destroyed && seq === loadSeq && currentTaskId === taskId) {
        isLoadingList = false;
        if (hasNextFilters) {
          syncFilterControlsFromState(committedFilters);
          if (!silent) {
            showToast(
              `筛选加载失败，已恢复上次筛选条件：${error?.message || "请求失败"}`,
              "error"
            );
          }
        } else {
          pageSizeSelect.value = String(pageSize);
          if (!silent) {
            showToast(error?.message || "加载复核帧列表失败", "error");
          }
        }
        updateToolbarButtons();
      }
      return false;
    } finally {
      if (seq === loadSeq) {
        isLoadingList = false;
        if (!destroyed) {
          updateToolbarButtons();
        }
      }
    }
  }

  async function mutateDeleteState(
    frameIds,
    deleted,
    { recordUndo = true, expectedTokens = null, isUndo = false } = {}
  ) {
    if (!currentTaskId || !frameIds.length || isMutating || isLoadingList) {
      return false;
    }
    const taskId = currentTaskId;
    const cleanIds = [...new Set(frameIds.map((id) => Number(id)).filter((id) => id > 0))];
    if (!cleanIds.length) {
      return false;
    }
    const focusSnap = viewMode === "detail" ? captureDetailFocus() : null;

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
    const reqBody = { frame_ids: cleanIds };
    if (
      expectedTokens &&
      typeof expectedTokens === "object" &&
      Object.keys(expectedTokens).length > 0
    ) {
      reqBody.expected_tokens = expectedTokens;
    }
    let succeeded = false;
    try {
      const res = await apiFetch(
        `/api/tasks/${encodeURIComponent(taskId)}/frames/${endpoint}`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(reqBody),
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
      const skippedConflictIds = Array.isArray(res?.skipped_conflict_ids)
        ? [
            ...new Set(
              res.skipped_conflict_ids
                .map((id) => Number(id))
                .filter((id) => Number.isInteger(id) && id > 0)
            ),
          ]
        : [];

      if (changedIds.length > 0) {
        if (recordUndo) {
          let storedTokens = null;
          const rawTokens =
            res?.frame_tokens && typeof res.frame_tokens === "object" ? res.frame_tokens : null;
          if (rawTokens) {
            const filteredTokens = {};
            for (const cid of changedIds) {
              const key = String(cid);
              if (rawTokens[key] !== undefined && rawTokens[key] !== null) {
                filteredTokens[key] = rawTokens[key];
              } else if (rawTokens[cid] !== undefined && rawTokens[cid] !== null) {
                filteredTokens[key] = rawTokens[cid];
              }
            }
            if (Object.keys(filteredTokens).length > 0) {
              storedTokens = filteredTokens;
            }
          }
          undoStack.push({
            action: endpoint,
            frameIds: [...changedIds],
            frameTokens: storedTokens,
          });
        }
        for (const id of cleanIds) {
          selectedIds.delete(id);
        }
      }

      if (skippedConflictIds.length > 0) {
        const conflictList = skippedConflictIds.map((id) => `#${id}`).join("、");
        if (changedIds.length > 0) {
          showToast(
            `${isUndo ? "已撤销" : deleted ? "已删除" : "已恢复"} ${changedIds.length} 帧；` +
              `另有 ${skippedConflictIds.length} 帧（${conflictList}）因存在新操作冲突已跳过，列表已刷新。`,
            "warning",
            { durationMs: 6000 }
          );
        } else {
          showToast(
            `${isUndo ? "撤销已跳过" : "操作已跳过"}：${skippedConflictIds.length} 帧（${conflictList}）` +
              "已被其他操作修改，未覆盖最新状态。",
            "warning",
            { durationMs: 6000 }
          );
        }
      } else if (changedIds.length > 0) {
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
        focusSnapshot: focusSnap,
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
          renderDetailView({ focusSnapshot: focusSnap });
        }
      }
    }
    return succeeded;
  }

  async function undoLastMutation() {
    if (!currentTaskId || !undoStack.length || isMutating || isLoadingList) {
      return;
    }
    const taskId = currentTaskId;
    const last = undoStack.pop();
    const nextDeleted = last.action === "restore";
    const ok = await mutateDeleteState(last.frameIds, nextDeleted, {
      recordUndo: false,
      expectedTokens: last.frameTokens || null,
      isUndo: true,
    });
    if (!ok && !destroyed && currentTaskId === taskId) {
      undoStack.push(last);
      updateToolbarButtons();
    }
  }

  async function markCurrentReviewed() {
    if (!currentTaskId || !currentDetail || isMutating || isLoadingList) {
      return;
    }
    if (!isDetailReviewReady(currentDetail)) {
      showToast(REVIEW_NOT_READY_MESSAGE, "warning");
      return;
    }
    const taskId = currentTaskId;
    const frameId = Number(currentDetail.frame_id);
    const expectedRevision = Number(currentDetail.result_revision);
    const focusSnap = captureDetailFocus();
    const mSeq = ++mutationSeq;
    isMutating = true;
    conflictNoticeText = "";
    conflictNoticeFrameId = null;
    refreshFailedNotice = null;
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
      const stillOnFrame = viewMode === "detail" && Number(currentFrameId) === frameId;
      await loadFrames({
        preferredFrameId: stillOnFrame ? frameId : currentFrameId,
        focusSnapshot: stillOnFrame ? focusSnap : captureDetailFocus(),
      });
    } catch (error) {
      if (destroyed || mSeq !== mutationSeq || currentTaskId !== taskId) {
        return;
      }
      if (error.status === 409) {
        const curRev = error.detail?.current_revision;
        const msg =
          error.message ||
          `该帧结果已更新至修订 v${curRev ?? "新版本"}，请查看最新结果后再标记已复核。`;
        const stillOnFrame = viewMode === "detail" && Number(currentFrameId) === frameId;
        conflictNoticeText = `${msg} 正在刷新当前帧最新结果...`;
        conflictNoticeFrameId = frameId;
        showToast(msg, "warning", { durationMs: 6000 });
        if (stillOnFrame) {
          renderDetailView({ focusSnapshot: focusSnap });
        }
        const ok = await loadFrames({
          preferredFrameId: stillOnFrame ? frameId : currentFrameId,
          focusSnapshot: stillOnFrame ? focusSnap : captureDetailFocus(),
        });
        if (destroyed || mSeq !== mutationSeq || currentTaskId !== taskId) {
          return;
        }
        if (ok) {
          if (Number(conflictNoticeFrameId) === frameId) {
            conflictNoticeText = `${msg} 系统已自动为您刷新当前帧最新结果。`;
            refreshFailedNotice = null;
          }
        } else {
          conflictNoticeText = "";
          conflictNoticeFrameId = null;
          detailLoadError = null;
          refreshFailedNotice = {
            frameId,
            message: `${msg} 自动刷新最新结果失败，请点击重试刷新后再确认复核。`,
            retryFn: async () => {
              const retryOk = await loadFrames({
                preferredFrameId: frameId,
                focusSnapshot: captureDetailFocus(),
              });
              if (retryOk && !destroyed && currentTaskId === taskId) {
                refreshFailedNotice = null;
                conflictNoticeText = `${msg} 系统已自动为您刷新当前帧最新结果。`;
                conflictNoticeFrameId = frameId;
                renderDetailView({ focusSnapshot: captureDetailFocus() });
              }
            },
          };
        }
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
          const stillSame = Number(currentFrameId) === frameId;
          renderDetailView({
            focusSnapshot: stillSame ? focusSnap : captureDetailFocus(),
          });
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
    const focusSnap = captureDetailFocus();
    const idx = framesList.findIndex((f) => Number(f.frame_id) === Number(currentFrameId));
    const nextIdx = idx + delta;
    if (nextIdx >= 0 && nextIdx < framesList.length) {
      await loadFrameDetail(framesList[nextIdx].frame_id, {
        clearHighlightOnSuccess: true,
        focusSnapshot: focusSnap,
      });
      return;
    }
    if (delta > 0 && (hasNext || page < totalPages)) {
      await loadFrames({
        targetPage: page + 1,
        cursorOpts: nextCursor !== null ? { afterFrameId: nextCursor } : null,
        clearSelectionOnSuccess: true,
        clearHighlightOnSuccess: true,
        focusSnapshot: focusSnap,
      });
    } else if (delta < 0 && (hasPrev || page > 1)) {
      await loadFrames({
        targetPage: Math.max(1, page - 1),
        cursorOpts: prevCursor !== null ? { beforeFrameId: prevCursor } : null,
        selectLastOnPage: true,
        clearSelectionOnSuccess: true,
        clearHighlightOnSuccess: true,
        focusSnapshot: focusSnap,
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

  function isNeutralFocusTarget(node) {
    return (
      node === null ||
      node === undefined ||
      node === document.body ||
      node === document.documentElement ||
      node === window
    );
  }

  function isShortcutAllowedNode(node) {
    if (isNeutralFocusTarget(node)) {
      return true;
    }
    if (!isNodeInside(container, node)) {
      return false;
    }
    if (isNodeInside(toolbar, node)) {
      return false;
    }
    let cur = node;
    while (cur && cur !== container) {
      const curTag = String(cur.tagName || "").toUpperCase();
      if (curTag === "A" || curTag === "SUMMARY") {
        return false;
      }
      cur = cur.parentNode || null;
    }
    const tag = String(node.tagName || "").toUpperCase();
    if (tag === "INPUT") {
      const inputType = String(node.type || node.getAttribute?.("type") || "").toLowerCase();
      if (inputType === "radio") {
        return false;
      }
    }
    return true;
  }

  function returnToGrid() {
    const anchorId = currentFrameId ?? lastGridAnchorFrameId;
    detailSeq += 1;
    viewMode = "grid";
    detailLoadError = null;
    refreshFailedNotice = null;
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
    if (!isShortcutAllowedNode(event.target) || !isShortcutAllowedNode(document.activeElement)) {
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
    const nextFilters = {
      target_id: targetSelect.value,
      video_id: videoSelect.value,
      endpoint_id: endpointSelect.value,
      coverage: coverageSelect.value,
      hit_status: hitSelect.value || "ALL",
      needs_re_review: reReviewCheck.checked,
      review_ready_only: readyCheck.checked,
    };
    loadFrames({
      targetPage: 1,
      nextFilters,
      clearSelectionOnSuccess: true,
    });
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
    const nextFilters = {
      target_id: "",
      video_id: "",
      endpoint_id: "",
      coverage: "",
      hit_status: "ALL",
      needs_re_review: false,
      review_ready_only: false,
    };
    targetSelect.value = "";
    videoSelect.value = "";
    endpointSelect.value = "";
    coverageSelect.value = "";
    hitSelect.value = "ALL";
    reReviewCheck.checked = false;
    readyCheck.checked = false;
    loadFrames({
      targetPage: 1,
      nextFilters,
      clearSelectionOnSuccess: true,
    });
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
    if (isMutating || isLoadingList) {
      return;
    }
    for (const f of framesList) {
      selectedIds.add(Number(f.frame_id));
    }
    renderGrid();
    updateToolbarButtons();
  });

  clearSelBtn.addEventListener("click", () => {
    if (isMutating || isLoadingList) {
      return;
    }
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
    if (hasPrev || page > 1) {
      loadFrames({
        targetPage: Math.max(1, page - 1),
        cursorOpts: prevCursor !== null ? { beforeFrameId: prevCursor } : null,
        clearSelectionOnSuccess: true,
      });
    }
  });

  nextPageBtn.addEventListener("click", () => {
    if (hasNext || (totalPages > 0 && page < totalPages)) {
      loadFrames({
        targetPage: page + 1,
        cursorOpts: nextCursor !== null ? { afterFrameId: nextCursor } : null,
        clearSelectionOnSuccess: true,
      });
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

  function onActivate(taskId, monitor = null, tabOptions = null) {
    const normalized = taskId || null;
    if (normalized !== currentTaskId) {
      currentTaskId = normalized;
      loadSeq += 1;
      mutationSeq += 1;
      detailSeq += 1;
      isMutating = false;
      isLoadingList = false;
      page = 1;
      totalFrames = 0;
      totalPages = 0;
      nextCursor = null;
      prevCursor = null;
      hasNext = false;
      hasPrev = false;
      framesList = [];
      filterOptions = { targets: [], videos: [], endpoints: [] };
      viewMode = "grid";
      currentFrameId = null;
      lastGridAnchorFrameId = null;
      currentDetail = null;
      detailLoadError = null;
      refreshFailedNotice = null;
      highlightTargetId = null;
      hoverHighlightTargetId = null;
      detailZoom = 1;
      syncZoomButtons();
      moreFiltersOpen = false;
      conflictNoticeText = "";
      conflictNoticeFrameId = null;
      lastMonitorSyncKey = computeMonitorSyncKey(monitor);
      selectedIds.clear();
      undoStack.length = 0;
      commitFilterState({
        target_id: "",
        video_id: "",
        endpoint_id: "",
        coverage: "",
        hit_status: "ALL",
        needs_re_review: false,
        review_ready_only: false,
      });
      renderFilterOptions();
      renderGrid();
      renderDetailView();
      updateViewVisibility();
    } else if (monitor) {
      lastMonitorSyncKey = computeMonitorSyncKey(monitor);
    }
    if (tabOptions && typeof tabOptions === "object") {
      if (typeof tabOptions.coverage === "string") {
        viewMode = "grid";
        committedFilters.coverage = tabOptions.coverage;
        filters.coverage = tabOptions.coverage;
        coverageSelect.value = tabOptions.coverage;
        updateViewVisibility();
      }
    }
    loadFrames();
  }

  function onMonitorUpdate(taskId, monitor = null) {
    if (destroyed || !currentTaskId || String(taskId || "") !== String(currentTaskId)) {
      return;
    }
    if (isMutating || isLoadingList) {
      return;
    }
    if (monitor && typeof monitor === "object") {
      const nextKey = computeMonitorSyncKey(monitor);
      if (nextKey && nextKey === lastMonitorSyncKey) {
        return;
      }
      lastMonitorSyncKey = nextKey;
    }
    const focusSnap = viewMode === "detail" ? captureDetailFocus() : null;
    loadFrames({
      preferredFrameId: viewMode === "detail" ? currentFrameId : null,
      focusSnapshot: focusSnap,
      silent: true,
    });
  }

  updateViewVisibility();

  return {
    onActivate,
    onMonitorUpdate,
    refresh: onActivate,
    destroy() {
      destroyed = true;
      window.removeEventListener("keydown", handleKeyDown);
      window.removeEventListener("resize", handleResize);
    },
  };
}
