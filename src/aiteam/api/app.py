"""AI Team OS — FastAPI application factory.

Provides create_app() function for creating and configuring FastAPI instances.
"""

from __future__ import annotations

# Before anything else runs: drop the launching session's credentials and identity
# (aiteam up and hand-started servers; subprocess launches also pass a scrubbed env).
from aiteam.session_env import scrub_process_env

scrub_process_env()

import asyncio
import gc
import logging
import multiprocessing
import os
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.types import ASGIApp, Receive, Scope, Send

from aiteam import __version__
from aiteam.api.account_monitor_lifecycle import account_monitor_lifespan
from aiteam.api.deps import cleanup_dependencies, init_dependencies
from aiteam.api.errors import register_error_handlers
from aiteam.api.lifecycle_diagnostics import (
    capture_process_snapshot,
    observe_signals,
    record_lifecycle_event,
)
from aiteam.api.local_boundary import DEV_ORIGIN_PATTERN, LocalBoundaryMiddleware
from aiteam.api.request_ledger import CpuMeterMiddleware, cpu_meter
from aiteam.api.routes import api_router
from aiteam.api.table_changes import table_change_feed
from aiteam.local_access import configured_hosts
from aiteam.paths import DataDirMissing, bind_api_data_dir, cc_config_dir, is_loopback_host, resolve_data_dir
from aiteam.runtime import provider, registry, source_snapshot
from aiteam.services.pricing_refresh import stop_refresh as stop_price_refresh
from aiteam.storage.connection import default_db_url, sqlite_file
from aiteam.storage.local_service import ServiceRecordUnreadable, ServiceRefused, hold_service_lock, publish_address
from aiteam.storage.schema_generation import SchemaTooNew
from aiteam.sync.surface import route_surface
from aiteam.types import RouteSurface, RuntimeStatus

logger = logging.getLogger(__name__)

# Sync face of the routes created here (aiteam.sync.surface): the HTTP MCP transport,
# the Dashboard's static files and readiness answers all belong to this process. MCP
# tool calls reach the data through the REST routes, which carry their own faces.
ROUTE_SURFACE = RouteSurface.local()

_mcp_http_app = None


def _complete_build(candidate: Path) -> bool:
    """index.html plus at least one JS bundle: a half-written build serves a blank page."""
    assets = candidate / "assets"
    return (candidate / "index.html").is_file() and assets.is_dir() and any(assets.glob("*.js"))


def pick_dashboard_dist(project_root: Path, plugin_root: str = "", cache_base: Path | None = None) -> Path | None:
    """The Dashboard build to serve, or None.

    A packaged process is bound to its bundled Dashboard. Otherwise:

    1. ``$CLAUDE_PLUGIN_ROOT/dashboard-dist``: a marketplace install serves its own build.
    2. A source checkout has two builds: ``dashboard/dist`` (a local build, never
       tracked) and ``plugin/dashboard-dist`` (tracked, updated by every pull).
       Of the complete ones the newer ``index.html`` wins. Fixed order let a local
       build from days ago shadow the tracked one after an update, so the API
       kept serving the old interface (task e873e445).
    3. The marketplace cache in the Claude Code config folder.
    """
    from aiteam.desktop import layout

    if version := layout.running_version():
        dashboard = version / "dashboard"
        if layout.dashboard_ready(dashboard):
            return dashboard
        logger.error("桌面版缺少完整的前端资源，请修复安装。%s", dashboard)
        return None
    if plugin_root:
        candidate = Path(plugin_root) / "dashboard-dist"
        if candidate.is_dir() and (candidate / "index.html").exists():
            return candidate
    builds = [
        candidate for candidate in (project_root / "dashboard" / "dist", project_root / "plugin" / "dashboard-dist")
        if _complete_build(candidate)
    ]
    if builds:
        # max() keeps the first of equal keys: the local build on a tie.
        chosen = max(builds, key=lambda candidate: (candidate / "index.html").stat().st_mtime)
        others = [candidate for candidate in builds if candidate != chosen]
        logger.info("Dashboard: serving %s (newest index.html%s)", chosen,
                    f"; also found {others[0]}" if others else "")
        return chosen
    cache_base = cache_base if cache_base is not None else cc_config_dir() / "plugins" / "cache" / "ai-team-os"
    if cache_base.is_dir():
        for match in cache_base.glob("**/dashboard-dist/index.html"):
            return match.parent
    return None


