"""An isolated machine for the shared local service's acceptance cases
(docs/shared-local-service-design.md 7.1, 7.2).

Its own HOME and data directory, a TMPDIR per starter, a random loopback port in
the role of the default port, and the real API (``aiteam.api.app``). What the cases
read back crosses the persistence boundary: the port file, the diagnostics journal
every process writes into the data directory, the database file, and the process
table. Nothing here touches the developer's data directory or port 8000.
"""

from __future__ import annotations

import json
import os
import selectors
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from contextlib import closing, suppress
from dataclasses import dataclass
from pathlib import Path

import api_stand_in
import psutil
import pytest
from testlib import PARK_ON_GATE

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "src"
FROZEN_V1_18_2_AUTOSTART = ROOT / "tests" / "fixtures" / "release-v1.18.2" / "_autostart.py.txt"
HELPER = SOURCE / "aiteam" / "mcp" / "http_headers.py"
RUNTIME = ROOT / "scripts" / "codex_runtime.py"
# Upper bound on a real API's boot on a loaded machine; the wait ends as soon as it answers.
API_BOOT_GUARD_S = 120
# The wait for a silent API, scaled down from the product's 15s.
WAIT_SECONDS = 3.0

# A stdio MCP server exactly as a host starts it, with the machine's port as the
# default one. A third argument names an autostart file to run in place of the
# installed one (the frozen v1.18.2 autostart: a client of that release). That
# autostart returns nothing and its server always ran the startup queries: the
# current server is told it holds nothing.
MCP_LAUNCHER = (
    "import importlib.machinery, importlib.util, runpy, sys\n"
    "port, wait, autostart = sys.argv[1], sys.argv[2], sys.argv[3]\n"
    "if autostart:\n"
    "    loader = importlib.machinery.SourceFileLoader('aiteam.mcp._autostart', autostart)\n"
    "    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))\n"
    "    sys.modules[loader.name] = module\n"
    "    loader.exec_module(module)\n"
    "    import types\n"
    "    released = module._ensure_api_running\n"
    "    module._ensure_api_running = lambda: released() or types.SimpleNamespace(held=False, held_message='')\n"
    "from aiteam.mcp import _autostart\n"
    "_autostart._DEFAULT_PORT = int(port)\n"
    "_autostart._UNANSWERED_API_WAIT_SECONDS = float(wait)\n"
    "del sys.argv[1:]\n"
    "runpy.run_module('aiteam.mcp.server', run_name='__main__')\n"
)

# One MCP session's startup and nothing else: the same autostart in a process of
# its own with its own TMPDIR, parked until testlib.release_together opens the gate.
AUTOSTART_DRIVER = PARK_ON_GATE + (
    "port, wait, tmpdir, gate = sys.argv[1:5]\n"
    "os.environ['TMPDIR'] = tmpdir\n"
    "import tempfile\n"
    "tempfile.tempdir = None\n"
    "from aiteam.mcp import _autostart\n"
    "_autostart._DEFAULT_PORT = int(port)\n"
    "_autostart._UNANSWERED_API_WAIT_SECONDS = float(wait)\n"
    "if gate:\n"
    "    park_on_gate(gate)\n"
    "_autostart._ensure_api_running()\n"
)

# A member at work, written the way the API writes it (the repository), into the
# machine's database while its API runs.
_SEED_BUSY_MEMBER = (
    "import asyncio, json\n"
    "from aiteam.storage.repository import StorageRepository\n"
    "async def main():\n"
    "    repo = StorageRepository()\n"
    "    team = await repo.create_team(name='shared-service-team', mode='coordinate')\n"
    "    agent = await repo.create_agent(team.id, 'Leader', 'leader')\n"
    "    await repo.update_agent(agent.id, status='busy', current_task='T-at-work')\n"
    "    print(json.dumps({'agent_id': agent.id}))\n"
    "asyncio.run(main())\n"
)


