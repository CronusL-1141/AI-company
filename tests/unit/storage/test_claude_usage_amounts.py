"""Claude Code usage and amounts settle under the same SQLite key."""

from pathlib import Path

import pytest
from sqlalchemy import insert, select, text
from sqlalchemy.exc import IntegrityError

from aiteam.clock import from_timestamp
from aiteam.storage.connection import begin_write, get_engine, get_session, init_db
from aiteam.storage.models import AgentModel
from aiteam.storage.models import PricingUsageBucketModel as Price
from aiteam.storage.models import UsageTimeBucketModel as Usage
from aiteam.storage.usage_buckets import (
    BucketWrite,
    ClaudeBucketBackfill,
    UsageBucketStore,
    backfill_claude_source_buckets,
)
from aiteam.sync import context as sync_context
from aiteam.sync.changelog import set_node
from aiteam.sync.intake import Intake
from aiteam.sync.upload import read_batch
from aiteam.types import HarnessId, PricingClaudeBucket, SyncFace, UsageBucket

EPOCH = 1_800_000_000
CLAUDE = HarnessId.CLAUDE_CODE


@pytest.fixture
async def database(tmp_path: Path, migrated_db):
    url = migrated_db(tmp_path / 'ledger.sqlite')
    await init_db(url)
    try:
        yield url
    finally:
        await get_engine(url).dispose()


def bucket(*, epoch: int = EPOCH, inputs: int = 12, requests: int = 1) -> UsageBucket:
    return UsageBucket(
        bucket_epoch=epoch, model="model", input_tokens=inputs, output_tokens=4,
        cache_creation_tokens=25, cache_read_tokens=80, requests=requests,
    )


def pricing(amount: int | None, priced: int, *, epoch: int = EPOCH):
    return {(epoch, "model", ""): PricingClaudeBucket(amount_pico_usd=amount, priced_requests=priced)}


async def amounts(url: str):
    async with get_session(url) as session:
        return (await session.execute(select(
            Price.source_id, Price.bucket_epoch, Price.amount_pico_usd,
            Price.priced_requests, Price.assumed_tier_requests, Price.origin_node,
        ).order_by(Price.source_id, Price.bucket_epoch))).tuples().all()


async def usage(url: str):
    async with get_session(url) as session:
        return (await session.execute(select(Usage.__table__).order_by(
            Usage.source_id, Usage.bucket_epoch, Usage.model, Usage.service_tier,
        ))).tuples().all()


async def test_new_local_measurement_stores_price_with_usage_and_replays_without_repricing(database):
    # Given a billed request measured in a new usage cell.
    store = UsageBucketStore(database)
    await store.write_agent("source", harness=CLAUDE, buckets=[bucket()], pricing=pricing(100, 1))
    initial_usage = await usage(database)
    assert len(initial_usage) == 1
    assert await amounts(database) == [("source", EPOCH, 100, 1, 0, "")]

    # When the same facts are measured at another price, the original price stands.
    result = await store.write_agent("source", harness=CLAUDE, buckets=[bucket()], pricing=pricing(200, 1))
    assert result.unchanged == 1
    assert await usage(database) == initial_usage
    assert await amounts(database) == [("source", EPOCH, 100, 1, 0, "")]


async def test_backfill_fills_matches_and_leaves_existing_usage_and_prices_intact(database):
    store = UsageBucketStore(database)
    await store.write_agent("source", harness=CLAUDE, buckets=[
        bucket(), bucket(epoch=EPOCH + 900), bucket(epoch=EPOCH + 1800),
        bucket(epoch=EPOCH + 2700), bucket(epoch=EPOCH + 3600, requests=2),
    ], pricing={
        **pricing(None, 0, epoch=EPOCH + 900), **pricing(80, 1, epoch=EPOCH + 1800),
        **pricing(60, 1, epoch=EPOCH + 3600),
    })
    initial_usage = await usage(database)
    initial_amounts = await amounts(database)
    supplied = dict(
        source_id="source", project_id="new-project", buckets=[
            bucket(), bucket(epoch=EPOCH + 900), bucket(epoch=EPOCH + 1800, inputs=30),
            bucket(epoch=EPOCH + 3600, requests=2), bucket(epoch=EPOCH + 4500),
        ],
        pricing={
            **pricing(100, 1), **pricing(20, 1, epoch=EPOCH + 900), **pricing(300, 1, epoch=EPOCH + 1800),
            **pricing(120, 2, epoch=EPOCH + 3600), **pricing(None, 0, epoch=EPOCH + 4500),
        },
    )
    expected = ClaudeBucketBackfill(
        write=BucketWrite(inserted=1, unchanged=3, retained=2), prices_inserted=2, prices_filled=1,
        usage_mismatches=2, added_requests=1, newly_priced=2, mismatched_requests=1,
        matching_unpriced_requests=2,
    )
    async with get_session(database) as session:
        assert await backfill_claude_source_buckets(session, **supplied, apply=False) == expected
    assert await usage(database) == initial_usage
    assert await amounts(database) == initial_amounts

    async with get_session(database) as session:
        await begin_write(session)
        assert await backfill_claude_source_buckets(session, **supplied) == expected
    rows = await usage(database)
    assert rows[:-1] == initial_usage
    assert rows[-1].project_id == "new-project"
    assert await amounts(database) == [
        ("source", EPOCH, 100, 1, 0, ""), ("source", EPOCH + 900, 20, 1, 0, ""),
        ("source", EPOCH + 1800, 80, 1, 0, ""), ("source", EPOCH + 3600, 60, 1, 0, ""),
        ("source", EPOCH + 4500, None, 0, 0, ""),
    ]
    async with get_session(database) as session:
        await begin_write(session)
        repeated = await backfill_claude_source_buckets(session, **supplied)
    assert repeated.write == BucketWrite(unchanged=4, retained=2)
    assert (repeated.prices_inserted, repeated.prices_filled, repeated.newly_priced) == (0, 0, 0)
    assert await usage(database) == rows


