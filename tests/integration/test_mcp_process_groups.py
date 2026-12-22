"""Real MCP/API lifetime checks with isolated state and owned process groups."""

from __future__ import annotations

import json
import os
import runpy
import selectors
import shutil
import signal
import socket
import stat
import subprocess
import sys
import time
import urllib.request
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

import psutil
import pytest

ROOT = Path(__file__).resolve().parents[2]
# Upper bound on waiting for the isolated API to boot. The wait itself ends as soon as
# the API is healthy or known not to be coming (its MCP host or its own process
# exited); the bound only catches a boot that hangs. A busy machine (10 cores shared
# with 100+ busy processes) can take more than 20s to boot it.
API_BOOT_GUARD_S = 120
# Upper bound on waiting for an MCP server's initialize reply. Like API_BOOT_GUARD_S it
# guards a setup step, not a product latency: the wait ends as soon as the reply comes
# or the process that would send it exits. A busy machine can take more than 10s to
# start `python -m aiteam.mcp.server` and answer.
MCP_INITIALIZE_GUARD_S = API_BOOT_GUARD_S
pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")


@dataclass(frozen=True)
class ProcessIdentity:
    pid: int
    created_at: float
    command: tuple[str, ...]
    cwd: str

    @classmethod
    def capture(cls, pid: int, cwd: Path) -> ProcessIdentity:
        process = psutil.Process(pid)
        assert process.uids().real == os.getuid()
        assert process.cwd() == str(cwd)
        return cls(pid, process.create_time(), tuple(process.cmdline()), str(cwd))

    @classmethod
    def capture_gated(cls, process: subprocess.Popen, cwd: Path) -> ProcessIdentity:
        # Popen may return before Linux publishes argv. The child waits for START after this reply.
        assert _read_rpc(process, timeout=MCP_INITIALIZE_GUARD_S) == {"ready_pid": process.pid}
        return cls.capture(process.pid, cwd)

    def live(self) -> psutil.Process | None:
        try:
            process = psutil.Process(self.pid)
            assert process.create_time() == self.created_at, "PID was reused; do not signal"
            if process.status() in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD):
                return None
            assert process.uids().real == os.getuid()
            command = tuple(process.cmdline())
            # Linux can clear the command line before the process becomes a zombie.
            if not command:
                return None
            assert command == self.command
            assert process.cwd() == self.cwd
            return process
        except psutil.NoSuchProcess:
            return None

    def exited(self) -> bool:
        # An exiting process with no command line can still hold the fixture's cwd.
        return self.live() is None and not _running(self.pid)


def _wait_for(predicate, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.1)
    return bool(predicate())


def _request(port: int, path: str, *, post: bool = False) -> dict | None:
    assert port != 8000, "The shared API is outside this test"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=b"{}" if post else None,
        headers={"Content-Type": "application/json"},
    )
    try:
        with opener.open(request, timeout=1) as response:
            return json.load(response)
    except (OSError, ValueError):
        return None


def _stop_owned(identity: ProcessIdentity | None) -> None:
    if identity is None:
        return
    if (process := identity.live()) is not None:
        process.send_signal(signal.SIGTERM)
    if not _wait_for(identity.exited, 8):
        if (process := identity.live()) is not None:
            process.send_signal(signal.SIGKILL)
        assert _wait_for(identity.exited, 5)


def _running(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() not in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD)
    except psutil.NoSuchProcess:
        return False


def _group_members(pgid: int) -> set[int]:
    members = set()
    for process in psutil.process_iter():
        try:
            if os.getpgid(process.pid) == pgid:
                if process.status() not in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD):
                    members.add(process.pid)
        except (psutil.NoSuchProcess, ProcessLookupError):
            pass
    return members


