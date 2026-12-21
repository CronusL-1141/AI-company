"""The local boundary on a real API process: uvicorn started the way the autostart starts it.

One server for the module, on port 0 in its own data directory, with no allowed names
configured (the shipped default). Requests are sent the way their real clients send
them: a hook POST like send_event.py, an MCP-style call through the urllib opener the
stdio MCP server uses, a tool call over the HTTP MCP transport at /mcp/, browser-style
requests with Origin or Sec-Fetch-Site, a raw WebSocket handshake. Writes are read back
through a fresh request or from the database file.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import quote

import pytest

from aiteam.local_access import ALLOWED_HOSTS_ENV
from aiteam.paths import api_url_for, open_api

ROOT = Path(__file__).resolve().parents[3]
_RUNNING = re.compile(rb"Uvicorn running on http://127\.0\.0\.1:(\d+)")
FOREIGN = "https://evil.example"

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="process groups")


class _StderrWatch:
    """Drains the server's stderr on a thread (a full pipe would stall the server) and
    hands over the port from uvicorn's ready line."""

    def __init__(self, stream) -> None:
        self.stream = stream
        self.seen: list[bytes] = []
        self.port: int | None = None
        self.ready = threading.Event()
        self.thread = threading.Thread(target=self._drain, daemon=True)
        self.thread.start()

    def _drain(self) -> None:
        for line in iter(self.stream.readline, b""):
            self.seen.append(line)
            found = _RUNNING.search(line)
            if found and self.port is None:
                self.port = int(found.group(1))
                self.ready.set()
        self.ready.set()  # EOF: the server died before it was ready

    def wait_for_port(self, timeout: float = 60.0) -> int:
        self.ready.wait(timeout)
        assert self.port is not None, "uvicorn did not start:\n" + b"".join(self.seen).decode(errors="replace")[-3000:]
        return self.port


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    """(port, database path, work directory) of the module's API process."""
    root = tmp_path_factory.mktemp("boundary")
    data, work = root / "data", root / "work"
    data.mkdir()
    work.mkdir()
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "AITEAM_DATA_DIR": str(data),
           "AITEAM_DB_PATH": str(data / "aiteam.db"), "AITEAM_DIAGNOSTICS_ENABLED": "0"}
    env.pop(ALLOWED_HOSTS_ENV, None)
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "aiteam.api.app:create_app", "--factory",
         "--host", "127.0.0.1", "--port", "0", "--log-level", "info"],
        env=env, cwd=data, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        start_new_session=True)
    watch = _StderrWatch(process.stderr)
    try:
        yield watch.wait_for_port(), data / "aiteam.db", work
    finally:
        os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(15)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(5)
        watch.thread.join(5)
        process.stderr.close()


