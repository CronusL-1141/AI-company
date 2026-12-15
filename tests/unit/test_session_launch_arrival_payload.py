"""Codex's adapter sends the launch marker as bounded hook metadata."""

from plugin.harness.codex.hooks.codex_observation import enrich_payload, preserve_identity
from plugin.harness.codex.hooks.hook_core import ESSENTIAL_FIELDS, MAX_PAYLOAD_BYTES

MARKER = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
THREAD = "11111111-2222-3333-4444-555555555555"


def test_early_hooks_keep_the_environment_marker(monkeypatch, tmp_path):
    # Given a new Codex process launched with a canonical marker and a large first message.
    monkeypatch.setenv("AITEAM_LAUNCH_ID", MARKER)
    for event in ("SessionStart", "UserPromptSubmit"):
        # When a hook observation is prepared and trimmed for delivery.
        payload = enrich_payload({
            "hook_event_name": event, "session_id": THREAD, "cwd": str(tmp_path),
            "prompt": "x" * (MAX_PAYLOAD_BYTES + 10),
        }, tmp_path / "absent.sqlite")
        delivered = preserve_identity(payload, ESSENTIAL_FIELDS, MAX_PAYLOAD_BYTES)
        # Then the server has the exact marker even when the message was stripped.
        assert delivered["launch_id"] == MARKER
        assert "prompt" not in delivered


def test_noncanonical_or_late_markers_stay_out_of_telemetry(monkeypatch, tmp_path):
    monkeypatch.setenv("AITEAM_LAUNCH_ID", MARKER.upper())
    payload = {"hook_event_name": "SessionStart", "session_id": THREAD, "launch_id": MARKER}
    assert "launch_id" not in enrich_payload(payload, tmp_path / "absent.sqlite")
    monkeypatch.setenv("AITEAM_LAUNCH_ID", MARKER)
    payload["hook_event_name"] = "PreToolUse"
    assert "launch_id" not in enrich_payload(payload, tmp_path / "absent.sqlite")


def test_codex_prompt_adds_metadata_to_the_notice_post_without_the_prompt(monkeypatch, tmp_path):
    import io
    import json
    import sqlite3
    import sys
    from contextlib import closing
    from pathlib import Path
    from unittest.mock import Mock

    from testlib import host_stdin

    from aiteam.types import PendingRequest, PendingResponse
    from plugin.harness.codex.hooks import channel_unread_codex, hook_core, user_notice

    home = tmp_path / "codex-home"
    home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.delenv("CODEX_SQLITE_HOME", raising=False)
    monkeypatch.setenv("AITEAM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AITEAM_API_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("AITEAM_LAUNCH_ID", MARKER)
    monkeypatch.syspath_prepend(str(Path(channel_unread_codex.__file__).parent))
    with closing(sqlite3.connect(home / "state_5.sqlite")) as db:
        db.execute("CREATE TABLE threads (id, rollout_path, source, agent_nickname, agent_role, agent_path, model, "
                   "cli_version)")
        db.execute("INSERT INTO threads VALUES (?,?,?,?,?,?,?,?)",
                   (THREAD, "", '"cli"', "", "", "/root", "", ""))
        db.commit()
    captured = []

    def open_api(request, timeout):
        captured.append((request, timeout, PendingRequest.model_validate_json(request.data)))
        return io.BytesIO(PendingResponse().model_dump_json().encode())

    # Use the installed hook's real path and loopback decisions.
    monkeypatch.setattr(user_notice, "_core", lambda: hook_core)
    monkeypatch.setattr(user_notice, "open_api", open_api)
    legacy = Mock(return_value="")
    monkeypatch.setattr(channel_unread_codex, "_legacy_collect", legacy)
    monkeypatch.setattr(user_notice, "owes_brief", lambda *_, **__: False)
    monkeypatch.setattr(channel_unread_codex, "_user_notice", lambda: user_notice)
    monkeypatch.setattr(channel_unread_codex, "_new_audit", channel_unread_codex._NoAudit)
    payload = {"hook_event_name": "UserPromptSubmit", "session_id": THREAD, "cwd": str(tmp_path),
               "prompt": "private prompt"}
    monkeypatch.setattr(sys, "stdin", host_stdin(json.dumps(payload)))
    monkeypatch.setattr(sys, "argv", ["channel_unread_codex.py", "leader-codex"])
    channel_unread_codex.main()
    # The worker catches request failures. Keep assertions in the test thread.
    legacy.assert_not_called()
    assert len(captured) == 1
    request, timeout, body = captured[0]
    assert request.selector == "/api/notices/pending" and request.get_method() == "POST"
    assert 0 < timeout <= 1
    assert b"private prompt" not in request.data
    assert body.facts.codex_home_dir == str(home)
    observed = body.codex_launch
    assert observed["codex_home_dir"] == str(home)
    assert observed["launch_id"] == MARKER and observed["codex_observation"]["root_session_id"] == THREAD
    assert "private prompt" not in json.dumps(observed)