def _close_pane(root: psutil.Process) -> list[int]:
    """Close a terminal pane the way a terminal host does; return the PIDs it signalled.

    From one snapshot of the process table it collects every process under the pane's
    root by parent PID, whatever their session or process group, sends SIGTERM to the
    root and to each of them, and SIGKILL to whichever is still running after a grace.
    """
    pane = [root, *root.children(recursive=True)]
    for process in pane:
        try:
            process.send_signal(signal.SIGTERM)
        except psutil.NoSuchProcess:
            pass
    _, alive = psutil.wait_procs(pane, timeout=2)
    for process in alive:
        try:
            process.kill()
        except psutil.NoSuchProcess:
            pass
    psutil.wait_procs(alive, timeout=5)
    return [process.pid for process in pane]


def _reap_by_cwd(root: Path) -> list[int]:
    """Stop every process of ours still running inside root; return their PIDs.

    Every process this module spawns runs with cwd=tmp_path, so this is the
    backstop that does not depend on identity capture having succeeded.
    """
    found = []
    for process in psutil.process_iter():
        try:
            if (process.pid != os.getpid() and process.uids().real == os.getuid()
                    and Path(process.cwd()).is_relative_to(root)):
                found.append(process)
        except (psutil.Error, OSError):
            pass
    for process in found:
        try:
            process.send_signal(signal.SIGTERM)
        except psutil.Error:
            pass
    _, alive = psutil.wait_procs(found, timeout=8)
    for process in alive:
        try:
            process.kill()
        except psutil.Error:
            pass
    psutil.wait_procs(alive, timeout=5)
    return [process.pid for process in found]


def _assert_stdin_is_devnull(identity: ProcessIdentity) -> None:
    assert identity.live() is not None
    if sys.platform == "linux":
        actual = os.stat(f"/proc/{identity.pid}/fd/0")
        expected = os.stat(os.devnull)
        assert stat.S_ISCHR(actual.st_mode) and actual.st_rdev == expected.st_rdev
    else:
        lsof = "/usr/sbin/lsof" if sys.platform == "darwin" else "lsof"
        result = subprocess.run(
            [lsof, "-nP", "-a", "-p", str(identity.pid), "-d", "0", "-Fpftn"],
            capture_output=True, text=True, timeout=5, check=True,
        )
        fields = result.stdout.splitlines()
        assert fields == [f"p{identity.pid}", "f0", "tCHR", f"n{os.devnull}"], fields
    assert identity.live() is not None


def _initialize_mcp(
    parent: subprocess.Popen, *, mcp: ProcessIdentity | None = None, stderr_log: Path | None = None,
) -> None:
    """Send initialize through ``parent``'s stdin and read the reply from its stdout.

    ``mcp`` is the MCP server when it runs as a child of ``parent`` (a host relaying
    stdio); without it ``parent`` is the server itself.
    """
    request = {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05", "capabilities": {},
            "clientInfo": {"name": "process-group-test", "version": "1"},
        },
    }
    parent.stdin.write((json.dumps(request) + "\n").encode())
    parent.stdin.flush()
    deadline = time.monotonic() + MCP_INITIALIZE_GUARD_S
    line = b""
    with selectors.DefaultSelector() as selector:
        selector.register(parent.stdout, selectors.EVENT_READ)
        while True:
            if selector.select(timeout=0.2):
                line = parent.stdout.readline()
                break
            if (parent.poll() is not None or (mcp is not None and mcp.live() is None)
                    or time.monotonic() >= deadline):
                break
    if not line:
        if parent.poll() is None:
            try:
                parent.wait(timeout=2)  # a closed stdout usually means it is exiting
            except subprocess.TimeoutExpired:
                pass
        if parent.poll() is not None:
            reason = f"process {parent.pid} exited with code {parent.returncode}"
        elif mcp is not None and mcp.live() is None:
            reason = f"the MCP server {mcp.pid} exited"
        elif time.monotonic() >= deadline:
            reason = f"no reply after {MCP_INITIALIZE_GUARD_S}s"
        else:
            reason = "its stdout closed"
        tail = stderr_log.read_text(errors="replace")[-3000:] if stderr_log and stderr_log.exists() else ""
        pytest.fail(f"MCP initialize got no reply: {reason}. stderr:\n{tail}", pytrace=False)
    response = json.loads(line)
    assert response["id"] == 1 and "result" in response, response


