"""Task tool return bodies end to end: MCP tools -> real uvicorn -> SQLite file.

Usage feedback from other projects (2026-11-25): task_status carried a task's
whole memo history (a 42-memo task came to about 20k chars, all of it a second
copy of task_memo_read), task_memo_read could only return everything, the
compact wall passed status_note and latest_progress through untrimmed,
task_memo_add echoed back the memo it had just been given, and a completion
refused for an open dependency did not say how to release it.

Every case calls the stock MCP tools against a real uvicorn and reads the
outcome back over a sqlite3 connection of its own.
"""

from __future__ import annotations

import json
import sqlite3

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from testlib import call_tool, http_json

from aiteam.mcp import _base as mcp_base
from aiteam.mcp._error_recovery import GUARDRAIL_REFUSAL_DETAIL
from aiteam.mcp.tools import task as task_tools


def _rows(database, sql: str, params: tuple = ()) -> list[tuple]:
    con = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


def _size(body: dict) -> int:
    return len(json.dumps(body, ensure_ascii=False))


@pytest.fixture()
def world(hook_server, monkeypatch, tmp_path):
    port, database, _ = hook_server
    api = f"http://127.0.0.1:{port}"
    monkeypatch.setenv("AITEAM_API_URL", api)
    _, project = http_json(api, "POST", "/api/projects", {"name": "bodies", "root_path": str(tmp_path)})
    pid = project["data"]["id"]
    headers = {"X-Project-Id": pid}
    _, task = http_json(api, "POST", f"/api/projects/{pid}/tasks", {"title": "返回体瘦身"}, headers)
    # The session under test is bound to the project, the way the MCP server binds itself.
    monkeypatch.setattr(mcp_base, "PROJECT_DIR", "")
    monkeypatch.setattr(mcp_base, "_session_project_id", pid)
    mcp = FastMCP("task-bodies")
    task_tools.register(mcp)
    return {"api": api, "database": database, "mcp": mcp, "pid": pid, "headers": headers,
            "task": task["data"]["id"]}


def _memo_ids(database, task: str, *, newest_first: bool = True, where: str = "", params: tuple = ()) -> list[str]:
    order = "DESC" if newest_first else "ASC"
    sql = (f"SELECT id FROM task_memos WHERE task_id = ? AND invalid_at IS NULL {where} "
           f"ORDER BY created_at {order}, rowid {order}")
    return [row[0] for row in _rows(database, sql, (task, *params))]


def test_task_status_folds_the_memo_history_into_a_count(world):
    mcp, database, task = world["mcp"], world["database"], world["task"]
    for i, kind in enumerate(("progress", "decision", "progress")):
        call_tool(mcp, "task_memo_add", {"task_id": task, "content": f"第{i}条 " + "进展细节" * 100,
                                     "memo_type": kind, "author": "builder"})

    folded = call_tool(mcp, "task_status", {"task_id": task})
    full = call_tool(mcp, "task_status", {"task_id": task, "include_memos": True})

    data = folded["data"]
    assert folded["success"] is True and data["id"] == task
    assert "memo" not in data["config"], data["config"]
    newest = _memo_ids(database, task)
    summary = data["memo_summary"]
    assert summary["count"] == len(newest) == 3
    assert summary["latest"]["id"] == newest[0]
    assert summary["latest"]["type"] == "progress"
    assert summary["latest"]["preview"].startswith("第2条") and len(summary["latest"]["preview"]) <= 81
    assert "task_memo_read" in folded["hint"]
    # The full view is still one switch away and is the table's valid memos, oldest first.
    assert [m["id"] for m in full["data"]["config"]["memo"]] == _memo_ids(database, task, newest_first=False)
    # No memo body survives the fold beyond the one preview.
    assert "进展细节" * 30 not in json.dumps(folded, ensure_ascii=False)
    assert _size(full) - _size(folded) > 3 * 400 - 200


