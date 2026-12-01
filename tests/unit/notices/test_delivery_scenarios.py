"""Delivery scenarios across requests and the database (docs/user-notice-design.md §17).

Every "show it later" of §17.4 is one verdict computed again at the next fetch;
these cases drive it through ``ledger.pending`` (and the real HTTP route for the
pending decisions) and read the outcome back from the delivery rows.
"""

from __future__ import annotations

import dataclasses
from datetime import timedelta

import pytest

from aiteam.clock import utc_now
from aiteam.services.notices import ledger
from aiteam.services.notices.catalog import CATALOG
from aiteam.storage.connection import close_db

from .conftest import StubDetector, finding, request, row_ids

WAITING = "waiting for you"


def _emitted(ids, event):
    """A hook's receipt in its local record file: the ids it wrote and the exit that wrote them."""
    return [{"uuid": f"r-{'-'.join(ids)}-{event}", "kind": "emitted", "delivery_ids": list(ids), "event": event}]


# ---------------------------------------------------------------------------
# Injection acceptance: a real pending decision, the real detector and route
# ---------------------------------------------------------------------------


@pytest.fixture()
def db_url(tmp_path):
    return f"sqlite+aiosqlite:///{tmp_path / 'scenario.db'}"


@pytest.fixture(autouse=True)
async def _close():
    yield
    await close_db()


def _body(event, session, cwd, gen, source="", emitted=(), exit_event="SessionStart", transcript=""):
    return {"host": "cc", "event": event, "source": source if event == "SessionStart" else "",
            "session_id": session, "cwd": cwd, "transcript_path": transcript,
            **({"context_gen": gen} if gen is not None else {}),
            "facts": {"entrypoint": "cli", "fallback_language": "en",
                      "local_records": _emitted(emitted, exit_event) if emitted else []}}


def _record_shown(path, answer, source):
    """What Claude Code writes to the transcript when a start hook's lines are shown."""
    import json

    from aiteam.clock import utc_now as stamp

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({
            "type": "attachment", "timestamp": stamp().isoformat().replace("+00:00", "Z"),
            "attachment": {"type": "hook_system_message", "content": answer["user_text"],
                           "hookName": f"SessionStart:{source}", "hookEvent": "SessionStart"},
        }) + "\n")


@pytest.fixture()
def unhurried_decisions(monkeypatch, unhurried_registration):
    """Production deadlines would let a busy machine time the detector out: no data, no line."""
    from aiteam.services.notices.detectors.decisions import DecisionsDetector

    from .conftest import UNHURRIED_DETECTOR_S

    monkeypatch.setattr(DecisionsDetector, "timeout_s", UNHURRIED_DETECTOR_S)
    monkeypatch.setitem(ledger.DEADLINE_S, "UserPromptSubmit", UNHURRIED_DETECTOR_S)


