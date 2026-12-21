"""Appendix F / tables 1.4 (session side) and 1.5: how often the hooks fire, and how often they time out.

Scans the Claude Code session records (``<config folder>/projects/**/*.jsonl``, every
``--cc-config-dir``) and the Codex rollouts (``<Codex home>/sessions/**/*.jsonl``,
every ``--codex-home``), read-only, keeping lines inside the window. Gigabytes of
JSON lines: run it through testlock,
``testlock run --site local -- python3 scripts/arch_baseline transcripts``.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import datetime
from pathlib import Path

from arch_baseline.common import md_table, median, num, pct, quantile, ranked, script_name

NAME = "transcripts"
TITLE = "1.4 真实使用频率（会话记录部分）与 1.5 耗时分布与超时率（附录 F）"
HEAVY = True

# The tool matcher workflow_reminder is registered with (plugin/hooks/hooks.json); the
# PreToolUse calls that start it are the tool calls whose name it matches in full.
WORKFLOW_REMINDER_MATCHER = re.compile("Agent|Bash|Edit|Write|Workflow")
TIMEOUT_MS = 5000

_TS = re.compile(rb'"timestamp":"([0-9T:.\-]{19})')
_TOOL = re.compile(rb'"type":"tool_use","id":"([^"]+)","name":"([^"]+)"')
_PROMPT = re.compile(rb'"promptId":"([^"]+)"')
_UUID = re.compile(rb'"uuid":"([^"]+)"')
OS_MARKER = "ai-team-os"
_CODEX_CALL = re.compile(rb'"type":"(function_call|custom_tool_call|local_shell_call)"')
_CALL_ID = re.compile(rb'"call_id":"([^"]+)"')
_NAME = re.compile(rb'"name":"([^"]+)"')


def cc_processes(cc: dict) -> list[tuple[str, int]]:
    """OS hook processes per category, from the counts of one scan and the registrations of table 1.2.

    The last row is an estimate: SubagentStart 2 plus SubagentStop 1 per subagent record,
    PreCompact 1 plus PostCompact 2 per compaction, SessionStart 2 per main session record.
    """
    calls = cc["tool_calls"]
    return [
        ("CC PreToolUse send_event", calls),
        ("CC PreToolUse workflow_reminder", cc["workflow_reminder_calls"]),
        ("CC PostToolUse send_event", calls),
        ("CC PostToolUse agent_watermark", calls),
        ("CC PostToolUse deep_review_link", cc["tool_names"].get("mcp__ai-team-os__report_save", 0)),
        ("CC UPS 三个", 3 * cc["prompts"]),
        ("CC Stop", sum(cc["stop_os_processes"].values())),
        (
            "CC Subagent、SessionStart、Compact（估）",
            3 * cc["subagent_files"] + 3 * cc["compacts"] + 2 * cc["main_files"],
        ),
    ]


def script_of(command: str | None) -> str:
    return script_name(command) or "?"


def local_day(stamp: str) -> str:
    """The local date of a record's UTC timestamp ('2026-12-07T09:25:23.066Z')."""
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone().date().isoformat()
    except ValueError:
        return stamp[:10]


