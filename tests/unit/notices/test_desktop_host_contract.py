"""Desktop compatibility follows the fixed entry's selected hook release."""

from __future__ import annotations

import json
import os
import socket
from pathlib import Path

import pytest

from aiteam import paths
from aiteam.api import contract
from aiteam.desktop import layout
from aiteam.hooks import hook_versions
from aiteam.services.notices.detectors.codex_copies import OBSERVER_DIRNAME, RECEIPT_NAME
from aiteam.services.notices.detectors.codex_trust import trusted_hash
from aiteam.storage import local_service
from aiteam.types import ContractWindow

from .conftest import api_client, write_json
from .test_codex_install_scope import _mirror
from .test_host_contract_api import _core, _e15_rows, _register, _start, contract_detector_only  # noqa: F401


def _attachment(profile: Path, program: Path, host: str, launcher: Path) -> None:
    profile.mkdir()
    chain = profile / "hooks" / ("ai-team-os" if host == "cc" else OBSERVER_DIRNAME)
    script = "session_bootstrap.py" if host == "cc" else "session_bootstrap_codex.py"
    for version, generation in (("9.0.0", 1), ("9.1.0", 2)):
        release = hook_versions.Release(version, {script: b"", "hook_core.py": _core(generation)}, (script,))
        plan = hook_versions.plan(profile, chain, release, installed_by="package")
        hook_versions.apply(plan, owner={"installed_by": "package", "baseline": str(program), "version": version})
        build = program / "versions" / f"build-{generation}" / "build.json"
        write_json(build, {"hook_releases": {host: release.name}})
    entry = chain / script
    prefix = [str(launcher), "hook", host]
    if host == "cc":
        _register(profile / "settings.json", hook_versions.cc_command_line(prefix, entry, []))
    else:
        group, handler = _register(profile / "hooks.json", hook_versions.command_line([*prefix, str(entry)]))
        state_key = f"{profile / 'hooks.json'}:session_start:0:0"
        digest = trusted_hash("SessionStart", group, handler)
        (profile / "config.toml").write_text(
            f"[hooks.state.{json.dumps(state_key)}]\ntrusted_hash = {json.dumps(digest)}\n", encoding="utf-8",
        )
        write_json(chain / RECEIPT_NAME, {
            "schema": 1, "provider": "package", "program_root": str(program), "aiteam_version": "9.1.0",
            "files": [script], "sha256": {script: hook_versions.sha256(hook_versions.stub_bytes())}, "hooks_only": True,
        })


@pytest.mark.parametrize(("host", "mirrored"), [("cc", False), ("codex", False), ("codex", True)],
                         ids=["claude", "codex", "orca"])
async def test_incompatible_desktop_attachment_only_advises_its_own_profile(
    host, mirrored, isolated_home, tmp_path, monkeypatch,
):
    # The desktop launcher selects the older interface despite a compatible chain CURRENT.
    monkeypatch.setattr(contract, "CONTRACT_WINDOW", ContractWindow(current=2, oldest_client=2))
    program = tmp_path / "desktop program"
    attached = isolated_home / ".codex" if mirrored else tmp_path / "attached"
    other = tmp_path / "other"
    launcher = layout.executable(program, "aiteam-host")
    _attachment(attached, program, host, launcher)
    if mirrored:
        account = _mirror(attached)
        (account / "hooks.json").write_bytes((attached / "hooks.json").read_bytes())
        trust = (attached / "config.toml").read_text(encoding="utf-8").replace(str(attached), str(account))
        (account / "config.toml").write_text(trust, encoding="utf-8")
        attached = account
    launcher.touch(mode=0o755)
    _attachment(other, program, host, layout.executable(tmp_path / "other-program", "aiteam-host"))
    (program / "CURRENT").write_text("build-1\n")
    db = f"sqlite+aiosqlite:///{tmp_path / 'contract.db'}"
    async with api_client(db) as (client, _):
        pending = await _start(client, host, "first", attached)
        assert "interface 1" in pending["user_text"]
        assert "Check the desktop app for updates" in pending["user_text"]
        assert "check for updates in the ai team os desktop app" in pending["model_text"].lower()
        restart = {"cc": "Claude Code", "codex": "Codex"}[host]
        if mirrored:
            restart = "the account from Orca"
        assert f"reopen {restart}" in pending["model_text"]
        assert len(pending["delivery_ids"]) == 1
    async with api_client(db) as (client, _):
        [stored] = await _e15_rows(client)
        variant = f"client_{host}_package" + ("_mirror" if mirrored else "")
        assert stored["host"] == host and stored["variant"] == variant
        assert not (await _start(client, host, "other", other))["delivery_ids"]
        assert await _e15_rows(client) == [stored]
        (program / "CURRENT").write_text("build-2\n")
        assert not (await _start(client, host, "updated", attached))["delivery_ids"]
        assert await _e15_rows(client) == []
        [cleared] = await _e15_rows(client, "cleared")
        assert cleared["key"] == stored["key"]


