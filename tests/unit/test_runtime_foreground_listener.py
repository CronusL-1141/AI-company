"""Socket reservation and the listening server's readiness boundary."""

from __future__ import annotations

import asyncio
import os
import socket
from contextlib import nullcontext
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


@pytest.mark.parametrize("starts", [True, False], ids=["ready", "failed"])
def test_only_ready_listener_notifies_application(monkeypatch, starts):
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
        serve_listener(listener, detached=True)

    assert events == (["startup", "publish"] if starts else ["startup"])
