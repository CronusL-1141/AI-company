#!/usr/bin/env python3
"""Manage Codex-only hooks and HTTP MCP configuration with transactional rollback.

Installation never starts or stops services, with one exception the user starts
by running a plain ``update``: before the files are refreshed, the shared OS
data directory is moved out of its legacy location when the seven gates of
``aiteam.data_dir_migration`` pass, which stops and restarts the API around the
move (docs/config-dir-compat-design.md §4.1). Explicit ``start`` runs a
foreground API; the installed helper opts into the separately owned on-demand runtime.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import time
import tomllib
import types
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
ADAPTER_SCRIPT = Path("scripts/codex_adapter.py")
RUNTIME_SCRIPT = Path("scripts/codex_runtime.py")
ADAPTER_SCRIPTS = (ADAPTER_SCRIPT, RUNTIME_SCRIPT)
CALLS_SOURCE = "mcp/codex_hooks.py"
if __name__ == "__main__":
    # Library callers already provide aiteam; do not change a long-lived MCP
    # process's import precedence just by loading an adapter from a source tree.
    sys.path.insert(0, str(ROOT / "src"))

from aiteam.clock import utc_now  # noqa: E402


def _load_tree_module(relative: str, name: str, root: Path = ROOT) -> types.ModuleType:
    """A module from this script's own tree (or ``root``'s), not from an installed aiteam.

    The interpreter's installed aiteam may be another checkout or version: what a
    launched API must not inherit (session_env), where the folders are (hook_core)
    and how files land in them (managed_paths) are decided by the tree the script
    belongs to. Compiled from source, so loading leaves no __pycache__ in the tree.
    """
    path = root / "src/aiteam" / relative
    module = types.ModuleType(name)
    module.__file__ = str(path)
    sys.modules[module.__name__] = module
    exec(compile(path.read_bytes(), str(path), "exec"), module.__dict__)
    return module


# Both installation sources use the same rules. The packaged policy already
# runs inside its own aiteam, while the source script may run inside another checkout.
if __name__ == "_aiteam_desktop_codex_policy":
    from aiteam.hooks import hook_core as _paths
    from aiteam.hooks import hook_versions as _versions
    from aiteam.services import codex_orca as _orca_rule
    from aiteam.services import codex_receipt as _receipts
    from aiteam.services import codex_release as _release_rule
else:
    _paths = _load_tree_module("hooks/hook_core.py", "aiteam_adapter_hook_core")
    _versions = _load_tree_module("hooks/hook_versions.py", "aiteam_adapter_hook_versions")
    _orca_rule = _load_tree_module("services/codex_orca.py", "aiteam_codex_orca")
    _receipts = _load_tree_module("services/codex_receipt.py", "aiteam_adapter_codex_receipt")
    _release_rule = _load_tree_module("services/codex_release.py", "aiteam_adapter_codex_release")
# Always this tree's: a desktop program older than these two files can be the one that runs its successor's rules.
_call_rule = _load_tree_module(CALLS_SOURCE, "aiteam_adapter_codex_hooks")
_readiness = _load_tree_module("services/codex_hook_readiness.py", "aiteam_adapter_codex_hook_readiness")

_managed = _versions.managed_paths
_orca = _orca_rule.Mirrors(_managed)

CODEX_DIR = ROOT / "plugin" / "harness" / "codex"
OBSERVER_DIRNAME = "ai-team-os-observer"
MANIFEST_NAME = "hooks.json"
META_NAME = ".aiteam-codex-install.json"
# Codex role files composed from the agent template sources (scripts/gen_agent_templates.py).
AGENT_SOURCE = Path("plugin") / "harness" / "codex" / "agents"
AGENTS_DIRNAME = "agents"


def _surface(repo_root: Path):
    path = repo_root / "plugin" / "harness" / "codex" / "surface.py"
    spec = importlib.util.spec_from_file_location("aiteam_codex_surface", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载 Codex surface.py: {path}")
    module = importlib.util.module_from_spec(spec)
    # A preview must not create even a source-side __pycache__ directory.
    exec(compile(path.read_bytes(), str(path), "exec"), module.__dict__)
    return module


def service_calls(repo_root: Path) -> types.ModuleType | None:
    """What Codex calls this checkout's service with; None for a release whose service does not answer yet."""
    if not (repo_root / "src/aiteam" / CALLS_SOURCE).is_file():
        return None
    return _load_tree_module(CALLS_SOURCE, "aiteam_adapter_installed_codex_hooks", repo_root)


def _hook_files(surface: Any) -> tuple[str, ...]:
    """Every file of one observer version folder: the entries and the modules they load."""
    return _release_rule.hook_files(surface.CODEX_HOOK_SCRIPTS, surface.CODEX_SUPPORT_MODULES)


def _source_version(repo_root: Path) -> str:
    project = repo_root / _release_rule.PROJECT
    return _release_rule.project_version(project.read_text(encoding="utf-8")) if project.is_file() else ""


def _release(repo_root: Path, surface: Any) -> Any:
    """This checkout's observer hooks as one version (hook_versions.Release); the entries get stubs at the root."""
    return _versions.Release.from_folder(repo_root / "plugin" / "harness" / "codex" / "hooks", _hook_files(surface),
                                         surface.CODEX_HOOK_SCRIPTS, _source_version(repo_root) or "unknown")


def hook_release(repo_root: Path) -> Any:
    """The Codex release that a desktop build selects for its stable launcher."""
    return _release(repo_root, _surface(repo_root))


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _atomic_json(root: Path, path: Path, document: dict[str, Any], mode: int | None = None) -> None:
    _write_bytes(root, path, _json_bytes(document), mode)


def _refusal(path: Path, seen: Any) -> str:
    """How a file the adapter cannot use as it is gets named (``seen``: what managed_paths.inspect saw)."""
    where = f"在符号链接处或其下（用户自己的安排，{_managed.describe_link(seen.link)}）" if seen.link else ""
    if seen.kind == "unknown":
        return f"{where}无法判定（读不出），不读也不写: {path}"
    if seen.kind == "other":
        return f"{where}不是普通文件，不读也不写: {path}"
    return f"{where}，OS 不往里写也不删: {path}"


def _managed_file(codex_home: Path, path: Path) -> bytes | None:
    """The bytes of one file the adapter keeps under the Codex home; None when nothing is there.

    Design §10.4 B, the general rule: a read may follow a link, a write or delete never
    does. So a file at or under the user's link is read through it here (``inspect``
    with ``follow``); an unreadable file or a non-file raises RuntimeError naming it.
    Whether the adapter may then write it is ``_writable``'s question.
    """
    seen = _managed.inspect(codex_home, path, follow=True)
    if seen.kind in ("unknown", "other"):
        raise RuntimeError(_refusal(path, seen))
    return seen.data if seen.present else None


def _user_link(codex_home: Path, path: Path) -> Any:
    """What ``inspect`` sees at ``path`` when it is at or under the user's link (never written); else None."""
    seen = _managed.inspect(codex_home, path)
    return seen if seen.link is not None else None


def _load_hooks(codex_home: Path) -> tuple[dict[str, Any], bytes | None]:
    """(the parsed hooks.json, its bytes or None when there is none)."""
    path = codex_home / MANIFEST_NAME
    raw = _managed_file(codex_home, path)
    if raw is None:
        return {"hooks": {}}, None
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        linked = _user_link(codex_home, path)
        where = f"（{_managed.describe_link(linked.link)}）" if linked else ""
        raise RuntimeError(f"Codex hooks.json 无法读取{where}: {path}: {exc}") from exc
    if not isinstance(document, dict) or not isinstance(document.get("hooks", {}), dict):
        raise RuntimeError(f"Codex hooks.json 结构无效: {path}")
    return document, raw


def _config_toml(codex_home: Path) -> str:
    """config.toml's text ("" when there is none), by the same reader."""
    raw = _managed_file(codex_home, codex_home / "config.toml")
    return raw.decode("utf-8") if raw is not None else ""


class _Form(NamedTuple):
    """What hooks.json is to hold of OS, by event."""

    groups: dict[str, list[dict[str, Any]]]
    # Where Codex calls the service itself: the commands that makes redundant, by event, each with the
    # limit OS registered it with, and what a command's arguments become in the call.
    replaced: dict[str, dict[str, int]] = {}
    constants: Callable[[str, list[str]], dict[str, str]] = lambda _script, _args: {}


def _form(repo_root: Path, install_dir: Path, executable: Path, *,
          calls: types.ModuleType | None = None, package: bool = False) -> _Form:
    """The registration of one distribution: every event a command, or with ``calls`` the service's own events calls."""
    surface = _surface(repo_root)
    # A release from before the calls renders without them.
    rendered = surface.render_manifest() if calls is None else surface.render_manifest(calls)
    groups: dict[str, list[dict[str, Any]]] = {}
    for event, declared in rendered["hooks"].items():
        groups[event] = [copy.deepcopy(group) for group in declared]
        for handler in (handler for group in groups[event] for handler in group["hooks"]):
            if handler["type"] != "command":
                continue
            python, script, *arguments = _versions.command_args(handler["command"], windows=False)
            script = script.replace(surface.PLACEHOLDER_HOOKS_DIR, str(install_dir))
            python = python.replace(surface.PLACEHOLDER_PY, str(executable))
            prefix = [python, "hook", "codex"] if package else [python]
            handler["command"] = _versions.command_line([*prefix, script, *arguments])
            handler.pop("command_windows", None)
    if calls is None:
        return _Form(groups)
    kept = {event: {name for group in declared for handler in group["hooks"] for name in _command_files(handler)}
            for event, declared in groups.items()}
    replaced = {event: {script: timeout for script, _arg, timeout, _limit in entries if script not in kept[event]}
                for event, _matcher, _kind, entries in surface.CODEX_HOOK_SURFACE}
    return _Form(groups, replaced, lambda script, args: surface.call_constants(calls, script, args))


def _command_args(handler: Any) -> list[str]:
    """The arguments of a command handler; none for any other handler and for a command that cannot be split."""
    command = _release_rule.handler_command(handler) if isinstance(handler, dict) else None
    if not isinstance(command, str):
        return []
    try:
        return _versions.command_args(command)
    except ValueError:
        return []


def _command_files(handler: Any) -> list[str]:
    return [path.name for token in _command_args(handler) if (path := Path(token)).suffix == ".py"]


def _own_command(handler: Any, install_dir: Path) -> tuple[str, list[str]]:
    """(the OS script a command starts, its arguments), whatever interpreter starts it; "" for another's command."""
    marker, args = install_dir.resolve(), _command_args(handler)
    for index, token in enumerate(args):
        if (path := Path(token)).suffix in (".py", ".sh") and path.parent.resolve() == marker:
            return path.name, args[index + 1:]
    return "", []


def _is_owned(handler: Any, install_dir: Path) -> bool:
    return _call_rule.owns(handler) or bool(_own_command(handler, install_dir)[0])


def _handlers(document: dict[str, Any]) -> Iterable[dict[str, Any]]:
    for groups in document.get("hooks", {}).values():
        for group in groups if isinstance(groups, list) else []:
            yield from group.get("hooks", []) if isinstance(group, dict) else []


def _withdraw(groups: list[dict[str, Any]], doomed: Callable[[dict[str, Any]], bool]) -> list[dict[str, Any]]:
    """Take the handlers ``doomed`` picks out of ``groups``; returned are those that have to stay.

    Codex keeps trust by position, so nothing else may move. A handler goes only from
    the end of its group: one with another's behind it stays. A group this empties goes
    from the end of the list and is left empty anywhere else. One that was empty
    before is the user's and stays as it is.
    """
    emptied, stay = set(), []
    for index, group in enumerate(groups):
        handlers = group.get("hooks", [])
        before = len(handlers)
        while handlers and doomed(handlers[-1]):
            handlers.pop()
        if before and not handlers:
            emptied.add(index)
        stay += [handler for handler in handlers if doomed(handler)]
    while groups and len(groups) - 1 in emptied:
        groups.pop()
    return stay


