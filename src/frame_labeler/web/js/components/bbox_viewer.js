const SVG_NS = "http://www.w3.org/2000/svg";

const TARGET_PALETTE = [
  "#165dff",
  "#00b42a",
  "#ff7d00",
  "#722ed1",
  "#f53f3f",
  "#0fc6c2",
  "#f5319d",
  "#9fdb1d",
];

export function colorForTarget(targetId) {
  let hash = 0;
  const text = String(targetId ?? "");
  for (let i = 0; i < text.length; i += 1) {
    hash = (hash * 31 + text.charCodeAt(i)) >>> 0;
  }
  return TARGET_PALETTE[hash % TARGET_PALETTE.length];
}

export function formatPtsMs(actualPtsMs) {
  if (actualPtsMs === null || actualPtsMs === undefined) {
    return "PTS 未知";
  }
  const sec = (Number(actualPtsMs) / 1000).toFixed(2);
  return `${actualPtsMs} ms (${sec} s)`;
}

export function formatTargetLabel(targetSummary) {
  if (targetSummary.status === "PRESENT") {
    return "1";
  }
  if (targetSummary.status === "ABSENT") {
    return "0";
  }
  return "空 (UNJUDGED)";
}

const INFERENCE_STATUS_LABEL_MAP = {
  COMPLETE: "推理完成",
  PARTIAL_FAILED: "部分失败",
  RUNNING: "推理中",
  PENDING: "待推理",
};

const TARGET_PRIMARY_LABEL_MAP = {
  PRESENT: "命中",
  ABSENT: "未命中",
  UNJUDGED: "未判定",
};

export function formatInferenceStatusLabel(status) {
  const key = String(status || "").toUpperCase();
  if (Object.prototype.hasOwnProperty.call(INFERENCE_STATUS_LABEL_MAP, key)) {
    return INFERENCE_STATUS_LABEL_MAP[key];
  }
  return status ? String(status) : "未知";
}

export function formatTargetPrimaryLabel(status) {
  const raw =
    status && typeof status === "object" ? status.status : status;
  const key = String(raw || "").toUpperCase();
  return TARGET_PRIMARY_LABEL_MAP[key] || "未判定";
}

export function formatFrameHitSummary(frame) {
  if (!frame || typeof frame !== "object") {
    return "待推理";
  }
  const hitCount = Number(frame.hit_target_count || 0);
  const validBoxCount = Array.isArray(frame.valid_detections)
    ? frame.valid_detections.length
    : Array.isArray(frame.detections)
      ? frame.detections.filter(
          (d) =>
            (d.filtered_reason === null || d.filtered_reason === undefined) &&
            (d.suppressed_by === null || d.suppressed_by === undefined)
        ).length
      : 0;
  if (hitCount > 0) {
    return `命中 ${hitCount} 类 · 有效框 ${validBoxCount}`;
  }
  const infStatus = String(frame.inference_status || "").toUpperCase();
  if (infStatus === "PENDING") {
    return "待推理";
  }
  if (infStatus === "RUNNING") {
    return "推理中（待判定）";
  }
  const targets = Array.isArray(frame.targets) ? frame.targets : [];
  const hasUnjudgedTarget = targets.some(
    (t) => String(t?.status || "").toUpperCase() === "UNJUDGED"
  );
  if (
    Boolean(frame.has_partial_coverage) ||
    String(frame.coverage_status || "").toUpperCase() === "INCOMPLETE" ||
    infStatus === "PARTIAL_FAILED" ||
    hasUnjudgedTarget
  ) {
    return "未判定（覆盖不足）";
  }
  return "模型未命中（全阴性）";
}

function createSvgElement(tag, attrs = {}) {
  const el = document.createElementNS(SVG_NS, tag);
  for (const [key, value] of Object.entries(attrs)) {
    el.setAttribute(key, String(value));
  }
  return el;
}

