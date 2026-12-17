"""Cross-machine usage transfer at the service and database boundaries."""

from __future__ import annotations

import gzip
import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select

from aiteam.database_path import sqlite_url
from aiteam.storage.connection import get_session, init_db
from aiteam.storage.engine_pool import engine_pool
from aiteam.storage.models import (
    AgentModel,
    CodexUsageChargeModel,
    PricingCatalogPeriodModel,
    PricingUsageBucketModel,
    ProjectModel,
    UsageTimeBucketModel,
)
from aiteam.sync import node
from aiteam.types import UsageImportChange

MOMENT = datetime(2026, 11, 21, 6, tzinfo=UTC)
BUCKET = int(MOMENT.timestamp())


@pytest_asyncio.fixture
async def ledgers(tmp_path, monkeypatch):
    urls = [sqlite_url(tmp_path / (key + ".sqlite")) for key in ("source", "dest")]
    monkeypatch.setattr(node, "hardware_uuid", lambda: "machine-A")
    for url in urls:
        await init_db(url)
    try:
        yield urls
    finally:
        for url in urls:
            await engine_pool.get_engine(url).dispose()


def usage(source="source", *, count=4, bucket=BUCKET, project=None, origin="", harness="codex", model="model-x"):
    return UsageTimeBucketModel(
        source_id=source, bucket_epoch=bucket, model=model, service_tier="standard",
        harness=harness, input_tokens=17, output_tokens=21, cache_creation_tokens=None,
        cache_read_tokens=31, requests=count, project_id=project, origin_node=origin, measured_at=MOMENT,
    )


def price(source="source", *, bucket=BUCKET, origin="", amount=9_007_199_254_740_993):
    return PricingUsageBucketModel(
        source_id=source, bucket_epoch=bucket, model="model-x", service_tier="standard",
        amount_pico_usd=amount, priced_requests=2, assumed_tier_requests=1, origin_node=origin,
    )


async def test_default_filename_is_portable_for_a_long_unicode_computer_name(ledgers, tmp_path, monkeypatch):
    from pathlib import Path

    from aiteam.services import usage_transfer as transfer

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(transfer.socket, "gethostname", lambda: ':' + "🔬" * 60 + '?')
    result = await transfer.export_usage(ledgers[0])
    name = result["filename"]
    assert not set('<>:"/\\|?*').intersection(name)
    assert len(name.encode()) <= 255
    assert Path(result["path"]) == tmp_path / name
    assert gzip.decompress(Path(name).read_bytes())


async def test_export_carries_only_measured_local_facts(ledgers, tmp_path, monkeypatch):
    from aiteam.services import usage_transfer as transfer

    source, _ = ledgers
    monkeypatch.setattr(transfer.socket, "gethostname", lambda: "书房台式机")
    async with get_session(source) as db:
        db.add_all([
            ProjectModel(id="proj", name="工坊", root_path=str(tmp_path / "must-not-leak")),
            usage(project="proj"), price(),
            usage("from-sync", origin="other-node"), price("from-sync", origin="other-node"),
            usage("imported", origin="import:fixture"), price("imported", origin="import:fixture"),
            AgentModel(id="not-portable", name="agent", team_id="t", role="member",
                       session_id="parent", cc_tool_use_id="worker", harness="claude-code"),
            usage("not-portable", count=1, harness="claude-code"),
            PricingCatalogPeriodModel(in_use_from=MOMENT, version="first", origin="bundled",
                                      catalog_sha256="f" * 64, payload={"secret": "hidden-credential"}),
            CodexUsageChargeModel(response_id="must-stay-in-its-ledger", status="awaiting", occurred_at=MOMENT),
        ])

    path = tmp_path / "usage.jsonl.gz"
    result = await transfer.export_usage(source, path)
    assert result["requests"] == 5
    assert result["filename"].startswith("aiteam-usage-书房台式机-")
    raw = gzip.decompress(path.read_bytes()).decode()
    for marker in ("not-portable", "must-stay-in-its-ledger", "must-not-leak", "hidden-credential",
                   "from-sync", "import:fixture", "machine-A", str(tmp_path)):
        assert marker not in raw
    header, *lines = map(json.loads, raw.splitlines())
    assert header["computer"] == {"id": hashlib.sha256(b"machine-A").hexdigest(), "name": "书房台式机"}
    assert header["projects"] == [{"id": "proj", "name": "工坊"}]
    assert header["pending_requests"] == 1
    assert header["first_catalog"] == {"version": "first", "in_use_from": MOMENT.isoformat()}
    assert header["totals"]["codex"] == {
        "rows": 1, "requests": 4, "input_tokens": 17, "output_tokens": 21,
        "cache_creation_tokens": None, "cache_read_tokens": 31,
        "amount_pico_usd": 9_007_199_254_740_993, "priced_requests": 2,
    }
    assert len(lines) == 2
    rows = {r[0]: dict(zip(header["columns"], r, strict=True)) for r in lines}
    assert rows["codex"]["session"] == "source" and rows["codex"]["project"] == 0
    assert rows["codex"]["amount_pico_usd"] == 9_007_199_254_740_993
    assert rows["claude-code"]["session"] == "parent" and rows["claude-code"]["agent"] == "worker"
    assert rows["claude-code"]["amount_pico_usd"] is None and rows["claude-code"]["priced_requests"] is None
    assert rows["claude-code"]["measured_at"] == MOMENT.isoformat()


