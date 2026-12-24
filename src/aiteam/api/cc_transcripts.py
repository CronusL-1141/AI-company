"""Claude Code's transcripts, for filling in the tool calls no event brought (aiteam.api.tool_call_reconcile).

They are the files below the config folders' ``projects`` (services.transcript_path): one of
each session, and one of each sub-agent in a folder beside its session's.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection
from functools import partial
from pathlib import Path
from typing import Any, BinaryIO

from aiteam.ids import cc_tool_activity_id
from aiteam.services import claude_backfill_sources, transcript_tool_calls
from aiteam.services.tool_call_records import leaves_records
from aiteam.services.transcript_path import TranscriptRef, parse_transcript_path
from aiteam.storage.cc_session_config_dirs import CcSessionConfigDirStore
from aiteam.storage.transcript_tool_calls import CallRows
from aiteam.types import Agent, TranscriptBatch, TranscriptCallEvent

# The agent a transcript's calls belong to (Transcript.owner).
OwnerOf = Callable[[str, TranscriptRef, TranscriptBatch], Awaitable[Agent | None]]


class ClaudeCodeTranscripts:
    """The transcripts of this machine's Claude Code config folders."""

    cutoff = 1

    def __init__(self, db_url: str, owner_of: OwnerOf) -> None:
        self._config_dirs = CcSessionConfigDirStore(db_url)
        self._owner_of = owner_of

    def key(self, path: str) -> str | None:
        return path if parse_transcript_path(path) is not None else None

    async def with_subagents(self, path: str) -> list[Path]:
        def list_them() -> list[Path]:
            return [Path(path), *Path(path).with_suffix("").glob("subagents/**/agent-*.jsonl")]

        return await asyncio.to_thread(list_them)

    async def every(self, known: Collection[str]) -> list[Path]:
        reported = await self._config_dirs.folders()

        def list_them() -> list[Path]:
            roots = claude_backfill_sources.project_roots(reported, known)
            return [path for pattern in ("*/*.jsonl", "*/*/subagents/**/agent-*.jsonl")
                    for root in roots for path in root.glob(pattern)]

        return await asyncio.to_thread(list_them)

    async def open(self, path: str) -> ClaudeCodeTranscript:
        return ClaudeCodeTranscript(path, parse_transcript_path(path), self._owner_of)


class ClaudeCodeTranscript:
    """The transcript of one session or sub-agent."""

    reader = transcript_tool_calls

    def __init__(self, path: str, ref: TranscriptRef, owner_of: OwnerOf) -> None:
        self._path = path
        self._ref = ref
        self._owner_of = owner_of
        self.id = ref.session_id
        self.rows = CallRows(ref.session_id, partial(cc_tool_activity_id, ref.session_id))

    async def owner(self, batch: TranscriptBatch) -> Agent | None:
        return await self._owner_of(self._path, self._ref, batch)

    def payload(self, file: BinaryIO, call: TranscriptCallEvent, agent_type: str) -> dict[str, Any] | None:
        payload = transcript_tool_calls.hook_payload(file, self._ref.session_id, call, leaves_records)
        if payload is None or not self._ref.cc_agent_id:
            return payload
        return {**payload, "agent_id": self._ref.cc_agent_id, "agent_type": agent_type}
