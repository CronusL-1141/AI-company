"""Claude Code's side of a turn: what its payload and files say, as the facts ``aiteam.api.turns`` asks for.

Everything here is Claude Code's alone: its payload fields, transcripts, team files and
session registry, and the facts its session-start hook left (aiteam.hooks.session_facts).
What OS answers is decided in ``turns``.
"""

from __future__ import annotations

import asyncio
import functools
from collections.abc import Awaitable, Callable
from pathlib import Path

from aiteam import paths
from aiteam.api import cc_config_scope, session_registry
from aiteam.api.language import session_language
from aiteam.api.turns import denial, prompt, subagent
from aiteam.api.turns.facts import Answer, Prompt, Session, SubagentStart
from aiteam.hooks import (
    agent_watermark,
    chain_orphan,
    context_tracker,
    hook_core,
    inject_subagent_context,
    pre_compact_save,
    session_facts,
    user_notice,
)
from aiteam.storage.repository import StorageRepository

# The channel reader a Claude Code session is until the ledger knows its channel name.
LEADER_READER = "leader-cc"
# Only answered; there is nothing of them to record.
UNRECORDED = frozenset({"UserPromptSubmit", "PreCompact", "PermissionDenied"})


def _text(payload: dict, key: str) -> str:
    value = payload.get(key)
    return value if isinstance(value, str) else ""


def _session(payload: dict) -> tuple[Session, session_facts.SessionFacts]:
    """Blocking, as every fact here; the session's config folder is bound."""
    session_id, folder = _text(payload, "session_id"), paths.cc_config_dir()
    known = session_facts.load(paths.os_data_dir(), folder, session_id)
    entrypoint = known.entrypoint
    if not entrypoint and (registered := session_registry.find_session(session_id)):
        entrypoint = registered.entrypoint
    return Session(
        host="cc", id=session_id, cwd=_text(payload, "cwd"), transcript=_text(payload, "transcript_path"),
        config_dir=str(folder), project_dir=known.project_dir, reader=LEADER_READER, entrypoint=entrypoint,
        tui_env=known.tui_env, language=known.language, cli_hint=known.cli_hint), known


def _prompt(payload: dict) -> tuple[Session, Prompt]:
    session, known = _session(payload)
    usage = context_tracker.read_last_usage(Path(session.transcript)) if session.transcript else None
    hint = context_tracker.hint(usage[0], known.context_size or context_tracker.DEFAULT_CONTEXT_SIZE) if usage else ""
    deliveries = agent_watermark.on_user_prompt(payload, session_language)
    # A plugin still being installed is not one that was removed.
    orphaned = (not user_notice.install_in_progress(user_notice.read_install_state())
                and chain_orphan.orphaned(hook_core, paths.cc_config_dir(), paths.os_data_dir()))
    return session, Prompt(hint, deliveries, orphaned)


def _subagent_start(payload: dict) -> tuple[Session, SubagentStart]:
    session, _known = _session(payload)
    task_id, _prompt_text = inject_subagent_context.task_context(payload)
    teams = inject_subagent_context.session_teams(str(paths.cc_config_dir() / "teams"), session.id)
    return session, SubagentStart(_text(payload, "agent_id"), _text(payload, "agent_type"), task_id, tuple(teams))


async def _on_prompt(payload: dict, _raw: bytes, repo: StorageRepository) -> Answer:
    return await prompt.answer(repo, *await asyncio.to_thread(_prompt, payload))


async def _on_subagent_start(payload: dict, _raw: bytes, repo: StorageRepository) -> Answer:
    context = await subagent.context(repo, *await asyncio.to_thread(_subagent_start, payload))
    return Answer(agent_watermark.Said(model=(context,)))


async def _on_denial(payload: dict, _raw: bytes, _repo: StorageRepository) -> Answer:
    tool_input = payload.get("tool_input")
    return Answer(retry=await asyncio.to_thread(
        denial.try_again, _text(payload, "tool_use_id"), _text(payload, "tool_name"),
        tool_input if isinstance(tool_input, dict) else {}, _text(payload, "reason")))


async def _on_compaction(payload: dict, raw: bytes, _repo: StorageRepository) -> Answer:
    """The compaction takes the brief out of the context: the session record moves on (user_notice.compaction).

    A sub-agent's leaves the session's context, and its record, as they are.
    """
    event = payload["hook_event_name"]
    if (session_id := _text(payload, "session_id")) and not agent_watermark.in_sub_agent(payload):
        await asyncio.to_thread(user_notice.compaction, "cc", session_id, event)
    if event == user_notice.PRE_COMPACT:
        await asyncio.to_thread(lambda: pre_compact_save.trace(paths.os_data_dir(), payload, len(raw.decode())))
    return Answer()


_ANSWERS: dict[str, Callable[[dict, bytes, StorageRepository], Awaitable[Answer]]] = {
    "UserPromptSubmit": _on_prompt,
    "SubagentStart": _on_subagent_start,
    "PermissionDenied": _on_denial,
    "PreCompact": _on_compaction,
    "PostCompact": _on_compaction,
}


async def answer(payload: dict, raw: bytes, folder: Path | None, repo: StorageRepository) -> Answer:
    """What OS says at this event (``raw``: the payload as sent); nothing at any other.

    Runs with ``folder``, the session's config folder, bound; so does the answer's ``sent``.
    """
    reply = _ANSWERS.get(payload["hook_event_name"])
    if reply is None:
        return Answer()
    answered = await reply(payload, raw, repo)
    return answered._replace(sent=functools.partial(_sent_for, folder, answered.sent)) if answered.sent else answered


async def _sent_for(folder: Path | None, sent: Callable[[bool], Awaitable[None]], reached: bool) -> None:
    with cc_config_scope.bound(folder):
        await sent(reached)
