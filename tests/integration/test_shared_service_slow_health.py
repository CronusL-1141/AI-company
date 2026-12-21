"""The health check answers, but slowly: a session starting meanwhile reuses the service.

Part of 7.2 "API 应答慢" of docs/shared-local-service-design.md (batch 1, task fe83124f):
the API stops answering (SIGSTOP: it keeps its listening socket, connections still
complete, nothing replies) while clients start. No client starts a second API, moves
the address or stops the silent one; once it continues, every client uses it.

The cases of 7.2 are split by situation over several files, so a run that hands out
whole files runs them side by side: most of their time is spent waiting out the
product's decision windows.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from datetime import datetime

import psutil
import pytest

from tests.integration.service_machine import (
    StdioMCP,
    channel_messages,
    stop_process,
    wait_until,
)
from tests.integration.service_machine import machine as machine  # noqa: F401 - pytest fixture

pytestmark = pytest.mark.skipif(os.name != "posix", reason="SIGSTOP and POSIX process groups")


_DELAYED_HEALTH_API = """
import asyncio
import sys
from pathlib import Path

import uvicorn
from aiteam.api.app import create_app

port, delay_flag, delay = sys.argv[1:]
app = create_app()


@app.middleware("http")
async def delay_health(request, call_next):
    if request.url.path == "/api/health" and Path(delay_flag).exists():
        await asyncio.sleep(float(delay))
    return await call_next(request)


uvicorn.run(app, host="127.0.0.1", port=int(port))
"""


def _start_api_with_slow_health(machine, delay=1.5):
    delay_flag = machine.root / "delay-health"
    with (machine.root / "api-stderr.log").open("ab") as output:
        api = subprocess.Popen(
            [sys.executable, "-c", _DELAYED_HEALTH_API, str(machine.port), str(delay_flag), str(delay)],
            cwd=machine.root, env=machine.env("tmp-api"), stdin=subprocess.DEVNULL,
            stdout=output, stderr=output,
        )
    machine.wait_answering(api)
    delay_flag.touch()
    return api


def _assert_original_api_served_message(machine, api, message):
    assert channel_messages(machine.port, "team:slow-health") == [message]
    assert machine.listeners() == {api.pid}
    assert machine.port_file() == str(machine.port)
    assert not machine.events("api.autostart.spawn_attempt")
    assert not machine.events("api.termination.requested")


@pytest.mark.parametrize("delay", [1.5, 4.0], ids=["1.5-seconds", "4-seconds"])
def test_stdio_start_reuses_service_when_health_answers_within_the_budget(machine, delay):
    api = _start_api_with_slow_health(machine, delay)
    mcp = StdioMCP(machine, "tmp-mcp", wait=15)
    try:
        mcp.initialize()
        assert not machine.events("api.autostart.skipped"), machine.debug_log()
        reuse = wait_until(lambda: machine.events("api.autostart.reused", target_pid=api.pid),
                           5, "stdio startup to reuse the API")
        began, = machine.events("api.autostart.begin")
        elapsed = datetime.fromisoformat(reuse[0]["timestamp"]) - datetime.fromisoformat(began["timestamp"])
        assert elapsed.total_seconds() < 15, elapsed
        sent = mcp.answer("channel_send", {"channel": "team:slow-health", "message": "reused",
                                          "sender": "mcp", "project_id": "slow-health"})
        assert sent.get("success") is True, sent
    finally:
        mcp.close()

    _assert_original_api_served_message(machine, api, "reused")


def test_held_stdio_session_reuses_service_when_health_resumes_slowly(machine):
    api = _start_api_with_slow_health(machine)
    stop_process(api.pid)
    mcp = StdioMCP(machine, "tmp-mcp", wait=0.25)
    try:
        mcp.initialize()
        assert machine.events("api.autostart.skipped", reason="api_not_answering", target_pid=api.pid)
        assert psutil.Process(api.pid).status() == psutil.STATUS_STOPPED
        os.kill(api.pid, signal.SIGCONT)
        sent = mcp.answer("channel_send", {"channel": "team:slow-health", "message": "resumed",
                                          "sender": "mcp", "project_id": "slow-health"})
        assert sent.get("success") is True, sent
    finally:
        mcp.close()

    _assert_original_api_served_message(machine, api, "resumed")
