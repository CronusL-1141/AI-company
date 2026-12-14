"""Exercise the foreground CLI against isolated data and real loopback listeners."""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import psutil
import pytest
from testlib import FAKE_SESSION_ENV, initial_env_names

from aiteam.paths import API_HOST, open_api
from aiteam.runtime import registry

_SOURCE = Path(__file__).resolve().parents[2] / "src"


def _cli_env(home: Path) -> dict[str, str]:
    return {
        **{key: value for key, value in os.environ.items() if not key.startswith("AITEAM_")},
        "HOME": str(home),
        "USERPROFILE": str(home),
        "TMPDIR": str(home),
        "TEMP": str(home),
        "TMP": str(home),
        "PYTHONPATH": str(_SOURCE),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
        "CLAUDE_CONFIG_DIR": str(home / "claude"),
        "CODEX_HOME": str(home / "codex"),
        "AITEAM_DATA_DIR": str(home / "state"),
        "AITEAM_DB_PATH": str(home / "api.db"),
    }


def _up(*args: str) -> list[str]:
    return [sys.executable, "-m", "aiteam", "up", "--no-dashboard", *args]


@contextmanager
def _foreground(home: Path, log: Path, env: dict[str, str], *args: str):
    with log.open("wb") as output:
        process = subprocess.Popen(_up(*args), env=env, cwd=home, stdout=output, stderr=subprocess.STDOUT)
        try:
            yield process
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


def _health(url: str) -> dict:
    with open_api(f"{url}/api/health", timeout=1) as response:
        return json.load(response)


def _wait_ready(process: subprocess.Popen, log: Path) -> tuple[str, dict]:
    address = re.compile(rf"API地址:\s+(http://{re.escape(API_HOST)}:[1-9]\d*)")
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        output = log.read_text(encoding="utf-8", errors="replace")
        assert process.poll() is None, output
        if match := address.search(output):
            url = match[1]
            try:
                health = _health(url)
            except OSError:
                pass
            else:
                if health.get("status") == "ok":
                    return url, health
        time.sleep(0.05)
    pytest.fail(log.read_text(encoding="utf-8"))


def test_up_does_not_initialize_database_when_port_is_occupied(tmp_path):
    # Given another program listening on a loopback port.
    (tmp_path / "state").mkdir()
    with socket.socket() as occupied:
        occupied.bind((API_HOST, 0))
        occupied.listen()
        port = occupied.getsockname()[1]

        # When the user explicitly starts the API on that port.
        result = subprocess.run(
            _up("--api-port", str(port)), env=_cli_env(tmp_path), cwd=tmp_path,
            capture_output=True, encoding="utf-8", timeout=30,
        )

    # Then the address is reported and the database has never been created.
    output = result.stdout + result.stderr
    assert result.returncode != 0 and str(port) in output, output
    assert not (tmp_path / "api.db").exists(), output


def test_up_does_not_start_when_api_url_is_explicit(tmp_path):
    (tmp_path / "state").mkdir()
    with socket.socket() as reservation:
        reservation.bind((API_HOST, 0))
        env = {**_cli_env(tmp_path), "AITEAM_API_URL": f"http://{API_HOST}:{reservation.getsockname()[1]}"}
        result = subprocess.run(
            _up("--api-port", "0"), env=env, cwd=tmp_path, capture_output=True,
            encoding="utf-8", timeout=30,
        )
    assert result.returncode == 1 and "仅供连接" in result.stdout + result.stderr, result
    assert not (tmp_path / "api.db").exists()
    assert list((tmp_path / "state").iterdir()) == []


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX foreground process signaling")
def test_cli_uses_the_registered_address_and_source_across_installs(tmp_path):
    # Given a service launched by one installation at an explicitly assigned address.
    (tmp_path / "state").mkdir()
    other = tmp_path / "other-install"
    shutil.copytree(_SOURCE / "aiteam", other / "aiteam", ignore=shutil.ignore_patterns("__pycache__"))
    native_env = _cli_env(tmp_path)
    other_env = {**native_env, "PYTHONPATH": str(other)}
    first_log = tmp_path / "first.log"
    with _foreground(tmp_path, first_log, native_env, "--api-port", "0") as first:
        url, initial = _wait_ready(first, first_log)
        assert "Dashboard: 已禁用" in first_log.read_text(encoding="utf-8")
        assert Path(initial["provider"]["code_root"]) == _SOURCE
        record = registry.load(tmp_path / "api.db")
        assert record is not None and record.url == url and record.pid == initial["pid"]

        # A real online command from another installation reaches the same service.
        # The production route rejects the unregistered cwd before trying to open a window.
        launch = subprocess.run(
            [sys.executable, "-m", "aiteam", "launch", "codex", "--prompt", "test", "--cwd", str(tmp_path)],
            env=other_env, cwd=tmp_path, capture_output=True, encoding="utf-8", timeout=30,
        )
        assert launch.returncode == 1 and "cwd_not_in_project" in launch.stderr, launch
        second = subprocess.run(
            _up("--api-port", "0"), env=other_env, cwd=tmp_path, capture_output=True,
            encoding="utf-8", timeout=30,
        )
        assert second.returncode != 0 and url in second.stdout + second.stderr, second
        assert _health(url)["pid"] == initial["pid"]

    # A subsequent foreground invocation from the other installation uses the same address and source.
    last_log = tmp_path / "last.log"
    with _foreground(tmp_path, last_log, other_env) as last:
        returned_url, restarted = _wait_ready(last, last_log)
        assert returned_url == url
        assert restarted["pid"] != initial["pid"]
        assert restarted["provider"] == initial["provider"]


@pytest.mark.skipif(sys.platform not in {"darwin", "linux"}, reason="requires kernel process-environment inspection")
def test_up_scrubs_session_environment_before_exec_and_handles_ctrl_c(tmp_path):
    (tmp_path / "state").mkdir()
    log = tmp_path / "foreground.log"
    env = {**_cli_env(tmp_path), **FAKE_SESSION_ENV, "AITEAM_SCRUB_MARKER": "kept"}
    with _foreground(tmp_path, log, env, "--api-port", "0") as process:
        _, health = _wait_ready(process, log)
        assert health["pid"] == process.pid
        assert psutil.Process(process.pid).cmdline()[1:3] == ["-m", "aiteam.runtime.serve"]
        names = initial_env_names(process.pid)
        assert not set(FAKE_SESSION_ENV) & names, sorted(set(FAKE_SESSION_ENV) & names)
        assert {"AITEAM_SCRUB_MARKER", "HOME", "AITEAM_DB_PATH", "PATH"} <= names

        process.send_signal(signal.SIGINT)
        assert process.wait(timeout=15) in {0, -signal.SIGINT, 128 + signal.SIGINT}
