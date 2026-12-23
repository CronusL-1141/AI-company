"""The first dispatch's /loop hint names only an existing maintenance prompt, in isolated installs.

The start brief no longer suggests /loop (docs/session-brief-slim-design.md §4.2):
the first Agent call of a context does, from the service (aiteam.api.cc_tool_guard).
Each layout runs a real start (which owes the context its hint) from the hook
directory it installs, and then has the service answer a dispatch of that session.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import install
from aiteam.hooks import hook_core

from ._notice_fakes import ROOT, FakeApi, data_dir, hook_env, output, tool_answer


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.mark.parametrize("layout", [
    "source-global", "source-repo", "source-stale", "plugin-main-chain", "plugin-coexisting-global",
    "plugin-custom-config", "plugin-disabled", "plugin-stale", "registry-malformed", "missing",
])
def test_real_hook_references_only_existing_loop_prompt(tmp_path, monkeypatch, layout):
    # A service from a wheel, not from this checkout, whose own prompt it would find.
    monkeypatch.setattr(hook_core, "__file__", str(tmp_path / "site-packages" / "aiteam" / "hooks" / "hook_core.py"))
    home = tmp_path / "home"
    home.mkdir()
    plugin = tmp_path / "plugin cache" / "ai-team-os" / "1.15.0"
    config = home / ".claude"
    script = home / ".claude" / "hooks" / "ai-team-os" / "session_bootstrap.py"
    expected = None
    extra = {}

    if layout == "source-global":
        expected = _write(config / "loop.md", "user's customized maintenance prompt")
    elif layout in ("source-repo", "source-stale"):
        source = tmp_path / "source repo"
        source.mkdir()
        (source / ".git").mkdir()
        _write(data_dir(home) / "install_path.txt", str(source))
        if layout == "source-repo":
            expected = _write(source / "plugin" / "loop.md", "source maintenance prompt")
    elif layout.startswith("plugin-"):
        prompt = _write(plugin / "loop.md", "plugin maintenance prompt")
        expected = prompt
        if layout == "plugin-custom-config":
            config = tmp_path / "alternate config"
            extra["CLAUDE_CONFIG_DIR"] = str(config)
        _write(config / "plugins" / "installed_plugins.json", json.dumps({
            "plugins": {"ai-team-os@ai-team-os": [{"installPath": str(plugin)}]},
        }))
        if layout == "plugin-coexisting-global":
            _write(home / ".claude" / "loop.md", "user's customized maintenance prompt")
        if layout == "plugin-disabled":
            _write(config / "settings.json", json.dumps({
                "enabledPlugins": {"ai-team-os@ai-team-os": False},
            }))
            expected = None
        elif layout == "plugin-stale":
            prompt.unlink()
            expected = None
    elif layout == "registry-malformed":
        _write(config / "plugins" / "installed_plugins.json", "{broken")
        _write(config / "settings.json", "[]")

    script.parent.mkdir(parents=True, exist_ok=True)
    for name in ("session_bootstrap.py", *install.HOOK_SUPPORT_MODULES):
        shutil.copyfile(ROOT / "plugin" / "hooks" / name, script.parent / name)
    global_prompt = home / ".claude" / "loop.md"
    before = global_prompt.read_bytes() if global_prompt.exists() else None

    session = {"session_id": "loop-path", "cwd": str(home)}

    def context_of(document: dict) -> str:
        return document.get("hookSpecificOutput", {}).get("additionalContext", "")

    with FakeApi() as api:
        api.routes.update({
            ("GET", "/api/projects"): lambda _: (200, {"data": []}),
            ("GET", "/api/leader-briefings"): lambda _: (200, {"items": []}),
            ("POST", "/api/context/resolve"): lambda _: (200, {"project_id": "p-loop"}),
            ("GET", "/api/projects/p-loop/task-wall/digest"): lambda _: (200, {"text": "任务墙: 暂无"}),
            ("GET", "/api/memories"): lambda _: (200, {"data": []}),
        })
        proc = subprocess.run(
            [sys.executable, str(script)], text=True, capture_output=True, cwd=home, timeout=15,
            input=json.dumps({**session, "source": "startup"}), env=hook_env(home, api.url, **extra),
        )
        assert proc.returncode == 0, proc.stderr
        start = context_of(output(proc.stdout))
    context = context_of(tool_answer({
        **session, "hook_event_name": "PreToolUse", "tool_name": "Agent",
        "tool_input": {"model": "opus", "description": "d", "prompt": "p", "subagent_type": "general-purpose"},
    }, home, config))
    assert "/loop" not in start, "the start brief suggests no /loop"
    assert "本会话开始派工" in context and "/loop" in context
    if expected is None:
        assert "每轮做什么见" not in context
    else:
        assert expected.is_file()
        assert f"（每轮做什么见 {expected.resolve()}）" in context
    assert "~/.claude/loop.md" not in context
    assert (global_prompt.read_bytes() if global_prompt.exists() else None) == before
