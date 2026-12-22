"""Explicit, recoverable registration of one Claude Code configuration root."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from aiteam.desktop import claude_assets, claude_chain, layout
from aiteam.desktop import claude_config as config
from aiteam.desktop.adapter_state import read_state, write_state
from aiteam.desktop.layout import PackageError
from aiteam.hooks import hook_versions as versions
from aiteam.hooks import http_hooks
from aiteam.paths import (
    CC_DEFAULT_CONFIG_DIR,
    CC_DEFAULT_GLOBAL_CONFIG,
    bind_cc_config_dir,
    cc_global_config_for,
    cc_main_chain_dir,
    unbind_cc_config_dir,
)
from aiteam.services import managed_paths
from aiteam.types import AdapterAction, AdapterPhase, AdapterResult, AdapterTarget

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Profile:
    root: Path
    chain: Path
    settings: Path
    global_config: Path

    @classmethod
    def selected(cls, target: AdapterTarget) -> Profile:
        root, mcp = target.root, target.global_config
        if target.host != "cc" or mcp is None or not root.is_dir() or root.resolve() != root:
            raise PackageError("invalid_profile", "请选择 Claude Code 的实际配置目录。")
        custom = root / Path(CC_DEFAULT_GLOBAL_CONFIG).name
        default_root = Path(CC_DEFAULT_CONFIG_DIR).expanduser()
        default_mcp = Path(CC_DEFAULT_GLOBAL_CONFIG).expanduser()
        allowed = {custom, cc_global_config_for(root)}
        if default_root.resolve() == root:
            allowed.add(default_mcp.parent.resolve() / default_mcp.name)
        if mcp not in allowed or mcp.parent.resolve() != mcp.parent or not mcp.parent.is_dir():
            raise PackageError("invalid_profile", "无法确认所选 Claude Code 的用户级 MCP 配置位置。")
        token = bind_cc_config_dir(root)
        try:
            chain = cc_main_chain_dir()
        finally:
            unbind_cc_config_dir(token)
        return cls(root, chain, root / "settings.json", mcp)

    def identity(self) -> list:
        return [list(managed_paths.physical_root(path) or ()) for path in (self.root, self.global_config.parent)]

    def documents(self) -> tuple[dict, dict, dict]:
        settings, has_settings = config.read_document(self.root, self.settings)
        global_settings, has_global = config.read_document(self.global_config.parent, self.global_config)
        originals = {"settings_file": has_settings, "mcp_file": has_global,
                     "hooks_table": "hooks" in settings, "mcp_table": "mcpServers" in global_settings}
        return settings, global_settings, originals

    def result(self, *, changed: bool = False, changes: list[str] | None = None) -> AdapterResult:
        chain = claude_chain.read_chain(self.root, self.chain)
        settings, global_settings, _originals = self.documents()
        entry = config.mcp_entry(global_settings)
        transport = "none" if entry is None else entry.get("type", "stdio" if entry.get("command") else "unknown")
        if transport not in ("none", "stdio", "http"):
            transport = "unknown"
        owner = chain["owner"].get("installed_by")
        if owner is None:
            has_hooks = any(versions.hook_script(handler["command"], self.chain.name)
                            for _event, _group, _index, handler in config.command_slots(settings))
            if has_hooks and claude_chain.source_baseline(self.root, {}) is not None:
                owner = "source"
            else:
                owner = "other" if has_hooks or entry is not None else "none"
        message = "已写入所选 Claude Code 配置。重开 Claude Code 后生效。" if changed else ""
        return AdapterResult(host="cc", root=self.root, ok=True, provider=owner, transport=transport,
                             hook_version=chain["current"] or "", changed=changed, needs_reload=changed,
                             message=message, changes=changes or [])


def _prior_source(target: AdapterTarget, baseline: Path | None, entry: dict | None,
                  interpreters: set[Path]) -> list[str] | None:
    if baseline is None:
        if entry is not None:
            raise PackageError("mcp_conflict", "Claude Code 已有同名 MCP，无法确认它来自原来的源码安装。")
        return None
    python = claude_chain.source_python_for(entry, interpreters)
    if python is None:
        raise PackageError("source_unavailable", "原源码安装的 Hook 与 MCP 解释器无法核验。")
    claude_chain.verify_source(target.version_dir / "materials", baseline, python)
    return [str(baseline), str(python)]


def _check_other_providers(target: AdapterTarget, profile: Profile, settings: dict, global_settings: dict,
                           chain: dict, baseline: Path | None = None) -> None:
    config.check_plugin(profile.root, settings)
    if chain["owner"].get("installed_by") == "plugin":
        raise PackageError("plugin_conflict", "旧插件留下的 Claude Code Hook 仍由插件回执管理，请先撤回旧接入。")
    checkouts = {Path.cwd()}
    if baseline is not None:
        checkouts.add(baseline)
    if target.source_root is not None:
        checkouts.add(target.source_root)
    config.check_servers(global_settings, checkouts)


def _change_plan(target: AdapterTarget, profile: Profile, active: dict | None) -> tuple[dict, dict]:
    settings, global_settings, originals = profile.documents()
    old = claude_chain.read_chain(profile.root, profile.chain)
    baseline = claude_chain.source_baseline(profile.root, old["owner"])
    _check_other_providers(target, profile, settings, global_settings, old, baseline)
    if active is None and old["owner"].get("installed_by") == "package":
        raise PackageError("profile_conflict", "桌面版 Claude Code 的接入回执缺失，请先核对原安装。")
    if active is None and old["current"] and not (old["owner"] or baseline):
        raise PackageError("owner_conflict", "Claude Code 的现有 Hook 链缺少来源回执。")
    entry = config.mcp_entry(global_settings)
    config.check_mcp_environment(entry, profile.root, target.api_url)
    current_mcp = config.mcp_fields(entry)
    if active is not None and (old != active["after"]["chain"] or current_mcp != active["after"]["mcp"]):
        raise PackageError("profile_conflict", "Claude Code 接入的来源、版本或 MCP 命令已发生变化。")
    patches, interpreters = claude_chain.registration(target, profile.chain, settings,
                                                      prior_source=baseline is not None, active=active)
    source_before = active["after"]["source"] if active is not None else _prior_source(
        target, baseline, entry, interpreters)
    planned = claude_chain.plan(target, profile.chain, prior_source=source_before is not None)
    source_after = [str(target.source_root), str(target.source_python)] if target.source_root is not None else None
    command = str(target.source_python or layout.executable(target.program_root, "aiteam"))
    args = ["-m", "aiteam.mcp.server"] if source_after else ["mcp"]
    mcp = {**(current_mcp or {}), "command": command, "args": args}
    new_owner = {"installed_by": target.provider, "baseline": str(target.source_root or target.program_root),
                 "version": planned.release.version, "previous": planned.previous}
    delta = {
        "before": {"chain": old, "mcp": current_mcp, "source": source_before},
        "after": {"chain": {"current": planned.name, "owner": new_owner}, "mcp": mcp, "source": source_after},
        "hooks": patches, "originals": originals,
        "legacy": planned.legacy.name if planned.legacy is not None and old["current"] is None else None,
    }
    connected = delta if active is None else {
        **delta, "before": active["before"], "originals": active["originals"], "legacy": active["legacy"],
        "hooks": claude_chain.compose(active["hooks"], patches),
    }
    return delta, connected


def _assert_connected(profile: Profile, active: dict, settings: dict, global_settings: dict, chain: dict) -> None:
    current_mcp = config.mcp_fields(config.mcp_entry(global_settings))
    if chain != active["after"]["chain"] or current_mcp != active["after"]["mcp"]:
        raise PackageError("profile_conflict", "Claude Code 接入的来源、版本或 MCP 命令已发生变化。")
    config.with_hooks(settings, active["hooks"], reverse=True, strict=True)


def _status(target: AdapterTarget, profile: Profile, active: dict | None) -> AdapterResult:
    result = profile.result()
    settings, global_settings, _originals = profile.documents()
    chain = claude_chain.read_chain(profile.root, profile.chain)
    try:
        _check_other_providers(target, profile, settings, global_settings, chain)
        if active is not None:
            _assert_connected(profile, active, settings, global_settings, chain)
            status = versions.current(profile.root, profile.chain)
            if not status.whole or status.kept:
                raise PackageError("hook_conflict", "Claude Code 的 Hook 版本文件缺失或已被修改。")
        elif result.provider == "package":
            raise PackageError("profile_conflict", "桌面版 Claude Code 的接入回执缺失。")
        preview_files(target, active, "status", result)
        if active is not None and result.changes:
            result.reason = "assets_incomplete"
    except PackageError as exc:
        return result.model_copy(update={"ok": False, "reason": exc.reason, "message": str(exc)})
    return result


def _for_disconnect(target: AdapterTarget, profile: Profile, active: dict | None, *, detach: bool) -> dict:
    if active is None:
        result = profile.result()
        if result.provider in ("package", "source"):
            raise PackageError("profile_conflict", "没有可核验的接入回执，请先核对 Claude Code 的安装来源。")
        return {}
    settings, global_settings, _originals = profile.documents()
    old = claude_chain.read_chain(profile.root, profile.chain)
    _check_other_providers(target, profile, settings, global_settings, old)
    _assert_connected(profile, active, settings, global_settings, old)
    delta = active
    if detach and active["before"]["source"] is not None:
        delta = {
            **active,
            "before": {"chain": {"current": None, "owner": {}}, "mcp": None, "source": None},
            "hooks": config.detach_patches(settings, active["hooks"]),
            "legacy": None,
            "skip_source_restore": True,
        }
    _resolve_direction(target, profile, delta, reverse=True)
    _check_restore(target, profile, delta)
    return delta


def _verify_prior_source(target: AdapterTarget, baseline: Path, python: Path) -> None:
    for path, label in ((baseline, "源码目录"), (python, "Python 解释器")):
        if path.is_absolute():
            try:
                path.stat()
            except FileNotFoundError as exc:
                raise PackageError("cc_prior_source_missing", f"原来的{label}已找不到：{path}。") from exc
    claude_chain.verify_source(target.version_dir / "materials", baseline, python)


def _check_restore(target: AdapterTarget, profile: Profile, delta: dict) -> None:
    before = delta["before"]
    name = before["chain"]["current"]
    if name is not None:
        manifest = versions.read_manifest(profile.root, profile.chain, name)
        if manifest is None or versions.folder_problems(profile.root, profile.chain, manifest):
            raise PackageError("source_unavailable", "原 Claude Code Hook 版本所在的目录已不可用。")
    claude_chain.restore_files(profile.root, profile.chain, delta["legacy"])
    if before["source"] is not None:
        baseline, python = before["source"]
        _verify_prior_source(target, Path(baseline), Path(python))


def _resolve_direction(target: AdapterTarget, profile: Profile, delta: dict, *, reverse: bool) -> tuple:
    before, after = delta["before"], delta["after"]
    if reverse:
        before, after = after, before
    current = claude_chain.read_chain(profile.root, profile.chain)
    for field in ("current", "owner"):
        if current[field] not in (before["chain"][field], after["chain"][field]):
            raise PackageError("hook_conflict", "Claude Code 的 Hook 版本指针或所有者已被修改。")
    settings, global_settings, _actual = profile.documents()
    originals = delta["originals"]
    # Before the first detach write all registered handlers must still match.
    # After the pointer has moved, absent handlers can be a previous attempt's work.
    strict = reverse and delta.get("skip_source_restore", False) and current == before["chain"]
    new_settings = config.with_hooks(settings, delta["hooks"], reverse=reverse, strict=strict,
                                     keep_hooks=originals["hooks_table"])
    new_global = config.with_mcp(global_settings, before["mcp"], after["mcp"], keep_table=originals["mcp_table"])
    allowed = set()
    destination = after["chain"]
    if destination["owner"].get("installed_by") == "package":
        face = "before" if reverse else "after"
        allowed = {item[face]["command"] for item in delta["hooks"] if item[face] is not None}
    config.check_package_commands(new_settings, layout.executable(target.program_root, "aiteam-host"), allowed)
    return after["chain"], current, settings, new_settings, global_settings, new_global


def _write_owner(profile: Profile, owner: dict) -> None:
    if owner:
        versions.write_owner(profile.root, profile.chain, owner)
    else:
        managed_paths.unlink(profile.root, profile.chain / versions.OWNER_FILE, missing_ok=True)


def _publish(target: AdapterTarget, profile: Profile, delta: dict, *, reverse: bool,
             deploy: bool) -> list[str]:
    destination, current, settings, new_settings, global_settings, new_global = _resolve_direction(
        target, profile, delta, reverse=reverse)
    if reverse:
        _check_restore(target, profile, delta)
    else:
        source = delta["before"]["source"]
        _check_other_providers(target, profile, settings, global_settings, current, Path(source[0]) if source else None)
        config.check_mcp_environment(config.mcp_entry(global_settings), profile.root, target.api_url)

    if deploy:
        planned = claude_chain.plan(target, profile.chain, prior_source=delta["before"]["source"] is not None)
    else:
        planned = None
    if planned is not None and planned.name != destination["current"]:
        raise PackageError("profile_conflict", "待发布的 Claude Code Hook 版本发生了变化。")
    owner, current_owner = destination["owner"], current["owner"]
    if owner != current_owner and owner.get("installed_by") == "package":
        _write_owner(profile, owner)

    changes = []
    if planned is not None:
        done = versions.prepare(planned)
        versions.commit(planned, done)
    else:
        if destination["current"] != current["current"]:
            if destination["current"] is None:
                managed_paths.unlink(profile.root, profile.chain / versions.CURRENT, missing_ok=True)
            else:
                versions.switch(profile.root, profile.chain, destination["current"])
        if reverse:
            for path, data in claude_chain.restore_files(profile.root, profile.chain, delta["legacy"]):
                managed_paths.write_bytes(profile.root, path, data)
    if destination != current:
        changes.append("Claude Code Hook 版本与安装来源")

    original = delta["originals"]
    if global_settings != new_global:
        config.write_document(profile.global_config.parent, profile.global_config, global_settings, new_global,
                              retain_empty=original["mcp_file"])
        changes.append("Claude Code 用户级 MCP")
    if settings != new_settings:
        config.write_document(profile.root, profile.settings, settings, new_settings,
                              retain_empty=original["settings_file"])
        changes.append("Claude Code Hook 注册")
    if owner != current_owner and owner.get("installed_by") != "package":
        _write_owner(profile, owner)
    return changes


def _file_plan(target: AdapterTarget, active: dict | None, action: AdapterAction) -> tuple[dict, list[str]]:
    previous = (active or {}).get("assets", {})
    if action in ("disconnect", "detach"):
        return claude_assets.restore(target.root, previous)
    return claude_assets.plan(target.root, target.materials / "plugin", previous)


def preview_files(target: AdapterTarget, active: dict | None, action: AdapterAction, result: AdapterResult) -> None:
    files, result.kept = _file_plan(target, active, action)
    result.changes = [claude_assets.summary(files, preview=True)] if files else []


def _publish_files(target: AdapterTarget, state: dict, pending: dict, *, undo: bool) -> tuple[dict, list[str]]:
    # Prepare only stages hooks. Capture the files still needing a change just before
    # publication so a concurrent install between prepare and commit is never ours to undo.
    kept = []
    if not undo and "assets" not in pending:
        edits, kept = _file_plan(target, state.get("active"), pending["action"])
        if edits:
            pending["assets"] = edits
            write_state(target, state)
    applied, late = claude_assets.publish(target.root, pending.get("assets", {}), undo=undo)
    if not undo and pending["active_after"] is not None:
        previous = (state.get("active") or {}).get("assets", {})
        files = claude_assets.receipt(previous, applied)
        if files:
            pending["active_after"]["assets"] = files
    return applied, sorted(set(kept + late))


def _pending(target: AdapterTarget, profile: Profile, state: dict, pending: dict,
             phase: AdapterPhase) -> AdapterResult:
    if phase == "finish":
        if not pending.get("completed"):
            raise PackageError("operation_pending", "Claude Code 接入尚未提交或撤回。")
        result = profile.result()
        active = pending["active_after"] if pending["completed"] == "commit" else state.get("active")
        write_state(target, {"active": active} if active else {})
        return result
    delta = pending["delta"]
    withdrawing = pending["action"] in ("disconnect", "detach")
    if phase == "prepare":
        if delta and not withdrawing and not pending.get("prepared"):
            planned = claude_chain.plan(target, profile.chain, prior_source=delta["before"]["source"] is not None)
            if planned.name != delta["after"]["chain"]["current"]:
                raise PackageError("profile_conflict", "待准备的 Claude Code Hook 版本发生了变化。")
            versions.prepare(planned)
            pending["prepared"] = True
            write_state(target, state)
        return profile.result()

    reverse = withdrawing if phase == "commit" else not withdrawing
    original_target = target
    deploy = not reverse and not withdrawing
    if withdrawing and not reverse and delta.get("legacy"):
        # Undoing a withdrawal may need to turn the original flat files back into stubs.
        source = delta["after"]["source"]
        if source is not None:
            target = target.model_copy(update={"source_root": Path(source[0]), "source_python": Path(source[1])})
        deploy = True
    changes = _publish(target, profile, delta, reverse=reverse, deploy=deploy) if delta else []
    applied, kept = _publish_files(original_target, state, pending, undo=phase == "undo")
    if applied:
        changes.append(claude_assets.summary(applied, preview=False))
    pending["completed"] = phase
    write_state(original_target, state)
    result = profile.result(changed=bool(changes), changes=changes)
    result.kept = kept
    if phase == "commit" and not withdrawing:
        settings, _global_settings, _originals = profile.documents()
        blocked = http_hooks.undelivered(settings, profile.root, http_hooks.cc_version()).get("zh")
        result.message = " ".join(filter(None, (result.message, blocked)))
    if changes and reverse and delta.get("skip_source_restore"):
        result.message = "已断开接入，已跳过原源码注册的恢复。请重开所选 Claude Code。"
    return result


def execute(target: AdapterTarget, action: AdapterAction, phase: AdapterPhase = "preview",
            operation: str = "") -> AdapterResult:
    """Read, prepare, publish or revert an explicit change to the selected profile."""
    try:
        profile = Profile.selected(target)
        state = read_state(target)
        active, pending = state.get("active"), state.get("pending")
        # Single-profile status and repair can be requested from the desktop launcher
        # after an explicit switch back to source. Only connect may change providers.
        if active and action in ("status", "repair") and (source := active["after"]["source"]):
            target = target.model_copy(update={"source_root": Path(source[0]), "source_python": Path(source[1])})
        if action == "status":
            if pending:
                raise PackageError("operation_pending", "Claude Code 有尚待恢复的接入操作。")
            return _status(target, profile, active)
        if phase != "preview" and not operation:
            raise PackageError("missing_operation", "缺少 Claude Code 接入操作编号。")
        if pending:
            if (pending["operation"], pending["action"], pending["identity"], pending["version_dir"]) != (
                    operation, action, profile.identity(), str(target.version_dir)):
                raise PackageError("operation_pending", "请先恢复所选 Claude Code 目录中未完成的接入操作。")
            return _pending(target, profile, state, pending, phase)
        if phase in ("undo", "finish"):
            return profile.result()
        if phase == "commit":
            raise PackageError("missing_operation", "尚未准备此次 Claude Code 接入。")

        if action in ("disconnect", "detach"):
            delta, connected = _for_disconnect(target, profile, active, detach=action == "detach"), None
        else:
            if action == "repair" and active is None:
                raise PackageError("profile_conflict", "没有可核验的 Claude Code 接入回执可修复。")
            delta, connected = _change_plan(target, profile, active)
        if phase == "preview":
            proposed = bool(delta and (delta["before"] != delta["after"]
                                      or any(item["before"] != item["after"] for item in delta["hooks"])))
            result = profile.result()
            preview_files(target, active, action, result)
            if proposed or result.changes:
                result.changed = True
                result.needs_reload = True
                if not result.changes:
                    result.message = "应用后请重开所选 Claude Code。"
                if delta.get("skip_source_restore"):
                    result.message = "将断开接入，原源码注册不会恢复。应用后请重开所选 Claude Code。"
            return result
        pending = {"operation": operation, "action": action, "identity": profile.identity(),
                   "version_dir": str(target.version_dir), "delta": delta, "active_after": connected}
        state = {"active": active, "pending": pending}
        write_state(target, state)
        return _pending(target, profile, state, pending, phase)
    except PackageError as exc:
        return AdapterResult(host="cc", root=target.root, ok=False, reason=exc.reason, message=str(exc))
    except (OSError, RuntimeError, ValueError, ImportError, KeyError, TypeError) as exc:
        logger.warning("Claude Code connection could not be processed (%s)", type(exc).__name__)
        return AdapterResult(host="cc", root=target.root, ok=False, reason="profile_io",
                             message="无法安全处理 Claude Code 配置，请核对接入记录与文件权限。")
