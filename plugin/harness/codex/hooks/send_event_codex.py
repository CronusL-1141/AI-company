#!/usr/bin/env python3
"""Observe Codex events without changing the host's tool outcome.

Counters contain only state names and integers; invocation rows add sanitized
identifiers, timing and reason codes. When the counter database is available
an invocation is committed before reading stdin, so a killed sender remains
visible in the denominator. A skipped counter write is reported on stderr.
Set AITEAM_CODEX_STATE_DIR to isolate diagnostics from user-level counters.
"""

# ruff: noqa: E402
from __future__ import annotations

from time import monotonic

# Reserve time for the interpreter and installed shim before this line, and
# for process exit after the last counter write. The host still enforces 5s.
_PROCESS_STARTED = monotonic()

import contextlib
import io
import json
import os
import re
import signal
import sqlite3
import sys
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import FrameType

_STATES = ("invoked", "inert_dropped", "posted", "post_unreachable", "error")
_TOOL_EVENTS = ("PreToolUse", "PostToolUse")
_OS_PREFIXES = ("mcp__ai_team_os__", "mcp__ai-team-os__")
_WORK_BUDGET = 3.6
# Keep some of the stage for the actual transaction after lock acquisition.
_COUNTER_BUDGET = 0.85
_COUNTER_LOCK_TIMEOUT = 0.7
_EXTRA_ESSENTIAL_FIELDS = frozenset({
    "harness", "agent_id", "agent_type", "timestamp", "parent_thread_id",
    "source_observed_at", "codex_home_dir", "codex_parent_pid",
})


class _HookDeadlineError(TimeoutError):
    """A stage used up its share of the invocation's wall time."""


def _on_alarm(_signum: int, _frame: FrameType | None) -> None:
    raise _HookDeadlineError("timed out")


class HookDeadline:
    """Absolute cutoff for one phase of the short-lived Codex observer."""

    def __init__(self, end: float):
        self.end = end

    def cap(self, seconds: float) -> HookDeadline:
        return HookDeadline(min(self.end, monotonic() + seconds))

    def remaining(self) -> float:
        remaining = self.end - monotonic()
        if remaining <= 0:
            raise _HookDeadlineError("timed out")
        return remaining

    @contextlib.contextmanager
    def enforce(self) -> Iterator[None]:
        """Use a wall timer because socket timeouts only bound idle reads."""
        if not hasattr(signal, "setitimer"):
            # The installed adapter requires POSIX. Direct invocation on other
            # platforms keeps the socket and SQLite timeouts.
            self.remaining()
            yield
            return

        previous = signal.signal(signal.SIGALRM, _on_alarm)
        try:
            signal.setitimer(signal.ITIMER_REAL, self.remaining())
            yield
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)

    @contextlib.contextmanager
    def write_transaction(self, path: Path, *, lock_timeout: float) -> Iterator[sqlite3.Connection]:
        """Give lock acquisition and commit the time left in this phase."""
        with self.enforce():
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            wait = min(lock_timeout, self.remaining())
            with contextlib.closing(sqlite3.connect(path, timeout=wait)) as connection:
                with connection:
                    connection.execute("BEGIN IMMEDIATE")
                    # Python signals do not preempt SQLite's C busy handler.
                    wait_ms = int(1000 * min(lock_timeout, self.remaining()))
                    connection.execute(f"PRAGMA busy_timeout = {wait_ms}")
                    yield connection
                    wait_ms = int(1000 * min(lock_timeout, self.remaining()))
                    connection.execute(f"PRAGMA busy_timeout = {wait_ms}")


def _counter_path() -> Path:
    override = os.environ.get("AITEAM_CODEX_STATE_DIR")
    if override:
        return Path(override) / "hook-counts.sqlite3"
    root = os.environ.get("XDG_STATE_HOME")
    base = Path(root) if root else Path.home() / ".local" / "state"
    return base / "ai-team-os" / "codex" / "hook-counts.sqlite3"


def _label(value: object) -> str:
    """Keep identifiers only, never arbitrary payload text or filesystem paths."""
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", value):
        return value
    return ""


def _diagnostic(message: str) -> None:
    # Do not include exception messages: these may contain user paths.
    with contextlib.suppress(OSError):
        sys.stderr.write(f"[aiteam-codex-hook] {message}\n")


def _ensure_counter_tables(connection: sqlite3.Connection) -> None:
    connection.execute(
        "CREATE TABLE IF NOT EXISTS counters "
        "(state TEXT PRIMARY KEY, count INTEGER NOT NULL CHECK(count >= 0))"
    )
    rows = connection.execute("SELECT state, count FROM counters").fetchall()
    if any(
        name not in _STATES or type(count) is not int or count < 0
        for name, count in rows
    ) or (rows and {name for name, _ in rows} != set(_STATES)):
        raise ValueError("Invalid counter contents")
    if not rows:
        connection.executemany(
            "INSERT INTO counters(state, count) VALUES (?, 0)",
            [(name,) for name in _STATES],
        )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS invocations ("
        "call_id TEXT PRIMARY KEY, event TEXT NOT NULL, session_id TEXT NOT NULL, "
        "agent_id TEXT NOT NULL, tool_name TEXT NOT NULL, status TEXT NOT NULL, "
        "started_at TEXT NOT NULL, finished_at TEXT, elapsed_ms INTEGER, "
        "reason_code TEXT NOT NULL, exception_class TEXT NOT NULL)"
    )


