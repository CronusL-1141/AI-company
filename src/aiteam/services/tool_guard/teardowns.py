"""The teardown guard (S4): a command that would destroy work git cannot get back is refused.

Reads what the line tears down (teardown_plan), then has git assess it (teardown_guard).
Anything that keeps either from being told refuses too: an unassessed teardown is the
silent loss this guard exists to prevent (docs/worktree-teardown-guard-design.md).
"""

from __future__ import annotations

import logging

from aiteam.services.tool_guard import shell_lexer as lx
from aiteam.services.tool_guard import teardown_guard
from aiteam.services.tool_guard.look import Look, OutOfTimeError
from aiteam.services.tool_guard.teardown_guard import UNVERIFIED, refuse
from aiteam.services.tool_guard.teardown_plan import TeardownPlan, plan_teardowns
from aiteam.services.tool_guard.verdicts import Host, Limit, RefusedError

logger = logging.getLogger(__name__)


def check(look: Look, cmd: str, base_cwd: str, why: str, host: Host, limit: Limit) -> list[str]:
    """Advisories when nothing the line tears down is lost for good; RefusedError otherwise.

    `why`: what made the line a teardown (shell_lexer.guards_due), for a refusal on time.
    """
    look.note("读命令行")
    plan = _read(look, cmd, base_cwd, why, host, limit)
    if not plan.teardowns and not plan.deletions and not plan.removals:
        return []
    try:
        return teardown_guard.assess(look, plan.teardowns, plan.deletions, removals=plan.removals,
                                     host=host, limit=limit, why=why)
    except RefusedError:
        raise
    except Exception as exc:
        logger.exception("teardown guard: the assessment failed")
        target = (plan.teardowns[0][0] if plan.teardowns else plan.removals[0][1] if plan.removals
                  else plan.deletions[0][1])
        raise refuse(
            f"[OS BLOCK] 拒绝本次 worktree/分支拆除：安全评估模块出错（{type(exc).__name__}），"
            "无法确认会不会丢工作。请本人在终端确认后手动操作，不要重放这条被拦的命令。",
            target, UNVERIFIED) from exc


def _read(look: Look, cmd: str, base_cwd: str, why: str, host: Host, limit: Limit) -> TeardownPlan:
    """The line's plan; a line too long to read, read past the deadline, one the reader fails on, or with a
    target it cannot tell refuses."""
    if len(cmd) > lx.MAX_LINE:
        raise unread(f"这条命令长 {len(cmd)} 个字符，超过 S4 读命令行的上限 {lx.MAX_LINE}")
    try:
        plan = plan_teardowns(look, cmd, base_cwd)
    except OutOfTimeError as late:
        raise teardown_guard.planning_timeout(host, limit, late.stage, why) from late
    except Exception as exc:
        logger.exception("teardown guard: the line was not read")
        raise unread(f"读这条命令时出错（{type(exc).__name__}）") from exc
    for reason, what in plan.undetermined:
        raise refuse(
            f"[OS BLOCK] 拒绝{reason}。"
            "解析不出确定目标时一律按最坏情况处理（放行可能静默丢工作，拦下只是多一步人工确认）。"
            "不要原样重放这条被拦的命令。",
            what, UNVERIFIED)
    return plan


def unread(reason: str) -> RefusedError:
    """The refusal of a line that could not be read (`reason`): what it tears down cannot be told."""
    return refuse(f"[OS BLOCK] 拒绝本次 worktree/分支拆除：{reason}，判不出会删掉什么。"
                  "请把拆除写成单独一条短命令，不要原样重放这条被拦的命令。", "command", UNVERIFIED)
