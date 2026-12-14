"""Prompt and ACK behavior from real API requests over an isolated SQLite file."""

from __future__ import annotations

import pytest

from .test_mention_notices_by_name import ack, cc_main, codex_session, mention_notices
from .world import codex_thread

CHANNEL = "team:identity"


async def _legacy_message(api, *mentions: str) -> str:
    """Seed old or synced mail without using the new-message validation rules."""
    message = await api.repo.create_channel_message(
        CHANNEL, "peer", "old mail", list(mentions), project_id=api.project_id,
    )
    return message.created_at.isoformat()


async def _prompt(api, session_id: str, host: str, reader: str) -> dict:
    response = await api.client.post("/api/notices/pending", json={
        "host": host, "event": "UserPromptSubmit", "session_id": session_id, "cwd": str(api.root),
        "reader": reader, "facts": {"entrypoint": "cli", "fallback_language": "en"},
    })
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize("host", ["cc", "codex"])
async def test_one_prompt_merges_three_names_and_counts_each_message_once(api, host):
    # Given a named session with mail for its own name, its default name and its host's retired name.
    declare = cc_main if host == "cc" else codex_session
    session = await declare(api, "c140", name="session")
    default = (await api.identity(session)).base_name
    shared = f"leader-{host}"
    await _legacy_message(api, default)
    await _legacy_message(api, "session", default)
    last = await _legacy_message(api, shared)

    # When the installed hook asks for notices with the session ID and its usual shared reader.
    prompted = await _prompt(api, session, host, shared)

    # Then one user line and one clear call cover all three messages.
    assistant = "Claude" if host == "cc" else "Codex"
    assert prompted["user_text"] == f"[AI Team OS] peer mentioned you in {CHANNEL} (3 new), passed to {assistant}"
    model = prompted["model_text"]
    assert model.count(f'channel_read_ack(channel="{CHANNEL}"') == 1
    assert f'channel_read_ack(channel="{CHANNEL}", reader="session", project_id="{api.project_id}"' in model
    await api.restart()
    [notice] = await mention_notices(api)
    assert notice["catalog_id"] == "channel_mention"
    assert notice["key"].startswith(f"channel_mention_session:{api.project_id}:{session}:")

    await ack(api, "session", last_read_at=last)
    await api.restart()
    assert await mention_notices(api) == []
    assert "mentioned you" not in (await _prompt(api, session, host, shared))["user_text"]


async def test_ack_keeps_other_sessions_notice_only_for_its_remaining_unread_mail(api):
    # Given two sessions that both have old shared mail, and only the second one has personal mail.
    first = await codex_session(api, "c14101", name="first-reader")
    second = await codex_session(api, "c14102", name="second-reader")
    shared_at = await _legacy_message(api, "leader-codex")
    personal_at = await _legacy_message(api, "second-reader")
    await _prompt(api, first, "codex", "leader-codex")
    await _prompt(api, second, "codex", "leader-codex")

    # When the first session clears its inbox up through the shared message.
    await ack(api, "first-reader", last_read_at=shared_at)
    await api.restart()

    # Then only the second session's personal unread remains in the ledger.
    [remaining] = await mention_notices(api)
    assert remaining["session_id"] == second and remaining["catalog_id"] == "channel_mention"
    details = await api.client.get(f"/api/notices/{remaining['key']}")
    assert details.json()["notice"]["params"]["n"] == 1
    assert {row["session_id"] for row in await mention_notices(api, "cleared")} == {first}
    await ack(api, "second-reader", last_read_at=personal_at)
    await api.restart()
    assert await mention_notices(api) == []


async def test_old_name_mail_moves_from_the_former_sessions_notice_on_takeover(api):
    # Given a session that renamed itself and whose old name still has unread mail.
    former = await cc_main(api, "c142", name="notice-before")
    await _legacy_message(api, "notice-before")
    await _prompt(api, former, "cc", "leader-cc")
    await api.declare(former, name="notice-after")
    [before] = await mention_notices(api)
    assert before["session_id"] == former

    # When a second session takes over the old name.
    holder = await cc_main(api, "c143", name="notice-before")
    await api.restart()

    # Then the old holder's notice is closed, and the next holder gets the unread mail.
    assert await mention_notices(api) == []
    assert "mentioned you" not in (await _prompt(api, former, "cc", "leader-cc"))["user_text"]
    model = (await _prompt(api, holder, "cc", "leader-cc"))["model_text"]
    assert f'channel_read_ack(channel="{CHANNEL}", reader="notice-before"' in model
    [after] = await mention_notices(api)
    assert after["session_id"] == holder


async def test_a_session_without_an_identity_only_receives_legacy_shared_mail(api):
    # Given old mail for a retired shared name and for a name nobody owns.
    session = codex_thread("c14401")
    await _legacy_message(api, "no-such-session")
    await _legacy_message(api, "leader-codex")

    # When a prompt without a stored identity asks first for the unowned name, then as the real hook.
    arbitrary = await _prompt(api, session, "codex", "no-such-session")
    shared = await _prompt(api, session, "codex", "leader-codex")

    # Then only the shared notice is delivered, using a host key that survives an upgrade.
    assert "mentioned you" not in arbitrary["user_text"]
    assert 'reader="leader-codex"' in shared["model_text"]
    await api.restart()
    [notice] = await mention_notices(api)
    assert notice["session_id"] == ""
    assert notice["key"].startswith(f"channel_mention_legacy:leader-codex:{api.project_id}:")
