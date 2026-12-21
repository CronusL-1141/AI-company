"""The report's first page (top ten) and the hook process estimate of 1.4, from saved section results.

Reads the ``<section>.json`` files another run wrote with ``--out DIR``; computes
nothing heavy itself. A section that was not run leaves its rows marked missing.
"""

from __future__ import annotations

import json
from pathlib import Path

from arch_baseline import code_ledger, db_usage, procs, routes, testlock_history, transcripts
from arch_baseline.common import gib, md_table, median, mib, num, pct
from arch_baseline.db_size import growth

NAME = "summary"
TITLE = "一页纸：前 10 项，与 1.4 的 hook 进程估算"
HEAVY = False

# Each CC category of transcripts.cc_processes, by the hookbench case(s) whose CPU it takes.
CPU_CASES = {
    "CC PreToolUse send_event": ("send_event_pre",),
    "CC PreToolUse workflow_reminder": ("workflow_reminder",),
    "CC PostToolUse send_event": ("send_event_post",),
    "CC PostToolUse agent_watermark": ("watermark_post",),
    "CC UPS 三个": ("channel_unread", "context_tracker", "watermark_prompt"),
    "CC Stop": ("send_event_stop",),
}
# Hooks not measured in isolation take the mean of these (an inference, marked as such).
FALLBACK_CASES = ("send_event_pre", "send_event_post")
CODEX_HOOKS_PER_CALL = 2  # send_event_codex on PreToolUse and PostToolUse (table 1.2)
SECTIONS = ("tests", "procs", "routes", "transcripts", "hookbench", "db", "code", "usage", "cpu")


def load(folder: Path) -> dict[str, dict]:
    found = {}
    for name in SECTIONS:
        path = folder / f"{name}.json"
        if path.is_file():
            found[name] = json.loads(path.read_text(encoding="utf-8"))["result"]
    return found


def hook_estimate(found: dict) -> dict | None:
    """Processes and CPU seconds per category; None without transcripts, usage and hookbench."""
    if not all(k in found for k in ("transcripts", "usage", "hookbench")):
        return None
    cpu_of = {c["key"]: c["cpu_p50"] for c in found["hookbench"]["cases"]}
    fallback = sum(cpu_of[k] for k in FALLBACK_CASES) / len(FALLBACK_CASES)
    rows = []
    for category, count in transcripts.cc_processes(found["transcripts"]["cc"]):
        keys = CPU_CASES.get(category)
        per = sum(cpu_of[k] for k in keys) / len(keys) if keys else fallback
        rows.append({"category": category, "processes": count, "cpu_s": count * per / 1000, "measured": bool(keys)})
    codex_calls = found["usage"]["hosts"].get("codex", {}).get("calls", 0)
    rows.append(
        {
            "category": "Codex Pre 与 Post send_event_codex（推断）",
            "processes": CODEX_HOOKS_PER_CALL * codex_calls,
            "cpu_s": CODEX_HOOKS_PER_CALL * codex_calls * fallback / 1000,
            "measured": False,
        }
    )
    hourly = found["usage"]["hourly"]
    return {
        "rows": rows,
        "fallback_ms": fallback,
        "processes": sum(r["processes"] for r in rows),
        "cpu_s": sum(r["cpu_s"] for r in rows),
        "calendar_hours": found["usage"]["window"]["days"] * 24,
        "active_hours": hourly["hours"],
        "session_hours": hourly["session_hours"],
    }


def _missing(*names: str) -> str:
    return "（缺 " + "、".join(names) + " 的结果）"


def item_tests(found):
    if "tests" not in found:
        return _missing("tests")
    t = found["tests"]
    lanes = t["lanes"]
    text = f"OS 测试共 **{num(sum(c for _, c in lanes.values()) / 3600)} 核时**：" + "；".join(
        f"{lane} {num(n)} 次、{num(c / 3600, 1)} 核时" for lane, (n, c) in sorted(lanes.items())
    )
    if t["calm"]:
        mid = testlock_history.calm_medians(t["calm"])
        text += (
            f"。本机一次全量的中位数是墙钟 {num(mid['wall_s'])} 秒、CPU {num(mid['cpu_s'])} 秒，"
            f"共 {num(mid['tests'])} 个用例、{num(mid['files'])} 个文件"
        )
    return text


