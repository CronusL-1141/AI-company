"""On-demand window inventory and mention receipts through the channel API."""

import asyncio
import os
import sqlite3
from contextlib import closing
from dataclasses import replace
from uuid import uuid4

import psutil

from aiteam.api import codex_views, codex_vscode, codex_windows
from aiteam.api.wake_push import codex, registry
from aiteam.storage.session_launches import SessionLaunchStore
from aiteam.types import HarnessId, SessionLaunch
from tests.unit._codex_installs import recorded_calls, recording_codex

from ..identity.world import codex_thread


def _view(wake, pid, thread, *, source="terminal", mode="standalone", cwd=None, home=None):
    return codex_windows.CodexWindow(
        window_id=f"ui-{pid}", pid=pid, process_start_token=12.0,
        thread_id=thread, cwd=cwd or wake.root, codex_home=home or wake.tmp_path,
        launch_source=source, mode=mode, cwd_kind="thread" if thread else "launch",
        reason="" if thread else "thread_unknown",
    )


def _writer(view, *, daemon_pid=None):
    return codex_windows.WindowTarget(
        view.thread_id, daemon_pid or view.pid, 12.0, "daemon" if daemon_pid else "standalone",
        None if daemon_pid else view.cwd, view.codex_home, None, window_unambiguous=not daemon_pid,
    )


def _observe(monkeypatch, views, writers):
    def discover(*, refresh=False):
        grouped = {}
        for writer in writers:
            grouped[writer.thread_id] = (*grouped.get(writer.thread_id, ()), writer)
        return codex_windows.WindowSnapshot(grouped, True, windows=tuple(views))

    monkeypatch.setattr(codex_windows, "discover", discover)


async def _roster(wake, **query):
    return await wake.get("/api/channels/identities", project_id=wake.project_id, **query)


def _confirmed(data: dict) -> list[dict]:
    return [{**row["codex_window"], "base_name": row["base_name"]}
            for row in data["items"] if "codex_window" in row]


async def test_os_lists_interfaces_and_tracks_a_switch_while_old_writers_remain(wake, monkeypatch):
    # Given two interfaces and a shared server that keeps the old threads loaded.
    first = _view(wake, 51, codex_thread("aaaa11111111"), mode="daemon")
    second = _view(wake, 52, codex_thread("bbbb22222222"), mode="daemon")
    views = [first, second]
    writers = [_writer(view, daemon_pid=81) for view in views]
    _observe(monkeypatch, views, writers)
    roster = await _roster(wake)
    windows = roster["codex_windows"]
    assert (windows["total"], windows["unknown_threads"]) == (2, 0)
    assert "items" not in windows
    original = {row["thread_id"]: row for row in _confirmed(roster)}
    assert set(original) == {first.thread_id, second.thread_id}
    assert all(row["mode"] == "daemon" and row["source"] == "terminal" for row in original.values())

    # When one interface closes and the other switches threads without changing its pid.
    current = replace(second, thread_id=codex_thread("cccc33333333"))
    views[:] = [current]
    writers.append(_writer(current, daemon_pid=81))
    after = await _roster(wake)
    assert after["codex_windows"]["total"] == 1
    [row] = _confirmed(after)
    assert row["thread_id"] == current.thread_id
    assert row["window_id"] == original[second.thread_id]["window_id"]
    assert row["codex_home"] == str(wake.tmp_path)

    # Then the two old addresses never wake a hidden or closed thread.
    reply = (await wake.send([r["base_name"] for r in original.values()] + [row["base_name"]])).json()
    await wake.settled()
    assert {r["mention"] for r in reply["wake_skipped"]} == {r["base_name"] for r in original.values()}
    assert wake.delivered_to(HarnessId.CODEX) == [current.thread_id]