def _request(port: int, method: str, path: str, headers: dict[str, str], body: dict | None = None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        payload = json.dumps(body).encode() if body is not None else None
        connection.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        for name, value in {"Host": f"127.0.0.1:{port}", **headers}.items():
            connection.putheader(name, value)
        if payload is not None:
            connection.putheader("Content-Type", "application/json")
            connection.putheader("Content-Length", str(len(payload)))
        connection.endheaders(payload)
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        connection.close()


def _project_names(port: int) -> list[str]:
    status, _, body = _request(port, "GET", "/api/projects", {})
    assert status == 200, body
    return [project["name"] for project in json.loads(body)["data"]]


def _handshake(port: int, headers: dict[str, str]) -> int:
    """The status of a WebSocket handshake; only the status line is read (101 keeps the socket open)."""
    lines = {"Host": f"127.0.0.1:{port}", "Connection": "Upgrade", "Upgrade": "websocket",
             "Sec-WebSocket-Version": "13", "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==", **headers}
    head = "GET /ws/events HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in lines.items()) + "\r\n"
    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        sock.sendall(head.encode())
        return int(sock.recv(64).split(b" ", 2)[1])


def _landed(database: Path, marker: str, timeout: float = 10.0) -> bool:
    """Whether a tool call carrying ``marker`` is recorded (ingest may finish after the answer)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        con = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
        try:
            if con.execute("SELECT count(*) FROM agent_activities WHERE input_summary LIKE ?",
                           (f"%{marker}%",)).fetchone()[0]:
                return True
        finally:
            con.close()
        time.sleep(0.05)
    return False


def _settings_rows(database: Path, project_id: str) -> int:
    con = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    try:
        return con.execute("SELECT count(*) FROM ecosystem_project_settings WHERE project_id = ?",
                           (project_id,)).fetchone()[0]
    finally:
        con.close()


def _mcp(port: int, headers: dict[str, str], message: dict) -> tuple[int, dict, dict | None]:
    """One JSON-RPC message to the HTTP MCP transport: (status, response headers, the reply or None)."""
    status, answer_headers, body = _request(
        port, "POST", "/mcp/", {"Accept": "application/json, text/event-stream", **headers}, message)
    replies = [json.loads(line[5:]) for line in body.decode().splitlines() if line.startswith("data:")]
    if not replies and body.startswith(b"{"):
        replies = [json.loads(body)]
    return status, {k.lower(): v for k, v in answer_headers.items()}, (replies[0] if replies else None)


def test_hook_post_without_origin_lands(server):
    port, database, _ = server
    marker = f"boundary-{uuid.uuid4().hex[:12]}"
    # A session in a registered project has a Leader, whose tool calls are recorded.
    status, _, body = _request(port, "POST", "/api/projects", {}, {"name": marker, "root_path": f"/work/{marker}"})
    assert status == 201, body
    event = {"hook_event_name": "PreToolUse", "session_id": marker, "cwd": f"/work/{marker}",
             "tool_name": "Bash", "tool_input": {"command": f"echo {marker}"}, "tool_use_id": marker}
    status, _, body = _request(port, "POST", "/api/hooks/event", {}, event)
    assert status == 200, body
    assert _landed(database, marker)


def test_mcp_style_write_without_origin_lands_and_reads_back(server):
    port, _, _ = server
    request = urllib.request.Request(
        f"{api_url_for(port)}/api/projects", method="POST",
        data=json.dumps({"name": "via-mcp", "root_path": "/work/via-mcp"}).encode(),
        headers={"Content-Type": "application/json"})
    with open_api(request, timeout=10) as response:
        assert response.status == 201
    assert "via-mcp" in _project_names(port)


def test_a_tool_call_over_http_mcp_passes_and_a_browser_one_does_not(server):
    port, _, work = server
    status, _, body = _request(port, "POST", "/api/projects", {}, {"name": "via-http-mcp", "root_path": str(work)})
    assert status == 201, body
    project_id = json.loads(body)["data"]["id"]
    scope = {"X-Aiteam-Project-Dir": quote(str(work), safe="/:.-_\\")}
    initialize = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                  "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                             "clientInfo": {"name": "boundary-test", "version": "1"}}}

    assert _mcp(port, {**scope, "Origin": FOREIGN}, initialize)[0] == 403
    assert _mcp(port, {**scope, "Sec-Fetch-Site": "cross-site"}, initialize)[0] == 403

    status, headers, reply = _mcp(port, scope, initialize)
    assert status == 200 and reply["result"]["serverInfo"]["name"] == "ai-team-os", reply
    session = {**scope, "Mcp-Session-Id": headers["mcp-session-id"]}
    assert _mcp(port, session, {"jsonrpc": "2.0", "method": "notifications/initialized"})[0] == 202
    status, _, reply = _mcp(port, session, {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                            "params": {"name": "context_resolve", "arguments": {}}})
    assert status == 200 and reply["result"].get("isError") is not True, reply
    assert reply["result"]["structuredContent"]["project"]["id"] == project_id


def test_foreign_host_is_refused(server):
    port, _, _ = server
    status, _, body = _request(port, "GET", "/api/health", {"Host": f"evil.example:{port}"})
    assert status == 400, body


def test_cross_site_write_is_refused_and_leaves_nothing(server):
    port, _, _ = server
    for headers in ({"Origin": FOREIGN}, {"Sec-Fetch-Site": "cross-site"}):
        status, _, body = _request(port, "POST", "/api/projects", headers,
                                   {"name": "cross-site", "root_path": "/work/cross-site"})
        assert status == 403, body
    assert "cross-site" not in _project_names(port)


def test_cross_site_get_that_writes_leaves_no_row(server):
    port, database, _ = server
    status, _, body = _request(port, "POST", "/api/projects", {}, {"name": "settings", "root_path": "/work/s"})
    project_id = json.loads(body)["data"]["id"]
    path = f"/api/ecosystem/projects/{project_id}/settings"
    status, _, body = _request(port, "GET", path, {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "no-cors"})
    assert status == 403, body
    assert _settings_rows(database, project_id) == 0
    status, _, body = _request(port, "GET", path, {})
    assert status == 200, body
    assert _settings_rows(database, project_id) == 1


def test_dashboard_write_from_its_own_origin_lands(server):
    port, _, _ = server
    status, _, body = _request(port, "POST", "/api/projects",
                               {"Origin": f"http://127.0.0.1:{port}", "Sec-Fetch-Site": "same-origin"},
                               {"name": "via-dashboard", "root_path": "/work/via-dashboard"})
    assert status == 201, body
    assert "via-dashboard" in _project_names(port)


def test_websocket_handshake_is_judged_by_host_site_and_origin(server):
    port, _, _ = server
    assert _handshake(port, {}) == 101
    assert _handshake(port, {"Origin": f"http://127.0.0.1:{port}"}) == 101
    assert _handshake(port, {"Origin": FOREIGN}) == 403
    assert _handshake(port, {"Sec-Fetch-Site": "cross-site"}) == 403
    assert _handshake(port, {"Host": f"evil.example:{port}"}) == 403
