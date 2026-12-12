"""AI Team OS — API dependency injection.

Provides TeamManager singleton and StorageRepository lifespan management.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from fastapi import Depends, Request
from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine

from aiteam import ids as row_ids
from aiteam.api import launch_arrivals, settings_file
from aiteam.api.event_bus import EventBus
from aiteam.api.exit_writes import write_or_abandon
from aiteam.api.hook_translator import BACKGROUND_DRAIN_TIMEOUT_SECONDS, HookTranslator
from aiteam.api.session_launch import files as launch_files
from aiteam.api.session_launch import settings as launch_settings
from aiteam.api.session_launch.service import drain as drain_launches
from aiteam.api.state_reaper import StateReaper
from aiteam.api.wake_push import entry as wake_entry
from aiteam.api.wake_push import switches as wake_switches
from aiteam.assets.service import AssetBackup, project_roots
from aiteam.clock import utc_now
from aiteam.feedback.auth import AppAuth, default_store
from aiteam.feedback.service import FeedbackService
from aiteam.loop.task_wall_engine import TaskWallEngine
from aiteam.loop.watchdog import WatchdogChecker, WatchdogRunner
from aiteam.memory.store import MemoryStore
from aiteam.orchestrator.team_manager import TeamManager
from aiteam.storage.assets import AssetRepository
from aiteam.storage.connection import close_db, get_engine
from aiteam.storage.feedback import FeedbackRepository
from aiteam.storage.repository import StorageRepository
from aiteam.sync import context as sync_context
from aiteam.sync.center import Center
from aiteam.sync.changelog import MIGRATION_HOLDER, reinstall_change_triggers, release, set_node, suppress
from aiteam.sync.edge import EdgeSync
from aiteam.sync.node import (
    governance_scope,
    load_node_status,
    log_node_status,
    node_file,
    register,
    registered_node,
)
from aiteam.types import AgentStatus, GovernanceScope, NodeMode, NodeRole, NodeStatus, SyncFace

logger = logging.getLogger(__name__)

# Module-level singletons
_repository: StorageRepository | None = None
_memory_store: MemoryStore | None = None
_event_bus: EventBus | None = None
_manager: TeamManager | None = None
_reaper: StateReaper | None = None
_watchdog_runner: WatchdogRunner | None = None
_hook_translator: HookTranslator | None = None
_task_wall_engine: TaskWallEngine | None = None
_asset_backup: AssetBackup | None = None
_feedback_auth: AppAuth | None = None

# Lifespan shutdown gives the workflow backup this long before closing the database.
# A job cut short loses nothing: the folder's next comparison redoes it (the content
# store and the version rows are idempotent).
ASSET_DRAIN_TIMEOUT_SECONDS = 1.0
_sync_node: NodeStatus = NodeStatus()
_center: Center | None = None
_edge: EdgeSync | None = None


def _run_alembic_stamp_head(db_url: str) -> None:
    """Stamp the existing database as being at the latest Alembic revision.

    Used for databases that were created/migrated via the legacy _run_migrations()
    approach. Tells Alembic "this DB is already up to date" so future incremental
    migrations can be tracked properly.
    """
    try:
        from alembic import command
        from alembic.config import Config

        # Locate alembic.ini relative to this package (project root)
        ini_path = Path(__file__).parents[4] / "alembic.ini"
        if not ini_path.exists():
            logger.warning("alembic.ini not found at %s, skipping stamp", ini_path)
            return

        alembic_cfg = Config(str(ini_path))
        alembic_cfg.set_main_option("sqlalchemy.url", db_url)
        command.stamp(alembic_cfg, "head")
        logger.info("Alembic: stamped existing DB as head")
    except Exception as exc:
        logger.warning("Alembic stamp failed (non-fatal): %s", exc)


def _get_alembic_current_revision(db_url: str) -> str | None:
    """Return the current Alembic revision for the given DB, or None if untracked."""
    try:
        from alembic.migration import MigrationContext
        from sqlalchemy import create_engine

        # Use sync engine for Alembic inspection (aiosqlite URL -> sqlite URL)
        sync_url = db_url.replace("sqlite+aiosqlite", "sqlite")
        engine = create_engine(sync_url, connect_args={"check_same_thread": False})
        with engine.connect() as conn:
            ctx = MigrationContext.configure(conn)
            rev = ctx.get_current_revision()
        engine.dispose()
        return rev
    except Exception:
        return None


async def _run_migrations(db_url: str | None = None) -> None:
    """Run database migrations — add new columns to existing tables.

    SQLAlchemy create_all only creates non-existing tables, it won't ALTER existing ones.
    This function checks and adds columns introduced in M3.1.

    Everything runs in one transaction that starts by suppressing change capture and
    releases it before committing (aiteam.sync.changelog.suppressed): what every node
    rewrites alike is not a change to sync, and no other writer is ever silenced.
    """
    engine = get_engine(db_url)

    # Columns to add: (table_name, column_name, column_type_sql)
    migrations: list[tuple[str, str, str]] = [
        ("teams", "project_id", "VARCHAR(36)"),
        ("teams", "status", "VARCHAR(20) DEFAULT 'active'"),
        ("agents", "project_id", "VARCHAR(36)"),
        ("agents", "current_phase_id", "VARCHAR(36)"),
        ("tasks", "project_id", "VARCHAR(36)"),
        ("tasks", "parent_id", "VARCHAR(36)"),
        ("tasks", "depends_on", "JSON DEFAULT '[]'"),
        ("tasks", "depth", "INTEGER DEFAULT 0"),
        ("tasks", "order", "INTEGER DEFAULT 0"),
        ("tasks", "template_id", "VARCHAR(50)"),
        ("meetings", "project_id", "VARCHAR(36)"),
        ("tasks", "config", "JSON DEFAULT '{}'"),
        # v0.9.0: event log enhancement
        ("events", "entity_id", "VARCHAR(36)"),
        ("events", "entity_type", "VARCHAR(50)"),
        ("events", "state_snapshot", "JSON"),
        # v1.0 P2: agent trust scoring
        ("agents", "trust_score", "REAL DEFAULT 0.5"),
        # Stage B: ecosystem_repo_profiles 扩展字段
        ("ecosystem_repo_profiles", "pushed_at", "DATETIME"),
        ("ecosystem_repo_profiles", "is_archived", "BOOLEAN DEFAULT 0"),
        ("ecosystem_repo_profiles", "scan_run_id", "VARCHAR(36)"),
        ("ecosystem_repo_profiles", "description_excerpt", "TEXT DEFAULT ''"),
    ]
    # v1.0 P1-6: channel_messages table (created via create_all, no ALTER needed)
    # Stage B: ecosystem_deep_reviews / ecosystem_tags / ecosystem_repo_tags /
    # ecosystem_relations / ecosystem_scan_runs 由 create_all 自动建表

    async with engine.connect() as conn:
        # First statement a write: the transaction holds the write lock from here on.
        await conn.run_sync(suppress, MIGRATION_HOLDER)
        for table_name, col_name, col_type in migrations:
            # Check if column already exists
            has_column = await conn.run_sync(
                lambda sync_conn, t=table_name, c=col_name: (
                    c in [col["name"] for col in inspect(sync_conn).get_columns(t)]
                    if inspect(sync_conn).has_table(t)
                    else False
                )
            )
            if not has_column:
                # SAFETY: values are hardcoded constants, not user input
                await conn.execute(
                    text(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_type}")
                )
                logger.info("Migration: added column %s to table %s", col_name, table_name)

        # Value migration: idle -> waiting (three-state model upgrade)
        await conn.execute(text("UPDATE agents SET status='waiting' WHERE status='idle'"))

        # B1: ensure task status index exists on legacy DBs
        await conn.execute(
            text("CREATE INDEX IF NOT EXISTS ix_tasks_status ON tasks (status)")
        )

        # Migration: tasks.team_id from NOT NULL to nullable (support project-level tasks)
        team_id_nullable = await conn.run_sync(
            lambda sync_conn: (
                next(
                    (
                        col["nullable"]
                        for col in inspect(sync_conn).get_columns("tasks")
                        if col["name"] == "team_id"
                    ),
                    True,  # If column not found, skip
                )
                if inspect(sync_conn).has_table("tasks")
                else True
            )
        )
        if not team_id_nullable:
            logger.info(
                "Migration: rebuilding tasks table with nullable team_id (project-level tasks)"
            )
            await conn.execute(text("CREATE TABLE tasks_new AS SELECT * FROM tasks"))
            await conn.execute(text("DROP TABLE tasks"))
            await conn.execute(
                text("""
                CREATE TABLE tasks (
                    id VARCHAR(36) PRIMARY KEY,
                    team_id VARCHAR(36),
                    title VARCHAR(500) NOT NULL,
                    description TEXT DEFAULT '',
                    status VARCHAR(20) DEFAULT 'pending',
                    assigned_to VARCHAR(36),
                    result TEXT,
                    parent_id VARCHAR(36),
                    project_id VARCHAR(36),
                    depends_on JSON DEFAULT '[]',
                    depth INTEGER DEFAULT 0,
                    "order" INTEGER DEFAULT 0,
                    template_id VARCHAR(50),
                    priority VARCHAR(20) DEFAULT 'medium',
                    horizon VARCHAR(20) DEFAULT 'short',
                    tags JSON DEFAULT '[]',
                    config JSON DEFAULT '{}',
                    created_at DATETIME,
                    started_at DATETIME,
                    completed_at DATETIME
                )
            """)
            )
            await conn.execute(text("INSERT INTO tasks SELECT * FROM tasks_new"))
            await conn.execute(text("DROP TABLE tasks_new"))
            await conn.execute(text("CREATE INDEX ix_tasks_team_id ON tasks (team_id)"))
            logger.info("Migration: tasks table rebuild complete")

        await conn.run_sync(release, MIGRATION_HOLDER)
        await conn.commit()


_DEFAULT_ECOSYSTEM_TAGS: list[tuple[str, str, str]] = [
    # capability
    ("memory_system", "capability", "记忆 / 长期上下文系统"),
    ("skill_system", "capability", "Skill / 技能注入系统"),
    ("agent_orchestration", "capability", "多 Agent 编排"),
    ("mcp_server", "capability", "MCP Server 实现"),
    ("mcp_framework", "capability", "MCP 框架 / SDK (用于构建 MCP)"),
    ("tool_use", "capability", "工具调用相关"),
    ("workflow_engine", "capability", "工作流引擎"),
    ("multi_agent", "capability", "多 Agent 协作系统"),
    ("single_agent", "capability", "单 Agent 系统"),
    ("claude_code", "capability", "Claude Code 生态 (skills/hooks/agents)"),
    ("agent_harness", "capability", "Agent 运行时 / 框架外壳"),
    # tech_stack
    ("python", "tech_stack", "Python 实现"),
    ("typescript", "tech_stack", "TypeScript 实现"),
    ("javascript", "tech_stack", "JavaScript 实现"),
    ("java", "tech_stack", "Java 实现"),
    ("rust", "tech_stack", "Rust 实现"),
    ("go", "tech_stack", "Go 实现"),
    # maturity
    ("official_anthropic", "maturity", "Anthropic 官方项目"),
    ("battle_tested", "maturity", "已经过实战检验"),
    ("experimental", "maturity", "实验性 / 尝鲜阶段"),
    # positioning
    ("framework", "positioning", "框架级项目"),
    ("application", "positioning", "终端应用"),
    ("library", "positioning", "工具库"),
    ("plugin", "positioning", "插件 / 扩展"),
    ("template", "positioning", "项目模板"),
    ("docs_only", "positioning", "纯文档 / 教程 / awesome-list / cookbook"),
    # v1.5.0-A: lifecycle (positioning) — 漏斗 Stage 3 + 失败状态自动打
    ("evaluating", "positioning", "正在评估中（Stage 1-2）"),
    ("reference", "positioning", "已作为架构借鉴参考"),
    ("integrated", "positioning", "已集成到本项目"),
    ("deleted", "positioning", "GitHub 端仓已被删除"),
    ("private_now", "positioning", "GitHub 端仓已设为私密"),
]


async def ensure_default_tags(repo: StorageRepository) -> None:
    """启动时确保默认 31 个 EcosystemTag 存在 (INSERT OR IGNORE 语义)。

    v1.5.0-A: 26 → 31 (新增 5 个 lifecycle positioning tags：
    evaluating / reference / integrated / deleted / private_now)。

    使用 upsert_tag 实现幂等：已存在则保留，不会覆盖人工修改的描述。
    实际逻辑通过 get_tag_by_name 检查后才插入，避免覆盖。
    """
    from aiteam.types import EcosystemTag, EcosystemTagCategory

    inserted = 0
    for name, category, description in _DEFAULT_ECOSYSTEM_TAGS:
        existing = await repo.get_tag_by_name(name)
        if existing is not None:
            continue
        await repo.upsert_tag(
            EcosystemTag(
                name=name,
                category=EcosystemTagCategory(category),
                description=description,
            )
        )
        inserted += 1
    if inserted > 0:
        logger.info("Ensured %d default ecosystem tags inserted", inserted)


async def _backfill_ecosystem_default_project(repo: StorageRepository) -> None:
    """Stage J 启动迁移：把历史 project_id IS NULL 的 ecosystem 行
    回填到当前 cwd 匹配的项目，保证旧 188 仓在 "AI Team OS" 项目下仍可见。

    选择规则：
    1. 优先匹配 cwd 最长前缀的项目（与 _auto_create_projects 一致）；
    2. 找不到时回退到首个项目；
    3. 没有任何项目时跳过（数据保持 NULL，待项目创建后再次 backfill）。

    幂等：仅迁移 NULL 行，已有 project_id 的行不动。
    """
    import os

    try:
        projects = await repo.list_projects()
    except Exception as exc:
        logger.warning("ecosystem backfill: list_projects failed: %s", exc)
        return
    if not projects:
        logger.info("ecosystem backfill: no projects yet, skipping")
        return

    cwd = os.getcwd().replace("\\", "/").rstrip("/").lower()
    target = None
    best_len = -1
    for p in projects:
        rp = (p.root_path or "").replace("\\", "/").rstrip("/").lower()
        if rp and (cwd == rp or cwd.startswith(rp + "/")) and len(rp) > best_len:
            target = p
            best_len = len(rp)
    if target is None:
        target = projects[0]

    try:
        counts = await repo.backfill_ecosystem_to_project(target.id)
    except Exception as exc:
        logger.warning("ecosystem backfill failed: %s", exc)
        return

    total = sum(counts.values())
    if total > 0:
        logger.info(
            "Ecosystem backfill: migrated %d rows to project %s (%s)",
            total,
            target.name,
            target.id[:8],
        )
        for k, v in counts.items():
            if v > 0:
                logger.info("  %s: %d", k, v)
    else:
        logger.info("Ecosystem backfill: no NULL rows to migrate")


async def _backfill_v150_progressive_funnel(repo: StorageRepository) -> None:
    """v1.5.0-A 启动迁移：

    1) 现有 DeepReview.stage_status 推断
       - 已完成且有 risks_md+learnings_md (说明跑过深扫总结) → DEBATED
       - 否则有 architecture_md → ARCHITECTURE_DONE
       - 否则有 summary_md → SHALLOW_DONE
       - 其他保持 QUEUED
    2) 现有 Profile.is_active 字段（默认 True 已由 column default 保证）
    3) 为每个项目创建 EcosystemProjectSettings 默认行
       - 名称含 "AI Team OS" 的项目用严格默认 (min_stars=5000, top_n=200)
       - 其他项目用通用默认 (min_stars=1000, top_n=100)

    幂等：每次启动重跑都安全，已有 stage_status / settings 不动。
    """
    try:
        projects = await repo.list_projects()
    except Exception as exc:
        logger.warning("v1.5.0 backfill: list_projects failed: %s", exc)
        return

    # 1) DeepReview stage_status 推断（仅迁移 stage_status='queued' 的历史行）
    try:
        deep_reviews = await repo.list_deep_reviews(limit=10000, project_id=None)
    except Exception as exc:
        logger.warning("v1.5.0 backfill: list_deep_reviews failed: %s", exc)
        deep_reviews = []

    promoted_counts = {
        "shallow_done": 0,
        "architecture_done": 0,
        "debated": 0,
        "kept_queued": 0,
    }
    from aiteam.types import EcosystemDeepReviewStatus, EcosystemStageStatus

    for review in deep_reviews:
        # 仅迁移 stage_status 仍是默认 QUEUED 的行；保护已手工推进的状态
        if review.stage_status != EcosystemStageStatus.QUEUED:
            continue
        # 推断规则（保守，从严到松）
        if (
            review.status == EcosystemDeepReviewStatus.COMPLETED
            and review.risks_md
            and review.learnings_md
        ):
            new_stage = EcosystemStageStatus.DEBATED
            promoted_counts["debated"] += 1
        elif review.architecture_md:
            new_stage = EcosystemStageStatus.ARCHITECTURE_DONE
            promoted_counts["architecture_done"] += 1
        elif review.summary_md:
            new_stage = EcosystemStageStatus.SHALLOW_DONE
            promoted_counts["shallow_done"] += 1
        else:
            promoted_counts["kept_queued"] += 1
            continue
        try:
            await repo.update_deep_review_stage(
                review.id,
                new_stage,
                project_id=review.project_id,
            )
        except Exception as exc:
            logger.warning(
                "v1.5.0 backfill: update_deep_review_stage(%s) failed: %s",
                review.id[:8],
                exc,
            )

    if any(v > 0 for v in promoted_counts.values()):
        logger.info(
            "v1.5.0 backfill: deep_review stage_status promoted "
            "(shallow_done=%d, architecture_done=%d, debated=%d, kept_queued=%d)",
            promoted_counts["shallow_done"],
            promoted_counts["architecture_done"],
            promoted_counts["debated"],
            promoted_counts["kept_queued"],
        )

    # 2) 项目 ecosystem_project_settings 默认值
    settings_created = 0
    for p in projects:
        is_ai_team_os = "ai team os" in (p.name or "").lower() or "ai-team-os" in (
            p.name or ""
        ).lower()
        try:
            existing = await repo.get_ecosystem_project_settings(p.id)
            if existing is None:
                await repo.ensure_ecosystem_project_settings(
                    p.id, is_ai_team_os=is_ai_team_os
                )
                settings_created += 1
        except Exception as exc:
            logger.warning(
                "v1.5.0 backfill: ensure_ecosystem_project_settings(%s) failed: %s",
                p.name,
                exc,
            )

    if settings_created > 0:
        logger.info(
            "v1.5.0 backfill: created %d EcosystemProjectSettings rows",
            settings_created,
        )


async def _auto_create_projects(repo: StorageRepository, origins: tuple[str, ...] | None = None) -> None:
    """Back-fill project_id on orphan Teams from each team's OWN members.

    Teams are the session face: on a node that syncs, each node back-fills its own
    (``origins``, aiteam.sync.node.governance_scope), never another node's rows.

    归属只认「队自己的成员」这一条权威链：Leader 行的 project_id（会话开启时按
    该会话 cwd 锁定，见归属铁律「session 启动目录为准」）优先，其次任一已绑定
    成员。解析不出就**保持无主**。

    2026-07-27 事故：本函数原先把**所有**孤儿队一次性绑到「用 API 进程自身
    os.getcwd() 最长前缀匹配出的项目」，匹配不到还兜底 existing_projects[0]。
    API 进程 cwd 是跨会话共享的全局态——服务器从哪个目录启动，那个项目就吃下
    全部无主队。实测污染 116 支队（大量 AI Team OS 会话的 session-* 容器队被
    记成 Wenge），并顺着 _on_subagent_start 的 `project_id=team.project_id`
    传染给 agent 行与其 system_prompt 里的 {project_path}。
    e812de4 已在 hook_translator 的补绑路径禁掉同类 cwd 兜底，这条启动路径漏网。
    """
    teams = await repo.list_teams(origins=origins)
    orphan_teams = [t for t in teams if not t.project_id]
    # workflow 队不参与兜底认领：其归属由观测层按落盘 slug（文件真相源）精确
    # 回填（用户 2026-07-07 定案：曾有外部项目的 workflow 队被 API 进程 cwd
    # 吸进 OS 项目；匹配不到项目就保持无主，绝不猜）。
    orphan_teams = [
        t for t in orphan_teams if (t.config or {}).get("kind") != "workflow"
    ]
    if not orphan_teams:
        return

    linked = 0
    for team in orphan_teams:
        try:
            members = await repo.list_agents(team.id)
        except Exception as exc:  # noqa: BLE001 — 单队失败不拖垮整个启动回填
            logger.warning("orphan team backfill: list_agents(%s) failed: %s", team.id, exc)
            continue
        pid = _project_id_from_members(members)
        if not pid:
            continue
        await repo.update_team(team.id, project_id=pid)
        linked += 1

    logger.info(
        "Orphan team backfill: %d/%d linked via own members; %d left unbound "
        "(no member authority — deliberately not guessed)",
        linked,
        len(orphan_teams),
        len(orphan_teams) - linked,
    )


def _project_id_from_members(members: list) -> str | None:
    """Resolve a team's project from its own member rows. Leader wins."""
    leaders = [a for a in members if getattr(a, "role", "") == "leader"]
    for pool in (leaders, members):
        for a in pool:
            pid = getattr(a, "project_id", None)
            if pid:
                return str(pid)
    return None


