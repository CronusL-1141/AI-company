"""The session start against a real API whose request lane is full (review finding B1).

/api/health is exempt from the API's concurrency guard and answers at once while
every database route queues. A start must read that as "not ready" (owed to the
next prompt), never as "this directory is not registered": the first prompt once
the lane is free brings the brief with the direction memories.

A real uvicorn API on a free port, its own HOME and database (LiveAPI); four
requests whose body never arrives hold the lane's slots. Nothing reaches port 8000.
"""

from __future__ import annotations

import json
import socket
import time

from .test_user_notice_hooks_live import LiveAPI, _context, _project

MEMORY = "LANE-FULL-DIRECTION-MEMORY 必达"


def test_a_full_request_lane_leaves_the_start_owed_not_unregistered(tmp_path):
    live = LiveAPI(tmp_path)
    live.start()
    held: list[socket.socket] = []
    try:
        project = _project(live)
        assert live.client.post("/api/projects", json={"name": "lane", "root_path": str(project)}).status_code == 201
        assert live.client.post("/api/memories", json={"scope": "global", "kind": "constraint",
                                                       "content": MEMORY}).json().get("success")
        for _ in range(4):  # the guard waits for each body: every slot of the lane stays taken
            lane = socket.create_connection(("127.0.0.1", live.port))
            lane.sendall(b"POST /api/projects HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
                         b"Content-Length: 64\r\n\r\n{")
            held.append(lane)
        time.sleep(0.3)
        assert live.client.get("/api/health", timeout=2).status_code == 200, "health still answers"

        for source in ("startup", "compact"):
            start = live.start_hook(f"lane-{source}", source, project)
            text = json.dumps(start, ensure_ascii=False)
            assert "OS 服务正在启动" in start.get("systemMessage", ""), start
            assert "未注册" not in text and "project_create" not in text, "a busy API is not an unregistered directory"
        for lane in held:
            lane.close()
        held.clear()
        time.sleep(0.5)
        for source in ("startup", "compact"):
            context = _context(live.prompt_hook(f"lane-{source}", project))
            assert MEMORY in context and "协议：有可交接进展用 task_memo_add" in context, context[:300]
    finally:
        for lane in held:
            lane.close()
        live.stop()
        live.client.close()