@pytest.mark.parametrize("target", ["this-service", "other-address", "other-database", "edited-registration"])
async def test_desktop_http_helper_checks_the_selected_program_at_its_own_service(tmp_path, monkeypatch, target):
    monkeypatch.setattr(contract, "CONTRACT_WINDOW", ContractWindow(current=2, oldest_client=2))
    program = tmp_path / "desktop program"
    home = tmp_path / "codex"
    launcher = layout.executable(program, "aiteam-host")
    _attachment(home, program, "codex", launcher)
    launcher.touch(mode=0o755)
    (program / "CURRENT").write_text("build-2\n")
    version = program / "versions/build-2"
    python = layout.interpreter(version)
    python.parent.mkdir(parents=True)
    python.touch(mode=0o755)
    site = version / ("python/Lib/site-packages" if os.name == "nt" else "python/lib/python3.12/site-packages")
    core = site / "aiteam/hooks/hook_core.py"
    core.parent.mkdir(parents=True)
    (core.parent.parent / "__init__.py").touch()
    core.write_bytes(_core(1))
    db = tmp_path / "contract.db"
    database = tmp_path / "other.db" if target == "other-database" else db
    write_json(program / "installation.json", {
        "schema": 1, "initialized": False, "database": str(database), "data_dir": str(tmp_path),
        "executable": str(layout.executable(program, "aiteam-app")),
    })
    with socket.socket() as local, socket.socket() as other:
        for bound in (local, other):
            bound.bind((paths.API_HOST, 0))
        local_url, other_url = (paths.api_url_for(bound.getsockname()[1]) for bound in (local, other))
        local_service.publish_address(db, local_url)
        url = other_url if target == "other-address" else local_url
        command = hook_versions.command_line([str(launcher), "http-headers", "--api-url", url])
        receipt_path = home / "hooks" / OBSERVER_DIRNAME / RECEIPT_NAME
        receipt = json.loads(receipt_path.read_bytes())
        receipt.update(hooks_only=False, mcp_installed={"url": url + "/mcp/", "http_headers_helper": command})
        write_json(receipt_path, receipt)
        if target == "edited-registration":
            command = hook_versions.command_line([str(launcher), "http-headers", "--api-url", url + "/"])
        with (home / "config.toml").open("a", encoding="utf-8") as config:
            config.write(f"\n[mcp_servers.ai-team-os]\nurl = {json.dumps(url + '/mcp/')}\n"
                         f"http_headers_helper = {json.dumps(command)}\n")
        async with api_client(f"sqlite+aiosqlite:///{db}") as (client, _):
            pending = await _start(client, "codex", "http-client", home)
            if target == "this-service":
                assert "Check the desktop app for updates" in pending["user_text"]
                assert len(pending["delivery_ids"]) == 1
            else:
                assert pending["user_text"] == "" and not pending["delivery_ids"]
        async with api_client(f"sqlite+aiosqlite:///{db}") as (client, _):
            rows = await _e15_rows(client)
            assert [row["variant"] for row in rows] == (["client_codex_package"] if target == "this-service" else [])
