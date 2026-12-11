"""The Codex transport (aiteam.api.wake_push.codex) against a fake ``codex`` in a scratch folder.

The fake is found through the real lookup (AITEAM_CODEX_BINARY): no test ever runs
a real ``codex``, so no real thread is queued into.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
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
from tests.unit._codex_installs import codex_installs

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


def _fake_codex(folder: Path, *, exit_code: int = 0, stderr: str = "") -> Path:
    """A codex that records what it was run with into calls.jsonl beside it."""
    folder.mkdir(parents=True, exist_ok=True)
    script = folder / "codex"
    script.write_text(
        f"#!{sys.executable} -I\n"
        "import json, os, sys\n"
        "record = {'argv': sys.argv[1:], 'stdin': sys.stdin.read(), 'cwd': os.getcwd(),\n"
        "          'codex_home': os.environ.get('CODEX_HOME'), 'env': sorted(os.environ)}\n"
        f"with open({str(folder / 'calls.jsonl')!r}, 'a') as calls:\n"
        "    calls.write(json.dumps(record) + '\\n')\n"
        f"sys.stderr.write({stderr!r})\n"
        f"sys.exit({exit_code})\n",
    )
    script.chmod(0o755)
    return script


def _hanging_codex(folder: Path, *, ignore_term: bool) -> Path:
    """A codex that never returns; it writes its pid once it is ready for signals."""
    folder.mkdir(parents=True, exist_ok=True)
    script = folder / "codex"
    trap = "trap '' TERM\n" if ignore_term else ""
    script.write_text(f"#!/bin/sh\n{trap}echo $$ > '{folder / 'ready'}'\nexec /bin/sleep 30\n")
    script.chmod(0o755)
    return script


def _calls(folder: Path) -> list[dict]:
    path = folder / "calls.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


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
    await _ready_transport(monkeypatch, _fake_codex(tmp_path / "bin"))


async def test_no_codex_installed_is_codex_cli_missing(fake_home):
    assert await codex.CodexTransport().unavailable() == WakeUnavailable.CODEX_CLI_MISSING


async def test_an_invalid_override_is_codex_cli_missing_and_says_why(monkeypatch, fake_home, caplog):
    monkeypatch.setenv(executables.CODEX_ENV, "relative/codex")
    with caplog.at_level(logging.WARNING, logger=codex.logger.name):
        assert await codex.CodexTransport().unavailable() == WakeUnavailable.CODEX_CLI_MISSING
    assert executables.CODEX_ENV in caplog.text


@pytest.mark.parametrize("platform", ["win32", "cygwin", "freebsd14"])
async def test_an_unverified_platform_is_unsupported(monkeypatch, tmp_path, fake_home, platform):
    monkeypatch.setenv(executables.CODEX_ENV, str(_fake_codex(tmp_path / "bin")))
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
    transport = await _ready_transport(monkeypatch, _fake_codex(bin_dir))
    monkeypatch.setenv("CODEX_THREAD_ID", "the-launching-thread")

    result = await transport.deliver(_target(), _push())

    assert result == TransportResult(WakeStage.WRITTEN)
    [call] = _calls(bin_dir)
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
    _fake_codex(bin_dir)
    transport = codex.CodexTransport()
    assert await transport.unavailable() is None

    result = await transport.deliver(_target(), _push())

    assert result == TransportResult(WakeStage.WRITTEN)
    [call] = _calls(bin_dir)
    assert call["codex_home"] == str(tmp_path / ".codex-dev")


async def test_a_non_zero_exit_is_queue_error_with_a_clean_excerpt_as_its_detail(monkeypatch, tmp_path, fake_home,
                                                                                caplog):
    noisy = "Error:\x1b[31m thread not found\r\n" + "x" * 500
    transport = await _ready_transport(monkeypatch, _fake_codex(tmp_path / "bin", exit_code=3, stderr=noisy))

    with caplog.at_level(logging.WARNING, logger=codex.logger.name):
        result = await transport.deliver(_target(), _push())

    assert (result.stage, result.reason) == (WakeStage.FAILED, WakeReason.QUEUE_ERROR)
    assert result.detail == codex.stderr_excerpt(noisy.encode())
    assert result.detail.startswith("Error: [31m thread not found x") and len(result.detail) == DETAIL_MAX_CHARS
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

    assert result == TransportResult(WakeStage.FAILED, WakeReason.TIMEOUT)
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
    binary = _fake_codex(tmp_path / "bin")
    transport = await _ready_transport(monkeypatch, binary)
    binary.unlink()
    result = await transport.deliver(_target(), _push())
    assert result == TransportResult(WakeStage.FAILED, WakeReason.CODEX_CLI_MISSING)


async def test_a_refused_template_runs_nothing(monkeypatch, tmp_path, fake_home):
    bin_dir = tmp_path / "bin"
    transport = await _ready_transport(monkeypatch, _fake_codex(bin_dir))
    over_80 = _push("team:" + "x" * 76)
    result = await transport.deliver(_target(), over_80)
    assert result == TransportResult(WakeStage.SKIPPED, WakeReason.TEMPLATE_INVALID)
    assert _calls(bin_dir) == []


async def test_a_thread_id_that_is_not_a_uuid_never_reaches_the_command_line(monkeypatch, tmp_path, fake_home):
    bin_dir = tmp_path / "bin"
    transport = await _ready_transport(monkeypatch, _fake_codex(bin_dir))
    result = await transport.deliver(_target("my-thread"), _push())
    assert result == TransportResult(WakeStage.SKIPPED, WakeReason.THREAD_INVALID)
    assert _calls(bin_dir) == []


async def test_delivery_before_availability_runs_nothing(monkeypatch, tmp_path, fake_home):
    bin_dir = tmp_path / "bin"
    monkeypatch.setenv(executables.CODEX_ENV, str(_fake_codex(bin_dir)))
    result = await codex.CodexTransport().deliver(_target(), _push())
    assert result == TransportResult(WakeStage.FAILED, WakeReason.CODEX_CLI_MISSING)
    assert _calls(bin_dir) == []


def test_the_module_exports_its_transport_for_the_registry():
    assert isinstance(codex.TRANSPORT, codex.CodexTransport)
