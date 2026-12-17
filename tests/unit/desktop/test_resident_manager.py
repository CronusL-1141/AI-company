"""User-level login keepalive contracts exercised against an isolated manager."""

from __future__ import annotations

import base64
import json
import os
import plistlib
import re
import subprocess
import sys
import time
from hashlib import sha256
from pathlib import Path
from subprocess import run as run_subprocess
from xml.etree import ElementTree

import pytest

from aiteam.desktop import layout, resident_manager
from aiteam.session_env import is_session_env_name

LABEL = "com.aiteam-os.desktop-api"
DOMAIN = "gui/501"


class Launchctl:
    def __init__(self, home: Path, program: Path):
        self.home = home
        self.program = program
        self.loaded = False
        self.running = False
        self.disabled = False
        self.unavailable = False
        self.foreign = False
        self.fail_bootstrap = False
        self.fail_bootout = False
        self.fail_after_bootstrap = False
        self.unloading = False
        self.unload_probes = 0
        self.unload_after = 2
        self.on_unload_probe = None
        self.timeout = False
        self.calls: list[tuple[str, ...]] = []

    @property
    def path(self) -> Path:
        return self.home / "Library" / "LaunchAgents" / f"{LABEL}.plist"

    def __call__(self, argv, **options):
        assert 0 < options["timeout"] <= 15
        assert options["stdin"] == subprocess.DEVNULL
        assert argv[0] == "/bin/launchctl"
        command = tuple(argv[1:])
        self.calls.append(command)
        action, target, *args = command
        if action == "print-disabled":
            assert target == DOMAIN
            if self.timeout:
                raise subprocess.TimeoutExpired(argv, options["timeout"])
            if self.unavailable:
                return subprocess.CompletedProcess(argv, 1, "", 'Could not find domain for gui')
            flag = "disabled" if self.disabled else "enabled"
            return subprocess.CompletedProcess(argv, 0, f'disabled services = {{\n "{LABEL}" => {flag}\n}}\n', "")
        if action == "bootstrap":
            assert target == DOMAIN and args == [str(self.path)]
            value = plistlib.loads(self.path.read_bytes())
            assert value["Label"] == LABEL
            assert value["ProgramArguments"] == [str(self.program), "resident"]
            assert value["KeepAlive"] is True and value["RunAtLoad"] is True
            assert "StartInterval" not in value and "StartCalendarInterval" not in value
            if self.fail_bootstrap:
                return subprocess.CompletedProcess(argv, 5, "", "Bootstrap failed: 5")
            self.loaded = self.running = True
            if self.fail_after_bootstrap:
                return subprocess.CompletedProcess(argv, 5, "", "Bootstrap failed after submitting")
        else:
            assert target == f"{DOMAIN}/{LABEL}" and not args
            if action == "print":
                if self.unloading:
                    self.unload_probes += 1
                    if self.on_unload_probe:
                        self.on_unload_probe(self.unload_probes, options["timeout"])
                    if self.unload_probes == self.unload_after:
                        self.loaded = self.unloading = False
                if not self.loaded:
                    error = f'Could not find service "{LABEL}" in domain for user gui: 501'
                    return subprocess.CompletedProcess(argv, 113, "", error)
                program = self.program.with_name("other") if self.foreign else self.program
                state = "running" if self.running else "not running"
                pid = "\n\tpid = 42" if self.running else ""
                info = (f"{target} = {{\n\tpath = {self.path}\n\tstate = {state}\n\tprogram = {program}"
                        f"\n\targuments = {{\n\t\t{program}\n\t\tresident\n\t}}{pid}\n}}\n")
                return subprocess.CompletedProcess(argv, 0, info, "")
            if action == "kickstart":
                assert self.loaded
                self.running = True
            else:
                assert action == "bootout" and self.loaded
                if self.fail_bootout:
                    return subprocess.CompletedProcess(argv, 5, "", "Boot-out failed: 5")
                self.running = False
                self.unloading = True
                self.unload_probes = 0
        return subprocess.CompletedProcess(argv, 0, "", "")


