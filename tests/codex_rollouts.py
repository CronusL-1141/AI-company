"""Codex session files ("rollouts") as the host writes them, for tests of what reads their tool calls.

Every line shape here is one of a real file (host 0.177 to 0.180; the lines copied into a
forked sub-agent's file 0.154), keys and order kept, with what was said and all ids and
paths replaced. ``Rollout.live`` gives what the OS' hook script posts of the same call, so a
test can compare what either leaves in the database.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path

from tests.cc_transcripts import _now

ROOT = "01a2a000-0000-7000-8000-000000000001"
OTHER_ROOT = "01a2a000-0000-7000-8000-000000000002"
CHILD = "01a2a100-0000-7000-8000-00000000000a"
GRANDCHILD = "01a2a200-0000-7000-8000-00000000000b"
REVIEW = "01a2a300-0000-7000-8000-00000000000c"
TURN = "01a2a001-1111-7000-8000-00000000000d"


@dataclass(frozen=True)
class CodexCall:
    """One tool call: as its hook events tell it, and what the session file has of it."""

    id: str
    tool: str
    input: object
    response: object
    item: dict | None = None  # the item of an ``item_completed`` line
    function: dict | None = None  # name, namespace and arguments of a ``function_call`` line
    output: object = ""  # of its ``function_call_output`` line

    def but(self, **item) -> CodexCall:
        """The same call with other fields in its item."""
        return replace(self, item={**self.item, **item})


def command(call_id: str = "exec-1", line: str = "ls", output: str = "a.txt\nb.txt\n", *, code: int = 0) -> CodexCall:
    return CodexCall(call_id, "Bash", {"command": line}, output, item={
        "type": "CommandExecution", "id": call_id, "process_id": "2904", "command": ["/bin/zsh", "-lc", line],
        "cwd": "file:///work", "parsed_cmd": [{"type": "unknown", "cmd": line}], "source": "unified_exec_startup",
        "status": "failed" if code else "completed", "aggregated_output": output, "exit_code": code,
        "duration": {"secs": 0, "nanos": 727943125}})


def patched(call_id: str = "exec-2", path: str = "/work/notes/a.md") -> CodexCall:
    text = f"*** Begin Patch\n*** Add File: {path}\n+line\n*** End Patch"
    done = "Success. Updated the following files:\nA a.md\n"
    return CodexCall(call_id, "apply_patch", {"command": text}, done, item={
        "type": "FileChange", "id": call_id, "changes": {path: {"type": "add", "content": "line\n"}},
        "status": "completed", "stdout": done, "stderr": ""})


def mcp(call_id: str = "exec-3", server: str = "ai-team-os", tool: str = "task_status", *, name: str = "",
        arguments: dict | None = None, result: dict | None = None) -> CodexCall:
    arguments = {"task_id": "t-1"} if arguments is None else arguments
    result = result or {"content": [{"type": "text", "text": "{\"success\": true}"}], "isError": False}
    return CodexCall(call_id, name or f"mcp__{server.replace('-', '_')}__{tool}", arguments, result, item={
        "type": "McpToolCall", "id": call_id, "server": server, "tool": tool, "arguments": arguments,
        "readOnlyHint": True, "status": "completed", "result": result, "duration": {"secs": 0, "nanos": 86992083}})


def image(call_id: str = "exec-4") -> CodexCall:
    return CodexCall(call_id, "view_image", {"path": "/work/图 1.png"}, {}, item={
        "type": "ImageView", "id": call_id, "path": "file:///work/%E5%9B%BE%201.png"})


def sleep(call_id: str = "call_5") -> CodexCall:
    return CodexCall(call_id, "clocksleep", {"duration_ms": 60000}, "Sleep completed.", item={
        "type": "Extension", "kind": "clock.sleep", "id": call_id, "durationMs": 60000})


def search(call_id: str = "exec-6") -> CodexCall:
    return CodexCall(call_id, "webrun", {"search_query": [{"q": "x"}]}, {}, item={
        "type": "Extension", "kind": "web.search", "id": call_id, "query": "x",
        "action": {"type": "search", "query": None, "queries": ["x"]},
        "results": [{"type": "text_result", "domain": "example.org", "ref_id": "turn0search0", "snippet": "s",
                     "title": "t", "url": "https://example.org/"}]})


def function(call_id: str = "call_7", name: str = "send_message", namespace: str | None = "collaboration",
             arguments: dict | None = None, output: object = "") -> CodexCall:
    arguments = {"target": "/root", "message": "gAAAAAB"} if arguments is None else arguments
    return CodexCall(call_id, (namespace or "") + name, arguments, output,
                     function={"name": name, **({"namespace": namespace} if namespace else {}),
                               "arguments": json.dumps(arguments)}, output=output)


def spawn(call_id: str = "call_8", task: str = "sql") -> CodexCall:
    return function(call_id, "spawn_agent", arguments={
        "task_name": task, "fork_turns": "none", "model": "a-model", "message": "gAAAAAB"},
        output=json.dumps({"task_name": f"/root/{task}"}))


@dataclass
class Rollout:
    """The session file of one thread. Lines are dated ``tick`` apart from ``now`` on, each write after the last."""

    folder: Path  # the Codex home
    thread_id: str = ROOT
    session_id: str = ROOT
    cwd: str = "/work"
    source: object = "cli"
    agent: dict = field(default_factory=dict)  # nickname, role and parent of a sub-agent
    suffix: str = ""  # "_<rollout id>" for a thread set back to an earlier turn
    now: datetime = field(default_factory=_now)
    tick: timedelta = timedelta(milliseconds=250)
    ordinal: int = 0
    head: dict = field(default_factory=dict)  # further fields of the first line

    @property
    def path(self) -> Path:
        name = f"rollout-2026-12-23T08-00-{int(self.thread_id[-2:], 16):02d}-{self.thread_id}{self.suffix}.jsonl"
        return self.folder / "sessions" / "2026" / "12" / "23" / name

    def subagent(self, thread_id: str = CHILD, name: str = "Ada the 2nd", role: str = "explorer", **more) -> Rollout:
        """The file of a sub-agent this thread dispatched."""
        spawned = {"parent_thread_id": self.thread_id, "depth": 1, "agent_path": "/root/sql",
                   "agent_nickname": name, "agent_role": role}
        return Rollout(self.folder, thread_id, self.session_id, self.cwd, {"subagent": {"thread_spawn": spawned}},
                       {"agent_nickname": name, "agent_role": role, "parent_thread_id": self.thread_id},
                       now=self.now, **more)

    def review(self, thread_id: str = REVIEW) -> Rollout:
        """The file of a review this thread asked for."""
        return Rollout(self.folder, thread_id, self.session_id, self.cwd, {"subagent": "review"},
                       {"parent_thread_id": self.thread_id}, now=self.now)

    def begin(self) -> Rollout:
        """The first line, which every write below puts there if it is not yet."""
        if not self.path.exists():
            self._line("session_meta", {
                "session_id": self.session_id, "id": self.thread_id, **self.agent,
                "timestamp": _iso(self.now), "cwd": self.cwd, "originator": "codex-tui", "cli_version": "0.180.0",
                "source": self.source, "thread_source": "user", "model_provider": "openai",
                "base_instructions": {"text": "You are Codex"}, "history_mode": "paginated", **self.head})
        return self

    def run(self, *calls: CodexCall, took: timedelta = timedelta(milliseconds=250)) -> CodexCall:
        """The whole of each call."""
        for call in calls:
            if call.item is not None:
                self.item(call.item, took=took)
            else:
                self.start(call)
                self.end(call)
        return calls[-1]

    def item(self, item: dict, *, took: timedelta = timedelta(milliseconds=250), thread_id: str = "") -> datetime:
        """The line of an item that is done; when it says it was."""
        at = self.now
        self.event("item_completed", thread_id=thread_id or self.thread_id, turn_id=TURN, item=item,
                   started_at_ms=_ms(at - took), completed_at_ms=_ms(at))
        return at

    def start(self, call: CodexCall) -> datetime:
        return self._response("function_call", status="completed", id=f"fc_{call.id}", **call.function, call_id=call.id)

    def end(self, call: CodexCall, output: object = None) -> datetime:
        return self._response("function_call_output", id=f"fco_{call.id}", call_id=call.id,
                              output=call.output if output is None else output)

    def event(self, kind: str, **payload) -> datetime:
        return self._line("event_msg", {"type": kind, **payload})

    def _response(self, kind: str, **payload) -> datetime:
        return self._line("response_item", {
            "type": kind, **payload, "internal_chat_message_metadata_passthrough": {
                "turn_id": TURN, "create_time": self.now.timestamp()}})

    def _line(self, kind: str, payload: dict) -> datetime:
        if kind != "session_meta":
            self.begin()
        at, self.now = self.now, self.now + self.tick
        entry = {"timestamp": _iso(at), "ordinal": self.ordinal, "type": kind, "payload": payload}
        self.write(json.dumps(entry) + "\n")
        self.ordinal += 1
        return at

    def write(self, text: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as file:
            file.write(text)

    def live(self, event: str, call: CodexCall | None = None, *, observed: bool = True) -> dict:
        """What the hook script posts for ``event``; without the thread's identity if it could not be ``observed``."""
        child = self.agent.get("agent_nickname", "")
        payload = {"hook_event_name": event, "harness": "codex", "session_id": self.session_id, "turn_id": TURN,
                   "cwd": self.cwd, "transcript_path": str(self.path), "agent_id": self.thread_id if child else ""}
        if observed:
            payload |= {"agent_name": child or "Codex Leader", "codex_observation": {
                "version": 1, "actor_id": self.thread_id, "root_session_id": self.session_id,
                "parent_thread_id": self.agent["parent_thread_id"] if child else None,
                "source_kind": "subagent" if child else self.source, "agent_name": child or "Codex Leader",
                "agent_role": self.agent.get("agent_role", ""), "model": "a-model",
                "transcript_path": str(self.path), "cli_version": "0.180.0"}}
        if call is not None:
            payload |= {"tool_name": call.tool, "tool_input": call.input, "tool_use_id": call.id}
        if event == "PostToolUse":
            payload |= {"tool_response": call.response, "_codex_completion_observed_at": _now().isoformat()}
        return payload


def _iso(at: datetime) -> str:
    return at.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _ms(at: datetime) -> int:
    return round(at.timestamp() * 1000)
