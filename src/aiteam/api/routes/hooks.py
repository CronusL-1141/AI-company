"""AI Team OS — Hooks bridge API routes.

Receives Claude Code Hook events and translates them into OS system operations via HookTranslator.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from aiteam.api import background_jobs, cc_config_scope, cc_hook_adapter, cc_tool_followups, cc_tool_guard, hook_ingest
from aiteam.api import request_ledger as request_ledger_module
from aiteam.api.account_monitor_lifecycle import get_usage_recorder
from aiteam.api.contract import declared_answer
from aiteam.api.deps import get_hook_translator, get_repository
from aiteam.api.hook_copies import HookEntry
from aiteam.api.hook_translator import CODEX_UNREAD_CAPABLE, HOOK_REPLAY_FIELD, HookTranslator
from aiteam.api.middleware import database_slot, note_hook_ingest
from aiteam.clock import utc_now
from aiteam.hooks import agent_watermark, workflow_reminder
from aiteam.paths import DEFAULT_DATA_DIR
from aiteam.services.codex_usage_recorder import CodexUsageRecorder
from aiteam.services.tool_guard.verdicts import Limit
from aiteam.storage.repository import StorageRepository
from aiteam.sync.surface import route_surface
from aiteam.text_safety import clean_text
from aiteam.types import ClaudeHookOutput, HarnessId, HookEventAnswer, RouteSurface, SurrogateTolerantBody

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/hooks", tags=["hooks"])
# Sync face of these routes (aiteam.sync.surface): Hook events are handled by the node the session runs on.
ROUTE_SURFACE = RouteSurface.session()

# ---------------------------------------------------------------------------
# Denial classification types
# ---------------------------------------------------------------------------

DenialCategory = Literal[
    "recoverable_with_retry",
    "recoverable_with_workaround",
    "needs_user_approval",
    "permanent_denial",
]

# Dangerous Bash patterns that need user approval
_DANGEROUS_BASH_PATTERNS = [
    r"rm\s+-[a-z]*r[a-z]*\s+[/~]",  # rm -rf / or rm -rf ~
    r"git\s+push\s+.*--force",        # git push --force
    r"git\s+push\s+.*-f\b",           # git push -f
    r"git\s+reset\s+--hard",          # git reset --hard
    r"git\s+checkout\s+\.",           # git checkout .
    r"rm\s+-rf\s+\.",                 # rm -rf .
    r":\s*>\s*/dev/",                 # redirect to /dev/ devices
    r"dd\s+if=",                      # dd block writes
    r"mkfs\.",                        # filesystem formatting
]

_TRANSIENT_PATTERNS = ["temporary", "rate limit", "transient", "try again"]
_PATH_OUTSIDE_PATTERNS = [
    "outside the project",
    "outside project",
    "not in allowed",
    "path not allowed",
    "additionaldirectories",
]
_REPORT_WRITE_PATTERNS = [
    r"\.claude[/\\]data[/\\]",
    # The data directory's own folder name, taken from the one spelling (aiteam.paths).
    r"[/\\]" + re.escape(os.path.basename(DEFAULT_DATA_DIR)) + r"[/\\]",
    r"reports?[/\\]\d",
]


def _matches_any_str(text: str, patterns: list[str]) -> bool:
    text_lower = text.lower()
    return any(p in text_lower for p in patterns)


def _matches_any_re(text: str, patterns: list[str]) -> bool:
    return any(re.search(p, text, re.IGNORECASE) for p in patterns)


def _classify_denial(tool_name: str, tool_input: dict, reason: str) -> tuple[DenialCategory, str, str]:
    """Classify a permission denial into one of 4 action categories.

    Returns (category, hint, additional_context).
    """
    # Transient / rate-limit → retry once
    if _matches_any_str(reason, _TRANSIENT_PATTERNS):
        return (
            "recoverable_with_retry",
            "This looks like a transient denial — retrying automatically.",
            "",
        )

    # Write to .claude/data/... or report paths → use report_save instead
    if tool_name in ("Write", "Edit"):
        file_path = tool_input.get("file_path", tool_input.get("path", ""))
        if _matches_any_re(file_path, _REPORT_WRITE_PATTERNS):
            return (
                "recoverable_with_workaround",
                "Use the report_save MCP tool instead of writing directly to the OS data directory or report paths.",
                (
                    "Direct writes to OS data/report directories are blocked. "
                    "Call report_save(author=..., topic=..., content=..., report_type=...) to save reports."
                ),
            )

    # Bash dangerous commands → needs user approval
    if tool_name == "Bash":
        command = tool_input.get("command", "") if isinstance(tool_input, dict) else ""
        if _matches_any_re(command, _DANGEROUS_BASH_PATTERNS):
            return (
                "needs_user_approval",
                "This command requires explicit user approval. Create a briefing to request it.",
                (
                    f"Dangerous Bash command blocked: {reason}. "
                    "Do NOT retry. If this action is necessary, create a briefing for the user."
                ),
            )
        # Non-dangerous Bash denial
        return (
            "needs_user_approval",
            "Bash command was denied. Consider a safer alternative or request user approval.",
            f"Bash denied: {reason}.",
        )

    # Path outside project → needs user approval
    if _matches_any_str(reason, _PATH_OUTSIDE_PATTERNS):
        return (
            "needs_user_approval",
            "Path is outside allowed project directories. Request user to add it to additionalDirectories.",
            (
                "Access denied: path is outside the project root. "
                "Leader has been notified. Ask the user to extend additionalDirectories if access is needed."
            ),
        )

    # Unknown / unclassified
    return (
        "permanent_denial",
        "",
        f"Permission denied with no known recovery path: {reason}",
    )


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class HookEventPayload(SurrogateTolerantBody):
    """Claude Code Hook event payload schema."""

    hook_event_name: str = Field(default="", max_length=50)
    session_id: str = Field(default="", max_length=200)
    agent_id: str = Field(default="", max_length=200)
    agent_type: str = Field(default="", max_length=200)
    tool_name: str = Field(default="", max_length=100)
    tool_input: dict = Field(default_factory=dict)
    tool_output: dict = Field(default_factory=dict)
    cwd: str = Field(default="", max_length=4096)
    cc_team_name: str = Field(default="", max_length=200)

    model_config = ConfigDict(extra="allow")

    @model_validator(mode="after")
    def _clean_names(self) -> HookEventPayload:
        """The names the host hands over, cleaned once, here, with the single-line rule.

        An agent name or team name is stored and then looked up by name again (the
        next SubagentStart, SubagentStop, whoami, meeting and memo attribution). The
        API's own write routes clean names on the way in, so the hook entry must too,
        and before anything else reads the payload: a lookup that compared a raw
        name with a cleaned one would miss and create a duplicate row.
        """
        self.agent_type = clean_text(self.agent_type)
        self.cc_team_name = clean_text(self.cc_team_name)
        extra = self.model_extra if self.model_extra is not None else {}
        for key in ("teammate_name", "team_name"):  # TeammateIdle names the agent and team
            if isinstance(extra.get(key), str):
                extra[key] = clean_text(extra[key])
        observation = extra.get("codex_observation")
        if isinstance(observation, dict):
            cleaned = dict(observation)
            for key in ("agent_name", "agent_role"):
                if isinstance(cleaned.get(key), str):
                    cleaned[key] = clean_text(cleaned[key])
            extra["codex_observation"] = cleaned
        return self

    def event(self) -> dict:
        """The event as the translator takes it.

        A tool_input the host left out stays out: "no arguments seen" is not "called
        with none" (a channel_identity completion then settles from its start's).
        """
        return self.model_dump(exclude=None if "tool_input" in self.model_fields_set else {"tool_input"})


class DiagnoseDenialRequest(SurrogateTolerantBody):
    """Payload for classifying a PermissionDenied event."""

    tool_name: str = Field(default="", max_length=100)
    tool_input: dict = Field(default_factory=dict)
    reason: str = Field(default="", max_length=2000)


class DiagnoseDenialResponse(BaseModel):
    """Classification result for a PermissionDenied event."""

    category: DenialCategory
    hint: str = ""
    additional_context: str = ""


# ---------------------------------------------------------------------------
# Raw payload recorder (diff-test corpus capture)
# ---------------------------------------------------------------------------

# 录制开关：置成一个 jsonl 路径，服务端就把每条 hook 请求体原样追加一行。
# 用途是给零漂移差分测试采真机语料——在服务端录，既不改用户 settings.json，也不
# 用给 hook 挂 wrapper，录下来的就是 hook 实际发出的那份 body。
# 默认不置位，此时本模块除一次 os.environ 读取外不做任何额外动作。
HOOK_RAW_DUMP_ENV = "AITEAM_HOOK_RAW_DUMP"


def _dump_raw_hook_payload(dump_path: str, data: dict) -> None:
    """Append one hook payload to the capture file, verbatim, as a JSONL line.

    原样落盘：不脱敏、不排序、不改 ``data``（脱敏是采集之后的独立一步，这里动一下
    手，语料就不是真机那份了）。

    录制是旁路，任何失败都吞掉：接收端在开关置位与不置位两种形态下的返回必须
    逐字节相同，否则这份语料反过来证明不了"零漂移"。
    """
    try:
        parent = os.path.dirname(dump_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        line = json.dumps(data, ensure_ascii=False, default=str)
        with open(dump_path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:  # noqa: BLE001 - recording must never change the response
        logger.warning("hook raw dump failed: %s", dump_path, exc_info=True)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@router.post("/event", **declared_answer(HookEventAnswer))
async def receive_hook_event(
    payload: HookEventPayload,
    request: Request,
    translator: HookTranslator = Depends(get_hook_translator),
    recorder: CodexUsageRecorder | None = Depends(get_usage_recorder),
) -> dict:
    """Unified receiver for Claude Code hook events.

    Receives various CC hook event payloads and auto-syncs to OS system:
    - SubagentStart/Stop: Agent status sync
    - PreToolUse/PostToolUse: Tool usage tracking
    - SessionStart/End: Session lifecycle management and reconciliation

    ``AITEAM_HOOK_RAW_DUMP`` 置位时先把请求体原样录一行再照常处理（见
    ``_dump_raw_hook_payload``）；不置位时行为与录制上线前完全一致。

    入口 guardrail 不扫本路由的请求体，只守大小上限（``middleware._UNSCANNED_ROUTES``）。

    一个事件的全部写入与它的回执在同一个事务里提交。带 ``tool_use_id`` 的事件按
    (session_id, hook_event_name, tool_use_id) 去重：重投只回首投的响应，不再处理一遍
    （见 ``hook_receipts``）。

    带 ``_hook_replay`` 标记的是客户端补投：去重键不看它；处理语义见
    ``hook_translator.HOOK_REPLAY_FIELD``；计数经 ``middleware.note_hook_ingest`` 进进程计数
    与请求账本（重启不丢，``GET /api/hooks/ingest-stats`` 可读）。
    """
    data = payload.event()
    dump_path = os.environ.get(HOOK_RAW_DUMP_ENV, "")
    if dump_path:
        # What is recorded is the validated payload, after SurrogateTolerantBody has
        # replaced any lone surrogate with U+FFFD: for that one input the line differs
        # from the bytes the hook sent. Every other payload is recorded as sent.
        _dump_raw_hook_payload(dump_path, data)
    # Only a sender that can display the live reply may consume a reminder.
    data.pop(CODEX_UNREAD_CAPABLE, None)
    if request.headers.get("X-Aiteam-Codex-Unread") == "1":
        data[CODEX_UNREAD_CAPABLE] = True
    replayed = isinstance(data.get(HOOK_REPLAY_FIELD), dict)
    if recorder is not None and data.get("harness") == HarnessId.CODEX:
        # Whatever becomes of the event itself, its session is writing to this log.
        if isinstance(log := data.get("transcript_path"), str) and log:
            recorder.mark(log)
    folder = await hook_ingest.folder_of(data)
    with cc_config_scope.bound(folder):
        result = await hook_ingest.take(data, HookEntry.SCRIPT, translator, folder)
    if replayed:
        note_hook_ingest("replayed")
        if isinstance(result, dict) and result.get("duplicate") is True:
            note_hook_ingest("replay_duplicate")
        elif isinstance(result, dict) and result.get("reason") == "replay_unsupported_event":
            note_hook_ingest("replay_skipped")
    return result


@router.post("/cc", **declared_answer(ClaudeHookOutput))
async def receive_claude_code_hook(
    request: Request,
    translator: HookTranslator = Depends(get_hook_translator),
) -> dict:
    """Claude Code posts these events itself: the raw payload in, the hook's output back.

    Which events and why no process runs for them: ``aiteam.hooks.http_hooks``. The
    payload becomes the event ``/api/hooks/event`` receives (``cc_hook_adapter``) and is
    handled the same way, without a receipt. Whatever goes wrong is logged and counted
    ("failed" in ``GET /api/hooks/ingest-stats``), and the answer is still an empty
    object: an error status would only put a red line in the user's session.

    A tool about to run is judged first and foremost (``cc_tool_guard``): see ``_before_a_tool``.
    """
    payload = await _raw_payload(request)
    if payload is None:
        return {}
    if payload["hook_event_name"] == cc_tool_guard.EVENT:
        return await _before_a_tool(payload, request, translator)
    with _counted("database"):
        async with database_slot(request):
            return await _received(payload, request, translator)
    return {}


# How long an answer about a tool waits for the event to be on record, from its arrival. The
# next event of the call then finds it there; a database that is slower is not waited for.
_RECORD_WAIT_S = 4.0
_recording: set[asyncio.Task[None]] = set()


async def _before_a_tool(payload: dict, request: Request, translator: HookTranslator) -> dict:
    """Judge the tool call and record it, side by side: a busy database must not hold up the judgement."""
    loop = asyncio.get_running_loop()
    arrived = loop.time()
    folder = await hook_ingest.folder_of(payload)
    output: dict = {}
    with cc_config_scope.bound(folder):
        recording = asyncio.create_task(_record(payload, request, translator, folder))
        _recording.add(recording)  # it may outlive this request, and the loop keeps no hold of it
        recording.add_done_callback(_recording.discard)
        with _counted("tool guard"):
            output = await cc_tool_guard.answer(payload, request.app)
    await asyncio.wait({recording}, timeout=max(0.0, arrived + _RECORD_WAIT_S - loop.time()))
    return output


async def _record(payload: dict, request: Request, translator: HookTranslator, folder: Path | None) -> None:
    with _counted(payload["hook_event_name"]):
        async with database_slot(request):
            await _take(payload, translator, folder)


async def _take(payload: dict, translator: HookTranslator, folder: Path | None) -> dict | None:
    """Handle the payload as the event the forwarding script used to send; None when there is nothing to record."""
    event = await asyncio.to_thread(cc_hook_adapter.normalize, payload)
    if event is None:
        return None
    data = HookEventPayload.model_validate(event).event()
    return await hook_ingest.take(data, HookEntry.HTTP, translator, folder)


async def _received(payload: dict, request: Request, translator: HookTranslator) -> dict:
    """Record an event that is not about a tool to come, and say what there is to say about it."""
    event_name = payload["hook_event_name"]
    folder = await hook_ingest.folder_of(payload)
    said, taken = agent_watermark.SILENT, None
    with cc_config_scope.bound(folder):
        with _counted(event_name):
            taken = await _take(payload, translator, folder)
        if event_name == "PostToolUse" and taken is not hook_ingest.COPY:
            with _counted("watermark"):
                said = await cc_tool_followups.watermark(payload)
            with _counted("deep review link"):
                await cc_tool_followups.link_deep_review(payload, request.app)
    return cc_hook_adapter.render(event_name, said.user, said.model)


@router.post("/cc/guard", **declared_answer(ClaudeHookOutput))
async def judge_tool_call(
    request: Request,
    answer_within: float = Query(workflow_reminder.ANSWER_S, gt=0, le=workflow_reminder.ANSWER_S),
) -> dict:
    """Judge a tool call for a session that still runs the guard as a process (``hooks/workflow_reminder.py``).

    The raw payload in, the hook's output back, as ``/api/hooks/cc`` answers it; nothing is
    recorded, that session's own forwarding script sends the event. Kept for one release.
    """
    payload = await _raw_payload(request)
    output: dict = {}
    if payload is not None:
        with _counted("tool guard"), cc_config_scope.bound(await hook_ingest.folder_of(payload)):
            output = await cc_tool_guard.answer(payload, request.app, Limit(workflow_reminder.HOST_S, answer_within))
    return output


async def _raw_payload(request: Request) -> dict | None:
    """The payload Claude Code sent, or None (logged and counted) when it is not one."""
    with _counted("payload"):
        payload = json.loads(await request.body())
        if isinstance(payload, dict) and isinstance(payload.get("hook_event_name"), str):
            return payload
        raise ValueError("not a hook payload: no hook_event_name")
    return None


@contextmanager
def _counted(step: str) -> Iterator[None]:
    """One step of handling an event Claude Code posted: a failure is logged and counted, the next step runs."""
    try:
        yield
    except Exception:  # noqa: BLE001 - the tool call must not wait for or report OS trouble
        total = note_hook_ingest("failed")
        logger.exception("Claude Code hook: %s failed (total %d)", step, total)


@router.post("/diagnose_denial", response_model=DiagnoseDenialResponse)
@route_surface(RouteSurface.local())
async def diagnose_denial(payload: DiagnoseDenialRequest) -> DiagnoseDenialResponse:
    """Classify a permission denial into one of 4 action categories.

    Categories:
    - recoverable_with_retry: transient issue, safe to retry once
    - recoverable_with_workaround: use an alternative tool/approach
    - needs_user_approval: requires explicit user decision
    - permanent_denial: no known recovery path, log and move on
    """
    category, hint, additional_context = _classify_denial(
        tool_name=payload.tool_name,
        tool_input=payload.tool_input,
        reason=payload.reason,
    )
    return DiagnoseDenialResponse(
        category=category,
        hint=hint,
        additional_context=additional_context,
    )


@router.get("/ingest-stats")
@route_surface(RouteSurface.local())
async def hook_ingest_stats_view(
    hours: int = Query(24, ge=1, le=168),
    repo: StorageRepository = Depends(get_repository),
) -> dict:
    """Hook ingest outcomes no access log shows (lost receipts, lost bodies, slow requests).

    Sums the hourly request-ledger rollups of the window, which outlive restarts,
    plus what this process has not rolled up yet. Read by os_health_check.
    """
    since = utc_now() - timedelta(hours=hours)
    rollups = await repo.list_event_data_since(
        request_ledger_module.ROLLUP_EVENT, since - timedelta(hours=1),
    )
    summary = request_ledger_module.summarize_hook_ingest(
        rollups, request_ledger_module.request_ledger, since,
    )
    return {"success": True, "window_hours": hours, **summary}


@router.get("/background-jobs")
@route_surface(RouteSurface.local())
async def list_background_jobs(root_path: str = "", in_flight_only: bool = True) -> dict:
    """CC 的 `--bg` 后台会话现状（文件真相源直读，零注册依赖）。

    这类会话不经任何 hook 注册进 OS，可以在前台窗口关掉之后继续跑——不看这里，
    项目摘要会说"没人在干活"，而实际上有 daemon 在跑。
    """
    jobs = (
        background_jobs.in_flight_jobs(root_path)
        if in_flight_only
        else background_jobs.read_jobs()
    )
    return {"success": True, "total": len(jobs), "data": background_jobs.as_dicts(jobs)}
