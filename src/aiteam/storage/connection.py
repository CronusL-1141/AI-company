"""AI Team OS — Async database connection management.

Provides SQLAlchemy async engine and session management with automatic table creation.
Supports per-project database isolation via EnginePool.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from sqlite3 import Connection as SQLiteConnection

from sqlalchemy import text
from sqlalchemy.dialects import sqlite
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
)
from sqlalchemy.schema import CreateIndex

from aiteam.clock import utc_now
from aiteam.database_path import default_db_path as default_db_path
from aiteam.database_path import resolve_database, sqlite_url
from aiteam.storage import schema_generation
from aiteam.storage.engine_pool import engine_pool
from aiteam.storage.models import CHANNEL_CURRENT_NAME_INDEX, CODEX_HINT_PENDING_INDEX, Base
from aiteam.sync.changelog import reinstall_change_triggers
from aiteam.sync.tables import ORIGIN_COLUMN, SYNCED_TABLES

logger = logging.getLogger(__name__)

# An index build at startup that takes longer is worth a line in the log.
_SLOW_INDEX_SECONDS = 1.0


def _default_db_url() -> str:
    """Build the default database URL (resolved now, not cached).

    An explicit ``AITEAM_DB_PATH`` lets demos, tests and tools point at an
    isolated database; its parent directory may be created (§5.2). The default
    location is only resolved: its directory is never created here.
    """
    configured = default_db_path()
    if configured == Path(":memory:"):
        return sqlite_url(configured)
    db_path = resolve_database(configured)
    url = sqlite_url(db_path)
    if os.environ.get("AITEAM_DB_PATH"):
        db_path.parent.mkdir(parents=True, exist_ok=True)
    return url


_default_url: str | None = None


def default_db_url() -> str:
    """The process's default database URL: resolved on first use, then kept.

    It used to be the import-time constant ``DEFAULT_DB_URL``, which made merely
    importing this module fail (or create a directory) on a machine without a
    data directory. One process keeps one database: the URL does not follow a
    data directory that moves while it runs.
    """
    global _default_url  # noqa: PLW0603
    if _default_url is None:
        _default_url = _default_db_url()
    return _default_url


def sqlite_file(url: str) -> Path | None:
    """The database file a SQLite URL names (``sqlite+aiosqlite:///path``); None for an
    in-memory database or another engine."""
    if "sqlite" not in url or "///" not in url:
        return None
    path = url.split("///", 1)[1]
    return Path(path) if path and path != ":memory:" else None


def __getattr__(name: str):
    # ``DEFAULT_DB_URL`` stays readable for scripts that import it inside a
    # function; it is evaluated on access, never at import.
    if name == "DEFAULT_DB_URL":
        return default_db_url()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def get_engine(db_url: str | None = None) -> AsyncEngine:
    """Get or create an async database engine.

    Uses the global EnginePool to support multiple concurrent databases
    (per-project isolation).

    Args:
        db_url: Database connection URL; uses default when empty.

    Returns:
        AsyncEngine instance.
    """
    url = db_url or default_db_url()
    return engine_pool.get_engine(url)


@asynccontextmanager
async def get_session(
    db_url: str | None = None,
) -> AsyncGenerator[AsyncSession, None]:
    """Context manager for obtaining an async database session.

    Uses the EnginePool to route to the correct database.

    Usage:
        async with get_session() as session:
            result = await session.execute(...)

    Args:
        db_url: Optional database URL.

    Yields:
        AsyncSession instance.
    """
    url = db_url or default_db_url()
    ambient = _unit_of_work.get()
    if ambient is not None and ambient.url == url:
        # Inside a unit of work: one transaction for the whole operation. A savepoint
        # keeps the failure of one call from undoing the others, as separate
        # sessions never did either.
        async with savepoint(ambient.session):
            yield ambient.session
        return
    factory = engine_pool.get_session_factory(url)
    async with factory() as session:
        try:
            yield session
            await _commit(session)
        except Exception:
            await session.rollback()
            raise


async def _commit(session: AsyncSession) -> None:
    """Commit, then tell which tables were written (aiteam.storage.table_writes). The only
    place a session commits: a commit elsewhere would reach no open page."""
    written = session.sync_session.written
    if not session.in_transaction():  # rolled back by its user, with nothing done since
        written.forget()
    try:
        await session.commit()
    except BaseException as error:
        if not isinstance(error, Exception):  # cancelled, and a COMMIT under way runs to its end
            written.tell(observed=False)
        raise
    written.tell()


@asynccontextmanager
async def savepoint(session: AsyncSession) -> AsyncGenerator[None, None]:
    """A part of the session's transaction that can fail without undoing the rest."""
    with session.sync_session.written.savepoint():
        async with session.begin_nested():
            yield


@dataclass
class _UnitOfWork:
    """The session every get_session() of one database shares inside a unit of work,
    and what is to run once it has ended (``afterwards``) or committed (``committed``)."""

    url: str
    session: AsyncSession
    afterwards: list[Callable[[], None]] = field(default_factory=list)
    committed: list[Callable[[], Awaitable[None]]] = field(default_factory=list)


_unit_of_work: ContextVar[_UnitOfWork | None] = ContextVar("aiteam_unit_of_work", default=None)


@asynccontextmanager
async def unit_of_work(
    first_write: Callable[[AsyncSession], Awaitable[None]], db_url: str | None = None,
) -> AsyncGenerator[AsyncSession, None]:
    """Run every repository write of this block in one transaction, committed at the end.

    For a multi-host sync operation, whose effects and bookkeeping (the center's
    receipt, an edge's staged rows) must commit together or not at all, and for one
    hook event (aiteam.api.hook_receipts). ``first_write`` runs first and must take
    the database's write lock (``begin_write``) or write: from then on every change
    recorded until the commit is this operation's. It runs before the block's
    session is shared, so ``begin_write`` takes the lock there. Code in the block
    must not write through another connection to the same database; it would wait
    for this one's lock. Nested ``get_session()`` calls share the session through
    savepoints; an exception rolls everything back.

    A unit of work opened inside one of the same database joins it: ``first_write``
    runs in a savepoint of the outer transaction, which commits for both.
    """
    url = db_url or default_db_url()
    ambient = _unit_of_work.get()
    if ambient is not None and ambient.url == url:
        async with savepoint(ambient.session):
            await first_write(ambient.session)
            yield ambient.session
        return
    factory = engine_pool.get_session_factory(url)
    async with factory() as session:
        work = _UnitOfWork(url, session)
        token = None
        try:
            await first_write(session)
            token = _unit_of_work.set(work)
            yield session
            await _commit(session)
        except BaseException:
            await session.rollback()
            raise
        finally:
            if token is not None:
                _unit_of_work.reset(token)
            for callback in work.afterwards:
                callback()
    for callback in work.committed:
        await callback()


def in_unit_of_work() -> bool:
    """Whether the running task is inside a unit of work, whose write lock it then holds."""
    return _unit_of_work.get() is not None


def after_unit_of_work(callback: Callable[[], None]) -> bool:
    """Have ``callback`` run once the enclosing unit of work has ended, outside it.

    For work that must see what the unit of work wrote (it starts after the commit)
    and must not join its transaction (it runs with no unit of work around it). It
    also runs when the unit of work rolled back. Returns False, and keeps nothing,
    when there is no enclosing unit of work: the caller runs it then.
    """
    ambient = _unit_of_work.get()
    if ambient is None:
        return False
    ambient.afterwards.append(callback)
    return True


def after_commit(callback: Callable[[], Awaitable[None]]) -> bool:
    """Have ``callback`` awaited once the enclosing unit of work has committed, outside it.

    For telling others about a change (a push to the browsers): sent before the
    commit, it could be read back before it is there, or after it was rolled back,
    and a slow receiver would hold the write lock. Dropped when the unit of work
    rolls back. Returns False, and keeps nothing, when there is no enclosing unit
    of work: the caller awaits it then.
    """
    ambient = _unit_of_work.get()
    if ambient is None:
        return False
    ambient.committed.append(callback)
    return True


async def begin_write(session: AsyncSession, *, wait_s: float | None = None) -> None:
    """Take the write lock now (BEGIN IMMEDIATE), for a read-modify-write.

    ``wait_s``: wait at most this long for a lock someone else holds, then raise
    (OperationalError, "database is locked") instead of waiting out the busy
    timeout; for a write a request can do without. Inside a unit of work the lock is
    already held and a BEGIN would fail, so this is then a no-op.
    """
    ambient = _unit_of_work.get()
    if ambient is not None and ambient.session is session:
        return
    if wait_s is None:
        await session.execute(text("BEGIN IMMEDIATE"))
        return
    busy = (await session.execute(text("PRAGMA busy_timeout"))).scalar_one()
    restore = text(f"PRAGMA busy_timeout = {int(busy)}")
    await session.execute(text(f"PRAGMA busy_timeout = {round(wait_s * 1000)}"))
    try:
        await session.execute(text("BEGIN IMMEDIATE"))
    except Exception:  # not a cancellation: that one takes the connection with it
        await session.execute(restore)
        raise
    await session.execute(restore)


COLUMNS_TO_ENSURE: list[tuple[str, str, str]] = [
    ("meetings", "meta_json", "JSON DEFAULT NULL"),
    ("meeting_messages", "metadata_json", "JSON DEFAULT NULL"),
    # Stage J: per-project isolation for ecosystem tables (5 data tables;
    # ecosystem_tags dictionary stays global).
    ("ecosystem_repo_profiles", "project_id", "VARCHAR(36)"),
    ("ecosystem_deep_reviews", "project_id", "VARCHAR(36)"),
    ("ecosystem_repo_tags", "project_id", "VARCHAR(36)"),
    ("ecosystem_relations", "project_id", "VARCHAR(36)"),
    ("ecosystem_scan_runs", "project_id", "VARCHAR(36)"),
    # K5: split dispatch prompt out of demo_log_excerpt
    ("ecosystem_deep_reviews", "dispatch_prompt", "TEXT DEFAULT ''"),
    # v1.5.0-A: EcosystemDeepReview 渐进式漏斗 stage 状态 + 关联会议/集成任务
    ("ecosystem_deep_reviews", "stage_status", "VARCHAR(30) DEFAULT 'queued'"),
    ("ecosystem_deep_reviews", "integration_md", "TEXT DEFAULT ''"),
    ("ecosystem_deep_reviews", "shallow_completed_at", "DATETIME"),
    ("ecosystem_deep_reviews", "architecture_completed_at", "DATETIME"),
    ("ecosystem_deep_reviews", "debated_at", "DATETIME"),
    ("ecosystem_deep_reviews", "stage3_completed_at", "DATETIME"),
    ("ecosystem_deep_reviews", "debate_meeting_id", "VARCHAR(36)"),
    ("ecosystem_deep_reviews", "integration_task_id", "VARCHAR(36)"),
    # v1.5.0-A: EcosystemRepoProfile 浅扫 + 失败追踪 + 活跃集
    ("ecosystem_repo_profiles", "shallow_summary", "TEXT DEFAULT ''"),
    ("ecosystem_repo_profiles", "last_shallow_refreshed_at", "DATETIME"),
    ("ecosystem_repo_profiles", "is_deleted", "BOOLEAN DEFAULT 0"),
    ("ecosystem_repo_profiles", "is_private_now", "BOOLEAN DEFAULT 0"),
    ("ecosystem_repo_profiles", "last_fetch_error", "TEXT DEFAULT ''"),
    ("ecosystem_repo_profiles", "fetch_failure_count", "INTEGER DEFAULT 0"),
    ("ecosystem_repo_profiles", "is_active", "BOOLEAN DEFAULT 1"),
    ("ecosystem_repo_profiles", "active_rank", "INTEGER"),
    # v1.5.3: worker pool claim 字段
    ("ecosystem_deep_reviews", "claimed_by", "TEXT"),
    ("ecosystem_deep_reviews", "claimed_at", "DATETIME"),
    ("ecosystem_deep_reviews", "quality_score", "INTEGER"),
    ("ecosystem_deep_reviews", "quality_notes", "TEXT"),
    ("ecosystem_deep_reviews", "reviewed_by", "TEXT"),
    ("ecosystem_deep_reviews", "reviewed_at", "DATETIME"),
    # v1.6.0-P0: multi-source fields on ecosystem_repo_profiles
    ("ecosystem_repo_profiles", "canonical_id", "VARCHAR(200)"),
    ("ecosystem_repo_profiles", "source_kind", "VARCHAR(20) DEFAULT 'github'"),
    ("ecosystem_repo_profiles", "last_active_status", "VARCHAR(20)"),
    ("ecosystem_repo_profiles", "last_status_change_at", "DATETIME"),
    # v1.6.0-P0.4: NormalizedSignal fields on ecosystem_repo_profiles
    ("ecosystem_repo_profiles", "popularity_percentile", "FLOAT"),
    ("ecosystem_repo_profiles", "activity_score", "FLOAT"),
    # v1.6.0-P1.A: manual status fields for human-flagged no-value repos
    ("ecosystem_repo_profiles", "manual_status", "VARCHAR(20)"),
    ("ecosystem_repo_profiles", "manual_status_reason", "TEXT"),
    ("ecosystem_repo_profiles", "manual_status_set_at", "DATETIME"),
    ("ecosystem_repo_profiles", "manual_status_set_by", "VARCHAR(100)"),
    # v1.6.0-P1 hotfix: new semantically-correct columns for index_diffs schema
    ("ecosystem_index_diffs", "github_archived_changed_count", "INTEGER DEFAULT 0"),
    ("ecosystem_index_diffs", "removed_from_query_count", "INTEGER DEFAULT 0"),
    # v1.6.0-P1.C-1: which search queries first/subsequently discovered this repo
    ("ecosystem_repo_profiles", "discovered_via_queries", "TEXT DEFAULT NULL"),
    # v1.6.1 multi-source: sources JSON list + primary_source enum
    # sources = [{kind, id, stars/likes, url, last_seen_at}, ...]
    # primary_source = "github" / "hf_space" / "gitlab" — decides canonical_id & UI primary link
    ("ecosystem_repo_profiles", "sources", "TEXT DEFAULT NULL"),
    ("ecosystem_repo_profiles", "primary_source", "VARCHAR(20) DEFAULT 'github'"),
    # v1.6.0 event sourcing: ecosystem_repo_events columns (table created by create_all,
    # these entries guard against future column additions on existing DBs)
    ("ecosystem_repo_events", "payload_json", "TEXT"),
    ("ecosystem_repo_events", "source", "VARCHAR(20) DEFAULT 'scanner'"),
    ("ecosystem_repo_events", "scan_run_id", "VARCHAR(36)"),
    ("ecosystem_repo_events", "from_status", "VARCHAR(20)"),
    ("ecosystem_repo_events", "to_status", "VARCHAR(20)"),
    ("ecosystem_repo_events", "reason", "TEXT"),
    # v1.7.0: shallow batch management
    ("ecosystem_deep_reviews", "batch_id", "VARCHAR(36)"),
    # v1.6.1 Phase 2: alert threshold migrated from scan_profile to settings
    ("ecosystem_project_settings", "alert_max_new_per_scan", "INTEGER DEFAULT 50"),
    # v1.6.1 Phase 2: scan run real metadata change counter
    ("ecosystem_scan_runs", "metadata_changed_count", "INTEGER DEFAULT 0"),
    # v1.6.2 Workflow 观测层 Phase2: live 追踪水位列（既有文件库 ALTER 补齐；
    # 新库/内存库由 models.py Mapped 列经 create_all 直接建齐）
    ("workflow_runs", "journal_offset", "INTEGER DEFAULT 0"),
    ("workflow_runs", "source_fingerprint", "VARCHAR(64) DEFAULT ''"),
    ("workflow_runs", "live_tokens", "INTEGER DEFAULT 0"),
    ("workflow_runs", "last_activity_at", "DATETIME"),
    # 跨项目修复A：回执 transcript_dir 持久化（live/终态直接寻址）
    ("workflow_runs", "transcript_dir", "VARCHAR(500) DEFAULT ''"),
    ("workflow_agents", "last_activity_at", "DATETIME"),
    # 记忆系统 v2 P1：方向层激活——memories 表加 4 列（既有库 ALTER 补齐；
    # 新库/内存库由 models.py Mapped 列经 create_all 直接建齐）
    ("memories", "kind", "VARCHAR(20) DEFAULT 'preference'"),
    ("memories", "invalid_at", "DATETIME"),
    ("memories", "invalidated_by", "VARCHAR(36)"),
    ("memories", "source_refs", "JSON DEFAULT '[]'"),
    # agent 复用治理 P1（批次 1B）：sub-agent 上下文水位台账列（既有库 ALTER 补齐；
    # 新库/内存库由 models.py Mapped 列经 create_all 直接建齐）。设计见
    # docs/agent-reuse-design.md §4.3。reuse_domain 为 P2 决策层预留，P1 不写入。
    ("agents", "ctx_tokens", "INTEGER"),
    ("agents", "ctx_window", "INTEGER"),
    ("agents", "ctx_pct", "FLOAT"),
    ("agents", "transcript_path", "TEXT"),
    ("agents", "ctx_measured_at", "DATETIME"),
    ("agents", "reuse_domain", "VARCHAR(200)"),
    # 计费口径的 token 归因（ctx_* 是"上下文水位"，两者不是一回事，故分列存）。
    # 由 SubagentStop 从子 agent transcript 解析回填，见 services/token_attribution.py。
    ("agents", "input_tokens", "INTEGER"),
    ("agents", "output_tokens", "INTEGER"),
    ("agents", "cache_creation_tokens", "INTEGER"),
    ("agents", "cache_read_tokens", "INTEGER"),
    ("agents", "tokens_measured_at", "DATETIME"),
    # token 用量归因 v1 阶段 0：上面四层数的来源审计（transcript / alias_fallback；
    # NULL = 未采集）。见 docs/token-attribution-v1-design.md §2.6。
    ("agents", "tokens_source", "VARCHAR(20)"),
    # harness 维度（Codex 兼容 P0-1，r5 §4.4）。五列 DDL 与 models.py 的 Mapped 列
    # 逐字同文；全部 nullable、无 DEFAULT、无 UNIQUE、**无 DATETIME**——不带时间戳
    # 是刻意的，绕开 UTC 平移换算面（旧备份恢复的时钟制式陷阱）。
    # 观测字段默认留空：NULL = 未标注，不等于 claude-code，历史行不回填。
    # dispatch_call_id 刻意无唯一索引（来源链可失落亦可重名，见 types.Agent 注释）。
    ("agents", "harness", "VARCHAR(20)"),
    ("agents", "harness_version", "VARCHAR(40)"),
    ("agents", "dispatch_call_id", "VARCHAR(64)"),
    # output_tokens 的子集层，不进 _TOKEN_LEDGER_COLUMNS、不参与四层求和。
    ("agents", "reasoning_output_tokens", "INTEGER"),
    # 用量归因的行级标记（按用户 2026-09-30 的裁定）：不是真实派工/会话的行打标后排除出
    # 全部统计（行不删）；只有合成错误行的 transcript 记下"没有可计用量"的结论。
    ("agents", "attribution_exclusion", "VARCHAR(32)"),
    ("agents", "attribution_exclusion_of", "VARCHAR(36)"),
    ("agents", "usage_unmeasurable", "VARCHAR(32)"),
    # 轮次身份：CC 载荷无此概念，CC 行恒为 NULL；Codex 侧承载 turn_attribution。
    ("agent_activities", "turn_id", "VARCHAR(64)"),
    # 批 8.5 简报可筛选性：leader_briefings 加 tags（JSON list）。project_id 早已
    # 由 briefing_add 自动盖章，缺的是主题维度——决策队列长了以后按项目+标签才筛得动。
    ("leader_briefings", "tags", "JSON DEFAULT '[]'"),
    # 批 9 cc_task_bridge（hook 已退役，列保留）：tasks 记住来源 CC 任务 id，作为镜像的幂等键。
    ("tasks", "cc_task_id", "VARCHAR(64)"),
    # 信道未读：消息的归属项目，未读判定按项目隔离以免读错项目的信。历史行留 NULL。
    # 同批新增的 channel_read_cursors 是整张新表，走 create_all，**不**登记在此。
    ("channel_messages", "project_id", "VARCHAR(36)"),
    ("channel_identity_declarations", "add_tasks", "JSON"),
    ("channel_identity_declarations", "drop_tasks", "JSON"),
    ("channel_identity_declarations", "details", "JSON"),
    # 点名唤醒台账：写入时目标的空闲状态，旧行缺少这项观测，留 NULL。
    ("channel_wake_deliveries", "target_idle", "BOOLEAN"),
    # 只有正文投递能随回合推进水位。升级前的行缺少正文证据，留 NULL。
    ("channel_wake_deliveries", "body_sent", "BOOLEAN"),
    ("channel_wake_deliveries", "codex_wake_id", "VARCHAR(36)"),
    ("channel_wake_deliveries", "codex_hint_pending", "BOOLEAN"),
    ("channel_wake_deliveries", "codex_route", "VARCHAR(16) NOT NULL DEFAULT ''"),
    ("channel_wake_deliveries", "merged_into", "VARCHAR(64)"),
    ("channel_wake_deliveries", "sender_session_id", "VARCHAR(256)"),
    ("channel_wake_deliveries", "target_window_id", "VARCHAR(64)"),
    ("channel_wake_deliveries", "queue_item_id", "VARCHAR(36)"),
    # User notices (docs/user-notice-design.md). Both tables are new and come
    # from create_all; their non-key columns are listed anyway so a database that
    # got an earlier shape of them is repaired rather than broken. NOT NULL
    # columns need a DEFAULT to be addable by ALTER TABLE.
    ("notices", "catalog_id", "VARCHAR(64) NOT NULL DEFAULT ''"),
    ("notices", "variant", "VARCHAR(64) NOT NULL DEFAULT ''"),
    ("notices", "params", "JSON DEFAULT '{}'"),
    ("notices", "project_id", "VARCHAR(64) NOT NULL DEFAULT ''"),
    ("notices", "session_id", "VARCHAR(256) NOT NULL DEFAULT ''"),
    ("notices", "host", "VARCHAR(16) NOT NULL DEFAULT ''"),
    ("notices", "source", "VARCHAR(100) NOT NULL DEFAULT ''"),
    ("notices", "status", "VARCHAR(20) NOT NULL DEFAULT 'active'"),
    ("notices", "snoozed_until", "DATETIME"),
    ("notices", "first_seen_at", "DATETIME NOT NULL DEFAULT '1970-01-01 00:00:00'"),
    ("notices", "last_seen_at", "DATETIME NOT NULL DEFAULT '1970-01-01 00:00:00'"),
    ("notices", "cleared_at", "DATETIME"),
    ("notice_deliveries", "key", "VARCHAR(512) NOT NULL DEFAULT ''"),
    ("notice_deliveries", "host", "VARCHAR(16) NOT NULL DEFAULT ''"),
    ("notice_deliveries", "session_id", "VARCHAR(256) NOT NULL DEFAULT ''"),
    ("notice_deliveries", "event", "VARCHAR(64) NOT NULL DEFAULT ''"),
    ("notice_deliveries", "channel_reliable", "BOOLEAN NOT NULL DEFAULT 1"),
    ("notice_deliveries", "language", "VARCHAR(8) NOT NULL DEFAULT 'en'"),
    ("notice_deliveries", "claimed_at", "DATETIME NOT NULL DEFAULT '1970-01-01 00:00:00'"),
    ("notice_deliveries", "emitted_at", "DATETIME"),
    ("notice_deliveries", "confirmed_at", "DATETIME"),
    ("notice_deliveries", "refired_at", "DATETIME"),
    ("notice_deliveries", "lost_at", "DATETIME"),
    # Context generation a delivery row was first given in (docs/user-notice-design.md
    # §17.10); old rows get "", the generation of a request that sends none.
    ("notice_deliveries", "context_gen", "VARCHAR(64) NOT NULL DEFAULT ''"),
    # Codex usage journal: the recording order and the payload keys the prediction
    # looks facts up by. Existing rows are filled from their payloads by
    # _backfill_codex_usage_observations, which also creates the indexes.
    ("codex_usage_observations", "seq", "INTEGER"),
    ("codex_usage_observations", "kind", "VARCHAR(16)"),
    ("codex_usage_observations", "occurred_at", "DATETIME"),
    ("codex_usage_observations", "response_id", "VARCHAR(256)"),
    ("codex_usage_observations", "session_id", "VARCHAR(256)"),
    # Multi-host sync: the node a synced row was created on (OriginNodeMixin).
    # Existing rows get the empty origin, "not recorded", and are never backfilled.
    *((table, ORIGIN_COLUMN, "VARCHAR(64) NOT NULL DEFAULT ''") for table in sorted(SYNCED_TABLES)),
    # Multi-host sync, phase 1: the clock floor and the center's baseline (SyncStateModel).
    ("sync_state", "hlc", "VARCHAR(128) NOT NULL DEFAULT ''"),
    ("sync_state", "baseline_seq", "INTEGER NOT NULL DEFAULT 0"),
    ("sync_state", "pruned_seq", "INTEGER NOT NULL DEFAULT 0"),
    # Multi-host sync, phase 2: the session face going up (SyncPeerModel), and the
    # number a fact taken in from another node had there (CodexUsageObservationModel).
    ("sync_peers", "up_cursor", "INTEGER NOT NULL DEFAULT 0"),
    ("sync_peers", "up_pruned", "INTEGER NOT NULL DEFAULT 0"),
    ("sync_state", "registered_node", "VARCHAR(64) NOT NULL DEFAULT ''"),
    ("sync_state", "registered_role", "VARCHAR(16) NOT NULL DEFAULT ''"),
    ("sync_state", "hardware_uuid", "VARCHAR(64) NOT NULL DEFAULT ''"),
    ("codex_usage_observations", "origin_seq", "INTEGER"),
    # The thread a charge counts under (docs/usage-overview-design.md §4.4).
    ("codex_usage_charges", "source_id", "VARCHAR(256)"),
    # Subagent execution lanes (docs/subagent-execution-lanes-design.md §6.7): the
    # dispatch record table is new and comes from create_all; its non-key columns are
    # listed so a database that got an earlier shape of it is repaired, as for notices.
    ("agent_dispatches", "kind", "VARCHAR(16) NOT NULL DEFAULT 'dispatch'"),
    ("agent_dispatches", "call_id", "VARCHAR(100)"),
    ("agent_dispatches", "caller_agent_id", "VARCHAR(36)"),
    ("agent_dispatches", "subject_host_id", "VARCHAR(100)"),
    ("agent_dispatches", "harness", "VARCHAR(20)"),
    ("agent_dispatches", "title", "VARCHAR(200) NOT NULL DEFAULT ''"),
    ("agent_dispatches", "agent_type", "VARCHAR(100) NOT NULL DEFAULT ''"),
    ("agent_dispatches", "model", "VARCHAR(100) NOT NULL DEFAULT ''"),
    ("agent_dispatches", "body_head", "TEXT NOT NULL DEFAULT ''"),
    ("agent_dispatches", "occurred_at", "DATETIME NOT NULL DEFAULT '1970-01-01 00:00:00'"),
    ("agent_dispatches", "source", "VARCHAR(16) NOT NULL DEFAULT 'hook'"),
    ("agents", "codex_home_dir", "TEXT"),
    ("agents", "codex_host_pid", "INTEGER"),
    ("agents", "codex_host_started_at", "REAL"),
    # Codex 工具调用的结束时刻：工具事件不再落 events 以后它只记在这里（任务 c1ab91a7）。
    ("agent_activities", "ended_at", "DATETIME"),
    # 工具调用的事件改从活动行读出：哪些阶段的事件读自本行，以及事件里行上没有的字段（任务 c1ab91a7）。
    ("agent_activities", "tool_events", "JSON"),
    # Where the calls without a result start in a transcript: for a database whose
    # position table is from before it (docs/architecture.md, tool call records).
    ("cc_transcript_positions", "open", "JSON NOT NULL DEFAULT '{}'"),
    # Codex 用量游标：文件是否已出现新格式行。放在 payload 外，旧版本校验 payload 时不认识它（任务 c1ab91a7）。
    ("codex_usage_source_cursors", "ledger_seen", "BOOLEAN"),
]


# Indexes the SQLAlchemy create_all path emits for new DBs. Existing DBs need an
# explicit CREATE INDEX IF NOT EXISTS migration (_ensure_indexes).
# Each entry: (index_name, table, columns_csv).
# (name, table, columns[, partial index condition])
INDEXES_TO_ENSURE: list[tuple[str, ...]] = [
    # Tool calls whose events are read from their row, newest first (storage.tool_call_events).
    ("ix_agent_activities_tool_events_time", "agent_activities", "timestamp", "tool_events IS NOT NULL"),
    (
        "ix_ecosystem_profiles_project_stars",
        "ecosystem_repo_profiles",
        "project_id, stars",
    ),
    (
        "ix_ecosystem_profiles_project_category_stars",
        "ecosystem_repo_profiles",
        "project_id, relevance_category, stars",
    ),
    (
        "ix_ecosystem_profiles_project_lang_stars",
        "ecosystem_repo_profiles",
        "project_id, language, stars",
    ),
    (
        "ix_ecosystem_profiles_project_pushed",
        "ecosystem_repo_profiles",
        "project_id, pushed_at",
    ),
    (
        "ix_ecosystem_profiles_project_archived_stars",
        "ecosystem_repo_profiles",
        "project_id, is_archived, stars",
    ),
    # v1.5.0-A perf — active set hot path (filter is_active + sort by stars)
    (
        "ix_ecosystem_profiles_project_active_stars",
        "ecosystem_repo_profiles",
        "project_id, is_active, stars",
    ),
    (
        "ix_ecosystem_profiles_project_deleted_private",
        "ecosystem_repo_profiles",
        "project_id, is_deleted, is_private_now",
    ),
    # v1.5.0-A: status snapshot table indexes
    (
        "ix_eco_status_snap_repo_time",
        "ecosystem_repo_status_snapshots",
        "repo_id, snapshot_at",
    ),
    (
        "ix_eco_status_snap_scan_run",
        "ecosystem_repo_status_snapshots",
        "scan_run_id",
    ),
    (
        "ix_eco_status_snap_project_repo",
        "ecosystem_repo_status_snapshots",
        "project_id, repo_id",
    ),
    # v1.5.0-A: deep_review stage_status filter
    (
        "ix_ecosystem_deep_reviews_stage_status",
        "ecosystem_deep_reviews",
        "stage_status",
    ),
    # 信道未读：先按项目收窄再比时间水位。老库的 channel_messages 已存在，
    # create_all 不会给它补索引，故必须显式登记在此。
    (
        "idx_channel_msgs_project_created",
        "channel_messages",
        "project_id, created_at",
    ),
    # Execution lanes: every read starts from a session's agents (aiteam.storage.lane_queries).
    (
        "ix_agents_session_id",
        "agents",
        "session_id",
    ),
    # Dispatch records (AgentDispatchModel): same names as the ORM indexes, for a
    # database that got an earlier shape of the table.
    (
        "ix_agent_dispatches_session_time",
        "agent_dispatches",
        "session_id, occurred_at",
    ),
    (
        "ix_agent_dispatches_subject_host_id",
        "agent_dispatches",
        "subject_host_id",
    ),
    # The two tables that grow with every tool call (EventModel, AgentActivityModel say
    # what each index serves). The first start on a large database builds them once.
    (
        "ix_events_timestamp",
        "events",
        "timestamp",
    ),
    (
        "ix_events_type_timestamp",
        "events",
        "type, timestamp",
    ),
    (
        "ix_agent_activities_agent_time",
        "agent_activities",
        "agent_id, timestamp, tool_name, status, duration_ms",
    ),
    (
        "ix_agent_activities_time",
        "agent_activities",
        "timestamp, agent_id, status",
    ),
]

# Indexes earlier versions built that nothing needs any more. The rows stay; only the
# index goes, and it can be built again. Each entry: (index_name, why it goes).
INDEXES_TO_DROP: list[tuple[str, str]] = [
    # Its only reader, the compact checkpoint route, went with task 96b711b2 (task 056c4742).
    ("ix_events_compact_checkpoint", "partial index without a reader"),
    # Left prefixes of a composite index on the same table, which serves the same lookups.
    ("ix_events_type", "prefix of ix_events_type_timestamp"),
    ("ix_agent_activities_agent_id", "prefix of ix_agent_activities_agent_time"),
    ("ix_codex_usage_observations_source_id", "prefix of ix_codex_usage_observations_source_kind_seq"),
    # One value in the whole table (the Codex home of this machine): it selects nothing.
    ("ix_codex_usage_observations_source_namespace", "a single value"),
]


def _column_exists(con: object, table: str, column: str) -> bool:
    """Return True if *column* exists in *table* (uses PRAGMA table_info)."""

    rows = con.execute(f"PRAGMA table_info({table})")  # type: ignore[union-attr]
    return any(row[1] == column for row in rows)


def _table_exists(con: object, table: str) -> bool:
    """Return True if *table* exists in the SQLite DB."""
    rows = list(
        con.execute(  # type: ignore[union-attr]
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (table,),
        )
    )
    return bool(rows)


def _sqlite_migrate(db_path: str) -> None:
    """Idempotent schema migrations for SQLite DBs using stdlib sqlite3.

    SQLAlchemy create_all only creates missing tables, not missing columns.
    Each entry in COLUMNS_TO_ENSURE is checked via PRAGMA table_info and
    ALTER TABLE'd only when absent, making all runs safe to repeat.

    Stage J: also rebuild the legacy column-level UNIQUE on
    ecosystem_repo_profiles.repo_full_name into a (project_id, repo_full_name)
    composite unique index, so the same repo can coexist across projects.
    """
    import sqlite3

    con = sqlite3.connect(db_path)
    try:
        # Concurrent first-start/upgrade: wait for the write lock instead of
        # failing immediately (stdlib connection does not inherit the
        # busy_timeout configured on the SQLAlchemy engine side).
        con.execute("PRAGMA busy_timeout=30000")
        for table, col, ddl in COLUMNS_TO_ENSURE:
            # Skip when the table itself does not exist yet (e.g. create_all
            # hasn't been called when migration runs against an empty DB).
            if not _table_exists(con, table):
                continue
            if not _column_exists(con, table, col):
                try:
                    con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
                    con.commit()
                except sqlite3.OperationalError as exc:
                    # e.g. lock contention or a concurrent process already
                    # added the column — do not crash startup, next run retries.
                    logger.warning(
                        "Skip ALTER TABLE %s ADD COLUMN %s: %s", table, col, exc
                    )

        # The channel identity upgrade runs after create_all builds the new task table.
        if _table_exists(con, "channel_session_tasks"):
            _migrate_channel_identity(con)

        if _column_exists(con, "channel_wake_deliveries", "codex_hint_pending"):
            hint_index = CreateIndex(CODEX_HINT_PENDING_INDEX, if_not_exists=True)
            try:
                con.execute(str(hint_index.compile(dialect=sqlite.dialect())))
                con.commit()
            except sqlite3.OperationalError as exc:
                logger.warning("Skip Codex tool hint index: %s", exc)

        if _table_exists(con, "codex_usage_observations"):
            _backfill_codex_usage_observations(con)

        if _table_exists(con, "codex_usage_source_cursors"):
            _prune_superseded_codex_cursors(con)

        if _table_exists(con, "ecosystem_repo_profiles"):
            _ensure_ecosystem_profile_project_unique(con)
        _ensure_indexes(con)

        # B1: agents.cc_tool_use_id partial UNIQUE (dedup existing rows first).
        if _table_exists(con, "agents"):
            _ensure_agents_cc_tool_use_id_unique(con)

        # Delivery identity (key, host, session, context generation): the unit index
        # replaces the pre-context three-column one, which would refuse a second context.
        if _table_exists(con, "notice_deliveries"):
            _ensure_notice_unit_index(con)

        _drop_indexes(con)

        # 任务墙摘要按时间读未关任务的 memo（docs/task-wall-digest-design.md）。
        if _table_exists(con, "task_memos"):
            _ensure_task_memo_time_index(con)

        # v1.6.0-P0: backfill canonical_id + source_kind for existing github repos
        if _table_exists(con, "ecosystem_repo_profiles"):
            _backfill_v160_repo_profile_fields(con)

        # v1.6.0 event sourcing: backfill existing status_changes into events table
        if _table_exists(con, "ecosystem_status_changes") and _table_exists(con, "ecosystem_repo_events"):
            _backfill_status_changes_to_events(con)

        # v1.6.0 P2: backfill discovered events for old repos (first_seen_at set but no event)
        if _table_exists(con, "ecosystem_repo_profiles") and _table_exists(con, "ecosystem_repo_events"):
            _backfill_discovered_events(con)
    finally:
        con.close()


def _migrate_channel_identity(con: SQLiteConnection) -> None:
    """Upgrade local channel identity state after create_all (single-name design §4.4)."""
    with con:
        con.execute("BEGIN IMMEDIATE")
        current_names_index = CreateIndex(CHANNEL_CURRENT_NAME_INDEX, if_not_exists=True)
        con.execute(str(current_names_index.compile(dialect=sqlite.dialect())))
        con.execute("DROP INDEX IF EXISTS uq_channel_names_session_kind")
        con.execute(
            """
            INSERT INTO channel_session_tasks (session_id, task_id, project_id, active, applied_at, source)
            SELECT session_id, task_id, project_id, 1, COALESCE(task_applied_at, updated_at), 'upgrade'
            FROM channel_session_identities
            WHERE task_id IS NOT NULL AND task_id <> ''
            ON CONFLICT (session_id, task_id) DO NOTHING
            """
        )
        # The old E10 keys include a name after the colon. The new session keys
        # use a separate prefix, even if an old declared name was literally "session".
        con.execute(
            """
            UPDATE notices
            SET status = 'cleared', cleared_at = ?
            WHERE status IN ('active', 'snoozed')
              AND (catalog_id = 'channel_shared_mention'
                   OR (catalog_id = 'channel_mention' AND key GLOB 'channel_mention:*'))
            """,
            (utc_now().strftime("%Y-%m-%d %H:%M:%S.%f"),),
        )


# The payload's ISO time as the stored UtcDateTime text ("YYYY-MM-DD HH:MM:SS.ffffff").
_JOURNAL_TIME = "json_extract(payload, '$.occurred_at')"
_JOURNAL_OCCURRED_AT_SQL = (
    f"CASE WHEN {_JOURNAL_TIME} GLOB '????-??-??T??:??:??Z' "
    f"THEN replace(substr({_JOURNAL_TIME}, 1, 19), 'T', ' ') || '.000000' "
    f"WHEN {_JOURNAL_TIME} GLOB '????-??-??T??:??:??.??????Z' "
    f"THEN replace(substr({_JOURNAL_TIME}, 1, 26), 'T', ' ') END"
)
_JOURNAL_INDEXES = (
    "CREATE UNIQUE INDEX IF NOT EXISTS ix_codex_usage_observations_seq ON codex_usage_observations (seq)",
    "CREATE INDEX IF NOT EXISTS ix_codex_usage_observations_occurred_at ON codex_usage_observations (occurred_at)",
    "CREATE INDEX IF NOT EXISTS ix_codex_usage_observations_response_id ON codex_usage_observations (response_id)",
    "CREATE INDEX IF NOT EXISTS ix_codex_usage_observations_session_kind_seq "
    "ON codex_usage_observations (session_id, kind, seq)",
    "CREATE INDEX IF NOT EXISTS ix_codex_usage_observations_source_kind_seq "
    "ON codex_usage_observations (source_id, kind, seq)",
    "CREATE INDEX IF NOT EXISTS ix_codex_usage_observations_counts "
    "ON codex_usage_observations (occurred_at, session_id) WHERE kind = 'legacy'",
)


# Read positions saved under the file identity before the current one (inode-v2): only
# those lack the file's size and time, which every scan since has saved. A file is
# told by its storage and the digest of its first bytes.
_SUPERSEDED_CURSORS_SQL = """
WITH cursors AS (
    SELECT source_id, source_namespace AS storage,
           json_extract(payload, '$.prefix_sha256') AS file,
           json_extract(payload, '$.source_mtime_ns') IS NULL AS earlier,
           json_extract(payload, '$.offset') AS offset
    FROM codex_usage_source_cursors
    WHERE json_extract(payload, '$.prefix_length') > 0
),
current_files AS (SELECT DISTINCT storage, file FROM cursors WHERE NOT earlier),
earlier AS (
    SELECT source_id, (storage, file) IN (SELECT storage, file FROM current_files) AS read_again,
           row_number() OVER (PARTITION BY storage, file ORDER BY offset DESC, source_id) AS rank
    FROM cursors WHERE earlier
)
DELETE FROM codex_usage_source_cursors
WHERE source_id IN (SELECT source_id FROM earlier WHERE read_again OR rank > 1)
"""


def _prune_superseded_codex_cursors(con: object) -> None:
    """Delete the read positions no read takes any more, keeping one for each file read only under them.

    The reads look a file up by its current identity, so a position saved under an
    earlier one is never read. It goes when the file has a current position too, and
    for a file read only under earlier identities (deleted before this version read
    it) all but the furthest read go: that one still names the thread the file was.
    A position can be rebuilt: a file read again from its start records nothing
    twice. Idempotent; a locked database is skipped and the next start retries.
    """
    import sqlite3

    if not isinstance(con, sqlite3.Connection):
        return  # pragma: no cover
    try:
        con.execute("BEGIN IMMEDIATE")
        before = con.total_changes
        con.execute(_SUPERSEDED_CURSORS_SQL)
        pruned = con.total_changes - before  # rowcount is -1 for a statement that opens with WITH
        con.commit()
    except sqlite3.OperationalError as exc:
        con.rollback()
        logger.warning("Skip pruning superseded Codex read positions: %s", exc)
        return
    if pruned:
        logger.info("Pruned %d superseded Codex read positions", pruned)


def _backfill_codex_usage_observations(con: object) -> None:
    """Fill the journal's lookup columns on rows saved before they existed.

    Idempotent: only rows without ``seq`` are touched. They are numbered after any
    already numbered row, in recording order (saved_at, observation_id); their
    payloads are immutable, so the copied keys never go stale. One pass over
    ~280K rows takes seconds and happens once, at the first start after upgrade.
    """
    import sqlite3
    from datetime import UTC, datetime

    if not isinstance(con, sqlite3.Connection):
        return  # pragma: no cover
    table = "codex_usage_observations"
    if not all(_column_exists(con, table, column)
               for column in ("seq", "kind", "occurred_at", "response_id", "session_id")):
        return  # an ALTER above was skipped; the next start retries
    try:
        if con.execute(f"SELECT 1 FROM {table} WHERE seq IS NULL LIMIT 1").fetchone() is not None:  # noqa: S608
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                f"UPDATE {table} SET kind = json_extract(payload, '$.kind'), "  # noqa: S608
                "response_id = json_extract(payload, '$.response_id'), "
                "session_id = json_extract(payload, '$.session_id'), "
                f"occurred_at = {_JOURNAL_OCCURRED_AT_SQL} WHERE seq IS NULL"
            )
            # Any other spelling of the offset is converted exactly in Python.
            for observation_id, raw in con.execute(
                f"SELECT observation_id, {_JOURNAL_TIME} FROM {table} "  # noqa: S608
                f"WHERE seq IS NULL AND occurred_at IS NULL AND {_JOURNAL_TIME} IS NOT NULL"
            ).fetchall():
                moment = datetime.fromisoformat(raw).astimezone(UTC).replace(tzinfo=None)
                con.execute(f"UPDATE {table} SET occurred_at = ? WHERE observation_id = ?",  # noqa: S608
                            (moment.strftime("%Y-%m-%d %H:%M:%S.%f"), observation_id))
            offset = con.execute(f"SELECT COALESCE(MAX(seq), 0) FROM {table}").fetchone()[0]  # noqa: S608
            con.execute(
                f"UPDATE {table} SET seq = ordered.n + ? FROM ("  # noqa: S608
                "SELECT observation_id AS id, row_number() OVER (ORDER BY saved_at, observation_id) AS n "
                f"FROM {table} WHERE seq IS NULL) AS ordered WHERE {table}.observation_id = ordered.id",
                (offset,),
            )
            con.commit()
        for statement in _JOURNAL_INDEXES:
            con.execute(statement)
        con.commit()
    except (sqlite3.OperationalError, sqlite3.IntegrityError, ValueError) as exc:
        con.rollback()
        logger.warning("Skip codex usage journal backfill: %s", exc)


