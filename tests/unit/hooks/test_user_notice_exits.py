"""The hook exits end to end: real hook scripts, real subprocesses, an isolated HOME.

Each case runs the distributed script (plugin/hooks) the way Claude Code does
(event JSON on stdin, argv from hooks.json) and reads what the user and the
model would get from its stdout, stderr and exit code. The API is either a
fake that validates the production request model, or a refused port.

Covers design §5.8: session start (ledger lines, or locally E24 / E01 / E02 /
E06), the resume/fork tick, the prompt exit (ledger lines, E01 fallback after an
unreliable start, the legacy channel badge for a pre-ledger API) and the
permission-denied hook filing nothing. Blocks (E18-E20, §14) and the switched
branch (E17) are the service's: tests/unit/api/test_cc_tool_guard.py. (E22 went
with the Stop guard; wake design §9.2.)
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from ._notice_fakes import FakeApi, data_dir, hook_env, local_records, output, run_hook

E01_ZH = ("[AI Team OS] \x1b[33m服务未启动，任务墙与记忆暂不可用。重启 Claude Code，"
          "或对 Claude 说「重启 OS 服务」\x1b[39m")
STARTING_ZH = "[AI Team OS] OS 服务正在启动（MCP 会自动拉起，通常几秒）"
PENDING_LINE = "[AI Team OS] \x1b[33m有 2 项等你决定，最新：测试。对 Claude 说「列出待决事项」\x1b[39m"


@pytest.fixture()
def home(tmp_path) -> Path:
    path = tmp_path / "home"
    (path / ".claude").mkdir(parents=True)
    return path


def _briefing_routes(api: FakeApi) -> None:
    """What the start brief requests besides the ledger: the session's project and its direction memories."""
    api.routes.update({
        ("POST", "/api/context/resolve"): lambda _: (200, {"project_id": ""}),
        ("GET", "/api/memories"): lambda _: (200, {"data": []}),
    })


def _start(home: Path, env: dict, session: str = "s1", source: str = "startup", cwd: Path | None = None):
    payload = {"session_id": session, "source": source, "cwd": str(cwd or home),
               "transcript_path": str(home / "t.jsonl")}
    return run_hook("session_bootstrap.py", payload, env, cwd=cwd or home)


def _prompt(home: Path, env: dict, session: str = "s1", *args: str):
    payload = {"session_id": session, "cwd": str(home), "prompt": "hi", "transcript_path": str(home / "t.jsonl")}
    return run_hook("channel_unread.py", payload, env, *(args or ("leader-cc",)), cwd=home)


# ---------------------------------------------------------------------------
# Session start
# ---------------------------------------------------------------------------


def test_start_without_api_says_it_is_starting_once_per_session(home):
    """A start that launched Claude Code: its MCP server brings the API up seconds later."""
    env = hook_env(home)
    first = _start(home, env)
    assert first.returncode == 0, first.stderr
    doc = output(first.stdout)
    assert doc["systemMessage"] == STARTING_ZH
    context = doc["hookSpecificOutput"]["additionalContext"]
    assert context.startswith("AI Team OS 刚在界面上向用户显示了以下提示")
    assert "不要马上调用 os_restart_api" in context
    again = _start(home, env, source="resume")
    assert again.returncode == 0 and again.stdout == "", "same session: not again"
    other = _start(home, env, session="s2")
    assert output(other.stdout)["systemMessage"] == STARTING_ZH


def test_start_inside_a_running_claude_code_without_api_shows_e01(home):
    """/clear and compaction: nothing is starting the API, so E01 as before."""
    doc = output(_start(home, hook_env(home), source="compact").stdout)
    assert doc["systemMessage"] == E01_ZH
    context = doc["hookSpecificOutput"]["additionalContext"]
    assert "os_restart_api" in context and "uvicorn" in context


def test_colour_follows_the_entrypoint(home):
    plain = _start(home, hook_env(home, entrypoint=None), source="compact")
    assert output(plain.stdout)["systemMessage"] == E01_ZH.replace("\x1b[33m", "").replace("\x1b[39m", "")
    english = _start(home, hook_env(home, language="en_US.UTF-8"), session="s-en", source="compact")
    assert output(english.stdout)["systemMessage"].startswith("[AI Team OS] \x1b[33mService is not running")
    starting = _start(home, hook_env(home), session="s-status")
    assert output(starting.stdout)["systemMessage"] == STARTING_ZH, "a status line is never coloured"


