"""AI Team OS - the local API's boundary: which Host, site and Origin it answers.

The API has no accounts: anything that reaches its port may read and write. It
listens on loopback, so "reaches its port" means a process on this machine, or a
web page in this machine's browser. This layer closes the browser routes:

* Host: a page on another site can rebind its own name to 127.0.0.1 (DNS
  rebinding) and then use the API as same-origin. The browser still sends that
  name as Host, so every request (WebSocket handshakes included) must name this
  machine: localhost or a loopback address (all of 127.0.0.0/8, ::1 and the
  IPv4-mapped forms, as ``aiteam.paths.is_loopback_host`` judges), or a name the
  user configured (``aiteam.local_access``). Any other Host, or one that does not
  parse, is 400.
* Sec-Fetch-Site: a page on another site can still make the browser send a
  request here (an image, a form, a navigation, a no-cors fetch), and some GET
  routes write as they read. Browsers mark every such request
  ``Sec-Fetch-Site: cross-site``; it is 403 whatever the method. ``same-site``
  passes only when the Host is a loopback name (the same name on another port is
  this machine); ``same-origin``, ``none`` (typed by the user) and requests
  without the header (hooks, MCP, scripts, curl, a sync edge) pass.
* Origin, for browsers that do not send Sec-Fetch-Site: a write (POST, PUT,
  PATCH, DELETE) or a WebSocket handshake that carries an Origin must come from
  the API's own origin (scheme, host and effective port of the request) or from a
  loopback dev server (``DEV_ORIGIN_PATTERN``, which CORS uses as well); any other
  Origin, or one that does not parse, is 403.

Requests that run through the app in this process (``aiteam.sync.routing.call_app``)
present themselves as a loopback caller without Origin.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from urllib.parse import quote

from starlette.types import ASGIApp, Receive, Scope, Send

from aiteam.database_path import DATABASE_HEADER
from aiteam.local_access import ALLOWED_HOSTS_ENV, WRITE_METHODS, normalise_host_name
from aiteam.paths import is_loopback_host

# Any port of a loopback name: Vite moves to the next free port when 5174 is taken.
# Allowing all of them gives nothing away, since a process on this machine can call
# the API directly without any Origin.
DEV_ORIGIN_PATTERN = r"http://(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]{1,5})?"
_DEV_ORIGIN = re.compile(DEV_ORIGIN_PATTERN)

# host[:port] or [v6][:port]; a name has no brackets, colons, userinfo or path.
_AUTHORITY = re.compile(r"(?:\[(?P<v6>[0-9A-Fa-f:.]+)\]|(?P<name>[^\[\]:@/\\?#\s]+))(?::(?P<port>[0-9]{1,5}))?")
_ORIGIN = re.compile(r"(?P<scheme>https?)://(?P<authority>[^/?#]*)")
_DEFAULT_PORTS = {"http": 80, "https": 443}
# The request's own scheme, as an origin scheme.
_ORIGIN_SCHEME = {"http": "http", "ws": "http", "https": "https", "wss": "https"}
# WebSocket close code "policy violation": uvicorn answers the handshake with 403.
_POLICY_VIOLATION = 1008
_DATABASE_HEADER = DATABASE_HEADER.lower().encode("ascii")

Authority = tuple[str, int | None]


def _authority(text: str) -> Authority | None:
    """(lower-case name without IPv6 brackets, port or None); None when malformed."""
    found = _AUTHORITY.fullmatch(text)
    if found is None:
        return None
    port = int(found["port"]) if found["port"] else None
    if port is not None and port > 65535:
        return None
    return (found["v6"] or found["name"]).lower(), port


class LocalBoundaryMiddleware:
    """Refuse a Host that is not this machine, a cross-site request and a foreign Origin on writes."""

    def __init__(self, app: ASGIApp, extra_hosts: Iterable[str] = ()) -> None:
        self.app = app
        self.extra_hosts = frozenset(map(normalise_host_name, extra_hosts))

    def _names_this_machine(self, name: str) -> bool:
        return is_loopback_host(name) or normalise_host_name(name) in self.extra_hosts

    @staticmethod
    def _same_origin(origin: str, scope: Scope, host: Authority) -> bool:
        """Scheme, host and effective port of ``origin`` equal the request's (HTML's same origin)."""
        found = _ORIGIN.fullmatch(origin)
        theirs = _authority(found["authority"]) if found else None
        scheme = _ORIGIN_SCHEME.get(scope.get("scheme", ""))
        if theirs is None or scheme is None or found["scheme"] != scheme:
            return False
        port = _DEFAULT_PORTS[scheme]
        return theirs[0] == host[0] and (theirs[1] or port) == (host[1] or port)

    def refusal(self, scope: Scope) -> tuple[int, str] | None:
        headers = {name.lower(): value.decode("latin-1") for name, value in scope.get("headers", [])}
        raw_host = headers.get(b"host", "")
        host = _authority(raw_host)
        if host is None or not self._names_this_machine(host[0]):
            return 400, (f"Host {raw_host!r} 不是本机地址；要从别的名字访问，"
                         f"启动时用 --allow-host 或设 {ALLOWED_HOSTS_ENV}")
        # An existing client can outlive the process it originally contacted.
        # Reject a reused port before dispatching any read, write or WebSocket.
        if _DATABASE_HEADER in headers:
            state = getattr(scope.get("app"), "state", None)
            database = str(getattr(state, "service_database", None) or "")
            if not database or headers[_DATABASE_HEADER] != quote(database, safe=""):
                return 421, "本机端口已切换数据库，请重新检查服务状态。"
        site = headers.get(b"sec-fetch-site")
        if site == "cross-site" or (site == "same-site" and not is_loopback_host(host[0])):
            return 403, f"跨站请求（Sec-Fetch-Site: {site}），拒绝"
        origin = headers.get(b"origin")
        if origin is None or (scope["type"] == "http" and scope.get("method", "").upper() not in WRITE_METHODS):
            return None
        if _DEV_ORIGIN.fullmatch(origin) or self._same_origin(origin, scope, host):
            return None
        return 403, f"来源 {origin!r} 不是本机 Dashboard，拒绝写入"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        refused = self.refusal(scope)
        if refused is None:
            await self.app(scope, receive, send)
            return
        status, message = refused
        if scope["type"] == "websocket":
            await receive()  # websocket.connect
            await send({"type": "websocket.close", "code": _POLICY_VIOLATION, "reason": message[:120]})
            return
        payload = {"success": False, "error": message, "detail": message}
        if status == 421:
            payload["code"] = "db_mismatch"
        body = json.dumps(payload, ensure_ascii=False).encode()
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})
