"""Answers Codex's hook events, which arrive as tool calls (aiteam.mcp._hook_channel).

Codex's counterpart of ``aiteam.api.cc_turns`` and of the route in front of it: what the
payload and the calling thread say, and the facts its session's start left
(aiteam.hooks.session_facts), goes to the modules both hosts share, and their answer goes
back as the hook output Codex reads. Whatever goes wrong is logged and counted, and the
answer is then empty: an error result would put a red line in the user's session.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Coroutine
from pathlib import Path
from typing import Any, NamedTuple

import psutil
from fastapi import FastAPI
from starlette.requests import Request

from aiteam.api import codex_homes, codex_tool_guard, hook_ingest, launch_arrivals, tool_refusal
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
from aiteam.hooks import session_facts
from aiteam.hooks.agent_watermark import Said
from aiteam.hooks.session_facts import SessionFacts
from aiteam.mcp.codex_hooks import EVENTS, PROJECT, READER
from aiteam.paths import codex_home, os_data_dir
from aiteam.services.tool_catalog_codex import render_catalog

logger = logging.getLogger(__name__)

HOST = "Codex"
# The channel reader a Codex session is until the ledger knows its channel name.
LEADER_READER = "leader-codex"
# An answer is out this long before Codex stops waiting for it.
_MARGIN_S = 1.5
# How long an answer that lets a tool run waits for the event to be on record, from its arrival.
_RECORD_WAIT_S = 4.0


class Call(NamedTuple):
    """An event as it came in."""

    event: str
    payload: dict
    thread_id: str  # who made the call; "" when the host did not say
    facts: SessionFacts  # what the session's start left

    def said(self, key: str) -> str:
        return text(self.payload, key)

    @property
    def is_sessions_own(self) -> bool:
        return self.thread_id == self.said("session_id")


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
            if event == tool_refusal.EVENT:
                said = render(event, await self._before_a_tool(payload, thread_id, request))
            else:
                said = await self._in_time(event, self._answer(event, payload, thread_id, request), request)
        note_hook_time(request, time.monotonic() - started, f"{HOST} {event}")
        return said

    async def _before_a_tool(self, payload: dict, thread_id: str, request: Request) -> Answer:
        """Judge the tool call and record it, side by side: a busy database must not hold up the judgement."""
        loop = asyncio.get_running_loop()
        arrived = loop.time()
        recording = self._hold(self._put_on_record(payload, thread_id, request))
        answer = Answer()
        with counted("tool guard", HOST):
            answer = await codex_tool_guard.answer(payload, thread_id, request.headers.get("user-agent", ""))
        if answer.refused is None:
            await asyncio.wait({recording}, timeout=max(0.0, arrived + _RECORD_WAIT_S - loop.time()))
        else:
            never_ran = tool_refusal.never_ran(payload, answer.refused)
            self._hold(self._put_on_record(never_ran, thread_id, request, after=recording))
        return answer

    async def _put_on_record(self, payload: dict, thread_id: str, request: Request,
                             after: asyncio.Task | None = None) -> None:
        if after is not None:
            await asyncio.wait({after})
        event = payload["hook_event_name"]
        with counted(event, HOST):
            await self._answer(event, payload, thread_id, request)

    async def _in_time(self, event: str, work: Coroutine[Any, Any, Answer], request: Request) -> str:
        """The answer ``work`` comes to while Codex waits. It runs to its end anyway: a write is not cut off halfway."""
        working = self._hold(work)
        limit = EVENTS[event].timeout_s - _MARGIN_S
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
        facts = await asyncio.to_thread(session_facts.load, os_data_dir(), None, text(payload, "session_id"))
        call = Call(event, payload, thread_id, facts)
        async with database_slot(request):
            if event == "UserPromptSubmit":
                return await self._prompt(call)
            recorded = None
            with counted(event, HOST):
                recorded = await self._record(call)
            says = _ANSWERS.get(event)
            context = await says(call, recorded or {}) if says else ""
        return Answer(Said(model=(context,))) if context else Answer()

    async def _prompt(self, call: Call) -> Answer:
        """A sub-agent's or a review's prompt is not the user's: it would take what the session is owed."""
        if not call.is_sessions_own:
            return Answer()
        with counted("launched session", HOST):
            await self._arrived(call)
        home, _ = await asyncio.to_thread(_homes, call)
        return await prompt.answer(get_repository(), Session(
            host="codex", id=call.thread_id, cwd=call.said("cwd"), transcript=call.said("transcript_path"),
            config_dir=str(home), project=call.said(PROJECT), reader=call.said(READER) or LEADER_READER,
            language=call.facts.language, brief=BRIEF, one_line=True), Prompt(wake=wake_in(call.payload)))

    async def _arrived(self, call: Call) -> None:
        """The session's first prompt settles the launch that opened it, where its start did not reach the service."""
        if not (call.facts.launch_id and launch_arrivals.might_be_pending(get_repository())):
            return
        now = utc_now()
        internal = await self._internal(call, now.isoformat())
        if internal is not None:
            get_hook_translator().schedule_codex_launch_prompt(
                session_id=call.thread_id, cwd=call.said("cwd"), at=now,
                metadata={**internal, "launch_id": call.facts.launch_id})

    async def _record(self, call: Call) -> dict | None:
        """Handle the payload as the event the forwarding script used to send; None when it is not recorded."""
        internal = await self._internal(call, utc_now().isoformat())
        if internal is None:
            total = note_hook_ingest("unplaced")
            logger.info("%s %s of thread %s not recorded: whose it is, is not known (total %d)",
                        HOST, call.event, call.thread_id or "(none)", total)
            get_hook_translator().catch_up_at_its_end(call.payload)
            return None
        data = HookEventPayload.model_validate(internal).event()
        if call.thread_id == data["session_id"]:
            data[CODEX_UNREAD_CAPABLE] = True  # its own thread is the one that reads the reminder
        recorder = getattr(self._app.state, "codex_usage_recorder", None)
        if recorder is not None and data.get("transcript_path"):
            recorder.mark(data["transcript_path"])  # whatever becomes of the event, its session writes to this log
        return await hook_ingest.take(data, HookEntry.HTTP, get_hook_translator(), None)

    async def _internal(self, call: Call, observed_at: str) -> dict | None:
        """The event in the translator's form; None when it is not known whose it is."""
        origin = await self._origin(call)
        if origin is None:
            return None
        internal = await asyncio.to_thread(normalize, call.payload, origin, observed_at)
        if internal is None:
            raise ValueError("the event's very skeleton is too large")
        return internal

    async def _origin(self, call: Call) -> Origin | None:
        """Whose the event is; None when it comes from a thread not known to be the session's or a sub-agent's."""
        session_id = call.said("session_id")
        leaders = await get_repository().find_session_leaders(session_id)
        leader = leaders[0] if len(leaders) == 1 else None
        home, homes = await asyncio.to_thread(_homes, call, leader.codex_home_dir if leader else None)
        thread = await self._threads.owner(call.thread_id, session_id, homes)
        if thread is None and not call.is_sessions_own:
            return None
        helper = thread is not None and thread.id != call.thread_id
        host_pid = await asyncio.to_thread(_host_pid, call.facts) or (leader.codex_host_pid if leader else None)
        return Origin(thread, helper, str(home), host_pid)


