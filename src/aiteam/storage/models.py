"""AI Team OS — SQLAlchemy ORM model definitions.

Maps Pydantic models from types.py to SQLAlchemy 2.0 ORM models
for SQLite data persistence.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Float,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from aiteam.clock import utc_now
from aiteam.storage.compressed_columns import CompressedJSON, CompressedText
from aiteam.storage.utc_type import UtcDateTime
from aiteam.sync.context import current_origin
from aiteam.types import (
    Agent,
    AgentActivity,
    AgentDispatch,
    AgentStatus,
    AttributionExclusion,
    ChannelClaimRejection,
    ChannelDeclaration,
    ChannelDeclarationDetails,
    ChannelDeclarationState,
    ChannelMessage,
    ChannelReadCursor,
    ChannelSessionIdentity,
    CrossMessage,
    CrossMessageType,
    DataSource,
    DataSourceKind,
    DemoResult,
    DispatchKind,
    DispatchSource,
    EcosystemDeepReview,
    EcosystemDeepReviewStatus,
    EcosystemIndexDiff,
    EcosystemProjectSettings,
    EcosystemRelation,
    EcosystemRelationType,
    EcosystemRepoEvent,
    EcosystemRepoProfile,
    EcosystemRepoStatusSnapshot,
    EcosystemRepoTag,
    EcosystemScanRun,
    EcosystemScanStrategy,
    EcosystemShallowBatch,
    EcosystemStageStatus,
    EcosystemStatusChange,
    EcosystemTag,
    EcosystemTagCategory,
    EcosystemTagSource,
    Event,
    EventType,
    HarnessId,
    IntegrationRecommendation,
    KnowledgeLink,
    LeaderBriefing,
    Meeting,
    MeetingMessage,
    MeetingStatus,
    Memory,
    MemoryScope,
    Notice,
    NoticeDelivery,
    NoticeStatus,
    OrchestrationMode,
    Phase,
    PhaseStatus,
    Project,
    Report,
    ScanProfile,
    SessionLaunch,
    StageTransition,
    Task,
    TaskHorizon,
    TaskMemo,
    TaskPriority,
    TaskStatus,
    Team,
    TokenSource,
    WakeBinding,
    WakeDelivery,
    WorkflowAgent,
    WorkflowRun,
)

# ============================================================
# Base class
# ============================================================


class Base(DeclarativeBase):
    """SQLAlchemy declarative base class."""

    pass


class OriginNodeMixin:
    """The node a synced row was created on (multi-host sync, see aiteam.sync.tables).

    Empty means "not recorded": every row written before the node joined a sync,
    and every row of a standalone node. Old rows are never backfilled: an empty
    origin and a known machine are different statements. A new row gets the node it
    is written for (aiteam.sync.context.current_origin): this node, or the edge whose
    operation the center is carrying out. Raw SQL inserts get the empty default.
    """

    origin_node: Mapped[str] = mapped_column(
        String(64), nullable=False, default=current_origin, server_default="",
    )


# ============================================================
# ORM Models
# ============================================================


class ProjectModel(OriginNodeMixin, Base):
    """Projects table."""

    __tablename__ = "projects"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    root_path: Mapped[str] = mapped_column(String(500), unique=True, default="")
    description: Mapped[str] = mapped_column(Text, default="")
    config: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now)

    def to_pydantic(self) -> Project:
        """Convert to Pydantic model."""
        return Project(
            id=self.id,
            name=self.name,
            root_path=self.root_path or "",
            description=self.description or "",
            config=self.config or {},
            created_at=self.created_at,
            updated_at=self.updated_at,
        )

    @staticmethod
    def from_pydantic(project: Project) -> ProjectModel:
        """Create an ORM instance from a Pydantic model."""
        return ProjectModel(
            id=project.id,
            name=project.name,
            root_path=project.root_path,
            description=project.description,
            config=project.config,
            created_at=project.created_at,
            updated_at=project.updated_at,
        )


class PhaseModel(OriginNodeMixin, Base):
    """Phases table."""

    __tablename__ = "phases"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="planning")
    order: Mapped[int] = mapped_column(Integer, default=0)
    config: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now)

    def to_pydantic(self) -> Phase:
        """Convert to Pydantic model."""
        return Phase(
            id=self.id,
            project_id=self.project_id,
            name=self.name,
            description=self.description or "",
            status=PhaseStatus(self.status),
            order=self.order or 0,
            config=self.config or {},
            created_at=self.created_at,
            updated_at=self.updated_at,
        )

    @staticmethod
    def from_pydantic(phase: Phase) -> PhaseModel:
        """Create an ORM instance from a Pydantic model."""
        return PhaseModel(
            id=phase.id,
            project_id=phase.project_id,
            name=phase.name,
            description=phase.description,
            status=phase.status.value,
            order=phase.order,
            config=phase.config,
            created_at=phase.created_at,
            updated_at=phase.updated_at,
        )


class TeamModel(OriginNodeMixin, Base):
    """Teams table."""

    __tablename__ = "teams"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    mode: Mapped[str] = mapped_column(String(20), nullable=False, default="coordinate")
    project_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    leader_agent_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="active")
    summary: Mapped[str] = mapped_column(String(500), default="")
    config: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now)
    completed_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)

    def to_pydantic(self) -> Team:
        """Convert to Pydantic model."""
        from aiteam.types import TeamStatus

        return Team(
            id=self.id,
            origin_node=self.origin_node or "",
            name=self.name,
            mode=OrchestrationMode(self.mode),
            project_id=self.project_id,
            leader_agent_id=self.leader_agent_id,
            status=TeamStatus(self.status) if self.status else TeamStatus.ACTIVE,
            summary=self.summary or "",
            config=self.config or {},
            created_at=self.created_at,
            updated_at=self.updated_at,
            completed_at=self.completed_at,
        )

    @staticmethod
    def from_pydantic(team: Team) -> TeamModel:
        """Create an ORM instance from a Pydantic model."""
        return TeamModel(
            id=team.id,
            name=team.name,
            mode=team.mode.value,
            project_id=team.project_id,
            leader_agent_id=team.leader_agent_id,
            status=team.status.value if hasattr(team.status, "value") else str(team.status),
            summary=team.summary,
            config=team.config,
            created_at=team.created_at,
            updated_at=team.updated_at,
            completed_at=team.completed_at,
        )


class AgentModel(OriginNodeMixin, Base):
    """Agents table."""

    __tablename__ = "agents"
    __table_args__ = (
        # Partial UNIQUE on cc_tool_use_id: two concurrent create-if-absent paths
        # (SubagentStart coroutine vs reaper live-tail member reap) must not both
        # insert a member row for the same CC tool_use id → duplicate member rows /
        # orphan busy (audit B1). NULL *and empty-string* cc ids (leaders, plain api
        # agents, or subagents whose agent_id was trimmed from an oversized payload)
        # mean "no cc id" and are exempt — otherwise two distinct cc-less members would
        # collapse onto one '' key. Existing file DBs get this via
        # connection._ensure_agents_cc_tool_use_id_unique (dedup + CREATE UNIQUE INDEX);
        # new/in-memory DBs get it here through create_all.
        Index(
            "uq_agents_cc_tool_use_id",
            "cc_tool_use_id",
            unique=True,
            sqlite_where=text("cc_tool_use_id IS NOT NULL AND cc_tool_use_id != ''"),
            postgresql_where=text("cc_tool_use_id IS NOT NULL AND cc_tool_use_id != ''"),
        ),
        # The execution lanes start every read from a session's agents
        # (aiteam.storage.lane_queries); existing databases get it from INDEXES_TO_ENSURE.
        Index("ix_agents_session_id", "session_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    team_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    role: Mapped[str] = mapped_column(String(100), nullable=False)
    system_prompt: Mapped[str] = mapped_column(Text, default="")
    model: Mapped[str] = mapped_column(String(100), default="")
    status: Mapped[str] = mapped_column(String(20), default="waiting")
    config: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    source: Mapped[str] = mapped_column(String(20), default="api")
    session_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    cc_tool_use_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    current_task: Mapped[str | None] = mapped_column(Text, nullable=True)
    project_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    current_phase_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    trust_score: Mapped[float] = mapped_column(Float, default=0.5)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now)
    last_active_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    # Agent reuse governance P1 (batch 1B): sub-agent context watermark ledger.
    # See docs/agent-reuse-design.md section 4.3. reuse_domain is provisioned for
    # the P2 decision layer and stays NULL in P1.
    ctx_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ctx_window: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ctx_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    transcript_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    ctx_measured_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    reuse_domain: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # 计费口径 token 归因（与上面的 ctx_* "上下文水位"是两回事：水位是"这个 agent
    # 现在占了多少上下文"，这里是"这个 agent 一共烧了多少钱"）。由 SubagentStop
    # 从子 agent transcript 按 requestId 分组解析回填。NULL 表示尚未采集到，
    # **不等于 0**——no-data 与 zero 必须分得开。
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cache_creation_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cache_read_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tokens_measured_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    # 上面四层数的来源：transcript 定真 / 别名兜底（TokenSource）。NULL = 未采集。
    # 纯审计列，不参与任何计算——"这个数是怎么来的"必须随行持久化，否则事后不可辨。
    tokens_source: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # reasoning 层：output_tokens 的**子集**（types.TOKEN_SUBSET_LAYERS），单独存是
    # 为了看清"思考"占了多少输出。它刻意**不进** repository._TOKEN_LEDGER_COLUMNS
    # ——那四列是相互独立的账，把一个子集混进去会让保留闸的判据虚增。
    reasoning_output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # harness 维度（r5 §4.4）。四列全部 nullable、无 UNIQUE、无 DATETIME：
    # 新列不带时间戳是刻意的，绕开 UTC 平移换算面（旧备份恢复时的时钟制式陷阱）。
    # NULL = 未标注，不等于 claude-code —— 历史行不回填。
    harness: Mapped[str | None] = mapped_column(String(20), nullable=True)
    harness_version: Mapped[str | None] = mapped_column(String(40), nullable=True)
    codex_home_dir: Mapped[str | None] = mapped_column(Text, nullable=True)  # types.Agent.codex_home_dir
    codex_host_pid: Mapped[int | None] = mapped_column(Integer, nullable=True)
    codex_host_started_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    # 派工调用 id。**刻意不加 UNIQUE**：来源链可能全失落也可能重名，加唯一约束会在
    # DISPATCH_EDGE_UNRESOLVED 批量出现时把入库打死（r5 §4.3）。别"补齐对称性"。
    dispatch_call_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 用量归因的行级标记（types.Agent 同名字段）。放列不放 config：每一条统计查询都
    # 要按它过滤，而 config 是多个写方整体替换的自由 JSON，标记放那里会被无关的写入
    # 顺手抹掉，统计随之悄悄回到重复计。
    attribution_exclusion: Mapped[str | None] = mapped_column(String(32), nullable=True)
    attribution_exclusion_of: Mapped[str | None] = mapped_column(String(36), nullable=True)
    # Longest accepted value: codex_parser_rejected:<code> (types.CodexParserRejection, 86).
    usage_unmeasurable: Mapped[str | None] = mapped_column(String(96), nullable=True)

    def to_pydantic(self) -> Agent:
        """Convert to Pydantic model."""
        return Agent(
            id=self.id,
            origin_node=self.origin_node or "",
            team_id=self.team_id,
            name=self.name,
            role=self.role,
            system_prompt=self.system_prompt or "",
            # 读路径绝不注入具体型号：DB 为空就如实返回空（曾在此把清洗后的
            # 空值又"读成"claude-opus-4-7，DB 干净而 API 说谎——2026-07-07 实录）。
            model=self.model or "",
            status=AgentStatus(self.status),
            config=self.config or {},
            source=self.source or "api",
            session_id=self.session_id,
            cc_tool_use_id=self.cc_tool_use_id,
            current_task=self.current_task,
            project_id=self.project_id,
            current_phase_id=self.current_phase_id,
            trust_score=self.trust_score if self.trust_score is not None else 0.5,
            created_at=self.created_at,
            last_active_at=self.last_active_at,
            ctx_tokens=self.ctx_tokens,
            ctx_window=self.ctx_window,
            ctx_pct=self.ctx_pct,
            transcript_path=self.transcript_path,
            ctx_measured_at=self.ctx_measured_at,
            reuse_domain=self.reuse_domain,
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
            cache_creation_tokens=self.cache_creation_tokens,
            cache_read_tokens=self.cache_read_tokens,
            tokens_measured_at=self.tokens_measured_at,
            tokens_source=TokenSource(self.tokens_source) if self.tokens_source else None,
            reasoning_output_tokens=self.reasoning_output_tokens,
            harness=HarnessId(self.harness) if self.harness else None,
            harness_version=self.harness_version,
            codex_home_dir=self.codex_home_dir,
            codex_host_pid=self.codex_host_pid,
            codex_host_started_at=self.codex_host_started_at,
            dispatch_call_id=self.dispatch_call_id,
            attribution_exclusion=(
                AttributionExclusion(self.attribution_exclusion)
                if self.attribution_exclusion
                else None
            ),
            attribution_exclusion_of=self.attribution_exclusion_of,
            usage_unmeasurable=self.usage_unmeasurable,
        )

    @staticmethod
    def from_pydantic(agent: Agent) -> AgentModel:
        """Create an ORM instance from a Pydantic model."""
        return AgentModel(
            id=agent.id,
            team_id=agent.team_id,
            name=agent.name,
            role=agent.role,
            system_prompt=agent.system_prompt,
            model=agent.model,
            status=agent.status.value,
            config=agent.config,
            source=agent.source,
            session_id=agent.session_id,
            cc_tool_use_id=agent.cc_tool_use_id,
            current_task=agent.current_task,
            project_id=agent.project_id,
            current_phase_id=agent.current_phase_id,
            trust_score=agent.trust_score,
            created_at=agent.created_at,
            last_active_at=agent.last_active_at,
            ctx_tokens=agent.ctx_tokens,
            ctx_window=agent.ctx_window,
            ctx_pct=agent.ctx_pct,
            transcript_path=agent.transcript_path,
            ctx_measured_at=agent.ctx_measured_at,
            reuse_domain=agent.reuse_domain,
            input_tokens=agent.input_tokens,
            output_tokens=agent.output_tokens,
            cache_creation_tokens=agent.cache_creation_tokens,
            cache_read_tokens=agent.cache_read_tokens,
            tokens_measured_at=agent.tokens_measured_at,
            tokens_source=agent.tokens_source.value if agent.tokens_source else None,
            reasoning_output_tokens=agent.reasoning_output_tokens,
            harness=agent.harness.value if agent.harness else None,
            harness_version=agent.harness_version,
            codex_home_dir=agent.codex_home_dir,
            codex_host_pid=agent.codex_host_pid,
            codex_host_started_at=agent.codex_host_started_at,
            dispatch_call_id=agent.dispatch_call_id,
            attribution_exclusion=(
                agent.attribution_exclusion.value if agent.attribution_exclusion else None
            ),
            attribution_exclusion_of=agent.attribution_exclusion_of,
            usage_unmeasurable=str(agent.usage_unmeasurable) if agent.usage_unmeasurable else None,
        )


class TaskModel(OriginNodeMixin, Base):
    """Tasks table."""

    __tablename__ = "tasks"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    team_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    assigned_to: Mapped[str | None] = mapped_column(String(36), nullable=True)
    result: Mapped[str | None] = mapped_column(Text, nullable=True)
    parent_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    project_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    depends_on: Mapped[dict[str, Any]] = mapped_column(JSON, default=list)
    depth: Mapped[int] = mapped_column(default=0)
    order: Mapped[int] = mapped_column(default=0)
    template_id: Mapped[str | None] = mapped_column(String(50), nullable=True)
    priority: Mapped[str] = mapped_column(String(20), default="medium")
    horizon: Mapped[str] = mapped_column(String(20), default="short")
    tags: Mapped[list[str]] = mapped_column(JSON, default=list)
    config: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    cc_task_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now)
    started_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)

    def to_pydantic(self) -> Task:
        """Convert to Pydantic model."""
        return Task(
            id=self.id,
            team_id=self.team_id,
            title=self.title,
            description=self.description or "",
            status=TaskStatus(self.status),
            assigned_to=self.assigned_to,
            result=self.result,
            parent_id=self.parent_id,
            project_id=self.project_id,
            depends_on=self.depends_on if isinstance(self.depends_on, list) else [],
            depth=self.depth or 0,
            order=self.order or 0,
            template_id=self.template_id,
            priority=TaskPriority(self.priority) if self.priority else TaskPriority.MEDIUM,
            horizon=TaskHorizon(self.horizon) if self.horizon else TaskHorizon.SHORT,
            tags=self.tags if isinstance(self.tags, list) else [],
            config=self.config if isinstance(self.config, dict) else {},
            cc_task_id=self.cc_task_id,
            created_at=self.created_at,
            started_at=self.started_at,
            completed_at=self.completed_at,
        )

    @staticmethod
    def from_pydantic(task: Task) -> TaskModel:
        """Create an ORM instance from a Pydantic model."""
        return TaskModel(
            id=task.id,
            team_id=task.team_id,
            title=task.title,
            description=task.description,
            status=task.status.value,
            assigned_to=task.assigned_to,
            result=task.result,
            parent_id=task.parent_id,
            project_id=task.project_id,
            depends_on=task.depends_on,
            depth=task.depth,
            order=task.order,
            template_id=task.template_id,
            priority=task.priority.value,
            horizon=task.horizon.value,
            tags=task.tags,
            config=task.config,
            cc_task_id=task.cc_task_id,
            created_at=task.created_at,
            started_at=task.started_at,
            completed_at=task.completed_at,
        )


class TaskMemoModel(OriginNodeMixin, Base):
    """Task memos table (记忆系统 v2 P0：情景层升表).

    从 tasks.config['memo'] JSON 数组升为独立行，带行级 ID + 失效轴 + 质量分。
    表随 Base.metadata.create_all 自动建（含下方两个索引），无需列迁移。
    """

    __tablename__ = "task_memos"
    __table_args__ = (
        Index("idx_memos_task", "task_id"),
        Index("idx_memos_valid", "project_id", "invalid_at"),
        # The task-wall digest reads each open task's memos by time (recent window,
        # then the latest few before it); without created_at in the key every read
        # walks the task's whole history. Old DBs: connection._ensure_task_memo_time_index.
        Index("idx_memos_task_created", "task_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(36), nullable=False)
    project_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    author: Mapped[str] = mapped_column(String(100), default="leader")
    memo_type: Mapped[str] = mapped_column(String(20), default="progress")
    content: Mapped[str] = mapped_column(Text, nullable=False)
    scope_path: Mapped[str] = mapped_column(String(200), default="")
    quality_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    invalid_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    invalidated_by: Mapped[str | None] = mapped_column(String(36), nullable=True)
    meta: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        UtcDateTime, default=utc_now, nullable=False
    )

    def to_pydantic(self) -> TaskMemo:
        """Convert to Pydantic model."""
        return TaskMemo(
            id=self.id,
            task_id=self.task_id,
            project_id=self.project_id,
            author=self.author or "leader",
            memo_type=self.memo_type or "progress",
            content=self.content,
            scope_path=self.scope_path or "",
            quality_score=self.quality_score,
            invalid_at=self.invalid_at,
            invalidated_by=self.invalidated_by,
            meta=self.meta if isinstance(self.meta, dict) else {},
            created_at=self.created_at,
        )

    @staticmethod
    def from_pydantic(memo: TaskMemo) -> TaskMemoModel:
        """Create an ORM instance from a Pydantic model."""
        return TaskMemoModel(
            id=memo.id,
            task_id=memo.task_id,
            project_id=memo.project_id,
            author=memo.author,
            memo_type=memo.memo_type,
            content=memo.content,
            scope_path=memo.scope_path,
            quality_score=memo.quality_score,
            invalid_at=memo.invalid_at,
            invalidated_by=memo.invalidated_by,
            meta=memo.meta,
            created_at=memo.created_at,
        )


class MemoryModel(OriginNodeMixin, Base):
    """Memories table.

    记忆系统 v2 P1：方向层激活——加 kind/invalid_at/invalidated_by/source_refs 四列
    （既有库经 connection.COLUMNS_TO_ENSURE 补列，新库/内存库由 create_all 直接建齐）。
    """

    __tablename__ = "memories"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    scope: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    scope_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(String(20), default="preference")
    metadata_json: Mapped[dict[str, Any]] = mapped_column("metadata", JSON, default=dict)
    source_refs: Mapped[list[Any]] = mapped_column(JSON, default=list)
    invalid_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    invalidated_by: Mapped[str | None] = mapped_column(String(36), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now)
    accessed_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now)

    def to_pydantic(self) -> Memory:
        """Convert to Pydantic model."""
        return Memory(
            id=self.id,
            scope=MemoryScope(self.scope),
            scope_id=self.scope_id,
            content=self.content,
            kind=self.kind or "preference",
            metadata=self.metadata_json or {},
            source_refs=self.source_refs if isinstance(self.source_refs, list) else [],
            invalid_at=self.invalid_at,
            invalidated_by=self.invalidated_by,
            created_at=self.created_at,
            accessed_at=self.accessed_at,
        )

    @staticmethod
    def from_pydantic(memory: Memory) -> MemoryModel:
        """Create an ORM instance from a Pydantic model."""
        return MemoryModel(
            id=memory.id,
            scope=memory.scope.value,
            scope_id=memory.scope_id,
            content=memory.content,
            kind=memory.kind,
            metadata_json=memory.metadata,
            source_refs=memory.source_refs,
            invalid_at=memory.invalid_at,
            invalidated_by=memory.invalidated_by,
            created_at=memory.created_at,
            accessed_at=memory.accessed_at,
        )


class EventModel(OriginNodeMixin, Base):
    """Events table."""

    __tablename__ = "events"
    __table_args__ = (
        # The log is read newest first, whole or one type at a time.
        Index("ix_events_timestamp", "timestamp"),
        Index("ix_events_type_timestamp", "type", "timestamp"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    type: Mapped[str] = mapped_column(String(50), nullable=False)
    source: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    data: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    timestamp: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now)
    # Enhanced event context fields (v0.9)
    entity_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    entity_type: Mapped[str | None] = mapped_column(String(50), nullable=True)
    state_snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)

    def to_pydantic(self) -> Event:
        """Convert to Pydantic model."""
        return Event(
            id=self.id,
            origin_node=self.origin_node or "",
            type=EventType(self.type),
            source=self.source,
            data=self.data or {},
            timestamp=self.timestamp,
            entity_id=self.entity_id,
            entity_type=self.entity_type,
            state_snapshot=self.state_snapshot,
        )

    @staticmethod
    def from_pydantic(event: Event) -> EventModel:
        """Create an ORM instance from a Pydantic model."""
        return EventModel(
            id=event.id,
            type=event.type.value,
            source=event.source,
            data=event.data,
            timestamp=event.timestamp,
            entity_id=event.entity_id,
            entity_type=event.entity_type,
            state_snapshot=event.state_snapshot,
        )


class MeetingModel(OriginNodeMixin, Base):
    """Meetings table."""

    __tablename__ = "meetings"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    team_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    topic: Mapped[str] = mapped_column(String(500), nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="active")
    participants: Mapped[list[str]] = mapped_column(JSON, default=list)
    project_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    meta_json: Mapped[dict] = mapped_column(JSON, default=dict, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now)
    concluded_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)

    def to_pydantic(self) -> Meeting:
        """Convert to Pydantic model."""
        return Meeting(
            id=self.id,
            team_id=self.team_id,
            topic=self.topic,
            status=MeetingStatus(self.status),
            participants=self.participants or [],
            project_id=self.project_id,
            meta_json=self.meta_json or {},
            created_at=self.created_at,
            concluded_at=self.concluded_at,
        )

    @staticmethod
    def from_pydantic(meeting: Meeting) -> MeetingModel:
        """Create an ORM instance from a Pydantic model."""
        return MeetingModel(
            id=meeting.id,
            team_id=meeting.team_id,
            topic=meeting.topic,
            status=meeting.status.value,
            participants=meeting.participants,
            project_id=meeting.project_id,
            meta_json=meeting.meta_json,
            created_at=meeting.created_at,
            concluded_at=meeting.concluded_at,
        )


class MeetingMessageModel(OriginNodeMixin, Base):
    """Meeting messages table."""

    __tablename__ = "meeting_messages"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    meeting_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    agent_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    agent_name: Mapped[str] = mapped_column(String(100), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    round_number: Mapped[int] = mapped_column(default=1)
    timestamp: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    def to_pydantic(self) -> MeetingMessage:
        """Convert to Pydantic model."""
        return MeetingMessage(
            id=self.id,
            meeting_id=self.meeting_id,
            agent_id=self.agent_id,
            agent_name=self.agent_name,
            content=self.content,
            round_number=self.round_number,
            timestamp=self.timestamp,
            msg_metadata=self.metadata_json or {},
        )

    @staticmethod
    def from_pydantic(msg: MeetingMessage) -> MeetingMessageModel:
        """Create an ORM instance from a Pydantic model."""
        return MeetingMessageModel(
            id=msg.id,
            meeting_id=msg.meeting_id,
            agent_id=msg.agent_id,
            agent_name=msg.agent_name,
            content=msg.content,
            round_number=msg.round_number,
            timestamp=msg.timestamp,
            metadata_json=msg.msg_metadata or {},
        )


class AgentActivityModel(OriginNodeMixin, Base):
    """Agent activity records table."""

    __tablename__ = "agent_activities"
    __table_args__ = (
        # One agent's rows newest first, and per-agent statistics over the whole table
        # without reading its wide rows (StorageRepository._activity_totals).
        Index("ix_agent_activities_agent_time", "agent_id", "timestamp", "tool_name", "status", "duration_ms"),
        # Every agent's rows of a time window, and the latest failures.
        Index("ix_agent_activities_time", "timestamp", "agent_id", "status"),
        # Tool calls whose events are read from their row, newest first (storage.tool_call_events).
        Index("ix_agent_activities_tool_events_time", "timestamp", sqlite_where=text("tool_events IS NOT NULL")),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    agent_id: Mapped[str] = mapped_column(String(36), nullable=False)
    session_id: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    tool_name: Mapped[str] = mapped_column(String(100), nullable=False)
    input_summary: Mapped[str] = mapped_column(CompressedText, default="")
    output_summary: Mapped[str] = mapped_column(CompressedText, default="")
    timestamp: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="completed")
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 轮次身份（r5 §6.2）。CC 载荷无此概念 -> CC 行恒为 NULL；Codex 侧用它区分
    # "属于本会话主轮"与"挂不上任何主轮"的工具调用。nullable、无 UNIQUE。
    turn_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # When a Codex call was seen to end (Codex reports no duration, which stays NULL);
    # NULL on CC rows, whose end is timestamp + duration_ms. The only record of it
    # since tool events are no longer stored (aiteam.storage.tool_call_events).
    ended_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    # The call's events read from this row (aiteam.storage.tool_call_events): by phase,
    # "start" and "end", the data each carries beyond the row. A phase not here has its
    # event in the events table, where every tool event was stored before this column.
    tool_events: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True), nullable=True)

    def to_pydantic(self) -> AgentActivity:
        """Convert to Pydantic model."""
        return AgentActivity(
            id=self.id,
            origin_node=self.origin_node or "",
            agent_id=self.agent_id,
            session_id=self.session_id,
            tool_name=self.tool_name,
            input_summary=self.input_summary or "",
            output_summary=self.output_summary or "",
            timestamp=self.timestamp,
            duration_ms=self.duration_ms,
            status=self.status or "completed",
            error=self.error,
            turn_id=self.turn_id,
            ended_at=self.ended_at,
        )

    @staticmethod
    def from_pydantic(activity: AgentActivity) -> AgentActivityModel:
        """Create an ORM instance from a Pydantic model."""
        return AgentActivityModel(
            id=activity.id,
            agent_id=activity.agent_id,
            session_id=activity.session_id,
            tool_name=activity.tool_name,
            input_summary=activity.input_summary,
            output_summary=activity.output_summary,
            timestamp=activity.timestamp,
            duration_ms=activity.duration_ms,
            status=activity.status,
            error=activity.error,
            turn_id=activity.turn_id,
            ended_at=activity.ended_at,
        )


class AgentDispatchModel(OriginNodeMixin, Base):
    """Dispatches, wakes and handbacks, one row per completed tool call.

    Written by the tool-completion hook (aiteam.services.dispatch_capture) and, for
    history, by scripts/backfill_agent_dispatches.py. Ids derive from the session,
    the kind and the host's call id, so a redelivered hook event or a second backfill
    run adds nothing. A caller not known at the time may be filled in later; nothing
    else is changed. Never deleted, like the agent rows it describes.
    See docs/subagent-execution-lanes-design.md §6.7.
    """

    __tablename__ = "agent_dispatches"
    __table_args__ = (
        Index("ix_agent_dispatches_session_time", "session_id", "occurred_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    session_id: Mapped[str] = mapped_column(String(100), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    call_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    caller_agent_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    subject_host_id: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)
    harness: Mapped[str | None] = mapped_column(String(20), nullable=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    agent_type: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    model: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    body_head: Mapped[str] = mapped_column(Text, nullable=False, default="")
    occurred_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="hook")

    def to_pydantic(self) -> AgentDispatch:
        return AgentDispatch(
            id=self.id,
            origin_node=self.origin_node or "",
            session_id=self.session_id,
            kind=DispatchKind(self.kind),
            call_id=self.call_id,
            caller_agent_id=self.caller_agent_id,
            subject_host_id=self.subject_host_id,
            harness=HarnessId(self.harness) if self.harness else None,
            title=self.title or "",
            agent_type=self.agent_type or "",
            model=self.model or "",
            body_head=self.body_head or "",
            occurred_at=self.occurred_at,
            source=DispatchSource(self.source),
        )


class ScheduledTaskModel(OriginNodeMixin, Base):
    """Scheduled wakes of the retired wake_agent scheduler.

    No route or reaper step reads or writes it any more. The table stays, rows and
    all, and a new database gets it too, so every database holds the same tables.
    Still read by the container-team purge (a team with rows here is kept) and
    carried by the sync like any shared table.
    """

    __tablename__ = "scheduled_tasks"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    team_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="")
    interval_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    action_type: Mapped[str] = mapped_column(String(50), nullable=False)
    action_config: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_run_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    next_run_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now)


class CrossMessageModel(Base):
    """Cross-project messages table — stored in the global default DB."""

    __tablename__ = "cross_messages"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    from_project_id: Mapped[str] = mapped_column(String(12), nullable=False, index=True)
    from_project_dir: Mapped[str] = mapped_column(String(500), nullable=False)
    to_project_id: Mapped[str | None] = mapped_column(String(12), nullable=True, index=True)
    sender_name: Mapped[str] = mapped_column(String(100), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    message_type: Mapped[str] = mapped_column(String(20), nullable=False, default="notification")
    metadata_json: Mapped[dict[str, Any]] = mapped_column("metadata", JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now)
    read_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)

    def to_pydantic(self) -> CrossMessage:
        """Convert to Pydantic model."""
        return CrossMessage(
            id=self.id,
            from_project_id=self.from_project_id,
            from_project_dir=self.from_project_dir,
            to_project_id=self.to_project_id,
            sender_name=self.sender_name,
            content=self.content,
            message_type=CrossMessageType(self.message_type),
            metadata=self.metadata_json or {},
            created_at=self.created_at,
            read_at=self.read_at,
        )

    @staticmethod
    def from_pydantic(msg: CrossMessage) -> CrossMessageModel:
        """Create an ORM instance from a Pydantic model."""
        return CrossMessageModel(
            id=msg.id,
            from_project_id=msg.from_project_id,
            from_project_dir=msg.from_project_dir,
            to_project_id=msg.to_project_id,
            sender_name=msg.sender_name,
            content=msg.content,
            message_type=msg.message_type.value,
            metadata_json=msg.metadata,
            created_at=msg.created_at,
            read_at=msg.read_at,
        )


class WakeSessionModel(OriginNodeMixin, Base):
    """The ledger of the retired scheduled wakes and fleet dispatches.

    No route or reaper step writes or prunes it any more: the runs it records cannot
    be measured again. Kept like scheduled_tasks; read by the container-team purge,
    carried by the sync, and a center never takes in a deletion of it
    (aiteam.sync.tables.KEPT_ON_DELETE).
    """

    __tablename__ = "wake_sessions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    scheduled_task_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    agent_name: Mapped[str] = mapped_column(String(200), nullable=False, index=True)
    team_id: Mapped[str] = mapped_column(String(36), nullable=True, default="")
    started_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    outcome: Mapped[str] = mapped_column(String(50), nullable=False, default="")
    triage_result: Mapped[str] = mapped_column(Text, nullable=True, default="")
    stdout_summary: Mapped[str] = mapped_column(Text, nullable=True, default="")
    exit_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    duration_seconds: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)


class LeaderBriefingModel(OriginNodeMixin, Base):
    """Leader briefings table — pending decision items for user review."""

    __tablename__ = "leader_briefings"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=True, default="")
    options: Mapped[str] = mapped_column(Text, nullable=True, default="")
    recommendation: Mapped[str] = mapped_column(Text, nullable=True, default="")
    urgency: Mapped[str] = mapped_column(String(20), nullable=False, default="medium")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    resolution: Mapped[str] = mapped_column(Text, nullable=True, default="")
    project_id: Mapped[str] = mapped_column(String(36), nullable=True, default="")
    tags: Mapped[list[str]] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)

    def to_pydantic(self) -> LeaderBriefing:
        """Convert to Pydantic model."""
        return LeaderBriefing(
            id=self.id,
            title=self.title,
            description=self.description or "",
            options=self.options or "",
            recommendation=self.recommendation or "",
            urgency=self.urgency or "medium",
            status=self.status or "pending",
            resolution=self.resolution or "",
            project_id=self.project_id or "",
            tags=self.tags or [],
            created_at=self.created_at,
            resolved_at=self.resolved_at,
        )

    @staticmethod
    def from_pydantic(briefing: LeaderBriefing) -> LeaderBriefingModel:
        """Create an ORM instance from a Pydantic model."""
        return LeaderBriefingModel(
            id=briefing.id,
            title=briefing.title,
            description=briefing.description,
            options=briefing.options,
            recommendation=briefing.recommendation,
            urgency=briefing.urgency,
            status=briefing.status,
            resolution=briefing.resolution,
            project_id=briefing.project_id,
            tags=briefing.tags,
            created_at=briefing.created_at,
            resolved_at=briefing.resolved_at,
        )


class NoticeModel(Base):
    """User-facing notice ledger: one row per dedup key (docs/user-notice-design.md).

    The table is created by ``Base.metadata.create_all``. Its non-key columns are
    also registered in COLUMNS_TO_ENSURE, so a database that got an earlier
    shape of this table (a development build) is repaired instead of failing on
    the first query. Any column added later must be registered there too.
    """

    __tablename__ = "notices"
    __table_args__ = (
        Index("ix_notices_status_catalog", "status", "catalog_id"),
    )

    key: Mapped[str] = mapped_column(String(512), primary_key=True)
    catalog_id: Mapped[str] = mapped_column(String(64), nullable=False)
    variant: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    params: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    project_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    session_id: Mapped[str] = mapped_column(String(256), nullable=False, default="")
    # Host audience: "" for every host, else the one host whose sessions may see it.
    host: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    source: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active")
    snoozed_until: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)
    cleared_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)

    def to_pydantic(self) -> Notice:
        """Convert to Pydantic model."""
        return Notice(
            key=self.key,
            catalog_id=self.catalog_id,
            variant=self.variant or "",
            params=self.params if isinstance(self.params, dict) else {},
            project_id=self.project_id or "",
            session_id=self.session_id or "",
            host=self.host if self.host in ("cc", "codex") else "",
            source=self.source or "",
            status=NoticeStatus(self.status or "active"),
            snoozed_until=self.snoozed_until,
            first_seen_at=self.first_seen_at,
            last_seen_at=self.last_seen_at,
            cleared_at=self.cleared_at,
        )


class NoticeDeliveryModel(Base):
    """One key given to one host session in one context (docs/user-notice-design.md §17.3).

    The give statement's guard (``StorageRepository.give_notice_delivery``)
    arbitrates racers; the unique index on (key, host, session_id, context_gen)
    backs it up. Created by ``create_all``; columns registered in
    COLUMNS_TO_ENSURE like ``notices``, and the unique index is re-asserted (the
    pre-context three-column one dropped) by the SQLite migration.
    """

    __tablename__ = "notice_deliveries"
    __table_args__ = (
        # A named unique *index* (not a table constraint) so that
        # connection._ensure_notice_unit_index can repair a table created
        # without it using the very same name, idempotently.
        Index("uq_notice_deliveries_unit", "key", "host", "session_id", "context_gen", unique=True),
        Index("ix_notice_deliveries_session", "host", "session_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    key: Mapped[str] = mapped_column(String(512), nullable=False)
    host: Mapped[str] = mapped_column(String(16), nullable=False)
    session_id: Mapped[str] = mapped_column(String(256), nullable=False)
    # A database default too, as COLUMNS_TO_ENSURE adds it: code rolled back to
    # before this column inserts rows without it (docs/user-notice-design.md §17.10).
    context_gen: Mapped[str] = mapped_column(String(64), nullable=False, default="", server_default="")
    event: Mapped[str] = mapped_column(String(64), nullable=False)
    channel_reliable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    language: Mapped[str] = mapped_column(String(8), nullable=False, default="en")
    claimed_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)
    emitted_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    refired_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    lost_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)

    def to_pydantic(self) -> NoticeDelivery:
        """Convert to Pydantic model."""
        return NoticeDelivery(
            id=self.id,
            key=self.key,
            host=self.host,  # type: ignore[arg-type]
            session_id=self.session_id,
            context_gen=self.context_gen or "",
            event=self.event,
            channel_reliable=bool(self.channel_reliable),
            language=self.language if self.language in ("zh", "en") else "en",  # type: ignore[arg-type]
            claimed_at=self.claimed_at,
            emitted_at=self.emitted_at,
            confirmed_at=self.confirmed_at,
            refired_at=self.refired_at,
            lost_at=self.lost_at,
        )


class ChannelMessageModel(OriginNodeMixin, Base):
    """Channel messages table — stores cross-team messages with @mention semantics."""

    __tablename__ = "channel_messages"
    __table_args__ = (
        # 未读查询的主索引：先按项目收窄，再按时间与水位比较。
        Index("idx_channel_msgs_project_created", "project_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    channel: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    sender: Mapped[str] = mapped_column(String(100), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    mentions: Mapped[list[str]] = mapped_column(JSON, default=list)
    metadata_json: Mapped[dict[str, Any]] = mapped_column("metadata", JSON, default=dict)
    # 2026-09-08 追加的可空列。既有行保持 NULL（本列出现之前写入的历史消息），
    # 未读判定按项目隔离故只匹配非空值。**已存在的表加列必须同步登记到
    # connection.COLUMNS_TO_ENSURE**，否则老库永远缺这一列（create_all 只建缺失的
    # 整张表，不会给已有表补列）。
    project_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now)

    def to_pydantic(self) -> ChannelMessage:
        """Convert to Pydantic model."""
        return ChannelMessage(
            id=self.id,
            channel=self.channel,
            sender=self.sender,
            content=self.content,
            mentions=self.mentions if isinstance(self.mentions, list) else [],
            metadata=self.metadata_json or {},
            project_id=self.project_id,
            created_at=self.created_at,
        )

    @staticmethod
    def from_pydantic(msg: ChannelMessage) -> ChannelMessageModel:
        """Create an ORM instance from a Pydantic model."""
        return ChannelMessageModel(
            id=msg.id,
            channel=msg.channel,
            sender=msg.sender,
            content=msg.content,
            mentions=msg.mentions,
            metadata_json=msg.metadata,
            project_id=msg.project_id,
            created_at=msg.created_at,
        )


class ChannelReadCursorModel(OriginNodeMixin, Base):
    """信道已读水位表 —— (reader, channel, project_id) → 看到哪一刻。

    两条建表约定，别按常规直觉改：

    1. **整张表由 Base.metadata.create_all 自动建，故意不进 COLUMNS_TO_ENSURE**
       （对照 task_memos 的同款说明）。COLUMNS_TO_ENSURE 治的是"已存在的表少一列"，
       而 _sqlite_migrate 对不存在的表直接跳过——给新表登记条目只是死重量。
       注意同批的 channel_messages.project_id 是相反情形：那是老表加列，必须登记。

    2. **这是本仓第一张复合主键表**（现有 36 张全是单列主键）。是刻意的：水位的自然
       键就是这三元组，加一个代理 id 反而要额外维护唯一约束。评审时别顺手改成
       surrogate id + UniqueConstraint。
    """

    __tablename__ = "channel_read_cursors"

    reader: Mapped[str] = mapped_column(String(100), primary_key=True)
    channel: Mapped[str] = mapped_column(String(100), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    last_read_at: Mapped[datetime] = mapped_column(
        UtcDateTime, default=utc_now, nullable=False
    )

    def to_pydantic(self) -> ChannelReadCursor:
        """Convert to Pydantic model."""
        return ChannelReadCursor(
            reader=self.reader,
            channel=self.channel,
            project_id=self.project_id,
            last_read_at=self.last_read_at,
        )

    @staticmethod
    def from_pydantic(cursor: ChannelReadCursor) -> ChannelReadCursorModel:
        """Create an ORM instance from a Pydantic model."""
        return ChannelReadCursorModel(
            reader=cursor.reader,
            channel=cursor.channel,
            project_id=cursor.project_id,
            last_read_at=cursor.last_read_at,
        )


class ChannelSessionIdentityModel(Base):
    """One main session's channel identity in its project (aiteam.types.ChannelSessionIdentity).

    Names and task responsibilities live in separate tables, all local to this machine
    (aiteam.sync.tables). The legacy task fields are retained for older versions.
    """

    __tablename__ = "channel_session_identities"
    __table_args__ = (
        Index("ix_channel_identities_task", "project_id", "task_id"),
        Index("ix_channel_identities_harness", "project_id", "harness"),
    )

    session_id: Mapped[str] = mapped_column(String(256), primary_key=True)
    harness: Mapped[str] = mapped_column(String(16), nullable=False)
    project_id: Mapped[str] = mapped_column(String(36), nullable=False)
    cwd: Mapped[str] = mapped_column(Text, nullable=False, default="")
    task_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    name_applied_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    task_applied_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    names_told_context: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False, default=utc_now)

    def to_pydantic(
        self, *, base_name: str, declared_name: str | None,
        old_names: tuple[str, ...] = (), task_ids: tuple[str, ...] = (),
    ) -> ChannelSessionIdentity:
        """Convert with the names and active tasks read from their own tables."""
        return ChannelSessionIdentity(
            session_id=self.session_id,
            harness=HarnessId(self.harness),
            project_id=self.project_id,
            cwd=self.cwd or "",
            base_name=base_name,
            declared_name=declared_name,
            old_names=old_names,
            task_ids=task_ids,
            task_id=task_ids[0] if task_ids else None,
            name_applied_at=self.name_applied_at,
            task_applied_at=self.task_applied_at,
            names_told_context=self.names_told_context,
            created_at=self.created_at,
            updated_at=self.updated_at,
        )


_CHANNEL_CURRENT_NAME_KINDS = text("kind IN ('base', 'declared')")
CHANNEL_CURRENT_NAME_INDEX = Index(
    "uq_channel_names_current_session_kind", "session_id", "kind", unique=True,
    sqlite_where=_CHANNEL_CURRENT_NAME_KINDS, postgresql_where=_CHANNEL_CURRENT_NAME_KINDS,
)


class ChannelSessionNameModel(Base):
    """A channel name's sole holder in a project, including names retained for unread mail."""

    __tablename__ = "channel_session_names"
    __table_args__ = (CHANNEL_CURRENT_NAME_INDEX,)

    project_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(String(256), nullable=False)
    kind: Mapped[str] = mapped_column(String(8), nullable=False)  # "base" / "declared" / "old"
    since: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False, default=utc_now)