def test_start_during_install_shows_e02_not_e01(home):
    state = data_dir(home) / "install-state.json"
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"phase": "installing", "plugin_version": "1.14.0", "attempt": 2,
                                 "started_at": time.time() - 5, "pid": 1}))
    doc = output(_start(home, hook_env(home)).stdout)
    assert doc["systemMessage"] == "[AI Team OS] 正在安装依赖（第 2 次），装好之前 OS 工具不可用"
    (record,) = [r for r in local_records(home) if r["kind"] == "local_notice"]
    assert record["key"] == "install_in_progress:1.14.0:2"
    # A killed install (older than the pip budget) is not "in progress": the service is starting.
    state.write_text(json.dumps({"phase": "installing", "plugin_version": "1.14.0", "attempt": 2,
                                 "started_at": time.time() - 400, "pid": 1}))
    assert output(_start(home, hook_env(home), session="s2").stdout)["systemMessage"] == STARTING_ZH


def _orphan_chain(home: Path, *, source_install: bool = False, disabled: bool = False) -> None:
    runtime = home / ".claude" / "hooks" / "ai-team-os"
    settings = {"hooks": {"SessionStart": [{"hooks": [
        {"type": "command", "command": f'"/usr/bin/python3" "{runtime}/session_bootstrap.py"'}]}]}}
    if disabled:
        settings["enabledPlugins"] = {"ai-team-os@ai-team-os": False}
        plugins = home / ".claude" / "plugins"
        plugins.mkdir(parents=True)
        (plugins / "installed_plugins.json").write_text(json.dumps(
            {"version": 2, "plugins": {"ai-team-os@ai-team-os": [{"scope": "user"}]}}))
    (home / ".claude" / "settings.json").write_text(json.dumps(settings))
    data_dir(home).mkdir(parents=True, exist_ok=True)
    if source_install:
        (data_dir(home) / "install_path.txt").write_text("/somewhere/AI-company")
    else:
        # The plugin's self-heal marks the chain it installed (auto_install._mark_plugin_chain).
        (data_dir(home) / "main-chain.json").write_text(json.dumps({"installed_by": "plugin"}))


@pytest.mark.parametrize("disabled", [False, True], ids=["removed", "disabled"])
def test_start_with_a_leftover_global_chain_shows_e06(home, disabled):
    _orphan_chain(home, disabled=disabled)
    doc = output(_start(home, hook_env(home)).stdout)
    assert doc["systemMessage"] == (
        "[AI Team OS] \x1b[33m插件已卸载或停用，但全局 hook 仍在运行。对 Claude 说「清理 OS 残留」\x1b[39m")
    assert "uninstall_main_chain.py" in doc["hookSpecificOutput"]["additionalContext"]


def test_source_install_chain_is_not_a_leftover(home):
    _orphan_chain(home, source_install=True)
    assert output(_start(home, hook_env(home)).stdout)["systemMessage"] == STARTING_ZH


def test_start_with_api_shows_ledger_lines_and_reports_them_written(home):
    with FakeApi() as api:
        _briefing_routes(api)
        api.pending = [
            {"language": "zh", "user_text": PENDING_LINE, "model_text": "LEDGER-NOTE", "delivery_ids": ["d-1"]},
            {"language": "zh"},
        ]
        env = hook_env(home, api.url)
        result = _start(home, env, source="clear")
        assert result.returncode == 0, result.stderr
        doc = output(result.stdout)
        assert doc["systemMessage"] == PENDING_LINE
        context = doc["hookSpecificOutput"]["additionalContext"]
        assert "当前目录未注册为 OS 项目" in context, "the model briefing still rides along"
        assert context.endswith("\nLEDGER-NOTE")
        first = api.pending_bodies()[0]
        assert (first["event"], first["source"], first["session_id"]) == ("SessionStart", "clear", "s1")
        assert first["facts"]["entrypoint"] == "cli"
        assert first["transcript_path"] == str(home / "t.jsonl")
        # The next exit tells the ledger the line was written.
        assert _prompt(home, env).returncode == 0
        assert api.pending_bodies()[1]["facts"]["emitted"] == ["d-1"]
        assert api.pending_bodies()[1]["event"] == "UserPromptSubmit"


