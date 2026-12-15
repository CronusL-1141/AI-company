"""Registration evidence selects the package that an actual launcher would import."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import sys
from pathlib import Path

import pytest

from aiteam.runtime.legacy_entries import cc_mcp_registrations, find_legacy_entries
from tests.integration.install_box import archive
from tests.integration.service_machine import other_install


@pytest.fixture
def old_checkout(tmp_path):
    return archive("v1.18.2", tmp_path / "legacy tree",
                   "src/aiteam", "pyproject.toml", "install.py", "plugin/.mcp.json")


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    if os.name == "nt":
        monkeypatch.setenv("USERPROFILE", str(tmp_path))


def _stdio(code_root: Path | None = None, **overrides):
    entry = {"command": sys.executable, "args": ["-m", "aiteam.mcp.server"]}
    if code_root is not None:
        entry["env"] = {"PYTHONPATH": str(code_root)}
    return {**entry, **overrides}


def _write_mcp(path: Path, entry: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"mcpServers": {"ai-team-os": entry}}), encoding="utf-8")


def test_explicit_profile_lists_a_source_update_for_that_profile(tmp_path, old_checkout):
    profile = tmp_path / "named profile"
    config = profile / ".claude.json"
    source = old_checkout / "src"
    _write_mcp(config, _stdio(source))

    assert find_legacy_entries() == ()
    entry, = find_legacy_entries(config_dirs=[profile])
    assert entry.location == config
    assert cc_mcp_registrations(profile) == ((source.resolve(), "cc_source"),)
    if os.name == "posix":
        assert shlex.split(entry.update_command) == [
            sys.executable, str(old_checkout / "install.py"), "--update", "--config-dir", str(profile),
        ]


def test_only_actual_registration_can_make_a_checkout_reportable(tmp_path, old_checkout):
    config = tmp_path / ".claude.json"
    source = old_checkout / "src"
    _write_mcp(config.with_suffix(".json.bak"), _stdio(source))
    data = tmp_path / ".aiteam"
    data.mkdir()
    (data / "install_path.txt").write_text(str(old_checkout), encoding="utf-8")
    (data / "installs.json").write_text(json.dumps([
        {"config_dir": str(tmp_path), "baseline": str(old_checkout), "version": "1.18.2", "host": "cc"},
    ]), encoding="utf-8")

    assert find_legacy_entries(source_roots=[old_checkout]) == ()


@pytest.mark.parametrize("reason", ["url-only", "another-db", "shell-command", "remote-transport"])
def test_registration_that_cannot_start_this_service_stays_quiet(tmp_path, old_checkout, reason):
    source = old_checkout / "src"
    entry = _stdio(source)
    if reason == "url-only":
        entry["env"]["AITEAM_API_URL"] = "https://example.invalid"
    elif reason == "another-db":
        entry["env"]["AITEAM_DB_PATH"] = str(tmp_path / "dedicated.db")
    elif reason == "shell-command":
        entry["command"] = "sh"
    else:
        entry["type"] = "http"
    _write_mcp(tmp_path / ".claude.json", entry)

    assert find_legacy_entries(db_path=tmp_path / "selected.db") == ()


def test_current_service_lock_wins_over_the_same_old_version(tmp_path, old_checkout):
    source = other_install(tmp_path / "current", "1.18.2")
    # Retain an independently published v1.18.2 source manifest and install script.
    for name in ("pyproject.toml", "install.py"):
        (source.parent / name).write_bytes((old_checkout / name).read_bytes())
    _write_mcp(tmp_path / ".claude.json", _stdio(source))

    assert cc_mcp_registrations() == ((source.resolve(), "cc_source"),)
    assert find_legacy_entries() == ()


def test_enabled_plugin_uses_the_interpreters_real_package_version(tmp_path, old_checkout, monkeypatch):
    profile = tmp_path / "profile"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(profile))
    plugin = old_checkout / "plugin"
    site_packages = tmp_path / "site-packages"
    (old_checkout / "src").rename(site_packages)
    key = "ai-team-os@local-market"
    plugins = profile / "plugins" / "installed_plugins.json"
    plugins.parent.mkdir(parents=True)
    plugins.write_text(json.dumps({"plugins": {key: [{"installPath": str(plugin), "version": "1.19.0"}]}}))
    settings = profile / "settings.json"
    settings.write_text(json.dumps({"enabledPlugins": {key: True}}))
    # The shipped manifest has python3; model the same interpreter selection without a system install.
    _write_mcp(plugin / ".mcp.json", _stdio(site_packages))

    entry, = find_legacy_entries()
    assert (entry.location, entry.kind, entry.code_root, entry.version) == (
        plugin / ".mcp.json", "plugin", site_packages.resolve(), "1.18.2",
    )
    assert "marketplace update local-market" in entry.update_command
    assert f"plugin update {key}" in entry.update_command
    assert str(profile) in entry.update_command
    settings.write_text(json.dumps({"enabledPlugins": {key: False}}))
    assert find_legacy_entries() == ()


def test_independent_python_resolves_a_package_without_using_the_callers_editable_install(tmp_path, old_checkout):
    prefix = tmp_path / "other Python"
    if os.name == "nt":
        python = prefix / "python.exe"
        site_packages = prefix / "Lib" / "site-packages"
    else:
        major, minor = sys.version_info[:2]
        python = prefix / "bin" / f"python{major}.{minor}"
        site_packages = prefix / "lib" / f"python{major}.{minor}" / "site-packages"
    python.parent.mkdir(parents=True)
    shutil.copy2(sys.executable, python)
    site_packages.parent.mkdir(parents=True)
    (old_checkout / "src").rename(site_packages)
    config = tmp_path / ".claude.json"
    _write_mcp(config, _stdio(command=str(python), env={"PYTHONNOUSERSITE": "1"}))

    entry, = find_legacy_entries()
    assert (entry.location, entry.kind, entry.code_root, entry.version) == (
        config, "package", site_packages.resolve(), "1.18.2",
    )
    assert str(python) in entry.update_command
    assert "-m pip install --upgrade" in entry.update_command


def test_source_installer_registration_selects_its_editable_package(tmp_path, old_checkout, monkeypatch):
    from aiteam.runtime import import_roots

    site_packages = tmp_path / "site-packages"
    site_packages.mkdir()
    (site_packages / "_editable_impl_ai_team_os.pth").write_text(str(old_checkout / "src"), encoding="utf-8")
    monkeypatch.setattr(import_roots.site, "getsitepackages", lambda: [str(site_packages)])
    config = tmp_path / ".claude.json"
    _write_mcp(config, _stdio(env={"PYTHONNOUSERSITE": "1"}))

    entry, = find_legacy_entries()
    assert entry.kind == "source"
    assert entry.code_root == (old_checkout / "src").resolve()


def test_project_fallback_is_scoped_to_known_project_roots(tmp_path, old_checkout):
    project_mcp = old_checkout / ".mcp.json"
    _write_mcp(project_mcp, _stdio(old_checkout / "src", cwd=str(old_checkout)))

    assert find_legacy_entries() == ()
    entry, = find_legacy_entries(source_roots=[old_checkout])
    assert entry.location == project_mcp


def test_client_evidence_filters_an_explicit_database_and_service(tmp_path, old_checkout):
    config = tmp_path / ".claude.json"
    source = old_checkout / "src"
    entry = _stdio(source)
    selected = tmp_path / "selected.db"
    other = tmp_path / "other.db"
    url = "http://127.0.0.1:12345"
    entry["env"].update(AITEAM_DB_PATH=str(other), AITEAM_API_URL=url)
    _write_mcp(config, entry)

    assert cc_mcp_registrations() == ((source.resolve(), "cc_source"),)
    assert cc_mcp_registrations(db_path=selected, api_url=url) == ()
    assert cc_mcp_registrations(db_path=other) == ()
    assert cc_mcp_registrations(db_path=other, api_url=url) == ((source.resolve(), "cc_source"),)


@pytest.mark.skipif(os.name != "posix", reason="POSIX executable scripts")
def test_a_configured_wrapper_named_python_is_never_run(tmp_path, old_checkout):
    marker = tmp_path / "started"
    python = tmp_path / "python3"
    python.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(marker))}\n", encoding="utf-8")
    python.chmod(0o755)
    _write_mcp(tmp_path / ".claude.json", _stdio(old_checkout / "src", command=str(python)))

    assert find_legacy_entries() == ()
    assert not marker.exists()