async def _backfill_shallow_done_status(repo: StorageRepository) -> None:
    """v1.6.1 backfill: stage='shallow_done' 行的 status 字段对齐 'completed'。

    幂等：只修改 status='running' 的脏数据行，已是 'completed' 的行不动。
    """
    try:
        count = await repo.backfill_shallow_done_status_completed()
        if count > 0:
            logger.info(
                "v1.6.1 backfill: fixed %d shallow_done rows with status=running -> completed",
                count,
            )
        else:
            logger.debug("v1.6.1 backfill: no shallow_done/running rows to fix")
    except Exception as exc:
        logger.warning("_backfill_shallow_done_status failed (non-fatal): %s", exc)


async def _backfill_task_memos(repo: StorageRepository) -> None:
    """记忆系统 v2 P0：tasks.config['memo'] → task_memos 表一次性回填。

    幂等：task_memos 表非空即视为已迁移，直接跳过；原 JSON 保留不动（档案）。非致命。
    """
    try:
        count = await repo.backfill_task_memos_from_config()
        if count > 0:
            logger.info(
                "memory-v2 P0 backfill: migrated %d legacy memos into task_memos", count
            )
        else:
            logger.debug(
                "memory-v2 P0 backfill: task_memos already populated or no legacy memos"
            )
    except Exception as exc:
        logger.warning("_backfill_task_memos failed (non-fatal): %s", exc)


