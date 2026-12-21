"""Read what a probe window left behind and answer each verification item.

Sources, all under the probe root or named by the payloads: the recorder log (what
each handler sent and what it was answered), the capture log (what the command
hooks got on stdin), each session's transcript (what the model and the user saw),
and the probe Codex home's config.toml (hook trust). Verdicts:
  通过 / 不通过   decided from the records
  未触发          the step that produces the evidence was not done (or did not reach the host)
  待人工          the records hold the evidence (quoted) but a person reads it
"""

from __future__ import annotations

import json
import tomllib
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from probe_wire import CONTEXT_TAG, DENY_TAG, read_jsonl

PASS, FAIL, NOT_RUN, READ = "通过", "不通过", "未触发", "待人工"


@dataclass
class Finding:
    item: str
    verdict: str
    evidence: list[str] = field(default_factory=list)


@dataclass
class Records:
    requests: list[dict[str, Any]]
    captures: list[dict[str, Any]]
    transcripts: dict[str, str]  # path -> text

    @classmethod
    def load(cls, root: Path, host: str) -> Records:
        captures = [c for c in read_jsonl(root / "logs" / "capture.jsonl") if c["channel"].startswith(host)]
        paths = {c["stdin"].get("transcript_path") for c in captures if isinstance(c.get("stdin"), dict)}
        transcripts = {}
        for path in sorted(p for p in paths if p):
            try:
                transcripts[path] = Path(path).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
        return cls(read_jsonl(root / "logs" / "recorder.jsonl"), captures, transcripts)

    def channel(self, name: str) -> list[dict[str, Any]]:
        return [r for r in self.requests if r["channel"] == name and r["method"] == "POST"]

    def tool_calls(self, probe_id: str) -> list[dict[str, Any]]:
        """MCP record_hook calls of one probe registration (their arguments)."""
        calls = []
        for record in self.channel("mcp"):
            body = record.get("body")
            if isinstance(body, dict) and body.get("method") == "tools/call":
                arguments = (body.get("params") or {}).get("arguments") or {}
                if arguments.get("probe_id") == probe_id:
                    calls.append({**record, "arguments": arguments})
        return calls

    def seen(self, needle: str) -> bool:
        return any(needle in text for text in self.transcripts.values())

    def snippets(self, *needles: str, width: int = 240, limit: int = 6) -> list[str]:
        found = []
        for text in self.transcripts.values():
            for line in text.splitlines():
                if all(needle in line for needle in needles):
                    index = line.find(needles[0])
                    found.append(line[max(0, index - width // 2): index + width // 2])
                    if len(found) >= limit:
                        return found
        return found


def _event(payload: Any) -> str:
    return payload.get("hook_event_name", "") if isinstance(payload, dict) else ""


def _identity(event: str, payload: dict[str, Any]) -> tuple[str, ...]:
    # Stop carries none of the first four, so without prompt_id every Stop of a session pairs with the last one.
    return (event, payload.get("session_id", ""), str(payload.get("tool_use_id") or payload.get("agent_id")
                                                       or payload.get("prompt") or payload.get("prompt_id")
                                                       or payload.get("turn_id") or ""))


def _tags_in(texts: list[str], tag: str) -> list[str]:
    """The first ``TAG[...]`` of each text that has one."""
    tags = []
    for text in texts:
        start = text.find(tag + "[")
        if start >= 0:
            tags.append(text[start:text.index("]", start) + 1])
    return tags


def _replied_tags(records: list[dict[str, Any]], tag: str) -> list[str]:
    """Tags in what the http channels answered."""
    return _tags_in([json.dumps(r["reply"].get("body") or {}, ensure_ascii=False) for r in records], tag)


def _mcp_replied_tags(records: list[dict[str, Any]], tag: str) -> list[str]:
    """Tags in what the MCP tool answered (the JSON-RPC result)."""
    return _tags_in([json.dumps((r["reply"].get("body") or {}).get("result") or {}, ensure_ascii=False)
                     for r in records], tag)


def tags_finding(item: str, tags: list[str], records: Records) -> Finding:
    """A response the service gave counts when its tag reached the transcript."""
    if not tags:
        return Finding(item, NOT_RUN, ["服务没有发出这类响应：对应的那步没做，或请求没到"])
    shown = [tag for tag in tags if records.seen(tag)]
    verdict = PASS if len(shown) == len(tags) else FAIL
    return Finding(item, verdict, [f"发出 {len(tags)} 条，会话记录里见到 {len(shown)} 条"] +
                   [f"未见: {tag}" for tag in tags if tag not in shown][:5])


def compare_payloads(item: str, sent: list[tuple[str, dict[str, Any]]],
                     got: list[tuple[str, dict[str, Any]]], *, subset: bool = False) -> Finding:
    """Pairs (event, payload) by identity; equal, or (subset) every field received equals the one sent."""
    by_id = {_identity(event, payload): payload for event, payload in sent}
    pairs, differing, events = 0, [], defaultdict(int)
    lost: set[str] = set()
    for event, payload in got:
        original = by_id.get(_identity(event, payload))
        if original is None:
            continue
        pairs += 1
        events[event] += 1
        received = {k: v for k, v in payload.items() if k != "probe_id"} if subset else payload
        if subset:
            lost |= set(original) - set(received)
        changed = sorted(k for k in set(original) | set(received)
                         if k in received and original.get(k) != received.get(k))
        extra = [] if subset else sorted(set(original) ^ set(received))
        if changed or extra:
            differing.append(f"{event}: 不同字段 {changed + extra}")
    if not pairs:
        return Finding(item, NOT_RUN, [f"没有能配对的事件（进程型 {len(sent)} 条，另一路 {len(got)} 条）"])
    evidence = [f"配对 {pairs} 条，事件 {dict(events)}"] + differing[:5]
    if subset:
        evidence.append(f"进程型有、工具参数里没有的字段: {sorted(lost) or '无'}")
    return Finding(item, FAIL if differing else PASS, evidence)


# -- CC ----------------------------------------------------------------------------------


def check_cc(root: Path) -> list[Finding]:
    records = Records.load(root, "cc")
    http = records.channel("cc-http")
    sent = [(c["argv"][0] if c.get("argv") else _event(c["stdin"]), c["stdin"]) for c in records.captures
            if c["channel"] == "cc-cmd" and isinstance(c.get("stdin"), dict)]
    got = [(_event(r["body"]), r["body"]) for r in http if isinstance(r.get("body"), dict)]
    return [
        compare_payloads("CC-1 http 载荷与进程型一致", sent, got),
        tags_finding("CC-2 拒绝生效（http）", _replied_tags(http, DENY_TAG), records),
        tags_finding("CC-3 注入上下文生效（http）", _replied_tags(http, CONTEXT_TAG), records),
        _cc_down(records),
        _cc_url_env(records),
        _cc_subagent(http),
        _cc_narrow(records, http),
        _cc_timeout(records),
        _cc_proxy(records, http),
        _cc_mcp(records),
    ]


def _cc_down(records: Records) -> Finding:
    quoted = records.snippets("hook error") + records.snippets("onFailure") + records.snippets("hook failed")
    if not quoted:
        return Finding("CC-4 服务不在时用户看到的原文", NOT_RUN, ["会话记录里没有 hook 出错的行"])
    return Finding("CC-4 服务不在时用户看到的原文", READ, quoted[:8])


def _cc_url_env(records: Records) -> Finding:
    tags = {c["stdin"].get("session_id"): c["env"].get("PROBE_TAG") for c in records.captures
            if isinstance(c.get("stdin"), dict) and c["env"].get("PROBE_TAG")}
    evidence, verdict = [], NOT_RUN
    for record in records.channel("cc-urlenv"):
        tail = record["path"].split("/", 3)[3] if record["path"].count("/") >= 3 else ""
        header = record["headers"].get("X-Probe-Tag") or record["headers"].get("x-probe-tag")
        expected = tags.get(record["body"].get("session_id")) if isinstance(record.get("body"), dict) else None
        evidence.append(f"路径尾 {tail!r}，请求头 {header!r}，启动时 PROBE_TAG={expected!r}")
        verdict = PASS if expected and tail == expected else FAIL
    port_env = records.channel("cc-portenv")
    evidence.append(f"端口来自变量的注册到达 {len(port_env)} 次" + ("" if port_env else "（未做该步，或不支持）"))
    return Finding("CC-5 URL 环境变量替换（路径；端口见证据末行）", verdict, evidence[-4:])


def _cc_subagent(http: list[dict[str, Any]]) -> Finding:
    events = defaultdict(int)
    for record in http:
        body = record.get("body")
        if isinstance(body, dict) and (body.get("agent_id") or _event(body).startswith("Subagent")):
            events[_event(body)] += 1
    if not events:
        return Finding("CC-6 子 agent 事件经 http 送达", NOT_RUN, ["没有带 agent_id 的请求"])
    ok = events.get("SubagentStart") and events.get("SubagentStop") and events.get("PreToolUse")
    return Finding("CC-6 子 agent 事件经 http 送达", PASS if ok else FAIL,
                   [f"带 agent_id 或子 agent 事件: {dict(events)}"])


def _command(body: Any) -> str:
    return ((body or {}).get("tool_input") or {}).get("command", "") if isinstance(body, dict) else ""


def _cc_narrow(records: Records, http: list[dict[str, Any]]) -> Finding:
    narrowed = {_command(r["body"]) for r in records.channel("cc-narrow")}
    rows, wrong = [], 0
    for record in http:
        command = _command(record.get("body"))
        if _event(record.get("body")) != "PreToolUse" or "probe-narrow" not in command:
            continue
        expected = "git worktree remove" in command
        fired = command in narrowed
        wrong += expected != fired
        rows.append(f"{'命中' if fired else '未命中'}（应{'命中' if expected else '不命中'}）: {command[:120]}")
    if not rows:
        return Finding("CC-7 窄注册匹配复合命令里的拆除命令", NOT_RUN, ["没有带 probe-narrow 的 Bash 调用"])
    return Finding("CC-7 窄注册匹配复合命令里的拆除命令", FAIL if wrong else PASS, rows)


def _cc_timeout(records: Records) -> Finding:
    results = cc_tool_results(records.transcripts.values())
    rows = []
    for name, expect_blocked in (("mcp__probe__slow_block", True), ("mcp__probe__slow_open", False)):
        seen = [r for r in results if r["name"] == name]
        if not seen:
            continue
        ran = any("probe-ok" in r["text"] for r in seen)
        rows.append((name, expect_blocked, ran, seen[-1]["text"][:240]))
    if not rows:
        return Finding("CC-8 失败即拦对超时生效", NOT_RUN, ["没有调用 slow_block / slow_open"])
    wrong = [row for row in rows if row[1] == row[2]]  # blocked expected but ran, or the reverse
    return Finding("CC-8 失败即拦对超时生效", FAIL if wrong else PASS,
                   [f"{name}: {'照常执行' if ran else '被拦'}（应{'被拦' if blocked else '照常执行'}）；结果: {text}"
                    for name, blocked, ran, text in rows] + [f"慢路径到达 {len(records.channel('cc-slow'))} 次"])


def _cc_proxy(records: Records, http: list[dict[str, Any]]) -> Finding:
    if not http:
        return Finding("CC-9 代理设置下回环地址可达", NOT_RUN, ["没有 http 请求到达"])
    proxied = [r for r in http if r.get("via_proxy")]
    names = sorted({name for c in records.captures for name in c.get("env", {}) if "proxy" in name.lower()})
    return Finding("CC-9 代理设置下回环地址可达", FAIL if proxied else PASS, [
        f"http 请求 {len(http)} 条，经代理转发 {len(proxied)} 条，来源 {sorted({r['peer'] for r in http})}",
        f"hook 进程环境里的代理变量: {names or '无'}",
    ])


def _cc_mcp(records: Records) -> Finding:
    calls, default = records.tool_calls("cc-mcp"), records.tool_calls("cc-mcp-default")
    if not calls and not default:
        return Finding("CC-10 mcp_tool 对照", NOT_RUN, ["没有 cc-mcp 的工具调用"])
    evidence = []
    if calls:
        kinds = sorted({type(c["arguments"].get("tool_input")).__name__ for c in calls})
        evidence.append(f"cc-mcp 调用 {len(calls)} 次，tool_input 到达时的类型 {kinds}")
    deny = _mcp_replied_tags(calls, DENY_TAG)
    evidence.append(f"工具答拒绝 {len(deny)} 次，会话记录里见到 {sum(records.seen(t) for t in deny)} 次")
    if default:
        evidence.append(f"缺失字段替换成 {default[-1]['arguments'].get('missing')!r}（cc-mcp-default）")
    else:
        evidence.append("cc-mcp-default（含缺失字段）没有到达：替换失败时整条 hook 不发")
    return Finding("CC-10 mcp_tool 对照", READ, evidence)


def cc_tool_results(transcripts: Any) -> list[dict[str, Any]]:
    """Tool calls in CC transcripts: name, input and the result text, paired by tool_use id."""
    uses, results = {}, []
    for text in transcripts:
        for line in text.splitlines():
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            content = (entry.get("message") or {}).get("content") if isinstance(entry, dict) else None
            for block in content if isinstance(content, list) else []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use":
                    uses[block.get("id")] = (block.get("name", ""), block.get("input"))
                elif block.get("type") == "tool_result" and block.get("tool_use_id") in uses:
                    name, given = uses[block["tool_use_id"]]
                    body = block.get("content")
                    text_out = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
                    results.append({"name": name, "input": given, "text": text_out,
                                    "is_error": bool(block.get("is_error"))})
    return results


# -- Codex -------------------------------------------------------------------------------


def check_codex(root: Path) -> list[Finding]:
    records = Records.load(root, "codex")
    sent = [(c["argv"][0] if c.get("argv") else _event(c["stdin"]), c["stdin"]) for c in records.captures
            if isinstance(c.get("stdin"), dict)]
    full = [(c["arguments"].get("hook_event_name", ""), c["arguments"]) for c in records.tool_calls("codex-full")]
    all_calls = records.tool_calls("codex-full") + records.tool_calls("codex-safe")
    return [
        compare_payloads("CX-1 载荷经 mcp_tool 原样到达（逐字段模板）", sent, full, subset=True),
        _codex_template_failures(records),
        tags_finding("CX-2 工具结果映射：注入上下文", _mcp_replied_tags(all_calls, CONTEXT_TAG), records),
        tags_finding("CX-2 工具结果映射：拒绝", _mcp_replied_tags(all_calls, DENY_TAG), records),
        _codex_drop(records),
        _codex_trust(root),
        _codex_transcript_path(records, full),
    ]


def _codex_template_failures(records: Records) -> Finding:
    safe = defaultdict(int)
    full = defaultdict(int)
    for call in records.tool_calls("codex-safe"):
        safe[call["arguments"].get("hook_event_name", "")] += 1
    for call in records.tool_calls("codex-full"):
        full[call["arguments"].get("hook_event_name", "")] += 1
    if not safe:
        return Finding("CX-1b 全字段模板没有让 hook 失败", NOT_RUN, ["没有 codex-safe 的调用：MCP 连接或授信没成"])
    short = {event: (count, full.get(event, 0)) for event, count in safe.items() if full.get(event, 0) < count}
    return Finding("CX-1b 全字段模板没有让 hook 失败", FAIL if short else PASS,
                   [f"各事件 安全模板/全字段模板 到达次数: { {e: (safe[e], full.get(e, 0)) for e in safe} }"] +
                   [f"{event}: 全字段模板少到 {a - b} 次（文档字段缺失时 Codex 判 hook 失败）"
                    for event, (a, b) in short.items()])


def _codex_drop(records: Records) -> Finding:
    mcp = records.channel("mcp")
    dropped = sum(1 for r in mcp if r["reply"].get("dropped"))
    unknown = sum(1 for r in mcp if r["reply"].get("status") == 404)
    inits = [r["t"] for r in mcp if isinstance(r.get("body"), dict) and r["body"].get("method") == "initialize"]
    if not dropped and not unknown:
        return Finding("CX-3 连接断开时的行为", NOT_RUN, ["没有断开（probe-mcpdrop）或记录器重启后的请求"])
    evidence = [f"断开 {dropped} 次；记录器重启后旧会话被拒 {unknown} 次；"
                f"建立会话 {len(inits)} 次（多于 1 次即重连过）"]
    evidence += records.snippets("hook", "fail", limit=3) + records.snippets("hook", "error", limit=3)
    return Finding("CX-3 连接断开时的行为", READ, evidence)


def _codex_trust(root: Path) -> Finding:
    try:
        config = tomllib.loads((root / "codex-home" / "config.toml").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as error:
        return Finding("CX-4 授信记录", NOT_RUN, [f"读不了探针的 config.toml: {type(error).__name__}"])
    state = (config.get("hooks") or {}).get("state") or {}
    if not state:
        return Finding("CX-4 授信记录", NOT_RUN, ["探针的 config.toml 里没有授信记录：还没在 /hooks 里授信"])
    return Finding("CX-4 授信记录", READ, [f"授信条目 {len(state)} 条"] + sorted(state)[:6] +
                   ["提示原文与重新授信的流程按手测步骤抄录"])


def _codex_transcript_path(records: Records, full: list[tuple[str, dict[str, Any]]]) -> Finding:
    stdin_paths = {c["stdin"].get("transcript_path") for c in records.captures if isinstance(c.get("stdin"), dict)}
    tool_paths = {arguments.get("transcript_path") for _event_name, arguments in full}
    if not stdin_paths:
        return Finding("CX-5 载荷带会话文件路径", NOT_RUN, ["没有进程型 hook 的记录"])
    existing = sorted(p for p in stdin_paths if p and Path(p).is_file())
    verdict = PASS if existing else FAIL
    return Finding("CX-5 载荷带会话文件路径", verdict, [
        f"进程型载荷里的路径 {len(stdin_paths)} 个，文件存在 {len(existing)} 个；为空 {None in stdin_paths}",
        f"mcp_tool 参数里的路径 {len(tool_paths)} 个，为空 {None in tool_paths}",
    ])


def render(findings: list[Finding]) -> str:
    lines = ["| 项 | 结论 | 证据 |", "|---|---|---|"]
    for finding in findings:
        evidence = "<br>".join(e.replace("|", "\\|").replace("\n", " ") for e in finding.evidence)
        lines.append(f"| {finding.item} | {finding.verdict} | {evidence} |")
    return "\n".join(lines)