@pytest.mark.usefixtures("unhurried_decisions")
async def test_a_pending_decision_is_said_again_after_clear_and_compact_not_on_resume(db_url, tmp_path, isolated_home):
    """Injected: no real pending decision was ever registered on the maintainer's machine (§17.9 E08)."""
    import json

    from .conftest import api_client

    work = tmp_path / "work"
    work.mkdir()
    # Fullscreen paints /clear lines, so the transcript record proves them shown (§14 #8).
    (isolated_home / ".claude").mkdir(exist_ok=True)
    (isolated_home / ".claude" / "settings.json").write_text(json.dumps({"tui": "fullscreen"}))
    transcript = isolated_home / ".claude" / "projects" / "-work" / "sess.jsonl"
    async with api_client(db_url) as (client, _):
        project = (await client.post("/api/projects", json={"name": "decide", "root_path": str(work)})).json()
        project_id = project["data"]["id"]
        made = await client.post("/api/leader-briefings", json={"title": "pick a db", "project_id": project_id})
        assert made.status_code in (200, 201), made.text

    async def fetch(event, gen, source="", emitted=()):
        async with api_client(db_url) as (client, _):  # a new app and repository each time: read from disk
            answer = await client.post("/api/notices/pending", json=_body(
                event, "sess", str(work), gen, source, emitted, transcript=str(transcript)))
        await close_db()
        assert answer.status_code == 200, answer.text
        answer = answer.json()
        if event == "SessionStart" and answer["user_text"]:
            _record_shown(transcript, answer, source)
        return answer

    start = await fetch("SessionStart", "1:1000", "startup")
    assert WAITING in start["user_text"] and "briefing_list" in start["model_text"]
    prompt = await fetch("UserPromptSubmit", "1:1000", emitted=start["delivery_ids"])
    assert WAITING not in prompt["user_text"]
    cleared = await fetch("SessionStart", "2:2000", "clear", emitted=prompt["delivery_ids"])
    assert WAITING in cleared["user_text"], "a new context gets the pending decisions again"
    assert "briefing_list" in cleared["model_text"]
    again = await fetch("UserPromptSubmit", "2:2000", emitted=cleared["delivery_ids"])
    assert WAITING not in again["user_text"], "once per context: the transcript shows it was painted"
    resumed = await fetch("SessionStart", "2:2000", "resume", emitted=again["delivery_ids"])
    assert WAITING not in resumed["user_text"], "a resume keeps the context"
    compacted = await fetch("SessionStart", "3:3000", "compact", emitted=resumed["delivery_ids"])
    assert WAITING in compacted["user_text"]
    settled = await fetch("UserPromptSubmit", "3:3000", emitted=compacted["delivery_ids"])
    assert WAITING not in settled["user_text"]

    async with api_client(db_url) as (_, repository):
        rows = [row for row in await repository.list_notice_deliveries(session_id="sess")
                if row.key.startswith("decisions_pending:")]
    assert sorted(row.context_gen for row in rows) == ["1:1000", "2:2000", "3:3000"]
    assert all(row.confirmed_at is not None and row.refired_at is None for row in rows), (
        "each context's line delivered once, never given twice")


async def test_an_old_hook_without_a_generation_gets_it_once_per_session(repo):
    stub = StubDetector("d", ["decisions_pending"], [finding("decisions_pending", "x", n=1, title="t")])
    start = await ledger.pending(repo, request(), registry=[stub])
    assert WAITING in start.user_text
    compact = await ledger.pending(repo, request(source="compact", emitted=start.delivery_ids), registry=[stub])
    assert compact.user_text == "", "no generation: per_context behaves per session (contract C4)"


async def test_one_word_in_the_catalog_moves_an_entry_to_per_context(repo, monkeypatch):
    """The ledger reads only the attribute: switching E07 needs no code (§17.2)."""
    stub = StubDetector("r", ["unregistered_dir"], [finding("unregistered_dir", "/w")], timing=("session_start",))
    start = await ledger.pending(repo, request(context_gen="1:1"), registry=[stub])
    assert "not a registered project" in start.user_text
    clear = request(source="clear", context_gen="2:2", emitted=start.delivery_ids)
    assert (await ledger.pending(repo, clear, registry=[stub])).user_text == ""
    monkeypatch.setitem(CATALOG, "unregistered_dir",
                        dataclasses.replace(CATALOG["unregistered_dir"], dedup="per_context"))
    again = await ledger.pending(repo, request(source="clear", context_gen="3:3"), registry=[stub])
    assert "not a registered project" in again.user_text


# ---------------------------------------------------------------------------
# Given again: a failed write, an unreliable exit, a receipt's exit
# ---------------------------------------------------------------------------


def _start_only():
    return StubDetector("c", ["installed_copy_stale"], [finding("installed_copy_stale", "cc:a", n=3)],
                        timing=("session_start",))


