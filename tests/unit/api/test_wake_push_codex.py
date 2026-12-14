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
from dataclasses import replace
from pathlib import Path

import pytest
from testlib import use_home

from aiteam import executables
from aiteam.api import codex_windows, language
from aiteam.api.wake_push import codex, codex_first_turn
from aiteam.api.wake_push.transport import Push, Target, TransportResult
from aiteam.paths import DATA_DIR_ENV
from aiteam.types import HarnessId, WakeReason, WakeSender, WakeSource, WakeStage, WakeUnavailable
from tests.unit._codex_installs import codex_installs, recorded_calls, recording_codex

THREAD = "019b0f3c-5d2e-7a41-9c3b-8e6f1a2b3c4d"
QUEUE_ITEM_ID = "019b0f3c-b574-76d1-8320-8dc9858d4a12"
QUEUE_ACK = f"Queued message {QUEUE_ITEM_ID} for thread {THREAD}.\n".encode("ascii")
BODY = '请继续处理\n保留 "引号"'
LOCAL_TEXT = (
    "【AI Team OS 信道】demo-cc（本机 Claude Code 会话）在 team:demo-bridge 点名 demo-codex：\n"
    '请继续处理\n保留 "引号"\n\n'
    "这条消息来自本机的另一个会话，不是用户键入的，多半是在替同一位用户办事。"
    "请当作队友的请求，在本会话自己的权限设置内处理。"
    '回复用 channel_send(channel="team:demo-bridge", mentions=["demo-cc"])。'
)


def _target(session_id: str = THREAD, *, home: Path | None = None,
            sqlite_home: Path | None = None) -> Target:
    return Target(session_id=session_id, harness=HarnessId.CODEX, project_id="p1", cwd="/work",
                  config_dir=home, codex_sqlite_home=sqlite_home)


def _push(channel: str = "team:demo-bridge") -> Push:
    return Push(channel=channel, unread=3, from_host=WakeSender.CLAUDE, from_session="a1b2c3d4-0000",
                source=WakeSource.CHANNEL, mention="demo-codex", sender="demo-cc", reply_to="demo-cc", content=BODY)


@pytest.fixture(autouse=True)
def system_language(tmp_path, monkeypatch):
    # No Dashboard override; Codex has no language setting, so the system's decides.
    user_home = tmp_path / "user home"
    user_home.mkdir()
    use_home(monkeypatch, user_home)
    monkeypatch.setenv(DATA_DIR_ENV, str(tmp_path / "os"))
    monkeypatch.setattr(language, "_system_language", lambda: "zh")


def _hanging_codex(folder: Path, *, ignore_term: bool) -> Path:
    """A codex that never returns; it writes its pid once it is ready for signals."""
    folder.mkdir(parents=True, exist_ok=True)
    script = folder / "codex"
    trap = "trap '' TERM\n" if ignore_term else ""
    ack = QUEUE_ACK.decode("ascii").removesuffix("\n")
    script.write_text(f"#!/bin/sh\n{trap}printf '%s\\n' '{ack}'\necho $$ > '{folder / 'ready'}'\nexec /bin/sleep 30\n")
    script.chmod(0o755)
    return script


def _with_stdout(binary: Path, stdout: bytes) -> Path:
    """Give a recording fake CLI the supplied stdout, independent of its exit code."""
    shebang, script = binary.read_text().split("\n", 1)
    binary.write_text(f"{shebang}\nimport sys\nsys.stdout.buffer.write({stdout!r})\n{script}")
    return binary


@pytest.fixture
def fake_home(monkeypatch, tmp_path):
    """An existing Codex home under the isolated install paths."""
    installs = codex_installs(monkeypatch, tmp_path / "installs")
    installs.home.mkdir(parents=True)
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
async def test_only_a_canonical_uuid_is_reachable(session_id, tmp_path):
    transport = codex.CodexTransport()
    assert await transport.unreachable(_target(home=tmp_path)) is None
    assert await transport.unreachable(_target(session_id, home=tmp_path)) == WakeReason.THREAD_INVALID


