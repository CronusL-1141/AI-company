"""Orca receives one validated pointer or leaves the independent queue in charge."""

import asyncio
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from aiteam.api import codex_turn, codex_windows
from aiteam.api.routes import channels
from aiteam.api.wake_push import codex, registry, template
from aiteam.clock import utc_now
from aiteam.types import HarnessId, WakeStage

from ..identity.world import codex_thread
from .test_long_turn_receipts import _NOW, _lifecycle, _native_record, _write_record
from .test_window_roster import _observe, _view, _writer


@pytest.fixture
def pane():
    return {"ORCA_TERMINAL_HANDLE": f"term_{uuid4()}", "ORCA_PANE_KEY": f"{uuid4()}:{uuid4()}",
            "ORCA_WORKTREE_ID": "registered::/project"}


@pytest.mark.parametrize("key", ["ORCA_TERMINAL_HANDLE", "ORCA_PANE_KEY", "ORCA_WORKTREE_ID"])
def test_pane_requires_the_process_to_report_its_complete_local_binding(pane, key):
    process = SimpleNamespace(environ=lambda: {**pane, "CODEX_HOME": "/tmp"})
    binding = codex_windows._paths_from_process(process, None).orca_pane
    assert binding.handle == pane["ORCA_TERMINAL_HANDLE"]
    assert binding.pane_key == pane["ORCA_PANE_KEY"]
    assert binding.worktree == pane["ORCA_WORKTREE_ID"]
    pane[key] += "\n"
    assert codex_windows._paths_from_process(process, None).orca_pane is None
    del pane[key]
    assert codex_windows._paths_from_process(process, None).orca_pane is None


@pytest.fixture
async def orca_surface(wake, monkeypatch, pane):
    from aiteam.api.wake_push import orca

    thread = codex_thread("b0ab")
    recipient = await wake.codex_session(thread)
    binding = codex_windows.OrcaPane(pane["ORCA_TERMINAL_HANDLE"], pane["ORCA_PANE_KEY"], pane["ORCA_WORKTREE_ID"])
    view = replace(_view(wake, 4201, thread, source="orca"), orca_pane=binding)
    views = [view]
    _observe(monkeypatch, views, [_writer(view)])
    monkeypatch.setitem(registry.TRANSPORTS, HarnessId.CODEX, codex.TRANSPORT)
    monkeypatch.setattr(codex, "_find", AsyncMock(return_value=wake.tmp_path / "codex"))
    queue = AsyncMock(return_value=codex.TransportResult(WakeStage.WRITTEN))
    monkeypatch.setattr(codex, "queue", queue)
    monkeypatch.setattr(orca, "_find", lambda: wake.tmp_path / "orca")
    tab, leaf = binding.pane_key.split(":")
    terminal = dict(handle=binding.handle, incarnationId=str(uuid4()), tabId=tab, leafId=leaf,
                    worktreeId=binding.worktree, connected=True, writable=True, orphaned=False,
                    agentIdentity="codex", executionHostId="local", agentWait=None)
    prompt = dict(stages=["input_accepted"], processIncarnation=terminal["incarnationId"],
                  provider="unsupported", observation="unsupported")
    sent = dict(handle=binding.handle, accepted=True, prompt=prompt, bytesWritten=215)
    screen = dict(handle=binding.handle, source="screen", status="running",
                  tail=["• Working (5s • esc to interrupt)", "› Ask Codex to do anything",
                        "  gpt-5.4 default · /test/work", "  ← for agents · ? for shortcuts"])
    cli = AsyncMock(side_effect=[{"ok": True, "result": {"terminal": terminal}},
                                 {"ok": True, "result": {"terminal": screen}},
                                 {"ok": True, "result": {"send": sent}}])
    monkeypatch.setattr(orca, "_run", cli)
    return SimpleNamespace(recipient=recipient, view=view, views=views, queue=queue,
                           cli=cli, terminal=terminal, screen=screen, sent=sent)


