"""The desktop app of v1.19.0 updates itself to this release: its own code decides, on this release's files.

An update is carried out by the program already installed. So every step here runs in a
process of its own, on the code of the release that takes it: v1.19.0 connects the
profiles and updates, this release takes over and goes back, v1.19.0 takes over again.
Only the service is absent (it is stopped, and stays so) and the release's self-check is
answered by the fixture, whose interpreter cannot run.

The hooks run the way Claude Code runs them: the registered command through the desktop
launcher's entry, on the code of the selected release, or a POST of the raw payload.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import urllib.request
from collections import Counter
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from aiteam import paths
from aiteam.data_dir_migration import PORT_FILE_NAME
from aiteam.desktop import layout
from aiteam.hooks import hook_versions, http_hooks

from .install_box import archive

ROOT = Path(__file__).resolve().parents[2]
RELEASED = "v1.19.0"  # the only release whose desktop app connects Claude Code and is not this one
VENDOR = {"type": "command", "command": "vendor-hook", "timeout": 11}
REVIEW = "0f0f0f0f-1111-2222-3333-444444444444"

# One step of the desktop program on the code PYTHONPATH names; prints what it answered.
_STEP = """
import json, os, sys
from pathlib import Path
import pytest
from unit.desktop.payload_fixture import SelfChecks
from aiteam import paths, runtime
from aiteam.desktop import adapters, install, layout, maintenance, program_state, selection, settings
from aiteam.runtime import registry
from aiteam.types import RuntimeStatus

step, port, database = sys.argv[1], int(sys.argv[2]), Path(os.environ["AITEAM_DB_PATH"])
status = RuntimeStatus(ok=True, state="stopped", url=paths.api_url_for(port), port=port, db_path=str(database))


def inspect(**_options):
    saved = registry.load(database)
    return status.model_copy(update={"provider": saved.provider if saved else None})


runtime.inspect = inspect
runtime.apply = lambda *_a, **_kw: sys.exit("the stopped service must not be started")
SelfChecks(pytest.MonkeyPatch())
if cut := os.environ.get("CUT_AFTER"):  # the program is killed once it has recorded this step
    record = program_state.write

    def write(root, name, change):
        record(root, name, change)
        if name == program_state.OPERATION and change and change.step == cut:
            os._exit(93)

    program_state.write = write
if step == "connect":
    application = Path(sys.argv[3])
    root = install.window_installation(application, explicit=True)
    status.provider = selection.package(layout.selected_version(root))
    registry.save(database, status, configured_url=status.url)
    adapters.change([adapters.select("cc", paths.own_cc_config_dir()),
                     adapters.select("codex", paths.codex_home(), hooks_only=True)], "connect")
    answer = {"ok": True}
elif step == "status":
    answer = {item.host: settings.profile_status(item).model_dump(mode="json")
              for item in settings.profiles(layout.user_root())}
else:
    answer = maintenance.run(step, **({"payload": Path(sys.argv[3])} if sys.argv[3:] else {}))
print(json.dumps(answer))
"""
_PAYLOAD = "from pathlib import Path; import sys; from integration.test_desktop_update_recovery import _release; " \
           "_release(Path(sys.argv[1]), sys.argv[2])"
_SESSION_START = """
import asyncio, sys, uuid
from pathlib import Path
from unit.notices.conftest import api_client
from unit.notices.test_host_contract_api import _start


async def main():
    async with api_client(f"sqlite+aiosqlite:///{sys.argv[1]}") as (client, _repository):
        print((await _start(client, "cc", str(uuid.uuid4()), cwd=Path(sys.argv[2])))["user_text"])


