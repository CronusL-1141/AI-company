"""A package keeps a single selected build and serves exactly that build's dashboard."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from aiteam import __version__


def test_registered_launcher_resolves_only_the_python_and_code_in_its_selected_build(package):
    from aiteam.desktop import layout

    root = package.parents[1]
    launcher = layout.executable(root, "aiteam")
    site = package / "python" / ("Lib" if os.name == "nt" else "lib/python3.12") / "site-packages"
    assert layout.launcher_code_root(launcher, "aiteam") == site
    assert layout.launcher_code_root(launcher, "aiteam-host") is None
    (site / "aiteam/__init__.py").unlink()
    assert layout.launcher_code_root(launcher, "aiteam") is None


def test_select_version_skips_previously_installed_builds(package):
    from aiteam.desktop import layout

    root = package.parents[1]
    (root / "PREVIOUS").write_text("0.9")
    assert layout.selected_version(root) == package
    (root / "CURRENT").write_text("missing")
    with pytest.raises(layout.PackageError, match="missing"):
        layout.selected_version(root)
    # Already started executables must stay on the version the launcher chose.
    assert layout.running_version() == package


def test_installer_and_rust_launcher_accept_the_same_portable_names():
    from aiteam.desktop.layout import valid_build_id

    names = json.loads(Path(__file__).with_name("launcher-build-ids.json").read_text(encoding="utf-8"))
    assert all(valid_build_id(name) for name in names["valid"])
    assert not any(valid_build_id(name) for name in names["invalid"])


@pytest.mark.parametrize("bad", ["", ".", "..", "a..", "1/abc", "A\\2", "x\ny", "a:9", ".hidden", "con.app",
                                "LPT9", "AUX", "current", "versions", "x" * 129], ids=str)
def test_damaged_pointer_cannot_select_another_program(package, bad):
    from aiteam.desktop import layout

    (package.parents[1] / "CURRENT").write_text(bad, encoding="utf-8")
    with pytest.raises(layout.PackageError):
        layout.selected_version(package.parents[1])


def test_partial_installation_environment_cannot_fall_back_to_source(package, monkeypatch):
    from aiteam.desktop import layout

    monkeypatch.delenv("AITEAM_DESKTOP_ROOT")
    with pytest.raises(layout.PackageError):
        layout.running_version()


def test_incomplete_or_wrong_build_cannot_be_activated(package):
    from aiteam.desktop import layout

    assert layout.check_version(package)["version"] == __version__
    (package / "build.json").write_text(json.dumps({"schema": 1, "build_id": "unexpected"}))
    with pytest.raises(layout.PackageError):
        layout.check_version(package)


def test_bundle_wins_over_source_plugin_and_cache_even_when_they_are_newer(package, sandbox):
    from aiteam.api.app import pick_dashboard_dist

    plugin = sandbox / "plugin"
    alternate = plugin / "dashboard-dist"
    (alternate / "assets").mkdir(parents=True)
    (alternate / "index.html").write_text("other")
    (alternate / "assets/other.js").touch()
    assert pick_dashboard_dist(sandbox, str(plugin), sandbox) == package / "dashboard"
    (package / "dashboard/assets/app.js").unlink()
    (package / "dashboard/assets/stale.js").touch()
    assert pick_dashboard_dist(sandbox, str(plugin), sandbox) is None


def test_source_only_operation_keeps_the_marketplace_selection(sandbox):
    from aiteam.api.app import pick_dashboard_dist

    (sandbox / "dashboard-dist").mkdir()
    (sandbox / "dashboard-dist/index.html").touch()
    assert pick_dashboard_dist(sandbox, str(sandbox), sandbox) == sandbox / "dashboard-dist"


def test_installer_requires_explicit_action_and_reuses_data_in_place(package, sandbox):
    from aiteam import paths
    from aiteam.desktop import install, layout

    app = sandbox / "application"
    app.touch()
    root = layout.user_root()
    with pytest.raises(layout.PackageError) as error:
        install.window_installation(app)
    assert error.value.reason == "setup_required"
    assert not root.exists()
    assert paths.resolve_data_dir().mode == "missing"
    assert install.window_installation(app, explicit=True) == root
    assert layout.selected_version(root).name == package.name
    assert paths.resolve_data_dir().mode == "canonical"
    assert install.window_installation(app) == root
    assert install.shell_path(root) == app
    assert not (root / paths.DB_NAME).exists()


def test_open_after_data_moved_never_reinitializes_the_old_location(package, sandbox):
    from aiteam import paths
    from aiteam.desktop import install, layout

    app = sandbox / "application"
    app.touch()
    root = install.window_installation(app, explicit=True)
    old = paths.os_data_dir()
    old.rename(sandbox / "原数据")
    for explicit in (False, True):
        with pytest.raises(layout.PackageError) as error:
            install.window_installation(app, explicit=explicit)
        assert error.value.reason == "missing_data_dir"
        assert not old.exists()
    assert layout.selected_version(root).name == package.name


def test_existing_data_stays_on_original_disk(package, sandbox, monkeypatch):
    from aiteam import paths
    from aiteam.desktop import install, layout

    app = sandbox / "application"
    app.touch()
    source = sandbox / "外置 硬盘"
    source.mkdir()
    db = source / "original.db"
    db.write_bytes(b"preserve me")
    monkeypatch.setenv("AITEAM_DB_PATH", str(db))
    monkeypatch.setenv("AITEAM_DATA_DIR", str(source))
    root = install.window_installation(app, explicit=True)
    monkeypatch.delenv("AITEAM_DB_PATH")
    monkeypatch.delenv("AITEAM_DATA_DIR")
    env = install.bound_environment(root)
    assert Path(env["AITEAM_DATA_DIR"]) == source
    assert Path(env["AITEAM_DB_PATH"]) == db
    assert db.read_bytes() == b"preserve me"
    assert not (root / paths.DB_NAME).exists()
    db.unlink()
    with pytest.raises(layout.PackageError, match="原"):
        install.bound_environment(root)


def test_copy_failure_does_not_publish_an_incomplete_install(package, sandbox, monkeypatch):
    from aiteam.desktop import install, layout

    app = sandbox / "application"
    app.touch()

    def interrupted(*args, **kwargs):
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(install.shutil, "copytree", interrupted)
        with pytest.raises((layout.PackageError, OSError)):
            install.window_installation(app, explicit=True)
    assert not (layout.user_root() / "CURRENT").exists()
    assert install.window_installation(app, explicit=True) == layout.user_root()


def test_changed_packaged_asset_blocks_install_before_creating_business_data(package, sandbox):
    from aiteam import paths
    from aiteam.desktop import install, layout

    app = sandbox / "application"
    app.touch()
    (package / "dashboard/assets/app.js").write_text("different")
    with pytest.raises(layout.PackageError, match="app.js"):
        install.window_installation(app, explicit=True)
    assert not layout.user_root().exists()
    assert paths.resolve_data_dir().mode == "missing"