@pytest.fixture()
def installation(tmp_path, monkeypatch):
    home = tmp_path / "test-home"
    home.mkdir()
    root = tmp_path / "程序目录 résumé 100% ${HOME}"
    root.mkdir()
    program = layout.executable(root, "aiteam-host")
    program.write_bytes(b"test launcher")
    program.chmod(0o700)
    temporary = tmp_path / "test-tmp"
    temporary.mkdir()
    data = tmp_path / "data"
    data.mkdir()
    database = data / "test.sqlite"
    (root / "installation.json").write_text(json.dumps({
        "schema": 1, "data_dir": str(data), "database": str(database),
        "initialized": False, "executable": str(root / "window"),
    }), encoding="utf-8")
    values = {
        "HOME": home, "USERPROFILE": home, "TMPDIR": temporary, "TMP": temporary, "TEMP": temporary,
        "AITEAM_DATA_DIR": data, "AITEAM_DB_PATH": database, "CLAUDE_CONFIG_DIR": tmp_path / "claude",
        "CODEX_HOME": tmp_path / "codex", "XDG_CONFIG_HOME": tmp_path / "xdg",
    }
    for name in os.environ.keys() - values.keys():
        if name.startswith(("AITEAM_", "XDG_")) or is_session_env_name(name):
            monkeypatch.delenv(name)
    for name, value in values.items():
        monkeypatch.setenv(name, str(value))
    return root, home, program


@pytest.fixture()
def mac(installation, monkeypatch):
    root, home, program = installation
    manager = Launchctl(home, program)
    configure(manager, "darwin", monkeypatch)
    return root, manager


def configure(manager, platform, monkeypatch):
    monkeypatch.setattr(resident_manager, "_platform", lambda: platform)
    monkeypatch.setattr(resident_manager, "_uid", lambda: 501)
    monkeypatch.setattr(subprocess, "run", manager)


def mutations(manager):
    return [action for action, *_ in manager.calls if action not in {"print", "print-disabled"}]


def test_mac_login_registration_can_start_pause_and_resume(mac):
    root, manager = mac
    assert resident_manager.inspect(root)["reason"] == "missing"
    assert mutations(manager) == [] and not manager.path.parent.exists()
    resident_manager.enable(root)
    assert resident_manager.inspect(root)["running"]
    resident_manager.enable(root)
    manager.running = False
    assert resident_manager.inspect(root)["reason"] == "stopped"
    resident_manager.enable(root)
    resident_manager.disable(root)
    assert not manager.path.exists() and resident_manager.inspect(root)["reason"] == "missing"
    resident_manager.disable(root)
    resident_manager.enable(root)
    assert mutations(manager) == ["bootstrap", "kickstart", "bootout", "bootstrap"]


def test_mac_keeps_foreign_registration_and_modified_own_configuration(mac):
    root, manager = mac
    manager.path.parent.mkdir(parents=True)
    manager.path.write_bytes(b"existing user value")
    assert resident_manager.inspect(root)["reason"] == "registration_foreign"
    for change in (resident_manager.enable, resident_manager.disable):
        with pytest.raises(layout.PackageError, match="同名"):
            change(root)
    assert manager.path.read_bytes() == b"existing user value"
    manager.path.unlink()
    resident_manager.enable(root)
    contents = plistlib.loads(manager.path.read_bytes())
    contents["StartInterval"] = 1800
    manager.path.write_bytes(plistlib.dumps(contents))
    assert resident_manager.inspect(root)["reason"] == "registration_changed"
    with pytest.raises(layout.PackageError):
        resident_manager.disable(root)
    assert manager.loaded and mutations(manager) == ["bootstrap"]


def test_mac_rolls_back_failed_registration_and_preserves_failed_stop(mac):
    root, manager = mac
    manager.fail_bootstrap = True
    with pytest.raises(layout.PackageError):
        resident_manager.enable(root)
    assert not manager.path.exists()
    assert resident_manager.inspect(root)["reason"] == "missing"
    manager.fail_bootstrap = False
    resident_manager.enable(root)
    manager.fail_bootout = True
    with pytest.raises(layout.PackageError):
        resident_manager.disable(root)
    assert manager.path.is_file() and manager.loaded
    manager.fail_bootout = False
    resident_manager.disable(root)
    assert not manager.path.exists()


def test_mac_unavailable_user_domain_never_creates_configuration(mac):
    root, manager = mac
    manager.unavailable = True
    assert resident_manager.inspect(root) == {
        "available": False, "registered": False, "running": False,
        "reason": "manager_unavailable", "platform": "darwin",
        "message": "当前系统没有可用的用户服务管理器，仍可按需启动。",
    }
    with pytest.raises(layout.PackageError):
        resident_manager.enable(root)
    assert not manager.path.parent.exists() and mutations(manager) == []