async def test_unknown_thread_windows_are_counted_but_never_assigned_a_guessed_name(wake, monkeypatch):
    folder = wake.root / "child"
    folder.mkdir()
    await wake.repo.create_project(name="child", root_path=str(folder))
    first = _view(wake, 50, codex_thread("aa1111112345"), source="orca")
    other = _view(wake, 60, None, cwd=folder)
    unknown = _view(wake, 70, None, mode="daemon")
    _observe(monkeypatch, [first, unknown, other], [_writer(first)])

    data = await _roster(wake, include_unknown_windows=True, limit=1)
    windows = data["codex_windows"]
    assert (windows["total"], windows["unknown_threads"], windows["truncated"]) == (2, 1, False)
    [known] = _confirmed(data)
    assert known["source"] == "orca" and known["thread_id"] == first.thread_id
    [row] = windows["items"]
    assert row["source"] == "terminal" and row["thread_id"] is None and "base_name" not in row
    assert row["reason"] == "thread_unknown"
    handle = row["window_id"]
    response = (await wake.send([handle])).json()
    assert response["wake_skipped"] == [{"mention": handle, "reason": "codex_window_unknown"}]
    assert response["unheld"][0]["status"] == "holder_unknown"
    await wake.settled()
    assert not wake.delivered_to(HarnessId.CODEX)


async def test_launch_provenance_follows_the_same_window_after_new(wake, monkeypatch):
    launch = await SessionLaunchStore(wake.repo.db_url).create(SessionLaunch(
        id=str(uuid4()), host="codex", cwd=str(wake.root), project_id=wake.project_id,
        prompt="private initial message", status="opened",
    ))
    original = replace(_view(wake, 55, codex_thread("aba1aaab1111"), source="orca"), launch_id=launch.id)
    views = [original]
    writers = [_writer(original)]
    _observe(monkeypatch, views, writers)
    initial = await _roster(wake)
    [start] = _confirmed(initial)
    assert start["source"] == "os" and start["interface"] == "orca"
    assert "private initial message" not in str(initial)
    views[0] = replace(original, thread_id=codex_thread("abab22223333"))
    writers[:] = [_writer(views[0])]
    [after] = _confirmed(await _roster(wake))
    assert after["window_id"] == start["window_id"] and after["source"] == "os"
    assert after["thread_id"] != start["thread_id"]


async def test_display_switch_after_the_receipt_prevents_dispatch_to_an_old_writer(wake, monkeypatch):
    current = _view(wake, 98, codex_thread("aa112233ccdd"), mode="daemon")
    views = [current]
    writers = [_writer(current, daemon_pid=930)]
    _observe(monkeypatch, views, writers)
    [row] = _confirmed(await _roster(wake))
    # Exercise the real final check, replacing only the external executable.
    binary = recording_codex(wake.tmp_path / "bin")
    monkeypatch.setitem(registry.TRANSPORTS, HarnessId.CODEX, codex.TRANSPORT)
    reached = asyncio.Event()

    async def switch(_home):
        views[0] = replace(current, thread_id=codex_thread("dd112233ccdd"))
        writers.append(_writer(views[0], daemon_pid=930))
        reached.set()
        return binary

    monkeypatch.setattr(codex, "_find", switch)
    await wake.send([row["base_name"]])
    await wake.settled()
    assert reached.is_set()
    assert recorded_calls(wake.tmp_path / "bin") == []
    assert wake.outcome(row["base_name"])[:2] == ("skipped", "codex_window_unknown")


async def test_editor_tabs_report_binding_only_and_ignore_other_panels(wake, monkeypatch):
    # The webview may have navigated without changing the URI in TabGroups.
    initial = codex_thread("ab3100000001")
    tab = replace(_view(wake, 51, initial, source="vscode", mode="app-server"),
                  reason="vscode_thread_uri", cwd_kind="workspace", active=True, codex_home=None)
    draft = replace(tab, window_id="tab2", thread_id=None, active=False, reason="vscode_unbound_editor")
    panel = replace(draft, window_id="settings", reason="vscode_unclassified_panel")
    tabs = [tab, draft, panel]
    monkeypatch.setattr(codex_vscode, "read_vscode_tabs", lambda: tuple(tabs))
    _observe(monkeypatch, [], [_writer(tab, daemon_pid=99)])
    # Its former thread's cwd is not evidence for the current editor.
    monkeypatch.setattr(codex_views, "_thread_cwd", lambda _: wake.tmp_path)
    opened = (await _roster(wake, include_unknown_windows=True))["codex_windows"]
    assert (opened["total"], opened["unknown_threads"], opened["unclassified_panels"]) == (2, 2, 1)
    row = next(row for row in opened["items"] if row["active"])
    assert row["thread_id"] is row["codex_home"] is None and "base_name" not in row
    assert row["cwd_kind"] == "workspace" and row["reason"] == "vscode_thread_uri"
    response = (await wake.send([row["window_id"]])).json()
    assert response["wake_skipped"][0]["reason"] == "codex_window_unknown"
    tabs[:] = [replace(draft, active=True)]
    result = (await _roster(wake))["codex_windows"]
    assert (result["total"], result["unknown_threads"]) == (1, 1)
    assert "items" not in result
    await wake.settled()
    assert not wake.delivered_to(HarnessId.CODEX)


