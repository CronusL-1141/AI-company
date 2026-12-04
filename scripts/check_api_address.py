#!/usr/bin/env python3
"""I30b: clients reach the local API at one address, spelled in one place.

The API listens on 127.0.0.1 only. A client that asks for "localhost" lets the
resolver choose, and on Windows it answers ::1 first: every call then waits about
two seconds for that refusal before it tries 127.0.0.1 (docs/atomic-install-design.md
§8 item 32). So the address is spelled once, as ``API_HOST`` in the path section
of ``hook_core.py`` (three byte-identical copies, I1); ``api_url_for(port)`` builds
the URL, and package code reads both through ``aiteam.paths``. Two components must
work when hook_core cannot load, so each keeps one copy of the default, pinned to
hook_core's by value (tests/unit/hooks/test_hook_core_equivalence.py): the frozen
Claude Code entry ``send_event.py`` and the notices engine ``user_notice.py``.

The scan counts loopback URL literals (http, https, ws or wss to localhost,
127.0.0.1 or [::1]) in the scope of I30, comments and messages included. Dashboard
dev-server origins (ports 3000, 5173, 5174, 5177) are the browser's address, not
the API's, and are not counted. The count outside the pinned copies is a ratchet
passed by ``scripts/check_invariants.sh``, like I30's.

Requests to the API go through the same section: ``open_api`` (or ``api_opener``
for extra handlers) reaches a loopback host directly. A default urllib opener takes
the environment's proxies, and NO_PROXY=localhost does not cover 127.0.0.1, so a
request opened anywhere else goes to the proxy. The second count is every call of
``urlopen`` or ``build_opener`` in the scope's Python files outside hook_core and
the files that only fetch other hosts: a second ratchet, today the fallbacks that
run without hook_core and openers that already refuse every proxy.

Usage: python3 scripts/check_api_address.py --max N --max-opens M [--list]
Exit: 0 = both counts equal their ratchets, 3 = a count below its ratchet (lower
it), 1 = over a ratchet or the scan itself is broken (anchor missing, scope
missing, a pinned copy grew).
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_data_paths import ROOT, SCOPE_DIRS, _files  # noqa: E402 - the scope of I30, not a copy of it

# Assembled from pieces so this file never matches itself.
_LOOPBACK = r"(?:localhost|127\.0\.0\.1|\[::1\])"
_DEV_SERVER_PORTS = r"(?!:(?:3000|5173|5174|5177)\b)"
URL_PATTERN = re.compile(r"(?:https?|wss?)://" + _LOOPBACK + _DEV_SERVER_PORTS)

HOOK_CORES = (
    "plugin/hooks/hook_core.py",
    "src/aiteam/hooks/hook_core.py",
    "plugin/harness/codex/hooks/hook_core.py",
)
ANCHOR = re.compile("^API_HOST = " + '"127' + r'\.0\.0\.1"')
# The copies kept for running without hook_core: one line each.
PINNED_COPIES = (
    "plugin/hooks/send_event.py",
    "src/aiteam/hooks/send_event.py",
    "plugin/hooks/user_notice.py",
    "src/aiteam/hooks/user_notice.py",
    "plugin/harness/codex/hooks/user_notice.py",
)
PINNED_MAX_LINES = 1
# Opening a URL other than through hook_core's open_api / api_opener.
OPEN_PATTERN = re.compile(r"\b(?:urlopen|build_opener)\(")
# Files that only fetch other hosts, never the API.
NOT_API_CLIENTS = (
    "scripts/hn_monitor.py",
    "src/aiteam/integrations/notifier.py",
    "src/aiteam/services/ecosystem_hf_fetcher.py",
)


Hits = dict[str, list[tuple[int, str]]]


def scan(root: Path) -> tuple[Hits, Hits, list[str]]:
    """Loopback URL literals and opens outside hook_core, per file (path -> [(line, text)]), and problems."""
    problems = [f"扫描范围缺失: {name}" for name in (*SCOPE_DIRS, "install.py") if not (root / name).exists()]
    hits: Hits = {}
    opens: Hits = {}
    for path in _files(root):
        name = path.relative_to(root).as_posix()
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            problems.append(f"{name}: 不可读: {exc}")
            continue
        counts_opens = path.suffix == ".py" and name not in (*HOOK_CORES, *NOT_API_CLIENTS)
        for number, line in enumerate(text.splitlines(), 1):
            if URL_PATTERN.search(line):
                hits.setdefault(name, []).append((number, line.strip()))
            if counts_opens and OPEN_PATTERN.search(line):
                opens.setdefault(name, []).append((number, line.strip()))
    for name in HOOK_CORES:
        core = root / name
        if not core.is_file():
            problems.append(f"{name}: 路径段所在文件缺失")
            continue
        anchors = sum(1 for line in core.read_text(encoding="utf-8").splitlines() if ANCHOR.match(line))
        if anchors != 1:
            problems.append(f"{name}: API_HOST 定义 {anchors} 处（应恰为 1 处，且为 127.0.0.1）")
        if name in hits:
            problems.append(f"{name}: 路径段里拼了回环 URL，应经 api_url_for 组装: {hits[name]}")
    for name in PINNED_COPIES:
        if len(hits.get(name, [])) > PINNED_MAX_LINES:
            problems.append(f"{name}: {len(hits[name])} 行 > {PINNED_MAX_LINES}（只许一份钉住的兜底）")
    for name in HOOK_CORES:
        core = root / name
        if core.is_file() and "def open_api(" not in core.read_text(encoding="utf-8"):
            problems.append(f"{name}: 缺 open_api（API 请求的唯一入口）")
    return hits, opens, problems


def _ratchet(label: str, variable: str, count: int, maximum: int) -> tuple[int, str]:
    if count > maximum:
        return 1, f"{label} {count} 行 > 棘轮 {maximum}"
    if count < maximum:
        return 3, f"{label} {count} 行 < 棘轮 {maximum}：把 {variable} 降到 {count}"
    return 0, f"{label} {count} 行 = 棘轮 {maximum}"


def check(root: Path, maximum: int, max_opens: int) -> tuple[int, list[str], Hits, Hits]:
    """(status, messages, URL hits outside the pinned copies, opens outside hook_core)."""
    hits, opens, problems = scan(root)
    outside = {name: rows for name, rows in hits.items() if name not in PINNED_COPIES}
    if problems:
        return 1, problems, outside, opens
    results = [_ratchet("名单外回环 URL", "I30B_MAX", sum(len(rows) for rows in outside.values()), maximum),
               _ratchet("open_api 之外的打开", "I30B_OPENS_MAX", sum(len(rows) for rows in opens.values()), max_opens)]
    statuses = {status for status, _ in results}
    status = 1 if 1 in statuses else 3 if 3 in statuses else 0
    messages = [message for _, message in results]
    if status == 0:
        messages.append("API_HOST 在三份 hook_core 各 1 处")
    return status, messages, outside, opens


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--max", type=int, required=True, dest="maximum")
    parser.add_argument("--max-opens", type=int, required=True, dest="max_opens")
    parser.add_argument("--list", action="store_true", help="print every counted line")
    args = parser.parse_args(argv)
    status, messages, outside, opens = check(ROOT, args.maximum, args.max_opens)
    print("；".join(messages))
    if args.list or status == 1:
        for found in (outside, opens):
            for name in sorted(found):
                for number, line in found[name]:
                    print(f"{name}:{number}: {line[:160]}")
    return status


if __name__ == "__main__":
    sys.exit(main())