export function renderBboxOverlayIntoSvg(svg, width, height, detections = [], options = {}) {
  if (!svg) {
    return;
  }
  svg.replaceChildren();
  const safeW = Number(width || 0);
  const safeH = Number(height || 0);
  if (safeW <= 0 || safeH <= 0) {
    return;
  }
  svg.setAttribute("viewBox", `0 0 ${safeW} ${safeH}`);
  svg.setAttribute("preserveAspectRatio", "xMidYMid meet");
  svg.setAttribute("aria-label", `检测框叠加层 (${safeW}x${safeH})`);

  const showFiltered = Boolean(options.showFiltered);
  const highlightTargetId = options.highlightTargetId ?? null;
  const onlyTargetId = options.onlyTargetId ?? null;
  const strokeWidth = Math.max(1.5, Math.min(safeW, safeH) * 0.0035);
  const fontSize = Math.max(12, Math.min(safeW, safeH) * 0.024);

  const items = Array.isArray(detections) ? detections : [];
  for (const det of items) {
    const isFiltered = det.filtered_reason !== null && det.filtered_reason !== undefined;
    const isSuppressed = det.suppressed_by !== null && det.suppressed_by !== undefined;
    if (isSuppressed) {
      continue;
    }
    if (isFiltered && !showFiltered) {
      continue;
    }
    if (
      onlyTargetId !== null &&
      String(det.target_id) !== String(onlyTargetId) &&
      String(det.target_name || "") !== String(onlyTargetId)
    ) {
      continue;
    }
    const w = Number(det.w || 0);
    const h = Number(det.h || 0);
    if (w <= 0 || h <= 0) {
      continue;
    }

    const x = Number(det.x || 0);
    const y = Number(det.y || 0);
    const color = isFiltered ? "#94a3b8" : colorForTarget(det.target_id);
    const isHighlighted =
      highlightTargetId !== null &&
      (String(det.target_id) === String(highlightTargetId) ||
        String(det.target_name || "") === String(highlightTargetId));
    const isDimmed = highlightTargetId !== null && !isHighlighted;
    const rawOpacity =
      det.opacity !== undefined &&
      det.opacity !== null &&
      typeof det.opacity !== "boolean" &&
      String(det.opacity).trim() !== ""
        ? Number(det.opacity)
        : 1;
    const baseOpacity = Number.isFinite(rawOpacity)
      ? Math.max(0, Math.min(1, rawOpacity))
      : 1;
    const groupOpacity = isDimmed
      ? Number((baseOpacity * 0.24).toFixed(3))
      : baseOpacity === 1
        ? "1"
        : baseOpacity.toFixed(3);

    const group = createSvgElement("g", {
      class: isFiltered ? "bbox-item bbox-filtered" : "bbox-item bbox-valid",
      opacity: groupOpacity,
    });

    const rectAttrs = {
      x,
      y,
      width: w,
      height: h,
      rx: Math.max(1, strokeWidth * 0.6),
      fill: isFiltered ? "rgba(148, 163, 184, 0.14)" : color,
      "fill-opacity": isFiltered ? "1" : isHighlighted ? "0.14" : "0.05",
      stroke: color,
      "stroke-width": isHighlighted ? strokeWidth * 1.35 : strokeWidth,
    };
    if (isFiltered) {
      rectAttrs["stroke-dasharray"] = `${strokeWidth * 3} ${strokeWidth * 2}`;
    }
    group.appendChild(createSvgElement("rect", rectAttrs));

    const labelParts = [String(det.target_name || det.target_id)];
    if (det.confidence !== null && det.confidence !== undefined) {
      labelParts.push(Number(det.confidence).toFixed(2));
    }
    if (isFiltered) {
      labelParts.push(`[${det.filtered_reason}]`);
    }
    const labelText = labelParts.join(" ");

    const labelY =
      y > fontSize * 1.4 ? y - fontSize * 0.35 : Math.min(safeH - 4, y + fontSize * 1.1);
    const textBgHeight = fontSize * 1.25;
    let estUnits = 0;
    for (const ch of labelText) {
      estUnits += ch.codePointAt(0) > 0x2e7f ? 1.05 : 0.62;
    }
    const textBgWidth = Math.min(
      safeW,
      Math.max(fontSize * 3, estUnits * fontSize + fontSize * 0.5)
    );
    const bgX = Math.max(0, Math.min(x, width - textBgWidth));
    const bgY = labelY - fontSize * 0.95;

    group.appendChild(
      createSvgElement("rect", {
        x: bgX,
        y: Math.max(0, bgY),
        width: textBgWidth,
        height: textBgHeight,
        rx: Math.max(2, fontSize * 0.2),
        fill: color,
        "fill-opacity": "0.92",
      })
    );

    const label = createSvgElement("text", {
      x: bgX + fontSize * 0.25,
      y: Math.max(fontSize * 0.95, labelY),
      fill: "#ffffff",
      "font-size": fontSize,
      "font-family": 'system-ui, "Noto Sans CJK SC", sans-serif',
      "font-weight": "600",
    });
    label.textContent = labelText;
    group.appendChild(label);

    svg.appendChild(group);
  }
}