def test_mac_keeps_registration_when_unload_times_out(mac, monkeypatch):
    root, manager = mac
    resident_manager.enable(root)
    receipt = (root / "resident-registration.json").read_bytes()
    config = manager.path.read_bytes()
    manager.unload_after = None
    elapsed = 0.0

    def advance(seconds):
        nonlocal elapsed
        elapsed += seconds

    def observe(_, timeout):
        assert timeout <= min(4, 12 - elapsed)
        advance(min(3, timeout))

    manager.on_unload_probe = observe
    with monkeypatch.context() as clock:
        clock.setattr(time, "monotonic", lambda: elapsed)
        clock.setattr(time, "sleep", advance)
        with pytest.raises(layout.PackageError) as error:
            resident_manager.disable(root)

    assert error.value.reason == "registration_unknown"
    assert elapsed == pytest.approx(12) and manager.unload_probes > 1
    assert manager.path.read_bytes() == config and manager.loaded
    assert (root / "resident-registration.json").read_bytes() == receipt
    assert mutations(manager) == ["bootstrap", "bootout"]


@pytest.mark.parametrize("change_during_unload", [False, True], ids=["before-bootout", "during-unload"])
def test_mac_preserves_a_replaced_loaded_job(mac, change_during_unload):
    root, manager = mac
    resident_manager.enable(root)
    receipt = (root / "resident-registration.json").read_bytes()
    config = manager.path.read_bytes()

    def replace_when_polled(count, _timeout):
        if count == 2:
            manager.foreign = True

    if change_during_unload:
        manager.unload_after = None
        manager.on_unload_probe = replace_when_polled
    else:
        manager.foreign = True

    with pytest.raises(layout.PackageError) as error:
        resident_manager.disable(root)

    assert error.value.reason == "registration_changed"
    assert manager.foreign and manager.loaded and manager.path.read_bytes() == config
    assert (root / "resident-registration.json").read_bytes() == receipt
    assert mutations(manager) == (["bootstrap", "bootout"] if change_during_unload else ["bootstrap"])


UNIT = "aiteam-desktop-api.service"


class Systemctl:
    def __init__(self, config: Path, program: Path):
        self.path = config / "systemd" / "user" / UNIT
        self.program = program
        self.enabled = False
        self.active = False
        self.fail_start = False
        self.extra_dropin = False
        self.fail_final_reload = False
        self.stale_fragment = False
        self.unavailable = False
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, argv, **options):
        assert 0 < options["timeout"] <= 15
        assert argv[:3] == ["systemctl", "--user", "--no-pager"]
        call = tuple(argv[3:])
        self.calls.append(call)
        action, *args = call
        if action == "show":
            assert args[0] == "--all" and args[-1] == UNIT
            if self.unavailable:
                return subprocess.CompletedProcess(argv, 1, "", "Failed to connect to bus: No medium found")
            present = self.path.is_file()
            loaded = present or self.stale_fragment
            dropin = self.path.with_name(self.path.name + ".d") / "user.conf"
            values = {
                "LoadState": "loaded" if loaded else "not-found",
                "ActiveState": "active" if self.active else "inactive",
                "MainPID": "42" if self.active else "0",
                "FragmentPath": str(self.path) if loaded else "",
                "UnitFileState": ("enabled" if self.enabled else "disabled") if present else "",
                "DropInPaths": str(dropin) if self.extra_dropin else "",
                "NeedDaemonReload": "yes" if self.stale_fragment else "no",
            }
            output = "".join(f"{key}={value}\n" for key, value in values.items())
            return subprocess.CompletedProcess(argv, 0, output, "")
        if action == "daemon-reload":
            assert not args
            if self.fail_final_reload and not self.path.exists():
                self.stale_fragment = True
                return subprocess.CompletedProcess(argv, 1, "", "Failed daemon reload")
            self.stale_fragment = False
        elif action == "enable":
            assert args == [UNIT]
            unit = self.path.read_text(encoding="utf-8").splitlines()
            escaped = str(self.program).replace("%", "%%")
            assert f'ExecStart=":{escaped}" resident' in unit
            assert "Restart=on-failure" in unit and "WantedBy=default.target" in unit
            assert not any("timer" in line for line in unit)
            self.enabled = True
        elif action == "start":
            assert args == [UNIT]
            if self.fail_start:
                return subprocess.CompletedProcess(argv, 1, "", "Failed to start")
            self.active = True
        elif action == "stop":
            assert args == [UNIT]
            self.active = False
        else:
            assert action == "disable" and args == [UNIT] and not self.active
            self.enabled = False
        return subprocess.CompletedProcess(argv, 0, "", "")


@pytest.fixture()
def linux(installation, monkeypatch):
    root, _, program = installation
    manager = Systemctl(root.parent / "xdg", program)
    configure(manager, "linux", monkeypatch)
    return root, manager


