"""Service commands through the public CLI."""

import pytest
from testlib import STYLED_TERMINAL, plain
from typer.testing import CliRunner

from aiteam.cli.app import app


def test_service_help_lists_lifecycle_commands():
    result = CliRunner().invoke(app, ["service", "--help"])

    assert result.exit_code == 0, result.output
    for command in ("status", "start", "stop", "restart"):
        assert command in result.stdout


@pytest.mark.parametrize("command", ["status", "start", "stop", "restart"])
def test_lifecycle_command_help_advertises_json(command):
    result = CliRunner(env=STYLED_TERMINAL).invoke(app, ["service", command, "--help"])

    assert result.exit_code == 0, result.output
    assert "--json" in plain(result.stdout)
