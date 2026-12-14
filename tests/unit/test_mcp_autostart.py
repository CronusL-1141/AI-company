"""The stdio startup adapter carries the shared runtime decision to the session."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from aiteam import runtime
from aiteam.mcp import _autostart
from aiteam.types import RuntimeStatus


@pytest.fixture
def ensure(monkeypatch):
    start = Mock()
    monkeypatch.setattr(runtime, "ensure", start)
    monkeypatch.setattr(_autostart, "_record_event", Mock())
    monkeypatch.setattr(_autostart, "_debug_log", Mock())
    monkeypatch.delenv("AITEAM_API_URL", raising=False)
    return start


@pytest.mark.parametrize("started", [False, True], ids=["reuse", "started"])
def test_stdio_uses_one_decision_with_a_15_second_budget(ensure, monkeypatch, tmp_path, started):
    monkeypatch.setattr(_autostart, "_DEFAULT_PORT", 53215)
    ensure.return_value = RuntimeStatus(
        ok=True, state="running", url="http://127.0.0.1:53215", db_path=str(tmp_path / "aiteam.db"),
        pid=31415, started=started,
    )
    startup = _autostart._ensure_api_running()
    ensure.assert_called_once_with(capability="api", timeout=15, default_port=53215)
    assert startup.status == ensure.return_value
    assert not startup.held


@pytest.mark.parametrize("reason", ["api_not_answering", "ownership_unknown", "port_occupied", "contract_mismatch"])
def test_stdio_holds_requests_on_a_shared_runtime_conflict(ensure, reason):
    ensure.return_value = RuntimeStatus(
        ok=False, state="conflict", reason=reason, message="本机服务暂时不可用", port=53215, pid=31415,
    )
    startup = _autostart._ensure_api_running()
    assert startup.held and startup.held_message == "本机服务暂时不可用"
    assert startup.status == ensure.return_value and startup.reason == reason
    journal_reason = "port_held_by_other_program" if reason == "port_occupied" else reason
    _autostart._record_event.assert_called_with(
        "api.autostart.skipped", reason=journal_reason, target_pid=31415, port=53215,
    )


def test_explicit_address_skips_local_startup(ensure, monkeypatch):
    monkeypatch.setenv("AITEAM_API_URL", "https://api.example.invalid")
    startup = _autostart._ensure_api_running()
    ensure.assert_not_called()
    assert startup.reason == "manual_api_url"
    assert startup.status is None and not startup.held
