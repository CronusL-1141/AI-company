"""Exercise the center over a real launchd job using a temporary label, plist and database."""

from __future__ import annotations

import json
import os
import plistlib
import subprocess
import sys
import uuid
from dataclasses import dataclass
from importlib.util import find_spec
from pathlib import Path

import pytest
from testlib import script_module

from aiteam.paths import API_CONTRACT
from tests.integration.service_machine import (
    FROZEN_V1_18_2_AUTOSTART,
    ROOT,
    SOURCE,
    Machine,
    StdioMCP,
    autostart,
    channel_messages,
    eventually,
    http,
    legacy_install,
    wait_until,
)
from tests.integration.service_machine import machine as machine  # noqa: F401 - pytest fixture
from tests.integration.test_restart_contract import VERSION, _install, _replace_source

pytestmark = pytest.mark.skipif(sys.platform != "darwin" or os.environ.get("AITEAM_TEST_LAUNCHD") != "1",
                                reason="real temporary LaunchAgent: AITEAM_TEST_LAUNCHD=1")

_INSTALL = (
    "import runpy, sys\n"
    "from pathlib import Path\n"
    "installer, label, target, *args = sys.argv[1:]\n"
    "assert label.startswith('com.aiteam.test.') and str(target).startswith(str(Path.home()) + '/')\n"
    "sys.exit(runpy.run_path(installer)['main'](args, label=label, target=Path(target)))\n"
)

# `aiteam service restart`, on the job of this test instead of the machine's own center.
_RESTART = (
    "import sys\n"
    "from pathlib import Path\n"
    "from aiteam.runtime import apply, center\n"
    "center.LABEL, target = sys.argv[1:]\n"
    "assert center.LABEL.startswith('com.aiteam.test.')\n"
    "center.plist_path = lambda home: Path(target)\n"
    "print(apply('restart').model_dump_json())\n"
)

# Hold the new Python process before it imports the application on kickstart.
_STARTUP_GATE = (
    "import os, sys, time\n"
    "from pathlib import Path\n"
    "home = Path.home().parent\n"
    "hold = home / 'hold-kickstart'\n"
    "if 'aiteam.runtime.serve' in sys.orig_argv and hold.exists():\n"
    "    (home / 'parked-kickstart').write_text(str(os.getpid()))\n"
    "    until = time.monotonic() + 30\n"
    "    while hold.exists() and time.monotonic() < until:\n"
    "        time.sleep(0.02)\n"
)


def _gated_import_path(machine: Machine, source: Path) -> str:
    startup = machine.root / "startup"
    startup.mkdir()
    sitecustomize = find_spec("sitecustomize")
    platform_hook = Path(sitecustomize.origin) if sitecustomize and sitecustomize.origin else None
    # Homebrew's sitecustomize establishes its installed dependency paths and interpreter prefix.
    before_gate = f"import runpy\nrunpy.run_path({str(platform_hook)!r})\n" if platform_hook else ""
    (startup / "sitecustomize.py").write_text(before_gate + _STARTUP_GATE, encoding="utf-8")
    return f"{source}{os.pathsep}{startup}"


