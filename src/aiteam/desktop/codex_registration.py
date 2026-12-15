"""Edit Codex registration in place because native trust keys depend on slot positions."""

from __future__ import annotations

from collections.abc import Iterator
from copy import deepcopy
from pathlib import Path

from aiteam.desktop.layout import PackageError
from aiteam.hooks.hook_versions import command_args
from aiteam.services.codex_release import handler_command, handler_command_key, hook_operand


def _groups(document: dict) -> dict:
    hooks = document.get("hooks", {})
    if not isinstance(hooks, dict):
        raise PackageError("codex_hooks_invalid", "Codex hooks.json 的 hooks 必须是对象。")
    return hooks


def _handlers(groups: list) -> Iterator[tuple[int, int, dict]]:
    if not isinstance(groups, list):
        raise PackageError("codex_hooks_invalid", "Codex Hook 事件的声明必须是数组。")
    for group_index, group in enumerate(groups):
        if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
            raise PackageError("codex_hooks_invalid", "Codex Hook 组的声明无法解析。")
        for handler_index, handler in enumerate(group["hooks"]):
            if not isinstance(handler, dict):
                raise PackageError("codex_hooks_invalid", "Codex Hook handler 的声明无法解析。")
            yield group_index, handler_index, handler


def _argv(handler: dict) -> list[str]:
    command = handler_command(handler)
    if isinstance(command, str):
        try:
            return command_args(command)
        except ValueError:
            pass
    return []


def _operand(args: list[str]) -> Path | None:
    operand = hook_operand(args) if args else None
    return Path(operand) if operand is not None else None


def _event_commands(groups: list) -> dict[str, str]:
    return {operand.name: handler["command"] for _, _, handler in _handlers(groups)
            if (operand := _operand(_argv(handler))) is not None}


def _same_command(left: list[str], right: list[str]) -> bool:
    if len(left) != len(right):
        return False
    return all(Path(a).resolve() == Path(b).resolve() if Path(a).is_absolute() and Path(b).is_absolute() else a == b
               for a, b in zip(left, right))


def _conflict(event: str) -> PackageError:
    return PackageError("codex_slot_conflict", f"Codex {event} 的 Hook 槽位已改动或无法核实。"
                        "请在 Codex 中核对该槽位，原注册已保留。")


def plan(document: dict, desired: dict, prior: dict, observer: Path) -> tuple[dict, set[str]]:
    """Record only OS commands being replaced and new groups appended at the tail."""
    changes: dict = {"slots": [], "groups": []}
    registered: set[str] = set()
    known = {name for groups in [*desired.values(), *prior.values()] for name in _event_commands(groups)}
    events = _groups(document)
    legacy = observer.with_name("ai-team-os")
    physical_observer, physical_legacy = observer.resolve(), legacy.resolve()
    for event, groups in events.items():
        desired_commands = _event_commands(desired.get(event, []))
        prior_commands = _event_commands(prior.get(event, []))
        present: set[str] = set()
        for group_index, index, handler in _handlers(groups):
            args = _argv(handler)
            operand = _operand(args)
            command = handler_command(handler)
            if operand is None:
                if isinstance(command, str) and (str(observer) in command or str(legacy) in command
                                                 or (not args and any(name in command for name in known))):
                    raise _conflict(event)
                continue
            relative = not operand.is_absolute()
            physical_parent = operand.parent.resolve() if not relative else None
            old_mirror = operand.parent == legacy or (physical_legacy != physical_observer
                                                       and physical_parent == physical_legacy)
            if old_mirror or physical_parent != physical_observer:
                if old_mirror or operand.name in known:
                    raise PackageError("codex_legacy_hook", f"Codex {event} 的同名 Hook 指向其它目录。"
                                        "请在 Codex 中核对旧注册，避免保留两次调用。")
                continue
            registered.add(operand.name)
            if operand.name not in desired_commands:
                continue  # a retired declaration stays where the user has it
            if operand.name in present:
                raise _conflict(event)
            present.add(operand.name)
            before = prior_commands.get(operand.name)
            after = desired_commands[operand.name]
            if before is None or not _same_command(args, command_args(before)):
                raise _conflict(event)
            if command != after:
                changes["slots"].append({"event": event, "group": group_index, "index": index,
                                         "key": handler_command_key(handler), "before": command, "after": after})
        _append_missing(changes, event, desired.get(event, []), present, len(groups), existing=True)
    for event in desired.keys() - events.keys():
        _append_missing(changes, event, desired[event], set(), 0, existing=False)
    return changes, registered


