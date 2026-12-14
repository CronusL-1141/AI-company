"""Compatibility port readers agree on ports from 1 to 65535 and their fallbacks."""

from __future__ import annotations

import os
import sys
from urllib.parse import unquote

import httpx
import pytest
from testlib import use_home
from typer.testing import CliRunner

from aiteam import api_port, runtime
from aiteam import data_dir_migration as mig
from aiteam.cli.commands import external_exec_cmd
from aiteam.database_path import DATABASE_HEADER
from aiteam.mcp import _base
from aiteam.paths import DEFAULT_API_PORT, api_url_for
from aiteam.types import RuntimeStatus

# What is in the port file -> the port it names (None: no usable port).
STATES = {
    "written": ("8123", 8123),
    "highest": ("65535\n", 65535),
    "missing": (None, None),
    "not-a-number": ("not a port\n", None),
    "zero": ("0", None),
    "negative": ("-1", None),
    "too-high": ("65536", None),
    "unreadable": ("<dir>", None),
    "no-data-dir": ("<no data dir>", None),
}


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    use_home(monkeypatch, tmp_path)
    monkeypatch.delenv("AITEAM_DATA_DIR", raising=False)
    monkeypatch.delenv("AITEAM_API_URL", raising=False)
    (tmp_path / ".aiteam").mkdir()
    return tmp_path / ".aiteam"


def _write_state(data_dir, content):
    port_file = data_dir / mig.PORT_FILE_NAME
    if content == "<dir>":
        port_file.mkdir()
    elif content == "<no data dir>":
        data_dir.rmdir()
    elif content is not None:
        port_file.write_text(content, encoding="utf-8")


@pytest.mark.parametrize("state", list(STATES))
def test_every_reader_takes_the_same_port_and_keeps_its_own_fallback(data_dir, state):
    content, port = STATES[state]
    _write_state(data_dir, content)
    assert api_port.read_api_port() == port
    assert api_port.read_api_port(data_dir / mig.PORT_FILE_NAME) == port
    expected_url = api_url_for(port or DEFAULT_API_PORT)
    assert _base._get_api_url() == expected_url


@pytest.mark.skipif(os.name == "nt", reason="external-exec runs Codex as a POSIX child (O_NOFOLLOW ledger, shebang)")
@pytest.mark.parametrize("explicit", [pytest.param(False, id="verified-local"), pytest.param(True, id="fixed-url")])
def test_external_exec_connects_to_the_selected_address(data_dir, tmp_path, monkeypatch, explicit):
    _write_state(data_dir, "8123")
    db_path = str(data_dir / "aiteam.db")
    selected_url = "http://127.0.0.1:9555" if explicit else "http://127.0.0.1:8555"
    if explicit:
        monkeypatch.setenv("AITEAM_API_URL", selected_url)

    def inspect():
        assert not explicit
        return RuntimeStatus(ok=True, state="running", url=selected_url, db_path=db_path)

    monkeypatch.setattr(runtime, "inspect", inspect)
    fake = tmp_path / "fake-codex"
    fake.write_text(f"#!{sys.executable}\n", encoding="utf-8")
    fake.chmod(0o700)
    contacted = []
    original_client = httpx.AsyncClient

    def record(request):
        contacted.append(request)
        return httpx.Response(404)

    def factory(*args, **kwargs):
        return original_client(*args, **kwargs, transport=httpx.MockTransport(record))

    monkeypatch.setattr(external_exec_cmd.httpx, "AsyncClient", factory)
    result = CliRunner().invoke(external_exec_cmd.app, [
        "run", "--executable", str(fake), "--spool-db", str(tmp_path / "spool.sqlite"), "--", "x",
    ])
    assert result.exit_code == 0, result.output
    assert [str(request.url) for request in contacted] == [f"{selected_url}/api/external-execs"] * 2
    for request in contacted:
        assert unquote(request.headers.get(DATABASE_HEADER, "")) == ("" if explicit else db_path)


def test_the_environment_still_wins_over_the_port_file(data_dir, monkeypatch):
    _write_state(data_dir, "8123")
    monkeypatch.setenv("AITEAM_API_URL", "http://127.0.0.1:9555")
    assert _base._get_api_url() == "http://127.0.0.1:9555"
