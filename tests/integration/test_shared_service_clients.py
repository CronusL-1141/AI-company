"""Client compatibility and upgrades across installations of the shared local service.

Copies of this checkout model alternate installations and in-place upgrades.
The frozen autostart exercises compatibility against the current API. The tagged
package also exercises what happens when the old launcher starts its own API.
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

import api_stand_in
import pytest

import aiteam
from aiteam.api.request_ledger import CONTRACTS, ROLLUP_EVENT
from aiteam.paths import API_CONTRACT
from tests.integration.install_box import archive
from tests.integration.service_machine import (
    COLD_START_SECONDS,
    FROZEN_V1_18_2_AUTOSTART,
    ROOT,
    StdioMCP,
    autostart,
    channel_messages,
    codex_helper,
    eventually,
    http,
    legacy_install,
    other_install,
    set_version,
    stop_process,
    wait_until,
)
from tests.integration.service_machine import machine as machine  # noqa: F401 - pytest fixture

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")

NEXT_VERSION = f"{aiteam.__version__}.post1"


def _create_task(machine, writer: StdioMCP, title: str) -> str:
    status, project = http(machine.port, "/api/projects",
                           payload={"name": "shared-service", "root_path": str(machine.root)})
    assert status == 201, project
    created = writer.call_tool("task_create", {"title": title, "project_id": project["data"]["id"]})
    assert created.get("success") is True, created
    return created["data"]["id"]


def test_client_outside_the_contract_window_is_refused_with_guidance(machine):
    """两种装法、接口不兼容: the service keeps running; the client outside the window is
    told so on every call; other clients are served."""
    api = machine.start_api()
    health = machine.wait_answering()
    assert "contract" in health, "the health response declares the contract window"
    current, oldest = health["contract"]["current"], health["contract"]["oldest_client"]
    for headers in ({"X-AITeam-Contract": str(oldest - 1)},
                    {"X-AITeam-Contract": str(current), "X-AITeam-Contract-Needs": str(current + 1)}):
        for _ in range(2):
            status, body = http(machine.port, "/api/teams", headers)
            assert status == 426, (headers, status, body)
            assert "contract_mismatch" in str(body), body
    assert http(machine.port, "/api/teams")[0] == 200  # an undeclared client
    assert http(machine.port, "/api/teams", {"X-AITeam-Contract": str(current)})[0] == 200
    assert machine.api_processes() == {api.pid}


def _hook_report(machine, hooks: Path, source: Path, session: str) -> None:
    """One tool call's PostToolUse through the send_event.py in *hooks*, as the host runs it."""
    event = {"session_id": session, "cwd": str(machine.root), "tool_name": "Bash",
             "tool_input": {"command": "echo contract"}, "tool_use_id": f"toolu-{session}"}
    proc = subprocess.run([sys.executable, str(hooks / "send_event.py"), "PostToolUse"], input=json.dumps(event),
                          capture_output=True, text=True, timeout=60, cwd=machine.root,
                          env=machine.env(f"tmp-{session}", pythonpath=source))
    assert proc.returncode == 0 and "[aiteam-hook]" not in proc.stderr, proc.stderr


def _receipts(machine, session: str) -> int:
    with closing(sqlite3.connect(f"file:{machine.database}?mode=ro", uri=True, timeout=30)) as connection:
        return connection.execute("SELECT COUNT(*) FROM hook_event_receipts WHERE session_id = ? "
                                  "AND completed_at IS NOT NULL", (session,)).fetchone()[0]


def _declarations(machine) -> dict[str, int]:
    """The contract declarations the request ledger rolled up into the database."""
    totals: dict[str, int] = {}
    with closing(sqlite3.connect(f"file:{machine.database}?mode=ro", uri=True, timeout=30)) as connection:
        for (data,) in connection.execute("SELECT data FROM events WHERE type = ?", (ROLLUP_EVENT,)):
            for name, count in json.loads(data).get(CONTRACTS, {}).items():
                totals[name] = totals.get(name, 0) + count
    return totals


