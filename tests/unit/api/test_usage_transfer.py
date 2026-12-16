"""本机用量文件通过已注册的 HTTP 路由下载与上传。"""

from __future__ import annotations

import asyncio
import gzip
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import pytest

import aiteam
from aiteam.api import app as app_module
from aiteam.api import debug_log, deps
from aiteam.api.routes import usage_transfer as transfer_routes
from aiteam.database_path import sqlite_url
from aiteam.services.usage_archive import write_archive
from aiteam.storage.engine_pool import engine_pool
from aiteam.storage.repository import StorageRepository
from aiteam.types import PricingUsageTransferRow


@pytest.fixture
async def usage_app(monkeypatch, tmp_path):
    monkeypatch.setattr(app_module, "_get_mcp_http_app", lambda: None)
    monkeypatch.setattr(debug_log, "setup_debug_log", lambda: None)
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    with TemporaryDirectory(dir=tmp_path) as directory:
        database = Path(directory) / "用量 data #&%.sqlite"
        repo = StorageRepository(db_url=sqlite_url(database))
        app = app_module.create_app()
        app.dependency_overrides[deps.get_repository] = lambda: repo
        yield app, database


@pytest.fixture
async def usage_client(usage_app):
    app, database = usage_app
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1",
    ) as client:
        yield client, database


