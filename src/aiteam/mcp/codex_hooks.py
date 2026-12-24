"""What Codex sends OS at its hook events, over the MCP connection it already has open.

Codex calls ``TOOL`` for each event of ``EVENTS`` (an ``mcp_tool`` hook) and reads the text it
gets back like the output of a hook process. The tool is on no list: the channel answers it by
name (aiteam.mcp._hook_channel).

Codex hands over the fields a registration lists and no others, and a hook fails when a listed
one is missing from the payload: these are the fields every payload of the event has. The
registration, these lists and limits included, is what the user trusts, so a change here has
every user asked again. Standard library only, for the installers and checks to load.
"""

from typing import NamedTuple

TOOL = "os_hook_event"

# Constants a prompt's registration may add: the inbox name its session reads as, and the project
# it belongs to instead of its folder's.
READER = "reader"
PROJECT = "project_id"


class HookEvent(NamedTuple):
    fields: tuple[str, ...]
    timeout_s: int  # after which Codex goes on without the answer, with a red line on the user's screen


_EVERY = ("session_id", "turn_id", "transcript_path", "cwd", "hook_event_name", "model", "permission_mode")
_CALL = (*_EVERY, "tool_name", "tool_input", "tool_use_id")
_SUBAGENT = (*_EVERY, "agent_id", "agent_type")
_LAST_WORD = ("stop_hook_active", "last_assistant_message")

EVENTS = {
    "PreToolUse": HookEvent(_CALL, 10),
    "PostToolUse": HookEvent((*_CALL, "tool_response"), 5),
    "UserPromptSubmit": HookEvent((*_EVERY, "prompt"), 10),
    "SubagentStart": HookEvent(_SUBAGENT, 10),
    "SubagentStop": HookEvent((*_SUBAGENT, "agent_transcript_path", *_LAST_WORD), 5),
    "Stop": HookEvent((*_EVERY, *_LAST_WORD), 5),
}
