"""Replay the same payloads three ways and compare what the service gets, what the host
would see, and how each fails.

Ways, per host:
  CC     process  the OS's current forwarder (src/aiteam/hooks/send_event.py) as a command hook
         http     the body POSTed as CC's http handler does, read by its documented rules
         curl     ``curl --fail`` as a command hook, the service's answer as its stdout
  Codex  process  plugin/harness/codex/hooks/send_event_codex.py as a command hook
         mcp      the mcp_tool call Codex makes (arguments expanded as Codex does), its
                  text answer read as the hook's stdout
         curl     as for CC

Modes: what the service does (answers normally, denies, adds context, answers late,
answers 500, answers non-JSON, drops the connection, or is not there at all).

Everything runs against a recorder this process starts on a free port, with a
throwaway home, config and data folder for the hook processes: nothing reaches the
OS API or the user's folders. A few dozen short processes, one at a time.
"""

from __future__ import annotations

import http.client
import json
import os
import resource
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from probe_recorder import Recorder
from probe_scaffold import free_port
from probe_wire import CODEX_EVENT_FIELDS, TemplateError, codex_template, expand_template, parse_json, read_jsonl

from aiteam.paths import API_HOST, api_url_for

REPO = Path(__file__).resolve().parents[2]
CC_FORWARDER = REPO / "src" / "aiteam" / "hooks" / "send_event.py"
CODEX_FORWARDER = REPO / "plugin" / "harness" / "codex" / "hooks" / "send_event_codex.py"
MODES = ("normal", "deny", "context", "slow", "error500", "badjson", "drop", "down")
# The mode the MCP tool is forced into for each service mode (None: not an MCP answer).
_MCP_MODE = {"normal": "", "deny": "mcpdeny", "context": "mcpcontext", "slow": "mcpslow",
             "error500": "mcperror", "badjson": None, "drop": "mcpdrop", "down": ""}


@dataclass
class Payload:
    host: str  # "cc" or "codex"
    event: str
    raw: str

    @property
    def data(self) -> dict[str, Any]:
        return json.loads(self.raw)


@dataclass
class Outcome:
    way: str
    mode: str
    effect: str  # what the host does with the answer
    wall_ms: float
    cpu_ms: float
    received: str  # what the service got, against the original payload
    detail: dict[str, Any] = field(default_factory=dict)


# -- what the host does with an answer (CC hooks reference; Codex hooks doc) -------------


def command_effect(exit_code: int | None, stdout: str) -> str:
    """A command hook: exit 0 parses stdout, exit 2 blocks, anything else is a non-blocking error."""
    if exit_code is None:
        return "timeout"
    if exit_code == 2:
        return "blocking-error"
    if exit_code != 0:
        return f"nonblocking-error(exit {exit_code})"
    return output_effect(stdout)


def output_effect(text: str) -> str:
    if not text.strip():
        return "ok-empty"
    data = parse_json(text)
    if not isinstance(data, dict):
        return "plain-text-ignored"
    specific = data.get("hookSpecificOutput") or {}
    if specific.get("permissionDecision"):
        return f"decision:{specific['permissionDecision']}"
    if data.get("decision"):
        return f"decision:{data['decision']}"
    if specific.get("additionalContext"):
        return "context"
    return "ok-json"


def http_effect(status: int | None, body: str, error: str | None) -> str:
    """CC's http handler: 2xx empty succeeds, 2xx JSON object is the output, the rest is a non-blocking error."""
    if error == "timeout":
        return "timeout"
    if error:
        return f"nonblocking-error({error})"
    if status is None or not 200 <= status < 300:
        return f"nonblocking-error(status {status})"
    if not body.strip():
        return "ok-empty"
    if not isinstance(parse_json(body), dict):
        return "nonblocking-error(non-JSON body)"
    return output_effect(body)


def mcp_effect(result: Any, error: str | None) -> str:
    """Codex's mcp_tool: the text blocks joined are the stdout; isError and failures do not block."""
    if error == "timeout":
        return "timeout"
    if error:
        return f"nonblocking-error({error})"
    if not isinstance(result, dict):
        return "nonblocking-error(no result)"
    text = "\n".join(block.get("text", "") for block in result.get("content", []) if block.get("type") == "text")
    if result.get("isError"):
        return "nonblocking-error(isError)"
    return output_effect(text)


def received_summary(original: str, bodies: list[Any]) -> str:
    """How the body the service got differs from the payload the host gave."""
    if not bodies:
        return "nothing"
    body = bodies[-1]
    if body == original:
        return "same bytes"
    sent, got = parse_json(original), parse_json(body) if isinstance(body, str) else body
    if not isinstance(sent, dict) or not isinstance(got, dict):
        return "different"
    if got.get("probe_id"):  # MCP arguments: the fields that made it through
        got = {key: value for key, value in got.items() if key != "probe_id"}
        lost = sorted(set(sent) - set(got))
        return "fields equal" if not lost else f"lost {','.join(lost)}"
    added = sorted(set(got) - set(sent))
    lost = sorted(set(sent) - set(got))
    changed = sorted(key for key in set(sent) & set(got) if sent[key] != got[key])
    if not (added or lost or changed):
        return "same fields"
    return " ".join(part for part in (
        f"+{','.join(added)}" if added else "", f"-{','.join(lost)}" if lost else "",
        f"~{','.join(changed)}" if changed else "",
    ) if part)


