"""Explicit handoffs between the shared runtime and the center's LaunchAgent."""

from __future__ import annotations

import os
import plistlib
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import psutil

from aiteam.paths import DATA_DIR_ENV, api_port_file, api_url_for
from aiteam.runtime import center, legacy, process, provider, registry
from aiteam.session_env import scrub_session_env
from aiteam.storage.local_service import service_running
from aiteam.types import RuntimeProvider, RuntimeStatus

Draft = Callable[[Path, Path, str, int, center.Registration | None], center.Registration]


@dataclass(frozen=True)
class _PreviousCenter:
    registration: center.Registration | None
    loaded: center.LoadedJob | None
    process: psutil.Process | None
    record: dict | None
    source: RuntimeProvider | None
    mode: int


@dataclass(frozen=True)
class _LegacyPort:
    path: Path
    checkpoint: tuple[str | None, str | None]
    attempted_port: int

    def restore(self, db: Path) -> None:
        registry.restore_legacy_port(db, self.path, self.checkpoint, attempted_port=self.attempted_port)


def retire_owned(db: Path, url: str, pid: int, created_at: float, deadline: float) -> RuntimeStatus:
    """Release a helper's own process without changing the user's pause preference."""
    from aiteam.runtime import control
    from aiteam.runtime.inspection import observe

    registry.check_migration(db)
    current = observe(db, url, "api", max(0.01, center.remaining(deadline, 2)))
    return control.change(
        db, current, replacing=False, force=False, source_root="", dry_run=False, expected_pid=pid,
        expected_created_at=created_at, migrating=False, deadline=deadline, pause_on_stop=False,
    )


def _selected_status(db: Path, port: int, source: RuntimeProvider | None, *, removed: bool = False) -> RuntimeStatus:
    return RuntimeStatus(ok=True, state="stopped", db_path=str(db), manager="on_demand" if removed else "center",
                         port=port, url=api_url_for(port), provider=source)


def _source(db: Path, previous: center.Registration | None, loaded: center.LoadedJob | None,
            deadline: float) -> RuntimeProvider:
    if previous is None:
        return provider.select(db)
    # An old registration may use a different Python, working directory or import path.
    # Ask that interpreter which installation it imports before replacing the job.
    env = {"HOME": str(Path.home()), **(loaded.inherited if loaded else {}), **previous.environment}
    env = scrub_session_env(env)
    timeout = center.remaining(deadline, 8)
    if not timeout:
        raise center.CenterError("检查原中心作业启动来源超时。")
    try:
        checked = subprocess.run(
            [previous.args[0], "-B", "-c", "from pathlib import Path\nimport aiteam\n"
             "print(Path(aiteam.__file__).resolve().parents[1])"],
            cwd=previous.working_dir or "/", env=env, capture_output=True, text=True, timeout=timeout, check=True,
        )
        root = Path(checked.stdout.splitlines()[-1])
    except (OSError, subprocess.SubprocessError, IndexError) as exc:
        raise center.CenterError(f"无法用原解释器 {previous.args[0]} 导入中心服务的安装。") from exc
    kind = "source" if root.name == "src" else "package"
    selected = RuntimeProvider(kind=kind, code_root=str(root), python=previous.args[0])
    provider.validate(selected)
    return selected


def _with_source(registration: center.Registration, source: RuntimeProvider,
                 loaded: center.LoadedJob | None) -> center.Registration:
    values = dict(registration.values)
    values["ProgramArguments"] = process.command(registration.checked_port(), provider=source)
    env = dict(registration.environment)
    # Retain custom imports and use the verified source first, even with a custom working directory.
    old_path = env.get("PYTHONPATH")
    if not old_path or old_path.split(os.pathsep)[0] != source.code_root:
        env["PYTHONPATH"] = source.code_root + (os.pathsep + old_path if old_path else "")
    env.setdefault(DATA_DIR_ENV, str(registration.data_dir(loaded.inherited if loaded else None)))
    env.update(PYTHONSAFEPATH="1", FASTMCP_CHECK_FOR_UPDATES="off")
    values["EnvironmentVariables"] = env
    return center.Registration.parse(registration.path, plistlib.dumps(values, sort_keys=False), values["Label"])


