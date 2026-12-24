"""What the session-start hook leaves for the service (aiteam.hooks.session_facts)."""

from __future__ import annotations

import os
import time

import pytest

from aiteam.hooks import session_facts
from aiteam.hooks.session_facts import SessionFacts

from ._notice_fakes import REFUSED_URL, data_dir, hook_env, run_hook

FACTS = SessionFacts("cli", "fullscreen", "zh_CN.UTF-8", 400_000, "/w/项目", "aiteam 在 /opt/aiteam",
                     4711, 1_798_105_423.0, "/home/甲/.codex", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")


def test_what_a_start_saved_is_read_back_by_its_own_session_only(tmp_path):
    ours, other = tmp_path / "config", tmp_path / "other"
    session_facts.save(tmp_path, ours, "s1", FACTS)
    assert session_facts.load(tmp_path, ours, "s1") == FACTS
    assert session_facts.load(tmp_path, ours, "s2") == SessionFacts()
    assert session_facts.load(tmp_path, other, "s1") == SessionFacts(), "a copied transcript keeps its session id"


def test_a_session_whose_folder_its_events_do_not_say_is_found_by_its_id(tmp_path):
    session_facts.save(tmp_path, None, "s1", FACTS)
    assert session_facts.load(tmp_path, None, "s1") == FACTS
    assert session_facts.load(tmp_path, tmp_path / "config", "s1") == SessionFacts(), "another host's session"


@pytest.mark.parametrize("content", ["", "{broken", "[]", '{"entrypoint": 7, "context_size": "many", "later": 1}'])
def test_a_field_that_cannot_be_read_has_its_default(tmp_path, content):
    session_facts.save(tmp_path, tmp_path, "s1", FACTS)
    [path] = (tmp_path / session_facts.FOLDER).iterdir()
    path.write_text(content, encoding="utf-8")
    assert session_facts.load(tmp_path, tmp_path, "s1") == SessionFacts()


def test_what_no_start_has_touched_for_long_goes(tmp_path):
    for session in ("gone", "kept"):
        session_facts.save(tmp_path, tmp_path, session, FACTS)
    long_ago = time.time() - session_facts.MAX_AGE_S - 60
    os.utime(session_facts._file(tmp_path, tmp_path, "gone"), (long_ago, long_ago))
    session_facts.save(tmp_path, tmp_path, "new", FACTS)
    assert [session_facts.load(tmp_path, tmp_path, session) == FACTS for session in ("gone", "kept", "new")] == [
        False, True, True]


def test_the_start_saves_them_with_no_service_running(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    env = hook_env(home, REFUSED_URL, CLAUDE_CODE_ENTRYPOINT="cli", CLAUDE_CONTEXT_SIZE="400000",
                   CLAUDE_PROJECT_DIR=str(home / "project"), CLAUDE_CONFIG_DIR=str(home / "profile"))
    done = run_hook("session_bootstrap.py", {"session_id": "s1", "source": "startup", "cwd": str(home)}, env, cwd=home)
    assert done.returncode == 0, done.stderr
    saved = session_facts.load(data_dir(home), home / "profile", "s1")
    assert (saved.entrypoint, saved.context_size, saved.project_dir) == ("cli", 400_000, str(home / "project"))
