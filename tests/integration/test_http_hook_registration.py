"""The hooks Claude Code posts itself, through the real installers: registered once, at this machine's address.

A new install, an update from v1.19.0 (which ran a process for each of these events), going back
to v1.19.0, the plugin's self-heal, and sessions still running the old registration.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from testlib import http_bytes, http_json

from aiteam.hooks import http_hooks
from tests.integration.install_box import ROOT, Box, archive, closed_port, service_took_over
from tests.integration.test_desktop_claude_adapter import profile, transact  # noqa: F401 - the fixture
from tests.integration.test_hook_ingest_counts_restart import _Api, _free_port
from tests.unit.hooks._notice_fakes import FakeApi
from tests.unit.hooks.test_agent_watermark import handback_prompt, write_agent_transcript
from tests.unit.tool_guard._repos import build_worktree_scenario

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX shell commands and executable stand-ins")

RELEASE = "v1.19.0"
OWN = {"type": "command", "command": "bash ~/bin/notify.sh", "timeout": 3}
EVENTS = sorted(event for event, _matcher, _timeout in http_hooks.HTTP_HOOKS)


@pytest.fixture
def box(tmp_path: Path) -> Box:
    return Box(tmp_path)


def _installed(box: Box, config: Path, *, checkout: Path | None = None) -> str:
    result = box.install_into(config, checkout=checkout)
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    return result.stdout


def _claude_is(box: Box, version: str) -> None:
    (box.bin / "claude").write_text(f'#!/bin/sh\n[ "$1" = --version ] && echo "{version} (Claude Code)" && exit 0\n'
                                    "exit 1\n", encoding="utf-8")


def _assert_posted_once(box: Box, config: Path, url: str) -> None:
    assert sorted(box.posted(config)) == [(event, url + http_hooks.PATH) for event in EVENTS]
    assert not [entry for entry in box.registered(config) if service_took_over(*entry)]


def test_a_new_install_registers_the_address_of_this_machine(box: Box) -> None:
    config = box.config()
    _installed(box, config)
    _assert_posted_once(box, config, box.env["AITEAM_API_URL"])
    before = (config / "settings.json").read_bytes()
    _installed(box, config)
    assert (config / "settings.json").read_bytes() == before
    # The service has moved since: it recorded another port (the default one was taken).
    del box.env["AITEAM_API_URL"]
    port = closed_port()
    (box.home / ".aiteam").mkdir(exist_ok=True)
    (box.home / ".aiteam" / "api_port.txt").write_text(str(port), encoding="utf-8")
    _installed(box, config)
    _assert_posted_once(box, config, f"http://127.0.0.1:{port}")


def test_only_a_sessions_start_runs_a_process(tmp_path: Path, profile) -> None:  # noqa: F811
    """Whoever registers the hooks: the installer, the plugin's own manifest, the desktop app."""
    (tmp_path / "machine").mkdir()
    box = Box(tmp_path / "machine")
    config = box.config("cfg")
    _installed(box, config)
    transact(profile, "connect", "connect")
    for written in (config / "settings.json", ROOT / "plugin" / "hooks" / "hooks.json", profile.root / "settings.json"):
        hooks = json.loads(written.read_text(encoding="utf-8"))["hooks"]
        assert {event for event, groups in hooks.items() for group in groups for hook in group["hooks"]
                if hook["type"] == "command"} == {"SessionStart"}, written


def test_updating_from_the_last_release_and_going_back(box: Box) -> None:
    old = archive(RELEASE, box.tmp / RELEASE)
    config, reference = box.config("cfg"), box.config("reference")
    for folder in (config, reference):
        (folder / "settings.json").write_text(json.dumps({"hooks": {"Stop": [{"hooks": [OWN]}]}}), encoding="utf-8")
        _installed(box, folder, checkout=old)
    assert {event for event, command in box.registered(config) if service_took_over(event, command)} == set(EVENTS)
    released = box.settings(config)

    _installed(box, config)
    _assert_posted_once(box, config, box.env["AITEAM_API_URL"])
    assert box.registered(config).count(("Stop", OWN["command"])) == 1

    # v1.19.0's own installer knows its entries by their command, http hooks included.
    _installed(box, config, checkout=old)
    assert box.posted(config) == []
    assert box.settings(config) == released == box.settings(reference)

    _installed(box, config)
    _assert_posted_once(box, config, box.env["AITEAM_API_URL"])


