"""Native per-response dollars cross real persistence without touching live data."""

import json
import os
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio

from aiteam.one_shot_child import OneShotChildError
from aiteam.services import local_plan_capture as capture
from aiteam.services.account_monitor import AccountMonitorRunner
from aiteam.services.plan_pricing import estimate_pricing_plan_capacity
from aiteam.services.pricing import load_catalog
from aiteam.storage import account_monitor as monitor_storage
from aiteam.storage import plan_summary_store
from aiteam.storage.account_monitor import MonitorRepository
from aiteam.storage.account_usage import AccountUsageRepository, SummaryUnavailableError
from aiteam.storage.codex_usage_journal import CodexUsageJournalRepository
from aiteam.storage.engine_pool import engine_pool
from aiteam.types import PlanUsageSnapshot, PricingAccount, PricingMonitorSettings, PricingQuotaSnapshot

from .._codex_journal import record_all

START = datetime(2026, 9, 15, tzinfo=UTC)
KEY = "a" * 64
REAL_LOCAL_SOURCE = capture._local_source


@pytest_asyncio.fixture
async def priced(tmp_path, monkeypatch):
    root = tmp_path / "codex"
    (root / "sessions").mkdir(parents=True)
    log = root / "sessions" / "real-format.jsonl"
    log.write_text(json.dumps({"type": "session_meta", "timestamp": START.isoformat(),
                              "payload": {"id": "one", "model_provider": "openai"}}) + "\n")
    url = f"sqlite+aiosqlite:///{tmp_path / 'prices.sqlite'}"
    repo = AccountUsageRepository(url)
    await repo.init_db()
    journal = CodexUsageJournalRepository(url)
    await journal.init_db()
    state = SimpleNamespace(root=root, log=log, now=START, percent=20, repo=repo, url=url,
                            generation="one", catalog=load_catalog(), journal=journal)

    async def tokens():
        account = PricingAccount(account_key=KEY, label="fixture", created_at=START)
        quotas, plans = [], []
        for bucket, minutes in (("codex", 300), ("codex", 10080), ("bengaifox", 10080)):
            data = dict(snapshot_id=str(uuid4()), account_key=KEY, limit_id=bucket,
                        window_duration_ms=minutes * 60_000, observed_at=state.now,
                        resets_at=START + timedelta(milliseconds=minutes * 60_000),
                        used_percent=state.percent)
            quotas.append(PricingQuotaSnapshot(**data, source="codex_app_server"))
            plans.append(PlanUsageSnapshot(**data, source="codex_local_logs", activity_tokens=0,
                                           activity_scope="b" * 64, activity_binding_at=START,
                                           activity_observed_at=state.now))
        return account, quotas, plans

    monkeypatch.setattr(capture, "capture_plan_quota", tokens)
    monkeypatch.setattr(capture, "_local_source", lambda: (root, state.generation))
    monkeypatch.setattr(capture, "load_catalog", lambda: state.catalog)
    yield state
    await engine_pool.get_engine(url).dispose()


ABSENT = object()  # the response carries no service_tier field at all


def append_response(state, model, *, input_tokens, cached=0, output=0, writes=0, tier="standard"):
    row = {"type": "token_usage_record", "timestamp": state.now.isoformat(), "payload": {
        "response_id": str(uuid4()), "model": model, "service_tier": tier, "usage": {
            "input_tokens": input_tokens, "cached_input_tokens": cached,
            "cache_write_input_tokens": writes, "output_tokens": output,
            "reasoning_output_tokens": output // 2,
        },
    }}
    if tier is ABSENT:
        del row["payload"]["service_tier"]
    with state.log.open("a") as stream:
        stream.write(json.dumps(row) + "\n")
    os.utime(state.log, (state.now.timestamp(), state.now.timestamp()))


async def save(state, *, record=True):
    """One monitor round; by default the recorder has caught up with the logs first."""
    if record:
        await record_all(state.journal, state.root)
    account, quotas, plans, prices = await capture.capture_local_plan_account(repository=state.repo)
    await state.repo.save_capture(account, quotas, plan_snapshots=plans, pricing_plan_snapshots=prices)
    return prices