async def _backfill_dual_axis_convergence(repo: StorageRepository) -> None:
    """D5 双轴收敛回填：status 列全量对齐派生语义（stage_status 为唯一权威轴）。

    5 条幂等 UPDATE 按 R1→R2→F1→F2→F3 固定序执行（反向先于正向铁律），
    详见 repository.backfill_deep_review_dual_axis。必须在
    _backfill_v150_progressive_funnel（按内容标记推 stage）与
    _backfill_shallow_done_status（v1.6.1 子集）之后运行。非致命。
    """
    try:
        counts = await repo.backfill_deep_review_dual_axis()
        total = sum(counts.values())
        if total > 0:
            logger.info(
                "D5 dual-axis backfill: %d rows updated (%s)",
                total,
                ", ".join(f"{k}={v}" for k, v in counts.items()),
            )
        else:
            logger.debug("D5 dual-axis backfill: no rows to fix")
    except Exception as exc:
        logger.warning("_backfill_dual_axis_convergence failed (non-fatal): %s", exc)


async def _backfill_alert_max_new_per_scan(repo: StorageRepository) -> None:
    """v1.6.1 Phase 2 启动迁移：从 scan_profile.alert_thresholds 迁移 max_new_per_scan 到 settings。

    仅迁移 settings.alert_max_new_per_scan 仍是默认值 50 且 scan_profile 有非默认值时。
    幂等：已迁移过的项目跳过（settings 中值 != 50 则视为已迁移或用户已手动设置）。
    """
    try:
        projects = await repo.list_projects()
        if not projects:
            return
        for project in projects:
            try:
                settings = await repo.ensure_ecosystem_project_settings(project.id)
                # 若已非默认值，说明用户已设置或已迁移过，跳过
                current_val = getattr(settings, "alert_max_new_per_scan", 50)
                if current_val != 50:
                    continue
                # 查找该项目活跃的 scan_profile
                scan_profile = await repo.get_active_scan_profile(project.id)
                if scan_profile is None:
                    continue
                profile_data = scan_profile.profile or {}
                alert_thresholds = profile_data.get("alert_thresholds", {})
                sp_max_new = alert_thresholds.get("max_new_per_scan")
                if sp_max_new is not None and sp_max_new != 50:
                    # 迁移非默认值到 settings
                    from aiteam.types import EcosystemProjectSettings as _Settings
                    updated = _Settings(
                        project_id=project.id,
                        min_stars=settings.min_stars,
                        top_n=settings.top_n,
                        refresh_interval_days=settings.refresh_interval_days,
                        auto_shallow_on_archive=settings.auto_shallow_on_archive,
                        focus_topics=settings.focus_topics,
                        focus_languages=settings.focus_languages,
                        shallow_concurrency=settings.shallow_concurrency,
                        deep_concurrency=settings.deep_concurrency,
                        alert_max_new_per_scan=sp_max_new,
                        created_at=settings.created_at,
                    )
                    await repo.upsert_ecosystem_project_settings(updated)
                    logger.info(
                        "backfill alert_max_new_per_scan: project=%s migrated %d from scan_profile",
                        project.id[:8],
                        sp_max_new,
                    )
            except Exception as exc:
                logger.warning(
                    "_backfill_alert_max_new_per_scan project=%s failed: %s",
                    project.id[:8],
                    exc,
                )
    except Exception as exc:
        logger.warning("_backfill_alert_max_new_per_scan failed (non-fatal): %s", exc)


