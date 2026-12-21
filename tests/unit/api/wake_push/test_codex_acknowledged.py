"""Read receipts retire only fully acknowledged, identifiable Codex wake inputs."""

from __future__ import annotations

import asyncio
import hashlib
import os
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from testlib import jump_loop_clock

from aiteam.api import codex_turn, codex_windows, session_presence
from aiteam.api.wake_push import codex, codex_withdraw, entry, registry
from aiteam.api.wake_push.transport import TransportResult
from aiteam.storage.wake_push import WakePushStore
from aiteam.types import HarnessId, WakeStage

from ..identity.world import codex_thread

THREAD = codex_thread("aac3")
OTHER = codex_thread("bbc4")


@pytest.fixture
async def window(wake, monkeypatch, profile_home):
    name = await wake.codex_session(THREAD)
    home = profile_home
    wake.open_codex_window(THREAD, home=home)
    api_binary = wake.tmp_path / "codex"
    writer_binary = wake.tmp_path / "native" / "codex"
    writer_binary.parent.mkdir()
    writer_binary.touch(mode=0o700)
    [writer] = wake.windows[THREAD]
    wake.windows[THREAD] = (replace(writer, executable=writer_binary),)
    pending = {str(uuid4()): "user input"}
    fixture = SimpleNamespace(name=name, pending=pending, removed=[], binaries=[], before_claim=None, after_claim=None)

    async def enqueue(binary, folder, thread, text, **kwargs):
        assert binary == api_binary
        assert folder == home and thread in {THREAD, OTHER}
        key = str(uuid4())
        pending[key] = text
        return TransportResult(WakeStage.WRITTEN, queue_item_id=key)

    async def withdraw(binary, env, thread, expected, *, claim, on_absent=None):
        assert thread == THREAD and env["CODEX_HOME"] == str(home)
        fixture.binaries.append(binary)
        if fixture.before_claim:
            await fixture.before_claim()
        removed = set()
        for key, texts in expected.items():
            if pending.get(key) in texts and await claim(key):
                if fixture.after_claim:
                    await fixture.after_claim()
                fixture.removed.append(pending.pop(key))
                removed.add(key)
        return removed

    monkeypatch.setitem(registry.TRANSPORTS, HarnessId.CODEX, codex.TRANSPORT)
    monkeypatch.setattr(codex, "_find", AsyncMock(return_value=api_binary))
    monkeypatch.setattr(codex, "queue", enqueue)
    monkeypatch.setattr(codex, "withdraw", withdraw)
    return fixture


async def _send(wake, window, channel="team:probe"):
    reply = await wake.send([window.name], channel=channel)
    assert reply.status_code == 201, reply.text
    await wake.settled()
    return reply.json()["data"]


async def _ack(wake, window, message):
    page = await wake.client.get(f"/api/channels/{message['channel']}/messages")
    received = next(m for m in page.json()["data"] if m["id"] == message["id"])
    response = await wake.client.post(f"/api/channels/{message['channel']}/read-cursor", json={
        "reader": window.name, "project_id": wake.project_id, "last_read_at": received["created_at"],
    })
    assert response.status_code == 200 and response.json()["data"]["advanced"]


async def _prompt(wake, wake_id: str, turn: str, prompt: str) -> dict:
    """The recipient's next prompt as its hook reports it: ``prompt`` in ``turn``, with ``wake_id``."""
    response = await wake.client.post("/api/notices/pending", json={
        "host": "codex", "event": "UserPromptSubmit", "session_id": THREAD, "cwd": str(wake.root),
        "project_id": wake.project_id, "codex_wake_id": wake_id,
        "codex_wake_proof": hashlib.sha256(f"{turn}\n{prompt}".encode()).hexdigest(),
    })
    assert response.is_success, response.text
    return response.json()


async def test_withdrawal_uses_the_writer_executable_even_when_api_discovery_finds_an_older_cli(wake, window):
    message = await _send(wake, window)
    [writer] = wake.windows[THREAD]
    await _ack(wake, window, message)
    assert window.binaries == [writer.executable]
    assert list(window.pending.values()) == ["user input"]


async def test_withdrawal_never_guesses_another_executable_if_the_writer_binary_is_gone(wake, window, caplog):
    message = await _send(wake, window)
    [writer] = wake.windows[THREAD]
    writer.executable.unlink()
    await _ack(wake, window, message)
    assert not window.binaries and len(window.pending) == 2
    assert "stage=writer_binary" in caplog.text


async def test_a_changed_writer_executable_during_claim_preserves_the_item(wake, window):
    message = await _send(wake, window)
    [writer] = wake.windows[THREAD]

    async def switch_binary():
        wake.windows[THREAD] = (replace(writer, executable=wake.tmp_path / "replacement" / "codex"),)

    window.before_claim = switch_binary
    await _ack(wake, window, message)
    assert window.binaries == [writer.executable]
    assert not window.removed and len(window.pending) == 2
    assert wake.rows()[0]["stage"] == "written"