async def test_fast_long_context_cache_categories_and_evidence_survive_reopen(priced):
    await save(priced)
    priced.now += timedelta(seconds=10)
    priced.percent += 1
    append_response(priced, "gpt-6-astra", input_tokens=300000, cached=250000,
                    writes=10000, output=1000, tier="priority")
    append_response(priced, "gpt-6-astra", input_tokens=300000, cached=300000,
                    output=1000, tier="priority")
    append_response(priced, "gpt-6-astra", input_tokens=300000, output=1000, tier="priority")
    await save(priced)
    await engine_pool.get_engine(priced.url).dispose()
    reopened = AccountUsageRepository(priced.url)
    latest = max((item for item in await reopened.list_plan_price_snapshots(KEY) if item.limit_id == "codex"),
                 key=lambda item: item.observed_at)
    sample = latest.pricing
    assert sorted(item.amount_usd for quote in sample.quotes for item in quote.items) == [
        Decimal("1.35"), Decimal("3.25"), Decimal("12.15"),
    ]
    assert latest.activity_usd == Decimal("16.75")
    assert all(entry.model_source == entry.service_tier_source == "payload" for entry in sample.entries)
    assert sample.complete


async def test_missing_tier_persists_as_an_assumption_without_resetting_estimate(priced):
    await save(priced)
    priced.now += timedelta(seconds=10)
    priced.percent += 1
    append_response(priced, "gpt-6-astra", input_tokens=1000, tier=None)
    await save(priced)
    await engine_pool.get_engine(priced.url).dispose()
    snapshots = await AccountUsageRepository(priced.url).list_plan_price_snapshots(KEY)
    latest = max((item for item in snapshots if item.limit_id == "codex"), key=lambda item: item.observed_at)
    assert latest.pricing.entries[0].service_tier_source == "standard_assumption"
    assert not latest.pricing.complete
    estimate = next(item for item in estimate_pricing_plan_capacity(snapshots, now=priced.now)
                    if item.limit_id == "codex")
    assert estimate.estimated_total_usd == Decimal("1.00")
    assert estimate.assumed_tier_request_count == estimate.priced_request_count == 1
    assert estimate.interval_start == START


@pytest.mark.asyncio
async def test_mixed_models_cache_and_one_percent_predict_dollars_after_reopen(priced):
    baseline = await save(priced)
    assert all(p.activity_usd == 0 for p in baseline if p.limit_id == "codex")
    priced.now += timedelta(seconds=10)
    append_response(priced, "gpt-6-astra", input_tokens=150000, cached=100000, output=1000)
    append_response(priced, "gpt-5.6-sol", input_tokens=150000, cached=50000, writes=1000, output=2000)
    priced.percent += 1
    current = await save(priced)
    main = [p for p in current if p.limit_id == "codex"]
    # Two short requests must not be merged into one long-context request. Packaged Standard
    # short rates: 0.65 for the first; 0.58625 for the second at its list price (since openai-2026-12-09.2).
    assert all(p.activity_usd == Decimal("1.23625") for p in main)
    assert len(main[0].pricing.entries) == 2
    assert all(item.rate_record.max_input_tokens == 272000 for item in main[0].pricing.quotes[0].items)
    await engine_pool.get_engine(priced.url).dispose()
    reopened = AccountUsageRepository(priced.url)
    history = await reopened.list_plan_price_snapshots(KEY)
    estimates = estimate_pricing_plan_capacity(history, now=priced.now)
    main_estimates = [p for p in estimates if p.limit_id == "codex"]
    assert all(p.estimated_total_usd == Decimal("123.625") for p in main_estimates)
    assert all(p.used_percent == 21 for p in main_estimates)
    assert all(p.status == "estimated" for p in main_estimates)
    # Separate Spark quota cannot use the main account's dollar counter.
    assert next(p for p in current if p.limit_id == "bengaifox").activity_usd is None


@pytest.mark.asyncio
async def test_long_context_uses_full_input_including_cache_and_whole_request_rates(priced):
    await save(priced)
    priced.now += timedelta(seconds=1)
    append_response(priced, "gpt-6-astra", input_tokens=272001, cached=270000, output=1000)
    priced.percent += 1
    result = await save(priced)
    sample = result[0]
    assert sample.activity_usd == Decimal("0.65502")
    rate = sample.pricing.quotes[0].items[0].rate_record
    assert rate.min_input_tokens == 272001
    assert rate.rates.input == Decimal("20")
    assert rate.rates.output == Decimal("75")


