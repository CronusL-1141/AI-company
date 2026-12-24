"""Claude Code's own POST against the hook processes it replaced: same rows, same answer.

Real API processes on temporary databases. Every payload is what Claude Code hands a hook.
One side gets it the way sessions opened before the update still send it: every script the
last release registered for the event (install.HOOK_SURFACE), each a process with the
payload on stdin. The other side gets it as Claude Code posts it now: the raw payload to the
address the installer's registration names.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from functools import partial
from pathlib import Path

import pytest
from testlib import script_module

import install
from aiteam.hooks import http_hooks, workflow_reminder
from aiteam.storage.connection import close_db
from aiteam.storage.repository import StorageRepository
from aiteam.types import EcosystemDeepReview, EcosystemRepoProfile
from tests.integration.install_box import archive
from tests.integration.test_hook_ingest_counts_restart import _Api, _free_port
from tests.unit.hooks.test_agent_watermark import (
    AGENT,
    HANDOFF,
    agent_result_payload,
    handback_prompt,
    tool_payload,
    write_agent_transcript,
)

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the API stand-in's shims are POSIX scripts")

ROOT = Path(__file__).resolve().parents[2]
RELEASE = "v1.19.0"
HOOKS = ROOT / "plugin" / "hooks"
golden = script_module("compute_cc_hook_golden")
POSTED = {event for event, _matcher, _timeout in http_hooks.HTTP_HOOKS}
SESSION = "6234d618-5148-4056-9fe2-c203dd62bcaf"
SEARCHING = "asearching"
WIDGET, REVIEW, REPORT = (f"{digit * 8}-dddd-eeee-ffff-{digit * 12}" for digit in "123")

_MOMENT = re.compile(r"\d{4}-\d\d-\d\dT[\d:.]+Z?")
_GENERATED_ID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def heard(documents: list[dict], root: Path) -> dict:
    """What the user, the model and the host get from the outputs of one event, whoever said it first;
    ``root``, times and generated ids made equal."""
    def lines(texts) -> list[str]:
        whole = "\n".join(text.strip("\n") for text in texts).replace(str(root), "<root>")
        return sorted(_MOMENT.sub("<time>", _GENERATED_ID.sub("<id>", whole)).splitlines())

    specific = [document.get("hookSpecificOutput", {}) for document in documents]
    return {
        "user": lines(document["systemMessage"] for document in documents if "systemMessage" in document),
        "model": lines(part["additionalContext"] for part in specific if "additionalContext" in part),
        "retry": [part["retry"] for part in specific if "retry" in part],
        "refused": lines(part["permissionDecisionReason"] for part in specific if "permissionDecision" in part),
    }


class Side:
    """One API process with a home folder, a project and a seeded database of its own."""

    def __init__(self, root: Path, database: Path, hooks: Path) -> None:
        self.root, self.hooks = root, hooks
        self.config, self.project = root / "home" / ".claude", root / "project"
        self.transcript = self.config / "projects" / "-project" / f"{SESSION}.jsonl"
        for folder in (self.project, self.transcript.parent, root / "home" / ".aiteam"):
            folder.mkdir(parents=True)
        self.transcript.write_text('{"type":"user","message":{"role":"user","content":"go"}}\n', encoding="utf-8")
        # The first dispatch names it; without one here each side would find whatever its own code has beside it.
        (self.config / "loop.md").write_text("看一遍产出", encoding="utf-8")
        (root / "home" / ".aiteam" / "wake_config.json").write_text('{"language_mode": "zh"}', encoding="utf-8")
        shutil.copy(database, root / "api.db")
        with sqlite3.connect(root / "api.db") as connection:
            connection.execute("update projects set root_path = ?", (str(self.project),))
        self.api = _Api(root, _free_port())

    def process(self, script: str, *args: str, payload: dict, api_url: str = "") -> dict:
        """What one hook process prints for ``payload``; {} for silence. Plain text is context to Claude Code."""
        done = subprocess.run(
            [sys.executable, str(self.hooks / script), *args], input=json.dumps(payload, ensure_ascii=False),
            capture_output=True, text=True, timeout=60, cwd=payload["cwd"],
            env={**self.api.env, "AITEAM_API_URL": api_url or self.api.url, "CLAUDE_CODE_ENTRYPOINT": "cli"})
        refused = '"permissionDecision": "deny"' in done.stdout
        assert done.returncode == (2 if refused else 0), done.stderr
        if not done.stdout.strip():
            return {}
        try:
            return json.loads(done.stdout)
        except ValueError:
            return {"hookSpecificOutput": {"additionalContext": done.stdout}}

    def by_processes(self, payload: dict) -> dict:
        """The registration of sessions opened before the update; all that its processes say."""
        event, subject = payload["hook_event_name"], payload.get("tool_name") or payload.get("source") or ""
        run = [(script, arg) for name, matcher, entries in install.HOOK_SURFACE
               if name == event and re.fullmatch(matcher.replace("*", ".*") or ".*", subject)
               for script, arg, _timeout in entries]
        run.sort(key=lambda entry: entry[0] != "send_event.py")  # a sub-agent's start is on record before it asks
        return heard([self.process(script, *filter(None, [arg]), payload=payload) for script, arg in run], self.root)

    def by_claude_code(self, payload: dict) -> dict:
        """The raw payload, posted to the address of the event's registered http hook."""
        recorded = self.tool_calls()
        [handler] = [handler for event, _matcher, [handler] in http_hooks.entries(self.api.url, lambda *_: "")
                     if event == payload["hook_event_name"]]
        request = urllib.request.Request(handler["url"], data=json.dumps(payload).encode("utf-8"),
                                         headers={"Content-Type": "application/json"})
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=30) as response:
                assert response.status == 200
                answer = response.read()
        except urllib.error.HTTPError as error:
            pytest.fail(f"{error}\n{Path(self.api.log.name).read_text(encoding='utf-8')[-3000:]}")
        # Claude Code shows the user, or gives the compaction, whatever comes back at these two.
        assert bool(answer) == (payload["hook_event_name"] not in ("PreCompact", "PostCompact"))
        said = heard([json.loads(answer)] if answer else [], self.root)
        if said["refused"]:  # a refusal does not wait for its event to be on record
            self.wait_until(lambda: self.tool_calls() > recorded, "the refused call was not recorded")
        return said

    def deliver(self, payload: dict) -> dict:
        """As sessions opened now get it: a process only where one is still registered."""
        return (self.by_claude_code if payload["hook_event_name"] in POSTED else self.by_processes)(payload)

    def restart(self, prelude: str = "") -> None:
        self.stop()
        self.api = _Api(self.root, _free_port(), prelude=prelude)

    def stop(self) -> None:
        if self.api.proc.poll() is None:
            self.api.proc.send_signal(signal.SIGTERM)
            self.api.proc.wait(timeout=30)
        self.api.log.close()

    def tool_calls(self) -> int:
        [(count,)] = self.rows("select count(*) from agent_activities")
        return count

    def wait_until(self, happened: Callable[[], bool], otherwise: str) -> None:
        deadline = time.monotonic() + 60
        while not happened():
            assert time.monotonic() < deadline, (
                otherwise, Path(self.api.log.name).read_text(encoding="utf-8")[-3000:])
            time.sleep(0.01)

    def rows(self, query: str) -> list[tuple]:
        with sqlite3.connect(f"file:{self.root / 'api.db'}?mode=ro", uri=True) as connection:
            return connection.execute(query).fetchall()


