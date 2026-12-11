"""Wake push, isolated end to end (docs/wake-layer-relocation-design.md section 11 A). Agent-run.

Legs (all by default, or pick with --leg):
  api    This tree's API on a free loopback port with a temporary home and data
         directory (never the installed database, never port 8000). The API gets a
         minimal environment (PATH and the locale, then the temporary home and data
         directory), so no host's own config folder reaches it. It checks what a
         user of this build sees:

         1. the status endpoint: both switches read on by default, and a host is
            live only when it is available; a host whose transport module is not
            in this build reads ``no_transport``;
         2. a switch change survives a restart of the API and is listed under
            ``changes``;
         3. a mention sent through the channel route leaves a ledger row only when
            a host is live, and the diagnostics endpoint finds it by message id;
         4. the diagnostics endpoint refuses ``limit`` above its cap with 422.
         ``--schema-from DB`` seeds the temporary database with the table
         definitions only (no rows) of an existing database, opened read-only, so
         the API's startup adds the wake push tables the way an upgrade does.

The API process is stopped by its own process group and the temporary directory
removed on exit.

Usage: PYTHONPATH=src python3 scripts/smoke_wake_push.py [--leg api] [--schema-from DB]
Exit code: 0 = every check passed, 1 = a check failed.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from aiteam.api.wake_push.registry import TRANSPORT_MODULES
from aiteam.paths import API_HOST, DATA_DIR_ENV, api_url_for, open_api
from aiteam.session_env import scrub_session_env

ROOT = Path(__file__).resolve().parents[1]
HOSTS = ("claude-code", "codex")
START_SECONDS = 60
# The only variables the API inherits from this process; the rest of its environment
# is the temporary home and data directory.
INHERITED = ("PATH", "LANG", "LC_ALL", "TMPDIR")


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind((API_HOST, 0))
        return probe.getsockname()[1]


def _seed_schema(source: Path, target: Path) -> int:
    """Copy table and index definitions (no rows) from ``source``, opened read-only."""
    with sqlite3.connect(f"file:{source}?mode=ro", uri=True) as reader:
        statements = [sql for (sql,) in reader.execute(
            "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%'"
            " ORDER BY type = 'table' DESC")]
    with sqlite3.connect(target) as writer:
        for statement in statements:
            writer.execute(statement)
    return len(statements)


class Api:
    """This tree's API in its own process group, on a temporary data directory."""

    def __init__(self, workdir: Path, port: int) -> None:
        self.workdir, self.port = workdir, port
        self.base = api_url_for(port)
        self.process: subprocess.Popen | None = None

    def start(self) -> None:
        env = scrub_session_env({name: os.environ[name] for name in INHERITED if name in os.environ})
        env.update({"HOME": str(self.workdir / "home"), DATA_DIR_ENV: str(self.workdir / "data"),
                    "PYTHONPATH": str(ROOT / "src")})
        log = (self.workdir / "api.log").open("ab")
        self.process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "aiteam.api.app:create_app", "--factory",
             "--host", API_HOST, "--port", str(self.port)],
            cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        deadline = time.monotonic() + START_SECONDS
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise SystemExit(f"API exited with {self.process.returncode}; see {self.workdir / 'api.log'}")
            try:
                if self.call("GET", "/api/health")[0] == 200:
                    return
            except OSError:
                pass
            time.sleep(0.5)
        raise SystemExit(f"API did not answer in {START_SECONDS} s")

    def stop(self) -> None:
        if self.process is None or self.process.poll() is not None:
            return
        os.killpg(self.process.pid, signal.SIGTERM)
        try:
            self.process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            os.killpg(self.process.pid, signal.SIGKILL)
            self.process.wait()

    def call(self, method: str, path: str, body: dict | None = None,
             headers: dict[str, str] | None = None) -> tuple[int, object]:
        request = urllib.request.Request(
            self.base + path, method=method, data=None if body is None else json.dumps(body).encode(),
            headers={"Content-Type": "application/json", **(headers or {})})
        try:
            with open_api(request, timeout=30) as response:
                return response.status, json.loads(response.read() or b"null")
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read() or b"null")


def _expect(condition: bool, what: str) -> None:
    print(("ok   " if condition else "FAIL ") + what)
    if not condition:
        raise SystemExit(1)


def api_leg(api: Api) -> None:
    code, status = api.call("GET", "/api/settings/wake-push")
    _expect(code == 200, "GET /api/settings/wake-push answers")
    hosts = status["hosts"]
    for host in HOSTS:
        state = hosts[host]
        _expect(state["enabled"] is True, f"{host}: on by default")
        _expect(state["live"] == (state["enabled"] and state["available"]), f"{host}: live only when available")
        module = TRANSPORT_MODULES[host]
        if importlib.util.find_spec(module) is None:
            _expect(state["unavailable_reason"] == "no_transport", f"{host}: no transport in this build")
        print(f"     {host}: available={state['available']} reason={state['unavailable_reason']!r}")

    code, _ = api.call("PUT", "/api/settings/wake-push", {"cc_enabled": False})
    _expect(code == 200, "PUT switches the Claude Code side off")
    api.stop()
    api.start()
    code, status = api.call("GET", "/api/settings/wake-push")
    _expect(status["hosts"]["claude-code"]["enabled"] is False, "the switch is still off after a restart")
    _expect(status["changes"][0]["host"] == "claude-code" and status["changes"][0]["enabled"] is False,
            "the change is listed")
    api.call("PUT", "/api/settings/wake-push", {"cc_enabled": True})
    live = {host for host, state in api.call("GET", "/api/settings/wake-push")[1]["hosts"].items() if state["live"]}

    code, project = api.call("POST", "/api/projects", {"name": "wake-smoke", "root_path": str(api.workdir)})
    _expect(code in (200, 201), "a project is created")
    project_id = project["data"]["id"]
    code, sent = api.call("POST", "/api/channels/team:wake-smoke/messages",
                          {"sender": "smoke", "content": "hi", "mentions": ["leader-cc"], "project_id": project_id},
                          headers={"X-Aiteam-Mcp-Session-Id": "smoke"})
    _expect(code == 201, "a mention is stored through the channel route")
    message_id = sent["data"]["id"]
    rows: list = []
    for _ in range(20):  # the push runs in the background
        rows = api.call("GET", f"/api/channels/wake-deliveries?message_id={message_id}")[1]["data"]["rows"]
        if rows or not live:
            break
        time.sleep(0.25)
    if live:
        _expect(len(rows) == 1, f"live {sorted(live)}: the mention has its ledger row ({rows[:1]})")
    else:
        _expect(rows == [], "no host is live: the mention leaves no ledger row")
    code, _ = api.call("GET", "/api/channels/wake-deliveries?limit=201")
    _expect(code == 422, "limit above the cap is refused")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--leg", action="append", choices=["api"], help="run only these legs")
    parser.add_argument("--schema-from", type=Path, help="api: seed the temporary database with this one's schema")
    args = parser.parse_args()
    workdir = Path(tempfile.mkdtemp(prefix="wake-push-smoke-"))
    (workdir / "home").mkdir()
    (workdir / "data").mkdir()
    if args.schema_from is not None:
        count = _seed_schema(args.schema_from, workdir / "data" / "aiteam.db")
        print(f"seeded {count} schema statements (no rows)")
    api = Api(workdir, _free_port())
    try:
        api.start()
        print("[api]")
        api_leg(api)
    finally:
        api.stop()
        shutil.rmtree(workdir, ignore_errors=True)
    print("wake push smoke: all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