def test_the_plugin_that_updates_itself_registers_the_same(box: Box) -> None:
    def plugin(name: str, source: Path) -> Path:
        shutil.copytree(source / "plugin" / "hooks", box.tmp / name / "hooks",
                        ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(source / "plugin" / ".claude-plugin", box.tmp / name / ".claude-plugin")
        return box.tmp / name

    def session_starts(root: Path) -> None:
        done = box.run([sys.executable, str(root / "hooks" / "auto_install.py")], config=config, stdin=json.dumps(
            {"session_id": "s", "source": "startup", "cwd": str(box.tmp)}), CLAUDE_PLUGIN_ROOT=str(root),
            PYTHONPATH=str(ROOT / "src"), PATH=str(box.bin))  # no git: nothing can be installed from here
        assert done.returncode == 0, done.stderr[-2000:]

    config = box.config("cfg")
    (box.home / ".aiteam").mkdir()
    session_starts(plugin("released", archive(RELEASE, box.tmp / RELEASE, "plugin")))
    assert box.posted(config) == [] and box.registered(config)
    current = plugin("current", ROOT)
    session_starts(current)
    _assert_posted_once(box, config, box.env["AITEAM_API_URL"])
    static = json.loads((current / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    assert not http_hooks.registered_urls(static), "in both places each would run twice"


@pytest.mark.parametrize("registered", [True, False], ids=["beside-this-release", "on-its-own"])
def test_a_plugin_not_yet_updated_leaves_the_posted_events_to_the_service(box: Box, registered: bool) -> None:
    """v1.19.0's plugin copies stand down for the scripts they find named in settings.json."""
    plugin = archive(RELEASE, box.tmp / RELEASE, "plugin") / "plugin"
    config = box.config()
    (box.home / ".aiteam").mkdir()
    if registered:
        _installed(box, config)
    transcript = config / "projects" / "p" / "s1.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(json.dumps({"type": "assistant", "message": {"role": "assistant", "usage": {
        "input_tokens": 2, "cache_read_input_tokens": 850_000, "output_tokens": 9}}}) + "\n", encoding="utf-8")
    write_agent_transcript(transcript, "achild", [("msg_1", 61_000)])

    def kept() -> dict[Path, int]:
        return {path: path.stat().st_mtime_ns for path in (box.home / ".aiteam").rglob("*") if path.is_file()}

    released = json.loads((plugin / "hooks" / "hooks.json").read_text(encoding="utf-8"))["hooks"]
    acted = {}
    with FakeApi() as api:
        for event in ("UserPromptSubmit", "SubagentStart", "PreToolUse", "PermissionDenied", "PreCompact",
                      "PostCompact"):
            payload = _payload(box, event, **_agent(event), transcript_path=str(transcript), tool_name="Bash",
                               tool_input={"command": "git add config/.env"}, reason="no",
                               prompt=handback_prompt("achild"))
            for command in (hook["command"] for group in released[event] for hook in group["hooks"]):
                before = kept(), len(api.requests)
                done = box.run(["/bin/sh", "-c", command], config=config, stdin=json.dumps(payload),
                               CLAUDE_PLUGIN_ROOT=str(plugin), AITEAM_API_URL=api.url)
                assert done.returncode in (0, 2) and "Traceback" not in done.stderr, done.stderr  # 2: refused
                after = kept(), len(api.requests)
                acted[event, command.partition("/hooks/")[2]] = bool(done.returncode or done.stdout) or after != before
    assert len(acted) == 11 and set(acted.values()) == {not registered}, acted


def test_a_claude_code_without_http_hooks_gets_none_and_is_told(box: Box) -> None:
    config = box.config("cfg")
    _claude_is(box, "2.1.62")
    said = _installed(box, config)
    assert box.posted(config) == [] and box.registered(config)
    lines = [line.format(version="2.1.62") for line in http_hooks.USER_LINES["old_cc"].values()]
    assert [f"[WARN] {line}\n" in said for line in lines] == [True, True]
    _claude_is(box, "2.1.63")
    said = _installed(box, config)
    assert not [line for line in lines if line in said]
    _assert_posted_once(box, config, box.env["AITEAM_API_URL"])


