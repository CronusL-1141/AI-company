"""Real local API processes, open-file probes, and the migration's old-path link."""

from __future__ import annotations

import contextlib
import http.server
import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from urllib.request import Request

import psutil
import pytest
from testlib import use_home

from aiteam import data_dir_migration as mig
from aiteam import paths, runtime
from aiteam.runtime import provider
from aiteam.runtime.transport import open_api
from tests.unit._data_dir_migration_fixtures import (
    DB,
    FakeApi,
    FilePostcheck,
    canonical_of,
    databases_under,
    legacy_of,
    make_legacy,
    snapshot,
    spec_resolver,
    task_count,
)

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX process and open-file probes")


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture()
def service(tmp_path, monkeypatch):
    """Launch through the shared runtime and clean up processes from this test's data root."""
    home = tmp_path / "home"
    legacy, target = legacy_of(home), canonical_of(home)
    legacy.mkdir(parents=True)
    temp = tmp_path / "api-tmp"
    temp.mkdir()
    use_home(monkeypatch, home)
    monkeypatch.setenv("TMPDIR", str(temp))
    monkeypatch.setenv("FASTMCP_CHECK_FOR_UPDATES", "off")
    for key in ("AITEAM_DATA_DIR", "AITEAM_DB_PATH", "AITEAM_API_URL", "CLAUDE_CONFIG_DIR", "CODEX_HOME",
                "AITEAM_RUNTIME_URL", "AITEAM_RUNTIME_MANAGER"):
        monkeypatch.delenv(key, raising=False)

    # Put SQLite at the legacy directory so the real resolver recognizes it.
    # The service builds its own schema before accepting the task creation.
    with contextlib.closing(sqlite3.connect(legacy / DB)) as db, db:
        db.execute("CREATE TABLE migration_probe (value TEXT)")
        db.execute("INSERT INTO migration_probe VALUES ('kept')")
    port = free_port()
    url = paths.api_url_for(port)
    try:
        status = runtime.ensure(url=url, db_path=legacy / DB, timeout=60, auto_upgrade=False)
        assert status.ok and status.port == port and status.pid, status
        assert provider.same(status.provider, provider.current())
        project = _api_json(url, "/api/projects", {"name": "migration", "root_path": str(home)})["data"]
        task = _api_json(url, f"/api/projects/{project['id']}/tasks", {"title": "Retained migration task"})["data"]
        yield SimpleNamespace(home=home, legacy=legacy, target=target, port=port, url=url,
                              original=status, task_id=task["id"])
    finally:
        db_paths = {str(directory.parent.resolve() / directory.name / DB) for directory in (legacy, target)}
        for process in psutil.process_iter(["cmdline"]):
            argv = process.info.get("cmdline") or ()
            if "aiteam.runtime.serve" not in argv or str(port) not in argv:
                continue
            with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied):
                env = process.environ()
                if env.get("HOME") == str(home) and env.get("AITEAM_DB_PATH") in db_paths:
                    process.terminate()
                    try:
                        process.wait(timeout=10)
                    except psutil.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=10)


def _api_json(url: str, path: str, body: dict | None = None) -> dict:
    headers = {"Content-Type": "application/json"} if body is not None else {}
    request = Request(url + path, data=json.dumps(body).encode() if body is not None else None, headers=headers)
    with open_api(request, 3) as response:
        return json.load(response)


def _healthy_database(service, expected_dir: Path, mode: str, old_pid: int) -> int:
    health = _api_json(service.url, mig.HEALTH_COUNT_PATH)
    db = expected_dir / DB
    assert health["db_path"] == str(db.resolve())
    assert health["data_dir_mode"] == mode
    assert health["task_count"] == task_count(db) == 1
    task = _api_json(service.url, f"/api/tasks/{service.task_id}")["data"]
    assert task["title"] == "Retained migration task"
    assert health["pid"] != old_pid
    with contextlib.closing(sqlite3.connect(db)) as connection:
        assert connection.execute("SELECT value FROM migration_probe").fetchone() == ("kept",)
    return health["pid"]


