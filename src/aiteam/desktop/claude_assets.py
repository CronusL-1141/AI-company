"""Reversible file changes for one selected Claude Code profile."""

from __future__ import annotations

import base64
import hashlib
import stat
from pathlib import Path

from aiteam.desktop.layout import PackageError
from aiteam.services import agent_template_ledger as ledger
from aiteam.services import managed_paths


def _path(root: Path, name: str) -> Path:
    if not ledger.install_asset_group(name):
        raise PackageError("profile_conflict", "Claude Code 接入回执中的文件路径无效。")
    return root / name


def _encode(data: bytes | None) -> str | None:
    return base64.b64encode(data).decode("ascii") if data is not None else None


def _decode(value: str | None) -> bytes | None:
    return base64.b64decode(value, validate=True) if value is not None else None


def _digest(data: bytes | None) -> str | None:
    return hashlib.sha256(data).hexdigest() if data is not None else None


def plan(root: Path, plugin: Path, previous: dict) -> tuple[dict, list[str]]:
    """Only the exact last write proves ownership if a rollback predates that release."""
    known = {name: entry["digest"] or "" for name, entry in previous.items()}
    assets, _ = ledger.classify_install_assets(root, plugin, known=known)
    agents, _ = ledger.classify_install_templates(root, plugin, known=known)
    edits = {}
    kept = set()
    for item in [*assets, *agents]:
        action = ledger.copy_action(item)
        if action is None:
            if item.state != ledger.CopyState.CURRENT:
                kept.add((item.link or item.installed).relative_to(root).as_posix())
            continue
        name = item.installed.relative_to(root).as_posix()
        path = _path(root, name)
        info = managed_paths.metadata(root, path) if item.original is not None else None
        mode = stat.S_IMODE(info.st_mode) if info else None
        content = item.shipped.read_bytes() if action == "write" else None
        edits[name] = {"before": _encode(item.original), "after": _encode(content), "mode": mode}
    return edits, sorted(kept)


def restore(root: Path, previous: dict) -> tuple[dict, list[str]]:
    """Disconnect restores the original bytes only where the last desktop write still stands."""
    edits = {}
    kept = set()
    for name, entry in previous.items():
        path = _path(root, name)
        seen = managed_paths.inspect(root, path)
        content = seen.data if seen.kind == "file" else None
        if seen.kind not in ("absent", "file") or _digest(content) != entry["digest"]:
            if seen.present:
                kept.add((seen.link or path).relative_to(root).as_posix())
            continue
        edits[name] = {"before": _encode(content), "after": entry["original"], "mode": entry["mode"]}
    return edits, sorted(kept)


def publish(root: Path, changes: dict, *, undo: bool) -> tuple[dict, list[str]]:
    """Replay a prepared change in either direction, keeping edits made since prepare."""
    applied = {}
    kept = set()
    source, target = ("after", "before") if undo else ("before", "after")
    for name, change in changes.items():
        path = _path(root, name)
        seen = managed_paths.inspect(root, path)
        before, after = _decode(change[source]), _decode(change[target])
        content = seen.data if seen.kind == "file" else None
        if seen.kind not in ("absent", "file") or content not in (before, after):
            kept.add((seen.link or path).relative_to(root).as_posix())
            continue
        if content != after:
            ledger.publish_asset(root, path, after, mode=change["mode"])
        applied[name] = change
    return applied, sorted(kept)


def receipt(previous: dict, applied: dict) -> dict:
    """Fold successive upgrades into a single reversal, dropping any net-zero change."""
    files = previous.copy()
    for name, change in applied.items():
        prior = previous.get(name)
        original = prior["original"] if prior else change["before"]
        if original == change["after"]:
            files.pop(name, None)
        else:
            files[name] = {"original": original, "digest": _digest(_decode(change["after"])),
                           "mode": prior["mode"] if prior else change["mode"]}
    return files


def summary(edits: dict, *, preview: bool) -> str:
    """Count each skill directory once, including skills with several supporting files."""
    groups = {"commands": set(), "skills": set(), "agents": set(), "loop.md": set()}
    for name in edits:
        parts = name.split("/")
        groups[parts[0]].add(parts[1] if len(parts) > 1 else name)
    labels = {"commands": "条命令", "skills": "个技能", "agents": "个 agent 模板"}
    items = [f"{len(groups[group])} {label}" for group, label in labels.items() if groups[group]]
    if groups["loop.md"]:
        items.append("loop.md")
    if not items:
        return ""
    verb = "添加" if all(c["before"] is None for c in edits.values()) else "调整"
    if all(c["after"] is None for c in edits.values()):
        verb = "移除"
    counts = "、".join(items[:-1]) + ("和 " if len(items) > 1 else "") + items[-1]
    return ("会" if preview else "已") + verb + " " + counts + "。"
