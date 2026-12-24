"""A tool call the guards refuse, as its user hears of it on either host: the line, in time, and one record of it.

The judging is ``aiteam.services.tool_guard``'s. Which session asked, and what its host is
answered with, is for that host's own module.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import Literal

from aiteam.api.turns.facts import Refused
from aiteam.hooks import user_notice
from aiteam.services.tool_guard.judge import GRACE_S, in_time
from aiteam.services.tool_guard.verdicts import Limit, Refusal

EVENT = "PreToolUse"
# Rendering and recording a notice: what the judgement left of its time, a second at most and this much
# at least. A refusal goes out without its line sooner than late.
_NOTICE_S, _LAST_NOTICE_S = 1.0, 0.25
ANSWERED_WITHIN_S = GRACE_S + _LAST_NOTICE_S  # of the end of a judgement's time, whatever got stuck


class NoticeTime:
    """How long a notice may take, for a judgement that begins now."""

    def __init__(self, limit: Limit) -> None:
        self._judged_by = time.monotonic() + limit.answer_s + GRACE_S

    def left(self) -> float:
        return min(_NOTICE_S, max(0.0, self._judged_by - time.monotonic()) + _LAST_NOTICE_S)


@dataclass(frozen=True)
class Asking:
    """The session whose tool call was judged."""

    host: Literal["cc", "codex"]
    session_id: str
    cwd: str
    language: Callable[[], str]  # 'zh' or 'en', what its user reads; blocking
    source: str  # what the records of its notices name as theirs


def notice(asking: Asking, entry: str, params: dict, key: str, variant: str = "",
           entrypoint: str = "") -> user_notice.LocalNotice | None:
    """A notice entry rendered in the session's language; coloured only for Claude Code's ``cli`` entrypoint."""
    item = user_notice.prepare_local(entry, params, host=asking.host, session_id=asking.session_id,
                                     cwd=asking.cwd, event=EVENT, key=key, variant=variant)
    if item is None:
        return None
    language = asking.language()  # prepare_local only knows the environment it runs in: the service's
    line, note = user_notice.render_local(entry, item.fields["params"], host=asking.host, language=language,
                                          variant=variant, entrypoint=entrypoint)
    return item._replace(line=line, note=note, fields={**item.fields, "language": language, "source": asking.source})


async def refused(asking: Asking, refusal: Refusal, seconds: float) -> Refused:
    """The refusal for the host's answer, its line left out when that cannot be had within ``seconds``."""
    return Refused(await in_time(partial(_line, asking, refusal), seconds, str), refusal.message)


def never_ran(payload: dict, refused: Refused) -> dict:
    """The end of a refused call, which neither host tells of: without it the call's row stays "running"."""
    return {**payload, "hook_event_name": "PostToolUseFailure", "error": refused.explanation}


def _line(asking: Asking, refusal: Refusal) -> str:
    """The user's line for a refusal, recorded once per session and object; "" when it cannot be rendered."""
    key = user_notice.block_key(refusal.notice, refusal.params, asking.session_id, refusal.variant)
    item = notice(asking, refusal.notice, refusal.params, key, refusal.variant)
    if item is None:
        return ""
    if not item.seen(asking.host):
        item.record(asking.host, displayed=True)
    return item.line
