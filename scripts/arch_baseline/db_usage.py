"""Appendix E / questions 1.4 (database side), 4.1, 4.3 and 4.4: which paths production really uses.

Reads the database read-only, the MCP tool and notice catalog declarations of this
tree, and the local notice ledgers. The window queries walk a month of tool calls:
run it through testlock, ``testlock run --site local -- python3 scripts/arch_baseline usage``.
"""

from __future__ import annotations

import ast
import json
import re
from collections import Counter
from pathlib import Path

from aiteam import paths
from arch_baseline.common import REPO_ROOT, default_db, md_table, median, num, open_ro, pct, quantile, ranked

NAME = "usage"
TITLE = "问题 4：各条路径的实际使用（附录 E）；1.4 的库内部分"
HEAVY = True

# Tool name prefixes per host: the server name is spelled with dashes in Claude Code
# and with underscores in Codex. Compared with startswith (LIKE would read "_" as a wildcard).
CC_PREFIX = "mcp__ai-team-os__"
CODEX_PREFIX = "mcp__ai_team_os__"
_CATALOG_ID = re.compile(r'^\s+id="([a-z_0-9]+)"', re.MULTILINE)
# The UUID version digit (15th character) of a session id: Claude Code session ids are
# UUIDv4, Codex thread ids UUIDv7.
_VERSION_HOST = {"4": "cc", "7": "codex"}


def declared_tools(root: Path) -> dict[str, str]:
    """MCP tool name -> its module, for every function decorated with ``mcp.tool``."""
    tools = {}
    for path in sorted((root / "src" / "aiteam" / "mcp" / "tools").glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
                _is_mcp_tool(d) for d in node.decorator_list
            ):
                tools[node.name] = path.stem
    return tools


def _is_mcp_tool(decorator) -> bool:
    target = decorator.func if isinstance(decorator, ast.Call) else decorator
    return (
        isinstance(target, ast.Attribute)
        and target.attr == "tool"
        and isinstance(target.value, ast.Name)
        and target.value.id == "mcp"
    )


def hosts(rows) -> dict[str, dict[str, int]]:
    """Calls and sessions per host from (version digit, calls, sessions) rows."""
    out: dict[str, dict[str, int]] = {}
    for digit, calls, sessions in rows:
        entry = out.setdefault(_VERSION_HOST.get(digit or "", "unknown"), {"calls": 0, "sessions": 0})
        entry["calls"] += calls
        entry["sessions"] += sessions
    return out


def tool_usage(rows, declared: dict[str, str]) -> dict:
    """Calls per OS tool and host from (tool_name, count) rows; zero-call tools by module."""
    per_host = {"cc": Counter(), "codex": Counter()}
    for name, count in rows:
        name = name or ""
        for host, prefix in (("cc", CC_PREFIX), ("codex", CODEX_PREFIX)):
            if name.startswith(prefix):
                per_host[host][name[len(prefix) :]] += count
    combined = per_host["cc"] + per_host["codex"]
    modules = Counter(declared.values())
    # Shares among the tools this tree declares (a retired tool still called is listed apart).
    live = sorted((n for tool, n in combined.items() if tool in declared), reverse=True)
    zero = Counter(module for tool, module in declared.items() if combined[tool] == 0)
    return {
        "cc": dict(per_host["cc"]),
        "codex": dict(per_host["codex"]),
        "combined": dict(combined),
        "declared": len(declared),
        "zero": sum(zero.values()),
        "zero_by_module": {m: [zero[m], modules[m]] for m in modules},
        "undeclared_called": sorted(t for t in combined if t not in declared),
        "declared_calls": sum(live),
        "top10_calls": sum(live[:10]),
        "top20_calls": sum(live[:20]),
    }


def top_shares(tools: dict) -> str:
    """How much of the calls to declared tools the busiest 10 and 20 take."""
    whole = tools["declared_calls"]
    return f"前 10 个占 {pct(tools['top10_calls'], whole)}，前 20 个占 {pct(tools['top20_calls'], whole)}"


