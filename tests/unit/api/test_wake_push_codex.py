"""The Codex transport (aiteam.api.wake_push.codex) against a fake ``codex`` in a scratch folder.

The fake is found through the real lookup (AITEAM_CODEX_BINARY): no test ever runs
a real ``codex``, so no real thread is queued into.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import signal
import sys
from pathlib import Path

import pytest

from aiteam import executables
from aiteam.api import language
from aiteam.api.wake_push import codex, template
from aiteam.api.wake_push.transport import Push, Target, TransportResult
from aiteam.paths import DATA_DIR_ENV
from aiteam.storage.wake_push import DETAIL_MAX_CHARS
from aiteam.types import HarnessId, WakeReason, WakeSender, WakeSource, WakeStage, WakeUnavailable
from tests.unit._codex_installs import codex_installs, recorded_calls, recording_codex

THREAD = "019b0f3c-5d2e-7a41-9c3b-8e6f1a2b3c4d"


def _target(session_id: str = THREAD) -> Target:
    return Target(session_id=session_id, harness=HarnessId.CODEX, project_id="p1", cwd="/work", config_dir=None)


def _push(channel: str = "team:demo-bridge") -> Push:
    return Push(channel=channel, unread=3, from_host=WakeSender.CLAUDE, from_session="a1b2c3d4-0000",
                source=WakeSource.CHANNEL)


@pytest.fixture(autouse=True)
def system_language(tmp_path, monkeypatch):
    # No Dashboard override; Codex has no language setting, so the system's decides.
    monkeypatch.setenv(DATA_DIR_ENV, str(tmp_path / "os"))
    monkeypatch.setattr(language, "_system_language", lambda: "zh")


def _text(push: Push) -> str:
    """What the template gives for ``push`` in the system language above."""
    return template.render(push.channel, push.unread, push.from_host, template.display_number(push.from_session), "zh")


def _hanging_codex(folder: Path, *, ignore_term: bool) -> Path:
    """A codex that never returns; it writes its pid once it is ready for signals."""
    folder.mkdir(parents=True, exist_ok=True)
    script = folder / "codex"
    trap = "trap '' TERM\n" if ignore_term else ""
    script.write_text(f"#!/bin/sh\n{trap}echo $$ > '{folder / 'ready'}'\nexec /bin/sleep 30\n")
    script.chmod(0o755)
    return script


@pytest.fixture
def fake_home(monkeypatch, tmp_path):
    """A Codex home of the test's own: no fallback lookup reaches a real install."""
    installs = codex_installs(monkeypatch, tmp_path / "installs")
    monkeypatch.setenv("CODEX_HOME", str(installs.home))
    return installs.home


async def _ready_transport(monkeypatch, binary: Path) -> codex.CodexTransport:
    monkeypatch.setenv(executables.CODEX_ENV, str(binary))
    transport = codex.CodexTransport()
    assert await transport.unavailable() is None
    return transport


@pytest.fixture
def spawned(monkeypatch):
    """Every child the transport starts, in order; it is handed over once the child says it is ready."""
    real = asyncio.create_subprocess_exec
    children: list[asyncio.subprocess.Process] = []

    async def spy(program, *args, **kwargs):
        process = await real(program, *args, **kwargs)
        ready = Path(program).parent / "ready"
        if Path(program).read_text().startswith("#!/bin/sh"):
            for _ in range(500):
                if ready.exists() and ready.read_text().strip():
                    break
                await asyncio.sleep(0.01)
        children.append(process)
        return process

    monkeypatch.setattr(codex.asyncio, "create_subprocess_exec", spy)
    return children


# ------------------------------------------------------------ availability


async def test_a_found_codex_makes_the_side_available(monkeypatch, tmp_path, fake_home):
    await _ready_transport(monkeypatch, recording_codex(tmp_path / "bin"))


async def test_no_codex_installed_is_codex_cli_missing(fake_home):
    assert await codex.CodexTransport().unavailable() == WakeUnavailable.CODEX_CLI_MISSING


async def test_an_invalid_override_is_codex_cli_missing_and_says_why(monkeypatch, fake_home, caplog):
    monkeypatch.setenv(executables.CODEX_ENV, "relative/codex")
    with caplog.at_level(logging.WARNING, logger=codex.logger.name):
        assert await codex.CodexTransport().unavailable() == WakeUnavailable.CODEX_CLI_MISSING
    assert executables.CODEX_ENV in caplog.text


