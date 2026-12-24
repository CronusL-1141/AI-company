"""Whose a Codex thread is: its session's own, or a sub-agent's.

A hook call says which thread made it and which session that belongs to. When the two differ, only
the host's state database knows what the thread is: a sub-agent the session sent out, or a helper
of the session itself (a review), whose work counts as the session's. The transcript path does not
tell them apart: a review has a transcript of its own, and the path may be missing.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections import OrderedDict
from collections.abc import Iterable
from pathlib import Path
from typing import NamedTuple

from aiteam.api import _codex_state
from aiteam.paths import codex_state_db_path
from aiteam.services.codex_usage_sources import JOURNAL_DIRECTORIES

# How a session of its own was opened. Another word here is one OS does not know how to treat.
_OPENED_AS = frozenset({"cli", "exec", "vscode"})
# A sub-agent may send out its own; far more levels than the host allows.
_MAX_LEVELS = 8


class Thread(NamedTuple):
    """The thread an event is recorded under."""

    id: str
    session_id: str     # its root's
    parent_id: str | None  # who sent it out; None for a session's own thread
    opened_as: str      # "subagent", else how the session was opened
    name: str
    role: str
    transcript: str
    cli_version: str


def home_of(transcript: str) -> Path | None:
    """The Codex home a session log is in, as its path spells it."""
    return next((folder.parent for folder in Path(transcript).parents if folder.name in JOURNAL_DIRECTORIES), None)


class Threads:
    """The threads of this machine's Codex sessions, read once each: what they are does not change."""

    MAX_KEPT = 4096

    def __init__(self) -> None:
        self._known: OrderedDict[tuple[str, str], Thread] = OrderedDict()

    async def owner(self, thread_id: str, session_id: str, homes: Iterable[Path]) -> Thread | None:
        """The thread the work of ``thread_id`` belongs to; None while the state database does not say.

        ``homes``: the Codex homes to look in, first found wins. A thread not found is looked for
        again at its next event, as the host writes its row a moment after opening it.
        """
        key = thread_id, session_id
        found = self._known.get(key) or await asyncio.to_thread(_find, tuple(homes), thread_id, session_id)
        if found is not None:
            self._known[key] = found
            self._known.move_to_end(key)
            while len(self._known) > self.MAX_KEPT:
                self._known.popitem(last=False)
        return found


def _find(homes: tuple[Path, ...], thread_id: str, session_id: str) -> Thread | None:
    for path in dict.fromkeys(map(codex_state_db_path, homes)):
        if found := _codex_state.read_path(path, lambda db: _owner(db, thread_id, session_id)):
            return found
    return None


def _owner(db: sqlite3.Connection, thread_id: str, session_id: str) -> Thread | None:
    row = _row(db, thread_id)
    if row is None:
        return None
    source = _source(row)
    if thread_id != session_id:
        parent = _sent_out_by(source)
        if parent is None:
            return _owner(db, session_id, session_id)
        if not row["name"].strip() or not _reaches(db, parent, session_id):
            return None
        return _thread(row, session_id, parent, "subagent")
    if not isinstance(source, str) or source not in _OPENED_AS:
        return None
    return _thread(row, session_id, None, source)._replace(name="Codex Leader", role="")


def _thread(row: sqlite3.Row, session_id: str, parent: str | None, opened_as: str) -> Thread:
    return Thread(row["id"], session_id, parent, opened_as, row["name"], row["role"], row["transcript"],
                  row["cli_version"])


def _row(db: sqlite3.Connection, thread_id: str) -> sqlite3.Row | None:
    db.row_factory = sqlite3.Row
    # Bounded as the event that carries them is (HookTranslator._codex_observation).
    return db.execute(
        "SELECT id, source, substr(coalesce(agent_nickname, ''), 1, 200) AS name,"
        " substr(coalesce(agent_role, ''), 1, 200) AS role, coalesce(rollout_path, '') AS transcript,"
        " substr(coalesce(cli_version, ''), 1, 100) AS cli_version FROM threads WHERE id = ?", (thread_id,),
    ).fetchone()


def _source(row: sqlite3.Row) -> object:
    """A word for a session's own thread, a structure for one the host opened itself."""
    try:
        return json.loads(row["source"])
    except (ValueError, TypeError):
        return row["source"]


def _sent_out_by(source: object) -> str | None:
    """The thread that sent this one out as a sub-agent, "" when it is not named; None for any other thread."""
    helper = source.get("subagent") if isinstance(source, dict) else None
    spawn = helper.get("thread_spawn") if isinstance(helper, dict) else None
    if not isinstance(spawn, dict):
        return None
    parent = spawn.get("parent_thread_id")
    return parent if isinstance(parent, str) else ""


def _reaches(db: sqlite3.Connection, thread_id: str, session_id: str) -> bool:
    """Whether the threads that sent each other out lead from ``thread_id`` up to the session's own."""
    for _ in range(_MAX_LEVELS):
        if thread_id == session_id:
            return True
        row = _row(db, thread_id)
        above = _sent_out_by(_source(row)) if row is not None else None
        if above is None:
            return False
        thread_id = above
    return False
