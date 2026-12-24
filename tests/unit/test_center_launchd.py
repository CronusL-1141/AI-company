"""Explicit center operations against an isolated GUI-domain launchctl boundary."""

from __future__ import annotations

import os
import plistlib
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from aiteam.api_port import write_api_port
from aiteam.paths import API_HOST, api_url_for
from aiteam.runtime import center, legacy, provider, registry, restart
from aiteam.sync import node
from aiteam.types import NodeIdentity, NodeRole, RuntimeStatus
from scripts import install_center_launchd as installer


class Launchctl:
    """Keep the loaded definition separate from the on-disk registration, like launchd."""

    def __init__(self, target: Path, label: str):
        self.target = target
        self.label = label
        self.domain = f"gui/{os.getuid()}"
        self.service = f"{self.domain}/{label}"
        self.loaded: dict | None = None
        self.origin = target
        self.actions = []
        self.pid = None
        self.pending_removal = 0

    def run(self, command, **kwargs):
        assert Path(command[0]).name == "launchctl"
        verb, *arguments = command[1:]
        if verb == "print":
            assert len(arguments) == 1
            return self._print(command, arguments[0])
        self.actions.append(verb)
        if verb == "bootout":
            assert arguments == [self.service] and self.loaded is not None
            self.pending_removal = 2
        elif verb == "bootstrap":
            assert arguments == [self.domain, str(self.target)] and self.loaded is None
            self.loaded = plistlib.loads(self.target.read_bytes())
        elif verb == "kickstart":
            assert arguments == ["-kp", self.service] and self.loaded is not None
            self.pid = 987654
            return subprocess.CompletedProcess(command, 0, str(self.pid) + "\n", "")
        else:
            pytest.fail(f"Unexpected launchctl call: {command}")
        return subprocess.CompletedProcess(command, 0, "", "")

    def _print(self, command, target):
        if target == self.domain:
            return subprocess.CompletedProcess(command, 0, f"{self.domain} = {{\n}}", "")
        assert target == self.service
        if self.pending_removal:
            self.pending_removal -= 1
            if not self.pending_removal:
                self.loaded = None
        if self.loaded is None:
            return subprocess.CompletedProcess(command, 113, "",
                f'Bad request.\nCould not find service "{self.label}" in domain for user gui: {os.getuid()}\n')
        args = "\n".join(f"\t\t{arg}" for arg in self.loaded["ProgramArguments"])
        env = "\n".join(f"\t\t{key} => {value}" for key, value in self.loaded["EnvironmentVariables"].items())
        pid = f"\tpid = {self.pid}\n" if self.pid else ""
        return subprocess.CompletedProcess(command, 0, (
            f"{self.service} = {{\n\tpath = {self.origin}\n\ttype = LaunchAgent\n\tstate = not running\n"
            f"\tprogram = {self.loaded['ProgramArguments'][0]}\n\targuments = {{\n{args}\n\t}}\n"
            f"\tworking directory = {self.loaded['WorkingDirectory']}\n\tenvironment = {{\n{env}\n\t}}\n{pid}}}\n"
        ), "")


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(os, "getuid", lambda: 501, raising=False)
    monkeypatch.setattr(os, "geteuid", lambda: 501, raising=False)
    monkeypatch.setattr(node, "hardware_uuid", lambda: "ABC")
    for name in ("HOME", "USERPROFILE", "AITEAM_DATA_DIR", "TMPDIR", "CLAUDE_CONFIG_DIR", "CODEX_HOME"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.delenv("AITEAM_API_URL", raising=False)
    db = tmp_path / "center.db"
    db.touch()
    monkeypatch.setenv("AITEAM_DB_PATH", str(db))
    node.write_node_identity(tmp_path / "node.json", NodeIdentity(
        node_id="mini-test", role=NodeRole.CENTER, hardware_uuid="ABC"))
    target = tmp_path / "center.plist"
    label = "test.aiteam.center"
    with socket.socket() as reserved:
        reserved.bind((API_HOST, 0))
        port = reserved.getsockname()[1]
    old = {
        "Label": label,
        "ProgramArguments": [sys.executable, "-m", "uvicorn", "aiteam.api.app:create_app", "--factory",
                             "--host", API_HOST, "--port", str(port)],
        "EnvironmentVariables": {"AITEAM_DB_PATH": str(db), "AITEAM_DATA_DIR": str(tmp_path),
                                 "PATH": "/custom/bin", "PYTHONPATH": str(installer.ROOT / "src")},
        "WorkingDirectory": str(tmp_path),
        "KeepAlive": True, "RunAtLoad": True, "ThrottleInterval": 7,
        "StandardErrorPath": str(tmp_path / "custom-error.log"),
    }
    target.write_bytes(plistlib.dumps(old, fmt=plistlib.FMT_BINARY))
    launchctl = Launchctl(target, label)
    launchctl.loaded = old
    return db, port, launchctl


def test_center_and_runtime_must_agree_on_the_pinned_port(job, monkeypatch):
    from aiteam import runtime

    db, port, launchctl = job
    monkeypatch.setattr(center, "LABEL", launchctl.label)
    monkeypatch.setattr(center, "plist_path", lambda *_: launchctl.target)
    with socket.socket() as other, socket.socket() as fallback:
        for candidate in (other, fallback):
            candidate.bind((API_HOST, 0))
            other_port = candidate.getsockname()[1]
            if other_port != port:
                break
        status = RuntimeStatus(ok=True, state="stopped", manager="on_demand", db_path=str(db))
        registry.save(db, status, configured_url=api_url_for(other_port))
        before = registry.snapshot(db)
        result = runtime.inspect(db_path=db)
    assert not result.ok and result.reason == "address_conflict"
    assert str(port) in result.message and str(other_port) in result.message
    assert registry.snapshot(db) == before and not launchctl.actions


def test_center_refuses_a_loaded_label_from_another_plist(job, monkeypatch, capsys):
    db, _, launchctl = job
    launchctl.origin = launchctl.target.with_name("other.plist")
    original = launchctl.target.read_bytes()
    monkeypatch.setattr(subprocess, "run", launchctl.run)

    assert installer.main(["--apply"], label=launchctl.label, target=launchctl.target) == 1
    assert "已加载" in capsys.readouterr().out
    assert launchctl.actions == []
    assert launchctl.target.read_bytes() == original
    assert launchctl.loaded is not None
    assert launchctl.loaded["EnvironmentVariables"]["AITEAM_DB_PATH"] == str(db)


def _pretend_api_is_idle(job, monkeypatch):
    db, _, launchctl = job

    def run(command, **kwargs):
        if command[:2] == [sys.executable, "-B"]:
            assert kwargs["cwd"] == str(db.parent)
            assert kwargs["env"]["PYTHONPATH"] == str(installer.ROOT / "src")
            return subprocess.CompletedProcess(command, 0, str(installer.ROOT / "src") + "\n", "")
        return launchctl.run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(restart, "preflight", lambda *args, **kwargs: {"success": True})
    monkeypatch.setattr(legacy, "listening_port", lambda *args, **kwargs: None)


def _apply(launchctl, *args):
    return installer.main(["--apply", *args], label=launchctl.label, target=launchctl.target)


def test_center_preserves_a_foreign_job_that_replaces_the_label_during_unload(job, monkeypatch, capsys):
    db, _, launchctl = job
    original = launchctl.target.read_bytes()
    registry_before = registry.snapshot(db)
    foreign = launchctl.target.with_name("other.plist")
    run = launchctl.run

    def replace_while_unloading(command, **kwargs):
        if command[1:] == ["print", launchctl.service] and launchctl.pending_removal == 1:
            launchctl.pending_removal = 0
            launchctl.origin = foreign
        return run(command, **kwargs)

    monkeypatch.setattr(launchctl, "run", replace_while_unloading)
    _pretend_api_is_idle(job, monkeypatch)

    assert _apply(launchctl, "--remove") == 1
    assert "已加载作业与磁盘上的中心配置" in capsys.readouterr().out
    assert launchctl.actions == ["bootout"] and launchctl.origin == foreign and launchctl.loaded
    assert launchctl.target.read_bytes() == original and registry.snapshot(db) == registry_before


def test_center_apply_preserves_the_old_address_settings_and_loaded_label(job, monkeypatch):
    db, port, launchctl = job
    _pretend_api_is_idle(job, monkeypatch)
    observed = []

    def ready(agent, database, registration, source, node_id, deadline, **kwargs):
        observed.append(registry.load(database))
        assert agent.service == launchctl.service and node_id == "mini-test"
        assert launchctl.loaded == registration.values
        assert observed[-1].manager == "center" and observed[-1].provider == source

    monkeypatch.setattr(center, "wait_ready", ready)
    previous = launchctl.loaded
    assert _apply(launchctl) == _apply(launchctl) == 0
    assert launchctl.actions == ["bootout", "bootstrap"]
    current = launchctl.loaded
    for key in ("Label", "WorkingDirectory", "ThrottleInterval", "StandardErrorPath", "KeepAlive", "RunAtLoad"):
        assert current[key] == previous[key]
    assert current["ProgramArguments"] == [sys.executable, "-m", "aiteam.runtime.serve", "--host", API_HOST,
                                           "--port", str(port)]
    assert current["EnvironmentVariables"]["PATH"] == "/custom/bin"
    assert len(observed) == 2 and registry.load(db).url == api_url_for(port)

    assert _apply(launchctl, "--remove") == _apply(launchctl, "--remove") == 0
    assert launchctl.actions == ["bootout", "bootstrap", "bootout"]
    assert launchctl.loaded is None and not launchctl.target.exists()
    final = registry.load(db)
    assert (final.manager, final.url, final.provider) == ("on_demand", api_url_for(port), observed[-1].provider)


def test_center_restores_original_loaded_job_bytes_and_registration_if_verification_fails(job, monkeypatch, capsys):
    db, port, launchctl = job
    _pretend_api_is_idle(job, monkeypatch)
    previous_bytes = launchctl.target.read_bytes()
    previous = launchctl.loaded
    url = api_url_for(port)
    port_file = db.parent / "api_port.txt"
    older_port = port - 1
    write_api_port(older_port, port_file)
    registry.save(db, RuntimeStatus(ok=True, state="paused", paused=True, db_path=str(db), url=url, port=port),
                  configured_url=url)
    checkpoint = registry.snapshot(db)

    def readiness_failed(agent, database, registration, source, node_id, deadline, **kwargs):
        assert launchctl.loaded == registration.values and registration.modern
        assert registry.load(database).manager == "center"
        assert registry.bind_port_file(database, port_file)
        write_api_port(port, port_file)
        raise center.CenterError("新作业没有同步应答")

    monkeypatch.setattr(center, "wait_ready", readiness_failed)
    assert _apply(launchctl) == 1
    assert "已恢复原中心作业状态" in capsys.readouterr().out
    assert launchctl.actions == ["bootout", "bootstrap", "bootout", "bootstrap"]
    assert launchctl.loaded == previous and launchctl.target.read_bytes() == previous_bytes
    assert registry.snapshot(db) == checkpoint
    assert port_file.read_text() == str(older_port)
    assert registry.port_owner(port_file) is None


def test_a_failed_first_center_install_clears_its_plist_and_registration(job, monkeypatch, capsys):
    db, port, launchctl = job
    _pretend_api_is_idle(job, monkeypatch)
    launchctl.target.unlink()
    launchctl.loaded = None

    def readiness_failed(agent, database, registration, source, node_id, deadline, **kwargs):
        assert registry.load(database).url == api_url_for(port)
        raise center.CenterError("新作业没有健康应答")

    monkeypatch.setattr(center, "wait_ready", readiness_failed)
    assert _apply(launchctl, "--port", str(port)) == 1
    assert "已恢复原中心作业状态" in capsys.readouterr().out
    assert launchctl.actions == ["bootstrap", "bootout"]
    assert launchctl.loaded is None and not launchctl.target.exists()
    assert registry.load(db) is None


def test_center_restart_uses_launchd_and_verifies_the_replacement_pid(job, monkeypatch):
    db, port, launchctl = job
    _pretend_api_is_idle(job, monkeypatch)
    monkeypatch.setattr(center, "LABEL", launchctl.label)
    monkeypatch.setattr(center, "plist_path", lambda _home: launchctl.target)
    registration = installer._draft(db, launchctl.target, launchctl.label, port, None)
    launchctl.target.write_bytes(registration.content)
    launchctl.loaded = registration.values
    status = RuntimeStatus(ok=True, state="stopped", manager="center", db_path=str(db), url=api_url_for(port),
                           port=port, provider=provider.current(),
                           detail={"success": False, "error": "contract_mismatch", "reason": "service_too_old"})
    registry.save(db, status, configured_url=status.url)

    def ready(agent, database, registration, source, node_id, deadline, *, pid):
        assert agent.service == launchctl.service and database == db
        assert registration.url() == status.url and node_id == "mini-test" and pid == launchctl.pid
        return status.model_copy(update={"state": "running", "pid": pid, "detail": {}})

    monkeypatch.setattr(center, "wait_ready", ready)
    result = center.restart(db, status, deadline=time.monotonic() + 3)
    assert launchctl.actions == ["kickstart"]
    assert result.ok and result.started and result.pid == launchctl.pid
    assert not {"success", "error", "reason"} & result.detail.keys()  # what the old process had refused