async def test_a_line_never_written_comes_back_on_a_prompt_after_a_minute(repo):
    """Contract C2: not timing, not the next start: the next fetch after 60 seconds gives it again."""
    now = utc_now()
    stub = _start_only()
    start = await ledger.pending(repo, request(), registry=[stub], now=now)
    assert len(start.delivery_ids) == 1  # the hook died before writing it: no receipt follows
    soon = await ledger.pending(repo, request(event="UserPromptSubmit"), registry=[stub],
                                now=now + timedelta(seconds=30))
    assert soon.user_text == "", "its own giving is still in flight"
    late = await ledger.pending(repo, request(event="UserPromptSubmit"), registry=[stub],
                                now=now + timedelta(seconds=61))
    assert "3 installed" in late.user_text and row_ids(late.delivery_ids) == row_ids(start.delivery_ids)
    # That write failed too: still not given up.
    later = await ledger.pending(repo, request(event="UserPromptSubmit"), registry=[stub],
                                 now=now + timedelta(seconds=125))
    assert row_ids(later.delivery_ids) == row_ids(start.delivery_ids)
    done = await ledger.pending(repo, request(event="UserPromptSubmit", local_records=_emitted(
        later.delivery_ids, "UserPromptSubmit")), registry=[stub], now=now + timedelta(seconds=200))
    assert done.user_text == ""
    (row,) = await repo.list_notice_deliveries(session_id="s1")
    assert row.confirmed_at is not None and row.event == "UserPromptSubmit"
    assert row.refired_at is None, "taken again after lost writes, never a repeat of a written line (§17.3)"


@pytest.mark.parametrize(("given_at", "exit_event", "confirmed"), [
    ("startup", "SessionStart", True),
    ("resume", "SessionStart", False),
    ("resume", "UserPromptSubmit", True),  # an owed start written by the prompt hook
    ("startup", "", True),
    ("resume", "", False),
], ids=["startup-written-at-start", "resume-written-at-start", "resume-written-at-prompt",
        "startup-exit-unknown", "resume-exit-unknown"])
async def test_a_receipt_is_reliable_by_the_exit_that_wrote_it(repo, given_at, exit_event, confirmed):
    stub = _start_only()
    start = await ledger.pending(repo, request(source=given_at), registry=[stub])
    facts = {"local_records": _emitted(start.delivery_ids, exit_event)} if exit_event else {
        "emitted": start.delivery_ids}
    await ledger.pending(repo, request(event="PostToolUse", **facts), registry=[stub])
    (row,) = await repo.list_notice_deliveries(session_id="s1")
    assert row.emitted_at is not None and (row.confirmed_at is not None) is confirmed


async def test_two_hooks_of_one_session_give_a_written_row_again_only_once(repo):
    """Giving again forgets the write until its receipt, so the second hook finds it in flight."""
    import asyncio

    now = utc_now()
    stub = _start_only()
    start = await ledger.pending(repo, request(source="resume"), registry=[stub], now=now)
    await ledger.pending(repo, request(event="PostToolUse", local_records=_emitted(start.delivery_ids, "SessionStart")),
                         registry=[stub], now=now + timedelta(seconds=1))
    answers = await asyncio.gather(*(
        ledger.pending(repo, request(event="UserPromptSubmit"), registry=[stub], now=now + timedelta(seconds=5))
        for _ in range(48)
    ))
    assert sum(bool(answer.delivery_ids) for answer in answers) == 1


# ---------------------------------------------------------------------------
# Once within a range: other sessions yield to a recent giving
# ---------------------------------------------------------------------------


def _legacy():
    return StubDetector("l", ["data_dir_legacy"], [finding("data_dir_legacy", "x", reason="old", command="migrate")],
                        timing=("session_start",))


