"""A copied HTTP MCP helper verifies the listener using only the standard library."""

import json
import os
import shutil
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import unquote

import pytest

from aiteam.paths import API_CONTRACT, CONTRACT_HEADER

HELPER = Path(__file__).resolve().parents[2] / "src/aiteam/mcp/http_headers.py"
READINESS = {"status": "ok", "transport": "streamable-http", "project_context": "connection-cwd-v1"}


@pytest.fixture
def check_listener(tmp_path):
    copied = tmp_path / "copied-http-headers.py"
    shutil.copyfile(HELPER, copied)
    expected = tmp_path / "wanted.db"

    def run(routes):
        run.seen = []

        class Listener(BaseHTTPRequestHandler):
            def do_GET(self):
                run.seen.append((self.path, self.headers.get(CONTRACT_HEADER)))
                status, body, headers = routes[self.path]
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            def log_message(self, *args):
                pass

        with HTTPServer(("127.0.0.1", 0), Listener) as server:
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}"
                return subprocess.run([sys.executable, "-I", "-S", str(copied), "--api-url", url],
                                      cwd=tmp_path, env=dict(os.environ, AITEAM_DB_PATH=str(expected)),
                                      capture_output=True, text=True, timeout=10)
            finally:
                server.shutdown()
                thread.join()

    return expected, run


def test_copied_helper_declines_ready_service_for_another_database(check_listener):
    expected, run = check_listener
    result = run({
        "/api/mcp/http-readiness": (200, READINESS, {}),
        "/api/health": (200, {"status": "ok", "db_path": str(expected.with_name("another.db"))}, {}),
    })
    assert result.returncode == 1
    assert result.stdout == ""
    assert "数据库" in result.stderr


def test_copied_helper_sends_verified_database_and_current_directory(check_listener, tmp_path):
    expected, run = check_listener
    result = run({
        "/api/mcp/http-readiness": (200, READINESS, {}),
        "/api/health": (200, {"status": "ok", "db_path": str(expected)}, {}),
    })
    assert result.returncode == 0, result.stderr
    headers = json.loads(result.stdout)
    assert headers[CONTRACT_HEADER] == str(API_CONTRACT)
    assert run.seen == [("/api/health", str(API_CONTRACT)), ("/api/mcp/http-readiness", str(API_CONTRACT))]
    assert unquote(headers["X-Aiteam-Database"]) == str(expected)
    assert Path(unquote(headers["X-Aiteam-Project-Dir"])).resolve() == tmp_path.resolve()


def test_copied_helper_rejects_redirect_from_configured_listener(check_listener):
    expected, run = check_listener
    result = run({
        "/api/mcp/http-readiness": (302, {}, {"Location": "/readiness-elsewhere"}),
        "/readiness-elsewhere": (200, READINESS, {}),
        "/api/health": (200, {"status": "ok", "db_path": str(expected)}, {}),
    })
    assert result.returncode == 1
    assert result.stdout == ""


def test_copied_helper_rejects_readiness_without_streamable_http(check_listener):
    expected, run = check_listener
    result = run({
        "/api/mcp/http-readiness": (200, {"status": "ok", "project_context": "connection-cwd-v1"}, {}),
        "/api/health": (200, {"status": "ok", "db_path": str(expected)}, {}),
    })
    assert result.returncode == 1
    assert result.stdout == ""


def test_copied_helper_reports_contract_refusal_without_recommending_another_start(check_listener):
    from aiteam.api.contract import refusal

    expected, run = check_listener
    refused = refusal(str(API_CONTRACT + 1), None)
    result = run({
        "/api/health": (200, {"status": "ok", "db_path": str(expected)}, {}),
        "/api/mcp/http-readiness": (426, refused.model_dump(mode="json"), {}),
    })
    assert result.returncode == 1 and not result.stdout
    assert refused.detail in result.stderr
    assert "codex_adapter.py" not in result.stderr
