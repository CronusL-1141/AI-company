"""The API as its database's only service (aiteam.api.app): how many uvicorn workers it
would run as, and which first requests publish an address. Starting real processes is
in tests/integration/test_shared_service_service_lock.py."""

from __future__ import annotations

import multiprocessing
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from aiteam.api import app as app_module
from aiteam.storage.local_service import publish_address, published_address, service_record_path
from aiteam.sync.routing import call_app

_APP = ["uvicorn", "aiteam.api.app:create_app"]


@pytest.mark.parametrize(("argv", "environment", "child", "workers"), [
    ([*_APP, "--workers", "2"], {}, True, 2),
    ([*_APP, "--workers=3"], {}, True, 3),
    (_APP, {"UVICORN_WORKERS": "2"}, True, 2),
    (_APP, {"WEB_CONCURRENCY": "4"}, True, 4),
    ([*_APP, "--workers", "2"], {"UVICORN_WORKERS": "5", "WEB_CONCURRENCY": "4"}, True, 2),
    (_APP, {"UVICORN_WORKERS": "5", "WEB_CONCURRENCY": "4"}, True, 5),
    (_APP, {"UVICORN_WORKERS": "", "WEB_CONCURRENCY": "4"}, True, 4),
    ([*_APP, "--reload", "--workers", "2"], {}, True, 1),
    (_APP, {"UVICORN_RELOAD": "true", "UVICORN_WORKERS": "2"}, True, 1),
    (_APP, {"UVICORN_RELOAD": "0", "UVICORN_WORKERS": "2"}, True, 2),
    ([*_APP, "--workers", "2"], {}, False, 1),
    (["pytest"], {"WEB_CONCURRENCY": "4", "UVICORN_WORKERS": "2"}, False, 1),
], ids=["flag", "flag-equals", "uvicorn-variable", "web-concurrency", "flag-wins", "uvicorn-variable-wins",
        "empty-variable-unset", "reload-flag", "reload-variable", "reload-variable-off", "not-a-worker",
        "in-process"])
def test_uvicorn_worker_count(monkeypatch, argv, environment, child, workers):
    """uvicorn's precedence: --workers, then UVICORN_WORKERS (its command line reads
    UVICORN_* variables), then WEB_CONCURRENCY; reloading runs one child."""
    monkeypatch.setattr(app_module.sys, "argv", argv)
    for name in ("WEB_CONCURRENCY", "UVICORN_WORKERS", "UVICORN_RELOAD"):
        monkeypatch.delenv(name, raising=False)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(multiprocessing, "parent_process", lambda: object() if child else None)
    assert app_module._uvicorn_workers() == workers


@pytest.mark.parametrize(("server", "expected"), [
    (("127.0.0.1", 8123), "http://127.0.0.1:8123"),
    (("::1", 8123), "http://[::1]:8123"),
    (("127.0.0.1", None), None),
    (("testserver", 80), None),
    (("192.0.2.10", 8123), None),
    (("/tmp/api.sock", None), None),
    (None, None),
], ids=["ipv4", "ipv6", "in-process", "test-client", "not-loopback", "unix-socket", "none"])
def test_only_a_loopback_listener_has_an_address_to_publish(server, expected):
    assert app_module._service_url(server) == expected


def _served(database: Path | None) -> FastAPI:
    """An app serving *database* (its service lock held; None: no lock), behind the
    address publisher as create_app wraps the API."""
    app = FastAPI()
    app.state.service_database = database

    @app.get("/probe")
    async def probe() -> dict:
        return {}

    app.add_middleware(app_module._AddressPublisher)
    return app


async def _get(app: FastAPI, base_url: str) -> None:
    """A request that arrived at *base_url*: its host and port are the scope's server."""
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base_url) as client:
        assert (await client.get("/probe")).status_code == 200


async def test_an_in_process_request_leaves_the_address_to_the_first_loopback_one(tmp_path):
    """An edge node's replays and watchdog go through the app in process (EdgeSync.submit,
    sync.routing.call_app): no listener port. The first loopback request still publishes,
    once."""
    database = tmp_path / "aiteam.db"
    app = _served(database)
    status, _, _ = await call_app(app, "GET", "/probe")
    assert status == 200
    assert published_address(database) is None
    await _get(app, "http://127.0.0.1:8123")
    assert published_address(database) == "http://127.0.0.1:8123"
    service_record_path(database).unlink()
    await _get(app, "http://127.0.0.1:8123")
    assert published_address(database) is None


async def test_a_request_on_another_interface_leaves_the_address_to_the_first_loopback_one(tmp_path):
    """Started with --host 0.0.0.0, the first request may come in on another interface;
    the record of an earlier start does not stay behind for it."""
    database = tmp_path / "aiteam.db"
    publish_address(database, "http://127.0.0.1:8000")
    app = _served(database)
    await _get(app, "http://192.0.2.10:8123")
    assert published_address(database) == "http://127.0.0.1:8000"
    await _get(app, "http://127.0.0.1:8123")
    assert published_address(database) == "http://127.0.0.1:8123"


async def test_nothing_is_published_without_the_service_lock(tmp_path):
    await _get(_served(None), "http://127.0.0.1:8123")
    assert list(tmp_path.iterdir()) == []