async def test_export_downloads_the_cli_file_and_cleans_it_up(usage_client, monkeypatch):
    client, database = usage_client
    temporary_files = []
    spawn = asyncio.create_subprocess_exec

    async def child(*args, **kwargs):
        assert args[:5] == (sys.executable, "-X", "utf8", "-P", "-m")
        assert args[5:10] == ("aiteam", "usage", "export", "--db", str(database))
        assert args[10] == "--output"
        assert args[12:] == ("--json",)
        assert Path(kwargs["env"]["PYTHONPATH"].split(os.pathsep)[0]) == Path(aiteam.__file__).parents[1]
        temporary_files.append(Path(args[11]))
        return await spawn(sys.executable, "-X", "utf8", "-c", r"""
import gzip
import json
import pathlib
import sys

path = pathlib.Path(sys.argv[1])
path.write_bytes(gzip.compress(b'{"format":"aiteam-usage"}\n'))
print(json.dumps({"filename": "aiteam-usage-laptop-2026-12-16.jsonl.gz", "path": str(path), "requests": 0}))
""", str(temporary_files[-1]), **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", child)
    response = await client.get("/api/usage/export")

    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/gzip"
    assert response.headers["content-disposition"] == 'attachment; filename="aiteam-usage-laptop-2026-12-16.jsonl.gz"'
    assert gzip.decompress(response.content) == b'{"format":"aiteam-usage"}\n'
    assert len(temporary_files) == 1 and not temporary_files[0].parent.exists()


async def test_raw_upload_streams_to_disk_before_eof_without_a_content_type(usage_client, monkeypatch, tmp_path):
    client, database = usage_client
    spool = tmp_path / "spool"
    spool.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(spool))
    chunk = b"a" * (1024 * 1024)
    spawn = asyncio.create_subprocess_exec
    wrote_before_eof = False

    async def content():
        nonlocal wrote_before_eof
        yield chunk
        files = [file for file in spool.rglob("*") if file.is_file()]
        wrote_before_eof = len(files) == 1 and files[0].read_bytes() == chunk
        yield chunk
        yield b"b"

    async def child(*args, **kwargs):
        assert args[5:8] == ("aiteam", "usage", "import")
        assert args[9:] == ("--db", str(database), "--json")
        source = Path(args[8])
        assert source.read_bytes() == chunk * 2 + b"b"
        return await spawn(sys.executable, "-c", """
from aiteam.types import UsageImportResult
result = UsageImportResult(computer_id="b" * 64, name="测试电脑", added_requests=7, existing_requests=4)
print(result.model_dump_json())
""", **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", child)
    response = await client.post("/api/usage/imports", content=content())

    assert response.status_code == 200, response.text
    assert response.json()["data"] == {
        "computer_id": "b" * 64, "name": "测试电脑", "added_requests": 7, "existing_requests": 4,
    }
    assert wrote_before_eof
    assert not list(spool.iterdir())


async def test_disconnected_upload_reaps_the_child_and_cleans_its_file(usage_app, monkeypatch):
    app, _ = usage_app
    spawn = asyncio.create_subprocess_exec
    child_started = asyncio.Event()
    children = []

    async def child(*args, **kwargs):
        source = Path(args[8])
        process = await spawn(
            sys.executable, "-c", "import threading\nthreading.Event().wait()", **kwargs,
        )
        children.append((process, source))
        child_started.set()
        return process

    async def call_with_disconnect(scope, receive, send):
        delivered = False

        async def receive_then_disconnect():
            nonlocal delivered
            if delivered:
                await child_started.wait()
                return {"type": "http.disconnect"}
            packet = await receive()
            delivered = not packet.get("more_body")
            return packet

        await app(scope, receive_then_disconnect, send)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", child)
    transport = httpx.ASGITransport(app=call_with_disconnect, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        async with asyncio.timeout(5):
            await client.post("/api/usage/imports", content=b"usage")

    assert len(children) == 1
    process, source = children[0]
    assert process.returncode is not None
    assert not source.parent.exists()


@pytest.mark.parametrize("declared_size", [True, False], ids=["content-length", "chunked"])
async def test_oversized_upload_stops_reading_and_never_starts_the_cli(
    usage_client, monkeypatch, tmp_path, declared_size,
):
    client, _ = usage_client
    spool = tmp_path / "spool"
    spool.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(spool))
    consumed_chunks = 0

    async def content():
        nonlocal consumed_chunks
        consumed_chunks += 1
        yield b"1234"
        consumed_chunks += 1
        yield b"5"
        pytest.fail("oversized request continued consuming chunks")

    async def no_child(*_args, **_kwargs):
        pytest.fail("oversized request started the CLI")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", no_child)
    if declared_size:
        headers = {"Content-Length": str(256 * 1024 * 1024 + 1)}
    else:
        headers = {}
        monkeypatch.setattr(transfer_routes, "_UPLOAD_LIMIT", 4)

    response = await client.post("/api/usage/imports", headers=headers, content=content())

    assert response.status_code == 413, response.text
    assert response.json()["detail"]["code"] == "too_large"
    assert consumed_chunks == (0 if declared_size else 2)
    assert not list(spool.iterdir())


@pytest.mark.parametrize(("headers", "status"), [
    ({"Host": "foreign.invalid"}, 400),
    ({"Origin": "https://foreign.invalid"}, 403),
], ids=["host", "origin"])
async def test_raw_upload_is_checked_by_the_local_boundary(usage_client, monkeypatch, headers, status):
    client, _ = usage_client

    async def no_child(*_args, **_kwargs):
        pytest.fail("request from outside the local boundary started the CLI")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", no_child)
    response = await client.post("/api/usage/imports", headers=headers, content=b"usage")

    assert response.status_code == status


async def test_unexpected_cli_failure_does_not_expose_stderr_and_cleans_the_upload(usage_client, monkeypatch):
    client, _ = usage_client
    spawn = asyncio.create_subprocess_exec
    sources = []

    async def child(*args, **kwargs):
        source = Path(args[8])
        assert source.read_bytes() == b"usage"
        sources.append(source)
        return await spawn(sys.executable, "-c", "raise RuntimeError('internal subprocess details')", **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", child)
    response = await client.post("/api/usage/imports", content=b"usage")

    assert response.status_code == 500, response.text
    assert response.json()["detail"] == {"code": "operation_failed", "message": "用量文件操作未完成。"}
    assert len(sources) == 1 and not sources[0].parent.exists()


@pytest.fixture
async def initialized_usage_client(usage_client):
    client, database = usage_client
    url = sqlite_url(database)
    await StorageRepository(db_url=url).init_db()
    try:
        yield client, database
    finally:
        await engine_pool.get_engine(url).dispose()


async def test_import_list_starts_empty_and_has_a_bounded_page(initialized_usage_client):
    client, _ = initialized_usage_client
    response = await client.get("/api/usage/imports", params={"limit": 1, "offset": 0})

    assert response.status_code == 200, response.text
    assert response.json() == {"success": True, "data": [], "total": 0, "message": ""}
    assert (await client.get("/api/usage/imports", params={"limit": 1001})).status_code == 422
    assert (await client.get("/api/usage/imports", params={"offset": -1})).status_code == 422


async def test_rename_reports_when_the_computer_has_no_import(initialized_usage_client):
    client, _ = initialized_usage_client
    response = await client.patch(f"/api/usage/imports/{'d' * 64}", json={"name": "书房"})

    assert response.status_code == 404
    assert response.json()["detail"] == {"code": "not_found", "message": "未找到这台电脑的导入记录。"}


async def test_removal_reports_when_the_computer_has_no_import(initialized_usage_client):
    client, _ = initialized_usage_client
    response = await client.delete(f"/api/usage/imports/{'d' * 64}")

    assert response.status_code == 404
    assert response.json()["detail"] == {"code": "not_found", "message": "未找到这台电脑的导入记录。"}


async def test_using_the_real_cli_imports_then_renames_maps_and_withdraws_a_computer(initialized_usage_client):
    client, database = initialized_usage_client
    project = await StorageRepository(db_url=sqlite_url(database)).create_project(name="本机项目")
    computer_id = "e" * 64
    archive = database.parent / "remote.jsonl.gz"
    write_archive(
        archive,
        {
            "computer": {"id": computer_id, "name": "书房电脑"},
            "exported_at": "2026-12-15T12:00:00Z",
            "app_version": "1.0.0",
            "projects": [{"id": "remote-project", "name": "远端项目"}],
            "first_catalog": None,
            "pending_requests": 0,
        },
        [PricingUsageTransferRow(
            harness="claude-code", session="test-session", agent=None, bucket=1797332400,
            model="example", tier="standard", input_tokens=10, output_tokens=4,
            cache_creation_tokens=None, cache_read_tokens=0, requests=3, amount_pico_usd=None,
            priced_requests=None, assumed_tier_requests=None, project=0, measured_at="2026-12-15T11:15:00Z",
        )],
    )

    imported = await client.post("/api/usage/imports", content=gzip.decompress(archive.read_bytes()))
    assert imported.status_code == 200, imported.text
    assert imported.json()["data"] == {
        "computer_id": computer_id, "name": "书房电脑", "added_requests": 3, "existing_requests": 0,
    }
    computer = f"/api/usage/imports/{computer_id}"
    items = (await client.get("/api/usage/imports")).json()
    original, = items["data"]
    assert items["total"] == 1 and original["complete"] is True and original["requests"] == 3
    scope = original["projects"][0]["scope_id"]
    assert scope != "remote-project" and len(scope) <= 64
    assert original["projects"] == [{"id": "remote-project", "name": "远端项目", "project_id": None, "scope_id": scope}]

    edited = await client.patch(computer, json={"name": "书房改名", "projects": {"remote-project": project.id}})
    assert edited.status_code == 200, edited.text
    updated, = (await client.get("/api/usage/imports")).json()["data"]
    assert updated == edited.json()["data"] == original | {
        "name": "书房改名",
        "projects": [{"id": "remote-project", "name": "远端项目", "project_id": project.id, "scope_id": project.id}],
    }
    reset = await client.patch(computer, json={"projects": {"remote-project": None}})
    assert reset.status_code == 200, reset.text
    assert (await client.get("/api/usage/imports")).json()["data"][0]["projects"] == original["projects"]

    exported = await client.get("/api/usage/export")
    assert exported.status_code == 200, exported.text
    header, = gzip.decompress(exported.content).splitlines()
    assert json.loads(header)["totals"] == {}

    withdrawn = await client.delete(computer)
    assert withdrawn.status_code == 200, withdrawn.text
    assert withdrawn.json()["data"] == reset.json()["data"]
    assert (await client.get("/api/usage/imports")).json()["data"] == []


async def test_using_the_real_cli_propagates_invalid_archive_reason(initialized_usage_client):
    client, _ = initialized_usage_client
    response = await client.post("/api/usage/imports", content=b'{"format":"another"}\n')

    assert response.status_code == 400, response.text
    assert response.json()["detail"] == {"code": "not_usage", "message": "不是用量文件"}
    assert (await client.get("/api/usage/imports")).json()["data"] == []


async def test_download_counts_missing_session_ids_and_unknown_sources_after_sync(initialized_usage_client):
    client, database = initialized_usage_client
    with sqlite3.connect(database) as connection:
        connection.execute(
            "INSERT INTO usage_time_buckets "
            "(source_id, bucket_epoch, model, service_tier, requests, harness, measured_at, origin_node) "
            "VALUES ('gone', 900, '', '', 17, 'claude-code', '2026-12-15 00:00:00', ''), "
            "('old-node', 900, '', '', 5, 'codex', '2026-12-15 00:00:00', 'edge-old'), "
            "('import', 900, '', '', 8, 'codex', '2026-12-15 00:00:00', 'import:elsewhere')"
        )
    result = await client.get("/api/usage/export")
    assert result.status_code == 200
    assert result.headers["X-Aiteam-Omitted-Requests"] == "22"
    header, = gzip.decompress(result.content).splitlines()
    assert json.loads(header)["omitted_requests"] == 22
    assert json.loads(header)["totals"] == {}
