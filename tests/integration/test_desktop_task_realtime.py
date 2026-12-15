"""Two clients sharing a task wall receive one copy of each committed change."""

from __future__ import annotations

from contextlib import contextmanager

import pytest

from aiteam.config import settings


@pytest.fixture(autouse=True)
def private_home(tmp_path, monkeypatch):
    for key in ("HOME", "USERPROFILE", "AITEAM_DATA_DIR", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "TMPDIR", "TMP", "TEMP"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.setenv("AITEAM_DB_PATH", str(tmp_path / "fixture.db"))
    monkeypatch.delenv("AITEAM_API_URL", raising=False)
    monkeypatch.setattr(settings, "SLACK_WEBHOOK_URL", "")


@contextmanager
def subscribers(client):
    with (client.websocket_connect("ws://127.0.0.1/ws/events") as browser,
          client.websocket_connect("ws://127.0.0.1/ws/events") as window):
        for socket in (window, browser):
            for pattern in ("*", "task.*"):
                socket.send_json({"type": "subscribe", "channel": pattern})
                assert socket.receive_json()["action"] == "subscribe"
        yield browser, window


def received(socket):
    # The acknowledgement is an ordered boundary after the HTTP response, even for a missing event.
    socket.send_json({"type": "subscribe", "channel": "task.*"})
    messages = []
    for _ in range(20):
        msg = socket.receive_json()
        if msg.get("action") == "subscribe":
            return messages
        if msg["type"] == "event" and msg["event_type"].startswith("task."):
            messages.append((msg["event_type"], msg["data"]))
    pytest.fail("Task event stream did not reach the boundary")


def project(client, tmp_path):
    response = client.post("/api/projects", json={"name": "Two views", "root_path": str(tmp_path)})
    return "/api/projects/" + response.raise_for_status().json()["data"]["id"] + "/tasks"


def test_create_edit_and_complete_are_visible_once_in_each_client(integration_client, tmp_path):
    with integration_client as client, subscribers(client) as sockets:
        tasks = project(client, tmp_path)
        create = {"title": "first", "description": "private body", "cc_task_id": "cc-unique"}
        task = client.post(tasks, json=create).raise_for_status().json()["data"]
        key = task["id"]
        assert client.post(tasks, json=create).json()["data"]["id"] == key
        path = f"/api/tasks/{key}"
        client.put(path, json={"title": "second"}).raise_for_status()
        assert client.get(path).json()["data"]["title"] == "second"
        client.put(path + "/complete", json={}).raise_for_status()
        assert client.get(path).json()["data"]["status"] == "completed"
        for socket in sockets:
            events = received(socket)
            assert [(kind, data["task_id"]) for kind, data in events] == [
                ("task.created", key), ("task.updated", key), ("task.status_changed", key), ("task.completed", key),
            ]
            assert "private body" not in str(events)
        # Repository transactions already wrote both updates. A broadcast must not duplicate those events.
        updates = client.get("/api/events", params={"type": "task.updated"}).raise_for_status().json()
        assert len([item for item in updates["data"] if item["data"]["task_id"] == key]) == 2


def test_batch_replay_and_refused_updates_do_not_signal_another_change(integration_client, tmp_path):
    with integration_client as client, subscribers(client) as sockets:
        tasks = project(client, tmp_path)
        entries = [{"title": text, "key": text} for text in ("one", "two")]
        body = {"tasks": entries, "idempotency_key": "two-items"}
        created = client.post(tasks + "/batch", json=body).raise_for_status().json()
        ids = [task["id"] for task in created["data"]["tasks"]]
        assert client.post(tasks + "/batch", json=body).json()["data"]["replayed"]
        path = f"/api/tasks/{ids[0]}"
        assert client.put(path, json={"expected_revision": 42, "title": "stale"}).status_code == 409
        assert client.put(path, json={}).status_code == 200
        for socket in sockets:
            changes = received(socket)
            assert len(changes) == 1 and changes[0][0] == "task.created"
            assert changes[0][1]["task_ids"] == ids
