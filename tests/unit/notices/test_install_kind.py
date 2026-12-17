"""Installation kind is decided API-side from files (docs/user-notice-design.md E09)."""

from __future__ import annotations

import os

import httpx
import pytest
from fastapi import FastAPI

from aiteam.services.notices import install_kind

from .conftest import api_client, observe_codex_home, write_json


def _plugins(home, key="ai-team-os@ai-team-os", version="1.14.0", install_path="/cache/ai-team-os/1.14.0"):
    return write_json(home / ".claude/plugins/installed_plugins.json", {
        "version": 2, "plugins": {key: [{"scope": "user", "version": version, "installPath": install_path}]},
    })


def _settings(home, enabled):
    return write_json(home / ".claude/settings.json", {"enabledPlugins": enabled})


def _source(home, path="/src/AI-company"):
    target = home / ".aiteam/install_path.txt"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(path + "\n")


async def test_claude_plugin_does_not_establish_codex_origin(isolated_home):
    _plugins(isolated_home)
    assert (await install_kind.detect("codex")).kind == "codex-unknown"


@pytest.mark.parametrize("enabled", [None, {"ai-team-os@ai-team-os": True}, {"other@x": False}],
                         ids=["no-entry", "enabled", "other-plugin-off"])
async def test_installed_plugin_not_switched_off_is_plugin(isolated_home, enabled, monkeypatch):
    # The main-chain copy that serves plugin users has no CLAUDE_PLUGIN_ROOT.
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    _plugins(isolated_home)
    _source(isolated_home)
    if enabled is not None:
        _settings(isolated_home, enabled)
    result = await install_kind.detect("cc")
    assert result.kind == "cc-plugin" and result.variant == "cc_plugin"
    assert result.version == "1.14.0" and result.baseline == "/cache/ai-team-os/1.14.0"


async def test_switched_off_plugin_falls_back_to_source(isolated_home):
    _plugins(isolated_home)
    _settings(isolated_home, {"ai-team-os@ai-team-os": False})
    _source(isolated_home, "/src/tree")
    result = await install_kind.detect("cc")
    assert result.kind == "cc-source" and result.baseline == "/src/tree"


async def test_nothing_known_is_unknown(isolated_home):
    assert (await install_kind.detect("cc")).kind == "unknown"
    (isolated_home / ".claude/plugins").mkdir(parents=True)
    (isolated_home / ".claude/plugins/installed_plugins.json").write_text("{broken")
    assert (await install_kind.detect("cc")).variant == "unknown"


async def test_other_plugins_do_not_count(isolated_home):
    _plugins(isolated_home, key="equity-research@x")
    _source(isolated_home)
    assert (await install_kind.detect("cc")).kind == "cc-source"


async def test_claude_config_dir_is_honoured(isolated_home, tmp_path, monkeypatch):
    config = tmp_path / "cfg"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    write_json(config / "plugins/installed_plugins.json", {"plugins": {"ai-team-os@m": [{"version": "2"}]}})
    assert (await install_kind.detect("cc")).kind == "cc-plugin"


def _owner(config, installed_by, baseline="/src/owner-tree"):
    return write_json(config / "hooks/ai-team-os/.chain-owner.json",
                      {"installed_by": installed_by, "baseline": baseline, "version": "1.15.2"})


@pytest.mark.parametrize(("owner", "recorded", "kind", "baseline"), [
    pytest.param("source", None, "cc-source", "/src/owner-tree", id="source-record"),
    pytest.param("source", "/src/recorded", "cc-source", "/src/owner-tree", id="record-baseline-wins"),
    pytest.param("plugin", "/src/recorded", "unknown", "", id="plugin-record-plugin-gone"),
    pytest.param(None, "/src/recorded", "cc-source", "/src/recorded", id="before-owner-records"),
])
async def test_the_chain_owner_record_of_the_config_folder_decides(isolated_home, tmp_path, monkeypatch,
                                                                   owner, recorded, kind, baseline):
    """docs/config-dir-compat-design.md §4.3: the record next to the copies, then install_path.txt."""
    config = tmp_path / "profile"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    if owner is not None:
        _owner(config, owner)
    if recorded is not None:
        _source(isolated_home, recorded)
    result = await install_kind.detect("cc")
    assert (result.kind, result.baseline) == (kind, baseline)


@pytest.mark.parametrize(("older", "kind"), [("source", "cc-source"), ("plugin", "unknown")])
async def test_the_older_machine_wide_record_reads_like_the_orphan_check(isolated_home, older, kind):
    """No owner record, no install_path.txt: main-chain.json speaks, as in hook_core.main_chain_owner."""
    write_json(isolated_home / ".aiteam/main-chain.json", {"installed_by": older})
    assert (await install_kind.detect("cc")).kind == kind


