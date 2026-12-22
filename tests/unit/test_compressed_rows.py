"""Text and compressed rows in one table read the same, on every path that reads them.

Rows are written by the product, as text. Each read path is asked once, the rows are turned
into the compressed form in place (half of them, then all) and the same paths are asked
again: every answer has to be equal. A damaged value leaves the other rows' answers as they
were. The scripts that open a database by themselves have their cases beside their own
tests (test_merge_forked_dbs, api/test_backfill_agent_dispatches); the bytes themselves are
test_compressed_text's.
"""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import pytest_asyncio
from compressed_rows import compress_rows, damage, forms
from fastapi import FastAPI
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import AsyncSession

from aiteam.api.deps import get_repository, get_scoped_repository
from aiteam.api.event_bus import EventBus
from aiteam.api.hook_translator import HookTranslator
from aiteam.api.routes import activities as activity_routes
from aiteam.api.routes import external_exec as reconciliation_routes
from aiteam.clock import utc_now
from aiteam.json_integrity import scan_lone_surrogates
from aiteam.services.plan_window_usage import WindowInterval
from aiteam.storage import lane_queries
from aiteam.storage.codex_usage_charges import CodexUsageChargeRepository
from aiteam.storage.codex_usage_journal import CodexUsageJournalRepository
from aiteam.storage.compressed_columns import CompressedText
from aiteam.storage.connection import close_db, get_session
from aiteam.storage.models import AgentActivityModel, CodexUsageObservationModel
from aiteam.storage.repository import StorageRepository
from aiteam.storage.tool_call_events import TOOL_CALL_EVENT_TYPES, list_tool_call_events
from aiteam.storage.usage_buckets import UsageBucketStore
from aiteam.sync import upload
from aiteam.sync.cli import session_face_differences
from aiteam.types import SyncSessionBatch
from unit._codex_plan import (
    WEEK_MS,
    account_key,
    exec_run,
    new_recorder,
    observe,
    quota,
    served,
    session,
    two_accounts_in_one_log_directory,
    write,
)

OBSERVATIONS, ACTIVITIES = "codex_usage_observations", "agent_activities"
EDGE = "air-ed9e"
ACCOUNT = account_key("first")


async def _get(app: FastAPI, path: str, **params: str) -> dict:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        reply = await client.get(path, params=params)
    assert reply.status_code == 200, reply.text[:300]
    return reply.json()


# ---------------------------------------------------------------- Codex usage observations


@pytest_asyncio.fixture
async def journal(tmp_path):
    """A history with every kind of record, read from session logs by the production recorder."""
    async with two_accounts_in_one_log_directory(tmp_path) as state:
        def ago(minutes: int):
            return state.now - timedelta(minutes=minutes)

        write(state.sessions / "main.jsonl", session("main", ago(300)),
              served("a", ago(290), state.first, thread="main", tokens=1000),
              served("b", ago(280), state.first, thread="main", tokens=2000), "{not json}\n")
        write(state.sessions / "child.jsonl", session("child", ago(200), parent_thread_id="main"),
              served("c", ago(190), state.first, thread="child", tokens=3000),
              served("d", ago(100), state.first, thread="child", tokens=4000))
        # An older Codex: counts, no response records.
        write(state.sessions / "old.jsonl", session("old", ago(90)), quota(ago(80), state.first),
              quota(ago(70), state.first, tokens=1500))
        exec_run(state, "run", "e", ago(60))
        repository = StorageRepository(state.url)
        project = await repository.create_project("p", root_path="/p")
        team = await repository.create_team("t", mode="coordinate", project_id=project.id)
        leader = await repository.create_agent(team.id, "main", "leader", session_id="main", harness="codex")
        await repository.update_agent(leader.id, project_id=project.id)
        await observe(state.url, ACCOUNT, 50, state.first)
        await _record(state)
        with sqlite3.connect(state.path) as conn:  # a response recorded without its charge
            conn.execute("DELETE FROM codex_usage_charges WHERE response_id = 'c'")
        conn.close()
        state.interval = WindowInterval(ACCOUNT, "codex", WEEK_MS, state.first, ago(400), state.now)
        yield state


