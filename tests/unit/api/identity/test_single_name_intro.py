"""What a session hears about its channel name when its next prompt opens."""

from __future__ import annotations

import asyncio
import sqlite3

import pytest
from sqlalchemy.exc import OperationalError

from aiteam.types import TaskStatus

from .world import SLUG, cc_session

INTRO_ZH = "你在 OS 信道上的名字："
INTRO_EN = "Your name on the OS channels:"
OUTCOMES_ZH = "声明结果："


async def _start_cc(api, prefix):
    session = cc_session(prefix)
    registry = api.register_cc(session)
    await api.touch(session)
    return session, registry


async def _prompt(api, session, *, context_gen="", language="zh", entrypoint="cli"):
    response = await api.client.post("/api/notices/pending", json={
        "host": "cc", "event": "UserPromptSubmit", "session_id": session, "cwd": str(api.root),
        "context_gen": context_gen, "facts": {"fallback_language": language, "entrypoint": entrypoint},
    })
    assert response.status_code == 200, response.text
    return response.json()


def _intro(model_text, marker=INTRO_ZH):
    return next((line for line in model_text.splitlines() if line.startswith(marker)), "")


async def test_upgrade_introduces_the_default_name_again_once_in_an_existing_context(api):
    # Given a 64-character context generation whose old introduction is already recorded.
    session, _ = await _start_cc(api, "9101")
    context_gen = "g" * 64
    with sqlite3.connect(api.db_path) as database:
        database.execute("UPDATE channel_session_identities SET names_told_context = ? WHERE session_id = ?",
                         (context_gen, session))
    await api.restart()

    # The same host context hears the new default-name wording on its very next prompt.
    first = await _prompt(api, session, context_gen=context_gen)
    assert first["user_text"] == ""
    assert _intro(first["model_text"]) == (
        f"{INTRO_ZH}`cc-{SLUG}-9101`（系统默认名，可以用 channel_identity(name=…) 改）。负责的任务：无。"
    )

    await api.restart()
    assert INTRO_ZH not in (await _prompt(api, session, context_gen=context_gen))["model_text"]
    newer_context = context_gen[:-1] + "2"
    assert INTRO_ZH in (await _prompt(api, session, context_gen=newer_context))["model_text"]
    assert INTRO_ZH not in (await _prompt(api, session, context_gen=newer_context))["model_text"]


async def test_a_renamed_session_is_introduced_only_by_its_current_name_and_active_tasks(api):
    # Given a current name, a former name, and several linked tasks on the wall.
    session, _ = await _start_cc(api, "9102")
    wake = await api.task("点名即唤醒")
    windows = await api.task("多目录与窗口识别")
    completed = await api.task("已经完成的任务")
    await api.declare(session, name="former-desk")
    await api.declare(session, name="review-desk", add_tasks=[wake, windows, completed])
    await api.repo.update_task(completed, status=TaskStatus.COMPLETED)
    await _prompt(api, session, context_gen="initial")
    await api.restart()

    # A fresh context hears only the current address, and can find the active tasks by id and title.
    model = (await _prompt(api, session, context_gen="compacted"))["model_text"]
    intro = _intro(model)
    for visible in ("review-desk", wake[:8], "点名即唤醒", windows[:8], "多目录与窗口识别"):
        assert visible in intro
    for hidden in ("former-desk", f"cc-{SLUG}-9102", completed[:8], "已经完成的任务", "task-"):
        assert hidden not in model
    assert "channel_identity" in model and "channel_who" in model


async def test_each_delayed_rename_explains_the_actual_old_name_and_retained_mail(api):
    session, _ = await _start_cc(api, "9103")
    await _prompt(api, session)
    await api.declare(session, name="first-desk")
    await api.declare(session, name="second-desk")
    await api.declare(session, name="")
    await api.restart()

    note = (await _prompt(api, session))["model_text"]
    results = note.partition(OUTCOMES_ZH)[2].splitlines()
    assert any("已改名为 `first-desk`" in line and f"`cc-{SLUG}-9103`" in line for line in results)
    assert any("已改名为 `second-desk`" in line and "`first-desk`" in line for line in results)
    assert any(f"已改名为 `cc-{SLUG}-9103`" in line and "`second-desk`" in line for line in results)
    assert "不再能点名" in note and "仍在你的未读里" in note
    assert OUTCOMES_ZH not in (await _prompt(api, session))["model_text"]


async def test_delayed_task_feedback_describes_each_change_and_supports_old_task_id_calls(api):
    session, _ = await _start_cc(api, "9104")
    first = await api.task("宣告任务")
    second = await api.task("协作任务")
    await _prompt(api, session)
    await api.declare(session, task_id=first[:8])
    await api.declare(session, add_tasks=[second], drop_tasks=[first])
    await api.declare(session, task_id="")
    await api.restart()

    note = (await _prompt(api, session))["model_text"]
    results = note.partition(OUTCOMES_ZH)[2].splitlines()
    assert any("已加上任务" in line and first[:8] in line and "宣告任务" in line
               and "现在负责 1 个任务" in line for line in results)
    assert any("已加上任务" in line and second[:8] in line and "协作任务" in line
               and "已撤掉任务" in line and first[:8] in line and "现在负责 1 个任务" in line for line in results)
    assert any("已撤掉任务" in line and second[:8] in line and "现在负责 0 个任务" in line for line in results)
    assert "task-" not in note


