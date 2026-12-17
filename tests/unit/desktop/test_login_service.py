"""Exercise the public resident lifecycle without contacting the machine's user manager."""

import json
import os
import socket
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner
from unit.desktop.payload_fixture import HealthAnswers, SelfChecks, build_payload

from aiteam import paths, runtime
from aiteam.cli.app import app
from aiteam.desktop import install, layout, resident, resident_manager
from aiteam.desktop.layout import PackageError
from aiteam.runtime import coordinator, inspection, provider, registry, restart, startup
from aiteam.types import RuntimeProvider, RuntimeStatus


class System:
    def __init__(self, program, db, port):
        self.root = program
        self.db = db
        self.port = port
        self.url = paths.api_url_for(port)
        self.effects = []
        self.job = False
        self.live = None
        self.available = True
        self.refusal = ""
        self.busy = False
        self.publish = True
        self.on_start = None
        self.ready_budgets = []

    def inspect(self, program):
        assert program == self.root
        if self.refusal or not self.available:
            return {"available": False, "registered": False, "running": False,
                    "reason": self.refusal or "manager_unavailable", "message": "无法确认登录保活。"}
        return {"available": True, "registered": self.job, "running": self.job and bool(self.live),
                "reason": "running" if self.job else "missing", "message": ""}

    def enable(self, program):
        assert program == self.root and self.available and not self.refusal
        self.effects.append("enable")
        current = registry.load(self.db)
        assert current.manager == "resident" and not current.paused
        assert current.url == self.url and current.state == "stopped"
        if self.on_start:
            self.on_start()
        self.job = True
        if self.publish:
            self.live = self.running("resident", 1000 + len(self.effects))

    def disable(self, program):
        assert program == self.root and self.job
        self.effects.append("disable")
        self.job = False
        self.live = None

    def observe(self, db, url, *_args, **kwargs):
        assert db == self.db and url in ("", self.url)
        if self.live:
            return self.live.model_copy()
        return registry.load(db) or RuntimeStatus(ok=True, state="stopped", db_path=str(db),
                                                 url=self.url, port=self.port)

    def running(self, manager, pid):
        version = layout.selected_version(self.root)
        source = RuntimeProvider(kind="desktop", code_root=str(layout.code_root(version)),
                                 python=str(layout.interpreter(version)))
        return RuntimeStatus(ok=True, state="running", db_path=str(self.db), url=self.url, port=self.port,
                             manager=manager, pid=pid, created_at=100.0, provider=source, build_id=version.name)

    def ready(self, base, capability, deadline, *args, **kwargs):
        assert base.state == "starting", "A bound socket can precede HTTP readiness"
        self.ready_budgets.append(deadline - resident.time.monotonic())
        if not self.live:
            return inspection.unanswered(base, started_at=0)
        return self.live.model_copy()

    def start_on_demand(self, db, status, **kwargs):
        assert db == self.db and not self.job and status.manager == "on_demand"
        self.effects.append("demand")
        self.live = self.running("on_demand", 2000)
        registry.save(db, self.live, configured_url=self.live.url)
        return self.live

    def busy_check(self, port, *, force=False, host, db_path=None, **options):
        assert port == self.port and host == paths.API_HOST
        assert db_path is None or db_path == self.db
        if self.busy and not force:
            return {"error": "busy_agents", "detail": "busy"}
        return None


def reject_external_call(*args, **kwargs):
    pytest.fail("A resident test crossed its isolated service boundary")


def isolated_service(sandbox, monkeypatch):
    """Keep the API inside the fixture whether the test models a manager or individual launchctl calls."""
    monkeypatch.setattr(socket.socket, "connect", reject_external_call)
    shell = sandbox / "application"
    shell.touch()
    root = install.window_installation(shell, explicit=True)
    db = install.database_path(root)
    db.touch()
    monkeypatch.setenv("AITEAM_DB_PATH", str(db))
    paths.api_port_file().write_text("46379")
    system = System(root, db, 46379)
    system.checks = SelfChecks(monkeypatch)
    system.health = HealthAnswers(monkeypatch, lambda: system.live)
    monkeypatch.setattr(inspection, "observe", system.observe)
    monkeypatch.setattr(coordinator, "observe", system.observe)
    monkeypatch.setattr(inspection, "listening", lambda *_args, **_kw: bool(system.live))
    monkeypatch.setattr(startup, "wait_ready", system.ready)
    monkeypatch.setattr(startup, "ensure_locked", system.start_on_demand)
    monkeypatch.setattr(restart, "guard_idle", system.busy_check)
    monkeypatch.setattr(restart, "stop_local_api", reject_external_call)
    monkeypatch.setattr(restart, "pin_process", lambda database, service, *args, **kwargs:
                        system.live if database == db and service == system.live else None)
    monkeypatch.setattr(resident, "process_gone", lambda *_: not system.live)
    return system


