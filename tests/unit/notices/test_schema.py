"""Notice tables: every non-key ORM column is migratable and the unit index is re-asserted (§17.10)."""

from __future__ import annotations

import sqlite3

import pytest

from aiteam.storage.connection import COLUMNS_TO_ENSURE, _sqlite_migrate
from aiteam.storage.models import NoticeDeliveryModel, NoticeModel

UNIT_INDEX = "uq_notice_deliveries_unit"
OLD_INDEX = "uq_notice_deliveries_claim"


@pytest.mark.parametrize("model", [NoticeModel, NoticeDeliveryModel], ids=["notices", "notice_deliveries"])
def test_every_non_key_column_is_registered(model):
    table = model.__table__
    registered = {column for name, column, _ in COLUMNS_TO_ENSURE if name == table.name}
    expected = {column.name for column in table.columns if not column.primary_key}
    assert expected == registered


def test_migration_repairs_an_early_shape_of_the_tables(tmp_path):
    path = str(tmp_path / "old.db")
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE notices (key VARCHAR(512) PRIMARY KEY, catalog_id VARCHAR(64) NOT NULL)")
    con.execute("CREATE TABLE notice_deliveries (id VARCHAR(36) PRIMARY KEY, key VARCHAR(512) NOT NULL, "
                "host VARCHAR(16) NOT NULL, session_id VARCHAR(256) NOT NULL)")
    con.execute("INSERT INTO notices (key, catalog_id) VALUES ('api_down', 'api_down')")
    con.commit()
    con.close()

    _sqlite_migrate(path)

    con = sqlite3.connect(path)
    try:
        columns = {row[1] for row in con.execute("PRAGMA table_info(notices)")}
        assert {"status", "first_seen_at", "last_seen_at", "params"} <= columns
        assert con.execute("SELECT status FROM notices").fetchone() == ("active",)
        indexes = {row[1]: row[2] for row in con.execute("PRAGMA index_list(notice_deliveries)")}
        assert indexes.get(UNIT_INDEX) == 1 and OLD_INDEX not in indexes
        con.execute("INSERT INTO notice_deliveries (id, key, host, session_id) VALUES ('a', 'k', 'cc', 's')")
        with pytest.raises(sqlite3.IntegrityError):
            con.execute("INSERT INTO notice_deliveries (id, key, host, session_id) VALUES ('b', 'k', 'cc', 's')")
    finally:
        con.close()


def test_duplicate_rows_are_kept_and_the_index_skipped(tmp_path):
    path = str(tmp_path / "dup.db")
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE notice_deliveries (id VARCHAR(36) PRIMARY KEY, key VARCHAR(512) NOT NULL, "
                "host VARCHAR(16) NOT NULL, session_id VARCHAR(256) NOT NULL)")
    con.executemany("INSERT INTO notice_deliveries (id, key, host, session_id) VALUES (?, 'k', 'cc', 's')",
                    [("a",), ("b",)])
    con.commit()
    con.close()
    _sqlite_migrate(path)  # must not raise, must not delete observation rows
    con = sqlite3.connect(path)
    try:
        assert con.execute("SELECT COUNT(*) FROM notice_deliveries").fetchone() == (2,)
    finally:
        con.close()


# The shape the delivery table had before the context generation (master 78882565):
# three-column identity under the old index name, one row already delivered.
_PRE_CONTEXT_SHAPE = (
    "CREATE TABLE notice_deliveries (id VARCHAR(36) NOT NULL, key VARCHAR(512) NOT NULL, "
    "host VARCHAR(16) NOT NULL, session_id VARCHAR(256) NOT NULL, event VARCHAR(64) NOT NULL, "
    "channel_reliable BOOLEAN NOT NULL, language VARCHAR(8) NOT NULL, claimed_at DATETIME NOT NULL, "
    "emitted_at DATETIME, confirmed_at DATETIME, refired_at DATETIME, lost_at DATETIME, PRIMARY KEY (id))",
    "CREATE UNIQUE INDEX uq_notice_deliveries_claim ON notice_deliveries (key, host, session_id)",
    "CREATE INDEX ix_notice_deliveries_session ON notice_deliveries (host, session_id)",
    "INSERT INTO notice_deliveries VALUES ('old', 'decisions_pending:x', 'cc', 's1', 'SessionStart:startup', 1, "
    "'en', '2026-11-01 00:00:00.000000', '2026-11-01 00:00:01.000000', '2026-11-01 00:00:01.000000', NULL, NULL)",
)


