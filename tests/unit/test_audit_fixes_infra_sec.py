"""Regression tests for Audit Fix Partition A (Items 1-9: Infra, Security, DB, Launcher, API)."""

from __future__ import annotations

import errno
import io
import json
import logging
import logging.handlers
import os
import shlex
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient

from frame_labeler import SERVICE_NAME
from frame_labeler.__main__ import (
    LOG_BACKUP_COUNT,
    LOG_MAX_BYTES,
    configure_server_logging,
)
from frame_labeler.api import app as app_module
from frame_labeler.api.app import create_app
from frame_labeler.api.routes import system as system_routes
from frame_labeler.config import Config, utc_now
from frame_labeler.db.connection import Database
from frame_labeler.db.migrations import migrate
from frame_labeler.db.repositories import build_task_labels_csv_rows
from frame_labeler.media.filters import BLANK_FILTER_PRESETS, DEDUP_PRESETS
from frame_labeler.security.secrets import (
    REDACTED,
    SecretScrubFilter,
    SecretStore,
)

ROOT = Path(__file__).resolve().parents[2]
CSRF_HEADERS = {"Origin": "http://testserver", "X-Requested-With": SERVICE_NAME}


def _executable(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + body, encoding="utf-8")
    path.chmod(0o755)


# ---------------------------------------------------------------------------
# Item 1: SecretScrubFilter child loggers / lastResort + RotatingFileHandler
# ---------------------------------------------------------------------------


def test_item1_child_logger_scrubbed_via_last_resort_and_clean_teardown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = Config(data_dir=tmp_path / "data")
    root_logger = logging.getLogger()
    pkg_logger = logging.getLogger("frame_labeler")
    child_logger = logging.getLogger("frame_labeler.api.audit_child_test")

    saved_root_handlers = list(root_logger.handlers)
    saved_pkg_handlers = list(pkg_logger.handlers)
    saved_pkg_propagate = pkg_logger.propagate
    saved_child_handlers = list(child_logger.handlers)
    saved_child_propagate = child_logger.propagate
    last_resort = logging.lastResort
    assert last_resort is not None
    last_resort_filters_before = sum(isinstance(f, SecretScrubFilter) for f in last_resort.filters)
    root_filters_before = sum(isinstance(f, SecretScrubFilter) for f in root_logger.filters)
    pkg_filters_before = sum(isinstance(f, SecretScrubFilter) for f in pkg_logger.filters)

    buf = io.StringIO()
    try:
        # Simulate Uvicorn where root and frame_labeler have no handlers so child logs
        # fall through to logging.lastResort (which dynamically writes to sys.stderr).
        root_logger.handlers.clear()
        pkg_logger.handlers.clear()
        pkg_logger.propagate = True
        child_logger.handlers.clear()
        child_logger.propagate = True
        monkeypatch.setattr(sys, "stderr", buf)

        with TestClient(create_app(config)) as client:
            assert sum(isinstance(f, SecretScrubFilter) for f in last_resort.filters) == (
                last_resort_filters_before + 1
            )
            secret = "sk-child-lastresort-secret-8844"
            res = client.post(
                "/api/endpoints",
                headers=CSRF_HEADERS,
                json={
                    "name": "scrub-child-node",
                    "base_url": "http://127.0.0.1:8000/v1",
                    "model": "demo-vl",
                    "api_key": secret,
                },
            )
            assert res.status_code == 201

            child_logger.error("Child logger failed with key=%s", secret)
            child_logger.warning("Authorization: Bearer sk-ephemeral-child-9911")

        output = buf.getvalue()
        assert output
        assert secret not in output
        assert "sk-ephemeral-child-9911" not in output
        assert output.count(REDACTED) >= 2

        # Lifespan exit must remove ALL attached SecretScrubFilters (zero leak).
        assert (
            sum(isinstance(f, SecretScrubFilter) for f in last_resort.filters)
            == last_resort_filters_before
        )
        assert (
            sum(isinstance(f, SecretScrubFilter) for f in root_logger.filters)
            == root_filters_before
        )
        assert (
            sum(isinstance(f, SecretScrubFilter) for f in pkg_logger.filters)
            == pkg_filters_before
        )
    finally:
        root_logger.handlers[:] = saved_root_handlers
        pkg_logger.handlers[:] = saved_pkg_handlers
        pkg_logger.propagate = saved_pkg_propagate
        child_logger.handlers[:] = saved_child_handlers
        child_logger.propagate = saved_child_propagate


