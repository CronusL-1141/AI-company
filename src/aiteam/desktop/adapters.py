"""Coordinate explicit host operations. Each adapter owns the fields and receipts of one physical root."""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from uuid import uuid4

from pydantic import TypeAdapter, ValidationError

from aiteam import paths
from aiteam.api_port import read_api_port
from aiteam.desktop import adapter_state, install, layout
from aiteam.desktop.layout import PackageError
from aiteam.file_lock import lock_held
from aiteam.runtime import registry
from aiteam.services import managed_paths
from aiteam.types import AdapterAction, AdapterHost, AdapterOperation, AdapterPhase, AdapterResult, AdapterTarget

_PROFILES = "connections.json"
_OPERATION = "adapter-operation.json"
_PROGRAM_LOCK = "program-change.lock"
_TARGETS = TypeAdapter(list[AdapterTarget])


def execute(target: AdapterTarget, action: AdapterAction, phase: AdapterPhase, operation: str) -> AdapterResult:
    if target.host == "cc":
        from aiteam.desktop import claude_adapter as adapter
    else:
        from aiteam.desktop import codex_adapter as adapter
    return adapter.execute(target, action, phase, operation)


def select(host: AdapterHost, folder: Path, *, hooks_only: bool = False) -> AdapterTarget:
    """Preserve the logical CC folder until the location of its user-level MCP file is known."""
    root = layout.user_root()
    version = layout.selected_version(root)
    data = install.bound_environment(root)
    record = registry.load(registry.selected_db(Path(data["AITEAM_DB_PATH"])))
    url = record.url if record else ""
    if not url:
        from aiteam.data_dir_migration import PORT_FILE_NAME

        saved = read_api_port(Path(data[paths.DATA_DIR_ENV]) / PORT_FILE_NAME)
        url = paths.api_url_for(saved or paths.DEFAULT_API_PORT)
    logical = folder.expanduser().absolute()
    for saved in registered(root):
        if saved.host == host and saved.root == logical and unavailable(saved):
            return saved
    mcp = paths.cc_global_config_for(logical) if host == "cc" else None
    if mcp:
        mcp = mcp.parent.resolve() / mcp.name
    return AdapterTarget(host=host, root=logical.resolve(), global_config=mcp, api_url=url, hooks_only=hooks_only,
                         program_root=root, version_dir=version)


def _read(root: Path, name: str) -> bytes | None:
    seen = managed_paths.inspect(root, root / name)
    if seen.kind == "absent":
        return None
    if seen.kind != "file" or seen.data is None:
        raise PackageError("invalid_record", f"无法读取桌面接入记录 {root / name}。")
    return seen.data


def _validate_roots(root: Path, targets: list[AdapterTarget]) -> None:
    if any(t.program_root != root for t in targets):
        raise PackageError("profile_conflict", "同一次操作只能包含同一安装目录的接入记录。")


def registered(root: Path) -> list[AdapterTarget]:
    """A list of selected folders. Only the adapter can say what is currently active there."""
    raw = _read(root, _PROFILES)
    if raw is None:
        return []
    try:
        items = _TARGETS.validate_json(raw)
    except ValidationError as exc:
        raise PackageError("invalid_record", "无法读取已登记的接入目录，请先核对安装记录。") from exc
    _validate_roots(root, items)
    return items


def pending(root: Path) -> AdapterOperation | None:
    raw = _read(root, _OPERATION)
    if raw is None:
        return None
    try:
        record = AdapterOperation.model_validate_json(raw)
    except ValidationError as exc:
        raise PackageError("invalid_record", "未完成的操作记录受损，请先核对安装记录。") from exc
    _validate_roots(root, record.targets)
    return record


def _key(target: AdapterTarget) -> tuple[str, str]:
    # The selected path was already resolved. Re-resolving a vanished root could point at another registration.
    return target.host, os.path.normcase(str(target.root))