async def test_a_long_turn_can_acknowledge_three_batches_without_scheduling_empty_turns(wake, window):
    # Given a busy thread with one ordinary queued input.
    for _ in range(3):
        message = await _send(wake, window)
        assert len(window.pending) == 2
        # When the recipient reads and acknowledges each batch inside that same turn.
        await _ack(wake, window, message)
        # Then only the user's input remains for normal completion.
        assert list(window.pending.values()) == ["user input"]
    assert len(set(window.removed)) == 3
    assert all(row["turn_at"] is None for row in wake.rows())
    window.pending.clear()
    await _send(wake, window)
    [fresh] = window.pending.values()
    assert fresh not in window.removed


async def test_only_the_last_ack_of_a_multi_channel_group_withdraws_it(wake, window):
    window.name = "@" + window.name
    first = await _send(wake, window)
    window.name = window.name[1:]
    second = await _send(wake, window, "team:other")
    assert len(window.pending) == 2
    await wake.read_as("codex", THREAD, "team:probe")
    await _ack(wake, window, first)
    assert len(window.pending) == 2 and window.removed == []
    await _ack(wake, window, second)
    assert list(window.pending.values()) == ["user input"]
    assert len(window.removed) == 1
    for message in (first, second):
        page = await wake.get("/api/channels/identities", project_id=wake.project_id, message_id=message["id"])
        [receipt] = page["codex_wakes"]["items"]
        assert receipt["state"] == "channel_acknowledged" and receipt["turn_at"] is None
        assert "已撤回" in receipt["notice"]


@pytest.mark.parametrize("finish", ["ack", "intake"])
async def test_a_new_message_reusing_a_previously_read_wake_is_still_unread(wake, window, monkeypatch, finish):
    # An older API left an acknowledged item pending. A later mention reuses it.
    first = await _send(wake, window)
    with monkeypatch.context() as old:
        old.setattr(codex, "withdraw", AsyncMock(return_value=set()))
        await _ack(wake, window, first)
    monkeypatch.setattr(codex.codex_queue_observation, "still_queued", lambda *args: True)
    second = await _send(wake, window)
    root, later = wake.rows()
    marker = root["codex_wake_id"]
    assert marker == later["codex_wake_id"] and later["merged_into"] == first["id"]
    page = await wake.client.get(f"/api/channels/{first['channel']}/messages",
                                 params={"project_id": wake.project_id, "wake_id": marker})
    assert [m["id"] for m in page.json()["data"]] == [second["id"]]
    assert not window.removed and root["queue_item_id"] in window.pending
    if finish == "ack":
        await _ack(wake, window, second)
        assert len(window.removed) == 1 and list(window.pending.values()) == ["user input"]
        return

    # If the queue moves first, the unread addition must start a real turn.
    turn = str(uuid4())
    prompt = window.pending.pop(root["queue_item_id"])
    monkeypatch.setattr(codex_turn, "observe", lambda _: SimpleNamespace(id=turn, state="running", queued=True))
    monkeypatch.setattr(codex.codex_queue_observation, "still_queued", lambda *args: False)
    assert not (await _prompt(wake, marker, turn, prompt)).get("codex_skip_wake_id")
    assert all(row["turn_at"] for row in wake.rows())


@pytest.mark.parametrize("when", ["before_claim", "after_claim"])
async def test_a_new_mention_arriving_during_withdrawal_always_keeps_an_input(wake, window, monkeypatch, when):
    first = await _send(wake, window)
    monkeypatch.setattr(codex.codex_queue_observation, "still_queued", lambda *args: True)

    async def arrived():
        await _send(wake, window, "team:another")

    setattr(window, when, arrived)
    await _ack(wake, window, first)
    [old, new] = wake.rows()
    assert len(window.pending) == 2 and new["queue_item_id"] in window.pending
    assert (old["queue_item_id"] == new["queue_item_id"]) == (when == "before_claim")
    assert len(window.removed) == int(when == "after_claim")


async def test_ack_before_transport_returns_also_withdraws_the_input(wake, window, monkeypatch):
    original = codex.queue
    entered = asyncio.Event()
    release = asyncio.Event()

    async def paused(*args, **kwargs):
        result = await original(*args, **kwargs)
        entered.set()
        await release.wait()
        return result

    monkeypatch.setattr(codex, "queue", paused)
    try:
        response = await wake.send([window.name])
        await asyncio.wait_for(entered.wait(), 5)
        await _ack(wake, window, response.json()["data"])
        assert len(window.pending) == 2
    finally:
        release.set()
    await wake.settled()
    assert list(window.pending.values()) == ["user input"]


