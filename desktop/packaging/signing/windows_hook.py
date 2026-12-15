"""Tauri's per-file Authenticode callback, also used by NSIS !uninstfinalize."""

import os
import sys
from pathlib import Path

from ..payload import PackagingError
from .windows import nsis_hook


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit("Windows signing callback requires one path")
    try:
        nsis_hook(Path(sys.argv[1]), dict(os.environ))
    except PackagingError as error:
        sys.exit(str(error))
    except OSError:
        sys.exit("Windows signing callback could not prepare its file")


if __name__ == "__main__":
    main()
