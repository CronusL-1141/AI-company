"""An imported time bucket yields to a measurement in the same quarter hour."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from sqlalchemy import insert, select

from aiteam.clock import from_timestamp
from aiteam.storage.codex_usage_journal import CodexUsageJournalRepository
from aiteam.storage.connection import get_engine, get_session, init_db
from aiteam.storage.models import (
    AgentModel,
    CodexUsageChargeModel,
    CodexUsageObservationModel,
    PricingUsageBucketModel,
    UsageTimeBucketModel,
)
from aiteam.storage.pricing_usage_buckets import add_up
from aiteam.storage.usage_buckets import BucketWrite, UsageBucketStore
from aiteam.sync import context as sync_context
from aiteam.types import HarnessId, UsageBucket
from unit._codex_journal import START, log, meta, modeled_ledger, record_all

EPOCH = 1_800_000_000
Usage, Pricing = UsageTimeBucketModel, PricingUsageBucketModel


@pytest.fixture
async def database(tmp_path: Path, migrated_db):
    with TemporaryDirectory(dir=tmp_path) as directory:
        url = migrated_db(Path(directory) / 'usage.db')
        await init_db(url)
        try:
            yield url
        finally:
            await get_engine(url).dispose()


async def add_import(url: str, source: str, epoch: int, *, model="model", tier="fast",
                     harness=HarnessId.CODEX):
    key = dict(source_id=source, bucket_epoch=epoch, model=model, service_tier=tier, origin_node="import:other")
    async with get_session(url) as session:
        await session.execute(insert(Usage).values(
            **key, harness=harness.value, measured_at=from_timestamp(epoch), requests=1,
            input_tokens=12, project_id="imported-project",
        ))
        await session.execute(insert(Pricing).values(
            **key, amount_pico_usd=8, priced_requests=1, assumed_tier_requests=0,
        ))


async def usage_rows(url: str):
    async with get_session(url) as session:
        return (await session.execute(select(
            Usage.source_id, Usage.bucket_epoch, Usage.model, Usage.service_tier,
            Usage.input_tokens, Usage.project_id, Usage.origin_node,
        ).order_by(Usage.source_id, Usage.bucket_epoch, Usage.model, Usage.service_tier))).all()


async def pricing_rows(url: str):
    async with get_session(url) as session:
        return (await session.execute(select(
            Pricing.source_id, Pricing.bucket_epoch, Pricing.service_tier, Pricing.amount_pico_usd, Pricing.origin_node,
        ).order_by(Pricing.source_id, Pricing.bucket_epoch, Pricing.service_tier))).all()


async def test_local_usage_displaces_both_imported_ledgers_across_model_and_tier(database: str, tmp_path: Path):
    log(tmp_path, "thread", [
        meta("thread"), modeled_ledger("response", (EPOCH - START.timestamp()) / 60, model="model", tokens=12)])
    await record_all(CodexUsageJournalRepository(database), tmp_path)
    async with get_session(database) as session:
        await session.execute(insert(AgentModel).values(
            id="lead", name="lead", role="leader", team_id="team",
            harness=HarnessId.CODEX.value, session_id="thread", project_id="local-project",
        ))
    await add_import(database, "thread", EPOCH, tier="")
    await add_import(database, "thread", EPOCH, model="older-model")
    await add_import(database, "thread", EPOCH + 900)
    await add_import(database, "other-thread", EPOCH)
    before = await usage_rows(database), await pricing_rows(database)
    store = UsageBucketStore(database)
    preview = await store.recompute_codex([EPOCH], apply=False)
    assert await usage_rows(database) == before[0]
    assert await pricing_rows(database) == before[1]
    assert preview.write == BucketWrite(inserted=1)
    assert (await store.recompute_codex([EPOCH], apply=True)).write == preview.write
    assert await usage_rows(database) == [
        ("other-thread", EPOCH, "model", "fast", 12, "imported-project", "import:other"),
        ("thread", EPOCH, "model", "", 12, "local-project", ""),
        ("thread", EPOCH + 900, "model", "fast", 12, "imported-project", "import:other"),
    ]
    assert await pricing_rows(database) == [
        ("other-thread", EPOCH, "fast", 8, "import:other"),
        ("thread", EPOCH + 900, "fast", 8, "import:other"),
    ]


async def test_local_claude_member_displaces_its_portable_id_without_touching_its_leader(database: str):
    await add_import(database, "claude-code:session:member", EPOCH, harness=HarnessId.CLAUDE_CODE)
    await add_import(database, "claude-code:session", EPOCH, harness=HarnessId.CLAUDE_CODE)
    async with get_session(database) as session:
        await session.execute(insert(AgentModel).values(
            id="local-member", name="member", role="worker", team_id="team",
            session_id="session", cc_tool_use_id="member", project_id="local-project",
        ))
    await UsageBucketStore(database).write_agent(
        "local-member", harness=HarnessId.CLAUDE_CODE,
        buckets=[UsageBucket(bucket_epoch=EPOCH, model="model", service_tier="", input_tokens=12, requests=1)],
    )
    assert await usage_rows(database) == [
        ("claude-code:session", EPOCH, "model", "fast", 12, "imported-project", "import:other"),
        ("local-member", EPOCH, "model", "", 12, "local-project", ""),
    ]
    assert await pricing_rows(database) == [("claude-code:session", EPOCH, "fast", 8, "import:other")]


async def test_settling_a_charge_displaces_both_ledgers_even_when_the_amount_is_equal(database: str):
    await add_import(database, "thread", EPOCH, tier="")
    await add_import(database, "thread", EPOCH, tier="fast")
    await add_import(database, "other-thread", EPOCH)
    async with get_session(database) as session:
        await session.execute(insert(CodexUsageChargeModel).values(
            response_id="response", source_id="thread", occurred_at=from_timestamp(EPOCH + 30),
            status="priced", model="model", tier_basis="logged", service_tier="", amount_pico_usd=8,
        ))
        await add_up(session, ["response"])
    assert await pricing_rows(database) == [
        ("other-thread", EPOCH, "fast", 8, "import:other"),
        ("thread", EPOCH, "", 8, ""),
    ]
    assert await usage_rows(database) == [
        ("other-thread", EPOCH, "model", "fast", 12, "imported-project", "import:other"),
    ]


@pytest.mark.parametrize("role, origins", [("center", ("desk",)), ("edge", ("", "desk"))])
async def test_pricing_across_quarters_displaces_only_the_sync_nodes_own_measurements(database, role, origins):
    # The second response on an edge predates sync. A different node's
    # journal entry shares the same time window but must not evict an import.
    records = [
        ("first", "desk", EPOCH, 10),
        ("second", origins[0], EPOCH + 900, 20),
        ("foreign", "other", EPOCH + 900, 30),
    ]
    for source, _, epoch, _ in records:
        await add_import(database, source, epoch)
    sync_context.set_process_node("desk", role, own_origins=origins)
    try:
        async with get_session(database) as session:
            for source, origin, epoch, amount in records:
                at = from_timestamp(epoch + 30)
                session.add(CodexUsageObservationModel(
                    observation_id=source, source_namespace="codex", source_id=source, saved_at=at,
                    occurred_at=at, response_id=source, kind="ledger", origin_node=origin, payload={},
                ))
                session.add(CodexUsageChargeModel(
                    response_id=source, source_id=source, occurred_at=at, status="priced",
                    model="model", tier_basis="logged", service_tier="", amount_pico_usd=amount,
                ))
            await session.flush()
            await add_up(session, ["first", "second", "foreign"])
        assert await pricing_rows(database) == [
            ("first", EPOCH, "", 10, "desk"),
            ("foreign", EPOCH + 900, "fast", 8, "import:other"),
            ("second", EPOCH + 900, "", 20, "desk"),
        ]
        assert await usage_rows(database) == [
            ("foreign", EPOCH + 900, "model", "fast", 12, "imported-project", "import:other"),
        ]
    finally:
        sync_context.set_process_node("", "standalone")
