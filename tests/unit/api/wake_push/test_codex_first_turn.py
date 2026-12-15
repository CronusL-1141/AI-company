"""The first-turn fallback writes the Codex 0.177.3 text queue format."""

from __future__ import annotations

import fcntl
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from aiteam.api.codex_window_locks import WRITER_LOCK_DIR
from aiteam.api.codex_windows import WindowTarget
from aiteam.api.wake_push import codex_first_turn
from aiteam.types import WakeStage
from unit.api.codex_layout import make_codex_home

THREAD = "01a27051-09ef-71b1-bd8d-c552228af767"
OTHER_THREAD = "01a27051-0a07-7d63-bb14-11d8573f262a"

# Codex rust-v0.177.3, state/queue_migrations/0001_queued_items.sql and
# 0002_queued_thread_revisions.sql. SQLx records the two upstream SHA-384s.
_CODEX_QUEUE_MIGRATIONS = """
CREATE TABLE queued_items (
    id TEXT PRIMARY KEY NOT NULL,
    thread_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    queue_order INTEGER NOT NULL,
    created_at_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL
);
CREATE UNIQUE INDEX queued_items_thread_order_idx ON queued_items(thread_id, queue_order);
CREATE TABLE queued_thread_revisions (
    revision INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id TEXT NOT NULL UNIQUE
);
CREATE TRIGGER queued_items_revision_after_insert
AFTER INSERT ON queued_items
BEGIN
    INSERT INTO queued_thread_revisions (thread_id)
    VALUES (NEW.thread_id)
    ON CONFLICT(thread_id) DO UPDATE
    SET revision = (SELECT COALESCE(MAX(revision), 0) + 1 FROM queued_thread_revisions);
END;
CREATE TRIGGER queued_items_revision_after_update
AFTER UPDATE ON queued_items
BEGIN
    INSERT INTO queued_thread_revisions (thread_id)
    VALUES (NEW.thread_id)
    ON CONFLICT(thread_id) DO UPDATE
    SET revision = (SELECT COALESCE(MAX(revision), 0) + 1 FROM queued_thread_revisions);
END;
CREATE TRIGGER queued_items_revision_after_delete
AFTER DELETE ON queued_items
BEGIN
    INSERT INTO queued_thread_revisions (thread_id)
    VALUES (OLD.thread_id)
    ON CONFLICT(thread_id) DO UPDATE
    SET revision = (SELECT COALESCE(MAX(revision), 0) + 1 FROM queued_thread_revisions);
END;
CREATE TABLE _sqlx_migrations (
    version BIGINT PRIMARY KEY,
    description TEXT NOT NULL,
    installed_on TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    success BOOLEAN NOT NULL,
    checksum BLOB NOT NULL,
    execution_time BIGINT NOT NULL
);
INSERT INTO _sqlx_migrations (version, description, success, checksum, execution_time) VALUES
    (1, 'queued items', 1,
     x'CEA113C9A74FE4ED12CF41951B57C66CA375A14A722AC28D41BC06A096ED3E1D777AC0710C5377E8CD75F645C99CA03C', 0),
    (2, 'queued thread revisions', 1,
     x'983A2B17B454FEB00D7C221D7F556E900E7F9ADE4AEF395E854ED9093FA21237FD3FD93F99C66758B489C0F376F56570', 0);
"""


@pytest.fixture()
def local_window(request, tmp_path, monkeypatch):
    linked = getattr(request, "param", False)
    home = make_codex_home(tmp_path / "profile", linked=linked)
    lock_dir = home / WRITER_LOCK_DIR
    lock_path = lock_dir.resolve(strict=True) / f"{THREAD}.lock"
    assert (lock_path.parent != lock_dir) is linked
    sqlite_home = home / "sqlite" if linked else None
    queue_dir = sqlite_home or tmp_path.resolve() / "separate queue home"
    queue_dir.mkdir(exist_ok=True)
    queue_db = queue_dir.resolve(strict=True) / "queue_1.sqlite"
    process = psutil.Process()
    target = WindowTarget(THREAD, process.pid, 456, "standalone", home, home, sqlite_home)
    monkeypatch.setattr(process, "exe", lambda: "/fixture/codex")
    monkeypatch.setattr(psutil, "Process", lambda pid: process)
    monkeypatch.setattr("aiteam.api.codex_windows.codex_process_start", lambda process: 456)
    with lock_path.open("wb") as lock, closing(sqlite3.connect(queue_db)) as connection:
        fcntl.flock(lock, fcntl.LOCK_EX)
        connection.execute("PRAGMA journal_mode = WAL")
        connection.executescript(_CODEX_QUEUE_MIGRATIONS)
        yield target, queue_db, process


