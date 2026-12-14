"""Exercise the REST inbox independently of MCP messaging."""

import sqlite3
from contextlib import closing

import httpx

from aiteam.storage.channel_identities import ChannelIdentityStore
from aiteam.storage.connection import close_db
from aiteam.types import ChannelSessionIdentity, HarnessId

from .test_mcp_process_groups import _isolated_mcp

CHANNEL_PATH = "/api/channels/team:inbox-contract"


def _send_message(client: httpx.Client, project: str, content: str) -> str:
    response = client.post(f"{CHANNEL_PATH}/messages", json={
        "project_id": project, "sender": "peer", "mentions": ["reader"], "content": content,
    })
    assert response.status_code == 201, response.text
    return response.json()["data"]["id"]


def _read_data(client: httpx.Client, path: str, params: dict):
    response = client.get(path, params=params)
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def test_inbox_pages_stay_in_project_and_do_not_ack(tmp_path):
    database = tmp_path / "data" / "aiteam.db"
    with _isolated_mcp(tmp_path, "autostart") as (_, _, _, port, _):
        store = ChannelIdentityStore(f"sqlite+aiosqlite:///{database}")
        try:
            for project in ("project-a", "project-b"):
                identity = ChannelSessionIdentity(session_id=f"session-{project}", harness=HarnessId.CODEX,
                                                  project_id=project, base_name="reader")
                assert await store.create(identity) == "created"
        finally:
            await close_db()
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
            first_id = _send_message(client, "project-a", "First in A")
            _send_message(client, "project-b", "Same channel in B")
            second_id = _send_message(client, "project-a", "Second in A")
            scope = {"project_id": "project-a", "reader": "reader"}
            params = scope | {"sender": "peer", "limit": 1}
            inbox_path = f"{CHANNEL_PATH}/inbox"
            unread_path = "/api/channels/unread"
            assert _read_data(client, unread_path, scope)["total"] == 2

            first = _read_data(client, inbox_path, params | {"since": "2020-01-01T00:00:00Z"})
            assert [message["id"] for message in first["messages"]] == [first_id]
            assert first["has_more"] is True
            continuation = params | {"cursor": first["next_cursor"]}
            second = _read_data(client, inbox_path, continuation)
            assert [message["id"] for message in second["messages"]] == [second_id]
            assert second["has_more"] is False
            assert _read_data(client, unread_path, scope)["total"] == 2
            rejected = client.get(inbox_path, params=continuation | {"project_id": "project-b"})
            assert rejected.status_code == 400, rejected.text

            # Simulate the retention of other messages after removing this cursor's anchor.
            with closing(sqlite3.connect(database)) as db, db:
                db.execute("DELETE FROM channel_messages WHERE id = ?", (first_id,))
            expired = client.get(inbox_path, params=continuation)
            assert expired.status_code == 409, expired.text
            assert expired.json()["detail"] == "cursor_expired"