# ---------------------------------------------------------------------------
# Resume / fork tick
# ---------------------------------------------------------------------------


def _tick(home: Path, env: dict, source: str):
    payload = {"session_id": "s1", "source": source, "cwd": str(home)}
    return run_hook("session_bootstrap.py", payload, env, "resume-tick", cwd=home)


def test_resume_tick_is_a_new_model_note_on_every_start(home):
    """CC drops a resume batch with nothing new in it, notice line included (design §14)."""
    with FakeApi() as api:
        env = hook_env(home, api.url)
        notes = []
        for source in ("resume", "resume", "fork"):
            result = _tick(home, env, source)
            assert result.returncode == 0, result.stderr
            doc = output(result.stdout)
            assert set(doc) == {"hookSpecificOutput"}, "model-only: the user line comes from the main hook"
            assert doc["hookSpecificOutput"]["hookEventName"] == "SessionStart"
            notes.append(doc["hookSpecificOutput"]["additionalContext"])
        assert len(set(notes)) == 3
        assert notes[0].startswith("[AI Team OS] 会话于 ") and notes[0].endswith("恢复（UTC）")
        assert notes[2].endswith("从原会话分叉（UTC）")
        assert api.requests == [], "the tick never calls the API"
    english = output(_tick(home, hook_env(home, language="en_US.UTF-8"), "fork").stdout)
    assert english["hookSpecificOutput"]["additionalContext"].startswith("[AI Team OS] Session forked at ")


@pytest.mark.parametrize("source", ["startup", "clear", "compact", ""])
def test_resume_tick_is_silent_on_other_starts(home, source):
    result = _tick(home, hook_env(home), source)
    assert result.returncode == 0 and result.stdout == ""