@pytest.fixture
def system(package, sandbox, monkeypatch):
    monkeypatch.setattr(resident_manager, "_registration", reject_external_call)
    service = isolated_service(sandbox, monkeypatch)
    for function in ("inspect", "enable", "disable"):
        monkeypatch.setattr(resident_manager, function, getattr(service, function))
    return service


def _cli(*args, ok=True):
    result = CliRunner().invoke(app, ["service", *args, "--json"])
    assert (result.exit_code == 0) == ok, (result.output, result.exception)
    return json.loads(result.stdout)


def test_first_install_prefers_user_service_and_reuses_the_registered_choice(system):
    resident.initialize(system.root)
    assert system.effects == ["enable"]
    saved = registry.load(system.db)
    assert provider.same(saved.provider, system.live.provider) and saved.manager == "resident"
    assert not (system.root / "program-selection.json").exists()
    assert _cli("resident", "status")["running"]
    assert _cli("restart")["manager"] == "resident"
    assert system.effects == ["enable", "disable", "enable"]
    assert _cli("resident", "off")["enabled"] is False
    assert system.effects[-2:] == ["disable", "demand"]
    assert registry.load(system.db).manager == "on_demand"
    resident.initialize(system.root)
    assert system.effects.count("enable") == 2


def test_stopping_preserves_the_preference_across_invocations_and_does_not_restart(system):
    assert _cli("resident", "on")["enabled"]
    assert _cli("stop")["paused"]
    assert not system.job
    status = _cli("resident", "status")
    assert status["enabled"] and status["paused"] and not status["registered"]
    assert _cli("restart", ok=False)["reason"] == "paused"
    assert system.effects == ["enable", "disable"]
    assert _cli("start")["state"] == "running"
    assert system.effects == ["enable", "disable", "enable"]
    assert _cli("start")["pid"] == system.live.pid
    assert len(system.effects) == 3


def test_paused_user_turning_resident_off_does_not_accidentally_start_an_api(system):
    _cli("resident", "on")
    _cli("stop")
    assert _cli("resident", "off")["paused"]
    assert not _cli("resident", "status")["enabled"]
    current = registry.load(system.db)
    assert current.paused and current.manager == "on_demand" and not system.live
    assert system.effects == ["enable", "disable"]


def test_unavailable_manager_does_not_block_on_demand_startup(system):
    system.available = False
    result = resident.initialize(system.root)
    assert not result["available"] and result["reason"] == "manager_unavailable"
    assert not system.effects
    saved = registry.load(system.db)
    assert saved.manager == "on_demand" and saved.provider.kind == "desktop"
    assert _cli("start")["manager"] == "on_demand"
    system.available = True
    status = _cli("resident", "status")
    assert status["available"] and not status["enabled"] and not status["registered"]
    assert system.effects == ["demand"]


def test_busy_or_replaced_process_never_touches_the_manager(system):
    _cli("resident", "on")
    system.busy = True
    assert _cli("restart", ok=False)["reason"] == "busy_agents"
    assert _cli("resident", "off", ok=False)["reason"] == "busy_agents"
    system.busy = False
    assert not runtime.apply("restart", expected_pid=system.live.pid + 1).ok
    assert not runtime.apply("stop", expected_pid=system.live.pid, expected_created_at=101).ok
    assert runtime.apply("stop", dry_run=True).ok
    assert system.effects == ["enable"]


@pytest.mark.parametrize("manager", ["center", "foreground", "external"])
def test_the_installer_does_not_take_over_another_service(system, manager):
    system.live = system.running(manager, 2200)
    result = resident.initialize(system.root)
    assert not result["enabled"] and not system.effects
    assert system.live.manager == manager and not system.job


