"""What the probe's pieces agree on: the markers that pick a response, the hook output
each response carries, the Codex argument templates, and the JSONL logs.

Standard library only: the host runs a copy of this file (beside probe_capture.py)
from the probe's root folder.
"""

from __future__ import annotations

import fcntl
import json
import re
import secrets
import time
from pathlib import Path
from typing import Any

# A marker anywhere in a payload picks the response. The http channels answer the
# plain markers, the MCP tool the "mcp" ones, so one command tells which handler acted.
HTTP_MODES: dict[str, tuple[str, ...]] = {
    # mode: events it applies to
    "deny": ("PreToolUse",),
    "context": ("PreToolUse", "PostToolUse", "UserPromptSubmit", "SubagentStart"),
    "block": ("UserPromptSubmit",),
    "slow": ("PreToolUse", "UserPromptSubmit"),
    "drop": ("PreToolUse", "UserPromptSubmit"),
    "error500": ("PreToolUse", "UserPromptSubmit"),
    "badjson": ("PreToolUse", "UserPromptSubmit"),
}
MCP_MODES: dict[str, tuple[str, ...]] = {
    "mcpdeny": ("PreToolUse",),
    "mcpcontext": ("PreToolUse", "PostToolUse", "UserPromptSubmit", "SubagentStart", "SessionStart"),
    "mcperror": ("PreToolUse", "UserPromptSubmit"),
    "mcpdrop": ("PreToolUse", "UserPromptSubmit"),
    "mcpslow": ("PreToolUse", "UserPromptSubmit"),
    "mcpstructured": ("PreToolUse",),
}
DENY_TAG = "PROBE-DENY"
CONTEXT_TAG = "PROBE-CONTEXT"
BLOCK_TAG = "PROBE-BLOCK"


def marker(mode: str) -> str:
    return f"probe-{mode}"


def pick_mode(text: str, event: str, modes: dict[str, tuple[str, ...]]) -> str | None:
    """The mode whose marker is in ``text`` and which applies to ``event``.

    Longer markers win, so ``probe-mcpdeny`` is never read as ``probe-deny``.
    """
    for mode in sorted(modes, key=len, reverse=True):
        if event in modes[mode] and marker(mode) in text:
            return mode
    return None


def tag(kind: str, channel: str, event: str) -> str:
    """A text the transcript can be searched for: kind, who answered, for what, and a nonce."""
    return f"{kind}[{channel} {event} {secrets.token_hex(3)}]"


def hook_output(mode: str, channel: str, event: str) -> dict[str, Any]:
    """The hook output (CC and Codex share the shape) a decision-carrying mode answers with."""
    if mode in ("deny", "mcpdeny", "mcpstructured"):
        return {"hookSpecificOutput": {
            "hookEventName": event, "permissionDecision": "deny",
            "permissionDecisionReason": tag(DENY_TAG, channel, event),
        }}
    if mode in ("context", "mcpcontext"):
        return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": tag(CONTEXT_TAG, channel, event)}}
    if mode == "block":
        return {"decision": "block", "reason": tag(BLOCK_TAG, channel, event)}
    return {}


# -- Codex mcp_tool argument templates ------------------------------------------------

# The documented fields of each event Codex hooks the OS registers (common fields first).
_COMMON = ("session_id", "transcript_path", "cwd", "hook_event_name", "model")
CODEX_EVENT_FIELDS: dict[str, tuple[str, ...]] = {
    "SessionStart": (*_COMMON, "permission_mode", "source"),
    "UserPromptSubmit": (*_COMMON, "permission_mode", "turn_id", "prompt"),
    "PreToolUse": (*_COMMON, "permission_mode", "turn_id", "tool_name", "tool_use_id", "tool_input"),
    "PostToolUse": (*_COMMON, "permission_mode", "turn_id", "tool_name", "tool_use_id", "tool_input",
                    "tool_response"),
    "SubagentStart": (*_COMMON, "permission_mode", "turn_id", "agent_id", "agent_type"),
    "SubagentStop": (*_COMMON, "permission_mode", "turn_id", "agent_id", "agent_type", "agent_transcript_path",
                     "stop_hook_active", "last_assistant_message"),
    "Stop": (*_COMMON, "permission_mode", "turn_id", "stop_hook_active", "last_assistant_message"),
}
# Fields every event above carries for sure: a template of only these cannot fail.
CODEX_SAFE_FIELDS = ("session_id", "hook_event_name", "cwd")


def codex_template(probe_id: str, fields: tuple[str, ...]) -> dict[str, Any]:
    """An mcp_tool ``input`` passing each field whole (a whole-value placeholder keeps its JSON type)."""
    return {"probe_id": probe_id, **{field: "${" + field + "}" for field in fields}}


class TemplateError(ValueError):
    pass


_PLACEHOLDER = re.compile(r"\$\{([^{}]+)\}")


def expand_template(template: dict[str, Any], event: dict[str, Any]) -> dict[str, Any]:
    """Codex's expansion of mcp_tool arguments (codex-rs hooks engine, mcp_runner.rs, 0.179.0).

    A whole-value placeholder keeps the field's JSON type, one inside text renders as
    text, a dotted path walks objects, and a missing field fails the hook. There is no
    placeholder for the whole event.
    """
    return {key: _expand(value, event) for key, value in template.items()}


def _expand(value: Any, event: dict[str, Any]) -> Any:
    if isinstance(value, dict):
        return expand_template(value, event)
    if isinstance(value, list):
        return [_expand(item, event) for item in value]
    if not isinstance(value, str):
        return value
    found = list(_PLACEHOLDER.finditer(value))
    if not found:
        return value
    if len(found) == 1 and found[0].start() == 0 and found[0].end() == len(value):
        return _resolve(event, found[0].group(1))
    parts, previous = [], 0
    for match in found:
        parts.append(value[previous:match.start()])
        resolved = _resolve(event, match.group(1))
        parts.append(resolved if isinstance(resolved, str) else json.dumps(resolved, separators=(",", ":")))
        previous = match.end()
    parts.append(value[previous:])
    return "".join(parts)


def _resolve(event: Any, path: str) -> Any:
    value = event
    for field in path.split("."):
        if not isinstance(value, dict) or field not in value:
            raise TemplateError(f"hook input placeholder `${{{path}}}` was not found")
        value = value[field]
    return value


# -- logs ----------------------------------------------------------------------------


def append_jsonl(path: Path, record: dict[str, Any]) -> None:
    """One line per record; hooks of one event run in parallel, so the append is locked."""
    line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    with open(path, "ab") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            handle.write(line)
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            records.append(json.loads(line))
    return records


def stamp() -> dict[str, Any]:
    now = time.time()
    return {"t": round(now, 3), "at": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now))}


def parse_json(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return None


# Proxy variables whose values may carry credentials: kept as scheme://host:port only.
PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy",
              "no_proxy")


def mask_proxy(name: str, value: str) -> str:
    if name.lower() == "no_proxy":
        return value
    return re.sub(r"://[^@/]*@", "://***@", value)