def test_v1_18_2_clients_are_served_and_counted_as_undeclared(machine, tmp_path):
    """旧客户端（v1.18.2 不报接口代号，设计 4.6）: the release's own MCP server and hook
    entry, unchanged, reach a new service of another version and get their work done; a
    current client declares its generation. The old MCP server is told the service's
    address, so it only connects (design 4.4): this case is about the interface, and
    what a v1.18.2 autostart does to a service of another version is batch 4's. Read
    back from the database: the hook reports were handled, the tool call's message is
    there, and the ledger the service wrote at its exit counts both kinds of client."""
    old = archive("v1.18.2", tmp_path / "v1.18.2")
    api = machine.start_api(source=other_install(tmp_path / "service", NEXT_VERSION))
    assert machine.wait_answering()["version"] == NEXT_VERSION
    machine.register(machine.port)
    session = StdioMCP(machine, "tmp-old-mcp", source=old / "src",
                       env={"AITEAM_API_URL": f"http://127.0.0.1:{machine.port}"})
    try:
        session.initialize()
        sent = session.call_tool("channel_send", {"channel": "team:old-client", "message": "from v1.18.2",
                                                  "sender": "old", "project_id": "shared-service"})
        assert sent.get("success", True) is not False, sent
    finally:
        session.close()
    _hook_report(machine, old / "plugin" / "hooks", old / "src", "old-hook")
    _hook_report(machine, ROOT / "plugin" / "hooks", ROOT / "src", "new-hook")
    assert "from v1.18.2" in channel_messages(machine.port, "team:old-client")
    assert machine.api_processes() == {api.pid}
    assert machine.events("api.termination.requested") == []
    machine.stop_api(api)  # the ledger's last rollup is written on the way out
    assert (_receipts(machine, "old-hook"), _receipts(machine, "new-hook")) == (1, 1)
    declared = _declarations(machine)
    assert declared.get("undeclared|hook-or-mcp", 0) >= 3, declared  # the MCP's calls, the old hook's report
    assert declared.get(f"{API_CONTRACT}|hook-or-mcp", 0) >= 1, declared  # the current hook's report
    assert not any("refused" in name for name in declared), declared


def _install_of_generation(directory: Path, contract: int) -> Path:
    """This checkout's code at *directory*, same version, speaking interface contract
    *contract*: an installation of another generation. Returns its source root."""
    source = other_install(directory, aiteam.__version__)
    _set_contract(source, contract)
    return source


def _set_contract(source: Path, contract: int) -> None:
    core = source / "aiteam" / "hooks" / "hook_core.py"
    text = core.read_text(encoding="utf-8")
    assert text.count(f"\nAPI_CONTRACT = {API_CONTRACT}\n") == 1
    core.write_text(text.replace(f"\nAPI_CONTRACT = {API_CONTRACT}\n", f"\nAPI_CONTRACT = {contract}\n"),
                    encoding="utf-8")


@pytest.mark.parametrize("busy", [False, True], ids=["idle", "busy"])
def test_in_place_upgrade_across_a_contract_change(machine, tmp_path, busy):
    source = other_install(tmp_path / "same", aiteam.__version__)
    assert autostart(machine, "tmp-first", source=source).returncode == 0
    original = machine.wait_answering()["pid"]
    member = machine.seed_busy_member() if busy else None

    _set_contract(source, API_CONTRACT + 1)
    set_version(source, NEXT_VERSION)
    attempted = autostart(machine, "tmp-next", source=source)
    health = machine.wait_answering()
    if busy:
        assert machine.member(member) == ("busy", "T-at-work")
        assert machine.api_processes() == {original}
        assert "1 个会话在工作" in attempted.stderr, attempted.stderr
        assert not machine.events("api.termination.requested")
    else:
        assert attempted.returncode == 0, attempted.stderr
        assert health["pid"] != original and health["version"] == NEXT_VERSION, attempted.stderr
        assert health["contract"]["current"] == API_CONTRACT + 1
        assert machine.api_processes() == machine.listeners() == {health["pid"]}


