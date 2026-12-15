"""Old API builds did not include Dashboard availability in their health documents."""

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from testlib import serve_in_background

from aiteam import paths, runtime


@pytest.mark.parametrize("mode", ["served", "missing-entry", "json-instead-of-js", "explicitly-disabled"])
def test_existing_dashboard_works_without_replacing_a_source_service(sandbox, monkeypatch, mode):
    db = sandbox / "original.db"
    monkeypatch.setenv("AITEAM_DB_PATH", str(db))
    monkeypatch.setenv("AITEAM_DATA_DIR", str(sandbox))
    from aiteam.runtime import identity, process, restart

    monkeypatch.setattr(identity, "_PID_FILE", str(sandbox / "isolated.pid"))
    monkeypatch.setattr(process, "spawn", lambda *a, **kw: pytest.fail("must not start another service"))
    monkeypatch.setattr(restart, "stop_local_api", lambda *a, **kw: pytest.fail("must not replace this service"))
    replies = []
    health = {"status": "ok", "version": "1.17.1", "pid": os.getpid(), "db_path": str(db)}
    if mode == "explicitly-disabled":
        health["dashboard"] = False

    class Api(BaseHTTPRequestHandler):
        def do_GET(self):
            replies.append(self.path)
            body, mime = json.dumps(health), "application/json"
            if self.path == "/tasks":
                body = '<div id="root"></div><script type="module" src="/assets/app.js"></script>'
                mime = "text/html"
            if self.path == "/assets/app.js":
                if mode == "missing-entry":
                    self.send_error(404)
                    return
                if mode != "json-instead-of-js":
                    body, mime = "boot()", "application/javascript"
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer((paths.API_HOST, 0), Api) as server:
        url = paths.api_url_for(server.server_port)
        thread = serve_in_background(server)
        try:
            state = runtime.ensure(url=url, capability="dashboard", desktop_client=True)
        finally:
            server.shutdown()
            thread.join(timeout=5)
    assert not state.started and state.pid == os.getpid()
    if mode == "served":
        assert state.ok and state.url == url
        assert state.version == "1.17.1" and not state.reason
        assert replies == ["/api/health", "/tasks", "/assets/app.js"]
    else:
        assert not state.ok and state.reason == "capability_missing"
    if mode == "explicitly-disabled":
        assert replies == ["/api/health"]
