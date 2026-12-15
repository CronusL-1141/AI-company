"""A stdio MCP session holds what needs its API while the API cannot serve it
(task fe83124f; docs/shared-local-service-design.md 4.9).

The autostart found the address silent, or held by another program. One readiness
check sits on the two ways a tool needs the API: reading the session's project
(_resolve_project_id) and sending a request (_api_call). Until the address answers a
health check, a request answers the autostart's report and nothing is sent there;
once it answers, the project query the startup skipped runs, and only a settled query
(a project matched, or none did) ends the hold. A query that fails keeps the session
held for the next call to retry. Tools that need no API run as before.

Tool calls go through the server's own MCP entry (FastMCP's in-memory client on
aiteam.mcp.server.mcp) to real loopback HTTP on a random port, found through the port
file in a temporary data directory, the way a session finds its API.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import socketserver
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastmcp import Client
from testlib import serve_in_background

from aiteam.api.contract import refusal
from aiteam.mcp import _base, server
from aiteam.paths import API_CONTRACT, CONTRACT_HEADER
from aiteam.runtime.transport import with_local_client
from aiteam.types import ContractWindow

ROOT = Path(__file__).resolve().parents[2]
REPORT = "原服务端口 1 已被其他程序占用，已有连接地址未更改，没有另起服务。结束占用该端口的程序后重开会话即可。"
PROJECT = "11111111-2222-3333-4444-555555555555"


class Address:
    """What listens at the session's API address: another program (404 to everything)
    until ``api`` is set, then an API that knows the current directory's project.
    ``failing_project_queries`` of its project queries answer 503 (a congested
    database), each after ``project_query_delay`` seconds. While ``window`` is set, the
    API refuses every request but health whose contract is outside it, with the
    service's own refusal (aiteam.api.contract)."""

    def __init__(self) -> None:
        self.api = False
        self.window: ContractWindow | None = None
        self.failing_project_queries = 0
        self.project_query_delay = 0.0
        self.requests: list[tuple[str, str, str, dict]] = []  # (method, path, X-Project-Id, body)
        self.lock = threading.Lock()

    def seen(self) -> list[str]:
        with self.lock:
            return [f"{method} {path}" for method, path, _, _ in self.requests]

    def sent(self, prefix: str) -> list[tuple[str, str, dict]]:
        """(path, X-Project-Id, body) of the requests whose path starts with *prefix*."""
        with self.lock:
            return [(path, project, body) for _, path, project, body in self.requests if path.startswith(prefix)]


def _answer(handler: BaseHTTPRequestHandler, status: int, body: dict | None) -> None:
    payload = json.dumps(body).encode() if body is not None else b""
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(payload)))
    handler.end_headers()
    handler.wfile.write(payload)


@pytest.fixture
def address(tmp_path, monkeypatch):
    found = Address()
    here = os.getcwd()  # the directory the registered project holds

    class Handler(BaseHTTPRequestHandler):
        def answer(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length)) if length else {}
            with found.lock:
                found.requests.append((self.command, self.path, self.headers.get("X-Project-Id", ""), body))
            if not found.api:
                return _answer(self, 404, None)
            if self.path == "/api/health":
                return _answer(self, 200, {"status": "ok", "version": "test"})
            refused = found.window and refusal(self.headers.get(CONTRACT_HEADER), None, found.window)
            if refused:
                return _answer(self, 426, refused.model_dump(mode="json"))
            if self.path == "/api/projects":
                threading.Event().wait(found.project_query_delay)
                with found.lock:
                    failing = found.failing_project_queries > 0
                    found.failing_project_queries -= failing
                if failing:
                    return _answer(self, 503, {"detail": "数据库繁忙"})
                return _answer(self, 200, {"success": True, "data": [
                    {"id": PROJECT, "name": "here", "root_path": here}], "total": 1})
            return _answer(self, 200, {"success": True})

        do_GET = do_POST = answer  # noqa: N815 - the http.server hook names

        def log_message(self, *args):
            pass

    class Server(ThreadingHTTPServer):
        request_queue_size = 64  # the racing calls connect at once

    http_server = Server(("127.0.0.1", 0), Handler)
    thread = serve_in_background(http_server)
    monkeypatch.setenv("AITEAM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    for name in ("AITEAM_API_URL", "CLAUDE_PROJECT_DIR", "CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "api_port.txt").write_text(str(http_server.server_port))
    # The session's state, restored afterwards.
    monkeypatch.setattr(_base, "_session_project_id", "")
    monkeypatch.setattr(_base, "_api_hold", None)
    try:
        yield found
    finally:
        http_server.shutdown()
        http_server.server_close()
        thread.join(timeout=5)


