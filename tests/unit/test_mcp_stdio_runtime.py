"""A held stdio session rediscovers its database before resuming tool calls."""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from urllib.error import HTTPError
from urllib.parse import quote

from testlib import serve_in_background

from aiteam import runtime
from aiteam.mcp import _base, _stdio_lifecycle, entry, server
from aiteam.types import RuntimeStatus


def test_console_uses_verified_database_and_retries_failed_project_before_a_write(tmp_path, monkeypatch):
    db = tmp_path / "aiteam.db"
    chosen = quote(str(db), safe="")
    project = "11111111-2222-3333-4444-555555555555"
    requests = []
    writes = []
    inspections = []

    class Handler(BaseHTTPRequestHandler):
        def answer(self):
            if self.command == "POST":
                # Consume the request body before closing the HTTP/1.0 connection.
                writes.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            requests.append((self.command, self.path, self.headers.get("X-Aiteam-Database"),
                             self.headers.get("X-Project-Id")))
            payload = {"success": True}
            code = 200
            if self.path == "/api/projects":
                if len(requests) == 1:
                    code, payload = 503, {"detail": "busy"}
                else:
                    payload["data"] = [{"id": project, "root_path": str(tmp_path)}]
            body = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = answer  # noqa: N815 - http.server hook names

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as listener:
        url = f"http://127.0.0.1:{listener.server_port}"
        blocked = RuntimeStatus(ok=False, state="starting", reason="api_not_answering",
                                message="本机服务没有应答", db_path=str(db), url=url)
        ready = RuntimeStatus(ok=True, state="running", db_path=str(db), url=url)
        conflicting = blocked.model_copy(update={
            "state": "conflict", "reason": "db_mismatch", "message": "该地址的服务使用另一份数据库",
        })
        observed = iter([conflicting, ready, ready])
        starts = []

        def ensure(**kwargs):
            starts.append(kwargs)
            return blocked

        def inspect(**kwargs):
            inspections.append(kwargs)
            return next(observed)

        async def run_stdio(mcp):
            assert mcp is server.mcp
            assert requests == []  # startup reaches the MCP handshake without REST project or warm-up requests
            answer = _base._api_call("POST", "/api/tasks", {"title": "example"})
            assert answer["_error_category"] == "db_mismatch"
            assert requests == []
            answer = _base._api_call("POST", "/api/tasks", {"title": "example"})
            assert "查询本会话所属项目没有成功" in answer["error"]
            assert requests == [("GET", "/api/projects", chosen, None)]
            assert _base._api_call("POST", "/api/tasks", {"title": "example"}) == {"success": True}

        monkeypatch.setattr(runtime, "ensure", ensure)
        monkeypatch.setattr(runtime, "inspect", inspect)
        monkeypatch.setattr(_stdio_lifecycle, "run_stdio_server", run_stdio)
        monkeypatch.setattr(_base, "_api_hold", None)
        monkeypatch.setattr(_base, "_stdio_runtime", None)
        monkeypatch.setattr(_base, "_session_project_id", "")
        monkeypatch.setenv("AITEAM_DB_PATH", str(tmp_path / "unrelated.db"))
        monkeypatch.delenv("AITEAM_API_URL", raising=False)
        monkeypatch.chdir(tmp_path)
        thread = serve_in_background(listener)
        try:
            entry.main()
        finally:
            listener.shutdown()
            thread.join(timeout=5)

    assert len(starts) == 1
    assert [call["db_path"] for call in inspections] == [db] * 3
    assert all(call["capability"] == "api" for call in inspections)
    assert requests == [
        ("GET", "/api/projects", chosen, None),
        ("GET", "/api/projects", chosen, None),
        ("POST", "/api/tasks", chosen, project),
    ]
    assert writes == [{"title": "example"}]


def test_the_next_tool_rediscovers_the_database_after_a_421(tmp_path, monkeypatch):
    db = tmp_path / "aiteam.db"
    previous = RuntimeStatus(ok=True, state="running", db_path=str(db), url="http://127.0.0.1:53215")
    ready = previous.model_copy(update={"url": "http://127.0.0.1:53216"})
    requests = []

    def open_api(request, timeout):
        assert request.get_header("X-aiteam-database") == quote(str(db), safe="")
        requests.append((request.method, request.full_url))
        if request.full_url.startswith(previous.url):
            raise HTTPError(request.full_url, 421, "Misdirected Request", {}, BytesIO(b'{"code":"db_mismatch"}'))
        return BytesIO(b'{"success":true,"data":[]}')

    def inspect(**kwargs):
        assert kwargs["db_path"] == db
        return ready

    monkeypatch.setattr(runtime, "inspect", inspect)
    monkeypatch.setattr(_base, "open_api", open_api)
    monkeypatch.setattr(_base, "_stdio_runtime", previous)
    monkeypatch.setattr(_base, "_api_hold", None)
    monkeypatch.setattr(_base, "_session_project_id", "")
    monkeypatch.delenv("AITEAM_API_URL", raising=False)

    answer = _base._api_call("POST", "/api/tasks", {"title": "example"})
    assert answer["_error_category"] == "db_mismatch"
    assert requests == [("POST", f"{previous.url}/api/tasks")]

    assert _base._api_call("POST", "/api/tasks", {"title": "example"})["success"]
    assert requests[1:] == [("GET", f"{ready.url}/api/projects"), ("POST", f"{ready.url}/api/tasks")]
