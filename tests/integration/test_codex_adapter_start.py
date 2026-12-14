"""Explicit Codex HTTP startup runs against an isolated home and database."""
from __future__ import annotations

import importlib.util
import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import psutil
import pytest
from testlib import FAKE_SESSION_ENV, initial_env_names

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/codex_adapter.py"


def _module():
    spec = importlib.util.spec_from_file_location("codex_start", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_start_requires_local_address_and_does_not_guess_port(tmp_path, monkeypatch):
    module = _module()
    monkeypatch.delenv("AITEAM_API_URL", raising=False)
    with pytest.raises(RuntimeError, match="缺少"):
        module.start(ROOT, tmp_path, Path(sys.executable), None)
    with pytest.raises(RuntimeError, match="本机"):
        module.start(ROOT, tmp_path, Path(sys.executable), "https://remote.example/mcp/")


def test_start_refuses_occupied_incompatible_service(tmp_path, monkeypatch):
    from aiteam.runtime import RuntimeConflict
    from aiteam.storage.local_service import service_lock_path, service_record_path

    module = _module()
    database = tmp_path / "isolated.db"
    monkeypatch.delenv("AITEAM_API_URL", raising=False)
    monkeypatch.setenv("AITEAM_DB_PATH", str(database))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        host, port = listener.getsockname()
        with pytest.raises(RuntimeConflict, match="占用") as refused:
            module.start(ROOT, tmp_path, Path(sys.executable), f"http://127.0.0.1:{port}")
        assert refused.value.reason in {"port_occupied", "ownership_unknown"}
        with socket.create_connection((host, port), timeout=1) as peer:
            assert peer.getpeername() == listener.getsockname()
    assert not database.exists()
    assert not service_lock_path(database).exists()
    assert not service_record_path(database).exists()


def test_start_rebinds_while_prior_accepted_socket_is_in_time_wait(tmp_path, monkeypatch):
    from aiteam.mcp import http_headers
    from aiteam.runtime import process

    module = _module()
    monkeypatch.setenv("AITEAM_DB_PATH", str(tmp_path / "isolated.db"))
    with socket.socket() as old:
        old.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        old.bind(("127.0.0.1", 0))
        old.listen()
        port = old.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port)) as peer:
            connection, _ = old.accept()
            connection.close()  # Active close leaves TIME_WAIT on the server side.
            assert peer.recv(1) == b""
    monkeypatch.setattr(http_headers, "mcp_installation_error", lambda *a, **k: "")

    def verify_bound_socket(bound, provider, env, *, reload):
        assert bound.getsockname() == ("127.0.0.1", port)
        assert bound.getsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR)
        with socket.socket() as competing:
            competing.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            with pytest.raises(OSError):
                competing.bind(("127.0.0.1", port))
                competing.listen()
        return 0

    monkeypatch.setattr(process, "handoff_foreground", verify_bound_socket)
    assert module.start(ROOT, tmp_path, Path(sys.executable), f"http://127.0.0.1:{port}") == 0


