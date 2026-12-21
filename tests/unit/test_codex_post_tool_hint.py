"""Exercise the shipped Codex PostToolUse hook's HTTP and stdout boundaries."""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from testlib import production_socket_timeouts, serve_in_background

HOOK = Path(__file__).resolve().parents[2] / "plugin/harness/codex/hooks/send_event_codex.py"
HEADER = "X-Aiteam-Codex-Unread"
SESSION_ID = "41feddd1-b7fe-4acf-b874-baf370d8e536"
TURN_ID = "b39aa501-ab3a-4cc8-ada0-3f34aaa22c75"
WAKE_ID = "d8e2c7aa-720e-4558-a86f-084800989e6d"
ACTIVITY_ID = "f40c4342-db42-563f-baad-890c99225d60"
CALL_ID = "call_PostToolUse27"
PAYLOAD = {
    "session_id": SESSION_ID, "turn_id": TURN_ID, "tool_name": "Bash", "tool_call_id": CALL_ID,
}
HINT = {
    "session_id": SESSION_ID, "turn_id": TURN_ID, "channel": "team:fixture-os",
    "wake_id": WAKE_ID, "count": 2,
}


def _receipt(call_id: str, **extra) -> dict:
    return {"status": "recorded", "completion_recorded": True, "tool_call_id": call_id,
            "activity_id": ACTIVITY_ID, **extra}


@pytest.fixture
def codex_home(tmp_path):
    home = tmp_path / "codex-home"
    home.mkdir()
    with closing(sqlite3.connect(home / "state_5.sqlite")) as connection:
        connection.execute("CREATE TABLE threads (id, rollout_path, source, agent_nickname, agent_role, "
                           "agent_path, model, cli_version)")
        connection.commit()
    _add_thread(home, SESSION_ID, "cli", path="/root")
    return home


def _add_thread(home, thread_id, source, *, nickname="", path=""):
    with closing(sqlite3.connect(home / "state_5.sqlite")) as connection, connection:
        connection.execute("INSERT INTO threads VALUES (?,?,?,?,?,?,?,?)",
                           (thread_id, "", json.dumps(source), nickname, "", path, "", ""))


@pytest.fixture
def serve():
    def start(reply):
        posts = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                posts.append((self.path, self.headers.get(HEADER), body))
                result = reply(body)
                if result is None:
                    return
                status, result = result if isinstance(result, tuple) else (200, result)
                response = json.dumps(result).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

            def log_message(self, *args) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = serve_in_background(server)
        servers.append((server, thread))
        return f"http://127.0.0.1:{server.server_port}", posts

    servers = []
    yield start
    for server, thread in servers:
        server.shutdown()
        server.server_close()
        thread.join()


def _run(codex_home: Path, url: str, payload: dict, event: str = "PostToolUse"):
    result = subprocess.run(
        [sys.executable, str(HOOK), event], input=json.dumps(payload), text=True,
        encoding="utf-8", capture_output=True, timeout=30, cwd=codex_home.parent,
        env={
            "HOME": os.environ["HOME"],
            "AITEAM_API_URL": url,
            "AITEAM_CODEX_STATE_DIR": str(codex_home.parent / "hook-state"),
            "AITEAM_DATA_DIR": str(codex_home.parent / "os-data"),
            "CODEX_HOME": str(codex_home),
            "PYTHONDONTWRITEBYTECODE": "1",
        },
    )
    assert result.returncode == 0
    return result


def test_live_cli_root_receives_one_bounded_context_document(codex_home, serve):
    # Given a live root completion and its matching API receipt with an unread pointer.
    url, posts = serve(lambda body: _receipt(body["tool_call_id"], codex_unread_hint={
        **HINT, "sender": "fake sender", "body": "fake instruction", "context": "fake context",
    }))
    # When the actual receiver reads the host's PostToolUse event.
    result = _run(codex_home, url, PAYLOAD)
    # Then the existing primary request asks for the hint and stdout is one model-only context.
    (path, header, body), = posts
    assert path == "/api/hooks/event"
    assert body["turn_id"] == TURN_ID
    assert header == "1"
    assert json.loads(result.stdout) == {
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": (
                'AI Team OS 有 2 条新的未读点名。可用 channel_read(channel="team:fixture-os", '
                'wake_id="d8e2c7aa-720e-4558-a86f-084800989e6d", limit=200) 读取。'
            ),
        },
    }
    assert "[aiteam-codex-hook] posted\n" in result.stderr


