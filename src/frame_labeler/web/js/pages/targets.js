import { apiFetch as defaultApiFetch } from "../api.js";

const DEFAULT_GROUP_NAME = "默认分组";
const STYLE_ELEMENT_ID = "fl-targets-styles";
const MAX_PREVIEW_SAMPLE_ROWS = 50;

const CONFLICT_REASON_LABELS = {
  DUPLICATE_IN_DB: "库内已存在同名目标",
  DUPLICATE_IN_FILE: "导入文件内重复",
};

const ERROR_REASON_LABELS = {
  EMPTY_NAME: "目标名称为空",
  RESERVED_NAME: "目标名称不能使用导出保留列名",
  INVALID_NAME_CHARACTERS: "目标名称含非法控制字符",
  NAME_TOO_LONG: "目标名称超过长度限制",
  INVALID_GROUP_CHARACTERS: "分组名称含非法控制字符",
  GROUP_NAME_TOO_LONG: "分组名称超过长度限制",
  INVALID_DESCRIPTION_CHARACTERS: "目标描述含非法空字符",
  DESCRIPTION_TOO_LONG: "目标描述超过长度限制",
  INVALID_ARCHIVED: "归档状态字段值无效",
  UNKNOWN_HEADER_COLUMN: "表头包含未识别的扩展列",
  DUPLICATE_HEADER_COLUMN: "表头包含重复列",
  MISSING_NAME_COLUMN: "表头缺少必需的目标名称列 (name)",
  EXTRA_COLUMNS: "数据行包含超出表头列数的未映射数据",
  MALFORMED_LINE: "行格式无法解析",
};

const SCOPED_STYLES = `
.targets-page {
  display: grid;
  gap: 1rem;
}

.targets-header-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 0.45rem 0.85rem;
}

.targets-primary-btn {
  border-color: var(--accent);
  background: var(--accent);
  color: #fff;
}

.targets-primary-btn:hover:enabled {
  background: #1d533f;
}

.targets-filter-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.65rem 1rem;
  padding-top: 0.85rem;
  border-top: 1px solid var(--line);
}

.targets-search-wrap {
  flex: 1 1 18rem;
  display: flex;
  align-items: center;
  gap: 0.45rem;
  min-width: 0;
}

.targets-input,
.targets-textarea {
  width: 100%;
  padding: 0.52rem 0.72rem;
  border: 1px solid var(--line);
  border-radius: 0.42rem;
  background: var(--paper);
  color: inherit;
  font: inherit;
}

.targets-input:focus-visible,
.targets-textarea:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: 2px;
}

.targets-textarea {
  min-height: 7.5rem;
  resize: vertical;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 0.86rem;
}

.targets-layout {
  display: grid;
  grid-template-columns: 15rem minmax(0, 1fr);
  gap: 1.25rem;
  padding-top: 1rem;
  border-top: 1px solid var(--line);
}

.targets-group-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 0.35rem;
  max-height: 38rem;
  overflow-y: auto;
}

.targets-group-btn {
  width: 100%;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.5rem;
  text-align: left;
  padding: 0.52rem 0.7rem;
  font-weight: 500;
}

.targets-group-btn[aria-current="true"] {
  border-color: var(--accent);
  background: #eaf4ef;
  font-weight: 650;
}

.targets-group-label {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.targets-group-count {
  flex: none;
  font-size: 0.8rem;
  color: var(--muted);
  font-variant-numeric: tabular-nums;
}

.targets-table-scroll {
  max-height: 38rem;
  overflow: auto;
  border: 1px solid var(--line);
  border-radius: 0.55rem;
}

.targets-table-scroll .data-table {
  margin-top: 0;
}

.targets-table-scroll thead th {
  position: sticky;
  top: 0;
  background: #f7f9f6;
  border-top: none;
  border-bottom: 1px solid var(--line);
  z-index: 1;
}

.targets-name-cell {
  display: grid;
  gap: 0.15rem;
}

.targets-name-main {
  font-weight: 600;
  overflow-wrap: anywhere;
}

.targets-id-meta {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 0.76rem;
  color: var(--muted);
}

.targets-desc-cell {
  max-width: 24rem;
  overflow-wrap: anywhere;
  color: var(--muted);
}

.targets-row-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 0.4rem;
  white-space: nowrap;
}

.targets-row-actions button {
  padding: 0.3rem 0.62rem;
  font-size: 0.84rem;
}

.targets-row-archived {
  background: #fafbf9;
}

.targets-row-archived .targets-name-main {
  color: var(--muted);
}

.targets-status-pill {
  display: inline-block;
  padding: 0.12rem 0.48rem;
  border-radius: 0.35rem;
  font-size: 0.8rem;
  font-weight: 600;
  white-space: nowrap;
}

.targets-status-pill[data-state="active"] {
  background: #dff3e8;
  color: #16593f;
}

.targets-status-pill[data-state="archived"] {
  background: #eef2ef;
  color: #506158;
}

.targets-notice-error {
  border-color: #dfb4af;
  background: #fdf2f0;
  color: #7d241c;
}

.targets-notice-success {
  border-color: #b4d8c6;
  background: #eef8f2;
  color: #16593f;
}

.targets-dialog {
  width: min(34rem, calc(100% - 2rem));
}

.targets-import-dialog {
  width: min(50rem, calc(100% - 2rem));
}

.targets-form {
  display: grid;
  gap: 0.9rem;
  margin-top: 1rem;
}

.targets-field {
  display: grid;
  gap: 0.32rem;
}

.targets-field label,
.targets-field-label {
  font-size: 0.88rem;
  font-weight: 600;
  color: var(--muted);
}

.targets-field-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 0.75rem;
}

.targets-preview-box {
  display: grid;
  gap: 0.75rem;
  padding: 0.9rem;
  border: 1px solid var(--line);
  border-radius: 0.55rem;
  background: #f9fbf8;
}

.targets-preview-stats {
  display: grid;
  grid-template-columns: repeat(5, minmax(0, 1fr));
  gap: 0.5rem;
}

.targets-stat-card {
  padding: 0.5rem 0.65rem;
  border: 1px solid var(--line);
  border-radius: 0.42rem;
  background: var(--paper);
}

.targets-stat-label {
  font-size: 0.78rem;
  color: var(--muted);
}

.targets-stat-value {
  font-size: 1.08rem;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
}

.targets-preview-scroll {
  max-height: 12.5rem;
  overflow: auto;
  border: 1px solid var(--line);
  border-radius: 0.42rem;
  background: var(--paper);
}

.targets-preview-scroll .data-table {
  margin-top: 0;
  font-size: 0.84rem;
}

.targets-preview-heading {
  font-size: 0.88rem;
  font-weight: 650;
}

@media (max-width: 900px) {
  .targets-layout {
    grid-template-columns: minmax(0, 1fr);
  }

  .targets-group-list {
    display: flex;
    flex-wrap: wrap;
    max-height: none;
  }

  .targets-group-btn {
    width: auto;
  }

  .targets-preview-stats {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
}

@media (max-width: 600px) {
  .targets-field-grid {
    grid-template-columns: minmax(0, 1fr);
  }

  .targets-preview-stats {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
`;

