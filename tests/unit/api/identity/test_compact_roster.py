"""The default channel roster at the HTTP and MCP boundaries."""

import asyncio
import json
from dataclasses import replace

from fastmcp import Client, FastMCP

from aiteam.api.codex_windows import CodexWindow
from aiteam.mcp.tools import channels
from aiteam.types import ChannelSessionIdentity, HarnessId

from .world import cc_session, codex_thread


async def test_channel_who_is_compact_for_a_project_with_many_identities_and_windows(api, monkeypatch):
    # Given a project with 16 persisted identities, three present, and 20 local Codex interfaces.
    caller, peer = cc_session("f0c0"), cc_session("f1c1")
    for sid in (caller, peer):
        api.register_cc(sid)
        await api.touch(sid)
    task_id = await api.task(title="核对花名册与唤醒回执")
    await api.declare(caller, name="roster-review", task_id=task_id)
    thread = codex_thread("aa9900000001")
    await api.codex("SessionStart", thread, source="startup")
    for index in range(13):
        await api.store.create(ChannelSessionIdentity(
            session_id=codex_thread(f"ab{index:010x}"), harness=HarnessId.CODEX,
            project_id=api.project_id, base_name=f"codex-history-{index}",
        ))
    snapshot = api.window_snapshot()
    unidentified = tuple(CodexWindow(
        f"unidentified-{pid}", pid, 1.0, None, api.root, api.tmp_path, "terminal", "unknown", "launch",
        reason="thread_unknown",
    ) for pid in range(50, 69))
    monkeypatch.setattr("aiteam.api.codex_windows.discover", lambda **_: replace(
        snapshot, windows=snapshot.windows + unidentified,
    ))
    await api.restart()

    # When the same caller uses the registered MCP tool and direct HTTP.
    headers = {"X-CC-Session-Id": caller, "X-Project-Id": api.project_id}
    loop = asyncio.get_running_loop()

    def through_the_app(method, path, data=None, extra_headers=None):
        request = api.client.request(method, path, json=data, headers=headers)
        return asyncio.run_coroutine_threadsafe(request, loop).result(30).json()

    monkeypatch.setattr(channels, "_api_call", through_the_app)
    mcp = FastMCP("channels")
    channels.register(mcp)
    async with Client(mcp) as client:
        result = await client.call_tool("channel_who", {"project_id": api.project_id})
        filtered = await client.call_tool("channel_who", {"project_id": api.project_id, "task_id": task_id[:8]})
        expanded = await client.call_tool("channel_who", {
            "project_id": api.project_id, "include_history": True,
            "include_unknown_windows": True, "include_wakes": True, "limit": 4,
        })
    rendered = result.content[0].text
    data = json.loads(rendered)["data"]
    direct = await api.get("/api/channels/identities", project_id=api.project_id, headers=headers)

    # Then only present identities are shown, each confirmed window travels with its name,
    # and hidden rows cost no per-item space in the actual MCP text.
    assert data == direct
    print(f"MCP JSON: {len(rendered.encode('utf-8'))} bytes")
    assert len(rendered.encode("utf-8")) <= 2048
    assert data["present"] == 3 and data["history_count"] == 13
    assert len(data["items"]) == 3
    assert all(row["presence"] == "present" for row in data["items"])
    assert all((row["pending_wakes"], row["oldest_pending_seconds"]) == (0, 0) for row in data["items"])
    mine, = [row for row in data["items"] if row["is_you"]]
    assert mine == {
        "name": "roster-review", "harness": "claude-code",
        "tasks": [{"id": task_id, "title": "核对花名册与唤醒回执"}],
        "presence": "present", "is_you": True, "pending_wakes": 0, "oldest_pending_seconds": 0,
    }
    assert filtered.structured_content["data"]["items"] == [mine]
    codex, = [row for row in data["items"] if row["harness"] == "codex"]
    assert codex["codex_window"]["thread_id"] == thread
    windows = data["codex_windows"]
    assert windows["total"] == 20 and windows["unknown_threads"] == 19
    assert windows["note"].count("\n") == 0 and "items" not in windows
    assert "codex_wakes" not in data
    assert "codex-history-0" not in rendered and "unidentified-50" not in rendered

    # An explicit drill-down can page through receipts and reveal the requested rows.
    details = expanded.structured_content["data"]
    assert details == await api.get(
        "/api/channels/identities", project_id=api.project_id, headers=headers, limit=4,
        include_history=True, include_unknown_windows=True, include_wakes=True,
    )
    assert details["present"] == 3 and details["history_count"] == 13
    assert [row["presence"] for row in details["items"]] == ["present"] * 3 + ["absent"]
    assert next(row["base_name"] for row in details["items"] if row["is_you"]) == "cc-ai-team-os-f0c0"
    assert details["codex_windows"]["truncated"] is True
    assert len(details["codex_windows"]["items"]) == 4
    assert all(row["thread_id"] is None and row["reason"] == "thread_unknown"
               for row in details["codex_windows"]["items"])
    assert details["codex_wakes"]["total"] == 0 and details["codex_wakes"]["items"] == []
