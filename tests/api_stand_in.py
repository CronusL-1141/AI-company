"""A loopback stand-in for the OS API that runs under the API's own command line.

``write(directory)`` puts it there as ``uvicorn.py``; with that directory first on
PYTHONPATH, ``python -m uvicorn aiteam.api.app:create_app ...`` runs the stand-in, so
the autostart's identity check (the command line) takes it for the API. It answers
every GET with ``{"status": "ok", "version": FAKE_API_VERSION}``. Its listen backlog
is uvicorn's: a stopped (SIGSTOP) stand-in keeps completing connections the way a
stopped API does, where HTTPServer's default backlog of 5 would soon refuse them and
pass for a free port.

Standard library only, like testlib.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from http.client import HTTPException
from pathlib import Path

API_APP = "aiteam.api.app:create_app"

_SOURCE = (
    "import http.server, json, os, sys\n"
    "VERSION = os.environ['FAKE_API_VERSION']\n"
    "class Handler(http.server.BaseHTTPRequestHandler):\n"
    "    def do_GET(self):\n"
    "        body = json.dumps({'status': 'ok', 'version': VERSION}).encode()\n"
    "        self.send_response(200)\n"
    "        self.send_header('Content-Type', 'application/json')\n"
    "        self.send_header('Content-Length', str(len(body)))\n"
    "        self.end_headers()\n"
    "        self.wfile.write(body)\n"
    "    def log_message(self, *args):\n"
    "        pass\n"
    "class Server(http.server.HTTPServer):\n"
    "    request_queue_size = 2048\n"
    "port = int(sys.argv[sys.argv.index('--port') + 1])\n"
    "Server(('127.0.0.1', port), Handler).serve_forever()\n"
)


def write(directory: Path) -> Path:
    """Write the stand-in into *directory* as uvicorn.py; return the directory."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "uvicorn.py").write_text(_SOURCE, encoding="utf-8")
    return directory


def command(port: int, *, python: str = sys.executable, flags: tuple[str, ...] = ()) -> list[str]:
    """The command line the autostart launches the API with; interpreter *flags*
    (``-u``) give a form its identity check does not recognize."""
    return [python, *flags, "-m", "uvicorn", API_APP, "--host", "127.0.0.1", "--port", str(port), "--factory"]


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def health(port: int, timeout: float = 0.5) -> dict | None:
    """GET /api/health on *port* without any proxy; None when nothing answers, or a stopping API breaks off."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/api/health", timeout=timeout) as response:
            return json.loads(response.read())
    except (OSError, ValueError, HTTPException):
        return None


def start(directory: Path, port: int, *, version: str, env: dict[str, str] | None = None,
          cwd: Path | None = None, flags: tuple[str, ...] = ()) -> subprocess.Popen:
    """Run the stand-in from *directory* on *port* until it answers."""
    child_env = {**(env if env is not None else os.environ), "FAKE_API_VERSION": version,
                 "PYTHONPATH": str(directory)}
    process = subprocess.Popen(command(port, flags=flags), cwd=cwd or directory, env=child_env,
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if health(port, timeout=0.2):
            return process
        if process.poll() is not None:
            break
        time.sleep(0.02)
    stop(process)
    raise RuntimeError(f"API stand-in on port {port} did not start (exit {process.poll()})")


def stop(process: subprocess.Popen) -> None:
    """End a stand-in whatever its state (SIGKILL ends a stopped process too)."""
    if process.poll() is None:
        process.kill()
    process.wait(timeout=10)