class ChannelSessionTaskModel(Base):
    """A session's latest declaration about a task, retained when it drops the task."""

    __tablename__ = "channel_session_tasks"
    __table_args__ = (
        Index("ix_channel_session_tasks_project_task", "project_id", "task_id", "active"),
    )

    session_id: Mapped[str] = mapped_column(String(256), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(36), nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False)
    applied_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False)  # "declared" / "upgrade"


class ChannelIdentityDeclarationModel(Base):
    """One observed channel_identity call (aiteam.types.ChannelDeclaration).

    Three uses in one row: the call's arguments, kept from its start for a completion
    that arrives without them; its outcome, the trace of names taken and passed on;
    and whether the outcome was told to the session's model. ``(session_id, call_id)``
    is unique, so a call is settled once however often its completion arrives. Local
    to this machine; never in the events table, which other nodes and older versions read.
    """

    __tablename__ = "channel_identity_declarations"
    __table_args__ = (
        Index("uq_channel_declarations_call", "session_id", "call_id", unique=True),
        Index("ix_channel_declarations_untold", "session_id", "told_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    session_id: Mapped[str] = mapped_column(String(256), nullable=False)
    project_id: Mapped[str] = mapped_column(String(36), nullable=False)
    call_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # Kept as given, up to aiteam.api.channel_identity.MAX_ARGUMENT_CHARS.
    want_name: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    want_task: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    add_tasks: Mapped[list[str] | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    drop_tasks: Mapped[list[str] | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    details: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    want_project: Mapped[str] = mapped_column(String(1024), nullable=False, default="")
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    problem: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    holder: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    from_session_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    superseded: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    started_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    settled_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    told_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False, default=utc_now)

    def to_pydantic(self) -> ChannelDeclaration:
        """Convert to Pydantic model."""
        return ChannelDeclaration(
            id=self.id,
            session_id=self.session_id,
            project_id=self.project_id,
            call_id=self.call_id,
            want_name=self.want_name,
            want_task=self.want_task,
            add_tasks=self.add_tasks,
            drop_tasks=self.drop_tasks,
            details=ChannelDeclarationDetails.model_validate(self.details) if self.details is not None else None,
            want_project=self.want_project or "",
            state=ChannelDeclarationState(self.state),
            reason=ChannelClaimRejection(self.reason) if self.reason else None,
            problem=self.problem or "",
            holder=self.holder or "",
            from_session_id=self.from_session_id,
            superseded=self.superseded or "",
            started_at=self.started_at,
            settled_at=self.settled_at,
            told_at=self.told_at,
            created_at=self.created_at,
        )


class ChannelWakeBindingModel(Base):
    """What a main session did on one channel of a project (aiteam.types.WakeBinding).

    Written by the wake push observation (aiteam.api.wake_push.observer) while the
    session's host has its wake switch on; read by addressing and merging. Local to
    this machine: the sessions and their hook events are this machine's. Created
    whole by ``create_all``.
    """

    __tablename__ = "channel_wake_bindings"
    __table_args__ = (
        Index("ix_channel_wake_bindings_sent", "project_id", "channel", "sent_at"),
        Index("ix_channel_wake_bindings_session", "session_id"),
    )

    project_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    channel: Mapped[str] = mapped_column(String(100), primary_key=True)
    session_id: Mapped[str] = mapped_column(String(256), primary_key=True)
    harness: Mapped[str] = mapped_column(String(16), nullable=False)
    sent_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    read_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    wait_until: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    wait_call_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False, default=utc_now)

    def to_pydantic(self) -> WakeBinding:
        """Convert to Pydantic model."""
        return WakeBinding(
            project_id=self.project_id, channel=self.channel, session_id=self.session_id,
            harness=HarnessId(self.harness), sent_at=self.sent_at, read_at=self.read_at,
            wait_until=self.wait_until, wait_call_id=self.wait_call_id,
        )


class ChannelWakeDeliveryModel(Base):
    """The wake push ledger: one row per mention of a message (aiteam.types.WakeDelivery).

    Used for diagnostics, limits, health and proof of delivery at turn observation.
    ``message_source`` names the
    table ``message_id`` belongs to, so an older reader never takes a peer message's
    id for a channel message. Local to this machine. Created whole by ``create_all``.
    """

    __tablename__ = "channel_wake_deliveries"
    __table_args__ = (
        Index("uq_channel_wake_deliveries_mention", "message_source", "message_id", "mention", unique=True),
        Index("ix_channel_wake_deliveries_target", "target_session_id", "reserved_at"),
        Index("ix_channel_wake_deliveries_written", "target_harness", "transport_at"),
        Index("ix_channel_wake_deliveries_decided", "decided_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    message_id: Mapped[str] = mapped_column(String(64), nullable=False)
    message_source: Mapped[str] = mapped_column(String(16), nullable=False)
    project_id: Mapped[str] = mapped_column(String(36), nullable=False, default="")
    channel: Mapped[str] = mapped_column(String(100), nullable=False)
    mention: Mapped[str] = mapped_column(String(100), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    sender: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    target_harness: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    target_session_id: Mapped[str] = mapped_column(String(256), nullable=False, default="")
    level: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    stage: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    decided_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False, default=utc_now)
    reserved_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    transport_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    target_idle: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    body_sent: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    codex_wake_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    codex_hint_pending: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    codex_route: Mapped[str] = mapped_column(String(16), nullable=False, server_default="")
    merged_into: Mapped[str | None] = mapped_column(String(64), nullable=True)
    sender_session_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    target_window_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    queue_item_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    turn_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    read_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    detail: Mapped[str] = mapped_column(Text, nullable=False, default="")

    def to_pydantic(self) -> WakeDelivery:
        """Convert to Pydantic model."""
        return WakeDelivery(
            id=self.id, message_id=self.message_id, message_source=self.message_source,
            project_id=self.project_id or "", channel=self.channel, mention=self.mention, kind=self.kind or "",
            sender=self.sender or "", target_harness=self.target_harness or "",
            target_session_id=self.target_session_id or "", level=self.level or "", stage=self.stage,
            reason=self.reason or "", decided_at=self.decided_at, reserved_at=self.reserved_at,
            transport_at=self.transport_at, target_idle=self.target_idle, body_sent=self.body_sent,
            codex_wake_id=self.codex_wake_id, queue_item_id=self.queue_item_id,
            codex_hint_pending=self.codex_hint_pending,
            codex_route=self.codex_route, merged_into=self.merged_into,
            sender_session_id=self.sender_session_id, target_window_id=self.target_window_id,
            turn_at=self.turn_at, read_at=self.read_at, detail=self.detail or "",
        )


CODEX_HINT_PENDING_INDEX = Index(
    "ix_channel_wake_deliveries_codex_hint_pending",
    ChannelWakeDeliveryModel.target_session_id,
    ChannelWakeDeliveryModel.project_id,
    sqlite_where=ChannelWakeDeliveryModel.codex_hint_pending.is_(True),
)


class ReportModel(OriginNodeMixin, Base):
    """Reports table — research/analysis reports with project isolation."""

    __tablename__ = "reports"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(36), nullable=True, default="", index=True)
    author: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    topic: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    report_type: Mapped[str] = mapped_column(String(50), nullable=False, default="research")
    date_str: Mapped[str] = mapped_column(String(10), nullable=False, default="")
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    task_id: Mapped[str] = mapped_column(String(36), nullable=True, default="")
    team_id: Mapped[str] = mapped_column(String(36), nullable=True, default="")
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now)

    def to_pydantic(self) -> Report:
        """Convert to Pydantic model."""
        return Report(
            id=self.id,
            project_id=self.project_id or "",
            author=self.author or "",
            topic=self.topic or "",
            report_type=self.report_type or "research",
            date=self.date_str or "",
            content=self.content or "",
            task_id=self.task_id or "",
            team_id=self.team_id or "",
            created_at=self.created_at,
        )

    @staticmethod
    def from_pydantic(report: Report) -> ReportModel:
        """Create an ORM instance from a Pydantic model."""
        return ReportModel(
            id=report.id,
            project_id=report.project_id,
            author=report.author,
            topic=report.topic,
            report_type=report.report_type,
            date_str=report.date,
            content=report.content,
            task_id=report.task_id,
            team_id=report.team_id,
            created_at=report.created_at,
        )


class PipelineStageHistoryModel(Base):
    """Append-only stage transition log. Agent 不应有 UPDATE/DELETE 权限。"""

    __tablename__ = "pipeline_stage_history"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    task_id: Mapped[str] = mapped_column(String, index=True, nullable=False)
    from_stage: Mapped[str | None] = mapped_column(String, nullable=True)
    to_stage: Mapped[str] = mapped_column(String, nullable=False)
    transitioned_at: Mapped[datetime] = mapped_column(
        UtcDateTime, default=utc_now
    )
    triggered_by: Mapped[str] = mapped_column(String, default="manual")
    reason: Mapped[str] = mapped_column(Text, default="")

    def to_pydantic(self) -> StageTransition:
        """Convert to Pydantic model."""
        return StageTransition(
            id=self.id,
            task_id=self.task_id,
            from_stage=self.from_stage,
            to_stage=self.to_stage,
            transitioned_at=self.transitioned_at,
            triggered_by=self.triggered_by,  # type: ignore[arg-type]
            reason=self.reason or "",
        )

    @classmethod
    def from_pydantic(cls, p: StageTransition) -> PipelineStageHistoryModel:
        """Create an ORM instance from a Pydantic model."""
        return cls(
            id=p.id,
            task_id=p.task_id,
            from_stage=p.from_stage,
            to_stage=p.to_stage,
            transitioned_at=p.transitioned_at,
            triggered_by=p.triggered_by,
            reason=p.reason,
        )


class EcosystemRepoProfileModel(OriginNodeMixin, Base):
    """Claude 生态仓档案 — 支持广索引检索 + 周期更新。

    项目隔离：每个 project_id 拥有独立的仓快照（同一仓在不同项目下是不同行）。
    历史数据 project_id=NULL 视为"全局/未归属"，迁移时 backfill 至默认项目。
    """

    __tablename__ = "ecosystem_repo_profiles"
    __table_args__ = (
        UniqueConstraint(
            "project_id",
            "repo_full_name",
            name="uq_ecosystem_profiles_project_repo",
        ),
        # K1 perf indexes — composite covers (project filter + sort) hot paths.
        Index(
            "ix_ecosystem_profiles_project_stars",
            "project_id",
            "stars",
        ),
        Index(
            "ix_ecosystem_profiles_project_category_stars",
            "project_id",
            "relevance_category",
            "stars",
        ),
        Index(
            "ix_ecosystem_profiles_project_lang_stars",
            "project_id",
            "language",
            "stars",
        ),
        Index(
            "ix_ecosystem_profiles_project_pushed",
            "project_id",
            "pushed_at",
        ),
        Index(
            "ix_ecosystem_profiles_project_archived_stars",
            "project_id",
            "is_archived",
            "stars",
        ),
        # v1.5.0-A perf — active set hot path (filter is_active + is_deleted/private)
        Index(
            "ix_ecosystem_profiles_project_active_stars",
            "project_id",
            "is_active",
            "stars",
        ),
        Index(
            "ix_ecosystem_profiles_project_deleted_private",
            "project_id",
            "is_deleted",
            "is_private_now",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    project_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True, index=True
    )
    repo_full_name: Mapped[str] = mapped_column(String(200), index=True)
    name: Mapped[str] = mapped_column(String(200))
    owner: Mapped[str] = mapped_column(String(100), index=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    stars: Mapped[int] = mapped_column(Integer, index=True)
    language: Mapped[str | None] = mapped_column(String(50), nullable=True)
    topics: Mapped[str | None] = mapped_column(Text, nullable=True)  # JSON-serialized list
    homepage: Mapped[str | None] = mapped_column(String(500), nullable=True)
    last_commit_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    needs_deep_review: Mapped[bool] = mapped_column(Boolean, default=False)
    relevance_category: Mapped[str | None] = mapped_column(String(50), nullable=True)
    relevance_score: Mapped[int] = mapped_column(Integer, default=0)
    one_line_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_scanned_at: Mapped[datetime] = mapped_column(
        UtcDateTime, default=utc_now
    )
    first_seen_at: Mapped[datetime] = mapped_column(
        UtcDateTime, default=utc_now
    )
    # Stage B 扩展字段
    pushed_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    is_archived: Mapped[bool] = mapped_column(Boolean, default=False)
    scan_run_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    description_excerpt: Mapped[str] = mapped_column(Text, default="")
    # v1.5.0-A 扩展字段：浅扫 + 失败追踪 + 活跃集
    shallow_summary: Mapped[str] = mapped_column(Text, default="")
    last_shallow_refreshed_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    is_deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    is_private_now: Mapped[bool] = mapped_column(Boolean, default=False)
    last_fetch_error: Mapped[str] = mapped_column(Text, default="")
    fetch_failure_count: Mapped[int] = mapped_column(Integer, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    active_rank: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # v1.6.0-P0 fields (also in COLUMNS_TO_ENSURE for existing file-based DBs)
    canonical_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    source_kind: Mapped[str] = mapped_column(String(20), default="github")
    last_active_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    last_status_change_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    # v1.6.0-P0.4 NormalizedSignal fields
    popularity_percentile: Mapped[float | None] = mapped_column(Float, nullable=True)
    activity_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    # v1.6.0-P1.A manual status
    manual_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    manual_status_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    manual_status_set_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    manual_status_set_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # v1.6.0-P1.C-1: JSON-serialized list of query strings
    discovered_via_queries: Mapped[str | None] = mapped_column(Text, nullable=True)
    # v1.6.1 multi-source: JSON list [{kind,id,stars/likes,url,last_seen_at}, ...]
    sources: Mapped[str | None] = mapped_column(Text, nullable=True)
    # v1.6.1 primary_source: decides canonical_id + UI primary link ("github"/"hf_space"/"gitlab")
    primary_source: Mapped[str] = mapped_column(String(20), default="github")

    def to_pydantic(self) -> EcosystemRepoProfile:
        """Convert to Pydantic model."""
        import json

        topics_list: list[str] = []
        if self.topics:
            try:
                topics_list = json.loads(self.topics)
            except Exception:
                topics_list = []

        discovered_via_queries_list: list[str] = []
        if self.discovered_via_queries:
            try:
                discovered_via_queries_list = json.loads(self.discovered_via_queries)
            except Exception:
                discovered_via_queries_list = []

        sources_list: list[dict] = []
        if self.sources:
            try:
                sources_list = json.loads(self.sources)
            except Exception:
                sources_list = []

        return EcosystemRepoProfile(
            id=self.id,
            project_id=self.project_id,
            repo_full_name=self.repo_full_name,
            name=self.name,
            owner=self.owner,
            description=self.description,
            stars=self.stars,
            language=self.language,
            topics=topics_list,
            homepage=self.homepage,
            last_commit_at=self.last_commit_at,
            needs_deep_review=self.needs_deep_review,
            relevance_category=self.relevance_category,
            relevance_score=self.relevance_score,
            one_line_summary=self.one_line_summary,
            last_scanned_at=self.last_scanned_at,
            first_seen_at=self.first_seen_at,
            pushed_at=self.pushed_at,
            is_archived=bool(self.is_archived) if self.is_archived is not None else False,
            scan_run_id=self.scan_run_id,
            description_excerpt=self.description_excerpt or "",
            shallow_summary=self.shallow_summary or "",
            last_shallow_refreshed_at=self.last_shallow_refreshed_at,
            is_deleted=bool(self.is_deleted) if self.is_deleted is not None else False,
            is_private_now=bool(self.is_private_now) if self.is_private_now is not None else False,
            last_fetch_error=self.last_fetch_error or "",
            fetch_failure_count=self.fetch_failure_count or 0,
            is_active=bool(self.is_active) if self.is_active is not None else True,
            active_rank=self.active_rank,
            canonical_id=self.canonical_id,
            source_kind=self.source_kind or "github",
            last_active_status=self.last_active_status,
            last_status_change_at=self.last_status_change_at,
            popularity_percentile=self.popularity_percentile,
            activity_score=self.activity_score,
            manual_status=self.manual_status,
            manual_status_reason=self.manual_status_reason,
            manual_status_set_at=self.manual_status_set_at,
            manual_status_set_by=self.manual_status_set_by,
            discovered_via_queries=discovered_via_queries_list,
            sources=sources_list,
            primary_source=self.primary_source or "github",
        )

    @classmethod
    def from_pydantic(cls, p: EcosystemRepoProfile) -> EcosystemRepoProfileModel:
        """Create an ORM instance from a Pydantic model."""
        from aiteam.surrogates import json_dumps

        return cls(
            id=p.id,
            project_id=p.project_id,
            repo_full_name=p.repo_full_name,
            name=p.name,
            owner=p.owner,
            description=p.description,
            stars=p.stars,
            language=p.language,
            topics=json_dumps(p.topics) if p.topics else None,
            homepage=p.homepage,
            last_commit_at=p.last_commit_at,
            needs_deep_review=p.needs_deep_review,
            relevance_category=p.relevance_category,
            relevance_score=p.relevance_score,
            one_line_summary=p.one_line_summary,
            last_scanned_at=p.last_scanned_at,
            first_seen_at=p.first_seen_at,
            pushed_at=p.pushed_at,
            is_archived=p.is_archived,
            scan_run_id=p.scan_run_id,
            description_excerpt=p.description_excerpt or "",
            shallow_summary=p.shallow_summary or "",
            last_shallow_refreshed_at=p.last_shallow_refreshed_at,
            is_deleted=p.is_deleted,
            is_private_now=p.is_private_now,
            last_fetch_error=p.last_fetch_error or "",
            fetch_failure_count=p.fetch_failure_count or 0,
            is_active=p.is_active,
            active_rank=p.active_rank,
            canonical_id=p.canonical_id,
            source_kind=p.source_kind or "github",
            last_active_status=p.last_active_status,
            last_status_change_at=p.last_status_change_at,
            popularity_percentile=p.popularity_percentile,
            activity_score=p.activity_score,
            manual_status=p.manual_status,
            manual_status_reason=p.manual_status_reason,
            manual_status_set_at=p.manual_status_set_at,
            manual_status_set_by=p.manual_status_set_by,
            discovered_via_queries=json_dumps(p.discovered_via_queries) if p.discovered_via_queries else None,
            sources=json_dumps(p.sources) if p.sources else None,
            primary_source=p.primary_source or "github",
        )


# ============================================================
# Ecosystem Stage B — 5 个扩展表
# ============================================================


class EcosystemDeepReviewModel(OriginNodeMixin, Base):
    """生态仓深扫报告 ORM 模型。

    项目隔离：每个 project_id 拥有独立的深扫报告。
    历史数据 project_id=NULL，迁移时 backfill 至默认项目。
    """

    __tablename__ = "ecosystem_deep_reviews"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    project_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True, index=True
    )
    repo_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(20), default="queued", index=True)
    agent_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    summary_md: Mapped[str] = mapped_column(Text, default="")
    architecture_md: Mapped[str] = mapped_column(Text, default="")
    demo_result: Mapped[str | None] = mapped_column(String(20), nullable=True)
    demo_log_excerpt: Mapped[str] = mapped_column(Text, default="")
    risks_md: Mapped[str] = mapped_column(Text, default="")
    learnings_md: Mapped[str] = mapped_column(Text, default="")
    integration_recommendation: Mapped[str | None] = mapped_column(String(20), nullable=True)
    report_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    dispatch_prompt: Mapped[str] = mapped_column(Text, default="")
    started_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    duration_seconds: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[datetime] = mapped_column(
        UtcDateTime, default=utc_now
    )
    # v1.5.0-A 扩展字段：渐进式漏斗 stage + 关联会议/集成任务
    stage_status: Mapped[str] = mapped_column(String(30), default="queued", index=True)
    integration_md: Mapped[str] = mapped_column(Text, default="")
    shallow_completed_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    architecture_completed_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    debated_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    stage3_completed_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    debate_meeting_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    integration_task_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    # v1.5.3: worker pool claim 字段
    claimed_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    quality_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    quality_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    reviewed_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    # v1.7.0: 关联浅扫批次
    batch_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)

    def to_pydantic(self) -> EcosystemDeepReview:
        """Convert to Pydantic model."""
        return EcosystemDeepReview(
            id=self.id,
            project_id=self.project_id,
            repo_id=self.repo_id,
            status=EcosystemDeepReviewStatus(self.status),
            agent_id=self.agent_id,
            summary_md=self.summary_md or "",
            architecture_md=self.architecture_md or "",
            demo_result=DemoResult(self.demo_result) if self.demo_result else None,
            demo_log_excerpt=self.demo_log_excerpt or "",
            risks_md=self.risks_md or "",
            learnings_md=self.learnings_md or "",
            integration_recommendation=(
                IntegrationRecommendation(self.integration_recommendation)
                if self.integration_recommendation
                else None
            ),
            report_id=self.report_id,
            dispatch_prompt=self.dispatch_prompt or "",
            started_at=self.started_at,
            completed_at=self.completed_at,
            duration_seconds=self.duration_seconds or 0.0,
            created_at=self.created_at,
            stage_status=EcosystemStageStatus(self.stage_status) if self.stage_status else EcosystemStageStatus.QUEUED,
            integration_md=self.integration_md or "",
            shallow_completed_at=self.shallow_completed_at,
            architecture_completed_at=self.architecture_completed_at,
            debated_at=self.debated_at,
            stage3_completed_at=self.stage3_completed_at,
            debate_meeting_id=self.debate_meeting_id,
            integration_task_id=self.integration_task_id,
            claimed_by=self.claimed_by,
            claimed_at=self.claimed_at,
            quality_score=self.quality_score,
            quality_notes=self.quality_notes,
            reviewed_by=self.reviewed_by,
            reviewed_at=self.reviewed_at,
            batch_id=getattr(self, "batch_id", None),
        )

    @classmethod
    def from_pydantic(cls, p: EcosystemDeepReview) -> EcosystemDeepReviewModel:
        """Create an ORM instance from a Pydantic model."""
        return cls(
            id=p.id,
            project_id=p.project_id,
            repo_id=p.repo_id,
            status=p.status.value,
            agent_id=p.agent_id,
            summary_md=p.summary_md,
            architecture_md=p.architecture_md,
            demo_result=p.demo_result.value if p.demo_result else None,
            demo_log_excerpt=p.demo_log_excerpt,
            risks_md=p.risks_md,
            learnings_md=p.learnings_md,
            integration_recommendation=(
                p.integration_recommendation.value if p.integration_recommendation else None
            ),
            report_id=p.report_id,
            dispatch_prompt=p.dispatch_prompt,
            started_at=p.started_at,
            completed_at=p.completed_at,
            duration_seconds=p.duration_seconds,
            created_at=p.created_at,
            stage_status=p.stage_status.value if hasattr(p.stage_status, "value") else str(p.stage_status or "queued"),
            integration_md=p.integration_md or "",
            shallow_completed_at=p.shallow_completed_at,
            architecture_completed_at=p.architecture_completed_at,
            debated_at=p.debated_at,
            stage3_completed_at=p.stage3_completed_at,
            debate_meeting_id=p.debate_meeting_id,
            integration_task_id=p.integration_task_id,
            claimed_by=p.claimed_by,
            claimed_at=p.claimed_at,
            quality_score=p.quality_score,
            quality_notes=p.quality_notes,
            reviewed_by=p.reviewed_by,
            reviewed_at=p.reviewed_at,
            batch_id=p.batch_id,
        )


class EcosystemTagModel(OriginNodeMixin, Base):
    """能力标签字典 ORM 模型。"""

    __tablename__ = "ecosystem_tags"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True, nullable=False, index=True)
    aliases: Mapped[list[str]] = mapped_column(JSON, default=list)
    category: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    description: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(
        UtcDateTime, default=utc_now
    )

    def to_pydantic(self) -> EcosystemTag:
        """Convert to Pydantic model."""
        return EcosystemTag(
            id=self.id,
            name=self.name,
            aliases=self.aliases if isinstance(self.aliases, list) else [],
            category=EcosystemTagCategory(self.category),
            description=self.description or "",
            created_at=self.created_at,
        )

    @classmethod
    def from_pydantic(cls, p: EcosystemTag) -> EcosystemTagModel:
        """Create an ORM instance from a Pydantic model."""
        return cls(
            id=p.id,
            name=p.name,
            aliases=p.aliases,
            category=p.category.value,
            description=p.description,
            created_at=p.created_at,
        )


class EcosystemRepoTagModel(OriginNodeMixin, Base):
    """仓-标签多对多关联 ORM 模型。

    项目隔离：每个 project_id 内部 (repo_id, tag_id) 唯一；不同项目可独立持有同一关联。
    实践中 repo 已经是 per-project，因此 (repo_id, tag_id) 全表唯一也成立。
    """

    __tablename__ = "ecosystem_repo_tags"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    project_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True, index=True
    )
    repo_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    tag_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    confidence: Mapped[float] = mapped_column(Float, default=1.0)
    source: Mapped[str] = mapped_column(String(20), default="manual")
    agent_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UtcDateTime, default=utc_now
    )

    __table_args__ = (
        UniqueConstraint("repo_id", "tag_id", name="uq_ecosystem_repo_tags_repo_tag"),
    )

    def to_pydantic(self) -> EcosystemRepoTag:
        """Convert to Pydantic model."""
        return EcosystemRepoTag(
            id=self.id,
            project_id=self.project_id,
            repo_id=self.repo_id,
            tag_id=self.tag_id,
            confidence=self.confidence if self.confidence is not None else 1.0,
            source=EcosystemTagSource(self.source),
            agent_id=self.agent_id,
            created_at=self.created_at,
        )

    @classmethod
    def from_pydantic(cls, p: EcosystemRepoTag) -> EcosystemRepoTagModel:
        """Create an ORM instance from a Pydantic model."""
        return cls(
            id=p.id,
            project_id=p.project_id,
            repo_id=p.repo_id,
            tag_id=p.tag_id,
            confidence=p.confidence,
            source=p.source.value,
            agent_id=p.agent_id,
            created_at=p.created_at,
        )


