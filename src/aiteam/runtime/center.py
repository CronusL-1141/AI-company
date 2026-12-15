"""Recognize and control the macOS LaunchAgent for a sync center."""

from __future__ import annotations

import json
import os
import plistlib
import re
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.error import HTTPError
from urllib.request import Request
from xml.parsers.expat import ExpatError

from aiteam.database_path import same_database
from aiteam.paths import API_HOST, DATA_DIR_ENV, DB_NAME, DEFAULT_API_PORT, api_url_for, resolve_data_dir

if TYPE_CHECKING:
    from psutil import Process

    from aiteam.types import RuntimeProvider, RuntimeStatus

LABEL = "com.aiteam-os.center-api"
MANAGER_ENV = "AITEAM_RUNTIME_MANAGER"
SCHEDULING_KEYS = ("StartInterval", "StartCalendarInterval", "WatchPaths", "QueueDirectories", "StartOnMount")
_SERVE = ("-m", "aiteam.runtime.serve")
_LEGACY = (("-m", "uvicorn", "aiteam.api.app:create_app"), ("-m", "aiteam", "up"), ("-m", "aiteam.cli.app", "up"))
_LAUNCHCTL = "/bin/launchctl"
_SERVICE_NOT_FOUND = 113


class CenterError(RuntimeError):
    """The current job or the requested replacement could not be verified."""


def plist_path(home: Path, label: str | None = None) -> Path:
    return home / "Library" / "LaunchAgents" / f"{label or LABEL}.plist"


def _default_data_dir() -> Path:
    resolution = resolve_data_dir()
    if resolution.mode != "env":
        return resolution.path
    # Jobs without an override do not inherit the caller's database selection.
    evidence = {candidate.role: candidate for candidate in resolution.evidence}
    canonical, legacy = evidence["canonical"], evidence["legacy"]
    return Path(legacy.path if legacy.state == "database" and canonical.state != "database" else canonical.path)


def _declared_path(value: str, working_dir: str) -> Path:
    path = Path(value).expanduser()
    if path.is_absolute():
        return path.resolve()
    if working_dir and Path(working_dir).is_absolute():
        return (Path(working_dir) / path).resolve()
    raise CenterError(f"中心作业声明了无法解析的相对路径 {value!r}。")


def _option(args: tuple[str, ...], *names: str) -> str | None:
    options = []
    for index, arg in enumerate(args):
        if arg == "--":
            break
        name, equals, value = arg.partition("=")
        if name in names:
            if not equals and index + 1 < len(args):
                value = args[index + 1]
            options.append(value)
    if len(options) > 1:
        raise CenterError(f"中心作业多次声明了 {names[0]}。")
    return options[0] if options else None


