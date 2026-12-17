"""User-level maintenance against disposable programs with real receipts and database checks."""

import json
import sqlite3
from contextlib import closing

import pytest
from typer.testing import CliRunner
from unit.desktop.payload_fixture import HealthAnswers, SelfChecks, build_payload

from aiteam import paths, runtime
from aiteam.cli.app import app
from aiteam.desktop import layout, selection, versions
from aiteam.desktop.layout import PackageError
from aiteam.runtime import provider, registry
from aiteam.runtime.readiness import failure
from aiteam.storage import local_service
from aiteam.types import RuntimeStatus


class TestProgram:
    __test__ = False

    def __init__(self, folder, monkeypatch):
        self.root = layout.user_root()
        self.data = folder / "old data"
        self.db = self.data / "board.db"
        self.data.mkdir()
        self.application = folder / "app"
        self.application.touch()
        self.seed = folder / "installer"
        self.first = build_payload(self.root, "old")
        self.next = build_payload(self.seed, "new")
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT)")
            db.execute("INSERT INTO tasks VALUES ('existing', 'keep')")
            db.commit()
        (self.root / "installation.json").write_text(json.dumps({
            "schema": 1, "initialized": True, "database": str(self.db), "data_dir": str(self.data),
            "executable": str(self.application), "payload": str(self.seed),
        }))
        self.url = paths.api_url_for(46372)
        monkeypatch.setenv(paths.DATA_DIR_ENV, str(self.data))
        monkeypatch.setenv("AITEAM_DB_PATH", str(self.db))
        self.status = RuntimeStatus(ok=True, state="running", pid=10001, url=self.url,
                                    db_path=str(self.db), port=46372, build_id="old", created_at=101.0,
                                    provider=selection.package(self.first))
        registry.save(self.db, self.status, configured_url=self.url)
        self.effects = []
        self.busy = False
        self.checks = SelfChecks(monkeypatch)
        self.health = HealthAnswers(monkeypatch, lambda: self.status)
        self.cannot_start = set()
        self.launcher_confirms = True
        monkeypatch.setattr(runtime, "inspect", self.inspect)
        monkeypatch.setattr(runtime, "apply", self.apply)

    def inspect(self, *, db_path, **kwargs):
        assert db_path == self.db
        if self.status.state != "running":
            self.status.provider = registry.load(db_path).provider
        return self.status.model_copy()

    def apply(self, action, *, db_path, url, dry_run=False, **kwargs):
        assert db_path == self.db and url == self.url
        assert kwargs.get("timeout") == (300 if action == "start" else None)
        if action == "stop" and self.busy:
            return self.status.model_copy(update={"ok": False, "reason": "busy", "message": "active"})
        if dry_run:
            return self.status.model_copy()
        build = layout.selected_version(self.root).name
        self.effects.append((action, build))
        if action == "start" and build in self.cannot_start:
            return failure("child_exited", "本机服务启动失败（退出码 1），请检查 api-stderr.log。",
                           self.status, state="unavailable")
        if action == "stop":
            self.status = self.status.model_copy(update={"state": "paused", "paused": True, "pid": None})
        else:
            assert action == "start"
            self.status = self.status.model_copy(update={"state": "running", "paused": False,
                                                         "build_id": build, "pid": 10002,
                                                         "provider": registry.load(self.db).provider})
            self.publish()
            if self.launcher_confirms:
                registry.save(self.db, self.status)
        return self.status.model_copy()

    def publish(self):
        """What registry.publish_ready writes in the serving process. A pause stays until it is lifted."""
        local_service.update_service_record(self.db, lambda entry: {
            **entry, "url": self.url, "port": self.status.port, "pid": self.status.pid,
            "created_at": self.status.created_at, "state": "paused" if entry.get("paused") else "running",
        })

    def task(self):
        with closing(sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute("SELECT title FROM tasks WHERE id='existing'").fetchone()


@pytest.fixture
def program(sandbox, monkeypatch):
    return TestProgram(sandbox, monkeypatch)


def _cli(*args, ok=True):
    result = CliRunner().invoke(app, ["desktop", *args, "--json"])
    assert (result.exit_code == 0) == ok, (result.output, result.exception)
    return json.loads(result.stdout)


def test_setup_update_rollback_switch_repair_and_uninstall_are_in_the_desktop_help():
    help_text = CliRunner().invoke(app, ["desktop", "--help"], color=False)
    assert help_text.exit_code == 0
    for name in ("setup", "switch", "repair", "update", "rollback", "uninstall"):
        assert name in help_text.output


def test_upgrade_stages_without_interruption_when_busy_and_resumes_at_the_original_address(program):
    preview = _cli("update", "--payload", str(program.seed), "--dry-run")
    assert preview["build_id"] == "new"
    assert not (program.root / "versions/new").exists() and not program.effects
    program.busy = True
    pending = _cli("update", "--payload", str(program.seed), ok=False)
    assert pending["reason"] == "busy"
    assert not program.effects and (program.root / "versions/new").is_dir()
    assert layout.selected_version(program.root).name == "old"
    program.busy = False
    changed = _cli("update", "--finish")
    assert changed["build_id"] == "new"
    assert layout.selected_version(program.root, previous=True).name == "old"
    assert program.effects == [("stop", "old"), ("start", "new")]
    assert selection.owns(program.root, registry.load(program.db).provider)
    assert program.task() == ("keep",)
    assert _cli("rollback")["build_id"] == "old"
    assert program.effects[-2:] == [("stop", "new"), ("start", "old")]
    assert selection.owns(program.root, registry.load(program.db).provider)
    assert not (program.root / "program-selection.json").exists()
    assert program.task() == ("keep",)


@pytest.mark.parametrize("action", ["update", "rollback", "uninstall"])
def test_program_maintenance_preserves_a_foreign_service_with_the_same_build_id(program, action):
    # A different source can advertise the same release label as this app.
    program.status.provider = provider.current()
    registry.save(program.db, program.status, configured_url=program.url)
    before = registry.snapshot(program.db)
    if action == "rollback":
        assert _cli("update")["build_id"] == "new"
    result = _cli(action)
    assert result["ok"] and result["provider"] == "source"
    assert registry.snapshot(program.db) == before and not program.effects
    assert program.task() == ("keep",)


def test_rolling_back_desktop_files_keeps_a_later_change_of_service_provider(program):
    assert _cli("update")["build_id"] == "new"
    program.effects.clear()
    program.status.provider = provider.current()
    registry.save(program.db, program.status, configured_url=program.url)
    before = registry.snapshot(program.db)
    assert _cli("rollback")["build_id"] == "old"
    assert not program.effects and registry.snapshot(program.db) == before


def test_source_rollback_restores_each_profiles_own_choice(program, sandbox, monkeypatch):
    from pathlib import Path

    from aiteam.desktop import adapters, program_state
    from aiteam.types import AdapterResult, DesktopLogin

    def accepted(target, *_args):
        return AdapterResult(host=target.host, root=target.root, ok=True)

    monkeypatch.setattr(adapters, "execute", accepted)
    program_state.write(program.root, program_state.LOGIN,
                        DesktopLogin(database=program.db, url=program.url, enabled=False))
    folder = sandbox / "host"
    folder.mkdir()
    original = provider.current()
    program.status.provider = original
    registry.save(program.db, program.status, configured_url=program.url)
    first = adapters.select("cc", folder)
    other = adapters.select("codex", folder).model_copy(update={
        "source_root": Path(original.code_root).parent, "source_python": Path(original.python),
    })
    adapters.change([first, other], "connect")
    assert _cli("switch", "--to", "package")["provider"] == "package"
    assert all(not entry.source_root for entry in adapters.registered(program.root))
    assert _cli("rollback")["provider"] == "source"
    assert {entry.host: entry.source_root for entry in adapters.registered(program.root)} == {
        "cc": None, "codex": other.source_root,
    }
    assert provider.same(registry.load(program.db).provider, original)


def test_rollback_accepts_columns_the_newer_release_added(program):
    _cli("update", "--payload", str(program.seed))
    with closing(sqlite3.connect(program.db)) as db:
        db.execute("ALTER TABLE tasks ADD COLUMN detail TEXT")
        db.execute("UPDATE tasks SET title='after update', detail='kept'")
        db.commit()
    assert _cli("rollback")["build_id"] == "old"
    assert program.effects[-2:] == [("stop", "new"), ("start", "old")]
    with closing(sqlite3.connect(program.db)) as db:
        assert db.execute("SELECT title, detail FROM tasks").fetchall() == [("after update", "kept")]


@pytest.mark.parametrize(("change", "reason"), [
    ("""CREATE TABLE aiteam_schema (id INTEGER PRIMARY KEY, generation INTEGER, written_by TEXT);
        INSERT INTO aiteam_schema VALUES (1, 2, '2.0.0');""", "self_check_failed"),
    ("PRAGMA user_version = 20260728;", "database_changed"),
], ids=["structure-generation", "clock"])
def test_rollback_refuses_a_database_the_older_release_would_misread(program, change, reason):
    program.checks.known = {"old": 1, "new": 2}
    _cli("update", "--payload", str(program.seed))
    with closing(sqlite3.connect(program.db)) as db:
        db.executescript(change)
    refused = _cli("rollback", ok=False)
    assert refused["reason"] == reason
    assert program.effects == [("stop", "old"), ("start", "new")], "the newer service kept running"
    assert layout.selected_version(program.root).name == "new" and program.status.state == "running"
    assert program.task() == ("keep",)


def test_pause_and_data_survive_offline_upgrade_and_rollback(program):
    program.status = program.status.model_copy(update={"state": "paused", "paused": True, "pid": None})
    registry.save(program.db, program.status)
    assert _cli("update")["build_id"] == "new"
    assert selection.owns(program.root, registry.load(program.db).provider)
    assert registry.load(program.db).paused
    assert _cli("rollback")["build_id"] == "old"
    assert not program.effects
    assert program.task() == ("keep",)


def test_repair_finishes_a_switch_after_a_crash_even_when_current_already_changed(program, monkeypatch):
    from aiteam.desktop import maintenance

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(versions, "refresh_launchers", interrupt)
        with pytest.raises(KeyboardInterrupt):
            maintenance.run("update", payload=program.seed)
    assert layout.selected_version(program.root).name == "new"
    assert program.effects == [("stop", "old")]
    assert _cli("repair")["build_id"] == "new"
    assert program.effects == [("stop", "old"), ("start", "new")]
    assert _cli("repair")["build_id"] == "new"
    assert program.effects == [("stop", "old"), ("start", "new")]
    assert program.task() == ("keep",)


def test_switch_to_missing_source_leaves_the_existing_installation_untouched(program, sandbox):
    response = _cli("switch", "--to", "source", "--root", str(sandbox / "gone"), ok=False)
    assert response["reason"] == "source_unavailable"
    assert not program.effects and not (program.root / "PREVIOUS").exists()
    assert program.task() == ("keep",)


def test_another_database_and_center_management_cannot_be_taken_over(program, monkeypatch, sandbox):
    monkeypatch.setenv("AITEAM_DB_PATH", str(sandbox / "unrelated.db"))
    assert _cli("update", ok=False)["reason"] == "db_mismatch"
    monkeypatch.setenv("AITEAM_DB_PATH", str(program.db))
    program.status = program.status.model_copy(update={"manager": "center"})
    assert _cli("update", ok=False)["reason"] == "managed"
    assert layout.selected_version(program.root).name == "old"
    assert not program.effects


def test_update_never_auto_installs_a_different_payload_with_the_same_build_id(program):
    version = program.seed / "versions/old"
    program.next.rename(version)
    manifest = layout.read_object(version / "build.json")
    (version / "build.json").write_text(json.dumps({**manifest, "build_id": "old"}))
    (program.seed / "CURRENT").write_text("old")
    from aiteam.desktop import maintenance

    with pytest.raises(PackageError):
        maintenance.run("update", payload=program.seed)
    assert not program.effects


def test_uninstall_keeps_the_database_and_reinstall_never_adopts_unknown_files(package, sandbox, monkeypatch):
    from aiteam.desktop import install, removal_processes

    application = sandbox / "application"
    application.touch()
    root = install.window_installation(application, explicit=True)
    data = install.database_path(root)
    with closing(sqlite3.connect(data)) as db:
        db.execute("CREATE TABLE original (value TEXT)")
        db.execute("INSERT INTO original VALUES ('unchanged')")
        db.commit()
    install.note_initialized(root)
    user = root / "user.md"
    user.write_text("keep")
    status = RuntimeStatus(ok=True, state="stopped", db_path=str(data), url=paths.api_url_for(46375), port=46375)
    monkeypatch.setattr(runtime, "inspect", lambda **kwargs: status.model_copy())
    monkeypatch.setattr(runtime, "apply", lambda *_args, **_kwargs: pytest.fail("no API should start or stop"))
    monkeypatch.setattr(removal_processes, "program_in_use", lambda *_: True)
    before = data.read_bytes()
    assert _cli("uninstall")["pending"]
    assert (root / "CURRENT").is_file()
    with pytest.raises(PackageError, match="安装"):
        install.window_installation(application)
    monkeypatch.setattr(removal_processes, "program_in_use", lambda *_: False)
    done = _cli("uninstall")
    assert done["removed"] and not done["pending"]
    assert not (root / "CURRENT").exists()
    assert all(not layout.executable(root, entry).exists() for entry in layout.ENTRIES)
    assert data.read_bytes() == before and user.read_text() == "keep"
    assert _cli("setup", "--application", str(application))["build_id"] == package.name
    assert install.database_path(root) == data
    assert layout.selected_version(root).name == package.name
    assert all(layout.executable(root, entry).is_file() for entry in layout.ENTRIES)
    assert data.read_bytes() == before and user.read_text() == "keep"


def test_disappearing_desktop_shell_does_not_disable_the_uninstall_command(program, monkeypatch):
    from aiteam.desktop import removal_processes

    program.application.unlink()
    monkeypatch.setattr(removal_processes, "program_in_use", lambda *_: False)
    result = _cli("uninstall")
    assert result["ok"] and result["kept"]  # A B2 program has no per-file registration.
    assert program.effects == [("stop", "old")]
    assert program.task() == ("keep",)


@pytest.mark.parametrize("action", ["update", "repair", "uninstall"])
def test_maintenance_reports_each_missing_host_without_losing_its_receipt_or_database(
    program, sandbox, monkeypatch, action,
):
    from aiteam.desktop import adapters, removal_processes

    missing = [adapters.select(host, sandbox / f"offline {host}") for host in ("cc", "codex")]
    index = program.root / "connections.json"
    index.write_text(json.dumps([t.model_dump(mode="json") for t in missing]))
    saved = index.read_bytes()
    database = program.db.read_bytes()
    monkeypatch.setattr(removal_processes, "program_in_use", lambda *_: False)

    for flags in (["--dry-run"], []):
        result = _cli(action, *flags)
        assert result["ok"] and not result["profiles"]
        assert [item["root"] for item in result["skipped"]] == [str(item.root) for item in missing]
        for target in missing:
            assert str(target.root) in result["message"] and not target.root.exists()
        assert index.read_bytes() == saved and program.db.read_bytes() == database
        assert not adapters.pending(program.root) and program.task() == ("keep",)
        if flags:
            assert not program.effects
    if action == "update":
        assert layout.selected_version(program.root).name == "new"
    if action == "uninstall":
        assert program.effects == [("stop", "old")]
