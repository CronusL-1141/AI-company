"""Source ownership, release preparation and Claude Code Hook registrations."""

from __future__ import annotations

import logging
import os
from functools import partial
from pathlib import Path

from aiteam import executables
from aiteam.assets.os_manifest import installer, is_our_hook
from aiteam.desktop import claude_config as config
from aiteam.desktop import layout
from aiteam.desktop.layout import PackageError
from aiteam.hooks import hook_versions as versions
from aiteam.hooks import http_hooks
from aiteam.hooks.hook_core import cc_main_chain_command_dir
from aiteam.paths import install_records, os_data_dir
from aiteam.services import managed_paths
from aiteam.types import AdapterTarget

logger = logging.getLogger(__name__)

# Where released source installers registered a script this release retired. A line anywhere else is the user's.
_RETIRED_SOURCE_SLOTS = (("Stop", "turn_end_guard.py", ""), ("UserPromptSubmit", "turn_end_guard.py", "user-prompt"))


def read_chain(root: Path, chain: Path) -> dict:
    document, exists = config.read_document(root, chain / versions.OWNER_FILE)
    allowed = {"installed_by", "baseline", "version", "previous", "installed_at"}
    if exists and (document.get("installed_by") not in ("package", "source", "plugin")
                   or set(document) - allowed
                   or any(value is not None and not isinstance(value, str) for value in document.values())):
        raise PackageError("owner_conflict", "Claude Code 的 Hook 所有者回执无法核验。")
    current, problem = versions.read_current(root, chain)
    if problem:
        raise PackageError("hook_conflict", "Claude Code 的当前 Hook 版本无法核验。")
    return {"current": current, "owner": {key: value for key, value in document.items() if key != "installed_at"}}


def _executable(path: Path) -> bool:
    return path.is_absolute() and path.is_file() and os.access(path, os.X_OK)


def verify_source(materials: Path, baseline: Path, python: Path) -> None:
    if (not baseline.is_absolute() or not (baseline / "install.py").is_file()
            or not (baseline / "src/aiteam/mcp/server.py").is_file() or not _executable(python)):
        raise PackageError("source_unavailable", "原来的源码目录或 Python 解释器已不可用。")
    if installer(materials).package_problem(baseline, python=python) is not None:
        raise PackageError("source_unavailable", "指定的 Python 解释器无法从该源码目录加载 AI Team OS。")


def source_baseline(root: Path, owner: dict) -> Path | None:
    """A current source owner or the latest source-install record for this physical root."""
    if owner:
        path = Path(owner.get("baseline") or "")
        return path if owner.get("installed_by") == "source" and path.is_absolute() else None
    for record in reversed(install_records()):
        folder = Path(str(record.get("config_dir") or ""))
        baseline = Path(str(record.get("baseline") or ""))
        if (record.get("host"), record.get("kind")) == ("cc", "source") and folder.is_absolute():
            if folder.resolve() == root and baseline.is_absolute():
                return baseline
    return None


def plan(target: AdapterTarget, chain: Path, *, prior_source: bool):
    material = target.materials
    install = installer(material)
    if target.source_root is not None:
        # The target is checked by the caller before publishing, too.
        verify_source(target.version_dir / "materials", target.source_root, target.source_python)
        release = install.hook_release(material)
    else:
        if (target.version_dir.parent != target.program_root / "versions"
                or target.version_dir.resolve() != target.version_dir):
            raise PackageError("invalid_build", "桌面构建目录与程序安装不符。")
        for name in ("aiteam", "aiteam-host"):
            entry = layout.executable(target.program_root, name)
            if managed_paths.inspect(target.program_root, entry, limit=0).link or not _executable(entry):
                raise PackageError("missing_program", "桌面版的固定命令不可用，请修复程序安装。")
        build = layout.read_object(target.version_dir / "build.json")
        version = build.get("version")
        releases = build.get("hook_releases")
        expected = releases.get("cc") if isinstance(releases, dict) else None
        if not isinstance(version, str) or not version or not isinstance(expected, str) or not expected:
            raise PackageError("invalid_build", "请更新到支持 Claude Code 接入的桌面构建。")
        release = install.hook_release(material, version=version)
        if expected != release.name:
            raise PackageError("invalid_build", "桌面构建的 Claude Code Hook 文件与版本记录不符。")
    prepared = versions.plan(target.root, chain, release, installed_by=target.provider,
                             known=(*install.HOOK_SUPPORT_MODULES, *install.PLUGIN_CHAIN_FILES),
                             retired=install.RETIRED_HOOK_SCRIPTS)
    if prepared.refusal or prepared.kept:
        raise PackageError("hook_conflict", "Claude Code 的 Hook 版本目录或入口包含无法安全接管的文件。")
    if prepared.legacy is not None and not prior_source:
        raise PackageError("hook_conflict", "Claude Code 的旧 Hook 文件没有可核验的源码安装回执。")
    return prepared


