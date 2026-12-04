"""The one rule for OS writes and deletes in folders it manages (aiteam.services.managed_paths)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from aiteam.services import managed_paths as mp

POSIX_MODES = pytest.mark.skipif(os.name == "nt", reason="Windows keeps only the read-only bit of a mode, no umask")


def _mode(posix: int) -> int:
    """What stat reports for a file given ``posix``: Windows keeps only the owner's write bit (0o666 or 0o444)."""
    return posix if os.name != "nt" else 0o444 | (0o222 if posix & 0o200 else 0)


@pytest.fixture()
def tree(tmp_path: Path) -> tuple[Path, Path]:
    """A managed root with root/agents/builder.md, and a folder outside it."""
    root = tmp_path / "config"
    (root / "agents").mkdir(parents=True)
    (root / "agents" / "builder.md").write_text("os bytes\n", encoding="utf-8")
    outside = tmp_path / "dotfiles"
    outside.mkdir()
    return root, outside


def _link_folder_back(root: Path, outside: Path) -> Path:
    """Move root/agents away and link it back: every file keeps bytes, size and times."""
    moved = outside / "agents"
    os.rename(root / "agents", moved)
    (root / "agents").symlink_to(moved, target_is_directory=True)
    return moved


@pytest.mark.parametrize("where", ["leaf", "parent", "dangling"])
def test_a_link_at_any_level_below_the_root_is_found(tree, where) -> None:
    root, outside = tree
    target = root / "agents" / "builder.md"
    if where == "leaf":
        (outside / "builder.md").write_text("mine\n", encoding="utf-8")
        target.unlink()
        target.symlink_to(outside / "builder.md")
        expected = target
    elif where == "parent":
        _link_folder_back(root, outside)
        expected = root / "agents"
    else:
        target.unlink()
        target.symlink_to(outside / "gone.md")
        expected = target
    assert mp.find_link(root, target) == expected
    with pytest.raises(mp.LinkedPathError) as caught:
        mp.check(root, target)
    assert caught.value.link == expected and isinstance(caught.value, OSError)


def test_missing_levels_are_not_links_and_are_created_plain(tree) -> None:
    root, _outside = tree
    target = root / "skills" / "os-release" / "SKILL.md"
    assert mp.find_link(root, target) is None
    mp.write_bytes(root, target, b"new\n")
    assert target.read_bytes() == b"new\n" and not (root / "skills").is_symlink()


def test_moving_a_folder_away_and_linking_it_back_changes_the_chain_identity(tree) -> None:
    root, outside = tree
    target = root / "agents" / "builder.md"
    before = mp.chain_identity(root, target)
    stat_before = target.stat()
    _link_folder_back(root, outside)
    after = target.stat()
    assert (after.st_size, after.st_mtime_ns, after.st_ino) == (
        stat_before.st_size, stat_before.st_mtime_ns, stat_before.st_ino), "the followed file looks the same"
    assert mp.chain_identity(root, target) != before


def test_writes_deletes_backups_and_rmdir_never_reach_through_a_link(tree) -> None:
    root, outside = tree
    moved = _link_folder_back(root, outside)
    target = root / "agents" / "builder.md"
    for action in (lambda: mp.write_bytes(root, target, b"x\n"),
                   lambda: mp.copy_file(root, Path(__file__), target),
                   lambda: mp.unlink(root, target),
                   lambda: mp.backup(root, target, ".bak")):
        with pytest.raises(mp.LinkedPathError):
            action()
    assert mp.remove_empty_dir(root, root / "agents") is False
    assert sorted(p.name for p in moved.iterdir()) == ["builder.md"]
    assert (moved / "builder.md").read_text(encoding="utf-8") == "os bytes\n"


