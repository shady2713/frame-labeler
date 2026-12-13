import hashlib
import os
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Ubuntu scripts")


def _executable(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + body, encoding="utf-8")
    path.chmod(0o755)


@pytest.fixture
def launcher(tmp_path):
    project = tmp_path / "checkout with spaces"
    project.mkdir()
    shutil.copytree(ROOT / "scripts", project / "scripts")
    tools_dir = tmp_path / "tools"
    browser_log = tmp_path / "browser.log"
    dialog_log = tmp_path / "dialog.log"
    starts_log = tmp_path / "starts.log"
    curl_log = tmp_path / "curl.log"
    home = tmp_path / "home"
    home.mkdir()
    _executable(tools_dir / "xdg-open", 'printf "%s\\n" "$1" >> "$BROWSER_LOG"\n')
    _executable(tools_dir / "zenity", 'printf "%s\\n" "$@" >> "$DIALOG_LOG"\n')
    venv_python = project / ".venv/bin/python"
    _executable(
        venv_python,
        """
printf '%s\\n' "$$" >> "$STARTS_LOG"
sleep 0.6
exec "$TEST_PYTHON" "$@"
""",
    )
    env = {
        **os.environ,
        "HOME": str(home),
        "PATH": str(tools_dir) + os.pathsep + os.environ["PATH"],
        "PYTHONPATH": str(ROOT / "src"),
        "TEST_PYTHON": sys.executable,
        "TEST_PROJECT": str(project),
        "BROWSER_LOG": str(browser_log),
        "DIALOG_LOG": str(dialog_log),
        "STARTS_LOG": str(starts_log),
        "CURL_LOG": str(curl_log),
        "LAUNCHER_ENV_FILE": str(tmp_path / "alternate launcher.env"),
        "FRAME_LABELER_NO_BROWSER": "0",
    }
    return SimpleNamespace(
        launch=project / "scripts/launch_frame_labeler.sh",
        install=project / "scripts/install_ubuntu.sh",
        project=project,
        data_dir=tmp_path / "data dir",
        tools_dir=tools_dir,
        browser_log=browser_log,
        dialog_log=dialog_log,
        starts_log=starts_log,
        curl_log=curl_log,
        venv_python=venv_python,
        home=home,
        env=env,
    )


def _write_config(launcher, host, port):
    config = Path(launcher.env["LAUNCHER_ENV_FILE"])
    config.write_text(
        f"HOST={shlex.quote(host)}\nPORT={port}\nDATA_DIR={shlex.quote(str(launcher.data_dir))}\n",
        encoding="utf-8",
    )


@pytest.mark.parametrize(("host", "probe"), [
    ("127.0.0.1", "127.0.0.1"),
    ("0.0.0.0", "127.0.0.1"),
    ("::", "127.0.0.1"),
    ("192.168.20.7", "192.168.20.7"),
    ("fd00::7", "[fd00::7]"),
])
def test_launcher_probes_correct_host_and_reuses_healthy_service(launcher, host, probe):
    _write_config(launcher, host, 8765)
    data_dir_id = hashlib.sha256(
        str(launcher.data_dir.resolve()).encode("utf-8")
    ).hexdigest()[:16]
    health_json = (
        f'{{"service":"frame-labeler","version":"0.1.0",'
        f'"pid":42,"data_dir_id":"{data_dir_id}"}}'
    )
    _executable(
        launcher.tools_dir / "curl",
        f"""
printf '%s\\n' "${{!#}}" >> "$CURL_LOG"
printf '{health_json}\\n200'
""",
    )
    result = subprocess.run(
        [launcher.launch],
        env={**launcher.env, "FRAME_LABELER_NO_BROWSER": "1"},
        text=True, capture_output=True, timeout=6,
    )
    assert result.returncode == 0, result.stderr
    assert launcher.curl_log.read_text().splitlines() == [f"http://{probe}:8765/api/health"]
    assert not launcher.starts_log.exists()
    assert not launcher.browser_log.exists()


def _lock_available(launcher):
    lock = launcher.data_dir / "frame-labeler.lock"
    return subprocess.run(["flock", "-n", lock, "true"], check=False).returncode == 0


def _stop_service(client, url):
    response = client.post(
        f"{url}/api/system/shutdown",
        headers={"Origin": url, "X-Requested-With": "frame-labeler"},
    )
    assert response.status_code == 200
    assert response.json()["status"] == "shutting_down"


def _await_lock_release(launcher):
    for _ in range(100):
        if _lock_available(launcher):
            return
        time.sleep(0.04)
    pytest.fail("Service shutdown did not release the launcher's lock")


