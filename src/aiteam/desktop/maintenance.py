"""Explicit program changes. A journal precedes every irreversible phase of a host handoff."""

from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path

from aiteam.desktop import adapters, handoff, install, layout, program_plan, removal, versions
from aiteam.desktop import program_state as state
from aiteam.desktop.layout import PackageError
from aiteam.runtime.registry import RuntimeConflict, same_database
from aiteam.services import managed_paths
from aiteam.types import AdapterResult, DesktopOperation, DesktopSelection


def _advance(root: Path, change: DesktopOperation, step: str) -> None:
    change.step = step
    state.write(root, state.OPERATION, change)


def _report(change: DesktopOperation, *, preview: bool = False, removed: dict | None = None,
            results: list[AdapterResult] | None = None) -> dict:
    targets = [{"host": t.host, "root": str(t.root)} for t in change.connections.targets]
    details = {(r.host, str(r.root)): r for r in results or [] if r.host == "cc" and not r.skipped}
    for target in targets:
        if result := details.get((target["host"], target["root"])):
            if preview and result.changes:
                target["changes"] = result.changes
            if result.kept:
                target["kept"] = result.kept
    message = "已核对计划，未更改程序和接入。" if preview else "已完成桌面程序操作。"
    if removed:
        message = "已处理可用的桌面接入，原数据库和源码保留。" + removed["message"]
    if not preview and change.pending_commands:
        message += "部分入口仍在使用，关闭相关进程后运行 aiteam-app desktop repair 完成替换。"
    if targets and not preview:
        message += "请重新载入对应的宿主，按宿主提示核对授信。"
    skipped = change.connections.skipped
    if skipped:
        message += "\n" + "\n".join(item.message for item in skipped)
    provider = change.target.kind if change.target else "none"
    return {"ok": True, "action": change.action, "dry_run": preview, **(removed or {}), "message": message,
            "build_id": change.desired.build_id, "provider": "package" if provider == "desktop" else provider,
            "skipped": [item.model_dump(mode="json") for item in skipped],
            "profiles": targets, "pending_commands": change.pending_commands}


def _abort_preparation(root: Path, change: DesktopOperation) -> None:
    if pending := adapters.pending(root):
        if pending.operation != change.connections.operation or pending.committed:
            raise PackageError("invalid_record", "程序和宿主的恢复记录不一致，保留当前状态。")
        adapters.complete(root, pending)
    state.write(root, state.OPERATION, None)


def _select(root: Path, change: DesktopOperation) -> None:
    previous, desired = change.previous.program, change.desired
    try:
        # Reserve the new, paused provider before publishing any program or host change.
        handoff.register(change)
    except RuntimeConflict as exc:
        if exc.reason == "source_mismatch":
            _abort_preparation(root, change)
        raise
    if change.action not in ("repair", "uninstall"):
        if previous.build_id != desired.build_id or change.previous.profiles or handoff.changes_source(change):
            state.write(root, state.PREVIOUS, change.previous)
        versions.activate(root, desired.build_id, previous.build_id)
    if change.action in ("update", "rollback", "repair"):
        change.pending_commands = versions.refresh_launchers(root, desired.build_id)
    _advance(root, change, "publish")


def _publish(root: Path, change: DesktopOperation) -> list[AdapterResult]:
    results = []
    pending = adapters.pending(root)
    if pending and pending.operation != change.connections.operation:
        raise PackageError("invalid_record", "上次宿主操作与程序切换记录不符，请先核对回执。")
    if change.step == "publish":
        if change.connections.targets and pending is None:
            raise PackageError("invalid_record", "切换中的宿主操作记录缺失。")
        if pending and not pending.committed:
            results = adapters.publish(root, pending)
        _advance(root, change, "finish")
    if pending:
        adapters.complete(root, pending)
    _advance(root, change, "resume")
    return results


def _continue(root: Path, change: DesktopOperation) -> dict:
    if change.step in ("stopping", "select"):
        handoff.stop(change)
        if change.step == "stopping":
            _advance(root, change, "select")
        _select(root, change)
    results = _publish(root, change) if change.step in ("publish", "finish") else []
    handoff.resume(change)
    if change.action in ("uninstall", "update", "switch", "rollback"):
        state.write(root, state.PREPARED, None)
    if change.action == "uninstall":
        state.write(root, state.RETIRED, change.desired)
        state.write(root, state.PREVIOUS, None)
        state.write(root, state.LOGIN, None)
    state.write(root, state.OPERATION, None)
    removed = removal.remove(root) if change.action == "uninstall" else None
    return _report(change, removed=removed, results=results)