def _get_mcp_http_app():
    """Get or create the FastMCP ASGI app (lazy, module-level cached).

    path='/' is required: FastAPI mount('/mcp') strips the '/mcp' prefix before
    forwarding to the sub-app, so the sub-app route must be at '/' to match.
    Using the default path='/mcp' would require CC to call /mcp/mcp instead.
    """
    global _mcp_http_app
    if _mcp_http_app is None:
        try:
            from aiteam.mcp.server import mcp
            _mcp_http_app = mcp.http_app(transport="streamable-http", path="/")
        except Exception:
            pass
    return _mcp_http_app


# The values uvicorn's command line (Click) takes as true for a flag given as a variable.
_TRUE_FLAG_VALUES = frozenset({"1", "true", "t", "yes", "y", "on"})


def _uvicorn_workers() -> int:
    """How many worker processes the uvicorn running this process starts.

    A worker is a multiprocessing child and carries its parent's argv and environment.
    uvicorn's precedence: ``--workers``, then ``UVICORN_WORKERS`` (its command line
    reads every option from a ``UVICORN_*`` variable), then ``WEB_CONCURRENCY``, then
    one. Reloading (``--reload`` or ``UVICORN_RELOAD``) runs one child at a time.
    """
    if multiprocessing.parent_process() is None:
        return 1
    if "--reload" in sys.argv or os.environ.get("UVICORN_RELOAD", "").lower() in _TRUE_FLAG_VALUES:
        return 1
    workers = (_command_line_value("--workers") or os.environ.get("UVICORN_WORKERS")
               or os.environ.get("WEB_CONCURRENCY", "1"))
    try:
        return int(workers)
    except ValueError:
        return 1


def _command_line_value(option: str) -> str | None:
    """The last value *option* is given on this process's command line, if any."""
    value = None
    for index, arg in enumerate(sys.argv):
        if arg == option and index + 1 < len(sys.argv):
            value = sys.argv[index + 1]
        elif arg.startswith(option + "="):
            value = arg.partition("=")[2]
    return value


@contextmanager
def _sole_service(app: FastAPI) -> Iterator[Path | None]:
    """Be the database's only API process for the block, or refuse to start, before
    anything opens the database (docs/shared-local-service-design.md 4.3). Yields the
    database whose service lock is held; None for an in-memory one, this process's alone.

    Another process holding the service lock: ServiceLockHeld. Several uvicorn
    workers would each try to be the service; refused in every worker alike, so none
    opens the database (a recent uvicorn then stops, an older one restarts them).
    ``app.state.service_database`` names the database while the lock is held.
    """
    if (workers := _uvicorn_workers()) > 1:
        raise ServiceRefused(
            f"一份数据库只能由一个 API 进程服务，uvicorn 不能以 {workers} 个 worker 启动"
            "（--workers、UVICORN_WORKERS 或 WEB_CONCURRENCY），本进程退出。")
    database = sqlite_file(default_db_url())
    if database is None:
        yield None
        return
    with hold_service_lock(database):
        app.state.service_database = database
        try:
            yield database
        finally:
            app.state.service_database = None


