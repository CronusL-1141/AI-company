"""Socket reservation and the listening server's readiness boundary."""

from __future__ import annotations

import asyncio
import os
import signal
import socket
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
import uvicorn

from aiteam.paths import API_HOST, api_url_for
from aiteam.runtime.foreground import bind_listener, serve_listener


@pytest.mark.parametrize("host", [
    pytest.param(API_HOST, id="ipv4"),
    pytest.param("::1", id="ipv6", marks=pytest.mark.skipif(not socket.has_ipv6, reason="no IPv6")),
])
def test_reservation_owns_port_until_socket_closes(host):
    with bind_listener(host, 0) as listener:
        port = listener.getsockname()[1]
        with pytest.raises(OSError), bind_listener(host, port):
            pass

    with bind_listener(host, port) as replacement:
        assert replacement.getsockname()[:2] == (host, port)


@pytest.mark.parametrize("manager", ["on_demand", "resident"])
@pytest.mark.parametrize("starts", [True, False], ids=["ready", "failed"])
def test_only_ready_listener_notifies_application(monkeypatch, starts, manager):
    events = []
    monkeypatch.setattr(os, "environ", os.environ.copy())
    monkeypatch.setenv("CODEX_THREAD_ID", "caller-thread")

    async def notify():
        events.append("publish")

    async def startup(server, sockets):
        assert sockets == [listener]
        assert server.config.workers == 1
        assert server.config.access_log
        assert server.config.timeout_graceful_shutdown == 5
        assert os.environ["AITEAM_RUNTIME_URL"] == api_url_for(listener.getsockname()[1])
        assert "CODEX_THREAD_ID" not in os.environ
        events.append("startup")
        server.started = starts

    def run(server, sockets):
        server.lifespan = SimpleNamespace(state={"publish_runtime_address": notify})
        asyncio.run(server.startup(sockets))

    monkeypatch.setattr(uvicorn.Server, "startup", startup)
    monkeypatch.setattr(uvicorn.Server, "run", run)
    with bind_listener(API_HOST, 0) as listener, (nullcontext() if starts else pytest.raises(SystemExit)):
        serve_listener(listener, manager=manager)

    assert events == (["startup", "publish"] if starts else ["startup"])


# The login job's own entry, with a stand-in API that keeps an event stream open the way
# the MCP route does for a Codex window. Only the length of the limit is shortened.
_LOGIN_JOB = """
import asyncio, os, sys, types
from contextlib import contextmanager
from pathlib import Path
from aiteam.desktop import login_state, resident, selection
from aiteam.runtime import foreground, process

async def api(scope, receive, send):
    if scope["type"] == "lifespan":
        while True:
            message = await receive()
            await send({"type": message["type"] + ".complete"})
            if message["type"] == "lifespan.shutdown":
                return
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"open", "more_body": True})
    await asyncio.sleep(3600)

sys.modules["aiteam.api.app"] = types.SimpleNamespace(create_app=lambda: api)
foreground._UNATTENDED_STOP_SECONDS = 0.2
listener = foreground.bind_listener("127.0.0.1", 0)
port = listener.getsockname()[1]

@contextmanager
def prepared(*args, manager, **kwargs):
    assert manager == "resident"
    yield listener, None, dict(os.environ)

process.prepare_foreground = prepared
process.stderr_path = lambda: Path(sys.argv[1])
login_state.preference = lambda root: types.SimpleNamespace(
    enabled=True, database=None, url=f"http://127.0.0.1:{port}")
selection.owns = lambda *_: True
print(port, flush=True)
resident.serve(Path())
"""


@pytest.mark.skipif(os.name != "posix", reason="the Windows task scheduler ends the process without a signal")
def test_login_service_drops_an_open_event_stream_when_asked_to_stop(tmp_path):
    log = tmp_path / "stderr.log"
    with subprocess.Popen([sys.executable, "-c", _LOGIN_JOB, str(log)], stdout=subprocess.PIPE, text=True,
                          env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src")}) as job:
        try:
            port = int(job.stdout.readline())
            with socket.create_connection((API_HOST, port), timeout=20) as codex:
                codex.sendall(b"GET /mcp/ HTTP/1.1\r\nHost: localhost\r\n\r\n")
                received = b""
                while b"open" not in received:
                    received += codex.recv(4096)
                job.send_signal(signal.SIGTERM)
                job.wait(timeout=10)
        finally:
            job.kill()
    assert "graceful shutdown exceeded" in log.read_text(), "the stream was still open when the stop arrived"