def item_api(found):
    if "procs" not in found:
        return _missing("procs")
    api = [p for p in found["procs"]["processes"] if p["kind"] == procs.KIND_API]
    if not api:
        return "没找到打开生产库的 API 进程"
    proc = api[0]
    text = (
        f"生产进程 pid {proc['pid']} 跑了 {proc['elapsed_s'] / 3600:.1f} 小时，用掉 {num(proc['cpu_s'])} CPU 秒，"
        f"平均占一核的 {100 * proc['cpu_s'] / proc['elapsed_s']:.0f}%"
    )
    if proc.get("sample_cpu_s") is not None and found["procs"]["sample_s"]:
        sample_s = found["procs"]["sample_s"]
        text += f"；{sample_s:.0f} 秒采样为 {100 * proc['sample_cpu_s'] / sample_s:.0f}%"
    if "routes" in found:
        roll = found["routes"]["rollups"]
        served = max(
            (n for key, n in roll["per_process"].items() if key.split(" ", 1)[0] == str(proc["pid"])), default=0
        )
        total = sum(roll["by_route"].values())
        if served:
            per = 1000 * proc["cpu_s"] / served
            text += (
                f"。同期 rollup 记到 {num(served)} 次请求，折合每次请求不超过 {num(per)} ms CPU（含后台循环）；"
                f"按这个比例推窗口内的 {num(total)} 次请求，约 **{num(total * per / 1000 / 3600)} 核时**（推断）"
            )
    if found.get("cpu", {}).get("metered"):
        text += f"。CPU 计量覆盖 {len(found['cpu']['metered'])} 个小时，见 cpu 节"
    return text


def item_hooks(found):
    estimate = hook_estimate(found)
    if not estimate:
        return _missing("transcripts", "usage", "hookbench")
    cc = found["transcripts"]["cc"]
    per_call = {
        "CC PreToolUse send_event",
        "CC PreToolUse workflow_reminder",
        "CC PostToolUse send_event",
        "CC PostToolUse agent_watermark",
        "CC PostToolUse deep_review_link",
    }
    cc_tool = sum(r["processes"] for r in estimate["rows"] if r["category"] in per_call)
    text = (
        f"窗口内约 **{num(estimate['processes'] / 10000, 1)} 万**个 Python 进程，按实测单进程 CPU 估算约 "
        f"**{num(estimate['cpu_s'] / 3600)} 核时**。折合每个活跃会话小时 "
        f"{num(estimate['processes'] / estimate['session_hours'])} 个进程、"
        f"{num(estimate['cpu_s'] / estimate['session_hours'])} CPU 秒"
    )
    if "routes" in found:
        peak = found["routes"]["rollups"]["peaks"].get(routes.HOOK_ROUTE)
        if peak:
            text += f"；忙时一小时 {num(peak[1])} 次 hook POST"
    if cc["tool_calls"]:
        text += f"。CC 每次工具调用平均起 {cc_tool / cc['tool_calls']:.2f} 个，Codex 起 {CODEX_HOOKS_PER_CALL} 个"
    return text


def _followed(found, table):
    return found["db"]["followed"].get(table) if "db" in found else None


def item_observations(found):
    entry = _followed(found, "codex_usage_observations")
    if not entry:
        return _missing("db")
    db = found["db"]
    kinds = "、".join(f"{k} {num(n)} 行" for k, n, *_ in db["observation_kinds"])
    per_row = entry["size"] / entry["rows"] if entry["rows"] else 0
    return (
        f"`codex_usage_observations` 占 **{gib(entry['size'])}（全库 {pct(entry['size'], db['total'], 0)}）**，"
        f"{num(entry['rows'])} 行；kind：{kinds}。近 7 天每天新增 {num(entry['week_rows'] / 7)} 行，约 "
        f"{num(entry['week_rows'] / 7 * per_row / 1048576)} MB"
    )