async def test_new_usage_facts_replace_price_and_unpriced_rows_can_be_filled(database):
    store = UsageBucketStore(database)
    await store.write_agent("source", harness=CLAUDE, buckets=[bucket()])
    initial_usage = await usage(database)
    assert await amounts(database) == []

    await store.write_agent("source", harness=CLAUDE, buckets=[bucket()], pricing=pricing(None, 0))
    assert await amounts(database) == [("source", EPOCH, None, 0, 0, "")]
    await store.write_agent("source", harness=CLAUDE, buckets=[bucket()], pricing=pricing(0, 1))
    assert await amounts(database) == [("source", EPOCH, 0, 1, 0, "")]
    assert await usage(database) == initial_usage

    result = await store.write_agent("source", harness=CLAUDE, buckets=[bucket(requests=2)], pricing=pricing(760, 2))
    assert result == BucketWrite(updated=1)
    assert (await usage(database))[0].requests == 2
    assert await amounts(database) == [("source", EPOCH, 760, 2, 0, "")]

    result = await store.write_agent(
        "source", harness=CLAUDE, buckets=[bucket(inputs=20, requests=2)], pricing=pricing(None, 0),
    )
    assert result == BucketWrite(updated=1)
    assert (await usage(database))[0].input_tokens == 20
    assert await amounts(database) == [("source", EPOCH, None, 0, 0, "")]


async def seed_cell(session, source: str, origin: str, *, epoch: int = EPOCH, model: str = "model"):
    key = dict(source_id=source, bucket_epoch=epoch, model=model, service_tier="", origin_node=origin)
    await session.execute(insert(Usage).values(
        **key, input_tokens=12, output_tokens=4, cache_creation_tokens=25, cache_read_tokens=80,
        requests=1, harness=CLAUDE.value, measured_at=from_timestamp(epoch), project_id="old-project",
    ))
    await session.execute(insert(Price).values(**key, amount_pico_usd=50, priced_requests=1, assumed_tier_requests=0))


async def test_ledger_transactions_rollback_usage_and_import_displacement_on_price_error(database):
    store = UsageBucketStore(database)
    await store.write_agent("source", harness=CLAUDE, buckets=[bucket()], pricing=pricing(100, 1))
    async with get_session(database) as session:
        await seed_cell(session, "source", "import:other", epoch=EPOCH + 900, model="older-model")
        await session.execute(text("""
            CREATE TRIGGER reject_price BEFORE INSERT ON pricing_usage_buckets
            WHEN NEW.bucket_epoch % 1800 = 900
            BEGIN SELECT RAISE(ABORT, 'price write rejected'); END
        """))
    before = await usage(database), await amounts(database)
    with pytest.raises(IntegrityError, match="price write rejected"):
        await store.write_agent("source", harness=CLAUDE, buckets=[bucket(inputs=7), bucket(epoch=EPOCH + 900)],
                                pricing={**pricing(5, 1), **pricing(9, 1, epoch=EPOCH + 900)})
    assert (await usage(database), await amounts(database)) == before


