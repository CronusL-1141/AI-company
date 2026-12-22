"""CLI operations check the selected application's database before using its schema."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
from typer.testing import CliRunner

from aiteam import data_dir_migration, paths
from aiteam.cli.app import app
from aiteam.storage.connection import close_db
from aiteam.storage.local_service import hold_service_lock
from aiteam.storage.repository import StorageRepository
from aiteam.storage.schema_generation import READABLE_GENERATION
from aiteam.sync import cli as sync_cli
from aiteam.sync import node as sync_node
from unit._data_dir_migration_fixtures import (
    FakeApi,
    Resolution,
    canonical_of,
    legacy_of,
    make_db,
    snapshot,
    spec_resolver,
)

FUTURE_VERSION = "future-test-install"
FUTURE_GENERATION = READABLE_GENERATION + 1


def _write_future_generation(conn: sqlite3.Connection) -> None:
    with conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS aiteam_schema (id INTEGER PRIMARY KEY, "
            "generation INTEGER NOT NULL, written_by TEXT NOT NULL)"
        )
        conn.execute("REPLACE INTO aiteam_schema VALUES (1, ?, ?)", (FUTURE_GENERATION, FUTURE_VERSION))


def _set_future_generation(database: Path) -> None:
    with closing(sqlite3.connect(database)) as conn:
        _write_future_generation(conn)


@pytest.fixture
def future_db(tmp_path: Path) -> Path:
    database = tmp_path / "future.db"
    make_db(database)
    _set_future_generation(database)
    return database


@pytest.fixture
def registered_hardlink(tmp_path, monkeypatch):
    original = tmp_path / "data" / "aiteam.db"
    original.parent.mkdir()
    make_db(original)
    alias = tmp_path / "alias" / "aiteam.db"
    alias.parent.mkdir()
    monkeypatch.setenv("AITEAM_DATA_DIR", str(original.parent))
    with closing(sqlite3.connect(original)) as conn, hold_service_lock(original):
        conn.execute("PRAGMA wal_autocheckpoint = 0")
        os.link(original, alias)
        yield original, alias, conn


@pytest.fixture
def offline_port():
    # Reserve a port without listening so nothing can accept a receipt during the test.
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        yield reservation.getsockname()[1]


def _assert_schema_message(stderr: str, database: Path) -> None:
    assert str(database) in stderr
    assert FUTURE_VERSION in stderr
    assert f"结构第 {FUTURE_GENERATION} 代" in stderr
    assert "Traceback" not in stderr


@pytest.mark.parametrize(("command", "arguments"), [
    pytest.param(("attribution", "repair"), (), id="attribution-preview"),
    pytest.param(("attribution", "repair"), ("--apply",), id="attribution-apply"),
    pytest.param(("attribution", "repair"), ("--undo", "missing-journal.json", "--apply"), id="attribution-undo"),
    pytest.param(("usage", "backfill"), (), id="usage-preview"),
    pytest.param(("usage", "backfill"), ("--apply",), id="usage-apply"),
])
def test_repair_and_backfill_refuse_a_future_database(tmp_path, future_db, monkeypatch, command, arguments):
    monkeypatch.setenv("AITEAM_DB_PATH", str(future_db))
    before = snapshot(tmp_path)

    result = CliRunner().invoke(app, [*command, *arguments])

    assert result.exit_code == 1, result.output
    _assert_schema_message(result.stderr, future_db)
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("operation", [
    pytest.param(["enable", "--role", "center", "--name", "center", "--apply"], id="enable-center"),
    pytest.param(["leave", "--apply"], id="leave"),
    pytest.param(["repin", "--apply"], id="repin"),
    pytest.param(["status"], id="status"),
    pytest.param(["orphans", "--revert", "--apply"], id="orphans"),
    pytest.param(["resend-session", "--apply"], id="resend-session"),
])
def test_sync_operator_refuses_a_future_database(tmp_path, future_db, operation, capsys):
    before = snapshot(tmp_path)

    assert sync_cli.main([*operation, "--db", str(future_db)]) == 2

    _assert_schema_message(capsys.readouterr().err, future_db)
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("operation", ["check-baseline", "compare"])
def test_sync_pair_checks_both_databases_before_using_either(tmp_path, future_db, operation, capsys):
    first = tmp_path / "first.db"
    make_db(first)
    before = snapshot(tmp_path)

    assert sync_cli.main([operation, str(first), str(future_db)]) == 2

    _assert_schema_message(capsys.readouterr().err, future_db)
    assert snapshot(tmp_path) == before


def test_sync_worker_refuses_a_future_database_at_module_entry(tmp_path, future_db, offline_port):
    before = snapshot(tmp_path)
    result = subprocess.run(
        [sys.executable, "-m", "aiteam.sync.worker", "--db", str(future_db),
         "--node-id", "unused", "--center-url", f"http://127.0.0.1:{offline_port}"],
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "TMPDIR": str(tmp_path)},
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15, check=False,
    )

    assert result.returncode == 2, result.stderr
    _assert_schema_message(result.stderr, future_db)
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("action", ["--dry-run", "--apply", "--rollback"])
def test_data_directory_mover_refuses_a_future_database_at_gate_one(tmp_path, action, capsys):
    legacy = legacy_of(tmp_path)
    canonical = canonical_of(tmp_path)
    data_dir = canonical if action == "--rollback" else legacy
    data_dir.mkdir(parents=True)
    database = data_dir / "aiteam.db"
    make_db(database)
    _set_future_generation(database)
    if action == "--rollback":
        legacy.mkdir(parents=True)
        (legacy / data_dir_migration.MOVED_TO_NAME).write_text(str(canonical), encoding="utf-8")
    api = FakeApi(running=False)
    before = snapshot(tmp_path)

    assert data_dir_migration.main(
        [action, "--json"], legacy_dir=legacy, target_dir=canonical,
        resolve=spec_resolver(tmp_path), stop_api=api.stop,
        db_holders=lambda _: data_dir_migration.HolderProbe(ok=False, method="isolated"),
    ) == 1

    result = json.loads(capsys.readouterr().out)
    assert result["gates"][0]["reason"] == "schema_too_new"
    assert FUTURE_VERSION in json.dumps(result["gates"][0])
    assert api.calls == []
    assert snapshot(tmp_path) == before


def test_conflict_reports_newer_database_without_using_its_tables(tmp_path, capsys):
    legacy = legacy_of(tmp_path)
    canonical = canonical_of(tmp_path)
    for data_dir in (legacy, canonical):
        data_dir.mkdir(parents=True)
        make_db(data_dir / "aiteam.db")
    _set_future_generation(canonical / "aiteam.db")
    before = snapshot(tmp_path)

    assert data_dir_migration.main(
        ["--json"], legacy_dir=legacy, target_dir=canonical, resolve=spec_resolver(tmp_path),
    ) == 1

    gate = json.loads(capsys.readouterr().out)["gates"][0]
    assert gate["reason"] == "conflict"
    assert gate["detail"]["legacy"]["task_count"] == 3
    assert FUTURE_VERSION in gate["detail"]["canonical"]["error"]
    assert "task_count" not in gate["detail"]["canonical"]
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("operation", ["run", "replay"])
def test_external_exec_refuses_to_use_a_future_application_database_as_its_spool(
        tmp_path, future_db, operation, offline_port):
    future_db.chmod(0o640)
    before = snapshot(tmp_path)
    args = ["--executable", str(tmp_path / "unused-codex"), "--", "unused"] if operation == "run" else []

    result = CliRunner().invoke(app, ["codex-exec", operation, "--spool-db", str(future_db),
                                     "--api-url", f"http://127.0.0.1:{offline_port}", *args])

    assert result.exit_code == 64, result.output
    _assert_schema_message(result.stderr, future_db)
    assert snapshot(tmp_path) == before


def test_independent_spool_and_non_database_commands_still_work(
        tmp_path, future_db, monkeypatch, capsys, offline_port):
    monkeypatch.setenv("AITEAM_DB_PATH", str(future_db))
    spool = tmp_path / "private.db"
    with closing(sqlite3.connect(spool)) as conn:
        conn.execute("PRAGMA user_version = 20260728")
    before = future_db.read_bytes()

    replay = CliRunner().invoke(
        app, ["codex-exec", "replay", "--spool-db", str(spool), "--api-url", f"http://127.0.0.1:{offline_port}"],
    )
    assert replay.exit_code == 0, replay.output
    assert "未确认 0" in replay.stdout
    assert CliRunner().invoke(app, ["paths"]).exit_code == 0
    assert sync_cli.main(["update-center", "--host", "example", "--repo", "/opt/aiteam"]) == 0
    assert "预演" in capsys.readouterr().out

    assert future_db.read_bytes() == before
    with closing(sqlite3.connect(spool)) as conn:
        assert conn.execute("SELECT count(*) FROM external_exec_invocations").fetchone() == (0,)


def test_edge_identity_creation_works_until_it_needs_to_read_an_existing_node(
        tmp_path, future_db, monkeypatch, capsys):
    monkeypatch.setattr(sync_node, "hardware_uuid", lambda: "AAAAAAAA-0000-0000-0000-00000000000A")
    arguments = ["enable", "--role", "edge", "--name", "air", "--db", str(future_db), "--apply"]
    before = future_db.read_bytes()

    assert sync_cli.main(arguments) == 0
    identity = tmp_path / "node.json"
    assert json.loads(identity.read_text())["role"] == "edge"

    after_identity_creation = snapshot(tmp_path)
    assert sync_cli.main(arguments) == 2
    _assert_schema_message(capsys.readouterr().err, future_db)
    assert future_db.read_bytes() == before
    assert snapshot(tmp_path) == after_identity_creation


def test_migration_rejection_keeps_local_consent_without_contacting_the_newer_api(
        tmp_path, capsys, monkeypatch, offline_port):
    legacy = legacy_of(tmp_path)
    legacy.mkdir(parents=True)
    database = legacy / "aiteam.db"
    make_db(database)
    _set_future_generation(database)
    before = database.read_bytes()
    (legacy / "api_port.txt").write_text(str(offline_port), encoding="utf-8")
    api = FakeApi(running=False)
    requests = []

    def record_unavailable_api(request, timeout):
        requests.append(request)
        raise OSError("API unavailable")

    monkeypatch.setattr(paths, "open_api", record_unavailable_api)
    assert data_dir_migration.main(
        ["--apply", "--json", "--user-quote", "迁移数据"], legacy_dir=legacy, target_dir=canonical_of(tmp_path),
        resolve=spec_resolver(tmp_path), stop_api=api.stop,
    ) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["consent_recorded"] == "local"
    (notice,) = legacy.glob("notice-local.*.jsonl")
    assert json.loads(notice.read_text(encoding="utf-8"))["status"] == "failed"
    assert api.calls == requests == []
    assert database.read_bytes() == before


def test_backfill_and_sync_open_the_same_literal_filename_they_checked(tmp_path, capsys):
    ordinary = tmp_path / "backup.db"

    async def initialize_db() -> None:
        await StorageRepository(db_url=f"sqlite+aiosqlite:///{ordinary}").init_db()
        await close_db()

    asyncio.run(initialize_db())
    with closing(sqlite3.connect(ordinary)) as conn, conn:
        conn.execute("DROP TABLE aiteam_schema")
    selected = tmp_path / "backup%20literal.db"
    shutil.copyfile(ordinary, selected)
    decoy = tmp_path / "backup literal.db"
    make_db(decoy)
    _set_future_generation(decoy)
    before = decoy.read_bytes()

    preview = CliRunner().invoke(app, ["usage", "backfill", "--db", str(selected)])
    assert preview.exit_code == 0, preview.output
    assert str(selected) in preview.stdout
    assert sync_cli.main(["check-baseline", str(ordinary), str(selected)]) == 0
    assert "shared_rows_differ" in capsys.readouterr().out
    assert decoy.read_bytes() == before


@pytest.mark.parametrize(("command", "option", "code"), [
    pytest.param(("attribution", "repair"), "--db", 1, id="attribution"),
    pytest.param(("usage", "backfill"), "--db", 1, id="usage"),
    pytest.param(("codex-exec", "replay"), "--spool-db", 64, id="spool"),
])
def test_typer_commands_detect_the_future_generation_in_the_hardlink_origins_wal(
        tmp_path, registered_hardlink, command, option, code):
    original, alias, conn = registered_hardlink
    _write_future_generation(conn)
    volatile = frozenset({original.name + "-shm"})
    before = snapshot(tmp_path, volatile=volatile)

    result = CliRunner().invoke(app, [*command, option, str(alias)])

    assert result.exit_code == code, result.output
    _assert_schema_message(result.stderr, original)
    assert snapshot(tmp_path, volatile=volatile) == before


def test_repin_through_a_hardlink_updates_the_registered_database_wal(registered_hardlink):
    original, alias, conn = registered_hardlink
    with conn:
        conn.execute(
            "CREATE TABLE sync_peers (peer TEXT, center_node_id TEXT, cursor INTEGER, handshake_error TEXT, "
            "link TEXT, successes INTEGER, cursor_hlc TEXT)"
        )
        conn.execute("INSERT INTO sync_peers VALUES ('center', 'old-center', 4, '', 'online', 1, 'old-hlc')")

    assert sync_cli.main(["repin", "--db", str(alias), "--apply"]) == 0

    with closing(sqlite3.connect(original)) as reader:
        assert reader.execute("SELECT center_node_id, link FROM sync_peers").fetchone() == ("", "detached")
    assert list(alias.parent.iterdir()) == [alias]


def test_migration_detects_the_future_generation_at_a_hardlinks_registered_path(
        tmp_path, registered_hardlink, capsys):
    original, alias, conn = registered_hardlink
    _write_future_generation(conn)
    api = FakeApi(running=False)
    volatile = frozenset({original.name + "-shm"})
    before = snapshot(tmp_path, volatile=volatile)

    assert data_dir_migration.main(
        ["--json"], legacy_dir=alias.parent, target_dir=tmp_path / "target",
        resolve=lambda: Resolution(alias.parent, "legacy"), stop_api=api.stop,
        db_holders=lambda _: data_dir_migration.HolderProbe(ok=False, method="isolated"),
    ) == 1

    gate = json.loads(capsys.readouterr().out)["gates"][0]
    assert gate["reason"] == "schema_too_new"
    _assert_schema_message(gate["detail"]["legacy"]["error"], original)
    assert api.calls == []
    assert snapshot(tmp_path, volatile=volatile) == before
