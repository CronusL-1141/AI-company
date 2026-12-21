"""Imported usage remains local and yields to measurements received by the center."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from sqlalchemy import delete, event, insert, select, update

from aiteam.clock import from_timestamp
from aiteam.storage.connection import get_engine, get_session, init_db
from aiteam.storage.models import AgentModel, PricingUsageBucketModel, UsageImportModel, UsageTimeBucketModel
from aiteam.storage.partition import import_origin
from aiteam.storage.usage_imports import install, remove_import
from aiteam.sync import context as sync_context
from aiteam.sync.changelog import set_node, suppressed
from aiteam.sync.intake import Intake
from aiteam.sync.rows import Rows, stored_form
from aiteam.sync.tables import SESSION_TABLES
from aiteam.sync.upload import read_batch, resend_pages
from aiteam.types import (
    PricingUsageTransferFile,
    PricingUsageTransferRow,
    SyncChange,
    SyncFace,
    SyncIntakeOutcome,
    SyncSessionBatch,
)

EPOCH = 1_800_000_000
EDGE, CENTER, IMPORT = "edge", "center", "import:away"
USAGE, PRICING = UsageTimeBucketModel.__table__, PricingUsageBucketModel.__table__


@pytest.fixture
async def databases(tmp_path: Path, migrated_db):
    with TemporaryDirectory(dir=tmp_path) as directory:
        urls = tuple(migrated_db(Path(directory) / (name + '.db')) for name in (EDGE, CENTER))
        for url, name in zip(urls, (EDGE, CENTER), strict=True):
            await init_db(url)
            async with get_engine(url).begin() as conn:
                await conn.run_sync(set_node, name, frozenset((SyncFace.SESSION,)))
        baseline_owner = sync_context.baseline_owner()
        try:
            yield urls
        finally:
            sync_context.set_baseline_owner(baseline_owner)
            for url in urls:
                await get_engine(url).dispose()


def values(table, origin: str, *, source="thread", epoch=EPOCH, tier="", harness="codex") -> dict:
    key = dict(source_id=source, bucket_epoch=epoch, model="model", service_tier=tier, origin_node=origin)
    if table is USAGE:
        return dict(**key, input_tokens=12, requests=1, harness=harness, measured_at=from_timestamp(epoch))
    return dict(**key, amount_pico_usd=8, priced_requests=1, assumed_tier_requests=0)


async def apply_row(url, table, row: dict, *, after: int = 0):
    stored = stored_form(table, row)
    async with get_engine(url).connect() as conn:
        pk = await conn.run_sync(lambda c: Rows(c, SESSION_TABLES).key_of(table.name, stored))
    return await Intake(url, CENTER).apply(SyncSessionBatch(
        origin_node=EDGE, after=after, upto=after + 1, snapshot=after + 1,
        changes=[SyncChange(seq=after + 1, table_name=table.name, pk=pk, row=stored)],
    ), pace=False)


async def ledger(url, table):
    async with get_session(url) as session:
        return (await session.execute(select(
            table.c.source_id, table.c.bucket_epoch, table.c.service_tier, table.c.origin_node,
        ).order_by(table.c.source_id, table.c.bucket_epoch, table.c.service_tier))).all()


async def register_import(session, *, complete: bool = True):
    time = from_timestamp(EPOCH)
    await session.execute(insert(UsageImportModel).values(
        computer_id="away", name="Away", exported_at=time, imported_at=time, file_sha256="file",
        complete=complete,
    ))


async def stage_member_on_both_nodes(databases, *, session_id="session", member_id="member"):
    edge, center = databases
    agent = dict(name="member", team_id="team", role="worker", session_id=session_id,
                 cc_tool_use_id=member_id, harness="claude-code")
    for url, origin, agent_id in ((edge, EDGE, "b-agent"), (center, CENTER, "a-agent")):
        async with get_session(url) as session:
            await session.execute(insert(AgentModel).values(**agent, id=agent_id, origin_node=origin))


async def send_next(edge: str, intake: Intake, after: int):
    async with get_engine(edge).connect() as conn:
        batch = await conn.run_sync(read_batch, EDGE, after)
    return batch, await intake.apply(batch, pace=False)


async def resend_page(center: str, changes: list[SyncChange]):
    # The resend command sends images at the center's cursor.
    return await Intake(center, CENTER).apply(SyncSessionBatch(
        origin_node=EDGE, after=0, upto=0, snapshot=2, changes=changes,
    ), pace=False)


async def test_an_intake_batch_without_imports_skips_displacement_sql(databases):
    edge, center = databases
    async with get_session(edge) as session:
        for table in (USAGE, PRICING):
            await session.execute(insert(table), [
                values(table, EDGE, source="codex"),
                values(table, EDGE, source="claude", harness="claude-code"),
            ])

    engine = get_engine(center).sync_engine
    statements = []

    def record_sql(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.upper())

    event.listen(engine, "before_cursor_execute", record_sql)
    try:
        _, ack = await send_next(edge, Intake(center, CENTER), 0)
    finally:
        event.remove(engine, "before_cursor_execute", record_sql)
    assert (ack.applied, ack.skipped_foreign, ack.refused) == (4, 0, 0)
    expected = [("claude", EPOCH, "", EDGE), ("codex", EPOCH, "", EDGE)]
    assert await ledger(center, USAGE) == await ledger(center, PRICING) == expected
    delete_prefixes = tuple(f"DELETE FROM {table.name.upper()} " for table in (USAGE, PRICING))
    assert not any(sql.startswith(delete_prefixes) for sql in statements)
    assert not any("FROM AGENTS" in sql or "FROM USAGE_SOURCE_ALIASES" in sql for sql in statements)
    assert sum("USAGE_IMPORTS" in sql for sql in statements) == 1


@pytest.mark.parametrize("first", [USAGE, PRICING], ids=["usage-first", "amount-first"])
async def test_a_baseline_measurement_displaces_both_imports_regardless_of_arrival_order(databases, first):
    _, center = databases
    async with get_session(center) as session:
        await register_import(session, complete=False)
        for table in (USAGE, PRICING):
            await session.execute(insert(table), [
                values(table, IMPORT), values(table, IMPORT, tier="fast"),
                values(table, IMPORT, epoch=EPOCH + 900), values(table, CENTER, source="different"),
            ])
    second = PRICING if first is USAGE else USAGE
    result = await apply_row(center, first, values(first, ""))
    assert (result.applied, result.skipped_foreign, result.refused) == (1, 0, 0)
    preserved = [("different", EPOCH, "", CENTER), ("thread", EPOCH + 900, "", IMPORT)]
    assert await ledger(center, first) == [preserved[0], ("thread", EPOCH, "", ""), preserved[1]]
    assert await ledger(center, second) == preserved
    result = await apply_row(center, second, values(second, ""), after=1)
    assert (result.applied, result.skipped_foreign, result.refused) == (1, 0, 0)
    assert await ledger(center, second) == await ledger(center, first)
    async with get_engine(center).connect() as conn:
        captured = await conn.run_sync(read_batch, CENTER, 0)
    assert captured.upto == 2
    assert [change.row["origin_node"] for change in captured.changes] == [CENTER, CENTER]


async def test_local_imports_leave_no_capture_or_resend_and_a_measurement_still_uploads(databases):
    edge, _ = databases
    async with get_session(edge) as session:
        for table in (USAGE, PRICING):
            await session.execute(insert(table), [
                values(table, IMPORT, tier="fast"), values(table, IMPORT, source="kept-local"),
                values(table, EDGE),
            ])
            await session.execute(update(table).where(table.c.origin_node == IMPORT).values(model="changed"))
            await session.execute(delete(table).where(table.c.source_id == "thread", table.c.origin_node == IMPORT))
    async with get_engine(edge).connect() as conn:
        batch = await conn.run_sync(read_batch, EDGE, 0)
        resent = await conn.run_sync(lambda c: list(resend_pages(c, EDGE)))
    assert batch.upto == 2
    assert [(change.table_name, change.row["origin_node"]) for change in batch.changes] == [
        (USAGE.name, EDGE), (PRICING.name, EDGE),
    ]
    assert [(table, [change.row["origin_node"] for change in changes]) for table, changes in resent] == [
        (PRICING.name, [EDGE]), (USAGE.name, [EDGE]),
    ]


async def test_upload_omits_a_logged_key_that_now_points_to_an_import(databases):
    edge, _ = databases
    async with get_session(edge) as session:
        await session.execute(insert(USAGE).values(**values(USAGE, EDGE)))
        conn = await session.connection()

        def replace_with_import(connection):
            with suppressed(connection):
                connection.execute(update(USAGE).values(origin_node=IMPORT))

        await conn.run_sync(replace_with_import)
    async with get_engine(edge).connect() as conn:
        batch = await conn.run_sync(read_batch, EDGE, 0)
    assert batch.upto == 1
    assert batch.changes == []


async def test_intake_knows_the_claude_member_even_if_its_agent_row_is_later_in_the_batch(databases):
    edge, center = databases
    agent = dict(name="member", team_id="team", role="worker", cc_tool_use_id="member", harness="claude-code")
    async with get_session(center) as session:
        await register_import(session)
        await session.execute(insert(AgentModel).values(
            **agent, id="center-member", session_id="center-session", origin_node=CENTER,
        ))
        for table in (USAGE, PRICING):
            await session.execute(insert(table), [
                values(table, IMPORT, source="claude-code:edge-session:member", harness="claude-code"),
                values(table, IMPORT, source="claude-code:center-session:member", harness="claude-code"),
            ])
    async with get_session(edge) as session:
        await session.execute(insert(USAGE).values(**values(USAGE, EDGE, source="edge-member", harness="claude-code")))
        await session.execute(insert(AgentModel).values(
            **agent, id="edge-member", session_id="edge-session", origin_node=EDGE,
        ))
    async with get_engine(edge).connect() as conn:
        batch = await conn.run_sync(read_batch, EDGE, 0)
    result = await Intake(center, CENTER).apply(batch, pace=False)
    assert (result.applied, result.skipped_foreign, result.refused) == (1, 1, 0)
    other = ("claude-code:center-session:member", EPOCH, "", IMPORT)
    assert await ledger(center, USAGE) == [other, ("edge-member", EPOCH, "", EDGE)]
    assert await ledger(center, PRICING) == [other]


@pytest.mark.parametrize("usage_first", [False, True], ids=["agent-first", "usage-first"])
async def test_resend_displaces_claude_import_after_a_differently_named_agent_was_skipped(databases, usage_first):
    edge, center = databases
    await stage_member_on_both_nodes(databases)
    async with get_session(center) as session:
        await register_import(session)
        await session.execute(insert(USAGE).values(**values(USAGE, IMPORT, source="a-agent", harness="claude-code")))
        await session.execute(insert(PRICING).values(**values(PRICING, IMPORT, source="a-agent")))
    async with get_session(edge) as session:
        await session.execute(insert(USAGE).values(**values(USAGE, EDGE, source="b-agent", harness="claude-code")))
    async with get_engine(edge).connect() as conn:
        pages = await conn.run_sync(lambda c: dict(resend_pages(c, EDGE)))

    assert list(pages) == ["agents", USAGE.name]
    if usage_first:
        result = await resend_page(center, pages[USAGE.name])
        assert (result.applied, result.skipped_foreign, result.refused) == (1, 0, 0)
        assert await ledger(center, USAGE) == [("a-agent", EPOCH, "", IMPORT), ("b-agent", EPOCH, "", EDGE)]
    skipped = await resend_page(center, pages["agents"])
    assert (skipped.applied, skipped.skipped_foreign, skipped.refused) == (0, 1, 0)
    if not usage_first:
        assert await ledger(center, USAGE) == [("a-agent", EPOCH, "", IMPORT)]
        result = await resend_page(center, pages[USAGE.name])
        assert (result.applied, result.skipped_foreign, result.refused) == (1, 0, 0)
    assert await ledger(center, USAGE) == [("b-agent", EPOCH, "", EDGE)]
    assert await ledger(center, PRICING) == []
    assert (await remove_import(center, "away")).requests == 0
    assert await ledger(center, USAGE) == [("b-agent", EPOCH, "", EDGE)]


async def test_an_alias_learned_before_the_first_import_prevents_double_counting(databases):
    edge, center = databases
    await stage_member_on_both_nodes(databases)
    intake = Intake(center, CENTER)
    _, identified = await send_next(edge, intake, 0)
    assert (identified.applied, identified.skipped_foreign) == (0, 1)
    async with get_session(edge) as session:
        await session.execute(insert(USAGE).values(**values(USAGE, EDGE, source="b-agent", harness="claude-code")))
    _, measured = await send_next(edge, intake, identified.cursor)
    assert measured.applied == 1

    next_epoch = EPOCH + 900
    computer_id = "a" * 64
    origin = import_origin(computer_id)
    archive = PricingUsageTransferFile(
        computer={"id": computer_id, "name": "Away"}, exported_at=from_timestamp(next_epoch),
        first_catalog=None, projects=[], digest="b" * 64,
        rows=[PricingUsageTransferRow(
            harness="claude-code", session="session", agent="member", bucket=epoch,
            model="model", tier="", input_tokens=12, output_tokens=0, cache_creation_tokens=0, cache_read_tokens=0,
            requests=1, amount_pico_usd=8, priced_requests=1, assumed_tier_requests=0, project=None,
            measured_at=from_timestamp(epoch).isoformat(),
        ) for epoch in (EPOCH, next_epoch)],
    )
    result = await install(center, archive, name=None)
    assert (result.added_requests, result.existing_requests) == (1, 1)
    assert await ledger(center, USAGE) == [("a-agent", next_epoch, "", origin), ("b-agent", EPOCH, "", EDGE)]
    assert await ledger(center, PRICING) == [("a-agent", next_epoch, "", origin)]

    async with get_session(edge) as session:
        await session.execute(insert(PRICING).values(**values(PRICING, EDGE, source="b-agent", epoch=next_epoch)))
    _, priced = await send_next(edge, intake, measured.cursor)
    assert priced.applied == 1
    assert await ledger(center, USAGE) == [("b-agent", EPOCH, "", EDGE)]
    assert await ledger(center, PRICING) == [("b-agent", next_epoch, "", EDGE)]


async def test_a_confirmed_new_member_identity_retires_the_old_alias_after_agent_deletion(databases):
    edge, center = databases
    await stage_member_on_both_nodes(databases, session_id="old-session", member_id="old-member")
    intake = Intake(center, CENTER)

    first, skipped = await send_next(edge, intake, 0)
    assert (skipped.applied, skipped.skipped_foreign) == (0, 1)
    assert (await intake.apply(first, pace=False)).skipped_foreign == 1
    async with get_session(edge) as session:
        await session.execute(update(AgentModel).where(AgentModel.id == "b-agent").values(
            session_id="new-session", cc_tool_use_id="new-member",
        ))
    _, updated = await send_next(edge, intake, skipped.cursor)
    assert (updated.applied, updated.skipped_foreign) == (1, 0)
    async with get_session(edge) as session:
        await session.execute(delete(AgentModel).where(AgentModel.id == "b-agent"))
    _, deleted = await send_next(edge, intake, updated.cursor)
    assert (deleted.applied, deleted.skipped_foreign) == (1, 0)
    assert (await intake.apply(first, pace=False)).outcome is SyncIntakeOutcome.STALE
    async with get_session(center) as session:
        await register_import(session)
        await session.execute(insert(USAGE).values(**values(USAGE, IMPORT, source="a-agent", harness="claude-code")))
    async with get_session(edge) as session:
        await session.execute(insert(USAGE).values(**values(USAGE, EDGE, source="b-agent", harness="claude-code")))
    _, measured = await send_next(edge, intake, deleted.cursor)
    assert (measured.applied, measured.skipped_foreign) == (1, 0)
    assert await ledger(center, USAGE) == [("a-agent", EPOCH, "", IMPORT), ("b-agent", EPOCH, "", EDGE)]


async def test_reassigned_agent_does_not_use_its_old_measurements_to_displace_another_session(databases):
    edge, center = databases
    agent = dict(id="edge-agent", name="agent", team_id="team", role="worker", session_id="old-session",
                 cc_tool_use_id="old-member", harness="claude-code", origin_node=EDGE)
    async with get_session(edge) as session:
        await session.execute(insert(AgentModel).values(**agent))
        await session.execute(insert(USAGE).values(**values(USAGE, EDGE, source="edge-agent", harness="claude-code")))
    intake = Intake(center, CENTER)
    _, initial = await send_next(edge, intake, 0)
    assert (initial.applied, initial.skipped_foreign) == (2, 0)
    async with get_session(center) as session:
        await register_import(session)
        await session.execute(insert(USAGE).values(
            **values(USAGE, IMPORT, source="claude-code:new-session:new-member", harness="claude-code"),
        ))
    async with get_session(edge) as session:
        await session.execute(update(AgentModel).where(AgentModel.id == "edge-agent").values(
            session_id="new-session", cc_tool_use_id="new-member",
        ))
    _, updated = await send_next(edge, intake, initial.cursor)
    assert (updated.applied, updated.skipped_foreign) == (1, 0)
    assert await ledger(center, USAGE) == [
        ("claude-code:new-session:new-member", EPOCH, "", IMPORT), ("edge-agent", EPOCH, "", EDGE),
    ]


async def test_a_late_agent_clears_imports_only_where_its_edge_has_a_measured_amount(databases):
    edge, center = databases
    portable = "claude-code:session:member"
    other_quarter = EPOCH + 900
    async with get_session(center) as session:
        await register_import(session)
        await session.execute(insert(USAGE), [
            values(USAGE, IMPORT, source=portable, harness="claude-code"),
            values(USAGE, IMPORT, source=portable, epoch=other_quarter, harness="claude-code"),
            values(USAGE, CENTER, source="edge-agent", epoch=other_quarter, harness="claude-code"),
        ])
    async with get_session(edge) as session:
        await session.execute(insert(AgentModel).values(
            id="edge-agent", name="agent", team_id="team", role="worker", session_id="session",
            cc_tool_use_id="member", harness="claude-code", origin_node=EDGE,
        ))
        await session.execute(insert(PRICING).values(**values(PRICING, EDGE, source="edge-agent")))
    async with get_engine(edge).connect() as conn:
        pages = await conn.run_sync(lambda c: dict(resend_pages(c, EDGE)))
    assert list(pages) == ["agents", PRICING.name]
    assert (await resend_page(center, pages[PRICING.name])).applied == 1
    assert (await resend_page(center, pages["agents"])).applied == 1
    assert await ledger(center, PRICING) == [("edge-agent", EPOCH, "", EDGE)]
    assert await ledger(center, USAGE) == [
        (portable, other_quarter, "", IMPORT), ("edge-agent", other_quarter, "", CENTER),
    ]
