"""The session start brief: slim for everyone, and never assumed delivered when it was not.

The acceptance cases of docs/session-brief-slim-design.md §6, plus the review
cases behind §9: each guard of a must-deliver section has a case that turns red
without it. The hook scripts run as subprocesses (plugin/hooks), the way Claude
Code runs them, against a fake API whose task-wall digest is the production
builder's payload and whose resolve answer is the production response model.
What a start put in the context is recorded in the isolated HOME's data
directory (brief-state/); the cases read it back from disk, across processes.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from aiteam.api.routes.context import ContextResolveResponse
from aiteam.loop.task_wall_engine import build_task_wall_digest, digest_payload
from aiteam.types import Task, TaskStatus

from ._notice_fakes import PLUGIN_HOOKS, REFUSED_URL, FakeApi, data_dir, hook_env, output, owed_starts, run_hook

PROJECT = "p-slim"
MEMORIES = [
    {"kind": "constraint", "content": "SLIM-MEMORY-ONE 方向层约束必须送达"},
    {"kind": "directive", "content": "SLIM-MEMORY-TWO 完成即汇报"},
]
TEAM = "session-0123abcd"
HINT = "本会话开始派工"
READY = "[AI Team OS] 服务已就绪"
STAMP = r"（\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z）"


def _digest() -> dict:
    """The digest endpoint's JSON, built and rendered by the production code."""
    now = datetime.now(UTC)
    tasks = [
        Task(title="ship the slim brief", status=TaskStatus.RUNNING, created_at=now - timedelta(days=9)),
        Task(title="write the docs", status=TaskStatus.PENDING, created_at=now - timedelta(days=40)),
        Task(title="vendor answer", status=TaskStatus.BLOCKED, created_at=now - timedelta(days=3)),
    ]
    return digest_payload(build_task_wall_digest(PROJECT, tasks, [], now))


class Wall:
    """The fake API of one registered project; its answers may change between hook runs."""

    def __init__(self, api: FakeApi, home: Path) -> None:
        self.api = api
        self.memories = [dict(m) for m in MEMORIES]
        self.memories_status = 200
        self.briefings: object = {"items": [], "total": 0}
        self.project_id = PROJECT
        self.digest = _digest()
        api.routes.update({
            ("GET", "/api/teams"): lambda _: (200, {"data": [{"name": TEAM, "status": "active"}]}),
            ("POST", "/api/context/resolve"): lambda _: (200, ContextResolveResponse(
                project_id=self.project_id, project_name="slim-demo" if self.project_id else "",
                root_path=str(home) if self.project_id else "", created=False).model_dump()),
            ("GET", f"/api/projects/{PROJECT}/task-wall/digest"): lambda _: (200, self.digest),
            ("GET", "/api/memories"): lambda _: (self.memories_status, {"data": self.memories}),
            ("GET", "/api/leader-briefings"): lambda _: (200, self.briefings),
            ("GET", "/api/hooks/compact-checkpoint"): lambda _: (200, {"found": False}),
        })


@pytest.fixture()
def home(tmp_path) -> Path:
    path = tmp_path / "home"
    (path / ".claude").mkdir(parents=True)
    return path


@pytest.fixture()
def wall(home):
    with FakeApi() as api:
        yield Wall(api, home)


def _env(home: Path, wall: Wall | None, **extra: str) -> dict:
    return hook_env(home, wall.api.url if wall else REFUSED_URL, **extra)


def _context(document: dict) -> str:
    return document.get("hookSpecificOutput", {}).get("additionalContext", "")


def _start(home: Path, wall: Wall | None, source: str, session: str = "s1", **extra: str):
    payload = {"session_id": session, "source": source, "cwd": str(home), "hook_event_name": "SessionStart"}
    result = run_hook("session_bootstrap.py", payload, _env(home, wall, **extra), cwd=home)
    assert result.returncode == 0, result.stderr
    return result


def _brief(home: Path, wall: Wall | None, source: str, session: str = "s1", **extra: str) -> str:
    return _context(output(_start(home, wall, source, session, **extra).stdout))


def _prompt(home: Path, wall: Wall | None, session: str = "s1", **extra: str) -> dict:
    payload = {"session_id": session, "cwd": str(home), "prompt": "hi", "hook_event_name": "UserPromptSubmit"}
    result = run_hook("channel_unread.py", payload, _env(home, wall, **extra), "leader-cc", cwd=home)
    assert result.returncode == 0, result.stderr
    return output(result.stdout)


def _pre_compact(home: Path, wall: Wall, session: str = "s1") -> None:
    payload = {"session_id": session, "cwd": str(home), "trigger": "auto", "hook_event_name": "PreCompact"}
    result = run_hook("pre_compact_save.py", payload, _env(home, wall), cwd=home)
    assert result.returncode == 0, result.stderr


