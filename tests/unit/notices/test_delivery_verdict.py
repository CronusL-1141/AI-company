"""The delivery verdict, generated from the judgement table (docs/user-notice-design.md §17.4).

The oracle below restates §17.2 and §17.4 over plain facts (who owns a row, what
state it is in). Every combination of unit, row owners, row states, timing, carry
and the prompt check's finding is judged three ways and must agree: the oracle,
``delivery.verdict`` and, for the race-sensitive part (delivered, in flight), the
production give statement on a real database (``_delivery_guard``). The budget
the give statement checks for a new row is compared with ``budget_left`` the same way.
"""

from __future__ import annotations

import dataclasses
import itertools
import re
from datetime import timedelta
from pathlib import Path

import pytest

from aiteam.clock import utc_now
from aiteam.services.notices import delivery
from aiteam.services.notices.catalog import CATALOG
from aiteam.types import Notice, NoticeDelivery, NoticeStatus

NOW = utc_now()
SESSION, OTHER = "s1", "s2"
GEN, OLD_GEN = "2:2000", "1:1000"
# One entry per unit; each is pushed at both exits on Claude Code.
ENTRIES = {
    "per_context": dataclasses.replace(CATALOG["decisions_pending"], dedup="per_context"),
    "per_session": dataclasses.replace(CATALOG["decisions_pending"], dedup="per_session"),
    "once": dataclasses.replace(CATALOG["decisions_pending"], dedup="once"),
    "cooldown": dataclasses.replace(CATALOG["decisions_pending"], dedup="cooldown:24"),
}
# Row owners: this session in this context, this session in an earlier context, another session.
OWNERS = {"here": (SESSION, GEN), "earlier": (SESSION, OLD_GEN), "other": (OTHER, "")}
# Row states: (seconds since given, seconds since written or None, seconds since delivered or None).
STATES = {
    "given": (10, None, None),
    "given_stale": (90, None, None),
    "written": (10, 9, None),
    "written_stale": (90, 89, None),
    "delivered": (90, 89, 89),
    "delivered_long_ago": (30 * 3600, 30 * 3600, 30 * 3600),
}


# ---------------------------------------------------------------------------
# The oracle: §17.2 and §17.4 in plain facts
# ---------------------------------------------------------------------------


def _in_unit(dedup: str, owner: str) -> bool:
    return {"per_context": owner == "here", "per_session": owner != "other"}.get(dedup, True)


def _fills(dedup: str, owner: str, state: str) -> bool:
    if STATES[state][2] is None:
        return False
    return dedup != "cooldown" or state != "delivered_long_ago" or owner != "other"


def _in_flight(owner: str, state: str) -> bool:
    given, written, delivered = STATES[state]
    return delivered is None and given < 60 and not (owner != "other" and written is not None)


def _own_written(owner: str, state: str) -> bool:
    return owner != "other" and STATES[state][1] is not None and STATES[state][2] is None


def oracle(dedup: str, rows: tuple[tuple[str, str], ...], *, timing: bool, carried: bool,
           unseen: bool = False) -> delivery.Verdict:
    """``unseen``: the prompt check found this session's written rows not shown (or could not tell, action level)."""
    held = [(owner, state) for owner, state in rows if _in_unit(dedup, owner)]
    if any(_fills(dedup, owner, state) for owner, state in held):
        return delivery.Verdict.DELIVERED
    if any(_in_flight(owner, state) for owner, state in held):
        return delivery.Verdict.IN_FLIGHT
    if not unseen and any(_own_written(owner, state) for owner, state in held):
        return delivery.Verdict.WRITTEN
    owed = any(owner != "other" for owner, _ in held)
    return delivery.Verdict.GIVE if timing or carried or owed else delivery.Verdict.TIMING


# ---------------------------------------------------------------------------
# Cases: no row, one row of every owner and state, and pairs (this session's row beside another's)
# ---------------------------------------------------------------------------


def _row_sets():
    singles = [((owner, state),) for owner in OWNERS for state in STATES]
    pairs = [((mine, a), ("other", b)) for mine in ("here", "earlier") for a in STATES for b in STATES]
    return [(), *singles, *pairs]


def _row_id(rows) -> str:
    return "+".join(f"{owner}-{state}" for owner, state in rows) or "none"


ROW_SETS = _row_sets()
CASES = [
    (dedup, rows, timing, carried, unseen)
    for dedup in ENTRIES
    for rows in ROW_SETS
    for timing, carried in itertools.product((True, False), repeat=2)
    # The check's finding only matters to this session's written rows.
    for unseen in ((False, True) if any(_own_written(*row) for row in rows) else (False,))
]


def _case_id(case) -> str:
    dedup, rows, timing, carried, unseen = case
    return (f"{dedup}/{_row_id(rows)}/{'timing' if timing else 'off-timing'}"
            f"{'/carried' if carried else ''}{'/unseen' if unseen else ''}")


def _key(dedup: str, rows) -> str:
    return f"decisions_pending:{dedup}:{_row_id(rows)}"


