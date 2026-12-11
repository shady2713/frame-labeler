"""Targeted regression tests for deep code audit frontend fixes (Waves E-F)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

WEB_ROOT = Path(__file__).resolve().parents[2] / "src" / "frame_labeler" / "web"
WEB_JS_DIR = WEB_ROOT / "js"


def test_deep_audit_frontend_static_and_runtime_guards() -> None:
    settings_src = (WEB_JS_DIR / "pages" / "settings.js").read_text(encoding="utf-8")
    targets_src = (WEB_JS_DIR / "pages" / "targets.js").read_text(encoding="utf-8")
    pg_src = (WEB_JS_DIR / "pages" / "playground.js").read_text(encoding="utf-8")
    tasks_src = (WEB_JS_DIR / "pages" / "tasks.js").read_text(encoding="utf-8")
    ws_src = (WEB_JS_DIR / "pages" / "workspace.js").read_text(encoding="utf-8")
    rev_src = (WEB_JS_DIR / "pages" / "workspace_review.js").read_text(encoding="utf-8")
    exp_src = (WEB_JS_DIR / "pages" / "workspace_export.js").read_text(encoding="utf-8")
    dp_src = (WEB_JS_DIR / "components" / "dir_picker.js").read_text(encoding="utf-8")
    bv_src = (WEB_JS_DIR / "components" / "bbox_viewer.js").read_text(encoding="utf-8")

    # E1 & E2: settings.js noValidate, dialog tracking, sequence guards
    assert "paramsForm.noValidate = true;" in settings_src
    assert "form.noValidate = true;" in settings_src
    assert "closeActiveEndpointDialog()" in settings_src
    assert "endpointsSeq" in settings_src and "settingsSeq" in settings_src
    assert "testingEndpointIds" in settings_src and "mutatingEndpointIds" in settings_src

    # E3, E4, E12: dir_picker.js reloadSeq, prune, safe async split, retry cached error
    assert "reloadSeq" in dp_src
    assert "pruneSelectionsOutsideValidRoots" in dp_src
    assert "splitAncestorExcludingAsync" in dp_src
    assert "if (!cached || cached.error)" in dp_src

    # E5 & E11: targets.js importSeq, editDialogSeq, busyTargetIds, missing error reason labels
    assert "importSeq" in targets_src and "editDialogSeq" in targets_src
    assert "busyTargetIds" in targets_src
    for key in (
        "RESERVED_NAME",
        "INVALID_ARCHIVED",
        "UNKNOWN_HEADER_COLUMN",
        "DUPLICATE_HEADER_COLUMN",
        "MISSING_NAME_COLUMN",
        "EXTRA_COLUMNS",
    ):
        assert key in targets_src

    # E6, E7, E9, E10: playground.js cleanup/session disposal, frame-level ok/error, in-place thumbs
    assert "bestEffortDeleteSession" in pg_src
    assert "metadataSeq" in pg_src
    assert "const cardOk = frameResult ? Boolean(frameResult.ok) : Boolean(epResult.ok);" in pg_src
    assert "syncThumbSelectionInPlace" in pg_src
    assert "if (isVideoUpload)" in pg_src

    # E8: bbox_viewer.js CJK-aware width & right-edge clamp
    assert "const bgX = Math.max(0, Math.min(x, width - textBgWidth));" in bv_src

    # F1, F2, F10, F13, F14: workspace.js pollGen/404, task switch clear, appendDrawerSeq, pager
    assert "pollGen" in ws_src and "pollInFlight" in ws_src
    assert "err.status === 404" in ws_src
    assert "const isTaskSwitch = normalizedTaskId !== selectedTaskId;" in ws_src
    assert "appendDrawerSeq" in ws_src and "submittingAppend" in ws_src
    assert "requestedPreviewPage" in ws_src

    # F3, F5, F6, F11: review task switch reset, conflictNoticeFrameId, mSeq, hidden guard
    assert "conflictNoticeFrameId" in rev_src
    assert "!detailPane.hidden" in rev_src
    assert "mSeq !== mutationSeq" in rev_src

    # F4, F7, F8: workspace_export.js per-task exporting set & durability warning
    assert "exportingTaskIds" in exp_src
    assert "created.durability_confirmed === false" in exp_src
    assert "!currentTaskSummary" in exp_src

    # F9, F12, F13, F15: tasks.js sequence guards, dirPicker reload on root change, cooldown step=1
    assert "refreshSeq" in tasks_src and "tasksSeq" in tasks_src
    assert "prevRootsJson !== nextRootsJson" in tasks_src
    assert (
        'createNumberInput("tk-cooldown-sec", { min: 1, max: 3600, step: 1, value: 60 })'
        in tasks_src
    )


def test_e8_bbox_viewer_clamps_right_edge_cjk_label_in_node() -> None:
    viewer_path = json.dumps(str(WEB_JS_DIR / "components" / "bbox_viewer.js"))
    script = f"""
    class MockEl {{
      constructor(tag) {{
        this.tagName = tag;
        this.attrs = {{}};
        this.children = [];
        this.style = {{}};
        this.textContent = "";
      }}
      setAttribute(k, v) {{ this.attrs[k] = String(v); }}
      appendChild(c) {{ this.children.push(c); return c; }}
      replaceChildren(...nodes) {{ this.children = [...nodes]; }}
    }}
    globalThis.document = {{
      createElement: (t) => new MockEl(t),
      createElementNS: (_ns, t) => new MockEl(t),
    }};
    const {{ renderBboxViewer }} = await import({viewer_path});
    const host = new MockEl("div");
    renderBboxViewer(
      host,
      {{
        file_name: "edge.jpg",
        width: 1000,
        height: 600,
        detections: [
          {{
            target_id: "t1",
            target_name: "大型挖掘机目标",
            x: 960,
            y: 200,
            w: 35,
            h: 40,
            confidence: 0.95,
          }}
        ],
      }},
      {{ imageUrl: "/img.jpg", showFiltered: false }}
    );
    const svg = host.children[0].children[1];
    const group = svg.children[0];
    const bgRect = group.children[1];
    const labelText = group.children[2];
    console.log(JSON.stringify({{
      bgX: Number(bgRect.attrs.x),
      bgW: Number(bgRect.attrs.width),
      textX: Number(labelText.attrs.x),
    }}));
    """
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=True,
    )
    data = json.loads(proc.stdout.strip())
    assert data["bgX"] >= 0
    assert data["bgX"] + data["bgW"] <= 1000.001
    assert data["bgX"] < 960
    assert data["textX"] > data["bgX"]
