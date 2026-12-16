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
import tarfile
import time
import urllib.error
import urllib.request
from contextlib import closing, suppress
from dataclasses import dataclass
from io import BytesIO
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
COLD_START_SECONDS = 15.0

# The CLI should discover published addresses as usual, using this machine's
# port as the default even before the API publishes a record or a port file.
CLI_LAUNCHER = (
    "import runpy, sys\n"
    "from aiteam.hooks import hook_core\n"
    "hook_core.DEFAULT_API_PORT = int(sys.argv.pop(1))\n"
    "runpy.run_module('aiteam', run_name='__main__', alter_sys=True)\n"
)

# A stdio MCP server exactly as a host starts it, with the machine's port as the
# default one. A third argument names an autostart file to run in place of the
# installed one (the frozen v1.18.2 autostart: a client of that release). That
# autostart returns nothing. The stdio server accepts that earlier convention.
MCP_LAUNCHER = (
    "import importlib.machinery, importlib.util, runpy, sys\n"
    "port, wait, autostart = sys.argv[1:4]\n"
    "from aiteam import paths\n"
    "paths.DEFAULT_API_PORT = int(port)\n"
    "if autostart:\n"
    "    loader = importlib.machinery.SourceFileLoader('aiteam.mcp._autostart', autostart)\n"
    "    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))\n"
    "    sys.modules[loader.name] = module\n"
    "    loader.exec_module(module)\n"
    "from aiteam.mcp import _autostart\n"
    "_autostart._DEFAULT_PORT = int(port)\n"
    "_autostart._UNANSWERED_API_WAIT_SECONDS = float(wait)\n"
    "del sys.argv[1:]\n"
    "runpy.run_module('aiteam.mcp.server', run_name='__main__')\n"
)

# One MCP session's startup and nothing else: the same autostart in a process of
# its own with its own TMPDIR, parked until testlib.release_together opens the gate.
AUTOSTART_DRIVER = PARK_ON_GATE + (
    "import logging\n"
    "logging.basicConfig(level=logging.INFO, stream=sys.stderr)\n"
    "port, wait, tmpdir, gate = sys.argv[1:5]\n"
    "os.environ['TMPDIR'] = tmpdir\n"
    "import tempfile\n"
    "tempfile.tempdir = None\n"
    "from aiteam import paths\n"
    "paths.DEFAULT_API_PORT = int(port)\n"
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
            "AITEAM_DATA_DIR": str(self.data), "AITEAM_DB_PATH": str(self.database),
            "PYTHONPATH": str(pythonpath or SOURCE), "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1", "NO_PROXY": "*", "FASTMCP_CHECK_FOR_UPDATES": "off",
            "PATH": os.environ.get("PATH", os.defpath),
        }

    # --- the API ---
    def start_api(self, *, tmpdir: str = "tmp-api", source: Path = SOURCE) -> subprocess.Popen:
        """Start the API directly and wait for it to answer on this machine's port."""
        process = self.launch_api(tmpdir=tmpdir, source=source)
        self.wait_answering(process)
        return process

    def launch_api(self, *, tmpdir: str = "tmp-api", source: Path = SOURCE) -> subprocess.Popen:
        """Start uvicorn directly as if invoked at a terminal, bypassing launcher safeguards."""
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
        assert port != 8000
        (self.data / "api_port.txt").write_text(str(port))

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def service_record(self) -> Path:
        return self.data / "api-runtime.json"

    def cli(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-c", CLI_LAUNCHER, str(self.port), *args], cwd=self.root,
                              env=self.env("tmp-cli"), capture_output=True, text=True, timeout=API_BOOT_GUARD_S)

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
                argv = process.cmdline()
                module = argv[2] if len(argv) > 2 and argv[1] == "-m" else ""
                if (module == "aiteam.runtime.serve" or api_stand_in.API_APP in argv
                        or (module == "aiteam" and argv[3:4] == ["up"])):
                    found.add(process.pid)
        return found

    def listeners(self, port: int | None = None) -> set[int]:
        """Kernel listeners independently of the launch command and runtime record."""
        port = port or self.port
        assert port != 8000
        if sys.platform == "darwin":
            found = subprocess.run(["/usr/sbin/lsof", "-nP", "-t", f"-iTCP:{port}", "-sTCP:LISTEN"],
                                   capture_output=True, text=True, timeout=15)
            assert found.returncode in (0, 1) and not found.stderr, found.stderr
            return {int(pid) for pid in found.stdout.splitlines()}
        return {conn.pid for conn in psutil.net_connections(kind="tcp")
                if conn.pid is not None and conn.laddr.port == port and conn.status == psutil.CONN_LISTEN}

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
                        and process.status() not in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD)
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
    tmp_path = tmp_path.resolve()
    home = tmp_path / "home"
    data = home / ".aiteam"
    data.mkdir(parents=True)  # an installed machine: the API never starts without one
    port = api_stand_in.free_port()
    assert port != 8000
    built = Machine(tmp_path, home, data, port)
    try:
        yield built
    finally:
        built.reap()
        assert not built._own_processes()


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