@pytest.fixture
def orca_window(orca_surface, monkeypatch):
    monkeypatch.setattr(codex.orca, "_idle", lambda _: False)
    return orca_surface


@pytest.mark.parametrize("state", ["idle", "idle-draft", "running", "draft"])
async def test_orca_uses_the_observed_turn(orca_surface, profile_home, monkeypatch, state):
    idle = state in {"idle", "idle-draft"}
    writer, path = _native_record(profile_home, monkeypatch, state_open=not idle)
    events = [_lifecycle("task_started", _NOW)]
    if idle:
        events.append(_lifecycle("task_complete", _NOW))
    if state in {"draft", "idle-draft"}:
        orca_surface.screen["draft"] = "unsent text"
    _write_record(path, writer.thread_id, *events)
    result = await codex.orca.submit(orca_surface.view.orca_pane, writer, "x" * 214,
                                     verify=AsyncMock(return_value=True))
    commands = [call.args[0][2] for call in orca_surface.cli.await_args_list]
    if idle:
        assert result is codex.orca.QueueFallback.IDLE and commands == []
    elif state == "draft":
        assert result is codex.orca.QueueFallback.DRAFT and commands == ["show", "read"]
    else:
        assert result.stage == WakeStage.WRITTEN and commands == ["show", "read", "send"]


async def test_initial_send_shares_the_target_observation_with_the_receipt(wake, orca_window, monkeypatch):
    # Deadline expiry has its own test in test_codex_receipts. This one checks the observation.
    monkeypatch.setattr(channels, "_WAKE_RECEIPT_SECONDS", 3)
    now = utc_now()
    ongoing = codex_turn.Turn(str(uuid4()), "running", now, now)
    monkeypatch.setattr(codex_turn, "observe", lambda writer: ongoing)
    response = await wake.send([orca_window.recipient])
    await wake.settled()
    [row] = response.json()["codex_wakes"]["items"]
    assert row["target_turn"]["id"] == ongoing.id
    assert row["target_turn"]["state"] == "running"


async def _send(wake, window):
    reply = await wake.send([window.recipient])
    assert reply.status_code == 201
    await wake.settled()
    return wake.rows()[-1]


async def _receipt(wake, row):
    page = await wake.get("/api/channels/identities", project_id=wake.project_id, message_id=row["message_id"])
    [item] = page["codex_wakes"]["items"]
    return item


async def test_home_conflict_during_the_last_pane_check_keeps_both_paths(wake, orca_window):
    window = orca_window
    reported = wake.tmp_path / "different-home"
    reported.mkdir()

    async def observe(command):
        if command[2] == "read":
            await wake.codex("UserPromptSubmit", window.view.thread_id, codex_home_dir=str(reported))
            return {"ok": True, "result": {"terminal": window.screen}}
        return {"ok": True, "result": {"terminal": window.terminal}}

    window.cli.side_effect = observe
    row = await _send(wake, window)
    assert [call.args[0][2] for call in window.cli.await_args_list] == ["show", "read"]
    window.queue.assert_not_awaited()
    assert (row["stage"], row["reason"]) == ("skipped", "codex_home_conflict")
    step = (await _receipt(wake, row))["next_step"]
    assert repr(str(window.view.codex_home)) in step and repr(str(reported)) in step


@pytest.mark.parametrize("value", ["not-an-id", "bad\n", "0" * 36, None])
def test_no_unchecked_variable_can_enter_the_orca_pointer(value):
    with pytest.raises(template.TemplateInvalidError):
        template.orca_pointer(value)


