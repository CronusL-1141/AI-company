"""Process-level acceptance for service recovery and database ownership."""

from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import pytest
from testlib import serve_in_background

from .desktop_runtime_sandbox import TIMEOUT, Sandbox, output_json, wait_for


@pytest.fixture
def box(tmp_path):
    with TemporaryDirectory(dir=tmp_path) as directory:
        isolated = Sandbox(Path(directory))
        try:
            isolated.setup_port()
            yield isolated
        finally:
            isolated.cleanup()
            log = isolated.data / "api-stderr.log"
            if log.is_file() and log.stat().st_size:
                print(f"{log.name} output:\n{log.read_text(errors='replace')[-3000:]}")
            denied = [trace.read_text() for trace in isolated.traces.glob("*.denied")]
            assert not denied, f"Runtime attempted to leave the test sandbox: {denied}"


def test_subprocess_guard_checks_network_database_and_spawn_before_running_runtime(box):
    result = box.run(["-c", """
import os, signal, sqlite3, subprocess, sys
from pathlib import Path

assert getattr(sys, 'desktop_runtime_test_guard', False)
probes = [
    lambda: sys.audit('socket.connect', None, ('127.0.0.1', 8000)),
    lambda: sqlite3.connect(sys.argv[1]),
    lambda: sqlite3.connect(Path(sys.argv[1]).as_uri() + '?mode=ro', uri=True),
    lambda: subprocess.run(['/usr/sbin/lsof', '-w', '-F', 'pc', '--', sys.argv[1]]),
    lambda: subprocess.run(['unapproved-test-executable']),
    lambda: subprocess.run([sys.executable, '-S', '-c', 'raise AssertionError()']),
    lambda: sys.audit('os.kill', 1, signal.SIGTERM),
]
for probe in probes:
    try:
        probe()
    except PermissionError:
        continue
    raise AssertionError('isolation failed to reject a probe')
child = subprocess.Popen(
    [sys.executable, '-c', 'import sys, threading; assert sys.desktop_runtime_test_guard; '
     'print("guard ready", flush=True); threading.Event().wait(30)'],
    env=dict(os.environ, PYTHONPATH=os.path.join(os.environ['DESKTOP_TEST_SOURCE'], 'src')),
    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
    start_new_session=True,
)
assert child.stdout.readline().strip() == 'guard ready'
print(child.pid)
""", str(box.root.parent / "outside.db")])
    (trace,) = box.traces.glob("*.denied")
    assert len(trace.read_text().splitlines()) == 7
    trace.unlink()
    assert result.returncode == 0, result.stderr
    assert not (box.root.parent / "outside.db").exists()
    pid = int(result.stdout)
    wait_for(lambda: box.process(pid), "detached probe to register its identity")
    box.cleanup()
    assert box.process(pid) is None


def test_another_client_recovers_after_the_starter_is_killed(box):
    box.primary.close()
    release = box.root / "release-database"
    command = box.ensure_args(box.url)
    try:
        with box.spawn(command, DESKTOP_TEST_DATABASE_GATE=str(release)) as starter:
            (api_pid,) = wait_for(lambda: box.database_pids or _assert_running(starter),
                                  "first API opening its database")
            assert api_pid != starter.pid and box.process(api_pid) is not None
            _assert_running(starter)
            starter.kill()
            assert starter.wait(timeout=10) != 0

        with box.spawn(command, DESKTOP_TEST_TRACE_CONNECT="1") as follower:
            connected = box.traces / f"{follower.pid}.connect"
            wait_for(lambda: connected.exists() or _assert_running(follower), "follower to poll the starting API")
            release.touch()
            stdout, stderr = follower.communicate(timeout=TIMEOUT)
            assert follower.returncode == 0, (stdout, stderr)
        resumed = json.loads(stdout)
        assert resumed["ok"] and resumed["pid"] == api_pid and resumed["url"] == box.url, resumed
        assert box.database_pids == {api_pid}
        assert _request(box, "GET", "/api/health")["status"] == "ok"
    finally:
        release.touch()


def _assert_running(starter) -> None:
    assert starter.poll() is None, starter.communicate(timeout=3)


class _ForeignHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(418)
        self.end_headers()

    def log_message(self, *_args):
        pass


def test_occupied_fixed_address_is_reported_without_starting_elsewhere(box):
    with HTTPServer(("127.0.0.1", box.port), _ForeignHandler, bind_and_activate=False) as foreign:
        foreign.socket.close()
        foreign.socket = box.primary
        foreign.server_activate()
        thread = serve_in_background(foreign)
        try:
            refusal = output_json(box.run(box.ensure_args(box.url)), ok=False)
            assert refusal["url"] == box.url and refusal["state"] == "conflict", refusal
            assert refusal["reason"] == "port_occupied", refusal
            with httpx.Client(trust_env=False, timeout=5) as client:
                assert client.get(box.url).status_code == 418
            assert not box.database_pids
            assert not box.db.exists()
            assert box.port_file.read_text().strip() == str(box.port)
        finally:
            foreign.shutdown()
            thread.join(timeout=5)
            assert not thread.is_alive()


