"""The hook route's body is not scanned by the input guardrail; its size cap stays.

hook 载荷来自本机 CC/Codex 进程，工具输入/输出里正常出现的上跳路径、执行调用、脚本标签、
强删、删表字样命中 L1 规则就整条 400：Pre/Post 事件丢失。2026-09-23 起本路由只标记不拦
（用户裁定，任务墙 d3e0d6bb）；标记一直没有读者，架构优化第 3 批（任务 c1ab91a7）连同扫描
与第二次解析请求体一起去掉。其它路由、其它方法、形似路径、2MB 上限都不变；content-type
的大小写与 +json 变体照旧不能绕过其它路由的扫描。

整条生产 HTTP 栈（create_app）+ 临时文件库 + 真 HookTranslator；断言跨持久化边界直接查
agent_activities 与 events 表。载荷照 CC 生产形状构造，触发文本拼接生成，本文件原文不带
这些字样。
"""

from __future__ import annotations

import json
import uuid

import aiosqlite
import httpx
import pytest
import pytest_asyncio

from aiteam.api import app as app_module
from aiteam.api import debug_log, deps
from aiteam.api import event_bus as event_bus_module
from aiteam.api.event_bus import EventBus
from aiteam.api.hook_translator import HookTranslator
from aiteam.api.middleware import _MAX_BODY_BYTES
from aiteam.api.routes import hooks
from aiteam.api.ws.manager import ConnectionManager
from aiteam.storage.connection import get_engine
from aiteam.storage.repository import StorageRepository

DOTDOT = ".." + "/"
CWD = "/tmp/aiteam-guardrail-flags"


def _base(sid: str, event: str) -> dict:
    return {"session_id": sid, "transcript_path": f"/tmp/fake/{sid}.jsonl", "cwd": CWD,
            "permission_mode": "default", "hook_event_name": event}


def _tool_use_id() -> str:
    return "toolu_" + uuid.uuid4().hex[:24]


def _traversal_bash() -> dict:
    return {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_use_id": _tool_use_id(),
            "tool_input": {"command": f"diff {DOTDOT}{DOTDOT}plugin/hooks/send_event.py src/aiteam/hooks/send_event.py",
                           "description": "Compare hook copies"}}


def _exec_read() -> dict:
    content = "import runpy\n\ndef main(code):\n    " + "ex" + "ec(compile(code, 'x', 'exec'))\n"
    return {"hook_event_name": "PostToolUse", "tool_name": "Read", "tool_use_id": _tool_use_id(),
            "tool_input": {"file_path": f"{CWD}/scripts/run.py"},
            "tool_response": {"type": "text", "file": {"filePath": f"{CWD}/scripts/run.py", "content": content,
                                                       "numLines": 4, "startLine": 1, "totalLines": 4}}}


def _script_write() -> dict:
    content = "<!doctype html><title>Chart</title>" + "<" + "script src=\"chart.js\"></" + "script>"
    return {"hook_event_name": "PreToolUse", "tool_name": "Write", "tool_use_id": _tool_use_id(),
            "tool_input": {"file_path": f"{CWD}/page.html", "content": content}}


def _rm_bash() -> dict:
    return {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_use_id": _tool_use_id(),
            "tool_input": {"command": "rm" + " -rf /tmp/aiteam-build-cache", "description": "Clear cache"}}


def _drop_stdout() -> dict:
    return {"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_use_id": _tool_use_id(),
            "tool_input": {"command": "grep -rn legacy migrations/", "description": "Find legacy"},
            "tool_response": {"stdout": "migrations/0003.sql:1:" + "DROP" + " TABLE legacy_x;", "stderr": "",
                              "interrupted": False, "isImage": False}}


# (shape, a word of the rule label it trips on other routes; not the trigger text itself)
SHAPES = [
    pytest.param(_traversal_bash, "traversal", id="traversal-bash-command"),
    pytest.param(_exec_read, "exec", id="exec-read-file-content"),
    pytest.param(_script_write, "script", id="script-write-content"),
    pytest.param(_rm_bash, "shell", id="rm-bash-command"),
    pytest.param(_drop_stdout, "table", id="drop-bash-stdout"),
]


def _payload(shape) -> tuple[str, dict]:
    sid = f"guardrail-flags-{uuid.uuid4().hex[:12]}"
    extra = shape()
    return sid, {**_base(sid, extra["hook_event_name"]), **extra}


