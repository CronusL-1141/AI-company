"""AI Team OS — Hooks bridge API routes.

Receives Claude Code Hook events and translates them into OS system operations via HookTranslator.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from aiteam.api import (
    background_jobs,
    cc_config_scope,
    cc_hook_adapter,
    cc_tool_followups,
    cc_tool_guard,
    cc_turns,
    hook_ingest,
)
from aiteam.api import request_ledger as request_ledger_module
from aiteam.api.account_monitor_lifecycle import get_usage_recorder
from aiteam.api.contract import declared_answer
from aiteam.api.deps import get_hook_translator, get_repository
from aiteam.api.hook_copies import HookEntry
from aiteam.api.hook_translator import CODEX_UNREAD_CAPABLE, HOOK_REPLAY_FIELD, HookTranslator
from aiteam.api.middleware import database_slot, note_hook_ingest, when_out
from aiteam.api.turns import denial
from aiteam.api.turns.facts import Answer
from aiteam.clock import utc_now
from aiteam.hooks import workflow_reminder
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

    category: denial.DenialCategory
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
    repo: StorageRepository = Depends(get_repository),
) -> cc_hook_adapter.HookResponse:
    """Claude Code posts these events itself: the raw payload in, the hook's output back.

    Which events and why no process runs for them: ``aiteam.hooks.http_hooks``. The
    payload becomes the event ``/api/hooks/event`` receives (``cc_hook_adapter``) and is
    handled the same way, without a receipt; what a turn is answered with comes from
    ``aiteam.api.turns``, after the event is on record. Whatever goes wrong is logged and counted
    ("failed" in ``GET /api/hooks/ingest-stats``), and the answer is still an empty
    object: an error status would only put a red line in the user's session.

    A tool about to run is judged first and foremost (``cc_tool_guard``): see ``_before_a_tool``.
    """
    payload = await _raw_payload(request)
    if payload is None:
        return await _answered(request, "", Answer())
    event_name, answer = payload["hook_event_name"], Answer()
    if event_name == cc_tool_guard.EVENT:
        answer = await _before_a_tool(payload, request, translator)
    else:
        with _counted("database"):
            async with database_slot(request):
                answer = await _received(payload, request, translator, repo)
    return await _answered(request, event_name, answer)


async def _answered(request: Request, event: str, answer: Answer) -> cc_hook_adapter.HookResponse:
    """The answer as Claude Code reads it; ``answer.sent`` hears whether it got there."""
    await when_out(request, answer.sent)
    return cc_hook_adapter.HookResponse(event, answer)


# How long an answer that lets a tool run waits for the event to be on record, from its arrival.
# The next event of the call then finds it there; a database that is slower is not waited for.
_RECORD_WAIT_S = 4.0
_recording: set[asyncio.Task[None]] = set()


async def _before_a_tool(payload: dict, request: Request, translator: HookTranslator) -> Answer:
    """Judge the tool call and record it, side by side: a busy database must not hold up the judgement."""
    loop = asyncio.get_running_loop()
    arrived = loop.time()
    folder = await hook_ingest.folder_of(payload)
    answer = Answer()
    with cc_config_scope.bound(folder):
        recording = asyncio.create_task(_record(payload, request, translator, folder))
        _recording.add(recording)  # it may outlive this request, and the loop keeps no hold of it
        recording.add_done_callback(_recording.discard)
        with _counted("tool guard"):
            answer = await cc_tool_guard.answer(payload, request.app)
    if answer.refused is None:
        await asyncio.wait({recording}, timeout=max(0.0, arrived + _RECORD_WAIT_S - loop.time()))
    return answer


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


async def _received(payload: dict, request: Request, translator: HookTranslator, repo: StorageRepository) -> Answer:
    """Record an event that is not about a tool to come, and say what there is to say about it."""
    event_name = payload["hook_event_name"]
    folder = await hook_ingest.folder_of(payload)
    answer, taken = Answer(), None
    with cc_config_scope.bound(folder):
        with _counted(event_name):
            if event_name in cc_turns.UNRECORDED:
                await cc_config_scope.keep(payload.get("session_id"),
                                           cc_config_scope.folder_of_transcript(payload.get("transcript_path")))
            else:
                taken = await _take(payload, translator, folder)
        if taken is not hook_ingest.COPY:
            with _counted(f"{event_name} answer"):
                answer = await cc_turns.answer(payload, await request.body(), folder, repo)
            if event_name == "PostToolUse":
                with _counted("watermark"):
                    answer = Answer(await cc_tool_followups.watermark(payload))
                with _counted("deep review link"):
                    await cc_tool_followups.link_deep_review(payload, request.app)
    return answer


@router.post("/cc/guard", **declared_answer(ClaudeHookOutput))
async def judge_tool_call(
    request: Request,
    answer_within: float = Query(workflow_reminder.ANSWER_S, gt=0, le=workflow_reminder.ANSWER_S),
) -> cc_hook_adapter.HookResponse:
    """Judge a tool call for a session that still runs the guard as a process (``hooks/workflow_reminder.py``).

    The raw payload in, the hook's output back, as ``/api/hooks/cc`` answers it; nothing is
    recorded, that session's own forwarding script sends the event. Kept for one release.
    """
    payload = await _raw_payload(request)
    answer = Answer()
    if payload is not None:
        with _counted("tool guard"), cc_config_scope.bound(await hook_ingest.folder_of(payload)):
            answer = await cc_tool_guard.answer(payload, request.app, Limit(workflow_reminder.HOST_S, answer_within))
    return await _answered(request, cc_tool_guard.EVENT, answer)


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
    category, hint, additional_context = denial.classify(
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
