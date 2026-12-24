"""AI Team OS — HTTP middleware stack.

Contains:
- SQLiteConcurrencyMiddleware: throttle concurrent DB requests.
- InputGuardrailMiddleware: L1 basic input validation (dangerous patterns).
"""

from __future__ import annotations

import asyncio
import email.message
import json
import logging
import math
import re
import time
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager, nullcontext

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response
from starlette.types import Message, Receive, Scope, Send

from aiteam.api.guardrails import LONE_SURROGATE_DETAIL, check_dict
from aiteam.api.request_ledger import request_ledger
from aiteam.clock import utc_now
from aiteam.diagnostics import record_event
from aiteam.hooks import http_hooks, workflow_reminder
from aiteam.surrogates import has_lone_surrogate

logger = logging.getLogger(__name__)

# Paths that don't hit the database (skip throttling)
_SKIP_PATHS = frozenset({"/api/health", "/api/mcp/http-readiness", "/docs", "/openapi.json", "/favicon.ico"})

# Methods that carry a JSON body worth inspecting
_BODY_METHODS = frozenset({"POST", "PUT", "PATCH"})

# Paths to skip guardrail checks (static assets, docs)
_GUARDRAIL_SKIP_PREFIXES = ("/assets", "/docs", "/openapi", "/favicon")

# Hard cap on JSON body size for guardrail-checked routes (2 MB).
# Oversized bodies are REJECTED with 413, never waved through — a pass-through
# here lets attackers pad payloads past the check (AI-company issue #1).
# Legitimate large payloads (reports, meeting minutes) stay well under 2 MB.
_MAX_BODY_BYTES = 2 * 1024 * 1024

# Claude Code posts its hook payload whole, tool output included (a file read, an image):
# the forwarding script used to cut it first, now aiteam.api.cc_hook_adapter does, after
# parsing. 16 MB parse in about 20 ms on the event loop. A larger one is not refused (an
# error answer puts a red line in the user's session): it is read, dropped and counted
# ("oversized"), and the tool goes on.
_MAX_RAW_HOOK_BYTES = 16 * 1024 * 1024

# 不过规则扫描、只守大小上限的入口：hook 事件接收端。载荷来自本机 hook 进程，工具
# 输入/输出里正常出现的上跳路径、执行调用等字样一命中就整条 400，事件随之丢失，所以这里
# 早已只标记不拦（用户 2026-09-23 裁定，任务墙 d3e0d6bb）；标记一直没有读者，扫描连同
# 第二次解析请求体一起去掉（架构优化第 3 批，任务 c1ab91a7）。上限见 _body_limit。
# 方法与路径都精确匹配：GET/PUT/PATCH、/api/hooks/eventx、/api/hooks/diagnose_denial 不在内。
_UNSCANNED_ROUTES = frozenset(
    {("POST", "/api/hooks/event"), ("POST", http_hooks.PATH), ("POST", workflow_reminder.PATH)})

# Routes the hooks, or Claude Code for them, POST to. A lone surrogate in their body is replaced by U+FFFD in
# the request model (aiteam.types.SurrogateTolerantBody; the consent route, which has
# no model, replaces in the route) instead of being refused below: the host never
# resends a hook request, so a refusal loses an enrolment, an event or a notice.
# Full-path matches; tests pin this list to the hooks' own POST targets.
HOOK_SOURCED_ROUTES: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    ("POST", re.compile(pattern)) for pattern in (
        r"/api/hooks/event",
        re.escape(http_hooks.PATH),
        re.escape(workflow_reminder.PATH),
        r"/api/hooks/diagnose_denial",
        r"/api/notices/pending",
        r"/api/notices/consent",
        r"/api/context/resolve",
        r"/api/ecosystem/deep_reviews/[^/]+/link_report",
    )
)


def _hook_sourced(method: str, path: str) -> bool:
    return any(method == m and pattern.fullmatch(path) for m, pattern in HOOK_SOURCED_ROUTES)


