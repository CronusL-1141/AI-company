"""What every process a test starts carries, and the sweep of those still running when the run ends.

A client of the OS service that a test starts without an address cannot reach the developer's
live service: its default port is one nothing listens on. A process a test leaves running, in
the test's process group or in a session of its own, with a worker killed under it or not, ends
with the run; one left by a run killed before its sweep ends with the next run. The inner runs
load the plugin the way this suite does (tests/child_processes.py, from tests/), in a scratch
directory of their own.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import child_processes
import psutil
import pytest

TESTS = Path(__file__).resolve().parents[1]
ROOT = TESTS.parent
HOOKS = ROOT / "plugin" / "hooks"

# A hook's own resolution of the API address (AITEAM_API_URL, the port file, the default port),
# then one request there, only if that is the unreachable port: were the default the live
# service's, this test would not be the one to reach it.
CLIENT = f'''
import json, sys, urllib.error, urllib.request
sys.path.insert(0, {str(HOOKS)!r})
import hook_core
url = hook_core._get_api_url()
answer = "not tried"
if url == "http://127.0.0.1:{child_processes.UNREACHABLE_PORT}":
    try:
        urllib.request.build_opener(urllib.request.ProxyHandler({{}})).open(url + "/api/health", timeout=10)
        answer = "answered"
    except urllib.error.URLError as error:
        answer = type(error.reason).__name__
print(json.dumps({{"url": url, "answer": answer}}))
'''

SLEEPER = [sys.executable, "-c", "import time; time.sleep(600)"]


def _client_env(home: Path) -> dict[str, str]:
    """A test's own environment for a client: a home with a data directory, no address in it."""
    (home / ".aiteam").mkdir(parents=True)
    return {"HOME": str(home), "PATH": os.environ.get("PATH", os.defpath)}


def _run_client(how: str, tmp_path: Path, monkeypatch) -> dict:
    if how == "explicit-env":
        result = subprocess.run([sys.executable, "-c", CLIENT], env=_client_env(tmp_path / "home"),
                                capture_output=True, text=True, timeout=60, check=True)
        return json.loads(result.stdout)
    if how == "inherited-env":
        # A home of its own here too: an app another test served in this process left its port
        # file in the shared one.
        monkeypatch.setenv("HOME", _client_env(tmp_path / "home")["HOME"])
        result = subprocess.run([sys.executable, "-c", CLIENT], capture_output=True, text=True,
                                timeout=60, check=True)
        return json.loads(result.stdout)

    async def started_by_asyncio() -> bytes:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-c", CLIENT, env=_client_env(tmp_path / "home"), stdout=subprocess.PIPE)
        output, _ = await process.communicate()
        assert process.returncode == 0
        return output

    return json.loads(asyncio.run(started_by_asyncio()))


@pytest.mark.parametrize("how", ["explicit-env", "inherited-env", "asyncio"])
def test_a_client_a_test_starts_without_an_address_is_refused_not_sent_to_the_live_service(how, tmp_path, monkeypatch):
    seen = _run_client(how, tmp_path, monkeypatch)
    assert seen == {"url": f"http://127.0.0.1:{child_processes.UNREACHABLE_PORT}",
                    "answer": "ConnectionRefusedError"}


def test_an_address_the_test_gives_is_kept(tmp_path):
    env = {**_client_env(tmp_path / "home"), "AITEAM_API_URL": "http://127.0.0.1:1"}
    result = subprocess.run([sys.executable, "-c", CLIENT], env=env, capture_output=True, text=True,
                            timeout=60, check=True)
    assert json.loads(result.stdout) == {"url": "http://127.0.0.1:1", "answer": "not tried"}


def test_a_process_a_test_starts_carries_this_run(tmp_path):
    process = subprocess.Popen(SLEEPER, env=_client_env(tmp_path / "home"))
    try:
        assert psutil.Process(process.pid).environ()[child_processes.RUN_ENV] == os.environ[child_processes.RUN_ENV]
    finally:
        process.kill()
        process.wait()


# --- the sweep: inner runs ----------------------------------------------------------------