@dataclass
class TemporaryLaunchAgent:
    machine: Machine
    label: str
    target: Path

    @property
    def domain(self) -> str:
        return f"gui/{os.getuid()}"

    @property
    def job(self) -> str:
        return f"{self.domain}/{self.label}"

    def launchctl(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["/bin/launchctl", *args], env=self.machine.env("tmp-launchctl"),
                              capture_output=True, text=True, timeout=30)

    def bootstrap(self) -> None:
        result = self.launchctl("bootstrap", self.domain, str(self.target))
        assert result.returncode == 0, (result.stdout, result.stderr)

    def installed(self, *args: str, source: Path = SOURCE) -> str:
        result = subprocess.run(
            [sys.executable, "-c", _INSTALL, str(ROOT / "scripts" / "install_center_launchd.py"),
             self.label, str(self.target), *args],
            env=self.machine.env("tmp-installer", pythonpath=source), cwd=self.machine.root,
            capture_output=True, text=True, timeout=120,
        )
        center_log = self.machine.data / "center-api.launchd.log"
        log = center_log.read_text(errors="replace")[-4000:] if center_log.exists() else self.machine.stderr_tail()
        assert result.returncode == 0, (result.stdout, result.stderr, log)
        return result.stdout

    def write_installer_preview(self) -> None:
        """Render through the installer. Add only the isolation variables launchd needs."""
        preview = self.installed("--port", str(self.machine.port))
        start = preview.index("<?xml")
        stop = preview.index("</plist>", start) + len("</plist>")
        config = plistlib.loads(preview[start:stop].encode())
        env = self.machine.env("tmp-job")
        config["EnvironmentVariables"].update(HOME=env["HOME"], TMPDIR=env["TMPDIR"])
        assert config["EnvironmentVariables"]["PYTHONPATH"] == str(SOURCE)
        self.target.parent.mkdir(parents=True)
        self.target.write_bytes(plistlib.dumps(config))

    def write_plist(self, *, legacy: bool, source: Path = SOURCE) -> None:
        values = dict(python=sys.executable, repo=ROOT, port=self.machine.port,
                      log=self.machine.root / "api-stderr.log", path=os.defpath, label=self.label)
        if legacy:
            tagged = subprocess.check_output(
                ["git", "show", "v1.18.2:scripts/launchd/center-api.plist.template"], cwd=ROOT, text=True,
                timeout=30)
            content = tagged.format(**values)
        else:
            content = script_module("install_center_launchd").render(
                **values, data_dir=self.machine.data, db_path=self.machine.database)
        config = plistlib.loads(content.encode())
        pythonpath = source if legacy else _gated_import_path(self.machine, source)
        env = self.machine.env("tmp-job", pythonpath=pythonpath)
        config["EnvironmentVariables"].update(env)
        self.target.parent.mkdir(parents=True)
        self.target.write_bytes(plistlib.dumps(config))

    def bootout(self) -> None:
        """Unload the job, then wait until launchd has forgotten it and its listener has exited."""
        self.launchctl("bootout", self.job)

        def removed() -> bool:
            gone = self.launchctl("print", self.job)
            return gone.returncode != 0 and "Could not find service" in gone.stderr

        wait_until(removed, 30, f"launchd to remove {self.job}")
        wait_until(lambda: not self.machine.listeners(), 30, "the temporary LaunchAgent listener to exit")

    def assert_loaded(self, module: str, pid: int) -> None:
        result = self.launchctl("print", self.job)
        assert result.returncode == 0, result.stderr
        assert str(self.target) in result.stdout and module in result.stdout, result.stdout
        assert f"pid = {pid}" in result.stdout, result.stdout


@pytest.fixture
def launch_agent(machine):
    label = f"com.aiteam.test.{uuid.uuid4().hex}"
    job = TemporaryLaunchAgent(machine, label, machine.home / "Library" / "LaunchAgents" / f"{label}.plist")
    assert job.launchctl("print", job.domain).returncode == 0, job.domain
    assert job.launchctl("print", job.job).returncode != 0, job.job
    try:
        yield job
    finally:
        try:
            job.bootout()
        finally:
            job.target.unlink(missing_ok=True)


def _center_identity(machine: Machine) -> str:
    from aiteam.sync.node import hardware_uuid, node_file, write_node_identity
    from aiteam.types import NodeIdentity, NodeRole

    hardware = hardware_uuid()
    assert hardware, "launchd test needs the local center hardware identity"
    node_id = f"test-{uuid.uuid4().hex[:12]}"
    write_node_identity(node_file(machine.database),
                        NodeIdentity(node_id=node_id, role=NodeRole.CENTER, hardware_uuid=hardware))
    return node_id


def _center_pid(machine: Machine, expected_node: str, *, after: int | None = None) -> int:
    def listen_after_publish() -> int | None:
        if not machine.service_record.exists():
            return None
        entry = json.loads(machine.service_record.read_text(encoding="utf-8")).get(machine.database.name, {})
        pid = entry.get("pid")
        if pid != after and entry.get("manager") == "center" and machine.listeners() == {pid}:
            return pid
        return None

    pid = wait_until(listen_after_publish, 40, "the center to publish its listening process")
    health = machine.wait_answering()
    assert health["pid"] == pid and health["manager"] == "center", health
    assert Path(health["db_path"]).resolve() == machine.database
    assert machine.port_file() == str(machine.port)
    status, hello = http(machine.port, "/api/sync/hello")
    assert status == 200 and hello["role"] == "center" and hello["node_id"] == expected_node, hello
    return pid