@pytest.mark.parametrize("local_window", [False, True], ids=["default-home", "linked-home"], indirect=True)
async def test_writes_native_message_and_revision_for_only_the_confirmed_window(local_window):
    target, queue_db, _ = local_window
    with closing(sqlite3.connect(queue_db)) as connection, connection:
        connection.execute(
            "INSERT INTO queued_items VALUES ('existing', ?, 'old payload', 4, 12, 12)",
            (OTHER_THREAD,),
        )
        other_revision = connection.execute(
            "SELECT revision FROM queued_thread_revisions WHERE thread_id = ?", (OTHER_THREAD,),
        ).fetchone()

    confirmed = []
    result = await codex_first_turn.queue_first_turn(
        target, "来自已授权队友", verify_live=lambda candidate: confirmed.append(candidate) or True,
    )

    assert result.stage is WakeStage.WRITTEN
    assert confirmed == [target]
    with closing(sqlite3.connect(queue_db)) as connection:
        thread, payload, order = connection.execute(
            "SELECT thread_id, payload_json, queue_order FROM queued_items WHERE id != 'existing'"
        ).fetchone()
        assert thread == THREAD and order == 0
        user_input = json.loads(payload)["UserInput"]
        assert user_input["content"] == [
            {"type": "text", "text": "来自已授权队友", "text_elements": []},
        ]
        assert user_input["client_id"]
        assert connection.execute(
            "SELECT payload_json, queue_order FROM queued_items WHERE id = 'existing'"
        ).fetchone() == ("old payload", 4)
        assert connection.execute(
            "SELECT revision FROM queued_thread_revisions WHERE thread_id = ?", (OTHER_THREAD,),
        ).fetchone() == other_revision
        assert connection.execute(
            "SELECT revision FROM queued_thread_revisions WHERE thread_id = ?", (THREAD,),
        ).fetchone()[0] > other_revision[0]


def test_only_exact_cli_no_rollout_error_allows_fallback():
    error = (
        "Error: failed to queue session message: thread/queue/add failed: failed to read thread: "
        f"invalid thread-store request: no rollout found for thread id {THREAD} (code -32603)\n"
    )
    assert codex_first_turn.is_missing_rollout(error, THREAD)
    assert not codex_first_turn.is_missing_rollout(error, OTHER_THREAD)
    assert not codex_first_turn.is_missing_rollout(error.replace("-32603", "-32602"), THREAD)
    assert not codex_first_turn.is_missing_rollout(error + "additional failure", THREAD)
    assert not codex_first_turn.is_missing_rollout("no rollout found", THREAD)


@pytest.mark.parametrize("change", [
    "UPDATE _sqlx_migrations SET checksum=x'beef' WHERE version=2",
    "DROP TRIGGER queued_items_revision_after_insert",
    "CREATE TRIGGER extra AFTER INSERT ON queued_items BEGIN DELETE FROM queued_items; END",
])
async def test_refuses_unknown_schema_without_calling_the_window_check(local_window, change):
    target, queue_db, _ = local_window
    with closing(sqlite3.connect(queue_db)) as connection, connection:
        connection.execute(change)

    def should_not_check(_):
        pytest.fail("window check called for unsupported queue")

    result = await codex_first_turn.queue_first_turn(target, "fixture", verify_live=should_not_check)

    assert result.stage is WakeStage.SKIPPED
    assert result.reason == "queue_incompatible"
    with closing(sqlite3.connect(queue_db)) as connection:
        assert connection.execute("SELECT count(*) FROM queued_items").fetchone() == (0,)


async def test_refuses_window_that_cannot_be_reconfirmed_before_insert(local_window):
    target, queue_db, _ = local_window
    result = await codex_first_turn.queue_first_turn(target, "fixture", verify_live=lambda _: False)

    assert result.stage is WakeStage.SKIPPED
    assert result.reason == "codex_window_unknown"
    with closing(sqlite3.connect(queue_db)) as connection:
        assert connection.execute("SELECT count(*) FROM queued_items").fetchone() == (0,)


