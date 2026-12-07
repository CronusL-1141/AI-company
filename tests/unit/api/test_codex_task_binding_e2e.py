"""Codex task binding on a task with a long memo history: real uvicorn, the adapter as Codex runs it.

The Codex SubagentStart adapter verifies a task binding with one GET /api/tasks/{id}
and reads at most 64KB of it. That route folded every valid memo into config.memo,
so a long memo history alone could pass 64KB, and the task was then refused without
a word: no binding context, no error (on 12-06 six open tasks passed it, counting
body and memos together). The adapter only needs the id and the project, and now
asks the route to leave the memo view out. A body that alone passes 64KB is not
covered.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from testlib import home_env, http_bytes, http_json

ROOT = Path(__file__).resolve().parents[3]
ADAPTER = ROOT / "plugin" / "harness" / "codex" / "hooks" / "inject_subagent_context_codex.py"
ADAPTER_RESPONSE_CAP = 65_536


@pytest.fixture()
def long_task(hook_server, tmp_path):
    """A task whose valid memos alone pass the adapter's 64KB cap, written one request each."""
    port, database, _ = hook_server
    api = f"http://127.0.0.1:{port}"
    _, project = http_json(api, "POST", "/api/projects", {"name": "binding", "root_path": str(tmp_path)})
    pid = project["data"]["id"]
    _, task = http_json(api, "POST", f"/api/projects/{pid}/tasks", {"title": "长 memo 任务"})
    tid = task["data"]["id"]
    for i in range(12):
        status, _ = http_json(api, "POST", f"/api/tasks/{tid}/memo",
                              {"content": f"第{i}条 " + "改动与验证细节" * 450, "type": "progress"})
        assert status == 200
    return {"api": api, "database": database, "pid": pid, "tid": tid}


def test_task_read_can_leave_the_memo_view_out(long_task):
    api, tid, database = long_task["api"], long_task["tid"], long_task["database"]
    # A frozen pre-v2 archive in config.memo is part of the memo view too.
    con = sqlite3.connect(database)
    try:
        with con:
            con.execute("UPDATE tasks SET config = ? WHERE id = ?",
                        (json.dumps({"memo": [{"content": "冻结档案"}], "keep": 1}), tid))
    finally:
        con.close()

    status, raw = http_bytes(api, "GET", f"/api/tasks/{tid}")
    full, full_size = json.loads(raw), len(raw)
    assert status == 200 and len(full["data"]["config"]["memo"]) == 12
    assert full_size > ADAPTER_RESPONSE_CAP

    status, raw = http_bytes(api, "GET", f"/api/tasks/{tid}?include_memos=false")
    lean, lean_size = json.loads(raw), len(raw)
    assert status == 200
    config = lean["data"]["config"]
    assert "memo" not in config, sorted(config)
    assert config == {"keep": 1}
    assert lean_size < ADAPTER_RESPONSE_CAP
    for field in ("id", "project_id", "title", "revision", "status"):
        assert lean["data"][field] == full["data"][field]


def test_codex_adapter_binds_a_task_with_a_long_memo_history(long_task, tmp_path):
    home = tmp_path / "home"
    data = home / ".aiteam"
    data.mkdir(parents=True)
    env = {key: value for key, value in os.environ.items()
           if key not in {"AITEAM_API_URL", "CLAUDE_PLUGIN_ROOT", "PYTHONPATH"}}
    env.update(home_env(home), AITEAM_DATA_DIR=str(data), AITEAM_API_URL=long_task["api"])
    payload = {"hook_event_name": "SubagentStart", "session_id": "codex-session", "cwd": str(tmp_path),
               "task_id": long_task["tid"], "project_id": long_task["pid"]}

    proc = subprocess.run([sys.executable, str(ADAPTER)], input=json.dumps(payload), capture_output=True,
                          encoding="utf-8", timeout=60, env=env, cwd=str(tmp_path))

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout, f"no document reached the host: {proc.stderr!r}"
    context = json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "派单绑定已核对" in context and f"task_id={long_task['tid']}" in context, context
