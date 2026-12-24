"""Edit Codex registration in place because native trust keys depend on slot positions."""

from __future__ import annotations

from collections.abc import Iterator
from copy import deepcopy
from pathlib import Path

from aiteam.desktop.layout import PackageError
from aiteam.hooks.hook_versions import command_args
from aiteam.mcp import codex_hooks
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


def has_calls(document: dict) -> bool:
    """Whether Codex is registered to call the service itself for some event."""
    return any(codex_hooks.owns(handler) for groups in _groups(document).values()
               for _, _, handler in _handlers(groups))


def concerns_calls(changes: dict) -> bool:
    """Whether a journal needs a program that knows the calls: earlier ones only read commands in place."""
    handlers = [slot[form] for slot in changes["slots"] for form in ("before", "after")]
    handlers += [handler for group in changes["groups"] for handler in group["value"]["hooks"]]
    return bool(changes.get("removed")) or any(map(codex_hooks.owns, handlers))


def plan(document: dict, desired: dict, prior: dict, observer: Path, *, append: bool = True) -> tuple[dict, set[str]]:
    """Record only OS commands being replaced and, with ``append``, new groups for the missing ones at the tail."""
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
        if append:
            _append_missing(changes, event, desired.get(event, []), present, len(groups), existing=True)
    for event in desired.keys() - events.keys() if append else ():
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


def journal(before: dict, after: dict) -> dict:
    """What turns one manifest into the other, position by position, so that it can also be taken back.

    A command that only changed its text is recorded as text, the one form every desktop release reads.
    """
    changes: dict = {"slots": [], "groups": [], "tails": [], "removed": []}
    old_events, new_events = _groups(before), _groups(after)
    for event in dict.fromkeys([*old_events, *new_events]):
        old, new = old_events.get(event, []), new_events.get(event, [])
        for group, (was, now) in enumerate(zip(old, new)):
            if {**was, "hooks": []} != {**now, "hooks": []}:
                raise _conflict(event)
            for index, (left, right) in enumerate(zip(was["hooks"], now["hooks"])):
                if left != right:
                    changes["slots"].append({"event": event, "group": group, "index": index, **_slot(left, right)})
            shared = min(len(was["hooks"]), len(now["hooks"]))
            changes["tails"] += _positions(event, group, shared, now["hooks"])
            changes["removed"] += [{**change, "around": {**was, "hooks": []}}
                                   for change in _positions(event, group, shared, was["hooks"])]
        changes["removed"] += [{"event": event, "group": group, "value": old[group]}
                               for group in range(len(new), len(old))]
        changes["groups"] += [{"event": event, "group": group, "value": new[group], "existing": event in old_events}
                              for group in range(len(old), len(new))]
    return changes


def _positions(event: str, group: int, start: int, handlers: list) -> list[dict]:
    return [{"event": event, "group": group, "index": index, "value": handlers[index]}
            for index in range(start, len(handlers))]


def _slot(before: dict, after: dict) -> dict:
    key = handler_command_key(before)
    if key in before and key in after and {**before, key: after[key]} == after:
        return {"key": key, "before": before[key], "after": after[key]}
    return {"before": before, "after": after}


def _same(handler: dict, value: dict) -> bool:
    """The same OS registration, whatever limit the user gave it."""
    command = handler_command(value)
    return codex_hooks.owns(handler) and codex_hooks.owns(value) or (
        command is not None and handler_command(handler) == command)


def _exchanged(handler: dict, source: dict, destination: dict) -> dict | None:
    """``handler`` in the other of its two recorded forms, None when it is in neither.

    What the user has set since on anything the two forms share stays, and so does a limit of their own.
    """
    fields = {key for key in source.keys() | destination.keys() if source.get(key) != destination.get(key)}
    fields.discard("timeout")
    if all(handler.get(key) == destination.get(key) for key in fields):
        return handler
    if any(handler.get(key) != source.get(key) for key in fields):
        return None
    kept = {key: value for key, value in handler.items()
            if key not in fields and (key != "timeout" or value != source.get("timeout"))}
    return {**destination, **kept}