def test_the_installer_does_not_replace_a_working_source_checkout(system):
    system.live = system.running("on_demand", 2100)
    # Identical build identifiers do not prove that two installations are the same source.
    system.live.provider = provider.current()
    assert not resident.initialize(system.root)["enabled"]
    assert system.effects == []


def test_stopped_foreign_provider_keeps_its_registration_and_stays_off_during_setup(system):
    record = RuntimeStatus(ok=True, state="stopped", manager="on_demand", provider=provider.current(),
                           port=system.port, url=system.url, db_path=str(system.db))
    registry.save(system.db, record, configured_url=system.url)
    before = registry.snapshot(system.db)
    assert not resident.initialize(system.root)["enabled"]
    assert registry.snapshot(system.db) == before and not system.effects
    assert not _cli("resident", "status")["available"]


def _launcher(system, mode):
    from unit.desktop.payload_fixture import native_entry

    path = Path.home() / ".claude.json"
    root = provider.current().code_root if mode != "missing" else str(system.db.parent / "gone")
    env = {"PYTHONPATH": root}
    if mode == "other-db":
        env["AITEAM_DB_PATH"] = str(system.db.parent / "other.db")
    entry = {"command": sys.executable, "args": ["-m", "aiteam.mcp.server"], "env": env}
    if mode == "missing":
        # The test runner's Python could still import an installed package after PYTHONPATH disappeared.
        other = system.db.parent / "standalone" / ("python.exe" if os.name == "nt" else "bin/python3.12")
        native_entry(other, b"isolated Python")
        entry["command"] = str(other)
    if mode == "disabled":
        entry["disabled"] = True
    path.write_text(json.dumps({"mcpServers": {"ai-team-os": entry}}))
    return path


def test_unregistered_enabled_source_waits_for_the_user_to_choose_the_package(system):
    from aiteam.desktop import maintenance

    config = _launcher(system, "enabled")
    previous = config.read_bytes()
    result = resident.initialize(system.root)
    assert not result["enabled"] and not result["registered"] and not system.effects
    assert result["reason"] == "unregistered_source"
    assert "打开一次 Claude Code" in result["message"] and "desktop switch --to package" in result["message"]
    assert not (system.root / "login-service.json").exists() and registry.load(system.db) is None

    # Only an explicit switch can establish the package as the provider and apply its first login default.
    assert maintenance.run("switch", provider="package")["ok"]
    saved = registry.load(system.db)
    assert system.effects == ["enable"] and saved.manager == "resident"
    assert provider.same(saved.provider, system.live.provider)
    assert config.read_bytes() == previous


def test_intervening_registration_aborts_an_outdated_switch_and_allows_retry(system, monkeypatch):
    from aiteam.desktop import adapters, maintenance, program_state

    _launcher(system, "enabled")
    original = provider.current()
    prepare = adapters.prepare

    def register_elsewhere(root, record):
        prepare(root, record)
        registry.save(system.db, RuntimeStatus(ok=True, state="stopped", provider=original),
                      configured_url=system.url)

    with monkeypatch.context() as patch:
        patch.setattr(adapters, "prepare", register_elsewhere)
        with pytest.raises(runtime.RuntimeConflict) as stopped:
            maintenance.run("switch", provider="package")
    assert stopped.value.reason == "source_mismatch"
    assert registry.load(system.db).provider == original and not system.effects
    assert not program_state.pending(system.root) and not adapters.pending(system.root)
    assert not (system.root / program_state.PREVIOUS).exists()
    assert maintenance.run("switch", provider="package")["ok"]
    assert system.effects == ["enable"]


def test_reopening_a_host_during_a_switch_cannot_outrun_the_login_manager(system, monkeypatch):
    from aiteam.desktop import maintenance
    from aiteam.desktop import program_state as journal

    _launcher(system, "enabled")
    write = journal.write

    def interrupt_after_registration(root, name, value):
        write(root, name, value)
        if name == journal.OPERATION and value and value.step == "publish":
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(journal, "write", interrupt_after_registration)
        with pytest.raises(KeyboardInterrupt):
            maintenance.run("switch", provider="package")
    # A competing client can see the new provider before the host changes finish.
    # It must still see the temporary pause. A repair resumes the manager only once.
    assert registry.load(system.db).paused and not system.effects
    assert maintenance.run("repair")["ok"]
    assert registry.load(system.db).manager == "resident" and system.effects == ["enable"]


