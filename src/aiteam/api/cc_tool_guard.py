"""What Claude Code is told before a tool runs: its payload to facts, the judgement to an answer.

The judging is ``aiteam.services.tool_guard``'s and the user's line for a refusal is
``aiteam.api.tool_refusal``'s, for any host. Here are Claude Code's tools, its reminders
about dispatching, and what it says of a branch that changed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

from aiteam.api import session_registry, tool_refusal
from aiteam.api.codex_tool_guard import window_open
from aiteam.api.language import session_language
from aiteam.api.tool_refusal import EVENT
from aiteam.api.turns.facts import Answer
from aiteam.hooks import hook_core, http_hooks, user_notice
from aiteam.hooks.agent_watermark import Said
from aiteam.services.tool_guard import branch_claim, dispatch
from aiteam.services.tool_guard.judge import ShellCommand, in_time, judge_command, judge_write
from aiteam.services.tool_guard.verdicts import BranchSwitch, Host, Judgement, Limit
from aiteam.sync.routing import call_app
from aiteam.text_safety import clean_text

logger = logging.getLogger(__name__)

_CLAUDE_CODE = Host("Claude Code", "Claude")
# Claude Code gives the hook its registered timeout and then runs the tool, so the
# judgement ends well inside it: what remains is for the answer's own way back.
LIMIT = Limit(host_s=next(timeout for event, _matcher, timeout in http_hooks.HTTP_HOOKS if event == EVENT),
              answer_s=8.0)
_REMINDER_S = 3.0  # the API is asked about the task wall for no longer: a reminder is not worth the wait

# Reminders of the first dispatch of a context: the session brief leaves them to it
# (docs/session-brief-slim-design.md §4.2). A sub-agent's own dispatch is not one.
_DISPATCH_TOOLS = frozenset({"Agent", "Workflow"})
_DISPATCH_HINT = (
    "[AI Team OS] 本会话开始派工：几次工具调用能做完的自己做，多文件实施与长调试派给成员；"
    "派出后不空等，继续推进其他方向（最多 3 个）。"
    "并行派多个改代码的 agent 时，各建一个 .worktrees/<名字> 写进派工书。"
)
_WORKFLOW_REMINDER = (
    "[OS提醒] Workflow 运行已自动追踪成团队。仍需你做两件事："
    "① task_create 把总任务上墙；② 在每个 workflow agent 的 prompt 里嵌回写指令"
    "（ToolSearch 加载 task_memo_add/report_save 后调用），否则内部产出不入 OS。"
    "模板见 skill /os-workflow。"
)
_said_already = dispatch.SaidAlready()
# What the notice records of these lines have always named as their source.
_NOTICE_SOURCE = "workflow_reminder.py"


async def answer(payload: dict, app: Any, limit: Limit = LIMIT) -> Answer:
    """What OS says to the tool call ``payload`` announces.

    ``payload`` as Claude Code sent it: the recorded event's is cut. Runs with the
    session's config folder bound; ``app`` is asked what the task wall holds.
    """
    notice_time = tool_refusal.NoticeTime(limit)
    judgement = await _judged(payload, app, limit)
    notice_s, asking = notice_time.left(), _asking(payload)
    if judgement.refusal is not None:
        return Answer(refused=await tool_refusal.refused(asking, judgement.refusal, notice_s))
    lines: tuple[str, ...] = ()
    said, sent = judgement.advice, None
    if judgement.switches:
        lines, notes = await in_time(
            partial(_switch_lines, asking, judgement.switches), notice_s, lambda: ((), ()))
        said += notes
    if payload.get("tool_name") in _DISPATCH_TOOLS and not payload.get("agent_id"):
        hint, marker = await in_time(partial(_dispatch_hint, payload), notice_s, lambda: ("", None))
        if marker is not None:
            said, sent = (hint, *said), partial(_hint_went_out, marker)
    return Answer(Said(lines, said), sent=sent)


async def _judged(payload: dict, app: Any, limit: Limit) -> Judgement:
    tool, given = payload.get("tool_name"), payload.get("tool_input")
    given = given if isinstance(given, dict) else {}
    if tool == "Bash":
        committer = branch_claim.Committer(
            _text(payload, "session_id") or "unknown", _text(payload, "agent_id"), _host_process(payload),
            window_open=window_open)
        return await judge_command(
            ShellCommand(_text(given, "command"), _text(payload, "cwd"), committer, _CLAUDE_CODE), limit)
    if tool in ("Write", "Edit"):
        return await judge_write(
            _text(given, "file_path"), _text(given, "content") or _text(given, "new_string"), limit)
    if tool == "Workflow" and _said_already.claim(_text(payload, "session_id"), "workflow"):
        return Judgement(advice=(_WORKFLOW_REMINDER,))
    if tool == "Agent" and (given.get("name") or given.get("team_name")):
        return Judgement(advice=await _about_the_wall(payload, given, app))
    return Judgement()


def _text(given: dict, key: str) -> str:
    value = given.get(key)
    return value if isinstance(value, str) else ""


def _host_process(payload: dict) -> Callable[[branch_claim.Processes], dict | None]:
    """How to find the Claude Code process the session runs in: by its session registry, held against `ps`."""

    def find(processes: branch_claim.Processes) -> dict | None:
        for record in session_registry.read_sessions():
            if record.session_id and record.session_id == payload.get("session_id"):
                started = branch_claim.parse_start(record.proc_start)
                if process := branch_claim.runs_since(processes, record.pid, started):
                    return process
        return None

    return find


async def _about_the_wall(payload: dict, given: dict, app: Any) -> tuple[str, ...]:
    """Reminders about the task wall for a dispatched agent; none when the API is too slow to say."""

    async def ask(path: str, project_id: str) -> dict:
        return await _asked(app, "GET", path, {"x-project-id": project_id} if project_id else {})

    try:
        async with asyncio.timeout(_REMINDER_S):
            place = {"cwd": _text(payload, "cwd"), "auto_create": False}  # a dispatch never registers a project
            found = await _asked(app, "POST", "/api/context/resolve", {}, place) if place["cwd"] else {}
            project_id = found.get("project_id") or (found.get("project") or {}).get("id") or ""
            return tuple(await dispatch.on_dispatch(
                ask, _said_already, session_id=_text(payload, "session_id"), project_id=project_id,
                brief=f"{given.get('prompt', '')} {given.get('description', '')}"))
    except Exception as exc:  # noqa: BLE001 - a reminder only
        logger.info("dispatch reminder left out (%s: %s)", type(exc).__name__, exc)
        return ()


async def _asked(app: Any, method: str, path: str, headers: dict[str, str], body: dict | None = None) -> dict:
    status, _headers, answered = await call_app(
        app, method, path, headers={"content-type": "application/json", **headers},
        body=b"" if body is None else json.dumps(body).encode())
    if status >= 400:
        raise RuntimeError(f"{method} {path.partition('?')[0]}: {status}")
    return json.loads(answered)


# ── Notices ──────────────────────────────────────────────────────────────────


def _asking(payload: dict) -> tool_refusal.Asking:
    return tool_refusal.Asking("cc", _text(payload, "session_id"), _text(payload, "cwd"),
                               partial(session_language, payload), _NOTICE_SOURCE)


def _switch_lines(asking: tool_refusal.Asking,
                  switches: tuple[BranchSwitch, ...]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(user lines, model notes) for branches switched under the session, each said once per session."""
    record = session_registry.find_session(asking.session_id)
    items = []
    for checkout, old, new in switches:
        item = tool_refusal.notice(
            asking, "branch_switched",
            {"repo": os.path.basename(checkout.rstrip("/\\")) or checkout, "ob": old, "nb": new},
            f"branch_switched:{user_notice.sha8(checkout)}:{old}:{new}",
            entrypoint=record.entrypoint if record else "")
        if item is None or item.seen("cc"):
            continue
        displayed = user_notice.immediate_shown("cc", asking.session_id) < user_notice.IMMEDIATE_SESSION_CAP
        item.record("cc", displayed=displayed)
        if displayed:
            items.append(item)
    return tuple(item.line for item in items), tuple(item.note for item in items)


def _dispatch_hint(payload: dict) -> tuple[str, Path | None]:
    """The hint for the first dispatch of this context, rendered before it is claimed; None once it was said."""
    found = hook_core.loop_prompt()
    path = clean_text(str(found))[:300] if found is not None else ""
    end = f"要持续盯产出可运行一次 /loop（每轮做什么见 {path}）。" if path else "要持续盯产出可运行一次 /loop。"
    return _DISPATCH_HINT + end, user_notice.claim_dispatch_hint("cc", _text(payload, "session_id"))


async def _hint_went_out(marker: Path, reached: bool) -> None:
    """A hint that did not reach the session is owed to its next dispatch."""
    if not reached:
        await asyncio.to_thread(user_notice.release_dispatch_hint, marker)
