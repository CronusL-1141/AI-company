"""scripts/uninstall.py keeps user data, removes the right package and stops only our API.

Home is a temporary directory. No real process is ever signalled: the module's
subprocess is replaced by a recorder that answers like the real tools, and the
autostart helpers that find and stop the API are stubbed.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import socket
import sqlite3
import struct
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from testlib import use_home

from aiteam.mcp import _autostart, _listeners

_REAL_LISTENER_PIDS = _autostart._listener_pids  # before the api fixture stubs it

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "uninstall.py"


class FakeSubprocess:
    """Answers lsof, kill, taskkill, powershell and pip like the real tools, and runs none of them."""

    def __init__(self, port_pids: str = ""):
        self.calls: list[list[str]] = []
        self.installed = {"ai-team-os": "1.15.0"}
        self.sticky = False  # pip reports success but the distribution stays (e.g. a second copy)
        self.port_pids = port_pids

    def run(self, args, **_kwargs):
        args = [str(arg) for arg in args]
        self.calls.append(args)
        if args[0] == "lsof" or args[0] == "powershell":
            return SimpleNamespace(returncode=0, stdout=self.port_pids, stderr="")
        if args[0] in ("kill", "taskkill"):
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if args[0] == sys.executable and args[1] == "-c":  # importlib.metadata probe
            version = self.installed.get(args[-1])
            return SimpleNamespace(returncode=0 if version else 1, stdout=f"{version or ''}\n", stderr="")
        if args[0] == sys.executable and args[1:4] == ["-m", "pip", "uninstall"]:
            name = args[4]
            if name not in self.installed:
                # Real pip exits 0 when asked to remove something that is not installed.
                return SimpleNamespace(returncode=0, stdout="",
                                       stderr=f"WARNING: Skipping {name} as it is not installed.")
            if not self.sticky:
                del self.installed[name]
            return SimpleNamespace(returncode=0, stdout=f"Successfully uninstalled {name}", stderr="")
        raise AssertionError(f"unexpected command: {args}")

    def signalled(self) -> list[list[str]]:
        return [call for call in self.calls if call[0] in ("kill", "taskkill")]


@pytest.fixture()
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    use_home(monkeypatch, home)
    # Blank reads as unset; set (not deleted) so --config-dir's change is undone after the test.
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "")
    monkeypatch.setenv("AITEAM_DIAGNOSTICS_ENABLED", "0")
    monkeypatch.delenv("AITEAM_API_URL", raising=False)
    return home


@pytest.fixture()
def fake(monkeypatch):
    return FakeSubprocess()


@pytest.fixture()
def api(monkeypatch):
    """Stub the autostart's listener discovery, identity check and termination."""
    state = SimpleNamespace(listeners={}, ours=set(), terminated=[], port_file=8000)

    def pin(pid, listeners):
        return [SimpleNamespace(pid=pid, is_running=lambda: True)] if pid in state.ours else None

    def terminate(family, *, reason, port=None):
        state.terminated.append(([member.pid for member in family], reason, port))
        state.listeners.pop(port, None)

    monkeypatch.setattr(_autostart, "_listener_pids", lambda port: set(state.listeners.get(port, ())))
    monkeypatch.setattr(_autostart, "_pin_api_family", pin)
    monkeypatch.setattr(_autostart, "_pid_is_aiteam_api", lambda pid: pid in state.ours)
    monkeypatch.setattr(_autostart, "_terminate_api_family", terminate)
    monkeypatch.setattr(_autostart, "_get_api_port", lambda: state.port_file)
    return state


