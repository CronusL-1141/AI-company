"""Select a verified package for a separate, clean system installer job."""

import argparse
import os
from pathlib import Path

from aiteam import __version__
from aiteam.desktop.downloads import INSTALLERS

from .manifest import Build, checked_target, dashboard_digest


def select(directory: Path, key: str, build: Build) -> Path:
    spec = next((item for item in INSTALLERS if item.key == key), None)
    if not spec:
        raise ValueError("Unknown desktop package")
    verified = checked_target(directory, spec.target, build)
    return next(path for path, entry in verified if entry["key"] == key)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("--signing", choices=("none", "release"), required=True)
    args = parser.parse_args()
    build = Build(__version__, os.environ["GITHUB_SHA"], args.signing, dashboard_digest(Path("plugin/dashboard-dist")))
    package = select(args.input, args.key, build)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as channel:
        print("filename=" + package.name, file=channel)
        print("version=" + build.version, file=channel)


if __name__ == "__main__":
    main()
