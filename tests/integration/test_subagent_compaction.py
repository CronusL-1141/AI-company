"""A sub-agent's context is compacted: its session's own account stays as it was, and it starts again as itself.

Claude Code compacts a sub-agent on its own and fires the same three events as for the session,
all with the session's id: PreCompact, SessionStart (source compact) and PostCompact. ``agent_id``
is what tells them apart. Real API process, real hook scripts.
"""

from __future__ import annotations

import json
from functools import partial

import pytest

from tests.integration import test_cc_hook_entries as entries
from tests.integration.test_cc_hook_entries import SESSION, Side, common, database, dispatched, side  # noqa: F401

pytestmark = entries.pytestmark

AGENT = {"agent_id": "abuilder1", "agent_type": "builder"}


def said(one: Side, by, name: str, **fields: object) -> str:
    answer = by({**common(one), "hook_event_name": name, **fields})
    return "\n".join(answer["user"] + answer["model"])


def account(one: Side) -> dict[str, object]:
    """What OS keeps of the session itself: its context record, its facts, its Leader and team, what it was told."""
    folder = one.root / "home" / ".aiteam"
    return {
        "files": {path.name: path.read_bytes() for name in ("brief-state", "session-facts")
                  for path in sorted((folder / name).iterdir())},
        "agents": one.rows("select id, name, status, last_active_at, project_id, model, tokens_measured_at from agents"
                           f" where session_id = '{SESSION}' order by id"),
        "teams": one.rows("select id, status, updated_at from teams order by id"),
        "notices": one.rows("select count(*) from notice_deliveries"),
    }


def works_on(one: Side) -> None:
    """The sub-agent's own transcript, begun with its dispatch; the session has dispatched another builder since."""
    [call] = json.loads(one.transcript.read_text(encoding="utf-8").splitlines()[-1])["message"]["content"]
    own = one.transcript.with_suffix("") / "subagents" / f"agent-{AGENT['agent_id']}.jsonl"
    own.parent.mkdir(parents=True, exist_ok=True)
    message = {"role": "user", "content": call["input"]["prompt"]}
    first = {"type": "user", "agentId": AGENT["agent_id"], "message": message}
    own.write_text(json.dumps(first) + "\n", encoding="utf-8")
    another = {**call, "id": "toolu_another", "input": {**call["input"], "prompt": "数一下文件"}}
    message = {"role": "assistant", "content": [another]}
    with one.transcript.open("a", encoding="utf-8") as transcript:
        transcript.write(json.dumps({"type": "assistant", "message": message}) + "\n")


def compacted(one: Side, by, **whose: str) -> str:
    """The three events of one compaction in the host's order; what the new context starts with."""
    said(one, by, "PreCompact", trigger="auto", custom_instructions=None, **whose)
    start = said(one, one.by_processes, "SessionStart", source="compact", **whose)
    said(one, by, "PostCompact", trigger="auto", compact_summary="总结", **whose)
    return start


@pytest.mark.parametrize("entry", ["posted", "processes"])
async def test_a_sub_agents_compaction_is_its_own(side, entry) -> None:  # noqa: F811
    """Posted by Claude Code, or run as processes by a session opened before the update."""
    one = side("only")
    by = one.by_claude_code if entry == "posted" else one.by_processes
    event = partial(said, one, by)
    assert "未关 1 条" in said(one, one.by_processes, "SessionStart", source="startup")
    event("UserPromptSubmit", prompt="开工")
    dispatched(one)
    dispatch = {"tool_name": "Agent", "tool_input": {"subagent_type": "builder", "prompt": "改完跑测试"}}
    assert "本会话开始派工" in event("PreToolUse", tool_use_id="toolu_first", **dispatch)
    opening = event("SubagentStart", **AGENT)
    assert "第 3 条进展" in opening and "注释用英文" in opening
    works_on(one)
    before = account(one)

    assert compacted(one, by, **AGENT) == opening

    assert account(one) == before
    assert "本会话开始派工" not in event("PreToolUse", tool_use_id="toolu_second", **dispatch), "said once per context"
    lines = (one.root / "home" / ".aiteam" / "compact-events.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["agent_id"] for line in lines] == [AGENT["agent_id"]]

    # The session's own compaction still moves its record on, and brings its brief back.
    assert "未关 1 条" in compacted(one, by)
    assert account(one)["files"] != before["files"]
    assert "本会话开始派工" in event("PreToolUse", tool_use_id="toolu_third", **dispatch)
