"""Disposable stand-ins for the API, header helper and terminal workload."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path
from urllib.parse import quote

SCRIPT = Path(__file__).resolve()
INSTALL = SCRIPT.parent


def record(name: str, data: dict) -> None:
    target = INSTALL / f"{name}.json"
    scratch = target.with_suffix(f".{os.getpid()}.tmp")
    scratch.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    scratch.replace(target)


def run_api() -> int:
    from probe import launch
    from win32 import desktop_available, start_process

    case = json.loads((INSTALL / "case.json").read_text(encoding="utf-8"))
    wt = Path(case["wt"]) if case["wt"] else None
    attempts = []
    process = None

    def start(argv: list[str], flags: int) -> None:
        nonlocal process
        attempts.append("console" if flags else "wt")
        process = start_process(argv, flags)

    result = launch(INSTALL, wt, interactive=desktop_available(), qualified={"wt", "console"}, start=start)
    record("outcome", {**asdict(result), "attempts": attempts, "pid": os.getpid()})
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if process is not None and process.poll() is not None:
            record("launcher-exit", {"returncode": process.returncode})
            process = None
        time.sleep(0.1)
    return 0


def run_session(launch_id: str, *, manual: bool) -> int:
    from probe import LAUNCH_ID

    if launch_id != LAUNCH_ID:
        raise ValueError("unknown B0 launch id")
    case = json.loads((INSTALL / "case.json").read_text(encoding="utf-8"))
    kind = "manual-payload" if manual else "payload"
    with subprocess.Popen([sys.executable, "-I", "-S", str(SCRIPT), kind, case["prompt"]], cwd=case["project"]) as proc:
        record("opened", {"id": launch_id, "entry_pid": os.getppid(), "payload_pid": proc.pid})
        return proc.wait()


def terminal_streams() -> list[bool]:
    return [stream is not None and stream.isatty() for stream in (sys.stdin, sys.stdout, sys.stderr)]


def run_payload(arguments: list[str], *, manual: bool) -> int:
    print("B0 stdout", flush=True)
    print("B0 stderr", file=sys.stderr, flush=True)
    record("payload", {"cwd": os.getcwd(), "argv": arguments, "tty": terminal_streams()})
    deadline = time.monotonic() + 45
    while not (INSTALL / "release").exists():
        if time.monotonic() >= deadline:
            raise TimeoutError("B0 release marker expired")
        time.sleep(0.05)
    line = sys.stdin.readline().rstrip("\r\n") if manual else None
    if not manual:
        print("B0 stdout after release", flush=True)
        print("B0 stderr after release", file=sys.stderr, flush=True)
    record("finished", {"pid": os.getpid(), "stdin": line, "tty": terminal_streams()})
    return 0


def main(argv: list[str]) -> int:
    # Isolated Python ignores PYTHONPATH. Resolve only the probe's copied siblings.
    sys.path.insert(0, str(INSTALL))
    match argv:
        case ["headers"]:
            print(json.dumps({"X-Aiteam-Project-Dir": quote(os.getcwd(), safe="/:.-_\\")}))
        case ["api"]:
            return run_api()
        case ["open-session" | "manual-session" as mode, launch_id]:
            return run_session(launch_id, manual=mode == "manual-session")
        case ["payload" | "manual-payload" as mode, *arguments]:
            return run_payload(arguments, manual=mode == "manual-payload")
        case _:
            raise ValueError("unknown Windows probe fixture arguments")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except (OSError, ValueError, KeyError) as error:
        print(f"B0 fixture: {error}", file=sys.stderr)
        raise SystemExit(2) from error
