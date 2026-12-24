"""Reads the tool calls a Codex session file (a "rollout") holds past a position in the file.

Codex appends what a thread does to a file of its own, a sub-agent's or a review's
included. A call is there under the id its hooks report as ``tool_use_id``, in one of two forms:

* an ``item_completed`` event once a command, a patch, an MCP call, an image view or a call
  of an extension's tool has ended: one line with the start, the end and the outcome;
* for the tools without an item that says all of it (those for sub-agents, for one), a
  ``function_call`` line when it starts and a ``function_call_output`` line when it ends.

A tool with an item can have the other two lines as well. They are left out: the output of a
command still running is given back long before it ends.

What a call's row says, and the name of its tool, are those of its hook events. Some lines
are of another thread's calls, and that one's file has them:

* a file that asked for a review mirrors the review's items, which name their thread;
* a sub-agent's file can open with its parent's lines, up to the ordinal its first line gives.

How far a file was read, and reading on from there, is aiteam.services.transcript_lines.
"""

from __future__ import annotations

import json
import re
import shlex
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from pathlib import PurePath
from typing import Any, BinaryIO, NamedTuple
from urllib.parse import unquote

from aiteam.clock import from_timestamp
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

_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
# rollout-<local time>-<thread>.jsonl; a thread set back to an earlier turn goes on in a file with
# another id after its own.
_FILE_NAME = re.compile(rf"rollout-\d{{4}}-\d\d-\d\dT\d\d-\d\d-\d\d-({_UUID})(?:_{_UUID})?\.jsonl")

# Functions whose calls are taken from their item, by namespace and name ("" for the default one).
_WITH_ITEM = frozenset({
    ("", "exec_command"), ("", "shell"), ("", "shell_command"), ("", "local_shell"), ("", "apply_patch"),
    ("", "view_image"), ("clock", "sleep"), ("web", "run"), ("image_gen", "imagegen"),
})
_MCP_NAMESPACE = "mcp__"  # all of these too
# Functions Codex runs no hook for: they wait for, or write to, a call that has its own.
_WITHOUT_HOOK = frozenset({("", "wait"), ("", "write_stdin")})
_NOT_TAKEN = _WITH_ITEM | _WITHOUT_HOOK
_DEFAULT_NAMESPACE = "functions"
# Tools the hook script does not pass on (plugin/harness/codex/hooks/send_event_codex.py, _is_inert).
_IGNORED = frozenset({"update_plan"})
_IGNORED_PREFIX = "mcp__codex_app__"
# The tools of Codex' extensions, by the kind of their item.
_EXTENSION_TOOLS = {"web.search": "webrun", "clock.sleep": "clocksleep", "image_gen.generation": "image_genimagegen"}
_PATCH_VERBS = {"add": "Add", "delete": "Delete"}


@dataclass(frozen=True)
class RolloutHead:
    """What the first line of a rollout says of its thread."""

    session_id: str  # the thread the user started, its own id for that one
    cli_version: str
    cwd: str
    source: str = ""  # how the user started it: "cli", "exec", ...
    # A sub-agent's; "" for a thread that is none, a review for one, whose calls are its session's.
    agent_name: str = ""
    agent_role: str = ""
    own_from: int = 0  # the ordinal its own lines start at, after those copied from its parent


class _Call(NamedTuple):
    """A call as its hook events tell it."""

    tool: str
    input: object
    response: object = None
    error: str | None = None  # why it failed, which no hook event tells


def thread_of(path: str) -> str | None:
    """The thread whose rollout this is, by the file's name; None for any other file."""
    found = _FILE_NAME.fullmatch(PurePath(path).name)
    return found[1] if found else None


def read_head(path: str, thread_id: str) -> RolloutHead | None:
    """The head of the rollout of this thread, None while there is none or it cannot be told whose it is."""
    with open(path, "rb") as file:
        return _head(file.readline(), thread_id)