class EcosystemRelationModel(OriginNodeMixin, Base):
    """仓与仓的关联关系 ORM 模型。

    项目隔离：仓与仓的关系是项目内部的研究产出，不跨项目共享。
    历史数据 project_id=NULL，迁移时 backfill 至默认项目。
    """

    __tablename__ = "ecosystem_relations"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    project_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True, index=True
    )
    from_repo_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    to_repo_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    relation_type: Mapped[str] = mapped_column(String(20), nullable=False)
    evidence: Mapped[str] = mapped_column(Text, default="")
    confidence: Mapped[float] = mapped_column(Float, default=1.0)
    agent_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UtcDateTime, default=utc_now
    )

    def to_pydantic(self) -> EcosystemRelation:
        """Convert to Pydantic model."""
        return EcosystemRelation(
            id=self.id,
            project_id=self.project_id,
            from_repo_id=self.from_repo_id,
            to_repo_id=self.to_repo_id,
            relation_type=EcosystemRelationType(self.relation_type),
            evidence=self.evidence or "",
            confidence=self.confidence if self.confidence is not None else 1.0,
            agent_id=self.agent_id,
            created_at=self.created_at,
        )

    @classmethod
    def from_pydantic(cls, p: EcosystemRelation) -> EcosystemRelationModel:
        """Create an ORM instance from a Pydantic model."""
        return cls(
            id=p.id,
            project_id=p.project_id,
            from_repo_id=p.from_repo_id,
            to_repo_id=p.to_repo_id,
            relation_type=p.relation_type.value,
            evidence=p.evidence,
            confidence=p.confidence,
            agent_id=p.agent_id,
            created_at=p.created_at,
        )


