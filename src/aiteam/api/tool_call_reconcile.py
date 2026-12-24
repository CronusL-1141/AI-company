"""Fills in the tool calls that no hook event brought.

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
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import Any, BinaryIO, Protocol

from aiteam import one_shot_child
from aiteam.clock import parse_utc, utc_now
from aiteam.services.tool_call_records import IGNORED_TOOLS
from aiteam.storage.transcript_tool_calls import CallRows, TranscriptToolCallStore
from aiteam.types import (
    Agent,
    TranscriptBatch,
    TranscriptCallEnd,
    TranscriptCallEvent,
    TranscriptCallStart,
    TranscriptPosition,
)

logger = logging.getLogger(__name__)

# Records what a tool event leaves beside its call's row: its payload, when it happened, the caller.
RecordBeside = Callable[[dict[str, Any], datetime, Agent], Awaitable[None]]

# Calls (starts and ends) of one read, written in one transaction.
CALLS_PER_READ = 1000
# Up to this much is read in a worker thread, about 20 ms; more goes to a child process,
# which costs its start but leaves the event loop the GIL.
THREAD_BYTES = 4_000_000
_CHILD_TIMEOUT_S = 120.0


class Transcript(Protocol):
    """One transcript: how its lines are read, and whose calls they hold."""

    id: str  # what the host knows it by: calls in it that say they are another's are not taken
    reader: ModuleType  # ``read`` and ``child_main`` (services.transcript_lines.answer)
    rows: CallRows

    async def owner(self, batch: TranscriptBatch) -> Agent | None:
        """The agent the calls belong to, registered if its own events were lost; None when nothing
        is to be made up for from this transcript."""

    def payload(self, file: BinaryIO, call: TranscriptCallEvent, agent_type: str) -> dict[str, Any] | None:
        """What the host posted at this moment of a call; None if that leaves nothing beside its row."""


class TranscriptHost(Protocol):
    """One host's transcripts on this machine: which files they are, and what belongs together."""

    cutoff: int  # which cutoff is this host's (TranscriptToolCallStore.cutoff)

    def key(self, path: str) -> str | None:
        """What the position of a transcript is stored under, itself its own key; None for any other file."""

    async def with_subagents(self, path: str) -> Collection[Path]:
        """The transcript and, for a main session's, its sub-agents'."""

    async def every(self, known: Collection[str]) -> Collection[Path]:
        """All there are, a session's own before its sub-agents': who dispatched is registered first.
        ``known``: the keys of the positions there are."""

    async def open(self, path: str) -> Transcript | None:
        """The transcript in this file; None if nothing of it is taken in, now at least."""


