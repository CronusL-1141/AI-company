"""Replacement policy at the shared runtime control seam."""

import time
from unittest.mock import Mock

import pytest

from aiteam.runtime import control, provider
from aiteam.types import RuntimeStatus

URL = "http://127.0.0.1:27166"


@pytest.fixture
def running(tmp_path, monkeypatch):
    db = tmp_path / "service.db"
    db.touch()
    target = provider.current()
    status = RuntimeStatus(ok=True, state="running", url=URL, port=27166, db_path=str(db),
                           pid=136, created_at=20.0, version="1.19.0", provider=target)
    plan = {
        "success": True, "provider": target.model_dump(), "version": "1.19.0.post1", "port": 27166,
    }
    monkeypatch.setattr(control.restart, "preflight", Mock(return_value=plan))
    monkeypatch.setattr(control.restart, "pin_process", Mock(return_value=object()))
    monkeypatch.setattr(control.restart, "guard_idle", Mock(return_value=None))
    monkeypatch.setattr(control.restart, "stop_local_api", Mock(return_value={"success": True}))
    monkeypatch.setattr(control.registry, "load", Mock(return_value=status))
    monkeypatch.setattr(control.registry, "save", Mock())
    return db, status


def _change(db, status, **overrides):
    options = {
        "replacing": True, "force": False, "source_root": "", "dry_run": False,
        "expected_pid": None, "expected_created_at": None, "migrating": False,
        "deadline": time.monotonic() + 20,
    }
    return control.change(db, status, **(options | overrides))


def test_verified_restart_uses_preflight_provider_and_original_address(running, monkeypatch):
    db, status = running
    ready = status.model_copy(update={"pid": 137, "created_at": 30.0, "version": "1.19.0.post1", "started": True})
    spawn = Mock(return_value=ready)
    monkeypatch.setattr(control.startup, "ensure_locked", spawn)
    deadline = time.monotonic() + 15

    result = _change(db, status, expected_pid=136, expected_created_at=20.0, deadline=deadline)

    assert result.ok
    assert result.pid == 137 and result.url == URL
    assert result.detail["old_pid"] == 136 and result.detail["stopped"]
    old_stopped = spawn.call_args.args[1]
    assert old_stopped.state == "stopped" and old_stopped.url == URL
    assert spawn.call_args.kwargs == {
        "capability": "api", "deadline": deadline, "fixed": True, "replacing": True,
        "provider": status.provider, "expected_version": "1.19.0.post1",
    }
    control.registry.save.assert_called_once_with(db, ready)


def test_preflight_failure_keeps_original_process_and_registration(running):
    db, status = running
    control.restart.preflight.return_value = {"success": False, "error": "preflight_failed", "detail": "import failed"}

    result = _change(db, status)

    assert result.reason == "preflight_failed"
    assert result.pid == status.pid
    control.restart.stop_local_api.assert_not_called()
    control.registry.save.assert_not_called()


@pytest.fixture
def older_service(running):
    db, status = running
    return db, status.model_copy(update={
        "ok": False, "reason": "contract_mismatch", "detail": {"reason": "service_too_old"},
    })


@pytest.mark.parametrize("busy", ["busy_agents", "busy_status_unverified"])
def test_restart_across_contract_checks_busy_in_the_verified_database(older_service, busy):
    db, old = older_service
    control.restart.guard_idle.return_value = {"success": False, "error": busy, "detail": "未确认空闲。"}

    result = _change(db, old)

    assert not result.ok and result.reason == busy
    check = control.restart.guard_idle.call_args.kwargs
    assert check["offline"] and check["db_path"] == db and not check["force"]
    control.restart.stop_local_api.assert_not_called()


def test_an_explicit_restart_hands_a_too_old_center_to_launchd(older_service, monkeypatch):
    db, old = older_service
    old = old.model_copy(update={"manager": "center"})
    kicked = Mock(return_value=old.model_copy(update={"ok": True, "reason": "", "pid": 137, "detail": {}}))
    monkeypatch.setattr(control.center, "restart", kicked)

    result = _change(db, old)

    assert result.ok and result.pid == 137
    assert control.restart.guard_idle.call_args.kwargs["offline"]  # never through the interface it no longer speaks
    control.restart.stop_local_api.assert_not_called()


@pytest.mark.parametrize("overrides", [{"automatic": True}, {"replacing": False}])
def test_only_an_explicit_restart_touches_a_too_old_center(older_service, monkeypatch, overrides):
    db, old = older_service
    old = old.model_copy(update={"manager": "center"})
    kicked = Mock()
    monkeypatch.setattr(control.center, "restart", kicked)

    assert not _change(db, old, **overrides).ok
    kicked.assert_not_called()
    control.restart.stop_local_api.assert_not_called()


@pytest.mark.parametrize("reason", ["client_too_old", "unreadable", None])
def test_force_cannot_override_other_contract_refusals(running, reason):
    db, status = running
    refused = status.model_copy(update={
        "ok": False, "reason": "contract_mismatch", "detail": {"reason": reason},
    })

    assert _change(db, refused, force=True) == refused
    control.restart.stop_local_api.assert_not_called()


def test_force_cannot_override_unverified_identity_across_contracts(older_service):
    db, old = older_service
    control.restart.pin_process.return_value = None

    assert _change(db, old, force=True).reason == "ownership_unverified"
    control.restart.stop_local_api.assert_not_called()


def test_automatic_upgrade_still_requires_a_version_increase_across_contracts(older_service):
    db, old = older_service
    control.restart.preflight.return_value["version"] = old.version

    assert _change(db, old, automatic=True).reason == "upgrade_unverified"
    control.restart.stop_local_api.assert_not_called()