@pytest.mark.parametrize("bind", ["127.0.0.2", "::"])
def test_concurrent_launches_share_one_process_and_shutdown_releases_lock(launcher, bind):
    if bind == "::" and not socket.has_dualstack_ipv6():
        pytest.skip("IPv6 dual-stack is unavailable")
    probe = "127.0.0.1" if bind == "::" else bind
    with socket.socket() as listener:
        listener.bind((probe, 0))
        port = listener.getsockname()[1]
    _write_config(launcher, bind, port)
    url = f"http://{probe}:{port}"
    launch_processes = [
        subprocess.Popen(
            [launcher.launch], env=launcher.env, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True,
        )
        for _ in range(2)
    ]
    try:
        for process in launch_processes:
            _, stderr = process.communicate(timeout=12)
            assert process.returncode == 0, stderr
        for _ in range(40):
            if (
                launcher.browser_log.exists()
                and len(launcher.browser_log.read_text().splitlines()) == 2
            ):
                break
            time.sleep(0.025)
        assert launcher.browser_log.read_text().splitlines() == [url, url]
        assert not _lock_available(launcher)
        with httpx.Client(trust_env=False, timeout=3) as client:
            first_pid = client.get(f"{url}/api/health").json()["pid"]
            assert launcher.starts_log.read_text().splitlines() == [str(first_pid)]
            reused = subprocess.run(
                [launcher.launch], env={**launcher.env, "FRAME_LABELER_NO_BROWSER": "1"},
                capture_output=True, text=True, timeout=5,
            )
            assert reused.returncode == 0, reused.stderr
            assert client.get(f"{url}/api/health").json()["pid"] == first_pid
            _stop_service(client, url)
            _await_lock_release(launcher)
            restarted = subprocess.run(
                [launcher.launch], env={**launcher.env, "FRAME_LABELER_NO_BROWSER": "1"},
                capture_output=True, text=True, timeout=6,
            )
            assert restarted.returncode == 0, restarted.stderr
            second_pid = client.get(f"{url}/api/health").json()["pid"]
            assert second_pid != first_pid
            assert launcher.starts_log.read_text().splitlines() == [str(first_pid), str(second_pid)]
            _stop_service(client, url)
            _await_lock_release(launcher)
    finally:
        for process in launch_processes:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
        if launcher.starts_log.exists() and not _lock_available(launcher):
            for pid in launcher.starts_log.read_text().splitlines():
                try:
                    os.kill(int(pid), signal.SIGTERM)
                except ProcessLookupError:
                    pass


@pytest.mark.parametrize("health", ['{"service":"some-other-service"}\n200', "not found\n404"])
def test_launcher_reports_foreign_service_as_port_conflict(launcher, health):
    _write_config(launcher, "127.0.0.1", 8765)
    _executable(launcher.tools_dir / "curl", f"printf '%s' {shlex.quote(health)}\n")
    result = subprocess.run(
        [launcher.launch], env=launcher.env, capture_output=True, text=True, timeout=6,
    )
    assert result.returncode != 0
    dialog = launcher.dialog_log.read_text()
    assert "端口 8765 已被其他服务占用" in dialog
    assert str(launcher.data_dir / "logs/server.log") in dialog
    assert launcher.env["LAUNCHER_ENV_FILE"] in dialog
    assert not launcher.starts_log.exists()


@pytest.mark.parametrize(("log_message", "reason"), [
    ("Database schema 99 is too new", "服务启动失败"),
    ("OSError: [Errno 98] Address already in use", "端口 8765 已被其他服务占用"),
])
def test_launcher_reports_failed_service_with_its_recent_log(launcher, log_message, reason):
    _write_config(launcher, "127.0.0.1", 8765)
    _executable(launcher.tools_dir / "curl", "exit 7\n")
    _executable(launcher.venv_python, f"echo {shlex.quote(log_message)} >&2\nexit 1\n")
    result = subprocess.run(
        [launcher.launch], env=launcher.env, capture_output=True, text=True, timeout=6,
    )
    assert result.returncode != 0
    dialog = launcher.dialog_log.read_text()
    assert reason in dialog
    assert log_message in dialog
    assert str(launcher.data_dir / "logs/server.log") in dialog
    assert _lock_available(launcher)


