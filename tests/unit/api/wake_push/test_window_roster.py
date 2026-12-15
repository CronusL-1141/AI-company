"""On-demand window inventory and mention receipts through the channel API."""

import asyncio
import json
import os
import sqlite3
import sys
from contextlib import closing
from dataclasses import replace
from uuid import uuid4

import psutil
import pytest

from aiteam.api import _codex_state, codex_views, codex_vscode, codex_windows
from aiteam.api.codex_windows import discover as native_discover
from aiteam.api.wake_push import codex, registry
from aiteam.storage.session_launches import SessionLaunchStore
from aiteam.types import ChannelSessionIdentity, HarnessId, SessionLaunch
from tests.unit._codex_installs import recorded_calls, recording_codex

from ..identity.world import codex_thread
from ..test_codex_windows import _STALE, _THREAD, _inspect_fixture, _terminal_client

_NATIVE_TUI = pytest.mark.skipif(sys.platform not in {"darwin", "linux"}, reason="needs native PTY and writer locks")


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
    return [{**row["codex_window"], "name": row["name"]}
            for row in data["items"] if "codex_window" in row]


async def _assert_rejected_address(wake, address, reason, *, valid_name=None):
    mentions = [address] if valid_name is None else [valid_name, address]
    response = await wake.send(mentions, channel="team:rejected")
    assert response.status_code == 400, response.text
    reply = response.json()
    assert reply["success"] is False and reply["error"]
    [rejected] = reply["rejected"]
    assert (rejected["mention"], rejected["reason"]) == (address, reason)
    assert rejected["explain"]
    await wake.settled()
    assert await wake.get("/api/channels/team:rejected/messages") == []
    assert wake.rows() == []
    assert wake.delivered_to(HarnessId.CODEX) == []


def _native_state(path, cwd, *, archived=True):
    with closing(sqlite3.connect(path)) as db, db:
        # Projection of the native schema used to attribute the exact held thread IDs.
        db.executescript("""
            CREATE TABLE threads (
                id TEXT PRIMARY KEY, cwd TEXT NOT NULL, archived INTEGER NOT NULL,
                source TEXT NOT NULL, thread_source TEXT, attached_thread_parent_id TEXT
            );
            CREATE TABLE thread_spawn_edges (
                parent_thread_id TEXT NOT NULL, child_thread_id TEXT NOT NULL PRIMARY KEY, status TEXT NOT NULL
            );
        """)
        source = json.dumps({"subagent": {"thread_spawn": {"parent_thread_id": _THREAD, "depth": 1}}})
        db.executemany("INSERT INTO threads VALUES (?, ?, ?, ?, ?, NULL)", [
            (_THREAD, str(cwd), 0, "cli", "user"),
            (_STALE, str(cwd), int(archived), source, "subagent"),
        ])
        db.execute("INSERT INTO thread_spawn_edges VALUES (?, ?, 'open')", (_THREAD, _STALE))


@pytest.mark.parametrize("archived", [False, True], ids=["two-running", "mixed"])
def test_every_extra_writer_must_be_a_direct_child(tmp_path, archived):
    state = tmp_path / "state_5.sqlite"
    _native_state(state, tmp_path, archived=archived)
    sibling = str(uuid4())
    locks = (sibling, _THREAD, _STALE)
    with closing(sqlite3.connect(state)) as db, db:
        db.execute("INSERT INTO threads SELECT ?, cwd, 0, source, thread_source, NULL FROM threads WHERE id = ?",
                   (sibling, _STALE))
        db.execute("INSERT INTO thread_spawn_edges VALUES (?, ?, 'open')", (_THREAD, sibling))
        assert _codex_state.standalone_root(db, locks) == _codex_state.StandaloneRoot(_THREAD, tmp_path)
        # A single unproven writer invalidates the whole selection.
        db.execute("DELETE FROM thread_spawn_edges WHERE child_thread_id = ?", (sibling,))
        assert _codex_state.standalone_root(db, locks) is None


@pytest.fixture()
def native_account(profile_home, monkeypatch):
    monkeypatch.setattr(codex_windows, "discover", native_discover)
    return profile_home


@pytest.fixture()
def queue_binary(wake, monkeypatch):
    folder = wake.tmp_path / "bin"
    binary = recording_codex(folder)
    monkeypatch.setitem(registry.TRANSPORTS, HarnessId.CODEX, codex.TRANSPORT)

    async def find(_home):
        return binary

    monkeypatch.setattr(codex, "_find", find)
    return binary