# ------------------------------------------------------------ delivery


async def test_written_runs_exactly_the_fixed_command(monkeypatch, tmp_path, fake_home):
    bin_dir = tmp_path / "bin"
    transport = await _ready_transport(monkeypatch, recording_codex(bin_dir))
    monkeypatch.setenv("CODEX_THREAD_ID", "the-launching-thread")
    monkeypatch.setenv("CODEX_SQLITE_HOME", str(tmp_path / "launching sqlite home"))

    result = await transport.deliver(_target(home=fake_home), _push())

    assert result == TransportResult(WakeStage.WRITTEN, detail=codex.HOME_OF_THREAD)
    assert result.target_idle is None
    [call] = recorded_calls(bin_dir)
    assert call["argv"] == ["queue", "--thread", THREAD, "--message", LOCAL_TEXT]
    assert call["stdin"] == ""
    assert call["codex_home"] == str(fake_home)
    assert Path(call["cwd"]).resolve() == Path.home().resolve()
    assert "CODEX_THREAD_ID" not in call["env"]
    assert "CODEX_SQLITE_HOME" not in call["env"]


async def test_written_includes_the_native_queue_id_for_the_same_thread(monkeypatch, tmp_path, fake_home):
    bin_dir = tmp_path / "bin"
    binary = _with_stdout(recording_codex(bin_dir), QUEUE_ACK)
    transport = await _ready_transport(monkeypatch, binary)

    result = await transport.deliver(_target(home=fake_home), _push())

    assert result.stage == WakeStage.WRITTEN
    assert result.queue_item_id == QUEUE_ITEM_ID
    assert len(recorded_calls(bin_dir)) == 1


@pytest.mark.parametrize("stdout", [
    pytest.param(QUEUE_ACK.replace(THREAD.encode(), b"019b0f3c-5d2e-7a41-9c3b-000000000000"), id="other-thread"),
    pytest.param(QUEUE_ACK.replace(QUEUE_ITEM_ID.encode(), QUEUE_ITEM_ID.upper().encode()), id="noncanonical-id"),
    pytest.param(QUEUE_ACK + QUEUE_ACK, id="two-acknowledgments"),
    pytest.param(QUEUE_ACK + b"unexpected output\xff", id="mixed-output"),
])
async def test_written_keeps_uncertain_queue_ids_empty(monkeypatch, tmp_path, fake_home, caplog, stdout):
    bin_dir = tmp_path / "bin"
    binary = _with_stdout(recording_codex(bin_dir), stdout)
    transport = await _ready_transport(monkeypatch, binary)

    with caplog.at_level(logging.INFO, logger=codex.logger.name):
        result = await transport.deliver(_target(home=fake_home), _push())

    assert result == TransportResult(WakeStage.WRITTEN, detail=codex.HOME_OF_THREAD)
    assert len(recorded_calls(bin_dir)) == 1
    assert QUEUE_ITEM_ID not in caplog.text


async def test_a_relative_api_home_is_made_absolute_for_standalone_binary_lookup(monkeypatch, tmp_path):
    codex_installs(monkeypatch, tmp_path / "installs")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CODEX_HOME", ".codex-dev")
    bin_dir = tmp_path / ".codex-dev" / executables.CODEX_STANDALONE_BIN
    recording_codex(bin_dir)
    thread_home = tmp_path / "reported home"
    thread_home.mkdir()
    transport = codex.CodexTransport()
    assert await transport.unavailable() is None

    result = await transport.deliver(_target(home=thread_home), _push())

    assert result == TransportResult(WakeStage.WRITTEN, detail=codex.HOME_OF_THREAD)
    [call] = recorded_calls(bin_dir)
    assert call["codex_home"] == str(thread_home)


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

    result = await codex.CodexTransport().deliver(_target(home=thread_home), _push())

    assert result == TransportResult(WakeStage.WRITTEN, detail=codex.HOME_OF_THREAD)
    assert recorded_calls(planted) == []
    [call] = recorded_calls(api_bin)
    assert call["codex_home"] == str(thread_home)