async def _startup_reconciliation(repo: StorageRepository, scope: GovernanceScope = GovernanceScope()) -> None:
    """Startup reconciliation — reset lingering BUSY agents on API restart.

    Resets stale *state* only. ``session_id`` is **identity** and is never touched
    here: which session a row belongs to does not change because the API process
    restarted.

    The old code cleared it, on the stated rationale that "OS restart means
    previous CC sessions no longer exist". That premise never held — the API is
    started *by* a live CC session (and gets restarted mid-session via the
    restart tool or the watcher), so a restart says nothing about session
    liveness. The effect was a full-table wipe on every boot: production carried
    2,568 agent rows with exactly 2 non-empty ``session_id``, and the events log
    shows the sweep in the act (five rows updated inside one second, changes
    ``["status","current_task","session_id"]`` for busy rows and ``["session_id"]``
    for the rest). This is the same class of bug as the SessionEnd wipe fixed in
    91e07ad and the Stop mode-2 global clobber removed alongside it; this was the
    third and last copy.

    Consequences of the wipe went well beyond a NULL column: leader reuse keys on
    ``find_agents_by_session``, so a wiped session could not find its own leader
    and minted a fresh row on every resume, and token attribution lost the
    agent→session hop entirely.

    Also sets waiting agents with >1 hour of inactivity to offline. On a node that
    syncs, only agents that came from this node (``scope``, see StateReaper).
    """
    from datetime import timedelta

    stale_cutoff = utc_now() - timedelta(hours=1)
    teams = await repo.list_teams()
    reconciled = 0
    stale_count = 0
    for team in teams:
        agents = await repo.list_agents(team.id, origins=scope.origins)
        for agent in agents:
            from aiteam.services.agent_liveness import codex_owned_container

            if codex_owned_container(team, agent):
                # Startup is automatic; docs/codex-leader-liveness-design.md.
                # Never fall back to a generic write after a stale owner CAS.
                if agent.status == AgentStatus.BUSY:
                    changed = await repo.startup_reconcile_codex_owner(agent, team, status="waiting", now=utc_now())
                    if changed is None:
                        continue
                    agent = changed
                    reconciled += 1
                if agent.status == AgentStatus.WAITING and agent.last_active_at and agent.last_active_at < stale_cutoff:
                    changed = await repo.startup_reconcile_codex_owner(agent, team, status="offline", now=utc_now())
                    stale_count += changed is not None
                continue
            was_busy = agent.status == AgentStatus.BUSY
            if was_busy:
                await repo.update_agent(
                    agent.id,
                    status=AgentStatus.WAITING.value,
                    current_task=None,
                )
                reconciled += 1

            # Clean up stale agents: waiting with >1 hour inactivity -> offline
            effective_status = AgentStatus.WAITING.value if was_busy else agent.status
            if (
                effective_status in (AgentStatus.WAITING, AgentStatus.WAITING.value)
                and agent.last_active_at
                and agent.last_active_at < stale_cutoff
            ):
                await repo.update_agent(agent.id, status=AgentStatus.OFFLINE.value)
                stale_count += 1

    if reconciled > 0:
        logger.warning(
            "Startup reconciliation: %d busy agents reset to waiting (identity kept)",
            reconciled,
        )
    else:
        logger.info("Startup reconciliation: no reset needed")
    if stale_count > 0:
        logger.info("Startup reconciliation: %d stale waiting agents set to offline", stale_count)


