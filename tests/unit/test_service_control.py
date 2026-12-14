"""Explicit recovery through the user-facing service command."""

from typer.testing import CliRunner

from aiteam.cli.app import app


def test_restart_force_is_an_explicit_cli_option():
    result = CliRunner().invoke(app, ["service", "restart", "--help"])

    assert result.exit_code == 0, result.output
    assert "--force" in result.output
    assert "--dry-run" in result.output
