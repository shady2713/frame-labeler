import { apiFetch } from "./api.js";
import {
  formatPtsMs,
  formatTargetLabel,
  renderBboxViewer,
} from "./components/bbox_viewer.js";

const byId = (id) => document.getElementById(id);
const navLinks = [...document.querySelectorAll("nav a")];
const pageTitle = byId("page-title");
const connection = byId("connection");
const shutdownButton = byId("shutdown-button");
const shutdownDialog = byId("shutdown-dialog");
const shutdownStatus = byId("shutdown-status");
const diskFormat = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 2 });

const wsTaskSelect = byId("ws-task-select");
const wsRefreshButton = byId("ws-refresh-button");
const wsStartButton = byId("ws-start-button");
const wsPauseButton = byId("ws-pause-button");
const wsResumeButton = byId("ws-resume-button");
const wsRetryButton = byId("ws-retry-button");
const wsCancelButton = byId("ws-cancel-button");
const wsShowFiltered = byId("ws-show-filtered");
const wsFrameList = byId("ws-frame-list");
const wsBboxContainer = byId("ws-bbox-container");
const wsTargetTbody = byId("ws-target-tbody");

let shutdownPending = false;
let shutdownAccepted = false;
let serviceRunning = false;
let servicePid = null;

let selectedTaskId = null;
let selectedFrameId = null;
let currentFrameDetail = null;

function renderPage() {
  const selectedLink = navLinks.find((link) => link.hash === window.location.hash) ?? navLinks[0];
  for (const link of navLinks) {
    if (link === selectedLink) {
      link.setAttribute("aria-current", "page");
    } else {
      link.removeAttribute("aria-current");
    }
  }
  const title = selectedLink.textContent;
  pageTitle.textContent = title;
  document.title = `${title} · frame-labeler`;
  const showSettings = selectedLink.hash === "#settings";
  const showWorkspace = selectedLink.hash === "#workspace";
  byId("settings-panel").hidden = !showSettings;
  byId("workspace-panel").hidden = !showWorkspace;
  byId("placeholder-panel").hidden = showSettings || showWorkspace;
  if (showWorkspace) {
    loadWorkspaceTasks();
  }
}

function renderNotice(id, message) {
  const notice = byId(id);
  notice.textContent = message;
  notice.hidden = !message;
}

function setConnection(status, label) {
  connection.dataset.status = status;
  connection.textContent = label;
  serviceRunning = status === "running";
  shutdownButton.disabled = !serviceRunning || shutdownPending || shutdownAccepted;
}

function renderStatus(status) {
  if (servicePid !== null && servicePid !== status.pid) {
    shutdownAccepted = false;
    shutdownStatus.textContent = "";
  }
  servicePid = status.pid;
  const host = status.host.includes(":") ? `[${status.host}]` : status.host;
  byId("binding").textContent = `${host}:${status.port}`;
  byId("disk-space").textContent = `${diskFormat.format(status.disk_free_gb)} GB`;
  byId("data-dir").textContent = status.data_dir;
  byId("active-task").textContent = status.active_task?.name ?? "无";
  if (shutdownAccepted || status.status === "shutting_down") {
    setConnection("stopping", "正在停止");
  } else {
    setConnection("running", "运行中");
  }

  const paused = status.restart_paused_tasks;
  renderNotice(
    "recovery-notice",
    paused?.length
      ? `服务重启后已暂停 ${paused.length} 个任务。可在工作区确认后手动继续。`
      : ""
  );
  renderNotice(
    "missing-notice",
    status.missing_frames
      ? `${status.missing_frames} 张保留帧缺失或损坏，已从处理范围移除。`
      : ""
  );

  let diskMessage = "";
  if (status.disk_warning === "ENOSPC") {
    diskMessage = "磁盘已满，请清理数据目录所在磁盘的空间。";
  } else if (status.disk_warning === "LOW_DISK_SPACE") {
    diskMessage = `磁盘可用空间低于 ${diskFormat.format(status.min_free_disk_gb)} GB。`;
  }
  renderNotice("disk-notice", diskMessage);
}

async function pollStatus() {
  try {
    renderStatus(await apiFetch("/api/system/status", { signal: AbortSignal.timeout(4500) }));
  } catch {
    setConnection("offline", shutdownAccepted ? "服务已停止" : "服务连接中断");
  }
  window.setTimeout(pollStatus, 3000);
}

