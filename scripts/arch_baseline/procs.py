"""Appendix A / table 1.1: the OS processes on this machine, their memory and CPU.

Reads ``ps``, ``lsof`` and (macOS) ``footprint``; with ``--sample N`` it takes a
second ``ps`` after N seconds and reports the CPU used in between (the report
sampled 300 s). Light unless sampling.
"""

from __future__ import annotations

import re
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from arch_baseline.common import default_db, md_table, num

NAME = "procs"
TITLE = "1.1 每个会话常驻哪些进程（附录 A）"
HEAVY = False

PATTERN = re.compile(r"aiteam\.(?:api|mcp|runtime)|uvicorn aiteam")
KIND_MCP = "CC 会话的 MCP stdio 服务"
KIND_API = "生产 API"
KIND_OTHER_API = "其他 API（测试或泄漏）"
KIND_OTHER = "其他 aiteam 进程"
# An API process: the runtime entry, the app module, or uvicorn serving it. Matched by
# pattern: this section only reads ``ps``, it never starts the API.
API_COMMAND = re.compile(r"aiteam\.(?:runtime\.serve|api)\b|uvicorn aiteam")


@dataclass
class Proc:
    pid: int
    ppid: int
    rss_kb: int
    cpu_s: float
    elapsed_s: float
    command: str
    kind: str = ""
    cwd: str = ""
    databases: list[str] = field(default_factory=list)
    footprint_mb: float | None = None
    footprint_peak_mb: float | None = None
    sample_cpu_s: float | None = None


def parse_clock(text: str) -> float:
    """``ps`` cputime/etime: [[DD-]HH:]MM:SS[.ss] -> seconds."""
    days = 0
    if "-" in text:
        head, text = text.split("-", 1)
        days = int(head)
    parts = [float(p) for p in text.split(":")]
    seconds = 0.0
    for part in parts:
        seconds = seconds * 60 + part
    return days * 86400 + seconds


def parse_ps(output: str) -> list[Proc]:
    """Rows of ``ps -axo pid=,ppid=,rss=,cputime=,etime=,command=`` that are OS processes."""
    procs = []
    for line in output.splitlines():
        fields = line.split(None, 5)
        if len(fields) < 6 or not PATTERN.search(fields[5]):
            continue
        pid, ppid, rss, cputime, etime, command = fields
        procs.append(Proc(int(pid), int(ppid), int(rss), parse_clock(cputime), parse_clock(etime), command))
    return procs


def parse_footprint(output: str) -> tuple[float | None, float | None]:
    """(phys_footprint, phys_footprint_peak) in MB from ``footprint -p``."""
    values = {}
    for key in ("phys_footprint", "phys_footprint_peak"):
        match = re.search(rf"^\s*{key}:\s*([\d.]+)\s*([KMG]B)", output, re.MULTILINE)
        if match:
            scale = {"KB": 1 / 1024, "MB": 1.0, "GB": 1024.0}[match.group(2)]
            values[key] = float(match.group(1)) * scale
    return values.get("phys_footprint"), values.get("phys_footprint_peak")


def classify(proc: Proc, production_db: Path) -> str:
    if "aiteam.mcp.server" in proc.command:
        return KIND_MCP
    if API_COMMAND.search(proc.command):
        opened = {str(Path(db).resolve()) for db in proc.databases}
        return KIND_API if str(production_db.resolve()) in opened else KIND_OTHER_API
    return KIND_OTHER


def _run(command: list[str]) -> str:
    try:
        return subprocess.run(command, capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _snapshot() -> list[Proc]:
    return parse_ps(_run(["ps", "-axo", "pid=,ppid=,rss=,cputime=,etime=,command="]))


def _describe(proc: Proc, production_db: Path) -> None:
    cwd = _run(["lsof", "-a", "-p", str(proc.pid), "-d", "cwd", "-Fn"])
    proc.cwd = next((line[1:] for line in cwd.splitlines() if line.startswith("n")), "")
    opened = _run(["lsof", "-p", str(proc.pid), "-Fn"])
    proc.databases = sorted({line[1:] for line in opened.splitlines() if line.startswith("n") and line.endswith(".db")})
    proc.kind = classify(proc, production_db)
    proc.footprint_mb, proc.footprint_peak_mb = parse_footprint(_run(["footprint", "-p", str(proc.pid)]))


def collect(args, window) -> dict:
    production_db = Path(args.db) if args.db else default_db()
    procs = _snapshot()
    for proc in procs:
        _describe(proc, production_db)
    sampled = 0.0
    if args.sample > 0:
        started = time.monotonic()
        time.sleep(args.sample)
        sampled = time.monotonic() - started
        later = {p.pid: p for p in _snapshot()}
        for proc in procs:
            if proc.pid in later:
                proc.sample_cpu_s = later[proc.pid].cpu_s - proc.cpu_s
    return {"sample_s": sampled, "production_db": str(production_db), "processes": [asdict(p) for p in procs]}


def spread(values: list[float], digits: int) -> str:
    """ "lo–hi", or one number when they are equal at this precision."""
    low, high = f"{min(values):,.{digits}f}", f"{max(values):,.{digits}f}"
    return low if low == high else f"{low}–{high}"


def summarize(processes: list[dict], sample_s: float) -> list[list[object]]:
    """The report's table: one row per kind."""
    rows = []
    for kind in (KIND_MCP, KIND_API, KIND_OTHER_API, KIND_OTHER):
        group = [p for p in processes if p["kind"] == kind]
        if not group:
            continue
        foot = [p["footprint_mb"] for p in group if p["footprint_mb"] is not None]
        peaks = [p["footprint_peak_mb"] for p in group if p["footprint_peak_mb"] is not None]
        memory = f"{spread(foot, 0)} MB/个，合计 {sum(foot):,.0f} MB" if foot else "—"
        if peaks and kind == KIND_API:
            memory += f"，峰值 {max(peaks):,.0f} MB"
        life = [100 * p["cpu_s"] / p["elapsed_s"] for p in group if p["elapsed_s"]]
        cpu = f"生命期平均 {spread(life, 1)}%" if life else "—"
        if sample_s:
            sampled = [p["sample_cpu_s"] for p in group if p["sample_cpu_s"] is not None]
            if sampled:
                cpu += f"；{sample_s:.0f} 秒采样 {100 * sum(sampled) / sample_s:.1f}%（{sum(sampled):.2f} 秒）"
        rows.append([kind, len(group), memory, cpu])
    return rows


def render(result: dict) -> str:
    processes = result["processes"]
    parts = [md_table(["进程", "个数", "物理占用（footprint）", "CPU"], summarize(processes, result["sample_s"]))]
    detail = [
        [
            p["pid"],
            p["ppid"],
            p["kind"],
            num(p["rss_kb"] / 1024, 0) + " MB",
            "—" if p["footprint_mb"] is None else f"{p['footprint_mb']:,.0f} MB",
            "—" if p["footprint_peak_mb"] is None else f"{p['footprint_peak_mb']:,.0f} MB",
            f"{p['cpu_s']:,.0f}",
            f"{p['elapsed_s'] / 3600:,.1f}",
            ", ".join(Path(d).name for d in p["databases"]) or "—",
        ]
        for p in processes
    ]
    parts.append(
        md_table(["pid", "ppid", "类别", "RSS", "footprint", "峰值", "CPU 秒", "运行小时", "打开的库"], detail)
    )
    return "\n\n".join(parts)


def add_arguments(parser) -> None:
    parser.add_argument("--sample", type=float, default=0.0, help="隔 N 秒再采一次 CPU（报告用 300）")