@dataclass(frozen=True)
class Registration:
    """The disk registration, including the original bytes for recovery."""

    path: Path
    content: bytes
    values: dict

    @classmethod
    def parse(cls, path: Path, content: bytes, label: str) -> Registration:
        try:
            values = plistlib.loads(content)
        except (ValueError, ExpatError) as exc:
            raise CenterError(f"无法读取中心配置 {path}，请检查 plist。") from exc
        if not isinstance(values, dict) or values.get("Label") != label:
            raise CenterError(f"{path} 的作业标签与 {label} 不一致。")
        return cls(path, content, values)

    @property
    def args(self) -> tuple[str, ...]:
        args = self.values.get("ProgramArguments", [])
        if not isinstance(args, list) or any(not isinstance(arg, str) for arg in args):
            raise CenterError(f"{self.path} 的启动参数无效。")
        return tuple(args)

    @property
    def environment(self) -> dict[str, str]:
        env = self.values.get("EnvironmentVariables", {})
        if not isinstance(env, dict) or any(not isinstance(key, str) or not isinstance(value, str)
                                            for key, value in env.items()):
            raise CenterError(f"{self.path} 的环境设置无效。")
        return env

    @property
    def working_dir(self) -> str:
        value = self.values.get("WorkingDirectory", "")
        if not isinstance(value, str) or value and not Path(value).is_absolute():
            raise CenterError(f"{self.path} 的工作目录无效。")
        return value

    def data_dir(self, inherited: dict[str, str] | None = None) -> Path:
        env = {**(inherited or {}), **self.environment}
        if data_dir := env.get(DATA_DIR_ENV, "").strip():
            return _declared_path(data_dir, self.working_dir)
        return _default_data_dir().resolve()

    def database(self, inherited: dict[str, str] | None = None) -> Path:
        env = {**(inherited or {}), **self.environment}
        if explicit := env.get("AITEAM_DB_PATH"):
            return _declared_path(explicit, self.working_dir)
        return self.data_dir(inherited) / DB_NAME

    @property
    def modern(self) -> bool:
        return self.args[1:3] == _SERVE

    @property
    def port(self) -> int | None:
        value = _option(self.args[1:], "--port", "--api-port")
        if value is None:
            return None
        try:
            port = int(value)
        except ValueError as exc:
            raise CenterError("中心作业的端口无效。") from exc
        if not 0 < port < 65536:
            raise CenterError("中心作业需要固定的本机端口。")
        return port

    def checked_port(self) -> int:
        args = self.args
        port = self.port
        recognized = self.modern or args[1:4] in _LEGACY
        if (not recognized or not Path(args[0]).is_absolute() or "Program" in self.values
                or _option(args[1:], "--host") != API_HOST or port is None
                or set(self.values).intersection(SCHEDULING_KEYS)):
            raise CenterError(f"无法确认 {self.path} 是本机回环地址的中心 API 作业。")
        return port

    def url(self) -> str:
        return api_url_for(self.checked_port())


def read_registration(path: Path, label: str) -> Registration | None:
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise CenterError(f"中心配置 {path} 须为普通文件。")
        return Registration.parse(path, path.read_bytes(), label)
    except FileNotFoundError:
        return None


def _registration_for(db_path: Path) -> Registration | None:
    if sys.platform != "darwin":
        return None
    try:
        registration = read_registration(plist_path(Path.home()), LABEL)
        if registration and same_database(db_path, registration.database()):
            return registration
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def needs_refresh(db_path: Path) -> bool:
    """An existing center job still uses the old command. Only its owner may replace it."""
    registration = _registration_for(db_path)
    return bool(registration and not registration.modern)


def configuration(db_path: Path) -> tuple[bool, int | None]:
    """Read manager and port together. An invalid port still belongs to the manager."""
    registration = _registration_for(db_path)
    if registration is None:
        return False, None
    try:
        return True, registration.port
    except CenterError:
        return True, None


def first_port(db: Path) -> int:
    """Prefer an address already recorded for this database before a first center install."""
    from aiteam.api_port import read_api_port
    from aiteam.paths import api_port_file
    from aiteam.runtime import registry

    try:
        record = registry.load(db)
        if record and record.port:
            return record.port
        path = api_port_file()
        if port := read_api_port(path):
            owner = registry.port_owner(path)
            if owner is None or same_database(owner, db):
                return port
    except registry.RuntimeConflict as exc:
        raise CenterError(str(exc)) from exc
    return DEFAULT_API_PORT


def remaining(deadline: float, cap: float) -> float:
    return max(0.0, min(cap, deadline - time.monotonic()))


def _section(text: str, name: str) -> list[str]:
    block = re.search(rf"^\t{re.escape(name)} = \{{\n((?:\t\t[^\n]*\n)*)\t\}}$", text, re.MULTILINE)
    return [line[2:] for line in block[1].splitlines()] if block else []


def _environment(text: str, name: str) -> dict[str, str]:
    return dict(line.split(" => ", 1) for line in _section(text, name) if " => " in line)