def read(path: str, thread_id: str, position: TranscriptPosition, *, since: datetime, limit: int) -> TranscriptBatch:
    """The calls of ``thread_id`` in ``path`` past ``position``, about ``limit`` of them at most,
    without those that ended before ``since``."""
    with open(path, "rb") as file:
        head = _head(file.readline(), thread_id)
        batch = TranscriptBatch(transcript_lines.resume(file, position))
        if head is not None:
            batch.cwd, batch.agent_type = head.cwd, head.agent_name
            own = partial(_own_line, thread_id, head.own_from)
            transcript_lines.read_on(file, batch, own, _take, since=since, limit=limit)
    return batch


def child_main() -> None:
    transcript_lines.answer(read)


def hook_payload(
    file: BinaryIO, session_id: str, call: TranscriptCallEvent, wanted: Callable[[dict[str, Any]], bool],
) -> dict[str, Any] | None:
    """What Codex posted at this start or end of a call, but for whose it is: its input and response, read again.

    None for a call that is not ``wanted``, and for the end of a failed one, which is not posted.
    """
    ended = isinstance(call, TranscriptCallEnd)
    said = _call_at(file, call.started if ended else call.line)
    payload = {"hook_event_name": "PreToolUse", "harness": "codex", "session_id": session_id,
               "tool_name": said.tool, "tool_input": said.input, "tool_use_id": call.tool_use_id}
    if not wanted(payload) or (ended and call.error is not None):
        return None
    if ended:
        response = said.response if call.line == call.started else _call_at(file, call.line).response
        payload |= {"hook_event_name": "PostToolUse", "tool_response": response}
    return replace_lone_surrogates(payload)


def _call_at(file: BinaryIO, line: int) -> _Call:
    """What a line read before says of its call."""
    file.seek(line)
    payload = json.loads(file.readline())["payload"]
    if payload["type"] == "function_call_output":
        return _Call("", None, _text(payload.get("output")))
    return _item_call(payload["item"]) if payload["type"] == "item_completed" else _function_call(payload)


def _head(line: bytes, thread_id: str) -> RolloutHead | None:
    try:
        meta = json.loads(line)["payload"]
        if meta["id"] != thread_id:
            return None
        source = meta.get("source")
        head = RolloutHead(meta["session_id"], str(meta.get("cli_version") or ""), str(meta.get("cwd") or ""),
                           source if isinstance(source, str) else "")
        by = source.get("subagent") if isinstance(source, dict) else None
        if not isinstance(by, dict) or "thread_spawn" not in by:
            return head
        name, role = (clean_text(meta.get(key) or by["thread_spawn"].get(key))
                      for key in ("agent_nickname", "agent_role"))
        return replace(head, agent_name=name, agent_role=role,
                       own_from=meta.get("subagent_history_start_ordinal") or 0) if name else None
    except (ValueError, KeyError, TypeError, AttributeError):
        return None  # not written yet, or in a form of another version


def _own_line(thread_id: str, own_from: int, line: bytes) -> dict[str, Any] | None:
    """The entry of a line of this thread's own that a call can be read from."""
    if b'"item_completed"' not in line and b'"function_call' not in line:
        return None  # most lines, and the longest: spared the decoding
    try:
        entry = json.loads(line)
    except ValueError:
        return None  # a line cut short by a crash of the host; the next ones are whole again
    payload = entry.get("payload") if isinstance(entry, dict) else None
    if (not isinstance(payload, dict) or payload.get("thread_id") not in (None, thread_id)
            or entry.get("ordinal", own_from) < own_from):
        return None
    return entry


def _take(entry: dict[str, Any], at: str, line: int, batch: TranscriptBatch, still_open: dict[str, int]) -> None:
    """The call one line starts, ends or is the whole of."""
    payload = entry["payload"]
    kind = payload.get("type")
    if kind == "item_completed" and isinstance(item := payload.get("item"), dict):
        call = _item_call(item)
        if call is not None and usable(item.get("id")):
            batch.starts.append(_start(item["id"], call, _instant(payload.get("started_at_ms"), at), line,
                                       payload.get("turn_id")))
            batch.ends.append(TranscriptCallEnd(
                item["id"], _instant(payload.get("completed_at_ms"), at), line, started=line,
                output_summary="" if call.error else output_summary(call.response), error=call.error))
    elif kind == "function_call" and usable(call_id := payload.get("call_id")):
        call = _function_call(payload)
        if call is not None:
            told = payload.get("internal_chat_message_metadata_passthrough") or {}
            batch.starts.append(_start(call_id, call, at, line, told.get("turn_id")))
            still_open[call_id] = line
    elif kind == "function_call_output" and (started := still_open.pop(payload.get("call_id"), None)) is not None:
        batch.ends.append(TranscriptCallEnd(
            payload["call_id"], at, line, started, output_summary=output_summary(_text(payload.get("output")))))


