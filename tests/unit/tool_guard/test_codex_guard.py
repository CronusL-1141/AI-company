"""Codex's side of the guards, from the payload of its hook to the output Codex reads.

On real repositories, with the claims in branch-claims.json, next to Claude Code sessions that
commit in the same checkout. A Codex session's host is the process its start wrote down
(session_facts): a child process stands in for it. Windows are what aiteam.api.codex_windows
finds, replaced where it looks at the machine.
"""
# ruff: noqa: F401, F811 - home, hosts and repo are fixtures of test_branch_claim

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import psutil
import pytest

from aiteam.api import codex_hook_adapter, codex_tool_guard, codex_turns, codex_windows, tool_refusal
from aiteam.api.codex_turns import CodexTurns
from aiteam.api.turns.facts import Answer
from aiteam.hooks import session_facts, user_notice
from aiteam.hooks.session_facts import SessionFacts
from aiteam.mcp.codex_hooks import EVENTS
from aiteam.paths import os_data_dir
from aiteam.services.notices.catalog import CATALOG
from aiteam.services.tool_guard import branch_claim as bc
from aiteam.services.tool_guard.look import Look
from aiteam.services.tool_guard.verdicts import Limit

from ._guarding import NO_HURRY
from ._repos import build_worktree_scenario
from .test_branch_claim import (
    _claims,
    _cli,
    _git,
    _new_repo,
    _pre,
    _store,
    _store_file,
    home,
    hosts,
    needs_ps,
    repo,
)

ONE, OTHER = "01a2a000-0000-7000-8000-00000000a001", "01a2a000-0000-7000-8000-00000000b001"
CHILD = "01a2a000-0000-7000-8000-00000000c001"
CLAUDE = "aaaaaaaa-1111-4111-8111-111111111111"
CODEX = "codex-mcp-client/0.180.0"
COMMIT = "git commit -q --allow-empty -m x"


def _answer(command: str, cwd: Path, session: str = ONE, /, *, thread: str = "", user_agent: str = CODEX,
            limit: Limit = NO_HURRY, **fields) -> dict:
    """What Codex gets back for a command it is about to run; {} for silence."""
    payload = {"session_id": session, "turn_id": "t", "transcript_path": None, "cwd": str(cwd),
               "hook_event_name": "PreToolUse", "model": "m", "permission_mode": "default",
               "tool_name": "Bash", "tool_input": {"command": command}, "tool_use_id": "exec-1", **fields}
    answer = asyncio.run(codex_tool_guard.answer(payload, thread or session, user_agent, limit))
    said = codex_hook_adapter.render("PreToolUse", answer)
    return json.loads(said) if said else {}


def _refusal(output: dict) -> tuple[str, str]:
    """(the user's line, the model's explanation) of a refusal in the one form Codex acts on."""
    specific = output["hookSpecificOutput"]
    assert set(output) == {"hookSpecificOutput"} and set(specific) == {
        "hookEventName", "permissionDecision", "permissionDecisionReason", "additionalContext"}, output
    assert (specific["hookEventName"], specific["permissionDecision"]) == ("PreToolUse", "deny")
    return specific["permissionDecisionReason"], specific["additionalContext"]


def _claude_code(home: Path, cwd: Path) -> str:
    """What a commit of a Claude Code session is refused with; "" when it may run."""
    output = _pre(home, cwd, CLAUDE, COMMIT).get("hookSpecificOutput", {})
    return output["additionalContext"] if output.get("permissionDecision") == "deny" else ""


class Windows:
    """The Codex windows on the machine; ``looks`` counts how often somebody looked."""

    def __init__(self, monkeypatch) -> None:
        self.open: list[str] = []
        self.complete, self.looks = True, 0
        monkeypatch.setattr(codex_windows, "discover", self._discover)

    def _discover(self, *, refresh: bool = False) -> codex_windows.WindowSnapshot:
        self.looks += 1
        views, writers = [], {}
        for number, thread in enumerate(self.open):
            views.append(codex_windows.CodexWindow(
                f"ui-{number}", 7000 + number, 12.0, thread, Path("/"), Path("/"), "terminal", "daemon", "thread"))
            writers[thread] = (codex_windows.WindowTarget(thread, 6999, 12.0, "daemon", None, Path("/"), None),)
        return codex_windows.WindowSnapshot(writers, self.complete, windows=tuple(views))


@pytest.fixture
def windows(monkeypatch) -> Windows:
    return Windows(monkeypatch)


