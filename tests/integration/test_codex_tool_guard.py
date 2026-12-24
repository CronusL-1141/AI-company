"""The guards as a Codex session meets them: calls of the hook tool on its MCP connection, on real repositories.

Real API processes on temporary databases (test_codex_hook_entries). What the answer looks like is what
Codex reads as a refusal: ``PreToolUseHookSpecificOutputWire`` of its hooks crate, 0.166 and 0.180 alike.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import time
from contextlib import closing

import pytest

from aiteam.hooks import session_facts
from aiteam.hooks.session_facts import SessionFacts
from aiteam.mcp.codex_hooks import TOOL
from aiteam.services.tool_guard.branch_claim import Processes
from tests.integration.test_cc_hook_entries import SESSION
from tests.integration.test_codex_hook_entries import (
    CHILD,
    REVIEW,
    ROOT_THREAD,
    UNKNOWN,
    CodexSide,
    _counts,
    _listed,
    codex_database,
    side,
)
from tests.mcp_wire import McpWire
from tests.testlib import use_home
from tests.unit.tool_guard._repos import git, init_repo

# ruff: noqa: F401, F811 - side and codex_database are fixtures of test_codex_hook_entries
COMMIT = "git commit -q --allow-empty -m x"
OTHER = "01a2a000-0000-7000-8000-00000000b001"


class Codex:
    """A session's MCP connection, from a Codex of ``version``, and the commands it is about to run."""

    def __init__(self, one: CodexSide, *, session: str = ROOT_THREAD, version: str = "0.180.0") -> None:
        self.one, self.session, self.calls = one, session, 0
        self.wire = McpWire(one.api.port, {"User-Agent": f"codex-mcp-client/{version}"} if version else None)

    def about_to_run(self, command: str, thread: str = "") -> tuple[str, str] | None:
        """(what the user reads, what the model is told) of a refusal; None when the command runs, with no word said."""
        self.calls += 1
        payload = self.one.event("PreToolUse", tool_name="Bash", tool_use_id=f"exec-{self.calls}",
                                 tool_input={"command": command})
        payload["session_id"] = self.session
        said = self.wire.call(TOOL, _listed(payload), {"threadId": thread or self.session, "progressToken": 1})
        assert not said.get("isError"), said
        [content] = said["content"]
        if not content["text"]:
            return None
        document = json.loads(content["text"])
        specific = document["hookSpecificOutput"]
        assert document == {"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny",
            "permissionDecisionReason": specific["permissionDecisionReason"],
            "additionalContext": specific["additionalContext"]}}
        assert specific["permissionDecisionReason"].startswith("[AI Team OS] ")
        return specific["permissionDecisionReason"], specific["additionalContext"]


def _claims(one: CodexSide) -> set[str]:
    store = json.loads((one.root / "home" / ".aiteam" / "branch-claims.json").read_text(encoding="utf-8"))
    return {session for held in store["claims"].values() for session in held}


def _ended_in_error(one: CodexSide) -> list[str]:
    with closing(sqlite3.connect(one.root / "api.db", timeout=30)) as database:
        return [command for command, in database.execute(
            "select input_summary from agent_activities where status = 'error' and error like '[OS BLOCK]%'"
            " and ended_at is not null order by timestamp")]


@pytest.fixture
def one(side) -> CodexSide:
    """An API whose project is a repository."""
    only = side("only")
    init_repo(only.project)
    return only


@pytest.fixture
def process(tmp_path, monkeypatch):
    """A process that stands in for a host's, and when it started, epoch seconds."""
    use_home(monkeypatch, tmp_path)
    running = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
    yield running.pid, Processes().start(running.pid)
    running.kill()
    running.communicate(timeout=30)


