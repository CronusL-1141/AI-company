"""Claude Code's wake push transport (design §5.2, §4.7 step 5) against a fake host.

The fake host is a session record in a scratch config folder and a unix socket this
test listens on. Nothing here touches a real session's socket: every record points
at a socket the test created, under a scratch folder of its own.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import tempfile
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from aiteam.api import cc_config_scope, language
from aiteam.api.wake_push import claude_code
from aiteam.api.wake_push.claude_code import TRANSPORT
from aiteam.api.wake_push.transport import Push, Target
from aiteam.paths import DATA_DIR_ENV
from aiteam.types import HarnessId, WakeReason, WakeSender, WakeSource, WakeStage, WakeUnavailable

SESSION = "5e55a0a0-0000-4000-8000-000000000001"
CHANNEL = "team:demo-bridge"
LOCAL_TEXT = (
    "[AI Team OS channel] demo-codex (a Codex session on this machine) mentioned demo-cc on team:demo-bridge:\n"
    'First line\n第二行 with "quotes"\n\n'
    'Reply with channel_send(channel="team:demo-bridge", mentions=["demo-codex"]).'
)


@pytest.fixture(autouse=True)
def english(tmp_path, monkeypatch):
    # No Dashboard override: a data folder of the test's own, without a settings file.
    (tmp_path / "os").mkdir()
    monkeypatch.setenv(DATA_DIR_ENV, str(tmp_path / "os"))
    monkeypatch.setattr(language, "_system_language", lambda: "en")


@pytest.fixture
def sock_dir() -> Iterator[Path]:
    # A unix socket path must stay under about 104 bytes on macOS: pytest's tmp_path can be longer.
    folder = Path(tempfile.mkdtemp(prefix="s4-", dir="/tmp"))
    yield folder
    shutil.rmtree(folder, ignore_errors=True)


@dataclass
class Inbox:
    """A listening socket that keeps every byte each connection sent."""

    path: Path
    received: list[bytes] = field(default_factory=list)
    done: asyncio.Event = field(default_factory=asyncio.Event)

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.received.append(await reader.read())
        writer.close()
        self.done.set()

    async def one(self) -> bytes:
        await asyncio.wait_for(self.done.wait(), 5)
        return b"".join(self.received)


@pytest.fixture
async def inbox(sock_dir) -> AsyncIterator[Inbox]:
    box = Inbox(sock_dir / f"{os.getpid()}.sock")
    server = await asyncio.start_unix_server(box.handle, path=str(box.path))
    yield box
    server.close()
    await server.wait_closed()


def _register(config_dir: Path, *, pid: int, socket_path: Path | str, session_id: str = SESSION,
              **extra: object) -> None:
    record = {"pid": pid, "sessionId": session_id, "cwd": "/work", "startedAt": 1785116991072,
              "version": "2.1.345", "kind": "interactive", "entrypoint": "cli", "status": "idle",
              "messagingSocketPath": str(socket_path), "peerProtocol": 1, **extra}
    (config_dir / "sessions").mkdir(parents=True, exist_ok=True)
    (config_dir / "sessions" / f"{pid}.json").write_text(json.dumps(record), encoding="utf-8")


def _target(config_dir: Path | None, cwd: Path) -> Target:
    return Target(session_id=SESSION, harness=HarnessId.CLAUDE_CODE, project_id="p", cwd=str(cwd),
                  config_dir=config_dir)


def _push(channel: str = CHANNEL) -> Push:
    return Push(channel=channel, unread=3, from_host=WakeSender.CODEX, from_session="", source=WakeSource.CHANNEL,
                mention="demo-cc", sender="demo-codex", reply_to="demo-codex",
                content='First line\n第二行 with "quotes"')


def _expected_line() -> bytes:
    return (json.dumps({"type": "user", "message": {"content": LOCAL_TEXT}}, ensure_ascii=False) + "\n").encode()


@pytest.mark.parametrize(("status", "idle"), [("idle", True), ("busy", False)])
async def test_delivers_one_message_frame_with_the_targets_status_at_write(tmp_path, inbox, status, idle):
    # Given a target whose status can change between the reach check and the write.
    _register(tmp_path / "cc", pid=os.getpid(), socket_path=inbox.path)
    target = _target(tmp_path / "cc", tmp_path)
    assert await TRANSPORT.unreachable(target) is None
    _register(tmp_path / "cc", pid=os.getpid(), socket_path=inbox.path, status=status)

    # When a local message is delivered.
    result = await TRANSPORT.deliver(target, _push())

    # Then the transport reports the new status and the inbox receives exactly one frame.
    assert (result.stage, result.reason) == (WakeStage.WRITTEN, "")
    assert result.target_idle is idle
    data = await inbox.one()
    assert data == _expected_line()
    frame = json.loads(data)
    assert frame == {"type": "user", "message": {"content": LOCAL_TEXT}}
    assert data.count(b"\n") == 1  # no auth line, nothing after the frame


async def test_the_hosts_version_does_not_gate_delivery(tmp_path, inbox):
    _register(tmp_path / "cc", pid=os.getpid(), socket_path=inbox.path, version="99.0.0-anything")
    result = await TRANSPORT.deliver(_target(tmp_path / "cc", tmp_path), _push())
    assert result.stage == WakeStage.WRITTEN
    assert await inbox.one() == _expected_line()


async def test_reads_the_targets_folder_not_the_one_the_request_bound(tmp_path, inbox, sock_dir):
    decoy = Inbox(sock_dir / "decoy" / f"{os.getpid()}.sock")
    decoy.path.parent.mkdir()
    decoy_server = await asyncio.start_unix_server(decoy.handle, path=str(decoy.path))
    try:
        _register(tmp_path / "target-cc", pid=os.getpid(), socket_path=inbox.path)
        _register(tmp_path / "sender-cc", pid=os.getpid(), socket_path=decoy.path)
        with cc_config_scope.bound(tmp_path / "sender-cc"):
            result = await TRANSPORT.deliver(_target(tmp_path / "target-cc", tmp_path), _push())
        assert result.stage == WakeStage.WRITTEN
        assert await inbox.one() == _expected_line()
        assert decoy.received == []
    finally:
        decoy_server.close()
        await decoy_server.wait_closed()


async def test_no_known_folder_reads_the_apis_own(tmp_path, inbox, monkeypatch):
    _register(tmp_path / "own-cc", pid=os.getpid(), socket_path=inbox.path)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "own-cc"))
    with cc_config_scope.bound(tmp_path / "elsewhere"):
        result = await TRANSPORT.deliver(_target(None, tmp_path), _push())
    assert result.stage == WakeStage.WRITTEN
    assert await inbox.one() == _expected_line()


@pytest.mark.parametrize("protocol", [2, 0, "1", 1.0, None, True], ids=["2", "0", "str", "float", "absent", "bool"])
async def test_a_protocol_other_than_1_is_not_written(tmp_path, inbox, protocol):
    _register(tmp_path / "cc", pid=os.getpid(), socket_path=inbox.path, peerProtocol=protocol)
    target = _target(tmp_path / "cc", tmp_path)

    assert await TRANSPORT.unreachable(target) == WakeReason.PROTOCOL_MISMATCH
    result = await TRANSPORT.deliver(target, _push())

    assert (result.stage, result.reason) == (WakeStage.SKIPPED, WakeReason.PROTOCOL_MISMATCH)
    assert inbox.received == []


async def test_the_session_that_started_the_api_receives_the_frame(tmp_path, sock_dir):
    parent = os.getppid()
    box = Inbox(sock_dir / f"{parent}.sock")
    server = await asyncio.start_unix_server(box.handle, path=str(box.path))
    try:
        _register(tmp_path / "cc", pid=parent, socket_path=box.path)
        target = _target(tmp_path / "cc", tmp_path)
        assert await TRANSPORT.unreachable(target) is None
        result = await TRANSPORT.deliver(target, _push())
        assert result.stage == WakeStage.WRITTEN
        assert await box.one() == _expected_line()
    finally:
        server.close()
        await server.wait_closed()


async def test_a_socket_named_for_another_process_is_invalid(tmp_path, sock_dir):
    other = sock_dir / f"{os.getpid() + 1}.sock"
    box = Inbox(other)
    server = await asyncio.start_unix_server(box.handle, path=str(other))
    try:
        _register(tmp_path / "cc", pid=os.getpid(), socket_path=other)
        result = await TRANSPORT.deliver(_target(tmp_path / "cc", tmp_path), _push())
        assert (result.stage, result.reason) == (WakeStage.SKIPPED, WakeReason.SOCKET_INVALID)
        assert box.received == []
    finally:
        server.close()
        await server.wait_closed()


async def test_the_check_judges_what_connecting_reaches(tmp_path, sock_dir):
    # A link named for the process that leads to a regular file: connecting would not reach a socket.
    plain = sock_dir / "plain"
    plain.write_text("", encoding="utf-8")
    link = sock_dir / f"{os.getpid()}.sock"
    link.symlink_to(plain)
    _register(tmp_path / "cc", pid=os.getpid(), socket_path=link)
    assert await TRANSPORT.unreachable(_target(tmp_path / "cc", tmp_path)) == WakeReason.SOCKET_INVALID


@pytest.mark.parametrize("kind", ["regular-file", "missing", "relative", "empty"])
async def test_a_path_that_is_not_a_socket_file_is_invalid(tmp_path, sock_dir, kind):
    path = sock_dir / f"{os.getpid()}.sock"
    if kind == "regular-file":
        path.write_text("", encoding="utf-8")
    registered = {"relative": f"{os.getpid()}.sock", "empty": ""}.get(kind, path)
    _register(tmp_path / "cc", pid=os.getpid(), socket_path=registered)
    assert await TRANSPORT.unreachable(_target(tmp_path / "cc", tmp_path)) == WakeReason.SOCKET_INVALID


async def test_a_socket_another_user_owns_is_invalid(tmp_path, inbox, monkeypatch):
    _register(tmp_path / "cc", pid=os.getpid(), socket_path=inbox.path)
    owner = os.stat(inbox.path).st_uid
    monkeypatch.setattr(claude_code.os, "getuid", lambda: owner + 1)
    assert await TRANSPORT.unreachable(_target(tmp_path / "cc", tmp_path)) == WakeReason.SOCKET_INVALID


async def test_no_record_of_the_session_is_not_written(tmp_path, inbox):
    _register(tmp_path / "cc", pid=os.getpid(), socket_path=inbox.path, session_id="another-session")
    target = _target(tmp_path / "cc", tmp_path)
    assert await TRANSPORT.unreachable(target) == WakeReason.REGISTRY_MISSING
    assert (await TRANSPORT.deliver(target, _push())).reason == WakeReason.REGISTRY_MISSING
    assert inbox.received == []


async def test_a_process_that_switched_sessions_after_the_check_is_not_written(tmp_path, inbox):
    _register(tmp_path / "cc", pid=os.getpid(), socket_path=inbox.path)
    target = _target(tmp_path / "cc", tmp_path)
    assert await TRANSPORT.unreachable(target) is None

    # The host rewrites the same process's record in place when it moves to another session.
    _register(tmp_path / "cc", pid=os.getpid(), socket_path=inbox.path, session_id="the-next-session")
    result = await TRANSPORT.deliver(target, _push())

    assert (result.stage, result.reason) == (WakeStage.SKIPPED, WakeReason.REGISTRY_MISSING)
    assert inbox.received == []


async def test_a_channel_the_template_refuses_is_skipped_before_any_read(tmp_path, inbox, monkeypatch):
    _register(tmp_path / "cc", pid=os.getpid(), socket_path=inbox.path)
    monkeypatch.setattr(claude_code, "_reach", lambda target: pytest.fail("read the registry for a bad template"))
    result = await TRANSPORT.deliver(_target(tmp_path / "cc", tmp_path), _push("team:bad name"))
    assert (result.stage, result.reason) == (WakeStage.SKIPPED, "template_invalid")
    assert inbox.received == []


async def test_a_socket_nobody_listens_on_fails_once(tmp_path, sock_dir):
    path = sock_dir / f"{os.getpid()}.sock"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(path))
    listener.close()  # the file stays, nobody accepts
    _register(tmp_path / "cc", pid=os.getpid(), socket_path=path)
    result = await TRANSPORT.deliver(_target(tmp_path / "cc", tmp_path), _push())
    assert (result.stage, result.reason) == (WakeStage.FAILED, WakeReason.CONNECT_REFUSED)


async def test_a_socket_gone_by_the_write_fails(sock_dir):
    assert await claude_code._write(str(sock_dir / "gone.sock"), b"x\n") == WakeReason.SOCKET_MISSING


async def test_a_write_that_overruns_the_budget_fails_with_timeout(monkeypatch):
    calls = []

    async def never_connects(path):
        calls.append(path)
        await asyncio.Event().wait()

    monkeypatch.setattr(claude_code, "WRITE_BUDGET_S", 0.01)
    monkeypatch.setattr(claude_code.asyncio, "open_unix_connection", never_connects)
    assert await claude_code._write("/nowhere/1.sock", b"x\n") == WakeReason.TIMEOUT
    assert calls == ["/nowhere/1.sock"]  # one attempt, no retry


async def test_windows_is_unsupported(monkeypatch):
    assert await TRANSPORT.unavailable() is None
    with monkeypatch.context() as patch:  # undone before the loop's own teardown reads the platform
        patch.setattr(claude_code.sys, "platform", "win32")
        answer = await TRANSPORT.unavailable()
    assert answer == WakeUnavailable.PLATFORM_UNSUPPORTED


def test_the_budget_stays_within_three_seconds(production_limits):
    assert 0 < claude_code.WRITE_BUDGET_S <= 3