@pytest.fixture
def codex(home):
    """Starts a stand-in for the Codex process of a session, as its start hook writes it down."""
    started: list[subprocess.Popen] = []

    def start(*sessions: str, shared: bool = False) -> subprocess.Popen:
        process = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()",
                                    *(["app-server"] if shared else [])], stdin=subprocess.PIPE)
        started.append(process)
        at = bc.Processes().start(process.pid)
        assert isinstance(at, float)
        for session in sessions:
            session_facts.save(os_data_dir(), None, session,
                               SessionFacts(language="zh", host_pid=process.pid, host_started=at))
        return process

    yield start
    for process in started:
        process.kill()
        process.communicate(timeout=30)


# ---------------------------------------------------------------------------
# The refusals and their one form; nothing else is said
# ---------------------------------------------------------------------------


def test_a_secret_file_and_a_teardown_are_refused_and_their_harmless_twins_are_not(home, tmp_path):
    worktree = build_worktree_scenario(tmp_path, "dirty")
    line, explanation = _refusal(_answer("git add .env", tmp_path / "main"))
    assert line == "[AI Team OS] 已拦截这条 git add：含敏感文件 .env，命令未执行" and explanation.startswith("[OS")
    line, explanation = _refusal(_answer(f'git worktree remove --force "{worktree}"', tmp_path / "main"))
    assert "有未保存的工作，删了找不回，命令未执行" in line
    assert "Codex 不要执行" in explanation and "Claude" not in explanation
    assert _answer("git add README.md", tmp_path / "main") == {}
    assert _answer(f'git -C "{worktree}" status', tmp_path / "main") == {}


@pytest.mark.parametrize("command", ["rm -rf *", "git push origin main --force", 'git commit -m "$(cat x)"'])
def test_what_comes_with_a_command_that_may_run_stays_unsaid(home, repo, windows, command):
    """Claude Code's model hears a reminder about the first two, and of the branch switched under the session."""
    root = _git(repo, "rev-parse", "--show-toplevel")
    _store_file(home).write_text(json.dumps({"claims": {root: {
        ONE: {"branch": "earlier", "ts": time.time(), "host": None, "agent": "", "harness": "codex"}}}}))
    assert _answer(command, repo) == {}


def test_a_refusal_is_in_the_sessions_language_and_recorded_once(home, repo):
    session_facts.save(os_data_dir(), None, ONE, SessionFacts(language="en"))
    first, again = _answer("git add config/.env", repo), _answer("git add config/.env", repo)
    assert first == again
    assert _refusal(first)[0] == (
        "[AI Team OS] Blocked this git add: it includes a sensitive file (config/.env). The command did not run")
    [record] = [json.loads(line) for line in user_notice.records_path("codex").read_text().splitlines()]
    assert (record["catalog_id"], record["session_id"], record["displayed"]) == ("blocked_secret_add", ONE, True)
    assert not user_notice.records_path("cc").exists()


def test_what_codex_refuses_with_is_codexs_to_hear_in_the_catalog():
    entries = [entry for entry in CATALOG.values() if entry.id.startswith("blocked_") and "codex" in entry.hosts]
    assert {entry.id for entry in entries} == {"blocked_secret_add", "blocked_teardown", "blocked_foreign_branch"}


@pytest.mark.parametrize("broken", ["hangs", "fails"])
def test_a_refusal_without_its_line_still_gives_codex_a_reason(home, repo, monkeypatch, broken):
    """Without one Codex runs the command."""
    release = threading.Event()

    def render(*_args, **_kwargs):
        if broken == "hangs":
            release.wait(60)
        raise OSError("notice log")

    monkeypatch.setattr(tool_refusal, "notice", render)
    monkeypatch.setattr(tool_refusal, "_NOTICE_S", 0.05)
    try:
        line, explanation = _refusal(_answer("git add .env", repo))
    finally:
        release.set()
    assert line == codex_hook_adapter._WITHOUT_ITS_LINE and user_notice.valid_line(line) == ""
    assert ".env" in explanation


# ---------------------------------------------------------------------------
# When nothing is judged
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("user_agent, judged", [
    ("codex-mcp-client/0.166.0", True), ("codex-mcp-client/0.166.1-alpha.2", True), ("codex-mcp-client/1.0.0", True),
    ("codex-mcp-client/0.180.0 (extra)", True),
    ("codex-mcp-client/0.165.0", False), ("codex-mcp-client/0.99.9", False),
    ("codex-mcp-client/0.166.0-alpha.9", False), ("codex-mcp-client/next", False),
    ("claude-code/2.1.353 (cli)", False), ("", False),
])
def test_only_a_codex_that_tells_where_a_command_runs_is_answered_for(home, repo, caplog, user_agent, judged):
    caplog.set_level("INFO", logger=codex_tool_guard.__name__)
    assert bool(_answer("git add .env", repo, user_agent=user_agent)) is judged
    assert ("not judged" in caplog.text) is not judged


