"""Run a read-only Codex review with the brief fed on standard input, and see it start.

Fixes the one form that works:

    codex exec -s read-only -C <tree> -o <conclusion> - < <brief>

Given as an argument, a brief leaves codex waiting for more input on a standard input
that never closes ("Reading additional input from stdin"): it twice sat that way for 40
and 80 minutes before anyone looked. Here the brief is always the standard input, and the
run log must show Codex's version header ("OpenAI Codex v...") within --start-timeout
seconds, or the run is stopped and reported. The service tier and model come from the
user's Codex configuration; nothing here overrides them.

Usage:
    python3 scripts/codex_review.py --tree <worktree> --brief <brief.md> --out <conclusion.md> \\
        [--log <run.log>] [--start-timeout 120]

Runs until Codex ends (start it in the background). Exit status: Codex's own, or 1 when it
did not start or wrote no conclusion; 2 for bad arguments or no ``codex`` on PATH. An
existing conclusion file is refused, so an old one is never read as the new verdict.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

HEADER = re.compile(rb"^OpenAI Codex v\d", re.M)
POLL = 0.1


def command(codex: str, tree: Path, out: Path) -> list[str]:
    return [codex, "exec", "-s", "read-only", "-C", str(tree), "-o", str(out), "-"]


def _tail(log: Path, lines: int = 15) -> str:
    return "\n".join(log.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:])


def _stop(process: subprocess.Popen) -> None:
    if process.poll() is None:
        os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()


def wait_for_header(process: subprocess.Popen, log: Path, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if HEADER.search(log.read_bytes()):
            return True
        if process.poll() is not None:
            return bool(HEADER.search(log.read_bytes()))
        time.sleep(POLL)
    return False


def run(tree: Path, brief: Path, out: Path, log: Path, start_timeout: float) -> int:
    codex = shutil.which("codex")
    if codex is None:
        print("codex is not on PATH", file=sys.stderr)
        return 2
    with brief.open("rb") as stdin, log.open("wb") as sink:
        process = subprocess.Popen(command(codex, tree, out), stdin=stdin, stdout=sink, stderr=subprocess.STDOUT,
                                   start_new_session=True)
    stopped: list[int] = []

    def stop_with_wrapper(signum, frame):
        """Codex goes with this wrapper: SIGTERM to its group, SIGKILL on a second signal."""
        stopped.append(signum)
        try:
            os.killpg(process.pid, signal.SIGTERM if len(stopped) == 1 else signal.SIGKILL)
        except ProcessLookupError:
            pass

    signal.signal(signal.SIGTERM, stop_with_wrapper)
    signal.signal(signal.SIGINT, stop_with_wrapper)
    if not wait_for_header(process, log, start_timeout):
        _stop(process)
        print(f"Codex did not start: no version header in {log} within {start_timeout:g}s. Last lines:\n"
              f"{_tail(log)}", file=sys.stderr)
        return 1
    print(f"Codex started (pid {process.pid}); log {log}; conclusion {out}", flush=True)
    status = process.wait()
    if stopped:
        print(f"stopped by signal {stopped[0]}; Codex stopped with it", file=sys.stderr)
        return 128 + stopped[0]
    if status == 0 and not (out.is_file() and out.stat().st_size):
        print(f"Codex ended without a conclusion in {out}. Last lines of {log}:\n{_tail(log)}", file=sys.stderr)
        return 1
    print(f"Codex ended with status {status}; conclusion {out}", flush=True)
    return status if status >= 0 else 128 - status  # killed by a signal: the shell's convention


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tree", type=Path, required=True, help="worktree Codex reviews, read-only")
    parser.add_argument("--brief", type=Path, required=True, help="review brief, fed on standard input")
    parser.add_argument("--out", type=Path, required=True, help="file Codex writes its last message to")
    parser.add_argument("--log", type=Path, help="run log (default: the conclusion's name with .run.log)")
    parser.add_argument("--start-timeout", type=float, default=120.0,
                        help="seconds to wait for the version header (default 120)")
    args = parser.parse_args(argv[1:])
    log = args.log or args.out.with_suffix(".run.log")
    problems = [message for failed, message in (
        (not args.tree.is_dir(), f"--tree {args.tree} is not a directory"),
        (not (args.brief.is_file() and args.brief.stat().st_size), f"--brief {args.brief} is missing or empty"),
        (args.out.exists(), f"--out {args.out} already exists; give a new name"),
        (not args.out.parent.is_dir(), f"the folder of --out {args.out} does not exist"),
        (not log.parent.is_dir(), f"the folder of the run log {log} does not exist"),
    ) if failed]
    if problems:
        print("\n".join(problems), file=sys.stderr)
        return 2
    return run(args.tree.resolve(), args.brief, args.out.resolve(), log, args.start_timeout)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
