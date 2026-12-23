"""Commit-time branch ownership (S5): may this session commit on the branches this line commits to?"""

from __future__ import annotations

import logging
import os

from aiteam.services.tool_guard import branch_claim
from aiteam.services.tool_guard import shell_lexer as lx
from aiteam.services.tool_guard.branch_claim import Committer
from aiteam.services.tool_guard.line_walk import UNPAIRED, PlaceVerdict, git_place, readings
from aiteam.services.tool_guard.look import Look, OutOfTimeError
from aiteam.services.tool_guard.places import git_invocations, is_branch_switch
from aiteam.services.tool_guard.verdicts import BranchSwitch, Refusal, RefusedError

logger = logging.getLogger(__name__)

# Rationale (2026-07-10 incident): two sessions shared one checkout, one
# switched branches, and the other's commits silently landed on that branch -
# "code disappeared" until reflog recovery. The cheapest reliable moment to catch
# this is the commit itself. This module reads the command line (the same walk S4
# uses) and asks git which branch each commit lands on; whose branch that is, and
# whether its owner is still there, is branch_claim's (task 3adfedf9), which also
# carries the release command.
#
# The walk (readings) gives each commit its directory, unknown after a
# change inside a compound structure or a conditional one, and unknown for the
# whole line when its brackets or keywords do not pair up. Per commit on the line,
# before anything is recorded:
#   1. a repository that cannot be judged blocks: known only at runtime (`cd "$X"`,
#      `git -C "$W"`), not there when the guard looks (a cd that will fail, so the
#      commit lands where the shell already was), or created earlier on the line.
#      Only a timeout turns into the advisory below (ruling D4, task 3adfedf9);
#   2. a checkout/switch earlier on the line (a command headed by git) blocks:
#      which branch the commit lands on is only known once the switch has happened
#      (`git checkout [<tree>] -- <paths>` restores files and does not count);
#   3. a git probe that fails, times out, or finds a detached HEAD neither blesses
#      nor blocks: the advisory says the check could not finish, nothing is recorded.
# The remaining steps (another live owner blocks, a lapsed one is taken over, my
# own claim, a branch switched under me, a first claim) are branch_claim.check.

_UNRESOLVED_REPO_BLOCK = (
    "[OS BLOCK] 目标仓库判不出，请改写成显式路径再提交：这条提交的仓库要到运行时才确定（{token}），"
    "按会话目录判断会拿错仓库，分支归属无从核对。写成 cd /绝对路径 && git commit，或 git -C /绝对路径 commit"
    "（同一行里先写 W=/绝对路径 再用 \"$W\" 也认）。不要原样重放这条被拦的命令。"
)
_SWITCH_THEN_COMMIT_BLOCK = (
    "[OS BLOCK] 请把切分支和提交拆成两条命令：这条命令在提交之前切换了分支（git checkout/switch），"
    "提交会落在哪条分支要等切换真的发生才知道，分支归属无从核对。先单独运行切分支那条，再单独提交。"
    "不要原样重放这条被拦的命令。"
)


def commit_targets(look: Look, cmd: str, base_cwd: str) -> list[dict]:
    """Every `git commit` on the line, reading by reading (readings), each in its order: {"cwd", "unresolved",
    "after_switch"}.

    `unresolved` is why the commit's directory cannot be judged ("" when it can):
    what place_of says keeps its place from being judged (S4's reading too);
    `after_switch` says a checkout/switch came earlier in that reading of the line.

    Both ways an agent aims a commit at a worktree other than the session cwd are
    honoured, and they compose: a leading `cd <dir> &&` chain and a per-call
    `git -C <dir>`. Why this is not a regex (2026-08-19, user-reported false block):
    the old `_GIT_COMMIT_RE` only saw `git -C <dir> commit`, so `cd /tmp/wt && git
    commit` was judged against the main checkout's HEAD and hard-blocked - the very
    isolation the guard tells you to set up. `echo "git commit"` stays a literal:
    the quoted string is one token whose program name is not `git`.
    """
    commits: list[dict] = []
    for commands, paired in readings(look, cmd, base_cwd):
        switched = False
        for command in commands:
            head_is_git = lx.program_name(lx.command_name(command.tokens)[0]) == "git"
            for n, call in enumerate(git_invocations(command.tokens, command.cwd, command.runs)):
                if (command.in_body or (n == 0 and head_is_git)) and is_branch_switch(call.args):
                    switched = True  # outside compound structures only a command headed by git switches
                elif call.args and call.args[0] == "commit":
                    place = git_place(look, command, call) if paired else PlaceVerdict(UNPAIRED, "", False)
                    commits.extend(_landing(look, place, call.cwd, switched))
    return commits


