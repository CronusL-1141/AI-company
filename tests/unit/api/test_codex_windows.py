from __future__ import annotations

import os
import re
import select
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from aiteam.api import codex_windows

pytestmark = pytest.mark.skipif(sys.platform not in {"darwin", "linux"}, reason="needs native writer-lock visibility")

_THREAD = "20b0b354-d7b5-474f-9855-d9572109b107"
_STALE = "5d390c60-596d-4389-bffe-490296b83be4"

_WRITER = """
import fcntl
import sys
from contextlib import ExitStack
from pathlib import Path

with ExitStack() as stack:
    writer = stack.enter_context(Path(sys.argv[1]).open("w"))
    stale = stack.enter_context(Path(sys.argv[2]).open("w"))
    for queue in sys.argv[4:]:
        stack.enter_context(Path(queue).open("a"))
    fcntl.flock(writer, fcntl.LOCK_EX)
    fcntl.flock(stale, fcntl.LOCK_EX)
    if sys.argv[3] == "release":
        fcntl.flock(stale, fcntl.LOCK_UN)
    print("ready", flush=True)
    sys.stdin.read()
"""


@contextmanager
def _writer(home: Path, cwd: Path, sqlite_home: str, *, two_live_locks: bool = False,
            explicit_home: bool = True, queue_files: tuple[Path, ...] = ()):
    folder = home / "thread-writer-locks"
    mode = "hold" if two_live_locks else "release"
    env = {"HOME": str(home), "CODEX_SQLITE_HOME": sqlite_home}
    if explicit_home:
        env["CODEX_HOME"] = str(home)
    with subprocess.Popen(
        [sys.executable, "-c", _WRITER, folder / f"{_THREAD}.lock", folder / f"{_STALE}.lock", mode, *queue_files],
        env=env,
        cwd=cwd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            assert process.stdout.readline() == "ready\n"
            yield process.pid
        finally:
            process.stdin.close()


def _inspect_fixture(monkeypatch, pid: int, *arguments: str):
    # Restrict discovery to our fixture and supply its Codex invocation. The
    # locks, UID, cwd, launch identity and environment come from the subprocess.
    monkeypatch.setattr(codex_windows, "_cached", None)
    monkeypatch.setattr(codex_windows, "_codex_processes", lambda: iter([psutil.Process(pid)]))
    executable_name = Path(psutil.Process(pid).exe()).name
    monkeypatch.setattr(codex_windows, "_CODEX_NATIVE_NAME", re.compile(re.escape(executable_name)))
    monkeypatch.setattr(psutil.Process, "cmdline", lambda process: [process.exe(), *arguments])


def test_open_without_hooks_in_a_custom_home_sharing_locks(tmp_path, monkeypatch):
    # Given a fresh standalone window in a custom home sharing a physical lock directory.
    lock_folder = tmp_path / "shared-home" / "thread-writer-locks"
    account = tmp_path / "configured-home"
    sqlite_home = tmp_path / "separate-sqlite"
    cwd = tmp_path / "project"
    for directory in (lock_folder, account, sqlite_home, cwd):
        directory.mkdir(parents=True)
    (account / lock_folder.name).symlink_to(lock_folder, target_is_directory=True)

    with _writer(account, tmp_path, str(sqlite_home)) as pid:
        _inspect_fixture(monkeypatch, pid, "--no-daemon", "--cd", "project")

        # When discovering windows, report the opened thread before an Activity row exists.
        result = codex_windows.discover(refresh=True)
        [target] = result.targets[_THREAD]
        assert result.complete
        assert target.kind == "standalone"
        assert target.window_unambiguous
        assert target.pid == pid
        assert target.executable == Path(psutil.Process(pid).exe())
        assert isinstance(target.process_start_token, float)
        assert target.cwd == cwd.resolve()
        assert target.codex_home == account.resolve()
        assert target.sqlite_home == sqlite_home.resolve()
        assert target.routing_known
        # Then the stale descriptor, even previously locked, gives no live target.
        assert _STALE not in result.targets

    monkeypatch.setattr(codex_windows, "_codex_processes", lambda: iter(()))
    # Closing the window leaves the fixtures' lock files but no held lock.
    assert (lock_folder / f"{_THREAD}.lock").is_file()
    assert not codex_windows.discover(refresh=True).targets


def test_relative_directories_follow_the_launch_and_project_not_the_api(tmp_path, monkeypatch):
    account = tmp_path / "home with spaces"
    state = tmp_path / "project" / "state"
    (account / "thread-writer-locks").mkdir(parents=True)
    state.mkdir(parents=True)
    with _writer(account, tmp_path, "state") as pid:
        _inspect_fixture(monkeypatch, pid, "--no-daemon", "-C", "project")
        monkeypatch.setattr(psutil.Process, "environ", lambda _: {
            "CODEX_HOME": "home with spaces", "CODEX_SQLITE_HOME": "state",
        })
        [target] = codex_windows.discover(refresh=True).targets[_THREAD]
    assert target.routing_known
    assert (target.codex_home, target.sqlite_home) == (account.resolve(), state.resolve())


@pytest.mark.parametrize(
    ("arguments", "expected_kind"),
    [(("--no-daemon",), "standalone"), (("app-server", "--managed-daemon"), "daemon")],
    ids=["standalone", "daemon"],
)
def test_two_locks_on_one_host_do_not_prove_two_windows(tmp_path, monkeypatch, arguments, expected_kind):
    (tmp_path / "thread-writer-locks").mkdir()
    with _writer(tmp_path, tmp_path, "", two_live_locks=True) as pid:
        _inspect_fixture(monkeypatch, pid, *arguments)

        result = codex_windows.discover(refresh=True)
        assert result.complete
        assert set(result.targets) == {_THREAD, _STALE}
        for (target,) in result.targets.values():
            assert target.pid == pid
            assert target.kind == expected_kind
            assert not target.window_unambiguous
            assert target.cwd == (tmp_path.resolve() if expected_kind == "standalone" else None)


def test_environment_access_denied_still_preserves_window_presence(tmp_path, monkeypatch):
    (tmp_path / "thread-writer-locks").mkdir()
    with _writer(tmp_path, tmp_path, "") as pid:
        _inspect_fixture(monkeypatch, pid, "--no-daemon")

        def deny_environment(process):
            raise psutil.AccessDenied(process.pid)

        monkeypatch.setattr(psutil.Process, "environ", deny_environment)
        [target] = codex_windows.discover(refresh=True).targets[_THREAD]

    assert target.window_unambiguous
    assert target.cwd == tmp_path.resolve()
    assert target.codex_home is None
    assert target.sqlite_home is None
    assert not target.routing_known



def test_headless_writer_does_not_give_a_window_or_read_environment(tmp_path, monkeypatch):
    (tmp_path / "thread-writer-locks").mkdir()
    with _writer(tmp_path, tmp_path, "") as pid:
        _inspect_fixture(monkeypatch, pid, "-c", "model=fixture", "exec")

        def unexpected_environment(process):
            pytest.fail("headless process environment was read")

        monkeypatch.setattr(psutil.Process, "environ", unexpected_environment)
        snapshot = codex_windows.discover(refresh=True)

    assert snapshot.complete
    assert not snapshot.targets

@pytest.mark.parametrize(
    ("overrides", "routing_known"),
    [
        (("-c", "model=fixture"), True),
        (("-c", 'sqlite_home="/fixture/sqlite"'), False),
        (('--config=sqlite_home="/fixture/sqlite"',), False),
        (("--profile", "fixture"), False),
        (("--profile-v2=fixture",), False),
    ],
    ids=["model", "sqlite-home", "sqlite-home-long-flag", "profile", "profile-v2"],
)
def test_queue_routing_accounts_for_launch_only_overrides(tmp_path, monkeypatch, overrides, routing_known):
    (tmp_path / "thread-writer-locks").mkdir()
    with _writer(tmp_path, tmp_path, "") as pid:
        _inspect_fixture(monkeypatch, pid, "--no-daemon", *overrides)
        [target] = codex_windows.discover(refresh=True).targets[_THREAD]

    assert target.window_unambiguous
    assert target.codex_home == tmp_path.resolve()
    assert target.routing_known is routing_known

@pytest.mark.parametrize("queues", [0, 1, 2], ids=["no-queue", "default-queue", "multiple-queues"])
def test_default_home_requires_unique_open_queue_evidence(tmp_path, monkeypatch, queues):
    import pwd
    from types import SimpleNamespace

    default_home = tmp_path / ".codex"
    (default_home / "thread-writer-locks").mkdir(parents=True)
    another_home = tmp_path / "another"
    another_home.mkdir()
    available_queues = (default_home / "queue_1.sqlite", another_home / "queue_1.sqlite")
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: SimpleNamespace(pw_dir=str(tmp_path)))
    with _writer(default_home, tmp_path, "", explicit_home=False, queue_files=available_queues[:queues]) as pid:
        _inspect_fixture(monkeypatch, pid, "--no-daemon")
        [target] = codex_windows.discover(refresh=True).targets[_THREAD]

    assert target.window_unambiguous
    assert target.codex_home == (default_home.resolve() if queues == 1 else None)
    assert target.routing_known

