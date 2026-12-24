"""Codex SessionStart preserves model context through the shared notice exit."""

from __future__ import annotations

import importlib.util
import io
import json
import sys
from pathlib import Path

import pytest
from jsonschema import Draft7Validator
from testlib import host_stdin

from aiteam.types import PendingResponse

HOOK = Path(__file__).parents[2] / "plugin/harness/codex/hooks/session_bootstrap_codex.py"
SCHEMA = json.loads((Path(__file__).parent / "hooks/codex_hook_output.schema.json").read_text())


def _module():
    spec = importlib.util.spec_from_file_location("session_bootstrap_codex", HOOK)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _response(notice, **fields):
    value = PendingResponse.model_validate(fields, strict=True)
    return notice.Pending(value.language, value.user_text, value.model_text, value.delivery_ids)


@pytest.fixture
def setup(monkeypatch):
    # The brief's requests are not stubbed: a refused port, never an API the shell points at.
    monkeypatch.setenv("AITEAM_API_URL", "http://127.0.0.1:9")
    module = _module()
    notice = sys.modules["user_notice"]
    monkeypatch.setattr(module, "_get", lambda *args, **kwargs: {"status": "ok"})
    monkeypatch.setattr(module, "_tool_index", lambda payload, language="": "MODEL_TOOL_INDEX")
    monkeypatch.setattr(notice, "resolve_language_local", lambda *args: "en")
    return module, notice


def _run(module, monkeypatch, capsys, **payload):
    monkeypatch.setattr(module.sys, "stdin", host_stdin(json.dumps(payload)))
    module.main()
    captured = capsys.readouterr()
    document = json.loads(captured.out)
    Draft7Validator(SCHEMA).validate(document)
    return document, captured.err


