"""Identify the installation a local database uses to start its service."""

from __future__ import annotations

import logging
import sys
from pathlib import Path

import pytest

import aiteam
from aiteam.runtime import provider, registry
from aiteam.types import RuntimeProvider, RuntimeStatus


def _checkout(root: Path) -> Path:
    code = root / "src"
    package = code / "aiteam"
    (package / "runtime").mkdir(parents=True)
    (package / "api").mkdir()
    (package / "__init__.py").touch()
    (package / "api" / "app.py").touch()
    (package / "runtime" / "serve.py").touch()
    (root / "pyproject.toml").write_text('[project]\nname = "ai-team-os"\n', encoding="utf-8")
    return code


def test_current_reports_the_import_and_executable_not_the_working_directory(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AITEAM_BUILD_ID", "unrelated-client")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "other-installation"))

    current = provider.current()

    assert current.code_root == str(Path(aiteam.__file__).resolve().parents[1])
    assert current.python == str(Path(sys.executable).absolute())
    assert current.launcher == "aiteam.runtime.serve"


def test_another_installation_uses_the_registered_python_and_code(monkeypatch, tmp_path):
    registered_code = _checkout(tmp_path / "registered")
    explicit_code = _checkout(tmp_path / "explicit")
    registered_python = tmp_path / "registered-python"
    registered_python.write_bytes(b"")
    registered_python.chmod(0o755)
    registered = RuntimeProvider(kind="source", code_root=str(registered_code), python=str(registered_python))
    db = tmp_path / "database.sqlite"
    monkeypatch.setattr(
        registry, "load", lambda path: RuntimeStatus(ok=True, state="stopped", db_path=str(path), provider=registered),
    )

    assert provider.select(db) == registered
    explicit = provider.select(db, str(explicit_code.parent))
    assert explicit.code_root == str(explicit_code)
    assert explicit.python == str(Path(sys.executable).absolute())
    assert not provider.same(registered, explicit)


def test_removed_installation_is_replaced_but_existing_old_launcher_is_reported(monkeypatch, tmp_path, caplog):
    code = _checkout(tmp_path / "original")
    registered = RuntimeProvider(kind="source", code_root=str(code), python=sys.executable)
    db = tmp_path / "database.sqlite"
    monkeypatch.setattr(
        registry, "load", lambda path: RuntimeStatus(ok=True, state="stopped", db_path=str(path), provider=registered),
    )
    (code / "aiteam" / "runtime" / "serve.py").unlink()
    with pytest.raises(registry.RuntimeConflict) as error:
        provider.select(db)
    assert error.value.reason == "source_unavailable"

    (code / "aiteam").rename(tmp_path / "removed")
    with caplog.at_level(logging.WARNING):
        assert provider.same(provider.select(db), provider.current())
    assert str(code) in caplog.text


@pytest.mark.parametrize("missing", ["interpreter", "entry", "link"])
def test_a_damaged_installation_does_not_transfer_the_database(tmp_path, missing):
    code = _checkout(tmp_path / "installed")
    python = sys.executable
    if missing == "interpreter":
        python = str(tmp_path / "unavailable-python")
    elif missing == "entry":
        (code / "aiteam" / "__init__.py").unlink()
    else:
        code.rename(tmp_path / "disconnected")
        code.symlink_to(tmp_path / "offline", target_is_directory=True)
    database = tmp_path / "test.db"
    registered = RuntimeProvider(kind="source", code_root=str(code), python=python)
    registry.save(database, RuntimeStatus(ok=True, state="stopped", provider=registered))
    with pytest.raises(registry.RuntimeConflict) as caught:
        provider.select(database)
    assert caught.value.reason == "source_unavailable"
    assert registry.load(database).provider == registered