def item_copies(found):
    tables = ("events", "agent_activities", "hook_event_receipts")
    entries = [_followed(found, t) for t in tables]
    if not all(entries):
        return _missing("db")
    db = found["db"]
    size = sum(e["size"] for e in entries)
    window_events = sum(n for _, n in db["event_types"])
    tool_events = sum(n for t, n in db["event_types"] if t in ("cc.tool_use", "cc.tool_complete"))
    activities = entries[1]["rows"]
    return (
        f"`events` {gib(entries[0]['size'])}，窗口内 {pct(tool_events, window_events, 0)} 是 cc.tool_use 和 "
        f"cc.tool_complete；`agent_activities` {gib(entries[1]['size'])}；"
        f"`hook_event_receipts` {mib(entries[2]['size'])}。"
        f"三者合计 {gib(size)}，占全库 {pct(size, db['total'], 0)}。"
        f"每次调用约 {size / activities / 1024:.1f} KB（含索引）"
    )


def item_growth(found):
    if "db" not in found:
        return _missing("db")
    db = found["db"]
    added, per_day = growth(db["followed"])
    return (
        f"窗口内新增约 **{gib(added)}**，占现库 {gib(db['total'])} 的 {pct(added, db['total'], 0)}。"
        f"按近 7 天的速率约 {num(per_day / 1048576)} MB/天"
    )


def item_memory(found):
    if "procs" not in found:
        return _missing("procs")
    rows = {
        kind: [p for p in found["procs"]["processes"] if p["kind"] == kind]
        for kind in (procs.KIND_MCP, procs.KIND_API, procs.KIND_OTHER_API)
    }

    def foot(group):
        return [p["footprint_mb"] for p in group if p["footprint_mb"] is not None]

    mcp, api, other = (foot(rows[k]) for k in (procs.KIND_MCP, procs.KIND_API, procs.KIND_OTHER_API))
    text = (
        f"每个 CC 会话常驻一个 MCP stdio 进程，物理占用约 **{num(median(mcp))} MB**（现有 {len(mcp)} 个，约 "
        f"{num(sum(mcp))} MB）"
        if mcp
        else "没有 MCP stdio 进程"
    )
    if api:
        peak = max((p["footprint_peak_mb"] or 0) for p in rows[procs.KIND_API])
        text += f"。API 进程 {num(api[0])} MB，峰值 {num(peak)} MB"
    if other:
        text += f"。另有 **{len(other)} 个其他 API 进程**（测试或泄漏），合计 **{num(sum(other) / 1024, 2)} GB**"
    return text


def item_code(found):
    if "code" not in found:
        return _missing("code")
    code = found["code"]
    areas = code_ledger.area_totals(code["table"])
    hooks = code["hooks"]
    copies = sum(v["lines"] for v in hooks["folders"].values())
    text = (
        f"git 跟踪的代码共 {num(sum(areas.values()) / 10000, 1)} 万行："
        + "、".join(f"{a} {num(n / 10000, 1)} 万" for a, n in sorted(areas.items(), key=lambda i: -i[1]))
        + f"。hook 代码在仓库内有 {len(hooks['folders'])} 份，共 **{num(copies / 10000, 2)} 万行**，其中 "
        f"**{num(hooks['redundant_lines'] / 10000, 1)} 万行逐字节重复**"
    )
    installed = [c for c in code.get("installed", []) if c["versions"]]
    if installed:
        versions = sorted({len(c["versions"]) for c in installed})
        span = f"{versions[0]}–{versions[-1]}" if len(versions) > 1 else str(versions[0])
        per_dir = median([sum(c["versions"].values()) for c in installed])
        per_copy = median([n for c in installed for n in c["versions"].values()])
        text += (
            f"。本机 {len(installed)} 个 CC 配置目录各装 {span} 个版本，"
            f"每目录约 {num(per_dir / 10000, 1)} 万行（每份约 {num(per_copy / 10000, 1)} 万）"
        )
    return text


