import { apiFetch } from "./api.js";

const byId = (id) => document.getElementById(id);
const navLinks = [...document.querySelectorAll("nav a")];
const pageTitle = byId("page-title");
const connection = byId("connection");
const shutdownButton = byId("shutdown-button");
const shutdownDialog = byId("shutdown-dialog");
const shutdownStatus = byId("shutdown-status");
const diskFormat = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 2 });

let shutdownPending = false;
let shutdownAccepted = false;
let serviceRunning = false;
let servicePid = null;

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
  byId("settings-panel").hidden = !showSettings;
  byId("placeholder-panel").hidden = showSettings;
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
  renderNotice("recovery-notice", paused?.length
    ? `服务重启后已暂停 ${paused.length} 个任务。请在任务操作开放后手动继续。`
    : "");
  renderNotice("missing-notice", status.missing_frames
    ? `${status.missing_frames} 张保留帧缺失或损坏，已从处理范围移除。`
    : "");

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
    await apiFetch("/api/system/shutdown", { method: "POST", signal: AbortSignal.timeout(15000) });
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