@pytest.mark.parametrize("channel", ["team:probe", "team:new"])
async def test_ack_in_the_reopened_thread_retires_old_and_new_items(wake, window, monkeypatch, channel):
    # An earlier API acknowledged an input without withdrawing it.
    first = await _send(wake, window)
    with monkeypatch.context() as old:
        old.setattr(codex, "withdraw", AsyncMock(return_value=set()))
        await _ack(wake, window, first)
    [owner] = wake.windows[THREAD]
    wake.windows[THREAD] = (replace(owner, process_start_token=2.0),)

    def reopened(*, refresh=False):
        snapshot = wake.window_snapshot(refresh=refresh)
        [view] = snapshot.windows
        return replace(snapshot, windows=(replace(view, window_id="reopened"),))

    monkeypatch.setattr(codex_windows, "discover", reopened)
    second = await _send(wake, window, channel)
    previous, current = wake.rows()
    assert previous["target_window_id"] != current["target_window_id"]
    assert len(window.pending) == 3
    await _ack(wake, window, second)
    assert list(window.pending.values()) == ["user input"]
    assert len(window.removed) == 2
    assert len(window.binaries) == 1


async def test_a_gone_window_cannot_withdraw_an_old_submission(wake, window, caplog):
    message = await _send(wake, window)
    wake.windows.clear()
    await _ack(wake, window, message)
    assert not window.removed and len(window.pending) == 2
    assert "stage=window" in caplog.text


@pytest.mark.parametrize("source,verified", [("resume", True), ("startup", True), ("resume", False)])
async def test_only_a_verified_resume_can_recover_earlier_acknowledged_items(wake, window, monkeypatch,
                                                                            source, verified):
    # The old service advanced the cursor but could not talk to the native queue.
    message = await _send(wake, window)
    with monkeypatch.context() as old:
        old.setattr(codex, "withdraw", AsyncMock(return_value=set()))
        await _ack(wake, window, message)
    [writer] = wake.windows[THREAD]
    await wake.restart()
    wake.windows[THREAD] = (replace(writer, process_start_token=2.0),)
    monkeypatch.setattr(session_presence, "codex_host_process", lambda pid: (pid, 2.0 if verified else 1.0))
    await wake.codex("SessionStart", THREAD, source=source, codex_parent_pid=os.getpid(),
                     codex_home_dir=str(writer.codex_home))
    assert len(window.removed) == int(source == "resume" and verified)
    assert "user input" in window.pending.values()


async def test_other_threads_and_same_text_with_another_id_are_never_withdrawn(wake, window):
    other = await wake.codex_session(OTHER)
    wake.open_codex_window(OTHER, home=wake.windows[THREAD][0].codex_home)
    response = await wake.send([window.name, other], channel="team:both")
    await wake.settled()
    inputs = {row["target_session_id"]: row["queue_item_id"] for row in wake.rows()}
    ordinary = str(uuid4())
    window.pending[ordinary] = window.pending[inputs[THREAD]]
    previous = dict(window.pending)
    await _ack(wake, window, response.json()["data"])
    assert window.removed == [previous.pop(inputs[THREAD])]
    assert window.pending == previous and ordinary in previous and inputs[OTHER] in previous


async def test_read_time_alone_does_not_authorize_cancellation_of_an_unread_suffix(wake, window):
    first = await _send(wake, window)
    second = await _send(wake, window)
    await wake.read_as("codex", THREAD, "team:probe")
    await _ack(wake, window, first)
    assert all(row["read_at"] for row in wake.rows())
    assert not window.removed and len(window.pending) == 2
    await _ack(wake, window, second)
    assert len(window.removed) == 1 and list(window.pending.values()) == ["user input"]


async def test_an_unconfirmed_withdrawal_leaves_the_cursor_and_accepts_a_real_prompt(wake, window, monkeypatch):
    async def lost_reply(binary, env, thread, expected, *, claim, on_absent=None):
        [key] = expected
        assert await claim(key)
        return set()

    monkeypatch.setattr(codex, "withdraw", lost_reply)
    message = await _send(wake, window)
    await _ack(wake, window, message)
    [before] = wake.rows()
    assert before["read_at"] and not before["turn_at"]
    assert before["detail"] != "codex_queue_withdrawn"
    answer = await wake.client.post("/api/notices/pending", json={
        "host": "codex", "event": "UserPromptSubmit", "session_id": THREAD, "cwd": str(wake.root),
        "project_id": wake.project_id, "codex_wake_id": before["codex_wake_id"],
    })
    assert answer.is_success, answer.text
    [after] = wake.rows()
    assert after["turn_at"] and after["stage"] == "delivered"


