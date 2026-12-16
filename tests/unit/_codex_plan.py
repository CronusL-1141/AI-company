"""Codex accounts sharing one set of session logs, up to the page's estimate.

The layout is the one an account manager leaves on disk: a default home with the real
``sessions`` and ``archived_sessions`` directories, and account homes whose own two are
links to them, each with a login and configuration of its own. Logs are read by the
production recorder, and estimates come back through the HTTP route. Only the remote
quota reading is replaced, by observations saved the way a capture saves them.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from aiteam.api.routes import account_usage as routes
from aiteam.clock import utc_now
from aiteam.services.codex_exec_launch_parser import wrapper_launch_metadata
from aiteam.services.codex_usage_recorder import CodexUsageRecorder
from aiteam.services.codex_usage_sources import source_namespace
from aiteam.services.pricing import load_catalog
from aiteam.storage.account_usage import AccountUsageRepository
from aiteam.storage.codex_usage_journal import CodexUsageJournalRepository
from aiteam.storage.engine_pool import engine_pool
from aiteam.storage.external_exec import ExternalExecRepository
from aiteam.storage.repository import StorageRepository
from aiteam.storage.usage_buckets import UsageBucketStore
from aiteam.types import (
    ExternalExecFinish,
    ExternalExecRegistration,
    PlanUsageSnapshot,
    PricingAccount,
    PricingQuotaSnapshot,
)

WEEK = timedelta(days=7)
WEEK_MS = int(WEEK.total_seconds() * 1000)
MODEL = "gpt-6-astra"  # $10 per million standard input tokens


def account_key(name: str) -> str:
    return hashlib.sha256(name.encode()).hexdigest()


def make_home(path: Path, *, shares: Path | None = None) -> Path:
    """A Codex home with its own login and configuration; with ``shares``, that home's logs."""
    path.mkdir(parents=True)
    (path / "auth.json").write_text(json.dumps({"login": path.name}))
    (path / "config.toml").write_text(f'model = "{path.name}"\n')
    for name in ("sessions", "archived_sessions"):
        if shares is None:
            (path / name).mkdir()
        else:
            (path / name).symlink_to(shares / name, target_is_directory=True)
    return path


@asynccontextmanager
async def two_accounts_in_one_log_directory(tmp_path: Path) -> AsyncIterator[SimpleNamespace]:
    """Two accounts, each in a home of its own, writing into the default home's logs."""
    default = make_home(tmp_path / "user" / ".codex")
    now = utc_now().replace(microsecond=0)
    state = SimpleNamespace(
        default=default, sessions=default / "sessions" / "2026" / "12" / "15",
        homes=[default, *(make_home(tmp_path / "accounts" / name, shares=default) for name in ("first", "second"))],
        url=f"sqlite+aiosqlite:///{tmp_path / 'os.db'}", path=tmp_path / "os.db", tmp=tmp_path,
        # The first account's window began two days ago, the second's five hours ago.
        first=now - timedelta(days=2) + WEEK, second=now - timedelta(hours=5) + WEEK, now=now,
    )
    await new_database(state.url)
    yield state
    for database in tmp_path.glob("*.db"):
        await engine_pool.get_engine(f"sqlite+aiosqlite:///{database}").dispose()


# ---------------------------------------------------------------- log lines


def line(kind: str, at: datetime, payload: dict) -> str:
    return json.dumps({"timestamp": at.isoformat(), "type": kind, "payload": payload}) + "\n"


def session(thread: str, at: datetime, *, provider: str = "openai", **extra: object) -> str:
    return line("session_meta", at, {"id": thread, "model_provider": provider, **extra})


def response(
    response_id: str, at: datetime, *, thread: str, tokens: int = 1000, model: str | None = MODEL,
    tier: str | None = "default", **extra: object,
) -> str:
    payload = {"response_id": response_id, "thread_id": thread, "model": model, "usage": _usage(tokens), **extra}
    return line("token_usage_record", at, payload if tier is None else {**payload, "service_tier": tier})


def quota(
    at: datetime, resets_at: datetime | None, *, tokens: int = 1000, limit_id: str = "codex", minutes: int = 10_080,
    also: tuple[int, datetime] | None = None,
) -> str:
    """The count after a response, with the window (and ``also`` a second one) it was served under."""
    limits = None if resets_at is None else {
        "limit_id": limit_id,
        "primary": {"used_percent": 1.0, "window_minutes": minutes, "resets_at": int(resets_at.timestamp())},
        "secondary": None if also is None else {
            "used_percent": 1.0, "window_minutes": also[0], "resets_at": int(also[1].timestamp())},
    }
    info = {"total_token_usage": _usage(tokens), "last_token_usage": _usage(tokens)}
    return line("event_msg", at, {"type": "token_count", "info": info, "rate_limits": limits})


