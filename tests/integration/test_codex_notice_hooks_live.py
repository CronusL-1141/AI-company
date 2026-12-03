"""Codex hook subprocesses against an isolated real API, including DB reopen.

This proves the protocol and delivery ledger, not native TUI visibility.
"""
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

from tests.integration.test_user_notice_hooks_live import ROOT, LiveAPI, _project

HOOKS = ROOT / "plugin/harness/codex/hooks"


@pytest.fixture()
def live(tmp_path):
    api = LiveAPI(tmp_path)
    # Detectors and hooks must never read the developer's installed adapter.
    api.env.update(CODEX_HOME=str(api.home / ".codex"),
                   AITEAM_CODEX_STATE_DIR=str(tmp_path / "codex-state"),
                   AITEAM_STATE_DIR=str(tmp_path / "state"))
    api.start()
    try:
        yield api
    finally:
        api.stop()
        api.client.close()


def hook(api, event, session, project, source="startup"):
    script = "session_bootstrap_codex.py" if event == "SessionStart" else "channel_unread_codex.py"
    args = [] if event == "SessionStart" else ["leader-codex"]
    payload = {"session_id": session, "thread_id": session, "source": source,
               "cwd": str(project), "hook_event_name": event, "prompt": "test"}
    result = subprocess.run([sys.executable, str(HOOKS / script), *args], input=json.dumps(payload),
                            text=True, capture_output=True, cwd=project, env=api.env, timeout=20)
    assert result.returncode == 0, result.stderr
    document = json.loads(result.stdout) if result.stdout.strip() else {}
    assert set(document) <= {"continue", "stopReason", "suppressOutput", "systemMessage", "hookSpecificOutput"}
    assert set(document.get("hookSpecificOutput", {})) <= {"hookEventName", "additionalContext"}
    text = document.get("systemMessage", "")
    assert len(text.splitlines()) <= 1
    assert "\x1b" not in text
    return document


def deliveries(api, session):
    return [delivery for key in api.notices() for delivery in api.deliveries(key, session)]


def test_start_prompt_protocol_and_delivery_survive_api_restart(live):
    project = _project(live)
    session = "codex-notice-protocol"
    start = hook(live, "SessionStart", session, project)
    assert start.get("systemMessage", "").startswith("[AI Team OS] ")
    assert start.get("hookSpecificOutput", {}).get("additionalContext")
    assert len(deliveries(live, session)) == 1
    hook(live, "UserPromptSubmit", session, project)
    live.restart()  # only the fixture-owned process, on its isolated DB/port
    rows = deliveries(live, session)
    first = next(row for row in rows if row["event"] == "SessionStart:startup")
    assert first["emitted_at"] is not None
    assert len({row["key"] for row in rows}) == len(rows)
    hook(live, "UserPromptSubmit", session, project)
    rows = deliveries(live, session)
    assert len({row["key"] for row in rows}) == len(rows)


def test_concurrent_start_and_prompt_do_not_duplicate_claims(live):
    project = _project(live)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(hook, live, event, "codex-first-turn", project)
                   for event in ("SessionStart", "UserPromptSubmit")]
        outputs = [future.result() for future in futures]
    rows = deliveries(live, "codex-first-turn")
    assert rows
    assert len({row["key"] for row in rows}) == len(rows)
    assert sum(bool(d.get("systemMessage")) for d in outputs) == len(rows)


def test_offline_codex_line_is_imported_after_recovery(live):
    project = _project(live)
    live.stop()
    down = hook(live, "SessionStart", "codex-offline", project)
    assert down.get("systemMessage", "").startswith("[AI Team OS] OS 服务正在启动")
    assert "OS API 尚未就绪" in down["hookSpecificOutput"]["additionalContext"]
    live.start()
    owed = hook(live, "UserPromptSubmit", "codex-offline", project)
    assert owed["hookSpecificOutput"]["additionalContext"].startswith(
        "[AI Team OS] Codex 适配已加载；OS API 可达。"), "the prompt brings the start it owed"
    rows = deliveries(live, "codex-offline")
    assert any(row["key"] == "api_starting" and row["event"] == "local:SessionStart:startup" for row in rows)
    assert not list((live.home / ".aiteam/start-owed").glob("codex.*.json"))

    # A compaction inside a running Codex: nothing is starting the API, so it is down.
    live.stop()
    compacted = hook(live, "SessionStart", "codex-offline-2", project, source="compact")
    assert "Codex" in compacted["systemMessage"]
    live.start()
    hook(live, "UserPromptSubmit", "codex-offline-2", project)
    rows = deliveries(live, "codex-offline-2")
    assert any(row["key"].startswith("api_down") and row["event"].startswith("local:") for row in rows)


MEMORY_HEADER = "=== 方向记忆（团队共享·必须遵守） ==="


def _remember(api, content):
    created = api.client.post("/api/memories", json={"content": content, "kind": "constraint", "scope": "global"})
    assert created.status_code == 200, created.text


def _context_of(document):
    return document.get("hookSpecificOutput", {}).get("additionalContext", "")


def _records(api):
    folder = api.home / ".aiteam" / "brief-state"
    return {record["session_id"]: record for record in
            (json.loads(path.read_text(encoding="utf-8")) for path in folder.glob("codex.*.json"))}


def test_codex_start_and_resume_inject_the_direction_memories(live):
    """Named acceptance (docs/session-brief-slim-design.md §10.3.9): the Codex main session's memories.

    Real Codex hooks against an isolated real API: a start brings the section, a resume
    keeps the context that has it, a change goes out whole, a resume this machine has no
    record of gets the section, and a start the API missed gets it at the first prompt.
    """
    project = _project(live)
    _remember(live, "CODEX-LIVE-MEMORY-ONE 方向层约束")
    started = _context_of(hook(live, "SessionStart", "codex-memories", project))
    assert MEMORY_HEADER in started and "CODEX-LIVE-MEMORY-ONE" in started
    assert "CODEX-LIVE-MEMORY-ONE" not in _context_of(hook(live, "SessionStart", "codex-memories", project,
                                                          source="resume")), "the context already has it"
    _remember(live, "CODEX-LIVE-MEMORY-TWO 新增一条")
    changed = _context_of(hook(live, "SessionStart", "codex-memories", project, source="resume"))
    assert "自上次注入后有变化，以这一份为准" in changed
    assert "CODEX-LIVE-MEMORY-ONE" in changed and "CODEX-LIVE-MEMORY-TWO" in changed
    elsewhere = _context_of(hook(live, "SessionStart", "codex-no-record", project, source="resume"))
    assert MEMORY_HEADER in elsewhere and "CODEX-LIVE-MEMORY-TWO" in elsewhere, "no record: owed the section"

    live.stop()
    down = hook(live, "SessionStart", "codex-cold", project)
    assert "CODEX-LIVE-MEMORY" not in _context_of(down)
    live.start()
    prompt = _context_of(hook(live, "UserPromptSubmit", "codex-cold", project))
    assert "补上此前没送到的方向记忆" in prompt and "CODEX-LIVE-MEMORY-TWO" in prompt
    assert "CODEX-LIVE-MEMORY" not in _context_of(hook(live, "UserPromptSubmit", "codex-cold", project))

    records = _records(live)
    assert {"codex-memories", "codex-no-record", "codex-cold"} <= set(records)
    assert all(records[s]["memories"] and records[s]["start"] is None
               for s in ("codex-memories", "codex-no-record", "codex-cold"))