class _RuntimePublication:
    """One publication shared by the listener and any first real request."""

    def __init__(self, app: FastAPI) -> None:
        self.app = app
        self.task: asyncio.Task[None] | None = None
        self.recorded_url: str | None = None
        self.previous_port: int | None = None
        self.complete = False
        self.published_legacy_pid = False

    async def ready(self) -> None:
        """The launcher calls this after the server has started listening."""
        if url := os.environ.get("AITEAM_RUNTIME_URL"):
            self.app.state.runtime_manager = registry.runtime_manager()
            await self.publish(url)

    async def publish(self, url: str) -> None:
        database = getattr(self.app.state, "service_database", None)
        if self.complete or database is None:
            return
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._publish(database, url))
        # A cancelled first request must not cancel publication or release its slot.
        await asyncio.shield(self.task)

    async def _publish(self, database: Path, url: str) -> None:
        state = self.app.state
        try:
            running_provider = getattr(state, "runtime_provider", None)
            if running_provider is None:
                await asyncio.to_thread(publish_address, database, url)
            else:
                if self.recorded_url is None:
                    status = RuntimeStatus(ok=True, state="running", url=url, manager=state.runtime_manager,
                                           provider=running_provider, created_at=state.runtime_created_at)
                    self.previous_port = await asyncio.to_thread(registry.publish_ready, database, status)
                    self.recorded_url = url
                await asyncio.to_thread(registry.publish_legacy_port, database, self.recorded_url, self.previous_port)
                await asyncio.to_thread(registry.publish_legacy_pid)
                self.published_legacy_pid = True
        except (OSError, ValueError, ServiceRecordUnreadable, registry.RuntimeConflict) as exc:
            logger.warning("Service address %s not fully recorded for %s: %s", url, database, exc)
        else:
            self.complete = True

    async def close(self) -> None:
        """Finish pending writes before the service releases the database lock."""
        if self.task is not None:
            await self.task
        if self.published_legacy_pid:
            try:
                await asyncio.to_thread(registry.clear_legacy_pid)
            except (OSError, registry.RuntimeConflict) as exc:
                logger.warning("Could not clear the legacy API PID: %s", exc)


def _publication(app: FastAPI) -> _RuntimePublication:
    publication = getattr(app.state, "runtime_publication", None)
    if publication is None:
        publication = app.state.runtime_publication = _RuntimePublication(app)
    return publication


