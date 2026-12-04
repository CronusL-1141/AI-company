"""The session record of user_notice: decide, settle and the writes (docs/session-brief-slim-design.md §10.3).

The record says what reached the current context; what a start still owes follows
from it. ``decide`` (what an output sends, which local lines it claims) and
``settle`` (how the record changes once the output is written or not) are pure:
they are enumerated here over their inputs, and every combination is held to the
invariants of §10.3.4 and §10.3.5. The writes are checked by reading the file back.
"""

from __future__ import annotations

import errno
import http.client
import importlib.machinery
import importlib.util
import itertools
import json
import os
import random
import socket
import subprocess
import sys
import urllib.error
from pathlib import Path

import pytest

from aiteam.services.notices.catalog import CATALOG_ENTRIES

ROOT = Path(__file__).resolve().parents[3]
V1171 = ROOT / "tests" / "fixtures" / "hooks" / "user_notice-1.17.1.py.txt"
SOURCES = ("startup", "resume", "clear", "compact", "fork")
T0 = 1_800_000_000.0


@pytest.fixture()
def un():
    return sys.modules["user_notice"]


def _stored(un, host: str, session_id: str) -> dict:
    return json.loads(un._brief_path(host, session_id).read_text(encoding="utf-8"))


def _v1171(un):
    """The v1.17.1 notice module, on the same data directory, for its real mark_start_owed."""
    loader = importlib.machinery.SourceFileLoader("user_notice_v1171", str(V1171))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    module.STATE_DIR_OVERRIDE = un.STATE_DIR_OVERRIDE
    return module


# Source ranks against the catalog (§10.3.4) ---------------------------------------------------
def test_source_ranks_cover_every_start_and_match_the_catalog(un):
    """A start's notices include those of every source ranked at or below it.

    So an entry shown on one source must be shown on every source of the same or a
    higher rank: else clearing an owed start on a higher-ranked fetch drops it.
    """
    assert set(un.SOURCE_RANK) == set(SOURCES)
    assert un.NEW_CONTEXT_SOURCES == frozenset(SOURCES) - {"resume"}
    limited = [entry for entry in CATALOG_ENTRIES if entry.start_sources is not None]
    assert limited, "the catalog has entries shown on some sources only"
    for entry in limited:
        assert entry.start_sources <= set(SOURCES), entry.id
        for shown in entry.start_sources:
            for other in SOURCES:
                if un.SOURCE_RANK[other] >= un.SOURCE_RANK[shown]:
                    assert other in entry.start_sources, (entry.id, shown, other)


# Request results (§10.3.3) -------------------------------------------------------------------
@pytest.mark.parametrize(("exc", "reason"), [
    (ConnectionRefusedError(), "unreachable"),
    (urllib.error.URLError(ConnectionRefusedError()), "unreachable"),
    (urllib.error.URLError(socket.gaierror()), "unreachable"),
    (urllib.error.URLError(OSError(errno.EHOSTUNREACH, "no route")), "unreachable"),
    (ConnectionResetError(), "reset"),
    (urllib.error.URLError(ConnectionResetError()), "reset"),
    (http.client.RemoteDisconnected("closed"), "reset"),
    (TimeoutError(), "timeout"),
    (urllib.error.URLError(TimeoutError()), "timeout"),
    (urllib.error.HTTPError("u", 404, "nf", None, None), "unsupported"),
    (urllib.error.HTTPError("u", 405, "na", None, None), "unsupported"),
    (urllib.error.HTTPError("u", 503, "down", None, None), "error"),
    (ValueError("not json"), "error"),
], ids=lambda value: type(value).__name__ if isinstance(value, BaseException) else value)
def test_a_reset_is_an_error_never_a_refusal(un, exc, reason):
    assert un.failure_reason(exc) == reason


def test_results_of_a_request(un):
    assert un.outcome("") == un.FETCHED
    assert un.outcome("unreachable") == un.REFUSED
    for reason in ("timeout", "reset", "error", "unsupported"):
        assert un.outcome(reason) == un.ERROR
    assert un.outcome("unsupported", not_found_ok=True) == un.FETCHED  # a ledger, or memories once placed
    assert un.outcome("timeout", not_found_ok=True) == un.ERROR
    assert un.brief_result(un.NOT_TRIED, un.NOT_TRIED) == un.NOT_TRIED
    assert un.brief_result(un.FETCHED, un.FETCHED) == un.FETCHED
    assert un.brief_result(un.FETCHED, un.ERROR) == un.ERROR
    assert un.brief_result(un.ERROR, un.NOT_TRIED) == un.ERROR
    assert un.brief_result(un.REFUSED, un.NOT_TRIED) == un.REFUSED
    assert un.brief_result(un.FETCHED, un.REFUSED) == un.REFUSED


