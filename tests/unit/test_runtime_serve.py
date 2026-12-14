"""The server module validates its listener before loading the application."""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from aiteam.paths import API_HOST, open_api
from aiteam.runtime import provider, registry


def _environment(home: Path, database: Path, manager: str) -> dict[str, str]:
    env = dict(os.environ)
    for key in ("HOME", "USERPROFILE", "TMPDIR", "TMP", "TEMP", "AITEAM_DATA_DIR"):
        env[key] = str(home)
    env.update(AITEAM_DB_PATH=str(database), AITEAM_RUNTIME_MANAGER=manager,
               PYTHONPATH=provider.current().code_root, PYTHONSAFEPATH="1", PYTHONDONTWRITEBYTECODE="1",
               FASTMCP_CHECK_FOR_UPDATES="off")
    env.pop("AITEAM_API_URL", None)
    return env


@pytest.mark.parametrize("wrong_listener", [
    pytest.param(False, id="port_taken"),
    pytest.param(True, id="inherited_listener_mismatch", marks=pytest.mark.skipif(
        os.name == "nt", reason="requires POSIX descriptor inheritance")),
])
def test_serve_refuses_bad_listener_before_opening_database(tmp_path, wrong_listener):
    database = tmp_path / "api.sqlite"
    env = _environment(tmp_path, database, "on_demand")
    with socket.socket() as listener:
        listener.bind((API_HOST, 0))
        listener.listen()
        port = listener.getsockname()[1]
        extra = {}
        args = [sys.executable, "-m", "aiteam.runtime.serve", "--host", API_HOST, "--port", str(port)]
        if wrong_listener:
            with socket.socket() as unrelated:
                unrelated.bind((API_HOST, 0))
                args[6] = str(unrelated.getsockname()[1])
            args.extend(("--fd", str(listener.fileno())))
            extra["pass_fds"] = (listener.fileno(),)
        result = subprocess.run(args, capture_output=True, text=True, env=env, cwd=tmp_path, timeout=15, **extra)

    assert result.returncode != 0
    assert "监听" in result.stderr and str(port) in result.stderr
    assert not database.exists()
    assert not (tmp_path / "api-runtime.json").exists()


@pytest.mark.skipif(os.name == "nt", reason="requires POSIX descriptor inheritance")
def test_reload_worker_publishes_the_inherited_listener(tmp_path):
    database = tmp_path / "reload.sqlite"
    env = _environment(tmp_path, database, "foreground")
    log = tmp_path / "serve.log"
    with socket.socket() as listener, log.open("wb") as stderr:
        listener.bind((API_HOST, 0))
        listener.listen()
        fd = listener.fileno()
        port = listener.getsockname()[1]
        command = [
            sys.executable, "-m", "aiteam.runtime.serve", "--host", API_HOST, "--port", str(port),
            "--fd", str(fd), "--reload",
        ]
        supervisor = subprocess.Popen(
            command, pass_fds=(fd,), cwd=tmp_path, env=env, stderr=stderr, start_new_session=True,
        )

    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and supervisor.poll() is None:
            status = registry.load(database)
            if status and status.pid:
                break
            time.sleep(0.05)
        else:
            pytest.fail(log.read_text(encoding="utf-8", errors="replace"))
        assert status.pid != supervisor.pid
        assert status.port == port
        with open_api(status.url + "/api/health", timeout=5) as response:
            assert response.status == 200
    finally:
        if supervisor.poll() is None:
            supervisor.terminate()
            try:
                supervisor.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(supervisor.pid, signal.SIGKILL)
                supervisor.wait(timeout=10)
