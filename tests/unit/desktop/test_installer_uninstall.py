"""The platform uninstaller may remove its medium only after user program teardown."""

import json
import os
import shutil
import sqlite3
import stat
import tempfile
from contextlib import closing
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from aiteam import atomic_write, paths, runtime
from aiteam.cli.app import app
from aiteam.desktop import install, layout, removal, removal_processes
from aiteam.desktop.layout import PackageError
from aiteam.types import RuntimeStatus


def uninstall(*args, success):
    result = CliRunner().invoke(app, ["desktop", "uninstall", "--installer", "--json", *args])
    assert result.exit_code == (0 if success else 1), (result.output, result.exception)
    reply = json.loads(result.stdout)
    assert reply["ok"] is success
    return reply


@pytest.fixture
def shell(sandbox):
    application = sandbox / "shell"
    application.touch()
    return application


def test_unopened_medias_user_program_is_absent_and_remains_so(package):
    root = layout.user_root()
    assert not root.exists()
    assert uninstall(success=True)["action"] == "uninstall"
    assert not root.exists()


def test_installer_never_treats_a_source_checkout_or_live_user_program_as_a_medium(sandbox, monkeypatch):
    assert uninstall(success=False)["reason"] == "missing_medium"
    monkeypatch.setattr(layout, "running_version", lambda: layout.user_root().resolve() / "versions" / "test")
    assert uninstall(success=False)["reason"] == "missing_medium"


class _WindowsStat:
    def __init__(self, info, *, has_birthtime=True, **overrides):
        self._info = info
        if has_birthtime:
            self.st_birthtime_ns = getattr(info, "st_birthtime_ns", info.st_ctime_ns)
        vars(self).update(overrides)

    def __getattr__(self, name):
        if name == "st_birthtime_ns":
            raise AttributeError(name)
        return getattr(self._info, name)


def _patch_file_operations(monkeypatch, **overrides):
    monkeypatch.setattr(removal, "os", SimpleNamespace(**(vars(os) | overrides)))


def test_windows_stages_first_install_in_a_short_sibling(package, shell, monkeypatch):
    original = removal.capture
    observed = []

    def capture(stage, *args, **kwargs):
        observed.append(stage)
        return original(stage, *args, **kwargs)

    monkeypatch.setattr(install, "os", SimpleNamespace(**(vars(os) | {"name": "nt"})))
    monkeypatch.setattr(removal, "capture", capture)
    root = install.window_installation(shell, explicit=True)
    stage, = observed
    assert stage.parent == root.parent and len(stage.name) <= 8
    assert not stage.exists() and layout.selected_version(root).name == package.name


def test_new_install_writes_current_with_lf_on_windows(package, shell, monkeypatch):
    # Given the platform's CRLF translation for text-mode writes.
    if os.name != "nt":
        def windows_text_file(*args, **kwargs):
            kwargs.setdefault("newline", "\r\n")
            return tempfile.NamedTemporaryFile(*args, **kwargs)

        monkeypatch.setattr(atomic_write, "tempfile", SimpleNamespace(NamedTemporaryFile=windows_text_file))

    # When the user installs from the medium, the marker has canonical bytes.
    root = install.window_installation(shell, explicit=True)
    assert (root / "CURRENT").read_bytes() == package.name.encode("ascii") + b"\n"


@pytest.mark.parametrize("has_birthtime", [True, False], ids=["birthtime", "legacy-ctime"])
def test_installer_records_executable_with_windows_path_and_handle_metadata(package, shell, monkeypatch, has_birthtime):
    # Given a valid release whose executable has different Windows path and handle metadata.
    if os.name != "nt" or not has_birthtime:
        launcher = layout.executable(package.parents[1], "aiteam-host")
        launcher.chmod(0o777)
        entry = launcher.stat()
        lstat = os.lstat

        def windows_lstat(path, **kwargs):
            info = lstat(path, **kwargs)
            creation = getattr(info, "st_birthtime_ns", info.st_ctime_ns)
            return _WindowsStat(info, has_birthtime=has_birthtime, st_ctime_ns=creation)

        def windows_fstat(fd):
            info = os.fstat(fd)
            mode = info.st_mode
            ctime = getattr(info, "st_birthtime_ns", info.st_ctime_ns)
            if os.path.samestat(info, entry):
                mode = stat.S_IFREG | 0o666
                if has_birthtime:
                    ctime += 25_889_600
            return _WindowsStat(info, has_birthtime=has_birthtime, st_mode=mode, st_ctime_ns=ctime)

        monkeypatch.setattr(os, "lstat", windows_lstat)
        _patch_file_operations(monkeypatch, name="nt", fstat=windows_fstat)

    # When the user installs the release from its medium.
    root = install.window_installation(shell, explicit=True)

    # Then the installed build is selected and all fixed launchers are recorded.
    assert layout.selected_version(root).name == package.name
    receipt = json.loads((root / "program-ownership.json").read_bytes())
    assert set(receipt["builds"][package.name]["entries"]) == {
        layout.executable(root, name).name for name in layout.ENTRIES
    }


