"""Audit a final desktop installer offline and emit one JSON report."""

import argparse
import configparser
import json
import plistlib
import subprocess
import sys
import tarfile
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path

from aiteam.desktop.layout import PackageError
from desktop.packaging import TARGETS

from . import verify


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", choices=tuple(TARGETS), required=True)
    parser.add_argument("--build-id", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--installer", type=Path, required=True)
    parser.add_argument("--dashboard", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seven-zip", default="7z", help="Path to the 7-Zip executable for NSIS verification")
    parser.add_argument("--installed-root", type=Path, help="Inspect a previously isolated NSIS installation")
    try:
        result = verify(**vars(parser.parse_args(argv)))
    except (ValueError, OSError, PackageError, plistlib.InvalidFileException, subprocess.SubprocessError,
            tarfile.TarError, configparser.Error) as error:
        print(f"Desktop installer audit failed: {error}", file=sys.stderr)
        return 1
    print(json.dumps(asdict(result), default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