def item_surface(found):
    parts = []
    if "usage" in found:
        tools = found["usage"]["tools"]
        parts.append(
            f"MCP {tools['declared']} 个工具中 **{tools['zero']} 个窗口内零调用**；按调用量排，"
            + db_usage.top_shares(tools)
        )
    else:
        parts.append(_missing("usage"))
    if "routes" in found:
        r = found["routes"]
        zero, _ = routes.zero_request(r["declared"], r["rollups"]["by_route"])
        total = sum(r["rollups"]["by_route"].values())
        parts.append(
            f"API 静态解析出 {len(r['declared'])} 个路由声明，其中 {len(zero)} 个窗口内零请求。"
            f"`{routes.HOOK_ROUTE}` 一项占全部请求的 "
            f"{pct(r['rollups']['by_route'].get(routes.HOOK_ROUTE, 0), total, 0)}"
        )
    else:
        parts.append(_missing("routes"))
    return "。".join(parts)


def item_burst(found):
    if "routes" not in found:
        return _missing("routes")
    roll = found["routes"]["rollups"]
    peaks = {r: p for r, p in roll["peaks"].items() if r != routes.HOOK_ROUTE}
    if not peaks:
        return "无"
    route, (bucket, top, hours) = max(peaks.items(), key=lambda item: item[1][1])
    total = sum(roll["by_route"].values())
    return (
        f"`{route}` 窗口内 **{num(roll['by_route'][route])} 次**，分布在 {hours} 个小时里，峰值每小时 {num(top)} 次"
        f"（{bucket} UTC，约 {num(top / 3600)} 次/秒），占全部 API 请求的 {pct(roll['by_route'][route], total, 0)}"
    )


ITEMS = (
    ("开发测试算力", item_tests),
    ("API 服务 CPU（推断）", item_api),
    ("hook 进程", item_hooks),
    ("Codex 用量观测表", item_observations),
    ("同一次工具调用存 3 到 4 份", item_copies),
    ("库的增长", item_growth),
    ("常驻内存", item_memory),
    ("代码量", item_code),
    ("工具与接口面", item_surface),
    ("单路由请求突发", item_burst),
)


def collect(args, window) -> dict:
    if not args.source:
        raise SystemExit("summary 需要 --from DIR（先用 --out DIR 跑各节）")
    found = load(Path(args.source))
    items = [[index, name, describe(found)] for index, (name, describe) in enumerate(ITEMS, 1)]
    return {"from": args.source, "sections": sorted(found), "items": items, "estimate": hook_estimate(found)}


def render(result: dict) -> str:
    parts = [
        f"读取 {result['from']} 里的：{'、'.join(result['sections']) or '无'}。",
        md_table(["#", "项", "数字"], [[i, f"**{n}**", t] for i, n, t in result["items"]]),
    ]
    estimate = result["estimate"]
    if estimate:
        rows = [
            [
                r["category"] + ("" if r["measured"] else f"（按 {estimate['fallback_ms']:.1f} ms 估）"),
                num(r["processes"]),
                num(r["cpu_s"]),
            ]
            for r in estimate["rows"]
        ]
        rows.append(
            [
                "**合计**",
                f"**约 {num(estimate['processes'])}**",
                f"**约 {num(estimate['cpu_s'])}（{num(estimate['cpu_s'] / 3600, 1)} 核时）**",
            ]
        )
        parts.append("**hook 进程与 CPU 估算**\n\n" + md_table(["类别", "进程数", "CPU 秒"], rows))
        per = [
            ("日历小时", estimate["calendar_hours"]),
            ("活跃小时", estimate["active_hours"]),
            ("活跃会话小时", estimate["session_hours"]),
        ]
        parts.append(
            "折合："
            + "；".join(
                f"每个{label} {num(estimate['processes'] / n)} 个进程、{num(estimate['cpu_s'] / n)} CPU 秒"
                for label, n in per
                if n
            )
            + "。"
        )
    return "\n\n".join(parts)


def add_arguments(parser) -> None:
    parser.add_argument("--from", dest="source", default="", help="各节 --out 写出 JSON 的目录")
