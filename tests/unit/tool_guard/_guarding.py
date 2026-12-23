"""One shell command through the guards, as the service judges it but without its host's time limit."""

from __future__ import annotations

import asyncio
import os
from unittest.mock import patch

from aiteam.api import cc_hook_adapter, cc_tool_guard
from aiteam.services.tool_guard import commit_guard, line_walk, teardown_plan
from aiteam.services.tool_guard.branch_claim import Committer
from aiteam.services.tool_guard.judge import Judging, ShellCommand
from aiteam.services.tool_guard.look import Look
from aiteam.services.tool_guard.verdicts import Host, Judgement, Limit

HOST = Host("Claude Code", "Claude")
NO_HURRY = Limit(host_s=600, answer_s=600)  # the machine's load stays out of what is being tested
TOO_LATE = Limit(host_s=10, answer_s=-1)  # the deadline has passed before the first step


def judging(cmd: str, cwd, limit: Limit = NO_HURRY, committer: Committer | None = None) -> Judging:
    return Judging(ShellCommand(cmd, str(cwd), committer or Committer("s4-test"), HOST), limit)


def judged(cmd: str, cwd, limit: Limit = NO_HURRY, committer: Committer | None = None) -> Judgement:
    return judging(cmd, cwd, limit, committer).run()


def guard(cmd: str, cwd, limit: Limit = NO_HURRY) -> tuple[bool, str, list[str]]:
    """(refused, the explanation, advisories)."""
    judgement = judged(cmd, cwd, limit)
    return (True, judgement.refusal.message, []) if judgement.refusal else (False, "", list(judgement.advice))


async def hook_output(payload: dict, app=None, limit: Limit = cc_tool_guard.LIMIT) -> dict:
    """What Claude Code gets back for a tool call it announces."""
    return cc_hook_adapter.render(cc_tool_guard.EVENT, await cc_tool_guard.answer(payload, app, limit))


def advised(tool: str, tool_input: dict) -> list[str]:
    """What Claude Code's hook output tells the model about a call that may run."""
    payload = {"session_id": "s-advised", "cwd": os.path.abspath(os.sep), "hook_event_name": "PreToolUse",
               "tool_name": tool, "tool_input": tool_input}
    output = asyncio.run(hook_output(payload, limit=NO_HURRY)).get("hookSpecificOutput", {})
    assert "permissionDecision" not in output, output
    return [output["additionalContext"]] if output.get("additionalContext") else []


def readings(cmd: str, cwd) -> list[line_walk.Reading]:
    return line_walk.readings(Look(), cmd, str(cwd))


def plan_teardowns(cmd: str, cwd) -> teardown_plan.TeardownPlan:
    return teardown_plan.plan_teardowns(Look(), cmd, str(cwd))


def commit_targets(cmd: str, cwd) -> list[dict]:
    return commit_guard.commit_targets(Look(), cmd, str(cwd))


def git_answered_by(answer):
    """Patch every git probe: `answer(args, cwd, real, **kwargs)`, `real` being the probe itself."""
    real = Look.git

    def git(look, args, cwd, **kwargs):
        return answer(args, cwd, lambda *a, **k: real(look, *a, **k), **kwargs)

    return patch.object(Look, "git", git)
