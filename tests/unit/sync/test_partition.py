"""Data derived from observations is computed from this node's own rows only.

The center holds an edge's usage facts and quota samples (its session face), but the
edge computed what derives from them: the projection's journal positions are numbered
in the edge's database, and two machines' samples of one account folded together
break each other's quota cycles. So adding up an account's usage, the sampling's
starting point and the plan estimates see only this node's partition (aiteam.storage.partition):
every row standalone, the center's own rows on the center. Rows are written with
another origin directly, as the center's intake writes them.
"""

from __future__ import annotations

import asyncio
import math
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from aiteam import clock
from aiteam.cli.app import app as cli
from aiteam.services.codex_usage_pricer import CodexUsagePricer
from aiteam.services.plan_window_usage import WindowInterval
from aiteam.storage.account_usage import AccountUsageRepository
from aiteam.storage.codex_usage_charges import CodexUsageChargeRepository
from aiteam.storage.connection import close_db
from aiteam.storage.repository import StorageRepository
from aiteam.sync import context as sync_context
from aiteam.sync import node as node_module
from aiteam.types import CodexUsageObservation, CodexUsageTokens, PlanUsageSnapshot, PricingAccount

CENTER, EDGE, KEY = "mini-c0de", "air-ed9e", "a" * 64
T0 = datetime(2026, 11, 15, 8, 0, tzinfo=UTC)


@pytest.fixture()
async def node(tmp_path: Path, migrated_db):
    url = migrated_db(tmp_path / 'node.db')
    repository = StorageRepository(db_url=url)
    await repository.init_db()
    yield url, tmp_path / "node.db"
    sync_context.set_process_node("", "standalone")
    await close_db()


def _as_center() -> None:
    sync_context.set_process_node(CENTER, "center", own_origins=(CENTER,))


def _write(path: Path, sql: str, *params) -> None:
    con = sqlite3.connect(path)
    try:
        con.execute(sql, params)
        con.commit()
    finally:
        con.close()


RESETS = T0 + timedelta(hours=4)


def _fact(path: Path, response: str, seq: int, origin: str, occurred: datetime) -> None:
    """A response and the quota window its log stated, as the recorder stores them."""
    observation = CodexUsageObservation(
        observation_id=f"{seq:064x}", source_namespace="e" * 64, source_id="f" * 64, generation=0, byte_start=0,
        byte_end=1, line_sha256="0" * 64, kind="ledger", occurred_at=occurred, saved_at=occurred,
        response_id=response, session_id="s1", thread_id="s1", provider="openai", model="gpt-6-astra",
        model_source="payload", usage=CodexUsageTokens(
            input_tokens=1000, cached_input_tokens=0, cache_write_input_tokens=0, output_tokens=0))
    moment = occurred.strftime("%Y-%m-%d %H:%M:%S.%f")
    _write(path, "INSERT INTO codex_usage_observations (observation_id, source_namespace, source_id, saved_at, "
                 "payload, seq, kind, occurred_at, response_id, session_id, origin_node, origin_seq) "
                 "VALUES (?, 'ns', 'src', ?, ?, ?, 'ledger', ?, ?, 's1', ?, ?)",
           observation.observation_id, moment, observation.model_dump_json(), seq, moment, response, origin,
           seq + 100 if origin else None)
    _write(path, "INSERT INTO codex_usage_charges (response_id, occurred_at, limit_id, primary_window_ms, "
                 "primary_resets_at, status) VALUES (?, ?, 'codex', 18000000, ?, 'awaiting')",
           response, moment, RESETS.strftime("%Y-%m-%d %H:%M:%S.%f"))


def _plan(path: Path, snapshot_id: str, origin: str, observed: datetime) -> None:
    snapshot = PlanUsageSnapshot(
        snapshot_id=snapshot_id, account_key=KEY, limit_id="codex", used_percent=10, window_duration_ms=18_000_000,
        resets_at=RESETS, observed_at=observed, activity_tokens=None, activity_scope=None, activity_observed_at=None)
    _write(path, "INSERT INTO account_plan_snapshots (id, account_key, observed_at, payload, origin_node) "
                 "VALUES (?, ?, ?, ?, ?)", snapshot_id, KEY, observed.strftime("%Y-%m-%d %H:%M:%S.%f"),
           snapshot.model_dump_json(), origin)


async def test_a_windows_usage_adds_up_this_nodes_responses_only(node, tmp_path) -> None:
    """A database merged from two machines' holds both machines' responses, each with what it cost."""
    url, path = node
    _plan(path, "own", CENTER, T0)
    _fact(path, "r-own", 1, CENTER, T0)
    _fact(path, "r-edge", 2, EDGE, T0 + timedelta(minutes=1))
    assert await CodexUsagePricer(url, tmp_path).run(deadline=math.inf) == 2
    interval = WindowInterval(KEY, "codex", 18_000_000, RESETS, since=RESETS - timedelta(hours=5), until=RESETS)

    async def priced() -> int:
        return (await CodexUsageChargeRepository(url).window_usage(interval, now=T0)).priced

    assert await priced() == 2  # standalone: every response
    _as_center()
    assert await priced() == 1