# decide and settle over their inputs (§10.3.9) ------------------------------------------------
_RECORDS = {
    "none": lambda un: un.Record(False, 3),
    "no_head": lambda un: un.Record(True, 3, T0 - 100),
    "no_memories": lambda un: un.Record(True, 3, T0 - 100, project="p1"),
    "recheck": lambda un: un.Record(True, 3, T0 - 100, project="p1", memories="m-old", recheck=True),
    "full": lambda un: un.Record(True, 3, T0 - 100, project="p1", memories="m-old"),
}
_STARTS = {
    "none": None,
    "startup_starting": {"source": "startup", "at": T0 - 5, "starting": True},
    "clear": {"source": "clear", "at": T0 - 5, "starting": False},
    "resume_late": {"source": "resume", "at": T0 + 5, "starting": False},
}
_HOLDS = {"none": None, "active": T0 + 60, "past": T0 - 1}
_RESULTS = ("fetched", "error", "refused", "not_tried")
# R and M: M is asked only after R answered.
_BRIEF_PAIRS = [(r, "not_tried") for r in ("error", "refused", "not_tried")] + [("fetched", m) for m in _RESULTS]
_DIMENSIONS = {
    "host": ("cc", "codex"),
    "event": (*SOURCES, "prompt"),
    "record": tuple(_RECORDS),
    "start": tuple(_STARTS),
    "owner": (True, False),
    "ledger_misses": (0, 1),
    "brief_misses": (0, 1),
    "hold": tuple(_HOLDS),
    "ledger": _RESULTS,
    "brief_pair": tuple(range(len(_BRIEF_PAIRS))),
    "project": ("p1", "p2"),
    "memories": ("m-old", "m-new"),
    "gen_same": (True, False),
    "output": ("written", "empty", "failed"),
    "ledger_lines": (False, True),
}
_SAMPLES = 30_000


def _combinations():
    """A fixed sample of the full product (mixed-radix decoding), so every dimension is covered evenly."""
    names = list(_DIMENSIONS)
    sizes = [len(_DIMENSIONS[name]) for name in names]
    total = 1
    for size in sizes:
        total *= size
    for index in random.Random(96).sample(range(total), _SAMPLES):
        combo = {}
        for name, size in zip(reversed(names), reversed(sizes), strict=True):
            index, digit = divmod(index, size)
            combo[name] = _DIMENSIONS[name][digit]
        yield combo


def _scene(un, c: dict):
    """The opening, results and record at write time that one combination stands for."""
    prompt = c["event"] == un.PROMPT
    held = _RECORDS[c["record"]](un)._replace(
        start=_STARTS[c["start"]], ledger_misses=c["ledger_misses"], brief_misses=c["brief_misses"],
        hold_until=_HOLDS[c["hold"]] if c["record"] != "none" else None,
    )
    if prompt:
        record = held if held.usable else un._opened(held, T0)
        fresh = not held.usable
        owner = c["owner"]
        if owner:
            record = record._replace(busy={"by": "me", "at": T0})
    else:
        fresh = c["event"] in un.NEW_CONTEXT_SOURCES or not held.usable
        record = un._opened(held, T0) if fresh else held
        record = record._replace(start=un._merged_start(record.start, c["event"], T0,
                                                        c["event"] in un.STARTING_SOURCES),
                                 busy={"by": "me", "at": T0})
        owner = True
    opening = un.Opening(record, T0, "me", owner, fresh, True)
    located, memories = _BRIEF_PAIRS[c["brief_pair"]]
    if prompt and not (owner and un.owes_brief(c["host"], record, T0, prompt=True)):
        located = memories = un.NOT_TRIED  # nothing asked for B
    ledger_start = ""
    if c["ledger"] != un.NOT_TRIED:
        ledger_start = c["event"] if not prompt else (record.start["source"] if owner and record.start else "")
    fetched = un.Fetched(
        ledger=c["ledger"], ledger_start=ledger_start, brief=un.brief_result(located, memories),
        project=(c["project"] if located == un.FETCHED else None) if c["host"] == "cc" else None,
        memories=c["memories"] if memories == un.FETCHED else None,
        ledger_lines=c["ledger_lines"] and c["ledger"] == un.FETCHED,
        located=located == un.FETCHED,
    )
    current = record if c["gen_same"] else un._opened(record, T0 + 1)
    return opening, fetched, current