# Hook ingest: slow-request threshold on queue + handler time. Clients give up at
# 1.5s, so the generic 5s handler-only threshold never saw a lost receipt.
_HOOK_SLOW_SECONDS = 1.0
# Slow hook requests logged one by one per minute; past this, the rest of the
# minute is folded into a single summary line. Under load hundreds of hook
# requests a minute cross the threshold, and one line each would rotate the
# debug log's history away (it happened to the 09-25 diagnosis). Every slow
# request is still counted in the request ledger ("slow").
_HOOK_SLOW_LOGGED_PER_MINUTE = 5

# Hook ingest outcomes that no access log shows (the client is gone, so uvicorn
# drops the response line):
#   client_gone - client left while the event queued for a DB slot. The body was
#       already read, so the event is still handled; only the receipt is lost. A
#       lower bound: a close uvicorn has not processed yet is not seen.
#   body_lost - client left before the body was read. uvicorn discards a buffered
#       body once the peer closes, so the event is lost. The one remaining
#       server-side loss path; only a client-side replay queue recovers it.
# Redelivered hook events (``_hook_replay`` marker), counted by the hook route:
#   replayed - every redelivery received.
#   replay_duplicate - of those, the ones whose first delivery had landed after all
#       (answered from the receipt). Their share is how often "timed out" in the
#       client's ledger actually meant "landed, receipt lost".
#   replay_skipped - redelivered lifecycle events, which have no replay semantics
#       yet (hook_translator.REPLAYABLE_EVENTS) and are not handled.
#   slow - queue + handler over _HOOK_SLOW_SECONDS.
# Events a host handed over itself (/api/hooks/cc, the MCP hook channel), whose answer never says so:
#   oversized - over _MAX_RAW_HOOK_BYTES, dropped unread.
#   failed - it waited too long for a DB slot, or a step of handling it raised; the debug log says which.
#   unplaced - Codex's state database could not say whose the calling thread is; not recorded.
# These are this process's totals since start. Each count also goes to the request
# ledger, which rolls it up hourly into the event stream (and on exit), so the
# numbers outlive a restart; os_health_check reads them via /api/hooks/ingest-stats.
hook_ingest_stats = {
    "client_gone": 0, "body_lost": 0, "slow": 0,
    "replayed": 0, "replay_duplicate": 0, "replay_skipped": 0,
    "oversized": 0, "failed": 0, "unplaced": 0,
}


def note_hook_ingest(name: str) -> int:
    """Count one hook ingest outcome in this process and in the request ledger; returns the total."""
    hook_ingest_stats[name] += 1
    request_ledger.note_hook_ingest(name)
    return hook_ingest_stats[name]


class _SlowHookLog:
    """Per-minute folding of slow hook request log lines; no timer, rolled by requests."""

    def __init__(self) -> None:
        self._minute: str | None = None
        self._logged = 0
        self._folded = 0
        self._worst = (0.0, 0.0, 0.0)  # total, queue, handler of the slowest folded one

    def observe(self, total: float, queued: float, handled: float, path: str) -> None:
        """Called for every finished hook request; logs or folds the slow ones."""
        minute = utc_now().strftime("%Y-%m-%dT%H:%MZ")
        if minute != self._minute:
            self._emit_summary()
            self._minute, self._logged, self._folded, self._worst = minute, 0, 0, (0.0, 0.0, 0.0)
        if total <= _HOOK_SLOW_SECONDS:
            return
        note_hook_ingest("slow")
        if self._logged < _HOOK_SLOW_LOGGED_PER_MINUTE:
            self._logged += 1
            logger.warning(
                "Slow hook request (%.2fs: queue %.2fs, handler %.2fs): POST %s",
                total, queued, handled, path,
            )
            return
        self._folded += 1
        if total > self._worst[0]:
            self._worst = (total, queued, handled)

    def _emit_summary(self) -> None:
        if self._folded:
            total, queued, handled = self._worst
            logger.warning(
                "Slow hook requests in %s: %d more not logged one by one "
                "(slowest %.2fs: queue %.2fs, handler %.2fs)",
                self._minute, self._folded, total, queued, handled,
            )


_slow_hook_log = _SlowHookLog()


