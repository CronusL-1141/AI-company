"""A wake push world: the channel identity world, plus switches, push jobs and recording transports.

Hosts send through the real channel route with the headers their MCP servers set;
hook events go through the real hook route; the ledger and the bindings are read
back from the database file. The transports record what they were asked and answer
with the production result type and reason codes.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from datetime import timedelta

import httpx

from aiteam.api import settings_file
from aiteam.api.wake_push import entry, switches
from aiteam.api.wake_push.transport import Push, Target, TransportResult
from aiteam.clock import utc_now
from aiteam.types import HarnessId, WakeReason, WakeStage

from ..identity.world import Api

CC_SEND = "mcp__ai-team-os__channel_send"
CODEX_SEND = "mcp__ai_team_os__channel_send"
CC_TOOLS = "mcp__ai-team-os__"
CODEX_TOOLS = "mcp__ai_team_os__"


@dataclass
class RecordingTransport:
    """A transport that writes nothing: it records each call and answers ``result``."""

    result: TransportResult = field(default_factory=lambda: TransportResult(WakeStage.WRITTEN))
    unreachable_reason: WakeReason | None = None
    delivered: list[tuple[Target, Push]] = field(default_factory=list)
    before_deliver: object = None

    async def unavailable(self) -> str | None:
        return None

    async def unreachable(self, target: Target) -> str | None:
        if callable(self.before_deliver):
            await self.before_deliver()
        return self.unreachable_reason

    async def deliver(self, target: Target, push: Push) -> TransportResult:
        self.delivered.append((target, push))
        return self.result


def mcp_answer(response: httpx.Response) -> dict:
    """The MCP completion shape, including channel_send's structured rejection."""
    if response.is_success:
        return response.json()
    if response.status_code == 400:
        body = response.json()
        if isinstance(body.get("rejected"), list):
            return body
    return {"success": False, "error": f"HTTP {response.status_code}: {response.reason_phrase}",
            "detail": response.text}


def tool_response(host: str, answer: dict | None) -> object:
    """A completed MCP call's result as each host reports it: Claude Code the content blocks, Codex the result."""
    blocks = [] if answer is None else [{"type": "text", "text": json.dumps(answer)}]
    return blocks if host == "cc" else {"content": blocks}


class WakeWorld(Api):
    """One API process lifetime with wake push started."""

    def __init__(self, tmp_path, app, transports) -> None:
        super().__init__(tmp_path, app)
        self.transports = transports

    async def start(self) -> None:
        await super().start()
        entry.start()
        await switches.start(settings_file.load_config())

    async def stop(self) -> None:
        await self.settled()
        await entry.drain(5)
        await super().stop()

    async def settled(self) -> None:
        """Wait for the push jobs started so far."""
        if entry._jobs is not None:
            assert await entry._jobs.flights.drain(10)

    # -- sessions --------------------------------------------------------------

    async def cc_session(self, session_id: str, *, alive: bool = True) -> str:
        self.register_cc(session_id, alive=alive)
        await self.cc("SessionStart", session_id, source="startup")
        return (await self.identity(session_id)).name

    async def codex_session(self, thread: str) -> str:
        await self.codex("SessionStart", thread, source="startup")
        return (await self.identity(thread)).name

    # -- channel calls as the hosts make them -------------------------------------

    async def send_as(self, host: str, session_id: str, mentions: list[str], *, channel: str = "team:wake",
                      sender: str = "peer", observe: bool = True, headers: dict | None = None,
                      status: int = 201) -> str:
        """A host's channel_send: start event, the REST send with its headers, completion with its answer."""
        arguments = {"channel": channel, "message": "hi", "sender": sender, "mentions": mentions}
        call = self.next_call()
        if observe:
            await self._tool(host, "PreToolUse", session_id, "channel_send", arguments, call)
        if headers is None:
            headers = {"X-CC-Session-Id": session_id} if host == "cc" else {"X-Aiteam-Mcp-Session-Id": "mcp-1"}
        response = await self.client.post(f"/api/channels/{channel}/messages", headers=headers, json={
            "sender": sender, "content": "hi", "mentions": mentions, "project_id": self.project_id})
        assert response.status_code == status, response.text
        if observe:
            await self._tool(host, "PostToolUse", session_id, "channel_send", arguments, call,
                             answer=mcp_answer(response))
        await self.settled()
        return response.json()["data"]["id"] if response.is_success else ""

    async def read_as(self, host: str, session_id: str, channel: str = "team:wake", *, tool: str = "channel_read",
                      **arguments) -> None:
        """A completed read or acknowledgement, with the answer from the real route."""
        call = self.next_call()
        arguments = {"channel": channel, **arguments}
        await self._tool(host, "PreToolUse", session_id, tool, arguments, call)
        await self._tool(host, "PostToolUse", session_id, tool, arguments, call,
                         answer=await self._answer(tool, arguments))

    async def _answer(self, tool: str, arguments: dict) -> dict:
        channel = arguments["channel"]
        if tool == "channel_read":
            return mcp_answer(await self.client.get(f"/api/channels/{channel}/messages"))
        if tool == "channel_read_ack":
            return mcp_answer(await self.client.post(f"/api/channels/{channel}/read-cursor", json={
                "reader": arguments["reader"], "project_id": arguments.get("project_id") or self.project_id,
                "last_read_at": arguments.get("last_read_at") or utc_now().isoformat()}))
        raise ValueError(f"Unsupported channel read tool: {tool}")

    async def _tool(self, host: str, event: str, session_id: str, tool: str, arguments: dict, call: str, *,
                    answer: dict | None = None) -> None:
        completion = {"tool_response": tool_response(host, answer)} if event == "PostToolUse" else {}
        if host == "cc":
            await self.cc(event, session_id, tool_name=CC_TOOLS + tool, tool_input=arguments, tool_use_id=call,
                          **completion)
        else:
            await self.codex(event, session_id, tool_name=CODEX_TOOLS + tool, tool_input=arguments,
                             tool_use_id=call, **completion)

    # -- reads, from the file --------------------------------------------------------

    def rows(self) -> list[dict]:
        with sqlite3.connect(self.db_path) as connection:
            connection.row_factory = sqlite3.Row
            return [dict(row) for row in connection.execute(
                "SELECT * FROM channel_wake_deliveries ORDER BY decided_at, rowid")]

    def bindings(self) -> list[dict]:
        with sqlite3.connect(self.db_path) as connection:
            connection.row_factory = sqlite3.Row
            return [dict(row) for row in connection.execute("SELECT * FROM channel_wake_bindings")]

    def seed_legacy_wait(self, session_id: str, harness: HarnessId, channel: str = "team:wake") -> None:
        """Simulate upgrading a database while a wait was still registered."""
        now = utc_now().replace(tzinfo=None)
        with closing(sqlite3.connect(self.db_path)) as connection, connection:
            connection.execute("""
                INSERT INTO channel_wake_bindings
                    (project_id, channel, session_id, harness, wait_until, wait_call_id, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (self.project_id, channel, session_id, harness.value,
                  (now + timedelta(hours=1)).isoformat(sep=" "), "legacy-wait", now.isoformat(sep=" ")))

    def outcome(self, mention: str) -> tuple[str, str, str]:
        """(stage, reason, level) of the latest row for a mention."""
        row = [row for row in self.rows() if row["mention"] == mention][-1]
        return row["stage"], row["reason"], row["level"]

    def delivered_to(self, harness: HarnessId) -> list[str]:
        return [target.session_id for target, _ in self.transports[harness].delivered]