def test_task_memo_read_filters_and_pages_on_the_server(world):
    mcp, database, task, api, headers = (world[k] for k in ("mcp", "database", "task", "api", "headers"))
    kinds = ("progress",) * 6 + ("decision", "progress", "summary", "issue", "progress", "decision")
    written = [http_json(api, "POST", f"/api/tasks/{task}/memo", {"content": f"memo-{i:02d}", "type": kind},
                     headers)[1]["data"]["id"] for i, kind in enumerate(kinds)]
    # A superseded memo leaves both the rows and the count.
    call_tool(mcp, "task_memo_add", {"task_id": task, "content": "memo-12 取代 memo-00",
                                 "memo_type": "summary", "supersedes": written[0]})
    newest = _memo_ids(database, task)
    assert len(newest) == 12 and written[0] not in newest

    default = call_tool(mcp, "task_memo_read", {"task_id": task})
    assert [m["id"] for m in default["data"]] == newest[:10]
    assert (default["total"], default["has_more"]) == (12, True)
    assert "offset=10" in default["hint"]

    rest = call_tool(mcp, "task_memo_read", {"task_id": task, "offset": 10})
    assert [m["id"] for m in rest["data"]] == newest[10:]
    assert rest["has_more"] is False

    milestones = call_tool(mcp, "task_memo_read", {"task_id": task, "memo_types": ["decision", "summary"]})
    assert [m["id"] for m in milestones["data"]] == _memo_ids(
        database, task, where="AND memo_type IN ('decision', 'summary')")
    assert milestones["total"] == 4

    everything = call_tool(mcp, "task_memo_read", {"task_id": task, "limit": 0, "order": "asc"})
    oldest_first = _memo_ids(database, task, newest_first=False)
    assert [m["id"] for m in everything["data"]] == oldest_first
    cursor = everything["data"][4]["timestamp"]
    since = call_tool(mcp, "task_memo_read", {"task_id": task, "since": cursor, "order": "asc"})
    (stored_cursor,) = _rows(database, "SELECT created_at FROM task_memos WHERE id = ?", (oldest_first[4],))[0]
    assert [m["id"] for m in since["data"]] == _memo_ids(
        database, task, newest_first=False, where="AND created_at > ?", params=(stored_cursor,)) == oldest_first[5:]

    # The cut happens in the API, and its parameterless read (the Dashboard's) is unchanged.
    status, page = http_json(api, "GET", f"/api/tasks/{task}/memo?limit=2&order=desc", headers=headers)
    assert status == 200 and [m["id"] for m in page["data"]] == newest[:2] and page["total"] == 12
    _, plain = http_json(api, "GET", f"/api/tasks/{task}/memo", headers=headers)
    assert [m["id"] for m in plain["data"]] == oldest_first
    assert http_json(api, "GET", f"/api/tasks/{task}/memo?type=note", headers=headers)[0] == 422
    assert http_json(api, "GET", f"/api/tasks/{task}/memo?since=yesterday", headers=headers)[0] == 422
    with pytest.raises(ToolError):
        call_tool(mcp, "task_memo_read", {"task_id": task, "memo_types": ["note"]})


def test_task_memo_read_claims_only_the_order_the_api_applied(world, monkeypatch):
    """An API older than server-side paging ignores order and limit: the tool says so instead of labelling.

    Seen 11-27 in a deployment window (new MCP server, API restart deferred): the old
    route returned every memo oldest first, and the tool still stamped order="desc".
    """
    mcp, task, api, headers = (world[k] for k in ("mcp", "task", "api", "headers"))
    for i in range(3):
        http_json(api, "POST", f"/api/tasks/{task}/memo", {"content": f"memo-{i}", "type": "progress"}, headers)

    paged = call_tool(mcp, "task_memo_read", {"task_id": task, "limit": 2, "order": "desc"})
    assert (paged["order"], paged["total"], len(paged["data"])) == ("desc", 3, 2)
    assert "warning" not in paged

    # The route before 68ff23c2: no query parameters, {"success", "data"} with every
    # valid memo oldest first, which is the current route's parameterless read
    # without the two paging fields.
    def pre_paging_api(method, path, payload=None):
        _, body = http_json(api, method, path.split("?", 1)[0], payload, headers)
        return {"success": body["success"], "data": body["data"]}

    monkeypatch.setattr(task_tools, "_api_call", pre_paging_api)
    stale = call_tool(mcp, "task_memo_read", {"task_id": task, "limit": 2, "order": "desc"})
    assert [m["content"] for m in stale["data"]] == ["memo-0", "memo-1", "memo-2"]
    assert "order" not in stale
    assert "重启 API" in stale["warning"]


