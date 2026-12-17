"""Resolve a requested program change without taking ownership of unselected host profiles."""

from __future__ import annotations

from pathlib import Path

from aiteam.desktop import adapters, handoff, install, layout, removal, selection, versions
from aiteam.desktop import program_state as state
from aiteam.desktop.layout import PackageError
from aiteam.runtime import provider as providers
from aiteam.runtime import restart, upgrade
from aiteam.runtime.registry import RuntimeConflict
from aiteam.types import (
    AdapterResult,
    AdapterTarget,
    DesktopOperation,
    DesktopRollback,
    DesktopSelection,
    RuntimeStatus,
)

# The first read of a fresh copy is slow, above all while a Windows scanner inspects it.
_SELF_CHECK_SECONDS = 120


def _stored_version(root: Path, name: str) -> Path:
    if not layout.valid_build_id(name):
        raise PackageError("invalid_pointer", "待切换的构建号不正确。")
    version = root.resolve() / "versions" / name
    if version.resolve() != version:
        raise PackageError("invalid_pointer", "待切换的构建目录不正确。")
    layout.check_version(version)
    return version


def _self_check(version: Path, db: Path) -> None:
    """A release imports itself and says whether it knows this database's structure. The service keeps running."""
    result = restart.preflight("", 0, db_path=db, target=selection.package(version), limit=_SELF_CHECK_SECONDS)
    # The program is replaced as a whole, so its service need not accept this release's clients.
    if not result["success"] and result["error"] != "contract_mismatch":
        raise PackageError("self_check_failed",
                           f"构建 {version.name} 没有通过启动自检，没有切换过去。{result['detail']}")


def _stage(root: Path, seed: Path, db: Path) -> Path:
    """Copy a release and admit it as the prepared update only once it passed its own check."""
    version = versions.stage(root, seed)
    removal.capture(root, version.name, seed=seed)
    try:
        _self_check(version, db)
    except (PackageError, RuntimeConflict):
        state.write(root, state.PREPARED, None)
        discard_unused(root)
        raise
    return version


def discard_unused(root: Path) -> None:
    """Keep the current release, the one it replaced and a prepared update."""
    prepared = state.read(root, state.PREPARED, DesktopSelection)
    kept = {layout.selected_version(root).name, versions.previous_build(root), prepared and prepared.build_id}
    removal.prune(root, {build for build in kept if build})


def offered_build(root: Path, *, payload: Path | None = None, finish: bool = False) -> str:
    """The build an update with these options would install, empty when there is none."""
    if finish:
        prepared = state.read(root, state.PREPARED, DesktopSelection)
        return prepared.build_id if prepared else ""
    seed = payload or install.application_payload(root)
    return layout.selected_version(seed.resolve()).name if seed else ""


def _last_opened(root: Path) -> Path:
    seed = install.application_payload(root)
    if not seed:
        raise PackageError("missing_payload", "请从新安装的桌面应用打开一次，或用 --payload 指定安装包中的程序目录。")
    installed, offered = (layout.release_version(layout.selected_version(place)) for place in (root, seed))
    if upgrade.is_upgrade(installed, offered):
        raise PackageError("older_payload", f"最近打开的安装包 {offered} 比已安装的 {installed} 旧，没有可用的更新。")
    return seed


def _upgrade(root: Path, db: Path, current: DesktopSelection, payload: Path | None,
             finish: bool, dry_run: bool) -> tuple[DesktopSelection, Path]:
    if finish:
        if payload:
            raise PackageError("unexpected_payload", "完成已准备的更新时无需再指定安装包。")
        candidate = state.read(root, state.PREPARED, DesktopSelection)
        if not candidate:
            raise PackageError("not_prepared", "没有已准备的更新。")
        return candidate, _stored_version(root, candidate.build_id)
    seed = payload or _last_opened(root)
    if seed.resolve() == root.resolve():
        raise PackageError("invalid_payload", "请使用独立安装包中的程序目录。")
    incoming = versions.inspect_payload(seed) if dry_run else _stage(root, seed, db)
    candidate = current.model_copy(update={"build_id": incoming.name})
    if not dry_run:
        state.write(root, state.PREPARED, candidate)
    return candidate, incoming