async def _record(state: SimpleNamespace) -> None:
    recorder = new_recorder(state.url, state.default)
    try:
        await recorder.run_once()
    finally:
        await recorder.stop()


async def _observation_answers(state: SimpleNamespace) -> dict[str, Any]:
    """What every reader of the observations says."""
    charges, moment = CodexUsageChargeRepository(state.url), (state.now - timedelta(minutes=95)).isoformat()
    app = FastAPI()
    app.include_router(reconciliation_routes.router)
    app.dependency_overrides[get_repository] = lambda: StorageRepository(state.url)
    reconciliation = {
        name: await _get(app, "/api/external-execs/reconciliation", **params) for name, params in {
            "everything": {}, "since": {"since": moment}, "until": {"until": moment}, "one record": {"limit": "1"},
        }.items()}
    for answer in reconciliation.values():
        answer["data"].pop("observed_at")
    return {
        "records": await CodexUsageJournalRepository(state.url).list_observations(),
        "buckets": await _rebuilt_buckets(state),
        "window": await charges.window_usage(state.interval, now=state.now),
        "counted": await charges.counted(["a", "b", "c", "d", "e"]),
        "without a tier": await charges.recorded_without_tier(["main", "run"], state.now),
        "not entered": await charges.recorded_not_entered(state.interval),
        "reconciliation": reconciliation,
    }


async def _rebuilt_buckets(state: SimpleNamespace) -> dict[str, Any]:
    """The usage ledger, made again from the observations: its rows, and what it could not read."""
    store = UsageBucketStore(state.url)
    with sqlite3.connect(state.path) as conn:
        conn.execute("DELETE FROM usage_time_buckets")
    conn.close()
    result = await store.recompute_codex(await store.codex_windows(), apply=True)
    conn = sqlite3.connect(state.path)
    rows = conn.execute("SELECT source_id, bucket_epoch, model, service_tier, input_tokens, requests, project_id "
                        "FROM usage_time_buckets ORDER BY source_id, bucket_epoch, model").fetchall()
    conn.close()
    return {"rows": rows, "unreadable": result.unreadable, "skipped": result.skipped}


async def test_observations_read_the_same_in_either_form(journal):
    before = await _observation_answers(journal)
    # The history does hold what the readers tell apart.
    assert {record.kind for record in before["records"]} == {"ledger", "legacy", "diagnostic"}
    rows = {row[0]: row for row in before["buckets"]["rows"]}
    assert set(rows) == {"main", "child", "run"} and rows["child"][-1] == rows["main"][-1] is not None  # by its parent
    assert (before["window"].priced, before["window"].unattributed) == (4, 2) and len(before["counted"]) == 5
    assert [fact.response_id for _, fact in before["not entered"]] == ["c"]
    assert [fact.response_id for fact in before["without a tier"]] == ["e"]
    buckets = before["reconciliation"]["everything"]["data"]["buckets"]
    assert buckets["unregistered_threads"] and buckets["tokens_without_complete_pricing"]

    assert compress_rows(journal.path, every=2) and set(forms(journal.path, OBSERVATIONS, "payload")) == {
        "text", "blob"}
    assert await _observation_answers(journal) == before
    compress_rows(journal.path)
    assert set(forms(journal.path, OBSERVATIONS, "payload")) == {"blob"}
    assert await _observation_answers(journal) == before


async def test_a_damaged_observation_counts_as_unreadable_and_takes_nothing_else_along(journal):
    before = await _observation_answers(journal)
    compress_rows(journal.path)
    damage(journal.path, OBSERVATIONS, "payload", "kind = 'ledger' AND response_id = 'a'")
    after = await _observation_answers(journal)

    assert after["buckets"]["unreadable"] == before["buckets"]["unreadable"] + 1
    assert after["records"] == [record for record in before["records"]
                                if (record.kind, record.response_id) != ("ledger", "a")]
    assert after["counted"] == [record for record in before["counted"] if record.response_id != "a"]
    for name in ("window", "without a tier", "not entered"):
        assert after[name] == before[name], name
    others = [row for row in before["buckets"]["rows"] if row[0] != "main"]
    assert [row for row in after["buckets"]["rows"] if row[0] != "main"] == others
    counts = {name: answer["data"]["counts"] for name, answer in after["reconciliation"].items()}
    assert counts == {name: answer["data"]["counts"] for name, answer in before["reconciliation"].items()}


