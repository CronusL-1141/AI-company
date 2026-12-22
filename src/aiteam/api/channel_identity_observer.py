"""Hook observation for channel identities: base names at a session's first event, declarations.

The hook translator calls :meth:`ChannelIdentityObserver.observe` once per event
it has attributed, saying whether it is a main session's (a Claude Code event
without ``agent_id``, SessionStart included and SessionEnd not; a Codex event of
the root thread), and :meth:`ChannelIdentityObserver.observe_completion_replay` for
a Codex completion redelivered from the hook's outbox. Four things happen here and
nothing else:

* the session's first event in a registered project gives it a row and a base
  name (aiteam.api.channel_identity). Sessions that have a row are remembered in
  memory, so later events cost a set look-up and no query. A Codex ``exec`` thread
  (a one-off run that cannot be sent anything) gets no row;
* a channel_identity call's start keeps its arguments in the declaration table;
* its completion settles it, with the completion's arguments or, for a Codex
  completion redelivered with identifiers only, those kept at its start. A call is
  settled once, however often its completion arrives. Once one that set a name or
  a task took effect, the mention notices it left out of their session's reach are
  closed (aiteam.services.notices.ledger.release_mentions); when that fails the
  declaration stands, and the same call again closes them;
* a sub-agent (any event that is not a main session's) that cleared a session's
  name, a declared task or a shared name with channel_read_ack leaves a warning
  ``channel.proxy_ack_observed`` in the API log, naming what the call's receipt
  says it cleared (a call that left the project out cleared the tool's own).
  Nothing is stopped, and nothing goes to the event table: an older version
  reading it back fails on an event type it does not know (wake design §4.2,
  §10, §15).

No lock: every write is guarded by its own SQL condition (aiteam.storage.channel_identities),
so a slow declaration holds up nobody else's first event. Observation does not fail
the hook: errors are logged and dropped, but for a declaration of a Claude Code session
the database would not take, which is made up for from the transcript like every record
beside a tool call (aiteam.services.tool_call_records.beside). Nothing here writes a
read watermark (machine check I26, item 7).
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime

from aiteam.api import channel_identity
from aiteam.services.notices import ledger
from aiteam.services.tool_call_records import CHANNEL_IDENTITY_TOOL as TOOL
from aiteam.services.tool_call_records import beside
from aiteam.storage.channel_identities import ChannelIdentityStore
from aiteam.storage.repository import StorageRepository
from aiteam.types import SHARED_NAMES, TASK_MENTION_PREFIX, ChannelDeclarationState, ChannelSessionIdentity, HarnessId

logger = logging.getLogger(__name__)

ACK_TOOL = "channel_read_ack"
# How each host names this server's tools: Claude Code keeps the server name, Codex
# turns its dashes into underscores.
_TOOL_PREFIXES = ("mcp__ai-team-os__", "mcp__ai_team_os__")
# A session seen outside every registered project is looked at again after this long
# (its project may be registered in the meantime); its channel_identity calls always are.
_MISS_RETRY_S = 60.0
_MAX_SESSION_ID_CHARS = 256
_EXEC_SOURCE = "exec"


def bare_tool_name(name: object) -> str:
    """The tool name without this server's prefix, for either host."""
    if not isinstance(name, str):
        return ""
    for prefix in _TOOL_PREFIXES:
        if name.startswith(prefix):
            return name[len(prefix):]
    return name


def call_arguments(payload: dict) -> dict | None:
    """A tool call's arguments as the hook passed them, or None (missing, or cut short)."""
    tool_input = payload.get("tool_input")
    return tool_input if isinstance(tool_input, dict) and not tool_input.get("_truncated") else None


def call_receipt(payload: dict) -> dict | None:
    """What a completed OS tool call says it did, from the API's successful answer: its
    ``data`` object (the stored message, the moved read cursor), or None.

    None when the call failed (``call_refused``), or when the hook passed no result
    (one cut for size included).
    """
    answer = _answer(payload)
    data = answer.get("data") if answer is not None and answer.get("success") is True else None
    return data if isinstance(data, dict) else None


