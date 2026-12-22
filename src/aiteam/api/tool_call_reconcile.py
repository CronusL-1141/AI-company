"""Fills in the Claude Code tool calls that no hook event brought.

A tool event is posted once, as it happens; one the service was not there for, or too busy
for, is not sent again. The call is in the session's transcript all the same. This module
reads every transcript on from where it was last read and adds what the database lacks
(docs/architecture-optimization-design.md §3.2).

What a call leaves is its activity row and, for a few tools, records beside it
(services.tool_call_records): who was dispatched, what was sent, asked or decided. The
rows are written here, in one transaction with the position. The records beside them are
the translator's: it is handed the payload of each event that never came, and writes what
that event would have left at the time, and nothing that speaks of the present. Which
events came is read off the call's row, which live handling writes after them
(TranscriptToolCallStore.recorded). The records are written before the position is, and
each is identified by its call: a process killed in between does it over, and leaves one
of each.

It runs when something ended, never on a timer:

* a turn or the session (Stop, SessionEnd): the session's transcript and those of its
  sub-agents;
* a sub-agent (SubagentStop): its own transcript;
* the previous service (a start): every transcript written to since.

Lines the host has not written yet when an event arrives are past the stored position, so
the next of these reads them.

Only calls that started after this database first ran this code are taken: what older
versions missed stays as it is, and a transcript older than that is passed over up to
there. The bound is a time, not each file's end as first seen, so it holds for a file that
is only met later (a config folder no session had reported yet) as well.

The usage parses keep reading the same files on their own. They start over from the
beginning after a restart and skip most turns; this position is stored, and has to move on
every one.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

from aiteam import one_shot_child
from aiteam.clock import parse_utc, utc_now
from aiteam.services import claude_backfill_sources, transcript_tool_calls
from aiteam.services.tool_call_records import IGNORED_TOOLS, leaves_records
from aiteam.services.transcript_path import TranscriptRef, parse_transcript_path
from aiteam.storage.cc_session_config_dirs import CcSessionConfigDirStore
from aiteam.storage.transcript_tool_calls import TranscriptToolCallStore
from aiteam.types import (
    Agent,
    TranscriptBatch,
    TranscriptCallEnd,
    TranscriptCallEvent,
    TranscriptCallStart,
    TranscriptPosition,
)

logger = logging.getLogger(__name__)

# The agent a transcript's calls belong to, registered if its own events were lost; None when nothing
# is to be made up for from this transcript.
OwnerOf = Callable[[str, TranscriptRef, TranscriptBatch], Awaitable[Agent | None]]
# Records what a tool event leaves beside its call's row: its payload, when it happened, the caller.
RecordBeside = Callable[[dict[str, Any], datetime, Agent], Awaitable[None]]

# Calls (starts and ends) of one read, written in one transaction.
CALLS_PER_READ = 1000
# Up to this much is read in a worker thread, about 20 ms; more goes to a child process,
# which costs its start but leaves the event loop the GIL.
THREAD_BYTES = 4_000_000
_CHILD_TIMEOUT_S = 120.0


class ToolCallReconciler:
    """Reads transcripts on and fills in what the database lacks of their calls."""

    def __init__(self, db_url: str, owner_of: OwnerOf, record_beside: RecordBeside) -> None:
        self._store = TranscriptToolCallStore(db_url)
        self._config_dirs = CcSessionConfigDirStore(db_url)
        self._owner_of = owner_of
        self._record_beside = record_beside
        # One transcript at a time: the reads are CPU work, and a position has one writer.
        self._reading = asyncio.Lock()
        self._since: datetime | None = None

    async def since(self) -> datetime:
        """From when on calls are taken from transcripts: when this was first asked of the database."""
        if self._since is None:
            self._since = await self._store.cutoff(utc_now())
        return self._since

    async def catch_up(self, transcript: str) -> None:
        """Read on in one transcript; a main session's brings its sub-agents' along."""
        if paths := await asyncio.to_thread(_with_subagents, Path(transcript)):
            await self._read_on(paths, await self._store.positions(paths))

    async def catch_up_all(self) -> None:
        """Read on in every transcript written to since this database takes calls from them."""
        since = await self.since()
        known = await self._store.positions()
        reported = await self._config_dirs.folders()
        paths = await asyncio.to_thread(_written_since, since, reported, known)
        await self._store.forget(known.keys() - paths.keys())
        await self._read_on(paths, known)

    async def _read_on(self, sizes: dict[str, int], known: dict[str, TranscriptPosition]) -> None:
        for path, size in sizes.items():
            if size == known.get(path, TranscriptPosition()).offset:
                continue
            try:
                async with self._reading:
                    await self._read_one(path)
            except Exception:  # noqa: BLE001 - its position stands; the other files are read all the same
                logger.warning("could not fill in tool calls from %s", path, exc_info=True)

    async def _read_one(self, path: str) -> None:
        ref, since = parse_transcript_path(path), await self.since()
        position = (await self._store.positions([path])).get(path, TranscriptPosition())
        more = True
        while more:
            batch = await _read(path, ref.session_id, position, since)
            if batch.position == position:
                return
            await self._take_in(path, ref, batch)
            position, more = batch.position, batch.more

    async def _take_in(self, path: str, ref: TranscriptRef, batch: TranscriptBatch) -> None:
        """Add what the database lacks of the calls of one read."""
        starts = [call for call in batch.starts if call.tool_name not in IGNORED_TOOLS]
        recorded = await self._store.recorded(ref.session_id, {call.tool_use_id for call in [*starts, *batch.ends]})
        owner = await self._owner_of(path, ref, batch) if starts or recorded else None
        if owner is None:
            await self._store.pass_over(path, batch.position)
            return
        missing = [call for call in starts if call.tool_use_id not in recorded]
        lost = _lost_events(starts, batch.ends, recorded)
        payloads = await asyncio.to_thread(_payloads, path, ref, batch.agent_type, lost) if lost else []
        for payload, at in payloads:
            await self._record_beside(payload, at, owner)
        await self._store.record(
            path, batch.position, session_id=ref.session_id, agent_id=owner.id, agent_name=batch.agent_type,
            starts=missing, ends=batch.ends)
        if missing or payloads:
            logger.info("Filled in %d tool calls of session %s from its transcript, and what %d lost events "
                        "leave beside theirs", len(missing), ref.session_id[:8], len(payloads))


def _lost_events(
    starts: Iterable[TranscriptCallStart], ends: Iterable[TranscriptCallEnd], recorded: Mapping[str, Collection[str]],
) -> list[TranscriptCallEvent]:
    """The starts and ends the host posted that did not get here."""

    def came(phase: str, call: TranscriptCallEvent) -> bool:
        return phase in recorded.get(call.tool_use_id, ())

    turned_down = {end.tool_use_id for end in ends if not end.ran}
    return [*(call for call in starts if not came("start", call) and call.tool_use_id not in turned_down),
            *(call for call in ends if not came("end", call) and call.ran and call.started is not None)]


def _payloads(
    path: str, ref: TranscriptRef, agent_type: str, events: Iterable[TranscriptCallEvent],
) -> list[tuple[dict[str, Any], datetime]]:
    """The payloads of those events that leave more than their call's row, and when each happened."""
    agent = {"agent_id": ref.cc_agent_id, "agent_type": agent_type} if ref.cc_agent_id else {}
    with open(path, "rb") as file:
        posted = [(transcript_tool_calls.hook_payload(file, ref.session_id, call, leaves_records), parse_utc(call.at))
                  for call in events]
    return [({**payload, **agent}, at) for payload, at in posted if payload is not None]


