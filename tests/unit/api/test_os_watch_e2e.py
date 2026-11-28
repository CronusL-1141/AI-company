"""os-watch.sh against the real API: a peer's mention must wake the watcher (task 20e574a2).

Real uvicorn on a temporary SQLite file (the hook_server fixture) and the real
scripts/os-watch.sh as a child process. The peer speaks through the HTTP route that
channel_send uses; the session's Leader row is born through the real SessionStart hook
route. Nothing is stubbed between the watcher and the database.

Reported case: a watcher armed as ``OS_WATCH_SIGNALS=mentions os-watch.sh <sid> "" leader-cc``
never sent a project, the server only looked the project up from a team, and the peer's
mention sat unseen for 25 minutes while the watcher kept printing ``STATUS benign``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "os-watch.sh"
READER = "leader-cc"
SESSION = "00000000-0000-4000-8000-0000000a7c01"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None or shutil.which("curl") is None,
                                reason="bash or curl not available")

# Local calls must not go through a developer's HTTP proxy.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _call(port: int, method: str, path: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method,
                                     headers={"Content-Type": "application/json"})
    with _OPENER.open(request, timeout=10) as response:
        return json.loads(response.read())


def _create_project(port: int, root: Path) -> str:
    return _call(port, "POST", "/api/projects", {"name": "pattern", "root_path": str(root)})["data"]["id"]


def _peer_mentions_reader(port: int, project_id: str) -> None:
    _call(port, "POST", "/api/channels/team:pattern-clo/messages", {
        "sender": "codex-clo-research", "content": "结果在报告里，等你回话",
        "mentions": [READER], "project_id": project_id,
    })


class _Watcher:
    """The real os-watch.sh, started the way a session starts it."""

    def __init__(self, port: int, home: Path, cwd: Path) -> None:
        (home / ".aiteam").mkdir(parents=True, exist_ok=True)
        self.armed = home / ".aiteam" / "wake-state" / f"{SESSION}.armed"
        env = os.environ.copy()
        env.pop("OS_WATCH_PROJECT", None)
        env.update({
            "HOME": str(home), "AITEAM_API_URL": f"http://127.0.0.1:{port}",
            "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost",
            "OS_WATCH_SIGNALS": "mentions", "OS_WATCH_POLL": "1",
            # Bounds a watcher that never wakes: the red case ends here, not at 12 hours.
            "OS_WATCH_MAX": "20",
        })
        self.proc = subprocess.Popen(["bash", str(SCRIPT), SESSION, "", READER], cwd=cwd, env=env,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    def wait_armed(self) -> None:
        deadline = time.monotonic() + 15
        while not self.armed.exists():
            if self.proc.poll() is not None:
                return  # exited before arming; finish() reports why
            assert time.monotonic() < deadline, "watcher never armed"
            time.sleep(0.05)

    def finish(self, timeout: float = 30) -> tuple[int, str]:
        try:
            out, _ = self.proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            out, _ = self.proc.communicate()
            pytest.fail(f"watcher still running after {timeout}s:\n{out}")
        return self.proc.returncode, out


@pytest.fixture()
def dirs(tmp_path):
    project_root = tmp_path / "pattern"
    outside = tmp_path / "scratch"
    project_root.mkdir()
    outside.mkdir()
    return tmp_path / "home", project_root, outside


def test_mention_wakes_a_watcher_started_in_the_project(hook_server, dirs):
    """The reported case: no team, no explicit project; the watcher finds it from its cwd."""
    port, _db, _slots = hook_server
    home, project_root, _outside = dirs
    project_id = _create_project(port, project_root)

    watcher = _Watcher(port, home, cwd=project_root)
    watcher.wait_armed()
    _peer_mentions_reader(port, project_id)
    rc, out = watcher.finish()

    assert rc == 0, f"the peer's mention did not wake the watcher (rc={rc}):\n{out}"
    assert "ACTIONABLE" in out and '"new_mentions_since":1' in out
    assert f'"project_id":"{project_id}"' in out


def test_mention_wakes_a_watcher_whose_session_belongs_to_the_project(hook_server, dirs):
    """Watcher started outside the project: the server finds it from the session's Leader."""
    port, _db, _slots = hook_server
    home, project_root, outside = dirs
    project_id = _create_project(port, project_root)
    _call(port, "POST", "/api/hooks/event",
          {"hook_event_name": "SessionStart", "session_id": SESSION, "cwd": str(project_root)})
    query = urllib.parse.urlencode({"session_id": SESSION, "reader": READER, "signals": "mentions"})
    # A separate request reads the binding back from the database.
    assert _call(port, "GET", f"/api/wake/actionable?{query}")["project_id"] == project_id

    watcher = _Watcher(port, home, cwd=outside)
    watcher.wait_armed()
    _peer_mentions_reader(port, project_id)
    rc, out = watcher.finish()

    assert rc == 0, f"the peer's mention did not wake the watcher (rc={rc}):\n{out}"
    assert '"new_mentions_since":1' in out


def test_watcher_that_can_never_hear_a_mention_says_so_and_exits(hook_server, dirs):
    """No project anywhere: the watcher must not sit there printing benign."""
    port, _db, _slots = hook_server
    home, _project_root, outside = dirs

    watcher = _Watcher(port, home, cwd=outside)
    rc, out = watcher.finish(timeout=15)

    assert rc == 5, f"expected the deaf exit (rc=5), got rc={rc}:\n{out}"
    assert "WATCHER_DEAF" in out and "project_id" in out and "mentions" in out
    assert "STATUS benign" not in out
