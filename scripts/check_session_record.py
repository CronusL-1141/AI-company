#!/usr/bin/env python3
"""I38: the session record has one owner, user_notice.py (docs/session-brief-slim-design.md §10.3).

The record (``brief-state/``) and the one file of v1.17.1 it reads in (``start-owed/``)
are named, located, read and written only in the session-record section of
user_notice.py. Every other module goes through that section's public functions
(begin_start, begin_prompt, decide, settle, finish, ...). Red when, outside the
three user_notice.py copies:

- a string names one of the two folders;
- a private name of the section is reached through the module: an attribute
  (``notice._change_brief``), ``getattr(notice, "_read_record")`` or
  ``from user_notice import _write_record``. The module is whatever a file binds it
  to: a name assigned from ``_user_notice()``, ``_load("user_notice")`` or
  ``sys.modules["user_notice"]``, an ``import user_notice`` alias, or a parameter
  called ``notice`` (the hooks' convention). A ratchet, not a proof: a binding
  of another shape found in review becomes one more rule here.

The section is the text between its two header comments in plugin/hooks/user_notice.py;
its private names are the underscore names it defines at module level. Scans every
Python file of src/, plugin/ and scripts/ (tests reach into the section on purpose).
Prints a one-line summary; exits 1 with the findings.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OWNER = ROOT / "plugin" / "hooks" / "user_notice.py"
SECTION_START = "# Session record: what this session's current context holds"
SECTION_END = "# Fetch from the ledger"
FOLDERS = ("brief-state", "start-owed")
SCANNED = ("src", "plugin", "scripts")


def section_private_names(source: str) -> set[str]:
    """The underscore names defined at module level inside the session-record section."""
    start = source.index(SECTION_START)
    end = source.index(SECTION_END, start)
    first = source.count("\n", 0, start) + 1
    last = source.count("\n", 0, end) + 1
    names: set[str] = set()
    for node in ast.parse(source).body:
        if not first <= node.lineno <= last:
            continue
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            found = [node.name]
        elif isinstance(node, ast.Assign):
            found = [target.id for target in node.targets if isinstance(target, ast.Name)]
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            found = [node.target.id]
        else:
            found = []
        names.update(name for name in found if name.startswith("_") and not name.startswith("__"))
    return names


def _names_the_module(node: ast.AST) -> bool:
    """Is ``node`` an expression that yields the user_notice module?"""
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Name) and func.id == "_user_notice":
            return True
        if isinstance(func, ast.Name) and func.id == "_load":
            return any(isinstance(arg, ast.Constant) and arg.value == "user_notice" for arg in node.args)
        if isinstance(func, ast.Attribute) and func.attr == "get":  # sys.modules.get("user_notice")
            return any(isinstance(arg, ast.Constant) and arg.value == "user_notice" for arg in node.args)
    if isinstance(node, ast.Subscript):  # sys.modules["user_notice"]
        return isinstance(node.slice, ast.Constant) and node.slice.value == "user_notice"
    return False


def _module_names(tree: ast.AST) -> set[str]:
    """The names a file binds to the user_notice module."""
    names = {"notice"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and _names_the_module(node.value):
            names.update(target.id for target in node.targets if isinstance(target, ast.Name))
        elif isinstance(node, ast.Import):
            names.update(alias.asname or alias.name for alias in node.names if alias.name == "user_notice")
    return names


def findings(path: Path, private: set[str]) -> list[str]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (SyntaxError, UnicodeDecodeError):
        return []
    module = _module_names(tree)

    def is_module(node: ast.AST) -> bool:
        return (isinstance(node, ast.Name) and node.id in module) or _names_the_module(node)

    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in private and is_module(node.value):
            found.append(f"{node.lineno}: reaches user_notice.{node.attr}")
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr"
              and len(node.args) >= 2 and is_module(node.args[0]) and isinstance(node.args[1], ast.Constant)
              and node.args[1].value in private):
            found.append(f"{node.lineno}: names user_notice.{node.args[1].value}")
        elif isinstance(node, ast.ImportFrom) and node.module == "user_notice":
            found += [f"{node.lineno}: imports user_notice.{alias.name}" for alias in node.names
                      if alias.name in private]
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            found += [f"{node.lineno}: names the record folder {folder!r}" for folder in FOLDERS
                      if folder in node.value]
    return found


def main() -> int:
    private = section_private_names(OWNER.read_text(encoding="utf-8"))
    if not private:
        print("the session-record section of user_notice.py was not found or defines no private names")
        return 1
    me = Path(__file__).resolve()
    scanned = 0
    report = []
    for top in SCANNED:
        for path in sorted((ROOT / top).rglob("*.py")):
            if path.name == "user_notice.py" or path.resolve() == me or "__pycache__" in path.parts:
                continue
            scanned += 1
            report += [f"{path.relative_to(ROOT)}:{line}" for line in findings(path, private)]
    if report:
        print("\n".join(report))
        return 1
    print(f"{scanned} files, {len(private)} private names of the record section, none reached from outside")
    return 0


if __name__ == "__main__":
    sys.exit(main())
