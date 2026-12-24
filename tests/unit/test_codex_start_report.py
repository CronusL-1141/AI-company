"""What the start of a Codex session reports and writes down, run as the host runs it."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from aiteam.hooks import session_facts
from aiteam.hooks.session_facts import SessionFacts
from tests.unit.hooks._notice_fakes import REFUSED_URL, data_dir, hook_env, session_records
from tests.unit.test_codex_send_event import receiver  # noqa: F401 - shared fixture

HOOKS = Path(__file__).resolve().parents[2] / "plugin" / "harness" / "codex" / "hooks"
SESSION, LAUNCH = "01a2a000-0000-7000-8000-00000000a001", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the Codex adapter requires POSIX")


@pytest.fixture
def home(tmp_path: Path) -> Path:
    folder = tmp_path / "home"
    for name in (folder / ".codex", data_dir(folder)):
        name.mkdir(parents=True)
    return folder


def start(home: Path, url: str = REFUSED_URL, script: str = "session_bootstrap_codex.py", *arguments: str,
          **fields) -> subprocess.CompletedProcess[str]:
    """One command of the start's registration."""
    payload = {"session_id": SESSION, "transcript_path": f"{home}/.codex/sessions/log.jsonl", "cwd": str(home),
               "hook_event_name": "SessionStart", "model": "m", "permission_mode": "default", "source": "startup",
               **fields}
    done = subprocess.run(
        [sys.executable, str(HOOKS / script), *arguments], input=json.dumps(payload), capture_output=True, text=True,
        timeout=60, cwd=home, env=hook_env(home, url, AITEAM_LAUNCH_ID=LAUNCH, AITEAM_CODEX_STATE_DIR=str(home)))
    assert done.returncode == 0, done.stderr
    return done


def facts(home: Path) -> SessionFacts:
    return session_facts.load(data_dir(home), None, SESSION)


def test_the_start_reports_what_the_registration_it_takes_over_from_reports(home, receiver) -> None:  # noqa: F811
    url, bodies = receiver
    start(home, url)
    start(home, url, "send_event_codex.py", "SessionStart")
    ours, theirs = [body for body in bodies if "hook_event_name" in body]
    assert ours.pop("source_observed_at") <= theirs.pop("source_observed_at")
    assert ours == theirs
    assert (ours["session_id"], ours["launch_id"], ours["codex_parent_pid"]) == (SESSION, LAUNCH, os.getpid())


def test_what_only_the_process_knows_is_written_down_without_a_service(home) -> None:
    said = json.loads(start(home).stdout)
    assert "尚未就绪" in said["hookSpecificOutput"]["additionalContext"]
    left = facts(home)._replace(host_pid=0, host_started=0.0)  # whatever runs the tests may be Codex
    assert left == SessionFacts(language="zh", config_dir=str(home / ".codex"), launch_id=LAUNCH)


def test_a_start_that_cannot_write_it_down_still_goes_out(home) -> None:
    (data_dir(home) / session_facts.FOLDER).write_text("in the way", encoding="utf-8")
    done = start(home)
    assert "尚未就绪" in json.loads(done.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "session facts not saved: FileExistsError" in done.stderr
    assert session_records(home, "codex")


def test_a_child_session_is_reported_and_leaves_the_sessions_facts_alone(home, receiver) -> None:  # noqa: F811
    url, bodies = receiver
    child = "01a2a000-0000-7000-8000-00000000c001"
    start(home, url, agent_id=child, agent_type="default")
    [event] = [body for body in bodies if "hook_event_name" in body]
    assert (event["session_id"], event["agent_id"]) == (SESSION, child)
    assert facts(home) == SessionFacts() and not session_records(home, "codex")
