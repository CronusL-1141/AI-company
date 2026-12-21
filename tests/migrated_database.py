"""A migrated database for each test that needs one: a copy of a template built once per process.

Building a database from nothing (``init_db``: every table, index and trigger, the column
migrations) takes a quarter to a third of a second; on a database it has migrated already it
only checks them, in a twentieth. So the first test of a process (an xdist worker) that asks
builds the template, with ``init_db`` as production runs it, and every test gets a copy:

* ``migrated_db_url``: the URL of a copy for the test alone, removed after it;
* ``migrated_db(path)``: a copy at ``path`` (a test whose code under test finds its database
  at a fixed place), returning its URL.

A test still runs ``init_db`` on its copy, as each start of the service does on the database
it finds; a test of building a database from nothing builds its own. tests/conftest.py
registers this plugin.
"""

from __future__ import annotations

import asyncio
import shutil
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from aiteam.database_path import sqlite_url
from aiteam.storage.connection import get_engine, init_db


def _build(path: Path) -> None:
    """``init_db`` on an empty file, on a loop of its own: the test's loop may be running."""

    async def build() -> None:
        url = sqlite_url(path)
        await init_db(url)
        await get_engine(url).dispose()
        # The last connection to close moves the write-ahead log into the file: a copy of
        # the file alone is then the whole database.
        if path.with_name(path.name + "-wal").exists():
            raise RuntimeError(f"{path} kept a write-ahead log after its last connection closed")

    failure: list[BaseException] = []

    def run() -> None:
        try:
            asyncio.run(build())
        except BaseException as error:  # noqa: BLE001 - raised again in the caller's thread
            failure.append(error)

    builder = threading.Thread(target=run, name="migrated-database-template")
    builder.start()
    builder.join()
    if failure:
        raise failure[0]


@pytest.fixture(scope="session")
def migrated_template(tmp_path_factory) -> Path:
    """The database ``init_db`` builds from nothing, built once in this process."""
    path = tmp_path_factory.mktemp("migrated-template") / "template.db"
    _build(path)
    return path


@pytest.fixture()
def migrated_db(migrated_template) -> Callable[[Path | str], str]:
    """Copy the template to a path; returns its URL."""

    def copy(path: Path | str) -> str:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(migrated_template, path)
        return sqlite_url(Path(path))

    return copy


@pytest.fixture()
def migrated_db_url(migrated_db, tmp_path_factory) -> Iterator[str]:
    """The URL of this test's own copy of the template.

    It takes the place of an in-memory database, which leaves nothing behind: it lies outside
    the test's own folder (``tmp_path`` holds only what the test and its code wrote), and it
    is removed after the test rather than kept with the run's files (1.6 MB, thousands a run).
    """
    path = tmp_path_factory.mktemp("migrated") / "migrated.db"
    yield migrated_db(path)
    for file in (path, path.with_name(path.name + "-wal"), path.with_name(path.name + "-shm")):
        try:
            file.unlink(missing_ok=True)
        except PermissionError:  # Windows, a connection the test left open: pytest's cleanup takes it
            pass