@pytest.fixture
async def database(tmp_path: Path) -> Path:
    """A database holding one repository with a deep review under way, and a project with a task,
    its memos, direction memories and an unread mention (each side fills in its own project folder)."""
    path = tmp_path / "seed.db"
    repo = StorageRepository(db_url=f"sqlite+aiosqlite:///{path}")
    await repo.init_db()
    profile = EcosystemRepoProfile(id=WIDGET, repo_full_name="acme/widget", name="widget", owner="acme")
    await repo.upsert_ecosystem_profile(profile)
    await repo.create_deep_review(EcosystemDeepReview(id=REVIEW, repo_id=WIDGET))
    project = await repo.create_project("甲\u202e项目", root_path="/filled-in-by-the-side")
    task = await repo.create_task(None, "把每轮路径搬进服务", project_id=project.id)
    for number in range(4):
        await repo.add_task_memo(task.id, f"第 {number} 条进展：已核对\u200b到这里", project_id=project.id)
    await repo.create_memory("global", "system", "完成\u200b即汇报", kind="directive")
    await repo.create_memory("project", project.id, "注释用英文", kind="constraint")
    await repo.create_channel_message(f"project:{project.id}", "codex-review", "请看\u202e第二轮意见",
                                      mentions=["leader-cc"], project_id=project.id)
    await close_db()
    return path


