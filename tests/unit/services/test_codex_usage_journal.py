"""Synthetic native files exercise loss, attribution, and privacy boundaries."""

import json
import sqlite3
import time

import pytest

from aiteam.services.codex_usage_journal import scan_journal_file
from aiteam.services.codex_usage_sources import SourceSweep, source_namespace


def encode(*rows):
    return b"".join(json.dumps(row).encode() + b"\n" for row in rows)


def ledger(response="response-1", **fields):
    return {"timestamp": "2026-09-15T03:00:00Z", "type": "token_usage_record", "payload": {
        "response_id": response, "usage": {"input_tokens": 123, "output_tokens": 7}, **fields,
    }}


def source(tmp_path, content):
    path = tmp_path / "sessions" / "one.jsonl"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(content)
    return path


def scan(path, previous=None, **kwargs):
    return scan_journal_file(path, source_namespace(path.parent.parent), previous, **kwargs)


def test_unknown_model_provider_and_legacy_retain_only_known_facts(tmp_path):
    sentinel = "PRIVATE MESSAGE AND SECRET"
    path = source(tmp_path, encode(
        {"type": "session_meta", "payload": {"id": "session-1", "instructions": sentinel}},
        # A count before the file's first response record (an older version's) is usage.
        {"type": "event_msg", "payload": {"type": "token_count", "info": {
            "total_token_usage": {"input_tokens": 123}, "last_token_usage": {"output_tokens": 7},
            "access_token": sentinel,
        }}},
        ledger(usage={"input_tokens": 123, "output_tokens": -1, "total_tokens": 130, "password": sentinel},
               text=sentinel, tool_arguments={"secret": sentinel}),
        ledger("custom", model_provider="third-party", model="future-model"),
    ))
    batch = scan(path)
    legacy, first, custom = batch.observations
    assert first.model is None and first.provider is None
    assert first.usage.input_tokens == 123 and first.usage.total_tokens == 130
    assert first.usage.output_tokens is None
    assert "invalid_tokens" in first.diagnostics
    assert legacy.kind == "legacy" and legacy.response_id is None
    assert legacy.total_token_usage.input_tokens == 123 and legacy.last_token_usage.output_tokens == 7
    assert custom.provider == "third-party" and custom.model == "future-model"
    serialized = batch.model_dump_json()
    assert sentinel not in serialized and "password" not in serialized and "access_token" not in serialized
    assert "tool_arguments" not in serialized and "instructions" not in serialized


def test_matching_turn_context_is_the_only_model_fallback(tmp_path):
    path = source(tmp_path, encode(
        {"type": "turn_context", "payload": {"turn_id": "turn-1", "model": "gpt-6-astra"}},
        ledger("match", turn_id="turn-1"), ledger("different", turn_id="turn-2"),
        ledger("explicit", turn_id="turn-2", model="gpt-5.5"), ledger("absent"),
    ))
    facts = scan(path).observations
    assert [(row.model, row.model_source) for row in facts] == [
        ("gpt-6-astra", "matching_turn_context"), (None, None), ("gpt-5.5", "payload"), (None, None),
    ]


def test_partial_tail_completes_and_old_timestamp_append_is_saved(tmp_path):
    first = encode(ledger("first"))
    late = ledger("late")
    late["timestamp"] = "2020-01-01T00:00:00Z"
    tail = encode(late)
    path = source(tmp_path, first + tail[:70])
    batch = scan(path)
    assert batch.cursor.offset == len(first) and batch.cursor.status == "partial_tail"
    assert [row.response_id for row in batch.observations] == ["first"]
    path.write_bytes(first + tail)
    second = scan(path, batch.cursor)
    assert second.cursor.offset == path.stat().st_size
    assert [row.response_id for row in second.observations] == ["late"]
    assert second.observations[0].occurred_at.year == 2020
    assert scan(path, second.cursor).observations == []


def test_malformed_complete_line_is_a_digest_and_does_not_lose_later_usage(tmp_path):
    path = source(tmp_path, b'{"secret":"DO NOT SAVE",BROKEN}\n' + encode(ledger(response=None)))
    batch = scan(path)
    assert len(batch.observations) == 2
    assert batch.observations[0].diagnostics == ["invalid_json"]
    assert "missing_response_id" in batch.observations[1].diagnostics
    assert "DO NOT SAVE" not in batch.model_dump_json()
    assert batch.cursor.offset == path.stat().st_size