def note_hook_time(request: Request, total: float, name: str) -> None:
    """A hook event took ``total`` seconds, its wait for :func:`database_slot` included; slow ones are logged."""
    slot = getattr(request.state, "database_slot", None)
    waited = slot.waited if slot else 0.0
    _slow_hook_log.observe(total, waited, total - waited, name)


def _is_hook_ingest(request: Request) -> bool:
    """One of the two entries hook events arrive at."""
    return request.method == "POST" and request.url.path in ("/api/hooks/event", http_hooks.PATH)


def _is_raw_hook(request: Request) -> bool:
    """Claude Code's payload, posted by itself or handed on by the script it replaced: whole, and never refused."""
    return request.method == "POST" and request.url.path in (http_hooks.PATH, workflow_reminder.PATH)


class DatabaseSlot:
    """A hook's turn at the database, which whoever handles it takes around the work that needs one.

    A tool call is judged without the database, so the judgement must not wait in line
    for it. ``taken`` runs each time a turn is obtained; ``waited`` is the time spent in line.
    """

    def __init__(self, semaphore: asyncio.Semaphore, timeout: float, taken: Callable[[float], Awaitable[None]]):
        self._semaphore, self._timeout, self._taken = semaphore, timeout, taken
        self.waited = 0.0

    async def __aenter__(self) -> None:
        queued = time.monotonic()
        try:
            async with asyncio.timeout(self._timeout):
                await self._semaphore.acquire()
        except TimeoutError:
            raise TimeoutError(f"{self._timeout}s in the request queue") from None
        finally:
            self.waited += time.monotonic() - queued
        try:
            await self._taken(self.waited)
        except BaseException:
            self._semaphore.release()
            raise

    async def __aexit__(self, *_exc: object) -> None:
        self._semaphore.release()


def database_slot(request: Request) -> AbstractAsyncContextManager[None]:
    """The turn :class:`SQLiteConcurrencyMiddleware` left for the route, or the MCP tool, of this request to take."""
    return getattr(request.state, "database_slot", None) or nullcontext()


Sent = Callable[[bool], Awaitable[None]]


async def when_out(request: Request, sent: Sent | None) -> None:
    """Have ``sent`` told, once the answer to a hook is written, whether its client was still connected.

    An MCP tool answers into a response that is already open, so its client may have left and
    the response ended before it asks: ``sent`` is then told at once.
    """
    if getattr(request.state, "answer_over", False):
        await _tell(sent, reached=False)
    else:
        request.state.answer_sent = sent


async def _tell(sent: Sent | None, *, reached: bool) -> None:
    if sent is None:
        return
    try:
        await sent(reached)
    except Exception:  # noqa: BLE001 - the answer is out; what it said is then given again
        logger.exception("hook answer: what was said could not be recorded")


class _WrittenOut(Response):
    """A response that also tells whoever asked with :func:`when_out` whether a client was there to read it.

    For the outermost layer that streams responses, the one that writes to the connection:
    what the layers inside it send is taken over by the next one, client or no client.
    """

    def __init__(self, request: Request, response: Response) -> None:
        self._request, self._response = request, response
        self.status_code, self.raw_headers = response.status_code, response.raw_headers

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        reached = False

        async def written(message: Message) -> None:
            nonlocal reached
            # What goes out before anyone asks is not the answer (a stream's pings). An empty part
            # says nothing: the client has the whole answer by then, and may have closed.
            answer = message.get("body") and self._sent() is not None
            connected = not await self._request.is_disconnected() if answer else reached
            await send(message)
            reached = connected

        try:
            await self._response(scope, receive, written)
        finally:
            self._request.state.answer_over = True
            await _tell(self._sent(), reached=reached)

    def _sent(self) -> Sent | None:
        return getattr(self._request.state, "answer_sent", None)


def _body_limit(request: Request) -> int:
    return _MAX_RAW_HOOK_BYTES if _is_raw_hook(request) else _MAX_BODY_BYTES


