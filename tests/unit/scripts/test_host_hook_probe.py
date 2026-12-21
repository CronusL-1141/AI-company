"""The host hook probe kit (scripts/host_hook_probe): recorder, capture, registrations,
replay and check, driven with constructed payloads. The windows themselves are the
user's to run; these tests make sure what the windows produce is recorded and read
right. Recorders bind port 0; everything is written under tmp_path.
"""

from __future__ import annotations

import http.client
import importlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

KIT = Path(__file__).resolve().parents[3] / "scripts" / "host_hook_probe"


@pytest.fixture()
def kit(monkeypatch):
    """The kit's modules, imported the way the scripts import each other (from their folder)."""
    monkeypatch.syspath_prepend(str(KIT))
    return {
        name: importlib.import_module(name)
        for name in ("probe_wire", "probe_recorder", "probe_scaffold", "probe_replay", "probe_check")
    }


@pytest.fixture()
def recorder(kit, tmp_path):
    """A recorder logging where the probe root <tmp_path>/root keeps its log."""
    from aiteam.paths import API_HOST

    (tmp_path / "root" / "logs").mkdir(parents=True)
    log = tmp_path / "root" / "logs" / "recorder.jsonl"
    server = kit["probe_recorder"].Recorder(0, log, host=API_HOST, slow_seconds=0.2)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


def post(server, path: str, body: bytes, headers: dict[str, str] | None = None):
    connection = http.client.HTTPConnection(server.server_address[0], server.port, timeout=5)
    try:
        connection.request("POST", path, body=body, headers={"Content-Type": "application/json", **(headers or {})})
        response = connection.getresponse()
        return response.status, response.read().decode(), dict(response.getheaders())
    finally:
        connection.close()


def pre_tool_use(command: str, **extra) -> dict:
    return {
        "session_id": "s-1",
        "transcript_path": None,
        "cwd": "/nowhere",
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "tool_use_id": f"t-{command}",
        **extra,
    }


# -- recorder ------------------------------------------------------------------------------


def test_the_recorder_keeps_the_bytes_and_answers_by_marker(kit, recorder):
    raw = json.dumps(pre_tool_use("echo probe-deny"), indent=1).encode()  # formatting is part of the bytes
    status, body, _headers = post(recorder, "/hook/cc-http", raw)
    (record,) = kit["probe_wire"].read_jsonl(recorder.log)
    assert record["body_raw"].encode() == raw
    assert record["channel"] == "cc-http" and not record["via_proxy"]
    decision = json.loads(body)["hookSpecificOutput"]
    assert status == 200 and decision["permissionDecision"] == "deny"
    assert decision["permissionDecisionReason"].startswith("PROBE-DENY[cc-http PreToolUse ")


def test_the_mcp_marker_is_not_read_as_the_http_one(recorder):
    status, body, _headers = post(recorder, "/hook/cc-http", json.dumps(pre_tool_use("echo probe-mcpdeny")).encode())
    assert (status, json.loads(body)) == (200, {})


@pytest.mark.parametrize(
    ("path", "command", "status"),
    [
        ("/hook/cc-narrow", "echo hi", 200),  # the narrow registration always denies
        ("/hook/cc-http", "echo probe-error500", 500),
        ("/force/error500/hook/replay-http", "echo hi", 500),
    ],
)
def test_answers_by_channel_and_forced_mode(recorder, path, command, status):
    got, body, _headers = post(recorder, path, json.dumps(pre_tool_use(command)).encode())
    assert got == status
    if path.endswith("cc-narrow"):
        assert "PROBE-DENY[cc-narrow" in body


def test_a_dropped_connection_gets_no_answer(recorder):
    with pytest.raises((http.client.RemoteDisconnected, ConnectionError)):
        post(recorder, "/hook/cc-http", json.dumps(pre_tool_use("echo probe-drop")).encode())


def mcp(server, message: dict, session: str | None = None):
    headers = {"Accept": "application/json, text/event-stream"}
    if session:
        headers["Mcp-Session-Id"] = session
    return post(server, "/mcp", json.dumps(message).encode(), headers)