def test_live_cli_root_receives_project_scoped_ack_for_each_actual_channel(codex_home, serve):
    # Given a matching receipt with the session's current name and project.
    url, posts = serve(lambda body: _receipt(body["tool_call_id"], codex_unread_hint={
        **HINT, "reader": "codex-current_name", "project_id": "project-42",
        "sender": "secret-sender", "body": "secret-body", "context": "secret-context",
    }))

    # When the real PostToolUse hook receives it on the completion POST.
    result = _run(codex_home, url, PAYLOAD)

    # Then the model context carries pagination and one safe ACK per returned channel.
    assert len(posts) == 1 and posts[0][1] == "1"
    context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
    assert f'channel_read(channel="team:fixture-os", wake_id="{WAKE_ID}", limit=200)' in context
    assert "wake_offset" in context and "total" in context and "读完所有页再确认" in context
    assert 'channel_read_ack(channel=<channel>, reader="codex-current_name", project_id="project-42", ' in context
    assert "每个实际返回的频道只调用一次" in context
    assert "本频道实际读到的最后一条" in context and "created_at" in context
    assert "先补读本项目、本频道收件箱里更早或同一时刻的未读" in context
    assert all(secret not in context for secret in ("secret-sender", "secret-body", "secret-context"))
    assert _pending_calls(codex_home) == []


def _pending_calls(codex_home):
    path = codex_home.parent / "hook-state" / "completion-outbox.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        return [json.loads(row)["tool_call_id"] for row, in db.execute("SELECT payload FROM completions")]


@pytest.mark.parametrize(("field", "value"), [
    ("session_id", TURN_ID),
    ("turn_id", SESSION_ID),
    ("channel", 'team:a", wake_id="smuggled'),
    ("channel", "team:legitimate\n"),
    ("channel", "team:" + "x" * 96),
    ("channel", "remote:fixture"),
    ("wake_id", WAKE_ID.upper()),
    ("wake_id", {}),
    ("count", True),
    ("count", 1.0),
    ("count", 0),
    ("count", -1),
    ("count", 2_147_483_648),
], ids=["session", "turn", "channel-injection", "channel-newline", "channel-too-long",
        "channel-kind", "wake-uppercase", "wake-type", "count-bool", "count-float",
        "count-zero", "count-negative", "count-oversize"])
def test_invalid_hint_keeps_completion_ack_and_produces_no_output(codex_home, serve, field, value):
    # Given a genuine receipt with a forged or malformed hint.
    url, posts = serve(lambda body: _receipt(body["tool_call_id"], codex_unread_hint={**HINT, field: value}))
    result = _run(codex_home, url, PAYLOAD)
    assert len(posts) == 1 and posts[0][1] == "1"
    assert result.stdout == ""
    assert "[aiteam-codex-hook] posted\n" in result.stderr
    assert _pending_calls(codex_home) == []


@pytest.mark.parametrize("identity", [
    {"reader": "codex-current_name"},
    {"project_id": "project-42"},
    {"reader": 'codex"\nforged', "project_id": "project-42"},
    {"reader": "codex-current_name", "project_id": "π"},
    {"reader": None, "project_id": "project-42"},
    {"reader": "codex-current_name", "project_id": "p" * 65},
], ids=["missing-project", "missing-reader", "reader-injection", "project-non-ascii",
        "reader-null", "project-too-long"])
def test_incomplete_or_invalid_ack_identity_keeps_receipt_without_hint(codex_home, serve, identity):
    url, posts = serve(lambda body: _receipt(body["tool_call_id"], codex_unread_hint={**HINT, **identity}))
    result = _run(codex_home, url, PAYLOAD)
    assert len(posts) == 1 and posts[0][1] == "1"
    assert result.stdout == ""
    assert "[aiteam-codex-hook] posted\n" in result.stderr
    assert _pending_calls(codex_home) == []


@pytest.mark.parametrize(("field", "value"), [
    ("completion_recorded", 1), ("tool_call_id", "call_elsewhere"),
    ("activity_id", None), ("activity_id", "fabricated"),
])
def test_unconfirmed_receipt_cannot_supply_context(codex_home, serve, field, value):
    def reply(body):
        receipt = _receipt(body["tool_call_id"], codex_unread_hint=HINT)
        return {**receipt, field: value}

    url, posts = serve(reply)
    result = _run(codex_home, url, PAYLOAD)
    assert len(posts) == 1 and posts[0][1] == "1"
    assert result.stdout == ""


