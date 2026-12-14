"""信道单名设计 §8A6、7。使用实际 Hook 接收端和隔离的 API 进程。"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime

import httpx
import pytest

from .machine import API_TIMEOUT, SESSION_HEADER, Machine, tool_call, tool_result

pytestmark = pytest.mark.skipif(os.name != "posix", reason="需要传递监听 fd 和 SIGKILL")

CHANNEL = "team:single-name-faults"
NAME = "single-name-claim"
READ_CURSOR = f"/api/channels/{CHANNEL}/read-cursor"
PLACEHOLDER_WATERMARK = "2000-01-01 00:00:00.000000"
CONTENDERS = 48
# 生产中间件的 5 个 Hook 写入槽。所有请求同时发出，首批在查名后会合。
HOOK_LANE = 5


@pytest.fixture
def machine(tmp_path):
    live = Machine(tmp_path)
    try:
        live.start()
        yield live
    finally:
        live.stop()


def _data(response: httpx.Response) -> dict:
    response.raise_for_status()
    return response.json()["data"]


def _send(live, project_id, reader):
    return _data(live.client.post(f"/api/channels/{CHANNEL}/messages", json={
        "sender": "fixture", "content": f"待阅读的 {reader} 消息",
        "mentions": [reader], "project_id": project_id,
    }))


def _cursors(db, project_id) -> dict[str, str]:
    with closing(sqlite3.connect(db)) as conn:
        return dict(conn.execute(
            "SELECT reader, last_read_at FROM channel_read_cursors WHERE channel = ? AND project_id = ?",
            (CHANNEL, project_id),
        ))


def _set_cursor_tripwire(db, project_id, readers) -> None:
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executemany(
            "INSERT INTO channel_read_cursors (reader, channel, project_id, last_read_at) VALUES (?, ?, ?, ?)",
            [(reader, CHANNEL, project_id, PLACEHOLDER_WATERMARK) for reader in readers],
        )
        for operation in ("INSERT", "UPDATE"):
            conn.execute(f"""
                CREATE TRIGGER note_cursor_{operation} AFTER {operation} ON channel_read_cursors
                BEGIN
                    SELECT record_first_cursor_write(NEW.reader, NEW.last_read_at);
                END
            """)
            conn.execute(f"""
                CREATE TRIGGER pause_cursor_{operation} BEFORE {operation} ON channel_read_cursors
                BEGIN
                    SELECT pause_before_next_cursor(NEW.reader);
                END
            """)


def _remove_cursor_tripwire(db) -> None:
    with closing(sqlite3.connect(db)) as conn, conn:
        for prefix in ("note", "pause"):
            for operation in ("INSERT", "UPDATE"):
                conn.execute(f"DROP TRIGGER {prefix}_cursor_{operation}")


def _prepare_unread(live, project_id) -> tuple[str, str]:
    session = str(uuid.uuid4())
    live.register_session(session)
    live.run_hook("SessionStart", session, source="startup")
    roster = _data(live.client.get("/api/channels/identities", params={
        "project_id": project_id, "include_history": True,
    }))["items"]
    (row,) = roster
    assert row["presence"] == "present"
    default_name = row.get("name") or row["base_name"]
    first = _send(live, project_id, default_name)

    call = tool_call(NAME)
    live.run_hook("PreToolUse", session, **call)
    check = live.client.get("/api/channels/identity/check", headers={SESSION_HEADER: session}, params={"name": NAME})
    live.run_hook("PostToolUse", session, **call, tool_response=tool_result(check))
    second = _send(live, project_id, NAME)
    return default_name, max(first["created_at"], second["created_at"])


def _interrupt_ack(live, ack) -> tuple[int, dict]:
    first = live.tmp / "first-cursor.json"
    paused = live.tmp / "second-cursor-ready"
    with ThreadPoolExecutor() as pool:
        pending = pool.submit(live.client.post, READ_CURSOR, json=ack)
        deadline = time.monotonic() + 15
        while not paused.exists() and not pending.done() and time.monotonic() < deadline:
            time.sleep(0.02)
        if not paused.exists():
            evidence = first.read_text(encoding="utf-8") if first.exists() else "没有水位写入"
            pytest.fail(f"一次清零未写到第二个名字。第一行记录={evidence}\n"
                        f"{live.log.read_text(encoding='utf-8')[-3500:]}")
        written = json.loads(first.read_text(encoding="utf-8"))
        pid = live.kill()
        with pytest.raises((httpx.RemoteProtocolError, httpx.ReadError)):
            pending.result(timeout=5)
    return pid, written


def _unread(live, project_id) -> int:
    return _data(live.client.get("/api/channels/unread", params={"reader": NAME, "project_id": project_id}))["total"]


def test_ack_interrupted_after_first_cursor_write(machine):
    # Given 同一频道中会话的两个名字各有一条未读和已有水位。
    live = machine
    project_id = live.create_project()
    default_name, last_read_at = _prepare_unread(live, project_id)
    readers = {default_name, NAME}
    ack = {"reader": NAME, "project_id": project_id, "last_read_at": last_read_at}
    live.stop()
    _set_cursor_tripwire(live.db, project_id, readers)
    live.start("ack")

    # When 第一行更新后、事务仍未提交时，SIGKILL 后重启真实 API。
    pid, written = _interrupt_ack(live, ack)
    expected = datetime.fromisoformat(last_read_at).strftime("%Y-%m-%d %H:%M:%S.%f")
    assert written["reader"] in readers and written["last_read_at"] == expected
    live.stop()
    _remove_cursor_tripwire(live.db)
    live.start()
    assert live.process.pid != pid
    restarted = _cursors(live.db, project_id)
    total = _unread(live, project_id)
    print(f"A6 已杀 API pid={pid}，重启 pid={live.process.pid}，第一行={written}，恢复水位={restarted}，未读={total}")

    # Then 两个水位一起回滚；下一次清零跨请求查得两个水位一同推进。
    assert restarted == dict.fromkeys(readers, PLACEHOLDER_WATERMARK)
    assert _data(live.client.post(READ_CURSOR, json=ack))["advanced"] is True
    retried = _cursors(live.db, project_id)
    remaining = _unread(live, project_id)
    print(f"A6 重试后的水位={retried}，未读={remaining}")
    assert retried == dict.fromkeys(readers, expected)
    assert (total, remaining) == (2, 0)


def _remove_name_primary_key(db) -> None:
    """撤约束后生产的查名与 INSERT 仍走原路径，只有数据库不再裁决。"""
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        (schema,) = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'channel_session_names'",
        ).fetchone()
        without_key, matches = re.subn(r",\s*PRIMARY KEY\s*\(project_id,\s*name\)", "", schema)
        assert matches == 1, schema
        indexes = list(conn.execute(
            "SELECT sql FROM sqlite_master WHERE tbl_name = 'channel_session_names' "
            "AND sql IS NOT NULL AND type = 'index'",
        ))
        conn.execute("ALTER TABLE channel_session_names RENAME TO keyed_channel_session_names")
        conn.execute(without_key)
        conn.execute("INSERT INTO channel_session_names SELECT * FROM keyed_channel_session_names")
        conn.execute("DROP TABLE keyed_channel_session_names")
        for (index_sql,) in indexes:
            conn.execute(index_sql)
        assert not any(row[5] for row in conn.execute("PRAGMA table_info(channel_session_names)"))


async def _post_race(client, live, sessions) -> None:
    async def hook(event, session, **fields):
        (await client.post("/api/hooks/event", json=live.hook_payload(event, session, **fields))).raise_for_status()

    await asyncio.gather(*(hook("SessionStart", session, source="startup") for session in sessions))
    call = tool_call(NAME)
    await asyncio.gather(*(hook("PreToolUse", session, **call) for session in sessions))
    receipts = await asyncio.gather(*(client.get(
        "/api/channels/identity/check", headers={SESSION_HEADER: session}, params={"name": NAME},
    ) for session in sessions))
    # 真实查询回执随各自的 PostToolUse 一起交还 Hook 接收端。
    await asyncio.gather(*(hook("PostToolUse", session, **call, tool_response=tool_result(receipt))
                           for session, receipt in zip(sessions, receipts, strict=True)))


def _claim_results(db, project_id) -> tuple[list[str], dict]:
    with closing(sqlite3.connect(db)) as conn:
        holders = [session for (session,) in conn.execute(
            "SELECT session_id FROM channel_session_names WHERE project_id = ? AND name = ?", (project_id, NAME),
        )]
        outcomes = {session: (state, reason) for session, state, reason in conn.execute(
            "SELECT session_id, state, reason FROM channel_identity_declarations "
            "WHERE project_id = ? AND want_name = ?",
            (project_id, NAME),
        )}
    return holders, outcomes


async def test_48_live_claims_have_one_winner(machine):
    # Given 48 个在场会话，目标名字可取。反向实验只撤这个临时库的主键。
    live = machine
    project_id = live.create_project()
    sessions = [str(uuid.uuid4()) for _ in range(CONTENDERS)]
    for session in sessions:
        live.register_session(session)
    live.stop()
    if os.environ.get("SINGLE_NAME_REVERSE_RACE") == "1":
        _remove_name_primary_key(live.db)
    live.start("race", name=NAME, participants=HOOK_LANE)

    # When 48 路真正的 HTTP 请求同时提交声明完成事件。
    async with httpx.AsyncClient(base_url=live.base, timeout=API_TIMEOUT, trust_env=False) as client:
        await _post_race(client, live, sessions)
    assert f"抢名同步点达到 {HOOK_LANE} 路" in live.log.read_text(encoding="utf-8")

    # Then 从新开的 SQLite 连接查一位赢家和 47 次「对方在场」。
    holders, outcomes = _claim_results(live.db, project_id)
    assert set(outcomes) == set(sessions), outcomes
    applied = {session for session, (state, _) in outcomes.items() if state == "applied"}
    refused = {session for session, outcome in outcomes.items() if outcome == ("rejected", "name_held")}
    print(f"A7 提交={len(sessions)}，首批并行查名={HOOK_LANE}，持有={len(holders)}，"
          f"成功={len(applied)}，在场拒绝={len(refused)}")
    assert len(holders) == 1, f"{len(holders)} 位持有者，有且只能有一个"
    assert applied == set(holders)
    assert refused == set(sessions) - applied
    notice = live.client.post("/api/notices/pending", json={
        "host": "cc", "event": "UserPromptSubmit", "session_id": min(refused), "cwd": str(live.project),
        "facts": {"entrypoint": "cli", "fallback_language": "zh"},
    })
    notice.raise_for_status()
    model_text = notice.json()["model_text"]
    assert NAME in model_text and "在场" in model_text, model_text
