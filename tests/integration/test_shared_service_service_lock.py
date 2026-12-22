"""7.2 cases of docs/shared-local-service-design.md that batch 2 makes pass.

Batch 2 is the API side: a service lock the API process takes before it opens the
database (one API per database, a loser exits without writing), a schema generation
gate (a database newer than the code is not started), and no member reset at
startup (reduction 3).

"Initialized the database" is read from the journals: ``api.startup.complete`` is
recorded once the lifespan startup, with every startup write, is done.
"""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
from compressed_rows import compress_rows, forms
from testlib import PARK_ON_GATE, release_together, script_module

from aiteam.storage.schema_generation import READABLE_GENERATION, SCHEMA_GENERATION
from tests.integration.service_machine import (
    API_BOOT_GUARD_S,
    COLD_START_SECONDS,
    HELPER,
    RUNTIME,
    SOURCE,
    StdioMCP,
    autostart,
    autostart_command,
    eventually,
    http,
)
from tests.integration.service_machine import machine as machine  # noqa: F401 - pytest fixture

file_state = script_module("sqlite_file_state").file_state

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")

# The Codex helper, parked on the gate like the autostart drivers.
_HELPER_DRIVER = PARK_ON_GATE + (
    "import runpy\n"
    "gate, helper = sys.argv[1], sys.argv[2]\n"
    "park_on_gate(gate)\n"
    "sys.argv = [helper] + sys.argv[3:]\n"
    "runpy.run_path(helper, run_name='__main__')\n"
)

_CLI_DRIVER = PARK_ON_GATE + (
    "park_on_gate(sys.argv[1])\n"
    "os.execv(sys.executable, [sys.executable, '-m', 'aiteam', 'service', 'start', '--json'])\n"
)

_DESKTOP_DRIVER = PARK_ON_GATE + (
    "from aiteam.desktop.connection import dashboard\n"
    "park_on_gate(sys.argv[1])\n"
    "result = dashboard()\n"
    "assert result['ok'] and result['url'] == f'{sys.argv[2]}/tasks', result\n"
)

_DESKTOP_API_DRIVER = PARK_ON_GATE + (
    "from aiteam.desktop.connection import connect\n"
    "park_on_gate(sys.argv[1])\n"
    "result = connect('api')\n"
    "assert result.ok and result.state == 'running' and result.url == sys.argv[2], result\n"
)

_READ_RUNNING_PROVIDER = """
import json, sys
from pathlib import Path

import psutil

record_path, database, pid = sys.argv[1:]
record = json.loads(Path(record_path).read_bytes())[database]
process = psutil.Process(int(pid))
print(json.dumps({"record": record, "created_at": process.create_time(), "command": process.cmdline(),
                  "code_root": process.environ()["PYTHONPATH"],
                  "same_interpreter": Path(process.exe()).samefile(psutil.Process().exe())}))
"""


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
    assert second.returncode != 0
    assert machine.member(member) == ("busy", "T-at-work")
    assert len(machine.events("api.startup.complete")) == 1
    assert machine.events("api.service_lock.acquired", pid=second.pid) == []
    assert machine.api_processes() == machine.listeners() == {api.pid}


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
    release_together([autostart_command(machine, tmp_path / "tmp-a", gate, wait=COLD_START_SECONDS),
                      autostart_command(machine, tmp_path / "tmp-b", gate, wait=COLD_START_SECONDS)],
                     gate, machine.env("tmp-drivers"))
    machine.wait_answering()
    assert eventually(lambda: len(machine.api_processes()) == 1, API_BOOT_GUARD_S), machine.api_processes()
    # The first boot above, and exactly one of the two now.
    assert len(machine.events("api.startup.complete")) == 2


def _mixed_cold_start(machine, tmp_path, *, desktop_driver: str = "") -> list[int]:
    """Release 48 startup callers together, with two temporary directories for stdio."""
    gate = tmp_path / "gate"
    stdio_count = 40 if desktop_driver else 44
    commands = [autostart_command(machine, tmp_path / f"tmp-{index % 2}", gate, wait=COLD_START_SECONDS)
                for index in range(stdio_count)]
    commands += [[sys.executable, "-c", _HELPER_DRIVER, str(gate), str(HELPER), "--api-url", machine.url,
                  "--runtime-script", str(RUNTIME), "--runtime-dir", str(tmp_path / "codex-runtime")]
                 for _ in range(4)]
    if desktop_driver:
        commands += [[sys.executable, "-c", _CLI_DRIVER, str(gate)] for _ in range(2)]
        commands += [[sys.executable, "-c", desktop_driver, str(gate), machine.url] for _ in range(2)]
    return release_together(commands, gate, machine.env("tmp-drivers"))


