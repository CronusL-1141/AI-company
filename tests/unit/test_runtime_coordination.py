"""Behavior at the common entry points, with actual lock files and loopback listeners."""

from __future__ import annotations

import json
import os
import re
import socket
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from aiteam.paths import API_HOST, api_url_for
from aiteam.storage.local_service import hold_service_lock


@pytest.fixture
def database(tmp_path, monkeypatch):
    monkeypatch.setenv("AITEAM_DATA_DIR", str(tmp_path))
    # Pin an enqueued diagnostic to this case even after its environment is restored.
    monkeypatch.setenv("AITEAM_DIAGNOSTICS_DIR", str(tmp_path / "diagnostics"))
    monkeypatch.delenv("AITEAM_API_URL", raising=False)
    monkeypatch.delenv("AITEAM_DB_PATH", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path / "aiteam.db"


def free_address():
    with socket.socket() as sock:
        sock.bind((API_HOST, 0))
        return api_url_for(sock.getsockname()[1])


def test_another_launcher_reserving_the_listener_is_not_an_unknown_owner(database, monkeypatch):
    from aiteam import runtime
    from aiteam.runtime import identity, registry

    # A child has inherited the listening descriptor but has not imported the
    # API and taken its service lock yet. Its command is still indeterminate.
    monkeypatch.setattr(identity, "listener_pids", lambda *args, **kwargs: set())
    with socket.socket() as reserved, registry.startup_lock(database, time.monotonic() + 1):
        reserved.bind((API_HOST, 0))
        reserved.listen()
        url = api_url_for(reserved.getsockname()[1])
        before = time.monotonic()
        result = runtime.ensure(url=url, db_path=database, timeout=0.3)
        assert not result.ok and result.reason == "startup_timeout", result
        assert time.monotonic() - before >= 0.25
    assert not database.exists()
    assert not (database.parent / "api-runtime.json").exists()


def test_desktop_retains_its_own_startup_budget(database, monkeypatch):
    from aiteam.desktop import connection
    from aiteam.runtime import coordinator
    from aiteam.types import RuntimeStatus

    url = free_address()
    budgets = []

    def connect(db, address, capability, deadline, *, timeout, **kwargs):
        budgets.append((capability, timeout))
        return RuntimeStatus(ok=True, state="running", db_path=str(db), url=url)

    monkeypatch.setattr(coordinator, "_connect", connect)
    assert connection.dashboard()["url"] == url + "/tasks"
    assert connection.connect("mcp").url == url
    assert budgets == [("dashboard", 300), ("mcp", 30)]


@pytest.fixture
def window_start(database, monkeypatch):
    """Run the window's actual ensure and wait loop with a controllable child and clock."""
    from aiteam.runtime import coordinator, inspection, startup
    from aiteam.types import RuntimeStatus

    child = SimpleNamespace(url=free_address(), returncode=None, elapsed=0.0, probe=Mock())
    child.running = lambda: child.returncode is None
    child.release = lambda: child.returncode

    def advance(seconds):
        child.elapsed += seconds

    def connect(db, address, capability, deadline, **kwargs):
        assert capability == "dashboard"
        pending = RuntimeStatus(ok=True, state="starting", db_path=str(db), url=child.url)
        return startup.wait_ready(pending, capability, deadline, child)

    clock = SimpleNamespace(monotonic=lambda: child.elapsed, sleep=advance)
    monkeypatch.setattr(coordinator, "time", clock)
    monkeypatch.setattr(inspection, "time", clock)
    monkeypatch.setattr(startup, "time", clock)
    monkeypatch.setattr(coordinator, "_connect", connect)
    monkeypatch.setattr(startup, "probe", child.probe)
    return child


def test_window_waits_for_a_live_child_beyond_the_old_timeout(window_start):
    from aiteam.desktop import connection

    def slow_start(pending, capability, remaining):
        window_start.elapsed += min(1, remaining)
        return pending.model_copy(update={"state": "running"}) if window_start.elapsed >= 65 else pending

    window_start.probe.side_effect = slow_start
    assert connection.dashboard()["url"] == window_start.url + "/tasks"
    assert 65 <= window_start.elapsed < 67


@pytest.mark.parametrize("exit_after", [0.5, 300], ids=["during-start", "at-deadline"])
def test_window_reports_child_exit_during_a_probe(window_start, exit_after):
    from aiteam import runtime
    from aiteam.desktop import connection

    def exit_during_probe(pending, capability, remaining):
        window_start.elapsed += exit_after
        window_start.returncode = 7
        return pending

    window_start.probe.side_effect = exit_during_probe
    with pytest.raises(runtime.RuntimeConflict, match="退出码 7") as failure:
        connection.dashboard()
    assert failure.value.reason == "child_exited"
    assert window_start.elapsed < exit_after + 0.1
    window_start.probe.assert_called_once()


@pytest.mark.parametrize("reason", ["db_mismatch", "port_occupied"])
def test_window_returns_a_confirmed_conflict_immediately(window_start, reason):
    from aiteam import runtime
    from aiteam.desktop import connection
    from aiteam.types import RuntimeStatus

    window_start.probe.return_value = RuntimeStatus(ok=False, state="conflict", reason=reason)
    with pytest.raises(runtime.RuntimeConflict) as failure:
        connection.dashboard()
    assert failure.value.reason == reason
    assert window_start.elapsed == 0


def test_held_service_with_no_address_never_triggers_a_second_start(database):
    from aiteam import runtime

    # Given a live service that has not published, even a refused connection is inconclusive.
    url = free_address()
    with hold_service_lock(database):
        before = time.monotonic()
        result = runtime.ensure(db_path=database, url=url, timeout=0.25)
        elapsed = time.monotonic() - before

    assert not result.ok and result.reason == "api_not_answering"
    assert "aiteam service restart" in result.message
    assert 0.2 <= elapsed < 2
    assert not database.exists()
    assert not (database.parent / "api-runtime.json").exists()
    assert not (database.parent / "api_port.txt").exists()


def test_inspect_reports_elapsed_time_when_health_is_not_ready(database):
    from aiteam import runtime

    with endpoint({"detail": "Service unavailable"}, health_code=503) as (url, calls), hold_service_lock(database):
        started = time.monotonic()
        result = runtime.inspect(url=url, db_path=database, timeout=5)
        elapsed = time.monotonic() - started
        assert calls == ["/api/health"]

    assert result.reason == "api_not_answering" and result.pid == os.getpid(), result
    reported = re.search(r"([0-9.]+) 秒内没有应答", result.message)
    assert reported and float(reported.group(1)) == pytest.approx(elapsed, abs=0.1), result.message
    assert elapsed < 5
    assert not database.exists()


@contextmanager
def endpoint(health, *, health_code=200, readiness=None):
    """A real listener with independently controlled health and capability replies."""
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            calls.append(self.path)
            if self.path == "/api/health":
                body, code = health() if callable(health) else health, health_code
            elif self.path == "/api/mcp/http-readiness" and readiness is not None:
                body, code = readiness, 200
            else:
                body, code = {}, 404
            self.send_response(code)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer((API_HOST, 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:
            yield api_url_for(server.server_port), calls
        finally:
            server.shutdown()
            thread.join()


def _healthy(db, **fields):
    return {"status": "ok", "db_path": str(db), "pid": os.getpid(), "version": "1.19.1", **fields}


def test_explicit_start_waits_for_a_competing_listener_before_using_its_remaining_budget(database):
    from aiteam import runtime

    replies = iter([{"status": "starting"}, _healthy(database)])
    with hold_service_lock(database), endpoint(lambda: next(replies)) as (url, calls):
        result = runtime.apply("start", db_path=database, url=url, timeout=3)
        assert result.ok and result.state == "running" and not result.started, result
        assert result.pid == os.getpid() and result.url == url
        assert calls == ["/api/health", "/api/health"]
    assert not database.exists()
    assert not (database.parent / "api-runtime.json").exists()


def test_an_explicit_url_is_connect_only_even_for_local_stop_and_source_changes(database, monkeypatch):
    from aiteam import runtime

    with endpoint(_healthy(database)) as (url, calls):
        monkeypatch.setenv("AITEAM_API_URL", url)
        assert runtime.ensure(url=url).state == "running"
        assert runtime.ensure(url=free_address()).reason == "address_conflict"
        assert runtime.inspect(url=free_address()).reason == "address_conflict"
        for action in ("start", "stop", "restart"):
            assert runtime.apply(action, url=url, force=True).reason == "manual_api_url"
        assert calls == ["/api/health"]
    assert not (database.parent / "api-startup.lock").exists()
    assert not (database.parent / "api-runtime.json").exists()


@pytest.mark.parametrize("target", ["database", "mcp", "dashboard"])
def test_wrong_database_or_missing_capability_does_not_start_another_api(database, target):
    from aiteam import runtime

    path = database.with_name("different.db") if target == "database" else database
    with endpoint(_healthy(path, dashboard=False)) as (url, calls):
        status = runtime.ensure(url=url, capability="dashboard" if target == "dashboard" else "mcp")
        assert not status.ok and not status.started
        assert status.reason == ("db_mismatch" if target == "database" else "capability_missing")
        assert calls.count("/api/health") == 1
        assert ("/api/mcp/http-readiness" in calls) == (target == "mcp")
    assert not (database.parent / "api-runtime.json").exists()
    assert not database.exists()


def test_expired_budget_leaves_no_locks_or_runtime_registration(database):
    from aiteam import runtime

    result = runtime.ensure(url=free_address(), timeout=0)
    assert not result.ok and result.reason == "startup_timeout"
    assert not (database.parent / "api-startup.lock").exists()
    assert not (database.parent / "api-runtime.json").exists()


def test_read_only_inspection_and_dry_run_are_inert(database):
    from aiteam import diagnostics, runtime

    url = free_address()
    before = set(database.parent.iterdir())
    assert runtime.inspect(url=url).state == "stopped"
    outcome = runtime.apply("stop", url=url, dry_run=True)
    assert outcome.ok and not outcome.detail["was_running"]
    assert diagnostics.flush_diagnostics(timeout=3)
    assert set(database.parent.iterdir()) == before


def test_helper_cannot_move_a_stopped_api_with_only_a_legacy_port_file(database):
    from aiteam import runtime
    from aiteam.api_port import write_api_port
    from aiteam.runtime.registry import local_address

    with endpoint(_healthy(database)) as (other_url, calls):
        pinned = free_address()
        port_file = database.parent / "api_port.txt"
        write_api_port(local_address(pinned)[1], port_file)
        before = port_file.read_bytes()
        result = runtime.ensure(url=other_url, db_path=database, auto_upgrade=False)
        assert not result.ok and result.reason == "address_conflict"
        assert pinned in result.message and calls == []
    assert port_file.read_bytes() == before
    assert not (database.parent / "api-runtime.json").exists()


def test_manual_connection_to_a_closed_listener_is_an_error_without_starting(database, monkeypatch):
    from aiteam import runtime

    url = free_address()
    monkeypatch.setenv("AITEAM_API_URL", url)
    assert runtime.inspect().state == "stopped"
    result = runtime.ensure()
    assert not result.ok and result.reason == "api_not_running" and result.url == url
    assert not database.exists()
    assert not (database.parent / "api-startup.lock").exists()


def test_launcher_rechecks_under_lock_when_a_competing_start_disappears(database, monkeypatch):
    from aiteam import runtime
    from aiteam.runtime import coordinator, registry, startup
    from aiteam.types import RuntimeStatus

    url = free_address()
    stopped = RuntimeStatus(ok=True, state="stopped", url=url, db_path=str(database))
    starting = stopped.model_copy(update={"state": "starting", "reason": "starting", "ok": False})
    running = stopped.model_copy(update={"state": "running", "started": True})
    observations = iter([stopped, starting, stopped, stopped])

    def start(db, status, **kwargs):
        assert status == stopped and db == database
        with pytest.raises(registry.RuntimeConflict, match="超时"), registry.startup_lock(db, time.monotonic() + 0.01):
            pytest.fail("startup lost its lock")
        return running

    monkeypatch.setattr(coordinator, "observe", lambda *args, **kwargs: next(observations))
    monkeypatch.setattr(startup, "ensure_locked", start)
    assert runtime.ensure(url=url, db_path=database) == running


def test_legacy_port_record_does_not_mask_an_independently_proven_original_source(database):
    from aiteam.runtime import provider, upgrade
    from aiteam.runtime.registry import local_address
    from aiteam.types import RuntimeStatus

    url = free_address()
    record = {"url": url, "port": local_address(url)[1], "pid": os.getpid()}
    (database.parent / "api-runtime.json").write_text(json.dumps({database.name: record}))
    live = RuntimeStatus(ok=True, state="running", manager="on_demand",
                         provider=provider.current(), version="1.0", detail={"legacy": True})
    assert upgrade.available_version(database, live)
    live.detail.clear()
    assert not upgrade.available_version(database, live)


def test_foreground_dynamic_port_cannot_override_a_legacy_registration(database):
    from aiteam import runtime
    from aiteam.api_port import write_api_port
    from aiteam.runtime.registry import local_address

    pinned = free_address()
    port_file = database.parent / "api_port.txt"
    write_api_port(local_address(pinned)[1], port_file)
    with pytest.raises(runtime.RuntimeConflict) as raised, runtime.foreground_claim(
        api_url_for(0), db_path=database,
    ):
        pytest.fail("foreground accepted a different address")
    assert raised.value.reason == "address_conflict" and pinned in str(raised.value)


def test_manual_connection_uses_only_the_requested_listener_even_with_an_old_port_file(database, monkeypatch):
    from aiteam import runtime
    from aiteam.api_port import write_api_port
    from aiteam.runtime.registry import local_address

    with endpoint(_healthy(database)) as (url, calls):
        port_file = database.parent / "api_port.txt"
        write_api_port(local_address(free_address())[1], port_file)
        before = port_file.read_bytes()
        monkeypatch.setenv("AITEAM_API_URL", url)
        assert runtime.ensure().state == "running"
        assert calls == ["/api/health"]
    assert not (database.parent / "api-startup.lock").exists()
    assert port_file.read_bytes() == before


@pytest.mark.parametrize("side", ["service", "client"])
def test_incompatible_service_reports_its_own_version_and_source_before_capabilities(database, side):
    from aiteam import runtime
    from aiteam.paths import API_CONTRACT
    from aiteam.runtime import provider
    from aiteam.types import ContractMismatch

    running = provider.current().model_copy(update={"code_root": str(database.parent / "different")})
    only = API_CONTRACT - 1 if side == "service" else API_CONTRACT + 1
    health = _healthy(database, contract={"current": only, "oldest_client": only},
                      provider=running.model_dump(), manager="on_demand")
    with endpoint(health) as (url, calls):
        for _ in range(2):
            status = runtime.ensure(url=url, capability="mcp", db_path=database)
            assert not status.ok and not status.started
            assert status.reason == "contract_mismatch" and status.provider == running
            refused = ContractMismatch.model_validate(status.detail)
            assert refused.service_version == health["version"] and refused.update == side
            assert refused.provider.model_dump() == running.model_dump(exclude={"launcher"})
            assert refused.contract.current == only
            assert "更新" in status.message and health["version"] in status.message
        assert calls == ["/api/health", "/api/health"]
    assert not (database.parent / "api-startup.lock").exists()
    assert not (database.parent / "api-runtime.json").exists()


@pytest.mark.parametrize("window", [None, {}, {"current": 2, "oldest_client": 3},
                                    {"current": True, "oldest_client": 1}],
                         ids=["null", "empty", "reversed", "boolean"])
def test_a_broken_contract_window_is_not_an_undeclared_legacy_service(database, window):
    from aiteam import runtime

    with endpoint(_healthy(database, contract=window)) as (url, calls):
        result = runtime.ensure(url=url, db_path=database)
        assert not result.ok and result.reason == "contract_unverified"
        assert calls == ["/api/health"]
    assert not (database.parent / "api-startup.lock").exists()


def test_wrong_database_precedes_contract_and_mcp_checks(database):
    from aiteam import runtime

    health = _healthy(database.with_name("different.db"), contract={"current": 1, "oldest_client": 1})
    with endpoint(health) as (url, calls):
        result = runtime.ensure(url=url, db_path=database, capability="mcp")
        assert not result.ok and result.reason == "db_mismatch"
        assert calls == ["/api/health"]
