"""Every committed write names its table, whoever made it and however it was written."""

from __future__ import annotations

import pytest
from sqlalchemy import insert, text

from aiteam.storage import table_writes
from aiteam.storage.connection import close_db, get_engine, get_session, unit_of_work
from aiteam.storage.models import PhaseModel, TeamModel
from aiteam.storage.repository import StorageRepository


@pytest.fixture
async def repo(tmp_path):
    repo = StorageRepository(db_url=f"sqlite+aiosqlite:///{tmp_path / 'writes.sqlite'}")
    await repo.init_db()
    yield repo
    await close_db()


@pytest.fixture
def seen(repo):
    written: list[set[str]] = []
    stop = table_writes.subscribe(lambda tables: written.append(set(tables)))
    yield written
    stop()


async def test_a_transaction_is_one_report_of_the_tables_it_wrote(repo, seen):
    async def first(session) -> None:
        await session.execute(insert(PhaseModel).values(id="phase", project_id="p", name="phase"))

    async with unit_of_work(first, repo.db_url):
        team = await repo.create_team("team", "coordinate")
        await repo.create_agent(team.id, "one", "builder")
        assert seen == [], "not before the commit"
    assert len(seen) == 1 and {"phases", "teams", "agents"} <= seen[0]


async def test_reading_and_matching_nothing_is_no_write(repo, seen):
    await repo.list_teams()
    async with get_session(repo.db_url) as session:
        await session.execute(text("UPDATE teams SET name = 'x' WHERE id = 'missing'"))
        await session.execute(text("DELETE FROM teams"))
    assert seen == []


async def test_what_is_rolled_back_is_not_reported_then_or_later(repo, seen):
    with pytest.raises(RuntimeError):
        async with get_session(repo.db_url) as session:
            session.add(TeamModel(id="t", name="team", mode="coordinate"))
            await session.flush()
            raise RuntimeError
    assert seen == []
    await repo.create_project("after", root_path="/fixture/after")
    assert seen == [{"projects"}], "the connection carries nothing over"


@pytest.mark.parametrize("statement", [
    "INSERT INTO schema_probe VALUES (1)", "insert or ignore into schema_probe values (2)",
    'REPLACE INTO "schema_probe" VALUES (3)', "UPDATE OR IGNORE schema_probe SET n = 4",
    "\n  DELETE FROM schema_probe WHERE n = 0",
])
async def test_a_write_in_plain_sql_names_its_table(repo, seen, statement):
    async with get_engine(repo.db_url).begin() as con:
        await con.execute(text("CREATE TABLE schema_probe (n INTEGER)"))
        await con.execute(text("INSERT INTO schema_probe VALUES (0)"))
    seen.clear()
    async with get_engine(repo.db_url).begin() as con:
        await con.exec_driver_sql(statement)
    assert seen == [{"schema_probe"}]


async def test_many_rows_in_one_statement_are_a_write(repo, seen):
    async with get_session(repo.db_url) as session:
        await session.execute(insert(PhaseModel), [
            {"id": name, "project_id": "p", "name": name} for name in ("one", "two")])
    assert seen == [{"phases"}]
