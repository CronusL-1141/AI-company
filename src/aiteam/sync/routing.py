"""Find the route a request will reach, and the face it serves, before it runs.

The edge decides per request whether a write goes to the center; the center checks
that an operation it is asked to carry out names a shared-face write. Both match
the request against the application's own routes, in registration order, the way
the router will (included routers are walked like I31 walks them). Writes retired
since an edge may have queued them are listed (``RETIRED_WRITES``).
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from starlette.routing import Match, compile_path

from aiteam.local_access import WRITE_METHODS
from aiteam.paths import API_HOST
from aiteam.sync.surface import resolve_surface
from aiteam.types import RouteSurface, SyncFace

# Shared-face writes this version no longer serves, by method and path template. An
# edge on an older version, or a queue it filled before updating, may still send
# them; the center settles them for good as refused (404). A write the center has no
# route for that is not listed here is retried instead: the two nodes may run
# different versions (the handshake does not compare them), and the route may come
# back. Retiring a shared write route means adding it here.
RETIRED_WRITES: tuple[tuple[str, str], ...] = (
    # Scheduled wakes (retired in v1.19.0).
    ("POST", "/api/scheduler"),
    ("PUT", "/api/scheduler/{task_id}"),
    ("DELETE", "/api/scheduler/{task_id}"),
)
_RETIRED = tuple((method, compile_path(template)[0]) for method, template in RETIRED_WRITES)


def retired(method: str, path: str) -> bool:
    """Whether ``method path`` (no query string) is a write listed in RETIRED_WRITES."""
    return any(method == listed and pattern.match(path) for listed, pattern in _RETIRED)


@dataclass(frozen=True)
class RouteMatch:
    """The route a request reaches: its path template, path parameters and face."""

    template: str
    params: dict[str, Any]
    surface: RouteSurface

    @property
    def shared_write(self) -> bool:
        return self.surface.face is SyncFace.SHARED


def _flatten(routes: Iterable[Any]) -> list[Any]:
    from fastapi.routing import APIRoute

    flat: list[Any] = []
    for route in routes:
        if isinstance(route, APIRoute):
            flat.append(route)
        elif hasattr(route, "original_router"):
            flat += _flatten(route.original_router.routes)
    return flat


class RouteTable:
    """The HTTP routes of one application, matched as its router matches them."""

    def __init__(self, routes: Iterable[Any]) -> None:
        self._routes = _flatten(routes)

    def match(self, method: str, path: str) -> RouteMatch | None:
        scope = {"type": "http", "method": method, "path": path, "root_path": ""}
        for route in self._routes:
            matched, child = route.matches(scope)
            if matched is Match.FULL:
                surface = resolve_surface(route.endpoint)
                if surface is None:
                    return None
                return RouteMatch(route.path, dict(child.get("path_params", {})), surface)
        return None


def writes(match: RouteMatch, method: str, body: bytes) -> bool:
    """Whether this request to a shared route is a write (``RouteSurface.write_flag``)."""
    if method not in WRITE_METHODS or not match.shared_write:
        return False
    flag = match.surface.write_flag
    if not flag:
        return True
    try:
        payload = json.loads(body or b"{}")
    except ValueError:
        return True  # unreadable: let the center's validation answer it
    return isinstance(payload, dict) and payload.get(flag) is True


def refused(status: int, body: bytes) -> bool:
    """Whether a route turned the write down: an error status, or a refusal it answers
    with 200 and ``"success": false`` (quota limits, a replacement of a gone entry)."""
    if status >= 400:
        return True
    try:
        payload = json.loads(body or b"null")
    except ValueError:
        return False
    return isinstance(payload, dict) and payload.get("success") is False


# Headers an in-process request never carries over: it names this machine (base_url)
# and is no browser's (aiteam.api.local_boundary judges Host, Origin and Sec-Fetch-Site).
_NOT_REPLAYED = frozenset({"host", "origin", "sec-fetch-site"})


async def call_app(app: Any, method: str, path: str, *, query: str = "", headers: dict[str, str] | None = None,
                   body: bytes = b"") -> tuple[int, dict[str, str], bytes]:
    """Run one request through ``app`` in this process (all its middleware) and return
    (status, headers, body). Context variables set by the caller reach the route.

    The request is this process's own, not a browser's: it names this machine as Host
    and carries no browser provenance, whatever the replayed operation was first sent
    with (the local boundary checked that where it arrived)."""
    import httpx

    kept = {name: value for name, value in (headers or {}).items() if name.lower() not in _NOT_REPLAYED}
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url=f"http://{API_HOST}") as client:
        response = await client.request(
            method, path + (f"?{query}" if query else ""), headers=kept, content=body, timeout=None)
    return response.status_code, {k.lower(): v for k, v in response.headers.items()}, response.content