async def _call(client: Client, name: str, arguments: dict) -> dict:
    """What the host reads back: the structured answer, or an error result's text."""
    result = await client.call_tool(name, arguments, raise_on_error=False)
    if result.is_error:
        return {"tool_error": result.content[0].text}
    return result.structured_content


def _held() -> bool:
    return _base._api_hold is not None and not _base._api_hold.released


async def test_held_tool_answers_the_report_before_it_reads_its_defaults(address):
    _base.hold_api_requests(REPORT, resolve_project=True)
    async with Client(server.mcp) as client:
        listed = await _call(client, "task_list_project", {})
        created = await _call(client, "task_create", {"title": "held"})
        sent = await _call(client, "channel_send", {"channel": "team-x", "message": "hi"})
    # The report, not "未找到活跃项目": the call waited for the API, not for a project.
    assert listed == created == sent == {"tool_error": REPORT}
    # Only health checks reached the other program: no business request, no project query.
    assert set(address.seen()) == {"GET /api/health"}
    assert _held() and _base._session_project_id == ""


async def test_calls_without_a_project_use_the_one_resolved_once_the_api_answers(address):
    _base.hold_api_requests(REPORT, resolve_project=True)
    address.api = True  # the API is back at the address (another session started it)
    async with Client(server.mcp) as client:
        listed = await _call(client, "task_list_project", {})
        sent = await _call(client, "channel_send", {"channel": "team-x", "message": "hi"})
    assert listed == {"success": True} and sent == {"success": True}
    assert address.seen()[:2] == ["GET /api/health", "GET /api/projects"]
    [(wall, _, _)] = address.sent("/api/projects/")
    assert wall.startswith(f"/api/projects/{PROJECT}/task-wall?")
    [(_, header, body)] = address.sent("/api/channels/")
    assert body["project_id"] == PROJECT and header == PROJECT
    assert not _held()


async def test_a_failed_project_query_keeps_the_session_held_for_the_next_call(address):
    _base.hold_api_requests(REPORT, resolve_project=True)
    address.api = True
    address.failing_project_queries = 1  # the health answer is back, the database is not
    async with Client(server.mcp) as client:
        congested = await _call(client, "team_list", {})
        assert congested["success"] is False and "查询本会话所属项目没有成功" in congested["error"], congested
        assert _held() and _base._session_project_id == ""
        assert address.sent("/api/teams") == []  # nothing went out without its project
        sent = await _call(client, "channel_send", {"channel": "team-x", "message": "after"})
    assert sent == {"success": True}
    assert address.seen().count("GET /api/projects") == 2
    [(_, _, body)] = address.sent("/api/channels/")
    assert body == {"sender": "agent", "content": "after", "mentions": [], "project_id": PROJECT}
    assert not _held()


async def test_a_project_query_that_finds_no_project_ends_the_hold(address, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)  # no registered project holds this directory
    _base.hold_api_requests(REPORT, resolve_project=True)
    address.api = True
    async with Client(server.mcp) as client:
        listed = await _call(client, "task_list_project", {})
    assert listed["error"].startswith("未找到活跃项目"), listed
    assert not _held()


