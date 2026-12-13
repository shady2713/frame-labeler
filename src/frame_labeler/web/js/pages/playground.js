import { apiFetch as defaultApiFetch } from "../api.js";
import {
  colorForTarget,
  formatPtsMs,
  formatTargetLabel,
  renderBboxOverlayIntoSvg,
  renderBboxViewer,
} from "../components/bbox_viewer.js";
import { showToast as defaultShowToast } from "../components/toast.js";

const STYLE_ID = "pg-scoped-styles";
const SVG_NS = "http://www.w3.org/2000/svg";

const SCOPED_CSS = `
.pg-root {
  display: grid;
  gap: 14px;
}

.pg-studio-grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 368px;
  gap: 16px;
  align-items: start;
}

.pg-studio-main {
  min-width: 0;
  display: grid;
  gap: 16px;
}

.pg-studio-inspector {
  position: sticky;
  top: 64px;
  min-width: 0;
  display: grid;
  gap: 14px;
  padding: 16px;
  border: 1px solid var(--line);
  border-radius: var(--radius-md);
  background: var(--paper);
}

.pg-section {
  display: grid;
  gap: 12px;
}

.pg-card {
  padding: 16px 18px;
  border: 1px solid var(--line);
  border-radius: var(--radius-md);
  background: var(--paper);
}

.pg-toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 12px;
  padding-bottom: 10px;
  border-bottom: 1px solid var(--line-light);
}

.pg-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 10px;
}

.pg-inspector-block {
  display: grid;
  gap: 8px;
}

.pg-inspector-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.pg-step-label {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
  font-weight: 600;
  color: var(--ink);
}

.pg-upload-deck {
  display: grid;
  gap: 10px;
}

.pg-dropzone {
  position: relative;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  text-align: center;
  min-height: 230px;
  gap: 10px;
  padding: 28px 20px;
  border: 1px dashed var(--line-strong);
  border-radius: var(--radius-md);
  background: var(--bg);
  cursor: pointer;
  transition: border-color 140ms ease, background-color 140ms ease;
}

.pg-dropzone[data-compact="true"] {
  flex-direction: row;
  flex-wrap: wrap;
  justify-content: flex-start;
  text-align: left;
  min-height: 0;
  padding: 9px 12px;
  gap: 10px 12px;
  border-style: solid;
  border-color: var(--line);
  background: var(--surface-subtle);
}

.pg-dropzone:hover {
  border-color: var(--ink);
  background: var(--surface-subtle);
}

.pg-dropzone[data-dragover="true"] {
  border-color: var(--ink);
  background: var(--surface-muted);
}

.pg-dropzone:has(input:focus-visible) {
  border-color: var(--ink);
  box-shadow: 0 0 0 2px var(--accent-ring);
}

.pg-file-input-sr {
  position: absolute;
  width: 1px;
  height: 1px;
  padding: 0;
  margin: -1px;
  overflow: hidden;
  clip: rect(0, 0, 0, 0);
  white-space: nowrap;
  border: 0;
}

.pg-dropzone-icon {
  width: 36px;
  height: 36px;
  border-radius: var(--radius-sm);
  background: var(--paper);
  border: 1px solid var(--line);
  color: var(--ink);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}

.pg-dropzone[data-compact="true"] .pg-dropzone-icon {
  width: 30px;
  height: 30px;
}

.pg-dropzone-icon svg {
  width: 16px;
  height: 16px;
}

.pg-dropzone-copy {
  display: grid;
  gap: 3px;
  min-width: 0;
}

.pg-dropzone[data-compact="true"] .pg-dropzone-copy {
  flex: 1 1 14rem;
}

.pg-dropzone-title {
  font-size: 13.5px;
  font-weight: 600;
  color: var(--ink);
  overflow-wrap: anywhere;
}

.pg-dropzone-sub {
  font-size: 12px;
  color: var(--muted);
  overflow-wrap: anywhere;
}

.pg-dropzone-cta {
  height: 28px;
  padding: 0 11px;
  display: inline-flex;
  align-items: center;
  border-radius: var(--radius-sm);
  border: 1px solid var(--line-strong);
  background: var(--paper);
  color: var(--ink);
  font-size: 12px;
  font-weight: 500;
  white-space: nowrap;
}

/* --- Live Visual Stage & Synchronized Video + BBox Studio --- */
.pg-stage-shell {
  border: 1px solid var(--line);
  border-radius: var(--radius-md);
  background: #09090b;
  overflow: hidden;
}

.pg-local-img-stage {
  position: relative;
  display: flex;
  align-items: center;
  justify-content: center;
  min-height: 260px;
  max-height: 460px;
  background: #09090b;
  overflow: hidden;
}

.pg-local-img-el {
  max-width: 100%;
  max-height: 460px;
  width: auto;
  height: auto;
  object-fit: contain;
  display: block;
}

.pg-video-studio {
  display: grid;
  background: #09090b;
}

.pg-video-viewport {
  position: relative;
  width: 100%;
  background: #09090b;
  display: flex;
  align-items: center;
  justify-content: center;
  min-height: 260px;
}

.pg-video-canvas-box {
  position: relative;
  width: 100%;
  max-height: 460px;
  margin: 0 auto;
  background: #09090b;
  overflow: hidden;
}

.pg-video-el {
  width: 100%;
  height: 100%;
  max-height: 460px;
  display: block;
  object-fit: contain;
  cursor: pointer;
  background: #09090b;
}

.pg-video-svg-overlay {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  pointer-events: none;
  display: block;
}

.pg-stage-hud {
  position: absolute;
  top: 10px;
  left: 10px;
  z-index: 3;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  max-width: calc(100% - 140px);
  padding: 4px 9px;
  border-radius: var(--radius-sm);
  background: rgba(9, 9, 11, 0.78);
  border: 1px solid rgba(255, 255, 255, 0.14);
  backdrop-filter: blur(6px);
  color: #f4f4f5;
  font-size: 12px;
  font-weight: 500;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.pg-stage-hud-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #a1a1aa;
  flex-shrink: 0;
}

.pg-stage-hud[data-tone="hit"] .pg-stage-hud-dot {
  background: #22c55e;
}

.pg-stage-hud[data-tone="error"] .pg-stage-hud-dot {
  background: #ef4444;
}

.pg-stage-hud[data-tone="running"] .pg-stage-hud-dot {
  background: #f59e0b;
}

.pg-stage-hud-right {
  position: absolute;
  top: 10px;
  right: 10px;
  z-index: 3;
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.pg-stage-hud-btn {
  height: 26px;
  padding: 0 9px;
  border-radius: var(--radius-sm);
  border: 1px solid rgba(255, 255, 255, 0.18);
  background: rgba(9, 9, 11, 0.78);
  color: #d4d4d8;
  font-size: 11.5px;
  font-weight: 500;
  backdrop-filter: blur(6px);
}

.pg-stage-hud-btn:hover:enabled {
  background: rgba(39, 39, 42, 0.92);
  border-color: rgba(255, 255, 255, 0.35);
  color: #ffffff;
}

.pg-stage-hud-btn[aria-pressed="true"] {
  background: rgba(255, 255, 255, 0.16);
  border-color: rgba(255, 255, 255, 0.42);
  color: #ffffff;
}

.pg-video-controls {
  display: flex;
  flex-wrap: nowrap;
  align-items: center;
  gap: 6px;
  padding: 8px 10px;
  background: #141417;
  border-top: 1px solid rgba(255, 255, 255, 0.08);
  color: #e4e4e7;
}

@media (max-width: 760px) {
  .pg-video-controls {
    flex-wrap: wrap;
  }
}

.pg-vid-btn {
  height: 26px;
  min-width: 26px;
  padding: 0 7px;
  border-radius: var(--radius-xs);
  border: 1px solid rgba(255, 255, 255, 0.12);
  background: rgba(255, 255, 255, 0.05);
  color: #e4e4e7;
  font-size: 11.5px;
  font-weight: 500;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 4px;
}

.pg-vid-btn:hover:enabled {
  background: rgba(255, 255, 255, 0.14);
  border-color: rgba(255, 255, 255, 0.25);
  color: #ffffff;
}

.pg-vid-btn[aria-pressed="true"] {
  background: rgba(255, 255, 255, 0.2);
  border-color: rgba(255, 255, 255, 0.45);
  color: #ffffff;
}

.pg-vid-play-btn {
  background: #ffffff;
  border-color: #ffffff;
  color: #09090b;
  min-width: 30px;
  padding: 0 8px;
}

.pg-vid-play-btn:hover:enabled {
  background: #e4e4e7;
  border-color: #e4e4e7;
  color: #09090b;
}

.pg-vid-btn svg {
  width: 13px;
  height: 13px;
}

.pg-video-time {
  font-family: var(--font-mono);
  font-size: 11.5px;
  color: #a1a1aa;
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
}

.pg-video-timeline-wrap {
  position: relative;
  flex: 1 1 110px;
  min-width: 90px;
  height: 26px;
  display: flex;
  align-items: center;
}

.pg-video-scrubber {
  width: 100%;
  height: 4px;
  margin: 0;
  accent-color: #ffffff;
  cursor: pointer;
}

.pg-timeline-markers {
  position: absolute;
  left: 6px;
  right: 6px;
  top: 0;
  bottom: 0;
  pointer-events: none;
}

.pg-timeline-marker {
  position: absolute;
  top: 50%;
  transform: translate(-50%, -50%);
  width: 10px;
  height: 10px;
  min-width: 10px;
  padding: 0;
  border-radius: 50%;
  border: 2px solid #141417;
  background: #a1a1aa;
  pointer-events: auto;
  cursor: pointer;
  transition: transform 120ms ease;
}

.pg-timeline-marker:hover {
  transform: translate(-50%, -50%) scale(1.25);
}

.pg-timeline-marker[data-tone="hit"] {
  background: #22c55e;
}

.pg-timeline-marker[data-tone="zero"] {
  background: #71717a;
}

.pg-timeline-marker[data-tone="error"] {
  background: #ef4444;
}

.pg-timeline-marker[data-active="true"] {
  transform: translate(-50%, -50%) scale(1.38);
  border-color: #ffffff;
  box-shadow: 0 0 0 1px rgba(255, 255, 255, 0.7);
  z-index: 2;
}

.pg-video-meta-strip {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 12px;
  padding: 9px 12px;
  background: var(--paper);
  border-top: 1px solid var(--line);
}

.pg-filter-chip-strip {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}

.pg-target-chip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 24px;
  padding: 0 8px;
  border-radius: var(--radius-xs);
  border: 1px solid var(--line);
  background: var(--paper);
  color: var(--ink-secondary);
  font-size: 12px;
  font-weight: 500;
  font-variant-numeric: tabular-nums;
}

.pg-target-chip:hover:enabled {
  border-color: var(--line-strong);
  color: var(--ink);
}

.pg-target-chip[aria-pressed="true"] {
  border-color: var(--ink);
  background: var(--ink);
  color: #ffffff;
  font-weight: 500;
}

.pg-target-swatch {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  flex-shrink: 0;
}

.pg-raw-stage-wrap {
  padding: 10px 12px;
  background: #09090b;
  display: grid;
  gap: 8px;
}

.pg-raw-stage-wrap .muted-note {
  color: #a1a1aa;
  font-size: 12px;
}

.pg-field {
  display: grid;
  gap: 6px;
  font-size: 13px;
  color: var(--ink-secondary);
}

.pg-field-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.pg-field-stack {
  display: grid;
  gap: 10px;
}

.pg-input,
.pg-textarea {
  width: 100%;
  padding: 7px 10px;
  border: 1px solid var(--line-strong);
  border-radius: var(--radius-sm);
  background: var(--paper);
  color: var(--ink);
  font: inherit;
  font-size: 13px;
}

.pg-textarea {
  min-height: 68px;
  resize: vertical;
  line-height: 1.5;
}

.pg-input-sm {
  width: 5.5rem;
  height: 30px;
  padding: 0 8px;
  border: 1px solid var(--line-strong);
  border-radius: var(--radius-sm);
  background: var(--paper);
  color: var(--ink);
  font: inherit;
  font-size: 13px;
}

.pg-primary {
  border-color: var(--accent);
  background: var(--accent);
  color: #ffffff;
  font-weight: 600;
}

.pg-primary:hover:enabled {
  border-color: var(--accent-hover);
  background: var(--accent-hover);
  color: #ffffff;
}

.pg-primary:disabled {
  border-color: #d4d4d8;
  background: #e4e4e7;
  color: #71717a;
  opacity: 1;
}

.pg-run-cta {
  width: 100%;
  height: 36px;
  font-size: 13.5px;
  font-weight: 600;
}

.pg-ghost-link {
  height: 24px;
  padding: 0 7px;
  border-color: transparent;
  background: transparent;
  color: var(--accent);
  font-size: 12px;
  font-weight: 500;
}

.pg-ghost-link:hover:enabled {
  background: var(--accent-soft);
  border-color: transparent;
  color: var(--accent-hover);
}

.pg-mode-group {
  display: inline-flex;
  gap: 3px;
  padding: 3px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--line);
  background: var(--surface-muted);
}

.pg-mode-btn {
  border-color: transparent;
  background: transparent;
  color: var(--muted);
  height: 26px;
  padding: 0 10px;
  font-size: 12.5px;
  border-radius: var(--radius-xs);
  box-shadow: none;
}

.pg-mode-btn:hover:enabled {
  background: rgba(255, 255, 255, 0.72);
  border-color: transparent;
  color: var(--ink);
}

.pg-mode-btn[aria-pressed="true"] {
  border-color: transparent;
  background: var(--paper);
  color: var(--accent);
  font-weight: 600;
  box-shadow: var(--shadow-xs);
}

.pg-endpoint-grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 8px;
  max-height: 170px;
  overflow-y: auto;
}

.pg-endpoint-card {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr);
  align-items: start;
  gap: 8px;
  padding: 9px 11px;
  border: 1px solid var(--line);
  border-radius: var(--radius-md);
  background: var(--paper);
  cursor: pointer;
  transition: border-color 140ms ease, background-color 140ms ease;
}

.pg-endpoint-card:hover {
  border-color: var(--line-strong);
  background: var(--surface-subtle);
}

.pg-endpoint-card[data-selected="true"] {
  border-color: var(--ink);
  background: var(--surface-subtle);
}

.pg-endpoint-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--ink);
  overflow-wrap: anywhere;
}

.pg-endpoint-meta {
  font-size: 11.5px;
  color: var(--muted);
  overflow-wrap: anywhere;
  margin-top: 2px;
}

.pg-target-picker {
  display: grid;
  gap: 8px;
  padding: 10px 12px;
  border: 1px solid var(--line);
  border-radius: var(--radius-md);
  background: var(--surface-subtle);
}

.pg-target-list {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 10px;
  max-height: 110px;
  overflow-y: auto;
}

.pg-thumb-strip {
  display: flex;
  flex-wrap: nowrap;
  gap: 8px;
  overflow-x: auto;
  padding: 2px 0 4px;
}

.pg-thumb-btn {
  flex: 0 0 auto;
  width: 7.4rem;
  height: auto;
  padding: 5px;
  display: grid;
  gap: 4px;
  text-align: left;
  justify-content: stretch;
  font-weight: 500;
  background: var(--paper);
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
}

.pg-thumb-btn[aria-current="true"] {
  border-color: var(--accent);
  background: var(--accent-soft);
  box-shadow: 0 0 0 1px var(--accent-border);
}

.pg-thumb-img {
  width: 100%;
  height: 4rem;
  object-fit: cover;
  border-radius: var(--radius-xs);
  background: var(--canvas-bg);
  display: block;
}

.pg-thumb-label {
  font-size: 11.5px;
  color: var(--muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
}

.pg-compare-summary-bar {
  position: sticky;
  top: 66px;
  z-index: 4;
  display: grid;
  gap: 8px;
  padding: 10px 14px;
  border: 1px solid var(--line);
  border-radius: var(--radius-md);
  background: rgba(255, 255, 255, 0.96);
  backdrop-filter: blur(8px);
  box-shadow: var(--shadow-xs);
}

.pg-compare-bar-top {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 6px 12px;
}

.pg-node-chip-strip {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.pg-node-chip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 28px;
  padding: 0 10px;
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
  background: var(--paper);
  font-size: 12px;
  font-weight: 500;
  font-variant-numeric: tabular-nums;
}

.pg-compare-bar-top button[aria-pressed="true"] {
  border-color: var(--ink);
  background: var(--ink);
  color: #ffffff;
}

.pg-node-chip[aria-pressed="true"] {
  border-color: var(--ink);
  background: var(--surface-subtle);
  color: var(--ink);
}

.pg-node-chip[data-ok="false"] {
  border-color: var(--danger-border);
}

.pg-node-chip[data-ok="false"][aria-pressed="true"] {
  border-color: var(--danger);
  background: var(--danger-bg);
  color: var(--danger-ink);
}

.pg-detect-fieldset {
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
  padding: 10px 12px;
  margin: 0;
  background: var(--surface-subtle);
  display: grid;
  gap: 8px;
}

.pg-detect-fieldset > legend {
  padding: 0 5px;
  font-size: 12px;
  font-weight: 600;
  color: var(--ink-secondary);
}

.pg-upload-error {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 12px;
}

.pg-compare-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(20rem, 1fr));
  gap: 14px;
  align-items: start;
}

.pg-result-card {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 10px;
  padding: 14px;
  border: 1px solid var(--line);
  border-radius: var(--radius-md);
  background: var(--paper);
  min-width: 0;
}

.pg-result-card > * {
  min-width: 0;
}

.pg-viewer-host {
  min-width: 0;
}

.pg-result-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px 12px;
  min-height: 2.5rem;
}

.pg-result-header > div {
  min-width: 0;
}

.pg-result-header h3,
.pg-result-header .pg-endpoint-meta {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.pg-metrics-bar {
  display: flex;
  flex-wrap: nowrap;
  overflow: hidden;
  gap: 10px;
  min-height: 1.35rem;
  font-size: 12px;
  color: var(--muted);
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
}

.pg-metrics-bar > span {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
}

.pg-status-badge {
  display: inline-flex;
  align-items: center;
  height: 22px;
  padding: 0 8px;
  border-radius: var(--radius-xs);
  font-size: 12px;
  font-weight: 500;
  white-space: nowrap;
  flex-shrink: 0;
  background: var(--surface-muted);
  color: var(--ink-secondary);
}

.pg-status-badge[data-ok="true"] {
  background: var(--ok-bg);
  color: var(--ok-ink);
}

.pg-status-badge[data-ok="zero"] {
  background: var(--surface-muted);
  color: var(--muted);
}

.pg-status-badge[data-ok="false"] {
  background: var(--danger-bg);
  color: var(--danger-ink);
}

.pg-inspector-footer {
  display: grid;
  gap: 6px;
  padding-top: 10px;
  border-top: 1px solid var(--line-light);
}

@media (max-width: 1180px) {
  .pg-studio-grid {
    grid-template-columns: minmax(0, 1fr);
  }

  .pg-studio-inspector {
    position: static;
  }

  .pg-compare-summary-bar {
    position: static;
  }

  .pg-compare-grid {
    grid-template-columns: minmax(0, 1fr);
  }

  .pg-result-card[data-narrow-active="false"] {
    display: none;
  }
}

.pg-raw-pre {
  margin: 0;
  padding: 10px 12px;
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
  background: var(--surface-subtle);
  color: var(--ink);
  font-family: var(--font-mono);
  font-size: 12px;
  line-height: 1.55;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  max-height: 16rem;
  overflow-y: auto;
}

.pg-table-scroll {
  min-width: 0;
  overflow-x: auto;
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
}

.pg-table-scroll .data-table {
  margin-top: 0;
  min-width: 100%;
  font-size: 12.5px;
}

.pg-table-scroll .data-table th,
.pg-table-scroll .data-table td {
  padding: 7px 10px;
}

.pg-table-scroll .data-table th {
  white-space: nowrap;
}

.pg-table-scroll .data-table td.pg-col-nowrap {
  white-space: nowrap;
}

.pg-table-scroll .data-table td.pg-col-wrap {
  white-space: normal;
  overflow-wrap: anywhere;
}
`;

