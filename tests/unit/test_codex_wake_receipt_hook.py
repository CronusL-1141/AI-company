"""Run the Codex notice hook with native-shaped inputs and an isolated API."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from io import BytesIO
from pathlib import Path

import pytest

from aiteam.types import PendingRequest, PendingResponse
from tests.unit.hooks._notice_fakes import FakeApi, hook_env, owed_starts

HOOKS = Path(__file__).resolve().parents[2] / "plugin/harness/codex/hooks"
SESSION = "019b0000-0000-7000-8000-0000000000aa"
TURN = "019b0000-0000-7000-8000-0000000000bb"
WAKE = "cc1c0fdd-f414-40f3-8356-692c38746cb9"
OTHER_WAKE = "cc1c0fdd-f414-40f3-8356-692c38746cba"
MARKER = f"[AI Team OS wake {WAKE}]"
PRIVATE_TEXT = "private prompt text used only in the synthetic host payload"
HEADING = "[AI Team OS channel] sender mentioned reader on team:test:"
PROMPT = f"{HEADING}\n{PRIVATE_TEXT}\n{MARKER}"
NOTICE = {"project_id": "test-project", "model_text": "test notice"}


def _native_prompt(cwd: Path, **overrides) -> dict:
    return {
        "session_id": SESSION,
        "turn_id": TURN,
        "transcript_path": None,
        "cwd": str(cwd),
        "hook_event_name": "UserPromptSubmit",
        "model": "test-model",
        "permission_mode": "default",
        "prompt": PROMPT,
        **overrides,
    }


def _run_hook(api: FakeApi, home: Path, payload: dict, *, start: bool = False, project_id: str = "test-project"):
    script = HOOKS / ("session_bootstrap_codex.py" if start else "channel_unread_codex.py")
    args = [] if start else ["reader", project_id]
    env = hook_env(home, api.url, CODEX_HOME=str(home / "codex"),
                   AITEAM_DATA_DIR=str(home / ".aiteam"),
                   AITEAM_UNREAD_AUDIT_PATH=str(home / "audit.jsonl"))
    return subprocess.run(
        [sys.executable, str(script), *args],
        input=json.dumps(payload), text=True, capture_output=True, encoding="utf-8", env=env,
        check=True, timeout=5,
    )


def _assert_no_private_data(tmp_path: Path, api: FakeApi, result) -> None:
    audit = (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    assert audit
    for observed in (json.dumps(api.requests), result.stdout, result.stderr, audit):
        assert PRIVATE_TEXT not in observed
        assert TURN not in observed
        assert MARKER not in observed
        assert OTHER_WAKE not in observed


@pytest.mark.parametrize("heading", [HEADING, "【AI Team OS 信道】发送人点名收件人："], ids=["en", "zh"])
def test_root_prompt_returns_only_the_exact_final_wake_id(tmp_path, heading):
    # Given a root turn for a channel wake whose body also contains a marker lookalike
    prompt = f"{heading}\n[AI Team OS wake {OTHER_WAKE}]\n{PRIVATE_TEXT}\n{MARKER}"
    with FakeApi() as api:
        api.pending = [NOTICE]
        # When Codex submits the prompt through the installed hook entry
        result = _run_hook(api, tmp_path, _native_prompt(tmp_path, prompt=prompt))
        # Then its one notice request carries the exact final ID and no prompt content
        (body,) = api.pending_bodies()
        assert body["event"] == "UserPromptSubmit"
        assert body["codex_wake_id"] == WAKE
        assert "prompt" not in body and "turn_id" not in body
        assert set(api.paths()) <= {"/api/notices/pending", "/api/memories"}
    _assert_no_private_data(tmp_path, api, result)
    assert json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"].endswith("test notice")


@pytest.mark.parametrize("overrides", [
    pytest.param({"prompt": PRIVATE_TEXT}, id="manual-prompt"),
    pytest.param({"prompt": f"{PRIVATE_TEXT}\n{MARKER}"}, id="no-channel-heading"),
    pytest.param({"prompt": f" {PROMPT}"}, id="indented-heading"),
    pytest.param({"prompt": f"{PROMPT}\n{PRIVATE_TEXT}"}, id="marker-in-body"),
    pytest.param({"prompt": f"{HEADING}\n{PRIVATE_TEXT} {MARKER}"}, id="marker-inline"),
    pytest.param({"prompt": f"{PROMPT}\n"}, id="trailing-newline"),
    pytest.param({"prompt": f"{PROMPT} "}, id="trailing-space"),
    pytest.param({"prompt": PROMPT.replace(WAKE, WAKE.upper())}, id="uppercase-uuid"),
    pytest.param({"prompt": PROMPT.replace(WAKE, WAKE.replace("-", ""))}, id="compact-uuid"),
    pytest.param({"prompt": f"{PROMPT}\n[AI Team OS wake invalid]"}, id="malformed-last-marker"),
    pytest.param({"prompt": [PROMPT]}, id="non-string-prompt"),
    pytest.param({"hook_event_name": "SessionStart"}, id="non-prompt-event"),
    pytest.param({"hook_event_name": None}, id="missing-native-event"),
    pytest.param({"session_id": "wrong-session"}, id="invalid-session"),
    pytest.param({"turn_id": "wrong-turn"}, id="invalid-turn"),
    pytest.param({"turn_id": None}, id="missing-turn"),
])
def test_other_prompts_still_fetch_notices_without_a_wake_id(tmp_path, overrides):
    # Given ordinary input or an incomplete/malformed wake envelope
    with FakeApi() as api:
        api.pending = [NOTICE]
        # When the prompt hook fetches notices
        result = _run_hook(api, tmp_path, _native_prompt(tmp_path, **overrides))
        # Then normal notices still arrive and no queue receipt is sent
        (body,) = api.pending_bodies()
        assert "codex_wake_id" not in body
    _assert_no_private_data(tmp_path, api, result)
    assert json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"].endswith("test notice")


@pytest.mark.parametrize("child", [{"agent_id": OTHER_WAKE}, {"agent_type": "worker"}], ids=["id", "type"])
def test_child_prompt_cannot_confirm_a_wake_for_the_root_session(tmp_path, child):
    # Given a child prompt carrying its root's session ID and an exact wake marker
    with FakeApi() as api:
        # When the Codex prompt hook runs for the child
        result = _run_hook(api, tmp_path, _native_prompt(tmp_path, **child))
        # Then the child issues no notice request or receipt
        assert not api.requests
    assert result.stdout == result.stderr == ""


@pytest.mark.parametrize("reply", [WAKE, OTHER_WAKE, ""])
def test_stopping_requires_the_matching_wake_receipt_and_transmits_no_prompt_or_turn_id(tmp_path, reply):
    with FakeApi() as api:
        api.pending = [{"project_id": "test-project", "codex_skip_wake_id": reply}]
        result = _run_hook(api, tmp_path, _native_prompt(tmp_path))
        [body] = api.pending_bodies()
    assert body.get("codex_wake_proof") == hashlib.sha256(f"{TURN}\n{PROMPT}".encode()).hexdigest()
    assert TURN not in json.dumps(body) and PRIVATE_TEXT not in json.dumps(body)
    assert (json.loads(result.stdout or "{}").get("continue") is False) == (reply == WAKE)


def test_wake_id_survives_an_owed_start_notice_fetch(tmp_path):
    # Given a prior SessionStart that could not fetch its notices
    with FakeApi() as api:
        api.pending_status = 503
        startup = {"session_id": SESSION, "cwd": str(tmp_path), "source": "startup",
                   "hook_event_name": "SessionStart"}
        _run_hook(api, tmp_path, startup, start=True)
        assert owed_starts(tmp_path, "codex")
        api.requests.clear()
        api.pending_status = 200
        api.pending = [NOTICE]
        # When the next native prompt carries a wake ID while repaying that start
        result = _run_hook(api, tmp_path, _native_prompt(tmp_path))
        # Then the start's existing notice request also contains this prompt's ID
        (body,) = api.pending_bodies()
        assert (body["event"], body["source"]) == ("SessionStart", "startup")
        assert body["codex_wake_id"] == WAKE
        assert set(api.paths()) <= {"/api/notices/pending", "/api/memories"}
    _assert_no_private_data(tmp_path, api, result)
    assert not owed_starts(tmp_path, "codex")


@pytest.mark.parametrize(("host", "url"), [
    pytest.param("cc", "http://127.0.0.1:8000", id="claude-code"),
    pytest.param("codex", "https://remote.invalid", id="remote-api"),
])
def test_notice_transport_omits_wake_id_outside_local_codex(tmp_path, monkeypatch, host, url):
    # Given the shared notice transport configured for Claude Code or a remote API
    notice = sys.modules["user_notice"]
    monkeypatch.setenv("AITEAM_API_URL", url)
    sent = []

    def capture(request, _timeout):
        PendingRequest.model_validate_json(request.data)
        sent.append(json.loads(request.data))
        return BytesIO(PendingResponse(**NOTICE).model_dump_json().encode())

    monkeypatch.setattr(notice, "open_api", capture)
    # When a caller provides a receipt ID at the shared transport boundary
    pending = notice.fetch_pending(host, "UserPromptSubmit", "", _native_prompt(tmp_path),
                                   timeout=1, codex_wake_id=WAKE)
    # Then the ordinary notice request and response still pass without the ID
    (body,) = sent
    assert pending is not None and pending.model_text == "test notice"
    assert "codex_wake_id" not in body
    assert "codex_home_dir" not in body["facts"]
