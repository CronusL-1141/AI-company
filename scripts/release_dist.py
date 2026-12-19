#!/usr/bin/env python3
"""Rebuild the Dashboard and replace the plugin's copy with it (release step "双份 dist").

    python3 scripts/release_dist.py [--root DIR] [--npm NPM]

Three steps in a fixed order, then I3:
  1. build from source (``npm --prefix dashboard run build``). I3 compares the two copies
     only with each other: it cannot tell which is newer, nor that both are equally old,
     so copying without rebuilding can overwrite a newer build with an older one (0914).
  2. delete plugin/dashboard-dist. ``cp -R`` into an existing folder nests a ``dist/``
     inside it, and bundle names carry a hash, so old bundles would stay and ship.
  3. copy dashboard/dist to plugin/dashboard-dist.
Then ``scripts/check_dashboard_dist.py`` must report one build.

Exit: 0 rebuilt and I3 green; 1 a step failed or I3 is not green (the step is named).
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE, COPY = Path("dashboard/dist"), Path("plugin/dashboard-dist")


def rebuild(root: Path, npm: str) -> str | None:
    """Run the three steps and I3; the failure, or None."""
    build = subprocess.run([npm, "--prefix", str(root / "dashboard"), "run", "build"], cwd=root, check=False)
    if build.returncode != 0:
        return f"构建失败（npm run build 退出码 {build.returncode}），plugin/dashboard-dist 未动"
    if not (root / SOURCE / "index.html").is_file():
        return f"构建没有产出 {SOURCE}/index.html，plugin/dashboard-dist 未动"
    if (root / COPY).exists():
        shutil.rmtree(root / COPY)
    shutil.copytree(root / SOURCE, root / COPY)
    check = subprocess.run([sys.executable, str(root / "scripts" / "check_dashboard_dist.py"), "--root", str(root)],
                           capture_output=True, text=True, encoding="utf-8", check=False)
    print(check.stdout.strip())
    return None if check.returncode == 0 else f"I3 没有通过（退出码 {check.returncode}）"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", type=Path, default=ROOT, help="repository root (default: this checkout)")
    parser.add_argument("--npm", default="npm", help="npm executable (default: npm on PATH)")
    args = parser.parse_args()
    failure = rebuild(args.root.resolve(), args.npm)
    if failure:
        print(f"✗ {failure}")
        return 1
    print(f"✓ 已从源码重建，{COPY} 换成本次构建")
    return 0


if __name__ == "__main__":
    sys.exit(main())