def _record(state: str, call_id: str, started: float, started_at: str, deadline: HookDeadline, *,
            event: str = "", payload: dict | None = None, reason: str = "", exception: str = "") -> None:
    """Write counters and invocation rows atomically, and never reset corrupt data."""
    _diagnostic(state)
    stage = deadline.cap(_COUNTER_BUDGET)
    try:
        with stage.write_transaction(_counter_path(), lock_timeout=_COUNTER_LOCK_TIMEOUT) as connection:
            _ensure_counter_tables(connection)
            # A terminal write can recover the invocation if the first write
            # skipped a busy database. The primary key keeps recovery idempotent.
            inserted = connection.execute(
                "INSERT INTO invocations VALUES (?, ?, '', '', '', 'pending', "
                "?, NULL, NULL, '', '') ON CONFLICT(call_id) DO NOTHING",
                (call_id, _label(event), started_at),
            )
            if inserted.rowcount:
                connection.execute("UPDATE counters SET count = count + 1 WHERE state = 'invoked'")
            if state != "invoked":
                connection.execute("UPDATE counters SET count = count + 1 WHERE state = ?", (state,))
                metadata = payload or {}
                connection.execute(
                    "UPDATE invocations SET event=?, session_id=?, agent_id=?, tool_name=?, "
                    "status=?, finished_at=?, elapsed_ms=?, reason_code=?, exception_class=? "
                    "WHERE call_id=?",
                    (_label(event), _label(metadata.get("session_id")),
                     _label(metadata.get("agent_id")), _label(metadata.get("tool_name")),
                     state, datetime.now(UTC).isoformat(), max(0, round((monotonic() - started) * 1000)),
                     reason, _label(exception), call_id),
                )

    except _HookDeadlineError:
        _diagnostic(f"counter_write_skipped {state} budget")
    except sqlite3.Error as error:
        primary_code = getattr(error, "sqlite_errorcode", 0) & 0xff
        if primary_code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            _diagnostic(f"counter_write_skipped {state} busy")
        else:
            _diagnostic(f"counter_write_failed {type(error).__name__}")
    except Exception as error:
        _diagnostic(f"counter_write_failed {type(error).__name__}")


def _is_inert(event: str, payload: dict) -> bool:
    if event not in _TOOL_EVENTS:
        return False
    name = payload.get("tool_name", "")
    if not isinstance(name, str) or name.startswith(_OS_PREFIXES):
        return False
    return name == "update_plan" or name.startswith("mcp__codex_app__")


def _prepare_delivery(payload: dict) -> tuple[dict, dict, str]:
    import hook_core
    from codex_observation import enrich_payload, preserve_identity

    enriched = enrich_payload(payload, core=hook_core)
    trimmed = hook_core._trim_payload(enriched)
    # The queue home must survive the shared payload's 200-character truncation.
    trimmed["codex_home_dir"] = enriched["codex_home_dir"]
    trimmed = preserve_identity(trimmed, hook_core.ESSENTIAL_FIELDS, hook_core.MAX_PAYLOAD_BYTES)
    return enriched, trimmed, hook_core._get_api_url()


def _emit_unread_context(event: str, context: str, deadline: HookDeadline) -> None:
    if not context:
        return
    try:
        with deadline.enforce():
            from user_notice import emit

            emit("codex", event, model_text=context)
    except _HookDeadlineError:
        _diagnostic("unread_hint_budget_exhausted")
    except ImportError as error:
        _diagnostic(f"unread_hint_emit_failed {type(error).__name__}")


def main() -> None:
    source_observed_at = datetime.now(UTC).isoformat()
    parent_pid = os.getppid()
    call_id = uuid.uuid4().hex
    started = _PROCESS_STARTED
    finish_by = HookDeadline(started + _WORK_BUDGET)
    deliver_by = HookDeadline(finish_by.end - _COUNTER_BUDGET)
    event = sys.argv[1] if len(sys.argv) > 1 else ""
    _record("invoked", call_id, started, source_observed_at, deliver_by, event=event)
    state = "error"
    reason = "invalid_payload"
    exception = ""
    payload = None
    try:
        with deliver_by.enforce():
            # The host writes UTF-8, whatever the locale's code page.
            payload = json.loads(sys.stdin.buffer.read().decode("utf-8"))
            if not isinstance(payload, dict):
                payload = None
                raise ValueError("Expected an object")
            reason = "invalid_event"
            event = sys.argv[1] if len(sys.argv) > 1 else payload.get("hook_event_name")
            if not isinstance(event, str) or not event.strip():
                raise ValueError("Expected an event name")
            payload["hook_event_name"] = event
            # This dedicated entry declares observed provenance, not authentication.
            payload["harness"] = "codex"
            payload["source_observed_at"] = source_observed_at
            payload["codex_parent_pid"] = parent_pid
            inert = _is_inert(event, payload)
        if inert:
            state = "inert_dropped"
            reason = "inert_tool"
        else:
            reason = "sender_exception"
            # Shared modules log payload-derived details. Keep diagnostics
            # state-only and reserve stdout for the validated native output.
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                with deliver_by.enforce():
                    from codex_completion_delivery import post_event

                    payload, trimmed, api_url = _prepare_delivery(payload)
                delivery = post_event(
                    trimmed, api_url, _counter_path().parent, deadline=deliver_by,
                    extra_essential_fields=_EXTRA_ESSENTIAL_FIELDS,
                )
            state, reason = delivery.state, delivery.reason
            _emit_unread_context(event, delivery.unread_context, deliver_by)
    except _HookDeadlineError as error:
        reason = "hook_budget_exhausted"
        exception = type(error).__name__
    except BaseException as error:
        state = "error"
        exception = type(error).__name__
    finally:
        _record(state, call_id, started, source_observed_at, finish_by, event=event, payload=payload,
                reason=reason, exception=exception)


if __name__ == "__main__":
    main()
