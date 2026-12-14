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
import subprocess
import sys
import time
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

# Scaled timing, the same for both implementations: health probes give up after
# 0.2s instead of 2s, sleeps last at most 0.02s, and the wait for a silent API is 1s.
PROBE_TIMEOUT = 0.2
WAIT_SECONDS = 1.0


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
    spawns: list[list[str]] = field(default_factory=list)
    processes: list[subprocess.Popen] = field(default_factory=list)
    on_event: dict = field(default_factory=dict)
    startup: object = None  # what _ensure_api_running returned

    # --- the machine before the session starts ---
    def register(self, port: int) -> None:
        (self.data / "api_port.txt").write_text(str(port))

    def port_file(self) -> str | None:
        path = self.data / "api_port.txt"
        return path.read_text() if path.exists() else None

    def api(self, port: int, *, version: str = CURRENT, flags: tuple[str, ...] = ()) -> subprocess.Popen:
        """The API stand-in on *port* (api_stand_in.command for *flags*)."""
        process = api_stand_in.start(api_stand_in.write(self.root / "stand-in"), port, version=version,
                                     flags=flags)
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
        Path(self.module._PID_FILE).write_text(str(pid))

    # --- the session ---
    def run(self) -> None:
        real_popen = subprocess.Popen

        def launch(args, **kwargs):
            if "--factory" in args and api_stand_in.API_APP in args:
                self.spawns.append(list(args))
                raise OSError("isolated spawn boundary")
            return real_popen(args, **kwargs)

        self.monkeypatch.setattr(self.module.subprocess, "Popen", launch)
        self.startup = self.module._ensure_api_running()

    # --- what it did ---
    def reasons(self, event: str) -> list[str]:
        return [entry.get("reason") for entry in self.events if entry["event"] == event]

    def spawn_ports(self) -> list[int]:
        return [int(args[args.index("--port") + 1]) for args in self.spawns]

    def debug_log(self) -> str:
        path = self.data / "mcp-debug.log"
        return path.read_text(encoding="utf-8") if path.exists() else ""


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
        monkeypatch.setenv("AITEAM_DATA_DIR", str(data))
        monkeypatch.delenv("AITEAM_API_URL", raising=False)
        runtime = Runtime(module, tmp_path, data, api_stand_in.free_port(), monkeypatch)
        monkeypatch.setattr(module, "_PID_FILE", str(ledger / "aiteam-api.pid"))
        monkeypatch.setattr(module, "_STARTUP_LOCK_FILE", str(ledger / "aiteam-api-startup.lock"))
        monkeypatch.setattr(module, "_DEFAULT_PORT", runtime.port)
        monkeypatch.setattr(module, "_api_process", None)
        monkeypatch.setattr(module, "time", _FastTime())
        monkeypatch.setattr(module, "_TERMINATE_GRACE_SECONDS", 0.5)
        monkeypatch.setattr(module, "_UNANSWERED_API_WAIT_SECONDS", WAIT_SECONDS, raising=False)
        probe = module._get_running_api_version_on_port
        monkeypatch.setattr(module, "_get_running_api_version_on_port",
                            lambda port, timeout=2.0: probe(port, timeout=min(timeout, PROBE_TIMEOUT)))

        def record(event, **fields):
            runtime.events.append({"event": event, **fields})
            action = runtime.on_event.get((event, fields.get("reason")))
            if action:
                action()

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
    assert api_stand_in.health(port, timeout=5) == {"status": "ok", "version": CURRENT}
    assert holder.poll() is None


def _assert_held(runtime: Runtime, says: str) -> None:
    """The autostart tells the MCP entry points the address cannot be used now, in the
    words its tool calls answer with (design 4.9)."""
    startup = runtime.startup
    assert startup is not None and startup.held, f"not held: {startup!r}"
    assert says in startup.held_message
    assert startup.reason == runtime.reasons("api.autostart.skipped")[-1]


def _assert_not_held(runtime: Runtime, reason: str) -> None:
    startup = runtime.startup
    assert startup is not None and not startup.held, f"held: {startup!r}"
    assert startup.reason == reason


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
    log = runtime.debug_log()
    assert f"本机服务（进程 {holder.pid}）在运行" in log and "没有另起服务，也没有终止它" in log
    _assert_held(runtime, f"本机服务（进程 {holder.pid}）在运行")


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
    assert Path(runtime.module._PID_FILE).read_text() == str(holder.pid)
    assert runtime.reasons("api.autostart.skipped")[-1] == "api_not_answering"
    assert "没有另起服务，也没有终止它" in runtime.debug_log()
    _assert_held(runtime, f"本机服务（进程 {holder.pid}）在运行")