def _ensure_notice_unit_index(con: object) -> None:
    """Re-assert the unique delivery index on notice_deliveries, then drop the old one (idempotent).

    Same name as the ORM ``Index(..., unique=True)``, so on a database built by
    create_all the create is a no-op. The pre-context index
    ``uq_notice_deliveries_claim`` (key, host, session_id) goes only once the new
    one exists: where it exists the three columns hold no duplicates, so four
    cannot either. Delivery rows are observation records, so duplicates left by
    a table that lived without any index are never deleted here: the index is
    skipped with a warning, the rows stay, and the give statement's guard alone
    arbitrates (docs/user-notice-design.md §17.10).
    """
    import sqlite3

    if not isinstance(con, sqlite3.Connection):
        return  # pragma: no cover
    if not _column_exists(con, "notice_deliveries", "context_gen"):
        return  # its ALTER above was skipped; the next start retries
    try:
        con.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_notice_deliveries_unit "
            "ON notice_deliveries (key, host, session_id, context_gen)"
        )
        con.execute("DROP INDEX IF EXISTS uq_notice_deliveries_claim")
        con.commit()
    except (sqlite3.OperationalError, sqlite3.IntegrityError) as exc:
        logger.warning("Skip notice delivery index: %s", exc)


def _ensure_indexes(con: object) -> None:
    """Build the INDEXES_TO_ENSURE this database does not have yet.

    Each index is committed on its own: one that cannot be built (a locked database, a
    full disk) is reported and retried at the next start, and keeps none of the others
    from being built. Reads work without it, only slower.
    """
    import sqlite3

    if not isinstance(con, sqlite3.Connection):
        return  # pragma: no cover

    present = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type IN ('index', 'table')")}
    for name, table, columns, *where in INDEXES_TO_ENSURE:
        if name in present or table not in present:
            continue
        started = time.monotonic()
        try:
            condition = f" WHERE {where[0]}" if where else ""
            con.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {table} ({columns}){condition}")
            con.commit()
        except sqlite3.OperationalError as exc:
            con.rollback()
            logger.warning("Skip CREATE INDEX %s: %s", name, exc)
            continue
        if (elapsed := time.monotonic() - started) > _SLOW_INDEX_SECONDS:
            logger.info("Built index %s on %s in %.1fs", name, table, elapsed)