@pytest.mark.asyncio
async def test_spark_response_is_not_priced_into_the_main_bucket(priced):
    await save(priced)
    priced.now += timedelta(seconds=1)
    append_response(priced, "gpt-5.3-codex-spark", input_tokens=1000, output=50)
    append_response(priced, "gpt-6-astra", input_tokens=1000)
    result = await save(priced)
    assert result[0].activity_usd == Decimal("0.01")
    assert [entry.request.model for entry in result[0].pricing.entries] == ["gpt-6-astra"]


@pytest.mark.asyncio
async def test_missing_model_keeps_known_prediction_cumulative_and_original_binding(priced):
    baseline = await save(priced)
    priced.now += timedelta(seconds=1)
    append_response(priced, "gpt-6-astra", input_tokens=1000)
    append_response(priced, "future-unknown-model", input_tokens=1000)
    priced.percent += 1
    gap = await save(priced)
    assert gap[0].activity_usd is None
    assert gap[0].pricing.complete is False
    assert gap[0].pricing.quotes[0].priced_subtotal_usd == Decimal("0.01")
    estimates = estimate_pricing_plan_capacity(await priced.repo.list_plan_price_snapshots(KEY), now=priced.now)
    assert all(p.estimated_total_usd == Decimal("1") for p in estimates if p.limit_id == "codex")
    assert gap[0].prediction_activity_usd == Decimal(".01")
    priced.now += timedelta(seconds=1)
    priced.percent += 1
    append_response(priced, "gpt-6-astra", input_tokens=2000)
    rebound = await save(priced)
    assert rebound[0].activity_usd is None and rebound[0].pricing.complete
    assert rebound[0].prediction_activity_usd == Decimal(".03")
    assert rebound[0].activity_binding_at == baseline[0].activity_binding_at
    await engine_pool.get_engine(priced.url).dispose()
    history = await AccountUsageRepository(priced.url).list_plan_price_snapshots(KEY)
    estimates = estimate_pricing_plan_capacity(history, now=priced.now)
    assert all(p.estimated_total_usd == Decimal("1.5") for p in estimates if p.limit_id == "codex")


@pytest.mark.asyncio
async def test_catalog_hash_change_preserves_prediction_anchor_without_rewriting(priced):
    first = await save(priced)
    priced.now += timedelta(seconds=1)
    append_response(priced, "gpt-6-astra", input_tokens=1000)
    previous = await save(priced)
    priced.catalog = priced.catalog.model_copy(update={"version": "test-revised-catalog"})
    priced.now += timedelta(seconds=1)
    current = await save(priced)
    assert current[0].activity_usd is None
    assert current[0].prediction_activity_usd == previous[0].prediction_activity_usd == Decimal(".01")
    assert current[0].activity_scope != previous[0].activity_scope
    assert current[0].activity_binding_at == previous[0].observed_at
    history = await priced.repo.list_plan_price_snapshots(KEY)
    assert next(p for p in history if p.snapshot_id == first[0].snapshot_id) == first[0]
    assert next(p for p in history if p.snapshot_id == previous[0].snapshot_id) == previous[0]


@pytest.mark.asyncio
async def test_incomplete_view_prices_known_rows_and_missing_next_view_keeps_anchor(priced, monkeypatch):
    from aiteam.services.codex_local_usage import CodexLocalUsageError

    baseline = await save(priced)
    original = capture.project_journal

    async def incomplete_view(*args, **kwargs):
        view = await original(*args, **kwargs)
        return replace(view, counts={**view.counts, "pricing_incomplete": 1})

    monkeypatch.setattr(capture, "project_journal", incomplete_view)
    priced.now += timedelta(seconds=1)
    priced.percent += 1
    append_response(priced, "gpt-6-astra", input_tokens=1000)
    partial = await save(priced)
    assert partial[0].activity_usd is None and not partial[0].pricing.complete
    assert partial[0].prediction_activity_usd == Decimal(".01")

    async def unreadable_view(*args, **kwargs):
        raise CodexLocalUsageError("unreadable")

    monkeypatch.setattr(capture, "project_journal", unreadable_view)
    priced.now += timedelta(seconds=1)
    priced.percent += 1
    missing = await save(priced)
    assert missing[0].pricing is None and missing[0].activity_usd is None
    assert missing[0].prediction_activity_usd == Decimal(".01")
    assert missing[0].activity_binding_at == baseline[0].activity_binding_at
    estimates = estimate_pricing_plan_capacity(await priced.repo.list_plan_price_snapshots(KEY), now=priced.now)
    assert all(p.estimated_total_usd == Decimal(".5") for p in estimates if p.limit_id == "codex")


