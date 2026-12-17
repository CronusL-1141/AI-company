"""The two usage transfer tables in design §4.7, through the production CLI."""

from __future__ import annotations

import gzip
import json
import shutil
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
import pytest_asyncio

from aiteam.sync import cli as sync_cli
from aiteam.sync import context as sync_context
from aiteam.sync import node as sync_node
from aiteam.types import NodeRole

from .usage_transfer_helpers import MODEL_A, MODEL_B, QUARTER, UNPRICED, CodexReply, Machine

SOURCE_HARDWARE = "22222222-2222-2222-2222-222222222222"
THIRD_HARDWARE = "33333333-3333-3333-3333-333333333333"
EDGE_HARDWARE = "44444444-4444-4444-4444-444444444444"
EDGE, CENTER = "transfer-edge", "transfer-center"
EARLIER_EXPORT = QUARTER + timedelta(days=365)
MILLI_USD = 10**9  # In the ledger's integer pico dollars.
FIRST_EPOCH = int(QUARTER.timestamp())
SECOND_EPOCH = int((QUARTER + timedelta(minutes=15)).timestamp())

LOCAL = (CodexReply("copied", 1_000), CodexReply("local", 400))
COPIED = CodexReply("copied", 1_000, MODEL_B, None)
RETAINED = CodexReply("revised", 800, minute=16)
NO_PRICE = CodexReply("unpriced", 700, UNPRICED)
EARLIER = (COPIED, CodexReply("revised", 2_000), RETAINED, NO_PRICE)
LATER = (COPIED, CodexReply("revised", 3_000, MODEL_B, "fast"), CodexReply("copied", 5_000, minute=16))
THIRD = (*LATER, RETAINED, NO_PRICE)

EARLIER_TOTAL = (5, 4_900, 42 * MILLI_USD, 4)
LATER_TOTAL = (6, 10_900, 108 * MILLI_USD, 5)


@dataclass(frozen=True)
class Transfers:
    original: Path
    earlier: Path
    later: Path
    third: Path


@pytest_asyncio.fixture(scope="module")
async def transfers() -> AsyncIterator[Transfers]:
    """Prepare immutable shared inputs once. Every test gets a separate destination."""
    with TemporaryDirectory(prefix="usage-transfer-inputs-") as folder:
        root = Path(folder)
        computers = []
        try:
            for name, replies in (("local", LOCAL), ("earlier", EARLIER), ("later", LATER), ("third", THIRD)):
                machine = await Machine.create(root / name)
                computers.append(machine)
                await machine.record_codex(*replies)
            local, earlier, later, third = computers
            assert totals(local) == (2, 1_400, 14 * MILLI_USD, 2)
            assert totals(earlier) == (4, 4_500, 34 * MILLI_USD, 3)
            yield Transfers(
                local.db,
                earlier.export(root / "earlier.jsonl.gz", hardware=SOURCE_HARDWARE, exported_at=EARLIER_EXPORT),
                later.export(root / "later.jsonl.gz", hardware=SOURCE_HARDWARE,
                             exported_at=EARLIER_EXPORT + timedelta(days=1)),
                third.export(root / "third.jsonl.gz", hardware=THIRD_HARDWARE,
                             exported_at=EARLIER_EXPORT + timedelta(days=2)),
            )
        finally:
            for machine in computers:
                await machine.engine.dispose()


@pytest.fixture
def machines():
    with TemporaryDirectory(prefix="usage-transfer-case-") as folder:
        yield Path(folder)


async def destination(root: Path, transfers: Transfers) -> Machine:
    # This machine's current catalog assigns a different price to model A.
    return await Machine.create(root / "local", from_database=transfers.original, rate=90)


def totals(machine: Machine) -> tuple:
    (usage,) = machine.sql("SELECT sum(requests), sum(input_tokens) FROM usage_time_buckets")
    (prices,) = machine.sql("SELECT sum(amount_pico_usd), sum(priced_requests) FROM pricing_usage_buckets")
    return (*usage, *prices)


def prices_by_thread(machine: Machine) -> list[tuple]:
    return machine.sql("""
        SELECT usage.source_id, usage.requests, prices.amount_pico_usd, coalesce(prices.priced_requests, 0)
        FROM usage_time_buckets AS usage
        LEFT JOIN pricing_usage_buckets AS prices USING (source_id, bucket_epoch, model, service_tier, origin_node)
        ORDER BY usage.source_id, usage.bucket_epoch
    """)