def test_the_mcp_tool_answers_hook_output_and_a_restart_forgets_sessions(kit, recorder, tmp_path):
    from aiteam.paths import API_HOST

    status, _body, headers = mcp(
        recorder, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}
    )
    session = next(value for name, value in headers.items() if name.lower() == "mcp-session-id")
    assert status == 200 and mcp(recorder, {"jsonrpc": "2.0", "method": "notifications/initialized"}, session)[0] == 202
    _status, body, _headers = mcp(recorder, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, session)
    assert "record_hook" in {tool["name"] for tool in json.loads(body)["result"]["tools"]}
    call = {
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {
            "name": "record_hook",
            "arguments": {
                "probe_id": "codex-full",
                "hook_event_name": "PreToolUse",
                "tool_input": {"command": "echo probe-mcpdeny"},
            },
        },
    }
    _status, body, _headers = mcp(recorder, call, session)
    (content,) = json.loads(body)["result"]["content"]
    assert (
        "PROBE-DENY[codex-full PreToolUse"
        in json.loads(content["text"])["hookSpecificOutput"]["permissionDecisionReason"]
    )

    restarted = kit["probe_recorder"].Recorder(0, tmp_path / "again.jsonl", host=API_HOST, slow_seconds=0)
    thread = threading.Thread(target=restarted.serve_forever, daemon=True)
    thread.start()
    try:
        assert mcp(restarted, call, session)[0] == 404
    finally:
        restarted.shutdown()
        restarted.server_close()


# -- Codex argument expansion ----------------------------------------------------------------


def test_argument_expansion_follows_codex(kit):
    wire = kit["probe_wire"]
    event = {"tool_input": {"command": "ls", "count": 3}, "transcript_path": None, "turn_id": "t1"}
    expanded = wire.expand_template(
        {
            "whole": "${tool_input}",
            "count": "${tool_input.count}",
            "text": "n=${tool_input.count} ${turn_id}",
            "null": "${transcript_path}",
            "literal": "${}",
            "nested": ["${turn_id}", {"x": "${tool_input.command}"}],
        },
        event,
    )
    assert expanded == {
        "whole": {"command": "ls", "count": 3},
        "count": 3,
        "text": "n=3 t1",
        "null": None,
        "literal": "${}",
        "nested": ["t1", {"x": "ls"}],
    }
    with pytest.raises(wire.TemplateError, match="was not found"):
        wire.expand_template({"gone": "${agent_id}"}, event)


# -- capture and registrations --------------------------------------------------------------


def test_the_capture_hook_writes_stdin_byte_for_byte_and_prints_nothing(kit, tmp_path):
    root = tmp_path / "probe root"  # a space: the registrations quote their command lines
    kit["probe_scaffold"].install_bin(root)
    command = kit["probe_scaffold"].capture_command(root, "cc-cmd", "PreToolUse")
    raw = json.dumps(pre_tool_use("echo é"), ensure_ascii=False)
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "HTTPS_PROXY": "http://user:secret@proxy.example:3128",
        "NO_PROXY": "localhost",
        "PROBE_TAG": "main",
    }
    done = subprocess.run(command, shell=True, input=raw.encode(), capture_output=True, env=env, check=False)
    assert (done.returncode, done.stdout, done.stderr) == (0, b"", b"")
    (record,) = kit["probe_wire"].read_jsonl(root / "logs" / "capture.jsonl")
    assert record["stdin_raw"] == raw and record["argv"] == ["PreToolUse"]
    assert record["env"] == {
        "HTTPS_PROXY": "http://***@proxy.example:3128",
        "NO_PROXY": "localhost",
        "PROBE_TAG": "main",
    }


def test_cc_registrations_stay_in_the_project_and_cover_each_event(kit, tmp_path):
    from aiteam.paths import api_url_for

    scaffold = kit["probe_scaffold"]
    project = scaffold.setup_cc(tmp_path, 41234)
    settings = json.loads((project / ".claude" / "settings.json").read_text())
    hooks = settings["hooks"]
    for event in scaffold.CC_EVENTS:
        kinds = [hook["type"] for group in hooks[event] for hook in group["hooks"]]
        assert {"command", "http"} <= set(kinds), event
    assert [hook["type"] for hook in hooks["SessionStart"][0]["hooks"]] == ["command"]
    narrow = [hook for group in hooks["PreToolUse"] for hook in group["hooks"] if hook.get("if")]
    assert {hook["if"] for hook in narrow} == {scaffold.NARROW_IF}
    down = next(hook for hook in narrow if hook.get("onFailure") == "block")
    assert not down["url"].startswith(api_url_for(41234))
    assert json.loads((project / ".mcp.json").read_text())["mcpServers"]["probe"]["url"] == api_url_for(41234) + "/mcp"
    port_env = json.loads((project / "optional" / "port-env.json").read_text())
    assert port_env["hooks"]["UserPromptSubmit"][0]["hooks"][0]["url"].endswith(":${PROBE_PORT}/hook/cc-portenv")
    assert {path.relative_to(tmp_path).as_posix() for path in tmp_path.rglob("*") if path.is_file()} == {
        "bin/probe_capture.py",
        "bin/probe_wire.py",
        "cc/.claude/settings.json",
        "cc/.mcp.json",
        "cc/optional/port-env.json",
        "cc/optional/sandbox-closed.json",
        "cc/optional/sandbox-open.json",
    }


