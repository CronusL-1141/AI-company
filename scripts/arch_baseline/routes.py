"""Appendix H / question 4.2 and the ingest rows of 1.5: who calls which API route.

The API rolls its request counts up per hour into ``api.request_rollup`` events
(src/aiteam/api/request_ledger.py); this section sums them over the window and
sets them against the routes declared in src/aiteam/api (parsed, not imported).
The hook delivery ledger in the data folder adds the client's side. Light.
"""

from __future__ import annotations

import ast
import json
import re
from collections import Counter
from pathlib import Path

from aiteam import paths
from aiteam.hooks import http_hooks
from arch_baseline.common import REPO_ROOT, default_db, md_table, median, num, open_ro, pct, quantile, ranked

NAME = "routes"
TITLE = "4.2 API 路由（附录 H）"
HEAVY = False

ROLLUP_EVENT = "api.request_rollup"
SCRIPT_ROUTE = "POST /api/hooks/event"  # the hook scripts' posts, which their delivery ledger covers
HOOK_ROUTES = (SCRIPT_ROUTE, f"POST {http_hooks.PATH}")
_PARAM = re.compile(r"\{[^}]*\}")
_METHODS = {"get", "post", "put", "delete", "patch"}


def normalize(path: str) -> str:
    """Path parameters collapse to ``{}`` (/api/tasks/{task_id} and /api/tasks/{id} are one route),
    and a trailing slash is dropped (the /mcp mount is requested as /mcp/)."""
    return _PARAM.sub("{}", path).rstrip("/") or "/"


def read_rollups(conn, window) -> list[tuple[str, dict]]:
    rows = conn.execute(
        "SELECT timestamp, data FROM events WHERE type = ? AND timestamp >= ? AND timestamp < ?",
        (ROLLUP_EVENT, window.start_utc, window.end_utc),
    )
    out = []
    for at, data in rows:
        try:
            out.append((at, json.loads(data) if isinstance(data, str) else (data or {})))
        except ValueError:
            continue
    return out


def pattern_counts(by_route: dict[str, int], patterns) -> dict[str, int]:
    """Per pattern (a regex over "METHOD path"): the requests of the routes it matches in full."""
    return {pattern: sum(n for route, n in by_route.items() if re.fullmatch(pattern, route)) for pattern in patterns}


def summarize_rollups(rollups: list[tuple[str, dict]]) -> dict:
    by_route: Counter = Counter()
    by_source: Counter = Counter()
    ingest: Counter = Counter()
    hourly: dict[str, Counter] = {}
    processes: Counter = Counter()  # "pid started_at" -> requests
    finals = set()
    for _, data in rollups:
        bucket = str(data.get("bucket", ""))
        process = f"{data.get('pid')} {data.get('process_started_at')}"
        processes[process] += int(data.get("total") or 0)
        if data.get("final"):
            finals.add(process)
        for key, value in (data.get("counts") or {}).items():
            if not isinstance(value, int):
                continue
            route, _, source = key.partition("|")
            by_route[route] += value
            by_source[source or "unknown"] += value
            hourly.setdefault(route, Counter())[bucket] += value
        for name, value in (data.get("hook_ingest") or {}).items():
            if isinstance(value, int):
                ingest[name] += value
    # Every hour some API process rolled up counts, hooks or not (the report's 486 buckets).
    buckets = {str(d.get("bucket")) for _, d in rollups}
    hook_hours = {b: sum(hourly[route][b] for route in HOOK_ROUTES if route in hourly) for b in buckets}
    per_hour = list(hook_hours.values())
    return {
        "rows": len(rollups),
        "buckets": len(buckets),
        "processes": len(processes),
        "finals": len(finals),
        "per_process": dict(processes),
        "hooks": {
            "requests": sum(per_hour),
            "median": median(per_hour),
            "p90": quantile(per_hour, 0.9),
            "peak": max(hook_hours.items(), key=lambda item: item[1], default=("", 0)),
        },
        "by_route": dict(by_route),
        "by_source": dict(by_source),
        "hook_ingest": dict(ingest),
        "peaks": {route: max(c.items(), key=lambda item: item[1]) + (len(c),) for route, c in hourly.items()},
        "last_bucket": {route: max(c) for route, c in hourly.items()},
    }


def _string(node) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _keyword(call: ast.Call, name: str):
    return next((k.value for k in call.keywords if k.arg == name), None)


def router_prefixes(tree: ast.AST) -> dict[str, str]:
    """Variable name -> prefix for every ``x = APIRouter(prefix=...)``; ``app`` has none."""
    prefixes = {"app": ""}
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)):
            continue
        if getattr(node.value.func, "id", getattr(node.value.func, "attr", "")) != "APIRouter":
            continue
        prefix = _string(_keyword(node.value, "prefix")) or ""
        prefixes.update({target.id: prefix for target in node.targets if isinstance(target, ast.Name)})
    return prefixes


def route_methods(decorator: ast.Call) -> list[str]:
    """The HTTP methods a route decorator serves ("WS" for a websocket); [] for other decorators."""
    verb = decorator.func.attr
    if verb in _METHODS:
        return [verb.upper()]
    if verb == "websocket":
        return ["WS"]
    if verb == "api_route":
        listed = _keyword(decorator, "methods")
        return [_string(e) for e in listed.elts] if isinstance(listed, ast.List) else ["GET"]
    return []