def test_a_refused_session_is_told_to_update_and_restarts_nothing(machine, tmp_path):
    """Review of batch 3 (P1): a session one generation newer than the service. Its
    health check says the interface is incompatible and which side to update, without
    advising a restart; a restart without force cannot read whether members are at
    work, so it sends no shutdown. Read back: the same service process, the member still
    at work in the database."""
    api = machine.start_api()
    machine.register(machine.port)
    member = machine.seed_busy_member()
    newer = StdioMCP(machine, "tmp-newer", source=_install_of_generation(tmp_path / "newer", API_CONTRACT + 1))
    try:
        newer.initialize()
        health = newer.answer("os_health_check", {})
        restart = newer.answer("os_restart_api", {})
    finally:
        newer.close()
    assert health["status"] == "incompatible", health
    assert f"第 {API_CONTRACT + 1} 代" in health["hint"] and "os_restart_api" not in health["hint"], health
    assert restart["success"] is False and restart["error"] == "contract_mismatch", restart
    assert f"第 {API_CONTRACT + 1} 代" in restart["detail"], restart
    assert machine.api_processes() == {api.pid}
    assert machine.member(member) == ("busy", "T-at-work")


def test_a_session_refused_at_start_resolves_its_project_once_the_service_serves_it(machine, tmp_path):
    """Review of batch 3 (P1): a session that started while the service refused its
    contract answers every call with the service's line and sends nothing on; once a
    service of its generation answers, the session resolves its project before any call
    goes out. Read back from the database: the one message, written after the update,
    carries the project."""
    api = machine.start_api()
    machine.register(machine.port)
    project = machine.register_project()
    newer_install = _install_of_generation(tmp_path / "newer", API_CONTRACT + 1)
    channel = "team:contract-change"
    session = StdioMCP(machine, "tmp-newer", source=newer_install)
    try:
        session.initialize()
        refused = session.answer("channel_send", {"channel": channel, "message": "while refused"})
        assert f"第 {API_CONTRACT + 1} 代" in str(refused), refused
        assert session.answer("task_list_project", {}) == refused
        machine.stop_api(api)
        machine.start_api(source=newer_install)  # the service updated to the session's generation
        sent = session.answer("channel_send", {"channel": channel, "message": "after the update"})
        assert sent.get("success") is True, sent
        listed = session.answer("task_list_project", {})
        assert listed.get("success") is not False and "tool_error" not in listed, listed
    finally:
        session.close()
    assert machine.stored_messages(channel) == [("after the update", project)]


def test_installs_of_different_versions_share_the_service_without_replacing_it(machine, tmp_path):
    """两种装法、不同版本: the later session connects; nothing is terminated."""
    other = other_install(tmp_path / "other-install", NEXT_VERSION)
    first = StdioMCP(machine, "tmp-first", wait=COLD_START_SECONDS)
    second = None
    try:
        first.initialize()
        machine.wait_answering()
        service = machine.api_processes()
        assert len(service) == 1, service
        second = StdioMCP(machine, "tmp-second", source=other)
        second.initialize()
        assert machine.api_processes() == machine.listeners() == service
        assert machine.events("api.termination.requested") == []
        task = _create_task(machine, first, "seen by both installs")
        assert second.call_tool("task_status", {"task_id": task})["data"]["title"] == "seen by both installs"
        revised = second.call_tool("task_update", {"task_id": task, "status_note": "updated by the other install"})
        assert revised.get("success") is True, revised
        read = first.call_tool("task_status", {"task_id": task})
        assert read["data"]["status_note"] == "updated by the other install"
        status, stored = http(machine.port, f"/api/tasks/{task}")
        assert status == 200 and stored["data"]["status_note"] == "updated by the other install", stored
    finally:
        first.close()
        if second is not None:
            second.close()


def _switch_candidate(directory, generation):
    source = _install_of_generation(directory, generation)
    set_version(source, NEXT_VERSION)
    (source.parent / "pyproject.toml").write_text('[project]\nname = "ai-team-os"\n', encoding="utf-8")
    return source


