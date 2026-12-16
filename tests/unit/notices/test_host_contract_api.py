"""E15 from the session exit through HTTP and the file-backed notice ledger."""

from __future__ import annotations

import json
import shlex
import socket
import sys
from datetime import timedelta
from pathlib import Path

import pytest

from aiteam import paths
from aiteam.api import contract
from aiteam.clock import utc_now
from aiteam.hooks import hook_versions
from aiteam.services.notices import detectors, ledger
from aiteam.services.notices.detectors.codex_copies import OBSERVER_DIRNAME, RECEIPT_NAME
from aiteam.services.notices.detectors.codex_trust import trusted_hash
from aiteam.services.notices.detectors.host_versions import HostVersionsDetector
from aiteam.storage import local_service
from aiteam.types import ContractWindow

from .conftest import api_client, write_json

# Installed generations relative to the one this service speaks, so the cases
# hold whichever generation the checkout is at.
SERVED = contract.CONTRACT_WINDOW.current
NEWER = SERVED + 1


@pytest.fixture(autouse=True)
def contract_detector_only(isolated_home, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(isolated_home / ".codex"))
    monkeypatch.setattr(detectors, "REGISTRY", (HostVersionsDetector(),))
    monkeypatch.setattr(HostVersionsDetector, "timeout_s", 10.0)
    monkeypatch.setitem(ledger.DEADLINE_S, "SessionStart", 10.0)


def _core(generation: int) -> bytes:
    return f'API_CONTRACT = {generation}\nraise RuntimeError("read the installation as data")\n'.encode()


def _register(manifest: Path, command: str) -> tuple[dict, dict]:
    handler = {"type": "command", "command": command}
    group = {"hooks": [handler]}
    write_json(manifest, {"hooks": {"SessionStart": [group]}})
    return group, handler


def _plugin(config: Path, root: Path, version: str, generation: int) -> None:
    hooks = root / "hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    (hooks / "session_bootstrap.py").touch()
    (hooks / "hook_core.py").write_bytes(_core(generation))
    _register(hooks / "hooks.json", 'python3 "${CLAUDE_PLUGIN_ROOT}/hooks/session_bootstrap.py"')
    write_json(config / "plugins/installed_plugins.json", {
        "plugins": {"ai-team-os@market": [{"installPath": str(root), "version": version}]},
    })


def _codex(home: Path, version: str, generation: int) -> Path:
    home.mkdir(exist_ok=True)
    installed = home / "hooks" / OBSERVER_DIRNAME
    entry = "session_bootstrap_codex.py"
    release = hook_versions.Release(version, {entry: b"", "hook_core.py": _core(generation)}, (entry,))
    hook_versions.apply(hook_versions.plan(home, installed, release, installed_by="codex"))
    group, handler = _register(home / "hooks.json", f'python3 "{installed / entry}"')
    state_key = f"{home.resolve() / 'hooks.json'}:session_start:0:0"
    digest = trusted_hash("SessionStart", group, handler)
    (home / "config.toml").write_text(f"[hooks.state.{json.dumps(state_key)}]\ntrusted_hash = {json.dumps(digest)}\n")
    write_json(installed / RECEIPT_NAME, {
        "schema": 1, "files": [entry], "sha256": {entry: hook_versions.sha256(hook_versions.stub_bytes())},
        "aiteam_version": version, "hooks_only": True,
    })
    return installed


