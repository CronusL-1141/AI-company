#!/usr/bin/env python3
"""Check the CLI contract without invoking a service or executing a task.

Default to the source checkout. Use --installed with an isolated packaged
interpreter to inspect its own Typer commands and wheel entry points.
"""

from __future__ import annotations

import argparse
import json
import sys
import tomllib
from importlib.metadata import distribution
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Additions are expected. Removing or renaming any existing route needs a
# migration decision, including commands that do not have REST equivalents.
LEGACY = {
    "init": (),
    "team": ("create", "list", "show", "delete", "set-mode"),
    "agent": ("create", "list", "remove"),
    "agents": ("compose",),
    "task": ("run", "list", "status"),
    "status": (),
    "up": (),
    "pricing": ("catalog", "validate", "quote", "supplement"),
    "account-usage": ("export",),
    "codex-exec": ("run", "replay"),
    "attribution": ("repair",),
    "usage": ("backfill",),
    "paths": (),
}
DESKTOP = {
    "desktop": ("open", "browser", "status", "doctor", "setup", "switch", "repair", "update", "rollback", "uninstall"),
    "adapter": ("status", "connect", "disconnect", "forget"),
    "service": ("status", "start", "stop", "restart"),
    "service resident": ("status", "on", "off"),
    "launch": (),
    "mcp": (),
}
OPTIONS = {
    "desktop status": ("--json",),
    "desktop doctor": ("--json",),
    "desktop setup": ("--application", "--resident", "--no-resident", "--data-dir", "--dry-run"),
    "desktop switch": ("--to", "--root", "--python", "--dry-run"),
    "desktop update": ("--payload", "--finish", "--dry-run"),
    "desktop repair": ("--dry-run",),
    "desktop rollback": ("--dry-run",),
    "desktop uninstall": ("--dry-run",),
    "adapter status": ("--host", "--root", "--json"),
    "adapter connect": ("--host", "--root", "--hooks-only", "--dry-run"),
    "adapter disconnect": ("--host", "--root", "--dry-run", "--no-restore-source"),
    "adapter forget": ("--host", "--root", "--dry-run"),
    "service status": ("--json",),
    "service resident status": ("--json",),
    "launch": ("--prompt", "--manual", "--where"),
    "paths": ("--locate", "--api"),
    "up": ("--host", "--api-port", "--allow-host", "--no-dashboard", "--reload"),
    "codex-exec run": ("--project-id", "--task-id", "--spool-db", "--api-url", "--executable"),
    "codex-exec replay": ("--spool-db", "--api-url", "--limit"),
}
ENTRY_POINTS = {"aiteam": "aiteam.cli.app:app", "ai-team-os-serve": "aiteam.mcp.entry:main"}


def project_scripts() -> dict[str, str]:
    with (ROOT / "pyproject.toml").open("rb") as file:
        return tomllib.load(file)["project"]["scripts"]


def inventory(root) -> dict[str, list[str]]:
    """Return options for every public path, including groups with callbacks."""
    paths = {}

    def visit(command, prefix: str) -> None:
        for name, child in getattr(command, "commands", {}).items():
            if child.hidden:
                continue
            path = f"{prefix} {name}".strip()
            paths[path] = sorted(
                option for parameter in child.params if not getattr(parameter, "hidden", False)
                for option in (*parameter.opts, *parameter.secondary_opts) if option.startswith("-")
            )
            visit(child, path)

    visit(root, "")
    return paths


def check(commands: dict[str, list[str]], scripts: dict[str, str]) -> list[str]:
    failures = []
    for name, target in ENTRY_POINTS.items():
        if scripts.get(name) != target:
            failures.append(f"missing entry point: {name}")
    for parent, children in (LEGACY | DESKTOP).items():
        for name in (parent, *(f"{parent} {child}" for child in children)):
            if name not in commands:
                failures.append(f"missing command: {name}")
                continue
            for option in OPTIONS.get(name, ()):
                if option not in commands[name]:
                    failures.append(f"missing option: {name} {option}")
    return failures


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--installed", action="store_true")
    if parser.parse_args().installed:
        if not sys.flags.isolated:
            parser.error("Run --installed with the packaged interpreter in isolated mode (-I)")
        entries = distribution("ai-team-os").entry_points.select(group="console_scripts")
        scripts = {entry.name: entry.value for entry in entries}
    else:
        sys.path.insert(0, str(ROOT / "src"))
        scripts = project_scripts()

    from typer.main import get_command

    import aiteam
    from aiteam.cli.app import app

    commands = inventory(get_command(app))
    failures = check(commands, scripts)
    print(json.dumps({
        "application": aiteam.__file__, "version": aiteam.__version__,
        "entry_points": scripts, "commands": commands,
        "legacy_top_level": len(LEGACY), "actual_top_level": sum(" " not in name for name in commands),
        "failures": failures,
    }, ensure_ascii=False, indent=2))
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