def test_codex_registrations_use_a_home_of_their_own_and_keep_its_trust(kit, tmp_path, monkeypatch):
    scaffold, wire = kit["probe_scaffold"], kit["probe_wire"]
    user_home = tmp_path / "user-codex"
    user_home.mkdir()
    (user_home / "config.toml").write_text('model = "model-x"\n')
    before = (user_home / "config.toml").read_bytes()
    monkeypatch.setenv("CODEX_HOME", str(user_home))
    root = tmp_path / "probe"
    _project, home = scaffold.setup_codex(root, 41234, model="model-y")
    config = (home / "config.toml").read_text()
    assert 'model = "model-y"' in config and "[mcp_servers.probe]" in config
    assert sorted(user_home.iterdir()) == [user_home / "config.toml"]  # the user's home is not touched
    assert (user_home / "config.toml").read_bytes() == before

    hooks = json.loads((home / "hooks.json").read_text())["hooks"]
    for event, fields in wire.CODEX_EVENT_FIELDS.items():
        command, safe, full = hooks[event][0]["hooks"]
        assert command["type"] == "command" and safe["type"] == full["type"] == "mcp_tool"
        payload = {field: f"v-{field}" for field in fields}
        assert wire.expand_template(full["input"], payload) == {"probe_id": "codex-full", **payload}
        minimal = {field: "v" for field in safe["input"] if field != "probe_id"}
        wire.expand_template(safe["input"], minimal)  # needs nothing beyond the fields every event has

    (home / "config.toml").write_text(config + '\n[hooks.state."user:Stop:0:0"]\ntrusted_hash = "h"\n')
    scaffold.setup_codex(root, 41234, bump=True)
    assert "hooks.state" in (home / "config.toml").read_text()  # a rerun keeps the trust Codex recorded
    bumped = json.loads((home / "hooks.json").read_text())["hooks"]
    changed = [event for event in hooks if bumped[event] != hooks[event]]
    assert changed == ["Stop"]


# -- replay ----------------------------------------------------------------------------------


@pytest.mark.skipif(shutil.which("curl") is None, reason="curl is not installed")
def test_replay_tells_the_three_ways_apart(kit):
    replay = kit["probe_replay"]
    results = replay.replay(replay.sample_payloads(), ("deny", "error500", "down"), timeout_s=2.0, slow_s=0.5)
    seen = {(payload.host, o.mode, o.way): o for payload, outcomes in results for o in outcomes}
    assert seen[("cc", "deny", "http")].effect == "decision:deny"
    assert seen[("cc", "deny", "curl")].effect == "decision:deny"
    assert seen[("cc", "deny", "process")].effect == "ok-empty"  # the forwarder does not carry decisions
    assert seen[("codex", "deny", "mcp")].effect == "decision:deny"
    assert seen[("cc", "error500", "http")].effect == "nonblocking-error(status 500)"
    assert seen[("cc", "error500", "curl")].effect == "nonblocking-error(exit 22)"
    assert seen[("cc", "down", "http")].effect.startswith("nonblocking-error(connection")
    assert seen[("cc", "down", "curl")].received == "nothing"
    assert seen[("cc", "deny", "http")].received == "same bytes"
    assert seen[("codex", "deny", "mcp")].received == "fields equal"
    assert seen[("codex", "deny", "process")].received.startswith("+")  # the forwarder adds its own fields


# -- check -----------------------------------------------------------------------------------


def run_capture(kit, root: Path, channel: str, payload: dict) -> None:
    command = kit["probe_scaffold"].capture_command(root, channel, payload["hook_event_name"])
    subprocess.run(shlex.split(command), input=json.dumps(payload).encode(), check=True)


def transcript_entry(role: str, block: dict) -> str:
    return json.dumps({"message": {"role": role, "content": [block]}})


