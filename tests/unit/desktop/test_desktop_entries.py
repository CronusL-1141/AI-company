"""The desktop command, stdio and host helper use the same installed service."""

import json
import os
import sqlite3
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import unquote

import pytest
from typer.testing import CliRunner

from aiteam import paths, runtime
from aiteam.cli.app import app
from aiteam.types import RuntimeStatus


def ready(**changes):
    return RuntimeStatus(ok=True, state="running", version="1.0", build_id="old", url=paths.api_url_for(8317),
                         port=8317, **changes)


def test_mcp_runs_the_console_script_unchanged(sandbox, monkeypatch):
    from aiteam.mcp import entry

    serve = Mock()
    monkeypatch.setattr(entry, "main", serve)
    result = CliRunner().invoke(app, ["mcp"])
    assert result.exit_code == 0 and not result.output
    serve.assert_called_once_with()


def test_window_resume_waits_for_both_start_and_dashboard(sandbox, monkeypatch):
    from aiteam.desktop import host

    start = Mock(return_value=ready())
    ensure = Mock(return_value=ready())
    monkeypatch.setattr(runtime, "apply", start)
    monkeypatch.setattr(runtime, "ensure", ensure)
    assert host._dashboard(first_login=False, resume=True)["url"] == paths.api_url_for(8317) + "/tasks"
    start.assert_called_once_with("start", timeout=300)
    ensure.assert_called_once_with(url="", capability="dashboard", desktop_client=True, timeout=300)


def test_window_timeout_does_not_suggest_reinstalling(package, sandbox, monkeypatch, capsys):
    from aiteam.desktop import host

    shell = sandbox / "window"
    shell.touch()

    def timeout(command, **kwargs):
        raise host.subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(host.subprocess, "run", timeout)
    assert host.main(["desktop-window", "--executable", str(shell), "--install"]) == 1
    response = json.loads(capsys.readouterr().out)
    assert response["reason"] == "startup_timeout"
    assert response["message"] == "启动时间过长，服务可能仍在启动，请稍后再打开一次。"


def test_browser_opens_same_task_wall_only_after_readiness(sandbox, monkeypatch):
    import webbrowser

    opened = Mock(return_value=True)
    ensure = Mock(return_value=ready())
    monkeypatch.setattr(runtime, "ensure", ensure)
    monkeypatch.setattr(webbrowser, "open", opened)
    result = CliRunner().invoke(app, ["desktop", "browser"])
    assert result.exit_code == 0, result.output
    ensure.assert_called_once_with(url="", capability="dashboard", desktop_client=True, timeout=300)
    opened.assert_called_once_with(paths.api_url_for(8317) + "/tasks")
    ensure.return_value = RuntimeStatus(ok=False, state="paused", reason="paused", message="本机服务已暂停。")
    failed = CliRunner().invoke(app, ["desktop", "browser"])
    assert failed.exit_code and "暂停" in failed.output
    assert opened.call_count == 1


def test_browser_explicit_address_is_never_started(sandbox, monkeypatch):
    import webbrowser

    monkeypatch.setenv("AITEAM_API_URL", paths.api_url_for(8317))
    monkeypatch.setattr(runtime, "ensure", Mock(side_effect=AssertionError("must not start")))
    inspect = Mock(return_value=RuntimeStatus(ok=True, state="stopped"))
    monkeypatch.setattr(runtime, "inspect", inspect)
    opened = Mock(return_value=True)
    monkeypatch.setattr(webbrowser, "open", opened)
    result = CliRunner().invoke(app, ["desktop", "browser"])
    inspect.assert_called_once_with(url=paths.api_url_for(8317), capability="dashboard")
    assert result.exit_code != 0
    opened.assert_not_called()


