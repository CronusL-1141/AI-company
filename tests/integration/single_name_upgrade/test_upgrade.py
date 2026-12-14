"""A11 的真实 API 验收，旧库由冻结 SQL 重建，不依赖 Git 历史。"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from tests.integration.test_user_notice_hooks_live import LiveAPI

FIXTURE = Path(__file__).parent
PROJECT = "00000000-0000-4000-8000-000000000001"
TASK = "1234abcd-0000-4000-8000-000000000001"
CC_A = "upgrade-cc-a"
CODEX_B = "upgrade-codex-b"
CC_C = "upgrade-cc-c"
CC_A_BASE = "cc-upgrade-a000"
CC_A_NAME = "upgrade-review"
CODEX_B_BASE = "codex-upgrade-b000"
CC_C_BASE = "cc-upgrade-c000"
CC_SHARED = "leader-cc"
CODEX_SHARED = "leader-codex"
TASK_NAME = "task-1234abcd"
ORPHAN = "never-held"


def rebuild_legacy_database(database: Path) -> None:
    """把冻结的结构和合成旧数据加载到一个空库。"""
    with closing(sqlite3.connect(database)) as connection:
        for name in ("legacy_schema.sql", "legacy_rows.sql"):
            connection.executescript((FIXTURE / name).read_text(encoding="utf-8"))


def rows(database: Path, sql: str) -> list[tuple]:
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as connection:
        return connection.execute(sql).fetchall()


def message_bytes(database: Path) -> bytes:
    """含 JSON 列原始字符串的全表序列化，固定顺序便于逐字节比较。"""
    messages = rows(database, "SELECT * FROM channel_messages ORDER BY id")
    return json.dumps(messages, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def cursors(database: Path) -> list[tuple]:
    return rows(database, "SELECT * FROM channel_read_cursors ORDER BY reader, channel, project_id")


@pytest.fixture
def machine(tmp_path):
    database = tmp_path / "core.db"
    rebuild_legacy_database(database)
    api = LiveAPI(tmp_path)
    api.env["FASTMCP_CHECK_FOR_UPDATES"] = "off"
    try:
        yield api, database
    finally:
        api.stop()
        api.client.close()


def request(api: LiveAPI, method: str, path: str, **kwargs) -> dict:
    response = api.client.request(method, path, **kwargs)
    response.raise_for_status()
    return response.json()


def unread(api: LiveAPI, reader: str) -> dict:
    return request(api, "GET", "/api/channels/unread", params={
        "project_id": PROJECT, "reader": reader,
    })["data"]


def prompt(api: LiveAPI, session: str, host: str, reader: str, context: str) -> dict:
    return request(api, "POST", "/api/notices/pending", json={
        "host": host,
        "event": "UserPromptSubmit",
        "session_id": session,
        "project_id": PROJECT,
        "reader": reader,
        "context_gen": context,
    })


def test_start_backfills_the_frozen_task_and_keeps_history_byte_for_byte(machine):
    api, database = machine
    old_messages = message_bytes(database)
    old_cursors = cursors(database)
    assert len(rows(database, "SELECT id FROM channel_messages")) == 10
    assert len(old_cursors) == 3

    api.start()
    sql = "SELECT session_id, task_id, project_id, active, applied_at, source FROM channel_session_tasks"
    expected = [(CC_A, TASK, PROJECT, 1, "2024-07-01 00:03:00.000000", "upgrade")]
    assert message_bytes(database) == old_messages
    assert cursors(database) == old_cursors
    assert rows(database, "SELECT task_id FROM channel_session_identities WHERE session_id = 'upgrade-cc-a'") == [
        (TASK,),
    ]
    assert rows(database, sql) == expected
    api.restart()
    assert rows(database, sql) == expected
    assert message_bytes(database) == old_messages
    assert cursors(database) == old_cursors


def test_start_closes_outstanding_per_name_notices_once(machine):
    api, database = machine
    sql = "SELECT key, status, cleared_at FROM notices ORDER BY key"
    old = rows(database, sql)
    assert [status for _, status, _ in old].count("active") == 2

    api.start()
    closed = rows(database, sql)
    assert [key for key, _, _ in closed] == [key for key, _, _ in old]
    assert all(status == "cleared" and cleared_at for _, status, cleared_at in closed)

    api.restart()
    assert rows(database, sql) == closed


def test_old_mentions_appear_in_the_right_session_and_ack_survives_restart(machine):
    api, database = machine
    old_messages = message_bytes(database)
    api.start()

    assert {name: unread(api, name)["total"] for name in (CC_A_BASE, CC_A_NAME, CODEX_B_BASE, CC_C_BASE)} == {
        CC_A_BASE: 4, CC_A_NAME: 4, CODEX_B_BASE: 2, CC_C_BASE: 1,
    }
    assert unread(api, ORPHAN)["total"] == 1

    cc_prompt = prompt(api, CC_A, "cc", CC_SHARED, "seen-before-upgrade")
    assert "unread legacy task" in cc_prompt["model_text"]
    assert "unread legacy shared CC" in cc_prompt["model_text"]
    assert "unread legacy shared Codex" not in cc_prompt["model_text"]
    assert "never held name" not in cc_prompt["model_text"]
    codex_prompt = prompt(api, CODEX_B, "codex", CODEX_SHARED, "seen-before-upgrade")
    assert "unread legacy shared Codex" in codex_prompt["model_text"]
    assert "unread legacy task" not in codex_prompt["model_text"]

    for reader in (CC_A_NAME, CODEX_B_BASE):
        for channel in unread(api, reader)["channels"]:
            path = f"/api/channels/{channel['channel']}"
            fetched = request(api, "GET", f"{path}/messages")["data"]
            last_read_at = max(row["created_at"] for row in fetched)
            request(api, "POST", f"{path}/read-cursor", json={
                "project_id": PROJECT, "reader": reader, "last_read_at": last_read_at,
            })
    api.restart()
    for reader in (CC_A_NAME, CODEX_B_BASE, CC_C_BASE, TASK_NAME, CC_SHARED):
        assert unread(api, reader)["total"] == 0, reader
    assert unread(api, ORPHAN)["total"] == 1
    for session, host, shared in ((CC_A, "cc", CC_SHARED), (CODEX_B, "codex", CODEX_SHARED)):
        assert "unread legacy" not in prompt(api, session, host, shared, "next-context")["model_text"]
    assert message_bytes(database) == old_messages
