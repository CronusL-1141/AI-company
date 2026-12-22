"""Handling one validated hook event, the same way for both entries (aiteam.api.routes.hooks)."""

from __future__ import annotations

import logging
from pathlib import Path

from aiteam.api import cc_config_scope, hook_receipts
from aiteam.api.deps import asset_backup_if_started
from aiteam.api.hook_copies import HookEntry
from aiteam.api.hook_translator import HookTranslator
from aiteam.storage.connection import begin_write, unit_of_work

logger = logging.getLogger(__name__)

# The answer for the second copy of an event the other entry handled (aiteam.api.hook_copies).
COPY = {"status": "duplicate", "reason": "other_entry", "duplicate": True}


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