def legacy_install(directory: Path) -> Path:
    """The tagged package, including the API that the frozen launcher would spawn."""
    archive = subprocess.run(["git", "archive", "v1.18.2", "src/aiteam", "scripts/codex_runtime.py"],
                             cwd=ROOT, capture_output=True, timeout=30)
    if archive.returncode != 0:
        details = archive.stderr.decode(errors="replace")
        if "not a valid object name" in details:
            pytest.skip("v1.18.2 tag unavailable in this checkout")
        pytest.fail(details, pytrace=False)
    with tarfile.open(fileobj=BytesIO(archive.stdout)) as files:
        files.extractall(directory, filter="data")
    source = directory / "src"
    tagged = source / "aiteam" / "mcp" / "_autostart.py"
    assert tagged.read_bytes() == FROZEN_V1_18_2_AUTOSTART.read_bytes()
    (directory / "plugin").symlink_to(ROOT / "plugin")
    return source


def set_version(source: Path, version: str) -> None:
    """The version the installation at *source* reports from now on (an upgrade landing on disk)."""
    init = source / "aiteam" / "__init__.py"
    lines = [f'__version__ = "{version}"' if line.startswith("__version__") else line
             for line in init.read_text(encoding="utf-8").splitlines()]
    init.write_text("\n".join(lines) + "\n", encoding="utf-8")


def autostart(machine: Machine, tmpdir: str, *, source: Path = SOURCE,
              wait: float | None = None) -> subprocess.CompletedProcess:
    """One MCP session's startup (the autostart alone) from the installation at *source*."""
    return subprocess.run([sys.executable, "-c", AUTOSTART_DRIVER, str(machine.port),
                           str(COLD_START_SECONDS if wait is None else wait),
                           str(machine.root / tmpdir), ""],
                          cwd=machine.root, env=machine.env(tmpdir, pythonpath=source),
                          capture_output=True, text=True, timeout=API_BOOT_GUARD_S)


def autostart_command(machine: Machine, tmpdir: Path, gate: Path, *, wait: float = WAIT_SECONDS) -> list[str]:
    """The autostart of one session for testlib.release_together."""
    tmpdir.mkdir(exist_ok=True)
    return [sys.executable, "-c", AUTOSTART_DRIVER, str(machine.port), str(wait), str(tmpdir), str(gate)]


class StdioMCP:
    """A stdio MCP server process and its JSON-RPC lines; *env* adds to the machine's environment."""

    def __init__(self, machine: Machine, tmpdir: str, *, source: Path = SOURCE, autostart_file: Path | None = None,
                 env: dict[str, str] | None = None,
                 wait: float | None = None, default_port: int | None = None):
        port = machine.port if default_port is None else default_port
        assert port != 8000
        self.stderr_path = machine.root / f"mcp-{tmpdir}.log"
        with self.stderr_path.open("wb") as stderr:
            self.process = subprocess.Popen(
                [sys.executable, "-c", MCP_LAUNCHER, str(port), str(WAIT_SECONDS if wait is None else wait),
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
        assert "structuredContent" in reply["result"], (name, reply["result"])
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


def codex_helper(machine: Machine, *, fixed_port: int | None = None) -> subprocess.CompletedProcess:
    """The Codex HTTP MCP connection helper, allowed to start the API on demand."""
    port = machine.port if fixed_port is None else fixed_port
    assert port != 8000
    return subprocess.run(
        [sys.executable, str(HELPER), "--api-url", f"http://127.0.0.1:{port}", "--runtime-script", str(RUNTIME),
         "--runtime-dir", str(machine.root / "codex-runtime")],
        cwd=machine.root, env=machine.env("tmp-codex"), capture_output=True, text=True, timeout=120)


def channel_messages(port: int, channel: str) -> list[str]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(f"http://127.0.0.1:{port}/api/channels/{channel}/messages", timeout=30) as response:
        return [message["content"] for message in json.load(response)["data"]]


def http(port: int, path: str, headers: dict[str, str] | None = None,
         *, payload: dict | None = None) -> tuple[int, dict]:
    """Read a JSON endpoint, or POST a fixture payload to it."""
    assert port != 8000
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data,
                                     headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with opener.open(request, timeout=30) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        with error:
            body = error.read()
        return error.code, json.loads(body or b"{}")
