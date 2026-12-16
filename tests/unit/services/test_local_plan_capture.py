"""One native quota reading belongs to one login: a login that moved meanwhile discards it."""

from __future__ import annotations

import asyncio
import os
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiteam.clock import utc_now
from aiteam.services import local_plan_capture as capture_module
from aiteam.services.codex_account_capture import CodexAccountCaptureError
from aiteam.types import PlanUsageSnapshot, PricingAccount, PricingQuotaSnapshot

from .._codex_plan import WEEK_MS, account_key, make_home


def _reading(key: str):
    now = utc_now()
    shared = dict(snapshot_id="reading", account_key=key, limit_id="codex", window_duration_ms=WEEK_MS,
                  observed_at=now, resets_at=now + timedelta(days=3), used_percent=20)
    return (PricingAccount(account_key=key, label="Fixture", created_at=now),
            [PricingQuotaSnapshot(**shared, source="codex_app_server")],
            [PlanUsageSnapshot(**shared, activity_tokens=None, activity_scope=None, activity_observed_at=None)])


@pytest.fixture
def login(tmp_path, monkeypatch):
    """An account home of its own whose logs are another home's; ``during`` runs while quota is read."""
    home = make_home(tmp_path / "account", shares=make_home(tmp_path / ".codex"))
    state = SimpleNamespace(home=home, during=lambda: None, reading=_reading(account_key("first")), reads=0)

    async def capture_plan_quota():
        state.reads += 1
        state.during()
        return state.reading

    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setattr(capture_module, "capture_plan_quota", capture_plan_quota)
    return state


async def test_an_account_home_with_linked_logs_is_captured_as_read(login):
    assert await capture_module.capture_local_plan() == login.reading


@pytest.mark.parametrize("name", ["auth.json", "config.toml"])
async def test_a_login_or_configuration_rewritten_while_reading_discards_the_reading(login, name):
    def rewrite():
        (login.home / name).write_text("another login, another length")

    login.during = rewrite
    with pytest.raises(CodexAccountCaptureError, match="采样期间账号来源发生变化"):
        await capture_module.capture_local_plan()
    login.during = lambda: None
    assert await capture_module.capture_local_plan() == login.reading


async def test_a_home_pointed_elsewhere_while_reading_discards_the_reading(login, tmp_path, monkeypatch):
    other = make_home(tmp_path / "other", shares=tmp_path / ".codex")
    login.during = lambda: monkeypatch.setenv("CODEX_HOME", str(other))
    with pytest.raises(CodexAccountCaptureError, match="采样期间账号来源发生变化"):
        await capture_module.capture_local_plan()


@pytest.mark.parametrize("missing", ["login", "logs", "home"])
async def test_a_home_that_cannot_be_confirmed_is_not_asked_for_quota(login, missing):
    if missing == "login":
        (login.home / "auth.json").unlink()
    else:
        for name in ("sessions", "archived_sessions"):
            (login.home / name).unlink()
        if missing == "home":
            login.home.rename(login.home.with_name("gone"))
    with pytest.raises(CodexAccountCaptureError, match="暂不可确认"):
        await capture_module.capture_local_plan()
    assert login.reads == 0


async def test_cancellation_propagates(login, monkeypatch):
    started = asyncio.Event()

    async def wait_until_cancelled():
        started.set()
        await asyncio.Future()

    monkeypatch.setattr(capture_module, "capture_plan_quota", wait_until_cancelled)
    pending = asyncio.create_task(capture_module.capture_local_plan())
    await asyncio.wait_for(started.wait(), timeout=5)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending


def test_the_fence_is_metadata_only_and_refuses_links(login, monkeypatch):
    def forbidden_read(*args, **kwargs):
        raise AssertionError("the fence must never read credential contents")

    with monkeypatch.context() as guard:
        for name in ("read_text", "read_bytes", "open"):
            guard.setattr(Path, name, forbidden_read)
        fence = capture_module.login_fence(login.home)
        assert fence == capture_module.login_fence(login.home)
    (login.home / "auth.json").write_text("changed synthetic login")
    assert capture_module.login_fence(login.home) != fence
    elsewhere = login.home / "elsewhere.json"
    os.replace(login.home / "auth.json", elsewhere)
    (login.home / "auth.json").symlink_to(elsewhere)
    with pytest.raises(OSError):
        capture_module.login_fence(login.home)
