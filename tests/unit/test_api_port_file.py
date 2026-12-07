"""One reader of the API's port file (aiteam.api_port): every package caller agrees.

The autostart writes the port it started the API on to api_port.txt in the OS
data directory. The MCP server, the autostart, external-exec and the data
directory migration read it back through one entry that only accepts a port
from 1 to 65535; each keeps its own fallback (the default port, or none).
"""

from __future__ import annotations

import os
import sys

import httpx
import pytest
from testlib import use_home
from typer.testing import CliRunner

from aiteam import api_port
from aiteam import data_dir_migration as mig
from aiteam.cli.commands import external_exec_cmd
from aiteam.mcp import _autostart, _base
from aiteam.paths import DEFAULT_API_PORT, api_url_for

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
def test_every_reader_takes_the_same_port_and_keeps_its_own_fallback(data_dir, monkeypatch, state):
    content, port = STATES[state]
    _write_state(data_dir, content)
    assert api_port.read_api_port() == port
    assert api_port.read_api_port(data_dir / mig.PORT_FILE_NAME) == port
    expected_url = api_url_for(port or DEFAULT_API_PORT)
    assert _autostart._get_api_port() == (port or DEFAULT_API_PORT)
    assert _base._get_api_url() == expected_url
    assert external_exec_cmd._api_url(None) == expected_url
    # Gate 3 of the migration looks for the API on the file's port, else the default one.
    # Nothing listens and no PID is recorded, so no real port or process is looked at.
    monkeypatch.setattr(mig, "port_open", lambda _port: False)
    stop = mig.stop_api_processes(data_dir, dry_run=True, pid_file=data_dir.parent / "no-api.pid")
    assert stop.port == (port or DEFAULT_API_PORT)


@pytest.mark.skipif(os.name == "nt", reason="external-exec runs Codex as a POSIX child (O_NOFOLLOW ledger, shebang)")
def test_external_exec_connects_to_the_port_in_the_port_file(data_dir, tmp_path, monkeypatch):
    _write_state(data_dir, "8123")
    fake = tmp_path / "fake-codex"
    fake.write_text(f"#!{sys.executable}\n")
    fake.chmod(0o700)
    contacted = []
    original_client = httpx.AsyncClient

    def factory(*args, **kwargs):
        contacted.append(str(kwargs["base_url"]))
        return original_client(*args, **kwargs, transport=httpx.MockTransport(lambda _: httpx.Response(404)))

    monkeypatch.setattr(external_exec_cmd.httpx, "AsyncClient", factory)
    result = CliRunner().invoke(external_exec_cmd.app, [
        "run", "--executable", str(fake), "--spool-db", str(tmp_path / "spool.sqlite"), "--", "x",
    ])
    assert result.exit_code == 0, result.output
    assert contacted == ["http://127.0.0.1:8123"]


def test_the_environment_still_wins_over_the_port_file(data_dir, monkeypatch):
    _write_state(data_dir, "8123")
    monkeypatch.setenv("AITEAM_API_URL", "http://127.0.0.1:9555")
    assert external_exec_cmd._api_url(None) == "http://127.0.0.1:9555"
    assert _base._get_api_url() == "http://127.0.0.1:9555"
