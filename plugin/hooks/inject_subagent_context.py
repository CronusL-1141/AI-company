#!/usr/bin/env python3
"""SubagentStart hook — inject OS environment context into sub-agents.

``compose`` writes the context from facts the caller has gathered, and ``task_context`` and
``session_teams`` read Claude Code's own files for them; the service answers a sub-agent
start with these (aiteam.api.turns). ``opening`` gathers them over HTTP: for this script run as
a process, in sessions opened before Claude Code posted these events itself, and for
session_bootstrap, when a sub-agent starts again after its context was compacted.

Usage: python -m aiteam.hooks.inject_subagent_context
"""

import importlib.util
import itertools
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request


def _hook_core():
    """Load the shared hook core next to this file; None if it cannot load."""
    module = sys.modules.get("hook_core")
    if module is not None:
        return module
    try:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hook_core.py")
        spec = importlib.util.spec_from_file_location("hook_core", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    except Exception:
        return None
    return sys.modules.setdefault("hook_core", module)


def _get_api_url() -> str:
    """AITEAM_API_URL, then the port file in the OS data directory, then 8000 (hook_core)."""
    core = _hook_core()
    if core is not None:
        return core._get_api_url()
    # Without hook_core nothing can be located, the API included: only an explicit
    # AITEAM_API_URL is used, and "" makes every call fail like an unreachable API.
    return os.environ.get("AITEAM_API_URL", "")


def _open_api(request, timeout: float):
    """Open a request to the API through hook_core; without the core, plain urlopen (AITEAM_API_URL only)."""
    core = _hook_core()
    return urllib.request.urlopen(request, timeout=timeout) if core is None else core.open_api(request, timeout)


# Timeout for API calls (seconds) — keep short to avoid blocking agent startup
_API_TIMEOUT = 2


def _api_get(path: str):
    """Fetch JSON from the OS API. Returns parsed data or None on any failure."""
    try:
        url = f"{_get_api_url()}{path}"
        req = urllib.request.Request(url, method="GET")
        with _open_api(req, _API_TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


# Upper bound for one quoted field (a name, a title, a label) after cleaning, so
# one oversized row cannot flood every injection it appears in.
_QUOTE_CHARS = 200


def _identity_lines(clean, agent_name: str, agent_id: str, team_id: str) -> list:
    """"你是谁" 身份块——取代已退役的 os-register 自注册仪式。

    agent 由 SubagentStart 事件自动收编，本来就不该再手工 agent_register 一次；
    它唯一真正缺的只是"我这一行的 agent_id"（开会发言、memo 署名都要）。没有
    ``agent_id``（收编还没落库）时给出可自查的兜底指令而不是留空。
    """
    lines = ["## 你的 OS 身份"]
    if agent_name:
        lines.append(f"- 名字（SendMessage 按名寻址即用此名）: {clean(agent_name)[:_QUOTE_CHARS]}")
    if agent_id:
        lines.append(f"- agent_id: {clean(agent_id)[:_QUOTE_CHARS]}")
        if team_id:
            lines.append(f"- team_id: {clean(team_id)[:_QUOTE_CHARS]}")
    else:
        lines.append(
            "- agent_id: 尚未落库（收编与本次注入并行）。需要时自查 "
            "GET /api/agents/whoami?name=<你的名字>&session_id=<会话id>；"
            "无 agent_register 工具，收编是自动的，不必自注册。"
        )
    lines.append("")
    return lines


def _fetch_identity(payload: dict) -> tuple[str, str]:
    """(agent_id, team_id) of this spawn as the API knows it, both "" when it does not yet: the event
    that enrolls it is posted in parallel with this hook."""
    found = _api_get("/api/agents/whoami?" + urllib.parse.urlencode({
        "cc_agent_id": str(payload.get("agent_id") or ""), "session_id": str(payload.get("session_id") or ""),
        "name": str(payload.get("agent_type") or "")}))
    if not (isinstance(found, dict) and found.get("found")):
        return "", ""
    return str(found.get("agent_id") or ""), str(found.get("team_id") or "")


def _project_dir() -> str:
    """当前项目目录：优先 CLAUDE_PROJECT_DIR，回退 cwd（供 X-Project-Dir 解析项目）。"""
    return os.environ.get("CLAUDE_PROJECT_DIR", "") or os.getcwd()


def memory_lines(core, items: list) -> list:
    """方向记忆节：每个派出的 agent 出生即继承方向层（项目级条目与 global/user 全局条目）。"""
    return core.render_direction_memories(
        items, header="## 方向记忆（团队共享·你必须遵守）", bullet="- ",
        overflow="…另有 {count} 条，Leader 可用 memory_list 查看",
    )


def _direction_memory_lines() -> list:
    """The section for this session's project (X-Project-Dir lets the API resolve it); [] when not fetched."""
    core = _hook_core()
    if core is None:
        return []
    items, _error = core.fetch_direction_memories(_get_api_url(), project_dir=_project_dir(), timeout=_API_TIMEOUT)
    return memory_lines(core, items or [])


def _drop_quoted(text: str) -> str:
    """Stand-in when the core cannot load: quoted text is left out, never injected raw."""
    return ""


def _load_sanitizer():
    """The shared cleaner; the stand-in plus one stderr line when the core is missing."""
    cleaner = getattr(_hook_core(), "_sanitize_inline", None)
    if cleaner is None:
        sys.stderr.write("[aiteam-hook] hook_core.py unavailable: quoted text omitted\n")
        return _drop_quoted
    return cleaner


def _memo_lines(clean, memos: list) -> list:
    """当前任务最近几条有效 memo（Zep 双读之"最近记录"）；没有内容时不出这一节。"""
    rendered = ["## 当前任务近期记录（情景层）"]
    for memo in memos:
        content = clean(memo.get("content") or "")
        if content:
            memo_type = clean(str(memo.get("type") or ""))[:_QUOTE_CHARS] or "progress"
            rendered.append(f"- [{memo_type}] {content[:150]}")
    return [*rendered, ""] if len(rendered) > 1 else []


def _fetch_recent_task_memos(task_id: str) -> list:
    """The task's newest memos (``RECENT_MEMOS``), oldest first; [] when unreachable."""
    data = _api_get(f"/api/tasks/{task_id}/memo") if task_id else None
    memos = data.get("data") if isinstance(data, dict) else None
    return memos[-RECENT_MEMOS:] if isinstance(memos, list) else []


# How many of the task's memos a sub-agent starts with.
RECENT_MEMOS = 3

# memo 注入的触发键取自本次派单 prompt 里显式写出的 task_id。
# 历史执行模式注入已于 2026-07-27 批 8a 随 pattern_record/pattern_search
# 一同退役（存储恒空，注入永远是空段）。
_TASK_ID_RE = re.compile(
    r"(?:task_id|任务\s*ID|任务墙|总任务)[^0-9a-fA-F]{0,12}"
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
)

# 派单工具名：Agent 是现名，Task 是旧名（老 transcript 里还有）。
_DISPATCH_TOOLS = ("Agent", "Task")
# 只读父 transcript 尾部：本次派单的 tool_use 必定在最近写入的那一段里。
_TRANSCRIPT_TAIL_BYTES = 4 * 1024 * 1024
# 返回的 prompt 文本上限；task_id 在全文里找（回写指令通常写在 prompt 末尾）。
_PROMPT_TEXT_LIMIT = 2000


def _read_tail_records(path: str, max_bytes: int = _TRANSCRIPT_TAIL_BYTES) -> list:
    """读 transcript 尾部，只解析带 tool_use / tool_result 的行。读不到返回 []。"""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            start = max(0, size - max_bytes)
            f.seek(start)
            data = f.read()
    except OSError:
        return []
    raw_lines = data.split(b"\n")
    if start > 0:
        raw_lines = raw_lines[1:]  # 从行中间切进来的半行
    records = []
    for raw in raw_lines:
        if b'"tool_use"' not in raw and b'"tool_result"' not in raw:
            continue
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if isinstance(rec, dict):
            records.append(rec)
    return records


def _sub_agent_dir(transcript_path: str) -> str:
    """Where Claude Code keeps the transcripts of this session's sub-agents."""
    return os.path.join(os.path.splitext(transcript_path)[0], "subagents")


def _claimed_tool_use_ids(transcript_path: str) -> set:
    """已开跑的子 agent 各自占用的派单 tool_use id。

    CC 在 SubagentStart hook 跑完之后才写 <session>/subagents/agent-<id>.meta.json
    （含 toolUseId），所以本次派单不在其中，而更早开跑、仍在等结果的派单
    （例如派出本 agent 的那个父 agent）都在其中。
    """
    sub_dir = _sub_agent_dir(transcript_path)
    claimed: set = set()
    try:
        names = os.listdir(sub_dir)
    except OSError:
        return claimed
    for name in names:
        if not name.endswith(".meta.json"):
            continue
        try:
            with open(os.path.join(sub_dir, name), encoding="utf-8") as f:
                tool_use_id = json.load(f).get("toolUseId")
        except (OSError, ValueError, AttributeError):
            continue
        if tool_use_id:
            claimed.add(str(tool_use_id))
    return claimed


def _dispatch_prompts_from_parent(payload: dict) -> list:
    """从父会话 transcript 找出本次派单的 prompt 原文（可能有多个候选）。

    CC 的 SubagentStart 载荷只有公共字段加 agent_id / agent_type，没有 prompt。
    派单原文只在 transcript_path（根会话 transcript）里那次 Agent 调用的 input 里：
    1. 后台派单的 tool_result 当即写回并带 toolUseResult.agentId，按 agent_id 精确对上；
    2. 否则取还没有 tool_result、也没被已开跑子 agent 占用、subagent_type 与
       agent_type 相同的 Agent 调用。

    只读 Agent 调用的 input，不读 user 消息：父 transcript 的 user 消息是用户对
    Leader 说的话，不是派单 prompt（2026-07-27 批 3 修过拿错对象的问题）。
    子 agent 再派的 agent、workflow 派出的 agent，派单不在根 transcript 里，
    这里找不到候选，照常不注入。
    """
    path = str(payload.get("transcript_path") or "")
    agent_type = str(payload.get("agent_type") or "")
    agent_id = str(payload.get("agent_id") or "")
    if not path or not agent_type:
        return []
    uses: dict = {}  # tool_use id -> Agent 调用的 input
    results: dict = {}  # tool_use id -> (agentId, 结果里回显的 prompt)
    for rec in _read_tail_records(path):
        message = rec.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("name") in _DISPATCH_TOOLS:
                tool_input = block.get("input")
                if isinstance(tool_input, dict):
                    uses[str(block.get("id") or "")] = tool_input
            elif block.get("type") == "tool_result":
                result = rec.get("toolUseResult")
                if not isinstance(result, dict):
                    result = {}
                results[str(block.get("tool_use_id") or "")] = (
                    str(result.get("agentId") or ""),
                    str(result.get("prompt") or ""),
                )
    if agent_id:
        for tool_use_id, (result_agent_id, echoed_prompt) in results.items():
            if result_agent_id == agent_id:
                prompt = uses.get(tool_use_id, {}).get("prompt") or echoed_prompt
                return [str(prompt)] if prompt else []
    pending = [
        (tool_use_id, tool_input)
        for tool_use_id, tool_input in uses.items()
        if tool_use_id not in results
        and (tool_input.get("subagent_type") or "general-purpose") == agent_type
    ]
    if not pending:
        return []
    claimed = _claimed_tool_use_ids(path)
    return [
        str(tool_input.get("prompt") or "")
        for tool_use_id, tool_input in pending
        if tool_use_id not in claimed
    ]


def task_context(payload: dict) -> tuple[str, str]:
    """从派单上下文提取 (task_id, prompt 文本)。

    载荷自带 prompt / description 时用它；CC 的 SubagentStart 载荷没有这两个字段，
    这时到父 transcript 里找本次 Agent 调用的 prompt（见 _dispatch_prompts_from_parent）。
    同时有多个候选（并行派出同类 agent）时，只有它们指向同一个 task_id 才采用，
    否则宁可不注入也不猜。都找不到时退回 agent_type + cwd 组合（不可能命中 task_id）。

    task_id 只认显式样式（task_id=<uuid>、任务ID: <uuid> 等，见 _TASK_ID_RE），
    避免把 repo_id/deep_review_id 之类的 uuid 误认成任务。
    """
    own = str(payload.get("prompt") or payload.get("description") or "")
    candidates = [own] if own.strip() else [
        p for p in _dispatch_prompts_from_parent(payload) if p.strip()
    ]
    task_ids = set()
    for text in candidates:
        match = _TASK_ID_RE.search(text)
        task_ids.add(match.group(1) if match else "")
    if len(task_ids) == 1:
        return (task_ids.pop(), candidates[0][:_PROMPT_TEXT_LIMIT])
    parts = [
        str(payload.get("agent_type") or ""),
        str(payload.get("cwd") or ""),
    ]
    return ("", " ".join(p for p in parts if p)[:_PROMPT_TEXT_LIMIT])


# A forked sub-agent's transcript begins with the conversation it was forked from, not with its dispatch.
_FORKED = "fork"
# The dispatch is the first user record; Claude Code writes up to about ten others before it.
_RECORDS_BEFORE_DISPATCH = 50


def _dispatch_in_own_transcript(payload: dict) -> str:
    """The prompt this sub-agent was dispatched with, from the head of its own transcript; "" when not found there."""
    path, agent_id = str(payload.get("transcript_path") or ""), str(payload.get("agent_id") or "")
    if not path or not agent_id or payload.get("agent_type") == _FORKED:
        return ""
    try:
        with open(os.path.join(_sub_agent_dir(path), f"agent-{agent_id}.jsonl"), encoding="utf-8") as transcript:
            for line in itertools.islice(transcript, _RECORDS_BEFORE_DISPATCH):
                record = json.loads(line)
                if record.get("type") == "user":
                    prompt = record["message"]["content"] if record.get("agentId") == agent_id else ""
                    return prompt if isinstance(prompt, str) else ""
    except (OSError, ValueError, AttributeError, KeyError, TypeError):
        pass  # not readable, or not laid out as known
    return ""


def task_after_compaction(payload: dict) -> str:
    """The task of a sub-agent whose context was just compacted ("" when its dispatch names none).

    Its own transcript is there by now and says it for certain; at the start it is not, and
    only the dispatches in its parent's can be compared (``task_context``).
    """
    prompt = _dispatch_in_own_transcript(payload)
    return task_context({"prompt": prompt} if prompt.strip() else payload)[0]


def session_teams(teams_dir: str, session_id: str) -> list:
    """[(team, its member names)] of the teams this session leads, from Claude Code's team files.

    只取**本会话**的团队。旧实现遍历 teams 下的全部目录，把每一个都当"当前团队"注入：CC v2.1.219
    起每个会话都会自建一个 session-<id> 目录，于是 subagent 会同时收到多个会话的团队块
    （2026-07-27 活证：一次注入里并排 4 个"当前团队"，其中 3 个属其它会话）。串台的成员
    名单会误导 subagent 去 SendMessage 一个根本不在自己队里的人。
    判据用 leadSessionId == 本次事件的 session_id —— 这是 CC 自己写进 config.json 的
    权威归属，比目录名（内部 id，与 hook 的 session_id 不同源）可靠。
    """
    teams = []
    if not session_id or not os.path.isdir(teams_dir):
        return teams
    for name in os.listdir(teams_dir):
        try:
            with open(os.path.join(teams_dir, name, "config.json"), encoding="utf-8") as handle:
                config = json.load(handle)
            if config.get("leadSessionId") == session_id and config.get("members"):
                teams.append((name, [str(member.get("name", "?")) for member in config["members"]]))
        except (OSError, ValueError, AttributeError):
            continue
    return teams


# 只留"你推不出来的"：OS 记账约定 + 项目书写规范。
# 安全规则段已删（2026-07-28）：rm -rf/密钥/git add .env 三条既是常识、又有
# 命令落地前的检查（删根/家目录归 CC 原生危险删除保护，密钥与 git add 归
# 服务端守卫 aiteam.services.tool_guard），写进注入纯属重复。
# 汇报格式段已删（2026-07-14 审计 P2）：与方向记忆"完成即汇报"directive
# 重复，且对一次性答题类 agent 是误导（曾致纯答题 agent 附全套汇报样板）。
_RULES = [
    "=== AI Team OS 子Agent环境 ===",
    "",
    "## 记账约定（OS 特有）",
    "- 接任务先 task_memo_read 读历史进展；完成时 task_memo_add(type=summary) 写总结",
    "- 有了可交接的进展（改完一处、跑出验证结果、得出结论）就 task_memo_add 记一笔，"
    "写到接手者能照着续做——上下文随时可能被压缩，落盘是唯一防线",
    "- 研究/调研产出用 report_save 落库，不要 Write 成 .md 文件（直接写不入库、不被追踪）",
    "- 同一方法连续失败 3 次即换路或上报 Leader，不要接着重试",
    "",
    "## 书写规范",
    "- 代码注释用英文；commit 与文档按项目约定的语言",
    "",
]
# 超过这么多行时砍掉团队名单（优先级最低）。上限随方向层配额抬到 100（记忆 v2.1）：方向层
# 允许 3000 字后，条目行数本身就能逼近旧的 60 行阈值，再按旧值裁剪会把团队名单——SendMessage
# 按名寻址的唯一依据——常态性地砍掉。这是配额改轴的连带项，不是放宽注入总量。
_MAX_LINES = 100


def compose(clean, *, agent_name: str, agent_id: str, team_id: str, direction: list, memos: list, teams: list) -> str:
    """The context a sub-agent starts with, from what the caller found (``clean``: hook_core's cleaner)."""
    lines = [*_RULES, *_identity_lines(clean, agent_name, agent_id, team_id), *direction, *_memo_lines(clean, memos)]
    team_lines = []
    for name, members in teams:
        names = ", ".join(clean(member)[:_QUOTE_CHARS] for member in members)
        team_lines += [f"## 当前团队: {clean(name)[:_QUOTE_CHARS]}", f"成员: {names}", ""]
    return "\n".join(lines if len(lines) + len(team_lines) > _MAX_LINES else lines + team_lines)


def opening(payload: dict, task_id: str) -> str:
    """The context of the sub-agent this payload names, its facts asked of the service."""
    core = _hook_core()
    agent_id, team_id = _fetch_identity(payload)
    return compose(
        _load_sanitizer(), agent_name=str(payload.get("agent_type") or ""), agent_id=agent_id, team_id=team_id,
        direction=_direction_memory_lines(), memos=_fetch_recent_task_memos(task_id),
        teams=session_teams(str(core.cc_config_dir() / "teams"), str(payload.get("session_id") or ""))
        if core is not None else [])


def main():
    # Force UTF-8 output on Windows (default is gbk, causes garbled Chinese)
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    sys.stderr.reconfigure(encoding="utf-8")  # type: ignore[union-attr]

    try:
        raw = sys.stdin.buffer.read().decode("utf-8")
        if not raw.strip():
            return
        payload = json.loads(raw)
    except Exception:
        return
    context = opening(payload, task_context(payload)[0])
    output = {"hookSpecificOutput": {"hookEventName": "SubagentStart", "additionalContext": context}}
    sys.stdout.write(json.dumps(output, ensure_ascii=False))


def _main_chain_commands() -> list[str]:
    """The commands this session's main chain runs this script with, when this is the plugin's copy.

    With AI Team OS both a marketplace plugin and a source install, CC fires two
    byte-identical copies of every hook; only the plugin copy defers (CLAUDE_PLUGIN_ROOT
    is set for plugin hooks only, and __file__ lives under it). The main chain is what
    the settings.json of this session's config folder registers under hooks/ai-team-os/;
    the folder comes from hook_core's cc_config_dir, the only name taken from it. Any
    error means no commands, so the hook runs (fail-safe).
    """
    import importlib.util
    import json
    import os
    import sys
    from pathlib import Path
    plugin_root = os.environ.get("CLAUDE_PLUGIN_ROOT", "").strip()
    if not plugin_root:
        return []
    try:
        if Path(plugin_root).resolve() not in Path(__file__).resolve().parents:
            return []
        _core = sys.modules.get("hook_core")
        if _core is None:
            path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hook_core.py")
            spec = importlib.util.spec_from_file_location("hook_core", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _core = sys.modules["hook_core"] = module
        settings = _core.cc_config_dir() / "settings.json"
        registered = json.loads(settings.read_text(encoding="utf-8")).get("hooks", {})
        commands = [str(hook.get("command", "")) for groups in registered.values() for group in groups
                    for hook in group.get("hooks", [])]
    except Exception:
        return []
    name = os.path.basename(__file__)
    return [command for command in commands if "ai-team-os" in command and name in command]


def _yield_if_superseded() -> None:
    """Exit 0 when the main chain covers this hook; a hook it does not register keeps running here."""
    if _main_chain_commands():
        raise SystemExit(0)


if __name__ == "__main__":
    _yield_if_superseded()
    main()