def test_item1_rotating_file_handler_scrubbing_and_redirect_dedup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = Config(data_dir=tmp_path / "data")
    log_path = config.data_dir / "logs" / "server.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.touch()

    # Simulate launch_frame_labeler.sh redirecting stderr to server.log.
    uvicorn_logger = logging.getLogger("uvicorn")
    uvicorn_err_logger = logging.getLogger("uvicorn.error")
    uvicorn_acc_logger = logging.getLogger("uvicorn.access")
    pkg_logger = logging.getLogger("frame_labeler")

    saved_uv = (list(uvicorn_logger.handlers), uvicorn_logger.level, uvicorn_logger.propagate)
    saved_err = (
        list(uvicorn_err_logger.handlers),
        uvicorn_err_logger.level,
        uvicorn_err_logger.propagate,
    )
    saved_acc = (
        list(uvicorn_acc_logger.handlers),
        uvicorn_acc_logger.level,
        uvicorn_acc_logger.propagate,
    )
    saved_pkg = (list(pkg_logger.handlers), pkg_logger.level, pkg_logger.propagate)

    with log_path.open("a", encoding="utf-8") as fake_stderr:
        monkeypatch.setattr(sys, "stderr", fake_stderr)
        uvicorn_logger.handlers[:] = [logging.StreamHandler(fake_stderr)]
        uvicorn_logger.setLevel(logging.INFO)
        uvicorn_logger.propagate = False
        uvicorn_err_logger.handlers.clear()
        uvicorn_err_logger.setLevel(logging.INFO)
        uvicorn_err_logger.propagate = True
        uvicorn_acc_logger.handlers[:] = [logging.StreamHandler(fake_stderr)]
        uvicorn_acc_logger.setLevel(logging.INFO)
        uvicorn_acc_logger.propagate = False

        file_handler, cleanup = configure_server_logging(config)
        try:
            assert isinstance(file_handler, logging.handlers.RotatingFileHandler)
            assert Path(file_handler.baseFilename) == log_path.resolve()
            assert file_handler.maxBytes == LOG_MAX_BYTES == 10 * 1024 * 1024
            assert file_handler.backupCount == LOG_BACKUP_COUNT == 5

            for name in ("frame_labeler", "uvicorn", "uvicorn.error", "uvicorn.access"):
                assert file_handler in logging.getLogger(name).handlers

            with TestClient(create_app(config)) as client:
                secret = "sk-rotating-file-secret-5566"
                res = client.post(
                    "/api/endpoints",
                    headers=CSRF_HEADERS,
                    json={
                        "name": "rot-node",
                        "base_url": "http://127.0.0.1:8000/v1",
                        "model": "demo-vl",
                        "api_key": secret,
                    },
                )
                assert res.status_code == 201

                logging.getLogger("frame_labeler.api.audit_rot").error(
                    "CHILD_MARKER secret=%s", secret
                )
                uvicorn_err_logger.error("UVICORN_ERR_MARKER key=%s", secret)
                uvicorn_acc_logger.info("UVICORN_ACC_MARKER Authorization: Bearer sk-acc-123")

            content = log_path.read_text(encoding="utf-8")
            assert content.count("CHILD_MARKER") == 1
            assert content.count("UVICORN_ERR_MARKER") == 1
            assert content.count("UVICORN_ACC_MARKER") == 1
            assert secret not in content
            assert "sk-acc-123" not in content
            assert content.count(REDACTED) >= 3
        finally:
            cleanup()
            uvicorn_logger.handlers[:], uv_lvl, uvicorn_logger.propagate = saved_uv
            uvicorn_logger.setLevel(uv_lvl)
            uvicorn_err_logger.handlers[:], err_lvl, uvicorn_err_logger.propagate = saved_err
            uvicorn_err_logger.setLevel(err_lvl)
            uvicorn_acc_logger.handlers[:], acc_lvl, uvicorn_acc_logger.propagate = saved_acc
            uvicorn_acc_logger.setLevel(acc_lvl)
            pkg_logger.handlers[:], pkg_lvl, pkg_logger.propagate = saved_pkg
            pkg_logger.setLevel(pkg_lvl)


# ---------------------------------------------------------------------------
# Item 2: Endpoint mutation lock, pre-validation, ASCII api_key, limiter sync
# ---------------------------------------------------------------------------