class EcosystemScanRunModel(OriginNodeMixin, Base):
    """扫描批次记录 ORM 模型。

    项目隔离：每个 project_id 拥有独立的扫描历史。
    历史数据 project_id=NULL，迁移时 backfill 至默认项目。
    """

    __tablename__ = "ecosystem_scan_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    project_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True, index=True
    )
    strategy: Mapped[str] = mapped_column(String(20), nullable=False, default="incremental")
    started_at: Mapped[datetime] = mapped_column(
        UtcDateTime, default=utc_now
    )
    completed_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    duration_seconds: Mapped[float] = mapped_column(Float, default=0.0)
    repos_added: Mapped[int] = mapped_column(Integer, default=0)
    repos_updated: Mapped[int] = mapped_column(Integer, default=0)
    repos_skipped: Mapped[int] = mapped_column(Integer, default=0)
    # v1.6.1 Phase 2: repos with actual metadata changes (topics/stars/desc/lang)
    metadata_changed_count: Mapped[int] = mapped_column(Integer, default=0)
    errors: Mapped[list[str]] = mapped_column(JSON, default=list)
    notes: Mapped[str] = mapped_column(Text, default="")
    triggered_by: Mapped[str] = mapped_column(String(20), default="manual")
    agent_id: Mapped[str | None] = mapped_column(String(36), nullable=True)

    def to_pydantic(self) -> EcosystemScanRun:
        """Convert to Pydantic model."""
        return EcosystemScanRun(
            id=self.id,
            project_id=self.project_id,
            strategy=EcosystemScanStrategy(self.strategy),
            started_at=self.started_at,
            completed_at=self.completed_at,
            duration_seconds=self.duration_seconds or 0.0,
            repos_added=self.repos_added or 0,
            repos_updated=self.repos_updated or 0,
            repos_skipped=self.repos_skipped or 0,
            metadata_changed_count=self.metadata_changed_count or 0,
            errors=self.errors if isinstance(self.errors, list) else [],
            notes=self.notes or "",
            triggered_by=self.triggered_by or "manual",
            agent_id=self.agent_id,
        )

    @classmethod
    def from_pydantic(cls, p: EcosystemScanRun) -> EcosystemScanRunModel:
        """Create an ORM instance from a Pydantic model."""
        return cls(
            id=p.id,
            project_id=p.project_id,
            strategy=p.strategy.value,
            started_at=p.started_at,
            completed_at=p.completed_at,
            duration_seconds=p.duration_seconds,
            repos_added=p.repos_added,
            repos_updated=p.repos_updated,
            repos_skipped=p.repos_skipped,
            metadata_changed_count=p.metadata_changed_count,
            errors=p.errors,
            notes=p.notes,
            triggered_by=p.triggered_by,
            agent_id=p.agent_id,
        )


