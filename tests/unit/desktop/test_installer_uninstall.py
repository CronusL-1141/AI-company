"""The platform uninstaller may remove its medium only after user program teardown."""

import json
import sqlite3
from contextlib import closing

import pytest
from typer.testing import CliRunner

from aiteam import paths, runtime
from aiteam.cli.app import app
from aiteam.desktop import install, layout, removal_processes
from aiteam.types import RuntimeStatus


def uninstall(*args, success):
    result = CliRunner().invoke(app, ["desktop", "uninstall", "--installer", "--json", *args])
    assert result.exit_code == (0 if success else 1), (result.output, result.exception)
    reply = json.loads(result.stdout)
    assert reply["ok"] is success
    return reply


def test_unopened_medias_user_program_is_absent_and_remains_so(package):
    root = layout.user_root()
    assert not root.exists()
    assert uninstall(success=True)["action"] == "uninstall"
    assert not root.exists()


def test_installer_never_treats_a_source_checkout_or_live_user_program_as_a_medium(sandbox, monkeypatch):
    assert uninstall(success=False)["reason"] == "missing_medium"
    monkeypatch.setattr(layout, "running_version", lambda: layout.user_root().resolve() / "versions" / "test")
    assert uninstall(success=False)["reason"] == "missing_medium"


@pytest.fixture
def installed(package, sandbox, monkeypatch):
    shell = sandbox / "shell"
    shell.touch()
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
