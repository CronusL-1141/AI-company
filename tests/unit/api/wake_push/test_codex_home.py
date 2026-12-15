"""A Codex thread is queued into in its own Codex home: the one its hooks reported (design section 5.4).

The home comes from the target thread's hook reports. Unknown and unusable homes
leave the message in the channel and record a skipped push. The app and the
Codex transport run here with a fake CLI that records its arguments and environment.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from aiteam import executables
from aiteam.api import codex_views
from aiteam.api.wake_push import codex, registry
from aiteam.types import HarnessId
from tests.unit._codex_installs import codex_installs, recorded_calls, recording_codex

from ..identity.world import cc_session, codex_thread
from .world import RecordingTransport

THREADS = (codex_thread("aaaa"), codex_thread("bbbb"))


@pytest.fixture()
def transports(monkeypatch, tmp_path):
    """Claude Code records; Codex is the real transport, finding the fake codex through the lookup's variable."""
    codex_installs(monkeypatch, tmp_path / "installs")
    monkeypatch.setenv(executables.CODEX_ENV, str(recording_codex(tmp_path / "bin")))
    api_home = tmp_path / "api codex home"
    api_home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(api_home))
    made = {HarnessId.CLAUDE_CODE: RecordingTransport(), HarnessId.CODEX: codex.TRANSPORT}
    for harness, transport in made.items():
        monkeypatch.setitem(registry.TRANSPORTS, harness, transport)
    return made


async def _threads(wake, homes: dict[str, str | None]) -> dict[str, str]:
    """Start these threads through the hook route, each reporting its home (or none); their current names."""
    names = {}
    for thread, home in homes.items():
        dirs = {"codex_home_dir": home} if home else {}
        await wake.codex("SessionStart", thread, source="startup", **dirs)
        names[thread] = (await wake.identity(thread)).name
    return names


async def _push_each(wake, names: dict[str, str]) -> dict[str, str]:
    """One mention of each thread from a Claude Code session; the Codex home each queue ran with."""
    sender = cc_session("3ca3")
    await wake.cc_session(sender)
    for name in names.values():
        await wake.send_as("cc", sender, [name], channel=f"team:{name}")
    return {call["argv"][2]: call["codex_home"] for call in recorded_calls(wake.tmp_path / "bin")}


def _folder(wake, name: str) -> str:
    """A Codex home that exists and is this user's, as a thread's own is."""
    folder = wake.tmp_path / name
    folder.mkdir()
    return str(folder)


@pytest.mark.parametrize("same_project", [True, False], ids=["matching-project", "other-project"])
async def test_cli_envelope_round_trips_through_the_installed_prompt_hook(wake, same_project):
    """A real send, fake CLI, real hook subprocess and its unmodified request on the app route."""
    from tests.unit.hooks._notice_fakes import FakeApi
    from tests.unit.test_codex_wake_receipt_hook import _native_prompt, _run_hook

    thread = THREADS[0]
    names = await _threads(wake, {thread: _folder(wake, "target")})
    await _push_each(wake, names)
    [call] = recorded_calls(wake.tmp_path / "bin")
    assert call["argv"][:4] == ["queue", "--thread", thread, "--message"]
    prompt = call["argv"][4]
    assert wake.outcome(names[thread])[0] == "written"
    project = wake.project_id if same_project else "test-project"
    assert (project == wake.project_id) is same_project
    with FakeApi() as api:
        api.pending = [{"project_id": project}]
        payload = _native_prompt(wake.root, prompt=prompt, session_id=thread)
        await asyncio.to_thread(_run_hook, api, wake.tmp_path / "prompt-home", payload, project_id=project)
        [body] = api.pending_bodies()
    assert body["project_id"] == project and body["codex_wake_id"] and "prompt" not in body
    result = await wake.client.post("/api/notices/pending", json=body)
    assert result.status_code == 200
    assert wake.outcome(names[thread])[0] == ("delivered" if same_project else "written")


async def test_each_thread_is_queued_into_in_the_codex_home_its_hooks_reported(wake):
    homes = {thread: _folder(wake, f"home {tail}") for thread, tail in zip(THREADS, "ab", strict=True)}

    assert await _push_each(wake, await _threads(wake, homes)) == homes
    assert [(row["stage"], row["detail"]) for row in wake.rows()] == [("written", "codex_home=thread")] * 2


async def test_conflicting_writer_and_hook_leave_the_message_unread_without_guessing(wake):
    names = await _threads(wake, {THREADS[0]: _folder(wake, "reported")})
    wake.open_codex_window(THREADS[0], home=Path(_folder(wake, "writer")))
    reply = await wake.send(list(names.values()))
    assert reply.json()["wake_skipped"] == [{"mention": names[THREADS[0]], "reason": "codex_home_conflict"}]
    await wake.settled()
    assert not recorded_calls(wake.tmp_path / "bin")
    assert wake.rows()[0]["stage"] == "skipped"


async def test_delivery_refreshes_the_window_only_once_after_reservation(wake, monkeypatch):
    # A decision already has its presence snapshot. After reservation a single
    # fresh scan must serve the final delivery, including the CLI launch.
    name = (await _threads(wake, {THREADS[0]: _folder(wake, "one snapshot")}))[THREADS[0]]
    scans = []
    snapshot = codex_views.snapshot
    unreachable = codex.TRANSPORT.unreachable

    def count(*, refresh=False):
        scans.append(refresh)
        return snapshot(refresh=refresh)

    async def preflight(target):
        result = await unreachable(target)
        monkeypatch.setattr(codex_views, "snapshot", count)
        return result

    monkeypatch.setattr(codex.TRANSPORT, "unreachable", preflight)
    # Use the transport handoff directly so a sender's separate unheld
    # query cannot be confused with a second delivery scan.
    from aiteam.api.wake_push.entry import WakeOrigin, wake_on_message
    from aiteam.types import WakeSender, WakeSource

    message = await wake.repo.create_channel_message(
        project_id=wake.project_id, channel="team:single-scan", sender="cc", mentions=[name], content="one",
    )
    wake_on_message(wake.repo, message, WakeOrigin(source=WakeSource.CHANNEL, sender=WakeSender.CLAUDE))
    await wake.settled()
    assert len(recorded_calls(wake.tmp_path / "bin")) == 1
    assert scans == [True]


