"""Runtime listener ownership and pinned process signals."""

import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from contextlib import contextmanager
from unittest.mock import Mock

import psutil
import pytest

import aiteam
from aiteam.runtime import identity, legacy, termination


def _free_port():
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        return reservation.getsockname()[1]


def _responding(port, timeout):
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
            f"http://127.0.0.1:{port}/", timeout=timeout,
        ) as response:
            return response.status == 200
    except OSError:
        return False


# A minimal ASGI stand-in for aiteam.api.app so real uvicorn can run it alone or
# with --reload / --workers (children then hold the listening socket as well).
# Each serving process leaves a ready-<pid> marker once its lifespan startup is complete.
_FAKE_API_APP = (
    "import json, os, pathlib\n"
    f"VERSION = {aiteam.__version__!r}\n"
    "def create_app():\n"
    "    db = pathlib.Path('runtime.db').open('a+b')\n"
    "    async def app(scope, receive, send):\n"
    "        if scope['type'] == 'lifespan':\n"
    "            while True:\n"
    "                message = await receive()\n"
    "                if message['type'] == 'lifespan.startup':\n"
    "                    await send({'type': 'lifespan.startup.complete'})\n"
    "                    pathlib.Path(f'ready-{os.getpid()}').touch()\n"
    "                elif message['type'] == 'lifespan.shutdown':\n"
    "                    db.close()\n"
    "                    await send({'type': 'lifespan.shutdown.complete'})\n"
    "                    return\n"
    "        await send({'type': 'http.response.start', 'status': 200,\n"
    "                    'headers': [(b'content-type', b'application/json')]})\n"
    "        await send({'type': 'http.response.body',\n"
    "                    'body': json.dumps({'version': VERSION, 'total': 0}).encode()})\n"
    "    return app\n"
)
# Per form, once up: processes holding the listening socket, and processes whose
# lifespan startup is complete (the workers in multi-process forms, the root in a single one).
_TREE = {"single": (1, 1), "reload": (2, 1), "workers": (3, 2)}


def _form_command(root, form: str, port: int) -> list[str]:
    """Write the stand-in for *form* under *root* and return its command line."""
    package = root / "aiteam" / "api"
    package.mkdir(parents=True)
    (root / "aiteam" / "__init__.py").write_text("")
    (package / "__init__.py").write_text("")
    (package / "app.py").write_text(_FAKE_API_APP)
    (root / "watch").mkdir()
    extra = {"single": [], "reload": ["--reload", "--reload-dir", str(root / "watch")],
             "workers": ["--workers", "2"]}[form]
    return [sys.executable, "-m", "uvicorn", "aiteam.api.app:create_app", "--factory",
            "--host", "127.0.0.1", "--port", str(port), *extra]


def _connections(process) -> list:
    """Process.net_connections() since psutil 6.0, connections() before (5.9.8 is supported)."""
    return (getattr(process, "net_connections", None) or process.connections)(kind="tcp")


def _tree_state(proc: subprocess.Popen, port: int, root) -> tuple[int, int]:
    """(processes of the tree listening on *port*, serving processes marked ready).

    Each process is asked for its own sockets, independently of the lookup
    under test, so a lookup that misses holders fails its test, not the fixture.
    """
    members = _api_tree(proc)
    listening = sum(any(connection.status == psutil.CONN_LISTEN and connection.laddr.port == port
                        for connection in _connections(member))
                    for member in members)
    ready = sum((root / f"ready-{member.pid}").exists() for member in members[1:] or members[:1])
    return listening, ready


def _wait_until_up(proc: subprocess.Popen, port: int, root, form: str) -> None:
    state = (0, 0)
    for _ in range(300):
        try:
            state = _tree_state(proc, port, root)
        except psutil.NoSuchProcess:
            state = (0, 0)  # a member exited between listing and asking
        if state == _TREE[form] and _responding(port, timeout=0.2):
            return
        if proc.poll() is not None:
            break
        time.sleep(0.1)
    pytest.fail(f"{form} fixture did not start ({state[0]} listening, {state[1]} ready processes)")


