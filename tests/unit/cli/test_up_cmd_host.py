"""`aiteam up`: loopback unless told every interface, and the names it was told reach the API's boundary."""

from __future__ import annotations

import os

import pytest
from typer.testing import CliRunner

from aiteam.cli.app import app as cli_app
from aiteam.local_access import ALLOWED_HOSTS_ENV, configured_hosts
from aiteam.runtime import process


@pytest.fixture()
def up(monkeypatch):
    """Capture what the CLI hands to the shared foreground launcher."""
    monkeypatch.setenv(ALLOWED_HOSTS_ENV, "")
    monkeypatch.delenv(ALLOWED_HOSTS_ENV)
    monkeypatch.delenv("AITEAM_RUNTIME_MANAGER", raising=False)
    calls: list[tuple[dict, str | None]] = []

    def launch(port, *, on_start, **kwargs):
        calls.append(({"port": port, **kwargs}, os.environ.get(ALLOWED_HOSTS_ENV)))
        on_start("http://127.0.0.1:17382")
        return 0

    monkeypatch.setattr(process, "run_foreground", launch)

    def run(*args: str):
        return CliRunner().invoke(cli_app, ["up", "--no-dashboard", *args]), calls

    return run


def _served(result, calls) -> tuple[str, dict, str | None]:
    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    return result.output, *calls[0]


def test_listens_on_loopback_by_default(up):
    output, kwargs, allowed = _served(*up())
    assert kwargs["host"] == "127.0.0.1"
    assert kwargs["port"] is None
    assert allowed is None
    assert "警告" not in output


def test_every_interface_warns_and_points_at_allow_host(up):
    output, kwargs, allowed = _served(*up("--host", "0.0.0.0"))
    assert kwargs["host"] == "0.0.0.0"
    assert "警告" in output and "--allow-host" in output
    assert allowed is None


@pytest.mark.parametrize("address", [
    pytest.param("192.168.1.5", id="lan-address"),
    pytest.param("::1", id="ipv6-loopback-alone"),
    # asyncio binds the IPv6 wildcard IPv6-only: clients dialing 127.0.0.1 miss it.
    pytest.param("::", id="ipv6-wildcard"),
    pytest.param("localhost", id="name"),
    pytest.param("127.0.0.2", id="other-loopback"),
])
def test_a_single_other_address_is_refused_with_the_reason(up, address):
    result, calls = up("--host", address)
    assert result.exit_code != 0
    assert calls == []
    assert "127.0.0.1" in result.output and "hook" in result.output


def test_allowed_names_reach_the_boundary_and_add_to_a_configured_list(up, monkeypatch):
    monkeypatch.setenv(ALLOWED_HOSTS_ENV, "tunnel.lan")
    output, kwargs, allowed = _served(*up("--host", "0.0.0.0", "--allow-host", "MyBox.lan", "--allow-host", "nas"))
    assert kwargs["host"] == "0.0.0.0"
    assert allowed == "mybox.lan,nas,tunnel.lan"
    assert configured_hosts(allowed) == {"mybox.lan", "nas", "tunnel.lan"}
    assert "mybox.lan,nas,tunnel.lan" in output


def test_reload_preserves_explicit_ephemeral_port_and_prints_bound_address(up):
    output, kwargs, _ = _served(*up("--api-port", "0", "--reload"))
    assert kwargs["port"] == 0
    assert kwargs["reload"] is True
    assert "API地址: http://127.0.0.1:17382" in output


def test_up_returns_the_foreground_process_exit_code(monkeypatch):
    monkeypatch.setattr(process, "run_foreground", lambda *args, **kwargs: 17)
    result = CliRunner().invoke(cli_app, ["up", "--api-port", "17382"])
    assert result.exit_code == 17, result.output