def amounts(machine: Machine, thread: str) -> list[tuple]:
    return machine.sql(
        "SELECT amount_pico_usd FROM pricing_usage_buckets WHERE source_id = ? AND bucket_epoch = ?",
        thread, FIRST_EPOCH,
    )


async def sync_source(root: Path) -> Machine:
    source = await Machine.create(root / "edge")
    await source.enable_sync(EDGE, NodeRole.EDGE, EDGE_HARDWARE)
    sync_context.set_process_node(EDGE, "edge", own_origins=("", EDGE))
    try:
        await source.record_codex(CodexReply("synced", 1_000))
    finally:
        sync_context.set_process_node("", "standalone")
        await source.engine.dispose()
    return source


# Design rule table


async def test_measured_and_synchronized_cells_win_even_with_different_models_and_tiers(machines, transfers):
    local = await destination(machines, transfers)
    edge = await sync_source(machines)
    try:
        await edge.send_usage_to(local, origin=EDGE, destination=CENTER)
    finally:
        await edge.engine.dispose()
        await local.engine.dispose()
    assert totals(local) == (3, 2_400, 24 * MILLI_USD, 3)
    by_origin = """
        SELECT source_id, model, service_tier, origin_node FROM usage_time_buckets
        WHERE source_id IN ('copied', 'synced') ORDER BY source_id
    """
    before = [("copied", MODEL_A, "default", ""), ("synced", MODEL_A, "default", EDGE)]
    assert local.sql(by_origin) == before

    other = await Machine.create(machines / "other")
    try:
        await other.record_codex(COPIED, CodexReply("synced", 1_000, MODEL_B, None), CodexReply("unique", 600))
        path = other.export(machines / "other.jsonl.gz", hardware=THIRD_HARDWARE)
    finally:
        await other.engine.dispose()
    local.import_file(path, "other")

    assert totals(local) == (4, 3_000, 30 * MILLI_USD, 4)
    assert local.sql(by_origin) == before


async def test_newer_data_replaces_its_computers_cell_and_keeps_cells_omitted_from_new_file(machines, transfers):
    local = await destination(machines, transfers)
    local.import_file(transfers.earlier, "source")
    later_cell = "SELECT * FROM usage_time_buckets WHERE source_id = 'revised' AND bucket_epoch = ?"
    retained = local.sql(later_cell, SECOND_EPOCH)
    assert len(retained) == 1

    local.import_file(transfers.later, "source")

    assert local.sql(later_cell, SECOND_EPOCH) == retained
    assert local.sql(
        "SELECT model, service_tier, input_tokens FROM usage_time_buckets WHERE source_id = ? AND bucket_epoch = ?",
        "revised", FIRST_EPOCH,
    ) == [(MODEL_B, "fast", 3_000)]
    assert amounts(local, "revised") == [(36 * MILLI_USD,)]
    assert len(local.sql("SELECT computer_id FROM usage_imports")) == 1


async def test_a_later_import_from_a_different_computer_leaves_the_first_computers_cell(machines, transfers):
    local = await destination(machines, transfers)
    local.import_file(transfers.earlier, "first")
    revised_cells = "SELECT * FROM usage_time_buckets WHERE source_id = 'revised' ORDER BY bucket_epoch"
    first = local.sql(revised_cells)
    assert [row[1] for row in first] == [FIRST_EPOCH, SECOND_EPOCH]

    local.import_file(transfers.third, "third")

    assert local.sql(revised_cells) == first
    assert amounts(local, "revised") == [(20 * MILLI_USD,)]
    assert local.sql("SELECT input_tokens FROM usage_time_buckets WHERE source_id = 'copied' AND bucket_epoch = ?",
                     SECOND_EPOCH) == [(5_000,)]


async def test_an_older_file_is_rejected_without_touching_rows_or_registry(machines, transfers):
    local = await destination(machines, transfers)
    local.import_file(transfers.later, "source")
    before = local.snapshot()
    registry = local.sql("SELECT * FROM usage_imports")

    output = local.import_file(transfers.earlier, "source", code=1)

    assert "比已经导入的那份旧" in output and "没有改动" in output
    assert local.snapshot() == before
    assert local.sql("SELECT * FROM usage_imports") == registry