class CcScan:
    """Counters over Claude Code session records, deduplicated across files."""

    def __init__(self, start: str, end: str) -> None:
        self.start, self.end = start, end
        self.tools: dict[str, list] = {}  # tool_use id -> [name, in a subagent]
        self.prompts: set[str] = set()
        self.stops: dict[str, list[tuple[str, int, bool]]] = {}  # uuid -> [(script, durationMs, OS hook)]
        self.attachments: dict[str, dict] = {}  # uuid -> hook attachment
        self.compacts: set[str] = set()
        self.subagent_files = 0
        self.files = 0

    def _inside(self, line: bytes) -> bool:
        match = _TS.search(line)
        if not match:
            return False
        moment = match.group(1).decode().replace("T", " ")
        return self.start <= moment < self.end

    def feed(self, path: Path) -> None:
        subagent = "/subagents/" in path.as_posix()
        seen = False
        with path.open("rb") as handle:
            for line in handle:
                if not self._inside(line):
                    continue
                seen = True
                self._line(line, subagent)
        self.files += seen
        self.subagent_files += seen and subagent

    def _line(self, line: bytes, subagent: bool) -> None:
        for match in _TOOL.finditer(line):
            entry = self.tools.setdefault(match.group(1).decode(), [match.group(2).decode(), subagent])
            entry[1] = entry[1] or subagent
        if not subagent and b'"type":"user"' in line and b'"isSidechain":true' not in line:
            match = _PROMPT.search(line)
            if match:
                self.prompts.add(match.group(1).decode())
        if b'"stop_hook_summary"' in line:
            self._stop_summary(_json(line) or {})
        elif b'"attachment":{"type":"hook_' in line:
            self._hook_attachment(_json(line) or {})
        elif b'"compact_boundary"' in line:
            match = _UUID.search(line)
            if match:
                self.compacts.add(match.group(1).decode())

    def _stop_summary(self, record: dict) -> None:
        if record.get("subtype") == "stop_hook_summary" and record.get("uuid"):
            self.stops[record["uuid"]] = [
                (
                    script_of(info.get("command")),
                    int(info.get("durationMs") or 0),
                    OS_MARKER in (info.get("command") or ""),
                )
                for info in record.get("hookInfos") or ()
            ]

    def _hook_attachment(self, record: dict) -> None:
        attachment = record.get("attachment") or {}
        if not record.get("uuid"):
            return
        self.attachments[record["uuid"]] = {
            "type": attachment.get("type"),
            "event": attachment.get("hookEvent"),
            "script": script_of(attachment.get("command")),
            "os": OS_MARKER in (attachment.get("command") or ""),
            "ms": attachment.get("durationMs"),
            "timed_out": bool(attachment.get("timedOut")),
            "output": bool(attachment.get("content") or attachment.get("stdout")),
            "day": local_day(record.get("timestamp", "")),
        }

    def _stop_stats(self) -> dict:
        """The unbiased duration sample: send_event in every Stop summary."""
        stop_ms = [ms for infos in self.stops.values() for script, ms, _ in infos if script == "send_event.py"]
        return {
            "n": len(stop_ms),
            "p50": median(stop_ms),
            "p90": quantile(stop_ms, 0.9),
            "p99": quantile(stop_ms, 0.99),
            "max": max(stop_ms, default=None),
            "over_timeout": sum(ms >= TIMEOUT_MS for ms in stop_ms),
        }

    def _outcomes(self) -> dict:
        """Timeouts, other cancellations and successes among the hook attachments."""
        timeouts: Counter = Counter()
        cancelled: Counter = Counter()
        days: Counter = Counter()
        success: dict[str, list] = {}
        os_timeouts = injected = 0
        for item in self.attachments.values():
            key = f"{item['event']} {item['script']}"
            if item["type"] == "hook_cancelled" and item["timed_out"]:
                timeouts[key] += 1
                os_timeouts += item["os"]
                days[item["day"]] += 1
            elif item["type"] == "hook_cancelled":
                cancelled[item["event"]] += 1
            elif item["type"] == "hook_success":
                success.setdefault(key, []).append(item["ms"] or 0)
                injected += item["event"] == "SubagentStart" and item["output"] and "inject_subagent" in item["script"]
        return {
            "timeouts": dict(timeouts),
            "os_timeouts": os_timeouts,
            "cancelled_without_timeout": dict(cancelled),
            "timeout_days": dict(days.most_common(5)),
            "success": {key: {"n": len(v), "p50": median(v)} for key, v in success.items()},
            "subagent_context_outputs": injected,
        }

    def result(self) -> dict:
        names = Counter(name for name, _ in self.tools.values())
        stop_os = Counter(script for infos in self.stops.values() for script, _, is_os in infos if is_os)
        return {
            "files": self.files,
            "subagent_files": self.subagent_files,
            "main_files": self.files - self.subagent_files,
            "tool_calls": len(self.tools),
            "subagent_tool_calls": sum(1 for _, in_sub in self.tools.values() if in_sub),
            "tool_names": dict(names),
            "workflow_reminder_calls": sum(n for name, n in names.items() if WORKFLOW_REMINDER_MATCHER.fullmatch(name)),
            "prompts": len(self.prompts),
            "stops": len(self.stops),
            "stop_os_processes": dict(stop_os),
            "compacts": len(self.compacts),
            "stop_send_event": self._stop_stats(),
            **self._outcomes(),
        }


