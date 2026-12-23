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

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from aiteam import paths
from aiteam.api.turns.facts import Answer, Refused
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


# Claude Code puts a longer string in a file and shows the model its first 2,000 characters.
_MAX_CONTEXT_CHARS = 10_000
# Their output is not JSON to Claude Code: it adds PreCompact's to the compaction's instructions and
# prints PostCompact's on the user's screen. An empty body is the only one that says nothing.
_SILENT_EVENTS = frozenset({"PreCompact", "PostCompact"})


def _context(model_lines: tuple[str, ...]) -> str:
    text = "\n".join(model_lines)
    if len(text) <= _MAX_CONTEXT_CHARS:
        return text
    kept = text[:_MAX_CONTEXT_CHARS - 100].rpartition("\n")[0]
    logger.warning("hook answer: %d characters of context cut to %d", len(text), len(kept))
    return f"{kept}\n…（超出长度上限，后面 {len(text) - len(kept)} 字未显示）"


def _deny(refused: Refused) -> dict:
    """The user reads the line, the model both.

    Claude Code shows the reason as the one red line of the refusal and hands it to the
    model as well, so it goes out plain and without a systemMessage, which would repeat it.
    """
    denied = {"permissionDecision": "deny", "additionalContext": refused.explanation}
    if why := user_notice.valid_line(refused.line):
        logger.warning("hook answer: refused without its user line (%s): %r", why, refused.line[:80])
        return denied
    return {**denied, "permissionDecisionReason": refused.line}


def render(event: str, answer: Answer) -> dict | None:
    """Claude Code's hook output for ``event``: {} when there is nothing to say, None for no output at all.

    The same document user_notice.emit writes for a hook process, user lines it would
    refuse left out.
    """
    if event in _SILENT_EVENTS:
        return None
    if answer.refused is not None:
        return replace_lone_surrogates({"hookSpecificOutput": {"hookEventName": event, **_deny(answer.refused)}})
    shown = []
    for line in answer.said.user:
        if why := user_notice.valid_line(line):
            logger.warning("hook answer: dropped a user line (%s): %r", why, line[:80])
        else:
            shown.append(line)
    output: dict = {}
    if shown:
        output["systemMessage"] = "\n".join(shown)
    specific: dict = {}
    if answer.said.model:
        specific["additionalContext"] = _context(answer.said.model)
    if answer.retry is not None:
        specific["retry"] = answer.retry
    if specific:
        output["hookSpecificOutput"] = {"hookEventName": event, **specific}
    return replace_lone_surrogates(output)


class HookResponse(JSONResponse):
    """What ``event`` is answered with, and the answer's ``sent`` once it is out.

    ``sent`` hears whether Claude Code was still there to read it: past its time limit it
    closes the connection and drops the output.
    """

    def __init__(self, request: Request, event: str, answer: Answer) -> None:
        super().__init__(render(event, answer))
        self._request, self._sent = request, answer.sent

    def render(self, content: dict | None) -> bytes:
        return b"" if content is None else super().render(content)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if self._sent is None:
            await super().__call__(scope, receive, send)
            return
        reached = False
        try:
            gone = await self._request.is_disconnected()
            await super().__call__(scope, receive, send)
            reached = not gone
        finally:
            try:
                await self._sent(reached)
            except Exception:  # noqa: BLE001 - the answer is out; what it said is then given again
                logger.exception("hook answer: what was said could not be recorded")