asyncio.run(main())
"""
_HOOK = "import sys; from aiteam.desktop.host import main; raise SystemExit(main(sys.argv[1:]))"


class Service:
    """Stands where the local service listens and keeps what reaches it."""

    def __init__(self) -> None:
        self.received: list[tuple[str, dict]] = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(handler):  # noqa: N805 - the outer self is the recorder
                body = handler.rfile.read(int(handler.headers.get("Content-Length", 0)))
                self.received.append((handler.path, json.loads(body)))
                handler.send_response(200)
                handler.send_header("Content-Length", "2")
                handler.end_headers()
                handler.wfile.write(b"{}")

            def log_message(self, *_args) -> None:
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.http.server_address[1]
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.http.shutdown()
        self.http.server_close()
        self.thread.join(5)


class Desktop:
    """One user's machine with the released desktop app, connected to Claude Code and Codex."""

    def __init__(self, folder: Path, port: int) -> None:
        self.port = port
        self.released = archive(RELEASED, folder / "released", "install.py", "pyproject.toml", "scripts", "plugin",
                                "src", "desktop", "tests")
        self.home = folder / "home"
        data = folder / "data"
        self.config, codex = self.home / "cc", self.home / "codex"
        for path in (self.home, data, self.config, codex, folder / "bin"):
            path.mkdir()
        self.env = {
            "PATH": str(folder / "bin"), "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1", "NO_PROXY": "*",
            **{name: str(self.home) for name in ("HOME", "USERPROFILE", "LOCALAPPDATA", "XDG_DATA_HOME", "TMPDIR",
                                                 "TMP", "TEMP")},
            "CLAUDE_CONFIG_DIR": str(self.config), "CODEX_HOME": str(codex),
            paths.DATA_DIR_ENV: str(data), "AITEAM_DB_PATH": str(data / "tasks.db"),
            **{name: os.environ[name] for name in ("SYSTEMROOT",) if name in os.environ},
        }
        (data / PORT_FILE_NAME).write_text(str(port))  # what the running service left there
        self.settings = self.config / "settings.json"
        self.settings.write_text(json.dumps({"hooks": {"PostToolUse": [{"matcher": "*", "hooks": [VENDOR]}]}}))
        self.application = folder / "application"
        self.application.touch()
        self.payloads = {}
        for build, code in (("one", self.released), ("two", ROOT), ("three", ROOT)):
            self.payloads[build] = folder / f"payload-{build}"
            self._python(code, _PAYLOAD, str(self.payloads[build]), build)
        subprocess.run([sys.executable, "-c", "import sqlite3, sys; db = sqlite3.connect(sys.argv[1]); "
                        "db.execute('CREATE TABLE durable (data TEXT)'); db.commit()", self.env["AITEAM_DB_PATH"]],
                       check=True)

    def _python(self, code: Path, script: str, *args: str, stdin: str = "", exits: int = 0,
                **env: str) -> subprocess.CompletedProcess[str]:
        folders = os.pathsep.join([str(code / "src"), str(code / "tests"), str(code)])
        done = subprocess.run([sys.executable, "-c", script, *args], input=stdin, cwd=self.home, timeout=120,
                              env={**self.env, "PYTHONPATH": folders, **env}, capture_output=True, text=True,
                              encoding="utf-8")
        assert done.returncode == exits, (done.stdout, done.stderr)
        return done

    def step(self, code: Path, name: str, *args: object, cut_after: str = "") -> dict | None:
        """``connect``, ``status`` or a program action, carried out by the program whose code this is.

        ``cut_after``: it is killed once it has recorded this step of its journal, and answers nothing.
        """
        done = self._python(code, _STEP, name, str(self.port), *map(str, args), exits=93 if cut_after else 0,
                            AITEAM_DESKTOP_ROOT=str(self.payloads["one"]), AITEAM_BUILD_ID="one",
                            AITEAM_DESKTOP_VERSION_DIR=str(self.payloads["one"] / "versions/one"), CUT_AFTER=cut_after)
        return None if cut_after else json.loads(done.stdout)

    def session_start(self) -> str:
        """What a session that starts now is told, by the service of this release."""
        return self._python(ROOT, _SESSION_START, str(self.home / "notices.db"), str(self.home)).stdout

    def install_claude(self, version: str) -> None:
        claude = self.application.parent / "bin" / "claude"
        claude.write_text(f'#!/bin/sh\n[ "$1" = --version ] && echo "{version} (Claude Code)"\n', encoding="utf-8")
        claude.chmod(0o755)

    @property
    def version(self) -> Path:
        root, = self.home.rglob("connections.json")
        return layout.selected_version(root.parent)

    def registered(self) -> list[tuple[str, str, dict]]:
        """What a session that starts now loads: (event, matcher, handler)."""
        return [(event, group.get("matcher", ""), handler)
                for event, groups in json.loads(self.settings.read_text(encoding="utf-8"))["hooks"].items()
                for group in groups for handler in group["hooks"]]

    def fire(self, session: list[tuple[str, str, dict]], payload: dict) -> None:
        """Claude Code hands one event to every handler of ``session`` that matches."""
        code = self.released if self.version.name == "one" else ROOT
        for event, matcher, handler in session:
            if event != payload["hook_event_name"] or handler == VENDOR or (
                    matcher not in ("", "*") and not re.fullmatch(matcher, payload.get("tool_name", ""))):
                continue
            if handler["type"] == "http":
                request = urllib.request.Request(handler["url"], data=json.dumps(payload).encode(),
                                                 headers={"Content-Type": "application/json"})
                with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=10) as answer:
                    assert answer.status == 200
                continue
            line = handler["command"].replace(
                "${CLAUDE_CONFIG_DIR:-$HOME/.claude}", str(self.config)) if os.name != "nt" else handler["command"]
            launcher, *args = hook_versions.command_args(line)
            assert Path(launcher) == layout.executable(self.version.parents[1], "aiteam-host")
            self._python(code, _HOOK, *args, stdin=json.dumps(payload), CLAUDE_PROJECT_DIR=str(self.home),
                         AITEAM_DESKTOP_ROOT=str(self.version.parents[1]),
                         AITEAM_DESKTOP_VERSION_DIR=str(self.version), AITEAM_BUILD_ID=self.version.name)


