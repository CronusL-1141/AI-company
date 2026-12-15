"""Prepare pinned inputs or assemble a desktop runtime offline."""

import argparse
import subprocess
import sys
import tarfile
from pathlib import Path

from . import BundleError, assemble, prepare
from .assets import TARGETS


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare_parser = commands.add_parser("prepare", help="Download and verify pinned native build assets")
    prepare_parser.add_argument("--target", required=True, choices=TARGETS.values())
    prepare_parser.add_argument("--assets-dir", required=True, type=Path)
    assemble_parser = commands.add_parser("assemble", help="Install from already available local assets")
    assemble_parser.add_argument("--target", required=True, choices=TARGETS.values())
    assemble_parser.add_argument("--build-id", required=True)
    for option in ("cpython-archive", "application-wheel", "wheel-dir", "version-dir"):
        assemble_parser.add_argument("--" + option, required=True, type=Path)
    args = vars(parser.parse_args())
    command = args.pop("command")
    try:
        if command == "prepare":
            archive, wheel_dir = prepare(**args)
            print(archive)
            print(wheel_dir)
        else:
            print(assemble(**args))
    except (BundleError, OSError, subprocess.SubprocessError, tarfile.TarError) as error:
        print(f"desktop bundle: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
