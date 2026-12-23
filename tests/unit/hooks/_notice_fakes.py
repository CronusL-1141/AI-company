"""Shared fixtures for the user-notice hook tests: a fake OS API and a hook runner.

The fake API validates every ``POST /api/notices/pending`` body with the
production request model (``aiteam.types.PendingRequest``) and answers with the
production response model, so a hook that sends a field the real route would
reject fails here too.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import pytest
from pydantic import ValidationError
from testlib import home_env

import aiteam
from aiteam.api import cc_config_scope
from aiteam.hooks import hook_core
from aiteam.types import PendingRequest, PendingResponse

from ..tool_guard._guarding import hook_output

ROOT = Path(__file__).resolve().parents[3]
PLUGIN_HOOKS = ROOT / "plugin" / "hooks"
REFUSED_URL = "http://127.0.0.1:9"
#: Windows retries a refused loopback connection for about two seconds, so there an API that is
#: not running answers like one that timed out (a residual risk, docs/atomic-install-design.md §8).
REFUSAL_IS_SLOW = pytest.mark.skipif(os.name == "nt", reason="a refused loopback connection takes ~2 s on Windows")


def installed_script(chain: Path, name: str) -> Path:
    """The hook ``name`` of an installed chain: its entry, or, for one that is no longer registered and
    gets none from a fresh install, its file in the version folder the entries run."""
    entry = chain / name
    return entry if entry.exists() else chain / "versions" / (chain / "CURRENT").read_text(
        encoding="utf-8").strip() / name


class FakeApi:
    """A tiny OS API on a free port.

    ``routes`` maps ``(method, path-without-query)`` to a callable taking the
    parsed JSON body (or None) and returning ``(status, document)``. The pending
    route is built in: ``pending`` is a list of PendingResponse keyword dicts,
    served in order (the last one repeats); ``pending_status`` overrides the
    status code; ``pending_delays`` holds it back by seconds per request event.
    ``GET /api/health`` is a default route, as every API serves it (the session
    start probes it): status and version, no data_dir, the answer of an API
    that does not report its data directory. A test may replace it.
    """

    def __init__(self) -> None:
        self.requests: list[tuple[str, str, object]] = []
        self.pending: list[dict] = [{}]
        self.pending_status = 200
        self.pending_delays: dict[str, float] = {}
        self.routes: dict[tuple[str, str], Callable[[object], tuple[int, object]]] = {
            ("GET", "/api/health"): lambda _: (200, {"status": "ok", "version": aiteam.__version__}),
        }
        self._served = 0
        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def _reply(self, status: int, document: object) -> None:
                body = b"" if document is None else json.dumps(document).encode("utf-8")
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # the hook gave up waiting; its budget is what is under test

            def _handle(self, method: str) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                body = json.loads(raw.decode("utf-8")) if raw else None
                path = self.path.split("?", 1)[0]
                api.requests.append((method, self.path, body))
                if (method, path) == ("POST", "/api/notices/pending"):
                    try:
                        PendingRequest.model_validate(body)
                    except ValidationError as exc:
                        self._reply(422, {"detail": json.loads(exc.json())})
                        return
                    time.sleep(api.pending_delays.get(body.get("event"), 0))
                    if api.pending_status != 200:
                        self._reply(api.pending_status, {"detail": "scripted"})
                        return
                    scripted = api.pending[min(api._served, len(api.pending) - 1)]
                    api._served += 1
                    self._reply(200, PendingResponse(**scripted).model_dump(mode="json"))
                    return
                handler = api.routes.get((method, path))
                if handler is None:
                    self._reply(404, {"detail": "Not Found"})
                    return
                status, document = handler(body)
                self._reply(status, document)

            def do_GET(self) -> None:
                self._handle("GET")

            def do_POST(self) -> None:
                self._handle("POST")

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True,
        )

    def __enter__(self) -> FakeApi:
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)

    def pending_bodies(self) -> list[dict]:
        return [body for method, path, body in self.requests
                if method == "POST" and path.startswith("/api/notices/pending")]

    def paths(self) -> list[str]:
        return [path.split("?", 1)[0] for _method, path, _body in self.requests]


def hook_env(home: Path, api_url: str = REFUSED_URL, *, language: str = "zh_CN.UTF-8",
             entrypoint: str | None = "cli", **extra: str) -> dict:
    """Environment for a hook subprocess: isolated HOME (and audit state), pinned language, chosen API."""
    env = {key: value for key, value in os.environ.items()
           if key not in ("CLAUDE_PLUGIN_ROOT", "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_ENTRYPOINT",
                          "LANG", "LANGUAGE", "LC_ALL", "LC_MESSAGES", "AITEAM_API_URL",
                          "XDG_STATE_HOME", "AITEAM_UNREAD_AUDIT_PATH")}
    env.update(home_env(home))
    env.update(AITEAM_API_URL=api_url, LC_ALL=language, PYTHONDONTWRITEBYTECODE="1")
    # An installed machine has its data directory; hooks never create it.
    data_dir(home).mkdir(parents=True, exist_ok=True)
    if entrypoint is not None:
        env["CLAUDE_CODE_ENTRYPOINT"] = entrypoint
    env.update(extra)
    return env


def run_hook(script: str, payload: dict, env: dict, *args: str, cwd: Path | None = None,
             timeout: float = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(PLUGIN_HOOKS / script), *args],
        input=json.dumps(payload), text=True, encoding="utf-8", capture_output=True, env=env,
        cwd=str(cwd) if cwd else None, timeout=timeout,
    )


def tool_answer(payload: dict, home: Path, config: Path | None = None) -> dict:
    """What the service of this HOME answers Claude Code before a tool runs (POST /api/hooks/cc), judged here."""
    with mock.patch.dict(os.environ, hook_env(home), clear=True), cc_config_scope.bound(config or home / ".claude"):
        held, sys.modules["hook_core"] = sys.modules.get("hook_core"), hook_core  # as in the service (cc_config_scope)
        try:
            return asyncio.run(hook_output(payload))
        finally:
            if held is not None:
                sys.modules["hook_core"] = held


def data_dir(home: Path) -> Path:
    """The OS data directory of a test HOME (the canonical location, see aiteam.paths)."""
    return home / ".aiteam"


def local_records(home: Path, host: str = "cc") -> list[dict]:
    path = data_dir(home) / f"notice-local.{host}.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def session_records(home: Path, host: str = "") -> list[dict]:
    """The session records under this HOME (user_notice's brief-state folder), as stored."""
    folder = data_dir(home) / "brief-state"
    if not folder.exists():
        return []
    return [json.loads(path.read_text(encoding="utf-8")) for path in sorted(folder.glob(f"{host or '*'}.*.json"))]


def owed_starts(home: Path, host: str = "") -> list[dict]:
    """The starts still owed their notices: one per session whose start has not reached the ledger."""
    return [record["start"] for record in session_records(home, host) if record.get("start")]


def _edit_records(home: Path, edit) -> None:
    """Rewrite every session record under this HOME with ``edit(record)`` (it changes the dict in place)."""
    for path in sorted((data_dir(home) / "brief-state").glob("*.json")):
        record = json.loads(path.read_text(encoding="utf-8"))
        edit(record)
        path.write_text(json.dumps(record), encoding="utf-8")


def age_owed_starts(home: Path, seconds: float | None = None) -> None:
    """Move every owed start ``seconds`` into the past; by default just beyond the starting grace."""
    if seconds is None:
        seconds = sys.modules["user_notice"].STARTING_GRACE_S + 1

    def age(record: dict) -> None:
        if record.get("start"):
            record["start"]["at"] -= seconds

    _edit_records(home, age)


def end_brief_holds(home: Path) -> None:
    """End every brief hold, as if its BRIEF_HOLD_S had passed."""

    def end(record: dict) -> None:
        if record.get("hold_until"):
            record["hold_until"] = time.time() - 1

    _edit_records(home, end)


def output(stdout: str) -> dict:
    """The one JSON document a hook printed ({} when it printed nothing)."""
    return json.loads(stdout) if stdout.strip() else {}
