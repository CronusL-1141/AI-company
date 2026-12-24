"""Handling one hook event the same way at every entry: aiteam.api.routes.hooks, aiteam.api.codex_turns."""

from __future__ import annotations

import json
import logging
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from pathlib import Path

from pydantic import ConfigDict, Field, model_validator

from aiteam.api import cc_config_scope, hook_receipts
from aiteam.api.deps import asset_backup_if_started
from aiteam.api.hook_copies import HookEntry
from aiteam.api.hook_translator import HookTranslator
from aiteam.api.middleware import note_hook_ingest
from aiteam.hooks import hook_core
from aiteam.storage.connection import begin_write, unit_of_work
from aiteam.text_safety import clean_text
from aiteam.types import SurrogateTolerantBody

logger = logging.getLogger(__name__)

# The answer for the second copy of an event the other entry handled (aiteam.api.hook_copies).
COPY = {"status": "duplicate", "reason": "other_entry", "duplicate": True}


class HookEventPayload(SurrogateTolerantBody):
    """A hook event as the translator takes it (``event``)."""

    hook_event_name: str = Field(default="", max_length=50)
    session_id: str = Field(default="", max_length=200)
    agent_id: str = Field(default="", max_length=200)
    agent_type: str = Field(default="", max_length=200)
    tool_name: str = Field(default="", max_length=100)
    tool_input: dict = Field(default_factory=dict)
    tool_output: dict = Field(default_factory=dict)
    cwd: str = Field(default="", max_length=4096)
    cc_team_name: str = Field(default="", max_length=200)

    model_config = ConfigDict(extra="allow")

    @model_validator(mode="after")
    def _clean_names(self) -> HookEventPayload:
        """The names the host hands over, cleaned once, here, with the single-line rule.

        An agent name or team name is stored and then looked up by name again (the
        next SubagentStart, SubagentStop, whoami, meeting and memo attribution). The
        API's own write routes clean names on the way in, so the hook entry must too,
        and before anything else reads the payload: a lookup that compared a raw
        name with a cleaned one would miss and create a duplicate row.
        """
        self.agent_type = clean_text(self.agent_type)
        self.cc_team_name = clean_text(self.cc_team_name)
        extra = self.model_extra if self.model_extra is not None else {}
        for key in ("teammate_name", "team_name"):  # TeammateIdle names the agent and team
            if isinstance(extra.get(key), str):
                extra[key] = clean_text(extra[key])
        observation = extra.get("codex_observation")
        if isinstance(observation, dict):
            cleaned = dict(observation)
            for key in ("agent_name", "agent_role"):
                if isinstance(cleaned.get(key), str):
                    cleaned[key] = clean_text(cleaned[key])
            extra["codex_observation"] = cleaned
        return self

    def event(self) -> dict:
        """The event as the translator takes it.

        A tool_input the host left out stays out: "no arguments seen" is not "called
        with none" (a channel_identity completion then settles from its start's).
        """
        return self.model_dump(exclude=None if "tool_input" in self.model_fields_set else {"tool_input"})


def fitted(event: dict, essential: Collection[str]) -> dict | None:
    """The event at a size OS handles: whole, else its ``essential`` fields; None when its skeleton is too large."""
    size = len(json.dumps(event).encode("utf-8"))
    if size <= hook_core.MAX_PAYLOAD_BYTES:
        return event
    name = event.get("hook_event_name", "")
    logger.info("hook payload cut to its essential fields (%d bytes): %s", size, name)
    kept = {key: value for key, value in event.items() if key in essential}
    body = hook_core.fit_body({**kept, "_stripped": True, "_original_size": size}, name)
    return None if body is None else json.loads(body)


@contextmanager
def counted(step: str, host: str = "Claude Code") -> Iterator[None]:
    """One step of handling an event ``host`` handed over itself: a failure is logged and counted, no more."""
    try:
        yield
    except Exception:  # noqa: BLE001 - the tool call must not wait for or report OS trouble
        total = note_hook_ingest("failed")
        logger.exception("%s hook: %s failed (total %d)", host, step, total)


async def folder_of(data: dict) -> Path | None:
    """The Claude Code config folder the event's session runs from.

    Its files (transcripts, session registry) are there: where the event's transcript
    is, else what the session reported (aiteam.api.cc_config_scope). Callers bind it
    only; the translator keeps it for the session when a live event has passed the
    dedupe (a redelivered one may be from before the session moved).
    """
    return await cc_config_scope.folder_for(
        data.get("session_id"), cc_config_scope.folder_of_transcript(data.get("transcript_path")),
    )


async def take(data: dict, entry: HookEntry, translator: HookTranslator, folder: Path | None) -> dict:
    """Handle the event unless the other entry already did; the translator's answer, or ``COPY``.

    Runs with ``folder`` bound. The script's entry also keeps a receipt, which answers
    its redeliveries; Claude Code never sends an http hook twice, so that entry keeps none.
    """
    if translator.copies.is_copy(data, entry):
        return COPY
    try:
        result = await _handle(data, entry, translator)
    except Exception:
        translator.copies.forget(data)
        raise
    _note_for_backup(data, folder)
    return result


async def _handle(data: dict, entry: HookEntry, translator: HookTranslator) -> dict:
    whole = translator.handles_whole(data)
    if entry is HookEntry.SCRIPT:
        return await hook_receipts.handle_once(translator.repo, data, translator.handle_event, whole=whole)
    if not whole:
        return await translator.handle_event(data)
    async with unit_of_work(begin_write, translator.repo.db_url):
        return await translator.handle_event(data)


def _note_for_backup(data: dict, folder: Path | None) -> None:
    """Tell the workflow backup (aiteam.assets) about a hook: lookups only, its work runs later.

    A failure there never fails the hook: the backup catches up at the folder's next
    comparison.
    """
    backup = asset_backup_if_started()
    if backup is None:
        return
    try:
        backup.note_hook_event(data, folder)
    except Exception:  # noqa: BLE001 - the hook's answer must not depend on the backup
        logger.warning("workflow backup could not note a hook event", exc_info=True)
