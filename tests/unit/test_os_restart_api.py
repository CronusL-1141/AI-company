"""Restart entry-point and process-bound shutdown response tests."""

import json
import os
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock

import psutil
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from testlib import serve_in_background

from aiteam import runtime
from aiteam.api.contract import refusal
from aiteam.api.routes import system
from aiteam.mcp.tools import infra
from aiteam.paths import API_CONTRACT, CONTRACT_HEADER
from aiteam.runtime import identity, provider, restart, restart_worker
from aiteam.types import ContractWindow, RuntimeStatus, ShutdownAnswer


class Capture:
    def __init__(self):
        self.tools = {}

    def tool(self, *args, **kwargs):
        def decorate(fn):
            self.tools[fn.__name__] = fn
            return fn
        return decorate


capture = Capture()
infra.register(capture)
restart_api = capture.tools["os_restart_api"]


def test_stdio_waits_for_verified_replacement(monkeypatch):
    replacement = RuntimeStatus(ok=True, state="running", pid=123, version="1.20.0",
                                detail={"old_pid": 122, "old_version": "1.19.0"})
    apply = Mock(return_value=replacement)
    monkeypatch.setattr(runtime, "apply", apply)

    result = restart_api(force=True)

    assert result["success"] is True
    assert result["old_pid"] == 122
    assert result["old_version"] == "1.19.0"
    assert result["new_pid"] == 123
    assert result["new_version"] == "1.20.0"
    assert result["elapsed_ms"] >= 0
    apply.assert_called_once_with("restart", url="", force=True, source_root="", dry_run=False)


def test_stdio_reports_refusal_without_success_fields(monkeypatch):
    result = RuntimeStatus(ok=False, state="running", reason="busy_agents", message="有会话正在工作。")
    monkeypatch.setattr(runtime, "apply", Mock(return_value=result))

    assert restart_api() == {"success": False, "error": "busy_agents", "detail": "有会话正在工作。"}


def test_http_restart_acknowledges_handoff_without_waiting_for_shutdown(monkeypatch):
    url = "http://127.0.0.1:27166"
    handoff = Mock(return_value={"success": None, "status": "accepted", "api_url": url})
    waiting = Mock(side_effect=AssertionError("HTTP MCP cannot wait for its own process to exit"))
    monkeypatch.setattr(infra, "is_http_request", lambda: True)
    monkeypatch.setattr(infra, "_get_api_url", lambda: url)
    monkeypatch.setattr(runtime, "apply", waiting)
    monkeypatch.setattr(restart_worker, "start_background_restart", handoff)

    assert restart_api(force=True, source_root="/source") == {
        "success": None, "status": "accepted", "api_url": url,
    }
    handoff.assert_called_once_with(url, force=True, source_root="/source")
    waiting.assert_not_called()


def test_http_dry_run_is_synchronous_and_does_not_create_a_worker(monkeypatch):
    url = "http://127.0.0.1:27166"
    plan = RuntimeStatus(ok=True, state="unavailable", message="导入预检完成。",
                         detail={"command": ["python", "-m", "aiteam.runtime.serve"]})
    apply = Mock(return_value=plan)
    handoff = Mock(side_effect=AssertionError("dry run cannot create a worker"))
    monkeypatch.setattr(infra, "is_http_request", lambda: True)
    monkeypatch.setattr(infra, "_get_api_url", lambda: url)
    monkeypatch.setattr(runtime, "apply", apply)
    monkeypatch.setattr(restart_worker, "start_background_restart", handoff)

    result = restart_api(dry_run=True)

    assert result["success"] and result["dry_run"]
    assert result["command"] == ["python", "-m", "aiteam.runtime.serve"]
    apply.assert_called_once_with("restart", url=url, force=False, source_root="", dry_run=True)
    handoff.assert_not_called()


def test_failed_http_worker_handoff_is_reported(monkeypatch, tmp_path):
    monkeypatch.setenv("AITEAM_DB_PATH", str(tmp_path / "service.db"))
    monkeypatch.setattr(restart_worker.process, "stderr_path", lambda: tmp_path / "stderr.log")
    monkeypatch.setattr(restart_worker.subprocess, "Popen", Mock(side_effect=OSError("cannot create process")))
    monkeypatch.setattr(infra, "is_http_request", lambda: True)
    monkeypatch.setattr(infra, "_get_api_url", lambda: "http://127.0.0.1:27166")

    assert restart_api(force=True) == {"success": False, "error": "spawn_failed", "detail": "cannot create process"}


