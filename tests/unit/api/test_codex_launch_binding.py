"""A dedicated launch can expose its unique, verified recipient thread."""

from __future__ import annotations

import os
import pty
import re
import select
import sqlite3
import subprocess
import sys
from contextlib import ExitStack, closing, contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import psutil
import pytest

from aiteam.api import codex_views, codex_windows

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="needs Unix peer paths from Darwin libproc")

_ROOT = "01890000-0000-7000-8000-000000000001"
_OTHER = "01890000-0000-7000-8000-000000000002"

_BACKEND = """
import fcntl
import socket
import sqlite3
import sys
from contextlib import ExitStack, closing
from pathlib import Path

with ExitStack() as stack:
    listener = stack.enter_context(socket.socket(socket.AF_UNIX))
    listener.bind(sys.argv[1])
    Path(sys.argv[1]).chmod(0o600)
    listener.listen()
    first_lock = stack.enter_context(Path(sys.argv[2]).open("w"))
    fcntl.flock(first_lock, fcntl.LOCK_EX)
    state = stack.enter_context(closing(sqlite3.connect(sys.argv[3])))
    state.execute("SELECT id FROM threads").fetchone()
    print("ready", flush=True)
    for command in sys.stdin:
        if command.strip() == "another-writer":
            other_lock = stack.enter_context(Path(sys.argv[4]).open("w"))
            fcntl.flock(other_lock, fcntl.LOCK_EX)
        elif command.strip() == "release-first":
            first_lock.close()
        print("ok", flush=True)
"""

_TERMINAL = """
import socket
import sys
with socket.socket(socket.AF_UNIX) as client:
    if sys.argv[1]:
        client.connect(sys.argv[1])
    print("ready", flush=True)
    sys.stdin.read()
"""


@contextmanager
def _terminal(endpoint, env, cwd):
    master, slave = pty.openpty()
    try:
        with subprocess.Popen(
            [sys.executable, "-c", _TERMINAL, str(endpoint) if endpoint else ""],
            env=env, cwd=cwd, stdin=slave, stdout=slave, start_new_session=True,
        ) as process:
            try:
                assert select.select([master], [], [], 5)[0]
                assert b"ready" in os.read(master, 64)
                yield process
            finally:
                process.terminate()
    finally:
        os.close(master)
        os.close(slave)


@contextmanager
def _launch(monkeypatch, workspace, *, connect=True, matching_launch=True, extra_view=False,
            source="cli", thread_source="user", parent_id=None):
    launch_id = str(uuid4())
    endpoint = Path(f"/tmp/aiteam-codex-{os.getuid()}-{launch_id}/s")
    endpoint.parent.mkdir(mode=0o700)
    try:
        with TemporaryDirectory(prefix="cw-", dir="/tmp") as physical_root, ExitStack() as stack:
            physical = Path(physical_root).resolve() / "backend"
            home = workspace / "account"
            lock_dir = home / "thread-writer-locks"
            lock_dir.mkdir(parents=True)
            database = home / "state_5.sqlite"
            with closing(sqlite3.connect(database)) as connection:
                connection.execute(
                    "CREATE TABLE threads (id, cwd, source, thread_source, attached_thread_parent_id, archived)"
                )
                connection.executemany(
                    "INSERT INTO threads VALUES (?, ?, ?, ?, ?, 0)",
                    [(_ROOT, str(workspace), source, thread_source, parent_id),
                     (_OTHER, str(workspace), "cli", "user", None)],
                )
                connection.commit()
            env = {"AITEAM_LAUNCH_ID": launch_id, "CODEX_HOME": str(home), "HOME": str(home)}
            backend = stack.enter_context(subprocess.Popen(
                [sys.executable, "-c", _BACKEND, str(physical), str(lock_dir / f"{_ROOT}.lock"),
                 str(database), str(lock_dir / f"{_OTHER}.lock")], env=env, cwd=workspace,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            ))
            stack.callback(backend.stdin.close)
            assert backend.stdout.readline() == "ready\n"
            endpoint.symlink_to(physical)
            terminal_env = env if matching_launch else {**env, "AITEAM_LAUNCH_ID": str(uuid4())}
            terminal = stack.enter_context(_terminal(endpoint if connect else None, terminal_env, workspace))
            executable = Path(psutil.Process(terminal.pid).exe())
            terminal_args = [str(executable), "--remote", f"unix://{endpoint}"]
            arguments = {
                terminal.pid: terminal_args,
                backend.pid: [str(executable), "app-server", "--listen", f"unix://{endpoint}"],
            }
            if extra_view:
                other_env = {**env, "AITEAM_LAUNCH_ID": ""}
                other = stack.enter_context(_terminal(endpoint, other_env, workspace))
                arguments[other.pid] = terminal_args
            monkeypatch.setattr(codex_windows, "_cached", None)
            monkeypatch.setattr(codex_windows, "_codex_processes",
                                lambda: (psutil.Process(pid) for pid in arguments))
            monkeypatch.setattr(codex_windows, "_CODEX_NATIVE_NAME", re.compile(re.escape(executable.name)))
            monkeypatch.setattr(psutil.Process, "cmdline", lambda process: arguments[process.pid])
            monkeypatch.setattr(codex_views.codex_vscode, "read_vscode_tabs", lambda: ())
            yield endpoint, backend, terminal, launch_id
    finally:
        endpoint.unlink(missing_ok=True)
        endpoint.parent.rmdir()