@dataclass
class Machine:
    root: Path
    home: Path
    data: Path
    port: int

    # --- environment ---
    def env(self, tmpdir: str, *, pythonpath: Path | str | None = None) -> dict[str, str]:
        directory = self.root / tmpdir
        directory.mkdir(exist_ok=True)
        return {
            "HOME": str(self.home), "TMPDIR": str(directory), "CODEX_HOME": str(self.home / ".codex"),
            "PYTHONPATH": str(pythonpath or SOURCE), "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1", "NO_PROXY": "*", "FASTMCP_CHECK_FOR_UPDATES": "off",
            "PATH": os.environ.get("PATH", os.defpath),
        }

    # --- the API ---
    def start_api(self, *, tmpdir: str = "tmp-api", source: Path = SOURCE) -> subprocess.Popen:
        """The real API from *source* on this machine's port, launched as the autostart launches it."""
        process = self.launch_api(tmpdir=tmpdir, source=source)
        self.wait_answering(process)
        return process

    def launch_api(self, *, tmpdir: str = "tmp-api", source: Path = SOURCE) -> subprocess.Popen:
        with (self.root / "api-stderr.log").open("ab") as stderr:
            return subprocess.Popen(api_stand_in.command(self.port), cwd=self.root,
                                    env=self.env(tmpdir, pythonpath=source), stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=stderr, start_new_session=True)

    def wait_answering(self, process: subprocess.Popen | None = None) -> dict:
        deadline = time.monotonic() + API_BOOT_GUARD_S
        while time.monotonic() < deadline:
            answer = api_stand_in.health(self.port)
            if answer:
                return answer
            if process is not None and process.poll() is not None:
                break
            time.sleep(0.1)
        pytest.fail(f"The isolated API did not answer (exit {process and process.poll()}):\n"
                    + self.stderr_tail(), pytrace=False)

    def stop_api(self, process: subprocess.Popen) -> None:
        """A graceful stop (SIGTERM: uvicorn runs the lifespan shutdown)."""
        process.terminate()
        process.wait(timeout=30)

    def stderr_tail(self) -> str:
        path = self.root / "api-stderr.log"
        return path.read_text(errors="replace")[-3000:] if path.exists() else ""

    # --- what is on disk and in the process table ---
    def register(self, port: int) -> None:
        (self.data / "api_port.txt").write_text(str(port))

    def port_file(self) -> str | None:
        path = self.data / "api_port.txt"
        return path.read_text() if path.exists() else None

    @property
    def database(self) -> Path:
        return self.data / "aiteam.db"

    def api_processes(self) -> set[int]:
        """Live processes of this machine running an API (the real one or a stand-in)."""
        found = set()
        for process in self._own_processes():
            with suppress(psutil.Error):
                if (api_stand_in.API_APP in process.cmdline()
                        and process.status() not in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD)):
                    found.add(process.pid)
        return found

    def events(self, name: str, **matching) -> list[dict]:
        """The *name* events (with *matching* fields) every process of the machine journaled."""
        found = []
        for journal in sorted((self.data / "diagnostics").glob("runtime-*.jsonl*")):
            for line in journal.read_text(encoding="utf-8").splitlines():
                with suppress(ValueError):
                    entry = json.loads(line)
                    if entry.get("event") == name and all(entry.get(k) == v for k, v in matching.items()):
                        found.append(entry)
        return found

    def debug_log(self) -> str:
        path = self.data / "mcp-debug.log"
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def seed_busy_member(self) -> str:
        """A member at work with a current task, written while the API runs; its id."""
        result = subprocess.run([sys.executable, "-c", _SEED_BUSY_MEMBER], cwd=self.root,
                                env=self.env("tmp-seed"), capture_output=True, text=True, timeout=120)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout.strip().splitlines()[-1])["agent_id"]

    def member(self, agent_id: str) -> tuple[str, str | None]:
        """(status, current_task) as the database file holds them, read by another connection."""
        with closing(sqlite3.connect(f"file:{self.database}?mode=ro", uri=True, timeout=30)) as connection:
            return connection.execute("SELECT status, current_task FROM agents WHERE id = ?",
                                      (agent_id,)).fetchone()

    def register_project(self, name: str = "shared-service") -> str:
        """A project whose root is the directory the machine's sessions start in; its id."""
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/projects", method="POST",
            data=json.dumps({"name": name, "root_path": str(self.root)}).encode(),
            headers={"Content-Type": "application/json"})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=30) as response:
            return json.load(response)["data"]["id"]

    def stored_messages(self, channel: str) -> list[tuple[str, str | None]]:
        """(content, project_id) of the channel's messages, as the database file holds them."""
        with closing(sqlite3.connect(f"file:{self.database}?mode=ro", uri=True, timeout=30)) as database:
            return database.execute("SELECT content, project_id FROM channel_messages WHERE channel = ? "
                                    "ORDER BY created_at", (channel,)).fetchall()

    # --- teardown ---
    def _own_processes(self) -> list[psutil.Process]:
        found = []
        for process in psutil.process_iter():
            with suppress(psutil.Error, OSError):
                if (process.pid != os.getpid() and process.uids().real == os.getuid()
                        and process.environ().get("HOME") == str(self.home)):
                    found.append(process)
        return found

    def reap(self) -> list[int]:
        """Stop every process this machine still runs (a stopped one is continued first)."""
        found = self._own_processes()
        for process in found:
            with suppress(psutil.Error):
                process.send_signal(signal.SIGCONT)
                process.send_signal(signal.SIGTERM)
        _, alive = psutil.wait_procs(found, timeout=8)
        for process in alive:
            with suppress(psutil.Error):
                process.kill()
        psutil.wait_procs(alive, timeout=5)
        return [process.pid for process in found]


