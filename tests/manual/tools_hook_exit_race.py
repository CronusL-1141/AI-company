"""Stress a hook's process exit: run the real hook file many times at once, count crashes.

A hook ends with a daemon thread just set free (as the watchdog was that
workflow_reminder had up to v1.19.0) or still blocked in I/O (a worker past its
deadline). On CPython 3.12 such a thread can re-take the GIL while Py_FinalizeEx
is deleting thread states; it then reads its own freed state and the process dies
of SIGSEGV after the hook has answered (macOS: "Python quit unexpectedly").
The window is a few instructions wide: this runs `--runs` hook processes,
`--jobs` at a time, and reports how many died of a signal. A rate of 0 says
little on its own: on a 12-core machine 66,000 runs of workflow_reminder before
the fix, 36 to 48 at once, gave none, while a bare script of the same shape (daemon
threads set free just before the end) died about once in 15,000 runs with 48 at
once and not in 5,000 with 12. Keep a round short (a few thousand runs): 48 at
once for minutes starves every other hook on the machine. What every run shows is the
precondition, a thread alive when the teardown starts; the unit tests pin that
(tests/unit/hooks/test_hook_process_exit.py).

A hook process does not inherit this one's environment: it gets PATH and a
sandbox under a temp directory (HOME, temp, cwd, and each folder variable the
hooks read: data, state, config, Claude config, Codex home), and an API address
nothing listens on. A variable the hooks read that is not set falls back to a
default under HOME, so nothing touches the real data, audit or config folders or
the running API. A run that ends with a status outside --expect (default 0), or
runs past 30 s, did not measure anything: it voids the round (exit 2). A crash is
trapped in the child (the fatal signals' handler is libc's _exit, installed by a
usercustomize module), so it exits with the signal number as its status instead
of dumping a crash report and putting a dialog in front of the user; --no-trap
leaves the signals alone.

    python3 tests/manual/tools_hook_exit_race.py --runs 3000 --jobs 12
    python3 tests/manual/tools_hook_exit_race.py --event SessionStart --hook plugin/hooks/session_bootstrap.py

Not a pytest module (tools_ prefix): it is a measurement, minutes long, and its
verdict is a rate. Run it through testlock with --site local (it needs this
machine's interpreter).
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_HOOK = ROOT / "plugin" / "hooks" / "channel_unread.py"

# The fatal signals' handler becomes libc's _exit: the process ends with the signal number as its status.
_TRAP = """\
import ctypes
_libc = ctypes.CDLL(None)
_libc.signal.restype = ctypes.c_void_p
_libc.signal.argtypes = [ctypes.c_int, ctypes.c_void_p]
for _signum in (4, 6, 8, 10, 11):  # SIGILL, SIGABRT, SIGFPE, SIGBUS, SIGSEGV
    _libc.signal(_signum, ctypes.cast(_libc._exit, ctypes.c_void_p).value)
"""
_FATAL = {int(s): s.name for s in (signal.SIGILL, signal.SIGABRT, signal.SIGFPE, signal.SIGBUS, signal.SIGSEGV)}

# The call in the crash report's session: a read-only Bash line, which no guard judges and no reminder answers.
_PAYLOAD = {
    "tool_name": "Bash",
    "tool_input": {"command": "sed -n 148,162p src/terms.ts; grep -n sameValue -A 3 src/places.ts",
                   "description": "Read two files"},
    "session_id": "exit-race",
}


def _sandbox(base: Path, trap: bool) -> tuple[dict, Path]:
    """A hook process's environment, built from nothing (nothing inherited but PATH), and its cwd."""
    home, cwd, tmp, trap_dir = base / "home", base / "cwd", base / "tmp", base / "trap"
    folders = {  # every folder variable the hooks read, and the XDG ones a library may
        "AITEAM_DATA_DIR": home / ".aiteam",
        "CLAUDE_CONFIG_DIR": home / ".claude",
        "CODEX_HOME": home / ".codex",
        "XDG_STATE_HOME": home / ".local" / "state",
        "XDG_DATA_HOME": home / ".local" / "share",
        "XDG_CONFIG_HOME": home / ".config",
        "XDG_CACHE_HOME": home / ".cache",
    }
    for folder in (*folders.values(), cwd, tmp, trap_dir):
        folder.mkdir(parents=True, exist_ok=True)
    env = {"PATH": os.environ.get("PATH", os.defpath),  # git, which the guards run
           "HOME": str(home), "TMPDIR": str(tmp),
           "PYTHONDONTWRITEBYTECODE": "1",  # no __pycache__ beside the hook under test
           "AITEAM_API_URL": "http://127.0.0.1:9",  # the discard port: refused at once
           **{name: str(folder) for name, folder in folders.items()}}
    if trap:
        (trap_dir / "usercustomize.py").write_text(_TRAP, encoding="utf-8")
        env["PYTHONPATH"] = str(trap_dir)
    return env, cwd


