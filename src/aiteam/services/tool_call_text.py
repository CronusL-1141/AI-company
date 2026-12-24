"""What an activity row says of a Claude Code tool call: its identity check and one-line texts.

The one place both records of a call are worded in: the live one, from the host's hook
payload (aiteam.api.hook_translator), and the one filled in afterwards from the session's
transcript (aiteam.services.transcript_tool_calls), which holds the same input and
response. A call reads the same whichever of the two recorded it.

Every text is one line, cut to length and cleaned (clean_text): it comes from the host,
with no author to refuse it. Imported by the transcript reader's child process, so it
needs nothing beyond the standard library and that rule.
"""

from __future__ import annotations

import re

from aiteam.text_safety import clean_text

# How each host names this server's tools, which agent_activities.tool_name keeps. Claude
# Code: after the server, or for the one the plugin brings, after the plugin and the server.
CC_TOOL_PREFIXES = ("mcp__ai-team-os__", "mcp__plugin_ai-team-os_ai-team-os__")
# Codex turns the dashes into underscores.
_TOOL_PREFIXES = (*CC_TOOL_PREFIXES, "mcp__ai_team_os__")

# A tool_use_id usable as a call's identity. A call without one is recorded live under
# a random row id, so nothing else may record it a second time.
TOOL_USE_ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,200}")

# File edit tool names: their summary is the file.
FILE_EDIT_TOOLS = frozenset({"Edit", "Write"})

# The error of a failed call the host said nothing about.
FAILED = "failed"

_ROW_CHARS = 500  # the longest text a row keeps
_FIELD_CHARS = 200

# Tools whose interesting field is neither description nor command, so the
# generic fallback stringifies the whole input and truncates at 200 chars -
# which for these is a wall of JSON that says nothing. Each entry names the
# field that actually identifies the call.
_SUMMARY_FIELDS: dict[str, tuple[str, ...]] = {
    "Skill": ("skill", "args"),
    "SendMessage": ("summary", "to"),
    "TaskCreate": ("subject", "description"),
    "TaskUpdate": ("subject", "status", "owner"),
    "TaskGet": ("taskId",),
    "TaskStop": ("task_id",),
    "AskUserQuestion": ("question",),
    "ExitPlanMode": ("plan",),
    "EnterWorktree": ("name", "path"),
    "ExitWorktree": ("name", "path"),
    "WebFetch": ("url", "prompt"),
    "WebSearch": ("query",),
    "ToolSearch": ("query",),
}
_FILE_FIELDS = ("file_path", "path", "description")
_USUAL_FIELDS = ("description", "command", "file_path", "pattern")


def input_summary(tool_name: str, tool_input: object) -> str:
    """The call's input in one line; a file edit's is the file's path."""
    return clean_text(_raw_input_summary(tool_name, tool_input))[:_ROW_CHARS]


def _raw_input_summary(tool_name: str, tool_input: object) -> object:
    if isinstance(tool_input, str):
        return tool_input[:_FIELD_CHARS]
    if not isinstance(tool_input, dict):
        return ""
    for key in _SUMMARY_FIELDS.get(tool_name, ()):
        if value := tool_input.get(key):
            return str(value)[:_FIELD_CHARS]
    fields = _FILE_FIELDS if tool_name in FILE_EDIT_TOOLS else _USUAL_FIELDS
    # Last, and only if need be: a file's whole new content may be in there.
    return next((value for key in fields if (value := tool_input.get(key))), None) or str(tool_input)[:_FIELD_CHARS]


def output_summary(tool_response: object) -> str:
    """The start of what the tool gave back: its output, else its error output, else the whole
    response. Empty for a response that is neither an object nor text."""
    if isinstance(tool_response, dict):
        tool_response = str(tool_response.get("stdout") or tool_response.get("stderr") or tool_response)
    return clean_text(tool_response[:_ROW_CHARS]) if isinstance(tool_response, str) else ""


def clean_error(error: object) -> str:
    """The host's word on why a call failed, "" when it gave none."""
    return clean_text(error)[:_ROW_CHARS] if isinstance(error, str) else ""


def normalize_tool_name(full_name: str) -> str:
    """The tool's own name, without this server's prefix by either host; any other name as it is."""
    for prefix in _TOOL_PREFIXES:
        if full_name.startswith(prefix):
            return full_name[len(prefix):]
    return full_name