@pytest.fixture
def side(tmp_path: Path, database: Path):
    started: list[Side] = []

    def start(name: str, hooks: Path = HOOKS) -> Side:
        started.append(Side(tmp_path / name, database, hooks))
        return started[-1]

    yield start
    for one in started:
        one.stop()


# --------------------------------------------------------------------------- the payloads


def recorded_payloads(side: Side) -> list[dict]:
    """The hook corpus (tests/fixtures/cc-hooks) of a session in the side's project, with the fields
    Claude Code never leaves out."""
    return [{**row["payload"], "hook_event_name": row["argv_event"], "cwd": str(side.project),
             "transcript_path": str(side.transcript)}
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
_DIGEST = re.compile(r"^[0-9a-f]{64}$")  # of a context's generation, below
_CONTEXT_OPENED = re.compile(r"^(\d+:)\d{13}$")  # user_notice.context_gen: the generation, and when it began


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
            if _CLOCK.match(value):
                return "<time>"
            return golden._map_id(_CONTEXT_OPENED.sub(r"\1<time>", _DIGEST.sub("<digest>", value)), ids, literals)
        return golden._scrub_json(value, ids, literals) if isinstance(value, dict | list) else value

    tables = [name for name, sql in side.rows("select name, sql from sqlite_master where type = 'table'")
              if not name.startswith("sqlite_") and "VIRTUAL TABLE" not in sql and name not in ENTRY_TABLES]
    found = {}
    for table in tables:
        columns = [row[1] for row in side.rows(f"pragma table_info({table})")]
        kept = [column for column in columns if not golden._TIME_KEY_RE.search(column)]
        rows = [dict(zip(kept, row, strict=True))
                for row in side.rows(f"select {', '.join(map(json.dumps, kept))} from {table}")]
        # Left out before ids are counted: how many hourly totals there are depends on the clock.
        found[table] = [{column: settled(value) for column, value in row.items()} for row in rows
                        if not str(row.get("type", "")).startswith(ENTRY_EVENTS)]
    return {table: rows for table, rows in found.items() if rows}


# --------------------------------------------------------------------------- the cases


async def test_both_ways_store_the_same_rows_and_say_the_same(side) -> None:
    before, now = side("old"), side("new")
    answers = []
    for one, deliver in ((before, before.by_processes), (now, now.deliver)):
        payloads = recorded_payloads(one) + spoken_payloads(one)
        assert {payload["hook_event_name"] for payload in payloads} >= POSTED
        answers.append([deliver(payload) for payload in payloads])
        one.stop()
    for payload, new, old in zip(payloads, answers[1], answers[0], strict=True):
        for reader in old:
            assert new[reader] == old[reader], (payload["hook_event_name"], reader)
    delivered, crossing, searching, report = answers[1][-4:]
    assert "achild" in delivered["user"][0]
    for answer in (crossing, searching):
        assert "越过交接线" in "".join(answer["model"])
    assert not any(report.values())
    old, new = snapshot(before), snapshot(now)
    assert set(new) == set(old) >= {"agents", "agent_activities", "events", "teams", "ecosystem_deep_reviews"}
    for table in old:
        assert new[table] == old[table], table
    # The new entry keeps no receipts: what is there came from the events still sent by the script.
    receipts = {event for (event,) in now.rows("select distinct hook_event_name from hook_event_receipts")}
    assert not receipts & POSTED
    assert now.rows(f"select report_id from ecosystem_deep_reviews where id = '{REVIEW}'") == [(REPORT,)]


# --------------------------------------------------------------------------- a session's turns


def at(side: Side, tokens: int) -> None:
    """The session's transcript now ends with an answer at this many tokens of context."""
    usage = {"input_tokens": 2, "cache_read_input_tokens": tokens - 2, "output_tokens": 9}
    line = {"type": "assistant", "message": {"role": "assistant", "model": "m", "usage": usage}}
    with side.transcript.open("a", encoding="utf-8") as transcript:
        transcript.write(json.dumps(line) + "\n")


def dispatched(side: Side) -> None:
    """The session has just called the Agent tool with a prompt that names the task, and leads a team."""
    [(task,)] = side.rows("select id from tasks")
    call = {"type": "tool_use", "id": "toolu_dispatch", "name": "Agent",
            "input": {"subagent_type": "builder", "prompt": f"接着做。task_id={task}"}}
    with side.transcript.open("a", encoding="utf-8") as transcript:
        transcript.write(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [call]}}) + "\n")
    team = side.config / "teams" / "session-6234d618"
    team.mkdir(parents=True)
    (team / "config.json").write_text(json.dumps(
        {"name": "session-6234d618", "leadSessionId": SESSION, "members": [{"name": "builder"}, {"name": "审查员"}]}))


