"""An agent being dispatched: is the work it carries on the task wall?

Reminders only. What the wall holds comes from the API's own answers (`ask`), the ones a
session reads, so a node that shows the center's wall is asked about that one.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Awaitable, Callable

from aiteam.text_safety import clean_text

logger = logging.getLogger(__name__)

# GET a path of the API for a project ("" for none); raises when it does not answer.
Ask = Callable[[str, str], Awaitable[dict]]

_NOTHING_RUNNING = (
    "[OS提醒] 当前无进行中任务。派 Agent 干活前先 task_create 把这件事上墙，"
    "否则产出无处记账。"
)
_REPEAT_AFTER_S = 3600.0  # the "not on the wall" reminder, once an hour per session
_FORGET_AFTER_S = 24 * 3600.0


class SaidAlready:
    """What each session was reminded of, so a reminder does not repeat; forgotten with the process."""

    def __init__(self) -> None:
        self._at: dict[tuple[str, str], float] = {}

    def claim(self, session_id: str, what: str, again_after_s: float = _FORGET_AFTER_S) -> bool:
        """Whether `what` is due for this session now; then it counts as said."""
        now = time.monotonic()
        self._at = {key: at for key, at in self._at.items() if now - at < _FORGET_AFTER_S}
        last = self._at.get((session_id, what))
        if last is not None and now - last < again_after_s:
            return False
        self._at[session_id, what] = now
        return True


# ── Matching a dispatch to a wall item ───────────────────────────────────────
#
# Splitting on whitespace and asking for two shared words never matched a
# Chinese prompt against a Chinese title, so the "not on the task wall" advisory
# fired on work that was on the wall (87 false reminders in two weeks). Latin
# words stay whole; a CJK run is cut at common function characters and read as
# overlapping character pairs, which is what a Chinese word boundary cannot
# otherwise be found from without a dictionary. A title matches when the prompt
# covers enough of it; a task id quoted in the prompt matches outright.
_MATCH_WORD_RE = re.compile(r"[a-z0-9_]{2,}")
_MATCH_CJK_RUN_RE = re.compile("[\u3400-\u9fff\uf900-\ufaff]+")
_MATCH_CJK_FUNCTION_CHARS = re.compile(r"[的了和与]")
_MATCH_STOP_WORDS = frozenset({"the", "to", "for", "and", "of", "in", "on", "an", "is"})
_TASK_ID_PREFIX_LEN = 8


def match_tokens(text: str) -> set[str]:
    text = text.lower()
    tokens = {w for w in _MATCH_WORD_RE.findall(text) if w not in _MATCH_STOP_WORDS}
    for run in _MATCH_CJK_RUN_RE.findall(text):
        for part in _MATCH_CJK_FUNCTION_CHARS.split(run):
            if len(part) == 1:
                tokens.add(part)
            tokens.update(part[i : i + 2] for i in range(len(part) - 1))
    return tokens


def dispatch_matches_task(task: dict, text: str, text_tokens: set[str]) -> bool:
    """True when the dispatched work reads as this wall item.

    Covering at least two of the title's tokens and 30% of them errs toward a
    match: a missed advisory costs nothing, a false one teaches the model to
    ignore the reminders.
    """
    task_id = str(task.get("id") or "")
    if len(task_id) >= _TASK_ID_PREFIX_LEN and task_id[:_TASK_ID_PREFIX_LEN].lower() in text:
        return True
    title_tokens = match_tokens(task.get("title") or "")
    if not title_tokens:
        return False
    shared = len(title_tokens & text_tokens)
    return shared >= min(2, len(title_tokens)) and shared * 10 >= len(title_tokens) * 3


# ── The reminder ─────────────────────────────────────────────────────────────


async def on_dispatch(ask: Ask, said: SaidAlready, *, session_id: str, project_id: str, brief: str) -> list[str]:
    """Reminders for an agent dispatched with `brief` (its prompt and description)."""
    if not await _something_running(ask, project_id):
        return [_NOTHING_RUNNING]
    text = brief.lower()
    if not text.strip() or not project_id:
        return []
    try:
        answer = await ask(f"/api/projects/{project_id}/task-wall?limit=20&include_completed=false", project_id)
        groups = (answer.get("wall") or {}).values()
    except Exception as exc:  # noqa: BLE001 - a reminder only
        logger.info("dispatch reminder: the task wall was not read (%s: %s)", type(exc).__name__, exc)
        return []
    open_tasks = [task for group in groups if isinstance(group, list) for task in group
                  if isinstance(task, dict) and task.get("status") in ("pending", "running")]
    text_tokens = match_tokens(text)
    if not open_tasks or any(dispatch_matches_task(task, text, text_tokens) for task in open_tasks):
        return []
    if not said.claim(session_id, "wall_match", _REPEAT_AFTER_S):
        return []
    titles = "、".join((clean_text(str(task.get("title") or "")) or "?")[:20] for task in open_tasks[:3])
    return [
        f"[OS提醒] 此Agent工作未匹配到任务墙项（墙上有：{titles}）。"
        "确认此工作已在任务墙登记？→ task_create 上墙"
    ]


async def _something_running(ask: Ask, project_id: str) -> bool:
    """Whether the first active team, or its project, has a task running; an API that does not answer counts as yes."""
    try:
        teams = [team for team in (await ask("/api/teams", project_id)).get("data", [])
                 if team.get("status") == "active"]
        if teams and teams[0].get("id"):
            tasks = (await ask(f"/api/teams/{teams[0]['id']}/tasks", project_id)).get("data", [])
            if any(task.get("status") in ("running", "in_progress") for task in tasks):
                return True
    except Exception as exc:  # noqa: BLE001 - no nagging about what could not be asked
        logger.info("dispatch reminder: running tasks were not read (%s: %s)", type(exc).__name__, exc)
        return True
    if not teams or not teams[0].get("project_id"):
        return False
    try:  # tasks of the project itself, which no team holds
        count = await ask(f"/api/projects/{teams[0]['project_id']}/tasks/running-count", project_id)
    except Exception as exc:  # noqa: BLE001 - the team's answer stands
        logger.info("dispatch reminder: the project's running tasks were not read (%s: %s)", type(exc).__name__, exc)
        return False
    return count.get("count", 0) > 0
