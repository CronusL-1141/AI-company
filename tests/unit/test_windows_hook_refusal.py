"""Windows hooks fail fast only when the TCP listener tables prove absence."""

import ctypes
import errno
import http.client
import socket
import sys
from types import SimpleNamespace
from urllib.error import URLError

import pytest

from aiteam.hooks import hook_core, hook_delivery, user_notice


def _listener_table(ports, *, ipv6):
    row_size, port_offset = (56, 20) if ipv6 else (24, 8)
    rows = bytearray(row_size * len(ports))
    for index, port in enumerate(ports):
        offset = index * row_size + port_offset
        rows[offset:offset + 2] = port.to_bytes(2, "big")
    return len(ports).to_bytes(4, "little") + rows


@pytest.fixture
def windows(monkeypatch):
    """Exercise the standalone opener with an emulated Win32 listener table."""
    monkeypatch.setattr(hook_core, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(hook_core, "_API_OPENER", None)
    monkeypatch.setattr(hook_core.urllib.request, "getproxies", lambda: {})

    def install(ipv4=(), ipv6=()):
        queries = []

        def get_tcp_table(buffer, size, order, family, table_class, reserved):
            assert not order
            assert table_class == 3
            assert reserved == 0
            queries.append(family)
            ports = ipv6 if family == socket.AF_INET6 else ipv4
            if ports is None:
                return 5  # ERROR_ACCESS_DENIED
            data = _listener_table(ports, ipv6=family == socket.AF_INET6)
            capacity = ctypes.cast(size, ctypes.POINTER(ctypes.c_uint32)).contents
            if not buffer or capacity.value < len(data):
                capacity.value = len(data)
                return 122  # ERROR_INSUFFICIENT_BUFFER
            ctypes.memmove(buffer, data, len(data))
            capacity.value = len(data)
            return 0

        monkeypatch.setattr(
            ctypes, "WinDLL", lambda *_: SimpleNamespace(GetExtendedTcpTable=get_tcp_table),
            raising=False,
        )
        return queries

    return install


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:58433/api/health",
    "http://127.0.0.2:58433/api/health",
    "http://[::ffff:127.0.0.1]:58433/api/health",
    "http://[::1]:58433/api/health",
    "https://localhost/api/health",
])
def test_open_api_refuses_proven_empty_loopback_without_connecting(windows, monkeypatch, url):
    # Given empty IPv4 and IPv6 listener tables
    queries = windows()
    monkeypatch.setattr(
        http.client.HTTPConnection, "connect",
        lambda _connection: pytest.fail("an empty Windows loopback port attempted TCP connect"),
    )

    # When an ordinary hook opens the loopback API within its existing timeout
    with pytest.raises(URLError) as error:
        hook_core.open_api(url, timeout=0.2)

    # Then callers receive the same refusal as a rejected TCP connect
    assert isinstance(error.value.reason, ConnectionRefusedError)
    assert error.value.reason.errno == errno.ECONNREFUSED
    assert set(queries) == {socket.AF_INET, socket.AF_INET6}


@pytest.mark.parametrize(("ipv4", "ipv6"), [
    ((58433,), ()),
    ((), (58433,)),
    ((), None),
    (None, ()),
])
def test_open_api_preserves_transport_when_listener_evidence_is_inconclusive(
    windows, monkeypatch, ipv4, ipv6,
):
    windows(ipv4=ipv4, ipv6=ipv6)
    refused_or_slow = TimeoutError("transport timed out")

    def connect(connection):
        assert 0 < connection.timeout <= 0.2
        raise refused_or_slow

    monkeypatch.setattr(http.client.HTTPConnection, "connect", connect)
    with pytest.raises(URLError) as error:
        hook_core.open_api("http://localhost:58433/api/health", timeout=0.2)
    assert error.value.reason is refused_or_slow


@pytest.mark.parametrize(("platform", "host"), [("win32", "192.0.2.1"), ("darwin", "127.0.0.1")])
def test_open_api_skips_windows_tables_outside_windows_loopback(windows, monkeypatch, platform, host):
    queries = windows()
    monkeypatch.setattr(hook_core, "sys", SimpleNamespace(platform=platform))
    transport_error = TimeoutError("transport timed out")

    def connect(connection):
        assert connection.timeout == 0.2
        raise transport_error

    monkeypatch.setattr(http.client.HTTPConnection, "connect", connect)
    with pytest.raises(URLError) as error:
        hook_core.open_api(f"http://{host}:58433/api/health", timeout=0.2)
    assert error.value.reason is transport_error
    assert not queries


def test_delivery_and_notice_use_refusal_classification(windows, monkeypatch, tmp_path):
    windows()
    url = "http://localhost:58433"
    monkeypatch.setenv("AITEAM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AITEAM_API_URL", url)
    monkeypatch.setattr(user_notice, "_core", lambda: hook_core)
    monkeypatch.setattr(
        http.client.HTTPConnection, "connect",
        lambda _connection: pytest.fail("a hook attempted to connect to an empty Windows port"),
    )

    assert hook_delivery.post_body(b"{}", url, "SessionStart", timeout=0.2) == "refused"
    pending, reason = user_notice.fetch_ledger("cc", "SessionStart", "startup", {}, timeout=0.2)
    assert (pending, reason) == (None, "unreachable")


@pytest.mark.skipif(sys.platform != "win32", reason="requires the Windows IP Helper API")
def test_open_api_refuses_native_windows_empty_port():
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    assert port != 8000
    with pytest.raises(URLError) as error:
        hook_core.open_api(f"http://127.0.0.1:{port}/api/health", timeout=0.25)
    assert isinstance(error.value.reason, ConnectionRefusedError)


@pytest.mark.skipif(sys.platform != "win32", reason="requires the Windows IP Helper API")
@pytest.mark.parametrize(("family", "address"), [(socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")])
def test_open_api_honors_native_windows_listener(monkeypatch, family, address):
    transport_error = TimeoutError("normal transport reached")

    def connect(_connection):
        raise transport_error

    monkeypatch.setattr(http.client.HTTPConnection, "connect", connect)
    with socket.socket(family) as listener:
        listener.bind((address, 0))
        listener.listen()
        port = listener.getsockname()[1]
        assert port != 8000
        with pytest.raises(URLError) as error:
            hook_core.open_api(f"http://localhost:{port}/api/health", timeout=0.25)
    assert error.value.reason is transport_error
