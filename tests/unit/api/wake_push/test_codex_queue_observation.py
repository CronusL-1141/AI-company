"""Observe one OS-owned receipt through a native-format queue."""

from __future__ import annotations

import fcntl
import json
import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path

import psutil
import pytest

from aiteam.api.codex_window_locks import WRITER_LOCK_DIR
from aiteam.api.codex_windows import VerifiedProcess, WindowTarget
from aiteam.api.wake_push import codex_native_queue, template
from aiteam.api.wake_push.codex_queue_observation import still_queued
from aiteam.types import HarnessId, WakeSender
from unit.api.codex_layout import make_codex_home
from unit.api.wake_push.test_codex_first_turn import _CODEX_QUEUE_MIGRATIONS

THREAD = "01a27051-09ef-71b1-bd8d-c552228af767"
OTHER_THREAD = "01a27051-0a07-7d63-bb14-11d8573f262a"
ITEM = "01a27052-1234-7123-8abc-e0712d1a8f95"
OTHER_ITEM = "01a27052-1234-7321-8abc-e0712d1a8f95"
WAKE = "e2490e0e-f08b-4523-9838-08d7f5a299ca"
CLI_CLIENT = "01a27052-1234-7321-8abc-0012d1a8f95"
MARKER = f"\n[AI Team OS wake {WAKE}]"


@dataclass
class NativeQueue:
    writer: WindowTarget
    db: sqlite3.Connection
    path: Path
    lock_path: Path

    def enqueue(
        self, *, item: str = ITEM, thread: str = THREAD, client: str = CLI_CLIENT,
        text: str = "fixture wake pointer" + MARKER, order: int = 0,
    ) -> None:
        payload = json.dumps({"UserInput": {
            "content": [{"type": "text", "text": text, "text_elements": []}],
            "client_id": client,
        }})
        with self.db:
            self.db.execute("INSERT INTO queued_items VALUES (?, ?, ?, ?, 1, 1)", (item, thread, payload, order))


@pytest.fixture
def sqlite_layout():
    return "account-root"


@pytest.fixture(params=[False, True], ids=["default-home", "linked-home"])
def native_queue(request, tmp_path, monkeypatch, sqlite_layout):
    home = make_codex_home(tmp_path / "queue ? # fixture", linked=request.param)
    lock_dir = home / WRITER_LOCK_DIR
    lock_path = lock_dir.resolve(strict=True) / f"{THREAD}.lock"
    assert (lock_path.parent != lock_dir) is request.param
    sqlite_home = None
    if sqlite_layout == "shared-directory":
        sqlite_home = home / "sqlite"
    elif sqlite_layout == "separate-directory":
        sqlite_home = tmp_path.resolve() / "separate queue home"
        sqlite_home.mkdir()
    path = (sqlite_home or home).resolve(strict=True) / "queue_1.sqlite"
    process = psutil.Process()
    start = 123.0

    def verify(pid, token, *, native, live):
        assert native and live
        if (pid, token) != (process.pid, start):
            raise ValueError("changed process")
        return VerifiedProcess(process, start, "/fixture/codex")

    monkeypatch.setattr(codex_native_queue, "verified_process", verify)
    with lock_path.open("wb") as lock, closing(sqlite3.connect(path)) as db:
        fcntl.flock(lock, fcntl.LOCK_EX)
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(_CODEX_QUEUE_MIGRATIONS)
        target = WindowTarget(THREAD, os.getpid(), start, "standalone", home, home, sqlite_home)
        yield NativeQueue(target, db, path, lock_path)


@pytest.mark.parametrize("client", [CLI_CLIENT, WAKE], ids=["cli-generated", "shared-backend"])
def test_only_own_receipt_is_pending_until_native_removal(native_queue, client):
    pointer = template.render_local("team:test", "fixture", "sender", WakeSender.CODEX, "hello",
                                    HarnessId.CODEX, "en", WAKE, "fixture")

    native_queue.enqueue(client=client, text=pointer)
    assert still_queued(native_queue.writer, ITEM, WAKE) is True

    with native_queue.db:
        native_queue.db.execute("DELETE FROM queued_items WHERE id = ? AND thread_id = ?", (ITEM, THREAD))
    assert still_queued(native_queue.writer, ITEM, WAKE) is False


