#!/usr/bin/env python3
"""I48: every hook Claude Code posts itself has a route in the service.

A command hook that names a missing script fails where it is registered. An http hook
that names a missing route does not: Claude Code gets a 404, lets the tool go on, and
the events are simply not recorded. So the registration (aiteam.hooks.http_hooks, the
one table the installers render) is held to the routes the service declares:

  * the address of every entry is a POST route of aiteam.api.routes.api_router;
  * plugin/hooks/hooks.json holds none: the static file cannot know this machine's
    address, and what it registers runs a second time beside settings.json.

Usage: PYTHONPATH=src python3 scripts/check_http_hooks.py
Exit: 0 = every entry has its route, 1 = drift.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))


def missing_routes(entries: list[tuple[str, str, list[dict]]], routes: set[tuple[str, str]]) -> list[str]:
    """The entries whose address no POST route answers."""
    return [f"{event} [{matcher or '无 matcher'}] → {urlsplit(handler['url']).path}: 服务端没有这个 POST 路由"
            for event, matcher, handlers in entries for handler in handlers
            if ("POST", urlsplit(handler["url"]).path) not in routes]


def main() -> int:
    from fastapi.openapi.utils import get_openapi

    from aiteam.api.routes import api_router
    from aiteam.hooks import http_hooks

    paths = get_openapi(title="AI Team OS", version="hooks", routes=api_router.routes)["paths"]

    entries = http_hooks.entries("", lambda script, arg: f"{script} {arg}")
    routes = {(method.upper(), path) for path, operations in paths.items() for method in operations}
    failures = missing_routes(entries, routes)
    if not entries:
        failures.append("http_hooks 没有登记任何事件，检查范围是空的")
    manifest = json.loads((ROOT / "plugin" / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    failures += [f"plugin/hooks/hooks.json 登记了 http 项 {url}：静态清单不知道本机地址，且会与 settings.json 各跑一次"
                 for url in sorted(http_hooks.registered_urls(manifest))]
    if failures:
        print("\n".join(failures))
        return 1
    print(f"http 注册与服务端路由一致（{len(entries)} 个事件 → {http_hooks.PATH}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