async def test_refuses_a_different_users_process(local_window):
    target, queue_db, process = local_window
    process.uids = lambda: SimpleNamespace(real=os.getuid() + 1, effective=os.geteuid())

    result = await codex_first_turn.queue_first_turn(target, "fixture", verify_live=lambda _: True)

    assert result.stage is WakeStage.SKIPPED
    assert result.reason == "codex_window_unknown"
    with closing(sqlite3.connect(queue_db)) as connection:
        assert connection.execute("SELECT count(*) FROM queued_items").fetchone() == (0,)


async def test_refuses_other_queue_path_if_process_state_changes(local_window, tmp_path):
    target, queue_db, process = local_window
    replacement = tmp_path.resolve() / "other queue home" / "queue_1.sqlite"
    replacement.parent.mkdir()
    open_files = process.open_files

    def files_in(directory):
        return [entry for entry in open_files() if Path(entry.path).parent == directory]

    process.open_files = lambda: files_in(queue_db.parent)

    def moved_queue(_):
        process.open_files = lambda: files_in(replacement.parent)
        return True

    with closing(sqlite3.connect(replacement)) as connection:
        connection.execute("PRAGMA journal_mode = WAL")
        connection.executescript(_CODEX_QUEUE_MIGRATIONS)
        result = await codex_first_turn.queue_first_turn(target, "fixture", verify_live=moved_queue)

    assert result.stage is WakeStage.SKIPPED
    assert result.reason == "codex_window_unknown"
    for database in (queue_db, replacement):
        with closing(sqlite3.connect(database)) as connection:
            assert connection.execute("SELECT count(*) FROM queued_items").fetchone() == (0,)


async def test_missing_queue_file_is_never_created(local_window):
    target, queue_db, _ = local_window
    queue_db.unlink()

    result = await codex_first_turn.queue_first_turn(target, "fixture", verify_live=lambda _: True)

    assert result.stage is WakeStage.SKIPPED
    assert not queue_db.exists()


async def test_accepts_owned_lock_via_a_shared_writer_lock_directory(local_window, tmp_path):
    target, queue_db, _ = local_window
    lock_dir = target.codex_home / WRITER_LOCK_DIR
    shared = tmp_path.resolve() / "shared home" / WRITER_LOCK_DIR
    shared.parent.mkdir()
    lock_dir.rename(shared)
    lock_dir.symlink_to(shared, target_is_directory=True)

    result = await codex_first_turn.queue_first_turn(target, "shared native writer", verify_live=lambda _: True)

    assert result.stage is WakeStage.WRITTEN
    with closing(sqlite3.connect(queue_db)) as connection:
        assert connection.execute("SELECT thread_id FROM queued_items").fetchone() == (THREAD,)



@pytest.mark.parametrize("sidecar", ["missing", "wrong-file"])
async def test_refuses_queue_without_a_matching_writer_sidecar_descriptor(local_window, sidecar):
    target, queue_db, process = local_window
    shm_path = str(queue_db.with_name(queue_db.name + "-shm"))
    opened = process.open_files()
    shm = next(entry for entry in opened if entry.path == shm_path)
    without_shm = [entry for entry in opened if entry.path != shm_path]
    if sidecar == "wrong-file":
        database = next(entry for entry in opened if entry.path == str(queue_db))
        without_shm.append(shm._replace(fd=database.fd))
    process.open_files = lambda: without_shm

    result = await codex_first_turn.queue_first_turn(target, "fixture", verify_live=lambda _: True)

    assert result.stage is WakeStage.SKIPPED
    assert result.reason == "codex_window_unknown"
    with closing(sqlite3.connect(queue_db)) as connection:
        assert connection.execute("SELECT count(*) FROM queued_items").fetchone() == (0,)



async def test_refuses_multiple_writer_locks_on_a_confirmed_standalone_window(local_window):
    target, queue_db, _ = local_window
    other_lock = target.codex_home / WRITER_LOCK_DIR / f"{OTHER_THREAD}.lock"
    with other_lock.open("wb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        result = await codex_first_turn.queue_first_turn(target, "fixture", verify_live=lambda _: True)

    assert result.stage is WakeStage.SKIPPED
    assert result.reason == "codex_window_unknown"
    with closing(sqlite3.connect(queue_db)) as connection:
        assert connection.execute("SELECT count(*) FROM queued_items").fetchone() == (0,)
