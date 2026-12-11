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

function parseRequiredNumber(input, label, { integer = false, min, max } = {}) {
  const raw = String(input.value ?? "").trim();
  if (raw === "") {
    const zeroHint = min === 0 ? "（如需关闭请显式输入 0）" : "";
    return {
      ok: false,
      message: `${label} 不能为空，请填写有效数值${zeroHint}。`,
    };
  }
  const parsed = Number(raw);
  if (!Number.isFinite(parsed)) {
    return { ok: false, message: `${label} 必须是有效数值。` };
  }
  if (integer && !Number.isInteger(parsed)) {
    return { ok: false, message: `${label} 必须是整数。` };
  }
  if (min !== undefined && parsed < min) {
    return { ok: false, message: `${label} 不能小于 ${min}。` };
  }
  if (max !== undefined && parsed > max) {
    return { ok: false, message: `${label} 不能大于 ${max}。` };
  }
  return { ok: true, value: parsed };
}

function ensureSettingsStyles() {
  if (document.getElementById(SETTINGS_STYLE_ID)) {
    return;
  }
  const style = document.createElement("style");
  style.id = SETTINGS_STYLE_ID;
  style.textContent = [
    ".fl-settings-stack { display: grid; gap: 1.25rem; }",
    ".fl-settings-header { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 0.75rem; margin-bottom: 0.9rem; }",
    ".fl-settings-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 0.5rem; }",
    ".fl-form-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(13.5rem, 1fr)); gap: 0.85rem 1rem; margin-top: 0.8rem; }",
    ".fl-field { display: grid; gap: 0.3rem; align-content: start; }",
    ".fl-field label { font-size: 0.85rem; color: var(--muted, #506158); font-weight: 600; }",
    ".fl-field input[type='text'], .fl-field input[type='url'], .fl-field input[type='password'], .fl-field input[type='number'], .fl-field select {",
    "  width: 100%; padding: 0.48rem 0.65rem; border: 1px solid var(--line, #d7dfd7); border-radius: 0.42rem; background: var(--paper, #fff); color: inherit; font: inherit;",
    "}",
    ".fl-fieldset { border: 1px solid var(--line, #d7dfd7); border-radius: 0.6rem; padding: 0.95rem 1.05rem; margin-top: 1rem; }",
    ".fl-fieldset legend { padding: 0 0.4rem; font-weight: 650; font-size: 0.94rem; }",
    ".fl-root-list { list-style: none; margin: 0.75rem 0; padding: 0; display: grid; gap: 0.45rem; }",
    ".fl-root-item { display: flex; align-items: center; justify-content: space-between; gap: 0.75rem; padding: 0.5rem 0.75rem; border: 1px solid var(--line, #d7dfd7); border-radius: 0.45rem; background: #fafcfa; }",
    ".fl-root-path { overflow-wrap: anywhere; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.88rem; }",
    ".fl-root-add { display: flex; flex-wrap: wrap; gap: 0.55rem; margin-top: 0.65rem; }",
    ".fl-root-add input { flex: 1; min-width: 16rem; padding: 0.5rem 0.7rem; border: 1px solid var(--line, #d7dfd7); border-radius: 0.42rem; font: inherit; }",
    ".fl-table-wrap { overflow-x: auto; }",
    ".fl-ep-badges { display: flex; flex-wrap: wrap; gap: 0.35rem; margin-top: 0.3rem; }",
    ".fl-badge { display: inline-block; padding: 0.1rem 0.45rem; border-radius: 0.3rem; font-size: 0.76rem; font-weight: 600; background: #eef3ef; color: #2b473c; }",
    ".fl-badge[data-tone='ok'] { background: #dff3e8; color: #16593f; }",
    ".fl-badge[data-tone='warn'] { background: #fff3d6; color: #7c4d0f; }",
    ".fl-badge[data-tone='muted'] { background: #ecefed; color: #54635c; }",
    ".fl-badge[data-tone='danger'] { background: #fbedea; color: #8c271f; }",
    ".fl-ep-ops { display: flex; flex-wrap: wrap; gap: 0.38rem; }",
    ".fl-ep-ops button { padding: 0.32rem 0.6rem; font-size: 0.82rem; }",
    ".fl-probe-result { margin-top: 0.35rem; font-size: 0.8rem; overflow-wrap: anywhere; }",
    ".fl-probe-result[data-ok='true'] { color: #16593f; }",
    ".fl-probe-result[data-ok='false'] { color: #9c3027; }",
    ".fl-ep-dialog { width: min(38rem, calc(100% - 2rem)); }",
    ".fl-ep-form-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(14rem, 1fr)); gap: 0.75rem 0.9rem; margin: 0.9rem 0; }",
    ".fl-ep-full { grid-column: 1 / -1; }",
    ".fl-picker-wrap { margin-top: 0.9rem; }",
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

function makeField(labelText, inputEl, hintText = "") {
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
    hint.style.fontSize = "0.78rem";
    hint.textContent = hintText;
    wrap.appendChild(hint);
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
  let includeArchived = false;
  let endpoints = [];
  let endpointsSeq = 0;
  let settingsSeq = 0;
  const testingEndpointIds = new Set();
  const mutatingEndpointIds = new Set();
  let activeEndpointDialog = null;
  const probeResults = new Map();
  let currentSettings = null;
  let draftRoots = [];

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

  // ---------------------------------------------------------------------------
  // Section 1: Service Status & Graceful Shutdown
  // ---------------------------------------------------------------------------
  const servicePanel = document.createElement("section");
  servicePanel.className = "panel";

  const serviceHeader = document.createElement("div");
  serviceHeader.className = "fl-settings-header";
  const serviceHeading = document.createElement("h2");
  serviceHeading.textContent = "服务状态与控制";
  serviceHeader.appendChild(serviceHeading);
  const serviceBadge = makeBadge("检测中...", "muted");
  serviceHeader.appendChild(serviceBadge);
  servicePanel.appendChild(serviceHeader);

  const serviceNotice = document.createElement("p");
  serviceNotice.className = "notice";
  serviceNotice.hidden = true;
  servicePanel.appendChild(serviceNotice);

  const serviceDetails = document.createElement("dl");
  serviceDetails.className = "system-details";
  const statusValues = {};
  for (const [key, title] of [
    ["binding", "监听地址"],
    ["disk", "磁盘可用空间"],
    ["dataDir", "数据目录"],
    ["activeTask", "活跃任务"],
  ]) {
    const item = document.createElement("div");
    const dt = document.createElement("dt");
    dt.textContent = title;
    const dd = document.createElement("dd");
    dd.textContent = "—";
    statusValues[key] = dd;
    item.appendChild(dt);
    item.appendChild(dd);
    serviceDetails.appendChild(item);
  }
  servicePanel.appendChild(serviceDetails);

  const serviceFooter = document.createElement("div");
  serviceFooter.className = "panel-footer";
  const shutdownMsg = document.createElement("p");
  shutdownMsg.setAttribute("role", "status");
  const shutdownBtn = document.createElement("button");
  shutdownBtn.type = "button";
  shutdownBtn.className = "danger";
  shutdownBtn.textContent = "停止服务";
  shutdownBtn.disabled = true;
  serviceFooter.appendChild(shutdownMsg);
  serviceFooter.appendChild(shutdownBtn);
  servicePanel.appendChild(serviceFooter);
  root.appendChild(servicePanel);

  function clearStatusTimer() {
    if (statusTimer !== null) {
      window.clearTimeout(statusTimer);
      statusTimer = null;
    }
  }

  function renderServiceStatus(status) {
    if (lastPid !== null && status.pid !== lastPid && status.status === "running") {
      shutdownAccepted = false;
      shutdownMsg.textContent = "";
    }
    if (status.pid !== undefined && status.pid !== null) {
      lastPid = status.pid;
    }

    const host = status.host.includes(":") ? `[${status.host}]` : status.host;
    statusValues.binding.textContent = `${host}:${status.port}`;
    statusValues.disk.textContent = `${diskFormat.format(status.disk_free_gb)} GB`;
    statusValues.dataDir.textContent = status.data_dir;
    statusValues.activeTask.textContent = status.active_task?.name ?? "无";

    if (shutdownAccepted || status.status === "shutting_down") {
      serviceRunning = false;
      serviceBadge.textContent = "正在停止";
      serviceBadge.dataset.tone = "warn";
    } else {
      serviceRunning = true;
      serviceBadge.textContent = `运行中 (PID ${status.pid})`;
      serviceBadge.dataset.tone = "ok";
    }
    shutdownBtn.disabled = !serviceRunning || shutdownPending || shutdownAccepted;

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
    } catch {
      if (!unmounted && seq === statusPollSeq) {
        serviceRunning = false;
        serviceBadge.textContent = shutdownAccepted ? "服务已停止" : "连接中断";
        serviceBadge.dataset.tone = "danger";
        shutdownBtn.disabled = true;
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
      "停止 frame-labeler？",
      "服务会先暂停活跃任务、回收在途租约并执行 WAL 检查点后安全退出。",
      "停止服务",
      { danger: true }
    );
    if (!confirmed || unmounted) {
      return;
    }
    shutdownPending = true;
    shutdownBtn.disabled = true;
    shutdownMsg.textContent = "正在提交优雅停服请求...";
    try {
      await apiFetch("/api/system/shutdown", { method: "POST" });
      shutdownAccepted = true;
      shutdownMsg.textContent = "停服请求已受理，服务即将退出。";
      serviceBadge.textContent = "正在停止";
      serviceBadge.dataset.tone = "warn";
      showToast("服务停服请求已受理", "info");
    } catch (error) {
      shutdownMsg.textContent = error.message;
      showToast(error.message, "error");
    } finally {
      shutdownPending = false;
      shutdownBtn.disabled = !serviceRunning || shutdownAccepted;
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

  function renderEndpointsTable() {
    epTbody.replaceChildren();
    if (!endpoints.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 5;
      td.className = "muted-note";
      td.textContent = "尚未配置模型节点，请点击“新增节点”添加 OpenAI 兼容推理服务。";
      tr.appendChild(td);
      epTbody.appendChild(tr);
      return;
    }

    for (const ep of endpoints) {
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

      // Col 5: Actions + probe diagnostic
      const colOps = document.createElement("td");
      const opsRow = document.createElement("div");
      opsRow.className = "fl-ep-ops";

      const isTesting = testingEndpointIds.has(ep.endpoint_id);
      const isMutating = mutatingEndpointIds.has(ep.endpoint_id);

      const testBtn = document.createElement("button");
      testBtn.type = "button";
      testBtn.textContent = isTesting ? "测试中..." : "测试连通";
      testBtn.disabled = isTesting || isMutating;
      testBtn.addEventListener("click", async () => {
        if (testingEndpointIds.has(ep.endpoint_id) || mutatingEndpointIds.has(ep.endpoint_id)) {
          return;
        }
        testingEndpointIds.add(ep.endpoint_id);
        renderEndpointsTable();
        try {
          const result = await apiFetch(`/api/endpoints/${encodeURIComponent(ep.endpoint_id)}/test`, {
            method: "POST",
          });
          if (unmounted) {
            return;
          }
          probeResults.set(ep.endpoint_id, result);
          showToast(result.message, result.ok ? "success" : "error");
        } catch (error) {
          if (unmounted) {
            return;
          }
          probeResults.set(ep.endpoint_id, {
            ok: false,
            error_code: error.code || "ERROR",
            http_status: error.status ?? null,
            message: error.message,
          });
          showToast(error.message, "error");
        } finally {
          testingEndpointIds.delete(ep.endpoint_id);
          if (!unmounted) {
            renderEndpointsTable();
          }
        }
      });
      opsRow.appendChild(testBtn);

      const editBtn = document.createElement("button");
      editBtn.type = "button";
      editBtn.textContent = "编辑";
      editBtn.disabled = isMutating;
      editBtn.addEventListener("click", () => openEndpointDialog(ep));
      opsRow.appendChild(editBtn);

      const archiveBtn = document.createElement("button");
      archiveBtn.type = "button";
      archiveBtn.textContent = ep.archived ? "已归档" : "归档退役";
      archiveBtn.disabled = Boolean(ep.archived) || isMutating;
      archiveBtn.addEventListener("click", async () => {
        if (mutatingEndpointIds.has(ep.endpoint_id)) {
          return;
        }
        const ok = await confirmDialog(
          `归档退役节点“${ep.name}”？`,
          "归档后该节点将停用且不再参与新任务，但历史任务与检测框溯源完整保留。",
          "确认归档"
        );
        if (!ok || unmounted || mutatingEndpointIds.has(ep.endpoint_id)) {
          return;
        }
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
          await loadEndpoints();
        } catch (error) {
          if (!unmounted) {
            showToast(error.message, "error");
          }
        } finally {
          mutatingEndpointIds.delete(ep.endpoint_id);
          if (!unmounted) {
            renderEndpointsTable();
          }
        }
      });
      opsRow.appendChild(archiveBtn);

      const deleteBtn = document.createElement("button");
      deleteBtn.type = "button";
      deleteBtn.className = "danger";
      deleteBtn.textContent = "删除";
      deleteBtn.disabled = isMutating;
      deleteBtn.addEventListener("click", async () => {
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
          return;
        }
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
          await loadEndpoints();
        } catch (error) {
          if (!unmounted) {
            showToast(error.message, error.status === 409 ? "warning" : "error");
          }
        } finally {
          mutatingEndpointIds.delete(ep.endpoint_id);
          if (!unmounted) {
            renderEndpointsTable();
          }
        }
      });
      opsRow.appendChild(deleteBtn);

      colOps.appendChild(opsRow);

      const probe = probeResults.get(ep.endpoint_id);
      if (probe) {
        const diag = document.createElement("div");
        diag.className = "fl-probe-result";
        diag.dataset.ok = String(Boolean(probe.ok));
        const suffix = [];
        if (probe.http_status !== null && probe.http_status !== undefined) {
          suffix.push(`HTTP ${probe.http_status}`);
        }
        if (probe.latency_ms !== undefined && probe.latency_ms !== null) {
          suffix.push(`${probe.latency_ms} ms`);
        }
        diag.textContent = suffix.length ? `${probe.message} (${suffix.join(", ")})` : probe.message;
        colOps.appendChild(diag);
      }

      tr.appendChild(colOps);
      epTbody.appendChild(tr);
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

  function openEndpointDialog(existing = null) {
    closeActiveEndpointDialog();
    const isEdit = Boolean(existing);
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

    const actions = document.createElement("div");
    actions.className = "dialog-actions";
    const cancelBtn = document.createElement("button");
    cancelBtn.type = "button";
    cancelBtn.textContent = "取消";
    cancelBtn.addEventListener("click", () => dialog.close());
    const saveBtn = document.createElement("button");
    saveBtn.type = "submit";
    saveBtn.textContent = isEdit ? "保存修改" : "创建节点";
    actions.appendChild(cancelBtn);
    actions.appendChild(saveBtn);
    form.appendChild(actions);

    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      formErr.hidden = true;

      if (!nameInput.value.trim()) {
        formErr.textContent = "节点名称不能为空。";
        formErr.hidden = false;
        if (typeof nameInput.focus === "function") nameInput.focus();
        return;
      }
      if (!baseUrlInput.value.trim()) {
        formErr.textContent = "API Base URL 不能为空。";
        formErr.hidden = false;
        if (typeof baseUrlInput.focus === "function") baseUrlInput.focus();
        return;
      }
      if (!modelInput.value.trim()) {
        formErr.textContent = "模型标识 (model) 不能为空。";
        formErr.hidden = false;
        if (typeof modelInput.focus === "function") modelInput.focus();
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
        if (typeof concInput.focus === "function") concInput.focus();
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
        if (typeof timeoutInput.focus === "function") timeoutInput.focus();
        return;
      }
      const edgeParsed = parseRequiredNumber(edgeInput, "送图最大边长", {
        integer: true,
        min: 0,
        max: 16384,
      });
      if (!edgeParsed.ok) {
        formErr.textContent = edgeParsed.message;
        formErr.hidden = false;
        if (typeof edgeInput.focus === "function") edgeInput.focus();
        return;
      }

      saveBtn.disabled = true;

      const payload = {
        name: nameInput.value.trim(),
        base_url: baseUrlInput.value.trim(),
        model: modelInput.value.trim(),
        mode: modeSelect.value,
        parser_profile: parserSelect.value,
        max_concurrency: concParsed.value,
        timeout_sec: timeoutParsed.value,
        max_image_edge: edgeParsed.value,
        enabled: enabledInput.checked,
      };
      const rawKey = apiKeyInput.value.trim();
      if (rawKey) {
        payload.api_key = rawKey;
      }
      if (clearKeyInput?.checked) {
        payload.clear_api_key = true;
      }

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
          showToast(`节点“${payload.name}”已更新`, "success");
        } else {
          await apiFetch("/api/endpoints", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
          });
          if (unmounted) {
            return;
          }
          showToast(`节点“${payload.name}”已创建`, "success");
        }
        if (activeEndpointDialog === dialog) {
          dialog.close();
        }
        await loadEndpoints();
      } catch (error) {
        if (!unmounted) {
          formErr.textContent = error.message;
          formErr.hidden = false;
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

  function renderRootsList() {
    rootsListEl.replaceChildren();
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
      removeBtn.addEventListener("click", () => {
        draftRoots = draftRoots.filter((item) => item !== rootPath);
        renderRootsList();
      });
      li.appendChild(removeBtn);
      rootsListEl.appendChild(li);
    }
  }

  addRootBtn.addEventListener("click", () => {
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
      renderRootsList();
    }
    newRootInput.value = "";
  });

  saveRootsBtn.addEventListener("click", async () => {
    saveRootsBtn.disabled = true;
    const seq = ++settingsSeq;
    try {
      const updated = await apiFetch("/api/settings", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ allowed_video_roots: draftRoots }),
      });
      if (unmounted) {
        return;
      }
      if (seq === settingsSeq) {
        currentSettings = updated;
        draftRoots = [...(updated.allowed_video_roots ?? [])];
        renderRootsList();
      }
      await dirPicker.reload();
      if (!unmounted) {
        showToast("视频根目录白名单已保存", "success");
      }
    } catch (error) {
      if (!unmounted) {
        showToast(error.message, "error");
      }
    } finally {
      if (!unmounted) {
        saveRootsBtn.disabled = false;
      }
    }
  });

  // ---------------------------------------------------------------------------
  // Section 4: Disk Threshold & Global Default Parameters
  // ---------------------------------------------------------------------------
  const paramsPanel = document.createElement("section");
  paramsPanel.className = "panel";

  const paramsForm = document.createElement("form");
  paramsForm.noValidate = true;
  const paramsHeader = document.createElement("div");
  paramsHeader.className = "fl-settings-header";
  const paramsTitle = document.createElement("h2");
  paramsTitle.textContent = "磁盘阈值与全局默认参数";
  paramsHeader.appendChild(paramsTitle);
  const saveParamsBtn = document.createElement("button");
  saveParamsBtn.type = "submit";
  saveParamsBtn.textContent = "保存默认参数";
  paramsHeader.appendChild(saveParamsBtn);
  paramsForm.appendChild(paramsHeader);

  const basicGrid = document.createElement("div");
  basicGrid.className = "fl-form-grid";
  const minDiskInput = makeNumberInput("fl-min-disk", { step: "0.5", min: 0, max: 100000 });
  const intervalInput = makeNumberInput("fl-interval", { step: "0.5", min: 1, max: 3600 });
  basicGrid.appendChild(makeField("磁盘告警阈值 (GB)", minDiskInput, "剩余空间低于此值时自动暂停任务"));
  basicGrid.appendChild(makeField("默认抽帧间隔 (秒，1-3600)", intervalInput));
  paramsForm.appendChild(basicGrid);

  // Blank filter fieldset
  const blankFs = document.createElement("fieldset");
  blankFs.className = "fl-fieldset";
  const blankLegend = document.createElement("legend");
  blankLegend.textContent = "黑帧与纯色坏帧硬过滤";
  blankFs.appendChild(blankLegend);

  const blankEnabledLabel = document.createElement("label");
  blankEnabledLabel.className = "checkbox-label";
  const blankEnabledInput = document.createElement("input");
  blankEnabledInput.type = "checkbox";
  const blankEnabledSpan = document.createElement("span");
  blankEnabledSpan.textContent = "启用黑帧/纯色坏帧过滤";
  blankEnabledLabel.appendChild(blankEnabledInput);
  blankEnabledLabel.appendChild(blankEnabledSpan);
  blankFs.appendChild(blankEnabledLabel);

  const blankGrid = document.createElement("div");
  blankGrid.className = "fl-form-grid";
  const blankPresetSelect = makeSelect("fl-blank-preset", [
    { value: "loose", label: "宽松 (loose)" },
    { value: "standard", label: "标准 (standard)" },
    { value: "strict", label: "严格 (strict)" },
    { value: "custom", label: "自定义 (custom)" },
  ]);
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

  function syncBlankPresetFromInputs() {
    const values = {};
    for (const [key, input] of blankThresholdInputs) {
      const raw = String(input.value ?? "").trim();
      if (raw === "") {
        blankPresetSelect.value = "custom";
        return "custom";
      }
      const num = Number(raw);
      if (!Number.isFinite(num)) {
        blankPresetSelect.value = "custom";
        return "custom";
      }
      values[key] = num;
    }
    const derived = deriveBlankPreset(values);
    blankPresetSelect.value = derived;
    return derived;
  }

  blankPresetSelect.addEventListener("change", () => {
    const preset = BLANK_PRESETS[blankPresetSelect.value];
    if (!preset) {
      return;
    }
    solidStdInput.value = String(preset.solid_std_max);
    solidRangeInput.value = String(preset.solid_range_max);
    solidBlockInput.value = String(preset.solid_block_std_max);
    blackMeanInput.value = String(preset.black_mean_max);
    blackStdInput.value = String(preset.black_std_max);
    whiteMeanInput.value = String(preset.white_mean_min);
    whiteStdInput.value = String(preset.white_std_max);
  });

  for (const [, input] of blankThresholdInputs) {
    input.addEventListener("input", syncBlankPresetFromInputs);
    input.addEventListener("change", syncBlankPresetFromInputs);
  }

  blankGrid.appendChild(makeField("过滤强度预设", blankPresetSelect));
  blankGrid.appendChild(makeField("纯色标准差上限", solidStdInput));
  blankGrid.appendChild(makeField("亮度动态范围上限 (p99-p01)", solidRangeInput));
  blankGrid.appendChild(makeField("分块最大标准差上限", solidBlockInput));
  blankGrid.appendChild(makeField("暗黑均值上限", blackMeanInput));
  blankGrid.appendChild(makeField("暗黑标准差上限", blackStdInput));
  blankGrid.appendChild(makeField("过曝均值下限", whiteMeanInput));
  blankGrid.appendChild(makeField("过曝标准差上限", whiteStdInput));
  blankFs.appendChild(blankGrid);
  paramsForm.appendChild(blankFs);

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
    const mapped = DEDUP_PRESETS[dedupPresetSelect.value];
    if (mapped !== undefined) {
      dedupHammingInput.value = String(mapped);
    }
  });
  dedupHammingInput.addEventListener("input", syncDedupPresetFromInput);
  dedupHammingInput.addEventListener("change", syncDedupPresetFromInput);
  dedupGrid.appendChild(makeField("去重范围", dedupScopeSelect));
  dedupGrid.appendChild(makeField("去重强度预设", dedupPresetSelect));
  dedupGrid.appendChild(makeField("最大汉明距离 (0-64)", dedupHammingInput));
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

  infGrid.appendChild(makeField("每批目标数 (batch_size)", batchSizeInput));
  infGrid.appendChild(makeField("默认切片模式 (tile_mode)", tileModeSelect));
  infGrid.appendChild(makeField("切片重叠率 (0-0.4)", tileOverlapInput));
  infGrid.appendChild(makeField("跨块 NMS IoU 阈值", nmsIouInput));
  infGrid.appendChild(makeField("最小框边长 (min_box_px)", minBoxPxInput));
  infGrid.appendChild(makeField("整图伪框覆盖阈值", maxBoxCovInput));
  infGrid.appendChild(
    makeField("满切片伪框阈值 (full_tile_coverage)", fullTileCovInput, "默认 0.95，设为 0 可关闭")
  );
  infGrid.appendChild(makeField("单批最大重试次数", maxRetriesInput));
  infGrid.appendChild(makeField("节点异常冷却秒数", cooldownInput));
  infFs.appendChild(infGrid);
  paramsForm.appendChild(infFs);

  paramsPanel.appendChild(paramsForm);
  root.appendChild(paramsPanel);

  function fillSettingsForm(settings) {
    currentSettings = settings;
    draftRoots = [...(settings.allowed_video_roots ?? [])];
    renderRootsList();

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
    syncBlankPresetFromInputs();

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
  }

  const requiredNumericSpecs = [
    ["minDisk", minDiskInput, "磁盘告警阈值 (GB)", { min: 0, max: 100000 }],
    ["interval", intervalInput, "默认抽帧间隔 (秒)", { min: 1, max: 3600 }],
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
    ["nmsIou", nmsIouInput, "跨块 NMS IoU 阈值", { min: 0.01, max: 1 }],
    ["minBoxPx", minBoxPxInput, "最小框边长 (min_box_px)", { integer: true, min: 0, max: 4096 }],
    ["maxBoxCov", maxBoxCovInput, "整图伪框覆盖阈值", { min: 0.01, max: 1 }],
    ["fullTileCov", fullTileCovInput, "满切片伪框阈值 (full_tile_coverage)", { min: 0, max: 1 }],
    ["maxRetries", maxRetriesInput, "单批最大重试次数", { integer: true, min: 0, max: 10 }],
    ["cooldown", cooldownInput, "节点异常冷却秒数", { integer: true, min: 1, max: 3600 }],
  ];

  paramsForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const parsedValues = {};
    for (const [key, input, label, opts] of requiredNumericSpecs) {
      const parsed = parseRequiredNumber(input, label, opts);
      if (!parsed.ok) {
        showToast(parsed.message, "error");
        if (typeof input.focus === "function") {
          input.focus();
        }
        return;
      }
      parsedValues[key] = parsed.value;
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

    saveParamsBtn.disabled = true;
    const payload = {
      min_free_disk_gb: parsedValues.minDisk,
      default_frame_interval_sec: parsedValues.interval,
      blank_filter: {
        enabled: blankEnabledInput.checked,
        preset: effectiveBlankPreset,
        ...blankThresholds,
        version: currentSettings?.blank_filter?.version ?? "blank-v1",
      },
      dedup: {
        enabled: dedupEnabledInput.checked,
        scope: dedupScopeSelect.value,
        preset: effectiveDedupPreset,
        max_hamming: parsedValues.dedupHamming,
        version: currentSettings?.dedup?.version ?? "dhash64-v1",
      },
      inference_defaults: {
        batch_size: parsedValues.batchSize,
        tile_mode: tileModeSelect.value,
        tile_overlap: parsedValues.tileOverlap,
        nms_iou: parsedValues.nmsIou,
        min_box_px: parsedValues.minBoxPx,
        max_box_coverage: parsedValues.maxBoxCov,
        full_tile_coverage: parsedValues.fullTileCov,
        max_retries: parsedValues.maxRetries,
        endpoint_cooldown_sec: parsedValues.cooldown,
      },
    };

    const seq = ++settingsSeq;
    try {
      const updated = await apiFetch("/api/settings", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!unmounted) {
        if (seq === settingsSeq) {
          fillSettingsForm(updated);
        }
        showToast("全局默认参数已保存", "success");
      }
    } catch (error) {
      if (!unmounted) {
        showToast(error.message, "error");
      }
    } finally {
      if (!unmounted) {
        saveParamsBtn.disabled = false;
      }
    }
  });

  async function loadSettings() {
    const seq = ++settingsSeq;
    try {
      const settings = await apiFetch("/api/settings");
      if (!unmounted && seq === settingsSeq) {
        fillSettingsForm(settings);
      }
    } catch (error) {
      if (!unmounted && seq === settingsSeq) {
        showToast(error.message, "error");
      }
    }
  }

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
        loadSettings();
        loadEndpoints();
      }
    },
    pausePolling,
    resumePolling,
    unmount,
    destroy: unmount,
  };
}