def _backfill_v160_repo_profile_fields(con: object) -> None:
    """v1.6.0-P0: backfill canonical_id and source_kind for existing github repos.

    Idempotent: only updates rows where canonical_id IS NULL.
    Maps is_active to last_active_status (True->'active', False->'inactive').
    """
    import sqlite3

    if not isinstance(con, sqlite3.Connection):
        return  # pragma: no cover

    try:
        # backfill canonical_id = 'github/' + repo_full_name where NULL
        con.execute(
            "UPDATE ecosystem_repo_profiles "
            "SET canonical_id = 'github/' || repo_full_name "
            "WHERE canonical_id IS NULL AND repo_full_name IS NOT NULL"
        )
        # backfill source_kind = 'github' where NULL or empty
        con.execute(
            "UPDATE ecosystem_repo_profiles "
            "SET source_kind = 'github' "
            "WHERE source_kind IS NULL OR source_kind = ''"
        )
        # backfill last_active_status from is_active where NULL
        con.execute(
            "UPDATE ecosystem_repo_profiles "
            "SET last_active_status = CASE WHEN is_active = 1 THEN 'active' ELSE 'inactive' END "
            "WHERE last_active_status IS NULL"
        )
        con.commit()
    except sqlite3.OperationalError:
        pass  # columns may not exist yet in empty DB — create_all handles that