export function renderBboxViewer(container, frameDetail, options = {}) {
  if (!frameDetail) {
    container.replaceChildren();
    const empty = document.createElement("p");
    empty.className = "muted-note";
    empty.textContent = "请选择一帧以预览检测框。";
    container.appendChild(empty);
    return;
  }

  const width = Number(frameDetail.width || 0);
  const height = Number(frameDetail.height || 0);
  if (width <= 0 || height <= 0) {
    container.replaceChildren();
    const invalid = document.createElement("p");
    invalid.className = "muted-note";
    invalid.textContent = "帧尺寸尚未落盘，无法建立 1:1 坐标视图。";
    container.appendChild(invalid);
    return;
  }

  const showFiltered = Boolean(options.showFiltered);
  const highlightTargetId = options.highlightTargetId ?? null;
  const onlyTargetId = options.onlyTargetId ?? null;
  const zoom =
    typeof options.zoom === "number" && Number.isFinite(options.zoom) && options.zoom > 0
      ? options.zoom
      : 1;
  const maxHeight = options.maxHeight ?? null;
  const imageUrl =
    options.imageUrl ??
    `/api/tasks/${encodeURIComponent(frameDetail.task_id)}/frames/${encodeURIComponent(frameDetail.frame_id)}/image`;
  const viewerKey = `${imageUrl}|${width}x${height}|${zoom}|${maxHeight ?? ""}`;

  // Reuse existing viewport/stage in place when only overlay props (highlight/filter/boxes) change,
  // preserving zoom pan scrollLeft/scrollTop and avoiding unnecessary DOM/image teardown.
  const firstChild = container.children?.[0] ?? null;
  const existingStage =
    zoom > 1
      ? firstChild?.className === "bbox-viewport"
        ? firstChild.children?.[0] ?? null
        : null
      : firstChild?.className === "bbox-stage"
        ? firstChild
        : null;
  const existingSvg = existingStage?.children?.[1] ?? null;
  if (
    existingStage &&
    existingStage._viewerKey === viewerKey &&
    existingSvg &&
    String(existingSvg.tagName || "").toLowerCase() === "svg"
  ) {
    renderBboxOverlayIntoSvg(existingSvg, width, height, frameDetail.detections, {
      showFiltered,
      highlightTargetId,
      onlyTargetId,
    });
    return;
  }

  container.replaceChildren();

  const stage = document.createElement("div");
  stage.className = "bbox-stage";
  stage._viewerKey = viewerKey;
  stage.style.aspectRatio = `${width} / ${height}`;
  if (zoom > 1) {
    stage.style.width = `${Math.round(zoom * 100)}%`;
    stage.style.maxHeight = "none";
  } else if (maxHeight) {
    stage.style.maxHeight = String(maxHeight);
  }

  const img = document.createElement("img");
  img.className = "bbox-image";
  img.src = imageUrl;
  img.alt = frameDetail.file_name || `帧 ${frameDetail.frame_id}`;
  img.decoding = "async";

  const svg = createSvgElement("svg", {
    class: "bbox-overlay",
    viewBox: `0 0 ${width} ${height}`,
    preserveAspectRatio: "xMidYMid meet",
    role: "img",
    "aria-label": `检测框叠加层 (${width}x${height})`,
  });

  renderBboxOverlayIntoSvg(svg, width, height, frameDetail.detections, {
    showFiltered,
    highlightTargetId,
    onlyTargetId,
  });

  stage.appendChild(img);
  stage.appendChild(svg);
  if (zoom > 1) {
    const viewport = document.createElement("div");
    viewport.className = "bbox-viewport";
    if (maxHeight) {
      viewport.style.maxHeight = String(maxHeight);
    }
    viewport.appendChild(stage);
    container.appendChild(viewport);
  } else {
    container.appendChild(stage);
  }
}