async def test_sessions_resumed_together_show_a_once_line_in_one_place(repo):
    now = utc_now()
    stub = _legacy()
    first = await ledger.pending(repo, request(source="resume", session="a"), registry=[stub], now=now)
    assert first.delivery_ids
    receipt = _emitted(first.delivery_ids, "SessionStart")
    others = [await ledger.pending(repo, request(source="resume", session=name, local_records=receipt if i == 0
                                                 else []), registry=[stub], now=now + timedelta(seconds=2 + i))
              for i, name in enumerate("bcde")]
    assert all(answer.user_text == "" for answer in others), "written at a resume, maybe unseen: they yield"
    # Nobody checked it within the minute: the next session start shows it once more (§17.11 risk 2).
    late = await ledger.pending(repo, request(session="f"), registry=[stub], now=now + timedelta(seconds=70))
    assert late.delivery_ids
    await ledger.pending(repo, request(event="PostToolUse", session="f", local_records=_emitted(
        late.delivery_ids, "SessionStart")), registry=[stub], now=now + timedelta(seconds=71))
    never = await ledger.pending(repo, request(session="g"), registry=[stub], now=now + timedelta(hours=2))
    assert never.user_text == "", "delivered once: never again within its range"


# ---------------------------------------------------------------------------
# The budget is counted per context (§17.6)
# ---------------------------------------------------------------------------


async def test_a_new_context_starts_a_new_budget(repo):
    now = utc_now()
    findings = [finding("api_version_stale", f"{i}:{i + 1}", old=f"v{i}", ver=f"v{i + 1}") for i in range(8)]
    stub = StubDetector("v", ["api_version_stale"], findings, timing=("session_start", "prompt"))
    given: list[str] = []
    emitted: list[str] = []
    for index, (event, source) in enumerate([("SessionStart", "startup")] + [("UserPromptSubmit", "")] * 4):
        answer = await ledger.pending(repo, request(event=event, source=source, context_gen="1:1",
                                                    emitted=emitted), registry=[stub],
                                      now=now + timedelta(seconds=index))
        given += answer.delivery_ids
        emitted = answer.delivery_ids
    assert len(given) == 5, "five lines in one context"
    compact = await ledger.pending(repo, request(source="compact", context_gen="2:2", emitted=emitted),
                                   registry=[stub], now=now + timedelta(seconds=10))
    assert len(compact.delivery_ids) == 2, "a compacted context counts from zero"


def _versions(count):
    return [finding("api_version_stale", f"{i}:{i + 1}", old=f"v{i}", ver=f"v{i + 1}") for i in range(count)]


async def _register(repo, findings, now):
    for item in findings:
        await ledger.register(repo, key=item.key, catalog_id=item.catalog_id, params=dict(item.params), now=now)


@pytest.mark.parametrize("starts", [0, 32], ids=["prompts-only", "starts-and-prompts"])
async def test_exits_racing_in_one_context_never_give_more_than_its_budget(repo, starts):
    """Counting and taking a line of budget is one statement: 64 exits at once still give at most 2 + 3."""
    import asyncio

    now = utc_now()
    await _register(repo, _versions(12), now)

    def ask(index):
        event = "SessionStart" if index < starts else "UserPromptSubmit"
        return ledger.pending(repo, request(event=event, source="resume", context_gen="1:1"), registry=[], now=now)

    await asyncio.gather(*(ask(index) for index in range(64)))
    rows = await repo.list_notice_deliveries(session_id="s1")
    by_exit = [row.event.split(":", 1)[0] for row in rows]
    assert by_exit.count("SessionStart") <= 2 and by_exit.count("UserPromptSubmit") <= 3, by_exit
    assert len({row.key for row in rows}) == len(rows), "one row per key"