def _stored_observations(path: Path) -> list[tuple]:
    conn = sqlite3.connect(path)
    try:
        return conn.execute(f"SELECT * FROM {OBSERVATIONS} ORDER BY seq").fetchall()
    finally:
        conn.close()


async def test_logs_read_again_over_compressed_rows_record_nothing_twice(journal):
    compress_rows(journal.path, every=2)
    stored, answers = _stored_observations(journal.path), await _observation_answers(journal)
    with sqlite3.connect(journal.path) as conn:
        assert conn.execute("DELETE FROM codex_usage_source_cursors").rowcount == 4
    conn.close()
    await _record(journal)
    assert _stored_observations(journal.path) == stored
    # The recorder charged the one response that had lost its charge; the rest is as it was.
    after = await _observation_answers(journal)
    assert after["buckets"] == answers["buckets"] and after["records"] == answers["records"]


async def test_a_write_cut_off_among_compressed_rows_leaves_them_and_is_made_up_once(journal, monkeypatch):
    compress_rows(journal.path, every=2)
    stored = _stored_observations(journal.path)
    write(journal.sessions / "main.jsonl",
          served("late", journal.now - timedelta(minutes=5), journal.first, thread="main", tokens=700))

    async def cut_off(*_: object, **__: object) -> None:
        raise RuntimeError("cut off before the commit")

    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "flush", cut_off)  # the facts are in the transaction, their position is not
        with pytest.raises(RuntimeError, match="cut off"):
            await _record(journal)
    assert _stored_observations(journal.path) == stored

    await _record(journal)
    added = _stored_observations(journal.path)
    assert added[:len(stored)] == stored and len(added) == len(stored) + 1  # its count event is the response's own


async def test_a_field_filter_in_sql_finds_rows_of_either_form(journal):
    """``column["key"]``: compared, nested and as the JSON it is."""
    payload = CodexUsageObservationModel.payload
    compress_rows(journal.path, every=2)
    async with get_session(journal.url) as db:
        found = (await db.execute(
            select(payload["response_id"].as_string(), payload["usage"]["input_tokens"].as_integer(), payload["usage"])
            .where(payload["usage"]["input_tokens"].as_integer() >= 2000, payload["kind"].as_string() == "ledger")
            .order_by(payload["usage"]["input_tokens"].as_integer()))).all()
    assert [(name, tokens, usage["input_tokens"]) for name, tokens, usage in found] == [
        ("b", 2000, 2000), ("c", 3000, 3000), ("d", 4000, 4000)]


# ---------------------------------------------------------------- activity summaries

INPUT = "把入库瘦身的几条测试跑一遍，再看读侧 " * 12
OUTPUT = "tests/unit/test_reads.py ........ [100%]\n" * 11
WRITTEN = "/srv/app/" + "very/long/path/" * 15 + "module.py"


@pytest_asyncio.fixture
async def calls(tmp_path, migrated_db):
    """Two agents' tool calls as the hooks record them: done, failed, running, with short summaries and long."""
    path = tmp_path / "calls.db"
    url = migrated_db(path)
    repository = StorageRepository(url)
    await repository.init_db()
    team = await repository.create_team("t", mode="coordinate")
    agents = [await repository.create_agent(team.id, name, "worker", session_id="s") for name in ("one", "two")]
    now = utc_now().replace(microsecond=0)
    for number, (tool, summary, output, phases) in enumerate([
        ("Bash", INPUT, OUTPUT, ("start", "complete")), ("Bash", "ls", "a.py", ("start", "complete")),
        ("Write", WRITTEN, "ok", ("start", "complete")), ("Bash", INPUT + "败", "", ("start", "fail")),
        ("Bash", INPUT + "中", "", ("start",)),
    ]):
        for offset, agent in enumerate(agents):
            for step, phase in enumerate(phases):
                activity = await repository.record_cc_tool_activity(
                    agent_id=agent.id, session_id="s", tool_use_id=f"{agent.id}-{number}", tool_name=tool, phase=phase,
                    at=now - timedelta(seconds=100 - 10 * number - offset - step), input_summary=summary,
                    output_summary=output, error="exit 1" if phase == "fail" else None)
                await repository.keep_tool_event(activity.id, "end" if step else "start", {})
    yield SimpleNamespace(path=path, url=url, repository=repository, agents=[agent.id for agent in agents], now=now)
    await close_db()


