"""Claude Code's own POST against the hook processes it replaced: same rows, same answer.

Real API processes on temporary databases. Every payload is what Claude Code hands a hook.
One side gets it the way sessions opened before the update still send it: the forwarding
script, then on PostToolUse the watermark and deep-review scripts, each a process with the
payload on stdin. The other side gets it as Claude Code posts it now: the raw payload to the
address the installer's registration names.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import urllib.request
from pathlib import Path

import pytest
from testlib import script_module

from aiteam.hooks import http_hooks
from aiteam.storage.connection import close_db
from aiteam.storage.repository import StorageRepository
from aiteam.types import EcosystemDeepReview, EcosystemRepoProfile
from tests.integration.test_hook_ingest_counts_restart import _Api, _free_port
from tests.unit.hooks.test_agent_watermark import (
    AGENT,
    HANDOFF,
    agent_result_payload,
    tool_payload,
    write_agent_transcript,
)

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the API stand-in's shims are POSIX scripts")

ROOT = Path(__file__).resolve().parents[2]
HOOKS = ROOT / "plugin" / "hooks"
golden = script_module("compute_cc_hook_golden")
POSTED = {event for event, _matcher, _timeout in http_hooks.HTTP_HOOKS}
SESSION = "6234d618-5148-4056-9fe2-c203dd62bcaf"
SEARCHING = "asearching"
WIDGET, REVIEW, REPORT = (f"{digit * 8}-dddd-eeee-ffff-{digit * 12}" for digit in "123")


class Side:
    """One API process with a home folder, a project and a seeded database of its own."""

    def __init__(self, root: Path, database: Path) -> None:
        self.root = root
        self.config, self.project = root / "home" / ".claude", root / "project"
        self.transcript = self.config / "projects" / "-project" / f"{SESSION}.jsonl"
        for folder in (self.project, self.transcript.parent, root / "home" / ".aiteam"):
            folder.mkdir(parents=True)
        self.transcript.write_text('{"type":"user","message":{"role":"user","content":"go"}}\n', encoding="utf-8")
        (root / "home" / ".aiteam" / "wake_config.json").write_text('{"language_mode": "zh"}', encoding="utf-8")
        shutil.copy(database, root / "api.db")
        self.api = _Api(root, _free_port())

    def process(self, script: str, *args: str, payload: dict) -> dict:
        """What one hook process prints for ``payload``; {} for silence."""
        done = subprocess.run(
            [sys.executable, str(HOOKS / script), *args], input=json.dumps(payload, ensure_ascii=False),
            capture_output=True, text=True, timeout=60, cwd=self.project,
            env={**self.api.env, "AITEAM_API_URL": self.api.url})
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout) if done.stdout.strip() else {}

    def by_processes(self, payload: dict) -> dict:
        """The registration of sessions opened before the update; what Claude Code merges from its answers."""
        event = payload["hook_event_name"]
        said = [self.process("send_event.py", event, payload=payload)]
        if event == "PostToolUse":
            said.append(self.process("agent_watermark.py", "post-tool", payload=payload))
        if event == "PostToolUse" and payload["tool_name"] == "mcp__ai-team-os__report_save":
            said.append(self.process("deep_review_link.py", payload=payload))
        [document] = [document for document in said if document] or [{}]
        return document

    def by_claude_code(self, payload: dict) -> dict:
        """The raw payload, posted to the address of the event's registered http hook."""
        [handler] = [handler for event, _matcher, [handler] in http_hooks.entries(self.api.url, lambda *_: "")
                     if event == payload["hook_event_name"]]
        request = urllib.request.Request(handler["url"], data=json.dumps(payload).encode("utf-8"),
                                         headers={"Content-Type": "application/json"})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=30) as response:
            assert response.status == 200
            return json.loads(response.read())

    def stop(self) -> None:
        if self.api.proc.poll() is None:
            self.api.proc.send_signal(signal.SIGTERM)
            self.api.proc.wait(timeout=30)
        self.api.log.close()

    def rows(self, query: str) -> list[tuple]:
        with sqlite3.connect(f"file:{self.root / 'api.db'}?mode=ro", uri=True) as connection:
            return connection.execute(query).fetchall()


@pytest.fixture
async def database(tmp_path: Path) -> Path:
    """A database holding one repository with a deep review under way."""
    path = tmp_path / "seed.db"
    repo = StorageRepository(db_url=f"sqlite+aiosqlite:///{path}")
    await repo.init_db()
    profile = EcosystemRepoProfile(id=WIDGET, repo_full_name="acme/widget", name="widget", owner="acme")
    await repo.upsert_ecosystem_profile(profile)
    await repo.create_deep_review(EcosystemDeepReview(id=REVIEW, repo_id=WIDGET))
    await close_db()
    return path


@pytest.fixture
def side(tmp_path: Path, database: Path):
    started: list[Side] = []

    def start(name: str) -> Side:
        started.append(Side(tmp_path / name, database))
        return started[-1]

    yield start
    for one in started:
        one.stop()