async def test_shared_writer_cwd_cannot_assign_another_projects_window(wake, monkeypatch):
    child = wake.root / "nested"
    child.mkdir()
    await wake.repo.create_project(name="nested", root_path=str(child))
    first = replace(_view(wake, 55, codex_thread("aa1122334455"), mode="daemon", cwd=child),
                    cwd_kind="launch")
    second = replace(first, window_id="other", pid=56, thread_id=codex_thread("bb1122334455"), cwd=wake.root)
    writers = [replace(_writer(view, daemon_pid=115), cwd=wake.root) for view in [first, second]]
    _observe(monkeypatch, [first, second], writers)
    monkeypatch.setattr(codex_views, "_thread_cwd",
                        lambda owner: wake.root if owner.thread_id == first.thread_id else child)
    result = await _roster(wake)
    assert result["codex_windows"]["total"] == 1
    [row] = _confirmed(result)
    assert row["thread_id"] == first.thread_id and row["cwd_kind"] == "thread"
    assert second.thread_id not in str(result)


async def test_launch_directory_cannot_confirm_itself_on_the_next_lookup(wake, monkeypatch):
    view = replace(_view(wake, 68, codex_thread("ae2233445566")),
                   cwd_kind="launch", reason="thread-cwd-unverified")
    _observe(monkeypatch, [view], [_writer(view)])
    monkeypatch.setattr(codex_views, "_thread_cwd", lambda _: None)
    initial = await _roster(wake)
    again = await _roster(wake)
    assert initial == again
    assert _confirmed(again)[0]["cwd_kind"] == "launch"


async def test_shared_address_with_only_an_unknown_interface_explains_skipped_wake(wake, monkeypatch):
    _observe(monkeypatch, [_view(wake, 90, None, mode="unknown")], [])
    result = (await wake.send(["leader-codex"])).json()
    assert result["wake_skipped"] == [{"mention": "leader-codex", "reason": "codex_window_unknown"}]
    assert result["unheld"][0]["status"] == "holder_unknown"
    await wake.settled()
    assert not wake.delivered_to(HarnessId.CODEX)


async def test_a_stale_vscode_uri_does_not_hide_a_confirmed_terminal(wake, monkeypatch):
    view = _view(wake, 52, codex_thread("ad1122334455"))
    _observe(monkeypatch, [view], [_writer(view)])
    await _roster(wake)
    tab = replace(view, pid=65, launch_source="vscode", mode="app-server",
                  reason="vscode_thread_uri", cwd_kind="workspace", window_id="tab")
    monkeypatch.setattr(codex_vscode, "read_vscode_tabs", lambda: (tab,))
    roster = await _roster(wake)
    windows = roster["codex_windows"]
    assert (windows["total"], windows["unknown_threads"]) == (2, 1)
    [terminal] = _confirmed(roster)
    assert terminal["source"] == "terminal"
    assert terminal["reason"] is None
    await wake.send([terminal["base_name"]])
    await wake.settled()
    assert wake.delivered_to(HarnessId.CODEX) == [view.thread_id]


def test_thread_cwd_requires_the_exact_writer_and_one_live_state_database(tmp_path):
    thread = codex_thread("cc5511223344")
    started = codex_windows.codex_process_start(psutil.Process())
    writer = codex_windows.WindowTarget(thread, os.getpid(), started, "daemon", None, tmp_path, None)
    with closing(sqlite3.connect(tmp_path / "state_5.sqlite")) as db:
        db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, cwd TEXT)")
        db.execute("INSERT INTO threads VALUES (?, ?)", (thread, str(tmp_path)))
        db.commit()
        assert codex_views._thread_cwd(writer) == tmp_path
        assert codex_views._thread_cwd(replace(writer, process_start_token=started + 1)) is None
        assert codex_views._thread_cwd(replace(writer, thread_id=codex_thread("aa0011223344"))) is None
        other = tmp_path / "other"
        other.mkdir()
        with closing(sqlite3.connect(other / "state_5.sqlite")):
            assert codex_views._thread_cwd(writer) is None
    assert codex_views._thread_cwd(writer) is None
