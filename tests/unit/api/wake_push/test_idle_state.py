"""Only an attributable idle writer can use a closed state database."""

import sqlite3
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import psutil
import pytest

from aiteam.api import codex_turn, codex_windows

from .test_long_turn_receipts import _NOW, _lifecycle, _native_record, _write_record


@pytest.fixture
def idle_record(profile_home, monkeypatch):
    writer, record = _native_record(profile_home, monkeypatch, state_open=False)
    _write_record(record, writer.thread_id, _lifecycle("task_started", _NOW), _lifecycle("task_complete", _NOW))
    return writer, profile_home / "state_5.sqlite"


@pytest.mark.parametrize("route", ["default", "environment", "config", "linked-directory"])
def test_idle_read_uses_only_the_writers_routing_and_is_read_only(idle_record, monkeypatch, tmp_path, route):
    writer, state = idle_record
    home = state.parent
    # The API process may have different (and entirely unusable) settings.
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "api"))
    monkeypatch.setenv("CODEX_SQLITE_HOME", str(tmp_path / "api-sqlite"))
    if route != "default":
        directory = home / "sqlite"
        state = state.rename(directory / state.name)
        if route == "config":
            (home / "config.toml").write_text('sqlite_home = "sqlite"\n')
            writer = replace(writer, sqlite_home=tmp_path.resolve())
        else:
            writer = replace(writer, sqlite_home=directory if route == "linked-directory" else directory.resolve())
    original = state.read_bytes()
    connect = Mock(wraps=sqlite3.connect)
    monkeypatch.setattr(sqlite3, "connect", connect)
    observed = codex_turn.observe(writer)
    assert observed is not None and observed.state == "idle"
    connect.assert_called_once()
    assert connect.call_args.args[0].startswith(state.resolve().as_uri() + "?mode=ro")
    assert connect.call_args.kwargs["uri"] is True
    assert state.read_bytes() == original


def test_closed_wal_read_creates_no_sidecars(idle_record):
    writer, state = idle_record
    with closing(sqlite3.connect(state)) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    assert not list(state.parent.glob("state_5.sqlite-*"))
    assert codex_turn.observe(writer).state == "idle"
    assert not list(state.parent.glob("state_5.sqlite-*"))


def test_idle_reader_honors_committed_wal_rows_from_another_writer(idle_record):
    writer, state = idle_record
    with closing(sqlite3.connect(state)) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        db.execute("UPDATE threads SET archived = 1")
        db.commit()
        assert state.with_name(state.name + "-wal").stat().st_size > 0
        assert codex_turn.observe(writer) is None
        db.execute("UPDATE threads SET archived = 0")
        db.commit()
        assert codex_turn.observe(writer).state == "idle"


@pytest.mark.parametrize("kind", ["standalone", "daemon"])
def test_open_database_uses_the_configured_directory_before_the_environment(idle_record, kind, tmp_path):
    writer, state = idle_record
    (state.parent / "config.toml").write_text('sqlite_home = "sqlite"')
    physical = state.rename(state.parent / "sqlite" / state.name).resolve()
    process = codex_windows.verified_process(writer.pid).process
    process.open_files = lambda: [SimpleNamespace(path=str(physical))]
    writer = replace(writer, kind=kind, sqlite_home=tmp_path.resolve())
    assert codex_turn.observe(writer).state == "idle"


@pytest.mark.parametrize("case", [
    "daemon", "unknown-route", "no-home", "ambiguous", "access-denied", "missing",
    "file-link", "invalid-config", "unresolved-config", "other-open-db", "changed-generation",
])
def test_uncertain_state_does_not_authorize_an_idle_observation(idle_record, monkeypatch, case):
    writer, state = idle_record
    home = state.parent
    process = codex_windows.verified_process(writer.pid).process
    if case == "daemon":
        writer = replace(writer, kind="daemon")
    elif case == "unknown-route":
        writer = replace(writer, routing_known=False)
    elif case == "no-home":
        writer = replace(writer, codex_home=None)
    elif case == "ambiguous":
        writer = replace(writer, window_unambiguous=False)
    elif case == "access-denied":
        process.open_files = Mock(side_effect=psutil.AccessDenied(writer.pid))
    elif case == "missing":
        state.unlink()
    elif case == "file-link":
        state.symlink_to(state.rename(home / "other.sqlite"))
    elif case == "invalid-config":
        (home / "config.toml").write_text("sqlite_home = [")
    elif case == "unresolved-config":
        (home / "config.toml").write_text('sqlite_home = "~/.codex"')
    elif case == "other-open-db":
        writer = replace(writer, sqlite_home=home)
        other = home / "sqlite" / state.name
        other.write_bytes(state.read_bytes())
        process.open_files = lambda: [SimpleNamespace(path=str(other.resolve()))]
    elif case == "changed-generation":
        writer = replace(writer, process_start_token=writer.process_start_token + 1)

    connect = Mock(side_effect=AssertionError("an unverified database must never be opened"))
    monkeypatch.setattr(sqlite3, "connect", connect)
    assert codex_turn.observe(writer) is None
    if case == "missing":
        assert not state.exists()


def test_a_still_open_queue_contradicting_the_current_config_rules_out_idle_fallback(idle_record):
    writer, state = idle_record
    physical = state.parent / "sqlite" / state.name
    physical.write_bytes(state.read_bytes())
    (state.parent / "config.toml").write_text('sqlite_home = "sqlite"')
    queue = state.parent / "queue_1.sqlite"
    queue.touch()
    process = codex_windows.verified_process(writer.pid).process
    process.open_files = lambda: [SimpleNamespace(path=str(queue))]
    assert codex_turn.observe(writer) is None


@pytest.mark.parametrize("case", ["replace-file", "reconfigure", "open-other-db"])
def test_idle_read_rechecks_the_same_database_before_using_the_result(idle_record, monkeypatch, case):
    writer, state = idle_record
    other = state.parent / "sqlite" / state.name
    other.write_bytes(state.read_bytes())
    process = codex_windows.verified_process(writer.pid).process
    select = codex_turn._root_path

    def switch_after_select(db, thread_id):
        result = select(db, thread_id)
        if case == "replace-file":
            other.replace(state)
        elif case == "reconfigure":
            (state.parent / "config.toml").write_text('sqlite_home = "sqlite"')
        else:
            process.open_files = lambda: [SimpleNamespace(path=str(other.resolve()))]
        return result

    query = Mock(side_effect=switch_after_select)
    monkeypatch.setattr(codex_turn, "_root_path", query)
    assert codex_turn.observe(writer) is None
    query.assert_called_once()
