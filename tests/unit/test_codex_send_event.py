"""Exercise the real Codex sender process against an isolated HTTP receiver."""

from __future__ import annotations

import json
import os
import runpy
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from testlib import serve_in_background

ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / "plugin/harness/codex/hooks/send_event_codex.py"

# How long a case waits on one sender process: a guard against a hang, not a limit the sender is
# held to. A starved runner can take seconds just to start the interpreter (11s seen with every
# core busy), before the sender's first line; the host's 5s is upheld by the sender's budgets.
HANG_GUARD_S = 60

# The sender's wall-clock budgets start at its first line, so on a starved machine they run out in
# a step a case only passes through, and the case answers differently under load; so does the
# primary POST's time limit, which waits on the receiver, a thread of the starved test process.
# Cases run the sender with every budget and that limit scaled by UNHURRIED (their proportions
# kept) and the counter's lock wait as shipped. A case about one budget keeps that one as shipped
# (``keep``); the lock wait has its own case, on what a write asks SQLite for.
UNHURRIED = 10

# Runs the sender as Codex does (its folder first on sys.path, argv[0] the script) after scaling
# its budgets. Arguments: scale, budgets kept as shipped (comma-separated), script, event.
_SENDER = """\
import os, runpy, sys
scale, keep, script = float(sys.argv[1]), set(sys.argv[2].split(",")), sys.argv[3]
sys.argv, sys.path[0] = sys.argv[3:], os.path.dirname(script)

def scale_budgets(namespace, names):
    for name in names:
        if name not in keep:
            namespace[name] *= scale

import hook_core
if "PRIMARY_TIMEOUT" not in keep:
    # hook_core gives the primary POST an HTTP timeout of its own, equal to PRIMARY_TIMEOUT.
    open_api = hook_core.open_api
    hook_core.open_api = lambda request, timeout, **options: open_api(request, timeout * scale, **options)
try:
    import codex_completion_delivery
except ModuleNotFoundError:  # a case runs the sender without it
    pass
else:
    scale_budgets(vars(codex_completion_delivery), ("PRIMARY_TIMEOUT", "REPLAY_BUDGET"))
main = runpy.run_path(script, run_name="send_event_codex")["main"]
scale_budgets(main.__globals__, ("_WORK_BUDGET", "_COUNTER_BUDGET"))
main()
"""


def _sender(event: str | None = "PostToolUse", *, script: Path = HOOK, keep: tuple[str, ...] = ()) -> list[str]:
    """The command line of one unhurried sender run (UNHURRIED)."""
    return [sys.executable, "-c", _SENDER, str(UNHURRIED), ",".join(keep), str(script),
            *([event] if event is not None else [])]


def _counts(path: Path) -> dict[str, int]:
    with sqlite3.connect(path / "hook-counts.sqlite3") as connection:
        return dict(connection.execute("SELECT state, count FROM counters"))


def _invocations(path: Path) -> list[dict]:
    with sqlite3.connect(path / "hook-counts.sqlite3") as connection:
        connection.row_factory = sqlite3.Row
        return [dict(row) for row in connection.execute("SELECT * FROM invocations")]