@pytest.mark.parametrize("case", ["absent", "partial", "invalid", "changed", "rebound"])
async def test_only_complete_absence_retires_a_candidate_and_preserves_intake(wake, window, monkeypatch, case):
    message = await _send(wake, window)
    [row] = wake.rows()
    prompt = window.pending.pop(row["queue_item_id"])
    [ordinary] = window.pending
    page = {"data": [{"id": ordinary}], "nextCursor": None}
    if case == "partial":
        page["nextCursor"] = "more"
    elif case == "invalid":
        page["data"].append({})
    elif case == "changed":
        page["data"].append({"id": row["queue_item_id"]})
    requests = []
    [writer] = wake.windows[THREAD]

    @asynccontextmanager
    async def app_server(binary, env):
        async def request(method, params):
            requests.append(method)
            if method == "initialize":
                return {"userAgent": "codex", "platformFamily": "unix", "codexHome": env["CODEX_HOME"]}
            assert method == "thread/queue/list"
            if case == "rebound":
                wake.windows[THREAD] = (replace(writer, executable=wake.tmp_path / "codex"),)
            return page

        yield SimpleNamespace(request=request, send=AsyncMock())

    monkeypatch.setattr(codex, "withdraw", codex_withdraw.withdraw)
    monkeypatch.setattr(codex_withdraw, "_app_server", app_server)
    await _ack(wake, window, message)
    assert requests == ["initialize", "thread/queue/list"]
    [after] = wake.rows()
    assert after["detail"] != "codex_queue_withdrawn"
    if case != "absent":
        assert after["stage"] == "written"
        return
    assert after["stage"] == "read_confirmed"
    await entry.on_inbox_ack(wake.repo, wake.project_id, window.name)
    assert requests == ["initialize", "thread/queue/list"]
    turn = str(uuid4())
    monkeypatch.setattr(codex_turn, "observe", lambda _: SimpleNamespace(id=turn, state="running", queued=True))
    monkeypatch.setattr(codex.codex_queue_observation, "still_queued", lambda *args: False)
    assert (await _prompt(wake, row["codex_wake_id"], turn, prompt)).get("codex_skip_wake_id") == row["codex_wake_id"]


async def _next_prompt(wake, window, monkeypatch, case: str) -> tuple[dict, dict]:
    """The pointer's row and the answer to the recipient's next prompt, in ``case``: "dequeued"
    (read, acknowledged, out of the queue and pasted by the host) or one way it is not."""
    message = await _send(wake, window)
    [row] = wake.rows()
    if case != "unread":
        with monkeypatch.context() as old:
            old.setattr(codex, "withdraw", AsyncMock(return_value=set()))
            await _ack(wake, window, message)
    turn = str(uuid4())
    current = SimpleNamespace(id=str(uuid4()) if case == "another-turn" else turn,
                              state="running", queued=case != "pasted")
    monkeypatch.setattr(codex_turn, "observe", lambda writer: current)
    monkeypatch.setattr(codex.codex_queue_observation, "still_queued", lambda *args: case == "still-queued")
    prompt = window.pending[row["queue_item_id"]]
    if case == "edited":
        prompt = "please explain this\n" + prompt
    return row, await _prompt(wake, row["codex_wake_id"], turn, prompt)


@pytest.mark.parametrize("case", ["dequeued", "pasted", "edited", "unread", "another-turn", "still-queued"])
async def test_only_an_already_dequeued_and_acknowledged_native_pointer_may_stop(wake, window, monkeypatch, case):
    row, answer = await _next_prompt(wake, window, monkeypatch, case)
    if case == "dequeued":
        assert answer.get("codex_skip_wake_id") == row["codex_wake_id"]
        assert not wake.rows()[0]["turn_at"]
    else:
        assert not answer.get("codex_skip_wake_id")


# Reading the acknowledged pointers takes this much of the event loop's time, with no real
# wait: past production's limit on the whole check (0.5 s), well within UNHURRIED_S.
SLOW_CHECK_S = 1.0


def _slow_check(monkeypatch) -> None:
    read = WakePushStore.acknowledged_queues

    async def slow(self, *args, **kwargs):
        await jump_loop_clock(SLOW_CHECK_S)
        return await read(self, *args, **kwargs)

    monkeypatch.setattr(WakePushStore, "acknowledged_queues", slow)


async def test_a_slow_check_still_stops_a_dequeued_pointer(wake, window, monkeypatch):
    _slow_check(monkeypatch)
    row, answer = await _next_prompt(wake, window, monkeypatch, "dequeued")
    assert answer.get("codex_skip_wake_id") == row["codex_wake_id"]


async def test_a_check_past_its_limit_lets_the_prompt_through(wake, window, monkeypatch, production_limits):
    """Incomplete evidence leaves the prompt alone: the pointer reaches the recipient as a turn."""
    _slow_check(monkeypatch)
    _row, answer = await _next_prompt(wake, window, monkeypatch, "dequeued")
    assert not answer.get("codex_skip_wake_id")
    assert wake.rows()[0]["turn_at"]