@pytest.mark.parametrize(("damage", "diagnostic"), [
    ("truncated", "文件不完整"), ("changed", "文件不完整"), ("newer", "来自更新的版本，先升级本机"),
])
async def test_cli_checks_the_whole_archive_before_any_write(machines, transfers, damage, diagnostic):
    local = await destination(machines, transfers)
    before = local.snapshot()
    path = machines / "invalid.jsonl.gz"
    data = transfers.earlier.read_bytes()
    if damage == "truncated":
        path.write_bytes(data[:-4])  # All rows are intact. Only the gzip trailer is missing.
    else:
        header, *rows = map(json.loads, gzip.decompress(data).splitlines())
        if damage == "newer":
            header["version"] += 1
        else:
            rows[-1][header["columns"].index("input_tokens")] += 1
        with gzip.open(path, "wt", encoding="utf-8") as output:
            for line in [header, *rows]:
                print(json.dumps(line), file=output)

    assert diagnostic in local.import_file(path, "source", code=1)
    assert local.snapshot() == before
    assert not local.sql("SELECT * FROM usage_imports")


async def test_export_cannot_replace_a_different_sqlite_database(machines, transfers):
    local = await destination(machines, transfers)
    other = await Machine.create(machines / "other", from_database=transfers.original)
    before = other.db.read_bytes()
    assert "不能覆盖" in local.cli("export", "--output", str(other.db), code=1)
    assert other.db.read_bytes() == before


async def test_copied_codex_log_measured_locally_replaces_the_imported_usage_and_amount(machines, transfers):
    local = await destination(machines, transfers)
    local.import_file(transfers.earlier, "source")
    assert amounts(local, "revised") == [(20 * MILLI_USD,)]

    # This copy's measurement reports a different model/tier and the locally settled price.
    try:
        await local.record_codex(CodexReply("revised", 2_000, MODEL_B, "fast"))
    finally:
        await local.engine.dispose()

    assert totals(local) == (5, 4_900, 46 * MILLI_USD, 4)
    assert local.sql("""
        SELECT model, service_tier, amount_pico_usd, origin_node
        FROM pricing_usage_buckets WHERE source_id = 'revised' AND bucket_epoch = ?
    """, FIRST_EPOCH) == [(MODEL_B, "fast", 24 * MILLI_USD, "")]
    local.remove("source")
    assert totals(local) == (3, 3_400, 38 * MILLI_USD, 3)


async def test_edge_exports_the_price_settled_after_joining_for_a_baseline_request(machines):
    source = await Machine.create(machines / "source")
    target = await Machine.create(machines / "target", rate=90)
    try:
        await source.record_codex(CodexReply("baseline", 1_000))
        await source.enable_sync(EDGE, NodeRole.EDGE, EDGE_HARDWARE)
        # This is the persisted shape of a pre-sync bucket priced after its machine joined.
        async with source.engine.begin() as conn:
            await conn.exec_driver_sql("UPDATE pricing_usage_buckets SET origin_node = ?", (EDGE,))
        assert source.sql("SELECT origin_node FROM usage_time_buckets") == [("",)]
        path = source.export(machines / "edge-baseline.jsonl.gz", hardware=EDGE_HARDWARE)
        target.import_file(path, "edge")
        assert totals(target) == (1, 1_000, 10 * MILLI_USD, 1)
    finally:
        await source.engine.dispose()
        await target.engine.dispose()


def leave_sync(machine: Machine, hardware: str, monkeypatch) -> None:
    with monkeypatch.context() as patch:
        patch.setattr(sync_node, "hardware_uuid", lambda: hardware)
        assert sync_cli.main(["leave", "--db", str(machine.db), "--apply"]) == 0


async def test_leaving_an_edge_counts_its_old_node_requests_but_keeps_standalone_use(machines, transfers, monkeypatch):
    source = await sync_source(machines)
    target = await Machine.create(machines / "target")
    path = machines / "detached-edge.jsonl.gz"
    try:
        source.import_file(transfers.earlier, "other", hardware=EDGE_HARDWARE)
        before = json.loads(source.cli("export", "--json", "--output", str(path), hardware=EDGE_HARDWARE))
        assert (before["requests"], before["omitted_requests"]) == (1, 0)

        leave_sync(source, EDGE_HARDWARE, monkeypatch)
        await source.record_codex(CodexReply("after-leave", 2_000))
        after = json.loads(source.cli("export", "--json", "--output", str(path), hardware=EDGE_HARDWARE))
        assert (after["requests"], after["omitted_requests"]) == (1, 1)
        header = json.loads(gzip.decompress(path.read_bytes()).splitlines()[0])
        assert header["omitted_requests"] == 1
        target.import_file(path, "edge")
        assert totals(target) == (1, 2_000, 20 * MILLI_USD, 1)
        assert target.sql("SELECT source_id FROM usage_time_buckets") == [("after-leave",)]
    finally:
        await source.engine.dispose()
        await target.engine.dispose()