# --------------------------------------------------------------------------- the payloads


def recorded_payloads() -> list[dict]:
    """The hook corpus (tests/fixtures/cc-hooks), with the two fields Claude Code never leaves out."""
    return [{"hook_event_name": row["argv_event"], "cwd": "/home/dev/project", **row["payload"]}
            for row in golden.load_corpus() if row["stage"] == "stdin"]


def spoken_payloads(side: Side) -> list[dict]:
    """The calls OS answers: a delivered sub-agent, two crossing the hand-off line, a deep-review report.

    One of the two crosses it on a tool OS keeps no record of.
    """
    for agent in (AGENT, SEARCHING):
        write_agent_transcript(side.transcript, agent, [("msg_1", HANDOFF - 10_000), ("msg_2", HANDOFF + 12_000)],
                               pad_to=HANDOFF)
    session = {"session_id": SESSION, "cwd": str(side.project)}
    review = (f"# widget\n\ndeep_review_id={REVIEW}\nrepo_id={WIDGET}\n\n## 1. 真实定位\n\n" + "定位说明。" * 9_000
              + "\n\n## 5. 集成\n\n推荐动作：**learn**\n")
    return [
        {**agent_result_payload(side.transcript, "achild", total=50_000), **session, "tool_use_id": "toolu_child"},
        {**tool_payload(side.transcript, agent_id=AGENT), **session, "tool_use_id": "toolu_crossing"},
        {**tool_payload(side.transcript, agent_id=SEARCHING, tool="ToolSearch"), **session,
         "tool_use_id": "toolu_search"},
        {**tool_payload(side.transcript, agent_id=None, tool="mcp__ai-team-os__report_save"), **session,
         "tool_use_id": "toolu_report", "tool_input": {"report_type": "deep-review", "content": review},
         "tool_response": {"id": REPORT}},
    ]


# --------------------------------------------------------------------------- the rows


# Kept by one entry only: the script's receipts, and the hourly request totals by route.
ENTRY_TABLES = {"hook_event_receipts"}
ENTRY_EVENTS = "api."
_CLOCK = re.compile(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d")


def snapshot(side: Side) -> dict[str, list[dict]]:
    """Every row the API wrote, by table, with what differs between two runs of the same thing made equal:
    the side's folder and port, generated ids (by order of appearance), clocks and measured times."""
    ids: dict[str, str] = {}
    literals = {SESSION, WIDGET, REVIEW, REPORT}

    def settled(value: object) -> object:
        if isinstance(value, str):
            value = value.replace(str(side.root), "<root>")
            if value[:1] in "{[":
                try:
                    return settled(json.loads(value))
                except ValueError:
                    pass
            return "<time>" if _CLOCK.match(value) else golden._map_id(value, ids, literals)
        return golden._scrub_json(value, ids, literals) if isinstance(value, dict | list) else value

    tables = [name for name, sql in side.rows("select name, sql from sqlite_master where type = 'table'")
              if not name.startswith("sqlite_") and "VIRTUAL TABLE" not in sql and name not in ENTRY_TABLES]
    found = {}
    for table in tables:
        columns = [row[1] for row in side.rows(f"pragma table_info({table})")]
        kept = [column for column in columns if not golden._TIME_KEY_RE.search(column)]
        rows = [dict(zip(kept, map(settled, row), strict=True))
                for row in side.rows(f"select {', '.join(map(json.dumps, kept))} from {table}")]
        found[table] = [row for row in rows if not str(row.get("type", "")).startswith(ENTRY_EVENTS)]
    return {table: rows for table, rows in found.items() if rows}


# --------------------------------------------------------------------------- the cases


async def test_both_ways_store_the_same_rows_and_say_the_same(side) -> None:
    before, now = side("before"), side("now")
    answers = []
    for one, deliver in ((before, before.by_processes), (now, now.by_claude_code)):
        payloads = recorded_payloads() + spoken_payloads(one)
        assert {payload["hook_event_name"] for payload in payloads} >= POSTED
        answers.append([
            deliver(payload) if payload["hook_event_name"] in POSTED else one.by_processes(payload)
            for payload in payloads])
        one.stop()
    assert answers[1] == answers[0]
    delivered, crossing, searching, report = answers[1][-4:]
    assert "achild" in delivered["systemMessage"]
    for answer in (crossing, searching):
        assert "越过交接线" in answer["hookSpecificOutput"]["additionalContext"]
    assert report == {}
    old, new = snapshot(before), snapshot(now)
    assert set(new) == set(old) >= {"agents", "agent_activities", "events", "teams", "ecosystem_deep_reviews"}
    for table in old:
        assert new[table] == old[table], table
    # The new entry keeps no receipts: what is there came from the events still sent by the script.
    receipts = {event for (event,) in now.rows("select distinct hook_event_name from hook_event_receipts")}
    assert not receipts & POSTED
    assert now.rows(f"select report_id from ecosystem_deep_reviews where id = '{REVIEW}'") == [(REPORT,)]
