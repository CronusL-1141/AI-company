"""Control a real v1.18.2 Codex API after updating the installation in place."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.integration.service_machine import RUNTIME, SOURCE, Machine, legacy_install, other_install
from tests.integration.service_machine import machine as machine  # noqa: F401 - pytest fixture
from tests.unit._data_dir_migration_fixtures import canonical_of, legacy_of

pytestmark = pytest.mark.skipif(os.name != "posix", reason="The released helper requires POSIX")


@dataclass
class Installation:
    machine: Machine
    source: Path
    folder: Path

    def run(self, *args: str) -> subprocess.CompletedProcess:
        env = self.machine.env("tmp-codex", pythonpath=self.source)
        # The migration must see the original directory through the real resolver.
        for key in ("AITEAM_DATA_DIR", "AITEAM_DB_PATH"):
            env.pop(key)
        return subprocess.run(
            [sys.executable, *args], cwd=self.machine.root, env=env,
            capture_output=True, text=True, timeout=90,
        )

    def helper(self, action: str) -> subprocess.CompletedProcess:
        script = self.source.parent / "scripts" / "codex_runtime.py"
        return self.run(str(script), action, "--api-url", self.machine.url, "--runtime-dir", str(self.folder))

    @property
    def receipt(self) -> Path:
        return self.folder / "api.json"

    @property
    def pid(self) -> int:
        return json.loads(self.receipt.read_bytes())["pid"]


def upgrade_in_place(machine: Machine) -> Installation:
    machine.register(machine.port)
    source = legacy_install(machine.root / "installed")
    install = Installation(machine, source, machine.root / "custom-runtime")
    started = install.helper("ensure")
    assert started.returncode == 0, started.stderr
    assert machine.wait_answering()["version"] == "1.18.2"
    assert machine.listeners() == {install.pid}
    assert not machine.service_record.exists()

    # Only replace files on disk, leaving the detached old API alive.
    source.rename(source.with_name("old-src"))
    other_install(machine.root / "candidate", "1.19.0").rename(source)
    for script in (RUNTIME, RUNTIME.with_name("codex_orca.py")):
        shutil.copy2(script, source.parent / "scripts")
    return install


def test_upgraded_helper_stops_its_pre_lock_api(machine):
    upgraded = upgrade_in_place(machine)
    status = upgraded.helper("status")
    assert status.returncode == 0, status.stderr
    report = json.loads(status.stdout)
    assert report["api_ready"] and report["api_owned"] and report["restart_required"]
    assert "请先更新原安装" not in report["message"]
    stopped = upgraded.helper("stop")
    assert stopped.returncode == 0, stopped.stderr
    assert not upgraded.receipt.exists()
    assert not machine.listeners()
    assert not machine.api_processes()


def test_busy_stop_names_the_matching_force_command(machine):
    install = Installation(machine, SOURCE, machine.root / "custom-runtime")
    started = install.helper("ensure")
    assert started.returncode == 0, started.stderr
    before = machine.listeners()
    member = machine.seed_busy_member()
    refused = install.helper("stop")
    assert refused.returncode != 0
    assert "aiteam service stop --force" in refused.stderr and "restart" not in refused.stderr
    assert machine.listeners() == before and install.receipt.exists()
    assert machine.member(member) == ("busy", "T-at-work")
    forced = machine.cli("service", "stop", "--force", "--json")
    assert forced.returncode == 0, forced.stdout + forced.stderr
    assert not machine.listeners()


def test_cli_restarts_a_verified_helper_after_upgrade(machine):
    upgraded = upgrade_in_place(machine)
    pid = upgraded.pid
    restarted = upgraded.run("-m", "aiteam", "service", "restart", "--json")
    assert restarted.returncode == 0, restarted.stdout + restarted.stderr
    health = machine.wait_answering()
    assert health["version"] == "1.19.0"
    assert health["pid"] != pid and machine.listeners() == {health["pid"]}
    assert health["db_path"] == str(machine.database)
    assert health["provider"]["code_root"] == str(upgraded.source)
    assert json.loads(machine.service_record.read_bytes())[machine.database.name]["pid"] == health["pid"]


def test_only_a_matching_receipt_and_installation_allow_takeover(machine):
    upgraded = upgrade_in_place(machine)
    original = json.loads(upgraded.receipt.read_bytes())
    args = ("service", "stop", "--force", "--json")
    def assert_protected(result, case):
        assert result.returncode == 1 and result.stdout, (case, result.stdout, result.stderr)
        assert json.loads(result.stdout)["reason"] == "managed", (case, result.stdout)
        assert machine.listeners() == {original["pid"]}

    # Even the intact receipt is not authority for another installation.
    assert_protected(machine.cli(*args), "other installation")
    invalid = {
        "pid": original["pid"] + 1,
        "created": original["created"] - 1,
        "uid": original["uid"] + 1,
        "command": original["command"] + ["--reload"],
        "target": "http://127.0.0.1:1",
        "launch_command": [*original["launch_command"][:5], "null", original["launch_command"][6]],
    }
    for field, value in invalid.items():
        upgraded.receipt.write_text(json.dumps({**original, field: value}))
        assert_protected(upgraded.run("-m", "aiteam", *args), field)
    moved = upgraded.receipt.with_suffix(".old")
    moved.write_text(json.dumps(original))
    upgraded.receipt.unlink()
    assert_protected(upgraded.run("-m", "aiteam", *args), "missing receipt")
    upgraded.receipt.symlink_to(moved)
    assert_protected(upgraded.run("-m", "aiteam", *args), "linked receipt")


def test_migration_recognizes_the_helper_before_moving_data(machine):
    legacy = legacy_of(machine.home)
    legacy.parent.mkdir(parents=True)
    machine.data.rename(legacy)
    machine.data = legacy
    with closing(sqlite3.connect(machine.database)) as db, db:
        db.execute("CREATE TABLE migration_probe (value TEXT)")
        db.execute("INSERT INTO migration_probe VALUES ('kept')")

    upgraded = upgrade_in_place(machine)
    pid = upgraded.pid
    preview = upgraded.run("-m", "aiteam.data_dir_migration", "--dry-run", "--json")
    assert preview.returncode == 0, preview.stdout + preview.stderr
    assert json.loads(preview.stdout)["api"]["stop"]["pids"] == [pid]
    assert machine.listeners() == {pid}
    applied = upgraded.run("-m", "aiteam.data_dir_migration", "--apply", "--json")
    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert json.loads(applied.stdout)["api"]["stop"]["stopped"] == [pid]
    health = machine.wait_answering()
    target = canonical_of(machine.home) / machine.database.name
    assert health["db_path"] == str(target)
    assert health["pid"] != pid and machine.listeners() == {health["pid"]}
    with closing(sqlite3.connect(f"file:{target}?mode=ro", uri=True)) as db:
        assert db.execute("SELECT value FROM migration_probe").fetchone() == ("kept",)