@_NATIVE_TUI
@pytest.mark.parametrize(
    ("writer_count", "in_project", "cwd_kind", "archived"),
    [(2, True, "thread", True), (1, False, "identity", True), (2, False, "identity", True),
     (2, True, "thread", False), (2, False, "identity", False)],
    ids=["archived-child", "historical-project", "both", "active-child", "active-child-historical-project"],
)
async def test_standalone_root_stays_reachable(
    wake, monkeypatch, native_account, queue_binary, writer_count, in_project, cwd_kind, archived,
):
    # Given a known root session, a live TUI, and a database outside the Codex account directory.
    name = await wake.codex_session(_THREAD)
    cwd = wake.root if in_project else native_account
    state = wake.tmp_path / "state_5.sqlite"
    _native_state(state, cwd, archived=archived)
    with _terminal_client(native_account, writers=writer_count, cwd=cwd, open_files=(state,)) as pid:
        # The launch argument points at the child. The current thread comes from native evidence.
        _inspect_fixture(monkeypatch, pid, "resume", _STALE, "--no-daemon")
        roster = await _roster(wake)
        assert [r["presence"] for r in roster["items"] if "codex_window" in r] == ["present"]
        [row] = _confirmed(roster)
        assert (row["thread_id"], row["name"], row["cwd_kind"]) == (_THREAD, name, cwd_kind)
        assert row["cwd"] == str(wake.root.resolve())

        # Then sending to its current name selects the root with its account.
        reply = (await wake.send([name])).json()
        await wake.settled()
        assert reply["wake_skipped"] == []
        [call] = recorded_calls(queue_binary.parent)
        assert call["argv"][:3] == ["queue", "--thread", _THREAD]
        assert call["codex_home"] == str(native_account.resolve())


@_NATIVE_TUI
@pytest.mark.parametrize(("statement", "thread_id"), [
    ("UPDATE threads SET archived = 2 WHERE id = ?", _STALE),
    ("UPDATE threads SET source = json_set(source, '$.subagent.thread_spawn.depth', 2) WHERE id = ?", _STALE),
    ("UPDATE threads SET archived = 0, attached_thread_parent_id = id WHERE id = ?", _STALE),
    ("UPDATE threads SET source = 'cli' WHERE id = ?", _STALE),
    (f"UPDATE threads SET source = replace(source, '{_THREAD}', '{_STALE}') WHERE id = ?", _STALE),
    ("DELETE FROM thread_spawn_edges WHERE child_thread_id = ?", _STALE),
    ("UPDATE thread_spawn_edges SET parent_thread_id = child_thread_id WHERE child_thread_id = ?", _STALE),
    ("DELETE FROM threads WHERE id = ?", _STALE),
    ("UPDATE threads SET attached_thread_parent_id = id WHERE id = ?", _THREAD),
    ("UPDATE threads SET source = 'exec' WHERE id = ?", _THREAD),
], ids=["invalid-archive", "grandchild", "attached-elsewhere",
        "archive-without-source", "conflicting-source", "missing-edge", "conflicting-edge",
        "missing-thread", "attached-root", "non-cli-root"])
async def test_child_writer_requires_unconflicted_native_lineage(
    wake, monkeypatch, native_account, statement, thread_id,
):
    # Given a resume argument and an apparent root/child pair with incomplete or conflicting proof.
    name = await wake.codex_session(_THREAD)
    state = wake.tmp_path / "state_5.sqlite"
    _native_state(state, wake.root)
    with closing(sqlite3.connect(state)) as db, db:
        db.execute(statement, (thread_id,))

    with _terminal_client(native_account, writers=2, cwd=wake.root, open_files=(state,)) as pid:
        _inspect_fixture(monkeypatch, pid, "resume", _THREAD, "--no-daemon")
        # Then neither held lock grants a channel address to this window.
        data = await _roster(wake)
        assert (data["codex_windows"]["total"], data["codex_windows"]["unknown_threads"]) == (1, 1)
        assert _confirmed(data) == []
        reply = (await wake.send([name])).json()
        assert reply["wake_skipped"] == [{"mention": name, "reason": "codex_window_unknown"}]
        await wake.settled()
        assert not wake.delivered_to(HarnessId.CODEX)


