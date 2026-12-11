"""Targeted regression tests for deep code audit findings (Waves A-D)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from frame_labeler import SERVICE_NAME
from frame_labeler.api.app import create_app
from frame_labeler.api.routes.targets import _parse_import_payload
from frame_labeler.config import Config, utc_now
from frame_labeler.db.connection import Database
from frame_labeler.db.migrations import migrate
from frame_labeler.db.repositories import set_setting
from frame_labeler.export.planner import (
    ExportBox,
    ExportFrame,
    ExportFrameInput,
    ExportJudgment,
    ExportMode,
    ExportOptions,
    ExportPlan,
    ExportTarget,
    ExportVideo,
    JudgmentStatus,
    SplitMode,
    validate_box,
)
from frame_labeler.export.yolo import _read_yolo_yaml, _yaml_quote, write_yolo
from frame_labeler.inference.openai_client import validate_chat_completion_response
from frame_labeler.media.extractor import compute_sample_timestamps_ms, extract_frame_to_tmp
from frame_labeler.media.filters import BlankFilterConfig
from frame_labeler.media.video_probe import (
    VideoProbeError,
    compute_file_fingerprint,
    compute_full_sha256,
)
from frame_labeler.playground.service import (
    PlaygroundValidationError,
    _bake_uploaded_image,
)
from frame_labeler.scheduler.batching import estimate_task_requests
from frame_labeler.scheduler.dispatcher import BatchDispatcher
from frame_labeler.scheduler.recovery import recover_startup
from frame_labeler.security.secrets import SecretStore, normalize_base_url

CSRF_HEADERS = {"Origin": "http://testserver", "X-Requested-With": SERVICE_NAME}
ROOT = Path(__file__).resolve().parents[2]


def _make_sample_mp4(path: Path, duration: float = 2.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=size=160x120:rate=5:duration={duration}",
            "-pix_fmt",
            "yuv420p",
            str(path),
        ],
        check=True,
        capture_output=True,
    )
    return path


def test_a1_csrf_blocks_dns_rebinding_host_on_get_and_post(tmp_path: Path) -> None:
    app = create_app(Config(host="127.0.0.1", port=8765, data_dir=tmp_path / "d1"))
    with TestClient(app) as client:
        # Legitimate loopback Host passes
        assert client.get("/api/health", headers={"Host": "127.0.0.1:8765"}).status_code == 200
        assert client.get("/api/health", headers={"Host": "localhost:8765"}).status_code == 200

        # DNS rebinding Host rejected on BOTH GET and POST even with matching Origin & header
        r_get = client.get("/api/health", headers={"Host": "rebind.attacker.test:8765"})
        assert r_get.status_code == 403
        assert r_get.json()["error_code"] == "FORBIDDEN"

        r_post = client.post(
            "/api/system/shutdown",
            headers={
                "Host": "rebind.attacker.test:8765",
                "Origin": "http://rebind.attacker.test:8765",
                "X-Requested-With": SERVICE_NAME,
            },
        )
        assert r_post.status_code == 403
        assert r_post.json()["error_code"] == "FORBIDDEN"

    # Explicit ALLOWED_HOSTS alias is honored
    app_alias = create_app(
        Config(
            host="127.0.0.1",
            port=8765,
            data_dir=tmp_path / "d2",
            allowed_hosts=("lab-box.local",),
        )
    )
    with TestClient(app_alias) as client:
        assert client.get("/api/health", headers={"Host": "lab-box.local:8765"}).status_code == 200
        assert client.get("/api/health", headers={"Host": "evil.test:8765"}).status_code == 403

    # Wildcard 0.0.0.0 allows numeric LAN IP literals while still rejecting arbitrary domains
    app_lan = create_app(Config(host="0.0.0.0", port=8765, data_dir=tmp_path / "d3"))
    with TestClient(app_lan) as client:
        assert client.get("/api/health", headers={"Host": "192.168.1.50:8765"}).status_code == 200
        r_lan_bad = client.get("/api/health", headers={"Host": "rebind.attacker.test:8765"})
        assert r_lan_bad.status_code == 403


def test_a2_recovery_draft_parallel_detects_truncated_and_keeps_valid_jpegs(tmp_path: Path) -> None:
    cfg = Config(data_dir=tmp_path / "data")
    cfg.prepare_directories()
    db = Database(cfg.database_path)
    migrate(db)
    now = utc_now()
    task_dir = cfg.frames_dir / "task_rec"
    task_dir.mkdir(parents=True)

    valid_names = []
    for idx in range(6):
        fname = f"valid_{idx}.jpg"
        Image.new("RGB", (128, 128), (idx * 30, 80, 120)).save(task_dir / fname, "JPEG")
        valid_names.append(fname)

    trunc_name = "truncated.jpg"
    raw_valid = (task_dir / valid_names[0]).read_bytes()
    (task_dir / trunc_name).write_bytes(raw_valid[: len(raw_valid) // 2])

    with db.write_tx() as conn:
        conn.execute(
            """
            INSERT INTO tasks (
                task_id, name, status, run_epoch, snapshot_json, endpoint_ids_json,
                created_at, updated_at
            )
            VALUES ('task_rec', 't', 'COMPLETED', 1, '{}', '[]', ?, ?)
            """,
            (now, now),
        )
        conn.execute(
            """
            INSERT INTO videos (
                video_id, task_id, sort_order, source_path, status, created_at, updated_at
            )
            VALUES ('vid_1', 'task_rec', 0, '/v.mp4', 'DONE', ?, ?)
            """,
            (now, now),
        )
        for idx, fname in enumerate([*valid_names, trunc_name]):
            conn.execute(
                """
                INSERT INTO frames (
                    task_id, video_id, frame_index_in_video, target_t_ms, file_name,
                    preprocess_status, inference_status, created_at, updated_at
                )
                VALUES ('task_rec', 'vid_1', ?, ?, ?, 'RETAINED', 'COMPLETE', ?, ?)
                """,
                (idx, idx * 1000, fname, now, now),
            )

    report = recover_startup(cfg, db)
    assert report.missing_frames == 1
    with db.read_snapshot() as conn:
        rows = {
            r["file_name"]: r["preprocess_status"]
            for r in conn.execute("SELECT file_name, preprocess_status FROM frames").fetchall()
        }
    for fname in valid_names:
        assert rows[fname] == "RETAINED"
    assert rows[trunc_name] == "MISSING_FILE"
    db.close()


def test_a4_a5_a9_secrets_fail_closed_409_url_controls_and_settings_version(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        normalize_base_url("http://127.0.0.1:8000/v1\x7f")
    with pytest.raises(ValueError):
        normalize_base_url("http://example.com\x80/v1")

    app = create_app(Config(data_dir=tmp_path / "data"))
    with TestClient(app) as client:
        # A9: whitespace-only blank_filter.version / dedup.version rejected with 422
        r_bf = client.put(
            "/api/settings",
            json={"blank_filter": {"version": "   "}},
            headers=CSRF_HEADERS,
        )
        assert r_bf.status_code == 422
        r_dd = client.put(
            "/api/settings",
            json={"dedup": {"version": "\t  "}},
            headers=CSRF_HEADERS,
        )
        assert r_dd.status_code == 422

        # Seed valid endpoint without key, then corrupt secrets.json
        created = client.post(
            "/api/endpoints",
            json={
                "name": "ep-corrupt-check",
                "base_url": "http://127.0.0.1:18000/v1",
                "model": "m",
                "mode": "DETECTION",
            },
            headers=CSRF_HEADERS,
        )
        assert created.status_code == 201
        ep_id = created.json()["endpoint_id"]

        secrets_path = tmp_path / "data" / "secrets.json"
        secrets_path.write_text("{not-valid-json", encoding="utf-8")

        # Update without api_key must fail closed with 409 BEFORE incrementing config_version
        r_put = client.put(
            f"/api/endpoints/{ep_id}",
            json={"model": "m2"},
            headers=CSRF_HEADERS,
        )
        assert r_put.status_code == 409

        # Delete must fail closed with 409 BEFORE deleting endpoint row
        r_del = client.delete(f"/api/endpoints/{ep_id}", headers=CSRF_HEADERS)
        assert r_del.status_code == 409
        assert r_del.json()["error_code"] == "SECRET_BINDING_MISMATCH"

        # Endpoint still exists at config_version=1 and GET /api/endpoints doesn't 500
        r_list = client.get("/api/endpoints")
        assert r_list.status_code == 200
        ep_after = next(item for item in r_list.json()["items"] if item["endpoint_id"] == ep_id)
        assert ep_after["config_version"] == 1
        assert ep_after["model"] == "m"

        # Symlinked secrets.json: has_api_key returns False cleanly (no 500 on GET)
        secrets_path.unlink()
        outside = tmp_path / "outside.json"
        outside.write_text('{"endpoints": {}}', encoding="utf-8")
        secrets_path.symlink_to(outside)
        store = SecretStore(secrets_path)
        assert store.has_api_key(ep_id) is False
        assert client.get("/api/endpoints").status_code == 200
        assert client.delete(f"/api/endpoints/{ep_id}", headers=CSRF_HEADERS).status_code == 409


@pytest.mark.asyncio
async def test_b1_b2_b4_b5_b9_media_and_inference_hardening(tmp_path: Path) -> None:
    # B1: DATA_DIR / parent containing printf pattern %d does not break ffmpeg extraction
    mp4 = _make_sample_mp4(tmp_path / "clip.mp4", duration=2.0)
    pct_dir = tmp_path / "100%done_dir"
    tmp_jpg = pct_dir / "frame.jpg"
    extracted = await extract_frame_to_tmp(
        video_path=mp4,
        stream_index=0,
        target_t_ms=500,
        stream_start_ms=0,
        tmp_jpg_path=tmp_jpg,
    )
    assert tmp_jpg.is_file()
    assert extracted.width == 160 and extracted.height == 120
    assert not (tmp_path / "1001one_dir").exists()

    # B2: compute_file_fingerprint and compute_full_sha256 reject symlinks
    link_mp4 = tmp_path / "link.mp4"
    link_mp4.symlink_to(mp4)
    with pytest.raises(VideoProbeError):
        compute_file_fingerprint(link_mp4)
    with pytest.raises(VideoProbeError):
        compute_full_sha256(link_mp4)

    # B4: huge JSON int raises ValueError (not OverflowError)
    with pytest.raises(ValueError):
        BlankFilterConfig.from_settings({"solid_std_max": 10**400})

    # B5: out-of-range or negative usage tokens discarded to None instead of SQLite OverflowError
    res = validate_chat_completion_response(
        200,
        json.dumps(
            {
                "choices": [{"finish_reason": "stop", "message": {"content": "[]"}}],
                "usage": {"prompt_tokens": 1 << 63, "completion_tokens": -5},
            }
        ),
        latency_ms=10,
    )
    assert res.ok is True
    assert res.prompt_tokens is None
    assert res.completion_tokens is None

    # B9: exact Decimal floor avoids IEEE-754 underflow on 3300ms / 1.1s
    ts = compute_sample_timestamps_ms(3300, 1.1)
    assert len(ts) == 3
    est = estimate_task_requests(
        video_durations_ms=[3300],
        frame_interval_sec=1.1,
        tile_mode="FULL",
        targets=[{"target_id": "t1", "name": "A", "group_name": "G"}],
        batch_size=8,
    )
    assert est["estimated_raw_frames"] == 3


def test_c5_c7_c8_c4_scheduler_and_tasks_hardening(tmp_path: Path) -> None:
    app = create_app(Config(data_dir=tmp_path / "data"))
    video_dir = tmp_path / "videos"
    mp4 = _make_sample_mp4(video_dir / "v.mp4", duration=2.0)

    with TestClient(app) as client:
        db = app.state.database
        now = utc_now()
        with db.write_tx() as conn:
            set_setting(conn, "allowed_video_roots", [str(video_dir)])
            conn.execute(
                """
                INSERT INTO targets (
                    target_id, name, group_name, description, archived, created_at, updated_at
                )
                VALUES ('t_live', '活目标', 'G', '', 0, ?, ?),
                       ('t_arch', '归档目标', 'G', '', 1, ?, ?)
                """,
                (now, now, now, now),
            )
            conn.execute(
                """
                INSERT INTO endpoints (
                    endpoint_id, name, base_url, model, mode, parser_profile,
                    max_concurrency, timeout_sec, max_image_edge, config_version,
                    enabled, archived, created_at, updated_at
                )
                VALUES ('ep_1', 'E1', 'http://127.0.0.1:18000/v1', 'm', 'DETECTION', 'json_bbox',
                        2, 30, 0, 1, 1, 0, ?, ?)
                """,
                (now, now),
            )

        # C7: archived targets rejected on /estimate, POST /api/tasks, and /sample-test
        for path, body in (
            (
                "/api/tasks/estimate",
                {
                    "video_paths": [str(mp4)],
                    "target_ids": ["t_arch"],
                    "frame_interval_sec": 2.0,
                    "tile_mode": "FULL",
                    "batch_size": 8,
                },
            ),
            (
                "/api/tasks",
                {
                    "name": "bad",
                    "video_paths": [str(mp4)],
                    "target_ids": ["t_arch"],
                    "endpoint_ids": ["ep_1"],
                },
            ),
            (
                "/api/tasks/sample-test",
                {
                    "video_paths": [str(mp4)],
                    "target_ids": ["t_arch"],
                    "endpoint_ids": ["ep_1"],
                },
            ),
        ):
            resp = client.post(path, json=body, headers=CSRF_HEADERS)
            assert resp.status_code == 400, f"{path} failed: {resp.text}"
            assert "归档" in resp.json()["message"]

        # Create valid task for C4 SSE shutdown_in_progress 503 test & C5/C8 dispatcher tests
        ok_task = client.post(
            "/api/tasks",
            json={
                "name": "valid",
                "video_paths": [str(mp4)],
                "target_ids": ["t_live"],
                "endpoint_ids": ["ep_1"],
            },
            headers=CSRF_HEADERS,
        )
        assert ok_task.status_code == 201
        tid = ok_task.json()["task_id"]

        # C4: shutdown_in_progress rejects new SSE stream with 503
        app.state.shutdown_in_progress = True
        try:
            r_sse = client.get(f"/api/tasks/{tid}/events")
            assert r_sse.status_code == 503
        finally:
            app.state.shutdown_in_progress = False

        # C8: empty PENDING half-open check does NOT inflate health_epoch
        with db.write_tx() as conn:
            conn.execute(
                "UPDATE tasks SET status = 'RUNNING', run_epoch = 1 WHERE task_id = ?",
                (tid,),
            )
        clock = [100.0]
        dispatcher = BatchDispatcher(db, monotonic_fn=lambda: clock[0])
        ep_snap = {
            "endpoint_id": "ep_1",
            "model": "m",
            "mode": "DETECTION",
            "parser_profile": "json_bbox",
            "max_image_edge": 0,
            "config_version": 1,
        }
        state = dispatcher.get_health_state("ep_1")
        state.cooldown_until = 90.0  # already expired
        epoch_before = state.health_epoch
        for _ in range(5):
            assert dispatcher.acquire_lease(
                task_id=tid, expected_run_epoch=1, endpoint_snapshot=ep_snap
            ) is None
        assert state.health_epoch == epoch_before
        assert state.half_open_in_flight is False

        # C5: half-open probe local MISSING_FILE failure does NOT re-enter cooldown
        with db.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO videos (
                    video_id, task_id, sort_order, source_path, status, created_at, updated_at
                )
                VALUES ('v1', ?, 0, ?, 'DONE', ?, ?)
                """,
                (tid, str(mp4), now, now),
            )
            cur = conn.execute(
                """
                INSERT INTO frames (
                    task_id, video_id, frame_index_in_video, target_t_ms, file_name,
                    preprocess_status, inference_status, created_at, updated_at
                )
                VALUES (?, 'v1', 0, 500, 'f.jpg', 'RETAINED', 'PENDING', ?, ?)
                """,
                (tid, now, now),
            )
            fid = int(cur.lastrowid)
            conn.execute(
                """
                INSERT INTO frame_batches (
                    task_id, frame_id, tile_index, batch_index,
                    target_ids_json, result_revision, status, is_active, created_at, updated_at
                )
                VALUES (?, ?, 0, 0, '["t_live"]', 1, 'PENDING', 1, ?, ?)
                """,
                (tid, fid, now, now),
            )

        lease = dispatcher.acquire_lease(
            task_id=tid, expected_run_epoch=1, endpoint_snapshot=ep_snap
        )
        assert lease is not None and lease.is_half_open_probe is True
        res = dispatcher.commit_failure_or_retry(
            lease,
            error_code="MISSING_FILE",
            error_message="missing local frame",
            max_retries=0,
            record_endpoint_failure=False,
            reenter_cooldown_on_probe=False,
        )
        assert res.applied is True
        assert res.triggered_cooldown is False
        assert state.half_open_in_flight is False
        assert state.cooldown_until == 90.0  # unchanged, not pushed forward by 60s


