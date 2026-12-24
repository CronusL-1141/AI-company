"""Answers Codex's hook events, which arrive as tool calls (aiteam.mcp._hook_channel).

Codex's counterpart of ``aiteam.api.cc_turns`` and of the route in front of it: what the
payload and the calling thread say goes to the modules both hosts share, and their answer
goes back as the hook output Codex reads. Whatever goes wrong is logged and counted, and the
answer is then empty: an error result would put a red line in the user's session.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Coroutine
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from starlette.requests import Request

from aiteam.api import codex_homes, hook_ingest
from aiteam.api.codex_hook_adapter import BRIEF, Origin, ignored, normalize, render, text, wake_in
from aiteam.api.codex_threads import Threads, home_of
from aiteam.api.deps import get_hook_translator, get_repository
from aiteam.api.hook_copies import HookEntry
from aiteam.api.hook_ingest import HookEventPayload, counted
from aiteam.api.hook_translator import CODEX_UNREAD_CAPABLE
from aiteam.api.language import resolve_language
from aiteam.api.middleware import database_slot, note_hook_ingest, note_hook_time, when_out
from aiteam.api.turns import prompt
from aiteam.api.turns.facts import Answer, Prompt, Session
from aiteam.api.wake_push import template
from aiteam.clock import utc_now
from aiteam.hooks.agent_watermark import Said
from aiteam.mcp.codex_hooks import EVENTS, PROJECT, READER
from aiteam.paths import codex_home
from aiteam.services.tool_catalog_codex import render_catalog

logger = logging.getLogger(__name__)

HOST = "Codex"
# The channel reader a Codex session is until the ledger knows its channel name.
LEADER_READER = "leader-codex"
# An answer is out this long before Codex stops waiting for it.
_MARGIN_S = 1.5
# A tool about to run waits for its event to be on record, but no longer than this.
_RECORD_WAIT_S = 4.0


class CodexTurns:
    """One per API process: it knows the threads it has seen, and holds the work that missed its answer."""

    def __init__(self, app: FastAPI) -> None:
        self._app = app
        self._threads = Threads()
        self._working: set[asyncio.Task] = set()

    async def answer(self, payload: dict, thread_id: str, request: Request) -> str:
        """The hook output for an event of ``thread_id`` ("" when the host did not say). Never raises."""
        started, said = time.monotonic(), ""
        event = text(payload, "hook_event_name")
        with counted(f"{event} answer", HOST):
            if event not in EVENTS or not text(payload, "session_id"):
                raise ValueError("not a hook payload OS registers for")
            said = await self._in_time(event, self._answer(event, payload, thread_id, request), request)
        note_hook_time(request, time.monotonic() - started, f"{HOST} {event}")
        return said

    async def _in_time(self, event: str, work: Coroutine[Any, Any, Answer], request: Request) -> str:
        """The answer ``work`` comes to while Codex waits. It runs to its end anyway: a write is not cut off halfway."""
        working = self._hold(work)
        limit = _RECORD_WAIT_S if event == "PreToolUse" else EVENTS[event].timeout_s - _MARGIN_S
        try:
            done, _ = await asyncio.wait({working}, timeout=limit)
        except asyncio.CancelledError:  # the client took its call back
            self._hold(_unheard(working))
            raise
        if not done:
            logger.warning("%s %s took over %.1f s: answered with nothing", HOST, event, limit)
            self._hold(_unheard(working))
            return ""
        answer = working.result()
        await when_out(request, answer.sent)
        return render(event, answer)

    def _hold(self, work: Coroutine[Any, Any, Any]) -> asyncio.Task:
        task = asyncio.create_task(work)
        self._working.add(task)
        task.add_done_callback(self._working.discard)
        return task

    async def _answer(self, event: str, payload: dict, thread_id: str, request: Request) -> Answer:
        if ignored(payload):
            return Answer()
        async with database_slot(request):
            if event == "UserPromptSubmit":
                return await _on_prompt(payload, thread_id)
            recorded = None
            with counted(event, HOST):
                recorded = await self._record(event, payload, thread_id)
            says = _ANSWERS.get(event)
            context = await says(payload, recorded or {}) if says else ""
        return Answer(Said(model=(context,))) if context else Answer()

    async def _record(self, event: str, payload: dict, thread_id: str) -> dict | None:
        """Handle the payload as the event the forwarding script used to send; None when it is not recorded."""
        observed_at = utc_now().isoformat()
        origin = await self._origin(payload, thread_id)
        if origin is None:
            total = note_hook_ingest("unplaced")
            logger.info("%s %s of thread %s not recorded: whose it is, is not known (total %d)",
                        HOST, event, thread_id or "(none)", total)
            return None
        internal = await asyncio.to_thread(normalize, payload, origin, observed_at)
        if internal is None:
            raise ValueError("the event's very skeleton is too large")
        data = HookEventPayload.model_validate(internal).event()
        if thread_id == data["session_id"]:
            data[CODEX_UNREAD_CAPABLE] = True  # its own thread is the one that reads the reminder
        recorder = getattr(self._app.state, "codex_usage_recorder", None)
        if recorder is not None and data.get("transcript_path"):
            recorder.mark(data["transcript_path"])  # whatever becomes of the event, its session writes to this log
        return await hook_ingest.take(data, HookEntry.HTTP, get_hook_translator(), None)

    async def _origin(self, payload: dict, thread_id: str) -> Origin | None:
        """Whose the event is; None when it comes from a thread not known to be the session's or a sub-agent's."""
        session_id = text(payload, "session_id")
        leaders = await get_repository().find_session_leaders(session_id)
        leader = leaders[0] if len(leaders) == 1 else None
        home, homes = await asyncio.to_thread(_homes, payload, leader.codex_home_dir if leader else None)
        thread = await self._threads.owner(thread_id, session_id, homes)
        if thread is None and thread_id != session_id:
            return None
        helper = thread is not None and thread.id != thread_id
        return Origin(thread, helper, str(home), leader.codex_host_pid if leader else None)


async def _on_prompt(payload: dict, thread_id: str) -> Answer:
    """A sub-agent's or a review's prompt is not the user's: it would take what the session is owed."""
    if thread_id != text(payload, "session_id"):
        return Answer()
    home, _ = await asyncio.to_thread(_homes, payload)
    return await prompt.answer(get_repository(), Session(
        host="codex", id=thread_id, cwd=text(payload, "cwd"), transcript=text(payload, "transcript_path"),
        config_dir=str(home), project=text(payload, PROJECT), reader=text(payload, READER) or LEADER_READER,
        brief=BRIEF, one_line=True), Prompt(wake=wake_in(payload)))