@_NATIVE_TUI
@pytest.mark.parametrize("writers", [1, 2], ids=["alone", "with-child"])
@pytest.mark.parametrize("historical", [False, True], ids=["current", "resumed-outside-project"])
async def test_idle_writer_is_addressed_once_after_closing_state(
    wake, monkeypatch, native_account, queue_binary, writers, historical,
):
    # Given a local writer that kept its locks after the state connection went idle.
    name = await wake.codex_session(_THREAD)
    cwd = native_account if historical else wake.root
    _native_state(native_account / "state_5.sqlite", cwd, archived=False)
    with _terminal_client(native_account, writers=writers, cwd=cwd) as pid:
        _inspect_fixture(monkeypatch, pid, "--no-daemon")
        assert not any(f.path.endswith("state_5.sqlite") for f in psutil.Process(pid).open_files())
        # When the name is mentioned, only the verified root receives one native pointer.
        response = await wake.send([name])
        await wake.settled()
        assert response.status_code == 201, response.text
        assert response.json()["wake_skipped"] == []
        [call] = recorded_calls(queue_binary.parent)
        assert call["argv"][:3] == ["queue", "--thread", _THREAD]
        assert call["codex_home"] == str(native_account)
        [row] = _confirmed(await _roster(wake))
        assert row["thread_id"] == _THREAD
        assert row["cwd_kind"] == ("identity" if historical else "thread")


@_NATIVE_TUI
@pytest.mark.parametrize("opened", [True, False], ids=["open-state", "idle"])
async def test_resume_does_not_choose_between_two_active_roots(wake, monkeypatch, native_account, opened):
    state = native_account / "state_5.sqlite"
    _native_state(state, wake.root)
    with closing(sqlite3.connect(state)) as db, db:
        db.execute("UPDATE threads SET archived = 0, source = 'cli', thread_source = 'user' WHERE id = ?", (_STALE,))
        db.execute("DELETE FROM thread_spawn_edges WHERE child_thread_id = ?", (_STALE,))
    with _terminal_client(native_account, writers=2, cwd=wake.root, open_files=(state,) if opened else ()) as pid:
        _inspect_fixture(monkeypatch, pid, "resume", _THREAD, "--no-daemon")
        assert _confirmed(await _roster(wake)) == []


@_NATIVE_TUI
@pytest.mark.parametrize("uncertain", ["state-not-open", "two-state-files", "account", "daemon", "remote", "cloud"])
async def test_archived_writer_requires_the_local_tui_and_its_own_open_state(
    wake, monkeypatch, native_account, uncertain,
):
    # Given correct lineage on disk, but no single attributable open database or local TUI.
    state = wake.tmp_path / "state_5.sqlite"
    _native_state(state, wake.root)
    files = (state,)
    if uncertain == "state-not-open":
        files = ()
    if uncertain == "two-state-files":
        other_state = native_account / state.name
        _native_state(other_state, wake.root)
        files += (other_state,)
    if uncertain == "account":
        foreign_home = wake.tmp_path / "foreign"
        foreign_home.mkdir()
        monkeypatch.setattr(psutil.Process, "environ", lambda _: {"CODEX_HOME": str(foreign_home)})
    args = {
        "daemon": ("app-server", "--managed-daemon"),
        "remote": ("--remote", f"unix://{wake.tmp_path}/remote.sock"),
        "cloud": ("--cloud",),
    }.get(uncertain, ("--no-daemon",))
    with _terminal_client(native_account, writers=2, cwd=wake.root, open_files=files) as pid:
        _inspect_fixture(monkeypatch, pid, *args)
        assert _confirmed(await _roster(wake)) == []


@_NATIVE_TUI
@pytest.mark.parametrize("writer_count", [1, 2], ids=["root", "active-child"])
@pytest.mark.parametrize("conflict", ["different-project", "no-identity", "missing-identity-cwd",
                                      "identity-cwd-in-other-project", "non-codex-identity"])
async def test_unregistered_root_cwd_needs_an_existing_consistent_codex_identity(
    wake, monkeypatch, native_account, conflict, writer_count,
):
    # Given a single confirmed root, the saved identity and thread directory must each agree with attribution.
    other_directory = wake.tmp_path / "other-project"
    other_directory.mkdir()
    other_project = await wake.repo.create_project(name="other", root_path=str(other_directory))
    identity_cwd = {
        "missing-identity-cwd": wake.root / "gone",
        "identity-cwd-in-other-project": other_directory,
    }.get(conflict, wake.root)
    if conflict != "no-identity":
        identity = ChannelSessionIdentity(
            session_id=_THREAD, project_id=wake.project_id, base_name="codex-existing",
            harness=HarnessId.CLAUDE_CODE if conflict == "non-codex-identity" else HarnessId.CODEX,
            cwd=str(identity_cwd),
        )
        assert await wake.store.create(identity) == "created"

    state = wake.tmp_path / "state_5.sqlite"
    _native_state(state, other_directory if conflict == "different-project" else native_account, archived=False)
    with _terminal_client(native_account, writers=writer_count, cwd=native_account, open_files=(state,)) as pid:
        _inspect_fixture(monkeypatch, pid, "--no-daemon")
        assert _confirmed(await _roster(wake)) == []
        assert _confirmed(await wake.get("/api/channels/identities", project_id=other_project.id)) == []
    if conflict == "no-identity":
        assert await wake.store.get(_THREAD) is None


