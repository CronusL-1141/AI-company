"""The hook channel: a host's hook events arrive as calls of a tool nobody lists.

First of the server's middleware, before a call is placed in a project
(``_http_context``): a hook runs in any folder, registered or not. Without a handler, as in a
stdio process, the name is unknown like any other.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from fastmcp.server.dependencies import get_http_request
from fastmcp.server.middleware import Middleware
from fastmcp.tools import ToolResult
from mcp.types import TextContent
from starlette.requests import Request

from aiteam.mcp.codex_hooks import TOOL

# (the hook's payload, the thread that calls, "" when the host did not say, the HTTP request) -> its output
Handler = Callable[[dict, str, Request], Awaitable[str]]


class HookChannel(Middleware):
    def __init__(self) -> None:
        self._handler: Handler | None = None

    def serve(self, handler: Handler) -> None:
        """Answer hook calls with ``handler`` from now on. It must not raise: the user would see a red line."""
        self._handler = handler

    async def on_call_tool(self, context, call_next):
        if self._handler is None or context.message.name != TOOL:
            return await call_next(context)
        # fastmcp keeps the caller's metadata off the message.
        called_with = context.fastmcp_context.request_context.meta
        thread = (called_with.model_extra or {}).get("threadId") if called_with else None
        said = await self._handler(
            context.message.arguments or {}, thread if isinstance(thread, str) else "", get_http_request())
        return ToolResult(content=[TextContent(type="text", text=said)])
