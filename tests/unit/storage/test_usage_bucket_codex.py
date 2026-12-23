"""Codex in the time-bucketed usage ledger: native logs -> recorder -> buckets.

Real JSONL is recorded through the production scanner and journal; the recorder's tick
projects it (docs/usage-overview-design.md §4.3), the backfill recomputes whole windows.
Assertions read ``usage_time_buckets`` back from the database. What they pin:

* realtime starts at the journal's end: history is the backfill's, and the two never
  count a response twice, whichever runs first or again;
* a response copied into a second file, and a fork's replayed history, count once,
  under the thread that made them;
* the project comes from the thread's agents row, else its parent's; the parent is the
  thread's own, asked of the whole journal, so no pass relabels what another one wrote;
* the position advances only with the buckets: a failed pass leaves no gap;
* on the center only its own facts are projected; another node's buckets come by sync.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest
import pytest_asyncio

from aiteam.services.codex_usage_recorder import CodexUsageRecorder
from aiteam.storage import usage_buckets as bucket_store
from aiteam.storage.codex_usage_journal import CodexUsageJournalRepository
from aiteam.storage.engine_pool import engine_pool
from aiteam.storage.repository import StorageRepository
from aiteam.storage.usage_buckets import CODEX_CURSOR, UsageBucketStore
from aiteam.sync import context as sync_context
from aiteam.usage_tally import bucket_of
from unit._codex_journal import START, log, meta, modeled_ledger, record_all

COLUMNS = ("source_id", "bucket_epoch", "model", "service_tier", "input_tokens", "output_tokens",
           "cache_creation_tokens", "cache_read_tokens", "requests", "harness", "project_id", "measured_at")


def window(minute: float) -> int:
    return bucket_of(START + timedelta(minutes=minute))


def response(name: str, minute: float, *, thread: str | None = None, tokens: int = 100, cached: int = 40,
             output: int = 7) -> dict:
    row = modeled_ledger(name, minute, tokens=tokens, cached=cached, output=output)
    if thread is not None:
        row["payload"]["thread_id"] = thread
    return row


class Ledger:
    def __init__(self, url: str, database: Path, home: Path) -> None:
        self.url, self.database, self.home = url, database, home
        self.repo = StorageRepository(db_url=url)
        self.journal = CodexUsageJournalRepository(url)
        self.store = UsageBucketStore(url)

    def recorder(self) -> CodexUsageRecorder:
        return CodexUsageRecorder(self.journal, codex_home=self.home, buckets=self.store)

    def rows(self) -> list[tuple]:
        with sqlite3.connect(self.database) as conn:
            return conn.execute(
                f"SELECT {', '.join(COLUMNS)} FROM usage_time_buckets ORDER BY source_id, bucket_epoch, model",
            ).fetchall()

    def facts(self) -> dict[tuple[str, int], tuple]:
        return {(row[0], row[1]): row[4:9] for row in self.rows()}

    def cursor(self) -> int | None:
        with sqlite3.connect(self.database) as conn:
            found = conn.execute("SELECT seq FROM usage_projection_cursors WHERE name = ?", (CODEX_CURSOR,)).fetchone()
        return None if found is None else found[0]

    async def backfill(self) -> bucket_store.CodexRecompute:
        return await self.store.recompute_codex(await self.store.codex_windows(), apply=True)


@pytest_asyncio.fixture
async def ledger(tmp_path, migrated_db):
    database = tmp_path / "codex-buckets.sqlite"
    url = migrated_db(database)
    home = tmp_path / "codex"
    home.mkdir()
    built = Ledger(url, database, home)
    await built.repo.init_db()
    yield built
    await engine_pool.get_engine(url).dispose()


async def tick(ledger: Ledger) -> dict:
    recorder = ledger.recorder()
    try:
        return await recorder.run_once()
    finally:
        await recorder.stop()


@pytest.mark.asyncio
async def test_realtime_takes_what_comes_after_start_and_the_backfill_takes_history(ledger):
    log(ledger.home, "old", [meta("old"), response("o1", 1), response("o2", 20)])
    await record_all(ledger.journal, ledger.home)  # recorded by an earlier version: history

    first = await tick(ledger)
    assert ledger.cursor() == 2 and ledger.rows() == [] and first["bucket_facts_projected"] == 0

    log(ledger.home, "new", [meta("new"), response("n1", 3, tokens=500, cached=300, output=9)])
    result = await tick(ledger)
    assert result["bucket_facts_projected"] == 1
    # The window is recomputed whole: the old response of the same quarter hour comes along.
    assert ledger.facts() == {
        ("new", window(3)): (200, 9, 0, 300, 1),
        ("old", window(1)): (60, 7, 0, 40, 1),
    }
    live = ledger.rows()

    filled = await ledger.backfill()
    assert ledger.facts() == {
        ("new", window(3)): (200, 9, 0, 300, 1),
        ("old", window(1)): (60, 7, 0, 40, 1),
        ("old", window(20)): (60, 7, 0, 40, 1),
    }
    assert filled.write.inserted == 1 and filled.write.unchanged == 2
    assert [row for row in ledger.rows() if row[1] == window(1)] == live  # measured_at too
    rows = ledger.rows()

    again = await ledger.backfill()
    assert again.write.inserted == again.write.updated == 0 and ledger.rows() == rows
    await tick(ledger)  # a later realtime pass over nothing new changes nothing either
    assert ledger.rows() == rows
    assert {row[9] for row in rows} == {"codex"}


@pytest.mark.asyncio
async def test_a_new_fact_in_a_projected_window_rewrites_that_bucket(ledger):
    await tick(ledger)  # start on an empty journal
    session = log(ledger.home, "live", [meta("live"), response("a", 1)])
    await tick(ledger)
    with session.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(response("b", 2, output=11)) + "\n")
    await tick(ledger)
    assert ledger.facts() == {("live", window(1)): (120, 18, 0, 80, 2)}


@pytest.mark.asyncio
async def test_a_response_copied_into_a_second_file_counts_once(ledger):
    await tick(ledger)
    rows = [meta("thread"), response("r1", 1), response("r2", 2)]
    log(ledger.home, "thread", rows)
    log(ledger.home, "thread", rows, archived=True)  # the archived copy: another file, same responses
    await tick(ledger)
    await tick(ledger)
    assert ledger.facts() == {("thread", window(1)): (120, 14, 0, 80, 2)}
    await ledger.backfill()
    assert ledger.facts() == {("thread", window(1)): (120, 14, 0, 80, 2)}


@pytest.mark.asyncio
async def test_a_forks_replayed_history_counts_under_the_parent_only(ledger):
    await tick(ledger)
    log(ledger.home, "parent", [meta("parent"), response("p1", 1, thread="parent")])
    log(ledger.home, "child", [
        meta("child", parent="parent"),
        response("p1", 1, thread="parent"),  # replayed: names its owner, the parent
        response("c1", 5, thread="child", output=3),
    ])
    await tick(ledger)
    await tick(ledger)
    assert ledger.facts() == {
        ("child", window(5)): (60, 3, 0, 40, 1),
        ("parent", window(1)): (60, 7, 0, 40, 1),
    }


@pytest.mark.asyncio
async def test_the_project_comes_from_the_threads_row_else_its_parents(ledger):
    team = await ledger.repo.create_team(name="codex-team", mode="coordinate")
    lead = await ledger.repo.create_agent(team_id=team.id, name="lead", role="leader", source="hook",
                                          session_id="parent", harness="codex")
    await ledger.repo.update_agent(lead.id, project_id="proj-p")
    worker = await ledger.repo.create_agent(team_id=team.id, name="w", role="worker", source="hook",
                                            cc_tool_use_id="own", harness="codex")
    await ledger.repo.update_agent(worker.id, project_id="proj-w")
    await tick(ledger)
    log(ledger.home, "parent", [meta("parent"), response("p1", 1, thread="parent")])
    log(ledger.home, "child", [meta("child", parent="parent"), response("c1", 2, thread="child")])
    log(ledger.home, "own", [meta("own", parent="parent"), response("w1", 3, thread="own")])
    log(ledger.home, "stray", [meta("stray"), response("s1", 4, thread="stray")])
    for _ in range(4):
        await tick(ledger)
    assert {row[0]: row[10] for row in ledger.rows()} == {
        "parent": "proj-p", "child": "proj-p", "own": "proj-w", "stray": None,
    }


def unparsable(path: Path, *rows: dict) -> None:
    """Append a line the journal cannot parse, then ``rows``, which it reads without the file's context."""
    with path.open("ab") as fh:
        fh.write(b'{"type": "event_msg", "payload": \n')
        fh.writelines(json.dumps(row).encode() + b"\n" for row in rows)