def test_item2_prevalidation_prevents_db_version_bump_on_secret_mismatch(tmp_path: Path) -> None:
    config = Config(data_dir=tmp_path / "data")
    app = create_app(config)
    with TestClient(app) as client:
        ep = client.post(
            "/api/endpoints",
            headers=CSRF_HEADERS,
            json={
                "name": "preval-node",
                "base_url": "http://127.0.0.1:8000/v1",
                "model": "model-v1",
                "api_key": "sk-orig-v1",
            },
        ).json()
        ep_id = ep["endpoint_id"]
        assert ep["config_version"] == 1

        # Simulate pre-existing binding mismatch (stale secret version in secrets.json).
        secrets_path = config.data_dir / "secrets.json"
        raw = json.loads(secrets_path.read_text(encoding="utf-8"))
        raw["endpoints"][ep_id]["config_version"] = 99
        secrets_path.write_text(json.dumps(raw), encoding="utf-8")

        # Updating model while keeping existing key MUST fail closed with 409 BEFORE DB write.
        bad_put = client.put(
            f"/api/endpoints/{ep_id}",
            headers=CSRF_HEADERS,
            json={"model": "model-should-not-commit"},
        )
        assert bad_put.status_code == 409

        # DB config_version and model MUST remain untouched!
        current = client.get(f"/api/endpoints/{ep_id}").json()
        assert current["config_version"] == 1
        assert current["model"] == "model-v1"

        # Providing a fresh api_key recovers cleanly and bumps config_version to 2.
        recovered = client.put(
            f"/api/endpoints/{ep_id}",
            headers=CSRF_HEADERS,
            json={"model": "model-v2", "api_key": "sk-fresh-v2"},
        )
        assert recovered.status_code == 200
        assert recovered.json()["config_version"] == 2
        assert recovered.json()["model"] == "model-v2"
        assert (
            app.state.secret_store.get_bound_api_key(ep_id, "http://127.0.0.1:8000/v1", 2)
            == "sk-fresh-v2"
        )


@pytest.mark.parametrize(
    "bad_key",
    [
        "sk-中文密钥",
        "sk-with space",
        "sk-with\ttab",
        "sk-crlf\r\nX-Injected: 1",
        "sk-trailing-nl\n",
        "sk-nul\x00byte",
    ],
)
def test_item2_ascii_api_key_enforced_in_api_and_secret_store(
    tmp_path: Path, bad_key: str
) -> None:
    store = SecretStore(tmp_path / "direct_secrets.json")
    with pytest.raises(ValueError):
        store.set_api_key("ep_1", bad_key, "http://127.0.0.1:8000/v1", 1)

    app = create_app(Config(data_dir=tmp_path / "data"))
    with TestClient(app) as client:
        create_bad = client.post(
            "/api/endpoints",
            headers=CSRF_HEADERS,
            json={
                "name": "bad-key-node",
                "base_url": "http://127.0.0.1:8000/v1",
                "model": "demo",
                "api_key": bad_key,
            },
        )
        assert create_bad.status_code == 422
        assert create_bad.json()["error_code"] == "VALIDATION_ERROR"

        good = client.post(
            "/api/endpoints",
            headers=CSRF_HEADERS,
            json={
                "name": "good-key-node",
                "base_url": "http://127.0.0.1:8000/v1",
                "model": "demo",
                "api_key": "sk-!@#_~ASCII-123",
            },
        )
        assert good.status_code == 201
        ep_id = good.json()["endpoint_id"]

        put_bad = client.put(
            f"/api/endpoints/{ep_id}",
            headers=CSRF_HEADERS,
            json={"api_key": bad_key},
        )
        assert put_bad.status_code == 422
        assert put_bad.json()["error_code"] == "VALIDATION_ERROR"


def test_item2_endpoint_limiter_sync_and_concurrent_put_serialization(tmp_path: Path) -> None:
    app = create_app(Config(data_dir=tmp_path / "data"))
    assert getattr(app.state, "endpoint_mutation_lock", None) is not None

    with TestClient(app) as client:
        ep = client.post(
            "/api/endpoints",
            headers=CSRF_HEADERS,
            json={
                "name": "sync-node",
                "base_url": "http://127.0.0.1:8000/v1",
                "model": "v1",
                "max_concurrency": 2,
                "api_key": "sk-sync-key",
            },
        ).json()
        ep_id = ep["endpoint_id"]

        put_res = client.put(
            f"/api/endpoints/{ep_id}",
            headers=CSRF_HEADERS,
            json={"max_concurrency": 7},
        )
        assert put_res.status_code == 200
        assert app.state.limiter_pool.snapshot(ep_id).max_concurrency == 7

        # Concurrent PUT updates serialized by endpoint_mutation_lock never desync secret version.
        def _worker(idx: int) -> int:
            resp = client.put(
                f"/api/endpoints/{ep_id}",
                headers=CSRF_HEADERS,
                json={"model": f"model-{idx}", "max_concurrency": (idx % 5) + 1},
            )
            return resp.status_code

        with ThreadPoolExecutor(max_workers=6) as pool:
            codes = list(pool.map(_worker, range(12)))

        assert all(code == 200 for code in codes)
        final_ep = client.get(f"/api/endpoints/{ep_id}").json()
        assert final_ep["config_version"] == 14  # 1 initial + 1 + 12 concurrent PUTs
        assert (
            app.state.secret_store.get_bound_api_key(
                ep_id, final_ep["base_url"], final_ep["config_version"]
            )
            == "sk-sync-key"
        )
        assert app.state.limiter_pool.snapshot(ep_id).max_concurrency == final_ep["max_concurrency"]