def _answer(payload: dict) -> dict | None:
    """The API's answer a completed OS tool call reports (the shape of aiteam.mcp._base._api_call), or None.

    Claude Code reports an MCP result as its content blocks, Codex as
    ``{"content": [...], "isError": ...}``; the first block whose text is a JSON
    object is the answer.
    """
    for text in _result_texts(payload):
        try:
            answer = json.loads(text)
        except ValueError:
            continue
        if isinstance(answer, dict):
            return answer
    return None


def call_refused(payload: dict) -> bool:
    """Whether a completed OS tool call's result says it failed: the MCP layer refused it
    (``isError``, or a text that is no API answer, as a refused argument gives) or the
    API answered ``success: false``. No result at all is no refusal: nothing is known.
    """
    response = payload.get("tool_response")
    if isinstance(response, dict) and response.get("isError") is True:
        return True
    if not _result_texts(payload):
        return False
    answer = _answer(payload)
    return answer is None or answer.get("success") is False


def _result_texts(payload: dict) -> list[str]:
    response = payload.get("tool_response")
    blocks = response.get("content") if isinstance(response, dict) else response
    if not isinstance(blocks, list):
        return []
    return [block["text"] for block in blocks if isinstance(block, dict) and isinstance(block.get("text"), str)]


def call_id(payload: dict) -> str | None:
    """The id pairing a tool call's start with its completion, or None."""
    for key in ("tool_use_id", "tool_call_id"):
        value = payload.get(key)
        if isinstance(value, str) and 0 < len(value) <= 200:
            return value
    return None


def _session_id(payload: dict) -> str | None:
    session_id = payload.get("session_id")
    return session_id if isinstance(session_id, str) and 0 < len(session_id) <= _MAX_SESSION_ID_CHARS else None


def _one_off_codex_run(payload: dict) -> bool:
    observation = payload.get("codex_observation")
    return isinstance(observation, dict) and observation.get("source_kind") == _EXEC_SOURCE


