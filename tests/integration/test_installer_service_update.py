"""Source installer updates against a real service and an isolated user home."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import site
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import anyio
import psutil
import pytest
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from tests.integration.install_box import archive
from tests.integration.service_machine import AUTOSTART_DRIVER, ROOT, Machine, http, set_version, wait_until
from tests.integration.service_machine import machine as machine  # noqa: F401 - pytest fixture

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX process and listener inspection")

INSTALLER_ARGS = ("install.py", "--update", "--offline", "--no-migrate-data")
LEGACY_VERSION = "1.18.2"
UPGRADED_VERSION = "1.19.0"
NEXT_RUNTIME_VERSION = "1.19.1"
CHECKOUT_PARTS = ("src/aiteam", "plugin", "scripts", "install.py", "pyproject.toml")
RELEASED_UPDATER_DRIVER = (
    "from pathlib import Path\n"
    "import runpy, sys\n"
    "updater, checkout = sys.argv[1:]\n"
    "runpy.run_path(updater)['run_update'](Path(checkout), migrate_data=False, offline=True)\n"
)
BUSY_MEMBER_DRIVER = """
import asyncio
from aiteam.storage.repository import StorageRepository

async def seed():
    repo = StorageRepository()
    team = await repo.create_team('installer-update-team', 'coordinate', config={'kind': 'session'})
    agent = await repo.create_agent(team.id, 'Leader', 'leader')
    await repo.update_agent(agent.id, status='busy', current_task='T-at-work')
    print(team.id, agent.id)

asyncio.run(seed())
"""
REFRESH_EDITABLE_DRIVER = """
import sys
from pathlib import Path

from aiteam.runtime import import_roots, installer