def _destinations(root: Path, version: Path, url: str, before: DesktopRollback,
                  switch: DesktopSelection | None, restore: list[AdapterTarget]) -> list[AdapterTarget]:
    """Only a switch changes host sources. Its inverse applies to the same physical profiles."""
    previous = {(t.host, t.root, t.root_id): t for t in restore}
    destinations = []
    for item in adapters.registered(root):
        target = item.model_copy(update={"version_dir": version, "api_url": url})
        source = switch or previous.get((item.host, item.root, item.root_id))
        if source and (source.source_root, source.source_python) != (item.source_root, item.source_python):
            before.profiles.append(item)
            target = target.model_copy(update={
                "source_root": source.source_root, "source_python": source.source_python,
            })
        destinations.append(target)
    return destinations


def plan(root: Path, db: Path, action: str, *, payload: Path | None = None, finish: bool = False,
         provider: str = "", checkout: Path | None = None, python: Path | None = None,
         service: RuntimeStatus | None = None, dry_run: bool = False) -> tuple[DesktopOperation, list[AdapterResult]]:
    """*service* is what an unfinished change recorded before it stopped the service. The pause
    seen now is that change's own and must not pass for the user's."""
    before = state.prior_state(root, db)
    current = before.program
    target = before.provider
    version = layout.selected_version(root)
    restore = []
    if action == "update":
        desired, version = _upgrade(root, db, current, payload, finish, dry_run)
        if selection.owns(root, target):
            target = selection.package(version)
    elif action == "switch" and provider == "package" and not checkout and not python:
        desired = DesktopSelection(build_id=version.name)
        target = selection.package(version)
    elif action == "switch" and provider == "source":
        desired = selection.source(version, checkout, python)
        target = selection.target(root, desired)
    elif action == "rollback":
        prior = state.rollback_target(root, db)
        desired = prior.program
        version = _stored_version(root, desired.build_id)
        if desired.build_id == current.build_id:
            target, restore = prior.provider, prior.profiles
        else:
            if layout.selected_version(root, previous=True) != version:
                raise PackageError("version_conflict", "上一版指针已改变，请核实安装记录。")
            _self_check(version, db)
            if selection.owns(root, target):
                target = selection.package(version)
    elif action in ("repair", "uninstall"):
        desired = current
        if action == "uninstall" and selection.owns(root, target):
            target = None
    else:
        raise PackageError("invalid_operation", "切换到安装包用 --to package，切回源码用 --to source --root <目录>。")

    if target and not providers.same(before.provider, target):
        if limit := providers.desktop_limit(db, switching=True):
            raise limit
        providers.validate(target)
    recorded = service is not None
    service = service or handoff.inspect(db)
    destinations = _destinations(root, version, service.url, before, desired if action == "switch" else None, restore)
    operation = "disconnect" if action == "uninstall" else "repair" if action == "repair" else "connect"
    if dry_run and version.parent.parent != root:
        # The new files are still on the read-only medium. Check the current registrations here.
        # A real update checks the selected release again at its final, versioned path.
        destinations = [t.model_copy(update={"version_dir": layout.selected_version(root)}) for t in destinations]
    connections, previews = adapters.preview(root, destinations, operation)
    if dry_run and version.parent.parent != root:
        # Registration needs the installed launcher, file counts need the incoming release.
        from aiteam.desktop import adapter_state, claude_adapter

        for item, result in zip(destinations, previews, strict=True):
            if item.host == "cc" and not item.source_root and not result.skipped:
                incoming = item.model_copy(update={"version_dir": version})
                claude_adapter.preview_files(incoming, adapter_state.read_state(item).get("active"), operation, result)
    change = DesktopOperation(action=action, previous=before, desired=desired, service=service,
                              target=target, connections=connections)
    if not recorded:
        handoff.stop(change, preview=True)
    return change, previews
