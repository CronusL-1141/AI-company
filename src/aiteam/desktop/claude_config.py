"""Claude Code registration reads and reversible, field-scoped edits."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

from aiteam.desktop.layout import PackageError
from aiteam.hooks import hook_versions, http_hooks
from aiteam.hooks.hook_core import PLUGIN_KEY_PREFIX
from aiteam.services import managed_paths

MCP_NAME = "ai-team-os"
MCP_FIELDS = frozenset({"command", "args", "type"})


def read_document(root: Path, path: Path) -> tuple[dict, bool]:
    seen = managed_paths.inspect(root, path)
    if seen.kind == "absent":
        return {}, False
    if seen.kind == "file":
        try:
            document = json.loads(seen.data)
        except ValueError:
            document = None
        if isinstance(document, dict):
            return document, True
    raise PackageError("unknown_config", f"无法安全读取配置文件 {path}。")


def write_document(root: Path, path: Path, old: dict, new: dict, *, retain_empty: bool) -> None:
    if old == new:
        return
    if new or retain_empty:
        managed_paths.write_bytes(root, path, (json.dumps(new, ensure_ascii=False, indent=2) + "\n").encode())
    else:
        managed_paths.unlink(root, path, missing_ok=True)


def mapping(document: dict, key: str) -> dict:
    result = document.get(key, {})
    if not isinstance(result, dict):
        raise PackageError("unknown_config", f"无法确认 Claude Code 配置中的 {key}。")
    return result


def check_plugin(root: Path, settings: dict) -> None:
    """Unknown enablement still allows an older plugin manifest to take effect."""
    registry, _ = read_document(root, root / "plugins/installed_plugins.json")
    local, _ = read_document(root, root / "settings.local.json")
    installed = mapping(registry, "plugins")
    scopes = [mapping(settings, "enabledPlugins"), mapping(local, "enabledPlugins")]
    keys = {key for values in [installed, *scopes] for key in values if key.startswith(PLUGIN_KEY_PREFIX)}
    for key in sorted(keys):
        values = [scope[key] for scope in scopes if key in scope]
        if not values or any(value is not False for value in values):
            raise PackageError("plugin_conflict", "请先停用 AI Team OS 的旧 Claude Code 插件并重开该宿主。")


def _same_provider(entry: object) -> bool:
    if not isinstance(entry, dict):
        return False
    if entry.get("args") == ["-m", "aiteam.mcp.server"]:
        return True
    command = entry.get("command")
    return (isinstance(command, str) and Path(command).stem.lower() == "aiteam"
            and entry.get("args") == ["mcp"])


def check_servers(global_settings: dict, checkouts: set[Path]) -> None:
    if any(key != MCP_NAME and _same_provider(entry) for key, entry in mapping(global_settings, "mcpServers").items()):
        raise PackageError("mcp_conflict", "Claude Code 的全局配置还有一个 AI Team OS MCP 提供方。")
    projects = mapping(global_settings, "projects")
    if any(_project_has_server(project) for project in projects.values()
           if isinstance(project, dict)):
        raise PackageError("project_mcp_conflict", "Claude Code 的项目配置已有同名 MCP，请先处理重复提供方。")
    for checkout in sorted(checkouts):
        project_settings, _ = read_document(checkout, checkout / ".mcp.json")
        if _project_has_server(project_settings):
            raise PackageError("project_mcp_conflict", "源码项目已有同名 MCP，请先处理项目注册。")


def _project_has_server(project: dict) -> bool:
    return any(key == MCP_NAME or _same_provider(entry) for key, entry in mapping(project, "mcpServers").items())


def mcp_entry(document: dict) -> dict | None:
    servers = mapping(document, "mcpServers")
    value = servers.get(MCP_NAME)
    if MCP_NAME in servers and not isinstance(value, dict):
        raise PackageError("mcp_conflict", "Claude Code 同名 MCP 的配置无法核验。")
    return value


def check_mcp_environment(entry: dict | None, root: Path, api_url: str) -> None:
    env = (entry or {}).get("env", {})
    if not isinstance(env, dict):
        raise PackageError("mcp_conflict", "Claude Code 的 MCP 环境配置无法核验。")
    for name, value in env.items():
        key = name.upper()
        if (key in {"AITEAM_DB_PATH", "AITEAM_DATA_DIR", "AITEAM_DESKTOP_ROOT", "AITEAM_DESKTOP_VERSION_DIR"}
                or (key == "AITEAM_API_URL" and value != api_url)
                or (key == "CLAUDE_CONFIG_DIR" and value != str(root))):
            raise PackageError("mcp_conflict", "Claude Code 的 MCP 环境指定了其他数据或连接位置，请先核对。")


def mcp_fields(entry: dict | None) -> dict | None:
    return None if entry is None else {key: value for key, value in entry.items() if key in MCP_FIELDS}


def with_mcp(document: dict, before: dict | None, after: dict | None, *, keep_table: bool) -> dict:
    entry = mcp_entry(document)
    current = mcp_fields(entry)
    if current == after:
        return document
    if current != before:
        raise PackageError("mcp_conflict", "Claude Code 的 AI Team OS MCP 命令或传输方式已被修改。")
    result = copy.deepcopy(document)
    servers = result.setdefault("mcpServers", {})
    custom = {key: value for key, value in (entry or {}).items() if key not in MCP_FIELDS}
    if after is not None:
        servers[MCP_NAME] = {**custom, **after}
    elif custom:
        raise PackageError("mcp_conflict", "Claude Code 的 AI Team OS MCP 包含用户配置，请先核对该注册。")
    else:
        del servers[MCP_NAME]
        if not servers and not keep_table:
            del result["mcpServers"]
    return result


def command_slots(document: dict):
    """Yield the event, group and handler for the slots OS can own, in settings order.

    A process hook, or an http hook of OS's own, which carries the command it replaced
    (aiteam.hooks.http_hooks): both are known by their ``command``.
    """
    for event, groups in mapping(document, "hooks").items():
        if groups is None:
            continue
        if not isinstance(groups, list):
            raise PackageError("unknown_config", "Claude Code 的 Hook 配置必须是分组列表。")
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                raise PackageError("unknown_config", "Claude Code 的 Hook 分组无法核验。")
            for index, handler in enumerate(group["hooks"]):
                if (isinstance(handler, dict) and isinstance(handler.get("command"), str)
                        and (handler.get("type") == "command" or http_hooks.is_ours(handler))):
                    yield event, group, index, handler


def fingerprint(handler: dict | None) -> dict | None:
    """The receipt keeps only the managed command (an http hook's address too) and a digest of the
    complete handler."""
    if handler is None:
        return None
    address = {"url": handler["url"]} if handler.get("type") == "http" else {}
    return {"command": handler["command"], **address, "sha256": _digest(handler)}


def with_face(handler: dict, face: dict) -> dict:
    """``handler`` made the process or http hook ``face`` (a fingerprint) names; its other fields stay."""
    changed = {**handler, "type": "http" if "url" in face else "command", "command": face["command"]}
    changed.pop("url", None)
    return {**changed, "url": face["url"]} if "url" in face else changed


def _digest(value: dict) -> str:
    encoded = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _matching_slots(document: dict, event_name: str, *commands: str):
    return [(group, index, handler) for event, group, index, handler in command_slots(document)
            if event == event_name and handler["command"] in commands]


def _slot_conflict(event: str) -> PackageError:
    return PackageError("hook_conflict", f"Claude Code 的 {event} 中有已改动或重复的 AI Team OS Hook。")


def timeout_of(patch: dict, side: str) -> int | None:
    """The timeout of the handler ``before`` or ``after`` the patch; v1.19.0 changed none and wrote it down once."""
    return patch.get("timeout_before", patch.get("timeout")) if side == "before" else patch.get("timeout")


def _made(handler: dict, patch: dict, side: str) -> dict:
    """``handler`` as it is ``before`` or ``after`` the patch; the fields that are not OS's stay."""
    timeout = timeout_of(patch, side)
    return {**with_face(handler, patch[side]), **({} if timeout is None else {"timeout": timeout})}


def _group_by_digest(groups: list[dict], event: str, digest: str) -> dict:
    matches = [group for group in groups if _digest(group) == digest]
    if len(matches) != 1:
        raise _slot_conflict(event)
    return matches[0]


def _group_index(groups: list[dict], group: dict) -> int:
    return next(index for index, candidate in enumerate(groups) if candidate is group)


def _insert_handler(document: dict, patch: dict, side: str) -> None:
    event, matcher = patch["event"], patch["matcher"]
    groups = document.setdefault("hooks", {}).get(event)
    handler = _made({}, patch, side)
    if placement := patch.get("restore_in_group"):
        group = _group_by_digest(groups or [], event, placement["sha256"])
        group["hooks"].insert(placement["index"], handler)
        return
    if groups is None:
        groups = document["hooks"][event] = []
    place = patch.get("taken_from", {})
    position = place.get("group", len(groups))
    if place and "frame" not in place:
        # The group it was in. Where the user has moved groups since, the first with the same matcher.
        there = next((group for group in (*groups[position:position + 1], *groups)
                      if group.get("matcher", "") == matcher), None)
        if there is not None:
            there["hooks"].insert(place["index"], handler)
            return
    group = {**place.get("frame", {"matcher": matcher} if matcher else {}), "hooks": [handler]}
    if digest := patch.get("restore_before_group"):
        following = _group_by_digest(groups, event, digest)
        groups.insert(_group_index(groups, following), group)
    else:
        groups.insert(position, group)


def _remove_handler(document: dict, patch: dict, group: dict, index: int) -> bool:
    """Remove the handler and return whether its group stays in the document."""
    event = patch["event"]
    del group["hooks"][index]
    groups = document["hooks"][event]
    if placement := patch.get("restore_in_group"):
        if index != placement["index"] or _group_by_digest(groups, event, placement["sha256"]) is not group:
            raise _slot_conflict(event)
    if group["hooks"] or not patch["created_group"] or set(group) - {"hooks", "matcher"}:
        if "restore_before_group" in patch:
            raise _slot_conflict(event)
        return True
    position = _group_index(groups, group)
    del groups[position]
    if digest := patch.get("restore_before_group"):
        following = _group_by_digest(groups, event, digest)
        if _group_index(groups, following) != position:
            raise _slot_conflict(event)
    elif "restore_before_group" in patch and position != len(groups):
        raise _slot_conflict(event)
    if not groups:
        del document["hooks"][event]
    return False


def take_out(document: dict, patches: list[dict]) -> list[dict]:
    """The patches that remove a handler, in the order given, each with the place it has when its turn comes.

    Undone the other way round, each goes back exactly there. ``frame``: the other fields of the group, where
    the handler was the last one in it and the group goes too.
    """
    snapshot, placed = copy.deepcopy(document), []
    for patch in patches:
        [(group, index, _handler)] = _matching_slots(snapshot, patch["event"], patch["before"]["command"])
        place = {"group": _group_index(snapshot["hooks"][patch["event"]], group), "index": index}
        if not _remove_handler(snapshot, patch, group, index):
            place["frame"] = {key: value for key, value in group.items() if key != "hooks"}
        placed.append({**patch, "taken_from": place})
    return placed


def detach_patches(document: dict, registered: list[dict]) -> list[dict]:
    """Plan reversible removal of the already-verified handlers without restoring their old commands."""
    snapshot = copy.deepcopy(document)
    detached = []
    for original in reversed(registered):
        if original["after"] is None:
            continue  # taken out when the release stopped registering it
        patch = {**original, "before": None}
        event = patch["event"]
        matches = _matching_slots(snapshot, event, patch["after"]["command"])
        if len(matches) != 1:
            raise _slot_conflict(event)
        group, index, handler = matches[0]
        if fingerprint(_made({}, patch, "after")) != patch["after"]:
            raise PackageError("hook_conflict", f"Claude Code 的 {event} 中有无法安全撤回的自定义 Hook 配置。")
        groups = snapshot["hooks"][event]
        position = _group_index(groups, group)
        if _remove_handler(snapshot, patch, group, index):
            digest = _digest(group)
            _group_by_digest(groups, event, digest)
            patch["restore_in_group"] = {"sha256": digest, "index": index}
        else:
            digest = None
            if position < len(groups):
                digest = _digest(groups[position])
                _group_by_digest(groups, event, digest)
            patch["restore_before_group"] = digest
        detached.append(patch)
    return detached[::-1]


def with_hooks(document: dict, patches: list[dict], *, reverse: bool = False,
               strict: bool = False, keep_hooks: bool = False) -> dict:
    """Replay only known before/after slots, preserving unrelated files and groups."""
    result = copy.deepcopy(document)
    for patch in reversed(patches) if reverse else patches:
        event, matcher = patch["event"], patch["matcher"]
        side = "before" if reverse else "after"
        before, after = patch["after" if reverse else "before"], patch[side]
        commands = [face["command"] for face in (before, after) if face is not None]
        matches = _matching_slots(result, event, *commands)
        if not matches:
            if before is None:
                _insert_handler(result, patch, side)
            elif after is not None or strict:
                raise _slot_conflict(event)
            continue
        if len(matches) != 1:
            raise _slot_conflict(event)
        group, index, handler = matches[0]
        if group.get("matcher", "") != matcher:
            raise _slot_conflict(event)
        value = fingerprint(handler)
        if value == after and not strict:
            continue
        if value != before:
            raise _slot_conflict(event)
        if after is not None:
            group["hooks"][index] = _made(handler, patch, side)
        else:
            _remove_handler(result, patch, group, index)
    if not keep_hooks and result.get("hooks") == {}:
        del result["hooks"]
    return result


def check_package_commands(document: dict, executable: Path, allowed: set[str]) -> None:
    for _event, _group, _index, handler in command_slots(document):
        command = handler["command"]
        if command in allowed:
            continue
        try:
            args = hook_versions.command_args(command)
        except ValueError:
            continue
        if Path(args[0]) == executable and args[1:3] == ["hook", "cc"]:
            raise PackageError("hook_conflict", "Claude Code 仍有无法核验的桌面版 Hook 命令。")
