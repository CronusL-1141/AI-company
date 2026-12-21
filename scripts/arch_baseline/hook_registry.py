"""Appendix B / table 1.2: how many OS hook processes each event starts.

Reads the hook registrations of each Claude Code config folder (settings.json)
and each Codex home (hooks.json); only reads, never writes. An OS handler is one
whose command runs a script from the OS hook folder (``ai-team-os``). Light.
"""

from __future__ import annotations

import json
import shlex
from pathlib import Path

from arch_baseline.common import SCRIPT_SUFFIXES, md_table, script_name

NAME = "hooks"
TITLE = "1.2 每个事件起多少个 hook 进程（附录 B）"
HEAVY = False

OS_MARKER = "ai-team-os"
# A matcher that fires on every invocation of its event.
_ALWAYS = {None, "", "*", ".*"}


def script_and_argument(command: str) -> tuple[str | None, str]:
    """The last .py/.sh script a command runs (name without suffix) and the word after it."""
    try:
        words = shlex.split(command)
    except ValueError:
        words = command.split()
    for index in range(len(words) - 1, -1, -1):
        name = Path(words[index]).name
        if name.endswith(SCRIPT_SUFFIXES) and len(name) > 3:
            return Path(name).stem, words[index + 1] if index + 1 < len(words) else ""
    found = script_name(command)
    return (Path(found).stem if found else None), ""


def handlers(document: dict) -> list[dict]:
    """Flat (event, matcher, type, script, argument, timeout, os) rows of a hooks document."""
    rows = []
    for event, groups in (document.get("hooks") or {}).items():
        for group in groups or ():
            for handler in group.get("hooks") or ():
                command = handler.get("command") or ""
                script, argument = script_and_argument(command)
                rows.append(
                    {
                        "event": event,
                        "matcher": group.get("matcher"),
                        "type": handler.get("type", "command"),
                        "script": script or handler.get("url") or handler.get("type"),
                        # The event name as argument says nothing new (send_event PreToolUse).
                        "argument": "" if argument == event else argument,
                        "timeout": handler.get("timeout"),
                        "os": OS_MARKER in command,
                    }
                )
    return rows


def per_event(rows: list[dict]) -> list[dict]:
    """Per event: the OS handlers, and how many processes it starts at least and at most."""
    events: dict[str, dict] = {}
    for row in rows:
        entry = events.setdefault(row["event"], {"event": row["event"], "os": [], "other": [], "low": 0, "high": 0})
        if row["os"]:
            entry["os"].append(row)
            entry["high"] += 1
            entry["low"] += row["matcher"] in _ALWAYS
        else:
            entry["other"].append(row)
    return list(events.values())


def _describe(entry: dict) -> str:
    names = []
    for row in entry["os"]:
        label = row["script"] + (f" {row['argument']}" if row["argument"] else "")
        if row["matcher"] not in _ALWAYS:
            label += f"（matcher `{row['matcher']}`）"
        names.append(label)
    count = str(entry["high"]) if entry["low"] == entry["high"] else f"{entry['low']}–{entry['high']}"
    return f"{'、'.join(names)}，共 {count} 个"


def _read(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def collect(args, window) -> dict:
    sources = []
    for folder in args.cc_config_dirs:
        document = _read(Path(folder) / "settings.json")
        sources.append(
            {"host": "cc", "path": str(folder), "found": document is not None, "handlers": handlers(document or {})}
        )
    for home in args.codex_homes:
        document = _read(Path(home) / "hooks.json")
        sources.append(
            {"host": "codex", "path": str(home), "found": document is not None, "handlers": handlers(document or {})}
        )
    return {"sources": sources}


def render(result: dict) -> str:
    parts = []
    for source in result["sources"]:
        rows = source["handlers"]
        os_count = sum(r["os"] for r in rows)
        head = f"**{'CC' if source['host'] == 'cc' else 'Codex'}** `{source['path']}`：" + (
            "未找到注册文件" if not source["found"] else f"OS 注册 {os_count} 条，非 OS {len(rows) - os_count} 条"
        )
        no_timeout = [r for r in rows if r["timeout"] is None]
        if source["host"] == "codex" and no_timeout:
            head += (
                f"；没写 timeout 的处理器 {len(no_timeout)} 个（{', '.join(sorted({r['event'] for r in no_timeout}))}）"
            )
        table_rows = []
        for entry in per_event(rows):
            if not entry["os"]:
                continue
            row = [entry["event"], _describe(entry)]
            if source["host"] == "codex":
                row.append("、".join(sorted({r["script"] for r in entry["other"]})))
            table_rows.append(row)
        headers = ["事件", "OS hook 进程"] + (["同事件上的非 OS hook"] if source["host"] == "codex" else [])
        parts.append(head + "\n\n" + md_table(headers, table_rows))
    return "\n\n".join(parts)


def add_arguments(parser) -> None:
    """The folders come from the shared --cc-config-dir / --codex-home options."""
