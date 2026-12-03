"""The session record behind the start: generations, keys, owed starts and the dispatch hint.

Review findings C3-C5, C9-C11 of docs/session-brief-slim-design.md §9, carried
into the record of §10.3: a writer of an older context generation gives up, two
config folders sharing one data directory never share a record or an owed start,
an owed brief survives an output that never reached the host, hooks never create
the data directory, and the dispatch hint is claimed once per context. Real hook
scripts in subprocesses (plugin/hooks), plus the record API in process (the
user_notice copy the hooks load). A half-updated install (new entries on the
last release's support modules) no longer exists: the installer switches whole
version folders (task a5d5709a).
"""

from __future__ import annotations

import json
import re
import sys
import threading
from pathlib import Path

import pytest

from ._notice_fakes import FakeApi, owed_starts
from .test_session_brief_slim import (
    PROJECT,
    READY,
    Wall,
    _assert_whole_brief,
    _brief,
    _closed_stdout,
    _context,
    _dispatch,
    _env,
    _pre_compact,
    _prompt,
    _record,
    _start,
)


@pytest.fixture()
def home(tmp_path) -> Path:
    path = tmp_path / "home"
    (path / ".claude").mkdir(parents=True)
    return path


@pytest.fixture()
def wall(home):
    with FakeApi() as api:
        yield Wall(api, home)


def _brought_whole(notice, opening):
    """What the start that began with ``opening`` writes once its whole brief went out."""
    fetched = notice.Fetched.of("", start_source="startup", located=notice.FETCHED, memories=notice.FETCHED,
                                memory_lines=["  [约束/护栏] x", ""], project=PROJECT)
    plan = notice.decide("cc", "startup", opening, fetched, gen_same=True)
    assert plan.send == notice.WHOLE
    return notice.settle("cc", "startup", opening, fetched, plan, delivered=True)


# Generations and keys ------------------------------------------------------------
def test_a_writer_of_an_older_generation_gives_up():
    """C4: a start whose context was replaced (a /clear meanwhile) must not record its brief."""
    notice = sys.modules["user_notice"]
    first = notice.begin_start("cc", "g", "startup")
    notice.begin_start("cc", "g", "clear")
    assert notice.finish("cc", "g", _brought_whole(notice, first))
    record = notice._read_record("cc", "g")
    assert (record.gen, record.project, record.memories) == (first.record.gen + 1, None, None)


def _between_read_and_write(monkeypatch, then, *, every: bool = False) -> None:
    """Run ``then`` when a record write has read the record and is writing it (once, or every time)."""
    original = Path.write_text
    state = {"fired": False, "busy": False}

    def write_text(self, *args, **kwargs):
        if self.parent.name == "brief-state" and not state["busy"] and (every or not state["fired"]):
            state.update(fired=True, busy=True)
            try:
                then()
            finally:
                state["busy"] = False
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", write_text)


def test_a_write_that_read_before_a_new_context_opened_gives_way(monkeypatch):
    """Invariant two (docs/user-notice-design.md §17.8): an older generation never overwrites a newer one.

    The new context opens between the write's read and its rename: compare-and-swap
    sees the record change, reads it again and finds the generation moved on.
    """
    notice = sys.modules["user_notice"]
    first = notice.begin_start("cc", "cas", "startup")
    _between_read_and_write(monkeypatch, lambda: notice.begin_start("cc", "cas", "clear"))
    notice.finish("cc", "cas", _brought_whole(notice, first))
    record = notice._read_record("cc", "cas")
    assert (record.gen, record.project, record.memories) == (first.record.gen + 1, None, None)
    assert notice.context_gen("cc", "cas").startswith(f"{first.record.gen + 1}:")


def test_two_contexts_opened_at_once_are_two_generations(monkeypatch):
    """Each opening counts from the record it ends up writing over: none is lost to the other."""
    notice = sys.modules["user_notice"]
    notice.begin_start("cc", "two", "startup")
    _between_read_and_write(monkeypatch, lambda: notice.begin_start("cc", "two", "clear"))
    notice.begin_start("cc", "two", "clear")
    assert notice._read_record("cc", "two").gen == 3


def test_a_writer_that_keeps_losing_gives_up_after_five_tries(monkeypatch, capsys):
    """Never a blind write: after five changed reads the writer leaves the record to the others."""
    notice = sys.modules["user_notice"]
    notice.begin_start("cc", "busy", "startup")
    _between_read_and_write(monkeypatch, lambda: notice.begin_start("cc", "busy", "clear"), every=True)
    notice.begin_start("cc", "busy", "clear")
    assert notice._read_record("cc", "busy").gen == 1 + 5, "five racing openings, none of its own"
    assert "session record not written" in capsys.readouterr().err


def test_every_ledger_request_carries_the_context_it_is_asked_from(home, wall):
    """Contract C3 (docs/user-notice-design.md §17.8): real hooks, one session, four contexts.

    A new context (startup, clear, compaction) brings a new generation; a resume and
    the prompts inside a context carry the one they are in. Old records without an
    opening time still give their generation.
    """
    _start(home, wall, "startup")
    _prompt(home, wall)
    _start(home, wall, "clear")
    _prompt(home, wall)
    _start(home, wall, "resume")
    _pre_compact(home, wall)
    _start(home, wall, "compact")
    _prompt(home, wall)
    sent = [(body["event"], body.get("source", ""), body["context_gen"]) for body in wall.api.pending_bodies()]
    assert [event for event, _, _ in sent] == ["SessionStart", "UserPromptSubmit"] * 2 + ["SessionStart"] * 2 + [
        "UserPromptSubmit"]
    gens = [gen for _, _, gen in sent]
    assert all(re.fullmatch(r"\d+:\d{13}", gen) for gen in gens), gens
    assert gens[0] == gens[1] and gens[2] == gens[3] == gens[4] and gens[5] == gens[6]
    assert len({gens[0], gens[2], gens[5]}) == 3, "each new context its own generation"
    record = _record(home)
    assert gens[6] == f"{record['gen']}:{int(record['at'] * 1000)}", "what is on disk was sent"