def _json(line: bytes) -> dict | None:
    try:
        value = json.loads(line)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def scan_codex(homes: list[Path], start: str, end: str) -> dict:
    calls: dict[str, str] = {}
    sessions = set()
    for home in homes:
        for path in sorted((home / "sessions").rglob("*.jsonl")):
            for line in path.open("rb"):
                if not _CODEX_CALL.search(line):
                    continue
                stamp = _TS.search(line)
                if not stamp or not (start <= stamp.group(1).decode().replace("T", " ") < end):
                    continue
                call = _CALL_ID.search(line)
                name = _NAME.search(line)
                if call:
                    calls[call.group(1).decode()] = name.group(1).decode() if name else "?"
                    sessions.add(path.name)
    return {"calls": len(calls), "sessions": len(sessions), "names": dict(Counter(calls.values()).most_common(10))}


def collect(args, window) -> dict:
    scan = CcScan(window.start_utc, window.end_utc)
    oldest = window.start_epoch - 86400
    for folder in args.cc_config_dirs:
        for path in sorted((Path(folder) / "projects").rglob("*.jsonl")):
            if path.stat().st_mtime >= oldest:
                scan.feed(path)
    return {
        "window": window.as_dict(),
        "cc": scan.result(),
        "codex_rollouts": scan_codex([Path(h) for h in args.codex_homes], window.start_utc, window.end_utc),
    }


def usage_table(result: dict) -> str:
    """Table 1.4, the rows that come from session records."""
    cc, codex = result["cc"], result["codex_rollouts"]
    main = cc["tool_calls"] - cc["subagent_tool_calls"]
    return md_table(
        ["量", "窗口内"],
        [
            [
                "CC 工具调用",
                f"{num(cc['tool_calls'])}。主会话 {num(main)}，子 agent {num(cc['subagent_tool_calls'])}；"
                f"其中 Bash {num(cc['tool_names'].get('Bash', 0))}",
            ],
            ["CC 提问（去重 promptId）", num(cc["prompts"])],
            ["CC Stop", num(cc["stops"])],
            [
                "CC 子 agent",
                f"≥{num(cc['subagent_files'])}（子 agent 记录文件数）。inject_subagent_context 有输出的 "
                f"{num(cc['subagent_context_outputs'])} 次",
            ],
            ["CC 压缩", num(cc["compacts"])],
            [
                "Codex 工具调用（rollout，按 call_id 去重）",
                f"{num(codex['calls'])}，{num(codex['sessions'])} 个会话文件",
            ],
        ],
    )


def timeout_table(cc: dict) -> str:
    """Table 1.5: timeouts over the processes each hook started."""
    denominators = {
        "PreToolUse send_event.py": cc["tool_calls"],
        "PostToolUse send_event.py": cc["tool_calls"],
        "PreToolUse workflow_reminder.py": cc["workflow_reminder_calls"],
        "Stop send_event.py": cc["stops"],
        **{
            f"UserPromptSubmit {script}": cc["prompts"]
            for script in ("channel_unread.py", "agent_watermark.py", "context_tracker.py")
        },
    }
    rows = [
        [key, num(count), num(denominators.get(key)), pct(count, denominators.get(key), 2)]
        for key, count in sorted(cc["timeouts"].items(), key=lambda item: -item[1])
    ]
    stop = cc["stop_send_event"]
    rows.append(
        [
            f"Stop send_event（stop_hook_summary，无偏）≥{TIMEOUT_MS} ms",
            num(stop["over_timeout"]),
            num(stop["n"]),
            f"{pct(stop['over_timeout'], stop['n'], 2)}。p50 {num(stop['p50'])} ms，p90 {num(stop['p90'])}，"
            f"p99 {num(stop['p99'])}，最大 {num(stop['max'])}",
        ]
    )
    processes = sum(n for _, n in cc_processes(cc))
    rows.append(
        ["OS hook 合计", num(cc["os_timeouts"]), f"约 {num(processes)}（CC）", pct(cc["os_timeouts"], processes, 2)]
    )
    return md_table(["hook", "超时数", "分母", "超时率"], rows)


def render(result: dict) -> str:
    cc = result["cc"]
    biased = sorted(cc["success"].items(), key=lambda item: -item[1]["n"])[:6]
    return "\n\n".join(
        [
            usage_table(result),
            timeout_table(cc),
            f"超时最多的日子（本机日期，含非 OS hook）：{ranked(cc['timeout_days'])}。"
            f"没带 timedOut 的 hook_cancelled：{ranked(cc['cancelled_without_timeout'])}。",
            "hook_success 附件（只在 hook 有输出时落，耗时有偏）："
            + "、".join(f"{k} {num(v['n'])} 条 p50 {num(v['p50'])} ms" for k, v in biased)
            + "。",
        ]
    )


def add_arguments(parser) -> None:
    """The folders come from the shared --cc-config-dir / --codex-home options."""
