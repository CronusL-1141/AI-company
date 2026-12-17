from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from unit.desktop.payload_fixture import build_payload as _payload
from unit.desktop.payload_fixture import native_entry as _entry

from aiteam.desktop import layout, versions
from aiteam.desktop.layout import PackageError
from aiteam.services import managed_paths


@pytest.fixture(autouse=True)
def isolated_environment(tmp_path, monkeypatch):
    for name, path in {
        "HOME": "home", "USERPROFILE": "home", "AITEAM_DATA_DIR": "data",
        "DB_PATH": "data/unused.db", "AITEAM_DB_PATH": "data/unused.db",
        "CLAUDE_CONFIG_DIR": "claude", "CODEX_HOME": "codex",
    }.items():
        monkeypatch.setenv(name, str(tmp_path / path))


def _symlink(path: Path, target: Path, *, directory: bool = False) -> None:
    try:
        path.symlink_to(target, target_is_directory=directory)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows must permit symbolic link creation for this case")
        raise


@pytest.mark.parametrize(
    "target", ["aarch64-apple-darwin", "x86_64-apple-darwin", "x86_64-pc-windows-msvc", "x86_64-unknown-linux-gnu"],
)
def test_inspects_selected_package_without_writing(tmp_path, monkeypatch, target):
    monkeypatch.setattr(layout, "native_target", lambda: target)
    seed = tmp_path / "bundle"
    version = _payload(seed, "release-2")
    before = {path: path.stat().st_mtime_ns for path in seed.rglob("*")}

    assert versions.inspect_payload(seed) == version.resolve()
    assert {path: path.stat().st_mtime_ns for path in seed.rglob("*")} == before


@pytest.mark.parametrize(
    "defect", ["damaged-dashboard", "missing-materials", "missing-entry", "linked-entry", "wrong-entry-cpu",
               "wrong-python-cpu", "wrong-target", "linked-pointer"],
)
def test_inspection_refuses_damaged_or_incompatible_payload(tmp_path, defect):
    seed = tmp_path / "bundle"
    version = _payload(seed, "release-2")
    entry = layout.executable(seed, "aiteam-host")
    if defect == "damaged-dashboard":
        (version / "dashboard/assets/index.js").write_text("console.log(2)")
    elif defect == "missing-materials":
        (version / "materials/install.py").unlink()
    elif defect == "missing-entry":
        entry.unlink()
    elif defect == "linked-entry":
        entry.unlink()
        _symlink(entry, layout.executable(seed, "aiteam"))
    elif defect == "wrong-entry-cpu":
        _entry(entry, b"wrong CPU", wrong_arch=True)
    elif defect == "wrong-python-cpu":
        _entry(layout.interpreter(version), b"wrong CPU", wrong_arch=True)
    elif defect == "wrong-target":
        manifest = version / "build.json"
        build = json.loads(manifest.read_bytes())
        manifest.write_text(json.dumps({**build, "target": "elsewhere"}))
    else:
        pointer = seed / "CURRENT"
        pointer.rename(tmp_path / "pointer")
        _symlink(pointer, tmp_path / "pointer")

    with pytest.raises(PackageError):
        versions.inspect_payload(seed)


@pytest.fixture()
def upgrade(tmp_path):
    root, seed = tmp_path / "program", tmp_path / "bundle"
    _payload(root, "release-1")
    _payload(seed, "release-2")
    return root, seed


def _entries(root: Path) -> dict[str, bytes]:
    return {name: layout.executable(root, name).read_bytes() for name in layout.ENTRIES}


def test_windows_staging_replaces_the_versions_component(upgrade, monkeypatch):
    root, seed = upgrade
    original = versions._check_version
    checked = []

    def verify(version):
        checked.append(version)
        original(version)

    monkeypatch.setattr(versions, "os", SimpleNamespace(**(vars(os) | {"name": "nt"})))
    monkeypatch.setattr(versions, "_check_version", verify)
    destination = versions.stage(root, seed)
    staged, = [path for path in checked if path.is_relative_to(root) and path != destination]
    assert staged.parent.parent == root
    assert len(staged.parent.name) <= len("versions")
    assert staged.name == destination.name and not staged.parent.exists()


