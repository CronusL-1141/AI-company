"""What the start of a Codex session, the one process it still runs, leaves for the service.

Real API processes and the shipped hook scripts, on temporary homes and databases. The start tells
the service of itself, and writes down what no later event of the session says (session_facts).
"""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import psutil
import pytest

from aiteam.storage.connection import close_db
from aiteam.storage.session_launches import SessionLaunchStore
from aiteam.types import SessionLaunch
from tests.integration.test_codex_hook_entries import (  # noqa: F401 - shared fixtures
    CHILD,
    NO_SERVICE,
    ROOT_THREAD,
    CodexSide,
    codex_database,
    rows,
    side,
)

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the Codex adapter requires POSIX")

START = "session_bootstrap_codex.py"
SENDER = "send_event_codex.py"  # reports a start too, until its registration goes

# Codex's part: the command line in a shell, the payload on its stdin, as long as the session is open.
_CODEX = """
import json, subprocess, sys
for line in sys.stdin:
    command, payload, env = json.loads(line)
    done = subprocess.run(["/bin/sh", "-lc", command], input=payload, capture_output=True, text=True, env=env)
    print(json.dumps([done.returncode, done.stdout, done.stderr]), flush=True)
"""


class Codex:
    """A process of that name, which runs the session's hooks."""

    def __init__(self, process: subprocess.Popen) -> None:
        self.process, self.pid = process, process.pid

    def runs(self, one: CodexSide, command: str, payload: dict, **env: str) -> dict:
        line = json.dumps([command, json.dumps(payload), {**one.api.env, "AITEAM_API_URL": NO_SERVICE, **env}])
        self.process.stdin.write(line + "\n")
        self.process.stdin.flush()
        code, said, error = json.loads(self.process.stdout.readline())
        assert code == 0, error
        return json.loads(said)


@contextmanager
def codex(folder: Path) -> Iterator[Codex]:
    """An interpreter in a file named like Codex's: that is what the system calls the process."""
    program, python = folder / "codex", psutil.Process().exe()
    if sys.platform == "darwin":  # a link would go by the name of what it leads to
        shutil.copyfile(python, program)
        program.chmod(0o755)
    else:
        program.symlink_to(python)
    with subprocess.Popen([program, "-I", "-S", "-c", _CODEX], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          text=True) as process:
        yield Codex(process)
        process.stdin.close()


# --------------------------------------------------------------------------- the service is there


def test_a_start_reported_twice_is_one_start(side) -> None:  # noqa: F811 - the shared fixture
    """Both registrations are there until the second is taken out: whichever comes first, one start is on record."""
    alone, both, at_once = side("alone"), side("both"), side("at-once")
    for source in ("startup", "resume"):
        starts = {one: one.event("SessionStart", source=source) for one in (alone, both, at_once)}
        assert "OS API 可达" in str(alone.process(START, payload=starts[alone]))
        for script, *arguments in ([START], [SENDER, "SessionStart"]):
            both.process(script, *arguments, payload=starts[both])
        sender = threading.Thread(
            target=at_once.process, args=(SENDER, "SessionStart"), kwargs={"payload": starts[at_once]})
        sender.start()
        at_once.process(START, payload=starts[at_once])
        sender.join()
    for one in (alone, both, at_once):
        one.stop()
    [leader] = rows(alone)["agents"]
    assert (leader["name"], leader["model"], leader["harness_version"]) == ("Codex Leader", "codex-model-a", "0.179.0")
    assert len(rows(alone)["teams"]) == 1
    for one in (both, at_once):
        assert rows(one) == rows(alone)


# --------------------------------------------------------------------------- the service is not there


async def _launched(one: CodexSide) -> str:
    """The session's window was opened by OS, which now waits for the session to be heard of."""
    [(project,)] = one.rows("select id from projects")
    url = f"sqlite+aiosqlite:///{one.root / 'api.db'}"
    launch = await SessionLaunchStore(url).create(SessionLaunch(
        host="codex", cwd=str(one.project.resolve()), project_id=project, prompt="开工", status="opened"))
    await close_db()
    return launch.id


@pytest.mark.parametrize("line", ["{}", "{}; exit $?"], ids=["the-hook-itself", "a-shell-in-between"])
def test_a_start_without_the_service_is_made_good_from_what_it_left(side, line) -> None:  # noqa: F811
    one = side("only")
    one.stop()
    launch = asyncio.run(_launched(one))
    (one.root / "home" / ".aiteam" / "wake_config.json").write_text("{}", encoding="utf-8")  # the language: follow
    # The locale is set on the line: a login shell's profile may set its own.
    command = line.format("LC_ALL=zh_CN.UTF-8 " + shlex.join([sys.executable, str(one.hooks / START)]))
    with codex(one.root) as host:
        said = host.runs(one, command, one.event("SessionStart", source="startup"), AITEAM_LAUNCH_ID=launch)
        assert "尚未就绪" in said["hookSpecificOutput"]["additionalContext"]
        one.restart()
        assert not one.rows("select * from agents")

        first = one.by_connection(one.event("UserPromptSubmit", prompt="开工"))
        assert "Codex 适配已加载；OS API 可达" in "".join(first["model"])
        assert "有问题或建议" in "".join(first["user"]), "a notice in another language than the session's"
        one.wait_until(lambda: one.rows("select status, session_id from session_launches")
                       == [("arrived", ROOT_THREAD)], "the launched session was not heard of")

        call = {"tool_name": "Bash", "tool_use_id": "exec-1", "tool_input": {"command": "ls"}}
        one.wait_until(lambda: one.rows("select * from agents"), "the session has no row")
        one.by_connection(one.event("PreToolUse", **call))
        assert one.rows("select codex_host_pid, codex_home_dir from agents") == [(host.pid, str(one.codex))]

        child = one.event("SubagentStart", thread=CHILD, agent_id=CHILD, agent_type="default")
        said = "".join(one.by_connection(child, CHILD)["model"])
        assert "工具索引" in said, "a sub-agent is told in another language than its session's"
