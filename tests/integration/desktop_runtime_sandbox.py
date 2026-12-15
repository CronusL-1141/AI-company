"""Per-test filesystem, loopback addresses and process ownership for runtime tests."""

from __future__ import annotations

import json
import os
import shutil
import site
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import psutil
from testlib import home_env

ROOT = Path(__file__).resolve().parents[2]
GUARD = Path(__file__).with_name("desktop_runtime_guard.py")
TIMEOUT = 60


def wait_for(condition, description: str, timeout: float = TIMEOUT):
    deadline = time.monotonic() + timeout
    while not (result := condition()):
        if time.monotonic() >= deadline:
            raise AssertionError(f"Timed out waiting for {description}")
        time.sleep(0.02)
    return result


def _reserve_port() -> socket.socket:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    return sock


class Sandbox:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.home = self.root / "home"
        self.data = self.home / ".aiteam"
        self.db = self.data / "test.db"
        self.traces = self.root / "traces"
        self.cwd = self.root / "project"
        self.codex = self.home / ".codex"
        self.claude = self.home / ".claude"
        bootstrap = self.root / "python"
        for folder in (self.data, self.traces, self.cwd, self.codex, self.claude, bootstrap):
            folder.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(GUARD, bootstrap / "sitecustomize.py")
        self.primary = _reserve_port()
        self.alternate = _reserve_port()
        self.port = self.primary.getsockname()[1]
        self.other_port = self.alternate.getsockname()[1]
        self.env = {
            "PATH": os.environ.get("PATH", os.defpath),
            **{name: os.environ[name] for name in ("SystemRoot", "WINDIR") if name in os.environ},
            **home_env(self.home),
            "CLAUDE_CONFIG_DIR": str(self.claude),
            "CODEX_HOME": str(self.codex),
            "XDG_CONFIG_HOME": str(self.home / "config"),
            "XDG_CACHE_HOME": str(self.home / "cache"),
            "XDG_DATA_HOME": str(self.home / "data"),
            "XDG_STATE_HOME": str(self.home / "state"),
            "TMPDIR": str(self.root), "TEMP": str(self.root), "TMP": str(self.root),
            "PYTHONPATH": os.pathsep.join((str(bootstrap), str(ROOT / "src"))),
            "PYTHONNOUSERSITE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUTF8": "1",
            "AITEAM_DATA_DIR": str(self.data),
            "AITEAM_DB_PATH": str(self.db),
            "FASTMCP_CHECK_FOR_UPDATES": "off",
            "DESKTOP_TEST_ROOT": str(self.root),
            "DESKTOP_TEST_SOURCE": str(ROOT),
            "DESKTOP_TEST_DEPENDENCIES": os.pathsep.join(site.getsitepackages()),
            "DESKTOP_TEST_PORTS": f"{self.port},{self.other_port}",
        }

    def setup_port(self) -> None:
        observed = self.run(["-c", "from aiteam.paths import api_port_file; print(api_port_file())"])
        assert observed.returncode == 0, observed.stderr
        self.port_file = Path(observed.stdout.strip())
        assert self.port_file.parent == self.data, self.port_file
        self.port_file.write_text(str(self.port), encoding="utf-8")

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def other_url(self) -> str:
        return f"http://127.0.0.1:{self.other_port}"

    @property
    def database_pids(self) -> set[int]:
        return {int(trace.stem) for trace in self.traces.glob("*.database") if trace.stat().st_size}

    def process(self, pid: int) -> psutil.Process | None:
        """Only return a still-live process whose identity was recorded in this box."""
        try:
            created = float((self.traces / f"{pid}.process").read_text().splitlines()[0])
            proc = psutil.Process(pid)
            if proc.create_time() == created and proc.status() != psutil.STATUS_ZOMBIE:
                return proc
        except (FileNotFoundError, IndexError, psutil.NoSuchProcess):
            pass
        return None

    def live_processes(self) -> list[psutil.Process]:
        return [proc for trace in self.traces.glob("*.process") if (proc := self.process(int(trace.stem)))]

    def cleanup(self) -> None:
        self.primary.close()
        self.alternate.close()
        live = self.live_processes()
        for proc in live:
            try:
                proc.terminate()
            except psutil.NoSuchProcess:
                pass
        _, alive = psutil.wait_procs(live, timeout=5)
        for proc in alive:
            try:
                proc.kill()
            except psutil.NoSuchProcess:
                pass
        psutil.wait_procs(alive, timeout=5)
        assert not (stranded := self.live_processes()), f"Unreaped runtime processes: {stranded}"

    def run(self, args: list[str], **overrides: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, *args], cwd=self.cwd, env=self.env | overrides,
                              capture_output=True, text=True, timeout=TIMEOUT)

    @contextmanager
    def spawn(self, args: list[str], **overrides: str):
        with subprocess.Popen([sys.executable, *args], cwd=self.cwd, env=self.env | overrides,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as child:
            try:
                yield child
            finally:
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=5)

    def service(self, action: str, **overrides: str) -> subprocess.CompletedProcess[str]:
        return self.run(["-m", "aiteam", "service", action, "--json"], **overrides)

    def ensure_args(self, url: str) -> list[str]:
        return ["-c", (
            "import sys; from aiteam.runtime import ensure; "
            "result = ensure(url=sys.argv[1], source_root=sys.argv[2]); "
            "print(result.model_dump_json()); sys.exit(not result.ok)"
        ), url, str(ROOT)]


def output_json(result: subprocess.CompletedProcess[str], *, ok: bool = True) -> dict:
    assert (result.returncode == 0) == ok, (result.returncode, result.stdout, result.stderr)
    status = json.loads(result.stdout)
    assert status["ok"] is ok, status
    return status
