"""The local settings surface and CLI reach the same explicitly selected profile."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path

import api_stand_in
import httpx
import pytest
from typer.testing import CliRunner

from aiteam import executables, paths
from aiteam.cli.app import app
from aiteam.desktop import adapters, install, layout
from aiteam.types import AdapterResult

SETTINGS = "/api/settings/desktop"


@pytest.fixture
def installed(package, sandbox, monkeypatch):
    shell = sandbox / "shell"
    shell.touch()
    install.window_installation(shell, explicit=True)
    records = []

    def record(target, action, phase, operation):
        records.append((target.host, target.root, action, phase))
        return AdapterResult(host=target.host, root=target.root, ok=True,
                             provider="package" if action == "connect" else "none",
                             transport="stdio" if target.host == "cc" else "http",
                             message="请在宿主中重新加载。", changed=action != "status",
                             needs_reload=action == "connect")

    monkeypatch.setattr(adapters, "execute", record)
    return records


def test_cli_connection_and_preview_keep_their_original_intent(installed, sandbox):
    custom = sandbox / "另一台 账号"
    custom.mkdir()
    original = ["adapter", "connect", "--host", "codex", "--root", str(custom), "--json"]
    runner = CliRunner()
    preview = runner.invoke(app, [*original, "--dry-run"])
    assert preview.exit_code == 0, preview.output
    assert installed == [("codex", custom, "connect", "preview")]
    registered = runner.invoke(app, original)
    assert registered.exit_code == 0, registered.output
    assert json.loads(registered.output)["needs_reload"]
    assert [row[3] for row in installed[1:]] == ["preview", "prepare", "commit", "finish"]
    assert all(row[:2] == ("codex", custom) for row in installed)
    missing = runner.invoke(app, ["adapter", "connect", "--host", "codex"])
    assert missing.exit_code != 0
    assert runner.invoke(app, ["adapter", "status", "--json"]).exit_code == 0


@asynccontextmanager
async def server(monkeypatch, database):
    from aiteam.api import debug_log
    from aiteam.api.app import create_app
    from aiteam.storage import connection

    with monkeypatch.context() as env:
        env.setenv(paths.DATA_DIR_ENV, str(database.parent))
        env.setenv("AITEAM_DB_PATH", str(database))
        env.setenv("FASTMCP_CHECK_FOR_UPDATES", "off")
        # The account monitor still starts, with no native Codex to sample.
        env.setenv(executables.CODEX_ENV, str(database.parent / "unavailable-codex"))
        # Each client models a new API process resolving its own default database.
        env.setattr(connection, "_default_url", None)
        env.setattr(debug_log, "setup_debug_log", lambda: None)
        api = create_app()
        async with api.router.lifespan_context(api):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=api),
                base_url=paths.api_url_for(api_stand_in.free_port()),
                trust_env=False,
            ) as client:
                yield client


@pytest.fixture
def desktop_api(installed, monkeypatch):
    return server(monkeypatch, install.database_path(layout.user_root()))


async def test_an_uninstalled_application_keeps_source_settings_available(sandbox, monkeypatch):
    async with server(monkeypatch, sandbox / "source.db") as api:
        result = (await api.get(SETTINGS)).raise_for_status().json()["data"]
    assert not result["installed"] and result["message"] == "" and result["hosts"] == []


async def test_settings_report_and_change_one_selected_root(installed, sandbox, desktop_api):
    custom = sandbox / "second"
    custom.mkdir()
    async with desktop_api as api:
        info = (await api.get(SETTINGS)).raise_for_status().json()["data"]
        assert info["installed"] and info["build_id"] == "1.0-mac"
        assert info["target"] == layout.native_target()
        assert [item["host"] for item in info["hosts"]] == ["cc", "codex"]
        assert all(call[2:] == ("status", "preview") for call in installed)
        installed.clear()
        request = {"host": "cc", "root": str(custom), "action": "connect"}
        response = (await api.post(SETTINGS + "/adapter", json=request)).raise_for_status().json()["data"]
        assert response["needs_reload"] and response["root"] == str(custom)
        assert all(call[:2] == ("cc", custom) for call in installed)
        updated = (await api.get(SETTINGS)).json()["data"]
        assert [Path(item["root"]) for item in updated["hosts"] if item["host"] == "cc"] == [sandbox, custom]


@pytest.mark.parametrize("change", [{"host": "other"}, {"action": "switch"}, {"source_root": "/tmp"},
                                    {"root": "relative"}, {"root": ""}])
async def test_request_shape_rejects_ambiguous_changes(installed, sandbox, change, desktop_api):
    async with desktop_api as api:
        response = await api.post(SETTINGS + "/adapter", json={
            "host": "cc", "root": str(sandbox), "action": "connect", **change,
        })
    assert response.status_code == 422 and not installed


async def test_settings_report_the_build_serving_health(desktop_api):
    async with desktop_api as api:
        health = (await api.get("/api/health")).raise_for_status().json()
        info = (await api.get(SETTINGS)).raise_for_status().json()["data"]
    assert health["build_id"]
    assert info["running_build"] == health["build_id"]


async def test_a_different_database_cannot_reconfigure_the_installed_service(installed, sandbox, monkeypatch):
    root = layout.user_root()
    database = sandbox / "other.db"
    settings_file = sandbox / "settings.json"
    settings_file.write_bytes(b'{"existing": true}')
    async with server(monkeypatch, database) as api:
        health = (await api.get("/api/health")).raise_for_status().json()
        assert Path(health["db_path"]) == database.resolve() and database.is_file()
        response = await api.post(SETTINGS + "/adapter",
                                  json={"host": "cc", "root": str(sandbox), "action": "connect"})
        info = (await api.get(SETTINGS)).raise_for_status().json()["data"]
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert "当前服务连接的数据库不同" in detail
    assert not info["installed"] and info["message"] == detail
    assert not installed and not adapters.registered(root) and not adapters.pending(root)
    assert settings_file.read_bytes() == b'{"existing": true}'


@pytest.mark.parametrize("move", ["gone", "reused", "redirected"])
async def test_missing_profile_is_skipped_and_forget_only_removes_its_desktop_receipt(
    installed, sandbox, move, desktop_api,
):
    from aiteam.desktop.adapter_state import read_state, write_state

    # The original is off disk. Another profile may already be using the old name.
    folder = sandbox / "移动 账号"
    folder.mkdir()
    other = sandbox / "other"
    other.mkdir()
    target = adapters.select("cc", folder)
    neighbor = adapters.select("cc", other)
    adapters.change([target, neighbor], "connect")
    write_state(target, {"active": {"entry": "original"}})
    write_state(neighbor, {"active": {"entry": "neighbor"}})
    saved = folder.rename(sandbox / "盘外")
    if move == "reused":
        folder.mkdir()
    elif move == "redirected":
        try:
            folder.symlink_to(other, target_is_directory=True)
        except OSError:
            pytest.skip("directory links unavailable")
    if folder.exists():
        (folder / "settings.json").write_bytes(b"user contents")
    installed.clear()

    async with desktop_api as api:
        data = (await api.get(SETTINGS)).raise_for_status().json()["data"]
        status, = [row for row in data["hosts"] if row["root"] == str(folder)]
        assert not status["ok"] and status["skipped"]
        assert status["reason"] == ("root_unavailable" if move == "gone" else "root_replaced")
        request = {"host": "cc", "root": str(folder), "action": "disconnect"}
        skipped = (await api.post(SETTINGS + "/adapter", json=request)).raise_for_status().json()["data"]
        assert skipped["skipped"] and not skipped["changed"] and str(folder) in skipped["message"]
        assert all(row[2] == "status" and row[1] != folder for row in installed)
        # No host-side procedure is involved in forgetting one unavailable folder.
        args = ["adapter", "forget", "--host", "cc", "--root", str(folder), "--json"]
        preview = CliRunner().invoke(app, [*args, "--dry-run"])
        assert preview.exit_code == 0 and json.loads(preview.stdout)["changed"], preview.output
        assert len(adapters.registered(target.program_root)) == 2
        assert len(list((target.program_root / "profiles/cc").glob("*.json"))) == 2
        request["action"] = "forget"
        forgotten = (await api.post(SETTINGS + "/adapter", json=request)).raise_for_status().json()["data"]
        assert forgotten["ok"] and forgotten["changed"] and not forgotten["skipped"]
        assert [row.root for row in adapters.registered(target.program_root)] == [other]
        assert len(list((target.program_root / "profiles/cc").glob("*.json"))) == 1
        assert read_state(neighbor)["active"]["entry"] == "neighbor"
        assert not adapters.pending(target.program_root)
        assert not list(saved.iterdir())
        if move == "gone":
            assert not folder.exists()
        else:
            assert (folder / "settings.json").read_bytes() == b"user contents"


async def test_forget_refuses_a_returned_or_unregistered_profile(sandbox, desktop_api):
    folder = sandbox / "offline"
    folder.mkdir()
    target = adapters.select("codex", folder)
    adapters.change([target], "connect")
    request = {"host": "codex", "root": str(folder), "action": "forget"}
    async with desktop_api as api:
        old = folder.rename(sandbox / "away")
        assert (await api.post(SETTINGS + "/adapter", json={**request, "dry_run": True})).status_code == 200
        old.rename(folder)
        assert (await api.post(SETTINGS + "/adapter", json=request)).status_code == 409
        unknown = {**request, "root": str(sandbox / "unknown")}
        assert (await api.post(SETTINGS + "/adapter", json=unknown)).status_code == 409
    assert [row.root for row in adapters.registered(target.program_root)] == [target.root]


@pytest.mark.parametrize("host", ["cc", "codex"])
async def test_missing_source_requires_a_separate_explicit_disconnect(
    installed, sandbox, monkeypatch, host, desktop_api,
):
    folder = sandbox / "connected"
    folder.mkdir()
    source = sandbox / "previous source"
    target = adapters.select(host, folder)
    adapters.change([target], "connect")
    prior = adapters.execute

    def without_checkout(selected, action, phase, operation):
        if action == "disconnect" and not source.exists():
            return AdapterResult(host=host, root=selected.root, ok=False, provider="package",
                                 reason=f"{host}_prior_source_missing", message=f"原源码已移除 {source}")
        return prior(selected, action, phase, operation)

    monkeypatch.setattr(adapters, "execute", without_checkout)
    args = ["adapter", "disconnect", "--host", host, "--root", str(folder), "--json"]
    response = CliRunner().invoke(app, args)
    assert response.exit_code == 0, response.output
    skipped = json.loads(response.stdout)
    assert skipped["skipped"] and not skipped["changed"] and str(source) in skipped["message"]
    assert "--no-restore-source" in skipped["message"] and str(folder) in skipped["message"]
    assert adapters.registered(target.program_root)
    preview = CliRunner().invoke(app, [*args, "--dry-run", "--no-restore-source"])
    assert preview.exit_code == 0 and json.loads(preview.stdout)["changed"], preview.output
    assert not adapters.pending(target.program_root)
    async with desktop_api as api:
        request = {"host": host, "root": str(folder), "action": "detach"}
        source.mkdir()
        assert (await api.post(SETTINGS + "/adapter", json=request)).status_code == 409
        source.rmdir()
        done = (await api.post(SETTINGS + "/adapter", json=request)).raise_for_status().json()["data"]
        assert done["ok"] and not done["skipped"] and done["changed"]
    assert not adapters.registered(target.program_root)
    assert (host, folder, "detach", "commit") in installed