checkout, marker = map(Path, sys.argv[1:3])
source = checkout / 'src'
record = import_roots.before_pip(source)
assert record == (str(marker.parent), marker.stat().st_ctime_ns), record
assert marker.read_text(encoding='utf-8') == f'{source}\\n'
marker.write_text(f'{source}\\n', encoding='utf-8')
assert marker.stat().st_ctime_ns > int(sys.argv[3])
sys.exit(installer.main(checkout, [], previous=record))
"""


def _installer_env(machine: Machine, checkout: Path, *, editable: bool = False) -> dict[str, str]:
    (machine.home / ".claude").mkdir(exist_ok=True)
    bin_dir = machine.root / "bin"
    if not bin_dir.exists():
        bin_dir.mkdir()
        for name in ("ps", "lsof"):
            if executable := shutil.which(name, path="/usr/bin:/bin:/usr/sbin:/sbin"):
                (bin_dir / name).symlink_to(executable)
    env = machine.env("tmp-installer", pythonpath=checkout / "src")
    env.update(PATH=str(bin_dir), PIP_NO_INDEX="1", PIP_DRY_RUN="1", PIP_CONFIG_FILE=os.devnull,
               PYTHONUSERBASE=str(machine.home / "userbase"))
    if editable:
        del env["PYTHONPATH"]
        del env["PYTHONNOUSERSITE"]
    return env


def _installer_python(*, editable: bool) -> Path:
    # A source installation uses the base Python even when pytest runs in a venv.
    return Path(sys._base_executable if editable else sys.executable)


def _run(machine: Machine, checkout: Path, *args: str, editable: bool = False, cwd: Path | None = None) -> str:
    env = _installer_env(machine, checkout, editable=editable)
    result = subprocess.run([_installer_python(editable=editable), *args], cwd=cwd or checkout, env=env,
                            capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    return output


def _copy_checkout(destination: Path, version: str) -> Path:
    for name in CHECKOUT_PARTS:
        src, dst = ROOT / name, destination / name
        if src.is_dir():
            shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__"))
        else:
            shutil.copy2(src, dst)
    set_version(destination / "src", version)
    return destination


def _land_upgrade(checkout: Path, stage: Path) -> None:
    """Put the source under test at the same path from which the old API was loaded."""
    _copy_checkout(stage, UPGRADED_VERSION)
    for name in CHECKOUT_PARTS:
        old = checkout / name
        if old.is_dir():
            shutil.rmtree(old)
        (stage / name).replace(old)


def _autostart(machine: Machine, checkout: Path, *, editable: bool = False) -> dict:
    # The launcher runs normally, with this machine's free port as the default.
    _run(machine, checkout, "-c", AUTOSTART_DRIVER, str(machine.port), "15",
         str(machine.root / "tmp-installer"), "", editable=editable, cwd=machine.root if editable else checkout)
    return machine.wait_answering()


def _tagged_checkout(machine: Machine) -> Path:
    release = f"v{LEGACY_VERSION}"
    tagged = subprocess.run(["git", "rev-parse", "--verify", f"refs/tags/{release}"], cwd=ROOT,
                            capture_output=True, timeout=15)
    if tagged.returncode != 0:
        pytest.skip(f"{release} tag unavailable in this checkout")
    return archive(release, machine.root / "checkout", *CHECKOUT_PARTS)


@pytest.fixture
def tagged_service(machine: Machine) -> tuple[Path, int]:
    """The locally installed tag and the listener actually opened by its autostart."""
    checkout = _tagged_checkout(machine)
    machine.register(machine.port)
    _run(machine, checkout, *INSTALLER_ARGS)
    before = _autostart(machine, checkout)
    assert before["version"] == LEGACY_VERSION, before
    (old_pid,) = machine.listeners()
    assert machine.api_processes() == {old_pid}
    assert machine.events("api.autostart.spawned", target_pid=old_pid, port=machine.port)
    return checkout, old_pid


def _assert_editable_import(machine: Machine, checkout: Path, version: str) -> None:
    probe = ("import json, sys, aiteam; assert sys.prefix == sys.base_prefix; "
             "print(json.dumps([aiteam.__file__, aiteam.__version__]))")
    output = _run(machine, checkout, "-c", probe, editable=True, cwd=machine.root)
    assert json.loads(output) == [str(checkout / "src" / "aiteam" / "__init__.py"), version], output


@pytest.fixture
def editable_tagged_service(machine: Machine) -> tuple[Path, Path, psutil.Process]:
    """Start the tag via Hatch's literal user-site .pth, with a cwd outside the checkout."""
    checkout = _tagged_checkout(machine)
    user_site = Path(_run(machine, checkout, "-m", "site", "--user-site", editable=True, cwd=machine.root).strip())
    assert user_site.is_relative_to(machine.home / "userbase"), user_site
    user_site.mkdir(parents=True)
    editable_path = user_site / "_editable_impl_ai_team_os.pth"
    editable_path.write_text(f"{checkout / 'src'}\n", encoding="utf-8")
    if sys.prefix != sys.base_prefix:
        # Load the runner's installed dependencies after the isolated Hatch marker.
        # A path entry does not execute the runner's own .pth files.
        dependencies = "\n".join(site.getsitepackages([sys.prefix]))
        (user_site / "zz_test_dependencies.pth").write_text(f"{dependencies}\n", encoding="utf-8")
    _assert_editable_import(machine, checkout, LEGACY_VERSION)

    machine.register(machine.port)
    _run(machine, checkout, *INSTALLER_ARGS, editable=True)
    modified = editable_path.stat().st_ctime
    # Leave a full second between the file's change and the process birth on coarser clocks.
    wait_until(lambda: time.time() >= modified + 1, 3, "editable file creation to precede the API launch")
    assert _autostart(machine, checkout, editable=True)["version"] == LEGACY_VERSION
    (pid,) = machine.listeners()
    assert machine.events("api.autostart.spawned", target_pid=pid, port=machine.port)
    process = psutil.Process(pid)
    assert editable_path.stat().st_ctime < process.create_time()
    assert Path(process.cwd()) == machine.root
    env = process.environ()
    assert env["PYTHONUSERBASE"] == str(machine.home / "userbase")
    assert "PYTHONPATH" not in env and "PYTHONNOUSERSITE" not in env
    return checkout, editable_path, process


@pytest.fixture
def running_checkout(machine: Machine) -> tuple[Path, dict]:
    """A running on-demand checkout with the new runtime's own registration."""
    checkout = _copy_checkout(machine.root / "running", UPGRADED_VERSION)
    machine.register(machine.port)
    before = _autostart(machine, checkout)
    assert before["manager"] == "on_demand"
    assert before["version"] == UPGRADED_VERSION
    assert before["provider"]["code_root"] == str(checkout / "src")
    return checkout, before


def _assert_upgraded_listener(
    machine: Machine, checkout: Path, old_pid: int, diagnostic: str, *, editable: bool = False,
) -> dict:
    status, after = http(machine.port, "/api/health")
    assert status == 200 and after["version"] == UPGRADED_VERSION, (status, after, diagnostic)
    assert after["pid"] != old_pid
    assert machine.listeners() == machine.api_processes() == {after["pid"]}
    assert after["manager"] == "on_demand"
    assert after["provider"]["kind"] == "source"
    assert after["provider"]["code_root"] == str(checkout / "src")
    assert Path(after["provider"]["python"]).samefile(_installer_python(editable=editable))
    assert after["db_path"] == str(machine.database)
    assert machine.port_file() == str(machine.port)
    return after


