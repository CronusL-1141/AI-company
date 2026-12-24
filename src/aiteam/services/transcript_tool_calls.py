"""Reads the tool calls a Claude Code transcript holds past a position in the file.

Claude Code appends every tool call to its session's transcript (a sub-agent's to a file of
its own): an ``assistant`` line with the ``tool_use`` block when the call starts, a ``user``
line with the ``tool_result`` block when it ends, the structured response beside it as
``toolUseResult``. Other line types can quote whole messages and are not calls.

How far a file was read, and reading on from there, is aiteam.services.transcript_lines.

A read gives each call in the few words its activity row takes, and where its lines are.
The whole input and response are read from there again (``hook_payload``), for the few
calls that need it (aiteam.api.tool_call_reconcile).

Some lines were copied from the conversation they continue, and are that one's calls:

* a forked session's file opens with the lines of the session it came from, marked with
  that session's id;
* a forked sub-agent's file opens with its parent's lines, up to and including the result of
  the call that launched it (named in the ``.meta.json`` beside the file). The result there
  is made up for the copy and does not end the parent's call.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any, BinaryIO

from aiteam.clock import parse_utc
from aiteam.services import transcript_lines
from aiteam.services.tool_call_text import FAILED, clean_error, input_summary, output_summary
from aiteam.services.transcript_lines import usable
from aiteam.surrogates import replace_lone_surrogates
from aiteam.text_safety import clean_text
from aiteam.transcript_calls import (  # not from aiteam.types, which a child process would wait for
    TranscriptBatch,
    TranscriptCallEnd,
    TranscriptCallEvent,
    TranscriptCallStart,
    TranscriptPosition,
)

# How the host words a call it turned down before running it (an argument missing, a file
# not read yet). No hook event tells of such a call.
_TURNED_DOWN = "<tool_use_error>"


def read(path: str, session_id: str, position: TranscriptPosition, *, since: datetime, limit: int) -> TranscriptBatch:
    """The calls of ``session_id`` in ``path`` past ``position``, about ``limit`` of them at most,
    without those from before ``since``."""
    agent_type, forked_by = _subagent(Path(path))
    with open(path, "rb") as file:
        position = transcript_lines.resume(file, position)
        batch = TranscriptBatch(position, agent_type=agent_type)
        if position.offset or forked_by is None or _pass_copied(file, forked_by):
            transcript_lines.read_on(file, batch, partial(_own_line, session_id), _take, since=since, limit=limit)
    return batch


def child_main() -> None:
    transcript_lines.answer(read)


def hook_payload(
    file: BinaryIO, session_id: str, call: TranscriptCallEvent, wanted: Callable[[dict[str, Any]], bool],
) -> dict[str, Any] | None:
    """What the host posted at this start or end of a call: its whole input and response, read again.

    None for a call that is not ``wanted``, which is asked before the response is looked at.
    """
    entry, block = _call_again(file, call.line if isinstance(call, TranscriptCallStart) else call.started, "id", call)
    payload = {"hook_event_name": "PreToolUse", "session_id": session_id, "cwd": entry.get("cwd") or "",
               "tool_name": block.get("name") or "unknown", "tool_input": block.get("input") or {},
               "tool_use_id": call.tool_use_id}
    if not wanted(payload):
        return None
    if isinstance(call, TranscriptCallEnd):
        took = parse_utc(call.at) - parse_utc(entry["timestamp"])
        payload["duration_ms"] = max(0, int(took.total_seconds() * 1000))
        if call.error is None:
            result, _ = _call_again(file, call.line, "tool_use_id", call)
            payload |= {"hook_event_name": "PostToolUse", "tool_response": result.get("toolUseResult")}
        else:
            payload |= {"hook_event_name": "PostToolUseFailure", "error": call.error}
    return replace_lone_surrogates(payload)


def _call_again(file: BinaryIO, line: int, key: str, call: TranscriptCallEvent) -> tuple[dict, dict]:
    """The entry of a line read before, and the block in it that is of this call."""
    file.seek(line)
    entry = _call_line(file.readline())
    for block in entry["message"]["content"] if entry is not None else ():
        if isinstance(block, dict) and block.get(key) == call.tool_use_id:
            return entry, block
    raise ValueError(f"a call read before is no longer in {file.name}")


def _take(entry: dict[str, Any], at: str, line: int, batch: TranscriptBatch, still_open: dict[str, int]) -> None:
    """The calls one line starts or ends."""
    batch.cwd = batch.cwd or entry.get("cwd") or ""
    for block in entry["message"]["content"]:
        kind = block.get("type") if isinstance(block, dict) else None
        if kind == "tool_use" and entry["type"] == "assistant" and usable(block.get("id")):
            name = block.get("name") or "unknown"
            summary = input_summary(name, block.get("input"))
            batch.starts.append(TranscriptCallStart(block["id"], name, summary, at, line))
            still_open[block["id"]] = line
        elif kind == "tool_result" and entry["type"] == "user" and usable(call_id := block.get("tool_use_id")):
            ended = {"output_summary": output_summary(entry.get("toolUseResult"))}
            if block.get("is_error"):
                said = _text(block.get("content"))
                ended = {"error": clean_error(said) or FAILED, "ran": not said.startswith(_TURNED_DOWN)}
            batch.ends.append(TranscriptCallEnd(call_id, at, line, still_open.pop(call_id, None), **ended))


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


def _own_line(session_id: str, line: bytes) -> dict[str, Any] | None:
    """The entry of a line with calls that this session wrote, not copied from the one it was forked from."""
    entry = _call_line(line)
    if entry is None or "forkedFrom" in entry or any(
            entry.get(key) not in (None, session_id) for key in ("sessionId", "requestSessionId")):
        return None
    return entry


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
