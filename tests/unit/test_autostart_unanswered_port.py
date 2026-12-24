"""MCP autostart, steps 4 and 5: a port that is held but does not answer (task fe83124f).

Design: docs/shared-local-service-design.md, 4.4 (the decision table), 4.9 (what the
user reads), 4.11 (reductions 2 and 4). A busy machine or a slow startup makes the
API miss a health check; that must never start a second API on the same database,
and never stop the one that is there.

Real processes hold the ports: the API stand-in (tests/api_stand_in.py) under the
API's command line, stopped with SIGSTOP the way a hung or overloaded API stops
answering while its socket still completes connections, or an unrelated listener.
The scenarios that v1.18.2 got wrong also run against its frozen autostart
(tests/fixtures/release-v1.18.2) and must fail there (strict xfail): a scenario that
no longer reproduces the old behavior proves nothing about the fix.
"""

from __future__ import annotations

import hashlib
import importlib.machinery
import importlib.util
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType

import api_stand_in
import psutil
import pytest

import aiteam
from aiteam.mcp._listeners import UnverifiedListenersError

pytestmark = pytest.mark.skipif(os.name != "posix", reason="SIGSTOP and POSIX process inspection")

ROOT = Path(__file__).resolve().parents[2]
FROZEN = ROOT / "tests" / "fixtures" / "release-v1.18.2" / "_autostart.py.txt"
FROZEN_SHA256 = "97ab085b1f4c8e6ad2aa3a0365b9497cffc559aa2211a2d02f950338acbab0d2"
CURRENT = aiteam.__version__

V1182 = pytest.param("v1.18.2", marks=pytest.mark.xfail(
    strict=True, raises=AssertionError,
    reason="v1.18.2 starts a second API or stops the silent one: the behavior fe83124f removes"))
BOTH = [V1182, "current"]

# Cap only the frozen implementation's individual probes. The current launcher
# owns its single deadline including lookup and short-lock acquisition.
PROBE_TIMEOUT = 0.2
WAIT_SECONDS = 1.5


def _load(impl: str) -> ModuleType:
    if impl == "current":
        from aiteam.mcp import _autostart

        return _autostart
    loader = importlib.machinery.SourceFileLoader("autostart_v1_18_2", str(FROZEN))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


class _FastTime:
    """The time module with sleeps capped; the clock itself stays real."""

    def __getattr__(self, name):
        return getattr(time, name)

    @staticmethod
    def sleep(seconds: float) -> None:
        time.sleep(min(seconds, 0.02))