def test_an_incompatible_stdio_install_reports_each_refusal_and_leaves_the_service_alone(machine, tmp_path):
    source = _switch_candidate(tmp_path / "future", API_CONTRACT + 1)
    writer = StdioMCP(machine, "tmp-owner", wait=COLD_START_SECONDS)
    guest = None
    try:
        writer.initialize()
        health = machine.wait_answering()
        task = _create_task(machine, writer, "owner still served")
        guest = StdioMCP(machine, "tmp-guest", source=source)
        guest.initialize()
        for _ in range(2):
            result = guest.call_tool("task_status", {"task_id": task})
            assert not result["success"] and result["_error_category"] == "contract_mismatch"
            assert "更新" in result["hint"] and health["version"] in result["hint"]
            assert result["contract"] == health["contract"]
            assert result["provider"] == health["provider"]
            assert writer.call_tool("task_status", {"task_id": task})["data"]["title"] == "owner still served"
        assert machine.api_processes() == machine.listeners() == {health["pid"]}
        assert len(machine.events("api.startup.begin")) == 1
        assert not machine.events("api.termination.requested") and not machine.events("api.shutdown.requested")

        # After an explicit upgrade, the same held client must query its project before its first write.
        upgrade = machine.cli("service", "restart", "--source-root", str(source.parent), "--json")
        assert upgrade.returncode == 0, upgrade.stdout
        active = machine.wait_answering()
        assert active["contract"]["current"] == API_CONTRACT + 1 and active["pid"] != health["pid"]
        sent = guest.call_tool("channel_send", {"channel": "team:after-upgrade", "message": "project verified"})
        assert sent.get("success", True), sent
        with closing(sqlite3.connect(machine.database.as_uri() + "?mode=ro", uri=True)) as connection:
            project, = connection.execute("SELECT project_id FROM tasks WHERE id = ?", (task,)).fetchone()
            messages = connection.execute(
                "SELECT content, project_id FROM channel_messages WHERE channel = ?", ("team:after-upgrade",),
            ).fetchall()
            assert project and messages == [("project verified", project)]
    finally:
        if guest is not None:
            guest.close()
        writer.close()


def test_incompatible_replacement_is_rejected_before_stopping_the_service(machine, tmp_path):
    assert autostart(machine, "tmp-original").returncode == 0
    original = machine.wait_answering()
    before = machine.service_record.read_bytes()
    source = _switch_candidate(tmp_path / "older-api", API_CONTRACT - 1)
    result = machine.cli("service", "restart", "--source-root", str(source.parent), "--json")
    assert result.returncode != 0, result.stdout
    status = json.loads(result.stdout)
    assert status["reason"] == "contract_mismatch" and "更新" in status["message"]
    assert machine.wait_answering()["pid"] == original["pid"]
    assert machine.service_record.read_bytes() == before
    assert not machine.events("api.shutdown.requested")


def test_upgraded_install_replaces_its_idle_service(machine, tmp_path):
    """同一份安装升级残留, idle: the next session of the upgraded install runs the new code."""
    install = other_install(tmp_path / "install", aiteam.__version__)
    assert autostart(machine, "tmp-first", source=install).returncode == 0
    machine.wait_answering()
    before = machine.api_processes()
    set_version(install, NEXT_VERSION)
    upgraded = autostart(machine, "tmp-next", source=install)
    assert upgraded.returncode == 0, upgraded.stderr
    assert machine.wait_answering().get("version") == NEXT_VERSION, upgraded.stderr
    after = machine.api_processes()
    assert len(after) == 1 and after == machine.listeners() and not after & before
    assert autostart(machine, "tmp-reused", source=install).returncode == 0
    assert machine.api_processes() == after
    assert {event["pid"] for event in machine.events("api.startup.complete")} == before | after


def test_upgraded_install_with_members_at_work_keeps_its_service(machine, tmp_path):
    """同一份安装升级残留, busy: the service stays, and the session says why."""
    installed, upgraded = "1.18.2", "1.18.2.post1"  # short enough for the notice line to show in full
    install = other_install(tmp_path / "install", installed)
    assert autostart(machine, "tmp-first", source=install).returncode == 0
    machine.wait_answering()
    before = machine.api_processes()
    member = machine.seed_busy_member()
    set_version(install, upgraded)
    result = autostart(machine, "tmp-next", source=install)
    assert result.returncode == 0, result.stderr
    assert machine.api_processes() == machine.listeners() == before
    assert machine.events("api.termination.requested") == []
    assert machine.member(member) == ("busy", "T-at-work")
    assert f"运行 {installed}" in result.stderr and "1 个会话在工作" in result.stderr
    assert "重开会话" in result.stderr and upgraded in result.stderr
    assert "aiteam service restart" in result.stderr and "--force" not in result.stderr
    # An MCP launcher's stderr may be hidden by the host. The same service must
    # also offer the upgrade notice to the hook, even after the update on disk.
    status, notice = http(machine.port, "/api/notices/pending", payload={
        "host": "cc", "event": "UserPromptSubmit", "session_id": "busy-upgrade",
        "facts": {"fallback_language": "zh", "config_dir": str(machine.home / ".claude")},
    })
    assert status == 200, notice
    assert "1 个会话" in notice["user_text"] and upgraded in notice["user_text"], notice
    assert machine.member(member) == ("busy", "T-at-work")


