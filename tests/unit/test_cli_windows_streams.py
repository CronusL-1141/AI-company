"""The CLI writes UTF-8 when Windows gives its pipes a legacy encoding."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

WINDOWS_CLI = """
import platform
import runpy
import sys
from pathlib import Path

from aiteam import runtime
from aiteam.types import RuntimeStatus

if sys.platform != "win32":
    platform.system = lambda: "Windows"

def apply(command, **kwargs):
    assert command == "start"
    return RuntimeStatus(ok=True, state="running", started=True,
                         db_path=str(Path.cwd() / "试用目录" / "任务数据库.db"))

runtime.apply = apply
entry = sys.argv.pop(1)
if entry == "console-script":
    from aiteam.cli.app import app
    raise SystemExit(app())
if entry == "import-only":
    import aiteam.cli.app
    assert sys.stdout.encoding == sys.stderr.encoding == "cp1252"
    raise SystemExit(0)
runpy.run_module(entry, run_name="__main__", alter_sys=True)
"""


@pytest.fixture
def windows_cli(tmp_path):
    # Simulate the Windows encoding while using the interpreter's actual pipes.
    source = Path(__file__).resolve().parents[2] / "src"
    env = os.environ | {
        "PYTHONPATH": str(source),
        "PYTHONIOENCODING": "cp1252",
        "PYTHONUTF8": "0",
        "PYTHONDONTWRITEBYTECODE": "1",
    }

    def run(*args):
        return subprocess.run([sys.executable, "-c", WINDOWS_CLI, *args], cwd=tmp_path, env=env,
                              capture_output=True, timeout=20, check=False)

    return run


@pytest.mark.parametrize(
    "entry", ["aiteam.cli.app", "aiteam", "console-script"],
    ids=["cli-module", "package-module", "console-script-target"],
)
def test_piped_service_start_preserves_chinese_database_path(windows_cli, tmp_path, entry):
    result = windows_cli(entry, "service", "start", "--json")

    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
    assert result.stderr == b""
    status = json.loads(result.stdout.decode("utf-8"))
    assert status["ok"] is True
    assert status["started"] is True
    assert status["db_path"] == str(tmp_path / "试用目录" / "任务数据库.db")


def test_piped_help_and_command_errors_keep_their_streams(windows_cli):
    help_result = windows_cli("aiteam", "--help")

    assert help_result.returncode == 0, help_result.stderr
    assert help_result.stderr == b""
    assert "团队管理" in help_result.stdout.decode("utf-8")

    error_result = windows_cli("aiteam", "service", "不存在")

    assert error_result.returncode == 2, error_result.stderr
    assert error_result.stdout == b""
    assert "不存在" in error_result.stderr.decode("utf-8")


def test_importing_cli_does_not_change_host_streams(windows_cli):
    result = windows_cli("import-only")

    assert result.returncode == 0, result.stderr
    assert result.stdout == result.stderr == b""