def _write(registration: center.Registration, mode: int) -> None:
    target = registration.path
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=target.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            temporary.chmod(mode)
            handle.write(registration.content)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def _exited(candidate: psutil.Process | None) -> bool:
    try:
        return candidate is None or not candidate.is_running() or candidate.status() in (
            psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD,
        )
    except psutil.NoSuchProcess:
        return True


def _release(db: Path, url: str, deadline: float, candidate: psutil.Process | None = None) -> None:
    from aiteam.runtime.restart import release_error

    status = _selected_status(db, registry.local_address(url)[1], None)
    while delay := center.remaining(deadline, 0.1):
        if _exited(candidate) and release_error(db, status, deadline) is None:
            return
        time.sleep(delay)
    raise center.CenterError(f"无法确认中心作业已退出并释放 {url} 与数据库服务锁。")


def _require_available(db: Path, url: str, deadline: float) -> None:
    from aiteam.runtime.inspection import listening

    if not (timeout := center.remaining(deadline, 0.25)):
        raise center.CenterError("中心作业操作超时。")
    host, port = registry.local_address(url)
    if listening(host, port, timeout) is not False:
        raise center.CenterError(f"无法确认中心作业的地址 {url} 空闲。")


def _capture_process(pid: int | None) -> psutil.Process | None:
    try:
        if pid is not None:
            candidate = psutil.Process(pid)
            candidate.create_time()
            return candidate
    except psutil.NoSuchProcess:
        pass
    return None


def _apply_center(db: Path, agent: center.LaunchAgent, port: int | None, *, remove: bool,
                  draft: Draft, deadline: float) -> str:
    from aiteam.runtime import restart

    previous, loaded = agent.registration(db, deadline)
    record = registry.load(db)
    if record and record.manager == "resident":
        raise center.CenterError("此数据库已有登录保活服务，请先关闭登录保活。")
    if remove and previous is None and (record is None or record.manager != "center"):
        return "中心作业已移除。"
    if not remove and previous is None and record and record.manager == "center":
        raise center.CenterError("此数据库已登记为 center，无法核实原作业。请先检查原中心作业配置。")

    old_port = previous.checked_port() if previous else None
    selected_port = old_port if remove else port or old_port
    if selected_port is None:
        selected_port = center.first_port(db)
    desired: center.Registration | None = None
    source: RuntimeProvider | None = record.provider if record else None
    version = None
    node_id = center.expected_node_id(db) if not remove else ""
    if not remove:
        source = _source(db, previous, loaded, deadline)
        ready = restart.preflight("", selected_port, db_path=db, deadline=deadline, target=source)
        if not ready["success"]:
            raise center.CenterError(ready["detail"])
        desired = _with_source(draft(db, agent.path, agent.label, selected_port, previous), source, loaded)
        version = ready.get("version")
        if (previous and loaded and previous.values == desired.values and record and record.manager == "center"
                and not record.paused and record.url == desired.url() and provider.same(record.provider, source)):
            center.wait_ready(agent, db, desired, source, node_id, deadline)
            return f"中心作业已在 {desired.url()} 运行。"

    candidate = None
    if previous and loaded and loaded.pid is not None:
        candidate = center.pinned_job(db, previous, loaded, deadline)
        if problem := restart.guard_idle(old_port, db_path=db, deadline=deadline):
            raise center.CenterError(problem["detail"])
        if remove:
            node_id = center.expected_node_id(db)
            if source is None:
                source = _source(db, previous, loaded, deadline)
    elif service_running(db) or legacy.listening_port(db, center.remaining(deadline, 2)) is not None:
        raise center.CenterError(f"数据库 {db} 已有其他服务运行或无法核实其归属，请先处理原服务。")

    if previous and candidate is None:
        _require_available(db, previous.url(), deadline)
    if desired and old_port != selected_port:
        _require_available(db, desired.url(), deadline)

    mode = agent.path.stat().st_mode & 0o777 if previous else 0o600
    original = _PreviousCenter(previous, loaded, candidate, registry.snapshot(db),
                               record.provider if record else None, mode)
    compat = None
    if desired:
        port_file = desired.data_dir() / api_port_file().name
        compat = _LegacyPort(port_file, registry.snapshot_legacy_port(port_file), selected_port)
    selection = _selected_status(db, selected_port, source, removed=remove)
    return _replace(db, agent, original, desired, selection, compat, node_id, version, deadline)


