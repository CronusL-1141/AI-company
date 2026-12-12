"""Isolated page and endpoints for the desktop window probe."""

import asyncio
import json
from pathlib import Path
from uuid import uuid4

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket

PAGE = Path(__file__).with_name("page.html").read_text(encoding="utf-8")


class PageFixture:
    def __init__(self, origin: str, outside_origin: str):
        self.origin = origin
        self.outside_origin = outside_origin
        self.receipt = uuid4().hex
        self.pages_loaded = 0
        self.writes = 0
        self.event_clients = 0
        self.events_sent = 0
        self.receipts = 0
        self.write_ready = asyncio.Event()
        self.app = Starlette(routes=[
            Route("/", self.page),
            Route("/write", self.write, methods=["POST"]),
            WebSocketRoute("/ws", self.events),
            Route("/complete", self.complete),
        ])

    async def page(self, _request: Request) -> HTMLResponse:
        self.pages_loaded += 1
        return HTMLResponse(PAGE.replace("OUTSIDE_ORIGIN", json.dumps(self.outside_origin)))

    async def write(self, request: Request) -> Response:
        if request.headers.get("origin") != self.origin:
            return Response(status_code=403)
        if await request.json() != {"value": "window-probe"}:
            return Response(status_code=422)
        if self.event_clients != 1 or self.writes:
            return Response(status_code=409)
        self.writes += 1
        self.write_ready.set()
        return Response(status_code=201)

    async def events(self, socket: WebSocket) -> None:
        if socket.headers.get("origin") != self.origin or self.event_clients:
            await socket.close()
            return
        self.event_clients += 1
        await socket.accept()
        await self.write_ready.wait()
        await socket.send_json({"value": "window-probe", "receipt": self.receipt})
        self.events_sent += 1
        await socket.close()

    async def complete(self, request: Request) -> Response:
        if not self.events_sent or self.receipts or request.query_params.get("receipt") != self.receipt:
            return Response(status_code=409)
        self.receipts += 1
        return HTMLResponse("<!doctype html><title>Window probe complete</title>")

    def observations(self) -> dict[str, int]:
        return {
            "pages_loaded": self.pages_loaded,
            "writes": self.writes,
            "event_clients": self.event_clients,
            "events_sent": self.events_sent,
            "receipts": self.receipts,
        }