@dataclass
class Runtime:
    """One isolated machine: a data directory, a TMPDIR ledger, a default port."""

    module: ModuleType
    root: Path
    data: Path
    port: int
    monkeypatch: pytest.MonkeyPatch
    events: list[dict] = field(default_factory=list)
    spawns: list[int] = field(default_factory=list)
    processes: list[subprocess.Popen] = field(default_factory=list)
    startup: object = None  # what _ensure_api_running returned

    @property
    def current(self) -> bool:
        return self.module.__name__ == "aiteam.mcp._autostart"

    @property
    def db(self) -> Path:
        return self.data / "aiteam.db"

    # --- the machine before the session starts ---
    def register(self, port: int) -> None:
        (self.data / "api_port.txt").write_text(str(port))

    def port_file(self) -> str | None:
        path = self.data / "api_port.txt"
        return path.read_text() if path.exists() else None

    def api(self, port: int, *, version: str = CURRENT, flags: tuple[str, ...] = (),
            managed: bool = True) -> subprocess.Popen:
        """The API stand-in on *port* (api_stand_in.command for *flags*)."""
        stand_in = api_stand_in.write(self.root / "stand-in")
        if self.current and managed:
            # Current services own their database's lock even before answering.
            script_path = stand_in / "uvicorn.py"
            program = script_path.read_text(encoding="utf-8").replace(
                "'version': VERSION", "'version': VERSION, 'db_path': str(db), 'pid': os.getpid()",
            )
            script_path.write_text(
                "import os, sys\n"
                "from pathlib import Path\n"
                f"sys.path.insert(1, {str(ROOT / 'src')!r})\n"
                "from aiteam.storage.local_service import hold_service_lock\n"
                "db = Path(os.environ['AITEAM_DB_PATH'])\n"
                "service_lock = hold_service_lock(db)\n"
                "service_lock.__enter__()\n" + program,
                encoding="utf-8",
            )
        process = api_stand_in.start(stand_in, port, version=version, flags=flags)
        self.processes.append(process)
        return process

    def unrelated(self, port: int) -> subprocess.Popen:
        """Another program's listener: completes connections, never answers HTTP."""
        ready = self.root / f"unrelated-{port}"
        process = subprocess.Popen([sys.executable, "-c", (
            "import pathlib, socket, sys, time\n"
            "s = socket.socket(); s.bind(('127.0.0.1', int(sys.argv[1]))); s.listen(2048)\n"
            "pathlib.Path(sys.argv[2]).touch()\n"
            "time.sleep(600)\n"), str(port), str(ready)])
        self.processes.append(process)
        for _ in range(1500):
            if ready.exists():
                return process
            time.sleep(0.02)
        pytest.fail("Unrelated listener did not start")

    def record_pid(self, pid: int) -> None:
        self.pid_file().write_text(str(pid))

    def pid_file(self) -> Path:
        if self.current:
            from aiteam.runtime.identity import pid_record_path

            return pid_record_path()
        return Path(self.module._PID_FILE)

    # --- the session ---
    def run(self) -> None:
        if self.current:
            from aiteam.runtime import process

            def spawn(port, **_):
                self.spawns.append(port)
                raise OSError("isolated spawn boundary")

            self.monkeypatch.setattr(process, "spawn", spawn)
            self.startup = self.module._ensure_api_running()
            return
        real_popen = subprocess.Popen

        def launch(args, **kwargs):
            if "--factory" in args and api_stand_in.API_APP in args:
                self.spawns.append(int(args[args.index("--port") + 1]))
                raise OSError("isolated spawn boundary")
            return real_popen(args, **kwargs)

        self.monkeypatch.setattr(self.module.subprocess, "Popen", launch)
        self.startup = self.module._ensure_api_running()

    # --- what it did ---
    def reasons(self, event: str) -> list[str]:
        return [entry.get("reason") for entry in self.events if entry["event"] == event]

@pytest.fixture
def runtime_for(tmp_path, monkeypatch):
    """runtime_for(impl) builds the isolated machine for that autostart implementation."""
    built: list[Runtime] = []

    def build(impl: str) -> Runtime:
        module = _load(impl)
        data = tmp_path / "data"
        ledger = tmp_path / "tmp"
        data.mkdir()
        ledger.mkdir()
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        monkeypatch.setenv("TMPDIR", str(ledger))
        monkeypatch.setenv("AITEAM_DATA_DIR", str(data))
        monkeypatch.delenv("AITEAM_API_URL", raising=False)
        runtime = Runtime(module, tmp_path, data, api_stand_in.free_port(), monkeypatch)
        monkeypatch.setenv("AITEAM_DB_PATH", str(runtime.db))
        monkeypatch.setattr(module, "_DEFAULT_PORT", runtime.port)
        if runtime.current:
            from aiteam.runtime import identity

            monkeypatch.setattr(identity, "_PID_FILE", str(ledger / "aiteam-api.pid"))
            monkeypatch.setattr(module, "_UNANSWERED_API_WAIT_SECONDS", WAIT_SECONDS)
        else:
            monkeypatch.setattr(module, "_PID_FILE", str(ledger / "aiteam-api.pid"))
            monkeypatch.setattr(module, "_STARTUP_LOCK_FILE", str(ledger / "aiteam-api-startup.lock"))
            monkeypatch.setattr(module, "_api_process", None)
            monkeypatch.setattr(module, "time", _FastTime())
            monkeypatch.setattr(module, "_TERMINATE_GRACE_SECONDS", 0.5)
            probe = module._get_running_api_version_on_port
            monkeypatch.setattr(module, "_get_running_api_version_on_port",
                                lambda port, timeout=2.0: probe(port, timeout=min(timeout, PROBE_TIMEOUT)))

        def record(event, **fields):
            runtime.events.append({"event": event, **fields})

        monkeypatch.setattr(module, "_record_event", record)
        built.append(runtime)
        return runtime

    yield build
    for runtime in built:
        for process in runtime.processes:
            api_stand_in.stop(process)