def _assert_replacement(machine: Machine, checkout: Path, old_pid: int, output: str, *, editable: bool = False) -> None:
    after = _assert_upgraded_listener(machine, checkout, old_pid, output, editable=editable)
    verified = (LEGACY_VERSION, UPGRADED_VERSION, machine.url, str(after["pid"]), "已核实", "数据库", "启动来源")
    assert any(all(part in line for part in verified) for line in output.splitlines()), output


def _assert_running_unchanged(machine: Machine, before: dict, output: str) -> None:
    status, after = http(machine.port, "/api/health")
    assert status == 200, (status, after)
    for field in ("pid", "version", "manager", "provider"):
        assert after[field] == before[field], (field, before, after)
    assert machine.listeners() == machine.api_processes() == {before["pid"]}
    assert not machine.events("api.termination.requested")
    assert any(f"仍在运行 {before['version']}" in line and "没有重启" in line
               for line in output.splitlines()), output


def _seed_tagged_busy_member(machine: Machine, checkout: Path) -> str:
    # The tag's repository writes the tag's database schema.
    team, member = _run(machine, checkout, "-c", BUSY_MEMBER_DRIVER).splitlines()[0].split()
    status, agents = http(machine.port, f"/api/teams/{team}/agents?limit=200&offset=0")
    assert status == 200 and agents["total"] == 1, (status, agents)
    agent = agents["data"][0]
    assert (agent["id"], agent["status"], agent["current_task"]) == (member, "busy", "T-at-work")
    return member


def _set_tagged_member_waiting(machine: Machine, member: str) -> None:
    request = urllib.request.Request(
        f"{machine.url}/api/agents/{member}/status", data=b'{"status":"waiting","current_task":""}',
        headers={"Content-Type": "application/json"}, method="PUT",
    )
    assert machine.port != 8000
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=30) as response:
        assert response.status == 200
    assert machine.member(member) == ("waiting", "")


async def _read_task_in_reopened_editable_mcp(machine: Machine, checkout: Path, task_id: str) -> dict | None:
    config = json.loads((machine.home / ".claude.json").read_text(encoding="utf-8"))
    entry = config["mcpServers"]["ai-team-os"]
    assert Path(entry["command"]).samefile(_installer_python(editable=True))
    assert entry["args"] == ["-m", "aiteam.mcp.server"]
    server = StdioServerParameters(command=entry["command"], args=entry["args"], cwd=machine.root,
                                  env=_installer_env(machine, checkout, editable=True))
    with (machine.root / "reopened-mcp.log").open("w", encoding="utf-8") as log, anyio.fail_after(90):
        async with stdio_client(server, errlog=log) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                task = await session.call_tool("task_status", {"task_id": task_id})
                return task.structuredContent


def test_offline_update_replaces_idle_tagged_api_in_place(machine: Machine, tagged_service: tuple[Path, int]):
    # Given the tagged source installation and its own on-demand API with a saved task.
    checkout, old_pid = tagged_service
    project_id = machine.register_project()
    title = "Keep this task across a real installer update"
    status, task = http(machine.port, f"/api/projects/{project_id}/tasks", payload={"title": title})
    assert status == 201, task
    task_id = task["data"]["id"]
    original_database = machine.database.stat()

    # When the user updates that checkout after the newer source has landed.
    _land_upgrade(checkout, machine.root / "new-release")
    output = _run(machine, checkout, *INSTALLER_ARGS)

    # Then the installer has already changed the listener at the existing address,
    # and the new process serves the same database without a new host session.
    _assert_replacement(machine, checkout, old_pid, output)
    assert os.path.samestat(original_database, machine.database.stat())
    status, saved = http(machine.port, f"/api/tasks/{task_id}")
    assert status == 200, saved
    assert (saved["data"]["id"], saved["data"]["project_id"], saved["data"]["title"]) == (task_id, project_id, title)


def test_offline_update_replaces_tagged_api_started_through_user_site_editable(
    machine: Machine, editable_tagged_service: tuple[Path, Path, psutil.Process],
):
    checkout, editable_path, old = editable_tagged_service
    before = editable_path.stat()

    _land_upgrade(checkout, machine.root / "new-release")
    _assert_editable_import(machine, checkout, UPGRADED_VERSION)
    output = _run(machine, checkout, *INSTALLER_ARGS, editable=True)

    _assert_replacement(machine, checkout, old.pid, output, editable=True)
    after = editable_path.stat()
    assert os.path.samestat(before, after) and before.st_ctime_ns == after.st_ctime_ns