def test_a_fixed_helper_address_does_not_move_the_registered_service(machine):
    assert autostart(machine, "tmp-first").returncode == 0
    original = machine.wait_answering()["pid"]
    before = machine.service_record.read_bytes()
    fixed = api_stand_in.free_port()
    assert fixed not in (8000, machine.port)

    rejected = codex_helper(machine, fixed_port=fixed)
    assert rejected.returncode != 0, (rejected.stdout, rejected.stderr)
    assert machine.listeners(fixed) == set()
    assert machine.api_processes() == machine.listeners() == {original}
    assert machine.service_record.read_bytes() == before
    assert machine.port_file() == str(machine.port)
    assert machine.events("api.termination.requested") == []


def test_failed_source_preflight_keeps_the_current_install_running(machine, tmp_path):
    assert autostart(machine, "tmp-first").returncode == 0
    original = machine.wait_answering()["pid"]
    before = machine.service_record.read_bytes()
    broken = tmp_path / "missing-source"
    result = machine.cli("service", "restart", "--source-root", str(broken), "--force", "--json")
    assert result.returncode != 0, result.stdout
    assert machine.service_record.read_bytes() == before
    assert machine.api_processes() == machine.listeners() == {original}
    assert machine.events("api.termination.requested") == []


@pytest.mark.parametrize("tmpdir", ["same_tmpdir", "other_tmpdir"])
def test_v1_18_2_session_leaves_the_new_service_running(machine, tmp_path, tmpdir):
    """v1.18.2 客户端遇到新服务: it neither stops the service nor keeps a second one
    listening, and its tool calls reach the service. In another TMPDIR it may still run
    its startup once before failing to listen: the remaining risk the design accepts."""
    new = other_install(tmp_path / "new-install", NEXT_VERSION)
    assert autostart(machine, "tmp-new", source=new).returncode == 0
    assert machine.wait_answering()["version"] == NEXT_VERSION
    service = machine.api_processes()
    assert len(service) == 1, service
    assert machine.listeners() == service
    original_pid = next(iter(service))
    same_tmpdir = tmpdir == "same_tmpdir"
    assert (tmp_path / "tmp-new" / "aiteam-api.pid").read_text().strip() == str(original_pid)
    old = StdioMCP(machine, "tmp-new" if same_tmpdir else "tmp-old",
                   autostart_file=FROZEN_V1_18_2_AUTOSTART)
    try:
        old.initialize()
        assert service <= machine.api_processes(), "the v1.18.2 session stopped the service"
        assert machine.events("api.termination.requested") == []
        starts = machine.events("api.autostart.spawned", pid=old.process.pid)
        if same_tmpdir:
            assert starts == []
        else:
            assert len(starts) == 1 and starts[0]["port"] == machine.port, starts
            child = starts[0]["target_pid"]
            # This fixture runs the frozen launcher with the current API, which refuses the second open.
            wait_until(lambda: machine.events("api.lifecycle.failed", pid=child, exception_type="ServiceLockHeld"),
                       30, "the old launcher child to be refused")
            assert machine.events("api.service_lock.acquired", pid=child) == []
        assert eventually(lambda: machine.api_processes() == machine.listeners() == service, 30)
        sent = old.call_tool("channel_send", {"channel": "team:old-client", "message": "from v1.18.2",
                                              "sender": "old", "project_id": "shared-service"})
        assert sent.get("success", True) is not False, sent
    finally:
        old.close()
    assert "from v1.18.2" in channel_messages(machine.port, "team:old-client")


def _schema_and_tasks(machine):
    with closing(sqlite3.connect(f"file:{machine.database}?mode=ro", uri=True, timeout=30)) as db:
        generation = db.execute("PRAGMA schema_version").fetchone()[0]
        triggers = {
            name: (table, sql)
            for name, table, sql in db.execute("SELECT name, tbl_name, sql FROM sqlite_master WHERE type = 'trigger'")
        }
        tasks = db.execute("SELECT id, title, status FROM tasks ORDER BY id").fetchall()
        return generation, triggers, tasks