@pytest.mark.parametrize("subcommand", ["status", "doctor"])
def test_diagnostics_distinguish_configured_installed_and_running(package, sandbox, monkeypatch, subcommand):
    from aiteam.desktop import install

    app_path = sandbox / "desktop-app"
    app_path.touch()
    root = install.window_installation(app_path, explicit=True)
    (sandbox / "settings.json").write_text(json.dumps({"hooks": {"Stop": [{"hooks": [
        {"command": "python /home/user/hooks/ai-team-os/stop.py"},
    ]}]}}))
    db = paths.os_data_dir() / paths.DB_NAME
    with sqlite3.connect(db) as connection:
        connection.executescript(
            "CREATE TABLE cc_session_config_dirs(config_dir, last_seen_at);"
            "CREATE TABLE agents(codex_home_dir, last_active_at, harness);"
        )
        connection.execute("INSERT INTO agents VALUES (?,?,?)", (str(sandbox), "2026-12-10", "codex"))
        connection.execute("INSERT INTO cc_session_config_dirs VALUES (?,?)", (str(sandbox / "other"), "2026-12-10"))
    connection.close()
    before = {p: p.stat().st_mtime_ns for p in sandbox.rglob("*")}
    monkeypatch.setattr(runtime, "inspect", Mock(return_value=ready(db_path=str(db))))
    monkeypatch.setattr(runtime, "ensure", Mock(side_effect=AssertionError("status cannot start services")))
    monkeypatch.setattr(runtime, "apply", Mock(side_effect=AssertionError("status cannot change services")))
    result = CliRunner().invoke(app, ["desktop", subcommand, "--json"])
    assert result.exit_code == 0, result.output
    diagnostic = json.loads(result.stdout)
    assert diagnostic["program"]["build_id"] == package.name
    assert diagnostic["program"]["root"] == str(root)
    assert diagnostic["service"]["build_id"] == "old"
    assert diagnostic["program"]["dashboard"] is True
    assert diagnostic["hosts"]["cc"]["configured"] is True
    assert diagnostic["hosts"]["cc"]["observed"] is False
    assert diagnostic["hosts"]["codex"]["observed"] is True
    assert diagnostic["hosts"]["codex"]["configured"] is False
    assert {p: p.stat().st_mtime_ns for p in sandbox.rglob("*")} == before


def test_doctor_reports_missing_assets_without_switching_to_source(package, sandbox, monkeypatch):
    from aiteam.desktop import install, layout

    app_path = sandbox / "desktop-app"
    app_path.touch()
    root = install.window_installation(app_path, explicit=True)
    (layout.selected_version(root) / "dashboard/index.html").unlink()
    monkeypatch.setattr(runtime, "inspect", Mock(return_value=ready()))
    result = CliRunner().invoke(app, ["desktop", "doctor", "--json"])
    assert result.exit_code != 0
    report = json.loads(result.stdout)
    assert report["program"]["dashboard"] is False
    assert "missing_dashboard" in report["problems"]


def test_open_uses_the_program_record_without_starting_an_api(package, sandbox, monkeypatch):
    import subprocess

    from aiteam.desktop import install

    application = sandbox / "四 方"
    application.touch()
    install.window_installation(application, explicit=True)
    monkeypatch.setattr(runtime, "ensure", Mock(side_effect=AssertionError("shell decides when to start")))
    spawn = Mock()
    monkeypatch.setattr(subprocess, "Popen", spawn)
    result = CliRunner().invoke(app, ["desktop", "open"])
    assert result.exit_code == 0, result.output
    assert spawn.call_args.args[0] == [str(application)]
    assert not spawn.call_args.kwargs.get("shell")


