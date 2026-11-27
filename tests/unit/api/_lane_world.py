"""A world for the execution lane tests: two projects, sessions driven through the real hook endpoint.

Sessions, dispatches, wakes and handbacks are made by posting the hosts' payloads
(tests/unit/_dispatch_receipts.py, trimmed as the hook trims them) to /api/hooks/event
of the full app under uvicorn on a temporary SQLite file (the hook_server fixture).
"""

from __future__ import annotations

import json
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from uuid import uuid4

from .._dispatch_receipts import (
    HANDBACK_DELIVERED,
    agent_input,
    agent_launched,
    hook_payload,
    message_resumed,
)

CHILD_A, CHILD_B, CHILD_C, CHILD_D, CHILD_E = (f"a{n}{'0' * 15}" for n in "abcde")


def _request(api: str, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(api + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, json.loads(response.read().decode())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read().decode() or "{}")


def _get(api: str, path: str, **params) -> dict:
    query = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    status, body = _request(api, "GET", f"{path}?{query}" if query else path)
    assert status == 200, (status, body)
    return body


def _rows(database: Path, sql: str, params: tuple = ()) -> list[tuple]:
    con = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


class Session:
    """One Claude Code session driven through the real hook endpoint."""

    def __init__(self, api: str, root: Path, session_id: str) -> None:
        self.api, self.root, self.id = api, root, session_id
        self._calls = 0

    def hook(self, event: str, **extra) -> dict:
        payload = hook_payload({"hook_event_name": event, "session_id": self.id, "cwd": str(self.root), **extra})
        status, body = _request(self.api, "POST", "/api/hooks/event", payload)
        assert status == 200, (event, status, body)
        return body

    def tool(self, name: str, tool_input: dict, response=None, *, agent: str | None = None,
             fail: bool = False, call: str | None = None) -> str:
        self._calls += 1
        call = call or f"toolu_{self.id[:8]}_{self._calls:04d}"
        who = {"agent_id": agent, "agent_type": "os-builder"} if agent else {}
        self.hook("PreToolUse", tool_name=name, tool_input=tool_input, tool_use_id=call, **who)
        if fail:
            self.hook("PostToolUseFailure", tool_name=name, tool_input=tool_input, tool_use_id=call,
                      error="exit 1", **who)
        else:
            self.hook("PostToolUse", tool_name=name, tool_input=tool_input, tool_response=response or {},
                      tool_use_id=call, **who)
        return call

    def dispatch(self, child: str, description: str, prompt: str, *, by: str | None = None,
                 receipt_first: bool = False) -> str:
        """The Agent tool: the receipt and the child's start arrive in either order."""
        self._calls += 1
        call = f"toolu_{self.id[:8]}_{self._calls:04d}"
        who = {"agent_id": by, "agent_type": "os-builder"} if by else {}
        tool_input = agent_input(description, prompt)
        self.hook("PreToolUse", tool_name="Agent", tool_input=tool_input, tool_use_id=call, **who)
        receipt = {"tool_name": "Agent", "tool_input": tool_input, "tool_use_id": call,
                   "tool_response": agent_launched(child, description, prompt), **who}
        if receipt_first:
            self.hook("PostToolUse", **receipt)
        self.hook("SubagentStart", agent_id=child, agent_type="os-builder")
        if not receipt_first:
            self.hook("PostToolUse", **receipt)
        return call

    def handback(self, child: str, report: str) -> None:
        self.tool("SubagentHandback", {"message": report}, HANDBACK_DELIVERED, agent=child)
        self.hook("SubagentStop", agent_id=child, agent_type="os-builder")


def make_world(hook_server, tmp_path: Path) -> dict:
    """Two registered projects on the hook server: lanes-one and lanes-two."""
    port, database, _ = hook_server
    api = f"http://127.0.0.1:{port}"
    projects = {}
    for name in ("lanes-one", "lanes-two"):
        root = tmp_path / name
        root.mkdir()
        status, body = _request(api, "POST", "/api/projects", {"name": name, "root_path": str(root)})
        assert status == 201, body
        projects[name] = (body["data"]["id"], root)
    return {"api": api, "database": database, "projects": projects}


def _session(world: dict, project: str = "lanes-one") -> Session:
    return Session(world["api"], world["projects"][project][1], str(uuid4()))


def _agent_ids(world: dict, session: Session) -> dict[str, str]:
    """OS agent id by host id; the leader under "leader"."""
    rows = _rows(world["database"], "SELECT id, role, cc_tool_use_id FROM agents WHERE session_id = ?", (session.id,))
    return {("leader" if role == "leader" else host): agent_id for agent_id, role, host in rows}


def _lanes(world: dict, session: Session, **params) -> dict:
    return _get(world["api"], "/api/execution/lanes", session_id=session.id, **params)


def _busy_session(world: dict) -> Session:
    s = _session(world)
    s.hook("SessionStart", source="startup")
    s.tool("Bash", {"command": "git status"}, {"stdout": "clean"})
    s.dispatch(CHILD_A, "设计稿", "写设计 " * 30)
    s.tool("Read", {"file_path": "/repo/a.py"}, {"stdout": "x"}, agent=CHILD_A)
    s.tool("Bash", {"command": "pytest"}, agent=CHILD_A, fail=True)
    s.dispatch(CHILD_C, "复现探针", "复现一下", by=CHILD_A)
    s.tool("Grep", {"pattern": "x"}, {"stdout": ""}, agent=CHILD_C)
    s.hook("SubagentStop", agent_id=CHILD_C, agent_type="os-builder")
    s.handback(CHILD_A, "第一次交卷")
    s.tool("SendMessage", {"to": CHILD_A, "summary": "返工", "message": "再改一处"}, message_resumed(CHILD_A))
    s.hook("SubagentStart", agent_id=CHILD_A, agent_type="os-builder")
    s.tool("Edit", {"file_path": "/repo/a.py"}, {"stdout": ""}, agent=CHILD_A)
    s.handback(CHILD_A, "第二次交卷")
    s.dispatch(CHILD_B, "返回体瘦身", "瘦身", receipt_first=True)
    s.tool("Read", {"file_path": "/repo/b.py"}, {"stdout": ""}, agent=CHILD_B)
    # An oversized prompt: the hook strips the receipt, the record keeps the title only.
    s.dispatch(CHILD_D, "大派工", "长" * 40_000)
    s.tool("Read", {"file_path": "/repo/d.py"}, {"stdout": ""}, agent=CHILD_D)
    return s
