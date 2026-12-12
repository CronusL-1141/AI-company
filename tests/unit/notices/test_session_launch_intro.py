"""The first launch announcement through the pending notice API and its startup receipts."""

from __future__ import annotations

from datetime import timedelta

import pytest

from aiteam.api.session_launch import settings
from aiteam.clock import utc_now
from aiteam.services.notices import ledger
from aiteam.services.notices.detectors import session_launch_intro

from .conftest import api_client

ZH = "[AI Team OS] agent 现在可以经 AI Team OS 在 Orca 或终端里开新的会话窗口，可在设置里关闭。"
EN = (
    "[AI Team OS] Agents can now open new session windows in Orca or a terminal through AI Team OS. "
    "You can turn this off in Settings."
)


@pytest.fixture()
def db_url(tmp_path):
    return f"sqlite+aiosqlite:///{tmp_path / 'launch.db'}"


@pytest.fixture(autouse=True)
def launch_on_mac(monkeypatch):
    enabled, unavailable = settings.agent_enabled(), settings.unavailable_reason()
    settings.start({}, None)
    monkeypatch.setattr(session_launch_intro, "platform", "darwin")
    monkeypatch.setattr(session_launch_intro.SessionLaunchIntroDetector, "timeout_s", 10.0)
    monkeypatch.setitem(ledger.DEADLINE_S, "SessionStart", 10.0)
    yield
    settings.start({settings.KEY: enabled}, unavailable)


async def _pending(
    client, host: str, session: str, language: str, *, receipt=(), event="SessionStart", source="startup",
) -> dict:
    facts = {"entrypoint": "cli", "fallback_language": language}
    if receipt:
        facts["local_records"] = [{"kind": "emitted", "event": "SessionStart", "delivery_ids": list(receipt)}]
    response = await client.post("/api/notices/pending", json={
        "host": host, "event": event, "source": source, "session_id": session, "facts": facts,
    })
    assert response.status_code == 200
    return response.json()


async def test_announces_once_per_host_and_remembers_after_reopening_the_database(db_url) -> None:
    async with api_client(db_url) as (client, _):
        first_cc = await _pending(client, "cc", "cc-1", "zh")
        assert first_cc["user_text"] == ZH
        assert len(first_cc["delivery_ids"]) == 1

    async with api_client(db_url) as (client, _):
        assert (await _pending(client, "cc", "cc-2", "en", receipt=first_cc["delivery_ids"]))["user_text"] == ""
        first_codex = await _pending(client, "codex", "codex-1", "en")
        assert first_codex["user_text"] == EN
        assert len(first_codex["delivery_ids"]) == 1

    async with api_client(db_url) as (client, _):
        after = await _pending(client, "codex", "codex-2", "zh", receipt=first_codex["delivery_ids"])
        assert after["user_text"] == ""
        for host in ("cc", "codex"):
            response = await client.get(f"/api/notices/session_launch_intro:{host}")
            assert response.json()["notice"]["status"] == "cleared"


@pytest.mark.parametrize(("enabled", "reason", "platform_name"), [
    pytest.param(False, None, "darwin", id="switch-off"),
    pytest.param(True, "non_loopback", "darwin", id="api-unavailable"),
    pytest.param(True, None, "linux", id="manual-only"),
])
async def test_does_not_announce_when_agents_cannot_open_a_window(db_url, monkeypatch, enabled, reason, platform_name):
    settings.start({settings.KEY: enabled}, reason)
    monkeypatch.setattr(session_launch_intro, "platform", platform_name)
    async with api_client(db_url) as (client, _):
        assert (await _pending(client, "cc", "s1", "en"))["user_text"] == ""
        response = await client.get("/api/notices/session_launch_intro:cc")
        assert response.status_code == 404


async def test_only_a_new_session_triggers_the_first_announcement(db_url):
    async with api_client(db_url) as (client, _):
        for source in ("resume", "fork", "clear", "compact"):
            assert (await _pending(client, "cc", "existing", "en", source=source))["user_text"] == ""
        assert (await _pending(client, "cc", "new", "en"))["user_text"] == EN


async def test_disabling_agent_launch_prevents_retrying_an_undelivered_line(db_url, monkeypatch):
    async with api_client(db_url) as (client, _):
        assert (await _pending(client, "cc", "s1", "en"))["user_text"] == EN
        await settings.store(False)

        # The start reply was never written. After the in-flight minute,
        # the original session's next prompt would ordinarily retry it.
        later = utc_now() + timedelta(seconds=61)
        monkeypatch.setattr(ledger, "utc_now", lambda: later)
        prompt = await _pending(client, "cc", "s1", "en", event="UserPromptSubmit", source="")
        assert prompt["user_text"] == ""