class _Quiet(BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:
        pass


class _Receiver(ThreadingHTTPServer):
    request_queue_size = 128  # the concurrent cases connect 48 senders at once, as a real API takes them


@contextmanager
def _serving(handler: type[BaseHTTPRequestHandler]) -> Iterator[str]:
    """The URL of ``handler`` served on a free loopback port for the block."""
    server = _Receiver(("127.0.0.1", 0), handler)
    thread = serve_in_background(server)
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.fixture
def receiver():
    bodies = []

    class Handler(_Quiet):
        def do_POST(self) -> None:  # noqa: N802
            bodies.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{}')

    with _serving(Handler) as url:
        yield url, bodies


def _env(path: Path, url: str) -> dict[str, str]:
    return {
        **os.environ,
        "AITEAM_CODEX_STATE_DIR": str(path),
        "AITEAM_API_URL": url,
        "CODEX_HOME": str(path / "codex home"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "NO_PROXY": "127.0.0.1,localhost",
    }


def _run(path: Path, url: str, raw: str, event: str | None = "PostToolUse", *, keep: tuple[str, ...] = ()):
    result = subprocess.run(
        _sender(event, keep=keep), input=raw, text=True, capture_output=True, env=_env(path, url),
        timeout=HANG_GUARD_S,
    )
    assert result.returncode == 0
    assert result.stdout == ""
    assert "[aiteam-codex-hook] invoked\n" in result.stderr
    return result


@pytest.mark.parametrize("response", ["plain response", {"result": "structured"}])
def test_post_and_argv_override(tmp_path, receiver, response):
    url, bodies = receiver
    payload = {
        "hook_event_name": "ignored", "tool_name": "Bash", "tool_response": response,
        "codex_parent_pid": -1,
    }
    result = _run(tmp_path, url, json.dumps(payload))
    assert "[aiteam-codex-hook] posted\n" in result.stderr
    body, = bodies
    sampled_at = body.pop("source_observed_at")
    assert datetime.fromisoformat(sampled_at).tzinfo is not None
    # The Codex home this hook's own Codex runs with: the API queues a wake into that one.
    assert body.pop("codex_home_dir") == str(tmp_path / "codex home")
    assert body == {
        **payload, "hook_event_name": "PostToolUse", "harness": "codex",
        "codex_parent_pid": os.getpid(),
    }
    assert _counts(tmp_path) == {
        "invoked": 1, "posted": 1, "inert_dropped": 0, "post_unreachable": 0, "error": 0,
    }


@pytest.mark.parametrize("event", ["PreToolUse", "PostToolUse"])
@pytest.mark.parametrize("name", ["update_plan", "mcp__codex_app__list_threads"])
def test_inert_without_post(tmp_path, receiver, event, name):
    url, bodies = receiver
    result = _run(tmp_path, url, json.dumps({"tool_name": name}), event)
    assert "[aiteam-codex-hook] inert_dropped\n" in result.stderr
    assert bodies == []
    assert _counts(tmp_path)["inert_dropped"] == 1


@pytest.mark.parametrize("name", [
    "collaborationspawn_agent", "collaborationwait_agent", "collaborationsend_message",
    "collaborationfollowup_task", "collaborationlist_agents", "collaborationinterrupt_agent",
    "spawn_agent", "send_input", "close_agent", "resume_agent", "view_image",
    "list_mcp_resources", "read_mcp_resource", "mcp__ai_team_os__task_memo_read",
    "mcp__ai-team-os__task_memo_add", "unregistered_tool",
])
def test_keep_activity_tools(tmp_path, receiver, name):
    url, bodies = receiver
    _run(tmp_path, url, json.dumps({"tool_name": name}))
    assert bodies[0]["tool_name"] == name
    assert _counts(tmp_path)["posted"] == 1


def test_non_tool_event_and_payload_event(tmp_path, receiver):
    url, bodies = receiver
    _run(tmp_path, url, json.dumps({"hook_event_name": "Stop", "tool_name": "update_plan"}), None)
    assert bodies[0]["hook_event_name"] == "Stop"


def test_entry_declares_codex_and_preserves_exact_dispatch_when_oversized(tmp_path, receiver):
    url, bodies = receiver
    state_dir = tmp_path / ("account-" + "a" * 130) / ("nested-" + "b" * 130)
    payload = {"session_id": "native-parent", "agent_id": "native-child",
               "agent_type": "default", "harness": "claude-code", "tool_name": "Bash",
               "timestamp": "2020-01-01T00:00:00Z", "source_observed_at": "untrusted-value",
               "parent_thread_id": "native-parent",
               "tool_input": {"large": list(range(10_000))}}
    _run(state_dir, url, json.dumps(payload))
    body, = bodies
    assert body["_stripped"] is True
    assert body["harness"] == "codex"
    assert body["agent_id"] == "native-child"
    assert body["agent_type"] == "default"
    assert body["session_id"] == "native-parent"
    assert body["parent_thread_id"] == "native-parent"
    assert body["timestamp"] == "2020-01-01T00:00:00Z"
    assert body["codex_home_dir"] == str(state_dir / "codex home")
    assert body["codex_parent_pid"] == os.getpid()
    assert datetime.fromisoformat(body["source_observed_at"]).tzinfo is not None


def _until_invoked(path: Path) -> dict[str, int]:
    """The counts once the sender has committed its invocation, as it does before reading stdin.

    Acquiring the transaction after the invocation marker may race the commit, so poll the
    counter within the hang guard.
    """
    deadline = time.monotonic() + HANG_GUARD_S
    while time.monotonic() < deadline:
        try:
            counts = _counts(path)
        except sqlite3.Error:
            counts = {}
        if counts.get("invoked") == 1:
            return counts
        time.sleep(0.01)
    pytest.fail("no invocation committed before stdin")


def test_source_observation_is_sampled_before_stdin_wait(tmp_path, receiver):
    url, bodies = receiver
    process = subprocess.Popen(
        _sender("PreToolUse"), stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=_env(tmp_path, url),
    )
    try:
        _until_invoked(tmp_path)
        before_input = datetime.now(UTC)
        stdout, _ = process.communicate(json.dumps({"tool_name": "Bash"}), timeout=HANG_GUARD_S)
        assert process.returncode == 0 and stdout == ""
        body, = bodies
        assert datetime.fromisoformat(body["source_observed_at"]) <= before_input
    finally:
        if process.poll() is None:
            process.terminate()
            process.communicate(timeout=HANG_GUARD_S)


@pytest.mark.parametrize("raw", ["", "{", "[]", "null", '"text"', "42"])
def test_bad_payload(tmp_path, receiver, raw):
    url, bodies = receiver
    result = _run(tmp_path, url, raw)
    assert "[aiteam-codex-hook] error\n" in result.stderr
    assert bodies == []
    assert _counts(tmp_path)["error"] == 1


def test_missing_event(tmp_path, receiver):
    url, bodies = receiver
    _run(tmp_path, url, "{}", None)
    assert _counts(tmp_path)["error"] == 1
    assert not bodies


def test_unreachable(tmp_path):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        result = _run(tmp_path, url, "{}")
    assert "[aiteam-codex-hook] post_unreachable\n" in result.stderr
    assert _counts(tmp_path)["post_unreachable"] == 1


def test_corrupt_counter_is_not_replaced(tmp_path, receiver):
    url, bodies = receiver
    path = tmp_path / "hook-counts.sqlite3"
    original = b"corrupt counter bytes"
    path.write_bytes(original)
    result = _run(tmp_path, url, "{}")
    assert result.stderr.count("counter_write_failed") == 2
    assert path.read_bytes() == original
    assert len(bodies) == 1


@pytest.mark.parametrize("event", ["PreToolUse", "PostToolUse"])
def test_counter_write_lock_does_not_prevent_delivery(tmp_path, receiver, event):
    """Both counter writes give up on a held lock and the event is still delivered.

    How long each write may wait, and that it stays within the host's 5s, is
    test_a_counter_write_waits_the_shipped_lock_wait_and_no_longer_than_its_stage.
    """
    url, bodies = receiver
    path = tmp_path / "hook-counts.sqlite3"
    _run(tmp_path, url, "{}")
    before = _counts(tmp_path)
    with closing(sqlite3.connect(path)) as holder:
        holder.execute("BEGIN IMMEDIATE")
        result = _run(tmp_path, url, '{"tool_name":"Bash"}', event)
        holder.rollback()
    assert "[aiteam-codex-hook] posted\n" in result.stderr
    assert "counter_write_skipped invoked busy" in result.stderr
    assert "counter_write_skipped posted busy" in result.stderr
    assert [body["hook_event_name"] for body in bodies] == ["PostToolUse", event]
    assert _counts(tmp_path) == before
    _run(tmp_path, url, "{}", event)
    assert _counts(tmp_path)["invoked"] == before["invoked"] + 1
    assert _counts(tmp_path)["posted"] == before["posted"] + 1


def test_terminal_counter_write_recovers_skipped_invocation(tmp_path, receiver):
    url, bodies = receiver
    _run(tmp_path, url, "{}")
    counter_path = tmp_path / "hook-counts.sqlite3"
    log_path = tmp_path / "hook-stderr"
    with closing(sqlite3.connect(counter_path)) as holder, log_path.open("wb") as log:
        holder.execute("BEGIN IMMEDIATE")
        process = subprocess.Popen(
            _sender("PreToolUse"), stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=log, text=True, env=_env(tmp_path, url),
        )
        try:
            # Keep stdin open until the sender has skipped the first write.
            wait_until = time.monotonic() + HANG_GUARD_S
            while "counter_write_skipped invoked busy" not in log_path.read_text():
                if process.poll() is not None or time.monotonic() >= wait_until:
                    pytest.fail(f"hook did not skip the locked counter write: {log_path.read_text()}")
                time.sleep(0.01)
            holder.rollback()
            stdout, _ = process.communicate('{"tool_name":"Bash"}', timeout=HANG_GUARD_S)
            assert process.returncode == 0 and stdout == ""
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=HANG_GUARD_S)

    assert len(bodies) == 2
    assert _counts(tmp_path)["invoked"] == _counts(tmp_path)["posted"] == 2
    assert {(row["event"], row["status"]) for row in _invocations(tmp_path)} == {
        ("PreToolUse", "posted"), ("PostToolUse", "posted"),
    }


def test_missing_delivery_module_keeps_inert_and_sender_failure_diagnostics(tmp_path, receiver):
    url, bodies = receiver
    script = tmp_path / HOOK.name
    for name in (HOOK.name, "hook_core.py", "codex_observation.py"):
        (tmp_path / name).write_bytes(HOOK.with_name(name).read_bytes())
    for tool in ("update_plan", "Bash"):
        result = subprocess.run(
            _sender("PreToolUse", script=script), input=json.dumps({"tool_name": tool}),
            text=True, capture_output=True, env=_env(tmp_path, url), timeout=HANG_GUARD_S,
        )
        assert result.returncode == 0 and result.stdout == ""
        assert str(tmp_path) not in result.stderr
    assert bodies == []
    rows = _invocations(tmp_path)
    assert {row["reason_code"] for row in rows} == {"inert_tool", "sender_exception"}
    assert {row["exception_class"] for row in rows} == {"", "ModuleNotFoundError"}


def test_counter_directory_failure_still_posts(tmp_path, receiver):
    url, bodies = receiver
    path = tmp_path / "not-a-directory"
    path.write_text("preserve")
    result = _run(path, url, "{}")
    assert "counter_write_failed" in result.stderr
    assert len(bodies) == 1


def test_invalid_counter_values_are_preserved(tmp_path, receiver):
    url, bodies = receiver
    path = tmp_path / "hook-counts.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE counters (state TEXT PRIMARY KEY, count)")
        connection.execute("INSERT INTO counters VALUES ('invoked', 'broken')")
    result = _run(tmp_path, url, "{}")
    assert result.stderr.count("counter_write_failed") == 2
    assert _counts(tmp_path) == {"invoked": "broken"}
    assert len(bodies) == 1