async def test_private_model_paths_export_as_distinct_stable_labels_in_the_same_cell(ledgers, tmp_path):
    from aiteam.services.usage_archive import read_archive
    from aiteam.services.usage_transfer import export_usage, import_usage

    source, target = ledgers
    path = tmp_path / "private-models.jsonl.gz"
    paths = ("/models/first.gguf", "~/models/second.gguf", "C:/models/third.gguf",
             "./models/fourth.gguf", "file:///models/fifth.gguf")
    async with get_session(source) as session:
        session.add_all([usage(count=count, model=model) for count, model in enumerate(paths, 1)])
        session.add_all([usage(count=6, model=""), usage(count=7, model="provider/model")])

    await export_usage(source, path)
    first = {row.requests: row.model for row in read_archive(path).rows}
    assert len(set(first.values())) == 7 and first[6] == "" and first[7] == "provider/model"
    assert all(first[count].startswith("model-") for count in range(1, 6))

    # A real model may already use a string an export generated as an alias.
    async with get_session(source) as session:
        session.add(usage(count=8, model=first[1]))
    result = await export_usage(source, path)
    assert result["requests"] == 36
    raw = gzip.decompress(path.read_bytes()).decode()
    assert all(private_path not in raw for private_path in paths)
    exported = {row.requests: row.model for row in read_archive(path).rows}
    assert {count: exported[count] for count in first} == first
    assert len(set(exported.values())) == 8

    result = await import_usage(target, path)
    assert result.added_requests == 36
    async with get_session(target) as session:
        rows = await session.execute(select(UsageTimeBucketModel.requests, UsageTimeBucketModel.model))
        assert dict(rows.tuples().all()) == exported


async def test_import_keeps_remote_prices_and_can_remove_the_machine(ledgers, tmp_path):
    from aiteam.services import usage_transfer as transfer

    source, target = ledgers
    path = tmp_path / "incoming"
    async with get_session(source) as session:
        session.add_all([usage(), price()])
    await transfer.export_usage(source, path)

    imported = await transfer.import_usage(target, path, name="放映室")
    assert (imported.added_requests, imported.existing_requests) == (4, 0)
    item, = await transfer.list_imports(target)
    assert (item.complete, item.first_bucket, item.last_bucket, item.name, item.requests) == (
        True, MOMENT, MOMENT, "放映室", 4,
    )
    async with get_session(target) as session:
        cost = (await session.scalars(select(PricingUsageBucketModel))).one()
        assert (cost.amount_pico_usd, cost.priced_requests, cost.assumed_tier_requests) == (
            9_007_199_254_740_993, 2, 1,
        )
        assert cost.origin_node == "import:" + imported.computer_id
        assert (await session.scalars(select(UsageTimeBucketModel))).one().measured_at == MOMENT
    await transfer.remove_import(target, imported.computer_id)
    assert await transfer.list_imports(target) == []
    async with get_session(target) as session:
        for model in (UsageTimeBucketModel, PricingUsageBucketModel):
            assert (await session.scalars(select(model))).all() == []