def _backfill_status_changes_to_events(con: object) -> None:
    """v1.6.0 event sourcing: migrate existing ecosystem_status_changes rows into ecosystem_repo_events.

    Idempotent: only inserts rows where the source id does not already appear in events.
    Existing status_changes are preserved (not deleted) for backward compat.
    """
    import json
    import sqlite3

    if not isinstance(con, sqlite3.Connection):
        return  # pragma: no cover

    try:
        rows = con.execute(
            "SELECT id, repo_id, project_id, from_status, to_status, scan_run_id, reason, triggered_at "
            "FROM ecosystem_status_changes"
        ).fetchall()
        for row in rows:
            sc_id, repo_id, project_id, from_status, to_status, scan_run_id, reason, triggered_at = row
            # Check if already backfilled (reason field stores source id reference)
            existing = con.execute(
                "SELECT 1 FROM ecosystem_repo_events WHERE id = ?", (sc_id,)
            ).fetchone()
            if existing:
                continue
            payload = json.dumps({"from": from_status, "to": to_status})
            con.execute(
                "INSERT INTO ecosystem_repo_events "
                "(id, repo_id, project_id, event_type, payload_json, source, "
                "scan_run_id, from_status, to_status, reason, triggered_at) "
                "VALUES (?, ?, ?, 'status_changed', ?, 'scanner', ?, ?, ?, ?, ?)",
                (sc_id, repo_id, project_id, payload, scan_run_id, from_status, to_status, reason or "", triggered_at),
            )
        con.commit()
    except sqlite3.OperationalError:
        pass  # graceful degradation — missing columns handled by create_all