async def test_an_owner_record_in_another_config_folder_does_not_count(isolated_home, tmp_path, monkeypatch):
    _owner(isolated_home / ".claude", "source")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "profile"))
    assert (await install_kind.detect("cc")).kind == "unknown"


async def test_linked_package_owner_does_not_establish_claude_origin(tmp_path, monkeypatch):
    other_config = tmp_path / "other-cc"
    config = tmp_path / "current-cc"
    package_owner = _owner(other_config, "package", str(tmp_path / "desktop"))
    source_owner = _owner(config, "source", str(tmp_path / "source"))
    source_owner.unlink()
    source_owner.symlink_to(package_owner)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    assert (await install_kind.detect("cc")).kind == "unknown"


def _stable_release(cache):
    from aiteam.api.release_updates import ReleaseChecker

    return ReleaseChecker(cache, transport=httpx.MockTransport(lambda _: httpx.Response(
        200, json={"tag_name": "v99.0.0", "draft": False, "prerelease": False},
    )))


@pytest.mark.usefixtures("public_release")
async def test_release_endpoint_ignores_the_hook_guess_for_cc(isolated_home, tmp_path, monkeypatch):
    """Old hook copies send installation=cc-source; a plugin user still gets the plugin command."""
    from aiteam.api.routes import health

    _plugins(isolated_home)
    _codex_receipt(isolated_home / ".codex")
    monkeypatch.setattr(health, "release_checker", _stable_release(tmp_path / "rel.json"))
    app = FastAPI()
    app.include_router(health.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        cc = (await client.get("/api/releases/latest?host=cc&installation=cc-source&language=en")).json()
        assert "claude plugin marketplace update ai-team-os" in cc["additional_context"]
        codex = (await client.get("/api/releases/latest?host=codex&installation=cc-plugin")).json()
        assert "codex_adapter.py upgrade" in codex["notice"]
    assert os.environ.get("CLAUDE_PLUGIN_ROOT") is None


def _codex_receipt(home, *, version="1.15.2", provider="source", program=None):
    receipt = {
        "schema": 1,
        "files": ["send_event_codex.py"],
        "sha256": {"send_event_codex.py": "0" * 64},
        "aiteam_version": version,
    }
    if provider == "package":
        receipt.update(provider="package", program_root=str(program))
    else:
        # Older source adapters recorded no provider.
        receipt["repo_root"] = str(home / "source")
    return write_json(home / "hooks/ai-team-os-observer/.aiteam-codex-install.json", receipt)


@pytest.mark.usefixtures("public_release")
@pytest.mark.parametrize(("host", "language", "message"), [
    ("cc", "zh", "在桌面应用中查看更新"),
    ("cc", "en", "Check the desktop app for updates"),
    ("codex", "zh", "在桌面应用中查看更新"),
    ("codex", "en", "Check the desktop app for updates"),
], ids=["claude-zh", "claude-en", "codex-zh", "codex-en"])
async def test_release_endpoint_for_desktop_owners(host, language, message, tmp_path, monkeypatch):
    from aiteam.api.routes import health

    # Given both desktop integrations are recorded in the request's configuration.
    config = tmp_path / "account-cc"
    home = tmp_path / "account-codex"
    program = tmp_path / "desktop"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    monkeypatch.setenv("CODEX_HOME", str(home))
    _owner(config, "package", str(program))
    _codex_receipt(home, provider="package", program=program)
    monkeypatch.setattr(health, "release_checker", _stable_release(tmp_path / "public-release.json"))
    app = FastAPI()
    app.include_router(health.router)

    # When an older client asks for an update and guesses it came from source.
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/releases/latest", params={
            "host": host, "language": language, "installation": "cc-source",
        })

    # Then both user and assistant text point only to the desktop application.
    assert response.status_code == 200
    result = response.json()
    assert result["status"] == "update_available"
    assert message in result["notice"]
    assert ("重开 " if language == "zh" else "reopen ") + (
        "Claude Code" if host == "cc" else "Codex"
    ) in result["additional_context"]
    assert ("只提醒" if language == "zh" else "Notify only") in result["additional_context"]
    assert "install.py" not in result["additional_context"]
    assert "codex_adapter.py" not in result["additional_context"]


