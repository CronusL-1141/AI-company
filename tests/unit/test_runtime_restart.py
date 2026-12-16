"""Complete busy-agent inspection and verified shutdown decisions."""

import io
import json
import sys
import time
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pytest

from aiteam.runtime import restart
from aiteam.types import RuntimeStatus

URL = "http://127.0.0.1:27166"
PORT = 27166


def _page(offset, total, rows):
    return {"success": True, "data": rows, "total": total, "offset": offset,
            "has_more": offset + len(rows) < total}


def _waiting(count):
    return [{"id": f"agent-{index}", "status": "waiting"} for index in range(count)]


@pytest.mark.parametrize("second_page", ["busy", "absent", "inconsistent"])
def test_guard_idle_requires_complete_member_pagination(monkeypatch, tmp_path, second_page):
    db = tmp_path / "test database.db"
    requests = []

    def open_api(request, timeout):
        requests.append(request)
        assert 0 < timeout <= 3
        assert request.get_header("X-aiteam-database").endswith("test%20database.db")
        url = urlsplit(request.full_url)
        if url.path == "/api/teams":
            return io.BytesIO(json.dumps({
                "success": True, "total": 1, "data": [{"id": "main/team", "status": "active"}],
            }).encode())
        assert url.path == "/api/teams/main%2Fteam/agents"
        params = parse_qs(url.query)
        assert params["limit"] == ["200"]
        offset = int(params["offset"][0])
        if offset == 0:
            page = _page(0, 201, _waiting(200))
        elif second_page == "busy":
            page = _page(200, 201, [{"id": "busy-member", "status": "busy"}])
        elif second_page == "inconsistent":
            page = _page(200, 200, [])
        else:
            raise OSError("second page unavailable")
        return io.BytesIO(json.dumps(page).encode())

    monkeypatch.setattr(restart, "open_api", open_api)

    result = restart.guard_idle(PORT, db_path=db, deadline=time.monotonic() + 1)

    assert result["error"] == ("busy_agents" if second_page == "busy" else "busy_status_unverified")
    assert len(requests) == 3


def test_guard_idle_force_does_not_fetch_team_state(monkeypatch):
    http = Mock(side_effect=AssertionError("force should skip only the busy probe"))
    monkeypatch.setattr(restart, "open_api", http)

    assert restart.guard_idle(PORT, force=True) is None
    http.assert_not_called()


def test_guard_idle_preserves_the_caller_deadline(monkeypatch):
    request = Mock(side_effect=AssertionError("expired deadline must not start an HTTP request"))
    monkeypatch.setattr(restart, "open_api", request)

    result = restart.guard_idle(PORT, deadline=time.monotonic() - 1)

    assert result["error"] == "busy_status_unverified"
    request.assert_not_called()


@pytest.fixture
def local_api(monkeypatch, tmp_path):
    db = tmp_path / "service.db"
    status = RuntimeStatus(ok=True, state="running", url=URL, port=PORT, pid=341, created_at=30.5)
    candidate = Mock(pid=341)
    candidate.create_time.return_value = status.created_at
    candidate.is_running.return_value = True
    candidate.status.return_value = "running"
    candidate.num_threads.return_value = 1
    monkeypatch.setattr(restart.psutil, "Process", Mock(return_value=candidate))
    monkeypatch.setattr(restart.identity, "api_process_identity", lambda pid: status.created_at)
    monkeypatch.setattr(restart.identity, "listener_pids", lambda port, *, timeout: {status.pid})
    monkeypatch.setattr(restart.legacy, "database_holder", lambda pid, path, timeout: path == db)
    monkeypatch.setattr(restart, "service_running", lambda path: candidate.is_running())
    monkeypatch.setattr(restart, "service_owner", lambda path: status.pid)
    monkeypatch.setattr(restart, "listening", lambda host, port, timeout: candidate.is_running())
    return db, status, candidate


def test_graceful_shutdown_pins_the_http_request_and_waits_for_exit(local_api, monkeypatch):
    db, status, candidate = local_api
    signals = Mock(side_effect=AssertionError("graceful shutdown should not signal from the caller"))
    monkeypatch.setattr(restart.termination, "signal_api_process", signals)

    def reply(request, timeout):
        assert request.get_method() == "POST"
        assert request.full_url == URL + "/api/system/shutdown"
        assert request.get_header("X-aiteam-expected-pid") == str(status.pid)
        assert request.get_header("X-aiteam-expected-created-at") == str(status.created_at)
        candidate.status.return_value = "zombie"
        monkeypatch.setattr(restart, "service_running", lambda path: False)
        monkeypatch.setattr(restart, "listening", lambda host, port, timeout: False)
        return io.BytesIO(b'{"success": true, "pid": 341}')

    monkeypatch.setattr(restart, "open_api", reply)

    assert restart.stop_local_api(db, status, deadline=time.monotonic() + 1) == {"success": True, "old_pid": 341}
    signals.assert_not_called()


@pytest.fixture
def exiting_api(local_api, monkeypatch):
    db, status, candidate = local_api
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(restart, "listening", lambda *_: False)

    def reply(*args, **kwargs):
        candidate.status.return_value = "zombie"
        return io.BytesIO(b'{"success": true, "pid": 341}')

    monkeypatch.setattr(restart, "open_api", reply)
    return db, status, candidate