def test_check_cc_reads_payloads_responses_and_the_transcript(kit, recorder, tmp_path):
    root = tmp_path / "root"
    kit["probe_scaffold"].install_bin(root)
    transcript = tmp_path / "session.jsonl"
    payloads = [
        pre_tool_use(command, transcript_path=str(transcript))
        for command in ("echo probe-deny", "echo probe-narrow-a && git worktree remove x", "echo probe-narrow-c")
    ]
    answers = []
    for payload in payloads:
        run_capture(kit, root, "cc-cmd", payload)
        answers.append(post(recorder, "/hook/cc-http", json.dumps(payload).encode())[1])
    post(recorder, "/hook/cc-narrow", json.dumps(payloads[1]).encode())
    deny_reason = json.loads(answers[0])["hookSpecificOutput"]["permissionDecisionReason"]
    transcript.write_text(
        "\n".join(
            [
                transcript_entry("assistant", {"type": "tool_use", "id": "u1", "name": "Bash", "input": {}}),
                transcript_entry("user", {"type": "tool_result", "tool_use_id": "u1", "content": deny_reason}),
                transcript_entry("assistant", {"type": "tool_use", "id": "u2", "name": "mcp__probe__slow_block"}),
                transcript_entry(
                    "user",
                    {
                        "type": "tool_result",
                        "tool_use_id": "u2",
                        "is_error": True,
                        "content": 'hook error: failed; blocking because onFailure is "block"',
                    },
                ),
            ]
        )
        + "\n"
    )
    findings = {f.item.split()[0]: f for f in kit["probe_check"].check_cc(root)}
    assert findings["CC-1"].verdict == "通过"
    assert findings["CC-2"].verdict == "通过"
    assert findings["CC-3"].verdict == "未触发"
    assert findings["CC-7"].verdict == "通过", findings["CC-7"].evidence
    assert findings["CC-8"].verdict == "通过"
    assert findings["CC-4"].verdict == "待人工" and "onFailure" in " ".join(findings["CC-4"].evidence)
    assert findings["CC-9"].verdict == "通过"

    # The http handler getting a field the command hook did not get differently fails CC-1.
    post(recorder, "/hook/cc-http", json.dumps({**payloads[2], "tool_input": {"command": "other"}}).encode())
    payload_check = kit["probe_check"].check_cc(root)[0]
    assert payload_check.verdict == "不通过" and "tool_input" in " ".join(payload_check.evidence)


def test_each_stop_of_a_session_pairs_with_its_own_turn(kit):
    # Stop has no tool_use_id, agent_id, prompt or turn_id; prompt_id is what tells the turns apart.
    stops = [
        ("Stop", {"session_id": "s-1", "prompt_id": f"p-{n}", "last_assistant_message": f"turn {n}"})
        for n in (1, 2)
    ]
    finding = kit["probe_check"].compare_payloads("CC-1", stops, list(stops))
    assert finding.verdict == "通过", finding.evidence
    assert "'Stop': 2" in finding.evidence[0]


def test_check_codex_names_the_fields_a_template_cannot_carry(kit, recorder, tmp_path):
    root = tmp_path / "root"
    kit["probe_scaffold"].install_bin(root)
    wire = kit["probe_wire"]
    payload = {
        "session_id": "thr",
        "transcript_path": None,
        "cwd": "/w",
        "hook_event_name": "PreToolUse",
        "model": "m",
        "permission_mode": "default",
        "turn_id": "t",
        "tool_name": "Bash",
        "tool_use_id": "c1",
        "tool_input": {"command": "echo hi"},
        "undocumented": 1,
    }
    run_capture(kit, root, "codex-cmd", payload)
    for probe_id, fields in (
        ("codex-full", wire.CODEX_EVENT_FIELDS["PreToolUse"]),
        ("codex-safe", ("session_id", "hook_event_name", "cwd", "tool_input")),
    ):
        arguments = wire.expand_template(wire.codex_template(probe_id, fields), payload)
        mcp(
            recorder,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "record_hook", "arguments": arguments},
            },
        )
    findings = {f.item.split()[0]: f for f in kit["probe_check"].check_codex(root)}
    assert findings["CX-1"].verdict == "通过"
    assert "['undocumented']" in findings["CX-1"].evidence[-1]
    assert findings["CX-1b"].verdict == "通过"
    assert findings["CX-5"].verdict == "不通过"  # the payload carried no transcript path


def test_the_command_line_sets_up_and_checks_a_root_no_window_has_used(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "recorder.json").write_text(json.dumps({"port": 41234}))
    env = {**os.environ, "PYTHONPATH": str(KIT.parents[1] / "src"), "CODEX_HOME": str(tmp_path / "user-codex")}
    outputs = {}
    for args in (["setup", "cc"], ["setup", "codex"], ["check", "cc"], ["check", "codex"]):
        done = subprocess.run(
            [sys.executable, str(KIT / "probe.py"), *args, "--root", str(root)],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        assert done.returncode == 0, done.stderr
        outputs[" ".join(args)] = done.stdout
    assert "| CC-1 http 载荷与进程型一致 | 未触发 |" in outputs["check cc"]
    assert "| CX-4 授信记录 | 未触发 |" in outputs["check codex"]
