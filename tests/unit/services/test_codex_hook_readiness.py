"""Whether Codex can call the service itself on this machine, and what the user is told when not."""

from __future__ import annotations

import socket
import time

import pytest

from aiteam.hooks import hook_core
from aiteam.mcp.codex_hooks import TOOL
from aiteam.services import codex_hook_readiness as readiness
from unit.codex_registration_fixture import NEW_SERVICE, OLD_SERVICE, codex_sessions, service

MINIMUM = "0.149.0"
# Noon, so that a whole number of days before it is that many local dates before it, a clock change included.
NOW = time.mktime((2026, 12, 24, 12, 0, 0, 0, 0, -1))
OLD, NEW = "0.147.0", "0.180.0"


def _days_ago(days: float) -> float:
    return NOW - days * 86400


def _versions(home, *sessions: tuple[str, float]) -> readiness.Blocker | None:
    path = codex_sessions(home, *((version, _days_ago(days)) for version, days in sessions))
    return readiness.codex_versions(path, MINIMUM, NOW)


@pytest.mark.parametrize("sessions", [
    [],
    [(NEW, 1)],
    [(MINIMUM, 1)],
    [(OLD, 31)],
    [(OLD, 2), (NEW, 1)],
    [(OLD, 2), (NEW, 5), (NEW, 1.9), (NEW, 1), (NEW, 0)],
    [("", 1), ("unknown", 1), (NEW, 1)],
], ids=["never-used", "new", "the-minimum-itself", "old-one-over-30-days-ago", "upgraded",
        "old-one-given-up-for-three-days", "sessions-without-a-version"])
def test_codex_versions_that_can_read_a_call(tmp_path, sessions) -> None:
    assert _versions(tmp_path, *sessions) is None


@pytest.mark.parametrize("sessions, blocker", [
    ([(OLD, 29), (OLD, 1)], readiness.Blocker(readiness.OLD_CODEX, version=OLD)),
    ([(f"{MINIMUM}-alpha.3", 1)], readiness.Blocker(readiness.OLD_CODEX, version=f"{MINIMUM}-alpha.3")),
    # The new one was here first, and the old one came back: both are in use.
    ([(NEW, 5), (OLD, 2), (NEW, 1)],
     readiness.Blocker(readiness.MIXED_CODEX, version=OLD, newer=NEW, last_used="2026-12-22")),
    # Two sessions of one day count once.
    ([(NEW, 5), (OLD, 3), (NEW, 2), (NEW, 1.1), (NEW, 1)],
     readiness.Blocker(readiness.MIXED_CODEX, version=OLD, newer=NEW, last_used="2026-12-21")),
], ids=["only-old", "a-pre-release-of-the-minimum", "in-turns", "in-turns-two-days"])
def test_codex_versions_that_cannot(tmp_path, sessions, blocker) -> None:
    assert _versions(tmp_path, *sessions) == blocker


def test_a_state_database_that_cannot_be_read_leaves_the_question_open(tmp_path) -> None:
    path = tmp_path / "state_5.sqlite"
    assert readiness.codex_versions(path, MINIMUM, NOW) is None, "no database: Codex was never used here"
    path.write_bytes(b"not a database")
    unknown = readiness.Blocker(readiness.UNKNOWN_CODEX, path=str(path))
    assert readiness.codex_versions(path, MINIMUM, NOW) == unknown
    assert [entry.name for entry in tmp_path.iterdir()] == [path.name], "Codex's folder is only read"


def test_reading_the_state_database_leaves_no_file_beside_it(tmp_path) -> None:
    path = codex_sessions(tmp_path, (NEW, NOW))
    before = path.read_bytes()
    assert readiness.codex_versions(path, MINIMUM, NOW) is None
    assert path.read_bytes() == before and list(tmp_path.iterdir()) == [path]


SERVER = {"url": "http://127.0.0.1:1/mcp/", "http_headers_helper": "helper"}


@pytest.mark.parametrize("server, reason", [
    (SERVER, None),
    ({**SERVER, "enabled_tools": ["task_list", TOOL], "disabled_tools": ["project_delete"]}, None),
    ({}, readiness.NO_HTTP_MCP),
    ({"command": "python3", "args": ["-m", "aiteam.mcp.server"]}, readiness.NO_HTTP_MCP),
    ({**SERVER, "enabled": False}, readiness.NO_HTTP_MCP),
    ({**SERVER, "enabled_tools": ["task_list"]}, readiness.TOOL_NOT_ENABLED),
    ({**SERVER, "enabled_tools": []}, readiness.TOOL_NOT_ENABLED),
    ({**SERVER, "disabled_tools": [TOOL]}, readiness.TOOL_DISABLED),
], ids=["http", "lists-with-room-for-it", "no-server", "stdio", "switched-off", "not-on-the-users-list",
        "an-empty-list", "on-the-users-block-list"])
def test_the_connection_codex_would_use(server, reason) -> None:
    found = readiness.connection(server, TOOL, http_supported=True)
    assert (found and found.reason) == reason


def test_a_system_without_the_http_connection() -> None:
    assert readiness.connection(SERVER, TOOL, http_supported=False).reason == readiness.UNSUPPORTED_SYSTEM


@pytest.mark.parametrize("answer, status, reason", [
    (NEW_SERVICE, 200, None),
    (OLD_SERVICE, 200, readiness.OLD_SERVICE),
    ({**NEW_SERVICE, readiness.READINESS_FIELD: "another_tool"}, 200, readiness.OLD_SERVICE),
    ({"detail": "Not Found"}, 404, readiness.OLD_SERVICE),
    ({"detail": "starting"}, 503, readiness.SILENT_SERVICE),
    (b"<html>", 200, readiness.SILENT_SERVICE),
], ids=["new", "old", "another-tool", "no-such-endpoint", "busy", "not-json"])
def test_what_the_running_service_says(answer, status, reason) -> None:
    with service(answer, status=status) as url:
        found = readiness.service(url, TOOL, hook_core.open_api)
    assert (found and found.reason) == reason


def test_a_service_that_is_not_running_is_no_obstacle_and_a_silent_one_is(monkeypatch) -> None:
    assert readiness.service("http://127.0.0.1:9", TOOL, hook_core.open_api) is None  # no port a program is given
    with socket.create_server(("127.0.0.1", 0)) as listener:  # takes the connection and never answers
        monkeypatch.setattr(readiness, "_SERVICE_TIMEOUT_S", 0.05)
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        assert readiness.service(url, TOOL, hook_core.open_api).reason == readiness.SILENT_SERVICE


REASONS = [value for name, value in vars(readiness).items() if name.isupper() and isinstance(value, str)
           and name != "READINESS_FIELD"]


@pytest.mark.parametrize("reason", REASONS)
def test_every_reason_has_its_line_in_both_languages(reason) -> None:
    blocker = readiness.Blocker(reason, version=OLD, newer=NEW, last_used="2026-12-22", path="/codex/state.sqlite")
    chinese, english = readiness.explain(blocker, minimum=MINIMUM, tool=TOOL)
    assert chinese and english and chinese != english
    if reason in (readiness.OLD_CODEX, readiness.MIXED_CODEX):
        assert all(OLD in line and MINIMUM in line for line in (chinese, english))
    if reason == readiness.MIXED_CODEX:
        assert all(NEW in line and "2026-12-22" in line and "3" in line for line in (chinese, english))
    if reason == readiness.UNKNOWN_CODEX:
        assert all(blocker.path in line for line in (chinese, english))
    if reason in (readiness.TOOL_NOT_ENABLED, readiness.TOOL_DISABLED):
        assert all(TOOL in line for line in (chinese, english))