def test_observes_a_shared_backend_with_locks_for_other_threads(native_queue):
    native_queue.enqueue()
    writer = replace(native_queue.writer, kind="daemon", window_unambiguous=False)
    other_lock = writer.codex_home / WRITER_LOCK_DIR / f"{OTHER_THREAD}.lock"
    with other_lock.open("wb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert still_queued(writer, ITEM, WAKE) is True


def _trace_native_reads(monkeypatch, path, on_statement):
    connect = sqlite3.connect

    def track(database, **kwargs):
        assert database == path.as_uri() + "?mode=ro"
        db = connect(database, **kwargs)
        db.set_trace_callback(on_statement)
        return db

    monkeypatch.setattr(sqlite3, "connect", track)


@pytest.mark.parametrize("sqlite_layout", ["account-root", "shared-directory", "separate-directory"])
def test_queries_exact_id_and_leaves_unrelated_user_rows_and_wal_unchanged(native_queue, monkeypatch):
    native_queue.enqueue(order=1)
    with native_queue.db:
        # A payload that would raise a JSON error if evaluated during this lookup.
        native_queue.db.execute("INSERT INTO queued_items VALUES (?, ?, 'unrelated', 0, 1, 1)",
                                (OTHER_ITEM, THREAD))
    wal = native_queue.path.with_name("queue_1.sqlite-wal")
    before = (native_queue.path.read_bytes(), wal.read_bytes())
    trace = []
    connect = sqlite3.connect

    _trace_native_reads(monkeypatch, native_queue.path, trace.append)
    assert still_queued(native_queue.writer, ITEM, WAKE) is True
    queue_reads = [sql.strip() for sql in trace if "FROM queued_items " in sql]
    assert len(queue_reads) == 1
    assert f"WHERE id = '{ITEM}' AND thread_id = '{THREAD}'" in queue_reads[0]
    assert OTHER_ITEM not in queue_reads[0]
    with closing(connect(native_queue.path.as_uri() + "?mode=ro", uri=True)) as reopened:
        assert reopened.execute("SELECT payload_json, queue_order FROM queued_items WHERE id = ? AND thread_id = ?",
                                (OTHER_ITEM, THREAD)).fetchone() == ("unrelated", 0)
    assert (native_queue.path.read_bytes(), wal.read_bytes()) == before


def test_other_thread_item_is_absent_even_when_its_exact_id_and_marker_match(native_queue):
    native_queue.enqueue(thread=OTHER_THREAD)
    assert still_queued(native_queue.writer, ITEM, WAKE) is False


@pytest.mark.parametrize(
    "text", ["user queued prompt", "user text" + MARKER + "\nmore", "user text" + MARKER + "\0more"],
    ids=["no-marker", "marker-is-not-last", "embedded-nul-after-marker"],
)
def test_same_thread_user_item_is_indeterminate(native_queue, text):
    native_queue.enqueue(text=text)
    assert still_queued(native_queue.writer, ITEM, WAKE) is None


@pytest.mark.parametrize("sqlite_layout", ["separate-directory"])
def test_uses_the_observed_open_db_if_no_sqlite_home_override_was_reported(native_queue):
    native_queue.enqueue()
    assert still_queued(replace(native_queue.writer, sqlite_home=None), ITEM, WAKE) is True


def _forbid_sqlite_connect(monkeypatch):
    def unexpected_connect(*args, **kwargs):
        pytest.fail("the observer tried to open an unverified queue")

    monkeypatch.setattr(sqlite3, "connect", unexpected_connect)


def test_refuses_wrong_sqlite_home_and_stale_generation_before_connect(native_queue, monkeypatch):
    native_queue.enqueue()
    _forbid_sqlite_connect(monkeypatch)
    targets = [
        replace(native_queue.writer, sqlite_home=native_queue.writer.codex_home / "archived_sessions"),
        replace(native_queue.writer, codex_home=native_queue.writer.codex_home / "archived_sessions"),
        replace(native_queue.writer, process_start_token=900.0),
        replace(native_queue.writer, routing_known=False),
    ]
    for target in targets:
        assert still_queued(target, ITEM, WAKE) is None
    assert still_queued(native_queue.writer, "not-an-id", WAKE) is None


def test_refuses_same_name_lock_held_in_a_different_home(native_queue, tmp_path, monkeypatch):
    native_queue.enqueue()
    other_home = make_codex_home(tmp_path / "unrelated", linked=False)
    (other_home / WRITER_LOCK_DIR / native_queue.lock_path.name).touch()
    _forbid_sqlite_connect(monkeypatch)

    writer = replace(native_queue.writer, codex_home=other_home)
    assert still_queued(writer, ITEM, WAKE) is None


def test_refuses_lock_file_link_to_the_held_inode(native_queue, tmp_path, monkeypatch):
    native_queue.enqueue()
    expected = native_queue.lock_path
    relocated = tmp_path.resolve() / "foreign home" / WRITER_LOCK_DIR / expected.name
    relocated.parent.mkdir(parents=True)
    expected.rename(relocated)
    expected.symlink_to(relocated)
    _forbid_sqlite_connect(monkeypatch)

    assert still_queued(native_queue.writer, ITEM, WAKE) is None


@pytest.mark.parametrize("sqlite_layout", ["shared-directory"])
@pytest.mark.parametrize("suffix", ["", "-wal", "-shm"], ids=["database", "wal", "shm"])
def test_refuses_a_link_in_place_of_a_queue_file(native_queue, monkeypatch, suffix):
    native_queue.enqueue()
    expected = native_queue.path.with_name(native_queue.path.name + suffix)
    relocated = expected.with_name(expected.name + ".relocated")
    # The entry may be replaced after the process reports its open files.
    descriptors = psutil.Process().open_files()
    assert any(Path(entry.path) == expected for entry in descriptors)
    monkeypatch.setattr(psutil.Process, "open_files", lambda process: descriptors)
    expected.rename(relocated)
    expected.symlink_to(relocated)
    _forbid_sqlite_connect(monkeypatch)

    try:
        assert still_queued(native_queue.writer, ITEM, WAKE) is None
    finally:
        relocated.replace(expected)


def test_refuses_schema_drift_before_querying_the_queue(native_queue, monkeypatch):
    native_queue.enqueue()
    native_queue.db.execute("UPDATE _sqlx_migrations SET checksum=x'00' WHERE version=2")
    native_queue.db.commit()
    trace = []

    _trace_native_reads(monkeypatch, native_queue.path, trace.append)
    assert still_queued(native_queue.writer, ITEM, WAKE) is None
    assert all("FROM queued_items " not in sql for sql in trace)


@pytest.mark.parametrize("restored", [False, True], ids=["replaced", "replaced-and-restored"])
def test_refuses_a_queue_copy_installed_during_the_exact_read(native_queue, monkeypatch, restored):
    native_queue.enqueue()
    copy = native_queue.path.with_name("snapshot.sqlite")
    with closing(sqlite3.connect(copy)) as backup:
        native_queue.db.backup(backup)
    replaced = []

    def replace_during_read(sql):
        if "FROM queued_items " not in sql:
            return
        original = native_queue.path.with_name("original.sqlite")
        native_queue.path.rename(original)
        os.replace(copy, native_queue.path)
        if restored:
            os.replace(original, native_queue.path)
        replaced.append(True)

    _trace_native_reads(monkeypatch, native_queue.path, replace_during_read)
    assert still_queued(native_queue.writer, ITEM, WAKE) is None
    assert replaced == [True]