# ---------------------------------------------------------------------------
# Item 3: launch_frame_labeler.sh locale/EPOCHREALTIME, pipefail, FD 9 release
# ---------------------------------------------------------------------------


def _make_launcher_sandbox(tmp_path: Path) -> SimpleNamespace:
    project = tmp_path / "project dir"
    project.mkdir(parents=True)
    shutil.copytree(ROOT / "scripts", project / "scripts")
    tools_dir = tmp_path / "tools"
    dialog_log = tmp_path / "dialog.log"
    home = tmp_path / "home"
    home.mkdir()
    data_dir = tmp_path / "data dir"
    env_file = tmp_path / "launcher.env"
    env_file.write_text(
        f"HOST=127.0.0.1\nPORT=8765\nDATA_DIR={shlex.quote(str(data_dir))}\n",
        encoding="utf-8",
    )
    _executable(tools_dir / "xdg-open", "exit 0\n")
    _executable(tools_dir / "zenity", 'printf "%s\\n" "$@" >> "$DIALOG_LOG"\n')
    env = {
        **os.environ,
        "HOME": str(home),
        "PATH": str(tools_dir) + os.pathsep + os.environ["PATH"],
        "DIALOG_LOG": str(dialog_log),
        "LAUNCHER_ENV_FILE": str(env_file),
        "FRAME_LABELER_NO_BROWSER": "1",
    }
    return SimpleNamespace(
        launch=project / "scripts/launch_frame_labeler.sh",
        venv_python=project / ".venv/bin/python",
        tools_dir=tools_dir,
        dialog_log=dialog_log,
        data_dir=data_dir,
        env=env,
    )


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Ubuntu launcher script")
def test_item3_launcher_comma_epochrealtime_large_crash_log_and_fd9_release(
    tmp_path: Path,
) -> None:
    # (A) Comma-decimal EPOCHREALTIME with leading zero does not fail bash arithmetic.
    box_a = _make_launcher_sandbox(tmp_path / "case_a")
    _executable(box_a.tools_dir / "flock", "exit 1\n")
    _executable(box_a.tools_dir / "curl", "exit 7\n")
    clock = tmp_path / "comma-clock"
    clock.write_text(
        "unset EPOCHREALTIME\n"
        "EPOCHREALTIME=000100,000000\n"
        "sleep() { EPOCHREALTIME=000120,000000; }\n",
        encoding="utf-8",
    )
    res_a = subprocess.run(
        [box_a.launch],
        env={**box_a.env, "BASH_ENV": str(clock), "LC_NUMERIC": "de_DE.UTF-8"},
        capture_output=True,
        text=True,
        timeout=6,
    )
    assert res_a.returncode != 0
    assert "等待服务就绪超时（20 秒）" in box_a.dialog_log.read_text(encoding="utf-8")

    # (B) >100KB crash log output does not abort on pipefail before fail() runs.
    box_b = _make_launcher_sandbox(tmp_path / "case_b")
    _executable(box_b.tools_dir / "curl", "exit 7\n")
    _executable(
        box_b.venv_python,
        """
python3 -c '
import sys
for i in range(2500):
    sys.stderr.write(f"startup noise line {i:04d} " + "x" * 60 + "\\n")
sys.stderr.write("OSError: [Errno 98] Address already in use\\n")
'
exit 1
""",
    )
    res_b = subprocess.run(
        [box_b.launch],
        env=box_b.env,
        capture_output=True,
        text=True,
        timeout=6,
    )
    assert res_b.returncode != 0
    dialog_b = box_b.dialog_log.read_text(encoding="utf-8")
    assert "端口 8765 已被其他服务占用" in dialog_b
    assert "Address already in use" in dialog_b

    # (C) fail() closes FD 9 BEFORE zenity runs so modal error dialog never holds flock.
    box_c = _make_launcher_sandbox(tmp_path / "case_c")
    lock_probe_log = tmp_path / "lock_probe.log"
    _executable(box_c.tools_dir / "curl", "printf 'not found\\n404'\n")
    _executable(
        box_c.tools_dir / "zenity",
        f"""
if flock -n {shlex.quote(str(box_c.data_dir / 'frame-labeler.lock'))} true; then
    printf 'UNLOCKED\\n' > {shlex.quote(str(lock_probe_log))}
else
    printf 'LOCKED\\n' > {shlex.quote(str(lock_probe_log))}
fi
printf '%s\\n' "$@" >> "$DIALOG_LOG"
""",
    )
    res_c = subprocess.run(
        [box_c.launch],
        env=box_c.env,
        capture_output=True,
        text=True,
        timeout=6,
    )
    assert res_c.returncode != 0
    assert lock_probe_log.read_text(encoding="utf-8").strip() == "UNLOCKED"