def _stop(process: subprocess.Popen) -> None:
    os.kill(process.pid, signal.SIGSTOP)
    for _ in range(500):
        if psutil.Process(process.pid).status() == psutil.STATUS_STOPPED:
            return
        time.sleep(0.01)
    pytest.fail("The API stand-in did not stop")


def _assert_left_alone(runtime: Runtime, holder: subprocess.Popen, port: int, port_file: str | None) -> None:
    """Nothing started, nothing signalled, the address unchanged, and the API answers once continued."""
    assert runtime.spawns == [], f"started a second API: {runtime.spawns}"
    assert runtime.reasons("api.termination.requested") == []
    assert holder.poll() is None, "the silent API was stopped"
    assert runtime.port_file() == port_file
    # A SIGTERM sent to a stopped process stays pending until it continues: only an
    # answer after SIGCONT shows that none was sent.
    os.kill(holder.pid, signal.SIGCONT)
    answer = api_stand_in.health(port, timeout=5)
    assert answer is not None and answer["status"] == "ok" and answer["version"] == CURRENT
    assert holder.poll() is None


def _assert_held(runtime: Runtime, says: str) -> None:
    """The autostart tells the MCP entry points the address cannot be used now, in the
    words its tool calls answer with (design 4.9)."""
    startup = runtime.startup
    assert startup is not None and startup.held, f"not held: {startup!r}"
    assert says in startup.held_message
    assert startup.held_message in (runtime.data / "mcp-debug.log").read_text(encoding="utf-8")


def _assert_not_held(runtime: Runtime, pid: int) -> None:
    startup = runtime.startup
    assert startup is not None and not startup.held, f"held: {startup!r}"
    assert startup.status.ok and startup.status.pid == pid


def test_an_answer_broken_off_midway_is_no_answer():
    """Found by the v1.19.1 rehearsal: an API that stopped between its headers and its body failed the test that
    was waiting for the next one."""
    with socket.create_server(("127.0.0.1", 0)) as listener:
        def break_off() -> None:
            connection, _ = listener.accept()
            with connection:
                connection.recv(65_536)
                connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 939\r\n\r\n")

        server = threading.Thread(target=break_off)
        server.start()
        assert api_stand_in.health(listener.getsockname()[1], timeout=10) is None
        server.join()


def test_frozen_v1_18_2_autostart_is_the_released_file():
    assert hashlib.sha256(FROZEN.read_bytes()).hexdigest() == FROZEN_SHA256


@pytest.mark.parametrize("impl", BOTH)
@pytest.mark.parametrize("registered", [True, False], ids=["registered", "never_registered"])
def test_silent_api_on_the_port_is_waited_for_never_duplicated(runtime_for, impl, registered):
    """The 12-08 case: the API holds the port, misses the health check, and no ledger
    names it (another TMPDIR started it). The session waits for it and reports; it
    neither starts a second API on another port nor stops this one."""
    runtime = runtime_for(impl)
    holder = runtime.api(runtime.port)
    if registered:
        runtime.register(runtime.port)
    _stop(holder)
    runtime.run()
    _assert_left_alone(runtime, holder, runtime.port, str(runtime.port) if registered else None)
    assert runtime.reasons("api.autostart.skipped")[-1] == "api_not_answering"
    _assert_held(runtime, "没有应答")
    assert runtime.startup.status.pid == holder.pid
    assert runtime.startup.status.port == runtime.port