def tool_events() -> list[dict]:
    """A finished deep review saves its report, and the session ends its turn."""
    call = {"session_id": "s-1", "tool_name": "mcp__ai-team-os__report_save", "tool_use_id": "toolu_1", "tool_input": {
        "report_type": "deep-review", "content": f"deep_review_id = {REVIEW}\nrepo_id = {REVIEW}\n## 1. One\nText\n"}}
    return [{**call, "hook_event_name": "PreToolUse"},
            {**call, "hook_event_name": "PostToolUse", "tool_response": {"success": True, "id": "r-1"}},
            {"session_id": "s-1", "hook_event_name": "Stop"}]


LINK = f"/api/ecosystem/deep_reviews/{REVIEW}/link_report"
EVENTS = ["PreToolUse", "PostToolUse", "Stop"]


@pytest.fixture
def service():
    listening = Service()
    yield listening
    listening.close()


@pytest.fixture
def desktop(tmp_path, service):
    machine = Desktop(tmp_path.resolve(), service.port)
    machine.step(machine.released, "connect", machine.application)
    return machine


def delivered(desktop: Desktop, service: Service, session: list[tuple[str, str, dict]]) -> list[tuple[str, str]]:
    """What reaches the service from ``session``: (path, event), the link of the saved review apart."""
    service.received.clear()
    for payload in tool_events():
        desktop.fire(session, payload)
    return [(path, body.get("hook_event_name", "")) for path, body in service.received]


def by_processes(desktop: Desktop, service: Service, session: list[tuple[str, str, dict]]) -> bool:
    """Every event arrives once, forwarded by send_event.py, and the review is linked once."""
    assert not [handler for _event, _matcher, handler in session if handler["type"] == "http"]
    return Counter(delivered(desktop, service, session)) == {
        **{("/api/hooks/event", name): 1 for name in EVENTS}, (LINK, ""): 1}


def by_claude_code(desktop: Desktop, service: Service, session: list[tuple[str, str, dict]]) -> bool:
    """Every event arrives once, posted by Claude Code within the time this release gives it; the service links
    the review itself."""
    assert {(event, matcher, handler["timeout"]) for event, matcher, handler in session
            if handler["type"] == "http"} == set(http_hooks.HTTP_HOOKS)
    forwarded = {event for event, _matcher, handler in session if handler["type"] == "command"
                 and "send_event.py" in handler["command"]}
    assert forwarded == {"SessionStart"}
    return delivered(desktop, service, session) == [(http_hooks.PATH, name) for name in EVENTS]