@pytest.mark.usefixtures("public_release")
@pytest.mark.parametrize("origin", ["package", "source", "unobserved", "invalid-receipt", "linked-receipt"])
async def test_pending_release_uses_only_the_calling_codex_home(origin, tmp_path, monkeypatch):
    from aiteam.api import release_updates
    from aiteam.services.notices import detectors
    from aiteam.services.notices.detectors.release import ReleaseDetector

    # Given the API and the caller have separate Codex homes and conflicting receipts.
    service_home = tmp_path / "service-codex"
    caller_home = tmp_path / "caller-codex"
    program = tmp_path / "desktop"
    monkeypatch.setenv("CODEX_HOME", str(service_home))
    service_receipt = _codex_receipt(
        service_home, provider="source" if origin == "package" else "package", program=program,
    )
    if origin == "source":
        _codex_receipt(caller_home)
    else:
        _codex_receipt(caller_home, provider="package",
                       program=program if origin != "invalid-receipt" else "relative-path")
    if origin == "linked-receipt":
        receipt = caller_home / service_receipt.relative_to(service_home)
        receipt.unlink()
        receipt.symlink_to(service_receipt)

    monkeypatch.setattr(detectors, "REGISTRY", (ReleaseDetector(),))
    monkeypatch.setattr(release_updates, "release_checker", _stable_release(tmp_path / "public-release.json"))
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'notices.db'}"

    # When the caller starts a session and the API receives the hook's pending request.
    async with api_client(db_url) as (client, repository):
        if origin != "unobserved":
            await observe_codex_home(repository, "codex-caller", caller_home)
        response = await client.post("/api/notices/pending", json={
            "host": "codex", "session_id": "codex-caller", "event": "SessionStart", "source": "startup",
            "facts": {"fallback_language": "en"},
        })

    # Then recognized origins get their own update path and unknown origins get both choices.
    assert response.status_code == 200
    user, model = (response.json()[field] for field in ("user_text", "model_text"))
    assert "New v99.0.0 available" in user
    if origin == "package":
        assert "Check the desktop app for updates" in user
        assert "reopen Codex" in model
        assert "codex_adapter.py" not in model
    elif origin == "source":
        assert "codex_adapter.py upgrade" in user
        assert "desktop app" not in model
    else:
        assert 'Tell Codex "how do I update OS"' in user
        assert "desktop app" in model
        assert "If the source adapter is confirmed" in model


@pytest.mark.usefixtures("public_release")
async def test_pending_release_uses_the_new_codex_home_when_a_session_resumes(tmp_path, monkeypatch):
    from aiteam.api import release_updates
    from aiteam.services.notices import detectors
    from aiteam.services.notices.detectors.release import ReleaseDetector

    source = tmp_path / "source-codex"
    package = tmp_path / "package-codex"
    _codex_receipt(source)
    _codex_receipt(package, provider="package", program=tmp_path / "desktop")
    monkeypatch.setattr(detectors, "REGISTRY", (ReleaseDetector(),))
    monkeypatch.setattr(release_updates, "release_checker", _stable_release(tmp_path / "public-release.json"))
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'notices.db'}"

    async with api_client(db_url) as (_, repository):
        await observe_codex_home(repository, "resumed-thread", source)
    async with api_client(db_url) as (client, _):
        response = await client.post("/api/notices/pending", json={
            "host": "codex", "session_id": "resumed-thread", "event": "SessionStart", "source": "resume",
            "facts": {"codex_home_dir": str(package), "fallback_language": "en"},
        })
        assert response.status_code == 200
        assert "Check the desktop app for updates" in response.json()["user_text"]
        assert "reopen Codex" in response.json()["model_text"]


@pytest.mark.usefixtures("public_release")
async def test_pending_release_uses_only_the_calling_claude_profile(tmp_path, monkeypatch):
    from aiteam.api import release_updates
    from aiteam.services.notices import detectors
    from aiteam.services.notices.detectors.release import ReleaseDetector

    # Given a source Claude Code profile, a separate package profile and a local desktop installation.
    source_profile = tmp_path / "source-cc"
    package_profile = tmp_path / "desktop-cc"
    program = tmp_path / "desktop"
    _owner(source_profile, "source", str(tmp_path / "source"))
    _owner(package_profile, "package", str(program))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(package_profile))
    monkeypatch.setattr(detectors, "REGISTRY", (ReleaseDetector(),))
    monkeypatch.setattr(release_updates, "release_checker", _stable_release(tmp_path / "public-release.json"))
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'notices.db'}"

    # When the source session asks the API started by the package profile.
    async with api_client(db_url) as (client, _):
        response = await client.post("/api/notices/pending", json={
            "host": "cc", "session_id": "source-cc", "event": "SessionStart", "source": "startup",
            "facts": {"config_dir": str(source_profile), "fallback_language": "zh"},
        })

    # Then the wording follows the reported Claude Code profile and selected language.
    assert response.status_code == 200
    result = response.json()
    assert "在安装目录运行 python3 install.py --update" in result["user_text"]
    assert "桌面应用" not in result["model_text"]
