"""Appendix I / question 5 and item 1 of the top ten: what the OS tests cost.

Reads the testlock run history (``testlock history --json`` names the file; the
monthly archives next to it are read when the window reaches back into them) and
this tree's test files for the subprocess criterion. Hundreds of MB of JSON lines:
run it through testlock,
``testlock run --site local -- python3 scripts/arch_baseline tests``.
"""

from __future__ import annotations

import gzip
import json
import re
import subprocess
from collections.abc import Iterable, Iterator
from datetime import datetime
from pathlib import Path

from arch_baseline.common import REPO_ROOT, md_table, median, num, pct

NAME = "tests"
TITLE = "问题 5：测试（附录 I）"
HEAVY = True

PROJECT = "os"
SLOWEST = 20
SUBPROCESS = re.compile(
    r"subprocess\.(run|Popen|check_output|check_call|call)\(|create_subprocess_(exec|shell)"
    r"|api_stand_in\.start|unhurried_hook\(|release_together\(|os\.fork\(|multiprocessing|pexpect"
)
_PREFILTER = (re.compile(rb'"project": ?"os"'), re.compile(rb'"kind": ?"pytest"'))
_CI_LINE = re.compile(r"=+ .*(?:passed|failed).* in ([0-9.]+)s")


def history_files(path: Path, archives: Iterable[str], since: datetime) -> list[Path]:
    """The live history, plus the monthly archives (YYYY-MM.jsonl.gz) from the window's first month on."""
    folder = path.parent / f"{path.stem}.d"
    first = since.strftime("%Y-%m")
    older = [folder / name for name in sorted(archives) if name[:7] >= first and (folder / name).is_file()]
    return older + [path]


def read_runs(files: Iterable[Path], start: float, end: float) -> Iterator[dict]:
    """OS pytest records with a wall time inside [start, end), each run_id once."""
    seen = set()
    for path in files:
        opener = gzip.open if path.suffix == ".gz" else open
        with opener(path, "rb") as handle:
            for line in handle:
                if not all(p.search(line) for p in _PREFILTER):
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if (
                    row.get("project") != PROJECT
                    or row.get("kind") != "pytest"
                    or row.get("wall_s") is None
                    or not (start <= float(row.get("epoch") or 0) < end)
                    or row.get("run_id") in seen
                ):
                    continue
                seen.add(row.get("run_id"))
                yield row


def exit_code(row: dict) -> int | None:
    for value in (row.get("rc"), row.get("pytest_rc"), ((row.get("tests") or {}).get("ledger") or {}).get("rc")):
        if value is not None:
            return int(value)
    return None


def calm_full_runs(runs: list[dict], calm_load: float) -> list[dict]:
    """Passing local full runs that started with load under ``calm_load``, from the latest local day that has any."""
    calm = [
        r
        for r in runs
        if r.get("lane") == "full"
        and r.get("type") == "run"
        and exit_code(r) == 0
        and float(r.get("load") or 0) < calm_load
        and (r.get("units") or {}).get("units")
    ]
    if not calm:
        return []
    last_day = max(str(r.get("ts", ""))[:10] for r in calm)
    return [r for r in calm if str(r.get("ts", ""))[:10] == last_day]


def per_file(runs: list[dict]) -> dict[str, tuple[float, float]]:
    """Per test file, the median (CPU s, wall s) over the runs."""
    samples: dict[str, list[tuple[float, float]]] = {}
    for run in runs:
        for name, pair in (run["units"]["units"] or {}).items():
            samples.setdefault(name, []).append((float(pair[0]), float(pair[1])))
    return {name: (median([c for c, _ in v]), median([w for _, w in v])) for name, v in samples.items()}


def calm_medians(calm: list[dict]) -> dict[str, float]:
    """Medians of the calm full runs' wall, CPU, tests, files, workers and memory."""
    return {
        key: median([r.get(key) or 0 for r in calm])
        for key in ("wall_s", "cpu_s", "tests", "files", "workers_started", "mem_mb")
    }


def directory_of(path: str) -> str:
    """The report's directory bucket: two levels under tests/ ("unit/api", deeper folders included),
    files directly in a first-level folder as "tests/unit 根目录"."""
    parts = Path(path).parts
    inner = parts[1:-1] if parts[:1] == ("tests",) else parts[:-1]
    if len(inner) >= 2:
        return "/".join(inner[:2])
    return f"tests/{inner[0]} 根目录" if inner else "tests 根目录"


def spawning_files(root: Path, names: Iterable[str]) -> set[str]:
    out = set()
    for name in names:
        path = root / name
        if path.is_file() and SUBPROCESS.search(path.read_text(encoding="utf-8", errors="replace")):
            out.add(name)
    return out


def ci_durations(folder: Path | None) -> list[float]:
    if not folder:
        return []
    return [
        float(match.group(1))
        for log in sorted(folder.rglob("*.log"))
        for match in _CI_LINE.finditer(log.read_text(encoding="utf-8", errors="replace"))
    ]


def locate_history(explicit: str) -> tuple[Path, list[str]]:
    """The history file and its archive names: ``explicit`` if given, else what testlock reports."""
    if explicit:
        path = Path(explicit)
        return path, [p.name for p in (path.parent / f"{path.stem}.d").glob("*.jsonl.gz")]
    shown = subprocess.run(["testlock", "history", "--json"], capture_output=True, text=True, timeout=60, check=True)
    info = json.loads(shown.stdout)
    return Path(info["path"]), [a["name"] for a in info.get("archives") or ()]


