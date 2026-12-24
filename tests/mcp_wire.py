"""An MCP host's connection over streamable HTTP, down to the socket: it can say who is calling and hang up."""

from __future__ import annotations

import http.client
import json

_HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}


class McpWire:
    """One MCP session with the server at ``port``. ``headers`` go with every request."""

    def __init__(self, port: int, headers: dict[str, str] | None = None) -> None:
        self._port, self._headers, self._last_id = port, {**_HEADERS, **(headers or {})}, 0
        opening = {"protocolVersion": "2025-06-18", "capabilities": {},
                   "clientInfo": {"name": "codex-mcp-client", "version": "0.0.0"}}
        answered = self._send("initialize", opening).getresponse()
        self._headers |= {"mcp-session-id": answered.getheader("mcp-session-id") or "",
                          "mcp-protocol-version": "2025-06-18"}
        answered.read()
        self._send("notifications/initialized", None).getresponse().read()

    def request(self, method: str, params: dict) -> bytes:
        """The whole body of the answer, as it came."""
        return self._send(method, params).getresponse().read()

    def call(self, name: str, arguments: dict, meta: dict | None = None) -> dict:
        """The result of one tool call."""
        [line] = [line for line in self.request("tools/call", _call(name, arguments, meta)).splitlines()
                  if line.startswith(b"data: {")]
        return json.loads(line.removeprefix(b"data: "))["result"]

    def start(self, name: str, arguments: dict, meta: dict | None = None) -> http.client.HTTPConnection:
        """A call nobody has read the answer to yet; closing the connection is hanging up."""
        return self._send("tools/call", _call(name, arguments, meta))

    def _send(self, method: str, params: dict | None) -> http.client.HTTPConnection:
        message: dict = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            self._last_id += 1
            message |= {"id": self._last_id, "params": params}
        connection = http.client.HTTPConnection("127.0.0.1", self._port, timeout=60)
        connection.request("POST", "/mcp/", json.dumps(message).encode(), self._headers)
        return connection


def _call(name: str, arguments: dict, meta: dict | None) -> dict:
    return {"name": name, "arguments": arguments, **({"_meta": meta} if meta else {})}