def _backfill_discovered_events(con: object) -> None:
    """v1.6.0 P2: give old repos a 'discovered' event synthesised from first_seen_at.

    Only inserts for repos where first_seen_at IS NOT NULL and no 'discovered'
    event exists yet.  Idempotent — safe to call on every startup.
    """
    import json
    import sqlite3
    import uuid

    if not isinstance(con, sqlite3.Connection):
        return  # pragma: no cover

    try:
        rows = con.execute(
            "SELECT id, project_id, scan_run_id, topics, stars, first_seen_at "
            "FROM ecosystem_repo_profiles "
            "WHERE first_seen_at IS NOT NULL "
            "AND id NOT IN ("
            "  SELECT repo_id FROM ecosystem_repo_events WHERE event_type = 'discovered'"
            ")"
        ).fetchall()

        for repo_id, project_id, scan_run_id, topics_raw, stars, first_seen_at in rows:
            try:
                topics = json.loads(topics_raw) if topics_raw else []
            except (json.JSONDecodeError, TypeError):
                topics = []

            payload = json.dumps({
                "backfilled": True,
                "first_topics": topics,
                "first_stars": stars,
                "source_query": "backfill_from_first_seen_at",
            })
            event_id = str(uuid.uuid4())
            con.execute(
                "INSERT INTO ecosystem_repo_events "
                "(id, repo_id, project_id, event_type, payload_json, source, scan_run_id, triggered_at) "
                "VALUES (?, ?, ?, 'discovered', ?, 'migration', ?, ?)",
                (event_id, repo_id, project_id, payload, scan_run_id, first_seen_at),
            )
        con.commit()
    except sqlite3.OperationalError:
        pass  # graceful degradation — table may not exist in empty DB


