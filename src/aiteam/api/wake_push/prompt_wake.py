"""A Codex prompt that is a wake message: whether it was dealt with already, and what it brings the model."""

from __future__ import annotations

import json
from typing import NamedTuple

from aiteam.api.wake_push.observer import skip_acknowledged_input
from aiteam.services.notices.detectors import registration
from aiteam.storage.repository import StorageRepository
from aiteam.storage.wake_push import CodexHint
from aiteam.types import PendingResponse


class PromptWake(NamedTuple):
    id: str = ""
    project_id: str = ""      # the project the message is for
    dealt_with: bool = False  # the session read what it points at before its turn came: nothing is left to do


NONE = PromptWake()


async def read(repo: StorageRepository, *, session_id: str, cwd: str, project_id: str, wake_id: str,
               proof: str) -> PromptWake:
    """The wake message a session's prompt carries; NONE when it is for another project than the session's.

    ``project_id``: the one the session names itself, if it does. ``proof`` ties the message to
    this very turn; without it the message counts as still to be read.
    """
    found, _ = await registration.resolve_project_id(repo, cwd)
    if found and project_id and found != project_id:
        return NONE
    project_id = found or project_id
    dealt_with = bool(proof) and await skip_acknowledged_input(repo, project_id, session_id, wake_id, proof)
    return PromptWake(wake_id, project_id, dealt_with)


def with_intake(response: PendingResponse, intake: CodexHint | None) -> PendingResponse:
    """The prompt's notices with how to read what the message points at (``observer.observe_turn``) added."""
    if intake is not None:
        note = _intake_note(response.language, intake)
        response.model_text = "\n\n".join(filter(None, (response.model_text, note)))
    return response


def _intake_note(language: str, hint: CodexHint) -> str:
    channel, wake_id, count, reader, project_id = hint
    read = f"channel_read(channel={json.dumps(channel)}, wake_id={json.dumps(wake_id)}, limit=200)"
    name = json.dumps(reader) if reader else "<current_session_name>"
    ack = (f"channel_read_ack(channel=<channel>, reader={name}, project_id={json.dumps(project_id)}, "
           "last_read_at=<created_at>)")
    if language == "zh":
        summary = f"本次唤醒有 {count} 条未读点名。"
        if count == 0:
            return summary
        return (
            f"{summary} 用 {read} 读取。若返回条数累计少于 total，保留起始频道和 wake_id，"
            "把累计条数传给 wake_offset 继续读取。"
            f"翻完后每个实际返回的频道只调用一次 {ack}。"
            "确认前补读本项目、本频道更早或同一时刻的未读，时间填本频道实读最后一条的 created_at。"
        )
    noun = "mention" if count == 1 else "mentions"
    summary = f"This wake has {count} unread {noun}."
    if count == 0:
        return summary
    return (
        f"{summary} Read with {read}. If the running row count is less than total, keep the starting channel "
        "and wake_id and pass that count as wake_offset to continue. "
        f"After reading all pages, call {ack} once per returned channel. Read earlier or tied unread messages "
        "in this project and channel first. Use the created_at of the last message actually read in that channel."
    )