async def _start(client, host: str, session: str, config: Path | None = None, headers=None, *,
                 cwd: Path | None = None, emitted=(), event: str = "SessionStart") -> dict:
    if config is None:
        config = paths.own_cc_config_dir() if host == "cc" else paths.codex_home()
    field = "config_dir" if host == "cc" else "codex_home_dir"
    response = await client.post("/api/notices/pending", json={
        "host": host, "session_id": session, "source": "startup" if event == "SessionStart" else "", "event": event,
        "cwd": str(cwd) if cwd else "", "facts": {"fallback_language": "en", "emitted": list(emitted),
                                                 field: str(config)},
    }, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


async def _e15_rows(client, status: str = "active") -> list[dict]:
    response = await client.get("/api/notices", params={"status": status, "language": "en"})
    assert response.status_code == 200, response.text
    return [row for row in response.json()["items"] if row["design_number"] == "E15"]


async def test_compatible_installations_with_different_versions_stay_quiet(isolated_home, tmp_path):
    # Given both installed hook generations are accepted by the running service.
    _plugin(isolated_home / ".claude", tmp_path / "plugin", "1.2.0", SERVED)
    _codex(isolated_home / ".codex", "9.0.0", SERVED)
    db = f"sqlite+aiosqlite:///{tmp_path / 'contract.db'}"
    # When each host checks notices at session start.
    async with api_client(db) as (client, _):
        health = (await client.get("/api/health")).json()
        assert health["contract"]["current"] >= 2 >= health["contract"]["oldest_client"]
        for host in ("cc", "codex"):
            pending = await _start(client, host, host)
            # Then neither host sees a compatibility notice or has one stored.
            assert pending["user_text"] == "" and pending["delivery_ids"] == []
    async with api_client(db) as (client, _):
        assert await _e15_rows(client) == []


async def test_incompatible_codex_is_the_only_host_told_and_active_update_clears_it(isolated_home, tmp_path):
    # Given the selected Codex hook requires a newer service despite its older package version.
    _plugin(isolated_home / ".claude", tmp_path / "plugin", "9.0.0", SERVED)
    home = isolated_home / ".codex"
    installed = _codex(home, "1.2.0", NEWER)
    stale_version = (installed / hook_versions.CURRENT).read_text().strip()
    db = f"sqlite+aiosqlite:///{tmp_path / 'contract.db'}"
    async with api_client(db) as (client, _):
        cc = await _start(client, "cc", "c1")
        assert cc["user_text"] == ""
        # The real protocol rejects a normal request declaring generation 3.
        refused = await client.post("/api/notices/pending", json={}, headers={contract.CONTRACT_HEADER: str(NEWER)})
        assert refused.status_code == 426 and refused.json()["reason"] == "service_too_old"
        # An undeclared request still checks the installed clients and carries the queued notice.
        codex = await _start(client, "codex", "x1")
        assert codex["user_text"] == (
            f'[AI Team OS] This session needs OS service interface {NEWER}. The local service has {SERVED}. '
            'Tell Codex "update OS service"'
        )
        assert "aiteam service status" in codex["model_text"]
        assert len(codex["delivery_ids"]) == 1
    async with api_client(db) as (client, _):
        [row] = await _e15_rows(client)
        assert row["host"] == "codex" and row["status"] == "active"
        assert (await _start(client, "cc", "c2"))["delivery_ids"] == []
        assert (await _start(client, "codex", "x2"))["delivery_ids"] == []  # in-flight or delivered for this key
        _codex(home, "1.2.0", SERVED)
        assert (installed / hook_versions.VERSIONS / stale_version / "hook_core.py").is_file()
        assert (await _start(client, "codex", "x3"))["user_text"] == ""
    async with api_client(db) as (client, _):
        [cleared] = await _e15_rows(client, "cleared")
        assert cleared["key"] == row["key"]


async def test_codex_installs_share_the_service_but_not_its_upgrade_notices(isolated_home, tmp_path):
    # Given the service sees home A, but B is the first Codex installation to ask.
    first, second = isolated_home / ".codex", isolated_home / "second-codex"
    _codex(first, "1.2.0", NEWER)
    _codex(second, "1.3.0", SERVED)
    db = f"sqlite+aiosqlite:///{tmp_path / 'contract.db'}"
    async with api_client(db) as (client, _):
        # When the same thread switches installations, B cannot claim A's warning.
        assert not (await _start(client, "codex", "shared", second))["delivery_ids"]
        assert await _e15_rows(client) == []
        a = await _start(client, "codex", "shared", first)
        assert len(a["delivery_ids"]) == 1 and f"interface {NEWER}" in a["user_text"]
        [row_a] = await _e15_rows(client)

    # Then each affected installation has its own delivery, cooldown and clearing.
    _codex(second, "1.3.0", NEWER + 1)
    async with api_client(db) as (client, _):
        b = await _start(client, "codex", "shared", second, emitted=a["delivery_ids"])
        assert len(b["delivery_ids"]) == 1 and f"interface {NEWER + 1}" in b["user_text"]
        assert len(await _e15_rows(client)) == 2
        for home in first, second:
            assert not (await _start(client, "codex", "shared", home, emitted=b["delivery_ids"]))["delivery_ids"]
        _codex(second, "1.3.0", SERVED)
        assert not (await _start(client, "codex", "again", second))["user_text"]
    async with api_client(db) as (client, _):
        [active] = await _e15_rows(client)
        assert active["key"] == row_a["key"]
        assert len(await _e15_rows(client, "cleared")) == 1


async def test_history_is_retired_before_delivering_or_listing_without_install_evidence(tmp_path):
    db = f"sqlite+aiosqlite:///{tmp_path / 'contract.db'}"
    async with api_client(db) as (_, repo):
        for key, host in (("1.9.0:1.10.0", "cc"), ("1.13.0:1.14.0", "")):
            await repo.upsert_notice(key=f"host_version_mismatch:{key}", catalog_id="host_version_mismatch",
                                     now=utc_now(), host=host, variant="cc_plugin",
                                     params={"mine": "v1.9.0", "other": "v1.10.0"})
    async with api_client(db) as (client, _):
        assert await _e15_rows(client) == []  # Dashboard can be the first caller after the upgrade.
        for host in ("cc", "codex"):
            assert (await _start(client, host, host))["user_text"] == ""
    async with api_client(db) as (client, _):
        cleared = await _e15_rows(client, "cleared")
        assert len(cleared) == 2
        assert all(row["user_line"].startswith("[AI Team OS] This past notice compared OS package versions.")
                   for row in cleared)


async def test_an_old_codex_hook_does_not_retire_someone_elses_history(tmp_path):
    db = f"sqlite+aiosqlite:///{tmp_path / 'history.db'}"
    key = "host_version_mismatch:1.9.0:1.10.0"
    async with api_client(db) as (_, repo):
        await repo.upsert_notice(key=key, catalog_id="host_version_mismatch", now=utc_now(), host="cc",
                                 variant="cc_plugin", params={"mine": "v1.9.0", "other": "v1.10.0"})
    async with api_client(db) as (client, repo):
        response = await client.post("/api/notices/pending", json={
            "host": "codex", "session_id": "old", "event": "SessionStart", "source": "startup",
        })
        assert response.status_code == 200 and not response.json()["delivery_ids"]
        assert (await repo.get_notice(key)).status.value == "active"
        # The next explicit listing still retires obsolete package comparisons.
        assert not await _e15_rows(client)
        assert (await repo.get_notice(key)).status.value == "cleared"


async def test_a_missing_or_unusable_codex_home_neither_claims_nor_clears(isolated_home, tmp_path):
    # Given an explicit check found a mismatch in the API's own installation.
    home = isolated_home / ".codex"
    _codex(home, "1.2.0", NEWER)
    db = f"sqlite+aiosqlite:///{tmp_path / 'contract.db'}"
    async with api_client(db) as (client, _):
        checked = await client.get("/api/notices", params={"host": "codex", "fresh": 1})
        assert checked.status_code == 200
        [row] = await _e15_rows(client)

        async def unknown(facts):
            response = await client.post("/api/notices/pending", json={
                "host": "codex", "event": "SessionStart", "source": "startup", "session_id": "old",
                "facts": facts,
            })
            assert response.status_code == 200
            assert not response.json()["delivery_ids"] and not response.json()["user_text"]

        # When an unbound hook sends a legacy request, a CC binding cannot stand in for its home.
        await unknown({})
        await unknown({"config_dir": str(home)})
        await unknown({"codex_home_dir": "relative"})
        await unknown({"codex_home_dir": str(home / ".." / home.name)})
        await unknown({"codex_home_dir": str(home / "absent")})
        _codex(home, "1.2.0", SERVED)
        await unknown({})
    # Then the pending item survives until a request actually identifies the installation.
    async with api_client(db) as (client, _):
        [active] = await _e15_rows(client)
        assert active["key"] == row["key"]
        assert not (await _start(client, "codex", "old", home))["user_text"]
        assert await _e15_rows(client) == []


async def test_cc_configuration_folders_have_independent_persisted_observations(isolated_home, tmp_path, monkeypatch):
    first, second = isolated_home / "first-cc", isolated_home / "second-cc"
    _plugin(first, tmp_path / "first-plugin", "9.0.0", NEWER)
    _plugin(second, tmp_path / "second-plugin", "1.0.0", SERVED)
    db = f"sqlite+aiosqlite:///{tmp_path / 'contract.db'}"
    async with api_client(db) as (client, _):
        assert len((await _start(client, "cc", "s1", first))["delivery_ids"]) == 1
    after_cooldown = utc_now() + timedelta(hours=25)
    monkeypatch.setattr(ledger, "utc_now", lambda: after_cooldown)
    async with api_client(db) as (client, _):
        assert (await _start(client, "cc", "s2", second))["user_text"] == ""
        [first_row] = await _e15_rows(client)
        _plugin(second, tmp_path / "second-plugin", "1.0.0", NEWER)
        assert len((await _start(client, "cc", "s3", second))["delivery_ids"]) == 1
    async with api_client(db) as (client, _):
        assert len(await _e15_rows(client)) == 2
        _plugin(first, tmp_path / "first-plugin", "9.0.0", SERVED)
        assert (await _start(client, "cc", "s4", first))["user_text"] == ""
        [active] = await _e15_rows(client)
        assert active["key"] != first_row["key"]


async def test_each_host_gets_its_own_warning_for_the_same_contract_mismatch(isolated_home, tmp_path):
    _plugin(isolated_home / ".claude", tmp_path / "plugin", "9.0.0", NEWER)
    _codex(isolated_home / ".codex", "1.0.0", NEWER)
    db = f"sqlite+aiosqlite:///{tmp_path / 'contract.db'}"
    async with api_client(db) as (client, _):
        cc = await _start(client, "cc", "c1")
        assert len(cc["delivery_ids"]) == 1 and 'Tell Claude "update OS service"' in cc["user_text"]
    async with api_client(db) as (client, _):
        codex = await _start(client, "codex", "x1")
        assert len(codex["delivery_ids"]) == 1 and 'Tell Codex "update OS service"' in codex["user_text"]
        assert codex["delivery_ids"] != cc["delivery_ids"]
        assert {row["host"] for row in await _e15_rows(client)} == {"cc", "codex"}


@pytest.mark.parametrize("updated", [True, False], ids=["updated", "still-incompatible"])
async def test_a_held_start_warning_is_rechecked_only_when_due_at_prompt(isolated_home, tmp_path, monkeypatch, updated):
    home = isolated_home / ".codex"
    _codex(home, "1.2.0", NEWER)
    seen_events = []
    detect = HostVersionsDetector.detect

    async def observe(self, context):
        seen_events.append(context.event)
        return await detect(self, context)

    monkeypatch.setattr(HostVersionsDetector, "detect", observe)
    db = f"sqlite+aiosqlite:///{tmp_path / 'contract.db'}"
    async with api_client(db) as (client, _):
        made = await client.post("/api/notices", json={"key": "api_version_stale:budget", "host": "codex",
                                 "catalog_id": "api_version_stale", "params": {"old": "v1", "ver": "v2"}})
        assert made.status_code == 200
        start = await _start(client, "codex", "x1")
        assert "update OS service" not in start["user_text"] and len(start["delivery_ids"]) == 1
        assert len(await _e15_rows(client)) == 1
        # A prompt after a resume in another home may acknowledge the first line, but not take the held one.
        other = isolated_home / "other"
        _codex(other, "1.2.0", SERVED)
        away = await _start(client, "codex", "x1", other, emitted=start["delivery_ids"], event="UserPromptSubmit")
        assert not away["delivery_ids"] and "update OS service" not in away["model_text"]
        assert len(await _e15_rows(client)) == 1
        if updated:
            _codex(home, "1.2.0", SERVED)
        prompt = await _start(client, "codex", "x1", event="UserPromptSubmit")
        assert ("update OS service" in prompt["user_text"]) is not updated
        assert len(await _e15_rows(client, "cleared" if updated else "active")) == 1
        await _start(client, "codex", "unrelated", event="UserPromptSubmit")
        assert seen_events == ["SessionStart", "UserPromptSubmit"]


@pytest.mark.parametrize("registration", ["active", "disabled", "unregistered"])
async def test_codex_only_uses_hooks_enabled_in_its_home(isolated_home, tmp_path, registration):
    home = isolated_home / ".codex"
    _codex(home, "1.2.0", NEWER)
    config = home / "config.toml"
    if registration == "disabled":
        config.write_text(config.read_text() + "enabled = false\n")
    elif registration == "unregistered":
        (home / "hooks.json").unlink()
    db = f"sqlite+aiosqlite:///{tmp_path / 'contract.db'}"
    async with api_client(db) as (client, _):
        codex = await _start(client, "codex", "x1")
        assert len(codex["delivery_ids"]) == (registration == "active")


@pytest.mark.parametrize("target", ["current-service", "other-service", "changed-helper"])
async def test_codex_mcp_uses_the_receipted_helper_at_this_services_address(isolated_home, tmp_path, target):
    # The observer hook and runtime are compatible, but the helper that sends HTTP headers requires a newer interface.
    home = isolated_home / ".codex"
    installed = _codex(home, "1.2.0", SERVED)
    checkout = tmp_path / "adapter-source"
    runtime = checkout / "scripts/codex_runtime.py"
    runtime.parent.mkdir(parents=True)
    runtime.touch()
    core = checkout / "src/aiteam/hooks/hook_core.py"
    core.parent.mkdir(parents=True)
    core.write_bytes(_core(SERVED))
    helper = home / "bin/aiteam-http-headers.py"
    helper.parent.mkdir()
    helper.write_bytes(f'_CONTRACT = "{NEWER}"\n'.encode())
    db = tmp_path / "contract.db"
    with socket.socket() as local, socket.socket() as other:
        for bound in (local, other):
            bound.bind((paths.API_HOST, 0))
        local_url, other_url = [paths.api_url_for(bound.getsockname()[1]) for bound in (local, other)]
        local_service.publish_address(db, local_url)
        url = other_url if target == "other-service" else local_url
        command = shlex.join([sys.executable, str(helper), "--api-url", url, "--runtime-script", str(runtime),
                              "--runtime-dir", str(home / "runtime")])
        config = home / "config.toml"
        with config.open("a", encoding="utf-8") as stream:
            stream.write(f"\n[mcp_servers.ai-team-os]\nurl = {json.dumps(url + '/mcp/')}\n"
                         f"http_headers_helper = {json.dumps(command)}\n")
        receipt = json.loads((installed / RECEIPT_NAME).read_bytes())
        receipt.update(helper_sha256=hook_versions.sha256(helper.read_bytes()), hooks_only=False)
        write_json(installed / RECEIPT_NAME, receipt)
        if target == "changed-helper":
            helper.write_bytes(f'_CONTRACT = "{NEWER + 1}"\n'.encode())
        async with api_client(f"sqlite+aiosqlite:///{db}") as (client, _):
            pending = await _start(client, "codex", "x1", headers={contract.CONTRACT_HEADER: str(SERVED)})
            if target == "current-service":
                assert f"needs OS service interface {NEWER}" in pending["user_text"]
                assert len(pending["delivery_ids"]) == 1
            else:
                assert pending["user_text"] == "" and await _e15_rows(client) == []


@pytest.mark.parametrize("target", ["current-service", "other-service", "overridden-header"])
async def test_codex_manual_helper_is_compared_only_at_its_confirmed_service(isolated_home, tmp_path,
                                                                       monkeypatch, target):
    monkeypatch.setattr(contract, "CONTRACT_WINDOW", ContractWindow(current=2, oldest_client=2))
    home = isolated_home / ".codex"
    home.mkdir()
    checkout = tmp_path / "http-checkout"
    helper = checkout / "src/aiteam/mcp/http_headers.py"
    helper.parent.mkdir(parents=True)
    shipped = Path("src/aiteam/mcp/http_headers.py").read_text(encoding="utf-8")
    helper.write_text(shipped.replace(f'_CONTRACT = "{paths.API_CONTRACT}"', '_CONTRACT = "1"'), encoding="utf-8")
    (helper.parent.parent / "__init__.py").write_text('__version__ = "1.2.3"\n')
    (checkout / "pyproject.toml").write_text('[project]\nname = "ai-team-os"\nversion = "1.2.3"\n')
    db = tmp_path / "contract.db"
    with socket.socket() as local, socket.socket() as other:
        for bound in (local, other):
            bound.bind((paths.API_HOST, 0))
        local_url, other_url = [paths.api_url_for(bound.getsockname()[1]) for bound in (local, other)]
        local_service.publish_address(db, local_url)
        url = other_url if target == "other-service" else local_url
        command = shlex.join([sys.executable, str(helper), "--api-url", url])
        config = f"[mcp_servers.ai-team-os]\nurl = {json.dumps(url + '/mcp/')}\n"
        config += f"http_headers_helper = {json.dumps(command)}\n"
        if target == "overridden-header":
            config += '[mcp_servers.ai-team-os.http_headers]\nX-AITeam-Contract = "2"\n'
        (home / "config.toml").write_text(config)
        async with api_client(f"sqlite+aiosqlite:///{db}") as (client, _):
            pending = await _start(client, "codex", "x1", headers={contract.CONTRACT_HEADER: "2"})
            if target == "current-service":
                assert "OS interface 1" in pending["user_text"] and len(pending["delivery_ids"]) == 1
                assert "http_headers.py" in pending["model_text"]
                assert "codex_adapter.py upgrade" not in pending["model_text"]
            else:
                assert pending["user_text"] == "" and await _e15_rows(client) == []