@pytest.mark.parametrize("impl", BOTH)
def test_recorded_silent_api_is_reported_not_stopped(runtime_for, impl):
    """Reduction 2: the API the ledger names stays silent past the wait. It is reported,
    never terminated and replaced; the ledger keeps naming it."""
    runtime = runtime_for(impl)
    holder = runtime.api(runtime.port)
    runtime.register(runtime.port)
    runtime.record_pid(holder.pid)
    _stop(holder)
    runtime.run()
    _assert_left_alone(runtime, holder, runtime.port, str(runtime.port))
    assert runtime.pid_file().read_text() == str(holder.pid)
    assert runtime.reasons("api.autostart.skipped")[-1] == "api_not_answering"
    _assert_held(runtime, "没有应答")
    assert runtime.startup.status.pid == holder.pid


@pytest.mark.parametrize("impl", BOTH)
def test_silent_api_that_answers_during_the_wait_is_reused(runtime_for, impl):
    runtime = runtime_for(impl)
    holder = runtime.api(runtime.port)
    runtime.register(runtime.port)
    _stop(holder)
    resumed = None
    if runtime.current:
        resumed = threading.Timer(0.35, os.kill, args=(holder.pid, signal.SIGCONT))
        resumed.start()
    try:
        runtime.run()
    finally:
        if resumed is not None:
            resumed.cancel()
            resumed.join()
    assert runtime.spawns == [], f"started a second API: {runtime.spawns}"
    assert runtime.reasons("api.termination.requested") == []
    assert runtime.port_file() == str(runtime.port)
    assert holder.poll() is None
    _assert_not_held(runtime, holder.pid)


@pytest.mark.parametrize("impl", BOTH)
def test_unverifiable_port_holder_is_left_as_it_is(runtime_for, impl, monkeypatch):
    """The holder's listeners cannot all be seen: it may be the API, so nothing starts."""
    runtime = runtime_for(impl)
    holder = runtime.api(runtime.port, managed=False)
    runtime.register(runtime.port)
    _stop(holder)

    def unverified(port, *, timeout=None):
        raise UnverifiedListenersError(port, "injected: a holder this user cannot inspect", set())

    if runtime.current:
        from aiteam.runtime import identity

        monkeypatch.setattr(identity, "listener_pids", unverified)
    else:
        monkeypatch.setattr(runtime.module, "_listener_pids", unverified)
    runtime.run()
    _assert_left_alone(runtime, holder, runtime.port, str(runtime.port))
    assert runtime.reasons("api.autostart.skipped")[-1] == "ownership_unknown"
    _assert_held(runtime, "无法核实")


@pytest.mark.parametrize("impl", BOTH)
def test_silent_api_on_the_registered_port_blocks_a_start_on_the_free_default(runtime_for, impl):
    """The address this database registered is not the default one (an earlier move off
    a busy default port): its silent API is the service, the free default port is not."""
    runtime = runtime_for(impl)
    registered = api_stand_in.free_port()
    holder = runtime.api(registered)
    runtime.register(registered)
    _stop(holder)
    runtime.run()
    _assert_left_alone(runtime, holder, registered, str(registered))
    assert runtime.reasons("api.autostart.skipped")[-1] == "api_not_answering"


def test_unrelated_holder_of_a_never_registered_default_port_moves_the_first_start(runtime_for, monkeypatch):
    """The one case a new port is chosen: another program holds the default port, and
    this database never had an address."""
    runtime = runtime_for("current")
    runtime.unrelated(runtime.port)
    monkeypatch.setattr(runtime.module, "_UNANSWERED_API_WAIT_SECONDS", 4.0)
    runtime.run()
    assert runtime.spawns == [0]  # let the launcher reserve an available port in one operation
    assert runtime.startup.reason == "spawn_error" and runtime.startup.held


@pytest.mark.parametrize("impl", BOTH)
def test_unrelated_holder_of_the_registered_port_is_reported_not_moved(runtime_for, impl):
    runtime = runtime_for(impl)
    holder = runtime.unrelated(runtime.port)
    runtime.register(runtime.port)
    runtime.run()
    assert runtime.spawns == [], f"moved off the registered address: {runtime.spawns}"
    assert holder.poll() is None
    assert runtime.port_file() == str(runtime.port)
    assert runtime.reasons("api.autostart.skipped")[-1] == "port_held_by_other_program"
    _assert_held(runtime, "已被其他程序占用")