def test_plain_paths_are_written_backed_up_and_deleted(tree) -> None:
    root, _outside = tree
    target = root / "agents" / "builder.md"
    copy = mp.backup(root, target, ".bak-test")
    assert copy == root / "agents" / "builder.md.bak-test" and copy.read_text(encoding="utf-8") == "os bytes\n"
    mp.write_bytes(root, target, b"new\n", mode=0o600)
    assert target.read_bytes() == b"new\n" and target.stat().st_mode & 0o777 == _mode(0o600)
    mp.unlink(root, target)
    mp.unlink(root, copy)
    assert mp.remove_empty_dir(root, root / "agents") and not (root / "agents").exists()


def test_a_target_outside_the_root_is_a_programming_error(tree) -> None:
    root, outside = tree
    with pytest.raises(ValueError):
        mp.check(root, outside / "x.md")


@POSIX_MODES
def test_a_new_file_gets_the_umask_default_and_a_rewrite_keeps_the_mode(tree) -> None:
    """As a plain open() would: no 0600 temporary-file mode leaks into what is written."""
    import stat

    root, _outside = tree
    current = os.umask(0)
    os.umask(current)
    fresh = root / "agents" / "new.md"
    mp.write_bytes(root, fresh, b"new\n")
    assert stat.S_IMODE(fresh.stat().st_mode) == 0o666 & ~current
    existing = root / "agents" / "builder.md"
    existing.chmod(0o640)
    mp.write_bytes(root, existing, b"rewritten\n")
    assert stat.S_IMODE(existing.stat().st_mode) == 0o640
    mp.write_bytes(root, existing, b"again\n", mode=0o600)
    assert stat.S_IMODE(existing.stat().st_mode) == 0o600


def test_a_root_that_is_a_link_is_used_through_the_link(tree) -> None:
    """Maintainer ruling: the whole managed folder may live elsewhere; only the levels below are checked."""
    root, outside = tree
    linked_root = root.parent / "linked-config"
    linked_root.symlink_to(root, target_is_directory=True)
    target = linked_root / "agents" / "builder.md"
    assert mp.find_link(linked_root, target) is None
    mp.write_bytes(linked_root, target, b"through the root link\n")
    assert (root / "agents" / "builder.md").read_bytes() == b"through the root link\n"
    _link_folder_back(root, outside)
    assert mp.find_link(linked_root, target) == linked_root / "agents", "a link below the root is still the user's"


def test_repointing_a_root_link_changes_the_chain_identity(tree, tmp_path) -> None:
    root, _outside = tree
    other = tmp_path / "other-config" / "agents"
    other.mkdir(parents=True)
    (other / "builder.md").write_text("os bytes\n", encoding="utf-8")
    linked_root = tmp_path / "linked-config"
    linked_root.symlink_to(root, target_is_directory=True)
    target = linked_root / "agents" / "builder.md"
    before = mp.chain_identity(linked_root, target)
    linked_root.unlink()
    linked_root.symlink_to(other.parent, target_is_directory=True)
    assert mp.chain_identity(linked_root, target) != before


@POSIX_MODES
def test_content_never_lands_in_a_file_more_open_than_its_target(tree, monkeypatch) -> None:
    """Review round 9: a 0600 config or its backup is never, even briefly, a 0644 file with the content."""
    import shutil
    import stat

    root, _outside = tree
    secret = root / "agents" / "builder.md"
    secret.chmod(0o600)
    seen: list[int] = []
    real_fsync, real_copyfile = os.fsync, shutil.copyfile

    def fsync(fd):  # the content is written and flushed by now
        seen.append(stat.S_IMODE(os.fstat(fd).st_mode))
        return real_fsync(fd)

    def copyfile(source, destination, **kwargs):
        seen.append(stat.S_IMODE(os.stat(destination).st_mode))
        return real_copyfile(source, destination, **kwargs)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(shutil, "copyfile", copyfile)
    monkeypatch.setattr(mp.shutil, "copyfile", copyfile)
    mp.write_bytes(root, secret, b"rewritten secret\n")               # keeps 0600
    mp.write_bytes(root, root / "agents" / "new.md", b"x\n", mode=0o600)  # explicit 0600
    copy = mp.backup(root, secret, ".bak-test")                        # a copy of a 0600 file
    assert len(seen) == 3 and all(mode & 0o077 == 0 for mode in seen), [oct(mode) for mode in seen]
    assert stat.S_IMODE(copy.stat().st_mode) == 0o600


