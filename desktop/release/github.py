"""Read-only selection and readback for the existing public tag workflow."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from aiteam import __version__
from aiteam.desktop.downloads import names

from . import evidence


def _get_run(repo: str, run_id: int, revision: str) -> None:
    fields = "headSha,conclusion,event,workflowName"
    result = subprocess.run(["gh", "run", "view", str(run_id), "--repo", repo, "--json", fields],
                            check=True, stdout=subprocess.PIPE, text=True)
    run = json.loads(result.stdout)
    if (not isinstance(run, dict) or run.get("headSha") != revision or run.get("conclusion") != "success"
            or run.get("event") not in ("push", "workflow_dispatch")
            or run.get("workflowName") not in ("AI Team OS CI", "Desktop candidates")):
        raise ValueError("Expected a successful desktop candidate run for the release commit")


def download(*, raw: str, tag: str, revision: str, repo: str, output: Path, readback: bool = False) -> bool:
    """Source-only releases need no desktop state. A matching selection requires all five native results."""
    if not raw.strip():
        return False
    record = json.loads(raw)
    if not isinstance(record, dict) or not record.get("tag"):
        raise ValueError("Missing tag in desktop selection")
    if record["tag"] != tag:
        return False
    run_id = evidence.validate(record, tag)
    if output.exists() or output.is_symlink():
        raise ValueError("The release check requires a clean destination")
    if readback:
        command = ["gh", "release", "download", tag]
        for filename in names(__version__):
            command.extend(["--pattern", filename])
    else:
        _get_run(repo, run_id, revision)
        command = ["gh", "run", "download", str(run_id), "--name", "desktop-candidate"]
    subprocess.run([*command, "--repo", repo, "--dir", str(output)], check=True)
    evidence.verify(output, record, revision=revision, tag=tag)
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--readback", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        revision = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
        selected = download(raw=os.environ.get("AITEAM_DESKTOP_RELEASE", ""), tag=os.environ["TAG"],
                            revision=revision, repo=os.environ["REPO"], output=args.output, readback=args.readback)
    except (ValueError, OSError, KeyError, subprocess.CalledProcessError) as error:
        sys.exit(f"Desktop release verification failed: {error}")
    if not args.readback and (output := os.getenv("GITHUB_OUTPUT")):
        with Path(output).open("a", encoding="utf-8") as channel:
            print("selected=" + str(selected).lower(), file=channel)
    if selected:
        print("Verified all desktop downloads for", revision)
    else:
        print("No desktop release was selected for this tag.")


if __name__ == "__main__":
    main()