def _assert_single_initialization(machine, excluded_pid: int | None = None) -> int:
    service = machine.wait_answering()
    opened = {event["pid"] for event in machine.events("api.startup.begin")} - {excluded_pid}
    initialized = [event["pid"] for event in machine.events("api.startup.complete") if event["pid"] != excluded_pid]
    assert len(initialized) == 1, (opened, initialized)
    assert opened == machine.api_processes() == machine.listeners() == {initialized[0]}
    assert service["pid"] == initialized[0]
    assert machine.port_file() == str(machine.port)
    return initialized[0]


def test_48_mixed_cold_starters_initialize_the_database_once(machine, tmp_path):
    """44 stdio startups and 4 Codex helpers touch the database just once."""
    original = machine.start_api()
    machine.register(machine.port)
    machine.stop_api(original)

    assert _mixed_cold_start(machine, tmp_path) == [0] * 48
    _assert_single_initialization(machine, original.pid)


def test_48_cold_starters_including_cli_and_desktop_initialize_the_database_once(machine, tmp_path):
    """The real desktop and CLI entries share cold startup with stdio and the helper."""
    original = machine.start_api()
    machine.register(machine.port)
    member = machine.seed_busy_member()
    machine.stop_api(original)

    assert _mixed_cold_start(machine, tmp_path, desktop_driver=_DESKTOP_DRIVER) == [0] * 48
    _assert_single_initialization(machine, original.pid)
    assert machine.member(member) == ("busy", "T-at-work")
    assert machine.events("api.termination.requested") == []


def test_48_mixed_starters_register_the_provider_on_first_start(machine, tmp_path):
    """All four launch paths race on a new database and leave one verifiable owner."""
    # The compatibility hint supplies a safe default port for the CLI. The database
    # has no provider, service lock or runtime record before the race.
    machine.register(machine.port)
    assert not machine.database.exists() and not machine.service_record.exists()
    assert _mixed_cold_start(machine, tmp_path, desktop_driver=_DESKTOP_API_DRIVER) == [0] * 48
    pid = _assert_single_initialization(machine)

    started = machine.events("api.autostart.begin")
    assert len(started) == 40
    connected = {event["pid"]: event["target_pid"] for name in ("ready", "reused")
                 for event in machine.events(f"api.autostart.{name}")}
    assert {connected.get(event["pid"]) for event in started} == {pid}
    assert not machine.events("api.termination.requested")

    status, health = http(machine.port, "/api/health?task_count=true")
    assert status == 200 and health["db_path"] == str(machine.database)
    assert health["data_dir"] == str(machine.data) and health["task_count"] == 0
    assert health["pid"] == pid
    _assert_registered_provider(machine, pid, health["provider"])

    session = StdioMCP(machine, "tmp-after-first-start")
    try:
        session.initialize()
        projects = session.call_tool("project_list", {})
        assert projects["success"] and projects["data"] == [], projects
    finally:
        session.close()
    assert machine.listeners() == {pid}


def _assert_registered_provider(machine, pid: int, health_provider: dict) -> None:
    observed = subprocess.run(
        [sys.executable, "-c", _READ_RUNNING_PROVIDER, str(machine.service_record), machine.database.name, str(pid)],
        env=machine.env("tmp-record-reader"), cwd=machine.root, capture_output=True, text=True, timeout=15,
    )
    assert observed.returncode == 0, observed.stderr
    live = json.loads(observed.stdout)
    record = live["record"]
    assert (record["url"], record["pid"], record["created_at"]) == (machine.url, pid, live["created_at"])
    provider = record["provider"]
    assert provider == {**health_provider, "launcher": "aiteam.runtime.serve"}
    assert record["running_provider"] == provider
    assert provider["kind"] == "source" and Path(provider["code_root"]).samefile(SOURCE)
    assert Path(provider["code_root"]).samefile(live["code_root"])
    # Framework Python can enter a different executable than the launcher on macOS.
    assert Path(provider["python"]).samefile(sys.executable) and live["same_interpreter"]
    assert live["command"][1:7] == ["-m", provider["launcher"], "--host", "127.0.0.1", "--port", str(machine.port)]


def _service_terms(machine) -> list[tuple[str, str, int]]:
    """(from, to, pid) of every process that held the service lock: from the acquisition
    to the end of its lifecycle, the end open ("~") while it still runs."""
    ends = {}
    for name in ("api.shutdown.complete", "api.lifecycle.failed"):
        for event in machine.events(name):
            ends[event["pid"]] = event["timestamp"]
    return sorted((event["timestamp"], ends.get(event["pid"], "~"), event["pid"])
                  for event in machine.events("api.service_lock.acquired"))


