#!/usr/bin/env python3
"""Backfill dispatch records (agent_dispatches) from the activity log. Dry run by default.

The tool-completion hook records every dispatch, wake and handback from the host's
structured receipt (aiteam.services.dispatch_capture). Calls made before that hook
existed only survive as activity rows, whose receipt is a dict printed and cut at
500 characters. This script reads those rows back, rebuilds the hook's payload as far
as the text allows, and runs it through the same ``dispatch_records`` the hook uses,
so titles, kinds and subjects follow one set of rules. Record ids derive from the
activity row (dispatch_capture.dispatch_id), so a row the hook already recorded, or a
second run, inserts nothing.

What the text gives back:
* Claude Code background dispatches print ``agentId`` before the prompt and keep it;
  foreground and team-member dispatches print the prompt first, so the id is often
  cut off. Those records have no subject and are paired with a child by time when
  read, like every Codex spawn (whose receipt never names the child).
* A wake is a SendMessage whose receipt carries ``resumedAgentId``.
* A handback is the subagent's own SubagentHandback call; its subject is the agent's
  host id, read from the agents row.

Dry run (read-only): prints how many rows would be written by kind and host, how
many already exist, and the match rates (records whose subject is a known agent;
subagents that get a dispatch record). ``--apply`` writes, in one transaction, only
to agent_dispatches. The table must exist: start the API once with this code first.
Only a database whose clock marker says UTC (PRAGMA user_version 20260728) is read;
any other value aborts, no conversion is attempted.

Usage:
    python3 scripts/backfill_agent_dispatches.py [--db PATH] [--since YYYY-MM-DD]
    python3 scripts/backfill_agent_dispatches.py [--db PATH] [--since YYYY-MM-DD] --apply
Exit: 0 done, 2 refused (clock marker, missing table, unreadable database).
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sqlite3
import sys
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from aiteam.clock import ensure_utc, to_naive_utc  # noqa: E402
from aiteam.compressed_text import decode_or  # noqa: E402
from aiteam.services.dispatch_capture import (  # noqa: E402
    CC_DISPATCH_TOOL,
    CC_HANDBACK_TOOL,
    CC_WAKE_TOOL,
    CODEX_DISPATCH_TOOLS,
    DISPATCH_TOOLS,
    dispatch_records,
)
from aiteam.types import AgentDispatch, DispatchKind, DispatchSource, HarnessId  # noqa: E402

UTC_MARKER = 20260728  # same value as aiteam.storage.connection.UTC_CLOCK_MARKER
TABLE = "agent_dispatches"
COLUMNS = ("id", "session_id", "kind", "call_id", "caller_agent_id", "subject_host_id", "harness",
           "title", "agent_type", "model", "body_head", "occurred_at", "source")
# Roles whose lanes are not subagents of a session: the leader, and workflow fan-out.
NOT_SUBAGENT_ROLES = ("leader", "workflow-subagent")
# A Codex child is counted as pairable when it was born this soon after a spawn of its session.
PAIRING_WINDOW = timedelta(seconds=60)
_STORED = "%Y-%m-%d %H:%M:%S.%f"


class RefusedError(Exception):
    """The database cannot be backfilled as it is; the message says why."""


@dataclass(frozen=True)
class ActivityRow:
    id: str
    agent_id: str
    session_id: str
    tool_name: str
    input_summary: str
    output_summary: str
    timestamp: datetime
    duration_ms: int | None
    status: str
    agent_host_id: str | None
    harness: str | None


def repr_field(text: str, key: str) -> str | None:
    """A string field of a printed (and possibly cut) Python dict, or None when absent.

    The value is decoded as a Python literal when it is complete; a value cut by the
    500-character limit is returned as far as it goes.
    """
    match = re.search(r"['\"]" + re.escape(key) + r"['\"]: (['\"])", text)
    if match is None:
        return None
    quote, index, chars = match.group(1), match.end(), []
    while index < len(text) and text[index] != quote:
        step = 2 if text[index] == "\\" else 1
        if index + step > len(text):
            break  # an escape cut in half
        chars.append(text[index:index + step])
        index += step
    body = "".join(chars)
    try:
        return ast.literal_eval(quote + body + quote)
    except (ValueError, SyntaxError):
        return body  # cut inside an escape sequence: the raw text is still the best reading


def rebuild_payload(row: ActivityRow) -> dict:
    """The PostToolUse payload this row came from, as far as its summaries tell."""
    payload: dict = {"session_id": row.session_id, "tool_name": row.tool_name,
                     "duration_ms": row.duration_ms}
    out, summary = row.output_summary or "", row.input_summary or ""
    if row.harness == HarnessId.CODEX or row.tool_name in CODEX_DISPATCH_TOOLS:
        payload["harness"] = HarnessId.CODEX.value
        payload["tool_input"] = {key: value for key in ("task_name", "agent_type", "model")
                                 if (value := repr_field(summary, key))}
        payload["tool_response"] = out
        return payload
    if row.tool_name == CC_DISPATCH_TOOL:
        payload["tool_input"] = {"description": summary}
        response = {key: value for key in ("status", "agentId", "resolvedModel", "prompt", "description")
                    if (value := repr_field(out, key)) is not None}
        if response.get("status") == "completed":
            response["content"] = []  # the returned text is past the cut
        payload["tool_response"] = response
    elif row.tool_name == CC_WAKE_TOOL:
        payload["tool_input"] = {"summary": summary}
        resumed = repr_field(out, "resumedAgentId")
        payload["tool_response"] = {"resumedAgentId": resumed} if resumed else {}
    elif row.tool_name == CC_HANDBACK_TOOL:
        payload["agent_id"] = row.agent_host_id
        payload["tool_input"] = {"message": repr_field(summary, "message") or ""}
        payload["tool_response"] = {"success": "'success': False" not in out}
    return payload


def records_for(row: ActivityRow) -> list[AgentDispatch]:
    """The records the hook would have written for this call, marked as backfilled."""
    if row.status == "error":
        return []  # a failed call dispatched nobody
    completed = row.timestamp + timedelta(milliseconds=row.duration_ms or 0)
    records = dispatch_records(rebuild_payload(row), caller_agent_id=row.agent_id,
                               activity_id=row.id, at=completed)
    return [record.model_copy(update={"source": DispatchSource.BACKFILL}) for record in records]


def open_database(path: Path, *, write: bool) -> sqlite3.Connection:
    if not path.is_file():
        raise RefusedError(f"数据库不存在：{path}")
    con = sqlite3.connect(path if write else f"file:{path}?mode=ro", uri=not write)
    marker = con.execute("PRAGMA user_version").fetchone()[0]
    if marker != UTC_MARKER:
        con.close()
        raise RefusedError(f"时钟标记 user_version={marker}，只接受 {UTC_MARKER}（全库 UTC）；不做隐式换算")
    return con


def _parse_time(value: str) -> datetime:
    return ensure_utc(datetime.fromisoformat(value))


def activity_rows(con: sqlite3.Connection, since: datetime | None) -> Iterator[ActivityRow]:
    placeholders = ", ".join("?" for _ in DISPATCH_TOOLS)
    params: list = sorted(DISPATCH_TOOLS)
    where = f"a.tool_name IN ({placeholders})"
    if since is not None:
        where += " AND a.timestamp >= ?"
        params.append(to_naive_utc(since).strftime(_STORED))
    query = (
        "SELECT a.id, a.agent_id, a.session_id, a.tool_name, a.input_summary, a.output_summary,"
        " a.timestamp, a.duration_ms, a.status, g.cc_tool_use_id, g.harness"
        " FROM agent_activities a LEFT JOIN agents g ON g.id = a.agent_id"
        f" WHERE {where} ORDER BY a.timestamp, a.id"
    )
    for row in con.execute(query, params):
        yield ActivityRow(row[0], row[1], row[2], row[3], decode_or(row[4], "") or "", decode_or(row[5], "") or "",
                          _parse_time(row[6]), row[7], row[8] or "", row[9] or None, row[10])


def table_exists(con: sqlite3.Connection) -> bool:
    return con.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (TABLE,)).fetchone() is not None


def existing_keys(con: sqlite3.Connection) -> tuple[set[str], set[tuple[str, str, str]]]:
    """Ids already written, and (session, kind, subject) of records that name their subject."""
    if not table_exists(con):
        return set(), set()
    ids, subjects = set(), set()
    for record_id, session_id, kind, subject in con.execute(
            f"SELECT id, session_id, kind, subject_host_id FROM {TABLE}"):
        ids.add(record_id)
        if subject:
            subjects.add((session_id, kind, subject))
    return ids, subjects


def plan(con: sqlite3.Connection, since: datetime | None) -> tuple[list[AgentDispatch], dict]:
    """The records to write, and the report of what was found."""
    ids, subjects = existing_keys(con)
    planned: list[AgentDispatch] = []
    seen_subjects = set(subjects)
    already = scanned = 0
    for row in activity_rows(con, since):
        scanned += 1
        for record in records_for(row):
            subject_key = (record.session_id, record.kind.value, record.subject_host_id)
            # Ids already dedupe a call the hook recorded. An agent is dispatched once,
            # so a dispatch naming a subject already dispatched is the same one recorded
            # under another key (a hook payload that had no call id).
            if record.id in ids or (record.subject_host_id and record.kind == DispatchKind.DISPATCH
                                    and subject_key in seen_subjects):
                already += 1
                continue
            ids.add(record.id)
            if record.subject_host_id:
                seen_subjects.add(subject_key)
            planned.append(record)
    return planned, report(con, planned, scanned=scanned, already=already, since=since)


SubagentRow = tuple[str, str, str | None, str | None, datetime]  # id, session, host id, harness, born


def _subagents(con: sqlite3.Connection, since: datetime | None) -> list[SubagentRow]:
    where = f"role NOT IN ({', '.join('?' for _ in NOT_SUBAGENT_ROLES)}) AND session_id IS NOT NULL"
    params: list = list(NOT_SUBAGENT_ROLES)
    if since is not None:
        where += " AND created_at >= ?"
        params.append(to_naive_utc(since).strftime(_STORED))
    return [(row[0], row[1], row[2], row[3], _parse_time(row[4])) for row in con.execute(
        f"SELECT id, session_id, cc_tool_use_id, harness, created_at FROM agents WHERE {where}", params)]


def _rate(part: int, whole: int) -> str:
    return f"{part}/{whole} ({part / whole:.1%})" if whole else f"{part}/0"


def report(con: sqlite3.Connection, planned: list[AgentDispatch], *, scanned: int, already: int,
           since: datetime | None) -> dict:
    host_ids = {row[0] for row in con.execute(
        "SELECT cc_tool_use_id FROM agents WHERE cc_tool_use_id IS NOT NULL AND cc_tool_use_id != ''")}
    by_kind = Counter(f"{r.kind.value}/{r.harness.value if r.harness else '?'}" for r in planned)
    named = [r for r in planned if r.subject_host_id]
    matched = sum(r.subject_host_id in host_ids for r in named)
    # Every dispatch with a subject, written now or before, against the subagents born in range.
    _, existing_subjects = existing_keys(con)
    dispatched = {(s, h) for s, k, h in existing_subjects if k == DispatchKind.DISPATCH.value}
    dispatched |= {(r.session_id, r.subject_host_id) for r in named if r.kind == DispatchKind.DISPATCH}
    subagents = _subagents(con, since)
    cc = [a for a in subagents if a[3] != HarnessId.CODEX.value and a[2]]
    cc_covered = sum((session, host) in dispatched for _, session, host, _, _ in cc)
    codex = [a for a in subagents if a[3] == HarnessId.CODEX.value]
    spawns: dict[str, list[datetime]] = {}
    for record in planned:
        if record.harness == HarnessId.CODEX and record.kind == DispatchKind.DISPATCH:
            spawns.setdefault(record.session_id, []).append(record.occurred_at)
    if table_exists(con):
        for session_id, occurred in con.execute(
                f"SELECT session_id, occurred_at FROM {TABLE} WHERE harness = ? AND kind = ?",
                (HarnessId.CODEX.value, DispatchKind.DISPATCH.value)):
            spawns.setdefault(session_id, []).append(_parse_time(occurred))
    pairable = sum(any(timedelta(0) <= born - at <= PAIRING_WINDOW for at in spawns.get(session, ()))
                   for _, session, _, _, born in codex)
    return {
        "since": since.isoformat() if since else None,
        "activities_scanned": scanned,
        "already_recorded": already,
        "to_write": len(planned),
        "to_write_by_kind": dict(sorted(by_kind.items())),
        "subject_known_agent": _rate(matched, len(named)),
        "cc_subagents_with_dispatch": _rate(cc_covered, len(cc)),
        "codex_subagents_pairable_by_time": _rate(pairable, len(codex)),
    }


def _value(record: AgentDispatch, column: str):
    if column == "occurred_at":
        return to_naive_utc(record.occurred_at).strftime(_STORED)
    value = getattr(record, column)
    return value.value if hasattr(value, "value") else value


def apply(con: sqlite3.Connection, records: Iterable[AgentDispatch]) -> int:
    if not table_exists(con):
        raise RefusedError(f"表 {TABLE} 不存在：先用本版代码启动一次 API（启动迁移会建表），再执行 --apply")
    rows = [tuple(_value(record, column) for column in COLUMNS) for record in records]
    statement = (f"INSERT INTO {TABLE} ({', '.join(COLUMNS)}) VALUES ({', '.join('?' for _ in COLUMNS)})"
                 " ON CONFLICT(id) DO NOTHING")
    with con:
        before = con.total_changes
        con.executemany(statement, rows)
        return con.total_changes - before


def default_db() -> Path:
    from aiteam.storage.connection import default_db_path

    return default_db_path()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", type=Path, help="database file (default: the OS database)")
    parser.add_argument("--since", help="only activity on or after this UTC date (YYYY-MM-DD)")
    parser.add_argument("--apply", action="store_true", help="write the records (default: dry run)")
    args = parser.parse_args(argv)
    since = ensure_utc(datetime.fromisoformat(args.since)) if args.since else None
    try:
        path = args.db or default_db()
        con = open_database(path, write=args.apply)
        try:
            records, summary = plan(con, since)
            summary["mode"] = "apply" if args.apply else "dry-run"
            summary["database"] = str(path)
            if args.apply:
                summary["inserted"] = apply(con, records)
        finally:
            con.close()
    except RefusedError as refusal:
        print(f"拒绝执行：{refusal}", file=sys.stderr)
        return 2
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if not args.apply:
        print("这是演练，没有写入。确认无误后加 --apply 执行。", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
