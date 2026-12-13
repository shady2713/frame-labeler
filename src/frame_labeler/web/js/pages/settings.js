import { apiFetch as defaultApiFetch } from "../api.js";
import { createDirPicker } from "../components/dir_picker.js";
import {
  confirmDialog as defaultConfirmDialog,
  showToast as defaultShowToast,
} from "../components/toast.js";

const SETTINGS_STYLE_ID = "fl-settings-page-styles";

const BLANK_PRESETS = {
  loose: {
    solid_std_max: 4.0,
    solid_range_max: 12.0,
    solid_block_std_max: 5.0,
    black_mean_max: 10.0,
    black_std_max: 8.0,
    white_mean_min: 250.0,
    white_std_max: 8.0,
  },
  standard: {
    solid_std_max: 6.0,
    solid_range_max: 18.0,
    solid_block_std_max: 8.0,
    black_mean_max: 15.0,
    black_std_max: 12.0,
    white_mean_min: 245.0,
    white_std_max: 12.0,
  },
  strict: {
    solid_std_max: 9.0,
    solid_range_max: 24.0,
    solid_block_std_max: 11.0,
    black_mean_max: 22.0,
    black_std_max: 16.0,
    white_mean_min: 238.0,
    white_std_max: 16.0,
  },
};

const DEDUP_PRESETS = {
  loose: 4,
  standard: 6,
  strict: 10,
};

const PARSERS_BY_MODE = {
  DETECTION: ["wevisone_token", "json_bbox"],
  CLASSIFICATION: ["json_cls"],
};

const BLANK_THRESHOLD_EPS = 1e-9;

function deriveBlankPreset(values) {
  for (const [presetName, presetVals] of Object.entries(BLANK_PRESETS)) {
    const matches = Object.entries(presetVals).every(([key, expected]) => {
      const actual = values[key];
      return Number.isFinite(actual) && Math.abs(actual - expected) <= BLANK_THRESHOLD_EPS;
    });
    if (matches) {
      return presetName;
    }
  }
  return "custom";
}

function deriveDedupPreset(maxHamming) {
  if (!Number.isFinite(maxHamming) || !Number.isInteger(maxHamming)) {
    return "custom";
  }
  for (const [presetName, expected] of Object.entries(DEDUP_PRESETS)) {
    if (maxHamming === expected) {
      return presetName;
    }
  }
  return "custom";
}

function parseRequiredNumber(
  input,
  label,
  { integer = false, min, exclusiveMin, max, unit = "", zeroDisables = false } = {}
) {
  const unitSuffix = unit ? ` ${unit}` : "";
  const rangeHint =
    exclusiveMin !== undefined && max !== undefined
      ? `（允许范围 > ${exclusiveMin} 且 <= ${max}${unitSuffix}）`
      : min !== undefined && max !== undefined
        ? `（允许范围 ${min}–${max}${unitSuffix}）`
        : exclusiveMin !== undefined
          ? `（允许 > ${exclusiveMin}${unitSuffix}）`
          : min !== undefined
            ? `（允许 >= ${min}${unitSuffix}）`
            : "";
  const raw = String(input.value ?? "").trim();
  if (raw === "") {
    const zeroHint = zeroDisables ? "，如需关闭请显式输入 0" : "";
    return {
      ok: false,
      message: `${label} 不能为空${rangeHint}${zeroHint}。`,
    };
  }
  const parsed = Number(raw);
  if (!Number.isFinite(parsed)) {
    return { ok: false, message: `${label} 必须是有效数值${rangeHint}。` };
  }
  if (integer && !Number.isInteger(parsed)) {
    return { ok: false, message: `${label} 必须是整数${rangeHint}。` };
  }
  if (exclusiveMin !== undefined && parsed <= exclusiveMin) {
    return { ok: false, message: `${label} 必须大于 ${exclusiveMin}${unitSuffix}${rangeHint}。` };
  }
  if (min !== undefined && parsed < min) {
    return { ok: false, message: `${label} 不能小于 ${min}${unitSuffix}${rangeHint}。` };
  }
  if (max !== undefined && parsed > max) {
    return { ok: false, message: `${label} 不能大于 ${max}${unitSuffix}${rangeHint}。` };
  }
  return { ok: true, value: parsed };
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

function numbersEqual(a, b) {
  return (
    Number.isFinite(Number(a)) &&
    Number.isFinite(Number(b)) &&
    Math.abs(Number(a) - Number(b)) <= BLANK_THRESHOLD_EPS
  );
}

function ensureSettingsStyles() {
  if (document.getElementById(SETTINGS_STYLE_ID)) {
    return;
  }
  const style = document.createElement("style");
  style.id = SETTINGS_STYLE_ID;
  style.textContent = [
    ".fl-settings-stack { display: grid; gap: 16px; }",
    ".fl-settings-anchors { display: flex; flex-wrap: wrap; align-items: center; gap: 4px; padding-bottom: 8px; border-bottom: 1px solid var(--line, #e4e4e7); }",
    ".fl-settings-anchor-label { display: none; }",
    ".fl-settings-anchor-btn { height: 28px; padding: 0 10px; border-radius: var(--radius-sm, 5px); border: 1px solid transparent; background: transparent; color: var(--ink-secondary, #52525b); font-size: 13px; font-weight: 500; }",
    ".fl-settings-anchor-btn:hover:enabled { border-color: transparent; background: var(--surface-muted, #f0f0f2); color: var(--ink, #18181b); }",
    ".fl-settings-header { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px 14px; padding-bottom: 12px; margin-bottom: 14px; border-bottom: 1px solid var(--line-light, #f0f0f2); }",
    ".fl-settings-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }",
    ".fl-service-summary { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 0; margin: 0; border: 1px solid var(--line, #e4e4e7); border-radius: var(--radius-md, 6px); overflow: hidden; background: var(--paper, #ffffff); }",
    ".fl-service-item { display: block; min-width: 0; padding: 12px 16px; border-right: 1px solid var(--line-light, #f0f0f2); border-bottom: 1px solid var(--line-light, #f0f0f2); background: var(--paper, #ffffff); }",
    ".fl-service-item-body { display: grid; gap: 4px; min-width: 0; }",
    ".fl-service-item dt { font-size: 12px; font-weight: 500; color: var(--muted, #71717a); }",
    ".fl-service-item dd { margin: 0; font-size: 14px; font-weight: 600; color: var(--ink, #18181b); overflow-wrap: anywhere; font-variant-numeric: tabular-nums; display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }",
    ".fl-form-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(215px, 1fr)); gap: 14px 16px; margin-top: 10px; }",
    ".fl-field { display: grid; gap: 6px; align-content: start; scroll-margin-bottom: 92px; }",
    ".fl-field label { font-size: 13px; color: var(--ink-secondary, #4e5969); font-weight: 500; }",
    ".fl-field input, .fl-field select, .fl-field-error { scroll-margin-bottom: 92px; }",
    ".fl-field input[type='text'], .fl-field input[type='url'], .fl-field input[type='password'], .fl-field input[type='number'], .fl-field select {",
    "  width: 100%; height: 32px; padding: 0 11px; border: 1px solid var(--line, #e5e6eb); border-radius: var(--radius-sm, 6px); background: var(--paper, #fff); color: var(--ink, #1d2129); font: inherit; font-size: 13px;",
    "}",
    ".fl-field input[aria-invalid='true'], .fl-field select[aria-invalid='true'] { border-color: var(--danger, #f53f3f); background: var(--danger-bg, #ffece8); }",
    ".fl-fieldset { border: 1px solid var(--line, #e5e6eb); border-radius: var(--radius-md, 8px); padding: 14px 16px; margin-top: 14px; background: var(--surface-subtle, #f7f8fa); }",
    ".fl-fieldset legend { padding: 0 6px; font-weight: 600; font-size: 13px; color: var(--ink, #1d2129); }",
    ".fl-threshold-subgroup { display: grid; gap: 8px; padding-top: 10px; border-top: 1px solid var(--line, #e5e6eb); }",
    ".fl-threshold-subgroup:first-child { padding-top: 0; border-top: none; }",
    ".fl-threshold-subgroup-title { font-size: 13px; font-weight: 600; color: var(--ink, #1d2129); }",
    ".fl-params-save-bar { position: sticky; bottom: 12px; z-index: 5; display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; margin-top: 16px; padding: 10px 16px; border: 1px solid var(--line, #e4e4e7); border-radius: var(--radius-md, 6px); background: rgba(255, 255, 255, 0.96); backdrop-filter: blur(8px); box-shadow: var(--shadow-md); transition: border-color 140ms ease; }",
    ".fl-params-save-bar[data-dirty='true'] { border-color: var(--ink, #18181b); background: var(--paper, #ffffff); }",
    ".fl-root-list { list-style: none; margin: 10px 0; padding: 0; display: grid; gap: 8px; }",
    ".fl-root-item { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 8px 12px; border: 1px solid var(--line, #e5e6eb); border-radius: var(--radius-sm, 6px); background: var(--surface-subtle, #f7f8fa); }",
    ".fl-root-item > button { white-space: nowrap; flex-shrink: 0; }",
    ".fl-root-path { flex: 1; min-width: 0; overflow-wrap: anywhere; font-family: var(--font-mono, ui-monospace, SFMono-Regular, Menlo, monospace); font-size: 12.5px; color: var(--ink-secondary, #4e5969); }",
    ".fl-root-add { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }",
    ".fl-root-add input { flex: 1; min-width: 240px; height: 32px; padding: 0 11px; border: 1px solid var(--line, #e5e6eb); border-radius: var(--radius-sm, 6px); background: var(--paper, #fff); font: inherit; font-size: 13px; }",
    ".fl-table-wrap { overflow-x: auto; border: 1px solid var(--line, #e5e6eb); border-radius: var(--radius-md, 8px); margin-top: 10px; }",
    ".fl-table-wrap .data-table { margin-top: 0; }",
    ".fl-table-wrap .data-table th { white-space: nowrap; }",
    ".fl-table-wrap .fl-root-path { min-width: 14rem; word-break: normal; overflow-wrap: break-word; }",
    ".fl-ep-badges { display: flex; flex-wrap: wrap; gap: 5px; margin-top: 4px; }",
    ".fl-badge { display: inline-flex; align-items: center; height: 20px; padding: 0 7px; border: 1px solid var(--line, #e4e4e7); border-radius: var(--radius-xs, 3px); font-size: 11.5px; font-weight: 500; background: var(--surface-subtle, #f5f5f6); color: var(--ink-secondary, #52525b); }",
    ".fl-badge[data-tone='ok'] { background: var(--ok-bg, #f0fdf4); border-color: var(--ok-border, #bbf7d0); color: var(--ok-ink, #15803d); }",
    ".fl-badge[data-tone='warn'] { background: var(--warn-bg, #fffbeb); border-color: var(--warn-border, #fde68a); color: var(--warn-ink, #b45309); }",
    ".fl-badge[data-tone='muted'] { background: var(--surface-subtle, #f5f5f6); border-color: var(--line, #e4e4e7); color: var(--muted, #71717a); }",
    ".fl-badge[data-tone='danger'] { background: var(--danger-bg, #fef2f2); border-color: var(--danger-border, #fecaca); color: var(--danger-ink, #b91c1c); }",
    ".fl-ep-ops { display: flex; flex-wrap: wrap; align-items: center; gap: 4px; }",
    ".fl-ep-more { position: relative; display: inline-block; }",
    ".fl-ep-more > summary { list-style: none; cursor: pointer; height: 26px; display: inline-flex; align-items: center; padding: 0 8px; border: 1px solid transparent; border-radius: var(--radius-sm, 6px); background: transparent; color: var(--ink-secondary, #4e5969); font-size: 13px; font-weight: 500; user-select: none; transition: background-color 140ms ease, color 140ms ease; }",
    ".fl-ep-more > summary::-webkit-details-marker { display: none; }",
    ".fl-ep-more > summary:hover { background: var(--surface-hover, #f2f3f5); color: var(--ink, #1d2129); }",
    ".fl-ep-more-menu { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 6px; padding: 6px; border: 1px solid var(--line, #e5e6eb); border-radius: var(--radius-sm, 6px); background: var(--paper, #fff); box-shadow: var(--shadow-md); }",
    ".fl-probe-result { margin-top: 4px; font-size: 12px; overflow-wrap: anywhere; color: var(--muted, #86909c); font-variant-numeric: tabular-nums; }",
    ".fl-probe-result[data-ok='true'] { color: var(--ok-ink, #009a29); font-weight: 500; }",
    ".fl-probe-result[data-ok='false'] { color: var(--danger, #f53f3f); font-weight: 500; }",
    ".fl-ep-dialog { width: min(560px, calc(100% - 32px)); }",
    ".fl-ep-form-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 14px 16px; margin: 16px 0; }",
    ".fl-ep-full { grid-column: 1 / -1; }",
    ".fl-picker-wrap { margin-top: 14px; }",
  ].join("\n");
  document.head.appendChild(style);
}

function makeBadge(text, tone = "default") {
  const span = document.createElement("span");
  span.className = "fl-badge";
  if (tone !== "default") {
    span.dataset.tone = tone;
  }
  span.textContent = text;
  return span;
}

function makeField(labelText, inputEl, hintText = "", errorMap = null) {
  const wrap = document.createElement("div");
  wrap.className = "fl-field";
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
    hint.style.fontSize = "0.76rem";
    hint.textContent = hintText;
    if (inputEl.id) {
      hint.id = `${inputEl.id}-hint`;
      inputEl.dataset.hintId = hint.id;
      inputEl.setAttribute("aria-describedby", hint.id);
    }
    wrap.appendChild(hint);
  }
  if (errorMap && inputEl.id) {
    const errEl = document.createElement("span");
    errEl.id = `${inputEl.id}-error`;
    errEl.className = "fl-field-error";
    errEl.setAttribute("role", "alert");
    errEl.hidden = true;
    wrap.appendChild(errEl);
    errorMap.set(inputEl.id, errEl);
  }
  return wrap;
}

