"""Local delivery and unread checks for the isolated wake push smoke."""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from threading import Barrier
from typing import TYPE_CHECKING, TypeVar

from aiteam.clock import parse_utc

if TYPE_CHECKING:
    from smoke_wake_push import FakeCcHost, Project

CONCURRENT = 48
T = TypeVar("T")


def _stored(project: Project, channel: str, mention: str | list[str], headers: dict[str, str], **fields) -> dict:
    code, reply = project.send_message(channel, mention, headers, **fields)
    assert code == 201, (code, reply)
    return reply["data"]


def cursor_at(project: Project, channel: str, mention: str) -> datetime | None:
    """Read the exact persisted watermark from the scratch database. The API only exposes counts."""
    db = project.api.workdir / "data" / "aiteam.db"
    with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as reader:
        row = reader.execute(
            "SELECT last_read_at FROM channel_read_cursors WHERE reader = ? AND channel = ? AND project_id = ?",
            (mention, channel, project.id),
        ).fetchone()
    return parse_utc(row[0]) if row else None


def unread_in(project: Project, mention: str) -> dict[str, int]:
    code, result = project.api.call("GET", f"/api/channels/unread?reader={mention}&project_id={project.id}")
    assert code == 200, (code, result)
    return {item["channel"]: item["count"] for item in result["data"]["channels"]}


def expect_no_notice(notice: dict, channel: str) -> None:
    assert channel not in notice["user_text"], notice
    assert f'channel_read(channel="{channel}")' not in notice["model_text"], notice


def _turn_window(project: Project, host: FakeCcHost, folder: Path, headers: dict[str, str]) -> None:
    for label, status, delay, delivered in (
        ("idle60", "idle", 60, True), ("idle61", "idle", 61, False), ("busy", "busy", 31 * 60, True),
    ):
        session = host.session(folder, label, status=status)
        mention = project.start(session)
        channel = f"team:{label}"
        message = _stored(project, channel, mention, headers)
        (write,) = project.wake_rows(message["id"])
        assert write["stage"] == "written" and cursor_at(project, channel, mention) is None, write
        transport_at = parse_utc(write["transport_at"])
        assert transport_at is not None, write
        at = transport_at + timedelta(seconds=delay)
        notice = project.prompt(session.session_id, at=at)
        (row,) = project.wake_rows(message["id"])
        expected = "delivered" if delivered else "written"
        assert row["stage"] == expected, (label, row)
        if delivered:
            assert parse_utc(row["turn_at"]) == at, (label, row)
            assert cursor_at(project, channel, mention) == parse_utc(message["created_at"]), (label, row)
            assert unread_in(project, mention) == {}, (label, notice)
            expect_no_notice(notice, channel)
        else:
            assert cursor_at(project, channel, mention) is None, (label, row)
            assert unread_in(project, mention) == {channel: 1}, (label, notice)
            assert channel in notice["user_text"], notice
            assert f'channel_read(channel="{channel}")' in notice["model_text"], notice
        print(f"ok   cc delivery: {status} target after {delay}s is {expected} with matching unread state")


def _alias_delivery(project: Project, host: FakeCcHost, folder: Path, headers: dict[str, str]) -> None:
    session = host.session(folder, "alias")
    base, alias = project.start(session), "smoke-alias"
    tool = {"tool_name": "mcp__ai-team-os__channel_identity", "tool_input": {"name": alias},
            "tool_use_id": str(uuid.uuid4())}
    project.cc_event(session, "PreToolUse", **tool)
    project.cc_event(session, "PostToolUse", **tool, tool_response=[{"type": "text", "text": "{}"}])

    channel = "team:alias"
    message = _stored(project, channel, [alias, base], headers)
    rows = project.wake_rows(message["id"], count=2)
    assert Counter((row["mention"], row["stage"], row["target_session_id"]) for row in rows) == Counter(
        [(base, "written", session.session_id), (alias, "written", session.session_id)],
    ), rows
    assert session.inbox is not None
    (frame,) = session.inbox.frames(wait=0.5, count=2)
    source = json.loads(frame)["message"]["content"].splitlines()[0]
    assert alias in source and base not in source, source

    expect_no_notice(project.prompt(session.session_id), channel)
    rows = project.wake_rows(message["id"], count=2)
    assert [row["stage"] for row in rows] == ["delivered", "delivered"], rows
    assert {cursor_at(project, channel, name) for name in (base, alias)} == {parse_utc(message["created_at"])}, rows
    print("ok   cc delivery: two names for one session share one frame and both watermarks advance")


