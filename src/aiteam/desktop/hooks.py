"""Run the Hook release picked by the current desktop launcher process."""

from __future__ import annotations

import os
import sys
from collections.abc import Iterable
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING

from aiteam.desktop.layout import PackageError
from aiteam.hooks import hook_versions, managed_paths
from aiteam.paths import cc_main_chain_dir, own_cc_config_dir

if TYPE_CHECKING:
    from aiteam.types import AdapterHost

_CHAIN_NAMES = {"cc": "ai-team-os", "codex": "ai-team-os-observer"}


def hook_root(host: AdapterHost, script: Path) -> Path:
    """Check the registered stub and return the physical host profile containing it."""
    if host == "cc" and os.name == "posix" and not script.is_absolute() and script.parent == cc_main_chain_dir():
        # The shell can expand CLAUDE_CONFIG_DIR to a path relative to the host's cwd.
        script = script.absolute()
    if (not script.is_absolute() or script.suffix != ".py" or not hook_versions.valid_name(script.name)
            or script.parent.name != _CHAIN_NAMES.get(host) or script.parent.parent.name != "hooks"):
        raise PackageError("invalid_hook", "无法识别桌面版 Hook 入口，请修复宿主接入。")
    root = script.parents[2].resolve()
    if not hook_versions.stub_at(root, root / script.relative_to(script.parents[2])):
        raise PackageError("invalid_hook", "桌面版 Hook 入口缺失或已修改，请修复宿主接入。")
    return root


def _run_entry(target: Path, source: bytes, args: list[str], siblings: Iterable[str]) -> int:
    # The launcher uses isolated Python, whose first search path can be the standard library.
    previous_argv, previous_path, previous_bytecode = sys.argv, sys.path, sys.dont_write_bytecode
    entry = ModuleType("__main__")
    entry.__file__ = str(target)
    names = {name.removesuffix(".py") for name in siblings if name.endswith(".py")} | {"__main__"}
    prior_modules = {name: sys.modules.pop(name) for name in names if name in sys.modules}
    sys.modules["__main__"] = entry
    sys.argv = [str(target), *args]
    sys.path = [str(target.parent), *previous_path]
    sys.dont_write_bytecode = True
    try:
        exec(compile(source, str(target), "exec", dont_inherit=True), vars(entry))
    except SystemExit as exc:
        if exc.code is None:
            return 0
        if isinstance(exc.code, int):
            return exc.code
        print(exc.code, file=sys.stderr)
        return 1
    finally:
        sys.argv, sys.path, sys.dont_write_bytecode = previous_argv, previous_path, previous_bytecode
        for name in names:
            sys.modules.pop(name, None)
        sys.modules.update(prior_modules)
    return 0


def run_hook(host: AdapterHost, script: Path, args: list[str], release: str) -> int:
    """Execute the registered entry of the selected release with the host's streams and status."""
    root = hook_root(host, script)
    chain = root / script.parent.relative_to(script.parents[2])
    manifest = hook_versions.read_manifest(root, chain, release)
    if manifest is None or manifest.legacy:
        raise PackageError("invalid_hook_release", "找不到桌面版选定的 Hook 版本，请修复宿主接入。")
    if script.name not in manifest.files:
        return 0  # As the entry itself does: an older session may still have a script registered that is gone.
    target = chain / hook_versions.VERSIONS / release / script.name
    seen = managed_paths.inspect(root, target)
    if seen.kind != "file" or hook_versions.sha256(seen.data) != manifest.files[script.name]:
        raise PackageError("invalid_hook_release", "桌面版选定的 Hook 脚本缺失或已修改，请修复宿主接入。")
    if host == "codex":
        os.environ["CODEX_HOME"] = str(root)
    elif own_cc_config_dir().resolve() != root:
        # Keep the default Claude folder implicit. Its global configuration is a sibling.
        os.environ["CLAUDE_CONFIG_DIR"] = str(root)
    return _run_entry(target, seen.data, args, manifest.files)
