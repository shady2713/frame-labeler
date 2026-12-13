import { apiFetch as defaultApiFetch } from "../api.js";

const DIR_PICKER_STYLE_ID = "fl-dir-picker-styles";

function ensureDirPickerStyles() {
  if (document.getElementById(DIR_PICKER_STYLE_ID)) {
    return;
  }
  const style = document.createElement("style");
  style.id = DIR_PICKER_STYLE_ID;
  style.textContent = [
    ".fl-dir-picker {",
    "  border: 1px solid var(--line, #e2e8f0);",
    "  border-radius: var(--radius-md, 12px);",
    "  background: var(--paper, #fff);",
    "  overflow: hidden;",
    "}",
    ".fl-dir-picker-bar {",
    "  display: flex;",
    "  flex-wrap: wrap;",
    "  align-items: center;",
    "  justify-content: space-between;",
    "  gap: 0.5rem;",
    "  padding: 0.62rem 0.88rem;",
    "  border-bottom: 1px solid var(--line, #e2e8f0);",
    "  background: var(--surface-subtle, #f8fafc);",
    "}",
    ".fl-dir-picker-actions {",
    "  display: flex;",
    "  flex-wrap: wrap;",
    "  gap: 0.42rem;",
    "}",
    ".fl-dir-picker-actions button {",
    "  padding: 0.3rem 0.65rem;",
    "  font-size: 0.81rem;",
    "}",
    ".fl-dir-picker-body {",
    "  max-height: 24rem;",
    "  overflow-y: auto;",
    "  padding: 0.5rem 0.65rem;",
    "}",
    ".fl-tree-list {",
    "  list-style: none;",
    "  margin: 0;",
    "  padding: 0;",
    "  display: grid;",
    "  gap: 0.2rem;",
    "}",
    ".fl-tree-children {",
    "  margin: 0.2rem 0 0.2rem 1.25rem;",
    "  padding-left: 0.65rem;",
    "  border-left: 1px solid var(--line, #e2e8f0);",
    "}",
    ".fl-tree-row {",
    "  display: flex;",
    "  align-items: center;",
    "  gap: 0.45rem;",
    "  padding: 0.3rem 0.45rem;",
    "  border-radius: var(--radius-sm, 8px);",
    "  transition: background-color 120ms ease;",
    "}",
    ".fl-tree-row:hover {",
    "  background: var(--surface-hover, #f1f5f9);",
    "}",
    ".fl-tree-toggle {",
    "  width: 1.5rem;",
    "  height: 1.5rem;",
    "  padding: 0;",
    "  display: inline-flex;",
    "  align-items: center;",
    "  justify-content: center;",
    "  font-size: 0.82rem;",
    "  line-height: 1;",
    "  flex-shrink: 0;",
    "  border-color: var(--line, #e2e8f0);",
    "  box-shadow: none;",
    "}",
    ".fl-tree-spacer {",
    "  width: 1.5rem;",
    "  flex-shrink: 0;",
    "}",
    ".fl-tree-label {",
    "  display: inline-flex;",
    "  align-items: center;",
    "  gap: 0.45rem;",
    "  flex: 1;",
    "  min-width: 0;",
    "  cursor: pointer;",
    "}",
    ".fl-tree-name {",
    "  overflow-wrap: anywhere;",
    "  font-size: 0.87rem;",
    "  color: var(--ink, #0f172a);",
    "}",
    ".fl-tree-tag {",
    "  display: inline-flex;",
    "  align-items: center;",
    "  padding: 1px 6px;",
    "  border-radius: var(--radius-xs, 3px);",
    "  font-size: 11px;",
    "  font-weight: 500;",
    "  background: var(--surface-subtle, #f5f5f6);",
    "  color: var(--ink-secondary, #52525b);",
    "  border: 1px solid var(--line, #e4e4e7);",
    "  flex-shrink: 0;",
    "}",
    ".fl-tree-meta {",
    "  color: var(--muted, #64748b);",
    "  font-size: 0.78rem;",
    "  font-variant-numeric: tabular-nums;",
    "  flex-shrink: 0;",
    "}",
    ".fl-dir-picker-error {",
    "  display: grid;",
    "  gap: 0.5rem;",
    "  justify-items: start;",
    "}",
  ].join("\n");
  document.head.appendChild(style);
}

function isDescendantPath(candidate, parentDir) {
  if (candidate === parentDir) {
    return false;
  }
  if (parentDir === "/") {
    return candidate.startsWith("/") && candidate.length > 1;
  }
  return candidate.startsWith(`${parentDir}/`);
}

