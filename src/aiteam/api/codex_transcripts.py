"""Codex' session files, for filling in the tool calls no event brought (aiteam.api.tool_call_reconcile).

A thread has a file of its own below the Codex home, moved to another folder when the thread
is archived. Its position is therefore kept under the file's name, which holds the thread and
stays: a file that moved, or is reached through another account's home, is not read again.

Whose calls they are is decided as for hook events (HookTranslator._observe_codex_actor): a
sub-agent's are its own, those of any other thread (a review, for one) its session's Leader's.
Only sessions with a Leader in a registered project are taken in. The others keep no position:
their first line says all that is needed, and one registered later is still read from the start.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Collection, Iterable
from pathlib import Path
from typing import Any, BinaryIO

from sqlalchemy.exc import IntegrityError

from aiteam import paths
from aiteam.clock import parse_utc
from aiteam.ids import codex_tool_activity_id
from aiteam.services import codex_rollout_calls
from aiteam.services.codex_rollout_calls import RolloutHead
from aiteam.services.codex_usage_sources import journal_directories
from aiteam.services.tool_call_records import leaves_records
from aiteam.services.usage_coverage import LEADER_ROLE
from aiteam.storage.repository import StorageRepository
from aiteam.storage.transcript_tool_calls import CallRows
from aiteam.types import Agent, HarnessId, TranscriptBatch, TranscriptCallEvent

logger = logging.getLogger(__name__)


class CodexTranscripts:
    """The session files of this machine's Codex homes."""

    cutoff = 2

    def __init__(self, repo: StorageRepository) -> None:
        self._repo = repo

    def key(self, path: str) -> str | None:
        return Path(path).name if codex_rollout_calls.thread_of(path) is not None else None

    async def with_subagents(self, path: str) -> list[Path]:
        if not await asyncio.to_thread(Path(path).exists):
            return []
        session = codex_rollout_calls.thread_of(path)
        agents = await self._repo.find_agents_by_session(session)
        return [Path(path), *(Path(agent.transcript_path) for agent in agents
                              if agent.transcript_path and agent.role != LEADER_ROLE)]

    async def every(self, known: Collection[str]) -> list[Path]:
        homes = {paths.codex_home(), *map(Path, await self._repo.list_codex_homes())}

        def list_them() -> list[Path]:
            folders = set().union(*(_look(journal_directories, home) for home in homes))  # accounts may share one
            found = set().union(*(_look(_session_files, folder) for folder in folders))
            return sorted(found, key=lambda path: path.name)  # named after when its thread started

        return await asyncio.to_thread(list_them)

    async def open(self, path: str) -> CodexTranscript | None:
        thread_id = codex_rollout_calls.thread_of(path)
        head = await asyncio.to_thread(codex_rollout_calls.read_head, path, thread_id)
        if head is None:
            return None
        leaders = await self._repo.find_session_leaders(head.session_id)
        if len(leaders) != 1 or not _is_codex(leaders[0]) or leaders[0].project_id is None:
            return None
        leader = caller = leaders[0]
        if head.agent_name:
            caller = await self._repo.find_agent_by_cc_id(thread_id)
            if caller is not None and not _is_subagent_of(caller, head):
                return None
        return CodexTranscript(self._repo, path, thread_id, head, leader, caller)


class CodexTranscript:
    """The session file of one thread, and the agent whose calls it holds."""

    reader = codex_rollout_calls

    def __init__(self, repo: StorageRepository, path: str, thread_id: str, head: RolloutHead,
                 leader: Agent, caller: Agent | None) -> None:
        self._repo = repo
        self._path = path
        self._head = head
        self._leader = leader
        self._caller = caller  # None: a sub-agent whose own events were all lost, not registered yet
        self.id = thread_id

    @property
    def rows(self) -> CallRows:
        """A Codex row's id is also of the agent that called: without one there are no rows yet."""
        session_id, caller_id = self._head.session_id, self._caller.id if self._caller else ""
        return CallRows(session_id, lambda call_id: codex_tool_activity_id(caller_id, session_id, call_id),
                        end_is_dated=True)

    async def owner(self, batch: TranscriptBatch) -> Agent:
        if self._caller is None:
            self._caller = await self._register(batch)
        return self._caller

    def payload(self, file: BinaryIO, call: TranscriptCallEvent, agent_type: str) -> dict[str, Any] | None:
        head = self._head
        payload = codex_rollout_calls.hook_payload(file, head.session_id, call, leaves_records)
        if payload is None:
            return None
        whose = {"agent_id": self.id, "agent_type": agent_type} if head.agent_name else {}
        return {**payload, "cwd": head.cwd, "codex_observation": {"source_kind": head.source}, **whose}

    async def _register(self, batch: TranscriptBatch) -> Agent:
        """The sub-agent as its hook events would have registered it, but not as if it worked now."""
        role = self._head.agent_role
        try:
            agent = await self._repo.create_agent(
                team_id=self._leader.team_id, name=self._head.agent_name,
                role=role if role and role != LEADER_ROLE else "member", source="hook",
                session_id=self._head.session_id, cc_tool_use_id=self.id, harness=HarnessId.CODEX)
        except IntegrityError:  # an event of its own came meanwhile
            return await self._repo.find_agent_by_cc_id(self.id)
        return await self._repo.update_agent(
            agent.id, project_id=self._leader.project_id, transcript_path=self._path,
            harness_version=self._head.cli_version, last_active_at=parse_utc(batch.starts[-1].at))


def _look(find: Callable[[Path], Iterable[Path]], place: Path) -> set[Path]:
    """What is found there; nothing where it cannot be read, which costs the other places nothing."""
    try:
        return set(find(place))
    except OSError:
        logger.warning("could not look for Codex session files in %s", place, exc_info=True)
        return set()


def _session_files(folder: Path) -> Iterable[Path]:
    return folder.rglob("rollout-*.jsonl")


def _is_codex(agent: Agent) -> bool:
    return agent.harness in (None, HarnessId.CODEX)


def _is_subagent_of(agent: Agent, head: RolloutHead) -> bool:
    return _is_codex(agent) and agent.session_id == head.session_id and agent.role != LEADER_ROLE