@pytest.mark.asyncio
async def test_source_change_during_the_journal_read_discards_dollars(priced, monkeypatch):
    await save(priced)
    priced.now += timedelta(seconds=1)
    actual = capture.project_journal

    async def changed(*args, **kwargs):
        result = await actual(*args, **kwargs)
        priced.generation = "changed"
        return result

    monkeypatch.setattr(capture, "project_journal", changed)
    result = await save(priced)
    assert all(p.activity_usd is None and p.pricing is None for p in result)


@pytest.mark.asyncio
async def test_one_journal_view_serves_tokens_and_prices_of_a_round(priced, monkeypatch):
    await save(priced)
    actual = capture.project_journal
    reads = 0

    async def append_after_view(*args, **kwargs):
        nonlocal reads
        reads += 1
        view = await actual(*args, **kwargs)
        if reads == 1:
            # A response recorded after this round's view belongs to the next round.
            append_response(priced, "gpt-6-astra", input_tokens=1000)
            await record_all(priced.journal, priced.root)
        return view

    monkeypatch.setattr(capture, "project_journal", append_after_view)
    priced.now += timedelta(seconds=10)
    first = await save(priced)
    assert reads == 1
    assert first[0].activity_usd == 0 and first[0].pricing.entries == []
    assert all(item.activity_tokens == 0 for item in await priced.repo.list_plan_snapshots(KEY))
    priced.now += timedelta(seconds=10)
    append_response(priced, "gpt-6-astra", input_tokens=2000)
    second = await save(priced)
    assert reads == 2 and second[0].activity_usd == Decimal("0.03")
    assert sum(entry.request.input_tokens for entry in second[0].pricing.entries) == 3000
    token_history = await priced.repo.list_plan_snapshots(KEY)
    assert all(item.activity_tokens == 3000 for item in token_history if item.observed_at == priced.now)


def real_local_source(state, monkeypatch):
    """Exercise real config/stat/reader code; only the remote quota is a fixture."""
    (state.root / "auth.json").write_text("synthetic credentials, never read")
    config = state.root / "config.toml"
    config.write_text(
        'forced_login_method = "chatgpt"\nmodel_provider = "fixture"\n'
        '[model_providers.fixture]\nbase_url = "https://chatgpt.com/backend-api/codex"\n'
        'requires_openai_auth = true\nwire_api = "responses"\n'
    )
    configured_at = START - timedelta(minutes=1)
    os.utime(config, (configured_at.timestamp(), configured_at.timestamp()))
    state.log.write_text(json.dumps({"type": "session_meta", "timestamp": START.isoformat(),
                                    "payload": {"id": "one", "model_provider": "fixture"}}) + "\n")
    monkeypatch.setenv("CODEX_HOME", str(state.root))
    monkeypatch.setattr(capture, "_local_source", REAL_LOCAL_SOURCE)
    return config, configured_at


