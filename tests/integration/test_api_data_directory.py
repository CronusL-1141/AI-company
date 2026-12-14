"""An API and another process reading its SQLite file must keep sharing one WAL."""

import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

from aiteam.paths import DB_NAME

from .sync_cluster import CENTER_HW, CENTER_ID, Node


@pytest.mark.skipif(sys.platform == "win32", reason="uses the POSIX node launcher and process groups")
@pytest.mark.parametrize("explicit", [False, True], ids=["canonical", "configured"])
def test_api_writes_survive_a_second_reader_after_loading_settings(tmp_path: Path, explicit: bool):
    # Given a real API with a live SQLite connection, read configuration on a request thread too.
    node = Node(tmp_path, CENTER_ID, CENTER_HW)
    overrides = {} if explicit else {"AITEAM_DATA_DIR": "", "AITEAM_DB_PATH": ""}
    database = node.db if explicit else node.home / ".aiteam" / DB_NAME
    uri = database.as_uri() + "?mode=rw"
    try:
        node.start(**overrides)
        with node.client() as api:
            assert api.get("/api/settings/wake-config").status_code == 200

            # When a separate reader opens and closes the same file, SQLite must still see the API's lock.
            with closing(sqlite3.connect(uri, uri=True)) as reader:
                assert reader.execute("PRAGMA journal_mode").fetchone() == ("wal",)
                reader.execute("SELECT count(*) FROM projects").fetchone()

            # Then the next committed write is immediately visible from a fresh connection.
            created = api.post("/api/projects", json={"name": "shared", "root_path": str(tmp_path)})
            assert created.status_code == 201, created.text
            project_id = created.json()["data"]["id"]
            with closing(sqlite3.connect(uri, uri=True)) as reader:
                assert reader.execute("SELECT name FROM projects WHERE id = ?", (project_id,)).fetchone() == ("shared",)
    finally:
        node.stop()