def test_copy_and_archive_keep_fact_ids_while_rewrites_preserve_generations(tmp_path):
    path = source(tmp_path, encode(ledger("original")))
    first = scan(path)
    archive = tmp_path / "archived_sessions"
    archive.mkdir()
    moved = archive / path.name
    path.rename(moved)
    assert scan(moved, first.cursor).observations == []
    copied = tmp_path / "sessions" / "copied.jsonl"
    copied.write_bytes(moved.read_bytes())
    copy = scan(copied)
    assert copy.cursor.source_id != first.cursor.source_id
    assert copy.observations[0].observation_id == first.observations[0].observation_id
    moved.write_bytes(encode(ledger("changed")))
    rewritten = scan(moved, first.cursor)
    assert rewritten.cursor.generation == first.cursor.generation + 1
    assert rewritten.observations[0].response_id == "changed"
    assert rewritten.observations[0].observation_id != first.observations[0].observation_id


def test_sweep_distinguishes_logs_and_agrees_with_the_open_journal(tmp_path):
    first = source(tmp_path, encode(ledger("first")))
    second = first.with_name("two.jsonl")
    second.write_bytes(encode(ledger("second")))

    sweep = SourceSweep(tmp_path)
    discovered = {found.path: found.source_id for found in sweep.advance(float("inf"))}
    assert set(discovered) == {first, second}
    assert discovered[first] != discovered[second]
    assert scan(first).cursor.source_id == discovered[first]
    assert scan(second).cursor.source_id == discovered[second]


def test_oversized_line_advances_in_bounded_chunks_without_its_body(tmp_path):
    path = source(tmp_path, b'{"text":"' + b"PRIVATE" * 3000 + b'"}\n' + encode(ledger("after-large")))
    cursor = None
    facts = []
    partial_seen = False
    for _ in range(50):
        batch = scan(path, cursor, max_line_bytes=1024, max_bytes=18000)
        assert batch.bytes_read <= 18000
        facts.extend(batch.observations)
        cursor = batch.cursor
        if cursor.pending_bytes:
            partial_seen = True
            assert cursor.offset == 0
        if cursor.offset == path.stat().st_size:
            break
    assert partial_seen
    assert [fact.kind for fact in facts] == ["diagnostic", "ledger"]
    assert facts[0].diagnostics == ["oversized_line"]
    assert facts[1].response_id == "after-large"
    assert "PRIVATE" not in cursor.model_dump_json()
    assert "PRIVATE" not in "".join(fact.model_dump_json() for fact in facts)


def test_a_sweep_resumes_across_small_budgets_and_skips_links_below_the_log_directories(tmp_path):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    for number in range(6):
        (sessions / f"{number}.jsonl").write_bytes(encode(ledger(str(number))))
    other = tmp_path / "auth.json"
    other.write_text("PRIVATE")
    (sessions / "secret.jsonl").symlink_to(other)
    (tmp_path / "archived_sessions").mkdir()
    (tmp_path / "archived_sessions" / "old.jsonl").write_bytes(encode(ledger("old")))
    sweep = SourceSweep(tmp_path)
    names, steps = set(), 0
    while not sweep.finished:
        names.update(found.path.name for found in sweep.advance(deadline=time.monotonic()))  # one entry a step
        steps += 1
    assert steps > 7 and sweep.found and not sweep.unreadable
    assert names == {f"{number}.jsonl" for number in range(6)} | {"old.jsonl"}


def test_tier_payload_wins_and_explicit_null_clears_with_cache_counters(tmp_path):
    path = source(tmp_path, encode(
        {"type": "session_meta", "payload": {"id": "session-1", "service_tier": "fast"}},
        ledger("inherited"),
        ledger("explicit", service_tier="flex", usage={
            "input_tokens": 123, "cached_input_tokens": 101, "cache_write_input_tokens": 17,
        }),
        ledger("cleared", service_tier=None),
    ))
    inherited, explicit, cleared = scan(path).observations
    assert (inherited.service_tier, inherited.service_tier_source) == ("fast", "session_meta")
    assert (explicit.service_tier, explicit.service_tier_source) == ("flex", "payload")
    assert explicit.usage.cached_input_tokens == 101
    assert explicit.usage.cache_write_input_tokens == 17
    assert explicit.usage.input_tokens == 123
    assert (cleared.service_tier, cleared.service_tier_source) == (None, "payload")
    assert "missing_service_tier" in cleared.diagnostics