async def test_project_mapping_and_rename_survive_a_newer_export(ledgers, tmp_path, monkeypatch):
    from aiteam.services import usage_transfer as transfer

    source, target = ledgers
    path = tmp_path / "machine"
    async with get_session(source) as session:
        for project_id, name in [("foo", "foo"), ("bar", "Bar"), ("no-match", "website")]:
            session.add(ProjectModel(id=project_id, name=name, root_path="/" + project_id))
            session.add(usage(project_id, project=project_id))
    async with get_session(target) as session:
        for key, name in [("first", "FOO"), ("second", "baR"), ("third", "BAR")]:
            session.add(ProjectModel(id=key, name=name, root_path="/" + key))
    await transfer.export_usage(source, path)
    result = await transfer.import_usage(target, path)
    item, = await transfer.list_imports(target)
    assert {p.id: p.project_id for p in item.projects} == {"foo": "first", "bar": None, "no-match": None}
    change = UsageImportChange(name="远端", projects={"bar": "second", "no-match": "second"})
    await transfer.update_import(target, result.computer_id, change)

    monkeypatch.setattr(transfer, "utc_now", lambda: item.exported_at + timedelta(seconds=2))
    await transfer.export_usage(source, path)
    await transfer.import_usage(target, path)
    item, = await transfer.list_imports(target)
    assert item.name == "远端" and item.requests == 12
    assert {p.id: p.project_id for p in item.projects} == {"foo": "first", "bar": "second", "no-match": "second"}
    updated = await transfer.update_import(target, result.computer_id, UsageImportChange(projects={"bar": None}))
    assert {p.id: p.project_id for p in updated.projects} == {"foo": "first", "bar": None, "no-match": "second"}
    with pytest.raises(ValueError):
        invalid = UsageImportChange(name="不应生效", projects={"bar": "gone"})
        await transfer.update_import(target, result.computer_id, invalid)
    assert await transfer.list_imports(target) == [updated]

async def test_both_series_share_device_scope_and_current_project_assignments(ledgers, tmp_path):
    from decimal import Decimal

    from aiteam.services import usage_transfer as transfer
    from aiteam.services.pricing_usage_series import pricing_usage_series
    from aiteam.services.usage_series import usage_series
    from aiteam.types import SeriesQuery, UsageScope, UsageSeriesGrain, UsageSeriesGrouping

    source, target = ledgers
    path = tmp_path / "transfer"
    async with get_session(source) as session:
        session.add_all([
            ProjectModel(id="web", name="website", root_path="/web"),
            ProjectModel(id="other", name="Backend", root_path="/backend"),
            usage("a", project="web"), price("a", amount=1_234_000_000_000),
            usage("b", project="other"), price("b", amount=111_000_000_000),
            PricingCatalogPeriodModel(in_use_from=MOMENT + timedelta(days=1), version="abroad", origin="bundled",
                                      catalog_sha256="a"*64, payload={}),
        ])
    async with get_session(target) as session:
        session.add_all([
            ProjectModel(id="local", name="BACKEND", root_path="/local"),
            usage("mine", project="local"), price("mine", amount=1),
            PricingCatalogPeriodModel(in_use_from=MOMENT + timedelta(days=1), version="here", origin="bundled",
                                      catalog_sha256="b"*64, payload={}),
            CodexUsageChargeModel(response_id="waiting", status="awaiting", occurred_at=MOMENT),
        ])
    await transfer.export_usage(source, path)
    result = await transfer.import_usage(target, path, name="书房")
    origin = "import:" + result.computer_id

    async def series(grouping, project=None, machine=origin):
        query = SeriesQuery(UsageSeriesGrain.DAY, 7, grouping, UsageScope(project=project, origin=machine))
        return (await usage_series(target, query, now=MOMENT), await pricing_usage_series(target, query, now=MOMENT))

    by_node, costs = await series(UsageSeriesGrouping.NODE)
    assert [(g.key, g.label) for g in by_node.groups] == [("node:" + origin, "书房")]
    assert costs.pending_requests == 0
    assert costs.catalog_version is None
    assert [(c.origin, c.version) for c in costs.first_catalogs] == [(origin, "abroad")]
    projects, costs = await series(UsageSeriesGrouping.PROJECT)
    web = next(p.scope_id for p in (await transfer.list_imports(target))[0].projects if p.id == "web")
    assert {g.key: g.label for g in projects.groups} == {web: "website（书房）", "local": "BACKEND"}
    assert costs.buckets[-1].values[web].amount_usd == Decimal("1.234")
    _, remote_only = await series(UsageSeriesGrouping.PROJECT, project=web, machine=None)
    assert remote_only.catalog_version is None
    assert [(c.origin, c.version) for c in remote_only.first_catalogs] == [(origin, "abroad")]
    await transfer.update_import(target, result.computer_id, UsageImportChange(projects={"web": "local"}))
    scoped, costs = await series(UsageSeriesGrouping.PROJECT, project="local")
    assert scoped.buckets[-1].values["local"].requests == 8
    assert costs.buckets[-1].values["local"].amount_usd == Decimal("1.345")
    combined, costs = await series(UsageSeriesGrouping.PROJECT, project="local", machine=None)
    assert combined.buckets[-1].values["local"].requests == 12
    assert costs.catalog_version == "here"
    assert {c.version for c in costs.first_catalogs} == {"here", "abroad"}
    local, costs = await series(UsageSeriesGrouping.PROJECT, project="local", machine="")
    assert local.buckets[-1].values["local"].requests == 4
    assert costs.pending_requests == 1
    assert [c.version for c in costs.first_catalogs] == ["here"]
    await transfer.remove_import(target, result.computer_id)
    all_machines, costs = await series(UsageSeriesGrouping.NODE, machine=None)
    assert [g.key for g in all_machines.groups] == ["node:"]
    assert [c.version for c in costs.first_catalogs] == ["here"]

