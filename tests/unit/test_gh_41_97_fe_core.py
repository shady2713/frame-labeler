"""Regression tests for GitHub issues #44, #63-#68, #76-#81, #84-#90, #95, #97 (FE)."""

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

REPO_ROOT = Path(__file__).resolve().parents[2]
WEB_ROOT = REPO_ROOT / "src" / "frame_labeler" / "web"
JS_ROOT = WEB_ROOT / "js"
APP_CSS = WEB_ROOT / "styles" / "app.css"

FE_CORE_ASSETS = [
    APP_CSS,
    JS_ROOT / "components" / "dir_picker.js",
    JS_ROOT / "pages" / "settings.js",
    JS_ROOT / "pages" / "targets.js",
    JS_ROOT / "pages" / "tasks.js",
    JS_ROOT / "pages" / "workspace.js",
    JS_ROOT / "pages" / "workspace_export.js",
]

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
      this.open = false;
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
      this.tabIndex = 0;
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

    showModal() {
      this.open = true;
    }

    close() {
      if (!this.open) return;
      this.open = false;
      this.dispatchEvent({ type: "close" });
    }

    select() {}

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
      if (k === "hidden") this.hidden = true;
      if (k === "disabled") this.disabled = true;
      if (k.startsWith("data-")) {
        const camel = k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
        this.dataset[camel] = sv;
      }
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
      if (child.tagName === "#FRAGMENT") {
        for (const nested of [...child.children]) {
          this.appendChild(nested);
        }
        return child;
      }
      child.parentNode = this;
      this.children.push(child);
      if (this.tagName === "SELECT" && child.tagName === "OPTION") {
        if (child.selected || this.children.length === 1) {
          this.value = child.value;
        }
      }
      return child;
    }

    append(...nodes) {
      for (const n of nodes) {
        if (typeof n === "string") this.appendChild(doc.createTextNode(n));
        else if (n) this.appendChild(n);
      }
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

    closest(sel) {
      let cur = this;
      while (cur) {
        if (cur._matchesSelector && cur._matchesSelector(sel)) return cur;
        cur = cur.parentNode;
      }
      return null;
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
        stopPropagation() {},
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
    createDocumentFragment() {
      return new MockElement("#FRAGMENT");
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

async function flushMicrotasks(rounds = 12) {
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
    with tempfile.TemporaryDirectory(prefix="fl_fe_core_test_") as tmp_dir:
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
            f"Node test failed (exit {proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    output_lines = [line for line in proc.stdout.strip().splitlines() if line.strip()]
    assert output_lines, f"Expected JSON line from Node test. STDERR: {proc.stderr}"
    return json.loads(output_lines[-1])


def test_fe_core_static_redlines_css_and_py310_ast() -> None:
    """Enforce zero HTML/eval sinks, LF-only, zero emoji, valid syntax, and CSS rules."""
    forbidden = (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "document.write",
        "eval(",
        "new Function",
    )
    for path in FE_CORE_ASSETS:
        raw = path.read_bytes()
        assert b"\r\n" not in raw, f"CRLF detected in {path}"
        text = raw.decode("utf-8")
        for token in forbidden:
            assert token not in text, f"Forbidden token {token!r} in {path}"
        assert all(ord(ch) < 0x1F000 for ch in text), f"Emoji detected in {path}"
        if path.suffix == ".js":
            res = subprocess.run(
                ["node", "--check", str(path)],
                capture_output=True,
                text=True,
                check=False,
            )
            assert res.returncode == 0, f"node --check failed for {path}: {res.stderr}"

    css_text = APP_CSS.read_text(encoding="utf-8")
    assert '[tabindex="-1"]:focus-visible' in css_text
    assert "padding-top: 2px;" in css_text
    assert "grid-template-columns: minmax(0, 1fr);" in css_text
    assert ".fl-disclosure-body > *" in css_text
    assert ".fl-ws-header-compact" in css_text

    settings_src = (JS_ROOT / "pages" / "settings.js").read_text(encoding="utf-8")
    assert "scroll-margin-bottom: 92px" in settings_src

    tasks_src = (JS_ROOT / "pages" / "tasks.js").read_text(encoding="utf-8")
    assert "max-height: calc(100vh - 88px);" in tasks_src
    assert "overflow-y: auto;" in tasks_src
    assert "order: -1;" not in tasks_src

    ast.parse(
        Path(__file__).read_text(encoding="utf-8"),
        filename=__file__,
        feature_version=(3, 10),
    )


def test_issues_63_86_87_95_settings_load_guard_diff_put_conflict_and_a11y() -> None:
    """#63, #86, #87, #95: load guard, edit-gen preservation, diff PUT, 409, (0,1], a11y."""
    result = _run_node_test(
        r"""
        const { doc } = createMockEnv();
        const container = doc.createElement("div");
        doc.body.appendChild(container);
        const { mount } = await import(`${WEB_JS_DIR}/pages/settings.js`);

        const putBodies = [];
        const toasts = [];
        let settingsGetCount = 0;
        let failFirstGet = true;
        let return409OnNextPut = false;
        const slowPutDef = deferred();
        let useSlowPut = false;

        const baseSettings = {
          allowed_video_roots: ["/v1", "/v2"],
          min_free_disk_gb: 0.1,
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
          dedup: { enabled: true, scope: "TASK", preset: "standard", max_hamming: 6 },
          inference_defaults: {
            batch_size: 8,
            tile_mode: "FULL",
            tile_overlap: 0.15,
            nms_iou: 0.005,
            min_box_px: 8,
            max_box_coverage: 0.005,
            full_tile_coverage: 0.95,
            max_retries: 2,
            endpoint_cooldown_sec: 60,
          },
        };

        const ctrl = mount(container, {
          apiFetch: async (url, opts) => {
            if (url === "/api/system/status") {
              return {
                pid: 10,
                status: "running",
                host: "127.0.0.1",
                port: 8000,
                disk_free_gb: 50,
                data_dir: "/d",
              };
            }
            if (url === "/api/settings" && (!opts || opts.method === "GET")) {
              settingsGetCount += 1;
              if (failFirstGet) {
                failFirstGet = false;
                throw new Error("initial load failed");
              }
              return JSON.parse(JSON.stringify(baseSettings));
            }
            if (url === "/api/settings" && opts?.method === "PUT") {
              const body = JSON.parse(opts.body);
              putBodies.push(body);
              if (return409OnNextPut) {
                return409OnNextPut = false;
                const err = new Error("设置已被并发修改");
                err.status = 409;
                throw err;
              }
              if (useSlowPut) {
                useSlowPut = false;
                return slowPutDef.promise;
              }
              return {
                ...baseSettings,
                ...body,
                inference_defaults: {
                  ...baseSettings.inference_defaults,
                  ...(body.inference_defaults || {}),
                },
                blank_filter: {
                  ...baseSettings.blank_filter,
                  ...(body.blank_filter || {}),
                },
                dedup: { ...baseSettings.dedup, ...(body.dedup || {}) },
              };
            }
            if (url.startsWith("/api/endpoints")) return { items: [] };
            if (url.startsWith("/api/fs/browse")) return { roots: [] };
            return {};
          },
          showToast: (msg, type) => toasts.push({ msg, type }),
          confirmDialog: async () => false,
        });
        await flushMicrotasks();

        const addRootBtn = findByText(container, "button", "添加到列表");
        const saveRootsBtn = findByText(container, "button", "保存白名单");
        const saveParamsBtns = container
          .querySelectorAll("button")
          .filter((b) => b.textContent === "保存默认参数");
        const disabledOnLoadFail =
          addRootBtn.disabled &&
          saveRootsBtn.disabled &&
          saveParamsBtns.every((b) => b.disabled);
        const retryBannerBtn = findByText(container, "button", "重新加载设置");
        const retryBannerVisible = Boolean(retryBannerBtn && !retryBannerBtn.parentNode.hidden);

        retryBannerBtn.click();
        await flushMicrotasks();
        const enabledAfterRetry =
          !addRootBtn.disabled &&
          !saveRootsBtn.disabled &&
          saveParamsBtns.every((b) => !b.disabled);

        const intervalInp = container.querySelector("#fl-interval");
        const nmsInp = container.querySelector("#fl-inf-nms");
        const dedupInp = container.querySelector("#fl-dedup-hamming");
        const minDiskInp = container.querySelector("#fl-min-disk");
        const paramsForm = container.querySelector("form");

        // #95: aria-describedby preserves hint ID before, during, and after error
        const minDiskDescribedBefore = minDiskInp.getAttribute("aria-describedby");
        minDiskInp.value = "";
        minDiskInp.dispatchEvent({ type: "input" });
        const minDiskDescribedDuringErr = minDiskInp.getAttribute("aria-describedby");
        const minDiskErrMsg = container.querySelector("#fl-min-disk-error").textContent;
        minDiskInp.value = "0.1";
        minDiskInp.dispatchEvent({ type: "input" });
        const minDiskDescribedAfterClear = minDiskInp.getAttribute("aria-describedby");

        // #87: dedupHamming blank error omits zeroDisables hint
        dedupInp.value = "";
        dedupInp.dispatchEvent({ type: "input" });
        const dedupErrMsg = container.querySelector("#fl-dedup-hamming-error").textContent;
        const dedupHintText = container.querySelector("#fl-dedup-hamming-hint").textContent;
        dedupInp.value = "6";
        dedupInp.dispatchEvent({ type: "input" });

        // #87: nms_iou = 0 rejected; 0.005 accepted
        nmsInp.value = "0";
        nmsInp.dispatchEvent({ type: "input" });
        const nmsZeroInvalid = nmsInp.getAttribute("aria-invalid") === "true";
        nmsInp.value = "0.005";
        nmsInp.dispatchEvent({ type: "input" });
        const nmsFineValid = nmsInp.getAttribute("aria-invalid") === null;

        // #63: Only interval changed -> PUT omits min_free_disk_gb & sends expected_values
        intervalInp.value = "3";
        intervalInp.dispatchEvent({ type: "input" });
        paramsForm.dispatchEvent({ type: "submit" });
        await flushMicrotasks();
        const intervalOnlyPut = putBodies[0];

        // #86: Edit params while PUT is in-flight -> response preserves newer draft
        useSlowPut = true;
        intervalInp.value = "4";
        intervalInp.dispatchEvent({ type: "input" });
        paramsForm.dispatchEvent({ type: "submit" });
        intervalInp.value = "9";
        intervalInp.dispatchEvent({ type: "input" });
        slowPutDef.resolve({ ...baseSettings, default_frame_interval_sec: 4 });
        await flushMicrotasks();
        const intervalKeptAfterInFlightEdit = intervalInp.value;
        const dirtyBarAfterInFlightEdit = container.querySelector(
          ".fl-params-save-bar"
        ).dataset.dirty;

        // #63: 409 conflict shows warning toast + reload banner
        return409OnNextPut = true;
        paramsForm.dispatchEvent({ type: "submit" });
        await flushMicrotasks();
        const conflictToast = toasts.find(
          (t) => t.type === "warning" && t.msg.includes("冲突")
        );
        const conflictReloadBtn = findByText(container, "button", "重新加载最新设置");
        const conflictBannerVisible = Boolean(
          conflictReloadBtn && !conflictReloadBtn.parentNode.hidden
        );

        ctrl.destroy();
        console.log(JSON.stringify({
          settingsGetCount,
          disabledOnLoadFail,
          retryBannerVisible,
          enabledAfterRetry,
          minDiskDescribedBefore,
          minDiskDescribedDuringErr,
          minDiskDescribedAfterClear,
          minDiskErrHasZeroDisables: minDiskErrMsg.includes("如需关闭请显式输入 0"),
          dedupErrHasZeroDisables: dedupErrMsg.includes("如需关闭请显式输入 0"),
          dedupHintText,
          nmsZeroInvalid,
          nmsFineValid,
          intervalOnlyPut,
          intervalKeptAfterInFlightEdit,
          dirtyBarAfterInFlightEdit,
          gotConflictToast: Boolean(conflictToast),
          conflictBannerVisible,
        }));
        """
    )
    assert result["disabledOnLoadFail"] is True
    assert result["retryBannerVisible"] is True
    assert result["enabledAfterRetry"] is True
    assert result["minDiskDescribedBefore"] == "fl-min-disk-hint"
    assert result["minDiskDescribedDuringErr"] == "fl-min-disk-hint fl-min-disk-error"
    assert result["minDiskDescribedAfterClear"] == "fl-min-disk-hint"
    assert result["minDiskErrHasZeroDisables"] is True
    assert result["dedupErrHasZeroDisables"] is False
    assert "0 表示仅去除完全相同画面" in str(result["dedupHintText"])
    assert result["nmsZeroInvalid"] is True
    assert result["nmsFineValid"] is True
    put_body = result["intervalOnlyPut"]
    assert isinstance(put_body, dict)
    assert put_body["default_frame_interval_sec"] == 3
    assert "min_free_disk_gb" not in put_body
    assert put_body["expected_values"] == {"default_frame_interval_sec": 2}
    assert result["intervalKeptAfterInFlightEdit"] == "9"
    assert result["dirtyBarAfterInFlightEdit"] == "true"
    assert result["gotConflictToast"] is True
    assert result["conflictBannerVisible"] is True


def test_issues_66_68_90_settings_endpoint_diff_cas_shutdown_and_focus() -> None:
    """#66, #68, #90: dirty-only endpoint PUT, shutdown 507/neterr threshold, focus restore."""
    result = _run_node_test(
        r"""
        const { doc, timers } = createMockEnv();
        const container = doc.createElement("div");
        doc.body.appendChild(container);
        const { mount } = await import(`${WEB_JS_DIR}/pages/settings.js`);

        const epPutBodies = [];
        let shutdownMode = "507";
        let statusPollMode = "running";
        let confirmResult = false;
        const endpoints = [
          {
            endpoint_id: "ep_1",
            name: "NodeA",
            base_url: "http://127.0.0.1:8000/v1",
            model: "m1",
            mode: "DETECTION",
            parser_profile: "json_bbox",
            max_concurrency: 4,
            timeout_sec: 60,
            max_image_edge: 0,
            config_version: 2,
            enabled: true,
            archived: false,
            has_api_key: false,
          },
          {
            endpoint_id: "ep_2",
            name: "NodeB",
            base_url: "http://127.0.0.1:8001/v1",
            model: "m1",
            mode: "DETECTION",
            parser_profile: "json_bbox",
            max_concurrency: 4,
            timeout_sec: 60,
            max_image_edge: 0,
            config_version: 1,
            enabled: true,
            archived: false,
            has_api_key: false,
          },
        ];

        const ctrl = mount(container, {
          apiFetch: async (url, opts) => {
            if (url === "/api/system/status") {
              if (statusPollMode === "500") {
                const err = new Error("Internal Server Error");
                err.status = 500;
                throw err;
              }
              if (statusPollMode === "neterr") {
                throw new TypeError("Failed to fetch");
              }
              return {
                pid: 500,
                status: "running",
                host: "127.0.0.1",
                port: 8000,
                disk_free_gb: 20,
                data_dir: "/d",
              };
            }
            if (url === "/api/system/shutdown" && opts?.method === "POST") {
              if (shutdownMode === "507") {
                const err = new Error("ENOSPC during checkpoint");
                err.status = 507;
                err.detail = { shutdown_retryable: true };
                throw err;
              }
              if (shutdownMode === "neterr") {
                throw new TypeError("Connection reset");
              }
              return { status: "shutting_down" };
            }
            if (url === "/api/settings") {
              return {
                allowed_video_roots: [],
                blank_filter: {},
                dedup: {},
                inference_defaults: {},
              };
            }
            if (url === "/api/endpoints/ep_1" && opts?.method === "PUT") {
              const body = JSON.parse(opts.body);
              epPutBodies.push(body);
              if (body.name === "ConflictName") {
                const err = new Error("节点已被并发更新");
                err.status = 409;
                throw err;
              }
              endpoints[0] = { ...endpoints[0], ...body };
              return endpoints[0];
            }
            if (url === "/api/endpoints/ep_1/test" && opts?.method === "POST") {
              return { ok: true, http_status: 200, latency_ms: 10, message: "OK" };
            }
            if (url.startsWith("/api/endpoints")) return { items: [...endpoints] };
            if (url.startsWith("/api/fs/browse")) return { roots: [] };
            return {};
          },
          showToast() {},
          confirmDialog: async () => confirmResult,
        });
        await flushMicrotasks();

        const findEpBtn = (id, action) =>
          container
            .querySelectorAll("button")
            .find((b) => b.dataset.epId === id && b.dataset.epAction === action);

        // #66: Edit NodeA -> change ONLY name
        findEpBtn("ep_1", "edit").click();
        const dialog = doc.body.querySelector("dialog");
        const nameInp = dialog.querySelectorAll("input").find((i) => i.value === "NodeA");
        nameInp.value = "NodeA-Renamed";
        dialog.querySelector("form").dispatchEvent({ type: "submit" });
        await flushMicrotasks();
        const renameOnlyPayload = epPutBodies[0];

        // #66: 409 conflict stays open with conflict message
        findEpBtn("ep_1", "edit").click();
        const dialog2 = doc.body.querySelector("dialog");
        const nameInp2 = dialog2
          .querySelectorAll("input")
          .find((i) => i.value === "NodeA-Renamed");
        nameInp2.value = "ConflictName";
        dialog2.querySelector("form").dispatchEvent({ type: "submit" });
        await flushMicrotasks();
        const ep409Text = dialog2.textContent;
        dialog2.close();

        // #90: Test restores focus to test button; cancel archive restores to more summary
        const testBtn1 = findEpBtn("ep_1", "test");
        testBtn1.focus();
        testBtn1.click();
        await flushMicrotasks();
        const focusedActionAfterTest = doc.activeElement?.dataset?.epAction || null;
        const focusedIdAfterTest = doc.activeElement?.dataset?.epId || null;

        confirmResult = false;
        findEpBtn("ep_1", "archive").click();
        await flushMicrotasks();
        const focusedActionAfterCancel = doc.activeElement?.dataset?.epAction || null;

        // #68: Shutdown 507 -> retryable enabled
        confirmResult = true;
        const shutdownBtn = findByText(container, "button", "停止服务");
        const badge = container.querySelector(".fl-badge");
        shutdownBtn.click();
        await flushMicrotasks();
        const retryBtnAfter507 =
          shutdownBtn.textContent === "重试停止服务" && !shutdownBtn.disabled;

        // #68: Shutdown network error -> uncertain + immediate poll
        shutdownMode = "neterr";
        statusPollMode = "neterr";
        shutdownBtn.click();
        await flushMicrotasks();
        const badgeAfterFirstNetErr = badge.textContent;
        [...timers.values()][0].fn();
        await flushMicrotasks();
        const badgeAfterSecondNetErr = badge.textContent;

        // Recover -> accept shutdown -> HTTP 500 never stopped; >=2 neterr -> stopped
        statusPollMode = "running";
        [...timers.values()][0].fn();
        await flushMicrotasks();
        shutdownMode = "ok";
        shutdownBtn.click();
        await flushMicrotasks();
        statusPollMode = "500";
        [...timers.values()][0].fn();
        await flushMicrotasks();
        const badgeAfterHttp500 = badge.textContent;
        statusPollMode = "neterr";
        [...timers.values()][0].fn();
        await flushMicrotasks();
        const badgeAfterAccept1NetErr = badge.textContent;
        [...timers.values()][0].fn();
        await flushMicrotasks();
        const badgeAfterAccept2NetErr = badge.textContent;

        ctrl.destroy();
        console.log(JSON.stringify({
          renameOnlyPayload,
          ep409HasConflict: ep409Text.includes("并发冲突"),
          focusedActionAfterTest,
          focusedIdAfterTest,
          focusedActionAfterCancel,
          retryBtnAfter507,
          badgeAfterFirstNetErr,
          badgeAfterSecondNetErr,
          badgeAfterHttp500,
          badgeAfterAccept1NetErr,
          badgeAfterAccept2NetErr,
        }));
        """
    )
    payload = result["renameOnlyPayload"]
    assert isinstance(payload, dict)
    assert payload["name"] == "NodeA-Renamed"
    assert "enabled" not in payload
    assert payload["expected_config_version"] == 2
    assert payload["expected_fields"] == {"name": "NodeA"}
    assert result["ep409HasConflict"] is True
    assert result["focusedIdAfterTest"] == "ep_1"
    assert result["focusedActionAfterTest"] == "test"
    assert result["focusedActionAfterCancel"] == "more"
    assert result["retryBtnAfter507"] is True
    assert result["badgeAfterFirstNetErr"] != "服务已停止"
    assert result["badgeAfterSecondNetErr"] == "连接中断（停服结果未知）"
    assert result["badgeAfterHttp500"] != "服务已停止"
    assert result["badgeAfterAccept1NetErr"] != "服务已停止"
    assert result["badgeAfterAccept2NetErr"] == "服务已停止"


def test_issues_64_88_89_90_targets_import_header_mode_archive_recovery_and_counts() -> None:
    """#64, #88, #89, #90: header_mode, undo desiredArchived=false, global groups, focus."""
    result = _run_node_test(
        r"""
        const { doc } = createMockEnv();
        const container = doc.createElement("div");
        doc.body.appendChild(container);
        const { mount } = await import(`${WEB_JS_DIR}/pages/targets.js`);

        let failNextListGet = false;
        const putPayloads = [];
        const importRequests = [];
        const longId = "tgt_very_long_identifier_0123456789abcdef";
        const db = [
          {
            target_id: longId,
            name: "叉车",
            group_name: "机械",
            description: "a",
            archived: false,
          },
          {
            target_id: "tgt_2",
            name: "安全帽",
            group_name: "穿戴",
            description: "b",
            archived: true,
          },
        ];

        const ctrl = mount(container, {
          apiFetch: async (url, opts) => {
            if (url.startsWith("/api/targets?include_archived=true")) {
              if (failNextListGet) {
                failNextListGet = false;
                throw new Error("刷新目标列表失败");
              }
              return { items: db.map((x) => ({ ...x })), groups: [] };
            }
            if (url.startsWith("/api/targets/") && opts?.method === "PUT") {
              const id = decodeURIComponent(url.split("/").pop());
              const body = JSON.parse(opts.body);
              putPayloads.push({ id, body });
              const row = db.find((x) => x.target_id === id);
              row.archived = body.archived;
              return { ...row };
            }
            if (url === "/api/targets/import" && opts?.method === "POST") {
              if (opts.body instanceof FormData) {
                importRequests.push({ kind: "form", entries: opts.body.entries });
              } else {
                importRequests.push({ kind: "json", body: JSON.parse(opts.body) });
              }
              return {
                dry_run: true,
                committed: false,
                format: "csv",
                conflict_strategy: "skip",
                total_rows: 1,
                added_count: 1,
                updated_count: 0,
                conflict_count: 0,
                error_count: 0,
                added: [],
                updated: [],
                conflicts: [],
                errors: [],
              };
            }
            return {};
          },
          toast: { showToast() {} },
        });
        await flushMicrotasks();

        // #89: Global group count = 2 across active & archived tabs
        const summaryActive = container.querySelector(".targets-header-meta").textContent;
        const statusTabs = container.querySelectorAll(".targets-status-tab");
        statusTabs.find((b) => b.dataset.statusView === "archived").click();
        const summaryArchived = container.querySelector(".targets-header-meta").textContent;
        statusTabs.find((b) => b.dataset.statusView === "active").click();

        // #89: Edit dialog ID uses .targets-dialog-id-meta
        const editBtn = container
          .querySelectorAll("button")
          .find((b) => b.dataset.action === "edit");
        container.querySelector("tbody").dispatchEvent({ type: "click", target: editBtn });
        const dialogIdEl = container.querySelector(".targets-dialog-id-meta");
        const hasDialogIdMeta = Boolean(
          dialogIdEl && !dialogIdEl.hidden && dialogIdEl.textContent.includes(longId)
        );
        container.querySelector(".targets-dialog").close();

        // #64: Import dialog header_mode sent in JSON and FormData
        findByText(container, "button", "批量导入 CSV/TXT").click();
        const headerSelect = container
          .querySelectorAll("select")
          .find((s) => String(s.id).endsWith("-header-mode"));
        const headerOptionValues = headerSelect.options.map((o) => o.value);
        headerSelect.value = "headerless";
        const pasteArea = container
          .querySelectorAll("textarea")
          .find((t) => String(t.id).endsWith("-text"));
        pasteArea.value = "ID,证件";
        findByText(container, "button", "预览变更").click();
        await flushMicrotasks();

        const fileInp = container.querySelectorAll("input").find((i) => i.type === "file");
        fileInp.files = [{ name: "ids.csv" }];
        fileInp.dispatchEvent({ type: "change" });
        findByText(container, "button", "预览变更").click();
        await flushMicrotasks();
        container.querySelector(".targets-import-dialog").close();

        // #88 & #90: Archive PUT succeeds + GET fails -> patch, keep error, undo sends false
        failNextListGet = true;
        const archBtn = container
          .querySelectorAll("button")
          .find((b) => b.dataset.action === "toggle-archive");
        container.querySelector("tbody").dispatchEvent({ type: "click", target: archBtn });
        await flushMicrotasks();
        const reloadNoticeVisibleAfterArchive = !container.querySelector(
          ".targets-notice-error"
        ).hidden;
        const focusedUndoAfterArchive = doc.activeElement?.textContent === "立即恢复";
        const tabsAfterArchiveFailGet = container
          .querySelectorAll(".targets-status-tab")
          .map((b) => b.textContent);

        findByText(container, "button", "立即恢复").click();
        await flushMicrotasks();
        const focusedAfterRestoreTargetId = doc.activeElement?.dataset?.targetId || null;

        ctrl.destroy();
        console.log(JSON.stringify({
          summaryActive,
          summaryArchived,
          hasDialogIdMeta,
          headerOptionValues,
          importRequests,
          reloadNoticeVisibleAfterArchive,
          focusedUndoAfterArchive,
          tabsAfterArchiveFailGet,
          putPayloads,
          focusedAfterRestoreTargetId,
        }));
        """
    )
    assert "2 个分组" in str(result["summaryActive"])
    assert "2 个分组" in str(result["summaryArchived"])
    assert result["hasDialogIdMeta"] is True
    assert result["headerOptionValues"] == ["auto", "header", "headerless"]
    reqs = result["importRequests"]
    assert isinstance(reqs, list) and len(reqs) == 2
    assert reqs[0]["body"]["header_mode"] == "headerless"
    assert ["header_mode", "headerless"] in reqs[1]["entries"]
    assert result["reloadNoticeVisibleAfterArchive"] is True
    assert result["focusedUndoAfterArchive"] is True
    assert result["tabsAfterArchiveFailGet"] == ["正常 (0)", "已归档 (2)", "全部 (2)"]
    assert result["putPayloads"] == [
        {"id": "tgt_very_long_identifier_0123456789abcdef", "body": {"archived": True}},
        {"id": "tgt_very_long_identifier_0123456789abcdef", "body": {"archived": False}},
    ]
    assert result["focusedAfterRestoreTargetId"] == "tgt_very_long_identifier_0123456789abcdef"


def test_issue_76_dir_picker_preserves_selection_on_reload_error_and_notifies_on_success() -> None:
    """#76: dir_picker preserves draft selections on error and invokes onReload on success."""
    result = _run_node_test(
        r"""
        const { doc } = createMockEnv();
        const host = doc.createElement("div");
        doc.body.appendChild(host);
        const { createDirPicker } = await import(`${WEB_JS_DIR}/components/dir_picker.js`);

        let mode = "ok";
        let reloadCallbacks = 0;
        const picker = createDirPicker({
          apiFetch: async (url) => {
            if (url === "/api/fs/browse") {
              if (mode === "fail") throw new Error("目录服务暂不可用");
              if (mode === "removed") {
                return {
                  roots: [{ path: "/root_b", exists: true, is_dir: true, video_count: 1 }],
                };
              }
              return {
                roots: [{ path: "/root_a", exists: true, is_dir: true, video_count: 2 }],
              };
            }
            return { directories: [], videos: [] };
          },
          onReload: () => { reloadCallbacks += 1; },
        });
        host.appendChild(picker.element);
        await flushMicrotasks();

        const cb = picker.element.querySelector("input");
        cb.checked = true;
        cb.dispatchEvent({ type: "change" });
        const selectedBeforeFail = picker.getSelectedPaths();

        mode = "fail";
        const callbacksBeforeFail = reloadCallbacks;
        await picker.reload();
        const selectedAfterFail = picker.getSelectedPaths();
        const retryBtn = findByText(picker.element, "button", "重试读取目录");
        const callbacksAfterFail = reloadCallbacks;

        mode = "ok";
        retryBtn.click();
        await flushMicrotasks();
        const selectedAfterRecover = picker.getSelectedPaths();
        const callbacksAfterRecover = reloadCallbacks;

        mode = "removed";
        await picker.reload();
        const selectedAfterAuthoritativePrune = picker.getSelectedPaths();

        picker.destroy();
        console.log(JSON.stringify({
          selectedBeforeFail,
          selectedAfterFail,
          hasRetryBtn: Boolean(retryBtn),
          callbacksDeltaOnFail: callbacksAfterFail - callbacksBeforeFail,
          selectedAfterRecover,
          callbacksDeltaOnRecover: callbacksAfterRecover - callbacksAfterFail,
          selectedAfterAuthoritativePrune,
        }));
        """
    )
    assert result["selectedBeforeFail"] == ["/root_a"]
    assert result["selectedAfterFail"] == ["/root_a"]
    assert result["hasRetryBtn"] is True
    assert result["callbacksDeltaOnFail"] == 0
    assert result["selectedAfterRecover"] == ["/root_a"]
    assert result["callbacksDeltaOnRecover"] == 1
    assert result["selectedAfterAuthoritativePrune"] == []


def test_issues_77_78_79_80_87_tasks_estimate_sample_atomic_create_validation_focus() -> None:
    """#77, #78, #79, #80, #87: stale estimate/sample, atomic POST, validation, focus."""
    result = _run_node_test(
        r"""
        const { doc } = createMockEnv();
        const container = doc.createElement("div");
        doc.body.appendChild(container);
        const { mount } = await import(`${WEB_JS_DIR}/pages/tasks.js`);

        const calls = [];
        const sampleDef1 = deferred();
        const sampleDef2 = deferred();
        let sampleCountCalls = 0;
        let workspaceOpened = null;
        let autoStartFail = false;

        const ctrl = mount(container, {
          apiFetch: async (url, opts) => {
            calls.push({
              url,
              method: opts?.method || "GET",
              body: opts?.body ? JSON.parse(opts.body) : null,
            });
            if (url === "/api/settings") {
              return {
                allowed_video_roots: ["/v"],
                inference_defaults: { batch_size: 8, nms_iou: 0.5, max_box_coverage: 0.95 },
                blank_filter: {},
                dedup: {},
              };
            }
            if (url.startsWith("/api/targets")) {
              return {
                items: [
                  { target_id: "t1", name: "A", group_name: "G1", archived: false },
                  { target_id: "t2", name: "B", group_name: "G1", archived: false },
                  { target_id: "t3", name: "C", group_name: "G1", archived: false },
                ],
              };
            }
            if (url.startsWith("/api/endpoints")) {
              return {
                items: [
                  {
                    endpoint_id: "ep1",
                    name: "N1",
                    mode: "DETECTION",
                    model: "m",
                    parser_profile: "json_bbox",
                    max_concurrency: 2,
                    max_image_edge: 0,
                    config_version: 1,
                    enabled: true,
                    archived: false,
                  },
                ],
              };
            }
            if (url === "/api/tasks" && opts?.method === "POST") {
              const req = JSON.parse(opts.body);
              if (autoStartFail) {
                return {
                  task_id: "tk_2",
                  name: req.name,
                  auto_start_requested: true,
                  started: false,
                  start_error: "已有运行中任务",
                  warnings: [],
                };
              }
              return {
                task_id: "tk_1",
                name: req.name,
                auto_start_requested: Boolean(req.auto_start),
                started: Boolean(req.auto_start),
                start_error: null,
                warnings: [],
              };
            }
            if (url === "/api/tasks") return { items: [] };
            if (url === "/api/tasks/estimate") {
              return {
                probed_video_count: 1,
                video_count: 1,
                estimated_raw_frames: 10,
                views_per_frame: 1,
                batches_per_view: 1,
                estimated_requests: 10,
                target_count: 3,
                group_count: 1,
                requests_per_frame: 1,
              };
            }
            if (url === "/api/tasks/sample-test") {
              sampleCountCalls += 1;
              return sampleCountCalls === 1 ? sampleDef1.promise : sampleDef2.promise;
            }
            if (url.startsWith("/api/fs/browse")) {
              return { roots: [{ path: "/v", exists: true, is_dir: true, video_count: 1 }] };
            }
            return {};
          },
          openWorkspace: (id) => { workspaceOpened = id; },
          showToast() {},
          confirmDialog: async () => true,
        });
        await flushMicrotasks();

        const dirCb = container.querySelector(".fl-dir-picker").querySelector("input");
        dirCb.checked = true;
        dirCb.dispatchEvent({ type: "change" });
        findByText(container, "button", "全选未归档目标").click();
        const epCb = container.querySelector(".fl-ep-select-grid").querySelector("input");
        epCb.checked = true;
        epCb.dispatchEvent({ type: "change" });

        findByText(container, "button", "立即估算").click();
        await flushMicrotasks();
        const getEstVals = () =>
          container
            .querySelector(".fl-estimate-strip")
            .querySelectorAll(".fl-stat-value")
            .map((e) => e.textContent);
        const estBeforeTileSwitch = getEstVals();

        // #77: Tile switch clears estimate immediately without disabling createOnlyBtn
        const tileSelect = container.querySelector("#tk-tile-mode");
        tileSelect.value = "GRID_3X3";
        tileSelect.dispatchEvent({ type: "change" });
        const estImmediatelyAfterSwitch = getEstVals();
        const createOnlyBtn = findByText(container, "button", "仅创建任务");
        const createEnabledDuringTimer = !createOnlyBtn.disabled;

        // #79: Decimal batch_size 2.5 -> invalid, blocks create, opens disclosure, focuses
        const batchInp = container.querySelector("#tk-batch-size");
        batchInp.value = "2.5";
        batchInp.dispatchEvent({ type: "input" });
        const batchAriaInvalid = batchInp.getAttribute("aria-invalid");
        const targetSummaryInvalidBatch = container
          .querySelectorAll("span")
          .find((s) => s.textContent.includes("批/视图")).textContent;
        const callsBeforeBlockedCreate = calls.length;
        createOnlyBtn.click();
        await flushMicrotasks();
        const callsAfterBlockedCreate = calls.length;
        const disclosureOpenedOnInvalid = container.querySelector("details").open;
        const focusedBatchOnInvalid = doc.activeElement === batchInp;

        // #87: nms_iou & max_box_coverage allow 0.005, reject 0
        batchInp.value = "8";
        batchInp.dispatchEvent({ type: "input" });
        const nmsInp = container.querySelector("#tk-nms-iou");
        const maxCovInp = container.querySelector("#tk-max-box-cov");
        const tasksNmsStep = nmsInp.step;
        const tasksNmsMin = nmsInp.min;
        nmsInp.value = "0";
        nmsInp.dispatchEvent({ type: "input" });
        const nmsZeroBlockedCountBefore = calls.length;
        createOnlyBtn.click();
        await flushMicrotasks();
        const nmsZeroBlocked = calls.length === nmsZeroBlockedCountBefore;
        nmsInp.value = "0.005";
        maxCovInp.value = "0.005";
        nmsInp.dispatchEvent({ type: "input" });
        maxCovInp.dispatchEvent({ type: "input" });

        // #80: Target group expand keeps focus on toggle button
        const toggleBtn = container.querySelector(".fl-group-box").querySelector("button");
        toggleBtn.focus();
        toggleBtn.click();
        const focusedAfterToggleKind = doc.activeElement?.dataset?.focusKind || null;

        // #78: Create & start sends SINGLE POST /api/tasks with auto_start: true
        const createAndStartBtn = findByText(container, "button", "创建并立即启动");
        createAndStartBtn.click();
        await flushMicrotasks();
        const postTasksCalls = calls.filter(
          (c) => c.url === "/api/tasks" && c.method === "POST"
        );
        const startEndpointCalls = calls.filter((c) => c.url.endsWith("/start"));

        // #78: auto_start fails cleanly + #80 focus restored from BODY
        workspaceOpened = null;
        autoStartFail = true;
        doc.activeElement = doc.body;
        createAndStartBtn.click();
        await flushMicrotasks();
        const focusedAfterCreateRestore = doc.activeElement === createAndStartBtn;

        // #77: Stale in-flight sample discarded on config change
        const sampleBtn = findByText(container, "button", "小样试测");
        sampleBtn.click();
        tileSelect.value = "FULL";
        tileSelect.dispatchEvent({ type: "change" });
        const sampleDisabledWhileInFlight = sampleBtn.disabled;
        sampleDef1.resolve({
          extracted_count: 3,
          retained_count: 3,
          skipped_blank_count: 0,
          mode: "DETECTION",
          tile_mode: "GRID_3X3",
          batches_per_view: 1,
          frames: [],
        });
        await flushMicrotasks();
        const sampleCard = container.querySelectorAll("section")[1];
        const sampleCardHiddenAfterStaleDiscard = sampleCard.hidden;
        const sampleReEnabledAfterDiscard = !sampleBtn.disabled;

        // #77: Displayed sample gets flagged stale when config changes afterward
        sampleBtn.click();
        sampleDef2.resolve({
          extracted_count: 2,
          retained_count: 2,
          skipped_blank_count: 0,
          mode: "DETECTION",
          tile_mode: "FULL",
          batches_per_view: 1,
          frames: [
            {
              file_name: "f1.jpg",
              preprocess_status: "RETAINED",
              actual_pts_ms: 0,
              target_t_ms: 0,
              width: 320,
              height: 240,
              source_path: "/v/a.mp4",
              endpoint_results: [],
            },
          ],
        });
        await flushMicrotasks();
        const staleBeforeEdit = sampleCard.dataset.stale;
        tileSelect.value = "GRID_2X2";
        tileSelect.dispatchEvent({ type: "change" });
        const staleAfterEdit = sampleCard.dataset.stale;

        ctrl.destroy();
        console.log(JSON.stringify({
          estBeforeTileSwitch,
          estImmediatelyAfterSwitch,
          createEnabledDuringTimer,
          batchAriaInvalid,
          targetSummaryInvalidBatch,
          blockedCreateOnDecimal: callsAfterBlockedCreate === callsBeforeBlockedCreate,
          disclosureOpenedOnInvalid,
          focusedBatchOnInvalid,
          tasksNmsStep,
          tasksNmsMin,
          nmsZeroBlocked,
          focusedAfterToggleKind,
          firstAutoStartBody: postTasksCalls[0]?.body?.auto_start,
          firstNmsSent: postTasksCalls[0]?.body?.guardrails?.nms_iou,
          startEndpointCallCount: startEndpointCalls.length,
          workspaceOnStartFail: workspaceOpened,
          focusedAfterCreateRestore,
          sampleDisabledWhileInFlight,
          sampleCardHiddenAfterStaleDiscard,
          sampleReEnabledAfterDiscard,
          staleBeforeEdit,
          staleAfterEdit,
        }));
        """
    )
    assert result["estBeforeTileSwitch"] == ["10 帧", "10 次", "1/1", "1 x 1 批"]
    assert result["estImmediatelyAfterSwitch"] == ["—", "—", "—", "—"]
    assert result["createEnabledDuringTimer"] is True
    assert result["batchAriaInvalid"] == "true"
    assert "预计 — 批/视图" in str(result["targetSummaryInvalidBatch"])
    assert result["blockedCreateOnDecimal"] is True
    assert result["disclosureOpenedOnInvalid"] is True
    assert result["focusedBatchOnInvalid"] is True
    assert result["tasksNmsStep"] == "any"
    assert result["tasksNmsMin"] == "0"
    assert result["nmsZeroBlocked"] is True
    assert result["focusedAfterToggleKind"] == "group-toggle"
    assert result["firstAutoStartBody"] is True
    assert result["firstNmsSent"] == 0.005
    assert result["startEndpointCallCount"] == 0
    assert result["workspaceOnStartFail"] is None
    assert result["focusedAfterCreateRestore"] is True
    assert result["sampleDisabledWhileInFlight"] is True
    assert result["sampleCardHiddenAfterStaleDiscard"] is True
    assert result["sampleReEnabledAfterDiscard"] is True
    assert result["staleBeforeEdit"] == "false"
    assert result["staleAfterEdit"] == "true"


def test_issues_81_84_workspace_compact_header_progress_floor_hook_and_chinese_labels() -> None:
    """#81, #84: compact header in review detail, 199/200 -> 99%, hook, Chinese labels."""
    result = _run_node_test(
        r"""
        const { doc } = createMockEnv();
        const container = doc.createElement("div");
        doc.body.appendChild(container);
        const { mount } = await import(`${WEB_JS_DIR}/pages/workspace.js`);

        let sseHandlers = null;
        const makeMon = (succeeded, total) => ({
          task_id: "t1",
          name: "巡检任务",
          status: succeeded >= total ? "COMPLETED" : "RUNNING",
          run_epoch: 1,
          plan_version: 1,
          mode: "DETECTION",
          tile_mode: "FULL",
          target_count: 2,
          estimated_requests: total,
          funnel: {
            videos_done: 1,
            videos_total: 1,
            frames_retained: 2,
            frames_total: 2,
            frames_complete: succeeded >= total ? 2 : 1,
            batches_total: total,
            batches_succeeded: succeeded,
            batches_failed: 0,
            batches_running: succeeded >= total ? 0 : 1,
            batches_pending: 0,
          },
          endpoints: [],
          videos: [],
        });

        const ctrl = mount(container, {
          initialTaskId: "t1",
          apiFetch: async (url) => {
            if (url === "/api/tasks") {
              return { items: [{ task_id: "t1", name: "巡检任务", status: "RUNNING" }] };
            }
            if (url === "/api/tasks/t1/monitor") return makeMon(199, 200);
            if (url.includes("/api/tasks/t1/frames?")) {
              return {
                total: 2,
                page: 1,
                page_size: 50,
                total_pages: 1,
                filter_options: { targets: [], videos: [], endpoints: [] },
                items: [
                  {
                    frame_id: 1,
                    file_name: "f1.jpg",
                    width: 640,
                    height: 360,
                    inference_status: "PENDING",
                    hit_target_count: 0,
                    actual_pts_ms: 0,
                  },
                  {
                    frame_id: 2,
                    file_name: "f2.jpg",
                    width: 640,
                    height: 360,
                    inference_status: "PARTIAL_FAILED",
                    hit_target_count: 0,
                    actual_pts_ms: 1000,
                  },
                ],
                frames: [
                  {
                    frame_id: 1,
                    file_name: "f1.jpg",
                    width: 640,
                    height: 360,
                    inference_status: "PENDING",
                    hit_target_count: 0,
                    actual_pts_ms: 0,
                    detections: [],
                    filtered_detections: [],
                  },
                ],
              };
            }
            if (url === "/api/tasks/t1/frames/1") {
              return {
                task_id: "t1",
                frame_id: 1,
                file_name: "f1.jpg",
                width: 640,
                height: 360,
                target_t_ms: 0,
                actual_pts_ms: 0,
                inference_status: "PARTIAL_FAILED",
                result_revision: 1,
                review_ready: false,
                detections: [],
                filtered_detections: [],
                batches: [],
                targets: [
                  {
                    target_id: "a",
                    name: "叉车",
                    group_name: "G",
                    status: "PRESENT",
                    positive_views: 1,
                    negative_views: 0,
                    total_views: 1,
                    partial_coverage: false,
                    reasons: [],
                  },
                  {
                    target_id: "b",
                    name: "安全帽",
                    group_name: "G",
                    status: "ABSENT",
                    positive_views: 0,
                    negative_views: 1,
                    total_views: 1,
                    partial_coverage: false,
                    reasons: [],
                  },
                  {
                    target_id: "c",
                    name: "吊车",
                    group_name: "G",
                    status: "UNJUDGED",
                    positive_views: 0,
                    negative_views: 0,
                    total_views: 1,
                    partial_coverage: true,
                    reasons: [],
                  },
                ],
              };
            }
            return { items: [] };
          },
          subscribeEvents: (_url, handlers) => {
            sseHandlers = handlers;
            return () => {};
          },
          showToast() {},
        });
        await flushMicrotasks();

        const batchCard199 = container.querySelectorAll(".fl-stat-value")[3].textContent;
        sseHandlers.monitor({ data: JSON.stringify(makeMon(200, 200)) });
        const batchCard200 = container.querySelectorAll(".fl-stat-value")[3].textContent;

        findByText(container, "button", "保留帧带框预览").click();
        await flushMicrotasks();
        const frameSubTexts = container
          .querySelectorAll(".frame-item-sub")
          .map((el) => el.textContent);
        const frameMetaText = container.querySelector(".frame-meta-line").textContent;
        const targetPills = container
          .querySelector(".target-table-wrap")
          .querySelectorAll(".label-pill")
          .map((p) => ({ text: p.textContent, title: p.title }));

        findByText(container, "button", "复核").click();
        await flushMicrotasks();
        findByText(container, "button", "查看大图").click();
        await flushMicrotasks();

        const headerCard = container.querySelector("section");
        const headerVisibleInDetail = !headerCard.hidden;
        const headerCompactClass = headerCard.classList.contains("fl-ws-header-compact");
        const taskSelectVisibleInDetail = !container.querySelector("#ws-task-select").hidden;
        const headingHiddenInDetail = headerCard.querySelector("h2").hidden;
        const steadyHiddenInDetail = container.querySelector(".fl-steady-bar").hidden;

        ctrl.destroy();
        console.log(JSON.stringify({
          batchCard199,
          batchCard200,
          frameSubTexts,
          frameMetaText,
          targetPills,
          headerVisibleInDetail,
          headerCompactClass,
          taskSelectVisibleInDetail,
          headingHiddenInDetail,
          steadyHiddenInDetail,
        }));
        """
    )
    assert "(99%)" in str(result["batchCard199"])
    assert "(100%)" not in str(result["batchCard199"])
    assert "(100%)" in str(result["batchCard200"])
    subs = result["frameSubTexts"]
    assert isinstance(subs, list) and len(subs) == 2
    assert "待推理" in subs[0] and "PENDING" not in subs[0]
    assert "部分失败" in subs[1] and "PARTIAL_FAILED" not in subs[1]
    meta = str(result["frameMetaText"])
    assert "部分失败" in meta and "PARTIAL_FAILED" not in meta
    assert result["targetPills"] == [
        {"text": "命中", "title": "原值 1"},
        {"text": "未命中", "title": "原值 0"},
        {"text": "未判定", "title": "原值 空"},
    ]
    assert result["headerVisibleInDetail"] is True
    assert result["headerCompactClass"] is True
    assert result["taskSelectVisibleInDetail"] is True
    assert result["headingHiddenInDetail"] is True
    assert result["steadyHiddenInDetail"] is True
    ws_src = (JS_ROOT / "pages" / "workspace.js").read_text(encoding="utf-8")
    assert "onMonitorUpdate: hooks?.onMonitorUpdate" in ws_src
    assert "reviewEntry.onMonitorUpdate(monitor.task_id, monitor)" in ws_src


def test_issues_44_85_97_workspace_export_durability_coverage_race_and_clipboard() -> None:
    """#44, #85, #97: durability 3-state, strict coverage, subset note, race, clipboard."""
    result = _run_node_test(
        r"""
        const { doc } = createMockEnv();
        const container = doc.createElement("div");
        doc.body.appendChild(container);
        const { mount } = await import(`${WEB_JS_DIR}/pages/workspace_export.js`);

        const setNavigatorClipboard = (writeTextFn) => {
          Object.defineProperty(globalThis, "navigator", {
            value: { clipboard: { writeText: writeTextFn } },
            configurable: true,
          });
        };

        const toasts = [];
        const postADef = deferred();
        const reloadATaskDef = deferred();
        const reloadAExportsDef = deferred();
        let taskAGetCount = 0;

        const taskTargets = [
          { target_id: "t1", name: "Car", group_name: "G1" },
          { target_id: "t2", name: "Truck", group_name: "G1" },
        ];
        const taskASummary = {
          task_id: "task_a",
          name: "Task A",
          snapshot: { mode: "DETECTION", targets: taskTargets },
          counts: { frames: { RETAINED: 5 } },
        };
        const historySeed = [
          {
            export_id: "exp_confirmed",
            mode: "STRICT_COMPLETE",
            split_mode: "NONE",
            task_mode: "DETECTION",
            frame_count: 5,
            incomplete_frame_count: 0,
            deleted_frame_count: 0,
            exported_target_count: 2,
            durability_confirmed: true,
            export_dir: "/exports/exp_confirmed",
            artifacts: {},
            readme_text: "ok",
          },
          {
            export_id: "exp_unconfirmed_subset",
            mode: "CVAT_PREANNOTATION",
            split_mode: "NONE",
            task_mode: "DETECTION",
            frame_count: 5,
            incomplete_frame_count: 2,
            deleted_frame_count: 0,
            exported_target_count: 1,
            selected_target_ids: ["t1"],
            durability_confirmed: false,
            durability_warning: "父目录 fsync 返回 EIO",
            export_dir: "/exports/exp_unconfirmed",
            artifacts: {
              incomplete_review_csv: "/exports/exp_unconfirmed/incomplete_review.csv",
            },
            readme_text: "warn",
          },
          {
            export_id: "exp_legacy_missing_cov",
            mode: "CVAT_PREANNOTATION",
            split_mode: "NONE",
            task_mode: "DETECTION",
            frame_count: 5,
            deleted_frame_count: 0,
            exported_target_count: 2,
            durability_confirmed: null,
            export_dir: "/exports/exp_legacy",
            artifacts: {},
            readme_text: "legacy",
          },
          {
            export_id: "exp_oob_cov",
            mode: "CVAT_PREANNOTATION",
            split_mode: "NONE",
            task_mode: "DETECTION",
            frame_count: 5,
            incomplete_frame_count: 9,
            deleted_frame_count: 0,
            exported_target_count: 2,
            durability_confirmed: true,
            export_dir: "/exports/exp_oob",
            artifacts: {},
            readme_text: "oob",
          },
        ];

        const ctrl = mount(container, {
          apiFetch: async (url, opts) => {
            if (url === "/api/tasks/task_a") {
              taskAGetCount += 1;
              if (taskAGetCount === 2) return reloadATaskDef.promise;
              return taskASummary;
            }
            if (url === "/api/tasks/task_a/exports" && opts?.method === "POST") {
              return postADef.promise;
            }
            if (url === "/api/tasks/task_a/exports") {
              if (taskAGetCount === 2) return reloadAExportsDef.promise;
              return { items: historySeed };
            }
            if (url === "/api/tasks/task_b") {
              return {
                task_id: "task_b",
                name: "Task B",
                snapshot: { mode: "DETECTION", targets: taskTargets },
                counts: { frames: { RETAINED: 2 } },
              };
            }
            if (url === "/api/tasks/task_b/exports") return { items: [] };
            return {};
          },
          openReviewTab() {},
          showToast: (msg, type) => toasts.push({ msg, type }),
        });

        await ctrl.onActivate("task_a");
        const getViewButtons = () =>
          container
            .querySelector("tbody")
            .querySelectorAll("button")
            .filter((b) => b.textContent === "查看详情" || b.textContent === "当前查看");

        const confirmedText = container.querySelector(".fl-export-status-strip").textContent;

        getViewButtons()[1].click();
        const unconfirmedText = container.querySelector(".fl-export-status-strip").textContent;
        const incBtn = findByText(container, "button", "复制复核清单");
        setNavigatorClipboard(async () => {});
        incBtn.click();
        await flushMicrotasks();
        const incBtnFlashed = incBtn.textContent === "已复制";

        setNavigatorClipboard(async () => {
          throw new Error("denied");
        });
        findByText(container, "button", "复制导出目录路径").click();
        await flushMicrotasks();
        const clipFailWarnToast = toasts.find(
          (t) => t.type === "warning" && t.msg.includes("自动复制失败")
        );

        getViewButtons()[2].click();
        const legacyText = container.querySelector(".fl-export-status-strip").textContent;
        const legacyStatCov = container.querySelectorAll(".fl-stat-value")[1].textContent;

        getViewButtons()[3].click();
        const oobText = container.querySelector(".fl-export-status-strip").textContent;
        const historyTableText = container.querySelector("tbody").textContent;

        // #97 Race: export on A -> switch to B -> switch back to A -> POST resolves before GET
        const exportBtn = findByText(container, "button", "开始联合快照导出");
        exportBtn.click();
        await ctrl.onActivate("task_b");
        const reloadAPromise = ctrl.onActivate("task_a");
        await flushMicrotasks();

        postADef.resolve({
          export_id: "exp_new_race",
          mode: "CVAT_PREANNOTATION",
          split_mode: "NONE",
          task_mode: "DETECTION",
          frame_count: 5,
          incomplete_frame_count: 0,
          deleted_frame_count: 0,
          exported_target_count: 2,
          durability_confirmed: true,
          export_dir: "/exports/exp_new_race",
          artifacts: {},
          readme_text: "new",
        });
        await flushMicrotasks();

        reloadATaskDef.resolve(taskASummary);
        reloadAExportsDef.resolve({ items: historySeed });
        await reloadAPromise;
        await flushMicrotasks();

        const tbodyTextAfterRace = container.querySelector("tbody").textContent;
        const exportBtnEnabledAfterRace = !exportBtn.disabled;
        const historyHasNewExportAfterRace = tbodyTextAfterRace.includes("exp_new_race");
        const historyRowCountAfterRace = container
          .querySelector("tbody")
          .querySelectorAll("tr").length;

        ctrl.destroy();
        console.log(JSON.stringify({
          confirmedHasOk: confirmedText.includes("落盘持久化：已确认"),
          unconfirmedHasWarn:
            unconfirmedText.includes("落盘持久化：未确认") &&
            unconfirmedText.includes("父目录 fsync 返回 EIO"),
          subsetHasScopeNote:
            unconfirmedText.includes("仅针对所选导出子集") &&
            unconfirmedText.includes("任务全目标口径"),
          incBtnFlashed,
          gotClipFailWarnToast: Boolean(clipFailWarnToast),
          legacyHasUnknownDur: legacyText.includes("旧记录/未知"),
          legacyHasUnknownCov:
            legacyText.includes("覆盖统计未知") &&
            !legacyText.includes("全部达到目标与视图全覆盖"),
          legacyStatCov,
          oobHasUnknownCov:
            oobText.includes("覆盖统计未知") &&
            !oobText.includes("全部达到目标与视图全覆盖"),
          historyHasUnknownCov: historyTableText.includes("5 / 未知 / 0"),
          historyHasDurabilityWarn: historyTableText.includes("父目录 fsync 返回 EIO"),
          exportBtnEnabledAfterRace,
          historyHasNewExportAfterRace,
          historyRowCountAfterRace,
        }));
        """
    )
    assert result["confirmedHasOk"] is True
    assert result["unconfirmedHasWarn"] is True
    assert result["subsetHasScopeNote"] is True
    assert result["incBtnFlashed"] is True
    assert result["gotClipFailWarnToast"] is True
    assert result["legacyHasUnknownDur"] is True
    assert result["legacyHasUnknownCov"] is True
    assert result["legacyStatCov"] == "未知"
    assert result["oobHasUnknownCov"] is True
    assert result["historyHasUnknownCov"] is True
    assert result["historyHasDurabilityWarn"] is True
    assert result["exportBtnEnabledAfterRace"] is True
    assert result["historyHasNewExportAfterRace"] is True
    assert result["historyRowCountAfterRace"] == 5