function ensureStyles() {
  if (document.getElementById(STYLE_ID)) {
    return;
  }
  const style = document.createElement("style");
  style.id = STYLE_ID;
  style.textContent = SCOPED_CSS;
  document.head.appendChild(style);
}

function el(tag, props = {}, children = []) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === undefined || value === null) {
      continue;
    }
    if (key === "className") {
      node.className = value;
    } else if (key === "textContent") {
      node.textContent = String(value);
    } else if (key === "dataset") {
      for (const [dk, dv] of Object.entries(value)) {
        node.dataset[dk] = String(dv);
      }
    } else if (key in node && key !== "list") {
      node[key] = value;
    } else {
      node.setAttribute(key, String(value));
    }
  }
  for (const child of children) {
    if (child === null || child === undefined) {
      continue;
    }
    node.appendChild(typeof child === "string" ? document.createTextNode(child) : child);
  }
  return node;
}

function createIconSvg(paths, viewBox = "0 0 24 24") {
  if (typeof document.createElementNS !== "function") {
    return null;
  }
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("viewBox", viewBox);
  svg.setAttribute("fill", "none");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "1.9");
  svg.setAttribute("stroke-linecap", "round");
  svg.setAttribute("stroke-linejoin", "round");
  svg.setAttribute("aria-hidden", "true");
  for (const d of paths) {
    const p = document.createElementNS(SVG_NS, "path");
    p.setAttribute("d", d);
    svg.appendChild(p);
  }
  return svg;
}

function extractItems(payload) {
  if (Array.isArray(payload)) {
    return payload;
  }
  if (payload && Array.isArray(payload.items)) {
    return payload.items;
  }
  return [];
}

function formatBytes(bytes) {
  const num = Number(bytes || 0);
  if (num < 1024) {
    return `${num} B`;
  }
  if (num < 1024 * 1024) {
    return `${(num / 1024).toFixed(1)} KB`;
  }
  return `${(num / (1024 * 1024)).toFixed(2)} MB`;
}

function parseCustomTargetWords(text) {
  return String(text || "")
    .split(/[\n,，;；]+/)
    .map((item) => item.trim())
    .filter((item) => item.length > 0);
}

function formatTokens(promptTokens, completionTokens) {
  if (promptTokens === null || promptTokens === undefined) {
    if (completionTokens === null || completionTokens === undefined) {
      return "Token: —";
    }
  }
  const pt = promptTokens ?? "—";
  const ct = completionTokens ?? "—";
  return `Token: 输入 ${pt} / 输出 ${ct}`;
}

export function formatVideoTime(seconds) {
  const safe = Number.isFinite(Number(seconds)) && Number(seconds) >= 0 ? Number(seconds) : 0;
  const mins = Math.floor(safe / 60);
  const secs = safe - mins * 60;
  const minStr = String(mins).padStart(2, "0");
  const secStr = secs.toFixed(1).padStart(4, "0");
  return `${minStr}:${secStr}`;
}

export function findActiveVideoFrame(frames, currentTimeMs) {
  if (!Array.isArray(frames) || !frames.length) {
    return null;
  }
  const t = Number.isFinite(Number(currentTimeMs)) ? Number(currentTimeMs) : 0;
  const entries = frames
    .map((frame, originalIndex) => {
      const rawPts =
        frame.actual_pts_ms !== null && frame.actual_pts_ms !== undefined
          ? Number(frame.actual_pts_ms)
          : frame.target_t_ms !== null && frame.target_t_ms !== undefined
            ? Number(frame.target_t_ms)
            : Number(frame.frame_index ?? originalIndex) * 1000;
      const ptsMs = Number.isFinite(rawPts) ? rawPts : originalIndex * 1000;
      return { frame, index: originalIndex, ptsMs };
    })
    .sort((a, b) => a.ptsMs - b.ptsMs);

  if (entries.length === 1 || t <= entries[0].ptsMs) {
    return entries[0];
  }
  for (let i = 0; i < entries.length - 1; i += 1) {
    const midpoint = (entries[i].ptsMs + entries[i + 1].ptsMs) / 2;
    if (t < midpoint) {
      return entries[i];
    }
  }
  return entries[entries.length - 1];
}

const COORD_SPACE_HINTS = {
  normalized: "归一化坐标（0–1000）：模型输出相对比例，系统按正立烘焙尺寸自动映射回像素坐标。",
  pixels: "送图像素坐标（pixels）：模型直接输出送图实际分辨率像素坐标，适用于像素坐标协议模型。",
};