def _dispatch_payload(home: Path, session: str = "s1", **extra) -> dict:
    return {"session_id": session, "cwd": str(home), "tool_name": "Agent", "hook_event_name": "PreToolUse",
            "tool_input": {"model": "opus", "description": "d", "prompt": "do it",
                           "subagent_type": "general-purpose"}, **extra}


def _dispatch(home: Path, wall: Wall, session: str = "s1", env: dict | None = None, **extra) -> str:
    result = run_hook("workflow_reminder.py", _dispatch_payload(home, session, **extra),
                      env or _env(home, wall), "PreToolUse", cwd=home)
    assert result.returncode == 0, result.stderr
    return _context(output(result.stdout))


def _closed_stdout(script: str, payload: dict, env: dict, *args: str, cwd: Path) -> int:
    """Run a hook whose stdout is already closed (its output never reaches the host); its exit code."""
    read_end, write_end = os.pipe()
    os.close(read_end)
    try:
        return subprocess.run([sys.executable, str(PLUGIN_HOOKS / script), *args],
                              input=json.dumps(payload).encode(), stdout=write_end, stderr=subprocess.DEVNULL,
                              env=env, cwd=str(cwd), timeout=30).returncode
    finally:
        os.close(write_end)


def _record_path(home: Path, session: str = "s1", config: Path | None = None) -> Path:
    """The brief record of a session: keyed by its config folder and id (a shared data directory)."""
    scope = f"{config or home / '.claude'}\n{session}"
    return data_dir(home) / "brief-state" / f"cc.{hashlib.sha256(scope.encode()).hexdigest()[:24]}.json"


def _record(home: Path, session: str = "s1", config: Path | None = None) -> dict:
    return json.loads(_record_path(home, session, config).read_text(encoding="utf-8"))


def _assert_whole_brief(context: str, wall: Wall) -> None:
    lines = context.split("\n")
    assert lines[0].startswith("[AI Team OS] 项目「slim-demo」。协议："), context[:200]
    for duty in ("task_memo_add", "report_save", "失败 3 次", "战术自己定"):
        assert duty in lines[0], duty
    assert lines[1].startswith("任务墙与团队按需查：task_list_project")
    assert wall.digest["counts_text"] in context, "the server's counts, byte for byte"
    for memory in wall.memories:
        assert memory["content"] in context
    shown = [line for line in lines if line.startswith("  [")]
    assert len(shown) == len(wall.memories), "every direction memory the server returned, no more"


# §6.1 -------------------------------------------------------------------------
def test_startup_brings_protocol_counts_and_memories_only(home, wall):
    context = _brief(home, wall, "startup")
    _assert_whole_brief(context, wall)
    for retired in (TEAM, "团队:", "Leader核心规则", "自动唤醒", "/loop", "待办最优先", "ship the slim brief"):
        assert retired not in context, retired
    assert "/api/teams" not in wall.api.paths(), "the start no longer fetches every team"
    record = _record(home)
    assert (record["v"], record["session_id"], record["project"]) == (1, "s1", PROJECT)
    assert set(record["sections"]) == {"memories", "decisions"} and all(record["sections"].values())


# §6.2 -------------------------------------------------------------------------
def test_resume_with_nothing_new_prints_nothing(home, wall):
    _start(home, wall, "startup")
    resumed = _start(home, wall, "resume")
    assert resumed.stdout == "", resumed.stdout


# §6.3 -------------------------------------------------------------------------
def test_resume_after_a_memory_changed_resends_the_memory_section_whole(home, wall):
    _start(home, wall, "startup")
    wall.memories[1] = {"kind": "directive", "content": "SLIM-MEMORY-TWO-REVISED 改过的一条"}
    first, *rest = _brief(home, wall, "resume").split("\n")
    assert re.fullmatch(r"\[AI Team OS\] 方向记忆自上次注入后有变化，以这一份为准" + STAMP + "：", first), first
    assert rest[0].startswith("=== 方向记忆")
    assert [line for line in rest if line.startswith("  [")] == [
        "  [约束/护栏] SLIM-MEMORY-ONE 方向层约束必须送达", "  [工作方式] SLIM-MEMORY-TWO-REVISED 改过的一条"]
    for absent in ("task_memo_add", "=== 任务墙", "SLIM-MEMORY-TWO 完成即汇报", "待决事项"):
        assert absent not in "\n".join(rest), absent
    assert _start(home, wall, "resume").stdout == "", "the change is recorded once it is out"


