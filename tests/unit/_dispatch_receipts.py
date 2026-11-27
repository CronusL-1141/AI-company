"""Tool-completion payloads of dispatches, wakes and handbacks, shaped as the hosts send them.

The receipt dicts copy the key sets and order Claude Code returns (read off the
activity log of a live installation, values replaced); the Codex spawn is the
recorded fixture under tests/fixtures/codex. ``hook_payload`` passes a Claude Code
payload through the hook's own trimming (send_event._trim_payload, a verbatim copy of
hook_core's), so a test sees what the API sees: strings of the receipt cut at 500
characters, and an oversized payload stripped to the essential fields.
"""

from __future__ import annotations

import json
from pathlib import Path

from aiteam.hooks import send_event

CODEX_FIXTURE = (Path(__file__).resolve().parents[1] / "fixtures" / "codex" / "hooks" / "probe-0152"
                 / "capture-run4-subagent.jsonl")


def hook_payload(payload: dict) -> dict:
    """What the Claude Code hook sends for this payload (trimmed; stripped when too large)."""
    trimmed = send_event._trim_payload(payload)
    if len(json.dumps(trimmed).encode()) > send_event.MAX_PAYLOAD_BYTES:
        stripped = {k: v for k, v in trimmed.items() if k in send_event.ESSENTIAL_FIELDS}
        stripped["_stripped"] = True
        return stripped
    return trimmed


def agent_launched(agent_id: str, description: str, prompt: str, model: str = "model-alpha") -> dict:
    """Agent tool receipt of a background dispatch."""
    return {"isAsync": True, "status": "async_launched", "agentId": agent_id, "description": description,
            "resolvedModel": model, "prompt": prompt}


def agent_completed(agent_id: str, prompt: str, text: str) -> dict:
    """Agent tool receipt of a foreground dispatch: returned when the agent is done."""
    return {"status": "completed", "prompt": prompt, "agentId": agent_id,
            "content": [{"type": "text", "text": text}], "totalDurationMs": 4200, "totalTokens": 1234,
            "totalToolUseCount": 3}


def agent_input(description: str, prompt: str, subagent_type: str = "os-builder") -> dict:
    return {"description": description, "prompt": prompt, "subagent_type": subagent_type,
            "run_in_background": True}


def message_resumed(agent_id: str) -> dict:
    """SendMessage receipt when the message resumed an idle agent."""
    return {"success": True, "message": f"Resuming agent {agent_id[:7]}", "resumedAgentId": agent_id}


def message_queued(agent_id: str) -> dict:
    """SendMessage receipt for a running agent: queued, nobody woken."""
    return {"success": True, "message": f"Message queued for delivery to {agent_id} at its next tool round."}


HANDBACK_DELIVERED = {"success": True, "message": "Report delivered to your caller."}


def codex_spawn_completion() -> dict:
    """The recorded Codex PostToolUse of a spawn_agent call (its receipt names no agent id)."""
    for line in CODEX_FIXTURE.read_text(encoding="utf-8").splitlines():
        record = json.loads(line)
        payload = record["payload"]
        if record.get("argv_event") == "PostToolUse" and payload.get("tool_name") == "collaborationspawn_agent":
            return payload
    raise AssertionError("fixture has no spawn_agent completion")