def _send_rpc(process: subprocess.Popen, message: dict) -> None:
    process.stdin.write((json.dumps(message) + "\n").encode())
    process.stdin.flush()


def _read_rpc(process: subprocess.Popen, *, timeout: float = 5) -> dict:
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        assert selector.select(timeout=timeout), "MCP response timed out"
        return json.loads(process.stdout.readline())


def _launch_mcp(port: int, start_path: str) -> None:
    from aiteam import runtime
    from aiteam.mcp import _autostart
    from aiteam.paths import api_url_for
    from aiteam.runtime import identity, provider

    isolated = Path.cwd()
    for value in (identity.pid_record_path(), provider.current().code_root, os.environ["AITEAM_DB_PATH"]):
        assert Path(value).is_relative_to(isolated)
    assert Path.home().is_relative_to(isolated)
    assert port != 8000 and "AITEAM_API_URL" not in os.environ
    _autostart._DEFAULT_PORT = port
    if start_path == "restart":
        first = runtime.ensure(capability="api", default_port=port, timeout=API_BOOT_GUARD_S)
        assert first.ok and first.started, first
        restarted = runtime.apply("restart", url=api_url_for(port), timeout=API_BOOT_GUARD_S)
        assert restarted.ok and restarted.pid != first.pid, restarted
    runpy.run_module("aiteam.mcp.server", run_name="__main__")


def _finish_parent(parent: subprocess.Popen, identity: ProcessIdentity | None) -> None:
    try:
        try:
            parent.stdin.close()
        except OSError:
            pass
    finally:
        try:
            parent.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                _stop_owned(identity)
            finally:
                parent.wait(timeout=5)