async def test_an_import_does_not_postpone_live_metering_of_local_claude_sessions(ledgers):
    from aiteam.services.usage_series import usage_series
    from aiteam.types import SeriesQuery, UsageScope, UsageSeriesGrain, UsageSeriesGrouping

    _, db = ledgers
    today = MOMENT + timedelta(days=3)
    query = SeriesQuery(UsageSeriesGrain.DAY, 7, UsageSeriesGrouping.NONE, UsageScope())
    async with get_session(db) as session:
        session.add(usage(harness="claude-code"))
    before = await usage_series(db, query, now=today)
    async with get_session(db) as session:
        remote = usage("other", harness="claude-code", origin="import:test")
        remote.measured_at = today
        session.add(remote)
    after = await usage_series(db, query, now=today)
    assert after.coverage["claude-code"] == before.coverage["claude-code"]
    only_remote = SeriesQuery(UsageSeriesGrain.DAY, 7, UsageSeriesGrouping.NONE, UsageScope(origin="import:test"))
    filtered = await usage_series(db, only_remote, now=today)
    assert filtered.coverage["claude-code"].complete_from == today.astimezone().date().isoformat()


async def test_unidentified_sessions_are_counted_but_never_exported(ledgers, tmp_path):
    from aiteam.services.usage_transfer import export_usage

    source, _ = ledgers
    async with get_session(source) as session:
        session.add_all([
            usage(), price(),
            usage("deleted-agent", count=13, project="private", harness="claude-code"),
            usage("missing-member", count=2, harness="claude-code"),
            AgentModel(id="missing-member", team_id="t", name="old", role="worker", session_id="parent"),
            ProjectModel(id="private", name="do-not-export", root_path="/project"),
        ])
    path = tmp_path / "some.jsonl.gz"
    result = await export_usage(source, path)
    assert result["omitted_requests"] == 15 and result["requests"] == 4
    content = gzip.decompress(path.read_bytes()).decode()
    header, line = map(json.loads, content.splitlines())
    assert header["omitted_requests"] == 15 and header["totals"]["codex"]["requests"] == 4
    assert "claude-code" not in header["totals"]
    assert "deleted-agent" not in content and "do-not-export" not in content
    assert line[1] == "source"