async def test_the_check_by_hand_takes_the_same_rows_as_the_page(node, tmp_path, monkeypatch) -> None:
    """On the center: an edge's later reading and its responses, which come without their charges, are not its own."""
    url, path = node
    _write(path, "INSERT INTO account_usage_accounts (account_key, created_at, payload) VALUES (?, ?, ?)", KEY,
           T0.strftime("%Y-%m-%d %H:%M:%S.%f"),
           PricingAccount(account_key=KEY, label="one", created_at=T0).model_dump_json())
    sampled = T0 + timedelta(minutes=2)
    _plan(path, "own", CENTER, sampled)
    _plan(path, "edge-newer", EDGE, T0 + timedelta(minutes=5))
    _fact(path, "r-own", 1, CENTER, T0)
    assert await CodexUsagePricer(url, tmp_path).run(deadline=math.inf) == 1
    _fact(path, "r-edge", 2, EDGE, T0 + timedelta(minutes=1))
    _write(path, "DELETE FROM codex_usage_charges WHERE response_id = 'r-edge'")
    _write(path, "INSERT OR REPLACE INTO sync_state (id, node_id, capture, registered_node, registered_role, "
                 "hardware_uuid) VALUES (1, ?, 0, ?, 'center', 'THIS-MACHINE')", CENTER, CENTER)
    monkeypatch.setattr(node_module, "hardware_uuid", lambda: "THIS-MACHINE")
    monkeypatch.setattr(clock, "utc_now", lambda: T0 + timedelta(minutes=6))
    result = await asyncio.to_thread(CliRunner().invoke, cli, ["account-usage", "check", "--db", str(path)])
    assert result.exit_code == 0, result.output
    assert "请求 1 次" in result.output and f"到 {sampled.astimezone():%m-%d %H:%M}" in result.output


async def test_estimates_read_this_nodes_latest_observation(node) -> None:
    url, path = node
    _plan(path, "own-older", CENTER, T0)
    _plan(path, "edge-newer", EDGE, T0 + timedelta(minutes=5))
    accounts = AccountUsageRepository(url)

    async def shown() -> list[str]:
        return [item.end_snapshot_id for item in await accounts.pricing_plan_estimates(
            KEY, now=T0 + timedelta(minutes=6), recorder=None)]

    assert await shown() == ["edge-newer"]
    _as_center()
    assert await shown() == ["own-older"]


async def test_other_nodes_quota_is_shown_as_their_latest_observation(node) -> None:
    url, path = node
    _plan(path, "own", CENTER, T0)
    _plan(path, "edge-older", EDGE, T0 + timedelta(minutes=1))
    _plan(path, "edge-latest", EDGE, T0 + timedelta(minutes=2))
    accounts = AccountUsageRepository(url)
    assert await accounts.latest_plan_snapshots_elsewhere() == []  # standalone: nothing is elsewhere
    _as_center()
    assert [(origin, s.snapshot_id) for origin, s in await accounts.latest_plan_snapshots_elsewhere()] == [
        (EDGE, "edge-latest")]


async def test_deleting_a_project_on_the_center_deletes_only_its_own_session_rows(node) -> None:
    """The edge deletes its own teams of the project when the deletion reaches it; the
    center deleting them too would make it a second writer of the edge's rows."""
    url, path = node
    repository = StorageRepository(db_url=url)
    project = await repository.create_project(name="doomed", root_path="/work/doomed")
    for team_id, origin in (("t-center", CENTER), ("t-edge", EDGE), ("t-baseline", "")):
        _write(path, "INSERT INTO teams (id, name, mode, status, summary, config, created_at, updated_at, "
                     "project_id, origin_node) VALUES (?, ?, 'coordinate', 'active', '', '{}', '2026-11-15', "
                     "'2026-11-15', ?, ?)", team_id, f"session-{team_id}", project.id, origin)
        _write(path, "INSERT INTO events (id, type, source, data, timestamp, entity_id, origin_node) VALUES "
                     "(?, 'team.created', 'test', '{}', '2026-11-15', ?, ?)", f"e-{team_id}", team_id, origin)
    _as_center()
    assert await repository.delete_project(project.id)
    con = sqlite3.connect(path)
    try:
        assert sorted(con.execute("SELECT id FROM teams").fetchall()) == [("t-baseline",), ("t-edge",)]
        assert sorted(con.execute("SELECT id FROM events").fetchall()) == [("e-t-baseline",), ("e-t-edge",)]
    finally:
        con.close()