def _rows(dedup: str, rows) -> list[NoticeDelivery]:
    built = []
    for owner, state in rows:
        session, gen = OWNERS[owner]
        given, written, delivered = STATES[state]
        built.append(NoticeDelivery(
            key=_key(dedup, rows), host="cc", session_id=session, context_gen=gen,
            event="SessionStart:resume", channel_reliable=False, language="en",
            claimed_at=NOW - timedelta(seconds=given),
            emitted_at=None if written is None else NOW - timedelta(seconds=written),
            confirmed_at=None if delivered is None else NOW - timedelta(seconds=delivered),
        ))
    return built


def _ask(timing: bool) -> delivery.Ask:
    # decisions_pending is said at session starts and prompts; a tool event fits no timing.
    return delivery.Ask("cc", SESSION, GEN, "SessionStart" if timing else "UserPromptSubmit", "startup",
                        frozenset({""}))


def _notice(key: str, **fields) -> Notice:
    return Notice(key=key, catalog_id="decisions_pending", **fields)


@pytest.mark.parametrize("case", CASES, ids=[_case_id(case) for case in CASES])
def test_verdict_follows_the_judgement_table(case):
    dedup, rows, timing, carried, unseen = case
    entry = ENTRIES[dedup]
    if not timing:
        entry = dataclasses.replace(entry, render_at=frozenset({"session_start"}))
    key = _key(dedup, rows)
    ask = _ask(True) if timing else _ask(False)
    built = _rows(dedup, rows)
    found_unseen = {row.id for row in built if row.session_id == SESSION and row.emitted_at} if unseen else set()
    got = delivery.verdict(entry, _notice(key), ask, built, carried=carried, unseen=found_unseen, now=NOW)
    assert got is oracle(dedup, rows, timing=timing, carried=carried, unseen=unseen)


SQL_CASES = [(dedup, rows) for dedup in ENTRIES for rows in ROW_SETS]


async def test_the_give_statement_guards_exactly_what_the_verdict_judges(repo):
    """B and C twice, in Python for ranking and in SQL against races: same answer for every row set."""
    disagreements = []
    for dedup, rows in SQL_CASES:
        entry = ENTRIES[dedup]
        seeded = _rows(dedup, rows)
        for row in seeded:
            assert await repo.insert_notice_delivery_if_absent(row)
        ask = _ask(True)
        key = _key(dedup, rows)
        unit = delivery.unit_of(entry, key, ask, NOW)
        own = delivery.own_row(unit, seeded)
        expected = delivery.verdict(entry, _notice(key), ask, seeded, carried=False, unseen=set(), now=NOW)
        guarded = expected not in (delivery.Verdict.DELIVERED, delivery.Verdict.IN_FLIGHT)
        given = await repo.give_notice_delivery(
            NoticeDelivery(key=key, host="cc", session_id=SESSION, context_gen=GEN,
                           event="SessionStart:startup", claimed_at=NOW),
            refresh=own.id if own is not None else None, unit_session=unit.session_id,
            unit_context=unit.context_gen, delivered_after=unit.delivered_after,
            inflight_after=NOW - delivery.INFLIGHT,
        )
        if given != guarded:
            disagreements.append((dedup, _row_id(rows), expected.value, given))
    assert disagreements == []


# ---------------------------------------------------------------------------
# A: the audience comes first, whatever the rows say
# ---------------------------------------------------------------------------

AUDIENCE_CASES = {
    "open": ({}, {}, True),
    "host_not_in_entry": ({"hosts": frozenset({"codex"})}, {}, False),
    "bound_to_other_host": ({}, {"host": "codex"}, False),
    "per_host_without_host": ({"per_host": True}, {}, False),
    "per_host_named_here": ({"per_host": True}, {"host": "cc"}, True),
    "other_project": ({}, {"project_id": "elsewhere"}, False),
    "bound_to_other_session": ({}, {"session_id": OTHER}, False),
    "bound_to_this_session": ({}, {"session_id": SESSION}, True),
    "snoozed": ({}, {"status": NoticeStatus.SNOOZED, "snoozed_until": NOW + timedelta(hours=1)}, False),
    "snooze_over": ({}, {"status": NoticeStatus.SNOOZED, "snoozed_until": NOW - timedelta(hours=1)}, True),
    "local_line": ({"render_at": frozenset({"local"})}, {}, False),
    "listed_only": ({"render_at": frozenset({"demand"})}, {}, False),
}


@pytest.mark.parametrize("name", list(AUDIENCE_CASES), ids=list(AUDIENCE_CASES))
def test_audience_is_checked_before_anything_else(name):
    entry_fields, notice_fields, expected = AUDIENCE_CASES[name]
    entry = dataclasses.replace(ENTRIES["per_session"], **entry_fields)
    # This session's own row, never written, would make it owed; only the audience may stop it.
    rows = (("here", "given_stale"),)
    got = delivery.verdict(entry, _notice(_key("per_session", rows), **notice_fields), _ask(True),
                           _rows("per_session", rows), carried=True, unseen=set(), now=NOW)
    assert got is (delivery.Verdict.GIVE if expected else delivery.Verdict.AUDIENCE)