@pytest.mark.parametrize("fields", [
    pytest.param({"tool_name": "apply_patch"}, id="another-tool"), pytest.param({"cwd": ""}, id="no-folder"),
    pytest.param({"tool_input": {}}, id="no-command"), pytest.param({"tool_input": "git add .env"}, id="odd-input"),
])
def test_a_payload_that_lacks_what_a_judgement_needs_lets_the_call_run(home, repo, fields):
    assert _answer("git add .env", repo, **fields) == {}


# ---------------------------------------------------------------------------
# In time
# ---------------------------------------------------------------------------


def test_the_answer_is_on_its_way_before_codex_stops_waiting():
    assert codex_tool_guard.LIMIT.host_s == EVENTS["PreToolUse"].timeout_s
    assert codex_tool_guard.LIMIT.answer_s + tool_refusal.ANSWERED_WITHIN_S + 1 <= codex_tool_guard.LIMIT.host_s


@pytest.mark.parametrize("command, refused", [("git branch -D topic", True), (COMMIT, False)])
def test_a_judgement_that_hangs_refuses_a_teardown_and_nothing_else(home, repo, monkeypatch, command, refused):
    release = threading.Event()
    monkeypatch.setattr(Look, "git", lambda *_args, **_kwargs: (release.wait(60), (0, ""))[1])
    try:
        answer = _answer(command, repo, limit=Limit(host_s=10, answer_s=0.05))
    finally:
        release.set()
    assert "超时" in _refusal(answer)[0] if refused else answer == {}


async def test_a_refusal_does_not_wait_for_the_record_and_a_call_that_may_run_waits_only_so_long(
        home, repo, monkeypatch):
    release, recorded = asyncio.Event(), []

    async def slow(_self, event: str, payload: dict, *_rest) -> Answer:
        await release.wait()
        recorded.append((event, payload["tool_input"]["command"]))
        return Answer()

    monkeypatch.setattr(CodexTurns, "_answer", slow)
    monkeypatch.setattr(codex_turns, "_RECORD_WAIT_S", 3600.0)  # far past what this test gives a refusal
    turns = CodexTurns(SimpleNamespace(state=SimpleNamespace()))

    def asked(command: str) -> asyncio.Task[str]:
        return asyncio.create_task(turns.answer(
            {"hook_event_name": "PreToolUse", "session_id": ONE, "cwd": str(repo), "tool_name": "Bash",
             "tool_input": {"command": command}}, ONE,
            SimpleNamespace(state=SimpleNamespace(), headers={"user-agent": CODEX})))

    _refusal(json.loads(await asyncio.wait_for(asked("git add .env"), 60)))
    monkeypatch.setattr(codex_turns, "_RECORD_WAIT_S", 0.05)
    assert await asyncio.wait_for(asked("ls"), 60) == "" and recorded == []
    release.set()
    await asyncio.gather(*turns._working)
    assert recorded == [("PreToolUse", "git add .env"), ("PreToolUse", "ls"), ("PostToolUseFailure", "git add .env")]


async def test_a_guard_that_breaks_lets_the_call_run_and_be_recorded(home, repo, monkeypatch, caplog):
    recorded = AsyncMock(return_value=Answer())
    monkeypatch.setattr(CodexTurns, "_answer", recorded)
    monkeypatch.setattr(codex_tool_guard, "judge_command", AsyncMock(side_effect=RuntimeError("defect")))
    said = await CodexTurns(SimpleNamespace(state=SimpleNamespace())).answer(
        {"hook_event_name": "PreToolUse", "session_id": ONE, "cwd": str(repo), "tool_name": "Bash",
         "tool_input": {"command": "git add .env"}}, ONE,
        SimpleNamespace(state=SimpleNamespace(), headers={"user-agent": CODEX}))
    assert said == "" and recorded.await_count == 1 and "tool guard failed" in caplog.text


# ---------------------------------------------------------------------------
# Whose branch it is: the process that is the session's own
# ---------------------------------------------------------------------------


