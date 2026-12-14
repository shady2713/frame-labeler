"""Regression tests for pragmatic high-value LAN defects from Codex 6.3-astra audit."""

from __future__ import annotations

import errno
import importlib.util
import os
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from frame_labeler import SERVICE_NAME
from frame_labeler.api.app import create_app
from frame_labeler.config import Config, utc_now
from frame_labeler.db.connection import Database
from frame_labeler.db.migrations import migrate
from frame_labeler.media.filters import BlankFilterResult, DedupMatch
from frame_labeler.scheduler.engine import TaskEngine
from frame_labeler.scheduler.recovery import recover_startup

_FRONTEND_HELPER_PATH = Path(__file__).with_name("test_audit_fixes_frontend.py")
_SPEC = importlib.util.spec_from_file_location("_audit_fe_helper2", _FRONTEND_HELPER_PATH)
assert _SPEC and _SPEC.loader
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)
_run_node_test = _MOD._run_node_test

REPO_ROOT = Path(__file__).resolve().parents[2]
CSRF_HEADERS = {
    "Origin": "http://testserver",
    "X-Requested-With": SERVICE_NAME,
}


def test_config_and_launcher_reject_home_and_root_data_dir(tmp_path: Path) -> None:
    """S01-002 / S10-001: DATA_DIR cannot be filesystem root or $HOME."""
    with pytest.raises(ValueError, match="DATA_DIR"):
        Config(data_dir=Path.home()).prepare_directories()
    with pytest.raises(ValueError, match="DATA_DIR"):
        Config(data_dir=Path("/")).prepare_directories()

    launcher = REPO_ROOT / "scripts" / "launch_frame_labeler.sh"
    res = subprocess.run(
        ["bash", str(launcher)],
        env={
            **os.environ,
            "LAUNCHER_ENV_FILE": str(tmp_path / "missing.env"),
            "FRAME_LABELER_NO_BROWSER": "1",
            "DATA_DIR": "~",
            "DISPLAY": "",
            "WAYLAND_DISPLAY": "",
        },
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert res.returncode != 0
    assert "家目录" in (res.stderr + res.stdout)


def test_recovery_protects_historical_frames_on_fresh_empty_db(tmp_path: Path) -> None:
    """S01-001 / S03-001: Missing/fresh empty DB must not wipe pre-existing frames."""
    data_dir = tmp_path / "data"
    config = Config(data_dir=data_dir)
    config.prepare_directories()
    old_task_dir = config.frames_dir / "old-task"
    old_task_dir.mkdir(parents=True, exist_ok=True)
    old_frame = old_task_dir / "keep.jpg"
    Image.new("RGB", (32, 32), "blue").save(old_frame)

    assert not config.database_path.exists()
    with TestClient(create_app(config)):
        pass
    assert old_frame.exists()


def test_recovery_protects_restored_missing_frame_and_transient_io(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S03-002 / S03-003: Transient I/O is not MISSING_FILE; restored valid JPEG survives."""
    config = Config(data_dir=tmp_path / "data")
    config.prepare_directories()
    db = Database(config.database_path)
    migrate(db)
    now = utc_now()
    with db.write_tx() as conn:
        conn.execute(
            """
            INSERT INTO tasks (
                task_id, name, status, snapshot_json, endpoint_ids_json, created_at, updated_at
            ) VALUES ('t1', 'T1', 'COMPLETED', '{}', '[]', ?, ?)
            """,
            (now, now),
        )
        conn.execute(
            """
            INSERT INTO videos (
                video_id, task_id, sort_order, source_path, status, created_at, updated_at
            ) VALUES ('v1', 't1', 0, '/videos/a.mp4', 'DONE', ?, ?)
            """,
            (now, now),
        )
        conn.execute(
            """
            INSERT INTO frames (
                frame_id, task_id, video_id, frame_index_in_video, target_t_ms,
                file_name, preprocess_status, created_at, updated_at
            ) VALUES
                (1, 't1', 'v1', 0, 0, 'transient.jpg', 'RETAINED', ?, ?),
                (2, 't1', 'v1', 1, 1000, 'restored.jpg', 'MISSING_FILE', ?, ?)
            """,
            (now, now, now, now),
        )

    tdir = config.frames_dir / "t1"
    tdir.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (32, 32), "green").save(tdir / "transient.jpg")
    Image.new("RGB", (32, 32), "red").save(tdir / "restored.jpg")

    real_open = Image.open

    def _flaky_open(path, *args, **kwargs):  # type: ignore[no-untyped-def]
        if Path(path).name == "transient.jpg":
            raise OSError(errno.EIO, "transient disk read error")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(Image, "open", _flaky_open)
    try:
        report = recover_startup(config, db, db_existed_before_startup=True)
    finally:
        db.close()

    assert report.missing_frames == 0
    assert (tdir / "restored.jpg").exists()
    assert (tdir / "transient.jpg").exists()


def test_settings_rejects_managed_data_dir_in_video_roots(tmp_path: Path) -> None:
    """S02-001: allowed_video_roots cannot overlap DATA_DIR or managed cleanup subdirs."""
    config = Config(data_dir=tmp_path / "app_data")
    with TestClient(create_app(config)) as client:
        for forbidden in (
            str(config.data_dir),
            str(config.tmp_dir),
            str(config.frames_dir),
            str(config.frames_dir / "sub"),
        ):
            res = client.put(
                "/api/settings",
                headers=CSRF_HEADERS,
                json={"allowed_video_roots": [forbidden]},
            )
            assert res.status_code == 422


def test_playground_allows_min_box_px_zero(tmp_path: Path) -> None:
    """S06-001: Setting min_box_px=0 in global settings must not break Playground."""
    config = Config(data_dir=tmp_path / "data")
    with TestClient(create_app(config)) as client:
        put_res = client.put(
            "/api/settings",
            headers=CSRF_HEADERS,
            json={"inference_defaults": {"min_box_px": 0}},
        )
        assert put_res.status_code == 200
        assert put_res.json()["inference_defaults"]["min_box_px"] == 0

        img_path = tmp_path / "tiny.jpg"
        Image.new("RGB", (64, 64), "white").save(img_path)
        with img_path.open("rb") as fh:
            up_res = client.post(
                "/api/playground/upload",
                headers=CSRF_HEADERS,
                files={"file": ("tiny.jpg", fh, "image/jpeg")},
            )
        assert up_res.status_code == 200
        sid = up_res.json()["session_id"]

        ep_res = client.post(
            "/api/endpoints",
            headers=CSRF_HEADERS,
            json={
                "name": "LocalNode",
                "base_url": "http://127.0.0.1:9999/v1",
                "model": "m",
                "mode": "DETECTION",
                "parser_profile": "json_bbox",
                "max_concurrency": 1,
                "timeout_sec": 5,
                "max_image_edge": 0,
                "enabled": True,
            },
        )
        assert ep_res.status_code == 201
        eid = ep_res.json()["endpoint_id"]

        run_res = client.post(
            "/api/playground/run",
            headers=CSRF_HEADERS,
            json={
                "session_id": sid,
                "endpoint_ids": [eid],
                "mode": "TARGET_SIMULATION",
                "targets": ["叉车"],
                "tile_mode": "FULL",
                "tile_overlap": 0.15,
                "coord_space": "normalized",
                "guardrails": {"min_box_px": 0},
            },
        )
        # Must NOT fail with 400 validation error for min_box_px=0
        assert run_res.status_code == 200


def test_endpoint_put_expected_config_version_cas(tmp_path: Path) -> None:
    """S07-001: Stale expected_config_version returns 409 and preserves updated key."""
    config = Config(data_dir=tmp_path / "data")
    with TestClient(create_app(config)) as client:
        created = client.post(
            "/api/endpoints",
            headers=CSRF_HEADERS,
            json={
                "name": "NodeA",
                "base_url": "http://127.0.0.1:8001/v1",
                "api_key": "sk-v1",
                "model": "m",
                "mode": "DETECTION",
                "parser_profile": "json_bbox",
                "max_concurrency": 2,
                "timeout_sec": 30,
                "max_image_edge": 0,
                "enabled": True,
            },
        )
        assert created.status_code == 201
        ep = created.json()
        eid = ep["endpoint_id"]
        assert ep["config_version"] == 1

        # Operator 2 updates URL + key -> config_version becomes 2
        upd2 = client.put(
            f"/api/endpoints/{eid}",
            headers=CSRF_HEADERS,
            json={
                "base_url": "http://127.0.0.1:8002/v1",
                "api_key": "sk-v2",
                "expected_config_version": 1,
            },
        )
        assert upd2.status_code == 200
        assert upd2.json()["config_version"] == 2
        assert upd2.json()["has_api_key"] is True

        # Stale tab (v1) tries to rename while sending old base_url -> blocked with 409!
        stale = client.put(
            f"/api/endpoints/{eid}",
            headers=CSRF_HEADERS,
            json={
                "name": "NodeA-Renamed",
                "base_url": "http://127.0.0.1:8001/v1",
                "expected_config_version": 1,
            },
        )
        assert stale.status_code == 409
        after = client.get("/api/endpoints").json()["items"][0]
        assert after["has_api_key"] is True
        assert after["base_url"] == "http://127.0.0.1:8002/v1"


def test_targets_csv_empty_archived_cell_preserves_archived_state(tmp_path: Path) -> None:
    """S02-074: Empty archived cell in CSV update does not accidentally unarchive target."""
    config = Config(data_dir=tmp_path / "data")
    with TestClient(create_app(config)) as client:
        r = client.post(
            "/api/targets",
            headers=CSRF_HEADERS,
            json={"name": "旧设备", "group_name": "机械", "description": "line1\nline2"},
        )
        assert r.status_code == 201
        tid = r.json()["target_id"]
        assert (
            client.put(
                f"/api/targets/{tid}",
                headers=CSRF_HEADERS,
                json={"archived": True},
            ).status_code
            == 200
        )

        imp = client.post(
            "/api/targets/import",
            headers=CSRF_HEADERS,
            json={
                "content": "name,group_name,description,archived\n旧设备,新分组,更新说明,\n",
                "format": "csv",
                "conflict_strategy": "update",
                "dry_run": False,
            },
        )
        assert imp.status_code == 200
        assert imp.json()["committed"] is True

        listed = client.get("/api/targets?include_archived=true").json()["items"]
        item = next(x for x in listed if x["target_id"] == tid)
        assert item["group_name"] == "新分组"
        assert item["archived"] is True


def test_commit_duplicate_frame_handles_deleted_global_ref_cleanly(tmp_path: Path) -> None:
    """S04-003: Deleting a historical task referenced by global dedup never triggers FK crash."""
    config = Config(data_dir=tmp_path / "data")
    config.prepare_directories()
    db = Database(config.database_path)
    migrate(db)
    now = utc_now()
    try:
        with db.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO tasks (
                    task_id, name, status, snapshot_json, endpoint_ids_json, created_at, updated_at
                ) VALUES ('t2', 'T2', 'PREPROCESSING', '{}', '[]', ?, ?)
                """,
                (now, now),
            )
            conn.execute(
                """
                INSERT INTO videos (
                    video_id, task_id, sort_order, source_path, status, created_at, updated_at
                ) VALUES ('v2', 't2', 0, '/videos/b.mp4', 'EXTRACTING', ?, ?)
                """,
                (now, now),
            )
            conn.execute(
                """
                INSERT INTO frames (
                    frame_id, task_id, video_id, frame_index_in_video, target_t_ms,
                    file_name, preprocess_status, created_at, updated_at
                ) VALUES (10, 't2', 'v2', 0, 0, 'f10.jpg', 'PENDING', ?, ?)
                """,
                (now, now),
            )

        engine = TaskEngine(config=config, database=db)
        committed = engine._commit_duplicate_frame(
            frame_id=10,
            width=640,
            height=360,
            actual_pts_ms=0,
            blank_result=BlankFilterResult(
                is_blank=False,
                reasons=(),
                luma_mean=120.0,
                luma_std=40.0,
                luma_range=180.0,
                max_block_std=35.0,
                version="blank-v1",
            ),
            dhash="0123456789abcdef",
            match=DedupMatch(
                duplicate_of=999999,
                duplicate_of_file_name="deleted_old.jpg",
                distance=0,
                version="dhash64-v1",
            ),
        )
        assert committed is False
    finally:
        db.close()


def test_frontend_pragmatic_state_fixes() -> None:
    """Verify Cluster C frontend state fixes across settings, targets, playground & export."""
    result = _run_node_test(
        r"""
        const { doc } = createMockEnv();
        const ElProto = Object.getPrototypeOf(doc.createElement("div"));
        const origSetAttr = ElProto.setAttribute;
        ElProto.setAttribute = function (k, v) {
          origSetAttr.call(this, k, v);
          if (k === "hidden") this.hidden = true;
          if (k.startsWith("data-")) {
            const camel = k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
            this.dataset[camel] = String(v);
          }
        };
        ElProto.append = function (...nodes) {
          for (const n of nodes) {
            if (typeof n === "string") this.appendChild(doc.createTextNode(n));
            else if (n && n.tagName === "#FRAGMENT") {
              for (const ch of [...n.children]) this.appendChild(ch);
            } else if (n) this.appendChild(n);
          }
        };
        const origReplace = ElProto.replaceChildren;
        ElProto.replaceChildren = function (...nodes) {
          const expanded = [];
          for (const n of nodes) {
            if (n && n.tagName === "#FRAGMENT") expanded.push(...n.children);
            else expanded.push(n);
          }
          return origReplace.call(this, ...expanded);
        };
        ElProto.closest = function (sel) {
          let cur = this;
          while (cur) {
            if (cur.tagName === "BUTTON") {
              if (sel === "button[data-action]" && cur.getAttribute("data-action")) return cur;
              if (sel === "button[data-group]" && cur.getAttribute("data-group") !== null) {
                return cur;
              }
              if (sel === "button[data-status-view]" && cur.getAttribute("data-status-view")) {
                return cur;
              }
            }
            cur = cur.parentNode;
          }
          return null;
        };
        doc.createDocumentFragment = () => {
          const f = doc.createElement("div");
          f.tagName = "#FRAGMENT";
          return f;
        };

        // 1. Settings: shutdown_retryable keeps retry button enabled
        const setEl = doc.createElement("div");
        doc.body.appendChild(setEl);
        const { mount: mountSet } = await import(`${WEB_JS_DIR}/pages/settings.js`);
        const setCtrl = mountSet(setEl, {
          apiFetch: async (url) => {
            if (url === "/api/system/status") {
              return {
                pid: 42,
                status: "shutting_down",
                shutdown_retryable: true,
                host: "127.0.0.1",
                port: 8765,
                disk_free_gb: 20,
                data_dir: "/d",
              };
            }
            if (url === "/api/settings") {
              return {
                allowed_video_roots: [],
                min_free_disk_gb: 10,
                default_frame_interval_sec: 2,
                blank_filter: { enabled: true, preset: "standard" },
                dedup: { enabled: true, scope: "TASK", max_hamming: 6 },
                inference_defaults: { batch_size: 8, tile_mode: "FULL" },
              };
            }
            if (url.startsWith("/api/endpoints")) return { items: [] };
            if (url.startsWith("/api/fs/browse")) return { roots: [], entries: [] };
            return {};
          },
          showToast() {},
        });
        await flushMicrotasks();
        const retryShutdownBtn = findByText(setEl, "button", "重试停止服务");
        const retryShutdownEnabled = Boolean(retryShutdownBtn && !retryShutdownBtn.disabled);
        setCtrl.destroy();

        // 2. Targets: textarea for multiline description + second archive keeps restore enabled
        const tgEl = doc.createElement("div");
        doc.body.appendChild(tgEl);
        const { mount: mountTg } = await import(`${WEB_JS_DIR}/pages/targets.js`);
        const itemsState = [
          { target_id: "t1", name: "叉车", group_name: "G", description: "a\nb", archived: false },
          { target_id: "t2", name: "吊车", group_name: "G", description: "c", archived: false },
        ];
        const tgCtrl = mountTg(tgEl, {
          apiFetch: async (url, opts) => {
            if (url.startsWith("/api/targets/") && opts?.method === "PUT") {
              const id = url.split("/").pop();
              const it = itemsState.find((x) => x.target_id === id);
              it.archived = JSON.parse(opts.body).archived;
              return it;
            }
            if (url.startsWith("/api/targets")) return { items: itemsState, groups: [] };
            return {};
          },
          toast: { showToast() {} },
        });
        await flushMicrotasks();
        const hasDescTextarea = tgEl
          .querySelectorAll("textarea")
          .some((t) => String(t.id || "").endsWith("-desc"));
        // Archive first -> restore -> archive second -> check undo button enabled!
        let archBtn = tgEl
          .querySelectorAll("button")
          .find((b) => b.getAttribute("data-action") === "toggle-archive");
        tgEl.querySelector("tbody").dispatchEvent({ type: "click", target: archBtn });
        await flushMicrotasks();
        const undoBtn = findByText(tgEl, "button", "立即恢复");
        undoBtn.click();
        await flushMicrotasks();
        archBtn = tgEl
          .querySelectorAll("button")
          .find((b) => b.getAttribute("data-action") === "toggle-archive");
        tgEl.querySelector("tbody").dispatchEvent({ type: "click", target: archBtn });
        await flushMicrotasks();
        const secondArchiveUndoEnabled = !undoBtn.disabled;
        tgCtrl.destroy();

        // 3. Playground: CLASSIFICATION positive renders hit count instead of 零命中
        const pgEl = doc.createElement("div");
        doc.body.appendChild(pgEl);
        const { mount: mountPg } = await import(`${WEB_JS_DIR}/pages/playground.js`);
        const pgCtrl = mountPg(pgEl, {
          apiFetch: async (url) => {
            if (url === "/api/endpoints") {
              return {
                items: [
                  {
                    endpoint_id: "cls1",
                    name: "ClsNode",
                    mode: "CLASSIFICATION",
                    model: "m",
                    parser_profile: "json_cls",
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
                session_id: "s1",
                media_type: "IMAGE",
                original_filename: "a.jpg",
                frame_count: 1,
                size_bytes: 100,
                frames: [
                  {
                    frame_index: 0,
                    file_name: "frame_000.jpg",
                    width: 640,
                    height: 360,
                    image_url: "/img",
                  },
                ],
              };
            }
            if (url === "/api/playground/run") {
              return {
                mode: "TARGET_SIMULATION",
                tile_mode: "FULL",
                frames: [
                  { file_name: "frame_000.jpg", width: 640, height: 360, image_url: "/img" },
                ],
                results: [
                  {
                    endpoint_id: "cls1",
                    endpoint_name: "ClsNode",
                    ok: true,
                    model: "m",
                    mode: "CLASSIFICATION",
                    parser_profile: "json_cls",
                    frames: [
                      {
                        file_name: "frame_000.jpg",
                        ok: true,
                        width: 640,
                        height: 360,
                        image_url: "/img",
                        latency_ms: 15,
                        detections: [],
                        valid_detections: [],
                        judgments: [{ target_name: "叉车", status: "PRESENT" }],
                        raw_text: '{"叉车": true}',
                      },
                    ],
                  },
                ],
              };
            }
            return {};
          },
          showToast() {},
        });
        await flushMicrotasks();
        const pgFile = pgEl.querySelectorAll("input").find((i) => i.type === "file");
        pgFile.files = [{ name: "a.jpg" }];
        pgFile.dispatchEvent({ type: "change" });
        findByText(pgEl, "button", "上传素材").click();
        await flushMicrotasks();
        const epCb = pgEl.querySelector(".pg-endpoint-card").querySelector("input");
        epCb.checked = true;
        epCb.dispatchEvent({ type: "change" });
        pgEl
          .querySelectorAll("textarea")
          .find((t) => t.placeholder.includes("测试目标词")).value = "叉车";
        findByText(pgEl, "button", "开始测试").click();
        await flushMicrotasks();
        const clsShowsHitNotZero =
          pgEl.textContent.includes("命中 1 类") && !pgEl.textContent.includes("零命中");
        pgCtrl.destroy();

        // 4. Export: invalid incomplete_frame_count shows warning & README.txt listed
        const expEl = doc.createElement("div");
        doc.body.appendChild(expEl);
        const { mount: mountExp } = await import(`${WEB_JS_DIR}/pages/workspace_export.js`);
        const expCtrl = mountExp(expEl, {
          apiFetch: async (url) => {
            if (url === "/api/tasks/t1") {
              return {
                task_id: "t1",
                name: "T1",
                snapshot: { mode: "DETECTION", targets: [] },
                counts: { frames: { RETAINED: 1 } },
              };
            }
            if (url === "/api/tasks/t1/exports") {
              return {
                items: [
                  {
                    export_id: "e1",
                    mode: "CVAT_PREANNOTATION",
                    split_mode: "NONE",
                    task_mode: "DETECTION",
                    frame_count: 1,
                    incomplete_frame_count: "bad",
                    export_dir: "/d/e1",
                    artifacts: { readme_txt: "/d/e1/README.txt" },
                    readme_text: "hello",
                  },
                ],
              };
            }
            return {};
          },
          showToast() {},
        });
        await expCtrl.onActivate("t1", null);
        const expShowsInvalidCov = expEl.textContent.includes("覆盖统计异常");
        const expHasReadmeArtifact = expEl.textContent.includes("README.txt");
        expCtrl.destroy();

        console.log(JSON.stringify({
          retryShutdownEnabled,
          hasDescTextarea,
          secondArchiveUndoEnabled,
          clsShowsHitNotZero,
          expShowsInvalidCov,
          expHasReadmeArtifact,
        }));
        """
    )
    assert result["retryShutdownEnabled"] is True
    assert result["hasDescTextarea"] is True
    assert result["secondArchiveUndoEnabled"] is True
    assert result["clsShowsHitNotZero"] is True
    assert result["expShowsInvalidCov"] is True
    assert result["expHasReadmeArtifact"] is True
