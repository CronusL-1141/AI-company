"""Desktop candidates admit numbered betas; the public offer only admits stable releases."""

from pathlib import Path

import pytest

from aiteam.desktop import downloads
from desktop.release import manifest
from scripts import release_notes

ROOT = Path(__file__).resolve().parents[3]
BETA = "1.19.0-beta.12"


def test_beta_installer_names_and_targets_are_canonical():
    names = [item.filename(BETA) for item in downloads.INSTALLERS]
    assert names == [f"AI-Team-OS-{BETA}-{suffix}" for suffix in (
        "macos-arm64.dmg", "macos-x64.dmg", "windows-x64-setup.exe", "linux-deb.deb", "linux-rpm.rpm",
    )]
    assert len(downloads.TARGETS) == 4
    for target in downloads.TARGETS:
        assert downloads.package_filename(BETA, target) == f"AI-Team-OS-{BETA}-{target}.tar.xz"
    with pytest.raises(ValueError):
        downloads.package_filename(BETA, "../other")
    assert not downloads.complete({"tag_name": "v" + BETA, "assets": [
        {"name": name, "state": "uploaded", "size": 5} for name in downloads.names(BETA)
    ]})


@pytest.mark.parametrize("version", [
    None, 1, "1.2", "1.2.3rc1", "v1.2.3", "1.2.3-alpha.1", "1.2.3-beta", "1.2.3-beta.",
    "1.2.3-beta.0", "1.2.3-beta.01", "1.2.3-beta.1+test", "1.2.3-beta.１", "1.2.3-beta.1\n",
    "../1.2.3", "1.2.3/r", "1.02.3",
])
def test_bad_prerelease_is_rejected_before_using_it_in_a_path(version):
    with pytest.raises(ValueError):
        downloads.names(version)


def test_desktop_build_reads_all_five_version_files(tmp_path, monkeypatch):
    sites = release_notes.read_version_sites()
    assert len(sites) == 5
    for name, original in sites.items():
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text((ROOT / name).read_text(encoding="utf-8").replace(original, BETA), encoding="utf-8")
    monkeypatch.setattr(release_notes, "ROOT", tmp_path)
    assert manifest.checkout_version() == BETA
    for name in sites:
        path = tmp_path / name
        original = path.read_bytes()
        path.write_bytes(original.replace(BETA.encode(), b"1.19.0"))
        with pytest.raises(ValueError, match="version"):
            manifest.checkout_version()
        path.write_bytes(original)