def unavailable(target: AdapterTarget) -> AdapterResult | None:
    """Check only a registered physical root. Missing defaults remain ordinary profile errors."""
    physical = managed_paths.physical_root(target.root)
    if not physical or not target.root.is_dir():
        reason, problem = "root_unavailable", "配置目录不可用"
    elif Path(physical[0]) != target.root or (target.root_id and target.root_id != physical[1:]):
        reason, problem = "root_replaced", "配置目录已更换"
    else:
        return None
    return AdapterResult(host=target.host, root=target.root, ok=False, skipped=True, reason=reason,
                         message=f"{problem}，已跳过 {target.root} 并保留接入记录。找回原目录后重试，或忘记这个接入。")


def distinct(targets: list[AdapterTarget]) -> list[AdapterTarget]:
    result = {}
    for target in targets:
        key = _key(target)
        if key in result and result[key] != target:
            raise PackageError("profile_conflict", f"同一配置目录有两个不同的接入计划，请核对 {target.root}。")
        result[key] = target
    return list(result.values())


def _update_index(root: Path, record: AdapterOperation) -> None:
    current = registered(root)
    targets = {_key(t): t for t in current}
    for target in record.targets:
        if record.action in ("disconnect", "detach", "forget"):
            targets.pop(_key(target), None)
        else:
            targets[_key(target)] = target
    if current != list(targets.values()):
        managed_paths.write_bytes(root, root / _PROFILES, _TARGETS.dump_json(list(targets.values()), indent=2),
                                  mode=0o600)


def checkpoint(root: Path, record: AdapterOperation) -> None:
    managed_paths.write_bytes(root, root / _OPERATION, record.model_dump_json(indent=2).encode(), mode=0o600)


def program_locked(root: Path) -> bool:
    """Whether someone holds program_lock right now. Never waits and never keeps it."""
    return lock_held(root / _PROGRAM_LOCK)


@contextmanager
def program_lock(root: Path) -> Iterator[None]:
    """Serialize explicit program changes, without blocking service status or ordinary connections."""
    if not root.is_dir():
        raise PackageError("not_installed", "请先打开 AI Team OS 桌面应用完成安装。")
    lock = root / _PROGRAM_LOCK
    managed_paths.check(root, lock)
    with ExitStack() as scope:
        try:
            scope.enter_context(registry.file_lock(lock, time.monotonic() + 10))
        except registry.RuntimeConflict as exc:
            raise PackageError("operation_busy", "另一项安装操作还未结束，请稍后再试。") from exc
        yield


def _step(record: AdapterOperation, target: AdapterTarget, phase: AdapterPhase) -> AdapterResult:
    return _checked(execute(target, record.action, phase, record.operation))


def _checked(result: AdapterResult) -> AdapterResult:
    if not result.ok:
        detail = result.message or "请核对接入记录。"
        raise PackageError(result.reason or "profile_conflict", f"{result.root}：{detail}")
    return result


def prepare(root: Path, record: AdapterOperation) -> None:
    """Write recovery intent before the first host-side change, including partial preparations."""
    for index, target in enumerate(record.targets, 1):
        record.touched = index
        checkpoint(root, record)
        _step(record, target, "prepare")


def publish(root: Path, record: AdapterOperation) -> list[AdapterResult]:
    results = [_step(record, target, "commit") for target in record.targets]
    record.committed = True
    checkpoint(root, record)
    return results


def complete(root: Path, record: AdapterOperation) -> None:
    """After interruption, publish a finished change or undo every possibly affected root in reverse order."""
    affected = record.targets[:record.touched]
    if record.action == "forget":
        if not record.committed:
            raise PackageError("invalid_record", "无法确认忘记接入的操作记录。")
        for target in affected:
            adapter_state.forget(target, dry_run=False)
        _update_index(root, record)
        managed_paths.unlink(root, root / _OPERATION, missing_ok=True)
        return
    if record.committed:
        _update_index(root, record)
    else:
        for target in reversed(affected):
            _step(record, target, "undo")
    for target in affected:
        _step(record, target, "finish")
    managed_paths.unlink(root, root / _OPERATION, missing_ok=True)