@pytest.mark.parametrize("mode", ["missing", "disabled", "other-db"])
def test_inactive_or_unrelated_launcher_does_not_block_an_installed_desktop(system, mode):
    config = _launcher(system, mode)
    original = config.read_bytes()
    result = resident.initialize(system.root)
    assert result["running"], result
    saved = registry.load(system.db)
    assert saved.manager == "resident" and provider.same(saved.provider, system.live.provider)
    assert system.effects == ["enable"] and config.read_bytes() == original


def _old_entry(system):
    src = system.db.parent / "legacy/src"
    (src / "aiteam/api").mkdir(parents=True)
    (src / "aiteam/api/app.py").touch()
    (src / "aiteam/__init__.py").write_text('__version__ = "1.18.2"\n')
    (src / "aiteam/mcp").mkdir()
    (src / "aiteam/mcp/server.py").touch()
    (Path.home() / ".claude.json").write_text(json.dumps({"mcpServers": {"ai-team-os": {
        "command": sys.executable, "args": ["-m", "aiteam.mcp.server"], "env": {"PYTHONPATH": str(src)}
    }}}))


def test_source_client_must_not_start_the_registered_desktop_while_a_legacy_entry_exists(system):
    resident.initialize(system.root, login=False)
    assert provider.select(system.db).kind == "desktop" and provider.current().kind == "source"
    _old_entry(system)
    with pytest.raises(runtime.RuntimeConflict) as blocked:
        provider.select(system.db)
    assert blocked.value.reason == "legacy_launcher"
    assert registry.load(system.db).provider.kind == "desktop" and not system.effects


def test_an_old_entry_allows_disabling_resident_without_starting_another_api(system):
    assert resident.initialize(system.root)["running"]
    _old_entry(system)
    assert not _cli("resident", "off")["enabled"]
    assert system.effects == ["enable", "disable"] and not system.live
    assert registry.load(system.db).manager == "on_demand"


@pytest.mark.parametrize("legacy", [True, False])
def test_only_a_removed_source_without_old_launchers_permits_desktop_takeover(system, legacy):
    former = RuntimeProvider(kind="source", python=sys.executable, code_root=str(system.db.parent / "removed/src"))
    registry.save(system.db, RuntimeStatus(ok=True, state="stopped", provider=former), configured_url=system.url)
    if legacy:
        _old_entry(system)
    result = resident.initialize(system.root)
    saved = registry.load(system.db)
    if legacy:
        assert "更新" in result["message"] and not system.effects
        assert saved.provider == former
    else:
        assert "移除" in result["message"] and result["enabled"]
        assert system.effects == ["enable"] and provider.same(saved.provider, system.live.provider)


def test_registration_and_running_build_are_independent(system):
    system.publish = False
    result = _cli("resident", "on", ok=False)
    assert result["reason"] == "api_not_answering"
    assert not _cli("resident", "status")["running"]
    assert system.job
    assert registry.load(system.db).manager == "resident"


def test_manager_rejection_does_not_publish_a_resident_owner_or_lose_the_old_address(system):
    def refuse():
        raise PackageError("manager_command_failed", "failed")

    system.on_start = refuse
    assert _cli("resident", "on", ok=False)["reason"] == "manager_command_failed"
    current = registry.load(system.db)
    assert current is None or (current.manager == "on_demand" and current.url == system.url)
    assert not _cli("resident", "status")["enabled"]


def test_rejected_transition_restores_a_previously_running_on_demand_api(system, monkeypatch):
    from aiteam.storage import local_service

    def stop(db, status, *, deadline, allow_signal):
        assert (db, status.pid, status.created_at) == (system.db, system.live.pid, 100.0)
        system.live = None
        return {"success": True}

    def refuse():
        raise PackageError("manager_command_failed", "failed")

    monkeypatch.setattr(restart, "stop_local_api", stop)
    assert _cli("start")["manager"] == "on_demand"
    # A genuine ready service has the old process identity in its receipt, even after it exits.
    system.live.pid = os.getpid()
    with local_service.hold_service_lock(system.db):
        registry.publish_ready(system.db, system.live)
    assert registry.load(system.db).pid == os.getpid()
    system.on_start = refuse
    assert _cli("resident", "on", ok=False)["reason"] == "manager_command_failed"
    assert system.effects == ["demand", "enable", "demand"]
    assert system.live.manager == "on_demand" and system.live.url == system.url
    assert not _cli("resident", "status")["enabled"]