def _delivery_gap(project: Project, host: FakeCcHost, folder: Path,
                  push_headers: dict[str, str], skip_headers: dict[str, str]) -> None:
    session = host.session(folder, "gap")
    mention = project.start(session)
    channel = "team:gap"
    cases = (("prefix", push_headers, "written"), ("gap", skip_headers, "skipped"),
             ("tail", push_headers, "written"))
    messages = []
    for label, headers, expected in cases:
        message = _stored(project, channel, mention, headers, content=f"gap test {label}")
        (row,) = project.wake_rows(message["id"])
        assert row["stage"] == expected, row
        messages.append(message)

    notice = project.prompt(session.session_id)
    stages = [project.wake_rows(message["id"])[0]["stage"] for message in messages]
    assert stages == ["delivered", "skipped", "delivered"], stages
    assert cursor_at(project, channel, mention) == parse_utc(messages[0]["created_at"]), notice
    assert unread_in(project, mention) == {channel: 2}, notice
    assert f'channel_read(channel="{channel}")' in notice["model_text"], notice
    print("ok   cc delivery: the watermark stops at the first undelivered mention")


def _two_channel_notice(project: Project, host: FakeCcHost, folder: Path, headers: dict[str, str]) -> None:
    session = host.session(folder, "two")
    mention = project.start(session)
    channels = {"team:unread-one": 2, "team:unread-two": 2}
    for channel, count in channels.items():
        for index in range(count):
            _stored(project, channel, mention, headers, content=f"unread smoke {index}")
    notice = project.prompt(session.session_id)
    user_line = next((line for line in notice["user_text"].splitlines() if "点名" in line), "")
    assert "2 个频道" in user_line and "共 4 条" in user_line and "team:unread-two" in user_line, notice
    assert unread_in(project, mention) == channels, notice
    assert all(f'channel_read(channel="{name}")' in notice["model_text"] for name in channels), notice
    print("ok   cc delivery: two unread channels name the newest sender's channel and show a total of four")


def _at_once(run: Callable[[int], T]) -> Iterator[T]:
    """Release the HTTP clients together before sampling results as requests complete."""
    ready = Barrier(CONCURRENT, timeout=10)

    def request(index: int) -> T:
        ready.wait()
        return run(index)

    with ThreadPoolExecutor(max_workers=CONCURRENT) as pool:
        requests = [pool.submit(request, index) for index in range(CONCURRENT)]
        for future in as_completed(requests):
            yield future.result()


def _concurrent_delivery(project: Project, host: FakeCcHost, folder: Path, headers: dict[str, str]) -> None:
    session = host.session(folder, "burst", status="busy")
    mention = project.start(session)
    channel = "team:burst"
    bodies = [f"concurrent smoke body {index:02}" for index in range(CONCURRENT)]
    # Initialise urllib's shared opener before starting multiple client threads.
    assert unread_in(project, mention) == {}
    messages = list(_at_once(lambda index: _stored(project, channel, mention, headers, content=bodies[index])))
    assert len({message["id"] for message in messages}) == CONCURRENT, messages
    for message in messages:
        (row,) = project.wake_rows(message["id"])
        assert row["stage"] == "written" and row["target_session_id"] == session.session_id, row
    assert session.inbox is not None
    frames = session.inbox.frames(wait=5, count=CONCURRENT)
    observed_bodies = [json.loads(frame)["message"]["content"].splitlines()[1] for frame in frames]
    assert Counter(observed_bodies) == Counter(bodies), observed_bodies
    print("ok   cc delivery: 48 simultaneous sends produce one ledger row and one real socket frame each")

    watermarks = []
    assert cursor_at(project, channel, mention) is None
    for notice in _at_once(lambda _index: project.prompt(session.session_id)):
        expect_no_notice(notice, channel)
        watermark = cursor_at(project, channel, mention)
        assert watermark is not None, notice
        watermarks.append(watermark)
    assert watermarks == sorted(watermarks), watermarks
    assert watermarks[-1] == max(parse_utc(message["created_at"]) for message in messages), watermarks
    assert unread_in(project, mention) == {}
    assert all(project.wake_rows(message["id"])[0]["stage"] == "delivered" for message in messages)
    print("ok   cc delivery: 48 simultaneous turns leave a monotonic watermark at the last delivered message")


def cc_delivery_cases(project: Project, host: FakeCcHost,
                      push_headers: dict[str, str], skip_headers: dict[str, str]) -> None:
    folder = host.folder("cc-delivery", "中文")
    _turn_window(project, host, folder, push_headers)
    _alias_delivery(project, host, folder, push_headers)
    _delivery_gap(project, host, folder, push_headers, skip_headers)
    _two_channel_notice(project, host, folder, skip_headers)
    _concurrent_delivery(project, host, folder, push_headers)