def test_decide_and_settle_hold_the_invariants_over_their_inputs(un):
    checked = 0
    for c in _combinations():
        opening, fetched, current = _scene(un, c)
        host, event = c["host"], c["event"]
        prompt = event == un.PROMPT
        record = opening.record
        plan = un.decide(host, event, opening, fetched, gen_same=c["gen_same"])
        delivered = c["output"] != "failed"
        change = un.settle(host, event, opening, fetched, plan, delivered=delivered, now=T0 + 2)
        after = change(current) or current
        where = f"{c} {plan}"
        owed_here = not prompt or (opening.owner and un.owes_brief(host, record, T0, prompt=True))

        # What goes out of B.
        if plan.send:
            assert owed_here and c["gen_same"], where
            assert not prompt or fetched.brief == un.FETCHED, where  # a prompt sends B only complete
            if host == "codex":
                assert fetched.memories is not None, where
            if prompt and host == "codex":
                assert plan.send in (un.MISSING, un.CHANGED), where
        if plan.send == un.CHANGED:
            assert record.memories is not None and fetched.memories != record.memories, where
        if prompt and owed_here and c["gen_same"] and fetched.brief == un.FETCHED:
            if host == "cc" and record.project is None:
                assert plan.send == un.WHOLE, where
            elif record.memories is None:
                assert plan.send == un.MISSING, where
        # Not delivered, or another context by now: nothing of B is recorded.
        if not delivered or after.gen != record.gen or not current.usable or current.gen != record.gen:
            assert (after.project, after.memories) == (current.project, current.memories), where
        elif plan.send and owed_here:
            assert after.memories == fetched.memories, where
            if host == "cc" and plan.send == un.WHOLE:
                assert after.project == fetched.project, where
        # N clears only on a fetch as SessionStart of enough rank, of a start no later than T0.
        if record.start is not None and current.start == record.start and after.start is None:
            assert fetched.ledger == un.FETCHED and fetched.ledger_start, where
            assert un.SOURCE_RANK[fetched.ledger_start] >= un.SOURCE_RANK[record.start["source"]], where
            assert record.start["at"] <= T0, where
        # Counts: a start never adds; a refusal or nothing tried never moves them.
        if not prompt:
            assert after.ledger_misses <= current.ledger_misses, where
            assert after.brief_misses <= current.brief_misses, where
        if fetched.ledger in (un.REFUSED, un.NOT_TRIED):
            assert after.ledger_misses == current.ledger_misses, where
        if fetched.brief in (un.REFUSED, un.NOT_TRIED):
            assert (after.brief_misses, after.hold_until) == (current.brief_misses, current.hold_until), where
        if prompt and fetched.brief == un.ERROR:
            assert after.brief_misses == current.brief_misses + 1, where
            if after.brief_misses >= 2:
                assert after.hold_until == T0 + 2 + un.BRIEF_HOLD_S, where
        # Local lines only under their conditions, in order; Codex: none over the ledger's line (its one
        # line per output goes to the first not said yet, claimed at render: test_channel_unread_codex.py).
        lines = list(plan.lines)
        e34 = prompt and fetched.ledger == un.ERROR and record.ledger_misses + 1 >= 2
        brief_misses = record.brief_misses + (fetched.brief == un.ERROR)
        e35 = (prompt and fetched.ledger != un.REFUSED and owed_here and fetched.brief != un.FETCHED
               and brief_misses >= 2)
        expected = [entry for entry, due in (("notices_delayed", e34), ("context_delayed", e35)) if due]
        if host == "codex":
            expected = [] if fetched.ledger_lines else expected
        assert lines == expected, where
        # The busy marker of this hook is always given back.
        assert after.busy is None or after.busy["by"] != "me", where
        checked += 1
    assert checked == _SAMPLES