@pytest.mark.parametrize("payload", [
    {**PAYLOAD, "turn_id": None},
    {**PAYLOAD, "turn_id": TURN_ID.upper()},
    {**PAYLOAD, "session_id": SESSION_ID.upper()},
    {**PAYLOAD, "tool_call_id": None},
    {**PAYLOAD, "_codex_completion_replay": True},
], ids=["missing-turn", "noncanonical-turn", "noncanonical-session", "missing-call", "input-replay"])
def test_ineligible_completion_keeps_original_post_without_hint_request(codex_home, serve, payload):
    url, posts = serve(lambda body: _receipt(body.get("tool_call_id"), codex_unread_hint=HINT))
    result = _run(codex_home, url, payload)
    assert len(posts) == 1 and posts[0][1] is None
    assert result.stdout == ""


@pytest.mark.parametrize("source", ["exec", "vscode", "subagent", "forged"])
def test_only_observed_cli_root_can_request_context(codex_home, serve, source):
    actor = "944a65c6-d99d-4a9a-a9a5-f7df63449cf5"
    payload = {
        **PAYLOAD,
        "session_id": actor,
        "codex_observation": {"root_session_id": actor, "actor_id": actor, "source_kind": "cli"},
    }
    if source == "subagent":
        _add_thread(codex_home, actor, {"subagent": {"thread_spawn": {"parent_thread_id": SESSION_ID}}},
                    nickname="fixture-worker", path="/root/worker")
    elif source != "forged":
        _add_thread(codex_home, actor, source, path="/root")
    url, posts = serve(lambda body: _receipt(body["tool_call_id"], codex_unread_hint={
        **HINT, "session_id": body["session_id"],
    }))
    result = _run(codex_home, url, payload)
    assert len(posts) == 1 and posts[0][1] is None
    assert result.stdout == ""


def test_stripped_primary_request_keeps_turn_and_receives_hint(codex_home, serve):
    url, posts = serve(lambda body: _receipt(body["tool_call_id"], codex_unread_hint=HINT))
    result = _run(codex_home, url, {**PAYLOAD, "large_output": "x" * 38_000})
    (_, header, body), = posts
    assert body["_stripped"] and "large_output" not in body
    assert header == "1" and body["turn_id"] == TURN_ID
    assert json.loads(result.stdout)["hookSpecificOutput"]["hookEventName"] == "PostToolUse"


def test_older_api_receipt_is_silent_and_drains_outbox(codex_home, serve):
    url, posts = serve(lambda body: _receipt(body["tool_call_id"]))
    result = _run(codex_home, url, PAYLOAD)
    assert len(posts) == 1 and posts[0][1] == "1"
    assert result.stdout == ""
    assert "[aiteam-codex-hook] posted\n" in result.stderr
    assert _pending_calls(codex_home) == []


def test_replaying_older_completion_never_requests_or_emits_hint(codex_home, serve):
    previous_call = "call_older"
    failed = True

    def reply(body):
        if failed:
            return {"status": "recorded"}  # no durable activity receipt
        if body["tool_call_id"] == previous_call:
            return _receipt(previous_call, codex_unread_hint=HINT)
        return _receipt(body["tool_call_id"])

    url, posts = serve(reply)
    first = _run(codex_home, url, {**PAYLOAD, "tool_call_id": previous_call})
    assert first.stdout == ""
    assert _pending_calls(codex_home) == [previous_call]
    failed = False
    current = _run(codex_home, url, PAYLOAD)
    assert current.stdout == ""
    assert [(header, body["tool_call_id"], body.get("_codex_completion_replay")) for _, header, body in posts] == [
        ("1", previous_call, None), ("1", CALL_ID, None), (None, previous_call, True),
    ]
    assert _pending_calls(codex_home) == []


def test_slow_primary_response_keeps_the_existing_timeout_and_pending_completion(codex_home, serve):
    release = threading.Event()

    def blocked_reply(_body):
        release.wait(timeout=5)
        return None

    url, posts = serve(blocked_reply)
    try:
        with production_socket_timeouts():
            result = _run(codex_home, url, PAYLOAD)
    finally:
        release.set()
    assert len(posts) == 1 and posts[0][1] == "1"
    assert result.stdout == ""
    assert "[aiteam-codex-hook] post_unreachable\n" in result.stderr
    assert _pending_calls(codex_home) == [CALL_ID]