def _ensure_ecosystem_profile_project_unique(con: object) -> None:
    """Replace legacy single-column UNIQUE on repo_full_name with composite
    (project_id, repo_full_name) UNIQUE so the same repo can exist in multiple
    projects.

    Idempotent: skips when the legacy unique index is already gone or the
    composite index already exists.
    """
    import sqlite3

    if not isinstance(con, sqlite3.Connection):
        return  # pragma: no cover

    rows = list(
        con.execute(
            "SELECT name, \"unique\" FROM sqlite_master "
            "WHERE type='index' AND tbl_name='ecosystem_repo_profiles'"
        )
    )
    # Detect legacy unique index over repo_full_name only
    legacy_unique_name = None
    composite_present = False
    for row in rows:
        idx_name = row[0]
        if idx_name == "uq_ecosystem_profiles_project_repo":
            composite_present = True
            continue
        # PRAGMA index_list says this index is UNIQUE
        info = list(con.execute("PRAGMA index_list(ecosystem_repo_profiles)"))
        idx_meta = {item[1]: item for item in info}
        meta = idx_meta.get(idx_name)
        if meta is None:
            continue
        if int(meta[2]) != 1:  # not unique
            continue
        cols = list(con.execute(f"PRAGMA index_info({idx_name})"))
        col_names = [c[2] for c in cols]
        if col_names == ["repo_full_name"]:
            legacy_unique_name = idx_name

    if legacy_unique_name and not composite_present:
        # Drop column-level unique (rebuilt as composite below + non-unique
        # index for fast lookup retains).
        try:
            con.execute(f"DROP INDEX {legacy_unique_name}")
            con.execute(
                "CREATE INDEX IF NOT EXISTS ix_ecosystem_repo_profiles_repo_full_name "
                "ON ecosystem_repo_profiles (repo_full_name)"
            )
            con.commit()
        except sqlite3.OperationalError:
            pass

    if not composite_present:
        try:
            con.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_ecosystem_profiles_project_repo "
                "ON ecosystem_repo_profiles (project_id, repo_full_name)"
            )
            con.commit()
        except sqlite3.OperationalError:
            pass