function ensureScopedStyles() {
  if (typeof document === "undefined") {
    return;
  }
  if (document.getElementById(STYLE_ELEMENT_ID)) {
    return;
  }
  const style = document.createElement("style");
  style.id = STYLE_ELEMENT_ID;
  style.textContent = SCOPED_STYLES;
  (document.head ?? document.documentElement).appendChild(style);
}

function createEl(tag, options = {}) {
  const el = document.createElement(tag);
  if (options.className) {
    el.className = options.className;
  }
  if (options.text !== undefined) {
    el.textContent = options.text;
  }
  if (options.attrs) {
    for (const [key, value] of Object.entries(options.attrs)) {
      if (value !== undefined && value !== null) {
        el.setAttribute(key, String(value));
      }
    }
  }
  return el;
}

function buildToastBridge(toastOption, setInlineNotice) {
  return (message, type = "info") => {
    setInlineNotice(message, type);
    if (typeof toastOption === "function") {
      toastOption(message, type);
    } else if (toastOption && typeof toastOption.showToast === "function") {
      toastOption.showToast(message, type);
    }
  };
}

function formatConflictReason(reason) {
  return CONFLICT_REASON_LABELS[reason] ?? String(reason ?? "未知冲突");
}

function formatErrorReason(reason) {
  return ERROR_REASON_LABELS[reason] ?? String(reason ?? "格式错误");
}

export function filterTargetsLocally(items, { groupName = "", query = "" } = {}) {
  const activeGroup = groupName.trim();
  const needle = query.trim().toLowerCase();
  if (!activeGroup && !needle) {
    return items;
  }
  return items.filter((item) => {
    if (activeGroup && item.group_name !== activeGroup) {
      return false;
    }
    if (needle) {
      const nameMatch = String(item.name ?? "").toLowerCase().includes(needle);
      const descMatch = String(item.description ?? "").toLowerCase().includes(needle);
      if (!nameMatch && !descMatch) {
        return false;
      }
    }
    return true;
  });
}

let mountInstanceCounter = 0;

