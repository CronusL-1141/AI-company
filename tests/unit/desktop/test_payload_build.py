"""One built frontend and one pair of host adapter inputs in every candidate."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest


def write_dashboard(root: Path):
    (root / "assets").mkdir(parents=True)
    (root / "index.html").write_text('<script src="/assets/module.js"></script><link rel="stylesheet" '
                                     'href="/assets/app.css">')
    (root / "assets/module.js").write_bytes(b"alert(1)")
    (root / "assets/app.css").write_bytes(b"body{}")
    (root / "assets/font.woff2").write_bytes(b"font")
    (root / "assets/chunk.js").write_bytes(b"2")


@pytest.mark.parametrize("broken", ["assets/font.woff2", "assets/chunk.js", "index.html", "assets/app.css"])
def test_a_different_frontend_cannot_be_packaged(tmp_path, broken):
    from desktop.build import BuildError, checked_dashboard

    built = tmp_path / "built"
    shipped = tmp_path / "shipped"
    write_dashboard(built)
    shutil.copytree(built, shipped)
    assert checked_dashboard(built, shipped)
    (built / broken).write_bytes(b"mixed")
    with pytest.raises(BuildError):
        checked_dashboard(built, shipped)


def test_missing_and_extra_frontend_files_block_distribution(tmp_path):
    from desktop.build import BuildError, checked_dashboard

    built = tmp_path / "built"
    shipped = tmp_path / "shipped"
    write_dashboard(shipped)
    with pytest.raises(BuildError):
        checked_dashboard(built, shipped)
    shutil.copytree(shipped, built)
    (built / ".env").write_text("not a release asset")
    with pytest.raises(BuildError):
        checked_dashboard(built, shipped)


def test_manifest_is_verified_against_actual_payload(package):
    from desktop.build import BuildError, verify_resources, write_resources

    write_resources(package)
    verify_resources(package)
    stored = json.loads((package / "resources.json").read_text())
    assert "materials/install.py" in stored and "dashboard/index.html" in stored
    (package / "materials/install.py").write_text("changed")
    with pytest.raises(BuildError, match="install.py"):
        verify_resources(package)


def test_conflicting_build_id_is_rejected_before_any_assembly(tmp_path):
    from desktop.build import BuildError, build

    with pytest.raises(BuildError):
        build(target="aarch64-apple-darwin", build_id="../release", assets=tmp_path, dashboard=tmp_path,
              output=tmp_path / "program")
    assert not (tmp_path / "program").exists()


def test_only_the_launchers_enter_the_payload_root(tmp_path, monkeypatch):
    """rustc for Windows writes aiteam.pdb next to aiteam.exe. The update format allows no other root file."""
    from aiteam.desktop import layout
    from desktop import build

    def compile_with_debug_symbols(command, **_):
        output = Path(command[command.index("-o") + 1])
        output.write_bytes(b"launcher")
        output.with_suffix(".pdb").write_bytes(b"symbols")

    monkeypatch.setattr(build, "subprocess", SimpleNamespace(run=compile_with_debug_symbols))
    root = tmp_path / "payload"
    root.mkdir()
    build._launcher(root, "rustc")
    entries = [layout.executable(root, name) for name in layout.ENTRIES]
    assert sorted(root.iterdir()) == sorted(entries)
    assert {entry.read_bytes() for entry in entries} == {b"launcher"}
