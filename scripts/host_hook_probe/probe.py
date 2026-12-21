"""Probe how CC's http and mcp_tool hook handlers and Codex's mcp_tool handler behave.

Steps for the two windows are in README.md beside this file. Commands (run from the
repository root with PYTHONPATH=src; ROOT is a new folder of your choice):

  probe.py serve  --root ROOT [--port N] [--slow-seconds S]   recorder, until Ctrl-C
  probe.py setup cc    --root ROOT                            CC project folder
  probe.py setup codex --root ROOT [--model M] [--bump] [--force]   Codex project folder and home
  probe.py check cc|codex --root ROOT                         verdict per item
  probe.py replay [--root ROOT] [--modes a,b] [--json FILE]   three ways, same payloads

Writes only under ROOT (and, for replay, a temporary folder it removes).
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

# The sibling modules import from this folder, which Python puts first on the path for a script.
from probe_check import check_cc, check_codex, render
from probe_recorder import serve
from probe_replay import MODES, payloads_from_capture, replay, sample_payloads
from probe_replay import render as render_replay
from probe_scaffold import setup_cc, setup_codex

from aiteam.paths import API_HOST


def _port(root: Path) -> int:
    state = root / "recorder.json"
    if not state.is_file():
        sys.exit(f"{state} 不存在：先运行 serve，它把端口写在那里")
    return json.loads(state.read_text())["port"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    serve_args = commands.add_parser("serve")
    serve_args.add_argument("--root", type=Path, required=True)
    serve_args.add_argument("--port", type=int)
    serve_args.add_argument("--slow-seconds", type=float, default=8.0)
    setup_args = commands.add_parser("setup")
    setup_args.add_argument("host", choices=("cc", "codex"))
    setup_args.add_argument("--root", type=Path, required=True)
    setup_args.add_argument("--model", help="Codex: the model to talk to (default: Codex's own default)")
    setup_args.add_argument("--bump", action="store_true", help="Codex: change one hook to see re-review")
    setup_args.add_argument("--force", action="store_true", help="Codex: rewrite config.toml (drops its trust)")
    check_args = commands.add_parser("check")
    check_args.add_argument("host", choices=("cc", "codex"))
    check_args.add_argument("--root", type=Path, required=True)
    replay_args = commands.add_parser("replay")
    replay_args.add_argument("--root", type=Path, help="replay what a window recorded (default: built-in samples)")
    replay_args.add_argument("--modes", default=",".join(MODES))
    replay_args.add_argument("--json", type=Path)
    args = parser.parse_args(argv)

    root = args.root.resolve() if getattr(args, "root", None) else None
    if args.command == "serve":
        root.mkdir(parents=True, exist_ok=True)
        serve(root, args.port, API_HOST, args.slow_seconds)
    elif args.command == "setup" and args.host == "cc":
        print(f"CC 项目目录: {setup_cc(root, _port(root))}")
    elif args.command == "setup":
        project, home = setup_codex(root, _port(root), model=args.model, bump=args.bump, force=args.force)
        print(f"Codex 项目目录: {project}\nCODEX_HOME: {home}")
    elif args.command == "check":
        print(render(check_cc(root) if args.host == "cc" else check_codex(root)))
    else:
        payloads = payloads_from_capture(root) if root else sample_payloads()
        results = replay(payloads, tuple(args.modes.split(",")))
        print(render_replay(results))
        if args.json:
            args.json.write_text(json.dumps(
                [{"host": p.host, "event": p.event, "outcomes": [asdict(o) for o in outcomes]}
                 for p, outcomes in results], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
