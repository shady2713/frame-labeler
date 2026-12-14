import { apiFetch, apiFetchStream, subscribeEvents } from "./api.js";
import { confirmDialog, showToast } from "./components/toast.js";
import { mount as mountPlayground } from "./pages/playground.js";
import { mount as mountSettings } from "./pages/settings.js";
import { mount as mountTargets } from "./pages/targets.js";
import { mount as mountTasks } from "./pages/tasks.js";
import { mount as mountWorkspace } from "./pages/workspace.js";

const byId = (id) => document.getElementById(id);
const navLinks = [...document.querySelectorAll("nav a")];
const pageTitle = byId("page-title");
const connection = byId("connection");
const sidebarCollapseBtn = byId("sidebar-collapse-btn");
const SIDEBAR_STORAGE_KEY = "fl.sidebar.collapsed";
const diskFormat = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 2 });

function applySidebarCollapsed(collapsed) {
  const isCollapsed = Boolean(collapsed);
  document.body.classList.toggle("sidebar-collapsed", isCollapsed);
  if (sidebarCollapseBtn) {
    sidebarCollapseBtn.setAttribute("aria-expanded", String(!isCollapsed));
    const label = isCollapsed ? "展开侧边栏" : "收起侧边栏";
    sidebarCollapseBtn.setAttribute("aria-label", label);
    sidebarCollapseBtn.title = label;
    const textEl = sidebarCollapseBtn.querySelector(".collapse-label");
    if (textEl) {
      textEl.textContent = label;
    }
  }
}

if (sidebarCollapseBtn) {
  try {
    applySidebarCollapsed(window.localStorage.getItem(SIDEBAR_STORAGE_KEY) === "1");
  } catch {
    applySidebarCollapsed(false);
  }
  sidebarCollapseBtn.addEventListener("click", () => {
    const next = !document.body.classList.contains("sidebar-collapsed");
    applySidebarCollapsed(next);
    try {
      window.localStorage.setItem(SIDEBAR_STORAGE_KEY, next ? "1" : "0");
    } catch {
      // Ignore storage errors in private mode
    }
  });
}

const settingsPanel = byId("settings-panel");
const targetsPanel = byId("targets-panel");
const playgroundPanel = byId("playground-panel");
const tasksPanel = byId("tasks-panel");
const workspacePanel = byId("workspace-panel");

let shutdownObserved = false;
let servicePid = null;

let settingsController = null;
let targetsController = null;
let playgroundController = null;
let tasksController = null;
let workspaceController = null;
let pendingWorkspaceTaskId = null;

const toastBridge = { showToast, confirmDialog };

function openWorkspace(taskId = null) {
  pendingWorkspaceTaskId = taskId || null;
  if (window.location.hash !== "#workspace") {
    window.location.hash = "#workspace";
  } else {
    renderPage();
  }
}

function openSettings() {
  if (window.location.hash !== "#settings") {
    window.location.hash = "#settings";
  } else {
    renderPage();
  }
}

const pageContext = {
  apiFetch,
  apiFetchStream,
  subscribeEvents,
  showToast,
  confirmDialog,
  toast: toastBridge,
  openWorkspace,
  openSettings,
};

function renderPage() {
  const selectedLink = navLinks.find((link) => link.hash === window.location.hash) ?? navLinks[0];
  for (const link of navLinks) {
    if (link === selectedLink) {
      link.setAttribute("aria-current", "page");
    } else {
      link.removeAttribute("aria-current");
    }
  }
  const title = (selectedLink.querySelector(".nav-label")?.textContent ?? selectedLink.textContent).trim();
  pageTitle.textContent = title;
  document.title = `${title} · frame-labeler`;

  const hash = selectedLink.hash;
  const showSettings = hash === "#settings";
  const showTargets = hash === "#targets";
  const showPlayground = hash === "#playground";
  const showTasks = hash === "#tasks";
  const showWorkspace = hash === "#workspace";

  settingsPanel.hidden = !showSettings;
  targetsPanel.hidden = !showTargets;
  playgroundPanel.hidden = !showPlayground;
  tasksPanel.hidden = !showTasks;
  workspacePanel.hidden = !showWorkspace;

  if (!showSettings && settingsController?.pausePolling) {
    settingsController.pausePolling();
  }
  if (!showWorkspace && workspaceController?.pauseStream) {
    workspaceController.pauseStream();
  }

  if (showSettings) {
    if (!settingsController) {
      settingsController = mountSettings(settingsPanel, pageContext);
    } else {
      settingsController.resumePolling?.();
      settingsController.refresh();
    }
  } else if (showTargets) {
    if (!targetsController) {
      targetsController = mountTargets(targetsPanel, pageContext);
    } else {
      targetsController.refresh();
    }
  } else if (showPlayground) {
    if (!playgroundController) {
      playgroundController = mountPlayground(playgroundPanel, pageContext);
    } else {
      playgroundController.refresh();
    }
  } else if (showTasks) {
    if (!tasksController) {
      tasksController = mountTasks(tasksPanel, pageContext);
    } else {
      tasksController.refresh();
    }
  } else if (showWorkspace) {
    const requestedTaskId = pendingWorkspaceTaskId;
    pendingWorkspaceTaskId = null;
    if (!workspaceController) {
      workspaceController = mountWorkspace(workspacePanel, {
        ...pageContext,
        initialTaskId: requestedTaskId,
      });
    } else {
      workspaceController.resumeStream?.(false);
      workspaceController.refresh(requestedTaskId);
    }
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
}

function renderStatus(status) {
  if (servicePid !== null && servicePid !== status.pid) {
    shutdownObserved = false;
  }
  servicePid = status.pid;
  if (status.status === "shutting_down") {
    shutdownObserved = true;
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
    setConnection("offline", shutdownObserved ? "服务已停止" : "服务连接中断");
  }
  window.setTimeout(pollStatus, 3000);
}

window.addEventListener("hashchange", renderPage);
window.addEventListener("popstate", renderPage);
renderPage();
pollStatus();