def test_a_context_keeps_its_key_through_every_write_within_it():
    """``at`` is when the generation opened (session-context ``context.at``); writes within it keep it."""
    notice = sys.modules["user_notice"]
    assert notice.context_gen("cc", "fresh") == "", "no record: no generation"
    first = notice.begin_start("cc", "fresh", "startup")
    opened = notice.context_gen("cc", "fresh")
    assert re.fullmatch(r"1:\d{13}", opened)
    notice.finish("cc", "fresh", _brought_whole(notice, first))
    notice.finish("cc", "fresh", lambda record: record._replace(ledger_misses=1))
    assert notice.context_gen("cc", "fresh") == opened, "a write within the context keeps its opening time"
    notice.begin_start("cc", "fresh", "clear")
    moved = notice.context_gen("cc", "fresh")
    assert moved.startswith("2:") and moved != opened
    record = json.loads(notice._brief_path("cc", "fresh").read_text(encoding="utf-8"))
    assert set(record) == {"v", "session_id", "gen", "at", "project", "memories", "recheck", "start",
                           "compacting", "misses", "hold_until", "busy"}
    assert moved == f"2:{int(record['at'] * 1000)}"


def test_two_config_folders_never_share_a_record_or_an_owed_start(home, wall, tmp_path):
    """C5: one data directory, two config folders, the same session id (a copied transcript)."""
    other = tmp_path / "other-config"
    other.mkdir()
    _start(home, wall, "startup")
    _start(home, wall, "startup", CLAUDE_CONFIG_DIR=str(other))
    wall.memories[0] = {"kind": "constraint", "content": "NEWER-IN-A"}
    assert "NEWER-IN-A" in _brief(home, wall, "resume")
    assert "NEWER-IN-A" in _brief(home, wall, "resume", CLAUDE_CONFIG_DIR=str(other)), (
        "folder B's context has never had it")
    assert _record(home)["gen"] and _record(home, config=other)["gen"]
    _start(home, None, "resume", CLAUDE_CONFIG_DIR=str(other))  # B's resume is owed
    assert READY not in _context(_prompt(home, wall)), "A's prompt does not settle B's owed start"
    assert _context(_prompt(home, wall, CLAUDE_CONFIG_DIR=str(other))).startswith(READY)


# Owed starts ----------------------------------------------------------------------
def test_a_brief_whose_output_never_reached_the_host_stays_owed(home, wall):
    """Nothing of the brief is recorded until it is out; the start's notices the ledger gives again (§17.8 C1)."""
    _start(home, None, "startup")
    assert len(owed_starts(home)) == 1
    payload = {"session_id": "s1", "cwd": str(home), "prompt": "hi", "hook_event_name": "UserPromptSubmit"}
    _closed_stdout("channel_unread.py", payload, _env(home, wall), "leader-cc", cwd=home)
    assert (_record(home)["project"], _record(home)["memories"]) == (None, None), "not recorded: not out"
    _assert_whole_brief(_context(_prompt(home, wall)), wall)
    assert not owed_starts(home)


def test_hooks_never_create_the_data_directory(home, wall, tmp_path):
    """C11: a data directory named by AITEAM_DATA_DIR that does not exist stays absent."""
    absent = tmp_path / "absent-data"
    env = {"AITEAM_DATA_DIR": str(absent)}
    _start(home, wall, "startup", **env)
    _start(home, None, "resume", **env)
    _prompt(home, wall, **env)
    _dispatch(home, wall, env=_env(home, wall, **env))
    assert not absent.exists()


# The record API the hooks share (the user_notice copy the hook processes load) ---------------
def test_the_dispatch_hint_is_claimed_exactly_once_under_contention():
    """40 contexts, 48 claimers each: one marker per context (a check-then-create claim fails this)."""
    notice = sys.modules["user_notice"]
    for _context_round in range(40):
        opening = notice.begin_start("cc", "busy", "clear")
        notice.finish("cc", "busy", _brought_whole(notice, opening))
        barrier = threading.Barrier(48)
        won: list = []

        def claim() -> None:
            barrier.wait()
            won.append(notice.claim_dispatch_hint("cc", "busy"))

        threads = [threading.Thread(target=claim) for _ in range(48)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert sum(marker is not None for marker in won) == 1 and len(won) == 48
    assert notice.claim_dispatch_hint("cc", "busy") is None, "claimed for this context"


def test_an_unregistered_directory_never_owes_the_dispatch_hint():
    notice = sys.modules["user_notice"]
    opening = notice.begin_start("cc", "loose", "startup")
    notice.finish("cc", "loose", lambda record: record._replace(project=""))
    assert notice._read_record("cc", "loose").project == ""
    assert notice.claim_dispatch_hint("cc", "loose") is None
    assert opening.record.gen == 1
