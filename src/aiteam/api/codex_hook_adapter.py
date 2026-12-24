"""Codex's side of the hook channel: its raw payload in, its hook output out.

What the forwarding script did before sending happens here, with the same functions, but for
the calling thread, which is a fact of its own (aiteam.api.codex_threads). The result is the
event the translator has always received. What OS does with an event is not decided here.
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import NamedTuple

from aiteam.api import hook_ingest
from aiteam.api.codex_threads import Thread
from aiteam.api.turns.facts import Answer, Brief, Refused, Wake
from aiteam.api.wake_push import template
from aiteam.hooks import hook_core, user_notice
from aiteam.services.tool_call_records import SENT_ONCE
from aiteam.surrogates import replace_lone_surrogates
from aiteam.types import HarnessId

logger = logging.getLogger(__name__)

# Codex's own tools with nothing in them to record.
_IGNORED_TOOL, _IGNORED_SERVER = "update_plan", "mcp__codex_app__"
# Kept when the rest of an event has to go: what says whose it is, and which call and turn.
_ESSENTIAL_FIELDS = hook_core.ESSENTIAL_FIELDS | {
    "harness", "codex_observation", "model", "agent_name", "agent_id", "agent_type", "parent_thread_id",
    "tool_use_id", "turn_id", "source_observed_at", "_codex_completion_observed_at", "codex_home_dir",
    "codex_parent_pid", SENT_ONCE,
}

# What a start of a Codex session says of the brief, as plugin/harness/codex/hooks/session_bootstrap_codex.py does.
BRIEF = Brief(head=False, memory_header="=== 方向记忆（团队共享·必须遵守） ===",
              ready="[AI Team OS] Codex 适配已加载；OS API 可达。")


class Origin(NamedTuple):
    """Whose an event is, and where that session runs."""

    thread: Thread | None  # None: the session's own thread, with nothing known of it yet
    helper: bool           # another thread made the call, one the session opened for itself (a review)
    home: str              # the session's Codex home
    host_pid: int | None   # its Codex process, as last reported


def text(payload: dict, key: str) -> str:
    value = payload.get(key)
    return value if isinstance(value, str) else ""


def ignored(payload: dict) -> bool:
    tool = text(payload, "tool_name")
    return tool == _IGNORED_TOOL or tool.startswith(_IGNORED_SERVER)


def normalize(payload: dict, origin: Origin, observed_at: str) -> dict | None:
    """The internal event of a raw payload; None when its very skeleton is too large.

    Cut to size before OS's own fields go in, which must arrive whole.
    """
    event = {**hook_core.trim_payload(payload), "harness": HarnessId.CODEX.value, "source_observed_at": observed_at,
             "codex_home_dir": origin.home, "codex_parent_pid": origin.host_pid, SENT_ONCE: True}
    if event["hook_event_name"] == "PostToolUse":
        event["_codex_completion_observed_at"] = observed_at
    if origin.thread is not None:
        event.update(_whose(origin.thread, {} if origin.helper else payload))
    return hook_ingest.fitted(event, _ESSENTIAL_FIELDS)


def _whose(thread: Thread, own: dict) -> dict:
    """``own``: the payload of a call the thread made itself, whose model and log are the thread's.

    A session set back to an earlier turn goes on in another file, which its payload names. The end
    of a sub-agent names its session's.
    """
    said = text(own, "transcript_path")
    transcript = (thread.transcript or said) if thread.parent_id else (said or thread.transcript)
    return {
        "session_id": thread.session_id, "agent_id": thread.id if thread.parent_id else "",
        "parent_thread_id": thread.parent_id, "agent_name": thread.name, "transcript_path": transcript,
        "codex_observation": {
            "version": 1, "actor_id": thread.id, "root_session_id": thread.session_id,
            "parent_thread_id": thread.parent_id, "source_kind": thread.opened_as, "agent_name": thread.name,
            "agent_role": thread.role, "model": text(own, "model"),
            "transcript_path": transcript, "cli_version": thread.cli_version,
        },
    }


def wake_in(payload: dict) -> Wake | None:
    """The wake message this prompt is, if it is one."""
    prompt, turn = text(payload, "prompt"), text(payload, "turn_id")
    if not turn or not (wake_id := template.wake_id_in(prompt)):
        return None
    return Wake(wake_id, hashlib.sha256(f"{turn}\n{prompt}".encode()).hexdigest())


# Codex puts more than 2,500 tokens, counted as a quarter of the bytes, in a file and shows the
# model the beginning only.
_MAX_CONTEXT_BYTES = 10_000
_MEMORIES_ELSEWHERE = "；方向记忆的全文用 memory_list 看"


def _context(texts: tuple[str, ...], elsewhere: str = "") -> str:
    """The texts in the size Codex shows whole: what is too much comes off the end of the longest.

    ``elsewhere``: where the rest can be read, for the note put in its place.
    """
    parts = [part.rstrip("\n") for part in texts]
    while (over := _size("\n".join(parts)) - _MAX_CONTEXT_BYTES) > 0:
        longest = max(range(len(parts)), key=lambda index: _size(parts[index]))
        parts[longest] = _shorter(parts[longest], over, elsewhere)
    return "\n".join(parts)


def _size(part: str) -> int:
    return len(part.encode("utf-8", "replace"))


def _shorter(part: str, over: int, elsewhere: str) -> str:
    note = f"…（超出长度上限，后面 {{}} 字未显示{elsewhere}）"
    room = max(0, _size(part) - over - _size(note) - 10)
    head = part.encode("utf-8", "replace")[:room].decode("utf-8", "ignore")
    head = head.rpartition("\n")[0] or head
    logger.warning("hook answer: %d characters of context cut to %d", len(part), len(head))
    return f"{head}\n{note.format(len(part) - len(head))}"


# Codex runs the tool after all when a refusal comes without a reason: this one stands in for a line that
# could not be had, whatever language its user reads.
_WITHOUT_ITS_LINE = "[AI Team OS] 已拦截这条命令，命令未执行 / Blocked this command. It did not run"


def _deny(refused: Refused) -> dict:
    """The user reads the reason, the model the reason and the explanation."""
    line = user_notice.strip_ansi(refused.line)
    if why := user_notice.valid_line(line):
        logger.warning("hook answer: refused without its own line (%s): %r", why, line[:80])
        line = _WITHOUT_ITS_LINE
    return {"permissionDecision": "deny", "permissionDecisionReason": line,
            "additionalContext": _context((refused.explanation,))}


def render(event: str, answer: Answer) -> str:
    """Codex's hook output for ``event``, "" when there is nothing to say.

    The same document user_notice.emit writes for a hook process: Codex shows the user one line,
    without colour, and a model that reads of one it could not show is told so.
    """
    if answer.stop:
        return json.dumps({"continue": False})
    if answer.refused is not None:
        return _written({"hookSpecificOutput": {"hookEventName": event, **_deny(answer.refused)}})
    shown = []
    for line in map(user_notice.strip_ansi, answer.said.user):
        if why := user_notice.valid_line(line) or ("a second one" if shown else ""):
            logger.warning("hook answer: dropped a user line (%s): %r", why, line[:80])
        else:
            shown.append(line)
    output: dict = {}
    if shown:
        output["systemMessage"] = shown[0]
    if context := _context(answer.said.model, _MEMORIES_ELSEWHERE):
        if len(shown) < len(answer.said.user):
            context = user_notice.as_unsure(context)
        output["hookSpecificOutput"] = {"hookEventName": event, "additionalContext": context}
    return _written(output) if output else ""


def _written(output: dict) -> str:
    return json.dumps(replace_lone_surrogates(output), ensure_ascii=False)
