#!/usr/bin/env python3
"""Receive the probe's fixed command and answer a liveness challenge."""

import json
import os
import select
import sys
from uuid import UUID


def main() -> int:
    if len(sys.argv) != 3 or sys.argv[1] != "open-session":
        return 2
    launch_id = sys.argv[2]
    try:
        canonical = str(UUID(launch_id))
    except ValueError:
        return 2
    if canonical != launch_id:
        return 2

    print(
        json.dumps(
            {
                "phase": "ready",
                "argv": sys.argv[1:],
                "pid": os.getpid(),
                "session": os.getsid(0),
                "tty": sys.stdin.isatty(),
                "probe_identity_inherited": "AITEAM_B0_TEST_IDENTITY" in os.environ,
            }
        ),
        flush=True,
    )
    ready, _, _ = select.select([sys.stdin], [], [], 30)
    if not ready or sys.stdin.readline() != "ping\n":
        return 3
    print(json.dumps({"phase": "pong", "launch_id": launch_id}), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
