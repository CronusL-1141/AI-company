#!/usr/bin/env python3
"""Release check: the install lifecycle on a PEP 668 interpreter, in an Ubuntu 24.04 container.

Homebrew Python and the system Python of Debian 12+ / Ubuntu 23.04+ carry the
EXTERNALLY-MANAGED marker, so a plain ``pip install -e .`` is refused there. This runs
scripts/check_install_lifecycle.py (fresh install, update from the previous release by
its own updater, rollback and back) inside a container with that marker: its system
python3, a normal user, no venv. The container is a throwaway machine, so the MCP server
starts the API itself (``--autostart``).

Needs a running Docker daemon (Colima, Docker Desktop, a CI runner). The commit goes into
the container as a git bundle of HEAD and the old release tag, so a detached HEAD (CI)
works the same as a branch; nothing is pushed or published.

    python3 scripts/check_pep668_lifecycle.py                # HEAD against the previous release
    python3 scripts/check_pep668_lifecycle.py --old v1.16.0  # update from another release
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IMAGE = "aiteam-pep668:ubuntu-24.04"
CONTAINER = "aiteam-pep668-lifecycle"
DOCKERFILE = """\
FROM ubuntu:24.04
RUN apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq \\
    python3 python3-pip git ca-certificates >/dev/null && rm -rf /var/lib/apt/lists/*
USER ubuntu
WORKDIR /home/ubuntu
"""


def sh(*args: str, **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(args, check=True, text=True, **kwargs)


def git(*args: str) -> str:
    return sh("git", *args, cwd=ROOT, capture_output=True).stdout.strip()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--old", default=None, help="release to update from (default: the latest tag before HEAD)")
    args = parser.parse_args()
    if shutil.which("docker") is None or subprocess.run(["docker", "info"], capture_output=True).returncode:
        print("FAIL: no running Docker daemon (start Colima or Docker Desktop first)")
        return 2
    old = args.old or git("describe", "--tags", "--abbrev=0", "HEAD^")
    print(f"PEP 668 lifecycle check: HEAD {git('rev-parse', '--short', 'HEAD')}, update from {old}", flush=True)

    with tempfile.TemporaryDirectory() as temporary:
        work = Path(temporary)
        (work / "Dockerfile").write_text(DOCKERFILE)
        sh("docker", "build", "-q", "-t", IMAGE, str(work), capture_output=True)
        (work / "Dockerfile").unlink()
        sh("git", "bundle", "create", str(work / "repo.bundle"), "HEAD", old, cwd=ROOT, capture_output=True)
        shutil.copy2(ROOT / "scripts" / "check_install_lifecycle.py", work / "check_install_lifecycle.py")
        subprocess.run(["docker", "rm", "-f", CONTAINER], capture_output=True)
        sh("docker", "run", "-d", "--name", CONTAINER, IMAGE, "sleep", "infinity", capture_output=True)
        try:
            sh("docker", "cp", f"{work}/.", f"{CONTAINER}:/tmp/work", capture_output=True)
            sh("docker", "exec", "-u", "root", CONTAINER, "chmod", "-R", "a+rX", "/tmp/work")
            return subprocess.run(["docker", "exec", CONTAINER, "python3", "/tmp/work/check_install_lifecycle.py",
                                   "--repo", "/tmp/work/repo.bundle", "--ref", "HEAD", "--old", old,
                                   "--autostart"]).returncode
        finally:
            subprocess.run(["docker", "rm", "-f", CONTAINER], capture_output=True)


if __name__ == "__main__":
    sys.exit(main())