def test_installer_rejects_replaced_launcher_without_publishing(package, sandbox, shell, monkeypatch):
    launcher = layout.executable(package.parents[1], "aiteam-host")
    replacement = sandbox / launcher.name
    shutil.copy2(launcher, replacement)

    def open_after_replacement(path, *args, **kwargs):
        if path == launcher:
            replacement.replace(launcher)
        return os.open(path, *args, **kwargs)

    _patch_file_operations(monkeypatch, open=open_after_replacement)

    with pytest.raises(PackageError) as error:
        install.window_installation(shell, explicit=True)

    assert error.value.reason == "ownership_failed"
    assert not layout.user_root().exists()


def test_installer_rejects_change_seen_on_open_launcher_without_publishing(package, shell, monkeypatch):
    launcher = layout.executable(package.parents[1], "aiteam-host").stat()
    initial_read = True

    def fstat_with_change(fd):
        nonlocal initial_read
        info = os.fstat(fd)
        if os.path.samestat(info, launcher):
            if not initial_read:
                return _WindowsStat(info, st_ctime_ns=info.st_ctime_ns + 1_000_000)
            initial_read = False
        return info

    _patch_file_operations(monkeypatch, fstat=fstat_with_change)

    with pytest.raises(PackageError) as error:
        install.window_installation(shell, explicit=True)

    assert error.value.reason == "ownership_failed"
    assert not layout.user_root().exists()


@pytest.fixture
def installed(package, shell, monkeypatch):
    root = install.window_installation(shell, explicit=True)
    database = install.database_path(root)
    with closing(sqlite3.connect(database)) as db:
        db.execute("CREATE TABLE existing(value TEXT)")
        db.execute("INSERT INTO existing VALUES ('retained')")
        db.commit()
    install.note_initialized(root)
    status = RuntimeStatus(ok=True, state="stopped", db_path=str(database), url=paths.api_url_for(46378), port=46378)
    monkeypatch.setattr(runtime, "inspect", lambda **kwargs: status.model_copy())
    monkeypatch.setattr(runtime, "apply", lambda *_args, **_kw: pytest.fail("unexpected service change"))
    monkeypatch.setattr(removal_processes, "program_in_use", lambda *_: False)
    return root, database, status


def test_installer_keeps_the_medium_until_the_program_can_be_removed(installed, monkeypatch):
    root, database, _ = installed
    user_file = root / "my-document"
    user_file.write_text("mine")
    before = database.read_bytes()
    assert uninstall("--dry-run", success=True)["dry_run"]
    assert layout.selected_version(root).is_dir()
    monkeypatch.setattr(removal_processes, "program_in_use", lambda *_: True)
    refused = uninstall(success=False)
    assert refused["reason"] == "removal_pending" and refused["pending"]
    assert layout.selected_version(root).is_dir()
    monkeypatch.setattr(removal_processes, "program_in_use", lambda *_: False)
    assert uninstall(success=True)["removed"] > 0
    assert not (root / "CURRENT").exists()
    assert user_file.read_text() == "mine" and database.read_bytes() == before
    assert uninstall(success=True)["removed"] == 0


def test_installer_removes_a_legacy_windows_current(installed, package, monkeypatch):
    # Given the exact CRLF marker written by an older Windows first install.
    root, database, _ = installed
    marker = root / "CURRENT"
    marker.write_bytes(package.name.encode("ascii") + b"\r\n")
    original_database = database.read_bytes()
    if os.name != "nt":
        _patch_file_operations(monkeypatch, name="nt")

    # When the user uninstalls from the installation medium, cleanup can finish.
    result = uninstall(success=True)
    assert result["removed"] > 0 and not result["kept"]
    assert not marker.exists()
    assert database.read_bytes() == original_database


def test_unverified_files_cannot_authorize_removing_the_medium(installed):
    root, _, _ = installed
    (root / "program-ownership.json").write_text("corrupt")
    assert uninstall(success=False)["reason"] == "removal_incomplete"
    assert layout.selected_version(root).exists()


def test_installer_keeps_an_unverified_service_and_all_files(installed):
    root, _, service = installed
    service.ok = False
    service.reason = "busy_agents"
    service.message = "busy"
    assert uninstall(success=False)["reason"] == "busy"
    assert layout.selected_version(root).exists()