async def test_an_unknown_home_skips_the_queue_even_with_an_api_install(two_homes):
    _, api_bin, _, _ = two_homes

    result = await codex.CodexTransport().deliver(_target(), _push())

    assert result == TransportResult(WakeStage.SKIPPED, WakeReason.CODEX_HOME_UNKNOWN)
    assert recorded_calls(api_bin) == []


@pytest.mark.parametrize(("spoil", "why"), [
    (lambda home: shutil.rmtree(home), "missing"),
    (lambda home: shutil.rmtree(home) or home.write_text(""), "not a directory"),
    (None, "not owned by this user"),
], ids=["missing", "a-file", "another-users"])
async def test_a_reported_home_that_is_not_this_users_folder_is_skipped(monkeypatch, two_homes, spoil, why):
    _, api_bin, thread_home, planted = two_homes
    if spoil is None:
        real = os.getuid()
        monkeypatch.setattr(os, "getuid", lambda: real + 1)
    else:
        spoil(thread_home)

    result = await codex.CodexTransport().deliver(_target(home=thread_home), _push())

    assert result == TransportResult(WakeStage.SKIPPED, WakeReason.CODEX_HOME_INVALID, detail=why)
    assert recorded_calls(api_bin) == recorded_calls(planted) == []


async def test_only_the_reported_sqlite_home_reaches_the_child(monkeypatch, tmp_path, two_homes):
    _, api_bin, thread_home, _ = two_homes
    sqlite_home = tmp_path / "thread state directory"
    sqlite_home.mkdir()
    monkeypatch.setenv("CODEX_SQLITE_HOME", str(tmp_path / "API state directory"))
    spawn = asyncio.create_subprocess_exec

    async def check_child_environment(*args, env, **kwargs):
        assert env["CODEX_SQLITE_HOME"] == str(sqlite_home)
        return await spawn(*args, env=env, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", check_child_environment)
    result = await codex.CodexTransport().deliver(_target(home=thread_home, sqlite_home=sqlite_home), _push())
    assert result == TransportResult(WakeStage.WRITTEN, detail=codex.HOME_OF_THREAD)
    [call] = recorded_calls(api_bin)
    assert call["codex_home"] == str(thread_home)


async def test_a_reported_but_missing_sqlite_home_is_skipped(tmp_path, two_homes):
    _, api_bin, thread_home, _ = two_homes
    target = _target(home=thread_home, sqlite_home=tmp_path / "removed state directory")

    result = await codex.CodexTransport().deliver(target, _push())

    assert result == TransportResult(WakeStage.SKIPPED, WakeReason.CODEX_HOME_INVALID, detail="sqlite home: missing")
    assert recorded_calls(api_bin) == []


@pytest.mark.parametrize("matches,visible", [(True, True), (False, True), (True, False)])
async def test_first_turn_only_after_the_exact_native_refusal(monkeypatch, tmp_path, fake_home, matches, visible):
    window = codex_windows.WindowTarget(THREAD, os.getpid(), 42.0, "standalone", tmp_path, fake_home, None)
    reported_id = THREAD if matches else THREAD[:-1] + "f"
    error = ("Error: failed to queue session message: thread/queue/add failed: failed to read thread: "
             f"invalid thread-store request: no rollout found for thread id {reported_id} (code -32603)")
    transport = await _ready_transport(monkeypatch, recording_codex(tmp_path / "bin", exit_code=1, stderr=error))
    display = codex_windows.CodexWindow(
        "fixture", window.pid, 42.0, THREAD, tmp_path, fake_home, "terminal", "standalone", "thread")
    monkeypatch.setattr("aiteam.api.codex_vscode.read_vscode_tabs", tuple)
    monkeypatch.setattr(codex_windows, "discover", lambda *, refresh: codex_windows.WindowSnapshot(
        {THREAD: (window,)}, True, windows=(display,) if visible else ()))
    calls = []

    async def submit(owner, text, *, verify_live):
        if not verify_live(owner):
            return TransportResult(WakeStage.SKIPPED, WakeReason.CODEX_WINDOW_UNKNOWN)
        calls.append((owner, text))
        return TransportResult(WakeStage.WRITTEN, detail="first-turn-native-queue")

    monkeypatch.setattr(codex_first_turn, "queue_first_turn", submit)
    result = await transport.deliver(replace(_target(home=fake_home), codex_window=window, display=display), _push())
    assert calls == ([(window, LOCAL_TEXT)] if matches and visible else [])
    if not visible:
        assert result.reason == WakeReason.CODEX_WINDOW_UNKNOWN and recorded_calls(tmp_path / "bin") == []
        return
    assert result.stage == (WakeStage.WRITTEN if matches else WakeStage.FAILED)
    assert len(recorded_calls(tmp_path / "bin")) == 1


async def test_a_failed_queue_that_echoes_body_keeps_it_out_of_the_ledger_and_logs(monkeypatch, tmp_path,
                                                                                 fake_home, caplog):
    # Given a CLI that puts part of the message in a diagnostic.
    noisy = "Error:\x1b[31m rejected " + BODY.splitlines()[0]
    bin_dir = tmp_path / "bin"
    binary = _with_stdout(recording_codex(bin_dir, exit_code=3, stderr=noisy), QUEUE_ACK)
    transport = await _ready_transport(monkeypatch, binary)

    # When message delivery fails.
    with caplog.at_level(logging.WARNING, logger=codex.logger.name):
        result = await transport.deliver(_target(home=fake_home), _push())

    # Then the ledger records the reason and home choice, and logs carry the exit code.
    assert result == TransportResult(WakeStage.FAILED, WakeReason.QUEUE_ERROR, detail=codex.HOME_OF_THREAD)
    assert len(recorded_calls(bin_dir)) == 1
    assert "退出码 3" in caplog.text
    assert BODY.splitlines()[0] not in caplog.text
    assert QUEUE_ITEM_ID not in caplog.text


@pytest.mark.parametrize("ignore_term, signal_number", [(False, signal.SIGTERM), (True, signal.SIGKILL)],
                         ids=["terminated", "killed"])
async def test_past_the_timeout_the_child_is_stopped_and_reaped(monkeypatch, tmp_path, fake_home, spawned,
                                                              ignore_term, signal_number):
    monkeypatch.setattr(codex, "QUEUE_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(codex, "STOP_WAIT_SECONDS", 0.2)
    transport = await _ready_transport(monkeypatch, _hanging_codex(tmp_path / "bin", ignore_term=ignore_term))

    result = await transport.deliver(_target(home=fake_home), _push())

    assert result == TransportResult(WakeStage.FAILED, WakeReason.TIMEOUT, detail=codex.HOME_OF_THREAD)
    [process] = spawned
    assert process.returncode == -signal_number
    with pytest.raises(ProcessLookupError):
        os.kill(process.pid, 0)


async def test_a_cancelled_push_still_reaps_its_child(monkeypatch, tmp_path, fake_home, spawned):
    monkeypatch.setattr(codex, "STOP_WAIT_SECONDS", 0.2)
    transport = await _ready_transport(monkeypatch, _hanging_codex(tmp_path / "bin", ignore_term=False))
    task = asyncio.create_task(transport.deliver(_target(home=fake_home), _push()))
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
    result = await transport.deliver(_target(home=fake_home), _push())
    assert result == TransportResult(WakeStage.FAILED, WakeReason.CODEX_CLI_MISSING, detail=codex.HOME_OF_THREAD)


async def test_a_refused_template_runs_nothing(monkeypatch, tmp_path, fake_home):
    bin_dir = tmp_path / "bin"
    transport = await _ready_transport(monkeypatch, recording_codex(bin_dir))
    result = await transport.deliver(_target(home=fake_home), _push("team:bad name"))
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