def test_a_circular_link_is_a_link_not_an_error(tree) -> None:
    """Review round 9: a link that points at itself is named like any link; nothing raises."""
    root, _outside = tree
    (root / "loop").symlink_to(root / "loop", target_is_directory=True)
    target = root / "loop" / "deeper" / "x.md"
    assert mp.find_link(root, target) == root / "loop"
    assert mp.chain_identity(root, target)  # stops at the link, no ELOOP
    with pytest.raises(mp.LinkedPathError):
        mp.write_bytes(root, target, b"x\n")


def test_a_read_only_file_can_be_backed_up_and_rewritten(tree) -> None:
    """Review round 10: copying a 0444 source into a 0444 temporary file failed; the copy keeps 0444."""
    import stat

    root, _outside = tree
    target = root / "agents" / "builder.md"
    target.chmod(0o444)
    copy = mp.backup(root, target, ".bak-test")
    assert copy.read_text(encoding="utf-8") == "os bytes\n" and stat.S_IMODE(copy.stat().st_mode) == 0o444
    mp.write_bytes(root, target, b"rewritten\n")
    assert target.read_bytes() == b"rewritten\n" and stat.S_IMODE(target.stat().st_mode) == 0o444


def test_without_fchmod_as_on_windows_python_3_12_writes_still_work(tree, monkeypatch) -> None:
    """Windows has no os.fchmod before 3.13, and os.open honours only the read-only bit there."""
    import stat

    root, _outside = tree
    monkeypatch.delattr(os, "fchmod", raising=False)
    target = root / "agents" / "builder.md"
    target.chmod(0o600)
    mp.write_bytes(root, target, b"rewritten\n")
    mp.write_bytes(root, root / "agents" / "new.md", b"x\n", mode=0o640)
    target.chmod(0o444)
    copy = mp.backup(root, target, ".bak-test")
    assert target.read_bytes() == b"rewritten\n" and copy.read_bytes() == b"rewritten\n"
    assert stat.S_IMODE((root / "agents" / "new.md").stat().st_mode) == _mode(0o640)
    assert stat.S_IMODE(copy.stat().st_mode) == 0o444


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_inspect_follow_reads_through_a_link_and_keeps_it_named(tmp_path) -> None:
    """Reads may follow a link, writes never do: ``follow`` fills the bytes, ``link`` stays set."""
    root, elsewhere = tmp_path / "root", tmp_path / "elsewhere"
    root.mkdir()
    elsewhere.mkdir()
    (elsewhere / "f").write_bytes(b"mine")
    (root / "f").symlink_to(elsewhere / "f")
    (root / "gone").symlink_to(tmp_path / "nothing")
    (root / "dir").symlink_to(elsewhere, target_is_directory=True)
    seen = mp.inspect(root, root / "f", follow=True)
    assert (seen.kind, seen.data, seen.link, seen.present) == ("linked", b"mine", root / "f", True)
    assert mp.inspect(root, root / "f").data == b""  # without follow nothing is read
    assert mp.inspect(root, root / "gone", follow=True).present is False
    assert (mp.inspect(root, root / "dir", follow=True).kind,
            mp.inspect(root, root / "dir" / "f", follow=True).data) == ("other", b"mine")
    assert mp.copy_state(seen, owned={"x"}, current="x", digest=lambda d: "x") == "linked"


def _junction(link: Path, target: Path) -> None:
    """A directory junction at ``link`` pointing at ``target`` (Windows; no privilege needed)."""
    import _winapi

    _winapi.CreateJunction(str(target), str(link))