@pytest.mark.asyncio
@pytest.mark.parametrize("rewrite", ["touch", "mcp", "atomic_replace"])
async def test_config_rewrite_preserves_dollars_alias_evidence_and_binding_after_reopen(priced, monkeypatch, rewrite):
    config, configured_at = real_local_source(priced, monkeypatch)
    first = await save(priced)
    baseline_scope = first[0].activity_scope
    for index in (1, 2):
        # The real session metadata predates this rewrite. Moving the alias
        # boundary to its new mtime would wrongly exclude both new responses.
        new_time = (START + timedelta(seconds=index * 10 - 1)).timestamp()
        if rewrite == "mcp":
            config.write_text(config.read_text() + f'\n[mcp_servers.fixture{index}]\nurl = "http://localhost:1/"\n')
        elif rewrite == "atomic_replace":
            replacement = config.with_suffix(".replacement")
            replacement.write_text(config.read_text() + "\n# formatting only\n")
            replacement.replace(config)
        os.utime(config, (new_time, new_time))
        await engine_pool.get_engine(priced.url).dispose()
        priced.repo = AccountUsageRepository(priced.url)
        priced.now = START + timedelta(seconds=index * 10)
        priced.percent = 20 + index
        append_response(priced, "gpt-6-astra", input_tokens=1000)
        current = await save(priced)
        main = next(item for item in current if item.limit_id == "codex")
        assert main.activity_scope == baseline_scope
        assert main.activity_binding_at == START
        assert main.activity_usd == Decimal("0.01") * index
        history = await priced.repo.list_plan_snapshots(KEY)
        assert all(item.activity_provider_configured_at == configured_at for item in history)
        assert all(item.activity_tokens == 1000 * index for item in history if item.observed_at == priced.now)
    estimates = estimate_pricing_plan_capacity(await priced.repo.list_plan_price_snapshots(KEY), now=priced.now)
    assert all(item.estimated_total_usd == Decimal("1") for item in estimates if item.limit_id == "codex")


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["route", "auth"])
async def test_real_route_or_login_change_starts_new_binding_without_backfill(priced, monkeypatch, change):
    config, _ = real_local_source(priced, monkeypatch)
    first = await save(priced)
    if change == "route":
        config.write_text(config.read_text().replace(
            "https://chatgpt.com/backend-api/codex", "https://example.invalid/v1",
        ))
        os.utime(config, (START.timestamp() + 1, START.timestamp() + 1))
    else:
        (priced.root / "auth.json").write_text("other synthetic credentials, never read")
    priced.now += timedelta(seconds=10)
    append_response(priced, "gpt-6-astra", input_tokens=1000)
    current = await save(priced)
    assert current[0].activity_scope != first[0].activity_scope
    assert current[0].activity_usd is None and current[0].pricing is None
    assert current[0].prediction_activity_usd == 0
    assert current[0].activity_binding_at == priced.now
    history = await priced.repo.list_plan_price_snapshots(KEY)
    assert next(item for item in history if item.snapshot_id == first[0].snapshot_id) == first[0]


@pytest.mark.asyncio
async def test_semantically_identical_rewrite_during_capture_still_trips_stat_fence(priced, monkeypatch):
    config, _ = real_local_source(priced, monkeypatch)
    await save(priced)
    original = capture.project_journal

    async def rewrite_after_read(*args, **kwargs):
        result = await original(*args, **kwargs)
        config.write_text(config.read_text() + "\n# racing rewrite\n")
        return result

    monkeypatch.setattr(capture, "project_journal", rewrite_after_read)
    priced.now += timedelta(seconds=10)
    append_response(priced, "gpt-6-astra", input_tokens=1000)
    current = await save(priced)
    assert all(item.activity_usd is None and item.pricing is None for item in current)
    tokens = await priced.repo.list_plan_snapshots(KEY)
    assert all(item.activity_tokens is None for item in tokens if item.observed_at == priced.now)


async def test_a_failed_summary_rebuild_fails_the_round_instead_of_marking_the_cycle(priced, monkeypatch):
    """Infrastructure is not data: nothing is saved and the next round retries.

    Saved as an unavailable price instead, the failure would mark the whole quota
    cycle pricing_unavailable until the next quota reset (up to a week).
    """
    monkeypatch.setattr(monitor_storage, "utc_now", lambda: priced.now)
    monitors = MonitorRepository(priced.url)
    await monitors.init_db()
    await save(priced)
    await monitors.configure(KEY, PricingMonitorSettings(enabled=True, interval_ms=30000))
    runner = AccountMonitorRunner(monitors, clock=lambda: priced.now)
    real_child, broken = plan_summary_store.run_rebuild_child, [True]

    async def child(path, key):
        if broken[0]:
            raise OneShotChildError("summary rebuild killed after 120.0s", kind="timeout")
        return await real_child(path, key)

    monkeypatch.setattr(plan_summary_store, "run_rebuild_child", child)
    with sqlite3.connect(priced.url.removeprefix("sqlite+aiosqlite:///")) as database:
        database.execute("DELETE FROM account_plan_summaries")  # stale, as after an upgrade
    before = len(await priced.repo.list_plan_price_snapshots(KEY))

    priced.now += timedelta(seconds=30)
    priced.percent += 1
    append_response(priced, "gpt-6-astra", input_tokens=1000)
    with pytest.raises(SummaryUnavailableError):
        await capture.capture_local_plan_account(repository=priced.repo)
    assert await runner.tick() is True
    state = await monitors.get(KEY)
    assert state.status == "error" and state.last_error.startswith("套餐统计摘要暂时无法更新")
    assert len(await priced.repo.list_plan_price_snapshots(KEY)) == before  # nothing saved

    broken[0] = False
    priced.now += timedelta(seconds=30)
    assert await runner.tick() is True
    assert (await monitors.get(KEY)).status == "waiting"
    history = await priced.repo.list_plan_price_snapshots(KEY)
    latest = [item for item in history if item.observed_at == priced.now and item.limit_id == "codex"]
    assert latest and all(
        item.activity_usd is not None and item.prediction_activity_usd is not None for item in latest
    )
    estimates = await priced.repo.pricing_plan_estimates(KEY, now=priced.now)
    assert estimates == estimate_pricing_plan_capacity(history, now=priced.now)
    assert all(item.reason_code is None for item in estimates if item.limit_id == "codex")