def test_only_the_dedicated_launch_root_is_addressable(monkeypatch, tmp_path):
    # Given the OS terminal and its own socket, with a single root holding a live writer.
    with _launch(monkeypatch, tmp_path) as (endpoint, backend, terminal, launch_id):
        # When the normal view lookup also verifies the exact backend's state and ownership.
        snapshot = codex_views.snapshot(refresh=True)
        selected = codex_views.selected(snapshot, _ROOT)
        # Then the address refers to this launch and backend, and carries the thread cwd.
        assert selected is not None
        assert selected.shared_socket == endpoint
        assert str(endpoint) not in repr(selected)
        assert (selected.pid, selected.launch_id, selected.cwd, selected.cwd_kind) == (
            terminal.pid, launch_id, tmp_path, "thread",
        )
        (writer,) = snapshot.targets[_ROOT]
        assert writer.pid == backend.pid
        assert codex_views.binding_problem(_ROOT, writer, selected, None, refresh=True) is None

        # After another writable thread is loaded, both threads are ambiguous.
        backend.stdin.write("another-writer\n")
        backend.stdin.flush()
        assert backend.stdout.readline() == "ok\n"
        changed = codex_views.snapshot(refresh=True)
        assert codex_views.selected(changed, _ROOT) is None
        assert codex_views.selected(changed, _OTHER) is None
        assert codex_views.binding_problem(_ROOT, writer, selected, None, refresh=True) is not None

        # After the launch changes to another sole writer, the launch ledger receives the new ID,
        # and the former recipient remains unbound.
        backend.stdin.write("release-first\n")
        backend.stdin.flush()
        assert backend.stdout.readline() == "ok\n"
        switched = codex_views.snapshot(refresh=True)
        assert codex_views.selected(switched, _ROOT) is None
        assert codex_views.selected(switched, _OTHER).launch_id == launch_id


@pytest.mark.parametrize(
    "launch_options",
    [
        {"connect": False}, {"matching_launch": False}, {"extra_view": True},
        {"source": "subagent"}, {"thread_source": "tui_side_chat"}, {"parent_id": _OTHER},
    ],
    ids=["disconnected-client", "different-launch-id", "second-client", "subagent", "side-chat", "attached-child"],
)
def test_launch_argument_alone_cannot_route_a_thread(monkeypatch, tmp_path, launch_options):
    # Given an incomplete or child binding, retain writer evidence and withhold a delivery address.
    with _launch(monkeypatch, tmp_path, **launch_options):
        snapshot = codex_views.snapshot(refresh=True)
        assert _ROOT in snapshot.targets
        assert codex_views.selected(snapshot, _ROOT) is None


def test_refresh_rejects_a_replaced_endpoint_and_reused_pid(monkeypatch, tmp_path):
    with _launch(monkeypatch, tmp_path) as (endpoint, _, _, _):
        snapshot = codex_views.snapshot(refresh=True)
        selected = codex_views.selected(snapshot, _ROOT)
        assert selected is not None
        (writer,) = snapshot.targets[_ROOT]
        old_pid = replace(selected, process_start_token=selected.process_start_token + 1)
        assert codex_views.binding_problem(_ROOT, writer, old_pid, None, refresh=True) is not None
        # Replace only the alias inode, retaining the old alias to keep the kernel from reusing it.
        previous = endpoint.with_suffix(".old")
        endpoint.rename(previous)
        try:
            endpoint.symlink_to(previous.readlink())
            current = codex_views.selected(codex_views.snapshot(refresh=True), _ROOT)
            assert current is not None
            assert not codex_views.same_binding(current, selected)
            assert codex_views.binding_problem(_ROOT, writer, selected, None, refresh=True) is not None
        finally:
            previous.unlink()


def test_route_disappears_when_a_second_writer_arrives_during_binding(monkeypatch, tmp_path):
    with _launch(monkeypatch, tmp_path) as (_, backend, _, _):
        thread_cwd = codex_views._thread_cwd

        def add_writer_after_reading_root(writer, *, launch_root=False):
            cwd = thread_cwd(writer, launch_root=launch_root)
            backend.stdin.write("another-writer\n")
            backend.stdin.flush()
            assert backend.stdout.readline() == "ok\n"
            return cwd

        monkeypatch.setattr(codex_views, "_thread_cwd", add_writer_after_reading_root)
        snapshot = codex_views.snapshot(refresh=True)
        assert _ROOT in snapshot.targets and _OTHER not in snapshot.targets
        assert codex_views.selected(snapshot, _ROOT) is None


def test_refresh_withdraws_binding_if_thread_workspace_changes(monkeypatch, tmp_path):
    with _launch(monkeypatch, tmp_path):
        snapshot = codex_views.snapshot(refresh=True)
        selected = codex_views.selected(snapshot, _ROOT)
        assert selected is not None
        (writer,) = snapshot.targets[_ROOT]
        new_workspace = tmp_path / "other project"
        new_workspace.mkdir()
        with closing(sqlite3.connect(tmp_path / "account" / "state_5.sqlite")) as connection:
            connection.execute("UPDATE threads SET cwd = ? WHERE id = ?", (str(new_workspace), _ROOT))
            connection.commit()

        current = codex_views.selected(codex_views.snapshot(refresh=True), _ROOT)
        assert current is not None and current.cwd == new_workspace
        assert codex_views.binding_problem(_ROOT, writer, selected, None, refresh=True) is not None