async def init_dependencies(app: object | None = None) -> None:
    """Initialize all dependencies (called during lifespan startup).

    ``app`` is the application being started: multi-host sync runs requests through
    it (an edge's own shared-face writes, the center carrying out operations).
    """
    global _repository, _memory_store, _event_bus, _manager, _reaper  # noqa: PLW0603
    global _watchdog_runner, _hook_translator, _task_wall_engine, _asset_backup  # noqa: PLW0603
    global _sync_node, _center, _edge  # noqa: PLW0603

    _repository = StorageRepository()
    await _repository.init_db()

    # Determine actual DB URL for Alembic operations
    from aiteam.storage.connection import default_db_url
    _db_url = _repository._db_url or default_db_url()
    engine = get_engine(_db_url)

    node = await _apply_node_identity(engine)
    _sync_node = node
    governance = governance_scope(node)

    # Always run hand-written migrations first — they are idempotent (check column existence
    # before ALTER TABLE) and cover fields added in v1.0/v1.1 that Alembic stamp head may have
    # skipped. Only stamp head when the DB has never been tracked by Alembic.
    await _run_migrations()
    # A migration may rebuild a table or add a column: bring the change capture back in line.
    await reinstall_change_triggers(engine)

    alembic_revision = _get_alembic_current_revision(_db_url)
    if alembic_revision is None:
        # Legacy DB (no alembic_version table): stamp head so future Alembic revisions can run
        logger.info("Alembic: untracked DB detected, stamping head after legacy migrations")
        _run_alembic_stamp_head(_db_url)
    else:
        logger.info("Alembic: DB is at revision %s", alembic_revision)

    _memory_store = MemoryStore(repository=_repository)
    _event_bus = EventBus(repo=_repository)
    _manager = TeamManager(
        repository=_repository,
        memory=_memory_store,
        event_bus=_event_bus,
    )
    _hook_translator = HookTranslator(repo=_repository, event_bus=_event_bus)
    _task_wall_engine = TaskWallEngine(repo=_repository)
    await _start_local_session_features(_repository)
    _asset_backup = await _start_asset_backup(_repository, _db_url, node)

    # Startup reconciliation: clear lingering BUSY states (governance, not a migration);
    # link orphan teams to their members' project. Session face: each node its own rows.
    await _startup_reconciliation(_repository, governance)
    await _auto_create_projects(_repository, governance.origins)

    # Backfills write the shared face: on an edge they are the center's to run.
    if governance.shared:
        await _run_startup_backfills(_repository)
    _center, _edge = await _start_sync(app, node, _repository)

    # 请求账本开账标记：本进程若被强杀、没走到退出补落，读侧凭它把窗口标成不完整，
    # 而不是把丢掉的 hook 入库计数读成 0。
    from aiteam.api.request_ledger import request_ledger

    await request_ledger.mark_opened()

    # Start StateReaper background harvester. On an edge, the shared-face writes of
    # its governance go to the center like any other.
    shared_writer = _edge.submit if _edge is not None else None
    _reaper = StateReaper(repo=_repository, event_bus=_event_bus, scope=governance,
                          shared_writer=shared_writer)
    _reaper.start()

    # Start WatchdogRunner background patrol
    _watchdog_checker = WatchdogChecker(repo=_repository, scope=governance, shared_writer=shared_writer)
    _watchdog_runner = WatchdogRunner(checker=_watchdog_checker, event_bus=_event_bus)
    _watchdog_runner.start()