def test_failed_resume_keeps_a_way_to_retry_the_same_login_job(system):
    def refuse():
        raise PackageError("manager_command_failed", "failed")

    resident.initialize(system.root)
    assert _cli("stop")["paused"]
    system.on_start = refuse
    assert _cli("start", ok=False)["reason"] == "manager_command_failed"
    assert registry.load(system.db).manager == "resident"
    system.on_start = None
    assert _cli("start")["manager"] == "resident"
    assert system.effects == ["enable", "disable", "enable", "enable"]


def test_damaged_runtime_state_has_a_readable_settings_diagnostic(system, monkeypatch):
    from aiteam.desktop import settings

    def fail(_database):
        raise runtime.RuntimeConflict("ownership_unknown", "invalid record")

    monkeypatch.setattr(registry, "load", fail)
    assert settings.snapshot(str(system.db))["message"] == "invalid record"
    assert system.effects == []


def test_program_lock_preserves_diagnostics_for_the_database_it_protects(system):
    from aiteam.desktop import adapters

    with pytest.raises(runtime.RuntimeConflict, match="damaged"):
        with adapters.program_lock(system.root):
            raise runtime.RuntimeConflict("ownership_unknown", "damaged")


@pytest.mark.parametrize(("case", "cause"), [
    ("different_build", "different_build"), ("runtime", "different_build"),
    ("busy", "busy_agents"), ("other_pid", "ownership_unverified"),
    ("manager", "manager_unavailable"), ("accepted", ""),
])
def test_only_handoff_for_the_same_idle_api_can_request_a_login_change(system, monkeypatch, case, cause):
    from aiteam.desktop import resident_handoff

    system.live = system.running("on_demand", os.getpid() + int(case == "other_pid"))
    registry.save(system.db, system.live, configured_url=system.url)
    build = system.live.build_id
    if case == "runtime":
        system.live.build_id = "different"
    if case == "different_build":
        build = "different"
    system.busy = case == "busy"
    system.available = case != "manager"
    submitted = []
    monkeypatch.setattr(resident_handoff.restart_worker, "start_control_process",
                        lambda *args: submitted.append(args))
    if cause:
        with pytest.raises(PackageError) as rejected:
            resident_handoff.request(system.root, True, running_build=build)
        assert rejected.value.reason == cause
        assert submitted == []
    else:
        acknowledged = resident_handoff.request(system.root, True, running_build=build)
        assert acknowledged["accepted"] and not acknowledged.get("running")
        assert submitted == [(system.db, "resident", ["on", str(os.getpid()), "100.0"])]
    assert system.effects == []


def test_service_can_only_serve_the_installed_database_with_the_selected_preferences(system, monkeypatch):
    from aiteam.desktop import host

    assert _cli("resident", "on")["running"]
    served = []

    def serve(root):
        served.append((root, os.environ[paths.DATA_DIR_ENV], os.environ["AITEAM_DB_PATH"]))

    version = layout.selected_version(system.root)
    monkeypatch.setattr(layout, "running_version", lambda: version)
    monkeypatch.setattr(resident, "serve", serve)
    # Track both overrides so monkeypatch restores the environment after host.main binds it.
    monkeypatch.setenv(paths.DATA_DIR_ENV, str(system.db.parent.parent))
    monkeypatch.setenv("AITEAM_DB_PATH", str(system.db.parent / "other.db"))
    assert host.main(["resident"]) == 0
    assert served == [(system.root, str(system.db.parent), str(system.db))]


def test_login_job_rechecks_its_manager_under_the_startup_lock_before_binding(system, monkeypatch):
    from aiteam.runtime import foreground

    assert resident.initialize(system.root)["running"]
    expected = registry.load(system.db)
    system.live = None

    def switched_to_demand(*_args):
        changed = expected.model_copy(update={"manager": "on_demand"})
        registry.save(system.db, changed, configured_url=system.url)
        return changed

    monkeypatch.setattr(os, "environ", os.environ.copy())
    monkeypatch.setattr(os, "dup2", lambda *_: None)
    monkeypatch.setattr(provider, "current", lambda: expected.provider)
    monkeypatch.setattr(coordinator, "observe", switched_to_demand)
    monkeypatch.setattr(foreground, "bind_listener", lambda *_: pytest.fail("stale login job opened a listener"))
    with pytest.raises(runtime.RuntimeConflict) as conflict:
        resident.serve(system.root)
    assert conflict.value.reason == "managed"
    assert registry.load(system.db).manager == "on_demand"


