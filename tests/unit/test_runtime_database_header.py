"""Keep the selected database on the intended stdio requests."""

from __future__ import annotations

import json
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import quote

import pytest
from testlib import serve_in_background

from aiteam.mcp import _alwaysload, _base
from aiteam.types import RuntimeStatus


@pytest.mark.parametrize("connection", ["local", "manual", "http"])
def test_stdio_database_header_applies_to_tool_and_startup_requests(tmp_path, monkeypatch, connection):
    db = tmp_path / "选定的 数据.db"
    url = "http://127.0.0.1:12345"
    monkeypatch.setattr(_base, "_stdio_runtime", RuntimeStatus(
        ok=True, state="running", db_path=str(db), url=url,
    ))
    monkeypatch.setattr(_base, "_cc_session_id", lambda: "")
    monkeypatch.setattr(_base, "_api_hold", None)
    monkeypatch.delenv("AITEAM_API_URL", raising=False)
    if connection == "manual":
        monkeypatch.setenv("AITEAM_API_URL", url)
    scope = {"api_url": url} if connection == "http" else None
    requests = []

    @contextmanager
    def open_api(request, timeout):
        requests.append(request)
        yield SimpleNamespace(read=lambda: b'{"success":true,"tools":[]}')

    monkeypatch.setattr(_base, "open_api", open_api)
    monkeypatch.setattr(_alwaysload, "open_api", open_api)
    token = _base._http_request_context.set(scope)
    try:
        assert _base._api_call("POST", "/api/tasks", {"title": "test"})["success"]
        assert _alwaysload._fetch_always_load([]) == ([], "")
        _alwaysload._post_applied_event([], 1, "")
    finally:
        _base._http_request_context.reset(token)

    assert [request.method for request in requests] == ["POST", "GET", "POST"]
    expected = quote(str(db), safe="") if connection == "local" else None
    for request in requests:
        assert request.unredirected_hdrs.get("X-aiteam-database") == expected
        assert "X-aiteam-database" not in request.headers


def test_verified_stdio_request_does_not_follow_redirect(tmp_path, monkeypatch):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.path, self.headers.get("X-Aiteam-Database")))
            if self.path == "/api/teams":
                self.send_response(302)
                self.send_header("Location", "/another-service")
                self.end_headers()
            else:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"success":true}')

        def log_message(self, *args):
            pass

    monkeypatch.delenv("AITEAM_API_URL", raising=False)
    monkeypatch.setattr(_base, "_api_hold", None)
    db = tmp_path / "aiteam.db"
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as listener:
        monkeypatch.setattr(_base, "_stdio_runtime", RuntimeStatus(
            ok=True, state="running", db_path=str(db), url=f"http://127.0.0.1:{listener.server_port}",
        ))
        thread = serve_in_background(listener)
        try:
            assert not _base._api_call("GET", "/api/teams")["success"]
        finally:
            listener.shutdown()
            thread.join(timeout=5)

    assert requests == [("/api/teams", quote(str(db), safe=""))]


@pytest.mark.parametrize("declared,needs", [("1", None), ("3", "2"), (None, None)])
async def test_http_callback_preserves_the_client_contract_for_project_and_tool(tmp_path, monkeypatch, declared, needs):
    from starlette.datastructures import Headers

    from aiteam.mcp import _http_context
    from aiteam.paths import CONTRACT_HEADER, CONTRACT_NEEDS_HEADER

    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            calls.append((self.path, self.headers.get(CONTRACT_HEADER), self.headers.get(CONTRACT_NEEDS_HEADER)))
            self.send_response(200)
            self.end_headers()
            rows = [{"id": "p", "root_path": str(tmp_path)}] if self.path == "/api/projects" else []
            self.wfile.write(json.dumps({"success": True, "data": rows}).encode())

        def log_message(self, *args):
            pass

    async def downstream(_):
        return await _base._run_http_sync(_base._api_call, "GET", "/api/teams")

    headers = {"X-Aiteam-Project-Dir": quote(str(tmp_path))}
    if declared is not None:
        headers[CONTRACT_HEADER] = declared
    if needs is not None:
        headers[CONTRACT_NEEDS_HEADER] = needs
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as listener:
        request = SimpleNamespace(headers=Headers(headers), scope={"server": listener.server_address})
        monkeypatch.setattr(_http_context, "get_http_request", lambda: request)
        monkeypatch.setattr(_base, "_api_hold", None)
        thread = serve_in_background(listener)
        try:
            context = SimpleNamespace(message=SimpleNamespace(name="context_resolve"))
            response = await _http_context.HTTPProjectContext().on_call_tool(context, downstream)
            assert response["success"]
        finally:
            listener.shutdown()
            thread.join(timeout=5)
    assert calls == [("/api/projects", declared, needs), ("/api/teams", declared, needs)]
    assert _base._http_request_context.get() is None


def test_a_running_stdio_session_gets_the_typed_refusal_on_every_call(monkeypatch, tmp_path):
    from aiteam.api.contract import refusal

    denied = refusal("0", None)
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            calls.append(self.path)
            self.send_response(426)
            self.end_headers()
            self.wfile.write(denied.model_dump_json().encode())

        def log_message(self, *args):
            pass

    monkeypatch.delenv("AITEAM_API_URL", raising=False)
    monkeypatch.setattr(_base, "_api_hold", None)
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as listener:
        monkeypatch.setattr(_base, "_stdio_runtime", RuntimeStatus(
            ok=True, state="running", db_path=str(tmp_path / "test.db"), url=f"http://127.0.0.1:{listener.server_port}",
        ))
        thread = serve_in_background(listener)
        try:
            for _ in range(2):
                reply = _base._api_call("GET", "/api/teams")
                assert reply["_error_category"] == "contract_mismatch"
                assert reply["error"] == reply["hint"] == reply["detail"] == denied.detail
                assert reply["contract"] == denied.contract.model_dump()
                assert reply["service_version"] == denied.service_version
            assert _base._api_hold is None
        finally:
            listener.shutdown()
            thread.join(timeout=5)
    assert calls == ["/api/teams", "/api/teams"]
