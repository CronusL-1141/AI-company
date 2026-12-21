"""The API's own CPU meter: the optional ``cpu`` field of the hourly request rollups.

Each ``api.request_rollup`` event may carry::

    "cpu": {"span_s": 3600.0, "process_ms": ..., "children_ms": ..., "loop_ms": ...,
            "keys": {"request POST /api/hooks/event": {"n": ..., "loop_ms": ..., "thread_ms": ...},
                     "task <coroutine qualname>": {...}, "scope <name>": {...}}}

Rows of the same hour (several processes, or a final row after a restart) are summed.
Event-loop CPU no key claims is loop_ms minus the keys' loop_ms; other threads are about
process_ms minus loop_ms minus the keys' thread_ms. Light.
"""

from __future__ import annotations

from pathlib import Path

from arch_baseline import routes
from arch_baseline.common import default_db, md_table, num, open_ro

NAME = "cpu"
TITLE = "API 每小时 CPU 计量（请求汇总里的 cpu 字段）"
HEAVY = False

_TOTALS = ("span_s", "process_ms", "children_ms", "loop_ms")
_KEY_FIELDS = ("n", "loop_ms", "thread_ms")


def merge_hours(rollups: list[tuple[str, dict]]) -> dict[str, dict]:
    """Per bucket: requests, and the summed cpu totals and keys; buckets without cpu keep ``cpu`` None."""
    hours: dict[str, dict] = {}
    for _, data in rollups:
        hour = hours.setdefault(str(data.get("bucket", "")), {"requests": 0, "cpu": None})
        hour["requests"] += int(data.get("total") or 0)
        cpu = data.get("cpu")
        if not isinstance(cpu, dict):
            continue
        into = hour["cpu"] or {**{name: 0.0 for name in _TOTALS}, "keys": {}}
        for name in _TOTALS:
            into[name] += float(cpu.get(name) or 0)
        for key, values in (cpu.get("keys") or {}).items():
            slot = into["keys"].setdefault(key, {name: 0 for name in _KEY_FIELDS})
            for name in _KEY_FIELDS:
                slot[name] += values.get(name) or 0
        hour["cpu"] = into
    return dict(sorted(hours.items()))


def wall_s(cpu: dict) -> float:
    """The wall time one hour's CPU is set against: the metered span, at most the hour
    (two processes in the same hour each report up to 3600 s)."""
    return min(cpu["span_s"], 3600.0)


def derive(cpu: dict, wall: float) -> dict:
    """Share of one core over ``wall`` seconds, and the CPU no key claims."""
    keyed_loop = sum(v["loop_ms"] for v in cpu["keys"].values())
    keyed_thread = sum(v["thread_ms"] for v in cpu["keys"].values())
    return {
        "core_pct": 100 * cpu["process_ms"] / (wall * 1000) if wall else None,
        "unattributed_loop_ms": cpu["loop_ms"] - keyed_loop,
        "other_threads_ms": cpu["process_ms"] - cpu["loop_ms"] - keyed_thread,
    }


def top_keys(cpu: dict, limit: int) -> list[tuple[str, dict]]:
    return sorted(cpu["keys"].items(), key=lambda item: -(item[1]["loop_ms"] + item[1]["thread_ms"]))[:limit]


def group(hours: list[dict]) -> dict | None:
    """Several hours summed; ``wall_s`` adds up each hour's wall, so core_pct is their average."""
    if not hours:
        return None
    total = {
        **{name: sum(h["cpu"][name] for h in hours) for name in _TOTALS},
        "keys": {},
        "hours": len(hours),
        "wall_s": sum(wall_s(h["cpu"]) for h in hours),
    }
    for hour in hours:
        for key, values in hour["cpu"]["keys"].items():
            slot = total["keys"].setdefault(key, {name: 0 for name in _KEY_FIELDS})
            for name in _KEY_FIELDS:
                slot[name] += values[name]
    total["requests"] = sum(h["requests"] for h in hours)
    return total


def collect(args, window) -> dict:
    db = Path(args.db) if args.db else default_db()
    rollups = routes.read_rollups(open_ro(db), window)
    hours = merge_hours(rollups)
    metered = [{"bucket": b, **h} for b, h in hours.items() if h["cpu"]]
    idle = [h for h in metered if h["requests"] <= args.idle_max_requests]
    busy = [h for h in metered if h["requests"] > args.idle_max_requests]
    return {
        "window": window.as_dict(),
        "rollups": len(rollups),
        "hours": len(hours),
        "metered": metered,
        "idle_max_requests": args.idle_max_requests,
        "top": args.top,
        "groups": {"空闲小时": group(idle), "负载小时": group(busy)},
    }


CPU_HEADERS = ("进程占一核", "事件循环 ms", "未归属循环 ms", "其他线程 ms", "子进程 ms")


def _cells(total: dict, top: int) -> list[str]:
    """The CPU columns of a row, for one hour or a group of hours (see ``group``)."""
    derived = derive(total, total["wall_s"])
    keys = "；".join(
        f"{k} n={num(v['n'])} loop {num(v['loop_ms'])} ms thread {num(v['thread_ms'])} ms"
        for k, v in top_keys(total, top)
    )
    return [
        f"{derived['core_pct']:.1f}%",
        num(total["loop_ms"]),
        num(derived["unattributed_loop_ms"]),
        num(derived["other_threads_ms"]),
        num(total["children_ms"]),
        keys,
    ]


def render(result: dict) -> str:
    if not result["metered"]:
        return f"无 cpu 字段（窗口内共 {result['rollups']} 条 rollup、{result['hours']} 个小时桶）。"
    top = result["top"]
    hours = [[hour["bucket"], num(hour["requests"]), *_cells(group([hour]), top)] for hour in result["metered"]]
    groups = [
        [name, total["hours"], num(total["requests"]), *_cells(total, top)] if total else [name, 0, *["—"] * 7]
        for name, total in result["groups"].items()
    ]
    return "\n\n".join(
        [
            f"{len(result['metered'])}/{result['hours']} 个小时桶带 cpu 字段。",
            md_table(["小时（UTC 桶）", "请求数", *CPU_HEADERS, f"前 {top} 个 key"], hours),
            f"按请求数分组（每小时不超过 {result['idle_max_requests']} 次算空闲）：",
            md_table(["分组", "小时数", "请求数", *CPU_HEADERS, f"前 {top} 个 key"], groups),
        ]
    )


def add_arguments(parser) -> None:
    parser.add_argument("--idle-max-requests", type=int, default=100, help="每小时请求数不超过它的算空闲小时")
    parser.add_argument("--top", type=int, default=5, help="每行列出 CPU 最多的前 N 个 key")
