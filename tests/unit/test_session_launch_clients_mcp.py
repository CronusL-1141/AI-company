"""MCP scenarios at the published tool and HTTP boundaries."""

from __future__ import annotations

import io
import json
from urllib.error import HTTPError

import pytest
from fastmcp import Client, FastMCP

from aiteam.api.schemas import APIResponse
from aiteam.api.session_launch.requests import LaunchRequest, SessionLaunchView
from aiteam.mcp import _base
from aiteam.mcp.tools import register_all


@pytest.fixture
def transport(monkeypatch, tmp_path):
    monkeypatch.setenv("AITEAM_TOOLSETS", "channels")
    monkeypatch.delenv("AITEAM_READONLY", raising=False)
    monkeypatch.setenv("AITEAM_API_URL", "http://127.0.0.1:17381")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "claude-caller")
    monkeypatch.setattr(_base, "_cc_registered_session_id", lambda _: "")
    monkeypatch.setattr(_base, "cc_config_dir", lambda: tmp_path)
    monkeypatch.setattr(_base, "record_event", lambda *args, **kwargs: None)
    return lambda opener: monkeypatch.setattr(_base, "open_api", opener)


@pytest.mark.parametrize("source", ["claude", "codex"])
@pytest.mark.parametrize("with_id", [True, False], ids=["identified", "no-session-id"])
async def test_session_launch_preserves_calling_session_context(
    monkeypatch, tmp_path, source, with_id, transport,
):
    # Given a launcher running inside a project and a local API returning a launch record.
    directory = str(tmp_path.resolve())
    monkeypatch.chdir(directory)
    if source == "codex":
        server_dir = tmp_path / "shared-server"
        server_dir.mkdir()
        monkeypatch.chdir(server_dir)
    elif not with_id:
        monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
        monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    token = _base._http_request_context.set(None if source == "claude" else {
        "project_dir": directory,
        "project_id": "project-123",
        "api_url": "http://127.0.0.1:17381",
        "mcp_session_id": "codex-connection" if with_id else "",
    })
    prompt = "保留换行\n和尾部空格 \n"

    def post(request, timeout):
        assert request.full_url == "http://127.0.0.1:17381/api/session-launches"
        assert request.get_method() == "POST"
        assert timeout > 20
        headers = {key.lower(): value for key, value in request.headers.items()}
        assert headers["x-aiteam-launch-caller"] == "mcp"
        if source == "claude":
            assert "x-cc-config-dir" in headers
            assert headers.get("x-cc-session-id") == ("claude-caller" if with_id else None)
            assert "x-aiteam-mcp-session-id" not in headers
        else:
            assert "x-cc-config-dir" not in headers
            assert headers.get("x-aiteam-mcp-session-id") == ("codex-connection" if with_id else None)
            assert "x-cc-session-id" not in headers
        payload = json.loads(request.data)
        LaunchRequest.model_validate(payload).check_text()
        assert payload == {
            "host": "claude_code",
            "cwd": directory,
            "prompt": prompt,
            "where": "terminal",
            "account_dir": directory,
            "model": "sonnet",
            "task_id": "56e03d8b-d582-4dc4-9c8f-5a574af02b34",
        }
        launch = SessionLaunchView(
            host="claude_code",
            cwd=directory,
            project_id="project-123",
            prompt=prompt,
            where="terminal",
            actual_where="terminal",
            status="opened",
            source=source,
            notice="请在窗口里完成宿主的信任确认。",
        )
        return io.BytesIO(APIResponse(data=launch).model_dump_json().encode())

    transport(post)
    server = FastMCP(name="session-launch-test")
    register_all(server, isolate_http_threads=source == "codex")
    try:
        async with Client(server) as client:
            # When the agent launches a Claude Code session without specifying cwd.
            tools = {tool.name: tool for tool in await client.list_tools()}
            tool = tools["session_launch"]
            assert "focus" not in tool.inputSchema["properties"]
            assert tool.annotations.readOnlyHint is False
            result = await client.call_tool("session_launch", {
                "host": "claude_code",
                "prompt": prompt,
                "where": "terminal",
                "account_dir": directory,
                "model": "sonnet",
                "task_id": "56e03d8b-d582-4dc4-9c8f-5a574af02b34",
            })
    finally:
        _base._http_request_context.reset(token)

    # Then the tool returns the API receipt with the original launcher correctly attributed.
    assert result.data["success"] is True, result.data
    assert result.data["data"]["source"] == source
    assert result.data["data"]["status"] == "opened"


async def test_session_launch_surfaces_switch_rejection(tmp_path, transport):
    # Given the API has disabled agent launches.
    directory = str(tmp_path.resolve())
    detail = {"reason": "switched_off", "message": "已关闭 agent 拉起会话。"}

    def post(request, timeout):
        body = LaunchRequest.model_validate_json(request.data)
        body.check_text()
        assert body.cwd == directory
        assert request.get_header("X-cc-session-id") == "claude-caller"
        raise HTTPError(
            request.full_url, 403, "Forbidden", {}, io.BytesIO(json.dumps({"detail": detail}).encode())
        )

    transport(post)
    server = FastMCP(name="session-launch-test")
    register_all(server)
    async with Client(server) as client:
        # When the agent explicitly selects a working directory.
        result = await client.call_tool(
            "session_launch", {"host": "codex", "prompt": "开始", "cwd": directory}
        )

    # Then the tool reports the backend's reason and message.
    assert result.data["success"] is False
    assert result.data["reason"] == "switched_off"
    assert result.data["error"] == "已关闭 agent 拉起会话。"


async def test_session_launch_does_not_retry_a_lost_receipt(transport):
    # Given the client lost the API response after sending a request.
    calls = []

    def post(request, timeout):
        calls.append(request)
        LaunchRequest.model_validate_json(request.data).check_text()
        raise TimeoutError("timed out")

    transport(post)
    server = FastMCP(name="session-launch-test")
    register_all(server)
    async with Client(server) as client:
        # When the agent requests a launch.
        result = await client.call_tool("session_launch", {"host": "codex", "prompt": "开始"})

    # Then the tool sends once and points to the launch record for the outcome.
    assert len(calls) == 1
    assert result.data["success"] is False
    assert result.data["_error_category"] == "timeout"
    assert "拉起记录" in result.data["_recovery"]
