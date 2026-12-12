"""Keep the source command tree usable while the desktop package is prototyped."""

from unittest.mock import patch
from urllib.parse import unquote

import pytest
from typer.main import get_command
from typer.testing import CliRunner

from aiteam.cli.app import app
from aiteam.mcp.http_headers import connection_headers
from scripts import check_desktop_baseline as baseline


def test_current_source_keeps_each_public_command_and_both_entry_points():
    inventory = baseline.inventory(get_command(app))
    assert baseline.check(inventory, baseline.project_scripts()) == []
    assert len(baseline.LEGACY) == 13
    assert "up" in inventory and "agents compose" in inventory
    assert "team create" in inventory and "task run" in inventory


def test_additive_commands_coexist_but_missing_or_changed_legacy_commands_fail():
    inventory = baseline.inventory(get_command(app))
    inventory["desktop open"] = []
    scripts = baseline.project_scripts()
    assert baseline.check(inventory, scripts) == []
    del inventory["team show"]
    inventory["paths"] = [s for s in inventory["paths"] if s != "--api"]
    del scripts["ai-team-os-serve"]
    assert set(baseline.check(inventory, scripts)) == {
        "missing command: team show", "missing option: paths --api", "missing entry point: ai-team-os-serve",
    }


@pytest.mark.parametrize("name", sorted(baseline.LEGACY))
def test_registered_help_can_render_without_running_a_command(name):
    runner = CliRunner()
    with patch("socket.socket.connect", side_effect=AssertionError("help cannot contact a host")):
        result = runner.invoke(app, [name, "--help"])
    assert result.exit_code == 0, result.output
    assert name in result.output


def test_connection_header_comes_from_the_callers_directory(tmp_path, monkeypatch):
    target = tmp_path / "含空格 项目 #1"
    target.mkdir()
    monkeypatch.chdir(target)
    header = connection_headers()
    assert set(header) == {"X-Aiteam-Project-Dir"}
    assert unquote(header["X-Aiteam-Project-Dir"]) == str(target.resolve())