def test_the_three_kinds_are_refused_and_their_harmless_twins_run(one, process) -> None:
    worktree = one.root / "wt"
    git(["worktree", "add", "-q", "-b", "topic", str(worktree)], one.project)
    (worktree / "only-here.txt").write_text("not saved anywhere else\n")
    codex = Codex(one)
    line, _ = codex.about_to_run("git add config/.env")
    assert line == "[AI Team OS] 已拦截这条 git add：含敏感文件 config/.env，命令未执行"
    assert codex.about_to_run("git add README.md") is None
    line, explanation = codex.about_to_run(f'git worktree remove --force "{worktree}"')
    assert line.startswith("[AI Team OS] 已拦截删除：") and "[OS BLOCK]" in explanation
    assert codex.about_to_run("git worktree list") is None

    pid, started = process
    session_facts.save(one.root / "home" / ".aiteam", None, ROOT_THREAD,
                       SessionFacts(host_pid=pid, host_started=started))
    assert codex.about_to_run(COMMIT) is None
    line, explanation = Codex(one, session=OTHER).about_to_run(COMMIT)
    assert line == "[AI Team OS] 已拦截提交：分支 master 正被另一个会话使用，命令未执行"
    assert f"它的 Codex 进程 pid {pid} 没有退出" in explanation
    # The session's own are on record, the refused ones a moment later. The other one has no row in Codex's state
    # yet, so the service does not know it: that kept no refusal back.
    one.wait_until(lambda: one.tool_calls() == 5, "a refused command was not recorded")
    # Codex tells nobody that they did not run (task 76db7b1f).
    refused = ["git add config/.env", f'git worktree remove --force "{worktree}"']
    one.wait_until(lambda: _ended_in_error(one) == refused, "a refused command was left running")
    assert _counts(one)["failed"] == 0


def test_a_sub_agent_and_a_review_answer_for_their_session(one) -> None:
    codex = Codex(one)
    for thread in (CHILD, REVIEW, UNKNOWN):  # the last one's row is not written yet: whose it is, is not known
        assert codex.about_to_run("git add .env", thread) is not None
        assert codex.about_to_run(COMMIT, thread) is None
        assert _claims(one) == {ROOT_THREAD}


@pytest.mark.parametrize("version, refused", [("0.166.0", True), ("0.165.0", False), ("", False)],
                         ids=["0.166", "0.165", "not-said"])
def test_a_codex_that_does_not_tell_where_a_command_runs_is_never_refused(one, version, refused) -> None:
    """By the version that runs, whatever the thread was opened with: its row says 0.179."""
    assert (Codex(one, version=version).about_to_run("git add .env") is not None) is refused
    one.wait_until(lambda: one.tool_calls() == 1, "the command was not recorded")


@pytest.mark.parametrize("holder", ["claude-code", "codex"])
def test_the_hosts_keep_each_other_off_a_branch_and_say_who_it_is(one, process, holder) -> None:
    codex, (pid, started) = Codex(one), process
    from_claude_code = {"session_id": SESSION, "cwd": str(one.project), "hook_event_name": "PreToolUse",
                        "transcript_path": str(one.transcript), "tool_name": "Bash", "tool_use_id": "toolu_1",
                        "tool_input": {"command": COMMIT}}
    if holder == "codex":
        session_facts.save(one.root / "home" / ".aiteam", None, ROOT_THREAD,
                           SessionFacts(host_pid=pid, host_started=started))
        assert codex.about_to_run(COMMIT) is None
        refused = one.by_claude_code(from_claude_code)
        assert refused["refused"] and f"它的 Codex 进程 pid {pid} 没有退出" in "".join(refused["model"])
    else:
        (one.config / "sessions").mkdir()
        (one.config / "sessions" / f"{pid}.json").write_text(
            json.dumps({"pid": pid, "sessionId": SESSION, "procStart": time.asctime(time.gmtime(started))}),
            encoding="utf-8")
        assert not one.by_claude_code(from_claude_code)["refused"]
        _, explanation = codex.about_to_run(COMMIT)
        assert f"会话 {SESSION}认领" in explanation and f"它的 Claude Code 进程 pid {pid} 没有退出" in explanation


def test_a_database_somebody_holds_keeps_no_refusal_back(one) -> None:
    codex = Codex(one)
    with closing(sqlite3.connect(one.root / "api.db")) as holding:
        holding.execute("BEGIN IMMEDIATE")
        assert codex.about_to_run("git add .env") is not None
        assert one.tool_calls() == 0
        holding.rollback()
    one.wait_until(lambda: one.tool_calls() == 1, "the refused command was not recorded")
