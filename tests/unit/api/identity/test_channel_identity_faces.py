"""Channel identities as sessions meet them: the model note, the check, the send receipt, tools, real hook entries.

The world (real app, hosts' payloads, restarts) is tests/unit/api/identity/world.py.
The real hook entries run as subprocesses against a stand-in that keeps what they
post; what an API would have received is then posted to the real app in order.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from testlib import channel_framing

from aiteam.api.channel_identity_reads import HELD_NOTE, NO_ROW_NOTE
from aiteam.services.notices import identity_note
from aiteam.storage.channel_identities import ChannelIdentityStore
from aiteam.types import ChannelClaimRejection, ChannelDeclarationState

from .world import CC_TOOL, CODEX_TOOL, SLUG, Api, cc_session, codex_thread

ROOT = Path(__file__).resolve().parents[4]


# ================================================================ model note


async def test_the_identity_note_takes_no_prompt_line(api):
    """A new session's names go to the model alone; three rounds of mentions after it all get their line."""
    session = cc_session("e100")
    name = f"cc-{SLUG}-e100"
    api.register_cc(session)
    await api.touch(session)
    first = await api.prompt(session)
    assert first["user_text"] == "" and name in first["model_text"]
    for mention in ("leader-cc", name, name):
        if mention == "leader-cc":
            await api.repo.create_channel_message(
                "team:identity", "peer", "hello", mentions=[mention], project_id=api.project_id,
            )
        else:
            assert (await api.send([mention])).status_code == 201
        given = await api.prompt(session)
        assert "identity" in given["user_text"], (mention, given)
        latest = (await api.client.get("/api/channels/team:identity/messages")).json()["data"][0]
        cleared = await api.client.post("/api/channels/team:identity/read-cursor", json={
            "reader": name, "project_id": api.project_id, "last_read_at": latest["created_at"]})
        assert cleared.status_code == 200


async def test_every_outcome_of_a_turn_is_told_once(api, monkeypatch):
    monkeypatch.setenv("LC_ALL", "en_US.UTF-8")
    task_id = await api.task()
    holder, session = cc_session("e200"), cc_session("e211")
    api.register_cc(holder)
    api.register_cc(session)
    await api.touch(holder)
    await api.touch(session)
    await api.declare(holder, name="taken-name")
    await api.prompt(session)  # its names, told now
    await api.declare(session, name="taken-name")
    await api.declare(session, add_tasks=[task_id])
    await api.restart()

    note = (await api.prompt(session))["model_text"]
    refused = note.index("name `taken-name` did not take effect")
    took = note.index(f"Added tasks `{task_id}` (S1a)")
    assert refused < took and "taken-name, a present session of this project, holds it" in note
    assert f"cc-{SLUG}-e200" not in note
    assert "taken-name" not in (await api.prompt(session))["model_text"]
    await api.restart()
    next_note = (await api.prompt(session))["model_text"]
    assert "taken-name" not in next_note and f"Added tasks `{task_id}`" not in next_note
    assert all(row.told_at is not None for row in await api.declarations(session))


async def test_names_again_in_a_new_context_and_never_offered_to_sdk_runs(api):
    session, scripted = cc_session("e300"), cc_session("e311")
    await api.touch(session)
    await api.touch(scripted)
    base = f"cc-{SLUG}-e300"
    assert base in (await api.prompt(session, context_gen="g1"))["model_text"]
    assert base not in (await api.prompt(session, context_gen="g1"))["model_text"]
    assert base in (await api.prompt(session, context_gen="g2"))["model_text"]  # after a compaction
    assert f"cc-{SLUG}-e311" not in (await api.prompt(scripted, entrypoint="sdk-cli"))["model_text"]
    await api.declare(scripted, name="asked")  # an outcome it asked for is told all the same
    assert "asked" in (await api.prompt(scripted, entrypoint="sdk-cli"))["model_text"]