@pytest.mark.parametrize("platform", ["win32", "cygwin", "freebsd14"])
async def test_an_unverified_platform_is_unsupported(monkeypatch, tmp_path, fake_home, platform):
    monkeypatch.setenv(executables.CODEX_ENV, str(recording_codex(tmp_path / "bin")))
    monkeypatch.setattr(sys, "platform", platform)
    assert await codex.CodexTransport().unavailable() == "platform_unsupported"


# ------------------------------------------------------------ reachability


@pytest.mark.parametrize("session_id", [
    THREAD.upper(), THREAD.replace("-", ""), "{" + THREAD + "}", "urn:uuid:" + THREAD,
    "my-thread", "--resume", "", " " + THREAD,
], ids=["upper", "no-hyphens", "braces", "urn", "name", "option", "empty", "blank"])
async def test_only_a_canonical_uuid_is_reachable(session_id):
    transport = codex.CodexTransport()
    assert await transport.unreachable(_target()) is None
    assert await transport.unreachable(_target(session_id)) == WakeReason.THREAD_INVALID


# ------------------------------------------------------------ delivery


async def test_written_runs_exactly_the_fixed_command(monkeypatch, tmp_path, fake_home):
    bin_dir = tmp_path / "bin"
    transport = await _ready_transport(monkeypatch, recording_codex(bin_dir))
    monkeypatch.setenv("CODEX_THREAD_ID", "the-launching-thread")

    result = await transport.deliver(_target(), _push())

    assert result == TransportResult(WakeStage.WRITTEN, detail=codex.HOME_OF_API)
    [call] = recorded_calls(bin_dir)
    assert call["argv"] == ["queue", "--thread", THREAD, "--message", _text(_push())]
    assert call["argv"][-1].startswith("【来自 AI Team OS-claude-a1b2】")
    assert call["stdin"] == ""
    assert call["codex_home"] == str(fake_home)
    assert Path(call["cwd"]).resolve() == Path.home().resolve()
    assert "CODEX_THREAD_ID" not in call["env"]


async def test_a_relative_codex_home_is_fixed_to_one_absolute_folder(monkeypatch, tmp_path):
    # The standalone install in CODEX_HOME=.codex-dev, read from the API's folder; the
    # child runs elsewhere, so the program and the home it is given must both be absolute.
    codex_installs(monkeypatch, tmp_path / "installs")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CODEX_HOME", ".codex-dev")
    bin_dir = tmp_path / ".codex-dev" / executables.CODEX_STANDALONE_BIN
    recording_codex(bin_dir)
    transport = codex.CodexTransport()
    assert await transport.unavailable() is None

    result = await transport.deliver(_target(), _push())

    assert result == TransportResult(WakeStage.WRITTEN, detail=codex.HOME_OF_API)
    [call] = recorded_calls(bin_dir)
    assert call["codex_home"] == str(tmp_path / ".codex-dev")


def _thread_target(home: Path) -> Target:
    return Target(session_id=THREAD, harness=HarnessId.CODEX, project_id="p1", cwd="/work", config_dir=home)


@pytest.fixture
def two_homes(monkeypatch, tmp_path):
    """The API's Codex home with a standalone codex in it, and a thread's own home with a planted one."""
    installs = codex_installs(monkeypatch, tmp_path / "installs")
    monkeypatch.setenv("CODEX_HOME", str(installs.home))
    api_bin = installs.home / executables.CODEX_STANDALONE_BIN
    thread_home = tmp_path / "thread home"
    planted = thread_home / executables.CODEX_STANDALONE_BIN
    recording_codex(api_bin)
    recording_codex(planted)
    return installs.home, api_bin, thread_home, planted


async def test_a_reported_home_is_only_the_childs_codex_home_never_where_the_program_comes_from(two_homes):
    # codex queue writes <home>/queue_1.sqlite, so the thread's own home goes to the child;
    # the program is the one the API's environment finds, so a reported path picks nothing to run.
    _, api_bin, thread_home, planted = two_homes

    result = await codex.CodexTransport().deliver(_thread_target(thread_home), _push())

    assert result == TransportResult(WakeStage.WRITTEN, detail=codex.HOME_OF_THREAD)
    assert recorded_calls(planted) == []
    [call] = recorded_calls(api_bin)
    assert call["codex_home"] == str(thread_home)


