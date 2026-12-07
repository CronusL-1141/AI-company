"""`aiteam up`: loopback unless told every interface, and the names it was told reach the API's boundary."""

from __future__ import annotations

import os

import pytest
import uvicorn
from typer.testing import CliRunner

from aiteam.cli.app import app as cli_app
from aiteam.local_access import ALLOWED_HOSTS_ENV, configured_hosts


@pytest.fixture()
def up(monkeypatch):
    """Run `aiteam up ARGS` with uvicorn.run captured: (result, [(run kwargs, allowed hosts at run)])."""
    monkeypatch.delenv(ALLOWED_HOSTS_ENV, raising=False)
    calls: list[tuple[dict, str | None]] = []
    monkeypatch.setattr(uvicorn, "run", lambda *args, **kwargs: calls.append(
        (kwargs, os.environ.get(ALLOWED_HOSTS_ENV))))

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