def test_the_same_change_twice_never_goes_out_byte_for_byte(home, wall):
    """A -> B -> A -> B: the second B must not equal the first, or the host drops it as a repeat."""
    _start(home, wall, "startup")
    original = [dict(m) for m in wall.memories]
    revised = [original[0], {"kind": "directive", "content": "REVISED-B"}]
    copies = []
    for memories in (revised, original, revised):
        wall.memories = memories
        copies.append(_brief(home, wall, "resume"))
    assert "REVISED-B" in copies[0] and "REVISED-B" in copies[2]
    assert copies[0].split("\n")[1:] == copies[2].split("\n")[1:], "the same section"
    assert copies[0] != copies[2]


# §6.4 -------------------------------------------------------------------------
def test_an_owed_resume_with_nothing_new_closes_with_one_line(home, wall):
    _start(home, wall, "startup")
    down = _start(home, None, "resume")
    assert "OS 服务正在启动" in output(down.stdout)["systemMessage"]
    prompt = _prompt(home, wall)
    context = _context(prompt)
    assert context.startswith(READY) and len(context) <= 40, context
    assert "SLIM-MEMORY-ONE" not in context and "协议" not in context
    assert "systemMessage" not in prompt
    assert not owed_starts(home), "settled once the line was written"


# §6.5 -------------------------------------------------------------------------
def test_compaction_resends_the_whole_brief_and_pre_compact_moves_the_record_on(home, wall):
    _start(home, wall, "startup")
    before = _record(home)
    _assert_whole_brief(_brief(home, wall, "compact"), wall)
    assert _record(home)["gen"] > before["gen"], "the compaction is a new context"
    held = _record(home)
    _pre_compact(home, wall)
    after = _record(home)
    assert after["gen"] > held["gen"] and after["project"] is None and after["sections"] == {}, (
        "the compaction's start may never run: nothing may claim the brief is there")
    _assert_whole_brief(_brief(home, wall, "resume"), wall)


# §6.6 and the review's record checks -----------------------------------------
def _corrupt(path: Path) -> None:
    path.write_text("{not json", encoding="utf-8")


def _rewrite(**changes):
    def damage(path: Path) -> None:
        record = json.loads(path.read_text(encoding="utf-8"))
        record.update(changes)
        path.write_text(json.dumps(record), encoding="utf-8")
    return damage


def _drop_decisions(path: Path) -> None:
    record = json.loads(path.read_text(encoding="utf-8"))
    del record["sections"]["decisions"]
    path.write_text(json.dumps(record), encoding="utf-8")


@pytest.mark.parametrize("damage", [
    pytest.param(_corrupt, id="corrupt"),
    pytest.param(_rewrite(session_id="someone-else"), id="foreign"),
    pytest.param(Path.unlink, id="missing"),
    pytest.param(_rewrite(v=99), id="unknown-version"),
    pytest.param(_rewrite(sections={}), id="no-sections"),
    pytest.param(_drop_decisions, id="section-missing"),
    pytest.param(_rewrite(project="another-project"), id="another-project"),
])
def test_a_resume_without_a_usable_record_sends_the_whole_brief(home, wall, damage):
    _start(home, wall, "startup")
    damage(_record_path(home))
    whole = _brief(home, wall, "resume")
    _assert_whole_brief(whole, wall)
    assert re.search("（本份生成于 " + STAMP[1:-1] + "）$", whole), "a resume's whole brief is new every time"
    assert _record(home)["project"] == PROJECT, "the record is whole again"
    assert _start(home, wall, "resume").stdout == ""


# §6.7 -------------------------------------------------------------------------
def test_the_dispatch_hint_comes_with_the_first_dispatch_of_each_context(home, wall):
    _start(home, wall, "startup")
    first = _dispatch(home, wall)
    assert HINT in first and "/loop" in first and "派出后不空等" in first
    assert HINT not in _dispatch(home, wall)
    _start(home, wall, "resume")
    assert HINT not in _dispatch(home, wall), "a resume keeps the context the hint is in"
    _pre_compact(home, wall)
    _start(home, wall, "compact")
    assert HINT in _dispatch(home, wall), "the compaction took the hint away"
    assert HINT not in _dispatch(home, wall)
    _start(home, wall, "clear")
    assert HINT in _dispatch(home, wall), "/clear starts a new context"


def test_a_subagents_own_dispatch_leaves_the_hint_to_the_session(home, wall):
    _start(home, wall, "startup")
    assert HINT not in _dispatch(home, wall, agent_id="sub-1")
    assert HINT in _dispatch(home, wall)


def test_a_hint_that_never_reached_the_host_is_given_back(home, wall):
    _start(home, wall, "startup")
    _closed_stdout("workflow_reminder.py", _dispatch_payload(home), _env(home, wall), "PreToolUse", cwd=home)
    assert HINT in _dispatch(home, wall)


