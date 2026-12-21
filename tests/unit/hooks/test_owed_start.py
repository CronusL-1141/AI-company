"""A session start that could not reach the API is owed to the next prompt (Claude Code side).

On a cold boot the start hook runs about 4s before the MCP server has brought
the API up (2026-09-29: four restored sessions all said "service not running"
and never got their briefing or direction memories). The start now says the
service is starting (E24), and its first write already put it on the session
record as owed (docs/session-brief-slim-design.md §10.3); the first prompt that
reaches the API shows what that start would have shown, built by the same code; a
prompt that still cannot reach it stays quiet during the starting grace and
says E01 after it. /clear and compaction keep E01 when no verified API
listener remains; a live listener gets bounded grace (test_slow_resume.py).
A ledger or a brief that keeps failing costs a line (E34, E35) and puts the brief
on hold for a while; it is never dropped.

Real hook scripts in subprocesses (plugin/hooks), an isolated HOME, and a fake
API that validates the production request model.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import threading
import time
from pathlib import Path

import pytest
from testlib import host_stdin

from ._notice_fakes import (
    PLUGIN_HOOKS,
    REFUSAL_IS_SLOW,
    FakeApi,
    age_owed_starts,
    hook_env,
    local_records,
    output,
    owed_starts,
    run_hook,
    session_records,
)

STARTING_ZH = "[AI Team OS] OS 服务正在启动（MCP 会自动拉起，通常几秒）"
E01_ZH = ("[AI Team OS] \x1b[33m服务未启动，任务墙与记忆暂不可用。重启 Claude Code，"
          "或对 Claude 说「重启 OS 服务」\x1b[39m")
LINE = "[AI Team OS] \x1b[33m有 2 项等你决定，最新：测试。对 Claude 说「列出待决事项」\x1b[39m"
MEMORY = "OWED-START-DIRECTION-MEMORY"
# The brief's first line in a project whose resolve gives no name.
BRIEF = "[AI Team OS] 协议：有可交接进展用 task_memo_add 回写任务"
COUNTS = "=== 任务墙：未关 3 条（明细、最近动静与最优先 5 条用 task_list_project） ===\n  进行中 1"
E34_ZH = "[AI Team OS] OS 提示暂时取不到，会在后续消息里补发"
E35_ZH = "[AI Team OS] 方向记忆等启动简报内容暂时没送到，会在后续消息里继续补发"


@pytest.fixture()
def home(tmp_path) -> Path:
    path = tmp_path / "home"
    (path / ".claude").mkdir(parents=True)
    return path


def _serve_briefing(api: FakeApi, home: Path) -> None:
    """A registered project with one direction memory."""
    api.routes.update({
        ("POST", "/api/context/resolve"): lambda _: (200, {"project_id": "p1", "project": {"id": "p1"}}),
        ("GET", "/api/projects/p1/task-wall/digest"): lambda _: (200, {"counts_text": COUNTS}),
        ("GET", "/api/memories"): lambda _: (200, {"data": [{"kind": "constraint", "content": MEMORY}]}),
    })
    api.pending = [{"language": "zh", "user_text": LINE, "model_text": "NOTE", "delivery_ids": ["d-1"]}]


def _start(home: Path, env: dict, session: str = "s1", source: str = "startup"):
    payload = {"session_id": session, "source": source, "cwd": str(home),
               "transcript_path": str(home / "t.jsonl")}
    result = run_hook("session_bootstrap.py", payload, env, cwd=home)
    assert result.returncode == 0, result.stderr
    return output(result.stdout)


def _prompt(home: Path, env: dict, session: str = "s1"):
    payload = {"session_id": session, "cwd": str(home), "prompt": "hi", "transcript_path": str(home / "t.jsonl")}
    started = time.monotonic()
    result = run_hook("channel_unread.py", payload, env, "leader-cc", cwd=home)
    assert result.returncode == 0, result.stderr
    return output(result.stdout), time.monotonic() - started


def _context(document: dict) -> str:
    return document.get("hookSpecificOutput", {}).get("additionalContext", "")


def _prompt_hook_timeout() -> float:
    """The timeout Claude Code kills the prompt hook at, as registered in hooks.json."""
    hooks = json.loads((PLUGIN_HOOKS / "hooks.json").read_text(encoding="utf-8"))["hooks"]
    (timeout,) = [hook["timeout"] for group in hooks["UserPromptSubmit"] for hook in group["hooks"]
                  if "channel_unread.py" in hook["command"]]
    return float(timeout)


def test_cold_start_says_starting_and_the_first_prompt_brings_the_same_start(home):
    down = hook_env(home)
    start = _start(home, down)
    assert start["systemMessage"] == STARTING_ZH, "a status line, not the action line E01"
    assert "不要马上调用 os_restart_api" in _context(start) and "服务未启动" not in _context(start)
    assert len(owed_starts(home)) == 1

    with FakeApi() as api:
        _serve_briefing(api, home)
        warm = _start(home, hook_env(home, api.url), session="warm")
        assert BRIEF in _context(warm) and MEMORY in _context(warm)
        header, _ = _context(warm).split("\n\n", 1)
        assert header.startswith(BRIEF)
        assert all(tool in header for tool in ("task_memo_add", "report_save", "task_list_project", "/os-help"))
        assert len(owed_starts(home)) == 1, "a reachable start owes nothing"

        prompt, elapsed = _prompt(home, hook_env(home, api.url))
        assert prompt == {
            "systemMessage": warm["systemMessage"],
            "hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": _context(warm)},
        }, "what the start would have shown, built by the same code"
        assert elapsed < _prompt_hook_timeout()
        start_fetch = api.pending_bodies()[-1]
        assert (start_fetch["event"], start_fetch["source"], start_fetch["session_id"]) == (
            "SessionStart", "startup", "s1")
        assert not owed_starts(home)

        again, _ = _prompt(home, hook_env(home, api.url))
        assert api.pending_bodies()[-1]["event"] == "UserPromptSubmit"
        assert BRIEF not in _context(again), "delivered once"
    (record,) = [r for r in local_records(home) if r["kind"] == "local_notice"]
    assert (record["catalog_id"], record["event"]) == ("api_starting", "SessionStart:startup")


@REFUSAL_IS_SLOW
def test_a_prompt_while_still_down_waits_out_the_grace_then_says_e01(home):
    down = hook_env(home)
    assert _start(home, down)["systemMessage"] == STARTING_ZH
    assert _prompt(home, down)[0] == {}, "the start said it is starting: not down yet"
    assert len(owed_starts(home)) == 1

    age_owed_starts(home)
    late, _ = _prompt(home, down)
    assert late["systemMessage"] == E01_ZH
    assert "os_restart_api" in _context(late)
    assert _prompt(home, down)[0] == {}, "E01 once per session"
    assert len(owed_starts(home)) == 1, "still owed: the briefing has not been delivered"

    with FakeApi() as api:
        _serve_briefing(api, home)
        recovered, _ = _prompt(home, hook_env(home, api.url))
        assert BRIEF in _context(recovered) and MEMORY in _context(recovered)
    assert not owed_starts(home)


def test_a_start_that_reaches_the_api_is_unchanged_and_owes_nothing(home):
    with FakeApi() as api:
        _serve_briefing(api, home)
        env = hook_env(home, api.url)
        start = _start(home, env)
        assert start["systemMessage"] == LINE
        assert _context(start).startswith(BRIEF)
        assert MEMORY in _context(start) and _context(start).endswith("\nNOTE")
        assert not owed_starts(home)
        prompt, _ = _prompt(home, env)
        assert prompt == {"systemMessage": LINE,
                          "hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "NOTE"}}
        assert [body["event"] for body in api.pending_bodies()] == ["SessionStart", "UserPromptSubmit"]


@REFUSAL_IS_SLOW
@pytest.mark.parametrize("source", ["clear", "compact"])
def test_clear_or_compaction_without_api_says_e01_and_owes_its_start(home, source):
    """Inside a running Claude Code nothing is starting the API: E01 at once, no grace."""
    down = hook_env(home)
    start = _start(home, down, source=source)
    assert start["systemMessage"] == E01_ZH
    assert _context(start).startswith("AI Team OS 尝试向用户显示以下提示"), "clear and compact: unreliable"
    repeated, _ = _prompt(home, down)
    assert repeated["systemMessage"] == E01_ZH, "an unreliable start line is repeated once"
    assert _prompt(home, down)[0] == {}

    with FakeApi() as api:
        _serve_briefing(api, home)
        prompt, _ = _prompt(home, hook_env(home, api.url))
        context = _context(prompt)
        assert BRIEF in context and MEMORY in context and COUNTS.split("\n")[0] in context
        assert api.pending_bodies()[-1]["source"] == source
        assert "/api/hooks/compact-checkpoint" not in api.paths(), "the checkpoint is gone"
    assert not owed_starts(home)


def test_a_later_start_settles_an_owed_one_of_no_higher_rank(home):
    """An owed resume is settled by a /clear that reaches the API: clear's notices include resume's."""
    _start(home, hook_env(home), source="resume")
    with FakeApi() as api:
        _serve_briefing(api, home)
        env = hook_env(home, api.url)
        cleared = _start(home, env, source="clear")
        assert BRIEF in _context(cleared)
        assert not owed_starts(home)
        prompt, _ = _prompt(home, env)
        assert BRIEF not in _context(prompt), "not a second time"
        assert api.pending_bodies()[-1]["event"] == "UserPromptSubmit"


def test_an_owed_startup_outranks_a_later_clear(home):
    """A /clear does not settle an owed startup (startup-only notices); the prompt brings it, nothing more."""
    assert _start(home, hook_env(home))["systemMessage"] == STARTING_ZH
    with FakeApi() as api:
        _serve_briefing(api, home)
        env = hook_env(home, api.url)
        cleared = _start(home, env, source="clear")
        assert BRIEF in _context(cleared)
        assert [start["source"] for start in owed_starts(home)] == ["startup"]
        prompt, _ = _prompt(home, env)
        body = api.pending_bodies()[-1]
        assert (body["event"], body["source"]) == ("SessionStart", "startup")
        assert BRIEF not in _context(prompt), "the context already holds the brief"
        assert sys.modules["user_notice"].OWED_NOTHING_NEW in _context(prompt)
    assert not owed_starts(home)


def _slow(routes: dict, seconds: float) -> None:
    for key, handler in list(routes.items()):
        routes[key] = lambda body, handler=handler: (time.sleep(seconds), handler(body))[1]


def test_a_failing_brief_says_e35_at_the_second_prompt_then_waits(home):
    """The start's notices go at the first prompt; the brief, failing, costs a line and a hold, never a drop.

    The project cannot be placed (resolve answers 503): the first prompt brings the
    start's notices and stays quiet about the brief (a first failure is silent); the
    second says E35 and puts the brief on hold; prompts on hold are ordinary ones.
    """
    notice = sys.modules["user_notice"]
    assert _start(home, hook_env(home))["systemMessage"] == STARTING_ZH
    mention = "[AI Team OS] reviewer 在 project:p1 点名你（1 条新消息），已交给 Claude 处理"
    with FakeApi() as api:
        _serve_briefing(api, home)
        api.routes[("POST", "/api/context/resolve")] = lambda _: (503, {"detail": "busy"})
        api.pending = [{"language": "zh", "user_text": LINE, "model_text": "NOTE", "delivery_ids": ["d-1"]},
                       {"language": "zh", "user_text": "", "model_text": "", "delivery_ids": []},
                       {"language": "zh", "user_text": mention, "model_text": "MENTION",
                        "delivery_ids": ["d-mention"]}]
        env = hook_env(home, api.url)
        first, _ = _prompt(home, env)
        assert first["systemMessage"] == LINE and BRIEF not in _context(first), "the start's notices go now"
        assert api.pending_bodies()[-1]["event"] == "SessionStart"
        (record,) = session_records(home)
        assert record["start"] is None and record["project"] is None and record["misses"]["brief"] == 1

        second, _ = _prompt(home, env)
        assert second["systemMessage"] == E35_ZH and "memory_search" in _context(second)
        (record,) = session_records(home)
        assert record["misses"]["brief"] == 2 and record["hold_until"] > time.time() + 100

        resolves = api.paths().count("/api/context/resolve")
        third, elapsed = _prompt(home, env)
        assert third["systemMessage"] == mention, "on hold: an ordinary prompt with its own lines"
        assert api.paths().count("/api/context/resolve") == resolves, "the brief is not asked for on hold"
        assert elapsed < 1.5

        held = json.loads(next((home / ".aiteam" / "brief-state").glob("cc.*.json")).read_text())
        held["hold_until"] = time.time() - 1
        next((home / ".aiteam" / "brief-state").glob("cc.*.json")).write_text(json.dumps(held))
        api.routes[("POST", "/api/context/resolve")] = lambda _: (200, {"project_id": "p1"})
        recovered, _ = _prompt(home, env)
        assert BRIEF in _context(recovered) and MEMORY in _context(recovered)
        (record,) = session_records(home)
        assert record["project"] == "p1" and record["misses"]["brief"] == 0 and record["hold_until"] is None
    assert [r["catalog_id"] for r in local_records(home) if r["kind"] == "local_notice"].count(
        "context_delayed") == 1, "once per session"
    assert notice.BRIEF_HOLD_S == 120.0


def test_a_failing_ledger_says_e34_at_the_second_failure(home):
    """A ledger that answers 503 twice: silent once, E34 the second time, once per session."""
    with FakeApi() as api:
        _serve_briefing(api, home)
        env = hook_env(home, api.url)
        _start(home, env)
        api.pending_status = 503
        assert "systemMessage" not in _prompt(home, env)[0]
        second, _ = _prompt(home, env)
        assert second["systemMessage"] == E34_ZH and "os_health_check" in _context(second)
        assert "systemMessage" not in _prompt(home, env)[0], "said once per session"
        (record,) = session_records(home)
        assert record["misses"]["ledger"] == 3
        api.pending_status = 200
        _prompt(home, env)
        (record,) = session_records(home)
        assert record["misses"]["ledger"] == 0


def test_a_slow_drip_api_ends_the_prompt_by_its_deadline(home, production_limits):
    """Every request of the prompt ends by 3.5s, a slow drip included; the hook is done well within 5s."""
    assert _start(home, hook_env(home))["systemMessage"] == STARTING_ZH
    with FakeApi() as api:
        _serve_briefing(api, home)
        _slow(api.routes, 4.5)
        api.pending_delays = {"SessionStart": 4.5}
        late, elapsed = _prompt(home, hook_env(home, api.url))
        assert elapsed < 4.5, f"{elapsed:.2f}s"
        assert BRIEF not in _context(late)
        (record,) = session_records(home)
        assert record["start"] is not None and record["misses"] == {"ledger": 1, "brief": 1}


def test_the_briefing_is_owed_per_session(home):
    down = hook_env(home)
    _start(home, down, session="a")
    _start(home, down, session="b")
    assert len(owed_starts(home)) == 2
    with FakeApi() as api:
        _serve_briefing(api, home)
        prompt, _ = _prompt(home, hook_env(home, api.url), session="a")
        assert BRIEF in _context(prompt)
    assert len(owed_starts(home)) == 1, "session b still waits for its own prompt"


def _load(name: str, module_name: str):
    spec = importlib.util.spec_from_file_location(module_name, PLUGIN_HOOKS / name)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_briefing_that_runs_out_of_time_waits_for_the_next_prompt(monkeypatch, capsys):
    """The hook keeps its own deadline: the notices go now, the briefing at the next prompt."""
    for inherited in ("AITEAM_UNREAD_AUDIT_PATH", "XDG_STATE_HOME"):
        monkeypatch.delenv(inherited, raising=False)  # the audit goes under the test HOME
    notice = sys.modules["user_notice"]
    start = _load("session_bootstrap.py", "session_bootstrap")
    monkeypatch.setitem(sys.modules, "session_bootstrap", start)
    hook = _load("channel_unread.py", "channel_unread_owed_test")
    monkeypatch.setattr(hook, "_OWED_DEADLINE_SECS", 0.2)
    monkeypatch.setattr(notice, "fetch_pending", lambda *a, **k: notice.Pending("zh", LINE, "NOTE", ["d-1"]))
    notice.begin_start("cc", "slow", "startup")
    payload = json.dumps({"session_id": "slow", "cwd": "/tmp"})

    def run() -> dict:
        monkeypatch.setattr(notice, "_WROTE_DOCUMENT", False)
        monkeypatch.setattr(hook.sys, "argv", ["channel_unread.py", "leader-cc"])
        monkeypatch.setattr(hook.sys, "stdin", host_stdin(payload))
        hook.main()
        return output(capsys.readouterr().out)

    place = start._Place("/tmp", "p1", "", False)
    monkeypatch.setattr(start, "fetch_memories", lambda notice, place: (["MEMORY-SECTION", ""], notice.FETCHED))
    monkeypatch.setattr(start, "fetch_counts", lambda notice, place: {"counts_text": COUNTS})
    # A locate still running at the deadline. Released and joined before the stubs are undone,
    # so the abandoned fetch never reaches a real fetch_memories or fetch_counts.
    gate, abandoned = threading.Event(), []

    def slow_locate(notice, cwd):
        abandoned.append(threading.current_thread())
        gate.wait(10)
        return None, notice.ERROR

    monkeypatch.setattr(start, "locate", slow_locate)
    late = run()
    gate.set()
    abandoned[0].join(10)
    assert not abandoned[0].is_alive()
    assert late == {"systemMessage": LINE,
                    "hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "NOTE"}}
    record = notice._read_record("cc", "slow")
    assert record.start is None and record.project is None and record.brief_misses == 1, "the brief is still owed"

    monkeypatch.setattr(start, "locate", lambda notice, cwd: (place, notice.FETCHED))
    context = _context(run())
    assert context.startswith(BRIEF) and "MEMORY-SECTION" in context and context.endswith("NOTE")
    record = notice._read_record("cc", "slow")
    assert record.project == "p1" and record.memories is not None
