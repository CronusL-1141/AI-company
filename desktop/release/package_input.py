"""Select a verified package for a separate, clean system installer job."""

import argparse
import os
from pathlib import Path

from aiteam.desktop.downloads import INSTALLERS

from .manifest import Build, checked_target, checkout_version, dashboard_digest


def select(directory: Path, key: str, build: Build) -> Path:
    spec = next((item for item in INSTALLERS if item.key == key), None)
    if not spec:
        raise ValueError("Unknown desktop package")
    checked_target(directory, spec.target, build)
    return directory / spec.filename(build.version)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("--signing", choices=("none", "release"), required=True)
    args = parser.parse_args()
    dashboard = dashboard_digest(Path("plugin/dashboard-dist"))
    build = Build(checkout_version(), os.environ["GITHUB_SHA"], args.signing, dashboard)
    package = select(args.input, args.key, build)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as channel:
        print("filename=" + package.name, file=channel)
        print("version=" + build.version, file=channel)


if __name__ == "__main__":
    main()