# ---------------------------------------------------------------------------
# Item 4: targets.py TXT/TSV header mapping & _detect_auto_format quoted '#'
# ---------------------------------------------------------------------------


def test_item4_txt_tsv_header_mapping_and_auto_format_quoted_hash(tmp_path: Path) -> None:
    app = create_app(Config(data_dir=tmp_path / "data"))
    with TestClient(app) as client:
        # 5-column TSV header (must NOT truncate at 3 fields or ignore header_map).
        tsv_5col = (
            "target_id\tname\tgroup_name\tdescription\tarchived\n"
            "t_legacy1\t反光背心\t安全装备\thigh visibility vest\t0\n"
        )
        res_5 = client.post(
            "/api/targets/import",
            headers=CSRF_HEADERS,
            json={"content": tsv_5col, "format": "txt", "mode": "error"},
        )
        assert res_5.status_code == 200
        body_5 = res_5.json()
        assert body_5["committed"] is True
        assert body_5["added_count"] == 1
        assert body_5["added"][0]["name"] == "反光背心"
        assert body_5["added"][0]["group_name"] == "安全装备"
        assert body_5["added"][0]["description"] == "high visibility vest"

        # Reordered 3-column TSV header with leading comment line.
        tsv_reordered = (
            "# reordered TSV\n"
            "group_name\tname\tdescription\n"
            "工程机械\t叉车\tforklift truck\n"
        )
        res_reord = client.post(
            "/api/targets/import",
            headers=CSRF_HEADERS,
            json={"content": tsv_reordered, "format": "auto", "mode": "error"},
        )
        assert res_reord.status_code == 200
        body_reord = res_reord.json()
        assert body_reord["format"] == "txt"
        assert body_reord["committed"] is True
        assert body_reord["added"][0]["name"] == "叉车"
        assert body_reord["added"][0]["group_name"] == "工程机械"
        assert body_reord["added"][0]["description"] == "forklift truck"

        # Headerless TSV with >3 tabs folds overflow into description.
        tsv_overflow = "搅拌车\t工程机械\tconcrete\tmixer\n"
        res_ov = client.post(
            "/api/targets/import",
            headers=CSRF_HEADERS,
            json={"content": tsv_overflow, "format": "txt", "mode": "error"},
        )
        assert res_ov.status_code == 200
        assert res_ov.json()["added"][0]["description"] == "concrete\tmixer"

        # Auto-format: headerless CSV with '#' inside quoted multiline field -> MUST be 'csv'!
        csv_multiline_hash = (
            '履带吊,重型机械,"大型履带式起重机\n# 重点识别黄色臂架"\n'
            "塔吊,建筑设备,tower crane\n"
        )
        res_csv = client.post(
            "/api/targets/import",
            headers=CSRF_HEADERS,
            json={"content": csv_multiline_hash, "format": "auto", "mode": "error"},
        )
        assert res_csv.status_code == 200
        body_csv = res_csv.json()
        assert body_csv["format"] == "csv"
        assert body_csv["committed"] is True
        assert body_csv["added_count"] == 2
        assert body_csv["error_count"] == 0
        by_name = {item["name"]: item for item in body_csv["added"]}
        assert by_name["履带吊"]["description"] == "大型履带式起重机\n# 重点识别黄色臂架"