def _start(call_id: str, call: _Call, at: str, line: int, turn_id: object) -> TranscriptCallStart:
    return TranscriptCallStart(call_id, call.tool, input_summary(call.tool, call.input), at, line,
                               turn_id if isinstance(turn_id, str) else None)


def _instant(milliseconds: object, otherwise: str) -> str:
    if type(milliseconds) is not int:
        return otherwise
    return from_timestamp(milliseconds / 1000).isoformat()


def _function_call(payload: dict[str, Any]) -> _Call | None:
    """The call of a function that has no item; None for any other."""
    namespace, name = payload.get("namespace") or "", payload.get("name")
    if namespace == _DEFAULT_NAMESPACE:
        namespace = ""
    if (not isinstance(name, str) or not name or namespace.startswith(_MCP_NAMESPACE)
            or (namespace, name) in _NOT_TAKEN or name in _IGNORED):
        return None
    try:
        arguments = json.loads(payload.get("arguments") or "{}")
    except ValueError:
        arguments = payload["arguments"]
    return _Call(namespace + name, arguments)


def _item_call(item: dict[str, Any]) -> _Call | None:
    """The call of an item of a tool; None for any other item."""
    kind, status = item.get("type"), item.get("status")
    if kind == "CommandExecution":
        output = item.get("aggregated_output")
        # A command that ran and failed is reported as any other. One without an exit code never ran.
        ran = status != "declined" and item.get("exit_code") not in (None, -1)
        return _Call("Bash", {"command": _command(item.get("command"))}, output, None if ran else _why(output))
    if kind == "FileChange":
        ran = status in (None, "completed")
        return _Call("apply_patch", {"command": _patch(item.get("changes"))}, item.get("stdout"),
                     None if ran else _why(item.get("stderr")))
    if kind == "McpToolCall":
        return _mcp_call(item, status)
    if kind == "ImageView":
        return _Call("view_image", {"path": unquote(str(item.get("path") or "").removeprefix("file://"))}, {})
    if kind == "Extension" and (tool := _EXTENSION_TOOLS.get(item.get("kind"))):
        told = {"duration_ms": item["durationMs"]} if "durationMs" in item else {"query": item.get("query")}
        return _Call(tool, told)
    return None


def _mcp_call(item: dict[str, Any], status: object) -> _Call | None:
    tool = "__".join(["mcp", *(re.sub(r"[^A-Za-z0-9_]", "_", str(item.get(part) or "").replace(".", "__"))
                               for part in ("server", "tool"))])
    if tool.startswith(_IGNORED_PREFIX):
        return None
    result, error = item.get("result"), item.get("error")
    if status != "failed":
        return _Call(tool, item.get("arguments"), result)
    said = error.get("message") if isinstance(error, dict) else _text((result or {}).get("content"))
    return _Call(tool, item.get("arguments"), result, _why(said))


def _why(said: object) -> str:
    return clean_error(said) or FAILED


def _command(argv: object) -> str:
    """The command line given to the shell, without the shell."""
    argv = [str(part) for part in argv] if isinstance(argv, list) else []
    return argv[2] if len(argv) == 3 and argv[1] in ("-lc", "-c") else shlex.join(argv)


def _patch(changes: object) -> str:
    """The files of a patch, as the patch itself names them; what it changes in them is left out."""
    files: Iterable[tuple[str, Any]] = changes.items() if isinstance(changes, dict) else ()
    return "\n".join(["*** Begin Patch", *(
        f"*** {_PATCH_VERBS.get(change.get('type'), 'Update')} File: {path}" for path, change in files)])


def _text(output: object) -> str:
    """The text of an output: a string, or the text blocks of a list."""
    if isinstance(output, list):
        return "\n".join(str(block.get("text") or "") for block in output if isinstance(block, dict))
    return output if isinstance(output, str) else ""