async def test_leaving_a_center_does_not_export_its_edges_baseline_as_local_usage(machines, monkeypatch):
    baseline = await Machine.create(machines / "baseline")
    edge = await sync_source(machines)
    try:
        await baseline.record_codex(CodexReply("copied-edge-baseline", 2_000))
        center = await Machine.create(machines / "center", from_database=baseline.db)
        try:
            await center.enable_sync(CENTER, NodeRole.CENTER, SOURCE_HARDWARE)
            await edge.send_usage_to(center, origin=EDGE, destination=CENTER)
            sync_context.set_process_node(CENTER, "center", own_origins=(CENTER,))
            try:
                await center.record_codex(CodexReply("local-center", 3_000))
            finally:
                sync_context.set_process_node("", "standalone")
            assert center.sql("SELECT source_id, origin_node FROM usage_time_buckets ORDER BY source_id") == [
                ("copied-edge-baseline", ""), ("local-center", CENTER), ("synced", EDGE),
            ]

            leave_sync(center, SOURCE_HARDWARE, monkeypatch)
            path = machines / "detached-center.jsonl.gz"
            result = json.loads(center.cli("export", "--json", "--output", str(path), hardware=SOURCE_HARDWARE))
            assert (result["requests"], result["omitted_requests"]) == (0, 2)
            assert len(gzip.decompress(path.read_bytes()).splitlines()) == 1
        finally:
            await center.engine.dispose()
    finally:
        await baseline.engine.dispose()
        await edge.engine.dispose()


async def test_sync_intake_supersedes_the_identical_rows_previously_imported_from_that_edge(machines):
    edge = await sync_source(machines)
    center = await Machine.create(machines / "center")
    try:
        path = edge.export(machines / "edge.jsonl.gz", hardware=EDGE_HARDWARE)
        center.import_file(path, "edge")
        assert totals(center) == (1, 1_000, 10 * MILLI_USD, 1)
        assert center.sql("SELECT origin_node FROM usage_time_buckets")[0][0].startswith("import:")

        await edge.send_usage_to(center, origin=EDGE, destination=CENTER)

        assert totals(center) == (1, 1_000, 10 * MILLI_USD, 1)
        center.remove("edge")
        assert center.snapshot() == edge.snapshot()
    finally:
        await edge.engine.dispose()
        await center.engine.dispose()


# Design verification table


async def test_early_file_adds_only_remote_use_and_retains_its_prices_and_missing_prices(machines, transfers):
    local = await destination(machines, transfers)
    local.import_file(transfers.earlier, "source")

    assert totals(local) == EARLIER_TOTAL
    assert prices_by_thread(local) == [
        ("copied", 1, 10 * MILLI_USD, 1),
        ("local", 1, 4 * MILLI_USD, 1),
        ("revised", 1, 20 * MILLI_USD, 1),
        ("revised", 1, 8 * MILLI_USD, 1),
        ("unpriced", 1, None, 0),
    ]


async def test_importing_the_same_file_twice_is_a_noop(machines, transfers):
    local = await destination(machines, transfers)
    local.import_file(transfers.earlier, "source")
    before = local.snapshot()

    output = local.import_file(transfers.earlier, "source")

    assert "新增 0 次请求" in output
    assert totals(local) == EARLIER_TOTAL and local.snapshot() == before
    assert len(local.sql("SELECT computer_id FROM usage_imports")) == 1


async def test_later_overlapping_export_adds_only_the_extra_usage(machines, transfers):
    local = await destination(machines, transfers)
    local.import_file(transfers.earlier, "source")
    assert totals(local) == EARLIER_TOTAL

    local.import_file(transfers.later, "source")

    assert totals(local) == LATER_TOTAL
    assert prices_by_thread(local) == [
        ("copied", 1, 10 * MILLI_USD, 1),
        ("copied", 1, 50 * MILLI_USD, 1),
        ("local", 1, 4 * MILLI_USD, 1),
        ("revised", 1, 36 * MILLI_USD, 1),
        ("revised", 1, 8 * MILLI_USD, 1),
        ("unpriced", 1, None, 0),
    ]


