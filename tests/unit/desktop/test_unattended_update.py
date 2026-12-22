"""An update that nobody watches: checked before the switch, undone after a failed start, tidied afterwards."""

import itertools
import json
import os
import subprocess
import sys
from pathlib import Path

import psutil
import pytest
from unit.desktop.payload_fixture import SelfChecks, build_payload
from unit.desktop.test_login_service import system as system
from unit.desktop.test_maintenance import _cli
from unit.desktop.test_maintenance import program as program
from unit.slow_port import SlowPort

from aiteam import paths, runtime
from aiteam.desktop import (
    handoff,
    host,
    install,
    layout,
    maintenance,
    program_state,
    removal,
    removal_processes,
    resident,
    resident_manager,
    versions,
)
from aiteam.desktop.layout import PackageError
from aiteam.hooks import http_hooks
from aiteam.runtime import coordinator, inspection, provider, readiness, registry, restart, startup, upgrade
from aiteam.runtime.inspection import listening, observe, unanswered
from aiteam.runtime.readiness import failure, incompatible
from aiteam.runtime.startup import wait_ready
from aiteam.storage import local_service
from aiteam.storage.schema_generation import SCHEMA_GENERATION
from aiteam.types import DesktopLogin, RuntimeStatus


@pytest.fixture(autouse=True)
def no_other_processes(monkeypatch):
    """Other programs on this machine are neither listed nor stopped."""
    monkeypatch.setattr(restart.identity, "listener_pids", lambda *_args, **_kwargs: set())
    monkeypatch.setattr(removal_processes, "program_in_use", lambda *_: False)


