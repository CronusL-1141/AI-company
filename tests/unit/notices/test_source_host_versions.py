"""E15 follows the actual source hook and the registered MCP package."""

from __future__ import annotations

import os
import sys
from datetime import timedelta
from pathlib import Path

import pytest

from aiteam import paths
from aiteam.api import contract
from aiteam.clock import utc_now
from aiteam.hooks import hook_versions
from aiteam.services.notices import ledger
from aiteam.types import ContractWindow

from .conftest import api_client, write_json
from .test_host_contract_api import _core, _e15_rows, _plugin, _register, _start, contract_detector_only  # noqa: F401


@pytest.fixture(autouse=True)
def later_contract_window(monkeypatch):
    # A later service can require client generation 2 while still speaking 3.
    monkeypatch.setattr(contract, "CONTRACT_WINDOW", ContractWindow(current=3, oldest_client=2))


def _source_chain(config: Path, baseline: Path, content: bytes) -> Path:
    config.mkdir(parents=True, exist_ok=True)
    chain = paths.cc_main_chain_dir()
    entry = "session_bootstrap.py"
    release = hook_versions.Release("1.2.3", {entry: b"", "hook_core.py": content}, (entry,))
    plan = hook_versions.plan(config, chain, release, installed_by="source")
    hook_versions.apply(plan, owner={"installed_by": "source", "baseline": str(baseline), "version": "1.2.3"})
    _register(config / "settings.json", f'python3 "{chain / entry}"')
    return chain


def _source_mcp(checkout: Path, generation: int, *, registration: Path | None = None, **environment) -> None:
    code = checkout / "src/aiteam"
    (code / "mcp").mkdir(parents=True)
    (code / "hooks").mkdir()
    (code / "__init__.py").write_text('__version__ = "1.2.3"\n')
    (code / "mcp/server.py").touch()
    (code / "hooks/hook_core.py").write_bytes(_core(generation))
    (checkout / "pyproject.toml").write_text('[project]\nname = "ai-team-os"\nversion = "1.2.3"\n')
    (checkout / "install.py").touch()
    write_json(registration or paths.cc_global_config(), {"mcpServers": {"ai-team-os": {
        "command": sys.executable, "args": ["-m", "aiteam.mcp.server"],
        "env": {"PYTHONPATH": str(code.parent), **environment},
    }}})


async def test_registered_source_copy_uses_source_repair_even_when_the_plugin_is_newer(isolated_home, tmp_path):
    config = isolated_home / ".claude"
    baseline = tmp_path / "source-checkout"
    baseline.mkdir()
    # Neither the upgraded checkout nor an enabled plugin replaces the active source hook.
    (baseline / "src/aiteam/hooks").mkdir(parents=True)
    (baseline / "src/aiteam/hooks/hook_core.py").write_bytes(_core(3))
    _plugin(config, tmp_path / "plugin", "9.0.0", 3)
    _source_chain(config, baseline, _core(1))
    db = f"sqlite+aiosqlite:///{tmp_path / 'contract.db'}"
    async with api_client(db) as (client, _):
        pending = await _start(client, "cc", "s1")
        assert pending["user_text"] == (
            '[AI Team OS] This session uses OS interface 1. The local service requires 2 or later. '
            'Tell Claude "update OS"'
        )
        assert "python3 install.py --update" in pending["model_text"]
        assert len(pending["delivery_ids"]) == 1
    async with api_client(db) as (client, _):
        [stored] = await _e15_rows(client)
        assert stored["variant"] == "client_cc_source"
        _source_chain(config, baseline, _core(2))
        assert (await _start(client, "cc", "s2"))["delivery_ids"] == []
        assert await _e15_rows(client) == []


