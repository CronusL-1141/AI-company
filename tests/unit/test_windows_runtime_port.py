"""Windows may retry a closed loopback connection longer than the entire probe."""

import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from aiteam.runtime import identity, inspection, listeners, restart
from aiteam.types import RuntimeStatus

PORT = 49233


@pytest.fixture
def windows(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(inspection.socket, "create_connection", Mock(side_effect=TimeoutError))
    monkeypatch.setattr(inspection.local_service, "service_running", lambda db: False)
    monkeypatch.setattr(restart, "service_running", lambda db: False)
    monkeypatch.setattr(inspection, "answer", lambda *args, **kwargs: None)
    return RuntimeStatus(ok=True, state="stopped", url=f"http://127.0.0.1:{PORT}",
                         port=PORT, db_path=str(tmp_path / "test.db"))


def test_windows_verified_empty_allows_both_start_and_release(windows, monkeypatch, tmp_path):
    lookup = Mock(return_value=set())
    monkeypatch.setattr(identity, "listener_pids", lookup)
    assert inspection.probe(windows, "api", 1).state == "stopped"
    assert restart.release_error(tmp_path / "test.db", windows, time.monotonic() + 1) is None
    inspection.socket.create_connection.assert_not_called()
    assert all(0 < call.kwargs["timeout"] <= 0.25 for call in lookup.call_args_list)


def test_windows_unverified_never_means_free(windows, monkeypatch):
    lookup = Mock(side_effect=identity.UnverifiedListenersError(PORT, "access denied"))
    monkeypatch.setattr(identity, "listener_pids", lookup)
    assert inspection.listening("127.0.0.1", PORT, 1) is None
    assert inspection.probe(windows, "api", 1).reason == "ownership_unknown"
    inspection.socket.create_connection.assert_not_called()


@pytest.mark.parametrize("ip", ["0.0.0.0", "::", "::1", "127.0.0.2", "::ffff:127.0.0.1"])
def test_windows_local_listener_blocks_even_without_http(windows, monkeypatch, ip):
    row = SimpleNamespace(pid=97, laddr=SimpleNamespace(ip=ip, port=PORT), status="LISTEN")
    monkeypatch.setattr(listeners.psutil, "net_connections", lambda kind: [row])
    monkeypatch.setattr(identity, "classify_api_process", lambda pid: (identity.NOT_OURS, None))
    assert inspection.listening("127.0.0.1", PORT, 1) is True
    assert inspection.probe(windows, "api", 1).reason == "port_occupied"


def test_windows_cannot_replace_failed_system_lookup_with_lsof(windows, monkeypatch):
    monkeypatch.setattr(listeners, "psutil", None)
    monkeypatch.setattr(listeners, "_lsof_listener_pids", lambda *args: set())
    assert inspection.probe(windows, "api", 1).reason == "ownership_unknown"


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_timeout_and_empty_process_list_are_inconclusive_elsewhere(windows, monkeypatch, platform):
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(identity, "listener_pids", lambda port, timeout: set())
    assert inspection.probe(windows, "api", 1).reason == "ownership_unknown"
