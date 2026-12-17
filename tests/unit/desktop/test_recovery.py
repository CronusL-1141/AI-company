"""Every way in first deals with a program change that was cut off, without taking over a live one."""

import contextlib
import json
import os
import socket
import sys
import threading
import time
from urllib.parse import unquote

import pytest
from typer.testing import CliRunner
from unit.desktop.payload_fixture import SelfChecks, build_payload

from aiteam import paths, runtime
from aiteam.cli.app import app
from aiteam.database_path import DATABASE_HEADER
from aiteam.desktop import adapters, host, install, layout, maintenance, program_state, recovery, selection, versions
from aiteam.desktop.layout import PackageError
from aiteam.mcp import _autostart, _base
from aiteam.runtime import control, coordinator, inspection, provider, registry, startup
from aiteam.types import RuntimeStatus

# Stands for the installed launcher. The real command runs in its own process, with the real environment.
_LAUNCHER = """#!{python}
import json, os, sys
from pathlib import Path
detached = os.getsid(0) == os.getpid()
with open({calls!r}, "a") as calls:
    print(json.dumps([sys.argv[1:], detached, os.environ["AITEAM_DB_PATH"]]), file=calls)
answers = {answers!r}
answer = answers[min(len(open({calls!r}).readlines()), len(answers)) - 1]
if not answer:
    Path({record!r}).unlink()
print(json.dumps(answer or {{"ok": True}}))
sys.exit(bool(answer))
"""


class Interrupted:
    """An installation whose update was killed once the old service was down."""

    def __init__(self, sandbox, monkeypatch):
        SelfChecks(monkeypatch)
        shell = sandbox / "application"
        shell.touch()
        self.root = install.window_installation(shell, explicit=True)
        self.db = install.database_path(self.root)
        self.db.touch()
        self.url = paths.api_url_for(46383)
        self.record = self.root / program_state.OPERATION
        self.calls = sandbox / "repairs.jsonl"
        self.running = self.user_paused = False
        monkeypatch.setenv("AITEAM_DB_PATH", str(self.db))
        monkeypatch.setattr(provider, "current", lambda: selection.package(layout.selected_version(self.root)))
        monkeypatch.setattr(coordinator, "_connect", self.connect)
        for module in (coordinator, inspection):
            monkeypatch.setattr(module, "observe", self.observe)
        monkeypatch.setattr(control, "change", lambda db, status, **_: status)

    def observe(self, *_args, **_kwargs):
        saved = registry.load(self.db)
        if self.running or not self.user_paused and not self.record.exists():
            return saved.model_copy(update={"state": "running", "paused": False, "version": "1", "pid": 1})
        return saved.model_copy(update={"message": "本机服务已暂停。" if saved.paused else "本机服务已停止。"})

    def connect(self, *_args, **_kwargs):
        current = self.observe()
        return startup.paused(current) if current.paused else current

    def cut_off(self, monkeypatch, *, paused=False):
        self.running, self.user_paused = not paused, paused
        status = RuntimeStatus(ok=True, db_path=str(self.db), url=self.url, port=46383, state="stopped")
        registry.save(self.db, status.model_copy(update={"paused": paused}), configured_url=self.url)
        medium = self.root.parent / "medium"
        build_payload(medium, "replacement")

        def killed(*_args, **_kwargs):
            raise KeyboardInterrupt

        with monkeypatch.context() as cut:
            cut.setattr(versions, "activate", killed)
            # A running service is stopped by pausing it.
            cut.setattr(maintenance.handoff, "stop", lambda change, **_: registry.save(
                self.db, status.model_copy(update={"paused": True})))
            with pytest.raises(KeyboardInterrupt):
                maintenance.run("update", payload=medium)
        self.running = False
        assert self.record.exists()

    def launcher(self, *answers):
        """Refuse with each answer in turn. None finishes the change."""
        path = layout.executable(self.root, "aiteam-app")
        path.write_text(_LAUNCHER.format(python=sys.executable, calls=str(self.calls), record=str(self.record),
                                         answers=answers or (None,)))

    def repairs(self):
        return [json.loads(line) for line in self.calls.read_text().splitlines()] if self.calls.exists() else []