def test_start_sources_narrow_the_timing():
    entry = CATALOG["unregistered_dir"]
    for source, fits in (("startup", True), ("clear", True), ("resume", False), ("compact", False)):
        assert delivery.timing_fits(entry, delivery.Ask("cc", SESSION, GEN, "SessionStart", source)) is fits
    assert delivery.timing_fits(entry, delivery.Ask("cc", SESSION, GEN, "UserPromptSubmit")) is False


# ---------------------------------------------------------------------------
# Budget per context (§17.6)
# ---------------------------------------------------------------------------


def _given(event: str, gen: str = GEN, **fields) -> NoticeDelivery:
    return NoticeDelivery(key="k", host="cc", session_id=SESSION, context_gen=gen, event=event, **fields)


BUDGET_CASES = {
    "fresh-start": ([], "SessionStart", 2),
    "fresh-prompt": ([], "UserPromptSubmit", 3),
    "start-spent": ([_given("SessionStart:startup")] * 2, "SessionStart", 0),
    "start-spent-prompt-free": ([_given("SessionStart:startup")] * 2, "UserPromptSubmit", 3),
    "prompt-one-left": ([_given("SessionStart:startup")] * 2 + [_given("UserPromptSubmit")] * 2,
                        "UserPromptSubmit", 1),
    "total-leaves-one": ([_given("SessionStart:startup")] + [_given("UserPromptSubmit")] * 3, "SessionStart", 1),
    "total-spent": ([_given("SessionStart:startup")] * 2 + [_given("UserPromptSubmit")] * 3,
                    "UserPromptSubmit", 0),
    "earlier-context-not-counted": ([_given("SessionStart:startup", gen=OLD_GEN)] * 2
                                    + [_given("UserPromptSubmit", gen=OLD_GEN)] * 3, "SessionStart", 2),
    "local-lines-not-counted": ([_given("local:SessionStart:startup")] * 5, "SessionStart", 2),
    "other-events-none": ([], "PostToolUse", 0),
}


@pytest.mark.parametrize("name", list(BUDGET_CASES), ids=list(BUDGET_CASES))
def test_budget_counts_this_context_only(name):
    rows, event, left = BUDGET_CASES[name]
    assert delivery.budget_left(rows, delivery.Ask("cc", SESSION, GEN, event)) == left


async def test_the_give_statement_holds_a_new_row_to_the_same_budget(repo):
    """Counting and taking are one statement (exits of one context race); same answer as ``budget_left``."""
    disagreements = []
    for index, (name, (rows, event, left)) in enumerate(BUDGET_CASES.items()):
        if event not in delivery.EVENT_BUDGET:
            continue  # nothing is given at other events
        session = f"budget-{index}"
        for number, row in enumerate(rows):
            assert await repo.insert_notice_delivery_if_absent(row.model_copy(update={
                "id": f"{session}-{number}", "key": f"k:{number}", "session_id": session}))
        ask = delivery.Ask("cc", session, GEN, event)
        given = await repo.give_notice_delivery(
            NoticeDelivery(key="k:new", host="cc", session_id=session, context_gen=GEN,
                           event=f"{event}:startup" if event == "SessionStart" else event, claimed_at=NOW),
            refresh=None, unit_session=session, unit_context=None, delivered_after=None,
            inflight_after=NOW - delivery.INFLIGHT, budget=delivery.budget_limits(ask),
        )
        if given != (left > 0):
            disagreements.append((name, left, given))
    assert disagreements == []


# ---------------------------------------------------------------------------
# Only the catalog's attributes decide: the verdict names no entry
# ---------------------------------------------------------------------------


def test_the_verdict_module_names_no_catalog_entry():
    source = Path(delivery.__file__).read_text(encoding="utf-8")
    named = sorted(entry_id for entry_id in CATALOG if re.search(rf"\b{entry_id}\b", source))
    assert named == []


# ---------------------------------------------------------------------------
# A giving's identity: what the hook gets and returns in its receipt (§17.1)
# ---------------------------------------------------------------------------


def test_a_giving_id_names_its_row_and_instant_exactly():
    row_id = "5c1f4bd6-7c6b-4b60-ba7e-88de6377fae0"
    assert delivery.parse_giving(delivery.giving_id(row_id, NOW)) == (row_id, NOW)
    assert len(delivery.giving_id(row_id, NOW)) <= 64, "fits the receipt field"


JUNK_RECEIPTS = {"bare-row-id": "row", "no-time": "row@", "no-row": "@123", "not-digits": "row@12a",
                 "unicode-digit": "row@²", "out-of-range": "row@" + "9" * 40}


@pytest.mark.parametrize("name", list(JUNK_RECEIPTS), ids=list(JUNK_RECEIPTS))
def test_anything_else_names_no_giving(name):
    assert delivery.parse_giving(JUNK_RECEIPTS[name]) is None