async def _start_local_session_features(repo: StorageRepository) -> None:
    """Share the process check once the node role is known."""
    wake_entry.start()
    config = await asyncio.to_thread(settings_file.load_config)
    process_reason = await wake_switches.start(config)
    launch_settings.start(config, process_reason)
    await launch_arrivals.start(repo, recover=process_reason is None)
    await launch_files.cleanup_expired()


async def _start_asset_backup(repo: StorageRepository, db_url: str, node: NodeStatus) -> AssetBackup:
    """The workflow backup of this node's enrolled config folders (aiteam.assets).

    Its content store sits next to the database whose rows name the contents: the
    OS data directory, or the directory of an explicit ``AITEAM_DB_PATH``. Paused on
    an edge of the multi-host sync until the backup's cross-machine stage.
    """
    from aiteam.assets.service import EDGE_PAUSE
    from aiteam.storage.connection import default_db_path

    backup = AssetBackup(repo=AssetRepository(db_url), projects=lambda: project_roots(repo),
                         data_dir=default_db_path().parent, node_id=node.node_id,
                         paused=EDGE_PAUSE if node.role is NodeRole.EDGE else "")
    await backup.start()
    return backup


async def _apply_node_identity(engine: AsyncEngine) -> NodeStatus:
    """Load this node's identity (multi-host sync) and record it where the triggers read it.

    Standalone, the default, captures nothing and keeps random ids. The identity file
    is checked against this machine and the database's record of its node
    (aiteam.sync.node.decide): an identity that holds is recorded in the database; a
    sync node's database whose file is missing or refused keeps its node's id and role
    with the sync channel stopped (held), one registered to other hardware writes under
    a temporary origin (unbound). Either is said in the log and in a pending notice
    (sync_identity_refused). Edges and the center capture the shared face; an edge also
    captures its session face, which goes up to the center.
    """
    from aiteam.storage.connection import default_db_path

    async with engine.connect() as conn:
        registration = await conn.run_sync(registered_node)
    status = await asyncio.to_thread(load_node_status, node_file(default_db_path()), registration)
    log_node_status(status)

    def record(sync_conn: Connection) -> None:
        set_node(sync_conn, status.node_id, _CAPTURED[status.role])
        if status.mode is NodeMode.SYNCING and status.identity is not None:
            register(sync_conn, status.identity)

    async with engine.begin() as conn:
        await conn.run_sync(record)
    row_ids.set_natural_ids(status.role is not NodeRole.STANDALONE)
    declared = registration.role if registration else status.identity.role if status.identity else NodeRole.STANDALONE
    sync_context.set_process_node(
        status.node_id, status.role.value, own_origins=governance_scope(status).origins,
        identity_trouble=(status.mode.value, declared.value) if status.refusal else None)
    return status


# The faces each role's change capture records (aiteam.sync.changelog).
_CAPTURED = {
    NodeRole.STANDALONE: frozenset(),
    NodeRole.CENTER: frozenset({SyncFace.SHARED}),
    NodeRole.EDGE: frozenset({SyncFace.SHARED, SyncFace.SESSION}),
}


async def _start_sync(app: object | None, node: NodeStatus,
                      repo: StorageRepository) -> tuple[Center | None, EdgeSync | None]:
    """The center's operations and feed, or an edge's write path and worker.

    A held node (its identity file is missing or refused) keeps its write path but no
    channel: a held center serves no edge, a held edge stages every shared write for
    the replay that follows once its identity holds again.
    """
    if app is None or node.role is NodeRole.STANDALONE:
        return None, None
    if node.role is NodeRole.CENTER:
        if not node.channel:
            return None, None
        center = Center.create(app, repo, node.node_id)
        await center.intake.load()
        pruned = await center.feed.prune()
        if pruned:
            logger.info("Multi-host sync: pruned %d changes older than the retention", pruned)
        return center, None
    from aiteam.storage.connection import default_db_path

    center_url = node.identity.center_url if node.channel and node.identity is not None else ""
    edge = EdgeSync(app, repo.db_url, node.node_id, center_url, str(default_db_path()), channel=node.channel)
    await edge.start(stopped_because=node.refusal)
    return None, edge