def _capture_dashboard_commands(monkeypatch):
    from aiteam.desktop import host

    commands = []

    def child(command, **kwargs):
        assert kwargs["timeout"] == 900
        commands.append(command)
        response = {"ok": True, "url": paths.api_url_for(45382) + "/tasks", "message": ""}
        return host.subprocess.CompletedProcess(command, 0, json.dumps(response), "")

    monkeypatch.setattr(host.subprocess, "run", child)
    return commands


def test_automatic_window_setup_requests_login_only_on_first_open(package, sandbox, monkeypatch):
    from aiteam.desktop import host

    shell = sandbox / "application"
    shell.touch()
    commands = _capture_dashboard_commands(monkeypatch)
    open_window = ["desktop-window", "--executable", str(shell), "--install", "--resident"]
    assert host.main(open_window) == 0
    assert commands[-1][1:] == ["dashboard", "--first-login"]
    assert host.main(open_window) == 0
    assert commands[-1][1:] == ["dashboard"]
    assert host.main(["desktop-window", "--executable", str(shell), "--resume"]) == 0
    assert commands[-1][1:] == ["dashboard", "--resume"]


@pytest.mark.parametrize("login", [True, False], ids=["keep-alive", "on-demand"])
def test_window_honours_the_first_choice_after_interruption_before_the_child_runs(
    package, sandbox, monkeypatch, capsys, login,
):
    from aiteam.desktop import host

    shell = sandbox / "window"
    shell.touch()
    args = ["desktop-window", "--executable", str(shell), "--install"]
    if login:
        args.append("--resident")
    with monkeypatch.context() as first:
        first.setattr(host.subprocess, "run", lambda *a, **kw: (_ for _ in ()).throw(KeyboardInterrupt()))
        with pytest.raises(KeyboardInterrupt):
            host.main(args)
    root = layout.user_root()
    assert root.is_dir() and not (root / "login-service.json").exists()

    # Reopening an existing installation starts the child without a new first-login flag.
    monkeypatch.setenv("AITEAM_DESKTOP_ROOT", str(root))
    monkeypatch.setenv("AITEAM_DESKTOP_VERSION_DIR", str(layout.selected_version(root)))
    for key, value in install.bound_environment(root).items():
        monkeypatch.setenv(key, value)
    service = System(root, install.database_path(root), 46379)
    for name in ("enable", "inspect"):
        monkeypatch.setattr(resident_manager, name, getattr(service, name))
    monkeypatch.setattr(inspection, "observe", service.observe)
    monkeypatch.setattr(startup, "wait_ready", service.ready)
    monkeypatch.setattr(runtime, "ensure", lambda **kw: service.live or service.running("on_demand", 4100))
    for _ in range(2):
        assert host.main(["dashboard"]) == 0
        assert json.loads(capsys.readouterr().out)["ok"]
    saved = json.loads((root / "login-service.json").read_text())
    assert saved["enabled"] is login and service.effects == (["enable"] if login else [])


def test_first_setup_enables_login_by_default_without_reapplying(package, sandbox, monkeypatch):
    from aiteam.desktop import maintenance

    shell = sandbox / "window"
    shell.touch()
    requests = []
    monkeypatch.setattr(resident, "initialize", lambda root, *, login: requests.append((root, login)) or {})
    maintenance.setup(shell, dry_run=True)
    assert not requests
    maintenance.setup(shell)
    maintenance.setup(shell)
    assert requests == [(layout.user_root(), True)]


