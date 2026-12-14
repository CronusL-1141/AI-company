"""Publish the bound listener without waiting for the first HTTP client."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
from contextlib import contextmanager

import httpx
import pytest

from aiteam.api.app import create_app
from aiteam.api_port import read_api_port
from aiteam.paths import API_HOST, api_port_file, api_url_for
from aiteam.runtime import identity, registry
from aiteam.storage.local_service import hold_service_lock


@pytest.fixture
def isolated_receipts(tmp_path, monkeypatch):
    monkeypatch.setenv("AITEAM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AITEAM_RUNTIME_MANAGER", "on_demand")
    monkeypatch.setattr(identity, "pid_record_path", lambda: tmp_path / "aiteam-api.pid")
    return tmp_path / "aiteam.db"


@contextmanager
def _listening(database, monkeypatch):
    with socket.socket() as listener, hold_service_lock(database):
        listener.bind((API_HOST, 0))
        listener.listen()
        port = listener.getsockname()[1]
        url = api_url_for(port)
        monkeypatch.setenv("AITEAM_RUNTIME_URL", url)
        app = create_app()
        app.state.service_database = database
        yield app, port, url


async def test_started_listener_publishes_from_the_serving_process(isolated_receipts, monkeypatch):
    database = isolated_receipts
    with _listening(database, monkeypatch) as (app, port, url):
        assert registry.load(database) is None
        assert not identity.pid_record_path().exists()

        await app.state.publish_runtime_address()

        snapshot = registry.load(database)
        assert snapshot.url == url
        assert snapshot.manager == "on_demand"
        assert snapshot.provider == app.state.runtime_provider
        assert snapshot.pid == os.getpid()
        assert registry.port_owner(api_port_file()) == database.resolve()
        assert read_api_port() == port
        assert identity.read_pid_record()[0] == os.getpid()


async def test_compatibility_files_retry_after_the_main_record_succeeds(isolated_receipts, monkeypatch, caplog):
    database = isolated_receipts
    port_file = api_port_file()
    port_file.mkdir()
    with _listening(database, monkeypatch) as (app, port, url):
        await app.state.publish_runtime_address()
        assert registry.load(database).url == url
        assert not identity.pid_record_path().exists()
        assert "not fully recorded" in caplog.text

        port_file.rmdir()
        await app.state.publish_runtime_address()
        assert read_api_port() == port
        assert identity.read_pid_record()[0] == os.getpid()


async def test_manual_server_fallback_uses_the_listener_instead_of_the_host_header(isolated_receipts, monkeypatch):
    database = isolated_receipts
    with _listening(database, monkeypatch) as (app, port, url):
        @app.get("/probe")
        async def probe():
            return {}

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=url) as client:
            response = await client.get("/probe", headers={"Host": f"{API_HOST}:{port % 65535 + 1}"})
        assert response.status_code == 200
        status = registry.load(database)
        assert status.url == url
        assert status.manager == "external"


async def test_second_database_keeps_the_other_live_services_receipts(isolated_receipts, monkeypatch):
    database = isolated_receipts
    first_db = database.with_name("first.db")
    keeper = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE,
    )
    try:
        with _listening(first_db, monkeypatch) as (first, port, _):
            await first.state.publish_runtime_address()
            identity.write_api_pid(keeper.pid)
            with _listening(database, monkeypatch) as (second, _, url):
                await second.state.publish_runtime_address()
                assert registry.load(database).url == url
                assert registry.port_owner(api_port_file()) == first_db.resolve()
                assert read_api_port() == port
                assert identity.read_pid_record()[0] == keeper.pid
                registry.clear_legacy_pid()
                assert identity.read_pid_record()[0] == keeper.pid
    finally:
        keeper.stdin.close()
        keeper.wait(timeout=10)