def test_stage_publishes_once_and_leaves_running_program_usable(upgrade, tmp_path):
    root, seed = upgrade
    old_entries = _entries(root)
    (root / "PREVIOUS").write_bytes(b"older\n")
    data = tmp_path / "data"
    data.mkdir()
    database = data / "unused.db"
    database.write_bytes(b"original table")
    abandoned = root / "versions/.desktop-stage-abandoned"
    abandoned.mkdir()
    (abandoned / "release-2.partial").write_bytes(b"partial copy")

    staged = versions.stage(root, seed)
    assert staged == root / "versions/release-2"
    inode = staged.stat().st_ino
    assert versions.stage(root, seed) == staged
    assert staged.stat().st_ino == inode
    assert layout.selected_version(root).name == "release-1"
    assert layout.check_version(layout.selected_version(root))["version"] == "1.2.3"
    assert (root / "PREVIOUS").read_bytes() == b"older\n"
    assert _entries(root) == old_entries
    assert database.read_bytes() == b"original table"
    assert (abandoned / "release-2.partial").read_bytes() == b"partial copy"


@pytest.mark.parametrize("changed", ["runtime", "launcher"])
def test_stage_refuses_same_build_with_different_bytes(upgrade, changed):
    root, seed = upgrade
    staged = versions.stage(root, seed)
    python = layout.interpreter(staged)
    original = python.read_bytes()
    if changed == "runtime":
        _entry(layout.interpreter(layout.selected_version(seed)), b"other Python")
    else:
        _entry(layout.executable(seed, "aiteam-app"), b"other launcher")

    with pytest.raises(PackageError, match="同名"):
        versions.stage(root, seed)
    assert python.read_bytes() == original
    assert layout.selected_version(root).name == "release-1"


def test_stage_accepts_an_identical_b2_installation(upgrade, tmp_path):
    root, _seed = upgrade
    original = layout.selected_version(root)
    # Use an independent copy of the legacy payload with only the B2 root launchers.
    matching = tmp_path / "matching"
    _payload(matching, original.name)
    before = set(original.iterdir())

    assert versions.stage(root, matching) == original
    assert set(original.iterdir()) == before


@pytest.mark.parametrize("external", [False, True])
def test_staging_runtime_links_are_confined_to_the_selected_runtime(upgrade, tmp_path, external):
    root, seed = upgrade
    python = layout.interpreter(layout.selected_version(seed))
    binary = tmp_path / "external-python" if external else python.with_name("python-real")
    python.rename(binary)
    relative = Path(os.path.relpath(binary, python.parent))
    _symlink(python, relative)

    if external:
        with pytest.raises(PackageError, match="链接"):
            versions.stage(root, seed)
        assert not (root / "versions/release-2").exists()
    else:
        installed = layout.interpreter(versions.stage(root, seed))
        assert installed.is_symlink()
        assert installed.resolve() == installed.with_name("python-real")
        assert installed.read_bytes() == binary.read_bytes()


@pytest.mark.parametrize("location", ["program", "versions", "build"])
def test_stage_refuses_linked_destination(upgrade, tmp_path, location):
    root, seed = upgrade
    outside = tmp_path / "unowned"
    if location == "program":
        root.rename(outside)
        link = root
    elif location == "versions":
        (root / "versions").rename(outside)
        link = root / "versions"
    else:
        outside.mkdir()
        link = root / "versions/release-2"
    _symlink(link, outside, directory=True)
    before = sorted(outside.rglob("*"))

    with pytest.raises(PackageError, match="链接"):
        versions.stage(root, seed)
    assert sorted(outside.rglob("*")) == before