async def _read_only_tools(payload: dict, _recorded: dict) -> str:
    """What a sub-agent starts with: the tools that only read, by name and purpose."""
    language = (await resolve_language(cwd=text(payload, "cwd") or None, host="codex"))["effective"]
    home, _ = await asyncio.to_thread(_homes, payload)
    return await asyncio.to_thread(render_catalog, payload, audience="subagent", language=language, home=home)


async def _unread_messages(_payload: dict, recorded: dict) -> str:
    hint = recorded.get("codex_unread_hint")
    return template.tool_hint(hint) if hint else ""


# What an event on record is answered with, by the payload and what its handling came to.
_ANSWERS: dict[str, Callable[[dict, dict], Awaitable[str]]] = {
    "SubagentStart": _read_only_tools,
    "PostToolUse": _unread_messages,
}


def _homes(payload: dict, recorded: str | None = None) -> tuple[Path, list[Path]]:
    """The session's Codex home, and every one its state may be in. Blocking.

    ``recorded``: what the session's own processes reported. Its spelling stays when both name one folder.
    """
    named = [Path(recorded)] if recorded else []
    if (spelled := home_of(text(payload, "transcript_path"))) and not (
            named and codex_homes.same_directory(named[0], spelled)):
        named.insert(0, spelled)
    named.append(codex_home())
    return named[0], named


async def _unheard(working: asyncio.Task[Answer]) -> None:
    """Nobody waits for the answer any more: what it says was not said."""
    with counted("late answer", HOST):
        answer = await working
        if answer.sent is not None:
            await answer.sent(False)
