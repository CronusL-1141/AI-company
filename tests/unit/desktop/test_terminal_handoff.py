"""Only the fixed console entry can turn a terminal creation attempt into an opened session."""

import shlex
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from typer.testing import CliRunner
from unit.test_session_launch_service import launches as launches

from aiteam.api.session_launch import desktop_terminal as desktop
from aiteam.api.session_launch import service, system_terminal, views, windows
from aiteam.cli.app import app
from aiteam.desktop import host, layout
from aiteam.types import SessionLaunch


@pytest.mark.parametrize("restriction", [None, "sync_node", "multi_worker", "non_loopback"])
async def test_installed_windows_terminal_never_overrides_a_second_process_restriction(
    sandbox, monkeypatch, restriction,
):
    from aiteam.api.session_launch import settings
    from aiteam.api.wake_push import switches

    platform = SimpleNamespace(platform="win32")
    monkeypatch.setattr(switches, "sys", platform)
    monkeypatch.setattr(settings, "sys", platform)
    monkeypatch.setattr(desktop, "program", lambda: sandbox)
    monkeypatch.setattr(switches.sync_context, "node_id", lambda: "edge" if restriction == "sync_node" else "")
    workers = "2" if restriction == "multi_worker" else "1"
    host = "0.0.0.0" if restriction == "non_loopback" else "127.0.0.1"
    monkeypatch.setattr(switches, "_command_lines", lambda: [["uvicorn", "--workers", workers, "--host", host]])
    monkeypatch.setattr(switches, "_unavailable", {})
    monkeypatch.setattr(switches, "_enabled", {})
    monkeypatch.setattr(switches, "_live", frozenset())
    monkeypatch.setattr(settings, "_enabled", True)
    monkeypatch.setattr(settings, "_unavailable", "not_started")
    reason = await switches.start({})
    settings.start({settings.KEY: False}, reason)
    assert settings.unavailable_reason() == restriction
    assert not switches.live() and not settings.agent_enabled()
    monkeypatch.setattr(desktop, "program", lambda: None)
    settings.start({}, reason)
    assert settings.unavailable_reason() == (restriction or "platform_unsupported")


@pytest.fixture
def program(tmp_path, monkeypatch):
    root = tmp_path / "项目 空格 'application"
    root.mkdir()
    for name in layout.ENTRIES:
        layout.executable(root, name).touch(mode=0o755)
    monkeypatch.setattr(desktop, "program", lambda: root)
    monkeypatch.setenv("PATH", str(tmp_path / "no-programs"))
    monkeypatch.setattr(windows, "open_window", AsyncMock(side_effect=AssertionError("no second launch")))
    monkeypatch.setattr(system_terminal, "dispatch", AsyncMock(side_effect=AssertionError("no native terminal")))
    return root


@pytest.mark.parametrize("result", ["sent", "unknown", "unavailable"])
async def test_process_start_is_not_reported_as_an_opened_session(launches, program, monkeypatch, result):
    _, store, row = launches
    monkeypatch.setattr(desktop, "_OPEN_SECONDS", 0.5)
    row.prompt = "private first message\n\n"
    row.model = "not-for-terminal"
    row.account_dir = str(program / "host A")
    dispatch = AsyncMock(return_value=result)
    monkeypatch.setattr(system_terminal, "dispatch", dispatch)
    saved = await service.submit(store, row, language="en", focus=False)
    assert dispatch.await_count == 1
    assert dispatch.await_args.args == (layout.executable(program, "aiteam-host"), row.id)
    assert set(dispatch.await_args.kwargs) == {"deadline", "focus"}
    assert not dispatch.await_args.kwargs["focus"]
    assert saved.detail["terminal_entry"] is True
    assert saved.opened_at is None
    if result == "unavailable":
        assert saved.status == "manual" and saved.actual_where == "manual"
        command = views.view(saved, "zh").manual_command
        assert shlex.split(command) == [str(layout.executable(program, "aiteam-app")), "launch", "--manual", row.id]
        assert "图形终端" in views.view(saved, "zh").notice
        assert await store.claim_open(row.id, manual=True)
    else:
        assert saved.status == "unknown" and saved.actual_where == "terminal"
        assert not views.view(saved, "en").manual_command
        assert await store.claim_open(row.id)
    assert (await store.get(row.id)).status == "opened"