class _AddressPublisher:
    """For a hand-started server, the first real loopback connection proves its address."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and (url := _service_url(scope.get("server"))):
            await _publication(scope["app"]).publish(url)
        await self.app(scope, receive, send)


def _service_url(server: tuple | None) -> str | None:
    """The URL of the loopback TCP listener a request arrived at (its scope's server);
    None for anything else."""
    host, port = server if server and len(server) == 2 else (None, None)
    if type(port) is not int or not 0 < port < 65536 or not is_loopback_host(host):
        return None
    return f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[dict[str, Callable[[], Awaitable[None]]], None]:
    """Meter the process's CPU (installed first, so every task it starts is metered), then serve."""
    with cpu_meter.installed(asyncio.get_running_loop()):
        async with _service_lifespan(app) as state:
            yield state


@asynccontextmanager
async def _service_lifespan(app: FastAPI) -> AsyncGenerator[dict[str, Callable[[], Awaitable[None]]], None]:
    """Serve as the database's only API process and observe lifecycle boundaries.

    The service lock is the first step and is held until the process exits; a second
    API process of the database ends here, having written nothing to it.
    """
    startup_process = capture_process_snapshot()
    app.state.runtime_created_at = startup_process.get("start_time")
    publication = _publication(app)
    app.state.publish_runtime_address = publication.ready
    selected = getattr(app.state, "data_dir", None) or resolve_data_dir()
    with bind_api_data_dir(selected), observe_signals(startup_process):
        phase = "startup"
        # Which Dashboard build this process serves (pick_dashboard_dist): the
        # startup record is where a stale interface can be traced back to.
        record_lifecycle_event("api.startup.begin", startup_process=startup_process,
                               dashboard_dist=getattr(app.state, "dashboard_dist", ""))
        try:
            with _sole_service(app) as database:
                if database is not None:  # from here until this process exits, it is the database's service
                    record_lifecycle_event("api.service_lock.acquired", database=str(database),
                                           startup_process=startup_process)
                async with source_snapshot.serving("api"), _application_lifespan(app):
                    record_lifecycle_event("api.startup.complete", startup_process=startup_process)
                    phase = "running"
                    gc.freeze()  # what the start left stays: a full collection of it held every request up
                    try:
                        yield {"publish_runtime_address": publication.ready}
                    finally:
                        gc.unfreeze()
                        await publication.close()
                        app.state.runtime_publication = None
                    phase = "shutdown"
                    record_lifecycle_event("api.shutdown.begin", startup_process=startup_process)
            record_lifecycle_event("api.shutdown.complete", startup_process=startup_process)
        except BaseException as exc:
            if isinstance(exc, (ServiceRefused, SchemaTooNew)):
                logger.error("%s", exc)
            record_lifecycle_event(
                "api.lifecycle.failed", phase=phase, exception_type=type(exc).__name__,
                startup_process=startup_process,
            )
            raise


@asynccontextmanager
async def _background_work(app: FastAPI) -> AsyncGenerator[None, None]:
    """Work the API runs beside its requests, stopped first when it shuts down.

    The price catalog refresh goes first: its download child is killed and reaped
    at once (pricing_refresh.stop_refresh), outside the exit-write budget the
    account monitor's stop uses.
    """
    async with account_monitor_lifespan(app, default_db_url()), table_change_feed():
        try:
            yield
        finally:
            await stop_price_refresh()


@asynccontextmanager
async def _application_lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Application lifecycle management."""
    mcp_app = _get_mcp_http_app()
    if mcp_app is not None:
        # FastAPI mount() does NOT trigger sub-app lifespan automatically.
        # We must enter it here so StreamableHTTPSessionManager._task_group
        # is initialized before the first request arrives.
        async with mcp_app.lifespan(mcp_app):
            await init_dependencies(app)
            try:
                async with _background_work(app):
                    yield
            finally:
                await cleanup_dependencies()
    else:
        await init_dependencies(app)
        try:
            async with _background_work(app):
                yield
        finally:
            await cleanup_dependencies()


def create_app() -> FastAPI:
    """Create a FastAPI application instance."""
    app = FastAPI(
        title="AI Team OS",
        description="通用可复用的AI Agent团队操作系统 API",
        version=__version__,
        lifespan=lifespan,
    )

    # The data directory, resolved once for this process (docs/config-dir-compat-design.md
    # §5.1). Without one the API refuses to start, naming the places it looked: a new
    # empty database would read as "no data". /api/health reports what was chosen so a
    # session that resolves elsewhere can tell (data_dir_split).
    app.state.data_dir = resolve_data_dir()
    if app.state.data_dir.mode == "missing":
        raise DataDirMissing(app.state.data_dir)
    if app.state.data_dir.mode == "env":
        # An explicit AITEAM_DATA_DIR (tests, tools) may be created (§5.2).
        app.state.data_dir.path.mkdir(parents=True, exist_ok=True)
    app.state.runtime_provider = provider.current()
    app.state.runtime_manager = "external"
    app.state.runtime_created_at = None  # captured once the real lifespan starts
    app.state.publish_runtime_address = _publication(app).ready
    logger.info("OS data directory: %s (%s)", app.state.data_dir.path, app.state.data_dir.mode)

    # Debug file logging
    from aiteam.api.debug_log import setup_debug_log
    setup_debug_log()

    # Multi-host sync on an edge: a shared-face write becomes an operation, forwarded
    # to the center or staged here (aiteam.sync.edge). Innermost, so it sees requests
    # the guardrail let through, holding the DB slot the throttle granted. Inert on
    # standalone and center nodes.
    from aiteam.sync.edge import EdgeSyncMiddleware

    app.add_middleware(EdgeSyncMiddleware)

    # L1 input guardrails. 后加的中间件包在外层：实际顺序是
    # CpuMeter -> Diagnostics -> LocalBoundary -> CORS -> AddressPublisher -> Contract -> SQLite -> Ledger
    # -> CcConfigScope -> Guardrail -> EdgeSync，扫描发生在 DB 限流放行之后、路由之前。
    from aiteam.api.middleware import InputGuardrailMiddleware, SQLiteConcurrencyMiddleware

    app.add_middleware(InputGuardrailMiddleware)

    # The config folder of the session a request is about (MCP calls name it); the
    # innermost layer, so it is bound right where the routes run.
    from aiteam.api.cc_config_scope import CcConfigScopeMiddleware

    app.add_middleware(CcConfigScopeMiddleware)

    # 请求级账本：给"零调用"判断补第二个采集口径（MCP 工具面只看得见自己那一半）。
    # 内存计数 + 按小时惰性翻滚成一条 rollup 事件，不新建表、不逐请求写库。
    from aiteam.api.request_ledger import RequestLedgerMiddleware

    app.add_middleware(RequestLedgerMiddleware)

    # SQLite concurrency throttling (must be added BEFORE CORS)
    app.add_middleware(SQLiteConcurrencyMiddleware, max_concurrent=5, queue_timeout=30.0)

    # The interface contract: a client of a generation this service does not serve is
    # refused before it queues for a database slot (aiteam.api.contract).
    from aiteam.api.contract import ContractMiddleware

    app.add_middleware(ContractMiddleware)

    # A manual server can publish where it answers after the boundary and CORS.
    app.add_middleware(_AddressPublisher)

    # CORS: loopback Dashboard dev servers, the pattern the boundary's Origin rule uses.
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=DEV_ORIGIN_PATTERN,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # A Host that is not this machine, or a foreign browser Origin on a write or WebSocket
    # handshake, is refused before any business layer runs (aiteam.api.local_boundary).
    app.add_middleware(LocalBoundaryMiddleware, extra_hosts=configured_hosts())

    # The request observer sees refused requests too.
    from aiteam.api.request_diagnostics import RequestDiagnosticsMiddleware

    app.add_middleware(RequestDiagnosticsMiddleware)

    # Outermost: each request's CPU, every layer's share included, by route (aiteam.api.cpu_meter).
    app.add_middleware(CpuMeterMiddleware)

    # Register routes
    app.include_router(api_router)

    # Register unified error handlers
    register_error_handlers(app)

    # Mount FastMCP HTTP Streamable transport at /mcp/
    # Clients connect via: {"type": "streamable-http", "url": api_url_for(port) + "/mcp/"}
    # mount('/mcp/') is required: mount('/mcp') causes Starlette to not match bare
    # /mcp POST requests (they fall through to the SPA fallback GET handler -> 405).
    # A 308 redirect from /mcp -> /mcp/ is added as a convenience fallback for
    # clients that omit the trailing slash (308 preserves the HTTP method).
    mcp_app = _get_mcp_http_app()
    if mcp_app is not None:
        from fastapi.responses import RedirectResponse

        from aiteam.mcp import codex_hooks
        from aiteam.services.codex_hook_readiness import READINESS_FIELD

        @app.get("/api/mcp/http-readiness", tags=["mcp"])
        async def _http_mcp_readiness():
            return {"status": "ok", "transport": "streamable-http",
                    "project_context": "connection-cwd-v1", "session_context": "unavailable",
                    READINESS_FIELD: codex_hooks.TOOL}

        @app.api_route("/mcp", methods=["GET", "POST", "DELETE", "PUT", "PATCH", "HEAD", "OPTIONS"],
                       include_in_schema=False)
        async def _mcp_redirect():
            return RedirectResponse("/mcp/", status_code=308)

        app.mount("/mcp/", route_surface(ROUTE_SURFACE)(mcp_app))

        # Codex's hook events arrive there too, as calls of a tool no list shows.
        from aiteam.api.codex_turns import CodexTurns
        from aiteam.mcp.server import hook_channel

        hook_channel.serve(CodexTurns(app).answer)

    # Mount Dashboard static files (must be after API routes to avoid intercepting /api/*)
    _project_root = Path(__file__).resolve().parent.parent.parent.parent
    _dist_dir = pick_dashboard_dist(_project_root, os.environ.get("CLAUDE_PLUGIN_ROOT", ""))
    app.state.dashboard_dist = str(_dist_dir or "")

    if _dist_dir is not None and _dist_dir.is_dir():
        # /assets static resources served directly by StaticFiles
        _assets_dir = _dist_dir / "assets"
        if _assets_dir.is_dir():
            app.mount("/assets", route_surface(ROUTE_SURFACE)(StaticFiles(directory=str(_assets_dir))),
                      name="dashboard-assets")

        # SPA catch-all: all non-API, non-assets, non-mcp paths return index.html
        @app.get("/{path:path}")
        async def spa_fallback(path: str) -> FileResponse:
            if path.startswith("api/") or path.startswith("assets/") or path.startswith("mcp"):
                raise HTTPException(status_code=404)
            index = _dist_dir / "index.html"
            if index.exists():
                return FileResponse(str(index))
            raise HTTPException(status_code=404)

    return app