async def test_a_symlink_to_the_same_home_does_not_conflict_with_the_writer(wake):
    actual = Path(_folder(wake, "physical home"))
    alias = wake.tmp_path / "linked home"
    alias.symlink_to(actual, target_is_directory=True)
    names = await _threads(wake, {THREADS[0]: str(alias)})
    wake.open_codex_window(THREADS[0], home=actual)
    assert await _push_each(wake, names) == {THREADS[0]: str(actual)}


async def test_one_message_pushes_the_known_home_and_records_why_the_other_target_was_skipped(wake):
    # Given two present threads, of which only one reported its home.
    known = _folder(wake, "known home")
    names = await _threads(wake, {THREADS[0]: None, THREADS[1]: known})
    sender = cc_session("3ca3")
    await wake.cc_session(sender)

    # When the sender mentions both threads in one message.
    message_id = await wake.send_as("cc", sender, list(names.values()))

    # Then only the known home receives it, and the persisted rows identify each outcome.
    assert [(call["argv"][2], call["codex_home"]) for call in recorded_calls(wake.tmp_path / "bin")] == [
        (THREADS[1], known)
    ]
    assert {
        (row["target_session_id"], row["stage"], row["reason"], row["body_sent"])
        for row in wake.rows() if row["message_id"] == message_id
    } == {(THREADS[0], "skipped", "codex_home_unknown", None), (THREADS[1], "written", "", 0)}


async def test_a_missing_reported_directory_is_skipped_with_its_own_reason(wake):
    names = await _threads(wake, {THREADS[0]: str(wake.tmp_path / "removed home")})

    assert await _push_each(wake, names) == {}
    [row] = wake.rows()
    assert (row["stage"], row["reason"], row["detail"]) == ("skipped", "codex_home_invalid", "missing")
    assert row["body_sent"] is None
    response = await wake.client.get("/api/settings/wake-push")
    assert response.is_success, response.text
    codex_status = response.json()["hosts"]["codex"]
    assert codex_status["attempts_24h"] == 0
    assert codex_status["reasons_24h"] == {"codex_home_invalid": 1}


async def test_a_named_thread_without_a_home_is_not_redirected_to_the_latest_sender(wake):
    names = await _threads(wake, {THREADS[0]: None, THREADS[1]: _folder(wake, "other thread home")})
    await wake.send_as("codex", THREADS[1], [])
    sender = cc_session("3ca3")
    await wake.cc_session(sender)

    await wake.send_as("cc", sender, [names[THREADS[0]]])

    assert recorded_calls(wake.tmp_path / "bin") == []
    [row] = wake.rows()
    assert (row["target_session_id"], row["stage"], row["reason"]) == (
        THREADS[0], "skipped", "codex_home_unknown",
    )


async def test_the_live_writer_supplies_the_missing_home_and_environment_override(wake):
    home = _folder(wake, "thread home")
    await wake.codex("SessionStart", THREADS[0], source="startup")
    wake.open_codex_window(THREADS[0], home=Path(home), sqlite_home=Path(_folder(wake, "thread state directory")))
    name = (await wake.identity(THREADS[0])).name

    assert await _push_each(wake, {THREADS[0]: name}) == {THREADS[0]: home}
    [call] = recorded_calls(wake.tmp_path / "bin")
    assert "CODEX_SQLITE_HOME" in call["env"]


@pytest.mark.parametrize("usable", [True, False], ids=["new-home", "removed-home"])
async def test_the_latest_report_of_a_thread_wins_even_after_it_is_addressed(wake, monkeypatch, usable):
    names = await _threads(wake, {THREADS[0]: _folder(wake, "before")})
    addressed, continue_push = asyncio.Event(), asyncio.Event()
    unreachable = codex.TRANSPORT.unreachable

    async def pause_after_addressing(target):
        addressed.set()
        await continue_push.wait()
        return await unreachable(target)

    monkeypatch.setattr(codex.TRANSPORT, "unreachable", pause_after_addressing)
    async with asyncio.TaskGroup() as group:
        push = group.create_task(_push_each(wake, names))
        try:
            await asyncio.wait_for(addressed.wait(), 5)
            latest = _folder(wake, "after") if usable else str(wake.tmp_path / "removed after")
            await wake.codex("UserPromptSubmit", THREADS[0], codex_home_dir=latest)
        finally:
            continue_push.set()

    [row] = wake.rows()
    if usable:
        assert push.result() == {THREADS[0]: latest}
        assert row["stage"] == "written"
    else:
        assert push.result() == {}
        assert (row["stage"], row["reason"], row["detail"]) == ("skipped", "codex_home_invalid", "missing")


@pytest.mark.parametrize("reported", ["relative/home", "/with\x00nul", "/" + "x" * 2048],
                         ids=["relative", "nul", "too-long"])
async def test_a_malformed_report_is_not_kept(wake, reported):
    names = await _threads(wake, {THREADS[0]: reported})

    assert await _push_each(wake, names) == {}
    [row] = wake.rows()
    assert (row["stage"], row["reason"]) == ("skipped", "codex_home_unknown")
