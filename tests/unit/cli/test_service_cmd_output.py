"""Service command results through the public CLI with the shared runtime contract."""

import json
from unittest.mock import Mock, call, patch

import pytest
from typer.testing import CliRunner

from aiteam import __version__
from aiteam.cli.app import app
from aiteam.paths import API_CONTRACT
from aiteam.types import RuntimeStatus


@pytest.fixture
def runtime_calls():
    calls = Mock()
    with (
        patch("aiteam.runtime.inspect", autospec=True) as inspect_status,
        patch("aiteam.runtime.apply", autospec=True) as apply_action,
    ):
        calls.attach_mock(inspect_status, "inspect")
        calls.attach_mock(apply_action, "apply")
        yield calls


@pytest.fixture
def running_status(tmp_path):
    return {
        "ok": True,
        "state": "running",
        "reason": "",
        "message": "本机服务正在运行。",
        "url": "http://127.0.0.1:8765",
        "port": 8765,
        "pid": 4321,
        "created_at": None,
        "db_path": str(tmp_path / "任务 数据库.db"),
        "version": "1.2.3",
        "build_id": "test-build",
        "manager": "on_demand",
        "provider": None,
        "started": False,
        "paused": False,
        "detail": {},
    }


def _default_action(command):
    return call.apply(command, force=False, dry_run=False, source_root="")


def test_service_status_json_only_inspects(runtime_calls, running_status):
    runtime_calls.inspect.return_value = RuntimeStatus.model_validate(running_status)

    result = CliRunner().invoke(app, ["service", "status", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == running_status | {
        "detail": {"client_version": __version__, "client_contract": API_CONTRACT, "contract_compatible": None},
    }
    assert result.stderr == ""
    assert runtime_calls.mock_calls == [call.inspect()]


def test_service_status_text_displays_running_details(runtime_calls, running_status):
    runtime_calls.inspect.return_value = RuntimeStatus.model_validate(running_status)

    result = CliRunner().invoke(app, ["service", "status"])

    assert result.exit_code == 0, result.output
    for text in (
        "本机服务正在运行。",
        "http://127.0.0.1:8765",
        "4321",
        running_status["db_path"],
        "1.2.3",
        "test-build",
        "按需启动",
    ):
        assert text in result.stdout
    assert result.stderr == ""
    assert runtime_calls.mock_calls == [call.inspect()]


@pytest.mark.parametrize("command", ["start", "restart"])
def test_service_can_start_or_restart(command, runtime_calls, running_status):
    expected = running_status | {"started": True}
    runtime_calls.apply.return_value = RuntimeStatus.model_validate(expected)

    result = CliRunner().invoke(app, ["service", command, "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == expected
    assert result.stderr == ""
    assert runtime_calls.mock_calls == [_default_action(command)]


@pytest.mark.parametrize(
    ("command", "expected_call"),
    [("stop", _default_action("stop")), ("status", call.inspect())],
    ids=["stop", "status"],
)
def test_service_pause_explains_how_to_resume(command, expected_call, runtime_calls, running_status):
    paused_status = RuntimeStatus.model_validate(running_status | {
        "state": "paused",
        "message": "本机服务已暂停。",
        "pid": None,
        "version": "",
        "build_id": "",
        "paused": True,
    })
    runtime_calls.inspect.return_value = paused_status
    runtime_calls.apply.return_value = paused_status

    result = CliRunner().invoke(app, ["service", command])

    assert result.exit_code == 0, result.output
    assert "本机服务已暂停。" in result.stdout
    assert "aiteam service start" in result.stdout
    assert result.stderr == ""
    assert runtime_calls.mock_calls == [expected_call]


def test_service_restart_of_paused_service_prints_the_resume_command_once(runtime_calls):
    runtime_calls.apply.return_value = RuntimeStatus(
        ok=False,
        state="paused",
        reason="paused",
        message="本机服务已暂停。运行 aiteam service start 恢复。",
        paused=True,
    )

    result = CliRunner().invoke(app, ["service", "restart"])

    assert result.exit_code == 1, result.output
    assert result.stdout == ""
    assert result.stderr.count("aiteam service start") == 1
    assert runtime_calls.mock_calls == [_default_action("restart")]


@pytest.mark.parametrize("options", [[], ["--json"]], ids=["text", "json"])
def test_service_start_failure_reports_reason(options, runtime_calls, running_status):
    expected = running_status | {
        "ok": False,
        "state": "conflict",
        "reason": "port_occupied",
        "message": "原服务端口已被其他程序占用，已有连接地址未更改。",
        "pid": None,
        "version": "",
        "build_id": "",
    }
    runtime_calls.apply.return_value = RuntimeStatus.model_validate(expected)

    result = CliRunner().invoke(app, ["service", "start", *options])

    assert result.exit_code == 1, result.output
    if options:
        assert json.loads(result.stdout) == expected
        assert result.stderr == ""
    else:
        assert result.stdout == ""
        assert "原服务端口已被其他程序占用" in result.stderr
        assert "8765" in result.stderr
    assert runtime_calls.mock_calls == [_default_action("start")]
