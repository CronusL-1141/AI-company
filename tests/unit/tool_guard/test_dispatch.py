"""An agent being dispatched: the reminders about the task wall, and that nothing gates a dispatch."""

from __future__ import annotations

import asyncio

import pytest

from aiteam.services.tool_guard import dispatch
from tests.unit.hooks.test_injection_sanitize_e2e import CLEAN, SAMPLES

from ._guarding import advised

_RUNNING = [{"status": "running", "title": "Build API"}]
_WALL = [{"id": "cc33dd44-0002", "status": "pending", "title": "用量平衡功能设计"}]


class _Api:
    """The API's answers to what a dispatch asks, by path; `asked` lists the paths."""

    def __init__(self, team_tasks: list[dict] = _RUNNING, wall: list[dict] = _WALL, project_running: int = 0,
                 down: tuple[str, ...] = ()):
        self.asked: list[str] = []
        self._down = down
        self._answers = {
            "/api/teams": {"data": [{"id": "t1", "status": "active", "project_id": "proj-1"}]},
            "/api/teams/t1/tasks": {"data": team_tasks},
            "/api/projects/proj-1/tasks/running-count": {"count": project_running},
            "/api/projects/proj-1/task-wall": {"wall": {"short": wall}},
        }

    async def __call__(self, path: str, project_id: str) -> dict:
        self.asked.append(path)
        route = path.partition("?")[0]
        if route in self._down:
            raise ConnectionError(route)
        return self._answers[route]


def _reminders(api: _Api, brief: str = "start working", session: str = "lead-1", project_id: str = "proj-1",
               said: dispatch.SaidAlready | None = None) -> list[str]:
    return asyncio.run(dispatch.on_dispatch(
        api, said or dispatch.SaidAlready(), session_id=session, project_id=project_id, brief=brief))


def _off_the_wall(brief: str, wall: list[dict]) -> bool:
    return any("未匹配到任务墙" in line for line in _reminders(_Api(wall=wall), brief))


def test_nothing_running_asks_for_a_task_first():
    assert "task_create" in "".join(_reminders(_Api(team_tasks=[])))


def test_a_running_task_of_the_team_or_of_the_project_itself_is_enough():
    assert not any("无进行中任务" in line for line in _reminders(_Api()))
    assert not any("无进行中任务" in line for line in _reminders(_Api(team_tasks=[], project_running=1)))


_THE_WALL = "/api/projects/proj-1/task-wall"


@pytest.mark.parametrize("down", [("/api/teams", _THE_WALL), ("/api/teams/t1/tasks", _THE_WALL), (_THE_WALL,)])
def test_an_api_that_does_not_answer_is_not_evidence_of_anything(down):
    assert _reminders(_Api(down=down), "restyle the dashboard sidebar icons") == []


def test_chinese_prompt_matching_a_chinese_title_is_quiet():
    """D12: whitespace splitting never matched Chinese text, so this used to nag."""
    wall = [{"id": "aa11bb22-0001", "status": "running", "title": "workflow_reminder 提醒清理与守卫修订"}]
    assert not _off_the_wall("请做 workflow_reminder 的提醒清理，守卫修订按裁定执行。", wall)


def test_chinese_title_without_latin_words_matches():
    assert not _off_the_wall("继续推进用量平衡的功能设计，先读现有方案。", _WALL)


def test_task_id_in_the_brief_matches():
    wall = [{"id": "ee55ff66-1234-5678", "status": "running", "title": "完全不同的标题"}]
    assert not _off_the_wall("task ee55ff66: follow up on the review", wall)


def test_unrelated_work_gets_the_reminder_naming_the_wall():
    said = _reminders(_Api(), "restyle the dashboard sidebar icons")
    assert any("未匹配到任务墙" in line and "用量平衡功能设计" in line for line in said)


@pytest.mark.parametrize("hostile", list(SAMPLES.values()), ids=list(SAMPLES))
def test_titles_are_cleaned_and_cut_before_they_are_quoted(hostile):
    """Someone else's words, on their way into the context."""
    wall = [{"status": "pending", "title": title} for title in (hostile, "L" * 5000)]
    [said] = _reminders(_Api(wall=wall), "restyle the dashboard sidebar icons")
    assert f"（墙上有：{CLEAN}、{'L' * 20}）" in said


def test_one_shared_character_pair_is_not_a_match():
    wall = [{"id": "cc33dd44-0002", "status": "pending", "title": "用量平衡功能设计与实现"}]
    assert _off_the_wall("修复登录页面的样式问题，顺便看设计稿", wall)


def test_the_mismatch_reminder_is_said_once_an_hour_per_session():
    """D14: the throttle is per session; it used to silence every session."""
    said = dispatch.SaidAlready()
    assert _reminders(_Api(), "restyle icons", "sA", said=said)
    assert not _reminders(_Api(), "restyle icons", "sA", said=said)
    assert _reminders(_Api(), "restyle icons", "sB", said=said)


def test_what_was_said_is_due_again_after_its_time(monkeypatch):
    now = 1000.0
    monkeypatch.setattr(dispatch.time, "monotonic", lambda: now)
    said = dispatch.SaidAlready()
    assert said.claim("s", "wall_match", 3600)
    now += 3599
    assert not said.claim("s", "wall_match", 3600)
    now += 1
    assert said.claim("s", "wall_match", 3600)


def test_each_resource_is_asked_for_once():
    api = _Api()
    _reminders(api, "restyle icons")
    assert len(api.asked) == len(set(api.asked)) == 3, api.asked


def test_without_a_project_the_wall_is_not_asked_for():
    api = _Api()
    assert _reminders(api, "restyle icons", project_id="") == [] and len(api.asked) == 2


# ── Matching a brief to a wall item ──────────────────────────────────────────


def test_cjk_run_becomes_overlapping_pairs():
    assert dispatch.match_tokens("守卫修订") == {"守卫", "卫修", "修订"}


def test_latin_words_are_kept_whole_and_stop_words_dropped():
    assert dispatch.match_tokens("Fix the hook_core parser") == {"fix", "hook_core", "parser"}


def test_function_characters_split_a_run():
    assert "的提" not in dispatch.match_tokens("任务的提醒")


def test_empty_title_never_matches():
    assert not dispatch.dispatch_matches_task({"id": "", "title": ""}, "anything", {"anything"})


# ── Dispatches are not gated: no model or reason requirement (S6 removed) ────


@pytest.mark.parametrize("tool, tool_input", [
    pytest.param("Agent", {"prompt": "扫一遍 src/", "subagent_type": "general-purpose"}, id="agent-no-model"),
    pytest.param("Agent", {"prompt": "终审", "model": "fable"}, id="agent-fable-no-reason"),
    pytest.param("Agent", {"prompt": "接着查", "subagent_type": "fork"}, id="fork-no-reason"),
    pytest.param("Workflow", {"script": "await agent('x', { label: 'a' })\n"}, id="workflow-no-model"),
    pytest.param("Workflow", {"script": "await agent('x', { model: 'fable' })\n"}, id="workflow-fable-no-reason"),
])
def test_which_model_a_dispatch_uses_is_the_users_own_policy(tool, tool_input):
    """An agent without a name is not asked about at all: `advised` gives no API to ask."""
    said = "".join(advised(tool, tool_input))
    assert "OS BLOCK" not in said and "model" not in said and "fable" not in said
