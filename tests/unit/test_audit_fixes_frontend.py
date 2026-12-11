from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import textwrap
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
WEB_ROOT = REPO_ROOT / "src" / "frame_labeler" / "web"
JS_ROOT = WEB_ROOT / "js"
APP_CSS = WEB_ROOT / "styles" / "app.css"

AUDITED_WEB_FILES = [
    APP_CSS,
    JS_ROOT / "main.js",
    JS_ROOT / "components" / "bbox_viewer.js",
    JS_ROOT / "pages" / "settings.js",
    JS_ROOT / "pages" / "playground.js",
    JS_ROOT / "pages" / "tasks.js",
    JS_ROOT / "pages" / "workspace.js",
    JS_ROOT / "pages" / "workspace_review.js",
    JS_ROOT / "pages" / "workspace_export.js",
]

# Minimal deterministic DOM + timer harness for importing real ES modules in Node.
NODE_DOM_HARNESS = r"""
const WEB_JS_DIR = process.env.FL_WEB_JS_DIR;

function createMockEnv() {
  const windowListeners = new Map();
  const timers = new Map();
  let nextTimerId = 1;

  class MockElement {
    constructor(tagName, namespaceURI = null) {
      this.tagName = String(tagName).toUpperCase();
      this.namespaceURI = namespaceURI;
      this.attributes = new Map();
      this.dataset = {};
      this.style = {};
      this.children = [];
      this.parentNode = null;
      this.listeners = new Map();
      this._textContent = "";
      this.hidden = false;
      this.disabled = false;
      this.checked = false;
      this.selected = false;
      this.indeterminate = false;
      this.value = "";
      this.type = "";
      this.name = "";
      this.id = "";
      this.className = "";
      this.src = "";
      this.alt = "";
      this.href = "";
      this.hash = "";
      this.placeholder = "";
      this.files = [];
      this.isContentEditable = false;
      this.classList = {
        add: (...cls) => {
          const cur = new Set(this.className.split(/\s+/).filter(Boolean));
          for (const c of cls) cur.add(c);
          this.className = [...cur].join(" ");
        },
        remove: (...cls) => {
          const cur = new Set(this.className.split(/\s+/).filter(Boolean));
          for (const c of cls) cur.delete(c);
          this.className = [...cur].join(" ");
        },
        contains: (c) => this.className.split(/\s+/).includes(c),
      };
    }

    get isConnected() {
      let cur = this;
      while (cur) {
        if (cur === doc.documentElement || cur === doc.body || cur === doc.head) {
          return true;
        }
        cur = cur.parentNode;
      }
      return false;
    }

    get childElementCount() {
      return this.children.length;
    }

    get options() {
      return this.children.filter((c) => c.tagName === "OPTION");
    }

    get textContent() {
      if (this.children.length === 0) {
        return this._textContent;
      }
      return this.children.map((c) => c.textContent).join("");
    }

    set textContent(val) {
      this.children = [];
      this._textContent = String(val ?? "");
    }

    setAttribute(k, v) {
      const sv = String(v);
      this.attributes.set(k, sv);
      if (k === "id") this.id = sv;
      if (k === "class") this.className = sv;
      if (k === "type") this.type = sv;
      if (k === "value") this.value = sv;
    }

    getAttribute(k) {
      if (this.attributes.has(k)) return this.attributes.get(k);
      if (k === "id" && this.id) return this.id;
      if (k === "class" && this.className) return this.className;
      if (k === "type" && this.type) return this.type;
      return null;
    }

    removeAttribute(k) {
      this.attributes.delete(k);
    }

    appendChild(child) {
      if (!child) return child;
      child.parentNode = this;
      this.children.push(child);
      if (this.tagName === "SELECT" && child.tagName === "OPTION") {
        if (child.selected || this.children.length === 1) {
          this.value = child.value;
        }
      }
      return child;
    }

    replaceChildren(...nodes) {
      for (const c of this.children) {
        c.parentNode = null;
      }
      this.children = [];
      this._textContent = "";
      for (const n of nodes) {
        this.appendChild(n);
      }
    }

    remove() {
      if (this.parentNode) {
        this.parentNode.children = this.parentNode.children.filter((c) => c !== this);
        this.parentNode = null;
      }
    }

    addEventListener(type, fn) {
      if (!this.listeners.has(type)) {
        this.listeners.set(type, []);
      }
      this.listeners.get(type).push(fn);
    }

    removeEventListener(type, fn) {
      const list = this.listeners.get(type);
      if (list) {
        this.listeners.set(type, list.filter((f) => f !== fn));
      }
    }

    dispatchEvent(event) {
      const ev = {
        target: this,
        preventDefault() {
          this.defaultPrevented = true;
        },
        defaultPrevented: false,
        ...event,
      };
      const list = this.listeners.get(ev.type) || [];
      for (const fn of [...list]) {
        fn(ev);
      }
      return !ev.defaultPrevented;
    }

    click() {
      if (this.disabled) return;
      this.dispatchEvent({ type: "click" });
    }

    getClientRects() {
      return this.hidden ? [] : [{ width: 100, height: 100 }];
    }

    _matchesSelector(sel) {
      const s = sel.trim();
      if (s.startsWith("#")) return this.id === s.slice(1);
      if (s.startsWith(".")) return this.classList.contains(s.slice(1));
      const re = /^([a-zA-Z0-9_-]*)\[([a-zA-Z0-9_-]+)(?:="([^"]*)")?\]$/;
      const attrMatch = s.match(re);
      if (attrMatch) {
        const [, tag, attr, val] = attrMatch;
        if (tag && this.tagName !== tag.toUpperCase()) return false;
        const actual = this.getAttribute(attr);
        if (val === undefined) return actual !== null;
        return actual === val;
      }
      return this.tagName === s.toUpperCase();
    }

    querySelectorAll(sel) {
      const results = [];
      const walk = (node) => {
        for (const child of node.children) {
          if (child._matchesSelector(sel)) {
            results.push(child);
          }
          walk(child);
        }
      };
      walk(this);
      return results;
    }

    querySelector(sel) {
      return this.querySelectorAll(sel)[0] || null;
    }
  }

  const doc = {
    title: "",
    activeElement: null,
    documentElement: new MockElement("html"),
    head: new MockElement("head"),
    body: new MockElement("body"),
    createElement(tag) {
      return new MockElement(tag);
    },
    createElementNS(ns, tag) {
      return new MockElement(tag, ns);
    },
    createTextNode(text) {
      const node = new MockElement("#text");
      node._textContent = String(text ?? "");
      return node;
    },
    getElementById(id) {
      return this.documentElement.querySelector(`#${id}`);
    },
    querySelector(sel) {
      return this.documentElement.querySelector(sel);
    },
    querySelectorAll(sel) {
      return this.documentElement.querySelectorAll(sel);
    },
  };
  doc.documentElement.appendChild(doc.head);
  doc.documentElement.appendChild(doc.body);

  const win = {
    location: {
      href: "http://127.0.0.1:8000/#settings",
      origin: "http://127.0.0.1:8000",
      hash: "#settings",
    },
    setTimeout(fn, delay) {
      const id = nextTimerId++;
      timers.set(id, { type: "timeout", fn, delay });
      return id;
    },
    clearTimeout(id) {
      timers.delete(id);
    },
    setInterval(fn, delay) {
      const id = nextTimerId++;
      timers.set(id, { type: "interval", fn, delay });
      return id;
    },
    clearInterval(id) {
      timers.delete(id);
    },
    addEventListener(type, fn) {
      if (!windowListeners.has(type)) windowListeners.set(type, []);
      windowListeners.get(type).push(fn);
    },
    removeEventListener(type, fn) {
      const list = windowListeners.get(type);
      if (list) windowListeners.set(type, list.filter((f) => f !== fn));
    },
    dispatchEvent(event) {
      const ev = {
        preventDefault() {
          this.defaultPrevented = true;
        },
        defaultPrevented: false,
        ...event,
      };
      const list = windowListeners.get(ev.type) || [];
      for (const fn of [...list]) {
        fn(ev);
      }
      return ev;
    },
    _timers: timers,
  };

  globalThis.document = doc;
  globalThis.window = win;
  globalThis.FormData = class MockFormData {
    constructor() {
      this.entries = [];
    }
    append(k, v) {
      this.entries.push([k, v]);
    }
  };
  return { doc, win, timers, MockElement };
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

async function flushMicrotasks(rounds = 8) {
  for (let i = 0; i < rounds; i += 1) {
    await Promise.resolve();
  }
}

function findByText(root, tag, textSubstring) {
  return root
    .querySelectorAll(tag)
    .find((el) => el.textContent && el.textContent.includes(textSubstring));
}
"""


