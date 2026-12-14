"""Clients and SQLite agree on one file spelling, lock, and address record."""

from __future__ import annotations

import os

import pytest

from aiteam.database_path import AmbiguousDatabasePathError
from aiteam.runtime import registry
from aiteam.storage.connection import _default_db_url, sqlite_file
from aiteam.storage.local_service import hold_service_lock, publish_address, service_running


def test_alias_and_original_agree_before_the_database_has_been_created(tmp_path):
    from aiteam.runtime import center

    root = tmp_path / "data"
    root.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(root, target_is_directory=True)
    for same in (registry.same_database, center.same_database):
        assert same(root / "test.db", alias / "test.db")
        assert not same(root / "test.db", alias / "other.db")
    assert list(root.iterdir()) == []


def test_hard_link_to_registered_database_uses_its_original_file(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    database = root / "aiteam.db"
    database.touch()
    alias = tmp_path / "alias.db"
    monkeypatch.setenv("AITEAM_DATA_DIR", str(root))
    monkeypatch.setenv("AITEAM_DB_PATH", str(alias))

    with hold_service_lock(database):
        os.link(database, alias)
        publish_address(database, "http://127.0.0.1:8912")
        assert registry.selected_db() == database.resolve()
        assert sqlite_file(_default_db_url()) == database.resolve()
        assert registry.load(alias).url == "http://127.0.0.1:8912"
        assert service_running(alias)

    assert not service_running(alias)
    assert not (tmp_path / "alias.db.service.lock").exists()
    assert not (tmp_path / "api-runtime.json").exists()


def test_unregistered_hard_links_are_refused_before_sqlite_is_opened(tmp_path, monkeypatch):
    database = tmp_path / "aiteam.db"
    database.write_bytes(b"original")
    alias = tmp_path / "linked.db"
    os.link(database, alias)
    monkeypatch.setenv("AITEAM_DB_PATH", str(alias))

    with pytest.raises(AmbiguousDatabasePathError):
        _default_db_url()
    with pytest.raises(registry.RuntimeConflict) as caught:
        registry.selected_db()
    assert caught.value.reason == "ownership_unknown"
    assert set(tmp_path.iterdir()) == {database, alias}
    assert database.read_bytes() == b"original"


def test_relative_database_symlink_uses_the_same_service_and_file(tmp_path, monkeypatch):
    database = tmp_path / "data" / "aiteam.db"
    database.parent.mkdir()
    database.touch()
    alias = tmp_path / "alias.db"
    alias.symlink_to(database.relative_to(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AITEAM_DB_PATH", alias.name)

    with hold_service_lock(database):
        assert registry.selected_db() == database.resolve()
        assert sqlite_file(_default_db_url()) == database.resolve()
        assert service_running(alias)


def test_in_memory_sqlite_does_not_select_a_shared_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AITEAM_DB_PATH", ":memory:")
    assert sqlite_file(_default_db_url()) is None
    assert not list(tmp_path.iterdir())
    with pytest.raises(registry.RuntimeConflict) as caught:
        registry.selected_db()
    assert caught.value.reason == "unsupported_database_path"