async def test_calls_racing_the_release_query_the_project_once(address):
    _base.hold_api_requests(REPORT, resolve_project=True)
    address.api = True
    address.project_query_delay = 0.3  # the racing calls arrive while it runs
    async with Client(server.mcp) as client:
        results = await asyncio.gather(*(_call(client, "task_list_project", {}) for _ in range(8)))
    assert results == [{"success": True}] * 8
    assert address.seen().count("GET /api/projects") == 1
    # Every call after the release carries the project it resolved.
    assert {path.split("/")[3] for path, _, _ in address.sent("/api/projects/")} == {PROJECT}


def test_calls_waiting_on_a_failing_project_query_share_its_answer(address):
    """Under congestion each project query waits out its timeout: calls that arrive
    while one runs answer its outcome instead of queueing a query each."""
    _base.hold_api_requests(REPORT, resolve_project=True)
    address.api = True
    address.failing_project_queries = 10
    address.project_query_delay = 0.5  # the others reach the check while this one runs
    start = threading.Barrier(4)
    answers = []

    def call():
        start.wait()
        answers.append(_base.api_ready_answer())

    threads = [threading.Thread(target=call) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert len(answers) == 4 and all("查询本会话所属项目没有成功" in answer["error"] for answer in answers)
    assert address.seen().count("GET /api/projects") == 1
    assert _held()


async def test_health_check_while_held_gives_the_report_as_its_hint(address):
    _base.hold_api_requests(REPORT, resolve_project=True)
    async with Client(server.mcp) as client:
        health = await _call(client, "os_health_check", {})
    assert health["status"] == "unhealthy"
    assert health["hint"] == REPORT and "os_restart_api" not in health["hint"]
    assert address.seen() == ["GET /api/health"]


# ---- a service that refuses this session's interface contract (review of batch 3) ----

# A service one generation ahead that no longer serves this session's.
NEWER_SERVICE = ContractWindow(current=API_CONTRACT + 1, oldest_client=API_CONTRACT + 1)


async def test_a_project_query_refused_for_the_contract_holds_the_session_until_it_is_served(address):
    """The startup's project query is refused: the session is held with the service's
    line, a health check reports the interface incompatible without advising a restart,
    and nothing but the project query goes on. Once the service serves the session, the
    project is resolved before the call goes out."""
    address.api = True
    address.window = NEWER_SERVICE
    denied = refusal(str(API_CONTRACT), None, NEWER_SERVICE)
    line = with_local_client(denied).detail
    assert line.startswith(denied.detail)
    assert str(ROOT / "src") in line and "pip install -e" in line
    assert _base.start_session_project() is False
    async with Client(server.mcp) as client:
        sent = await _call(client, "channel_send", {"channel": "team-x", "message": "refused"})
        health = await _call(client, "os_health_check", {})
        assert sent == {"tool_error": line}
        assert health["status"] == "incompatible" and health["error"] == health["hint"] == line, health
        assert _held() and address.sent("/api/channels/") == [] and address.sent("/api/teams") == []
        address.window = None  # the service is updated
        sent = await _call(client, "channel_send", {"channel": "team-x", "message": "served"})
    assert sent == {"success": True} and not _held()
    [(_, header, body)] = address.sent("/api/channels/")
    assert body["project_id"] == PROJECT and header == PROJECT


def test_a_session_whose_project_query_is_served_goes_on_unheld(address):
    address.api = True
    assert _base.start_session_project() is True
    assert _base._session_project_id == PROJECT and _base._api_hold is None


# ---- what needs no API runs while held (spot check of the second review fix) ----


async def test_dismissing_registration_while_held_keeps_the_choice_and_queues_the_notice(address, tmp_path):
    _base.hold_api_requests(REPORT, resolve_project=True)
    async with Client(server.mcp) as client:
        dismissed = await _call(client, "dismiss_project_registration", {"cwd": str(tmp_path)})
    assert dismissed["success"] is True and dismissed["notice"] == "queued", dismissed
    # Read back from the files: the folder is on the dismiss list, the notice waits for the next hook fetch.
    stored = json.loads((tmp_path / "dismissed_projects.json").read_text(encoding="utf-8"))
    assert dismissed["cwd"] in stored["dismissed"]
    [record] = [json.loads(line) for line in (tmp_path / "notice-local.codex.jsonl").read_text().splitlines()]
    assert record["kind"] == "notice_dismiss" and record["source"] == "dismiss_project_registration"
    assert address.seen() == ["GET /api/health"]


async def test_config_change_preview_while_held(address, tmp_path):
    (tmp_path / "install_path.txt").write_text(str(ROOT))  # a source install of this checkout
    _base.hold_api_requests(REPORT, resolve_project=True)
    async with Client(server.mcp) as client:
        preview = await _call(client, "os_config_change", {"change": "sync_installed_copies"})
    assert preview["mode"] == "preview" and preview["targets"], preview
    assert address.seen() == []


async def test_ecosystem_scan_dry_run_while_held(address, monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))  # no gh: every query fails fast, offline
    _base.hold_api_requests(REPORT, resolve_project=True)
    async with Client(server.mcp) as client:
        scan = await _call(client, "ecosystem_scan", {"dry_run": True})
    assert scan["dry_run"] is True and scan["would_process"] == 0 and scan["errors"], scan
    assert address.seen() == []


