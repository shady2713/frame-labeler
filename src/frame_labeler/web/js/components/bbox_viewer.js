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

    const group = createSvgElement("g", {
      class: isFiltered ? "bbox-item bbox-filtered" : "bbox-item bbox-valid",
      opacity: isDimmed ? "0.24" : "1",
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
  container.replaceChildren();

  if (!frameDetail) {
    const empty = document.createElement("p");
    empty.className = "muted-note";
    empty.textContent = "请选择一帧以预览检测框。";
    container.appendChild(empty);
    return;
  }

  const width = Number(frameDetail.width || 0);
  const height = Number(frameDetail.height || 0);
  if (width <= 0 || height <= 0) {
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

  const stage = document.createElement("div");
  stage.className = "bbox-stage";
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