# ---------------------------------------------------------------------------
# Item 5: CSRF default ports (:80/:443), mixed-case Host / IPv6 hex, PATCH
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("base_url", "method", "headers", "expected"),
    [
        # HTTP default port :80 normalization and case-insensitive hostname.
        (
            "http://TestServer:80",
            "POST",
            {"Origin": "http://testserver", "X-Requested-With": SERVICE_NAME},
            200,
        ),
        (
            "http://testserver",
            "PUT",
            {"Origin": "http://TESTSERVER:80", "X-Requested-With": SERVICE_NAME},
            200,
        ),
        # HTTPS default port :443 normalization.
        (
            "https://TestServer:443",
            "POST",
            {"Origin": "https://testserver", "X-Requested-With": SERVICE_NAME},
            200,
        ),
        (
            "https://testserver",
            "DELETE",
            {"Referer": "https://TESTSERVER:443/settings", "X-Requested-With": SERVICE_NAME},
            200,
        ),
        # IPv6 mixed-case hex + default port normalization.
        (
            "http://[2001:DB8::1]:8765",
            "POST",
            {"Origin": "http://[2001:db8::1]:8765", "X-Requested-With": SERVICE_NAME},
            200,
        ),
        (
            "http://[2001:DB8::1]:80",
            "POST",
            {"Origin": "http://[2001:db8::1]", "X-Requested-With": SERVICE_NAME},
            200,
        ),
        # PATCH method is protected (200 with valid CSRF, 403 without).
        (
            "http://testserver:8765",
            "PATCH",
            {"Origin": "http://testserver:8765", "X-Requested-With": SERVICE_NAME},
            200,
        ),
        ("http://testserver:8765", "PATCH", {}, 403),
        (
            "http://testserver:8765",
            "PATCH",
            {"Origin": "http://evil.test:8765", "X-Requested-With": SERVICE_NAME},
            403,
        ),
        # Reject raw '?' / '#' / path / userinfo / port 0 / empty port on Origin.
        (
            "http://testserver:80",
            "POST",
            {"Origin": "http://testserver:80?", "X-Requested-With": SERVICE_NAME},
            403,
        ),
        (
            "http://testserver:80",
            "POST",
            {"Origin": "http://testserver:80#", "X-Requested-With": SERVICE_NAME},
            403,
        ),
        (
            "http://testserver:80",
            "POST",
            {"Origin": "http://testserver:80/", "X-Requested-With": SERVICE_NAME},
            403,
        ),
        (
            "http://testserver:80",
            "POST",
            {"Origin": "http://user@testserver:80", "X-Requested-With": SERVICE_NAME},
            403,
        ),
        (
            "http://testserver:80",
            "POST",
            {"Origin": "http://testserver:0", "X-Requested-With": SERVICE_NAME},
            403,
        ),
        (
            "http://testserver:80",
            "POST",
            {"Origin": "http://testserver:", "X-Requested-With": SERVICE_NAME},
            403,
        ),
        # Cross-scheme mismatch with default ports must fail.
        (
            "http://testserver:80",
            "POST",
            {"Origin": "https://testserver:443", "X-Requested-With": SERVICE_NAME},
            403,
        ),
    ],
)
def test_item5_csrf_default_ports_case_ipv6_and_patch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    base_url: str,
    method: str,
    headers: dict[str, str],
    expected: int,
) -> None:
    test_router = APIRouter()

    @test_router.api_route("/api/check", methods=["POST", "PUT", "DELETE", "PATCH"])
    def check() -> dict[str, bool]:
        return {"ok": True}

    monkeypatch.setattr(app_module, "router", test_router)
    bind_host = "::" if "[2001:DB8::1]" in base_url else "127.0.0.1"
    app = create_app(Config(data_dir=tmp_path, host=bind_host))
    with TestClient(app, base_url=base_url) as client:
        resp = client.request(method, "/api/check", headers=headers)
    assert resp.status_code == expected


# ---------------------------------------------------------------------------
# Item 6: app.state.enospc recovery when disk space & write probe succeed
# ---------------------------------------------------------------------------


def test_item6_enospc_latch_recovers_only_after_space_and_probe_succeed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = Config(data_dir=tmp_path / "data")
    free_state = {"bytes": 15_000_000_000}  # 15 GB (>= default 10 GB)
    monkeypatch.setattr(
        system_routes.shutil,
        "disk_usage",
        lambda _: SimpleNamespace(free=free_state["bytes"]),
    )

    app = create_app(config)
    with TestClient(app) as client:
        # Latch ENOSPC at 15 GB baseline (e.g. inode/quota exhaustion or pre-cleanup ENOSPC).
        system_routes.mark_enospc(app.state, config.data_dir)
        assert app.state.enospc is True
        assert app.state.enospc_free_bytes == 15_000_000_000

        # Flat free_bytes == enospc_free_bytes -> MUST stay latched as ENOSPC!
        s0 = client.get("/api/system/status").json()
        assert s0["disk_warning"] == "ENOSPC"
        assert app.state.enospc is True

        # Lower free_bytes below min_free_disk_gb (5 GB < 10 GB) -> stays ENOSPC.
        free_state["bytes"] = 5_000_000_000
        system_routes.mark_enospc(app.state, config.data_dir)
        s1 = client.get("/api/system/status").json()
        assert s1["disk_warning"] == "ENOSPC"
        assert app.state.enospc is True

        # Free space increases above baseline & threshold (20 GB), but write probe fails -> stays.
        free_state["bytes"] = 20_000_000_000
        real_open = os.open

        def fail_probe_open(path, flags, mode=0o777):
            if ".enospc-probe-" in str(path):
                raise OSError(errno.ENOSPC, "no space left for probe")
            return real_open(path, flags, mode)

        monkeypatch.setattr(system_routes.os, "open", fail_probe_open)
        s2 = client.get("/api/system/status").json()
        assert s2["disk_warning"] == "ENOSPC"
        assert app.state.enospc is True

        # Restore working disk write probe, but simulate DB disk-full failure -> stays ENOSPC.
        monkeypatch.setattr(system_routes.os, "open", real_open)
        real_db_status = system_routes._database_status

        def fail_db_status(_db):
            raise OSError(errno.ENOSPC, "db disk full")

        monkeypatch.setattr(system_routes, "_database_status", fail_db_status)
        s_db = client.get("/api/system/status").json()
        assert s_db["disk_warning"] == "ENOSPC"
        assert app.state.enospc is True

        # Restore DB status AND free space strictly above the new 20 GB baseline -> recovers!
        monkeypatch.setattr(system_routes, "_database_status", real_db_status)
        free_state["bytes"] = 25_000_000_000
        s3 = client.get("/api/system/status").json()
        assert s3["disk_warning"] is None
        assert app.state.enospc is False
        assert app.state.enospc_free_bytes is None
        assert list(config.tmp_dir.glob(".enospc-probe-*")) == []


