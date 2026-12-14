"""An isolated API process, its real HTTP MCP listener, and disposable host processes."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
from contextlib import asynccontextmanager, closing
from itertools import count
from pathlib import Path
from time import time
from uuid import uuid4

import httpx

from aiteam.executables import CODEX_ENV
from aiteam.paths import DATA_DIR_ENV
from aiteam.sync.node import new_node_identity, node_file, write_node_identity
from aiteam.types import NodeRole

from ..test_mcp_http_sharing import _call, _connect

ROOT = Path(__file__).resolve().parents[3]
BIND = "127.0.0.1"
CC_TOOL = "mcp__ai-team-os__channel_identity"

# As in smoke_wake_push.py, keep unrelated account work and native window
# discovery outside the test. The API lifespan and MCP mount still run normally.
API_BOOTSTRAP = """
import socket
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn

from aiteam.api import app, codex_tui_state, codex_vscode, codex_windows
from aiteam.mcp import server
from aiteam.storage.connection import default_db_path

source, database = map(Path, sys.argv[2:])
assert Path(app.__file__).resolve() == source / "aiteam/api/app.py"
assert Path(server.__file__).resolve() == source / "aiteam/mcp/server.py"
assert default_db_path().resolve() == database

@asynccontextmanager
async def no_account_monitor(*args):
    yield

app.account_monitor_lifespan = no_account_monitor
codex_vscode.read_vscode_tabs = tuple
codex_tui_state.bind = lambda snapshot: snapshot
codex_windows.discover = lambda **_: codex_windows.WindowSnapshot({}, True)

with socket.socket(fileno=int(sys.argv[1])) as listener:
    host, port = listener.getsockname()
    uvicorn.Server(uvicorn.Config(app.create_app(), host=host, port=port)).run(sockets=[listener])
