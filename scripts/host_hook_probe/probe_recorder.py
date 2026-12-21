"""The probe's local endpoint: records every request byte for byte and answers as told.

Paths:
  /hook/<channel>[/...]   an http hook. ``cc-narrow`` always denies, ``cc-slow`` always
                          answers late; any other channel answers by the marker in the
                          payload (probe_wire.HTTP_MODES), with an empty object otherwise.
  /mcp                    a minimal MCP server over streamable HTTP (JSON answers, no SSE
                          stream). Its ``record_hook`` tool answers by the "mcp" markers;
                          ``ping``, ``slow_block`` and ``slow_open`` only say ok (hooks
                          registered on them are what the probe measures).
                          A restarted recorder no longer knows earlier sessions and
                          answers 404 to them, as a restarted stateful server does.
  /force/<mode>/...       the same, with the mode fixed instead of read from markers
                          (the replay uses it).
  anything else           an empty JSON object (the OS's own hooks, pointed here).

Listens on the API host only, on the port given (0 picks a free one). Never talks to
the OS API.
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from probe_wire import HTTP_MODES, MCP_MODES, append_jsonl, hook_output, marker, parse_json, pick_mode, stamp

from aiteam.paths import api_url_for

MCP_TOOLS = (
    ("record_hook", "Records a hook event and answers with the hook output its markers ask for."),
    ("ping", "Says ok. Hooks on this tool record that it was called."),
    ("slow_block", "Says ok. A PreToolUse http hook on it answers late and blocks on failure."),
    ("slow_open", "Says ok. A PreToolUse http hook on it answers late and lets the call go ahead."),
)
_SECRET_HEADERS = ("authorization", "cookie", "proxy-authorization")
_PROXY_HEADERS = ("via", "proxy-connection", "x-forwarded-for", "forwarded")


class Recorder(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port: int, log: Path, *, host: str, slow_seconds: float) -> None:
        super().__init__((host, port), _Handler)
        self.log = log
        self.slow_seconds = slow_seconds
        self.sessions: set[str] = set()
        self.lock = threading.Lock()

    @property
    def port(self) -> int:
        return self.server_address[1]


class _Reply:
    """What to answer: status and body, after a delay; or drop the connection."""

    def __init__(self, status: int = 200, body: Any = None, *, text: str | None = None,
                 delay: float = 0.0, drop: bool = False, headers: dict[str, str] | None = None) -> None:
        self.status, self.body, self.text, self.delay, self.drop = status, body, text, delay, drop
        self.headers = headers or {}

    def payload(self) -> tuple[bytes, str]:
        if self.text is not None:
            return self.text.encode("utf-8"), "text/plain; charset=utf-8"
        if self.body is None:
            return b"", "application/json"
        return json.dumps(self.body, ensure_ascii=False).encode("utf-8"), "application/json"

    def summary(self) -> dict[str, Any]:
        return {"status": self.status, "body": self.body, "text": self.text, "delay_s": self.delay,
                "dropped": self.drop}


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: Recorder

    def log_message(self, *_args: Any) -> None:  # the JSONL log is the record
        pass

    def do_POST(self) -> None:
        self._serve()

    def do_GET(self) -> None:
        self._serve()

    def do_DELETE(self) -> None:
        self._serve()

    # -- dispatch ------------------------------------------------------------------

    def _serve(self) -> None:
        raw = self._read_body()
        body = parse_json(raw) if raw else None
        path, forced = _split_force(self.path.split("?", 1)[0])
        if path == "/mcp" or path.startswith("/mcp/"):
            channel = "mcp"
            reply = self._mcp(body, forced)
        elif path.startswith("/hook/"):
            channel = path.split("/")[2]
            reply = self._hook(channel, raw, body, forced)
        else:
            channel = "os-api"
            reply = _Reply(404, {"error": "not found"}) if self.command == "GET" else _Reply(200, {})
            if forced:
                reply = _forced_reply(forced, "os-api", body, self.server.slow_seconds) or reply
        self._record(channel, path, forced, raw, body, reply)
        self._answer(reply)

    def _hook(self, channel: str, raw: str, body: Any, forced: str | None) -> _Reply:
        if self.command != "POST":
            return _Reply(405, {"error": "POST only"})
        event = body.get("hook_event_name", "") if isinstance(body, dict) else ""
        if channel == "cc-narrow":
            return _Reply(200, hook_output("deny", channel, event or "PreToolUse"))
        if channel == "cc-slow":
            return _Reply(200, {}, delay=self.server.slow_seconds)
        if forced:
            return _forced_reply(forced, channel, body, self.server.slow_seconds) or _Reply(200, {})
        mode = pick_mode(raw, event, HTTP_MODES)
        return _mode_reply(mode, channel, event, self.server.slow_seconds)

    def _mcp(self, body: Any, forced: str | None) -> _Reply:
        if self.command == "GET":
            return _Reply(405, {"error": "no server-sent event stream"})
        session = self.headers.get("Mcp-Session-Id")
        if self.command == "DELETE":
            with self.server.lock:
                self.server.sessions.discard(session or "")
            return _Reply(200, {})
        if session and session not in self.server.sessions:
            unknown = {"code": -32001, "message": "Session not found"}
            return _Reply(404, {"jsonrpc": "2.0", "id": None, "error": unknown})
        messages = body if isinstance(body, list) else [body]
        answers, headers, late = [], {}, None
        for message in messages:
            if not isinstance(message, dict) or "id" not in message:
                continue  # a notification or response: nothing to answer
            method, params = message.get("method"), message.get("params") or {}
            if method == "initialize":
                session = uuid.uuid4().hex
                with self.server.lock:
                    self.server.sessions.add(session)
                headers["Mcp-Session-Id"] = session
                result: Any = {
                    "protocolVersion": params.get("protocolVersion", "2025-06-18"),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "aiteam-hook-probe", "version": "1"},
                }
            elif method == "tools/list":
                result = {"tools": [
                    {"name": name, "description": text,
                     "inputSchema": {"type": "object", "additionalProperties": True}}
                    for name, text in MCP_TOOLS
                ]}
            elif method == "tools/call":
                result, late = self._call_tool(params, forced)
                if late is not None and late.drop:
                    return late
            elif method == "ping":
                result = {}
            else:
                answers.append({"jsonrpc": "2.0", "id": message["id"],
                                "error": {"code": -32601, "message": f"no method {method}"}})
                continue
            answers.append({"jsonrpc": "2.0", "id": message["id"], "result": result})
        if not answers:
            return _Reply(202, None, headers=headers)
        reply = _Reply(200, answers if isinstance(body, list) else answers[0], headers=headers)
        if late is not None:
            reply.delay = late.delay
        return reply

    def _call_tool(self, params: dict[str, Any], forced: str | None) -> tuple[dict[str, Any], _Reply | None]:
        name, arguments = params.get("name"), params.get("arguments") or {}
        if name != "record_hook":
            return {"content": [{"type": "text", "text": "probe-ok"}]}, None
        event = arguments.get("hook_event_name") if isinstance(arguments.get("hook_event_name"), str) else ""
        channel = str(arguments.get("probe_id") or "mcp")
        mode = forced or pick_mode(json.dumps(arguments, ensure_ascii=False), event, MCP_MODES)
        if mode == "mcpdrop":
            return {}, _Reply(drop=True)
        if mode == "mcperror":
            return {"content": [{"type": "text", "text": "probe tool error"}], "isError": True}, None
        output = hook_output(mode or "", channel, event)
        if mode == "mcpstructured":
            return {"content": [], "structuredContent": output}, None
        text = json.dumps(output, ensure_ascii=False) if output else "{}"
        late = _Reply(delay=self.server.slow_seconds) if mode == "mcpslow" else None
        return {"content": [{"type": "text", "text": text}]}, late

    # -- wire ----------------------------------------------------------------------

    def _read_body(self) -> str:
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            chunks = []
            while True:
                size = int(self.rfile.readline().strip().split(b";")[0] or b"0", 16)
                if size == 0:
                    self.rfile.readline()
                    break
                chunks.append(self.rfile.read(size))
                self.rfile.readline()
            data = b"".join(chunks)
        else:
            data = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        return data.decode("utf-8", errors="replace")

    def _record(self, channel: str, path: str, forced: str | None, raw: str, body: Any, reply: _Reply) -> None:
        headers = {name: ("***" if name.lower() in _SECRET_HEADERS else value) for name, value in self.headers.items()}
        append_jsonl(self.server.log, {
            **stamp(), "kind": "request", "channel": channel, "method": self.command, "path": path,
            "forced": forced, "target": self.path, "version": self.request_version,
            "peer": self.client_address[0], "headers": headers,
            "via_proxy": self.path.startswith("http") or any(h.lower() in _PROXY_HEADERS for h in self.headers),
            "body_raw": raw, "body": body, "reply": reply.summary(),
        })

    def _answer(self, reply: _Reply) -> None:
        if reply.delay:
            time.sleep(reply.delay)
        if reply.drop:
            self.close_connection = True
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            return
        data, content_type = reply.payload()
        try:
            self.send_response(reply.status)
            if data:
                self.send_header("Content-Type", content_type)
            for name, value in reply.headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except OSError:
            pass  # the client gave up (its timeout passed while we waited): nothing left to answer


def _split_force(path: str) -> tuple[str, str | None]:
    parts = path.split("/")
    if len(parts) > 3 and parts[1] == "force":
        return "/" + "/".join(parts[3:]), parts[2]
    return path, None


def _mode_reply(mode: str | None, channel: str, event: str, slow_seconds: float) -> _Reply:
    if mode in ("deny", "context", "block"):
        return _Reply(200, hook_output(mode, channel, event))
    if mode == "slow":
        return _Reply(200, {}, delay=slow_seconds)
    if mode == "drop":
        return _Reply(drop=True)
    if mode == "error500":
        return _Reply(500, {"error": "probe"})
    if mode == "badjson":
        return _Reply(200, text=f"{marker('badjson')}: not json")
    return _Reply(200, {})


def _forced_reply(mode: str, channel: str, body: Any, slow_seconds: float) -> _Reply | None:
    event = body.get("hook_event_name", "") if isinstance(body, dict) else ""
    if mode not in HTTP_MODES:
        return None
    return _mode_reply(mode, channel, event or "PreToolUse", slow_seconds)


def serve(root: Path, port: int | None, host: str, slow_seconds: float) -> None:
    """Run until interrupted; the port goes to <root>/recorder.json, where setup reads it."""
    state = root / "recorder.json"
    if port is None:
        port = json.loads(state.read_text())["port"] if state.is_file() else 0
    (root / "logs").mkdir(parents=True, exist_ok=True)
    server = Recorder(port, root / "logs" / "recorder.jsonl", host=host, slow_seconds=slow_seconds)
    state.write_text(json.dumps({"port": server.port, "host": host}) + "\n")
    print(f"记录器在 {host}:{server.port} 监听（pid {os.getpid()}），日志 {server.log}，Ctrl-C 停止")
    print(f"CC 窗口启动时带上: AITEAM_API_URL={api_url_for(server.port)}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