async def _read(path: str, session_id: str, position: TranscriptPosition, since: datetime) -> TranscriptBatch:
    """One read of a transcript: in a thread, or in a process of its own when there is much to read."""
    size = (await asyncio.to_thread(os.stat, path)).st_size
    if (size - position.offset if size >= position.offset else size) <= THREAD_BYTES:
        return await asyncio.to_thread(
            transcript_tool_calls.read, path, session_id, position, since=since, limit=CALLS_PER_READ)
    async with one_shot_child.started(transcript_tool_calls.__name__, what="transcript tool call reader") as child:
        reply = await child.reply(
            {"path": path, "session_id": session_id, "position": asdict(position),
             "since": since.isoformat(), "limit": CALLS_PER_READ}, {"position"}, timeout=_CHILD_TIMEOUT_S)
    return await asyncio.to_thread(TranscriptBatch.from_json, reply)


def _with_subagents(transcript: Path) -> dict[str, int]:
    """The transcript and, for a main session's, its sub-agents', with their sizes."""
    return _sizes([transcript, *transcript.with_suffix("").glob("subagents/**/agent-*.jsonl")])


def _written_since(since: datetime, reported: Iterable[str], known: Iterable[str]) -> dict[str, int]:
    """Every transcript of this machine's config folders written to since then, with its size.

    Main sessions first: a session's Leader is registered from its own transcript, which
    says where the session was started, before its sub-agents need it.
    """
    roots = claude_backfill_sources.project_roots(reported, known)
    paths = [path for pattern in ("*/*.jsonl", "*/*/subagents/**/agent-*.jsonl")
             for root in roots for path in root.glob(pattern)]
    return _sizes(paths, since)


def _sizes(paths: Iterable[Path], since: datetime | None = None) -> dict[str, int]:
    """Size by path of those that are transcripts and there, written to since ``since`` if given."""
    sizes = {}
    for path in paths:
        try:
            found = path.stat()
        except OSError:
            continue  # gone since it was listed, or never written
        if parse_transcript_path(str(path)) and (since is None or found.st_mtime >= since.timestamp()):
            sizes[str(path)] = found.st_size
    return sizes