@pytest.mark.parametrize(
    ("main_chain", "ticks"),
    [
        pytest.param(None, True, id="no-main-chain"),
        pytest.param("", True, id="main-chain-without-the-tick"),
        pytest.param(" resume-tick", False, id="main-chain-ticks-itself"),
    ],
)
def test_the_plugin_tick_stands_down_only_for_a_main_chain_that_ticks(home, tmp_path, main_chain, ticks):
    """A main chain from before the tick registers session_bootstrap.py without it:
    yielding by script name there would drop the tick on every resume."""
    plugin = tmp_path / "plugin-root"
    (plugin / "hooks").mkdir(parents=True)
    source = Path(__file__).resolve().parents[3] / "plugin" / "hooks"
    for name in ("session_bootstrap.py", "user_notice.py", "hook_core.py"):
        (plugin / "hooks" / name).write_bytes((source / name).read_bytes())
    if main_chain is not None:
        runtime = home / ".claude" / "hooks" / "ai-team-os" / "session_bootstrap.py"
        command = f'"/usr/bin/python3" "{runtime}"{main_chain}'
        (home / ".claude" / "settings.json").write_text(json.dumps(
            {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": command}]}]}}))
    result = subprocess.run(
        [sys.executable, str(plugin / "hooks" / "session_bootstrap.py"), "resume-tick"],
        input=json.dumps({"session_id": "s1", "source": "resume", "cwd": str(home)}), text=True,
        capture_output=True, env=hook_env(home, CLAUDE_PLUGIN_ROOT=str(plugin)), cwd=str(home), timeout=30)
    assert result.returncode == 0, result.stderr
    assert bool(result.stdout.strip()) is ticks


def test_resume_tick_is_registered_for_resume_and_fork_only():
    manifest = json.loads((Path(__file__).resolve().parents[3] / "plugin/hooks/hooks.json").read_text("utf-8"))
    ticks = [group for group in manifest["hooks"]["SessionStart"]
             if any("resume-tick" in hook["command"] for hook in group["hooks"])]
    assert len(ticks) == 1 and len(ticks[0]["hooks"]) == 1
    assert sorted(ticks[0]["matcher"].split("|")) == ["fork", "resume"]
    others = [group for group in manifest["hooks"]["SessionStart"] if group is not ticks[0]]
    assert all("resume-tick" not in hook["command"] for group in others for hook in group["hooks"])


# ---------------------------------------------------------------------------
# Prompt exit
# ---------------------------------------------------------------------------


def test_prompt_shows_ledger_lines_with_reader_and_project(home):
    with FakeApi() as api:
        api.pending = [{"language": "zh", "user_text": PENDING_LINE, "model_text": "NOTE"}]
        result = _prompt(home, hook_env(home, api.url), "s1", "leader-cc", "proj-1")
        assert result.returncode == 0, result.stderr
        assert output(result.stdout) == {
            "systemMessage": PENDING_LINE,
            "hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "NOTE"},
        }
        (body,) = api.pending_bodies()
        assert (body["reader"], body["project_id"]) == ("leader-cc", "proj-1")
        assert "/api/channels/unread" not in api.paths()


def test_prompt_prints_nothing_when_the_ledger_has_nothing(home):
    with FakeApi() as api:
        result = _prompt(home, hook_env(home, api.url))
        assert result.returncode == 0 and result.stdout == ""


def test_prompt_falls_back_after_an_unreliable_start(home):
    env = hook_env(home)
    assert output(_start(home, env, source="clear").stdout)["systemMessage"] == E01_ZH
    shown = _prompt(home, env)
    assert output(shown.stdout)["systemMessage"] == E01_ZH, "a /clear line may not have shown"
    assert _prompt(home, env).stdout == "", "and only once"


def test_a_fork_start_is_as_unreliable_as_a_resume(home):
    """Before CC 2.1.214 a fork reported "resume"; now it is its own source."""
    env = hook_env(home)
    doc = output(_start(home, env, source="fork").stdout)
    assert doc["systemMessage"] == STARTING_ZH
    assert doc["hookSpecificOutput"]["additionalContext"].startswith("AI Team OS 尝试向用户显示以下提示")
    (record,) = [r for r in local_records(home) if r["kind"] == "local_notice"]
    assert record["event"] == "SessionStart:fork"



def test_prompt_on_a_pre_ledger_api_keeps_the_channel_badge(home):
    unread = {"data": {"reader": "leader-cc", "project_id": "p1", "total": 1, "truncated": False, "channels": [
        {"channel": "team:x", "count": 1, "latest_sender": "codex", "latest_excerpt": "hello",
         "latest_at": "2026-09-23T00:00:00Z"}]}}
    with FakeApi() as api:
        api.pending_status = 404
        api.routes[("GET", "/api/channels/unread")] = lambda _: (200, unread)
        result = _prompt(home, hook_env(home, api.url), "s1", "leader-cc", "p1")
        assert result.returncode == 0, result.stderr
        assert "[信道未读] 1 条消息点名 leader-cc" in result.stdout
        assert "systemMessage" not in result.stdout


def test_prompt_after_recovery_shows_e01_again_on_the_next_outage(home):
    env_down = hook_env(home)
    assert output(_prompt(home, env_down).stdout)["systemMessage"] == E01_ZH
    assert _prompt(home, env_down).stdout == ""
    with FakeApi() as api:
        assert _prompt(home, hook_env(home, api.url)).returncode == 0
    assert output(_prompt(home, env_down).stdout)["systemMessage"] == E01_ZH


# ---------------------------------------------------------------------------
# Permission denials file nothing
# ---------------------------------------------------------------------------


def test_permission_denial_files_no_pending_item(home):
    with FakeApi() as api:
        payload = {"session_id": "s1", "tool_name": "Bash", "tool_input": {"command": "ls /private"},
                   "reason": "path is outside the project", "tool_use_id": "t1", "cwd": str(home)}
        result = run_hook("permission_denied_recovery.py", payload, hook_env(home, api.url), cwd=home)
        assert result.returncode == 0
        assert json.loads(result.stdout) == {"hookSpecificOutput": {"hookEventName": "PermissionDenied",
                                                                    "retry": False}}
        assert "/api/hooks/event" in api.paths()
        assert "/api/leader-briefings" not in api.paths()