def declared_routes(root: Path) -> list[dict]:
    """(method, path, file) for every route decorator under src/aiteam/api, prefixes applied."""
    routes = []
    for path in sorted((root / "src" / "aiteam" / "api").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        prefixes = router_prefixes(tree)
        decorators = [
            d
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            for d in node.decorator_list
            if isinstance(d, ast.Call)
            and isinstance(d.func, ast.Attribute)
            and isinstance(d.func.value, ast.Name)
            and d.func.value.id in prefixes
        ]
        for deco in decorators:
            route = _string(deco.args[0]) if deco.args else _string(_keyword(deco, "path"))
            if route is None:
                continue
            full = prefixes[deco.func.value.id] + route
            routes.extend(
                {"method": m, "path": full, "file": path.relative_to(root).as_posix()} for m in route_methods(deco)
            )
    return routes


def delivery_ledger(folder: Path, window) -> dict:
    """The hook client's ledger: deliveries by outcome class, replays by verdict, in the window."""
    classes: Counter = Counter()
    replays: Counter = Counter()
    for ledger in sorted(folder.glob("ledger*.jsonl")):
        for line in ledger.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            at = str(row.get("t", "")).replace("T", " ")[:19]
            if not (window.start_utc <= at < window.end_utc):
                continue
            if "replay" in row:
                replays[str(row["replay"])] += 1
            elif "cls" in row:
                classes[str(row["cls"])] += 1
    return {"classes": dict(classes), "replays": dict(replays)}


def collect(args, window) -> dict:
    db = Path(args.db) if args.db else default_db()
    rollups = read_rollups(open_ro(db), window)
    summary = summarize_rollups(rollups)
    declared = declared_routes(REPO_ROOT)
    return {
        "window": window.as_dict(),
        "rollups": summary,
        "declared": declared,
        "delivery": delivery_ledger(paths.os_data_dir() / "hook-delivery", window),
    }


def zero_request(declared: list[dict], by_route: dict) -> tuple[list[dict], list[str]]:
    """(declared routes no request reached, requested /api routes nothing declares)."""
    seen = {(r.split(" ", 1)[0], normalize(r.split(" ", 1)[1])) for r in by_route if " " in r}
    declared_keys = {(d["method"], normalize(d["path"])) for d in declared}
    zero = [d for d in declared if (d["method"], normalize(d["path"])) not in seen]
    gone = sorted(
        r
        for r in by_route
        if " " in r
        and r.split(" ", 1)[1].startswith("/api/")
        and (r.split(" ", 1)[0], normalize(r.split(" ", 1)[1])) not in declared_keys
    )
    return zero, gone


def render_requests(roll: dict) -> list[str]:
    """Who sent how many requests, and the busiest routes with their peak hour."""
    total = sum(roll["by_route"].values())
    top = sorted(roll["by_route"].items(), key=lambda item: -item[1])[:15]
    return [
        f"rollup {roll['rows']} 条，覆盖 {roll['buckets']} 个小时桶，来自 {roll['processes']} 个进程，"
        f"其中 {roll['finals']} 个在退出时补落了最后一桶。窗口内共 {num(total)} 次请求，"
        f"按来源：{ranked(roll['by_source'])}。",
        md_table(
            ["路由", "次数", "占比", "峰值小时（UTC 桶）", "峰值次数", "有请求的小时"],
            [
                [f"`{r}`", num(n), pct(n, total), roll["peaks"][r][0], num(roll["peaks"][r][1]), roll["peaks"][r][2]]
                for r, n in top
            ],
        ),
    ]


def render_declared(declared: list[dict], roll: dict) -> list[str]:
    """Declared routes no request reached, and requested routes nothing declares any more."""
    zero, gone = zero_request(declared, roll["by_route"])
    by_file = Counter(d["file"] for d in declared)
    zero_file = Counter(d["file"] for d in zero)
    worst = "、".join(f"{Path(f).name} {zero_file[f]}/{by_file[f]}" for f, _ in zero_file.most_common(6))
    parts = [
        f"静态解析出 {len(declared)} 个路由声明，窗口内零请求 **{len(zero)}** 个（静态解析有漏，这是上界）。"
        f"零请求最多的文件：{worst}。"
    ]
    if gone:
        parts.append(
            md_table(
                ["有请求但已无声明的路由", "次数", "最后一个小时桶"],
                [[f"`{r}`", num(roll["by_route"][r]), roll["last_bucket"][r]] for r in gone],
            )
        )
    return parts


def render_ingest(roll: dict, delivery: dict) -> list[str]:
    """Hook POSTs per hour, the server's ingest counters and the client's delivery ledger."""
    hooks = roll["hooks"]
    scripted = roll["by_route"].get(SCRIPT_ROUTE, 0)
    parts = []
    if hooks["requests"]:
        bucket, top = hooks["peak"]
        split = "、".join(f"`{route}` {num(roll['by_route'].get(route, 0))}" for route in HOOK_ROUTES)
        parts.append(
            f"hook POST {num(hooks['requests'])} 次（{split}）；按小时中位 {num(hooks['median'])}、"
            f"p90 {num(hooks['p90'])}、最大 {num(top)}（{bucket} UTC）。"
        )
    classes = (
        "、".join(
            f"{k} {num(v)}（{pct(v, scripted, 2)}）"
            for k, v in sorted(delivery["classes"].items(), key=lambda item: -item[1])
        )
        or "无"
    )
    parts.append(f"服务端 hook_ingest 计数：{ranked(roll['hook_ingest'])}。")
    parts.append(f"客户端投递账本（占 `{SCRIPT_ROUTE}` 的比例）：{classes}；重放：{ranked(delivery['replays'])}。")
    return parts


def render(result: dict) -> str:
    roll = result["rollups"]
    return "\n\n".join(
        render_requests(roll) + render_declared(result["declared"], roll) + render_ingest(roll, result["delivery"])
    )


def add_arguments(parser) -> None:
    """Uses the shared --db and window options."""