function formatFileSize(bytes) {
  const value = Number(bytes || 0);
  if (value >= 1024 * 1024 * 1024) {
    return `${(value / (1024 * 1024 * 1024)).toFixed(2)} GB`;
  }
  if (value >= 1024 * 1024) {
    return `${(value / (1024 * 1024)).toFixed(1)} MB`;
  }
  if (value >= 1024) {
    return `${(value / 1024).toFixed(1)} KB`;
  }
  return `${value} B`;
}

export function createDirPicker(options = {}) {
  ensureDirPickerStyles();
  const fetchFn = options.apiFetch ?? defaultApiFetch;
  const onSelectionChange =
    typeof options.onSelectionChange === "function" ? options.onSelectionChange : null;
  const onReload =
    typeof options.onReload === "function" ? options.onReload : null;

  const selectedDirs = new Set();
  const selectedFiles = new Set();
  const expanded = new Set();
  const loadingDirs = new Set();
  const nodeCache = new Map();
  const parentMap = new Map();
  let rootItems = [];
  let loadError = "";
  let destroyed = false;
  let reloadSeq = 0;

  const element = document.createElement("div");
  element.className = "fl-dir-picker";

  const bar = document.createElement("div");
  bar.className = "fl-dir-picker-bar";

  const summaryEl = document.createElement("span");
  summaryEl.className = "muted-note";
  summaryEl.textContent = "已选 0 项";
  bar.appendChild(summaryEl);

  const actions = document.createElement("div");
  actions.className = "fl-dir-picker-actions";

  const refreshBtn = document.createElement("button");
  refreshBtn.type = "button";
  refreshBtn.textContent = "刷新目录";
  actions.appendChild(refreshBtn);

  const clearBtn = document.createElement("button");
  clearBtn.type = "button";
  clearBtn.textContent = "清空已选";
  actions.appendChild(clearBtn);

  bar.appendChild(actions);
  element.appendChild(bar);

  const body = document.createElement("div");
  body.className = "fl-dir-picker-body";
  element.appendChild(body);

  function isViaParentChain(candidate, ancestorDir) {
    let cursor = parentMap.get(candidate);
    const visited = new Set([candidate]);
    while (cursor && !visited.has(cursor)) {
      if (cursor === ancestorDir) {
        return true;
      }
      visited.add(cursor);
      cursor = parentMap.get(cursor);
    }
    return false;
  }

  function isPathUnder(candidate, ancestorDir) {
    return isDescendantPath(candidate, ancestorDir) || isViaParentChain(candidate, ancestorDir);
  }

  function isCoveredBySelectedAncestor(targetPath) {
    for (const dirPath of selectedDirs) {
      if (isPathUnder(targetPath, dirPath)) {
        return true;
      }
    }
    return false;
  }

  function findSelectedAncestor(targetPath) {
    for (const dirPath of selectedDirs) {
      if (isPathUnder(targetPath, dirPath)) {
        return dirPath;
      }
    }
    return null;
  }

  function hasSelectedDescendant(dirPath) {
    for (const item of selectedDirs) {
      if (isPathUnder(item, dirPath)) {
        return true;
      }
    }
    for (const item of selectedFiles) {
      if (isPathUnder(item, dirPath)) {
        return true;
      }
    }
    return false;
  }

  function getSelectedPaths() {
    return [...selectedDirs, ...selectedFiles].sort();
  }

  function emitSelection() {
    const paths = getSelectedPaths();
    summaryEl.textContent = `已选 ${paths.length} 项（${selectedDirs.size} 个目录，${selectedFiles.size} 个视频）`;
    if (onSelectionChange) {
      onSelectionChange(paths);
    }
  }

  function removeDescendantsOf(dirPath) {
    for (const item of [...selectedDirs]) {
      if (isPathUnder(item, dirPath)) {
        selectedDirs.delete(item);
      }
    }
    for (const item of [...selectedFiles]) {
      if (isPathUnder(item, dirPath)) {
        selectedFiles.delete(item);
      }
    }
  }

  function buildLoadedChain(ancestorDir, excludedPath) {
    const chain = [];
    let cursor = excludedPath;
    const visited = new Set();
    while (cursor && cursor !== ancestorDir && !visited.has(cursor)) {
      visited.add(cursor);
      chain.push(cursor);
      cursor = parentMap.get(cursor);
    }
    if (cursor !== ancestorDir) {
      return null;
    }
    chain.reverse();
    let currentDir = ancestorDir;
    for (const nextStep of chain) {
      const cached = nodeCache.get(currentDir);
      if (!cached || cached.error) {
        return null;
      }
      currentDir = nextStep;
    }
    return chain;
  }

  function applySplitWithChain(ancestorDir, chain) {
    selectedDirs.delete(ancestorDir);
    let currentDir = ancestorDir;
    for (const nextStep of chain) {
      const cached = nodeCache.get(currentDir);
      if (!cached || cached.error) {
        break;
      }
      for (const sub of cached.directories) {
        if (sub.path !== nextStep) {
          selectedDirs.add(sub.path);
        }
      }
      for (const vid of cached.videos) {
        if (vid.path !== nextStep) {
          selectedFiles.add(vid.path);
        }
      }
      currentDir = nextStep;
    }
  }

  async function splitAncestorExcludingAsync(ancestorDir, excludedPath) {
    const existingChain = buildLoadedChain(ancestorDir, excludedPath);
    if (existingChain) {
      applySplitWithChain(ancestorDir, existingChain);
      return true;
    }
    if (!isDescendantPath(excludedPath, ancestorDir)) {
      return false;
    }
    const rel =
      ancestorDir === "/"
        ? excludedPath.slice(1)
        : excludedPath.slice(ancestorDir.length + 1);
    const parts = rel.split("/").filter(Boolean);
    const seq = reloadSeq;
    let currentDir = ancestorDir;
    for (let idx = 0; idx < parts.length; idx += 1) {
      const cached = nodeCache.get(currentDir);
      if (!cached || cached.error) {
        await loadDirectory(currentDir);
        if (destroyed || seq !== reloadSeq) {
          return false;
        }
      }
      const nextStep = currentDir === "/" ? `/${parts[idx]}` : `${currentDir}/${parts[idx]}`;
      const refreshed = nodeCache.get(currentDir);
      if (!refreshed || refreshed.error) {
        return false;
      }
      if (idx < parts.length - 1) {
        currentDir = nextStep;
      }
    }
    const loadedChain = buildLoadedChain(ancestorDir, excludedPath);
    if (!loadedChain || !selectedDirs.has(ancestorDir)) {
      return false;
    }
    applySplitWithChain(ancestorDir, loadedChain);
    return true;
  }

  async function toggleDirectory(dirPath, checked) {
    if (checked) {
      if (!isCoveredBySelectedAncestor(dirPath)) {
        selectedDirs.add(dirPath);
        removeDescendantsOf(dirPath);
      }
    } else if (selectedDirs.has(dirPath)) {
      selectedDirs.delete(dirPath);
      removeDescendantsOf(dirPath);
    } else {
      const ancestor = findSelectedAncestor(dirPath);
      if (ancestor) {
        const splitOk = await splitAncestorExcludingAsync(ancestor, dirPath);
        if (!splitOk) {
          renderTree();
          return;
        }
      }
      removeDescendantsOf(dirPath);
    }
    renderTree();
    emitSelection();
  }

  async function toggleFile(filePath, checked) {
    if (checked) {
      if (!isCoveredBySelectedAncestor(filePath)) {
        selectedFiles.add(filePath);
      }
    } else if (selectedFiles.has(filePath)) {
      selectedFiles.delete(filePath);
    } else {
      const ancestor = findSelectedAncestor(filePath);
      if (ancestor) {
        const splitOk = await splitAncestorExcludingAsync(ancestor, filePath);
        if (!splitOk) {
          renderTree();
          return;
        }
      }
    }
    renderTree();
    emitSelection();
  }

  async function loadDirectory(dirPath) {
    if (loadingDirs.has(dirPath)) {
      return;
    }
    const seq = reloadSeq;
    loadingDirs.add(dirPath);
    renderTree();
    try {
      const data = await fetchFn(`/api/fs/browse?path=${encodeURIComponent(dirPath)}`);
      if (destroyed || seq !== reloadSeq) {
        return;
      }
      const directories = Array.isArray(data.directories) ? data.directories : [];
      const videos = Array.isArray(data.videos) ? data.videos : [];
      for (const sub of directories) {
        parentMap.set(sub.path, dirPath);
      }
      for (const vid of videos) {
        parentMap.set(vid.path, dirPath);
      }
      nodeCache.set(dirPath, { directories, videos, error: "" });
    } catch (error) {
      if (destroyed || seq !== reloadSeq) {
        return;
      }
      nodeCache.set(dirPath, {
        directories: [],
        videos: [],
        error: error.message || "目录读取失败",
      });
    } finally {
      if (seq === reloadSeq) {
        loadingDirs.delete(dirPath);
        if (!destroyed) {
          renderTree();
        }
      }
    }
  }

  function renderDirectoryNode(dirInfo) {
    const li = document.createElement("li");
    const row = document.createElement("div");
    row.className = "fl-tree-row";

    const isExpanded = expanded.has(dirInfo.path);
    const isLoading = loadingDirs.has(dirInfo.path);
    const canExpand =
      dirInfo.exists !== false &&
      (dirInfo.has_subdirs || dirInfo.video_count > 0 || dirInfo.recursive_video_count > 0);

    if (canExpand) {
      const toggleBtn = document.createElement("button");
      toggleBtn.type = "button";
      toggleBtn.className = "fl-tree-toggle";
      toggleBtn.setAttribute("aria-expanded", String(isExpanded));
      toggleBtn.setAttribute("aria-label", isExpanded ? "收起目录" : "展开目录");
      toggleBtn.textContent = isLoading ? "..." : isExpanded ? "-" : "+";
      toggleBtn.addEventListener("click", async () => {
        if (expanded.has(dirInfo.path)) {
          expanded.delete(dirInfo.path);
          renderTree();
        } else {
          expanded.add(dirInfo.path);
          const cached = nodeCache.get(dirInfo.path);
          if (!cached || cached.error) {
            await loadDirectory(dirInfo.path);
          } else {
            renderTree();
          }
        }
      });
      row.appendChild(toggleBtn);
    } else {
      const spacer = document.createElement("span");
      spacer.className = "fl-tree-spacer";
      row.appendChild(spacer);
    }

    const label = document.createElement("label");
    label.className = "fl-tree-label";

    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    const isChecked = selectedDirs.has(dirInfo.path) || isCoveredBySelectedAncestor(dirInfo.path);
    checkbox.checked = isChecked;
    checkbox.indeterminate = !isChecked && hasSelectedDescendant(dirInfo.path);
    checkbox.disabled = dirInfo.exists === false;
    checkbox.addEventListener("change", () => {
      toggleDirectory(dirInfo.path, checkbox.checked);
    });
    label.appendChild(checkbox);

    const tag = document.createElement("span");
    tag.className = "fl-tree-tag";
    tag.textContent = "目录";
    label.appendChild(tag);

    const name = document.createElement("span");
    name.className = "fl-tree-name";
    name.textContent = dirInfo.path === dirInfo.name ? dirInfo.path : dirInfo.name;
    name.title = dirInfo.path;
    label.appendChild(name);

    row.appendChild(label);

    const meta = document.createElement("span");
    meta.className = "fl-tree-meta";
    if (dirInfo.exists === false) {
      meta.textContent = "目录不存在";
    } else {
      const rec = Number(dirInfo.recursive_video_count ?? dirInfo.video_count ?? 0);
      meta.textContent = `共 ${rec} 个视频`;
    }
    row.appendChild(meta);

    li.appendChild(row);

    if (isExpanded) {
      const childBox = document.createElement("div");
      childBox.className = "fl-tree-children";

      if (isLoading) {
        const loading = document.createElement("p");
        loading.className = "muted-note";
        loading.textContent = "正在加载目录内容...";
        childBox.appendChild(loading);
      } else {
        const cached = nodeCache.get(dirInfo.path);
        if (cached?.error) {
          const errEl = document.createElement("p");
          errEl.className = "notice";
          errEl.textContent = cached.error;
          childBox.appendChild(errEl);
        } else if (cached && (cached.directories.length || cached.videos.length)) {
          const list = document.createElement("ul");
          list.className = "fl-tree-list";
          for (const sub of cached.directories) {
            list.appendChild(renderDirectoryNode(sub));
          }
          for (const vid of cached.videos) {
            list.appendChild(renderVideoNode(vid));
          }
          childBox.appendChild(list);
        } else {
          const empty = document.createElement("p");
          empty.className = "muted-note";
          empty.textContent = "此目录下无子目录或支持的视频文件。";
          childBox.appendChild(empty);
        }
      }
      li.appendChild(childBox);
    }

    return li;
  }

  function renderVideoNode(videoInfo) {
    const li = document.createElement("li");
    const row = document.createElement("div");
    row.className = "fl-tree-row";

    const spacer = document.createElement("span");
    spacer.className = "fl-tree-spacer";
    row.appendChild(spacer);

    const label = document.createElement("label");
    label.className = "fl-tree-label";

    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.checked =
      selectedFiles.has(videoInfo.path) || isCoveredBySelectedAncestor(videoInfo.path);
    checkbox.addEventListener("change", () => {
      toggleFile(videoInfo.path, checkbox.checked);
    });
    label.appendChild(checkbox);

    const tag = document.createElement("span");
    tag.className = "fl-tree-tag";
    tag.textContent = (videoInfo.extension || "视频").replace(/^\./, "").toUpperCase();
    label.appendChild(tag);

    const name = document.createElement("span");
    name.className = "fl-tree-name";
    name.textContent = videoInfo.name;
    name.title = videoInfo.path;
    label.appendChild(name);

    row.appendChild(label);

    const meta = document.createElement("span");
    meta.className = "fl-tree-meta";
    meta.textContent = formatFileSize(videoInfo.size_bytes);
    row.appendChild(meta);

    li.appendChild(row);
    return li;
  }

  function renderTree() {
    body.replaceChildren();
    if (loadError) {
      const errWrap = document.createElement("div");
      errWrap.className = "fl-dir-picker-error";
      const notice = document.createElement("p");
      notice.className = "notice";
      notice.textContent = loadError;
      const retryBtn = document.createElement("button");
      retryBtn.type = "button";
      retryBtn.textContent = "重试读取目录";
      retryBtn.addEventListener("click", () => {
        reload();
      });
      errWrap.appendChild(notice);
      errWrap.appendChild(retryBtn);
      body.appendChild(errWrap);
      return;
    }
    if (!rootItems.length) {
      const empty = document.createElement("p");
      empty.className = "muted-note";
      empty.textContent = "尚未配置允许浏览的视频根目录。";
      body.appendChild(empty);
      return;
    }

    const list = document.createElement("ul");
    list.className = "fl-tree-list";
    for (const rootItem of rootItems) {
      list.appendChild(renderDirectoryNode({ ...rootItem, name: rootItem.path }));
    }
    body.appendChild(list);
  }

  function pruneSelectionsOutsideValidRoots() {
    const validRoots = rootItems
      .filter((r) => r && r.exists !== false && r.is_dir !== false && typeof r.path === "string")
      .map((r) => r.path);
    let changed = false;
    const isUnderAnyValidRoot = (itemPath) =>
      validRoots.some((rootPath) => itemPath === rootPath || isDescendantPath(itemPath, rootPath));
    for (const dirPath of [...selectedDirs]) {
      if (!isUnderAnyValidRoot(dirPath)) {
        selectedDirs.delete(dirPath);
        changed = true;
      }
    }
    for (const filePath of [...selectedFiles]) {
      if (!isUnderAnyValidRoot(filePath)) {
        selectedFiles.delete(filePath);
        changed = true;
      }
    }
    return changed;
  }

  async function reload() {
    const seq = ++reloadSeq;
    loadError = "";
    loadingDirs.clear();

    body.replaceChildren();
    const loading = document.createElement("p");
    loading.className = "muted-note";
    loading.textContent = "正在读取允许的视频根目录...";
    body.appendChild(loading);

    try {
      const data = await fetchFn("/api/fs/browse");
      if (destroyed || seq !== reloadSeq) {
        return false;
      }
      nodeCache.clear();
      parentMap.clear();
      expanded.clear();
      loadingDirs.clear();
      rootItems = Array.isArray(data.roots) ? data.roots : [];
      const pruned = pruneSelectionsOutsideValidRoots();
      renderTree();
      if (pruned) {
        emitSelection();
      }
      if (onReload) {
        onReload(rootItems);
      }
      return true;
    } catch (error) {
      if (destroyed || seq !== reloadSeq) {
        return false;
      }
      loadError = error?.message || "无法读取允许的视频根目录";
      renderTree();
      return false;
    }
  }

  function setSelectedPaths(paths) {
    selectedDirs.clear();
    selectedFiles.clear();
    if (Array.isArray(paths)) {
      for (const raw of paths) {
        const value = String(raw || "").trim();
        if (!value) {
          continue;
        }
        if (/\.(mp4|mov|mkv|avi|webm|m4v)$/i.test(value)) {
          selectedFiles.add(value);
        } else {
          selectedDirs.add(value);
        }
      }
    }
    renderTree();
    emitSelection();
  }

  function clearSelection() {
    selectedDirs.clear();
    selectedFiles.clear();
    renderTree();
    emitSelection();
  }

  refreshBtn.addEventListener("click", () => {
    reload();
  });
  clearBtn.addEventListener("click", () => {
    clearSelection();
  });

  if (Array.isArray(options.initialSelected) && options.initialSelected.length) {
    setSelectedPaths(options.initialSelected);
  }

  reload();

  return {
    element,
    reload,
    getSelectedPaths,
    setSelectedPaths,
    clearSelection,
    destroy() {
      destroyed = true;
    },
  };
}