function makeNumberInput(id, { step = "any", min, max, required = true } = {}) {
  const input = document.createElement("input");
  input.id = id;
  input.type = "number";
  input.step = String(step);
  input.required = Boolean(required);
  if (min !== undefined) {
    input.min = String(min);
  }
  if (max !== undefined) {
    input.max = String(max);
  }
  return input;
}

function makeSelect(id, options) {
  const select = document.createElement("select");
  select.id = id;
  for (const item of options) {
    const opt = document.createElement("option");
    opt.value = item.value;
    opt.textContent = item.label;
    select.appendChild(opt);
  }
  return select;
}

export function mount(container, ctx = {}) {
  ensureSettingsStyles();
  const apiFetch = ctx.apiFetch ?? defaultApiFetch;
  const showToast = ctx.showToast ?? ctx.toast?.showToast ?? defaultShowToast;
  const confirmDialog = ctx.confirmDialog ?? ctx.toast?.confirmDialog ?? defaultConfirmDialog;
  const diskFormat = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 2 });

  let unmounted = false;
  let pollingPaused = false;
  let statusTimer = null;
  let statusPollSeq = 0;
  let lastPid = null;
  let serviceRunning = false;
  let shutdownPending = false;
  let shutdownAccepted = false;
  let shutdownRetryable = false;
  let shutdownUncertain = false;
  let consecutiveNetworkErrors = 0;
  let includeArchived = false;
  let endpoints = [];
  let endpointsSeq = 0;
  let settingsSeq = 0;
  let settingsLoaded = false;
  let savingRoots = false;
  let savingParams = false;
  let rootsEditGen = 0;
  let paramsEditGen = 0;
  let pendingEndpointFocus = null;
  const testingEndpointIds = new Set();
  const mutatingEndpointIds = new Set();
  let activeEndpointDialog = null;
  const probeResults = new Map();
  let currentSettings = null;
  let draftRoots = [];
  let rootsDirty = false;

  function closeActiveEndpointDialog() {
    const dlg = activeEndpointDialog;
    activeEndpointDialog = null;
    if (dlg) {
      if (typeof dlg.close === "function" && dlg.open) {
        dlg.close();
      }
      dlg.remove();
    }
  }

  container.replaceChildren();
  const root = document.createElement("div");
  root.className = "fl-settings-stack";
  container.appendChild(root);

  const anchorBar = document.createElement("nav");
  anchorBar.className = "fl-settings-anchors";
  anchorBar.setAttribute("aria-label", "设置分区快速跳转");
  const anchorLabel = document.createElement("span");
  anchorLabel.className = "fl-settings-anchor-label";
  anchorLabel.textContent = "快速跳转：";
  anchorBar.appendChild(anchorLabel);
  root.appendChild(anchorBar);

  function addSectionAnchor(label, targetEl) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "fl-settings-anchor-btn";
    btn.textContent = label;
    btn.addEventListener("click", () => {
      if (typeof targetEl.scrollIntoView === "function") {
        targetEl.scrollIntoView({ behavior: "smooth", block: "start" });
      }
    });
    anchorBar.appendChild(btn);
  }

  // ---------------------------------------------------------------------------
  // Section 1: Compact Service Summary & Graceful Shutdown
  // ---------------------------------------------------------------------------
  const servicePanel = document.createElement("section");
  servicePanel.className = "panel";

  const serviceHeader = document.createElement("div");
  serviceHeader.className = "fl-settings-header";
  const serviceHeading = document.createElement("h2");
  serviceHeading.textContent = "本地服务概要与停服控制";
  serviceHeader.appendChild(serviceHeading);

  const serviceCtrlGroup = document.createElement("div");
  serviceCtrlGroup.className = "fl-settings-actions";
  const shutdownMsg = document.createElement("span");
  shutdownMsg.className = "muted-note";
  shutdownMsg.style.fontSize = "0.84rem";
  shutdownMsg.setAttribute("role", "status");
  const shutdownBtn = document.createElement("button");
  shutdownBtn.type = "button";
  shutdownBtn.className = "danger";
  shutdownBtn.textContent = "停止服务";
  shutdownBtn.disabled = true;
  serviceCtrlGroup.appendChild(shutdownMsg);
  serviceCtrlGroup.appendChild(shutdownBtn);
  serviceHeader.appendChild(serviceCtrlGroup);
  servicePanel.appendChild(serviceHeader);

  const serviceNotice = document.createElement("p");
  serviceNotice.className = "notice";
  serviceNotice.style.marginBottom = "0.65rem";
  serviceNotice.hidden = true;
  servicePanel.appendChild(serviceNotice);

  const serviceDetails = document.createElement("dl");
  serviceDetails.className = "fl-service-summary";
  const serviceStatePill = makeBadge("检测中...", "muted");
  const statusValues = {};
  for (const [key, title] of [
    ["binding", "监听地址 / 进程"],
    ["disk", "磁盘可用 / 告警阈值"],
    ["activeTask", "活跃任务"],
    ["dataDir", "数据目录"],
  ]) {
    const item = document.createElement("div");
    item.className = "fl-service-item";
    const body = document.createElement("div");
    body.className = "fl-service-item-body";
    const dt = document.createElement("dt");
    dt.textContent = title;
    const dd = document.createElement("dd");
    if (key === "binding") {
      dd.style.display = "flex";
      dd.style.flexWrap = "wrap";
      dd.style.alignItems = "center";
      dd.style.gap = "6px";
      const addrSpan = document.createElement("span");
      addrSpan.textContent = "—";
      statusValues[key] = addrSpan;
      dd.appendChild(addrSpan);
      dd.appendChild(serviceStatePill);
    } else {
      dd.textContent = "—";
      statusValues[key] = dd;
    }
    body.appendChild(dt);
    body.appendChild(dd);
    item.appendChild(body);
    serviceDetails.appendChild(item);
  }
  servicePanel.appendChild(serviceDetails);
  root.appendChild(servicePanel);
  addSectionAnchor("服务概要", servicePanel);

  function clearStatusTimer() {
    if (statusTimer !== null) {
      window.clearTimeout(statusTimer);
      statusTimer = null;
    }
  }

  function renderServiceStatus(status) {
    consecutiveNetworkErrors = 0;
    if (lastPid !== null && status.pid !== lastPid && status.status === "running") {
      shutdownAccepted = false;
      shutdownUncertain = false;
      shutdownMsg.textContent = "";
    }
    if (status.pid !== undefined && status.pid !== null) {
      lastPid = status.pid;
    }

    const host = status.host.includes(":") ? `[${status.host}]` : status.host;
    statusValues.binding.textContent = `${host}:${status.port}`;
    const minGb = status.min_free_disk_gb !== undefined ? ` / 阈值 ${diskFormat.format(status.min_free_disk_gb)} GB` : "";
    statusValues.disk.textContent = `${diskFormat.format(status.disk_free_gb)} GB${minGb}`;
    statusValues.dataDir.textContent = status.data_dir;
    statusValues.activeTask.textContent = status.active_task?.name
      ? `运行中：${status.active_task.name}`
      : "无活跃任务";

    shutdownRetryable = Boolean(status.shutdown_retryable) && !shutdownAccepted;
    if (shutdownUncertain) {
      if (status.status === "shutting_down" && !status.shutdown_retryable) {
        shutdownAccepted = true;
        shutdownUncertain = false;
      } else if (status.status === "running") {
        shutdownUncertain = false;
        shutdownMsg.textContent = "服务仍在运行中，上次停服请求未生效。";
      } else if (status.shutdown_retryable) {
        shutdownUncertain = false;
      }
    }

    if (shutdownAccepted) {
      serviceRunning = false;
      serviceStatePill.textContent = "正在停止";
      serviceStatePill.dataset.tone = "warn";
      shutdownBtn.textContent = "停止服务";
      if (!shutdownMsg.textContent) {
        shutdownMsg.textContent = "服务正在暂停任务并安全退出...";
      }
    } else if (shutdownRetryable) {
      serviceRunning = false;
      serviceStatePill.textContent = "待重试停服";
      serviceStatePill.dataset.tone = "warn";
      shutdownBtn.textContent = "重试停止服务";
      if (!shutdownMsg.textContent) {
        shutdownMsg.textContent = "上次停服检查点未完成，可点击重试停止服务。";
      }
    } else if (status.status === "shutting_down") {
      serviceRunning = false;
      serviceStatePill.textContent = "正在停止";
      serviceStatePill.dataset.tone = "warn";
      shutdownBtn.textContent = "停止服务";
      if (!shutdownMsg.textContent) {
        shutdownMsg.textContent = "服务正在暂停任务并安全退出...";
      }
    } else {
      serviceRunning = true;
      serviceStatePill.textContent = `PID ${status.pid}`;
      serviceStatePill.dataset.tone = "ok";
      shutdownBtn.textContent = "停止服务";
    }
    shutdownBtn.disabled =
      (!serviceRunning && !shutdownRetryable) ||
      shutdownPending ||
      shutdownAccepted ||
      shutdownUncertain;

    const warnings = [];
    if (status.disk_warning === "ENOSPC") {
      warnings.push("磁盘已满，请立即清理数据目录所在磁盘空间。");
    } else if (status.disk_warning === "LOW_DISK_SPACE") {
      warnings.push(`磁盘可用空间低于阈值 ${diskFormat.format(status.min_free_disk_gb)} GB。`);
    }
    if (status.restart_paused_tasks?.length) {
      warnings.push(`服务重启后已暂停 ${status.restart_paused_tasks.length} 个任务。`);
    }
    if (status.missing_frames) {
      warnings.push(`${status.missing_frames} 张保留帧缺失物理文件。`);
    }
    serviceNotice.textContent = warnings.join(" ");
    serviceNotice.hidden = warnings.length === 0;
  }

  async function pollSystemStatus() {
    if (unmounted || pollingPaused) {
      return;
    }
    const seq = ++statusPollSeq;
    clearStatusTimer();
    try {
      const status = await apiFetch("/api/system/status");
      if (!unmounted && seq === statusPollSeq) {
        renderServiceStatus(status);
      }
    } catch (error) {
      if (!unmounted && seq === statusPollSeq) {
        const isNetworkError = !error || error.status === undefined || error.status === null;
        if (!isNetworkError) {
          consecutiveNetworkErrors = 0;
          serviceStatePill.textContent = `状态异常 (HTTP ${error.status})`;
          serviceStatePill.dataset.tone = "warn";
          shutdownMsg.textContent =
            error.message || `服务状态探测返回 HTTP ${error.status}，服务仍在响应。`;
          if (
            error.status === 503 ||
            error.status === 507 ||
            error.detail?.shutdown_retryable === true
          ) {
            shutdownRetryable = true;
            shutdownBtn.textContent = "重试停止服务";
          }
          shutdownBtn.disabled =
            (!serviceRunning && !shutdownRetryable) ||
            shutdownPending ||
            shutdownAccepted ||
            shutdownUncertain;
        } else {
          consecutiveNetworkErrors += 1;
          if (consecutiveNetworkErrors < 2) {
            serviceStatePill.textContent = shutdownAccepted ? "正在停止（确认中）" : "连接抖动";
            serviceStatePill.dataset.tone = "warn";
            shutdownMsg.textContent = shutdownAccepted
              ? "服务正在退出，等待下一次探测确认已停止..."
              : shutdownUncertain
                ? "连接暂时中断（停服结果未知），正在重新探测确认..."
                : "与本地服务连接暂时中断，正在重试确认...";
          } else {
            serviceRunning = false;
            if (shutdownAccepted) {
              serviceStatePill.textContent = "服务已停止";
              serviceStatePill.dataset.tone = "danger";
              shutdownMsg.textContent = "服务已停止退出。";
            } else if (shutdownUncertain) {
              serviceStatePill.textContent = "连接中断（停服结果未知）";
              serviceStatePill.dataset.tone = "danger";
              shutdownMsg.textContent = "与本地服务连接中断（停服结果未知），请核查本地进程状态。";
            } else {
              serviceStatePill.textContent = "连接中断";
              serviceStatePill.dataset.tone = "danger";
              shutdownMsg.textContent = "与本地服务连接中断。";
            }
            shutdownBtn.disabled = true;
          }
        }
      }
    }
    if (!unmounted && !pollingPaused && seq === statusPollSeq) {
      statusTimer = window.setTimeout(pollSystemStatus, 4000);
    }
  }

  function pausePolling() {
    pollingPaused = true;
    statusPollSeq += 1;
    clearStatusTimer();
    closeActiveEndpointDialog();
  }

  function resumePolling() {
    if (unmounted) {
      return;
    }
    const wasPaused = pollingPaused;
    pollingPaused = false;
    if (wasPaused || statusTimer === null) {
      pollSystemStatus();
    }
  }

  shutdownBtn.addEventListener("click", async () => {
    const confirmed = await confirmDialog(
      "确认停止 frame-labeler 服务？",
      "点击“保持运行”可取消且不影响当前服务。确认停止后，系统会先暂停活跃任务、回收在途租约并完成数据库检查点，随后退出本地服务。",
      "确认停止服务",
      { danger: true, cancelLabel: "保持运行" }
    );
    if (!confirmed || unmounted) {
      if (!unmounted) {
        shutdownBtn?.focus?.();
      }
      return;
    }
    shutdownPending = true;
    shutdownUncertain = false;
    shutdownBtn.disabled = true;
    shutdownMsg.textContent = "正在提交优雅停服请求...";
    let shouldPollImmediately = false;
    try {
      await apiFetch("/api/system/shutdown", { method: "POST" });
      if (unmounted) {
        return;
      }
      shutdownAccepted = true;
      shutdownRetryable = false;
      shutdownUncertain = false;
      consecutiveNetworkErrors = 0;
      shutdownMsg.textContent = "停服请求已受理，服务正在安全退出...";
      serviceStatePill.textContent = "正在停止";
      serviceStatePill.dataset.tone = "warn";
    } catch (error) {
      if (unmounted) {
        return;
      }
      const isRetryable = Boolean(
        error &&
          (error.status === 503 ||
            error.status === 507 ||
            error.detail?.shutdown_retryable === true)
      );
      const isNetworkError = !error || error.status === undefined || error.status === null;
      if (isRetryable) {
        shutdownRetryable = true;
        shutdownAccepted = false;
        shutdownUncertain = false;
        serviceStatePill.textContent = "待重试停服";
        serviceStatePill.dataset.tone = "warn";
        shutdownBtn.textContent = "重试停止服务";
        shutdownMsg.textContent = `停服未完成（可重试）：${error.message}`;
        showToast(error.message || "停服检查点未完成，请重试停止服务", "error");
      } else if (isNetworkError) {
        shutdownUncertain = true;
        shutdownAccepted = false;
        serviceStatePill.textContent = "停服状态待确认";
        serviceStatePill.dataset.tone = "warn";
        shutdownMsg.textContent = "停服请求连接中断，停服结果未知，正在重新探测服务状态...";
        showToast(error?.message || "停服请求连接中断，正在确认服务状态", "warning");
        shouldPollImmediately = true;
      } else {
        shutdownMsg.textContent = `停服失败：${error.message}`;
        showToast(error.message, "error");
      }
    } finally {
      shutdownPending = false;
      if (!unmounted) {
        shutdownBtn.disabled =
          (!serviceRunning && !shutdownRetryable) || shutdownAccepted || shutdownUncertain;
      }
    }
    if (shouldPollImmediately && !unmounted && !pollingPaused) {
      pollSystemStatus();
    }
  });

  // ---------------------------------------------------------------------------
  // Section 2: Model Endpoint Pool CRUD + Archive + Delete + Connectivity Test
  // ---------------------------------------------------------------------------
  const endpointPanel = document.createElement("section");
  endpointPanel.className = "panel";

  const epHeader = document.createElement("div");
  epHeader.className = "fl-settings-header";
  const epTitle = document.createElement("h2");
  epTitle.textContent = "模型节点池（OpenAI 兼容接口）";
  epHeader.appendChild(epTitle);

  const epHeaderActions = document.createElement("div");
  epHeaderActions.className = "fl-settings-actions";

  const showArchivedLabel = document.createElement("label");
  showArchivedLabel.className = "checkbox-label";
  const showArchivedInput = document.createElement("input");
  showArchivedInput.type = "checkbox";
  const showArchivedSpan = document.createElement("span");
  showArchivedSpan.textContent = "显示已归档节点";
  showArchivedLabel.appendChild(showArchivedInput);
  showArchivedLabel.appendChild(showArchivedSpan);
  epHeaderActions.appendChild(showArchivedLabel);

  const epRefreshBtn = document.createElement("button");
  epRefreshBtn.type = "button";
  epRefreshBtn.textContent = "刷新节点";
  epHeaderActions.appendChild(epRefreshBtn);

  const epAddBtn = document.createElement("button");
  epAddBtn.type = "button";
  epAddBtn.className = "btn-primary";
  epAddBtn.textContent = "新增节点";
  epHeaderActions.appendChild(epAddBtn);

  epHeader.appendChild(epHeaderActions);
  endpointPanel.appendChild(epHeader);

  const epNote = document.createElement("p");
  epNote.className = "muted-note";
  epNote.textContent =
    "API Key 仅保存在本机 0600 权限的 secrets.json 并与规范化 base_url 及 config_version 强绑定；不在前端明文回显。";
  endpointPanel.appendChild(epNote);

  const epTableWrap = document.createElement("div");
  epTableWrap.className = "fl-table-wrap";
  const epTable = document.createElement("table");
  epTable.className = "data-table";
  const epThead = document.createElement("thead");
  const epHeadRow = document.createElement("tr");
  for (const col of ["节点名称 / 版本", "接口地址 / 密钥", "模型与解析模式", "运行参数", "操作与连通性"]) {
    const th = document.createElement("th");
    th.textContent = col;
    epHeadRow.appendChild(th);
  }
  epThead.appendChild(epHeadRow);
  epTable.appendChild(epThead);
  const epTbody = document.createElement("tbody");
  epTable.appendChild(epTbody);
  epTableWrap.appendChild(epTable);
  endpointPanel.appendChild(epTableWrap);
  root.appendChild(endpointPanel);
  addSectionAnchor("模型节点池", endpointPanel);

  function tagEndpointControl(el, epId, action) {
    el.dataset.epId = String(epId);
    el.dataset.epAction = String(action);
    el.setAttribute("data-ep-id", String(epId));
    el.setAttribute("data-ep-action", String(action));
  }

  function restoreEndpointFocus(focusSpec) {
    if (!focusSpec || unmounted) {
      return;
    }
    const candidates = [
      ...epTbody.querySelectorAll("button"),
      ...epTbody.querySelectorAll("summary"),
    ];
    const getEpId = (el) => el.dataset?.epId ?? el.getAttribute?.("data-ep-id") ?? "";
    const getAction = (el) => el.dataset?.epAction ?? el.getAttribute?.("data-ep-action") ?? "";
    const preferredAction =
      focusSpec.action === "archive" || focusSpec.action === "delete" ? "more" : focusSpec.action;

    const findMatch = (epId, action) =>
      candidates.find(
        (el) =>
          getEpId(el) === String(epId) &&
          getAction(el) === String(action) &&
          !el.disabled
      );

    let target = null;
    if (focusSpec.epId) {
      if (preferredAction) {
        target = findMatch(focusSpec.epId, preferredAction);
      }
      if (!target) {
        target =
          findMatch(focusSpec.epId, "test") ||
          findMatch(focusSpec.epId, "edit") ||
          findMatch(focusSpec.epId, "more");
      }
    }
    if (!target && endpoints.length > 0) {
      const safeIdx = Math.max(
        0,
        Math.min(Number(focusSpec.rowIdx ?? 0), endpoints.length - 1)
      );
      const fallbackEp = endpoints[safeIdx];
      if (fallbackEp) {
        target =
          findMatch(fallbackEp.endpoint_id, "test") ||
          findMatch(fallbackEp.endpoint_id, "edit") ||
          findMatch(fallbackEp.endpoint_id, "more");
      }
    }
    if (!target) {
      target = epAddBtn;
    }
    target?.focus?.();
  }

  function renderEndpointsTable(options = {}) {
    let focusSpec = options.restoreFocus || pendingEndpointFocus || null;
    if (!focusSpec) {
      const active = document.activeElement;
      if (isElementInside(epTbody, active)) {
        const activeEpId = active.dataset?.epId ?? active.getAttribute?.("data-ep-id") ?? "";
        const activeAction =
          active.dataset?.epAction ?? active.getAttribute?.("data-ep-action") ?? "";
        const activeIdx = endpoints.findIndex((item) => String(item.endpoint_id) === activeEpId);
        if (activeEpId || activeAction) {
          focusSpec = {
            epId: activeEpId,
            action: activeAction,
            rowIdx: activeIdx >= 0 ? activeIdx : 0,
          };
        }
      }
    }
    pendingEndpointFocus = null;

    epTbody.replaceChildren();
    if (!endpoints.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 5;
      td.className = "muted-note";
      td.textContent = "尚未配置模型节点，请点击“新增节点”添加 OpenAI 兼容推理服务。";
      tr.appendChild(td);
      epTbody.appendChild(tr);
      if (focusSpec) {
        epAddBtn?.focus?.();
      }
      return;
    }

    endpoints.forEach((ep, rowIdx) => {
      const tr = document.createElement("tr");

      // Col 1: Name + version + status
      const colName = document.createElement("td");
      const nameStrong = document.createElement("strong");
      nameStrong.textContent = ep.name;
      colName.appendChild(nameStrong);
      const badges = document.createElement("div");
      badges.className = "fl-ep-badges";
      badges.appendChild(makeBadge(`v${ep.config_version}`));
      if (ep.archived) {
        badges.appendChild(makeBadge("已归档退役", "muted"));
      } else if (ep.enabled) {
        badges.appendChild(makeBadge("已启用", "ok"));
      } else {
        badges.appendChild(makeBadge("已停用", "warn"));
      }
      colName.appendChild(badges);
      tr.appendChild(colName);

      // Col 2: base_url + key binding status
      const colUrl = document.createElement("td");
      const urlText = document.createElement("div");
      urlText.className = "fl-root-path";
      urlText.textContent = ep.base_url;
      colUrl.appendChild(urlText);
      const keyRow = document.createElement("div");
      keyRow.className = "fl-ep-badges";
      keyRow.appendChild(
        makeBadge(ep.has_api_key ? "已绑定 API Key" : "未配置密钥", ep.has_api_key ? "ok" : "muted")
      );
      colUrl.appendChild(keyRow);
      tr.appendChild(colUrl);

      // Col 3: model + mode + parser_profile
      const colModel = document.createElement("td");
      const modelDiv = document.createElement("div");
      modelDiv.textContent = ep.model;
      colModel.appendChild(modelDiv);
      const modeBadges = document.createElement("div");
      modeBadges.className = "fl-ep-badges";
      modeBadges.appendChild(makeBadge(ep.mode));
      modeBadges.appendChild(makeBadge(ep.parser_profile, "muted"));
      colModel.appendChild(modeBadges);
      tr.appendChild(colModel);

      // Col 4: concurrency / timeout / max_image_edge
      const colParams = document.createElement("td");
      colParams.textContent =
        `并发 ${ep.max_concurrency} / 超时 ${ep.timeout_sec}s / 缩放 ${ep.max_image_edge === 0 ? "原尺寸" : `${ep.max_image_edge}px`}`;
      tr.appendChild(colParams);

      // Col 5: Direct Actions (Test + Edit) + Collapsible More (Archive + Delete) + Single-Place Probe Feedback
      const colOps = document.createElement("td");
      const opsRow = document.createElement("div");
      opsRow.className = "fl-ep-ops";

      const isTesting = testingEndpointIds.has(ep.endpoint_id);
      const isMutating = mutatingEndpointIds.has(ep.endpoint_id);

      const testBtn = document.createElement("button");
      testBtn.type = "button";
      testBtn.textContent = isTesting ? "测试中..." : "测试连通";
      testBtn.setAttribute("aria-label", `测试节点 ${ep.name} 连通性`);
      tagEndpointControl(testBtn, ep.endpoint_id, "test");
      testBtn.disabled = isTesting || isMutating;
      testBtn.addEventListener("click", async () => {
        if (testingEndpointIds.has(ep.endpoint_id) || mutatingEndpointIds.has(ep.endpoint_id)) {
          return;
        }
        const probedVersion = ep.config_version;
        const focusAfterTest = { epId: ep.endpoint_id, action: "test", rowIdx };
        testingEndpointIds.add(ep.endpoint_id);
        renderEndpointsTable();
        try {
          const result = await apiFetch(`/api/endpoints/${encodeURIComponent(ep.endpoint_id)}/test`, {
            method: "POST",
          });
          if (unmounted) {
            return;
          }
          probeResults.set(ep.endpoint_id, { ...result, _configVersion: probedVersion });
          if (!result.ok) {
            showToast(result.message, "error");
          }
        } catch (error) {
          if (unmounted) {
            return;
          }
          probeResults.set(ep.endpoint_id, {
            ok: false,
            error_code: error.code || "ERROR",
            http_status: error.status ?? null,
            message: error.message,
            _configVersion: probedVersion,
          });
          showToast(error.message, "error");
        } finally {
          testingEndpointIds.delete(ep.endpoint_id);
          if (!unmounted) {
            const active = document.activeElement;
            const lostFocus =
              !active || active === document.body || active.tagName === "BODY" || isElementInside(epTbody, active);
            renderEndpointsTable(lostFocus ? { restoreFocus: focusAfterTest } : {});
          }
        }
      });
      opsRow.appendChild(testBtn);

      const editBtn = document.createElement("button");
      editBtn.type = "button";
      editBtn.textContent = "编辑";
      editBtn.setAttribute("aria-label", `编辑节点 ${ep.name}`);
      tagEndpointControl(editBtn, ep.endpoint_id, "edit");
      editBtn.disabled = isMutating;
      editBtn.addEventListener("click", () => openEndpointDialog(ep, rowIdx));
      opsRow.appendChild(editBtn);

      const moreDetails = document.createElement("details");
      moreDetails.className = "fl-ep-more";
      const moreSummary = document.createElement("summary");
      moreSummary.textContent = "更多";
      moreSummary.setAttribute("aria-label", `节点 ${ep.name} 的更多操作`);
      tagEndpointControl(moreSummary, ep.endpoint_id, "more");
      moreDetails.appendChild(moreSummary);
      moreDetails.addEventListener("keydown", (event) => {
        if (event.key === "Escape" && moreDetails.open) {
          event.preventDefault();
          moreDetails.open = false;
          moreSummary?.focus?.();
        }
      });

      const moreMenu = document.createElement("div");
      moreMenu.className = "fl-ep-more-menu";

      const archiveBtn = document.createElement("button");
      archiveBtn.type = "button";
      archiveBtn.textContent = ep.archived ? "已归档" : "归档退役";
      archiveBtn.setAttribute("aria-label", `归档退役节点 ${ep.name}`);
      tagEndpointControl(archiveBtn, ep.endpoint_id, "archive");
      archiveBtn.disabled = Boolean(ep.archived) || isMutating;
      archiveBtn.addEventListener("click", async () => {
        moreDetails.open = false;
        if (mutatingEndpointIds.has(ep.endpoint_id)) {
          return;
        }
        const ok = await confirmDialog(
          `归档退役节点“${ep.name}”？`,
          "归档后该节点将停用且不再参与新任务，但历史任务与检测框溯源完整保留。",
          "确认归档"
        );
        if (!ok || unmounted || mutatingEndpointIds.has(ep.endpoint_id)) {
          if (!unmounted && !ok) {
            moreSummary?.focus?.();
          }
          return;
        }
        const focusAfterMut = { epId: ep.endpoint_id, action: "more", rowIdx };
        mutatingEndpointIds.add(ep.endpoint_id);
        renderEndpointsTable();
        try {
          await apiFetch(`/api/endpoints/${encodeURIComponent(ep.endpoint_id)}/archive`, {
            method: "POST",
          });
          if (unmounted) {
            return;
          }
          showToast(`节点“${ep.name}”已归档退役`, "success");
          pendingEndpointFocus = focusAfterMut;
          await loadEndpoints();
        } catch (error) {
          if (!unmounted) {
            showToast(error.message, "error");
          }
        } finally {
          mutatingEndpointIds.delete(ep.endpoint_id);
          if (!unmounted) {
            renderEndpointsTable({ restoreFocus: focusAfterMut });
          }
        }
      });
      moreMenu.appendChild(archiveBtn);

      const deleteBtn = document.createElement("button");
      deleteBtn.type = "button";
      deleteBtn.className = "danger";
      deleteBtn.textContent = "删除";
      deleteBtn.setAttribute("aria-label", `删除节点 ${ep.name}`);
      tagEndpointControl(deleteBtn, ep.endpoint_id, "delete");
      deleteBtn.disabled = isMutating;
      deleteBtn.addEventListener("click", async () => {
        moreDetails.open = false;
        if (mutatingEndpointIds.has(ep.endpoint_id)) {
          return;
        }
        const ok = await confirmDialog(
          `物理删除节点“${ep.name}”？`,
          "仅未被任何历史任务、批次或检测框引用的节点可物理删除；若已被引用，请改用“归档退役”。",
          "确认删除",
          { danger: true }
        );
        if (!ok || unmounted || mutatingEndpointIds.has(ep.endpoint_id)) {
          if (!unmounted && !ok) {
            moreSummary?.focus?.();
          }
          return;
        }
        const focusAfterMut = { epId: ep.endpoint_id, action: "more", rowIdx };
        mutatingEndpointIds.add(ep.endpoint_id);
        renderEndpointsTable();
        try {
          await apiFetch(`/api/endpoints/${encodeURIComponent(ep.endpoint_id)}`, {
            method: "DELETE",
          });
          if (unmounted) {
            return;
          }
          probeResults.delete(ep.endpoint_id);
          showToast(`节点“${ep.name}”已删除`, "success");
          pendingEndpointFocus = focusAfterMut;
          await loadEndpoints();
        } catch (error) {
          if (!unmounted) {
            showToast(error.message, error.status === 409 ? "warning" : "error");
          }
        } finally {
          mutatingEndpointIds.delete(ep.endpoint_id);
          if (!unmounted) {
            renderEndpointsTable({ restoreFocus: focusAfterMut });
          }
        }
      });
      moreMenu.appendChild(deleteBtn);
      moreDetails.appendChild(moreMenu);
      opsRow.appendChild(moreDetails);

      colOps.appendChild(opsRow);

      const rawProbe = probeResults.get(ep.endpoint_id);
      const probe =
        rawProbe &&
        (rawProbe._configVersion === undefined || rawProbe._configVersion === ep.config_version)
          ? rawProbe
          : null;
      const diag = document.createElement("div");
      diag.className = "fl-probe-result";
      if (isTesting) {
        diag.textContent = "正在测试连通...";
      } else if (probe) {
        diag.dataset.ok = String(Boolean(probe.ok));
        const suffix = [];
        if (probe.http_status !== null && probe.http_status !== undefined) {
          suffix.push(`HTTP ${probe.http_status}`);
        }
        if (probe.latency_ms !== undefined && probe.latency_ms !== null) {
          suffix.push(`${probe.latency_ms} ms`);
        }
        diag.textContent = suffix.length ? `${probe.message} (${suffix.join(" · ")})` : probe.message;
      } else {
        diag.textContent = "尚未测试";
      }
      colOps.appendChild(diag);

      tr.appendChild(colOps);
      epTbody.appendChild(tr);
    });

    if (focusSpec) {
      restoreEndpointFocus(focusSpec);
    }
  }

  async function loadEndpoints() {
    const seq = ++endpointsSeq;
    try {
      const qs = includeArchived ? "?include_archived=true" : "";
      const data = await apiFetch(`/api/endpoints${qs}`);
      if (!unmounted && seq === endpointsSeq) {
        endpoints = Array.isArray(data.items) ? data.items : [];
        renderEndpointsTable();
      }
    } catch (error) {
      if (!unmounted && seq === endpointsSeq) {
        showToast(error.message, "error");
      }
    }
  }

  function openEndpointDialog(existing = null, rowIdx = 0) {
    closeActiveEndpointDialog();
    const isEdit = Boolean(existing);
    const returnFocusSpec = isEdit
      ? { epId: existing.endpoint_id, action: "edit", rowIdx }
      : null;
    const dialog = document.createElement("dialog");
    dialog.className = "fl-ep-dialog";
    activeEndpointDialog = dialog;

    const title = document.createElement("h2");
    title.textContent = isEdit
      ? `编辑模型节点：${existing.name} (v${existing.config_version})`
      : "新增 OpenAI 模型节点";
    dialog.appendChild(title);

    const urlWarn = document.createElement("p");
    urlWarn.className = "notice";
    urlWarn.hidden = true;
    urlWarn.textContent =
      "检测到 base_url 已修改：保存时会先清空已绑定的旧 API Key 并递增 config_version。若新地址需要鉴权，请在下栏重新填写 API Key。";
    dialog.appendChild(urlWarn);

    const form = document.createElement("form");
    form.noValidate = true;
    const grid = document.createElement("div");
    grid.className = "fl-ep-form-grid";

    const nameInput = document.createElement("input");
    nameInput.type = "text";
    nameInput.required = true;
    nameInput.value = existing?.name ?? "";
    nameInput.placeholder = "如 5090D2-WeVisOne-01";
    grid.appendChild(makeField("节点名称", nameInput));

    const modelInput = document.createElement("input");
    modelInput.type = "text";
    modelInput.required = true;
    modelInput.value = existing?.model ?? "";
    modelInput.placeholder = "如 tencent/WeVisOne-VL-4B";
    grid.appendChild(makeField("模型标识 (model)", modelInput));

    const baseUrlInput = document.createElement("input");
    baseUrlInput.type = "url";
    baseUrlInput.required = true;
    baseUrlInput.value = existing?.base_url ?? "";
    baseUrlInput.placeholder = "http://192.168.1.50:8000/v1";
    const urlField = makeField("OpenAI 根地址 (base_url)", baseUrlInput);
    urlField.classList.add("fl-ep-full");
    grid.appendChild(urlField);

    const modeSelect = makeSelect("fl-ep-mode", [
      { value: "DETECTION", label: "DETECTION（框检测，推荐）" },
      { value: "CLASSIFICATION", label: "CLASSIFICATION（纯图像分类）" },
    ]);
    modeSelect.value = existing?.mode ?? "DETECTION";
    grid.appendChild(makeField("解析模式 (mode)", modeSelect));

    const parserSelect = document.createElement("select");
    function syncParserOptions(preferred) {
      const allowed = PARSERS_BY_MODE[modeSelect.value] ?? ["json_bbox"];
      parserSelect.replaceChildren();
      for (const item of allowed) {
        const opt = document.createElement("option");
        opt.value = item;
        opt.textContent = item;
        parserSelect.appendChild(opt);
      }
      parserSelect.value = allowed.includes(preferred) ? preferred : allowed[0];
    }
    syncParserOptions(existing?.parser_profile);
    modeSelect.addEventListener("change", () => syncParserOptions(parserSelect.value));
    grid.appendChild(makeField("解析器配置 (parser_profile)", parserSelect));

    const concInput = makeNumberInput("fl-ep-conc", { step: 1, min: 1, max: 128 });
    concInput.value = String(existing?.max_concurrency ?? 4);
    grid.appendChild(makeField("最大并发数 (1-128)", concInput));

    const timeoutInput = makeNumberInput("fl-ep-timeout", { step: 1, min: 5, max: 600 });
    timeoutInput.value = String(existing?.timeout_sec ?? 60);
    grid.appendChild(makeField("单次超时秒数 (5-600)", timeoutInput));

    const edgeInput = makeNumberInput("fl-ep-edge", { step: 1, min: 0, max: 16384 });
    edgeInput.value = String(existing?.max_image_edge ?? 0);
    grid.appendChild(makeField("送图最大边长 (0=原尺寸)", edgeInput));

    const apiKeyInput = document.createElement("input");
    apiKeyInput.type = "password";
    apiKeyInput.autocomplete = "off";
    apiKeyInput.placeholder = isEdit
      ? existing.has_api_key
        ? "留空保持原绑定密钥（修改 base_url 时会清空旧密钥）"
        : "留空表示无密钥，或输入新 API Key"
      : "可选，仅本地 0600 存储";
    const keyField = makeField("API Key（不回显）", apiKeyInput);
    keyField.classList.add("fl-ep-full");
    grid.appendChild(keyField);

    const enabledLabel = document.createElement("label");
    enabledLabel.className = "checkbox-label";
    const enabledInput = document.createElement("input");
    enabledInput.type = "checkbox";
    enabledInput.checked = existing ? Boolean(existing.enabled) : true;
    enabledInput.disabled = Boolean(existing?.archived);
    const enabledText = document.createElement("span");
    enabledText.textContent = existing?.archived ? "已归档节点不可重新启用" : "启用该节点";
    enabledLabel.appendChild(enabledInput);
    enabledLabel.appendChild(enabledText);
    grid.appendChild(enabledLabel);

    let clearKeyInput = null;
    if (isEdit && existing.has_api_key) {
      const clearLabel = document.createElement("label");
      clearLabel.className = "checkbox-label";
      clearKeyInput = document.createElement("input");
      clearKeyInput.type = "checkbox";
      const clearText = document.createElement("span");
      clearText.textContent = "清除已绑定的 API Key";
      clearLabel.appendChild(clearKeyInput);
      clearLabel.appendChild(clearText);
      grid.appendChild(clearLabel);
    }

    if (isEdit) {
      const originalUrl = String(existing.base_url || "").trim().replace(/\/+$/, "");
      baseUrlInput.addEventListener("input", () => {
        const current = baseUrlInput.value.trim().replace(/\/+$/, "");
        urlWarn.hidden = current === originalUrl;
      });
    }

    form.appendChild(grid);

    const formErr = document.createElement("p");
    formErr.className = "notice";
    formErr.hidden = true;
    form.appendChild(formErr);

    const conflictReloadBtn = document.createElement("button");
    conflictReloadBtn.type = "button";
    conflictReloadBtn.textContent = "关闭并刷新节点列表";
    conflictReloadBtn.hidden = true;
    conflictReloadBtn.addEventListener("click", () => {
      if (typeof dialog.close === "function") {
        dialog.close();
      }
      loadEndpoints();
    });

    const actions = document.createElement("div");
    actions.className = "dialog-actions";
    const cancelBtn = document.createElement("button");
    cancelBtn.type = "button";
    cancelBtn.textContent = "取消";
    cancelBtn.addEventListener("click", () => dialog.close());
    const saveBtn = document.createElement("button");
    saveBtn.type = "submit";
    saveBtn.className = "btn-primary";
    saveBtn.textContent = isEdit ? "保存修改" : "创建节点";
    actions.appendChild(conflictReloadBtn);
    actions.appendChild(cancelBtn);
    actions.appendChild(saveBtn);
    form.appendChild(actions);

    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      formErr.hidden = true;
      conflictReloadBtn.hidden = true;

      if (!nameInput.value.trim()) {
        formErr.textContent = "节点名称不能为空。";
        formErr.hidden = false;
        nameInput?.focus?.();
        return;
      }
      if (!baseUrlInput.value.trim()) {
        formErr.textContent = "API Base URL 不能为空。";
        formErr.hidden = false;
        baseUrlInput?.focus?.();
        return;
      }
      if (!modelInput.value.trim()) {
        formErr.textContent = "模型标识 (model) 不能为空。";
        formErr.hidden = false;
        modelInput?.focus?.();
        return;
      }

      const concParsed = parseRequiredNumber(concInput, "最大并发数", {
        integer: true,
        min: 1,
        max: 128,
      });
      if (!concParsed.ok) {
        formErr.textContent = concParsed.message;
        formErr.hidden = false;
        concInput?.focus?.();
        return;
      }
      const timeoutParsed = parseRequiredNumber(timeoutInput, "单次超时秒数", {
        integer: true,
        min: 5,
        max: 600,
      });
      if (!timeoutParsed.ok) {
        formErr.textContent = timeoutParsed.message;
        formErr.hidden = false;
        timeoutInput?.focus?.();
        return;
      }
      const edgeParsed = parseRequiredNumber(edgeInput, "送图最大边长", {
        integer: true,
        min: 0,
        max: 16384,
        zeroDisables: true,
      });
      if (!edgeParsed.ok) {
        formErr.textContent = edgeParsed.message;
        formErr.hidden = false;
        edgeInput?.focus?.();
        return;
      }

      const nextName = nameInput.value.trim();
      const nextUrl = baseUrlInput.value.trim();
      const nextModel = modelInput.value.trim();
      const nextMode = modeSelect.value;
      const nextParser = parserSelect.value;
      const nextEnabled = Boolean(enabledInput.checked);
      const rawKey = apiKeyInput.value.trim();
      const clearKey = Boolean(clearKeyInput?.checked);

      let payload;
      if (isEdit) {
        payload = {};
        const prevName = String(existing.name ?? "");
        const prevUrlNorm = String(existing.base_url ?? "").trim().replace(/\/+$/, "");
        const nextUrlNorm = nextUrl.replace(/\/+$/, "");
        const prevModel = String(existing.model ?? "");
        const prevMode = String(existing.mode ?? "");
        const prevParser = String(existing.parser_profile ?? "");
        const prevConc = Number(existing.max_concurrency);
        const prevTimeout = Number(existing.timeout_sec);
        const prevEdge = Number(existing.max_image_edge);
        const prevEnabled = Boolean(existing.enabled);

        if (nextName !== prevName) payload.name = nextName;
        if (nextUrlNorm !== prevUrlNorm) payload.base_url = nextUrl;
        if (nextModel !== prevModel) payload.model = nextModel;
        if (nextMode !== prevMode) {
          payload.mode = nextMode;
          payload.parser_profile = nextParser;
        } else if (nextParser !== prevParser) {
          payload.parser_profile = nextParser;
        }
        if (concParsed.value !== prevConc) payload.max_concurrency = concParsed.value;
        if (timeoutParsed.value !== prevTimeout) payload.timeout_sec = timeoutParsed.value;
        if (edgeParsed.value !== prevEdge) payload.max_image_edge = edgeParsed.value;
        if (nextEnabled !== prevEnabled) payload.enabled = nextEnabled;
        if (rawKey) payload.api_key = rawKey;
        if (clearKey) payload.clear_api_key = true;

        if (Object.keys(payload).length === 0) {
          if (activeEndpointDialog === dialog && typeof dialog.close === "function") {
            dialog.close();
          }
          showToast("节点配置未发生变化", "info");
          return;
        }
        if (existing?.config_version !== undefined && existing?.config_version !== null) {
          payload.expected_config_version = Number(existing.config_version);
        }
        const expectedFields = {};
        if (Object.prototype.hasOwnProperty.call(payload, "name")) {
          expectedFields.name = prevName;
        }
        if (Object.prototype.hasOwnProperty.call(payload, "enabled")) {
          expectedFields.enabled = prevEnabled;
        }
        if (Object.keys(expectedFields).length > 0) {
          payload.expected_fields = expectedFields;
        }
      } else {
        payload = {
          name: nextName,
          base_url: nextUrl,
          model: nextModel,
          mode: nextMode,
          parser_profile: nextParser,
          max_concurrency: concParsed.value,
          timeout_sec: timeoutParsed.value,
          max_image_edge: edgeParsed.value,
          enabled: nextEnabled,
        };
        if (rawKey) {
          payload.api_key = rawKey;
        }
        if (clearKey) {
          payload.clear_api_key = true;
        }
      }

      saveBtn.disabled = true;

      try {
        if (isEdit) {
          await apiFetch(`/api/endpoints/${encodeURIComponent(existing.endpoint_id)}`, {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
          });
          if (unmounted) {
            return;
          }
          showToast(`节点“${nextName}”已更新`, "success");
          pendingEndpointFocus = returnFocusSpec;
        } else {
          await apiFetch("/api/endpoints", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
          });
          if (unmounted) {
            return;
          }
          showToast(`节点“${nextName}”已创建`, "success");
        }
        if (activeEndpointDialog === dialog && typeof dialog.close === "function") {
          dialog.close();
        }
        await loadEndpoints();
      } catch (error) {
        if (!unmounted) {
          if (error && error.status === 409) {
            const conflictMsg =
              error.message || "节点配置已被其他窗口并发修改，请刷新节点列表后核对再保存。";
            formErr.textContent = `并发冲突：${conflictMsg}`;
            formErr.hidden = false;
            conflictReloadBtn.hidden = false;
            showToast(formErr.textContent, "warning", { durationMs: 8000 });
          } else {
            formErr.textContent = error.message;
            formErr.hidden = false;
          }
        }
      } finally {
        saveBtn.disabled = false;
      }
    });

    dialog.appendChild(form);
    dialog.addEventListener("close", () => {
      if (activeEndpointDialog === dialog) {
        activeEndpointDialog = null;
      }
      dialog.remove();
      if (!unmounted && !pendingEndpointFocus) {
        if (returnFocusSpec) {
          restoreEndpointFocus(returnFocusSpec);
        } else {
          epAddBtn?.focus?.();
        }
      }
    });
    document.body.appendChild(dialog);
    if (typeof dialog.showModal === "function") {
      dialog.showModal();
    } else {
      dialog.setAttribute("open", "open");
    }
  }

  showArchivedInput.addEventListener("change", () => {
    includeArchived = showArchivedInput.checked;
    loadEndpoints();
  });
  epRefreshBtn.addEventListener("click", () => loadEndpoints());
  epAddBtn.addEventListener("click", () => openEndpointDialog(null));

  // ---------------------------------------------------------------------------
  // Shared Settings Load / Conflict Retry Banner
  // ---------------------------------------------------------------------------
  const settingsStatusBanner = document.createElement("div");
  settingsStatusBanner.className = "notice fl-banner-row";
  settingsStatusBanner.setAttribute("role", "alert");
  settingsStatusBanner.hidden = true;
  const settingsStatusText = document.createElement("span");
  const settingsReloadBtn = document.createElement("button");
  settingsReloadBtn.type = "button";
  settingsReloadBtn.textContent = "重新加载设置";
  settingsReloadBtn.addEventListener("click", () => {
    loadSettings({ preserveDirty: false });
  });
  settingsStatusBanner.appendChild(settingsStatusText);
  settingsStatusBanner.appendChild(settingsReloadBtn);
  root.appendChild(settingsStatusBanner);

  function showSettingsStatusBanner(message, { tone = "danger", buttonLabel = "重新加载设置" } = {}) {
    settingsStatusText.textContent = message;
    settingsReloadBtn.textContent = buttonLabel;
    if (tone === "danger") {
      settingsStatusBanner.dataset.tone = "danger";
    } else if (tone === "info") {
      settingsStatusBanner.dataset.tone = "info";
    } else {
      delete settingsStatusBanner.dataset.tone;
    }
    settingsStatusBanner.hidden = false;
  }

  function hideSettingsStatusBanner() {
    settingsStatusBanner.hidden = true;
    settingsStatusText.textContent = "";
  }

  // ---------------------------------------------------------------------------
  // Section 3: Allowed Video Roots Whitelist & Directory Tree Preview
  // ---------------------------------------------------------------------------
  const rootsPanel = document.createElement("section");
  rootsPanel.className = "panel";

  const rootsHeader = document.createElement("div");
  rootsHeader.className = "fl-settings-header";
  const rootsTitle = document.createElement("h2");
  rootsTitle.textContent = "允许视频根目录白名单";
  rootsHeader.appendChild(rootsTitle);
  const saveRootsBtn = document.createElement("button");
  saveRootsBtn.type = "button";
  saveRootsBtn.className = "btn-primary";
  saveRootsBtn.textContent = "保存白名单";
  rootsHeader.appendChild(saveRootsBtn);
  rootsPanel.appendChild(rootsHeader);

  const rootsNote = document.createElement("p");
  rootsNote.className = "muted-note";
  rootsNote.textContent =
    "白名单为空时拒绝一切本地目录读取；所有浏览路径与符号链接解析后必须位于白名单目录内。";
  rootsPanel.appendChild(rootsNote);

  const rootsListEl = document.createElement("ul");
  rootsListEl.className = "fl-root-list";
  rootsPanel.appendChild(rootsListEl);

  const rootAddRow = document.createElement("div");
  rootAddRow.className = "fl-root-add";
  const newRootInput = document.createElement("input");
  newRootInput.type = "text";
  newRootInput.placeholder = "输入服务器绝对目录路径，例如 /data/drone-videos";
  const addRootBtn = document.createElement("button");
  addRootBtn.type = "button";
  addRootBtn.textContent = "添加到列表";
  rootAddRow.appendChild(newRootInput);
  rootAddRow.appendChild(addRootBtn);
  rootsPanel.appendChild(rootAddRow);

  const pickerWrap = document.createElement("div");
  pickerWrap.className = "fl-picker-wrap";
  const pickerHeading = document.createElement("h3");
  pickerHeading.textContent = "目录树浏览验证（仅展示白名单内的子目录与支持视频）";
  pickerHeading.style.marginBottom = "0.5rem";
  pickerWrap.appendChild(pickerHeading);
  const dirPicker = createDirPicker({ apiFetch });
  pickerWrap.appendChild(dirPicker.element);
  rootsPanel.appendChild(pickerWrap);
  root.appendChild(rootsPanel);
  addSectionAnchor("视频目录白名单", rootsPanel);

  function renderRootsList() {
    rootsListEl.replaceChildren();
    if (!settingsLoaded) {
      const li = document.createElement("li");
      li.className = "muted-note";
      li.textContent = "正在读取视频根目录白名单，加载完成前暂不可修改或保存。";
      rootsListEl.appendChild(li);
      return;
    }
    if (!draftRoots.length) {
      const li = document.createElement("li");
      li.className = "muted-note";
      li.textContent = "当前未配置任何允许的视频根目录（白名单为空，全部目录访问将被拒绝）。";
      rootsListEl.appendChild(li);
      return;
    }

    for (const rootPath of draftRoots) {
      const li = document.createElement("li");
      li.className = "fl-root-item";
      const code = document.createElement("span");
      code.className = "fl-root-path";
      code.textContent = rootPath;
      li.appendChild(code);

      const removeBtn = document.createElement("button");
      removeBtn.type = "button";
      removeBtn.className = "danger";
      removeBtn.textContent = "移除";
      removeBtn.disabled = !settingsLoaded || savingRoots;
      removeBtn.addEventListener("click", () => {
        if (!settingsLoaded) {
          return;
        }
        draftRoots = draftRoots.filter((item) => item !== rootPath);
        rootsEditGen += 1;
        rootsDirty = true;
        renderRootsList();
      });
      li.appendChild(removeBtn);
      rootsListEl.appendChild(li);
    }
  }

  addRootBtn.addEventListener("click", () => {
    if (!settingsLoaded) {
      return;
    }
    const val = newRootInput.value.trim();
    if (!val) {
      return;
    }
    if (!val.startsWith("/")) {
      showToast("目录白名单必须使用绝对路径（以 / 开头）", "warning");
      return;
    }
    if (val.split("/").includes("..")) {
      showToast("目录路径禁止包含 '..'", "warning");
      return;
    }
    if (!draftRoots.includes(val)) {
      draftRoots = [...draftRoots, val];
      rootsEditGen += 1;
      rootsDirty = true;
      renderRootsList();
    }
    newRootInput.value = "";
  });

  saveRootsBtn.addEventListener("click", async () => {
    if (!settingsLoaded || savingRoots) {
      return;
    }
    savingRoots = true;
    syncSettingsActionButtons();
    const submittedGen = rootsEditGen;
    const submittedRoots = [...draftRoots];
    const expectedRoots = [...(currentSettings?.allowed_video_roots ?? [])];
    const seq = ++settingsSeq;
    try {
      const updated = await apiFetch("/api/settings", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          allowed_video_roots: submittedRoots,
          expected_values: { allowed_video_roots: expectedRoots },
        }),
      });
      if (unmounted) {
        return;
      }
      if (seq === settingsSeq) {
        currentSettings = updated;
        settingsLoaded = true;
        hideSettingsStatusBanner();
        if (rootsEditGen === submittedGen) {
          draftRoots = [...(updated.allowed_video_roots ?? [])];
          rootsDirty = false;
          renderRootsList();
        } else {
          rootsDirty =
            JSON.stringify(draftRoots) !== JSON.stringify(updated.allowed_video_roots ?? []);
        }
      }
      await dirPicker.reload();
      if (!unmounted) {
        showToast("视频根目录白名单已保存", "success");
      }
    } catch (error) {
      if (!unmounted) {
        if (error && error.status === 409) {
          const msg =
            error.message || "视频根目录白名单已被其他页面修改，请重新加载最新配置后核对再保存。";
          showSettingsStatusBanner(`保存冲突：${msg}`, {
            tone: "warn",
            buttonLabel: "重新加载最新设置",
          });
          showToast(`保存冲突：${msg}`, "warning", { durationMs: 8000 });
        } else {
          showToast(error.message, "error");
        }
      }
    } finally {
      savingRoots = false;
      if (!unmounted) {
        syncSettingsActionButtons();
      }
    }
  });

  // ---------------------------------------------------------------------------
  // Section 4: Disk Threshold & Global Default Parameters
  // ---------------------------------------------------------------------------
  const paramsPanel = document.createElement("section");
  paramsPanel.className = "panel";
  addSectionAnchor("全局默认参数", paramsPanel);

  const paramsForm = document.createElement("form");
  paramsForm.noValidate = true;
  const fieldErrorMap = new Map();
  let paramsDirty = false;

  const paramsHeader = document.createElement("div");
  paramsHeader.className = "fl-settings-header";
  const paramsTitle = document.createElement("h2");
  paramsTitle.textContent = "磁盘阈值与全局默认参数";
  paramsHeader.appendChild(paramsTitle);
  const saveParamsBtn = document.createElement("button");
  saveParamsBtn.type = "submit";
  saveParamsBtn.className = "btn-primary";
  saveParamsBtn.textContent = "保存默认参数";
  paramsHeader.appendChild(saveParamsBtn);
  paramsForm.appendChild(paramsHeader);

  const basicGrid = document.createElement("div");
  basicGrid.className = "fl-form-grid";
  const minDiskInput = makeNumberInput("fl-min-disk", { step: "0.5", min: 0, max: 100000 });
  const intervalInput = makeNumberInput("fl-interval", { step: "0.5", min: 1, max: 3600 });
  basicGrid.appendChild(
    makeField("磁盘告警阈值 (GB)", minDiskInput, "范围 0–100000 GB（设 0 关闭告警）", fieldErrorMap)
  );
  basicGrid.appendChild(
    makeField("默认抽帧间隔 (秒)", intervalInput, "范围 1–3600 秒", fieldErrorMap)
  );
  paramsForm.appendChild(basicGrid);

  // Blank filter fieldset (Preset always visible; 7 fine-grained thresholds folded under standard presets)
  const blankFs = document.createElement("fieldset");
  blankFs.className = "fl-fieldset";
  const blankLegend = document.createElement("legend");
  blankLegend.textContent = "黑帧与纯色坏帧硬过滤";
  blankFs.appendChild(blankLegend);

  const blankTopRow = document.createElement("div");
  blankTopRow.className = "fl-form-grid";
  blankTopRow.style.marginTop = "0.25rem";
  blankTopRow.style.alignItems = "end";

  const blankEnabledWrap = document.createElement("div");
  blankEnabledWrap.className = "fl-field";
  const blankEnabledLabel = document.createElement("label");
  blankEnabledLabel.className = "checkbox-label";
  const blankEnabledInput = document.createElement("input");
  blankEnabledInput.type = "checkbox";
  const blankEnabledSpan = document.createElement("span");
  blankEnabledSpan.textContent = "启用黑帧/纯色坏帧过滤";
  blankEnabledLabel.appendChild(blankEnabledInput);
  blankEnabledLabel.appendChild(blankEnabledSpan);
  blankEnabledWrap.appendChild(blankEnabledLabel);

  const blankPresetSelect = makeSelect("fl-blank-preset", [
    { value: "loose", label: "宽松 (loose)" },
    { value: "standard", label: "标准 (standard)" },
    { value: "strict", label: "严格 (strict)" },
    { value: "custom", label: "自定义 (custom)" },
  ]);
  blankTopRow.appendChild(makeField("过滤强度预设", blankPresetSelect));
  blankTopRow.appendChild(blankEnabledWrap);
  blankFs.appendChild(blankTopRow);

  const solidStdInput = makeNumberInput("fl-solid-std", { step: "0.5", min: 0, max: 255 });
  const solidRangeInput = makeNumberInput("fl-solid-range", { step: "0.5", min: 0, max: 255 });
  const solidBlockInput = makeNumberInput("fl-solid-block", { step: "0.5", min: 0, max: 255 });
  const blackMeanInput = makeNumberInput("fl-black-mean", { step: "0.5", min: 0, max: 255 });
  const blackStdInput = makeNumberInput("fl-black-std", { step: "0.5", min: 0, max: 255 });
  const whiteMeanInput = makeNumberInput("fl-white-mean", { step: "0.5", min: 0, max: 255 });
  const whiteStdInput = makeNumberInput("fl-white-std", { step: "0.5", min: 0, max: 255 });

  const blankThresholdInputs = [
    ["solid_std_max", solidStdInput],
    ["solid_range_max", solidRangeInput],
    ["solid_block_std_max", solidBlockInput],
    ["black_mean_max", blackMeanInput],
    ["black_std_max", blackStdInput],
    ["white_mean_min", whiteMeanInput],
    ["white_std_max", whiteStdInput],
  ];
  const blankThresholdIdSet = new Set(blankThresholdInputs.map(([, el]) => el.id));

  const blankThresholdsDisclosure = document.createElement("details");
  blankThresholdsDisclosure.className = "fl-disclosure";
  blankThresholdsDisclosure.style.marginTop = "0.65rem";
  const blankThresholdsSummary = document.createElement("summary");
  const blankSummaryTitle = document.createElement("span");
  blankSummaryTitle.textContent = "高级坏帧阈值（纯色 / 暗黑 / 过曝 7 项）";
  const blankSummaryMeta = document.createElement("span");
  blankSummaryMeta.className = "muted-note";
  blankSummaryMeta.style.fontSize = "0.79rem";
  blankThresholdsSummary.appendChild(blankSummaryTitle);
  blankThresholdsSummary.appendChild(blankSummaryMeta);
  blankThresholdsDisclosure.appendChild(blankThresholdsSummary);

  const blankThresholdsBody = document.createElement("div");
  blankThresholdsBody.className = "fl-disclosure-body";

  const solidSubgroup = document.createElement("div");
  solidSubgroup.className = "fl-threshold-subgroup";
  const solidSubTitle = document.createElement("div");
  solidSubTitle.className = "fl-threshold-subgroup-title";
  solidSubTitle.textContent = "纯色与低对比度判定";
  const solidGrid = document.createElement("div");
  solidGrid.className = "fl-form-grid";
  solidGrid.style.marginTop = "0";
  solidGrid.appendChild(makeField("纯色标准差上限", solidStdInput, "范围 0–255", fieldErrorMap));
  solidGrid.appendChild(
    makeField("亮度动态范围上限 (p99-p01)", solidRangeInput, "范围 0–255", fieldErrorMap)
  );
  solidGrid.appendChild(makeField("分块最大标准差上限", solidBlockInput, "范围 0–255", fieldErrorMap));
  solidSubgroup.appendChild(solidSubTitle);
  solidSubgroup.appendChild(solidGrid);

  const darkSubgroup = document.createElement("div");
  darkSubgroup.className = "fl-threshold-subgroup";
  const darkSubTitle = document.createElement("div");
  darkSubTitle.className = "fl-threshold-subgroup-title";
  darkSubTitle.textContent = "暗黑帧判定";
  const darkGrid = document.createElement("div");
  darkGrid.className = "fl-form-grid";
  darkGrid.style.marginTop = "0";
  darkGrid.appendChild(makeField("暗黑均值上限", blackMeanInput, "范围 0–255", fieldErrorMap));
  darkGrid.appendChild(makeField("暗黑标准差上限", blackStdInput, "范围 0–255", fieldErrorMap));
  darkSubgroup.appendChild(darkSubTitle);
  darkSubgroup.appendChild(darkGrid);

  const overexpSubgroup = document.createElement("div");
  overexpSubgroup.className = "fl-threshold-subgroup";
  const overexpSubTitle = document.createElement("div");
  overexpSubTitle.className = "fl-threshold-subgroup-title";
  overexpSubTitle.textContent = "过曝白帧判定";
  const overexpGrid = document.createElement("div");
  overexpGrid.className = "fl-form-grid";
  overexpGrid.style.marginTop = "0";
  overexpGrid.appendChild(makeField("过曝均值下限", whiteMeanInput, "范围 0–255", fieldErrorMap));
  overexpGrid.appendChild(makeField("过曝标准差上限", whiteStdInput, "范围 0–255", fieldErrorMap));
  overexpSubgroup.appendChild(overexpSubTitle);
  overexpSubgroup.appendChild(overexpGrid);

  blankThresholdsBody.appendChild(solidSubgroup);
  blankThresholdsBody.appendChild(darkSubgroup);
  blankThresholdsBody.appendChild(overexpSubgroup);
  blankThresholdsDisclosure.appendChild(blankThresholdsBody);
  blankFs.appendChild(blankThresholdsDisclosure);
  paramsForm.appendChild(blankFs);

  function updateBlankThresholdsSummary() {
    blankSummaryMeta.textContent =
      `纯色 std<=${solidStdInput.value || "—"} · 暗黑 mean<=${blackMeanInput.value || "—"} · 过曝 mean>=${whiteMeanInput.value || "—"}`;
  }

  function syncBlankPresetFromInputs() {
    const values = {};
    for (const [key, input] of blankThresholdInputs) {
      const raw = String(input.value ?? "").trim();
      if (raw === "") {
        blankPresetSelect.value = "custom";
        updateBlankThresholdsSummary();
        return "custom";
      }
      const num = Number(raw);
      if (!Number.isFinite(num)) {
        blankPresetSelect.value = "custom";
        updateBlankThresholdsSummary();
        return "custom";
      }
      values[key] = num;
    }
    const derived = deriveBlankPreset(values);
    blankPresetSelect.value = derived;
    updateBlankThresholdsSummary();
    return derived;
  }

  blankPresetSelect.addEventListener("change", () => {
    paramsEditGen += 1;
    const preset = BLANK_PRESETS[blankPresetSelect.value];
    if (!preset) {
      if (blankPresetSelect.value === "custom") {
        blankThresholdsDisclosure.open = true;
      }
      markParamsDirty(computeParamsDirty());
      return;
    }
    solidStdInput.value = String(preset.solid_std_max);
    solidRangeInput.value = String(preset.solid_range_max);
    solidBlockInput.value = String(preset.solid_block_std_max);
    blackMeanInput.value = String(preset.black_mean_max);
    blackStdInput.value = String(preset.black_std_max);
    whiteMeanInput.value = String(preset.white_mean_min);
    whiteStdInput.value = String(preset.white_std_max);
    for (const [, inp] of blankThresholdInputs) {
      clearFieldError(inp);
    }
    updateBlankThresholdsSummary();
    markParamsDirty(computeParamsDirty());
  });

  for (const [, input] of blankThresholdInputs) {
    input.addEventListener("input", () => {
      paramsEditGen += 1;
      syncBlankPresetFromInputs();
      markParamsDirty(computeParamsDirty());
    });
    input.addEventListener("change", () => {
      paramsEditGen += 1;
      syncBlankPresetFromInputs();
      markParamsDirty(computeParamsDirty());
    });
  }

  // Dedup fieldset
  const dedupFs = document.createElement("fieldset");
  dedupFs.className = "fl-fieldset";
  const dedupLegend = document.createElement("legend");
  dedupLegend.textContent = "64 位感知哈希（dHash）画面去重";
  dedupFs.appendChild(dedupLegend);

  const dedupEnabledLabel = document.createElement("label");
  dedupEnabledLabel.className = "checkbox-label";
  const dedupEnabledInput = document.createElement("input");
  dedupEnabledInput.type = "checkbox";
  const dedupEnabledSpan = document.createElement("span");
  dedupEnabledSpan.textContent = "启用画面去重";
  dedupEnabledLabel.appendChild(dedupEnabledInput);
  dedupEnabledLabel.appendChild(dedupEnabledSpan);
  dedupFs.appendChild(dedupEnabledLabel);

  const dedupGrid = document.createElement("div");
  dedupGrid.className = "fl-form-grid";
  const dedupScopeSelect = makeSelect("fl-dedup-scope", [
    { value: "TASK", label: "仅当前任务内 (TASK，默认)" },
    { value: "GLOBAL", label: "全局历史保留帧库 (GLOBAL)" },
  ]);
  const dedupPresetSelect = makeSelect("fl-dedup-preset", [
    { value: "loose", label: "宽松 (max_hamming=4)" },
    { value: "standard", label: "标准 (max_hamming=6)" },
    { value: "strict", label: "严格 (max_hamming=10)" },
    { value: "custom", label: "自定义 (custom)" },
  ]);
  const dedupHammingInput = makeNumberInput("fl-dedup-hamming", { step: 1, min: 0, max: 64 });

  function syncDedupPresetFromInput() {
    const raw = String(dedupHammingInput.value ?? "").trim();
    if (raw === "") {
      dedupPresetSelect.value = "custom";
      return "custom";
    }
    const derived = deriveDedupPreset(Number(raw));
    dedupPresetSelect.value = derived;
    return derived;
  }

  dedupPresetSelect.addEventListener("change", () => {
    paramsEditGen += 1;
    const mapped = DEDUP_PRESETS[dedupPresetSelect.value];
    if (mapped !== undefined) {
      dedupHammingInput.value = String(mapped);
      clearFieldError(dedupHammingInput);
    }
    markParamsDirty(computeParamsDirty());
  });
  dedupHammingInput.addEventListener("input", () => {
    paramsEditGen += 1;
    syncDedupPresetFromInput();
    markParamsDirty(computeParamsDirty());
  });
  dedupHammingInput.addEventListener("change", () => {
    paramsEditGen += 1;
    syncDedupPresetFromInput();
    markParamsDirty(computeParamsDirty());
  });
  dedupGrid.appendChild(makeField("去重范围", dedupScopeSelect));
  dedupGrid.appendChild(makeField("去重强度预设", dedupPresetSelect));
  dedupGrid.appendChild(
    makeField(
      "最大汉明距离",
      dedupHammingInput,
      "整数，范围 0–64；0 表示仅去除完全相同画面；关闭去重请取消勾选上方开关",
      fieldErrorMap
    )
  );
  dedupFs.appendChild(dedupGrid);
  paramsForm.appendChild(dedupFs);

  // Inference defaults fieldset
  const infFs = document.createElement("fieldset");
  infFs.className = "fl-fieldset";
  const infLegend = document.createElement("legend");
  infLegend.textContent = "推理分批、切片与防幻觉护栏默认参数";
  infFs.appendChild(infLegend);

  const infGrid = document.createElement("div");
  infGrid.className = "fl-form-grid";
  const batchSizeInput = makeNumberInput("fl-inf-batch", { step: 1, min: 1, max: 200 });
  const tileModeSelect = makeSelect("fl-inf-tile", [
    { value: "FULL", label: "FULL（整图 1 视图）" },
    { value: "GRID_2X2", label: "GRID_2X2（2x2 切片 4 视图）" },
    { value: "GRID_3X3", label: "GRID_3X3（3x3 切片 9 视图）" },
  ]);
  const tileOverlapInput = makeNumberInput("fl-inf-overlap", { step: "0.01", min: 0, max: 0.4 });
  const nmsIouInput = makeNumberInput("fl-inf-nms", { step: "0.01", min: 0.01, max: 1 });
  const minBoxPxInput = makeNumberInput("fl-inf-minbox", { step: 1, min: 0, max: 4096 });
  const maxBoxCovInput = makeNumberInput("fl-inf-maxcov", { step: "0.01", min: 0.01, max: 1 });
  const fullTileCovInput = makeNumberInput("fl-inf-tilecov", { step: "0.01", min: 0, max: 1 });
  const maxRetriesInput = makeNumberInput("fl-inf-retries", { step: 1, min: 0, max: 10 });
  const cooldownInput = makeNumberInput("fl-inf-cooldown", { step: 1, min: 1, max: 3600 });

  infGrid.appendChild(makeField("每批目标数 (batch_size)", batchSizeInput, "整数，范围 1–200", fieldErrorMap));
  infGrid.appendChild(makeField("默认切片模式 (tile_mode)", tileModeSelect));
  infGrid.appendChild(makeField("切片重叠率", tileOverlapInput, "范围 0–0.4", fieldErrorMap));
  infGrid.appendChild(makeField("跨块 NMS IoU 阈值", nmsIouInput, "范围 > 0 且 <= 1（支持精细小数如 0.005）", fieldErrorMap));
  infGrid.appendChild(makeField("最小框边长 (px)", minBoxPxInput, "整数，范围 0–4096 px（设 0 关闭）", fieldErrorMap));
  infGrid.appendChild(makeField("整图伪框覆盖阈值", maxBoxCovInput, "范围 > 0 且 <= 1（支持精细小数如 0.005）", fieldErrorMap));
  infGrid.appendChild(
    makeField(
      "满切片伪框阈值 (full_tile_coverage)",
      fullTileCovInput,
      "范围 0–1（默认 0.95，设 0 关闭）",
      fieldErrorMap
    )
  );
  infGrid.appendChild(makeField("单批最大重试次数", maxRetriesInput, "整数，范围 0–10 次", fieldErrorMap));
  infGrid.appendChild(makeField("节点异常冷却秒数", cooldownInput, "整数，范围 1–3600 秒", fieldErrorMap));
  infFs.appendChild(infGrid);
  paramsForm.appendChild(infFs);

  // Sticky bottom save bar so saving is always within reach when editing lower fields
  const stickySaveBar = document.createElement("div");
  stickySaveBar.className = "fl-params-save-bar";
  stickySaveBar.dataset.dirty = "false";
  const stickySaveNote = document.createElement("span");
  stickySaveNote.className = "muted-note";
  stickySaveNote.style.fontSize = "0.84rem";
  stickySaveNote.textContent = "参数变更后点击右侧按钮保存生效。";
  const saveParamsBottomBtn = document.createElement("button");
  saveParamsBottomBtn.type = "submit";
  saveParamsBottomBtn.className = "btn-primary";
  saveParamsBottomBtn.textContent = "保存默认参数";
  stickySaveBar.appendChild(stickySaveNote);
  stickySaveBar.appendChild(saveParamsBottomBtn);
  paramsForm.appendChild(stickySaveBar);

  paramsPanel.appendChild(paramsForm);
  root.appendChild(paramsPanel);

  function syncSettingsActionButtons() {
    const canMutate = settingsLoaded && !unmounted;
    addRootBtn.disabled = !canMutate || savingRoots;
    newRootInput.disabled = !canMutate || savingRoots;
    saveRootsBtn.disabled = !canMutate || savingRoots;
    saveParamsBtn.disabled = !canMutate || savingParams;
    saveParamsBottomBtn.disabled = !canMutate || savingParams;
  }

  function setFieldError(inputEl, message) {
    const errEl = fieldErrorMap.get(inputEl.id);
    if (!errEl) {
      return;
    }
    errEl.textContent = message;
    errEl.hidden = false;
    inputEl.setAttribute("aria-invalid", "true");
    const ids = [];
    if (inputEl.dataset?.hintId) {
      ids.push(inputEl.dataset.hintId);
    }
    ids.push(errEl.id);
    inputEl.setAttribute("aria-describedby", ids.join(" "));
  }

  function clearFieldError(inputEl) {
    const errEl = fieldErrorMap.get(inputEl.id);
    if (errEl) {
      errEl.textContent = "";
      errEl.hidden = true;
    }
    inputEl.removeAttribute("aria-invalid");
    if (inputEl.dataset?.hintId) {
      inputEl.setAttribute("aria-describedby", inputEl.dataset.hintId);
    } else {
      inputEl.removeAttribute("aria-describedby");
    }
  }

  function clearAllFieldErrors() {
    for (const [, input] of requiredNumericSpecs) {
      clearFieldError(input);
    }
  }

  function markParamsDirty(dirty) {
    paramsDirty = Boolean(dirty);
    stickySaveBar.dataset.dirty = String(paramsDirty);
    stickySaveNote.textContent = paramsDirty
      ? "检测到未保存的参数修改，可在此直接保存。"
      : "参数已与服务端同步。";
  }

  function fillSettingsForm(
    settings,
    { preserveRootsDraft = false, preserveParamsDraft = false } = {}
  ) {
    currentSettings = settings;
    if (!preserveRootsDraft) {
      draftRoots = [...(settings.allowed_video_roots ?? [])];
      rootsDirty = false;
      renderRootsList();
    }
    if (preserveParamsDraft) {
      return;
    }

    minDiskInput.value = String(settings.min_free_disk_gb ?? 10.0);
    intervalInput.value = String(settings.default_frame_interval_sec ?? 2.0);

    const bf = settings.blank_filter ?? {};
    blankEnabledInput.checked = Boolean(bf.enabled ?? true);
    solidStdInput.value = String(bf.solid_std_max ?? 6.0);
    solidRangeInput.value = String(bf.solid_range_max ?? 18.0);
    solidBlockInput.value = String(bf.solid_block_std_max ?? 8.0);
    blackMeanInput.value = String(bf.black_mean_max ?? 15.0);
    blackStdInput.value = String(bf.black_std_max ?? 12.0);
    whiteMeanInput.value = String(bf.white_mean_min ?? 245.0);
    whiteStdInput.value = String(bf.white_std_max ?? 12.0);
    const derivedBlank = syncBlankPresetFromInputs();
    blankThresholdsDisclosure.open = derivedBlank === "custom";

    const dd = settings.dedup ?? {};
    dedupEnabledInput.checked = Boolean(dd.enabled ?? true);
    dedupScopeSelect.value = dd.scope ?? "TASK";
    dedupHammingInput.value = String(dd.max_hamming ?? 6);
    syncDedupPresetFromInput();

    const inf = settings.inference_defaults ?? {};
    batchSizeInput.value = String(inf.batch_size ?? 8);
    tileModeSelect.value = inf.tile_mode ?? "FULL";
    tileOverlapInput.value = String(inf.tile_overlap ?? 0.15);
    nmsIouInput.value = String(inf.nms_iou ?? 0.5);
    minBoxPxInput.value = String(inf.min_box_px ?? 8);
    maxBoxCovInput.value = String(inf.max_box_coverage ?? 0.95);
    fullTileCovInput.value = String(inf.full_tile_coverage ?? 0.95);
    maxRetriesInput.value = String(inf.max_retries ?? 2);
    cooldownInput.value = String(inf.endpoint_cooldown_sec ?? 60);

    clearAllFieldErrors();
    markParamsDirty(false);
  }

  const requiredNumericSpecs = [
    ["minDisk", minDiskInput, "磁盘告警阈值 (GB)", { min: 0, max: 100000, unit: "GB", zeroDisables: true }],
    ["interval", intervalInput, "默认抽帧间隔 (秒)", { min: 1, max: 3600, unit: "秒" }],
    ["solidStd", solidStdInput, "纯色标准差上限", { min: 0, max: 255 }],
    ["solidRange", solidRangeInput, "亮度动态范围上限 (p99-p01)", { min: 0, max: 255 }],
    ["solidBlock", solidBlockInput, "分块最大标准差上限", { min: 0, max: 255 }],
    ["blackMean", blackMeanInput, "暗黑均值上限", { min: 0, max: 255 }],
    ["blackStd", blackStdInput, "暗黑标准差上限", { min: 0, max: 255 }],
    ["whiteMean", whiteMeanInput, "过曝均值下限", { min: 0, max: 255 }],
    ["whiteStd", whiteStdInput, "过曝标准差上限", { min: 0, max: 255 }],
    ["dedupHamming", dedupHammingInput, "最大汉明距离 (0-64)", { integer: true, min: 0, max: 64 }],
    ["batchSize", batchSizeInput, "每批目标数 (batch_size)", { integer: true, min: 1, max: 200 }],
    ["tileOverlap", tileOverlapInput, "切片重叠率 (0-0.4)", { min: 0, max: 0.4 }],
    ["nmsIou", nmsIouInput, "跨块 NMS IoU 阈值", { exclusiveMin: 0, max: 1 }],
    ["minBoxPx", minBoxPxInput, "最小框边长 (min_box_px)", { integer: true, min: 0, max: 4096, unit: "px", zeroDisables: true }],
    ["maxBoxCov", maxBoxCovInput, "整图伪框覆盖阈值", { exclusiveMin: 0, max: 1 }],
    ["fullTileCov", fullTileCovInput, "满切片伪框阈值 (full_tile_coverage)", { min: 0, max: 1, zeroDisables: true }],
    ["maxRetries", maxRetriesInput, "单批最大重试次数", { integer: true, min: 0, max: 10, unit: "次" }],
    ["cooldown", cooldownInput, "节点异常冷却秒数", { integer: true, min: 1, max: 3600, unit: "秒" }],
  ];

  function computeParamsDirty() {
    if (!currentSettings) {
      return false;
    }
    const bf = currentSettings.blank_filter ?? {};
    const dd = currentSettings.dedup ?? {};
    const inf = currentSettings.inference_defaults ?? {};
    if (
      blankEnabledInput.checked !== Boolean(bf.enabled ?? true) ||
      dedupEnabledInput.checked !== Boolean(dd.enabled ?? true) ||
      dedupScopeSelect.value !== (dd.scope ?? "TASK") ||
      tileModeSelect.value !== (inf.tile_mode ?? "FULL")
    ) {
      return true;
    }
    const persistedNumbers = {
      minDisk: Number(currentSettings.min_free_disk_gb ?? 10.0),
      interval: Number(currentSettings.default_frame_interval_sec ?? 2.0),
      solidStd: Number(bf.solid_std_max ?? 6.0),
      solidRange: Number(bf.solid_range_max ?? 18.0),
      solidBlock: Number(bf.solid_block_std_max ?? 8.0),
      blackMean: Number(bf.black_mean_max ?? 15.0),
      blackStd: Number(bf.black_std_max ?? 12.0),
      whiteMean: Number(bf.white_mean_min ?? 245.0),
      whiteStd: Number(bf.white_std_max ?? 12.0),
      dedupHamming: Number(dd.max_hamming ?? 6),
      batchSize: Number(inf.batch_size ?? 8),
      tileOverlap: Number(inf.tile_overlap ?? 0.15),
      nmsIou: Number(inf.nms_iou ?? 0.5),
      minBoxPx: Number(inf.min_box_px ?? 8),
      maxBoxCov: Number(inf.max_box_coverage ?? 0.95),
      fullTileCov: Number(inf.full_tile_coverage ?? 0.95),
      maxRetries: Number(inf.max_retries ?? 2),
      cooldown: Number(inf.endpoint_cooldown_sec ?? 60),
    };
    for (const [key, input] of requiredNumericSpecs) {
      const raw = String(input.value ?? "").trim();
      if (raw === "") {
        return true;
      }
      const parsed = Number(raw);
      const expected = persistedNumbers[key];
      if (!Number.isFinite(parsed) || Math.abs(parsed - expected) > BLANK_THRESHOLD_EPS) {
        return true;
      }
    }
    return false;
  }

  for (const [, input, label, opts] of requiredNumericSpecs) {
    const validateOne = () => {
      const check = parseRequiredNumber(input, label, opts);
      if (!check.ok) {
        setFieldError(input, check.message);
      } else {
        clearFieldError(input);
      }
      markParamsDirty(computeParamsDirty());
    };
    input.addEventListener("input", () => {
      paramsEditGen += 1;
      validateOne();
    });
    input.addEventListener("blur", validateOne);
  }
  for (const ctrl of [blankEnabledInput, dedupEnabledInput, dedupScopeSelect, tileModeSelect]) {
    ctrl.addEventListener("change", () => {
      paramsEditGen += 1;
      markParamsDirty(computeParamsDirty());
    });
  }

  paramsForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!settingsLoaded || savingParams) {
      return;
    }
    const parsedValues = {};
    let firstInvalid = null;
    for (const [key, input, label, opts] of requiredNumericSpecs) {
      const parsed = parseRequiredNumber(input, label, opts);
      if (!parsed.ok) {
        setFieldError(input, parsed.message);
        if (!firstInvalid) {
          firstInvalid = { input, message: parsed.message };
        }
      } else {
        clearFieldError(input);
        parsedValues[key] = parsed.value;
      }
    }
    if (firstInvalid) {
      if (blankThresholdIdSet.has(firstInvalid.input.id)) {
        blankThresholdsDisclosure.open = true;
      }
      firstInvalid.input?.focus?.();
      return;
    }

    const blankThresholds = {
      solid_std_max: parsedValues.solidStd,
      solid_range_max: parsedValues.solidRange,
      solid_block_std_max: parsedValues.solidBlock,
      black_mean_max: parsedValues.blackMean,
      black_std_max: parsedValues.blackStd,
      white_mean_min: parsedValues.whiteMean,
      white_std_max: parsedValues.whiteStd,
    };
    const effectiveBlankPreset = deriveBlankPreset(blankThresholds);
    const effectiveDedupPreset = deriveDedupPreset(parsedValues.dedupHamming);
    blankPresetSelect.value = effectiveBlankPreset;
    dedupPresetSelect.value = effectiveDedupPreset;

    const priorBf = currentSettings?.blank_filter ?? {};
    const priorDd = currentSettings?.dedup ?? {};
    const priorInf = currentSettings?.inference_defaults ?? {};

    const payload = {};
    const expectedValues = {};

    const priorMinDisk = Number(currentSettings?.min_free_disk_gb ?? 10.0);
    if (!numbersEqual(parsedValues.minDisk, priorMinDisk)) {
      payload.min_free_disk_gb = parsedValues.minDisk;
      expectedValues.min_free_disk_gb = priorMinDisk;
    }

    const priorInterval = Number(currentSettings?.default_frame_interval_sec ?? 2.0);
    if (!numbersEqual(parsedValues.interval, priorInterval)) {
      payload.default_frame_interval_sec = parsedValues.interval;
      expectedValues.default_frame_interval_sec = priorInterval;
    }

    const bfPatch = {};
    const bfExpected = {};
    const priorBfEnabled = Boolean(priorBf.enabled ?? true);
    if (blankEnabledInput.checked !== priorBfEnabled) {
      bfPatch.enabled = blankEnabledInput.checked;
      bfExpected.enabled = priorBfEnabled;
    }
    const bfNumberKeys = [
      ["solid_std_max", parsedValues.solidStd, 6.0],
      ["solid_range_max", parsedValues.solidRange, 18.0],
      ["solid_block_std_max", parsedValues.solidBlock, 8.0],
      ["black_mean_max", parsedValues.blackMean, 15.0],
      ["black_std_max", parsedValues.blackStd, 12.0],
      ["white_mean_min", parsedValues.whiteMean, 245.0],
      ["white_std_max", parsedValues.whiteStd, 12.0],
    ];
    let bfNumericChanged = false;
    for (const [k, nextVal, fallback] of bfNumberKeys) {
      const priorVal = Number(priorBf[k] ?? fallback);
      if (!numbersEqual(nextVal, priorVal)) {
        bfPatch[k] = nextVal;
        bfExpected[k] = priorVal;
        bfNumericChanged = true;
      }
    }
    if (bfNumericChanged) {
      bfPatch.preset = effectiveBlankPreset;
    }
    if (Object.keys(bfPatch).length > 0) {
      payload.blank_filter = bfPatch;
      expectedValues.blank_filter = bfExpected;
    }

    const ddPatch = {};
    const ddExpected = {};
    const priorDdEnabled = Boolean(priorDd.enabled ?? true);
    if (dedupEnabledInput.checked !== priorDdEnabled) {
      ddPatch.enabled = dedupEnabledInput.checked;
      ddExpected.enabled = priorDdEnabled;
    }
    const priorDdScope = priorDd.scope ?? "TASK";
    if (dedupScopeSelect.value !== priorDdScope) {
      ddPatch.scope = dedupScopeSelect.value;
      ddExpected.scope = priorDdScope;
    }
    const priorDdHamming = Number(priorDd.max_hamming ?? 6);
    if (!numbersEqual(parsedValues.dedupHamming, priorDdHamming)) {
      ddPatch.max_hamming = parsedValues.dedupHamming;
      ddPatch.preset = effectiveDedupPreset;
      ddExpected.max_hamming = priorDdHamming;
    }
    if (Object.keys(ddPatch).length > 0) {
      payload.dedup = ddPatch;
      expectedValues.dedup = ddExpected;
    }

    const infPatch = {};
    const infExpected = {};
    const priorTileMode = priorInf.tile_mode ?? "FULL";
    if (tileModeSelect.value !== priorTileMode) {
      infPatch.tile_mode = tileModeSelect.value;
      infExpected.tile_mode = priorTileMode;
    }
    const infNumberKeys = [
      ["batch_size", parsedValues.batchSize, 8],
      ["tile_overlap", parsedValues.tileOverlap, 0.15],
      ["nms_iou", parsedValues.nmsIou, 0.5],
      ["min_box_px", parsedValues.minBoxPx, 8],
      ["max_box_coverage", parsedValues.maxBoxCov, 0.95],
      ["full_tile_coverage", parsedValues.fullTileCov, 0.95],
      ["max_retries", parsedValues.maxRetries, 2],
      ["endpoint_cooldown_sec", parsedValues.cooldown, 60],
    ];
    for (const [k, nextVal, fallback] of infNumberKeys) {
      const priorVal = Number(priorInf[k] ?? fallback);
      if (!numbersEqual(nextVal, priorVal)) {
        infPatch[k] = nextVal;
        infExpected[k] = priorVal;
      }
    }
    if (Object.keys(infPatch).length > 0) {
      payload.inference_defaults = infPatch;
      expectedValues.inference_defaults = infExpected;
    }

    if (Object.keys(payload).length === 0) {
      markParamsDirty(false);
      showToast("默认参数未发生变化，无需保存", "info");
      return;
    }
    payload.expected_values = expectedValues;

    const submittedGen = paramsEditGen;
    savingParams = true;
    syncSettingsActionButtons();

    const seq = ++settingsSeq;
    try {
      const updated = await apiFetch("/api/settings", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!unmounted) {
        if (seq === settingsSeq) {
          currentSettings = updated;
          settingsLoaded = true;
          hideSettingsStatusBanner();
          if (paramsEditGen === submittedGen) {
            fillSettingsForm(updated, { preserveRootsDraft: rootsDirty });
          } else {
            markParamsDirty(computeParamsDirty());
          }
        }
        showToast("全局默认参数已保存", "success");
      }
    } catch (error) {
      if (!unmounted) {
        if (error && error.status === 409) {
          const msg =
            error.message || "全局默认参数已被其他页面修改，请重新加载最新配置后核对再保存。";
          showSettingsStatusBanner(`保存冲突：${msg}`, {
            tone: "warn",
            buttonLabel: "重新加载最新设置",
          });
          showToast(`保存冲突：${msg}`, "warning", { durationMs: 8000 });
        } else {
          showToast(error.message, "error");
        }
      }
    } finally {
      savingParams = false;
      if (!unmounted) {
        syncSettingsActionButtons();
      }
    }
  });

  async function loadSettings({ preserveDirty = false } = {}) {
    const seq = ++settingsSeq;
    try {
      const settings = await apiFetch("/api/settings");
      if (!unmounted && seq === settingsSeq) {
        settingsLoaded = true;
        hideSettingsStatusBanner();
        fillSettingsForm(settings, {
          preserveRootsDraft: preserveDirty && rootsDirty,
          preserveParamsDraft: preserveDirty && paramsDirty,
        });
        syncSettingsActionButtons();
      }
    } catch (error) {
      if (!unmounted && seq === settingsSeq) {
        if (!settingsLoaded) {
          renderRootsList();
          showSettingsStatusBanner(
            `读取全局设置失败：${error.message || "网络或服务异常"}。在成功加载前已禁用保存，避免覆盖现有配置。`,
            { tone: "danger", buttonLabel: "重新加载设置" }
          );
        }
        syncSettingsActionButtons();
        showToast(error.message, "error");
      }
    }
  }

  renderRootsList();
  syncSettingsActionButtons();
  pollSystemStatus();
  loadSettings();
  loadEndpoints();

  const unmount = () => {
    unmounted = true;
    pausePolling();
    closeActiveEndpointDialog();
    dirPicker.destroy();
    container.replaceChildren();
  };

  return {
    refresh() {
      if (!unmounted) {
        loadSettings({ preserveDirty: true });
        loadEndpoints();
      }
    },
    pausePolling,
    resumePolling,
    unmount,
    destroy: unmount,
  };
}
