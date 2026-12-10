"""The shared whole-file replace: the old file or the new one, never a temporary left behind."""

import pytest

from aiteam import atomic_write
from aiteam.atomic_write import write_text_atomically


@pytest.mark.parametrize("fsync", [False, True], ids=["plain", "fsync"])
def test_the_new_text_replaces_the_file_and_only_the_file_remains(tmp_path, monkeypatch, fsync):
    synced = []
    real_fsync = atomic_write.os.fsync
    monkeypatch.setattr(atomic_write.os, "fsync", lambda fd: (synced.append(fd), real_fsync(fd)))
    target = tmp_path / "state.json"
    target.write_text("old", encoding="utf-8")
    write_text_atomically(target, "新内容", fsync=fsync)
    assert target.read_text(encoding="utf-8") == "新内容"
    assert [path.name for path in tmp_path.iterdir()] == ["state.json"]
    assert bool(synced) is fsync


def test_a_failed_replace_keeps_the_old_file_and_removes_the_temporary(tmp_path, monkeypatch):
    target = tmp_path / "state.json"
    target.write_text("old", encoding="utf-8")

    def refuse(source, destination):
        raise OSError("disk full")

    monkeypatch.setattr(atomic_write.os, "replace", refuse)
    with pytest.raises(OSError):
        write_text_atomically(target, "new", fsync=True)
    assert target.read_text(encoding="utf-8") == "old"
    assert [path.name for path in tmp_path.iterdir()] == ["state.json"]