async def test_a_third_computer_with_only_copies_adds_zero_requests(machines, transfers):
    local = await destination(machines, transfers)
    local.import_file(transfers.earlier, "source")
    local.import_file(transfers.later, "source")
    before = local.snapshot()

    output = local.import_file(transfers.third, "third")

    assert "新增 0 次请求" in output
    assert local.snapshot() == before and totals(local) == LATER_TOTAL


async def test_removing_all_imports_restores_every_original_row_of_both_tables(machines, transfers):
    local = await destination(machines, transfers)
    before = local.snapshot()
    local.import_file(transfers.earlier, "first")
    local.import_file(transfers.third, "third")
    assert len(local.sql("SELECT computer_id FROM usage_imports")) == 2
    listing = local.cli("imports")
    assert "first" in listing and "third" in listing
    assert totals(local) == (6, 9_900, 92 * MILLI_USD, 5)

    local.remove("first")
    assert totals(local) == (3, 6_400, 64 * MILLI_USD, 3)
    assert "third" in local.cli("imports")
    local.remove("third")

    assert local.snapshot() == before
    assert local.sql("SELECT computer_id FROM usage_imports") == []


# Persistence and transport around the same CLI entry


async def test_claude_main_and_member_have_distinct_native_keys_and_each_yields_to_local_measurement(machines):
    local = await Machine.create(machines / "local")
    source = await Machine.create(machines / "source")
    token_counts = "SELECT source_id, input_tokens FROM usage_time_buckets"
    try:
        known_main = await local.claude_agent("known")
        known_member = await local.claude_agent("known", "member-a")
        await local.capture_claude("known", local.claude_transcript("known", 10))
        transcripts = {}
        for session, member, tokens in (("known", None, 10), ("known", "member-a", 20),
                                        ("copied", None, 30), ("copied", "member-b", 40)):
            await source.claude_agent(session, member)
            transcript = source.claude_transcript(session, tokens, member)
            transcripts[session, member] = transcript
            await source.capture_claude(session, transcript, member)
        assert sorted(tokens for _, tokens in source.sql(token_counts)) == [10, 20, 30, 40]

        # This complete round trip executes the unmodified Python CLI entry in a new process.
        path = source.export(machines / "claude.jsonl.gz")
        local.import_file(path, "Claude")
        assert dict(local.sql(token_counts)) == {
            known_main: 10, known_member: 20, "claude-code:copied": 30, "claude-code:copied:member-b": 40,
        }

        copied_main = await local.claude_agent("copied")
        copied_member = await local.claude_agent("copied", "member-b")
        for member in (None, "member-b"):
            transcript = transcripts["copied", member]
            copied = local.home / transcript.relative_to(source.home)
            copied.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(transcript, copied)
            await local.capture_claude("copied", copied, member)
        assert dict(local.sql(token_counts)) == {
            known_main: 10, known_member: 20, copied_main: 30, copied_member: 40,
        }

        local.remove("Claude")
        assert dict(local.sql(token_counts)) == {
            known_main: 10, copied_main: 30, copied_member: 40,
        }
    finally:
        await local.engine.dispose()
        await source.engine.dispose()


async def test_imported_usage_is_never_uploaded_or_included_in_another_exports_rows(machines, transfers):
    edge = await sync_source(machines)
    center = await Machine.create(machines / "center")
    try:
        before = edge.sql("SELECT * FROM sync_changes ORDER BY seq")
        assert before
        edge.import_file(transfers.earlier, "other", hardware=EDGE_HARDWARE)
        assert totals(edge) == (5, 5_500, 44 * MILLI_USD, 4)
        assert edge.sql("SELECT * FROM sync_changes ORDER BY seq") == before

        path = edge.export(machines / "edge.jsonl.gz", hardware=EDGE_HARDWARE)
        center.import_file(path, "edge")
        assert totals(center) == (1, 1_000, 10 * MILLI_USD, 1)
        center.remove("edge")
        await edge.send_usage_to(center, origin=EDGE, destination=CENTER)
        assert totals(center) == (1, 1_000, 10 * MILLI_USD, 1)
        assert center.sql("SELECT source_id, origin_node FROM usage_time_buckets") == [("synced", EDGE)]
    finally:
        await edge.engine.dispose()
        await center.engine.dispose()