def test_host_preserves_real_connection_directory_and_reserves_its_fixed_url(sandbox, monkeypatch, capsys):
    from aiteam.database_path import DATABASE_HEADER
    from aiteam.desktop import host

    database = str(sandbox / "已验证的数据库.db")
    ensure = Mock(return_value=ready(db_path=database))
    monkeypatch.setattr(runtime, "ensure", ensure)
    url = paths.api_url_for(8317)
    caller = sandbox / "衣 物#one"
    caller.mkdir()
    monkeypatch.chdir(caller)
    assert host.main(["http-headers", "--api-url", url]) == 0
    output = json.loads(capsys.readouterr().out)
    assert set(output) == {"X-Aiteam-Project-Dir", DATABASE_HEADER, paths.CONTRACT_HEADER}
    assert output[paths.CONTRACT_HEADER] == str(paths.API_CONTRACT)
    assert unquote(output[DATABASE_HEADER]) == database
    assert unquote(output["X-Aiteam-Project-Dir"]) == str(caller.resolve())
    ensure.assert_called_once_with(url=url, capability="mcp", desktop_client=True)
    ensure.return_value = RuntimeStatus(ok=False, state="conflict", reason="db_mismatch", message="其他库")
    assert host.main(["http-headers", "--api-url", url]) != 0
    captured = capsys.readouterr()
    assert not captured.out and "其他库" in captured.err


def test_host_probe_points_to_the_app_without_suggesting_an_install_button(package, sandbox, capsys, monkeypatch):
    # Given an uninstalled profile, a read-only probe must direct the user to open the app.
    from aiteam.desktop import host, layout

    shell = sandbox / "app"
    shell.touch()
    monkeypatch.setattr(runtime, "ensure", Mock(side_effect=AssertionError("uninstalled")))
    assert host.main(["desktop-window", "--executable", str(shell)]) != 0
    result = json.loads(capsys.readouterr().out)
    assert result["reason"] == "setup_required" and not result["ok"]
    assert result["message"] == "请打开 AI Team OS 桌面应用，首次打开时会自动安装。"
    assert not layout.user_root().exists()
    assert paths.resolve_data_dir().mode == "missing"


def test_installed_helper_returns_the_success_shape_the_window_decodes(sandbox, monkeypatch, capsys):
    from aiteam.desktop import host

    monkeypatch.setattr(runtime, "ensure", Mock(return_value=ready(message="本机服务正在运行。")))
    assert host.main(["dashboard"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] and data["message"] == "" and data["url"].endswith("/tasks")
    assert not data.get("notice")


def test_a_live_old_service_opens_with_update_guidance_on_the_native_startup_screen(sandbox, monkeypatch, capsys):
    from aiteam.desktop import host

    # A successful connection cannot stand in for showing the instruction.
    guidance = "请先更新 1.18.2。"
    monkeypatch.setattr(runtime, "ensure", Mock(return_value=ready(reason="legacy_launcher", message=guidance)))
    for _ in range(2):
        assert host.main(["dashboard"]) == 0
        reply = json.loads(capsys.readouterr().out)
        assert reply["ok"] and reply["url"].endswith("/tasks") and reply["message"] == ""
        assert reply.get("notice") == guidance


def test_first_window_uses_the_installed_launcher_with_the_selected_data(package, sandbox, monkeypatch, capsys):
    from aiteam.desktop import host, layout

    shell = sandbox / "app"
    shell.touch()
    application = layout.user_root()
    opened = {}

    def run(command, **kwargs):
        opened.update(command=command, **kwargs)
        response = {"ok": True, "message": "", "url": paths.api_url_for(8317) + "/tasks"}
        return host.subprocess.CompletedProcess(command, 0, json.dumps(response), "")

    monkeypatch.setattr(host.subprocess, "run", run)
    assert host.main(["desktop-window", "--executable", str(shell), "--install"]) == 0
    assert json.loads(capsys.readouterr().out)["url"] == paths.api_url_for(8317) + "/tasks"
    assert opened["command"] == [str(layout.executable(application, "aiteam-host")), "dashboard"]
    assert Path(opened["env"]["AITEAM_DATA_DIR"]) == paths.os_data_dir()
    assert "AITEAM_DESKTOP_VERSION_DIR" not in opened["env"]
    assert os.environ["AITEAM_DESKTOP_VERSION_DIR"] == str(package)
