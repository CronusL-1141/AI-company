"""Claude Code transcripts as the host writes them, for tests of what reads their tool calls.

The line shapes are those of real transcripts (host 2.1.3xx): one JSON object a line, a call
as a ``tool_use`` block of an ``assistant`` line and its result as a ``tool_result`` block of
a ``user`` line, with the structured response beside it. ``Transcript.live`` gives the hook
payloads of the same call, so a test can compare what either leaves in the database.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from aiteam.clock import utc_now


@dataclass
class Call:
    """One tool call: what the model asked for and what came back."""

    id: str
    tool: str = "Bash"
    input: dict = field(default_factory=lambda: {"command": "ls", "description": "list files"})
    response: object = field(default_factory=lambda: {"stdout": "a.txt\nb.txt", "stderr": "", "interrupted": False})
    text: str = "a.txt\nb.txt"
    failed: bool = False


def _now() -> datetime:
    """Now, to the millisecond, as transcripts date their lines."""
    now = utc_now()
    return now.replace(microsecond=now.microsecond // 1000 * 1000)


@dataclass
class Transcript:
    """One transcript file. Lines are dated ``tick`` apart from ``now`` on, each write after the last."""

    path: Path
    session_id: str
    cwd: str = "/work"
    agent_id: str = ""
    agent_type: str = ""
    now: datetime = field(default_factory=_now)
    tick: timedelta = timedelta(milliseconds=250)

    @classmethod
    def main(cls, projects: Path, session_id: str, *, cwd: str = "/work", slug: str = "-work", **more) -> Transcript:
        return cls(projects / slug / f"{session_id}.jsonl", session_id, cwd=cwd, **more)

    def subagent(self, agent_id: str, agent_type: str, *, workflow: str = "", **meta) -> Transcript:
        """The file of a sub-agent of this session, with its ``.meta.json`` beside it."""
        folder = self.path.with_suffix("") / "subagents"
        folder = folder / "workflows" / workflow if workflow else folder
        path = folder / f"agent-{agent_id}.jsonl"
        folder.mkdir(parents=True, exist_ok=True)
        path.with_suffix(".meta.json").write_text(json.dumps({"agentType": agent_type, **meta}), encoding="utf-8")
        return Transcript(path, self.session_id, self.cwd, agent_id, agent_type, self.now, self.tick)

    def start(self, *calls: Call, **fields) -> datetime:
        """The assistant line that starts these calls; when it says they started."""
        return self.line("assistant", {"role": "assistant", "content": [
            {"type": "tool_use", "id": call.id, "name": call.tool, "input": call.input} for call in calls]}, **fields)

    def end(self, call: Call, **fields) -> datetime:
        """The user line with this call's result; when it says it ended."""
        result = {"type": "tool_result", "tool_use_id": call.id, "content": call.text}
        response = f"Error: {call.text}" if call.failed else call.response
        return self.line("user", {"role": "user", "content": [{**result, "is_error": True} if call.failed else result]},
                         **{"toolUseResult": response, **fields})

    def run(self, call: Call) -> Call:
        self.start(call)
        self.end(call)
        return call

    def line(self, kind: str, message: dict, **fields) -> datetime:
        at, self.now = self.now, self.now + self.tick
        entry = {"type": kind, "sessionId": self.session_id, "cwd": self.cwd, "message": message,
                 "timestamp": at.isoformat(timespec="milliseconds").replace("+00:00", "Z"), **fields}
        self.write(json.dumps(entry) + "\n")
        return at

    def write(self, text: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as file:
            file.write(text)

    def live(self, event: str, call: Call | None = None) -> dict:
        """The payload Claude Code posts for ``event``, about ``call`` if it is a tool event."""
        payload = {"hook_event_name": event, "session_id": self.session_id, "cwd": self.cwd,
                   "transcript_path": str(self.path)}
        if self.agent_id:
            main = next(parent for parent in self.path.parents if parent.name == "subagents").parent
            payload |= {"agent_id": self.agent_id, "agent_type": self.agent_type,
                        "transcript_path": f"{main}.jsonl"}
            if event == "SubagentStop":
                payload["agent_transcript_path"] = str(self.path)
        if call is not None:
            payload |= {"tool_name": call.tool, "tool_input": call.input, "tool_use_id": call.id}
        if event == "PostToolUse":
            payload["tool_response"] = call.response
        if event == "PostToolUseFailure":
            payload["error"] = call.text
        return payload