@pytest.mark.parametrize(("sandbox", "warned"), [
    (None, False), ({"enabled": True}, True),
    ({"enabled": True, "network": {"allowedDomains": ["127.0.0.1"]}}, False),
], ids=["no-sandbox", "blocked", "allowed"])
def test_the_installer_says_when_the_sandbox_is_in_the_way_and_leaves_it(box: Box, sandbox, warned) -> None:
    config = box.config("cfg")
    settings = {} if sandbox is None else {"sandbox": sandbox}
    (config / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
    said = _installed(box, config)
    lines = [f"[WARN] {line.format(host='127.0.0.1')}\n" for line in http_hooks.USER_LINES["sandbox"].values()]
    assert [line in said for line in lines] == [warned, warned]
    assert {key: value for key, value in box.settings(config).items() if key != "hooks"} == settings
    _assert_posted_once(box, config, box.env["AITEAM_API_URL"])


# --------------------------------------------------------------------------- against a running service


@pytest.fixture
def service(box: Box):
    api = _Api(box.tmp, _free_port())
    box.env["AITEAM_API_URL"] = api.url
    yield api
    api.proc.terminate()
    api.proc.wait(timeout=30)
    api.log.close()


def _ask(api: _Api, method: str, path: str, body: dict | None = None) -> dict:
    status, answer = http_json(api.url, method, path, body)
    assert status == 200, answer
    return answer


def _payload(box: Box, event: str, **fields: object) -> dict:
    return {"session_id": "e2e-session", "hook_event_name": event, "cwd": str(box.tmp), "permission_mode": "default",
            "transcript_path": str(box.home / ".claude" / "projects" / "p" / "e2e-session.jsonl"), **fields}


def _agent(event: str) -> dict:
    return {"agent_id": "agent-e2e", "agent_type": "Explore"} if event.startswith("Subagent") else {}


def _posts(box: Box, config: Path, api: _Api, payload: dict) -> list[dict]:
    """Claude Code's part: the payload to every http hook its settings.json registers for the event."""
    answers = []
    for event, url in box.posted(config):
        if event == payload["hook_event_name"]:
            assert url.startswith(api.url)
            answers.append(_ask(api, "POST", url.removeprefix(api.url), payload))
    return answers


def _said(answer: dict) -> bool:
    """Whether the answer adds to the context; of the events here only a sub-agent's start does."""
    return bool(answer.get("hookSpecificOutput", {}).get("additionalContext"))


def _tool_call(call: str, event: str) -> dict:
    fields = {"tool_name": "Bash", "tool_use_id": call, "tool_input": {"command": f"echo {call}"},
              "agent_id": "agent-e2e", "agent_type": "Explore"}
    return fields if event == "PreToolUse" else {**fields, "tool_response": {"stdout": call}}


def _activities(api: _Api) -> list[tuple[str, str]]:
    """(command, status) of every activity row, asked of the service in a request of its own."""
    rows = _ask(api, "GET", "/api/sessions/e2e-session/activities")["data"]
    return sorted((row["input_summary"], row["status"]) for row in rows)


def test_the_registered_addresses_reach_a_running_service(box: Box, service: _Api) -> None:
    config = box.config()
    _installed(box, config)
    for event in ("SubagentStart", "PreToolUse", "PostToolUse", "TaskCreated", "WorktreeRemove"):
        extra = {"TaskCreated": {"task_id": "7", "task_subject": "e2e"},
                 "WorktreeRemove": {"worktree_path": str(box.tmp / "tree")}}.get(event, {})
        tool = _tool_call("toolu_e2e", event) if event.endswith("ToolUse") else _agent(event)
        [answer] = _posts(box, config, service, _payload(box, event, **extra, **tool))
        assert _said(answer) == (event == "SubagentStart")
    [(command, status)] = _activities(service)
    assert "echo toolu_e2e" in command and status == "completed"
    kinds = {row["type"] for row in _ask(service, "GET", "/api/events?limit=50")["data"]}
    assert {"cc.task_created", "cc.worktree_removed"} <= kinds


def test_a_session_still_on_the_old_registration_is_not_recorded_twice(box: Box, service: _Api) -> None:
    """The user updated without restarting: this session runs v1.19.0's hooks, and may already post too."""
    config = box.config()
    _installed(box, config, checkout=archive(RELEASE, box.tmp / RELEASE))
    session = box.registered(config)
    _installed(box, config)

    def everything(event: str, **fields: object) -> None:
        payload = _payload(box, event, **fields)

        def process(command: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(["/bin/sh", "-c", command], input=json.dumps(payload), text=True,
                                  capture_output=True, env=box.env_for(config), cwd=box.tmp, timeout=60)

        with concurrent.futures.ThreadPoolExecutor() as pool:
            posts = pool.submit(_posts, box, config, service, payload)
            runs = [pool.submit(process, command) for registered, command in session if registered == event]
            [posted], ran = posts.result(), [run.result() for run in runs]
        assert ran and all(run.returncode == 0 for run in ran)
        if event == "SubagentStart":  # whichever of the two came first: the other is a copy, which is not answered
            assert _said(posted) or any(_said(json.loads(run.stdout)) for run in ran if run.stdout.strip())
        else:
            assert not _said(posted)

    everything("SubagentStart", **_agent("SubagentStart"))
    calls = [f"toolu_{index}" for index in range(4)]
    for call in calls:
        everything("PreToolUse", **_tool_call(call, "PreToolUse"))
        everything("PostToolUse", **_tool_call(call, "PostToolUse"))
    rows = _activities(service)
    assert len(rows) == len(calls) and {status for _command, status in rows} == {"completed"}
    everything("TaskCreated", task_id="7", task_subject="e2e")
    events = _ask(service, "GET", "/api/events?limit=100")["data"]
    assert [row["type"] for row in events].count("cc.task_created") == 1


class Session:
    """Claude Code's part of one session: at each event, every hook its settings.json registers for it."""

    def __init__(self, box: Box, config: Path, api: _Api, cwd: Path) -> None:
        self.box, self.config, self.api = box, config, api
        self.said_by = {"session_id": "e2e-session", "cwd": str(cwd), "permission_mode": "default",
                        "transcript_path": str(config / "projects" / "p" / "e2e-session.jsonl")}
        self.processes: list[tuple[str, str]] = []

    def __call__(self, event: str, **fields: object) -> str:
        """What the hooks answer at the event, one document to a line; "" from one that answers nothing."""
        payload = {**self.said_by, "hook_event_name": event, **fields}
        subject = str(fields.get("tool_name") or fields.get("source") or "")
        answers = []
        for group in self.box.settings(self.config)["hooks"][event]:
            if not re.fullmatch(group.get("matcher", "").replace("*", ".*") or ".*", subject):
                continue
            for hook in group["hooks"]:
                answers.append(self._posted(hook, payload) if hook["type"] == "http" else self._run(hook, payload))
        return "\n".join(filter(None, answers))

    def _posted(self, hook: dict, payload: dict) -> str:
        assert hook["url"].startswith(self.api.url)
        status, answer = http_bytes(self.api.url, "POST", hook["url"].removeprefix(self.api.url), payload)
        assert status == 200
        return answer.decode("utf-8")

    def _run(self, hook: dict, payload: dict) -> str:
        self.processes.append((payload["hook_event_name"], Box.script_of(hook["command"]).rpartition("/")[2]))
        done = self.box.run(["/bin/sh", "-c", hook["command"]], config=self.config, stdin=json.dumps(payload),
                            cwd=Path(payload["cwd"]), timeout=hook["timeout"] * 4)
        assert done.returncode == 0, done.stderr
        return json.dumps(json.loads(done.stdout), ensure_ascii=False) if done.stdout.strip() else ""


def test_a_whole_session_runs_the_processes_of_its_starts_and_no_other(box: Box, service: _Api) -> None:
    config = box.config()
    _installed(box, config)
    worktree = build_worktree_scenario(box.tmp, "dirty")
    status, project = http_json(service.url, "POST", "/api/projects", {
        "name": "端到端", "root_path": str(box.tmp / "main")})
    assert status == 201, project
    session = Session(box, config, service, box.tmp / "main")
    worker = {"agent_id": "agent-e2e", "agent_type": "builder"}
    dispatch = {"tool_name": "Agent", "tool_use_id": "toolu_agent", "tool_input": {"prompt": "拆掉工作树"}}
    teardown = {"tool_name": "Bash", "tool_use_id": "toolu_teardown", **worker,
                "tool_input": {"command": f'git worktree remove --force "{worktree}"'}}
    listing = {"tool_name": "Bash", "tool_use_id": "toolu_ls", **worker, "tool_input": {"command": "ls"}}

    assert "端到端" in session("SessionStart", source="startup")
    assert "channel_identity" in session("UserPromptSubmit", prompt="开工")
    assert "本会话开始派工" in session("PreToolUse", **dispatch)
    assert "你的 OS 身份" in session("SubagentStart", **worker)
    refused = json.loads(session("PreToolUse", **teardown))["hookSpecificOutput"]
    assert refused["permissionDecision"] == "deny" and "未提交" in refused["additionalContext"], refused
    assert session("PreToolUse", **listing) == session("PostToolUse", **listing, tool_response={"stdout": ""}) == "{}"
    session("SubagentStop", **worker)
    assert session("PreCompact", trigger="auto") == session("PostCompact", trigger="auto") == ""
    assert "端到端" in session("SessionStart", source="compact")
    session("UserPromptSubmit", prompt="接着做")
    assert session("Stop") == session("SessionEnd", reason="exit") == "{}"

    assert session.processes == 2 * [("SessionStart", "session_bootstrap.py"), ("SessionStart", "send_event.py")]
    calls = dict(_activities(service))
    assert any("git worktree remove" in command for command in calls) and calls["ls"] == "completed", calls
    with sqlite3.connect(f"file:{box.tmp / 'api.db'}?mode=ro", uri=True) as database:
        [status] = database.execute("select status from agents where name = 'builder'").fetchall()
    assert status != ("busy",)