def common(side: Side) -> dict:
    """What every payload of the session says."""
    return {"session_id": SESSION, "cwd": str(side.project), "transcript_path": str(side.transcript)}


def starts_without_the_service(side: Side) -> dict:
    return heard([side.process("session_bootstrap.py", api_url="http://127.0.0.1:9", payload={
        **common(side), "hook_event_name": "SessionStart", "source": "startup"})], side.root)


def turns(side: Side, deliver) -> dict[str, dict]:
    """A session from a start that found no service to its second context, and what each step said."""
    def event(name: str, **fields: object) -> dict:
        return deliver({**common(side), "hook_event_name": name, **fields})

    said = {"start without the service": starts_without_the_service(side)}
    said["owed brief"] = event("UserPromptSubmit", prompt="开工")
    said["unread mention"] = event("UserPromptSubmit", prompt="继续")
    at(side, 850_000)
    write_agent_transcript(side.transcript, AGENT, [("msg_1", 61_000)])
    said["report, context at 85%"] = event("UserPromptSubmit", prompt=handback_prompt(AGENT, "做完了"))
    at(side, 921_000)
    said["context at 92%"] = event("UserPromptSubmit", prompt="再看一遍")
    dispatched(side)
    said["secret file added"] = event("PreToolUse", tool_name="Bash", tool_use_id="toolu_secret",
                                      tool_input={"command": "git add config/.env"})
    for number in (1, 2):
        said[f"dispatch {number}"] = event("PreToolUse", tool_name="Agent", tool_use_id=f"toolu_agent_{number}",
                                           tool_input={"subagent_type": "builder", "prompt": "改完跑测试"})
    said["sub-agent with a task"] = event("SubagentStart", agent_id="abuilder1", agent_type="builder")
    said["sub-agent without one"] = event("SubagentStart", agent_id="aplain2", agent_type="审查员")
    denied = {"tool_name": "WebFetch", "tool_input": {"url": "https://example.com"}, "tool_use_id": "toolu_denied"}
    said["passing denial"] = event("PermissionDenied", **denied, reason="Rate limit reached, try again later")
    said["same call denied again"] = event("PermissionDenied", **denied, reason="Rate limit reached, try again later")
    said["denied for good"] = event("PermissionDenied", **{**denied, "tool_use_id": "toolu_other"}, reason="不允许")
    said["before compaction"] = event("PreCompact", trigger="auto", custom_instructions=None)
    said["after compaction"] = event("PostCompact", trigger="auto", compact_summary="总结")
    said["brief after compaction"] = event("UserPromptSubmit", prompt="压缩之后")
    said["resumed"] = event("SessionStart", source="resume")
    said["prompt after resume"] = event("UserPromptSubmit", prompt="接着做")
    elsewhere = side.root / "其他目录"
    elsewhere.mkdir()
    unregistered = {"session_id": "another-session", "cwd": str(elsewhere)}
    side.process("session_bootstrap.py", api_url="http://127.0.0.1:9", payload={
        **common(side), **unregistered, "hook_event_name": "SessionStart", "source": "startup"})
    said["owed brief in a folder that is no project"] = event("UserPromptSubmit", prompt="开工", **unregistered)
    return said