@needs_ps
def test_a_session_in_a_process_of_its_own_holds_the_branch_until_that_exits(home, repo, codex, windows):
    process = codex(ONE)
    assert _answer(COMMIT, repo) == {}
    claim = _claims(home, repo)[ONE]
    assert (claim["branch"], claim["host"]["pid"], claim["harness"]) == ("main", process.pid, "codex")
    line, explanation = _refusal(_answer(COMMIT, repo, OTHER))
    assert line == "[AI Team OS] 已拦截提交：分支 main 正被另一个会话使用，命令未执行"
    assert f"会话 {ONE}认领" in explanation and f"它的 Codex 进程 pid {process.pid} 没有退出" in explanation
    assert f"它的 Codex 进程 pid {process.pid} 没有退出" in _claude_code(home, repo)

    process.kill()
    process.wait(timeout=30)
    assert _claude_code(home, repo) == "" and set(_claims(home, repo)) == {CLAUDE}
    assert windows.looks == 0, "a process of its own says it all"


@needs_ps
def test_a_process_that_cannot_be_looked_at_may_be_shared(home, repo, codex, windows, monkeypatch):
    codex(ONE)
    monkeypatch.setattr(psutil, "Process", Mock(side_effect=psutil.AccessDenied()))
    assert _answer(COMMIT, repo) == {} and _claims(home, repo)[ONE]["host"] is None


@needs_ps
def test_a_claude_code_session_holds_its_branch_against_codex(home, repo, hosts, windows):
    host = hosts(home, CLAUDE)
    assert _claude_code(home, repo) == ""
    assert "harness" not in _claims(home, repo)[CLAUDE], "as they have always been written"
    explanation = _refusal(_answer(COMMIT, repo))[1]
    assert f"会话 {CLAUDE}认领" in explanation and f"它的 Claude Code 进程 pid {host.pid} 没有退出" in explanation
    host.exit()
    assert _answer(COMMIT, repo) == {} and set(_claims(home, repo)) == {ONE}


@pytest.mark.parametrize("command", [COMMIT, "git add .env"])
def test_a_sub_agent_acts_in_its_sessions_name(home, repo, windows, command):
    """A review too: Codex gives both the session's id and a thread of their own."""
    windows.open = [ONE]
    assert _answer(COMMIT, repo) == {}
    assert bool(_answer(command, repo, thread=CHILD)) is (command != COMMIT)
    assert set(_claims(home, repo)) == {ONE}


def test_a_claim_a_sub_agent_made_names_it(home, repo, windows):
    windows.open = [ONE]
    assert _answer(COMMIT, repo, thread=CHILD) == {} == _answer(COMMIT, repo)
    assert f"会话 {ONE}（子 agent {CHILD}）" in _refusal(_answer(COMMIT, repo, OTHER))[1]


# ---------------------------------------------------------------------------
# Whose branch it is: a session in a process it shares goes by its window
# ---------------------------------------------------------------------------


@needs_ps
def test_an_open_window_holds_the_branch_against_both_hosts(home, repo, codex, windows):
    codex(ONE, OTHER, shared=True)
    windows.open = [ONE, OTHER]
    assert _answer(COMMIT, repo) == {}
    assert _claims(home, repo)[ONE]["host"] is None, "the process outlives the session's window"
    for explanation in (_refusal(_answer(COMMIT, repo, OTHER))[1], _claude_code(home, repo)):
        assert f"会话 {ONE}认领" in explanation and "它的 Codex 窗口还开着，关掉那个窗口就能" in explanation
        assert "小时内" not in explanation and "认领有效到" not in explanation and " release " not in explanation
    assert set(_claims(home, repo)) == {ONE}


@needs_ps
def test_a_session_that_went_on_in_a_shared_process_goes_by_its_window_from_then_on(home, repo, codex, windows):
    """Begun in a terminal of its own, taken up again in the app: its first process is gone, the session is not."""
    first = codex(ONE)
    assert _answer(COMMIT, repo) == {}
    first.kill()
    first.wait(timeout=30)
    codex(ONE, OTHER, shared=True)
    windows.open = [ONE, OTHER]
    assert _answer(COMMIT, repo) == {}
    assert "它的 Codex 窗口还开着" in _refusal(_answer(COMMIT, repo, OTHER))[1]
    assert set(_claims(home, repo)) == {ONE}


@needs_ps
@pytest.mark.parametrize("seen", ["closed", "not-to-be-told"])
@pytest.mark.parametrize("next_one", ["codex", "claude-code"])
def test_a_window_not_seen_open_leaves_the_branch_to_the_next_session(home, repo, codex, windows, seen, next_one):
    """Commit, close the window, open another session: nobody is asked to release anything."""
    codex(ONE, OTHER, shared=True)
    windows.open = [ONE]
    assert _answer(COMMIT, repo) == {}
    windows.open, windows.complete = [], seen == "closed"
    if next_one == "codex":
        assert _answer(COMMIT, repo, OTHER) == {}
        assert set(_claims(home, repo)) == {OTHER}
    else:
        advice = _pre(home, repo, CLAUDE, COMMIT)["hookSpecificOutput"]
        assert "permissionDecision" not in advice and "没看到它的 Codex 窗口还开着" in advice["additionalContext"]
        assert set(_claims(home, repo)) == {CLAUDE}