def served(response_id: str, at: datetime, resets_at: datetime | None, *, thread: str, tokens: int = 1000,
           **fields: object) -> str:
    """A response and the count that follows it."""
    return (response(response_id, at, thread=thread, tokens=tokens, **fields)
            + quota(at + timedelta(milliseconds=400), resets_at, tokens=tokens))


def _usage(tokens: int) -> dict:
    return {"input_tokens": tokens, "cached_input_tokens": 0, "cache_write_input_tokens": 0, "output_tokens": 0,
            "reasoning_output_tokens": 0, "total_tokens": tokens}


def write(path: Path, *lines: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write("".join(lines))
    return path


# ---------------------------------------------------------------- runs of codex exec


def exec_run(state, thread: str, response_id: str, at: datetime) -> None:
    """A ``codex exec`` session of one response, whose log states no tier."""
    write(state.sessions / f"{thread}.jsonl", session(thread, at - timedelta(minutes=5), source="exec"),
          line("turn_context", at - timedelta(minutes=4), {"turn_id": "turn-one", "model": "gpt-6-astra"}),
          response(response_id, at, thread=thread, tier=None, turn_id="turn-one"),
          quota(at + timedelta(seconds=1), state.first))


async def launched_fast(state, thread: str, at: datetime) -> None:
    """The launch of that run at the fast tier, registered by its wrapper."""
    launches = ExternalExecRepository(state.url)
    await launches.init_db()
    launch = ExternalExecRegistration(
        invocation_id=str(uuid4()), source_namespace=source_namespace(state.default),
        started_at=at - timedelta(minutes=6), **wrapper_launch_metadata(["-c", "service_tier=fast", "p"]))
    await launches.register(launch)
    await launches.bind_thread(launch.invocation_id, thread)
    await launches.finish(launch.invocation_id, ExternalExecFinish(
        status="completed", exit_code=0, finished_at=at + timedelta(minutes=1)))


# ---------------------------------------------------------------- observations and the page


async def new_database(url: str) -> None:
    """The database as the API prepares it: its recorder also feeds the time-bucketed usage ledger."""
    await StorageRepository(db_url=url).init_db()


async def observe(
    url: str, key: str, percent: int, resets_at: datetime, *, at: datetime | None = None, duration_ms: int = WEEK_MS,
    limit_id: str = "codex",
) -> PlanUsageSnapshot:
    """Save one native quota reading, as a capture does."""
    shared = dict(snapshot_id=str(uuid4()), account_key=key, limit_id=limit_id, window_duration_ms=duration_ms,
                  observed_at=at or utc_now(), resets_at=resets_at, used_percent=percent)
    plan = PlanUsageSnapshot(**shared, activity_tokens=None, activity_scope=None, activity_observed_at=None)
    await AccountUsageRepository(url).save_capture(
        PricingAccount(account_key=key, label=key[:6], created_at=shared["observed_at"]),
        [PricingQuotaSnapshot(**shared, source="codex_app_server")], plan_snapshots=[plan])
    return plan


def new_recorder(url: str, home: Path, *, seconds: float = 30) -> CodexUsageRecorder:
    """The API's recorder over ``home``; time is ample unless a test limits it."""
    return CodexUsageRecorder(CodexUsageJournalRepository(url), codex_home=home, max_scan_seconds=seconds,
                              buckets=UsageBucketStore(url))


def app_with(url: str, recorder: CodexUsageRecorder | None) -> FastAPI:
    app = FastAPI()
    app.include_router(routes.router)
    app.state.codex_usage_recorder = recorder
    app.dependency_overrides[routes.get_account_repository] = lambda: AccountUsageRepository(url)
    return app


async def page(url: str, recorder: CodexUsageRecorder | None, key: str) -> list[dict]:
    """The estimates the account page receives."""
    transport = httpx.ASGITransport(app=app_with(url, recorder))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        reply = await client.get(f"/api/account-usage/{key}?include_pricing=false")
    assert reply.status_code == 200, reply.text[:300]
    if recorder is not None and recorder.last_result:
        assert "bucket_facts_projected" in recorder.last_result  # a tick did all that the API's does
    return reply.json()["data"]["pricing_plan_estimates"]


def dollars(tokens: Iterable[int]) -> Decimal:
    """What ``MODEL`` costs for these input tokens at the standard tier."""
    return sum((Decimal(count) for count in tokens), Decimal(0)) * Decimal(10) / Decimal(10**6)


def load_packaged() -> dict:
    """The price catalog this version ships, as plain data to make others from."""
    with pytest.MonkeyPatch.context() as patch:
        patch.delenv("AITEAM_PRICING_CATALOG", raising=False)
        return load_catalog().model_dump(mode="json")
