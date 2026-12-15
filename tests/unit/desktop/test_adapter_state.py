"""Desktop adapter state is per physical configuration, without changing any host program."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from aiteam.paths import api_url_for
from aiteam.types import AdapterTarget


def target(tmp_path: Path, host="codex", **extra):
    return AdapterTarget(host=host, root=tmp_path / "profile", program_root=tmp_path / "program",
                         version_dir=tmp_path / "program/versions/1", api_url=api_url_for(8312), **extra)


def test_a_stable_root_has_one_receipt_per_host_even_after_changing_the_program(tmp_path):
    from aiteam.desktop.adapter_state import read_state, write_state

    item = target(tmp_path)
    other = target(tmp_path, host="cc", global_config=tmp_path / "cc-settings.json")
    item.root.mkdir()
    item.program_root.mkdir()
    assert read_state(item) == {}
    assert not list(item.program_root.iterdir())
    write_state(item, {"operation": "test"})
    assert read_state(item.model_copy(update={"version_dir": tmp_path / "program/versions/2"})) == {"operation": "test"}
    assert read_state(other) == {}
    write_state(other, {"operation": "second"})
    write_state(item, {})
    assert read_state(other) == {"operation": "second"}
    assert read_state(item) == {}
    assert not list(item.root.iterdir())


def test_alias_does_not_lose_the_same_hosts_previous_settings(tmp_path):
    from aiteam.desktop.adapter_state import read_state, write_state

    item = target(tmp_path)
    item.program_root.mkdir()
    item.root.mkdir()
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(item.root, target_is_directory=True)
    except OSError:
        pytest.skip("creating links unavailable")
    write_state(item, {"previous": ["historical"]})
    assert read_state(item.model_copy(update={"root": alias})) == {"previous": ["historical"]}


def test_unreadable_or_linked_receipt_is_a_conflict_not_an_empty_profile(tmp_path):
    from aiteam.desktop.adapter_state import read_state, write_state
    from aiteam.desktop.layout import PackageError

    item = target(tmp_path)
    item.program_root.mkdir()
    write_state(item, {"phase": "started"})
    file, = item.program_root.rglob("*.json")
    file.write_text("not-json")
    with pytest.raises(PackageError):
        read_state(item)
    file.unlink()
    outside = tmp_path / "outside"
    outside.write_text("preserve")
    try:
        file.symlink_to(outside)
    except OSError:
        pytest.skip("creating links unavailable")
    with pytest.raises(PackageError):
        write_state(item, {"phase": "replacement"})
    assert outside.read_text() == "preserve"


def test_target_requires_the_host_specific_paths(tmp_path):
    with pytest.raises(ValidationError):
        target(tmp_path, "cc")
    with pytest.raises(ValidationError):
        target(tmp_path, global_config=tmp_path / "cc-settings.json")
    with pytest.raises(ValidationError):
        target(tmp_path, source_root=tmp_path / "source")
