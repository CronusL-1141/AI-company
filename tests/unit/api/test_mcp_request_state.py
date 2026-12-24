"""What an MCP tool shares with the outermost layer of its HTTP request: a turn at the database, and
whether anyone read its answer. Over a real connection, where a client can hang up."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field

import pytest
from fastmcp import FastMCP
from fastmcp.server.dependencies import get_http_request
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.routing import Mount

from aiteam.api.middleware import SQLiteConcurrencyMiddleware, database_slot, when_out
from tests.mcp_wire import McpWire

from .conftest import _Server


@dataclass
class Service:
    """The tools of one server, and what they heard."""

    port: int = 0
    handle: Callable[[], Awaitable[str]] | None = None
    reached: list[bool] = field(default_factory=list)
    entered: threading.Event = field(default_factory=threading.Event)
    told: threading.Event = field(default_factory=threading.Event)

    async def sent(self, reached: bool) -> None:
        self.reached.append(reached)
        self.told.set()


@pytest.fixture
def service() -> Iterator[Service]:
    service, server = Service(), FastMCP("probe")

    @server.tool()
    async def say() -> str:
        return await service.handle()

    transport = server.http_app(transport="streamable-http", path="/")
    app = Starlette(routes=[Mount("/mcp/", transport)], lifespan=lambda _app: transport.lifespan(transport),
                    middleware=[Middleware(SQLiteConcurrencyMiddleware, max_concurrent=1, queue_timeout=0.05)])
    with _Server(app) as service.port:
        yield service


def test_a_tool_takes_its_turn_at_the_database_and_other_calls_never_wait_for_one(service) -> None:
    release, tries = threading.Event(), []

    async def handle() -> str:
        try:
            async with database_slot(get_http_request()):
                service.entered.set()
                await asyncio.to_thread(release.wait, 30)
        except TimeoutError:
            tries.append("no turn")
        return "done"

    service.handle = handle
    wire = McpWire(service.port)
    holding = wire.start("say", {})
    assert service.entered.wait(30)
    assert wire.call("say", {})["content"][0]["text"] == "done" and tries == ["no turn"]
    release.set()
    holding.getresponse().read()


def test_the_tool_hears_that_its_answer_was_read(service) -> None:
    async def handle() -> str:
        await when_out(get_http_request(), service.sent)
        return "said"

    service.handle = handle
    assert McpWire(service.port).call("say", {})["content"][0]["text"] == "said"
    assert service.told.wait(30) and service.reached == [True]


async def _response_over(request) -> None:
    async with asyncio.timeout(30):
        while not getattr(request.state, "answer_over", False):
            await asyncio.sleep(0.005)


@pytest.mark.parametrize("asks_first", [True, False], ids=["asked-before-it-left", "asked-after-it-left"])
def test_the_tool_hears_that_its_client_left(service, asks_first) -> None:
    async def handle() -> str:
        request = get_http_request()
        if asks_first:
            await when_out(request, service.sent)
        service.entered.set()
        await _response_over(request)
        if not asks_first:
            assert service.reached == []
            await when_out(request, service.sent)
        return "said"

    service.handle = handle
    call = McpWire(service.port).start("say", {})
    assert service.entered.wait(30)
    call.close()
    assert service.told.wait(30) and service.reached == [False]