def _recover(root: Path, database: Path, change: DesktopOperation) -> dict:
    if not same_database(database, change.previous.database):
        raise PackageError("db_mismatch", "未完成的切换使用另一份数据库，请先恢复原来的数据位置。")
    if change.step == "prepare":
        _abort_preparation(root, change)
        return {"ok": True, "action": "repair", "build_id": change.previous.program.build_id,
                "message": "已撤回中断的接入准备。原来的程序与服务保持不变。"}
    return _continue(root, change)


def run(action: str, *, dry_run: bool = False, **options) -> dict:
    root = layout.user_root()
    if not root.is_dir():
        raise PackageError("not_installed", "请先安装桌面程序。")
    with nullcontext() if dry_run else adapters.program_lock(root), state.program_data(root) as database:
        if prior := state.pending(root):
            if action != "repair":
                raise PackageError("pending_operation", "上次程序切换尚未完成，请运行 aiteam-app desktop repair。")
            return _report(prior, preview=True) if dry_run else _recover(root, database, prior)
        if action == "uninstall" and state.read(root, state.RETIRED, DesktopSelection):
            return {"ok": True, "action": action, **removal.remove(root, dry_run=dry_run)}
        if action == "repair" and (pending := adapters.pending(root)):
            if not dry_run:
                adapters.complete(root, pending)
            return {"ok": True, "action": "repair", "build_id": layout.selected_version(root).name,
                    "message": "存在未完成的接入操作。" if dry_run else "已按接入记录完成恢复。"}
        change, previews = program_plan.plan(root, database, action, dry_run=dry_run, **options)
        if dry_run:
            return _report(change, preview=True, results=previews)
        state.write(root, state.OPERATION, change)
        try:
            adapters.prepare(root, change.connections)
        except Exception:
            _abort_preparation(root, change)
            raise
        _advance(root, change, "stopping")
        return _continue(root, change)


def uninstall_from_installer(*, dry_run: bool = False) -> dict:
    """A platform uninstaller must preserve its independent recovery program until cleanup finishes."""
    root = layout.user_root()
    medium = layout.running_version()
    if not medium or medium.parents[1] == root.resolve():
        raise PackageError("missing_medium", "请从独立的安装介质执行卸载。")
    if managed_paths.metadata(root.parent, root) is None:
        return {"ok": True, "action": "uninstall", "dry_run": dry_run, "message": "未安装用户程序，无需清理。"}
    result = run("uninstall", dry_run=dry_run)
    if result.get("pending"):
        return {**result, "ok": False, "reason": "removal_pending"}
    if not dry_run:
        commands = [layout.executable(root, name) for name in layout.ENTRIES]
        if "." in result.get("kept", ()) or any(
            managed_paths.metadata(root, path) for path in (root / "CURRENT", *commands)
        ):
            return {**result, "ok": False, "reason": "removal_incomplete",
                    "message": "用户程序尚未清理完成，请保留安装介质并检查程序文件。"}
    return result


def setup(application: Path | None, *, dry_run: bool = False, login: bool = True,
          data_dir: Path | None = None) -> dict:
    version = layout.running_version()
    if not version:
        raise PackageError("missing_build", "请从安装包内运行 desktop setup。")
    seed = version.parents[1]
    if not application:
        if seed == layout.user_root().resolve():
            application = install.shell_path(seed)
        else:
            application = _shell_for(seed)
    if not application or not application.is_absolute() or not application.is_file():
        raise PackageError("missing_shell", "请用 --application 提供已安装桌面窗口程序的绝对路径。")
    if dry_run:
        try:
            data = install.preview_data(data_dir)
        except install.DataChoiceRequiredError as exc:
            data = exc.details()
        return {"ok": True, "action": "setup", "build_id": version.name, "dry_run": True,
                "message": "准备安装桌面程序。", **data}

    first = not layout.user_root().exists()
    root = install.window_installation(application, explicit=True, data_dir=data_dir, login=login)
    version = layout.selected_version(root)
    if first:
        from aiteam.desktop.resident import initialize

        initiative = initialize(root, login=login)
        if initiative.get("running"):
            install.note_initialized(root)
        if initiative.get("message"):
            return {"ok": True, "action": "setup", "build_id": version.name, "resident": initiative,
                    "message": "已安装桌面程序。" + initiative["message"]}
    return {"ok": True, "action": "setup", "build_id": version.name, "dry_run": False,
            "message": "已安装桌面程序。可在设置中单独接入各宿主。"}


def _shell_for(seed: Path) -> Path | None:
    candidates = [seed.parent / "aiteam-desktop.exe", seed.parent / "aiteam-desktop",
                  seed.parent.parent / "MacOS" / "aiteam-desktop"]
    return next((path for path in candidates if path.is_file()), None)
