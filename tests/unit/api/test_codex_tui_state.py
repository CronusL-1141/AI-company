"""Opt-in tmux title metadata binds only the pane's proven Codex writer."""

import os
import socket
import subprocess
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from aiteam.api import codex_tui_state
from aiteam.api.codex_window_locks import WRITER_LOCK_DIR, WriterLock
from aiteam.api.codex_windows import CodexWindow, WindowSnapshot, WindowTarget
from unit.api.codex_layout import make_codex_home

THREAD_ID = "01a27091-1a79-7760-beb2-9ce92b0251ef"
PREFIX_COLLISION = "01a27091-1a79-7760-beb2-9ce92f0abcd"
CANONICAL_TITLE = "01a27091-1a79-7760-beb2-9ce92... | " + THREAD_ID
WINDOW_PID = 301
DAEMON_PID = 302
TMUX_PID = 303


@pytest.fixture(params=[False, True], ids=["default-home", "linked-home"])
def pane(request, monkeypatch):
    with TemporaryDirectory(prefix="aiteam-tmux-", dir="/tmp") as directory:
        tmp_path = Path(directory).resolve()
        home = make_codex_home(tmp_path / "profile", linked=request.param)
        lock_dir = home / WRITER_LOCK_DIR
        lock_file = lock_dir.resolve(strict=True) / f"{THREAD_ID}.lock"
        assert (lock_file.parent != lock_dir) is request.param
        lock_file.touch()
        info = lock_file.stat()
        lock = WriterLock(5, lock_file, THREAD_ID, info.st_dev, info.st_ino)
        socket_path = tmp_path / "tmux.sock"
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(socket_path))
            window = CodexWindow(
                window_id="pane-window", pid=WINDOW_PID, process_start_token=100.0,
                thread_id=None, cwd=tmp_path, codex_home=home, launch_source="terminal",
                mode="unknown", cwd_kind="launch", reason="current-thread-unverified",
            )
            writer = WindowTarget(THREAD_ID, DAEMON_PID, 200.0, "daemon", None, home, None)
            snapshot = WindowSnapshot({THREAD_ID: (writer,)}, True, windows=(window,))
            pids = {
                WINDOW_PID: SimpleNamespace(
                    pid=WINDOW_PID, start=100.0, exe=lambda: "/bin/codex", cmdline=lambda: ["codex"],
                    environ=lambda: {"TMUX": f"{socket_path},{TMUX_PID},0", "TMUX_PANE": "%7"},
                ),
                DAEMON_PID: SimpleNamespace(
                    pid=DAEMON_PID, start=200.0, exe=lambda: "/bin/codex",
                    net_connections=lambda kind: [
                        SimpleNamespace(laddr=str(home / "app-server-control" / "app-server-control.sock")),
                    ],
                ),
                TMUX_PID: SimpleNamespace(
                    pid=TMUX_PID, start=300.0, exe=lambda: "/bin/tmux",
                    net_connections=lambda kind: [SimpleNamespace(laddr=str(socket_path))],
                ),
            }
            for process in pids.values():
                process.uids = lambda: SimpleNamespace(real=os.getuid(), effective=os.geteuid())
            monkeypatch.setattr(codex_tui_state.psutil, "Process", pids.__getitem__)
            monkeypatch.setattr("aiteam.api.codex_windows.codex_process_start", lambda process: process.start)
            monkeypatch.setattr(codex_tui_state, "has_terminal_stdio", lambda pid: pid == WINDOW_PID)
            held_locks = {writer.pid: (lock,)}
            monkeypatch.setattr(codex_tui_state, "writer_locks", lambda pid: held_locks.get(pid, ()))
            monkeypatch.setattr(
                codex_tui_state, "writer_lock_still_held", lambda pid, entry: entry in held_locks.get(pid, ()),
            )
            monkeypatch.setattr(codex_tui_state.executables, "find", lambda name: Path("/bin/tmux"))
            run = Mock(side_effect=[
                subprocess.CompletedProcess((), 0, "1\n"),
                subprocess.CompletedProcess((), 0, f"{TMUX_PID}\t%7\t{WINDOW_PID}\t{CANONICAL_TITLE}\n"),
                subprocess.CompletedProcess((), 0, "1\n"),
            ])
            monkeypatch.setattr(codex_tui_state.subprocess, "run", run)
            yield SimpleNamespace(snapshot=snapshot, window=window, writer=writer, run=run, pids=pids,
                                  lock=lock, held_locks=held_locks, path=socket_path)


