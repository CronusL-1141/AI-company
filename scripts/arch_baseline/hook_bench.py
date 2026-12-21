"""Appendix C / table 1.3: what one hook process costs, measured in isolation.

A temporary HOME, data folder and state folder (the Claude Code config folder and
the Codex home take their defaults under that HOME, so nothing here names them);
a copy of this tree's ``src/aiteam/hooks``; a stand-in HTTP server on a random
loopback port that answers every request with ``{}`` and stores nothing. Each case
runs once to warm up, then N times; wall time by perf_counter, CPU by the
RUSAGE_CHILDREN difference. Never touches the real API or the real folders; the
temporary tree and the stand-in are removed at the end.

Spawns a few hundred short processes: run it through testlock,
``testlock run --site local -- python3 scripts/arch_baseline hookbench``.
"""

from __future__ import annotations

import json
import os
import resource
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from aiteam.paths import API_HOST, api_url_for
from arch_baseline.common import REPO_ROOT, md_table, median, quantile

NAME = "hookbench"
TITLE = "1.3 单个 hook 进程的开销（附录 C）"
HEAVY = True

SESSION_ID = "11111111-2222-4333-8444-555555555555"


@dataclass(frozen=True)
class Case:
    key: str  # what other sections look the measurement up by
    label: str
    argv: tuple[str, ...]  # after the interpreter; "{hooks}" is the copied hook folder
    payload: str = ""  # a key of payloads(), sent on stdin
    api: str = "stand-in"  # "stand-in" or "closed"


CASES = (
    Case("python", "`python -c pass`", ("-c", "pass")),
    Case("python_s", "`python -S -c pass`", ("-S", "-c", "pass")),
    Case("python_imports", '`python -I -c "import json, urllib.request"`', ("-I", "-c", "import json, urllib.request")),
    Case("send_event_pre", "send_event PreToolUse", ("{hooks}/send_event.py", "PreToolUse"), "pre"),
    Case("send_event_post", "send_event PostToolUse（4 KB 输出）", ("{hooks}/send_event.py", "PostToolUse"), "post"),
    Case("send_event_stop", "send_event Stop", ("{hooks}/send_event.py", "Stop"), "stop"),
    Case(
        "send_event_closed",
        "send_event PreToolUse，API 端口不通",
        ("{hooks}/send_event.py", "PreToolUse"),
        "pre",
        "closed",
    ),
    Case(
        "workflow_reminder",
        "workflow_reminder PreToolUse(Bash `ls`)",
        ("{hooks}/workflow_reminder.py", "PreToolUse"),
        "pre",
    ),
    Case("watermark_post", "agent_watermark post-tool", ("{hooks}/agent_watermark.py", "post-tool"), "post"),
    Case("context_tracker", "context_tracker UPS（200 行 transcript）", ("{hooks}/context_tracker.py",), "ups"),
    Case("channel_unread", "channel_unread UPS", ("{hooks}/channel_unread.py", "leader-cc"), "ups"),
    Case("watermark_prompt", "agent_watermark user-prompt", ("{hooks}/agent_watermark.py", "user-prompt"), "ups"),
)


def payloads(root: Path) -> dict[str, str]:
    """The stdin payloads of appendix C, with a 200-line transcript under ``root``."""
    transcript = root / "transcript.jsonl"
    lines = [
        json.dumps(
            {
                "type": "user",
                "message": {"role": "user", "content": f"line {i}"},
                "uuid": f"u{i}",
                "timestamp": "2026-01-01T00:00:00Z",
            }
        )
        for i in range(200)
    ]
    transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")
    base = {"session_id": SESSION_ID, "transcript_path": str(transcript), "cwd": str(root)}
    pre = {
        **base,
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "ls -la /tmp"},
        "tool_use_id": "toolu_bench",
    }
    post = {**pre, "hook_event_name": "PostToolUse", "tool_response": {"stdout": "x" * 4000}}
    stop = {**base, "hook_event_name": "Stop", "stop_hook_active": False}
    ups = {**base, "hook_event_name": "UserPromptSubmit", "prompt": "please run the tests"}
    return {name: json.dumps(value) for name, value in (("pre", pre), ("post", post), ("stop", stop), ("ups", ups))}