def test_the_loop_prompt_path_is_cleaned_before_it_is_quoted(home, wall, tmp_path):
    plugin = tmp_path / "plug\u202ein\u200broot"
    (plugin / "loop.md").parent.mkdir(parents=True)
    (plugin / "loop.md").write_text("maintenance", encoding="utf-8")
    env = _env(home, wall, CLAUDE_PLUGIN_ROOT=str(plugin))
    _start(home, wall, "startup")
    hint = _dispatch(home, wall, env=env)
    assert HINT in hint and "/loop（每轮做什么见 " in hint and "loop.md" in hint
    assert "\u202e" not in hint and "\u200b" not in hint


# Guards: fetched, not assumed ----------------------------------------------------
def test_a_start_whose_output_never_reached_the_host_records_nothing(home, wall):
    payload = {"session_id": "s1", "source": "startup", "cwd": str(home), "hook_event_name": "SessionStart"}
    _closed_stdout("session_bootstrap.py", payload, _env(home, wall), cwd=home)
    assert _record(home)["project"] is None, "nothing of the brief is known to be in the context"
    _assert_whole_brief(_brief(home, wall, "resume"), wall)


def test_memories_that_could_not_be_fetched_are_unknown_not_empty(home, wall):
    _start(home, wall, "startup")
    held = _record(home)["sections"]
    wall.memories_status = 500
    assert _start(home, wall, "resume").stdout == "", "nothing is known to have changed: nothing goes out"
    assert _record(home)["sections"] == held
    wall.memories_status = 200
    wall.memories[0] = {"kind": "constraint", "content": "SLIM-MEMORY-ONE-REVISED"}
    assert "SLIM-MEMORY-ONE-REVISED" in _brief(home, wall, "resume")


@pytest.mark.parametrize("broken", ["memories", "decisions"], ids=["memories-500", "decisions-without-items"])
def test_a_start_short_of_a_section_owes_it_to_the_next_prompt(home, wall, broken):
    if broken == "memories":
        wall.memories_status = 500
    else:
        wall.briefings = {"total": 0}  # HTTP 200, but no list to go by
    first = _brief(home, wall, "startup")
    assert first.startswith("[AI Team OS] 项目「slim-demo」。协议：")
    assert ("SLIM-MEMORY-ONE" in first) is (broken != "memories")
    assert "当前没有" not in first
    assert len(owed_starts(home)) == 1
    if broken == "memories":
        wall.memories_status = 200
    else:
        wall.briefings = {"items": [{"title": "PICK-ONE", "urgency": "high", "project_id": PROJECT, "tags": []}],
                          "total": 1}
    context = _context(_prompt(home, wall))
    label = "方向记忆" if broken == "memories" else "待决事项"
    assert re.fullmatch(r"\[AI Team OS\] 补上此前没送到的" + label + STAMP + "：", context.split("\n")[0]), context
    assert ("SLIM-MEMORY-ONE" in context) is (broken == "memories")
    assert ("PICK-ONE" in context) is (broken == "decisions")
    assert "协议" not in context and "以这一份为准" not in context, "only what the start could not bring"
    assert not owed_starts(home)
    assert _start(home, wall, "resume").stdout == ""


def test_an_unreachable_lane_is_not_an_unregistered_directory(home, wall):
    """B1: resolve unanswered (the API's lane is full) means not ready, never "not registered"."""
    wall.api.routes[("POST", "/api/context/resolve")] = lambda _: (503, {"detail": "busy"})
    started = _start(home, wall, "startup")
    assert "OS 服务正在启动" in output(started.stdout)["systemMessage"]
    assert "未注册" not in started.stdout and "project_create" not in started.stdout
    assert len(owed_starts(home)) == 1


def test_clear_and_fork_never_trust_a_record(home, wall, monkeypatch):
    """In process: even a usable record of this very session is no reason to skip the brief of a new context."""
    spec = importlib.util.spec_from_file_location("session_bootstrap_guard_k", PLUGIN_HOOKS / "session_bootstrap.py")
    start = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(start)
    notice = sys.modules["user_notice"]
    monkeypatch.setattr(start, "_user_notice", lambda: notice)
    monkeypatch.setattr(start, "_resolve_place", lambda cwd: start._Place(cwd, PROJECT, "slim-demo", False))
    monkeypatch.setattr(start, "_fetch_direction_memories", lambda **kw: list(MEMORIES))
    monkeypatch.setattr(start, "_api_get", lambda path, timeout=2.0: wall.digest if "digest" in path
                        else {"items": [], "total": 0} if "briefings" in path else None)
    held = start.startup_context({"session_id": "k"}, "startup")
    notice.save_brief_state("cc", "k", **held.record)
    assert start.startup_context({"session_id": "k"}, "resume").text == ""
    for source in ("clear", "fork", "startup", "compact"):
        assert start.startup_context({"session_id": "k"}, source).text.startswith("[AI Team OS] 项目「slim-demo」")