def _run_node_test(script_body: str) -> dict[str, object]:
    full_script = NODE_DOM_HARNESS + "\n" + textwrap.dedent(script_body)
    with tempfile.TemporaryDirectory(prefix="fl_frontend_test_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        (tmp_path / "package.json").write_text('{"type": "module"}\n', encoding="utf-8")
        js_copy = tmp_path / "js"
        shutil.copytree(JS_ROOT, js_copy)
        env = os.environ.copy()
        env["FL_WEB_JS_DIR"] = str(js_copy)
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", full_script],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
    if proc.returncode != 0:
        pytest.fail(
            f"Node test script failed (exit {proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    output_lines = [line for line in proc.stdout.strip().splitlines() if line.strip()]
    assert output_lines, f"Expected JSON result line from Node test. STDERR: {proc.stderr}"
    return json.loads(output_lines[-1])


def test_all_audited_frontend_assets_obey_redlines_and_node_syntax() -> None:
    """Enforce zero HTML/eval sinks, LF endings, zero emoji, and valid JS syntax."""
    forbidden_tokens = (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "document.write",
        "eval(",
        "new Function",
    )
    for path in AUDITED_WEB_FILES:
        raw = path.read_bytes()
        assert b"\r\n" not in raw, f"CRLF detected in {path}"
        text = raw.decode("utf-8")
        for token in forbidden_tokens:
            assert token not in text, f"Forbidden token {token!r} found in {path}"
        assert all(ord(ch) < 0x1F000 for ch in text), f"Emoji detected in {path}"

    for js_file in sorted(JS_ROOT.rglob("*.js")):
        res = subprocess.run(
            ["node", "--check", str(js_file)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, f"node --check failed on {js_file}: {res.stderr}"


def test_fix1_settings_nms_iou_step_validates_default_and_boundary_values() -> None:
    """Fix 1: #fl-inf-nms must use step=0.01 so 0.5 and 1.0 have zero stepMismatch."""
    result = _run_node_test(
        """
        const { doc } = createMockEnv();
        const container = doc.createElement("div");
        doc.body.appendChild(container);
        const { mount } = await import(`${WEB_JS_DIR}/pages/settings.js`);

        const defaultSettings = {
          allowed_video_roots: [],
          min_free_disk_gb: 10.0,
          default_frame_interval_sec: 2.0,
          blank_filter: {
            enabled: true,
            preset: "standard",
            solid_std_max: 6.0,
            solid_range_max: 18.0,
            solid_block_std_max: 8.0,
            black_mean_max: 15.0,
            black_std_max: 12.0,
            white_mean_min: 245.0,
            white_std_max: 12.0,
          },
          dedup: {
            enabled: true,
            scope: "TASK",
            preset: "standard",
            max_hamming: 6,
          },
          inference_defaults: {
            batch_size: 8,
            tile_mode: "FULL",
            tile_overlap: 0.15,
            nms_iou: 0.5,
            min_box_px: 8,
            max_box_coverage: 0.95,
            full_tile_coverage: 0.95,
            max_retries: 2,
            endpoint_cooldown_sec: 60,
          },
        };

        const apiFetch = async (url) => {
          if (url === "/api/system/status") {
            return {
              pid: 101,
              status: "running",
              host: "127.0.0.1",
              port: 8000,
              disk_free_gb: 50,
              data_dir: "/tmp",
            };
          }
          if (url === "/api/settings") return defaultSettings;
          if (url.startsWith("/api/endpoints")) return { items: [] };
          if (url.startsWith("/api/browse")) return { roots: [], entries: [] };
          return {};
        };

        const ctrl = mount(container, {
          apiFetch,
          showToast() {},
          confirmDialog: async () => false,
        });
        await flushMicrotasks();

        const nmsInput = container.querySelector("#fl-inf-nms");
        const isStepValid = (input, val) => {
          const min = Number(input.min || 0);
          const max = Number(input.max);
          const step = Number(input.step);
          if (val < min || val > max) return false;
          const scaled = Math.round((val - min) * 1000000) % Math.round(step * 1000000);
          return scaled === 0;
        };

        const numberInputs = container
          .querySelectorAll("input")
          .filter((el) => el.type === "number");
        const invalidDefaults = numberInputs
          .filter((el) => el.value !== "" && !isStepValid(el, Number(el.value)))
          .map((el) => ({ id: el.id, value: el.value, min: el.min, step: el.step }));

        ctrl.destroy();
        console.log(JSON.stringify({
          step: nmsInput.step,
          min: nmsInput.min,
          max: nmsInput.max,
          value: nmsInput.value,
          validDefault05: isStepValid(nmsInput, 0.5),
          validMax10: isStepValid(nmsInput, 1.0),
          validMin001: isStepValid(nmsInput, 0.01),
          invalidDefaults,
        }));
        """
    )
    assert result["step"] == "0.01"
    assert result["min"] == "0.01"
    assert result["max"] == "1"
    assert result["value"] == "0.5"
    assert result["validDefault05"] is True
    assert result["validMax10"] is True
    assert result["validMin001"] is True
    assert result["invalidDefaults"] == []


def test_fix2_bbox_viewer_preserves_aspect_ratio_in_css_and_svg() -> None:
    """Fix 2: .bbox-image uses object-fit: contain and SVG overlay uses xMidYMid meet."""
    css_text = APP_CSS.read_text(encoding="utf-8")
    assert ".bbox-image {\n  object-fit: contain;\n}" in css_text

    result = _run_node_test(
        """
        const { doc } = createMockEnv();
        const { renderBboxViewer } = await import(
          `${WEB_JS_DIR}/components/bbox_viewer.js`
        );

        const cases = [
          { name: "portrait", width: 1080, height: 1920 },
          { name: "four_three", width: 1600, height: 1200 },
          { name: "ultrawide", width: 2560, height: 1080 },
        ];
        const rendered = [];
        for (const c of cases) {
          const host = doc.createElement("div");
          renderBboxViewer(host, {
            task_id: "t1",
            frame_id: 1,
            file_name: `${c.name}.jpg`,
            width: c.width,
            height: c.height,
            detections: [
              { target_id: "tgt1", target_name: "car", x: 10, y: 20, w: 100, h: 80 },
            ],
          });
          const stage = host.querySelector(".bbox-stage");
          const img = host.querySelector(".bbox-image");
          const svg = host.querySelector(".bbox-overlay");
          rendered.push({
            name: c.name,
            aspectRatio: stage.style.aspectRatio,
            imgClass: img.className,
            viewBox: svg.getAttribute("viewBox"),
            preserveAspectRatio: svg.getAttribute("preserveAspectRatio"),
          });
        }
        console.log(JSON.stringify({ rendered }));
        """
    )
    rendered = result["rendered"]
    assert isinstance(rendered, list) and len(rendered) == 3
    for item, expected_dims in zip(rendered, [(1080, 1920), (1600, 1200), (2560, 1080)]):
        w, h = expected_dims
        assert item["aspectRatio"] == f"{w} / {h}"
        assert item["imgClass"] == "bbox-image"
        assert item["viewBox"] == f"0 0 {w} {h}"
        assert item["preserveAspectRatio"] == "xMidYMid meet"


def test_fix3_review_shortcuts_remain_active_when_checkbox_focused() -> None:
    """Fix 3: isEditableElement excludes non-text inputs so review shortcuts keep working."""
    result = _run_node_test(
        """
        const { doc, win } = createMockEnv();
        const container = doc.createElement("div");
        doc.body.appendChild(container);
        const reviewMod = await import(`${WEB_JS_DIR}/pages/workspace_review.js`);
        const { mount, isEditableElement } = reviewMod;

        const calls = [];
        const makeFrame = (fid) => ({
          frame_id: fid,
          file_name: `f${fid}.jpg`,
          width: 640,
          height: 480,
          inference_status: "COMPLETE",
          result_revision: 1,
          hit_target_count: 1,
          detections: [],
          filtered_detections: [],
        });

        const apiFetch = async (url, opts) => {
          calls.push({ url, method: opts?.method || "GET", body: opts?.body || null });
          if (url.includes("/frames?")) {
            return {
              total: 2,
              total_pages: 1,
              filter_options: { targets: [], videos: [], endpoints: [] },
              frames: [makeFrame(11), makeFrame(12)],
            };
          }
          if (url.endsWith("/frames/11") || url.endsWith("/frames/12")) {
            const fid = url.endsWith("/11") ? 11 : 12;
            return {
              ...makeFrame(fid),
              task_id: "t1",
              deleted_by_user: false,
              targets: [],
              batches: [],
              source_path: "/v.mp4",
              target_t_ms: 0,
              actual_pts_ms: 0,
            };
          }
          if (url.endsWith("/frames/delete")) {
            return { updated_count: 1 };
          }
          return {};
        };

        const ctrl = mount(container, { apiFetch, showToast() {} });
        ctrl.onActivate("t1");
        await flushMicrotasks();

        const checkResults = {};
        const inputTypes = [
          "checkbox",
          "radio",
          "button",
          "submit",
          "reset",
          "text",
          "search",
          "number",
          "password",
        ];
        for (const type of inputTypes) {
          const inp = doc.createElement("input");
          inp.type = type;
          checkResults[type] = isEditableElement(inp);
        }
        checkResults.textarea = isEditableElement(doc.createElement("textarea"));
        checkResults.select = isEditableElement(doc.createElement("select"));

        // Focus a grid checkbox and press ArrowRight -> opens detail for frame 11.
        const gridCb = container
          .querySelectorAll("input")
          .find((el) => el.getAttribute("aria-label") === "勾选帧 #11");
        doc.activeElement = gridCb;
        win.dispatchEvent({ type: "keydown", key: "ArrowRight", target: gridCb });
        await flushMicrotasks();
        const navigatedToDetail = calls.some((c) => c.url.endsWith("/frames/11"));

        // Focus filtered-box checkbox in detail view and press X -> deletes frame 11.
        const showFilteredCb = container
          .querySelectorAll("input")
          .find(
            (el) =>
              el.type === "checkbox" &&
              el.parentNode?.textContent?.includes("显示被护栏过滤灰框")
          );
        doc.activeElement = showFilteredCb;
        win.dispatchEvent({ type: "keydown", key: "x", target: showFilteredCb });
        await flushMicrotasks();
        const deletedFromCheckboxFocus = calls.some((c) =>
          c.url.endsWith("/frames/delete")
        );

        // Focus text input and press ArrowLeft -> shortcut suppressed.
        const callCountBeforeText = calls.length;
        const textInput = doc.createElement("input");
        textInput.type = "text";
        doc.activeElement = textInput;
        win.dispatchEvent({ type: "keydown", key: "ArrowLeft", target: textInput });
        await flushMicrotasks();
        const textBlockedShortcut = calls.length === callCountBeforeText;

        ctrl.destroy();
        console.log(JSON.stringify({
          checkResults,
          navigatedToDetail,
          deletedFromCheckboxFocus,
          textBlockedShortcut,
        }));
        """
    )
    cr = result["checkResults"]
    assert isinstance(cr, dict)
    for non_editable in ("checkbox", "radio", "button", "submit", "reset"):
        assert cr[non_editable] is False
    for editable in ("text", "search", "number", "password", "textarea", "select"):
        assert cr[editable] is True
    assert result["navigatedToDetail"] is True
    assert result["deletedFromCheckboxFocus"] is True
    assert result["textBlockedShortcut"] is True


def test_fix4_workspace_stream_pause_stop_initial_task_seqs_and_append_guard() -> None:
    """Fix 4: streamPaused, stopStream on switch, single initial load, seq guards, append guard."""
    main_js = (JS_ROOT / "main.js").read_text(encoding="utf-8")
    assert "initialTaskId: requestedTaskId" in main_js
    assert "workspaceController.resumeStream?.(false)" in main_js

    result = _run_node_test(
        """
        const { doc } = createMockEnv();
        const { mount } = await import(`${WEB_JS_DIR}/pages/workspace.js`);

        const twoTasks = {
          items: [
            { task_id: "task_a", name: "A", status: "PAUSED" },
            { task_id: "task_b", name: "B", status: "PAUSED" },
          ],
        };
        const makeMon = (id, name, status = "PAUSED", retained = 0) => ({
          task_id: id,
          name,
          status,
          endpoints: [],
          videos: [],
          funnel: { frames_retained: retained },
        });
        const makeFrameDetail = (tid, fid) => ({
          task_id: tid,
          frame_id: fid,
          file_name: `f${fid}.jpg`,
          width: 640,
          height: 480,
          target_t_ms: fid * 100,
          actual_pts_ms: fid * 100,
          inference_status: "COMPLETE",
          result_revision: 1,
          detections: [],
          targets: [],
        });

        // 4a & 4c: initialTaskId single loadTasks + pauseStream blocks zombie SSE.
        const c1 = doc.createElement("div");
        doc.body.appendChild(c1);
        let tasksFetchCount = 0;
        const monDef = deferred();
        const sseOpened = [];

        const ctrl1 = mount(c1, {
          initialTaskId: "task_b",
          apiFetch: async (url) => {
            if (url === "/api/tasks") {
              tasksFetchCount += 1;
              return twoTasks;
            }
            if (url === "/api/tasks/task_b/monitor") return monDef.promise;
            return { items: [] };
          },
          subscribeEvents: (url) => {
            sseOpened.push(url);
            return () => {};
          },
          showToast() {},
          confirmDialog: async () => true,
        });
        await flushMicrotasks();
        ctrl1.pauseStream();
        monDef.resolve(makeMon("task_b", "B"));
        await flushMicrotasks();
        const sseAfterPausedResolve = sseOpened.length;
        const selectedVal = c1.querySelector("#ws-task-select").value;
        ctrl1.resumeStream();
        const sseAfterResume = sseOpened.length;
        ctrl1.destroy();

        // 4b: stopStream at top of selectAndMonitorTask when switching to failing Task B.
        const c2 = doc.createElement("div");
        doc.body.appendChild(c2);
        let closedA = false;
        const openStreams2 = [];
        const ctrl2 = mount(c2, {
          initialTaskId: "task_a",
          apiFetch: async (url) => {
            if (url === "/api/tasks") return twoTasks;
            if (url === "/api/tasks/task_a/monitor") return makeMon("task_a", "A");
            if (url === "/api/tasks/task_b/monitor") throw new Error("boom monitor B");
            return { items: [] };
          },
          subscribeEvents: (url) => {
            openStreams2.push(url);
            return () => {
              if (url.includes("task_a")) closedA = true;
            };
          },
          showToast() {},
          confirmDialog: async () => true,
        });
        await flushMicrotasks();
        const sel2 = c2.querySelector("#ws-task-select");
        sel2.value = "task_b";
        sel2.dispatchEvent({ type: "change" });
        await flushMicrotasks();
        ctrl2.destroy();

        // 4d & 4e: monitorSeq + detailSeq + appendDrawer cross-task guard.
        const c3 = doc.createElement("div");
        doc.body.appendChild(c3);
        const monADef = deferred();
        const monBDef = deferred();
        const frame1Def = deferred();
        const frame2Def = deferred();
        const appendBDef = deferred();
        const sseUrls3 = [];

        const ctrl3 = mount(c3, {
          initialTaskId: "task_a",
          apiFetch: async (url) => {
            if (url === "/api/tasks") return twoTasks;
            if (url === "/api/tasks/task_a/monitor") return monADef.promise;
            if (url === "/api/tasks/task_b/monitor") return monBDef.promise;
            if (url.startsWith("/api/tasks/task_b/frames?")) {
              return {
                total: 2,
                page: 1,
                page_size: 50,
                total_pages: 1,
                items: [
                  {
                    frame_id: 1,
                    file_name: "f1.jpg",
                    inference_status: "COMPLETE",
                    hit_target_count: 1,
                    actual_pts_ms: 100,
                  },
                  {
                    frame_id: 2,
                    file_name: "f2.jpg",
                    inference_status: "COMPLETE",
                    hit_target_count: 2,
                    actual_pts_ms: 200,
                  },
                ],
              };
            }
            if (url === "/api/tasks/task_b/frames/1") return frame1Def.promise;
            if (url === "/api/tasks/task_b/frames/2") return frame2Def.promise;
            if (url === "/api/tasks/task_b") return appendBDef.promise;
            if (url.startsWith("/api/targets")) {
              return { items: [{ target_id: "t_new", name: "New", archived: false }] };
            }
            return { items: [] };
          },
          subscribeEvents: (url) => {
            sseUrls3.push(url);
            return () => {};
          },
          showToast() {},
          confirmDialog: async () => true,
        });
        await flushMicrotasks();
        const sel3 = c3.querySelector("#ws-task-select");
        sel3.value = "task_b";
        sel3.dispatchEvent({ type: "change" });
        monBDef.resolve(makeMon("task_b", "B-FRESH", "PAUSED", 2));
        await flushMicrotasks();
        monADef.resolve(makeMon("task_a", "A-STALE", "FAILED", 99));
        await flushMicrotasks();
        const statusCardVal = c3.querySelector(".fl-stat-value").textContent;
        const sseUrlsAfterMonitorRace = [...sseUrls3];

        // detailSeq: frame 1 slow, click frame 2 fast -> frame 2 stays rendered.
        findByText(c3, "button", "保留帧带框预览").click();
        await flushMicrotasks();
        const frame2Btn = c3
          .querySelectorAll(".frame-item-btn")
          .find((b) => b.dataset.frameId === "2");
        frame2Btn.click();
        frame2Def.resolve(makeFrameDetail("task_b", 2));
        await flushMicrotasks();
        frame1Def.resolve(makeFrameDetail("task_b", 1));
        await flushMicrotasks();
        const renderedFrameTitle = c3
          .querySelector(".frame-preview-pane")
          .querySelector("h3").textContent;

        // appendDrawer cross-task guard: open on task_b, switch to task_a before resolve.
        findByText(c3, "button", "追加目标").click();
        sel3.value = "task_a";
        sel3.dispatchEvent({ type: "change" });
        appendBDef.resolve({ task_id: "task_b", snapshot: { targets: [] } });
        await flushMicrotasks();
        const appendDrawerHiddenAfterSwitch = c3.querySelector(".fl-append-drawer").hidden;

        ctrl3.destroy();
        console.log(JSON.stringify({
          tasksFetchCount,
          selectedVal,
          sseAfterPausedResolve,
          sseAfterResume,
          closedAOnSwitchFailure: closedA,
          openStreams2,
          statusCardVal,
          sseUrlsAfterMonitorRace,
          renderedFrameTitle,
          appendDrawerHiddenAfterSwitch,
        }));
        """
    )
    assert result["tasksFetchCount"] == 1
    assert result["selectedVal"] == "task_b"
    assert result["sseAfterPausedResolve"] == 0
    assert result["sseAfterResume"] == 1
    assert result["closedAOnSwitchFailure"] is True
    assert result["openStreams2"] == ["/api/tasks/task_a/events"]
    assert result["statusCardVal"] == "已暂停"
    assert result["sseUrlsAfterMonitorRace"] == ["/api/tasks/task_b/events"]
    assert "f2.jpg" in str(result["renderedFrameTitle"])
    assert result["appendDrawerHiddenAfterSwitch"] is True


def test_fix5_workspace_sse_ticks_memoize_rerun_select_and_banners() -> None:
    """Fix 5: 1s SSE ticks with unchanged state preserve rerunSelect options and banner DOM."""
    result = _run_node_test(
        """
        const { doc } = createMockEnv();
        const container = doc.createElement("div");
        doc.body.appendChild(container);
        const { mount } = await import(`${WEB_JS_DIR}/pages/workspace.js`);

        const baseMonitor = {
          task_id: "task_1",
          name: "T1",
          status: "PAUSED",
          pause_reason: "SERVER_RESTARTED",
          endpoints: [
            { endpoint_id: "ep1", name: "Node One", status: "HEALTHY" },
            { endpoint_id: "ep2", name: "Node Two", status: "HEALTHY" },
          ],
          videos: [],
          funnel: { frames_retained: 0, batches_succeeded: 0, batches_failed: 0 },
        };

        let sseHandlers = null;
        const ctrl = mount(container, {
          initialTaskId: "task_1",
          apiFetch: async (url) => {
            if (url === "/api/tasks") {
              return { items: [{ task_id: "task_1", name: "T1", status: "PAUSED" }] };
            }
            if (url === "/api/tasks/task_1/monitor") return baseMonitor;
            return { items: [] };
          },
          subscribeEvents: (_url, handlers) => {
            sseHandlers = handlers;
            return () => {};
          },
          showToast() {},
          confirmDialog: async () => true,
        });
        await flushMicrotasks();

        const rerunSelect = container
          .querySelectorAll("select")
          .find((s) => s.getAttribute("aria-label") === "选择要重跑的模型节点");
        rerunSelect.value = "ep2";
        const initialOpt0 = rerunSelect.options[0];
        const initialOpt1 = rerunSelect.options[1];
        const alertsHost = container.querySelector(".alerts");
        const initialBannerBtn = findByText(alertsHost, "button", "确认并继续任务");

        for (let i = 0; i < 3; i += 1) {
          sseHandlers.monitor({ data: JSON.stringify(baseMonitor) });
        }

        const sameOpt0 = rerunSelect.options[0] === initialOpt0;
        const sameOpt1 = rerunSelect.options[1] === initialOpt1;
        const keptSelection = rerunSelect.value === "ep2";
        const sameBannerBtn =
          findByText(alertsHost, "button", "确认并继续任务") === initialBannerBtn;

        sseHandlers.monitor({
          data: JSON.stringify({
            ...baseMonitor,
            status: "RUNNING",
            pause_reason: null,
            endpoints: [{ endpoint_id: "ep3", name: "Node Three", status: "HEALTHY" }],
          }),
        });
        const bannerCountAfterRunning = alertsHost.children.length;
        const updatedOptionValue = rerunSelect.options[0]?.value;

        ctrl.destroy();
        console.log(JSON.stringify({
          sameOpt0,
          sameOpt1,
          keptSelection,
          sameBannerBtn,
          bannerCountAfterRunning,
          updatedOptionValue,
        }));
        """
    )
    assert result["sameOpt0"] is True
    assert result["sameOpt1"] is True
    assert result["keptSelection"] is True
    assert result["sameBannerBtn"] is True
    assert result["bannerCountAfterRunning"] == 0
    assert result["updatedOptionValue"] == "ep3"


def test_fix6_archived_targets_pruned_from_selected_target_ids() -> None:
    """Fix 6: tasks.js and playground.js prune archived/removed targets from selection."""
    result = _run_node_test(
        """
        const { doc } = createMockEnv();
        const { mount: mountTasks } = await import(`${WEB_JS_DIR}/pages/tasks.js`);
        const { mount: mountPlayground } = await import(`${WEB_JS_DIR}/pages/playground.js`);

        const sampleEp = {
          endpoint_id: "ep1",
          name: "EP1",
          mode: "DETECTION",
          model: "m",
          parser_profile: "json_bbox",
          max_concurrency: 2,
          enabled: true,
          archived: false,
        };

        // tasks.js
        const tc = doc.createElement("div");
        doc.body.appendChild(tc);
        let taskTargets = [
          { target_id: "t1", name: "Excavator", group_name: "G1", archived: false },
          { target_id: "t2", name: "Crane", group_name: "G1", archived: false },
        ];
        const tCtrl = mountTasks(tc, {
          apiFetch: async (url) => {
            if (url === "/api/settings") {
              return {
                allowed_video_roots: [],
                inference_defaults: {},
                blank_filter: {},
                dedup: {},
              };
            }
            if (url.startsWith("/api/targets")) return { items: taskTargets };
            if (url.startsWith("/api/endpoints")) return { items: [sampleEp] };
            if (url === "/api/tasks") return { items: [] };
            if (url.startsWith("/api/browse")) return { roots: [], entries: [] };
            return {};
          },
          showToast() {},
          confirmDialog: async () => true,
        });
        await flushMicrotasks();
        findByText(tc, "button", "全选未归档目标").click();
        const summaryBefore = tc
          .querySelectorAll("span")
          .find((s) => s.textContent.includes("已选 2 / 2")).textContent;

        taskTargets = [
          { target_id: "t1", name: "Excavator", group_name: "G1", archived: false },
          { target_id: "t2", name: "Crane", group_name: "G1", archived: true },
        ];
        await tCtrl.refresh();
        await flushMicrotasks();
        const summaryAfter = tc
          .querySelectorAll("span")
          .find((s) => s.textContent.includes("已选 1 / 1")).textContent;
        tCtrl.destroy();

        // playground.js
        const pc = doc.createElement("div");
        doc.body.appendChild(pc);
        let pgTargets = [
          { target_id: "t1", name: "Excavator", group_name: "G1", archived: false },
          { target_id: "t2", name: "Crane", group_name: "G1", archived: false },
        ];
        let pgRunPayload = null;
        const pCtrl = mountPlayground(pc, {
          apiFetch: async (url, opts) => {
            if (url === "/api/endpoints") return { items: [sampleEp] };
            if (url === "/api/targets") return { items: pgTargets };
            if (url === "/api/playground/upload") {
              return {
                session_id: "s1",
                media_type: "image",
                original_filename: "a.jpg",
                frame_count: 1,
                size_bytes: 100,
                frames: [
                  {
                    frame_index: 0,
                    file_name: "a.jpg",
                    width: 320,
                    height: 240,
                    image_url: "/img",
                  },
                ],
              };
            }
            if (url === "/api/playground/run") {
              pgRunPayload = JSON.parse(opts.body);
              return {
                mode: "TARGET_SIMULATION",
                tile_mode: "FULL",
                results: [],
                frames: [],
              };
            }
            return {};
          },
          showToast() {},
        });
        await flushMicrotasks();

        const pickerCbs = pc.querySelector(".pg-target-list").querySelectorAll("input");
        for (const cb of pickerCbs) {
          cb.checked = true;
          cb.dispatchEvent({ type: "change" });
        }
        const getPgCount = () =>
          pc
            .querySelectorAll("span")
            .find((s) => s.textContent.startsWith("已选对象库目标:")).textContent;

        const pgCountBefore = getPgCount();
        pgTargets = [
          { target_id: "t1", name: "Excavator", group_name: "G1", archived: false },
          { target_id: "t2", name: "Crane", group_name: "G1", archived: true },
        ];
        await pCtrl.refresh();
        await flushMicrotasks();
        const pgCountAfter = getPgCount();

        const fileInp = pc.querySelectorAll("input").find((i) => i.type === "file");
        fileInp.files = [{ name: "a.jpg" }];
        findByText(pc, "button", "上传素材").click();
        await flushMicrotasks();
        findByText(pc, "button", "开始测试").click();
        await flushMicrotasks();

        findByText(pc, "button", "清空已选").click();
        const pgCountCleared = getPgCount();
        pCtrl.destroy();

        console.log(JSON.stringify({
          summaryBefore,
          summaryAfter,
          pgCountBefore,
          pgCountAfter,
          pgRunTargetIds: pgRunPayload?.target_ids,
          pgCountCleared,
        }));
        """
    )
    assert "已选 2 / 2" in str(result["summaryBefore"])
    assert "已选 1 / 1" in str(result["summaryAfter"])
    assert result["pgCountBefore"] == "已选对象库目标: 2"
    assert result["pgCountAfter"] == "已选对象库目标: 1"
    assert result["pgRunTargetIds"] == ["t1"]
    assert result["pgCountCleared"] == "已选对象库目标: 0"


def test_fix7_review_mutations_guard_against_cross_task_races() -> None:
    """Fix 7: review mutations drop stale cross-task responses cleanly."""
    result = _run_node_test(
        r"""
        const { doc } = createMockEnv();
        const container = doc.createElement("div");
        doc.body.appendChild(container);
        const { mount } = await import(`${WEB_JS_DIR}/pages/workspace_review.js`);

        const delDef = deferred();
        const revDef = deferred();
        const toasts = [];
        const framesFetchTaskIds = [];

        const makeFramesResp = (taskId) => ({
          total: 1,
          total_pages: 1,
          filter_options: { targets: [], videos: [], endpoints: [] },
          frames: [
            {
              frame_id: 1,
              file_name: `${taskId}_f1.jpg`,
              width: 320,
              height: 240,
              inference_status: "COMPLETE",
              result_revision: 1,
              hit_target_count: 1,
              deleted_by_user: false,
              detections: [],
              filtered_detections: [],
            },
          ],
        });

        const ctrl = mount(container, {
          apiFetch: async (url) => {
            if (url.includes("/frames?")) {
              const m = url.match(/\/api\/tasks\/([^/]+)\/frames/);
              if (m) framesFetchTaskIds.push(m[1]);
              return makeFramesResp(m[1]);
            }
            if (url.endsWith("/frames/1")) {
              const m = url.match(/\/api\/tasks\/([^/]+)\/frames/);
              return {
                frame_id: 1,
                task_id: m[1],
                file_name: `${m[1]}_f1.jpg`,
                width: 320,
                height: 240,
                inference_status: "COMPLETE",
                result_revision: 1,
                deleted_by_user: false,
                targets: [],
                detections: [],
                filtered_detections: [],
                batches: [],
                source_path: "/v.mp4",
                target_t_ms: 0,
                actual_pts_ms: 0,
              };
            }
            if (url === "/api/tasks/task_a/frames/delete") return delDef.promise;
            if (url === "/api/tasks/task_b/frames/1/mark-reviewed") return revDef.promise;
            return { updated_count: 1 };
          },
          showToast: (msg, type) => toasts.push({ msg, type }),
        });

        // 1. Delete on task_a, switch to task_b before it resolves.
        ctrl.onActivate("task_a");
        await flushMicrotasks();
        const gridDelBtn = container
          .querySelector(".fl-review-card-actions")
          .querySelector(".danger");
        gridDelBtn.click();
        ctrl.onActivate("task_b");
        await flushMicrotasks();

        const fetchesBeforeDelResolve = framesFetchTaskIds.length;
        delDef.resolve({ updated_count: 1 });
        await flushMicrotasks();

        const undoBtnDisabledOnB = findByText(container, "button", "撤销上次操作").disabled;
        const noExtraFetchAfterStaleDel =
          framesFetchTaskIds.length === fetchesBeforeDelResolve;

        // 2. markCurrentReviewed on task_b, switch to task_c before 409 rejects.
        findByText(container, "button", "查看大图").click();
        await flushMicrotasks();
        findByText(container, "button", "标记已复核").click();
        ctrl.onActivate("task_c");
        await flushMicrotasks();

        const toastsBefore409 = toasts.length;
        const err409 = new Error("revision mismatch");
        err409.status = 409;
        err409.detail = { current_revision: 9 };
        revDef.reject(err409);
        await flushMicrotasks();

        findByText(container, "button", "查看大图").click();
        await flushMicrotasks();
        const alertsOnC = container.querySelector(".alerts").children.length;
        const noStale409Toast = toasts.length === toastsBefore409;

        ctrl.destroy();
        console.log(JSON.stringify({
          undoBtnDisabledOnB,
          noExtraFetchAfterStaleDel,
          alertsOnC,
          noStale409Toast,
        }));
        """
    )
    assert result["undoBtnDisabledOnB"] is True
    assert result["noExtraFetchAfterStaleDel"] is True
    assert result["alertsOnC"] == 0
    assert result["noStale409Toast"] is True


def test_fix8_playground_disables_upload_during_run_and_clears_404_session() -> None:
    """Fix 8: uploadBtn disabled during run, session_id guarded, 404 clears local session."""
    result = _run_node_test(
        """
        const { doc } = createMockEnv();
        const container = doc.createElement("div");
        doc.body.appendChild(container);
        const { mount } = await import(`${WEB_JS_DIR}/pages/playground.js`);

        const runDef = deferred();
        const clearDef = deferred();
        const toasts = [];
        let uploadCount = 0;

        const ctrl = mount(container, {
          apiFetch: async (url, opts) => {
            if (url === "/api/endpoints") {
              return {
                items: [
                  {
                    endpoint_id: "ep1",
                    name: "EP1",
                    mode: "DETECTION",
                    model: "m",
                    parser_profile: "json_bbox",
                    max_concurrency: 2,
                    enabled: true,
                    archived: false,
                  },
                ],
              };
            }
            if (url === "/api/targets") return { items: [] };
            if (url === "/api/playground/upload") {
              uploadCount += 1;
              return {
                session_id: `sess_${uploadCount}`,
                media_type: "image",
                original_filename: "a.jpg",
                frame_count: 1,
                size_bytes: 120,
                frames: [
                  {
                    frame_index: 0,
                    file_name: "a.jpg",
                    width: 320,
                    height: 240,
                    image_url: "/img",
                  },
                ],
              };
            }
            if (url === "/api/playground/run") return runDef.promise;
            if (
              url.startsWith("/api/playground/sessions/") &&
              opts?.method === "DELETE"
            ) {
              return clearDef.promise;
            }
            return {};
          },
          showToast: (msg, type) => toasts.push({ msg, type }),
        });
        await flushMicrotasks();

        const fileInp = container.querySelectorAll("input").find((i) => i.type === "file");
        const uploadBtn = findByText(container, "button", "上传素材");
        const clearBtn = findByText(container, "button", "清理当前会话");
        const runBtn = findByText(container, "button", "开始测试");
        const customTargets = container
          .querySelectorAll("textarea")
          .find((t) => t.placeholder.includes("测试目标词"));

        fileInp.files = [{ name: "a.jpg" }];
        uploadBtn.click();
        await flushMicrotasks();

        customTargets.value = "car";
        runBtn.click();
        const uploadDisabledDuringRun = uploadBtn.disabled;
        const clearDisabledDuringRun = clearBtn.disabled;

        runDef.resolve({
          mode: "TARGET_SIMULATION",
          tile_mode: "FULL",
          results: [
            {
              endpoint_id: "ep1",
              ok: true,
              model: "m",
              mode: "DETECTION",
              parser_profile: "json_bbox",
              frames: [],
            },
          ],
          frames: [],
        });
        await flushMicrotasks();
        const uploadEnabledAfterRun = !uploadBtn.disabled;

        clearBtn.click();
        const clearDisabledInFlight = clearBtn.disabled;
        const err404 = new Error("session expired");
        err404.status = 404;
        clearDef.reject(err404);
        await flushMicrotasks();

        const clearDisabledAfter404 = clearBtn.disabled;
        const errorHiddenAfter404 = container.querySelector(".notice").hidden;
        const sessionMetaAfter404 =
          container
            .querySelectorAll("p")
            .find((p) => p.textContent.includes("尚未上传测试素材"))?.textContent || "";
        const infoToast404 = toasts.find(
          (t) => t.type === "info" && t.msg.includes("已过期")
        );

        ctrl.destroy();
        console.log(JSON.stringify({
          uploadDisabledDuringRun,
          clearDisabledDuringRun,
          uploadEnabledAfterRun,
          clearDisabledInFlight,
          clearDisabledAfter404,
          errorHiddenAfter404,
          clearedSessionMeta: sessionMetaAfter404.includes("尚未上传测试素材"),
          gotInfoToast404: Boolean(infoToast404),
        }));
        """
    )
    assert result["uploadDisabledDuringRun"] is True
    assert result["clearDisabledDuringRun"] is True
    assert result["uploadEnabledAfterRun"] is True
    assert result["clearDisabledInFlight"] is True
    assert result["clearDisabledAfter404"] is True
    assert result["errorHiddenAfter404"] is True
    assert result["clearedSessionMeta"] is True
    assert result["gotInfoToast404"] is True

    pg_source = (JS_ROOT / "pages" / "playground.js").read_text(encoding="utf-8")
    assert "if (state.session?.session_id !== payload.session_id)" in pg_source


def test_fix9_workspace_preview_shows_total_count_and_paginates_with_frames_seq() -> None:
    """Fix 9: Preview tab shows frames/total, paginates when total > 50, guards races."""
    result = _run_node_test(
        """
        const { doc } = createMockEnv();
        const container = doc.createElement("div");
        doc.body.appendChild(container);
        const { mount } = await import(`${WEB_JS_DIR}/pages/workspace.js`);

        const requestedUrls = [];
        let page1Count = 0;
        const slowPage1Def = deferred();
        const page2Def = deferred();
        const page3Def = deferred();

        const makePage = (page, count, total) => ({
          total,
          page,
          page_size: 50,
          total_pages: Math.ceil(total / 50),
          items: Array.from({ length: count }, (_, i) => ({
            frame_id: (page - 1) * 50 + i + 1,
            file_name: `p${page}_f${i + 1}.jpg`,
            inference_status: "COMPLETE",
            hit_target_count: 1,
            actual_pts_ms: i * 1000,
          })),
        });

        const ctrl = mount(container, {
          initialTaskId: "t1",
          apiFetch: async (url) => {
            requestedUrls.push(url);
            if (url === "/api/tasks") {
              return { items: [{ task_id: "t1", name: "T1", status: "COMPLETED" }] };
            }
            if (url === "/api/tasks/t1/monitor") {
              return {
                task_id: "t1",
                name: "T1",
                status: "COMPLETED",
                endpoints: [],
                videos: [],
                funnel: { frames_retained: 125 },
              };
            }
            if (url === "/api/tasks/t1/frames?page=1&page_size=50") {
              page1Count += 1;
              return page1Count === 1 ? makePage(1, 50, 125) : slowPage1Def.promise;
            }
            if (url === "/api/tasks/t1/frames?page=2&page_size=50") return page2Def.promise;
            if (url === "/api/tasks/t1/frames?page=3&page_size=50") return page3Def.promise;
            if (url.startsWith("/api/tasks/t1/frames/")) {
              const fid = Number(url.split("/").pop());
              return {
                task_id: "t1",
                frame_id: fid,
                file_name: `f${fid}.jpg`,
                width: 320,
                height: 240,
                target_t_ms: 0,
                actual_pts_ms: 0,
                inference_status: "COMPLETE",
                result_revision: 1,
                detections: [],
                targets: [],
              };
            }
            return { items: [] };
          },
          subscribeEvents: () => () => {},
          showToast() {},
          confirmDialog: async () => true,
        });
        await flushMicrotasks();

        findByText(container, "button", "保留帧带框预览").click();
        await flushMicrotasks();

        const sidebar = container.querySelector(".frame-sidebar");
        const getCount = () =>
          sidebar.querySelectorAll("span").find((s) => s.textContent.includes("帧"))
            .textContent;
        const getPageInfo = () =>
          sidebar.querySelectorAll("span").find((s) => s.textContent.includes("第"))
            .textContent;

        const countPage1 = getCount();
        const nextBtn = findByText(sidebar, "button", "下一页");
        const prevBtn = findByText(sidebar, "button", "上一页");
        const pagerVisiblePage1 = !nextBtn.parentNode.hidden;
        const pageInfo1 = getPageInfo();
        const prevDisabled1 = prevBtn.disabled;
        const nextDisabled1 = nextBtn.disabled;

        nextBtn.click();
        page2Def.resolve(makePage(2, 50, 125));
        await flushMicrotasks();
        const pageInfo2 = getPageInfo();

        // Race check with framesSeq: Prev (slow page=1) then Next (fast page=3).
        prevBtn.click();
        nextBtn.click();
        page3Def.resolve(makePage(3, 25, 125));
        await flushMicrotasks();
        slowPage1Def.resolve(makePage(1, 50, 125));
        await flushMicrotasks();

        const countPage3 = getCount();
        const pageInfo3 = getPageInfo();
        const nextDisabled3 = nextBtn.disabled;

        ctrl.destroy();
        console.log(JSON.stringify({
          countPage1,
          pagerVisiblePage1,
          pageInfo1,
          prevDisabled1,
          nextDisabled1,
          pageInfo2,
          countPage3,
          pageInfo3,
          nextDisabled3,
          fetchedPage1: requestedUrls.includes("/api/tasks/t1/frames?page=1&page_size=50"),
          fetchedPage2: requestedUrls.includes("/api/tasks/t1/frames?page=2&page_size=50"),
          fetchedPage3: requestedUrls.includes("/api/tasks/t1/frames?page=3&page_size=50"),
        }));
        """
    )
    assert result["countPage1"] == "50 / 125 帧"
    assert result["pagerVisiblePage1"] is True
    assert result["pageInfo1"] == "第 1 / 3 页"
    assert result["prevDisabled1"] is True
    assert result["nextDisabled1"] is False
    assert result["pageInfo2"] == "第 2 / 3 页"
    assert result["countPage3"] == "25 / 125 帧"
    assert result["pageInfo3"] == "第 3 / 3 页"
    assert result["nextDisabled3"] is True
    assert result["fetchedPage1"] is True
    assert result["fetchedPage2"] is True
    assert result["fetchedPage3"] is True


def test_fix10_settings_resets_shutdown_on_new_pid_and_pauses_polling_when_hidden() -> None:
    """Fix 10: settings.js tracks lastPid and supports pausePolling/resumePolling."""
    main_js = (JS_ROOT / "main.js").read_text(encoding="utf-8")
    assert "settingsController?.pausePolling" in main_js
    assert "settingsController.resumePolling?.()" in main_js

    result = _run_node_test(
        """
        const { doc, timers } = createMockEnv();
        const container = doc.createElement("div");
        doc.body.appendChild(container);
        const { mount } = await import(`${WEB_JS_DIR}/pages/settings.js`);

        const makeStatus = (pid, status) => ({
          pid,
          status,
          host: "127.0.0.1",
          port: 8000,
          disk_free_gb: 50,
          data_dir: "/tmp",
        });

        const statusQueue = [
          makeStatus(1001, "running"),
          makeStatus(1001, "shutting_down"),
          makeStatus(2002, "running"),
          makeStatus(2002, "running"),
        ];
        let statusPollCount = 0;

        const ctrl = mount(container, {
          apiFetch: async (url, opts) => {
            if (url === "/api/system/status") {
              statusPollCount += 1;
              return statusQueue.shift() || makeStatus(2002, "running");
            }
            if (url === "/api/system/shutdown" && opts?.method === "POST") {
              return { ok: true };
            }
            if (url === "/api/settings") {
              return {
                allowed_video_roots: [],
                inference_defaults: {},
                blank_filter: {},
                dedup: {},
              };
            }
            if (url.startsWith("/api/endpoints")) return { items: [] };
            if (url.startsWith("/api/browse")) return { roots: [], entries: [] };
            return {};
          },
          showToast() {},
          confirmDialog: async () => true,
        });
        await flushMicrotasks();

        const shutdownBtn = findByText(container, "button", "停止服务");
        const badge = container.querySelector(".fl-badge");
        const initialBtnEnabled = !shutdownBtn.disabled;
        const initialBadge = badge.textContent;

        shutdownBtn.click();
        await flushMicrotasks();
        const disabledAfterShutdown = shutdownBtn.disabled;
        const badgeAfterShutdown = badge.textContent;

        // Same PID shutting_down -> stays disabled.
        [...timers.values()][0].fn();
        await flushMicrotasks();
        const disabledDuringSamePid = shutdownBtn.disabled;

        // New PID 2002 running -> shutdownAccepted resets.
        [...timers.values()][0].fn();
        await flushMicrotasks();
        const enabledAfterRestartNewPid = !shutdownBtn.disabled;
        const badgeAfterRestart = badge.textContent;

        // pausePolling clears timer and stops polling.
        ctrl.pausePolling();
        const timersWhilePaused = timers.size;
        const pollsBeforeResume = statusPollCount;

        // resumePolling polls immediately and reschedules.
        ctrl.resumePolling();
        await flushMicrotasks();
        const pollsAfterResume = statusPollCount;
        const timersAfterResume = timers.size;

        ctrl.destroy();
        console.log(JSON.stringify({
          initialBtnEnabled,
          initialBadge,
          disabledAfterShutdown,
          badgeAfterShutdown,
          disabledDuringSamePid,
          enabledAfterRestartNewPid,
          badgeAfterRestart,
          timersWhilePaused,
          pollsDeltaAfterResume: pollsAfterResume - pollsBeforeResume,
          timersAfterResume,
        }));
        """
    )
    assert result["initialBtnEnabled"] is True
    assert result["initialBadge"] == "运行中 (PID 1001)"
    assert result["disabledAfterShutdown"] is True
    assert result["badgeAfterShutdown"] == "正在停止"
    assert result["disabledDuringSamePid"] is True
    assert result["enabledAfterRestartNewPid"] is True
    assert result["badgeAfterRestart"] == "运行中 (PID 2002)"
    assert result["timersWhilePaused"] == 0
    assert result["pollsDeltaAfterResume"] == 1
    assert result["timersAfterResume"] == 1


def test_fix11_workspace_export_resets_stale_monitor_on_task_switch() -> None:
    """Fix 11: workspace_export.js resets currentMonitor when switching tasks with null."""
    result = _run_node_test(
        """
        const { doc } = createMockEnv();
        const container = doc.createElement("div");
        doc.body.appendChild(container);
        const { mount } = await import(`${WEB_JS_DIR}/pages/workspace_export.js`);

        const ctrl = mount(container, {
          apiFetch: async (url) => {
            if (url === "/api/tasks/task_a") {
              return {
                task_id: "task_a",
                name: "Task A",
                snapshot: {
                  mode: "DETECTION",
                  targets: [{ target_id: "t1", name: "T1" }],
                },
                counts: { frames: { RETAINED: 42 } },
              };
            }
            if (url === "/api/tasks/task_b") {
              return {
                task_id: "task_b",
                name: "Task B",
                snapshot: {
                  mode: "CLASSIFICATION",
                  targets: [
                    { target_id: "t2", name: "T2" },
                    { target_id: "t3", name: "T3" },
                  ],
                },
                counts: { frames: { RETAINED: 7 } },
              };
            }
            if (url.endsWith("/exports")) return { items: [] };
            return {};
          },
          showToast() {},
        });

        await ctrl.onActivate("task_a", {
          task_id: "task_a",
          name: "Task A",
          mode: "DETECTION",
          funnel: { frames_retained: 42 },
          target_count: 1,
        });
        const getSummary = () =>
          container
            .querySelectorAll("p")
            .find((p) => p.textContent.includes("当前任务：")).textContent;
        const summaryA = getSummary();

        // Switch to task_b with monitor=null -> must not retain Task A's retained=42.
        await ctrl.onActivate("task_b", null);
        const summaryB = getSummary();

        // Deactivate (taskId=null) -> hides workspace body cleanly.
        await ctrl.onActivate(null, null);
        const emptyVisible = !container.querySelectorAll("p")[0].hidden;

        ctrl.destroy();
        console.log(JSON.stringify({ summaryA, summaryB, emptyVisible }));
        """
    )
    assert "保留帧 42" in str(result["summaryA"])
    assert "保留帧 7" in str(result["summaryB"])
    assert "保留帧 42" not in str(result["summaryB"])
    assert "CLASSIFICATION" in str(result["summaryB"])
    assert result["emptyVisible"] is True
