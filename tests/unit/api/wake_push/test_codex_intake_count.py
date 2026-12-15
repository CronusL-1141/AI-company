"""The native Codex prompt reports its group's persisted unread count once."""

from uuid import uuid4

from aiteam.api.wake_push.transport import TransportResult
from aiteam.types import HarnessId, WakeStage

from ..identity.world import codex_thread

_PRIVATE_BODY = "Intake fixture: private message body"
_ZH_SUMMARY = "本次唤醒有 2 条未读点名"


async def _send(wake, channel, *mentions):
    response = await wake.client.post(f"/api/channels/{channel}/messages", json={
        "project_id": wake.project_id, "sender": "peer", "content": _PRIVATE_BODY, "mentions": mentions,
    })
    assert response.status_code == 201, response.text
    await wake.settled()
    return response.json()["data"]


async def _prompt(wake, thread, marker, *, reader="", **overrides):
    response = await wake.client.post("/api/notices/pending", json={
        "host": "codex", "event": "UserPromptSubmit", "session_id": thread, "cwd": str(wake.root),
        "reader": reader, "codex_wake_id": marker, "facts": {"fallback_language": "zh"}, **overrides,
    })
    assert response.status_code == 200, response.text
    return response.json()


async def test_first_native_input_counts_unread_messages_and_keeps_the_e10_notice(wake):
    # The same session changes names after one of three channels is acknowledged.
    thread = codex_thread("c101")
    reader = await wake.codex_session(thread)
    transport = wake.transports[HarnessId.CODEX]
    transport.result = TransportResult(WakeStage.WRITTEN, codex_route="queue_only", queue_item_id=str(uuid4()))
    root = await _send(wake, "team:first", reader)
    await _send(wake, "team:second", reader)
    await wake.read_as("codex", thread, "team:first", tool="channel_read_ack",
                       reader=reader, last_read_at=root["created_at"])
    await wake.declare(thread, codex=True, name="new-inbox")
    await _send(wake, "team:third", "new-inbox")
    [(_, push)] = transport.delivered
    marker = push.codex_wake_id
    await wake.restart()

    # When the native prompt reports that wake ID, the note has the original
    # starting channel and two unique unread messages. E10 still gives its own note.
    response = await _prompt(wake, thread, marker, reader=reader)
    model = response["model_text"]
    assert model.count(_ZH_SUMMARY) == 1
    assert f'channel_read(channel="team:first", wake_id="{marker}", limit=200)' in model
    assert "wake_offset" in model and f'project_id="{wake.project_id}"' in model
    assert "逐个频道读完后清零" in model
    [intake] = [note for note in model.split("\n\n") if _ZH_SUMMARY in note]
    assert _PRIVATE_BODY not in intake
    assert 'reader="new-inbox"' in intake and "wake_reader" not in intake
    assert "每个实际返回的频道只调用一次" in intake

    # Then the count cannot be repeated after reopening the database, and receipt
    # of the pointer has not moved the readers' cursors for the other channels.
    await wake.restart()
    assert _ZH_SUMMARY not in (await _prompt(wake, thread, marker, reader=reader))["model_text"]
    page = await wake.get("/api/channels/team:first/messages", project_id=wake.project_id, wake_id=marker)
    assert [message["channel"] for message in page] == ["team:second", "team:third"]
    assert {row["stage"] for row in wake.rows()} == {"delivered"}
    assert all(row["body_sent"] == 0 for row in wake.rows())
    for item in page:
        await wake.read_as("codex", thread, item["channel"], tool="channel_read_ack",
                           reader="new-inbox", last_read_at=item["created_at"])
    assert await wake.get("/api/channels/team:first/messages", project_id=wake.project_id, wake_id=marker) == []