def _pre_context_db(path: str) -> None:
    con = sqlite3.connect(path)
    for statement in _PRE_CONTEXT_SHAPE:
        con.execute(statement)
    con.commit()
    con.close()


def test_upgrade_adds_the_generation_and_swaps_the_identity_index(tmp_path):
    path = str(tmp_path / "pre.db")
    _pre_context_db(path)
    for _ in range(2):  # every start runs it again: idempotent, and the old index stays gone
        _sqlite_migrate(path)
    con = sqlite3.connect(path)
    try:
        assert con.execute("SELECT context_gen FROM notice_deliveries WHERE id = 'old'").fetchone() == ("",)
        indexes = {row[1]: row[2] for row in con.execute("PRAGMA index_list(notice_deliveries)")}
        assert indexes.get(UNIT_INDEX) == 1 and OLD_INDEX not in indexes
        columns = [row[2] for row in con.execute(f"PRAGMA index_info({UNIT_INDEX})")]
        assert columns == ["key", "host", "session_id", "context_gen"]
        # A second context of the same session gets its own row; the same context does not.
        insert = ("INSERT INTO notice_deliveries (id, key, host, session_id, event, channel_reliable, language, "
                  "claimed_at, context_gen) VALUES (?, 'decisions_pending:x', 'cc', 's1', 'SessionStart:clear', 0, "
                  "'en', '2026-11-02 00:00:00.000000', ?)")
        con.execute(insert, ("new", "2:1764400000000"))
        with pytest.raises(sqlite3.IntegrityError):
            con.execute(insert, ("again", "2:1764400000000"))
    finally:
        con.close()


async def test_an_upgraded_database_serves_a_second_context(tmp_path):
    """Across the persistence boundary: upgrade an old file, then the ledger says E08 again after /clear."""
    from aiteam.services.notices import ledger
    from aiteam.storage.connection import close_db
    from aiteam.storage.repository import StorageRepository

    from .conftest import StubDetector, finding, request

    path = tmp_path / "pre.db"
    _pre_context_db(str(path))
    repo = StorageRepository(db_url=f"sqlite+aiosqlite:///{path}")
    await repo.init_db()
    try:
        stub = StubDetector("d", ["decisions_pending"], [finding("decisions_pending", "x", n=1, title="t")])
        start = await ledger.pending(repo, request(context_gen="1:100"), registry=[stub])
        assert "waiting for you" in start.user_text
        cleared = await ledger.pending(
            repo, request(source="clear", context_gen="2:200", emitted=start.delivery_ids), registry=[stub])
        assert "waiting for you" in cleared.user_text
    finally:
        await close_db()
    con = sqlite3.connect(str(path))
    try:
        gens = sorted(row[0] for row in con.execute("SELECT context_gen FROM notice_deliveries"))
    finally:
        con.close()
    assert gens == ["", "1:100", "2:200"]


# The give statement of the code before the context generation (master 78882565) names
# every column but context_gen. Rolled back onto a database the new code built or
# upgraded, it must still land: INSERT OR IGNORE also ignores a NOT NULL failure, and
# the old ledger then reads "another hook won" and says nothing at all (§17.10).
_PRE_CONTEXT_GIVE = (
    "INSERT OR IGNORE INTO notice_deliveries (id, key, host, session_id, event, channel_reliable, language, "
    "claimed_at) SELECT 'old-code', 'decisions_pending:x', 'cc', 's9', 'SessionStart:startup', 1, 'en', "
    "'2026-11-30 00:00:00.000000'"
)


@pytest.mark.parametrize("built", ["created", "upgraded"])
async def test_the_code_before_it_still_gives_on_a_database_this_code_built(tmp_path, built):
    from aiteam.storage.connection import close_db
    from aiteam.storage.repository import StorageRepository

    path = tmp_path / f"{built}.db"
    if built == "upgraded":
        _pre_context_db(str(path))
    await StorageRepository(db_url=f"sqlite+aiosqlite:///{path}").init_db()
    await close_db()
    con = sqlite3.connect(str(path))
    try:
        assert con.execute(_PRE_CONTEXT_GIVE).rowcount == 1
        con.commit()
        assert con.execute("SELECT context_gen FROM notice_deliveries WHERE id = 'old-code'").fetchone() == ("",)
    finally:
        con.close()