def test_activate_recovers_between_pointer_writes_and_can_rollback(upgrade, monkeypatch):
    root, seed = upgrade
    staged = versions.stage(root, seed)
    previous = layout.selected_version(root)
    replace = os.replace

    def lose_power(source, target, **kwargs):
        if Path(target) == root / "CURRENT":
            raise OSError("interrupted before CURRENT rename")
        return replace(source, target, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", lose_power)
        with pytest.raises(PackageError):
            versions.activate(root, staged.name, previous.name)
    assert layout.selected_version(root) == previous
    assert layout.selected_version(root, previous=True) == previous

    versions.activate(root, staged.name, previous.name)
    versions.activate(root, staged.name, previous.name)
    assert layout.selected_version(root) == staged
    assert layout.selected_version(root, previous=True) == previous

    versions.activate(root, previous.name, staged.name)
    assert layout.selected_version(root) == previous
    assert layout.selected_version(root, previous=True) == staged
    assert layout.interpreter(staged).is_file()


def test_activate_refuses_third_current_and_leaves_both_markers_untouched(upgrade, tmp_path):
    root, seed = upgrade
    versions.stage(root, seed)
    other = tmp_path / "other-payload"
    _payload(other, "release-3")
    versions.stage(root, other)
    (root / "CURRENT").write_bytes(b"release-3\n")
    (root / "PREVIOUS").write_bytes(b"release-1\n")

    with pytest.raises(PackageError):
        versions.activate(root, "release-2", "release-1")
    assert (root / "CURRENT").read_bytes() == b"release-3\n"
    assert (root / "PREVIOUS").read_bytes() == b"release-1\n"


def test_activate_rejects_linked_marker(upgrade, tmp_path):
    root, seed = upgrade
    versions.stage(root, seed)
    marker = tmp_path / "mine"
    marker.write_bytes(b"external marker")
    _symlink(root / "PREVIOUS", marker)

    with pytest.raises(PackageError, match="链接"):
        versions.activate(root, "release-2", "release-1")
    assert marker.read_bytes() == b"external marker"
    assert layout.selected_version(root).name == "release-1"


def test_refresh_can_restore_original_entries_after_partial_first_upgrade(upgrade, monkeypatch):
    root, seed = upgrade
    old, new = _entries(root), _entries(seed)
    staged = versions.stage(root, seed)
    old_build = layout.selected_version(root).name
    versions.activate(root, staged.name, old_build)
    replace = os.replace

    def interrupted(source, target, **kwargs):
        if Path(target) == layout.executable(root, "aiteam-app"):
            raise OSError("interrupted between launcher renames")
        return replace(source, target, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", interrupted)
        with pytest.raises(PackageError):
            versions.refresh_launchers(root, staged.name)
    assert _entries(root) == {**old, "aiteam": new["aiteam"]}

    versions.activate(root, old_build, staged.name)
    assert versions.refresh_launchers(root, old_build) == []
    assert _entries(root) == old
    versions.activate(root, staged.name, old_build)
    assert versions.refresh_launchers(root, staged.name) == []
    assert _entries(root) == new


def test_windows_busy_launcher_keeps_old_entry_then_retries_from_staged_bytes(upgrade, tmp_path, monkeypatch):
    root, seed = upgrade
    old, new = _entries(root), _entries(seed)
    staged = versions.stage(root, seed)
    versions.activate(root, staged.name, "release-1")
    seed.rename(tmp_path / "removed-installer")
    replace = os.replace

    def sharing_violation(source, target, **kwargs):
        if Path(target) == layout.executable(root, "aiteam-app"):
            error = PermissionError("target executable is in use")
            error.winerror = 32
            raise error
        return replace(source, target, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(managed_paths, "WINDOWS", True)
        patch.setattr(managed_paths, "REPLACE_WAIT", 0.0)
        patch.setattr(os, "replace", sharing_violation)
        assert versions.refresh_launchers(root, staged.name) == ["aiteam-app"]
    assert _entries(root) == {**new, "aiteam-app": old["aiteam-app"]}
    assert layout.selected_version(root).name == "release-2"
    assert layout.selected_version(root, previous=True).name == "release-1"

    assert versions.refresh_launchers(root, staged.name) == []
    assert _entries(root) == new


def test_refresh_preflights_linked_root_entry_before_replacing_any(upgrade, tmp_path):
    root, seed = upgrade
    staged = versions.stage(root, seed)
    old = _entries(root)
    target = layout.executable(root, "aiteam-host")
    outside = tmp_path / "own-program"
    target.rename(outside)
    _symlink(target, outside)

    with pytest.raises(PackageError, match="链接"):
        versions.refresh_launchers(root, staged.name)
    assert target.is_symlink()
    assert _entries(root) == old


def test_failed_stage_discards_its_private_copy_and_can_retry(upgrade, monkeypatch):
    root, seed = upgrade
    original_dirs = set((root / "versions").iterdir())

    def disk_full(*args, **kwargs):
        raise OSError("copy interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "copyfileobj", disk_full)
        with pytest.raises(PackageError):
            versions.stage(root, seed)
    assert set((root / "versions").iterdir()) == original_dirs
    assert versions.stage(root, seed).is_dir()


def test_refresh_can_select_the_unchanged_b2_entries_before_switching_back(upgrade):
    root, seed = upgrade
    old = _entries(root)
    staged = versions.stage(root, seed)
    versions.activate(root, staged.name, "release-1")

    assert versions.refresh_launchers(root, "release-1") == []
    assert _entries(root) == old
    assert layout.selected_version(root).name == staged.name