async def test_a_prompt_in_flight_does_not_undo_what_a_start_held_back(repo, monkeypatch):
    """The start's held lines are added to, and the prompt's given ones taken from, the same live set."""
    import asyncio

    now = utc_now()
    copies = [finding("installed_copy_stale", f"cc:{name}", n=3) for name in "abcd"]
    first = StubDetector("c", ["installed_copy_stale"], copies[:3], timing=("session_start",))
    start = await ledger.pending(repo, request(context_gen="1:1"), registry=[first], now=now)
    assert len(start.delivery_ids) == 2, "the third start line is held back for the prompt"

    arrived, release = asyncio.Event(), asyncio.Event()
    give = repo.give_notice_delivery

    async def paused(delivery, **kwargs):
        if delivery.event == "UserPromptSubmit" and not release.is_set():
            arrived.set()
            await release.wait()
        return await give(delivery, **kwargs)

    monkeypatch.setattr(repo, "give_notice_delivery", paused)
    prompt = asyncio.ensure_future(ledger.pending(
        repo, request(event="UserPromptSubmit", context_gen="1:1", emitted=start.delivery_ids), registry=[],
        now=now + timedelta(seconds=5)))
    await arrived.wait()
    # Meanwhile a resume of the same context finds a fourth start line; its start budget is spent.
    second = StubDetector("c", ["installed_copy_stale"], copies, timing=("session_start",))
    resumed = await ledger.pending(repo, request(source="resume", context_gen="1:1"), registry=[second],
                                   now=now + timedelta(seconds=6))
    assert resumed.delivery_ids == []
    release.set()
    assert len((await prompt).delivery_ids) == 1
    later = await ledger.pending(repo, request(event="UserPromptSubmit", context_gen="1:1"), registry=[],
                                 now=now + timedelta(seconds=7))
    assert len(later.delivery_ids) == 1, "the line the resume held back comes with the next prompt"
    given = {row.key: row.event for row in await repo.list_notice_deliveries(session_id="s1")}
    assert given.get("installed_copy_stale:cc:d") == "UserPromptSubmit", given


# ---------------------------------------------------------------------------
# Evidence belongs to one giving (§17.5): a row, a context, an exit and a time
# ---------------------------------------------------------------------------


async def test_a_display_from_an_earlier_context_does_not_deliver_the_next_one(repo, isolated_home):
    """The transcript of a compacted session still holds the first context's display of the same line."""
    from .test_transcript_confirm import _shown, _transcript

    now = utc_now()
    stub = StubDetector("d", ["decisions_pending"], [finding("decisions_pending", "x", n=1, title="t")])
    start = await ledger.pending(repo, request(context_gen="1:1"), registry=[stub], now=now)
    assert WAITING in start.user_text
    path = _transcript(isolated_home, [_shown(start.user_text, now + timedelta(seconds=1), source="startup")])
    compact = await ledger.pending(repo, request(source="compact", context_gen="2:2", emitted=start.delivery_ids),
                                   registry=[stub], now=now + timedelta(seconds=40))
    assert WAITING in compact.user_text
    prompt = await ledger.pending(repo, request(
        event="UserPromptSubmit", context_gen="2:2", local_records=_emitted(compact.delivery_ids, "SessionStart"),
    ).model_copy(update={"transcript_path": str(path)}), registry=[stub], now=now + timedelta(seconds=50))
    assert WAITING in prompt.user_text, "the only display on record is the startup's, a context earlier"
    rows = {row.context_gen: row for row in await repo.list_notice_deliveries(session_id="s1")}
    assert rows["1:1"].confirmed_at is not None and rows["2:2"].confirmed_at is None


def _context(gen: int, opened) -> str:
    """A hook's context generation as it sends it: "<gen>:<opening time in ms>" (§17.8)."""
    return f"{gen}:{int(opened.timestamp() * 1000)}"