def _sync_trigger_definitions(machine, source: Path) -> tuple[set[str], dict[str, str]]:
    """Ask an installation which sync triggers it expects on the shared database's schema."""
    command = (
        "import json, sqlite3, sys\n"
        "from sqlalchemy import create_engine\n"
        "from aiteam.sync.changelog import expected_triggers\n"
        "from aiteam.sync.tables import SYNCED_TABLES\n"
        "engine = create_engine('sqlite://', creator=lambda: sqlite3.connect(sys.argv[1], uri=True))\n"
        "with engine.connect() as db:\n"
        "    print(json.dumps([sorted(SYNCED_TABLES), expected_triggers(db)]))\n"
    )
    listed = subprocess.run(
        [sys.executable, "-c", command, f"{machine.database.as_uri()}?mode=ro"],
        cwd=machine.root, env=machine.env("tmp-trigger-definitions", pythonpath=source),
        capture_output=True, text=True, timeout=60, check=True,
    )
    tables, triggers = json.loads(listed.stdout)
    return set(tables), triggers


def test_tagged_api_initializes_before_losing_the_bound_port(machine, tmp_path):
    """Another TMPDIR hides the PID. The actual old API can reset members before it loses the port.

    It drops change triggers for tables it does not sync and reinstalls earlier definitions
    where they differ. The next start of the current service restores all the triggers.
    """
    old_source = legacy_install(tmp_path / "v1.18.2")
    new = other_install(tmp_path / "new-install", NEXT_VERSION)
    assert autostart(machine, "tmp-new", source=new).returncode == 0
    service = machine.wait_answering()["pid"]
    current = StdioMCP(machine, "tmp-current", source=new)
    try:
        current.initialize()
        task = _create_task(machine, current, "survives the legacy initialization")
    finally:
        current.close()
    member = machine.seed_busy_member()
    before_generation, before_triggers, before_tasks = _schema_and_tasks(machine)
    assert machine.member(member) == ("busy", "T-at-work")
    _, current_sql = _sync_trigger_definitions(machine, new)
    legacy_tables, legacy_sql = _sync_trigger_definitions(machine, old_source)
    dropped = {
        name for name, (table, _) in before_triggers.items()
        if name in current_sql and table not in legacy_tables
    }
    rewritten = {
        name: legacy_sql[name] for name, (_, sql) in before_triggers.items()
        if name in current_sql and name in legacy_sql and legacy_sql[name] != sql
    }
    expected = {
        name: (table, rewritten.get(name, sql))
        for name, (table, sql) in before_triggers.items()
        if name not in dropped
    }
    # Each removed/restored trigger takes one DDL statement, and a rewrite takes a DROP and a CREATE.
    schema_steps = len(dropped) + 2 * len(rewritten)

    old = StdioMCP(machine, "tmp-legacy", source=old_source, autostart_file=FROZEN_V1_18_2_AUTOSTART)
    old_pid_file = tmp_path / "tmp-legacy" / "aiteam-api.pid"
    try:
        old.initialize()
        starts = machine.events("api.autostart.spawned", pid=old.process.pid)
        assert len(starts) == 1 and starts[0]["port"] == machine.port, starts
        child = starts[0]["target_pid"]
        wait_until(lambda: machine.events("api.startup.complete", pid=child), 30, "legacy API to initialize")
        assert eventually(lambda: machine.api_processes() == machine.listeners() == {service}, 30)
        assert old.call_tool("task_status", {"task_id": task})["data"]["id"] == task
        assert old_pid_file.read_text().strip() == str(child)
    finally:
        old.close()

    after_generation, after_triggers, after_tasks = _schema_and_tasks(machine)
    assert machine.member(member) == ("waiting", None)
    assert after_triggers == expected
    assert after_generation == before_generation + schema_steps
    assert after_tasks == before_tasks
    assert not old_pid_file.exists()
    assert machine.events("api.termination.requested") == []

    os.kill(service, signal.SIGTERM)
    assert eventually(lambda: not machine.api_processes(), 30)
    assert autostart(machine, "tmp-new", source=new).returncode == 0
    assert machine.wait_answering()["pid"] != service
    restored_generation, restored_triggers, restored_tasks = _schema_and_tasks(machine)
    assert restored_triggers == before_triggers
    assert restored_tasks == before_tasks
    assert restored_generation == after_generation + schema_steps