def _landing(look: Look, place: PlaceVerdict, call_cwd: str, switched: bool) -> list[dict]:
    """Where a commit lands (place_of), as the commit dicts to check.

    A place the line makes and reaches only through && lands the commit in the
    repository git finds from the closest directory above it that is there, unless a
    `git init` earlier in that chain made it a repository of its own: nobody can have
    claimed that one. A place that is there is judged as it stands; anything else that
    keeps the place from being judged blocks.
    """
    if place.made == "new":
        if place.fresh:
            return []
        return [{"cwd": _nearest_existing(look, call_cwd), "unresolved": "", "after_switch": switched}]
    unresolved = "" if place.made == "remade" else place.why
    return [{"cwd": call_cwd, "unresolved": unresolved, "after_switch": switched}]


def _nearest_existing(look: Look, path: str) -> str:
    """The closest directory at or above `path` that is there now: where git starts looking for a repository."""
    while True:
        if look.is_dir(path) or os.path.dirname(path) == path:
            return path
        path = os.path.dirname(path)


def unfinished(why: str) -> str:
    """What the model reads when the check could not finish: it never refuses on time or on a failure."""
    return (f"[安全] 分支所有权检查未能完成，未拦截：{why}。"
            "请自己确认没有别的会话在这条分支上干活，再决定要不要提交。")


def _commit_branch(look: Look, commit: dict) -> tuple[tuple[str, str] | None, str]:
    """((checkout root, branch), "") for a commit, or (None, why the probe could not tell)."""
    code, out = look.git(["rev-parse", "--show-toplevel", "--abbrev-ref", "HEAD"], cwd=commit["cwd"])
    lines = [line.strip() for line in out.splitlines()] if out else []
    if code != 0 or len(lines) < 2 or not all(lines[:2]):
        return None, f"git 探测失败或超时（cwd={commit['cwd']}），请自己 git rev-parse --abbrev-ref HEAD 确认当前分支"
    if lines[1] == "HEAD":
        return None, f"{lines[0]} 处于游离 HEAD（detached），没有分支名可比对，游离态提交不属于任何分支"
    return (lines[0], lines[1]), ""


def _refuse(message: str, branch: str, variant: str = "") -> RefusedError:
    return RefusedError(Refusal(message, "blocked_foreign_branch", {"branch": branch}, variant))


def check(look: Look, cmd: str, base_cwd: str, committer: Committer) -> tuple[list[str], list[BranchSwitch]]:
    """May the commits on this line land on the branches they would land on? RefusedError when not.

    Returns (advisories, branches switched under the session) and records its claims.
    """
    try:
        commits = commit_targets(look, cmd, base_cwd)
    except OutOfTimeError as late:
        return [unfinished(f"读命令行超时（{late.stage}）")], []
    except Exception as exc:  # noqa: BLE001 - said to the model, never a refusal (design §4.0)
        logger.exception("commit guard: the line was not read")
        return [unfinished(f"读命令行时出错（{type(exc).__name__}）")], []
    # The stricter conclusion first, whichever reading it comes from: a repository it cannot tell, then a switch.
    token = next((commit["unresolved"] for commit in commits if commit["unresolved"]), "")
    if token:
        raise _refuse(_UNRESOLVED_REPO_BLOCK.format(token=token), token[:20], "unresolved")
    if any(commit["after_switch"] for commit in commits):
        raise _refuse(_SWITCH_THEN_COMMIT_BLOCK, "checkout", "unresolved")
    warnings: list[str] = []
    targets: list[tuple[str, str]] = []
    for commit in commits:
        target, why = _commit_branch(look, commit)
        if target is None:
            warnings.append(unfinished(why))
        elif target not in targets:
            targets.append(target)
    if not targets:
        return warnings, []
    look.note("核对分支认领（branch_claim）")
    try:
        verdict = branch_claim.check(committer, targets, deadline=look.deadline)
    except Exception as exc:  # noqa: BLE001 - as above
        logger.exception("commit guard: the claims were not checked")
        return [*warnings, unfinished(f"分支认领模块出错（{type(exc).__name__}）")], []
    if verdict["block"]:
        raise _refuse(verdict["block"], verdict["branch"])
    return ([*warnings, *verdict["warnings"], *map(unfinished, verdict["unfinished"])],
            [BranchSwitch(*switch) for switch in verdict["switches"]])