def test_binds_requested_pane_to_verified_daemon_writer(pane):
    # Given one opted-in pane and a unique held thread in that Codex home
    # When on-demand discovery reads the pane title metadata
    observed = codex_tui_state.bind(pane.snapshot)
    # Then the view binds to that daemon-owned thread through its real pane PID
    assert observed.windows[0].thread_id == THREAD_ID
    assert observed.windows[0].mode == "daemon"
    assert observed.windows[0].reason == "thread-cwd-unverified"
    assert [call.args[0][call.args[0].index("-t") + 1] for call in pane.run.call_args_list] == ["%7"] * 3
    assert pane.run.call_args_list[0].args[0][-1] == "@aiteam_codex_presence"
    assert "display-message" in pane.run.call_args_list[1].args[0]


def test_without_pane_local_opt_in_never_requests_the_title(pane):
    pane.run.side_effect = [subprocess.CompletedProcess((), 0, "\n")]
    assert codex_tui_state.bind(pane.snapshot).windows == (pane.window,)
    assert pane.run.call_count == 1
    assert "show-options" in pane.run.call_args.args[0]


@pytest.mark.parametrize("title", [
    "01a27091-1a79-7760-beb2-9ce92...",
    "01a27091-1a79-7760-beb2-9ce92... | ordinary name",
    "01a27091-8123-7760-beb2-9ce92... | " + THREAD_ID,
], ids=["only-prefix", "named", "different-prefix"])
def test_rejects_invalid_or_unmatched_title(pane, title):
    assert codex_tui_state.bind_title(pane.snapshot, pane.window, title) == pane.window


def test_rejects_prefix_collision_even_with_full_match(pane):
    collision = replace(pane.writer, thread_id=PREFIX_COLLISION)
    snapshot = replace(pane.snapshot, targets={**pane.snapshot.targets, PREFIX_COLLISION: (collision,)})
    assert codex_tui_state.bind_title(snapshot, pane.window, CANONICAL_TITLE) == pane.window


def test_ignores_proven_other_home_but_rejects_uncertain_home(pane, tmp_path):
    for home, expected in [(tmp_path, THREAD_ID), (None, None)]:
        collision = replace(pane.writer, thread_id=PREFIX_COLLISION, codex_home=home)
        snapshot = replace(pane.snapshot, targets={**pane.snapshot.targets, PREFIX_COLLISION: (collision,)})
        assert codex_tui_state.bind_title(snapshot, pane.window, CANONICAL_TITLE).thread_id == expected


def test_rejects_missing_writer_or_incomplete_discovery(pane):
    assert codex_tui_state.bind(replace(pane.snapshot, complete=False)).windows == (pane.window,)
    assert not pane.run.called
    assert codex_tui_state.bind_title(
        replace(pane.snapshot, targets={}), pane.window, CANONICAL_TITLE,
    ) == pane.window


def test_rejects_reused_pid_and_changed_writer(pane):
    pane.pids[WINDOW_PID].start = 101.0
    assert codex_tui_state.bind(pane.snapshot).windows == (pane.window,)
    assert not pane.run.called
    pane.pids[WINDOW_PID].start = 100.0
    pane.pids[DAEMON_PID].start = 201.0
    assert codex_tui_state.bind_title(pane.snapshot, pane.window, CANONICAL_TITLE) == pane.window


def test_rejects_wrong_pane_pid_even_with_valid_title(pane):
    pane.run.side_effect = [
        subprocess.CompletedProcess((), 0, "1\n"),
        subprocess.CompletedProcess((), 0, f"{TMUX_PID}\t%7\t{WINDOW_PID + 10}\t{CANONICAL_TITLE}\n"),
    ]
    assert codex_tui_state.bind(pane.snapshot).windows == (pane.window,)


def test_rejects_remote_tui_with_same_home(pane):
    pane.pids[WINDOW_PID].cmdline = lambda: ["codex", "--remote", "ws://example.invalid"]
    assert codex_tui_state.bind_title(pane.snapshot, pane.window, CANONICAL_TITLE) == pane.window