async def test_an_unreadable_journal_fails_the_monitor_round_and_the_next_resumes_it(priced, monkeypatch):
    """A locked or missing journal is infrastructure: no quota, tokens or dollars are saved.

    Recorded as an unavailable sample instead, it would break the usage segment
    and lose every response between the last good round and the next one.
    """
    from aiteam.storage.codex_usage_journal import CodexUsageJournalUnavailableError

    monkeypatch.setattr(monitor_storage, "utc_now", lambda: priced.now)
    monitors = MonitorRepository(priced.url)
    await monitors.init_db()
    baseline = await save(priced)
    await monitors.configure(KEY, PricingMonitorSettings(enabled=True, interval_ms=30000))
    runner = AccountMonitorRunner(monitors, clock=lambda: priced.now)
    real = capture.project_journal

    async def locked(*args, **kwargs):
        raise CodexUsageJournalUnavailableError("OperationalError")

    monkeypatch.setattr(capture, "project_journal", locked)
    before = len(await priced.repo.list_plan_price_snapshots(KEY))
    priced.now += timedelta(seconds=30)
    priced.percent += 1
    append_response(priced, "gpt-6-astra", input_tokens=1000)
    await record_all(priced.journal, priced.root)
    assert await runner.tick() is True
    state = await monitors.get(KEY)
    assert state.status == "error" and state.last_error.startswith("本机用量记录暂时无法读取")
    assert len(await priced.repo.list_plan_price_snapshots(KEY)) == before

    monkeypatch.setattr(capture, "project_journal", real)
    priced.now += timedelta(seconds=30)
    assert await runner.tick() is True
    assert (await monitors.get(KEY)).status == "waiting"
    await engine_pool.get_engine(priced.url).dispose()
    reopened = AccountUsageRepository(priced.url)
    latest = max((item for item in await reopened.list_plan_snapshots(KEY) if item.limit_id == "codex"),
                 key=lambda item: item.observed_at)
    assert latest.observed_at == priced.now and latest.activity_tokens == 1000
    assert latest.activity_binding_at == baseline[0].activity_binding_at
    prices = max((item for item in await reopened.list_plan_price_snapshots(KEY) if item.limit_id == "codex"),
                 key=lambda item: item.observed_at)
    assert prices.prediction_activity_usd == Decimal("0.01")


async def test_a_capture_behind_the_saved_latest_carries_no_prediction_and_heals(priced):
    """Clock stepped back: the late capture is saved without dollars, then all agrees again."""
    await save(priced)
    priced.now += timedelta(seconds=10)
    priced.percent += 1
    append_response(priced, "gpt-6-astra", input_tokens=1000)
    await save(priced)
    ahead = priced.now
    priced.now -= timedelta(seconds=5)
    late = await save(priced)
    assert late and all(item.prediction_activity_usd is None and item.pricing is None for item in late)

    priced.now = ahead + timedelta(seconds=10)
    priced.percent += 1
    append_response(priced, "gpt-6-astra", input_tokens=2000)
    healed = await save(priced)
    assert all(item.prediction_activity_usd is not None for item in healed if item.limit_id == "codex")
    history = await priced.repo.list_plan_price_snapshots(KEY)
    assert await priced.repo.pricing_plan_estimates(KEY, now=priced.now) == (
        estimate_pricing_plan_capacity(history, now=priced.now)
    )