def _ensure_agents_cc_tool_use_id_unique(con: object) -> None:
    """B1 — add a partial UNIQUE index on ``agents.cc_tool_use_id`` (WHERE NOT NULL).

    Two ``find_agent_by_cc_id`` == None → create paths (SubagentStart coroutine vs
    reaper live-tail member reap) can currently both insert a row for the same CC
    tool_use id, inflating member counts / leaving an orphan busy (audit B1). The
    partial unique index makes the second concurrent insert raise IntegrityError,
    which both create sites now swallow/re-fetch.

    Before creating the index, dedup any pre-existing rows sharing a non-null
    cc_tool_use_id: keep the most-complete / newest row, delete the redundant ones.
    Rows with role='leader' are NEVER deleted — a parasitic leader row may share a
    workflow team and must survive cleanup (round-35 blood lesson: manual dedup once
    误扫 a leader row). SELECT-audit the group before deleting anything.

    Idempotent: ``CREATE UNIQUE INDEX IF NOT EXISTS`` is a no-op on repeat, and the
    dedup only fires while duplicate groups still exist.
    """
    import sqlite3

    if not isinstance(con, sqlite3.Connection):
        return  # pragma: no cover

    try:
        groups = con.execute(
            "SELECT cc_tool_use_id FROM agents "
            "WHERE cc_tool_use_id IS NOT NULL AND cc_tool_use_id != '' "
            "GROUP BY cc_tool_use_id HAVING COUNT(*) > 1"
        ).fetchall()
    except sqlite3.OperationalError:
        return  # legacy/partial schema without the column — nothing to do

    for (cc_id,) in groups:
        # SELECT-audit the whole group (role composition) before touching a row.
        rows = con.execute(
            "SELECT id, role, status, current_task, model, last_active_at, created_at "
            "FROM agents WHERE cc_tool_use_id = ?",
            (cc_id,),
        ).fetchall()
        # Leaders are sacrosanct — exclude them from the deletable set entirely.
        deletable = [r for r in rows if (r[1] or "") != "leader"]
        if len(deletable) <= 1:
            # Only leaders duplicate (pathological) or a single non-leader remains:
            # nothing safe to remove. If a residual conflict survives, the CREATE
            # below fails gracefully and next startup retries.
            continue
        # Keeper = most-complete / newest: has current_task, has model, then newest
        # last_active_at, then newest created_at (ISO strings sort chronologically;
        # None → "" sorts before any timestamp, so a touched row wins).
        def _rank(r: tuple) -> tuple:
            return (
                1 if (r[3] or "") else 0,   # current_task present
                1 if (r[4] or "") else 0,   # model present
                r[5] or "",                 # last_active_at
                r[6] or "",                 # created_at
            )

        deletable.sort(key=_rank, reverse=True)
        keeper, losers = deletable[0], deletable[1:]
        for loser in losers:
            con.execute("DELETE FROM agents WHERE id = ?", (loser[0],))
        logger.info(
            "agents cc_tool_use_id dedup: cc=%s kept=%s removed=%d (leaders preserved)",
            cc_id,
            keeper[0],
            len(losers),
        )
    con.commit()

    try:
        con.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_agents_cc_tool_use_id "
            "ON agents (cc_tool_use_id) "
            "WHERE cc_tool_use_id IS NOT NULL AND cc_tool_use_id != ''"
        )
        con.commit()
    except sqlite3.OperationalError as exc:
        # e.g. a residual duplicate (leader-involved) blocks the unique build —
        # do not crash startup; the next run retries after more churn.
        logger.warning(
            "Skip CREATE UNIQUE INDEX uq_agents_cc_tool_use_id: %s", exc
        )