def test_linux_registers_single_user_service_and_recovers_failed_start(linux):
    root, manager = linux
    assert resident_manager.inspect(root)["reason"] == "missing"
    manager.fail_start = True
    with pytest.raises(layout.PackageError):
        resident_manager.enable(root)
    assert not manager.enabled and not manager.path.exists()
    manager.fail_start = False
    resident_manager.enable(root)
    assert resident_manager.inspect(root)["running"]
    manager.active = False
    resident_manager.enable(root)
    resident_manager.disable(root)
    assert not manager.active and not manager.enabled and not manager.path.exists()


def test_linux_refuses_unknown_user_manager_and_user_dropin(linux):
    root, manager = linux
    manager.unavailable = True
    assert resident_manager.inspect(root)["reason"] == "manager_unavailable"
    with pytest.raises(layout.PackageError):
        resident_manager.enable(root)
    assert not manager.path.exists()
    manager.unavailable = False
    resident_manager.enable(root)
    manager.extra_dropin = True
    assert resident_manager.inspect(root)["reason"] == "registration_changed"
    with pytest.raises(layout.PackageError):
        resident_manager.disable(root)
    assert manager.active and manager.enabled and manager.path.exists()


class TaskScheduler:
    def __init__(self, program: Path):
        self.program = program
        self.definition = ""
        self.active = False
        self.calls: list[str] = []
        self.unknown = False
        self.fail_start = False

    def __call__(self, argv, **options):
        assert not options["check"] and 0 < options["timeout"] <= 15
        assert Path(argv[0]).name == "powershell.exe"
        assert argv[1:5] == ["-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand"]
        script = base64.b64decode(argv[5]).decode("utf-16-le")
        encoded = re.search(r"FromBase64String\('([A-Za-z0-9+/=]+)'\)", script)[1]
        payload = json.loads(base64.b64decode(encoded))
        action = payload["operation"]
        self.calls.append(action)
        node = ElementTree.fromstring(payload["xml"])
        assert node.findtext(".//{*}Command") == str(self.program)
        assert node.findtext(".//{*}Arguments") == "resident"
        assert node.findtext(".//{*}LogonType") == "InteractiveToken"
        assert node.findtext(".//{*}RunLevel") == "LeastPrivilege"
        assert len(node.findall(".//{*}Triggers/*")) == 1 and node.find(".//{*}LogonTrigger") is not None
        assert node.findtext(".//{*}ExecutionTimeLimit") == "PT0S"
        assert node.findtext(".//{*}DisallowStartIfOnBatteries") == "false"
        assert node.findtext(".//{*}StopIfGoingOnBatteries") == "false"
        assert node.findtext(".//{*}MultipleInstancesPolicy") == "IgnoreNew"
        assert node.findtext(".//{*}RestartOnFailure/{*}Count") == "3"
        assert node.findtext(".//{*}RestartOnFailure/{*}Interval") == "PT1M"
        assert "RegisterTaskDefinition($name, $definition, 2," in script
        assert "WindowsIdentity]::GetCurrent()" in script
        assert "[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)" in script
        expected = payload["xml"]
        snapshot = base64.b64encode(sha256(self.definition.encode()).digest()).decode()
        if self.unknown:
            value = {"result": "unknown"}
        elif action == "query":
            value = {"result": "present" if self.definition else "absent",
                     "actual": self.definition, "expected": expected, "snapshot": snapshot,
                     "state": 4 if self.active else 3}
        elif action == "create":
            assert not self.definition
            self.definition = expected
            value = {"result": "ok"}
        else:
            assert payload["snapshot"] == snapshot
            if action == "start":
                value = {"result": "failed"} if self.fail_start else {"result": "ok"}
                self.active = not self.fail_start
            else:
                assert action == "withdraw"
                self.definition = ""
                self.active = False
                value = {"result": "ok"}
        return subprocess.CompletedProcess(argv, 0, json.dumps(value, ensure_ascii=False), "")


@pytest.fixture()
def windows(installation, monkeypatch):
    root, _, program = installation
    windows_program = root / "aiteam-host.exe"
    if program != windows_program:
        program.rename(windows_program)
    manager = TaskScheduler(windows_program)
    monkeypatch.setattr(layout, "executable", lambda folder, entry: folder / (entry + ".exe"))
    monkeypatch.setenv("SystemRoot", str(root.parent / "Windows"))
    configure(manager, "win32", monkeypatch)
    return root, manager