pytestmark = pytest.mark.skipif(os.name != "posix", reason="the stand-in launcher is a script")


@pytest.fixture
def interrupted(package, sandbox, monkeypatch):
    return Interrupted(sandbox, monkeypatch)


def _window(program):
    return host._dashboard(False, False)["ok"]


def _codex(program):
    return unquote(host._headers(program.url)[DATABASE_HEADER]) == str(program.db)


def _claude(program):
    return _autostart._ensure_api_running().status.state == "running"


def _service(command):
    def run(program):
        result = CliRunner().invoke(app, ["service", command, "--json"])
        return result.exit_code == 0
    return run


_ENTRIES = {"window": _window, "codex": _codex, "claude": _claude,
            "service-start": _service("start"), "service-restart": _service("restart")}


@pytest.mark.parametrize("entry", _ENTRIES.values(), ids=_ENTRIES)
def test_connecting_finishes_an_update_that_nobody_is_working_on(interrupted, monkeypatch, entry):
    interrupted.cut_off(monkeypatch)
    interrupted.launcher()
    assert entry(interrupted)
    assert interrupted.repairs() == [[["desktop", "repair", "--json"], True, str(interrupted.db)]]
    assert not interrupted.record.exists()
    assert entry(interrupted) and len(interrupted.repairs()) == 1


@pytest.mark.parametrize("entry", [_window, _codex], ids=["window", "codex"])
def test_a_pause_the_user_chose_is_still_reported_as_one(interrupted, monkeypatch, entry):
    interrupted.cut_off(monkeypatch, paused=True)
    interrupted.launcher()
    with pytest.raises((PackageError, runtime.RuntimeConflict), match="已暂停。运行 aiteam service start 恢复"):
        entry(interrupted)
    assert len(interrupted.repairs()) == 1 and not interrupted.record.exists()


def test_the_reason_is_given_when_neither_release_starts(interrupted, monkeypatch):
    interrupted.cut_off(monkeypatch)
    reason = {"ok": False, "reason": "child_exited", "message": "更新到 2 没成功，换回 1 也没有成功。退出码 1"}
    interrupted.launcher(reason)
    for command in ("start", "restart"):
        result = CliRunner().invoke(app, ["service", command])
        assert result.exit_code == 1 and reason["message"] in result.output and "暂停" not in result.output
    with pytest.raises(runtime.RuntimeConflict, match="换回 1 也没有成功"):
        _window(interrupted)


def test_a_change_that_cannot_go_on_leaves_the_service_that_still_runs_usable(interrupted, monkeypatch):
    interrupted.cut_off(monkeypatch)
    interrupted.running = True
    interrupted.launcher({"ok": False, "reason": "busy", "message": "当前仍有任务在运行。"})
    assert _window(interrupted) and interrupted.record.exists()


def test_a_live_update_is_waited_for_and_never_joined(interrupted, monkeypatch):
    interrupted.cut_off(monkeypatch)
    interrupted.launcher()
    with adapters.program_lock(interrupted.root):
        waited = runtime.ensure(timeout=0.3)
        assert not waited.ok and waited.reason == "updating" and "几秒后恢复" in waited.message
        assert runtime.apply("start", changing_program=True).reason == "paused", "the updater does not wait for itself"
    assert not interrupted.repairs()


def test_sessions_that_open_at_once_share_one_repair(interrupted, monkeypatch):
    interrupted.cut_off(monkeypatch)
    interrupted.launcher({"ok": False, "reason": "operation_busy", "message": "另一项安装操作还未结束。"}, None)
    assert _claude(interrupted)
    assert len(interrupted.repairs()) == 2 and not interrupted.record.exists()


def test_a_removal_or_the_change_of_another_database_is_left_alone(interrupted, monkeypatch, sandbox):
    interrupted.cut_off(monkeypatch)
    interrupted.launcher()
    assert recovery.settle(sandbox / "another.db", time.monotonic() + 5) is None
    change = program_state.pending(interrupted.root)
    program_state.write(interrupted.root, program_state.OPERATION, change.model_copy(update={"action": "uninstall"}))
    assert recovery.settle(interrupted.db, time.monotonic() + 5) is None
    assert not interrupted.repairs()