async def _run_startup_backfills(repo: StorageRepository) -> None:
    """Idempotent data backfills every start runs after the schema is current."""
    # Ensure default ecosystem tags exist
    await ensure_default_tags(repo)

    # Stage J: backfill legacy ecosystem rows to the default project
    # so the existing 188 repos remain visible from "AI Team OS" project.
    await _backfill_ecosystem_default_project(repo)

    # v1.5.0-A backfill: deep_review stage_status + project ecosystem settings
    await _backfill_v150_progressive_funnel(repo)

    # Stage J: refresh project_dir → project_id resolution cache
    await refresh_project_dir_cache(repo)

    # v1.6.1 Phase 2: backfill alert_max_new_per_scan from scan_profile to settings
    await _backfill_alert_max_new_per_scan(repo)

    # 2026-07-10 用户裁定：ecosystem 周期刷新 cron 退役（CC 非常驻，长期定时器
    # 无意义且其 emit_event 从无消费者）——改为按需 POST /api/ecosystem/refresh
    # + MCP ecosystem_refresh，需要更新时手动调用。_ensure_ecosystem_weekly_cron 已删。

    # Bug 2 二次修复：backfill stage='shallow_done' 行的 status 字段 running -> completed
    await _backfill_shallow_done_status(repo)

    # D5 双轴收敛：status 派生视图全量回填（R1→R2→F1→F2→F3，幂等）
    await _backfill_dual_axis_convergence(repo)

    # 记忆系统 v2 P0：task memo 升表一次性回填（表空才跑，幂等）
    await _backfill_task_memos(repo)


async def drain_session_jobs(*, leave_leftovers: bool = False) -> None:
    """Stop accepting launches and share one shutdown budget with the hook jobs."""
    launch_settings.start({}, "not_started")
    drains = [drain_launches(timeout=BACKGROUND_DRAIN_TIMEOUT_SECONDS, leave_leftovers=leave_leftovers)]
    if _hook_translator is not None:
        drains.append(_hook_translator.drain(timeout=BACKGROUND_DRAIN_TIMEOUT_SECONDS, leave_leftovers=leave_leftovers))
    await asyncio.gather(*drains)


async def cleanup_dependencies() -> None:
    """Clean up all dependencies (called during lifespan shutdown)."""
    global _repository, _memory_store, _event_bus, _manager, _reaper  # noqa: PLW0603
    global _watchdog_runner, _hook_translator, _task_wall_engine, _asset_backup  # noqa: PLW0603
    global _sync_node, _center, _edge, _feedback_auth  # noqa: PLW0603

    if _asset_backup is not None:
        await _asset_backup.drain(timeout=ASSET_DRAIN_TIMEOUT_SECONDS)

    # hook 后台作业（用量记账、workflow 对账）有界收尾，必须在 close_db 之前。等不完的
    # 会被取消，WARNING 逐个列出键和补救方式：SessionEnd 终测与子 agent 记账不会自动重算。
    # HTTP shutdown 硬退、不走这里，由 routes/system._delayed_exit 自己 drain。
    await drain_session_jobs()
    # Wake push jobs write the ledger: they end (or are cancelled) before close_db too.
    wake_switches.stop()
    await wake_entry.drain(timeout=BACKGROUND_DRAIN_TIMEOUT_SECONDS)

    # 请求账本（含 hook 入库计数）的未落库部分在退出前补落，否则当小时的计数随进程消失。
    # 走事件总线写库，所以在 close_db 之前；HTTP 硬退路径由 routes/system._delayed_exit 自己补。
    from aiteam.api.request_ledger import flush_request_ledger

    await flush_request_ledger()

    if _edge is not None:
        await _edge.stop()
        _edge = None
    _center = None

    # Both loops write to the database; a stop that would wait out the lock is left at
    # the exit budget (exit_writes), and the lease is then not handed back: a new
    # instance waits out its TTL. The release itself has the same bound of its own.
    watchdog, reaper = _watchdog_runner, _reaper
    _watchdog_runner = _reaper = None
    await write_or_abandon({"governance_loops": _stop_governance_loops(watchdog, reaper)})

    await close_db()
    row_ids.set_natural_ids(False)
    sync_context.set_process_node("", NodeRole.STANDALONE.value)
    _sync_node = NodeStatus()
    _repository = None
    _memory_store = None
    _event_bus = None
    _manager = None
    _hook_translator = None
    _task_wall_engine = None
    _asset_backup = None
    _feedback_auth = None


async def _stop_governance_loops(watchdog: WatchdogRunner | None, reaper: StateReaper | None) -> None:
    """Stop both loops at once, then hand the governance lease back, which either would renew until stopped.

    At once: a loop whose write waits on the database lock must not keep the other
    from being cancelled within the exit budget.
    """
    loops = []
    if watchdog is not None:
        loops.append(watchdog.stop())
    if reaper is not None:
        loops.append(reaper.stop_loop())
    await asyncio.gather(*loops)
    if reaper is not None:
        await reaper.stop()  # its loop has stopped: this hands the lease back


def get_sync_node() -> NodeStatus:
    """The identity this process runs under (multi-host sync); standalone by default."""
    return _sync_node


def get_center() -> Center | None:
    """The center's sync, when this node is the center."""
    return _center


def get_edge() -> EdgeSync | None:
    """An edge's sync, when this node is an edge."""
    return _edge


def get_manager() -> TeamManager:
    """Get TeamManager instance, injected via FastAPI Depends()."""
    if _manager is None:
        msg = "TeamManager not initialized, ensure application has started"
        raise RuntimeError(msg)
    return _manager


def get_repository() -> StorageRepository:
    """Get the default StorageRepository instance."""
    if _repository is None:
        msg = "StorageRepository not initialized"
        raise RuntimeError(msg)
    return _repository


def get_global_repository() -> StorageRepository:
    """Get the default global StorageRepository — always the default DB regardless of project context.

    Used by cross-project message endpoints which must read/write the shared global DB,
    not per-project databases.
    """
    if _repository is None:
        msg = "StorageRepository not initialized"
        raise RuntimeError(msg)
    return _repository


