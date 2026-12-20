"""Explicit recovery through the user-facing service command."""

from testlib import STYLED_TERMINAL, plain
from typer.testing import CliRunner

from aiteam.cli.app import app


def test_restart_force_is_an_explicit_cli_option():
    result = CliRunner(env=STYLED_TERMINAL).invoke(app, ["service", "restart", "--help"])

    assert result.exit_code == 0, result.output
    assert "--force" in plain(result.output)
    assert "--dry-run" in plain(result.output)