class ToolCallReconciler:
    """Reads transcripts on and fills in what the database lacks of their calls."""

    def __init__(self, db_url: str, hosts: Sequence[TranscriptHost], record_beside: RecordBeside) -> None:
        self._store = TranscriptToolCallStore(db_url)
        self._hosts = hosts
        self._record_beside = record_beside
        # One transcript at a time: the reads are CPU work, and a position has one writer.
        self._reading = asyncio.Lock()
        self._cutoffs: dict[int, datetime] = {}

    async def start(self) -> None:
        """Calls count from the first of these on."""
        for host in self._hosts:
            await self._since(host)

    async def _since(self, host: TranscriptHost) -> datetime:
        """From when on calls are taken from a host's transcripts: when this was first asked of the database."""
        if host.cutoff not in self._cutoffs:
            self._cutoffs[host.cutoff] = await self._store.cutoff(host.cutoff, utc_now())
        return self._cutoffs[host.cutoff]

    def takes(self, path: str) -> bool:
        """Whether this is where one of the hosts keeps a transcript."""
        return self._host_of(path) is not None

    def _host_of(self, path: str) -> TranscriptHost | None:
        return next((host for host in self._hosts if host.key(path) is not None), None)

    async def catch_up(self, transcript: str) -> None:
        """Read on in one transcript that is one of the hosts'; a main session's brings its sub-agents' along."""
        host = self._host_of(transcript)
        if sizes := await asyncio.to_thread(_sizes, host, await host.with_subagents(transcript)):
            await self._read_on(host, sizes, await self._store.positions([host.key(path) for path in sizes]))

    async def catch_up_all(self) -> None:
        """Read on in every transcript written to since this database takes calls from them."""
        positions = await self._store.positions()
        for host in self._hosts:
            since = await self._since(host)
            known = {key: position for key, position in positions.items() if host.key(key) is not None}
            sizes = await asyncio.to_thread(_sizes, host, await host.every(known), since)
            await self._store.forget(known.keys() - {host.key(path) for path in sizes})
            await self._read_on(host, sizes, known)

    async def _read_on(self, host: TranscriptHost, sizes: dict[str, int], known: dict[str, TranscriptPosition]) -> None:
        for path, size in sizes.items():
            if size == known.get(host.key(path), TranscriptPosition()).offset:
                continue
            try:
                async with self._reading:
                    await self._read_one(host, path)
            except Exception:  # noqa: BLE001 - its position stands; the other files are read all the same
                logger.warning("could not fill in tool calls from %s", path, exc_info=True)

    async def _read_one(self, host: TranscriptHost, path: str) -> None:
        if (transcript := await host.open(path)) is None:
            return
        key, since = host.key(path), await self._since(host)
        position = (await self._store.positions([key])).get(key, TranscriptPosition())
        more = True
        while more:
            batch = await _read(path, transcript, position, since)
            if batch.position == position:
                return
            await self._take_in(key, path, transcript, batch)
            position, more = batch.position, batch.more

    async def _take_in(self, key: str, path: str, transcript: Transcript, batch: TranscriptBatch) -> None:
        """Add what the database lacks of the calls of one read."""
        starts = [call for call in batch.starts if call.tool_name not in IGNORED_TOOLS]
        recorded = await self._store.recorded(transcript.rows, {call.tool_use_id for call in [*starts, *batch.ends]})
        owner = await transcript.owner(batch) if starts or recorded else None
        if owner is None:
            await self._store.pass_over(key, batch.position)
            return
        missing = [call for call in starts if call.tool_use_id not in recorded]
        lost = _lost_events(starts, batch.ends, recorded)
        payloads = await asyncio.to_thread(_payloads, path, transcript, batch.agent_type, lost) if lost else []
        for payload, at in payloads:
            await self._record_beside(payload, at, owner)
        await self._store.record(
            key, batch.position, transcript.rows, agent_id=owner.id, agent_name=batch.agent_type,
            starts=missing, ends=batch.ends)
        if missing or payloads:
            logger.info("Filled in %d tool calls of session %s from its transcript, and what %d lost events "
                        "leave beside theirs", len(missing), transcript.rows.session_id[:8], len(payloads))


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
    path: str, transcript: Transcript, agent_type: str, events: Iterable[TranscriptCallEvent],
) -> list[tuple[dict[str, Any], datetime]]:
    """The payloads of those events that leave more than their call's row, and when each happened."""
    with open(path, "rb") as file:
        posted = [(transcript.payload(file, call, agent_type), parse_utc(call.at)) for call in events]
    return [(payload, at) for payload, at in posted if payload is not None]


async def _read(path: str, transcript: Transcript, position: TranscriptPosition, since: datetime) -> TranscriptBatch:
    """One read of a transcript: in a thread, or in a process of its own when there is much to read."""
    reader = transcript.reader
    size = (await asyncio.to_thread(os.stat, path)).st_size
    if (size - position.offset if size >= position.offset else size) <= THREAD_BYTES:
        return await asyncio.to_thread(reader.read, path, transcript.id, position, since=since, limit=CALLS_PER_READ)
    async with one_shot_child.started(reader.__name__, what="transcript tool call reader") as child:
        reply = await child.reply(
            {"path": path, "id": transcript.id, "position": asdict(position),
             "since": since.isoformat(), "limit": CALLS_PER_READ}, {"position"}, timeout=_CHILD_TIMEOUT_S)
    return await asyncio.to_thread(TranscriptBatch.from_json, reply)


def _sizes(host: TranscriptHost, paths: Iterable[Path], since: datetime | None = None) -> dict[str, int]:
    """Size by path of those that are transcripts and there, written to since ``since`` if given."""
    sizes = {}
    for path in paths:
        try:
            found = path.stat()
        except OSError:
            continue  # gone since it was listed, or never written
        if host.key(str(path)) is not None and (since is None or found.st_mtime >= since.timestamp()):
            sizes[str(path)] = found.st_size
    return sizes