async def test_other_scope_and_manual_prompts_do_not_consume_a_wake(wake):
    # Given a native pointer for one project and root thread.
    thread = codex_thread("c102")
    reader = await wake.codex_session(thread)
    other_thread = codex_thread("c103")
    await wake.codex_session(other_thread)
    other_root = wake.tmp_path / "other-project"
    other_root.mkdir()
    other = await wake.repo.create_project(name="other", root_path=str(other_root))
    transport = wake.transports[HarnessId.CODEX]
    transport.result = TransportResult(WakeStage.WRITTEN, codex_route="queue_only", queue_item_id=str(uuid4()))
    await _send(wake, "team:single", reader)
    [(_, push)] = transport.delivered
    marker = push.codex_wake_id

    # When another scope, root, hook event, wake ID or host submits a prompt.
    scope = {"cwd": str(other_root), "project_id": wake.project_id}
    for wrong_root, wrong_marker, overrides in (
        (thread, marker, {"project_id": other.id}),
        (thread, marker, {"cwd": str(other_root)}),
        (thread, marker, scope),
        (other_thread, marker, {}),
        (thread, str(uuid4()), {}),
        (thread, marker, {"event": "Stop"}),
        (thread, marker, {"host": "cc"}),
        (thread, "", {}),
    ):
        body = await _prompt(wake, wrong_root, wrong_marker, **overrides)
        assert "本次唤醒有" not in body["model_text"], (wrong_root, wrong_marker, overrides)
        assert wake.outcome(reader)[0] == "written"

    # Then only the valid notice fetch reports the count and consumes the pointer.
    # A historical working directory may be unavailable; the original native
    # wake and root still identify the actual project without relying on the cwd.
    body = await _prompt(wake, thread, marker, cwd="", event="SessionStart",
                         facts={"fallback_language": "en"})
    assert body["model_text"].count("This wake has 1 unread mention.") == 1
    assert f'project_id="{wake.project_id}"' in body["model_text"]
    assert wake.outcome(reader)[0] == "delivered"


async def test_native_input_count_survives_a_late_transport_receipt(wake, monkeypatch):
    # Given the native prompt arrives while the sender has only reserved a pointer.
    thread = codex_thread("c104")
    reader = await wake.codex_session(thread)
    responses = []
    queue_item = str(uuid4())

    async def consume_before_transport_finishes(_target, push):
        responses.append(await _prompt(wake, thread, push.codex_wake_id))
        return TransportResult(WakeStage.WRITTEN, codex_route="queue_only", queue_item_id=queue_item)

    # When the sender subsequently stores the queue receipt.
    monkeypatch.setattr(wake.transports[HarnessId.CODEX], "deliver", consume_before_transport_finishes)
    await _send(wake, "team:late", reader)

    # Then the persisted confirmation remains the only one; its read cursor is unset.
    [response] = responses
    assert response["model_text"].count("本次唤醒有 1 条未读点名") == 1
    await wake.restart()
    [row] = wake.rows()
    assert (row["stage"], row["queue_item_id"], row["body_sent"]) == ("delivered", queue_item, 0)
    assert "本次唤醒有" not in (await _prompt(wake, thread, row["codex_wake_id"]))["model_text"]
    [message] = await wake.get("/api/channels/team:late/messages", project_id=wake.project_id,
                               wake_id=row["codex_wake_id"])
    assert message["wake_reader"] == reader


async def test_acknowledging_the_whole_wake_leaves_zero_to_read(wake):
    # Given the only message was explicitly acknowledged before the pointer was taken.
    thread = codex_thread("c105")
    reader = await wake.codex_session(thread)
    message = await _send(wake, "team:read", reader)
    [(_, push)] = wake.transports[HarnessId.CODEX].delivered
    await wake.read_as("codex", thread, "team:read", tool="channel_read_ack",
                       reader=reader, last_read_at=message["created_at"])

    # When the native prompt takes the old pointer, then it reports zero without
    # instructing the recipient to read the already acknowledged message again.
    body = await _prompt(wake, thread, push.codex_wake_id)
    assert "本次唤醒有 0 条未读点名" in body["model_text"]
    assert push.codex_wake_id not in body["model_text"]
    assert await wake.get("/api/channels/team:read/messages", project_id=wake.project_id,
                          wake_id=push.codex_wake_id) == []
