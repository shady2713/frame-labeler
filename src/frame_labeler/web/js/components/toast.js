const TOAST_STYLE_ID = "fl-toast-styles";
const TOAST_REGION_ID = "fl-toast-region";
const MAX_VISIBLE_TOASTS = 3;
const SVG_NS = "http://www.w3.org/2000/svg";
const activeToastDismissers = [];

function createToastIcon(type) {
  if (typeof document.createElementNS !== "function") {
    return null;
  }
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("class", "fl-toast-icon");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("fill", "none");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "2");
  svg.setAttribute("stroke-linecap", "round");
  svg.setAttribute("stroke-linejoin", "round");
  svg.setAttribute("aria-hidden", "true");

  const paths = {
    success: ["M20 6 9 17l-5-5"],
    error: ["M12 9v4", "M12 17h.01", "M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"],
    warning: ["M12 9v4", "M12 17h.01", "M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"],
    info: ["M12 16v-4", "M12 8h.01"],
  };
  if (type === "info") {
    const circle = document.createElementNS(SVG_NS, "circle");
    circle.setAttribute("cx", "12");
    circle.setAttribute("cy", "12");
    circle.setAttribute("r", "9");
    svg.appendChild(circle);
  }
  for (const d of paths[type] || paths.info) {
    const path = document.createElementNS(SVG_NS, "path");
    path.setAttribute("d", d);
    svg.appendChild(path);
  }
  return svg;
}

function ensureToastStyles() {
  if (document.getElementById(TOAST_STYLE_ID)) {
    return;
  }
  const style = document.createElement("style");
  style.id = TOAST_STYLE_ID;
  style.textContent = [
    ".fl-toast-region {",
    "  position: fixed;",
    "  left: 50%;",
    "  top: 0.7rem;",
    "  transform: translateX(-50%);",
    "  z-index: 9999;",
    "  display: grid;",
    "  gap: 0.45rem;",
    "  width: min(26rem, calc(100vw - 2rem));",
    "  pointer-events: none;",
    "}",
    ".fl-toast {",
    "  pointer-events: auto;",
    "  display: flex;",
    "  align-items: center;",
    "  justify-content: space-between;",
    "  gap: 0.65rem;",
    "  padding: 0.64rem 0.88rem;",
    "  border: 1px solid var(--line, #e2e8f0);",
    "  border-radius: var(--radius-md, 12px);",
    "  background: rgba(255, 255, 255, 0.96);",
    "  backdrop-filter: blur(8px);",
    "  color: var(--ink, #0f172a);",
    "  box-shadow: var(--shadow-md, 0 12px 28px -6px rgba(15, 23, 42, 0.14));",
    "  font-size: 0.86rem;",
    "  line-height: 1.4;",
    "  overflow-wrap: anywhere;",
    "  animation: fl-toast-in 180ms cubic-bezier(0.22, 1, 0.36, 1);",
    "}",
    "@keyframes fl-toast-in {",
    "  from { opacity: 0; transform: translateY(-6px) scale(0.985); }",
    "  to { opacity: 1; transform: translateY(0) scale(1); }",
    "}",
    ".fl-toast-icon { width: 1rem; height: 1rem; flex-shrink: 0; }",
    ".fl-toast[data-type='info'] { border-color: var(--line-strong, #d4d4d8); background: var(--paper, #ffffff); color: var(--ink, #18181b); }",
    ".fl-toast[data-type='info'] .fl-toast-icon { color: var(--ink-secondary, #52525b); }",
    ".fl-toast[data-type='success'] { border-color: var(--ok-border, #bbf7d0); background: var(--paper, #ffffff); color: var(--ink, #18181b); }",
    ".fl-toast[data-type='success'] .fl-toast-icon { color: var(--ok, #16a34a); }",
    ".fl-toast[data-type='warning'] { border-color: var(--warn-border, #fde68a); background: var(--paper, #ffffff); color: var(--ink, #18181b); }",
    ".fl-toast[data-type='warning'] .fl-toast-icon { color: var(--warn, #d97706); }",
    ".fl-toast[data-type='error'] { border-color: var(--danger-border, #fecaca); background: var(--paper, #ffffff); color: var(--danger-ink, #b91c1c); }",
    ".fl-toast[data-type='error'] .fl-toast-icon { color: var(--danger, #dc2626); }",
    ".fl-toast-text { flex: 1; font-weight: 520; }",
    ".fl-toast-close {",
    "  height: 24px;",
    "  padding: 0 8px;",
    "  font-size: 12px;",
    "  line-height: 1;",
    "  flex-shrink: 0;",
    "  border-color: transparent;",
    "  background: rgba(29, 33, 41, 0.06);",
    "  color: inherit;",
    "}",
  ].join("\n");
  document.head.appendChild(style);
}

