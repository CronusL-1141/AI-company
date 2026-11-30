"""The brief record behind the session start: generations, keys, owed starts and a half-updated install.

Review findings C3-C7 and C9-C11 of docs/session-brief-slim-design.md §9: a writer
of an older context generation gives up, two config folders sharing one data
directory never share a record or an owed start, an owed start is given back when
its output fails, hooks never create the data directory, new entry scripts on the
last release's support modules keep their old duties, and the dispatch hint is
claimed once per context. Real hook scripts in subprocesses (plugin/hooks), plus
the record API in process (the user_notice copy the hooks load).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from ._notice_fakes import PLUGIN_HOOKS, ROOT, FakeApi, output, owed_starts
from .test_session_brief_slim import (
    PROJECT,
    READY,
    Wall,
    _assert_whole_brief,
    _brief,
    _closed_stdout,
    _context,
    _dispatch,
    _dispatch_payload,
    _env,
    _pre_compact,
    _prompt,
    _record,
    _start,
)


@pytest.fixture()
def home(tmp_path) -> Path:
    path = tmp_path / "home"
    (path / ".claude").mkdir(parents=True)
    return path


@pytest.fixture()
def wall(home):
    with FakeApi() as api:
        yield Wall(api, home)


# Generations and keys ------------------------------------------------------------
def test_a_writer_of_an_older_generation_gives_up():
    """C4: a resume that read the record before a compaction must not write it back."""
    notice = sys.modules["user_notice"]
    assert notice.save_brief_state("cc", "g", gen=None, project=PROJECT, sections={"memories": "a"})
    stale = notice.brief_state("cc", "g")["gen"]
    notice.reset_brief_state("cc", "g")
    assert not notice.save_brief_state("cc", "g", gen=stale, project=PROJECT, sections={"memories": "a"})
    assert notice.brief_state("cc", "g") == {"gen": stale + 1, "project": None, "sections": {}}


def _between_read_and_write(monkeypatch, then, *, every: bool = False) -> None:
    """Run ``then`` when a brief record write has read the record and is writing it (once, or every time)."""
    original = Path.write_text
    state = {"fired": False, "busy": False}

    def write_text(self, *args, **kwargs):
        if self.parent.name == "brief-state" and not state["busy"] and (every or not state["fired"]):
            state.update(fired=True, busy=True)
            try:
                then()
            finally:
                state["busy"] = False
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", write_text)


def test_a_save_that_read_before_a_new_context_opened_gives_way(monkeypatch):
    """Invariant two (docs/user-notice-design.md §17.8): an older generation never overwrites a newer one.

    The new context opens between the save's read and its write: compare-and-swap
    sees the record change, reads it again and finds the generation moved on.
    """
    notice = sys.modules["user_notice"]
    assert notice.save_brief_state("cc", "cas", gen=None, project=PROJECT, sections={"memories": "a"})
    _between_read_and_write(monkeypatch, lambda: notice.reset_brief_state("cc", "cas"))
    assert not notice.save_brief_state("cc", "cas", gen=1, project=PROJECT, sections={"memories": "b"})
    assert notice.brief_state("cc", "cas") == {"gen": 2, "project": None, "sections": {}}
    assert notice.context_gen("cc", "cas").startswith("2:")


def test_two_contexts_opened_at_once_are_two_generations(monkeypatch):
    """Each reset counts from the record it ends up writing over: none is lost to the other."""
    notice = sys.modules["user_notice"]
    notice.reset_brief_state("cc", "two")
    _between_read_and_write(monkeypatch, lambda: notice.reset_brief_state("cc", "two"))
    notice.reset_brief_state("cc", "two")
    assert notice.brief_state("cc", "two")["gen"] == 3


def test_a_writer_that_keeps_losing_gives_up_after_five_tries(monkeypatch, capsys):
    """Never a blind write: after five changed reads the writer leaves the record to the others."""
    notice = sys.modules["user_notice"]
    notice.reset_brief_state("cc", "busy")
    _between_read_and_write(monkeypatch, lambda: notice.reset_brief_state("cc", "busy"), every=True)
    notice.reset_brief_state("cc", "busy")
    assert notice.brief_state("cc", "busy")["gen"] == 1 + 5, "five racing resets, none of its own"
    assert "brief record not written" in capsys.readouterr().err


def test_every_ledger_request_carries_the_context_it_is_asked_from(home, wall):
    """Contract C3 (docs/user-notice-design.md §17.8): real hooks, one session, four contexts.

    A new context (startup, clear, compaction) brings a new generation; a resume and
    the prompts inside a context carry the one they are in. Old records without an
    opening time still give their generation.
    """
    _start(home, wall, "startup")
    _prompt(home, wall)
    _start(home, wall, "clear")
    _prompt(home, wall)
    _start(home, wall, "resume")
    _pre_compact(home, wall)
    _start(home, wall, "compact")
    _prompt(home, wall)
    sent = [(body["event"], body.get("source", ""), body["context_gen"]) for body in wall.api.pending_bodies()]
    assert [event for event, _, _ in sent] == ["SessionStart", "UserPromptSubmit"] * 2 + ["SessionStart"] * 2 + [
        "UserPromptSubmit"]
    gens = [gen for _, _, gen in sent]
    assert all(re.fullmatch(r"\d+:\d{13}", gen) for gen in gens), gens
    assert gens[0] == gens[1] and gens[2] == gens[3] == gens[4] and gens[5] == gens[6]
    assert len({gens[0], gens[2], gens[5]}) == 3, "each new context its own generation"
    record = _record(home)
    assert gens[6] == f"{record['gen']}:{int(record['at'] * 1000)}", "what is on disk was sent"


def test_a_context_keeps_its_key_through_every_write_within_it():
    """``at`` is when the generation opened (session-context ``context.at``); writes within it keep it.

    One definition per field: no ``opened`` time beside it (in session-context records
    ``opened`` is a flag). A record written by the code before this one, whose ``at``
    is its last write, keeps the key it already gave through a write of this code.
    """
    notice = sys.modules["user_notice"]
    assert notice.context_gen("cc", "fresh") == "", "no record: no generation"
    assert notice.save_brief_state("cc", "fresh", gen=None, project=PROJECT, sections={"memories": "a"})
    opened = notice.context_gen("cc", "fresh")
    assert re.fullmatch(r"1:\d{13}", opened)
    assert notice.save_brief_state("cc", "fresh", gen=1, project=PROJECT, sections={"memories": "b"})
    assert notice.context_gen("cc", "fresh") == opened, "a write within the context keeps its opening time"
    notice.reset_brief_state("cc", "fresh")
    moved = notice.context_gen("cc", "fresh")
    assert moved.startswith("2:") and moved != opened
    path = notice._brief_path("cc", "fresh")
    record = json.loads(path.read_text(encoding="utf-8"))
    assert set(record) == {"v", "session_id", "gen", "at", "project", "sections"}
    assert moved == f"2:{int(record['at'] * 1000)}"

    # Written by the code before: ``at`` is its last write, and nothing else.
    record["at"] -= 300
    path.write_text(json.dumps(record), encoding="utf-8")
    earlier = notice.context_gen("cc", "fresh")
    assert earlier == f"2:{int(record['at'] * 1000)}"
    assert notice.save_brief_state("cc", "fresh", gen=2, project=PROJECT, sections={"memories": "c"})
    assert notice.context_gen("cc", "fresh") == earlier, "the same context, the same key"
    del record["at"]
    path.write_text(json.dumps(record), encoding="utf-8")
    assert notice.context_gen("cc", "fresh") == "2", "no time at all: the generation alone"
    assert notice.save_brief_state("cc", "fresh", gen=2, project=PROJECT, sections={"memories": "d"})
    assert notice.context_gen("cc", "fresh") == "2"


def test_two_config_folders_never_share_a_record_or_an_owed_start(home, wall, tmp_path):
    """C5: one data directory, two config folders, the same session id (a copied transcript)."""
    other = tmp_path / "other-config"
    other.mkdir()
    _start(home, wall, "startup")
    _start(home, wall, "startup", CLAUDE_CONFIG_DIR=str(other))
    wall.memories[0] = {"kind": "constraint", "content": "NEWER-IN-A"}
    assert "NEWER-IN-A" in _brief(home, wall, "resume")
    assert "NEWER-IN-A" in _brief(home, wall, "resume", CLAUDE_CONFIG_DIR=str(other)), (
        "folder B's context has never had it")
    assert _record(home)["gen"] and _record(home, config=other)["gen"]
    _start(home, None, "resume", CLAUDE_CONFIG_DIR=str(other))  # B's resume is owed
    assert READY not in _context(_prompt(home, wall)), "A's prompt does not settle B's owed start"
    assert _context(_prompt(home, wall, CLAUDE_CONFIG_DIR=str(other))).startswith(READY)


# Owed starts ----------------------------------------------------------------------
def test_an_owed_start_whose_output_never_reached_the_host_stays_owed(home, wall):
    _start(home, None, "startup")
    assert len(owed_starts(home)) == 1
    payload = {"session_id": "s1", "cwd": str(home), "prompt": "hi", "hook_event_name": "UserPromptSubmit"}
    _closed_stdout("channel_unread.py", payload, _env(home, wall), "leader-cc", cwd=home)
    assert len(owed_starts(home)) == 1, "given back, not lost"
    _assert_whole_brief(_context(_prompt(home, wall)), wall)
    assert not owed_starts(home)


def test_hooks_never_create_the_data_directory(home, wall, tmp_path):
    """C11: a data directory named by AITEAM_DATA_DIR that does not exist stays absent."""
    absent = tmp_path / "absent-data"
    env = {"AITEAM_DATA_DIR": str(absent)}
    _start(home, wall, "startup", **env)
    _start(home, None, "resume", **env)
    _prompt(home, wall, **env)
    _dispatch(home, wall, env=_env(home, wall, **env))
    assert not absent.exists()


# Mixed install: new entry scripts next to the support modules of the last release ----------
def _half_updated(tmp_path: Path) -> Path:
    """A hook directory the installer is halfway through: entries copied, support modules not yet."""
    hooks = tmp_path / "half-updated"
    hooks.mkdir()
    for name in ("session_bootstrap.py", "channel_unread.py", "pre_compact_save.py", "workflow_reminder.py"):
        shutil.copyfile(PLUGIN_HOOKS / name, hooks / name)
    fixtures = ROOT / "tests" / "fixtures" / "hooks"
    shutil.copyfile(fixtures / "user_notice-1.17.1.py.txt", hooks / "user_notice.py")
    shutil.copyfile(fixtures / "hook_core-1.17.1.py.txt", hooks / "hook_core.py")
    return hooks


def test_new_entries_on_the_previous_support_modules_keep_their_old_duties(home, wall, tmp_path):
    hooks = _half_updated(tmp_path)

    def run(script: str, payload: dict, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
        result = subprocess.run([sys.executable, str(hooks / script), *args], input=json.dumps(payload),
                                text=True, capture_output=True, env=env or _env(home, wall), cwd=home, timeout=30)
        assert result.returncode == 0, result.stderr
        return result

    start = {"session_id": "m", "cwd": str(home), "hook_event_name": "SessionStart"}
    for source in ("startup", "resume"):
        _assert_whole_brief(_context(output(run("session_bootstrap.py", {**start, "source": source}).stdout)), wall)
    run("pre_compact_save.py", {"session_id": "m", "cwd": str(home), "trigger": "auto"})
    assert any(path.startswith("/api/hooks/compact-checkpoint") and method == "POST"
               for method, path, _body in wall.api.requests), "the checkpoint is still saved"
    workflow = run("workflow_reminder.py", {**_dispatch_payload(home, "m"), "tool_name": "Workflow",
                                            "tool_input": {"script": "agent({model: 'opus'})"}}, "PreToolUse")
    assert "Workflow 运行已自动追踪成团队" in workflow.stdout, "the reminders it always gave still come"
    run("session_bootstrap.py", {**start, "session_id": "m2", "source": "startup"}, env=_env(home, None))
    prompt = run("channel_unread.py", {"session_id": "m2", "cwd": str(home), "prompt": "hi"}, "leader-cc")
    _assert_whole_brief(_context(output(prompt.stdout)), wall)


# The record API the hooks share (the user_notice copy the hook processes load) ---------------
def test_the_dispatch_hint_is_claimed_exactly_once_under_contention():
    """40 contexts, 48 claimers each: one marker per context (a check-then-create claim fails this)."""
    notice = sys.modules["user_notice"]
    notice.save_brief_state("cc", "busy", gen=None, project=PROJECT, sections={"memories": "x"})
    for _context_round in range(40):
        notice.reset_brief_state("cc", "busy")
        state = notice.brief_state("cc", "busy")
        assert notice.save_brief_state("cc", "busy", gen=state["gen"], project=PROJECT, sections={"memories": "x"})
        barrier = threading.Barrier(48)
        won: list = []

        def claim() -> None:
            barrier.wait()
            won.append(notice.claim_dispatch_hint("cc", "busy"))

        threads = [threading.Thread(target=claim) for _ in range(48)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert sum(marker is not None for marker in won) == 1 and len(won) == 48
    assert notice.claim_dispatch_hint("cc", "busy") is None, "claimed for this context"


def test_an_unregistered_directory_never_owes_the_dispatch_hint():
    notice = sys.modules["user_notice"]
    notice.save_brief_state("cc", "loose", gen=None, project="", sections={"memories": None})
    assert notice.brief_state("cc", "loose") == {"gen": 1, "project": "", "sections": {"memories": None}}
    assert notice.claim_dispatch_hint("cc", "loose") is None
