"""Resolve Python module launches without importing the installation being examined.

This file also runs directly from install.py, before third-party dependencies exist.
"""

from __future__ import annotations

import ast
import os
import re
import site
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path


def module_literals(tree: ast.Module, symbol: str) -> list[object] | None:
    values: list[object] = []
    for statement in tree.body:
        if isinstance(statement, ast.Assign):
            targets = statement.targets
        elif isinstance(statement, ast.AnnAssign):
            targets = [statement.target]
        else:
            continue
        if any(isinstance(target, ast.Name) and target.id == symbol for target in targets):
            if not isinstance(statement.value, ast.Constant):
                return None
            values.append(statement.value.value)
    return values


def _site_roots(python: Path, env: Mapping[str, str]) -> Iterator[Path]:
    # Read the interpreter's on-disk layout without running it or using the caller's PYTHONPATH.
    try:
        real = python.resolve()
        same_interpreter = python.samefile(sys.executable)
    except (OSError, RuntimeError):
        return
    prefix = python.parent.parent if python.parent.name in ("bin", "Scripts") else python.parent
    if same_interpreter and not (prefix / "pyvenv.cfg").is_file():
        if not env.get("PYTHONNOUSERSITE"):
            yield Path(site.getusersitepackages())
        yield from map(Path, site.getsitepackages())
        return
    if os.name == "nt":
        yield prefix / "Lib" / "site-packages"
        return
    match = re.fullmatch(r"python(3\.\d+)", real.name)
    if match is None:
        return
    version = match[1]
    # In Homebrew the binary is in its framework but pip's global site is under the Cellar's parent.
    brew = next((parent.parent for parent in real.parents if parent.name == "Cellar"), None)
    for root in dict.fromkeys(root for root in (prefix, brew, real.parent.parent) if root is not None):
        yield root / "lib" / f"python{version}" / "site-packages"
        yield root / "lib" / f"python{version}" / "dist-packages"


def _editable(site_root: Path, files=None) -> tuple[Path, int] | None:
    """A Hatch editable installation has one literal path. Never evaluate .pth code."""
    if files is None:
        from aiteam.hooks import managed_paths as files

    marker = site_root / "_editable_impl_ai_team_os.pth"
    signature = files.signature(site_root, marker)
    if signature[0] == "absent":
        return None
    seen = files.inspect(site_root, marker, limit=16_384)
    if signature[0] != "present" or seen.kind != "file" or files.signature(site_root, marker) != signature:
        raise ValueError("unexpected editable marker")
    lines = seen.data.decode("utf-8").splitlines()
    if len(lines) != 1 or not Path(lines[0]).is_absolute():
        raise ValueError("ambiguous editable registration")
    _, _, _, changed_at, _, _ = signature
    return Path(lines[0]).resolve(), changed_at


def _shadowed(root: Path) -> bool:
    return root.is_file() or (root / "aiteam.py").is_file()


def _installed(root: Path) -> bool:
    return (root / "aiteam" / "__init__.py").is_file()


def before_pip(source: Path, files=None) -> tuple[str, int] | None:
    """Bind the pre-update path and change time to this checkout before pip can switch it."""
    try:
        for root in _site_roots(Path(sys.executable), os.environ):
            if _shadowed(root) or _installed(root):
                return None
            if marker := _editable(root, files):
                target, stamp = marker
                return (str(root), stamp) if target == source.resolve() and _installed(target) else None
    except (OSError, RuntimeError, ValueError):
        pass
    return None


def import_root(
    python: Path, env: Mapping[str, str], cwd: Path | None, *,
    started: float | None = None, previous: tuple[str, int] | None = None,
) -> Path | None:
    """Read the selected module in search order. A later rebind cannot identify a running process."""
    if env.get("PYTHONHOME"):
        return None
    try:
        roots = [cwd] if cwd is not None and not env.get("PYTHONSAFEPATH") else []
        if pythonpath := env.get("PYTHONPATH"):
            for entry in pythonpath.split(os.pathsep):
                if cwd is None and not Path(entry).is_absolute():
                    return None
                roots.append(cwd / entry if cwd is not None else Path(entry))
        for root in roots:
            if _shadowed(root):
                return None
            if _installed(root):
                return root.resolve()
        if started is not None and not env.get("PYTHONNOUSERSITE"):
            if any(env.get(key) != os.environ.get(key) for key in ("HOME", "PYTHONUSERBASE")):
                return None
        for site_root in _site_roots(python, env):
            if _shadowed(site_root):
                return None
            if _installed(site_root):
                return site_root.resolve()
            if marker := _editable(site_root):
                target, stamp = marker
                if started is not None:
                    if previous and previous[0] == str(site_root):
                        stamp = previous[1]
                    if stamp >= started * 1_000_000_000:
                        return None
                if _installed(target):
                    return target
    except (OSError, RuntimeError, ValueError):
        pass
    return None