async def test_requested_launch_prices_fast_persist_and_rebuild_without_changing_native_facts(priced, monkeypatch):
    from aiteam.services import codex_exec_launch
    from aiteam.services.codex_usage_journal import source_namespace
    from aiteam.storage import account_usage as usage_storage
    from aiteam.types import CodexLaunchTierEvidence, PricingPlanAnchorReset

    evidence = CodexLaunchTierEvidence(
        launch_id="bound-new-exec", source_namespace=source_namespace(priced.root), thread_id="one",
        requested_service_tier="fast", started_at=START, finished_at=START + timedelta(seconds=20),
        binding_source="cc_stdout_thread_started",
    )
    calls = []

    async def launches(db_url, **kwargs):
        calls.append((db_url, kwargs))
        return [evidence]

    monkeypatch.setattr(codex_exec_launch, "load_launch_tier_evidence", launches)
    metadata = json.loads(priced.log.read_text())
    metadata["payload"]["source"] = "exec"
    priced.log.write_text(json.dumps(metadata) + "\n")
    baseline = await save(priced)
    original_baseline = [item.model_dump(mode="json") for item in baseline]
    monkeypatch.setattr(usage_storage, "utc_now", lambda: priced.now)
    anchors = []
    for item in baseline:
        if item.limit_id == "codex":
            anchors.append(await priced.repo.reset_plan_anchor(
                KEY, PricingPlanAnchorReset(limit_id="codex", window_duration_ms=item.window_duration_ms),
            ))
    original_anchors = [item.model_dump(mode="json") for item in anchors]
    context = {"timestamp": (START + timedelta(seconds=1)).isoformat(), "type": "turn_context",
               "payload": {"turn_id": "first-turn", "model": "gpt-6-astra"}}
    with priced.log.open("a") as stream:
        stream.write(json.dumps(context) + "\n")
    priced.now += timedelta(seconds=5)
    priced.percent += 1
    append_response(priced, "gpt-6-astra", input_tokens=1000)
    prior = await save(priced)
    priced.now += timedelta(seconds=5)
    priced.percent += 1
    with priced.log.open("a") as stream:
        for response, tier in (("requested", "missing"), ("observed", "standard"), ("assumed", None)):
            payload = {"response_id": response, "model": "gpt-6-astra", "thread_id": "one",
                       "turn_id": "first-turn", "usage": {"input_tokens": 1000, "cached_input_tokens": 0,
                        "cache_write_input_tokens": 0, "output_tokens": 0}}
            if tier != "missing":
                payload["service_tier"] = tier
            stream.write(json.dumps({"type": "token_usage_record", "timestamp": priced.now.isoformat(),
                                     "payload": payload}) + "\n")
    os.utime(priced.log, (priced.now.timestamp(), priced.now.timestamp()))
    await save(priced)
    # Evidence is only looked up for a response that could use it.
    assert calls == [
        (priced.url, {"codex_home": priced.root, "since": START + timedelta(seconds=5), "until": priced.now}),
    ]
    await engine_pool.get_engine(priced.url).dispose()
    reopened = AccountUsageRepository(priced.url)
    snapshots = await reopened.list_plan_price_snapshots(KEY)
    latest = max((item for item in snapshots if item.limit_id == "codex"), key=lambda item: item.observed_at)
    assert latest.pricing.pricing_mode == "launch_requested"
    assert not latest.pricing.complete
    assert latest.activity_usd is None
    assert latest.prediction_activity_usd == Decimal("0.05")  # .01 old + .02 Fast + .01 observed + .01 assumed
    previous = next(item for item in prior if item.window_duration_ms == latest.window_duration_ms)
    assert previous.prediction_activity_usd == Decimal("0.01")
    assert latest.activity_scope == previous.activity_scope
    assert latest.activity_binding_at == previous.activity_binding_at == START
    assert [item.model_dump(mode="json") for item in await reopened.list_plan_anchors(KEY)] == original_anchors
    by_id = {entry.request.request_id: entry for entry in latest.pricing.entries}
    assert by_id["requested"].service_tier_source == "launch_requested"
    assert by_id["requested"].launch_id == "bound-new-exec"
    assert by_id["observed"].service_tier_source == "payload"
    assert by_id["assumed"].service_tier_source == "standard_assumption"
    estimates = await reopened.pricing_plan_estimates(KEY, now=priced.now)
    expected = [item.model_dump(mode="json") for item in estimates]
    for item in estimates:
        if item.limit_id == "codex":
            assert item.requested_tier_request_count == item.assumed_tier_request_count == 1
            assert item.priced_request_count == 4
            assert item.reason_code == "pricing_incomplete"
            assert item.estimated_total_usd == Decimal("2.50")
            assert item.interval_start == START
    immutable = [item.model_dump(mode="json") for item in snapshots]
    await engine_pool.get_engine(priced.url).dispose()
    # Simulate an old cached summary. Rebuild folds immutable samples only.
    with sqlite3.connect(priced.url.removeprefix("sqlite+aiosqlite:///")) as database:
        rows = database.execute("SELECT account_key, kind, payload FROM account_plan_summaries").fetchall()
        for key, kind, raw in rows:
            payload = json.loads(raw)
            payload["version"] = 1
            database.execute("UPDATE account_plan_summaries SET payload = ? WHERE account_key = ? AND kind = ?",
                             (json.dumps(payload), key, kind))
    rebuilt = AccountUsageRepository(priced.url)
    actual = await rebuilt.pricing_plan_estimates(KEY, now=priced.now)
    assert [item.model_dump(mode="json") for item in actual] == expected
    assert [item.model_dump(mode="json") for item in await rebuilt.list_plan_price_snapshots(KEY)] == immutable
    for item in await rebuilt.list_plan_price_snapshots(KEY):
        if item.snapshot_id in {row["snapshot_id"] for row in original_baseline}:
            assert item.model_dump(mode="json") in original_baseline
    # A later capture reuses the old request IDs: tokens/receipts never add them twice.
    priced.now += timedelta(seconds=1)
    await save(priced)
    latest_estimates = await priced.repo.pricing_plan_estimates(KEY, now=priced.now)
    for item in latest_estimates:
        if item.limit_id == "codex":
            assert item.requested_tier_request_count == item.assumed_tier_request_count == 1
            assert item.priced_request_count == 4


