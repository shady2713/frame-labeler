"""Unit tests for Playground Video+BBox Studio helpers and sustainable UX upgrades."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

WEB_JS_DIR = Path(__file__).resolve().parents[2] / "src" / "frame_labeler" / "web" / "js"


def _run_node(script: str) -> dict:
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip())


def test_playground_video_sync_helpers_and_bbox_filter() -> None:
    pg_path = json.dumps(str(WEB_JS_DIR / "pages" / "playground.js"))
    bv_path = json.dumps(str(WEB_JS_DIR / "components" / "bbox_viewer.js"))
    res = _run_node(
        f"""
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
          createElementNS(_ns, tag) {{ return new MockEl(tag); }},
          createElement(tag) {{ return new MockEl(tag); }},
        }};

        const {{ findActiveVideoFrame, formatVideoTime }} = await import({pg_path});
        const {{ renderBboxOverlayIntoSvg }} = await import({bv_path});

        const frames = [
          {{ file_name: "frame_000.jpg", frame_index: 0, actual_pts_ms: 1000 }},
          {{ file_name: "frame_001.jpg", frame_index: 1, actual_pts_ms: 3000 }},
          {{ file_name: "frame_002.jpg", frame_index: 2, actual_pts_ms: 5000 }},
        ];

        const emptyMatch = findActiveVideoFrame([], 500);
        const startMatch = findActiveVideoFrame(frames, 0);
        const beforeMid = findActiveVideoFrame(frames, 1999);
        const atMid = findActiveVideoFrame(frames, 2000);
        const nearEnd = findActiveVideoFrame(frames, 8200);
        const fallbackFrames = [
          {{ file_name: "a.jpg", frame_index: 0, target_t_ms: 500 }},
          {{ file_name: "b.jpg", frame_index: 1, target_t_ms: 2500 }},
        ];
        const fallbackMatch = findActiveVideoFrame(fallbackFrames, 2000);

        const svg = new MockEl("svg");
        const dets = [
          {{
            target_id: "t1", target_name: "car",
            x: 10, y: 10, w: 50, h: 40,
            filtered_reason: null, suppressed_by: null,
          }},
          {{
            target_id: "t2", target_name: "truck",
            x: 100, y: 50, w: 80, h: 60,
            filtered_reason: null, suppressed_by: null,
          }},
          {{
            target_id: "t2", target_name: "truck",
            x: 200, y: 60, w: 80, h: 60,
            filtered_reason: "TOO_SMALL", suppressed_by: null,
          }},
        ];
        renderBboxOverlayIntoSvg(svg, 640, 360, dets, {{ showFiltered: true }});
        const allCount = svg.children.length;
        renderBboxOverlayIntoSvg(svg, 640, 360, dets, {{
          showFiltered: true,
          onlyTargetId: "t2",
        }});
        const onlyT2WithFiltered = svg.children.length;
        renderBboxOverlayIntoSvg(svg, 640, 360, dets, {{
          showFiltered: false,
          onlyTargetId: "t2",
        }});
        const onlyT2Valid = svg.children.length;

        console.log(JSON.stringify({{
          emptyMatch,
          startName: startMatch?.frame?.file_name,
          beforeMidName: beforeMid?.frame?.file_name,
          atMidName: atMid?.frame?.file_name,
          nearEndName: nearEnd?.frame?.file_name,
          fallbackName: fallbackMatch?.frame?.file_name,
          timeZero: formatVideoTime(0),
          timeMid: formatVideoTime(63.45),
          timeInvalid: formatVideoTime(-5),
          allCount,
          onlyT2WithFiltered,
          onlyT2Valid,
        }}));
        """
    )

    assert res["emptyMatch"] is None
    assert res["startName"] == "frame_000.jpg"
    assert res["beforeMidName"] == "frame_000.jpg"
    assert res["atMidName"] == "frame_001.jpg"
    assert res["nearEndName"] == "frame_002.jpg"
    assert res["fallbackName"] == "b.jpg"
    assert res["timeZero"] == "00:00.0"
    assert res["timeMid"] == "01:03.5"
    assert res["timeInvalid"] == "00:00.0"
    assert res["allCount"] == 3
    assert res["onlyT2WithFiltered"] == 2
    assert res["onlyT2Valid"] == 1


def test_playground_auto_upload_and_save_targets_and_workspace_steady_bar() -> None:
    pg_path = json.dumps(str(WEB_JS_DIR / "pages" / "playground.js"))
    ws_path = json.dumps(str(WEB_JS_DIR / "pages" / "workspace.js"))
    res = _run_node(
        f"""
        class NodeEl {{
          constructor(tag) {{
            this.tagName = String(tag).toUpperCase();
            this.children = [];
            this.parentNode = null;
            this.attrs = {{}};
            this.dataset = {{}};
            this.style = {{}};
            this.listeners = new Map();
            this.className = "";
            this.hidden = false;
            this.disabled = false;
            this.checked = false;
            this.value = "";
            this.placeholder = "";
            this.type = "";
            this.id = "";
            this.files = [];
            this._text = "";
            this.classList = {{
              toggle() {{}},
              add() {{}},
              remove() {{}},
              contains() {{ return false; }},
            }};
          }}
          get textContent() {{
            if (this.children.length === 0) return this._text;
            return this.children.map((c) => c.textContent ?? "").join("");
          }}
          set textContent(v) {{
            this.children = [];
            this._text = String(v ?? "");
          }}
          appendChild(child) {{
            if (!child) return child;
            child.parentNode = this;
            this.children.push(child);
            return child;
          }}
          append(...nodes) {{
            for (const n of nodes) {{
              this.appendChild(typeof n === "string" ? {{ textContent: n }} : n);
            }}
          }}
          replaceChildren(...nodes) {{
            this.children = [];
            for (const n of nodes) this.appendChild(n);
          }}
          setAttribute(k, v) {{ this.attrs[k] = String(v); }}
          getAttribute(k) {{ return this.attrs[k] ?? null; }}
          removeAttribute(k) {{ delete this.attrs[k]; }}
          addEventListener(ev, fn) {{
            if (!this.listeners.has(ev)) this.listeners.set(ev, []);
            this.listeners.get(ev).push(fn);
          }}
          dispatchEvent(ev) {{
            for (const fn of this.listeners.get(ev.type) || []) fn(ev);
          }}
          click() {{
            if (this.disabled) return;
            this.dispatchEvent({{ type: "click", stopPropagation() {{}}, preventDefault() {{}} }});
          }}
          querySelectorAll(sel) {{
            const out = [];
            const walk = (n) => {{
              for (const c of n.children || []) {{
                const classes = String(c.className || "").split(/\\s+/);
                if (
                  (sel.startsWith(".") && classes.includes(sel.slice(1))) ||
                  (sel.startsWith("#") && c.id === sel.slice(1)) ||
                  c.tagName === sel.toUpperCase()
                ) {{
                  out.push(c);
                }}
                walk(c);
              }}
            }};
            walk(this);
            return out;
          }}
          querySelector(sel) {{ return this.querySelectorAll(sel)[0] || null; }}
        }}

        const head = new NodeEl("head");
        const body = new NodeEl("body");
        globalThis.document = {{
          head,
          body,
          documentElement: body,
          activeElement: null,
          createElement: (t) => new NodeEl(t),
          createElementNS: (_ns, t) => new NodeEl(t),
          createTextNode: (t) => ({{ textContent: String(t) }}),
          getElementById: (id) => head.querySelector("#" + id) || body.querySelector("#" + id),
        }};
        globalThis.window = {{
          innerWidth: 1440,
          setTimeout: () => 1,
          clearTimeout: () => {{}},
          addEventListener: () => {{}},
          removeEventListener: () => {{}},
        }};
        globalThis.FormData = class FormData {{
          constructor() {{ this.entries = []; }}
          append(k, v) {{ this.entries.push([k, v]); }}
        }};

        const flush = async () => {{
          for (let i = 0; i < 8; i += 1) await Promise.resolve();
        }};
        const findBtn = (root, text) =>
          root.querySelectorAll("button").find((b) => b.textContent.trim() === text);

        // 1. Playground 1-click auto-upload + save custom targets to library
        const calls = [];
        const targetsDb = [{{ target_id: "t1", name: "car", group_name: "交通", archived: false }}];
        const pgEl = new NodeEl("div");
        body.appendChild(pgEl);
        const {{ mount: mountPg }} = await import({pg_path});
        const pgCtrl = mountPg(pgEl, {{
          apiFetch: async (url, opts = {{}}) => {{
            calls.push({{ url, method: opts.method || "GET", body: opts.body || null }});
            if (url === "/api/endpoints") {{
              return {{
                items: [{{
                  endpoint_id: "ep1",
                  name: "N1",
                  model: "m",
                  mode: "DETECTION",
                  parser_profile: "wevisone_token",
                  enabled: true,
                  archived: false,
                  max_concurrency: 2,
                }}],
              }};
            }}
            if (url === "/api/targets" && (!opts.method || opts.method === "GET")) {{
              return {{ items: [...targetsDb] }};
            }}
            if (url === "/api/targets" && opts.method === "POST") {{
              const payload = JSON.parse(opts.body);
              const item = {{
                target_id: "t_new_" + targetsDb.length,
                name: payload.name,
                group_name: payload.group_name,
                archived: false,
              }};
              targetsDb.push(item);
              return item;
            }}
            if (url === "/api/playground/upload") {{
              return {{
                session_id: "pg_auto",
                media_type: "VIDEO",
                original_filename: "drone.mp4",
                frame_count: 2,
                size_bytes: 1024,
                frames: [
                  {{
                    file_name: "frame_000.jpg",
                    frame_index: 0,
                    width: 640,
                    height: 360,
                    target_t_ms: 1000,
                    actual_pts_ms: 1000,
                    image_url: "/f0",
                  }},
                  {{
                    file_name: "frame_001.jpg",
                    frame_index: 1,
                    width: 640,
                    height: 360,
                    target_t_ms: 3000,
                    actual_pts_ms: 3000,
                    image_url: "/f1",
                  }},
                ],
              }};
            }}
            if (url === "/api/playground/run") {{
              return {{ mode: "TARGET_SIMULATION", tile_mode: "FULL", frames: [], results: [] }};
            }}
            return {{}};
          }},
          showToast() {{}},
        }});
        await flush();

        const fileInp = pgEl.querySelectorAll("input").find((i) => i.type === "file");
        const runBtn = findBtn(pgEl, "开始测试");
        const runDisabledInitially = runBtn.disabled;
        fileInp.files = [{{ name: "drone.mp4", size: 2048 }}];
        fileInp.dispatchEvent({{ type: "change" }});
        const runEnabledAfterFilePick = !runBtn.disabled;

        const kwArea = pgEl
          .querySelectorAll("textarea")
          .find((t) => t.placeholder.includes("测试目标词"));
        kwArea.value = "car, bridge_new";
        kwArea.dispatchEvent({{ type: "input" }});
        findBtn(pgEl, "存入对象库").click();
        await flush();

        // Click 开始测试 directly without clicking 上传素材 -> triggers upload then run
        runBtn.click();
        await flush();
        pgCtrl.destroy();

        const postTargetPayloads = calls
          .filter((c) => c.url === "/api/targets" && c.method === "POST")
          .map((c) => JSON.parse(c.body));
        const uploadAndRunOrder = calls
          .filter((c) => c.url === "/api/playground/upload" || c.url === "/api/playground/run")
          .map((c) => c.url);

        // 2. Workspace steadyBar hidden on review & export, visible on monitor & preview
        const wsEl = new NodeEl("div");
        body.appendChild(wsEl);
        const {{ mount: mountWs }} = await import({ws_path});
        const wsCtrl = mountWs(wsEl, {{
          apiFetch: async (url) => {{
            if (url === "/api/tasks") return {{ items: [] }};
            return {{ items: [], frames: [] }};
          }},
          subscribeEvents: () => () => {{}},
          showToast() {{}},
          confirmDialog: async () => true,
        }});
        await flush();
        const steadyBar = wsEl.querySelector(".fl-steady-bar");
        const steadyOnMonitor = !steadyBar.hidden;
        findBtn(wsEl, "复核").click();
        const steadyOnReview = !steadyBar.hidden;
        findBtn(wsEl, "联合导出").click();
        const steadyOnExport = !steadyBar.hidden;
        findBtn(wsEl, "保留帧带框预览").click();
        const steadyOnPreview = !steadyBar.hidden;
        wsCtrl.destroy();

        console.log(JSON.stringify({{
          runDisabledInitially,
          runEnabledAfterFilePick,
          postTargetPayloads,
          uploadAndRunOrder,
          steadyOnMonitor,
          steadyOnReview,
          steadyOnExport,
          steadyOnPreview,
        }}));
        """
    )

    assert res["runDisabledInitially"] is True
    assert res["runEnabledAfterFilePick"] is True
    assert res["postTargetPayloads"] == [{"name": "bridge_new", "group_name": "测试台收藏"}]
    assert res["uploadAndRunOrder"] == ["/api/playground/upload", "/api/playground/run"]
    assert res["steadyOnMonitor"] is True
    assert res["steadyOnReview"] is False
    assert res["steadyOnExport"] is False
    assert res["steadyOnPreview"] is True