def test_fresh_scan_and_rewrite_keep_thread_tier_before_any_turn(tmp_path):
    def settings(tier):
        return {"type": "event_msg", "payload": {"type": "thread_settings_applied", "thread_settings": {
            "service_tier": tier,
        }}}

    path = source(tmp_path, encode(settings("priority"), ledger("first")))
    first = scan(path)
    assert first.cursor.context.turn_context_seen is False
    assert first.observations[0].service_tier == "priority"
    path.write_bytes(encode(settings("flex"), ledger("rewritten")))
    second = scan(path, first.cursor)
    assert second.cursor.generation == first.cursor.generation + 1
    assert second.cursor.context.turn_context_seen is False
    assert second.observations[0].service_tier == "flex"
    assert second.observations[0].service_tier_source == "thread_settings"


def test_turn_tier_snapshot_survives_cursor_reopen_and_later_settings(tmp_path):
    from aiteam.types import CodexUsageSourceCursor

    path = source(tmp_path, encode(
        {"type": "event_msg", "payload": {"type": "thread_settings_applied", "thread_settings": {
            "service_tier": "fast",
        }}},
        {"type": "turn_context", "payload": {"turn_id": "first", "model": "gpt-6-astra"}},
    ))
    saved_cursor = scan(path).cursor.model_dump_json()
    with path.open("ab") as stream:
        stream.write(encode(
            {"type": "event_msg", "payload": {"type": "thread_settings_applied", "thread_settings": {
                "service_tier": "flex",
            }}},
            ledger("still-first", turn_id="first"),
            ledger("other-turn", turn_id="unknown"),
            ledger("no-turn"),
            {"type": "turn_context", "payload": {"turn_id": "second", "model": "gpt-6-astra"}},
            ledger("second", turn_id="second"),
        ))
    reopened = CodexUsageSourceCursor.model_validate_json(saved_cursor)
    batch = scan(path, reopened)
    assert [(row.service_tier, row.service_tier_source) for row in batch.observations] == [
        ("fast", "thread_settings"), (None, None), (None, None), ("flex", "thread_settings"),
    ]
    assert batch.cursor.context.thread_service_tier == "flex"
    assert batch.cursor.context.service_tier_turn_id == "second"
    assert scan(path, CodexUsageSourceCursor.model_validate_json(batch.cursor.model_dump_json())).observations == []


def test_explicit_turn_tier_only_matches_its_own_turn_and_null_does_not_fallback(tmp_path):
    path = source(tmp_path, encode(
        {"type": "session_meta", "payload": {"service_tier": "fast"}},
        {"type": "turn_context", "payload": {"turn_id": "first", "service_tier": "priority"}},
        ledger("matching", turn_id="first"),
        ledger("mismatch", turn_id="another"),
        {"type": "turn_context", "payload": {"turn_id": "second", "service_tier": None}},
        ledger("null-turn", turn_id="second"),
        ledger("override-null", turn_id="second", service_tier="flex"),
    ))
    facts = scan(path).observations
    assert [(row.service_tier, row.service_tier_source) for row in facts] == [
        ("priority", "matching_turn_context"), (None, None),
        (None, "matching_turn_context"), ("flex", "payload"),
    ]
    assert "missing_service_tier" in facts[1].diagnostics
    assert "missing_service_tier" in facts[2].diagnostics


def test_null_settings_clears_session_tier_and_absent_settings_preserves_null(tmp_path):
    path = source(tmp_path, encode(
        {"type": "session_meta", "payload": {"service_tier": "fast"}},
        {"type": "event_msg", "payload": {"type": "thread_settings_applied", "thread_settings": {
            "service_tier": None,
        }}},
        {"type": "event_msg", "payload": {"type": "thread_settings_applied", "thread_settings": {
            "model_provider_id": "openai",
        }}},
        ledger("null-settings"),
    ))
    fact = scan(path).observations[0]
    assert (fact.service_tier, fact.service_tier_source) == (None, "thread_settings")
    assert "missing_service_tier" in fact.diagnostics


def test_bad_json_resets_both_thread_and_turn_tier_context(tmp_path):
    prefix = encode(
        {"type": "session_meta", "payload": {"service_tier": "fast"}},
        {"type": "turn_context", "payload": {"turn_id": "first", "service_tier": "priority"}},
    )
    path = source(tmp_path, prefix + b'{BROKEN}\n' + encode(ledger("after-bad", turn_id="first")))
    batch = scan(path)
    assert batch.observations[0].diagnostics == ["invalid_json"]
    assert batch.observations[1].service_tier is None
    assert batch.observations[1].service_tier_source is None
    assert "missing_service_tier" in batch.observations[1].diagnostics
    assert batch.cursor.context.thread_service_tier is None
    assert batch.cursor.context.service_tier_turn_id is None