def test_offline_update_preserves_tagged_api_after_rebinding_user_site_editable(
    machine: Machine, editable_tagged_service: tuple[Path, Path, psutil.Process],
):
    _, editable_path, old = editable_tagged_service
    incoming = _copy_checkout(machine.root / "incoming", UPGRADED_VERSION)
    started = old.create_time()
    launches = machine.events("api.autostart.spawn_attempt")

    wait_until(lambda: time.time() >= started + 1, 3, "editable rebind to follow the API launch")
    editable_path.write_text(f"{incoming / 'src'}\n", encoding="utf-8")
    assert editable_path.stat().st_ctime > started
    _assert_editable_import(machine, incoming, UPGRADED_VERSION)
    output = _run(machine, incoming, *INSTALLER_ARGS, editable=True)

    status, live = http(machine.port, "/api/health")
    assert status == 200 and live["version"] == LEGACY_VERSION, (status, live, output)
    assert machine.listeners() == machine.api_processes() == {old.pid}
    assert psutil.Process(old.pid).create_time() == started
    assert machine.events("api.autostart.spawn_attempt") == launches
    assert not machine.events("api.termination.requested")


def test_busy_editable_update_resumes_after_user_site_refresh_and_mcp_reopen(
    machine: Machine, editable_tagged_service: tuple[Path, Path, psutil.Process],
):
    checkout, marker, old = editable_tagged_service
    started = old.create_time()
    member = _seed_tagged_busy_member(machine, checkout)
    project = machine.register_project()
    title = "Task remains visible after the deferred service upgrade"
    status, task = http(machine.port, f"/api/projects/{project}/tasks", payload={"title": title})
    assert status == 201, task
    task_id = task["data"]["id"]
    assert not machine.service_record.exists()

    _land_upgrade(checkout, machine.root / "new-release")
    wait_until(lambda: time.time() >= started + 1, 3, "editable refresh to follow the API launch")
    output = _run(machine, checkout, "-c", REFRESH_EDITABLE_DRIVER, str(checkout), str(marker),
                  str(int(started * 1_000_000_000)), editable=True, cwd=machine.root)

    status, live = http(machine.port, "/api/health")
    assert status == 200 and live["version"] == LEGACY_VERSION, (status, live, output)
    assert machine.listeners() == machine.api_processes() == {old.pid}
    assert psutil.Process(old.pid).create_time() == started
    assert machine.member(member) == ("busy", "T-at-work")
    assert not machine.events("api.termination.requested")
    assert any(LEGACY_VERSION in line and "1 个" in line and "工作" in line and "重开会话" in line
               for line in output.splitlines()), output
    entry = json.loads(machine.service_record.read_bytes())[machine.database.name]
    assert set(entry) == {"deferred_upgrade"}, entry
    proof = entry["deferred_upgrade"]
    assert (proof["pid"], proof["created_at"], proof["url"]) == (old.pid, started, machine.url), proof
    assert proof["provider"]["code_root"] == str(checkout / "src"), proof

    _set_tagged_member_waiting(machine, member)
    _assert_editable_import(machine, checkout, UPGRADED_VERSION)
    found = asyncio.run(_read_task_in_reopened_editable_mcp(machine, checkout, task_id))

    restarted = _assert_upgraded_listener(machine, checkout, old.pid, repr(found), editable=True)
    assert psutil.Process(restarted["pid"]).create_time() > started
    assert found and (found["data"]["id"], found["data"]["title"]) == (task_id, title), found
    entry = json.loads(machine.service_record.read_bytes())[machine.database.name]
    assert entry["pid"] == restarted["pid"] and "deferred_upgrade" not in entry, entry


def test_offline_update_preserves_busy_tagged_api_and_explains_retry(
    machine: Machine, tagged_service: tuple[Path, int],
):
    # Given a busy member of the old on-demand service.
    checkout, old_pid = tagged_service
    member = _seed_tagged_busy_member(machine, checkout)

    # When the user updates its own checkout.
    _land_upgrade(checkout, machine.root / "new-release")
    output = _run(machine, checkout, *INSTALLER_ARGS)

    # Then the same service and the member's work survive, with an actionable notice.
    status, live = http(machine.port, "/api/health")
    assert status == 200 and live["version"] == LEGACY_VERSION, (status, live)
    assert machine.listeners() == machine.api_processes() == {old_pid}
    assert machine.member(member) == ("busy", "T-at-work")
    assert not machine.events("api.termination.requested")
    assert any(LEGACY_VERSION in line and "1 个" in line and "工作" in line for line in output.splitlines()), output
    assert "重开会话" in output, output