def test_48_mixed_cold_starters_take_the_database_one_process_at_a_time(machine, tmp_path):
    """混合并发冷启动, what the service lock gives on its own: the processes that initialize
    the database do it one after another, never two at once; one API remains, and a
    member at work stays at work. (A single initialization in all: the case above.)"""
    api = machine.start_api()
    machine.register(machine.port)
    member = machine.seed_busy_member()
    machine.stop_api(api)
    _mixed_cold_start(machine, tmp_path)
    machine.wait_answering()
    assert eventually(lambda: len(machine.api_processes()) == 1, API_BOOT_GUARD_S), machine.api_processes()
    terms = _service_terms(machine)
    assert all(earlier[1] <= later[0] for earlier, later in zip(terms, terms[1:])), terms
    holders = {pid for _, _, pid in terms}
    assert {event["pid"] for event in machine.events("api.startup.complete")} <= holders
    assert machine.member(member) == ("busy", "T-at-work")


# Members of one team, so the reaper's stale-team rule leaves it alone: a Leader at work,
# and a member idle for three hours (a start used to set it offline).
_SEED_TEAM_AT_WORK = (
    "import asyncio, json\n"
    "from datetime import timedelta\n"
    "from aiteam.clock import utc_now\n"
    "from aiteam.storage.repository import StorageRepository\n"
    "async def main():\n"
    "    repo = StorageRepository()\n"
    "    team = await repo.create_team(name='restart-team', mode='coordinate')\n"
    "    leader = await repo.create_agent(team.id, 'Leader', 'leader', session_id='session-at-work')\n"
    "    await repo.update_agent(leader.id, status='busy', current_task='T-at-work')\n"
    "    idle = await repo.create_agent(team.id, 'reviewer', 'worker', session_id='session-idle')\n"
    "    await repo.update_agent(idle.id, status='waiting', last_active_at=utc_now() - timedelta(hours=3))\n"
    "    print(json.dumps([leader.id, idle.id]))\n"
    "asyncio.run(main())\n"
)


def _members(machine, ids: list[str]) -> list[tuple]:
    with closing(sqlite3.connect(f"file:{machine.database}?mode=ro", uri=True, timeout=30)) as connection:
        return [connection.execute("SELECT status, current_task, session_id FROM agents WHERE id = ?",
                                   (agent_id,)).fetchone() for agent_id in ids]


def test_a_restart_leaves_every_member_as_it_was(machine):
    """决定 5 (reduction 3): the service restarts while sessions work. The Leader stays
    busy on its task, the long-idle member stays waiting, both keep their session."""
    api = machine.start_api()
    seeded = subprocess.run([sys.executable, "-c", _SEED_TEAM_AT_WORK], cwd=machine.root,
                            env=machine.env("tmp-seed"), capture_output=True, text=True, timeout=120)
    assert seeded.returncode == 0, seeded.stderr
    ids = json.loads(seeded.stdout.strip().splitlines()[-1])
    before = _members(machine, ids)
    assert before == [("busy", "T-at-work", "session-at-work"), ("waiting", None, "session-idle")]
    machine.stop_api(api)
    machine.start_api(tmpdir="tmp-restarted")
    assert len(machine.events("api.startup.complete")) == 2
    assert _members(machine, ids) == before


def _generation_column(database: Path) -> tuple[str, str]:
    """The table and column the schema generation is kept in (the design names a
    one-row metadata table, batch 2 names it)."""
    with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as connection:
        for (table,) in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'"):
            for column in connection.execute(f'PRAGMA table_info("{table}")'):
                if "generation" in column[1]:
                    return table, column[1]
    raise AssertionError("no schema generation column in the database")


@pytest.mark.parametrize("keep_wal", [False, True], ids=["checkpointed", "in-wal"])
def test_database_newer_than_the_code_is_not_started_and_stays_unchanged(machine, keep_wal):
    """旧代码碰新库: the database's schema generation is above what the code reads."""
    api = machine.start_api()
    assert machine.wait_answering()["schema_generation"] == SCHEMA_GENERATION
    machine.stop_api(api)
    table, column = _generation_column(machine.database)
    with closing(sqlite3.connect(machine.database)) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA wal_autocheckpoint=0")
        before = file_state(machine.database)
        connection.execute(f'UPDATE "{table}" SET "{column}" = ?', (READABLE_GENERATION + 1,))
        connection.commit()
        if keep_wal:
            uncheckpointed = file_state(machine.database)
            assert uncheckpointed[machine.database.name] == before[machine.database.name]
            assert uncheckpointed[f"{machine.database.name}-wal"] is not None
            _assert_wrong_schema_refused(machine)
    if not keep_wal:
        _assert_wrong_schema_refused(machine)


