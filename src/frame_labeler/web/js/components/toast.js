const TOAST_STYLE_ID = "fl-toast-styles";
const TOAST_REGION_ID = "fl-toast-region";
const MAX_VISIBLE_TOASTS = 3;
const activeToastDismissers = [];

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
    "  align-items: flex-start;",
    "  justify-content: space-between;",
    "  gap: 0.75rem;",
    "  padding: 0.75rem 0.95rem;",
    "  border: 1px solid var(--line, #d7dfd7);",
    "  border-left-width: 4px;",
    "  border-radius: 0.5rem;",
    "  background: var(--paper, #fff);",
    "  color: #192a26;",
    "  box-shadow: 0 8px 24px rgba(16, 35, 28, 0.14);",
    "  font-size: 0.9rem;",
    "  overflow-wrap: anywhere;",
    "}",
    ".fl-toast[data-type='info'] { border-left-color: #24654e; }",
    ".fl-toast[data-type='success'] { border-left-color: #1e7e57; background: #f2fbf6; }",
    ".fl-toast[data-type='warning'] { border-left-color: #b87314; background: #fff9eb; }",
    ".fl-toast[data-type='error'] { border-left-color: #9c3027; background: #fdf2f0; color: #6e1f19; }",
    ".fl-toast-text { flex: 1; }",
    ".fl-toast-close {",
    "  padding: 0.15rem 0.45rem;",
    "  font-size: 0.8rem;",
    "  line-height: 1.3;",
    "  flex-shrink: 0;",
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