@contextmanager
def _api_form(root, form: str):
    """A real process tree in *form* once every listener and lifespan is up;
    yields (proc, port, family), the family's root first.

    The tree runs in its own process group. From the spawn on, leaving the
    block kills that group, after a graceful stop once the tree was up: workers
    outlive their main, and those it orphaned are no longer its children.
    """
    port = _free_port()
    env = {**os.environ, "PYTHONPATH": str(root)}
    proc = subprocess.Popen(_form_command(root, form, port), cwd=root, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    family: list = []
    try:
        _wait_until_up(proc, port, root, form)
        family = _api_tree(proc)
        yield proc, port, family
    finally:
        try:
            if family:
                _stop_gracefully(proc, family)
        finally:
            _kill_process_group(proc)


def _stop_gracefully(proc: subprocess.Popen, family: list) -> None:
    """The root and the workers captured earlier get their graceful exit; psutil
    refuses reused PIDs."""
    if proc.poll() is None:
        proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass
    for member in family:
        try:
            member.terminate()
        except psutil.NoSuchProcess:
            pass
    psutil.wait_procs(family, timeout=10)


def _kill_process_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass  # nothing left in the group (macOS refuses a group of zombies)
    proc.wait(timeout=5)


def _api_tree(proc: subprocess.Popen) -> list:
    """Handles for the root and its multiprocessing workers, the root first."""
    root = psutil.Process(proc.pid)
    return [root, *(child for child in root.children()
                    if "--multiprocessing-fork" in child.cmdline())]


def _seen_listeners(port: int) -> set[int] | None:
    """The port's listeners, or None while a holder that exited between reading
    the listen table and its descriptors leaves them unverified."""
    try:
        return identity.listener_pids(port)
    except identity.UnverifiedListenersError:
        return None


def _tree_with_helpers(proc: subprocess.Popen) -> list:
    main = psutil.Process(proc.pid)
    return [main, *main.children(recursive=True)]


def _left_running(members: list) -> list[int]:
    """PIDs of *members* still running after a short grace; zombies hold nothing."""
    _, alive = psutil.wait_procs(members, timeout=5)
    running = []
    for member in alive:
        try:
            if member.status() != psutil.STATUS_ZOMBIE:
                running.append(member.pid)
        except psutil.NoSuchProcess:
            pass
    return running


@pytest.mark.skipif(os.name != "posix", reason="POSIX process trees")
def test_fixture_start_failure_leaves_no_process(tmp_path, monkeypatch):
    """A main that dies once its workers are up fails the fixture, and the
    failure path still stops the workers and helpers it orphaned."""
    started: list = []
    tree_state = _tree_state

    def main_dies_once_up(proc, port, root):
        state = tree_state(proc, port, root)
        if state == _TREE["workers"] and not started:
            started.extend(_tree_with_helpers(proc))
            os.kill(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)
        return (0, 0) if started else state

    monkeypatch.setattr(sys.modules[__name__], "_tree_state", main_dies_once_up)
    with pytest.raises(pytest.fail.Exception, match="workers fixture did not start"):
        with _api_form(tmp_path, "workers"):
            pass
    assert len(started) >= _TREE["workers"][0]
    assert _left_running(started) == []


@pytest.mark.skipif(os.name != "posix", reason="POSIX process trees")
def test_failing_test_and_failing_stop_leave_no_process(tmp_path, monkeypatch):
    """However the block ends, the group is killed: here the test body fails
    and the graceful stop fails after it."""
    monkeypatch.setattr(sys.modules[__name__], "_stop_gracefully",
                        Mock(side_effect=psutil.AccessDenied(0, msg="graceful stop failed")))
    members: list = []
    with pytest.raises(psutil.AccessDenied):
        with _api_form(tmp_path, "workers") as (proc, port, family):
            members.extend(_tree_with_helpers(proc))
            raise RuntimeError("test body failed")
    assert len(members) >= _TREE["workers"][0]
    assert _left_running(members) == []


@pytest.mark.skipif(os.name != "posix", reason="POSIX process trees")
@pytest.mark.parametrize("form", ["single", "reload", "workers"])
def test_verify_legacy_listener_and_database_holder(tmp_path, form):
    with _api_form(tmp_path, form) as (proc, port, _):
        db = tmp_path / "runtime.db"
        assert legacy.listening_port(db, 2) == port
        assert legacy.database_holder(proc.pid, db, 2)


def test_signals_go_through_pinned_handles_only(monkeypatch):
    """psutil refuses to signal a reused PID through its pinned handle."""
    reused = Mock(pid=4242)
    reused.terminate.side_effect = psutil.NoSuchProcess(4242, msg="PID has been reused")
    reused.kill.side_effect = psutil.NoSuchProcess(4242, msg="PID has been reused")

    def bare_kill(pid, signum):
        pytest.fail(f"signalled bare PID {pid}")

    monkeypatch.setattr(os, "kill", bare_kill)
    termination.signal_api_process(reused, kill=False, reason="explicit_restart")
    termination.signal_api_process(reused, kill=True, reason="explicit_restart_escalation")
    reused.terminate.assert_called_once_with()
    reused.kill.assert_called_once_with()


@pytest.mark.skipif(os.name != "posix", reason="POSIX process trees")
@pytest.mark.parametrize("form", ["workers", "reload"])
def test_orphaned_workers_do_not_authorize_legacy_ownership(tmp_path, form):
    with _api_form(tmp_path, form) as (proc, port, family):
        proc.kill()
        proc.wait(timeout=5)
        workers = family[1:]
        for _ in range(100):
            if _seen_listeners(port) == {member.pid for member in workers}:
                break
            time.sleep(0.05)
        else:
            pytest.fail("Workers did not outlive their main process")
        for worker in workers:
            assert identity.classify_api_process(worker.pid) == (identity.UNKNOWN, None)
        assert legacy.pid_on_port(tmp_path / "runtime.db", port, 2) is None
        assert all(member.is_running() for member in workers)


@pytest.mark.skipif(os.name != "posix", reason="POSIX process trees")
def test_listener_lookup_excludes_connected_client():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(5)
        port = listener.getsockname()[1]
        command = (
            "import socket, sys\n"
            "with socket.create_connection(('127.0.0.1', int(sys.argv[1]))) as connection:\n"
            "    sys.stdin.read()\n"
        )
        with subprocess.Popen([sys.executable, "-c", command, str(port)], stdin=subprocess.PIPE) as client:
            connection, _ = listener.accept()
            with connection:
                assert identity.listener_pids(port, timeout=2) == {os.getpid()}
                assert client.poll() is None
            client.communicate(timeout=5)