def test_released_updater_replaces_idle_tagged_api_once_across_config_folders(
    machine: Machine, tagged_service: tuple[Path, int],
):
    # Given two folders registered to the same source, and the old updater that stays in memory during a pull.
    checkout, old_pid = tagged_service
    released_updater = machine.root / "released-update.py"
    shutil.copy2(checkout / "scripts" / "update.py", released_updater)
    second_config = machine.home / "alternate-claude"
    second_config.mkdir()
    _run(machine, checkout, *INSTALLER_ARGS, "--config-dir", str(second_config))

    # When the old caller runs with the new source already present, as after a pull.
    _land_upgrade(checkout, machine.root / "new-release")
    output = _run(machine, checkout, "-c", RELEASED_UPDATER_DRIVER, str(released_updater), str(checkout))

    # Then the old call stack updates both folders and verifies one service replacement.
    _assert_replacement(machine, checkout, old_pid, output)
    records = json.loads((machine.data / "installs.json").read_text(encoding="utf-8"))
    assert [entry["config_dir"] for entry in records if entry["version"] == UPGRADED_VERSION] == [
        str(machine.home / ".claude"), str(second_config),
    ]
    assert output.count("Checking the local AI Team OS service") == 1, output
    assert len(machine.events("api.autostart.spawned")) == 2


def test_offline_update_leaves_another_installations_api_running(
    machine: Machine, running_checkout: tuple[Path, dict],
):
    _, before = running_checkout
    incoming = _copy_checkout(machine.root / "incoming", NEXT_RUNTIME_VERSION)
    registration = machine.service_record.read_bytes()

    output = _run(machine, incoming, *INSTALLER_ARGS)

    _assert_running_unchanged(machine, before, output)
    assert machine.service_record.read_bytes() == registration


def test_offline_update_keeps_the_original_foreground_api_running(machine: Machine):
    checkout = _copy_checkout(machine.root / "foreground", UPGRADED_VERSION)
    machine.register(machine.port)
    with (machine.root / "api-stderr.log").open("wb") as log:
        foreground = subprocess.Popen(
            [sys.executable, "-m", "aiteam", "up", "--api-port", str(machine.port), "--no-dashboard"],
            cwd=checkout, env=_installer_env(machine, checkout), stdin=subprocess.DEVNULL,
            stdout=log, stderr=subprocess.STDOUT,
        )
    try:
        before = machine.wait_answering(foreground)
        assert before["manager"] == "foreground" and before["pid"] == foreground.pid, before
        assert before["version"] == UPGRADED_VERSION
        set_version(checkout / "src", NEXT_RUNTIME_VERSION)

        output = _run(machine, checkout, *INSTALLER_ARGS)

        _assert_running_unchanged(machine, before, output)
    finally:
        if foreground.poll() is None:
            machine.stop_api(foreground)


@pytest.mark.parametrize(("state", "notice"), [("paused", "保留暂停设置"), ("stopped", "没有启动它")],
                         ids=["paused", "stopped"])
def test_offline_update_does_not_start_an_inactive_service(
    machine: Machine, running_checkout: tuple[Path, dict], state: str, notice: str,
):
    checkout, before = running_checkout
    if state == "paused":
        _run(machine, checkout, "-m", "aiteam", "service", "stop", "--json")
    else:
        os.kill(before["pid"], signal.SIGTERM)
    wait_until(lambda: not machine.listeners() and not machine.api_processes(), 30, "old API to exit")
    before = json.loads(_run(machine, checkout, "-m", "aiteam", "service", "status", "--json"))
    assert before["state"] == state and before["url"] == machine.url, before
    launches = machine.events("api.autostart.spawn_attempt")

    set_version(checkout / "src", NEXT_RUNTIME_VERSION)
    output = _run(machine, checkout, *INSTALLER_ARGS)

    after = json.loads(_run(machine, checkout, "-m", "aiteam", "service", "status", "--json"))
    assert after["state"] == state and after["url"] == machine.url, after
    assert after["pid"] is None and after["paused"] is (state == "paused"), after
    assert machine.listeners() == machine.api_processes() == set()
    assert machine.events("api.autostart.spawn_attempt") == launches
    assert notice in output, output
