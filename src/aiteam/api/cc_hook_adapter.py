"""Claude Code's side of the hook entry: its raw payload in, its hook output out.

Claude Code posts these events itself (aiteam.hooks.http_hooks), so what the forwarding
script used to do before sending happens here, with the same functions: drop the tools
OS ignores, name the session's team, cut oversized fields. The result is the event the
translator has always received. What OS does with an event is not decided here.

One field the script filled in has no substitute: a payload without ``cwd`` got the
script's own working directory. Claude Code sends ``cwd`` in every payload; without it
the event is handled as one whose directory is unknown.
"""

from __future__ import annotations

import json
import logging

from aiteam import paths
from aiteam.hooks import hook_core, user_notice
from aiteam.services.tool_call_records import IGNORED_TOOLS
from aiteam.surrogates import replace_lone_surrogates

logger = logging.getLogger(__name__)

TOOL_EVENTS = ("PreToolUse", "PostToolUse", "PostToolUseFailure")
_TEAM_EVENTS = ("SubagentStart", "SubagentStop")


def _team_of(session_id: object) -> str | None:
    """The Claude Code team this session leads, by the team files of its config folder."""
    if not session_id:
        return None
    for path in sorted((paths.cc_config_dir() / "teams").glob("*/config.json")):
        try:
            config = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.info("Claude Code team file not read: %s (%s)", path, exc)
            continue
        if isinstance(config, dict) and config.get("leadSessionId") == session_id:
            return config.get("name")
    return None


def normalize(payload: dict) -> dict | None:
    """The internal event of a raw payload, or None when there is nothing to record: a tool OS ignores,
    or a payload whose very skeleton is too large.

    Blocking (a sub-agent event reads the session's team files); runs with the
    session's config folder bound.
    """
    event = dict(payload)
    name = event.get("hook_event_name", "")
    if name in TOOL_EVENTS and event.get("tool_name", "") in IGNORED_TOOLS:
        return None
    if name in _TEAM_EVENTS and "cc_team_name" not in event:
        if team := _team_of(event.get("session_id")):
            event["cc_team_name"] = team
    event = hook_core.trim_payload(event)
    size = len(json.dumps(event).encode("utf-8"))
    if size <= hook_core.MAX_PAYLOAD_BYTES:
        return event
    logger.info("Claude Code hook payload cut to its essential fields (%d bytes): %s", size, name)
    kept = {key: value for key, value in event.items() if key in hook_core.ESSENTIAL_FIELDS}
    body = hook_core.fit_body({**kept, "_stripped": True, "_original_size": size}, name)
    return None if body is None else json.loads(body)


def deny(reason: str, explanation: str) -> dict:
    """Claude Code's output refusing a tool call: the user reads ``reason``, the model ``explanation`` too.

    Claude Code shows the reason as the one red line of the refusal and hands it to the
    model as well, so it goes out plain and without a systemMessage, which would repeat it.
    """
    specific = {"hookEventName": "PreToolUse", "permissionDecision": "deny", "additionalContext": explanation}
    if why := user_notice.valid_line(reason):
        logger.warning("hook answer: refused without its user line (%s): %r", why, reason[:80])
    else:
        specific["permissionDecisionReason"] = reason
    return replace_lone_surrogates({"hookSpecificOutput": specific})


def render(event: str, user_lines: tuple[str, ...] = (), model_lines: tuple[str, ...] = ()) -> dict:
    """Claude Code's hook output for ``event``; {} when there is nothing to say.

    The same document user_notice.emit writes for a hook process, user lines it would
    refuse left out.
    """
    shown = []
    for line in user_lines:
        if why := user_notice.valid_line(line):
            logger.warning("hook answer: dropped a user line (%s): %r", why, line[:80])
        else:
            shown.append(line)
    output: dict = {}
    if shown:
        output["systemMessage"] = "\n".join(shown)
    if model_lines:
        output["hookSpecificOutput"] = {"hookEventName": event, "additionalContext": "\n".join(model_lines)}
    return replace_lone_surrogates(output)