def test_windows_are_looked_at_only_for_a_claim_in_the_way(home, repo, windows):
    windows.open = [ONE]
    assert _answer(COMMIT, repo) == {} == _answer(COMMIT, repo)
    _git(repo, "switch", "-q", "-c", "topic")
    assert _answer(COMMIT, repo, OTHER) == {} and _answer("git add .env", repo, OTHER)
    assert windows.looks == 0
    _git(repo, "switch", "-q", "main")
    assert _answer(COMMIT, repo, OTHER) and windows.looks == 1


def test_one_command_looks_at_a_sessions_window_once(home, repo, windows, tmp_path):
    elsewhere = _new_repo(tmp_path / "elsewhere")
    both = f'{COMMIT} && git -C "{elsewhere}" commit -q --allow-empty -m x'
    assert _answer(both, repo) == {} == _answer(both, repo, OTHER)
    assert set(_claims(home, repo)) == {OTHER} == set(_claims(home, elsewhere)) and windows.looks == 1


@pytest.mark.parametrize("trouble", ["hangs", "fails"])
def test_a_look_at_the_windows_that_comes_to_nothing_is_a_window_not_seen(home, repo, windows, monkeypatch, trouble):
    windows.open = [ONE]
    assert _answer(COMMIT, repo) == {}
    release, look = threading.Event(), codex_windows.discover

    def troubled(**kwargs):
        if trouble == "fails":
            raise OSError("no process list")
        release.wait(5)
        return look(**kwargs)  # too late: it would say the window is open

    monkeypatch.setattr(codex_windows, "discover", troubled)
    monkeypatch.setattr(bc, "_WINDOW_S", 0.05 if trouble == "hangs" else 30)
    try:
        assert _answer(COMMIT, repo, OTHER) == {}
    finally:
        release.set()
    assert set(_claims(home, repo)) == {OTHER}


@pytest.fixture
def held_by_window(monkeypatch, tmp_path) -> list[tuple[str, str]]:
    """The one branch there is, claimed by a session that goes by its window."""
    monkeypatch.setenv("AITEAM_DATA_DIR", str(tmp_path))
    claim = {"branch": "main", "ts": time.time(), "host": None, "agent": "", "harness": "codex"}
    (tmp_path / "branch-claims.json").write_text(json.dumps({"claims": {"/r": {ONE: claim}}}))
    return [("/r", "main")]


def test_a_look_at_the_windows_leaves_time_to_record_the_claim(monkeypatch, held_by_window):
    """Half of what is left, however little: a commit that takes over must still get its claim written."""
    monkeypatch.setattr(bc, "_WINDOW_S", 1000)
    given: list[float] = []
    committer = bc.Committer(OTHER, window_open=lambda _session, seconds: bool(given.append(seconds)))
    assert not bc.check(committer, held_by_window, deadline=time.monotonic() + 60)["block"]
    assert 0 < given[0] <= 30


def test_nobody_looks_at_the_windows_with_no_time_left(held_by_window):
    look = Mock(return_value=True)
    verdict = bc.check(bc.Committer(OTHER, window_open=look), held_by_window, deadline=time.monotonic() - 1)
    assert not verdict["block"] and verdict["unfinished"] and not look.called


def test_the_release_command_has_nothing_to_do_with_a_claim_that_goes_by_its_window(home, repo, windows):
    windows.open = [ONE]
    assert _answer(COMMIT, repo) == {}
    root, before = _git(repo, "rev-parse", "--show-toplevel"), _store(home)
    refused = _cli(home, "release", "--checkout", root, "--branch", "main", "--owner", ONE)
    assert refused.returncode == 1 and "只在它的 Codex 窗口开着时有效" in refused.stderr
    assert _store(home) == before and ONE in _cli(home, "list").stdout


def test_an_old_claim_that_goes_by_its_window_is_dropped_unasked(home, repo, windows, tmp_path):
    windows.open = [ONE]
    assert _answer(COMMIT, repo) == {}
    store = _store(home)
    store["claims"][_git(repo, "rev-parse", "--show-toplevel")][ONE]["ts"] -= bc.PRUNE_TTL + 1
    _store_file(home).write_text(json.dumps(store))
    assert _answer(COMMIT, _new_repo(tmp_path / "elsewhere"), OTHER) == {}
    assert _claims(home, repo) == {} and windows.looks == 0