def test_old_cursor_without_tier_fields_keeps_tier_unknown(tmp_path):
    from aiteam.types import CodexUsageSourceCursor

    path = source(tmp_path, encode({"type": "turn_context", "payload": {"turn_id": "first"}}))
    old = scan(path).cursor.model_dump(mode="json")
    old["context"] = {"turn_id": "first"}
    reopened = CodexUsageSourceCursor.model_validate(old)
    with path.open("ab") as stream:
        stream.write(encode(ledger("after-old-cursor", turn_id="first")))
    fact = scan(path, reopened).observations[0]
    assert fact.service_tier is None and fact.service_tier_source is None
    assert "missing_service_tier" in fact.diagnostics



def test_unidentified_turn_cannot_recover_tier_from_thread_settings(tmp_path):
    path = source(tmp_path, encode(
        {"type": "session_meta", "payload": {"service_tier": "fast"}},
        {"type": "turn_context", "payload": {"service_tier": None}},
        ledger("unidentified"),
    ))
    fact = scan(path).observations[0]
    assert fact.service_tier is None and fact.service_tier_source is None
    assert "missing_service_tier" in fact.diagnostics


@pytest.mark.parametrize("legacy_context", [False, True], ids=["current-context", "legacy-context"])
async def test_unidentified_turn_rejects_later_tier_after_repository_reopen(tmp_path, legacy_context):
    from aiteam.storage.codex_usage_journal import CodexUsageJournalRepository
    from aiteam.storage.connection import get_session
    from aiteam.storage.engine_pool import engine_pool
    from aiteam.storage.models import CodexUsageSourceCursorModel

    path = source(tmp_path, encode(
        {"type": "session_meta", "payload": {"id": "session-1", "model_provider": "openai"}},
        {"type": "turn_context", "payload": {"model": "gpt-6-astra"}},
    ))
    url = f"sqlite+aiosqlite:///{tmp_path / 'journal.db'}"
    repository = CodexUsageJournalRepository(url)
    try:
        await repository.init_db()
        batch = scan(path)
        assert await repository.commit_batch(batch)
        if legacy_context:
            # Emulate a persisted cursor from before turn presence was recorded.
            async with get_session(url) as session:
                row = await session.get(CodexUsageSourceCursorModel, batch.cursor.source_id)
                payload = dict(row.payload)
                payload["context"] = dict(payload["context"])
                payload["context"].pop("turn_context_seen", None)
                row.payload = payload
        await engine_pool.get_engine(url).dispose()
        reopened = CodexUsageJournalRepository(url)
        cursor = await reopened.get_cursor(batch.cursor.source_id)
        with path.open("ab") as stream:
            stream.write(encode(
                {"type": "event_msg", "payload": {"type": "thread_settings_applied", "thread_settings": {
                    "service_tier": "priority",
                }}},
                ledger("after-settings", model="gpt-6-astra"),
            ))
        assert await reopened.commit_batch(scan(path, cursor))
        await engine_pool.get_engine(url).dispose()
        verified = CodexUsageJournalRepository(url)
        [fact] = await verified.list_observations()
        assert fact.service_tier is None and fact.service_tier_source is None
        assert "missing_service_tier" in fact.diagnostics
        saved = await verified.get_cursor(batch.cursor.source_id)
        assert saved.context.turn_context_seen is (None if legacy_context else True)
        assert scan(path, saved).observations == []
    finally:
        await engine_pool.get_engine(url).dispose()


def native(kind, payload, *, ordinal=1, timestamp="2026-09-15T03:00:00Z"):
    """A row in the native field order: timestamp, ordinal, type, payload."""
    return {"timestamp": timestamp, "ordinal": ordinal, "type": kind, "payload": payload}


def scan_all(path, **budget):
    cursor, facts = None, []
    for _ in range(100):
        batch = scan(path, cursor, **budget)
        facts.extend(batch.observations)
        cursor = batch.cursor
        if cursor.offset == path.stat().st_size and not cursor.pending_bytes:
            return facts, cursor
    raise AssertionError("scan did not finish")