def _drop_raw_hook(outcome: str, why: str) -> JSONResponse:
    """An event Claude Code posted goes unhandled: counted and logged, never an error in the user's session."""
    total = note_hook_ingest(outcome)
    logger.warning("Claude Code hook event dropped: %s (%s, total %d)", why, outcome, total)
    return JSONResponse({})


async def _oversized_body_response(request: Request, size: int | None) -> JSONResponse:
    if _is_raw_hook(request):
        # Read to the end first: answering while the client still sends resets its connection.
        async for _chunk in request.stream():
            pass
        return _drop_raw_hook("oversized", f"{size} bytes, over {_MAX_RAW_HOOK_BYTES}")
    logger.warning(
        "Guardrail L1 rejected oversized body (%s bytes): %s %s",
        size if size is not None else "?", request.method, request.url.path,
    )
    return JSONResponse(
        {
            "detail": "请求体过大，已被安全策略拒绝",
            "max_bytes": _MAX_BODY_BYTES,
            "_hint": "请求体超过 2MB 上限，请拆分或缩减内容",
        },
        status_code=413,
    )


def _is_json_body(content_type: str) -> bool:
    """Whether a route may read this body as JSON, so the guardrail must scan it.

    判据对齐 FastAPI 自己的解析（routing.get_request_handler）：media type 不分大小写，
    application/json 与 application/*+json 都按 JSON 读。旧判据是区分大小写的子串匹配，
    换个大小写或用 +json 后缀，任何路由都能带着触发文本绕过扫描。不带 content-type 也扫：
    strict_content_type 之前的 FastAPI（pyproject 允许 >=0.115）会把这种 body 当 JSON 读。
    旧子串判据保留为下限，只加严不放宽；解析不了的一律当 JSON 扫（不是 JSON 会在 loads 放行）。
    """
    if not content_type or "application/json" in content_type.lower():
        return True
    try:
        message = email.message.Message()
        message["content-type"] = content_type
        if message.get_content_maintype() != "application":
            return False
        subtype = message.get_content_subtype()
    except Exception:  # noqa: BLE001 - unparseable header: scan rather than skip
        return True
    return subtype == "json" or subtype.endswith("+json")


class InputGuardrailMiddleware(BaseHTTPMiddleware):
    """L1 input validation — reject requests containing dangerous patterns.

    Only inspects POST/PUT/PATCH JSON bodies on /api/* paths.
    PII detections are logged but never block the request.
    Routes in ``_UNSCANNED_ROUTES`` only get the size cap: their body is not parsed here.
    """

    async def dispatch(self, request: Request, call_next) -> Response:
        # Only check mutation requests to API paths
        if request.method not in _BODY_METHODS:
            return await call_next(request)
        path = request.url.path
        if not path.startswith("/api/") or any(path.startswith(p) for p in _GUARDRAIL_SKIP_PREFIXES):
            return await call_next(request)
        # This endpoint takes a raw archive, which its parser validates after bounded streaming.
        # Content-Type can be absent or describe a decompressed JSON Lines file.
        if request.method == "POST" and path == "/api/usage/imports":
            return await call_next(request)

        if not _is_json_body(request.headers.get("content-type", "")):
            return await call_next(request)

        try:
            raw = await request.body()
        except Exception:
            # Read error — let the route handler deal with it
            return await call_next(request)

        if len(raw) > _body_limit(request):
            return await _oversized_body_response(request, len(raw))
        if (request.method, path) in _UNSCANNED_ROUTES:
            return await call_next(request)

        try:
            payload = json.loads(raw)
        except Exception:
            # Malformed JSON — let the route handler deal with it
            return await call_next(request)

        # A lone surrogate is refused before any route reads the body: it has no UTF-8
        # encoding, and a JSON column would store it and fail every later read of the
        # row. Hook-sourced routes replace it instead (HOOK_SOURCED_ROUTES).
        if not _hook_sourced(request.method, path) and has_lone_surrogate(payload):
            logger.warning("Lone surrogate refused: %s %s", request.method, path)
            return JSONResponse(
                {"success": False, "error": "bad_request", "detail": LONE_SURROGATE_DETAIL},
                status_code=400,
            )

        result = check_dict(payload)
        if not result["safe"]:
            violations = result["violations"]
            logger.warning(
                "Guardrail L1 blocked request %s %s — violations: %s",
                request.method, path, violations,
            )
            return JSONResponse(
                {
                    "detail": "请求被安全策略拒绝",
                    "violations": violations,
                    "_hint": "输入包含危险模式，请检查请求内容",
                },
                status_code=400,
            )

        return await call_next(request)