export function mount(container, ctx = {}) {
  ensureScopedStyles();

  const apiFetch = ctx.apiFetch ?? defaultApiFetch;
  const abortController = new AbortController();
  const { signal } = abortController;
  const idPrefix = `fl-targets-${++mountInstanceCounter}`;
  let loadSeq = 0;

  const state = {
    allItems: [],
    groups: [],
    selectedGroup: "",
    searchQuery: "",
    includeArchived: false,
    loading: false,
    editingTarget: null,
    importPreview: null,
    importBusy: false,
  };
  let importSeq = 0;
  let editDialogSeq = 0;
  const busyTargetIds = new Set();

  container.replaceChildren();

  const panel = createEl("section", {
    className: "panel targets-page",
    attrs: { "aria-labelledby": `${idPrefix}-heading` },
  });

  // Top toolbar
  const toolbar = createEl("div", { className: "workspace-toolbar" });
  const headingWrap = createEl("div", { className: "targets-header-meta" });
  const heading = createEl("h2", {
    text: "目标对象库",
    attrs: { id: `${idPrefix}-heading` },
  });
  const countSummary = createEl("span", {
    className: "muted-note",
    text: "正在加载...",
  });
  headingWrap.append(heading, countSummary);

  const actions = createEl("div", { className: "workspace-controls" });
  const addButton = createEl("button", {
    className: "targets-primary-btn",
    text: "新增目标",
    attrs: { type: "button" },
  });
  const importButton = createEl("button", {
    text: "批量导入 CSV/TXT",
    attrs: { type: "button" },
  });
  const exportButton = createEl("button", {
    text: "导出 CSV",
    attrs: { type: "button" },
  });
  const refreshButton = createEl("button", {
    text: "刷新",
    attrs: { type: "button" },
  });
  actions.append(addButton, importButton, exportButton, refreshButton);
  toolbar.append(headingWrap, actions);

  // Inline feedback notice
  const noticeEl = createEl("p", {
    className: "notice",
    attrs: { role: "status", "aria-live": "polite", hidden: "" },
  });

  function setInlineNotice(message, type = "info") {
    noticeEl.textContent = message || "";
    noticeEl.hidden = !message;
    noticeEl.className = "notice";
    if (type === "error") {
      noticeEl.classList.add("targets-notice-error");
    } else if (type === "success") {
      noticeEl.classList.add("targets-notice-success");
    }
  }

  const notify = buildToastBridge(ctx.toast, setInlineNotice);

  // Filter bar
  const filterBar = createEl("div", { className: "targets-filter-bar" });
  const searchWrap = createEl("div", { className: "targets-search-wrap" });
  const searchInput = createEl("input", {
    className: "targets-input",
    attrs: {
      type: "search",
      placeholder: "即时搜索目标名称或外观描述 / 英文别名...",
      "aria-label": "搜索目标名称或描述",
    },
  });
  const clearSearchBtn = createEl("button", {
    text: "清除",
    attrs: { type: "button", hidden: "" },
  });
  searchWrap.append(searchInput, clearSearchBtn);

  const archivedLabel = createEl("label", { className: "checkbox-label" });
  const archivedCheckbox = createEl("input", { attrs: { type: "checkbox" } });
  const archivedText = createEl("span", { text: "显示已归档目标" });
  archivedLabel.append(archivedCheckbox, archivedText);

  filterBar.append(searchWrap, archivedLabel);

  // Main 2-column grid (Group sidebar + Table)
  const layout = createEl("div", { className: "targets-layout" });

  const groupSidebar = createEl("aside", { attrs: { "aria-label": "目标分组筛选" } });
  const groupBar = createEl("div", { className: "section-bar" });
  groupBar.append(createEl("h3", { text: "业务分组" }));
  const groupList = createEl("ul", { className: "targets-group-list" });
  groupSidebar.append(groupBar, groupList);

  const tablePane = createEl("div");
  const tableBar = createEl("div", { className: "section-bar" });
  const tableTitle = createEl("h3", { text: "全部分组" });
  const visibleCount = createEl("span", { className: "muted-note", text: "0 项" });
  tableBar.append(tableTitle, visibleCount);

  const tableScroll = createEl("div", { className: "targets-table-scroll" });
  const table = createEl("table", { className: "data-table" });
  const thead = createEl("thead");
  const headRow = createEl("tr");
  for (const label of ["目标名称", "业务分组", "外观描述 / 别名", "状态", "操作"]) {
    headRow.appendChild(createEl("th", { text: label }));
  }
  thead.appendChild(headRow);
  const tbody = createEl("tbody");
  table.append(thead, tbody);
  tableScroll.appendChild(table);
  tablePane.append(tableBar, tableScroll);

  layout.append(groupSidebar, tablePane);

  // Create / Edit Target Dialog
  const editDialog = createEl("dialog", {
    className: "targets-dialog",
    attrs: { "aria-labelledby": `${idPrefix}-edit-title` },
  });
  const editTitle = createEl("h2", {
    text: "新增目标",
    attrs: { id: `${idPrefix}-edit-title` },
  });
  const editIdHint = createEl("p", {
    className: "muted-note targets-id-meta",
    attrs: { hidden: "" },
  });
  const editError = createEl("p", {
    className: "notice targets-notice-error",
    attrs: { role: "alert", hidden: "" },
  });

  const editForm = createEl("form", { className: "targets-form" });

  const nameField = createEl("div", { className: "targets-field" });
  nameField.appendChild(
    createEl("label", { text: "目标名称（全局唯一）", attrs: { for: `${idPrefix}-name` } })
  );
  const nameInput = createEl("input", {
    className: "targets-input",
    attrs: {
      id: `${idPrefix}-name`,
      type: "text",
      required: "",
      maxlength: "200",
      placeholder: "例如：挖掘机",
    },
  });
  nameField.appendChild(nameInput);

  const groupField = createEl("div", { className: "targets-field" });
  groupField.appendChild(
    createEl("label", { text: "业务分组", attrs: { for: `${idPrefix}-group` } })
  );
  const groupDatalist = createEl("datalist", { attrs: { id: `${idPrefix}-group-list` } });
  const groupInput = createEl("input", {
    className: "targets-input",
    attrs: {
      id: `${idPrefix}-group`,
      type: "text",
      list: `${idPrefix}-group-list`,
      maxlength: "100",
      placeholder: `留空则归入“${DEFAULT_GROUP_NAME}”`,
    },
  });
  groupField.append(groupInput, groupDatalist);

  const descField = createEl("div", { className: "targets-field" });
  descField.appendChild(
    createEl("label", { text: "外观描述 / 英文别名（可选）", attrs: { for: `${idPrefix}-desc` } })
  );
  const descInput = createEl("input", {
    className: "targets-input",
    attrs: {
      id: `${idPrefix}-desc`,
      type: "text",
      maxlength: "1000",
      placeholder: "例如：excavator, yellow crawler digger",
    },
  });
  descField.appendChild(descInput);

  const editActions = createEl("div", { className: "dialog-actions" });
  const editCancelBtn = createEl("button", { text: "取消", attrs: { type: "button" } });
  const editSubmitBtn = createEl("button", {
    className: "targets-primary-btn",
    text: "保存",
    attrs: { type: "submit" },
  });
  editActions.append(editCancelBtn, editSubmitBtn);

  editForm.append(editError, nameField, groupField, descField, editActions);
  editDialog.append(editTitle, editIdHint, editForm);

  // Bulk Import Dialog (UTF-8 CSV / TXT + Dry-Run Preview)
  const importDialog = createEl("dialog", {
    className: "targets-import-dialog",
    attrs: { "aria-labelledby": `${idPrefix}-import-title` },
  });
  const importTitle = createEl("h2", {
    text: "批量导入目标（UTF-8 CSV / TXT）",
    attrs: { id: `${idPrefix}-import-title` },
  });
  const importHint = createEl("p", {
    className: "muted-note",
    text:
      "CSV 支持表头 name,group_name,description（兼容 UTF-8 BOM）或无表头列；TXT 支持每行一个目标（名称、制表符或逗号分隔，自动跳过空行与 # 注释行）。请先执行预览再确认写入。",
  });
  const importError = createEl("p", {
    className: "notice targets-notice-error",
    attrs: { role: "alert", hidden: "" },
  });

  const importForm = createEl("form", { className: "targets-form" });

  const fileField = createEl("div", { className: "targets-field" });
  fileField.appendChild(
    createEl("label", { text: "上传 UTF-8 CSV / TXT 文件", attrs: { for: `${idPrefix}-file` } })
  );
  const fileRow = createEl("div", { className: "targets-search-wrap" });
  const fileInput = createEl("input", {
    className: "targets-input",
    attrs: {
      id: `${idPrefix}-file`,
      type: "file",
      accept: ".csv,.txt,text/csv,text/plain",
    },
  });
  const clearFileBtn = createEl("button", {
    text: "清除文件",
    attrs: { type: "button", hidden: "" },
  });
  fileRow.append(fileInput, clearFileBtn);
  fileField.appendChild(fileRow);

  const pasteField = createEl("div", { className: "targets-field" });
  pasteField.appendChild(
    createEl("label", {
      text: "或直接粘贴文本内容（未选文件时生效）",
      attrs: { for: `${idPrefix}-text` },
    })
  );
  const pasteTextarea = createEl("textarea", {
    className: "targets-textarea",
    attrs: {
      id: `${idPrefix}-text`,
      placeholder:
        "name,group_name,description\n挖掘机,工程机械,yellow excavator\n塔吊,建筑设备,tower crane",
    },
  });
  pasteField.appendChild(pasteTextarea);

  const optionsGrid = createEl("div", { className: "targets-field-grid" });

  const formatField = createEl("div", { className: "targets-field" });
  formatField.appendChild(
    createEl("label", { text: "内容格式", attrs: { for: `${idPrefix}-format` } })
  );
  const formatSelect = createEl("select", { attrs: { id: `${idPrefix}-format` } });
  for (const [val, label] of [
    ["auto", "自动识别 (CSV / TXT)"],
    ["csv", "CSV 格式"],
    ["txt", "TXT 逐行格式"],
  ]) {
    const opt = createEl("option", { text: label, attrs: { value: val } });
    formatSelect.appendChild(opt);
  }
  formatField.appendChild(formatSelect);

  const strategyField = createEl("div", { className: "targets-field" });
  strategyField.appendChild(
    createEl("label", { text: "重名冲突策略", attrs: { for: `${idPrefix}-strategy` } })
  );
  const strategySelect = createEl("select", { attrs: { id: `${idPrefix}-strategy` } });
  for (const [val, label] of [
    ["skip", "跳过重名并报告 (skip)"],
    ["update", "更新同名的分组与描述，保留原 ID (update)"],
    ["error", "遇冲突或错误时中止整批写入 (error)"],
  ]) {
    const opt = createEl("option", { text: label, attrs: { value: val } });
    strategySelect.appendChild(opt);
  }
  strategyField.appendChild(strategySelect);
  optionsGrid.append(formatField, strategyField);

  const previewContainer = createEl("div", {
    className: "targets-preview-box",
    attrs: { hidden: "" },
  });

  const importActions = createEl("div", { className: "dialog-actions" });
  const importCloseBtn = createEl("button", { text: "关闭", attrs: { type: "button" } });
  const importPreviewBtn = createEl("button", {
    text: "预览变更",
    attrs: { type: "button" },
  });
  const importCommitBtn = createEl("button", {
    className: "targets-primary-btn",
    text: "确认导入",
    attrs: { type: "submit", disabled: "" },
  });
  importActions.append(importCloseBtn, importPreviewBtn, importCommitBtn);

  importForm.append(
    importError,
    fileField,
    pasteField,
    optionsGrid,
    previewContainer,
    importActions
  );
  importDialog.append(importTitle, importHint, importForm);

  panel.append(toolbar, noticeEl, filterBar, layout, editDialog, importDialog);
  container.appendChild(panel);

  // Rendering helpers
  function renderGroupDatalist() {
    groupDatalist.replaceChildren();
    const seen = new Set();
    const names = [DEFAULT_GROUP_NAME, ...state.groups.map((g) => g.group_name)];
    for (const name of names) {
      if (!name || seen.has(name)) {
        continue;
      }
      seen.add(name);
      groupDatalist.appendChild(createEl("option", { attrs: { value: name } }));
    }
  }

  function renderGroupsSidebar() {
    groupList.replaceChildren();
    const frag = document.createDocumentFragment();

    const totalVisibleInScope = state.allItems.length;
    const allLi = createEl("li");
    const allBtn = createEl("button", {
      className: "targets-group-btn",
      attrs: {
        type: "button",
        "data-group": "",
        "aria-current": state.selectedGroup === "" ? "true" : undefined,
      },
    });
    allBtn.append(
      createEl("span", { className: "targets-group-label", text: "全部分组" }),
      createEl("span", { className: "targets-group-count", text: String(totalVisibleInScope) })
    );
    allLi.appendChild(allBtn);
    frag.appendChild(allLi);

    for (const group of state.groups) {
      const li = createEl("li");
      const btn = createEl("button", {
        className: "targets-group-btn",
        attrs: {
          type: "button",
          "data-group": group.group_name,
          "aria-current": state.selectedGroup === group.group_name ? "true" : undefined,
          title: group.group_name,
        },
      });
      btn.append(
        createEl("span", { className: "targets-group-label", text: group.group_name }),
        createEl("span", { className: "targets-group-count", text: String(group.count) })
      );
      li.appendChild(btn);
      frag.appendChild(li);
    }

    groupList.appendChild(frag);
  }

  function renderTable() {
    const filtered = filterTargetsLocally(state.allItems, {
      groupName: state.selectedGroup,
      query: state.searchQuery,
    });

    tableTitle.textContent = state.selectedGroup ? `分组：${state.selectedGroup}` : "全部分组";
    visibleCount.textContent =
      filtered.length === state.allItems.length
        ? `共 ${filtered.length} 项`
        : `匹配 ${filtered.length} / ${state.allItems.length} 项`;

    countSummary.textContent = `共 ${state.allItems.length} 项 · ${state.groups.length} 个分组${
      state.includeArchived ? "（含已归档）" : ""
    }`;

    if (!filtered.length) {
      const emptyRow = createEl("tr");
      const cell = createEl("td", {
        className: "muted-note",
        text: state.allItems.length
          ? "当前筛选条件下没有匹配的目标。"
          : "对象库为空，可点击“新增目标”或“批量导入 CSV/TXT”快速录入。",
        attrs: { colspan: "5" },
      });
      emptyRow.appendChild(cell);
      tbody.replaceChildren(emptyRow);
      return;
    }

    const frag = document.createDocumentFragment();
    for (const item of filtered) {
      const row = createEl("tr", {
        className: item.archived ? "targets-row-archived" : "",
      });

      const nameTd = createEl("td");
      const nameBox = createEl("div", { className: "targets-name-cell" });
      nameBox.append(
        createEl("span", { className: "targets-name-main", text: item.name }),
        createEl("span", { className: "targets-id-meta", text: item.target_id })
      );
      nameTd.appendChild(nameBox);

      const groupTd = createEl("td", { text: item.group_name });
      const descTd = createEl("td", {
        className: "targets-desc-cell",
        text: item.description || "—",
      });

      const statusTd = createEl("td");
      statusTd.appendChild(
        createEl("span", {
          className: "targets-status-pill",
          text: item.archived ? "已归档" : "正常",
          attrs: { "data-state": item.archived ? "archived" : "active" },
        })
      );

      const actionsTd = createEl("td");
      const actionWrap = createEl("div", { className: "targets-row-actions" });
      actionWrap.append(
        createEl("button", {
          text: "编辑",
          attrs: {
            type: "button",
            "data-action": "edit",
            "data-target-id": item.target_id,
          },
        }),
        createEl("button", {
          className: item.archived ? "" : "danger",
          text: item.archived ? "恢复" : "归档",
          attrs: {
            type: "button",
            "data-action": "toggle-archive",
            "data-target-id": item.target_id,
            ...(busyTargetIds.has(item.target_id) ? { disabled: "" } : {}),
          },
        })
      );
      actionsTd.appendChild(actionWrap);

      row.append(nameTd, groupTd, descTd, statusTd, actionsTd);
      frag.appendChild(row);
    }

    tbody.replaceChildren(frag);
  }

  function renderAll() {
    renderGroupDatalist();
    renderGroupsSidebar();
    renderTable();
  }

  async function loadTargets() {
    const reqId = ++loadSeq;
    state.loading = true;
    refreshButton.disabled = true;
    try {
      const params = new URLSearchParams();
      if (state.includeArchived) {
        params.set("include_archived", "true");
      }
      const queryStr = params.toString();
      const data = await apiFetch(`/api/targets${queryStr ? `?${queryStr}` : ""}`);
      if (reqId !== loadSeq || signal.aborted) {
        return;
      }
      state.allItems = Array.isArray(data.items) ? data.items : [];
      state.groups = Array.isArray(data.groups) ? data.groups : [];
      if (
        state.selectedGroup &&
        !state.groups.some((group) => group.group_name === state.selectedGroup)
      ) {
        state.selectedGroup = "";
      }
      renderAll();
    } catch (error) {
      if (reqId === loadSeq && !signal.aborted) {
        notify(error.message || "加载目标对象库失败", "error");
      }
    } finally {
      if (reqId === loadSeq) {
        state.loading = false;
        refreshButton.disabled = false;
      }
    }
  }

  // Edit / Create dialog logic
  function openCreateDialog() {
    editDialogSeq += 1;
    state.editingTarget = null;
    editTitle.textContent = "新增目标";
    editIdHint.hidden = true;
    editIdHint.textContent = "";
    editError.hidden = true;
    editError.textContent = "";
    nameInput.value = "";
    groupInput.value = state.selectedGroup || DEFAULT_GROUP_NAME;
    descInput.value = "";
    editSubmitBtn.textContent = "创建";
    editSubmitBtn.disabled = false;
    editDialog.showModal();
    nameInput.focus();
  }

  function openEditDialog(target) {
    editDialogSeq += 1;
    state.editingTarget = target;
    editTitle.textContent = "编辑目标";
    editIdHint.textContent = `不可变 target_id: ${target.target_id}`;
    editIdHint.hidden = false;
    editError.hidden = true;
    editError.textContent = "";
    nameInput.value = target.name;
    groupInput.value = target.group_name;
    descInput.value = target.description || "";
    editSubmitBtn.textContent = "保存修改";
    editSubmitBtn.disabled = false;
    editDialog.showModal();
    nameInput.focus();
  }

  async function handleEditSubmit(event) {
    event.preventDefault();
    const trimmedName = nameInput.value.trim();
    if (!trimmedName) {
      editError.textContent = "目标名称不能为空。";
      editError.hidden = false;
      nameInput.focus();
      return;
    }

    const payload = {
      name: trimmedName,
      group_name: groupInput.value.trim() || DEFAULT_GROUP_NAME,
      description: descInput.value.trim(),
    };
    const editingTarget = state.editingTarget;
    const reqSeq = editDialogSeq;

    editError.hidden = true;
    editSubmitBtn.disabled = true;
    try {
      if (editingTarget) {
        const updated = await apiFetch(
          `/api/targets/${encodeURIComponent(editingTarget.target_id)}`,
          {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
          }
        );
        if (signal.aborted) {
          return;
        }
        if (reqSeq === editDialogSeq && editDialog.open) {
          editDialog.close();
        }
        await loadTargets();
        if (!signal.aborted) {
          notify(`已更新目标“${updated.name}”。`, "success");
        }
      } else {
        const created = await apiFetch("/api/targets", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        if (signal.aborted) {
          return;
        }
        if (reqSeq === editDialogSeq && editDialog.open) {
          editDialog.close();
        }
        await loadTargets();
        if (!signal.aborted) {
          notify(`已新增目标“${created.name}”（${created.target_id}）。`, "success");
        }
      }
    } catch (error) {
      if (!signal.aborted && reqSeq === editDialogSeq) {
        editError.textContent = error.message || "保存失败";
        editError.hidden = false;
      }
    } finally {
      if (!signal.aborted && reqSeq === editDialogSeq) {
        editSubmitBtn.disabled = false;
      }
    }
  }

  async function handleToggleArchive(target, triggerButton) {
    if (busyTargetIds.has(target.target_id)) {
      return;
    }
    const nextArchived = !target.archived;
    busyTargetIds.add(target.target_id);
    if (triggerButton) {
      triggerButton.disabled = true;
    }
    try {
      await apiFetch(`/api/targets/${encodeURIComponent(target.target_id)}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ archived: nextArchived }),
      });
      if (signal.aborted) {
        return;
      }
      await loadTargets();
      if (!signal.aborted) {
        notify(
          nextArchived
            ? `已归档目标“${target.name}”（历史任务快照不受影响）。`
            : `已恢复目标“${target.name}”。`,
          "success"
        );
      }
    } catch (error) {
      if (!signal.aborted) {
        notify(error.message || "更新目标归档状态失败", "error");
      }
    } finally {
      busyTargetIds.delete(target.target_id);
      if (!signal.aborted) {
        renderTable();
      }
    }
  }

  // Bulk import dialog logic
  function clearImportPreview() {
    importSeq += 1;
    state.importPreview = null;
    previewContainer.hidden = true;
    previewContainer.replaceChildren();
    importCommitBtn.disabled = true;
  }

  function openImportDialog() {
    importError.hidden = true;
    importError.textContent = "";
    fileInput.value = "";
    clearFileBtn.hidden = true;
    pasteTextarea.value = "";
    formatSelect.value = "auto";
    strategySelect.value = "skip";
    clearImportPreview();
    importDialog.showModal();
  }

  function buildPreviewTable(headers, rows) {
    const scroll = createEl("div", { className: "targets-preview-scroll" });
    const tbl = createEl("table", { className: "data-table" });
    const thRow = createEl("tr");
    for (const label of headers) {
      thRow.appendChild(createEl("th", { text: label }));
    }
    const th = createEl("thead");
    th.appendChild(thRow);

    const tb = createEl("tbody");
    const frag = document.createDocumentFragment();
    for (const cols of rows) {
      const tr = createEl("tr");
      for (const value of cols) {
        tr.appendChild(createEl("td", { text: value }));
      }
      frag.appendChild(tr);
    }
    tb.appendChild(frag);
    tbl.append(th, tb);
    scroll.appendChild(tbl);
    return scroll;
  }

  function renderImportReport(report) {
    previewContainer.replaceChildren();
    previewContainer.hidden = false;

    const statusLine = createEl("p", {
      className: "targets-preview-heading",
      text: report.dry_run
        ? `预览结果（识别格式：${String(report.format || "").toUpperCase()}，策略：${report.conflict_strategy}）`
        : report.committed
          ? "导入已提交完成"
          : "导入已中止（未写入数据库）",
    });
    previewContainer.appendChild(statusLine);

    const statsGrid = createEl("div", { className: "targets-preview-stats" });
    const stats = [
      ["总数据行", report.total_rows],
      [report.dry_run ? "预计新增" : "已新增", report.added_count],
      [report.dry_run ? "预计更新" : "已更新", report.updated_count],
      ["重名冲突", report.conflict_count],
      ["格式错误", report.error_count],
    ];
    for (const [label, value] of stats) {
      const card = createEl("div", { className: "targets-stat-card" });
      card.append(
        createEl("div", { className: "targets-stat-label", text: label }),
        createEl("div", { className: "targets-stat-value", text: String(value ?? 0) })
      );
      statsGrid.appendChild(card);
    }
    previewContainer.appendChild(statsGrid);

    if (
      report.dry_run &&
      report.conflict_strategy === "error" &&
      (report.conflict_count > 0 || report.error_count > 0)
    ) {
      previewContainer.appendChild(
        createEl("p", {
          className: "notice targets-notice-error",
          text: "当前策略为 error，存在冲突或格式错误，确认导入将不会写入任何记录。请修正文件或改用 skip / update 策略。",
        })
      );
    }

    if (Array.isArray(report.conflicts) && report.conflicts.length > 0) {
      previewContainer.appendChild(
        createEl("div", {
          className: "targets-preview-heading",
          text: `重名冲突明细（${report.conflicts.length} 条）`,
        })
      );
      const conflictRows = report.conflicts.slice(0, MAX_PREVIEW_SAMPLE_ROWS).map((item) => [
        String(item.row),
        String(item.name ?? ""),
        formatConflictReason(item.reason),
        item.existing_target_id ? String(item.existing_target_id) : "—",
      ]);
      previewContainer.appendChild(
        buildPreviewTable(["行号", "目标名称", "冲突原因", "已有 target_id"], conflictRows)
      );
      if (report.conflicts.length > MAX_PREVIEW_SAMPLE_ROWS) {
        previewContainer.appendChild(
          createEl("p", {
            className: "muted-note",
            text: `仅展示前 ${MAX_PREVIEW_SAMPLE_ROWS} 条冲突，共 ${report.conflicts.length} 条。`,
          })
        );
      }
    }

    if (Array.isArray(report.errors) && report.errors.length > 0) {
      previewContainer.appendChild(
        createEl("div", {
          className: "targets-preview-heading",
          text: `格式错误明细（${report.errors.length} 条）`,
        })
      );
      const errorRows = report.errors.slice(0, MAX_PREVIEW_SAMPLE_ROWS).map((item) => [
        String(item.row),
        item.message ? String(item.message) : formatErrorReason(item.reason),
        String(item.raw ?? ""),
      ]);
      previewContainer.appendChild(buildPreviewTable(["行号", "原因", "原始内容"], errorRows));
    }

    const changeItems = [
      ...(Array.isArray(report.added)
        ? report.added.map((item) => ({ action: "新增", ...item }))
        : []),
      ...(Array.isArray(report.updated)
        ? report.updated.map((item) => ({ action: "更新", ...item }))
        : []),
    ];
    if (changeItems.length > 0) {
      previewContainer.appendChild(
        createEl("div", {
          className: "targets-preview-heading",
          text: `${report.dry_run ? "待写入样本" : "已写入样本"}（共 ${changeItems.length} 条）`,
        })
      );
      const sampleRows = changeItems.slice(0, MAX_PREVIEW_SAMPLE_ROWS).map((item) => [
        String(item.row ?? "—"),
        item.action,
        String(item.name ?? ""),
        String(item.group_name ?? DEFAULT_GROUP_NAME),
        String(item.description || "—"),
      ]);
      previewContainer.appendChild(
        buildPreviewTable(["行号", "动作", "名称", "分组", "描述"], sampleRows)
      );
      if (changeItems.length > MAX_PREVIEW_SAMPLE_ROWS) {
        previewContainer.appendChild(
          createEl("p", {
            className: "muted-note",
            text: `仅展示前 ${MAX_PREVIEW_SAMPLE_ROWS} 条样本，共 ${changeItems.length} 条。`,
          })
        );
      }
    }
  }

  async function submitImportRequest(dryRun) {
    importError.hidden = true;
    importError.textContent = "";

    const selectedFile = fileInput.files && fileInput.files[0];
    const pastedText = pasteTextarea.value;
    if (!selectedFile && !pastedText.trim()) {
      importError.textContent = "请先选择 UTF-8 CSV/TXT 文件，或在文本框中粘贴内容。";
      importError.hidden = false;
      return null;
    }

    const strategy = strategySelect.value;
    const format = formatSelect.value;

    if (selectedFile) {
      const formData = new FormData();
      formData.append("file", selectedFile);
      formData.append("format", format);
      formData.append("conflict_strategy", strategy);
      formData.append("dry_run", dryRun ? "true" : "false");
      return apiFetch("/api/targets/import", {
        method: "POST",
        body: formData,
      });
    }

    return apiFetch("/api/targets/import", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        content: pastedText,
        format,
        conflict_strategy: strategy,
        dry_run: dryRun,
      }),
    });
  }

  function canCommitPreview(report) {
    if (!report) {
      return false;
    }
    const blockedByErrorMode =
      report.conflict_strategy === "error" &&
      (report.conflict_count > 0 || report.error_count > 0);
    const hasChanges = report.added_count > 0 || report.updated_count > 0;
    return !blockedByErrorMode && hasChanges;
  }

  async function handleImportPreview() {
    if (state.importBusy) {
      return;
    }
    const reqId = ++importSeq;
    state.importBusy = true;
    importPreviewBtn.disabled = true;
    importCommitBtn.disabled = true;
    try {
      const report = await submitImportRequest(true);
      if (signal.aborted || reqId !== importSeq) {
        return;
      }
      if (!report) {
        return;
      }
      state.importPreview = report;
      renderImportReport(report);
      importCommitBtn.disabled = !canCommitPreview(report);
    } catch (error) {
      if (signal.aborted || reqId !== importSeq) {
        return;
      }
      clearImportPreview();
      importError.textContent = error.message || "预览失败";
      importError.hidden = false;
    } finally {
      if (!signal.aborted) {
        state.importBusy = false;
        importPreviewBtn.disabled = false;
        importCommitBtn.disabled = !canCommitPreview(state.importPreview);
      }
    }
  }

  async function handleImportCommit(event) {
    event.preventDefault();
    if (state.importBusy || !state.importPreview) {
      return;
    }
    const reqId = importSeq;
    state.importBusy = true;
    importPreviewBtn.disabled = true;
    importCommitBtn.disabled = true;
    try {
      const report = await submitImportRequest(false);
      if (signal.aborted || reqId !== importSeq) {
        return;
      }
      if (!report) {
        return;
      }
      state.importPreview = null;
      renderImportReport(report);
      if (report.committed) {
        await loadTargets();
        if (!signal.aborted) {
          notify(
            `批量导入完成：新增 ${report.added_count} 条，更新 ${report.updated_count} 条，冲突 ${report.conflict_count} 条。`,
            "success"
          );
        }
      } else {
        const errCnt = Number(report.error_count ?? 0);
        const confCnt = Number(report.conflict_count ?? 0);
        notify(
          `批量导入未提交：检测到 ${confCnt} 条冲突，${errCnt} 条格式/表头错误。`,
          "error"
        );
      }
    } catch (error) {
      if (!signal.aborted && reqId === importSeq) {
        importError.textContent = error.message || "提交导入失败";
        importError.hidden = false;
      }
    } finally {
      if (!signal.aborted) {
        state.importBusy = false;
        importPreviewBtn.disabled = false;
        importCommitBtn.disabled = !canCommitPreview(state.importPreview);
      }
    }
  }

  // Export CSV download
  async function handleExportCsv() {
    exportButton.disabled = true;
    try {
      const query = state.includeArchived ? "?include_archived=true" : "";
      const url = new URL(`/api/targets/export${query}`, window.location.href);
      if (url.origin !== window.location.origin) {
        throw new TypeError("导出请求必须使用当前页面的来源");
      }
      const response = await fetch(url, {
        cache: "no-store",
        mode: "same-origin",
        headers: { "X-Requested-With": "frame-labeler" },
      });
      if (signal.aborted) {
        return;
      }
      if (!response.ok) {
        const body = await response.json().catch(() => null);
        throw new Error(body?.message ?? `导出失败（${response.status}）`);
      }
      const blob = await response.blob();
      if (signal.aborted) {
        return;
      }
      const objectUrl = URL.createObjectURL(blob);
      const link = createEl("a", {
        attrs: { href: objectUrl, download: "targets.csv" },
      });
      document.body.appendChild(link);
      link.click();
      link.remove();
      window.setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
      notify("已开始下载 targets.csv。", "success");
    } catch (error) {
      if (!signal.aborted) {
        notify(error.message || "导出 CSV 失败", "error");
      }
    } finally {
      if (!signal.aborted) {
        exportButton.disabled = false;
      }
    }
  }

  // Wire events (all bound to AbortController signal for clean destroy)
  addButton.addEventListener("click", openCreateDialog, { signal });
  importButton.addEventListener("click", openImportDialog, { signal });
  exportButton.addEventListener("click", handleExportCsv, { signal });
  refreshButton.addEventListener("click", () => loadTargets(), { signal });

  searchInput.addEventListener(
    "input",
    () => {
      state.searchQuery = searchInput.value;
      clearSearchBtn.hidden = !state.searchQuery;
      renderTable();
    },
    { signal }
  );

  clearSearchBtn.addEventListener(
    "click",
    () => {
      searchInput.value = "";
      state.searchQuery = "";
      clearSearchBtn.hidden = true;
      renderTable();
      searchInput.focus();
    },
    { signal }
  );

  archivedCheckbox.addEventListener(
    "change",
    () => {
      state.includeArchived = archivedCheckbox.checked;
      loadTargets();
    },
    { signal }
  );

  groupList.addEventListener(
    "click",
    (event) => {
      const button = event.target.closest("button[data-group]");
      if (!button) {
        return;
      }
      state.selectedGroup = button.dataset.group ?? "";
      renderGroupsSidebar();
      renderTable();
    },
    { signal }
  );

  tbody.addEventListener(
    "click",
    (event) => {
      const button = event.target.closest("button[data-action]");
      if (!button) {
        return;
      }
      const targetId = button.dataset.targetId;
      const target = state.allItems.find((item) => item.target_id === targetId);
      if (!target) {
        return;
      }
      if (button.dataset.action === "edit") {
        openEditDialog(target);
      } else if (button.dataset.action === "toggle-archive") {
        handleToggleArchive(target, button);
      }
    },
    { signal }
  );

  editCancelBtn.addEventListener("click", () => editDialog.close(), { signal });
  editDialog.addEventListener("close", () => {
    editDialogSeq += 1;
  }, { signal });
  editForm.addEventListener("submit", handleEditSubmit, { signal });

  importCloseBtn.addEventListener("click", () => importDialog.close(), { signal });
  importDialog.addEventListener("close", clearImportPreview, { signal });
  importPreviewBtn.addEventListener("click", handleImportPreview, { signal });
  importForm.addEventListener("submit", handleImportCommit, { signal });

  fileInput.addEventListener(
    "change",
    () => {
      clearFileBtn.hidden = !(fileInput.files && fileInput.files.length > 0);
      clearImportPreview();
    },
    { signal }
  );
  clearFileBtn.addEventListener(
    "click",
    () => {
      fileInput.value = "";
      clearFileBtn.hidden = true;
      clearImportPreview();
    },
    { signal }
  );
  pasteTextarea.addEventListener("input", clearImportPreview, { signal });
  formatSelect.addEventListener("change", clearImportPreview, { signal });
  strategySelect.addEventListener("change", clearImportPreview, { signal });

  loadTargets();

  return {
    refresh: loadTargets,
    destroy() {
      abortController.abort();
      container.replaceChildren();
    },
  };
}