# ============================================================
# v1.5.0-A 新建表：状态快照 + 项目 ecosystem 配置
# ============================================================


class EcosystemRepoStatusSnapshotModel(OriginNodeMixin, Base):
    """每次 scan 的仓状态快照 ORM 模型 (append-only，永不清理)。

    项目隔离：每条快照属于发起 scan 的项目；同一仓在不同项目下有独立快照流。
    用于历史时间线展示 (stars 涨跌、活跃集进出、archived 切换)。
    """

    __tablename__ = "ecosystem_repo_status_snapshots"
    __table_args__ = (
        Index(
            "ix_eco_status_snap_repo_time",
            "repo_id",
            "snapshot_at",
        ),
        Index(
            "ix_eco_status_snap_scan_run",
            "scan_run_id",
        ),
        Index(
            "ix_eco_status_snap_project_repo",
            "project_id",
            "repo_id",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    project_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    repo_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    scan_run_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    snapshot_at: Mapped[datetime] = mapped_column(
        UtcDateTime, default=utc_now
    )
    stars: Mapped[int] = mapped_column(Integer, default=0)
    pushed_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    is_archived: Mapped[bool] = mapped_column(Boolean, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    summary_at_time: Mapped[str] = mapped_column(Text, default="")

    def to_pydantic(self) -> EcosystemRepoStatusSnapshot:
        """Convert to Pydantic model."""
        return EcosystemRepoStatusSnapshot(
            id=self.id,
            project_id=self.project_id,
            repo_id=self.repo_id,
            scan_run_id=self.scan_run_id,
            snapshot_at=self.snapshot_at,
            stars=self.stars or 0,
            pushed_at=self.pushed_at,
            is_archived=bool(self.is_archived) if self.is_archived is not None else False,
            is_active=bool(self.is_active) if self.is_active is not None else True,
            summary_at_time=self.summary_at_time or "",
        )

    @classmethod
    def from_pydantic(cls, p: EcosystemRepoStatusSnapshot) -> EcosystemRepoStatusSnapshotModel:
        """Create an ORM instance from a Pydantic model."""
        return cls(
            id=p.id,
            project_id=p.project_id,
            repo_id=p.repo_id,
            scan_run_id=p.scan_run_id,
            snapshot_at=p.snapshot_at,
            stars=p.stars,
            pushed_at=p.pushed_at,
            is_archived=p.is_archived,
            is_active=p.is_active,
            summary_at_time=p.summary_at_time or "",
        )


class EcosystemProjectSettingsModel(OriginNodeMixin, Base):
    """每个项目的 ecosystem 配置 ORM 模型。

    project_id 主键 = 一项目一行。包含活跃集阈值、刷新间隔、关注白名单、并发参数。
    """

    __tablename__ = "ecosystem_project_settings"

    project_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    min_stars: Mapped[int] = mapped_column(Integer, default=1000)
    top_n: Mapped[int] = mapped_column(Integer, default=200)
    refresh_interval_days: Mapped[int] = mapped_column(Integer, default=7)
    auto_shallow_on_archive: Mapped[bool] = mapped_column(Boolean, default=True)
    focus_topics: Mapped[list[str]] = mapped_column(JSON, default=list)
    focus_languages: Mapped[list[str]] = mapped_column(JSON, default=list)
    shallow_concurrency: Mapped[int] = mapped_column(Integer, default=5)
    deep_concurrency: Mapped[int] = mapped_column(Integer, default=3)
    # v1.6.1 Phase 2: migrated from scan_profile.alert_thresholds.max_new_per_scan
    alert_max_new_per_scan: Mapped[int] = mapped_column(Integer, default=50)
    created_at: Mapped[datetime] = mapped_column(
        UtcDateTime, default=utc_now
    )
    updated_at: Mapped[datetime] = mapped_column(
        UtcDateTime, default=utc_now
    )

    def to_pydantic(self) -> EcosystemProjectSettings:
        """Convert to Pydantic model."""
        return EcosystemProjectSettings(
            project_id=self.project_id,
            min_stars=self.min_stars if self.min_stars is not None else 1000,
            top_n=self.top_n if self.top_n is not None else 200,
            refresh_interval_days=self.refresh_interval_days if self.refresh_interval_days is not None else 7,
            auto_shallow_on_archive=bool(self.auto_shallow_on_archive)
            if self.auto_shallow_on_archive is not None
            else True,
            focus_topics=self.focus_topics if isinstance(self.focus_topics, list) else [],
            focus_languages=self.focus_languages if isinstance(self.focus_languages, list) else [],
            shallow_concurrency=self.shallow_concurrency if self.shallow_concurrency is not None else 5,
            deep_concurrency=self.deep_concurrency if self.deep_concurrency is not None else 3,
            alert_max_new_per_scan=self.alert_max_new_per_scan if self.alert_max_new_per_scan is not None else 50,
            created_at=self.created_at,
            updated_at=self.updated_at,
        )

    @classmethod
    def from_pydantic(cls, p: EcosystemProjectSettings) -> EcosystemProjectSettingsModel:
        """Create an ORM instance from a Pydantic model."""
        return cls(
            project_id=p.project_id,
            min_stars=p.min_stars,
            top_n=p.top_n,
            refresh_interval_days=p.refresh_interval_days,
            auto_shallow_on_archive=p.auto_shallow_on_archive,
            focus_topics=p.focus_topics,
            focus_languages=p.focus_languages,
            shallow_concurrency=p.shallow_concurrency,
            deep_concurrency=p.deep_concurrency,
            alert_max_new_per_scan=p.alert_max_new_per_scan,
            created_at=p.created_at,
            updated_at=p.updated_at,
        )


# ============================================================
# v1.6.0 P0: Multi-source data source + scan profile tables
# ============================================================


class EcosystemDataSourceModel(OriginNodeMixin, Base):
    """Data source configurations — one project can have multiple sources.

    @deprecated v1.6.1 — multi-source expansion denied (GitHub-only confirmed by user).
    Table retained to avoid data loss. Code no longer writes to this table.
    Use EcosystemProjectSettings for configuration.
    """

    __tablename__ = "ecosystem_data_sources"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    config_json: Mapped[dict] = mapped_column(JSON, default=dict)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(
        UtcDateTime, default=utc_now
    )
    updated_at: Mapped[datetime] = mapped_column(
        UtcDateTime, default=utc_now
    )

    def to_pydantic(self) -> DataSource:
        return DataSource(
            id=self.id,
            project_id=self.project_id,
            kind=DataSourceKind(self.kind),
            name=self.name,
            config=self.config_json or {},
            enabled=self.enabled,
            version=self.version or 1,
            created_at=self.created_at,
            updated_at=self.updated_at,
        )

    @classmethod
    def from_pydantic(cls, ds: DataSource) -> EcosystemDataSourceModel:
        return cls(
            id=ds.id,
            project_id=ds.project_id,
            kind=ds.kind.value,
            name=ds.name,
            config_json=ds.config,
            enabled=ds.enabled,
            version=ds.version,
            created_at=ds.created_at,
            updated_at=ds.updated_at,
        )


class EcosystemScanProfileModel(OriginNodeMixin, Base):
    """Scan profile — versioned config for active/inactive/archive thresholds.

    Each project has at most one is_active=True row; older versions are kept for history.

    @deprecated v1.6.1 — alert_thresholds.max_new_per_scan migrated to
    EcosystemProjectSettings.alert_max_new_per_scan. Table retained to avoid data loss.
    MCP tools ecosystem_scan_profile_update and ecosystem_data_source_create now return
    deprecated stubs. Code reads this table only for backward-compat fallback in index_update.
    """

    __tablename__ = "ecosystem_scan_profiles"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    profile_json: Mapped[dict] = mapped_column(JSON, default=dict)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(
        UtcDateTime, default=utc_now
    )

    def to_pydantic(self) -> ScanProfile:
        return ScanProfile(
            id=self.id,
            project_id=self.project_id,
            version=self.version or 1,
            profile=self.profile_json or {},
            is_active=self.is_active,
            created_at=self.created_at,
        )

    @classmethod
    def from_pydantic(cls, sp: ScanProfile) -> EcosystemScanProfileModel:
        return cls(
            id=sp.id,
            project_id=sp.project_id,
            version=sp.version,
            profile_json=sp.profile,
            is_active=sp.is_active,
            created_at=sp.created_at,
        )


# ============================================================
# v1.6.0 P0.4: Index diff + status change tables
# ============================================================


class EcosystemIndexDiffModel(OriginNodeMixin, Base):
    """Stores the diff output of each index_update run."""

    __tablename__ = "ecosystem_index_diffs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    scan_run_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    project_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    diff_type: Mapped[str] = mapped_column(String(20), default="incremental")
    new_count: Mapped[int] = mapped_column(Integer, default=0)
    reactivated_count: Mapped[int] = mapped_column(Integer, default=0)
    deactivated_count: Mapped[int] = mapped_column(Integer, default=0)
    stale_count: Mapped[int] = mapped_column(Integer, default=0)
    archived_count: Mapped[int] = mapped_column(Integer, default=0)  # deprecated: use github_archived_changed_count
    # v1.6.0-P1 hotfix: new semantically-correct columns
    github_archived_changed_count: Mapped[int] = mapped_column(Integer, default=0)
    removed_from_query_count: Mapped[int] = mapped_column(Integer, default=0)
    details_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    markdown_summary: Mapped[str] = mapped_column(Text, default="")
    alerted: Mapped[bool] = mapped_column(Boolean, default=False)
    generated_at: Mapped[datetime] = mapped_column(
        UtcDateTime,
        default=utc_now,
    )

    def to_pydantic(self) -> EcosystemIndexDiff:
        import json

        details = {}
        if self.details_json:
            try:
                details = json.loads(self.details_json)
            except Exception:
                pass
        # Read new columns; fall back to old archived_count for rows written before P1 hotfix
        github_archived = getattr(self, "github_archived_changed_count", None) or self.archived_count
        removed_from_query = getattr(self, "removed_from_query_count", None) or 0
        return EcosystemIndexDiff(
            id=self.id,
            scan_run_id=self.scan_run_id,
            project_id=self.project_id,
            diff_type=self.diff_type,
            new_count=self.new_count,
            reactivated_count=self.reactivated_count,
            deactivated_count=self.deactivated_count,
            stale_count=self.stale_count,
            archived_count=self.archived_count,
            github_archived_changed_count=github_archived,
            removed_from_query_count=removed_from_query,
            details_json=details,
            markdown_summary=self.markdown_summary or "",
            alerted=self.alerted or False,
            generated_at=self.generated_at or utc_now(),
        )

    @classmethod
    def from_pydantic(cls, diff: EcosystemIndexDiff) -> EcosystemIndexDiffModel:
        from aiteam.surrogates import json_dumps

        return cls(
            id=diff.id,
            scan_run_id=diff.scan_run_id,
            project_id=diff.project_id,
            diff_type=diff.diff_type,
            new_count=diff.new_count,
            reactivated_count=diff.reactivated_count,
            deactivated_count=diff.deactivated_count,
            stale_count=diff.stale_count,
            archived_count=0,  # deprecated: always write 0 going forward
            github_archived_changed_count=diff.github_archived_changed_count,
            removed_from_query_count=diff.removed_from_query_count,
            details_json=json_dumps(diff.details_json),
            markdown_summary=diff.markdown_summary,
            alerted=diff.alerted,
            generated_at=diff.generated_at,
        )


class EcosystemStatusChangeModel(OriginNodeMixin, Base):
    """Tracks repo status transitions triggered by index_update runs."""

    __tablename__ = "ecosystem_status_changes"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    repo_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    project_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    from_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    to_status: Mapped[str] = mapped_column(String(20), nullable=False)
    scan_run_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    reason: Mapped[str] = mapped_column(Text, default="")
    triggered_at: Mapped[datetime] = mapped_column(
        UtcDateTime,
        default=utc_now,
    )

    def to_pydantic(self) -> EcosystemStatusChange:
        return EcosystemStatusChange(
            id=self.id,
            repo_id=self.repo_id,
            project_id=self.project_id,
            from_status=self.from_status,
            to_status=self.to_status,
            scan_run_id=self.scan_run_id,
            reason=self.reason or "",
            triggered_at=self.triggered_at or utc_now(),
        )

    @classmethod
    def from_pydantic(cls, sc: EcosystemStatusChange) -> EcosystemStatusChangeModel:
        return cls(
            id=sc.id,
            repo_id=sc.repo_id,
            project_id=sc.project_id,
            from_status=sc.from_status,
            to_status=sc.to_status,
            scan_run_id=sc.scan_run_id,
            reason=sc.reason,
            triggered_at=sc.triggered_at,
        )


class EcosystemRepoEventModel(OriginNodeMixin, Base):
    """Full event log for every operation on an ecosystem repo (v1.6.0 event sourcing)."""

    __tablename__ = "ecosystem_repo_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    repo_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    project_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    event_type: Mapped[str] = mapped_column(String(30), nullable=False)
    payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    source: Mapped[str] = mapped_column(String(20), default="scanner")
    scan_run_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    from_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    to_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    triggered_at: Mapped[datetime] = mapped_column(
        UtcDateTime,
        default=utc_now,
        index=True,
    )

    def to_pydantic(self) -> EcosystemRepoEvent:
        import json

        payload: dict[str, Any] = {}
        if self.payload_json:
            try:
                payload = json.loads(self.payload_json)
            except Exception:
                pass
        return EcosystemRepoEvent(
            id=self.id,
            repo_id=self.repo_id,
            project_id=self.project_id,
            event_type=self.event_type,
            payload_json=payload,
            source=self.source or "scanner",
            scan_run_id=self.scan_run_id,
            from_status=self.from_status,
            to_status=self.to_status,
            reason=self.reason,
            triggered_at=self.triggered_at or utc_now(),
        )

    @classmethod
    def from_pydantic(cls, ev: EcosystemRepoEvent) -> EcosystemRepoEventModel:
        from aiteam.surrogates import json_dumps

        return cls(
            id=ev.id,
            repo_id=ev.repo_id,
            project_id=ev.project_id,
            event_type=ev.event_type,
            payload_json=json_dumps(ev.payload_json) if ev.payload_json else None,
            source=ev.source,
            scan_run_id=ev.scan_run_id,
            from_status=ev.from_status,
            to_status=ev.to_status,
            reason=ev.reason,
            triggered_at=ev.triggered_at,
        )


# ============================================================
# v1.7.0: Shallow batch management table
# ============================================================


class EcosystemShallowBatchModel(OriginNodeMixin, Base):
    """浅扫批次 — 聚合一次批量浅扫的元信息与候选仓快照。

    一个批次对应一轮候选仓的发现与分发流程，支持人工审批门控。
    """

    __tablename__ = "ecosystem_shallow_batches"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    project_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    triggered_by: Mapped[str] = mapped_column(String(50))  # 'cron' / 'manual' / 'user'
    trigger_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    candidates_count: Mapped[int] = mapped_column(Integer, default=0)
    candidates_snapshot_json: Mapped[str | None] = mapped_column(Text, nullable=True)  # JSON list of repo_id
    status: Mapped[str] = mapped_column(String(20), default="pending_approval")
    approved_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    new_repos_count: Mapped[int] = mapped_column(Integer, default=0)
    updated_repos_count: Mapped[int] = mapped_column(Integer, default=0)
    metadata_changed_count: Mapped[int] = mapped_column(Integer, default=0)
    failed_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(
        UtcDateTime, default=utc_now
    )
    updated_at: Mapped[datetime] = mapped_column(
        UtcDateTime, default=utc_now
    )

    def to_pydantic(self) -> EcosystemShallowBatch:
        return EcosystemShallowBatch(
            id=self.id,
            project_id=self.project_id,
            triggered_by=self.triggered_by,
            trigger_reason=self.trigger_reason,
            candidates_count=self.candidates_count or 0,
            candidates_snapshot_json=self.candidates_snapshot_json,
            status=self.status or "pending_approval",
            approved_by=self.approved_by,
            approved_at=self.approved_at,
            completed_at=self.completed_at,
            new_repos_count=self.new_repos_count or 0,
            updated_repos_count=self.updated_repos_count or 0,
            metadata_changed_count=self.metadata_changed_count or 0,
            failed_count=self.failed_count or 0,
            created_at=self.created_at,
            updated_at=self.updated_at,
        )

    @classmethod
    def from_pydantic(cls, b: EcosystemShallowBatch) -> EcosystemShallowBatchModel:
        return cls(
            id=b.id,
            project_id=b.project_id,
            triggered_by=b.triggered_by,
            trigger_reason=b.trigger_reason,
            candidates_count=b.candidates_count,
            candidates_snapshot_json=b.candidates_snapshot_json,
            status=b.status,
            approved_by=b.approved_by,
            approved_at=b.approved_at,
            completed_at=b.completed_at,
            new_repos_count=b.new_repos_count,
            updated_repos_count=b.updated_repos_count,
            metadata_changed_count=b.metadata_changed_count,
            failed_count=b.failed_count,
            created_at=b.created_at,
            updated_at=b.updated_at,
        )


# ============================================================
# I3a: Workflow observability tables (可变投影 + append-only 审计分离)
#
# 两张表定位为「不可变文件 wf_<id>.json 的可重建缓存」：按自然键 UPSERT
# 单调推进 running→completed、绝不 DELETE 行。零迁移落地——create_all 自动
# 建缺失表（connection.py:539），不进 COLUMNS_TO_ENSURE。project_id 带
# String(36)+index 即自动获得 _apply_project_filter 支持。
# ============================================================


class WorkflowRunModel(OriginNodeMixin, Base):
    """Workflow 运行档案表 — 一个 wf_id 一行，upsert by wf_id。"""

    __tablename__ = "workflow_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    wf_id: Mapped[str] = mapped_column(String(100), unique=True, index=True, nullable=False)
    project_id: Mapped[str] = mapped_column(String(36), nullable=True, default="", index=True)
    team_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    session_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    cc_task_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    name: Mapped[str] = mapped_column(String(200), default="")
    status: Mapped[str] = mapped_column(String(20), default="planned", index=True)
    source: Mapped[str] = mapped_column(String(20), default="hook")
    phases: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    planned_agent_count: Mapped[int] = mapped_column(Integer, default=0)
    dynamic_nodes: Mapped[int] = mapped_column(Integer, default=0)
    agent_count: Mapped[int] = mapped_column(Integer, default=0)
    total_tokens: Mapped[int] = mapped_column(Integer, default=0)
    total_tool_calls: Mapped[int] = mapped_column(Integer, default=0)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    summary: Mapped[str] = mapped_column(Text, default="")
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    script_path: Mapped[str] = mapped_column(String(500), default="")
    # 跨项目修复A：回执 transcript_dir 持久化（既有文件库经 COLUMNS_TO_ENSURE 补列）
    transcript_dir: Mapped[str] = mapped_column(String(500), default="")
    started_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    # Phase2 live 水位列（既有文件库经 COLUMNS_TO_ENSURE ALTER 补齐）
    journal_offset: Mapped[int] = mapped_column(Integer, default=0)
    source_fingerprint: Mapped[str] = mapped_column(String(64), default="")
    live_tokens: Mapped[int] = mapped_column(Integer, default=0)
    last_activity_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now)

    def to_pydantic(self) -> WorkflowRun:
        """Convert to Pydantic model."""
        return WorkflowRun(
            id=self.id,
            origin_node=self.origin_node or "",
            wf_id=self.wf_id,
            project_id=self.project_id or "",
            team_id=self.team_id,
            session_id=self.session_id,
            cc_task_id=self.cc_task_id,
            name=self.name or "",
            status=self.status or "planned",
            source=self.source or "hook",
            phases=self.phases if isinstance(self.phases, list) else [],
            planned_agent_count=self.planned_agent_count or 0,
            dynamic_nodes=self.dynamic_nodes or 0,
            agent_count=self.agent_count or 0,
            total_tokens=self.total_tokens or 0,
            total_tool_calls=self.total_tool_calls or 0,
            duration_ms=self.duration_ms,
            summary=self.summary or "",
            result=self.result if isinstance(self.result, dict) else None,
            script_path=self.script_path or "",
            transcript_dir=self.transcript_dir or "",
            started_at=self.started_at,
            completed_at=self.completed_at,
            journal_offset=self.journal_offset or 0,
            source_fingerprint=self.source_fingerprint or "",
            live_tokens=self.live_tokens or 0,
            last_activity_at=self.last_activity_at,
            created_at=self.created_at,
            updated_at=self.updated_at,
        )

    @staticmethod
    def from_pydantic(run: WorkflowRun) -> WorkflowRunModel:
        """Create an ORM instance from a Pydantic model."""
        return WorkflowRunModel(
            id=run.id,
            wf_id=run.wf_id,
            project_id=run.project_id or "",
            team_id=run.team_id,
            session_id=run.session_id,
            cc_task_id=run.cc_task_id,
            name=run.name,
            status=run.status,
            source=run.source,
            phases=run.phases,
            planned_agent_count=run.planned_agent_count,
            dynamic_nodes=run.dynamic_nodes,
            agent_count=run.agent_count,
            total_tokens=run.total_tokens,
            total_tool_calls=run.total_tool_calls,
            duration_ms=run.duration_ms,
            summary=run.summary,
            result=run.result,
            script_path=run.script_path,
            transcript_dir=run.transcript_dir,
            started_at=run.started_at,
            completed_at=run.completed_at,
            journal_offset=run.journal_offset or 0,
            source_fingerprint=run.source_fingerprint or "",
            live_tokens=run.live_tokens or 0,
            last_activity_at=run.last_activity_at,
            created_at=run.created_at,
            updated_at=run.updated_at,
        )


class KnowledgeLinkModel(OriginNodeMixin, Base):
    """跨域引用边 — 知识层 P1a。append-only，UNIQUE 五元组去重（重复插入忽略）。"""

    __tablename__ = "knowledge_links"
    __table_args__ = (
        UniqueConstraint(
            "from_kind", "from_id", "to_kind", "to_id", "link_type",
            name="uq_klinks_edge",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    from_kind: Mapped[str] = mapped_column(String(20), index=True, nullable=False)
    from_id: Mapped[str] = mapped_column(String(120), index=True, nullable=False)
    to_kind: Mapped[str] = mapped_column(String(20), index=True, nullable=False)
    to_id: Mapped[str] = mapped_column(String(120), index=True, nullable=False)
    link_type: Mapped[str] = mapped_column(String(30), default="references")
    context: Mapped[str] = mapped_column(Text, default="")
    link_source: Mapped[str] = mapped_column(String(30), default="")
    project_id: Mapped[str] = mapped_column(String(36), default="", index=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now)

    def to_pydantic(self) -> KnowledgeLink:
        return KnowledgeLink(
            id=self.id,
            from_kind=self.from_kind,
            from_id=self.from_id,
            to_kind=self.to_kind,
            to_id=self.to_id,
            link_type=self.link_type or "references",
            context=self.context or "",
            link_source=self.link_source or "",
            project_id=self.project_id or "",
            created_at=self.created_at,
        )


class WorkflowAgentModel(OriginNodeMixin, Base):
    """逐-agent 遥测表 — 一个 run 一个 fan-out agent 一行，upsert by (wf_id, cc_agent_id)。"""

    __tablename__ = "workflow_agents"
    __table_args__ = (
        UniqueConstraint("wf_id", "cc_agent_id", name="uq_workflow_agents_wf_cc"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    run_id: Mapped[str] = mapped_column(String(100), index=True, nullable=False)
    wf_id: Mapped[str] = mapped_column(String(100), index=True, nullable=False)
    project_id: Mapped[str] = mapped_column(String(36), nullable=True, default="", index=True)
    cc_agent_id: Mapped[str] = mapped_column(String(100), index=True, default="")
    os_agent_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    label: Mapped[str] = mapped_column(String(200), default="")
    phase_index: Mapped[int] = mapped_column(Integer, default=0)
    phase_title: Mapped[str] = mapped_column(String(200), default="")
    model: Mapped[str] = mapped_column(String(100), default="")
    state: Mapped[str] = mapped_column(String(20), default="")
    tokens: Mapped[int] = mapped_column(Integer, default=0)
    tool_calls: Mapped[int] = mapped_column(Integer, default=0)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_tool_name: Mapped[str] = mapped_column(String(100), default="")
    last_tool_summary: Mapped[str] = mapped_column(Text, default="")
    prompt_preview: Mapped[str] = mapped_column(Text, default="")
    result_preview: Mapped[str] = mapped_column(Text, default="")
    started_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    queued_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    # Phase2: agent jsonl 的 mtime（live 泳道右端 + 逐 agent 跳过水位）
    last_activity_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now)

    def to_pydantic(self) -> WorkflowAgent:
        """Convert to Pydantic model."""
        return WorkflowAgent(
            id=self.id,
            origin_node=self.origin_node or "",
            run_id=self.run_id,
            wf_id=self.wf_id,
            project_id=self.project_id or "",
            cc_agent_id=self.cc_agent_id or "",
            os_agent_id=self.os_agent_id,
            label=self.label or "",
            phase_index=self.phase_index or 0,
            phase_title=self.phase_title or "",
            model=self.model or "",
            state=self.state or "",
            tokens=self.tokens or 0,
            tool_calls=self.tool_calls or 0,
            duration_ms=self.duration_ms,
            last_tool_name=self.last_tool_name or "",
            last_tool_summary=self.last_tool_summary or "",
            prompt_preview=self.prompt_preview or "",
            result_preview=self.result_preview or "",
            started_at=self.started_at,
            queued_at=self.queued_at,
            last_activity_at=self.last_activity_at,
            created_at=self.created_at,
            updated_at=self.updated_at,
        )

    @staticmethod
    def from_pydantic(agent: WorkflowAgent) -> WorkflowAgentModel:
        """Create an ORM instance from a Pydantic model."""
        return WorkflowAgentModel(
            id=agent.id,
            run_id=agent.run_id,
            wf_id=agent.wf_id,
            project_id=agent.project_id or "",
            cc_agent_id=agent.cc_agent_id,
            os_agent_id=agent.os_agent_id,
            label=agent.label,
            phase_index=agent.phase_index,
            phase_title=agent.phase_title,
            model=agent.model,
            state=agent.state,
            tokens=agent.tokens,
            tool_calls=agent.tool_calls,
            duration_ms=agent.duration_ms,
            last_tool_name=agent.last_tool_name,
            last_tool_summary=agent.last_tool_summary,
            prompt_preview=agent.prompt_preview,
            result_preview=agent.result_preview,
            started_at=agent.started_at,
            queued_at=agent.queued_at,
            last_activity_at=agent.last_activity_at,
            created_at=agent.created_at,
            updated_at=agent.updated_at,
        )


class GovernanceLeaseModel(Base):
    """治理 leader 租约 — 单行表（id 恒为 'governance'）。

    多 API 实例并存时（审计 M50），仅租约持有者运行后台治理（reaper/watchdog
    的回收/推进/调度/唤醒/对账），杜绝重复唤醒与双份治理。DB 原子认领是本项目
    唯一获准的跨进程仲裁原语（文件锁四次翻车史，见 docs/design-archaeology）。
    时间戳存 tz-aware UTC ISO 字符串、只做字典序比较，刻意不经 ORM DateTime 解析。
    """

    __tablename__ = "governance_lease"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    holder: Mapped[str] = mapped_column(String(128), default="")
    expires_at: Mapped[str | None] = mapped_column(String(64), nullable=True)
    updated_at: Mapped[str] = mapped_column(String(64), default="")


class AccountUsageAccountModel(OriginNodeMixin, Base):
    """Account aliases keyed only by a SHA-256 account digest."""

    __tablename__ = "account_usage_accounts"

    account_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)


class AccountUsageSnapshotModel(OriginNodeMixin, Base):
    """Immutable quota observations with indexed ownership and time."""

    __tablename__ = "account_usage_snapshots"
    __table_args__ = (
        Index("ix_account_usage_snapshots_account_time", "account_key", "observed_at"),
    )

    snapshot_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    account_key: Mapped[str] = mapped_column(String(64), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)


class AccountUsageBatchModel(OriginNodeMixin, Base):
    """No longer read or written: request samples imported by hand between two captures.

    Plan estimates price this machine's own usage journal instead
    (docs/account-usage-monitor-design.md section 7). Kept, and still synced, for databases that have rows in it.
    """

    __tablename__ = "account_usage_batches"
    __table_args__ = (
        Index("ix_account_usage_batches_account_time", "account_key", "created_at"),
    )

    batch_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    account_key: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)


class AccountUsageRequestModel(Base):
    """No longer read or written: which ``AccountUsageBatchModel`` row had claimed a request."""

    __tablename__ = "account_usage_request_dedupe"

    account_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    request_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    batch_id: Mapped[str] = mapped_column(String(200), nullable=False, index=True)


class AccountUsageMonitorModel(Base):
    """Explicit monitor settings, due time, and fenced native-source leases."""

    __tablename__ = "account_usage_monitors"

    account_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    next_run_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True, index=True)
    lease_owner: Mapped[str | None] = mapped_column(String(200), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True, index=True)
    fence: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class AccountPlanSnapshotModel(OriginNodeMixin, Base):
    """Immutable plan observations paired with quota snapshots; early ones also carry activity tokens."""

    __tablename__ = "account_plan_snapshots"
    __table_args__ = (
        Index("ix_account_plan_snapshots_account_time", "account_key", "observed_at"),
    )

    id: Mapped[str] = mapped_column(String(200), primary_key=True)
    account_key: Mapped[str] = mapped_column(String(64), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)


class AccountPlanPriceSnapshotModel(OriginNodeMixin, Base):
    """No longer written: the request prices earlier versions sampled with each quota snapshot."""

    __tablename__ = "account_plan_price_snapshots"
    __table_args__ = (
        Index("ix_account_plan_price_snapshots_account_time", "account_key", "observed_at"),
    )

    id: Mapped[str] = mapped_column(String(200), primary_key=True)
    account_key: Mapped[str] = mapped_column(String(64), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)


class AccountPlanPriceAnchorModel(OriginNodeMixin, Base):
    """One explicit statistics boundary per account and allowance window."""

    __tablename__ = "account_plan_price_anchors"

    account_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    limit_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    window_duration_ms: Mapped[int] = mapped_column(Integer, primary_key=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)


class AccountPlanSummaryModel(Base):
    """No longer read or written: per-window sums once derived from the sampled prices.

    Kept for databases that have rows in it; plan estimates add up the usage journal
    (docs/account-usage-monitor-design.md section 8).
    """

    __tablename__ = "account_plan_summaries"

    account_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), primary_key=True)  # "plan" | "price"
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)


