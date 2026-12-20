"""Exercise the real Codex sender process against an isolated HTTP receiver."""

from __future__ import annotations

import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from testlib import serve_in_background

ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / "plugin/harness/codex/hooks/send_event_codex.py"


def _counts(path: Path) -> dict[str, int]:
    with sqlite3.connect(path / "hook-counts.sqlite3") as connection:
        return dict(connection.execute("SELECT state, count FROM counters"))


def _invocations(path: Path) -> list[dict]:
    with sqlite3.connect(path / "hook-counts.sqlite3") as connection:
        connection.row_factory = sqlite3.Row
        return [dict(row) for row in connection.execute("SELECT * FROM invocations")]


@pytest.fixture
def receiver():
    bodies = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            bodies.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{}')

        def log_message(self, *args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = serve_in_background(server)
    try:
        yield f"http://127.0.0.1:{server.server_port}", bodies
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def _env(path: Path, url: str) -> dict[str, str]:
    return {
        **os.environ,
        "AITEAM_CODEX_STATE_DIR": str(path),
        "AITEAM_API_URL": url,
        "CODEX_HOME": str(path / "codex home"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "NO_PROXY": "127.0.0.1,localhost",
    }


def _run(path: Path, url: str, raw: str, event: str | None = "PostToolUse"):
    result = subprocess.run(
        [sys.executable, str(HOOK), *([event] if event is not None else [])],
        input=raw, text=True, capture_output=True, env=_env(path, url), timeout=8,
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


def test_source_observation_is_sampled_before_stdin_wait(tmp_path, receiver):
    import time

    url, bodies = receiver
    process = subprocess.Popen(
        [sys.executable, str(HOOK), "PreToolUse"], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=_env(tmp_path, url),
    )
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                if _counts(tmp_path)["invoked"] == 1:
                    break
            except sqlite3.Error:
                pass
            time.sleep(0.01)
        else:
            pytest.fail("No invocation marker before stdin")
        before_input = datetime.now(UTC)
        stdout, _ = process.communicate(json.dumps({"tool_name": "Bash"}), timeout=5)
        assert process.returncode == 0 and stdout == ""
        body, = bodies
        assert datetime.fromisoformat(body["source_observed_at"]) <= before_input
    finally:
        if process.poll() is None:
            process.terminate()
            process.communicate(timeout=5)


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
    url, bodies = receiver
    path = tmp_path / "hook-counts.sqlite3"
    _run(tmp_path, url, "{}")
    before = _counts(tmp_path)
    with closing(sqlite3.connect(path)) as holder:
        holder.execute("BEGIN IMMEDIATE")
        result = subprocess.run(
            [sys.executable, str(HOOK), event], input='{"tool_name":"Bash"}',
            text=True, capture_output=True, env=_env(tmp_path, url), timeout=5,
        )
        holder.rollback()
    assert result.returncode == 0
    assert result.stdout == ""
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
            [sys.executable, str(HOOK), "PreToolUse"], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=log, text=True, env=_env(tmp_path, url),
        )
        try:
            # Keep stdin open until the sender has skipped the first write.
            wait_until = time.monotonic() + 4
            while "counter_write_skipped invoked busy" not in log_path.read_text():
                if process.poll() is not None or time.monotonic() >= wait_until:
                    pytest.fail(f"hook did not skip the locked counter write: {log_path.read_text()}")
                time.sleep(0.01)
            holder.rollback()
            stdout, _ = process.communicate('{"tool_name":"Bash"}', timeout=5)
            assert process.returncode == 0 and stdout == ""
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=5)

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
            [sys.executable, str(script), "PreToolUse"], input=json.dumps({"tool_name": tool}),
            text=True, capture_output=True, env=_env(tmp_path, url), timeout=5,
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


def test_concurrent_invocations(tmp_path, receiver):
    url, bodies = receiver
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: _run(tmp_path, url, "{}"), range(32)))
    assert not any("counter_write_failed" in r.stderr or "counter_write_skipped" in r.stderr for r in results)
    counts = _counts(tmp_path)
    assert counts["invoked"] == counts["posted"] == len(bodies) == 32
    rows = _invocations(tmp_path)
    assert len({row["call_id"] for row in rows}) == 32
    assert all(row["status"] == "posted" for row in rows)