def test_v1_19_0_updates_itself_and_this_release_takes_over_at_its_next_change(desktop, service):
    opened_before = desktop.registered()
    # When the installed program carries out the update.
    updated = desktop.step(desktop.released, "update", desktop.payloads["two"])
    assert updated["ok"] and updated["build_id"] == desktop.version.name == "two"
    # Then sessions opened before and after it deliver as they did.
    assert desktop.registered() == opened_before
    assert by_processes(desktop, service, opened_before)
    # And this release's own repair replaces the processes; the user's hook stays.
    assert desktop.step(ROOT, "repair")["ok"]
    assert by_claude_code(desktop, service, desktop.registered())
    assert ("PostToolUse", "*", VENDOR) in desktop.registered()
    assert by_processes(desktop, service, opened_before), "a session keeps the registration it was opened with"


def test_an_update_from_this_releases_own_medium_registers_http_at_once(desktop, service):
    opened_before = desktop.registered()
    assert desktop.step(ROOT, "update", desktop.payloads["two"])["build_id"] == "two"
    assert by_claude_code(desktop, service, desktop.registered())
    assert by_processes(desktop, service, opened_before), "a session keeps the registration it was opened with"


def test_going_back_to_v1_19_0_leaves_an_installation_it_can_update_again(desktop, service):
    opened_before = desktop.registered()
    desktop.step(desktop.released, "update", desktop.payloads["two"])
    desktop.step(ROOT, "repair")
    # When this release goes back.
    assert desktop.step(ROOT, "rollback")["build_id"] == desktop.version.name == "one"
    # Then v1.19.0 finds its own registration (the hooks of one event run together, in no order),
    # and repairs and updates from it.
    as_set = partial(sorted, key=partial(json.dumps, sort_keys=True))
    assert as_set(desktop.registered()) == as_set(opened_before)
    status = desktop.step(desktop.released, "status")
    assert status["cc"]["ok"] and status["codex"]["ok"], status
    assert by_processes(desktop, service, opened_before)
    assert desktop.step(desktop.released, "repair")["ok"]
    assert desktop.step(desktop.released, "update", desktop.payloads["three"])["build_id"] == "three"
    assert by_processes(desktop, service, desktop.registered())


def test_this_release_finishes_an_update_v1_19_0_was_killed_in(desktop, service):
    desktop.step(desktop.released, "update", desktop.payloads["two"], cut_after="publish")
    assert desktop.version.name == "two"
    assert desktop.step(ROOT, "repair")["build_id"] == "two"
    assert by_processes(desktop, service, desktop.registered())
    assert desktop.step(ROOT, "repair")["ok"]
    assert by_claude_code(desktop, service, desktop.registered())


@pytest.mark.skipif(os.name == "nt", reason="the stand-in for Claude Code is a shell script")
def test_a_claude_code_without_http_hooks_is_named_by_the_update_and_at_session_start(desktop):
    line = http_hooks.USER_LINES[http_hooks.REASON_OLD_CC_DESKTOP]
    # Given Claude Code is older than its http hooks, when v1.19.0 updates itself, then its processes still deliver.
    desktop.install_claude("2.1.62")
    desktop.step(desktop.released, "update", desktop.payloads["two"])
    assert line["en"][:30] not in desktop.session_start()
    # When this release registers what that Claude Code can run, then both the result and the next session say so.
    updated = desktop.step(ROOT, "update", desktop.payloads["three"])
    assert line["zh"].format(version="2.1.62") in updated["message"]
    assert line["en"].format(version="2.1.62") in desktop.session_start()
    # Then after the update of Claude Code, the named command is enough.
    desktop.install_claude("2.1.355")
    assert "2.1" not in desktop.step(ROOT, "repair")["message"]
    assert {event for event, _matcher, handler in desktop.registered() if handler["type"] == "http"} == {
        event for event, _matcher, _timeout in http_hooks.HTTP_HOOKS}
    assert line["en"][:30] not in desktop.session_start()
