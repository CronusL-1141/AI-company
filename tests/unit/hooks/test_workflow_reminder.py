"""workflow_reminder.py, the guard's entry for sessions opened before the service judged tool calls.

It carries the payload to the service and the answer back; what is judged is tested in
tests/unit/tool_guard and, from both entries, in tests/unit/api/test_cc_tool_guard.py.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import urllib.parse
from pathlib import Path

import pytest

from aiteam.hooks import http_hooks
from aiteam.hooks import workflow_reminder as entry

from ._notice_fakes import PLUGIN_HOOKS, REFUSED_URL, FakeApi, hook_env, run_hook

SCRIPT = "workflow_reminder.py"
ROUTE = ("POST", entry.PATH)
TEARDOWN = "git worktree remove --force .worktrees/topic"
REFUSAL = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                  "permissionDecisionReason": "[AI Team OS] 已拦截删除：topic",
                                  "additionalContext": "[OS BLOCK] 里面有未保存的工作"}}
REMINDER = {"systemMessage": "[AI Team OS] 分支已换",
            "hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "[安全] 提醒"}}


def _call(command: str = "ls -la", event: str = "PreToolUse") -> dict:
    return {"session_id": "s1", "cwd": "/work/项目", "hook_event_name": event, "tool_name": "Bash",
            "tool_input": {"command": command}, "tool_use_id": "toolu_1"}


@pytest.fixture
def home(tmp_path) -> Path:
    (tmp_path / "home" / ".claude").mkdir(parents=True)
    return tmp_path / "home"


@pytest.fixture
def api():
    with FakeApi() as fake:
        yield fake


@pytest.mark.parametrize("answer, code", [
    pytest.param({}, 0, id="nothing"), pytest.param(REMINDER, 0, id="reminder"), pytest.param(REFUSAL, 2, id="refusal"),
])
def test_it_prints_the_services_answer_to_the_call_as_it_came(home, api, answer, code):
    api.routes[ROUTE] = lambda _body: (200, answer)
    result = run_hook(SCRIPT, _call(TEARDOWN), hook_env(home, api.url), "PreToolUse")
    assert result.returncode == code
    assert (json.loads(result.stdout) if result.stdout else {}) == answer
    # Claude Code reads stderr when it cannot use the document: the explanation is there too.
    assert result.stderr == (answer["hookSpecificOutput"]["additionalContext"] if code else "")
    [(_method, _url, sent)] = api.requests
    assert sent == _call(TEARDOWN)


@pytest.mark.parametrize("command", [TEARDOWN, "git add .env", "ls -la"], ids=["teardown", "secret", "ordinary"])
@pytest.mark.parametrize("service", ["down", "without_the_route", "failing"])
def test_nothing_is_refused_without_an_answer(home, api, command, service):
    """Ruled 12-23: a service that cannot be reached guards nothing, whatever the command."""
    if service == "failing":
        api.routes[ROUTE] = lambda _body: (500, {"detail": "scripted"})
    url = REFUSED_URL if service == "down" else api.url
    result = run_hook(SCRIPT, _call(command), hook_env(home, url), "PreToolUse")
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")


def test_a_service_that_does_not_answer_in_time_is_not_waited_for(monkeypatch, capfd, api):
    release = threading.Event()
    api.routes[ROUTE] = lambda _body: (release.wait(30), (200, REFUSAL))[1]
    monkeypatch.setenv("AITEAM_API_URL", api.url)
    monkeypatch.setattr(entry, "ANSWER_S", 0.05)
    monkeypatch.setattr(entry, "WAY_BACK_S", 0.05)
    try:
        assert entry.main(json.dumps(_call(TEARDOWN)).encode()) == 0
    finally:
        release.set()
    assert capfd.readouterr() == ("", "")


def test_a_finished_call_is_not_asked_about(home, api):
    """v1.19.0 stopped registering it there; the oldest open sessions still run it."""
    result = run_hook(SCRIPT, _call(event="PostToolUse"), hook_env(home, api.url), "PostToolUse")
    assert (result.returncode, result.stdout, result.stderr, api.requests) == (0, "", "", [])


@pytest.mark.parametrize("age, within", [(0.0, 3.5), (2.0, 1.5), (10.0, 0.1)])
def test_the_service_gets_the_time_this_process_has_left(monkeypatch, api, age, within):
    """Claude Code counts from the start of the process, which a loaded machine makes seconds of."""
    api.routes[ROUTE] = lambda _body: (200, {})
    monkeypatch.setenv("AITEAM_API_URL", api.url)
    assert entry.main(json.dumps(_call()).encode(), age) == 0
    [(_method, url, _sent)] = api.requests
    assert urllib.parse.parse_qs(urllib.parse.urlsplit(url).query) == {"answer_within": [f"{within:.2f}"]}


@pytest.mark.skipif(sys.platform not in ("darwin", "linux"), reason="the start of a process is read on these two")
def test_a_process_knows_its_age():
    told = subprocess.run(
        [sys.executable, "-c", "import time; time.sleep(0.2)\n"
         "from aiteam.hooks import workflow_reminder\nprint(workflow_reminder.process_age())"],
        capture_output=True, text=True, check=True, timeout=30,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})
    assert 0.2 <= float(told.stdout) < 60


def test_an_older_plugins_copy_leaves_the_call_to_the_registered_post(home, api, tmp_path):
    """A plugin's hooks stand down for scripts they find in settings.json: the http entry names this one."""
    plugin = tmp_path / "plugin"
    shutil.copytree(PLUGIN_HOOKS, plugin / "hooks", ignore=shutil.ignore_patterns("__pycache__"))
    api.routes[ROUTE] = lambda _body: (200, REFUSAL)

    env = hook_env(home, api.url, CLAUDE_PLUGIN_ROOT=str(plugin), CLAUDE_CONFIG_DIR=str(home / ".claude"))

    def run() -> int:
        return subprocess.run([sys.executable, str(plugin / "hooks" / SCRIPT), "PreToolUse"], input=json.dumps(_call()),
                              text=True, capture_output=True, timeout=30, env=env).returncode

    assert run() == 2  # nothing else is registered: it is the guard
    registered = {event: [{"matcher": matcher, "hooks": handlers}] for event, matcher, handlers in http_hooks.entries(
        "http://127.0.0.1:8000", lambda script, argument: (
            f'"python3" "{home}/.claude/hooks/ai-team-os/{script}" {argument}'))}
    (home / ".claude" / "settings.json").write_text(json.dumps({"hooks": registered}), encoding="utf-8")
    assert run() == 0