def test_invoked_committed_before_stdin(tmp_path):
    process = subprocess.Popen(
        [sys.executable, str(HOOK), "Stop"], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env=_env(tmp_path, "http://127.0.0.1:1"),
    )
    try:
        # Acquiring the transaction after the invocation marker may race the
        # commit, so wait on the counter with a bounded monotonic deadline.
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                counts = _counts(tmp_path)
                if counts.get("invoked") == 1:
                    break
            except sqlite3.Error:
                pass
            time.sleep(0.01)
        else:
            pytest.fail("invocation was not persisted before reading stdin")
        assert sum(counts.values()) == 1
    finally:
        process.kill()
        process.communicate(timeout=5)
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

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            self.rfile.read(int(self.headers["Content-Length"]))
            received.set()
            release.wait(timeout=5)

        def log_message(self, *args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = serve_in_background(server)
    try:
        _run(tmp_path, f"http://127.0.0.1:{server.server_port}", "{}")
        assert received.is_set()
        row, = _invocations(tmp_path)
        assert row["status"] == "error"
        assert row["reason_code"] == "post_timeout"
        assert row["elapsed_ms"] >= 1400
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="installed Codex adapter requires POSIX")
def test_trickling_primary_response_still_times_out(tmp_path):
    received = threading.Event()
    release = threading.Event()

    class Handler(BaseHTTPRequestHandler):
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

        def log_message(self, *args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = serve_in_background(server)
    try:
        _run(tmp_path, f"http://127.0.0.1:{server.server_port}", "{}", "PreToolUse")
        assert received.is_set()
        row, = _invocations(tmp_path)
        assert row["status"] == "error"
        assert row["reason_code"] == "post_timeout"
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize("status", [422, 500])
def test_real_http_rejection_classified(tmp_path, status):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(status, "private error /Users/private/path")
            self.end_headers()

        def log_message(self, *args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = serve_in_background(server)
    try:
        result = _run(tmp_path, f"http://127.0.0.1:{server.server_port}", "{}")
        row, = _invocations(tmp_path)
        assert row["status"] == "post_unreachable"
        assert _counts(tmp_path)["post_unreachable"] == 1
        assert row["reason_code"] == f"http_{status}"
        assert "private" not in result.stderr + json.dumps(row)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_counter_lock_wait_survives_heavy_contention(tmp_path, receiver):
    """高并发下一次账都不能丢。

    计数用 BEGIN IMMEDIATE 抢写锁，在预算内等不到就记 counter_write_skipped（busy）
    继续投递，末笔再补记；首末两笔都抢不到，那一次调用的账就没了。锁等待多长决定了这里
    的成败，而它在本机与在争 CPU 的 CI runner 上表现完全不同：v1.13.0 就是因为原值
    0.25s 在公开仓 runner 上红了一次（私有仓同一个 commit 是绿的）。

    上面的 test_concurrent_invocations 用 8 路并发，在开发机上永远跑得过，抓不到这条。
    这里把并发拉到 48 路，实测足以让 0.25s 稳定翻车（64 路时 256 次丢 98 次）。

    首笔被跳过、末笔补记的调用，账是全的，不算丢：v1.19.0 候选在 4 核的公开仓 runner 上
    96 次里有 2 到 4 次就是这样（stderr 依次是 invoked、counter_write_skipped invoked busy、
    posted），当时的断言把它们算成了没写进计数器。丢账看末笔：末笔写失败或被跳过，或者
    库里的计数与调用行对不上。
    """
    url, bodies = receiver
    total = 96
    with ThreadPoolExecutor(max_workers=48) as pool:
        results = list(pool.map(lambda _: _run(tmp_path, url, "{}"), range(total)))

    lost = [r.stderr for r in results if _lost_counter_writes(r.stderr)]
    assert not lost, f"{len(lost)}/{total} 次调用的账没记全：{lost[:3]}"
    counts = _counts(tmp_path)
    assert counts["invoked"] == total
    assert sum(counts.values()) - counts["invoked"] == total  # every call's terminal state, once
    rows = _invocations(tmp_path)
    assert len({row["call_id"] for row in rows}) == total
    assert all(row["status"] != "pending" for row in rows)


def _lost_counter_writes(stderr: str) -> list[str]:
    """The counter writes a call reports lost: a failed one, or a skipped one other than the first
    (the terminal write records a skipped first one)."""
    return [line for line in stderr.splitlines() if "counter_write_failed" in line
            or ("counter_write_skipped" in line and "counter_write_skipped invoked " not in line)]