@pytest.mark.parametrize("impl", BOTH)
@pytest.mark.parametrize("registered_port", ["free", "held"])
def test_unrelated_holder_of_the_default_port_keeps_another_registered_address(runtime_for, impl,
                                                                              registered_port):
    """The database registered another port (moved off a default port another program
    keeps): it starts there, or is reported when that port is taken too. It never
    drifts to a third port."""
    runtime = runtime_for(impl)
    runtime.unrelated(runtime.port)
    registered = api_stand_in.free_port()
    runtime.register(registered)
    if registered_port == "held":
        runtime.unrelated(registered)
    runtime.run()
    if registered_port == "free":
        assert runtime.spawns == [registered]
    else:
        assert runtime.spawns == [], f"drifted to another port: {runtime.spawns}"
        assert runtime.reasons("api.autostart.skipped")[-1] == "port_held_by_other_program"
        _assert_held(runtime, "已被其他程序占用")
    assert runtime.port_file() == str(registered)


@pytest.mark.parametrize("impl", BOTH)
def test_answering_api_that_cannot_be_replaced_starts_nothing(runtime_for, impl):
    """An older API answers but cannot be verified for a signal (``python -u`` is outside
    the identity check): it keeps the port, so a start there could only fail to bind,
    after initializing the database. Nothing is started."""
    runtime = runtime_for(impl)
    holder = runtime.api(runtime.port, version="0.0.0", flags=("-u",), managed=False)
    runtime.register(runtime.port)
    runtime.run()
    assert runtime.spawns == [], f"started an API on a port that stays held: {runtime.spawns}"
    assert holder.poll() is None
    assert runtime.port_file() == str(runtime.port)
    assert runtime.startup.reason == "ownership_unknown"
    _assert_held(runtime, "无法")


# --- review of batch 1 (task fe83124f): what holds the port, and the answer at step 5 ---


@pytest.mark.parametrize("impl", BOTH)
def test_silent_api_in_a_form_the_launch_list_misses_is_left_as_it_is(runtime_for, impl):
    """``python -u -m uvicorn aiteam.api.app:create_app`` is a real API outside the launch
    forms the identity check knows. It holds the default port, stops answering, and the
    database never registered an address: its command names the OS, so it is not
    confirmed to be another program, and nothing starts on another port."""
    runtime = runtime_for(impl)
    holder = runtime.api(runtime.port, flags=("-u",), managed=False)
    _stop(holder)
    runtime.run()
    _assert_left_alone(runtime, holder, runtime.port, None)
    assert runtime.reasons("api.autostart.skipped")[-1] == "ownership_unknown"
    _assert_held(runtime, "无法")


@contextmanager
def _another_session_decides(db: Path, *, finishes: bool):
    from aiteam.runtime import registry

    acquired = threading.Event()
    release = threading.Event()

    def hold():
        with registry.startup_lock(db, time.monotonic() + 5):
            acquired.set()
            release.wait(0.3 if finishes else 5)

    thread = threading.Thread(target=hold)
    thread.start()
    try:
        assert acquired.wait(5)
        yield
    finally:
        release.set()
        thread.join(timeout=5)


@pytest.mark.parametrize("other_session", ["still_deciding", "finishes"])
def test_session_waiting_on_another_startup_decides_within_the_budget(runtime_for, other_session):
    """A competing session shares the startup budget while another holds the database's short lock."""
    runtime = runtime_for("current")
    runtime.register(runtime.port)
    with _another_session_decides(runtime.db, finishes=other_session == "finishes"):
        started = time.monotonic()
        runtime.run()
        elapsed = time.monotonic() - started
    assert runtime.startup.held
    if other_session == "finishes":
        assert runtime.startup.reason == "spawn_error"  # the isolated spawn boundary
        assert runtime.spawns == [runtime.port]
    else:
        assert runtime.startup.reason == "startup_timeout"
        assert runtime.spawns == []
    assert runtime.port_file() == str(runtime.port)
    assert elapsed < WAIT_SECONDS + 1.0, elapsed