@contextmanager
def _terminal_client(home: Path, *, launch_id: str = "", writers: int = 0,
                     cwd: Path | None = None, open_files: tuple[Path, ...] = ()):
    import pty

    command = [sys.executable, "-c", 'import sys; print("ready", flush=True); sys.stdin.read()']
    if writers:
        lock_folder = home / "thread-writer-locks"
        lock_folder.mkdir(exist_ok=True)
        state = "hold" if writers == 2 else "release"
        command = [
            sys.executable, "-c", _WRITER, lock_folder / f"{_THREAD}.lock", lock_folder / f"{_STALE}.lock",
            state, *open_files,
        ]
    master, slave = pty.openpty()
    try:
        with subprocess.Popen(
            command,
            env={"HOME": str(home), "CODEX_HOME": str(home), "AITEAM_LAUNCH_ID": launch_id},
            cwd=cwd or home, stdin=slave, stdout=slave, start_new_session=True,
        ) as process:
            try:
                assert select.select([master], [], [], 5)[0]
                assert b"ready" in os.read(master, 256)
                yield process.pid
            finally:
                process.terminate()
    finally:
        os.close(master)
        os.close(slave)


@pytest.mark.parametrize(("bundle", "expected"), [
    ("Orca Agents.app", "orca"),
    ("Orca.app", "orca"),
    ("Unrelated Orca Agents.app", "terminal"),
])
def test_launch_source_of_a_daemon_host_terminal(tmp_path, monkeypatch, bundle, expected):
    # Given a PTY beneath the real Orca 1.4.293 application layout.
    executable = (tmp_path / "Library/Application Support/orca/daemon-host/macos"
                  / "terminal-host-f55af87d6074a6ba/app.noindex" / bundle / "Contents/MacOS/Orca Agents")
    parent = SimpleNamespace(exe=lambda: str(executable), uids=lambda: SimpleNamespace(real=os.getuid()),
                             parent=lambda: None)
    with _terminal_client(tmp_path) as pid:
        _inspect_fixture(monkeypatch, pid, "--no-daemon")
        monkeypatch.setattr(psutil.Process, "parent", lambda process: parent)
        # When the native process is classified, the entire bundle component must match.
        [window] = codex_windows.discover(refresh=True).windows
        assert window.launch_source == expected