async def _activity_answers(state: SimpleNamespace) -> dict[str, Any]:
    """What every reader of the summaries says."""
    app = FastAPI()
    app.include_router(activity_routes.router)
    app.dependency_overrides[get_scoped_repository] = lambda: state.repository
    one = state.agents[0]
    translator = HookTranslator(repo=state.repository, event_bus=EventBus(repo=state.repository))
    return {
        "page": await _get(app, f"/api/agents/{one}/activities"),
        "session": await state.repository.list_activities_by_session("s"),
        "events": await list_tool_call_events(state.url, types=TOOL_CALL_EVENT_TYPES, limit=50),
        "steps": await lane_queries.latest_steps(state.url, state.agents),
        "files": await lane_queries.latest_written_files(state.url, state.agents),
        "conflicts": [(found.agent_id, found.timestamp)
                      for found in await translator._db_fallback_conflict_check(WRITTEN, one, "s")],
    }


async def test_activity_summaries_read_the_same_in_either_form(calls):
    for agent in calls.agents:
        await calls.repository.update_agent(agent, status="busy")
    before = await _activity_answers(calls)
    assert before["steps"][calls.agents[0]].target == (INPUT + "中")[:200]
    assert {path for _, path in before["files"].values()} == {WRITTEN} and len(before["conflicts"]) == 1
    assert len(before["session"]) == 10 and len(before["events"]) == 18

    assert compress_rows(calls.path, every=3)
    assert set(forms(calls.path, ACTIVITIES, "input_summary")) == {"text", "blob"}
    assert await _activity_answers(calls) == before
    compress_rows(calls.path)
    assert forms(calls.path, ACTIVITIES, "input_summary") == {"blob": 8, "text": 2}  # "ls" gets no smaller
    assert await _activity_answers(calls) == before


async def test_a_call_started_compressed_is_finished_and_told_apart_as_ever(calls):
    """The write paths that read the row they change: an end, a late start, a repeated one."""
    compress_rows(calls.path)
    agent = calls.agents[0]
    ended = await calls.repository.record_cc_tool_activity(
        agent_id=agent, session_id="s", tool_use_id=f"{agent}-4", tool_name="Bash", phase="complete", at=calls.now,
        input_summary="not taken", output_summary=OUTPUT)
    assert (ended.input_summary, ended.output_summary, ended.status) == ((INPUT + "中")[:500], OUTPUT[:500],
                                                                         "completed")
    early = calls.now - timedelta(seconds=500)
    moved = await calls.repository.record_cc_tool_activity(
        agent_id=agent, session_id="s", tool_use_id=f"{agent}-0", tool_name="Bash", phase="start", at=early,
        input_summary="not taken")
    assert (moved.timestamp, moved.input_summary) == (early, INPUT[:500])


async def test_a_damaged_summary_is_said_to_be_and_the_other_rows_stay(calls):
    before = await _activity_answers(calls)
    compress_rows(calls.path)
    newest = f"id = (SELECT id FROM {ACTIVITIES} WHERE agent_id = '{calls.agents[0]}' ORDER BY timestamp DESC LIMIT 1)"
    damage(calls.path, ACTIVITIES, "input_summary", newest)
    after = await _activity_answers(calls)
    assert after["steps"][calls.agents[0]].target == CompressedText.unreadable
    assert after["steps"][calls.agents[1]] == before["steps"][calls.agents[1]] and after["files"] == before["files"]
    changed = [new for new, old in zip(after["session"], before["session"], strict=True) if new != old]
    assert [activity.input_summary for activity in changed] == [CompressedText.unreadable]


# ---------------------------------------------------------------- the health scan