@pytest.mark.parametrize(("old_name", "truncated"), [
    pytest.param(False, False, id="absent-current-holder"),
    pytest.param(True, False, id="released-old-name"),
    pytest.param(True, True, id="truncated-count"),
])
async def test_takeover_feedback_uses_the_name_unread_at_transfer_time(api, monkeypatch, old_name, truncated):
    holder, registry = await _start_cc(api, "9105")
    successor, _ = await _start_cc(api, "9106")
    await api.declare(holder, name="handoff-desk")
    await _prompt(api, holder)
    await _prompt(api, successor)
    first = await api.send(["handoff-desk"])
    assert first.status_code == 201
    assert (await api.send(["handoff-desk"])).status_code == 201
    assert (await api.send([f"cc-{SLUG}-9106"], channel="team:other")).status_code == 201
    ack = await api.client.post("/api/channels/team:identity/read-cursor", json={
        "reader": "handoff-desk", "project_id": api.project_id, "last_read_at": first.json()["data"]["created_at"],
    })
    assert ack.status_code == 200

    if old_name:
        await api.declare(holder, name="new-desk")
        await _prompt(api, holder)
    else:
        registry.unlink()
    if truncated:
        count = api.repo.count_channel_unread

        async def truncated_for_handoff(name, project_id):
            channels, was_truncated = await count(name, project_id)
            return channels, was_truncated or name == "handoff-desk"

        monkeypatch.setattr(api.repo, "count_channel_unread", truncated_for_handoff)
    await api.declare(successor, name="handoff-desk")
    assert (await api.send(["handoff-desk"])).status_code == 201
    await api.restart()

    note = (await _prompt(api, successor))["model_text"]
    outcome = note.partition(OUTCOMES_ZH)[2]
    assert "已接手名字 `handoff-desk`" in outcome
    if truncated:
        assert "它名下没读的消息已转到你的未读里" in outcome
        assert "条没读" not in outcome
    else:
        assert "1 条没读的消息转到了你的未读里" in outcome
    assert ("原持有者已离场" in outcome) is not old_name
    former = (await _prompt(api, holder))["model_text"]
    if old_name:
        assert OUTCOMES_ZH not in former
    else:
        assert "你原来的名字 `handoff-desk`" in former and "由另一个会话接手" in former
        assert "名下没读的消息已转给它" in former and f"你现在的名字是 `cc-{SLUG}-9105`" in former


async def test_parallel_prompts_only_deliver_an_english_introduction_and_rename_once(api):
    # Given a settled declaration and a new context, several prompt requests may race.
    session, _ = await _start_cc(api, "9107")
    await api.declare(session, name="evening-review")
    replies = await asyncio.gather(*(_prompt(api, session, language="en") for _ in range(48)))
    notes = [reply["model_text"] for reply in replies]
    assert sum(INTRO_EN in note for note in notes) == 1
    assert sum("Renamed to `evening-review`" in note for note in notes) == 1
    await api.restart()
    repeated = (await _prompt(api, session, language="en"))["model_text"]
    assert INTRO_EN not in repeated and "evening-review" not in repeated


async def test_a_title_read_failure_still_delivers_the_name_and_task_id_once(api, monkeypatch):
    session, _ = await _start_cc(api, "9108")
    task = await api.task("Title lookup is unavailable")
    await api.declare(session, name="recovery-desk", add_tasks=[task])
    await api.restart()

    async def unavailable(_project_id, _task_ids):
        raise OperationalError("SELECT id, title FROM tasks", None, sqlite3.OperationalError("database is locked"))

    with monkeypatch.context() as patch:
        patch.setattr(api.repo, "active_task_titles", unavailable)
        result = await _prompt(api, session)
    intro = _intro(result["model_text"])
    assert "recovery-desk" in intro and task in intro
    assert "Title lookup is unavailable" not in intro
    assert "已改名为 `recovery-desk`" in result["model_text"]
    await api.restart()
    repeated = (await _prompt(api, session))["model_text"]
    assert INTRO_ZH not in repeated and OUTCOMES_ZH not in repeated


async def test_sdk_session_hears_a_requested_outcome_without_a_proactive_intro(api):
    session, _ = await _start_cc(api, "9109")
    assert INTRO_ZH not in (await _prompt(api, session, entrypoint="sdk-cli"))["model_text"]

    await api.declare(session, name="script-desk")
    await api.restart()
    requested = (await _prompt(api, session, entrypoint="sdk-cli"))["model_text"]
    assert INTRO_ZH not in requested and "已改名为 `script-desk`" in requested
    assert OUTCOMES_ZH not in (await _prompt(api, session, entrypoint="sdk-cli"))["model_text"]
