#!/usr/bin/env python3
"""Every shipped Python file compiles, and every module of aiteam imports, on the running Python.

usage: check_package_imports.py

ci.yml's python-floor job runs this on the oldest Python ``requires-python`` admits, with the
package's runtime dependencies installed, on every push (the private repository's included). A
module that imports a newer standard library name stops the CLI, the API and the MCP server on that
Python, and the full matrix, the first place that runs the tests on it, runs only on the public
repository: the v1.19.0 candidate reached it with ``itertools.batched`` (3.12) in five modules.

Covered: syntax everywhere under SHIPPED, and import-time names in aiteam. Not covered: a newer name
used inside a function body, or in a script or hook that is not part of the package (compiled only).

Refused imports that are not failures: a module that runs only as a script (SCRIPT_ONLY), and a
module whose missing dependency belongs to an optional extra of pyproject.toml.
"""

from __future__ import annotations

import importlib
import pkgutil
import re
import sys
import tomllib
from collections.abc import Iterable, Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYPROJECT = ROOT / "pyproject.toml"
# What runs on the user's Python: the package, the installer and adapter scripts, the hooks.
SHIPPED = ("install.py", "src", "scripts", "plugin")
# Refuses to import as a module by design: it runs as a hook's script.
SCRIPT_ONLY = frozenset({"aiteam.hooks.entry_stub"})
# Extras for working on the package, not for running it: a module needing one is a failure.
DEVELOPMENT_EXTRAS = frozenset({"dev"})
_REQUIREMENT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def floor_version(pyproject: Path = PYPROJECT) -> str:
    """The oldest Python ``requires-python`` admits, as "3.11" (it is written as ``>=X.Y``)."""
    spec = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["requires-python"]
    match = re.fullmatch(r">=\s*(\d+\.\d+)", spec.strip())
    if match is None:
        raise ValueError(f"requires-python is not of the form >=X.Y: {spec!r}")
    return match.group(1)


def optional_imports(pyproject: Path = PYPROJECT) -> frozenset[str]:
    """The top-level import names of the runtime extras' requirements."""
    extras = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"].get("optional-dependencies", {})
    return frozenset(_import_name(requirement) for extra, requirements in extras.items()
                     if extra not in DEVELOPMENT_EXTRAS for requirement in requirements)


def _import_name(requirement: str) -> str:
    """The top-level name a requirement's distribution is imported by, by the usual convention
    (langchain-core>=0.3 -> langchain_core, zope.interface -> zope)."""
    distribution = _REQUIREMENT_NAME.match(requirement).group()
    return distribution.replace("-", "_").lower().partition(".")[0]


def python_files(root: Path, shipped: Iterable[str] = SHIPPED) -> Iterator[Path]:
    for name in shipped:
        path = root / name
        if path.is_file():
            yield path
            continue
        yield from sorted(file for file in path.rglob("*.py")
                          if not {"__pycache__", "node_modules"} & set(file.relative_to(root).parts))


def compile_errors(root: Path = ROOT, shipped: Iterable[str] = SHIPPED) -> list[str]:
    """Files under ``shipped`` this Python cannot compile (nothing is written: no bytecode)."""
    errors = []
    for path in python_files(root, shipped):
        try:
            compile(path.read_bytes(), str(path), "exec", dont_inherit=True)
        except (SyntaxError, ValueError) as error:
            errors.append(f"{path.relative_to(root)}:{getattr(error, 'lineno', '?')}: {error}")
    return errors


def import_errors(package: str = "aiteam", optional: frozenset[str] | None = None) -> list[str]:
    """Modules of ``package`` that do not import, but those SCRIPT_ONLY or missing an optional extra."""
    optional = optional_imports() if optional is None else optional
    errors: dict[str, str] = {}

    def refused(name: str, error: BaseException) -> None:
        missing = error.name.partition(".")[0] if isinstance(error, ModuleNotFoundError) and error.name else ""
        if name not in SCRIPT_ONLY and missing not in optional:
            errors.setdefault(name, f"{name}: {type(error).__name__}: {error}")

    root = importlib.import_module(package)
    # walk_packages imports each package it yields once more, to look inside, and reports here one
    # that does not import (already refused below).
    for module in pkgutil.walk_packages(root.__path__, f"{package}.",
                                        onerror=lambda name: refused(name, sys.exc_info()[1])):
        if module.name.rpartition(".")[2] == "__main__":
            continue  # Runs the command line: importing it is running it.
        try:
            importlib.import_module(module.name)
        except (Exception, SystemExit) as error:
            refused(module.name, error)
    return list(errors.values())


def main() -> int:
    print(f"Python {sys.version.split()[0]}; requires-python admits {floor_version()} and later")
    errors = compile_errors() + import_errors()
    for error in errors:
        print(error, file=sys.stderr)
    print(f"{len(errors)} problem(s)" if errors else "every shipped file compiles, every aiteam module imports")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT / "src"))
    raise SystemExit(main())