@pytest.mark.parametrize("workers,calls", [(8, 32), (48, 96)], ids=["8-way", "48-way"])
def test_concurrent_calls_count_each_write_they_report(tmp_path, receiver, workers, calls):
    """Under contention the counter holds exactly the writes the calls report as done.

    A write that waits out the lock is skipped and says so on stderr (how long it waits is
    test_a_counter_write_waits_the_shipped_lock_wait_and_no_longer_than_its_stage); a write that
    goes through counts once. A terminal write recovers a skipped first write's invocation; a
    skipped terminal write leaves the call pending, as a killed sender does. 48 senders at once
    crush a 4-core runner, and the verdict does not depend on how many of them waited too long.
    """
    url, bodies = receiver
    with ThreadPoolExecutor(max_workers=workers) as pool:
        reports = [result.stderr for result in pool.map(lambda _: _run(tmp_path, url, "{}"), range(calls))]

    assert not any("counter_write_failed" in report for report in reports)
    assert all("[aiteam-codex-hook] posted\n" in report for report in reports)
    assert len(bodies) == calls
    first = ["counter_write_skipped invoked " not in report for report in reports]
    terminal = ["counter_write_skipped posted " not in report for report in reports]
    pending = sum(done and not last for done, last in zip(first, terminal))
    assert _counts(tmp_path) == {
        "invoked": sum(done or last for done, last in zip(first, terminal)), "posted": sum(terminal),
        "inert_dropped": 0, "post_unreachable": 0, "error": 0,
    }
    assert sorted(row["status"] for row in _invocations(tmp_path)) == ["pending"] * pending + ["posted"] * sum(terminal)


