#!/usr/bin/env python3
"""Install and update the Codex adapter into a throwaway Codex home and data folder, then reconcile.

    python3 scripts/check_codex_isolated_install.py [--work DIR]

The strict reconciliation of the Codex install surface (scripts/check_codex_installed_hooks.py)
needs an installed adapter; installing into the real Codex home would change the machine,
so the release installs into a throwaway one. The data folder has to be isolated as well:
``update`` records the install in the data folder's installs.json, and an inherited
``AITEAM_DATA_DIR`` wins over ``HOME`` (v1.18.1 left a record pointing at a temporary folder
in the real one). Both steps are previewed first (``--dry-run``); the install preview must
name the throwaway data folder and every installs.json entry of the update preview must lie
below it, otherwise the check stops before writing anything. The first install is given a
free local address (written into the configuration, never connected to).

Steps: install preview, install, update preview, update, reconcile. Exit: 0 all passed;
1 a step failed or a preview pointed outside the throwaway folders (the step is named);
2 Codex is not installed on this machine (the Codex surface is unverified, not passed).
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent



def _load(name: str, relative: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


core = _load("_isolated_hook_core", "src/aiteam/hooks/hook_core.py")
free_port = _load("_isolated_lifecycle", "scripts/check_install_lifecycle.py").free_port  # never port 8000


def steps(work: Path) -> list[tuple[str, list[str]]]:
    home, api = str(work / "codex"), core.api_url_for(free_port())
    adapter = str(ROOT / "scripts" / "codex_adapter.py")
    return [("install preview", [adapter, "install", "--codex-home", home, "--api-url", api, "--dry-run"]),
            ("install", [adapter, "install", "--codex-home", home, "--api-url", api]),
            ("update preview", [adapter, "update", "--codex-home", home, "--dry-run"]),
            ("update", [adapter, "update", "--codex-home", home]),
            ("reconcile", [str(ROOT / "scripts" / "check_codex_installed_hooks.py"), "--codex-home", home])]


def outside(step: str, output: str, data: Path) -> list[str]:
    """Preview lines that would write outside the throwaway data folder (empty when the preview is safe)."""
    lines = output.splitlines()
    if step == "install preview" and f"data dir {data}" not in lines:
        return [f"the install preview does not name data dir {data}"]
    if step == "update preview":
        stray = [line for line in lines if line.startswith("append ") and not line.startswith(f"append {data}/")]
        return stray or ([] if any(line.startswith(f"append {data}/") for line in lines)
                         else [f"the update preview records no install below {data}"])
    return []


def run(work: Path) -> tuple[int, list[str]]:
    data = work / "data"
    (work / "codex").mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("AITEAM_")}
    env.update(AITEAM_DATA_DIR=str(data), PYTHONPATH=str(ROOT / "src"))
    report = []
    for step, argv in steps(work):
        result = subprocess.run([sys.executable, *argv], capture_output=True, text=True, encoding="utf-8",
                                errors="replace", env=env, stdin=subprocess.DEVNULL, check=False)
        if result.returncode != 0:
            said = (result.stdout + result.stderr).splitlines()[-8:]
            return 1, [*report, f"✗ {step}: exit {result.returncode}", *said]
        stray = outside(step, result.stdout, data)
        if stray:
            return 1, [*report, f"✗ {step}: writes outside the throwaway folder, stopped", *stray]
        report.append(f"✓ {step}")
    return 0, report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--work", type=Path, help="throwaway folder (default: a new temporary one, removed after)")
    args = parser.parse_args()
    if shutil.which("codex") is None:
        print("? Codex is not installed here: the Codex install surface is unverified")
        return 2
    work = args.work.resolve() if args.work else Path(tempfile.mkdtemp(prefix="codex-isolated-"))
    try:
        code, report = run(work)
    finally:
        if not args.work:
            shutil.rmtree(work, ignore_errors=True)
    print("\n".join(report))
    return code


if __name__ == "__main__":
    sys.exit(main())