@pytest.mark.parametrize("submitted", [False, True])
async def test_only_the_fixed_pointer_reaches_orca_and_a_second_mention_merges(wake, orca_window, submitted):
    window = orca_window
    if submitted:
        window.sent["prompt"].update(provider="codex", observation="supported")
        window.sent["prompt"]["stages"].append("turn_started")
    first = await _send(wake, window)
    assert first["stage"] == "written"
    assert first["codex_route"] == ("orca_submit" if submitted else "orca_input")
    assert first["target_idle"] == 0
    assert not first["body_sent"] and first["turn_at"] is None
    await _send(wake, window)
    assert {row["codex_wake_id"] for row in wake.rows()} == {first["codex_wake_id"]}
    assert window.cli.await_count == 3
    show, read, send = [call.args[0] for call in window.cli.await_args_list]
    handle = window.terminal["handle"]
    assert show[1:] == ["terminal", "show", "--terminal", handle, "--environment", "local", "--json"]
    assert read[1:] == ["terminal", "read", "--terminal", handle, "--screen", "--limit", "6",
                        "--environment", "local", "--json"]
    assert send[1:6] == ["terminal", "send", "--terminal", handle, "--text"]
    assert first["codex_wake_id"] in send[6] and "channel_read_ack" in send[6] and "hello" not in send[6]
    assert len(send[6].encode()) == 214 and send[6].endswith(f'[AI Team OS wake {first["codex_wake_id"]}]')
    assert send[6].startswith("[AI Team OS channel] channel_read(")
    assert "reader_name" in send[6] and "wake_reader" not in send[6]
    item = await _receipt(wake, first)
    assert item["state"] == "accepted" and item["queued_at"] is None and item["turn_at"] is None
    assert "已直送到窗口" in item["notice"] and "未确认进入回合" in item["notice"]
    assert send[7:] == ["--enter", "--wait-submit", "2", "--environment", "local", "--json"]
    window.queue.assert_not_awaited()


@pytest.mark.parametrize(("key", "value"), [
    ("agentIdentity", "shell"), ("orphaned", True), ("worktreeId", "elsewhere"), ("leafId", "changed"),
    ("executionHostId", "remote"), ("writable", False), ("incarnationId", ""), ("handle", "other"),
    ("agentWait", {"status": "permission"}), ("agentWait", "unknown"),
])
async def test_unverified_orca_pane_never_gets_input(wake, orca_window, key, value):
    orca_window.terminal[key] = value
    row = await _send(wake, orca_window)
    assert row["codex_route"] == "queue_only"
    assert "已退回排队，原因是" in (await _receipt(wake, row))["notice"]
    orca_window.cli.assert_awaited_once()
    orca_window.queue.assert_awaited_once()


@pytest.mark.parametrize(("continuation", "shortcuts", "direct"), [
    ("  · project", "  ← for agents · ? for shortcuts", True),
    ("  · project", "  enter/esc latest · ? shortcuts", False),
    ("  Allow execution?", "  ← for agents · ? for shortcuts", False),
])
async def test_only_known_footer_wraps_mean_an_empty_prompt(wake, orca_window, continuation, shortcuts, direct):
    tail = orca_window.screen["tail"]
    tail[-1:] = [continuation, shortcuts]
    row = await _send(wake, orca_window)
    if direct:
        assert row["codex_route"] == "orca_input"
        orca_window.queue.assert_not_awaited()
    else:
        assert row["codex_route"] == "queue_only"
        assert orca_window.cli.await_count == 2
        orca_window.queue.assert_awaited_once()


@pytest.mark.parametrize("uncertain", [
    {"draft": "private draft"}, {"tail": ["› Ask Codex to do anything", "› draft"]},
    {"tail": ["›"]}, {"source": "scrollback"}, {"status": "disconnected"},
    {"tail": ["› Ask Codex to do anything", "  Allow execution?", "  Press Enter to confirm"]},
    {"tail": ["› Ask Codex to do anything", "  normal", "  ← for agents · ? for shortcuts", "modal"]},
    {"tail": ["› Ask Codex to do anything", "  Allow execution?", "  ← for agents · ? for shortcuts"]},
], ids=["draft", "new-prompt", "missing-placeholder", "stale-screen", "disconnected", "approval", "overlay", "dialog"])
async def test_orca_must_never_submit_a_draft(wake, orca_window, uncertain):
    orca_window.screen.update(uncertain)
    row = await _send(wake, orca_window)
    assert row["codex_route"] == "queue_only"
    receipt = await _receipt(wake, row)
    assert "已退回排队，原因是" in receipt["notice"]
    assert "private draft" not in str(receipt)
    assert "wake_offset" in orca_window.queue.await_args.args[3]
    assert orca_window.cli.await_count == 2
    orca_window.queue.assert_awaited_once()


