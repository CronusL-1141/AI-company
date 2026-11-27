#!/usr/bin/env python3
"""Backfill the time-bucketed usage ledger: preview by default, ``--apply`` writes.

The same command as ``aiteam usage backfill`` (aiteam.cli.commands.usage_cmd; logic in
aiteam.services.usage_backfill), runnable from a source checkout without the package
on PATH. Options and exit codes are the command's.

    python3 scripts/backfill_usage_buckets.py            # preview, database opened read-only
    python3 scripts/backfill_usage_buckets.py --apply    # write (repeatable: a second run changes nothing)
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from aiteam.cli.commands.usage_cmd import app  # noqa: E402

if __name__ == "__main__":
    app(["backfill", *sys.argv[1:]], prog_name="backfill_usage_buckets.py")
