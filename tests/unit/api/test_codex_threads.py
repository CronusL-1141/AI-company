"""Whose a Codex thread is, by the host's own state database."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from aiteam.api import codex_threads
from aiteam.api.codex_threads import Threads, home_of

SESSION, CHILD, GRANDCHILD, REVIEW = (f"01a2a000-0000-7000-8000-{digit * 12}" for digit in "1234")


def _sent_out_by(parent: object) -> dict:
    return {"subagent": {"thread_spawn": {"parent_thread_id": parent, "depth": 1}}}


@pytest.fixture
def home(tmp_path: Path) -> Path:
    folder = tmp_path / "codex"
    folder.mkdir()
    with closing(sqlite3.connect(folder / "state_5.sqlite")) as state, state:
        state.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, source TEXT,"
                      " agent_nickname TEXT, agent_role TEXT, agent_path TEXT, model TEXT, cli_version TEXT)")
    _write(folder, SESSION, "cli")
    return folder


def _write(home: Path, thread: str, source: object, name: str | None = None) -> None:
    text = source if isinstance(source, str) else json.dumps(source)
    with closing(sqlite3.connect(home / "state_5.sqlite")) as state, state:
        state.execute("INSERT OR REPLACE INTO threads VALUES (?,?,?,?,?,?,?,?)",
                      (thread, f"/logs/{thread}.jsonl", text, name, "worker" if name else None, None, "m", "0.180.0"))


async def test_a_session_and_the_sub_agents_it_sent_out(home) -> None:
    _write(home, CHILD, _sent_out_by(SESSION), "Curie")
    _write(home, GRANDCHILD, _sent_out_by(CHILD), "Noether")
    threads = Threads()
    root = await threads.owner(SESSION, SESSION, [home])
    assert (root.id, root.parent_id, root.opened_as, root.name, root.role) == (
        SESSION, None, "cli", "Codex Leader", "")
    assert (root.transcript, root.cli_version) == (f"/logs/{SESSION}.jsonl", "0.180.0")
    child, grandchild = [await threads.owner(thread, SESSION, [home]) for thread in (CHILD, GRANDCHILD)]
    assert (child.id, child.session_id, child.parent_id, child.name) == (CHILD, SESSION, SESSION, "Curie")
    assert (grandchild.session_id, grandchild.parent_id, grandchild.opened_as) == (SESSION, CHILD, "subagent")


@pytest.mark.parametrize("source", ["review", "compact", {"other": "guardian"}], ids=["review", "compact", "other"])
async def test_a_helper_the_host_opened_is_the_sessions(home, source) -> None:
    _write(home, REVIEW, {"subagent": source})
    assert (await Threads().owner(REVIEW, SESSION, [home])).id == SESSION


@pytest.mark.parametrize("source", [
    _sent_out_by(GRANDCHILD), _sent_out_by(CHILD), _sent_out_by(None),
], ids=["parent-has-no-row", "its-own-parent", "names-no-parent"])
async def test_a_sub_agent_that_does_not_lead_up_to_the_session(home, source) -> None:
    _write(home, CHILD, source, "Curie")
    assert await Threads().owner(CHILD, SESSION, [home]) is None


@pytest.mark.parametrize("name", [None, "", "  "], ids=["none", "empty", "blank"])
async def test_a_sub_agent_without_a_name_yet_is_not_known(home, name) -> None:
    _write(home, CHILD, _sent_out_by(SESSION), name)
    assert await Threads().owner(CHILD, SESSION, [home]) is None


async def test_a_session_opened_in_an_unheard_of_way_is_not_known(home) -> None:
    _write(home, SESSION, "mcp")
    assert await Threads().owner(SESSION, SESSION, [home]) is None


async def test_what_is_found_is_read_once_and_what_is_not_is_read_again(home, monkeypatch) -> None:
    reads, find = [], codex_threads._find
    monkeypatch.setattr(codex_threads, "_find", lambda *asked: reads.append(asked[1]) or find(*asked))
    threads = Threads()
    assert await threads.owner(CHILD, SESSION, [home]) is None
    _write(home, CHILD, _sent_out_by(SESSION), "Curie")
    for _ in range(3):
        assert (await threads.owner(CHILD, SESSION, [home])).name == "Curie"
    assert reads == [CHILD, CHILD]
    # Another session's claim on the same thread is a question of its own.
    assert await threads.owner(CHILD, REVIEW, [home]) is None


async def test_the_oldest_threads_are_let_go(home, monkeypatch) -> None:
    monkeypatch.setattr(Threads, "MAX_KEPT", 2)
    threads = Threads()
    for thread in (CHILD, GRANDCHILD):
        _write(home, thread, _sent_out_by(SESSION), "Curie")
    for thread in (CHILD, SESSION, CHILD, GRANDCHILD):
        await threads.owner(thread, SESSION, [home])
    assert [thread for thread, _session in threads._known] == [CHILD, GRANDCHILD]


async def test_every_home_is_looked_in_and_none_is_made(home, tmp_path, caplog) -> None:
    absent = tmp_path / "absent"
    assert (await Threads().owner(SESSION, SESSION, [absent, home])).id == SESSION
    assert await Threads().owner(SESSION, SESSION, [absent]) is None
    assert not absent.exists() and not caplog.records


@pytest.mark.parametrize(("log", "found"), [
    ("/u/.codex/sessions/2026/12/21/rollout-x.jsonl", Path("/u/.codex")),
    ("/u/.codex/archived_sessions/rollout-x.jsonl", Path("/u/.codex")),
    ("/u/elsewhere/rollout-x.jsonl", None), ("", None),
], ids=["live", "archived", "elsewhere", "none"])
def test_the_home_a_session_log_is_in(log, found) -> None:
    assert home_of(log) == found
