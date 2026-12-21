"""The API answers its health check while its database is congested: the session's
project query is retried, not skipped.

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
import socket
import urllib.request
from contextlib import contextmanager

import pytest

from tests.integration.service_machine import (
    StdioMCP,
    stop_process,
    wait_until,
)
from tests.integration.service_machine import machine as machine  # noqa: F401 - pytest fixture

pytestmark = pytest.mark.skipif(os.name != "posix", reason="SIGSTOP and POSIX process groups")


# The API's slots for requests that use the database (aiteam.api.middleware), less the
# one it reserves for hooks; a request past them queues for up to 30 seconds, then 503.
_DB_SLOTS = 4


@contextmanager
def _database_congested(port: int):
    """Every database slot of the API at *port* held by a write whose body never comes
    (the slot is taken before the body is read), until the block ends. A request that
    needs the database meanwhile waits out its queue; the health check does not queue."""
    stalled = []
    try:
        for _ in range(_DB_SLOTS):
            connection = socket.create_connection(("127.0.0.1", port), timeout=10)
            connection.sendall(f"POST /api/channels/team:stalled/messages HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                               "Content-Type: application/json\r\nContent-Length: 64\r\n\r\n{".encode())
            stalled.append(connection)
        wait_until(lambda: not _answers_in_time(port, "/api/teams", 1.0), 30, "every database slot to be taken")
        assert _answers_in_time(port, "/api/health", 5.0)
        yield
    finally:
        for connection in stalled:
            connection.close()


def _answers_in_time(port: int, path: str, timeout: float) -> bool:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}{path}", timeout=timeout) as response:
            response.read()
    except OSError:
        return False
    return True


def test_project_query_that_fails_under_congestion_is_retried_by_the_same_session(machine):
    """Recheck of batch 1 (P1-b), its reproduction: the session starts while the API is
    stopped; when it continues, the health check answers but the database is
    congested, so the project query the release runs times out. The session stays
    held instead of going on without its project; once the congestion clears, the
    same session's calls that name no project resolve the directory's one."""
    api = machine.start_api()
    machine.register(machine.port)
    project = machine.register_project("slow-api")
    stop_process(api.pid)
    session = StdioMCP(machine, "tmp-mcp")
    try:
        session.initialize()
        os.kill(api.pid, signal.SIGCONT)
        machine.wait_answering(api)
        with _database_congested(machine.port):
            congested = session.call_tool("team_list", {})
            assert congested.get("success") is False and "查询本会话所属项目没有成功" in congested["error"], congested
        listed = session.call_tool("task_list_project", {})
        assert "wall" in listed, listed
        sent = session.call_tool("channel_send", {"channel": "team:congested", "message": "after the congestion"})
        assert sent.get("success", True) is not False, sent
    finally:
        session.close()

    assert machine.stored_messages("team:congested") == [("after the congestion", project)]
    assert machine.events("api.autostart.skipped", reason="api_not_answering")
    assert len(machine.events("mcp.api_requests.released")) == 1
    assert machine.api_processes() == {api.pid}
