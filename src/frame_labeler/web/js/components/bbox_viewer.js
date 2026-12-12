const SVG_NS = "http://www.w3.org/2000/svg";

const TARGET_PALETTE = [
  "#1e7e57",
  "#1b6ca8",
  "#b85c1b",
  "#7d3c98",
  "#c0392b",
  "#0e7c7b",
  "#8e6c13",
  "#34495e",
];

function colorForTarget(targetId) {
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

  const strokeWidth = Math.max(1.5, Math.min(width, height) * 0.0035);
  const fontSize = Math.max(12, Math.min(width, height) * 0.024);

  const detections = Array.isArray(frameDetail.detections) ? frameDetail.detections : [];
  for (const det of detections) {
    const isFiltered = det.filtered_reason !== null && det.filtered_reason !== undefined;
    const isSuppressed = det.suppressed_by !== null && det.suppressed_by !== undefined;
    if (isSuppressed) {
      continue;
    }
    if (isFiltered && !showFiltered) {
      continue;
    }
    const w = Number(det.w || 0);
    const h = Number(det.h || 0);
    if (w <= 0 || h <= 0) {
      continue;
    }

    const x = Number(det.x || 0);
    const y = Number(det.y || 0);
    const color = isFiltered ? "#6e7b75" : colorForTarget(det.target_id);
    const isDimmed =
      highlightTargetId !== null && String(det.target_id) !== String(highlightTargetId);

    const group = createSvgElement("g", {
      class: isFiltered ? "bbox-item bbox-filtered" : "bbox-item bbox-valid",
      opacity: isDimmed ? "0.28" : "1",
    });

    const rectAttrs = {
      x,
      y,
      width: w,
      height: h,
      fill: isFiltered ? "rgba(110, 123, 117, 0.10)" : "none",
      stroke: color,
      "stroke-width": strokeWidth,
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

    const labelY = y > fontSize * 1.4 ? y - fontSize * 0.35 : Math.min(height - 4, y + fontSize * 1.1);
    const textBgHeight = fontSize * 1.25;
    let estUnits = 0;
    for (const ch of labelText) {
      estUnits += ch.codePointAt(0) > 0x2e7f ? 1.05 : 0.62;
    }
    const textBgWidth = Math.min(
      width,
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
        fill: color,
        "fill-opacity": "0.86",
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
