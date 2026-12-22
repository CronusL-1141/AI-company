"""Reads the tool calls a Claude Code transcript holds past a position in the file.

Claude Code appends every tool call to its session's transcript (a sub-agent's to a file of
its own): an ``assistant`` line with the ``tool_use`` block when the call starts, a ``user``
line with the ``tool_result`` block when it ends, the structured response beside it as
``toolUseResult``. Other line types can quote whole messages and are not calls.

A position is how far whole lines were read, with a digest of the bytes before it: a file
that is no longer the one read (cut, replaced) does not match and is read again from its
start, which adds nothing twice (aiteam.storage.transcript_tool_calls).

A read gives each call in the few words its activity row takes, and where its lines are.
The whole input and response are read from there again (``hook_payload``), for the few
calls that need it (aiteam.api.tool_call_reconcile).

Some lines were copied from the conversation they continue, and are that one's calls:

* a forked session's file opens with the lines of the session it came from, marked with
  that session's id;
* a forked sub-agent's file opens with its parent's lines, up to and including the result of
  the call that launched it (named in the ``.meta.json`` beside the file). The result there
  is made up for the copy and does not end the parent's call.

Reading a long file is seconds of pure Python: ``child_main`` answers one read in a process
of its own (aiteam.one_shot_child).
"""

from __future__ import annotations

import hashlib
import json
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO

from aiteam.clock import parse_utc
from aiteam.services.tool_call_text import FAILED, TOOL_USE_ID_RE, clean_error, input_summary, output_summary
from aiteam.surrogates import replace_lone_surrogates
from aiteam.text_safety import clean_text

_ANCHOR_BYTES = 256
# How the host words a call it turned down before running it (an argument missing, a file
# not read yet). No hook event tells of such a call.
_TURNED_DOWN = "<tool_use_error>"


@dataclass(frozen=True)
class Position:
    """How far a transcript was read: whole lines up to ``offset``, ending in what ``anchor``
    digests. ``open``: where the calls start that had no result by then, by tool_use_id."""

    offset: int = 0
    anchor: str = ""
    open: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class CallStart:
    tool_use_id: str
    tool_name: str
    input_summary: str
    at: str  # ISO 8601, UTC
    line: int  # where its line begins in the file


@dataclass(frozen=True)
class CallEnd:
    tool_use_id: str
    at: str  # ISO 8601, UTC
    line: int
    started: int | None  # the line of its start, None for a call from before what is read
    output_summary: str = ""
    error: str | None = None  # why it failed, None for a call that completed
    ran: bool = True  # False for a call the host turned down before running it


@dataclass
class Batch:
    """What one read found, in file order; ``more`` when it stopped at its limit, not at the end."""

    position: Position
    more: bool = False
    starts: list[CallStart] = field(default_factory=list)
    ends: list[CallEnd] = field(default_factory=list)
    cwd: str = ""  # where the first of them ran
    agent_type: str = ""  # a sub-agent's, as its hooks name it

    @classmethod
    def from_json(cls, raw: dict[str, Any]) -> Batch:
        return cls(**{**raw, "position": Position(**raw["position"]),
                      "starts": [CallStart(**call) for call in raw["starts"]],
                      "ends": [CallEnd(**call) for call in raw["ends"]]})


def read(path: str, session_id: str, position: Position, *, since: datetime, limit: int) -> Batch:
    """The calls of ``session_id`` in ``path`` past ``position``, about ``limit`` of them at most.

    Lines written before ``since`` are passed over. The last line counts once its newline
    is there: until then it may still be being written.
    """
    agent_type, forked_by = _subagent(Path(path))
    with open(path, "rb") as file:
        if not _still_at(file, position):
            position = Position()
        batch = Batch(position, agent_type=agent_type)
        if position.offset or forked_by is None or _pass_copied(file, forked_by):
            still_open = dict(position.open)
            _collect(file, batch, still_open, session_id, since, limit)
            batch.position = replace(_position_at(file, file.tell()), open=still_open)
    return batch


def hook_payload(
    file: BinaryIO, session_id: str, call: CallStart | CallEnd, wanted: Callable[[dict[str, Any]], bool],
) -> dict[str, Any] | None:
    """What the host posted at this start or end of a call: its whole input and response, read again.

    None for a call that is not ``wanted``, which is asked before the response is looked at.
    """
    entry, block = _call_again(file, call.line if isinstance(call, CallStart) else call.started, "id", call)
    payload = {"hook_event_name": "PreToolUse", "session_id": session_id, "cwd": entry.get("cwd") or "",
               "tool_name": block.get("name") or "unknown", "tool_input": block.get("input") or {},
               "tool_use_id": call.tool_use_id}
    if not wanted(payload):
        return None
    if isinstance(call, CallEnd):
        took = parse_utc(call.at) - parse_utc(entry["timestamp"])
        payload["duration_ms"] = max(0, int(took.total_seconds() * 1000))
        if call.error is None:
            result, _ = _call_again(file, call.line, "tool_use_id", call)
            payload |= {"hook_event_name": "PostToolUse", "tool_response": result.get("toolUseResult")}
        else:
            payload |= {"hook_event_name": "PostToolUseFailure", "error": call.error}
    return replace_lone_surrogates(payload)


