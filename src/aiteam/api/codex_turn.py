"""Bounded observations of a Codex root turn from its native session record."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO, Literal, TypeGuard
from uuid import UUID

import psutil

from aiteam.api import _codex_state, codex_homes, codex_windows
from aiteam.clock import ensure_utc, utc_now

_NATIVE_TAIL_BYTES = 200_000
_NATIVE_HEADER_BYTES = 65_536
# The accepted duration range of Codex's native clock.sleep (max: 12 hours).
_MAX_SLEEP_MS = 43_200_000

TurnState = Literal["running", "idle", "interrupted"]
_STATES: dict[str, TurnState] = {"task_started": "running", "task_complete": "idle", "turn_aborted": "interrupted"}


@dataclass(frozen=True)
class Turn:
    """The matched root's latest lifecycle and any unresolved native sleep request."""

    id: str
    state: TurnState
    started_at: datetime | None
    observed_at: datetime
    sleep_requested_ms: int | None = None
    queued: bool = False


@dataclass(frozen=True)
class _Lifecycle:
    id: object
    state: TurnState
    at: datetime
    started_at: datetime | None
    queued: bool = False


def record_lifecycle(path: Path, thread_id: str, now: datetime) -> tuple[str, datetime] | None:
    """Read the historical status for a record already registered by the hook."""
    try:
        with path.open("rb") as stream:
            records = _record_tail(stream, thread_id)
        turn = _latest(records, now) if records is not None else None
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return None
    if turn is None:
        return None
    return ("busy" if turn.state == "running" else "idle"), turn.at


def observe(writer: codex_windows.WindowTarget) -> Turn | None:
    """Read one verified writer's current root. Call from a worker thread."""
    if (writer.codex_home is None or not writer.routing_known or not _uuid(writer.thread_id)
            or (writer.kind == "standalone" and not writer.window_unambiguous)):
        return None
    try:
        identity = codex_windows.verified_process(writer.pid, writer.process_start_token, native=True, live=True)
        path = _codex_state.read(identity.process, lambda db: _root_path(db, writer.thread_id),
                                 sqlite_home=writer.sqlite_home, recheck_open=True)
        sessions = writer.codex_home / "sessions"
        if path is None or not sessions.is_absolute():
            return None
        root = sessions.resolve(strict=True)
        path = _session_record(path, sessions, root, writer.thread_id)
        if path is None:
            return None
        with open(path, "rb", opener=_open_record) as stream:
            file = os.fstat(stream.fileno())
            if file.st_uid != os.getuid() or not stat.S_ISREG(file.st_mode):
                return None
            records = _record_tail(stream, writer.thread_id)
            if not _same_record(path, file) or not codex_homes.same_directory(sessions, root):
                return None
        observed_at = utc_now()
        if records is None:
            return None
        turn = _latest(records, observed_at)
        if turn is None or not _uuid(turn.id):
            return None
        requested = _pending_sleep(records, writer.thread_id, turn.id) if turn.state == "running" else None
        if codex_windows.verified_process(writer.pid, writer.process_start_token, native=True, live=True) != identity:
            return None
    except (psutil.Error, OSError, RuntimeError, ValueError, TypeError, KeyError):
        return None
    return Turn(turn.id, turn.state, turn.started_at, observed_at, requested, turn.queued)


def _uuid(value: object) -> TypeGuard[str]:
    if not isinstance(value, str) or len(value) != 36:
        return False
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def _root_path(db: sqlite3.Connection, thread_id: str) -> Path | None:
    row = db.execute(
        "SELECT substr(rollout_path, 1, 4097) FROM threads WHERE id = ? AND archived = 0 "
        "AND (thread_source IS NULL OR thread_source = 'user') AND attached_thread_parent_id IS NULL",
        (thread_id,),
    ).fetchone()
    if row is None or not isinstance(row[0], str) or len(row[0]) > 4096:
        return None
    return Path(row[0])


def _session_record(path: Path, sessions: Path, root: Path, thread_id: str) -> Path | None:
    # Codex may store the physical rollout path even when the account links
    # its sessions directory. Only that prefix may be an alias.
    if path.is_relative_to(sessions):
        path = root / path.relative_to(sessions)
    if (path.is_relative_to(root) and path.name.startswith("rollout-")
            and path.name.endswith(f"-{thread_id}.jsonl") and path.resolve(strict=True) == path):
        return path
    return None