def test_tool_calls_say_updating_only_while_someone_is(interrupted, monkeypatch):
    original = {"error": f"无法连接到 AI Team OS API ({interrupted.url}): [Errno 61] refused",
                "hint": _base.API_DOWN_HINT}
    stdio = RuntimeStatus(ok=True, state="running", db_path=str(interrupted.db), url=interrupted.url)
    monkeypatch.setattr(_base, "_session_project_id", "")
    monkeypatch.delenv("AITEAM_API_URL", raising=False)

    def refused(*_args, **_kwargs):
        import urllib.error

        raise urllib.error.URLError(ConnectionRefusedError(61, "refused"))

    monkeypatch.setattr(_base, "open_api", refused)

    def call():
        """The call that meets the closed port, then the next one of the same session."""
        monkeypatch.setattr(_base, "_stdio_runtime", stdio)
        monkeypatch.setattr(_base, "_api_hold", None)
        return [_base._api_call("GET", "/api/teams") for _ in range(2)]

    interrupted.user_paused = True
    registry.save(interrupted.db, stdio.model_copy(update={"state": "paused", "paused": True}),
                  configured_url=interrupted.url)
    def assert_original_wording():
        first, following = call()
        assert {key: first[key] for key in original} == original and following["error"] == "本机服务已暂停。"

    assert_original_wording()
    interrupted.cut_off(monkeypatch)
    assert_original_wording()
    with adapters.program_lock(interrupted.root):
        for answer in call():
            assert answer["error"] == answer["hint"] == "AI Team OS 正在更新，几秒后恢复，请稍后重试这次调用。"
            assert not answer["success"] and answer["_error_category"] == "api_unavailable"
        with monkeypatch.context() as source:
            source.setattr(provider, "current", lambda: provider.RuntimeProvider(
                kind="source", code_root="/source/src", python=sys.executable))
            source.setattr(recovery, "_unfinished", lambda *_: pytest.fail("a source installation reads no record"))
            assert_original_wording()
        interrupted.record.write_text("{damaged")
        assert_original_wording()


@pytest.fixture(params=["listens-before-it-has-loaded", "is-stopped"])
def unanswering_service(request):
    """A port that takes a request and never answers it."""
    def take_and_hang_up():
        with contextlib.suppress(OSError):  # The listener is closed at the end.
            while True:
                with listener.accept()[0] as connection:
                    connection.recv(65536)

    with socket.create_server(("127.0.0.1", 0)) as listener:
        if request.param == "is-stopped":
            threading.Thread(target=take_and_hang_up, daemon=True).start()
        yield paths.api_url_for(listener.getsockname()[1])


def test_a_request_that_is_never_answered_during_an_update_says_so(interrupted, monkeypatch, unanswering_service):
    interrupted.cut_off(monkeypatch)
    monkeypatch.delenv("AITEAM_API_URL", raising=False)
    monkeypatch.setattr(_base, "_stdio_runtime", RuntimeStatus(
        ok=True, state="running", db_path=str(interrupted.db), url=unanswering_service))

    def call(method):
        return _base._send_api_request(method, "/api/tasks", timeout=0.3)

    with adapters.program_lock(interrupted.root):
        assert call("GET")["error"] == "AI Team OS 正在更新，几秒后恢复，请稍后重试这次调用。"
        for method in ("POST", "PUT", "DELETE"):
            answer = call(method)
            assert answer["error"] == answer["hint"] == (
                "AI Team OS 正在更新，这次写入可能已经记下。几秒后先查一下，没有再重试。")
            assert not answer["success"]
    for method in ("GET", "POST"):
        assert call(method)["error"].startswith("请求失败")


def test_tool_calls_keep_the_pause_wording_while_a_paused_installation_is_updated(interrupted, monkeypatch):
    interrupted.cut_off(monkeypatch, paused=True)
    with adapters.program_lock(interrupted.root):
        assert recovery.update_notice() == ""
