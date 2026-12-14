"""Single-name channel roster and declaration preview through their HTTP routes."""

import sqlite3

from aiteam.api.cc_config_scope import SESSION_HEADER
from aiteam.types import TaskStatus

from .world import cc_session


async def test_roster_shows_only_current_name_and_open_tasks_after_restart(api):
    # Given a renamed session with two open tasks, one completed, and one cancelled.
    caller = cc_session("a100")
    api.register_cc(caller)
    await api.touch(caller)
    work = await api.task(title="花名册")
    other = await api.task(title="版本迁移")
    finished = await api.task(title="已完成")
    cancelled = await api.task(title="已取消")
    await api.declare(caller, name="old-roster-name", task_id=work)
    await api.declare(caller, name="roster-owner", add_tasks=[other, finished, cancelled])
    await api.repo.update_task(finished, status=TaskStatus.COMPLETED)
    # A cancelled task row from storage has no matching member in today's TaskStatus.
    with sqlite3.connect(api.db_path) as connection:
        connection.execute("UPDATE tasks SET status = ? WHERE id = ?", ("cancelled", cancelled))
    await api.restart()

    # When another request reads the roster, only the current address and open tasks appear.
    mine, = await api.roster(headers={SESSION_HEADER: caller})
    assert mine == {
        "name": "roster-owner",
        "tasks": [{"id": work, "title": "花名册"}, {"id": other, "title": "版本迁移"}],
        "harness": "claude-code",
        "presence": "present",
        "is_you": True,
        "pending_wakes": 0,
        "oldest_pending_seconds": 0,
    }
    detail, = await api.roster(headers={SESSION_HEADER: caller}, include_history=True)
    assert detail["base_name"] == "cc-ai-team-os-a100"
    assert detail["tasks"] == mine["tasks"]
    assert await api.roster(task_id=finished) == []
    assert await api.roster(task_id=cancelled) == []


async def test_task_filter_includes_absent_owners_and_only_the_local_caller(api):
    # Given another project's session and a task whose owners are present and absent.
    caller, present_owner, absent_owner, unrelated = (
        cc_session("a200"), cc_session("a201"), cc_session("a202"), cc_session("a203"),
    )
    registrations = {}
    for sid in (caller, present_owner, absent_owner, unrelated):
        registrations[sid] = api.register_cc(sid)
        await api.touch(sid)
    task = await api.task()
    unowned = await api.task()
    await api.declare(present_owner, name="present-desk", task_id=task)
    await api.declare(absent_owner, name="absent-desk", task_id=task)
    registrations[caller].unlink()
    registrations[absent_owner].unlink()
    foreign_root = api.tmp_path / "other-project"
    foreign_root.mkdir()
    foreign = await api.repo.create_project(name="other-project", root_path=str(foreign_root))
    await api.restart()

    # When filtered by task, present owners precede absent owners; the caller still appears.
    headers = {SESSION_HEADER: caller}
    items = await api.roster(task_id=task[:8], headers=headers)
    assert [(row["name"], row["presence"]) for row in items if not row["is_you"]] == [
        ("present-desk", "present"), ("absent-desk", "absent"),
    ]
    mine, = [row for row in items if row["is_you"]]
    assert mine["name"] == "cc-ai-team-os-a200" and mine["presence"] == "absent"
    assert mine in await api.roster(headers=headers)
    assert await api.roster(task_id=unowned, headers=headers) == [mine]
    assert await api.roster(task_id=unowned) == []
    assert await api.roster(task_id=task, headers=headers, limit=1) == [mine]

    # Explicitly viewing another project never imports the caller's own identity.
    foreign_view = await api.get("/api/channels/identities", project_id=foreign.id, headers=headers)
    assert foreign_view["project_id"] == foreign.id and foreign_view["items"] == []
    foreign_filter = await api.client.get(
        "/api/channels/identities", params={"project_id": foreign.id, "task_id": task}, headers=headers,
    )
    assert foreign_filter.status_code == 400
    assert foreign_filter.json()["detail"]["problem"] == "not_found"


async def test_check_previews_batched_tasks_without_applying_them(api):
    # Given one task already owned and two possible additions, send repeated query keys.
    caller = cc_session("a300")
    api.register_cc(caller)
    await api.touch(caller)
    old_task = await api.task()
    first, second = await api.task(), await api.task()
    await api.declare(caller, name="preview-desk", task_id=old_task)
    headers = {SESSION_HEADER: caller}
    params = [
        ("project_id", api.project_id), ("add_tasks", first[:8]), ("add_tasks", second),
        ("drop_tasks", old_task), ("name", "preview-only"),
    ]
    response = await api.client.get("/api/channels/identity/check", params=params, headers=headers)
    assert response.status_code == 200, response.text
    preview = response.json()["data"]

    # Then the preview resolves ids and explains that writes wait for the hook.
    assert preview["verdict"] == "pending"
    assert preview["task"] == {"valid": True, "add": [first, second], "drop": [old_task], "clear": False}
    assert preview["you"]["name"] == "preview-desk"
    assert preview["you"]["task_ids"] == [old_task]
    rejected = await api.get(
        "/api/channels/identity/check", project_id=api.project_id, headers=headers,
        add_tasks=[first], drop_tasks=[first[:8]],
    )
    assert rejected["verdict"] == "invalid"
    assert rejected["task"] == {"valid": False, "problem": "task_conflict"}
    cleared = await api.get("/api/channels/identity/check", headers=headers, task_id="")
    assert cleared["verdict"] == "pending" and cleared["task"]["clear"] is True

    await api.restart()
    mine, = await api.roster(headers=headers)
    assert mine["name"] == "preview-desk"
    assert [task["id"] for task in mine["tasks"]] == [old_task]