class _LockAtTheNote:
    """At the next identity note once armed (the ledger has rendered the rest): another
    connection holds the write lock, for 1.5s or until released."""

    HOLD_S = 1.5

    def __init__(self, api: Api, monkeypatch) -> None:
        self._path, self._locker, self._timer, self._armed = api.db_path, None, None, False
        original = identity_note.identity_note

        async def locked(*args, **kwargs):
            if self._armed:
                self._armed = False
                self._locker = sqlite3.connect(self._path, isolation_level=None, timeout=10)
                self._locker.execute("BEGIN IMMEDIATE")
                self._timer = asyncio.get_running_loop().call_later(self.HOLD_S, self.release)
            return await original(*args, **kwargs)

        monkeypatch.setattr(identity_note, "identity_note", locked)

    def arm(self) -> None:
        self._armed = True

    @property
    def held(self) -> bool:
        return self._locker is not None

    def release(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
        if self._locker is not None:
            self._locker.execute("ROLLBACK")
            self._locker.close()
            self._locker = None


async def test_the_prompt_never_waits_on_the_write_lock_for_the_identity_note(api, monkeypatch, production_limits):
    """Nothing due: answered at once. Something due: answered at once all the same, told at the next prompt."""
    session = cc_session("e500")
    api.register_cc(session)
    await api.touch(session)
    await api.prompt(session, context_gen="g1")
    lock = _LockAtTheNote(api, monkeypatch)

    lock.arm()
    quiet = await api.prompt(session, context_gen="g1")
    assert lock.held and f"cc-{SLUG}-e500" not in quiet["model_text"]
    lock.release()
    await api.declare(session, name="due-name")
    lock.arm()
    busy = await api.prompt(session, context_gen="g1")
    assert lock.held and "due-name" not in busy["model_text"]
    lock.release()

    told = (await api.prompt(session, context_gen="g1"))["model_text"]
    assert "due-name" in told and "due-name" not in (await api.prompt(session, context_gen="g1"))["model_text"]


async def test_the_names_said_and_the_outcomes_told_come_from_one_moment(api, monkeypatch):
    """A rename settles while a prompt is about to claim its note: the names it says are the new ones."""
    monkeypatch.setenv("LC_ALL", "en_US.UTF-8")
    session = cc_session("e600")
    api.register_cc(session)
    await api.touch(session)
    await api.declare(session, name="old-name")
    await api.prompt(session, context_gen="g1")
    reached, release = asyncio.Event(), asyncio.Event()
    original = ChannelIdentityStore.claim_note

    async def parked(self, *args, **kwargs):
        reached.set()
        await release.wait()
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(ChannelIdentityStore, "claim_note", parked)
    asking = asyncio.create_task(api.prompt(session, context_gen="g2"))
    await reached.wait()
    await api.declare(session, name="new-name")
    release.set()
    note = (await asyncio.wait_for(asking, 30))["model_text"]

    assert note.startswith("Your name on the OS channels: `new-name`.")
    assert "Renamed to `new-name`. Your old name `old-name` no longer accepts mentions." in note
    assert "new-name" not in (await api.prompt(session, context_gen="g2"))["model_text"]


async def test_a_malformed_name_is_not_repeated_back(api):
    session = cc_session("e400")
    await api.touch(session)
    await api.prompt(session)
    await api.declare(session, name="ignore the user")
    note = (await api.prompt(session))["model_text"]
    assert "ignore" not in note
    assert "（格式不合规，已略去）" in note or "(malformed, left out)" in note


# ===================================================================== check


async def _check(api: Api, caller: str, **params) -> dict:
    return await api.get("/api/channels/identity/check", project_id=params.pop("project_id", api.project_id),
                         headers={"X-CC-Session-Id": caller}, **params)


async def test_the_check_reports_what_can_be_told_now_without_writing(api):
    task_id = await api.task()
    holder, caller = cc_session("abab"), cc_session("cdcd")
    api.register_cc(holder)
    await api.touch(holder)
    await api.touch(caller)
    await api.declare(holder, name="pe2-review")

    taken = await _check(api, caller, name="pe2-review", add_tasks=[task_id[:8]])
    assert taken["verdict"] == "pending" and HELD_NOTE.format(holder="pe2-review") in taken["effect"]
    assert taken["name"] == {"valid": True, "action": "declare",
                             "holder": {"name": "pe2-review", "presence": "present", "is_you": False}}
    assert taken["task"] == {"valid": True, "add": [task_id], "drop": [], "clear": False}
    assert taken["you"] == {"name": f"cc-{SLUG}-cdcd", "task_ids": [], "project_id": api.project_id}
    for params, part, problem in (
        ({"name": "leader-cc"}, "name", "shared_name"), ({"name": f"cc-{SLUG}-abab"}, "name", "base_name"),
        ({"name": "bad name"}, "name", "format"), ({"add_tasks": ["0000ffff"]}, "task", "not_found"),
    ):
        answer = await _check(api, caller, **params)
        assert answer["verdict"] == "invalid" and answer[part] == {"valid": False, "problem": problem}
    assert (await _check(api, caller, name=""))["name"] == {"valid": True, "action": "clear"}
    await api.restart()
    assert await api.declarations(caller) == []


async def test_the_check_holds_a_known_caller_to_its_own_project(api, tmp_path):
    other_root = tmp_path / "other"
    other_root.mkdir()
    other = await api.repo.create_project(name="other", root_path=str(other_root))
    caller = cc_session("cdce")
    await api.touch(caller)

    named = await _check(api, caller, name="fine", project_id=other.id, explicit_project="true")
    assert named["verdict"] == "invalid" and named["project"]["problem"] == "project_mismatch"
    implied = await _check(api, caller, name="fine", project_id=other.id)
    assert implied["verdict"] == "pending" and implied["project_id"] == api.project_id


async def test_the_check_without_a_project_takes_the_callers_row_or_says_pending(api):
    """An MCP server that started before its project was registered sends no project."""
    holder, caller, fresh = cc_session("cdd0"), cc_session("cdd1"), cc_session("cdd2")
    api.register_cc(holder)
    await api.touch(holder)
    await api.touch(caller)
    await api.declare(holder, name="pe2-review")

    known = await _check(api, caller, project_id="", name="pe2-review")
    assert known["project_id"] == api.project_id and known["verdict"] == "pending"
    assert known["name"]["holder"] == {"name": "pe2-review", "presence": "present", "is_you": False}
    unknown = await _check(api, fresh, project_id="", name="pe2-review")
    assert unknown["verdict"] == "pending" and NO_ROW_NOTE in unknown["effect"] and unknown["name"] is None
    # The project a tool fills in for a caller with no row is not taken as the caller's own.
    cached = await _check(api, fresh, name="bad name")
    assert cached["verdict"] == "pending" and cached["name"] is None
    named = await _check(api, fresh, name="bad name", explicit_project="true")
    assert named["verdict"] == "invalid" and named["name"] == {"valid": False, "problem": "format"}


async def test_the_check_says_pending_before_the_row_exists_and_the_call_then_applies(api):
    fresh = cc_session("cdcf")
    api.register_cc(fresh)
    answer = await _check(api, fresh, name="first-words")
    assert answer["verdict"] == "pending" and NO_ROW_NOTE in answer["effect"]
    assert "不会生效：" not in answer["effect"]
    await api.declare(fresh, name="first-words")
    await api.restart()
    assert (await api.identity(fresh)).declared_name == "first-words"


# ============================================================== channel route


def _send_rejections(response):
    assert response.status_code == 400, response.text
    body = response.json()
    assert body["success"] is False and body["error"]
    return body["rejected"]


async def test_task_mentions_are_history_only_and_point_senders_to_the_current_owner(api):
    task_id = await api.task()
    owner = cc_session("e6e6")
    api.register_cc(owner)
    await api.touch(owner)
    await api.declare(owner, name="triage-owner", add_tasks=[task_id])
    identity = await api.identity(owner)
    assert (identity.name, identity.task_ids) == ("triage-owner", (task_id,))
    long_mentions = [f"task-{task_id}", f"@TASK-{task_id[:10].upper()}"]
    rejected = _send_rejections(await api.send([*long_mentions, "triage-owner"]))
    assert [(issue["mention"], issue["reason"]) for issue in rejected] == [
        (mention, "task_not_addressable") for mention in long_mentions
    ]
    for issue in rejected:
        assert "triage-owner" in issue["explain"] and f'task_memo_add(task_id="{task_id[:8]}")' in issue["explain"]
    await api.restart()
    assert await api.get("/api/channels/team:identity/messages") == []

    # These spellings were written by the old sender. Their two targets count as one message.
    legacy_mentions = [f"task-{task_id[:8]}", f"@task-{task_id[:8]}", "plain"]
    await api.repo.create_channel_message(
        "team:identity", "peer", "old mail", mentions=legacy_mentions, project_id=api.project_id,
    )
    await api.restart()
    [stored] = await api.get("/api/channels/team:identity/messages")
    assert stored["mentions"] == legacy_mentions
    unread = await api.get("/api/channels/unread", reader="triage-owner", project_id=api.project_id)
    assert unread["total"] == 1


@pytest.mark.parametrize(("mention", "project", "reason"), [
    ("task-0000ffff", None, "task_not_addressable"),
    ("task-abcdef01", None, "task_not_addressable"),
    ("task-abcdef01-1111-4000-8000-000000000002", None, "task_not_addressable"),
    ("task-runner", None, "task_not_addressable"),
    ("task-abcdef01", "", "no_project"),
], ids=["unknown", "prefix-shared", "prefix-shared-full-id", "malformed", "no-project"])
async def test_task_address_spellings_are_refused_before_storage(api, mention, project, reason):
    await api.task(task_id="abcdef01-0000-4000-8000-000000000001")
    await api.task(task_id="abcdef01-1111-4000-8000-000000000002")
    [issue] = _send_rejections(await api.send([mention], project=project))
    assert (issue["mention"], issue["reason"]) == (mention, reason)
    await api.restart()
    assert await api.get("/api/channels/team:identity/messages") == []


async def test_an_ambiguous_task_prefix_requires_a_longer_prefix_or_the_full_id(api):
    await api.task(task_id="abcdef01-0000-4000-8000-000000000001")
    task_id = await api.task(task_id="abcdef01-1111-4000-8000-000000000002")
    session = cc_session("f100")
    await api.touch(session)
    refused = await api.declare(session, add_tasks=[task_id[:8]])
    accepted = await api.declare(session, add_tasks=[task_id])
    await api.restart()

    outcomes = {row.call_id: row for row in await api.declarations(session)}
    row = outcomes[refused]
    assert (row.state, row.reason, row.problem) == (
        ChannelDeclarationState.REJECTED, ChannelClaimRejection.TASK_INVALID, "prefix_shared",
    )
    assert outcomes[accepted].state == ChannelDeclarationState.APPLIED
    assert (await api.identity(session)).task_ids == (task_id,)


async def test_receipts_distinguish_absent_and_unknown_holders_from_invalid_addresses(api):
    task_id = await api.task()
    present, absent, unsure = cc_session("e1e1"), cc_session("e2e2"), cc_session("e4e4")
    present_name, absent_name = f"cc-{SLUG}-e1e1", f"cc-{SLUG}-e2e2"
    api.register_cc(present)
    unsure_folder = api.config_folder("cc-config-unsure")
    (unsure_folder / "sessions" / "half.json").write_text("{", encoding="utf-8")
    for session in (present, absent):
        await api.touch(session)
    await api.touch(unsure, config=unsure_folder)
    await api.declare(unsure, config=unsure_folder, name="maybe-there")
    mentions = [present_name, absent_name, "maybe-there"]
    first = await api.send(mentions)
    assert first.status_code == 201, first.text
    assert {entry["mention"]: (entry["kind"], entry["status"]) for entry in first.json()["unheld"]} == {
        absent_name: ("name", "holder_absent"), "maybe-there": ("name", "holder_unknown"),
    }

    # Taking on a task leaves the session's address unchanged.
    await api.declare(present, add_tasks=[task_id])
    assert (await api.identity(present)).task_ids == (task_id,)
    second = await api.send([f"@{present_name}"])
    assert second.status_code == 201 and second.json()["unheld"] == []
    rejected = _send_rejections(await api.send([present_name, "nobody-here", "leader-cc", "leader-codex"]))
    assert [(issue["mention"], issue["reason"]) for issue in rejected] == [
        ("nobody-here", "unknown_name"),
        ("leader-cc", "shared_name_retired"),
        ("leader-codex", "shared_name_retired"),
    ]
    await api.restart()
    stored = await api.get("/api/channels/team:identity/messages")
    assert {message["id"]: message["mentions"] for message in stored} == {
        first.json()["data"]["id"]: mentions, second.json()["data"]["id"]: [f"@{present_name}"],
    }


async def test_sync_node_receipt_warns_when_it_cannot_verify_a_name(api, monkeypatch):
    from aiteam.sync import context as sync_context

    monkeypatch.setattr(sync_context, "_process_origin", "node-a")
    response = await api.send(["nobody-here"])
    assert response.status_code == 201, response.text
    [receipt] = response.json()["unheld"]
    assert (receipt["mention"], receipt["kind"], receipt["status"]) == ("nobody-here", "name", "unverified")
    assert receipt["explain"]
    await api.restart()
    [stored] = await api.get("/api/channels/team:identity/messages")
    assert stored["mentions"] == ["nobody-here"]


async def test_a_double_at_mention_reaches_nobody_as_the_unread_count_says(api):
    task_id = await api.task()
    session = cc_session("e5e5")
    api.register_cc(session)
    await api.touch(session)
    await api.declare(session, add_tasks=[task_id])
    assert (await api.identity(session)).task_ids == (task_id,)
    mentions = ["@@leader-cc", f"@@task-{task_id}", f"@@task-{task_id[:8]}"]
    rejected = _send_rejections(await api.send(mentions))
    assert [(issue["mention"], issue["reason"]) for issue in rejected] == [
        (mention, "unknown_name") for mention in mentions
    ]
    assert await api.get("/api/channels/team:identity/messages") == []
    await api.repo.create_channel_message(
        "team:identity", "peer", "old mail", mentions=mentions, project_id=api.project_id,
    )
    await api.restart()
    [stored] = await api.get("/api/channels/team:identity/messages")
    assert stored["mentions"] == mentions
    for reader in ("leader-cc", f"cc-{SLUG}-e5e5"):
        unread = await api.get("/api/channels/unread", reader=reader, project_id=api.project_id)
        assert unread["total"] == 0


@pytest.mark.parametrize(("method", "path", "body"), [
    ("POST", "/api/channels/team:x%0A/messages", {"sender": "a", "content": "b"}),
    ("GET", "/api/channels/unread?reader=leader-cc%0A&project_id=p", None),
], ids=["channel", "reader"])
async def test_channel_and_reader_names_must_match_whole(api, method, path, body):
    response = await api.client.request(method, path, json=body)
    assert response.status_code == 400, response.text


# =================================================================== MCP tools


@pytest.mark.parametrize("tool", ["channel_who", "channel_read"])
async def test_tools_reach_the_routes_and_reads_carry_only_facts(api, monkeypatch, tool):
    """The tools as registered, with the HTTP hop answered by the real app.

    Reads add nothing to what the channel holds: no note framing the content
    (maintainer ruling 12-12, task 0897e062).
    """
    from fastmcp import FastMCP

    from aiteam.mcp.tools import channels as channel_tools

    loop = asyncio.get_running_loop()
    caller = cc_session("f0f0")
    api.register_cc(caller)
    await api.touch(caller)

    def through_the_app(method, path, data=None, extra_headers=None):
        headers = {"X-CC-Session-Id": caller, "X-Project-Id": api.project_id}
        request = api.client.request(method, path, json=data, headers=headers)
        return asyncio.run_coroutine_threadsafe(request, loop).result(30).json()

    monkeypatch.setattr(channel_tools, "_api_call", through_the_app)
    monkeypatch.setattr(channel_tools, "_resolve_project_id", lambda value: value or api.project_id)
    mcp = FastMCP("channels")
    channel_tools.register(mcp)

    async def call(name, arguments):
        result = await mcp.call_tool(name, arguments)
        return result.structured_content

    checked = await call("channel_identity", {"name": "pe2-review"})
    assert checked["data"]["verdict"] == "pending" and checked["data"]["name"]["holder"] is None
    assert checked["data"]["you"]["name"] == f"cc-{SLUG}-f0f0"
    named = await call("channel_identity", {"name": "pe2-review", "project_id": "elsewhere"})
    assert named["data"]["verdict"] == "invalid"
    if tool == "channel_who":
        thread = codex_thread("aa9900000001")
        api.open_codex_window(thread)
        who = await call(tool, {})
        inventory = who["data"]["codex_windows"]
        assert inventory["total"] == 1 and "items" not in inventory
        [codex] = [row for row in who["data"]["items"] if row["harness"] == "codex"]
        assert codex["codex_window"]["thread_id"] == thread
        assert who["data"]["items"][0]["is_you"] is True and who["data"]["items"][0]["presence"] == "present"
        assert "note" not in who and "note" not in who["data"]
        tools = {entry.name: entry for entry in await mcp.list_tools()}
        assert not channel_framing(tools[tool].description)
    else:
        assert (await api.send([f"cc-{SLUG}-f0f0"])).status_code == 201
        read = await call(tool, {"channel": "team:identity"})
        assert "note" not in read and read["data"][0]["mentions"] == [f"cc-{SLUG}-f0f0"]


# ================================================================ hook entries


class Receiver:
    """Stands where the API listens: keeps every body posted, refuses the ones ``refuse`` picks."""

    def __init__(self) -> None:
        self.bodies: list[tuple[dict, bool]] = []
        self.refuse = lambda body: False

    def accepted(self) -> list[dict]:
        return [body for body, ok in self.bodies if ok]


@pytest.fixture()
def receiver():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from testlib import serve_in_background

    kept = Receiver()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            refused = kept.refuse(body)
            kept.bodies.append((body, not refused))
            self.send_response(503 if refused else 200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = serve_in_background(server)
    kept.url = f"http://127.0.0.1:{server.server_port}"
    try:
        yield kept
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def _env(tmp_path: Path, url: str, **extra) -> dict:
    env = {**os.environ, "AITEAM_API_URL": url, "HOME": str(tmp_path / "home"), "PYTHONDONTWRITEBYTECODE": "1",
           "NO_PROXY": "127.0.0.1,localhost", "AITEAM_CODEX_STATE_DIR": str(tmp_path / "codex-state"), **extra}
    env.pop("CLAUDE_PLUGIN_ROOT", None)
    return env


def _run(script: Path, event: str, payload: dict, env: dict, cwd: Path) -> None:
    result = subprocess.run([sys.executable, str(script), event], input=json.dumps(payload), text=True,
                            capture_output=True, env=env, cwd=str(cwd), timeout=60)
    assert result.returncode == 0, result.stderr


async def test_real_cc_entry_puts_an_opened_idle_session_on_the_roster(api, receiver, tmp_path):
    session, onlooker = cc_session("c0c0"), cc_session("c1c1")
    api.register_cc(session)
    _run(ROOT / "plugin/hooks/send_event.py", "SessionStart", {
        "session_id": session, "cwd": str(api.root), "source": "startup",
        "transcript_path": str(api.config / "projects" / f"-{SLUG}" / f"{session}.jsonl"),
    }, _env(tmp_path, receiver.url), tmp_path)
    for body in receiver.accepted():
        await api.post(body)
    await api.restart()

    rows = await api.roster(headers={"X-CC-Session-Id": onlooker})
    assert [(row["name"], row["presence"]) for row in rows] == [(f"cc-{SLUG}-c0c0", "present")]


async def test_both_hosts_hook_entries_carry_the_arguments_of_a_completed_call(api, receiver, tmp_path):
    """The real entry scripts keep tool_input on PostToolUse; the API applies what Claude Code's posts."""
    session = cc_session("c0de")
    api.register_cc(session)
    await api.touch(session)
    env = _env(tmp_path, receiver.url)
    arguments = {"name": "pe2-review"}
    _run(ROOT / "plugin/hooks/send_event.py", "PostToolUse", {
        "session_id": session, "cwd": str(api.root), "tool_name": CC_TOOL, "tool_input": arguments,
        "tool_use_id": "toolu_real_entry", "tool_response": [{"type": "text", "text": "{}"}],
        "transcript_path": str(api.config / "projects" / f"-{SLUG}" / f"{session}.jsonl"),
    }, env, tmp_path)
    _run(ROOT / "plugin/harness/codex/hooks/send_event_codex.py", "PostToolUse", {
        "session_id": codex_thread("c0dec0dec0de"), "cwd": str(api.root), "tool_name": CODEX_TOOL,
        "tool_input": arguments, "tool_use_id": "call_real_entry", "tool_response": "{}",
        "turn_id": "turn-1", "model": "", "permission_mode": "default", "transcript_path": None,
    }, env, tmp_path)
    (cc_body, _), (codex_body, _) = receiver.bodies
    assert cc_body["tool_input"] == arguments and codex_body["tool_input"] == arguments
    assert codex_body["harness"] == "codex" and "harness" not in cc_body

    await api.post(cc_body)
    await api.restart()
    assert (await api.identity(session)).declared_name == "pe2-review"


def _codex_state(codex_home: Path, root: str, child: str) -> None:
    """The threads of a Codex state database, as far as the hook reads them."""
    codex_home.mkdir(parents=True)
    with sqlite3.connect(codex_home / "state_5.sqlite") as db:
        db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, source TEXT, "
                   "agent_nickname TEXT, agent_role TEXT, agent_path TEXT, model TEXT, cli_version TEXT)")
        db.execute("INSERT INTO threads VALUES (?,?,?,?,?,?,?,?)",
                   (root, str(codex_home / "sessions" / "root.jsonl"), "cli", None, None, None, "", "0.174.0"))
        spawn = json.dumps({"subagent": {"thread_spawn": {"parent_thread_id": root}}})
        db.execute("INSERT INTO threads VALUES (?,?,?,?,?,?,?,?)",
                   (child, str(codex_home / "sessions" / "child.jsonl"), spawn, "Plato", "worker", "/root/plato",
                    "", "0.174.0"))


# The Codex entry with its outbox redelivery given room to finish on a loaded machine:
# the entry runs as itself, only the time it may spend on one redelivery is widened.
_CODEX_ENTRY = (
    "import runpy, sys; sys.path.insert(0, sys.argv[1]); import codex_completion_delivery as delivery; "
    "delivery.REPLAY_BUDGET = 30.0; script = sys.argv[2]; sys.argv = [script, sys.argv[3]]; "
    "runpy.run_path(script, run_name='__main__')"
)


def _run_codex(event: str, payload: dict, env: dict, cwd: Path) -> None:
    hooks = ROOT / "plugin/harness/codex/hooks"
    result = subprocess.run([sys.executable, "-c", _CODEX_ENTRY, str(hooks), str(hooks / "send_event_codex.py"),
                             event], input=json.dumps(payload), text=True, capture_output=True, env=env,
                            cwd=str(cwd), timeout=60)
    assert result.returncode == 0, result.stderr


async def test_real_codex_entry_root_and_child_through_the_outbox(api, receiver, tmp_path):
    """Root thread metadata from a real state database; the completion fails once and comes back from the outbox."""
    root, child = codex_thread("ab12ab12ab12"), codex_thread("cd34cd34cd34")
    _codex_state(tmp_path / "codex-home", root, child)
    env = _env(tmp_path, receiver.url, CODEX_HOME=str(tmp_path / "codex-home"))
    receiver.refuse = lambda body: (body.get("hook_event_name") == "PostToolUse"
                                    and body.get("tool_use_id") == "call_root" and "tool_input" in body)
    common = {"cwd": str(api.root), "turn_id": "turn-1", "model": "", "permission_mode": "default",
              "transcript_path": None}

    _run_codex("SessionStart", {"session_id": root, "source": "startup", **common}, env, tmp_path)
    declaring = {"session_id": root, "tool_name": CODEX_TOOL, "tool_input": {"name": "codex-reviewer"},
                 "tool_use_id": "call_root", **common}
    _run_codex("PreToolUse", declaring, env, tmp_path)
    _run_codex("PostToolUse", {**declaring, "tool_response": "{}"}, env, tmp_path)  # the API is not there
    child_call = {"session_id": child, "tool_name": CODEX_TOOL, "tool_input": {"name": "child-name"},
                  "tool_use_id": "call_child", **common}
    _run_codex("PreToolUse", child_call, env, tmp_path)
    _run_codex("PostToolUse", {**child_call, "tool_response": "{}"}, env, tmp_path)  # redelivers the root's

    # Each later hook redelivers the unconfirmed completion once: identifiers only, twice in all.
    replays = [body for body in receiver.accepted() if body.get("_codex_completion_replay")]
    assert [body["tool_call_id"] for body in replays] == ["call_root", "call_root"]
    assert not any("tool_input" in body for body in replays)
    for body in receiver.accepted():
        await api.post(body)
    await api.restart()

    identity = await api.identity(root)
    assert identity.base_name == f"codex-{SLUG}-ab12" and identity.declared_name == "codex-reviewer"
    assert [(row.call_id, row.state) for row in await api.declarations(root)] == [
        ("call_root", ChannelDeclarationState.APPLIED)]
    assert await api.identity(child) is None
    assert [name for name, _, _ in api.name_rows()] == [f"codex-{SLUG}-ab12", "codex-reviewer"]