async def test_launch_evidence_failure_prices_without_evidence_instead_of_losing_the_round(
    priced, monkeypatch, caplog,
):
    from aiteam.services import codex_exec_launch

    calls = []

    async def unavailable(db_url, **kwargs):
        calls.append(kwargs)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(codex_exec_launch, "load_launch_tier_evidence", unavailable)
    metadata = json.loads(priced.log.read_text())
    metadata["payload"]["source"] = "exec"  # a fresh exec whose response lacks a native tier
    priced.log.write_text(json.dumps(metadata) + "\n")
    await save(priced)
    priced.now += timedelta(seconds=10)
    priced.percent += 1
    append_response(priced, "gpt-6-astra", input_tokens=1000, tier=ABSENT)
    with caplog.at_level("WARNING", logger=capture.__name__):
        prices = await save(priced)
    assert len(calls) == 1
    assert "launch tier evidence unavailable" in caplog.text and "OperationalError" in caplog.text
    assert "database is locked" not in caplog.text
    assert all(item.pricing is not None for item in prices if item.limit_id == "codex")
    await engine_pool.get_engine(priced.url).dispose()
    reopened = AccountUsageRepository(priced.url)
    tokens = max((item for item in await reopened.list_plan_snapshots(KEY) if item.limit_id == "codex"),
                 key=lambda item: item.observed_at)
    assert tokens.observed_at == priced.now and tokens.activity_tokens == 1000
    latest = max((item for item in await reopened.list_plan_price_snapshots(KEY) if item.limit_id == "codex"),
                 key=lambda item: item.observed_at)
    assert latest.observed_at == priced.now
    assert latest.pricing.pricing_mode == "standard_equivalent"
    assert latest.pricing.entries[0].service_tier_source == "standard_assumption"  # no requested tier
    assert latest.prediction_activity_usd == Decimal("0.01")  # 1,000 standard input tokens
