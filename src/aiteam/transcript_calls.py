"""What a read of a session's transcript finds, in the words of it that pass between modules.

A reader (aiteam.services.transcript_tool_calls for Claude Code, codex_rollout_calls there for
Codex) takes them from a file, aiteam.api.tool_call_reconcile decides what of them is missing,
aiteam.storage.transcript_tool_calls writes it.

A leaf module (standard library only), like aiteam.usage_tally: a long read runs in a child
process, which imports nothing it does not need. Everything else takes these from aiteam.types.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class TranscriptPosition:
    """How far a transcript was read: whole lines up to ``offset``, ending in what ``anchor``
    digests. ``open``: where the calls start that had no result by then, by tool_use_id."""

    offset: int = 0
    anchor: str = ""
    open: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class TranscriptCallStart:
    tool_use_id: str
    tool_name: str
    input_summary: str
    at: str  # ISO 8601, UTC
    line: int  # where its line begins in the file
    turn_id: str | None = None  # the turn it is of, for a host that tells


@dataclass(frozen=True)
class TranscriptCallEnd:
    tool_use_id: str
    at: str  # ISO 8601, UTC
    line: int
    started: int | None  # the line of its start, None for a call from before what is read
    output_summary: str = ""
    error: str | None = None  # why it failed, None for a call that completed
    ran: bool = True  # False for a call the host turned down before running it


TranscriptCallEvent = TranscriptCallStart | TranscriptCallEnd


@dataclass
class TranscriptBatch:
    """What one read found, in file order; ``more`` when it stopped at its limit, not at the end."""

    position: TranscriptPosition
    more: bool = False
    starts: list[TranscriptCallStart] = field(default_factory=list)
    ends: list[TranscriptCallEnd] = field(default_factory=list)
    cwd: str = ""  # where the first of them ran
    agent_type: str = ""  # a sub-agent's, as its hooks name it

    @classmethod
    def from_json(cls, raw: dict[str, Any]) -> TranscriptBatch:
        return cls(**{**raw, "position": TranscriptPosition(**raw["position"]),
                      "starts": [TranscriptCallStart(**call) for call in raw["starts"]],
                      "ends": [TranscriptCallEnd(**call) for call in raw["ends"]]})
