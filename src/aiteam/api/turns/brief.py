"""The brief a prompt still owes its session, because no start delivered it.

The text is the start hook's (aiteam.hooks.brief_text); here the project, the direction
memories and the task-wall counts are read from the database instead of asked over HTTP.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, NamedTuple

from aiteam.api.turns.facts import Session
from aiteam.hooks import brief_text, hook_core, user_notice
from aiteam.loop.task_wall_engine import digest_payload, load_task_wall_digest
from aiteam.memory.scoping import dir_bucket_scope_id
from aiteam.services.notices.detectors import registration
from aiteam.storage.repository import StorageRepository

logger = logging.getLogger(__name__)


class Material(NamedTuple):
    place: brief_text.Place
    memory_lines: list[str]
    digest: dict[str, Any] | None  # the task-wall counts; None when not needed or not readable


async def direction_memories(repo: StorageRepository, project_id: str, folder: str) -> list[dict]:
    """The entries a session in ``folder`` works under: its project's, or that folder's own, and the global ones."""
    scope = project_id or await asyncio.to_thread(dir_bucket_scope_id, folder)
    found = await repo.list_direction_memories(project_id=scope or None)
    return [memory.model_dump(mode="json") for memory in found]


async def gather(repo: StorageRepository, session: Session, record: user_notice.Record) -> Material:
    project_id, real = await registration.resolve_project_id(repo, session.cwd)
    project_id = session.project or project_id
    items = await direction_memories(repo, project_id, session.cwd)
    lines = hook_core.render_direction_memories(items, header=session.brief.memory_header)
    if not session.brief.head:
        return Material(brief_text.Place(session.cwd, project_id, "", False), lines, None)
    project = await repo.get_project(project_id) if project_id else None
    place = brief_text.Place(session.cwd, project_id, project.name if project else "",
                             await asyncio.to_thread(registration.is_dismissed_sync, real))
    counted = project_id and user_notice.head_owed(user_notice.PROMPT, record, project_id)
    return Material(place, lines, await _counts(repo, project_id) if counted else None)


async def _counts(repo: StorageRepository, project_id: str) -> dict[str, Any] | None:
    try:
        return digest_payload((await load_task_wall_digest(repo, project_id))[0])
    except Exception:  # noqa: BLE001 - the brief then says where to look instead
        logger.exception("task-wall counts for a brief failed")
        return None


def render(session: Session, material: Material | None, send: str) -> str:
    """The text of what ``user_notice.decide`` sends of the brief; "" for nothing."""
    if material is None or not send:
        return ""
    if send == user_notice.WHOLE and not session.brief.head:
        return "\n".join(material.memory_lines)
    if send == user_notice.WHOLE:
        return brief_text.whole(hook_core._sanitize_inline, material.place, material.memory_lines, material.digest,
                                session.cli_hint)
    return "\n".join(hook_core.render_memory_resend(
        material.memory_lines, header=session.brief.memory_header, changed=send == user_notice.CHANGED))