def _kill_update(monkeypatch, module, call, **options):
    """End an update the moment it reaches *call*. Its record stays behind."""
    def killed(*_args, **_kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as cut:
        cut.setattr(module, call, killed)
        with pytest.raises(KeyboardInterrupt):
            maintenance.run(options.pop("action", "update"), **options)


def _builds(root):
    return sorted(path.name for path in (root / "versions").iterdir())


def test_a_release_that_fails_its_own_check_is_discarded_while_the_service_runs(program):
    program.checks.broken["new"] = "ImportError: cannot import name 'missing'"
    refused = _cli("update", ok=False)
    assert refused["reason"] == "self_check_failed" and "cannot import name" in refused["message"]
    assert not program.effects and program.status.pid == 10001
    assert _builds(program.root) == ["old"] and layout.selected_version(program.root).name == "old"
    assert _cli("update", "--finish", ok=False)["reason"] == "not_prepared"
    program.checks.broken.clear()
    assert _cli("update")["build_id"] == "new"


def test_the_release_is_checked_once_and_given_two_minutes(program, monkeypatch):
    limits = []
    preflight = restart.preflight
    monkeypatch.setattr(restart, "preflight",
                        lambda *args, **kwargs: limits.append(kwargs["limit"]) or preflight(*args, **kwargs))
    program.busy = True
    assert _cli("update", ok=False)["reason"] == "busy"
    program.busy = False
    assert _cli("update", "--finish")["build_id"] == "new"
    assert program.checks.checked == ["new"] and limits == [120]


def test_a_rollback_record_of_an_earlier_format_means_nothing_to_go_back_to(program, sandbox):
    assert _cli("update")["build_id"] == "new"
    path = program.root / program_state.PREVIOUS
    record = json.loads(path.read_text())
    del record["clock"]
    path.write_text(json.dumps({**record, "schema_digest": "0" * 64}))
    assert _cli("rollback", ok=False)["reason"] == "no_previous"
    assert _cli("repair")["build_id"] == "new" and program.status.state == "running"
    later = sandbox / "later installer"
    build_payload(later, "later")
    assert _cli("update", "--payload", str(later))["build_id"] == "later"
    assert _cli("rollback")["build_id"] == "new", "the update wrote a record of its own"


def test_a_release_that_cannot_start_is_replaced_by_the_one_before_it(program):
    program.cannot_start = {"new"}
    result = _cli("update", ok=False)
    assert result["reason"] == "update_reverted" and result["build_id"] == "old"
    assert "已换回" in result["message"] and "退出码 1" in result["message"]
    assert program.effects == [("stop", "old"), ("start", "new"), ("start", "old")]
    assert program.status.build_id == "old" and program.status.url == program.url
    assert layout.selected_version(program.root).name == "old"
    assert not program_state.pending(program.root) and program.status.state == "running"
    assert not registry.load(program.db).paused and program.task() == ("keep",)
    assert _cli("rollback", ok=False)["reason"] == "no_previous"


def test_a_failed_release_under_login_keeps_the_login_choice(system):
    resident.initialize(system.root)
    medium = system.root.parent / "broken release"
    build_payload(medium, "broken")
    before = layout.selected_version(system.root).name

    def start():
        system.publish = layout.selected_version(system.root).name != "broken"

    system.on_start = start
    result = maintenance.run("update", payload=medium)
    assert result["reason"] == "update_reverted" and "规定时间" in result["message"]
    assert "restart" not in result["message"]
    assert system.effects == ["enable", "disable", "enable", "disable", "enable"]
    assert system.live.build_id == before and system.live.manager == "resident"
    saved = registry.load(system.db)
    assert saved.manager == "resident" and not saved.paused
    assert json.loads((system.root / program_state.LOGIN).read_text())["enabled"]


def test_a_later_release_gets_out_of_two_that_cannot_start(program, sandbox):
    program.cannot_start = {"new", "old"}
    stuck = _cli("update", ok=False)
    assert stuck["reason"] == "child_exited" and "换回 1.2.3 也没有成功" in stuck["message"]
    assert program_state.pending(program.root).action == "rollback"
    assert _cli("repair", ok=False)["reason"] == "child_exited"
    assert _cli("rollback", ok=False)["reason"] == "pending_operation"

    fixed = sandbox / "fixed installer"
    build_payload(fixed, "fixed")
    program.checks.broken["fixed"] = "ImportError: damaged"
    assert _cli("update", "--payload", str(fixed), ok=False)["reason"] == "self_check_failed"
    assert program_state.pending(program.root).action == "rollback", "still recoverable"
    program.checks.broken.clear()
    assert _cli("update", "--payload", str(fixed))["build_id"] == "fixed"
    assert program.status.build_id == "fixed" and program.status.state == "running"
    assert not program_state.pending(program.root)


def test_an_update_first_finishes_the_one_that_was_cut_off(program, sandbox, monkeypatch):
    _kill_update(monkeypatch, versions, "activate")
    later = sandbox / "later installer"
    build_payload(later, "later")
    assert _cli("update", "--payload", str(later))["build_id"] == "later"
    assert program.effects == [("stop", "old"), ("start", "new"), ("stop", "new"), ("start", "later")]


@pytest.mark.parametrize("paused", [False, True], ids=["running", "paused-by-the-user"])
@pytest.mark.parametrize("again", [(), ("--finish",)], ids=["last-opened", "prepared"])
def test_the_same_update_again_goes_on_with_the_first_record(program, monkeypatch, again, paused):
    if paused:
        program.status = program.status.model_copy(update={"state": "paused", "paused": True, "pid": None})
        registry.save(program.db, program.status)
    _kill_update(monkeypatch, handoff, "resume")
    assert _cli("update", *again)["build_id"] == "new"
    assert program.effects == ([] if paused else [("stop", "old"), ("start", "new")])
    assert program.status.state == ("paused" if paused else "running")
    assert registry.load(program.db).paused is paused and not program_state.pending(program.root)


def test_the_same_update_again_keeps_the_login_choice(system, monkeypatch):
    resident.initialize(system.root)
    medium = system.root.parent / "next release"
    build_payload(medium, "next")
    _kill_update(monkeypatch, handoff, "resume", payload=medium)
    assert maintenance.run("update", payload=medium)["build_id"] == "next"
    assert system.effects == ["enable", "disable", "enable"]
    assert system.live.build_id == "next" and system.live.manager == "resident"
    saved = registry.load(system.db)
    assert saved.manager == "resident" and not saved.paused


def test_the_same_update_again_does_not_try_a_release_that_cannot_start_twice(program, monkeypatch):
    program.cannot_start = {"new"}
    _kill_update(monkeypatch, versions, "activate")
    assert _cli("update", ok=False)["reason"] == "update_reverted"
    assert program.effects == [("stop", "old"), ("start", "new"), ("start", "old")]
    assert program.status.build_id == "old" and not program_state.pending(program.root)


def test_an_update_first_gives_the_service_back_to_another_installation(program, monkeypatch):
    original = provider.current()
    program_state.write(program.root, program_state.LOGIN,
                        DesktopLogin(database=program.db, url=program.url, enabled=False))
    program.status.provider = original
    registry.save(program.db, program.status, configured_url=program.url)
    assert _cli("switch", "--to", "package")["provider"] == "package"
    _kill_update(monkeypatch, handoff, "resume", action="rollback")
    program.effects.clear()
    assert _cli("update")["build_id"] == "new"
    assert program.effects == [("start", "old")] and program.status.state == "running"
    saved = registry.load(program.db)
    assert provider.same(saved.provider, original) and not saved.paused


def test_a_release_still_starting_after_an_interruption_is_waited_for(program, monkeypatch):
    _kill_update(monkeypatch, handoff, "resume")
    stopped = program.status
    program.status = unanswered(stopped, started_at=0)
    program.launcher_confirms = False  # It was the one that was killed.

    def settle(db, url, *_args):
        assert (db, url) == (program.db, program.url)
        program.status = stopped
        program.apply("start", db_path=db, url=url, timeout=300)
        return program.status

    monkeypatch.setattr(handoff.coordinator, "inspect_until_settled", settle)
    assert _cli("repair")["build_id"] == "new"
    assert program.effects == [("stop", "old"), ("start", "new")] and program.status.build_id == "new"
    assert not registry.load(program.db).paused


@pytest.mark.parametrize(("fault", "named"), [("unreadable", "任务数据"), ("without_pages", "页面")],
                         ids=["no-data", "no-pages"])
def test_a_release_that_answers_but_cannot_be_used_is_undone(program, monkeypatch, fault, named):
    def end(url, release):
        assert (url, release.name) == (program.url, "new") and program_state.pending(program.root)
        program.status = program.status.model_copy(update={"state": "stopped", "pid": None})

    monkeypatch.setattr(restart, "stop_unready", end)
    monkeypatch.setattr(handoff, "_USABLE_SECONDS", 0.05)
    setattr(program.health, fault, {"new"})
    result = _cli("update", ok=False)
    assert result["reason"] == "update_reverted" and named in result["message"]
    assert program.effects == [("stop", "old"), ("start", "new"), ("start", "old")]
    assert program.status.build_id == "old" and program.status.state == "running"
    assert not program_state.pending(program.root) and not registry.load(program.db).paused


def test_a_login_release_that_cannot_read_its_data_is_undone(system, monkeypatch):
    resident.initialize(system.root)
    before = system.live.build_id
    medium = system.root.parent / "unreadable release"
    build_payload(medium, "unreadable")
    system.health.unreadable = {"unreadable"}
    monkeypatch.setattr(handoff, "_USABLE_SECONDS", 0.05)
    assert maintenance.run("update", payload=medium)["reason"] == "update_reverted"
    assert system.effects == ["enable", "disable", "enable", "disable", "enable"]
    assert system.live.build_id == before and system.live.manager == "resident"


def test_a_release_whose_first_read_fails_is_asked_again(program, monkeypatch):
    program.health.unreadable = {"new"}
    monkeypatch.setattr(readiness.time, "sleep", lambda _seconds: program.health.unreadable.clear())
    assert _cli("update")["build_id"] == "new"


@pytest.mark.parametrize(("reason", "reverts"), [("child_exited", True), ("ownership_unknown", False)])
def test_only_a_release_that_never_answered_is_undone(program, monkeypatch, reason, reverts):
    apply = program.apply

    def refuse(action, **kwargs):
        answer = apply(action, **kwargs)
        return answer if answer.ok or action == "stop" else answer.model_copy(update={"reason": reason})

    monkeypatch.setattr(runtime, "apply", refuse)
    program.cannot_start = {"new"}
    result = _cli("update", ok=False)
    assert result["reason"] == ("update_reverted" if reverts else reason)
    assert layout.selected_version(program.root).name == ("old" if reverts else "new")
    assert bool(program_state.pending(program.root)) is not reverts


@pytest.mark.parametrize(("processes", "exits"), [
    ([False] * 20, False),                         # The manager may put off the first launch.
    ([True, False, False, None, True, True], False),  # One exit, then it stays up.
    ([True, False, True, None, False], True),
], ids=["late", "once", "keeps-exiting"])
def test_a_login_job_is_given_up_after_its_second_exit(monkeypatch, sandbox, processes, exits):
    seen = iter(processes)

    def inspect(_root):
        running = next(seen)
        return {"registered": running is not None, "running": bool(running)}

    monkeypatch.setattr(resident_manager, "inspect", inspect)
    monkeypatch.setattr(resident._ExitWatch, "_INTERVAL", 0.0)
    watch = resident._ExitWatch(sandbox)
    assert [watch() for _ in processes] == [False] * (len(processes) - 1) + [exits]


def test_a_login_job_that_keeps_exiting_is_replaced_without_waiting_out_the_budget(system, monkeypatch):
    resident.initialize(system.root)
    running = itertools.cycle([True, False])
    monkeypatch.setattr(resident_manager, "inspect", lambda root: system.inspect(root) | (
        {"running": next(running)} if system.job and not system.live else {}))
    medium = system.root.parent / "crashing release"
    build_payload(medium, "crashing")

    def start():
        system.publish = layout.selected_version(system.root).name != "crashing"

    system.on_start = start
    monkeypatch.setattr(startup, "wait_ready", wait_ready)
    monkeypatch.setattr(startup, "observe", system.observe)
    monkeypatch.setattr(resident._ExitWatch, "_INTERVAL", 0.0)
    result = maintenance.run("update", payload=medium)
    assert result["reason"] == "update_reverted" and "反复退出" in result["message"]
    assert system.live.build_id != "crashing"


@pytest.mark.parametrize("newer", [True, False], ids=["drops-this-generation", "lacks-this-generation"])
def test_a_release_of_another_interface_generation_replaces_the_running_one(program, monkeypatch, newer):
    generation = paths.API_CONTRACT + 1 if newer else paths.API_CONTRACT - 1
    contract = {"current": generation, "oldest_client": generation if newer else 1}
    program.checks.contracts["new"] = contract
    apply = program.apply

    def through_health_only(action, **kwargs):
        answer = apply(action, **kwargs)
        denied = incompatible(contract, "1.2.3", answer.provider)
        return answer if action == "stop" else failure(denied.error, denied.detail, answer,
                                                       detail=denied.model_dump(mode="json"))

    monkeypatch.setattr(runtime, "apply", through_health_only)
    program.launcher_confirms = False
    assert _cli("update")["build_id"] == "new"
    assert program.status.build_id == "new" and not program_state.pending(program.root)
    assert not registry.load(program.db).paused


@pytest.fixture
def slow_port(system, monkeypatch):
    """The login service behind a real port check. Its port takes eight attempts to say anything."""
    port = SlowPort(monkeypatch, resident, coordinator, timeouts=8, listens=lambda: bool(system.live) or port.taken)
    port.taken = False
    monkeypatch.setattr(inspection, "listening", listening)
    for module in (inspection, coordinator):
        monkeypatch.setattr(module, "observe", observe)
    monkeypatch.setattr(inspection, "answer", lambda *_args, **_kwargs: system.live and system.live.model_copy())
    monkeypatch.setattr(local_service, "service_running", lambda _db: bool(system.live))
    monkeypatch.setattr(local_service, "service_owner", lambda _db: system.live and system.live.pid)
    return port


def test_an_update_waits_for_a_port_that_is_slow_to_say_it_is_free(system, slow_port):
    resident.initialize(system.root)
    medium = system.root.parent / "next release"
    build_payload(medium, "next")
    assert maintenance.run("update", payload=medium)["ok"]
    assert system.live.build_id == "next" and system.live.manager == "resident"
    assert system.effects == ["enable", "disable", "enable"]


@pytest.mark.parametrize("taken", [False, True], ids=["never-answers", "taken-by-another-program"])
def test_an_update_starts_nothing_on_a_port_that_is_not_free(system, slow_port, taken):
    resident.initialize(system.root)
    medium = system.root.parent / "next release"
    build_payload(medium, "next")
    slow_port.taken, slow_port.timeouts = taken, 8 if taken else None
    with pytest.raises(PackageError) as refused:
        maintenance.run("update", payload=medium)
    assert refused.value.reason == "shutdown_timeout" and not system.live
    assert system.effects == ["enable", "disable"]
    slow_port.taken, slow_port.timeouts = False, 8
    assert maintenance.run("update", payload=medium)["build_id"] == "next"
    assert system.live.build_id == "next" and system.live.manager == "resident"


_LISTENER = """
import signal, socket, sys
signal.signal(signal.SIGTERM, signal.SIG_IGN)
listener = socket.create_server(("127.0.0.1", 0))
print(listener.getsockname()[1], flush=True)
signal.pause()
"""


@pytest.mark.skipif(os.name != "posix", reason="Windows ends a process without a signal it could ignore")
def test_only_the_failed_releases_own_hung_listener_is_ended(sandbox, monkeypatch):
    monkeypatch.setattr(restart, "_UNREADY_STOP_SECONDS", 0.2)
    with subprocess.Popen([sys.executable, "-c", _LISTENER], stdout=subprocess.PIPE, text=True) as child:
        try:
            url = f"http://127.0.0.1:{int(child.stdout.readline())}"
            monkeypatch.setattr(restart.identity, "listener_pids", lambda *_args, **_kwargs: {child.pid})
            restart.stop_unready(url, sandbox)
            assert child.poll() is None, "another program owns this port"
            restart.stop_unready(url, Path(psutil.Process(child.pid).exe()).resolve().parent)
            assert child.wait(timeout=10) < 0
        finally:
            child.kill()


@pytest.fixture
def installed(package, sandbox, monkeypatch):
    """An installation with ownership receipts, as the window creates it, and its service stopped."""
    SelfChecks(monkeypatch)
    shell = sandbox / "application"
    shell.touch()
    root = install.window_installation(shell, explicit=True)
    database = install.database_path(root)
    database.touch()
    status = RuntimeStatus(ok=True, state="stopped", db_path=str(database), url=paths.api_url_for(46381), port=46381)
    monkeypatch.setattr(runtime, "inspect", lambda **_kwargs: status.model_copy())
    monkeypatch.setattr(runtime, "apply", lambda *_args, **_kwargs: pytest.fail("the service was stopped before"))
    return root


def _update(root, build):
    medium = root.parent / f"medium {build}"
    build_payload(medium, build)
    assert maintenance.run("update", payload=medium)["build_id"] == build


def test_updates_leave_the_current_release_and_the_one_before(installed, package):
    entries = {name: layout.executable(installed, name) for name in layout.ENTRIES}
    for build in ("second", "third"):
        _update(installed, build)
    assert _builds(installed) == ["second", "third"]
    assert set(json.loads((installed / "program-ownership.json").read_text())["builds"]) == {"second", "third"}
    assert all(entry.read_bytes().endswith(f"third {name}".encode()) for name, entry in entries.items())
    assert maintenance.run("rollback")["build_id"] == "second"
    assert maintenance.run("uninstall")["removed"] and not (installed / "versions").exists()


def test_a_release_still_in_use_waits_for_a_later_update(installed, package, monkeypatch):
    session = package.name
    monkeypatch.setattr(removal_processes, "program_in_use", lambda version, _entries: version.name == session)
    for build in ("second", "third"):
        _update(installed, build)
    assert _builds(installed) == sorted([session, "second", "third"])
    monkeypatch.setattr(removal_processes, "program_in_use", lambda *_: False)
    _update(installed, "fourth")
    assert _builds(installed) == ["fourth", "third"]


def test_what_an_interrupted_copy_left_is_removed(installed):
    parent, prefix = versions._stage_location(installed)
    abandoned = parent / f"{prefix}ab12cd_3"
    (abandoned / "second" / ".launchers").mkdir(parents=True)
    (abandoned / "second/half a file").write_bytes(b"x")
    _update(installed, "second")
    assert not abandoned.exists() and layout.selected_version(installed).name == "second"


def test_a_clean_up_that_fails_does_not_fail_the_update(installed, monkeypatch, caplog):
    _update(installed, "second")
    monkeypatch.setattr(removal, "_delete", lambda *_: (_ for _ in ()).throw(PermissionError("in use")))
    _update(installed, "third")
    assert "in use" in caplog.text and layout.selected_version(installed).name == "third"


@pytest.fixture
def window(program, monkeypatch):
    """Open the application bundle whose payload is *program.seed*, up to the installed launcher."""
    opened = []

    def launch(command, **_options):
        """The installed launcher's dashboard command: its answer and exit code, also when it has no page."""
        opened.append((command[1:], layout.selected_version(program.root).name))
        service = program.status
        if service.paused and "--resume" not in command:
            service = startup.paused(service)
        elif service.state != "running":
            service = runtime.apply("start", db_path=program.db, url=program.url, timeout=300)
        answer = {"ok": True, "url": service.url} if service.ok else {
            "ok": False, "reason": service.reason, "message": service.message}
        return subprocess.CompletedProcess(command, 0 if service.ok else 1, stdout=json.dumps(answer))

    def open_application(release, build, **options):
        version = program.root.parent / build / "versions" / build
        if not version.exists():
            build_payload(version.parents[1], build, release)
        monkeypatch.setattr(layout, "running_version", lambda: version)
        opened.clear()
        return host._open_window(program.application, True, **options), [build for _, build in opened]

    monkeypatch.setattr(host.subprocess, "run", launch)
    return open_application


def test_opening_a_newer_installer_updates_and_an_older_one_does_not(program, window):
    page, opened = window("1.2.4-beta.1", "newer")
    assert page["notice"] == "已更新到 1.2.4-beta.1。" and opened == ["old", "newer"]
    assert program.status.build_id == "newer"
    for release, build in (("1.2.3", "older"), ("1.2.4-beta.1", "rebuilt")):
        page, opened = window(release, build)
        assert "notice" not in page and opened == ["newer"], "opens without any change"
    assert program.effects == [("stop", "old"), ("start", "newer")]
    window("1.2.3", "older-again")
    refused = _cli("update", ok=False)
    assert refused["reason"] == "older_payload" and "1.2.3" in refused["message"]
    assert _cli("update", "--payload", str(program.root.parent / "older-again"))["build_id"] == "older-again"


def test_the_window_that_updated_also_says_why_tool_calls_will_not_arrive(program, window, monkeypatch):
    line = http_hooks.USER_LINES[http_hooks.REASON_OLD_CC_DESKTOP]["zh"].format(version="2.1.62")
    monkeypatch.setattr(maintenance, "_undelivered", lambda _change: [line])
    assert window("1.2.4", "newer")[0]["notice"] == f"已更新到 1.2.4。{line}。"


def test_a_stopped_service_is_started_first_so_that_a_bad_release_is_undone(program, window):
    program.status = program.status.model_copy(update={"state": "stopped", "pid": None})
    registry.save(program.db, program.status)
    program.cannot_start = {"broken"}
    page, opened = window("1.3.0", "broken")
    assert "已换回 1.2.3" in page["notice"] and opened == ["old", "old"]
    assert program.status.build_id == "old" and program.status.state == "running"
    page, opened = window("1.3.0", "broken")
    assert "notice" not in page and opened == ["old"], "the release that was undone is not tried again"
    assert window("1.3.1", "repaired")[0]["notice"] == "已更新到 1.3.1。"


@pytest.mark.parametrize("reason", ["paused", "not_running"])  # The second with AITEAM_API_URL set.
def test_a_pause_the_user_chose_puts_the_update_off_until_the_service_runs_again(program, window, monkeypatch, reason):
    monkeypatch.setattr(startup, "paused", lambda service: failure(reason, "服务没有运行。", service))
    program.status = program.status.model_copy(update={"state": "paused", "paused": True, "pid": None})
    registry.save(program.db, program.status)
    program.cannot_start = {"broken"}
    page, opened = window("1.3.0", "broken")
    assert page["reason"] == reason and "notice" not in page and opened == ["old"]
    assert _builds(program.root) == ["old"] and not program.effects and registry.load(program.db).paused
    page, opened = window("1.3.0", "broken", resume=True)
    assert "已换回 1.2.3" in page["notice"] and opened == ["old", "old"]
    assert program.status.build_id == "old" and program.status.state == "running"


def test_a_newer_installer_replaces_a_release_that_does_not_start(program, window):
    program.status = program.status.model_copy(update={"state": "stopped", "pid": None})
    registry.save(program.db, program.status)
    program.cannot_start = {"old"}
    page, opened = window("1.3.0", "repaired")
    assert page["ok"] and page["notice"] == "已更新到 1.3.0。" and opened == ["old", "repaired"]


def test_an_open_window_does_not_update_under_running_tasks_or_change_the_database(program, window):
    program.busy = True
    page, opened = window("1.3.0", "newer")
    assert page["ok"] and "任务" in page["notice"] and opened == ["old", "old"]
    program.busy = False
    _migrating_release(program, installed="SCHEMA_GENERATION = 1\n")
    page, opened = window("2.0.0", "migrating")
    assert "升级后不能退回旧版" in page["notice"] and opened == ["old", "old"]
    assert not program.effects and layout.selected_version(program.root).name == "old"


def _migrating_release(program, *, installed):
    """An installer whose release raises the database to generation 2, over a program that declares *installed*."""
    medium = program.root.parent / "migrating"
    build_payload(medium, "migrating", "2.0.0")
    for root, build, declared in ((medium, "migrating", "SCHEMA_GENERATION = 2\n"), (program.root, "old", installed)):
        (layout.code_root(root / "versions" / build) / "aiteam/storage/schema_generation.py").write_text(declared)


def test_an_open_window_updates_when_the_installed_release_reads_what_the_new_one_writes(program, window):
    _migrating_release(program, installed="SCHEMA_GENERATION = 1\nREADABLE_GENERATION = 2\n")
    page, opened = window("2.0.0", "migrating")
    assert page["notice"] == "已更新到 2.0.0。" and opened == ["old", "migrating"]


def test_the_structure_a_release_writes_is_read_without_running_it():
    import aiteam

    assert upgrade.schema_generation(Path(aiteam.__file__).parents[1]) == SCHEMA_GENERATION
    assert upgrade.schema_generation(Path(__file__).parent) is None
