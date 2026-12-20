"""CLI scenarios at the command and HTTP boundaries."""

from __future__ import annotations

import io
import json
from typing import Literal, get_origin, get_type_hints
from urllib.error import HTTPError
from urllib.parse import unquote

import pytest
from testlib import STYLED_TERMINAL, plain
from typer.testing import CliRunner

from aiteam import paths, runtime
from aiteam.api.schemas import APIResponse
from aiteam.api.session_launch.requests import LaunchRequest, SessionLaunchView
from aiteam.cli.app import app
from aiteam.cli.commands.launch_cmd import launch
from aiteam.runtime import transport
from aiteam.types import RuntimeStatus


@pytest.fixture(autouse=True)
def isolated_cli(monkeypatch, tmp_path):
    directories = {
        "HOME": tmp_path / "home",
        "CODEX_HOME": tmp_path / "codex",
        "CLAUDE_CONFIG_DIR": tmp_path / "claude",
        "AITEAM_DATA_DIR": tmp_path / "data",
        "TMPDIR": tmp_path / "tmp",
    }
    for name, directory in directories.items():
        directory.mkdir()
        monkeypatch.setenv(name, str(directory))
    db_path = str(directories["AITEAM_DATA_DIR"] / paths.DB_NAME)
    monkeypatch.setenv("AITEAM_DB_PATH", db_path)
    monkeypatch.setenv("AITEAM_API_URL", "http://127.0.0.1:17381")

    def unexpected_api_call(*args, **kwargs):
        pytest.fail("CLI attempted to contact or start an API outside the test stub")

    def running(*, capability):
        assert capability == "api"
        return RuntimeStatus(ok=True, state="running", url="http://127.0.0.1:17381", db_path=db_path)

    monkeypatch.setattr(runtime, "ensure", running)
    monkeypatch.setattr(transport, "open_api", unexpected_api_call)
    monkeypatch.setattr(paths, "open_api", unexpected_api_call)


def test_launch_signature_avoids_literal_parameters_for_minimum_typer():
    annotations = get_type_hints(launch)
    assert all(get_origin(annotation) is not Literal for annotation in annotations.values())


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        pytest.param(["--help"], ["launch", "paths"], id="root-help"),
        pytest.param(["up", "--help"], ["--api-port"], id="up-help"),
        pytest.param(
            ["launch", "--help"],
            ["claude_code|codex", "auto|orca|terminal", "--prompt"],
            id="launch-help",
        ),
    ],
)
def test_cli_help_renders_with_launch_registered(args, expected):
    result = CliRunner(env=STYLED_TERMINAL).invoke(app, args)
    assert result.exit_code == 0, result.exception or result.output
    for text in expected:
        assert text in plain(result.stdout)


def test_paths_reports_isolated_directories_with_launch_registered(tmp_path):
    result = CliRunner().invoke(app, ["paths"])
    assert result.exit_code == 0, result.exception or result.output
    report = json.loads(result.stdout)
    assert report["data_dir"]["database"] == str(tmp_path / "data" / paths.DB_NAME)
    assert report["claude"]["config_dir"] == str(tmp_path / "claude")
    assert report["codex"]["home"] == str(tmp_path / "codex")


@pytest.mark.parametrize(
    ("args", "parameter", "choices"),
    [
        pytest.param(["unknown"], "HOST", ("claude_code", "codex"), id="unknown-host"),
        pytest.param(["CODEX"], "HOST", ("claude_code", "codex"), id="uppercase-host"),
        pytest.param(["codex", "--where", "unknown"], "--where", ("auto", "orca", "terminal"), id="unknown-where"),
        pytest.param(["codex", "--where", "AUTO"], "--where", ("auto", "orca", "terminal"), id="uppercase-where"),
    ],
)
def test_launch_cli_rejects_invalid_choices(args, parameter, choices):
    result = CliRunner(env=STYLED_TERMINAL).invoke(app, ["launch", *args, "--prompt", "开始"])
    assert result.exit_code == 2, result.exception or result.output
    said = plain(result.stderr)
    assert "Invalid value for" in said
    assert parameter.lower() in said.lower()
    for choice in choices:
        assert choice in said