def test_windows_current_user_login_only_task_recovers_and_withdraws(windows):
    root, manager = windows
    assert resident_manager.inspect(root)["reason"] == "missing"
    assert manager.calls == ["query"]
    manager.fail_start = True
    with pytest.raises(layout.PackageError):
        resident_manager.enable(root)
    assert not manager.definition and not manager.active
    manager.fail_start = False
    resident_manager.enable(root)
    assert resident_manager.inspect(root)["running"]
    manager.active = False
    assert resident_manager.inspect(root)["reason"] == "stopped"
    resident_manager.enable(root)
    resident_manager.disable(root)
    assert resident_manager.inspect(root)["reason"] == "missing"


@pytest.mark.parametrize(("codepage", "diagnostic"), [
    pytest.param("gbk", "操作被拒绝", id="chinese-system-encoding"),
    pytest.param("cp1252", "Accès refusé", id="western-system-encoding"),
])
def test_windows_login_status_decodes_utf8_despite_localized_stderr(windows, monkeypatch, codepage, diagnostic):
    root, manager = windows
    stderr = diagnostic.encode(codepage)

    def scheduler_pipe(argv, **options):
        response = manager(argv, **options)
        stdout = response.stdout.encode("utf-8")
        script = f"import sys; sys.stdout.buffer.write({stdout!r}); sys.stderr.buffer.write({stderr!r})"
        options.setdefault("encoding", codepage)
        return run_subprocess([sys.executable, "-I", "-c", script], **options)

    monkeypatch.setattr(subprocess, "run", scheduler_pipe)
    resident_manager.enable(root)
    assert resident_manager.inspect(root)["running"]
    manager.unknown = True
    status = resident_manager.inspect(root)
    assert status["reason"] == "registration_unknown" and "无法确认" in status["message"]
    with pytest.raises(layout.PackageError, match="无法确认"):
        resident_manager.disable(root)
    assert manager.active and "withdraw" not in manager.calls


def test_windows_user_modified_settings_and_unknown_task_cannot_be_withdrawn(windows):
    root, manager = windows
    resident_manager.enable(root)
    manager.definition = manager.definition.replace("PT0S", "PT2H")
    assert resident_manager.inspect(root)["reason"] == "registration_changed"
    for change in (resident_manager.enable, resident_manager.disable):
        with pytest.raises(layout.PackageError):
            change(root)
    assert manager.active and "PT2H" in manager.definition
    manager.unknown = True
    assert resident_manager.inspect(root)["reason"] == "registration_unknown"
    with pytest.raises(layout.PackageError):
        resident_manager.disable(root)
    assert manager.calls.count("withdraw") == 0


def test_mac_partial_registration_gets_withdrawn_after_bootstrap_failure(mac):
    root, manager = mac
    manager.fail_after_bootstrap = True
    with pytest.raises(layout.PackageError):
        resident_manager.enable(root)
    assert mutations(manager) == ["bootstrap", "bootout"]
    assert not manager.loaded and not manager.path.exists()
    assert resident_manager.inspect(root)["reason"] == "missing"


def test_mac_does_not_stop_same_label_loaded_from_an_unverified_program(mac):
    root, manager = mac
    resident_manager.enable(root)
    manager.foreign = True
    assert resident_manager.inspect(root)["reason"] == "registration_changed"
    with pytest.raises(layout.PackageError):
        resident_manager.disable(root)
    assert manager.loaded and mutations(manager) == ["bootstrap"] and manager.path.is_file()


def test_mac_timeout_is_unknown_and_does_not_create_login_item(mac):
    root, manager = mac
    manager.timeout = True
    assert resident_manager.inspect(root)["reason"] == "registration_unknown"
    with pytest.raises(layout.PackageError):
        resident_manager.enable(root)
    assert not manager.path.exists() and not mutations(manager)


def test_windows_foreign_task_is_preserved_even_if_it_has_the_same_name(windows):
    root, manager = windows
    manager.definition = "<Task><Actions /></Task>"
    assert resident_manager.inspect(root)["reason"] == "registration_foreign"
    for change in (resident_manager.enable, resident_manager.disable):
        with pytest.raises(layout.PackageError, match="同名"):
            change(root)
    assert manager.calls == ["query"] * 3 and manager.definition == "<Task><Actions /></Task>"


def test_linux_can_finish_withdrawal_after_manager_reload_fails(linux):
    root, manager = linux
    resident_manager.enable(root)
    manager.fail_final_reload = True
    with pytest.raises(layout.PackageError):
        resident_manager.disable(root)
    assert not manager.path.exists() and not manager.enabled and not manager.active
    manager.fail_final_reload = False
    resident_manager.disable(root)
    assert resident_manager.inspect(root)["reason"] == "missing"