def test_d1_d2_d3_d4_d5_d6_d7_d9_playground_yolo_targets_review(tmp_path: Path) -> None:
    # D1: 16-bit grayscale PNG preserves contrast (not clipped to 255) & RGBA composites onto white
    img16_path = tmp_path / "thermal16.png"
    img16 = Image.new("I;16", (16, 16), 32768)
    img16.save(img16_path, "PNG")
    out16 = tmp_path / "out16.jpg"
    _bake_uploaded_image(img16_path, out16, max_image_pixels=10_000_000)
    with Image.open(out16) as baked16:
        r, g, b = baked16.getpixel((8, 8))
        assert 115 <= r <= 140 and r == g == b

    rgba_path = tmp_path / "transparent.png"
    Image.new("RGBA", (16, 16), (255, 0, 0, 0)).save(rgba_path, "PNG")
    out_rgba = tmp_path / "out_rgba.jpg"
    _bake_uploaded_image(rgba_path, out_rgba, max_image_pixels=10_000_000)
    with Image.open(out_rgba) as baked_rgba:
        r, g, b = baked_rgba.getpixel((8, 8))
        assert r >= 250 and g >= 250 and b >= 250

    # Disguised BMP renamed to .png rejected by formats allowlist
    fake_png = tmp_path / "fake.png"
    Image.new("RGB", (8, 8), (10, 20, 30)).save(fake_png, "BMP")
    with pytest.raises(PlaygroundValidationError):
        _bake_uploaded_image(fake_png, tmp_path / "out_fake.jpg", max_image_pixels=10_000_000)

    # D2 & D3: YAML illegal chars escaped + 1e-9 box tolerance clamped in YOLO
    quoted = _yaml_quote("a\x7fb\x80c\u2028d\ufffee")
    for ch in ("\x7f", "\x80", "\u2028", "\ufffe"):
        assert ch not in quoted
    options, names = _read_yolo_yaml(f"path: ./\nnc: 1\nnames:\n  0: {quoted}\n")
    assert names == {0: "a\x7fb\x80c\u2028d\ufffee"}
    with pytest.raises(ValueError):
        _read_yolo_yaml('path: ./\nnc: 1\nnames:\n  0: "raw\x7fchar"\n')

    with pytest.raises(ValueError):
        validate_box((100.0, 0.0, 1e-10, 10.0), (100, 100), "box")

    src_jpg = tmp_path / "src.jpg"
    Image.new("RGB", (100, 100), (20, 40, 60)).save(src_jpg, "JPEG")
    img_dir = tmp_path / "images"
    img_dir.mkdir()
    (img_dir / "deadbeef_1_t1000.jpg").write_bytes(src_jpg.read_bytes())
    target = ExportTarget("t1", "a\x7fb")
    video = ExportVideo("v1", "/v.mp4", "deadbeef" * 8)
    frame_in = ExportFrameInput(
        frame_id=1,
        video_id="v1",
        target_t_ms=1000,
        actual_pts_ms=1000,
        width=100,
        height=100,
        image_path=src_jpg,
        judgments=(ExportJudgment("t1", 0, JudgmentStatus.PRESENT),),
        boxes=(ExportBox("t1", (0.0, 0.0, 100.0 + 5e-10, 50.0)),),
    )
    plan = ExportPlan(
        task_id="task_1",
        task_name="t",
        task_mode="DETECTION",
        options=ExportOptions(ExportMode.CVAT_PREANNOTATION, True, SplitMode.NONE, None, False),
        targets=(target,),
        omitted_targets=(),
        frames=(
            ExportFrame(
                frame=frame_in,
                video=video,
                file_name="deadbeef_1_t1000.jpg",
                split="all",
                labels={"t1": "1"},
                gaps=(),
            ),
        ),
        deleted_frame_count=0,
    )
    yolo_dir = tmp_path / "yolo"
    write_yolo(yolo_dir, plan, img_dir)
    lbl = (yolo_dir / "labels" / "train" / "deadbeef_1_t1000.txt").read_text(encoding="utf-8")
    _, cx, cy, bw, bh = lbl.strip().split()
    assert all(0.0 <= float(v) <= 1.0 for v in (cx, cy, bw, bh))

    # D4/D5/D6/D7: targets TXT/CSV/TSV parser fixes
    _, rows_u2028, errs_u2028 = _parse_import_payload(
        "target_id,name,group_name,description,archived\nt_1,foo\u2028bar,g1,desc,0\n", "txt"
    )
    assert errs_u2028 == []
    assert [(r.name, r.group_name) for r in rows_u2028] == [("foo\u2028bar", "g1")]

    _, rows_1col, errs_1col = _parse_import_payload("name\n挖掘机\n推土机\n", "txt")
    assert errs_1col == []
    assert [r.name for r in rows_1col] == ["挖掘机", "推土机"]

    _, rows_extra, errs_extra = _parse_import_payload(
        "name,group_name\n挖掘机,工程机械,unexpected_col\n", "csv"
    )
    assert rows_extra == []
    assert len(errs_extra) == 1 and errs_extra[0]["reason"] == "EXTRA_COLUMNS"

    _, rows_bad_hdr, errs_bad_hdr = _parse_import_payload(
        "group_name,extra_col\n工程机械,val\n", "csv"
    )
    assert rows_bad_hdr == []
    assert errs_bad_hdr and errs_bad_hdr[0]["reason"] == "UNKNOWN_HEADER_COLUMN"

    _, rows_tsv, errs_tsv = _parse_import_payload(
        "name\tgroup_name\tdescription\nfoo,bar\n", "auto"
    )
    assert errs_tsv == []
    assert [(r.name, r.group_name) for r in rows_tsv] == [("foo,bar", "默认分组")]

    # D9: review delete/restore rejects non-RETAINED frames with 409
    app = create_app(Config(data_dir=tmp_path / "rev_data"))
    with TestClient(app) as client:
        db = app.state.database
        now = utc_now()
        with db.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO tasks (
                    task_id, name, status, run_epoch, snapshot_json, endpoint_ids_json,
                    created_at, updated_at
                )
                VALUES ('t_rev', 'rev', 'COMPLETED', 1, '{}', '[]', ?, ?)
                """,
                (now, now),
            )
            conn.execute(
                """
                INSERT INTO videos (
                    video_id, task_id, sort_order, source_path, status, created_at, updated_at
                )
                VALUES ('v_rev', 't_rev', 0, '/v.mp4', 'DONE', ?, ?)
                """,
                (now, now),
            )
            cur = conn.execute(
                """
                INSERT INTO frames (
                    task_id, video_id, frame_index_in_video, target_t_ms, file_name,
                    preprocess_status, inference_status, created_at, updated_at
                )
                VALUES ('t_rev', 'v_rev', 0, 500, 'blank.jpg', 'SKIPPED_BLANK', 'PENDING', ?, ?)
                """,
                (now, now),
            )
            blank_fid = int(cur.lastrowid)

        r_del = client.post(
            "/api/tasks/t_rev/frames/delete",
            json={"frame_ids": [blank_fid]},
            headers=CSRF_HEADERS,
        )
        assert r_del.status_code == 409

    # B8: phase0_verify_cvat_pack.py emits valid strict JSON on --tolerance-px nan
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(ROOT / "scripts/phase0_verify_cvat_pack.py"),
            "compare",
            str(tmp_path),
            str(tmp_path / "missing.json"),
            "--tolerance-px",
            "nan",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    parsed_json = json.loads(proc.stdout)
    assert parsed_json["ok"] is False
    assert parsed_json["tolerance_px"] is None
