"""实进程夹具。子进程从空白宿主环境启动，HTTP 只连接已绑定的临时端口。"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "plugin/hooks/send_event.py"
TOOL = "mcp__ai-team-os__channel_identity"
SESSION_HEADER = "X-CC-Session-Id"
API_TIMEOUT = 30


class Machine:
    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.project = tmp_path / "project"
        self.project.mkdir()
        self.db = tmp_path / "core.db"
        self.log = tmp_path / "api.log"
        self.config = tmp_path / "cc-config"
        (self.config / "sessions").mkdir(parents=True)
        data = tmp_path / "data"
        data.mkdir()
        (data / "wake_config.json").write_text(json.dumps({
            "wake_push_cc_enabled": False, "wake_push_codex_enabled": False,
        }), encoding="utf-8")
        home = tmp_path / "home"
        home.mkdir()
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": str(home),
            "CLAUDE_CONFIG_DIR": str(self.config),
            "CODEX_HOME": str(tmp_path / "codex-home"),
            "XDG_STATE_HOME": str(tmp_path / "state"),
            "XDG_CACHE_HOME": str(tmp_path / "cache"),
            "AITEAM_DATA_DIR": str(data),
            "AITEAM_DB_PATH": str(self.db),
            "PYTHONPATH": str(ROOT / "src"),
            "PYTHONDONTWRITEBYTECODE": "1",
            "TMPDIR": str(tmp_path),
            "NO_PROXY": "127.0.0.1,localhost",
        }
        self.process = None
        self.client = None

    def start(self, mode="", *, name="", participants=0):
        assert self.process is None
        with socket.socket() as listener, self.log.open("a", encoding="utf-8") as output:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = listener.getsockname()[1]
            self.base = f"http://127.0.0.1:{port}"
            self.env["AITEAM_API_URL"] = self.base
            self.process = subprocess.Popen(
                [sys.executable, str(ROOT / "tests/integration/single_name_faults/serve.py"),
                 str(listener.fileno()), mode, name, str(participants)],
                cwd=self.tmp, env=self.env, pass_fds=(listener.fileno(),),
                stdout=output, stderr=subprocess.STDOUT,
            )
        self.client = httpx.Client(base_url=self.base, timeout=API_TIMEOUT, trust_env=False)
        until = time.monotonic() + API_TIMEOUT
        while self.process.poll() is None and time.monotonic() < until:
            try:
                response = self.client.get("/api/health", timeout=0.5)
                if response.json().get("status") == "ok":
                    assert str(ROOT / "src/aiteam/api/app.py") in self.log.read_text(encoding="utf-8")
                    return
            except (httpx.HTTPError, ValueError):
                pass
            time.sleep(0.05)
        raise AssertionError(f"隔离 API 未就绪\n{self.log.read_text(encoding='utf-8')}")

    def stop(self):
        if self.process is None:
            return
        with closing(self.client):
            if self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=5)
        self.process = None
        self.client = None

    def kill(self) -> int:
        pid = self.process.pid
        self.process.kill()
        assert self.process.wait(timeout=5) == -signal.SIGKILL
        return pid

    def create_project(self) -> str:
        response = self.client.post("/api/projects", json={
            "name": "single-name-faults", "root_path": str(self.project),
        })
        response.raise_for_status()
        return response.json()["data"]["id"]

    def register_session(self, session_id):
        # 形同 Claude Code 的 session registry，由 API 对真实 pid 做在场判定。
        (self.config / "sessions" / f"{session_id}.json").write_text(json.dumps({
            "pid": os.getpid(), "sessionId": session_id, "cwd": str(self.project),
            "startedAt": int(time.time() * 1000), "kind": "interactive", "entrypoint": "cli", "status": "idle",
        }), encoding="utf-8")

    def hook_payload(self, event, session_id, **fields):
        return {
            "hook_event_name": event, "session_id": session_id, "cwd": str(self.project),
            "transcript_path": str(self.config / "projects" / "-project" / f"{session_id}.jsonl"),
            **fields,
        }

    def run_hook(self, event, session_id, **fields):
        result = subprocess.run(
            [sys.executable, str(SCRIPT), event], cwd=self.tmp, env=self.env,
            input=json.dumps(self.hook_payload(event, session_id, **fields)),
            text=True, capture_output=True, timeout=10, check=True,
        )
        assert not result.stderr, result.stderr


def tool_call(name: str) -> dict:
    return {
        "tool_name": TOOL, "tool_use_id": "single-name-declaration", "tool_input": {"name": name},
    }


def tool_result(response: httpx.Response) -> list[dict]:
    response.raise_for_status()
    assert response.json()["data"]["verdict"] == "pending", response.text
    return [{"type": "text", "text": response.text}]