def test_what_a_start_sends(un):
    fetched = un.Fetched(ledger=un.FETCHED, ledger_start="resume", brief=un.FETCHED, project="p1", memories="m-old",
                         located=True)
    held = un.Record(True, 3, T0 - 100, project="p1", memories="m-old")
    resume = un.Opening(held, T0, "me", True, False, True)
    assert un.decide("cc", "resume", resume, fetched).send == ""  # nothing changed
    assert un.decide("cc", "resume", resume, fetched._replace(memories="m-new")).send == un.CHANGED
    assert un.decide("cc", "resume", resume, fetched._replace(project="p2")).send == un.WHOLE
    assert un.decide("codex", "resume", resume, fetched._replace(memories="m-new")).send == un.CHANGED
    fresh = un.Opening(un._opened(held, T0), T0, "me", True, True, True)
    assert un.decide("cc", "compact", fresh, fetched).send == un.WHOLE
    assert un.decide("codex", "compact", fresh, fetched).send == un.WHOLE
    assert un.decide("codex", "compact", fresh, fetched._replace(memories=None, brief=un.ERROR)).send == ""
    # A start sends what it has: the head without the memories it could not fetch.
    assert un.decide("cc", "startup", fresh, fetched._replace(memories=None, brief=un.ERROR)).send == un.WHOLE


def test_a_prompt_that_brings_the_start_and_nothing_new_says_so(un):
    held = un.Record(True, 3, T0 - 100, project="p1", memories="m-old",
                     start={"source": "resume", "at": T0 - 5, "starting": True})
    opening = un.Opening(held._replace(busy={"by": "me", "at": T0}), T0, "me", True, False, True)
    fetched = un.Fetched(ledger=un.FETCHED, ledger_start="resume")
    plan = un.decide("cc", un.PROMPT, opening, fetched)
    assert plan.send == "" and plan.nothing_new
    after = un.settle("cc", un.PROMPT, opening, fetched, plan, delivered=True, now=T0)(opening.record)
    assert after.start is None and after.busy is None


# Writes, read back from the file -------------------------------------------------------------
def test_a_new_context_opens_a_generation_and_owes_its_start(un):
    first = un.begin_start("cc", "s1", "startup")
    stored = _stored(un, "cc", "s1")
    assert stored["v"] == 2 and stored["gen"] == first.record.gen == 1
    assert stored["start"]["source"] == "startup" and stored["start"]["starting"] is True
    assert stored["busy"]["by"] == first.me and first.owner and first.fresh and first.kept
    assert stored["project"] is None and stored["memories"] is None
    resumed = un.begin_start("cc", "s1", "resume")
    assert not resumed.fresh and _stored(un, "cc", "s1")["gen"] == 1, "a resume keeps its context"
    assert _stored(un, "cc", "s1")["start"]["source"] == "startup", "the higher rank stays owed"
    un.begin_start("cc", "s1", "clear")
    stored = _stored(un, "cc", "s1")
    assert stored["gen"] == 2 and stored["start"]["source"] == "startup"


def test_an_unusable_record_is_none_and_the_next_write_moves_past_its_generation(un):
    path = un._brief_path("codex", "s2")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"v": 1, "session_id": "s2", "gen": 7, "sections": {}}), encoding="utf-8")
    assert un.owes_brief("codex", un._read_record("codex", "s2"), T0, prompt=True)
    opening = un.begin_prompt("codex", "s2")
    stored = _stored(un, "codex", "s2")
    assert opening.owner and stored["v"] == 2 and stored["gen"] == 8, "the context mark is never reused"
    path.write_text("{not json", encoding="utf-8")
    un.begin_prompt("codex", "s2")
    assert _stored(un, "codex", "s2")["gen"] == 1


def test_busy_is_held_by_one_prompt_until_it_expires(un, monkeypatch):
    un.begin_start("codex", "s3", "startup")  # owes N and B; the start holds busy
    monkeypatch.setattr(un, "_ME", "another-hook")  # each hook run is its own process
    other = un.begin_prompt("codex", "s3")
    assert not other.owner, "the start is delivering"
    record = _stored(un, "codex", "s3")
    record["busy"]["at"] -= un.BUSY_S + 1
    un._brief_path("codex", "s3").write_text(json.dumps(record), encoding="utf-8")
    taken = un.begin_prompt("codex", "s3")
    assert taken.owner and _stored(un, "codex", "s3")["busy"]["by"] == taken.me


def test_a_held_brief_is_not_owed_on_prompts_until_the_hold_ends(un):
    un.begin_start("codex", "s4", "startup")
    un.finish("codex", "s4", lambda r: r._replace(start=None, busy=None, hold_until=T0 * 2, brief_misses=2))
    assert not un.begin_prompt("codex", "s4").owner, "on hold: an ordinary prompt"
    un.finish("codex", "s4", lambda r: r._replace(hold_until=1.0))
    assert un.begin_prompt("codex", "s4").owner


def _compacted(un, session: str, *events: str) -> None:
    for event in events:
        un.compaction("cc", session, event)