async def _read_only_tools(call: Call, _recorded: dict) -> str:
    """What a sub-agent starts with: the tools that only read, by name and purpose."""
    language = (await resolve_language(cwd=call.said("cwd") or None, host="codex",
                                       fallback_language=call.facts.language))["effective"]
    home, _ = await asyncio.to_thread(_homes, call)
    return await asyncio.to_thread(render_catalog, call.payload, audience="subagent", language=language, home=home)


async def _unread_messages(_call: Call, recorded: dict) -> str:
    hint = recorded.get("codex_unread_hint")
    return template.tool_hint(hint) if hint else ""


# What an event on record is answered with, by the call and what its handling came to.
_ANSWERS: dict[str, Callable[[Call, dict], Awaitable[str]]] = {
    "SubagentStart": _read_only_tools,
    "PostToolUse": _unread_messages,
}


def _homes(call: Call, recorded: str | None = None) -> tuple[Path, list[Path]]:
    """The session's Codex home, and every one its state may be in. Blocking.

    ``recorded``: what the session's row has of it, for a session whose start left no facts.
    What its own process reported keeps its spelling when the transcript names the same folder.
    """
    reported = call.facts.config_dir or recorded
    named = [Path(reported)] if reported else []
    if (spelled := home_of(call.said("transcript_path"))) and not (
            named and codex_homes.same_directory(named[0], spelled)):
        named.insert(0, spelled)
    named.append(codex_home())
    return named[0], named


# ``ps`` gives whole seconds, and on Linux counts them from a boot time it rounds.
_SAME_START_S = 2.0


def _host_pid(facts: SessionFacts) -> int | None:
    """The Codex process the start ran in, while that one still has its number. Blocking."""
    try:
        started = psutil.Process(facts.host_pid).create_time() if facts.host_pid > 0 else None
    except psutil.Error:
        return None
    return facts.host_pid if started is not None and abs(started - facts.host_started) <= _SAME_START_S else None


async def _unheard(working: asyncio.Task[Answer]) -> None:
    """Nobody waits for the answer any more: what it says was not said."""
    with counted("late answer", HOST):
        answer = await working
        if answer.sent is not None:
            await answer.sent(False)