@contextmanager
def _isolated_mcp(
    tmp_path: Path, start_path: str, extra_env: dict[str, str] | None = None, *, blocking_tool: bool = False,
):
    for directory in ("home", "tmp", "data"):
        (tmp_path / directory).mkdir()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    assert port != 8000
    (tmp_path / "home" / ".aiteam").mkdir(parents=True, exist_ok=True)  # the API never starts without one
    code_root = tmp_path / "src"
    # The shared launcher sets its working directory from the selected installation.
    # Keep that installation inside the test's process cleanup boundary.
    shutil.copytree(ROOT / "src" / "aiteam", code_root / "aiteam", ignore=shutil.ignore_patterns("__pycache__"))
    if blocking_tool:
        shutil.copytree(ROOT / "tests" / "fixtures" / "blocking_tool", code_root / "blocking_tool",
                        ignore=shutil.ignore_patterns("__pycache__"))
        # Both transports register tools from this isolated installation. The API
        # child imports it through the same launcher and application as production.
        with (code_root / "aiteam" / "mcp" / "tools" / "__init__.py").open("a", encoding="utf-8") as tools:
            tools.write("\nfrom blocking_tool import with_blocking_tool\n"
                        "\nregister_all = with_blocking_tool(register_all)\n")
    env = {
        "HOME": str(tmp_path / "home"), "TMPDIR": str(tmp_path / "tmp"),
        "AITEAM_DB_PATH": str(tmp_path / "data" / "aiteam.db"),
        "PYTHONPATH": str(code_root), "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1", "NO_PROXY": "*",
        "PATH": os.environ.get("PATH", os.defpath), "FASTMCP_CHECK_FOR_UPDATES": "off",
        **(extra_env or {}),
    }
    pid_file = tmp_path / "tmp" / "aiteam-api.pid"
    parent_identity = None
    api_identity = None

    def capture_api() -> bool:
        nonlocal api_identity
        if not pid_file.exists():
            return False
        pid = int(pid_file.read_text())
        process = psutil.Process(pid)
        # Started by the MCP host, yet outside its process tree (task 9b734c07).
        assert pid not in {child.pid for child in psutil.Process(parent.pid).children(recursive=True)}
        assert process.create_time() >= parent_identity.created_at
        command = process.cmdline()
        assert command[1:3] == ["-m", "aiteam.runtime.serve"]
        assert command[command.index("--port") + 1] == str(port)
        api_identity = ProcessIdentity.capture(pid, code_root)
        child_env = process.environ()
        for key in ("HOME", "TMPDIR", "AITEAM_DB_PATH"):
            assert child_env.get(key) == env[key]
        return True

    def capture_for_cleanup() -> None:
        if api_identity is None and parent.poll() is None and pid_file.exists():
            capture_api()

    def reap_leftovers(exc_type, exc, traceback) -> bool:
        reaped = _reap_by_cwd(tmp_path)
        # On an already failing path the original error stays the report.
        if reaped and exc_type is None:
            raise AssertionError(f"Processes outlived cleanup under {tmp_path}: {reaped}")
        return False

    with ExitStack() as cleanup:
        # Registered first so it runs last, after every identity-based step.
        cleanup.push(reap_leftovers)
        # The macOS Python launcher re-execs with a different argv[0]; use the
        # already-running executable so birth-time/command checks remain strict.
        with (tmp_path / "mcp-stderr.log").open("wb") as stderr:
            parent = subprocess.Popen(
                [psutil.Process().exe(), str(Path(__file__).resolve()), str(port), start_path],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
                cwd=tmp_path, env=env, start_new_session=True,
            )
        # Each layer still runs when an earlier capture or verification fails.
        cleanup.callback(parent.stdout.close)
        cleanup.callback(lambda: _stop_owned(api_identity))
        cleanup.callback(lambda: _finish_parent(parent, parent_identity))
        cleanup.callback(capture_for_cleanup)
        parent_identity = ProcessIdentity.capture_gated(parent, tmp_path)
        assert os.getpgid(parent.pid) == parent.pid != os.getpgrp()
        assert parent_identity.live() is not None
        parent.stdin.write(b"START\n")
        parent.stdin.flush()
        seen_api_pid = None

        def api_gone() -> bool:
            # A compatibility PID file may outlive the serving process.
            return seen_api_pid is not None and (not pid_file.exists() or not _running(seen_api_pid))

        def boot_settled() -> bool:
            nonlocal seen_api_pid
            if _request(port, "/api/health"):
                return True
            if seen_api_pid is None and pid_file.exists():
                try:
                    seen_api_pid = int(pid_file.read_text())
                except ValueError:
                    pass  # being written
            return parent.poll() is not None or api_gone()

        _wait_for(boot_settled, API_BOOT_GUARD_S)
        if not _request(port, "/api/health"):
            if parent.poll() is not None:
                reason = f"its MCP host exited with code {parent.returncode}"
            elif api_gone():
                reason = f"the API process {seen_api_pid} exited"
            else:
                reason = f"it was still not healthy after {API_BOOT_GUARD_S}s"
            pytest.fail(f"The isolated API never became healthy: {reason}. MCP host stderr:\n"
                        + (tmp_path / "mcp-stderr.log").read_text()[-3000:], pytrace=False)
        _initialize_mcp(parent, stderr_log=tmp_path / "mcp-stderr.log")
        # Wait until Python has finished any launcher re-exec before freezing
        # command identity or inspecting the child's environment on macOS.
        assert capture_api()
        assert parent_identity.live() is not None
        assert api_identity.live() is not None
        yield parent, parent_identity, api_identity, port, pid_file
    assert parent_identity.live() is None
    assert api_identity is None or api_identity.live() is None
    assert not _group_members(parent.pid)
    assert not _request(port, "/api/health")


@pytest.fixture(params=["autostart", "restart"])
def isolated_mcp(request, tmp_path):
    with _isolated_mcp(tmp_path, request.param) as runtime:
        yield runtime