@pytest.mark.parametrize("impl", BOTH)
def test_silent_api_that_answers_during_the_wait_is_reused(runtime_for, impl):
    runtime = runtime_for(impl)
    holder = runtime.api(runtime.port)
    runtime.register(runtime.port)
    _stop(holder)
    runtime.on_event[("api.autostart.waiting", "port_holder_not_answering")] = (
        lambda: os.kill(holder.pid, signal.SIGCONT))
    runtime.run()
    assert runtime.spawns == [], f"started a second API: {runtime.spawns}"
    assert runtime.reasons("api.termination.requested") == []
    assert runtime.reasons("api.autostart.reused") == ["healthy_after_wait"]
    assert runtime.port_file() == str(runtime.port)
    assert Path(runtime.module._PID_FILE).read_text() == str(holder.pid)
    assert holder.poll() is None
    _assert_not_held(runtime, "healthy_after_wait")


@pytest.mark.parametrize("impl", BOTH)
def test_unverifiable_port_holder_is_left_as_it_is(runtime_for, impl, monkeypatch):
    """The holder's listeners cannot all be seen: it may be the API, so nothing starts."""
    runtime = runtime_for(impl)
    holder = runtime.api(runtime.port)
    runtime.register(runtime.port)
    _stop(holder)

    def unverified(port):
        raise UnverifiedListenersError(port, "injected: a holder this user cannot inspect", set())

    monkeypatch.setattr(runtime.module, "_listener_pids", unverified)
    runtime.run()
    _assert_left_alone(runtime, holder, runtime.port, str(runtime.port))
    assert runtime.reasons("api.autostart.skipped")[-1] == "port_holder_unverified"
    _assert_held(runtime, f"端口 {runtime.port} 被占用且没有应答")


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


def test_unrelated_holder_of_a_never_registered_default_port_moves_the_first_start(runtime_for):
    """The one case a new port is chosen: another program holds the default port, and
    this database never had an address."""
    runtime = runtime_for("current")
    runtime.unrelated(runtime.port)
    runtime.run()
    assert len(runtime.spawn_ports()) == 1
    assert runtime.spawn_ports()[0] != runtime.port
    _assert_not_held(runtime, "spawn_error")  # the isolated spawn boundary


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
    assert f"原服务端口 {runtime.port} 已被其他程序占用，已有连接地址未更改" in runtime.debug_log()
    _assert_held(runtime, f"原服务端口 {runtime.port} 已被其他程序占用")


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
        assert runtime.spawn_ports() == [registered]
    else:
        assert runtime.spawns == [], f"drifted to another port: {runtime.spawns}"
        assert runtime.reasons("api.autostart.skipped")[-1] == "port_held_by_other_program"
        _assert_held(runtime, f"原服务端口 {registered} 已被其他程序占用")
    assert runtime.port_file() == str(registered)


@pytest.mark.parametrize("impl", BOTH)
def test_answering_api_that_cannot_be_replaced_starts_nothing(runtime_for, impl):
    """An older API answers but cannot be verified for a signal (``python -u`` is outside
    the identity check): it keeps the port, so a start there could only fail to bind,
    after initializing the database. Nothing is started."""
    runtime = runtime_for(impl)
    holder = runtime.api(runtime.port, version="0.0.0", flags=("-u",))
    runtime.register(runtime.port)
    runtime.run()
    assert runtime.spawns == [], f"started an API on a port that stays held: {runtime.spawns}"
    assert holder.poll() is None
    assert runtime.reasons("api.termination.skipped")
    assert runtime.port_file() == str(runtime.port)
    # It answers: requests go to it as before.
    _assert_not_held(runtime, "ownership_unverified")


# --- review of batch 1 (task fe83124f): what holds the port, and the answer at step 5 ---


@pytest.mark.parametrize("impl", BOTH)
def test_silent_api_in_a_form_the_launch_list_misses_is_left_as_it_is(runtime_for, impl):
    """``python -u -m uvicorn aiteam.api.app:create_app`` is a real API outside the launch
    forms the identity check knows. It holds the default port, stops answering, and the
    database never registered an address: its command names the OS, so it is not
    confirmed to be another program, and nothing starts on another port."""
    runtime = runtime_for(impl)
    holder = runtime.api(runtime.port, flags=("-u",))
    _stop(holder)
    runtime.run()
    _assert_left_alone(runtime, holder, runtime.port, None)
    assert runtime.reasons("api.autostart.skipped")[-1] == "port_holder_unverified"
    _assert_held(runtime, f"端口 {runtime.port} 被占用且没有应答")


