"""Appendix D and the growth part of E / question 2: what the database holds and how fast it grows.

Opens the database read-only. The dbstat scan reads every page (about a minute on
a 7 GiB database): run it through testlock,
``testlock run --site local -- python3 scripts/arch_baseline db``.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

from arch_baseline import routes
from arch_baseline.common import Window, default_db, gib, md_table, mib, num, open_ro, pct

NAME = "db"
TITLE = "问题 2：数据库（附录 D、E）"
HEAVY = True


@dataclass(frozen=True)
class Known:
    """A table the report follows: its time column, what it stores, which routes read it."""

    time_column: str | None
    stores: str
    readers: tuple[str, ...] = ()  # regexes over "METHOD path", summed over the window's rollups
    revision_column: str | None = None  # for a table updated in place, instead of a time column


KNOWN = {
    "codex_usage_observations": Known(
        "saved_at",
        "每次 Codex 响应的用量观测原始 JSON（kind 见下表）",
        ("GET /api/usage/series", "GET /api/pricing/usage-series"),
    ),
    "events": Known("timestamp", "事件流（类型见下表）", ("GET /api/events.*",)),
    "agent_activities": Known(
        "timestamp", "每次工具调用一条，含输入输出摘要", (r"GET /api/.+/activities", "GET /api/usage/attribution")
    ),
    "account_plan_price_snapshots": Known("observed_at", "套餐价格快照"),
    "codex_usage_charges": Known("occurred_at", "每次响应的计价"),
    "codex_usage_source_cursors": Known(None, "Codex 用量来源的游标（原地更新）", revision_column="revision"),
    "account_plan_snapshots": Known("observed_at", "账号额度快照", ("GET /api/account-usage.*",)),
    "account_usage_snapshots": Known("observed_at", "账号额度快照", ("GET /api/account-usage.*",)),
    "hook_event_receipts": Known("claimed_at", "hook 幂等回执（CC 的工具事件）"),
}


def dbstat_sizes(conn) -> tuple[dict[str, int], dict[str, dict[str, int]], float]:
    """(bytes per table with its indexes folded in, per table its indexes' bytes, seconds the scan took)."""
    started = time.monotonic()
    owner = dict(conn.execute("SELECT name, tbl_name FROM sqlite_master WHERE type IN ('table','index')"))
    tables: dict[str, int] = {}
    indexes: dict[str, dict[str, int]] = {}
    for name, size in conn.execute("SELECT name, pgsize FROM dbstat WHERE aggregate=TRUE"):
        table = owner.get(name, name)
        tables[table] = tables.get(table, 0) + size
        if table != name:
            indexes.setdefault(table, {})[name] = size
    return tables, indexes, time.monotonic() - started


def row_counts(conn) -> dict[str, int]:
    names = [
        n for (n,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
    ]
    return {name: conn.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0] for name in names}


def window_rows(conn, table: str, column: str, window: Window) -> int:
    return conn.execute(
        f'SELECT count(*) FROM "{table}" WHERE "{column}" >= ? AND "{column}" < ?', (window.start_utc, window.end_utc)
    ).fetchone()[0]


def growth_rows(conn, table: str, known: Known, window: Window) -> dict:
    """Rows the window and its last week added (or, updated in place, the highest revision)."""
    if known.time_column:
        return {
            "window_rows": window_rows(conn, table, known.time_column, window),
            "week_rows": window_rows(conn, table, known.time_column, window.last(7)),
        }
    if known.revision_column:
        return {"max_revision": conn.execute(f'SELECT max("{known.revision_column}") FROM "{table}"').fetchone()[0]}
    return {}


PRAGMAS = ("page_size", "page_count", "freelist_count", "journal_mode", "user_version")


def _one_pragma(conn, name: str):
    return conn.execute(f"PRAGMA {name}").fetchone()[0]


def _listed(conn, sql: str, params=()) -> list[list]:
    return [list(row) for row in conn.execute(sql, params)]


def collect(args, window) -> dict:
    db = Path(args.db) if args.db else default_db()
    conn = open_ro(db)
    tables, indexes, scan_s = dbstat_sizes(conn)
    counts = row_counts(conn)
    by_route = routes.summarize_rollups(routes.read_rollups(conn, window))["by_route"]
    reads = routes.pattern_counts(by_route, {reader for known in KNOWN.values() for reader in known.readers})
    followed = {
        table: {
            "size": tables.get(table, 0),
            "rows": counts[table],
            "stores": known.stores,
            "readers": {reader: reads.get(reader, 0) for reader in known.readers},
            "indexes": indexes.get(table, {}),
            **growth_rows(conn, table, known, window),
        }
        for table, known in KNOWN.items()
        if table in counts
    }
    kinds = event_types = []
    if "codex_usage_observations" in counts:
        kinds = _listed(
            conn,
            "SELECT kind, count(*), sum(length(payload)), min(saved_at), max(saved_at) "
            "FROM codex_usage_observations GROUP BY kind ORDER BY 2 DESC",
        )
    if "events" in counts:
        event_types = _listed(
            conn,
            "SELECT type, count(*) FROM events WHERE timestamp >= ? AND timestamp < ? GROUP BY type ORDER BY 2 DESC",
            (window.start_utc, window.end_utc),
        )
    return {
        "db": str(db),
        "file_bytes": db.stat().st_size,
        "pragmas": {name: _one_pragma(conn, name) for name in PRAGMAS},
        "dbstat_s": round(scan_s, 1),
        "table_count": len(counts),
        "index_count": sum(len(v) for v in indexes.values()),
        "total": sum(tables.values()),
        "tables": tables,
        "rows": counts,
        "followed": followed,
        "observation_kinds": kinds,
        "event_types": event_types,
        "window": window.as_dict(),
    }


def growth(followed: dict) -> tuple[float, float]:
    """(bytes added over the window, bytes per day over its last 7 days), from rows times bytes per row."""
    added = per_day = 0.0
    for entry in followed.values():
        if "window_rows" not in entry or not entry["rows"]:
            continue
        per_row = entry["size"] / entry["rows"]
        added += entry["window_rows"] * per_row
        per_day += entry["week_rows"] * per_row / 7
    return added, per_day


def followed_row(table: str, entry: dict, total: int) -> list[str]:
    """One row of the question 2 table."""
    size, count = entry["size"], entry["rows"]
    per_row = size / count if count else 0
    if "max_revision" in entry:
        added = f"—（原地更新，revision 最高到 {num(entry['max_revision'])}）"
    else:
        added = f"{num(entry.get('window_rows'))}，约 {gib((entry.get('window_rows') or 0) * per_row)}"
    return [
        table,
        f"{mib(size)}（{pct(size, total)}），"
        f"其中索引 {mib(sum(entry['indexes'].values()))}，{len(entry['indexes'])} 个",
        num(count),
        f"{per_row:,.0f} B",
        added,
        num(entry["week_rows"] / 7) if "week_rows" in entry else "—",
        entry["stores"],
        "；".join(f"`{r}` {num(n)} 次" for r, n in entry["readers"].items()) or "—",
    ]


def render(result: dict) -> str:
    total, pragmas = result["total"], result["pragmas"]
    added, per_day = growth(result["followed"])
    others = sorted(
        (item for item in result["tables"].items() if item[0] not in result["followed"]), key=lambda item: -item[1]
    )[:10]
    window_events = sum(n for _, n in result["event_types"])
    return "\n\n".join(
        [
            f"文件 {num(result['file_bytes'])} 字节，page_size {pragmas['page_size']}，page_count "
            f"{num(pragmas['page_count'])}，freelist {pragmas['freelist_count']}，{pragmas['journal_mode']} 模式，"
            f"user_version {pragmas['user_version']}。共 {result['table_count']} 张表、{result['index_count']} 个索引。"
            f"dbstat 合计 {mib(total)}，扫描 {result['dbstat_s']} 秒。",
            md_table(
                ["表", "体量（表加索引）", "行数", "每行", "30 天新增行", "近 7 天每天", "存的是什么", "读"],
                [followed_row(table, entry, total) for table, entry in result["followed"].items()],
            ),
            f"跟踪的表在窗口内新增约 **{gib(added)}**，占现库 {pct(added, total)}；按近 7 天的速率约 "
            f"{per_day / 1048576:,.0f} MB/天（新增行数 × 每行平均字节，前提是这些表没被修剪）。",
            md_table(
                ["其余最大的表", "体量", "占比", "行数"],
                [[t, mib(size), pct(size, total), num(result["rows"].get(t))] for t, size in others],
            ),
            md_table(
                ["codex_usage_observations kind", "行数", "载荷字节", "最早", "最晚"],
                [[k or "—", num(n), num(b), lo, hi] for k, n, b, lo, hi in result["observation_kinds"]],
            ),
            md_table(
                ["窗口内 events 类型", "行数", "占比"],
                [[t, num(n), pct(n, window_events)] for t, n in result["event_types"][:10]],
            ),
        ]
    )


def add_arguments(parser) -> None:
    """Uses the shared --db and window options."""