def _accept_blocking_peer(listener: socket.socket) -> socket.socket:
    connection, _ = listener.accept()
    connection.settimeout(5)
    return connection


@pytest.mark.parametrize("start_path", ["autostart", "restart"])
def test_api_does_not_inherit_the_launching_session_env(tmp_path, start_path):
    """The MCP host holds a session's inbox token and identity; the API it starts must not.

    Claude Code puts those variables in every MCP server's environment. Both ways an
    MCP server starts the API (autostart, os_restart_api) have to hand it a scrubbed
    environment: the API's initial environment block is read from the kernel, so a
    later clean-up inside the API process would not make this pass.
    """
    # Imported here: this file also runs as the MCP host script, where tests/ is not on the path.
    from testlib import FAKE_SESSION_ENV, initial_env_names

    with _isolated_mcp(tmp_path, start_path, extra_env=FAKE_SESSION_ENV) as runtime:
        _, parent_identity, api_identity, _, _ = runtime
        host_names = initial_env_names(parent_identity.pid)
        api_names = initial_env_names(api_identity.pid)
    assert set(FAKE_SESSION_ENV) <= host_names
    assert not set(FAKE_SESSION_ENV) & api_names, sorted(set(FAKE_SESSION_ENV) & api_names)
    assert {"HOME", "TMPDIR", "AITEAM_DB_PATH", "PYTHONPATH"} <= api_names


@pytest.mark.parametrize("exit_mode", ["group_sigterm", "eof"])
def test_api_survives_mcp_exit_and_remains_stoppable(isolated_mcp, exit_mode):
    from aiteam.runtime.listeners import listener_pids

    parent, parent_identity, api_identity, port, pid_file = isolated_mcp
    _assert_stdin_is_devnull(api_identity)
    if exit_mode == "group_sigterm":
        assert parent_identity.live() is not None and api_identity.live() is not None
        assert os.getpgid(parent.pid) == parent.pid != os.getpgrp()
        members = _group_members(parent.pid)
        assert parent.pid in members and members <= {parent.pid, api_identity.pid}
        os.killpg(parent.pid, signal.SIGTERM)
        parent.wait(timeout=10)
        time.sleep(0.5)
    else:
        parent.stdin.close()
        assert parent.wait(timeout=10) == 0

    assert api_identity.live() is not None, "MCP process-group exit stopped the shared API"
    assert _request(port, "/api/health")["status"] == "ok"
    assert int(pid_file.read_text()) == api_identity.pid
    assert os.getpgid(api_identity.pid) == api_identity.pid
    assert os.getsid(api_identity.pid) == api_identity.pid
    assert api_identity.live() is not None
    assert listener_pids(port) == {api_identity.pid}
    response = _request(port, "/api/system/shutdown", post=True)
    assert response["success"] and response["pid"] == api_identity.pid
    assert _wait_for(lambda: api_identity.live() is None)
    assert _wait_for(lambda: not _request(port, "/api/health"))


def test_api_survives_closing_the_terminal_pane_that_started_it(isolated_mcp):
    """Closing the terminal pane whose session started the OS service leaves the service running.

    A terminal host ends a pane by signalling every process it finds under the pane by
    parent PID; a new session or process group does not take a process out of that set
    (task 9b734c07: a production API ended this way, seven minutes without a service).
    The MCP host stands in for the pane's root.
    """
    parent, parent_identity, api_identity, port, _ = isolated_mcp
    assert parent_identity.live() is not None and api_identity.live() is not None

    signalled = _close_pane(psutil.Process(parent.pid))
    parent.wait(timeout=10)

    assert api_identity.live() is not None, f"closing the pane ended the API it started: signalled {signalled}"
    health = _request(port, "/api/health")
    assert health["status"] == "ok" and health["pid"] == api_identity.pid
    assert api_identity.pid not in signalled