@dataclass(frozen=True)
class LoadedJob:
    """The registration launchd is actually using, independent of the file on disk."""

    path: Path
    args: tuple[str, ...]
    pid: int | None
    working_dir: str
    environment: dict[str, str]
    inherited: dict[str, str]

    @classmethod
    def parse(cls, output: str, service: str) -> LoadedJob:
        # launchctl print is a human interface. Refuse mutations when the required
        # evidence is absent rather than assuming a newer format has the same meaning.
        fields = dict(re.findall(r"^\t([^\t\n]+?) = ([^\n]*)$", output, re.MULTILINE))
        args = tuple(_section(output, "arguments"))
        path = Path(fields.get("path", ""))
        pid = fields.get("pid")
        if (not output.startswith(f"{service} = {{\n") or fields.get("type") != "LaunchAgent"
                or not path.is_absolute() or not args or fields.get("program") != args[0]
                or (pid is not None and (not pid.isdecimal() or int(pid) < 2))):
            raise CenterError(f"无法确认已加载中心作业 {service} 的路径、启动参数或进程。")
        return cls(path, args, int(pid) if pid else None, fields.get("working directory", ""),
                   _environment(output, "environment"),
                   _environment(output, "default environment") | _environment(output, "inherited environment"))

    def require_match(self, registration: Registration, db: Path) -> None:
        env = registration.environment
        identity_keys = ("AITEAM_DB_PATH", DATA_DIR_ENV, MANAGER_ENV, "PYTHONPATH", "AITEAM_RUNTIME_URL")
        if (self.path.resolve() != registration.path.resolve() or self.args != registration.args
                or self.working_dir != registration.working_dir
                or any(self.environment.get(key) != value for key, value in env.items())
                or any(self.environment.get(key) != env.get(key) for key in identity_keys)
                or not same_database(registration.database(self.inherited), db)):
            raise CenterError(f"已加载作业与磁盘上的中心配置 {registration.path} 或所选数据库不一致。")


@dataclass(frozen=True)
class LaunchAgent:
    path: Path
    label: str
    uid: int

    @property
    def domain(self) -> str:
        return f"gui/{self.uid}"

    @property
    def service(self) -> str:
        return f"{self.domain}/{self.label}"

    def _run(self, deadline: float, *args: str) -> subprocess.CompletedProcess:
        timeout = remaining(deadline, 15)
        if not timeout:
            raise CenterError("等待中心作业操作超时。")
        try:
            return subprocess.run([_LAUNCHCTL, *args], check=False, capture_output=True, text=True,
                                  timeout=timeout, env={**os.environ, "LC_ALL": "C"})
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CenterError(f"无法完成 launchctl {args[0]}（{type(exc).__name__}）。") from exc

    def check_gui(self, deadline: float) -> None:
        if sys.platform != "darwin" or self.uid != os.getuid() or self.uid != os.geteuid() or self.uid == 0:
            raise CenterError("请作为登录的 macOS 用户操作本机中心作业。")
        if self._run(deadline, "print", self.domain).returncode:
            raise CenterError(f"无法访问当前用户的 launchd 会话 {self.domain}。")

    def loaded(self, deadline: float) -> LoadedJob | None:
        result = self._run(deadline, "print", self.service)
        if result.returncode == 0:
            return LoadedJob.parse(result.stdout, self.service)
        absent = f'Could not find service "{self.label}" in domain for user gui: {self.uid}'
        if result.returncode == _SERVICE_NOT_FOUND and absent in result.stderr.splitlines():
            return None
        raise CenterError(f"无法确认中心作业 {self.service} 是否已加载（launchctl {result.returncode}）。")

    def registration(self, db: Path, deadline: float) -> tuple[Registration | None, LoadedJob | None]:
        registration = read_registration(self.path, self.label)
        loaded = self.loaded(deadline)
        if registration is None:
            if loaded is not None:
                raise CenterError(f"作业 {self.service} 已加载，无法找到可核对的配置 {self.path}。")
        else:
            registration.checked_port()
            if not same_database(registration.database(), db):
                raise CenterError(f"{self.path} 使用数据库 {registration.database()}，当前选择的是 {db}。")
            if loaded is not None:
                loaded.require_match(registration, db)
        return registration, loaded

    def bootout(self, registration: Registration, db: Path, deadline: float, *,
                expected: LoadedJob | None = None) -> None:
        loaded = self.loaded(deadline)
        if loaded is None:
            return
        loaded.require_match(registration, db)
        if expected is not None and loaded.pid != expected.pid:
            raise CenterError("已加载中心作业的进程已更换，请重试。")
        result = self._run(deadline, "bootout", self.service)
        # A successful bootout begins removal. The job can still be visible in
        # the same launchd domain until its process has handled SIGTERM.
        while delay := remaining(deadline, 0.1):
            pending = self.loaded(deadline)
            if pending is None:
                return
            pending.require_match(registration, db)
            if result.returncode:
                break
            time.sleep(delay)
        raise CenterError(f"无法确认中心作业已卸载（launchctl {result.returncode}）。")

    def bootstrap(self, deadline: float) -> None:
        result = self._run(deadline, "bootstrap", self.domain, str(self.path))
        if result.returncode:
            raise CenterError(f"无法加载中心作业（launchctl {result.returncode}）。")

    def kickstart(self, deadline: float) -> int:
        result = self._run(deadline, "kickstart", "-kp", self.service)
        pid = result.stdout.strip()
        if result.returncode or not pid.isdecimal() or int(pid) < 2:
            raise CenterError(f"无法确认 launchd 已重启中心作业（launchctl {result.returncode}）。")
        return int(pid)