def _call_again(file: BinaryIO, line: int, key: str, call: CallStart | CallEnd) -> tuple[dict, dict]:
    """The entry of a line read before, and the block in it that is of this call."""
    file.seek(line)
    entry = _call_line(file.readline())
    for block in entry["message"]["content"] if entry is not None else ():
        if isinstance(block, dict) and block.get(key) == call.tool_use_id:
            return entry, block
    raise ValueError(f"a call read before is no longer in {file.name}")


def _collect(
    file: BinaryIO, batch: Batch, still_open: dict[str, int], session_id: str, since: datetime, limit: int,
) -> None:
    """Take in whole lines from where ``file`` stands; it is left after the last one."""
    while len(batch.starts) + len(batch.ends) < limit:
        start = file.tell()
        line = file.readline()
        if not line.endswith(b"\n"):
            file.seek(start)
            return
        entry = _call_line(line)
        if entry is None or not _own(entry, session_id):
            continue
        at = parse_utc(entry.get("timestamp"))
        if at is None or at < since:
            continue
        _take(entry, at.isoformat(), start, batch, still_open)
    batch.more = True


def _take(entry: dict[str, Any], at: str, line: int, batch: Batch, still_open: dict[str, int]) -> None:
    """The calls one line starts or ends."""
    batch.cwd = batch.cwd or entry.get("cwd") or ""
    for block in entry["message"]["content"]:
        kind = block.get("type") if isinstance(block, dict) else None
        if kind == "tool_use" and entry["type"] == "assistant" and _usable(block.get("id")):
            name = block.get("name") or "unknown"
            batch.starts.append(CallStart(block["id"], name, input_summary(name, block.get("input")), at, line))
            still_open[block["id"]] = line
        elif kind == "tool_result" and entry["type"] == "user" and _usable(call_id := block.get("tool_use_id")):
            ended = {"output_summary": output_summary(entry.get("toolUseResult"))}
            if block.get("is_error"):
                said = _text(block.get("content"))
                ended = {"error": clean_error(said) or FAILED, "ran": not said.startswith(_TURNED_DOWN)}
            batch.ends.append(CallEnd(call_id, at, line, still_open.pop(call_id, None), **ended))


def _call_line(line: bytes) -> dict[str, Any] | None:
    """The entry of a line that holds a call's start or end, else None."""
    if b'"tool_use' not in line and b'"tool_result"' not in line:
        return None  # most lines, and the longest: spared the decoding
    try:
        entry = json.loads(line)
    except ValueError:
        return None  # a line cut short by a crash of the host; the next ones are whole again
    if not isinstance(entry, dict) or entry.get("type") not in ("assistant", "user"):
        return None
    message = entry.get("message")
    return entry if isinstance(message, dict) and isinstance(message.get("content"), list) else None


def _own(entry: dict[str, Any], session_id: str) -> bool:
    """Whether the line was written by this session, not copied from the one it was forked from."""
    return "forkedFrom" not in entry and all(
        entry.get(key) in (None, session_id) for key in ("sessionId", "requestSessionId"))


def _usable(tool_use_id: object) -> bool:
    return isinstance(tool_use_id, str) and TOOL_USE_ID_RE.fullmatch(tool_use_id) is not None


def _text(content: object) -> str:
    """The text of a result's content: a string, or the text blocks of a list."""
    if isinstance(content, list):
        return "\n".join(str(block.get("text") or "") for block in content if isinstance(block, dict))
    return content if isinstance(content, str) else ""


def _subagent(path: Path) -> tuple[str, str | None]:
    """A sub-agent's type and, for a fork, the call that launched it; ("", None) for any other file."""
    try:
        meta = json.loads(path.with_suffix(".meta.json").read_bytes())
    except (OSError, ValueError):
        return "", None
    if not isinstance(meta, dict):
        return "", None
    forked_by = str(meta.get("toolUseId") or "") if meta.get("isFork") else None
    return clean_text(str(meta.get("agentType") or "")), forked_by


def _pass_copied(file: BinaryIO, launched_by: str) -> bool:
    """Go past what a forked sub-agent's file copied from its parent: up to the result of the
    call ``launched_by``. False while that is not in the file yet."""
    while (line := file.readline()).endswith(b"\n"):
        entry = _call_line(line)
        if entry is not None and any(
            isinstance(block, dict) and block.get("type") == "tool_result" and block.get("tool_use_id") == launched_by
            for block in entry["message"]["content"]
        ):
            return True
    return False


def _still_at(file: BinaryIO, position: Position) -> bool:
    """Whether the file still holds what was read up to ``position``; it then stands there."""
    if position.offset and _position_at(file, position.offset).anchor != position.anchor:
        file.seek(0)
        return False
    file.seek(position.offset)
    return True


def _position_at(file: BinaryIO, offset: int) -> Position:
    start = max(0, offset - _ANCHOR_BYTES)
    file.seek(start)
    before = file.read(offset - start)
    if len(before) < offset - start or not offset:
        return Position()
    return Position(offset, hashlib.blake2b(before, digest_size=16).hexdigest())


def child_main() -> None:
    """Child entry point: one read, asked for on stdin and answered on stdout."""
    request = json.load(sys.stdin)
    batch = read(request["path"], request["session_id"], Position(**request["position"]),
                 since=parse_utc(request["since"]), limit=request["limit"])
    json.dump(asdict(batch), sys.stdout)
