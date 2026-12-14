"""Codex host lifetime and quiet writes through the channel's public faces."""

import os
import select
import shutil
import subprocess
import sys
from datetime import timedelta
from unittest.mock import Mock

import psutil
import pytest

from aiteam.api import codex_windows, session_presence
from aiteam.api.routes import notices
from aiteam.api.wake_push import entry
from aiteam.clock import utc_now
from aiteam.types import HarnessId

from ..identity.world import cc_session, codex_thread


async def test_open_window_keeps_its_name_and_receives_after_twenty_idle_hours(wake):
    # Given an open Codex window with no recent activity.
    thread = codex_thread("2468aaaabbbb")
    name = await wake.codex_session(thread)
    leader, = await wake.repo.find_session_leaders(thread)
    await wake.repo.update_agent(leader.id, last_active_at=utc_now() - timedelta(hours=20))

    # When a sender checks its address and sends a mention.
    assert (await wake.roster())[0]["presence"] == "present"
    response = await wake.send([name])
    await wake.settled()

    # Then it still holds the address and is the only target.
    assert response.json()["unheld"] == []
    assert wake.delivered_to(HarnessId.CODEX) == [thread]


async def test_unspoken_window_is_addressable_in_its_registered_project_only(wake):
    # Given two windows without any hook events, one in a nested registered project.
    thread = codex_thread("5412aaaabbbb")
    nested = wake.root / "nested"
    nested.mkdir()
    await wake.repo.create_project(name="nested", root_path=str(nested))
    wake.open_codex_window(thread, home=wake.tmp_path)
    wake.open_codex_window(codex_thread("5555aaaabbbb"), home=wake.tmp_path, cwd=nested)

    # When the caller looks up and mentions the only window of this project.
    [window] = await wake.roster()
    assert window["presence"] == "present"
    [historical] = await wake.roster(include_history=True)
    assert historical["last_active_at"] is None
    assert historical["base_name"] == window["name"]
    response = await wake.send([window["name"]])
    await wake.settled()

    # Then it receives a single push and its name survives the first real hook.
    assert response.json()["unheld"] == []
    assert wake.delivered_to(HarnessId.CODEX) == [thread]
    assert await wake.codex_session(thread) == window["name"]


def test_a_transient_command_shell_is_not_the_thread_host(monkeypatch):
    host = Mock(spec=psutil.Process)
    host.pid = 307
    host.name.return_value = "codex"
    shell = Mock(spec=psutil.Process)
    shell.name.return_value = "zsh"
    shell.parent.return_value = host
    monkeypatch.setattr(psutil, "Process", lambda pid: shell)
    monkeypatch.setattr(codex_windows, "codex_process_start", lambda process: 1234.5)
    assert session_presence.codex_host_process(308) == (307, 1234.5)
    host.name.return_value = "terminal"
    assert session_presence.codex_host_process(308) is None


@pytest.mark.parametrize("condition", ["daemon", "probe-failed", "live-host-without-writer"])
async def test_a_window_without_proof_is_not_pushed_or_reassigned(wake, monkeypatch, condition):
    thread = codex_thread("ef121212aaaa")
    await wake.codex_session(thread)
    await wake.declare(thread, codex=True, name="kept")
    name = "kept"
    if condition == "daemon":
        wake.windows[thread] = (codex_windows.WindowTarget(
            thread, 11, 4.0, "daemon", None, wake.tmp_path, None, window_unambiguous=False,
        ),)
    elif condition == "probe-failed":
        monkeypatch.setattr(codex_windows, "discover", lambda **_: codex_windows.WindowSnapshot({}, False))
    else:
        wake.windows.pop(thread)
        leader, = await wake.repo.find_session_leaders(thread)
        await wake.repo.update_agent(leader.id, codex_host_pid=os.getpid(),
                                     codex_host_started_at=codex_windows.codex_process_start(psutil.Process()))

    assert (await wake.roster(include_history=True))[0]["presence"] == "unknown"
    sender = cc_session("a234")
    await wake.cc_session(sender)
    reply = (await wake.send([name])).json()
    assert reply["unheld"][0]["status"] == "holder_unknown"
    assert reply["wake_skipped"][0]["reason"] == "codex_window_unknown"
    await wake.settled()
    assert not wake.delivered_to(HarnessId.CODEX)
    await wake.declare(sender, name="kept")
    assert (await wake.identity(thread)).declared_name == "kept"
    assert (await wake.identity(sender)).declared_name is None