def expected_node_id(db: Path) -> str:
    """Check that this machine holds the center identity for the selected database."""
    from aiteam.sync.node import load_node_status, node_file
    from aiteam.types import NodeRole

    status = load_node_status(node_file(db))
    if status.refusal:
        raise CenterError(status.refusal)
    if status.role is not NodeRole.CENTER:
        raise CenterError(f"本机节点角色是 {status.role}，只有中心节点才常驻 API。")
    return status.node_id


def pinned_job(db: Path, registration: Registration, loaded: LoadedJob, deadline: float,
               *, expected: RuntimeStatus | None = None) -> Process:
    """Match launchd's PID against the listener, process birth and actual open database."""
    from aiteam.runtime import identity, restart
    from aiteam.types import RuntimeStatus

    pid = loaded.pid
    born = identity.api_process_identity(pid) if pid is not None else None
    if born is not None and (expected is None or (expected.pid, expected.created_at) == (pid, born)):
        status = RuntimeStatus(ok=True, state="running", manager="center", db_path=str(db),
                               url=registration.url(), port=registration.port, pid=pid, created_at=born)
        if candidate := restart.pin_process(db, status, deadline, require_lock=registration.modern):
            return candidate
    raise CenterError("无法核实已加载中心作业的监听进程和数据库。")


def _read_api(db: Path, url: str, deadline: float) -> dict:
    from aiteam.runtime.transport import database_headers, open_api, protocol_headers

    timeout = remaining(deadline, 1)
    if not timeout:
        return {}
    request = Request(url, headers=protocol_headers() | database_headers(str(db)))
    try:
        with open_api(request, timeout=timeout) as response:
            data = json.loads(response.read(64 * 1024))
            return data if isinstance(data, dict) else {}
    except HTTPError as exc:
        exc.close()
        return {}
    except (OSError, HTTPException, ValueError):
        return {}


def _ready_status(
    db: Path, registration: Registration, loaded: LoadedJob, expected_source: RuntimeProvider | None,
    node_id: str, deadline: float, version: str | None,
) -> RuntimeStatus | None:
    from aiteam.runtime import provider
    from aiteam.types import NodeRole, RuntimeProvider, RuntimeStatus, SyncHello

    url = registration.url()
    health = _read_api(db, url + "/api/health", deadline)
    if health.get("status") != "ok" or not health.get("version"):
        return None
    if version is not None and health["version"] != version:
        return None
    if "pid" in health and health["pid"] != loaded.pid:
        return None
    if "db_path" in health and (not isinstance(health["db_path"], str) or not Path(health["db_path"]).is_absolute()
                               or not same_database(Path(health["db_path"]), db)):
        return None
    try:
        actual = RuntimeProvider.model_validate(health["provider"]) if health.get("provider") else None
        hello = SyncHello.model_validate(_read_api(db, url + "/api/sync/hello", deadline))
    except ValueError:
        return None
    if registration.modern and (health.get("pid") != loaded.pid or "db_path" not in health
                                or health.get("manager") != "center" or not provider.same(actual, expected_source)):
        return None
    if hello.role is not NodeRole.CENTER or hello.node_id != node_id:
        return None
    candidate = pinned_job(db, registration, loaded, deadline)
    return RuntimeStatus(ok=True, state="running", manager="center", db_path=str(db), url=url,
                         port=registration.port, pid=candidate.pid, created_at=candidate.create_time(),
                         version=str(health["version"]), build_id=str(health.get("build_id", "")), provider=actual)