# -- the ways ----------------------------------------------------------------------------


class Bench:
    """A recorder on a free port and throwaway folders for the hook processes."""

    def __init__(self, work: Path, timeout_s: float, slow_s: float) -> None:
        self.work = work
        self.timeout_s = timeout_s
        self.log = work / "recorder.jsonl"
        self.server = Recorder(0, self.log, host=API_HOST, slow_seconds=slow_s)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.dead_port = free_port()
        for name in ("home", "data", "codex-state"):
            (work / name).mkdir(parents=True, exist_ok=True)

    def __enter__(self) -> Bench:
        self.thread.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.server.shutdown()
        self.server.server_close()

    def base(self, mode: str) -> str:
        if mode == "down":
            return api_url_for(self.dead_port)
        url = api_url_for(self.server.port)
        return url if mode == "normal" else f"{url}/force/{mode}"

    def env(self, base: str) -> dict[str, str]:
        """Built from nothing: the hosts' config folders default under the throwaway HOME."""
        return {
            "PATH": os.environ.get("PATH", ""), "AITEAM_API_URL": base, "HOME": str(self.work / "home"),
            "AITEAM_DATA_DIR": str(self.work / "data"), "AITEAM_CODEX_STATE_DIR": str(self.work / "codex-state"),
        }

    def bodies_since(self, count: int) -> list[Any]:
        return [record["body_raw"] if record["channel"] != "mcp" else _call_arguments(record)
                for record in read_jsonl(self.log)[count:]
                if record["method"] == "POST" and _is_payload(record)]

    def seen(self) -> int:
        return len(read_jsonl(self.log))

    # each way returns (effect, detail)

    def process(self, payload: Payload, mode: str) -> tuple[str, dict[str, Any]]:
        script = CC_FORWARDER if payload.host == "cc" else CODEX_FORWARDER
        return self._command([sys.executable, str(script), payload.event], payload, self.base(mode))

    def curl(self, payload: Payload, mode: str) -> tuple[str, dict[str, Any]]:
        url = f"{self.base(mode)}/hook/replay-curl"
        # --fail: without it a non-2xx body (a 500 page) becomes the hook's stdout, read as its output.
        command = ["curl", "-sS", "--fail", "--noproxy", "*", "--max-time", str(self.timeout_s),
                   "-H", "Content-Type: application/json", "--data-binary", "@-", url]
        return self._command(command, payload, url)

    def _command(self, command: list[str], payload: Payload, base: str) -> tuple[str, dict[str, Any]]:
        try:
            done = subprocess.run(command, input=payload.raw.encode(), capture_output=True, env=self.env(base),
                                  timeout=self.timeout_s + 10, check=False)
        except subprocess.TimeoutExpired:
            return "timeout", {"stdout": "", "stderr": ""}
        stdout, stderr = done.stdout.decode(errors="replace"), done.stderr.decode(errors="replace")
        return command_effect(done.returncode, stdout), {"exit": done.returncode, "stdout": stdout[:400],
                                                         "stderr": stderr[:400]}

    def http(self, payload: Payload, mode: str) -> tuple[str, dict[str, Any]]:
        status, body, _headers, error = _post(f"{self.base(mode)}/hook/replay-http", payload.raw.encode(),
                                              {"Content-Type": "application/json"}, self.timeout_s)
        return http_effect(status, body, error), {"status": status, "body": body[:400], "error": error}

    def mcp(self, payload: Payload, mode: str) -> tuple[str, dict[str, Any]]:
        forced = _MCP_MODE[mode]
        if forced is None:
            return "n/a", {}
        try:
            arguments = expand_template(codex_template("replay-mcp", CODEX_EVENT_FIELDS[payload.event]), payload.data)
        except TemplateError as error:
            return "nonblocking-error(template)", {"error": str(error)}
        base = self.base(mode) if mode in ("normal", "down") else f"{api_url_for(self.server.port)}/force/{forced}"
        result, error = _mcp_call(f"{base}/mcp", arguments, self.timeout_s)
        return mcp_effect(result, error), {"result": result, "error": error}


def _is_payload(record: dict[str, Any]) -> bool:
    if record["channel"] != "mcp":
        return True
    body = record.get("body")
    return isinstance(body, dict) and body.get("method") == "tools/call"


def _call_arguments(record: dict[str, Any]) -> Any:
    return ((record.get("body") or {}).get("params") or {}).get("arguments")


def _post(url: str, data: bytes, headers: dict[str, str],
          timeout_s: float) -> tuple[int | None, str, dict[str, str], str | None]:
    """POST without proxies (http.client reads no proxy variables): status, body, headers, error kind."""
    hostport, _, path = url.split("://", 1)[1].partition("/")
    host, _, port = hostport.rpartition(":")
    connection = http.client.HTTPConnection(host, int(port), timeout=timeout_s)
    try:
        connection.request("POST", "/" + path, body=data, headers=headers)
        response = connection.getresponse()
        return response.status, response.read().decode(errors="replace"), dict(response.getheaders()), None
    except TimeoutError:
        return None, "", {}, "timeout"
    except (ConnectionError, http.client.HTTPException, OSError) as error:
        return None, "", {}, f"connection: {type(error).__name__}"
    finally:
        connection.close()