def _run_once(python: str, hook: Path, event: str, body: bytes, env: dict, cwd: Path,
              trap: bool) -> tuple[str, str]:
    """(outcome: the fatal signal's name, "exit N" or "timeout"; the last line the run wrote to stderr)."""
    try:
        proc = subprocess.run([python, str(hook), event], input=body, capture_output=True, cwd=cwd, env=env,
                              timeout=30)
    except subprocess.TimeoutExpired:
        return "timeout", ""
    code, said = proc.returncode, proc.stderr.decode("utf-8", "replace").strip().splitlines()[-1:]
    if code < 0:
        return _FATAL.get(-code, f"signal {-code}"), "".join(said)
    if trap and code in _FATAL:
        return _FATAL[code], "".join(said)
    return f"exit {code}", "".join(said)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--hook", type=Path, default=DEFAULT_HOOK,
                        help="the hook file to run (a relative path is from this command's cwd)")
    parser.add_argument("--event", default="UserPromptSubmit", help="hook_event_name in the payload and argv[1]")
    parser.add_argument("--runs", type=int, default=2000, help="hook processes in total")
    parser.add_argument("--jobs", type=int, default=os.cpu_count() or 4,
                        help="processes at once; more than the cores makes the scheduler preempt, and slows "
                             "every other hook on the machine")
    parser.add_argument("--expect", type=int, nargs="+", default=[0],
                        help="the exit statuses of a run that answered; any other voids the round")
    parser.add_argument("--python", default=sys.executable, help="the interpreter Claude Code would start")
    parser.add_argument("--no-trap", dest="trap", action="store_false",
                        help="let a crash be a crash (macOS then writes a report and may show a dialog)")
    args = parser.parse_args(argv)
    hook = args.hook.expanduser().resolve()  # here, not in the sandbox cwd the runs start in
    if not hook.is_file():
        parser.error(f"--hook: no file at {hook}")

    body = json.dumps(dict(_PAYLOAD, hook_event_name=args.event)).encode()
    outcomes: collections.Counter[str] = collections.Counter()
    said: dict[str, str] = {}  # the first stderr line of a void run, per outcome
    expected = {f"exit {code}" for code in args.expect}
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="hook-exit-race-") as base:
        sandboxes = [_sandbox(Path(base) / f"w{n}", args.trap) for n in range(args.jobs)]
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            jobs = [pool.submit(_run_once, args.python, hook, args.event, body, *sandboxes[n % args.jobs],
                                args.trap) for n in range(args.runs)]
            for job in jobs:
                outcome, line = job.result()
                outcomes[outcome] += 1
                if outcome not in expected and outcome.startswith(("exit", "timeout")):
                    said.setdefault(outcome, line)
    took = time.monotonic() - started
    crashes = sum(count for outcome, count in outcomes.items() if not outcome.startswith(("exit", "timeout")))
    void = sum(outcomes[outcome] for outcome in said)
    valid = args.runs - void
    print(json.dumps({"hook": str(hook), "event": args.event, "runs": args.runs, "jobs": args.jobs,
                      "outcomes": dict(outcomes), "crashes": crashes, "crash_rate": crashes / valid if valid else None,
                      "void_runs": void, "void_said": said, "seconds": round(took, 1)}, ensure_ascii=False))
    if void:
        print(f"{void} of {args.runs} runs ended outside --expect {args.expect}: the round measured nothing",
              file=sys.stderr)
    return 2 if void else 1 if crashes else 0  # a round with void runs measured nothing, crashes included


if __name__ == "__main__":
    sys.exit(main())