def test_compaction_opens_a_generation_only_while_the_compacted_one_is_current(un):
    pre, post = un.PRE_COMPACT, un.POST_COMPACT
    un.begin_start("cc", "c1", "startup")
    un.finish("cc", "c1", lambda r: r._replace(start=None, busy=None, project="p1", memories="m"))
    _compacted(un, "c1", pre)
    assert _stored(un, "cc", "c1")["compacting"] == 1
    # Cancelled: no compact start, no PostCompact; the record stays as it was.
    assert _stored(un, "cc", "c1")["gen"] == 1 and _stored(un, "cc", "c1")["memories"] == "m"
    # The compact start finishes first (the order measured 8 times out of 8), then PostCompact.
    un.begin_start("cc", "c1", "compact")
    assert _stored(un, "cc", "c1")["compacting"] is None, "a new generation ends the compaction's mark"
    un.finish("cc", "c1", lambda r: r._replace(start=None, busy=None, project="p1", memories="m2"))
    _compacted(un, "c1", post)
    stored = _stored(un, "cc", "c1")
    assert stored["gen"] == 2 and stored["memories"] == "m2", "PostCompact must not undo the compact start"
    # Compacted while the compact start never ran: PostCompact opens the generation.
    _compacted(un, "c1", pre, post)
    stored = _stored(un, "cc", "c1")
    assert stored["gen"] == 3 and stored["memories"] is None and stored["project"] is None
    assert stored["compacting"] is None
    # PostCompact before the compact start: two generations, the same end.
    _compacted(un, "c1", pre, post)
    un.begin_start("cc", "c1", "compact")
    assert _stored(un, "cc", "c1")["gen"] == 5


@pytest.mark.parametrize("event", ["PreCompact", "PostCompact"])
def test_a_compaction_hook_goes_through_decide_and_settle(un, event, monkeypatch):
    """Both compaction hooks are decided like the others: decide plans nothing to send, settle moves the record."""
    seen = []
    decide, settle = un.decide, un.settle
    monkeypatch.setattr(un, "decide", lambda *a, **k: seen.append(("decide", a[1])) or decide(*a, **k))
    monkeypatch.setattr(un, "settle", lambda *a, **k: seen.append(("settle", a[1])) or settle(*a, **k))
    un.begin_start("cc", "c2", "startup")
    plan = decide("cc", event, un.Opening(un._read_record("cc", "c2"), T0, "me", False, False), un.Fetched())
    assert plan == un.Plan("", False, ())
    un.compaction("cc", "c2", event)
    assert seen == [("decide", event), ("settle", event)]


def test_no_data_directory_writes_nothing(un, tmp_path, monkeypatch):
    monkeypatch.setattr(un, "STATE_DIR_OVERRIDE", str(tmp_path / "absent"))
    opening = un.begin_start("cc", "n1", "startup")
    assert not opening.kept and opening.owner and opening.fresh
    assert un.same_context("cc", "n1", opening), "nothing on disk can have moved"
    assert not (tmp_path / "absent").exists()


# The one v1.17.1 file read in (§10.3.7) ------------------------------------------------------
@pytest.mark.parametrize("source", ["startup", "resume", "clear"])
def test_an_owed_start_of_v1171_is_read_in_and_deleted(un, source):
    _v1171(un).mark_start_owed("cc", "u1", source, grace=source == "clear")
    f1 = un._f1_path("cc", "u1")
    assert f1.exists()
    written_at = json.loads(f1.read_text(encoding="utf-8"))["at"]
    opening = un.begin_prompt("cc", "u1")
    stored = _stored(un, "cc", "u1")
    assert opening.owner and not f1.exists()
    assert stored["start"] == {"source": source, "at": written_at, "starting": True}
    assert stored["project"] is None, "no usable record: the brief is owed whole"


def test_a_newer_v1171_start_opens_a_context_or_asks_for_a_recheck(un):
    un.begin_start("cc", "u2", "startup")
    un.finish("cc", "u2", lambda r: r._replace(start=None, busy=None, project="p1", memories="m"))
    record = _stored(un, "cc", "u2")
    record["at"] -= 50
    un._brief_path("cc", "u2").write_text(json.dumps(record), encoding="utf-8")
    old = _v1171(un)
    old.mark_start_owed("cc", "u2", "resume")
    un.begin_prompt("cc", "u2")
    stored = _stored(un, "cc", "u2")
    assert stored["gen"] == 1 and stored["recheck"] is True and stored["start"]["source"] == "resume"
    old.mark_start_owed("cc", "u2", "clear")
    un.finish("cc", "u2", lambda r: r._replace(busy=None))
    un.begin_prompt("cc", "u2")
    stored = _stored(un, "cc", "u2")
    assert stored["gen"] == 2 and stored["memories"] is None, "a clear after the record: a new context"