"""


def _kill(process: subprocess.Popen) -> None:
    if process.poll() is None:
        os.killpg(process.pid, signal.SIGKILL)
        assert process.wait(timeout=10) == -signal.SIGKILL


class Mcp:
    """One connection, carrying project scope and the MCP session id only."""

    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client
        self.request_ids = count(2)

    async def call(self, tool: str, **arguments) -> dict:
        response = await _call(self.client, next(self.request_ids), tool, arguments)
        result = response["result"]
        assert not result.get("isError"), result
        return result["structuredContent"]


class ChannelOS:
    def __init__(self, directory: Path, rest: httpx.AsyncClient) -> None:
        self.directory = directory.resolve()
        self.home = self.directory / "home"
        self.database = self.directory / "data" / "aiteam.db"
        self.cwd = self.directory / "work"
        self.rest = rest
        self.api: subprocess.Popen | None = None
        self.hosts: list[subprocess.Popen] = []
        self.url = ""
        self.project_id = ""
        self.cc_config = self.home / "claude-config"
        for folder in (self.database.parent, self.cwd, self.cc_config / "sessions", self.directory / "tmp"):
            folder.mkdir(parents=True)
        self.env = {
            "HOME": str(self.home),
            "CLAUDE_CONFIG_DIR": str(self.cc_config),
            "CODEX_HOME": str(self.home / "codex"),
            "TMPDIR": str(self.directory / "tmp"),
            DATA_DIR_ENV: str(self.database.parent),
            "AITEAM_DB_PATH": str(self.database),
            "PYTHONPATH": str(ROOT / "src"),
            "PATH": os.environ["PATH"],
            "PYTHONNOUSERSITE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "FASTMCP_CHECK_FOR_UPDATES": "off",
            "NO_PROXY": "*",
            CODEX_ENV: str(self.directory / "absent-codex"),
        }

    async def start(self) -> None:
        log_path = self.directory / "api.log"
        with socket.socket() as listener, log_path.open("ab") as log:
            listener.bind((BIND, 0))
            self.url = f"http://{BIND}:{listener.getsockname()[1]}"
            fd = listener.fileno()
            self.api = subprocess.Popen(
                [sys.executable, "-c", API_BOOTSTRAP, str(fd), str(ROOT / "src"), str(self.database)],
                cwd=self.directory, env=self.env, pass_fds=(fd,), stdin=subprocess.DEVNULL,
                stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
            )

        async def health() -> bool:
            while self.api.poll() is None:
                try:
                    response = await self.rest.get(self.url + "/api/mcp/http-readiness", timeout=1)
                    if response.status_code == 200:
                        return True
                except httpx.TransportError:
                    pass
                await asyncio.sleep(0.05)
            return False

        try:
            if await asyncio.wait_for(health(), timeout=60):
                return
        except TimeoutError:
            pass
        raise AssertionError(log_path.read_text(errors="replace")[-6000:])

    async def setup(self, *, center: bool = False) -> None:
        if center:
            write_node_identity(node_file(self.database), new_node_identity("single-name-test", NodeRole.CENTER))
        await self.start()
        settings = await self.request("PUT", "/api/settings/wake-push", {"cc_enabled": False, "codex_enabled": False})
        assert all(not state["live"] for state in settings["hosts"].values()), settings
        self.project_id = (await self.request("POST", "/api/projects", {
            "name": "Single-name acceptance", "root_path": str(self.cwd),
        }))["data"]["id"]

    async def restart(self) -> None:
        old_pid = self.api.pid
        _kill(self.api)
        await self.start()
        assert self.api.pid != old_pid

    def close(self) -> None:
        if self.api is not None:
            _kill(self.api)
        for process in self.hosts:
            _kill(process)
            process.stdin.close()

    async def request(self, method: str, path: str, body: dict | None = None, **kwargs) -> dict:
        response = await self.rest.request(method, self.url + path, json=body, **kwargs)
        response.raise_for_status()
        return response.json()

    @asynccontextmanager
    async def mcp(self):
        async with httpx.AsyncClient(base_url=self.url, trust_env=False, timeout=45) as client:
            await _connect(client, self.cwd)
            yield Mcp(client)
            assert (await client.delete("/mcp/")).status_code == 200

    def rows(self, statement: str, parameters: tuple = ()) -> list[tuple]:
        with closing(sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True)) as connection:
            return connection.execute(statement, parameters).fetchall()

    async def session(self) -> Session:
        session = Session(self, str(uuid4()))
        await session.open(source="startup")
        return session


class Session:
    def __init__(self, channel_os: ChannelOS, session_id: str) -> None:
        self.os = channel_os
        self.id = session_id
        self.process: subprocess.Popen | None = None

    @property
    def transcript(self) -> str:
        return str(self.os.cc_config / "projects" / "-work" / f"{self.id}.jsonl")

    @property
    def headers(self) -> dict[str, str]:
        return {"X-CC-Session-Id": self.id}

    async def open(self, *, source: str) -> None:
        assert self.process is None or self.process.poll() is not None
        self.process = subprocess.Popen(
            [sys.executable, "-I", "-S", "-c", "import sys; sys.stdin.buffer.read()"],
            cwd=self.os.cwd, env=self.os.env, stdin=subprocess.PIPE, start_new_session=True,
        )
        self.os.hosts.append(self.process)
        record = {
            "pid": self.process.pid, "sessionId": self.id, "cwd": str(self.os.cwd),
            "startedAt": int(time() * 1000), "kind": "interactive", "entrypoint": "cli", "status": "idle",
            "name": f"acceptance-{self.id}",
        }
        path = self.os.cc_config / "sessions" / f"{self.process.pid}.json"
        path.write_text(json.dumps(record), encoding="utf-8")
        await self.event("SessionStart", source=source)

    def kill(self) -> None:
        assert self.process.poll() is None
        _kill(self.process)

    async def event(self, name: str, **payload) -> dict:
        return await self.os.request("POST", "/api/hooks/event", {
            "hook_event_name": name, "session_id": self.id, "cwd": str(self.os.cwd),
            "transcript_path": self.transcript, **payload,
        })

    async def declare(self, rpc: Mcp, **arguments) -> dict:
        call = {"tool_name": CC_TOOL, "tool_input": arguments, "tool_use_id": uuid4().hex}
        await self.event("PreToolUse", **call)
        answer = await rpc.call("channel_identity", **arguments)
        await self.event("PostToolUse", **call, tool_response=[{"type": "text", "text": json.dumps(answer)}])
        return answer

    async def roster(self) -> dict:
        response = await self.os.request(
            "GET", "/api/channels/identities", headers=self.headers,
            params={"project_id": self.os.project_id, "include_history": "true"},
        )
        return next(row for row in response["data"]["items"] if row["is_you"])

    async def prompt(self) -> dict:
        return await self.os.request("POST", "/api/notices/pending", {
            "host": "cc", "event": "UserPromptSubmit", "session_id": self.id, "cwd": str(self.os.cwd),
            "transcript_path": self.transcript, "facts": {"entrypoint": "cli", "fallback_language": "zh"},
        })
