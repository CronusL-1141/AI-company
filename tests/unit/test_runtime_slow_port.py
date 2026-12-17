"""A connection attempt that times out says nothing about the port. Only an answer does."""

from unittest.mock import Mock

import pytest

from aiteam import runtime
from aiteam.runtime import coordinator, identity, inspection, lifecycle, registry, restart
from aiteam.runtime.center import CenterError
from aiteam.types import RuntimeStatus
from unit.slow_port import SlowPort

PORT = 49234
URL = f"http://127.0.0.1:{PORT}"


@pytest.fixture
def service(tmp_path, monkeypatch):
    """A registered service that is not running. Its health request gets no answer either."""
    monkeypatch.setenv("AITEAM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AITEAM_DIAGNOSTICS_DIR", str(tmp_path / "diagnostics"))
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("AITEAM_API_URL", "AITEAM_DB_PATH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(inspection.sys, "platform", "darwin")
    status = RuntimeStatus(ok=True, state="stopped", url=URL, port=PORT, db_path=str(tmp_path / "test.db"))
    registry.save(tmp_path / "test.db", status, configured_url=URL)

    def answer(_base, _capability, _deadline, *, probe_seconds):
        inspection.time.sleep(probe_seconds)

    monkeypatch.setattr(inspection, "answer", answer)
    return status


@pytest.mark.parametrize(("timeouts", "listens", "found"), [
    (0, False, False), (3, False, False), (3, True, True), (None, False, None),
], ids=["closed-at-once", "then-closed", "then-listening", "never"])
def test_listening_asks_again_until_the_port_answers_or_the_time_is_up(service, monkeypatch, timeouts, listens, found):
    port = SlowPort(monkeypatch, timeouts=timeouts, listens=lambda: listens)
    started = port.now
    assert inspection.listening("127.0.0.1", PORT, 5) is found
    if timeouts is None:
        assert 5 <= port.now - started < 5.1 and port.attempts > 10
    else:
        assert port.attempts == timeouts + 1
        assert port.now - started < 1 and (timeouts or port.now == started)


def test_another_connection_error_is_no_answer_either(service, monkeypatch):
    port = SlowPort(monkeypatch, timeouts=0)
    refused = Mock(side_effect=[OSError(49, "Can't assign requested address"), ConnectionRefusedError])
    monkeypatch.setattr(inspection.socket, "create_connection", refused)
    started = port.now
    assert inspection.listening("127.0.0.1", PORT, 1) is False and port.now > started


@pytest.mark.parametrize(("timeouts", "listens", "problem"), [
    (8, False, None), (8, True, "port_occupied"), (None, False, "port_occupied"),
], ids=["then-closed", "then-listening", "never"])
def test_a_stop_waits_for_the_port_until_its_own_deadline(service, tmp_path, monkeypatch, timeouts, listens, problem):
    port = SlowPort(monkeypatch, restart, timeouts=timeouts, listens=lambda: listens)
    deadline = port.now + 30
    error = restart.release_error(tmp_path / "test.db", service, deadline)
    assert (error and error["error"]) == problem
    assert (port.now >= deadline) is (timeouts is None)


def test_moving_the_center_waits_for_its_new_port(service, tmp_path, monkeypatch):
    port = SlowPort(monkeypatch, lifecycle, timeouts=8)
    lifecycle._require_available(tmp_path / "test.db", URL, port.now + 30)
    port.timeouts = None
    with pytest.raises(CenterError, match="无法确认中心作业的地址"):
        lifecycle._require_available(tmp_path / "test.db", URL, port.now + 30)


def test_a_probe_leaves_time_to_name_the_process_on_a_port_that_never_answers(service, monkeypatch):
    port = SlowPort(monkeypatch, timeouts=None)
    budgets = []

    def holders(_port, *, timeout):
        budgets.append(timeout)
        return {97}

    monkeypatch.setattr(identity, "listener_pids", holders)
    monkeypatch.setattr(identity, "classify_api_process", lambda _pid: (identity.NOT_OURS, None))
    started = port.now
    for seconds in (2, 10, 300):
        assert inspection.probe(service, "api", seconds).reason == "port_occupied"
    assert all(budget > 0.4 for budget in budgets[:2]) and budgets[2] > 250, "the port has a limit of its own"
    assert port.now - started < 2 + 10 + 12


def test_a_service_can_start_on_a_port_that_is_slow_to_say_it_is_free(service, tmp_path, monkeypatch):
    monkeypatch.setattr(identity, "listener_pids", lambda *_args, **_kwargs: set())
    SlowPort(monkeypatch, coordinator, timeouts=8)
    started = Mock(side_effect=lambda _db, status, **_options: status.model_copy(update={"state": "running"}))
    monkeypatch.setattr(coordinator.startup, "ensure_locked", started)
    with runtime.foreground_claim(URL, db_path=tmp_path / "test.db") as claim:
        assert claim(URL).state == "starting"
    assert runtime.apply("start", db_path=tmp_path / "test.db", url=URL, timeout=30).state == "running"
    assert started.call_args.args[1].state == "stopped"


def test_a_stop_gives_a_slow_port_the_time_that_a_restart_keeps_for_recovery(service, tmp_path, monkeypatch):
    monkeypatch.setattr(identity, "listener_pids", lambda *_args, **_kwargs: set())
    SlowPort(monkeypatch, coordinator, timeouts=8)
    stopped = runtime.apply("stop", db_path=tmp_path / "test.db", url=URL, timeout=30)
    assert stopped.ok and stopped.state in ("stopped", "paused"), stopped
    assert runtime.apply("restart", db_path=tmp_path / "test.db", url=URL, timeout=30).reason == "ownership_unknown"
