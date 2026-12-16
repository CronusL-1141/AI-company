"""Registration evidence selects the package that an actual launcher would import."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from aiteam.runtime import legacy_entries
from aiteam.runtime.legacy_entries import cc_mcp_registrations, find_legacy_entries
from tests.integration.install_box import archive
from tests.integration.service_machine import other_install


@pytest.fixture
def old_checkout(tmp_path):
    return archive("v1.18.2", tmp_path / "legacy tree",
                   "src/aiteam", "pyproject.toml", "install.py", "plugin/.mcp.json", "scripts/codex_runtime.py")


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


@pytest.mark.parametrize("discovery", ["cwd", "previous-install", "named-profile"])
def test_desktop_detects_a_registered_legacy_fallback_in_known_locations(
    tmp_path, old_checkout, monkeypatch, discovery,
):
    from aiteam.runtime import provider

    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("AITEAM_DATA_DIR", str(data))
    profile = tmp_path / "another-cc"
    folder = profile if discovery == "named-profile" else old_checkout
    if discovery == "cwd":
        monkeypatch.chdir(old_checkout)
    else:
        (data / "installs.json").write_text(json.dumps([{
            "host": "cc", "kind": "source", "config_dir": str(profile), "baseline": str(old_checkout),
        }]))
    # The installation record locates candidates, but only a live launcher can block the desktop.
    db = data / "test.db"
    assert provider.desktop_limit(db) is None
    registration = folder / (".claude.json" if discovery == "named-profile" else ".mcp.json")
    _write_mcp(registration, _stdio(old_checkout / "src"))
    limit = provider.desktop_limit(db)
    assert limit and limit.reason == "legacy_launcher" and "1.18.2" in str(limit)
    registration.unlink()
    assert provider.desktop_limit(db) is None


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
    assert legacy_entries.find_startup_entries(db_path=tmp_path / "selected.db") == ()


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
    assert legacy_entries.find_startup_entries() == (entry,)
    settings.write_text(json.dumps({"enabledPlugins": {key: False}}))
    assert find_legacy_entries() == ()
    assert legacy_entries.find_startup_entries() == ()


def _independent_python(prefix: Path) -> tuple[Path, Path]:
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
    return python, site_packages


def test_independent_python_resolves_a_package_without_using_the_callers_editable_install(tmp_path, old_checkout):
    python, site_packages = _independent_python(tmp_path / "other Python")
    (old_checkout / "src").rename(site_packages)
    config = tmp_path / ".claude.json"
    _write_mcp(config, _stdio(command=str(python), env={"PYTHONNOUSERSITE": "1"}))

    entry, = find_legacy_entries()
    assert (entry.location, entry.kind, entry.code_root, entry.version) == (
        config, "package", site_packages.resolve(), "1.18.2",
    )
    assert str(python) in entry.update_command
    assert "-m pip install --upgrade" in entry.update_command


def test_source_installer_registration_selects_its_editable_package(tmp_path, old_checkout):
    python, site_packages = _independent_python(tmp_path / "source Python")
    site_packages.mkdir()
    (site_packages / "_editable_impl_ai_team_os.pth").write_text(str(old_checkout / "src"), encoding="utf-8")
    config = tmp_path / ".claude.json"
    _write_mcp(config, _stdio(command=str(python), env={"PYTHONNOUSERSITE": "1"}))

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


def test_startup_scan_distinguishes_same_version_released_and_locked_code(tmp_path, old_checkout):
    old_profile = tmp_path / "old profile"
    old_config = old_profile / ".claude.json"
    _write_mcp(old_config, _stdio(old_checkout / "src"))
    project = tmp_path / "current"
    current = other_install(project, "1.18.2")
    for name in ("pyproject.toml", "install.py"):
        (project / name).write_bytes((old_checkout / name).read_bytes())
    project_config = project / ".mcp.json"
    _write_mcp(project_config, _stdio(current))

    scan = {"config_dirs": (old_profile,), "source_roots": (project,), "db_path": tmp_path / "selected.db"}
    [legacy] = find_legacy_entries(**scan)
    assert legacy.location == old_config
    assert "--update" in legacy.update_command

    entries = {entry.location: entry for entry in legacy_entries.find_startup_entries(**scan)}

    assert entries[old_config] == legacy
    assert (entries[project_config].code_root, entries[project_config].kind, entries[project_config].version,
            entries[project_config].update_command) == (current.resolve(), "source", "1.18.2", "")
    assert legacy_entries.find_startup_entries(db_path=scan["db_path"]) == ()


def _configure_codex(home: Path, checkout: Path) -> Path:
    config = home / "config.toml"
    home.mkdir(parents=True)
    url = "http://127.0.0.1:39181"
    config.write_text(f'[mcp_servers.ai-team-os]\nurl = "{url}/mcp/"\n', encoding="utf-8")
    completed = subprocess.run(
        [sys.executable, str(checkout / "scripts/codex_runtime.py"), "configure", "--api-url", url,
         "--runtime-dir", str(home / "runtime"), "--codex-home", str(home)],
        env={**os.environ, "PYTHONPATH": str(checkout / "src"), "PYTHONNOUSERSITE": "1",
             "CODEX_HOME": str(home)}, cwd=home, capture_output=True, text=True, timeout=15, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return config


@pytest.mark.skipif(os.name != "posix", reason="The upstream Codex helper is supported on POSIX.")
@pytest.mark.parametrize("prelock", [False, True], ids=["locked", "released"])
def test_startup_scan_reads_a_real_codex_helper_registration(tmp_path, old_checkout, monkeypatch, prelock):
    if prelock:
        checkout = old_checkout
    else:
        checkout = tmp_path / "current"
        other_install(checkout, "1.18.2")
        (checkout / "pyproject.toml").write_bytes((old_checkout / "pyproject.toml").read_bytes())
        script = Path(__file__).resolve().parents[2] / "scripts" / "codex_runtime.py"
        (checkout / "scripts").mkdir()
        shutil.copy2(script, checkout / "scripts")
    home = tmp_path / "Codex Home"
    monkeypatch.setenv("CODEX_HOME", str(home))
    selected = tmp_path / "selected.db"
    monkeypatch.setenv("AITEAM_DB_PATH", str(selected))
    config = _configure_codex(home, checkout)
    saved = config.read_text(encoding="utf-8")

    [entry] = legacy_entries.find_startup_entries(db_path=selected)
    assert (entry.host, entry.version, entry.location, entry.code_root) == (
        "codex", "1.18.2", config, (checkout / "src").resolve(),
    )
    assert find_legacy_entries(db_path=selected) == ((entry,) if prelock else ())
    assert bool(entry.update_command) == prelock
    if prelock:
        assert "pull --ff-only" in entry.update_command

    assert legacy_entries.find_startup_entries(db_path=tmp_path / "other.db") == ()
    config.write_text(saved + "\nenabled = false\n", encoding="utf-8")
    assert legacy_entries.find_startup_entries(db_path=selected) == ()
    config.write_text(saved, encoding="utf-8")
    (home / "bin" / "aiteam-http-headers.py").unlink()
    assert legacy_entries.find_startup_entries(db_path=selected) == ()


@pytest.mark.skipif(os.name != "posix", reason="The plugin's relative python3 command on POSIX.")
def test_startup_scan_uses_the_release_plugin_path_and_its_selected_python(tmp_path, old_checkout, monkeypatch):
    from aiteam.runtime import import_roots

    profile = tmp_path / "relative Python profile"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(profile))
    site_root = tmp_path / "site-packages"
    site_root.mkdir()
    source = old_checkout / "src"
    (site_root / "_editable_impl_ai_team_os.pth").write_text(str(source), encoding="utf-8")
    monkeypatch.setattr(import_roots.site, "getsitepackages", lambda: [str(site_root)])
    python = tmp_path / "binary directory" / "python3"
    python.parent.mkdir()
    python.symlink_to(sys.executable)
    monkeypatch.setenv("PATH", str(python.parent) + os.pathsep + os.environ["PATH"])
    monkeypatch.setattr(import_roots.site, "getusersitepackages", lambda: str(tmp_path / "unused user site"))
    key = "ai-team-os@local-market"
    plugin = old_checkout / "plugin"
    (profile / "plugins").mkdir(parents=True)
    (profile / "plugins" / "installed_plugins.json").write_text(json.dumps({
        "plugins": {key: [{"scope": "user", "installPath": str(plugin), "version": "1.18.2"}]},
    }), encoding="utf-8")
    settings = profile / "settings.json"
    settings.write_text(json.dumps({"enabledPlugins": {key: True}}), encoding="utf-8")
    manifest = plugin / ".mcp.json"
    before = manifest.read_bytes()
    assert json.loads(before)["mcpServers"]["ai-team-os"]["command"] == python.name

    [entry] = legacy_entries.find_startup_entries()
    assert (entry.location, entry.code_root, entry.version) == (manifest, source.resolve(), "1.18.2")
    assert shlex.split(entry.update_command) == [
        str(python), str(old_checkout / "install.py"), "--update", "--config-dir", str(profile),
    ]
    assert find_legacy_entries() == (entry,)
    assert manifest.read_bytes() == before
    settings.write_text(json.dumps({"enabledPlugins": {key: False}}), encoding="utf-8")
    assert manifest.is_file()
    assert legacy_entries.find_startup_entries() == ()


def test_startup_scan_ignores_inactive_current_cc_registrations(tmp_path):
    source = other_install(tmp_path / "current", "1.18.2")
    selected = tmp_path / "data" / "selected.db"
    profiles = {
        "disabled": _stdio(source, enabled=False),
        "stdio-manual-url": _stdio(
            source, env={"PYTHONPATH": str(source), "AITEAM_API_URL": "http://127.0.0.1:39181"},
        ),
        "http-manual-url": {"type": "http", "url": "http://127.0.0.1:39181/mcp"},
        "other-db": _stdio(source, env={"PYTHONPATH": str(source), "AITEAM_DB_PATH": str(tmp_path / "elsewhere.db")}),
        "other-data-dir": _stdio(
            source, env={"PYTHONPATH": str(source), "AITEAM_DATA_DIR": str(tmp_path / "elsewhere")},
        ),
        "missing-python": _stdio(source, command=str(tmp_path / "unavailable" / Path(sys.executable).name)),
    }
    folders = [tmp_path / name for name in profiles]
    for folder, entry in zip(folders, profiles.values(), strict=True):
        _write_mcp(folder / ".claude.json", entry)
    project = tmp_path / "project"
    _write_mcp(project / ".mcp.json", _stdio(source, disabled=True))
    hooks_only = tmp_path / "hooks-only"
    hooks_only.mkdir()
    (hooks_only / "settings.json").write_text('{"hooks":{"SessionStart":[]}}', encoding="utf-8")

    assert legacy_entries.find_startup_entries(
        config_dirs=(*folders, hooks_only), source_roots=(project,), db_path=selected,
    ) == ()


def test_project_rejection_blocks_desktop_evidence_even_when_the_registration_is_still_on_disk(tmp_path, old_checkout):
    project = tmp_path / "rejected project"
    registration = project / ".mcp.json"
    _write_mcp(registration, _stdio(old_checkout / "src"))
    settings = project / ".claude" / "settings.local.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({
        "enableAllProjectMcpServers": True,
        "disabledMcpjsonServers": ["ai-team-os"],
    }), encoding="utf-8")

    [previous] = find_legacy_entries(source_roots=[project])
    assert previous.location == registration
    assert legacy_entries.find_startup_entries(source_roots=[project]) == ()

    settings.write_text('{"disabledMcpjsonServers":["another-server"]}', encoding="utf-8")
    assert legacy_entries.find_startup_entries(source_roots=[project]) == (previous,)