@pytest.mark.parametrize(("spoil", "why"), [
    (lambda home: shutil.rmtree(home), "missing"),
    (lambda home: shutil.rmtree(home) or home.write_text(""), "not a directory"),
    (None, "not owned by this user"),
], ids=["missing", "a-file", "another-users"])
async def test_a_reported_home_that_is_not_this_users_folder_falls_back_to_the_apis(monkeypatch, two_homes,
                                                                                   spoil, why):
    api_home, api_bin, thread_home, planted = two_homes
    if spoil is None:
        real = os.getuid()
        monkeypatch.setattr(os, "getuid", lambda: real + 1)
    else:
        spoil(thread_home)

    result = await codex.CodexTransport().deliver(_thread_target(thread_home), _push())

    assert result == TransportResult(WakeStage.WRITTEN, detail=f"codex_home=api (reported home {why})")
    [call] = recorded_calls(api_bin)
    assert call["codex_home"] == str(api_home)


async def test_a_non_zero_exit_is_queue_error_with_a_clean_excerpt_as_its_detail(monkeypatch, tmp_path, fake_home,
                                                                                caplog):
    noisy = "Error:\x1b[31m thread not found\r\n" + "x" * 500
    transport = await _ready_transport(monkeypatch, recording_codex(tmp_path / "bin", exit_code=3, stderr=noisy))

    with caplog.at_level(logging.WARNING, logger=codex.logger.name):
        result = await transport.deliver(_target(), _push())

    assert (result.stage, result.reason) == (WakeStage.FAILED, WakeReason.QUEUE_ERROR)
    assert result.detail == f"{codex.HOME_OF_API}; {codex.stderr_excerpt(noisy.encode())}"[:DETAIL_MAX_CHARS]
    assert result.detail.startswith("codex_home=api; Error: [31m thread not found x")
    assert len(result.detail) == DETAIL_MAX_CHARS
    assert not any(ord(char) < 32 for char in result.detail)
    assert "退出码 3" in caplog.text and "thread not found" not in caplog.text  # the detail lives in the ledger


@pytest.mark.parametrize("ignore_term, signal_number", [(False, signal.SIGTERM), (True, signal.SIGKILL)],
                         ids=["terminated", "killed"])
async def test_past_the_timeout_the_child_is_stopped_and_reaped(monkeypatch, tmp_path, fake_home, spawned,
                                                              ignore_term, signal_number):
    monkeypatch.setattr(codex, "QUEUE_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(codex, "STOP_WAIT_SECONDS", 0.2)
    transport = await _ready_transport(monkeypatch, _hanging_codex(tmp_path / "bin", ignore_term=ignore_term))

    result = await transport.deliver(_target(), _push())

    assert result == TransportResult(WakeStage.FAILED, WakeReason.TIMEOUT, detail=codex.HOME_OF_API)
    [process] = spawned
    assert process.returncode == -signal_number
    with pytest.raises(ProcessLookupError):
        os.kill(process.pid, 0)


async def test_a_cancelled_push_still_reaps_its_child(monkeypatch, tmp_path, fake_home, spawned):
    monkeypatch.setattr(codex, "STOP_WAIT_SECONDS", 0.2)
    transport = await _ready_transport(monkeypatch, _hanging_codex(tmp_path / "bin", ignore_term=False))
    task = asyncio.create_task(transport.deliver(_target(), _push()))
    for _ in range(500):
        if spawned:
            break
        await asyncio.sleep(0.01)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    [process] = spawned
    assert process.returncode == -signal.SIGTERM


async def test_a_codex_gone_since_it_was_found_is_codex_cli_missing(monkeypatch, tmp_path, fake_home):
    binary = recording_codex(tmp_path / "bin")
    transport = await _ready_transport(monkeypatch, binary)
    binary.unlink()
    result = await transport.deliver(_target(), _push())
    assert result == TransportResult(WakeStage.FAILED, WakeReason.CODEX_CLI_MISSING, detail=codex.HOME_OF_API)


async def test_a_refused_template_runs_nothing(monkeypatch, tmp_path, fake_home):
    bin_dir = tmp_path / "bin"
    transport = await _ready_transport(monkeypatch, recording_codex(bin_dir))
    over_80 = _push("team:" + "x" * 76)
    result = await transport.deliver(_target(), over_80)
    assert result == TransportResult(WakeStage.SKIPPED, WakeReason.TEMPLATE_INVALID)
    assert recorded_calls(bin_dir) == []


async def test_a_thread_id_that_is_not_a_uuid_never_reaches_the_command_line(monkeypatch, tmp_path, fake_home):
    bin_dir = tmp_path / "bin"
    transport = await _ready_transport(monkeypatch, recording_codex(bin_dir))
    result = await transport.deliver(_target("my-thread"), _push())
    assert result == TransportResult(WakeStage.SKIPPED, WakeReason.THREAD_INVALID)
    assert recorded_calls(bin_dir) == []


def test_the_module_exports_its_transport_for_the_registry():
    assert isinstance(codex.TRANSPORT, codex.CodexTransport)