@pytest.mark.parametrize("exited", [True, False], ids=["gone", "reused"])
async def test_old_process_releases_the_name_and_no_longer_gets_pushes(wake, exited):
    thread = codex_thread("1234aaaabbbb")
    await wake.codex_session(thread)
    await wake.declare(thread, codex=True, name="reviewer")
    name = "reviewer"
    leader, = await wake.repo.find_session_leaders(thread)
    start_marker = codex_windows.codex_process_start(psutil.Process())
    await wake.repo.update_agent(leader.id, codex_host_pid=2147483647 if exited else os.getpid(),
                                 codex_host_started_at=start_marker - 30)

    wake.windows.pop(thread)  # The old writer no longer owns this thread.
    assert (await wake.roster(include_history=True))[0]["presence"] == "absent"
    reply = await wake.send([name])
    await wake.settled()
    assert reply.status_code == 201, reply.text
    assert reply.json()["unheld"][0]["status"] == "holder_absent"
    [message] = await wake.get("/api/channels/team:identity/messages")
    assert message["mentions"] == [name]
    successor = cc_session("9999")
    await wake.cc_session(successor)
    await wake.send_as("cc", successor, [name])
    assert wake.outcome(name)[:2] == ("skipped", "no_candidate")
    assert not wake.delivered_to(HarnessId.CODEX)
    await wake.declare(successor, name="reviewer")
    assert (await wake.identity(successor)).declared_name == "reviewer"


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS psutil wall-clock correction")
@pytest.mark.parametrize("step", [1, -1, 3600, -3600], ids=["+1s", "-1s", "+1h", "-1h"])
async def test_running_codex_host_remains_present_after_a_clock_step(wake, tmp_path, monkeypatch, step):
    from psutil import _psosx

    if not hasattr(_psosx, "INIT_BOOT_TIME"):
        pytest.skip("this psutil version lacks the wall-clock correction")
    boot_time = _psosx.boot_time()
    monkeypatch.setattr(_psosx, "INIT_BOOT_TIME", boot_time)
    monkeypatch.setattr(_psosx, "boot_time", lambda: boot_time)
    host_binary = tmp_path / "codex-host"
    shutil.copyfile(psutil.Process().exe(), host_binary)
    host_binary.chmod(0o755)
    command = [str(host_binary), "-I", "-S", "-c", "import sys; print('ready', flush=True); sys.stdin.read()"]
    thread = codex_thread("3777aaaabbbb")
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as host:
        assert host.stdout is not None
        ready, _, _ = select.select([host.stdout], [], [], 10)
        assert ready and host.stdout.readline() == b"ready\n"
        await wake.codex("SessionStart", thread, source="startup", codex_parent_pid=host.pid)
        leader, = await wake.repo.find_session_leaders(thread)
        assert leader.codex_host_pid == host.pid
        assert host.poll() is None and psutil.Process(host.pid).status() != psutil.STATUS_ZOMBIE
        created = psutil.Process(host.pid).create_time()
        assert leader.codex_host_started_at == created
        roster = await wake.roster()
        assert roster[0]["presence"] == "present", roster
        monkeypatch.setattr(_psosx, "boot_time", lambda: boot_time + step)
        # The reporting process is real. Only psutil's lookup of the boot wall time is simulated.
        assert abs(psutil.Process(host.pid).create_time() - created) == abs(step)
        assert session_presence.codex_host_process(host.pid) == (host.pid, created)
        assert (await wake.roster())[0]["presence"] == "present"
    assert session_presence.codex_host_process(host.pid) is None
    wake.windows.pop(thread)  # The old writer no longer owns this thread.
    assert (await wake.roster(include_history=True))[0]["presence"] == "absent"


@pytest.mark.skipif(not psutil.LINUX, reason="Linux procfs process identity")
@pytest.mark.parametrize("legacy_psutil", [False, True], ids=["installed", "older-api"])
def test_linux_codex_process_start_is_independent_of_boot_wall_time(monkeypatch, legacy_psutil):
    from psutil import _pslinux

    if legacy_psutil:
        monkeypatch.setattr(psutil, "version_info", (5, 9, 8))
    current = psutil.Process()
    start_ticks = current._proc._parse_stat_file()["create_time"]
    expected = float(start_ticks) / _pslinux.CLOCK_TICKS
    assert codex_windows.codex_process_start(current) == expected
    boot_time = _pslinux.boot_time()
    monkeypatch.setattr(_pslinux, "boot_time", lambda: boot_time + 3600)
    assert codex_windows.codex_process_start(psutil.Process()) == expected


@pytest.mark.parametrize("activity", ["tool", "prompt"])
async def test_a_quiet_write_does_not_close_an_open_window(wake, monkeypatch, activity):
    thread = codex_thread("2345aaaabbbb")
    name = await wake.codex_session(thread)
    sender = cc_session("eeee")
    await wake.cc_session(sender)
    await wake.send_as("cc", sender, [name])
    assert wake.outcome(name)[0] == "written"

    now = utc_now()
    monkeypatch.setattr(session_presence, "utc_now", lambda: now + timedelta(minutes=9))
    assert (await session_presence.of(wake.store, await wake.identity(thread))) == "present"
    later = now + timedelta(minutes=11)
    for module in (session_presence, notices, entry):
        monkeypatch.setattr(module, "utc_now", lambda: later)
    assert (await session_presence.of(wake.store, await wake.identity(thread))) == "present"
    await wake.send_as("cc", sender, [name], channel="team:quiet")
    assert wake.outcome(name)[0] == "written"
    # The open window remains addressable, but its unconfirmed reminder has expired.
    assert wake.delivered_to(HarnessId.CODEX) == [thread, thread]
    first, second = wake.rows()
    assert not second["merged_into"]
    assert first["codex_wake_id"] != second["codex_wake_id"]
    if activity == "prompt":
        await wake.prompt(thread, host="codex")
    else:
        await wake.codex("PreToolUse", thread, tool_name="shell", tool_use_id="probe", tool_input={})
    assert (await session_presence.of(wake.store, await wake.identity(thread))) == "present"