@pytest.mark.parametrize("draft", [
    ["› fix the login bug please"],
    ["› first line", "› last line of a draft"],
], ids=["single-line", "multi-line"])
async def test_a_draft_in_a_normal_footer_is_not_a_placeholder(wake, orca_window, draft):
    # Given the screen omits the draft field but shows typed text above the normal status.
    window = orca_window
    assert "draft" not in window.screen
    window.screen["tail"][1:2] = draft
    # When a mention reaches the window, only the two read operations are safe.
    row = await _send(wake, window)
    assert [call.args[0][2] for call in window.cli.await_args_list] == ["show", "read"]
    assert (row["codex_route"], row["detail"]) == ("queue_only", "orca_prompt_unverified")
    window.queue.assert_awaited_once()


@pytest.mark.parametrize(("stage", "provider", "observation"), [
    ("submitted", "codex", "supported"),
    ("turn_started", "unsupported", "unsupported"),
    ("turn_started", "codex", "incarnation_replaced"),
])
async def test_unobserved_turn_cannot_confirm_submission(wake, orca_window, stage, provider, observation):
    orca_window.sent["prompt"].update(stages=["input_accepted", stage], provider=provider, observation=observation)
    row = await _send(wake, orca_window)
    assert row["codex_route"] == "orca_input" and row["turn_at"] is None
    orca_window.queue.assert_not_awaited()


@pytest.mark.parametrize("failure", ["silent", "timeout", "other-process", "bad-response", "partial"])
async def test_uncertain_orca_write_never_queues_a_second_copy(wake, orca_window, failure):
    cli = orca_window.cli
    if failure == "other-process":
        orca_window.sent["prompt"]["processIncarnation"] = str(uuid4())
    elif failure == "partial":
        orca_window.sent["bytesWritten"] = 214  # Pointer length alone is short of the terminating CR.
    else:
        replies = list(cli.side_effect)
        replies[2] = {"silent": {}, "timeout": TimeoutError(), "bad-response": {"ok": False}}[failure]
        cli.side_effect = replies
    row = await _send(wake, orca_window)
    assert (row["stage"], row["reason"]) == ("attempted", "codex_write_uncertain")
    assert row["target_idle"] == 0
    receipt = await _receipt(wake, row)
    assert "已尝试送入，未确认进入回合" in receipt["notice"]
    assert "已直送到窗口" not in receipt["notice"] and receipt["queued_at"] is None
    await _send(wake, orca_window)
    assert cli.await_count == 3
    orca_window.queue.assert_not_awaited()


async def test_explicit_rejection_without_written_bytes_can_use_the_queue(wake, orca_window):
    orca_window.sent.update(accepted=False, bytesWritten=0, prompt=None)
    assert (await _send(wake, orca_window))["codex_route"] == "queue_only"
    orca_window.queue.assert_awaited_once()


async def test_verified_idle_window_uses_native_queue_without_running_orca(wake, orca_window, monkeypatch):
    monkeypatch.setattr(codex.orca, "_idle", lambda _: True)
    assert (await _send(wake, orca_window))["codex_route"] == "queue_only"
    orca_window.cli.assert_not_awaited()
    orca_window.queue.assert_awaited_once()