def kept_files(side: Side, *names: str) -> dict[str, list]:
    """The session records and ``names`` in the data directory, clocks left out."""
    folder = side.root / "home" / ".aiteam"

    def settled(value: object) -> object:
        if isinstance(value, dict):
            return {key: settled(item) for key, item in value.items()
                    if key not in ("at", "ts", "timestamp")}
        return value.replace(str(side.root), "<root>") if isinstance(value, str) else value

    def read(path: Path) -> list:
        return [settled(json.loads(line)) for line in path.read_text(encoding="utf-8").splitlines()]

    records = [record for path in (folder / "brief-state").glob("*.json") for record in read(path)]
    return {"brief-state": sorted(records, key=lambda record: record["session_id"]),
            **{name: read(folder / name) for name in names}}


@pytest.mark.parametrize("released", [True, False], ids=["the-release", "this-tree"])
async def test_a_session_hears_the_same_from_the_service_as_from_its_own_processes(side, tmp_path, released) -> None:
    """Its own processes: as the last release runs them, and as a session opened before the update
    does afterwards, with that registration and the scripts this tree installs."""
    hooks = archive(RELEASE, tmp_path / RELEASE, "plugin/hooks") / "plugin" / "hooks" if released else HOOKS
    before, now = side("old", hooks), side("new")
    old, new = turns(before, before.by_processes), turns(now, now.deliver)
    for one in (before, now):
        one.stop()
    for step in old:
        for reader in old[step]:
            assert new[step][reader] == old[step][reader], (step, reader)
    text = {step: "\n".join(answer["user"] + answer["model"]) for step, answer in new.items()}
    assert "未关 1 条" in text["owed brief"] and "注释用英文" in text["owed brief"]
    assert "codex-review" in text["unread mention"] or "未读" in text["unread mention"], text["unread mention"]
    assert "85.0%" in text["report, context at 85%"] and AGENT in text["report, context at 85%"]
    assert "CONTEXT CRITICAL" in text["context at 92%"]
    assert new["secret file added"]["refused"] and "OS BLOCK" in text["secret file added"]
    assert "本会话开始派工" in text["dispatch 1"] and "本会话开始派工" not in text["dispatch 2"]
    assert "第 3 条进展" in text["sub-agent with a task"] and "第 0 条进展" not in text["sub-agent with a task"]
    assert "尚未落库" not in text["sub-agent without one"] and "近期记录" not in text["sub-agent without one"]
    assert [new[step]["retry"] for step in ("passing denial", "same call denied again", "denied for good")] == [
        [True], [False], [False]]
    assert "未关 1 条" in text["brief after compaction"]
    assert "其他目录" in text["owed brief in a folder that is no project"]
    assert "未关" not in text["owed brief in a folder that is no project"]
    old_rows, new_rows = snapshot(before), snapshot(now)
    # The service also ends the call it refused; a guard of its own process left that row running (task 76db7b1f).
    [left], [ended] = ([row for row in found["agent_activities"] if row["input_summary"] == "git add config/.env"]
                       for found in (old_rows, new_rows))
    assert (left["status"], ended["status"]) == ("running", "error") and ended["error"].startswith("[OS BLOCK]")
    left |= {column: ended[column] for column in ("status", "error", "tool_events")}
    assert set(new_rows) == set(old_rows) >= {"notice_deliveries", "agents"}
    for table in old_rows:
        assert new_rows[table] == old_rows[table], table
    files = "permission_denied_retry.json", "compact-events.jsonl"
    assert kept_files(now, *files) == kept_files(before, *files)