@pytest.mark.parametrize("detail", [{}, {"contract": {"current": 3, "oldest_client": 1}}])
def test_matching_version_alone_does_not_confirm_the_preflighted_interface(running, monkeypatch, detail):
    db, status = running
    plan = control.restart.preflight.return_value
    plan["contract"] = {"current": 4, "oldest_client": 1}
    ready = status.model_copy(update={
        "pid": 137, "created_at": 30.0, "version": plan["version"], "started": True,
        "detail": detail,
    })
    monkeypatch.setattr(control.startup, "ensure_locked", Mock(return_value=ready))

    outcome = _change(db, status)

    assert not outcome.ok and outcome.reason == "replacement_unverified"
    control.registry.save.assert_not_called()


def test_failed_restart_reveals_old_process_has_exited(running, monkeypatch):
    db, status = running
    failure = RuntimeStatus(ok=False, state="unavailable", reason="health_timeout", message="新进程未就绪。")
    monkeypatch.setattr(control.startup, "ensure_locked", Mock(return_value=failure))

    result = _change(db, status)

    assert not result.ok and result.reason == "health_timeout"
    assert result.detail["stopped"] and result.detail["old_pid"] == status.pid
    assert "旧服务已退出" in result.message
    control.registry.save.assert_not_called()


def test_stopping_retains_confirmed_exit_if_record_cannot_be_saved(running):
    db, status = running
    control.registry.save.side_effect = OSError("record is read-only")

    result = _change(db, status, replacing=False, migrating=True)

    assert result.reason == "registration_failed"
    assert result.state == "stopped" and result.pid is None
    assert result.detail["stopped"] and result.detail["old_pid"] == status.pid
    assert result.provider == status.provider
    assert control.registry.save.call_args.args[1].provider is None


def test_replacement_on_unexpected_port_is_never_confirmed(running, monkeypatch):
    db, status = running
    ready = status.model_copy(update={
        "pid": 137, "created_at": 30.0, "version": "1.19.0.post1", "url": "http://127.0.0.1:27167",
    })
    monkeypatch.setattr(control.startup, "ensure_locked", Mock(return_value=ready))

    result = _change(db, status)

    assert result.reason == "replacement_unverified"
    control.registry.save.assert_not_called()


def test_stalled_restart_without_verified_idle_leaves_service_alone(running):
    db, current = running
    status = current.model_copy(update={"ok": False, "state": "unavailable", "reason": "api_not_answering"})
    control.restart.guard_idle.return_value = {
        "success": False, "error": "busy_status_unverified", "detail": "忙闲未确认。",
    }

    result = _change(db, status)

    assert result.reason == "busy_status_unverified"
    control.restart.stop_local_api.assert_not_called()


def test_forced_stalled_restart_uses_verified_local_control(running, monkeypatch):
    db, current = running
    status = current.model_copy(update={"ok": False, "state": "unavailable", "reason": "api_not_answering"})
    ready = current.model_copy(update={"pid": 137, "created_at": 30.0, "version": "1.19.0.post1"})
    monkeypatch.setattr(control.startup, "ensure_locked", Mock(return_value=ready))
    deadline = time.monotonic() + 20

    result = _change(db, status, force=True, deadline=deadline)

    assert result.ok and result.pid == 137
    control.restart.stop_local_api.assert_called_once_with(db, status, deadline=deadline, allow_signal=True)


def test_forcing_restart_with_pid_reuse_cannot_stop_another_process(running):
    db, status = running

    result = _change(db, status, force=True, expected_pid=status.pid, expected_created_at=19.0)

    assert result.reason == "ownership_unverified"
    control.restart.stop_local_api.assert_not_called()


def test_automatic_replacement_does_not_fall_back_to_local_signals(running):
    db, current = running
    status = current.model_copy(update={"ok": False, "state": "unavailable", "reason": "api_not_answering"})

    result = _change(db, status, automatic=True)

    assert result is status
    control.restart.stop_local_api.assert_not_called()


def test_automatic_replacement_uses_remaining_time_before_stopping(running):
    db, status = running

    result = _change(db, status, automatic=True, deadline=time.monotonic() + 1)

    assert result.reason == "startup_timeout"
    control.restart.stop_local_api.assert_not_called()


def test_automatic_replacement_does_not_downgrade(running):
    db, status = running
    control.restart.preflight.return_value["version"] = "1.18.0"

    result = _change(db, status, automatic=True)

    assert result.reason == "upgrade_unverified"
    control.restart.stop_local_api.assert_not_called()


def test_automatic_replacement_checks_busy_even_if_force_was_supplied(running):
    db, status = running
    control.restart.guard_idle.return_value = {"success": False, "error": "busy_agents", "detail": "会话工作中。"}

    result = _change(db, status, force=True, automatic=True)

    assert result.reason == "busy_agents"
    assert control.restart.guard_idle.call_args.kwargs["force"] is False
    control.restart.stop_local_api.assert_not_called()


def test_center_replacement_is_delegated_without_direct_shutdown(running, monkeypatch):
    db, current = running
    status = current.model_copy(update={"manager": "center"})
    center = Mock(return_value=status.model_copy(update={"pid": 137}))
    monkeypatch.setattr(control.center, "restart", center)
    deadline = time.monotonic() + 20

    result = _change(db, status, deadline=deadline)

    assert result.ok and result.pid == 137
    center.assert_called_once_with(db, status, deadline=deadline)
    control.restart.stop_local_api.assert_not_called()