def _send(client: StdioMCP, message: str) -> None:
    receipt = client.call_tool("channel_send", {"channel": "team:launchd", "message": message,
                                               "sender": "client", "project_id": "launchd-test"})
    assert receipt.get("success", True) is not False, receipt


def test_launchd_kept_service_is_neither_stopped_nor_duplicated_by_clients(machine, launch_agent, tmp_path):
    node = _center_identity(machine)
    legacy = legacy_install(tmp_path / "v1.18.2")
    launch_agent.write_plist(legacy=False)
    launch_agent.installed("--apply")
    pid = _center_pid(machine, node)
    launch_agent.assert_loaded("aiteam.runtime.serve", pid)

    # The old client is the first to open a business session after launchd starts.
    old = StdioMCP(machine, "tmp-job", source=legacy, autostart_file=FROZEN_V1_18_2_AUTOSTART)
    try:
        old.initialize()
        _send(old, "first client is v1.18.2")
    finally:
        old.close()
    assert channel_messages(machine.port, "team:launchd") == ["first client is v1.18.2"]
    assert autostart(machine, "tmp-current").returncode == 0
    assert machine.api_processes() == machine.listeners() == {pid}
    assert machine.events("api.termination.requested") == []
    assert machine.events("api.autostart.spawn_attempt") == []

    hold = machine.root / "hold-kickstart"
    hold.touch()
    arriving = None
    try:
        kicked = launch_agent.launchctl("kickstart", "-k", launch_agent.job)
        assert kicked.returncode == 0, (kicked.stdout, kicked.stderr)
        parked = machine.root / "parked-kickstart"
        wait_until(lambda: parked.exists() and parked.read_text(), 15, "launchd's replacement process before import")
        assert machine.listeners() == set()
        arriving = StdioMCP(machine, "tmp-during-kickstart", wait=15)
        client_pid = arriving.process.pid
        wait_until(lambda: machine.events("api.autostart.begin", pid=client_pid), 10,
                   "the MCP client to start while launchd is between listeners")
        assert not eventually(lambda: machine.events("api.autostart.skipped", pid=client_pid), 1)
        assert machine.listeners() == set()
        assert machine.events("api.autostart.spawn_attempt") == []
        assert machine.events("api.termination.requested") == []
        hold.unlink()
        arriving.initialize()
        _send(arriving, "connected during kickstart")
    finally:
        hold.unlink(missing_ok=True)
        if arriving is not None:
            arriving.close()

    successor = _center_pid(machine, node, after=pid)
    launch_agent.assert_loaded("aiteam.runtime.serve", successor)
    assert autostart(machine, "tmp-after-kickstart").returncode == 0
    assert machine.api_processes() == machine.listeners() == {successor}
    assert {event["pid"] for event in machine.events("api.startup.complete")} == {pid, successor}
    assert machine.events("api.autostart.spawn_attempt") == []
    assert machine.events("api.termination.requested") == []
    assert machine.events("api.autostart.skipped", pid=client_pid) == []
    assert channel_messages(machine.port, "team:launchd") == ["first client is v1.18.2", "connected during kickstart"]


def test_a_center_updated_across_an_interface_change_is_restarted_by_launchd(machine, launch_agent):
    """Task 7ef5d706: the restart command refused the center it had just been told to restart."""
    node = _center_identity(machine)
    source = _install(machine.root / "installation", VERSION, API_CONTRACT, "original")
    launch_agent.write_plist(legacy=False, source=source)
    launch_agent.installed("--apply", source=source)
    pid = _center_pid(machine, node)

    _replace_source(source, VERSION, API_CONTRACT + 1)
    result = subprocess.run([sys.executable, "-c", _RESTART, launch_agent.label, str(launch_agent.target)],
                            env=machine.env("tmp-restart", pythonpath=source), cwd=machine.root,
                            capture_output=True, text=True, timeout=90)
    reply = json.loads(result.stdout)
    assert reply["ok"] is True and reply["manager"] == "center", reply

    successor = _center_pid(machine, node, after=pid)
    assert reply["pid"] == successor
    launch_agent.assert_loaded("aiteam.runtime.serve", successor)
    assert machine.wait_answering()["contract"]["current"] == API_CONTRACT + 1
    assert machine.api_processes() == machine.listeners() == {successor}