@pytest_asyncio.fixture
async def hook_app(tmp_path, monkeypatch, migrated_db):
    # 生产 HTTP 栈照原样，只摘掉 MCP 挂载和共享的文件日志；ASGITransport 不跑 lifespan，
    # 依赖成套换成隔离库上的实例（RequestLedger 直接取 deps 单例，同步替换）。
    monkeypatch.setattr(debug_log, "setup_debug_log", lambda: None)
    monkeypatch.setattr(app_module, "_get_mcp_http_app", lambda: None)
    app = app_module.create_app()
    database = tmp_path / "guardrail-flags.sqlite"
    database_url = migrated_db(database)
    repo = StorageRepository(db_url=database_url)
    await repo.init_db()
    await repo.create_project(name="unscanned", root_path=CWD)  # its sessions get a Leader and activity rows
    bus = EventBus(repo=repo)
    translator = HookTranslator(repo=repo, event_bus=bus)
    app.dependency_overrides.update({
        deps.get_repository: lambda: repo,
        deps.get_event_bus: lambda: bus,
        deps.get_hook_translator: lambda: translator,
    })
    monkeypatch.setattr(deps, "_repository", repo)
    monkeypatch.setattr(deps, "_event_bus", bus)
    monkeypatch.setattr(deps, "_hook_translator", translator)
    monkeypatch.setattr(event_bus_module, "ws_manager", ConnectionManager())
    monkeypatch.setattr(event_bus_module.cfg, "SLACK_WEBHOOK_URL", "")
    monkeypatch.delenv(hooks.HOOK_RAW_DUMP_ENV, raising=False)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            yield client, database
    finally:
        await translator.drain(5.0)
        app.dependency_overrides.clear()
        await get_engine(database_url).dispose()


async def _rows(database, sid: str) -> list[tuple[str, str]]:
    """What this session's payload left: its tool call rows and its events, read back from the file."""
    async with aiosqlite.connect(database) as db:
        async with db.execute(
            "SELECT 'activity', tool_name FROM agent_activities WHERE session_id = ? "
            "UNION ALL SELECT 'event', type FROM events WHERE source = ? OR data LIKE ?",
            (sid, f"session:{sid}", f"%{sid}%"),
        ) as cursor:
            return list(await cursor.fetchall())


@pytest.mark.asyncio
@pytest.mark.parametrize(("shape", "rule"), SHAPES)
async def test_a_hook_with_trigger_text_is_recorded(hook_app, shape, rule):
    client, database = hook_app
    sid, payload = _payload(shape)

    response = await client.post("/api/hooks/event", json=payload)

    assert response.status_code == 200, response.text
    assert ("activity", payload["tool_name"]) in await _rows(database, sid)


@pytest.mark.asyncio
@pytest.mark.parametrize(("shape", "rule"), SHAPES)
@pytest.mark.parametrize(("method", "path"), [
    ("POST", "/api/hooks/diagnose_denial"),
    ("POST", "/api/teams"),
    ("POST", "/api/hooks/eventx"),
    ("POST", "/api/hooks/event/"),
    ("PUT", "/api/hooks/event"),
    ("PATCH", "/api/hooks/event"),
], ids=["sibling-route", "other-route", "lookalike", "trailing-slash", "put", "patch"])
async def test_same_body_elsewhere_is_still_blocked(hook_app, shape, rule, method, path):
    client, database = hook_app
    sid, payload = _payload(shape)

    response = await client.request(method, path, json=payload)

    assert response.status_code == 400
    assert any(rule in v.lower() for v in response.json()["violations"])
    assert await _rows(database, sid) == []


@pytest.mark.asyncio
async def test_get_on_hook_path_gains_nothing(hook_app):
    # GET 从来不扫，也没有这条 GET 路由：不豁免即行为不变（不成功、零写库）。
    client, database = hook_app
    sid, payload = _payload(_traversal_bash)

    response = await client.request("GET", "/api/hooks/event", json=payload)

    assert not response.is_success
    assert await _rows(database, sid) == []


@pytest.mark.asyncio
async def test_oversized_hook_body_still_rejected_413(hook_app):
    client, database = hook_app
    sid, payload = _payload(_traversal_bash)
    payload["tool_input"]["pad"] = "x" * (_MAX_BODY_BYTES + 1024)

    response = await client.post("/api/hooks/event", json=payload)

    assert response.status_code == 413
    assert await _rows(database, sid) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("content_type", [
    "Application/JSON", "APPLICATION/JSON; charset=utf-8", "application/vnd.aiteam+json",
])
async def test_content_type_spelling_does_not_bypass_the_scan_elsewhere(hook_app, content_type):
    """以前只认区分大小写的 "application/json" 子串：换个写法，任何路由都能带着触发文本进来。"""
    client, database = hook_app
    sid, payload = _payload(_traversal_bash)
    body = json.dumps(payload).encode()

    sibling = await client.post("/api/hooks/diagnose_denial", content=body, headers={"content-type": content_type})
    hook = await client.post("/api/hooks/event", content=body, headers={"content-type": content_type})

    assert sibling.status_code == 400
    assert hook.status_code == 200
    assert ("activity", "Bash") in await _rows(database, sid)