def _add_server_timing(response: Response, queued: float, handled: float) -> None:
    timing = f"queue;dur={queued * 1000:.3f}, handler;dur={handled * 1000:.3f}"
    existing = response.headers.get("Server-Timing")
    response.headers["Server-Timing"] = f"{existing}, {timing}" if existing else timing


class SQLiteConcurrencyMiddleware(BaseHTTPMiddleware):
    """Limit concurrent requests that access SQLite.

    Reserve admission capacity for hook events without increasing DB concurrency.

    Ordinary traffic acquires its lane before the total semaphore, so queued
    page requests cannot occupy the reserved capacity. With defaults, normal
    peak concurrency drops from five to four, even when hooks are idle.

    MCP is a transport shell: its tools call the separately throttled REST API.
    Counting both layers can exhaust all normal permits before the inner call
    runs, particularly when the transport waits for a complete JSON response.
    What answers there without such a call takes its own turn (``database_slot``).

    Hook events read their body before queueing (see ``dispatch``), so an event
    whose client gave up while it waited is still handled; only its receipt is lost.
    """

    def __init__(
        self, app, max_concurrent: int = 5, queue_timeout: float = 30.0,
        reserved: int = 1,
    ):
        super().__init__(app)
        if (
            max_concurrent < 1 or reserved < 0 or reserved > max_concurrent
            or (max_concurrent > 1 and reserved == max_concurrent)
        ):
            raise ValueError("Require positive capacity and leave at least one normal slot")
        if not math.isfinite(queue_timeout) or queue_timeout <= 0:
            raise ValueError("queue_timeout must be finite and positive")
        self._semaphore = asyncio.Semaphore(max_concurrent)
        # Keep normal traffic live for the single-slot compatibility case.
        self._normal_semaphore = asyncio.Semaphore(max(1, max_concurrent - reserved))
        self._queue_timeout = queue_timeout
        self._active = 0
        self._total = 0

    async def dispatch(self, request: Request, call_next) -> Response:
        path = request.url.path
        # MCP control requests and streams must remain available even when DB
        # capacity is full. Match the mount boundary, not lookalikes like /mcpx.
        if path == "/mcp" or path.startswith("/mcp/"):
            self._offer_turn(request, body_read=True)  # a tool runs once the call was read
            return _WrittenOut(request, await call_next(request))
        # A sync operation is a transport shell too: the center runs it through this
        # app again, and that inner request takes its own slot.
        if path == "/api/sync/ops":
            return await call_next(request)

        # Skip other non-DB paths.
        if path in _SKIP_PATHS or path.startswith("/assets"):
            return await call_next(request)
        # A tool call handed on to be judged is only that: nothing is recorded.
        if path == workflow_reminder.PATH:
            request.state.answer_sent = None  # the route says who, in the state it shares with this request
            return _WrittenOut(request, await call_next(request))

        is_hook = _is_hook_ingest(request)
        body_read = False
        if is_hook:
            # Read the body before queueing. uvicorn answers receive() on a closed
            # connection with http.disconnect even when the body is already
            # buffered, so an event whose client gave up while it queued used to
            # reach the routes body-less and die as a silent 400. Read here, the
            # body is replayed downstream by BaseHTTPMiddleware and the event is
            # handled whether or not anyone is still waiting for the receipt.
            early, body_read = await self._preread_body(request)
            if early is not None:
                return early
            if _is_raw_hook(request):
                return await self._leave_the_turn_to_the_route(request, body_read, call_next)

        queued = time.monotonic()
        normal_acquired = False
        total_acquired = False
        start = None
        try:
            try:
                # One deadline covers both queues, not one timeout per semaphore.
                async with asyncio.timeout(self._queue_timeout):
                    if not is_hook:
                        await self._normal_semaphore.acquire()
                        normal_acquired = True
                    await self._semaphore.acquire()
                    total_acquired = True
            except TimeoutError:
                logger.warning(
                    "Request queue timeout (%ss): %s %s",
                    self._queue_timeout, request.method, request.url.path,
                )
                return JSONResponse(
                    {"detail": "Server busy, please retry"},
                    status_code=503,
                    headers={"Server-Timing": f"queue;dur={(time.monotonic() - queued) * 1000:.3f}"},
                )

            self._active += 1
            self._total += 1
            start = time.monotonic()
            if body_read and await request.is_disconnected():
                self._note_client_gone(request, start - queued)
            response = await call_next(request)
            _add_server_timing(response, start - queued, time.monotonic() - start)
            return response
        finally:
            if total_acquired:
                self._semaphore.release()
            if normal_acquired:
                self._normal_semaphore.release()
            if start is not None:
                finished = time.monotonic()
                elapsed = finished - start
                self._active -= 1
                if is_hook:
                    _slow_hook_log.observe(
                        finished - queued, start - queued, elapsed, request.url.path,
                    )
                elif elapsed > 5.0:
                    logger.warning(
                        "Slow request (%.1fs): %s %s",
                        elapsed, request.method, request.url.path,
                    )

    def _offer_turn(self, request: Request, *, body_read: bool) -> DatabaseSlot:
        """Leave the turn at the database to whoever handles the request (:func:`database_slot`)."""

        async def taken(waited: float) -> None:
            if body_read and await request.is_disconnected():
                self._note_client_gone(request, waited)

        slot = request.state.database_slot = DatabaseSlot(self._semaphore, self._queue_timeout, taken)
        return slot

    async def _leave_the_turn_to_the_route(self, request: Request, body_read: bool, call_next) -> Response:
        """Pass an event Claude Code posted on at once; its route takes the :class:`DatabaseSlot`."""
        slot = self._offer_turn(request, body_read=body_read)
        start = time.monotonic()
        try:
            response = await call_next(request)
            _add_server_timing(response, slot.waited, time.monotonic() - start - slot.waited)
            return _WrittenOut(request, response)
        finally:
            note_hook_time(request, time.monotonic() - start, request.url.path)

    @staticmethod
    async def _preread_body(request: Request) -> tuple[Response | None, bool]:
        """Buffer a hook body up front. Returns (early response, whether the body was read).

        Requires a Content-Length (every hook client sends one, Claude Code too) so the read is
        bounded before it starts; without one the body stays for the routes to
        read, as before. The size cap is the guardrail's, answered the same way.
        """
        declared = request.headers.get("content-length", "")
        if not declared.isdigit():
            return None, False
        size = int(declared)
        if size > _body_limit(request):
            return await _oversized_body_response(request, size), False
        try:
            await request.body()
        except ClientDisconnect:
            SQLiteConcurrencyMiddleware._note_body_lost(request)
            return JSONResponse({"detail": "client disconnected"}, status_code=400), False
        return None, True

    @staticmethod
    def _note_body_lost(request: Request) -> None:
        total = note_hook_ingest("body_lost")
        logger.warning(
            "hook_body_lost: client gone before the body was read (uvicorn discards a buffered "
            "body once the peer closes); event lost (total %d): %s %s",
            total, request.method, request.url.path,
        )
        record_event(
            "http.server.hook_body_lost", method=request.method, path=request.url.path,
            body_lost_total=total,
        )

    @staticmethod
    def _note_client_gone(request: Request, queued_seconds: float) -> None:
        total = note_hook_ingest("client_gone")
        logger.warning(
            "hook_client_gone: client left after %.2fs in queue; handling the event anyway "
            "(receipt lost, total %d): %s %s",
            queued_seconds, total, request.method, request.url.path,
        )
        record_event(
            "http.server.hook_client_gone", method=request.method, path=request.url.path,
            queue_ms=round(queued_seconds * 1000, 3), client_gone_total=total,
        )