@pytest.mark.parametrize("damaged", [
    b"# This build does not declare an interface\n",
    b"API_CONTRACT = True\n",
    b"API_CONTRACT = int(1)\n",
    b"API_CONTRACT = 1\nAPI_CONTRACT = 3\n",
    b"API_CONTRACT = (\n",
], ids=["undeclared", "boolean", "nonliteral", "ambiguous", "malformed"])
async def test_unknown_source_keeps_history_without_a_warning(isolated_home, tmp_path, damaged, monkeypatch):
    config = isolated_home / ".claude"
    baseline = tmp_path / "source-checkout"
    _source_chain(config, baseline, _core(4))
    db = f"sqlite+aiosqlite:///{tmp_path / 'contract.db'}"
    async with api_client(db) as (client, _):
        assert len((await _start(client, "cc", "s1"))["delivery_ids"]) == 1
        [stored] = await _e15_rows(client)
    # Losing the current evidence does not declare recovery, even after another API process reads the row.
    _source_chain(config, baseline, damaged)
    after_cooldown = utc_now() + timedelta(hours=25)
    monkeypatch.setattr(ledger, "utc_now", lambda: after_cooldown)
    async with api_client(db) as (client, _):
        assert (await _start(client, "cc", "s2"))["user_text"] == ""
        [existing] = await _e15_rows(client)
        assert existing["key"] == stored["key"]


@pytest.mark.skipif(os.name == "nt", reason="uses the source stdio test registration's Python layout")
async def test_compatible_source_hook_reports_an_incompatible_mcp_package(isolated_home, tmp_path):
    config = isolated_home / ".claude"
    baseline = tmp_path / "source-checkout"
    _source_chain(config, baseline, _core(2))
    _source_mcp(baseline, 1)
    db = f"sqlite+aiosqlite:///{tmp_path / 'contract.db'}"
    async with api_client(db) as (client, _):
        pending = await _start(client, "cc", "s1", headers={contract.CONTRACT_HEADER: "2"})
        assert len(pending["delivery_ids"]) == 1
        assert "uses OS interface 1" in pending["user_text"]
        assert "python3 install.py --update" in pending["model_text"]
        [stored] = await _e15_rows(client)
        assert stored["variant"] == "client_cc_source"


async def test_a_known_mismatch_is_delivered_while_an_unverified_older_notice_stays(isolated_home, tmp_path):
    config = isolated_home / ".claude"
    baseline = tmp_path / "source-checkout"
    _source_chain(config, baseline, _core(2))
    _source_mcp(baseline, 1)
    db = f"sqlite+aiosqlite:///{tmp_path / 'contract.db'}"
    async with api_client(db) as (client, _):
        await _start(client, "cc", "s1")
        [stored] = await _e15_rows(client)
    (baseline / "src/aiteam/hooks/hook_core.py").unlink()
    _source_chain(config, baseline, _core(4))
    async with api_client(db) as (client, _):
        pending = await _start(client, "cc", "s2")
        assert "needs OS service interface 4" in pending["user_text"]
        assert len(pending["delivery_ids"]) == 1
        assert {row["variant"] for row in await _e15_rows(client)} == {stored["variant"], "service"}


async def test_project_mcp_registrations_with_same_name_keep_separate_notices(tmp_path, monkeypatch):
    first, second = tmp_path / "first", tmp_path / "second"
    _source_mcp(first, 1, registration=first / ".mcp.json")
    _source_mcp(second, 2, registration=second / ".mcp.json")
    db = f"sqlite+aiosqlite:///{tmp_path / 'contract.db'}"
    async with api_client(db) as (client, _):
        pending = await _start(client, "cc", "first", cwd=first)
        assert "OS interface 1" in pending["user_text"] and len(pending["delivery_ids"]) == 1
        [row] = await _e15_rows(client)
        assert row["folder"] == str(first.resolve())
    now = utc_now() + timedelta(hours=25)
    monkeypatch.setattr(ledger, "utc_now", lambda: now)
    async with api_client(db) as (client, _):
        assert (await _start(client, "cc", "second", cwd=second))["user_text"] == ""
        [still_open] = await _e15_rows(client)
        assert still_open["key"] == row["key"]