@pytest.fixture
def machine(tmp_path):
    home = tmp_path / "home"
    data = home / ".aiteam"
    data.mkdir(parents=True)  # an installed machine: the API never starts without one
    built = Machine(tmp_path, home, data, api_stand_in.free_port())
    try:
        yield built
    finally:
        built.reap()


def eventually(predicate, timeout: float):
    """The first true result of *predicate* within *timeout*, else its last result."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(0.1)
    return predicate()


def wait_until(predicate, timeout: float, what: str):
    """eventually(), failing the test (not as an assertion) when it never holds."""
    result = eventually(predicate, timeout)
    if not result:
        pytest.fail(f"Timed out after {timeout}s waiting for {what}", pytrace=False)
    return result


def stop_process(pid: int) -> None:
    """SIGSTOP: the process keeps its listening socket and stops answering, as a hung API does."""
    os.kill(pid, signal.SIGSTOP)
    wait_until(lambda: psutil.Process(pid).status() == psutil.STATUS_STOPPED, 10, f"process {pid} to stop")


def other_install(directory: Path, version: str) -> Path:
    """A second installation of this checkout's code at *directory*, reporting *version*
    (another Python, the desktop package): its own code location. Returns its source root."""
    source = directory / "src"
    shutil.copytree(SOURCE / "aiteam", source / "aiteam", ignore=shutil.ignore_patterns("__pycache__"))
    set_version(source, version)
    (directory / "plugin").symlink_to(ROOT / "plugin")  # shipped templates beside the checkout
    return source


def set_version(source: Path, version: str) -> None:
    """The version the installation at *source* reports from now on (an upgrade landing on disk)."""
    init = source / "aiteam" / "__init__.py"
    lines = [f'__version__ = "{version}"' if line.startswith("__version__") else line
             for line in init.read_text(encoding="utf-8").splitlines()]
    init.write_text("\n".join(lines) + "\n", encoding="utf-8")


def autostart(machine: Machine, tmpdir: str, *, source: Path = SOURCE) -> subprocess.CompletedProcess:
    """One MCP session's startup (the autostart alone) from the installation at *source*."""
    return subprocess.run([sys.executable, "-c", AUTOSTART_DRIVER, str(machine.port), str(WAIT_SECONDS),
                           str(machine.root / tmpdir), ""],
                          cwd=machine.root, env=machine.env(tmpdir, pythonpath=source),
                          capture_output=True, text=True, timeout=API_BOOT_GUARD_S)


