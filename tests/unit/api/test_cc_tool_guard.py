"""POST /api/hooks/cc for a tool about to run: the answer the hook process gave, in time, whatever else is going on."""

from __future__ import annotations

import asyncio
import json
import re
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from testlib import use_home

from aiteam.api import cc_tool_guard, middleware, tool_refusal
from aiteam.api.routes import hooks as routes
from aiteam.hooks import hook_core, http_hooks, workflow_reminder
from aiteam.services.tool_guard import dispatch, look, teardown_guard
from aiteam.services.tool_guard.look import DID_NOT_RUN, Look
from aiteam.services.tool_guard.verdicts import Limit
from tests.unit.api.test_hook_receipts import _pre, env  # noqa: F401 - the fixture
from tests.unit.tool_guard._guard_cases import CASES, SEEDS, Stage
from tests.unit.tool_guard._guarding import hook_output
from tests.unit.tool_guard._repos import build_worktree_scenario, commit_file, init_repo

RECORDED = json.loads((Path(__file__).resolve().parents[2] / "fixtures" / "cc-hooks" / "guard-answers.json")
                      .read_text(encoding="utf-8"))["cases"]
ENTRIES = [http_hooks.PATH, workflow_reminder.PATH]


@pytest.fixture
def stage(tmp_path, monkeypatch, request) -> Stage:
    """The home folder of a test's sessions, which is also the service's own."""
    root = tmp_path / getattr(request, "param", "case")
    root.mkdir()
    use_home(monkeypatch, root / "home")
    monkeypatch.setenv("LC_ALL", "zh_CN.UTF-8")
    monkeypatch.setitem(sys.modules, "hook_core", hook_core)  # as the service has it (cc_config_scope)
    monkeypatch.setattr(cc_tool_guard, "_said_already", dispatch.SaidAlready())  # a service just started
    return Stage(root)


def _as_the_process_said(answer: dict) -> dict:
    """The one difference meant: the release command is a module of the service now, not a hook file."""
    text = json.dumps(answer, ensure_ascii=False).replace(sys.executable, "<python>")
    return json.loads(re.sub(r"<python> -P -m aiteam\.services\.tool_guard\.branch_claim",
                             "<python> <hooks>/branch_claim.py", text))


def _refused(answer: dict) -> bool:
    return answer.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"


@pytest.mark.parametrize("path", ENTRIES, ids=["posted", "handed-on"])
@pytest.mark.parametrize("stage", list(CASES), indirect=True, ids=list(CASES))
async def test_every_answer_is_the_one_the_process_gave(env, stage, path):  # noqa: F811
    """The same decision, texts, claims and notice records, from both entries."""
    name = stage.root.name
    payloads = CASES[name](stage)
    async with await env.client() as client:
        if name in SEEDS:
            await SEEDS[name](env.repo, stage)
        answers = [(await client.post(path, json=payload)).json() for payload in payloads]
    recorded = dict(RECORDED[name])
    assert [_as_the_process_said(stage.settled(answer)) for answer in answers] == recorded.pop("answers")
    assert stage.left_behind() == recorded


def test_the_recording_has_every_case():
    assert set(RECORDED) == set(CASES)
    refusals = [answer for case in RECORDED.values() for answer in case["answers"] if _refused(answer)]
    assert len(refusals) >= 12


async def test_a_refusal_says_why_every_time_and_is_recorded_once(stage):
    """The user's line comes with every refusal; the Dashboard gets one record per session and object."""
    init_repo(stage.main)
    first, again = [await hook_output(stage.bash("git add config/.env")) for _ in range(2)]
    assert _refused(first) and again == first
    assert [notice["catalog_id"] for notice in stage.left_behind()["notices"]] == ["blocked_secret_add"]


