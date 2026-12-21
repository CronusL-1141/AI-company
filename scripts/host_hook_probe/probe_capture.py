"""A command hook that writes what the host gave it, byte for byte, and answers nothing.

Usage (written into the probe registrations): python3 probe_capture.py <log> <channel> [<event>]

One JSON line per run in <log>: the stdin text and its parse, argv, the proxy
variables (credentials masked) and the probe's own variables. Exits 0 with no
output, so it never changes what the host does.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from probe_wire import PROXY_VARS, append_jsonl, mask_proxy, parse_json, stamp

# The probe's own launch variables, read back to tell launches apart.
PROBE_VARS = ("PROBE_TAG", "CLAUDE_PROJECT_DIR")


def main() -> None:
    log, channel = Path(sys.argv[1]), sys.argv[2]
    raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
    env = {name: mask_proxy(name, os.environ[name]) for name in PROXY_VARS if name in os.environ}
    env.update({name: os.environ[name] for name in PROBE_VARS if name in os.environ})
    append_jsonl(log, {
        **stamp(), "channel": channel, "argv": sys.argv[3:], "pid": os.getpid(), "ppid": os.getppid(),
        "cwd": os.getcwd(), "env": env, "stdin_raw": raw, "stdin": parse_json(raw),
    })


if __name__ == "__main__":
    main()