@pytest.mark.asyncio
async def test_a_thread_keeps_its_parents_project_after_its_records_lose_the_parent(ledger):
    """After an unparsable line a file's records name their thread but neither session nor parent.

    That parent is unknown there, not absent: the thread's project still comes through
    its parent, whichever windows one pass recomputes together and however many passes
    run (2026-11-27: the backfill left such threads unlabelled and relabelled them on
    every run, as its last window of a thread happened to lack the parent).
    """
    team = await ledger.repo.create_team(name="codex-team", mode="coordinate")
    lead = await ledger.repo.create_agent(team_id=team.id, name="lead", role="leader", source="hook",
                                          session_id="parent", harness="codex")
    await ledger.repo.update_agent(lead.id, project_id="proj-p")
    await tick(ledger)
    child = log(ledger.home, "child", [meta("child", parent="parent"), response("c1", 1, thread="child")])
    await tick(ledger)
    unparsable(child, response("c2", 20, thread="child"))
    await tick(ledger)  # recomputes the later window only; its record names no parent

    rows = ledger.rows()
    assert {(row[0], row[1]): row[10] for row in rows} == {
        ("child", window(1)): "proj-p", ("child", window(20)): "proj-p",
    }
    for windows in ([window(20)], [window(1)], [window(20)], [window(1), window(20)]):
        again = await ledger.store.recompute_codex(windows, apply=True)
        assert again.write.relabelled == 0 and again.write.inserted == again.write.updated == 0
        assert ledger.rows() == rows  # measured_at too