# --------------------------------------------------------------------------- the service dies before it has answered


# The answer is ready and nothing of it has been written yet.
DIES_ANSWERING = """
import os
from aiteam.api import cc_hook_adapter

async def _die(self, scope, receive, send):
    os._exit(9)

cc_hook_adapter.HookResponse.__call__ = _die
"""


def heard_in(side: Side, name: str, **fields: object) -> str:
    """All that Claude Code hears at this event."""
    answer = side.by_claude_code({**common(side), "hook_event_name": name, **fields})
    return "\n".join(answer["user"] + answer["model"])


def two_minutes_pass_for_the_notices(side: Side) -> None:
    """One given and not confirmed counts as on its way for a minute (services/notices/delivery.INFLIGHT)."""
    with sqlite3.connect(side.root / "api.db", timeout=30) as connection:
        connection.execute("update notice_deliveries set claimed_at = "
                           "strftime('%Y-%m-%d %H:%M:%f000', claimed_at, '-2 minutes') where emitted_at is null")


def dies_at(side: Side, name: str, **fields: object) -> None:
    """The service is killed at this event, comes back, and two minutes have passed."""
    side.restart(DIES_ANSWERING)
    request = urllib.request.Request(side.api.url + http_hooks.PATH, headers={"Content-Type": "application/json"},
                                     data=json.dumps({**common(side), "hook_event_name": name, **fields}).encode())
    with pytest.raises((ConnectionError, urllib.error.URLError)):
        urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=30)
    assert side.api.proc.wait(timeout=30) == 9
    two_minutes_pass_for_the_notices(side)
    for path in (side.root / "home" / ".aiteam" / "brief-state").glob("*.json"):
        record = json.loads(path.read_text(encoding="utf-8"))
        if record.get("busy"):
            record["busy"]["at"] -= 120
        path.write_text(json.dumps(record), encoding="utf-8")
    side.restart()


def test_what_the_service_was_about_to_say_when_it_was_killed_is_said_after_it_is_back(side) -> None:
    one = side("only")
    event = partial(heard_in, one)

    def unread() -> int:
        [(project,)] = one.rows("select id from projects")
        with urllib.request.urlopen(f"{one.api.url}/api/channels/unread?reader=leader-cc&project_id={project}",
                                    timeout=30) as response:
            return json.loads(response.read())["data"]["total"]

    starts_without_the_service(one)
    dies_at(one, "UserPromptSubmit", prompt="开工")
    assert "注释用英文" in event("UserPromptSubmit", prompt="开工"), "the owed brief"

    dies_at(one, "UserPromptSubmit", prompt="继续")
    assert unread() == 1
    assert "codex-review" in event("UserPromptSubmit", prompt="继续"), "the unread mention"
    assert "codex-review" not in event("UserPromptSubmit", prompt="继续"), "said once"

    # Claude Code does not post an event again, so what a compaction leaves is not doubled either.
    dies_at(one, "PreCompact", trigger="auto", custom_instructions=None)
    event("PostCompact", trigger="auto", compact_summary="总结")
    kept = kept_files(one, "compact-events.jsonl")
    assert len(kept["compact-events.jsonl"]) == 1 and [record["gen"] for record in kept["brief-state"]] == [2]
    assert "注释用英文" in event("UserPromptSubmit", prompt="压缩之后")