class _Platform:
    """The sys module under another platform name: the autostart's Windows branch."""

    def __init__(self, name: str) -> None:
        self.platform = name

    def __getattr__(self, attr):
        return getattr(sys, attr)


def _simulate_windows(module: ModuleType, monkeypatch, listeners: dict[int, int]) -> list[list[str]]:
    """Run *module* down its Windows branch: netstat lists *listeners* (port: PID) and
    taskkill is recorded, never run. Returns the taskkill commands."""
    monkeypatch.setattr(module, "sys", _Platform("win32"))
    table = "".join(f"  TCP    127.0.0.1:{port}    0.0.0.0:0    LISTENING    {pid}\n"
                    for port, pid in listeners.items())
    real_check_output, real_call = subprocess.check_output, subprocess.call
    taskkills: list[list[str]] = []

    def check_output(args, **kwargs):
        return table if args[0] == "netstat" else real_check_output(args, **kwargs)

    def call(args, **kwargs):
        if args[0] == "taskkill":
            taskkills.append(list(args))
            return 0
        return real_call(args, **kwargs)

    monkeypatch.setattr(module.subprocess, "check_output", check_output)
    monkeypatch.setattr(module.subprocess, "call", call)
    return taskkills


@pytest.mark.parametrize("platform", ["posix", "win32"])
def test_api_answering_with_this_version_at_step_5_is_reused_never_replaced(runtime_for, monkeypatch, platform):
    """The API on the registered port misses the health checks before the startup lock
    (a loaded machine) and answers with this version when step 5 looks again. It is
    reused as it is: no replacement starts, and on Windows no taskkill."""
    runtime = runtime_for("current")
    registered = api_stand_in.free_port()
    holder = runtime.api(registered)
    runtime.register(registered)
    _stop(holder)
    acquire = runtime.module._acquire_startup_lock

    def acquire_then_answer():
        fd = acquire()
        os.kill(holder.pid, signal.SIGCONT)
        return fd

    monkeypatch.setattr(runtime.module, "_acquire_startup_lock", acquire_then_answer)
    taskkills = _simulate_windows(runtime.module, monkeypatch, {registered: holder.pid}) if platform == "win32" else []
    runtime.run()
    assert taskkills == []
    assert runtime.reasons("api.autostart.restart_requested") == []
    assert runtime.reasons("api.termination.requested") == []
    assert runtime.reasons("api.autostart.reused") == ["healthy_on_recheck"]
    assert runtime.spawns == [] and holder.poll() is None
    assert runtime.port_file() == str(registered)
    _assert_not_held(runtime, "healthy_on_recheck")


def test_windows_replacement_leaves_an_api_that_answers_with_the_kept_version(runtime_for, monkeypatch):
    """A concurrent session already replaced the stale API with one of this version:
    the Windows branch checks the version it keeps, as the POSIX branch does."""
    runtime = runtime_for("current")
    holder = runtime.api(runtime.port)
    taskkills = _simulate_windows(runtime.module, monkeypatch, {runtime.port: holder.pid})
    assert runtime.module._kill_port_occupant(runtime.port, keep_version=CURRENT) == "replaced_concurrently"
    assert taskkills == []
    assert runtime.reasons("api.termination.requested") == []
    assert holder.poll() is None


@pytest.mark.parametrize("other_session", ["still_deciding", "finishes"])
def test_session_waiting_on_another_startup_decides_within_the_budget(runtime_for, other_session):
    """Another session (same TMPDIR) holds the startup lock while the API stays silent.
    This session decides within the same budget a single session has, so its MCP
    handshake stays inside the host's startup limit: it holds its requests when the
    other session is still deciding, and decides itself once that one is done."""
    runtime = runtime_for("current")
    holder = runtime.api(runtime.port)
    runtime.register(runtime.port)
    _stop(holder)
    lock = Path(runtime.module._STARTUP_LOCK_FILE)
    lock.write_text(str(os.getpid()))  # a live session's lock
    if other_session == "finishes":
        runtime.on_event[("api.autostart.waiting", "startup_lock_busy")] = lambda: lock.unlink()
    started = time.monotonic()
    runtime.run()
    elapsed = time.monotonic() - started
    _assert_left_alone(runtime, holder, runtime.port, str(runtime.port))
    if other_session == "finishes":
        _assert_held(runtime, f"本机服务（进程 {holder.pid}）在运行")
    else:
        _assert_held(runtime, "没有应答")
        assert runtime.startup.reason == "startup_lock_timeout"
        assert lock.read_text() == str(os.getpid())
    # The budget, one health probe past it, and the stand-in's continue: never the
    # twenty probe rounds the wait used to count.
    assert elapsed < WAIT_SECONDS + 2.0, elapsed