def _mcp_call(url: str, arguments: dict[str, Any], timeout_s: float) -> tuple[Any, str | None]:
    """initialize, then one tools/call of record_hook on the session it opened: (result, error kind)."""
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    hello = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                        "clientInfo": {"name": "probe-replay", "version": "1"}}}
    status, _body, answer_headers, error = _post(url, json.dumps(hello).encode(), headers, timeout_s)
    if error or status != 200:
        return None, error or f"status {status}"
    session = next((value for name, value in answer_headers.items() if name.lower() == "mcp-session-id"), "")
    call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "record_hook", "arguments": arguments}}
    status, body, _headers, error = _post(url, json.dumps(call).encode(), {**headers, "Mcp-Session-Id": session},
                                          timeout_s)
    if error or status != 200:
        return None, error or f"status {status}"
    return (parse_json(body) or {}).get("result"), None


# -- running -----------------------------------------------------------------------------

WAYS = {"cc": ("process", "http", "curl"), "codex": ("process", "mcp", "curl")}


def replay(payloads: list[Payload], modes: tuple[str, ...] = MODES, *, timeout_s: float = 2.0,
           slow_s: float = 3.0) -> list[tuple[Payload, list[Outcome]]]:
    results = []
    with tempfile.TemporaryDirectory(prefix="hook-replay-") as work, Bench(Path(work), timeout_s, slow_s) as bench:
        for payload in payloads:
            outcomes = []
            for mode in modes:
                for way in WAYS[payload.host]:
                    if way == "curl" and shutil.which("curl") is None:
                        continue
                    seen = bench.seen()
                    cpu_before = _cpu()
                    started = time.perf_counter()
                    effect, detail = getattr(bench, way)(payload, mode)
                    wall = (time.perf_counter() - started) * 1000
                    cpu = (_cpu() - cpu_before) * 1000
                    outcomes.append(Outcome(way, mode, effect, round(wall, 1), round(cpu, 1),
                                            received_summary(payload.raw, bench.bodies_since(seen)), detail))
            results.append((payload, outcomes))
    return results


def _cpu() -> float:
    """CPU seconds of this process and its finished children (the hook processes)."""
    own, children = resource.getrusage(resource.RUSAGE_SELF), resource.getrusage(resource.RUSAGE_CHILDREN)
    return own.ru_utime + own.ru_stime + children.ru_utime + children.ru_stime


def payloads_from_capture(root: Path, per_event: int = 1) -> list[Payload]:
    """Recorded payloads (what the command hooks got), a few per host and event."""
    taken: dict[tuple[str, str], int] = {}
    payloads = []
    for record in read_jsonl(root / "logs" / "capture.jsonl"):
        host = "cc" if record["channel"].startswith("cc") else "codex"
        event = (record.get("argv") or [""])[0]
        if host == "codex" and event not in CODEX_EVENT_FIELDS:
            continue
        if not isinstance(record.get("stdin"), dict) or taken.get((host, event), 0) >= per_event:
            continue
        taken[(host, event)] = taken.get((host, event), 0) + 1
        payloads.append(Payload(host, event, record["stdin_raw"]))
    return payloads


def sample_payloads() -> list[Payload]:
    """Built-in payloads in each host's documented shape, for a run before any window was opened."""
    cc = {"session_id": "00000000-0000-4000-8000-000000000001", "transcript_path": "/nonexistent/t.jsonl",
          "cwd": "/nonexistent", "permission_mode": "default", "hook_event_name": "PreToolUse",
          "tool_name": "Bash", "tool_input": {"command": "echo hello", "description": "say hello"},
          "tool_use_id": "toolu_probe_1"}
    codex = {"session_id": "thr_probe", "transcript_path": None, "cwd": "/nonexistent",
             "hook_event_name": "PreToolUse", "model": "probe-model", "permission_mode": "default",
             "turn_id": "turn_probe", "tool_name": "Bash", "tool_use_id": "call_probe_1",
             "tool_input": {"command": "echo hello"}}
    return [Payload("cc", "PreToolUse", json.dumps(cc)), Payload("codex", "PreToolUse", json.dumps(codex))]


def render(results: list[tuple[Payload, list[Outcome]]]) -> str:
    lines = []
    for payload, outcomes in results:
        lines.append(f"## {payload.host} {payload.event} ({len(payload.raw)} bytes)")
        lines.append("| mode | way | host sees | wall ms | CPU ms | service got |")
        lines.append("|---|---|---|---|---|---|")
        for outcome in outcomes:
            lines.append(f"| {outcome.mode} | {outcome.way} | {outcome.effect} | {outcome.wall_ms} | "
                         f"{outcome.cpu_ms} | {outcome.received} |")
        lines.append("")
    return "\n".join(lines)