@_NATIVE_TUI
@pytest.mark.parametrize("change", ["lost-parent", "pid-reuse", "cwd-moves-to-other-project"])
async def test_standalone_root_is_rechecked_before_cli_dispatch(
    wake, monkeypatch, native_account, queue_binary, change,
):
    name = await wake.codex_session(_THREAD)
    state = wake.tmp_path / "state_5.sqlite"
    cwd = native_account if change == "cwd-moves-to-other-project" else wake.root
    other_project = wake.tmp_path / "other-project"
    other_project.mkdir()
    await wake.repo.create_project(name="other", root_path=str(other_project))
    _native_state(state, cwd, archived=False)
    with _terminal_client(native_account, writers=2, cwd=cwd, open_files=(state,)) as pid:
        _inspect_fixture(monkeypatch, pid, "--no-daemon")
        assert [row["thread_id"] for row in _confirmed(await _roster(wake))] == [_THREAD]

        # When the original proof changes after the send receipt chooses its target.
        async def change_binding(_home):
            if change == "lost-parent":
                with closing(sqlite3.connect(state)) as db, db:
                    db.execute("DELETE FROM thread_spawn_edges WHERE child_thread_id = ?", (_STALE,))
            elif change == "pid-reuse":
                started = codex_windows.codex_process_start(psutil.Process(pid))
                monkeypatch.setattr(codex_windows, "codex_process_start", lambda _: started + 1)
            else:
                with closing(sqlite3.connect(state)) as db, db:
                    db.execute("UPDATE threads SET cwd = ? WHERE id = ?", (str(other_project), _THREAD))
            return queue_binary

        monkeypatch.setattr(codex, "_find", change_binding)
        await wake.send([name])
        await wake.settled()
        # Then preparation of the receipt never authorizes a write with stale evidence.
        assert recorded_calls(queue_binary.parent) == []
        assert wake.outcome(name)[:2] == ("skipped", "codex_window_unknown")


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
    closed_names = {item["name"] for item in original.values()}
    mentions = [*sorted(closed_names), row["name"]]
    response = await wake.send(mentions, channel="team:switch")
    assert response.status_code == 201, response.text
    await wake.settled()
    assert {item["mention"] for item in response.json()["wake_skipped"]} == closed_names
    [stored] = await wake.get("/api/channels/team:switch/messages")
    assert stored["mentions"] == mentions
    [delivery] = wake.transports[HarnessId.CODEX].delivered
    assert (delivery[0].session_id, delivery[1].mention) == (current.thread_id, row["name"])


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
    assert row["source"] == "terminal" and row["thread_id"] is None
    assert "name" not in row and "base_name" not in row
    assert row["reason"] == "thread_unknown"
    await _assert_rejected_address(wake, row["window_id"], "window_handle", valid_name=known["name"])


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
    await wake.send([row["name"]])
    await wake.settled()
    assert reached.is_set()
    assert recorded_calls(wake.tmp_path / "bin") == []
    assert wake.outcome(row["name"])[:2] == ("skipped", "codex_window_unknown")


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
    assert row["thread_id"] is row["codex_home"] is None
    assert "name" not in row and "base_name" not in row
    assert row["cwd_kind"] == "workspace" and row["reason"] == "vscode_thread_uri"
    await _assert_rejected_address(wake, row["window_id"], "window_handle")
    tabs[:] = [replace(draft, active=True)]
    result = (await _roster(wake))["codex_windows"]
    assert (result["total"], result["unknown_threads"]) == (1, 1)
    assert "items" not in result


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


async def test_shared_name_is_rejected_even_when_an_unknown_codex_window_is_open(wake, monkeypatch):
    _observe(monkeypatch, [_view(wake, 90, None, mode="unknown")], [])
    await _assert_rejected_address(wake, "leader-codex", "shared_name_retired")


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
    await wake.send([terminal["name"]])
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