async def _queue_behind_draft(wake, window):
    window.screen["draft"] = "private draft"
    item = str(uuid4())
    window.queue.return_value = codex.TransportResult(WakeStage.WRITTEN, queue_item_id=item)
    replies = list(window.cli.side_effect)
    window.cli.side_effect = replies[:2] + replies
    first = await _send(wake, window)
    assert (first["codex_route"], first["queue_item_id"], first["detail"]) == (
        "queue_only", item, "orca_draft_present",
    )
    return first


@pytest.mark.parametrize("overdue", [False, True], ids=["pending", "still-queued"])
async def test_a_new_mention_can_deliver_the_queued_pointer_to_an_empty_pane(
    wake, orca_window, monkeypatch, overdue,
):
    # Given the first wake went to the native queue while the user was typing.
    window = orca_window
    first = await _queue_behind_draft(wake, window)
    if overdue:
        with closing(sqlite3.connect(wake.db_path)) as db, db:
            db.execute("UPDATE channel_wake_deliveries SET transport_at=? WHERE id=?",
                       ((utc_now() - timedelta(minutes=11)).isoformat(sep=" "), first["id"]))
    observed = Mock(return_value=True)
    monkeypatch.setattr(codex.codex_queue_observation, "still_queued", observed)

    # When the user clears their draft, another channel mentions the same session.
    del window.screen["draft"]
    response = await wake.send([window.recipient], channel="team:follow-up")
    assert response.status_code == 201
    await wake.settled()

    # Then the old pointer reaches the pane once without another queue operation.
    assert [call.args[0][2] for call in window.cli.await_args_list] == ["show", "read", "show", "read", "send"]
    wake_id = first["codex_wake_id"]
    assert window.cli.await_args.args[0][6] == template.orca_pointer(wake_id)
    assert observed.call_count == int(overdue)
    window.queue.assert_awaited_once()
    await wake.restart()
    root, second = wake.rows()
    assert root["queue_item_id"] == first["queue_item_id"]
    assert second["codex_wake_id"] == wake_id and second["target_idle"] == 0
    receipt = await _receipt(wake, second)
    assert receipt["state"] == "accepted" and "已直送到窗口" in receipt["notice"]
    page = await wake.get(f'/api/channels/{first["channel"]}/messages', project_id=wake.project_id, wake_id=wake_id)
    assert [row["id"] for row in page] == [first["message_id"], second["message_id"]]


@pytest.mark.parametrize("in_queue", [True, False, None], ids=["present", "gone", "unverified"])
async def test_after_ack_only_the_same_outstanding_queue_item_can_hold_new_mentions(
    wake, orca_window, monkeypatch, in_queue,
):
    # Given a native queue item whose message has been read before the root took it.
    window = orca_window
    item_id = str(uuid4())
    window.queue.return_value = codex.TransportResult(WakeStage.WRITTEN, queue_item_id=item_id)
    monkeypatch.setattr(codex.orca, "_idle", lambda _: True)
    observed = Mock(return_value=in_queue)
    monkeypatch.setattr(codex.codex_queue_observation, "still_queued", observed)
    first = (await wake.send([window.recipient], channel="team:old")).json()["data"]
    await wake.settled()
    original, = wake.rows()
    observed.assert_not_called()
    await wake.read_as("codex", window.view.thread_id, "team:old", tool="channel_read_ack",
                       reader=window.recipient, last_read_at=first["created_at"])

    # When the same session is mentioned on a different channel, only the OS item is checked.
    second = await _send(wake, window)
    observed.assert_called_once_with(_writer(window.view), item_id, original["codex_wake_id"])
    window.cli.assert_not_called()
    if not in_queue:
        assert second["codex_wake_id"] != original["codex_wake_id"]
        assert window.queue.await_count == 2
        return

    # Then the original pointer reads only the new unread message, even after an API restart.
    assert second["merged_into"] == first["id"]
    assert second["codex_wake_id"] == original["codex_wake_id"]
    window.queue.assert_awaited_once()
    await wake.restart()
    page = await wake.get("/api/channels/team:old/messages", project_id=wake.project_id,
                          wake_id=original["codex_wake_id"])
    assert [entry["id"] for entry in page] == [second["message_id"]]