def _append_missing(changes: dict, event: str, groups: list, present: set[str],
                    start: int, *, existing: bool) -> None:
    for group in groups:
        missing = [handler for handler in group["hooks"] if _operand(_argv(handler)).name not in present]
        if missing:
            changes["groups"].append({"event": event, "group": start,
                                      "value": {**group, "hooks": missing}, "existing": existing})
            start += 1


def _apply_slot(events: dict, slot: dict, forward: bool) -> None:
    event, key = slot["event"], slot["key"]
    source, destination = ("before", "after") if forward else ("after", "before")
    try:
        handler = events[event][slot["group"]]["hooks"][slot["index"]]
        command = handler[key]
    except (KeyError, IndexError, TypeError) as exc:
        raise _conflict(event) from exc
    owned = (slot[source], slot[destination])
    if handler_command(handler) != command or command not in owned:
        raise _conflict(event)
    if any(other is not handler and handler_command(other) in owned
           for _, _, other in _handlers(events[event])):
        raise _conflict(event)
    handler[key] = slot[destination]


def _apply_group(events: dict, change: dict, forward: bool) -> None:
    event, index, value = change["event"], change["group"], change["value"]
    if not forward and event not in events:
        if change["existing"]:
            raise _conflict(event)
        return
    groups = events.setdefault(event, [])
    if index > len(groups):
        raise _conflict(event)
    if index == len(groups):
        if forward:
            groups.append(value)
        return
    if groups[index] != value:
        raise _conflict(event)
    if not forward:
        if index != len(groups) - 1:
            raise PackageError("codex_slot_conflict", f"撤下 Codex {event} 的 Hook 会移动第三方授信槽位。"
                                "请先在 Codex 中核对注册顺序。")
        groups.pop()
        if not groups and not change["existing"]:
            events.pop(event)


def _apply_tail_handler(events: dict, change: dict, forward: bool) -> None:
    event, index, value = change["event"], change["index"], change["value"]
    try:
        handlers = events[event][change["group"]]["hooks"]
    except (KeyError, IndexError, TypeError) as exc:
        raise _conflict(event) from exc
    if index == len(handlers):
        if forward:
            handlers.append(value)
        return
    if index > len(handlers) or handlers[index] != value:
        raise _conflict(event)
    if not forward:
        if index != len(handlers) - 1:
            raise _conflict(event)
        handlers.pop()


def apply(document: dict, changes: dict, *, forward: bool) -> dict:
    """Apply a journal in either direction; a third value refuses the entire manifest edit."""
    result = deepcopy(document)
    events = _groups(result)
    tails = changes.get("tails", [])
    if changes["slots"] or changes["groups"] or tails:
        result["hooks"] = events
    if forward:
        for group in changes["groups"]:
            _apply_group(events, group, forward)
    for slot in changes["slots"]:
        _apply_slot(events, slot, forward)
    for handler in tails if forward else reversed(tails):
        _apply_tail_handler(events, handler, forward)
    if not forward:
        for group in reversed(changes["groups"]):
            _apply_group(events, group, forward)
    return result


def source_removal(document: dict, history: list[dict]) -> dict:
    """Journal the original source slots taken over by later registration edits."""
    appended = {(group["event"], group["group"]) for entry in history for group in entry["groups"]}
    owned: dict[tuple[str, int], set[int]] = {}
    for entry in history:
        for slot in entry["slots"]:
            position = slot["event"], slot["group"]
            if position not in appended:
                owned.setdefault(position, set()).add(slot["index"])

    events = _groups(document)
    groups, tails = [], []
    for (event, group_index), indices in sorted(owned.items()):
        group = events[event][group_index]
        handlers = group["hooks"]
        if indices == set(range(len(handlers))):
            groups.append({"event": event, "group": group_index, "value": group, "existing": group_index > 0})
            continue
        for index in sorted(indices):
            tails.append({"event": event, "group": group_index, "index": index, "value": handlers[index]})
    change = {"slots": [], "groups": groups, "tails": tails}
    apply(document, change, forward=False)
    return change


def references_launcher(document: dict, launcher: Path) -> bool:
    """A retained native registration can still keep the desktop executable in use."""
    for groups in _groups(document).values():
        for _, _, handler in _handlers(groups):
            args = _argv(handler)
            if args and Path(args[0]).is_absolute() and Path(args[0]).resolve() == launcher.resolve():
                return True
    return False