def _replace(db: Path, agent: center.LaunchAgent, original: _PreviousCenter,
             desired: center.Registration | None, selection: RuntimeStatus, compat: _LegacyPort | None,
             node_id: str, version: str | None, deadline: float) -> str:
    previous = original.registration
    try:
        if previous and original.loaded:
            agent.bootout(previous, db, deadline, expected=original.loaded)
            _release(db, previous.url(), deadline, original.process)
        if desired is None:
            agent.path.unlink(missing_ok=True)
            registry.save(db, selection, configured_url=selection.url)
            return "已卸载中心作业，保留服务地址和启动来源。"

        _write(desired, original.mode)
        registry.save(db, selection, configured_url=selection.url)
        agent.bootstrap(deadline)
        center.wait_ready(agent, db, desired, selection.provider, node_id, deadline, version=version)
        return f"中心作业已在 {selection.url} 加载，健康与同步检查通过。"
    except (center.CenterError, registry.RuntimeConflict, OSError, psutil.Error, KeyboardInterrupt) as exc:
        try:
            _rollback(db, agent, original, desired, compat, node_id)
        except (center.CenterError, registry.RuntimeConflict, OSError, psutil.Error) as recovery:
            raise center.CenterError(f"{exc} 原状态恢复失败：{recovery}") from exc
        raise center.CenterError(f"{exc} 已恢复原中心作业状态。") from exc


def _rollback(db: Path, agent: center.LaunchAgent, original: _PreviousCenter, desired: center.Registration | None,
              compat: _LegacyPort | None, node_id: str) -> None:
    deadline = time.monotonic() + 25
    previous = original.registration
    loaded = agent.loaded(deadline)
    if (loaded is not None and previous is not None and original.loaded is not None
            and center.read_registration(agent.path, agent.label) == previous):
        loaded.require_match(previous, db)
        if original.process is not None:
            center.wait_ready(agent, db, previous, original.source, node_id, deadline)
        return
    if loaded is not None:
        if desired is None:
            raise center.CenterError(f"发现无法核实归属的已加载作业 {agent.service}。")
        loaded.require_match(desired, db)
        new_process = _capture_process(loaded.pid)
        agent.bootout(desired, db, deadline)
        _release(db, desired.url(), deadline, new_process)
    if previous is not None:
        _release(db, previous.url(), deadline, original.process)
        _write(previous, original.mode)
    else:
        agent.path.unlink(missing_ok=True)
    port_problem = None
    if compat is not None:
        try:
            compat.restore(db)
        except (OSError, registry.RuntimeConflict) as exc:
            port_problem = exc
    registry.restore(db, original.record)
    if original.loaded is not None and previous is not None:
        agent.bootstrap(deadline)
        _, restored = agent.registration(db, deadline)
        if restored is None:
            raise center.CenterError("launchd 尚未确认原中心作业已重新加载。")
        if original.process is not None:
            center.wait_ready(agent, db, previous, original.source, node_id, deadline)
    if port_problem is not None:
        raise center.CenterError(f"旧客户端端口文件恢复失败：{port_problem}") from port_problem


def update_center(db_path: Path, target: Path, label: str, uid: int, port: int | None, *,
                  remove: bool, draft: Draft) -> str:
    """Apply an explicit center registration change with automatic restoration on failure."""
    if os.environ.get("AITEAM_API_URL"):
        raise center.CenterError("AITEAM_API_URL 指定的地址仅供连接。")
    agent = center.LaunchAgent(target, label, uid)
    deadline = time.monotonic() + 35
    try:
        agent.check_gui(deadline)
        db = registry.selected_db(db_path)
        with registry.startup_lock(db, deadline):
            registry.check_migration(db)
            # Different databases may compete for the same label and on-disk plist.
            target.parent.mkdir(parents=True, exist_ok=True)
            with registry.file_lock(target.with_name(f".{target.name}.lock"), deadline):
                return _apply_center(db, agent, port, remove=remove, draft=draft, deadline=deadline)
    except (registry.RuntimeConflict, psutil.Error) as exc:
        raise center.CenterError(str(exc)) from exc