@pytest.mark.parametrize("concurrent", [False, True], ids=["single", "concurrent"])
def test_real_initialize_repeated_start_and_helper(tmp_path, concurrent):
    home = tmp_path / "home"
    home.mkdir()
    codex_home = home / ".codex"
    codex_home.mkdir()
    with socket.socket() as reserve:
        reserve.bind(("127.0.0.1", 0))
        port = reserve.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    helper = ROOT / "src/aiteam/mcp/http_headers.py"
    config = f'[mcp_servers.ai-team-os]\nurl = "{url}/mcp/"\n'
    (codex_home / "config.toml").write_text(config)
    (home / ".aiteam").mkdir(parents=True, exist_ok=True)  # the API never starts without a data directory
    temporary = tmp_path / "runtime-tmp"
    temporary.mkdir()
    env = dict(os.environ, HOME=str(home), CODEX_HOME=str(codex_home), TMPDIR=str(temporary),
               AITEAM_DB_PATH=str(tmp_path / "isolated.db"), PYTHONPATH=str(ROOT / "src"),
               FASTMCP_CHECK_FOR_UPDATES="off")
    env.pop("AITEAM_API_URL", None)
    command = [sys.executable, str(SCRIPT), "start"]
    log_path = tmp_path / "service.log"
    with log_path.open("w") as log:
        process = subprocess.Popen(command, env=env, stdout=log, stderr=log, start_new_session=True)
    processes = [process]
    race_log = tmp_path / "competing-service.log"
    if concurrent:
        with race_log.open("w") as log:
            processes.append(subprocess.Popen(command, env=env, stdout=log, stderr=log, start_new_session=True))
    try:
        with httpx.Client(base_url=url, trust_env=False, timeout=2) as client:
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                assert any(item.poll() is None for item in processes), log_path.read_text()
                try:
                    if client.get("/api/mcp/http-readiness").status_code == 200:
                        break
                except httpx.TransportError:
                    pass
                time.sleep(0.1)
            else:
                pytest.fail(log_path.read_text()[-5000:])
            assert (tmp_path / "isolated.db").is_file()
            duplicate = subprocess.run(command, env=env, capture_output=True, text=True, timeout=10)
            assert duplicate.returncode == 0, duplicate.stderr
            assert "复用已运行" in duplicate.stdout
            assert any(item.poll() is None for item in processes)
            if concurrent:
                deadline = time.monotonic() + 5
                while sum(item.poll() is None for item in processes) > 1 and time.monotonic() < deadline:
                    time.sleep(0.05)
                assert sum(item.poll() is None for item in processes) == 1
                combined = log_path.read_text() + race_log.read_text()
                assert combined.count("Application startup complete.") == 1, combined
            header_run = subprocess.run([sys.executable, str(helper), "--api-url", url],
                                        env=env, capture_output=True, text=True, timeout=10)
            assert header_run.returncode == 0, header_run.stderr
            headers = json.loads(header_run.stdout)
            headers["Accept"] = "application/json, text/event-stream"
            response = client.post("/mcp/", headers=headers, json={
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                           "clientInfo": {"name": "codex-start-test", "version": "1"}},
            })
            response.raise_for_status()
            if response.headers.get("content-type", "").startswith("application/json"):
                result = response.json()
            else:
                result = json.loads(next(line[5:] for line in response.text.splitlines() if line.startswith("data:")))
            assert result["result"]["serverInfo"]["name"] == "ai-team-os"
            session = response.headers["mcp-session-id"]
            client.delete("/mcp/", headers={**headers, "Mcp-Session-Id": session})
    finally:
        for item in processes:
            if item.poll() is None:
                os.killpg(item.pid, signal.SIGINT)
                item.wait(timeout=15)


def test_started_api_does_not_inherit_the_invoking_session_env(tmp_path):
    """`start` run from inside a session serves an API that holds none of its identity."""
    home = tmp_path / "home"
    codex_home = home / ".codex"
    codex_home.mkdir(parents=True)
    with socket.socket() as reserve:
        reserve.bind(("127.0.0.1", 0))
        port = reserve.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    (codex_home / "config.toml").write_text(f'[mcp_servers.ai-team-os]\nurl = "{url}/mcp/"\n')
    (home / ".aiteam").mkdir(parents=True, exist_ok=True)  # the API never starts without a data directory
    temporary = tmp_path / "runtime-tmp"
    temporary.mkdir()
    env = dict(os.environ, HOME=str(home), CODEX_HOME=str(codex_home), TMPDIR=str(temporary),
               AITEAM_DB_PATH=str(tmp_path / "isolated.db"), PYTHONPATH=str(ROOT / "src"),
               FASTMCP_CHECK_FOR_UPDATES="off", **FAKE_SESSION_ENV)
    env.pop("AITEAM_API_URL", None)
    log_path = tmp_path / "service.log"
    with log_path.open("w") as log:
        process = subprocess.Popen([sys.executable, str(SCRIPT), "start"], env=env,
                                   stdout=log, stderr=log, start_new_session=True)
    try:
        with httpx.Client(base_url=url, trust_env=False, timeout=2) as client:
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                assert process.poll() is None, log_path.read_text()
                try:
                    if client.get("/api/mcp/http-readiness").status_code == 200:
                        break
                except httpx.TransportError:
                    pass
                time.sleep(0.1)
            else:
                pytest.fail(log_path.read_text()[-5000:])
        listener = psutil.Process(process.pid)
        assert listener.cmdline()[1:3] == ["-m", "aiteam.runtime.serve"]
        api_names = initial_env_names(listener.pid)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGINT)
            process.wait(timeout=15)
    assert not set(FAKE_SESSION_ENV) & api_names, sorted(set(FAKE_SESSION_ENV) & api_names)
    assert {"HOME", "CODEX_HOME", "AITEAM_DB_PATH", "PYTHONPATH"} <= api_names


def test_start_preview_uses_shared_launcher_without_writing_runtime_state(tmp_path, monkeypatch, capsys):
    module = _module()
    monkeypatch.setenv("AITEAM_DB_PATH", str(tmp_path / "isolated.db"))
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    assert module.start(ROOT, tmp_path, Path(sys.executable), f"http://127.0.0.1:{port}", dry_run=True) == 0
    assert "-m aiteam.runtime.serve" in capsys.readouterr().out
    assert list(tmp_path.iterdir()) == []