function getToastRegion() {
  ensureToastStyles();
  let region = document.getElementById(TOAST_REGION_ID);
  if (!region) {
    region = document.createElement("div");
    region.id = TOAST_REGION_ID;
    region.className = "fl-toast-region";
    region.setAttribute("role", "status");
    region.setAttribute("aria-live", "polite");
    document.body.appendChild(region);
  }
  return region;
}

export function showToast(message, type = "info", options = {}) {
  const normalizedType = ["info", "success", "warning", "error"].includes(type) ? type : "info";
  const durationMs =
    typeof options.durationMs === "number"
      ? options.durationMs
      : normalizedType === "error"
        ? 5500
        : 3200;

  const region = getToastRegion();
  while (activeToastDismissers.length >= MAX_VISIBLE_TOASTS) {
    const oldest = activeToastDismissers.shift();
    if (typeof oldest === "function") {
      oldest();
    }
  }

  const item = document.createElement("div");
  item.className = "fl-toast";
  item.dataset.type = normalizedType;
  item.setAttribute("role", normalizedType === "error" ? "alert" : "status");

  const icon = createToastIcon(normalizedType);
  if (icon) {
    item.appendChild(icon);
  }
  const text = document.createElement("span");
  text.className = "fl-toast-text";
  text.textContent = String(message ?? "");
  item.appendChild(text);

  let timerId = null;
  let dismissed = false;
  const dismiss = () => {
    if (dismissed) {
      return;
    }
    dismissed = true;
    const idx = activeToastDismissers.indexOf(dismiss);
    if (idx >= 0) {
      activeToastDismissers.splice(idx, 1);
    }
    if (timerId !== null) {
      window.clearTimeout(timerId);
      timerId = null;
    }
    item.remove();
  };

  const closeBtn = document.createElement("button");
  closeBtn.type = "button";
  closeBtn.className = "fl-toast-close";
  closeBtn.textContent = "关闭";
  closeBtn.addEventListener("click", dismiss);
  item.appendChild(closeBtn);

  activeToastDismissers.push(dismiss);
  region.appendChild(item);

  if (durationMs > 0) {
    timerId = window.setTimeout(dismiss, durationMs);
  }

  return dismiss;
}

export function confirmDialog(title, message, confirmLabel = "确认", options = {}) {
  ensureToastStyles();
  const cancelLabel = options.cancelLabel ?? "取消";
  const isDanger = Boolean(options.danger);

  return new Promise((resolve) => {
    const dialog = document.createElement("dialog");
    const uid = `fl-confirm-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const titleId = `${uid}-title`;
    const descId = `${uid}-desc`;
    dialog.setAttribute("aria-labelledby", titleId);
    dialog.setAttribute("aria-describedby", descId);

    const heading = document.createElement("h2");
    heading.id = titleId;
    heading.textContent = String(title ?? "请确认");
    dialog.appendChild(heading);

    const desc = document.createElement("p");
    desc.id = descId;
    desc.textContent = String(message ?? "");
    dialog.appendChild(desc);

    const form = document.createElement("form");
    form.method = "dialog";
    form.className = "dialog-actions";

    const cancelBtn = document.createElement("button");
    cancelBtn.type = "submit";
    cancelBtn.value = "cancel";
    cancelBtn.textContent = String(cancelLabel);
    cancelBtn.autofocus = true;
    form.appendChild(cancelBtn);

    const confirmBtn = document.createElement("button");
    confirmBtn.type = "submit";
    confirmBtn.value = "confirm";
    if (isDanger) {
      confirmBtn.className = "danger";
    }
    confirmBtn.textContent = String(confirmLabel);
    form.appendChild(confirmBtn);

    dialog.appendChild(form);
    document.body.appendChild(dialog);

    let settled = false;
    const finish = (confirmed) => {
      if (settled) {
        return;
      }
      settled = true;
      dialog.remove();
      resolve(confirmed);
    };

    dialog.addEventListener("cancel", (event) => {
      event.preventDefault();
      dialog.close("cancel");
    });

    dialog.addEventListener("close", () => {
      finish(dialog.returnValue === "confirm");
    });

    if (typeof dialog.showModal === "function") {
      dialog.returnValue = "cancel";
      dialog.showModal();
    } else {
      dialog.setAttribute("open", "open");
      cancelBtn.addEventListener("click", (event) => {
        event.preventDefault();
        finish(false);
      });
      confirmBtn.addEventListener("click", (event) => {
        event.preventDefault();
        finish(true);
      });
    }
  });
}