@pytest.mark.parametrize("exit_mode", ["eof_waiting", "eof_buffered", "cancel_then_eof"])
def test_waiting_stdio_request_releases_on_cancel_or_eof(blocking_mcp, exit_mode):
    (process, identity, api_identity, port, _), listener = blocking_mcp
    _send_rpc(process, {"jsonrpc": "2.0", "method": "notifications/initialized"})
    _send_rpc(process, {
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "test_block_until_released", "arguments": {"port": listener.getsockname()[1]}},
    })
    with _accept_blocking_peer(listener) as blocked:
        assert identity.live() is not None
        if exit_mode == "cancel_then_eof":
            _send_rpc(process, {
                "jsonrpc": "2.0", "method": "notifications/cancelled",
                "params": {"requestId": 2, "reason": "Isolated lifecycle test"},
            })
            cancelled = _read_rpc(process)
            assert cancelled["id"] == 2 and "cancelled" in cancelled["error"]["message"]
            assert identity.live() is not None
            assert blocked.recv(1) == b""
            _send_rpc(process, {
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "channel_unread", "arguments": {
                    "reader": "receiver", "project_id": "lifecycle-project",
                }},
            })
            resumed = _read_rpc(process)
            assert resumed["id"] == 3 and resumed["result"]["structuredContent"]["success"]
        elif exit_mode == "eof_buffered":
            _send_rpc(process, {"jsonrpc": "2.0", "id": 3, "method": "ping"})
        started = time.monotonic()
        process.stdin.close()
        assert process.wait(timeout=5) == 0
        assert identity.live() is None
        assert blocked.recv(1) == b""
        assert api_identity.live() is not None and _request(port, "/api/health")["status"] == "ok"
        print(json.dumps({"case": exit_mode, "mcp_pid": process.pid, "returncode": process.returncode,
                          "exit_seconds": round(time.monotonic() - started, 3)}))


@pytest.mark.parametrize("host_exit", ["normal", "sigkill"])
def test_mcp_exits_when_stdio_host_exits(tmp_path, host_exit):
    with _isolated_mcp(tmp_path, "autostart") as runtime:
        _, _, api_identity, port, _ = runtime
        env = api_identity.live().environ()
        env["AITEAM_API_URL"] = f"http://127.0.0.1:{port}"
        host_program = """
import json, os, subprocess, sys
import psutil
print(json.dumps({"ready_pid": os.getpid()}), flush=True)
if sys.stdin.buffer.readline() != b"START\\n":
    raise SystemExit(0)
child = subprocess.Popen(
    [psutil.Process().exe(), "-m", "aiteam.mcp.server"],
    stdin=subprocess.PIPE, stdout=sys.stdout, stderr=sys.stderr,
)
print(json.dumps({"child_pid": child.pid}), flush=True)
for line in sys.stdin.buffer:
    if line == b"EXIT\\n":
        break
    child.stdin.write(line)
    child.stdin.flush()
"""
        host_identity = None
        child_identity = None
        with ExitStack() as cleanup:
            with (tmp_path / "host-mcp-stderr.log").open("wb") as stderr:
                host = subprocess.Popen(
                    [psutil.Process().exe(), "-c", host_program],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
                    cwd=tmp_path, env=env, start_new_session=True,
                )
            cleanup.callback(host.stdout.close)
            cleanup.callback(lambda: _stop_owned(child_identity))
            cleanup.callback(lambda: _finish_parent(host, host_identity))
            host_identity = ProcessIdentity.capture_gated(host, tmp_path)
            host.stdin.write(b"START\n")
            host.stdin.flush()
            child_pid = _read_rpc(host)["child_pid"]
            child_identity = ProcessIdentity.capture(child_pid, tmp_path)
            assert child_identity.live().ppid() == host.pid
            _initialize_mcp(host, mcp=child_identity, stderr_log=tmp_path / "host-mcp-stderr.log")
            started = time.monotonic()
            if host_exit == "sigkill":
                host_identity.live().send_signal(signal.SIGKILL)
            else:
                host.stdin.write(b"EXIT\n")
                host.stdin.flush()
            assert host.wait(timeout=5) == (-signal.SIGKILL if host_exit == "sigkill" else 0)
            assert _wait_for(lambda: child_identity.live() is None, 5)
            assert not _group_members(host.pid)
            assert api_identity.live() is not None and _request(port, "/api/health")["status"] == "ok"
            print(json.dumps({"case": "host_" + host_exit, "host_pid": host.pid,
                              "mcp_pid": child_pid, "mcp_exited": True,
                              "exit_seconds": round(time.monotonic() - started, 3)}))