def test_loaded_legacy_launchd_job_is_migrated_only_on_apply(machine, launch_agent):
    node = _center_identity(machine)
    launch_agent.write_plist(legacy=True)
    launch_agent.bootstrap()
    machine.wait_answering()
    pid, = machine.listeners()
    launch_agent.assert_loaded("uvicorn", pid)
    before = launch_agent.target.read_bytes()

    preview = launch_agent.installed()
    assert "aiteam.runtime.serve" in preview and launch_agent.target.read_bytes() == before
    launch_agent.assert_loaded("uvicorn", pid)

    launch_agent.installed("--apply")
    successor = _center_pid(machine, node, after=pid)
    launch_agent.assert_loaded("aiteam.runtime.serve", successor)
    changed = plistlib.loads(launch_agent.target.read_bytes())
    assert str(machine.port) == changed["ProgramArguments"][-1]
    unchanged = launch_agent.target.read_bytes()
    launch_agent.installed("--apply")
    assert launch_agent.target.read_bytes() == unchanged
    launch_agent.assert_loaded("aiteam.runtime.serve", successor)
    launch_agent.installed("--apply", "--remove")
    assert not launch_agent.target.exists()


def test_booted_out_legacy_job_is_rewritten_and_started_on_apply(machine, launch_agent):
    """The upgrade's stop step unloads a job on the 1.18.2 command; --apply then starts the rewritten one."""
    node = _center_identity(machine)
    launch_agent.write_plist(legacy=True)
    launch_agent.bootstrap()
    machine.wait_answering()
    pid, = machine.listeners()
    launch_agent.bootout()

    launch_agent.installed("--apply")
    successor = _center_pid(machine, node, after=pid)
    launch_agent.assert_loaded("aiteam.runtime.serve", successor)
    rewritten = plistlib.loads(launch_agent.target.read_bytes())
    assert rewritten["ProgramArguments"][1:3] == ["-m", "aiteam.runtime.serve"]
    launch_agent.installed("--apply", "--remove")
    assert not launch_agent.target.exists()


def test_allowed_host_added_to_the_job_by_hand_survives_apply(machine, launch_agent):
    """A Host name added to the job's environment, then reloaded, is kept by a later --apply."""
    node = _center_identity(machine)
    launch_agent.write_installer_preview()
    launch_agent.installed("--apply")
    pid = _center_pid(machine, node)
    named = {"Host": "center.test"}
    assert http(machine.port, "/api/sync/hello", named)[0] == 400

    config = plistlib.loads(launch_agent.target.read_bytes())
    config["EnvironmentVariables"]["AITEAM_ALLOWED_HOSTS"] = "center.test"
    launch_agent.target.write_bytes(plistlib.dumps(config))
    launch_agent.bootout()
    launch_agent.bootstrap()
    reloaded = _center_pid(machine, node, after=pid)
    assert http(machine.port, "/api/sync/hello", named)[0] == 200

    launch_agent.installed("--apply")
    kept = plistlib.loads(launch_agent.target.read_bytes())
    assert kept["EnvironmentVariables"]["AITEAM_ALLOWED_HOSTS"] == "center.test"
    launch_agent.assert_loaded("aiteam.runtime.serve", reloaded)
    assert http(machine.port, "/api/sync/hello", named)[0] == 200
    launch_agent.installed("--apply", "--remove")
    assert not launch_agent.target.exists()


def test_launchd_starts_the_installers_rendered_job_with_its_declared_python(machine, launch_agent):
    node = _center_identity(machine)
    launch_agent.write_installer_preview()
    launch_agent.installed("--apply")
    pid = _center_pid(machine, node)
    launch_agent.assert_loaded("aiteam.runtime.serve", pid)
    launch_agent.installed("--apply", "--remove")
    assert not launch_agent.target.exists()