def _event_groups(document: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    hooks = document.setdefault("hooks", {})
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            raise RuntimeError(f"无效的 Hook 事件列表: {event}")
    return hooks


def _unregister(document: dict[str, Any], install_dir: Path) -> dict[str, Any]:
    """hooks.json without anything of OS, and with everything else where it was."""
    result = copy.deepcopy(document)
    hooks = _event_groups(result)
    for event, groups in list(hooks.items()):
        if groups and _withdraw(groups, lambda handler: _is_owned(handler, install_dir)):
            raise RuntimeError(f"{event}: 无法安全卸载中间 handler；同一组里 OS 的后面还有别人的，"
                               "撤掉会移动第三方授信槽位。请先在 hooks.json 里把别人的那条移到它自己的组，再重新卸载")
        if not groups and document["hooks"][event]:
            del hooks[event]
    return result


def _as_call(handler: dict[str, Any], call: dict[str, Any], event: str, form: _Form,
             install_dir: Path) -> dict[str, Any]:
    """``call`` in the place of an OS handler, with what the user set on it: whose inbox, and a limit of their own."""
    script, args = _own_command(handler, install_dir)
    if not script:  # a call already: only its fields follow this release
        chosen = {key: value for key, value in (handler.get("input") or {}).items()
                  if key in (_call_rule.READER, _call_rule.PROJECT)}
        fields = {**call["input"], **chosen}
        return handler if handler.get("input") == fields else {**handler, "input": fields}
    result = {**call, "input": {**call["input"], **form.constants(script, args)}}
    if handler.get("timeout", form.replaced[event][script]) != form.replaced[event][script]:
        result["timeout"] = handler["timeout"]
    return result


def _switch(event: str, groups: list[dict[str, Any]], form: _Form, install_dir: Path) -> None:
    """Put the event's call where OS already is, and withdraw the commands it makes redundant."""
    places = [(group["hooks"], index) for group in groups for index in range(len(group.get("hooks", [])))]
    ours = [place for place in places if _call_rule.owns(place[0][place[1]])] or [
        place for place in places if _own_command(place[0][place[1]], install_dir)[0] in form.replaced[event]]
    call = next((handler for group in form.groups[event] for handler in group["hooks"] if _call_rule.owns(handler)),
                None)
    kept = None
    if call and ours:
        handlers, index = ours[0]
        kept = handlers[index] = _as_call(handlers[index], call, event, form, install_dir)
    _withdraw(groups, lambda handler: handler is not kept and (
        _call_rule.owns(handler) or _own_command(handler, install_dir)[0] in form.replaced[event]))


def _merge_hooks(document: dict[str, Any], form: _Form, install_dir: Path) -> dict[str, Any]:
    """hooks.json with the registration of ``form`` in it.

    What is there stays as the user has it, and what is missing goes to the end of its
    event. Commands become calls in their own places (``_switch``). Where Codex already
    calls the service, no event with anything of OS in it is given commands back.
    """
    result = copy.deepcopy(document)
    hooks = _event_groups(result)
    keep_switched = not form.replaced and any(map(_call_rule.owns, _handlers(document)))
    for event, groups in form.groups.items():
        current = hooks.setdefault(event, [])
        if form.replaced:
            _switch(event, current, form, install_dir)
        here = [handler for group in current for handler in group.get("hooks", [])]
        if any(_is_owned(handler, install_dir) if keep_switched else _call_rule.owns(handler) for handler in here):
            continue
        present = {_own_command(handler, install_dir)[0] for handler in here}
        for group in groups:
            missing = [handler for handler in group["hooks"] if not set(_command_files(handler)) & present]
            if missing:
                current.append({**group, "hooks": missing})
    return result


def plan_registration(repo_root: Path, home: Path, executable: Path, document: dict[str, Any],
                      server: dict[str, Any], *, package: bool = False,
                      connection_kept: bool = False, replacing_service: bool = False,
                      database: Path | None = None) -> tuple[dict[str, Any], tuple[str, ...]]:
    """(hooks.json with this distribution's registration, why Codex is not calling the service itself).

    ``server``: the OS entry of config.toml as the installation leaves it.
    ``connection_kept``: that entry is not this installation's, so which service it leads to is not known.
    ``replacing_service``: the service gives way to this distribution's, so what
    answers now or would start next does not matter. Nothing is asked when nothing would change.
    ``database``: the one the service has, where it is not the one this process would use.
    """
    install_dir = home / "hooks" / OBSERVER_DIRNAME
    calls = service_calls(repo_root)
    commands = _form(repo_root, install_dir, executable, package=package)
    if calls is None:
        return _merge_hooks(document, commands, install_dir), ()
    calling = _merge_hooks(document, _form(repo_root, install_dir, executable, calls=calls, package=package),
                           install_dir)
    minimum = _surface(repo_root).CODEX_MIN_VERSION
    if calling == document:
        return calling, ()
    blocker = _call_blocker(home, server, minimum, calls.TOOL)
    if blocker is None and connection_kept:
        blocker = _readiness.Blocker(_readiness.KEPT_CONNECTION)
    if blocker is None and not replacing_service:
        blocker = _service_blocker(repo_root, executable, server["url"], calls.TOOL, package=package,
                                   database=database)
    if blocker is None:
        return calling, ()
    return (_merge_hooks(document, commands, install_dir),
            _readiness.explain(blocker, minimum=minimum, tool=calls.TOOL))


def _call_blocker(home: Path, server: dict[str, Any], minimum: str, tool: str) -> Any:
    """What keeps Codex from calling a service itself here (codex_hook_readiness.Blocker), or None."""
    try:
        url = _local_api(server.get("url") or "")
    except (RuntimeError, ValueError):  # none, or not on this machine
        url = ""
    return (_readiness.connection({**server, "url": url}, tool, http_supported=os.name == "posix")
            or _readiness.codex_versions(_paths.codex_state_db_path(home), minimum, time.time()))


def _desktop_app(program_root: Path) -> str:
    from aiteam.desktop import layout

    return str(layout.executable(program_root, "aiteam-app"))


def _service_blocker(repo_root: Path, executable: Path, url: str, tool: str, *, package: bool,
                     database: Path | None) -> Any:
    """What keeps the service from answering the calls, now or from its next start on, or None.

    The next start is asked about first: while another installation provides it, a restart changes nothing.
    """
    from aiteam.paths import DataDirMissing

    try:
        from aiteam.runtime import provider
        from aiteam.runtime.registry import selected_db
        from aiteam.types import RuntimeProvider

        here = None if package else RuntimeProvider(kind="source", code_root=str(repo_root / "src"),
                                                    python=str(executable))
        next_one = provider.select(selected_db(database), fallback=here)
    except DataDirMissing:  # nothing has provided the service here yet
        pass
    except (ImportError, RuntimeError) as error:  # this Python lacks OS's dependencies, or a RuntimeConflict
        return _readiness.Blocker(_readiness.UNSETTLED_INSTALLATION, detail=str(error))
    else:
        if not (Path(next_one.code_root) / "aiteam" / CALLS_SOURCE).is_file():
            # The app's own command by its full path: its installer promises no place on PATH.
            if package:
                command = [_desktop_app(executable.parent), "desktop", "switch", "--to", "package"]
            elif version := provider.desktop_version(next_one):  # the app gives up one it keeps running itself
                command = [_desktop_app(version.parent.parent), "desktop", "switch", "--to", "source",
                           "--root", str(repo_root)]
            else:
                command = ["aiteam", "service", "restart", "--source-root", str(repo_root)]
            return _readiness.Blocker(_readiness.OTHER_INSTALLATION, detail=shlex.join(command))
    return _readiness.service(_local_api(url), tool, _paths.open_api)


def _backup(root: Path, path: Path) -> Path | None:
    stamp = utc_now().strftime("%Y%m%dT%H%M%S%fZ")
    return _managed.backup(root, path, f".bak-aiteam-{stamp}")


def _metadata(repo_root: Path, interpreter: Path, entries: tuple[str, ...], *, baseline: dict[str, str],
              version: str, previous: str | None) -> dict[str, Any]:
    """The receipt: the root files are the entry stubs; each version folder is proven by its own manifest."""
    stub = hashlib.sha256(_versions.stub_bytes()).hexdigest()
    return {
        "schema": 1,
        "installed_at": utc_now().isoformat(),
        "repo_root": str(repo_root),
        "source_commit": baseline["commit"] or None,
        "source_branch": baseline["branch"],
        "aiteam_version": baseline["version"],
        "python": str(interpreter),
        "files": list(entries),
        "sha256": dict.fromkeys(entries, stub),
        "hook_version": version,
        "previous_hook_version": previous,
    }


def _receipt(install_dir: Path) -> dict[str, Any]:
    """The install receipt, the one proof of what the adapter wrote; ``install_dir`` is ``<home>/hooks/<observer>``.

    Design §10.4 B: whether a receipt can be used is ``codex_receipt.parse``'s answer
    (E13 takes the same one); one that cannot is no receipt: {} (named on stderr,
    never mixed into a JSON preview), so nothing is proven the adapter's. Read through
    the user's link if it is one (reads may follow).
    """
    path = install_dir / META_NAME
    try:
        raw = _managed_file(install_dir.parent.parent, path)
    except RuntimeError as refused:
        problem = str(refused)
    else:
        if raw is None:
            return {}
        value, problem = _receipts.parse(raw)
        if not problem:
            return value
    print(f"安装回执{problem}；按没有回执处理（什么都证明不了）: {path}", file=sys.stderr)
    return {}


def _installed_hashes(receipt: dict[str, Any]) -> dict[str, str]:
    """{hook file name: sha256} the receipt recorded, retired files included; {} without a receipt."""
    return {**receipt.get("retired_sha256", {}), **receipt.get("sha256", {})}


def _retired_metadata(receipt: dict[str, Any], names: Iterable[str]) -> dict[str, Any]:
    """Keep removed distribution entries as an audit ledger, never a delete plan.

    ``names``: what is accounted for elsewhere (the files this release ships, and a flat
    install's files, which move into a legacy version folder). A retired entry's stub
    stays at the root with its registration, so it stays here.
    """
    known = _installed_hashes(receipt)
    remaining = sorted({*receipt.get("files", []), *receipt.get("retired_files", [])} - set(names))
    return {"retired_files": remaining, "retired_sha256": {name: known[name] for name in remaining}}


def _recorded_agents(receipt: dict[str, Any]) -> tuple[dict[str, str], dict[str, str]]:
    """(installed, retired) role files the receipt says the adapter wrote: file name -> sha256."""
    return dict(receipt.get("agents", {})), dict(receipt.get("retired_agents", {}))


def _raw_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _copy_state(codex_home: Path, target: Path, owned: Iterable[str | None], shipped: str | None,
                ) -> tuple[str, Any]:
    """(state, what managed_paths.inspect saw) of one file the adapter writes (a hook copy or a role file).

    ``managed_paths.inspect`` and ``copy_state`` (design §10.4 B): linked | missing |
    unknown | users | current | stale. ``owned`` are the bytes that are the adapter's
    (what the receipt recorded); update, status and uninstall map the state to an
    action and never look at the file themselves.
    """
    seen = _managed.inspect(codex_home, target)
    owned_set = {digest for digest in owned if digest}
    return _managed.copy_state(seen, owned=owned_set, current=shipped, digest=_raw_sha256), seen


def _agent_plan(repo_root: Path, codex_home: Path,
                receipt: dict[str, Any]) -> tuple[dict[Path, bytes], dict[str, Any], list[str]]:
    """(files to write, receipt fields, warnings) for the Codex role files, by byte ownership.

    A role file is the adapter's when it is missing (it is installed) or still holds
    the bytes the receipt recorded for that name (in ``agents``, or in
    ``retired_agents`` for a role shipped again). Anything else under a shipped name
    is the user's, even the shipped bytes the receipt never recorded: kept, named,
    left out of the receipt. A role at or under a link (the file, or the agents
    folder) is the user's arrangement: skipped and named, the rest of the update
    goes on. A role the adapter no longer ships stays as an audit record
    (``retired_agents``); update never deletes it, uninstall removes it only while
    it still has the recorded bytes. The two tables never share a name.
    """
    installed, retired = _recorded_agents(receipt)
    recorded = {**retired, **installed}
    target_dir = codex_home / AGENTS_DIRNAME
    pending: dict[Path, bytes] = {}
    owned: dict[str, str] = {}
    warnings: list[str] = []
    linked: list[tuple[Path, Path]] = []
    shipped = sorted((repo_root / AGENT_SOURCE).glob("*.toml"))
    for source in shipped:
        target, content = target_dir / source.name, source.read_bytes()
        digest = hashlib.sha256(content).hexdigest()
        state, seen = _copy_state(codex_home, target, [recorded.get(source.name)], digest)
        if state == "linked":
            linked.append((target, seen.link))
        elif state == "unknown":
            warnings.append(f"无法判定的 Codex 角色文件（读不出），本次不写、其余照常更新: {target}")
            if source.name in recorded:
                owned[source.name] = recorded[source.name]  # still tracked: judged again once it can be read
        elif state == "users":
            warnings.append(f"保留用户修改或来源未知的 Codex 角色文件，未覆盖: {target}")
        else:
            owned[source.name] = digest
            if state != "current":
                pending[target] = content
    warnings += [f"保留在链接处或其下的 Codex 角色文件（用户自己的安排，{_managed.describe_link(link)}），未写入: "
                 + ", ".join(str(path) for path in paths) for link, paths in _managed.group_links(linked).items()]
    names = {source.name for source in shipped}
    retired = {name: digest for name, digest in recorded.items() if name not in names}
    warnings += [f"保留退役角色追踪: {target_dir / name}；update 不删除，卸载时只在字节仍等于回执时删除"
                 for name in sorted(retired)]
    return pending, {"agents": owned, "retired_agents": dict(sorted(retired.items()))}, warnings


_MCP_TABLE = re.compile(
    r"(?m)^\[mcp_servers\.ai-team-os\][ \t]*(?P<comment>#[^\r\n]*)?(?P<newline>\r?\n|$)"
)
_SIMPLE_MCP_VALUE = re.compile(
    r"""(?P<value>"(?:[^"\\]|\\.)*"|'[^']*'|[0-9.+_eE-]+)(?P<comment>[ \t]*(?:#.*)?)"""
)


def _edit_mcp_field(block: str, key: str, value: object, newline: str) -> str:
    assignment = re.compile(rf"(?m)^([ \t]*{re.escape(key)}[ \t]*=[ \t]*)([^\r\n]*)(\r?\n|$)")
    match = assignment.search(block)
    if match is None:
        if value is None:
            return block
        separator = newline if block and not block.endswith("\n") else ""
        return block + separator + f"{key} = {json.dumps(value, ensure_ascii=False)}" + newline
    tail = _SIMPLE_MCP_VALUE.fullmatch(match[2])
    if tail is None:
        raise RuntimeError("Codex MCP 受管字段使用了无法安全原位修改的 TOML 格式")
    comment = tail["comment"]
    if value is None:
        line = comment + match[3] if comment.strip() else ""
    else:
        line = match[1] + json.dumps(value, ensure_ascii=False) + comment + match[3]
    return block[:match.start()] + line + block[match.end():]


def _config_text(text: str, values: dict[str, Any], *, remove: set[str] | None = None,
                 keep_empty: bool = False) -> str:
    """Edit a standalone OS table without changing surrounding text, then check the TOML tree."""
    before = tomllib.loads(text)
    expected = copy.deepcopy(before)
    server = expected.setdefault("mcp_servers", {}).setdefault("ai-team-os", {})
    server.update(values)
    for key in remove or ():
        server.pop(key, None)
    newline = "\r\n" if "\r\n" in text else "\n"
    match = _MCP_TABLE.search(text)
    if match is None:
        if "ai-team-os" in before.get("mcp_servers", {}):
            raise RuntimeError("仅支持独立 [mcp_servers.ai-team-os] 表；其它 TOML 形态需人工核对")
        separator = newline if text and not text.endswith("\n") else ""
        text += separator + "[mcp_servers.ai-team-os]" + newline
        match = _MCP_TABLE.search(text)
    following = re.search(r"(?m)^[ \t]*\[", text[match.end():])
    end = match.end() + following.start() if following else len(text)
    block = text[match.end():end]
    for key in sorted(remove or ()):
        block = _edit_mcp_field(block, key, None, newline)
    for key, value in values.items():
        block = _edit_mcp_field(block, key, value, newline)
    if not server and not keep_empty:
        comment = match["comment"] + match["newline"] if match["comment"] else ""
        rendered = text[:match.start()] + comment + block + text[end:]
        expected["mcp_servers"].pop("ai-team-os")
        if not expected["mcp_servers"] and "mcp_servers" not in tomllib.loads(rendered):
            expected.pop("mcp_servers")
    else:
        start = text[:match.end()]
        separator = newline if block and not start.endswith("\n") else ""
        rendered = start + separator + block + text[end:]
    if tomllib.loads(rendered) != expected:
        raise RuntimeError("MCP 配置变更超出允许字段，未写入")
    return rendered


def _mcp_plan(repo_root: Path, home: Path, interpreter: Path, explicit_url: str | None,
              runtime_dir: Path | None) -> tuple[dict[Path, bytes], dict[str, Any]]:
    if os.name != "posix":
        raise RuntimeError("完整 Codex 按需安装目前仅支持 POSIX；其它平台尚未验收")
    url, server = _connection(home, explicit_url)
    if urlsplit(url).port is None:
        raise RuntimeError("首次配置必须指定本机 API 端口")
    if server.get("url") and _connection(home, server["url"])[0] != url:
        raise RuntimeError("现有 OS MCP URL 与目标不同；未改动已有连接")
    if any(key in server for key in ("command", "args", "startup_timeout_ms")):
        raise RuntimeError("已有 stdio 或旧 startup_timeout_ms 配置需明确迁移，未改动")
    helper = home / "bin/aiteam-http-headers.py"
    runtime_script = repo_root / RUNTIME_SCRIPT
    if not runtime_script.is_file():
        raise RuntimeError("仓库缺少 Codex runtime")
    runtime = runtime_dir or home / "ai-team-os/runtime"
    command = [str(interpreter), str(helper), "--api-url", url, "--runtime-script",
               str(runtime_script), "--runtime-dir", str(runtime)]
    updates = {"url": url + "/mcp/", "http_headers_helper": _versions.command_line(command)}
    if "startup_timeout_sec" not in server:
        updates["startup_timeout_sec"] = 45
    config = home / "config.toml"
    original = _config_toml(home)
    receipt = _receipt(home / "hooks" / OBSERVER_DIRNAME)
    prior_helper = receipt.get("mcp_installed", {}).get("http_headers_helper")
    if prior_helper and server.get("http_headers_helper") != prior_helper:
        raise RuntimeError("检测到用户修改的 MCP helper 命令；保留并停止更新")
    original_fields = receipt.get("mcp_before", {})
    for key in updates:
        if key not in original_fields:
            original_fields[key] = {"present": key in server, "value": server.get(key)}
    content = (repo_root / "src/aiteam/mcp/http_headers.py").read_bytes()
    installed = _managed_file(home, helper)
    if installed is not None and hashlib.sha256(installed).hexdigest() != receipt.get("helper_sha256"):
        raise RuntimeError(f"MCP helper 不是回执记下的那一份（用户修改，或没有回执证明它是 OS 的）；"
                           f"保留并停止更新: {helper}")
    return {config: _config_text(original, updates).encode(), helper: content}, {
        "mcp_before": original_fields, "mcp_installed": {**receipt.get("mcp_installed", {}), **updates},
        "helper_sha256": hashlib.sha256(content).hexdigest(), "runtime_dir": str(runtime),
    }


def _write_bytes(root: Path, path: Path, content: bytes, mode: int | None = None) -> None:
    _managed.write_bytes(root, path, content, mode=mode)


def _restore(root: Path, changed: list[Path], saved: dict[Path, bytes | None], error: BaseException,
             modes: dict[Path, int] | None = None) -> None:
    """Put back, item by item and last done first, only what a failed transaction did change (``changed``).

    Undone in reverse (design §3.5 lifetime rule 6): the registration goes back before
    CURRENT, CURRENT before the stubs. An item that cannot be restored (an I/O error, or
    now at or under a link) does not stop the others: it is noted on ``error``, the
    failure being rolled back, and printed, so the caller re-raises one error that
    names what is left.
    """
    for path in reversed(changed):
        content = saved[path]
        try:
            if content is None:
                _managed.unlink(root, path, missing_ok=True)
            else:
                _managed.write_bytes(root, path, content, mode=(modes or {}).get(path))
        except OSError as exc:
            note = f"回滚未能恢复 {path}: {exc}"
            error.add_note(note)
            print(note, file=sys.stderr)


def _json_bytes(document: dict[str, Any]) -> bytes:
    return (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _baseline(repo_root: Path) -> dict[str, str]:
    values = {"root": str(repo_root), "branch": "", "commit": "", "version": _source_version(repo_root)}
    for key, command in (("branch", ["branch", "--show-current"]), ("commit", ["rev-parse", "HEAD"])):
        try:
            result = subprocess.run(["git", "-C", str(repo_root), *command], capture_output=True,
                                    text=True, timeout=10, check=True)
            values[key] = result.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    return values


def _only_hooks(receipt: dict[str, Any]) -> bool:
    """Whether the installation left the MCP entry alone. An older receipt names no mode, but MCP if it wrote it."""
    return bool(receipt) and bool(receipt.get("hooks_only", not receipt.get("mcp_installed")))


def _update_options(codex_home: Path, interpreter: Path | None = None, *,
                    api_url: str | None = None, runtime_dir: Path | None = None,
                    hooks_only: bool | None = None) -> dict[str, Any]:
    """Recover the installer's choices before considering ambient defaults."""
    receipt = _receipt(codex_home / "hooks" / OBSERVER_DIRNAME)
    if hooks_only is None:
        hooks_only = _only_hooks(receipt)
    chosen_python = interpreter or Path(receipt.get("python") or sys.executable)
    chosen_runtime = runtime_dir or (Path(receipt["runtime_dir"]) if receipt.get("runtime_dir") else None)
    chosen_url = api_url or receipt.get("mcp_installed", {}).get("url")
    if not hooks_only:
        # Preserve an existing connection even if the invoking API has a different
        # AITEAM_API_URL. The environment is only a fresh-install fallback.
        if not chosen_url:
            chosen_url = _server(_config_toml(codex_home)).get("url")
        chosen_url = _connection(codex_home, chosen_url)[0]
    return {
        "interpreter": chosen_python.expanduser().absolute(),
        "api_url": chosen_url,
        "runtime_dir": chosen_runtime.expanduser().absolute() if chosen_runtime else None,
        "hooks_only": hooks_only,
    }


_TRANSACTION = "Hook 副本、回执、注册与 MCP 配置是一个事务"


def _check_transaction(codex_home: Path, paths: Iterable[Path]) -> None:
    """Refuse the whole install or update when one transaction file cannot be read (design §10.4 B).

    Reads follow links, so a file at the user's link is read through it; one that
    cannot be read or is not a file stops the transaction before anything is planned.
    Writes are ``_check_writes``'s question. Role files are judged one by one instead
    (``_agent_plan``).
    """
    for path in paths:
        seen = _managed.inspect(codex_home, path, follow=True)
        if seen.kind in ("unknown", "other"):
            raise RuntimeError(f"{_TRANSACTION}，其中一处{_refusal(path, seen)}；整批未写入。"
                               "修好它的权限，或把它换回普通文件后重试")


def _manual_registration(document: dict[str, Any], merged: dict[str, Any]) -> str:
    """The events the adapter would change in hooks.json, whole, as JSON a user can put there by hand."""
    before = document.get("hooks", {})
    changed = {event: groups for event, groups in merged.get("hooks", {}).items() if groups != before.get(event)}
    return json.dumps({"hooks": changed}, ensure_ascii=False, indent=2)


def _check_writes(codex_home: Path, paths: Iterable[Path], *, manual: str = "") -> None:
    """Refuse the whole transaction when a file it has to write is at or under the user's link.

    The general rule: writes never follow a link. ``manual`` is what to add to
    hooks.json by hand when that is the file (the registration the adapter would write).
    """
    for path in paths:
        seen = _user_link(codex_home, path)
        if seen is None:
            continue
        how = (f"要用这次的注册，请手动把链接指向的文件里下面这些事件整段换成这样（你自己的条目已在里面），"
               f"再重新运行：\n{manual}"
               if path.name == MANIFEST_NAME and manual else "请把它换回普通文件，或手动同步后重新运行")
        raise RuntimeError(f"{_TRANSACTION}，要写的{path.name}{_refusal(path, seen)}；整批未写入。{how}")


def _preview_targets(codex_home: Path, pending: dict[Path, bytes],
                     sources: dict[Path, str]) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """(the files the preview changes, every pending file's before and after digest), read by ``_managed_file``."""
    changes, state = [], []
    for path, content in sorted(pending.items(), key=lambda item: str(item[0])):
        present = _managed_file(codex_home, path)
        before = hashlib.sha256(present).hexdigest() if present is not None else ""
        after = hashlib.sha256(content).hexdigest()
        state.append({"path": str(path), "before_sha256": before, "after_sha256": after})
        if before != after:
            changes.append({
                "path": str(path), "action": "write" if present is not None else "create",
                "before_sha256": before, "after_sha256": after,
                "summary": f"{'更新' if present is not None else '创建'} Codex {path.name}",
                "source": sources.get(path, ""),
            })
    return changes, state


def _prepare_install(repo_root: Path, codex_home: Path, interpreter: Path, *,
                     api_url: str | None, runtime_dir: Path | None, hooks_only: bool,
                     installed_at: str | None = None,
                     allow_modified: bool = False) -> tuple[dict[str, Any], dict[Path, bytes], list]:
    """Build a deterministic, complete file transaction without writing anything.

    Returns (preview, files to write, the physical Codex home the preview saw).
    """
    _orca.require_direct_home(codex_home, _default_home())
    surface = _surface(repo_root)
    files, entries = _hook_files(surface), tuple(surface.CODEX_HOOK_SCRIPTS)
    source_dir = repo_root / "plugin" / "harness" / "codex" / "hooks"
    install_dir = codex_home / "hooks" / OBSERVER_DIRNAME
    hooks_path = codex_home / MANIFEST_NAME
    mcp_files = [] if hooks_only else [codex_home / "config.toml", codex_home / "bin/aiteam-http-headers.py"]
    _check_transaction(codex_home, [*(install_dir / name for name in files), install_dir / META_NAME,
                                    install_dir / _versions.CURRENT, hooks_path, *mcp_files])
    document, hooks_bytes = _load_hooks(codex_home)
    _event_groups(document)
    registered: set[str] = set()  # the scripts the adapter's registrations run, retired ones included
    for handler in _handlers(document):
        if _is_owned(handler, install_dir):
            registered.update(_command_files(handler))
        elif set(_command_files(handler)) & set(files):
            raise RuntimeError("发现旧路径或另一安装目录的同名 Hook；请先在 Codex 管理界面核对，"
                               "不会自动追加重复注册")
    missing = [name for name in files if not (source_dir / name).is_file()]
    if missing:
        raise RuntimeError(f"仓库缺少 Codex 文件: {', '.join(missing)}")
    if not interpreter.is_file():
        raise RuntimeError(f"Python 解释器不存在: {interpreter}")
    receipt = _receipt(install_dir)
    if receipt.get("provider") == "package":
        raise RuntimeError("此配置根由桌面程序接入，请通过桌面程序切回源码或断开接入。")
    if hooks_only:
        pending = {}
        mcp_meta = {key: receipt[key] for key in
                    ("mcp_before", "mcp_installed", "helper_sha256", "runtime_dir") if key in receipt}
    else:
        pending, mcp_meta = _mcp_plan(repo_root, codex_home, interpreter, api_url, runtime_dir)
        api_url = mcp_meta["mcp_installed"]["url"].removesuffix("/mcp/")
    config = pending.get(codex_home / "config.toml")
    server = _server(config.decode() if config is not None else _config_toml(codex_home))
    merged, kept_commands = plan_registration(repo_root, codex_home, interpreter, document, server,
                                              connection_kept=hooks_only)
    registration_changed = merged != document
    agent_pending, agent_meta, agent_warnings = _agent_plan(repo_root, codex_home, receipt)
    pending.update(agent_pending)
    release = _release(repo_root, surface)
    hook_pending, hook_sources, previous, modified, accounted = _hook_plan(
        codex_home, install_dir, source_dir, release, receipt, registered, allow_modified=allow_modified)
    pending.update(hook_pending)
    baseline = _baseline(repo_root)
    # The physical home (realpath, device, inode), bound into state_sha256 below: a home
    # pointed elsewhere after the preview, even at a byte-equal copy, fails the approval.
    physical_home = list(_managed.physical_root(codex_home) or ())
    metadata = _metadata(repo_root, interpreter, entries, baseline=baseline, version=release.name, previous=previous)
    # Updating must not change its preview merely because the clock advanced.
    # An undocumented legacy installation has an unknown installation time.
    metadata["installed_at"] = receipt.get("installed_at", installed_at or "")
    metadata.update(mcp_meta, hooks_only=hooks_only)
    metadata.update(_retired_metadata(receipt, accounted))
    metadata.update(agent_meta)
    pending[install_dir / META_NAME] = _json_bytes(metadata)
    pending[hooks_path] = _json_bytes(merged) if registration_changed or hooks_bytes is None else hooks_bytes
    source_paths = dict(hook_sources)
    source_paths.update({path: str(repo_root / AGENT_SOURCE / path.name) for path in agent_pending})
    if codex_home / "bin/aiteam-http-headers.py" in pending:
        source_paths[codex_home / "bin/aiteam-http-headers.py"] = str(repo_root / "src/aiteam/mcp/http_headers.py")
    changes, state = _preview_targets(codex_home, pending, source_paths)
    _check_writes(codex_home, [Path(item["path"]) for item in changes], manual=_manual_registration(document, merged))
    options = {"python": str(interpreter), "api_url": api_url or "",
               "runtime_dir": str(runtime_dir or codex_home / "ai-team-os/runtime"), "hooks_only": hooks_only}
    # Also bind unchanged files and effective options: a third-party edit to an
    # otherwise unchanged hooks.json must invalidate an approved transaction.
    baseline["state_sha256"] = hashlib.sha256(json.dumps(
        {"state": state, "options": options, "codex_home": physical_home},
        sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    warnings = [*kept_commands, *agent_warnings]
    for name in metadata["retired_files"]:
        warnings.append(f"保留退役追踪: {install_dir / name}；普通 update 和确认更新均不会删除该副本"
                        "或其旧注册声明，请另行核查。")
    for path in modified:
        warnings.append(f"文件含用户修改或来源未知；确认此预览后将备份并覆盖: {path}")
    if modified:
        warnings.append("普通 update 仍会拒绝这些用户修改；须经对话授权流程确认此预览，"
                        "再由 apply_update / --expected-preview 应用。")
    if baseline["branch"] and baseline["branch"] != "master":
        warnings.append(f"基线分支为 {baseline['branch']}，请在应用前核对该来源。")
    preview = {
        "schema": 1, "change": "update_codex_adapter", "mode": "preview",
        "baseline": baseline, "options": options, "targets": changes,
        "registration_changed": registration_changed, "warnings": warnings,
        "summary": f"更新 {len(changes)} 个 Codex 文件；" + (
            "注册声明变化，需要重新授信。" if registration_changed else "注册声明未变化，无需重新授信。"),
        "nothing_to_do": not changes,
    }
    return preview, {Path(item["path"]): pending[Path(item["path"])] for item in changes}, physical_home


def _hook_plan(codex_home: Path, install_dir: Path, source_dir: Path, release: Any, receipt: dict[str, Any],
               registered: set[str], *,
               allow_modified: bool) -> tuple[dict[Path, bytes], dict[Path, str], str | None, list[str], set[str]]:
    """(hook files to write, their sources, the version a rollback returns to, the user's files it overwrites,
    the file names that leave the receipt's retired ledger: this release's files and a flat install's).

    docs/atomic-install-design.md §3.6 and §5.2: the version folder is written whole
    (manifest first) unless it is there byte for byte already; every entry at the
    root holds the stub; CURRENT names the release. An install still flat (no CURRENT)
    keeps the files its receipt proves the adapter's as a legacy version folder, the
    rollback target, and their root copies stay until that version is pruned. The
    receipt alone decides what is the adapter's: a file it cannot prove stops the
    update as before (or, approved through the conversation, is backed up and replaced).
    ``registered``: the scripts hooks.json runs from the observer folder. A flat entry
    this release retires is still among them (Codex withdraws a registration only at
    uninstall), so it becomes a stub too: it runs nothing, and stays when the legacy
    version holding its old bytes is pruned, so no registration ever names a missing script.
    """
    stub = _versions.stub_bytes()
    stub_digest = hashlib.sha256(stub).hexdigest()
    pointer = install_dir / _versions.CURRENT
    seen = _managed.inspect(codex_home, pointer)
    if seen.link is not None:  # the observer folder (or CURRENT) is the user's link: never written there
        raise RuntimeError(f"{_TRANSACTION}，Hook 链{_refusal(pointer, seen)}；整批未写入。"
                           "请把它换回普通文件夹后重新运行")
    running, problem = _versions.read_current(codex_home, install_dir)
    if problem:
        raise RuntimeError(f"{problem}；整批未写入。把它移走后重试")
    recorded = _installed_hashes(receipt)
    flat_names = [name for name in receipt.get("files", []) if name not in release.entries] if running is None else []
    pending: dict[Path, bytes] = {}
    sources: dict[Path, str] = {}
    modified: list[str] = []
    flat: dict[str, bytes] = {}
    for name in dict.fromkeys([*release.entries, *flat_names]):
        path, entry = install_dir / name, name in release.entries or name in registered
        owned = [recorded.get(name), *(_versions.STUB_SHA256 if entry else ())]
        state, seen = _copy_state(codex_home, path, owned, stub_digest if entry else None)
        if state == "users":
            if not allow_modified:
                why = "安装回执没有记下这一份" if receipt else "没有可用的安装回执，字节相同也证明不了是 OS 装的"
                raise RuntimeError(f"检测到用户修改或来源未知的文件（{why}），保留并停止更新: {path}。"
                                   "要由 OS 接管，先把它移走再运行 update；或经对话授权确认预览后覆盖（会先备份）")
            modified.append(str(path))
        elif state == "stale" and running is None and _versions.sha256(seen.data) not in _versions.STUB_SHA256:
            flat[name] = seen.data
        if entry and state != "current":
            pending[path], sources[path] = stub, str(Path(_versions.__file__).with_name(_versions.STUB_SOURCE))
    entries = set(release.entries) | registered
    legacy = _versions.Release(str(receipt.get("aiteam_version") or "unknown"), flat,
                               tuple(sorted(set(flat) & entries)), legacy=True) if flat else None
    for candidate in filter(None, (legacy, release)):
        writes, refusal = _versions.lacking(codex_home, install_dir, candidate)
        if refusal:
            raise RuntimeError(f"{_TRANSACTION}：{refusal}；整批未写入")
        for path, data in writes:
            pending[path] = data
            if path.name != _versions.MANIFEST:  # the permissions of the file it copies
                sources[path] = str((install_dir if candidate.legacy else source_dir) / path.name)
    if running != release.name:
        pending[pointer] = f"{release.name}\n".encode()
    previous = legacy.name if legacy else running if running not in (None, release.name) \
        else receipt.get("previous_hook_version")
    # A root file leaves the receipt's ledger only when this release ships it or a version folder now
    # holds it (a flat install's files, kept as the legacy version). An entry this release no longer
    # ships keeps its stub at the root and its registration: it stays tracked as retired.
    retired = entries - set(release.entries)
    return pending, sources, previous, modified, {*release.files, *(set(flat) - retired)}


def installed_manifest(repo_root: Path, home: Path, executable: Path, *, package: bool = False) -> dict:
    """Render Codex commands from one distribution, with a fixed launcher for desktop installs."""
    return _form(repo_root, home / "hooks" / OBSERVER_DIRNAME, executable, package=package).groups


def desktop_hook_plan(
    repo_root: Path, home: Path, executable: Path, receipt: dict, registered: set[str], *,
    program_root: Path | None, hooks_only: bool, mcp_metadata: dict,
) -> tuple[dict[Path, bytes], str, list[str]]:
    """Build the Codex Hook, roles and receipt edits without touching registration or configuration."""
    surface = _surface(repo_root)
    release = _release(repo_root, surface)
    source = repo_root / "plugin" / "harness" / "codex" / "hooks"
    observer = home / "hooks" / OBSERVER_DIRNAME
    hooks, _, previous, _, accounted = _hook_plan(home, observer, source, release, receipt, registered,
                                                 allow_modified=False)
    agents, agent_metadata, kept = _agent_plan(repo_root, home, receipt)
    baseline = (_baseline(repo_root) if program_root is None
                else {"branch": "", "commit": "", "version": _source_version(repo_root)})
    metadata = _metadata(repo_root, executable, tuple(release.entries), baseline=baseline,
                         version=release.name, previous=previous)
    metadata["installed_at"] = receipt.get("installed_at", "")
    metadata.update(mcp_metadata, hooks_only=hooks_only)
    metadata.update(_retired_metadata(receipt, accounted))
    metadata.update(agent_metadata)
    if program_root is not None:
        for name in ("repo_root", "source_commit", "source_branch", "python"):
            metadata.pop(name)
        metadata.update(provider="package", program_root=str(program_root))
    problem = _receipts.problem(metadata)
    if problem:
        raise RuntimeError(f"无法记录 Codex 接入：{problem}")
    return {**hooks, **agents, observer / META_NAME: _json_bytes(metadata)}, release.name, kept


def desktop_source_mcp(repo_root: Path, home: Path, interpreter: Path, url: str, receipt: dict) -> tuple[dict, dict]:
    """Reuse the source installer's HTTP helper format and its original MCP restoration values."""
    runtime = Path(receipt["runtime_dir"]) if receipt.get("runtime_dir") else None
    files, metadata = _mcp_plan(repo_root, home, interpreter, url, runtime)
    files.pop(home / "config.toml")
    return files, metadata


def edit_mcp_config(text: str, updates: dict, remove: set[str], *, keep_empty: bool = False) -> str:
    """Merge confirmed field edits into the user's current TOML."""
    return _config_text(text, updates, remove=remove, keep_empty=keep_empty)


def normalize_api_url(home: Path, url: str) -> str:
    """Use the source installer's loopback URL policy without probing it."""
    address = _connection(home, url)[0]
    if urlsplit(address).port is None:
        raise RuntimeError("Codex HTTP MCP 地址需要显式指定本机 API 端口。")
    return address


def hook_write_order(root: Path, path: Path, before: bytes | None) -> tuple:
    """When one transaction file is written (design §3.5): version folders (manifest first), new stubs, CURRENT,
    a flat install's entries turned into stubs (session_bootstrap last), the receipt, the registration, the rest."""
    parts = path.relative_to(root).parts
    if _versions.VERSIONS in parts:
        return 0, str(path.parent), path.name != _versions.MANIFEST, path.name
    observer = len(parts) == 3 and parts[:2] == ("hooks", OBSERVER_DIRNAME)
    if observer and path.name == _versions.CURRENT:
        return 2,
    if observer and path.suffix == ".py":
        fresh = before is None or _versions.sha256(before) in _versions.STUB_SHA256
        return (1, path.name) if fresh else (3, "session_bootstrap" in path.name, path.name)
    if observer and path.name == META_NAME:
        return 4,
    return (5,) if path.name == MANIFEST_NAME and len(parts) == 1 else (6, str(path))


def _pinned(codex_home: Path, recorded: list | None = None) -> tuple[Path, Any]:
    """(the physical home, logical path -> path under it), fixed once for a whole batch.

    The home may be a link (it is resolved here, once); every read, write, backup and
    restore of the batch then goes to that one physical folder even if the link is
    pointed elsewhere meanwhile. ``recorded`` is what the preview saw: a home that
    resolves elsewhere now (a byte-equal copy included) stops the batch.
    """
    _managed.make_root(codex_home)  # a fresh install
    physical = _managed.physical_root(codex_home)
    if physical is None or (recorded and list(physical) != list(recorded)):
        raise RuntimeError("Codex 目录在预览后指向了别处（即使内容相同）；请重新预览并确认")
    root = Path(physical[0])
    return root, lambda path: root / path.relative_to(codex_home)


def _apply_install(codex_home: Path, preview: dict[str, Any], pending: dict[Path, bytes],
                   recorded_home: list) -> dict[str, Any]:
    """Write the approved batch.

    CURRENT moves through hook_versions.switch, the one switch of every installer: only
    to a whole version folder. A failed batch is undone item by item (``_restore``).
    """
    _orca.require_direct_home(codex_home, _default_home())
    root, physical = _pinned(codex_home, recorded_home)
    observer = physical(codex_home / "hooks" / OBSERVER_DIRNAME)
    pending = {physical(path): content for path, content in pending.items()}
    seen = {path: _managed.inspect(root, path) for path in pending}  # judged again, as the preview did
    for path, state in seen.items():
        if state.kind not in ("file", "absent"):
            raise RuntimeError(f"预览之后{_refusal(path, state)}；请重新预览")
    saved = {path: state.data if state.kind == "file" else None for path, state in seen.items()}
    modes = {}
    for item in preview["targets"]:
        path = physical(Path(item["path"]))
        current = hashlib.sha256(saved[path]).hexdigest() if saved[path] is not None else ""
        if current != item["before_sha256"]:
            raise RuntimeError(f"文件在预览后变化，请重新预览: {item['path']}")
        mode_source = path if saved[path] is not None else Path(item["source"]) if item["source"] else None
        modes[path] = mode_source.stat().st_mode & 0o7777 if mode_source else 0o600
    # Back up every overwritten file, before the first write. The API records
    # these exact paths in its decision event.
    backups = {path: _backup(root, path) for path in pending}
    created = _new_folders(root, pending)
    changed: list[Path] = []  # each write is atomic: a failed one left its file as it was
    try:
        for path, content in sorted(pending.items(), key=lambda item: hook_write_order(root, item[0], saved[item[0]])):
            if path == observer / _versions.CURRENT:
                _versions.switch(root, observer, content.decode("utf-8").strip())
            elif path.name in {META_NAME, MANIFEST_NAME}:
                _atomic_json(root, path, json.loads(content), modes[path])
            else:
                _write_bytes(root, path, content, modes[path])
            changed.append(path)
        for item in preview["targets"]:
            if _sha256(physical(Path(item["path"]))) != item["after_sha256"]:
                raise RuntimeError(f"写入结果与预览不符: {item['path']}")
    except BaseException as error:
        _restore(root, changed, saved, error, modes)
        for folder in created:  # a version folder the batch began is gone again; one with anything else stays
            _managed.remove_empty_dir(root, folder)
        raise
    _prune_versions(root, observer)
    # Reported where the approved paths are (the home as given): the API checks each
    # backup next to its target, through the same root link the batch was pinned to.
    return {**preview, "mode": "applied", "targets": [
        {**item, "backup": str(codex_home / backup.relative_to(root))
         if (backup := backups[physical(Path(item["path"]))]) else ""}
        for item in preview["targets"]],
    }


def _new_folders(root: Path, paths: Iterable[Path]) -> list[Path]:
    """The folders below ``root`` that writing ``paths`` creates (none exists yet), deepest first."""
    folders = {parent for path in paths for parent in path.parents
               if root in parent.parents and _managed.inspect(root, parent).kind == "absent"}
    return sorted(folders, key=lambda folder: len(folder.parts), reverse=True)


def _prune_versions(root: Path, install_dir: Path) -> None:
    """Step 7 of §3.5 after a committed transaction: old version folders go, the stubs stay (only uninstall removes
    them). A failure here leaves extra folders, never a broken chain."""
    previous = _receipt(install_dir).get("previous_hook_version")
    try:
        removed = _versions.prune(root, install_dir, previous=previous if isinstance(previous, str) else None)
    except OSError as error:
        print(f"旧版本目录未清理（下次 update 再清）: {error}", file=sys.stderr)
        return
    for line in removed.kept:
        print(f"保留: {line}", file=sys.stderr)


def behind(repo_root: Path, codex_home: Path | None = None) -> str:
    """Why this machine's observer install is behind ``repo_root`` (for the CC updater's hint); "" when it is not.

    Nothing installed is not behind. The one comparison of design §3.10: the version
    CURRENT names against this checkout's release name.
    """
    selected = (codex_home or _paths.codex_home()).expanduser().absolute()
    home = _orca.source_home(selected, _default_home())
    install_dir = home / "hooks" / OBSERVER_DIRNAME
    if not _managed.inspect(home, install_dir / META_NAME).present:
        return ""
    if _receipt(install_dir).get("provider") == "package":
        return ""
    surface = _surface(repo_root)
    status = _versions.current(home, install_dir, known=_hook_files(surface))
    expected = _release(repo_root, surface).name
    if status.layout != "versioned":
        return f"{status.layout} layout"
    if status.name != expected:
        return f"{status.name} -> {expected}"
    return "; ".join(map(str, status.problems))


def preview_update(repo_root: Path, codex_home: Path, interpreter: Path | None = None, *,
                   api_url: str | None = None, runtime_dir: Path | None = None,
                   hooks_only: bool | None = None) -> dict[str, Any]:
    """Read-only JSON contract for config_change; auth/token ownership stays there."""
    repo_root, codex_home = repo_root.expanduser().resolve(), codex_home.expanduser().absolute()
    return _plan_update(repo_root, codex_home, interpreter, allow_modified=True,
                        api_url=api_url, runtime_dir=runtime_dir, hooks_only=hooks_only)[0]


def apply_update(repo_root: Path, codex_home: Path, interpreter: Path | None = None, *,
                 expected_preview: dict[str, Any], api_url: str | None = None,
                 runtime_dir: Path | None = None, hooks_only: bool | None = None) -> dict[str, Any]:
    """Recompute the complete approved plan, reject drift, then back up and apply.

    expected_preview is a drift guard, not authorisation. config_change must
    validate its process-local HMAC and user_quote before calling this function.
    """
    repo_root, codex_home = repo_root.expanduser().resolve(), codex_home.expanduser().absolute()
    preview, pending, physical_home = _plan_update(repo_root, codex_home, interpreter, allow_modified=True,
                                                   api_url=api_url, runtime_dir=runtime_dir, hooks_only=hooks_only)
    if preview != expected_preview:
        raise RuntimeError("文件、参数或基线在预览后变化，请重新预览并确认")
    return _apply_install(codex_home, preview, pending, physical_home)


def _print_update(result: dict[str, Any], *, as_json: bool = False) -> None:
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    print(result["summary"])
    print("基线: " + json.dumps(result["baseline"], ensure_ascii=False, sort_keys=True))
    print("参数: " + json.dumps(result["options"], ensure_ascii=False, sort_keys=True))
    for warning in result["warnings"]:
        print(warning)
    for item in result["targets"]:
        print(f"{item['action']} {item['path']}\n  sha256: {item['before_sha256'] or '(不存在)'}"
              f" -> {item['after_sha256']}\n  {item['summary']}")
        if item.get("backup"):
            print(f"  备份: {item['backup']}")
    if result["mode"] == "applied":
        print("Hook 副本在下次调用生效；运行中的 API 不会热更新。需更新 API 时先显式 stop 所属 runtime，再重连。")


def _prepare_data_dir() -> None:
    """Create the shared OS data directory on a machine that has none (docs/config-dir-compat-design.md §5.2).

    One of the few entries allowed to create it, and only when nothing exists
    anywhere; an existing one (Claude Code installs share it) is left as it is.
    """
    resolution, created = _paths.create_data_dir_if_absent()
    if resolution.mode == "missing":
        left = ", ".join(c.path for c in resolution.evidence if c.state != "absent")
        print(f"[WARN] OS 数据目录不存在，且别处留有旧数据（{left}）：未新建空目录。"
              f"把它移到 {resolution.path} 后再启动服务。")
    elif created:
        print(f"[OK] OS 数据目录已创建：{resolution.path}")


def _migrate_data_dir(*, apply: bool) -> dict[str, Any] | None:
    """A plain CLI update: move the shared data directory out of the legacy location first.

    The same implementation and seven gates as install.py --update; a gate that
    does not pass leaves the data where it is and the update goes on. Returns
    the outcome for the install registry (None when the data is not in the
    legacy place). Never on the JSON paths: the API runs those itself
    (config_change) and must not stop the service it runs in.
    """
    resolution = _paths.resolve_data_dir()
    if resolution.mode != "legacy":
        return None
    try:
        from aiteam import data_dir_migration

        result = data_dir_migration.migrate(apply=apply)
    except Exception as error:  # noqa: BLE001 - the update goes on with the data in place
        print(f"[WARN] OS 数据目录迁移没有运行（{type(error).__name__}: {error}），数据留在 {resolution.path}")
        return {"action": "apply" if apply else "dry_run", "ok": False, "reason": "not_run",
                "error": f"{type(error).__name__}: {error}"[:300]}
    print(data_dir_migration.format_result(result))
    return result.outcome()


def _record_update(repo_root: Path, codex_home: Path, migration: dict[str, Any] | None) -> None:
    """Record an install or refresh; discovery still checks the receipt in the Codex home."""
    resolution = _paths.resolve_data_dir()
    record: dict[str, Any] = {"host": "codex", "kind": "codex", "config_dir": str(codex_home),
                              "version": _baseline(repo_root)["version"], "baseline": str(repo_root),
                              "data_dir": str(resolution.path), "data_dir_mode": resolution.mode}
    if migration is not None:
        record["migration"] = migration
        if migration.get("ok") and migration.get("migrated_at"):
            record["data_migrated_at"] = migration["migrated_at"]
    try:
        _versions.append_install_record(_paths.os_data_dir(), record)
    except OSError as error:
        print(f"[WARN] 安装登记未写入：{error}")


def _default_home() -> Path:
    return Path(_paths.CODEX_DEFAULT_HOME).expanduser().absolute()


def _recorded_homes() -> Iterable[Path]:
    """Candidates only; each still needs a live install receipt."""
    for record in reversed(_paths.install_records()):
        path = record.get("config_dir")
        if record.get("host") == "codex" and isinstance(path, str) and "\0" not in path:
            home = Path(path)
            if home.is_absolute():
                yield home


def _remember_install(repo_root: Path, home: Path, *, dry_run: bool) -> None:
    if home.resolve() == _default_home().resolve() or home in _recorded_homes():
        return
    if dry_run:
        target = _paths.resolve_data_dir().path / _paths.INSTALLS_FILE
        print(f"OS 数据目录可用时，登记自定义 Codex home 至 {target}: {home}")
    else:
        _record_update(repo_root, home, None)


def _using_login_home() -> bool:
    """A redirected HOME opts out of discovery outside the isolated profile."""
    if os.name != "posix":
        return True
    import pwd

    try:
        return Path.home().samefile(pwd.getpwuid(os.getuid()).pw_dir)
    except (OSError, KeyError):
        return False


def _live_homes() -> list[Path]:
    """Trust only homes verified by the same-user, live Codex window probe."""
    try:
        from aiteam.api.codex_windows import discover
    except ImportError:
        print("[INFO] 此版本无法发现打开的 Codex home；可用 --codex-home 指定独立目录。", file=sys.stderr)
        return []
    snapshot = discover(refresh=True)
    if not snapshot.complete:
        print("[INFO] 无法完整核验打开的 Codex home；可用 --codex-home 指定独立目录。", file=sys.stderr)
        for note in snapshot.diagnostics:
            print(f"  {note}", file=sys.stderr)
    homes = [target.codex_home for windows in snapshot.targets.values() for target in windows
             if target.codex_home is not None]
    if not homes and snapshot.complete:
        print("[INFO] 没有核验到在开的 Codex home。未提供可验证会话的版本可用 --codex-home 指定目录。",
              file=sys.stderr)
    return homes


class _HomeTarget(NamedTuple):
    home: Path
    fresh: bool


def _home_identity(home: Path) -> tuple[int, int] | Path:
    physical = _managed.physical_root(home)
    return physical[1:] if physical else home


def _same_source(receipt: dict[str, Any], repo_root: Path) -> bool:
    source = receipt.get("repo_root")
    if not isinstance(source, str) or "\0" in source or not Path(source).is_absolute():
        return False
    try:
        return Path(source).resolve() == repo_root
    except (OSError, RuntimeError):
        return False


def _has_legacy_registration(home: Path) -> bool:
    """The primary home can still update an older release's registered observer."""
    try:
        document, _ = _load_hooks(home)
        return any(_is_owned(handler, home / "hooks" / OBSERVER_DIRNAME) for handler in _handlers(document))
    except (RuntimeError, ValueError, OSError):
        return False


def _ordinary_homes(repo_root: Path, primary: Path, live_homes: list[Path], *,
                    installing: bool, has_orca_homes: bool) -> list[_HomeTarget]:
    """The chosen home, verified open homes, and earlier installs owned by this tree."""
    default = _default_home()
    live = {_orca.source_home(home, default) for home in live_homes}
    discoverable = {primary, *live}
    if installing and has_orca_homes:
        discoverable.add(default)
    fresh_keys = {_home_identity(home) for home in discoverable}
    homes: list[_HomeTarget] = []
    seen: set[tuple[int, int] | Path] = set()
    for home in dict.fromkeys((primary, default, *sorted(live), *_recorded_homes())):
        if _orca.managed_path(home):
            continue
        key = _home_identity(home)
        if key in seen:
            continue
        seen.add(key)
        receipt = _receipt(home / "hooks" / OBSERVER_DIRNAME) if isinstance(key, tuple) else {}
        if not receipt:
            if installing and key in fresh_keys:
                homes.append(_HomeTarget(home, True))
            elif home == primary and _has_legacy_registration(home):
                homes.append(_HomeTarget(home, False))
            elif isinstance(key, tuple):
                quoted = shlex.quote(str(home))
                print(f"[INFO] {home} 没有可用的 OS 安装回执；如需接入，运行 install --codex-home {quoted}。",
                      file=sys.stderr)
            continue
        if not _same_source(receipt, repo_root):
            print(f"[INFO] {home} 由其他源码树安装或来源未确认；请显式指定 --codex-home 核对。",
                  file=sys.stderr)
            continue
        homes.append(_HomeTarget(home, False))
    return _deduplicate_shared_hooks(homes)


def _deduplicate_shared_hooks(homes: list[_HomeTarget]) -> list[_HomeTarget]:
    """A linked observer is refreshed only by its independently verified, owning home."""
    direct: dict[tuple[int, int], Path] = {}
    borrowed: dict[_HomeTarget, tuple[int, int]] = {}
    for target in homes:
        home = target.home
        observer = home / "hooks" / OBSERVER_DIRNAME
        physical = _managed.physical_root(observer)
        if physical is None:
            continue
        identity = physical[1:]
        if _managed.inspect(home, observer, limit=0).kind == "other" and observer.is_dir():
            direct[identity] = home
        else:
            borrowed[target] = identity
    for target, identity in borrowed.items():
        if identity not in direct:
            continue
        homes.remove(target)
        print(f"[INFO] {target.home} 共用 {direct[identity]} 的 Hook 副本；请核对该目录自己的注册和 MCP 配置。")
    return homes


def _ordinary_primary(home: Path) -> Path:
    if not _orca.managed_path(home):
        return home
    default = _default_home()
    _orca.require_direct_home(default, default)
    print(f"[INFO] {home} 由 Orca 管理，处理其默认 Codex 源 {default}。")
    return default


def _report_orca_hooks(repo_root: Path, result: dict[str, Any], mirrors: list[Path], *, dry_run: bool) -> None:
    """Account launch prepares its declarations. An existing shared script is visible right away."""
    default = _default_home()
    server = _server(_config_toml(default))
    for home in mirrors:
        try:
            document, _ = _load_hooks(home)
            missing = plan_registration(repo_root, default, Path(sys.executable), document, server,
                                        connection_kept=result["options"]["hooks_only"])[0] != document
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
            missing = True
        if missing:
            print(f"{home}：下次从 Orca 新启动该账号的 Codex 时同步 Hook 声明。")
        else:
            effective = "应用后下次 Hook 调用" if dry_run else "下次 Hook 调用"
            print(f"{home}：已引用默认共享 Hook，{effective}读取共享版本。")
    if result["registration_changed"]:
        print("默认 Hook 注册有变更，请在默认 Codex 中核对授信，再从 Orca 新开 Codex。")
    if any(Path(item["path"]).name == "config.toml" for item in result["targets"]):
        print("默认 MCP 配置有变更，请重选 Orca 账号或重开 Orca 同步配置，再新开 Codex。")


def _install_record_plan(migrating: bool, homes: int = 1) -> str:
    """A plain update's registry writes outside the Codex homes, for its dry run.

    When the data is to be moved first, the record follows the outcome: the new place
    if the move succeeds, the current one if it does not; both are listed in full.
    """
    resolution = _paths.resolve_data_dir()
    if resolution.mode == "missing":
        return f"安装登记不写：OS 数据目录不存在（{resolution.path}）"
    record = "追加一条安装登记（host=codex）" if homes == 1 else f"为 {homes} 个目标追加安装登记（host=codex）"
    if not migrating:
        return f"append {resolution.path / _paths.INSTALLS_FILE}\n  {record}"
    target = next(Path(c.path) for c in resolution.evidence if c.role == "canonical")
    return (f"append {target / _paths.INSTALLS_FILE}\n  数据目录迁移成功时：{record}\n"
            f"append {resolution.path / _paths.INSTALLS_FILE}\n  数据目录迁移不成、留在原处时：{record}")


def _data_dir_plan() -> str:
    """Install's write outside the Codex home, for its dry run: the data directory (``_prepare_data_dir``)."""
    resolution = _paths.resolve_data_dir()
    if resolution.path.is_dir():
        what = f"已存在（{resolution.mode}），安装不新建"
    elif resolution.mode == "env":
        what = "由 AITEAM_DATA_DIR 显式指定、还不存在：安装会单独新建它，不看别处有没有旧数据"
    else:
        what = "不存在：别处也没有旧数据时安装新建它，否则报出旧数据所在、不新建"
    return f"data dir {resolution.path}\n  OS 数据目录{what}"


def install(repo_root: Path, codex_home: Path, interpreter: Path, *, dry_run: bool,
            api_url: str | None = None, runtime_dir: Path | None = None, hooks_only: bool = False) -> int:
    options = {"api_url": api_url, "runtime_dir": runtime_dir, "hooks_only": hooks_only,
               "installed_at": utc_now().isoformat()}
    if dry_run:
        _print_update(_prepare_install(repo_root, codex_home, interpreter, **options)[0])
        print(_data_dir_plan())
        return 0
    preview, pending, physical_home = _prepare_install(repo_root, codex_home, interpreter, **options)
    result = _apply_install(codex_home, preview, pending, physical_home)
    _print_update(result)
    _prepare_data_dir()
    return 0


def _plan_update(repo_root: Path, home: Path, interpreter: Path | None = None, *, allow_modified: bool,
                 api_url: str | None = None, runtime_dir: Path | None = None, hooks_only: bool | None = None
                 ) -> tuple[dict[str, Any], dict[Path, bytes], list]:
    options = _update_options(home, interpreter, api_url=api_url, runtime_dir=runtime_dir, hooks_only=hooks_only)
    return _prepare_install(repo_root, home, allow_modified=allow_modified, **options)


def _plan_targets(repo_root: Path, targets: list[_HomeTarget], primary: Path, options: dict[str, Any], *,
                  dry_run: bool) -> dict[Path, tuple[dict[str, Any], dict[Path, bytes], list]]:
    """Preserve existing secondary configurations; a fresh home inherits the connection and mode."""
    plans = {}
    fresh_options = {**options, "runtime_dir": None}
    for home, fresh in targets:
        try:
            if fresh:
                chosen = (options if home == primary else fresh_options).copy()
                interpreter = chosen.pop("interpreter") or Path(sys.executable)
                chosen["hooks_only"] = bool(chosen["hooks_only"])
                plan = _prepare_install(repo_root, home, interpreter, installed_at=utc_now().isoformat(), **chosen)
            else:
                chosen = options if home == primary else {}
                plan = _plan_update(repo_root, home, allow_modified=dry_run, **chosen)
            plans[home] = plan
            if home == primary:
                fresh_options.update({key: plan[0]["options"][key] for key in ("api_url", "hooks_only")})
        except (RuntimeError, OSError, ValueError) as error:
            print(f"Codex 适配器 {home}: {error}", file=sys.stderr)
    return plans


def _ordinary_change(repo_root: Path, selected: Path, options: dict[str, Any], *,
                     installing: bool, dry_run: bool, no_migrate_data: bool) -> int:
    primary = _ordinary_primary(selected)
    login_home = _using_login_home()
    live = _live_homes() if login_home else []
    mirrors = list(_orca.homes(include_override=login_home))
    mirrors.extend(home for home in (selected, *live) if home.is_dir() and _orca.managed_path(home))
    mirrors = list(dict.fromkeys(mirrors))
    targets = _ordinary_homes(repo_root, primary, live, installing=installing, has_orca_homes=bool(mirrors))
    if not targets:
        print("没有找到可由当前源码树处理的 Codex home。", file=sys.stderr)
        return 1
    plans = _plan_targets(repo_root, targets, primary, options, dry_run=dry_run)
    if not plans:
        return 1
    migration = _migrate_data_dir(apply=not dry_run) if not (installing or no_migrate_data) else None
    succeeded = []
    for home, plan in plans.items():
        try:
            result = plan[0] if dry_run else _apply_install(home, *plan)
        except (RuntimeError, OSError, ValueError) as error:
            print(f"Codex 适配器 {home}: {error}", file=sys.stderr)
            continue
        succeeded.append(home)
        _print_update(result)
        if mirrors and _home_identity(home) == _home_identity(_default_home()):
            _report_orca_hooks(repo_root, result, mirrors, dry_run=dry_run)
    if installing and succeeded:
        if dry_run:
            print(_data_dir_plan())
        else:
            _prepare_data_dir()
        for home in succeeded:
            _remember_install(repo_root, home, dry_run=dry_run)
    elif dry_run:
        print(_install_record_plan(migration is not None, homes=len(succeeded)))
    else:
        for index, home in enumerate(succeeded):
            _record_update(repo_root, home, migration if index == 0 else None)
    return int(len(succeeded) != len(targets))


def _check_upgrade_source(repo_root: Path, codex_home: Path, interpreter: Path | None, *,
                          explicit_home: bool) -> None:
    """Never let a convenient worktree become the installed editable source."""
    receipt_path = codex_home / "hooks" / OBSERVER_DIRNAME / META_NAME
    receipt = _receipt(receipt_path.parent)
    if receipt.get("provider") == "package":
        raise RuntimeError("此 Codex 配置根由桌面程序接入，请通过桌面程序升级或切回源码。")
    recorded = receipt.get("repo_root")
    python = str(interpreter or receipt.get("python") or sys.executable)
    if not isinstance(recorded, str) or not recorded.strip() or not Path(recorded).expanduser().is_absolute():
        diagnostic = shlex.join([python, str(repo_root / ADAPTER_SCRIPT), "status",
                                 "--codex-home", str(codex_home), "--hooks-only"])
        raise RuntimeError(f"安装回执缺少有效的 repo_root，无法确认升级来源: {receipt_path}。"
                           f"请先核对安装记录；只读检查命令: {diagnostic}")
    installed_root = Path(recorded).expanduser().resolve()
    source_branch = receipt.get("source_branch")
    allowed = {"master"}
    if isinstance(source_branch, str) and source_branch and source_branch != "HEAD":
        allowed.add(source_branch)
    retry = [python, str(installed_root / ADAPTER_SCRIPT), "upgrade", "--repo-root", str(installed_root)]
    if explicit_home:
        retry.extend(["--codex-home", str(codex_home)])
    command = shlex.join(retry)
    recovery = (f"允许分支: {', '.join(sorted(allowed))}。请先在安装树 {installed_root} 核对分支与干净状态，"
                f"再运行: {command}")
    if repo_root != installed_root:
        raise RuntimeError(f"当前源码树不是回执中的安装树，未拉取或安装。{recovery}")
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--show-toplevel", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True, check=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError(f"安装树缺少有效的 Git HEAD，未拉取或安装。{recovery}") from error
    lines = result.stdout.splitlines()
    if len(lines) != 2 or Path(lines[0]).resolve() != installed_root:
        raise RuntimeError(f"回执安装树与 Git 顶层目录不一致，未拉取或安装。{recovery}")
    branch = lines[1].strip()
    if not branch or branch == "HEAD":
        raise RuntimeError(f"安装树处于 detached HEAD，未拉取或安装。{recovery}")
    if branch not in allowed:
        raise RuntimeError(f"安装树当前分支 {branch} 未获安装回执认可，未拉取或安装。{recovery}")


def upgrade(repo_root: Path, codex_home: Path | None = None, interpreter: Path | None = None, *,
            dry_run: bool = False, api_url: str | None = None,
            runtime_dir: Path | None = None, hooks_only: bool | None = None) -> int:
    """Explicit one-step source upgrade. Never restart an API or install a timer."""
    repo_root = repo_root.expanduser().resolve()
    explicit_home = codex_home is not None
    if codex_home is None:
        home = _ordinary_primary(_paths.codex_home().expanduser().absolute())
    else:
        home = codex_home.expanduser().absolute()
        _orca.require_direct_home(home, _default_home())
    _check_upgrade_source(repo_root, home, interpreter, explicit_home=explicit_home)
    clean = subprocess.run(["git", "-C", str(repo_root), "status", "--porcelain", "--untracked-files=all"],
                           capture_output=True, text=True, check=True, timeout=30)
    if clean.stdout.strip():
        raise RuntimeError("工作区不干净（含未跟踪文件）；upgrade 未拉取或安装，请先处理本地改动")
    options = _update_options(home, interpreter, api_url=api_url, runtime_dir=runtime_dir, hooks_only=hooks_only)
    python = options["interpreter"]
    if not python.is_file():
        raise RuntimeError(f"Python 解释器不存在: {python}")
    arguments = ["--repo-root", str(repo_root), "--python", str(python)]
    if options["hooks_only"]:
        arguments.append("--hooks-only")
    else:
        arguments.append("--no-hooks-only")
    if options["api_url"]:
        arguments.extend(["--api-url", options["api_url"]])
    if options["runtime_dir"]:
        arguments.extend(["--runtime-dir", str(options["runtime_dir"])])
    home_argument = ["--codex-home", str(home)]
    update_arguments = [*arguments, *home_argument] if explicit_home else arguments
    script = repo_root / ADAPTER_SCRIPT
    # install.py --package: pip install -e . retried past PEP 668 (Homebrew and
    # Debian/Ubuntu system Python refuse a plain one), then the import checks.
    package = [str(python), str(repo_root / "install.py"), "--package"]
    update = [str(python), str(script), "update", *update_arguments]
    commands = [
        ["git", "-C", str(repo_root), "pull", "--ff-only"],
        package,
        update,
        [str(python), str(script), "status", *arguments, *home_argument],
    ]
    for command in commands:
        if command is package:
            # A pull hook or another session may have switched the checkout.
            # Recheck before pinning the editable package to any source tree.
            _check_upgrade_source(repo_root, home, python, explicit_home=explicit_home)
        print(shlex.join(command), flush=True)
        if not dry_run:
            # Run the freshly pulled adapter in a new process. This process may
            # still hold the previous release's Python code after git pull.
            # Ordinary update resolves relative paths where the user invoked upgrade.
            cwd = Path.cwd() if command is update and not explicit_home else repo_root
            subprocess.run(command, cwd=cwd, check=True)
    return 0


def _name_aside(judged: list[tuple[str, Path, str, Any]], *, kept: bool) -> None:
    """Print what status or uninstall (``kept``) leaves alone: one line per link, one per unreadable file.

    ``judged``: (what, path, state, what managed_paths.inspect saw) from ``_copy_state``.
    """
    for link, paths in _managed.group_links(
            (path, seen.link) for _what, path, state, seen in judged if state == "linked").items():
        print(f"{'保留' if kept else ''}在链接处或其下的文件（用户自己的安排，{_managed.describe_link(link)}）: "
              + ", ".join(str(path) for path in paths))
    for what, path, state, _seen in judged:
        if state == "unknown":
            print(f"无法判定的{what}（读不出）{'，保留未删' if kept else ''}: {path}")


def _registration_problems(repo_root: Path, codex_home: Path, interpreter: Path, names: tuple[str, ...], *,
                           connection_kept: bool) -> tuple[list[str], list[str]]:
    """(why the registration is not the adapter's, notes); no problems when it is.

    hooks.json is read through ``_load_hooks``, following the user's link (reads may,
    writes never do): a linked file with the full registration is fine and only noted;
    one that lacks it is a problem, with the groups to add by hand. A command path
    under the Codex home is read through ``managed_paths.inspect`` with ``follow``:
    nothing there is a problem, and so is the user's link that leads nowhere (left as
    it is, but Codex fails on every call of that hook). A registration still in the
    command form is only noted, with why, while Codex cannot call the service here.
    """
    try:
        document, _raw = _load_hooks(codex_home)
    except RuntimeError as refused:
        return [f"注册文件{refused}"], []
    try:
        server = _server(_config_toml(codex_home))
    except (RuntimeError, ValueError) as refused:
        return [f"MCP 配置读不出，判断不了 hook 该怎么注册: {refused}"], []
    linked = _user_link(codex_home, codex_home / MANIFEST_NAME)
    notes = [f"注册文件是你的链接（{_managed.describe_link(linked.link)}），OS 只读不改写"] if linked else []
    merged, kept_commands = plan_registration(repo_root, codex_home, interpreter, document, server,
                                              connection_kept=connection_kept)
    notes += kept_commands
    problems = [] if merged == document else [
        "注册声明不是适配器装的那一份（未登记，少了 handler，或还是每次起进程的旧写法）" + (
            f"；注册文件是你的链接，update 不改写它，请手动把下面这些事件整段换成这样：\n"
            f"{_manual_registration(document, merged)}" if linked else "；运行 update 补上")]
    for tokens in map(_command_args, _handlers(document)):
        if not any(Path(token).suffix == ".py" and Path(token).name in names for token in tokens):
            continue
        for index, token in enumerate(tokens):
            if not (index == 0 or token.endswith(".py")):
                continue
            path = Path(token)
            seen = (_managed.inspect(codex_home, path, follow=True)
                    if path.is_absolute() and path.is_relative_to(codex_home) else None)
            if seen is not None and seen.link is not None and not seen.present:
                problems.append(f"注册的 hook 指向你的链接 {_managed.describe_link(seen.link)}，目标不存在："
                                "Codex 每次调用它都会出错。OS 不删也不改这个链接；把它指回存在的文件，"
                                "或自己删掉它后运行 update 装回 OS 的副本")
            elif (seen.kind == "absent" if seen is not None
                  else not path.is_file() and not (index == 0 and shutil.which(token))):
                problems.append(f"Hook 命令路径不存在: {token}")
    return problems, notes


def status(repo_root: Path, codex_home: Path, interpreter: Path) -> int:
    """Read-only check of hook copies, registration and role files by the action table (design §10.4 B).

    Only what an update has to fix fails: a shipped hook copy or role that is missing,
    and a registration that is not the adapter's. An older version, the user's bytes,
    a link and a file that cannot be determined are counted and named.
    """
    surface = _surface(repo_root)
    files, entries = _hook_files(surface), tuple(surface.CODEX_HOOK_SCRIPTS)
    install_dir = codex_home / "hooks" / OBSERVER_DIRNAME
    receipt = _receipt(install_dir)
    if receipt.get("provider") == "package":
        print("安装来源：桌面程序。请在桌面程序查看接入状态或换回源码。")
    recorded_hooks = _installed_hashes(receipt)
    stub = hashlib.sha256(_versions.stub_bytes()).hexdigest()
    hooks = [(" hook 入口", install_dir / name, *_copy_state(codex_home, install_dir / name, [  # the receipt alone
        recorded_hooks.get(name), *_versions.STUB_SHA256], stub)) for name in entries]
    states = [state for _what, _path, state, _seen in hooks]
    _name_aside(hooks, kept=False)
    problems, notes = _registration_problems(repo_root, codex_home, interpreter, files,
                                             connection_kept=_only_hooks(receipt))
    for line in [*notes, *problems]:
        print(line)
    chain = _versions.current(codex_home, install_dir, known=files)
    expected = _release(repo_root, surface).name
    incomplete = chain.layout == "versioned" and bool(chain.problems)
    broken = any(problem.state == "missing" for problem in chain.problems)  # the rest is named, not a failure
    present = len(entries) - states.count("missing") - states.count("linked")
    drifted = states.count("stale") + states.count("users")
    print(f"安装目录: {'存在' if install_dir.is_dir() else '缺失'} {install_dir}")
    layout = {"flat": "平铺（未切到版本目录，update 迁移）", "absent": "未安装", "linked": "在你的链接处"}
    print(f"Hook 链: {chain.name or layout.get(chain.layout, chain.layout)}；本仓库 {expected}"
          + (f"；不完整: {'; '.join(map(str, chain.problems))}" if incomplete else "")
          + "".join(f"；保留（用户的）: {note}" for note in chain.kept))
    print(f"入口: 存在 {present}/{len(entries)}, 是在发的桩 {present - drifted}/{len(entries)}, "
          f"漂移 {drifted}, 缺失 {states.count('missing')}")
    print(f"注册: {'需要安装或更新' if problems else '已登记（保留定制声明）'}")
    installed_agents, retired_agents = _recorded_agents(receipt)
    recorded = {**retired_agents, **installed_agents}
    roles = [(" Codex 角色文件", codex_home / AGENTS_DIRNAME / source.name, *_copy_state(
        codex_home, codex_home / AGENTS_DIRNAME / source.name, [recorded.get(source.name)], _sha256(source)))
        for source in sorted((repo_root / AGENT_SOURCE).glob("*.toml"))]
    role_states = [state for _what, _path, state, _seen in roles]
    _name_aside(roles, kept=False)
    print(f"角色: {role_states.count('current')}/{len(roles)} 与仓内一致, "
          f"旧版 {role_states.count('stale')}（更新时刷新）, 用户的 {role_states.count('users')}（保留）, "
          f"链接 {role_states.count('linked')}（用户自己的安排，跳过）, 无法判定 {role_states.count('unknown')}, "
          f"缺失 {role_states.count('missing')}")
    return 0 if "missing" not in states and not problems and "missing" not in role_states and not broken else 1


def _withdrawn_config(codex_home: Path, receipt: dict[str, Any]) -> tuple[str, str] | None:
    """(config.toml now, as uninstall leaves it): only fields the receipt says the adapter set, still at its value.

    Read through the user's link if it is one (reads may follow); never written there:
    the change is printed for the user to make, and the file stays as it is. None when
    it cannot be read: kept, and the helper it may still name stays too.
    """
    try:
        config_text = _config_toml(codex_home)
    except RuntimeError as refused:
        print(f"MCP 配置{refused}；保留，MCP helper 一并保留")
        return None
    before_fields, installed_fields = receipt.get("mcp_before", {}), receipt.get("mcp_installed", {})
    if not installed_fields or not config_text:
        return config_text, config_text
    server = tomllib.loads(config_text).get("mcp_servers", {}).get("ai-team-os", {})
    restore, remove = {}, set()
    for key, value in installed_fields.items():
        if server.get(key) != value or key not in before_fields:
            continue
        prior = before_fields[key]
        if prior["present"]:
            restore[key] = prior["value"]
        else:
            remove.add(key)
    # A user-added field in a new server must not be stranded without URL.
    if "url" in remove and set(server) - remove:
        print("保留用户修改的 MCP 表及 helper；避免留下缺少连接地址的配置")
        return config_text, config_text
    rendered = _config_text(config_text, restore, remove=remove)
    linked = _user_link(codex_home, codex_home / "config.toml")
    if linked is not None and rendered != config_text:
        print(f"MCP 配置{_refusal(codex_home / 'config.toml', linked)}；要撤掉 OS 的 MCP 条目，请手动在 "
              f"[mcp_servers.ai-team-os] 里删掉 {', '.join(sorted(remove)) or '（无）'}"
              + (f"，并改回 {json.dumps(restore, ensure_ascii=False)}" if restore else "") + "；MCP helper 一并保留")
        return config_text, config_text
    return config_text, rendered


def _uninstall_files(repo_root: Path, codex_home: Path, names: tuple[str, ...], receipt: dict[str, Any],
                     config: tuple[str, str] | None) -> tuple[list[Path], list[tuple[Path, str]], list[Path]]:
    """(the files uninstall removes, the files it keeps with why, the folders it removes when empty).

    Removed: what the receipt recorded and is still there with those bytes. Every root
    hook file (the entry stubs, retired files included), role file (shipped names too)
    and the MCP helper is judged by the receipt's rule (design §10.4 B), an entry stub
    also by the stub ledger (hook_versions.STUB_SHA256, as update judges it); every
    version folder by its own manifest, with CURRENT (hook_versions.removal); the rest
    (a link, the user's bytes, a file that cannot be determined) stays and is named.
    """
    install_dir = codex_home / "hooks" / OBSERVER_DIRNAME
    hashes = _installed_hashes(receipt)
    installed_agents, retired_agents = _recorded_agents(receipt)
    roles = {**retired_agents, **installed_agents}
    role_names = sorted(set(roles) | {source.name for source in (repo_root / AGENT_SOURCE).glob("*.toml")})
    # As recorded: retired files, and every file of an install never switched to versions (its modules too).
    on_record = [name for name in (*receipt.get("files", []), *receipt.get("retired_files", []))
                 if isinstance(name, str) and name and Path(name).name == name and "\\" not in name
                 and Path(name).suffix in {".py", ".sh"}]
    # A root hook file is the adapter's by the receipt, and an entry stub by the stub ledger too (as update judges it).
    candidates = [(" hook 文件", install_dir / name, [hashes.get(name), *_versions.STUB_SHA256])
                  for name in dict.fromkeys([*names, *on_record])]
    candidates += [(" Codex 角色文件", codex_home / AGENTS_DIRNAME / name, [roles.get(name)]) for name in role_names]
    helper = codex_home / "bin/aiteam-http-headers.py"
    kept: list[tuple[Path, str]] = []
    if config is not None and str(helper) not in config[1]:  # the helper goes once nothing names it
        candidates.append((" MCP helper", helper, [receipt.get("helper_sha256")]))
    elif _managed.inspect(codex_home, helper).present:
        kept.append((helper, "config.toml 仍引用它，或读不出"))
    judged = [(what, path, *_copy_state(codex_home, path, owned, owned[0])) for what, path, owned in candidates]
    why = {"users": "用户修改或来源未知", "unknown": "读不出"}
    for what, path, state, seen in judged:
        if state == "users":
            print(f"保留用户修改或来源未知的{what}: {path}")
        if state in why or (state == "linked" and seen.present):
            kept.append((path, why.get(state) or f"在你的链接处，{_managed.describe_link(seen.link)}"))
    _name_aside(judged, kept=True)
    files = [path for _what, path, state, _seen in judged if state in ("current", "stale")]  # the adapter's bytes
    files += _bytecode_of(codex_home, install_dir, files)
    versions = _versions.removal(codex_home, install_dir)
    files += [path for path in versions.files if path not in files]
    unproven = "回执里没有它，OS 证明不了是自己的"
    kept += [(note.path, unproven if note.state == "users" else note.reason)  # the root is judged below
             for note in versions.kept if install_dir / _versions.VERSIONS in note.path.parents]
    receipt_path = install_dir / META_NAME
    emptied = [install_dir, install_dir / _BYTECODE, *versions.folders]  # removed once nothing else is left
    known = {path for _what, path, _recorded in candidates} | {receipt_path, *files, *emptied}
    for folder in dict.fromkeys(emptied):  # plain folders only: name what else is left there
        if _managed.inspect(codex_home, folder) == _managed.Seen("other"):
            named = {path for path, _why in kept}
            kept += [(path, unproven) for path in sorted(folder.iterdir())
                     if path not in known and path not in named]
    seen = _managed.inspect(codex_home, receipt_path)
    if seen.link is not None and seen.present:
        kept.append((receipt_path, f"在你的链接处，{_managed.describe_link(seen.link)}"))
    elif seen.kind == "file" and receipt:  # withdrawn with the registration
        files.append(receipt_path)
    elif seen.kind != "absent":
        kept.append((receipt_path, "回执读不出或无效，什么都证明不了"))
    return files, kept, [folder for folder in versions.folders if folder != install_dir]


_BYTECODE = "__pycache__"


def _bytecode_of(codex_home: Path, install_dir: Path, removed: list[Path]) -> list[Path]:
    """Python's compiled caches of the hook scripts uninstall removes: derived from them, they go with them.

    Codex runs the hooks with Python, which writes ``__pycache__/<stem>.<tag>.pyc``
    next to the modules they import. Only plain files of a removed script's stem in a
    plain ``__pycache__`` folder count; anything else there stays and is named.
    """
    folder = install_dir / _BYTECODE
    if _managed.inspect(codex_home, folder) != _managed.Seen("other"):
        return []
    stems = {path.stem for path in removed if path.parent == install_dir and path.suffix == ".py"}
    return [path for path in sorted(folder.iterdir()) if path.suffix == ".pyc" and path.name.split(".", 1)[0] in stems
            and _managed.inspect(codex_home, path).kind == "file"]


def _print_kept(kept: list[tuple[Path, str]], *, dry_run: bool) -> None:
    """The files uninstall leaves behind, and how to remove them by hand."""
    if not kept:
        return
    print(f"{'卸载后会保留' if dry_run else '保留下来'}的文件（{len(kept)} 个，OS 没有删）：")
    for path, why in kept:
        print(f"  {path}（{why}）")
    print("不要了就手动删除（例如 rm <路径>）；在链接处的是你自己的安排，删链接本身还是它指向的文件由你决定")


# Codex sessions build their hook registry at start and never read hooks.json again (design §3.5 lifetime
# rule 1): once the observer's files are gone, every tool call of a session still open is blocked by a hook.
# One line per language, each within 160 columns.
SESSIONS_HINT = ("提示：还开着的 Codex 会话不会重读 hooks.json，卸载后它们每次调用工具都会被 hook 拦下；"
                 "请先重启或关掉这些会话。",
                 "Note: open Codex sessions keep the old hooks.json; after uninstall a hook blocks each of their "
                 "tool calls. Restart or close them first.")


def uninstall(repo_root: Path, codex_home: Path, interpreter: Path, *, dry_run: bool) -> int:
    """Withdraw the registration, the MCP entry and every file the receipt proves is the adapter's.

    Like the hook transaction, all or nothing on the registration: when hooks.json
    cannot be read, or the OS registration has to come out of a hooks.json that is the
    user's link (writes never follow one), the whole uninstall is refused with what to
    do by hand, since removing the copies would leave a registration pointing at
    nothing. Anything else that is not provably the adapter's stays and is listed at
    the end; the rest goes on. Both the preview and the real run remind the user to
    restart the Codex sessions still open (``SESSIONS_HINT``).
    """
    _orca.require_direct_home(codex_home, _default_home())
    names = tuple(_surface(repo_root).CODEX_HOOK_SCRIPTS)
    install_dir = codex_home / "hooks" / OBSERVER_DIRNAME
    if _receipt(install_dir).get("provider") == "package":
        raise RuntimeError("此配置根由桌面程序接入，请通过桌面程序断开接入。")
    hooks_path = codex_home / MANIFEST_NAME
    try:
        document, _raw = _load_hooks(codex_home)
    except RuntimeError as refused:
        raise RuntimeError(f"卸载要先撤掉注册，但{refused}；整批未改动。修好它的权限或内容后重新运行卸载，"
                           f"或手动删掉其中命令指向 {install_dir} 的 handler 后再运行") from None
    merged = _unregister(document, install_dir)
    changed = merged != document
    linked = _user_link(codex_home, hooks_path)
    if changed and linked is not None:
        ours = [handler for handler in _handlers(document) if _is_owned(handler, install_dir)]
        raise RuntimeError(f"卸载要撤掉注册，但注册文件{_refusal(hooks_path, linked)}；整批未改动。请手动在链接指向的"
                           f"文件里删掉下面这些 handler，再重新运行卸载：\n" + "\n".join(
                               handler.get("command") or json.dumps(handler, ensure_ascii=False) for handler in ours))
    receipt = _receipt(install_dir)
    config = _withdrawn_config(codex_home, receipt)
    files, kept, folders = _uninstall_files(repo_root, codex_home, names, receipt, config)
    print(f"将移除注册组: {'是' if changed else '否'}")
    print(f"将移除文件: {', '.join(str(path) for path in files) if files else '无'}")
    if changed or any(install_dir in path.parents for path in files):
        print("\n".join(SESSIONS_HINT))
    if dry_run:
        _print_kept(kept, dry_run=True)
        return 0
    root, physical = _pinned(codex_home)  # the writes and deletes below stay in this one folder
    hooks_file, config_file, doomed = (physical(hooks_path), physical(codex_home / "config.toml"),
                                       [physical(path) for path in files])
    targets = [hooks_file, config_file, *doomed]
    saved = {path: (state.data if (state := _managed.inspect(root, path)).kind == "file" else None)
             for path in targets}
    modes = {path: stat.S_IMODE(path.stat().st_mode) for path in targets if saved[path] is not None}
    done: list[Path] = []  # each write or delete is atomic: a failed one left its file as it was
    try:
        if changed:
            backup = _backup(root, hooks_file)
            _atomic_json(root, hooks_file, merged)
            done.append(hooks_file)
            print(f"已更新注册文件（备份: {backup or '无'}）")
        if config is not None and config[1] != config[0]:
            _backup(root, config_file)
            _write_bytes(root, config_file, config[1].encode())
            done.append(config_file)
        for path in doomed:
            _managed.unlink(root, path, missing_ok=True)
            done.append(path)
    except BaseException as error:
        _restore(root, done, saved, error, modes)
        raise
    for folder in (*folders, install_dir / _BYTECODE, install_dir, codex_home / AGENTS_DIRNAME):
        _managed.remove_empty_dir(root, physical(folder))  # only a plain folder with nothing of the user's left
    print("已移除 Codex 适配器文件与注册；共享 API、数据库和 Claude 文件未改动")
    _print_kept(kept, dry_run=False)
    return 0


def _server(config: str) -> dict[str, Any]:
    """The OS entry among the MCP servers of a config.toml."""
    return tomllib.loads(config).get("mcp_servers", {}).get(_call_rule.SERVER, {})


def _connection(codex_home: Path, explicit_url: str | None) -> tuple[str, dict[str, Any]]:
    mcp = _server(_config_toml(codex_home))
    url = explicit_url or os.environ.get("AITEAM_API_URL") or mcp.get("url")
    if not url:
        raise RuntimeError("缺少 HTTP MCP 地址；配置 mcp_servers.ai-team-os.url 或传 --api-url http://127.0.0.1:端口")
    return _local_api(url), mcp


def _local_api(url: str) -> str:
    """The address of the service an API or MCP URL names; refused unless it is this machine's."""
    parsed = urlsplit(url)
    if (parsed.scheme != "http" or parsed.hostname not in {"localhost", "127.0.0.1", "::1"}
            or parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment
            or parsed.path not in {"", "/", "/mcp", "/mcp/"}):
        raise RuntimeError("仅支持无凭据的本机 HTTP API/MCP 地址")
    # Validate the port before printing or starting anything.
    port = 80 if parsed.port is None else parsed.port
    if not 1 <= port <= 65535:
        raise RuntimeError("API 端口无效")
    return f"{parsed.scheme}://{parsed.netloc}"


def _ready(url: str) -> tuple[bool, str]:
    from aiteam.runtime import inspect

    status = inspect(url=url if urlsplit(url).port else f"{url}:80", capability="mcp")
    if status.ok and status.state == "running":
        return True, "HTTP MCP 已就绪"
    return False, status.message or status.reason


def connection_status(codex_home: Path, explicit_url: str | None = None) -> int:
    try:
        url, mcp = _connection(codex_home, explicit_url)
    except (RuntimeError, ValueError, OSError) as error:
        print(f"MCP 配置: {error}")
        return 1
    print(f"MCP API: {url}")
    helper = mcp.get("http_headers_helper")
    missing = False
    if not isinstance(helper, str) or not helper.strip():
        print("MCP helper: 未配置 http_headers_helper")
        missing = True
    else:
        try:
            tokens = shlex.split(helper)
            for index, token in enumerate(tokens):
                if index == 0 or token.endswith(".py"):
                    if not (Path(token).is_file() or (index == 0 and shutil.which(token))):
                        print(f"MCP helper 路径不存在: {token}")
                        missing = True
        except ValueError:
            print("MCP helper: 命令引用不完整")
            missing = True
    ready, detail = _ready(url)
    print(detail)
    receipt = _receipt(codex_home / "hooks" / OBSERVER_DIRNAME)
    runtime_dir = receipt.get("runtime_dir")
    if runtime_dir and Path(runtime_dir).is_dir():
        runtime_script = Path(receipt.get("repo_root", ROOT)) / RUNTIME_SCRIPT
        result = subprocess.run([str(receipt.get("python", sys.executable)), str(runtime_script),
                                 "status", "--api-url", url, "--runtime-dir", runtime_dir],
                                capture_output=True, text=True, timeout=10)
        if result.returncode == 0:
            runtime = json.loads(result.stdout)
            if runtime.get("restart_required") is True:
                print("运行中的 API 源码已变化，请运行 aiteam service restart 后重连。")
                missing = True
            elif runtime.get("api_ready") and runtime.get("restart_required") is None:
                print("运行中的 API 源码版本未知：不能据此认定更新已生效")
    return 0 if ready and not missing else 1


def start(repo_root: Path, codex_home: Path, interpreter: Path, explicit_url: str | None,
          *, dry_run: bool = False) -> int:
    from aiteam.runtime import RuntimeConflict, inspect, process, provider
    from aiteam.runtime.registry import local_address, selected_db
    from aiteam.types import RuntimeProvider

    url, _ = _connection(codex_home, explicit_url)
    if urlsplit(url).port is None:
        url += ":80"
    status = inspect(url=url, capability="mcp")
    if status.ok and status.state == "running":
        print(f"复用已运行的服务: {url}")
        return 0
    if os.environ.get("AITEAM_API_URL", "").strip():
        raise RuntimeError(f"AITEAM_API_URL 指定的服务仅供连接。{status.message}")
    host, port = local_address(url)
    fallback = RuntimeProvider(kind="source", code_root=str(repo_root / "src"), python=str(interpreter))

    if dry_run:
        if not status.ok:
            raise RuntimeError(status.message or status.reason)
        if status.manager in {"center", "resident"}:
            raise RuntimeError("本机服务已交由原管理器运行，请在原管理器中查看。")
        source = provider.select(selected_db(), fallback=fallback)
        print(shlex.join(process.command(port, host=host, provider=source)))
        return 0

    def announce(actual_url: str) -> None:
        print(f"前台启动服务 {actual_url}，Ctrl-C 关闭；另开终端重连 Codex。", flush=True)

    try:
        return process.run_foreground(port, host=host, provider=fallback, capability="mcp", on_start=announce)
    except RuntimeConflict as error:
        if error.reason == "mcp_unavailable":
            print(str(error), file=sys.stderr)
            return 1
        if error.reason not in {"already_running", "starting"}:
            raise
        deadline = time.monotonic() + 15
        while (remaining := deadline - time.monotonic()) > 0:
            status = inspect(url=url, capability="mcp", timeout=min(remaining, 1.0))
            if status.ok and status.state == "running":
                print(f"复用已运行的服务: {url}")
                return 0
            if status.reason != "api_not_answering":
                break
            time.sleep(min(0.05, remaining))
        raise RuntimeError(status.message or str(error)) from error



def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AI Team OS Codex 适配器生命周期管理")
    parser.add_argument("command", choices=("install", "update", "upgrade", "status", "uninstall", "start"))
    parser.add_argument("--repo-root", type=Path, default=ROOT)
    parser.add_argument("--codex-home", type=Path, help="仅处理指定的 Codex home")
    parser.add_argument("--python", dest="interpreter", type=Path,
                        help="Python 路径；update/upgrade 默认沿用安装回执")
    parser.add_argument("--api-url", help="本机 HTTP API 根地址；否则读环境或 Codex MCP 配置")
    parser.add_argument("--runtime-dir", type=Path, help="按需 API 运行记录目录，默认在所选 Codex home 内")
    parser.add_argument("--hooks-only", action=argparse.BooleanOptionalAction, default=None,
                        help="仅处理 Hook；update/upgrade/status 默认沿用回执模式")
    parser.add_argument("--dry-run", action="store_true", help="只显示计划，不写入")
    parser.add_argument("--json", action="store_true", help="update 输出稳定 JSON 预览/结果")
    parser.add_argument("--expected-preview", type=Path, help="update 应用前核对的原始 JSON 预览；- 从 stdin 读取")
    parser.add_argument("--apply", action="store_true", help="确认执行卸载；install/update 不需要")
    parser.add_argument("--no-migrate-data", action="store_true",
                        help="update 时不迁移 OS 数据目录（缺省：旧位置的数据过七道闸后迁到新位置）")
    args = parser.parse_args(argv)
    repo_root = args.repo_root.expanduser().resolve()
    codex_home = (args.codex_home or _paths.codex_home()).expanduser().absolute()
    # Keep the interpreter spelling the user/installer supplied. Resolving a
    # Homebrew symlink changes the command string and falsely looks like a
    # registration change, even though it is the same executable.
    interpreter = args.interpreter.expanduser().absolute() if args.interpreter else None
    if (args.json or args.expected_preview) and args.command != "update":
        parser.error("--json/--expected-preview 仅支持 update")
    if args.expected_preview and args.dry_run:
        parser.error("--expected-preview 不能与 --dry-run 同用")
    options = {"api_url": args.api_url, "runtime_dir": args.runtime_dir, "hooks_only": args.hooks_only}
    if args.command in {"install", "update"} and not (args.codex_home or args.json or args.expected_preview):
        return _ordinary_change(repo_root, codex_home, {"interpreter": interpreter, **options},
                                installing=args.command == "install", dry_run=args.dry_run,
                                no_migrate_data=args.no_migrate_data)
    if args.command in {"install", "update", "uninstall"}:
        _orca.require_direct_home(codex_home, _default_home())
    if args.command == "upgrade":
        return upgrade(repo_root, args.codex_home, interpreter, dry_run=args.dry_run,
                       api_url=args.api_url, runtime_dir=args.runtime_dir, hooks_only=args.hooks_only)
    if args.command == "update":
        if args.expected_preview:
            source = (sys.stdin.read() if str(args.expected_preview) == "-"
                      else args.expected_preview.read_text(encoding="utf-8"))
            preview = json.loads(source)
        else:
            preview = preview_update(repo_root, codex_home, interpreter, **options)
        # Only a plain CLI update moves data (before the files); the JSON paths are the API's own.
        plain = not (args.json or args.expected_preview or args.no_migrate_data)
        migration = _migrate_data_dir(apply=not args.dry_run) if plain else None
        if args.dry_run:
            result = preview
        elif args.expected_preview:
            result = apply_update(repo_root, codex_home, interpreter, expected_preview=preview, **options)
        else:
            # A plain CLI update is not approval to overwrite user edits.
            plan = _plan_update(repo_root, codex_home, interpreter, allow_modified=False, **options)
            result = _apply_install(codex_home, *plan)
            if not args.json:
                _record_update(repo_root, codex_home, migration)
        _print_update(result, as_json=args.json)
        if args.dry_run and not args.json:
            print(_install_record_plan(migration is not None))
        return 0
    if args.command == "status":
        home = _orca.source_home(codex_home, _default_home())
        options = _update_options(home, interpreter, api_url=args.api_url,
                                  runtime_dir=args.runtime_dir, hooks_only=args.hooks_only)
        result = status(repo_root, home, options["interpreter"])
        return result if options["hooks_only"] else max(result, connection_status(home, options["api_url"]))
    interpreter = interpreter or Path(sys.executable)
    if args.command == "start":
        return start(repo_root, codex_home, interpreter, args.api_url, dry_run=args.dry_run)
    if args.command == "uninstall":
        return uninstall(repo_root, codex_home, interpreter, dry_run=args.dry_run or not args.apply)
    result = install(repo_root, codex_home, interpreter, dry_run=args.dry_run,
                     api_url=args.api_url, runtime_dir=args.runtime_dir, hooks_only=bool(args.hooks_only))
    if result == 0:
        _remember_install(repo_root, codex_home, dry_run=args.dry_run)
    return result


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Codex 适配器: {error}", file=sys.stderr)
        raise SystemExit(1)