function updateActionButtons(monitor) {
  const status = monitor?.status ?? "";
  const isActive = status === "PREPROCESSING" || status === "RUNNING";
  const isQuiescent =
    status === "PAUSED" || status === "COMPLETED" || status === "COMPLETED_WITH_FAILURES";
  const isTerminal =
    status === "COMPLETED" ||
    status === "COMPLETED_WITH_FAILURES" ||
    status === "CANCELLED" ||
    status === "FAILED";
  const failedCount = monitor?.counts?.batches?.FAILED ?? 0;

  wsStartButton.disabled = status !== "QUEUED";
  wsPauseButton.disabled = !isActive;
  wsResumeButton.disabled = status !== "PAUSED";
  wsRetryButton.disabled = !(isQuiescent && failedCount > 0);
  wsCancelButton.disabled = !monitor || isTerminal;
}

function renderWorkspaceMonitor(monitor) {
  updateActionButtons(monitor);
  if (!monitor) {
    byId("ws-task-status").textContent = "暂无任务";
    byId("ws-batch-progress").textContent = "—";
    byId("ws-task-extra").textContent = "—";
    byId("ws-endpoint-health").textContent = "—";
    return;
  }

  byId("ws-task-status").textContent = `${monitor.status} (epoch ${monitor.run_epoch})`;
  const retained = monitor.counts?.frames?.RETAINED ?? 0;
  const batches = monitor.counts?.batches ?? {};
  byId("ws-batch-progress").textContent =
    `保留 ${retained} 帧 · 完成 ${batches.SUCCEEDED ?? 0}/${batches.TOTAL ?? 0}（失败 ${batches.FAILED ?? 0}）`;
  const reason = monitor.pause_reason || monitor.error_message || "无";
  byId("ws-task-extra").textContent = `预估 ${monitor.estimated_requests} 请求 · 原因: ${reason}`;

  const endpoints = Array.isArray(monitor.endpoints) ? monitor.endpoints : [];
  byId("ws-endpoint-health").textContent = endpoints.length
    ? endpoints
        .map((ep) => `${ep.endpoint_id}:${ep.status}(${ep.succeeded_count}/${ep.failed_count})`)
        .join(" | ")
    : "—";
}

function renderTargetTable(frameDetail) {
  wsTargetTbody.replaceChildren();
  const targets = Array.isArray(frameDetail?.targets) ? frameDetail.targets : [];
  if (!targets.length) {
    const row = document.createElement("tr");
    const cell = document.createElement("td");
    cell.colSpan = 5;
    cell.className = "muted-note";
    cell.textContent = "暂无目标判定数据。";
    row.appendChild(cell);
    wsTargetTbody.appendChild(row);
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
    pill.textContent = formatTargetLabel(target);
    labelCell.appendChild(pill);
    row.appendChild(labelCell);

    const coverageCell = document.createElement("td");
    const judged = Number(target.positive_views) + Number(target.negative_views);
    coverageCell.textContent = `${judged}/${target.total_views}${target.partial_coverage ? "（不完整）" : ""}`;
    row.appendChild(coverageCell);

    const reasonCell = document.createElement("td");
    reasonCell.textContent = target.reasons?.length ? target.reasons.join("; ") : "—";
    row.appendChild(reasonCell);

    wsTargetTbody.appendChild(row);
  }
}

function renderFrameDetail(detail) {
  currentFrameDetail = detail;
  if (!detail) {
    byId("ws-frame-title").textContent = "未选择帧";
    byId("ws-frame-meta").textContent = "";
    renderBboxViewer(wsBboxContainer, null);
    renderTargetTable(null);
    return;
  }

  byId("ws-frame-title").textContent = `帧 #${detail.frame_id} · ${detail.file_name}`;
  byId("ws-frame-meta").textContent =
    `落盘尺寸: ${detail.width}x${detail.height} | 目标时刻: ${detail.target_t_ms} ms | ` +
    `实测 PTS: ${formatPtsMs(detail.actual_pts_ms)} | 推理状态: ${detail.inference_status} | ` +
    `修订: v${detail.result_revision}`;

  renderBboxViewer(wsBboxContainer, detail, {
    showFiltered: wsShowFiltered.checked,
  });
  renderTargetTable(detail);
}

async function loadFrameDetail(taskId, frameId) {
  selectedFrameId = frameId;
  for (const btn of wsFrameList.querySelectorAll(".frame-item-btn")) {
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
    renderFrameDetail(detail);
  } catch (error) {
    renderNotice("ws-error-notice", error.message);
  }
}

