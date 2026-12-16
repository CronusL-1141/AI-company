"""Explicit restarts after replacing the entire installed source tree in place."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from contextlib import asynccontextmanager, closing
from pathlib import Path

import api_stand_in
import httpx
import pytest

import aiteam
from aiteam.paths import API_CONTRACT

from .service_machine import Machine, StdioMCP, autostart, http, other_install, wait_until
from .service_machine import machine as machine  # noqa: F401 - pytest fixture
from .test_mcp_http_sharing import _call, _connect

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")

VERSION = aiteam.__version__
HEALTH_MODULE = Path("aiteam/api/routes/health.py")
ENTRANCES = ("cli", "http-mcp", "stdio-mcp")


def _install(directory: Path, version: str, contract: int, marker: str) -> Path:
    source = other_install(directory, version)
    core = source / "aiteam/hooks/hook_core.py"
    original = f"\nAPI_CONTRACT = {API_CONTRACT}\n"
    code = core.read_text(encoding="utf-8")
    assert code.count(original) == 1
    core.write_text(code.replace(original, f"\nAPI_CONTRACT = {contract}\n"), encoding="utf-8")
    health = source / HEALTH_MODULE
    code = health.read_text(encoding="utf-8")
    anchor = '    body: dict = {\n'
    assert code.count(anchor) == 1
    health.write_text(code.replace(anchor, anchor + f'        "test_source": [{marker!r}, __file__],\n'),
                      encoding="utf-8")
    return source


def _replace_source(source: Path, version: str, contract: int) -> None:
    staging = _install(source.parent.with_name("staged"), version, contract, "replacement")
    (source / "aiteam").rename(staging / "original-aiteam")
    (staging / "aiteam").rename(source / "aiteam")


def _assert_health(machine: Machine, source: Path, health: dict, version: str, contract: int, marker: str) -> None:
    assert health["test_source"] == [marker, str(source / HEALTH_MODULE)], health
    assert health["version"] == version and health["contract"]["current"] == contract, health
    assert health["provider"]["code_root"] == str(source), health
    assert health["db_path"] == str(machine.database), health
    assert machine.listeners() == machine.api_processes() == {health["pid"]}


def _start_original(machine: Machine) -> tuple[Path, dict]:
    source = _install(machine.root / "installation", VERSION, API_CONTRACT, "original")
    started = autostart(machine, "tmp-original", source=source)
    assert started.returncode == 0, started.stderr
    health = machine.wait_answering()
    _assert_health(machine, source, health, VERSION, API_CONTRACT, "original")
    return source, health


def _cli_restart(machine: Machine, source: Path, *, force: bool = False) -> dict:
    args = ["service", "restart", "--json"]
    if force:
        args.append("--force")
    result = subprocess.run([sys.executable, "-m", "aiteam", *args], cwd=machine.root,
                            env=machine.env("tmp-cli", pythonpath=source),
                            capture_output=True, text=True, timeout=90)
    assert result.stdout, result.stderr
    reply = json.loads(result.stdout)
    assert result.returncode == (0 if reply["ok"] else 1), (result.stderr, reply)
    return reply


@asynccontextmanager
async def _restart_client(machine: Machine, source: Path, entrance: str):
    if entrance == "http-mcp":
        async with httpx.AsyncClient(base_url=machine.url, trust_env=False, timeout=30) as client:
            await _connect(client, machine.root)
            yield client
    elif entrance == "stdio-mcp":
        with closing(StdioMCP(machine, "tmp-old-stdio", source=source)) as client:
            client.initialize()
            yield client
            assert client.process.poll() is None
    else:
        yield None


async def _request_restart(machine: Machine, source: Path, client: httpx.AsyncClient | StdioMCP | None) -> dict:
    if isinstance(client, httpx.AsyncClient):
        response = (await _call(client, 2, "os_restart_api"))["result"]
        assert "structuredContent" in response, response
        return response["structuredContent"]
    if isinstance(client, StdioMCP):
        return client.answer("os_restart_api", {})
    return _cli_restart(machine, source)


def _replacement_health(machine: Machine, original_pid: int) -> dict:
    def answered_by_replacement():
        health = api_stand_in.health(machine.port)
        return health if health and health["pid"] != original_pid else None

    return wait_until(answered_by_replacement, 35, f"API to replace pid {original_pid}")


@pytest.mark.asyncio
@pytest.mark.parametrize("entrance", ENTRANCES)
@pytest.mark.parametrize(("version", "contract"), [
    pytest.param(VERSION, API_CONTRACT + 1, id="contract-only"),
    pytest.param(f"{VERSION}.post1", API_CONTRACT + 1, id="version-and-contract"),
    pytest.param(VERSION, API_CONTRACT, id="source-only"),
])
async def test_explicit_restart_loads_new_source_at_same_path(machine, entrance, version, contract):
    source, original = _start_original(machine)
    project_id = machine.register_project()
    async with _restart_client(machine, source, entrance) as client:
        _replace_source(source, version, contract)
        assert machine.wait_answering()["pid"] == original["pid"]
        reply = await _request_restart(machine, source, client)
        if entrance == "cli":
            assert reply["ok"] is True, reply
        elif entrance == "stdio-mcp":
            assert reply["success"] is True and reply["old_pid"] == original["pid"], reply
        else:
            assert reply["success"] is None and reply["status"] == "accepted", reply
            assert reply["old_pid"] == original["pid"] and "new_pid" not in reply, reply

        replacement = _replacement_health(machine, original["pid"])
        _assert_health(machine, source, replacement, version, contract, "replacement")
        if entrance == "cli":
            assert reply["pid"] == replacement["pid"], reply
        elif entrance == "stdio-mcp":
            assert reply["new_pid"] == replacement["pid"], reply
    status, project = http(machine.port, f"/api/projects/{project_id}")
    assert status == 200 and project["data"]["id"] == project_id, project


@pytest.mark.asyncio
@pytest.mark.parametrize("entrance", ENTRANCES)
async def test_contract_change_preserves_busy_protection(machine, entrance):
    source, original = _start_original(machine)
    machine.register_project()
    member = machine.seed_busy_member()
    async with _restart_client(machine, source, entrance) as client:
        _replace_source(source, VERSION, API_CONTRACT + 1)
        refused = await _request_restart(machine, source, client)
        if entrance == "cli":
            assert refused["ok"] is False and refused["reason"] == "busy_agents", refused
        else:
            assert refused["success"] is False and refused["error"] == "busy_agents", refused
        current = machine.wait_answering()
        assert current["pid"] == original["pid"], current
        _assert_health(machine, source, current, VERSION, API_CONTRACT, "original")
        assert machine.member(member) == ("busy", "T-at-work")
        assert not machine.events("api.shutdown.requested") and not machine.events("api.termination.requested")

    if entrance == "cli":
        forced = _cli_restart(machine, source, force=True)
        assert forced["ok"] is True, forced
        replacement = _replacement_health(machine, original["pid"])
        _assert_health(machine, source, replacement, VERSION, API_CONTRACT + 1, "replacement")
        assert forced["pid"] == replacement["pid"], forced
        assert machine.member(member) == ("busy", "T-at-work")