def test_invoked_committed_before_stdin(tmp_path):
    process = subprocess.Popen(
        _sender("Stop"), stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env=_env(tmp_path, "http://127.0.0.1:1"),
    )
    try:
        assert sum(_until_invoked(tmp_path).values()) == 1
    finally:
        process.kill()
        process.communicate(timeout=HANG_GUARD_S)
    assert _counts(tmp_path)["invoked"] == 1
    row, = _invocations(tmp_path)
    assert row["status"] == "pending"
    assert row["event"] == "Stop"
    assert row["finished_at"] is None


def test_diagnostic_metadata_and_history(tmp_path, receiver):
    url, _ = receiver
    with sqlite3.connect(tmp_path / "hook-counts.sqlite3") as connection:
        connection.execute("CREATE TABLE counters (state TEXT PRIMARY KEY, count INTEGER)")
        connection.executemany("INSERT INTO counters VALUES (?, ?)", [
            ("invoked", 41), ("posted", 35), ("error", 6),
            ("inert_dropped", 0), ("post_unreachable", 0),
        ])
    payload = {"session_id": "session-1", "agent_id": "agent-2", "tool_name": "exec_command",
               "tool_input": {"cmd": "secret command"}, "tool_response": "secret response"}
    _run(tmp_path, url, json.dumps(payload))
    first, = _invocations(tmp_path)
    assert first["session_id"] == "session-1"
    assert first["agent_id"] == "agent-2"
    assert first["tool_name"] == "exec_command"
    assert first["reason_code"] == first["status"] == "posted"
    assert first["started_at"] <= first["finished_at"]
    assert first["elapsed_ms"] >= 0
    _run(tmp_path, url, "{}")
    assert _invocations(tmp_path)[0] == first
    assert _counts(tmp_path) == {"invoked": 43, "posted": 37, "error": 6,
                                 "inert_dropped": 0, "post_unreachable": 0}
    assert "secret" not in json.dumps(_invocations(tmp_path))