function renderFrameList(taskId, frames) {
  wsFrameList.replaceChildren();
  byId("ws-frame-count").textContent = `${frames.length} 帧`;
  if (!frames.length) {
    const item = document.createElement("li");
    item.className = "muted-note";
    item.textContent = "该任务暂无保留帧。";
    wsFrameList.appendChild(item);
    renderFrameDetail(null);
    return;
  }

  const stillExists = frames.some((frame) => frame.frame_id === selectedFrameId);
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

    const title = document.createElement("span");
    title.textContent = `#${frame.frame_id} · ${frame.file_name}`;
    btn.appendChild(title);

    const sub = document.createElement("span");
    sub.className = "frame-item-sub";
    sub.textContent =
      `${frame.inference_status} · 命中 ${frame.hit_target_count} · ${formatPtsMs(frame.actual_pts_ms)}`;
    btn.appendChild(sub);

    btn.addEventListener("click", () => loadFrameDetail(taskId, frame.frame_id));
    li.appendChild(btn);
    wsFrameList.appendChild(li);
  }

  loadFrameDetail(taskId, nextFrameId);
}

async function loadSelectedTask() {
  renderNotice("ws-error-notice", "");
  if (!selectedTaskId) {
    renderWorkspaceMonitor(null);
    renderFrameList("", []);
    return;
  }
  try {
    const [monitor, framePayload] = await Promise.all([
      apiFetch(`/api/tasks/${encodeURIComponent(selectedTaskId)}/monitor`),
      apiFetch(`/api/tasks/${encodeURIComponent(selectedTaskId)}/frames`),
    ]);
    renderWorkspaceMonitor(monitor);
    renderFrameList(selectedTaskId, framePayload.items ?? []);
  } catch (error) {
    renderNotice("ws-error-notice", error.message);
  }
}

async function loadWorkspaceTasks() {
  renderNotice("ws-error-notice", "");
  try {
    const data = await apiFetch("/api/tasks");
    const items = Array.isArray(data.items) ? data.items : [];
    wsTaskSelect.replaceChildren();
    if (!items.length) {
      const opt = document.createElement("option");
      opt.value = "";
      opt.textContent = "暂无任务";
      wsTaskSelect.appendChild(opt);
      selectedTaskId = null;
      selectedFrameId = null;
      await loadSelectedTask();
      return;
    }

    const found = items.some((item) => item.task_id === selectedTaskId);
    if (!found) {
      selectedTaskId = items[0].task_id;
      selectedFrameId = null;
    }

    for (const item of items) {
      const opt = document.createElement("option");
      opt.value = item.task_id;
      opt.textContent = `${item.name} [${item.status}]`;
      if (item.task_id === selectedTaskId) {
        opt.selected = true;
      }
      wsTaskSelect.appendChild(opt);
    }

    await loadSelectedTask();
  } catch (error) {
    renderNotice("ws-error-notice", error.message);
  }
}

async function runTaskAction(action) {
  if (!selectedTaskId) {
    return;
  }
  renderNotice("ws-error-notice", "");
  try {
    await apiFetch(`/api/tasks/${encodeURIComponent(selectedTaskId)}/${action}`, {
      method: "POST",
    });
    await loadWorkspaceTasks();
  } catch (error) {
    renderNotice("ws-error-notice", error.message);
  }
}

wsTaskSelect.addEventListener("change", () => {
  selectedTaskId = wsTaskSelect.value || null;
  selectedFrameId = null;
  loadSelectedTask();
});
wsRefreshButton.addEventListener("click", () => loadWorkspaceTasks());
wsStartButton.addEventListener("click", () => runTaskAction("start"));
wsPauseButton.addEventListener("click", () => runTaskAction("pause"));
wsResumeButton.addEventListener("click", () => runTaskAction("resume"));
wsRetryButton.addEventListener("click", () => runTaskAction("retry-failed"));
wsCancelButton.addEventListener("click", () => runTaskAction("cancel"));
wsShowFiltered.addEventListener("change", () => {
  if (currentFrameDetail) {
    renderBboxViewer(wsBboxContainer, currentFrameDetail, {
      showFiltered: wsShowFiltered.checked,
    });
  }
});

shutdownButton.addEventListener("click", () => {
  shutdownDialog.returnValue = "cancel";
  shutdownDialog.showModal();
});

shutdownDialog.addEventListener("close", async () => {
  if (shutdownDialog.returnValue !== "confirm" || !serviceRunning || shutdownPending) {
    return;
  }
  shutdownPending = true;
  shutdownButton.disabled = true;
  shutdownStatus.textContent = "正在提交停服请求";
  try {
    await apiFetch("/api/system/shutdown", {
      method: "POST",
      signal: AbortSignal.timeout(15000),
    });
    shutdownAccepted = true;
    shutdownStatus.textContent = "停服请求已受理";
    setConnection("stopping", "正在停止");
  } catch (error) {
    shutdownStatus.textContent = error.message;
  } finally {
    shutdownPending = false;
    shutdownButton.disabled = !serviceRunning || shutdownAccepted;
  }
});

window.addEventListener("hashchange", renderPage);
renderPage();
pollStatus();
