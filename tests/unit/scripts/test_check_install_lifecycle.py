"""The --autostart stand-in for another program on port 8000 (scripts/check_install_lifecycle.py).

The MCP server moves its first start off the default port only when the silent program
holding it is confirmed to be another program (docs/shared-local-service-design.md 4.4).
A silent listener whose command line names the OS may be its own API that stopped
answering, and then nothing starts. On macOS the check re-runs itself in the kernel
sandbox with its temporary folder, aiteam-lifecycle-*, on its command line: from there
too, the stand-in has to read as another program.
"""

from __future__ import annotations

import socket
import subprocess
import sys
import time

import pytest
from testlib import SCRIPTS, script_module, use_home

from aiteam import runtime

CHECK = SCRIPTS / "check_install_lifecycle.py"

# The check as the macOS sandbox re-runs it: it holds the port until its stdin closes.
SANDBOXED_CHECK = (
    "import importlib.util, sys\n"
    "spec = importlib.util.spec_from_file_location('check', sys.argv[1])\n"
    "check = importlib.util.module_from_spec(spec)\n"
    "spec.loader.exec_module(check)\n"
    "guard = check.hold_forbidden_port(int(sys.argv[2]))\n"
    "print('held', flush=True)\n"
    "sys.stdin.read()\n"
)


@pytest.fixture
def machine(tmp_path, monkeypatch):
    """An isolated data directory with no registered address."""
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("AITEAM_DATA_DIR", str(data))
    monkeypatch.setenv("AITEAM_DIAGNOSTICS_DIR", str(tmp_path / "diagnostics"))
    use_home(monkeypatch, tmp_path)
    for name in ("AITEAM_API_URL", "AITEAM_DB_PATH"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


@pytest.fixture
def sandboxed_check(machine):
    """start() runs the check holding a free port; the check's process is returned with the port."""
    started: list[subprocess.Popen] = []

    def start() -> tuple[subprocess.Popen, int]:
        port = script_module("check_install_lifecycle").free_port()
        process = subprocess.Popen(
            [sys.executable, "-c", SANDBOXED_CHECK, str(CHECK), str(port),
             "--autostart", "--workdir", str(machine / "aiteam-lifecycle-test")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
        started.append(process)
        assert process.stdout.readline().strip() == "held"
        return process, port

    yield start
    for process in started:
        process.kill()
        process.wait(timeout=15)


def _refused(port: int) -> bool:
    """Whether a connection to ``port`` is refused, as it is with nothing listening there.

    On Linux a listener that closes with connections still in its queue resets them, and a
    probe caught in that queue fails with a reset: not refused yet, the next probe is.
    """
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return False
    except ConnectionResetError:
        return False
    except ConnectionRefusedError:
        return True


def test_the_mcp_server_reads_the_stand_in_as_another_program(sandboxed_check):
    _check, port = sandboxed_check()
    status = runtime.inspect(capability="api", timeout=10, default_port=port)
    assert status.reason == "port_occupied", status.message
    assert not status.detail["fixed"]  # never registered: the first start may take a free port


def test_the_stand_in_leaves_with_the_check(sandboxed_check):
    """Killed outright, the check leaves no listener on 8000 behind."""
    check, port = sandboxed_check()
    check.kill()
    check.wait(timeout=15)
    deadline = time.monotonic() + 10
    while not _refused(port):
        assert time.monotonic() < deadline, f"port {port} still held after the check was killed"
        time.sleep(0.05)