def test_http_restart_does_not_launch_a_worker_when_busy_state_is_unknown(monkeypatch, tmp_path):
    monkeypatch.setenv("AITEAM_DB_PATH", str(tmp_path / "missing.db"))
    monkeypatch.setattr(infra, "is_http_request", lambda: True)
    monkeypatch.setattr(infra, "_get_api_url", lambda: "http://127.0.0.1:27166")
    handoff = Mock()
    monkeypatch.setattr(restart_worker, "start_control_process", handoff)

    reply = restart_api()

    assert reply["success"] is False and reply["error"] == "busy_unknown"
    handoff.assert_not_called()


def test_restart_worker_passes_the_original_database_address_and_birth(monkeypatch, tmp_path):
    db = tmp_path / "application.db"
    apply = Mock(return_value=RuntimeStatus(ok=True, state="running"))
    monkeypatch.setattr(runtime, "apply", apply)

    assert restart_worker.main(["http://127.0.0.1:27166", str(db), "193", "100.5", "--force"]) == 0
    apply.assert_called_once_with(
        "restart", url="http://127.0.0.1:27166", db_path=db, expected_pid=193,
        expected_created_at=100.5, force=True, source_root="",
    )


@pytest.mark.parametrize("current_birth", [20.0, 21.0, None])
def test_health_confirms_pid_only_if_current_lifetime_matches(monkeypatch, current_birth):
    url = "http://127.0.0.1:27166"
    health = capture.tools["os_health_check"]
    monkeypatch.setattr(infra, "_get_api_url", lambda: url)
    monkeypatch.setattr(infra, "_api_call", Mock(return_value={"success": True, "total": 0}))
    monkeypatch.setattr(runtime, "inspect", Mock(return_value=RuntimeStatus(
        ok=True, state="running", pid=250, created_at=20.0,
    )))
    monkeypatch.setattr(identity, "api_process_identity", lambda pid: current_birth)

    result = health()

    assert result["pid_reconciliation"] == (
        {"status": "verified", "pid": 250} if current_birth == 20.0 else {"status": "unverified", "pid": None}
    )


def test_wal_checkpoint_swallows_errors(monkeypatch):
    monkeypatch.setattr("sqlite3.connect", Mock(side_effect=OSError("locked")))
    system._wal_checkpoint_best_effort()


@pytest.mark.parametrize("send_identity", [False, True], ids=["legacy", "pinned"])
def test_shutdown_endpoint_acknowledges_the_expected_process(monkeypatch, send_identity):
    current = psutil.Process()
    called = []

    async def exit_later():
        called.append(current.pid)

    monkeypatch.setattr(system, "_delayed_exit", exit_later)
    headers = {"X-AITeam-Expected-PID": str(current.pid),
               "X-AITeam-Expected-Created-At": str(current.create_time())} if send_identity else {}
    app = FastAPI()
    app.include_router(system.router)
    with TestClient(app) as client:
        response = client.post("/api/system/shutdown", headers=headers)
    assert response.status_code == 200
    assert response.json() == {"success": True, "message": "shutting down", "pid": current.pid}
    ShutdownAnswer.model_validate(response.json())
    assert called == [current.pid]


@pytest.mark.parametrize("changed", ["pid", "birth"])
def test_shutdown_endpoint_rejects_a_replaced_process(monkeypatch, changed):
    current = psutil.Process()

    async def exit_later():
        pytest.fail("a stale shutdown request reached the successor")

    monkeypatch.setattr(system, "_delayed_exit", exit_later)
    headers = {
        "X-AITeam-Expected-PID": str(current.pid + (changed == "pid")),
        "X-AITeam-Expected-Created-At": str(current.create_time() + (changed == "birth")),
    }
    app = FastAPI()
    app.include_router(system.router)
    with TestClient(app) as client:
        response = client.post("/api/system/shutdown", headers=headers)
    assert response.status_code == 409