function sanitizeUploadErrorMessage(rawMessage) {
  const text = String(rawMessage || "").trim();
  if (!text) {
    return "素材上传或解码失败，请重新选择完好的图片或短视频文件。";
  }
  if (/cannot identify image file|image file is truncated|\/tmp\/|\/var\/|\.upload_raw/i.test(text)) {
    return "无法解码上传图像，请确认文件未损坏且为有效的 JPG/PNG/WebP 图片。";
  }
  return (
    text
      .replace(/(^|[\s:'"(])\/[^\s'"()]+['"]?/g, "$1")
      .replace(/\s{2,}/g, " ")
      .trim() || "素材上传失败，请重新选择文件。"
  );
}

function isVideoFileName(name) {
  return /\.(mp4|mov|mkv|avi|webm|m4v)$/i.test(String(name || ""));
}

function safeCreateObjectUrl(file) {
  if (!file || typeof URL === "undefined" || typeof URL.createObjectURL !== "function") {
    return null;
  }
  try {
    return URL.createObjectURL(file);
  } catch {
    return null;
  }
}

function safeRevokeObjectUrl(url) {
  if (!url || typeof URL === "undefined" || typeof URL.revokeObjectURL !== "function") {
    return;
  }
  try {
    URL.revokeObjectURL(url);
  } catch {
    // ignore
  }
}

function countValidDetections(frameResult) {
  if (!frameResult) {
    return 0;
  }
  if (Array.isArray(frameResult.valid_detections)) {
    return frameResult.valid_detections.length;
  }
  if (!Array.isArray(frameResult.detections)) {
    return 0;
  }
  return frameResult.detections.filter(
    (d) =>
      (d.filtered_reason === null || d.filtered_reason === undefined) &&
      (d.suppressed_by === null || d.suppressed_by === undefined)
  ).length;
}

function isNodeInside(ancestor, node) {
  if (!ancestor || !node) {
    return false;
  }
  if (ancestor === node) {
    return true;
  }
  if (typeof ancestor.contains === "function") {
    try {
      return ancestor.contains(node);
    } catch {
      // fall back to parentNode walk
    }
  }
  let cur = node;
  while (cur) {
    if (cur === ancestor) {
      return true;
    }
    cur = cur.parentNode || null;
  }
  return false;
}

export function summarizeFrameOutcome(
  runMode,
  epMode,
  frameResult,
  fallbackOk = true,
  fallbackErrCode = null
) {
  const ok = frameResult ? Boolean(frameResult.ok) : Boolean(fallbackOk);
  const errCode = frameResult ? frameResult.error_code : fallbackErrCode;
  if (!ok) {
    const code = errCode || "ERROR";
    return {
      ok: false,
      markerTone: "error",
      hudTone: "error",
      badgeTone: "false",
      shortText: `失败 (${code})`,
      cardBadgeText: `失败 · ${code}`,
      chipStatusText: `失败 (${code})`,
      hudOutcomeText: `推理失败 (${code})`,
    };
  }
  if (runMode === "FREE_PROMPT") {
    const raw =
      frameResult && frameResult.raw_text !== null && frameResult.raw_text !== undefined
        ? String(frameResult.raw_text).trim()
        : "";
    const hasReply = raw.length > 0;
    return {
      ok: true,
      markerTone: hasReply ? "hit" : "zero",
      hudTone: hasReply ? "hit" : "idle",
      badgeTone: hasReply ? "true" : "zero",
      shortText: hasReply ? "已回复" : "空回复",
      cardBadgeText: hasReply ? "成功 · 已回复" : "成功 · 空回复",
      chipStatusText: hasReply ? "已回复" : "空回复",
      hudOutcomeText: hasReply ? "已回复" : "空回复",
    };
  }
  if (epMode === "CLASSIFICATION") {
    const posCnt = Array.isArray(frameResult?.judgments)
      ? frameResult.judgments.filter(
          (j) => j.status === "PRESENT" || j.status === "POSITIVE"
        ).length
      : 0;
    const hasHit = posCnt > 0;
    return {
      ok: true,
      markerTone: hasHit ? "hit" : "zero",
      hudTone: hasHit ? "hit" : "idle",
      badgeTone: hasHit ? "true" : "zero",
      shortText: hasHit ? `命中 ${posCnt} 类` : "零命中",
      cardBadgeText: hasHit ? `成功 · 命中 ${posCnt} 类` : "成功 · 零命中",
      chipStatusText: hasHit ? `命中 ${posCnt} 类` : "成功 · 零命中",
      hudOutcomeText: hasHit ? `命中 ${posCnt} 类` : "零命中",
    };
  }
  const validCnt = countValidDetections(frameResult);
  const hasHit = validCnt > 0;
  return {
    ok: true,
    markerTone: hasHit ? "hit" : "zero",
    hudTone: hasHit ? "hit" : "idle",
    badgeTone: hasHit ? "true" : "zero",
    shortText: hasHit ? `命中 ${validCnt} 框` : "零命中",
    cardBadgeText: hasHit ? `成功 · 命中 ${validCnt} 框` : "成功 · 零命中",
    chipStatusText: hasHit ? `命中 ${validCnt} 框` : "成功 · 零命中",
    hudOutcomeText: hasHit ? `命中 ${validCnt} 框` : "零命中",
  };
}

export function mount(container, ctx = {}) {
  ensureStyles();
  const apiFetch = ctx.apiFetch ?? defaultApiFetch;
  const showToast = ctx.showToast ?? ctx.toast?.showToast ?? defaultShowToast;

  const state = {
    session: null,
    selectedFrameName: null,
    localMediaUrl: null,
    localMediaKind: null, // "video" | "image" | null
    stageView: "video", // "video" | "frames"
    showVideoBoxes: true,
    videoPlaybackRate: 1,
    videoLoop: false,
    filterTargetKey: null,
    endpoints: Array.isArray(ctx.endpoints) ? ctx.endpoints : [],
    selectedEndpointIds: new Set(),
    targets: Array.isArray(ctx.targets) ? ctx.targets : [],
    selectedTargetIds: new Set(),
    targetSearch: "",
    mode: "TARGET_SIMULATION",
    promptText: "",
    customTargetsText: "",
    tileMode: "FULL",
    tileOverlap: 0.15,
    coordSpace: "normalized",
    showFiltered: true,
    zoom: 1,
    activeNarrowEndpointId: null,
    uploading: false,
    clearing: false,
    running: false,
    savingTargets: false,
    pendingUnuploadedFile: false,
    invalidUploadFile: false,
    videoExtractParamsDirty: false,
    lastRun: null,
    lastRunError: null,
    errorMessage: "",
    uploadErrorMessage: "",
    infoMessage: "",
  };

  container.replaceChildren();
  const root = el("div", { className: "pg-root" });
  container.appendChild(root);

  const errorNotice = el("p", { className: "notice", dataset: { tone: "danger" }, hidden: true });
  const infoNotice = el("p", { className: "muted-note", hidden: true });
  root.appendChild(errorNotice);
  root.appendChild(infoNotice);

  function setError(message) {
    state.errorMessage = message ? String(message) : "";
    errorNotice.textContent = state.errorMessage;
    errorNotice.hidden = !state.errorMessage;
  }

  function setInfo(message) {
    state.infoMessage = message ? String(message) : "";
    infoNotice.textContent = state.infoMessage;
    infoNotice.hidden = !state.infoMessage;
  }

  const studioGrid = el("div", { className: "pg-studio-grid" });
  const studioMain = el("div", { className: "pg-studio-main" });
  const studioInspector = el("aside", { className: "pg-studio-inspector" });
  studioGrid.appendChild(studioMain);
  studioGrid.appendChild(studioInspector);
  root.appendChild(studioGrid);

  // =========================================================================
  // Left Column Panel 1: Media Upload & Live Visual Studio Stage
  // =========================================================================
  const fileInput = el("input", {
    className: "pg-file-input-sr",
    type: "file",
    accept: ".jpg,.jpeg,.png,.webp,.mp4,.mov,.mkv,.avi,.webm,.m4v",
    "aria-label": "选择测试图片或短视频文件",
  });
  const dropzoneTitle = el("span", {
    className: "pg-dropzone-title",
    textContent: "点击选择或拖拽图片 / 短视频到此处",
  });
  const dropzoneSub = el("span", {
    className: "pg-dropzone-sub",
    textContent: "选定后立即在舞台可视化预览：单图自动 EXIF 正立，短视频支持带框同步播放",
  });
  const dropzoneCta = el("span", {
    className: "pg-dropzone-cta",
    textContent: "选择文件",
  });
  const dropzoneIconWrap = el("span", { className: "pg-dropzone-icon", "aria-hidden": "true" });
  const uploadIcon = createIconSvg([
    "M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4",
    "m17 8-5-5-5 5",
    "M12 3v12",
  ]);
  if (uploadIcon) {
    dropzoneIconWrap.appendChild(uploadIcon);
  }
  const uploadDropzone = el("label", { className: "pg-dropzone" }, [
    fileInput,
    dropzoneIconWrap,
    el("span", { className: "pg-dropzone-copy" }, [dropzoneTitle, dropzoneSub]),
    dropzoneCta,
  ]);
  let droppedFile = null;

  function getSelectedUploadFile() {
    return fileInput.files?.[0] || droppedFile || null;
  }

  const intervalInput = el("input", {
    className: "pg-input-sm",
    type: "number",
    min: "0.5",
    max: "3600",
    step: "0.5",
    value: "2.0",
  });
  const maxFramesInput = el("input", {
    className: "pg-input-sm",
    type: "number",
    min: "1",
    max: "30",
    step: "1",
    value: "8",
  });
  const videoOptionsGroup = el("div", { className: "pg-row", hidden: true }, [
    el("label", { className: "inline-field" }, [
      el("span", { textContent: "视频抽帧间隔(秒)" }),
      intervalInput,
    ]),
    el("label", { className: "inline-field" }, [
      el("span", { textContent: "最大帧数" }),
      maxFramesInput,
    ]),
  ]);

  const stageModeGroup = el("div", { className: "pg-mode-group", hidden: true });
  const stageVideoBtn = el("button", {
    type: "button",
    className: "pg-mode-btn",
    textContent: "视频带框播放",
  });
  stageVideoBtn.setAttribute("aria-pressed", "true");
  const stageFramesBtn = el("button", {
    type: "button",
    className: "pg-mode-btn",
    textContent: "逐帧精查",
  });
  stageFramesBtn.setAttribute("aria-pressed", "false");
  stageModeGroup.appendChild(stageVideoBtn);
  stageModeGroup.appendChild(stageFramesBtn);

  const uploadBtn = el("button", {
    type: "button",
    textContent: "上传素材",
  });
  const clearSessionBtn = el("button", {
    type: "button",
    className: "danger",
    textContent: "清理当前会话",
    disabled: true,
  });

  const uploadErrorText = el("span");
  const reselectFileBtn = el("button", {
    type: "button",
    textContent: "重新选择文件",
  });
  const uploadErrorBox = el(
    "div",
    {
      className: "notice pg-upload-error",
      role: "alert",
      dataset: { tone: "danger" },
      hidden: true,
    },
    [uploadErrorText, reselectFileBtn]
  );

  function setUploadError(message) {
    state.uploadErrorMessage = message ? sanitizeUploadErrorMessage(message) : "";
    uploadErrorText.textContent = state.uploadErrorMessage;
    uploadErrorBox.hidden = !state.uploadErrorMessage;
  }

  const sessionMetaLine = el("p", {
    className: "muted-note",
    style: "font-size: 12px",
    textContent: "尚未上传测试素材。支持单张图片（自动 EXIF 方向烘焙，<= 30 MB）或短视频（<= 500 MB）。",
  });
  const liveStageShell = el("div", { className: "pg-stage-shell" });
  const rawPreviewHost = el("div");
  const thumbStrip = el("div", { className: "pg-thumb-strip", hidden: true });

  const uploadSection = el("section", { className: "pg-card pg-section" }, [
    el("div", { className: "pg-toolbar" }, [
      el("h2", { textContent: "可视化测试舞台" }),
      el("div", { className: "pg-row" }, [stageModeGroup, clearSessionBtn]),
    ]),
    el("div", { className: "pg-upload-deck" }, [
      uploadDropzone,
      el("div", { className: "pg-row" }, [videoOptionsGroup, uploadBtn]),
    ]),
    uploadErrorBox,
    liveStageShell,
    thumbStrip,
    sessionMetaLine,
  ]);
  studioMain.appendChild(uploadSection);

  // =========================================================================
  // Left Column Panel 2: Multi-Node Comparison Results (MUST stay LAST .pg-section)
  // =========================================================================
  const resultsSummary = el("span", { className: "muted-note", textContent: "暂无测试结果" });
  const compareSummaryBar = el("div", { className: "pg-compare-summary-bar", hidden: true });
  const compareGrid = el("div", { className: "pg-compare-grid" });
  const resultsSection = el("section", { className: "pg-card pg-section" }, [
    el("div", { className: "pg-toolbar" }, [
      el("h2", { textContent: "多节点并排对比与诊断明细" }),
      resultsSummary,
    ]),
    compareSummaryBar,
    compareGrid,
  ]);
  studioMain.appendChild(resultsSection);

  // =========================================================================
  // Right Sticky Column: Configuration Inspector (NO .pg-section class)
  // =========================================================================
  const refreshEndpointsBtn = el("button", {
    type: "button",
    className: "pg-ghost-link",
    textContent: "刷新节点",
  });
  const endpointGrid = el("div", { className: "pg-endpoint-grid" });
  const endpointHint = el("p", { className: "muted-note", hidden: true });

  const modeTargetBtn = el("button", {
    type: "button",
    className: "pg-mode-btn",
    textContent: "目标识别模拟",
  });
  modeTargetBtn.setAttribute("aria-pressed", "true");
  const modeFreeBtn = el("button", {
    type: "button",
    className: "pg-mode-btn",
    textContent: "自由提示词",
  });
  modeFreeBtn.setAttribute("aria-pressed", "false");

  const promptTextarea = el("textarea", {
    className: "pg-textarea",
    placeholder: "输入自定义提示词，例如：请描述图片中的关键目标与所在位置。",
  });
  const freePromptBox = el("div", { className: "pg-field", hidden: true }, [
    el("label", { textContent: "自定义提示词" }),
    promptTextarea,
  ]);

  const customTargetsTextarea = el("textarea", {
    className: "pg-textarea",
    placeholder: "输入测试目标词（逗号、分号或换行分隔），例如：挖掘机, 安全帽, 吊车",
  });
  const saveTargetsBtn = el("button", {
    type: "button",
    className: "pg-ghost-link",
    textContent: "存入对象库",
    disabled: true,
    title: "将上方验证有效的自定义测试词一键沉淀到对象库",
  });
  const targetSearchInput = el("input", {
    className: "pg-input",
    type: "search",
    placeholder: "搜索对象库目标名称或分组...",
  });
  const targetPickerList = el("div", { className: "pg-target-list" });
  const targetPickerCount = el("span", { className: "muted-note", textContent: "已选对象库目标: 0" });
  const clearTargetsBtn = el("button", {
    type: "button",
    className: "pg-ghost-link",
    textContent: "清空已选",
    disabled: true,
  });

  const tileModeSelect = el("select", {}, [
    el("option", { value: "FULL", textContent: "整图 (FULL)" }),
    el("option", { value: "GRID_2X2", textContent: "2x2 切片 (GRID_2X2)" }),
    el("option", { value: "GRID_3X3", textContent: "3x3 切片 (GRID_3X3)" }),
  ]);
  const tileOverlapInput = el("input", {
    id: "pg-tile-overlap",
    className: "pg-input-sm",
    type: "number",
    min: "0",
    max: "0.4",
    step: "0.05",
    value: "0.15",
    "aria-describedby": "pg-tile-overlap-hint",
  });
  const coordSpaceSelect = el(
    "select",
    { id: "pg-coord-space", "aria-label": "坐标空间" },
    [
      el("option", { value: "normalized", textContent: "归一化 0-1000 (normalized)" }),
      el("option", { value: "pixels", textContent: "送图像素坐标 (pixels)" }),
    ]
  );
  coordSpaceSelect.value = state.coordSpace;
  const coordSpaceHint = el("p", {
    className: "muted-note",
    style: "font-size: 11.5px",
    textContent: COORD_SPACE_HINTS[state.coordSpace],
  });
  const showFilteredCheckbox = el("input", { type: "checkbox", checked: true });
  const paramErrorNote = el("p", {
    id: "pg-param-error",
    className: "fl-field-error",
    role: "alert",
    hidden: true,
  });

  const detectSummaryNote = el("span", {
    className: "muted-note",
    style: "font-size: 11.5px",
    textContent: "FULL · 归一化 · 显示过滤框",
  });
  const detectParamsFieldset = el("fieldset", { className: "pg-detect-fieldset" }, [
    el("legend", { textContent: "检测参数（切片、坐标基准与护栏）" }),
    el("div", { className: "pg-row" }, [
      el("label", { className: "inline-field" }, [
        el("span", { textContent: "切片模式" }),
        tileModeSelect,
      ]),
      el("label", { className: "inline-field" }, [
        el("span", { id: "pg-tile-overlap-hint", textContent: "重叠比例 (0–0.4)" }),
        tileOverlapInput,
      ]),
      el("label", { className: "inline-field" }, [
        el("span", { textContent: "坐标空间" }),
        coordSpaceSelect,
      ]),
      el("label", { className: "checkbox-label" }, [
        showFilteredCheckbox,
        el("span", { textContent: "显示被护栏过滤框" }),
      ]),
    ]),
    coordSpaceHint,
    paramErrorNote,
  ]);
  const detectParamsDisclosure = el("details", { className: "fl-disclosure" }, [
    el("summary", {}, [el("span", { textContent: "检测与护栏参数" }), detectSummaryNote]),
    el("div", { className: "fl-disclosure-body" }, [detectParamsFieldset]),
  ]);

  function updateDetectSummaryNote() {
    const tileLabel = tileModeSelect.value || "FULL";
    const coordLabel = coordSpaceSelect.value === "pixels" ? "像素坐标" : "归一化";
    const filtLabel = showFilteredCheckbox.checked ? "显示过滤框" : "隐藏过滤框";
    detectSummaryNote.textContent = `${tileLabel} · ${coordLabel} · ${filtLabel}`;
  }

  function setParamError(message) {
    paramErrorNote.textContent = message || "";
    paramErrorNote.hidden = !message;
    if (message) {
      tileOverlapInput.setAttribute("aria-invalid", "true");
      tileOverlapInput.setAttribute("aria-describedby", "pg-tile-overlap-hint pg-param-error");
      detectParamsDisclosure.open = true;
    } else {
      tileOverlapInput.removeAttribute("aria-invalid");
      tileOverlapInput.setAttribute("aria-describedby", "pg-tile-overlap-hint");
    }
  }

  const targetSimBox = el("div", { className: "pg-field-stack" }, [
    el("div", { className: "pg-field" }, [
      el("div", { className: "pg-field-head" }, [
        el("label", { textContent: "自定义测试目标词" }),
        saveTargetsBtn,
      ]),
      customTargetsTextarea,
    ]),
    el("div", { className: "pg-target-picker" }, [
      el("div", { className: "pg-inspector-head" }, [
        el("strong", {
          style: "font-size: 12.5px; white-space: nowrap",
          textContent: "对象库快捷选取",
        }),
        el("div", { className: "pg-row", style: "gap: 4px" }, [targetPickerCount, clearTargetsBtn]),
      ]),
      targetSearchInput,
      targetPickerList,
    ]),
    detectParamsDisclosure,
  ]);

  const runBtn = el("button", {
    type: "button",
    className: "pg-primary pg-run-cta",
    textContent: "开始测试",
    disabled: true,
  });
  const runHintNote = el("p", {
    className: "muted-note",
    style: "font-size: 11.5px; text-align: center",
    textContent: "选择素材后可直接运行",
  });

  studioInspector.appendChild(
    el("div", { className: "pg-inspector-block" }, [
      el("div", { className: "pg-inspector-head" }, [
        el("span", { className: "pg-step-label", textContent: "模型节点" }),
        refreshEndpointsBtn,
      ]),
      endpointHint,
      endpointGrid,
    ])
  );
  studioInspector.appendChild(
    el("div", { className: "pg-inspector-block" }, [
      el("div", { className: "pg-inspector-head" }, [
        el("span", { className: "pg-step-label", textContent: "测试模式" }),
        el("div", { className: "pg-mode-group" }, [modeTargetBtn, modeFreeBtn]),
      ]),
      freePromptBox,
      targetSimBox,
    ])
  );
  studioInspector.appendChild(
    el("div", { className: "pg-inspector-footer" }, [runBtn, runHintNote])
  );

  // =========================================================================
  // Video Playback + Live SVG Overlay Controller (kept alive across runs!)
  // =========================================================================
  let videoStageRefs = null;
  let mountedVideoUrl = null;
  let videoRafId = null;
  let isScrubbingVideo = false;
  let lastOverlayFrameName = null;
  let explicitSeekFrameName = null;
  let renderedThumbSessionId = null;
  let destroyed = false;
  let metadataSeq = 0;
  let mediaSeq = 0;
  let runSeq = 0;
  let userTouchedTileMode = false;
  let userTouchedTileOverlap = false;
  let lastIsNarrow =
    typeof window !== "undefined" ? Number(window.innerWidth || 1440) <= 1180 : false;

  function stopVideoSyncLoop() {
    if (videoRafId !== null && typeof cancelAnimationFrame === "function") {
      cancelAnimationFrame(videoRafId);
    }
    videoRafId = null;
  }

  function startVideoSyncLoop() {
    if (videoRafId !== null || typeof requestAnimationFrame !== "function") {
      return;
    }
    const tick = () => {
      videoRafId = null;
      if (destroyed || !videoStageRefs) {
        return;
      }
      const vid = videoStageRefs.video;
      syncVideoOverlay({ fromPlaybackTick: true });
      if (vid && !vid.paused && !vid.ended) {
        videoRafId = requestAnimationFrame(tick);
      }
    };
    videoRafId = requestAnimationFrame(tick);
  }

  function getActiveVideoEndpointResult() {
    if (!state.lastRun || !Array.isArray(state.lastRun.results) || !state.lastRun.results.length) {
      return null;
    }
    return (
      state.lastRun.results.find(
        (r) => String(r.endpoint_id) === String(state.activeNarrowEndpointId)
      ) ?? state.lastRun.results[0]
    );
  }

  function getFramePtsMs(frame, idx = 0) {
    if (!frame) {
      return 0;
    }
    if (frame.actual_pts_ms !== null && frame.actual_pts_ms !== undefined) {
      return Number(frame.actual_pts_ms);
    }
    if (frame.target_t_ms !== null && frame.target_t_ms !== undefined) {
      return Number(frame.target_t_ms);
    }
    return Number(frame.frame_index ?? idx) * 1000;
  }

  function getEstimatedVideoDurationSec() {
    const vid = videoStageRefs?.video;
    if (vid && Number.isFinite(vid.duration) && vid.duration > 0) {
      return vid.duration;
    }
    const frames = state.session?.frames || [];
    if (frames.length) {
      const lastPts = Math.max(...frames.map((f, idx) => getFramePtsMs(f, idx)));
      return Math.max(1, (lastPts + 1000) / 1000);
    }
    return 0;
  }

  function updateVideoPlayIcon() {
    if (!videoStageRefs) {
      return;
    }
    const playing = Boolean(videoStageRefs.video && !videoStageRefs.video.paused && !videoStageRefs.video.ended);
    videoStageRefs.playBtn.replaceChildren();
    const icon = createIconSvg(
      playing ? ["M6 4h4v16H6z", "M14 4h4v16h-4z"] : ["M6 4l14 8-14 8V4z"]
    );
    if (icon) {
      videoStageRefs.playBtn.appendChild(icon);
    } else {
      videoStageRefs.playBtn.textContent = playing ? "暂停" : "播放";
    }
    videoStageRefs.playBtn.setAttribute("aria-label", playing ? "暂停视频" : "播放视频");
    videoStageRefs.playBtn.title = playing ? "暂停" : "播放（带框同步）";
  }

  function renderVideoTimelineMarkers() {
    if (!videoStageRefs) {
      return;
    }
    const host = videoStageRefs.markersHost;
    host.replaceChildren();
    const frames = state.session?.frames || [];
    const durationSec = getEstimatedVideoDurationSec();
    if (!frames.length || durationSec <= 0) {
      return;
    }
    const epResult = state.lastRunError ? null : getActiveVideoEndpointResult();
    frames.forEach((frame, idx) => {
      const ptsMs = getFramePtsMs(frame, idx);
      const pct = Math.max(1, Math.min(99, (ptsMs / (durationSec * 1000)) * 100));
      const frameResult = epResult
        ? (epResult.frames || []).find((f) => f.file_name === frame.file_name) ?? null
        : null;
      let tone = "pending";
      let tipSuffix = "待推理";
      if (frameResult) {
        const outcome = summarizeFrameOutcome(
          state.lastRun?.mode,
          epResult?.mode,
          frameResult,
          epResult?.ok,
          epResult?.error_code
        );
        tone = outcome.markerTone;
        tipSuffix = outcome.shortText;
      }
      const marker = el("button", {
        type: "button",
        className: "pg-timeline-marker",
        dataset: {
          frameName: frame.file_name,
          tone,
          active: String(frame.file_name === state.selectedFrameName),
        },
        title: `帧 #${idx + 1} · ${(ptsMs / 1000).toFixed(2)}s · ${tipSuffix}`,
        "aria-label": `跳转到关键帧 #${idx + 1} (${(ptsMs / 1000).toFixed(2)}s, ${tipSuffix})`,
      });
      marker.style.left = `${pct.toFixed(2)}%`;
      marker.addEventListener("click", (event) => {
        event.stopPropagation();
        seekVideoToFrame(frame.file_name);
      });
      host.appendChild(marker);
    });
  }

  function renderVideoMetaStrip() {
    if (!videoStageRefs) {
      return;
    }
    const strip = videoStageRefs.metaFooter;
    strip.replaceChildren();
    const run = state.lastRun;
    if (state.lastRunError || !run || !Array.isArray(run.results) || !run.results.length) {
      strip.hidden = true;
      return;
    }
    strip.hidden = false;

    const epResult = getActiveVideoEndpointResult();
    const activeFrameName = state.selectedFrameName ?? state.session?.frames?.[0]?.file_name ?? null;
    const frameResult =
      (epResult?.frames || []).find((f) => f.file_name === activeFrameName) ??
      (epResult?.frames || [])[0] ??
      null;
    const isFrameOk = Boolean(frameResult ? frameResult.ok : epResult?.ok);

    // 1. Target Class Filter Chips for live isolation on the playing video
    const chipRow = el("div", { className: "pg-filter-chip-strip" });
    const detections =
      isFrameOk && run.mode !== "FREE_PROMPT" && Array.isArray(frameResult?.detections)
        ? frameResult.detections
        : [];
    const activeDets = detections.filter((d) => {
      const isSuppressed = d.suppressed_by !== null && d.suppressed_by !== undefined;
      const isFiltered = d.filtered_reason !== null && d.filtered_reason !== undefined;
      return !isSuppressed && (!isFiltered || state.showFiltered);
    });

    const targetMap = new Map();
    for (const det of activeDets) {
      const key = String(det.target_id ?? det.target_name ?? "");
      if (!key) {
        continue;
      }
      const existing = targetMap.get(key) || {
        key,
        name: String(det.target_name || det.target_id),
        color: colorForTarget(det.target_id),
        count: 0,
      };
      existing.count += 1;
      targetMap.set(key, existing);
    }

    if (state.filterTargetKey !== null && !targetMap.has(String(state.filterTargetKey))) {
      state.filterTargetKey = null;
    }

    if (targetMap.size > 0) {
      const allChip = el("button", {
        type: "button",
        className: "pg-target-chip",
        textContent: `全部目标 (${activeDets.length})`,
      });
      allChip.setAttribute("aria-pressed", String(state.filterTargetKey === null));
      allChip.addEventListener("click", () => {
        state.filterTargetKey = null;
        syncVideoOverlay();
        renderVideoMetaStrip();
        renderResults();
      });
      chipRow.appendChild(allChip);

      for (const item of targetMap.values()) {
        const swatch = el("span", { className: "pg-target-swatch", "aria-hidden": "true" });
        swatch.style.background = item.color;
        const active = state.filterTargetKey !== null && String(state.filterTargetKey) === item.key;
        const chip = el(
          "button",
          {
            type: "button",
            className: "pg-target-chip",
          },
          [swatch, el("span", { textContent: `${item.name} (${item.count})` })]
        );
        chip.setAttribute("aria-pressed", String(active));
        chip.addEventListener("click", () => {
          state.filterTargetKey = active ? null : item.key;
          syncVideoOverlay();
          renderVideoMetaStrip();
          renderResults();
        });
        chipRow.appendChild(chip);
      }
    } else {
      const emptyMetaText = !isFrameOk
        ? "当前节点在该采样帧推理失败，无可用检测框。"
        : run.mode === "FREE_PROMPT"
          ? "自由提示词模式 · 请在下方查看模型文本回复。"
          : epResult?.mode === "CLASSIFICATION"
            ? "当前节点为分类模式，可在下方查看逐目标判定结果。"
            : "当前关键帧无可见检测框。";
      chipRow.appendChild(
        el("span", {
          className: "muted-note",
          style: "font-size: 12px",
          textContent: emptyMetaText,
        })
      );
    }
    strip.appendChild(chipRow);

    // 2. Endpoint switcher pills when multiple models were tested
    if (run.results.length > 1) {
      const epGroup = el("div", { className: "pg-filter-chip-strip" });
      for (const r of run.results) {
        const eid = String(r.endpoint_id);
        const active = eid === String(epResult?.endpoint_id);
        const btn = el("button", {
          type: "button",
          className: "pg-target-chip",
          textContent: r.endpoint_name || eid,
        });
        btn.setAttribute("aria-pressed", String(active));
        btn.addEventListener("click", () => {
          state.activeNarrowEndpointId = eid;
          state.filterTargetKey = null;
          renderVideoTimelineMarkers();
          syncVideoOverlay();
          renderVideoMetaStrip();
          renderResults();
        });
        epGroup.appendChild(btn);
      }
      strip.appendChild(epGroup);
    }
  }

  function syncVideoOverlay({ fromPlaybackTick = false, isExplicitSeek = false } = {}) {
    if (!videoStageRefs) {
      return;
    }
    if (fromPlaybackTick) {
      explicitSeekFrameName = null;
    }
    const { video, svgOverlay, canvasBox, hudLeft, hudDot, hudText, timeReadout, scrubber, markersHost } =
      videoStageRefs;
    const durationSec = getEstimatedVideoDurationSec();
    const currentSec = video && Number.isFinite(video.currentTime) ? video.currentTime : 0;
    timeReadout.textContent = `${formatVideoTime(currentSec)} / ${formatVideoTime(durationSec)}`;
    if (!isScrubbingVideo && durationSec > 0) {
      scrubber.value = String(Math.max(0, Math.min(1000, Math.round((currentSec / durationSec) * 1000))));
    }

    const frames = state.session?.frames || [];
    const currentMs = currentSec * 1000;
    const matched = findActiveVideoFrame(frames, currentMs);
    const activeFrame = matched?.frame ?? null;
    const deltaMs = matched ? Math.abs(currentMs - matched.ptsMs) : Infinity;
    const isWithinTolerance =
      Boolean(matched) &&
      (deltaMs <= 250 ||
        (isExplicitSeek && activeFrame?.file_name === explicitSeekFrameName) ||
        (explicitSeekFrameName !== null &&
          activeFrame?.file_name === explicitSeekFrameName &&
          Boolean(video?.paused)));

    const epResult = getActiveVideoEndpointResult();
    const frameResult =
      activeFrame && epResult
        ? (epResult.frames || []).find((f) => f.file_name === activeFrame.file_name) ?? null
        : null;

    // Keep exact aspect ratio so SVG viewBox aligns 1:1 with the rendered video pixels.
    const frameW = Number(frameResult?.width || activeFrame?.width || video?.videoWidth || 0);
    const frameH = Number(frameResult?.height || activeFrame?.height || video?.videoHeight || 0);
    if (frameW > 0 && frameH > 0) {
      canvasBox.style.aspectRatio = `${frameW} / ${frameH}`;
    }

    if (svgOverlay) {
      if (
        state.showVideoBoxes &&
        isWithinTolerance &&
        !state.lastRunError &&
        state.lastRun?.mode !== "FREE_PROMPT" &&
        frameResult &&
        frameResult.ok &&
        frameW > 0 &&
        frameH > 0
      ) {
        renderBboxOverlayIntoSvg(svgOverlay, frameW, frameH, frameResult.detections || [], {
          showFiltered: state.showFiltered,
          onlyTargetId: state.filterTargetKey,
        });
      } else {
        svgOverlay.replaceChildren();
      }
    }

    // Update top-left live HUD status pill
    if (state.running) {
      hudLeft.dataset.tone = "running";
      hudText.textContent = `并发推理中 · 正在分析 ${frames.length || "视频"} 关键帧...`;
    } else if (!state.session) {
      hudLeft.dataset.tone = "idle";
      hudText.textContent = "本地视频预览 · 点击右侧“开始测试”自动抽帧并叠框";
    } else if (state.lastRunError) {
      hudLeft.dataset.tone = "error";
      hudText.textContent = `本次试测失败：${state.lastRunError.message}`;
    } else if (!state.lastRun) {
      hudLeft.dataset.tone = "idle";
      hudText.textContent = matched
        ? `抽帧就绪 · 帧 #${matched.index + 1}/${frames.length} · ${(matched.ptsMs / 1000).toFixed(2)}s`
        : `已抽帧 ${frames.length} 帧 · 待运行测试`;
    } else if (frameResult) {
      if (!isWithinTolerance && matched) {
        hudLeft.dataset.tone = "idle";
        hudText.textContent =
          `非采样时刻 · 最近采样帧 #${matched.index + 1} (${(matched.ptsMs / 1000).toFixed(2)}s)，已隐藏叠框`;
      } else {
        const epName = epResult?.endpoint_name || epResult?.endpoint_id || "模型";
        const ptsSecText = matched ? `${(matched.ptsMs / 1000).toFixed(2)}s` : "—";
        const outcome = summarizeFrameOutcome(
          state.lastRun?.mode,
          epResult?.mode,
          frameResult,
          epResult?.ok,
          epResult?.error_code
        );
        hudLeft.dataset.tone = outcome.hudTone;
        const hiddenSuffix =
          outcome.ok &&
          state.lastRun?.mode !== "FREE_PROMPT" &&
          epResult?.mode !== "CLASSIFICATION" &&
          !state.showVideoBoxes
            ? "（叠框已隐藏）"
            : "";
        hudText.textContent =
          `${epName} · 帧 #${(matched?.index ?? 0) + 1}/${frames.length} · ${ptsSecText} · ` +
          `${outcome.hudOutcomeText}${hiddenSuffix}`;
      }
    } else {
      hudLeft.dataset.tone = "idle";
      hudText.textContent = "等待当前关键帧结果";
    }
    void hudDot;

    // Sync active marker ring, thumbnail highlight, and comparison cards without tearing down video DOM
    const matchedName = activeFrame?.file_name ?? null;
    for (const m of markersHost.querySelectorAll(".pg-timeline-marker")) {
      m.dataset.active = String(m.dataset.frameName === matchedName);
    }
    if (matchedName && matchedName !== lastOverlayFrameName) {
      lastOverlayFrameName = matchedName;
      state.selectedFrameName = matchedName;
      syncThumbSelectionInPlace();
      renderVideoMetaStrip();
      renderResults();
    }
  }

  function seekVideoToFrame(frameName) {
    const frames = state.session?.frames || [];
    const idx = frames.findIndex((f) => f.file_name === frameName);
    if (idx < 0) {
      return;
    }
    const frame = frames[idx];
    state.selectedFrameName = frame.file_name;
    lastOverlayFrameName = frame.file_name;
    explicitSeekFrameName = frame.file_name;
    syncThumbSelectionInPlace();
    if (videoStageRefs?.video) {
      const ptsSec = getFramePtsMs(frame, idx) / 1000;
      try {
        videoStageRefs.video.currentTime = ptsSec;
      } catch {
        // ignore if metadata not yet loaded
      }
    }
    syncVideoOverlay({ isExplicitSeek: true });
    renderVideoMetaStrip();
    renderResults();
  }

  function stepVideoKeyframe(delta) {
    const frames = state.session?.frames || [];
    if (!frames.length) {
      return;
    }
    const curIdx = frames.findIndex((f) => f.file_name === state.selectedFrameName);
    const baseIdx = curIdx >= 0 ? curIdx : 0;
    const nextIdx = Math.max(0, Math.min(frames.length - 1, baseIdx + delta));
    seekVideoToFrame(frames[nextIdx].file_name);
  }

  function buildVideoStudio(mediaUrl) {
    const video = el("video", {
      className: "pg-video-el",
      src: mediaUrl,
      playsInline: true,
      preload: "metadata",
    });
    video.loop = state.videoLoop;
    video.playbackRate = state.videoPlaybackRate;

    let svgOverlay = null;
    if (typeof document.createElementNS === "function") {
      svgOverlay = document.createElementNS(SVG_NS, "svg");
      svgOverlay.setAttribute("class", "pg-video-svg-overlay");
      svgOverlay.setAttribute("role", "img");
      svgOverlay.setAttribute("aria-label", "视频实时检测框叠加层");
    }

    const canvasBox = el("div", { className: "pg-video-canvas-box" }, [video, svgOverlay]);
    const hudDot = el("span", { className: "pg-stage-hud-dot", "aria-hidden": "true" });
    const hudText = el("span", { textContent: "本地视频预览 · 正在加载视频元数据..." });
    const hudLeft = el("div", { className: "pg-stage-hud", dataset: { tone: "idle" } }, [
      hudDot,
      hudText,
    ]);

    const toggleBoxesBtn = el("button", {
      type: "button",
      className: "pg-stage-hud-btn",
      textContent: state.showVideoBoxes ? "叠框: 开" : "叠框: 关",
    });
    toggleBoxesBtn.setAttribute("aria-pressed", String(state.showVideoBoxes));
    toggleBoxesBtn.addEventListener("click", () => {
      state.showVideoBoxes = !state.showVideoBoxes;
      toggleBoxesBtn.setAttribute("aria-pressed", String(state.showVideoBoxes));
      toggleBoxesBtn.textContent = state.showVideoBoxes ? "叠框: 开" : "叠框: 关";
      syncVideoOverlay();
    });

    const viewport = el("div", { className: "pg-video-viewport" }, [
      canvasBox,
      hudLeft,
      el("div", { className: "pg-stage-hud-right" }, [toggleBoxesBtn]),
    ]);

    const playBtn = el("button", { type: "button", className: "pg-vid-btn pg-vid-play-btn" });
    const prevKfBtn = el("button", {
      type: "button",
      className: "pg-vid-btn",
      title: "上一个关键帧",
      "aria-label": "上一关键帧",
    });
    const prevIcon = createIconSvg(["m15 18-6-6 6-6"]);
    if (prevIcon) {
      prevKfBtn.appendChild(prevIcon);
    } else {
      prevKfBtn.textContent = "上一帧";
    }
    const nextKfBtn = el("button", {
      type: "button",
      className: "pg-vid-btn",
      title: "下一个关键帧",
      "aria-label": "下一关键帧",
    });
    const nextIcon = createIconSvg(["m9 18 6-6-6-6"]);
    if (nextIcon) {
      nextKfBtn.appendChild(nextIcon);
    } else {
      nextKfBtn.textContent = "下一帧";
    }
    const timeReadout = el("span", { className: "pg-video-time", textContent: "00:00.0 / 00:00.0" });
    const scrubber = el("input", {
      className: "pg-video-scrubber",
      type: "range",
      min: "0",
      max: "1000",
      value: "0",
      "aria-label": "视频播放进度",
    });
    const markersHost = el("div", { className: "pg-timeline-markers" });
    const timelineWrap = el("div", { className: "pg-video-timeline-wrap" }, [scrubber, markersHost]);

    const speedSteps = [0.5, 1, 1.5];
    const speedBtn = el("button", {
      type: "button",
      className: "pg-vid-btn",
      textContent: `${state.videoPlaybackRate}x`,
      title: "切换播放倍速",
    });
    const loopBtn = el("button", {
      type: "button",
      className: "pg-vid-btn",
      textContent: "循环",
    });
    loopBtn.setAttribute("aria-pressed", String(state.videoLoop));
    const muteBtn = el("button", {
      type: "button",
      className: "pg-vid-btn",
      textContent: "静音",
    });
    muteBtn.setAttribute("aria-pressed", String(Boolean(video.muted)));

    const togglePlay = () => {
      if (video.paused || video.ended) {
        const p = video.play?.();
        if (p && typeof p.catch === "function") {
          p.catch(() => {});
        }
      } else {
        video.pause?.();
      }
    };
    playBtn.addEventListener("click", togglePlay);
    video.addEventListener("click", togglePlay);
    prevKfBtn.addEventListener("click", () => stepVideoKeyframe(-1));
    nextKfBtn.addEventListener("click", () => stepVideoKeyframe(1));

    scrubber.addEventListener("input", () => {
      isScrubbingVideo = true;
      explicitSeekFrameName = null;
      const dur = getEstimatedVideoDurationSec();
      if (dur > 0) {
        const targetSec = (Number(scrubber.value) / 1000) * dur;
        try {
          video.currentTime = targetSec;
        } catch {
          // ignore
        }
        syncVideoOverlay();
      }
    });
    scrubber.addEventListener("change", () => {
      isScrubbingVideo = false;
      explicitSeekFrameName = null;
      syncVideoOverlay();
    });

    speedBtn.addEventListener("click", () => {
      const idx = speedSteps.indexOf(state.videoPlaybackRate);
      state.videoPlaybackRate = speedSteps[(idx + 1) % speedSteps.length];
      video.playbackRate = state.videoPlaybackRate;
      speedBtn.textContent = `${state.videoPlaybackRate}x`;
    });
    loopBtn.addEventListener("click", () => {
      state.videoLoop = !state.videoLoop;
      video.loop = state.videoLoop;
      loopBtn.setAttribute("aria-pressed", String(state.videoLoop));
    });
    muteBtn.addEventListener("click", () => {
      video.muted = !video.muted;
      muteBtn.setAttribute("aria-pressed", String(video.muted));
    });

    video.addEventListener("loadedmetadata", () => {
      if (video.videoWidth > 0 && video.videoHeight > 0) {
        canvasBox.style.aspectRatio = `${video.videoWidth} / ${video.videoHeight}`;
      }
      renderVideoTimelineMarkers();
      syncVideoOverlay();
    });
    video.addEventListener("play", () => {
      updateVideoPlayIcon();
      startVideoSyncLoop();
    });
    video.addEventListener("pause", () => {
      stopVideoSyncLoop();
      updateVideoPlayIcon();
      syncVideoOverlay();
      renderResults();
    });
    video.addEventListener("ended", () => {
      stopVideoSyncLoop();
      updateVideoPlayIcon();
      syncVideoOverlay();
      renderResults();
    });
    video.addEventListener("timeupdate", () => syncVideoOverlay({ fromPlaybackTick: true }));
    video.addEventListener("seeked", () => syncVideoOverlay());
    video.addEventListener("error", () => {
      if (destroyed || state.localMediaUrl !== mediaUrl) {
        return;
      }
      invalidateBrokenUploadFile(
        "无法解码所选视频文件，请确认文件未损坏且为有效的 MP4/MOV/WebM 短视频。"
      );
    });

    const controlsBar = el("div", { className: "pg-video-controls" }, [
      playBtn,
      prevKfBtn,
      nextKfBtn,
      timeReadout,
      timelineWrap,
      speedBtn,
      loopBtn,
      muteBtn,
    ]);
    const metaFooter = el("div", { className: "pg-video-meta-strip", hidden: true });
    const rootEl = el("div", { className: "pg-video-studio" }, [viewport, controlsBar, metaFooter]);

    videoStageRefs = {
      rootEl,
      canvasBox,
      video,
      svgOverlay,
      hudLeft,
      hudDot,
      hudText,
      playBtn,
      timeReadout,
      scrubber,
      markersHost,
      metaFooter,
    };
    updateVideoPlayIcon();
    return rootEl;
  }

  function renderLiveStage() {
    const canShowVideoPlayer =
      state.localMediaKind === "video" &&
      Boolean(state.localMediaUrl) &&
      state.stageView === "video";
    const hasVideoSwitch = state.localMediaKind === "video" && Boolean(state.localMediaUrl);
    stageModeGroup.hidden = !hasVideoSwitch;
    stageVideoBtn.setAttribute("aria-pressed", String(state.stageView === "video"));
    stageFramesBtn.setAttribute("aria-pressed", String(state.stageView === "frames"));

    if (canShowVideoPlayer) {
      liveStageShell.hidden = false;
      if (mountedVideoUrl !== state.localMediaUrl || !videoStageRefs) {
        stopVideoSyncLoop();
        mountedVideoUrl = state.localMediaUrl;
        lastOverlayFrameName = null;
        liveStageShell.replaceChildren();
        liveStageShell.appendChild(buildVideoStudio(state.localMediaUrl));
      }
      renderVideoTimelineMarkers();
      syncVideoOverlay();
      renderVideoMetaStrip();
      return;
    }

    // Not in active video playback view: pause video loop if mounted
    stopVideoSyncLoop();
    if (videoStageRefs?.video && !videoStageRefs.video.paused) {
      videoStageRefs.video.pause?.();
    }
    mountedVideoUrl = null;
    videoStageRefs = null;
    liveStageShell.replaceChildren();

    // Case A: Local image selected (instant preview before upload or when switching to a new file)
    if (
      !state.invalidUploadFile &&
      state.localMediaKind === "image" &&
      state.localMediaUrl &&
      (!state.session || state.pendingUnuploadedFile)
    ) {
      liveStageShell.hidden = false;
      const capturedUrl = state.localMediaUrl;
      const hud = el("div", { className: "pg-stage-hud", dataset: { tone: "idle" } }, [
        el("span", { className: "pg-stage-hud-dot", "aria-hidden": "true" }),
        el("span", { textContent: "本地图片预览 · 点击右侧“开始测试”自动 EXIF 正立并推理" }),
      ]);
      const img = el("img", {
        className: "pg-local-img-el",
        src: capturedUrl,
        alt: getSelectedUploadFile()?.name || "本地预览图片",
      });
      img.addEventListener("error", () => {
        if (destroyed || state.localMediaUrl !== capturedUrl) {
          return;
        }
        invalidateBrokenUploadFile(
          "无法解码上传图像，请确认文件未损坏且为有效的 JPG/PNG/WebP 图片。"
        );
      });
      liveStageShell.appendChild(el("div", { className: "pg-local-img-stage" }, [img, hud]));
      return;
    }

    // Case B: Uploaded session exists, before inference -> show EXIF-baked server frame on dark stage
    if (state.session && !state.lastRun) {
      liveStageShell.hidden = false;
      liveStageShell.appendChild(el("div", { className: "pg-raw-stage-wrap" }, [rawPreviewHost]));
      renderRawPreviewOnly();
      return;
    }

    // Case C: Uploaded session + results already displayed in resultsSection below (image or frames mode)
    if (state.session && state.lastRun) {
      liveStageShell.hidden = true;
      return;
    }

    // Case D: Empty state -> avoid duplicate empty box; single unified dropzone handles intake
    liveStageShell.hidden = true;
  }

  function setLocalPreviewFile(file) {
    stopVideoSyncLoop();
    if (videoStageRefs?.video && !videoStageRefs.video.paused) {
      videoStageRefs.video.pause?.();
    }
    safeRevokeObjectUrl(state.localMediaUrl);
    state.localMediaUrl = null;
    state.localMediaKind = null;
    mountedVideoUrl = null;
    videoStageRefs = null;
    lastOverlayFrameName = null;
    state.filterTargetKey = null;

    if (file) {
      const isVid = isVideoFileName(file.name);
      state.localMediaKind = isVid ? "video" : "image";
      state.localMediaUrl = safeCreateObjectUrl(file);
      state.stageView = isVid ? "video" : "frames";
    }
  }

  function syncDropzoneLabel() {
    const picked = getSelectedUploadFile();
    if (picked) {
      const kind = isVideoFileName(picked.name) ? "短视频" : "图片";
      const sizeText =
        typeof picked.size === "number" && picked.size >= 0 ? ` · ${formatBytes(picked.size)}` : "";
      uploadDropzone.dataset.compact = "true";
      dropzoneTitle.textContent = picked.name;
      dropzoneSub.textContent = state.pendingUnuploadedFile
        ? `已选${kind}${sizeText}（舞台已预览）· 可直接点击右侧“开始测试”或先点击“上传素材”`
        : `已加载${kind}${sizeText} · 可随时调整参数重跑或更换素材`;
      dropzoneCta.textContent = "更换文件";
    } else {
      uploadDropzone.dataset.compact = "false";
      dropzoneTitle.textContent = "拖入图片或短视频至此，或点击选择";
      dropzoneSub.textContent = "JPG / PNG / WebP（<= 30 MB，自动 EXIF 正立） · MP4 / MOV / WebM（<= 500 MB）";
      dropzoneCta.textContent = "选择文件";
    }
  }

  function syncVideoOptionsVisibility() {
    const pickedFile = getSelectedUploadFile();
    const showVideoOpts = pickedFile
      ? isVideoFileName(pickedFile.name)
      : state.session?.media_type === "VIDEO";
    videoOptionsGroup.hidden = !showVideoOpts;
    syncDropzoneLabel();
    updateControlsState();
  }

  function invalidateBrokenUploadFile(message) {
    state.invalidUploadFile = true;
    state.pendingUnuploadedFile = false;
    state.videoExtractParamsDirty = false;
    droppedFile = null;
    try {
      fileInput.value = "";
    } catch {
      // ignore if read-only in mock DOM
    }
    if (Array.isArray(fileInput.files)) {
      fileInput.files = [];
    }
    setLocalPreviewFile(null);
    setUploadError(
      message || "无法解码上传图像，请确认文件未损坏且为有效的 JPG/PNG/WebP 图片或短视频。"
    );
    syncVideoOptionsVisibility();
    renderLiveStage();
    updateControlsState();
  }

  function updateControlsState() {
    const pickedFile = getSelectedUploadFile();
    const hasMedia = Boolean(state.session || (!state.invalidUploadFile && pickedFile));
    const customWords = parseCustomTargetWords(customTargetsTextarea.value);
    uploadBtn.disabled = state.uploading || state.running || state.clearing;
    uploadBtn.textContent = state.uploading ? "上传处理中..." : "上传素材";
    clearSessionBtn.disabled = !state.session || state.running || state.uploading || state.clearing;
    clearSessionBtn.textContent = state.clearing ? "清理中..." : "清理当前会话";
    saveTargetsBtn.disabled = state.savingTargets || customWords.length === 0;
    saveTargetsBtn.textContent = state.savingTargets ? "保存中..." : "存入对象库";
    runBtn.disabled =
      state.running ||
      state.uploading ||
      state.clearing ||
      !hasMedia ||
      state.selectedEndpointIds.size === 0;
    runBtn.textContent = state.uploading
      ? "上传抽帧中..."
      : state.running
        ? "并发测试运行中..."
        : "开始测试";
    if (state.clearing) {
      runHintNote.textContent = "正在清理当前会话...";
    } else if (state.uploading) {
      runHintNote.textContent =
        state.localMediaKind === "video"
          ? "正在上传视频并抽取关键帧，请稍候..."
          : "正在上传并预处理素材，请稍候...";
    } else if (state.running) {
      runHintNote.textContent = `并发测试运行中 · 正在等待 ${state.selectedEndpointIds.size} 个模型节点返回结果...`;
    } else if (state.invalidUploadFile) {
      runHintNote.textContent = "当前所选素材无效或解码失败，请重新选择完好的图片或短视频";
    } else if (!hasMedia) {
      runHintNote.textContent = "请先在左侧选择图片或短视频素材";
    } else if (state.selectedEndpointIds.size === 0) {
      runHintNote.textContent = "请至少勾选 1 个已启用的模型节点";
    } else if (state.pendingUnuploadedFile || !state.session) {
      runHintNote.textContent =
        state.localMediaKind === "video"
          ? `点击后将自动抽帧并向 ${state.selectedEndpointIds.size} 个节点推理，结果同步叠框到视频`
          : `点击后将自动上传并向 ${state.selectedEndpointIds.size} 个节点并发推理`;
    } else if (state.videoExtractParamsDirty) {
      runHintNote.textContent = `抽帧参数已修改 · 点击后将按新参数重新抽帧并向 ${state.selectedEndpointIds.size} 个节点推理`;
    } else {
      runHintNote.textContent = `已就绪 · 将向 ${state.selectedEndpointIds.size} 个模型节点并发推理`;
    }
  }

  function renderModeVisibility() {
    const isFree = state.mode === "FREE_PROMPT";
    modeTargetBtn.setAttribute("aria-pressed", String(!isFree));
    modeFreeBtn.setAttribute("aria-pressed", String(isFree));
    freePromptBox.hidden = !isFree;
    targetSimBox.hidden = isFree;
  }

  function renderEndpoints() {
    endpointGrid.replaceChildren();
    const enabled = state.endpoints.filter((ep) => ep.enabled && !ep.archived);
    const validIds = new Set(enabled.map((ep) => String(ep.endpoint_id)));
    for (const id of [...state.selectedEndpointIds]) {
      if (!validIds.has(id)) {
        state.selectedEndpointIds.delete(id);
      }
    }
    if (state.selectedEndpointIds.size === 0 && enabled.length > 0) {
      state.selectedEndpointIds.add(String(enabled[0].endpoint_id));
    }

    if (!enabled.length) {
      endpointHint.textContent = "暂无已启用的模型节点，请先在设置页添加并启用模型节点。";
      endpointHint.hidden = false;
      updateControlsState();
      return;
    }
    endpointHint.hidden = true;

    for (const ep of enabled) {
      const epId = String(ep.endpoint_id);
      const checked = state.selectedEndpointIds.has(epId);
      const checkbox = el("input", { type: "checkbox", checked });
      const card = el(
        "label",
        { className: "pg-endpoint-card", dataset: { selected: String(checked) } },
        [
          checkbox,
          el("div", {}, [
            el("div", { className: "pg-endpoint-title", textContent: ep.name || epId }),
            el("div", {
              className: "pg-endpoint-meta",
              textContent: `${ep.model || "—"} · ${ep.mode || "—"} · ${ep.parser_profile || "—"} · 并发 ${ep.max_concurrency ?? "—"}`,
            }),
          ]),
        ]
      );
      checkbox.addEventListener("change", () => {
        if (checkbox.checked) {
          state.selectedEndpointIds.add(epId);
        } else {
          state.selectedEndpointIds.delete(epId);
        }
        card.dataset.selected = String(checkbox.checked);
        updateControlsState();
      });
      endpointGrid.appendChild(card);
    }
    updateControlsState();
  }

  function renderTargetPicker() {
    targetPickerList.replaceChildren();
    const activeTargets = state.targets.filter((t) => !t.archived);
    const activeTargetIds = new Set(activeTargets.map((t) => String(t.target_id)));
    for (const id of [...state.selectedTargetIds]) {
      if (!activeTargetIds.has(String(id))) {
        state.selectedTargetIds.delete(id);
      }
    }
    targetPickerCount.textContent = `已选对象库目标: ${state.selectedTargetIds.size}`;
    clearTargetsBtn.disabled = state.selectedTargetIds.size === 0;
    const query = state.targetSearch.trim().toLowerCase();
    const filtered = query
      ? activeTargets.filter((t) => {
          const name = String(t.name || "").toLowerCase();
          const group = String(t.group_name || "").toLowerCase();
          const desc = String(t.description || "").toLowerCase();
          return name.includes(query) || group.includes(query) || desc.includes(query);
        })
      : activeTargets;

    if (!filtered.length) {
      targetPickerList.appendChild(
        el("span", {
          className: "muted-note",
          textContent: activeTargets.length ? "无匹配对象库目标。" : "对象库为空或尚未加载。",
        })
      );
      return;
    }

    for (const target of filtered.slice(0, 120)) {
      const tid = String(target.target_id);
      const checkbox = el("input", {
        type: "checkbox",
        checked: state.selectedTargetIds.has(tid),
      });
      checkbox.addEventListener("change", () => {
        if (checkbox.checked) {
          state.selectedTargetIds.add(tid);
        } else {
          state.selectedTargetIds.delete(tid);
        }
        targetPickerCount.textContent = `已选对象库目标: ${state.selectedTargetIds.size}`;
        clearTargetsBtn.disabled = state.selectedTargetIds.size === 0;
      });
      const labelText = target.group_name
        ? `${target.name} (${target.group_name})`
        : String(target.name);
      targetPickerList.appendChild(
        el("label", { className: "checkbox-label" }, [checkbox, el("span", { textContent: labelText })])
      );
    }
  }

  function getSelectedSessionFrame() {
    if (!state.session || !Array.isArray(state.session.frames) || !state.session.frames.length) {
      return null;
    }
    return (
      state.session.frames.find((f) => f.file_name === state.selectedFrameName) ??
      state.session.frames[0]
    );
  }

  function bestEffortDeleteSession(sid) {
    if (!sid) {
      return;
    }
    apiFetch(`/api/playground/sessions/${encodeURIComponent(sid)}`, {
      method: "DELETE",
    }).catch(() => {});
  }

  function renderRawPreviewOnly() {
    rawPreviewHost.replaceChildren();
    if (!state.session) {
      return;
    }
    const activeFrame = getSelectedSessionFrame();
    if (!state.lastRun && activeFrame) {
      const caption = el("p", {
        className: "muted-note",
        textContent:
          `正立坐标基准预览: ${activeFrame.file_name} (${activeFrame.width}x${activeFrame.height})` +
          (activeFrame.target_t_ms !== null && activeFrame.target_t_ms !== undefined
            ? ` · PTS: ${formatPtsMs(activeFrame.actual_pts_ms)}`
            : ""),
      });
      const stageWrap = el("div");
      renderBboxViewer(
        stageWrap,
        {
          file_name: activeFrame.file_name,
          width: activeFrame.width,
          height: activeFrame.height,
          detections: [],
        },
        { imageUrl: activeFrame.image_url, showFiltered: false, maxHeight: "26rem" }
      );
      rawPreviewHost.appendChild(caption);
      rawPreviewHost.appendChild(stageWrap);
    }
  }

  function syncThumbSelectionInPlace() {
    for (const btn of thumbStrip.querySelectorAll(".pg-thumb-btn")) {
      if (btn.dataset.frameName === state.selectedFrameName) {
        btn.setAttribute("aria-current", "true");
      } else {
        btn.removeAttribute("aria-current");
      }
    }
  }

  function renderSessionFrames() {
    if (!state.session) {
      renderedThumbSessionId = null;
      thumbStrip.replaceChildren();
      rawPreviewHost.replaceChildren();
      sessionMetaLine.textContent =
        "尚未上传测试素材。支持单张图片（自动 EXIF 方向烘焙，<= 30 MB）或短视频（<= 500 MB）。";
      thumbStrip.hidden = true;
      renderLiveStage();
      updateControlsState();
      return;
    }

    const frames = state.session.frames || [];
    const activeFrame = getSelectedSessionFrame();
    if (activeFrame) {
      state.selectedFrameName = activeFrame.file_name;
    }

    sessionMetaLine.textContent =
      `会话 ${state.session.session_id} · ${state.session.media_type} · ${state.session.original_filename} · ` +
      `${frames.length} 帧 · 占用 ${formatBytes(state.session.size_bytes)}`;

    if (renderedThumbSessionId !== state.session.session_id) {
      renderedThumbSessionId = state.session.session_id;
      thumbStrip.replaceChildren();
      if (frames.length > 1) {
        thumbStrip.hidden = false;
        for (const frame of frames) {
          const img = el("img", {
            className: "pg-thumb-img",
            src: frame.image_url,
            alt: frame.file_name,
            loading: "lazy",
          });
          const label =
            frame.target_t_ms !== null && frame.target_t_ms !== undefined
              ? `#${frame.frame_index + 1} · ${(frame.target_t_ms / 1000).toFixed(1)}s`
              : `#${frame.frame_index + 1} · ${frame.file_name}`;
          const btn = el(
            "button",
            {
              type: "button",
              className: "pg-thumb-btn",
              dataset: { frameName: frame.file_name },
            },
            [img, el("span", { className: "pg-thumb-label", textContent: label })]
          );
          btn.addEventListener("click", () => {
            if (state.localMediaKind === "video" && state.stageView === "video" && videoStageRefs) {
              seekVideoToFrame(frame.file_name);
              return;
            }
            if (state.selectedFrameName === frame.file_name) {
              return;
            }
            state.selectedFrameName = frame.file_name;
            syncThumbSelectionInPlace();
            renderLiveStage();
            renderResults();
          });
          thumbStrip.appendChild(btn);
        }
      } else {
        thumbStrip.hidden = true;
      }
    }

    syncThumbSelectionInPlace();
    renderLiveStage();
    updateControlsState();
  }

  function renderDetectionRows(frameResult) {
    const detections = Array.isArray(frameResult.detections) ? frameResult.detections : [];
    const table = el("table", { className: "data-table" }, [
      el("thead", {}, [
        el("tr", {}, [
          el("th", { textContent: "目标" }),
          el("th", { textContent: "状态 / 过滤原因" }),
          el("th", { textContent: "坐标 (x, y, w, h)" }),
          el("th", { textContent: "置信度" }),
          el("th", { textContent: "切片" }),
        ]),
      ]),
    ]);
    const tbody = el("tbody");
    if (!detections.length) {
      tbody.appendChild(
        el("tr", {}, [
          el("td", {
            colSpan: 5,
            className: "muted-note",
            textContent: "无检测框记录。",
          }),
        ])
      );
    } else {
      for (const det of detections) {
        let statusText = "有效";
        if (det.filtered_reason) {
          statusText = `已过滤: ${det.filtered_reason}`;
        } else if (det.suppressed_by !== null && det.suppressed_by !== undefined) {
          statusText = `NMS 抑制 (#${det.suppressed_by})`;
        } else if (det.touches_tile_edge) {
          statusText = "有效 (触切片边)";
        }
        const coordText = `${Number(det.x).toFixed(1)}, ${Number(det.y).toFixed(1)}, ${Number(det.w).toFixed(1)}, ${Number(det.h).toFixed(1)}`;
        const confText =
          det.confidence !== null && det.confidence !== undefined
            ? Number(det.confidence).toFixed(3)
            : "—";
        tbody.appendChild(
          el("tr", {}, [
            el("td", { className: "pg-col-nowrap", textContent: det.target_name || det.target_id }),
            el("td", { className: "pg-col-wrap", textContent: statusText }),
            el("td", { className: "pg-col-wrap", textContent: coordText }),
            el("td", { className: "pg-col-nowrap", textContent: confText }),
            el("td", { className: "pg-col-nowrap", textContent: String(det.tile_index ?? 0) }),
          ])
        );
      }
    }
    table.appendChild(tbody);
    return el("div", { className: "pg-table-scroll" }, [table]);
  }

  function renderJudgmentTable(frameResult) {
    const judgments = Array.isArray(frameResult.judgments) ? frameResult.judgments : [];
    const table = el("table", { className: "data-table" }, [
      el("thead", {}, [
        el("tr", {}, [
          el("th", { textContent: "目标" }),
          el("th", { textContent: "判定" }),
          el("th", { textContent: "视图覆盖" }),
          el("th", { textContent: "原因" }),
        ]),
      ]),
    ]);
    const tbody = el("tbody");
    for (const item of judgments) {
      const pill = el("span", {
        className: "label-pill",
        dataset: { state: item.status },
        textContent: formatTargetLabel(item),
      });
      const judged = Number(item.positive_views || 0) + Number(item.negative_views || 0);
      const cov = `${judged}/${item.total_views ?? 1}${item.partial_coverage ? "（不完整）" : ""}`;
      tbody.appendChild(
        el("tr", {}, [
          el("td", { className: "pg-col-nowrap", textContent: item.name || item.target_id }),
          el("td", { className: "pg-col-nowrap" }, [pill]),
          el("td", { className: "pg-col-nowrap", textContent: cov }),
          el("td", { className: "pg-col-wrap", textContent: item.reasons?.length ? item.reasons.join("; ") : "—" }),
        ])
      );
    }
    table.appendChild(tbody);
    return el("div", { className: "pg-table-scroll" }, [table]);
  }

  function renderResults() {
    const activeEl = document.activeElement;
    const focusKeyToRestore =
      activeEl && isNodeInside(resultsSection, activeEl) && activeEl.dataset?.pgFocusKey
        ? String(activeEl.dataset.pgFocusKey)
        : null;

    compareGrid.replaceChildren();
    compareSummaryBar.replaceChildren();

    const activeSessionFrame = getSelectedSessionFrame();
    const activeFrameName =
      state.selectedFrameName ??
      (state.lastRun?.frames?.[0]?.file_name || activeSessionFrame?.file_name || null);

    if (state.running) {
      compareSummaryBar.hidden = true;
      const nodeCount = state.selectedEndpointIds.size;
      resultsSummary.textContent = `运行中：正在并发试测 ${nodeCount} 个节点（${activeFrameName || "当前素材"}）...`;
      compareGrid.appendChild(
        el("div", { className: "notice", dataset: { tone: "info" }, role: "status" }, [
          el("span", {
            textContent: `正在向 ${nodeCount} 个模型节点并发发送请求，结果返回后将按同帧对齐展示...`,
          }),
        ])
      );
      return;
    }

    const hasRunError = Boolean(state.lastRunError);
    const hasSameSessionRun = Boolean(
      state.lastRun &&
        Array.isArray(state.lastRun.results) &&
        (!hasRunError ||
          (state.session &&
            (!state.lastRun._runMeta?.sessionId ||
              state.lastRun._runMeta.sessionId === state.session.session_id)))
    );

    if (hasRunError && !hasSameSessionRun) {
      const errMeta = state.lastRunError.runMeta;
      const errModeText =
        errMeta?.mode === "FREE_PROMPT"
          ? "自由提示词"
          : `目标模拟 (${errMeta?.tileMode || "FULL"})`;
      const errNodesText = errMeta?.endpointNames?.length
        ? errMeta.endpointNames.join("、")
        : "当前所选节点";
      compareSummaryBar.hidden = true;
      resultsSummary.textContent = `本次运行失败 · ${errModeText} · 节点: ${errNodesText}`;
      compareGrid.appendChild(
        el("div", { className: "notice", dataset: { tone: "danger" }, role: "alert" }, [
          el("strong", { textContent: "本次测试运行失败" }),
          el("span", {
            textContent: `：${state.lastRunError.message}（${errModeText} · 节点：${errNodesText}）`,
          }),
        ])
      );
      return;
    }

    if (!hasSameSessionRun) {
      compareSummaryBar.hidden = true;
      resultsSummary.textContent = "暂无测试结果";
      compareGrid.appendChild(
        el("p", {
          className: "muted-note",
          textContent: "选择素材与模型节点后，点击右侧“开始测试”查看并排对比结果与诊断明细。",
        })
      );
      return;
    }

    const run = state.lastRun;
    const epEntries = run.results.map((epResult) => {
      const frameResult =
        (epResult.frames || []).find((f) => f.file_name === activeFrameName) ??
        (epResult.frames || [])[0] ??
        null;
      const cardOk = frameResult ? Boolean(frameResult.ok) : Boolean(epResult.ok);
      const cardErrCode = frameResult ? frameResult.error_code : epResult.error_code;
      const validCnt = countValidDetections(frameResult);
      const positiveJudgmentCnt = Array.isArray(frameResult?.judgments)
        ? frameResult.judgments.filter(
            (j) => j.status === "PRESENT" || j.status === "POSITIVE"
          ).length
        : 0;
      const isClassification = epResult.mode === "CLASSIFICATION";
      const latencyMs = frameResult ? frameResult.latency_ms : epResult.latency_ms;
      const outcome = summarizeFrameOutcome(
        run.mode,
        epResult.mode,
        frameResult,
        epResult.ok,
        epResult.error_code
      );
      return {
        epResult,
        frameResult,
        cardOk,
        cardErrCode,
        validCnt,
        positiveJudgmentCnt,
        isClassification,
        latencyMs,
        outcome,
      };
    });

    const okCount = epEntries.filter((e) => e.cardOk).length;
    const failCount = epEntries.length - okCount;
    const prevRunModeText =
      run.mode === "FREE_PROMPT" ? "自由提示词" : `目标模拟 (${run.tile_mode})`;
    const runStatusText =
      failCount === 0
        ? `全部成功（${okCount}/${epEntries.length}）`
        : okCount > 0
          ? `部分失败（成功 ${okCount} / 失败 ${failCount}）`
          : `全部失败（0/${epEntries.length} 成功）`;

    if (hasRunError) {
      const errMeta = state.lastRunError.runMeta;
      const errModeText =
        errMeta?.mode === "FREE_PROMPT"
          ? "自由提示词"
          : `目标模拟 (${errMeta?.tileMode || "FULL"})`;
      const errNodesText = errMeta?.endpointNames?.length
        ? errMeta.endpointNames.join("、")
        : "当前所选节点";
      resultsSummary.textContent = `本次运行失败 · ${errModeText} · 节点: ${errNodesText}`;
    } else {
      resultsSummary.textContent =
        `${runStatusText} · ${prevRunModeText} · 当前帧: ${activeFrameName || "—"}`;
    }

    if (
      !state.activeNarrowEndpointId ||
      !epEntries.some((e) => String(e.epResult.endpoint_id) === String(state.activeNarrowEndpointId))
    ) {
      state.activeNarrowEndpointId = epEntries[0] ? String(epEntries[0].epResult.endpoint_id) : null;
    }

    compareSummaryBar.hidden = false;
    if (hasRunError) {
      const errMeta = state.lastRunError.runMeta;
      const errModeText =
        errMeta?.mode === "FREE_PROMPT"
          ? "自由提示词"
          : `目标模拟 (${errMeta?.tileMode || "FULL"})`;
      const errNodesText = errMeta?.endpointNames?.length
        ? errMeta.endpointNames.join("、")
        : "当前所选节点";
      compareSummaryBar.appendChild(
        el("div", { className: "notice", dataset: { tone: "danger" }, role: "alert" }, [
          el("strong", { textContent: "本次测试运行失败" }),
          el("span", {
            textContent:
              `：${state.lastRunError.message}（本次配置：${errModeText} · 节点：${errNodesText}）。` +
              "下方展示仅为上次结果（非本次运行）。",
          }),
        ])
      );
    }

    const barTop = el("div", { className: "pg-compare-bar-top" });
    const prevNodesSummary = run._runMeta?.endpointNames?.length
      ? ` · 节点：${run._runMeta.endpointNames.join("、")}`
      : "";
    const frameIndicator = el("strong", {
      style: "font-size: 13px",
      textContent: hasRunError
        ? `上次结果（非本次运行）· 当前帧：${activeFrameName || "—"}${
            activeSessionFrame ? ` (${activeSessionFrame.width}x${activeSessionFrame.height})` : ""
          } · ${prevRunModeText}${prevNodesSummary}`
        : `当前帧：${activeFrameName || "—"}${
            activeSessionFrame ? ` (${activeSessionFrame.width}x${activeSessionFrame.height})` : ""
          } · ${runStatusText}`,
    });
    const zoomControls = el("div", { className: "pg-row" }, [
      el("span", { className: "muted-note", style: "font-size: 12px", textContent: "缩放：" }),
      ...[1, 1.5, 2].map((lvl) => {
        const zBtn = el("button", {
          type: "button",
          className: "fl-review-zoom-btn",
          style: "height: 26px; padding: 0 8px; font-size: 12px",
          dataset: { pgFocusKey: `zoom:${lvl}` },
          textContent: `${Math.round(lvl * 100)}%`,
        });
        zBtn.setAttribute("aria-pressed", String(state.zoom === lvl));
        zBtn.addEventListener("click", () => {
          state.zoom = lvl;
          renderResults();
        });
        return zBtn;
      }),
    ]);
    barTop.appendChild(frameIndicator);
    barTop.appendChild(zoomControls);
    compareSummaryBar.appendChild(barTop);

    const chipStrip = el("div", {
      className: "pg-node-chip-strip",
      role: "group",
      "aria-label": "对比节点摘要与切换",
    });
    for (const entry of epEntries) {
      const epId = String(entry.epResult.endpoint_id);
      const isSelectedNarrow = epId === String(state.activeNarrowEndpointId);
      const chip = el(
        "button",
        {
          type: "button",
          className: "pg-node-chip",
          dataset: {
            endpointId: epId,
            ok: String(entry.cardOk),
            pgFocusKey: `node:${epId}`,
          },
        },
        [
          el("span", { textContent: entry.epResult.endpoint_name || epId }),
          el("span", {
            className: "pg-status-badge",
            dataset: { ok: entry.outcome.badgeTone },
            textContent: entry.outcome.chipStatusText,
          }),
          el("span", {
            className: "muted-note",
            style: "font-size: 11.5px; font-weight: 500",
            textContent: `${entry.latencyMs ?? 0} ms`,
          }),
        ]
      );
      chip.setAttribute("aria-pressed", String(isSelectedNarrow));
      chip.addEventListener("click", () => {
        state.activeNarrowEndpointId = epId;
        renderVideoTimelineMarkers();
        syncVideoOverlay();
        renderVideoMetaStrip();
        renderResults();
      });
      chipStrip.appendChild(chip);
    }
    compareSummaryBar.appendChild(chipStrip);

    // Interactive target class filter strip scoped to visible succeeded entries (#92)
    const isNarrow =
      typeof window !== "undefined" && Number(window.innerWidth || 1440) <= 1180;
    const visibleSucceededEntries = epEntries.filter((entry) => {
      if (!entry.cardOk) {
        return false;
      }
      if (isNarrow) {
        return String(entry.epResult.endpoint_id) === String(state.activeNarrowEndpointId);
      }
      return true;
    });

    const targetCounts = new Map();
    if (run.mode !== "FREE_PROMPT") {
      for (const entry of visibleSucceededEntries) {
        const dets = Array.isArray(entry.frameResult?.detections)
          ? entry.frameResult.detections
          : [];
        for (const det of dets) {
          const isSuppressed = det.suppressed_by !== null && det.suppressed_by !== undefined;
          const isFiltered = det.filtered_reason !== null && det.filtered_reason !== undefined;
          if (isSuppressed || (isFiltered && !state.showFiltered)) {
            continue;
          }
          const key = String(det.target_id ?? det.target_name ?? "");
          if (!key) {
            continue;
          }
          const rec = targetCounts.get(key) || {
            key,
            name: String(det.target_name || det.target_id),
            color: colorForTarget(det.target_id),
            count: 0,
          };
          rec.count += 1;
          targetCounts.set(key, rec);
        }
      }
    }

    if (
      state.filterTargetKey !== null &&
      !targetCounts.has(String(state.filterTargetKey))
    ) {
      state.filterTargetKey = null;
    }

    if (
      (targetCounts.size > 1 || state.filterTargetKey !== null) &&
      !(state.localMediaKind === "video" && state.stageView === "video")
    ) {
      const filterRow = el("div", { className: "pg-filter-chip-strip" });
      if (!isNarrow && visibleSucceededEntries.length > 1) {
        filterRow.appendChild(
          el("span", {
            className: "muted-note",
            style: "font-size: 11.5px",
            textContent: `可见 ${visibleSucceededEntries.length} 节点汇总：`,
          })
        );
      }
      const allBtn = el("button", {
        type: "button",
        className: "pg-target-chip",
        dataset: { pgFocusKey: "filter:all" },
        textContent: "全部目标",
      });
      allBtn.setAttribute("aria-pressed", String(state.filterTargetKey === null));
      allBtn.addEventListener("click", () => {
        state.filterTargetKey = null;
        renderResults();
      });
      filterRow.appendChild(allBtn);
      for (const item of targetCounts.values()) {
        const swatch = el("span", { className: "pg-target-swatch", "aria-hidden": "true" });
        swatch.style.background = item.color;
        const isActive = state.filterTargetKey !== null && String(state.filterTargetKey) === item.key;
        const chip = el(
          "button",
          {
            type: "button",
            className: "pg-target-chip",
            dataset: { pgFocusKey: `filter:${item.key}` },
          },
          [swatch, el("span", { textContent: `${item.name} (${item.count})` })]
        );
        chip.setAttribute("aria-pressed", String(isActive));
        chip.addEventListener("click", () => {
          state.filterTargetKey = isActive ? null : item.key;
          renderResults();
        });
        filterRow.appendChild(chip);
      }
      compareSummaryBar.appendChild(filterRow);
    }

    for (const entry of epEntries) {
      const {
        epResult,
        frameResult,
        cardOk,
        cardErrCode,
        validCnt,
        latencyMs,
        outcome,
      } = entry;
      const epId = String(epResult.endpoint_id);
      const isNarrowActive = epId === String(state.activeNarrowEndpointId);
      const card = el("article", {
        className: "pg-result-card",
        dataset: { endpointId: epId, narrowActive: String(isNarrowActive) },
      });

      const badge = el("span", {
        className: "pg-status-badge",
        dataset: { ok: outcome.badgeTone },
        textContent: outcome.cardBadgeText,
      });
      card.appendChild(
        el("div", { className: "pg-result-header" }, [
          el("div", {}, [
            el("h3", { textContent: epResult.endpoint_name || epResult.endpoint_id }),
            el("p", {
              className: "pg-endpoint-meta",
              textContent: `${epResult.model} · ${epResult.mode} (${epResult.parser_profile})`,
            }),
          ]),
          badge,
        ])
      );

      const pTokens = frameResult ? frameResult.prompt_tokens : epResult.prompt_tokens;
      const cTokens = frameResult ? frameResult.completion_tokens : epResult.completion_tokens;
      const finishReason = frameResult?.finish_reason ?? "—";

      card.appendChild(
        el("div", { className: "pg-metrics-bar" }, [
          el("span", { textContent: `耗时: ${latencyMs ?? 0} ms` }),
          el("span", { textContent: formatTokens(pTokens, cTokens) }),
          el("span", { textContent: `finish: ${finishReason}` }),
        ])
      );

      // Canvas ALWAYS rendered immediately after fixed header+metrics so succeeded & failed cards align at top (<= 4px).
      const imageSourceFrame = frameResult || activeSessionFrame;
      if (imageSourceFrame && imageSourceFrame.width > 0 && imageSourceFrame.height > 0) {
        const viewerHost = el("div", { className: "pg-viewer-host" });
        renderBboxViewer(
          viewerHost,
          {
            file_name: imageSourceFrame.file_name,
            width: imageSourceFrame.width,
            height: imageSourceFrame.height,
            detections:
              cardOk && Array.isArray(frameResult?.detections) ? frameResult.detections : [],
          },
          {
            imageUrl: imageSourceFrame.image_url,
            showFiltered: state.showFiltered,
            onlyTargetId: state.filterTargetKey,
            zoom: state.zoom,
            maxHeight: "24rem",
          }
        );
        card.appendChild(viewerHost);
      }

      const errMsg = frameResult ? frameResult.error_message : epResult.error_message;
      if (errMsg || !cardOk) {
        card.appendChild(
          el("p", {
            className: "notice",
            dataset: { tone: "danger" },
            textContent: errMsg || `请求失败（${cardErrCode || "ERROR"}），原图仅供同帧对照。`,
          })
        );
      }

      if (frameResult) {
        if (run.mode === "TARGET_SIMULATION") {
          const filteredCnt = (frameResult.filtered_detections || []).length;
          const suppressedCnt = (frameResult.suppressed_detections || []).length;
          card.appendChild(
            el("p", {
              className: "muted-note",
              style: "font-size: 12px",
              textContent:
                `尺寸 ${frameResult.width}x${frameResult.height} · 有效框 ${validCnt} · ` +
                `过滤框 ${filteredCnt} · NMS 抑制 ${suppressedCnt}` +
                (frameResult.target_t_ms !== null && frameResult.target_t_ms !== undefined
                  ? ` · PTS: ${formatPtsMs(frameResult.actual_pts_ms)}`
                  : ""),
            })
          );

          const diagDisclosure = el("details", { className: "fl-disclosure" }, [
            el("summary", {
              textContent: `逐目标判定与检测框明细（有效 ${validCnt} · 过滤 ${filteredCnt}）`,
            }),
            el("div", { className: "fl-disclosure-body" }, [
              renderJudgmentTable(frameResult),
              renderDetectionRows(frameResult),
            ]),
          ]);
          card.appendChild(diagDisclosure);
        }

        const rawPre = el("pre", { className: "pg-raw-pre" });
        // SECURITY: strictly assign textContent to block XSS from raw model text.
        rawPre.textContent =
          frameResult.raw_text !== undefined && frameResult.raw_text !== null && frameResult.raw_text !== ""
            ? String(frameResult.raw_text)
            : "(无原始响应文本)";
        const rawDisclosure = el("details", { className: "fl-disclosure" }, [
          el("summary", { textContent: "模型原始输出（纯文本）" }),
          el("div", { className: "fl-disclosure-body" }, [rawPre]),
        ]);
        if (run.mode === "FREE_PROMPT") {
          rawDisclosure.open = true;
        }
        card.appendChild(rawDisclosure);
      }

      compareGrid.appendChild(card);
    }

    if (focusKeyToRestore) {
      const buttons = [...resultsSection.querySelectorAll("button")];
      const match =
        buttons.find((b) => b.dataset?.pgFocusKey === focusKeyToRestore) ||
        buttons.find((b) => b.dataset?.pgFocusKey === "filter:all") ||
        buttons.find((b) => String(b.dataset?.pgFocusKey || "").startsWith("node:"));
      match?.focus?.({ preventScroll: true });
    }
  }

  async function loadMetadata() {
    const seq = ++metadataSeq;
    const [epRes, tgtRes, settingsRes] = await Promise.allSettled([
      apiFetch("/api/endpoints"),
      apiFetch("/api/targets"),
      apiFetch("/api/settings"),
    ]);
    if (destroyed || seq !== metadataSeq) {
      return;
    }
    const failures = [];
    if (epRes.status === "fulfilled") {
      state.endpoints = extractItems(epRes.value);
    } else {
      failures.push(epRes.reason?.message || "加载模型节点失败");
    }
    if (tgtRes.status === "fulfilled") {
      state.targets = extractItems(tgtRes.value);
    } else {
      failures.push(tgtRes.reason?.message || "加载目标对象库失败");
    }
    if (
      settingsRes.status === "fulfilled" &&
      settingsRes.value &&
      typeof settingsRes.value === "object"
    ) {
      const infDefaults = settingsRes.value.inference_defaults;
      if (infDefaults && typeof infDefaults === "object") {
        const validTileModes = new Set(["FULL", "GRID_2X2", "GRID_3X3"]);
        if (
          !userTouchedTileMode &&
          typeof infDefaults.tile_mode === "string" &&
          validTileModes.has(infDefaults.tile_mode)
        ) {
          state.tileMode = infDefaults.tile_mode;
          tileModeSelect.value = infDefaults.tile_mode;
        }
        if (
          !userTouchedTileOverlap &&
          infDefaults.tile_overlap !== undefined &&
          infDefaults.tile_overlap !== null &&
          typeof infDefaults.tile_overlap !== "boolean"
        ) {
          const parsedOv = Number(infDefaults.tile_overlap);
          if (Number.isFinite(parsedOv) && parsedOv >= 0 && parsedOv <= 0.4) {
            state.tileOverlap = parsedOv;
            tileOverlapInput.value = String(parsedOv);
          }
        }
        updateDetectSummaryNote();
      }
    }
    renderEndpoints();
    renderTargetPicker();
    if (failures.length) {
      const msg = failures.join("；");
      setError(msg);
      showToast(msg, "error");
    }
  }

  async function handleSaveCustomTargetsToLibrary() {
    if (state.savingTargets) {
      return;
    }
    const words = parseCustomTargetWords(customTargetsTextarea.value);
    if (!words.length) {
      return;
    }
    const uniqueWords = [];
    const seen = new Set();
    for (const w of words) {
      const low = w.toLowerCase();
      if (!seen.has(low)) {
        seen.add(low);
        uniqueWords.push(w);
      }
    }
    const existingMap = new Map(
      state.targets
        .filter((t) => !t.archived)
        .map((t) => [String(t.name || "").trim().toLowerCase(), t])
    );
    const toCreate = [];
    let matchedExisting = 0;
    for (const w of uniqueWords) {
      const hit = existingMap.get(w.toLowerCase());
      if (hit) {
        state.selectedTargetIds.add(String(hit.target_id));
        matchedExisting += 1;
      } else {
        toCreate.push(w);
      }
    }
    if (!toCreate.length) {
      renderTargetPicker();
      showToast(`全部 ${matchedExisting} 个目标已在对象库中，已自动为你勾选。`, "info");
      return;
    }

    state.savingTargets = true;
    updateControlsState();
    let createdCount = 0;
    const createdIds = [];
    const failedWords = [];
    try {
      for (const word of toCreate) {
        try {
          const created = await apiFetch("/api/targets", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ name: word, group_name: "测试台收藏" }),
          });
          if (destroyed) {
            return;
          }
          createdCount += 1;
          if (created?.target_id !== undefined && created?.target_id !== null) {
            createdIds.push(String(created.target_id));
          }
        } catch (err) {
          if (err && err.status === 409) {
            matchedExisting += 1;
          } else {
            failedWords.push(word);
          }
        }
      }
      await loadMetadata();
      if (destroyed) {
        return;
      }
      for (const id of createdIds) {
        state.selectedTargetIds.add(id);
      }
      renderTargetPicker();
      if (createdCount > 0) {
        showToast(
          `已存入 ${createdCount} 个新目标至对象库（测试台收藏）${matchedExisting ? `，另有 ${matchedExisting} 个已存在并勾选` : ""}。`,
          "success"
        );
      } else if (failedWords.length) {
        showToast(`存入对象库失败：${failedWords.join("、")}`, "error");
      } else {
        showToast("目标均已在对象库中。", "info");
      }
    } finally {
      state.savingTargets = false;
      if (!destroyed) {
        updateControlsState();
      }
    }
  }

  async function handleUpload(overrideVideoParams = null) {
    if (state.uploading || state.running || state.clearing) {
      return false;
    }
    const file = getSelectedUploadFile();
    if (!file) {
      setUploadError("请先选择要上传的图片或短视频文件。");
      return false;
    }
    const isVideoUpload = isVideoFileName(file.name);
    const form = new FormData();
    form.append("file", file);
    let submittedInterval = null;
    let submittedMaxFrames = null;
    if (isVideoUpload) {
      const rawInterval = overrideVideoParams
        ? String(overrideVideoParams.intervalRaw ?? "").trim()
        : String(intervalInput.value ?? "").trim();
      const parsedInterval = Number(rawInterval);
      if (!rawInterval || !Number.isFinite(parsedInterval) || parsedInterval < 0.5 || parsedInterval > 3600) {
        setUploadError("视频抽帧间隔必须在 0.5–3600 秒之间。");
        return false;
      }
      const rawMaxFrames = overrideVideoParams
        ? String(overrideVideoParams.maxFramesRaw ?? "").trim()
        : String(maxFramesInput.value ?? "").trim();
      const parsedMaxFrames = Number(rawMaxFrames);
      if (
        !rawMaxFrames ||
        !Number.isInteger(parsedMaxFrames) ||
        parsedMaxFrames < 1 ||
        parsedMaxFrames > 30
      ) {
        setUploadError("最大帧数必须是 1–30 之间的整数。");
        return false;
      }
      submittedInterval = parsedInterval;
      submittedMaxFrames = parsedMaxFrames;
      form.append("interval_sec", String(parsedInterval));
      form.append("max_frames", String(parsedMaxFrames));
    }

    const uploadMediaSeq = mediaSeq;
    const previousSid = state.session?.session_id ?? null;
    const pickedAtUploadStart = getSelectedUploadFile();
    setError("");
    setUploadError("");
    setInfo("");
    state.invalidUploadFile = false;
    state.uploading = true;
    state.pendingUnuploadedFile = false;
    state.videoExtractParamsDirty = false;
    updateControlsState();
    try {
      const uploaded = await apiFetch("/api/playground/upload", {
        method: "POST",
        body: form,
      });
      if (destroyed || uploadMediaSeq !== mediaSeq) {
        bestEffortDeleteSession(uploaded?.session_id);
        return false;
      }
      const pickedNow = getSelectedUploadFile();
      if (pickedNow && pickedAtUploadStart && pickedNow !== pickedAtUploadStart) {
        bestEffortDeleteSession(uploaded?.session_id);
        state.pendingUnuploadedFile = true;
        setInfo("上传期间已更换待传文件，请重新点击“上传素材”或“开始测试”。");
        return false;
      }
      const liveInterval = Number(String(intervalInput.value ?? "").trim());
      const liveMaxFrames = Number(String(maxFramesInput.value ?? "").trim());
      const videoParamsEditedDuringUpload =
        isVideoUpload &&
        (liveInterval !== submittedInterval || liveMaxFrames !== submittedMaxFrames);

      state.session = uploaded;
      state.selectedFrameName = uploaded.frames?.[0]?.file_name ?? null;
      state.lastRun = null;
      state.lastRunError = null;
      state.filterTargetKey = null;
      state.invalidUploadFile = false;
      state.pendingUnuploadedFile = false;
      state.videoExtractParamsDirty = videoParamsEditedDuringUpload;
      if (previousSid && previousSid !== uploaded.session_id) {
        bestEffortDeleteSession(previousSid);
      }
      syncVideoOptionsVisibility();
      setInfo(`素材已上传并完成预处理：共 ${uploaded.frame_count} 帧。`);
      renderSessionFrames();
      renderResults();
      return true;
    } catch (error) {
      if (!destroyed && uploadMediaSeq === mediaSeq) {
        const status = Number(error?.status || 0);
        if (status === 400 || status === 413 || status === 415 || status === 422) {
          invalidateBrokenUploadFile(error.message || "素材上传或解码失败");
        } else {
          state.pendingUnuploadedFile = Boolean(getSelectedUploadFile());
          setUploadError(error.message || "素材上传失败");
        }
      }
      return false;
    } finally {
      if (uploadMediaSeq === mediaSeq) {
        state.uploading = false;
      }
      if (!destroyed && uploadMediaSeq === mediaSeq) {
        updateControlsState();
      }
    }
  }

  function clearLocalSessionState(infoText, toastType = "info") {
    mediaSeq += 1;
    runSeq += 1;
    setLocalPreviewFile(null);
    state.session = null;
    state.selectedFrameName = null;
    state.lastRun = null;
    state.lastRunError = null;
    state.activeNarrowEndpointId = null;
    state.pendingUnuploadedFile = false;
    state.invalidUploadFile = false;
    state.videoExtractParamsDirty = false;
    state.running = false;
    state.uploading = false;
    explicitSeekFrameName = null;
    droppedFile = null;
    try {
      fileInput.value = "";
    } catch {
      // ignore
    }
    if (Array.isArray(fileInput.files)) {
      fileInput.files = [];
    }
    syncVideoOptionsVisibility();
    setError("");
    setUploadError("");
    setParamError("");
    setInfo(infoText);
    showToast(infoText, toastType);
    renderSessionFrames();
    renderResults();
  }

  async function handleClearSession() {
    if (!state.session || state.clearing || state.running || state.uploading) {
      return;
    }
    const sid = state.session.session_id;
    setError("");
    state.clearing = true;
    updateControlsState();
    try {
      await apiFetch(`/api/playground/sessions/${encodeURIComponent(sid)}`, {
        method: "DELETE",
      });
      if (destroyed) {
        return;
      }
      if (state.session?.session_id === sid) {
        clearLocalSessionState(`会话 ${sid} 已清理。`, "info");
      }
    } catch (error) {
      if (destroyed) {
        return;
      }
      if (error && error.status === 404) {
        if (state.session?.session_id === sid) {
          clearLocalSessionState(`会话 ${sid} 已过期或不存在，已清理本地状态。`, "info");
        }
      } else {
        setError(error.message || "清理会话失败");
      }
    } finally {
      state.clearing = false;
      if (!destroyed) {
        updateControlsState();
      }
    }
  }

  async function handleRun() {
    if (state.running || state.uploading || state.clearing) {
      return;
    }
    const frozenMode = state.mode;
    const frozenEndpointIds = [...state.selectedEndpointIds];
    if (!frozenEndpointIds.length) {
      setError("请至少勾选 1 个已启用的模型节点。");
      return;
    }

    // Freeze complete mode config snapshot BEFORE triggering any auto-upload (#91)
    let frozenModeFields = {};
    if (frozenMode === "FREE_PROMPT") {
      const prompt = promptTextarea.value.trim();
      if (!prompt) {
        setError("请输入自由提示词。");
        return;
      }
      frozenModeFields = { prompt };
    } else {
      const customWords = parseCustomTargetWords(customTargetsTextarea.value);
      const targetIds = [...state.selectedTargetIds];
      if (!customWords.length && !targetIds.length) {
        setError("请输入至少 1 个测试目标词或从对象库勾选目标。");
        return;
      }
      const rawOverlap = String(tileOverlapInput.value ?? "").trim();
      const parsedOverlap = Number(rawOverlap);
      if (
        !rawOverlap ||
        !Number.isFinite(parsedOverlap) ||
        parsedOverlap < 0 ||
        parsedOverlap > 0.4
      ) {
        setParamError("切片重叠比例必须在 0–0.4 之间（如需关闭重叠请显式输入 0）。");
        tileOverlapInput.focus?.();
        return;
      }
      setParamError("");
      const coordSpace = coordSpaceSelect.value === "pixels" ? "pixels" : "normalized";
      state.coordSpace = coordSpace;
      frozenModeFields = {
        targets: customWords,
        target_ids: targetIds,
        tile_mode: tileModeSelect.value || "FULL",
        tile_overlap: parsedOverlap,
        coord_space: coordSpace,
      };
    }

    const frozenVideoParams = {
      intervalRaw: String(intervalInput.value ?? "").trim(),
      maxFramesRaw: String(maxFramesInput.value ?? "").trim(),
    };
    const myMediaSeq = mediaSeq;
    const myRunSeq = ++runSeq;

    // Seamless 1-click upload if user picked a file (or changed video extraction settings) and clicked 开始测试 directly
    if (!state.session || state.pendingUnuploadedFile || state.videoExtractParamsDirty) {
      if (state.invalidUploadFile || !getSelectedUploadFile()) {
        setError("请先选择或上传测试素材。");
        return;
      }
      const ok = await handleUpload(frozenVideoParams);
      if (!ok || destroyed || myMediaSeq !== mediaSeq || myRunSeq !== runSeq || !state.session) {
        return;
      }
    }

    const payload = {
      session_id: state.session.session_id,
      endpoint_ids: frozenEndpointIds,
      mode: frozenMode,
      ...frozenModeFields,
    };
    const runMeta = {
      sessionId: payload.session_id,
      mode: frozenMode,
      tileMode: frozenMode === "TARGET_SIMULATION" ? frozenModeFields.tile_mode : null,
      endpointIds: [...frozenEndpointIds],
      endpointNames: frozenEndpointIds.map((id) => {
        const ep = state.endpoints.find((e) => String(e.endpoint_id) === String(id));
        return ep?.name || id;
      }),
    };

    setError("");
    setParamError("");
    setInfo("");
    state.lastRunError = null;
    state.running = true;
    updateControlsState();
    syncVideoOverlay();
    renderResults();
    try {
      const runResult = await apiFetch("/api/playground/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (destroyed || myMediaSeq !== mediaSeq || myRunSeq !== runSeq) {
        return;
      }
      if (state.session?.session_id !== payload.session_id) {
        return;
      }
      state.lastRun = { ...runResult, _runMeta: runMeta };
      state.lastRunError = null;
      state.filterTargetKey = null;
      renderSessionFrames();
    } catch (error) {
      if (
        !destroyed &&
        myMediaSeq === mediaSeq &&
        myRunSeq === runSeq &&
        state.session?.session_id === payload.session_id
      ) {
        const msg = error?.message || "测试运行失败";
        setError(msg);
        state.lastRunError = {
          message: msg,
          status: error?.status ?? null,
          runMeta,
        };
        if (error && Number(error.status) === 404) {
          state.session = null;
          state.lastRun = null;
          state.selectedFrameName = null;
          state.filterTargetKey = null;
          renderedThumbSessionId = null;
          state.pendingUnuploadedFile = Boolean(getSelectedUploadFile()) && !state.invalidUploadFile;
          renderSessionFrames();
        }
      }
    } finally {
      if (myMediaSeq === mediaSeq && myRunSeq === runSeq) {
        state.running = false;
      }
      if (!destroyed && myMediaSeq === mediaSeq && myRunSeq === runSeq) {
        updateControlsState();
        renderLiveStage();
        renderResults();
      }
    }
  }

  function handlePickedFileChange(file) {
    mediaSeq += 1;
    runSeq += 1;
    const prevSid = state.session?.session_id ?? null;
    if (prevSid) {
      bestEffortDeleteSession(prevSid);
    }
    state.session = null;
    state.lastRun = null;
    state.lastRunError = null;
    state.selectedFrameName = null;
    state.activeNarrowEndpointId = null;
    state.filterTargetKey = null;
    state.invalidUploadFile = false;
    state.running = false;
    state.uploading = false;
    renderedThumbSessionId = null;
    lastOverlayFrameName = null;
    explicitSeekFrameName = null;
    setUploadError("");
    setError("");
    setInfo("");
    if (file) {
      state.pendingUnuploadedFile = true;
      state.videoExtractParamsDirty = false;
      setLocalPreviewFile(file);
    } else {
      state.pendingUnuploadedFile = false;
      state.videoExtractParamsDirty = false;
      setLocalPreviewFile(null);
    }
    syncVideoOptionsVisibility();
    renderSessionFrames();
    renderResults();
  }

  uploadDropzone.addEventListener("dragover", (event) => {
    event.preventDefault();
    uploadDropzone.dataset.dragover = "true";
  });
  uploadDropzone.addEventListener("dragleave", () => {
    uploadDropzone.dataset.dragover = "false";
  });
  uploadDropzone.addEventListener("drop", (event) => {
    event.preventDefault();
    uploadDropzone.dataset.dragover = "false";
    const file = event.dataTransfer?.files?.[0];
    if (file) {
      droppedFile = file;
      try {
        if (typeof DataTransfer === "function") {
          const dt = new DataTransfer();
          dt.items.add(file);
          fileInput.files = dt.files;
        }
      } catch {
        // Fallback to droppedFile reference
      }
      handlePickedFileChange(file);
    }
  });

  fileInput.addEventListener("change", () => {
    droppedFile = null;
    handlePickedFileChange(fileInput.files?.[0] || null);
  });

  reselectFileBtn.addEventListener("click", () => {
    droppedFile = null;
    try {
      fileInput.value = "";
    } catch {
      // ignore
    }
    if (Array.isArray(fileInput.files)) {
      fileInput.files = [];
    }
    state.invalidUploadFile = false;
    state.pendingUnuploadedFile = false;
    setUploadError("");
    setLocalPreviewFile(null);
    syncVideoOptionsVisibility();
    renderLiveStage();
    fileInput.focus?.();
    if (typeof fileInput.click === "function") {
      fileInput.click();
    }
  });

  const markVideoExtractDirty = () => {
    if ((state.session?.media_type === "VIDEO" || state.uploading) && getSelectedUploadFile()) {
      state.videoExtractParamsDirty = true;
      updateControlsState();
    }
  };
  intervalInput.addEventListener("input", markVideoExtractDirty);
  intervalInput.addEventListener("change", markVideoExtractDirty);
  maxFramesInput.addEventListener("input", markVideoExtractDirty);
  maxFramesInput.addEventListener("change", markVideoExtractDirty);

  stageVideoBtn.addEventListener("click", () => {
    state.stageView = "video";
    renderLiveStage();
    renderResults();
  });
  stageFramesBtn.addEventListener("click", () => {
    state.stageView = "frames";
    renderLiveStage();
    renderResults();
  });

  customTargetsTextarea.addEventListener("input", updateControlsState);
  saveTargetsBtn.addEventListener("click", handleSaveCustomTargetsToLibrary);
  tileOverlapInput.addEventListener("input", () => {
    userTouchedTileOverlap = true;
    setParamError("");
  });
  tileOverlapInput.addEventListener("change", () => {
    userTouchedTileOverlap = true;
  });
  tileModeSelect.addEventListener("change", () => {
    userTouchedTileMode = true;
    state.tileMode = tileModeSelect.value || "FULL";
    updateDetectSummaryNote();
  });
  uploadBtn.addEventListener("click", () => handleUpload());
  clearSessionBtn.addEventListener("click", handleClearSession);
  clearTargetsBtn.addEventListener("click", () => {
    state.selectedTargetIds.clear();
    renderTargetPicker();
  });
  refreshEndpointsBtn.addEventListener("click", loadMetadata);
  runBtn.addEventListener("click", handleRun);

  modeTargetBtn.addEventListener("click", () => {
    state.mode = "TARGET_SIMULATION";
    renderModeVisibility();
  });
  modeFreeBtn.addEventListener("click", () => {
    state.mode = "FREE_PROMPT";
    renderModeVisibility();
  });
  targetSearchInput.addEventListener("input", () => {
    state.targetSearch = targetSearchInput.value;
    renderTargetPicker();
  });
  coordSpaceSelect.addEventListener("change", () => {
    state.coordSpace = coordSpaceSelect.value === "pixels" ? "pixels" : "normalized";
    coordSpaceHint.textContent = COORD_SPACE_HINTS[state.coordSpace];
    updateDetectSummaryNote();
  });
  showFilteredCheckbox.addEventListener("change", () => {
    state.showFiltered = showFilteredCheckbox.checked;
    updateDetectSummaryNote();
    syncVideoOverlay();
    renderVideoMetaStrip();
    renderResults();
  });

  function handleWindowResize() {
    if (destroyed) {
      return;
    }
    const nowNarrow = Number(window.innerWidth || 1440) <= 1180;
    if (nowNarrow !== lastIsNarrow) {
      lastIsNarrow = nowNarrow;
      if (state.lastRun) {
        renderResults();
      }
    }
  }
  if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
    window.addEventListener("resize", handleWindowResize);
  }

  state.coordSpace = coordSpaceSelect.value === "pixels" ? "pixels" : "normalized";
  coordSpaceHint.textContent = COORD_SPACE_HINTS[state.coordSpace];
  updateDetectSummaryNote();
  syncVideoOptionsVisibility();
  renderModeVisibility();
  renderEndpoints();
  renderTargetPicker();
  renderSessionFrames();
  renderResults();
  loadMetadata();

  function cleanup() {
    destroyed = true;
    metadataSeq += 1;
    mediaSeq += 1;
    runSeq += 1;
    if (typeof window !== "undefined" && typeof window.removeEventListener === "function") {
      window.removeEventListener("resize", handleWindowResize);
    }
    setLocalPreviewFile(null);
    const activeSid = state.session?.session_id ?? null;
    state.session = null;
    state.selectedFrameName = null;
    state.lastRun = null;
    state.lastRunError = null;
    renderedThumbSessionId = null;
    bestEffortDeleteSession(activeSid);
    container.replaceChildren();
  }

  return {
    refresh: loadMetadata,
    unmount: cleanup,
    destroy: cleanup,
  };
}