class AccountPlanCycleRequestModel(Base):
    """No longer read or written: the requests ``AccountPlanSummaryModel`` had counted."""

    __tablename__ = "account_plan_cycle_requests"

    account_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    limit_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    window_duration_ms: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), primary_key=True)
    request_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    cycle_id: Mapped[str] = mapped_column(String(200), nullable=False)
    snapshot_id: Mapped[str] = mapped_column(String(200), nullable=False)


class CodexUsageObservationModel(OriginNodeMixin, Base):
    """Append-only minimal native usage evidence, independent of predictions.

    ``seq`` is the order in which facts were recorded: the bucket ledger consumes
    facts by it, so late facts are still consumed once. The other key columns
    copy payload fields for indexed lookups. Existing databases receive these
    columns through ``connection.COLUMNS_TO_ENSURE`` and a payload backfill.
    """

    __tablename__ = "codex_usage_observations"
    __table_args__ = (
        Index("ix_codex_usage_observations_seq", "seq", unique=True),
        Index("ix_codex_usage_observations_occurred_at", "occurred_at"),
        Index("ix_codex_usage_observations_response_id", "response_id"),
        # Covering: "does this session/source have a ledger fact by then" never reads a payload.
        Index("ix_codex_usage_observations_session_kind_seq", "session_id", "kind", "seq"),
        Index("ix_codex_usage_observations_source_kind_seq", "source_id", "kind", "seq"),
        # Covering: which sessions counted usage in a period, when none of them recorded responses.
        Index("ix_codex_usage_observations_counts", "occurred_at", "session_id", sqlite_where=text("kind = 'legacy'")),
    )

    observation_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    source_namespace: Mapped[str] = mapped_column(String(64), nullable=False)
    source_id: Mapped[str] = mapped_column(String(64), nullable=False)
    saved_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False, index=True)
    payload: Mapped[dict[str, Any]] = mapped_column(CompressedJSON, nullable=False)
    seq: Mapped[int | None] = mapped_column(Integer, nullable=True)
    kind: Mapped[str | None] = mapped_column(String(16), nullable=True)
    occurred_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    response_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    session_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    # Multi-host sync: ``seq`` numbers facts in this database. A fact taken in from
    # another node gets this database's next number, and keeps the number it had
    # there here, meaningful together with origin_node (aiteam.sync.tables
    # SESSION_RENUMBERED). Empty for facts recorded here.
    origin_seq: Mapped[int | None] = mapped_column(Integer, nullable=True)