def _open_record(path: str, flags: int) -> int:
    return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)


def _same_record(path: Path, original: os.stat_result) -> bool:
    # Compare descriptors while the original inode is pinned, using the same no-follow open.
    with open(path, "rb", opener=_open_record) as current:
        return _signature(original) == _signature(os.fstat(current.fileno())) and path.resolve(strict=True) == path


def _signature(info: os.stat_result) -> tuple[int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _record_tail(stream: BinaryIO, thread_id: str) -> list[dict[str, Any]] | None:
    before = os.fstat(stream.fileno())
    first = stream.readline(_NATIVE_HEADER_BYTES + 1)
    if len(first) > _NATIVE_HEADER_BYTES or not first.endswith(b"\n"):
        return None
    header = json.loads(first)
    if not isinstance(header, dict) or header.get("type") != "session_meta":
        return None
    payload = header.get("payload")
    if not isinstance(payload, dict) or payload.get("id") != thread_id:
        return None
    offset = max(0, before.st_size - _NATIVE_TAIL_BYTES)
    stream.seek(offset)
    tail = stream.read(_NATIVE_TAIL_BYTES)
    if not tail.endswith(b"\n") or _signature(before) != _signature(os.fstat(stream.fileno())):
        return None
    lines = tail.splitlines()
    # The bounded seek may bisect the first record.
    if offset:
        lines = lines[1:]
    records = [json.loads(line) for line in lines if line.strip()]
    return records if all(isinstance(record, dict) for record in records) else None


def _latest(records: list[dict[str, Any]], now: datetime) -> _Lifecycle | None:
    latest = None
    previous = None
    current_turn = None
    started_at = None
    for record in records:
        payload = record.get("payload")
        if record.get("type") != "event_msg" or not isinstance(payload, dict):
            continue
        state = _STATES.get(payload.get("type"))
        if state is None:
            continue
        timestamp = datetime.fromisoformat(record["timestamp"])
        if timestamp.tzinfo is None:
            return None
        timestamp = ensure_utc(timestamp)
        if timestamp > now or (previous is not None and timestamp < previous):
            return None
        previous = timestamp
        turn_id = payload.get("turn_id")
        if state == "running":
            current_turn = turn_id
            started_at = timestamp
        elif current_turn and turn_id and turn_id != current_turn:
            continue  # a delayed completion does not end a newer turn
        attribution = payload.get("turn_attribution")
        queued = (state == "running" and isinstance(attribution, dict)
                  and attribution.get("turn_trigger") == "queue" and attribution.get("turn_id") == turn_id)
        latest = _Lifecycle(turn_id, state, timestamp, started_at, queued)
    return latest


def _pending_sleep(records: list[dict[str, Any]], thread_id: str, turn_id: str) -> int | None:
    """Match one unfinished clock request, without treating the call as a running timer."""
    finished: set[str] = set()
    requested = None
    for record in reversed(records):
        payload = record.get("payload")
        if not isinstance(payload, dict):
            continue
        event = payload.get("type")
        if record.get("type") == "event_msg":
            if event == "task_started":
                return requested if payload.get("turn_id") == turn_id else None
            item = payload.get("item")
            if (event == "item_completed" and payload.get("thread_id") == thread_id
                    and payload.get("turn_id") == turn_id and isinstance(item, dict)
                    and item.get("type") == "Extension" and item.get("kind") == "clock.sleep"
                    and isinstance(item.get("id"), str)):
                finished.add(item["id"])
            continue
        call_id = payload.get("call_id")
        if record.get("type") != "response_item" or not isinstance(call_id, str) or not call_id:
            continue
        if event == "function_call_output":
            finished.add(call_id)
        if (event == "function_call" and payload.get("namespace") == "clock"
                and payload.get("name") == "sleep" and call_id not in finished):
            duration = _sleep_duration(payload.get("arguments"))
            if duration is not None:
                if requested is not None:
                    return None
                requested = duration
    return None


def _sleep_duration(raw: object) -> int | None:
    if not isinstance(raw, str):
        return None
    try:
        fields = json.loads(raw, object_pairs_hook=tuple)
    except (ValueError, RecursionError):
        return None
    if not isinstance(fields, tuple) or len(fields) != 1:
        return None
    (key, duration), = fields
    return duration if key == "duration_ms" and type(duration) is int and 1 <= duration <= _MAX_SLEEP_MS else None