@pytest.mark.parametrize("bulk", [
    native("compacted", {"message": "PRIVATE" * 400}),
    native("response_item", {"type": "custom_tool_call_output", "output": "PRIVATE" * 400}),
    native("event_msg", {"type": "item_completed", "item": "PRIVATE" * 400}),
], ids=["compacted", "tool-output", "item-completed"])
def test_oversized_bulk_lines_keep_the_session_context_of_later_facts(tmp_path, bulk):
    path = source(tmp_path, encode(
        native("session_meta", {"id": "session-1", "model_provider": "openai"}),
        native("turn_context", {"turn_id": "turn-1", "model": "gpt-6-astra"}),
        bulk, ledger("after-bulk", turn_id="turn-1", thread_id="session-1"),
    ))
    facts, cursor = scan_all(path, max_line_bytes=1024, max_bytes=18000)
    # Long sessions write such lines constantly: they must not erase attribution.
    assert [fact.kind for fact in facts] == ["ledger"]
    fact = facts[0]
    assert (fact.session_id, fact.provider, fact.model) == ("session-1", "openai", "gpt-6-astra")
    assert cursor.pending_kind is None and "PRIVATE" not in cursor.model_dump_json()


@pytest.mark.parametrize("bulk", [
    native("session_meta", {"id": "replacement", "instructions": "PRIVATE" * 400}),
    native("event_msg", {"type": "token_count", "info": {"pad": "PRIVATE" * 400}}),
    native("event_msg", {"pad": "PRIVATE" * 400}),
    {"unrecognised": "PRIVATE" * 400},
], ids=["session-meta", "token-count", "unknown-event", "unknown-row"])
def test_oversized_lines_that_could_change_the_context_still_reset_it(tmp_path, bulk):
    path = source(tmp_path, encode(
        native("session_meta", {"id": "session-1", "model_provider": "openai"}), bulk, ledger("after"),
    ))
    facts, _ = scan_all(path, max_line_bytes=1024, max_bytes=18000)
    assert [fact.kind for fact in facts] == ["diagnostic", "ledger"]
    assert facts[0].diagnostics == ["oversized_line"]
    assert facts[1].session_id is None and facts[1].provider is None


def test_session_and_tier_evidence_travel_with_each_fact(tmp_path):
    path = source(tmp_path, encode(
        native("session_meta", {"id": "child", "model_provider": "openai", "source": "exec",
                                "parent_thread_id": "parent"}, timestamp="2026-09-15T03:00:00Z"),
        native("turn_context", {"turn_id": "first", "model": "gpt-6-astra"}, timestamp="2026-09-15T03:00:01Z"),
        ledger("absent", turn_id="first"),
        native("event_msg", {"type": "thread_settings_applied", "thread_settings": {
            "model_provider_id": "openai", "service_tier": None}}, timestamp="2026-09-15T03:00:02Z"),
        native("turn_context", {"turn_id": "second", "model": "gpt-6-astra"}, timestamp="2026-09-15T03:00:03Z"),
        ledger("explicit-null", turn_id="second"),
        ledger("other-turn", turn_id="unknown"),
    ))
    absent, explicit_null, other = scan(path).observations
    for fact in (absent, explicit_null, other):
        assert (fact.session_source, fact.session_child, fact.first_turn_id) == ("exec", True, "first")
        assert fact.session_started_at.isoformat() == "2026-09-15T03:00:00+00:00"
    assert absent.provider_evidence_at.isoformat() == "2026-09-15T03:00:00+00:00"
    assert explicit_null.provider_evidence_at.isoformat() == "2026-09-15T03:00:02+00:00"
    # Presence: proven absent, explicit null frozen into the turn, unknown for another turn.
    assert (absent.service_tier_present, explicit_null.service_tier_present, other.service_tier_present) == (
        False, True, None,
    )


def test_a_cursor_saved_before_the_evidence_fields_never_invents_them(tmp_path):
    from aiteam.types import CodexUsageContext

    path = source(tmp_path, encode(
        native("session_meta", {"id": "session-1", "model_provider": "openai", "source": "exec"}),
        native("turn_context", {"turn_id": "turn-1", "model": "gpt-6-astra"}),
    ))
    batch = scan(path)
    old = batch.cursor.model_copy(update={"context": CodexUsageContext.model_validate(
        batch.cursor.context.model_dump(include={"session_id", "provider", "turn_id", "model", "turn_context_seen",
                                                  "usage_seen", "service_tier_turn_id"}),
    )})
    path.write_bytes(path.read_bytes() + encode(native("turn_context", {"turn_id": "turn-2", "model": "m"}),
                                                ledger("later", turn_id="turn-2")))
    (fact,) = scan(path, old).observations
    assert fact.session_id == "session-1"
    assert (fact.first_turn_id, fact.session_child, fact.service_tier_present, fact.provider_evidence_at) == (
        None, None, None, None,
    )


