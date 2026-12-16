"""Source pinning is scoped to the serving process and preserves Python's lazy imports."""

import importlib
import os
import sys
from types import ModuleType

import pytest

from aiteam.runtime import source_snapshot


@pytest.fixture
def package(tmp_path, monkeypatch):
    root = tmp_path / "example_service"
    root.mkdir()
    (root / "__init__.py").touch()
    (root / "cold.py").write_text("value = 'old'\n")
    (root / "optional.py").write_text("raise AssertionError('must stay lazy')\n")
    monkeypatch.setattr(source_snapshot, "_ROOT", root)
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.import_module(root.name)
    try:
        yield root
    finally:
        for name in tuple(sys.modules):
            if name == root.name or name.startswith(root.name + "."):
                sys.modules.pop(name)


async def test_new_deleted_and_replaced_sources_do_not_mix(package):
    original = sys.meta_path.copy()
    async with source_snapshot.serving("api"):
        assert source_snapshot.update_hint() is None
        assert "example_service.cold" not in sys.modules
        (package / "cold.py").touch()
        assert source_snapshot.update_hint() is None
        (package / "cold.py").unlink()
        assert importlib.import_module("example_service.cold").value == "old"
        (package / "added.py").write_text("value = 'new'\n")
        with pytest.raises(ModuleNotFoundError, match="重启"):
            importlib.import_module("example_service.added")
        assert "重启" in source_snapshot.update_hint()
    assert sys.meta_path == original
    assert source_snapshot.update_hint() is None
    assert importlib.import_module("example_service.added").value == "new"


async def test_caller_can_still_inject_a_lazy_module_double(package, monkeypatch):
    async with source_snapshot.serving("stdio"):
        fake = ModuleType("example_service.optional")
        monkeypatch.setitem(sys.modules, fake.__name__, fake)
        assert importlib.import_module(fake.__name__) is fake


async def test_a_changed_source_with_the_same_size_and_mtime_is_not_executed(package):
    async with source_snapshot.serving("api"):
        cold = package / "cold.py"
        before = cold.stat()
        cold.write_text("value = 'new'\n")
        os.utime(cold, ns=(before.st_atime_ns, before.st_mtime_ns))
        assert importlib.import_module("example_service.cold").value == "old"
        assert source_snapshot.update_hint()


async def test_an_unreadable_source_neither_stops_the_service_nor_counts_as_an_update(package):
    # Emacs keeps a dangling link named after the file beside every unsaved edit.
    lock = package / ".#cold.py"
    lock.symlink_to("someone@host.1:2")
    (package / "folder.py").mkdir()
    async with source_snapshot.serving("api"):
        assert source_snapshot.update_hint() is None
        lock.unlink()
        assert source_snapshot.update_hint() is None
        lock.symlink_to("someone@host.1:2")
        assert source_snapshot.update_hint() is None
        (package / "cold.py").write_text("value = 'new'\n")
        assert source_snapshot.update_hint()