# ---------------------------------------------------------------------------
# Item 7: PUT /api/settings preset switch applies preset thresholds
# ---------------------------------------------------------------------------


def test_item7_settings_preset_switch_applies_thresholds(tmp_path: Path) -> None:
    app = create_app(Config(data_dir=tmp_path / "data"))
    with TestClient(app) as client:
        # Switch blank_filter & dedup to strict without passing threshold fields.
        strict_res = client.put(
            "/api/settings",
            headers=CSRF_HEADERS,
            json={
                "blank_filter": {"preset": "strict"},
                "dedup": {"preset": "strict"},
            },
        )
        assert strict_res.status_code == 200
        strict_body = strict_res.json()
        for key, val in BLANK_FILTER_PRESETS["strict"].items():
            assert strict_body["blank_filter"][key] == val
        assert strict_body["blank_filter"]["preset"] == "strict"
        assert strict_body["dedup"]["preset"] == "strict"
        assert strict_body["dedup"]["max_hamming"] == DEDUP_PRESETS["strict"]

        # Switch to loose with non-threshold flag (enabled=False, scope=GLOBAL).
        loose_res = client.put(
            "/api/settings",
            headers=CSRF_HEADERS,
            json={
                "blank_filter": {"preset": "loose", "enabled": False},
                "dedup": {"preset": "loose", "scope": "GLOBAL"},
            },
        )
        assert loose_res.status_code == 200
        loose_body = loose_res.json()
        for key, val in BLANK_FILTER_PRESETS["loose"].items():
            assert loose_body["blank_filter"][key] == val
        assert loose_body["blank_filter"]["enabled"] is False
        assert loose_body["dedup"]["max_hamming"] == DEDUP_PRESETS["loose"]
        assert loose_body["dedup"]["scope"] == "GLOBAL"

        # Switching to 'custom' preserves current thresholds.
        custom_res = client.put(
            "/api/settings",
            headers=CSRF_HEADERS,
            json={"blank_filter": {"preset": "custom"}, "dedup": {"preset": "custom"}},
        )
        assert custom_res.status_code == 200
        custom_body = custom_res.json()
        for key, val in BLANK_FILTER_PRESETS["loose"].items():
            assert custom_body["blank_filter"][key] == val
        assert custom_body["dedup"]["max_hamming"] == DEDUP_PRESETS["loose"]

        # Explicit threshold override in the same request takes precedence.
        override_res = client.put(
            "/api/settings",
            headers=CSRF_HEADERS,
            json={"dedup": {"preset": "strict", "max_hamming": 15}},
        )
        assert override_res.status_code == 200
        assert override_res.json()["dedup"]["max_hamming"] == 15


# ---------------------------------------------------------------------------
# Item 8: SecretScrubFilter._AUTH_HEADER_RE quoted keys, schemes, scheme-less
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_text", "secret_token"),
    [
        ('{"Authorization": "Basic dXNlcjpwYXNz=="}', "dXNlcjpwYXNz=="),
        ("{'authorization': 'Token tok-secret-77'}", "tok-secret-77"),
        ('{"Authorization": "Api-Key ak-secret-88"}', "ak-secret-88"),
        ("Authorization: api_key ak-secret-89", "ak-secret-89"),
        ("Authorization: apikey ak-secret-90", "ak-secret-90"),
        ("Authorization: sk-schemeless-token-91", "sk-schemeless-token-91"),
        ('{"Authorization": "sk-schemeless-json-92"}', "sk-schemeless-json-92"),
        ("authorization=raw-kv-token-93", "raw-kv-token-93"),
    ],
)
def test_item8_secret_scrub_auth_header_variants(raw_text: str, secret_token: str) -> None:
    scrub_filter = SecretScrubFilter()
    scrubbed = scrub_filter.scrub_text(raw_text)
    assert secret_token not in scrubbed
    assert REDACTED in scrubbed


