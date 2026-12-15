#!/usr/bin/env python3
"""UserPromptSubmit hook —— Claude Code 每轮开口前的用户提示出口，兼信道未读徽章。

每轮先向提示账本取数（user_notice.fetch_pending，reader 从 argv 传入）：账本决定这一轮
给用户看哪几行、给模型哪些说明，信道点名（E10）也由账本渲染。项目解析不出来时照常取数，
全局事项与兜底补发不依赖项目，API 只是跳过信道部分。API 不可达时，本会话在 UPS 还没出过
「服务未启动」就本地出一次（resume 与 clear 的启动行不可靠，这是它们的兜底）。

欠什么由会话记录推出（user_notice 的会话记录一节，docs/session-brief-slim-design.md §10.3）：
启动的提示还没取到（冷启动时 MCP 约晚 4 秒才拉起服务）时，这一轮按那次启动的来源取，本轮
自己的提示顺延一轮；简报头或方向记忆不在当前上下文里时，这一轮补上，渲染用
session_bootstrap 的同一份代码。补了启动的提示、上下文里已有简报又没有变化时，只补一句
「服务已就绪」给启动时那句「就绪后补上」一个了结。仍连不上时，启动后宽限期内不出声（启动
已说「正在启动」），过了宽限期才出「服务未启动」；账本或简报连续两次出错时各说一次
（E34、E35），简报随后搁置一会儿再补，从不丢弃。每个请求在 3.5 秒的截止前结束。

API 活着但还是不认账本的旧版本（插件已更新、服务未重启的那段窗口）时，退回下面这条
旧路径，信道徽章照常可用：

每轮开口前查一次"有没有人点名叫我"，有就注入一行，没有就一个字都不输出。
读完调 channel_read_ack 推进水位，下一轮自然算出 0 条，那一行自己消失——不需要任何
"清除提示"的机制。

为什么挂在 UserPromptSubmit 而不是 SessionStart：SessionStart 一个会话只响一次，而
消息是随时来的。实测过一次代价——对端连发 8 条点名消息、其中一条明确在等回执，在
库里躺了半小时无人读，因为这一侧根本不知道有信。

设计取舍，改之前先读：

- **reader 与 project_id 都从 argv 显式传**，绝不嗅探环境。reader 是角色标识
  （leader-cc），不是 session_id：按会话记水位会让每开一个新会话就把历史消息重算成
  未读。project_id 省略时才回落到按 cwd 解析。
- **project 解析不出来就不注入，并且不等于"未读 0"**。这两种状态在界面上长得一样，
  但一个是"没人叫你"，一个是"我不知道该查哪个项目"。后者宁可沉默也不能谎报太平。
- **注入行必须自包含**：把 channel、reader、last_read_at 三个参数都写进去。少任何一个，
  模型调 ack 就会失败或推错水位，结果是同一行每轮重复注入到天荒地老——比没有徽章更
  糟，且没有任何机检抓得到。
- **带摘要不带全文**：只给数字没有去读的动机；给全文则水位永远推不动。
- 异常写固定诊断与调用审计后 exit 0。这是每一轮用户发言都要跑的路径，绝不能挡住人说话。
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import NamedTuple

# 这一轮的预算。查不到就算了，绝不让用户等——徽章迟一轮出现无所谓，卡住一轮很要命。
_TIMEOUT_SECS = 1.5
_MAX_CHANNELS_SHOWN = 3
_EXCERPT_CHARS = 80
# 频道名与发送者名的显示上限。二者都由对端自填，不设限就能用一个超长名字把整行顶爆，
# 把真正要看的 ACK 指引挤出视野。
_IDENT_CHARS = 80


def _get_api_url() -> str:
    """Return current API URL. AITEAM_API_URL env var takes highest priority.

    Then the port file the API writes (hook_core.api_port_file, the same file
    _autostart._save_api_port writes), then 8000. A wrong file name would never
    fail: it would silently fall back to 8000, which is usually right, so every
    test and check passes until the day the API moves to another port.
    """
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


def _api_get(path: str, timeout: float = _TIMEOUT_SECS):
    """GET request to API; return JSON or None."""
    try:
        req = urllib.request.Request(f"{_get_api_url()}{path}", method="GET")
        with _open_api(req, timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def _api_post(path: str, payload: dict, timeout: float = _TIMEOUT_SECS):
    """POST request to API; return JSON or None."""
    try:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            f"{_get_api_url()}{path}",
            data=data,
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with _open_api(req, timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def _read_payload() -> dict:
    """读 hook 的 stdin 载荷；读不到就当空载荷（照常跑，用 cwd 兜底）。"""
    try:
        raw = sys.stdin.buffer.read().decode("utf-8")  # the host sends UTF-8; Windows' default is the ANSI code page
        return json.loads(raw) if raw.strip() else {}
    except Exception:
        return {}


def _resolve_project(explicit: str, cwd: str) -> str:
    """定出该查哪个项目：显式绑定优先，其次按 cwd 归属，都没有返回空串。

    空串的含义是"不知道该查哪个项目"，调用方必须据此**沉默**，不得当成未读 0。
    worktree 目录尤其会走到这一支：归属解析只认精确匹配与子目录前缀，而 worktree 是
    同级目录，两条都不命中。
    """
    if explicit:
        return explicit
    if not cwd:
        return ""
    got = _api_post("/api/context/resolve", {"cwd": cwd, "auto_create": False})
    if not isinstance(got, dict):
        return ""
    # REST 这个端点回的是**扁平** {"project_id": ...}，而同名的 MCP 工具回的是嵌套
    # {"project": {"id": ...}}。照着 MCP 的形状写会永远解析出空串，于是这个 hook 永远
    # 沉默——而沉默正好是它没有未读时的正常表现，单测里也会照同样的错误假设去 mock。
    # 两种形状都认，别再踩一次。
    flat = got.get("project_id")
    if flat:
        return str(flat)
    project = got.get("project") or {}
    if isinstance(project, dict):
        return str(project.get("id") or "")
    return ""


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


# Quoted text goes through the one shared cleaner in hook_core (I24).
_sanitize_inline = _load_sanitizer()


class NotificationError(Exception):
    """Only fixed diagnostic codes may leave the hook."""


def _render(reader: str, data: dict, audit=None) -> str:
    """把未读摘要渲染成注入行；无未读返回空串。

    ACK 指引里 last_read_at **刻意不预填具体时间戳**。手边唯一现成的值是 latest_at
    （最新一条的时刻），可它代表的是"全部读完了"；调用方分页只取回前 N 条时照填，
    没读到的那些会被一起标成已读，从此再不提示，且没有任何机检抓得到。留成占位符，
    强制调用方回看自己真正读到了哪一条。
    """
    if not isinstance(data, dict):
        raise NotificationError("invalid_response")
    channels, total = data.get("channels"), data.get("total")
    if not isinstance(channels, list) or type(total) is not int or total < 0:
        raise NotificationError("invalid_response")
    if bool(total) != bool(channels):
        raise NotificationError("invalid_response")
    if not total:
        if data.get("truncated"):
            raise NotificationError("unread_scan_incomplete")
        return ""

    project_id = data.get("project_id", "")
    reader_arg = json.dumps(str(reader))
    project_arg = json.dumps(str(project_id))
    total = _sanitize_inline(str(total))[:_IDENT_CHARS]
    lines = [f"[信道未读] {total} 条消息点名 {reader}，对方在等你，读完记得清零："]
    valid = []
    failed = 0
    latest = ""
    for entry in channels:
        try:
            if not isinstance(entry, dict):
                raise NotificationError("invalid_response")
            if not isinstance(entry.get("channel"), str) or not entry["channel"]:
                raise NotificationError("invalid_response")
            if type(entry.get("count")) is not int or entry["count"] <= 0:
                raise NotificationError("invalid_response")
            for key in ("latest_sender", "latest_excerpt", "latest_at"):
                if not isinstance(entry.get(key), str):
                    raise NotificationError("invalid_response")
            rendered = []
            # channel 与 sender 同样不可信：sender 是发送方自填的自由文本，塞进换行就能
            # 撑开提示块、伪造出额外的"提示行"。只清洗 excerpt 会留下这条更宽的路。
            channel = _sanitize_inline(str(entry.get("channel", "?")))
            # Keep the operation target intact; only the display label is shortened.
            channel_label = channel[:_IDENT_CHARS]
            channel_arg = json.dumps(channel)
            count = _sanitize_inline(str(entry.get("count", 0)))[:_IDENT_CHARS]
            sender = _sanitize_inline(str(entry.get("latest_sender", "?")))[:_IDENT_CHARS]
            excerpt = _sanitize_inline(str(entry.get("latest_excerpt", "")))[:_EXCERPT_CHARS]
            sender_display = json.dumps(sender, ensure_ascii=False)
            excerpt_display = json.dumps(excerpt, ensure_ascii=False)
            rendered.append(
                f'  · {channel_label} — {sender_display}（{count} 条）：{excerpt_display}'
            )
            rendered.append(
                f'    读: channel_read(channel={channel_arg})　'
                f'清零: channel_read_ack(channel={channel_arg}, reader={reader_arg}, '
                f'project_id={project_arg}, last_read_at=<你实际读到的最后一条的 created_at>)'
            )
            if not valid:
                # The unread endpoint lists channels from newest to oldest.
                latest = f"{sender_display} 在 {channel_label}"
            valid.append(rendered)
        except Exception:
            failed += 1
    if len(valid) > 1 and not failed:
        lines[0] = f"[信道未读] {len(valid)} 个频道有人点名 {reader}（共 {total} 条，最新是 {latest}），读完记得清零："
    for rendered in valid[:_MAX_CHANNELS_SHOWN]:
        lines.extend(rendered)
    hidden = len(valid) - _MAX_CHANNELS_SHOWN
    if hidden > 0:
        lines.append(f"  · 另有 {hidden} 个频道有未读，用 channel_unread 查全部")
    if failed:
        if audit is not None:
            audit.update(render_failed=failed)
        sys.stderr.write(f"[AI Team OS] 渲染失败 {failed} 项 reason=render_partial_failure\n")
        lines[0] += f" [渲染失败 {failed} 项，坏频道摘要已省略；请用channel_unread重新查询]"
    if data.get("truncated"):
        lines.append("  · 命中扫描上限，实际条数只多不少")
    return "\n".join(lines)


# The notice fetch of an ordinary prompt; the legacy fallback below shares the budget.
_PENDING_TIMEOUT_SECS = 1.2
# Where a startup line counts as seen: resume and clear starts may not show it.
_API_DOWN_SEEN_EVENTS = ("UserPromptSubmit", "SessionStart:startup")
# What a start still owes is fetched as that start fetches it. Everything this
# prompt asks for has until this long after the hook began (the host allows 5s);
# what has not arrived by then counts as an error (docs/session-brief-slim-design.md §10.3.8).
_OWED_FETCH_TIMEOUT_SECS = 2.0
_OWED_DEADLINE_SECS = 3.5


def _user_notice():
    """Load the shared notice module next to this file; None if it cannot load."""
    module = sys.modules.get("user_notice")
    if module is not None:
        return module
    try:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "user_notice.py")
        spec = importlib.util.spec_from_file_location("user_notice", path)
        module = importlib.util.module_from_spec(spec)
        sys.modules["user_notice"] = module
        spec.loader.exec_module(module)
        return module
    except Exception:
        sys.modules.pop("user_notice", None)
        return None


def _session_bootstrap():
    """Load the start hook next to this file, which builds the briefing; None if it cannot load."""
    module = sys.modules.get("session_bootstrap")
    if module is not None:
        return module
    try:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "session_bootstrap.py")
        spec = importlib.util.spec_from_file_location("session_bootstrap", path)
        module = importlib.util.module_from_spec(spec)
        sys.modules["session_bootstrap"] = module
        spec.loader.exec_module(module)
        return module
    except Exception:
        sys.modules.pop("session_bootstrap", None)
        return None


def _joined(*parts: str) -> str:
    return "\n".join(part for part in parts if part)


def _in_background(fn, *args, **kwargs):
    """Start ``fn`` in a daemon thread; ``_arrived`` collects it by a deadline."""
    box: list = []
    worker = threading.Thread(target=lambda: box.append(fn(*args, **kwargs)), daemon=True)
    worker.start()
    return worker, box


def _arrived(job, deadline: float, late=None):
    """What ``job`` returned, or ``late`` when it has not finished (or raised) by ``deadline`` (monotonic)."""
    worker, box = job
    worker.join(max(0.0, deadline - time.monotonic()))
    return box[0] if box else late


class _BriefFetch(NamedTuple):
    """What this prompt fetched for the brief: R (locate), then M (memories) and T (task-wall counts)."""

    place: object = None
    located: str = "not_tried"
    memory_lines: list | None = None
    memories: str = "not_tried"
    digest: object = None


def _fetch_brief(notice, start, cwd: str, record, deadline: float) -> _BriefFetch:
    """Locate this session, then fetch its memories and, when the head is owed, the counts, by ``deadline``."""
    place, located = start.locate(notice, cwd)
    if place is None:
        return _BriefFetch(located=located)
    memories = _in_background(start.fetch_memories, notice, place)
    counts = (_in_background(start.fetch_counts, notice, place)
              if notice.head_owed(notice.PROMPT, record, place.project_id) else None)
    memory_lines, memory_result = _arrived(memories, deadline, (None, notice.ERROR))
    digest = _arrived(counts, deadline) if counts is not None else None
    return _BriefFetch(place, located, memory_lines, memory_result, digest)


def _legacy_badge(reader: str, explicit_project: str, cwd: str, audit) -> tuple[str, str, Exception | None]:
    """The pre-ledger badge, its audit reason, and the exception when it could not be shown."""
    try:
        return (*_legacy_unread(reader, explicit_project, cwd, audit), None)
    except Exception as error:
        return "", "", error


def _deliver(notice, start, payload: dict, cwd: str, audit, reader: str, explicit_project: str) -> str:
    """This prompt's output: its own notices, or what a start still owes, and the brief while it is owed.

    A prompt that finds something owed and nobody delivering it (user_notice.begin_prompt)
    delivers it: an owed start's notices are fetched as that start would have (this
    prompt's own wait one prompt), the brief as decide says. Every request ends by
    the deadline. An API that refuses stays quiet within the starting grace (the
    start said it is starting), then E01; the ledger failing, or the brief, twice
    across prompts adds E34 or E35. An older API without the ledger keeps the
    channel badge. Returns the audit reason, named as the Codex entry names it.
    """
    deadline = time.monotonic() + _OWED_DEADLINE_SECS
    session_id = str(payload.get("session_id") or "")
    opening = notice.begin_prompt("cc", session_id)
    owed_start = opening.record.start if opening.owner else None
    if owed_start is not None:
        ledger = _in_background(notice.fetch_ledger, "cc", "SessionStart", owed_start["source"], payload,
                                timeout=_OWED_FETCH_TIMEOUT_SECS, deadline=deadline)
    else:
        ledger = _in_background(notice.fetch_ledger, "cc", "UserPromptSubmit", "", payload, reader=reader,
                                project_id=explicit_project, timeout=_PENDING_TIMEOUT_SECS, deadline=deadline)
    owes_brief = start is not None and opening.owner and notice.owes_brief(
        "cc", opening.record, opening.t0, prompt=True)
    brief = _in_background(_fetch_brief, notice, start, cwd, opening.record, deadline) if owes_brief else None
    pending, reason = _arrived(ledger, deadline, (None, "timeout"))
    if reason == notice.CONTRACT_REFUSED:
        emitted = notice.emit_contract_refusal("cc", "UserPromptSubmit", payload, opening, pending)
        audit.update(output_chars=int(emitted))
        return reason
    legacy = (_in_background(_legacy_badge, reader, explicit_project, cwd, audit)
              if reason in ("unsupported", "error") else None)
    got = _arrived(brief, deadline, _BriefFetch(located=notice.ERROR)) if brief is not None else _BriefFetch()
    badge, badge_reason, badge_error = (_arrived(legacy, deadline, ("", "http_deadline_exceeded", None))
                                        if legacy else ("", "", None))

    fetched = notice.Fetched.of(
        reason, start_source=owed_start["source"] if owed_start else "", located=got.located,
        memories=got.memories, memory_lines=got.memory_lines,
        project=got.place.project_id if got.place is not None else None,
    )
    plan = notice.decide("cc", notice.PROMPT, opening, fetched,
                         gen_same=not owes_brief or notice.same_context("cc", session_id, opening))
    context = start.brief_text(notice, got.place, plan.send, got.memory_lines, got.digest) if owes_brief else ""
    local = [notice.claim_local(entry, {}, host="cc", session_id=session_id, cwd=cwd,
                                event="UserPromptSubmit", key=entry) for entry in plan.lines]
    down = reason == "unreachable"
    quiet = down and notice.still_starting(opening.record.start)
    if down and not quiet:
        local.append(_api_down(notice, payload, cwd))
    local = [line for line in local if line]
    user_text = _joined(pending.user_text if pending else "", *(line for line, _note in local))
    model_text = _joined(context, notice.OWED_NOTHING_NEW if plan.nothing_new else "",
                         pending.model_text if pending else "", *(note for _line, note in local))
    if badge and not (user_text or model_text):  # the pre-ledger badge alone keeps its plain form
        emitted = _print_badge(badge)
    else:
        emitted = notice.emit("cc", "UserPromptSubmit", user_text=user_text, model_text=_joined(model_text, badge),
                              delivery_ids=pending.delivery_ids if pending else None)
    audit.update(output_chars=int(emitted))
    notice.finish("cc", session_id, notice.settle("cc", notice.PROMPT, opening, fetched, plan,
                                                  delivered=emitted.delivered))
    if down:
        return "api_starting" if quiet else "api_unreachable"
    if context or plan.nothing_new:
        return "owed_start_delivered"
    if emitted:
        return "notification_emitted"
    if badge_error is not None:
        raise badge_error  # main says why, as when the badge was the whole hook
    if badge_reason:
        return badge_reason
    return "http_deadline_exceeded" if reason in ("timeout", "reset") else "no_notice"


def _print_badge(badge: str):
    """Print the pre-ledger badge as that path always did; an emit result for the record."""
    notice = _user_notice()
    try:
        print(badge)
        return notice.Emitted(len(badge) + 1, "written")
    except Exception:
        return notice.Emitted(0, "failed")


def _api_down(notice, payload: dict, cwd: str) -> tuple | None:
    """E01 once per session, unless a reliable start already showed it: (user line, model note), else None."""
    got = notice.claim_local("api_down", {}, host="cc",
                             session_id=str(payload.get("session_id") or ""), cwd=cwd,
                             event="UserPromptSubmit", key="api_down",
                             events=_API_DOWN_SEEN_EVENTS)
    notice.mark_api_down("cc")
    return got


def _legacy_unread(reader: str, explicit_project: str, cwd: str, audit=None) -> tuple[str, str]:
    """The pre-ledger badge, for an API that does not know /api/notices/pending yet: (text, audit reason)."""
    if not reader:
        raise NotificationError("missing_reader")
    if audit is not None:
        audit.update(stage="resolve_project")
    project_id = _resolve_project(explicit_project, cwd)
    if not project_id:
        raise NotificationError("missing_project_binding")

    query = urllib.parse.urlencode({"reader": reader, "project_id": project_id})
    if audit is not None:
        audit.update(stage="query_unread", resolved_project_id=project_id)
    got = _api_get(f"/api/channels/unread?{query}")
    if not isinstance(got, dict):
        raise NotificationError("unread_request_failed")
    if audit is not None:
        audit.update(stage="render")
    data = got.get("data")
    if isinstance(data, dict) and (
        data.get("reader") != reader or data.get("project_id") != project_id
    ):
        raise NotificationError("response_identity_mismatch")
    rendered = _render(reader, data, audit)
    return rendered, "notification_emitted" if rendered else "no_unread"


def _run(audit) -> str:
    """Show what the notice ledger picks for this turn; return the audit reason."""
    reader = (sys.argv[1] if len(sys.argv) > 1 else "").strip()
    explicit_project = (sys.argv[2] if len(sys.argv) > 2 else "").strip()
    audit.update(reader=reader or None, stage="read_stdin")
    payload = _read_payload()
    if not isinstance(payload, dict):
        raise NotificationError("invalid_payload")
    cwd = str(payload.get("cwd") or os.getcwd())
    notice = _user_notice()
    if notice is None:
        rendered, reason = _legacy_unread(reader, explicit_project, cwd, audit)
        if rendered:
            print(rendered)
            audit.update(output_chars=len(rendered) + 1)
        return reason
    # The service may outlive its plugin. Never revive that plugin's briefing
    # (including an owed start) or ledger notes that assume its MCP tools exist.
    start = _session_bootstrap()
    if start is not None:
        orphan = start._orphan_notice(notice, payload, "", event="UserPromptSubmit")
        if orphan is not None:
            count = notice.emit("cc", "UserPromptSubmit", user_text=orphan[0], model_text=orphan[1])
            audit.update(output_chars=int(count))
            return "notification_emitted" if count else "no_notice"
    # A data directory migration has the service stopped on purpose: no API call,
    # one line per session saying so (docs/config-dir-compat-design.md §4.1 gate 2).
    core = _hook_core()
    lock = core.migration_lock() if core is not None else None
    if lock is not None:
        got = notice.claim_local(
            "data_dir_migrating", core.migration_notice_params(lock), host="cc",
            session_id=str(payload.get("session_id") or ""), cwd=cwd, event="UserPromptSubmit",
            key="data_dir_migrating",
        )
        count = notice.emit("cc", "UserPromptSubmit", user_text=got[0], model_text=got[1]) if got else 0
        audit.update(output_chars=int(count))
        return "data_dir_migrating"
    audit.update(stage="fetch_pending")
    return _deliver(notice, start, payload, cwd, audit, reader, explicit_project)


class _NoAudit:
    """Stand-in when hook_core cannot load: the notices still go out, nothing is recorded."""

    def __init__(self) -> None:
        self.metadata: dict = {}

    def update(self, **values) -> None:
        self.metadata.update(values)

    def record(self, event: str, reason: str, output_chars: int = 0) -> None:
        pass


def _new_audit():
    """The shared invocation audit (state directory for cc), or the stand-in. Never raises."""
    try:
        return _hook_core().InvocationAudit(host="cc")
    except Exception:
        return _NoAudit()


def _diagnose(reason: str, stage: object) -> None:
    """One fixed stderr line; only a failure while rendering is called a render failure."""
    if stage == "render":
        sys.stderr.write(f"[AI Team OS] 渲染失败 1 项 reason={reason}\n")
    else:
        sys.stderr.write(f"[AI Team OS] 未读提示失败 reason={reason}\n")


def main() -> None:
    """A failed invocation must remain distinguishable from an empty unread scan."""
    if hasattr(sys.stdout, "reconfigure"):  # the host reads UTF-8; Windows' default is the ANSI code page
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    audit = _new_audit()
    audit.record("started", "started")
    reason = "unread_request_failed"
    try:
        reason = _run(audit)
        if audit.metadata.get("render_failed"):
            reason = "render_partial_failure"
        audit.update(stage="complete")
    except NotificationError as error:
        reason = str(error)
        _diagnose(reason, audit.metadata.get("stage"))
    except Exception:
        reason = "unread_request_failed"
        _diagnose(reason, audit.metadata.get("stage"))
    finally:
        audit.record("outcome", reason, audit.metadata.get("output_chars", 0))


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
    # A fetch past its deadline may still be running: the shared core ends the process with no teardown
    # (hook_core.run_and_exit). Without the core the interpreter ends it and that fetch is not joined: it reads
    # through plain urlopen, which a dripping reply keeps alive, so it may still race the teardown.
    _core = _hook_core()
    if _core is None:
        main()
    else:
        _core.run_and_exit(main)