@pytest.mark.skipif(os.name != "nt", reason="directory junctions exist only on Windows")
def test_a_directory_junction_below_the_root_is_a_link(tree) -> None:
    """c36421cc: lstat reports a junction as a plain folder, so the link rule missed it on Windows."""
    root, outside = tree
    moved = outside / "agents"
    os.rename(root / "agents", moved)
    _junction(root / "agents", moved)
    target = root / "agents" / "builder.md"
    assert mp.find_link(root, target) == root / "agents"
    assert mp.inspect(root, target).kind == "linked"
    with pytest.raises(mp.LinkedPathError):
        mp.write_bytes(root, target, b"through the junction\n")
    assert (moved / "builder.md").read_text(encoding="utf-8") == "os bytes\n"


def test_a_level_lstat_reports_as_a_junction_is_a_link(tree, monkeypatch) -> None:
    """The same rule on any platform: an lstat result tagged as a junction counts as a link."""
    import stat

    root, _outside = tree
    real_lstat = os.lstat

    class Junction:
        st_mode = stat.S_IFDIR | 0o755
        st_reparse_tag = 0xA0000003  # IO_REPARSE_TAG_MOUNT_POINT, as Windows reports it
        st_ino = 1

    def lstat(path, *args, **kwargs):
        return Junction() if Path(path) == root / "agents" else real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(mp.os, "lstat", lstat)
    assert mp.find_link(root, root / "agents" / "builder.md") == root / "agents"
    with pytest.raises(mp.LinkedPathError):
        mp.write_bytes(root, root / "agents" / "builder.md", b"x\n")


@pytest.mark.skipif(os.name != "nt", reason="POSIX replaces a file whoever has it open")
def test_a_target_another_process_holds_open_is_replaced_once_it_lets_go(tree) -> None:
    """Design L17: an entry stub or a virus scanner reading the file must not fail the write."""
    import threading

    root, _outside = tree
    target = root / "agents" / "builder.md"
    opened, release = threading.Event(), threading.Event()

    def hold() -> None:
        with open(target, "rb"):
            opened.set()
            release.wait(5)

    holder = threading.Thread(target=hold)
    holder.start()
    opened.wait(5)
    threading.Timer(0.3, release.set).start()
    mp.write_bytes(root, target, b"after the reader\n")
    holder.join(5)
    assert target.read_bytes() == b"after the reader\n"
    assert [p.name for p in target.parent.iterdir()] == ["builder.md"]  # no temporary file left


def test_windows_replace_retries_a_held_target_then_gives_up(tree, monkeypatch) -> None:
    """The Windows branch on any platform: PermissionError is retried until REPLACE_WAIT, then raised."""
    root, _outside = tree
    target = root / "agents" / "builder.md"
    clock = {"now": 0.0}
    real_replace = os.replace
    refusals = {"left": 3}

    def replace(source, destination):
        if refusals["left"]:
            refusals["left"] -= 1
            raise PermissionError(13, "held by another process", str(destination))
        real_replace(source, destination)

    def sleep(seconds: float) -> None:
        clock["now"] += seconds

    monkeypatch.setattr(mp, "WINDOWS", True)
    monkeypatch.setattr(mp.os, "replace", replace)
    monkeypatch.setattr(mp.time, "sleep", sleep)
    monkeypatch.setattr(mp.time, "monotonic", lambda: clock["now"])
    mp.write_bytes(root, target, b"third try\n")
    assert target.read_bytes() == b"third try\n" and 0 < clock["now"] < mp.REPLACE_WAIT

    refusals["left"] = 10_000
    with pytest.raises(PermissionError):
        mp.write_bytes(root, target, b"never\n")
    assert target.read_bytes() == b"third try\n"
    assert [p.name for p in target.parent.iterdir()] == ["builder.md"]