# ---------------------------------------------------------------------------
# Item 9: Reserved CSV column names rejected in targets.py & protected in repos
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("reserved", ["file_name", "split", "video_id", "partial_coverage"])
def test_item9_reserved_target_names_rejected_on_post_put_and_import(
    tmp_path: Path, reserved: str
) -> None:
    app = create_app(Config(data_dir=tmp_path / "data"))
    with TestClient(app) as client:
        # POST rejects reserved name (including padded whitespace).
        post_res = client.post(
            "/api/targets",
            headers=CSRF_HEADERS,
            json={"name": f"  {reserved}  "},
        )
        assert post_res.status_code == 422

        # Create a valid target, then PUT rename to reserved name -> 422.
        valid = client.post(
            "/api/targets",
            headers=CSRF_HEADERS,
            json={"name": f"valid_{reserved}"},
        )
        assert valid.status_code == 201
        tid = valid.json()["target_id"]
        put_res = client.put(
            f"/api/targets/{tid}",
            headers=CSRF_HEADERS,
            json={"name": reserved},
        )
        assert put_res.status_code == 422

        # Import (CSV & TXT) rejects reserved name as RESERVED_NAME error.
        for fmt, content in (
            ("csv", f"name,group_name,description\n{reserved},组,desc\n"),
            ("txt", f"{reserved}\t组\tdesc\n"),
        ):
            imp = client.post(
                "/api/targets/import",
                headers=CSRF_HEADERS,
                json={"content": content, "format": fmt, "mode": "error"},
            )
            assert imp.status_code == 200
            body = imp.json()
            assert body["committed"] is False
            assert body["error_count"] == 1
            assert body["errors"][0]["reason"] == "RESERVED_NAME"


def test_item9_build_task_labels_csv_rows_protects_metadata_keys_from_legacy_collision(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "legacy.sqlite")
    try:
        migrate(db)
        now = utc_now()
        snapshot = {
            "tile_mode": "FULL",
            "targets": [
                {"target_id": "t_bad1", "name": "file_name", "group_name": "g"},
                {"target_id": "t_bad2", "name": "video_id", "group_name": "g"},
                {"target_id": "t_bad3", "name": "partial_coverage", "group_name": "g"},
                {"target_id": "t_ok", "name": "挖掘机", "group_name": "工程机械"},
            ],
            "batch_plan": [["t_bad1", "t_bad2", "t_bad3", "t_ok"]],
        }
        with db.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO tasks (task_id, name, status, run_epoch, snapshot_json,
                                   endpoint_ids_json, created_at, updated_at)
                VALUES ('task_legacy', 'Legacy', 'COMPLETED', 1, ?, '[]', ?, ?)
                """,
                (json.dumps(snapshot, ensure_ascii=False), now, now),
            )
            conn.execute(
                """
                INSERT INTO videos (video_id, task_id, sort_order, source_path, status,
                                    created_at, updated_at)
                VALUES ('vid_01', 'task_legacy', 0, '/v.mp4', 'DONE', ?, ?)
                """,
                (now, now),
            )
            conn.execute(
                """
                INSERT INTO frames (frame_id, task_id, video_id, frame_index_in_video, file_name,
                                    target_t_ms, width, height, preprocess_status,
                                    inference_status, created_at, updated_at)
                VALUES (1, 'task_legacy', 'vid_01', 0, 'abcd1234_1_t1000.jpg', 1000, 640, 480,
                        'RETAINED', 'COMPLETE', ?, ?)
                """,
                (now, now),
            )
            conn.execute(
                """
                INSERT INTO frame_batches (batch_id, task_id, frame_id, tile_index, batch_index,
                                           target_ids_json, result_revision, is_active, status,
                                           created_at, updated_at)
                VALUES (1, 'task_legacy', 1, 0, 0, '["t_bad1","t_bad2","t_bad3","t_ok"]',
                        1, 1, 'SUCCEEDED', ?, ?)
                """,
                (now, now),
            )
            for tid, status in (
                ("t_bad1", "POSITIVE"),
                ("t_bad2", "NEGATIVE"),
                ("t_bad3", "POSITIVE"),
                ("t_ok", "POSITIVE"),
            ):
                conn.execute(
                    """
                    INSERT INTO target_view_judgments (task_id, frame_id, tile_index, target_id,
                                                       batch_id, result_revision, status,
                                                       created_at)
                    VALUES ('task_legacy', 1, 0, ?, 1, 1, ?, ?)
                    """,
                    (tid, status, now),
                )

        with db.read_snapshot() as conn:
            columns, rows = build_task_labels_csv_rows(conn, "task_legacy")

        assert columns == ["file_name", "video_id", "partial_coverage", "挖掘机"]
        assert len(rows) == 1
        assert rows[0] == {
            "file_name": "abcd1234_1_t1000.jpg",
            "video_id": "vid_01",
            "partial_coverage": "0",
            "挖掘机": "1",
        }
    finally:
        db.close()
