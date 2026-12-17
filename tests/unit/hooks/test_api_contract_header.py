"""Every OS client declares its interface contract (docs/shared-local-service-design.md 4.6, 4.8).

The declaration is added in one place, the opener every client reaches the API through
(hook_core's ``api_opener``, three byte-identical copies, I1). So the hook entries as the
host runs them, the Codex entry that opens with handlers of its own, the MCP server's
request helper and its health probe, and the orphan chain uninstaller all send
``X-AITeam-Contract: <API_CONTRACT>`` once, and a request that names a contract itself
keeps its own.

The API here is a recorder on a free loopback port, found through the port file.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from testlib import home_env, serve_in_background

from aiteam.paths import API_CONTRACT, CONTRACT_HEADER

ROOT = Path(__file__).resolve().parents[3]
HOOKS = ROOT / "plugin" / "hooks"
CODEX_HOOKS = ROOT / "plugin" / "harness" / "codex" / "hooks"
TASK_ID = "11111111-2222-4333-8444-555555555555"
PROJECT_ID = "66666666-7777-4888-8999-aaaaaaaaaaaa"


class _Recorder(BaseHTTPRequestHandler):
    """Records (method, path, every contract header value) and answers ``{}``."""

    seen: list[tuple[str, str, list[str]]] = []

    def _record(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        type(self).seen.append((self.command, self.path, self.headers.get_all(CONTRACT_HEADER) or []))
        body = b"{}"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _record  # noqa: N815 - http.server's names

    def log_message(self, *args):
        pass


@contextlib.contextmanager
def _api():
    handler = type("Recorder", (_Recorder,), {"seen": []})
    server = HTTPServer(("127.0.0.1", 0), handler)
    thread = serve_in_background(server)
    try:
        yield handler, server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.fixture()
def machine(tmp_path):
    """An installed machine whose port file names the recorder; yields (env, recorder)."""
    data = tmp_path / "home" / ".aiteam"
    data.mkdir(parents=True)
    env = {key: value for key, value in os.environ.items()
           if key not in {"AITEAM_API_URL", "CLAUDE_PLUGIN_ROOT", "PYTHONPATH"}}
    env.update(home_env(tmp_path / "home"), AITEAM_DATA_DIR=str(data), NO_PROXY="*", no_proxy="*")
    with _api() as (recorder, port):
        (data / "api_port.txt").write_text(str(port), encoding="utf-8")
        yield env, recorder, port


DECLARED = [str(API_CONTRACT)]


def _hook(script: Path, env: dict, payload: dict, cwd: Path, *argv: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(script), *argv], input=json.dumps(payload), capture_output=True,
                          text=True, timeout=30, env=env, cwd=str(cwd))


def test_the_claude_code_hook_report_declares_the_contract(machine, tmp_path):
    """send_event.py as the host runs it: the POST through hook_delivery and hook_core."""
    env, recorder, _ = machine
    event = {"session_id": "contract-session", "cwd": str(tmp_path), "tool_name": "Bash",
             "tool_input": {"command": "echo contract"}, "tool_use_id": "toolu_contract"}
    proc = _hook(HOOKS / "send_event.py", env, event, tmp_path, "PreToolUse")
    assert proc.returncode == 0, proc.stderr
    assert ("POST", "/api/hooks/event", DECLARED) in recorder.seen, (recorder.seen, proc.stderr)


def test_a_codex_hook_opening_with_its_own_handlers_declares_the_contract(machine, tmp_path):
    """inject_subagent_context_codex.py builds an opener with NoRedirect added: still declared."""
    env, recorder, _ = machine
    payload = {"hook_event_name": "SubagentStart", "session_id": "codex-session", "cwd": str(tmp_path),
               "task_id": TASK_ID, "project_id": PROJECT_ID}
    proc = _hook(CODEX_HOOKS / "inject_subagent_context_codex.py", env, payload, tmp_path)
    assert proc.returncode == 0, proc.stderr
    lookups = [seen for seen in recorder.seen if seen[1].startswith(f"/api/tasks/{TASK_ID}")]
    assert lookups and all(declared == DECLARED for _, _, declared in lookups), recorder.seen


def test_the_mcp_server_declares_the_contract_on_tool_requests_and_health_probes(machine, monkeypatch):
    env, recorder, port = machine
    for name in ("HOME", "USERPROFILE", "AITEAM_DATA_DIR"):
        monkeypatch.setenv(name, env[name])
    monkeypatch.delenv("AITEAM_API_URL", raising=False)
    from aiteam.mcp import _base

    assert _base._send_api_request("GET", "/api/teams") == {}
    assert _base.api_health_version(f"http://127.0.0.1:{port}", 5) is None  # answered, but with no version
    assert recorder.seen == [("GET", "/api/teams", DECLARED), ("GET", "/api/health", DECLARED)]


def test_the_orphan_chain_uninstaller_declares_the_contract(machine):
    """Review of batch 3 (P3): uninstall_main_chain.py records the consent and clears its
    notice itself, standard library only; those requests go through the same opener."""
    _, recorder, port = machine
    from aiteam.hooks import uninstall_main_chain

    base = f"http://127.0.0.1:{port}"
    assert uninstall_main_chain._post(f"{base}/api/notices/consent", {"kind": "consent"}) is True
    assert uninstall_main_chain._post(f"{base}/api/notices/orphan_main_chain/clear", None) is True
    assert recorder.seen == [("POST", "/api/notices/consent", DECLARED),
                             ("POST", "/api/notices/orphan_main_chain/clear", DECLARED)]


def test_a_request_naming_its_own_contract_keeps_it(machine):
    _, recorder, port = machine
    from aiteam.paths import open_api

    requested_contract = str(API_CONTRACT + 1)
    request = urllib.request.Request(f"http://127.0.0.1:{port}/api/teams",
                                     headers={CONTRACT_HEADER: requested_contract})
    with open_api(request, 5) as response:
        response.read()
    assert recorder.seen == [("GET", "/api/teams", [requested_contract])]
