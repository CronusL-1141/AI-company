"""CLI behavior when its selected database or API cannot be used."""

from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest
from testlib import use_home
from typer.testing import CliRunner

from aiteam.cli.app import app
from aiteam.paths import MIGRATION_LOCK
from aiteam.runtime import inspection


@pytest.fixture
def database(monkeypatch, tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    db = tmp_path / "explicit" / "new.db"
    db.parent.mkdir()
    monkeypatch.setenv("AITEAM_DATA_DIR", str(data))
    monkeypatch.setenv("AITEAM_DB_PATH", str(db))
    return db


def test_online_command_refuses_remote_override_before_probing(monkeypatch, database):
    monkeypatch.setenv("AITEAM_API_URL", "http://192.0.2.1:34567")

    def unexpected_probe(*_args, **_kwargs):
        pytest.fail("a CLI command with an explicit remote address must not probe an API")

    monkeypatch.setattr(inspection, "probe", unexpected_probe)
    result = CliRunner().invoke(app, ["team", "list"])
    assert result.exit_code == 1
    assert "本机回环地址" in result.output
    assert not database.exists()


def test_retained_writer_refuses_migration_before_opening_database(database):
    (database.parent / MIGRATION_LOCK).write_text("{}", encoding="utf-8")
    result = CliRunner().invoke(app, ["team", "create", "--name", "must-not-land"])
    assert result.exit_code == 1
    assert "正在迁移" in result.output
    assert not database.exists()


def test_retained_writer_accepts_explicit_database_without_data_directory(monkeypatch, database, tmp_path):
    home = tmp_path / "home-without-installation"
    home.mkdir()
    use_home(monkeypatch, home)
    monkeypatch.delenv("AITEAM_DATA_DIR")
    result = CliRunner().invoke(app, ["team", "create", "--name", "explicit-only"])
    assert result.exit_code == 0, result.output
    assert database.is_file()
    with closing(sqlite3.connect(database)) as reopened:
        assert reopened.execute("SELECT name FROM teams").fetchall() == [("explicit-only",)]
    assert not list(home.iterdir())