def test_lock_loser_reports_the_twenty_second_deadline_without_forking(launcher, tmp_path):
    _write_config(launcher, "127.0.0.1", 8765)
    _executable(launcher.tools_dir / "flock", "exit 1\n")
    _executable(launcher.tools_dir / "curl", "exit 7\n")
    clock = tmp_path / "advance-clock"
    clock.write_text(
        "unset EPOCHREALTIME\nEPOCHREALTIME=100.000000\nsleep() { EPOCHREALTIME=120.000000; }\n"
    )
    result = subprocess.run(
        [launcher.launch], env={**launcher.env, "BASH_ENV": str(clock)},
        capture_output=True, text=True, timeout=6,
    )
    assert result.returncode != 0
    assert "等待服务就绪超时（20 秒）" in launcher.dialog_log.read_text()
    assert not launcher.starts_log.exists()


def _mock_install_environment(launcher, tmp_path, release, missing=False):
    os_stub = tmp_path / "mock-os-release"
    os_stub.write_text(f"""
source() {{
    if [[ "$1" == /etc/os-release ]]; then
        ID=ubuntu
        VERSION_ID={release}
    else
        builtin source "$@"
    fi
}}
command() {{
    if [[ "$1" == -v ]]; then
        if [[ "$2" == ffprobe && "${{TEST_MISSING:-0}}" == 1 ]]; then
            return 1
        fi
        return 0
    fi
    builtin command "$@"
}}
""")
    _executable(
        launcher.tools_dir / "python3",
        """
if [[ "$1" == -c ]]; then
    if [[ "$2" == 'import venv, ensurepip' && "${TEST_MISSING:-0}" == 1 ]]; then
        exit 1
    fi
    exit 0
fi
[[ "$1 $2" == "-m venv" && "$3" == "$TEST_PROJECT/.venv" ]]
""",
    )
    _executable(
        launcher.venv_python,
        '[[ "$1 $2 $3" == "-m pip install" && "$4" == "$TEST_PROJECT" ]]\n',
    )
    return {**launcher.env, "BASH_ENV": str(os_stub), "TEST_MISSING": str(int(missing))}


@pytest.mark.parametrize(("release", "desktop_name"), [("22.04", None), ("24.04", "桌面")])
def test_installer_creates_desktop_and_preserves_existing_configuration(
    launcher, tmp_path, release, desktop_name
):
    env = _mock_install_environment(launcher, tmp_path, release)
    if desktop_name:
        _executable(launcher.tools_dir / "xdg-user-dir", '[[ "$1" == DESKTOP ]]\n'
                    f"printf '%s\\n' {shlex.quote(str(launcher.home / desktop_name))}\n")
    else:
        _executable(launcher.tools_dir / "xdg-user-dir", "exit 1\n")

    result = subprocess.run(
        [launcher.install], env=env, capture_output=True, text=True, timeout=6,
    )
    assert result.returncode == 0, result.stderr
    config = launcher.home / ".config/frame-labeler/launcher.env"
    content = config.read_text()
    assert "HOST=127.0.0.1\nPORT=8765\n" in content
    assert 'DATA_DIR="$HOME/frame-labeler-data"' in content
    assert "sudo ufw allow from 192.168.1.0/24" in content
    assert config.stat().st_mode & 0o777 == 0o600
    desktop = launcher.home / (desktop_name or "Desktop") / "frame-labeler.desktop"
    applications = launcher.home / ".local/share/applications/frame-labeler.desktop"
    assert desktop.read_bytes() == applications.read_bytes()
    assert f'Exec="{launcher.launch}"' in desktop.read_text()
    assert desktop.stat().st_mode & 0o111 == 0o111
    if shutil.which("desktop-file-validate"):
        subprocess.run(["desktop-file-validate", desktop], check=True)
    config.write_text("HOST=192.168.1.15\n", encoding="utf-8")
    subprocess.run([launcher.install], env=env, check=True, capture_output=True, timeout=6)
    assert config.read_text() == "HOST=192.168.1.15\n"


def test_installer_suggests_only_packages_missing_on_supported_ubuntu(launcher, tmp_path):
    env = _mock_install_environment(launcher, tmp_path, "22.04", missing=True)
    result = subprocess.run(
        [launcher.install], env=env, capture_output=True, text=True, timeout=6,
    )
    assert result.returncode == 1
    assert result.stderr.splitlines()[-1] == "sudo apt install python3-venv ffmpeg"
    assert not (launcher.home / ".config").exists()


def test_installer_rejects_unsupported_ubuntu_release(launcher, tmp_path):
    env = _mock_install_environment(launcher, tmp_path, "20.04")
    result = subprocess.run(
        [launcher.install], env=env, capture_output=True, text=True, timeout=6,
    )
    assert result.returncode == 1
    assert "仅支持 Ubuntu 22.04 或 24.04" in result.stderr
    assert not (launcher.home / ".config").exists()