# A test that leaves a process in its own group, and one that starts a service in a session of
# its own (as the product starts the API), which starts a helper with an environment of its own
# choosing (no run mark), then kills the worker it runs in.
LEAVING_TESTS = '''
import os, signal, subprocess, sys, time

SLEEP = "import time; time.sleep(600)"
# It starts its helper with an environment of its own choosing: no run mark.
SERVICE = (
    "import subprocess, sys, time\\n"
    "helper = subprocess.Popen([sys.executable, '-c', %r], env={'PATH': '/usr/bin:/bin'})\\n"
    "open(sys.argv[1], 'w').write(str(helper.pid))\\n"
    "time.sleep(600)\\n"
) % SLEEP


def _note(name, pid):
    with open(os.path.join(os.environ["SWEEP_NOTES"], name), "w") as note:
        note.write(str(pid))


def test_a_left_process():
    _note("left", subprocess.Popen([sys.executable, "-c", SLEEP]).pid)


def test_z_a_service_then_the_worker_is_killed():
    helper = os.path.join(os.environ["SWEEP_NOTES"], "helper")
    service = subprocess.Popen([sys.executable, "-c", SERVICE, helper], start_new_session=True)
    _note("service", service.pid)
    while not (os.path.exists(helper) and open(helper).read()):
        time.sleep(0.01)
    os.kill(os.getpid(), signal.SIGKILL)
'''


def _inner_run(directory: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    run_env = {key: value for key, value in os.environ.items()
               if key not in {"PYTEST_ADDOPTS", "PYTEST_PLUGINS", "PY_COLORS", "FORCE_COLOR"}}
    run_env["PYTHONPATH"] = os.pathsep.join([str(TESTS), str(ROOT / "src")])
    run_env.update(env or {})
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "child_processes", "-p", "no:cacheprovider", "--color=no",
         "-q", *args],
        cwd=directory, env=run_env, capture_output=True, text=True, timeout=180,
    )


def _running(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def _kill(pids) -> None:
    for pid in pids:
        try:
            psutil.Process(pid).kill()
        except psutil.NoSuchProcess:
            pass


@pytest.mark.skipif(os.name == "nt", reason="no SIGKILL or session of its own to start a service in")
def test_what_the_tests_leave_running_ends_with_the_run_even_with_a_worker_killed(tmp_path):
    notes = tmp_path / "notes"
    notes.mkdir()
    (tmp_path / "test_leaving.py").write_text(LEAVING_TESTS, encoding="utf-8")
    result = _inner_run(tmp_path, "-n", "1", "--dist", "loadfile", env={"SWEEP_NOTES": str(notes)})
    pids = {note.name: int(note.read_text()) for note in notes.iterdir()}
    try:
        assert set(pids) == {"left", "service", "helper"}, result.stdout + result.stderr
        assert "crashed" in result.stdout, result.stdout  # the worker died in the middle of the test
        assert [name for name, pid in pids.items() if _running(pid)] == []
        assert "processes the tests left running, now ended" in result.stdout
    finally:
        _kill(pids.values())


def _ended_run_mark() -> str:
    """The mark of a run whose owner is gone."""
    owner = subprocess.Popen([sys.executable, "-c", "pass"])
    started = psutil.Process(owner.pid).create_time()
    owner.wait()
    return f"{owner.pid}-{started:.3f}"


def test_a_run_ends_what_an_ended_run_left_and_leaves_a_live_runs_processes(tmp_path):
    marks = {"ended run": _ended_run_mark(), "live run": os.environ[child_processes.RUN_ENV]}
    left = {who: subprocess.Popen(SLEEPER, env={**os.environ, child_processes.RUN_ENV: mark}, start_new_session=True)
            for who, mark in marks.items()}
    try:
        (tmp_path / "test_nothing.py").write_text("def test_nothing():\n    pass\n", encoding="utf-8")
        result = _inner_run(tmp_path, "-p", "no:xdist")
        assert result.returncode == 0, result.stdout + result.stderr
        left["ended run"].wait(timeout=30)
        assert _running(left["live run"].pid)
        assert f"(an earlier run) {left['ended run'].pid}:" in result.stdout
    finally:
        for process in left.values():
            process.kill()
            process.wait()