async def test_unmatched_projects_cannot_mask_a_local_project_or_each_other(ledgers, tmp_path, monkeypatch):
    from aiteam.services import usage_transfer as transfer
    from aiteam.services.usage_series import usage_series
    from aiteam.types import SeriesQuery, UsageScope, UsageSeriesGrain, UsageSeriesGrouping

    source, target = ledgers
    path = tmp_path / "transfer"
    async with get_session(source) as db:
        db.add_all([ProjectModel(id="fork", name="site"), usage("a", project="fork", count=2)])
    async with get_session(target) as db:
        db.add_all([ProjectModel(id="fork", name="local"), usage("here", project="fork", count=9)])
    for i in (1, 2):
        if i == 2:
            async with get_session(source) as db:
                db.add(usage("b", project="fork", count=7))
        monkeypatch.setattr(node, "hardware_uuid", lambda i=i: f"machine-{i}")
        await transfer.export_usage(source, path)
        await transfer.import_usage(target, path, name=f"电脑{i}")

    query = SeriesQuery(UsageSeriesGrain.DAY, 7, UsageSeriesGrouping.PROJECT, UsageScope())
    result = await usage_series(target, query, now=MOMENT)
    by_project = {group.label: result.buckets[-1].values[group.key].requests for group in result.groups}
    assert by_project == {"local": 9, "site（电脑1）": 2, "site（电脑2）": 7}
    computers = await transfer.list_imports(target)
    for computer, count in zip(computers, (2, 7), strict=True):
        project, = computer.projects
        assert project.id == "fork" and project.scope_id != "fork"
        scoped = SeriesQuery(UsageSeriesGrain.DAY, 7, UsageSeriesGrouping.PROJECT, UsageScope(project=project.scope_id))
        view = await usage_series(target, scoped, now=MOMENT)
        assert view.buckets[-1].values[project.scope_id].requests == count
    async with get_session(target) as db:
        assert set(await db.scalars(select(UsageTimeBucketModel.project_id))) == {"fork"}


async def test_list_and_export_do_not_attempt_to_switch_a_readonly_database_to_wal(ledgers, tmp_path):
    import asyncio
    import sqlite3

    from typer.testing import CliRunner

    from aiteam.cli.commands import usage_cmd

    source, _ = ledgers
    async with get_session(source) as session:
        session.add(usage())
    await engine_pool.get_engine(source).dispose()
    path = tmp_path / "source.sqlite"
    db = sqlite3.connect(path)
    try:
        assert db.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
    finally:
        db.close()
    before = path.read_bytes()
    for args in [["imports"], ["export", "--output", str(tmp_path / "saved.gz")]]:
        result = await asyncio.to_thread(CliRunner().invoke, usage_cmd.app, [*args, "--db", str(path)])
        assert result.exit_code == 0, result.output
        assert path.read_bytes() == before
        assert not (tmp_path / "source.sqlite-wal").exists()


async def test_prior_sync_of_a_duplicate_member_blocks_a_later_import(ledgers, tmp_path):
    from aiteam.services import usage_transfer as transfer
    from aiteam.storage.models import UsageSourceAliasModel

    source, target = ledgers
    path = tmp_path / "transfer"
    async with get_session(source) as db:
        db.add(AgentModel(id="a", team_id="t", name="member", session_id="session", role="worker",
                          cc_tool_use_id="worker", harness="claude-code"))
        db.add(usage("a", harness="claude-code"))
    async with get_session(target) as db:
        db.add(AgentModel(id="local-row", team_id="t", name="member", session_id="session", role="worker",
                          cc_tool_use_id="worker", harness="claude-code"))
        db.add(UsageSourceAliasModel(
            upload_node="edge", source_id="synced", portable_source="claude-code:session:worker",
        ))
        db.add(usage("synced", harness="claude-code", origin="edge"))
    await transfer.export_usage(source, path)
    result = await transfer.import_usage(target, path)
    assert (result.added_requests, result.existing_requests) == (0, 4)
    async with get_session(target) as db:
        assert (await db.scalars(select(UsageTimeBucketModel.source_id))).all() == ["synced"]