def test_dry_run_identifies_our_api_without_signalling(service):
    result = mig.migrate(legacy_dir=service.legacy, target_dir=service.target)
    gate = result.gates[2]
    assert result.ok and gate.detail["would_stop"] == [service.original.pid], result.gates
    assert runtime.inspect(db_path=service.legacy / DB).pid == service.original.pid
    assert not service.target.exists()


def test_foreign_listener_on_the_port_is_not_signalled(tmp_path, monkeypatch):
    monkeypatch.delenv("AITEAM_API_URL", raising=False)
    monkeypatch.delenv("AITEAM_DATA_DIR", raising=False)
    monkeypatch.delenv("AITEAM_DB_PATH", raising=False)
    use_home(monkeypatch, tmp_path)
    legacy = make_legacy(tmp_path)
    foreign = http.server.ThreadingHTTPServer(("127.0.0.1", 0), http.server.BaseHTTPRequestHandler)
    thread = threading.Thread(target=foreign.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        port = foreign.server_address[1]
        (legacy / mig.PORT_FILE_NAME).write_text(str(port), encoding="utf-8")
        result = mig.migrate(apply=True, legacy_dir=legacy, target_dir=canonical_of(tmp_path))
        assert result.reason == mig.PID_MISMATCH and result.failed_gate.gate == 3, result
        assert result.failed_gate.detail["port"] == port
        assert result.failed_gate.detail["runtime_reason"] in {"port_occupied", "ownership_unknown"}
        with socket.create_connection(("127.0.0.1", port), timeout=1) as connection:
            assert connection.getpeername()[1] == port
    finally:
        foreign.shutdown()
        foreign.server_close()
        thread.join()


# ============================================================
# T8: another process holds the database
# ============================================================

HOLDER = r"""
import sqlite3, sys
db = sys.argv[1]
con = sqlite3.connect(db)
con.execute("SELECT COUNT(*) FROM tasks").fetchone()
print("ready", flush=True)
sys.stdin.readline()
con.close()
con = sqlite3.connect(db)  # like a leftover service: reconnect by the original path
con.execute("INSERT INTO tasks VALUES ('late', 'written by path after the refusal')")
con.commit()
con.close()
print("done", flush=True)
"""


def test_open_database_blocks_the_move_and_the_old_path_keeps_working(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    legacy = make_legacy(home)
    holder = subprocess.Popen([sys.executable, "-c", HOLDER, str(legacy / DB)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "ready"
        volatile = frozenset({DB + "-shm"})  # the WAL index every reader updates
        before = snapshot(legacy, volatile=volatile)
        api = FakeApi(running=False)
        resolve = spec_resolver(home)
        result = mig.migrate(apply=True, legacy_dir=legacy, target_dir=canonical_of(home), resolve=resolve,
                             stop_api=api.stop, start_api=api.start, postcheck=FilePostcheck(resolve))
        assert result.reason == mig.DB_IN_USE and not result.ok
        gate = result.gates[3]
        assert gate.detail["probe"] in ("lsof", "proc")
        assert [entry["pid"] for entry in gate.detail["holders"]] == [holder.pid]
        assert "sqlite3" in gate.detail["holders"][0]["command"]
        assert [g.status for g in result.gates[4:]] == ["skip", "skip", "skip"]
        # nothing moved: no target, no partial, no backup, no link or stub, no lock
        assert snapshot(legacy, volatile=volatile) == before
        assert not legacy.is_symlink() and not os.path.lexists(canonical_of(home))
        assert sorted(p.name for p in legacy.parent.iterdir()) == ["ai-team-os"]
        assert sorted(p.name for p in home.iterdir()) == [".claude"]
        assert api.names() == ["stop"]
        holder.stdin.write("\n")
        holder.stdin.flush()
        assert holder.stdout.readline().strip() == "done"
        assert holder.wait(timeout=30) == 0
    finally:
        if holder.poll() is None:
            holder.kill()
        holder.wait(timeout=10)
        holder.stdin.close()
        holder.stdout.close()
    assert task_count(legacy / DB) == 4
    assert databases_under(home) == [legacy / DB]
    assert spec_resolver(home)().mode == "legacy"


# ============================================================
# The link left at the old path
# ============================================================

# Old code does what the released API does on start: open by the fixed path, make sure the schema exists.
OLD_CODE = r"""
import sqlite3, sys
con = sqlite3.connect(sys.argv[1])
con.execute("CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, title TEXT)")
con.execute("INSERT INTO tasks VALUES ('old', 'written through the old path')")
con.commit()
print(con.execute("SELECT COUNT(*) FROM tasks").fetchone()[0])
con.close()
"""


def test_old_code_opening_the_old_path_reaches_the_new_database(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    legacy = make_legacy(home)
    target = canonical_of(home)
    resolve = spec_resolver(home)
    api = FakeApi(running=False)
    result = mig.migrate(apply=True, legacy_dir=legacy, target_dir=target, resolve=resolve,
                         stop_api=api.stop, start_api=api.start, postcheck=FilePostcheck(resolve))
    assert result.ok, result.gates
    out = subprocess.run([sys.executable, "-c", OLD_CODE, str(legacy / DB)], capture_output=True, text=True,
                         timeout=60, check=True)
    # the row joined the three migrated tasks, in the new database
    assert out.stdout.strip() == "4"
    assert task_count(target / DB) == 4
    # and no second real database appeared at the old location
    assert databases_under(home) == [target / DB]
    assert result.legacy_marker == "symlink" and legacy.is_symlink() and os.path.samefile(legacy, target)
    assert sorted(p.name for p in legacy.parent.iterdir()) == ["ai-team-os"]


# ============================================================
# Gates 3 and 4 together: the API is the holder until it is stopped
# ============================================================


def test_real_service_restarts_on_the_moved_db_and_after_explicit_rollback(service):
    baseline = mig.db_facts(service.legacy / DB)
    result = mig.migrate(apply=True, legacy_dir=service.legacy, target_dir=service.target)
    assert result.ok, result.gates
    assert result.api["stop"]["stopped"] == [service.original.pid]
    assert result.gates[3].detail["probe"] in {"lsof", "proc"}
    assert result.gates[6].detail["task_count"] == baseline["task_count"]
    migrated_pid = _healthy_database(service, service.target, "canonical", service.original.pid)
    assert result.api["start"]["new_pid"] == migrated_pid
    assert service.legacy.is_symlink()

    rolled_back = mig.rollback(legacy_dir=service.legacy, target_dir=service.target)
    assert rolled_back.ok and rolled_back.rolled_back, rolled_back.gates
    assert rolled_back.api["stop"]["stopped"] == [migrated_pid]
    assert rolled_back.api["start"]["new_pid"] == _healthy_database(service, service.legacy, "legacy", migrated_pid)
    assert databases_under(service.home) == [service.legacy / DB]


def test_failed_target_reconciliation_restarts_the_original_service(service):
    def reconcile(port, expected_dir, mode, baseline):
        seen = mig.postcheck_api(port, expected_dir, mode, baseline, polls=1)
        if mode == "canonical":
            assert seen.ok, seen
            return mig.Postcheck(False, {**seen.detail, "error": "target_reconciliation_failed"})
        return seen

    result = mig.migrate(apply=True, legacy_dir=service.legacy, target_dir=service.target, postcheck=reconcile)
    assert result.reason == mig.POSTCHECK_FAILED and result.rolled_back, result
    assert result.api["rollback"]["restart"]["success"]
    assert result.api["rollback"]["restart"]["new_pid"] == _healthy_database(
        service, service.legacy, "legacy", result.api["start"]["new_pid"],
    )
    assert databases_under(service.home) == [service.legacy / DB]


def test_a_holder_after_stop_keeps_the_original_database_and_service(service):
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(service.legacy / DB)], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "ready"
        result = mig.migrate(apply=True, legacy_dir=service.legacy, target_dir=service.target)
        assert result.reason == mig.DB_IN_USE and result.api["restart"]["success"], result
        assert result.api["restart"]["new_pid"] == _healthy_database(
            service, service.legacy, "legacy", service.original.pid,
        )
        assert databases_under(service.home) == [service.legacy / DB]
    finally:
        holder.kill()
        holder.communicate(timeout=10)


def test_holder_probe_sees_nothing_on_a_closed_database(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    legacy = make_legacy(home)
    probe = mig.find_db_holders(mig.db_paths(legacy))
    assert probe.ok and probe.holders == [] and probe.method in ("lsof", "proc")
