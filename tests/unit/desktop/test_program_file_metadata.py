"""Release names can be compared without reading binary content or traversing a link."""

import os
import stat

import pytest

from aiteam.services import managed_paths


def test_regular_metadata_checks_the_anchor_and_distinguishes_absence(tmp_path):
    folder = tmp_path / "program"
    folder.mkdir()
    entry = folder / "entry"
    assert managed_paths.metadata(tmp_path, entry) is None
    entry.write_bytes(b"123")
    assert managed_paths.metadata(tmp_path, entry).st_size == 3
    with pytest.raises(ValueError):
        managed_paths.metadata(folder, tmp_path / "sibling")


def test_only_archive_inspection_may_read_the_name_of_a_leaf_symlink(tmp_path):
    archive = tmp_path / "archive"
    archive.mkdir()
    (archive / "target").write_text("unchanged")
    alias = archive / "alias"
    folder = archive / "folder"
    try:
        alias.symlink_to("target")
        folder.symlink_to(tmp_path, target_is_directory=True)
    except OSError:
        if os.name == "nt":
            pytest.skip("Windows requires permission to create a symlink")
        raise
    with pytest.raises(managed_paths.LinkedPathError):
        managed_paths.metadata(tmp_path, alias)
    info, link = managed_paths.member_metadata(tmp_path, alias)
    assert stat.S_ISLNK(info.st_mode) and link == "target"
    for lookup in (managed_paths.metadata, managed_paths.member_metadata):
        with pytest.raises(managed_paths.LinkedPathError):
            lookup(tmp_path, folder / "archive/target")


def test_metadata_rejects_unknown_windows_reparse_points(tmp_path, monkeypatch):
    from types import SimpleNamespace

    entry = tmp_path / "other"
    original = os.lstat

    def lstat(path, **kwargs):
        if path == entry:
            return SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT,
                                   st_reparse_tag=0x9000001A)
        return original(path, **kwargs)

    monkeypatch.setattr(os, "lstat", lstat)
    for lookup in (managed_paths.metadata, managed_paths.member_metadata):
        with pytest.raises(managed_paths.LinkedPathError):
            lookup(tmp_path, entry)