def test_terminal_client_is_visible_without_a_writer_or_controlling_terminal(tmp_path, monkeypatch):
    # Given a TUI attached to a PTY without a controlling terminal or an embedded writer.
    with _terminal_client(tmp_path) as pid:
        _inspect_fixture(monkeypatch, pid, "resume", "--last")
        assert psutil.Process(pid).terminal() is None

        # When discovering, list the window but leave the current thread unresolved.
        snapshot = codex_windows.discover(refresh=True)
        (window,) = snapshot.windows
        assert snapshot.complete
        assert not snapshot.targets
        assert window.pid == pid
        assert window.thread_id is None
        assert window.cwd == tmp_path.resolve()
        assert window.cwd_kind == "launch"
        assert window.codex_home == tmp_path.resolve()
        assert window.mode == "unknown"
        assert codex_windows.discover(refresh=True).windows[0].window_id == window.window_id

    monkeypatch.setattr(codex_windows, "_codex_processes", lambda: iter(()))
    assert not codex_windows.discover(refresh=True).windows


@pytest.mark.parametrize("command", ["app-server", "exec", "review", "queue", "--help"])
def test_tty_does_not_turn_a_noninteractive_command_into_a_window(tmp_path, monkeypatch, command):
    with _terminal_client(tmp_path) as pid:
        _inspect_fixture(monkeypatch, pid, "-c", "model=fixture", command)
        snapshot = codex_windows.discover(refresh=True)

    assert snapshot.complete
    assert not snapshot.windows

@pytest.mark.parametrize("launch_id", [_THREAD, "not-a-uuid"], ids=["valid", "invalid"])
def test_terminal_launch_identity_does_not_follow_resumed_thread(tmp_path, monkeypatch, launch_id):
    with _terminal_client(tmp_path, launch_id=launch_id, writers=2) as pid:
        _inspect_fixture(monkeypatch, pid, "resume", _STALE, "--no-daemon")
        before = codex_windows.discover(refresh=True)
        (window,) = before.windows

        assert set(before.targets) == {_THREAD, _STALE}
        assert window.mode == "standalone"
        assert window.thread_id is None
        assert window.launch_id == (_THREAD if launch_id == _THREAD else None)
        assert codex_windows.discover(refresh=True).windows == before.windows

def test_standalone_window_has_its_own_unique_writer_thread(tmp_path, monkeypatch):
    with _terminal_client(tmp_path, writers=1) as pid:
        _inspect_fixture(monkeypatch, pid, "--no-daemon")
        snapshot = codex_windows.discover(refresh=True)
        (window,) = snapshot.windows
        assert snapshot.complete
        assert window.pid == pid
        assert window.mode == "standalone"
        assert window.thread_id == _THREAD
        assert window.cwd_kind == "launch"
        assert window.reason == "thread-cwd-unverified"

def test_tui_still_appears_when_writer_inspection_is_denied(tmp_path, monkeypatch):
    def denied_lock_inspection(pid):
        raise PermissionError(pid)

    with _terminal_client(tmp_path) as pid:
        _inspect_fixture(monkeypatch, pid, "--no-daemon")
        monkeypatch.setattr(codex_windows, "writer_locks", denied_lock_inspection)
        snapshot = codex_windows.discover(refresh=True)

    assert not snapshot.complete
    assert snapshot.diagnostics == ("writer-inspection-unavailable",)
    assert not snapshot.targets
    (window,) = snapshot.windows
    assert window.thread_id is None
