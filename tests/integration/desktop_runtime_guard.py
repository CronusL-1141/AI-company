"""Loaded as sitecustomize before an isolated runtime subprocess imports product code."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname

_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
_PATH_CHANGES = {"os.mkdir", "os.remove", "os.rmdir", "os.rename", "os.chmod", "os.link", "os.symlink", "os.utime"}
_SYSTEM_LSOF = {"/usr/sbin/lsof", "/usr/bin/lsof", "/sbin/lsof"}


def install() -> None:
    root = Path(os.environ["DESKTOP_TEST_ROOT"])
    source = Path(os.environ["DESKTOP_TEST_SOURCE"])
    ports = {int(port) for port in os.environ["DESKTOP_TEST_PORTS"].split(",")}
    traces = root / "traces"
    pid = os.getpid()
    python = Path(sys.executable).resolve()
    home = root / "home"
    bootstrap = Path(__file__).parent
    database = Path(os.environ["AITEAM_DB_PATH"]).resolve()
    # A framework Python child can resolve the binary's real prefix and lose
    # the package directory through which pytest imported its dependencies.
    sys.path.extend(path for path in os.environ["DESKTOP_TEST_DEPENDENCIES"].split(os.pathsep)
                    if path and path not in sys.path)
    import psutil

    spec = importlib.util.find_spec("aiteam")
    if not spec or Path(spec.origin or "").resolve() != source / "src/aiteam/__init__.py":
        raise RuntimeError("Child must import the checkout under test")
    locations = ("AITEAM_DATA_DIR", "AITEAM_DB_PATH", "CLAUDE_CONFIG_DIR", "CODEX_HOME")
    if Path.home() != home or any(not Path(os.environ[key]).resolve().is_relative_to(root) for key in locations):
        raise RuntimeError("Child must use the per-test home, configuration and database")

    def record(kind: str, value: str = "", owner: int = pid) -> None:
        with (traces / f"{owner}.{kind}").open("a", encoding="utf-8") as log:
            log.write(value + "\n")

    def deny(action: str) -> None:
        record("denied", action)
        raise PermissionError(f"Desktop test isolation refused {action}")

    def wait_for_release(path: str) -> None:
        release = Path(path)
        deadline = time.monotonic() + 80
        while not release.exists():
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Unreleased test gate: {release.name}")
            time.sleep(0.01)

    def check_path(path) -> None:
        if isinstance(path, (str, bytes, os.PathLike)):
            path = Path(os.fsdecode(path)).resolve()
            if path != Path(os.devnull).resolve() and not path.is_relative_to(root):
                deny(f"write outside temporary directory: {path}")

    def check_spawn(executable, arguments, env) -> None:
        command = list(arguments) if isinstance(arguments, (list, tuple)) else []
        if command == ["/usr/sbin/ioreg", "-rd1", "-c", "IOPlatformExpertDevice"]:
            # Workflow backup is unrelated to service startup. Let its real
            # hardware discovery handle the missing utility without reading the Mac.
            raise FileNotFoundError("Hardware discovery is unavailable in the test environment")
        program = os.fsdecode(executable)
        if program in _SYSTEM_LSOF and command and command[0] == program:
            if command[1:] == ["-w", "-F", "pc", "--", str(database)]:
                return  # Verify the PID holding this test's database before stop or restart.
            if any(command[1:] == ["-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fpn"] for port in ports):
                return  # Read only the listeners for an address reserved in this test.
        if Path(program).resolve() != python:
            deny(f"external executable: {Path(program).name}")
        if (command[1:4] == ["-I", "-B", "-S"]
                and Path(command[4]).resolve() == source / "src/aiteam/runtime/detach.py"):
            # It runs without this guard and does one thing: start the command after its descriptor list.
            return check_spawn(command[6], command[6:], env)
        env = os.environ if env is None else env
        path = env.get("PYTHONPATH", "").split(os.pathsep)
        if (not command or not path or path[0] != str(bootstrap)
                or env.get("HOME") != str(home)
                or env.get("DESKTOP_TEST_ROOT") != str(root)
                or any(arg in {"-E", "-I", "-s", "-S"} for arg in arguments[1:2])):
            deny("Python subprocess without the isolation bootstrap")

    def check_signal(target: int, signum: int) -> None:
        if not signum or target == pid:
            return
        try:
            created = float((traces / f"{target}.process").read_text().splitlines()[0])
            if psutil.Process(target).create_time() == created:
                return
        except (OSError, ValueError, IndexError, psutil.Error):
            pass
        deny(f"signal to untracked process {target}")

    def audit(event: str, args: tuple) -> None:
        if event in {"socket.connect", "socket.bind"}:
            address = args[1]
            allowed = ports | {0} if event == "socket.bind" else ports
            if event == "socket.bind" and isinstance(address, tuple) and address[:2] == ("::1", 0):
                return  # asyncio probes whether IPv6 loopback is available.
            if not isinstance(address, tuple) or address[0] != "127.0.0.1" or address[1] not in allowed:
                deny(f"{event} to {address!r}")
            if event == "socket.connect" and os.environ.get("DESKTOP_TEST_TRACE_CONNECT"):
                record("connect", str(address[1]))
        elif event in {"socket.getaddrinfo", "socket.gethostbyname"} and args[0] != "127.0.0.1":
            deny("DNS lookup outside numeric test loopback")
        elif event == "open" and args[2] & _WRITE_FLAGS:
            check_path(args[0])
        elif event in _PATH_CHANGES:
            for path in args[:2]:
                check_path(path)
        elif event == "sqlite3.connect" and args[0] != ":memory:":
            database_path = os.fsdecode(args[0])
            if database_path.startswith("file:"):
                uri = urlsplit(database_path)
                if uri.netloc not in ("", "localhost"):
                    deny(f"SQLite URI with external authority: {uri.netloc}")
                database_path = url2pathname(uri.path)
            check_path(database_path)
            record("database", database_path)
            release = os.environ.get("DESKTOP_TEST_DATABASE_GATE")
            if release:
                wait_for_release(release)
        elif event in {"subprocess.Popen", "os.exec", "os.posix_spawn"}:
            check_spawn(args[0], args[1], args[-1])
        elif event in {"os.kill", "os.killpg"}:
            check_signal(*args)
        elif event in {"os.system", "os.startfile", "os.fork", "os.forkpty"}:
            deny(event)

    record("process", str(psutil.Process(pid).create_time()))
    sys.addaudithook(audit)
    sys.desktop_runtime_test_guard = True
    popen = subprocess.Popen.__init__

    def guarded_popen(child, *args, env=None, **kwargs):
        # Source-launched APIs deliberately replace PYTHONPATH. Add only the
        # test bootstrap in front of the path they selected for product code.
        environment = dict(os.environ if env is None else env)
        paths = environment.get("PYTHONPATH", "").split(os.pathsep)
        environment["PYTHONPATH"] = os.pathsep.join([str(bootstrap), *(p for p in paths if p != str(bootstrap))])
        popen(child, *args, env=environment, **kwargs)
        try:
            record("process", str(psutil.Process(child.pid).create_time()), owner=child.pid)
        except psutil.NoSuchProcess:
            pass  # A child which already exited cannot outlive the test.

    subprocess.Popen.__init__ = guarded_popen


if __name__ == "sitecustomize":
    try:
        install()
    except Exception as error:
        print(f"Desktop runtime test isolation failed: {error}", file=sys.stderr, flush=True)
        os._exit(91)  # Python's site loader otherwise logs the error and continues running the command.
