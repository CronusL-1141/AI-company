"""Choose which existing database to keep using during desktop installation."""

import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from aiteam import paths
from aiteam.cli.app import app
from aiteam.desktop import install, layout, resident


@pytest.fixture
def two_databases(package):
    databases = []
    for i, candidate in enumerate(paths.resolve_data_dir().evidence[:2]):
        database = Path(candidate.path)
        database.mkdir(parents=True)
        database /= paths.DB_NAME
        with closing(sqlite3.connect(database)) as db:
            db.execute("CREATE TABLE tasks (name TEXT)")
            db.execute("INSERT INTO tasks VALUES (?)", (candidate.role,))
            db.commit()
        modified = 1_700_000_000 + i
        os.utime(database, (modified, modified))
        databases.append(database)
    return databases


def _setup(shell, *args):
    return CliRunner().invoke(app, ["desktop", "setup", "--application", str(shell), *args])


def _snapshot(root):
    return {
        path.relative_to(root): (
            path.stat().st_mtime_ns,
            path.read_bytes() if path.is_file() else None,
        )
        for path in root.rglob("*")
    }


@pytest.mark.parametrize("selected", [0, 1], ids=["canonical", "legacy"])
def test_cli_previews_and_binds_either_existing_database(two_databases, sandbox, monkeypatch, selected):
    # Given two existing libraries, the user can review them and install with either one.
    shell = sandbox / "窗口 程序"
    shell.touch()
    monkeypatch.setattr(resident.resident_manager, "enable", lambda *_: pytest.fail("must not change login service"))
    before = _snapshot(sandbox)
    metadata = [{"data_dir": str(db.parent), "database": str(db), "size_bytes": db.stat().st_size}
                for db in two_databases]

    preview = _setup(shell, "--dry-run", "--json")
    assert preview.exit_code == 0, preview.output
    result = json.loads(preview.output)
    assert result["dry_run"] and result["reason"] == "data_conflict"
    assert len(result["candidates"]) == 2
    for idx, (candidate, expected) in enumerate(zip(result["candidates"], metadata, strict=True)):
        assert {key: candidate[key] for key in expected} == expected
        assert datetime.fromisoformat(candidate["modified_at"]).timestamp() == 1_700_000_000 + idx

    display = _setup(shell, "--dry-run")
    assert display.exit_code == 0 and "--data-dir" in display.output
    for candidate in result["candidates"]:
        line = f"{candidate['data_dir']}  {candidate['size_bytes']} 字节  {candidate['modified_at']}"
        assert line in display.output

    refused = _setup(shell, "--json")
    assert refused.exit_code == 1
    assert json.loads(refused.output)["candidates"] == result["candidates"]
    assert _snapshot(sandbox) == before

    chosen = two_databases[selected]
    completed = _setup(shell, "--data-dir", str(chosen.parent), "--no-resident", "--json")
    assert completed.exit_code == 0, completed.output
    assert install.database_path(layout.user_root()) == chosen
    assert install.bound_environment(layout.user_root()) == {
        "AITEAM_DATA_DIR": str(chosen.parent), "AITEAM_DB_PATH": str(chosen),
    }
    for db, task in zip(two_databases, ("canonical", "legacy"), strict=True):
        assert db.read_bytes() == before[db.relative_to(sandbox)][1]
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as connection:
            assert connection.execute("SELECT name FROM tasks").fetchone() == (task,)


def test_first_window_lists_existing_data_and_opens_with_the_chosen_database(
    two_databases, sandbox, monkeypatch, capsys,
):
    # Given both libraries, automatic setup waits for a selection and keeps it on subsequent opens.
    from aiteam.desktop import host

    shell = sandbox / "first-window"
    shell.touch()
    chosen = two_databases[1]
    before = _snapshot(sandbox)
    opened = []

    def child(command, *, env, **_options):
        opened.append((command, env["AITEAM_DATA_DIR"], env["AITEAM_DB_PATH"]))
        response = {"ok": True, "url": paths.api_url_for(45382) + "/tasks", "message": ""}
        return host.subprocess.CompletedProcess(command, 0, json.dumps(response), "")

    monkeypatch.setattr(host.subprocess, "run", child)
    args = ["desktop-window", "--executable", str(shell), "--install", "--resident"]
    assert host.main(args) == 1
    reply = json.loads(capsys.readouterr().out)
    assert reply["reason"] == "data_conflict"
    assert [candidate["database"] for candidate in reply["candidates"]] == list(map(str, two_databases))
    assert not opened and _snapshot(sandbox) == before

    assert host.main([*args, "--data-dir", str(chosen.parent)]) == 0
    assert json.loads(capsys.readouterr().out)["url"].endswith("/tasks")
    assert host.main(args) == 0
    dashboard = [str(layout.executable(layout.user_root(), "aiteam-host")), "dashboard"]
    assert opened == [
        ([*dashboard, "--first-login"], str(chosen.parent), str(chosen)),
        (dashboard, str(chosen.parent), str(chosen)),
    ]
    assert all(db.read_bytes() == before[db.relative_to(sandbox)][1] for db in two_databases)


