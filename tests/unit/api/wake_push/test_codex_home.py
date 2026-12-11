"""A Codex thread is queued into in its own Codex home: the one its hooks reported (design section 5.4).

``codex queue`` writes the item into the queue of the Codex home it runs with, and a
thread only reads its own process's home. The API's environment can name another
one (an API restarted from a session with its own CODEX_HOME), so the home comes
from the thread's hook reports, and only a thread whose hooks never said falls back
to the API's. The real app and the real Codex transport run here; the codex is a
fake that records its arguments and environment, so no real thread is queued into.
"""

from __future__ import annotations

import pytest

from aiteam import executables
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
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "api codex home"))
    made = {HarnessId.CLAUDE_CODE: RecordingTransport(), HarnessId.CODEX: codex.TRANSPORT}
    for harness, transport in made.items():
        monkeypatch.setitem(registry.TRANSPORTS, harness, transport)
    return made


async def _threads(wake, homes: dict[str, str | None]) -> dict[str, str]:
    """Start these threads through the hook route, each reporting its home (or none); their base names."""
    names = {}
    for thread, home in homes.items():
        await wake.codex("SessionStart", thread, source="startup", **({"codex_home_dir": home} if home else {}))
        names[thread] = (await wake.identity(thread)).base_name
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


async def test_each_thread_is_queued_into_in_the_codex_home_its_hooks_reported(wake):
    homes = {thread: _folder(wake, f"home {tail}") for thread, tail in zip(THREADS, "ab", strict=True)}

    assert await _push_each(wake, await _threads(wake, homes)) == homes
    assert [(row["stage"], row["detail"]) for row in wake.rows()] == [("written", "codex_home=thread")] * 2


async def test_a_thread_whose_hooks_never_said_falls_back_to_the_apis_home(wake):
    names = await _threads(wake, {THREADS[0]: None})

    assert await _push_each(wake, names) == {THREADS[0]: str(wake.tmp_path / "api codex home")}
    assert [(row["stage"], row["detail"]) for row in wake.rows()] == [("written", "codex_home=api")]


async def test_the_latest_report_of_a_thread_wins(wake):
    names = await _threads(wake, {THREADS[0]: _folder(wake, "before")})
    await wake.codex("UserPromptSubmit", THREADS[0], codex_home_dir=_folder(wake, "after"))

    assert await _push_each(wake, names) == {THREADS[0]: str(wake.tmp_path / "after")}


@pytest.mark.parametrize("reported", ["relative/home", "/with\x00nul", "/" + "x" * 2048],
                         ids=["relative", "nul", "too-long"])
async def test_a_malformed_report_is_not_kept(wake, reported):
    names = await _threads(wake, {THREADS[0]: reported})

    assert await _push_each(wake, names) == {THREADS[0]: str(wake.tmp_path / "api codex home")}