def test_an_older_v1171_start_only_adds_its_notices(un):
    old = _v1171(un)
    old.mark_start_owed("codex", "u3", "resume")
    f1 = un._f1_path("codex", "u3")
    data = json.loads(f1.read_text(encoding="utf-8"))
    data["at"] -= 100
    f1.write_text(json.dumps(data), encoding="utf-8")
    un.begin_start("codex", "u3", "startup")
    un.finish("codex", "u3", lambda r: r._replace(start=None, busy=None, memories="m"))
    old.mark_start_owed("codex", "u3", "resume")
    data = json.loads(f1.read_text(encoding="utf-8"))
    data["at"] -= 100
    f1.write_text(json.dumps(data), encoding="utf-8")
    un.begin_prompt("codex", "u3")
    stored = _stored(un, "codex", "u3")
    assert stored["memories"] == "m" and stored["recheck"] is False and stored["start"]["source"] == "resume"


# Concurrency: every write that reports success is in the file ---------------------------------
_WRITER = """
import importlib.util, sys
spec = importlib.util.spec_from_file_location("user_notice", sys.argv[1])
un = importlib.util.module_from_spec(spec)
sys.modules["user_notice"] = un
spec.loader.exec_module(un)
un.STATE_DIR_OVERRIDE = sys.argv[2]
sys.stdin.read()  # every writer starts at once
won = 0
for _ in range(int(sys.argv[3])):
    won += un.finish("codex", "race", lambda r: (r if r.usable else un._opened(r, 0.0))._replace(
        ledger_misses=r.ledger_misses + 1))
print(won)
"""


def _race(un, writers: int = 64, each: int = 4) -> tuple[int, dict]:
    """``writers`` processes add to one counter at once: the writes they report done, and the record left."""
    started = [subprocess.Popen(
        [sys.executable, "-c", _WRITER, str(ROOT / "plugin" / "hooks" / "user_notice.py"),
         un.STATE_DIR_OVERRIDE, str(each)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
    ) for _ in range(writers)]
    for writer in started:
        writer.stdin.close()
    won = 0
    for writer in started:
        won += int(writer.stdout.read() or 0)
        writer.wait(timeout=60)
    return won, _stored(un, "codex", "race")


def test_a_write_over_a_record_that_changed_since_it_was_read_is_refused(un):
    """The compare-and-swap itself: the identity read decides, never the identity now."""
    un.begin_start("codex", "cas", "startup")
    path = un._brief_path("codex", "cas")
    _data, seen = un._read_brief(path)
    un.finish("codex", "cas", lambda r: r._replace(brief_misses=7))
    assert not un._replace_if_unchanged(path, {"v": 2, "stale": True}, seen)
    assert _stored(un, "codex", "cas")["misses"]["brief"] == 7
    assert un._replace_if_unchanged(path, {"v": 2, "fresh": True}, un._read_brief(path)[1])


@pytest.mark.skipif(os.name == "nt", reason="Windows has no flock: the compare and the rename run unlocked there "
                    "(a residual risk named in user_notice._replace_if_unchanged)")
def test_sixty_four_writers_lose_no_reported_write(un):
    """§10.3.9: under 64 writers the record stays one whole v2 record holding every write reported done.

    The compare and the rename run under the folder lock; unlocked, a writer renaming
    between another's two calls was overwritten (a third of the writes lost here).
    """
    won, stored = _race(un)
    assert won > 0 and stored["v"] == 2 and stored["session_id"] == "race"
    assert stored["misses"]["ledger"] == won


@pytest.mark.parametrize("host", ["cc", "codex"])
def test_record_paths_are_per_host_and_session(un, host):
    paths = {un._brief_path(host, sid) for sid in ("a", "b")} | {un._brief_path("codex" if host == "cc" else "cc", "a")}
    assert len(paths) == 3
    assert all(path.parent.name == "brief-state" for path in paths)
    assert os.path.basename(un._f1_path(host, "a")).startswith(f"{host}.")


def test_every_combination_dimension_is_sampled():
    seen = {name: set() for name in _DIMENSIONS}
    for combo in itertools.islice(_combinations(), _SAMPLES):
        for name, value in combo.items():
            seen[name].add(value)
    assert all(len(seen[name]) == len(values) for name, values in _DIMENSIONS.items())