def hourly(rows) -> dict:
    """Per-hour tool calls and active sessions from (hour, calls, sessions) rows."""
    calls = [c for _, c, _ in rows]
    sessions = [s for _, _, s in rows]
    return {
        "hours": len(rows),
        "calls_mean": sum(calls) / len(calls) if calls else None,
        "calls_median": median(calls),
        "calls_p90": quantile(calls, 0.9),
        "calls_max": max(calls, default=None),
        "sessions_mean": sum(sessions) / len(sessions) if sessions else None,
        "sessions_max": max(sessions, default=None),
        "session_hours": sum(sessions),
    }


def local_notice_counts(folder: Path) -> dict[str, int]:
    counts: Counter = Counter()
    for ledger in sorted(folder.glob("notice-local.*.jsonl")):
        for line in ledger.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                catalog = json.loads(line).get("catalog_id")
            except (ValueError, AttributeError):
                continue
            if catalog:
                counts[catalog] += 1
    return dict(counts)


def _all(conn, sql: str, span: tuple = ()) -> list[list]:
    return [list(row) for row in conn.execute(sql, span)]


def _one(conn, sql: str):
    return conn.execute(sql).fetchone()[0]


def tool_section(conn, span: tuple[str, str]) -> dict:
    """1.4 (database side) and 4.1: tool calls per tool, per host and per local hour."""
    where = "FROM agent_activities WHERE timestamp >= ? AND timestamp < ?"
    return {
        "tools": tool_usage(
            _all(conn, f"SELECT tool_name, count(*) {where} GROUP BY 1", span), declared_tools(REPO_ROOT)
        ),
        "hosts": hosts(
            _all(
                conn, f"SELECT substr(session_id, 15, 1), count(*), count(DISTINCT session_id) {where} GROUP BY 1", span
            )
        ),
        "hourly": hourly(
            _all(
                conn,
                "SELECT strftime('%Y-%m-%d %H', timestamp, 'localtime'), count(*), "
                f"count(DISTINCT session_id) {where} GROUP BY 1",
                span,
            )
        ),
        "first_rows": {
            table: _one(conn, f"SELECT min(timestamp) FROM {table}") for table in ("events", "agent_activities")
        },
    }


def wake_section(conn, span: tuple[str, str]) -> dict:
    """4.3: wake deliveries by route and stage, and the other launch paths."""
    return {
        "wake": _all(
            conn,
            "SELECT target_harness, codex_route, stage, reason, count(*) FROM channel_wake_deliveries "
            "WHERE decided_at >= ? AND decided_at < ? GROUP BY 1, 2, 3, 4",
            span,
        ),
        "wake_first": _one(conn, "SELECT min(decided_at) FROM channel_wake_deliveries"),
        "launches": {
            "session_launches": _one(conn, "SELECT count(*) FROM session_launches"),
            "codex_exec_launches": dict(_all(conn, "SELECT state, count(*) FROM codex_exec_launches GROUP BY 1")),
            "codex_exec_latest": _one(conn, "SELECT max(started_at) FROM codex_exec_launches"),
            "wake_sessions": _one(conn, "SELECT count(*) FROM wake_sessions"),
        },
    }


def notice_section(conn, span: tuple[str, str]) -> dict:
    """4.4: notices by catalog entry, deliveries by host and event, catalog entries never seen."""
    catalog = _CATALOG_ID.findall(
        (REPO_ROOT / "src" / "aiteam" / "services" / "notices" / "catalog.py").read_text(encoding="utf-8")
    )
    ever = {c for (c,) in conn.execute("SELECT DISTINCT catalog_id FROM notices")}
    return {
        "notices": dict(
            _all(
                conn,
                "SELECT catalog_id, count(*) FROM notices WHERE first_seen_at >= ? AND first_seen_at < ? GROUP BY 1",
                span,
            )
        ),
        "deliveries": _all(
            conn,
            "SELECT host, event, count(*), sum(lost_at IS NOT NULL) FROM notice_deliveries "
            "WHERE claimed_at >= ? AND claimed_at < ? GROUP BY 1, 2",
            span,
        ),
        "catalog": catalog,
        "never_seen": [c for c in catalog if c not in ever],
        "local_notices": local_notice_counts(paths.os_data_dir()),
    }


