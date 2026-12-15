"""Desktop additions keep the existing CLI and packaged distribution boundaries."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.main import get_command

from aiteam.cli.app import app
from scripts import check_desktop_baseline as baseline


@pytest.mark.parametrize("command", ["desktop", "desktop open", "desktop browser", "desktop doctor",
                                     "desktop status", "service start", "service stop", "service restart",
                                     "service status", "mcp"])
def test_removing_a_shipped_desktop_command_fails_the_baseline(command):
    commands = baseline.inventory(get_command(app))
    del commands[command]
    assert f"missing command: {command}" in baseline.check(commands, baseline.project_scripts())


def test_unknown_shell_capabilities_and_install_time_interpreters_fail(tmp_path):
    from scripts.check_desktop_sources import check

    shell = tmp_path / "desktop/shell"
    shell.mkdir(parents=True)
    (shell / "tauri.conf.json").write_text(json.dumps({
        "app": {"withGlobalTauri": True, "security": {"capabilities": ["new"]}},
    }))
    (shell / "build.rs").write_text('let service = "http://127.0.0.1:8000";')
    (shell / "post.py").write_text('command = ["python", "-m", "venv", ".venv"]')
    errors = "\n".join(check(tmp_path))
    for label in ("tauri.conf.json", "build.rs", "post.py"):
        assert label in errors


def test_packaged_and_web_clients_have_one_product_icon():
    root = Path(__file__).resolve().parents[3]
    web = root / "dashboard"
    page = (web / "index.html").read_text(encoding="utf-8")
    assert "<title>AI Team OS</title>" in page and 'href="/assets/aiteam.svg"' in page
    assert (web / "public/assets/aiteam.svg").is_file()
    assert (web / "public/assets/LICENSE-Lucide.txt").is_file()


def test_guard_checks_the_actual_desktop_commands_and_sources():
    from scripts.check_desktop_sources import check

    assert check(Path(__file__).resolve().parents[3]) == []