@pytest.mark.parametrize("resource", ["service-lock", "legacy-listener"])
def test_linux_restart_waits_for_the_last_api_thread(exiting_api, monkeypatch, resource):
    db, status, candidate = exiting_api
    candidate.num_threads.return_value = 2

    def held_until_exit(*_):
        return candidate.num_threads.return_value > 1

    if resource == "service-lock":
        monkeypatch.setattr(restart, "service_running", held_until_exit)
    else:
        # The v1.15.2 API stopped by data migration predates the service lock.
        monkeypatch.setattr(restart, "service_running", lambda path: False)
        monkeypatch.setattr(restart, "listening", held_until_exit)

    def exit_last_thread(seconds):
        assert 0 < seconds <= 0.1
        candidate.num_threads.return_value = 1

    monkeypatch.setattr(restart.time, "sleep", exit_last_thread)
    outcome = restart.stop_local_api(db, status, deadline=time.monotonic() + 1)

    assert outcome == {"success": True, "old_pid": 341}


@pytest.mark.parametrize("unknown_threads", [False, True], ids=["active-sibling", "zombie-during-inspection"])
def test_linux_restart_reports_the_old_pid_if_threads_do_not_exit(exiting_api, unknown_threads):
    db, status, candidate = exiting_api
    candidate.num_threads.return_value = 2
    if unknown_threads:
        candidate.num_threads.side_effect = restart.psutil.ZombieProcess(status.pid)

    outcome = restart.stop_local_api(db, status, deadline=time.monotonic() + 0.05)

    assert outcome["error"] == "shutdown_timeout"
    assert str(status.pid) in outcome["detail"]
    assert not outcome.get("stopped")


@pytest.mark.parametrize("owner", [987, None])
def test_linux_restart_still_refuses_a_held_lock_after_exit(exiting_api, monkeypatch, owner):
    db, status, candidate = exiting_api
    monkeypatch.setattr(restart, "service_owner", lambda path: owner if candidate.status() == "zombie" else status.pid)

    outcome = restart.stop_local_api(db, status, deadline=time.monotonic() + 1)

    assert outcome["error"] == "service_lock_held"
    assert outcome["stopped"]
    assert (str(owner) if owner else "未知") in outcome["detail"]


def test_macos_zombie_needs_no_thread_inspection(exiting_api, monkeypatch):
    db, status, candidate = exiting_api
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(restart, "service_running", lambda path: candidate.status() != "zombie")

    assert restart.stop_local_api(db, status, deadline=time.monotonic() + 1) == {"success": True, "old_pid": 341}
    candidate.num_threads.assert_not_called()


def test_explicit_stalled_api_recovery_can_signal_a_rechecked_owner(local_api, monkeypatch):
    db, status, candidate = local_api
    monkeypatch.setattr(restart, "open_api", Mock(side_effect=TimeoutError))
    signals = Mock(side_effect=lambda *args, **kwargs: setattr(candidate.is_running, "return_value", False))
    monkeypatch.setattr(restart.termination, "signal_api_process", signals)

    outcome = restart.stop_local_api(db, status, deadline=time.monotonic() + 1, allow_signal=True)

    assert outcome == {"success": True, "old_pid": 341}
    signals.assert_called_once_with(candidate, kill=False, reason="explicit_restart", port=PORT)


@pytest.mark.parametrize("changed", ["birth", "database", "lock", "listener"])
def test_stalled_recovery_refuses_when_any_identity_evidence_changes(local_api, monkeypatch, changed):
    db, status, candidate = local_api
    network = Mock(side_effect=AssertionError("unverified owner must not receive shutdown"))
    signal = Mock(side_effect=AssertionError("unverified owner must not receive a signal"))
    monkeypatch.setattr(restart, "open_api", network)
    monkeypatch.setattr(restart.termination, "signal_api_process", signal)
    if changed == "birth":
        candidate.create_time.return_value = status.created_at + 1
    elif changed == "database":
        monkeypatch.setattr(restart.legacy, "database_holder", lambda *_: False)
    elif changed == "lock":
        monkeypatch.setattr(restart, "service_owner", lambda path: status.pid + 1)
    else:
        monkeypatch.setattr(restart.identity, "listener_pids", lambda *args, **kwargs: {status.pid, status.pid + 1})

    outcome = restart.stop_local_api(db, status, deadline=time.monotonic() + 1, allow_signal=True)

    assert outcome["error"] == "ownership_unverified"
    network.assert_not_called()
    signal.assert_not_called()


def test_shutdown_refuses_replacement_if_port_is_taken_after_exit(local_api, monkeypatch):
    db, status, candidate = local_api

    def reply(*args, **kwargs):
        candidate.is_running.return_value = False
        monkeypatch.setattr(restart, "listening", lambda host, port, timeout: True)
        return io.BytesIO(b'{"success": true, "pid": 341}')

    monkeypatch.setattr(restart, "open_api", reply)

    outcome = restart.stop_local_api(db, status, deadline=time.monotonic() + 1)

    assert outcome["error"] == "port_occupied"


def test_unresponsive_recovery_does_not_signal_after_an_http_refusal(local_api, monkeypatch):
    db, status, candidate = local_api
    rejected = HTTPError(URL + "/api/system/shutdown", 421, "database changed", {}, None)
    monkeypatch.setattr(restart, "open_api", Mock(side_effect=rejected))
    signals = Mock()
    monkeypatch.setattr(restart.termination, "signal_api_process", signals)

    outcome = restart.stop_local_api(db, status, deadline=time.monotonic() + 1, allow_signal=True)

    assert outcome["error"] == "shutdown_failed"
    signals.assert_not_called()
    assert candidate.is_running()


def test_shutdown_requires_old_process_exit_even_if_the_port_is_free(local_api, monkeypatch):
    db, status, candidate = local_api
    monkeypatch.setattr(restart, "listening", lambda host, port, timeout: False)
    monkeypatch.setattr(restart, "open_api", Mock(return_value=io.BytesIO(b'{"success": true, "pid": 341}')))

    outcome = restart.stop_local_api(db, status, deadline=time.monotonic() + 0.05)

    assert outcome["error"] == "shutdown_timeout"
    assert candidate.is_running()