def collect(args, window) -> dict:
    path, archives = locate_history(args.history)
    files = history_files(path, archives, window.start)
    runs = list(read_runs(files, window.start_epoch, window.end_epoch))
    lanes: dict[str, list[float]] = {}
    for run in runs:
        lanes.setdefault(str(run.get("lane")), []).append(float(run.get("cpu_s") or 0))
    full = [r for r in runs if r.get("lane") == "full"]
    calm = calm_full_runs(runs, args.calm_load)
    files_cost = per_file(calm)
    spawning = spawning_files(REPO_ROOT, files_cost)
    return {
        "window": window.as_dict(),
        "sources": [str(f) for f in files],
        "runs": len(runs),
        "first": min((r.get("ts") for r in runs), default=None),
        "lanes": {lane: [len(v), sum(v)] for lane, v in lanes.items()},
        "full_passed": sum(exit_code(r) == 0 for r in full),
        "full_total": len(full),
        "calm": [
            {k: r.get(k) for k in ("ts", "load", "wall_s", "cpu_s", "procs", "mem_mb", "workers_started")}
            | {"tests": (r.get("tests") or {}).get("n"), "files": len(r["units"]["units"])}
            for r in calm
        ],
        "calm_load": args.calm_load,
        "per_file": files_cost,
        "spawning": sorted(spawning),
        "ci": ci_durations(Path(args.ci_logs) if args.ci_logs else None),
    }


def render_runs(result: dict) -> list[str]:
    """Core hours per lane, and what one calm full run costs."""
    lanes, calm = result["lanes"], result["calm"]
    per_lane = "；".join(f"{lane} {num(n)} 次、{num(cpu / 3600, 1)} 核时" for lane, (n, cpu) in sorted(lanes.items()))
    parts = [
        f"OS 测试 {result['first'] or '—'} 起（窗口内）共 {num(result['runs'])} 次 pytest 运行，"
        f"**{num(sum(cpu for _, cpu in lanes.values()) / 3600, 1)} 核时**：{per_lane}。"
        f"全量 {result['full_total']} 次中 rc=0 的 {result['full_passed']} 次。"
    ]
    if calm:
        mid = calm_medians(calm)
        procs = [r.get("procs") or 0 for r in calm]
        parts.append(
            f"**一次全量**：取 {calm[0]['ts'][:10]} {len(calm)} 次 rc=0、开始时 load 小于 {result['calm_load']:g} "
            f"的本机运行，中位数为墙钟 {num(mid['wall_s'])} 秒、CPU {num(mid['cpu_s'])} 秒，"
            f"{num(mid['tests'])} 个用例、{num(mid['files'])} 个文件、{num(mid['workers_started'])} 个 worker；"
            f"峰值 {min(procs)}–{max(procs)} 个进程，内存约 {num(mid['mem_mb'] / 1024, 1)} GB。"
        )
    else:
        parts.append(f"窗口内没有 rc=0、load 小于 {result['calm_load']:g} 且带 units 的本机全量。")
    if result["ci"]:
        ci = result["ci"]
        parts.append(f"CI 日志里的 pytest 时长：{num(min(ci))}–{num(max(ci))} 秒（{len(ci)} 条）。")
    return parts


def render_files(cost: dict[str, tuple[float, float]], spawning: set[str]) -> list[str]:
    """Per directory and per file shares of a calm full run, and the subprocess class."""
    wall = sum(w for _, w in cost.values())
    cpu = sum(c for c, _ in cost.values())
    by_dir: dict[str, list[float]] = {}
    for name, (c, w) in cost.items():
        entry = by_dir.setdefault(directory_of(name), [0.0, 0.0])
        entry[0] += w
        entry[1] += c
    dirs = sorted(by_dir.items(), key=lambda item: -item[1][0])[:12]
    slowest = sorted(cost.items(), key=lambda item: -item[1][1])[:SLOWEST]
    spawn_wall = sum(w for n, (_, w) in cost.items() if n in spawning)
    spawn_cpu = sum(c for n, (c, _) in cost.items() if n in spawning)
    return [
        f"**按目录**：各文件墙钟之和 {num(wall)} worker 秒，CPU {num(cpu)} 秒。\n\n"
        + md_table(["目录", "墙钟占比", "CPU 占比"], [[d, pct(w, wall), pct(c, cpu)] for d, (w, c) in dirs]),
        f"**最慢 {SLOWEST} 个文件（按墙钟）合计占 {pct(sum(w for _, (_, w) in slowest), wall)}**：\n\n"
        + md_table(
            ["文件", "墙钟秒", "CPU 秒", "起子进程"],
            [[Path(n).stem, num(w), num(c), "是" if n in spawning else ""] for n, (c, w) in slowest],
        ),
        f"**起子进程的测试**：共 {len(spawning)} 个文件，"
        f"占测试墙钟 {pct(spawn_wall, wall)}、CPU {pct(spawn_cpu, cpu)}；"
        f"最慢 {SLOWEST} 个里有 {sum(n in spawning for n, _ in slowest)} 个。",
    ]


def render(result: dict) -> str:
    files = render_files(result["per_file"], set(result["spawning"])) if result["per_file"] else []
    return "\n\n".join(render_runs(result) + files)


def add_arguments(parser) -> None:
    parser.add_argument("--history", default="", help="history.jsonl 路径，默认问 `testlock history --json`")
    parser.add_argument("--calm-load", type=float, default=20.0, help="算「一次全量」时开始 load 的上限")
    parser.add_argument("--ci-logs", default="", help="CI 日志目录（可选），按 pytest 结尾行取时长")
