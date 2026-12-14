"""scripts/uninstall.py keeps user data, removes the right package and stops only our API.

Home is a temporary directory. Package commands and the runtime control boundary
are replaced by recorders, while the data directory and purge checks are real.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest
from testlib import use_home

from aiteam import runtime
from aiteam.runtime import listeners as _listeners
from aiteam.runtime import provider
from aiteam.types import RuntimeProvider, RuntimeStatus

_REAL_LISTENER_PIDS = _listeners.listener_pids

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "uninstall.py"


class FakeSubprocess:
    """Answers the pip commands and the distribution lookup without running either."""

    def __init__(self):
        self.calls: list[list[str]] = []
        self.installed = {"ai-team-os": "1.15.0"}
        self.sticky = False  # pip reports success but the distribution stays (e.g. a second copy)

    def run(self, args, **_kwargs):
        args = [str(arg) for arg in args]
        self.calls.append(args)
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
    """Record coordination calls and model only the statuses the runtime can return."""
    state = SimpleNamespace(listeners={}, providers={}, terminated=[], viewed=[], port_file=8000,
                            manager="on_demand", problem="", stop_problem="")

    def inspect(*, db_path, url=""):
        port = urlsplit(url).port or state.port_file
        state.viewed.append((port, db_path))
        address = f"http://127.0.0.1:{port}"
        pids = state.listeners.get(port, set())
        pid = next(iter(pids), None)
        base = dict(url=address, port=port, db_path=str(db_path), manager=state.manager)
        if state.problem or (pid is not None and pid not in state.providers):
            return RuntimeStatus(ok=False, state="conflict", reason="ownership_unknown",
                                 message=state.problem or f"Port {port} is held by PID {pid}", **base)
        return RuntimeStatus(ok=True, state="running" if pid else "stopped", pid=pid,
                             created_at=501.0 if pid else None, provider=state.providers.get(pid), **base)

    def stop(action, *, url, db_path, force, pause_on_stop, expected_pid, expected_created_at):
        port = urlsplit(url).port
        assert action == "stop" and force and not pause_on_stop
        assert expected_created_at == 501.0
        assert state.viewed[-1] == (port, db_path)
        if state.stop_problem:
            return RuntimeStatus(ok=False, state="conflict", message=state.stop_problem)
        assert state.listeners[port] == {expected_pid}
        state.terminated.append((expected_pid, port))
        state.listeners.pop(port)
        return RuntimeStatus(ok=True, state="stopped", detail={"stopped": True})

    monkeypatch.setitem(runtime.__dict__, "inspect", inspect)
    monkeypatch.setitem(runtime.__dict__, "apply", stop)
    monkeypatch.setattr(_listeners, "listener_pids", lambda port: set(state.listeners.get(port, ())))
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

def test_only_this_installations_verified_listener_is_stopped(uninstall, home, api, capsys):
    data = _seed_data(home)
    api.port_file = 18999
    api.listeners[18999] = {4242}
    api.providers[4242] = provider.current()
    uninstall.kill_api_process(dry_run=False)
    assert api.terminated == [(4242, 18999)]
    assert api.viewed == [(18999, (data / "aiteam.db").resolve())]
    assert "[OK]     API stopped" in capsys.readouterr().out


@pytest.mark.parametrize("kind", ["foreign", "other-installation", "managed"], ids=str)
def test_other_processes_keep_their_listener(uninstall, home, api, capsys, kind):
    _seed_data(home)
    api.port_file = 18999
    api.listeners[18999] = {5151}
    if kind == "other-installation":
        api.providers[5151] = RuntimeProvider(kind="source", code_root=str(home / "other"), python=sys.executable)
    elif kind == "managed":
        api.providers[5151] = provider.current()
        api.manager = "center"
    uninstall.kill_api_process(dry_run=False)
    assert api.terminated == [] and api.listeners[18999] == {5151}
    assert "[OK]     API stopped" not in capsys.readouterr().out


@pytest.mark.parametrize("stage", ["lookup", "recheck"])
def test_verified_lookup_is_required_to_stop_and_purge(uninstall, home, api, monkeypatch, capsys, stage):
    data = _seed_data(home)
    _answer(monkeypatch, "delete")
    api.listeners[8000] = {4242}
    api.providers[4242] = provider.current()
    issue = "PID 4242 could not be verified"
    if stage == "lookup":
        api.problem = issue
    else:
        api.stop_problem = issue
    with pytest.raises(SystemExit) as exited:
        _run(uninstall, monkeypatch, "--purge-data")
    assert exited.value.code == 1
    assert api.terminated == [] and data.exists()
    assert issue in capsys.readouterr().out


def test_purge_requires_a_port_known_to_be_free(uninstall, home, api, monkeypatch, capsys):
    data = _seed_data(home)
    _answer(monkeypatch, "delete")
    api.listeners[8000] = {4242}
    api.providers[4242] = provider.current()
    stop = runtime.apply

    def occupied_after_stop(*args, **kwargs):
        stopped = stop(*args, **kwargs)
        api.listeners[8000] = {5151}
        return stopped

    monkeypatch.setitem(runtime.__dict__, "apply", occupied_after_stop)
    with pytest.raises(SystemExit) as exited:
        _run(uninstall, monkeypatch, "--purge-data")
    assert exited.value.code == 1 and data.exists()
    out = capsys.readouterr().out
    assert "5151" in out[out.index("[ABORT]"):]


def test_purge_checks_the_database_lock_even_for_a_remote_client(uninstall, home, monkeypatch, capsys):
    from aiteam.storage import local_service

    data = _seed_data(home)
    _answer(monkeypatch, "delete")
    monkeypatch.setenv("AITEAM_API_URL", "http://remote.invalid:18999")
    with local_service.hold_service_lock(data / "aiteam.db"), pytest.raises(SystemExit) as exited:
        _run(uninstall, monkeypatch, "--purge-data")
    assert exited.value.code == 1 and (data / "aiteam.db").exists()
    assert "service still holds the database" in capsys.readouterr().out


@pytest.mark.parametrize("failure", [
    subprocess.TimeoutExpired(["lsof"], 3),
    Mock(returncode=0, stdout="", stderr="lsof: can't read process 222\n"),
], ids=["timeout", "read_errors_found_nothing"])
def test_lsof_that_cannot_answer_stops_the_purge_at_the_final_gate(
        uninstall, home, monkeypatch, capsys, failure):
    data = _seed_data(home)
    _answer(monkeypatch, "delete")
    monkeypatch.setattr(_listeners, "listener_pids", _REAL_LISTENER_PIDS)
    monkeypatch.setattr(_listeners.sys, "platform", "darwin")
    monkeypatch.setattr(_listeners.psutil, "net_connections", Mock(side_effect=_listeners.psutil.AccessDenied))
    monkeypatch.setattr(_listeners.subprocess, "run", Mock(side_effect=[failure]))
    with pytest.raises(SystemExit) as exited:
        _run(uninstall, monkeypatch, "--purge-data")
    assert exited.value.code == 1 and data.exists()
    out = capsys.readouterr().out
    assert "No process listening" in out and "lsof" in out[out.index("[ABORT]"):]


def test_final_abort_names_the_listeners_it_saw(uninstall, home, monkeypatch, capsys):
    data = _seed_data(home)
    _answer(monkeypatch, "delete")
    monkeypatch.setattr(_listeners, "listener_pids", Mock(side_effect=_listeners.UnverifiedListenersError(
        8000, "the lookup ran past its time budget", {4242, 5151})))
    with pytest.raises(SystemExit):
        _run(uninstall, monkeypatch, "--purge-data")
    assert data.exists()
    abort = capsys.readouterr().out.split("[ABORT]", 1)[1]
    assert "time budget" in abort and "4242" in abort and "5151" in abort


def test_dry_run_names_the_api_without_stopping_it(uninstall, home, api, capsys):
    _seed_data(home)
    api.port_file = 18999
    api.listeners[18999] = {4242}
    api.providers[4242] = provider.current()
    uninstall.kill_api_process(dry_run=True)
    assert api.terminated == [] and api.listeners[18999] == {4242}
    assert "[STOP]   AI Team OS API PID 4242 on port 18999" in capsys.readouterr().out


@pytest.mark.parametrize(("url", "port_file", "expected"), [
    (None, 8123, 8123),
    ("http://127.0.0.1:18999", 8123, None),
    ("http://localhost:18998/", 8000, None),
    ("http://api.example.invalid:8000", 8000, None),
])
def test_configured_connection_addresses_are_never_stopped(uninstall, home, api, monkeypatch, url, port_file, expected):
    _seed_data(home)
    if url:
        monkeypatch.setenv("AITEAM_API_URL", url)
    api.port_file = port_file
    uninstall.kill_api_process(dry_run=False)
    assert [port for port, _ in api.viewed] == ([expected] if expected else [])
    assert api.terminated == []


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