@pytest.mark.parametrize("tool, given", [
    ("Read", {"file_path": "/work/.env"}), ("SendMessage", {"to": "leader", "message": "git worktree remove wt"}),
    ("TeamCreate", {"team_name": "t"}), ("mcp__ai-team-os__meeting_create", {"topic": "t"}),
    ("mcp__ai-team-os__task_status", {"status": "completed"}), ("Bash", {}), ("Bash", "git add .env"), ("", None),
])
async def test_nothing_is_said_about_any_other_call(stage, tool, given):
    """Every tool call comes here now; the process was only started for the five it has something to say about."""
    payload = {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": given}
    assert await hook_output(payload) == {}


async def test_a_dispatch_does_not_wait_for_a_wall_that_does_not_answer(stage, monkeypatch):
    release = asyncio.Event()

    async def stalled(_scope, _receive, _send):
        await release.wait()

    monkeypatch.setattr(cc_tool_guard, "_REMINDER_S", 0.05)
    named = stage.call("Agent", {"prompt": "restyle icons", "description": "d", "name": "dev"})
    assert await asyncio.wait_for(hook_output(named, stalled), 30) == {}
    release.set()


# ── In time ──────────────────────────────────────────────────────────────────

_SOON = Limit(host_s=10, answer_s=0.05)
_TEARDOWN = "git branch -D topic"


@pytest.fixture
def stuck(stage, monkeypatch):
    """Every git probe hangs until the test is over, as on a disk that went away; the ones waiting."""
    init_repo(stage.main)
    release, waiting = threading.Event(), []

    def hang(self, args, cwd, **_kwargs):
        waiting.append(args)
        release.wait(60)
        return 0, ""

    monkeypatch.setattr(Look, "git", hang)
    yield waiting
    release.set()


def test_the_answer_is_on_its_way_before_claude_code_stops_waiting():
    """It runs the tool then: a refusal must be out by that time, for either entry."""
    [registered] = [timeout for event, _matcher, timeout in http_hooks.HTTP_HOOKS if event == cc_tool_guard.EVENT]
    late = tool_refusal.ANSWERED_WITHIN_S
    assert cc_tool_guard.LIMIT.host_s == registered >= cc_tool_guard.LIMIT.answer_s + late + 1
    assert late < workflow_reminder.WAY_BACK_S
    assert workflow_reminder.ANSWER_S + workflow_reminder.WAY_BACK_S <= workflow_reminder.HOST_S - 0.5


async def test_a_teardown_the_service_cannot_finish_judging_is_refused(stage, stuck):
    answer = await hook_output(stage.bash(_TEARDOWN), limit=_SOON)
    assert _refused(answer) and "超时" in answer["hookSpecificOutput"]["additionalContext"]
    assert answer["hookSpecificOutput"]["permissionDecisionReason"].startswith("[AI Team OS]")


@pytest.mark.parametrize("command, says", [
    pytest.param("git commit -m x", "未能完成", id="commit"), pytest.param("ls -la", "", id="ordinary"),
    pytest.param("git commit -m 'git worktree remove notes'", "未能完成", id="commit-that-names-a-teardown"),
])
async def test_no_other_command_is_refused_for_taking_too_long(stage, stuck, command, says):
    answer = await hook_output(stage.bash(command), limit=_SOON)
    assert not _refused(answer)
    assert says in answer.get("hookSpecificOutput", {}).get("additionalContext", "") if says else answer == {}


@pytest.mark.parametrize("broken", ["hangs", "fails"])
async def test_a_refusal_goes_out_without_its_line_when_that_cannot_be_had(stage, monkeypatch, broken):
    release = threading.Event()

    def render(*_args, **_kwargs):
        if broken == "hangs":
            release.wait(60)
        raise OSError("notice log")

    monkeypatch.setattr(tool_refusal, "notice", render)
    monkeypatch.setattr(tool_refusal, "_LAST_NOTICE_S", 0.05)
    try:
        answer = await hook_output(stage.bash("git add .env"), limit=_SOON)
    finally:
        release.set()
    assert _refused(answer) and "permissionDecisionReason" not in answer["hookSpecificOutput"]


async def test_a_guard_that_breaks_refuses_a_teardown_and_nothing_else(stage, monkeypatch):
    def broken(*_args, **_kwargs):
        raise RuntimeError("defect")

    worktree = CASES["removing_a_clean_worktree"](stage)[0]
    monkeypatch.setattr(teardown_guard.Assessment, "worktree", broken)
    monkeypatch.setattr(cc_tool_guard.branch_claim, "check", broken)
    assert _refused(await hook_output(worktree))
    committed = await hook_output(stage.bash("git commit -m x"))
    assert not _refused(committed) and "未能完成" in committed["hookSpecificOutput"]["additionalContext"]


# ── Whatever else is going on ────────────────────────────────────────────────


async def test_judgements_stuck_on_a_hung_disk_hold_nothing_up(env, stage, stuck):  # noqa: F811
    """More of them than the event loop's executor has threads: events, pages and the next judgement go on."""
    async with await env.client() as client:
        hung = [asyncio.create_task(client.post(http_hooks.PATH, json=stage.bash(_TEARDOWN))) for _ in range(48)]
        async with asyncio.timeout(30):
            while len(stuck) < len(hung):
                await asyncio.sleep(0.01)
        others = await asyncio.gather(
            client.post(http_hooks.PATH, json=_pre("toolu_other", "mk-other")), client.get("/api/projects"),
            client.post(http_hooks.PATH, json=stage.bash("git add .env")))
        assert not any(task.done() for task in hung)
        for task in hung:
            task.cancel()
        await asyncio.gather(*hung, return_exceptions=True)
    assert [answer.status_code for answer in others] == [200, 200, 200]
    assert env.handled("mk-other") == 1 and _refused(others[2].json())


@pytest.mark.parametrize("busy", [False, True], ids=["on-record-first", "refused-first"])
async def test_a_refused_call_is_not_left_running(env, stage, monkeypatch, busy):  # noqa: F811
    """No event of Claude Code's ends it: the tool never ran (task 76db7b1f)."""
    payload = stage.bash("git add .env")
    async with await env.client() as client:
        team = await env.repo.create_team("session-a", "coordinate")
        await env.repo.create_agent(team.id, "Leader", "leader", source="hook", session_id=payload["session_id"])
        if busy:
            handle = env.translator.handle_event

            async def late(data):
                if data["hook_event_name"] == "PreToolUse":
                    await asyncio.sleep(0.5)
                return await handle(data)

            monkeypatch.setattr(env.translator, "handle_event", late)
        assert _refused((await client.post(http_hooks.PATH, json=payload)).json())
        await asyncio.gather(*routes._recording)
    assert env.count("SELECT COUNT(*) FROM agent_activities") == 1
    assert env.count("SELECT COUNT(*) FROM agent_activities WHERE status = 'error' AND error LIKE '%.env%'") == 1


async def test_a_busy_database_does_not_hold_up_a_refusal(env, stage, monkeypatch):  # noqa: F811
    """Whatever another call waits. The event is on record once the database has a turn for it."""
    holding, release = asyncio.Event(), asyncio.Event()
    async with await env.client() as client:
        [queue] = [entry for entry in client._transport.app.user_middleware
                   if entry.cls is middleware.SQLiteConcurrencyMiddleware]
        queue.kwargs.update(max_concurrent=1)
        handle = env.translator.handle_event

        async def slow(data):
            holding.set()
            await release.wait()
            return await handle(data)

        monkeypatch.setattr(env.translator, "handle_event", slow)
        busy = asyncio.create_task(client.post("/api/hooks/event", json=_pre("toolu_slow", "mk-slow")))
        await holding.wait()
        monkeypatch.setattr(routes, "_RECORD_WAIT_S", 0.01)
        behind = await client.post(http_hooks.PATH, json=_pre("toolu_behind", "mk-behind"))
        monkeypatch.setattr(routes, "_RECORD_WAIT_S", 3600.0)
        refused = await asyncio.wait_for(client.post(http_hooks.PATH, json=stage.bash("git add .env")), 15)
        assert not busy.done() and env.handled("mk-behind") == 0
        release.set()
        await busy
        await asyncio.gather(*routes._recording)
    assert behind.json() == {} and _refused(refused.json())
    assert env.handled("mk-behind") == 1


# What git took on the machine of the wrongful refusal (task da577917): 12 cores under a load of 67. The
# reading of the managed files was cut short there after 1.45 s; the probes after it never started.
_PROBE_S = {"rev-parse": 0.51, "status": 1.54, "cat-file": 1.6}


@pytest.mark.parametrize("limit, refused", [
    pytest.param(cc_tool_guard.LIMIT, False, id="now"),
    pytest.param(Limit(host_s=5, answer_s=3.5), True, id="the-time-the-process-had"),
])
async def test_a_clean_worktree_can_be_removed_on_an_overloaded_machine(stage, monkeypatch, limit, refused):
    """Each probe takes what it took there, by a clock of its own: the answer is the one of an idle machine."""
    worktree = Path(build_worktree_scenario(stage.root, "clean_landed"))
    commit_file(worktree, ".gitignore", "rendered/\n", "ignore what can be rendered again")
    commit_file(worktree, teardown_guard._MANIFEST, "rendered\n", "and say so")
    (worktree / "rendered").mkdir()
    (worktree / "rendered" / "page.html").write_text("rendered\n")
    payload = stage.bash(f'git worktree remove "{worktree}"')
    idle = await hook_output(payload)
    late, real_git, real_clock = [0.0], Look.git, time.monotonic
    clock = SimpleNamespace(monotonic=lambda: real_clock() + late[0])

    def slow(self, args, cwd, **kwargs):
        takes, left = next(filter(None, map(_PROBE_S.get, args)), 0.6), self.remaining()
        late[0] += min(takes, left)
        return real_git(self, args, cwd, **kwargs) if takes < left else (DID_NOT_RUN, "")

    monkeypatch.setattr(look, "time", clock)
    monkeypatch.setattr(Look, "git", slow)
    answer = await hook_output(payload, limit=limit)
    assert _refused(answer) is refused, answer
    if not refused:
        assert answer == idle != {}