@pytest.mark.parametrize("cause", ["different-default", "health-timeout"])
def test_tagged_launcher_can_bind_a_second_port_without_the_compatibility_pid(machine, tmp_path, cause):
    old_source = legacy_install(tmp_path / "v1.18.2")
    new = other_install(tmp_path / "new-install", NEXT_VERSION)
    assert autostart(machine, "tmp-new", source=new).returncode == 0
    service = machine.wait_answering()["pid"]
    default = machine.port if cause == "health-timeout" else api_stand_in.free_port()
    assert default != 8000
    if cause == "health-timeout":
        stop_process(service)
    old = StdioMCP(machine, "tmp-legacy", source=old_source, autostart_file=FROZEN_V1_18_2_AUTOSTART,
                   default_port=default)
    try:
        old.initialize()
        starts = machine.events("api.autostart.spawned", pid=old.process.pid)
        assert len(starts) == 1, starts
        child, port = starts[0]["target_pid"], starts[0]["port"]
        assert port not in (8000, machine.port)
        if cause == "different-default":
            assert port == default
        assert machine.listeners() == {service} and machine.listeners(port) == {child}
        assert machine.api_processes() == {service, child}
        assert machine.port_file() == str(port)
        assert machine.events("api.startup.complete", pid=child)
        assert machine.events("api.termination.requested") == []
    finally:
        old.close()
        if cause == "health-timeout":
            os.kill(service, signal.SIGCONT)


def _desktop_connection(machine, source: Path) -> dict:
    # Exercise the real desktop connection, with an independent install and the same database.
    command = (
        "import json, sys\n"
        "from aiteam import paths\n"
        "paths.DEFAULT_API_PORT = int(sys.argv[1])\n"
        "from aiteam.desktop.connection import connect\n"
        "from aiteam.runtime import RuntimeConflict\n"
        "try:\n"
        "    status = connect('api')\n"
        "except RuntimeConflict as error:\n"
        "    print(json.dumps({'reason': error.reason, 'error': str(error)}))\n"
        "else:\n"
        "    print(status.model_dump_json())\n"
    )
    child = subprocess.run(
        [sys.executable, "-c", command, str(machine.port)], cwd=machine.root, timeout=60,
        env=machine.env("tmp-desktop", pythonpath=source), capture_output=True, text=True, check=True,
    )
    return json.loads(child.stdout)


def _persisted_service(machine) -> dict:
    record = subprocess.run(
        [sys.executable, "-I", "-c", "import json, sys; print(json.dumps(json.load(open(sys.argv[1], "
         "encoding='utf-8'))[sys.argv[2]]))", str(machine.service_record), machine.database.name],
        cwd=machine.root, env=machine.env("read-back"), capture_output=True, text=True, check=True, timeout=15,
    )
    return json.loads(record.stdout)


def _register_stdio(machine, source: Path) -> Path:
    registration = {
        "command": sys.executable, "args": ["-m", "aiteam.mcp.server"],
        "env": {"PYTHONPATH": str(source)},
    }
    config = machine.home / ".claude.json"
    config.write_text(json.dumps({"mcpServers": {"ai-team-os": registration}}), encoding="utf-8")
    return config


def test_unregistered_launcher_stays_in_charge_after_its_first_start_and_on_the_next_cold_open(machine, tmp_path):
    # Given another enabled installation, the first desktop open can only advise the user.
    other = other_install(tmp_path / "registered", NEXT_VERSION)
    desktop = other_install(tmp_path / "desktop", "1.19.0")
    config = _register_stdio(machine, other)
    registration = config.read_bytes()
    machine.register(machine.port)
    first = _desktop_connection(machine, desktop)
    assert first["reason"] == "unregistered_source", first
    assert "打开一次 Claude Code" in first["error"] and "desktop switch --to package" in first["error"]
    assert not machine.service_record.exists() and not machine.listeners() and not machine.api_processes()

    # Its original host establishes the provider. A later desktop connection reuses that process.
    session = StdioMCP(machine, "original-launcher", source=other)
    try:
        session.initialize()
        live = machine.wait_answering()
        status = _desktop_connection(machine, desktop)
        saved = _persisted_service(machine)
        assert status["pid"] == live["pid"] == saved["pid"] and not status["started"]
        assert machine.listeners() == {live["pid"]}
        assert Path(saved["provider"]["code_root"]) == other and saved["manager"] == "on_demand"

        # Once stopped, only that registered code can start again. The original host is left intact.
        os.kill(live["pid"], signal.SIGTERM)
        wait_until(lambda: not machine.api_processes() and not machine.listeners(), 30, "registered API exit")
        reopened = _desktop_connection(machine, desktop)
        current = _persisted_service(machine)
        assert reopened["started"] and reopened["pid"] != live["pid"]
        assert machine.listeners() == machine.api_processes() == {current["pid"]} == {reopened["pid"]}
        assert current["provider"] == saved["provider"]
        assert current["provider"] == {**machine.wait_answering()["provider"], "launcher": "aiteam.runtime.serve"}
        assert config.read_bytes() == registration
    finally:
        session.close()