def test_opening_the_window_keeps_a_cli_opt_out(package, sandbox, monkeypatch):
    from aiteam.desktop import host, login_state

    shell = sandbox / "window"
    shell.touch()
    monkeypatch.setattr(resident_manager, "_registration", lambda *_: pytest.fail("declined"))
    setup = CliRunner().invoke(app, ["desktop", "setup", "--application", str(shell), "--no-resident"])
    assert setup.exit_code == 0, setup.output

    # The normal window always sends the default flags, even for a prior on-demand installation.
    commands = _capture_dashboard_commands(monkeypatch)
    assert host.main(["desktop-window", "--executable", str(shell), "--install", "--resident"]) == 0
    assert commands[-1][1:] == ["dashboard"]
    root = layout.user_root()
    assert install.login_on_install(root) is False
    assert login_state.preference(root).enabled is False
    saved = registry.load(install.database_path(root))
    assert saved and saved.manager == "on_demand" and saved.provider.kind == "desktop"
    assert not (root / "program-selection.json").exists()
    assert not (root / "resident-registration.json").exists()


def test_explicit_upgrade_suspends_the_manager_then_restarts_the_program_under_the_same_manager(system, monkeypatch):
    from aiteam.desktop import maintenance

    now = int(resident.time.monotonic())

    def register():
        nonlocal now
        now += 10

    clock = SimpleNamespace(monotonic=lambda: now)
    monkeypatch.setattr(resident, "time", clock)
    monkeypatch.setattr(coordinator, "time", clock)
    system.on_start = register
    resident.initialize(system.root)
    medium = system.root.parent / "new-release"
    build_payload(medium, "upgraded")
    system.busy = True
    with pytest.raises(PackageError, match="运行"):
        maintenance.run("update", payload=medium)
    assert system.effects == ["enable"] and layout.selected_version(system.root).name == "1.0-mac"
    system.busy = False
    result = maintenance.run("update", finish=True)
    assert result["build_id"] == "upgraded"
    assert system.effects == ["enable", "disable", "enable"]
    assert system.live.build_id == "upgraded" and system.live.manager == "resident"
    assert system.live.url == system.url
    assert system.ready_budgets == [300, 300]
    system.on_start = None
    assert _cli("stop")["paused"]
    assert maintenance.run("rollback")["build_id"] == "1.0-mac"
    assert not system.live and not system.job
    assert _cli("start")["build_id"] == "1.0-mac"
    assert system.ready_budgets[-1] == 30


async def test_settings_request_only_acknowledges_the_one_time_handoff(system, monkeypatch):
    from unit.desktop.test_adapter_entries import server

    from aiteam.desktop import resident_handoff

    submitted = []
    monkeypatch.setattr(resident_handoff.restart_worker, "start_control_process",
                        lambda *args: submitted.append(args))

    async with server(monkeypatch, system.db) as client:
        health = (await client.get("/api/health")).raise_for_status().json()
        assert Path(health["db_path"]) == system.db and health["build_id"]
        system.url = str(client.base_url).rstrip("/")
        system.port = client.base_url.port
        system.live = system.running("on_demand", health["pid"])
        system.live.build_id = health["build_id"]
        registry.save(system.db, system.live, configured_url=system.url)
        info = (await client.get("/api/settings/desktop")).raise_for_status().json()["data"]
        assert not info["resident"]["enabled"]
        endpoint = "/api/settings/desktop/resident"
        for invalid in ({"enabled": 1}, {"enabled": "false"}, {"enabled": True, "program": "other"}):
            assert (await client.post(endpoint, json=invalid)).status_code == 422
        replies = [await client.post(endpoint, json={"enabled": enabled}) for enabled in (True, False)]
    assert [reply.status_code for reply in replies] == [200, 200]
    for reply in replies:
        data = reply.json()["data"]
        assert data["accepted"] and not data.get("running")
    assert submitted == [
        (system.db, "resident", [choice, str(health["pid"]), "100.0"]) for choice in ("on", "off")
    ]
    assert not system.effects


async def test_settings_refuse_login_changes_from_another_database(system, monkeypatch):
    from unit.desktop.test_adapter_entries import server

    from aiteam.desktop import resident_handoff

    def unexpected(*args, **kwargs):
        pytest.fail("A different database must not request a login service handoff")

    monkeypatch.setattr(resident_handoff, "request", unexpected)
    database = system.db.parent / "other.db"
    async with server(monkeypatch, database) as client:
        health = (await client.get("/api/health")).raise_for_status().json()
        assert Path(health["db_path"]) == database and database.is_file()
        reply = await client.post("/api/settings/desktop/resident", json={"enabled": False})
    assert reply.status_code == 409 and "当前服务连接的数据库不同" in reply.json()["detail"]
    assert not system.effects