def _legacy_args(command: str, chain: Path, script: str, arg: str) -> Path | None:
    try:
        args = versions.command_args(command)
    except ValueError:
        return None
    python = Path(args[0])
    if not _executable(python):
        return None
    suffix = arg.split()
    if args[1:] == ["-m", f"aiteam.hooks.{Path(script).stem}", *suffix]:
        if command in (versions.command_line(args), f'"{args[0]}" -m ' + " ".join(args[2:])):
            return python
        return None
    dynamic = cc_main_chain_command_dir() + "/" + script
    if len(args) != 2 + len(suffix) or args[2:] != suffix:
        return None
    path = args[1]
    legacy_line = f'"{python.as_posix()}" "{path}"' + (f" {arg}" if arg else "")
    if os.name != "nt" and path == dynamic:
        rendered = versions.cc_command_line(args[:1], chain / script, suffix)
        return python if command in (legacy_line, rendered) else None
    if Path(path).is_absolute() and Path(path).resolve() == chain / script:
        return python if command in (legacy_line, versions.command_line(args)) else None
    return None


def source_python_for(mcp: dict | None, candidates: set[Path]) -> Path | None:
    """The old global entry and Hook commands must identify the same interpreter."""
    if mcp is None:
        return next(iter(candidates)) if len(candidates) == 1 else None
    command = mcp.get("command")
    if (not isinstance(command, str) or mcp.get("type", "stdio") != "stdio"
            or mcp.get("args") != ["-m", "aiteam.mcp.server"]):
        return None
    python = Path(command)
    if not _executable(python) or any(candidate.resolve() != python.resolve() for candidate in candidates):
        return None
    env = mcp.get("env", {})
    if not isinstance(env, dict) or any(key.upper() in {"PYTHONPATH", "PYTHONHOME", "PYTHONUSERBASE"}
                                       for key in env):
        return None
    return python


def cc_version() -> str:
    """The user's Claude Code version; "" when it cannot be told. The desktop app's PATH can lack its folder."""
    claude = executables.find("claude")
    return http_hooks.cc_version(str(claude)) if claude else ""


def record_install(target: AdapterTarget, owner: dict, version: str) -> None:
    """Add this connection, made with Claude Code at ``version``, to the install registry, as other installers do."""
    try:
        versions.append_install_record(os_data_dir(), {
            "host": "cc", "kind": owner["installed_by"], "config_dir": str(target.root), "version": owner["version"],
            "baseline": owner["baseline"], "cc_version": version})
    except OSError as exc:
        logger.warning("Claude Code connection not added to the install registry (%s)", exc)


def undelivered(target: AdapterTarget, version: str) -> str:
    """Why sessions of this profile will not hand their tool events to OS, for the user; "" when they will."""
    settings = http_hooks.read_settings(target.root / "settings.json")
    return http_hooks.undelivered(settings, target.root, version, target.provider).get("zh", "")


def _command(target: AdapterTarget, chain: Path, script: str, arg: str) -> str:
    if target.source_python is not None:
        prefix = [str(target.source_python)]
    else:
        prefix = [str(layout.executable(target.program_root, "aiteam-host")), "hook", "cc"]
    return versions.cc_command_line(prefix, chain / script, arg.split())


def _surface(target: AdapterTarget, chain: Path, install) -> dict:
    """The hooks the target's materials register, by (event, script, arg)."""
    command = partial(_command, target, chain)
    if hasattr(install, "registrations"):
        rows = install.registrations(command, target.api_url, cc_version())
    else:  # going back to v1.19.0
        rows = [(event, matcher, script, arg, versions.command_handler(command(script, arg), timeout))
                for event, matcher, hooks in install.HOOK_SURFACE for script, arg, timeout in hooks]
    return {(event, script, arg): (matcher, handler) for event, matcher, script, arg, handler in rows}


def _released_timeouts(install) -> set[tuple[tuple[str, str, str], int]]:
    """Every (slot, timeout) a release registered; any other timeout of a slot is the user's own."""
    return ({((event, script, arg), timeout) for event, _matcher, hooks in install.HOOK_SURFACE
             for script, arg, timeout in hooks}
            | {((event, http_hooks.REPLACED_SCRIPT, event), timeout)
               for event, _matcher, timeout in http_hooks.HTTP_HOOKS})