@pytest.fixture()
def uninstall(home, fake, api, monkeypatch):
    spec = importlib.util.spec_from_file_location("uninstall_script_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "subprocess", fake)
    return module


def _run(module, monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["uninstall.py", *argv])
    module.main()


@contextlib.contextmanager
def _db(path: Path):
    """A connection committed and closed on exit: Windows deletes no folder with an open file in it."""
    with contextlib.closing(sqlite3.connect(path)) as db, db:
        yield db


def _seed_data(home: Path) -> Path:
    data = home / ".claude" / "data" / "ai-team-os"
    data.mkdir(parents=True)
    with _db(data / "aiteam.db") as db:
        db.execute("create table marker (v text)")
        db.execute("insert into marker values ('keep me')")
    return data


# (a) data directory ------------------------------------------------------------

@pytest.mark.parametrize("argv", [(), ("--keep-data",)], ids=["default", "keep-data"])
def test_data_directory_survives_unless_purge_is_asked(uninstall, home, monkeypatch, capsys, argv):
    data = _seed_data(home)
    (home / ".claude" / "hooks" / "ai-team-os").mkdir(parents=True)
    _run(uninstall, monkeypatch, *argv)
    with _db(data / "aiteam.db") as db:
        assert db.execute("select v from marker").fetchone() == ("keep me",)
    assert not (home / ".claude" / "hooks" / "ai-team-os").exists(), "the install surface still goes"
    assert "--purge-data" in capsys.readouterr().out


def _answer(monkeypatch, reply: str | None) -> list[str]:
    """Stand in for the user at the confirmation prompt (None: no input at all); records the prompts."""
    prompts: list[str] = []

    def ask(prompt: str = "") -> str:
        prompts.append(prompt)
        if reply is None:
            raise EOFError
        return reply

    monkeypatch.setattr("builtins.input", ask)
    return prompts


def test_purge_data_shows_what_it_deletes_and_deletes_on_confirmation(uninstall, home, monkeypatch, capsys):
    data = _seed_data(home)
    with _db(data / "aiteam.db") as db:
        db.execute("PRAGMA user_version = 7")
    prompts = _answer(monkeypatch, "delete")
    _run(uninstall, monkeypatch, "--purge-data")
    out = capsys.readouterr().out
    assert f"[PURGE]  {data} (legacy)" in out
    assert "bytes in all; aiteam.db user_version 7" in out
    assert len(prompts) == 1
    assert out.index("user_version 7") < out.index("[STEP 1]"), "asked before anything is removed"
    assert not data.exists()


@pytest.mark.parametrize("reply", ["", "yes", None], ids=["empty", "anything-else", "no-input"])
def test_purge_data_without_confirmation_keeps_everything(uninstall, home, monkeypatch, capsys, reply):
    data = _seed_data(home)
    state = _seed_audit_state(home / ".local" / "state")
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    _answer(monkeypatch, reply)
    _run(uninstall, monkeypatch, "--purge-data")
    with _db(data / "aiteam.db") as db:
        assert db.execute("select v from marker").fetchone() == ("keep me",)
    assert state.exists()
    assert "Not confirmed" in capsys.readouterr().out


def test_purge_data_deletes_the_resolved_directory_and_the_migration_link(uninstall, home, monkeypatch):
    """After a migration the data is in the neutral directory; the old place is a link to it."""
    data = _seed_data(home)
    canonical = home / ".aiteam"
    data.rename(canonical)
    data.symlink_to(canonical, target_is_directory=True)
    _answer(monkeypatch, "delete")
    _run(uninstall, monkeypatch, "--purge-data")
    assert not canonical.exists() and not data.is_symlink() and not data.exists()


def test_purge_data_refuses_two_databases(uninstall, home, monkeypatch, capsys):
    data = _seed_data(home)
    (home / ".aiteam").mkdir()
    with _db(home / ".aiteam" / "aiteam.db") as db:
        db.execute("create table other (v text)")
    prompts = _answer(monkeypatch, "delete")
    _run(uninstall, monkeypatch, "--purge-data")
    assert prompts == [] and "Two databases" in capsys.readouterr().out
    assert (data / "aiteam.db").exists() and (home / ".aiteam" / "aiteam.db").exists()


def test_purge_data_refuses_a_directory_that_holds_no_os_database(uninstall, home, monkeypatch, capsys):
    """AITEAM_DATA_DIR pointed at the user's own folder: confirmed or not, nothing in it is deleted."""
    thesis = home / "Documents" / "thesis"
    thesis.mkdir(parents=True)
    (thesis / "chapter1.md").write_text("draft\n", encoding="utf-8")
    monkeypatch.setenv("AITEAM_DATA_DIR", str(thesis))
    prompts = _answer(monkeypatch, "delete")
    _run(uninstall, monkeypatch, "--purge-data")
    out = capsys.readouterr().out
    assert prompts == [] and "not an OS data directory" in out
    assert (thesis / "chapter1.md").read_text(encoding="utf-8") == "draft\n"


def test_the_surface_of_the_configured_folder_goes_and_the_default_one_stays(uninstall, home, monkeypatch):
    profile = home / "profiles" / "one"
    command = '"/py" "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/hooks/ai-team-os/send_event.py" Stop'
    for config in (home / ".claude", profile):
        (config / "hooks" / "ai-team-os").mkdir(parents=True)
        (config / "settings.json").write_text(json.dumps({"hooks": {"Stop": [{"hooks": [
            {"type": "command", "command": command},
        ]}]}}))
    (profile / ".claude.json").write_text(json.dumps({"mcpServers": {"ai-team-os": {}, "other": {}}}))
    (home / ".claude.json").write_text(json.dumps({"mcpServers": {"ai-team-os": {}}}))
    _run(uninstall, monkeypatch, "--config-dir", str(profile))
    assert not (profile / "hooks" / "ai-team-os").exists()
    assert "hooks" not in json.loads((profile / "settings.json").read_text())
    assert json.loads((profile / ".claude.json").read_text())["mcpServers"] == {"other": {}}
    assert (home / ".claude" / "hooks" / "ai-team-os").is_dir()
    assert json.loads((home / ".claude.json").read_text())["mcpServers"] == {"ai-team-os": {}}


def test_purge_and_keep_cannot_be_combined(uninstall, home, monkeypatch):
    data = _seed_data(home)
    with pytest.raises(SystemExit):
        _run(uninstall, monkeypatch, "--purge-data", "--keep-data")
    assert (data / "aiteam.db").exists()


# (b) pip package ---------------------------------------------------------------

def test_pip_removes_the_distribution_and_checks_it_is_gone(uninstall, fake, capsys):
    uninstall.pip_uninstall(dry_run=False)
    assert [sys.executable, "-m", "pip", "uninstall", "ai-team-os", "-y"] in fake.calls
    assert "ai-team-os" not in fake.installed
    assert "[OK]     ai-team-os uninstalled" in capsys.readouterr().out


def test_pip_success_is_not_claimed_while_the_package_remains(uninstall, fake, capsys):
    fake.sticky = True
    uninstall.pip_uninstall(dry_run=False)
    out = capsys.readouterr().out
    assert "[WARN]" in out and "still installed" in out and "[OK]" not in out


# (c) stopping the API ------------------------------------------------------------

@pytest.mark.parametrize("platform", ["darwin", "win32"])
def test_only_a_verified_listener_is_stopped_through_the_graceful_path(
        uninstall, fake, api, monkeypatch, capsys, platform):
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setenv("AITEAM_API_URL", "http://127.0.0.1:18999")
    api.listeners[18999] = {4242}
    api.ours.add(4242)
    fake.port_pids = "4242\n5151\n"  # what lsof -ti / PowerShell would list: listener plus a client
    uninstall.kill_api_process(dry_run=False)
    # _terminate_api_family sends SIGTERM and escalates to SIGKILL only after the grace period.
    assert api.terminated == [([4242], "uninstall", 18999)]
    assert fake.signalled() == []
    assert "[OK]     API stopped" in capsys.readouterr().out


@pytest.mark.parametrize("platform", ["darwin", "win32"])
def test_a_listener_that_is_not_our_api_is_left_running(uninstall, fake, api, monkeypatch, capsys, platform):
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setenv("AITEAM_API_URL", "http://127.0.0.1:18999")
    api.listeners[18999] = {5151}
    fake.port_pids = "5151\n"
    uninstall.kill_api_process(dry_run=False)
    assert api.terminated == [] and fake.signalled() == []
    assert "not a verifiable AI Team OS API; left running" in capsys.readouterr().out


@pytest.mark.parametrize("stage", ["lookup", "recheck"])
def test_listeners_that_cannot_all_be_seen_stop_nothing(uninstall, fake, api, monkeypatch, capsys, stage):
    """A lookup that cannot see every holder, at first or right before the
    signal, stops the uninstall from signalling anything and says why."""
    monkeypatch.setenv("AITEAM_API_URL", "http://127.0.0.1:18999")
    api.ours.add(4242)
    answers = [{4242}] if stage == "recheck" else []

    def lookup(port):
        if answers:
            return answers.pop()
        raise _autostart.UnverifiedListenersError(port, "a listening socket has no holder this user can inspect")

    monkeypatch.setattr(_autostart, "_listener_pids", lookup)
    uninstall.kill_api_process(dry_run=False)
    out = capsys.readouterr().out
    assert api.terminated == [] and fake.signalled() == []
    assert "no holder this user can inspect" in out or "listeners_unverified" in out
    assert "nothing stopped" in out


@pytest.mark.parametrize("stage", ["lookup", "recheck", "after_stop"])
def test_purge_aborts_while_the_api_may_still_run(uninstall, home, fake, api, monkeypatch, capsys, stage):
    """--purge-data deletes nothing while the port's listeners could not all be
    verified, before or after the stop: the API may still be using the data."""
    data = _seed_data(home)
    _answer(monkeypatch, "delete")
    api.listeners[8000] = {4242}
    api.ours.add(4242)
    answers = {"lookup": [], "recheck": [{4242}], "after_stop": [{4242}, {4242}]}[stage]

    def lookup(port):
        if answers:
            return answers.pop(0)
        raise _autostart.UnverifiedListenersError(port, "a listening socket has no holder this user can inspect")

    monkeypatch.setattr(_autostart, "_listener_pids", lookup)
    with pytest.raises(SystemExit) as exited:
        _run(uninstall, monkeypatch, "--purge-data")
    assert exited.value.code not in (0, None)
    with _db(data / "aiteam.db") as db:
        assert db.execute("select v from marker").fetchone() == ("keep me",)
    assert "Stop the API" in capsys.readouterr().out


@pytest.mark.parametrize("case", ["api_stopped_port_still_held", "owner_unverifiable"])
def test_purge_requires_a_port_known_to_be_free(uninstall, home, fake, api, monkeypatch, capsys, case):
    """The data directory goes only once the API port is known to have no
    listener at all: our API stopped but another process still listens, or a
    visible listener nobody can vouch for, both keep the data."""
    data = _seed_data(home)
    _answer(monkeypatch, "delete")
    if case == "api_stopped_port_still_held":
        api.listeners[8000] = {4242}
        api.ours.add(4242)

        def terminate(family, *, reason, port=None):
            api.terminated.append(([member.pid for member in family], reason, port))
            api.listeners[port] = {5151}  # the API is gone; something else took the port

        monkeypatch.setattr(_autostart, "_terminate_api_family", terminate)
    else:
        api.listeners[8000] = {5151}
    with pytest.raises(SystemExit) as exited:
        _run(uninstall, monkeypatch, "--purge-data")
    assert exited.value.code == 1
    with _db(data / "aiteam.db") as db:
        assert db.execute("select v from marker").fetchone() == ("keep me",)
    out = capsys.readouterr().out
    assert "5151" in out[out.index("[ABORT]"):]


@pytest.mark.parametrize("failure", [
    subprocess.TimeoutExpired(["lsof"], 3),
    Mock(returncode=0, stdout="", stderr="lsof: can't read process 222\n"),
], ids=["timeout", "read_errors_found_nothing"])
def test_lsof_that_cannot_answer_stops_the_purge_at_the_final_gate(
        uninstall, home, fake, api, monkeypatch, capsys, failure):
    """macOS without root asks lsof; one that times out, or exits 0 having
    failed to read processes and found nothing, shows no free port, so the
    data stays even though the first lookup found nothing."""
    data = _seed_data(home)
    _answer(monkeypatch, "delete")
    monkeypatch.setattr(_autostart, "_listener_pids", _REAL_LISTENER_PIDS)
    monkeypatch.setattr(_listeners.sys, "platform", "darwin")
    monkeypatch.setattr(_autostart.psutil, "net_connections", Mock(side_effect=_autostart.psutil.AccessDenied))
    answers = [Mock(returncode=1, stdout="", stderr=""), failure]
    monkeypatch.setattr(_listeners.subprocess, "run", Mock(side_effect=answers))
    with pytest.raises(SystemExit) as exited:
        _run(uninstall, monkeypatch, "--purge-data")
    assert exited.value.code == 1
    with _db(data / "aiteam.db") as db:
        assert db.execute("select v from marker").fetchone() == ("keep me",)
    out = capsys.readouterr().out
    assert "No process listening" in out and "lsof" in out[out.index("[ABORT]"):]


def test_early_abort_names_the_listeners_it_saw(uninstall, home, fake, api, monkeypatch, capsys):
    data = _seed_data(home)
    _answer(monkeypatch, "delete")
    monkeypatch.setattr(_autostart, "_listener_pids", Mock(side_effect=_autostart.UnverifiedListenersError(
        8000, "a listening socket has no holder this user can inspect", {4242, 5151})))
    with pytest.raises(SystemExit):
        _run(uninstall, monkeypatch, "--purge-data")
    assert data.exists()
    abort = capsys.readouterr().out.split("[ABORT]", 1)[1]
    assert "4242" in abort and "5151" in abort


def _tcp_row(port: int, inode: int) -> str:
    """A LISTEN row of /proc/net/tcp on 127.0.0.1 as this host's kernel prints it."""
    (word,) = struct.unpack("=I", socket.inet_aton("127.0.0.1"))
    return f"   0: {word:08X}:{port:04X} 00000000:0000 0A 00000000:00000000 00:00000000 00000000 1000 0 {inode} 1"


@pytest.mark.skipif(os.name == "nt", reason="stands in Linux /proc (socket links, uids)")
def test_final_gate_names_the_listener_seen_before_a_deadline(uninstall, home, fake, api, monkeypatch,
                                                              tmp_path, capsys):
    """Linux: the gate's lookup finds PID 4242 on the port, then runs past its
    deadline re-reading the TCP tables; the abort still names 4242."""
    data = _seed_data(home)
    _answer(monkeypatch, "delete")
    proc = tmp_path / "proc"
    (proc / "net").mkdir(parents=True)
    (proc / "net" / "tcp").write_text("header\n" + _tcp_row(8000, 11) + "\n")
    (proc / "4242" / "fd").mkdir(parents=True)
    (proc / "4242" / "status").write_text(f"State:\tS\nPPid:\t1\nUid:\t{os.getuid()}\t{os.getuid()}\t0\t0\n")
    (proc / "4242" / "fd" / "3").symlink_to("socket:[11]")
    monkeypatch.setattr(_listeners, "_PROC", str(proc))
    monkeypatch.setattr(_listeners.sys, "platform", "linux")
    monkeypatch.setattr(_autostart, "_listener_pids", _REAL_LISTENER_PIDS)
    now = [0.0]
    reads = []
    read_rows = _listeners._table_rows

    def table_rows(path):
        reads.append(path)
        if len(reads) == 7:  # the gate's re-read of the IPv4 table (the stop step read 4 tables)
            now[0] += _listeners._LOOKUP_SECONDS + 1
        return read_rows(path)

    monkeypatch.setattr(_listeners, "_monotonic", lambda: now[0])
    monkeypatch.setattr(_listeners, "_table_rows", table_rows)
    with pytest.raises(SystemExit) as exited:
        _run(uninstall, monkeypatch, "--purge-data")
    assert exited.value.code == 1
    assert data.exists()
    abort = capsys.readouterr().out.split("[ABORT]", 1)[1]
    assert "time budget" in abort and "4242" in abort


def test_dry_run_names_the_api_without_stopping_it(uninstall, fake, api, monkeypatch, capsys):
    monkeypatch.setenv("AITEAM_API_URL", "http://127.0.0.1:18999")
    api.listeners[18999] = {4242}
    api.ours.add(4242)
    fake.port_pids = "4242\n"
    uninstall.kill_api_process(dry_run=True)
    assert api.terminated == [] and fake.signalled() == []
    assert "[STOP]   AI Team OS API PID 4242 on port 18999" in capsys.readouterr().out


@pytest.mark.parametrize(("url", "port_file", "expected"), [
    (None, 8000, 8000),
    (None, 8123, 8123),  # the autostart moved to a free port and wrote it down
    ("http://127.0.0.1:18999", 8123, 18999),
    ("http://localhost:18998/", 8000, 18998),
    ("http://api.example.invalid:8000", 8000, None),  # remote: nothing local to stop
])
def test_the_port_follows_the_configuration(uninstall, fake, api, monkeypatch, url, port_file, expected):
    if url:
        monkeypatch.setenv("AITEAM_API_URL", url)
    api.port_file = port_file
    looked_up = []
    monkeypatch.setattr(_autostart, "_listener_pids", lambda port: looked_up.append(port) or set())
    fake.port_pids = "4242\n"
    uninstall.kill_api_process(dry_run=False)
    assert looked_up == ([expected] if expected else [])
    assert fake.signalled() == []


def _seed_audit_state(root: Path) -> Path:
    state = root / "ai-team-os"
    for host in ("cc", "codex"):
        (state / host).mkdir(parents=True)
        (state / host / "unread-invocations.jsonl").write_text('{"event":"started"}\n')
    return state


@pytest.mark.parametrize("xdg", [False, True], ids=["default-state-dir", "xdg-state-home"])
def test_purge_data_also_deletes_the_unread_audit_state(uninstall, home, tmp_path, monkeypatch, xdg):
    if xdg:
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
        state = _seed_audit_state(tmp_path / "xdg-state")
    else:
        monkeypatch.delenv("XDG_STATE_HOME", raising=False)
        state = _seed_audit_state(home / ".local" / "state")
    _seed_data(home)
    _answer(monkeypatch, "delete")
    _run(uninstall, monkeypatch, "--purge-data")
    assert not state.exists()


def test_audit_state_is_kept_and_named_without_purge(uninstall, home, monkeypatch, capsys):
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    state = _seed_audit_state(home / ".local" / "state")
    data = _seed_data(home)
    prompts = _answer(monkeypatch, "delete")
    _run(uninstall, monkeypatch, "--dry-run", "--purge-data")
    assert prompts == [] and (data / "aiteam.db").exists(), "a dry run neither asks nor deletes"
    assert state.exists(), "a dry run removes nothing"
    assert f"[REMOVE] {state}" in capsys.readouterr().out
    _run(uninstall, monkeypatch)
    assert (state / "cc" / "unread-invocations.jsonl").exists()
    assert f"[KEEP]   {state}" in capsys.readouterr().out