def test_login_keepalive_service_is_neither_stopped_nor_duplicated_and_stays_paused(machine, tmp_path):
    # Exercise the managed launcher's actual service and the same registry used by the desktop login job.
    # The packaged job's enable/disable operation is exercised by desktop_resident_probe.
    from aiteam.runtime import provider, registry
    from aiteam.types import RuntimeStatus

    desktop = other_install(tmp_path / "desktop", NEXT_VERSION)
    db = machine.database
    record = RuntimeStatus(ok=True, state="stopped", manager="resident", provider=provider.current(),
                           url=machine.url, port=machine.port, db_path=str(db))
    registry.save(db, record, configured_url=machine.url)
    args = [sys.executable, "-m", "aiteam.runtime.serve", "--host", "127.0.0.1", "--port", str(machine.port)]
    env = {**machine.env("login"), "AITEAM_RUNTIME_MANAGER": "resident"}
    with (machine.root / "api-stderr.log").open("ab") as out:
        service = subprocess.Popen(args, env=env, cwd=machine.root, stdout=out, stderr=out)
    try:
        live = machine.wait_answering(service)
        assert live["manager"] == "resident" and live["pid"] == service.pid
        status = _desktop_connection(machine, desktop)
        assert status["pid"] == service.pid and not status["started"]
        assert autostart(machine, "new-client").returncode == 0
        assert machine.listeners() == machine.api_processes() == {service.pid}
        saved = _persisted_service(machine)
        assert saved["pid"] == service.pid
        assert saved["provider"] == {**live["provider"], "launcher": "aiteam.runtime.serve"}
        assert not machine.events("api.termination.requested")
    finally:
        machine.stop_api(service)

    # The manager has exited and explicitly left the user's pause in the database directory.
    registry.save(db, record.model_copy(update={"state": "paused", "paused": True}))
    assert _desktop_connection(machine, desktop)["reason"] == "paused"
    autostart(machine, "after-pause")
    assert not machine.listeners() and not machine.api_processes()
    assert _persisted_service(machine)["paused"] is True


def test_desktop_cold_open_leaves_a_stopped_legacy_registration_alone(machine, tmp_path):
    """M3②: a stopped pre-lock API can still be relaunched by its registered stdio command."""
    old_source = legacy_install(tmp_path / "registered")
    config = _register_stdio(machine, old_source)
    original = config.read_bytes()
    source = other_install(tmp_path / "desktop", NEXT_VERSION)
    old = StdioMCP(machine, "tmp-old", source=old_source, autostart_file=FROZEN_V1_18_2_AUTOSTART)
    try:
        old.initialize()
        assert machine.wait_answering()["version"] == "1.18.2"
        pid, = machine.listeners()
        os.kill(pid, signal.SIGTERM)
        wait_until(lambda: not machine.api_processes() and not machine.listeners(), 30, "old API exit")
        machine.register(machine.port)
        before = machine.database.read_bytes()
        assert not machine.service_record.exists()
        result = _desktop_connection(machine, source)
        assert config.read_bytes() == original
        assert result.get("reason") == "legacy_launcher", result
        assert "更新" in result["error"] and "1.18.2" in result["error"] and str(old_source) in result["error"]
        assert not machine.service_record.exists() and machine.database.read_bytes() == before
        assert not machine.listeners() and not machine.api_processes()
    finally:
        old.close()