class _Service:
    """The API on a loopback port: health answers every client; ``teams`` and ``agents``
    are what the member reads answer, an int a status with no answer, "refused" the
    service's own refusal of a client a generation behind (aiteam.api.contract)."""

    def __init__(self, teams, agents=None) -> None:
        self.teams, self.agents, self.seen = teams, agents, []

    @contextmanager
    def serving(self, tmp_path, monkeypatch):
        service = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - http.server's name
                service.seen.append(self.path)
                if self.path == "/api/health":
                    answer = {"status": "ok", "version": "1.6.0", "pid": os.getpid(),
                              "manager": "on_demand", "db_path": str(tmp_path / "test.db")}
                else:
                    answer = service.teams if self.path == "/api/teams" else service.agents
                status = 200
                if answer == "refused":
                    window = ContractWindow(current=API_CONTRACT + 1, oldest_client=API_CONTRACT + 1)
                    status, answer = 426, refusal(self.headers.get(CONTRACT_HEADER), None, window).model_dump(
                        mode="json")
                elif isinstance(answer, int):
                    status, answer = answer, {"detail": "数据库繁忙"}
                body = json.dumps(answer).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = serve_in_background(server)
        try:
            monkeypatch.setenv("AITEAM_DB_PATH", str(tmp_path / "test.db"))
            monkeypatch.setenv("AITEAM_DATA_DIR", str(tmp_path))
            (tmp_path / "api_port.txt").write_text(str(server.server_port))
            # Exercise the actual loopback team and agent reads. No process is stopped.
            monkeypatch.setattr(restart, "pin_process", Mock(return_value=object()))
            plan = {"success": True, "provider": provider.current().model_dump(), "version": "1.6.1"}
            monkeypatch.setattr(restart, "preflight", Mock(return_value=plan))
            shutdown = Mock(return_value={"success": False, "error": "shutdown_failed", "detail": "test shutdown"})
            monkeypatch.setattr(restart, "stop_local_api", shutdown)
            yield shutdown
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


ACTIVE = {"total": 1, "data": [{"id": "t1", "status": "active"}]}


@pytest.mark.parametrize(("teams", "agents"), [
    (503, None),
    ({"success": False, "error": "数据库繁忙"}, None),
    (ACTIVE, 503),
], ids=["teams-unanswered", "teams-failed", "members-unanswered"])
def test_restart_without_force_refuses_when_it_cannot_read_who_is_at_work(tmp_path, monkeypatch, teams, agents):
    """Review of batch 3 (P1): a member read that fails is not "nobody at work"."""
    monkeypatch.delenv("AITEAM_API_URL", raising=False)
    service = _Service(teams, agents)
    with service.serving(tmp_path, monkeypatch) as shutdown:
        result = restart_api(force=False)
    assert result["success"] is False and result["error"] == "busy_unknown", result
    assert "force=true" in result["detail"]
    shutdown.assert_not_called()


def test_restart_without_force_refuses_a_service_that_refuses_this_session(tmp_path, monkeypatch):
    """Review of batch 3 (P1): the service refuses this session's contract, so whether
    anyone is at work is unknown; the refusal gives the service's line, no restart advice."""
    monkeypatch.delenv("AITEAM_API_URL", raising=False)
    service = _Service("refused")
    with service.serving(tmp_path, monkeypatch) as shutdown:
        result = restart_api(force=False)
    line = refusal(str(API_CONTRACT), None, ContractWindow(current=API_CONTRACT + 1,
                                                           oldest_client=API_CONTRACT + 1)).detail
    assert result["success"] is False and result["error"] == "contract_mismatch", result
    assert result["detail"].startswith(line) and "force" not in result["detail"], result
    shutdown.assert_not_called()
    assert service.seen == ["/api/health", "/api/teams"]


def test_restart_with_force_goes_on_when_who_is_at_work_cannot_be_read(tmp_path, monkeypatch):
    monkeypatch.delenv("AITEAM_API_URL", raising=False)
    service = _Service("refused")
    with service.serving(tmp_path, monkeypatch) as shutdown:
        result = restart_api(force=True)
    assert result["error"] == "shutdown_failed"
    shutdown.assert_called_once()