def test_parent_capture_failure_closes_gate_without_starting_api(tmp_path):
    with (
        patch.object(ProcessIdentity, "capture", side_effect=psutil.AccessDenied(0)),
        patch(__name__ + "._finish_parent", wraps=_finish_parent) as finish,
        patch(__name__ + "._stop_owned", wraps=_stop_owned) as stop,
        pytest.raises(psutil.AccessDenied),
    ):
        with _isolated_mcp(tmp_path, "autostart"):
            pytest.fail("The unverified parent must not start the API")

    parent = finish.call_args.args[0]
    assert parent.returncode == 0
    assert parent.stdin.closed and parent.stdout.closed
    assert all(call.args[0] is None for call in stop.call_args_list)
    assert not (tmp_path / "tmp" / "aiteam-api.pid").exists()
    assert not (tmp_path / "data" / "aiteam.db").exists()


def test_cleanup_capture_failure_still_stops_verified_api(tmp_path):
    with (
        patch(__name__ + "._initialize_mcp", side_effect=RuntimeError("injected setup failure")),
        patch.object(psutil.Process, "environ", side_effect=psutil.AccessDenied(0)),
        patch(__name__ + "._finish_parent", wraps=_finish_parent) as finish,
        patch(__name__ + "._stop_owned", wraps=_stop_owned) as stop,
        pytest.raises(psutil.AccessDenied),
    ):
        with _isolated_mcp(tmp_path, "autostart"):
            pytest.fail("The injected setup failure must propagate")

    parent = finish.call_args.args[0]
    assert parent.returncode == 0
    assert parent.stdin.closed and parent.stdout.closed
    identities = [call.args[0] for call in stop.call_args_list if call.args[0] is not None]
    assert identities
    assert all(identity.live() is None for identity in identities)
    assert not _group_members(parent.pid)


def test_parent_recheck_failure_still_waits_and_stops_verified_api(tmp_path, monkeypatch):
    with pytest.raises(AssertionError, match="injected parent identity failure"):
        with _isolated_mcp(tmp_path, "restart") as runtime:
            parent, parent_identity, api_identity, port, _ = runtime
            real_live = ProcessIdentity.live
            real_wait = parent.wait
            waits = 0

            def fail_parent_recheck(identity):
                if identity.pid == parent_identity.pid:
                    raise AssertionError("injected parent identity failure")
                return real_live(identity)

            def first_wait_times_out(*, timeout=None):
                nonlocal waits
                waits += 1
                if waits == 1:
                    raise subprocess.TimeoutExpired(parent.args, timeout)
                return real_wait(timeout=timeout)

            monkeypatch.setattr(ProcessIdentity, "live", fail_parent_recheck)
            monkeypatch.setattr(parent, "wait", first_wait_times_out)

    assert waits >= 2 and parent.poll() is not None
    assert parent.stdin.closed and parent.stdout.closed
    assert real_live(api_identity) is None
    assert not _request(port, "/api/health")


if __name__ == "__main__":
    # EOF before the parent validates this process must not leave an API behind.
    print(json.dumps({"ready_pid": os.getpid()}), flush=True)
    if sys.stdin.buffer.readline() == b"START\n":
        _launch_mcp(int(sys.argv[1]), sys.argv[2])
