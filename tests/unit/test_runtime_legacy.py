"""Legacy discovery needs both a listening API and a handle to the selected database."""

from __future__ import annotations

import os
import subprocess
import sys
from unittest.mock import Mock

import pytest

from aiteam.data_dir_migration import HolderProbe
from aiteam.runtime import identity, legacy
from aiteam.runtime.registry import RuntimeConflict


@pytest.mark.skipif(os.name != "posix", reason="the real legacy probe needs POSIX lsof or procfs")
@pytest.mark.parametrize("wrapper", [False, True], ids=["plain-sqlite", "unknown-service-wrapper"])
def test_a_database_filename_alone_is_not_an_api_command(tmp_path, wrapper):
    db = tmp_path / ".aiteam" / "aiteam.db"
    db.parent.mkdir()
    command = (
        "import sqlite3, sys\n"
        "db = sqlite3.connect(sys.argv[1])\n"
        "db.execute('create table marker (id int)')\n"
        "db.commit()\n"
        "print('ready', flush=True)\n"
        "sys.stdin.readline()\n"
    )
    args = [sys.executable, "-c", command, str(db)]
    if wrapper:
        args.append("site-wrapper-for-aiteam")
    with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as holder:
        try:
            assert holder.stdout.readline().strip() == "ready"
            if wrapper:
                with pytest.raises(RuntimeConflict, match="无法核实"):
                    legacy.listening_port(db, 3)
            else:
                assert legacy.listening_port(db, 3) is None
            assert holder.poll() is None
        finally:
            holder.communicate("\n", timeout=10)


@pytest.mark.skipif(os.name != "posix", reason="the real legacy probe needs POSIX lsof or procfs")
def test_legacy_service_discovers_actual_database_under_separate_tmpdir(tmp_path, monkeypatch):
    db = tmp_path / "actual.db"
    other = tmp_path / "other.db"
    for path in (db, other):
        path.touch()
    monkeypatch.setattr(identity, "_PID_FILE", str(tmp_path / "never-read.pid"))
    (tmp_path / "never-read.pid").write_text(str(os.getpid()))
    child_tmp = tmp_path / "child-tmp"
    child_tmp.mkdir()
    (tmp_path / "uvicorn.py").write_text(
        "import pathlib, socket, sys, time\n"
        "with pathlib.Path(sys.argv[-1]).open('rb') as db, socket.socket() as listener:\n"
        "    listener.bind(('127.0.0.1', 0))\n"
        "    listener.listen()\n"
        "    print(listener.getsockname()[1], flush=True)\n"
        "    time.sleep(30)\n"
    )
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "aiteam.api.app:create_app", str(db)],
        cwd=tmp_path, env={**os.environ, "PYTHONPATH": str(tmp_path), "TMPDIR": str(child_tmp)},
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        import select

        readable, _, _ = select.select([process.stdout], [], [], 5)
        assert readable, "test listener did not start"
        port = int(process.stdout.readline().strip())
        assert legacy.listening_port(db, 2) == port
        assert legacy.pid_on_port(db, port, 2) == process.pid
        assert legacy.database_holder(process.pid, db, 2)
        assert legacy.listening_port(other, 2) is None
        assert legacy.pid_on_port(other, port, 2) is None
        assert not legacy.database_holder(process.pid, other, 2)
        assert (tmp_path / "never-read.pid").read_text() == str(os.getpid())
    finally:
        process.kill()
        process.communicate(timeout=5)


@pytest.mark.skipif(os.name != "posix", reason="the POSIX holder probe reports failures via HolderProbe")
def test_unknown_database_holders_block_discovery(tmp_path, monkeypatch):
    db = tmp_path / "actual.db"
    db.touch()
    monkeypatch.setattr(
        "aiteam.data_dir_migration.find_db_holders",
        lambda paths, *, timeout: HolderProbe(False, "lsof", error="permission denied"),
    )
    with pytest.raises(RuntimeConflict, match="无法核实") as raised:
        legacy.listening_port(db, 2)
    assert raised.value.reason == "ownership_unknown"


def test_pid_on_port_rejects_listener_that_changes_during_database_check(tmp_path, monkeypatch):
    db = tmp_path / "actual.db"
    db.touch()
    # The two kernel snapshots have distinct owners while the database probe runs.
    listeners = iter([{123}, {456}])
    monkeypatch.setattr(identity, "listener_pids", lambda port, *, timeout: next(listeners))
    monkeypatch.setattr(identity, "api_process_identity", lambda _pid: 20.0)
    monkeypatch.setattr(legacy, "_holders", lambda _db, _deadline: {123})
    assert legacy.pid_on_port(db, 43123, 2) is None


def test_database_handle_cannot_authorize_a_reused_pid(tmp_path, monkeypatch):
    db = tmp_path / "actual.db"
    db.touch()
    monkeypatch.setattr(identity, "api_process_identity", Mock(side_effect=[20.0, 30.0]))
    monkeypatch.setattr(legacy, "_holders", lambda _db, _deadline: {123})
    assert not legacy.database_holder(123, db, 2)