class ChannelIdentityObserver:
    """Per-process observation state: the sessions known to have a row, and recent misses."""

    def __init__(self, repo: StorageRepository,
                 resolve_project: Callable[[str], Awaitable[str | None]]) -> None:
        self._repo = repo
        self._resolve_project = resolve_project
        self._known: set[str] = set()
        self._misses: dict[str, float] = {}

    def knows(self, session_id: object) -> bool:
        """Whether this process has seen the session's identity row (no lookup left to do)."""
        return session_id in self._known

    async def observe(self, payload: dict, *, main: bool, at: datetime) -> None:
        """Record what one hook event of a session says about its channel identity."""
        session_id = _session_id(payload)
        if session_id is None or _one_off_codex_run(payload):
            return
        if not main:
            await self._note_proxy_ack(payload, session_id)
            return
        if (payload.get("hook_event_name") in ("PreToolUse", "PostToolUse")
                and bare_tool_name(payload.get("tool_name")) == TOOL):
            with beside("channel identity declaration", payload):
                await self._declare(payload, session_id, at)
        elif session_id not in self._known:
            try:
                await self._identity(payload, session_id, retry_miss=False)
            except Exception:  # noqa: BLE001 - a session's first sighting must never fail the hook
                logger.warning("channel identity observation failed", exc_info=True)

    async def _declare(self, payload: dict, session_id: str, at: datetime) -> None:
        """Keep what a channel_identity call asks for at its start, and settle it at its completion."""
        identity = await self._identity(payload, session_id, retry_miss=True)
        if identity is None:
            return
        arguments = call_arguments(payload)
        if payload["hook_event_name"] == "PreToolUse":
            await self._stash(identity, payload, arguments, at)
        else:
            await self._settle(identity, call_id(payload), arguments, at)

    async def observe_completion_replay(self, payload: dict, *, at: datetime) -> None:
        """A Codex completion redelivered with identifiers only: settle it from its start's arguments.

        A child thread's call (``agent_id`` other than the session) has no row and
        nothing kept, so only the root thread's calls can be found.
        """
        session_id = _session_id(payload)
        agent_id = payload.get("agent_id")
        if (session_id is None or bare_tool_name(payload.get("tool_name")) != TOOL
                or (isinstance(agent_id, str) and agent_id and agent_id != session_id)):
            return
        try:
            identity = await ChannelIdentityStore(self._repo.db_url).get(session_id)
            if identity is not None:
                await self._settle(identity, call_id(payload), None, at)
        except Exception:  # noqa: BLE001 - observation must never fail the hook
            logger.warning("channel identity replay observation failed", exc_info=True)

    async def _note_proxy_ack(self, payload: dict, session_id: str) -> None:
        """A sub-agent cleared a name some session reads: leave a trace in the log, stop nothing."""
        if payload.get("hook_event_name") != "PostToolUse" or bare_tool_name(payload.get("tool_name")) != ACK_TOOL:
            return
        receipt = call_receipt(payload) or {}
        reader, project_id = receipt.get("reader"), receipt.get("project_id")
        # Only what the read-cursor route accepts reaches the log line: the name is one a session
        # holds (or a shared name), the project id a well-formed token.
        if not (isinstance(reader, str) and reader and isinstance(project_id, str)
                and channel_identity.NAME_PATTERN.fullmatch(project_id)):
            return
        try:
            store = ChannelIdentityStore(self._repo.db_url)
            if reader in SHARED_NAMES:
                kind = "shared"
                held = [""]
            elif reader.startswith(TASK_MENTION_PREFIX):
                kind = "task"
                held = [row.session_id for row in await store.by_task_prefix(
                    project_id, reader.removeprefix(TASK_MENTION_PREFIX))]
            else:
                kind = "name"
                holder = await store.name_holder(project_id, reader)
                held = [holder[0]] if holder is not None else []
        except Exception:  # noqa: BLE001 - observation must never fail the hook
            logger.warning("proxy ack observation failed", exc_info=True)
            return
        if held:
            agent = payload.get("agent_id")
            logger.warning(
                "channel.proxy_ack_observed reader=%s kind=%s holder=%s project=%s session=%s agent=%s",
                reader, kind, ",".join(held), project_id, session_id,
                agent if isinstance(agent, str) else "",
            )

    async def _identity(self, payload: dict, session_id: str, *, retry_miss: bool) -> ChannelSessionIdentity | None:
        store = ChannelIdentityStore(self._repo.db_url)
        if session_id in self._known:
            return await store.get(session_id)
        missed = self._misses.get(session_id)
        if not retry_miss and missed is not None and time.monotonic() - missed < _MISS_RETRY_S:
            return None
        identity = await store.get(session_id)
        if identity is None:
            identity = await self._create(store, payload, session_id)
        if identity is None:
            self._misses[session_id] = time.monotonic()
            return None
        self._known.add(session_id)
        self._misses.pop(session_id, None)
        return identity

    async def _create(self, store: ChannelIdentityStore, payload: dict, session_id: str):
        cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else ""
        project_id = await self._resolve_project(cwd)
        project = await self._repo.get_project(project_id) if project_id else None
        if project is None:
            return None
        harness = HarnessId.CODEX if payload.get("harness") == HarnessId.CODEX else HarnessId.CLAUDE_CODE
        return await channel_identity.ensure_identity(
            store, session_id=session_id, harness=harness, project_id=project.id,
            project_root=project.root_path or "", cwd=cwd,
        )

    async def _stash(self, identity: ChannelSessionIdentity, payload: dict, arguments: dict | None,
                     at: datetime) -> None:
        key = call_id(payload)
        if key is None or arguments is None:
            return
        call = channel_identity.declaration(identity, arguments, call_id=key, started_at=at)
        await ChannelIdentityStore(self._repo.db_url).stash(call)

    async def _settle(self, identity: ChannelSessionIdentity, call_id: str | None, arguments: dict | None,
                      at: datetime) -> None:
        if arguments is not None:
            call = channel_identity.declaration(identity, arguments, call_id=call_id)
        elif call_id is not None:
            call = await ChannelIdentityStore(self._repo.db_url).declaration(identity.session_id, call_id)
            if call is None:
                return  # nothing kept from its start
        else:
            return
        if call.state == ChannelDeclarationState.PENDING:
            touched = await channel_identity.settle(self._repo, identity, call, at=at)
        else:
            touched = await channel_identity.names_touched(ChannelIdentityStore(self._repo.db_url), call)
        if touched is None:
            return
        try:
            await ledger.release_mentions(self._repo, touched.project_id, sessions=touched.session_ids)
        except Exception:  # noqa: BLE001 - the declaration stands; the same call again releases them
            logger.warning("mention notices left open by a declaration of session %s were not closed",
                           identity.session_id[:8], exc_info=True)