class StandIn:
    """A loopback HTTP server that answers anything with ``{}`` and counts requests."""

    def __init__(self) -> None:
        owner = self
        self.requests = 0

        class Handler(BaseHTTPRequestHandler):
            def _answer(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                owner.requests += 1
                body = b"{}"
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802 - the name http.server dispatches to
                self._answer()

            def do_POST(self) -> None:  # noqa: N802
                self._answer()

            def do_PUT(self) -> None:  # noqa: N802
                self._answer()

            def log_message(self, *args) -> None:
                pass

        self.server = ThreadingHTTPServer((API_HOST, 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> StandIn:
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def closed_port() -> int:
    """A loopback port nothing listens on (bound, then released)."""
    with socket.socket() as sock:
        sock.bind((API_HOST, 0))
        return sock.getsockname()[1]


def environment(root: Path, api_url: str) -> dict[str, str]:
    """A child environment built from nothing: temporary HOME, data and state folders, the stand-in's URL."""
    folders = {name: root / name for name in ("home", "data", "state")}
    for folder in folders.values():
        folder.mkdir(exist_ok=True)
    return {
        "HOME": str(folders["home"]),
        "AITEAM_DATA_DIR": str(folders["data"]),
        "XDG_STATE_HOME": str(folders["state"]),
        "AITEAM_API_URL": api_url,
        "PATH": "/usr/bin:/bin",
    }


def _children_cpu() -> float:
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return usage.ru_utime + usage.ru_stime


def measure(argv: list[str], stdin: str, env: dict[str, str], runs: int, counter: StandIn) -> dict:
    """Warm up once, then ``runs`` timed runs; wall and CPU in ms, HTTP requests of the last run."""
    walls, cpus = [], []
    requests = 0
    for index in range(runs + 1):
        counter.requests = 0
        cpu0, wall0 = _children_cpu(), time.perf_counter()
        subprocess.run(argv, input=stdin, text=True, env=env, capture_output=True, timeout=60)
        wall, cpu = time.perf_counter() - wall0, _children_cpu() - cpu0
        requests = counter.requests
        if index:
            walls.append(wall * 1000)
            cpus.append(cpu * 1000)
    return {
        "wall_p50": median(walls),
        "wall_p90": quantile(walls, 0.9),
        "cpu_p50": median(cpus),
        "http": requests,
        "runs": runs,
    }


def collect(args, window) -> dict:
    python = args.python or sys.executable
    root = Path(tempfile.mkdtemp(prefix="arch-baseline-hookbench-"))
    try:
        hooks = root / "hooks"
        shutil.copytree(REPO_ROOT / "src" / "aiteam" / "hooks", hooks, ignore=shutil.ignore_patterns("__pycache__"))
        stdin_of = payloads(root)
        rows = []
        with StandIn() as stand_in:
            urls = {"stand-in": api_url_for(stand_in.port), "closed": api_url_for(closed_port())}
            for case in CASES:
                env = environment(root, urls[case.api])
                argv = [python, *(part.replace("{hooks}", str(hooks)) for part in case.argv)]
                result = measure(argv, stdin_of.get(case.payload, ""), env, args.runs, stand_in)
                if case.api == "closed":
                    result["http"] = None
                rows.append({"key": case.key, "case": case.label, **result})
        load = _load()
        return {"python": python, "runs": args.runs, "load": load, "cases": rows}
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _load() -> list[float] | None:
    try:
        return [round(value, 2) for value in os.getloadavg()]
    except OSError:
        return None


def render(result: dict) -> str:
    def ms(value):
        return "—" if value is None else f"{value:.0f}"

    rows = [
        [c["case"], ms(c["wall_p50"]), ms(c["wall_p90"]), ms(c["cpu_p50"]), "—" if c["http"] is None else c["http"]]
        for c in result["cases"]
    ]
    head = (
        f"解释器 `{Path(result['python']).name}`，每例热身 1 次再跑 {result['runs']} 次；结束时 load {result['load']}"
    )
    return head + "\n\n" + md_table(["case", "墙钟中位", "p90", "CPU 中位", "HTTP 次数"], rows)


def add_arguments(parser) -> None:
    parser.add_argument("--runs", type=int, default=15, help="每例计时的次数（不含热身）")
    parser.add_argument("--python", default="", help="被测解释器，默认当前 python")