def recover(root: Path) -> None:
    with program_lock(root):
        if record := pending(root):
            complete(root, record)


def _preview_target(record: AdapterOperation, target: AdapterTarget, old: AdapterTarget | None) -> AdapterResult:
    action = record.action
    issue = unavailable(old) if old else None
    if action == "forget":
        if not old or not issue:
            raise PackageError("profile_available", f"{target.root} 没有不可用的接入记录。请先查看当前配置。")
        adapter_state.forget(old, dry_run=True)
        return AdapterResult(host=old.host, root=old.root, ok=True, changed=True,
                             message=f"将忘记 {old.root} 的桌面接入记录，不修改宿主配置。")
    if issue:
        return issue.model_copy(update={"ok": action in ("disconnect", "repair")})
    if old and old.global_config != target.global_config:
        raise PackageError("profile_conflict", f"{target.root} 的全局 MCP 文件位置与上次接入不同。")
    if action not in ("disconnect", "detach"):
        return _step(record, target, "preview")

    # Always re-check normal restoration. A stale confirmation must not discard a source that came back.
    normal = execute(target, "disconnect", "preview", record.operation)
    if old and not normal.ok and normal.reason in {"cc_prior_source_missing", "codex_prior_source_missing"}:
        if action == "detach":
            return _step(record, target, "preview")
        message = (f"{normal.message} 已跳过 {target.root}，保留当前注册。"
                   "找回原源码后重试，或使用 adapter disconnect --no-restore-source 断开且不恢复源码注册。")
        return normal.model_copy(update={"ok": True, "skipped": True, "message": message})
    _checked(normal)
    if action == "detach":
        raise PackageError("restore_available", f"{target.root} 无需放弃源码注册，请重新预览普通断开。")
    return normal


def preview(root: Path, targets: list[AdapterTarget],
            action: AdapterAction) -> tuple[AdapterOperation, list[AdapterResult]]:
    if pending(root):
        raise PackageError("pending_operation", "上次接入操作尚未结束，请先运行 aiteam-app desktop repair。")
    _validate_roots(root, targets)
    current = {_key(t): t for t in registered(root)}
    record = AdapterOperation(operation=str(uuid4()), action=action, targets=[])
    results = []
    for target in distinct(targets):
        old = current.get(_key(target))
        if action == "forget" and old:
            target = old
        elif physical := managed_paths.physical_root(target.root):
            target = target.model_copy(update={"root_id": physical[1:]})
        result = _preview_target(record, target, old)
        results.append(result)
        if result.skipped:
            record.skipped.append(result)
        else:
            record.targets.append(target)
    return record, results


def change(targets: list[AdapterTarget], action: AdapterAction, *, dry_run: bool = False) -> list[AdapterResult]:
    if not targets:
        return []
    root = targets[0].program_root
    if dry_run or action == "status":
        return preview(root, targets, action)[1]
    with program_lock(root):
        from aiteam.desktop.program_state import pending as program_pending

        if program_pending(root):
            raise PackageError("pending_operation", "上次程序切换尚未完成，请先运行 aiteam-app desktop repair。")
        record, planned = preview(root, targets, action)
        if not record.targets:
            return planned
        if action == "forget":
            record.touched = len(record.targets)
            record.committed = True
            checkpoint(root, record)
            complete(root, record)
            for item in planned:
                item.message = f"已忘记 {item.root} 的接入记录，宿主配置未改动。"
            return planned
        try:
            prepare(root, record)
            results = publish(root, record)
        except Exception:
            if stored := pending(root):
                complete(root, stored)
            raise
        complete(root, record)
        published = iter(results)
        return [item if item.skipped else next(published) for item in planned]