@pytest.mark.parametrize("historical", [False, True], ids=["realtime", "backfill"])
async def test_new_local_usage_displaces_all_imported_cells_in_its_alias_quarter(database, historical):
    async with get_session(database) as session:
        await session.execute(insert(AgentModel).values(
            id="source", name="worker", role="worker", team_id="team",
            session_id="transcript", cc_tool_use_id="member", harness=CLAUDE.value,
        ))
        for alias in ("source", "claude-code:transcript:member"):
            await seed_cell(session, alias, "import:other", model="older-model")
        await seed_cell(session, "claude-code:transcript:member", "import:other", epoch=EPOCH + 900)
        await seed_cell(session, "claude-code:transcript", "import:other")
        await seed_cell(session, "source", "different-node", epoch=EPOCH + 1800)
    supplied = dict(buckets=[bucket(), bucket(epoch=EPOCH + 1800, inputs=33)],
                    pricing={**pricing(17, 1), **pricing(60, 1, epoch=EPOCH + 1800)})
    if historical:
        before = await usage(database), await amounts(database)
        async with get_session(database) as session:
            preview = await backfill_claude_source_buckets(
                session, source_id="source", project_id=None, apply=False, **supplied,
            )
        assert (await usage(database), await amounts(database)) == before
        async with get_session(database) as session:
            await begin_write(session)
            applied = await backfill_claude_source_buckets(session, source_id="source", project_id=None, **supplied)
        assert preview == applied
    else:
        await UsageBucketStore(database).write_agent("source", harness=CLAUDE, **supplied)

    assert await amounts(database) == [
        ("claude-code:transcript", EPOCH, 50, 1, 0, "import:other"),
        ("claude-code:transcript:member", EPOCH + 900, 50, 1, 0, "import:other"),
        ("source", EPOCH, 17, 1, 0, ""),
        ("source", EPOCH + 1800, 50, 1, 0, "different-node"),
    ]
    rows = await usage(database)
    assert [(row.source_id, row.bucket_epoch, row.origin_node) for row in rows] == [
        ("claude-code:transcript", EPOCH, "import:other"),
        ("claude-code:transcript:member", EPOCH + 900, "import:other"),
        ("source", EPOCH, ""),
        ("source", EPOCH + 1800, "different-node"),
    ]
    assert (rows[-1].input_tokens, rows[-1].project_id) == (12, "old-project")


@pytest.mark.parametrize("usage_exists", [False, True], ids=["both-tables-absent", "amount-table-absent"])
async def test_backfill_preview_tolerates_earlier_schema(database, usage_exists):
    await UsageBucketStore(database).write_agent("source", harness=CLAUDE, buckets=[bucket()])
    async with get_session(database) as session:
        await session.execute(text("DROP TABLE pricing_usage_buckets"))
        if not usage_exists:
            await session.execute(text("DROP TABLE usage_time_buckets"))
    async with get_session(database) as session:
        report = await backfill_claude_source_buckets(
            session, source_id="source", project_id="preview", buckets=[bucket()], pricing=pricing(10, 1),
            ledger_present=usage_exists, amounts_present=False, apply=False,
        )
    assert report.write == (BucketWrite(unchanged=1) if usage_exists else BucketWrite(inserted=1))
    assert (report.prices_inserted, report.newly_priced) == (1, 1)
    if usage_exists:
        assert (await usage(database))[0].project_id is None


async def test_claude_amounts_follow_the_session_sync_to_the_center(database, tmp_path):
    center = f"sqlite+aiosqlite:///{tmp_path / 'center.sqlite'}"
    baseline_owner = sync_context.baseline_owner()
    await init_db(center)
    try:
        for url, name in ((database, "edge"), (center, "center")):
            async with get_engine(url).begin() as conn:
                await conn.run_sync(set_node, name, frozenset((SyncFace.SESSION,)))
        store = UsageBucketStore(database)
        await store.write_agent("source", harness=CLAUDE, buckets=[bucket()])
        sync_context.set_process_node("edge", "edge", own_origins=("", "edge"))
        async with get_session(database) as session:
            await begin_write(session)
            await backfill_claude_source_buckets(
                session, source_id="source", project_id=None, buckets=[bucket()], pricing=pricing(97, 1),
            )
        async with get_engine(database).connect() as conn:
            batch = await conn.run_sync(read_batch, "edge", 0)
        sync_context.set_process_node("center", "center", own_origins=("center",))
        assert (await Intake(center, "center").apply(batch, pace=False)).applied == 2
        assert await amounts(center) == [("source", EPOCH, 97, 1, 0, "")]
        assert await usage(center) == await usage(database)
    finally:
        sync_context.set_process_node("", "standalone")
        sync_context.set_baseline_owner(baseline_owner)
        await get_engine(center).dispose()


async def test_claude_amounts_do_not_enter_codex_usage_projection(database):
    await UsageBucketStore(database).write_agent("codex-source", harness=HarnessId.CODEX,
                                                 buckets=[bucket()], pricing=pricing(70, 1))
    assert (await usage(database))[0].harness == HarnessId.CODEX.value
    assert await amounts(database) == []


async def test_an_unpriced_baseline_cell_can_gain_its_price_after_joining_sync(database):
    store = UsageBucketStore(database)
    await store.write_agent("baseline", harness=CLAUDE, buckets=[bucket()], pricing=pricing(None, 0))
    async with get_session(database) as session:
        await session.execute(text("UPDATE pricing_usage_buckets SET origin_node = 'desk'"))
    facts = await usage(database)
    sync_context.set_process_node("desk", "edge", own_origins=("", "desk"))
    try:
        for apply in (False, True):
            async with get_session(database) as session:
                if apply:
                    await begin_write(session)
                result = await backfill_claude_source_buckets(
                    session, source_id="baseline", project_id=None,
                    buckets=[bucket()], pricing=pricing(456, 1), apply=apply,
                )
                assert result.newly_priced == 1
        assert await usage(database) == facts
        assert await amounts(database) == [("baseline", EPOCH, 456, 1, 0, "desk")]
    finally:
        sync_context.set_process_node("", "standalone")