def test_same_database_cannot_start_on_a_second_address(box):
    box.primary.close()
    box.alternate.close()
    first = output_json(box.run(box.ensure_args(box.url)))
    alias = box.data / "alias.db"
    os.link(box.db, alias)
    refusal = output_json(box.run(box.ensure_args(box.other_url), AITEAM_DB_PATH=str(alias)), ok=False)
    assert refusal["state"] == "conflict" and refusal["reason"] == "address_conflict", refusal
    assert box.database_pids == {first["pid"]}
    assert box.port_file.read_text().strip() == str(box.port)
    assert _request(box, "GET", "/api/health")["status"] == "ok"
    _assert_offline(box.other_url)


def test_unregistered_hardlink_cannot_start_from_another_data_directory(box):
    box.primary.close()
    box.alternate.close()
    first = output_json(box.run(box.ensure_args(box.url)))
    other_data, other_temp = box.root / "other-data", box.root / "other-temp"
    other_data.mkdir()
    other_temp.mkdir()
    alias = other_data / "alias.db"
    os.link(box.db, alias)
    assert box.db.samefile(alias)
    overrides = {
        "AITEAM_DATA_DIR": str(other_data), "AITEAM_DB_PATH": str(alias),
        "TMPDIR": str(other_temp), "TEMP": str(other_temp), "TMP": str(other_temp),
        # A competing API can report that it tried to open SQLite. Keep it
        # blocked before connect so a failing test never lets it write the DB.
        "DESKTOP_TEST_DATABASE_GATE": str(box.root / "keep-second-db-closed"),
    }
    with box.spawn(box.ensure_args(box.other_url), **overrides) as challenger:
        def refused():
            assert box.database_pids == {first["pid"]}, "Another API reached SQLite startup for the same file"
            return challenger.poll() is not None

        wait_for(refused, "second data directory to reject the unregistered hard link")
        stdout, stderr = challenger.communicate(timeout=5)
        assert challenger.returncode == 1, (stdout, stderr)
    status = json.loads(stdout)
    assert not status["ok"] and status["state"] == "conflict" and status["reason"] == "ownership_unknown", status
    assert status["db_path"] == str(alias), status
    assert _request(box, "GET", "/api/health")["pid"] == first["pid"]
    _assert_offline(box.other_url)


def test_cli_stop_preserves_pause_and_explicit_start_recovers_saved_data(box):
    box.primary.close()
    first = output_json(box.service("start"))
    assert first["url"] == box.url and first["pid"] in box.database_pids, first
    assert first["db_path"] == str(box.db), first
    project = _request(box, "POST", "/api/projects", {"name": "Runtime restart", "root_path": str(box.cwd)})["data"]
    project_path = f"/api/projects/{project['id']}"
    assert output_json(box.service("status"))["pid"] == first["pid"]

    stopped = output_json(box.service("stop"))
    assert stopped["ok"] and stopped["state"] == "paused", stopped
    wait_for(lambda: box.process(first["pid"]) is None, "first service to exit")
    _assert_offline(box.url)
    paused = output_json(box.run(box.ensure_args(box.url)), ok=False)
    assert paused["state"] == "paused" and paused["reason"] == "paused", paused
    assert output_json(box.service("status"))["state"] == "paused"
    assert box.database_pids == {first["pid"]}
    _assert_offline(box.url)

    second = output_json(box.service("start"))
    assert second["url"] == box.url and second["pid"] != first["pid"], second
    assert _request(box, "GET", project_path)["data"]["name"] == project["name"]
    restarted = output_json(box.service("restart"))
    assert restarted["url"] == box.url and restarted["pid"] not in {first["pid"], second["pid"]}, restarted
    assert _request(box, "GET", project_path)["data"]["name"] == project["name"]
    wait_for(lambda: box.process(second["pid"]) is None, "second service to exit")


def _request(box: Sandbox, method: str, path: str, body: dict | None = None):
    with httpx.Client(trust_env=False, timeout=10) as client:
        response = client.request(method, box.url + path, json=body)
        response.raise_for_status()
        return response.json()


def _assert_offline(url: str) -> None:
    with httpx.Client(trust_env=False, timeout=5) as client, pytest.raises(httpx.ConnectError):
        client.get(url + "/api/health")
