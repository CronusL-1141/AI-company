#!/usr/bin/env python3
"""I46: three release review items that used to be read by eye, now checked.

  1. The MCP server is launched the same way in all four places a user can get it from:
     plugin/.mcp.json, .mcp.json.example, and the two entries install.py writes (the
     global registration and the project-level fallback). The whole launch definition must
     agree: server name, arguments, environment variables with their values (an address
     and its port among them) and any other key; only the interpreter may differ (the
     plugin says python3, the installer sys.executable) and only the example names a cwd.
  2. Nothing that is not bumped with a release embeds a version: the two MCP files and
     install.py's string constants hold no x.y.z at all (this release's or an old one, a
     path through a versioned folder included). A version written there goes stale the next
     release; comments and docstrings that name the release something was retired in are
     history and stay.
  3. Every skill folder and agent or command file is named as its frontmatter ``name``
     (plugin/skills, plugin/agents, plugin/commands, and this repository's own
     .claude/skills and .claude/agents): the installer copies folders by walking them, so
     a mismatch installs a skill under one name that answers to another.

Usage: python3 scripts/check_release_surfaces.py [--root DIR]
Exit: 0 = all three hold, 1 = any does not (each finding is listed).
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MODULE = "aiteam.mcp.server"
MCP_FILES = ("plugin/.mcp.json", ".mcp.json.example")
UNVERSIONED = (*MCP_FILES, "install.py")
PER_PLACE = ("command", "cwd")  # the interpreter and the example's working folder: allowed to differ
VERSION = re.compile(r"(?<![\d.])\d+\.\d+\.\d+(?![\d.])")  # x.y.z, not part of a longer dotted number
NAMED_FOLDERS = ("plugin/skills", ".claude/skills")  # <folder>/<name>/SKILL.md
NAMED_FILES = ("plugin/agents", "plugin/commands", ".claude/agents")  # <folder>/<name>.md


def _launch(entry: dict) -> dict:
    """A launch definition as compared: every key but the ones each place sets its own way."""
    return {key: value for key, value in entry.items() if key not in PER_PLACE}


def _value(node: ast.expr):
    """A literal's value; anything computed, as its source text (it can only match the same computation)."""
    try:
        return ast.literal_eval(node)
    except (ValueError, TypeError):
        return f"<{ast.unparse(node)}>"


def _installer_entries(source: str) -> tuple[str | None, list[dict]]:
    """install.py's server name and every dict literal it builds to launch the MCP module (a ``**`` spread in one
    shows as its source text)."""
    tree = ast.parse(source)
    name = next((node.value.value for node in ast.walk(tree) if isinstance(node, ast.Assign)
                 and any(isinstance(t, ast.Name) and t.id == "MCP_SERVER_NAME" for t in node.targets)
                 and isinstance(node.value, ast.Constant)), None)
    entries = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            entry = {_value(key) if key is not None else f"<**{ast.unparse(value)}>": _value(value)
                     for key, value in zip(node.keys, node.values, strict=True)}
            if MODULE in (entry.get("args") if isinstance(entry.get("args"), list) else []):
                entries.append(_launch(entry))
    return name, entries


def mcp_launch(root: Path) -> list[str]:
    """Where the four MCP launch definitions disagree."""
    found, seen = [], {}
    for relative in MCP_FILES:
        servers = json.loads((root / relative).read_text(encoding="utf-8")).get("mcpServers") or {}
        if len(servers) != 1:
            found.append(f"{relative}: 应只登记一个 MCP 服务，实有 {sorted(servers)}")
            continue
        (name, entry), = servers.items()
        seen[relative] = (name, _launch(entry))
    name, entries = _installer_entries((root / "install.py").read_text(encoding="utf-8"))
    if len(entries) != 2:
        found.append(f"install.py: 应有全局登记与项目级兜底两处 MCP 启动定义，实有 {len(entries)} 处")
    for index, entry in enumerate(entries, 1):
        seen[f"install.py 第 {index} 处"] = (name, entry)
    if len({json.dumps(value, sort_keys=True) for value in seen.values()}) > 1:
        found.append("MCP 启动方式不一致（服务名、参数、环境变量及其值、其余启动键；解释器与 cwd 除外）：\n"
                     + "\n".join(f"    {where}: {value}" for where, value in seen.items()))
    return found


def _working_text(path: Path) -> list[tuple[int, str]]:
    """(line, text) pairs a file acts on: every line of JSON; the string constants of Python, docstrings left out
    (comments and docstrings that name a release are history, not a pinned version)."""
    text = path.read_text(encoding="utf-8")
    if path.suffix != ".py":
        return list(enumerate(text.splitlines(), 1))
    tree = ast.parse(text)
    docstrings = {id(node.body[0].value) for node in ast.walk(tree)
                  if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                  and node.body and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant)}
    return [(node.lineno, node.value) for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings]


def embedded_version(root: Path) -> list[str]:
    """Files outside the version lockstep that spell a version where it takes effect."""
    return [f"{relative}:{number}: 内嵌了版本号 {found.group(0)}（下一版就过时）：{text.strip()[:100]}"
            for relative in UNVERSIONED for number, text in _working_text(root / relative)
            if (found := VERSION.search(text))]


def _frontmatter_name(path: Path) -> str | None:
    lines = path.read_text(encoding="utf-8").splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    for line in lines[1:]:
        if line.strip() == "---":
            return None
        if line.startswith("name:"):
            return line.split(":", 1)[1].strip().strip("'\"")
    return None


def frontmatter_names(root: Path) -> list[str]:
    """Skill folders and agent or command files whose name differs from their frontmatter."""
    named = [(path, path.parent.name) for folder in NAMED_FOLDERS
             for path in sorted((root / folder).glob("*/SKILL.md"))]
    named += [(path, path.stem) for folder in NAMED_FILES for path in sorted((root / folder).glob("*.md"))]
    return [f"{path.relative_to(root)}: 名字是 {expected}，frontmatter 的 name 是 {actual}"
            for path, expected in named if (actual := _frontmatter_name(path)) != expected]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", type=Path, default=ROOT, help="repository root (default: this checkout)")
    root = parser.parse_args().root
    checks = {"MCP 启动方式四处一致": mcp_launch(root), "不随发版改的文件不内嵌版本号": embedded_version(root),
              "目录名与 frontmatter 一致": frontmatter_names(root)}
    for title, found in checks.items():
        print(f"{'✗' if found else '✓'} {title}")
        for line in found:
            print(f"  {line}")
    return 1 if any(checks.values()) else 0


if __name__ == "__main__":
    sys.exit(main())