def _drop_indexes(con: object) -> None:
    """Drop the INDEXES_TO_DROP an earlier version built; each run is idempotent (IF EXISTS).

    A locked database is skipped with a warning and the next start retries.
    """
    import sqlite3

    if not isinstance(con, sqlite3.Connection):
        return  # pragma: no cover

    for name, _reason in INDEXES_TO_DROP:
        try:
            con.execute(f"DROP INDEX IF EXISTS {name}")
            con.commit()
        except sqlite3.OperationalError as exc:
            logger.warning("Skip DROP INDEX %s: %s", name, exc)


def _ensure_task_memo_time_index(con: object) -> None:
    """Index serving the task-wall digest's memo reads: (task_id, created_at).

    The digest reads each open task's memos from a recent window and the latest few
    before it; with task_id alone every read walks the task's whole history (one
    task on 2026-09-29 had 461 memos). Same name as the ORM ``Index``, so a database
    built by create_all already has it.

    Idempotent: ``CREATE INDEX IF NOT EXISTS`` is a no-op on repeat.
    """
    import sqlite3

    if not isinstance(con, sqlite3.Connection):
        return  # pragma: no cover

    try:
        con.execute("CREATE INDEX IF NOT EXISTS idx_memos_task_created ON task_memos (task_id, created_at)")
        con.commit()
    except sqlite3.OperationalError as exc:
        # e.g. lock contention: do not crash startup; the next run retries.
        logger.warning("Skip CREATE INDEX idx_memos_task_created: %s", exc)


# Clock-convention marker: PRAGMA user_version of a SQLite database whose core-domain
# timestamps are stored as UTC. The same value is MIGRATION_MARKER in
# scripts/migrate_timestamps_utc.py and UTC_MARKER in scripts/backfill_codex_usage.py
# (scripts keep their own copy: importing this module resolves the default DB path).
# Restore and migration scripts read it to decide whether values need converting, so it
# may only be written where the clock is known: see docs/utc-unification-design.md §6.7.
UTC_CLOCK_MARKER = 20260728


def _unmarked_empty_database(sync_conn: object) -> bool:
    """True when the file holds no schema object of its own and no user_version yet.

    Any table, index, view or trigger means the database predates this start and may
    hold local wall-clock values written before the UTC unification, whatever its
    user_version says; only a database built here from nothing is known to be UTC.
    """
    objects = sync_conn.exec_driver_sql(  # type: ignore[attr-defined]
        "SELECT count(*) FROM sqlite_master WHERE name NOT LIKE 'sqlite\\_%' ESCAPE '\\'"
    ).scalar()
    marker = sync_conn.exec_driver_sql("PRAGMA user_version").scalar()  # type: ignore[attr-defined]
    return objects == 0 and marker == 0


async def init_db(db_url: str | None = None) -> None:
    """Initialize the database and create all tables.

    A database of a later schema generation than this code reads is refused first
    (``SchemaTooNew``), read-only, before anything connects to it; otherwise a lower
    generation is raised to this code's along with the tables (aiteam.storage.schema_generation).
    If using SQLite and the parent directory of the database file does not exist,
    the directory is created automatically. A SQLite database built here from
    nothing is stamped ``PRAGMA user_version = UTC_CLOCK_MARKER`` in the same
    transaction as its tables; an existing database never gets the marker. The
    change-capture triggers are installed last, after the column migrations.

    Args:
        db_url: Database connection URL.
    """
    url = db_url or default_db_url()

    db_file = sqlite_file(url)
    if db_file is not None:
        schema_generation.refuse_newer(db_file)
        db_file.parent.mkdir(parents=True, exist_ok=True)

    engine = get_engine(url)
    async with engine.begin() as conn:
        born_here = False
        if "sqlite" in url and await conn.run_sync(_unmarked_empty_database):
            # Re-check under the write lock: a concurrent first start may have built it
            # meanwhile. Tables and marker then commit together, so a crash mid-build
            # leaves an empty file that the next start still recognises as new. An
            # existing database skips this branch and keeps the old lock-free path.
            await conn.exec_driver_sql("BEGIN IMMEDIATE")
            born_here = await conn.run_sync(_unmarked_empty_database)
        if "sqlite" in url:
            await conn.run_sync(schema_generation.record)
        await conn.run_sync(Base.metadata.create_all)
        if born_here:
            await conn.exec_driver_sql(f"PRAGMA user_version = {UTC_CLOCK_MARKER}")

    # Idempotent column migrations (create_all won't add missing columns). They commit
    # step by step, so their row rewrites are captured like any write; the change-capture
    # triggers are reinstalled once they are done (aiteam.sync.changelog).
    if db_file is not None:
        _sqlite_migrate(str(db_file))
    await reinstall_change_triggers(engine)


async def close_db() -> None:
    """Close all database connections and release resources."""
    await engine_pool.dispose_all()