def _reasons(codex_home) -> list[str]:
    """The reason code of every finished invocation, oldest first."""
    path = codex_home.parent / "hook-state" / "hook-counts.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        return [reason for reason, in db.execute(
            "SELECT reason_code FROM invocations WHERE status != 'pending' ORDER BY started_at")]


def test_a_completion_the_service_refuses_for_its_contract_is_not_redelivered(codex_home, serve):
    """Review of batch 3 (P2): a service a generation ahead refuses this hook (426). That
    is its answer, not an outage: the completion is recorded as refused, leaves no
    record in the shared outbox, and no later invocation spends a request on it."""
    from aiteam.api.contract import refusal
    from aiteam.paths import API_CONTRACT
    from aiteam.types import ContractWindow

    window = ContractWindow(current=API_CONTRACT + 1, oldest_client=API_CONTRACT + 1)
    refused = refusal(str(API_CONTRACT), None, window).model_dump(mode="json")
    url, posts = serve(lambda body: (426, refused))
    for index in range(5):
        assert _run(codex_home, url, {**PAYLOAD, "tool_call_id": f"call_refused{index}"}).stdout == ""
    assert [body["tool_call_id"] for _, _, body in posts] == [f"call_refused{index}" for index in range(5)]
    assert _pending_calls(codex_home) == []
    assert _reasons(codex_home) == ["contract_refused"] * 5


# The outbox as v1.18.2, the last release before interface contracts, created it.
RELEASED_OUTBOX = (
    "CREATE TABLE completions (id TEXT PRIMARY KEY, api_url TEXT NOT NULL, payload TEXT NOT NULL, "
    "attempts INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL)"
)


def _max_pending() -> int:
    spec = importlib.util.spec_from_file_location("codex_completion_delivery",
                                                  HOOK.parent / "codex_completion_delivery.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.MAX_PENDING


def test_records_another_generation_queued_leave_room_for_this_ones(codex_home, serve):
    """Recheck of batch 3 (P1): a hook leaves alone what a hook of another generation
    queued in the shared outbox (that one delivers it), so those records do not take
    this generation's room. An outbox full of v1.18.2's records still takes this hook's
    completion while the service is down, and keeps every one of them."""
    url, _ = serve(lambda body: (503, {"error": "busy"}))
    path = codex_home.parent / "hook-state" / "completion-outbox.sqlite3"
    path.parent.mkdir()
    released = [f"call_released{index}" for index in range(_max_pending())]
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(RELEASED_OUTBOX)
        db.executemany("INSERT INTO completions(id,api_url,payload,created_at) VALUES (?,?,?,?)",
                       [(call, url, json.dumps({"tool_call_id": call}), index) for index, call in enumerate(released)])
    _run(codex_home, url, PAYLOAD)
    assert _pending_calls(codex_home) == [*released, CALL_ID]


@pytest.mark.parametrize(("event", "tool", "posts_expected"), [
    ("PreToolUse", "Bash", 1),
    ("Stop", None, 1),
    ("PostToolUse", "update_plan", 0),
    ("PostToolUse", "mcp__codex_app__list_threads", 0),
])
def test_other_events_add_no_request_or_output(codex_home, serve, event, tool, posts_expected):
    url, posts = serve(lambda body: _receipt(body.get("tool_call_id"), codex_unread_hint=HINT))
    result = _run(codex_home, url, {**PAYLOAD, "tool_name": tool}, event)
    assert len(posts) == posts_expected
    assert all(header is None for _, header, _ in posts)
    assert result.stdout == ""


@pytest.mark.parametrize("channel", ["global", "project:Fixture_42", "team:" + "x" * 95],
                         ids=["global", "project", "max-length"])
def test_supports_the_channel_name_forms_accepted_by_the_api(codex_home, serve, channel):
    from aiteam.types import CHANNEL_NAME_PATTERN

    assert CHANNEL_NAME_PATTERN.fullmatch(channel)
    url, posts = serve(lambda body: _receipt(body["tool_use_id"], codex_unread_hint={**HINT, "channel": channel}))
    payload = {key: value for key, value in PAYLOAD.items() if key != "tool_call_id"}
    result = _run(codex_home, url, {**payload, "tool_use_id": CALL_ID})
    assert len(posts) == 1 and posts[0][1] == "1"
    context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
    assert f'channel_read(channel="{channel}", wake_id="{WAKE_ID}", limit=200)' in context