async def test_the_health_scan_looks_into_compressed_values_and_counts_the_damaged(journal):
    assert scan_lone_surrogates(journal.path)["status"] == "clean"
    with sqlite3.connect(journal.path) as conn:
        conn.execute(f"UPDATE {OBSERVATIONS} SET payload = json_set(payload, '$.model', json(?)) "
                     "WHERE response_id = 'b' AND kind = 'ledger'", ('"\\ud800"',))
    conn.close()
    compress_rows(journal.path)
    poisoned = scan_lone_surrogates(journal.path)
    assert (poisoned["status"], poisoned["unreadable"]) == ("poisoned", [])
    assert [(hit["column"], hit["rows"]) for hit in poisoned["hits"]] == [(f"{OBSERVATIONS}.payload", 1)]

    damage(journal.path, OBSERVATIONS, "payload", "kind = 'ledger' AND response_id = 'b'")
    damaged = scan_lone_surrogates(journal.path)
    assert (damaged["status"], damaged["hits"]) == ("unreadable", [])
    assert [(hit["column"], hit["rows"]) for hit in damaged["unreadable"]] == [(f"{OBSERVATIONS}.payload", 1)]


# ---------------------------------------------------------------- leaving the node


def _travelling(path: Path) -> dict[str, dict[tuple[str, str], dict]]:
    """Every session row as an edge sends it: by change, and in a full resend. Through JSON, as sent."""
    engine = create_engine(f"sqlite:///{path}")
    sent: dict[str, dict[tuple[str, str], dict]] = {"upload": {}, "resend": {}}
    try:
        with engine.connect() as conn:
            batch = upload.read_batch(conn, EDGE, 0)
            sent["upload"] = {(c.table_name, c.pk): c.row for c in
                              SyncSessionBatch.model_validate_json(batch.model_dump_json()).changes}
        with engine.connect() as conn:
            for _, changes in upload.resend_pages(conn, EDGE):
                batch = SyncSessionBatch(origin_node=EDGE, after=0, upto=0, snapshot=0, changes=changes)
                sent["resend"] |= {(c.table_name, c.pk): c.row for c in
                                   SyncSessionBatch.model_validate_json(batch.model_dump_json()).changes}
    finally:
        engine.dispose()
    return sent


async def test_rows_leave_the_node_as_text_whatever_form_they_are_stored_in(calls, journal, tmp_path):
    """The other side may be a version that reads no compressed value, and JSON has no bytes."""
    for state, table, column in ((calls, ACTIVITIES, "input_summary"), (journal, OBSERVATIONS, "payload")):
        with sqlite3.connect(state.path) as conn:
            conn.execute(f"UPDATE sync_state SET capture = 3, node_id = '{EDGE}'")
            conn.execute(f"UPDATE {table} SET origin_node = '{EDGE}'")  # captured: each row changed once
        conn.close()
        copy = tmp_path / f"{table}.db"
        with sqlite3.connect(state.path) as source, sqlite3.connect(copy) as target:
            source.backup(target)
        source.close(), target.close()
        before = _travelling(state.path)
        of_table = [row for (name, _), row in before["upload"].items() if name == table]
        assert of_table and len(of_table) == len([name for name, _ in before["resend"] if name == table])

        assert compress_rows(state.path) and "blob" in forms(state.path, table, column)
        after = _travelling(state.path)
        assert after == before
        # The center's copy holds text where the edge holds the compressed form: the same row.
        assert session_face_differences(state.path, copy, EDGE) == []


async def test_a_damaged_value_leaves_the_node_as_text_too(journal):
    compress_rows(journal.path)
    damage(journal.path, OBSERVATIONS, "payload", "kind = 'ledger' AND response_id = 'a'")
    rows = [row for (table, _), row in _travelling(journal.path)["resend"].items() if table == OBSERVATIONS]
    assert [row["payload"] for row in rows if (row["kind"], row["response_id"]) == ("ledger", "a")] == ["null"]
    assert all(isinstance(row["payload"], str) for row in rows)


def test_a_reader_of_every_compressible_column_is_the_columns_type():
    """The columns this file turns are all there are: a new one gets its cases here."""
    from compressed_rows import COLUMNS

    from aiteam.sync.rows import _compressible

    for model in (AgentActivityModel, CodexUsageObservationModel):
        table = model.__tablename__
        assert {column for name, column in COLUMNS if name == table} == set(_compressible(table))