def test_launch_cli_uses_shell_cwd_and_prints_opened_receipt(monkeypatch, tmp_path):
    # Given a user in a registered working directory and the API's opened receipt.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "launching-shell-session")
    monkeypatch.delenv("AITEAM_API_URL")
    prompt = "请检查目录\n保留原来的文字和空格  \n"

    def post(request, timeout):
        assert request.full_url == "http://127.0.0.1:17381/api/session-launches"
        assert request.get_method() == "POST"
        headers = {key.lower(): value for key, value in request.headers.items()}
        assert headers["content-type"] == "application/json"
        assert unquote(headers["x-aiteam-database"]) == str(tmp_path / "data" / paths.DB_NAME)
        assert timeout > 20
        payload = json.loads(request.data)
        LaunchRequest.model_validate(payload).check_text()
        assert payload == {
            "host": "codex",
            "cwd": str(tmp_path.resolve()),
            "prompt": prompt,
            "where": "auto",
            "account_dir": "",
            "model": "",
            "task_id": "",
            "focus": True,
        }
        launch = SessionLaunchView(
            id="49c7b483-8082-4572-b3b1-ff149a1f632a",
            host="codex",
            cwd=str(tmp_path.resolve()),
            project_id="project-123",
            prompt=prompt,
            status="opened",
            actual_where="terminal",
            notice="请在窗口里完成宿主的信任确认。",
        )
        return io.BytesIO(APIResponse(data=launch).model_dump_json().encode())

    monkeypatch.setattr(transport, "open_api", post)

    # When the user launches Codex from the shell.
    result = CliRunner().invoke(app, ["launch", "codex", "--prompt", prompt])

    # Then the command reports the window opened and shows the API's notice.
    assert result.exit_code == 0, result.output
    assert "49c7b483" in result.stdout
    assert "已开窗" in result.stdout
    assert "请在窗口里完成宿主的信任确认。" in result.stdout


def test_launch_cli_prints_the_manual_command_from_the_api(monkeypatch, tmp_path):
    # Given the API prepared a startup file for the selected worktree and account.
    monkeypatch.chdir(tmp_path)
    worktree = tmp_path.resolve() / "工作树 A"
    account = tmp_path.resolve() / "账号 A"
    worktree.mkdir()
    account.mkdir()
    manual_command = "sh '/local data/launch.sh'"
    task_id = "56e03d8b-d582-4dc4-9c8f-5a574af02b34"
    monkeypatch.setenv("AITEAM_API_URL", "https://api.example.test")

    def no_local_service(**kwargs):
        pytest.fail("an explicit remote API must not cause local discovery or startup")

    monkeypatch.setattr(runtime, "ensure", no_local_service)

    def post(request, timeout):
        assert request.full_url == "https://api.example.test/api/session-launches"
        assert {key.lower() for key in request.headers} == {"content-type"}
        payload = json.loads(request.data)
        LaunchRequest.model_validate(payload).check_text()
        assert payload == {
            "host": "claude_code",
            "cwd": str(worktree),
            "prompt": "开始工作",
            "where": "auto",
            "account_dir": str(account),
            "model": "sonnet",
            "task_id": task_id,
            "focus": False,
        }
        launch = SessionLaunchView(
            host="claude_code",
            cwd=str(worktree),
            project_id="project-123",
            prompt="开始工作",
            account_dir=str(account),
            model="sonnet",
            task_id=task_id,
            status="manual",
            actual_where="manual",
            manual_command=manual_command,
        )
        return io.BytesIO(APIResponse(data=launch).model_dump_json().encode())

    monkeypatch.setattr(transport, "open_api", post)

    # When the user chooses relative worktree and account paths and requests no focus.
    result = CliRunner().invoke(app, [
        "launch", "claude_code", "--prompt", "开始工作", "--cwd", worktree.name,
        "--where", "auto", "--account-dir", account.name, "--model", "sonnet",
        "--task-id", task_id, "--no-focus",
    ])

    # Then the command provides a copyable line for manual launch.
    assert result.exit_code == 0, result.output
    assert "等待手动启动" in result.stdout
    assert result.stdout.splitlines()[-1] == manual_command


