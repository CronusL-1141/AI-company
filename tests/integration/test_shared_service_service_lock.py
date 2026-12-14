"""7.2 cases of docs/shared-local-service-design.md that batch 2 makes pass.

Batch 2 is the API side: a service lock the API process takes before it opens the
database (one API per database, a loser exits without writing), a schema generation
gate (a database newer than the code is not started), and no member reset at
startup (reduction 3). Until it lands these fail and are marked strict xfail; the
batch that makes one pass drops its mark.

"Initialized the database" is read from the journals: ``api.startup.complete`` is
recorded once the lifespan startup, with every startup write, is done.
"""

from __future__ import annotations

import hashlib
import os
import signal
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest
from testlib import PARK_ON_GATE, release_together

from tests.integration.service_machine import (
    API_BOOT_GUARD_S,
    HELPER,
    RUNTIME,
    autostart,
    autostart_command,
    eventually,
)
from tests.integration.service_machine import machine as machine  # noqa: F401 - pytest fixture

pytestmark = [
    pytest.mark.skipif(os.name != "posix", reason="POSIX process groups"),
    pytest.mark.xfail(strict=True, raises=AssertionError,
                      reason="批 2：服务锁、结构代号闸、启动时不重置成员（减 3）"),
]

# The Codex helper, parked on the gate like the autostart drivers.
_HELPER_DRIVER = PARK_ON_GATE + (
    "import runpy\n"
    "gate, helper = sys.argv[1], sys.argv[2]\n"
    "park_on_gate(gate)\n"
    "sys.argv = [helper] + sys.argv[3:]\n"
    "try:\n"
    "    runpy.run_path(helper, run_name='__main__')\n"
    "except SystemExit:\n"
    "    pass\n"
)


def _existing_database_without_service(machine) -> None:
    """A database the API initialized once, with no service running now."""
    api = machine.start_api()
    machine.register(machine.port)
    machine.stop_api(api)


def test_api_started_by_hand_on_a_served_database_exits_without_writing(machine):
    """抢端口失败的进程: a second uvicorn on the same database, bypassing every launcher."""
    api = machine.start_api()
    member = machine.seed_busy_member()
    second = machine.launch_api(tmpdir="tmp-by-hand")
    assert eventually(lambda: second.poll() is not None, API_BOOT_GUARD_S), "the second API kept running"
    assert machine.member(member) == ("busy", "T-at-work")
    assert len(machine.events("api.startup.complete")) == 1
    assert machine.api_processes() == {api.pid}


def test_kill_9_releases_the_service_and_the_next_start_keeps_members_at_work(machine):
    """强杀恢复: the lock goes with the process; the next session starts a service that
    leaves the member at work as it was."""
    api = machine.start_api()
    machine.register(machine.port)
    member = machine.seed_busy_member()
    os.kill(api.pid, signal.SIGKILL)
    api.wait(timeout=30)
    started = autostart(machine, "tmp-next")
    assert started.returncode == 0, started.stderr
    machine.wait_answering()
    assert len(machine.api_processes() - {api.pid}) == 1
    assert machine.member(member) == ("busy", "T-at-work")


def test_starters_with_different_tmpdirs_initialize_the_database_once(machine, tmp_path):
    """临时目录不同: two sessions whose startup locks never meet start at the same instant."""
    _existing_database_without_service(machine)
    gate = tmp_path / "gate"
    release_together([autostart_command(machine, tmp_path / "tmp-a", gate),
                      autostart_command(machine, tmp_path / "tmp-b", gate)], gate, machine.env("tmp-drivers"))
    machine.wait_answering()
    assert eventually(lambda: len(machine.api_processes()) == 1, API_BOOT_GUARD_S), machine.api_processes()
    # The first boot above, and exactly one of the two now.
    assert len(machine.events("api.startup.complete")) == 2


def test_48_mixed_cold_starters_initialize_the_database_once(machine, tmp_path):
    """混合并发冷启动: 44 session startups over two TMPDIRs and 4 Codex helpers at once.
    The desktop entry joins when the unified runtime (batch 4) brings it to this branch."""
    _existing_database_without_service(machine)
    gate = tmp_path / "gate"
    url = f"http://127.0.0.1:{machine.port}"
    commands = [autostart_command(machine, tmp_path / f"tmp-{index % 2}", gate) for index in range(44)]
    commands += [[sys.executable, "-c", _HELPER_DRIVER, str(gate), str(HELPER), "--api-url", url,
                  "--runtime-script", str(RUNTIME), "--runtime-dir", str(tmp_path / "codex-runtime")]
                 for _ in range(4)]
    release_together(commands, gate, machine.env("tmp-drivers"))
    machine.wait_answering()
    assert eventually(lambda: len(machine.api_processes()) == 1, API_BOOT_GUARD_S), machine.api_processes()
    assert len(machine.events("api.startup.complete")) == 2


def _generation_column(database: Path) -> tuple[str, str]:
    """The table and column the schema generation is kept in (the design names a
    one-row metadata table, batch 2 names it)."""
    with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as connection:
        for (table,) in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'"):
            for column in connection.execute(f'PRAGMA table_info("{table}")'):
                if "generation" in column[1]:
                    return table, column[1]
    raise AssertionError("no schema generation column in the database")


def _snapshot(database: Path) -> tuple[str, int]:
    wal = database.with_name(database.name + "-wal")
    return hashlib.sha256(database.read_bytes()).hexdigest(), wal.stat().st_size if wal.exists() else 0


def test_database_newer_than_the_code_is_not_started_and_stays_unchanged(machine):
    """旧代码碰新库: the database's schema generation is above the code's."""
    api = machine.start_api()
    generation = machine.wait_answering().get("schema_generation")
    assert isinstance(generation, int), "the health response names the schema generation"
    machine.stop_api(api)
    table, column = _generation_column(machine.database)
    with closing(sqlite3.connect(machine.database)) as connection, connection:
        connection.execute(f'UPDATE "{table}" SET "{column}" = ?', (generation + 1,))
    before = _snapshot(machine.database)
    refused = machine.launch_api(tmpdir="tmp-older-code")
    assert eventually(lambda: refused.poll() is not None, API_BOOT_GUARD_S), "the older code started a service"
    assert refused.returncode != 0
    assert _snapshot(machine.database) == before
    assert "结构" in machine.stderr_tail()
