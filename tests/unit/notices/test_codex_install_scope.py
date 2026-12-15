"""Which Codex configuration owns a registered launcher and its repair command."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from aiteam import paths
from aiteam.api import contract
from aiteam.hooks import hook_versions
from aiteam.runtime.legacy_entries import find_legacy_entries
from aiteam.services.notices import detectors
from aiteam.services.notices.detectors.codex_copies import RECEIPT_NAME
from aiteam.services.notices.detectors.host_versions import HostVersionsDetector
from aiteam.services.notices.detectors.legacy_entries import LegacyEntriesDetector
from aiteam.storage import local_service
from aiteam.types import ContractWindow
from tests.integration.install_box import archive

from .conftest import api_client, write_json
from .test_host_contract_api import _codex, _e15_rows, _start

pytestmark = pytest.mark.skipif(os.name != "posix", reason="v1.18.2 helper uses a Unix socket")


@pytest.fixture
def original(isolated_home, tmp_path, monkeypatch):
    """Install a real, standalone v1.18.2 helper without starting a service."""
    checkout = archive("v1.18.2", tmp_path / "old source", "src/aiteam", "pyproject.toml",
                       "scripts/codex_runtime.py", "scripts/codex_adapter.py")
    home = isolated_home / ".codex"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setattr(detectors, "REGISTRY", (LegacyEntriesDetector(),))
    with socket.socket() as listener:
        listener.bind((paths.API_HOST, 0))
        url = paths.api_url_for(listener.getsockname()[1])
    (home / "config.toml").write_text(f'[mcp_servers.ai-team-os]\nurl = "{url}/mcp/"\n')
    subprocess.run(
        [sys.executable, str(checkout / "scripts/codex_runtime.py"), "configure",
         "--api-url", url, "--runtime-dir", str(home / "runtime"), "--codex-home", str(home)],
        env={**os.environ, "PYTHONPATH": str(checkout / "src")}, cwd=checkout,
        capture_output=True, check=True, timeout=30,
    )
    return home


def _mirror(home: Path) -> Path:
    account = home.parent / "Library/Application Support/orca/codex-accounts/active/home"
    account.mkdir(parents=True)
    (account / ".orca-managed-home").write_text("active\n")
    (home / "hooks").mkdir(exist_ok=True)
    (account / "hooks").symlink_to(home / "hooks", target_is_directory=True)
    return account


async def test_codex_legacy_notice_follows_the_request_even_after_reopening_the_ledger(original, tmp_path):
    # Given a legacy global registration and a separate, current installation.
    other = tmp_path / "other"
    other.mkdir()
    db = f"sqlite+aiosqlite:///{tmp_path / 'legacy.db'}"
    async with api_client(db) as (client, _):
        assert not (await _start(client, "codex", "thread", other))["delivery_ids"]
        first = await _start(client, "codex", "thread", original)
        assert "1.18.2" in first["user_text"] and str(original) in first["model_text"]
        assert not (await _start(client, "codex", "thread", other, emitted=first["delivery_ids"]))["user_text"]
        assert not (await _start(client, "codex", "thread", original))["user_text"]
    # When the registration is removed, a legacy caller cannot clear another installation's finding.
    (original / "config.toml").unlink()
    async with api_client(db) as (client, repo):
        response = await client.post("/api/notices/pending", json={
            "event": "SessionStart", "source": "startup", "session_id": "thread", "host": "codex",
        })
        assert response.status_code == 200 and not response.json()["delivery_ids"]
        [row], _ = await repo.list_notices(catalog_ids=["legacy_startup_entry"])
        assert row.status.value == "active"
        # Only a new request from the original home can confirm the repair.
        await _start(client, "codex", "thread", original)
        assert (await repo.get_notice(row.key)).status.value == "cleared"


async def test_mirrored_launcher_is_detected_locally_and_repaired_at_its_proven_source(original, tmp_path, monkeypatch):
    # Given a mirror, sharing files alone does not enable a server.
    mirror = _mirror(original)
    monkeypatch.setenv("CODEX_HOME", str(mirror))
    assert not find_legacy_entries()
    config = mirror / "config.toml"
    config.write_bytes((original / "config.toml").read_bytes())
    # When the account actually mirrors the default launch command, target only the backing install.
    [entry] = find_legacy_entries()
    assert entry.location == config
    assert shlex.split(entry.update_command)[-2:] == ["--codex-home", str(original)]
    db = f"sqlite+aiosqlite:///{tmp_path / 'mirror.db'}"
    async with api_client(db) as (client, repo):
        alert = await _start(client, "codex", "mirror", mirror)
        assert "1.18.2" in alert["user_text"] and str(config) in alert["model_text"]
        assert entry.update_command in alert["model_text"]
        [finding], _ = await repo.list_notices(catalog_ids=["legacy_startup_entry"])
        # Losing account ownership evidence cannot prove that an installation was repaired.
        marker = mirror / ".orca-managed-home"
        marker.unlink()
        assert not (await _start(client, "codex", "after", mirror))["user_text"]
        assert (await repo.get_notice(finding.key)).status.value == "active"
        marker.write_text("active\n")
    # Then a different default registration cannot supply proof for a stale mirror.
    (original / "config.toml").write_text("")
    assert not find_legacy_entries()


async def test_alias_to_a_configured_home_preserves_the_helpers_registration(original, tmp_path):
    # Given a launcher's command recorded the user's alias instead of the actual directory.
    alternate = tmp_path / "alias"
    alternate.symlink_to(original, target_is_directory=True)
    config = original / "config.toml"
    config.write_text(config.read_text().replace(str(original / "bin"), str(alternate / "bin")))
    async with api_client(f"sqlite+aiosqlite:///{tmp_path / 'alias.db'}") as (client, repo):
        # When the two spellings take turns, one launcher has one warning and one cooldown.
        first = await _start(client, "codex", "first", alternate)
        assert "1.18.2" in first["user_text"]
        assert not (await _start(client, "codex", "second", original, emitted=first["delivery_ids"]))["user_text"]
        [row], _ = await repo.list_notices(catalog_ids=["legacy_startup_entry"])
        assert row.status.value == "active"


@pytest.mark.parametrize("layout", ["shared", "untrusted", "missing-marker", "copied"])
async def test_orca_hook_requires_the_accounts_trust_and_the_defaults_real_installation(
    isolated_home, tmp_path, monkeypatch, layout,
):
    # Given the account's own manifest and trust settings, with a shared or merely copied observer.
    monkeypatch.setattr(detectors, "REGISTRY", (HostVersionsDetector(),))
    monkeypatch.setattr(contract, "CONTRACT_WINDOW", ContractWindow(current=2, oldest_client=2))
    default = isolated_home / ".codex"
    _codex(default, "1.2.0", 1)
    mirror = _mirror(default)
    (mirror / "hooks.json").write_bytes((default / "hooks.json").read_bytes())
    settings = (default / "config.toml").read_text().replace(str(default), str(mirror))
    if layout == "untrusted":
        settings = ""
    if layout == "missing-marker":
        (mirror / ".orca-managed-home").unlink()
    if layout == "copied":
        (mirror / "hooks").unlink()
        shutil.copytree(default / "hooks", mirror / "hooks")
        # A valid registration and receipt in a copy still do not prove a shared installation.
        _codex(mirror, "1.2.0", 1)
        settings = (mirror / "config.toml").read_text()
    (mirror / "config.toml").write_text(settings)
    # When a mirrored session requests a notice, only its proven source is a repair target.
    async with api_client(f"sqlite+aiosqlite:///{tmp_path / 'observer.db'}") as (client, _):
        alert = await _start(client, "codex", "mirror", mirror)
        if layout == "shared":
            assert "interface 1" in alert["user_text"]
            assert "Orca" in alert["model_text"] and f"--codex-home {paths.CODEX_DEFAULT_HOME}" in alert["model_text"]
            assert str(mirror) not in alert["model_text"]
        else:
            assert not alert["delivery_ids"] and not await _e15_rows(client)


@pytest.mark.parametrize("proof", ["current", "other-command", "other-checkout", "other-account"])
async def test_a_mirrored_http_helper_requires_the_default_installations_receipt(
    original, tmp_path, monkeypatch, proof,
):
    # Given a registered helper whose declared interface is too old for the service.
    monkeypatch.setattr(detectors, "REGISTRY", (HostVersionsDetector(),))
    monkeypatch.setattr(contract, "CONTRACT_WINDOW", ContractWindow(current=2, oldest_client=2))
    config = original / "config.toml"
    settings = config.read_text()
    server = tomllib.loads(settings)["mcp_servers"]["ai-team-os"]
    args = shlex.split(server["http_headers_helper"])
    helper, checkout = Path(args[1]), Path(args[5]).parents[1]
    receipt_path = _codex(original, "1.2.0", 2) / RECEIPT_NAME
    config.write_text(settings)
    helper.write_bytes(b'_CONTRACT = "1"\n')
    receipt = json.loads(receipt_path.read_bytes())
    receipt.update(helper_sha256=hook_versions.sha256(helper.read_bytes()), hooks_only=False, mcp_installed=server,
                   repo_root=str(checkout), runtime_dir=args[7])
    if proof == "other-command":
        server["http_headers_helper"] += "-other"
    if proof == "other-checkout":
        receipt["repo_root"] = str(tmp_path / "unrelated")
    write_json(receipt_path, receipt)
    account = _mirror(original)
    if proof == "other-account":
        settings = settings.replace(str(original / "runtime"), str(account / "runtime"))
    (account / "config.toml").write_text(settings)
    db = tmp_path / "mirror-mcp.db"
    local_service.publish_address(db, args[3])
    # When the mirror asks for guidance, neither a matching filename nor identical bytes are sufficient.
    async with api_client(f"sqlite+aiosqlite:///{db}") as (client, _):
        alert = await _start(client, "codex", "mirror", account)
        if proof == "current":
            assert "interface 1" in alert["user_text"]
            assert f"--codex-home {paths.CODEX_DEFAULT_HOME}" in alert["model_text"]
        else:
            assert not alert["delivery_ids"] and not await _e15_rows(client)