def test_counts_after_a_response_record_keep_only_their_windows_across_scans(tmp_path):
    windows = {"limit_id": "codex", "primary": {"used_percent": 1.0, "window_minutes": 10080, "resets_at": 1900000000}}
    count = {"type": "event_msg", "payload": {"type": "token_count", "rate_limits": windows,
                                               "info": {"total_token_usage": {"input_tokens": 5}}}}
    path = source(tmp_path, encode(
        {"type": "session_meta", "payload": {"id": "session-1"}}, count, ledger("a"), count, ledger("b"), count))
    # One observation per scan: the file's state is carried by the cursor from scan to scan.
    facts, cursor = scan_all(path, max_observations=1)
    assert [(fact.kind, fact.response_id) for fact in facts] == [("legacy", None), ("ledger", "a"), ("ledger", "b")]
    assert cursor.context.ledger_seen is True


# The cursor fields of the last release (v1.19.0). It validates a saved cursor with
# unknown fields forbidden: after a downgrade it reads only cursors within these.
RELEASED_CURSOR_FIELDS = {
    "source_namespace", "source_id", "revision", "generation", "offset", "chain_sha256", "checkpoint_sha256",
    "prefix_sha256", "prefix_length", "pending_bytes", "pending_sha256", "pending_kind", "context", "status",
    "checked_at", "source_size", "source_mtime_ns",
}
RELEASED_CONTEXT_FIELDS = {
    "session_id", "parent_thread_id", "provider", "turn_id", "turn_context_seen", "initial_settings_turn_at",
    "usage_seen", "model", "service_tier", "service_tier_source", "service_tier_turn_id", "thread_service_tier",
    "thread_service_tier_source", "provider_evidence_at", "session_child", "session_source", "session_started_at",
    "first_turn_seen", "first_turn_id", "thread_service_tier_present", "service_tier_present", "awaiting_window",
}
RELEASED_PENDING_FIELDS = {"response_id", "occurred_at", "input_tokens", "output_tokens"}


async def test_a_saved_cursor_keeps_the_file_state_and_the_last_release_can_read_it(tmp_path):
    from aiteam.storage.codex_usage_journal import CodexUsageJournalRepository
    from aiteam.storage.engine_pool import engine_pool

    windows = {"limit_id": "codex", "primary": {"used_percent": 1.0, "window_minutes": 10080, "resets_at": 1900000000}}
    count = {"timestamp": "2026-09-15T03:00:01Z", "type": "event_msg", "payload": {
        "type": "token_count", "rate_limits": windows,
        "info": {"total_token_usage": {"input_tokens": 123},
                 "last_token_usage": {"input_tokens": 123, "output_tokens": 7}},
    }}
    path = source(tmp_path, encode({"type": "session_meta", "payload": {"id": "session-1"}}, ledger("a")))
    database = tmp_path / "journal.db"
    url = f"sqlite+aiosqlite:///{database}"
    try:
        await CodexUsageJournalRepository(url).init_db()
        batch = scan(path)
        assert batch.cursor.context.ledger_seen is True and batch.cursor.context.awaiting_window
        assert await CodexUsageJournalRepository(url).commit_batch(batch)
        await engine_pool.get_engine(url).dispose()

        with sqlite3.connect(database) as con:
            (payload,) = con.execute("SELECT payload FROM codex_usage_source_cursors").fetchone()
        saved = json.loads(payload)
        assert set(saved) <= RELEASED_CURSOR_FIELDS
        assert set(saved["context"]) <= RELEASED_CONTEXT_FIELDS
        assert all(set(item) <= RELEASED_PENDING_FIELDS for item in saved["context"]["awaiting_window"])

        cursor = await CodexUsageJournalRepository(url).get_cursor(batch.cursor.source_id)
        assert cursor == batch.cursor
        with path.open("ab") as stream:
            stream.write(encode(count))
        later = scan(path, cursor)
        assert later.observations == [] and later.windows  # the count after the record keeps only its windows
    finally:
        await engine_pool.get_engine(url).dispose()