class CodexUsageSourceCursorModel(Base):
    """Physical-source checkpoints committed atomically with usage facts."""

    __tablename__ = "codex_usage_source_cursors"

    source_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    source_namespace: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    # CodexUsageContext.ledger_seen, kept out of the payload: earlier releases validate
    # the payload with unknown fields forbidden and would stop reading the file.
    ledger_seen: Mapped[bool | None] = mapped_column(Boolean, nullable=True)


class PricingCatalogPeriodModel(Base):
    """Every price catalog that was in use here, from when, and its content (types.PricingCatalogPeriod).

    Append-only. A catalog stays in use until the next row's moment; the same content
    coming back into use is a new row. The daily price check finding the same prices is
    no row: the pricer prices on with the new check dates (services.codex_usage_pricer).
    """

    __tablename__ = "pricing_catalog_periods"

    in_use_from: Mapped[datetime] = mapped_column(UtcDateTime, primary_key=True)
    version: Mapped[str] = mapped_column(String(200), nullable=False)
    catalog_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    origin: Mapped[str] = mapped_column(String(16), nullable=False)  # types.PricingCatalogChoice.origin
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)


class CodexUsageChargeModel(Base):
    """One row per response this machine's logs recorded: its quota windows and what it costs.

    Entered with the response's fact (``awaiting``), completed with the windows when the
    log states them, and priced once (aiteam.storage.codex_usage_charges): a ``priced``
    amount never changes. The window says which account the response counts for. Kept
    beside the facts, not in them, because facts are never rewritten.
    """

    __tablename__ = "codex_usage_charges"
    __table_args__ = (
        Index("ix_codex_usage_charges_occurred_at", "occurred_at"),
        # What is still to be priced: a handful of rows, however long the table gets.
        Index("ix_codex_usage_charges_open", "status", "catalog_from", sqlite_where=text("status != 'priced'")),
    )

    response_id: Mapped[str] = mapped_column(String(256), primary_key=True)
    # The thread it counts under, as in usage_time_buckets; written with its price. Null then: only
    # the plan's estimate counts it (codex_usage_rules.charged_thread).
    source_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)
    limit_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    primary_window_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    primary_resets_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    secondary_window_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    secondary_resets_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    # "awaiting", then one of types.PricingUsageCharge.status; the columns below follow that type.
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    catalog_from: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    model: Mapped[str | None] = mapped_column(String(256), nullable=True)
    canonical_model: Mapped[str | None] = mapped_column(String(256), nullable=True)
    service_tier: Mapped[str | None] = mapped_column(String(256), nullable=True)
    tier_basis: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # Millionths of a millionth of a dollar: whole numbers, so that SQL adds them up exactly.
    amount_pico_usd: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rate_verified_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    rate_verification: Mapped[str | None] = mapped_column(String(16), nullable=True)


class UsageTimeBucketModel(OriginNodeMixin, Base):
    """The time-bucketed usage ledger (types.UsageBucket; docs/usage-overview-design.md §4).

    After the host deletes a Claude Code transcript, its measured rows are the
    only record of that usage. Writers preserve them (aiteam.storage.usage_buckets).
    Rows copied from an offline file yield to measurements and can be withdrawn.
    ``source_id`` is the agents row for Claude Code and the thread for Codex.
    ``harness`` and ``project_id`` are copied from the source when written.
    """

    __tablename__ = "usage_time_buckets"
    __table_args__ = (Index("ix_usage_time_buckets_bucket_epoch", "bucket_epoch"),)

    source_id: Mapped[str] = mapped_column(String(256), primary_key=True)
    bucket_epoch: Mapped[int] = mapped_column(Integer, primary_key=True)
    model: Mapped[str] = mapped_column(String(256), primary_key=True)
    service_tier: Mapped[str] = mapped_column(String(256), primary_key=True)
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cache_creation_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cache_read_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    requests: Mapped[int] = mapped_column(Integer, nullable=False)
    harness: Mapped[str] = mapped_column(String(20), nullable=False)
    project_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    measured_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)


class PricingUsageBucketModel(OriginNodeMixin, Base):
    """What the priced requests of one usage_time_buckets row cost, under the same key.

    Codex sums can be recovered from codex_usage_charges. Claude amounts are
    settled from the transcript and can outlive the last copy of that file.
    ``requests`` there less ``priced_requests`` here is how many have no amount, also
    where there is no row here. Project and harness are the usage row's.
    """

    __tablename__ = "pricing_usage_buckets"

    source_id: Mapped[str] = mapped_column(String(256), primary_key=True)
    bucket_epoch: Mapped[int] = mapped_column(Integer, primary_key=True)
    model: Mapped[str] = mapped_column(String(256), primary_key=True)
    service_tier: Mapped[str] = mapped_column(String(256), primary_key=True)
    # 10^-12 dollars, as in codex_usage_charges; null when none of the requests has a price.
    amount_pico_usd: Mapped[int | None] = mapped_column(Integer, nullable=True)
    priced_requests: Mapped[int] = mapped_column(Integer, nullable=False)
    assumed_tier_requests: Mapped[int] = mapped_column(Integer, nullable=False)


class UsageSourceAliasModel(Base):
    """Native transcript IDs for synced agents skipped because another node owns the same member ID.

    The center can receive the corresponding ledger in a different batch. No change
    to a session or to the sync protocol is needed to recognize the transcript.
    """

    __tablename__ = "usage_source_aliases"

    upload_node: Mapped[str] = mapped_column(String(64), primary_key=True)
    source_id: Mapped[str] = mapped_column(String(256), primary_key=True)
    portable_source: Mapped[str] = mapped_column(String(256), nullable=False, index=True)


class UsageImportModel(Base):
    """One portable ledger installed here. Project choices survive later files from the same computer."""

    __tablename__ = "usage_imports"

    computer_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    exported_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)
    imported_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)
    file_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    requests: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    first_bucket: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_bucket: Mapped[int | None] = mapped_column(Integer, nullable=True)
    first_catalog: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    projects: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    complete: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class UsageProjectionCursorModel(Base):
    """How far a projection into usage_time_buckets has consumed its journal, by name.

    The Codex projection reads ``codex_usage_observations`` by ``seq`` and commits
    this position with the buckets it wrote, so a fact is projected once even across
    a crash. ``seq`` numbers facts in this database only, so the position never
    leaves the node.
    """

    __tablename__ = "usage_projection_cursors"

    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)


class TaskCreateBatchModel(OriginNodeMixin, Base):
    """An atomic task batch's idempotency receipt, separate from mutable project config."""

    __tablename__ = "task_create_batches"

    project_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(200), primary_key=True)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    task_ids: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    key_map: Mapped[dict[str, str]] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now, nullable=False)


class HookEventReceiptModel(Base):
    """Idempotency receipts for hook events carrying a tool_use_id.

    The key is (session_id, hook_event_name, tool_use_id): Pre and Post of one
    call share the tool_use_id but are distinct events. A row is claimed before
    the event is handled and gets the handler's response once it is done, so a
    redelivery is answered with that response instead of being handled twice.
    """

    __tablename__ = "hook_event_receipts"

    session_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    hook_event_name: Mapped[str] = mapped_column(String(50), primary_key=True)
    tool_use_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    claimed_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False, index=True)
    completed_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    response: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)


class CcSessionConfigDirModel(Base):
    """The Claude Code config folder a session of this machine last reported (aiteam.api.cc_config_scope).

    Kept so the API still knows where a session's files are after a restart, before
    the session reports again. Only read from; local to this machine. A row not seen
    for 30 days goes when a row is written (``ix_cc_session_config_dirs_seen``).
    """

    __tablename__ = "cc_session_config_dirs"
    __table_args__ = (
        Index("ix_cc_session_config_dirs_seen", "last_seen_at"),
    )

    session_id: Mapped[str] = mapped_column(String(256), primary_key=True)
    config_dir: Mapped[str] = mapped_column(Text, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)


class CcTranscriptPositionModel(Base):
    """How far a host's transcript was read for tool calls no hook event brought
    (aiteam.storage.transcript_tool_calls). ``path`` is what the host's transcripts are told
    apart by: a Claude Code one's path, the name of a Codex session file.

    Committed with the activity rows of the calls read up to it, so a process killed in
    between has read nothing. ``anchor`` digests the bytes before ``offset``: a file that
    is no longer the one read does not match. ``open`` is where in the file the calls start
    that had no result by then. Local to this machine; rows of files that are gone go when
    the service starts.
    """

    __tablename__ = "cc_transcript_positions"

    path: Mapped[str] = mapped_column(Text, primary_key=True)
    offset: Mapped[int] = mapped_column(Integer, nullable=False)
    anchor: Mapped[str] = mapped_column(String(32), nullable=False)
    open: Mapped[dict] = mapped_column(JSON, nullable=False)


class CcTranscriptCutoffModel(Base):
    """When this database started to take tool calls from transcripts: one row for each host
    (1 Claude Code, 2 Codex), written by the first start that does. Calls that started before
    it are history, left as recorded."""

    __tablename__ = "cc_transcript_cutoff"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    since: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)


class ExternalExecInvocationModel(OriginNodeMixin, Base):
    """Minimal exec receipts and replay progress; no conversation or credentials."""
    __tablename__ = "external_exec_invocations"
    invocation_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    project_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    thread_id: Mapped[str | None] = mapped_column(String(256), nullable=True, index=True)
    started_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False, index=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    uploaded_revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)


class CodexExecLaunchModel(OriginNodeMixin, Base):
    """Minimal CC launch classification, with no command, prompt or credentials."""

    __tablename__ = "codex_exec_launches"
    launch_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    thread_id: Mapped[str | None] = mapped_column(String(256), nullable=True, index=True)
    started_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False, index=True)
    state: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    output_path_key: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    output_file_key: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)