def test_session_that_is_not_held_sends_requests_as_before(address):
    address.api = True
    assert _base.api_ready_answer() is None
    assert _base._api_call("GET", "/api/teams") == {"success": True}
    assert address.seen() == ["GET /api/teams"]


# ---- the one health probe (aiteam.mcp._base.api_health_version) ----


class _Greeting(socketserver.BaseRequestHandler):
    """Another protocol's server: it greets first, as SMTP does, and never speaks HTTP."""

    def handle(self):
        self.request.sendall(b"220 mail.example ESMTP ready\r\n")
        self.request.settimeout(5)
        try:
            self.request.recv(4096)
        except OSError:
            pass


class _Silent(socketserver.BaseRequestHandler):
    """A listener that never answers (a stopped process keeps its socket)."""

    def handle(self):
        self.request.settimeout(5)
        try:
            self.request.recv(4096)
            self.request.recv(4096)
        except OSError:
            pass


class _NoVersion(BaseHTTPRequestHandler):
    """Another program's HTTP server whose health answer names no version."""

    def do_GET(self):  # noqa: N802
        _answer(self, 200, {"status": "ok"})

    def log_message(self, *args):
        pass


class _Threaded(socketserver.ThreadingTCPServer):
    daemon_threads = True


def _closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture(params=["not_http", "silent", "no_version", "refused"])
def unusable_port(request):
    if request.param == "refused":
        yield _closed_port()
        return
    handler = {"not_http": _Greeting, "silent": _Silent, "no_version": _NoVersion}[request.param]
    listener = (ThreadingHTTPServer if handler is _NoVersion else _Threaded)(("127.0.0.1", 0), handler)
    thread = serve_in_background(listener)
    try:
        yield listener.server_address[1]
    finally:
        listener.shutdown()
        listener.server_close()
        thread.join(timeout=5)


def test_every_unusable_answer_is_a_failed_health_probe(unusable_port):
    url = f"http://127.0.0.1:{unusable_port}"
    assert _base.api_health_version(url, 0.5) is None


def test_held_session_whose_address_speaks_another_protocol_answers_the_report(address, monkeypatch):
    listener = _Threaded(("127.0.0.1", 0), _Greeting)
    thread = serve_in_background(listener)
    monkeypatch.setenv("AITEAM_API_URL", f"http://127.0.0.1:{listener.server_address[1]}")
    try:
        _base.hold_api_requests(REPORT, resolve_project=True)
        held = _base._api_call("POST", "/api/channels/team-x/messages", {"content": "hi"})
        assert held["success"] is False and held["error"] == REPORT, held
        assert asyncio.run(_gate_answer("channel_send")) == {"tool_error": REPORT}
    finally:
        listener.shutdown()
        listener.server_close()
        thread.join(timeout=5)


async def _gate_answer(name: str) -> dict:
    async with Client(server.mcp) as client:
        return await _call(client, name, {"channel": "team-x", "message": "hi"})