def _record_calls(machine, *names: str) -> None:
    """Bash calls of one session, reported to the running API as its hooks do."""
    for name in names:
        call = {"session_id": "s-calls", "cwd": str(machine.root), "tool_name": "Bash", "tool_use_id": f"tu-{name}",
                "tool_input": {"command": f"echo {name} " + "the same words again " * 12}}
        for event in ({"hook_event_name": "PreToolUse"},
                      {"hook_event_name": "PostToolUse", "tool_response": {"stdout": f"{name} done " * 30}}):
            status, answer = http(machine.port, "/api/hooks/event", payload={**call, **event})
            assert status == 200, answer


def _listed_calls(machine) -> dict[str, tuple[str, str]]:
    """The session's calls as the API lists them, by name: what ran and what came back."""
    status, page = http(machine.port, "/api/sessions/s-calls/activities")
    assert status == 200, page
    return {call["input_summary"].split()[1]: (call["input_summary"], call["output_summary"]) for call in page["data"]}


def test_a_database_taken_back_from_the_release_that_compresses_serves_and_stays_at_its_generation(machine):
    """回退到本版: a later release raised the generation and stored some of the texts
    compressed. This one reads them, adds its own as text, and leaves the record as it was."""
    api = machine.start_api()
    machine.register_project()
    http(machine.port, "/api/hooks/event", payload={"hook_event_name": "SessionStart", "session_id": "s-calls",
                                                    "cwd": str(machine.root), "source": "startup"})
    _record_calls(machine, "one", "two")
    before = _listed_calls(machine)
    assert set(before) == {"one", "two"} and "one done" in before["one"][1]
    machine.stop_api(api)
    assert compress_rows(machine.database, every=2) == 2  # one call's input and output
    with closing(sqlite3.connect(machine.database)) as connection, connection:
        connection.execute("UPDATE aiteam_schema SET generation = ?, written_by = '1.99.0'", (READABLE_GENERATION,))

    for start in ("three", "four"):
        api = machine.start_api(tmpdir=f"tmp-{start}")
        assert machine.wait_answering()["schema_generation"] == READABLE_GENERATION
        _record_calls(machine, start)
        listed = _listed_calls(machine)
        assert {name: listed[name] for name in before} == before and f"{start} done" in listed[start][1]
        machine.stop_api(api)
        with closing(sqlite3.connect(machine.database)) as connection:
            assert connection.execute("SELECT generation, written_by FROM aiteam_schema").fetchall() == [
                (READABLE_GENERATION, "1.99.0")]
    assert forms(machine.database, "agent_activities", "input_summary") == {"blob": 1, "text": 3}


def _assert_wrong_schema_refused(machine) -> None:
    before = file_state(machine.database)
    refused = machine.launch_api(tmpdir="tmp-older-code")
    assert eventually(lambda: refused.poll() is not None, API_BOOT_GUARD_S), "the older code started a service"
    assert refused.returncode != 0
    assert file_state(machine.database) == before
    assert "结构" in machine.stderr_tail()


def test_the_service_records_where_it_answers_beside_its_database(machine):
    """服务记录: once it answers, the service publishes its address beside the database;
    the record outlives the service and its port file, so a launcher can tell a database
    that had an address from one that never did (reviews P1-3, P1-4 of batch 1)."""
    from aiteam.storage.local_service import published_address, service_record_path

    assert published_address(machine.database) is None
    api = machine.start_api()
    url = f"http://127.0.0.1:{machine.port}"
    assert eventually(lambda: published_address(machine.database) == url, 30), published_address(machine.database)
    entry = json.loads(service_record_path(machine.database).read_text(encoding="utf-8"))[machine.database.name]
    assert (entry["url"], entry["port"], entry["pid"]) == (url, machine.port, api.pid)
    assert machine.listeners() == {api.pid}
    machine.stop_api(api)
    (machine.data / "api_port.txt").unlink(missing_ok=True)
    assert published_address(machine.database) == url


@pytest.mark.parametrize(("option", "variables"), [
    (["--workers", "2"], {}),
    ([], {"UVICORN_WORKERS": "2"}),
], ids=["option", "uvicorn-variable"])
def test_uvicorn_workers_are_refused_before_the_database_is_opened(machine, option, variables):
    """多 worker: each worker would try to be the service. They are refused alike, before
    any opens the database, asked for on the command line or through uvicorn's own
    variable alike. The uvicorn installed here then stops (an older one restarts the
    refused workers: a remaining risk, design 4.3)."""
    with (machine.root / "api-stderr.log").open("ab") as stderr:
        workers = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "aiteam.api.app:create_app", "--factory", "--host", "127.0.0.1",
             "--port", str(machine.port), *option],
            cwd=machine.root, env={**machine.env("tmp-workers"), **variables}, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=stderr, start_new_session=True)
    assert eventually(lambda: workers.poll() is not None, API_BOOT_GUARD_S), "uvicorn kept its workers running"
    assert "2 个 worker" in machine.stderr_tail()
    assert not machine.database.exists()
    assert machine.events("api.startup.complete") == []