def test_launch_cli_reports_the_api_rejection(monkeypatch):
    # Given the requested working directory is outside registered projects.
    calls = []

    def post(request, timeout):
        calls.append(request)
        LaunchRequest.model_validate_json(request.data).check_text()
        body = {
            "detail": {
                "reason": "cwd_not_in_project",
                "message": "请选择已登记项目内存在的工作目录，使用绝对路径。",
            }
        }
        raise HTTPError(request.full_url, 422, "Unprocessable Entity", {}, io.BytesIO(json.dumps(body).encode()))

    monkeypatch.setattr(transport, "open_api", post)

    # When the user attempts to launch there.
    result = CliRunner().invoke(app, ["launch", "codex", "--cwd", "/", "--prompt", "开始"])

    # Then the shell gets a failure and the user sees the API's explanation.
    assert len(calls) == 1
    assert result.exit_code == 1
    assert "请选择已登记项目内存在的工作目录，使用绝对路径。" in result.stderr
    assert "cwd_not_in_project" in result.stderr


def test_launch_cli_reports_unknown_window_outcome(monkeypatch, tmp_path):
    # Given the API received the request and could not determine the window's state.
    monkeypatch.chdir(tmp_path)
    launch = SessionLaunchView(
        host="codex",
        cwd=str(tmp_path.resolve()),
        project_id="project-123",
        prompt="开始",
        status="unknown",
        actual_where="terminal",
        reason="open_timeout",
        notice="请查看窗口状态。",
    )

    def post(request, timeout):
        body = LaunchRequest.model_validate_json(request.data)
        body.check_text()
        assert body.where == "terminal"
        return io.BytesIO(APIResponse(data=launch).model_dump_json().encode())

    monkeypatch.setattr(transport, "open_api", post)

    # When the shell receives this launch record.
    result = CliRunner().invoke(app, ["launch", "codex", "--prompt", "开始", "--where", "terminal"])

    # Then the result is visibly uncertain and carries an exit status the shell can check.
    assert result.exit_code == 1
    assert "开窗结果未知" in result.stdout
    assert "请查看窗口状态。" in result.stdout
    assert "open_timeout" in result.stderr


def test_launch_does_not_post_when_the_local_service_is_incompatible(monkeypatch):
    monkeypatch.delenv("AITEAM_API_URL")
    message = "本机服务的接口代号过旧，请更新提供该服务的安装。"
    monkeypatch.setattr(runtime, "ensure", lambda **kwargs: RuntimeStatus(
        ok=False, state="conflict", reason="contract_mismatch", message=message,
        url="http://127.0.0.1:17381",
    ))

    result = CliRunner().invoke(app, ["launch", "codex", "--prompt", "开始"])

    assert result.exit_code == 1 and message in result.stderr, result.output


@pytest.mark.parametrize(
    ("code", "body", "reason"),
    [
        pytest.param(421, {
            "success": False,
            "code": "db_mismatch",
            "detail": "本机端口已切换数据库，请重新检查服务状态。",
            "error": "本机端口已切换数据库，请重新检查服务状态。",
        }, "db_mismatch", id="database-changed"),
        pytest.param(426, {
            "success": False,
            "error": "contract_mismatch",
            "reason": "service_too_old",
            "update": "service",
            "detail": "请更新提供本机服务的那份安装。",
            "declared": "2",
            "needs": None,
            "service_version": "1.18.2",
            "contract": {"current": 1, "oldest_client": 1},
        }, "service_too_old", id="contract-changed"),
    ],
)
def test_launch_reports_service_changes_during_post_without_retry(monkeypatch, code, body, reason):
    requests = []

    def post(request, timeout):
        requests.append(request)
        raise HTTPError(request.full_url, code, "Refused", {}, io.BytesIO(json.dumps(body).encode()))

    monkeypatch.setattr(transport, "open_api", post)
    result = CliRunner().invoke(app, ["launch", "codex", "--prompt", "开始"])

    assert result.exit_code == 1 and body["detail"] in result.stderr and reason in result.stderr, result.output
    assert len(requests) == 1