def collect(args, window) -> dict:
    conn = open_ro(Path(args.db) if args.db else default_db())
    span = (window.start_utc, window.end_utc)
    return {
        "window": window.as_dict(),
        **tool_section(conn, span),
        **wake_section(conn, span),
        **notice_section(conn, span),
    }


def render_tools(result: dict) -> list[str]:
    tools, h = result["tools"], result["hourly"]
    total = sum(tools["combined"].values())
    hosts_line = "；".join(
        f"{name} 会话 {num(v['calls'])} 次工具调用、{num(v['sessions'])} 个会话"
        for name, v in sorted(result["hosts"].items())
    )
    hours = md_table(
        ["量", "窗口内"],
        [
            [
                "有工具调用的小时",
                f"{h['hours']}/{round(result['window']['days'] * 24)}；每小时调用均值 "
                f"{num(h['calls_mean'])}、中位 {num(h['calls_median'])}、p90 {num(h['calls_p90'])}、"
                f"最大 {num(h['calls_max'])}",
            ],
            [
                "同一小时内的活跃会话",
                f"均值 {num(h['sessions_mean'], 1)}，最大 {num(h['sessions_max'])}，"
                f"合计 {num(h['session_hours'])} 个会话小时",
            ],
        ],
    )
    zero = "、".join(
        f"{m} {z}/{n}"
        for m, (z, n) in sorted(tools["zero_by_module"].items(), key=lambda item: (-item[1][0], item[0]))
        if z
    )
    undeclared = tools["undeclared_called"]
    return [
        f"**1.4（库内部分）**：{hosts_line}。",
        hours,
        f"**4.1 MCP 工具**：共 {num(total)} 次：CC {num(sum(tools['cc'].values()))} 次、{len(tools['cc'])} 个工具；"
        f"Codex {num(sum(tools['codex'].values()))} 次、{len(tools['codex'])} 个工具。在声明的工具里，"
        f"{top_shares(tools)}。调用最多的是 {ranked(tools['combined'], 10)}。",
        f"**零调用 {tools['zero']}/{tools['declared']}**，按模块分：{zero}。"
        + (f"调用了但当前没声明的：{'、'.join(undeclared)}。" if undeclared else ""),
        "库内最早的行："
        + "、".join(f"{k} {v}" for k, v in result["first_rows"].items())
        + "（窗口在其后才算排除了迁移丢失）。",
    ]


def render_wake(result: dict) -> list[str]:
    routes: Counter = Counter()
    stages: dict[tuple, Counter] = {}
    for harness, route, stage, reason, count in result["wake"]:
        key = (harness or "（空）", route or "（空）")
        routes[key] += count
        stages.setdefault(key, Counter())[stage + (f"（{reason}）" if reason else "")] += count
    launches = result["launches"]
    return [
        f"**4.3 唤醒**（channel_wake_deliveries 最早一行 {result['wake_first']}）：\n\n"
        + md_table(
            ["宿主 / codex_route", "窗口内", "阶段"],
            [[f"{h} / {r}", num(n), ranked(stages[(h, r)])] for (h, r), n in routes.most_common()],
        ),
        f"其他拉起路径：session_launches 全历史 {launches['session_launches']} 行；codex_exec_launches "
        f"{ranked(launches['codex_exec_launches'])}，最近一条 {launches['codex_exec_latest']}；"
        f"wake_sessions {launches['wake_sessions']} 行。",
    ]


def render_notices(result: dict) -> list[str]:
    never = [c for c in result["never_seen"] if c not in result["local_notices"]]
    deliveries = sorted(result["deliveries"], key=lambda row: -row[2])
    return [
        f"**4.4 通知**：窗口内 {num(sum(result['notices'].values()))} 条：{ranked(result['notices'])}。",
        md_table(["host", "event", "条数", "其中 lost"], [[h, e, num(n), num(lost)] for h, e, n, lost in deliveries]),
        f"目录 {len(result['catalog'])} 个条目中有 {len(never)} 个在库与本地账本里都从未出现：{'、'.join(never)}。",
    ]


def render(result: dict) -> str:
    return "\n\n".join(render_tools(result) + render_wake(result) + render_notices(result))


def add_arguments(parser) -> None:
    """Uses the shared --db and window options."""
