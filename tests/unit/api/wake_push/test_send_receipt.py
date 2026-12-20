"""The sender can tell a stored message from a wake that was never attempted."""

import asyncio

from testlib import UNHURRIED_S, jump_loop_clock

from aiteam.types import HarnessId, WakeReason

from ..identity.world import codex_thread


async def test_send_receipt_says_which_present_mention_has_no_queue_home(wake, transports):
    # Given a present thread that cannot be queued into.
    name = await wake.codex_session(codex_thread("a2aa"))
    transports[HarnessId.CODEX].unreachable_reason = WakeReason.CODEX_HOME_UNKNOWN

    # When a local sender names the thread, with and without @.
    response = await wake.send([name, f"@{name}"])

    # Then the message is stored, and only one refusal is reported for this address.
    assert response.status_code == 201
    receipt = response.json()
    assert receipt["unheld"] == []
    assert receipt["wake_skipped"] == [{"mention": name, "reason": "codex_home_unknown"}]
    assert receipt["wake_pending"] is False
    await wake.settled()
    assert [(row["message_id"], row["stage"], row["reason"]) for row in wake.rows()] == [
        (receipt["data"]["id"], "skipped", "codex_home_unknown")
    ]
    assert not transports[HarnessId.CODEX].delivered


async def test_delayed_decision_does_not_hold_the_reply_or_cancel_the_job(wake, transports):
    name = await wake.codex_session(codex_thread("0111"))
    release = asyncio.Event()

    async def past_the_reply_wait():
        await jump_loop_clock(UNHURRIED_S + 1)
        await release.wait()

    transports[HarnessId.CODEX].before_deliver = past_the_reply_wait
    try:
        response = await asyncio.wait_for(wake.send([name]), 3 * UNHURRIED_S)
        assert response.status_code == 201
        assert response.json()["wake_pending"] is True
        assert response.json()["wake_skipped"] == []
    finally:
        release.set()
    await wake.settled()
    assert wake.outcome(name)[0] == "written"