async def test_a_display_seconds_before_the_next_compaction_does_not_deliver_its_line(repo, isolated_home):
    """Two compactions close together: no slack lets the earlier context's record in (§17.1, invariant one)."""
    from .test_transcript_confirm import _shown, _transcript

    now = utc_now()
    stub = StubDetector("d", ["decisions_pending"], [finding("decisions_pending", "x", n=1, title="t")])
    first = await ledger.pending(repo, request(source="compact", context_gen=_context(1, now)),
                                 registry=[stub], now=now)
    assert WAITING in first.user_text
    shown = now + timedelta(milliseconds=500)
    second_opened = now + timedelta(milliseconds=1900)
    second = await ledger.pending(repo, request(source="compact", context_gen=_context(2, second_opened)),
                                  registry=[stub], now=second_opened + timedelta(milliseconds=100))
    assert WAITING in second.user_text
    path = _transcript(isolated_home, [_shown(first.user_text, shown, source="compact")])
    prompt = await ledger.pending(repo, request(
        event="UserPromptSubmit", context_gen=_context(2, second_opened),
        local_records=_emitted(first.delivery_ids + second.delivery_ids, "SessionStart"),
    ).model_copy(update={"transcript_path": str(path)}), registry=[stub], now=now + timedelta(seconds=3))
    assert WAITING in prompt.user_text, "shown before this context opened: not this context's showing"
    rows = {row.context_gen: row for row in await repo.list_notice_deliveries(session_id="s1")}
    assert rows[_context(2, second_opened)].event == "UserPromptSubmit", "given again at the prompt"


@pytest.mark.parametrize("exit_event", ["SessionStart", ""], ids=["exit-said", "exit-unsaid"])
async def test_a_receipt_sent_again_after_a_lost_answer_does_not_settle_the_next_giving(
        repo, isolated_home, exit_event):
    """The prompt answer that gave the line again never reached its hook, so the old receipt comes again."""
    from .test_transcript_confirm import _shown, _transcript

    now = utc_now()
    stub = _start_only()
    start = await ledger.pending(repo, request(source="resume"), registry=[stub], now=now)
    path = _transcript(isolated_home, [_shown("[AI Team OS] something else", now + timedelta(seconds=1))])
    lost = await ledger.pending(repo, request(
        event="UserPromptSubmit", local_records=_emitted(start.delivery_ids, "SessionStart"),
    ).model_copy(update={"transcript_path": str(path)}), registry=[stub], now=now + timedelta(seconds=5))
    assert "3 installed" in lost.user_text, "not in the transcript: given again"
    resent = ({"local_records": _emitted(start.delivery_ids, exit_event)} if exit_event
              else {"emitted": start.delivery_ids})
    await ledger.pending(repo, request(event="PostToolUse", **resent), registry=[stub],
                         now=now + timedelta(seconds=10))
    (row,) = await repo.list_notice_deliveries(session_id="s1")
    assert row.emitted_at is None and row.confirmed_at is None, "that receipt is the first giving's"
    again = await ledger.pending(repo, request(event="UserPromptSubmit"), registry=[stub],
                                 now=now + timedelta(seconds=70))
    assert "3 installed" in again.user_text, "the giving nobody wrote comes back after a minute"


async def test_a_line_no_one_could_check_is_not_delivered_for_the_whole_range(repo):
    """Codex keeps no transcript to check a resume line against: a guess holds for its session only."""
    now = utc_now()
    stub = _legacy()
    first = await ledger.pending(repo, request(host="codex", source="resume", session="a"), registry=[stub], now=now)
    assert first.delivery_ids
    prompt = await ledger.pending(repo, request(
        host="codex", event="UserPromptSubmit", session="a", local_records=_emitted(first.delivery_ids, "SessionStart"),
    ), registry=[stub], now=now + timedelta(seconds=5))
    assert prompt.user_text == "", "not repeated where it may have been shown"
    (row,) = await repo.list_notice_deliveries(session_id="a")
    assert row.emitted_at is not None and row.confirmed_at is None, "written, never proven shown"
    later = await ledger.pending(repo, request(host="codex", event="UserPromptSubmit", session="a"),
                                 registry=[stub], now=now + timedelta(seconds=90))
    assert later.user_text == ""
    other = await ledger.pending(repo, request(host="codex", session="b"), registry=[stub],
                                 now=now + timedelta(seconds=95))
    assert other.delivery_ids, "another session of the range still gets it"