def test_diagnostics_reject_paths_and_arbitrary_text(tmp_path, receiver):
    url, _ = receiver
    secret = "/Users/private/secret"
    result = _run(tmp_path, url, json.dumps({
        "session_id": secret, "agent_id": {"secret": secret}, "tool_name": secret,
    }), "bad event\n" + secret)
    row, = _invocations(tmp_path)
    assert all(row[key] == "" for key in ("session_id", "agent_id", "tool_name", "event"))
    assert secret not in result.stderr + json.dumps(row)


@pytest.mark.parametrize("raw,event,reason,exception", [
    ("{", "Stop", "invalid_payload", "JSONDecodeError"),
    ("[]", "Stop", "invalid_payload", "ValueError"),
    ("{}", None, "invalid_event", "ValueError"),
    ('{"tool_name":"update_plan"}', "PostToolUse", "inert_tool", ""),
])
def test_diagnostic_reason(tmp_path, receiver, raw, event, reason, exception):
    url, _ = receiver
    _run(tmp_path, url, raw, event)
    row, = _invocations(tmp_path)
    assert row["reason_code"] == reason
    assert row["exception_class"] == exception


def test_real_http_timeout_classified(tmp_path):
    received = threading.Event()
    release = threading.Event()

    class Handler(_Quiet):
        def do_POST(self) -> None:  # noqa: N802
            self.rfile.read(int(self.headers["Content-Length"]))
            received.set()
            release.wait(timeout=HANG_GUARD_S)  # no answer before the sender gives up

    with _serving(Handler) as url:
        try:
            _run(tmp_path, url, "{}", keep=("PRIMARY_TIMEOUT",))
        finally:
            release.set()  # the server joins its handlers on close
    assert received.is_set()
    row, = _invocations(tmp_path)
    assert row["status"] == "error"
    assert row["reason_code"] == "post_timeout"
    assert row["elapsed_ms"] >= 1400


@pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="installed Codex adapter requires POSIX")
def test_trickling_primary_response_still_times_out(tmp_path):
    received = threading.Event()
    release = threading.Event()

    class Handler(_Quiet):
        def do_POST(self) -> None:  # noqa: N802
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.end_headers()
            received.set()
            try:
                for _ in range(12):
                    self.wfile.write(b" ")
                    if release.wait(0.2):
                        return
                self.wfile.write(b"{}")
            except OSError:
                pass  # The sender has already closed the connection.

    with _serving(Handler) as url:
        try:
            _run(tmp_path, url, "{}", "PreToolUse", keep=("PRIMARY_TIMEOUT",))
        finally:
            release.set()  # the server joins its handlers on close
    assert received.is_set()
    row, = _invocations(tmp_path)
    assert row["status"] == "error"
    assert row["reason_code"] == "post_timeout"


@pytest.mark.parametrize("status", [422, 500])
def test_real_http_rejection_classified(tmp_path, status):
    class Handler(_Quiet):
        def do_POST(self) -> None:  # noqa: N802
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(status, "private error /Users/private/path")
            self.end_headers()

    with _serving(Handler) as url:
        result = _run(tmp_path, url, "{}")
    row, = _invocations(tmp_path)
    assert row["status"] == "post_unreachable"
    assert _counts(tmp_path)["post_unreachable"] == 1
    assert row["reason_code"] == f"http_{status}"
    assert "private" not in result.stderr + json.dumps(row)


def test_a_counter_write_waits_the_shipped_lock_wait_and_no_longer_than_its_stage(tmp_path, monkeypatch, capsys):
    """The lock wait decides both ways a counter write is lost, so it is checked on what the write
    asks SQLite for, which a starved machine cannot move.

    Too short and calls queued behind one another drop out of the counter: 0.25s went red on a
    public CI runner (v1.13.0) and dropped 98 of 256 calls at 64-way when measured; 0.7s is the
    floor task c008efb5 settled on. Too long and a held lock keeps the sender past the host's 5s:
    the wait fits in a counter stage and never outlasts what is left of it.
    """
    sender = runpy.run_path(str(HOOK), run_name="send_event_codex")["main"].__globals__
    assert 0.7 <= sender["_COUNTER_LOCK_TIMEOUT"] < sender["_COUNTER_BUDGET"]
    monkeypatch.setitem(sender, "_COUNTER_BUDGET", sender["_COUNTER_BUDGET"] * UNHURRIED)
    monkeypatch.setenv("AITEAM_CODEX_STATE_DIR", str(tmp_path))
    connect, asked, waited = sqlite3.connect, [], []

    def asking(database, *, timeout, **options):
        asked.append(timeout)
        return connect(database, timeout=timeout, **options)

    monotonic, deadline = sender["monotonic"], sender["HookDeadline"]
    with closing(connect(tmp_path / "hook-counts.sqlite3")) as holder:
        holder.execute("BEGIN IMMEDIATE")
        monkeypatch.setattr(sqlite3, "connect", asking)
        for call_id, left in (("whole-stage", HANG_GUARD_S), ("end-of-stage", 0.2)):
            started = monotonic()
            sender["_record"]("invoked", call_id, started, "", deadline(started + left))
            waited.append(monotonic() - started)

    assert capsys.readouterr().err.count("counter_write_skipped invoked ") == 2
    assert asked[0] == sender["_COUNTER_LOCK_TIMEOUT"] <= waited[0]
    # A write that finds its stage already over asks nothing; one that asks gets what is left.
    assert all(wait <= 0.2 for wait in asked[1:])