def registration(target: AdapterTarget, chain: Path, document: dict, *, prior_source: bool,
                 active: dict | None) -> tuple[list[dict], set[Path]]:
    install = installer(target.materials)
    desired = _surface(target, chain, install)
    released_timeouts = _released_timeouts(install)
    released = [slot for slot, _timeout in released_timeouts]
    prior = {item["after"]["command"]: item for item in (active or {}).get("hooks", []) if item["after"] is not None}
    found, interpreters = {}, set()
    for event, group, index, handler in config.command_slots(document):
        command = handler["command"]
        if not is_our_hook(command, target.materials):
            continue
        script = versions.hook_script(command, chain.name)
        key, python = None, None
        if command in prior:
            previous = prior[command]
            key = tuple(previous["slot"])
            if (key[0] != event or previous["matcher"] != group.get("matcher", "")
                    or previous["after"] != config.fingerprint(handler)):
                raise PackageError("hook_conflict", "Claude Code 的 AI Team OS Hook 已被修改。")
        elif prior_source and active is None:
            for candidate in (*desired, *_RETIRED_SOURCE_SLOTS, *released):
                arg = http_hooks.replaced(event) if http_hooks.is_ours(handler) else candidate[2]
                if candidate[:2] == (event, script) and (python := _legacy_args(command, chain, script, arg)):
                    key = candidate
                    break
        if script in install.RETIRED_HOOK_SCRIPTS:
            # This release runs nothing for it. A confirmed slot stays in the receipt so leaving can undo it;
            # any other line stays with whoever wrote it, now and at later updates.
            if command in prior or (key is not None and (chain / script).is_file()):
                desired[key] = (group.get("matcher", ""), {"command": _command(target, chain, script, key[2])})
            elif prior_source or active is not None:
                continue
        elif key is not None and key not in desired:
            # The service does its work now, on the event Claude Code posts: left in, it would be done twice.
            desired[key] = (group.get("matcher", ""), None)
        if key not in desired or key in found:
            raise PackageError("hook_conflict", "Claude Code 存在无法核验或重复的 AI Team OS Hook。")
        found[key] = (group.get("matcher", ""), handler)
        if python is not None:
            interpreters.add(python)
    if set(prior) - {handler["command"] for _matcher, handler in found.values()}:
        raise PackageError("hook_conflict", "Claude Code 的 AI Team OS Hook 已被移除或改动。")

    patches, removals = [], []
    for key, (matcher, spec) in desired.items():
        before = None
        # A slot taken out leaves no empty group behind.
        created_group = key not in found or spec is None
        if key in found:
            matcher, before = found[key]
            if spec is not None:
                follows = "timeout" in spec and (key, before.get("timeout")) in released_timeouts
                spec = {**config.with_face(before, config.fingerprint(spec)),
                        **({"timeout": spec["timeout"]} if follows else {})}
        (removals if spec is None else patches).append({
            "slot": list(key), "event": key[0], "matcher": matcher,
            "before": config.fingerprint(before), "after": config.fingerprint(spec),
            "timeout": (spec or {}).get("timeout"), "timeout_before": (before or {}).get("timeout"),
            "created_group": created_group,
        })
    # Last first: leaving then puts them back in the order of the document.
    return patches + config.take_out(document, removals[::-1]), interpreters


def compose(previous: list[dict], latest: list[dict]) -> list[dict]:
    """The whole way from before the desktop's first change to now: what leaving it undoes.

    A slot taken out stays only while leaving has a hook of the user's source install to put back. What an
    earlier change took out comes first: its places are those before the later one, which is undone before it.
    """
    original = {tuple(item["slot"]): item for item in previous}
    renewed = {tuple(item["slot"]) for item in latest}
    whole = [item for key, item in original.items() if key not in renewed]
    whole += [{**item, "before": original[key]["before"],
              "timeout_before": config.timeout_of(original[key], "before"),
              "created_group": item["created_group"] or original[key]["created_group"]}
              if (key := tuple(item["slot"])) in original else item for item in latest]
    return [item for item in whole if item["before"] is not None or item["after"] is not None]


def restore_files(root: Path, chain: Path, legacy: str | None) -> list[tuple[Path, bytes]]:
    if legacy is None:
        return []
    manifest = versions.read_manifest(root, chain, legacy)
    if manifest is None or not manifest.legacy:
        raise PackageError("source_unavailable", "原 Claude Code Hook 文件的回执已不可用。")
    restored = []
    for name in manifest.entries:
        path = chain / name
        if not versions.stub_at(root, path):
            existing = managed_paths.inspect(root, path)
            if existing.kind == "file" and versions.sha256(existing.data) == manifest.files[name]:
                continue
            raise PackageError("hook_conflict", "原 Claude Code Hook 入口已被修改。")
        old = managed_paths.inspect(root, chain / versions.VERSIONS / legacy / name)
        if old.kind != "file" or versions.sha256(old.data) != manifest.files[name]:
            raise PackageError("source_unavailable", "原 Claude Code Hook 文件已不可用。")
        restored.append((path, old.data))
    return restored