def test_session_start_keeps_both_channels_and_reports_only_after_output(setup, monkeypatch, capsys):
    module, notice = setup
    calls = []
    line = "[AI Team OS] v1.15.0 available"
    note = "Full update instructions from catalog"
    def pending(*args, **kwargs):
        calls.append((args, kwargs))
        return _response(notice, language="en", user_text=line, model_text=note, delivery_ids=["d-1"])
    monkeypatch.setattr(notice, "fetch_pending", pending)
    reported = []
    monkeypatch.setattr(notice._core(), "post_event", lambda event, url, **_: reported.append((event, url)))
    document, error = _run(module, monkeypatch, capsys, source="startup", session_id="s", cwd="/中文项目")
    assert document["systemMessage"] == line
    assert document["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    context = document["hookSpecificOutput"]["additionalContext"]
    assert "API 可达" in context and "MODEL_TOOL_INDEX" in context and note in context
    assert calls[0][0] == (
        "codex", "SessionStart", "startup", {"source": "startup", "session_id": "s", "cwd": "/中文项目"},
    )
    assert calls[0][1] == {"reader": "leader-codex", "timeout": 2.0}
    assert [r["delivery_ids"] for r in notice._tail_records("codex") if r["kind"] == "emitted"] == [["d-1"]]
    [(event, url)] = reported
    assert (event["hook_event_name"], event["session_id"], url) == ("SessionStart", "s", notice.api_url())
    assert not error


@pytest.mark.parametrize("failure", ["unsupported", "error", "timeout"])
def test_unavailable_ledger_preserves_model_index_without_old_release_calls(setup, monkeypatch, capsys, failure):
    module, notice = setup
    monkeypatch.setattr(notice, "fetch_pending", lambda *args, **kwargs: None)
    monkeypatch.setattr(notice, "last_failure", lambda: failure)
    calls = []
    monkeypatch.setattr(module, "_get", lambda path, **kwargs: calls.append(path) or {"status": "ok"})
    document, _ = _run(module, monkeypatch, capsys, source="resume")
    assert set(document) == {"hookSpecificOutput"}
    assert "MODEL_TOOL_INDEX" in document["hookSpecificOutput"]["additionalContext"]
    assert calls == ["/api/health"]


def _offline(module, notice, monkeypatch, calls: list) -> None:
    monkeypatch.setattr(notice, "fetch_pending", lambda *args, **kwargs: calls.append(args) or None)
    monkeypatch.setattr(notice, "last_failure", lambda: "unreachable")
    monkeypatch.setattr(notice.time, "sleep", lambda duration: None)
    monkeypatch.setattr(module, "_get", lambda *args, **kwargs: None)


def _owed(notice, session_id: str):
    """The start this session's record still owes, or None."""
    return notice.current_start("codex", session_id)


@pytest.mark.parametrize(("source", "catalog_id"), [
    ("startup", "api_starting"), ("resume", "api_starting"), ("compact", "api_down"),
])
def test_api_down_retries_and_uses_local_catalog_once(setup, monkeypatch, capsys, source, catalog_id):
    """A start that launched Codex says the service is starting (its MCP server is bringing
    it up); a compaction inside a running Codex says it is down. Both leave the start owed."""
    module, notice = setup
    calls = []
    _offline(module, notice, monkeypatch, calls)
    document, error = _run(module, monkeypatch, capsys, source=source, session_id="offline")
    assert len(calls) == 2
    expected, note = notice.render_local(catalog_id, {}, host="codex", language="en", reliable=source == "startup")
    assert document["systemMessage"] == expected
    assert note in document["hookSpecificOutput"]["additionalContext"]
    assert "api_unreachable" in error
    assert _owed(notice, "offline")["source"] == source
    notice._WROTE_DOCUMENT = False
    repeated, _ = _run(module, monkeypatch, capsys, source=source, session_id="offline")
    assert "systemMessage" not in repeated


def test_start_says_nothing_more_after_the_same_turn_prompt_said_e01(setup, monkeypatch, capsys):
    """Codex runs the start and the first prompt in one turn; a prompt that ran first and
    said the service is down is not contradicted."""
    module, notice = setup
    _offline(module, notice, monkeypatch, [])
    assert notice.claim_local("api_down", {}, host="codex", session_id="turn", cwd="/", event="UserPromptSubmit",
                              key="api_down")
    document, _ = _run(module, monkeypatch, capsys, source="startup", session_id="turn")
    assert "systemMessage" not in document
    assert _owed(notice, "turn") is not None


@pytest.mark.parametrize(("owed", "later", "settled"), [
    ("resume", "startup", True), ("resume", "resume", True), ("startup", "resume", False),
], ids=["resume-then-startup", "resume-then-resume", "startup-then-resume"])
def test_a_start_that_reaches_the_api_settles_an_owed_one_of_no_higher_rank(
        setup, monkeypatch, capsys, owed, later, settled):
    """A startup's notices include a resume's; a resume's do not include a startup's."""
    module, notice = setup
    notice.begin_start("codex", "s", owed)
    monkeypatch.setattr(notice, "fetch_pending", lambda *args, **kwargs: _response(
        notice, language="en", user_text="", model_text="", delivery_ids=[]))
    _run(module, monkeypatch, capsys, source=later, session_id="s")
    assert (_owed(notice, "s") is None) is settled


def test_child_keeps_model_index_without_claiming_leader_notices(setup, monkeypatch, capsys):
    module, notice = setup
    monkeypatch.setattr(notice, "fetch_pending", lambda *args, **kwargs: pytest.fail("child claimed notices"))
    document, _ = _run(module, monkeypatch, capsys, agent_id="child", agent_type="worker")
    assert "MODEL_TOOL_INDEX" in document["hookSpecificOutput"]["additionalContext"]
    assert "systemMessage" not in document


class _Answer(io.BytesIO):
    """An HTTP answer as open_api hands it over (a context manager to read)."""


def test_the_brief_asks_where_the_ledger_asks(setup, monkeypatch, capsys):
    """The start's report, the session's placement and its memories go to notice.api_url(), the ledger's target.

    That target is pinned for tests to a refused port; asked anywhere else (the
    default port), a unit test would reach a real service running on the machine.
    """
    module, notice = setup
    asked = []

    def answer(request, timeout=None):
        url = request.full_url
        asked.append(url)
        found = {"project_id": "p1"} if url.endswith("/api/context/resolve") else {"success": True, "data": []}
        return _Answer(json.dumps(found).encode("utf-8"))

    monkeypatch.delenv("AITEAM_API_URL", raising=False)
    monkeypatch.setattr(notice._core(), "open_api", answer)  # all of them open here
    monkeypatch.setattr(notice, "fetch_pending", lambda *args, **kwargs: None)
    monkeypatch.setattr(notice, "last_failure", lambda: "error")  # no ledger answer: the start locates itself
    _run(module, monkeypatch, capsys, source="startup", session_id="s-where", cwd="/w")
    assert {url.split(notice.api_url(), 1)[-1] for url in asked} == {
        "/api/hooks/event", "/api/context/resolve", "/api/memories"}
    assert all(url.startswith(notice.api_url() + "/") for url in asked), asked


def test_health_probe_accepts_non_ascii_cwd_without_project_header(monkeypatch):
    module = _module()
    monkeypatch.setattr(module, "_api_url", lambda: "http://127.0.0.1:9")
    observed = []
    def open_request(request, timeout=None):
        observed.append(request)
        for value in request.headers.values():
            value.encode("latin-1")
        return io.BytesIO(b'{"status":"ok"}')
    monkeypatch.setattr(module._hook_core(), "open_api", open_request)
    assert "API 可达" in module._context({"cwd": "/tmp/中文项目"})
    assert observed[0].headers == {}
