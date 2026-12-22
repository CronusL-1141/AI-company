"""Which arrival of one hook event is the second copy (aiteam.api.hook_copies)."""

from __future__ import annotations

import pytest

from aiteam.api.hook_copies import HookCopies, HookEntry
from aiteam.types import HarnessId

SCRIPT, HTTP = HookEntry.SCRIPT, HookEntry.HTTP
TOOL = {"hook_event_name": "PostToolUse", "session_id": "s1", "tool_use_id": "toolu_1", "tool_response": {"a": 1}}
STOP = {"hook_event_name": "Stop", "session_id": "s1", "stop_hook_active": False}


class Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def copies(clock) -> HookCopies:
    return HookCopies(clock)


@pytest.mark.parametrize("event", [TOOL, STOP], ids=["tool", "stop"])
@pytest.mark.parametrize(("first", "second"), [(SCRIPT, HTTP), (HTTP, SCRIPT)], ids=["script-first", "http-first"])
def test_the_other_entrys_arrival_is_the_copy(copies, event, first, second):
    assert not copies.is_copy(event, first)
    assert copies.is_copy(event, second)


def test_a_tool_event_is_known_by_its_call_whatever_each_entry_cut(copies, clock):
    assert not copies.is_copy(TOOL, HTTP)
    clock.now += 3600
    assert copies.is_copy({**TOOL, "tool_response": {"_truncated": True}}, SCRIPT)
    assert copies.is_copy(TOOL, HTTP), "Claude Code runs the http hook of a second registration too"
    assert not copies.is_copy({**TOOL, "hook_event_name": "PreToolUse"}, SCRIPT)
    assert not copies.is_copy({**TOOL, "session_id": "s2"}, SCRIPT)


def test_the_scripts_own_redelivery_is_left_to_the_receipts(copies):
    assert not copies.is_copy(TOOL, SCRIPT)
    assert not copies.is_copy(TOOL, SCRIPT)


def test_an_event_without_a_call_id_answers_for_one_copy_and_not_for_long(copies, clock):
    """Two Stops of a session can be equal byte for byte: each pair of arrivals is one of them."""
    assert [copies.is_copy(STOP, entry) for entry in (SCRIPT, HTTP, SCRIPT, HTTP)] == [False, True, False, True]
    # One registration only: every Stop is a new one.
    assert [copies.is_copy(STOP, HTTP) for _ in range(3)] == [False, False, False]
    clock.now += HookCopies.CONTENT_WINDOW_SECONDS + 1
    assert not copies.is_copy(STOP, SCRIPT)


def test_a_failed_handling_leaves_the_event_to_the_other_copy(copies):
    assert not copies.is_copy(TOOL, HTTP)
    copies.forget(TOOL)
    assert not copies.is_copy(TOOL, SCRIPT)


def test_codex_events_have_one_entry(copies):
    event = {**TOOL, "harness": HarnessId.CODEX}
    assert not copies.is_copy(event, SCRIPT) and not copies.is_copy(event, HTTP)


def test_the_memory_is_bounded(copies, monkeypatch):
    monkeypatch.setattr(HookCopies, "MAX_EVENTS", 2)
    events = [{**TOOL, "tool_use_id": f"toolu_{index}"} for index in range(3)]
    assert not any(copies.is_copy(event, HTTP) for event in events)
    assert [copies.is_copy(event, SCRIPT) for event in reversed(events)] == [True, True, False]
