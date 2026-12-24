"""Explicit program changes. A journal precedes every irreversible phase of a host handoff."""

from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path

from aiteam import runtime
from aiteam.desktop import adapters, handoff, install, layout, program_plan, removal, resident, selection, versions
from aiteam.desktop import program_state as state
from aiteam.desktop.layout import PackageError
from aiteam.runtime import registry, upgrade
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
    warnings = [] if preview or change.action == "uninstall" else _undelivered(change)
    message += "".join(f"{line}。" for line in warnings)
    skipped = change.connections.skipped
    if skipped:
        message += "\n" + "\n".join(item.message for item in skipped)
    provider = change.target.kind if change.target else "none"
    return {"ok": True, "action": change.action, "dry_run": preview, **(removed or {}), "message": message,
            "build_id": change.desired.build_id, "provider": "package" if provider == "desktop" else provider,
            "skipped": [item.model_dump(mode="json") for item in skipped], "warnings": warnings,
            "profiles": targets, "pending_commands": change.pending_commands}


def _undelivered(change: DesktopOperation) -> list[str]:
    """Why Claude Code will not hand its tool events to OS in a changed profile, and why Codex's hooks still
    start a process each in one; each reason once, without its full stop."""
    from aiteam.desktop import claude_chain, codex_adapter

    claude, codex = ([target for target in change.connections.targets if target.host == host]
                     for host in ("cc", "codex"))
    version = claude_chain.cc_version() if claude else ""
    lines = [*(claude_chain.undelivered(target, version) for target in claude),
             *(codex_adapter.unswitched(target).removesuffix("。") for target in codex)]
    return list(dict.fromkeys(filter(None, lines)))


def _undo_preparation(root: Path, change: DesktopOperation) -> None:
    if pending := adapters.pending(root):
        if pending.operation != change.connections.operation or pending.committed:
            raise PackageError("invalid_record", "程序和宿主的恢复记录不一致，保留当前状态。")
        adapters.complete(root, pending)


def _abort_preparation(root: Path, change: DesktopOperation) -> None:
    _undo_preparation(root, change)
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
    try:
        handoff.resume(change)
        if change.action == "update":
            handoff.confirm(change)
    except (PackageError, RuntimeConflict) as exc:
        if change.action != "update" or exc.reason not in handoff.NEVER_READY:
            raise
        return _revert(root, change, exc)
    if change.action in ("uninstall", "update", "switch", "rollback"):
        state.write(root, state.PREPARED, None)
    if change.action == "uninstall":
        state.write(root, state.RETIRED, change.desired)
        state.write(root, state.PREVIOUS, None)
        state.write(root, state.LOGIN, None)
    state.write(root, state.OPERATION, None)
    if change.action == "update":
        program_plan.discard_unused(root)
    removed = removal.remove(root) if change.action == "uninstall" else None
    return _report(change, removed=removed, results=results)


def _revert(root: Path, failed: DesktopOperation, cause: PackageError | RuntimeConflict) -> dict:
    """Put back the release that was serving when the one just installed cannot start."""
    build = failed.previous.program.build_id
    new, old = (layout.release_version(root / "versions" / item) for item in (failed.desired.build_id, build))
    try:
        _replace(root, failed, "rollback")
    except (PackageError, RuntimeConflict) as exc:
        raise PackageError(exc.reason, f"更新到 {new} 没成功，换回 {old} 也没有成功。{exc}") from exc
    state.write(root, state.PREVIOUS, None)  # The release left behind cannot start, so nothing to go back to.
    why = "新版没有在规定时间内就绪。" if cause.reason in ("api_not_answering", "startup_timeout") else str(cause)
    return {"ok": False, "action": failed.action, "reason": "update_reverted", "build_id": build,
            "message": f"更新到 {new} 没成功，已换回 {old}，任务和记录都在。这一版不会再自动安装。{why}"}


def _replace(root: Path, unfinished: DesktopOperation, action: str, **options) -> dict:
    """Let another change take over one whose release was put in place but never became ready.

    The unfinished record stays in place until the new change is ready to stop and start
    services, so an interruption before that resumes from it. It also holds the user's
    login and pause choices: the current pause is the unfinished change's own.
    """
    service = unfinished.service
    resident.withdraw_unready(root, service.url, root.resolve() / "versions" / unfinished.desired.build_id)
    change, _ = program_plan.plan(root, unfinished.previous.database, action, service=service, **options)
    try:
        adapters.prepare(root, change.connections)
    except Exception:
        _undo_preparation(root, change)
        raise
    _advance(root, change, "stopping")
    return _continue(root, change)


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
            result = _take_up(root, database, prior, action, dry_run=dry_run, **options)
            if result:
                return result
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


def _take_up(root: Path, database: Path, prior: DesktopOperation, action: str, *,
             dry_run: bool, **options) -> dict | None:
    """Repair finishes a change that was cut off, and so does the same update again.
    Any other update does so first and then goes on (None)."""
    if action == "repair" and dry_run:
        return _report(prior, preview=True)
    if action not in ("repair", "update") or dry_run or (action == "update" and prior.action == "uninstall"):
        raise PackageError("pending_operation", "上次程序切换尚未完成，请运行 aiteam-app desktop repair。")
    if prior.step == "resume" and (unused := adapters.pending(root)):
        adapters.complete(root, unused)  # Prepared for a replacement that never took over.
    # Only this record knows what the user had chosen before the service was stopped for its build.
    finishing = action == "repair" or (prior.step != "prepare"
                                       and program_plan.offered_build(root, **options) == prior.desired.build_id)
    if (not finishing and prior.step == "resume" and selection.owns(root, prior.target)
            and runtime.inspect(db_path=database, url=prior.service.url).state != "running"):
        return _replace(root, prior, action, **options)  # That release did not start. Another one may.
    result = _recover(root, database, prior)
    return result if finishing else None


def _paused_by_user(root: Path) -> bool:
    """A change that was cut off leaves a pause of its own. Its record holds what the user had chosen."""
    if change := state.pending(root):
        return change.service.paused
    saved = registry.load(install.database_path(root))
    return bool(saved and saved.paused)


def update_from_application(root: Path) -> str:
    """Opening a newer installation medium updates the program. The answer is what to tell the user."""
    seed, installed = layout.running_version(), layout.selected_version(root)
    if not seed or seed.name in (installed.name, versions.previous_build(root)):
        return ""  # The release that the current one replaced was rolled back, so it waits for a request.
    offered = layout.release_version(seed)
    if not upgrade.is_upgrade(offered, layout.release_version(installed)):
        return ""
    offered_code, installed_code = (Path(selection.package(version).code_root) for version in (seed, installed))
    if (upgrade.schema_generation(offered_code) or 0) > (upgrade.readable_generation(installed_code) or 0):
        return f"新版 {offered} 会升级数据库，升级后不能退回旧版。请先看说明，再手动更新。"
    try:
        if _paused_by_user(root):
            return ""  # Nothing would show whether the new release starts. It waits until the user resumes.
        result = run("update", payload=seed.parents[1])
    except (PackageError, RuntimeConflict, OSError) as exc:
        return f"新版 {offered} 还没有装上，下次打开窗口会再试。{exc}"
    if not result["ok"]:
        return result["message"]
    return "".join(f"{line}。" for line in (f"已更新到 {offered}", *result["warnings"]))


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