def test_a_guardrail_refusal_points_at_the_flagged_text_not_the_parameters(world):
    """Guardrail L1 refusals used to read "请求格式错误。检查参数名称和数据类型", a dead end."""
    mcp, database = world["mcp"], world["database"]
    refused = call_tool(mcp, "task_create_batch", {
        "tasks": [{"key": "clean", "title": "清理构建目录", "description": "先跑 rm -rf /tmp/build 再重建"}],
        "idempotency_key": "guardrail-refusal",
    })
    assert refused["success"] is False and refused["error"].startswith("HTTP 400"), refused
    assert refused["detail"] == GUARDRAIL_REFUSAL_DETAIL  # the classifier's literal is the middleware's
    assert refused["_error_category"] == "guardrail_rejected"
    assert "改写" in refused["_recovery"] and "请求格式错误" not in refused["_recovery"]
    assert _rows(database, "SELECT count(*) FROM tasks WHERE title = ?", ("清理构建目录",)) == [(0,)]

    # The oversized-body refusal is the same policy with its own status: unchanged.
    oversized = call_tool(mcp, "task_create", {"title": "过大", "description": "x" * (2 * 1024 * 1024 + 1)})
    assert oversized["error"].startswith("HTTP 413"), oversized
    assert (oversized["_error_category"], oversized["_recovery"]) == ("unknown", "")


def test_task_memo_add_returns_a_receipt_not_the_memo(world):
    mcp, database, task = world["mcp"], world["database"], world["task"]
    content = "长进展：" + "改动与验证细节" * 200

    receipt = call_tool(mcp, "task_memo_add", {"task_id": task, "content": content, "author": "builder"})

    stored = _rows(database, "SELECT id, content, memo_type FROM task_memos WHERE task_id = ?", (task,))
    assert stored == [(receipt["data"]["id"], content, "progress")]
    assert "content" not in receipt["data"]
    assert receipt["data"]["type"] == "progress" and receipt["data"]["timestamp"]
    assert receipt["data"]["preview"].startswith("长进展：") and len(receipt["data"]["preview"]) <= 81
    assert _size(receipt) < 400

    echoed = call_tool(mcp, "task_memo_add", {"task_id": task, "content": content, "fields": "all"})
    assert echoed["data"]["content"] == content
    refused = call_tool(mcp, "task_memo_add", {"task_id": task, "content": "零宽" + chr(0x200B)})
    assert refused["success"] is False and refused["safety"]["category"] == "invisible_unicode"
    assert len(_rows(database, "SELECT id FROM task_memos WHERE task_id = ?", (task,))) == 2


def test_compact_wall_trims_status_note_and_latest_progress(world):
    mcp, database, task = world["mcp"], world["database"], world["task"]
    note = "状态说明" * 60
    progress = "进展" * 75
    call_tool(mcp, "task_update", {"task_id": task, "status_note": note})
    call_tool(mcp, "task_memo_add", {"task_id": task, "content": progress, "author": "builder"})

    wall = call_tool(mcp, "task_list_project", {})
    full = call_tool(mcp, "task_list_project", {"fields": "all"})

    row = next(r for rows in wall["wall"].values() for r in rows if r["id"] == task)
    assert row["status_note"].startswith("状态说明") and len(row["status_note"]) <= 81
    latest = row["latest_progress"]
    assert latest["content"].startswith("进展") and len(latest["content"]) <= 81
    assert latest["author"] == "builder" and latest["timestamp"]
    full_row = next(r for rows in full["wall"].values() for r in rows if r["id"] == task)
    assert full_row["status_note"] == note
    assert _rows(database, "SELECT json_extract(config, '$.task_management.status_note') FROM tasks "
                           "WHERE id = ?", (task,)) == [(note,)]


def test_completion_blocked_by_a_dependency_says_how_to_release_it(world):
    mcp, database, api, pid, headers = (world[k] for k in ("mcp", "database", "api", "pid", "headers"))
    _, upstream = http_json(api, "POST", f"/api/projects/{pid}/tasks", {"title": "前置"}, headers)
    _, downstream = http_json(api, "POST", f"/api/projects/{pid}/tasks",
                          {"title": "下游", "depends_on": [upstream["data"]["id"]]}, headers)
    task = downstream["data"]["id"]

    refused = call_tool(mcp, "task_update", {"task_id": task, "status": "completed"})

    assert refused["success"] is False and refused["blocked_by"] == [upstream["data"]["id"]]
    assert "depends_on=[]" in refused["_recovery"], refused["_recovery"]
    assert _rows(database, "SELECT status FROM tasks WHERE id = ?", (task,)) == [("blocked",)]
    done = call_tool(mcp, "task_update", {"task_id": task, "status": "completed", "depends_on": []})
    assert done["success"] is True, done
    assert _rows(database, "SELECT status, depends_on FROM tasks WHERE id = ?", (task,)) == [("completed", "[]")]

    call_tool(mcp, "task_update", {"task_id": world["task"],
                               "waiting_on": {"kind": "user", "reason": "等用户确认验收范围"}})
    waiting = call_tool(mcp, "task_update", {"task_id": world["task"], "status": "completed"})
    assert waiting["success"] is False and "waiting_on={}" in waiting["_recovery"], waiting