@pytest.mark.parametrize("hint",
                         ["Docs (/home/example/notes)", r"Copy (C:\Users\example\notes)", "me" + "@mail.invalid"],
                         ids=["unix-path", "windows-path", "address"])
async def test_an_embedded_private_label_does_not_travel_in_a_project_name(ledgers, tmp_path, hint):
    from aiteam.services.usage_transfer import export_usage

    source, _ = ledgers
    async with get_session(source) as db:
        db.add_all([ProjectModel(id="source-id", name=hint, root_path="/root"), usage(project="source-id")])
    path = tmp_path / "exported"
    await export_usage(source, path)
    raw = gzip.decompress(path.read_bytes()).decode()
    header, row = map(json.loads, raw.splitlines())
    assert header["projects"][0]["id"] == "source-id"
    assert header["projects"][0]["name"] and header["projects"][0]["name"] != hint
    assert "example" not in raw and "@mail" not in raw
    assert row[header["columns"].index("project")] == 0


async def test_a_missing_file_has_an_io_diagnostic_not_a_damaged_archive(ledgers, tmp_path):
    import asyncio

    from typer.testing import CliRunner

    from aiteam.cli.commands import usage_cmd

    args = ["import", str(tmp_path / "missing.gz"), "--db", str(tmp_path / "dest.sqlite"), "--json"]
    result = await asyncio.to_thread(CliRunner().invoke, usage_cmd.app, args)
    assert result.exit_code == 1
    assert json.loads(result.stdout)["code"] == "file_error"
    assert "无法读写" in result.stderr


async def test_a_price_history_notice_requires_older_priced_usage_from_that_machine(ledgers, tmp_path):
    from aiteam.services import usage_transfer as transfer
    from aiteam.services.pricing_usage_series import pricing_usage_series
    from aiteam.types import SeriesQuery, UsageScope, UsageSeriesGrain, UsageSeriesGrouping

    source, target = ledgers
    path = tmp_path / "transfer"
    for url, name, start in [(source, "office", BUCKET + 3 * 86400), (target, "local", BUCKET)]:
        async with get_session(url) as db:
            db.add_all([
                PricingCatalogPeriodModel(in_use_from=MOMENT + timedelta(days=1), version=name,
                                          catalog_sha256="c" * 64, origin="bundled", payload={}),
                usage(name, bucket=start), price(name, bucket=start),
            ])
    await transfer.export_usage(source, path)
    await transfer.import_usage(target, path)
    query = SeriesQuery(UsageSeriesGrain.DAY, 7, UsageSeriesGrouping.MODEL, UsageScope())
    amounts = await pricing_usage_series(target, query, now=MOMENT + timedelta(days=4))
    assert [c.version for c in amounts.first_catalogs] == ["local"]
    assert amounts.catalog_version == "local"
    machine, = await transfer.list_imports(target)
    imported = UsageScope(origin="import:" + machine.computer_id)
    remote = SeriesQuery(UsageSeriesGrain.DAY, 7, UsageSeriesGrouping.NODE, imported)
    for day in (4, 15):
        amounts = await pricing_usage_series(target, remote, now=MOMENT + timedelta(days=day))
        assert amounts.catalog_version is None and not amounts.first_catalogs
        assert amounts.pending_requests == 0


async def test_export_waits_for_the_recorder_to_finish_a_quarter(ledgers, tmp_path):
    import asyncio

    from aiteam.services.usage_transfer import export_usage

    source, _ = ledgers
    path = tmp_path / "consistent"
    async with get_session(source) as session:
        session.add_all([usage(count=1), price()])
    path.write_bytes(b"previous export")

    async def finish_projection():
        await asyncio.sleep(0.12)
        async with get_session(source) as session:
            row = (await session.scalars(select(UsageTimeBucketModel))).one()
            row.requests = 2

    try:
        await asyncio.gather(export_usage(source, path), finish_projection())
    except BaseException:
        assert path.read_bytes() == b"previous export"
        raise
    header, row = map(json.loads, gzip.decompress(path.read_bytes()).splitlines())
    assert header["totals"]["codex"]["requests"] == header["totals"]["codex"]["priced_requests"] == 2
    assert row[header["columns"].index("amount_pico_usd")] == 9_007_199_254_740_993