def _apply_slot(events: dict, slot: dict, forward: bool) -> None:
    event = slot["event"]
    try:
        handlers, index = events[event][slot["group"]]["hooks"], slot["index"]
        handler = handlers[index]
    except (KeyError, IndexError, TypeError) as exc:
        raise _conflict(event) from exc
    before, after = slot["before"], slot["after"]
    if "key" in slot:
        if handler_command_key(handler) != slot["key"]:
            raise _conflict(event)
        before, after = ({slot["key"]: command} for command in (before, after))
    changed = _exchanged(handler, *((before, after) if forward else (after, before)))
    if changed is None or any(other is not handler and (_same(other, before) or _same(other, after))
                              for _, _, other in _handlers(events[event])):
        raise _conflict(event)
    handlers[index] = changed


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
    left = {**value, "hooks": []}  # in its place while groups of others are behind it
    if groups[index] not in (value, left):
        raise _conflict(event)
    if forward:
        groups[index] = value
        return
    groups[index] = left
    if index == len(groups) - 1:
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


def _withdraw(events: dict, change: dict) -> None:
    """Take a handler out, or every handler of a group. One that is gone already is fine."""
    event, value = change["event"], change["value"]
    groups = events.get(event, [])
    for wanted in reversed(value["hooks"] if "index" not in change else [value]):
        place = next(((group, index) for group, index, handler in _handlers(groups) if _same(handler, wanted)), None)
        if place is None:
            continue
        group, index = place
        handlers = groups[group]["hooks"]
        if index != len(handlers) - 1:
            raise _conflict(event)
        handlers.pop()
        # Not where it was recorded: the group was made for it (_put_back).
        if not handlers and group == len(groups) - 1 and ("index" not in change or group != change["group"]):
            groups.pop()


def _put_back(events: dict, change: dict) -> None:
    """Return what was withdrawn: a handler to its place, and to a group at the end when that is taken or gone."""
    group, value = change["group"], deepcopy(change["value"])
    groups = events.setdefault(change["event"], [])
    wanted = value["hooks"] if "index" not in change else [value]
    if any(_same(handler, other) for _, _, handler in _handlers(groups) for other in wanted):
        return
    if "index" not in change:
        groups.append(value)
        return
    place = groups[group] if group < len(groups) else {}
    if {**place, "hooks": []} == change["around"] and len(place["hooks"]) == change["index"]:
        place["hooks"].append(value)
    else:
        groups.append({**change["around"], "hooks": [value]})


def apply(document: dict, changes: dict, *, forward: bool) -> dict:
    """Apply a journal in either direction; a third value refuses the entire manifest edit."""
    result = deepcopy(document)
    events = _groups(result)
    tails, removed = changes.get("tails", []), changes.get("removed", [])
    if forward:
        for change in reversed(removed):
            _withdraw(events, change)
        for group in changes["groups"]:
            _apply_group(events, group, forward)
    for slot in changes["slots"]:
        _apply_slot(events, slot, forward)
    for handler in tails if forward else reversed(tails):
        _apply_tail_handler(events, handler, forward)
    if not forward:
        for group in reversed(changes["groups"]):
            _apply_group(events, group, forward)
        for change in removed:
            _put_back(events, change)
    if events:
        result["hooks"] = events
    return result


def source_removal(document: dict, history: list[dict]) -> dict:
    """Journal the source's handlers: those later edits changed or withdrew, and every call to the service."""
    events = _groups(document)
    appended = {(group["event"], group["group"]) for entry in history for group in entry["groups"]}
    changed = {(slot["event"], slot["group"], slot["index"]) for entry in history for slot in entry["slots"]}
    withdrawn = [(change["event"], value) for entry in history for change in entry.get("removed", [])
                 for value in ([change["value"]] if "index" in change else change["value"]["hooks"])]
    owned: dict[tuple[str, int], set[int]] = {}
    for event, listed in events.items():
        for group, index, handler in _handlers(listed):
            if (event, group) not in appended and (
                    (event, group, index) in changed or codex_hooks.owns(handler)
                    or any(name == event and _same(handler, value) for name, value in withdrawn)):
                owned.setdefault((event, group), set()).add(index)

    groups, tails = [], []
    for (event, group_index), indices in sorted(owned.items()):
        group = events[event][group_index]
        handlers = group["hooks"]
        if indices == set(range(len(handlers))):
            groups.append({"event": event, "group": group_index, "value": group, "existing": group_index > 0})
            continue
        for index in sorted(indices):
            tails.append({"event": event, "group": group_index, "index": index, "value": handlers[index]})
    return {"slots": [], "groups": groups, "tails": tails}


def references_launcher(document: dict, launcher: Path) -> bool:
    """A retained native registration can still keep the desktop executable in use."""
    for groups in _groups(document).values():
        for _, _, handler in _handlers(groups):
            args = _argv(handler)
            if args and Path(args[0]).is_absolute() and Path(args[0]).resolve() == launcher.resolve():
                return True
    return False