async def test_a_persistent_draft_keeps_just_one_queue_item(wake, orca_window):
    first = await _queue_behind_draft(wake, orca_window)
    second = await _send(wake, orca_window)
    assert [call.args[0][2] for call in orca_window.cli.await_args_list] == ["show", "read"] * 2
    assert second["queue_item_id"] == first["queue_item_id"]
    assert second["merged_into"] == first["message_id"]
    assert (await _receipt(wake, second))["state"] == "queued"
    orca_window.queue.assert_awaited_once()


async def test_uncertain_input_on_a_merge_does_not_try_again(wake, orca_window):
    first = await _queue_behind_draft(wake, orca_window)
    del orca_window.screen["draft"]
    show, read, _ = orca_window.cli.side_effect
    orca_window.cli.side_effect = [show, read, TimeoutError()]
    second = await _send(wake, orca_window)
    assert (await _receipt(wake, second))["state"] == "unknown"
    await _send(wake, orca_window)
    assert orca_window.cli.await_count == 5
    assert {row["queue_item_id"] for row in wake.rows()} == {first["queue_item_id"]}
    orca_window.queue.assert_awaited_once()


@pytest.mark.parametrize("consumed", [False, True], ids=["concurrent-mentions", "queue-consumed"])
async def test_queued_followup_is_single_and_rechecks_intake_before_sending(wake, orca_window, consumed):
    # Given an old queue item and a direct offer paused at its screen observation.
    window = orca_window
    first = await _queue_behind_draft(wake, window)
    del window.screen["draft"]
    replies = iter(window.cli.side_effect)
    paused, resume = asyncio.Event(), asyncio.Event()

    async def reply(argv):
        if argv[2] == "read":
            paused.set()
            await resume.wait()
        return next(replies)

    window.cli.side_effect = reply
    try:
        assert (await wake.send([window.recipient])).status_code == 201
        await asyncio.wait_for(paused.wait(), 5)
        # When a third message joins in flight, or the original queue is consumed.
        if consumed:
            result = await wake.client.post("/api/notices/pending", json={
                "host": "codex", "event": "UserPromptSubmit", "session_id": window.view.thread_id,
                "cwd": str(wake.root), "codex_wake_id": first["codex_wake_id"],
            })
            assert result.is_success
            assert all(row["turn_at"] for row in wake.rows())
        else:
            assert (await wake.send([window.recipient])).status_code == 201
            assert len(wake.rows()) == 3
    finally:
        resume.set()
        await wake.settled()

    # Then there is at most one direct input, and no second queue item.
    actions = [call.args[0][2] for call in window.cli.await_args_list]
    assert actions == ["show", "read"] * 2 + ([] if consumed else ["send"])
    window.queue.assert_awaited_once()
    assert {r["codex_wake_id"] for r in wake.rows()} == {first["codex_wake_id"]}


async def test_orca_show_timeout_precedes_any_write(wake, orca_window):
    orca_window.cli.side_effect = TimeoutError()
    assert (await _send(wake, orca_window))["codex_route"] == "queue_only"
    orca_window.cli.assert_awaited_once()
    orca_window.queue.assert_awaited_once()


async def test_orca_pane_change_during_lookup_refuses_the_write(wake, orca_window):
    window = orca_window

    async def changed(*args):
        if args[0][2] == "read":
            return {"ok": True, "result": {"terminal": window.screen}}
        binding = replace(window.view.orca_pane, handle=f"term_{uuid4()}")
        window.views[0] = replace(window.view, orca_pane=binding)
        return {"ok": True, "result": {"terminal": window.terminal}}

    window.cli.side_effect = changed
    assert (await _send(wake, window))["reason"] == "codex_window_unknown"
    assert window.cli.await_count == 2
    window.queue.assert_not_awaited()