def autostart_command(machine: Machine, tmpdir: Path, gate: Path) -> list[str]:
    """The autostart of one session for testlib.release_together."""
    tmpdir.mkdir(exist_ok=True)
    return [sys.executable, "-c", AUTOSTART_DRIVER, str(machine.port), str(WAIT_SECONDS), str(tmpdir), str(gate)]


class StdioMCP:
    """A stdio MCP server process and its JSON-RPC lines; *env* adds to the machine's environment."""

    def __init__(self, machine: Machine, tmpdir: str, *, source: Path = SOURCE, autostart_file: Path | None = None,
                 env: dict[str, str] | None = None):
        self.stderr_path = machine.root / f"mcp-{tmpdir}.log"
        with self.stderr_path.open("wb") as stderr:
            self.process = subprocess.Popen(
                [sys.executable, "-c", MCP_LAUNCHER, str(machine.port), str(WAIT_SECONDS),
                 str(autostart_file or "")],
                cwd=machine.root, env={**machine.env(tmpdir, pythonpath=source), **(env or {})},
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr, start_new_session=True)
        self.next_id = 0

    def request(self, method: str, params: dict, timeout: float = 120) -> dict:
        self.next_id += 1
        self.process.stdin.write((json.dumps({"jsonrpc": "2.0", "id": self.next_id, "method": method,
                                              "params": params}) + "\n").encode())
        self.process.stdin.flush()
        with selectors.DefaultSelector() as selector:
            selector.register(self.process.stdout, selectors.EVENT_READ)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if selector.select(timeout=0.2):
                    line = self.process.stdout.readline()
                    if not line:
                        break
                    reply = json.loads(line)
                    if reply.get("id") == self.next_id:
                        return reply
                elif self.process.poll() is not None:
                    break
        pytest.fail(f"No reply to {method}: " + self.stderr_path.read_text(errors="replace")[-3000:],
                    pytrace=False)

    def initialize(self) -> None:
        reply = self.request("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                            "clientInfo": {"name": "shared-service-test", "version": "1"}})
        assert "result" in reply, reply
        self.process.stdin.write(b'{"jsonrpc": "2.0", "method": "notifications/initialized"}\n')
        self.process.stdin.flush()

    def call_tool(self, name: str, arguments: dict) -> dict:
        reply = self.request("tools/call", {"name": name, "arguments": arguments})
        return reply["result"]["structuredContent"]

    def answer(self, name: str, arguments: dict) -> dict:
        """What the host reads back: the structured answer, or an error result's text."""
        result = self.request("tools/call", {"name": name, "arguments": arguments})["result"]
        return {"tool_error": result["content"][0]["text"]} if result.get("isError") else result["structuredContent"]

    def close(self) -> None:
        with suppress(OSError):
            self.process.stdin.close()
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=5)
        self.process.stdout.close()


def codex_helper(machine: Machine) -> subprocess.CompletedProcess:
    """The Codex HTTP MCP connection helper, allowed to start the API on demand."""
    url = f"http://127.0.0.1:{machine.port}"
    return subprocess.run(
        [sys.executable, str(HELPER), "--api-url", url, "--runtime-script", str(RUNTIME),
         "--runtime-dir", str(machine.root / "codex-runtime")],
        cwd=machine.root, env=machine.env("tmp-codex"), capture_output=True, text=True, timeout=120)


def channel_messages(port: int, channel: str) -> list[str]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(f"http://127.0.0.1:{port}/api/channels/{channel}/messages", timeout=30) as response:
        return [message["content"] for message in json.load(response)["data"]]


def http(port: int, path: str, headers: dict[str, str] | None = None) -> tuple[int, dict]:
    """GET *path* on the machine's API: (status, JSON body), error statuses included."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers=headers or {})
    try:
        with opener.open(request, timeout=30) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        with error:
            body = error.read()
        return error.code, json.loads(body or b"{}")