class SessionLaunchModel(Base):
    """This machine's records of explicitly requested, visible sessions."""

    __tablename__ = "session_launches"
    __table_args__ = (
        Index("ix_session_launches_created", "created_at"),
        Index("ix_session_launches_project_created", "project_id", "created_at"),
        Index("ix_session_launches_status_created", "status", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    host: Mapped[str] = mapped_column(String(16), nullable=False)
    cwd: Mapped[str] = mapped_column(Text, nullable=False)
    project_id: Mapped[str] = mapped_column(String(36), nullable=False)
    prompt: Mapped[str] = mapped_column(Text, nullable=False)
    where: Mapped[str] = mapped_column(String(16), nullable=False)
    actual_where: Mapped[str | None] = mapped_column(String(16), nullable=True)
    account_dir: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str] = mapped_column(Text, nullable=False)
    task_id: Mapped[str] = mapped_column(String(36), nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    source_name: Mapped[str] = mapped_column(Text, nullable=False)
    source_session_id: Mapped[str] = mapped_column(String(256), nullable=False)
    session_id: Mapped[str | None] = mapped_column(String(256), nullable=True, unique=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)
    opened_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    arrived_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)

    def to_pydantic(self) -> SessionLaunch:
        return SessionLaunch.model_validate(self, from_attributes=True)


# ============================================================
# Workflow asset backup (aiteam.assets). Contents live in the data directory's
# content store; these rows describe them. Ids of profiles, roots, items and
# findings derive from their keys (aiteam.ids.content_id), so two nodes arrive at
# the same rows; versions and blobs are append-only.
# ============================================================


class AssetProfileModel(OriginNodeMixin, Base):
    """A set of config folders that are copies of one another (one host, one name)."""

    __tablename__ = "asset_profiles"
    __table_args__ = (UniqueConstraint("host", "name", name="uq_asset_profiles_host_name"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    host: Mapped[str] = mapped_column(String(16), nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now, nullable=False)


class AssetRootModel(OriginNodeMixin, Base):
    """A config folder of one machine, enrolled into a profile or ignored. Written by that machine only.

    ``machine_key`` is a hash of the machine's hardware identifier (aiteam.assets.machine),
    not the sync node id: the folder's id must not change when the node joins a sync.
    """

    __tablename__ = "asset_roots"
    __table_args__ = (UniqueConstraint("machine_key", "host", "path", name="uq_asset_roots_machine_host_path"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    machine_key: Mapped[str] = mapped_column(String(64), nullable=False)
    host: Mapped[str] = mapped_column(String(16), nullable=False)
    path: Mapped[str] = mapped_column(Text, nullable=False)
    profile_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    categories: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    include_sessions: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    enrolled_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now, nullable=False)


class AssetItemModel(OriginNodeMixin, Base):
    """One asset of a profile: category, owner and path inside the folder (or a virtual path)."""

    __tablename__ = "asset_items"
    __table_args__ = (Index("ix_asset_items_profile_category", "profile_id", "category"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    profile_id: Mapped[str] = mapped_column(String(36), nullable=False)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    owner_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    owner_ref: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    owner_subpath: Mapped[str] = mapped_column(Text, nullable=False, default="")
    rel_path: Mapped[str] = mapped_column(Text, nullable=False)
    # The name is one OS installs (a template the user changed, or an older release).
    os_template: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now, nullable=False)


class AssetVersionModel(OriginNodeMixin, Base):
    """One observed content of an item in one folder. Append-only; never updated or deleted.

    ``content_hash`` empty: the file left the folder (a tombstone), or the folder's
    file moved to another item (``source`` rebound). ``parent_hash`` is the folder's
    previous content of this item, so versions form a graph by content.
    """

    __tablename__ = "asset_versions"
    __table_args__ = (Index("ix_asset_versions_item_root_hlc", "item_id", "root_id", "hlc"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    item_id: Mapped[str] = mapped_column(String(36), nullable=False)
    root_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    size: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    executable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    source_node: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    observed_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)
    hlc: Mapped[str] = mapped_column(String(128), nullable=False)
    parent_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    session_id: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    snapshot_group: Mapped[str | None] = mapped_column(String(36), nullable=True)


class AssetBlobModel(OriginNodeMixin, Base):
    """A stored content, by its SHA-256. The bytes are a file in the content store, not a column."""

    __tablename__ = "asset_blobs"

    hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    raw_size: Mapped[int] = mapped_column(Integer, nullable=False)
    stored_size: Mapped[int] = mapped_column(Integer, nullable=False)
    encoding: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now, nullable=False)


class AssetScanFindingModel(OriginNodeMixin, Base):
    """A secret-scan hit on one content of one path: rule and line, never the matched text."""

    __tablename__ = "asset_scan_findings"
    __table_args__ = (Index("ix_asset_scan_findings_root_path", "root_id", "rel_path"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    root_id: Mapped[str] = mapped_column(String(36), nullable=False)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    rel_path: Mapped[str] = mapped_column(Text, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    rule: Mapped[str] = mapped_column(String(64), nullable=False)
    line: Mapped[int] = mapped_column(Integer, nullable=False)
    disposition: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now, nullable=False)


class AssetRootStateModel(Base):
    """This machine's view of one path of an enrolled folder: what was last seen and stored.

    The comparison list: a path whose size and mtime match is not read again. Local to
    the node (it describes this machine's files) and rebuilt by the next comparison.
    """

    __tablename__ = "asset_root_state"

    root_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    category: Mapped[str] = mapped_column(String(32), primary_key=True)
    rel_path: Mapped[str] = mapped_column(String(1024), primary_key=True)
    item_id: Mapped[str] = mapped_column(String(36), nullable=False, default="")
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    size: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    mtime_ns: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    executable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now, nullable=False)


class AssetRestorePlanModel(Base):
    """A restore plan for a folder of this node: entries chosen, then results. Written by its node."""

    __tablename__ = "asset_restore_plans"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    target_root_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    entries: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list, nullable=False)
    result: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now, nullable=False)


# ============================================================
# Feedback to the OS maintainers on GitHub (aiteam.feedback)
# ============================================================


class FeedbackSubmissionModel(OriginNodeMixin, Base):
    """One draft of feedback and what became of it: the record of what was published
    in the user's name and how the user confirmed it. Never deleted (GitHub cannot
    give the confirmation back).

    ``claim_hash`` is the content hash while the row holds the claim on publishing
    that text (sending, sent, unknown), else empty: the partial unique index lets
    one row per target hold it, across processes and restarts. It is a column of
    its own, unique where not empty, because that is the form of partial index the
    center's intake of session rows understands (aiteam.sync.rows): the rows of one
    text that do not hold it (refused, failed, expired) all travel. A live row the
    center holds for another node's copy of the same text (a duplicate across
    machines the marker search missed) is not taken in; it stays on its own node.
    A refused draft keeps no text: title, fields, body and diagnostics stay empty.
    """

    __tablename__ = "feedback_submissions"
    __table_args__ = (
        Index("uq_feedback_submissions_claim", "target_repo", "claim_hash", unique=True,
              sqlite_where=text("claim_hash != ''")),
        Index("ix_feedback_submissions_hash", "target_repo", "content_hash"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    mode: Mapped[str] = mapped_column(String(16), nullable=False)
    target_repo: Mapped[str] = mapped_column(String(200), nullable=False)
    target_ref: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    repository_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    category_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    target_node_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    title: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # The cleaned fields the body was rendered from (a prefilled page fills them one by one).
    fields: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False, default="")
    diagnostics: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    language: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    claim_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="", server_default="")
    status: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    route: Mapped[str] = mapped_column(String(8), nullable=False, default="")
    refusal: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list, nullable=False)
    confirm_method: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    confirmed_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    remote_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    remote_url: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    gh_login: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    session_id: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    mcp_session_id: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    author: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    project_id: Mapped[str] = mapped_column(String(36), nullable=False, default="")
    error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now, nullable=False, index=True)
    sent_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utc_now, nullable=False)


# ============================================================
# Multi-host sync bookkeeping (local to each node, never synced; aiteam.sync)
# ============================================================


class SyncChangeModel(Base):
    """The change log: one row per insert, update or delete of a synced table.

    Written only by the change-capture triggers (aiteam.sync.changelog), and only
    while capture is on (a node that syncs). ``seq`` never goes back, even after
    acknowledged rows are pruned; ``hlc`` is the node clock at the change.
    """

    __tablename__ = "sync_changes"
    __table_args__ = {"sqlite_autoincrement": True}

    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    table_name: Mapped[str] = mapped_column(String(64), nullable=False)
    pk: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(String(1), nullable=False)  # I / U / D
    hlc: Mapped[str] = mapped_column(String(128), nullable=False)


class SyncStateModel(Base):
    """One row: this node's id, what its triggers record, and its clock floor.

    ``capture`` is a set of faces as bits (aiteam.sync.changelog.CAPTURE_BITS): 0 on a
    standalone node, shared on an edge and a center. ``hlc`` is the clock's floor: the
    latest value issued or observed outside the change log (an operation's clock, a
    peer's clock the center has seen), so pruning the log never turns the clock back.
    ``baseline_seq`` is where the center's change log stood when it was enabled: an
    edge whose database is a copy of that baseline starts its cursor there.
    ``pruned_seq`` is the last change the center dropped as older than the retention:
    an edge whose cursor lies before it has missed tombstones and rebuilds.
    """

    __tablename__ = "sync_state"
    __table_args__ = (CheckConstraint("id = 1", name="ck_sync_state_single_row"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    node_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    capture: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    hlc: Mapped[str] = mapped_column(String(128), nullable=False, default="", server_default="")
    baseline_seq: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    pruned_seq: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # The node this database belongs to, recorded each time it starts with an identity
    # that holds (aiteam.sync.node.registered_node): a database that knows it is a sync
    # node's does not fall back to standalone when node.json goes missing.
    registered_node: Mapped[str] = mapped_column(String(64), nullable=False, default="", server_default="")
    registered_role: Mapped[str] = mapped_column(String(16), nullable=False, default="", server_default="")
    hardware_uuid: Mapped[str] = mapped_column(String(64), nullable=False, default="", server_default="")


class SyncSuppressModel(Base):
    """While a row exists, the triggers record nothing; no row is ever committed.

    A writer whose changes are not changes to sync (a sync applier, a startup
    migration) inserts its row as the first write of its own transaction and deletes
    it before committing: SQLite has one writer at a time, so no other connection ever
    sees the row, and a process killed mid-transaction takes it down with the rollback.
    The marker lives in this database because SQLite triggers cannot read temp tables.
    """

    __tablename__ = "sync_suppress"

    holder: Mapped[str] = mapped_column(String(64), primary_key=True)


class SyncGuardModel(Base):
    """While a row exists, writes to session tables are recorded for a check; none is committed.

    The center carrying out another node's operation inserts its row as the first
    write of that operation's transaction and deletes it before committing, like
    sync_suppress: the session-table triggers then record what the operation wrote,
    and the center refuses an operation that wrote a session row it does not own
    (one writer per origin: aiteam.sync.effects).
    """

    __tablename__ = "sync_guard"

    holder: Mapped[str] = mapped_column(String(64), primary_key=True)


class SyncTombstoneModel(Base):
    """Ids of rows with a natural-key id that were deleted (projects, teams).

    A project or team re-created under the same natural key must not get the deleted
    row's id: rows still pointing at that id would be adopted by the new object. The
    next generation of the key is the first derived id not listed here (aiteam.ids).
    Kept for good: a handful of rows per deleted object, and the generations two
    nodes compute have to agree for as long as either may create the object again.
    """

    __tablename__ = "sync_tombstones"

    table_name: Mapped[str] = mapped_column(String(64), primary_key=True)
    pk: Mapped[str] = mapped_column(String(64), primary_key=True)
    hlc: Mapped[str] = mapped_column(String(128), nullable=False, default="")


class SyncOutboxModel(Base):
    """An edge's shared-face writes, in the order they were made .

    One row per operation (aiteam.types.SyncOperation), written before the write is
    forwarded or staged and never deleted while it is pending: the user's intent, of
    which nothing may be lost, so there is no limit on count or age. ``staged`` says
    the write was also carried out locally and its rows wait in sync_tentative.
    """

    __tablename__ = "sync_outbox"
    __table_args__ = (Index("ix_sync_outbox_state_hlc", "state", "hlc"),)

    op_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    hlc: Mapped[str] = mapped_column(String(128), nullable=False)
    envelope: Mapped[str] = mapped_column(Text, nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    staged: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    ack_seq: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False, default=utc_now)


class SyncTentativeModel(Base):
    """Shared-face rows an edge changed locally while standing in for an operation.

    Once the operation is settled on the center and the replica has caught up to it,
    each row is replaced by the center's version, or removed when the center has
    none: the edge's shared face ends up as the center's.
    """

    __tablename__ = "sync_tentative"

    table_name: Mapped[str] = mapped_column(String(64), primary_key=True)
    pk: Mapped[str] = mapped_column(Text, primary_key=True)
    op_id: Mapped[str] = mapped_column(String(36), primary_key=True)


class SyncPeerModel(Base):
    """An edge's view of its center: the link state, the cursor, the pinned identity.

    ``center_node_id`` is pinned on the first handshake; a different node answering
    at the same address is refused (``python3 -m aiteam.sync repin`` forgets it).
    ``cursor`` is the center's change sequence the replica has caught up to; a
    negative cursor asks for the replica to be rebuilt on the next attach.
    """

    __tablename__ = "sync_peers"

    peer: Mapped[str] = mapped_column(String(16), primary_key=True)
    center_node_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    link: Mapped[str] = mapped_column(String(16), nullable=False, default="detached")
    successes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cursor: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # The center's clock at the cursor: a center restored from an old backup no longer
    # has this change at this sequence, which the handshake checks.
    cursor_hlc: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    handshake_error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    last_error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    last_ok_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False, default=utc_now)
    # The session face going up: this node's change sequence the center has taken in
    # (``up_cursor``), and how far this node pruned its session changes after they were
    # taken in: the center can be sent anything after ``up_pruned`` again.
    up_cursor: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    up_pruned: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")


class SyncIntakeModel(Base):
    """The center's view of one edge's session face going up.

    ``cursor`` is the edge's change sequence taken in; ``snapshot`` the sequence the
    last applied batch was read at: a batch read earlier would bring older rows and is
    not applied. ``baseline_owner`` marks the edge whose database was the baseline of
    the cut-over: rows with an empty origin are its rows. The counts say what the
    center did not take: rows of another owner (``skipped_foreign``, expected when a
    row is written on two machines) and rows claiming an origin the batch did not
    come from (``refused``, never expected).
    """

    __tablename__ = "sync_intake"

    node: Mapped[str] = mapped_column(String(64), primary_key=True)
    cursor: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    snapshot: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    baseline_owner: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    applied: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    skipped_foreign: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    refused: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_batch_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False, default=utc_now)


class SyncOpReceiptModel(Base):
    """The center's record of every operation it carried out .

    Written in the same transaction as the operation's effects, so an operation
    arriving again (a retry after a timeout, a replay after a crash) gets the
    recorded answer instead of running twice.
    """

    __tablename__ = "sync_op_receipts"

    op_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    node: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    hlc: Mapped[str] = mapped_column(String(128), nullable=False)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    result: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False, default=utc_now)


class SyncFieldClockModel(Base):
    """When each field of a mergeable shared row was last written, and by which node.

    Kept by triggers for writes on the center (aiteam.sync.changelog); an operation
    carried out for an edge stamps the fields it wrote with the operation's clock.
    Two writes of one field are ordered by these clocks: the later one wins.
    """

    __tablename__ = "sync_field_clock"

    table_name: Mapped[str] = mapped_column(String(64), primary_key=True)
    pk: Mapped[str] = mapped_column(Text, primary_key=True)
    field: Mapped[str] = mapped_column(String(64), primary_key=True)
    hlc: Mapped[str] = mapped_column(String(128), nullable=False)
    node: Mapped[str] = mapped_column(String(64), nullable=False, default="")


class SyncConflictModel(Base):
    """Every decision the center took between two writes, and those it could not take.

    The losing value is kept, never dropped: the user may flip a decision, or have
    every decision lost by one node (``loser_node``) applied after all
    (aiteam.types.SyncConflict).
    """

    __tablename__ = "sync_conflicts"
    __table_args__ = (Index("ix_sync_conflicts_loser_status", "loser_node", "status"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    op_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    loser_node: Mapped[str] = mapped_column(String(64), nullable=False)
    table_name: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    pk: Mapped[str] = mapped_column(Text, nullable=False, default="")
    field: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    winner: Mapped[Any] = mapped_column(JSON, nullable=True)
    loser: Mapped[Any] = mapped_column(JSON, nullable=True)
    rule: Mapped[str] = mapped_column(String(64), nullable=False)
    # The winning write's clock when this was decided: a field written again since
    # is not flipped back to an old value.
    winner_hlc: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    detail: Mapped[str] = mapped_column(Text, nullable=False, default="")
    method: Mapped[str] = mapped_column(String(8), nullable=False, default="")
    path: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # The briefing that told the user about it (one per drain of an edge's queue);
    # empty until briefed. "Prefer a node" works batch by batch.
    batch: Mapped[str] = mapped_column(String(36), nullable=False, default="", index=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False, default=utc_now)
    resolved_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
