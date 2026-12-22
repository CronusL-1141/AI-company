"""Development source selection and read-only restart planning."""

import json
import sqlite3
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest
from testlib import FAKE_SESSION_ENV

from aiteam import runtime
from aiteam.api.contract import CONTRACT_WINDOW
from aiteam.paths import DATA_DIR_ENV
from aiteam.runtime import registry, restart
from aiteam.storage.schema_generation import READABLE_GENERATION, SCHEMA_GENERATION
from aiteam.types import RuntimeStatus

ROOT = Path(__file__).resolve().parents[2]


def test_real_import_dry_run_does_not_touch_service(tmp_path):
    db = tmp_path / "service.db"
    result = runtime.apply("restart", url="http://127.0.0.1:27166", source_root=str(ROOT), dry_run=True, db_path=db)

    assert result.ok, result
    assert result.detail["source_file"] == str(ROOT / "src/aiteam/api/app.py")
    assert result.port == result.detail["port"] == 27166
    assert result.detail["command"][:3] == [result.detail["interpreter"], "-m", "aiteam.runtime.serve"]
    assert result.detail["provider"]["code_root"] == str(ROOT / "src")
    assert result.detail["contract"] == CONTRACT_WINDOW.model_dump()
    assert not list(tmp_path.iterdir())


def test_preflight_child_holds_no_launching_session_env(tmp_path, monkeypatch):
    for name, value in FAKE_SESSION_ENV.items():
        monkeypatch.setenv(name, value)
    db = tmp_path / "service.db"
    child = Mock(wraps=subprocess.run)
    monkeypatch.setattr(restart.subprocess, "run", child)

    result = restart.preflight(str(ROOT), 27166, db_path=db)

    assert result["success"], result
    kwargs = child.call_args.kwargs
    env = kwargs["env"]
    assert not set(FAKE_SESSION_ENV) & env.keys()
    assert Path(env["AITEAM_DB_PATH"]) != db
    assert Path(env["AITEAM_DB_PATH"]).parent == Path(env[DATA_DIR_ENV]).resolve()
    assert kwargs["cwd"] == ROOT / "src"
    assert child.call_args.args[0][0] == result["provider"]["python"]
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(("generation", "supported"), [(READABLE_GENERATION, True), (READABLE_GENERATION + 1, False)],
                         ids=["readable", "later"])
def test_replacement_source_must_support_the_actual_database(tmp_path, generation, supported):
    db = tmp_path / "service.db"
    with sqlite3.connect(db) as connection:
        connection.execute("CREATE TABLE aiteam_schema (id INT PRIMARY KEY, generation INT, written_by TEXT)")
        connection.execute("INSERT INTO aiteam_schema VALUES (1, ?, 'newer-test-install')", (generation,))
    before = db.read_bytes()

    result = restart.preflight(str(ROOT), 27166, db_path=db)

    assert result["success"] is supported, result
    if not supported:
        assert result["error"] == "preflight_failed"
        assert "newer-test-install" in result["detail"]
    assert db.read_bytes() == before
    assert list(tmp_path.iterdir()) == [db]


def test_dry_run_uses_registered_provider_without_changing_record(tmp_path):
    url = "http://127.0.0.1:27166"
    db = tmp_path / "service.db"
    from aiteam.runtime import provider

    registered = provider.current()
    registry.save(db, RuntimeStatus(ok=True, state="stopped", provider=registered), configured_url=url)
    old = registry.snapshot(db)

    result = runtime.apply("restart", db_path=db, dry_run=True)

    assert result.ok, result
    assert result.detail["provider"] == registered.model_dump()
    assert registry.snapshot(db) == old


def test_invalid_source_fails_preflight(tmp_path):
    result = restart.preflight(str(tmp_path), 27166, db_path=tmp_path / "service.db")

    assert result["error"] == "preflight_failed"


def test_import_timeout_preserves_service(tmp_path, monkeypatch):
    monkeypatch.setattr(restart.subprocess, "run", Mock(side_effect=subprocess.TimeoutExpired("check", 20)))
    result = restart.preflight(str(ROOT), 27166, db_path=tmp_path / "service.db")

    assert result["error"] == "preflight_failed"
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("file_key", ["source_file", "launcher_file"])
def test_preflight_rejects_import_from_other_installation(file_key, tmp_path, monkeypatch):
    reported = {
        "source_file": str(ROOT / "src/aiteam/api/app.py"),
        "launcher_file": str(ROOT / "src/aiteam/runtime/serve.py"),
        "version": "1.20.0", "schema_generation": SCHEMA_GENERATION, "contract": CONTRACT_WINDOW.model_dump(),
    }
    reported[file_key] = str(tmp_path / Path(reported[file_key]).name)
    completed = subprocess.CompletedProcess([], 0, stdout=json.dumps(reported))
    monkeypatch.setattr(restart.subprocess, "run", Mock(return_value=completed))

    result = restart.preflight(str(ROOT), 27166, db_path=tmp_path / "service.db")

    assert result["error"] == "preflight_failed"
    assert "来源" in result["detail"]