# --------------------------------------------------------------------------- the client leaves before the answer is out


# With an answer ready that its client is not to read, wait until that one has closed the connection;
# then write it out as ever.
WAITS_UNTIL_THE_CLIENT_LEFT = """
from pathlib import Path
from aiteam.api import cc_hook_adapter, middleware

_answer, _handle = cc_hook_adapter.HookResponse.__call__, middleware.SQLiteConcurrencyMiddleware.__call__


async def _late(self, scope, receive, send):
    if "from_the_connection" in scope:
        Path("answer-ready").touch()
        while (await scope["from_the_connection"]())["type"] != "http.disconnect":
            pass
    await _answer(self, scope, receive, send)


async def _whole(self, scope, receive, send):
    if not Path("client-leaves").exists() or not scope.get("path", "").startswith("/api/hooks/cc"):
        return await _handle(self, scope, receive, send)
    await _handle(self, {**scope, "from_the_connection": receive}, receive, send)
    Path("handled").touch()


cc_hook_adapter.HookResponse.__call__ = _late
middleware.SQLiteConcurrencyMiddleware.__call__ = _whole
"""


def nobody_reads(side: Side, path: str, name: str, **fields: object) -> None:
    """The event is posted to ``path`` and its client, past its time limit, closes the connection."""
    leaves, ready, handled = (side.root / file for file in ("client-leaves", "answer-ready", "handled"))
    leaves.touch()
    client = http.client.HTTPConnection("127.0.0.1", side.api.port, timeout=60)
    client.request("POST", path, json.dumps({**common(side), "hook_event_name": name, **fields}).encode(),
                   {"Content-Type": "application/json"})
    side.wait_until(ready.exists, "no answer")
    client.close()
    side.wait_until(handled.exists, "the answer was not finished")
    for file in (leaves, ready, handled):
        file.unlink()


@pytest.mark.parametrize("read_before, says, comes", [
    pytest.param(0, "注释用英文", [True, False, False], id="the-owed-brief"),
    pytest.param(1, "codex-review", [False, True, False], id="the-unread-mention"),  # once its giving counts as lost
])
def test_what_nobody_read_of_a_prompts_answer_is_said_again_once(side, read_before, says, comes) -> None:
    one = side("only")
    one.restart(WAITS_UNTIL_THE_CLIENT_LEFT)
    starts_without_the_service(one)
    for _ in range(read_before):
        assert says not in heard_in(one, "UserPromptSubmit", prompt="继续")
    nobody_reads(one, http_hooks.PATH, "UserPromptSubmit", prompt="继续")
    told = [says in heard_in(one, "UserPromptSubmit", prompt="继续")]
    two_minutes_pass_for_the_notices(one)
    told += [says in heard_in(one, "UserPromptSubmit", prompt="继续") for _ in range(2)]
    assert told == comes


def test_the_dispatch_hint_nobody_read_comes_with_the_next_dispatch_and_only_that_one(side) -> None:
    one = side("only")
    one.restart(WAITS_UNTIL_THE_CLIENT_LEFT)
    starts_without_the_service(one)
    heard_in(one, "UserPromptSubmit", prompt="开工")  # the hint comes after the brief
    dispatch = {"tool_name": "Agent", "tool_input": {"subagent_type": "builder", "prompt": "改完跑测试"}}
    for path in (http_hooks.PATH, workflow_reminder.PATH):
        nobody_reads(one, path, "PreToolUse", **dispatch, tool_use_id="toolu_unread")
    told = [heard_in(one, "PreToolUse", **dispatch, tool_use_id=f"toolu_{number}") for number in (1, 2)]
    assert ["本会话开始派工" in said for said in told] == [True, False]