def get_scoped_repository(request: Request) -> StorageRepository:
    """Get a project-scoped StorageRepository.

    Resolution order:
    1. X-Project-Id header (explicit project id, used by Dashboard / MCP).
    2. X-Project-Dir header (path string, resolved to id via root_path
       longest-prefix match). Used by MCP tools that only know the cwd.
    3. Falls back to the global unscoped repository when neither is present.

    When a project scope is resolved, all list/create operations on
    project-aware tables (ecosystem 5 数据表 + tasks/teams/agents) are
    automatically filtered to that project via _apply_project_filter.
    """
    # Delegate to get_repository() so FastAPI dependency overrides on
    # get_repository (used by integration tests) still work.
    base_repo = get_repository()
    project_id = request.headers.get("X-Project-Id", "")
    project_dir = ""
    if not project_id:
        project_dir = request.headers.get("X-Project-Dir", "")
        if project_dir:
            # Decode percent-encoding: MCP side encodes non-ASCII (e.g. Chinese
            # path components) so the header stays latin-1 safe.
            import urllib.parse as _up
            project_dir = _up.unquote(project_dir)
            project_id = _resolve_project_id_from_dir(project_dir)
    if not project_id:
        # Unregistered dir: carry the cwd through so direction-memory scoping can
        # bucket by a dir fingerprint instead of silently broadcasting into the
        # global "system" bucket (2026-07-21 cross-contamination fix). We keep
        # _project_scope empty — project_id table filtering must not match a
        # non-existent "dir:" project. When there is no cwd at all, return the
        # shared base_repo unchanged (preserves integration-test dependency
        # overrides for header-less calls).
        if project_dir:
            return StorageRepository(
                db_url=base_repo._db_url, unresolved_dir=project_dir
            )
        return base_repo
    return StorageRepository(db_url=base_repo._db_url, project_scope=project_id)


def _resolve_project_id_from_dir(project_dir: str) -> str:
    """Resolve a project_id from a directory path via longest-prefix root_path match.

    Returns "" when no project matches (caller falls back to unscoped repo).
    Cached projects list is fetched lazily; tolerable cost since this only
    runs when the caller did not already supply X-Project-Id.
    """
    if _repository is None or not project_dir:
        return ""
    try:
        cwd = project_dir.replace("\\", "/").rstrip("/").lower()
        # Best-effort sync read by leveraging asyncio loop.run_until_complete is
        # unsafe inside FastAPI request context — instead we keep a tiny in-process
        # cache populated by the lifespan startup hook.
        cache = _project_dir_cache
        if not cache:
            return ""
        best_id = ""
        best_len = -1
        for rp_lower, pid in cache.items():
            if rp_lower and (cwd == rp_lower or cwd.startswith(rp_lower + "/")) and len(rp_lower) > best_len:
                best_id = pid
                best_len = len(rp_lower)
        return best_id
    except Exception:
        return ""


# Module-level cache: lower-cased root_path -> project_id, refreshed at startup.
_project_dir_cache: dict[str, str] = {}


async def refresh_project_dir_cache(repo: StorageRepository) -> None:
    """Reload the project_dir → project_id cache from DB. Called at startup."""
    try:
        projects = await repo.list_projects()
    except Exception:
        return
    new_cache: dict[str, str] = {}
    for p in projects:
        rp = (p.root_path or "").replace("\\", "/").rstrip("/").lower()
        if rp:
            new_cache[rp] = p.id
    _project_dir_cache.clear()
    _project_dir_cache.update(new_cache)


def get_memory_store() -> MemoryStore:
    """Get MemoryStore instance, injected via FastAPI Depends()."""
    if _memory_store is None:
        msg = "MemoryStore not initialized, ensure application has started"
        raise RuntimeError(msg)
    return _memory_store


def get_event_bus() -> EventBus:
    """Get EventBus instance, injected via FastAPI Depends()."""
    if _event_bus is None:
        msg = "EventBus not initialized, ensure application has started"
        raise RuntimeError(msg)
    return _event_bus


def get_hook_translator() -> HookTranslator:
    """Get HookTranslator singleton, injected via FastAPI Depends()."""
    if _hook_translator is None:
        msg = "HookTranslator not initialized, ensure application has started"
        raise RuntimeError(msg)
    return _hook_translator


def get_asset_backup() -> AssetBackup:
    """The workflow backup, injected via FastAPI Depends()."""
    if _asset_backup is None:
        msg = "AssetBackup not initialized, ensure application has started"
        raise RuntimeError(msg)
    return _asset_backup


def asset_backup_if_started() -> AssetBackup | None:
    """The workflow backup, or None before startup (the hook route only notes events to it)."""
    return _asset_backup


def repository_if_started() -> StorageRepository | None:
    """The default repository, or None outside the API's lifetime (the config-folder scope keeps memory only)."""
    return _repository


def _db_folder(repo: StorageRepository) -> Path:
    """The folder of the request's database: where feedback keeps its files (like the backup's store)."""
    from sqlalchemy.engine import make_url

    from aiteam.storage.connection import default_db_path

    database = make_url(repo.db_url).database
    return Path(database).parent if database else default_db_path().parent


def get_feedback_auth(repo: StorageRepository = Depends(get_repository)) -> AppAuth:
    """OS's GitHub App authorization for feedback: one per process (its device flows live in
    memory, and its lock keeps two requests from spending one refresh token)."""
    global _feedback_auth  # noqa: PLW0603 - one process, one authorization state
    if _feedback_auth is None:
        _feedback_auth = AppAuth(default_store(_db_folder(repo)))
    return _feedback_auth


def get_feedback_service(repo: StorageRepository = Depends(get_repository),
                         bus: EventBus = Depends(get_event_bus),
                         auth: AppAuth = Depends(get_feedback_auth)) -> FeedbackService:
    """Feedback on GitHub (aiteam.feedback), over the request's repository and event bus.

    Built per request from them, so a test that replaces them replaces this too.
    """

    async def projects() -> list[tuple[str, str]]:
        return [(project.name, project.root_path or "") for project in await repo.list_projects()]

    return FeedbackService(FeedbackRepository(repo.db_url), projects=projects, emit=bus.emit,
                           data_dir=_db_folder(repo), auth=auth)


def get_task_wall_engine() -> TaskWallEngine:
    """Get TaskWallEngine instance, injected via FastAPI Depends()."""
    if _task_wall_engine is None:
        msg = "TaskWallEngine not initialized, ensure application has started"
        raise RuntimeError(msg)
    return _task_wall_engine
