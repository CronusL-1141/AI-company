"""Recovery must recognize today's service while preserving the user's original login choice."""

import pytest
from unit.desktop.payload_fixture import build_payload
from unit.desktop.test_login_service import system as system

from aiteam import runtime
from aiteam.desktop import handoff, layout, maintenance, program_state, resident
from aiteam.desktop.layout import PackageError
from aiteam.runtime import provider, registry, restart


def _interrupt_update(system, monkeypatch, module, boundary):
    assert resident.initialize(system.root)["running"]
    first = system.live
    medium = system.root.parent / "incoming"
    build_payload(medium, "replacement")

    def interrupt(*_args, **_kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as cut:
        cut.setattr(module, boundary, interrupt)
        with pytest.raises(KeyboardInterrupt):
            maintenance.run("update", payload=medium)
    journal = program_state.pending(system.root)
    assert (journal.service.pid, journal.service.created_at) == (first.pid, first.created_at)
    assert journal.service.manager == "resident" and not system.live
    return journal


def _assert_repaired(system):
    assert maintenance.run("repair")["build_id"] == "replacement"
    assert program_state.pending(system.root) is None
    assert layout.selected_version(system.root).name == system.live.build_id == "replacement"
    saved = registry.load(system.db)
    assert saved.manager == system.live.manager == "resident"
    assert saved.url == system.live.url == system.url
    assert provider.same(saved.provider, system.live.provider) and not saved.paused
    effects = list(system.effects)
    assert maintenance.run("repair")["ok"] and system.effects == effects


@pytest.mark.parametrize("relaunched", [False, True], ids=["exited", "new-login-pid"])
def test_repair_after_interrupting_a_resident_stop(system, monkeypatch, relaunched):
    journal = _interrupt_update(system, monkeypatch, resident, "_wait_exit")
    assert journal.step == "stopping"
    if relaunched:
        system.enable(system.root)
        system.live.created_at += 10
        assert system.live.pid != journal.service.pid
    _assert_repaired(system)
    assert system.effects == ["enable", "disable"] * (2 if relaunched else 1) + ["enable"]


def test_repair_leaves_an_unrelated_service_in_place_and_explains_how_to_continue(system, monkeypatch):
    _interrupt_update(system, monkeypatch, resident, "_wait_exit")
    system.live = system.running("on_demand", 4051)
    system.live.provider = provider.current()
    snapshot = registry.snapshot(system.db)
    with pytest.raises(PackageError, match="desktop repair"):
        maintenance.run("repair")
    assert registry.snapshot(system.db) == snapshot and system.live.pid == 4051
    assert system.effects == ["enable", "disable"]
    system.live = None
    _assert_repaired(system)


def test_repair_rechecks_a_restart_between_stop_and_registration(system, monkeypatch):
    journal = _interrupt_update(system, monkeypatch, handoff, "register")
    assert journal.step == "select"
    stopped = registry.load(system.db)
    assert stopped.paused
    registry.save(system.db, stopped.model_copy(update={"state": "stopped", "paused": False}))
    system.enable(system.root)
    assert not system.live.paused and system.live.pid != journal.service.pid
    _assert_repaired(system)
    assert system.effects == ["enable", "disable", "enable", "disable", "enable"]


def test_repair_preserves_another_registration_after_the_new_version_was_selected(system, monkeypatch):
    _interrupt_update(system, monkeypatch, maintenance, "_publish")
    other = registry.load(system.db).model_copy(update={"provider": provider.current()})
    registry.save(system.db, other)
    snapshot = registry.snapshot(system.db)
    with pytest.raises(PackageError, match="desktop repair") as caught:
        maintenance.run("repair")
    assert caught.value.reason == "source_mismatch"
    assert registry.snapshot(system.db) == snapshot and system.effects == ["enable", "disable"]


def test_repair_resumes_login_if_the_user_started_the_new_version_first(system, monkeypatch):
    journal = _interrupt_update(system, monkeypatch, maintenance, "_publish")
    assert journal.step == "publish" and registry.load(system.db).paused
    started = runtime.apply("start", db_path=system.db)
    assert started.state == "running" and started.manager == "on_demand"
    assert provider.same(started.provider, journal.target)

    def stop(database, service, *, deadline, allow_signal):
        assert database == system.db and not allow_signal
        assert (service.pid, service.created_at) == (started.pid, started.created_at)
        assert service == system.live
        system.effects.append("stop-demand")
        system.live = None
        return {"success": True}

    monkeypatch.setattr(restart, "stop_local_api", stop)
    _assert_repaired(system)
    assert system.effects == ["enable", "disable", "demand", "stop-demand", "enable"]


@pytest.mark.parametrize("refusal", ["managed", "busy_agents", "ownership_unverified"])
def test_resuming_login_keeps_process_and_task_guards(system, monkeypatch, refusal):
    _interrupt_update(system, monkeypatch, maintenance, "_publish")
    started = runtime.apply("start", db_path=system.db)
    assert started.state == "running" and started.manager == "on_demand"
    if refusal == "managed":
        system.live.provider = provider.current()
    elif refusal == "busy_agents":
        system.busy = True
    else:
        monkeypatch.setattr(restart, "pin_process", lambda *_args, **_kwargs: None)
    snapshot = registry.snapshot(system.db)
    with pytest.raises(PackageError) as caught:
        maintenance.run("repair")
    assert caught.value.reason == refusal
    if refusal == "managed":
        assert "desktop repair" in str(caught.value)
    assert system.live.pid == started.pid and system.effects == ["enable", "disable", "demand"]
    assert registry.snapshot(system.db) == snapshot and program_state.pending(system.root).step == "resume"