@pytest.mark.parametrize("late", ["opened", "arrived", "failed"])
async def test_terminal_ack_and_hook_arrival_keep_distinct_evidence(launches, program, monkeypatch, late):
    _, store, row = launches

    async def dispatch(entry, key, **kwargs):
        claimed = await store.claim_open(key)
        assert claimed.status == "opened"
        if late == "arrived":
            from aiteam.clock import utc_now
            await store.bind(host="codex", session_id=str(uuid4()), launch_id=key, cwd=row.cwd, at=utc_now())
        elif late == "failed":
            await store.fail_open(key, "host_start_failed")
        return "sent"

    monkeypatch.setattr(system_terminal, "dispatch", dispatch)
    saved = await service.submit(store, row, language="zh", focus=False)
    assert saved.status == late and saved.opened_at is not None
    assert bool(saved.arrived_at) == (late == "arrived")
    if late == "failed":
        assert "宿主" in views.view(saved, "zh").notice


async def test_forced_orca_never_probes_or_opens_a_different_backend(launches, program, monkeypatch):
    _, store, row = launches
    forced = SessionLaunch(host="codex", project_id="p", cwd=row.cwd, prompt="hello", where="orca")
    declined = await service.submit(store, forced, language="zh", focus=False)
    assert declined.status == "failed" and declined.reason == "platform_unsupported"
    system_terminal.dispatch.assert_not_awaited()
    probe = AsyncMock(return_value=False)
    monkeypatch.setattr(system_terminal, "available", probe)
    assert await windows.availability() == {
        "manual": None, "orca": "platform_unsupported", "terminal": "terminal_unavailable",
    }


def test_manual_on_windows_identifies_powershell_and_quotes_one_absolute_command(program, monkeypatch):
    key = str(uuid4())
    monkeypatch.setattr(desktop.sys, "platform", "win32")
    monkeypatch.setattr(desktop.shutil, "which", lambda _name: None)
    manual = desktop._manual(program, key)
    literal = str(layout.executable(program, "aiteam-app")).replace("'", "''")
    assert manual.detail["command"] == f"& '{literal}' launch --manual {key}"
    assert manual.detail["powershell"]


def test_manual_option_resumes_the_original_record_without_submitting_a_second_launch(program, monkeypatch):
    from aiteam.api.session_launch import open_session
    from aiteam.cli.commands import launch_cmd

    key = str(uuid4())
    calls = []
    monkeypatch.setattr(launch_cmd, "_post_launch", lambda *_: pytest.fail("no HTTP launch"))
    monkeypatch.setattr(open_session, "run_session", lambda item, manual: calls.append((item, manual)) or 7)
    runner = CliRunner()
    result = runner.invoke(app, ["launch", "--manual", key])
    assert result.exit_code == 7 and calls == [(key, True)]
    assert runner.invoke(app, ["launch", "codex", "--prompt", "extra", "--manual", key]).exit_code != 0
    assert runner.invoke(app, ["launch", "--manual", key, "--model", "other"]).exit_code != 0
    assert calls == [(key, True)]


def test_open_session_uses_the_bound_program_without_the_window_or_service(program, monkeypatch):
    from aiteam.api.session_launch import open_session

    key = str(uuid4())
    version = program / "versions/one"
    monkeypatch.setattr(layout, "running_version", lambda: version)
    monkeypatch.setattr(host.install, "bound_environment", lambda root: {} if root == program else pytest.fail())
    monkeypatch.setattr(open_session, "run_session", lambda value: 7 if value == key else pytest.fail())
    monkeypatch.setattr(host, "_open_window", lambda *_: pytest.fail("no new window"))
    assert host.main(["open-session", key]) == 7
    assert host.main(["open-session", key, "extra"]) != 0