@pytest.mark.parametrize("request_kind", ["another-db", "missing-directory", "disappeared-candidate"])
def test_cli_refuses_unknown_or_unavailable_choices(two_databases, sandbox, request_kind):
    shell = sandbox / "application"
    shell.touch()
    chosen = sandbox / "different data"
    if request_kind == "another-db":
        chosen.mkdir()
        (chosen / paths.DB_NAME).write_bytes(two_databases[0].read_bytes())
    elif request_kind == "disappeared-candidate":
        chosen = two_databases[0].parent
        two_databases[0].rename(sandbox / "unmounted.db")
    before = _snapshot(sandbox)
    for args in (("--dry-run",), ("--no-resident",)):
        result = _setup(shell, "--data-dir", str(chosen), "--json", *args)
        assert result.exit_code == 1 and json.loads(result.output)["reason"] == "invalid_data_choice"
        assert _snapshot(sandbox) == before


@pytest.mark.parametrize("retired", [False, True], ids=["installed", "retired"])
def test_a_recorded_database_is_required_even_if_another_database_is_available(
    two_databases, sandbox, capsys, retired,
):
    from aiteam.desktop import host, program_state
    from aiteam.types import DesktopSelection

    shell = sandbox / "application"
    shell.touch()
    original, other = two_databases
    result = _setup(shell, "--data-dir", str(original.parent), "--no-resident")
    assert result.exit_code == 0, result.output
    refusal = _setup(shell, "--data-dir", str(other.parent), "--no-resident", "--json")
    assert refusal.exit_code == 1
    assert json.loads(refusal.output)["reason"] == "db_mismatch"

    if retired:
        root = layout.user_root()
        build = layout.selected_version(root).name
        program_state.write(root, program_state.RETIRED, DesktopSelection(build_id=build))
    original.rename(sandbox / "unmounted.db")
    before = _snapshot(sandbox)
    assert host.main(["desktop-window", "--executable", str(shell)]) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "missing_data_dir"
    for args in (("--dry-run",), ("--data-dir", str(other.parent), "--no-resident")):
        result = _setup(shell, "--json", *args)
        assert result.exit_code == 1 and json.loads(result.output)["reason"] == "missing_data_dir"
        assert _snapshot(sandbox) == before
        assert install.database_path(layout.user_root()) == original


def test_cli_refuses_to_bind_a_candidate_inconsistent_with_the_environment(two_databases, sandbox, monkeypatch):
    shell = sandbox / "application"
    shell.touch()
    monkeypatch.setenv("AITEAM_DB_PATH", str(two_databases[0]))
    refusal = _setup(shell, "--data-dir", str(two_databases[1].parent), "--json")
    assert refusal.exit_code == 1 and json.loads(refusal.output)["reason"] == "db_mismatch"
    assert not layout.user_root().exists()


def test_fresh_preflight_does_not_shadow_a_migration_marker(package, sandbox, monkeypatch, capsys):
    from aiteam.desktop import host

    shell = sandbox / "application"
    shell.touch()
    canonical, legacy = paths.resolve_data_dir().evidence[:2]
    Path(canonical.path).mkdir(parents=True)
    Path(legacy.path).mkdir(parents=True)
    (Path(legacy.path) / paths.MOVED_MARKER).write_text("data disk offline")
    monkeypatch.setattr(host.subprocess, "run", lambda *_a, **_kw: pytest.fail("must not launch a new database"))
    before = _snapshot(sandbox)
    assert host.main(["desktop-window", "--executable", str(shell)]) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "missing_data_dir"
    for args in (("--dry-run",), ("--no-resident",)):
        result = _setup(shell, "--json", *args)
        assert result.exit_code == 1 and json.loads(result.output)["reason"] == "missing_data_dir"
        assert _snapshot(sandbox) == before


def test_install_rechecks_the_chosen_database_before_publishing(two_databases, sandbox, monkeypatch):
    shell = sandbox / "application"
    shell.touch()
    chosen, other = two_databases
    copytree = install.shutil.copytree

    def disk_unmounted(*args, **kwargs):
        if chosen.is_file():
            chosen.rename(sandbox / "unmounted.db")
        return copytree(*args, **kwargs)

    monkeypatch.setattr(install.shutil, "copytree", disk_unmounted)
    before = other.read_bytes()
    result = _setup(shell, "--data-dir", str(chosen.parent), "--no-resident", "--json")
    assert not layout.user_root().exists(), "a missing selected database must not leave an installation"
    assert not chosen.exists()
    assert result.exit_code == 1 and json.loads(result.output)["reason"] == "invalid_data_choice"
    assert other.read_bytes() == before