def wait_ready(
    agent: LaunchAgent, db: Path, registration: Registration, source: RuntimeProvider | None, node_id: str,
    deadline: float, *, pid: int | None = None, version: str | None = None,
) -> RuntimeStatus:
    """Verify the actual launchd definition, health and the center's sync response."""
    while delay := remaining(deadline, 0.1):
        loaded = agent.loaded(deadline)
        if loaded is not None:
            loaded.require_match(registration, db)
            if loaded.pid and (pid is None or loaded.pid == pid):
                if ready := _ready_status(db, registration, loaded, source, node_id, deadline, version):
                    return ready
        time.sleep(delay)
    raise CenterError(f"无法确认中心作业已在 {registration.url()} 以预期来源提供健康与同步服务。")


def restart(db: Path, status: RuntimeStatus, *, deadline: float) -> RuntimeStatus:
    """Restart a proven center via its manager, with startup_lock held by the caller."""
    from aiteam.runtime import registry
    from aiteam.runtime import restart as local_restart
    from aiteam.runtime.inspection import failure

    if sys.platform != "darwin":
        return failure("managed", "中心节点由 macOS 的 launchd 托管，请在中心节点操作。", status)
    agent = LaunchAgent(plist_path(Path.home()), LABEL, os.getuid())
    kicked = None
    try:
        agent.check_gui(deadline)
        registration, loaded = agent.registration(db, deadline)
        if (registration is None or loaded is None or status.manager != "center"
                or registry.local_address(status.url) != registry.local_address(registration.url())):
            raise CenterError("无法核实当前中心作业，请运行 python3 scripts/install_center_launchd.py --apply。")
        old = None
        if loaded.pid is not None:
            old = pinned_job(db, registration, loaded, deadline, expected=status if status.pid else None)
        if old is None and (status.pid is not None or local_restart.release_error(db, status, deadline)):
            raise CenterError("中心作业的原监听仍存在，无法安全交给 launchd 重启。")
        record = registry.load(db)
        source = record.provider if record else None
        if registration.modern and (record is None or record.manager != "center" or source is None):
            raise CenterError("无法核实中心启动来源，请运行 python3 scripts/install_center_launchd.py --apply。")
        node_id = expected_node_id(db)
        current = agent.loaded(deadline)
        if current is None or current.pid != loaded.pid or old is not None and not old.is_running():
            raise CenterError("中心作业的进程已更换，请重新运行 aiteam service restart。")
        current.require_match(registration, db)
        kicked = agent.kickstart(deadline)
        if old is not None and kicked == old.pid:
            raise CenterError("launchd 返回了旧进程，重启结果无法核实。")
        result = wait_ready(agent, db, registration, source, node_id, deadline, pid=kicked)
        return result.model_copy(update={
            "started": True, "message": "launchd 已重启中心服务，健康与同步检查通过。",
            "detail": {**status.detail, "was_running": old is not None, "old_pid": old.pid if old else None,
                       "old_version": status.version, "stopped": old is not None, "new_pid": kicked},
        })
    except (CenterError, OSError, registry.RuntimeConflict) as exc:
        if kicked is not None:
            return failure("center_restart_unverified", f"launchd 已报告新进程 {kicked}。{exc}", status,
                           state="unavailable", pid=kicked, created_at=None,
                           detail={**status.detail, "new_pid": kicked})
        return failure("center_restart_unverified", str(exc), status, detail={**status.detail, "new_pid": kicked})