def test_standalone_can_display_one_of_several_real_writers(pane, monkeypatch):
    other_id = "01a27091-8b35-77d0-beb2-9ce92b041152"
    target = replace(pane.writer, kind="standalone", pid=WINDOW_PID, process_start_token=100.0)
    other_target = replace(target, thread_id=other_id)
    snapshot = replace(pane.snapshot, targets={THREAD_ID: (target,), other_id: (other_target,)})
    monkeypatch.setattr(codex_tui_state, "writer_locks", lambda pid: (pane.lock,))
    monkeypatch.setattr(codex_tui_state, "writer_lock_still_held", lambda pid, lock: pid == WINDOW_PID)
    bound = codex_tui_state.bind_title(snapshot, pane.window, CANONICAL_TITLE)
    assert (bound.thread_id, bound.mode) == (THREAD_ID, "standalone")


def test_uses_tui_default_home_when_direct_observation_had_none(pane, monkeypatch):
    view = replace(pane.window, codex_home=None)
    monkeypatch.setattr(codex_tui_state, "CODEX_DEFAULT_HOME", f"~/{pane.writer.codex_home.name}")
    pane.pids[WINDOW_PID].environ = lambda: {"HOME": str(pane.writer.codex_home.parent)}
    observed = codex_tui_state.bind_title(pane.snapshot, view, CANONICAL_TITLE)
    assert (observed.thread_id, observed.codex_home) == (THREAD_ID, pane.writer.codex_home)


def test_rejects_different_default_or_unverified_explicit_codex_home(pane):
    view = replace(pane.window, codex_home=None)
    pane.pids[WINDOW_PID].environ = lambda: {"HOME": str(pane.writer.codex_home)}
    assert codex_tui_state.bind_title(pane.snapshot, view, CANONICAL_TITLE) == view
    pane.pids[WINDOW_PID].environ = lambda: {"CODEX_HOME": "/another/account"}
    assert codex_tui_state.bind_title(pane.snapshot, view, CANONICAL_TITLE) == view


def test_rejects_daemon_without_the_same_homes_local_listener(pane):
    pane.pids[DAEMON_PID].net_connections = lambda kind: []
    assert codex_tui_state.bind_title(pane.snapshot, pane.window, CANONICAL_TITLE) == pane.window


def test_does_not_query_a_socket_not_bound_by_the_verified_tmux_pid(pane):
    pane.pids[TMUX_PID].net_connections = lambda kind: []
    assert codex_tui_state.bind(pane.snapshot).windows == (pane.window,)
    assert not pane.run.called


def test_rejects_duplicate_exact_thread_id_in_another_home(pane, tmp_path):
    duplicate = replace(pane.writer, codex_home=tmp_path, pid=DAEMON_PID + 20)
    snapshot = replace(pane.snapshot, targets={THREAD_ID: (pane.writer, duplicate)})
    assert codex_tui_state.bind_title(snapshot, pane.window, CANONICAL_TITLE) == pane.window


def test_rejects_linked_socket_before_querying_tmux(pane):
    path_to_link = pane.path.with_name("link.sock")
    path_to_link.symlink_to(pane.path)
    pane.pids[WINDOW_PID].environ = lambda: {"TMUX": f"{path_to_link},{TMUX_PID},0", "TMUX_PANE": "%7"}
    assert codex_tui_state.bind(pane.snapshot).windows == (pane.window,)
    assert not pane.run.called


def test_rejects_writer_replaced_by_link_even_to_same_inode(pane):
    original = pane.lock.path
    relocated = original.with_name("renamed-lock")
    original.rename(relocated)
    original.symlink_to(relocated)
    assert codex_tui_state.bind_title(pane.snapshot, pane.window, CANONICAL_TITLE) == pane.window


def test_rejects_same_name_lock_held_in_a_different_home(pane, tmp_path):
    other_home = make_codex_home(tmp_path / "unrelated", linked=False)
    wrong = other_home / WRITER_LOCK_DIR / pane.lock.path.name
    wrong.touch()
    info = wrong.stat()
    pane.held_locks[DAEMON_PID] = (replace(pane.lock, path=wrong, device=info.st_dev, inode=info.st_ino),)

    assert codex_tui_state.bind_title(pane.snapshot, pane.window, CANONICAL_TITLE) == pane.window