@pytest.mark.asyncio
async def test_a_pass_reads_one_record_for_a_threads_parent_however_long_the_thread(ledger):
    """The pass holds the write lock, so its cost must not grow with the thread's history.

    2026-12-22: it read every record of the thread for its parent. Threads of 20,000
    records kept the lock for seconds, and the hooks of all sessions waited for it.
    The history here is made unreadable to show that it is not read.
    """
    team = await ledger.repo.create_team(name="codex-team", mode="coordinate")
    lead = await ledger.repo.create_agent(team_id=team.id, name="lead", role="leader", source="hook",
                                          session_id="parent", harness="codex")
    await ledger.repo.update_agent(lead.id, project_id="proj-p")
    await tick(ledger)
    history = [response(f"c{n}", 20 * n, thread="child") for n in range(1, 5)]
    child = log(ledger.home, "child", [meta("child", parent="parent"), *history])
    await tick(ledger)
    with sqlite3.connect(ledger.database) as conn:
        spoiled = conn.execute("UPDATE codex_usage_observations SET payload = 'unreadable' WHERE kind = 'ledger' "
                               "AND seq > (SELECT min(seq) FROM codex_usage_observations WHERE kind = 'ledger')")
        assert spoiled.rowcount == 3

    with child.open("ab") as fh:
        fh.write(json.dumps(response("c5", 100, thread="child")).encode() + b"\n")
    assert (await tick(ledger))["bucket_facts_projected"] == 1
    assert {(row[0], row[1]): row[10] for row in ledger.rows()}[("child", window(100))] == "proj-p"


@pytest.mark.asyncio
async def test_a_failed_pass_leaves_the_position_and_no_gap(ledger, monkeypatch):
    await tick(ledger)
    start = ledger.cursor()
    log(ledger.home, "t", [meta("t"), response("r1", 1)])
    real = bucket_store.write_source_buckets

    async def broken(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(bucket_store, "write_source_buckets", broken)
    failed = await tick(ledger)
    assert failed["committed_batches"] == 1  # recording went on
    assert failed["bucket_projection_error"] == "RuntimeError"
    assert ledger.cursor() == start and ledger.rows() == []

    monkeypatch.setattr(bucket_store, "write_source_buckets", real)
    await tick(ledger)
    assert ledger.facts() == {("t", window(1)): (60, 7, 0, 40, 1)}
    assert ledger.cursor() > start


@pytest.mark.asyncio
async def test_the_center_projects_only_its_own_facts_and_stamps_its_origin(ledger):
    try:
        sync_context.set_process_node("edge-1", "edge", own_origins=("", "edge-1"))
        log(ledger.home, "edge-thread", [meta("edge-thread"), response("e1", 1)])
        await record_all(ledger.journal, ledger.home)  # an edge's facts, as the center holds them
        sync_context.set_process_node("center-1", "center", own_origins=("center-1",))
        log(ledger.home, "center-thread", [meta("center-thread"), response("c1", 2)])
        await record_all(ledger.journal, ledger.home)
        await ledger.backfill()
    finally:
        sync_context.set_process_node("", "standalone")
    with sqlite3.connect(ledger.database) as conn:
        rows = conn.execute("SELECT source_id, origin_node FROM usage_time_buckets").fetchall()
    assert rows == [("center-thread", "center-1")]


def test_no_code_deletes_ledger_rows():
    """The ledger is the only record once a transcript is gone: no path under src/ deletes from it.

    Sync replays another node's deletions through generic row code; none originate
    here, since nothing writes one.
    """
    root = Path(__file__).resolve().parents[3] / "src" / "aiteam"
    patterns = ("delete(UsageTimeBucketModel", "delete(_Bucket", "DELETE FROM usage_time_buckets",
                "delete from usage_time_buckets", "DROP TABLE usage_time_buckets")
    offenders = [f"{path.relative_to(root)}: {pattern}"
                 for path in root.rglob("*.py") for pattern in patterns
                 if pattern in path.read_text(encoding="utf-8")]
    assert offenders == []
