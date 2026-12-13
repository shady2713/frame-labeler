from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import tempfile
import textwrap
from pathlib import Path

import pytest

from frame_labeler.api.routes.playground import PlaygroundRunRequest

REPO_ROOT = Path(__file__).resolve().parents[2]
WEB_ROOT = REPO_ROOT / "src" / "frame_labeler" / "web"
JS_ROOT = WEB_ROOT / "js"

PARTITION_D_JS_FILES = [
    JS_ROOT / "pages" / "playground.js",
    JS_ROOT / "pages" / "settings.js",
    JS_ROOT / "pages" / "tasks.js",
    JS_ROOT / "pages" / "workspace_review.js",
    JS_ROOT / "pages" / "workspace_export.js",
]

# Deterministic Node DOM + timer harness importing real ES modules from web/js.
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
      this.required = false;
      this.checked = false;
      this.selected = false;
      this.indeterminate = false;
      this.value = "";
      this.type = "";
      this.name = "";
      this.id = "";
      this.title = "";
      this.className = "";
      this.src = "";
      this.alt = "";
      this.href = "";
      this.hash = "";
      this.placeholder = "";
      this.files = [];
      this.isContentEditable = false;
      this.focusCount = 0;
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

    focus() {
      this.focusCount += 1;
      doc.activeElement = this;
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
      if (k === "title") this.title = sv;
    }

    getAttribute(k) {
      if (this.attributes.has(k)) return this.attributes.get(k);
      if (k === "id" && this.id) return this.id;
      if (k === "class" && this.className) return this.className;
      if (k === "type" && this.type) return this.type;
      if (k === "title" && this.title) return this.title;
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
      href: "http://127.0.0.1:8000/#tasks",
      origin: "http://127.0.0.1:8000",
      hash: "#tasks",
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

async function flushMicrotasks(rounds = 10) {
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
    with tempfile.TemporaryDirectory(prefix="fl_gh_frontend_test_") as tmp_dir:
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


def test_partition_d_static_redlines_node_syntax_and_py310_ast() -> None:
    """Enforce zero HTML/eval sinks, LF-only, zero emoji, valid JS syntax, and Py3.10 AST."""
    forbidden_tokens = (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "document.write",
        "eval(",
        "new Function",
    )
    for path in PARTITION_D_JS_FILES:
        raw = path.read_bytes()
        assert b"\r\n" not in raw, f"CRLF detected in {path}"
        text = raw.decode("utf-8")
        for token in forbidden_tokens:
            assert token not in text, f"Forbidden sink {token!r} found in {path}"
        assert all(ord(ch) < 0x1F000 for ch in text), f"Emoji detected in {path}"

    for js_file in sorted(JS_ROOT.rglob("*.js")):
        res = subprocess.run(
            ["node", "--check", str(js_file)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, f"node --check failed on {js_file}: {res.stderr}"

    this_file = Path(__file__).read_text(encoding="utf-8")
    ast.parse(this_file, filename=str(Path(__file__)), feature_version=(3, 10))


def test_issue6_playground_coord_space_selector_and_payload_contract() -> None:
    """Issue #6: Playground target simulation exposes coord_space ('normalized' / 'pixels')."""
    result = _run_node_test(
        """
        const { doc } = createMockEnv();
        const container = doc.createElement("div");
        doc.body.appendChild(container);
        const { mount } = await import(`${WEB_JS_DIR}/pages/playground.js`);

        const runPayloads = [];
        const ctrl = mount(container, {
          apiFetch: async (url, opts) => {
            if (url === "/api/endpoints") {
              return {
                items: [
                  {
                    endpoint_id: "ep1",
                    name: "PixelNode",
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
              return {
                session_id: "sess_coord",
                media_type: "image",
                original_filename: "sample.jpg",
                frame_count: 1,
                size_bytes: 256,
                frames: [
                  {
                    frame_index: 0,
                    file_name: "sample.jpg",
                    width: 640,
                    height: 480,
                    image_url: "/img",
                  },
                ],
              };
            }
            if (url === "/api/playground/run") {
              runPayloads.push(JSON.parse(opts.body));
              return {
                session_id: "sess_coord",
                mode: JSON.parse(opts.body).mode,
                tile_mode: "FULL",
                frames: [],
                results: [],
              };
            }
            return {};
          },
          showToast() {},
        });
        await flushMicrotasks();

        const coordSelect = container.querySelector("#pg-coord-space");
        const optionValues = coordSelect.options.map((o) => o.value);
        const defaultValue = coordSelect.value;

        // Upload a sample frame and provide a target word.
        const fileInp = container.querySelectorAll("input").find((i) => i.type === "file");
        fileInp.files = [{ name: "sample.jpg" }];
        findByText(container, "button", "上传素材").click();
        await flushMicrotasks();

        const customTargets = container
          .querySelectorAll("textarea")
          .find((t) => t.placeholder.includes("测试目标词"));
        customTargets.value = "挖掘机";

        // 1. Default run -> normalized, without overwriting guardrails.
        const runBtn = findByText(container, "button", "开始测试");
        runBtn.click();
        await flushMicrotasks();

        // 2. Switch to pixels -> sends coord_space: "pixels" without guardrails.
        coordSelect.value = "pixels";
        coordSelect.dispatchEvent({ type: "change" });
        runBtn.click();
        await flushMicrotasks();

        // 3. Switch to FREE_PROMPT -> hides target panel and omits coord_space.
        findByText(container, "button", "自由提示词").click();
        const promptArea = container
          .querySelectorAll("textarea")
          .find((t) => t.placeholder.includes("自定义提示词"));
        promptArea.value = "Describe scene";
        runBtn.click();
        await flushMicrotasks();

        ctrl.destroy();
        console.log(JSON.stringify({
          optionValues,
          defaultValue,
          runPayloads,
        }));
        """
    )

    assert result["optionValues"] == ["normalized", "pixels"]
    assert result["defaultValue"] == "normalized"
    payloads = result["runPayloads"]
    assert isinstance(payloads, list) and len(payloads) == 3

    norm_payload, pixel_payload, free_payload = payloads
    assert norm_payload["coord_space"] == "normalized"
    assert "guardrails" not in norm_payload
    assert pixel_payload["coord_space"] == "pixels"
    assert "guardrails" not in pixel_payload
    assert "coord_space" not in free_payload

    # Validate exact wire payloads against the real Pydantic request model.
    parsed_norm = PlaygroundRunRequest.model_validate(norm_payload)
    parsed_pixel = PlaygroundRunRequest.model_validate(pixel_payload)
    parsed_free = PlaygroundRunRequest.model_validate(free_payload)
    assert parsed_norm.coord_space == "normalized"
    assert parsed_norm.guardrails is None
    assert parsed_pixel.coord_space == "pixels"
    assert parsed_pixel.guardrails is None
    assert parsed_free.mode == "FREE_PROMPT"


def test_issue12_review_detail_disables_mark_reviewed_when_not_ready() -> None:
    """Issue #12 UI: mark-reviewed disabled with status/tooltip until review_ready is true."""
    result = _run_node_test(
        """
        const { doc } = createMockEnv();
        const container = doc.createElement("div");
        doc.body.appendChild(container);
        const { mount } = await import(`${WEB_JS_DIR}/pages/workspace_review.js`);

        const markCalls = [];
        const toasts = [];
        let detailMode = "explicit_false";
        let conflictOnMark = false;

        const makeFrame = (fid) => ({
          frame_id: fid,
          file_name: `f${fid}.jpg`,
          width: 640,
          height: 480,
          inference_status: detailMode === "ready" ? "COMPLETE" : "RUNNING",
          result_revision: 2,
          reviewed_revision: null,
          hit_target_count: 1,
          deleted_by_user: false,
          detections: [],
          filtered_detections: [],
        });

        const ctrl = mount(container, {
          apiFetch: async (url, opts) => {
            if (url.includes("/frames?")) {
              return {
                total: 1,
                page: 1,
                total_pages: 1,
                filter_options: { targets: [], videos: [], endpoints: [] },
                frames: [makeFrame(10)],
              };
            }
            if (url.endsWith("/frames/10")) {
              const base = {
                ...makeFrame(10),
                task_id: "t1",
                targets: [],
                batches: [
                  {
                    batch_index: 0,
                    tile_index: 0,
                    result_revision: 2,
                    status: detailMode === "ready" ? "SUCCEEDED" : "PENDING",
                  },
                ],
                source_path: "/v.mp4",
                target_t_ms: 0,
                actual_pts_ms: 0,
              };
              if (detailMode === "explicit_false") {
                base.review_ready = false;
                base.inference_status = "COMPLETE";
                base.batches = [
                  { batch_index: 0, tile_index: 0, result_revision: 2, status: "SUCCEEDED" },
                ];
              } else if (detailMode === "ready") {
                base.review_ready = true;
              }
              return base;
            }
            if (url.endsWith("/frames/10/mark-reviewed")) {
              markCalls.push(JSON.parse(opts.body));
              if (conflictOnMark) {
                const err = new Error("revision conflict");
                err.status = 409;
                err.detail = { current_revision: 3 };
                throw err;
              }
              return { frame_id: 10, reviewed_revision: 2 };
            }
            return {};
          },
          showToast: (msg, type) => toasts.push({ msg, type }),
        });

        ctrl.onActivate("t1");
        await flushMicrotasks();
        findByText(container, "button", "查看大图").click();
        await flushMicrotasks();

        const getMarkBtn = () => container.querySelector(".btn-primary");

        // 1. Explicit review_ready === false disables button and shows tooltip + notice.
        const btn1 = getMarkBtn();
        const disabledExplicitFalse = btn1.disabled;
        const titleExplicitFalse = btn1.title;
        const alertsExplicitFalse = container.querySelector(".alerts").textContent;
        // Programmatic click dispatch must also be blocked without calling API.
        btn1.dispatchEvent({ type: "click" });
        await flushMicrotasks();
        const callsAfterBlockedClick = markCalls.length;

        // 2. Fallback when review_ready omitted but pending batch exists.
        detailMode = "pending_batch_fallback";
        findByText(container, "button", "刷新列表").click();
        await flushMicrotasks();
        const disabledPendingFallback = getMarkBtn().disabled;

        // 3. Ready frame enables confirmation and submits expected_revision.
        detailMode = "ready";
        findByText(container, "button", "刷新列表").click();
        await flushMicrotasks();
        const btnReady = getMarkBtn();
        const enabledWhenReady = !btnReady.disabled;
        const titleWhenReady = btnReady.title;
        btnReady.click();
        await flushMicrotasks();
        const callsAfterReadyClick = markCalls.length;

        // 4. 409 conflict handling remains intact.
        conflictOnMark = true;
        getMarkBtn().click();
        await flushMicrotasks();
        const conflictAlerts = container.querySelector(".alerts").textContent;

        ctrl.destroy();
        console.log(JSON.stringify({
          disabledExplicitFalse,
          titleExplicitFalse,
          alertsExplicitFalse,
          callsAfterBlockedClick,
          disabledPendingFallback,
          enabledWhenReady,
          titleWhenReady,
          callsAfterReadyClick,
          firstMarkPayload: markCalls[0] || null,
          conflictAlerts,
          warningToasts: toasts.filter((t) => t.type === "warning").map((t) => t.msg),
        }));
        """
    )

    expected_msg = "该帧仍有未完成批次，待全部计划批次进入终态后可确认复核"
    assert result["disabledExplicitFalse"] is True
    assert result["titleExplicitFalse"] == expected_msg
    assert expected_msg in str(result["alertsExplicitFalse"])
    assert result["callsAfterBlockedClick"] == 0
    assert result["disabledPendingFallback"] is True
    assert result["enabledWhenReady"] is True
    assert result["titleWhenReady"] == ""
    assert result["callsAfterReadyClick"] == 1
    assert result["firstMarkPayload"] == {"expected_revision": 2}
    assert "revision conflict" in str(result["conflictAlerts"])
    assert any(expected_msg in msg for msg in result["warningToasts"])


def test_issue13_review_undo_only_reverts_actually_transitioned_frame_ids() -> None:
    """Issue #13 UI: Undo stack records backend-returned changed frame_ids and skips no-ops."""
    result = _run_node_test(
        """
        const { doc } = createMockEnv();
        const container = doc.createElement("div");
        doc.body.appendChild(container);
        const { mount } = await import(`${WEB_JS_DIR}/pages/workspace_review.js`);

        const deletedState = new Map([
          [1, true],
          [2, false],
        ]);
        const apiCalls = [];
        const toasts = [];

        const makeFrames = () =>
          [1, 2].map((fid) => ({
            frame_id: fid,
            file_name: `f${fid}.jpg`,
            width: 320,
            height: 240,
            inference_status: "COMPLETE",
            result_revision: 1,
            hit_target_count: 1,
            deleted_by_user: deletedState.get(fid),
            detections: [],
            filtered_detections: [],
          }));

        const ctrl = mount(container, {
          apiFetch: async (url, opts) => {
            if (url.includes("/frames?")) {
              return {
                total: 2,
                page: 1,
                total_pages: 1,
                filter_options: { targets: [], videos: [], endpoints: [] },
                frames: makeFrames(),
              };
            }
            if (url.endsWith("/frames/delete") || url.endsWith("/frames/restore")) {
              const shouldDelete = url.endsWith("/frames/delete");
              const req = JSON.parse(opts.body);
              apiCalls.push({
                action: shouldDelete ? "delete" : "restore",
                frame_ids: req.frame_ids,
              });
              const changed = [];
              for (const fid of req.frame_ids) {
                if (deletedState.get(fid) !== shouldDelete) {
                  deletedState.set(fid, shouldDelete);
                  changed.push(fid);
                }
              }
              return {
                task_id: "t1",
                updated_count: changed.length,
                frame_ids: changed,
                deleted_by_user: shouldDelete,
              };
            }
            return {};
          },
          showToast: (msg, type) => toasts.push({ msg, type }),
        });

        ctrl.onActivate("t1");
        await flushMicrotasks();

        // 1. Select both [1 (already deleted), 2 (active)] and batch delete.
        findByText(container, "button", "全选本页").click();
        findByText(container, "button", "批量删除").click();
        await flushMicrotasks();

        const undoBtn = findByText(container, "button", "撤销上次操作");
        const undoEnabledAfterMixedDelete = !undoBtn.disabled;

        // 2. Click Undo -> must ONLY restore [2], leaving frame 1 deleted.
        undoBtn.click();
        await flushMicrotasks();
        const frame1DeletedAfterUndo = deletedState.get(1);
        const frame2DeletedAfterUndo = deletedState.get(2);
        const undoDisabledAfterPop = undoBtn.disabled;

        // 3. Attempt deleting already-deleted frame [1] alone -> no-op, no undo entry pushed.
        const cb1 = container
          .querySelectorAll("input")
          .find((el) => el.getAttribute("aria-label") === "勾选帧 #1");
        cb1.checked = true;
        cb1.dispatchEvent({ type: "change" });
        findByText(container, "button", "批量删除").click();
        await flushMicrotasks();
        const undoStillDisabledAfterNoop = undoBtn.disabled;

        // 4. Mixed restore on [1 (deleted), 2 (already active)] -> Undo only deletes [1].
        findByText(container, "button", "全选本页").click();
        findByText(container, "button", "批量恢复").click();
        await flushMicrotasks();
        undoBtn.click();
        await flushMicrotasks();

        ctrl.destroy();
        console.log(JSON.stringify({
          apiCalls,
          undoEnabledAfterMixedDelete,
          frame1DeletedAfterUndo,
          frame2DeletedAfterUndo,
          undoDisabledAfterPop,
          undoStillDisabledAfterNoop,
          finalDeleted1: deletedState.get(1),
          finalDeleted2: deletedState.get(2),
          toasts,
        }));
        """
    )

    assert result["undoEnabledAfterMixedDelete"] is True
    assert result["frame1DeletedAfterUndo"] is True
    assert result["frame2DeletedAfterUndo"] is False
    assert result["undoDisabledAfterPop"] is True
    assert result["undoStillDisabledAfterNoop"] is True
    assert result["finalDeleted1"] is True
    assert result["finalDeleted2"] is False
    assert result["apiCalls"] == [
        {"action": "delete", "frame_ids": [1, 2]},
        {"action": "restore", "frame_ids": [2]},
        {"action": "delete", "frame_ids": [1]},
        {"action": "restore", "frame_ids": [1, 2]},
        {"action": "delete", "frame_ids": [1]},
    ]
    assert any(
        t["msg"] == "所选帧状态无变化" and t["type"] == "info"
        for t in result["toasts"]
    )


def test_issue14_workspace_export_preserves_custom_subset_on_refresh_and_resets_on_switch() -> None:
    """Issue #14: Refreshing the same task preserves target subset; switching tasks resets it."""
    result = _run_node_test(
        """
        const { doc } = createMockEnv();
        const container = doc.createElement("div");
        doc.body.appendChild(container);
        const { mount } = await import(`${WEB_JS_DIR}/pages/workspace_export.js`);

        const exportPayloads = [];
        let taskATargets = [
          { target_id: "tA", name: "TargetA", group_name: "G1" },
          { target_id: "tB", name: "TargetB", group_name: "G1" },
          { target_id: "tC", name: "TargetC", group_name: "G1" },
        ];
        const taskBTargets = [
          { target_id: "tX", name: "TargetX", group_name: "G2" },
          { target_id: "tY", name: "TargetY", group_name: "G2" },
        ];

        const ctrl = mount(container, {
          apiFetch: async (url, opts) => {
            if (url === "/api/tasks/task_a") {
              return {
                task_id: "task_a",
                name: "Task A",
                snapshot: { mode: "DETECTION", targets: taskATargets },
                counts: { frames: { RETAINED: 10 } },
              };
            }
            if (url === "/api/tasks/task_b") {
              return {
                task_id: "task_b",
                name: "Task B",
                snapshot: { mode: "DETECTION", targets: taskBTargets },
                counts: { frames: { RETAINED: 5 } },
              };
            }
            if (url.endsWith("/exports") && opts?.method === "POST") {
              const body = JSON.parse(opts.body);
              exportPayloads.push({ url, body });
              return {
                export_id: "exp_1",
                mode: body.mode,
                split_mode: body.split_mode,
                task_mode: "DETECTION",
                frame_count: 3,
                export_dir: "/tmp/exp_1",
              };
            }
            if (url.endsWith("/exports")) {
              return { items: [] };
            }
            return {};
          },
          showToast() {},
        });

        await ctrl.onActivate("task_a");

        const subsetCb = container
          .querySelectorAll("input")
          .find(
            (i) =>
              i.type === "checkbox" &&
              i.parentNode?.textContent?.includes("自定义导出目标子集")
          );
        subsetCb.checked = true;
        subsetCb.dispatchEvent({ type: "change" });

        // Uncheck TargetB and TargetC, leaving only TargetA selected.
        const getSubsetCheckboxes = () =>
          container
            .querySelector(".fl-append-drawer")
            .querySelectorAll("input")
            .filter((i) => i.type === "checkbox");

        for (const cb of getSubsetCheckboxes()) {
          if (
            cb.parentNode.textContent.includes("TargetB") ||
            cb.parentNode.textContent.includes("TargetC")
          ) {
            cb.checked = false;
            cb.dispatchEvent({ type: "change" });
          }
        }

        // Click "刷新导出历史" and also call ctrl.refresh() and ctrl.onActivate("task_a").
        findByText(container, "button", "刷新导出历史").click();
        await flushMicrotasks();
        await ctrl.refresh("task_a");
        await ctrl.onActivate("task_a");

        const subsetCheckedAfterRefresh = subsetCb.checked;
        const subsetDrawerHiddenAfterRefresh = container.querySelector(".fl-append-drawer").hidden;
        const checkedAfterRefresh = getSubsetCheckboxes()
          .filter((cb) => cb.checked)
          .map((cb) => cb.parentNode.textContent);

        // Export after refresh must send ONLY ["tA"].
        findByText(container, "button", "开始联合快照导出").click();
        await flushMicrotasks();

        // Append target tD to Task A and refresh -> still only ["tA"] selected.
        taskATargets = [
          ...taskATargets,
          { target_id: "tD", name: "TargetD", group_name: "G1" },
        ];
        await ctrl.refresh("task_a");
        const checkedAfterAppend = getSubsetCheckboxes()
          .filter((cb) => cb.checked)
          .map((cb) => cb.parentNode.textContent);

        // Switch to Task B -> resets subset checkbox and selects all Task B targets.
        await ctrl.onActivate("task_b");
        const subsetCheckedOnTaskB = subsetCb.checked;
        const subsetDrawerHiddenOnTaskB = container.querySelector(".fl-append-drawer").hidden;
        const checkedOnTaskB = getSubsetCheckboxes()
          .filter((cb) => cb.checked)
          .map((cb) => cb.parentNode.textContent);

        // Clear to null task -> resets cleanly.
        await ctrl.onActivate(null);
        const subsetCheckedOnNull = subsetCb.checked;

        ctrl.destroy();
        console.log(JSON.stringify({
          subsetCheckedAfterRefresh,
          subsetDrawerHiddenAfterRefresh,
          checkedAfterRefresh,
          checkedAfterAppend,
          exportPayloads,
          subsetCheckedOnTaskB,
          subsetDrawerHiddenOnTaskB,
          checkedOnTaskB,
          subsetCheckedOnNull,
        }));
        """
    )

    assert result["subsetCheckedAfterRefresh"] is True
    assert result["subsetDrawerHiddenAfterRefresh"] is False
    assert result["checkedAfterRefresh"] == ["TargetA（G1）"]
    assert result["checkedAfterAppend"] == ["TargetA（G1）"]
    assert len(result["exportPayloads"]) == 1
    assert result["exportPayloads"][0]["body"]["target_ids"] == ["tA"]
    assert result["subsetCheckedOnTaskB"] is False
    assert result["subsetDrawerHiddenOnTaskB"] is True
    assert result["checkedOnTaskB"] == ["TargetX（G2）", "TargetY（G2）"]
    assert result["subsetCheckedOnNull"] is False


def test_issue16_tasks_in_flight_submit_and_sample_test_race_guards() -> None:
    """Issue #16: Form edits during submit never re-enable creation; stale sample tests dropped."""
    result = _run_node_test(
        """
        const { doc } = createMockEnv();
        const container = doc.createElement("div");
        doc.body.appendChild(container);
        const { mount } = await import(`${WEB_JS_DIR}/pages/tasks.js`);

        const createDef = deferred();
        const sampleDef1 = deferred();
        const sampleDef2 = deferred();
        let createCallCount = 0;
        let sampleCallCount = 0;

        const endpoints = [
          {
            endpoint_id: "ep1",
            name: "EP1",
            mode: "DETECTION",
            model: "m1",
            parser_profile: "json_bbox",
            max_concurrency: 2,
            max_image_edge: 0,
            config_version: 1,
            enabled: true,
            archived: false,
          },
          {
            endpoint_id: "ep2",
            name: "EP2",
            mode: "DETECTION",
            model: "m1",
            parser_profile: "json_bbox",
            max_concurrency: 2,
            max_image_edge: 0,
            config_version: 1,
            enabled: true,
            archived: false,
          },
        ];

        const ctrl = mount(container, {
          apiFetch: async (url, opts) => {
            if (url === "/api/settings") {
              return {
                allowed_video_roots: ["/videos"],
                inference_defaults: {},
                blank_filter: {},
                dedup: {},
              };
            }
            if (url.startsWith("/api/targets")) {
              return {
                items: [
                  { target_id: "t1", name: "Car", group_name: "G1", archived: false },
                  { target_id: "t2", name: "Truck", group_name: "G1", archived: false },
                ],
              };
            }
            if (url.startsWith("/api/endpoints")) return { items: endpoints };
            if (url === "/api/tasks" && opts?.method === "POST") {
              createCallCount += 1;
              return createDef.promise;
            }
            if (url === "/api/tasks") return { items: [] };
            if (url === "/api/tasks/sample-test") {
              sampleCallCount += 1;
              return sampleCallCount === 1 ? sampleDef1.promise : sampleDef2.promise;
            }
            if (url === "/api/tasks/estimate") {
              return {
                probed_video_count: 1,
                video_count: 1,
                estimated_raw_frames: 5,
                views_per_frame: 1,
                batches_per_view: 1,
                estimated_requests: 5,
                target_count: 2,
                group_count: 1,
                requests_per_frame: 1,
              };
            }
            if (url.startsWith("/api/fs/browse")) {
              return {
                roots: [{ path: "/videos", video_count: 1, total_video_count: 1 }],
                entries: [
                  { name: "clip.mp4", path: "/videos/clip.mp4", is_dir: false, size_bytes: 1024 },
                ],
              };
            }
            return {};
          },
          showToast() {},
          confirmDialog: async () => true,
        });
        await flushMicrotasks();

        // Select a video from dirPicker, select all targets, and select EP1.
        const pickerCbs = container
          .querySelector(".fl-dir-picker")
          .querySelectorAll("input")
          .filter((i) => i.type === "checkbox");
        pickerCbs[0].checked = true;
        pickerCbs[0].dispatchEvent({ type: "change" });

        findByText(container, "button", "全选未归档目标").click();
        const epCbs = container
          .querySelector(".fl-ep-select-grid")
          .querySelectorAll("input")
          .filter((i) => i.type === "checkbox");
        epCbs[0].checked = true;
        epCbs[0].dispatchEvent({ type: "change" });
        await flushMicrotasks();

        const createOnlyBtn = findByText(container, "button", "仅创建任务");
        const createAndStartBtn = findByText(container, "button", "创建并立即启动");
        const sampleTestBtn = findByText(container, "button", "小样试测");

        // 1. Start task creation; while in-flight, edit targets & endpoints & trigger refresh.
        createOnlyBtn.click();
        const disabledImmediately = createOnlyBtn.disabled && createAndStartBtn.disabled;

        epCbs[1].checked = true;
        epCbs[1].dispatchEvent({ type: "change" });
        findByText(container, "button", "全选未归档目标").click();
        await ctrl.refresh();
        const stayedDisabledAfterFormChange =
          createOnlyBtn.disabled && createAndStartBtn.disabled && sampleTestBtn.disabled;

        // Even forced click dispatch while submittingTask=true must not double-submit.
        createOnlyBtn.dispatchEvent({ type: "click" });
        createAndStartBtn.dispatchEvent({ type: "click" });
        const callsWhileInFlight = createCallCount;

        createDef.resolve({ task_id: "task_1", name: "Task 1", warnings: [] });
        await flushMicrotasks();
        const reEnabledAfterCreate = !createOnlyBtn.disabled && !createAndStartBtn.disabled;

        // 2. Sample test: form edits keep button disabled; slow #1 cannot overwrite #2.
        sampleTestBtn.click();
        epCbs[1].checked = false;
        epCbs[1].dispatchEvent({ type: "change" });
        const sampleStayedDisabledOnEdit = sampleTestBtn.disabled;

        // Trigger a second concurrent sample test via event dispatch to test monotonic seq guard.
        sampleTestBtn.dispatchEvent({ type: "click" });
        sampleDef2.resolve({
          extracted_count: 7,
          retained_count: 7,
          skipped_blank_count: 0,
          mode: "DETECTION",
          tile_mode: "FULL",
          batches_per_view: 1,
          frames: [],
        });
        await flushMicrotasks();

        // Now resolve stale slower request #1 -> must be ignored!
        sampleDef1.resolve({
          extracted_count: 2,
          retained_count: 1,
          skipped_blank_count: 1,
          mode: "DETECTION",
          tile_mode: "GRID_3X3",
          batches_per_view: 9,
          frames: [],
        });
        await flushMicrotasks();

        const sampleSummary = container
          .querySelectorAll("p")
          .find((p) => p.textContent.includes("已抽样"))?.textContent || "";
        const sampleReEnabledAfterLatest = !sampleTestBtn.disabled;

        ctrl.destroy();
        console.log(JSON.stringify({
          disabledImmediately,
          stayedDisabledAfterFormChange,
          callsWhileInFlight,
          createCallCount,
          reEnabledAfterCreate,
          sampleStayedDisabledOnEdit,
          sampleCallCount,
          sampleSummary,
          sampleReEnabledAfterLatest,
        }));
        """
    )

    assert result["disabledImmediately"] is True
    assert result["stayedDisabledAfterFormChange"] is True
    assert result["callsWhileInFlight"] == 1
    assert result["createCallCount"] == 1
    assert result["reEnabledAfterCreate"] is True
    assert result["sampleStayedDisabledOnEdit"] is True
    assert result["sampleCallCount"] == 2
    assert "已抽样 7 帧" in str(result["sampleSummary"])
    assert "GRID_3X3" not in str(result["sampleSummary"])
    assert result["sampleReEnabledAfterLatest"] is True


def test_issue17_settings_rejects_blank_numeric_inputs_while_allowing_explicit_zero() -> None:
    """Issue #17: Blank numeric fields fail validation + focus; explicit '0' remains allowed."""
    result = _run_node_test(
        """
        const { doc } = createMockEnv();
        const container = doc.createElement("div");
        doc.body.appendChild(container);
        const { mount } = await import(`${WEB_JS_DIR}/pages/settings.js`);

        const putPayloads = [];
        const toasts = [];
        const initialSettings = {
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

        const ctrl = mount(container, {
          apiFetch: async (url, opts) => {
            if (url === "/api/system/status") {
              return {
                pid: 1,
                status: "running",
                host: "127.0.0.1",
                port: 8000,
                disk_free_gb: 50,
                data_dir: "/tmp",
              };
            }
            if (url === "/api/settings" && opts?.method === "PUT") {
              const body = JSON.parse(opts.body);
              putPayloads.push(body);
              return { ...initialSettings, ...body };
            }
            if (url === "/api/settings") return initialSettings;
            if (url.startsWith("/api/endpoints")) return { items: [] };
            if (url.startsWith("/api/fs/browse")) return { roots: [], entries: [] };
            return {};
          },
          showToast: (msg, type) => toasts.push({ msg, type }),
          confirmDialog: async () => false,
        });
        await flushMicrotasks();

        const paramsForm = container.querySelector("form");
        const minDisk = container.querySelector("#fl-min-disk");
        const fullTile = container.querySelector("#fl-inf-tilecov");
        const interval = container.querySelector("#fl-interval");
        const dedupHamming = container.querySelector("#fl-dedup-hamming");
        const allNumbersRequired = container
          .querySelectorAll("input")
          .filter((i) => i.type === "number")
          .every((i) => i.required === true);

        // 1. Blank minDiskInput -> blocked, inline error naming field, aria-invalid, focused.
        minDisk.value = "   ";
        paramsForm.dispatchEvent({ type: "submit" });
        await flushMicrotasks();
        const focusedMinDisk = doc.activeElement === minDisk && minDisk.focusCount >= 1;
        const putCountAfterBlankDisk = putPayloads.length;
        const diskErrId = minDisk.getAttribute("aria-describedby");
        const diskInlineErr = {
          invalid: minDisk.getAttribute("aria-invalid"),
          msg: diskErrId
            ? diskErrId
                .split(/\\s+/)
                .filter(Boolean)
                .map((id) => container.querySelector(`#${id}`)?.textContent || "")
                .join(" ")
            : "",
        };

        // 2. Restore minDisk, blank fullTileCovInput -> blocked, inline error naming field.
        minDisk.value = "10";
        fullTile.value = "";
        paramsForm.dispatchEvent({ type: "submit" });
        await flushMicrotasks();
        const focusedFullTile = doc.activeElement === fullTile && fullTile.focusCount >= 1;
        const putCountAfterBlankTile = putPayloads.length;
        const tileErrId = fullTile.getAttribute("aria-describedby");
        const tileInlineErr = {
          invalid: fullTile.getAttribute("aria-invalid"),
          msg: tileErrId
            ? tileErrId
                .split(/\\s+/)
                .filter(Boolean)
                .map((id) => container.querySelector(`#${id}`)?.textContent || "")
                .join(" ")
            : "",
        };

        // 3. Restore fullTile, blank interval -> blocked.
        fullTile.value = "0.95";
        interval.value = "";
        paramsForm.dispatchEvent({ type: "submit" });
        await flushMicrotasks();
        const putCountAfterBlankInterval = putPayloads.length;

        // 4. Explicit "0" on minDisk, fullTile, and dedupHamming -> allowed and persisted as 0.
        interval.value = "2";
        minDisk.value = "0";
        fullTile.value = "0";
        dedupHamming.value = "0";
        paramsForm.dispatchEvent({ type: "submit" });
        await flushMicrotasks();

        ctrl.destroy();
        console.log(JSON.stringify({
          allNumbersRequired,
          focusedMinDisk,
          putCountAfterBlankDisk,
          diskInlineErr,
          focusedFullTile,
          putCountAfterBlankTile,
          tileInlineErr,
          putCountAfterBlankInterval,
          putPayloads,
        }));
        """
    )

    assert result["allNumbersRequired"] is True
    assert result["focusedMinDisk"] is True
    assert result["putCountAfterBlankDisk"] == 0
    assert result["diskInlineErr"]["invalid"] == "true"
    assert "磁盘告警阈值" in result["diskInlineErr"]["msg"]
    assert result["focusedFullTile"] is True
    assert result["putCountAfterBlankTile"] == 0
    assert result["tileInlineErr"]["invalid"] == "true"
    assert "满切片伪框阈值" in result["tileInlineErr"]["msg"]
    assert result["putCountAfterBlankInterval"] == 0
    assert len(result["putPayloads"]) == 1
    saved = result["putPayloads"][0]
    assert saved["min_free_disk_gb"] == 0
    assert saved["inference_defaults"]["full_tile_coverage"] == 0
    assert saved["dedup"]["max_hamming"] == 0
    assert saved["dedup"]["preset"] == "custom"


def test_issue24_review_pagination_failure_does_not_skip_pages_in_grid_or_detail() -> None:
    """Issue #24: Failed page fetch keeps displayed page so retry loads exact adjacent page."""
    result = _run_node_test(
        r"""
        const { doc, win } = createMockEnv();
        const container = doc.createElement("div");
        doc.body.appendChild(container);
        const { mount } = await import(`${WEB_JS_DIR}/pages/workspace_review.js`);

        const requestedPages = [];
        let failNextPage2 = true;
        let failPrevPage1 = false;
        let failDetailPage2 = false;

        const makePageData = (p) => ({
          total: 6,
          page: p,
          page_size: 2,
          total_pages: 3,
          filter_options: { targets: [], videos: [], endpoints: [] },
          frames: [
            {
              frame_id: p * 10 + 1,
              file_name: `p${p}_1.jpg`,
              width: 320,
              height: 240,
              inference_status: "COMPLETE",
              result_revision: 1,
              hit_target_count: 1,
              deleted_by_user: false,
              detections: [],
              filtered_detections: [],
            },
            {
              frame_id: p * 10 + 2,
              file_name: `p${p}_2.jpg`,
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
              const m = url.match(/page=(\d+)/);
              const p = Number(m[1]);
              requestedPages.push(p);
              if (p === 2 && failNextPage2) {
                failNextPage2 = false;
                throw new Error("transient page 2 failure");
              }
              if (p === 2 && failDetailPage2) {
                failDetailPage2 = false;
                throw new Error("transient detail page 2 failure");
              }
              if (p === 1 && failPrevPage1) {
                failPrevPage1 = false;
                throw new Error("transient page 1 failure");
              }
              return makePageData(p);
            }
            const dm = url.match(/\/frames\/(\d+)$/);
            if (dm) {
              const fid = Number(dm[1]);
              return {
                frame_id: fid,
                task_id: "t1",
                file_name: `f${fid}.jpg`,
                width: 320,
                height: 240,
                inference_status: "COMPLETE",
                review_ready: true,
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
            return {};
          },
          showToast() {},
        });

        ctrl.onActivate("t1");
        await flushMicrotasks();

        const nextBtn = findByText(container, "button", "下一页");
        const prevBtn = findByText(container, "button", "上一页");
        const getPagerText = () =>
          container
            .querySelector(".fl-review-pager")
            .querySelector("span").textContent;

        // 1. Grid: click Next (page 2 fails) -> stays on page 1.
        nextBtn.click();
        await flushMicrotasks();
        const pagerAfterFail = getPagerText();

        // Retry Next -> requests page 2 (NOT page 3!) and succeeds.
        nextBtn.click();
        await flushMicrotasks();
        const pagerAfterRetry = getPagerText();

        // 2. Grid: click Prev (page 1 fails) -> stays on page 2, retry requests page 1.
        failPrevPage1 = true;
        prevBtn.click();
        await flushMicrotasks();
        const pagerAfterPrevFail = getPagerText();
        prevBtn.click();
        await flushMicrotasks();
        const pagerAfterPrevRetry = getPagerText();

        // 3. Detail view cross-page ArrowRight from last frame of page 1 (frame 12).
        const secondCardInspect = container
          .querySelectorAll(".fl-review-card-actions")[1]
          .querySelector("button");
        secondCardInspect.click();
        await flushMicrotasks();

        failDetailPage2 = true;
        win.dispatchEvent({ type: "keydown", key: "ArrowRight", target: doc.body });
        await flushMicrotasks();
        const detailTitleAfterFail = container.querySelector(".fl-review-detail-shell h3")
          ? container.querySelector(".fl-review-detail-shell h3").textContent
          : container.querySelector(".fl-review-detail-shell").querySelector("h3").textContent;

        // Press ArrowRight again -> must retry page 2 and land on frame 21 (NOT page 3!).
        win.dispatchEvent({ type: "keydown", key: "ArrowRight", target: doc.body });
        await flushMicrotasks();
        const detailTitleAfterRetry = container
          .querySelector(".fl-review-detail-shell")
          .querySelector("h3").textContent;

        ctrl.destroy();
        console.log(JSON.stringify({
          requestedPages,
          pagerAfterFail,
          pagerAfterRetry,
          pagerAfterPrevFail,
          pagerAfterPrevRetry,
          detailTitleAfterFail,
          detailTitleAfterRetry,
        }));
        """
    )

    assert result["requestedPages"] == [1, 2, 2, 1, 1, 2, 2]
    assert "第 1 / 3 页" in str(result["pagerAfterFail"])
    assert "第 2 / 3 页" in str(result["pagerAfterRetry"])
    assert "第 2 / 3 页" in str(result["pagerAfterPrevFail"])
    assert "第 1 / 3 页" in str(result["pagerAfterPrevRetry"])
    assert "#12" in str(result["detailTitleAfterFail"])
    assert "#21" in str(result["detailTitleAfterRetry"])


def test_issue26_settings_preset_derivation_and_custom_option_sync() -> None:
    """Issue #26 UI: Tweaking thresholds switches preset select to 'custom' and syncs on save."""
    result = _run_node_test(
        """
        const { doc } = createMockEnv();
        const container = doc.createElement("div");
        doc.body.appendChild(container);
        const { mount } = await import(`${WEB_JS_DIR}/pages/settings.js`);

        const putPayloads = [];
        let serverSettings = {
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

        const ctrl = mount(container, {
          apiFetch: async (url, opts) => {
            if (url === "/api/system/status") {
              return {
                pid: 1,
                status: "running",
                host: "127.0.0.1",
                port: 8000,
                disk_free_gb: 50,
                data_dir: "/tmp",
              };
            }
            if (url === "/api/settings" && opts?.method === "PUT") {
              const body = JSON.parse(opts.body);
              putPayloads.push(body);
              serverSettings = { ...serverSettings, ...body };
              return serverSettings;
            }
            if (url === "/api/settings") return serverSettings;
            if (url.startsWith("/api/endpoints")) return { items: [] };
            if (url.startsWith("/api/fs/browse")) return { roots: [], entries: [] };
            return {};
          },
          showToast() {},
          confirmDialog: async () => false,
        });
        await flushMicrotasks();

        const blankPreset = container.querySelector("#fl-blank-preset");
        const solidStd = container.querySelector("#fl-solid-std");
        const dedupPreset = container.querySelector("#fl-dedup-preset");
        const dedupHamming = container.querySelector("#fl-dedup-hamming");
        const paramsForm = container.querySelector("form");

        const blankOptions = blankPreset.options.map((o) => o.value);
        const dedupOptions = dedupPreset.options.map((o) => o.value);

        // 1. Choose named presets -> threshold inputs populate immediately.
        blankPreset.value = "strict";
        blankPreset.dispatchEvent({ type: "change" });
        const solidStdStrict = solidStd.value;

        dedupPreset.value = "loose";
        dedupPreset.dispatchEvent({ type: "change" });
        const hammingLoose = dedupHamming.value;

        // 2. Tweak single threshold -> both selects switch to "custom" immediately.
        solidStd.value = "10.5";
        solidStd.dispatchEvent({ type: "input" });
        const blankAfterTweak = blankPreset.value;

        dedupHamming.value = "7";
        dedupHamming.dispatchEvent({ type: "input" });
        const dedupAfterTweak = dedupPreset.value;

        // 3. Submit -> payload carries preset: "custom" for both; refresh preserves "custom".
        paramsForm.dispatchEvent({ type: "submit" });
        await flushMicrotasks();

        ctrl.refresh();
        await flushMicrotasks();
        const blankAfterRefresh = blankPreset.value;
        const dedupAfterRefresh = dedupPreset.value;

        // 4. Restore threshold back to strict/standard exact match -> select snaps back.
        solidStd.value = "9";
        solidStd.dispatchEvent({ type: "input" });
        dedupHamming.value = "10";
        dedupHamming.dispatchEvent({ type: "input" });
        const blankRestoredStrict = blankPreset.value;
        const dedupRestoredStrict = dedupPreset.value;

        ctrl.destroy();
        console.log(JSON.stringify({
          blankOptions,
          dedupOptions,
          solidStdStrict,
          hammingLoose,
          blankAfterTweak,
          dedupAfterTweak,
          sentBlankPreset: putPayloads[0]?.blank_filter?.preset,
          sentDedupPreset: putPayloads[0]?.dedup?.preset,
          blankAfterRefresh,
          dedupAfterRefresh,
          blankRestoredStrict,
          dedupRestoredStrict,
        }));
        """
    )

    assert "custom" in result["blankOptions"]
    assert "custom" in result["dedupOptions"]
    assert result["solidStdStrict"] == "9"
    assert result["hammingLoose"] == "4"
    assert result["blankAfterTweak"] == "custom"
    assert result["dedupAfterTweak"] == "custom"
    assert result["sentBlankPreset"] == "custom"
    assert result["sentDedupPreset"] == "custom"
    assert result["blankAfterRefresh"] == "custom"
    assert result["dedupAfterRefresh"] == "custom"
    assert result["blankRestoredStrict"] == "strict"
    assert result["dedupRestoredStrict"] == "strict"


def test_issue27_tasks_clearing_selection_invalidates_slow_estimate_success_and_error() -> None:
    """Issue #27: Slow estimate success/error after clearing selection never restores stale UI."""
    result = _run_node_test(
        """
        const { doc, timers } = createMockEnv();
        const container = doc.createElement("div");
        doc.body.appendChild(container);
        const { mount } = await import(`${WEB_JS_DIR}/pages/tasks.js`);

        const estDefs = [];
        const ctrl = mount(container, {
          apiFetch: async (url) => {
            if (url === "/api/settings") {
              return {
                allowed_video_roots: ["/videos"],
                inference_defaults: {},
                blank_filter: {},
                dedup: {},
              };
            }
            if (url.startsWith("/api/targets")) {
              return {
                items: [{ target_id: "t1", name: "Car", group_name: "G1", archived: false }],
              };
            }
            if (url.startsWith("/api/endpoints")) return { items: [] };
            if (url === "/api/tasks") return { items: [] };
            if (url === "/api/tasks/estimate") {
              const d = deferred();
              estDefs.push(d);
              return d.promise;
            }
            if (url.startsWith("/api/fs/browse")) {
              return {
                roots: [{ path: "/videos", video_count: 1, total_video_count: 1 }],
                entries: [
                  { name: "clip.mp4", path: "/videos/clip.mp4", is_dir: false, size_bytes: 1024 },
                ],
              };
            }
            return {};
          },
          showToast() {},
          confirmDialog: async () => true,
        });
        await flushMicrotasks();

        const pickerCb = container
          .querySelector(".fl-dir-picker")
          .querySelectorAll("input")
          .find((i) => i.type === "checkbox");
        pickerCb.checked = true;
        pickerCb.dispatchEvent({ type: "change" });
        findByText(container, "button", "全选未归档目标").click();

        // Trigger estimate #1 immediately via button.
        const estBtn = findByText(container, "button", "立即估算");
        estBtn.click();
        await flushMicrotasks();

        // Clear targets while estimate #1 is still in flight.
        findByText(container, "button", "清空所选").click();
        await flushMicrotasks();

        // Resolve stale estimate #1 -> MUST NOT overwrite cleared "—" values.
        estDefs[0].resolve({
          probed_video_count: 1,
          video_count: 1,
          estimated_raw_frames: 500,
          views_per_frame: 4,
          batches_per_view: 3,
          estimated_requests: 6000,
          target_count: 1,
          group_count: 1,
          requests_per_frame: 12,
        });
        await flushMicrotasks();

        const getStatValues = () =>
          container
            .querySelector(".fl-estimate-strip")
            .querySelectorAll(".fl-stat-value")
            .map((el) => el.textContent);

        const statsAfterStaleResolve = getStatValues();
        const hintAfterStaleResolve = container
          .querySelectorAll("p")
          .find((p) => p.textContent.includes("目标对象") || p.textContent.includes("估算"))
          .textContent;

        // Re-select targets, trigger estimate #2, then clear videos and reject estimate #2.
        findByText(container, "button", "全选未归档目标").click();
        estBtn.click();
        await flushMicrotasks();

        pickerCb.checked = false;
        pickerCb.dispatchEvent({ type: "change" });
        await flushMicrotasks();

        estDefs[1].reject(new Error("stale probe timeout"));
        await flushMicrotasks();

        const statsAfterStaleReject = getStatValues();
        const hasStaleErrorHint = container
          .querySelectorAll("p")
          .some((p) => p.textContent.includes("stale probe timeout"));
        const pendingTimersAfterClear = timers.size;

        ctrl.destroy();
        console.log(JSON.stringify({
          estimateCalls: estDefs.length,
          statsAfterStaleResolve,
          hintAfterStaleResolve,
          statsAfterStaleReject,
          hasStaleErrorHint,
          pendingTimersAfterClear,
        }));
        """
    )

    assert result["estimateCalls"] == 2
    assert result["statsAfterStaleResolve"] == ["—", "—", "—", "—"]
    assert "请先勾选服务器视频和至少 1 个目标对象" in str(result["hintAfterStaleResolve"])
    assert result["statsAfterStaleReject"] == ["—", "—", "—", "—"]
    assert result["hasStaleErrorHint"] is False
    assert result["pendingTimersAfterClear"] == 0


def test_issue31_tasks_delete_shows_warning_toast_when_physical_cleanup_fails() -> None:
    """Issue #31 UI: DELETE returning cleanup_status='FAILED' emits warning toast with path."""
    result = _run_node_test(
        """
        const { doc } = createMockEnv();
        const container = doc.createElement("div");
        doc.body.appendChild(container);
        const { mount } = await import(`${WEB_JS_DIR}/pages/tasks.js`);

        const toasts = [];
        let tasks = [
          {
            task_id: "t_fail",
            name: "CleanupFailTask",
            status: "COMPLETED",
            snapshot: { mode: "DETECTION", tile_mode: "FULL", targets: [] },
            counts: { frames: {}, batches: {} },
            estimated_requests: 1,
            created_at: "2026-12-11T00:00:00Z",
          },
          {
            task_id: "t_ok",
            name: "CleanupOkTask",
            status: "COMPLETED",
            snapshot: { mode: "DETECTION", tile_mode: "FULL", targets: [] },
            counts: { frames: {}, batches: {} },
            estimated_requests: 1,
            created_at: "2026-12-11T00:00:00Z",
          },
        ];

        const ctrl = mount(container, {
          apiFetch: async (url, opts) => {
            if (url === "/api/settings") {
              return {
                allowed_video_roots: [],
                inference_defaults: {},
                blank_filter: {},
                dedup: {},
              };
            }
            if (url.startsWith("/api/targets")) return { items: [] };
            if (url.startsWith("/api/endpoints")) return { items: [] };
            if (url === "/api/tasks" && (!opts || opts.method === "GET")) {
              return { items: tasks };
            }
            if (url === "/api/tasks/t_fail" && opts?.method === "DELETE") {
              tasks = tasks.filter((t) => t.task_id !== "t_fail");
              return {
                task_id: "t_fail",
                deleted: true,
                cleanup_status: "FAILED",
                remaining_path: "/data/frames/t_fail",
                error: "Permission denied",
              };
            }
            if (url === "/api/tasks/t_ok" && opts?.method === "DELETE") {
              tasks = tasks.filter((t) => t.task_id !== "t_ok");
              return null;
            }
            if (url.startsWith("/api/fs/browse")) return { roots: [], entries: [] };
            return {};
          },
          showToast: (msg, type, opts) => toasts.push({ msg, type, opts: opts || null }),
          confirmDialog: async () => true,
        });
        await flushMicrotasks();

        // 1. Delete task whose physical cleanup fails.
        const firstDelBtn = container.querySelector("tbody").querySelectorAll(".danger")[0];
        firstDelBtn.click();
        await flushMicrotasks();

        // 2. Delete task whose physical cleanup succeeds (204 -> null).
        const secondDelBtn = container.querySelector("tbody").querySelectorAll(".danger")[0];
        secondDelBtn.click();
        await flushMicrotasks();

        ctrl.destroy();
        console.log(JSON.stringify({ toasts }));
        """
    )

    toasts = result["toasts"]
    assert isinstance(toasts, list) and len(toasts) == 2
    warn_toast, ok_toast = toasts
    assert warn_toast["type"] == "warning"
    assert "CleanupFailTask" in warn_toast["msg"]
    assert "清理失败" in warn_toast["msg"]
    assert "/data/frames/t_fail" in warn_toast["msg"]
    assert "Permission denied" in warn_toast["msg"]
    assert ok_toast["type"] == "success"
    assert "CleanupOkTask" in ok_toast["msg"]


def test_e2e_round1_fixes_toast_cap_api_validation_detail_and_ui_polish() -> None:
    """Regression coverage for Round 1 E2E visual/UX findings (BUG-01..BUG-06)."""
    toast_src = (WEB_ROOT / "js" / "components" / "toast.js").read_text(encoding="utf-8")
    api_src = (WEB_ROOT / "js" / "api.js").read_text(encoding="utf-8")
    pg_src = (WEB_ROOT / "js" / "pages" / "playground.js").read_text(encoding="utf-8")
    tasks_src = (WEB_ROOT / "js" / "pages" / "tasks.js").read_text(encoding="utf-8")
    ws_src = (WEB_ROOT / "js" / "pages" / "workspace.js").read_text(encoding="utf-8")
    css_src = (WEB_ROOT / "styles" / "app.css").read_text(encoding="utf-8")

    # BUG-03, BUG-06 & BUG-07 CSS/table polish
    assert ".pg-table-scroll .data-table td.pg-col-nowrap" in pg_src
    assert ".pg-table-scroll .data-table td.pg-col-wrap" in pg_src
    assert "td:nth-child(4)" not in pg_src
    assert "minmax(14.5rem, 1fr)" in css_src
    assert ".fl-review-batch-table" in css_src
    assert ".fl-history-table" in css_src
    assert ".fl-sample-judgment-table" in css_src
    assert ".data-table button" in css_src

    # BUG-04 sample test prefers first RETAINED frame
    assert 'f.preprocess_status === "RETAINED"' in tasks_src

    # BUG-05 workspace renders resume banners for shutdown/IO/write pause reasons
    for reason in ("SERVER_SHUTDOWN", "SOURCE_IO_ERROR", "BATCH_WRITE_ERROR"):
        assert reason in ws_src

    # BUG-01 & BUG-02 runtime Node verification for toast cap and 422 detail extraction
    val_msg = "Value error, 目标名称不可使用系统导出保留列名: file_name"
    result = _run_node_test(
        f"""
        createMockEnv();
        const {{ showToast }} = await import(`${{WEB_JS_DIR}}/components/toast.js`);
        const {{ apiFetch }} = await import(`${{WEB_JS_DIR}}/api.js`);

        // BUG-01: firing 6 toasts keeps at most 3 visible in DOM (oldest evicted)
        for (let i = 1; i <= 6; i++) {{
          showToast(`msg-${{i}}`, "success", {{ durationMs: 0 }});
        }}
        const region = document.getElementById("fl-toast-region");
        const visibleTexts = region.children.map((node) => node.textContent);

        // BUG-02: apiFetch surfaces specific 422 VALIDATION_ERROR msg
        globalThis.fetch = async () => ({{
          ok: false,
          status: 422,
          json: async () => ({{
            error_code: "VALIDATION_ERROR",
            message: "请求参数校验失败",
            detail: [{{ loc: ["body", "name"], msg: {json.dumps(val_msg)} }}],
          }}),
        }});
        let errMessage = "";
        try {{
          await apiFetch("/api/targets", {{ method: "POST", body: "{{}}" }});
        }} catch (err) {{
          errMessage = err.message;
        }}
        console.log(JSON.stringify({{ count: visibleTexts.length, visibleTexts, errMessage }}));
        """
    )

    assert toast_src and api_src
    assert result["count"] == 3
    assert all(f"msg-{i}" in result["visibleTexts"][idx] for idx, i in enumerate((4, 5, 6)))
    assert "目标名称不可使用系统导出保留列名: file_name" in result["errMessage"]
    assert not result["errMessage"].startswith("Value error,")


def test_live_wevisone_webui_fixes_toast_settings_playground_workspace() -> None:
    """Regression coverage for UI/UX fixes found during live WeVisOne-VL-4B browser QA."""
    toast_src = (WEB_ROOT / "js" / "components" / "toast.js").read_text(encoding="utf-8")
    settings_src = (WEB_ROOT / "js" / "pages" / "settings.js").read_text(encoding="utf-8")
    pg_src = (WEB_ROOT / "js" / "pages" / "playground.js").read_text(encoding="utf-8")
    ws_src = (WEB_ROOT / "js" / "pages" / "workspace.js").read_text(encoding="utf-8")

    # 1. Toast sits top-center so top-right status & card action buttons are never occluded
    assert "left: 50%;" in toast_src
    assert "transform: translateX(-50%);" in toast_src

    # 2. Settings whitelist remove button & table headers do not wrap vertically
    assert ".fl-root-item > button { white-space: nowrap; flex-shrink: 0; }" in settings_src
    assert ".fl-table-wrap .data-table th { white-space: nowrap; }" in settings_src
    assert "function computeParamsDirty()" in settings_src

    # 3. Workspace monitor video table short column headers do not wrap mid-word
    assert 'th.style.whiteSpace = "nowrap"' in ws_src

    # 4. Playground error sanitizer preserves JPG/PNG/WebP while stripping local FS paths
    result = _run_node_test(
        """
        const fs = await import("node:fs");
        const src = fs.readFileSync(`${WEB_JS_DIR}/pages/playground.js`, "utf8");
        const match = src.match(/function sanitizeUploadErrorMessage\\([\\s\\S]*?\\n\\}/);
        if (!match) throw new Error("sanitizeUploadErrorMessage not found");
        const fn = new Function(`${match[0]}; return sanitizeUploadErrorMessage;`)();
        const preserved = fn("无法解码上传图像，请确认文件未损坏且为有效的 JPG/PNG/WebP 图片");
        const strippedPath = fn("读取失败: /tmp/fl_test/secret.jpg 无法打开");
        const strippedQuoted = fn("失败 '/var/data/a.png' 格式错误");
        console.log(JSON.stringify({ preserved, strippedPath, strippedQuoted }));
        """
    )
    assert pg_src
    assert "JPG/PNG/WebP" in result["preserved"]
    assert "/tmp" not in result["strippedPath"]
    assert "/var" not in result["strippedQuoted"]

    # 5. Buildless frontend static assets advertise Cache-Control: no-cache
    app_src = (
        Path(__file__).resolve().parents[2] / "src" / "frame_labeler" / "api" / "app.py"
    ).read_text(encoding="utf-8")
    assert "class RevalidatingStaticFiles(StaticFiles):" in app_src
    assert '"Cache-Control", "no-cache"' in app_src
