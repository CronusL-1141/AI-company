"""AI Team OS — Global shared type definitions.

All modules reference types from this file; they do not define their own data models.
This file is managed by the tech-lead; other engineers only read-reference it.
"""

from __future__ import annotations

import enum
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Annotated, Any, Generic, Literal, NamedTuple, TypeVar, get_args
from urllib.parse import urlsplit

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    ValidationInfo,
    ValidatorFunctionWrapHandler,
    computed_field,
    field_validator,
    model_validator,
)
from pydantic_core import PydanticCustomError

from aiteam.clock import utc_now
from aiteam.config.pricing import LITELLM_TABLE_URL
from aiteam.hooks.hook_core import watermark_tier
from aiteam.ids import new_id
from aiteam.surrogates import has_lone_surrogate, replace_lone_surrogates
from aiteam.text_safety import clean_text, scan_invisible, strip_invisible
from aiteam.transcript_calls import TranscriptBatch as TranscriptBatch
from aiteam.transcript_calls import TranscriptCallEnd as TranscriptCallEnd
from aiteam.transcript_calls import TranscriptCallEvent as TranscriptCallEvent
from aiteam.transcript_calls import TranscriptCallStart as TranscriptCallStart
from aiteam.transcript_calls import TranscriptPosition as TranscriptPosition
from aiteam.usage_tally import USAGE_BUCKET_SECONDS

# Request field types for text other people will read (write-side rules, see
# aiteam.text_safety). A single-line field is cleaned on the way in; long text with
# an invisible character is refused. The refusal is a validation error of this type,
# which the API answers the memo way: 200, success false, a safety block.
INVISIBLE_TEXT_ERROR = "invisible_unicode"


RuntimeCapability = Literal["api", "mcp", "dashboard"]
RuntimeManager = Literal["on_demand", "foreground", "center", "resident", "external"]


@dataclass(frozen=True)
class CodexInstallation:
    """One account's configuration and the installation that can provide its files."""

    home: Path
    source: Path

    @property
    def mirrored(self) -> bool:
        return self.source != self.home


@dataclass(frozen=True)
class LegacyEntry:
    """A verified startup entry. Only pre-lock installations need an update command."""

    location: Path
    code_root: Path
    kind: Literal["source", "plugin", "package"]
    version: str
    update_command: str
    host: Literal["cc", "codex"] = "cc"


class RuntimeSource(BaseModel):
    """Identity reported by the serving installation."""

    model_config = ConfigDict(frozen=True)
    kind: str
    code_root: str
    python: str


class RuntimeProvider(RuntimeSource):
    """A local choice of installation and launcher for subsequent starts."""

    launcher: str = "aiteam.runtime.serve"


class RuntimeStatus(BaseModel):
    """An observation or action result. Only the service publishes its live identity."""

    ok: bool
    state: Literal["running", "starting", "stopped", "paused", "unavailable", "conflict"]
    reason: str = ""
    message: str = ""
    url: str = ""
    port: int | None = None
    pid: int | None = None
    created_at: float | None = None
    db_path: str = ""
    version: str = ""
    build_id: str = ""
    manager: RuntimeManager = "on_demand"
    provider: RuntimeProvider | None = None
    started: bool = False
    paused: bool = False
    detail: dict[str, Any] = Field(default_factory=dict)


def _refuse_invisible(value: str) -> str:
    finding = scan_invisible(value)
    if finding is not None:
        raise PydanticCustomError(
            INVISIBLE_TEXT_ERROR, "{message}",
            {"message": finding.message, "category": finding.category, "pattern": finding.pattern},
        )
    return value


SingleLineText = Annotated[str, AfterValidator(clean_text)]
LongText = Annotated[str, AfterValidator(_refuse_invisible)]
# Long text relayed from elsewhere (a GitHub repo description): no author is present
# to refuse, so the invisible characters are dropped and the layout is kept.
FetchedLongText = Annotated[str, AfterValidator(strip_invisible)]

# An answer field whose values OS's own clients recognize one by one, refusing one they
# do not know instead of passing it on: a value added to it breaks clients of an older
# generation, and I44 (scripts/check_api_contract.py) judges it so. Mark the field:
# ``status: Annotated[LaunchStatus, CLOSED_VALUES]``.
CLOSED_VALUES_KEY = "x-aiteam-closed-values"
CLOSED_VALUES = Field(json_schema_extra={CLOSED_VALUES_KEY: True})


class SurrogateTolerantBody(BaseModel):
    """Base for request bodies the hooks send: lone surrogates become U+FFFD first.

    Every other route refuses a body with a lone surrogate (the API middleware
    answers 400). A hook request is different: the host does not resend it, so a
    refusal loses an auto-enrolment, an activity event or a notice. The middleware
    lets these routes through and the replacement happens here, before any field is
    checked: a length-checked str field rejects a lone surrogate outright, and the
    422 that follows cannot even be encoded.
    """

    @model_validator(mode="before")
    @classmethod
    def _replace_lone_surrogates(cls, data: object) -> object:
        # Walk first and copy only when needed: hook bodies run to megabytes.
        return replace_lone_surrogates(data) if has_lone_surrogate(data) else data


AdapterHost = Literal["cc", "codex"]
AdapterAction = Literal["status", "connect", "disconnect", "repair", "forget", "detach"]
AdapterPhase = Literal["preview", "prepare", "commit", "undo", "finish"]


class AdapterRequest(BaseModel):
    """One explicit action from this machine's settings page."""

    model_config = ConfigDict(extra="forbid")
    host: AdapterHost
    root: Path
    action: AdapterAction
    dry_run: bool = False

    @field_validator("root")
    @classmethod
    def selected_folder(cls, value: Path) -> Path:
        if not value.is_absolute() or "\x00" in str(value):
            raise ValueError("请选择配置根目录的绝对路径")
        return value


class AdapterTarget(BaseModel):
    """One physical host configuration, one selected source, and the program recording the change."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    host: AdapterHost
    root: Path
    program_root: Path
    version_dir: Path
    api_url: str
    root_id: tuple[int, int] | None = None
    global_config: Path | None = None
    source_root: Path | None = None
    source_python: Path | None = None
    hooks_only: bool = False

    @field_validator("root", "program_root", "version_dir", "global_config", "source_root", "source_python")
    @classmethod
    def absolute_paths(cls, value: Path | None) -> Path | None:
        if value is not None and not value.is_absolute():
            raise ValueError("接入和程序路径必须是绝对路径")
        return value

    @model_validator(mode="after")
    def paired_source(self) -> AdapterTarget:
        if bool(self.source_root) != bool(self.source_python):
            raise ValueError("切回源码时需核验源码目录和系统 Python")
        if self.host == "cc" and self.global_config is None:
            raise ValueError("Claude Code 需要已解析的用户 MCP 配置路径")
        if self.host == "codex" and self.global_config is not None:
            raise ValueError("Codex 不使用 Claude Code 的配置路径")
        return self

    @property
    def materials(self) -> Path:
        return self.source_root or self.version_dir / "materials"

    @property
    def provider(self) -> Literal["source", "package"]:
        return "source" if self.source_root else "package"


class AdapterResult(BaseModel):
    """User-visible outcome only. No previous configuration contents or private file values."""

    model_config = ConfigDict(extra="forbid")
    host: AdapterHost
    root: Path
    ok: bool
    reason: str = ""
    message: str = ""
    provider: Literal["source", "package", "plugin", "other", "none", "unknown"] = "unknown"
    transport: Literal["stdio", "http", "none", "unknown"] = "unknown"
    hook_version: str = ""
    skipped: bool = False
    changed: bool = False
    needs_reload: bool = False
    changes: list[str] = Field(default_factory=list)
    kept: list[str] = Field(default_factory=list)


class AdapterOperation(BaseModel):
    """Durable recovery intent for a user-initiated multi-folder change."""

    model_config = ConfigDict(extra="forbid")
    operation: str = Field(min_length=1)
    action: AdapterAction
    targets: list[AdapterTarget]
    skipped: list[AdapterResult] = Field(default_factory=list)
    touched: int = Field(ge=0, default=0)
    committed: bool = False

    @model_validator(mode="after")
    def valid_progress(self) -> AdapterOperation:
        if self.touched > len(self.targets) or self.committed and self.touched != len(self.targets):
            raise ValueError("接入记录的执行进度与配置目录数不符")
        return self


class DesktopLogin(BaseModel):
    """The user's login preference is separate from service readiness and a temporary pause."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    database: Path
    url: str
    enabled: bool
    reason: str = ""
    message: str = ""


class DesktopLoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool


class DesktopSelection(BaseModel):
    """Program files and host adapter target in an explicit operation."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    build_id: str = Field(min_length=1)
    source_root: Path | None = None
    source_python: Path | None = None

    @model_validator(mode="after")
    def absolute_source(self) -> DesktopSelection:
        if self.source_root is None and self.source_python is None:
            return self
        if not (self.source_root and self.source_python and self.source_root.is_absolute()
                and self.source_python.is_absolute()):
            raise ValueError("源码目录与解释器必须同时提供绝对路径")
        return self


class DesktopRollback(BaseModel):
    """The selection before a change, with the clock marker its database had then."""

    model_config = ConfigDict(extra="forbid")
    program: DesktopSelection
    database: Path
    clock: int
    provider: RuntimeProvider | None = None
    profiles: list[AdapterTarget] = Field(default_factory=list)


class DesktopOperation(BaseModel):
    """A recoverable explicit change. Host configuration originals stay in their individual receipts."""

    model_config = ConfigDict(extra="forbid")
    action: Literal["update", "switch", "rollback", "repair", "uninstall"]
    previous: DesktopRollback
    desired: DesktopSelection
    service: RuntimeStatus
    target: RuntimeProvider | None = None
    connections: AdapterOperation
    step: Literal["prepare", "stopping", "select", "publish", "finish", "resume"] = "prepare"
    pending_commands: list[str] = Field(default_factory=list)


class ReleaseUpdateStatus(BaseModel):
    """Public release metadata; current_version is the running API version."""

    current_version: str
    latest_version: str | None = None
    status: Literal["update_available", "up_to_date", "ahead", "unknown"] = "unknown"
    release_url: str | None = None
    desktop_downloads: dict[str, str] = Field(default_factory=dict)
    checked_at: float | None = None
    stale: bool = False
    notice: str | None = None
    language: Literal["zh", "en"] = "en"
    additional_context: str | None = None

# ============================================================
# Enum types
# ============================================================


class OrchestrationMode(enum.StrEnum):
    """Team orchestration mode."""

    COORDINATE = "coordinate"
    BROADCAST = "broadcast"
    ROUTE = "route"
    MEET = "meet"


class TaskStatus(enum.StrEnum):
    """Task status."""

    PENDING = "pending"
    BLOCKED = "blocked"  # Has unfinished dependencies
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class AgentStatus(enum.StrEnum):
    """Agent status — three-state model."""

    BUSY = "busy"  # Working — actively executing tool calls
    WAITING = "waiting"  # Waiting — alive but awaiting input (between turns)
    OFFLINE = "offline"  # Offline — terminated


class MeetingStatus(enum.StrEnum):
    """Meeting status."""

    ACTIVE = "active"
    CONCLUDED = "concluded"


class PhaseStatus(enum.StrEnum):
    """Phase status."""

    PLANNING = "planning"
    ACTIVE = "active"
    COMPLETED = "completed"
    ARCHIVED = "archived"


class TeamStatus(enum.StrEnum):
    """Team lifecycle status."""

    ACTIVE = "active"
    COMPLETED = "completed"
    ARCHIVED = "archived"


class MeetingTemplate(enum.StrEnum):
    """Meeting template type."""

    BRAINSTORM = "brainstorm"  # Brainstorming (4 rounds)
    DECISION = "decision"  # Decision meeting (3 rounds)
    REVIEW = "review"  # Review meeting (3 rounds)
    RETROSPECTIVE = "retrospective"  # Retrospective meeting (3 rounds)
    STANDUP = "standup"  # Standup (1 round)
    DEBATE = "debate"  # Debate mode
    LEAN_COFFEE = "lean_coffee"  # Lean Coffee
    FREE = "free"  # Free discussion (default)


class TaskPriority(enum.StrEnum):
    """Task priority."""

    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class TaskHorizon(enum.StrEnum):
    """Task time horizon."""

    SHORT = "short"
    MID = "mid"
    LONG = "long"


class MemoryScope(enum.StrEnum):
    """Memory scope.

    方向层（记忆系统 v2 P1）语义收窄为 global / project / user——跨任务长寿命的
    偏好/纠正/约束/设计意图。task 级只影响单个任务的记录属情景层，走 task_memos。
    TEAM / AGENT 为历史遗留分区（团队知识库 / agent 经验），不属方向层。
    """

    GLOBAL = "global"
    PROJECT = "project"
    TEAM = "team"
    AGENT = "agent"
    USER = "user"


class EventType(enum.StrEnum):
    """System event type."""

    # Team events
    TEAM_CREATED = "team.created"
    TEAM_DELETED = "team.deleted"
    TEAM_MODE_CHANGED = "team.mode_changed"
    # completed 团队因新成员注册/会话恢复自动复活（hook_translator auto-revive；
    # 2026-07-22 补录：先例 _resolve_cc_team 一直在发此事件但枚举缺席=潜伏 ValueError）
    TEAM_AUTO_REVIVED = "team.auto_revived"
    # 过期会话容器队被 reaper 扫走（与用户手动删队区分开，便于事后追溯是谁删的）
    TEAM_CONTAINER_PURGED = "team.container_purged"

    # Agent events
    AGENT_CREATED = "agent.created"
    AGENT_REMOVED = "agent.removed"
    AGENT_STATUS_CHANGED = "agent.status_changed"

    # Task events
    TASK_CREATED = "task.created"
    TASK_STARTED = "task.started"
    TASK_COMPLETED = "task.completed"
    TASK_FAILED = "task.failed"
    # 失败诊断留痕：分析跑过但结果只回给调用方、不进事件流，等于没跑过——
    # 事后既查不到诊断做没做，也无法统计诊断覆盖率。
    TASK_FAILURE_ANALYZED = "task.failure_analyzed"
    TASK_FAILURE_DIAGNOSED = "task.failure_diagnosed"

    # Memory events
    MEMORY_CREATED = "memory.created"
    MEMORY_UPDATED = "memory.updated"
    MEMORY_ACCESSED = "memory.accessed"

    # Meeting events
    MEETING_STARTED = "meeting.started"
    MEETING_MESSAGE = "meeting.message"
    MEETING_ROUND_COMPLETED = "meeting.round_completed"
    MEETING_CONCLUDED = "meeting.concluded"

    # Hook/CC events
    AGENT_AUTO_REGISTERED = "agent.auto_registered"
    CC_TOOL_USE = "cc.tool_use"
    CC_TOOL_COMPLETE = "cc.tool_complete"
    # A tool call that failed or was interrupted (CC PostToolUseFailure); the
    # activity row it closes carries status "error" and the error text.
    CC_TOOL_FAILED = "cc.tool_failed"
    CC_SESSION_START = "cc.session_start"
    CC_SESSION_END = "cc.session_end"
    # CC 自己的队友空闲信号（TeammateIdle hook）。只观察不改状态——CC 的 idle
    # 是"这一轮说完了"，OS 的 offline 是"人没了"，两者不能划等号。
    CC_TEAMMATE_IDLE = "cc.teammate_idle"
    # CC 队友私信（SendMessage）的只读镜像。刻意不写进 channel_messages ——
    # 那张表是 OS 自有广播频道（已规划未启用）的地盘，镜像只进事件流。
    CC_MESSAGE_SENT = "cc.message_sent"
    # 存活判据双轨观察（C13）：transcript mtime 与 CC 会话注册表意见不一致时
    # 落一条，供日后决定是否换主判据。判定本身仍只由 mtime 出。
    SESSION_LIVENESS_DIVERGENCE = "session.liveness_divergence"
    # 压缩检查点：已下线（任务 96b711b2），不再写入；只为读库里已有的历史事件保留。
    SESSION_COMPACT_CHECKPOINT = "session.compact_checkpoint"
    # PostCompact 回执：压缩真的发生了（PreCompact 触发后压缩仍可能取消）。
    SESSION_COMPACT_COMPLETED = "session.compact_completed"
    # Leader 主会话用量采集抛异常。只在**真异常**时落（节流跳过绝不进这张表）——
    # 日志随进程重启被截断，事件不会，事后一条 SQL 就能回答"那次 PostCompact
    # 到底采没采到"（2026-08-03 排查花两小时都答不上来，故补此留痕）。
    LEADER_USAGE_CAPTURE_FAILED = "leader.usage_capture_failed"
    # 隔离工作区出生/消失（本仓多会话并行纪律要求用 git worktree 隔离，此前 OS 无感）
    CC_WORKTREE_CREATED = "cc.worktree_created"
    CC_WORKTREE_REMOVED = "cc.worktree_removed"
    # CC 原生任务的观测面，**只观测不记账**。曾经负责上墙的桥（cc_task_bridge）
    # 已于 2026-09-23 退役：宿主 08-18 起不再提供 TaskCreate 任务清单工具。
    CC_TASK_CREATED = "cc.task_created"
    CC_TASK_COMPLETED = "cc.task_completed"
    # 中止侧 CC 不给 hook（不存在 TaskStop/TaskAborted 事件，Esc 打断也无声），
    # 只能把 TaskStop **工具调用**从工具事件洪流里拎成一等事件——实测中止才是
    # 主路径（TaskStop 40 次且持续在用，TaskCreate 14 次且早已归零）。
    CC_TASK_STOPPED = "cc.task_stopped"

    # HTTP 请求级账本的小时聚合行（api/request_ledger.py）。给"零调用"判断补第
    # 二个口径：MCP 工具面看不见的调用（Dashboard/hook/脚本/别的会话）都在这里。
    API_REQUEST_ROLLUP = "api.request_rollup"

    # File events
    FILE_EDIT_CONFLICT = "file.edit_conflict"

    # Task lifecycle events
    TASK_STATUS_CHANGED = "task.status_changed"
    TASK_ASSIGNED = "task.assigned"

    # Task dependency events
    TASK_DECOMPOSED = "task.decomposed"
    TASK_BLOCKED = "task.blocked"
    TASK_UNBLOCKED = "task.unblocked"

    # System events
    SYSTEM_STARTED = "system.started"
    SYSTEM_STOPPED = "system.stopped"
    SYSTEM_ERROR = "system.error"

    # Workflow asset backup: the user's answer to a secret-scan hit (audit)
    ASSET_SCAN_RESOLVED = "asset.scan_resolved"

    # Feedback on GitHub (audit): what was published and how the user confirmed it;
    # what was held back (rules and lines, never the text)
    FEEDBACK_SUBMITTED = "feedback.submitted"
    FEEDBACK_REFUSED = "feedback.refused"

    # Watchdog patrol events
    WATCHDOG_ALERT = "watchdog.alert"
    WATCHDOG_AGENT_RECOVERED = "watchdog.agent_recovered"
    WATCHDOG_TASK_RETRIED = "watchdog.task_retried"
    WATCHDOG_TASK_FAILED_PERMANENTLY = "watchdog.task_failed_permanently"

    # Decision events (TOP2 cockpit — unified decision event stream)
    DECISION_TASK_ASSIGNED = "decision.task_assigned"
    DECISION_APPROACH_CHOSEN = "decision.approach_chosen"
    DECISION_AGENT_SELECTED = "decision.agent_selected"
    DECISION_AGENT_CREATED = "decision.agent_created"
    DECISION_MEETING_STARTED = "decision.meeting_started"
    # 决策现场原文（低频高价值，与被停写的心跳正好相反）：
    # ExitPlanMode 的方案正文 / AskUserQuestion 的问答对
    DECISION_PLAN_PRESENTED = "decision.plan_presented"
    DECISION_USER_ASKED = "decision.user_asked"
    # A write to user configuration or a user directory that the user approved in
    # conversation (preview, confirm, apply). Carries paths, before/after hashes,
    # backups and the user's own words; see docs/user-notice-design.md.
    DECISION_USER_CONFIG_WRITE = "decision.user_config_write"
    # The user's answer to a pending decision item (leader briefing), recorded the
    # moment briefing_resolve runs so the answer is a decision, not just a status.
    DECISION_BRIEFING_RESOLVED = "decision.briefing_resolved"

    # Knowledge events
    KNOWLEDGE_LESSON_LEARNED = "knowledge.lesson_learned"

    # Intent events
    INTENT_AGENT_WORKING = "intent.agent_working"

    # Enhanced event log (v0.9) — generic update events with state snapshots
    TASK_UPDATED = "task.updated"
    AGENT_UPDATED = "agent.updated"

    # Channel events (v1.0 P1-6)
    CHANNEL_MESSAGE = "channel.message"

    # Workflow observability events (I3a — CC ultracode/Workflow observation layer)
    # append-only: 一旦有历史数据写入不可再删（读端 EventType(x) 会崩）。
    WORKFLOW_PLANNED = "workflow.planned"  # PreToolUse(Workflow) 静态计划就绪
    WORKFLOW_STARTED = "workflow.started"  # PostToolUse(Workflow) 回执骨架就绪
    WORKFLOW_COMPLETED = "workflow.completed"  # 文件对账落最终遥测
    # Phase 2 live 追踪（兑现上方预留；每 run 每 tick 聚合发送，绝不逐 agent 逐条发）
    WORKFLOW_AGENT_UPDATED = "workflow.agent_updated"  # live tail：本 tick 有 agent 增量
    WORKFLOW_RUN_INGESTED = "workflow.run_ingested"  # run 级 live 水位 / killed·failed 首次终态 / interrupted 打标

    # 工具渐进式加载 P1 — alwaysLoad 动态轮换审计（TTL 内复用缓存，只有真正重算才落一行；
    # 该行同时是下期迟滞基线，状态与审计合一。append-only，历史写入后不可删。）
    TOOL_ALWAYSLOAD_ROTATION = "tool.alwaysload.rotation"
    # 同上，但记的是客户端侧落地结果：MCP server 启动期实际挂上了哪几个工具、耗时多少、
    # 没挂上时是什么原因。rotation 只证明服务端算过，两条对照才看得出客户端是否真收到。
    TOOL_ALWAYSLOAD_APPLIED = "tool.alwaysload.applied"

    # 治理租约易主（A2-obs，辩论 503e07f1 议题A）：前任 holder 还挂在行上、租约已过期，
    # 被另一个实例抢走。只在这一条分支上发——续约、无主认领、主动让出后接手都不算交替。
    # 目的是先回答"这事到底发生过没有"：观测期内一条都没有，A2-impl（epoch 列）就不必做。
    GOVERNANCE_LEASE_TAKEN_OVER = "governance.lease_taken_over"


# ============================================================
# Token 口径（token 用量归因 v1，阶段 0「口径正名」）
# ============================================================
# 一个 token 数值脱离口径就没有意义。本库同时存在两个正交的 token 口径，实测相差
# 5~25 倍（同一批 agent：117,800 vs 632,504 … 127,089 vs 3,236,088）。把它们相加、
# 并列、或塞进同一个"总 token"，就是本仓刚在时间戳上栽过的同类事故——混口径。
# 规格见 docs/token-attribution-v1-design.md §0.2 / §1.1。


class TokenMetric(enum.StrEnum):
    """token 数值的口径 —— 归因层的一等维度，与覆盖率并列。

    只有这两个成员，因为只有这两个口径在回答"用量"问题。取值语义：

    * ``USAGE_SUM``：一份 transcript 内按 ``requestId`` 分组、每组取最后一条 usage
      快照、再跨组累加的四层 token。回答"这段工作一共用掉多少"。
    * ``CTX_LAST``：最后一条 assistant 消息的四字段和，是一个**瞬时上下文水位快照**，
      不是消耗量。回答"这个 agent 结束时上下文有多满"。

    两者**永不相加**。
    """

    USAGE_SUM = "usage_sum"
    CTX_LAST = "ctx_last"


# 第三个已存在的 token 口径：上下文水位（``agents.ctx_tokens`` / ``ctx_pct``，由
# ``agent_context.measure`` 产出，服务于 agent 复用治理）。它**刻意不是 TokenMetric
# 成员**——TokenMetric 覆盖的是"用量归因"这一个问题域，而水位口径与用量无关（§1.1）。
# 但它仍需一个可标注的名字：呈现面上任何 token 数值都必须挂口径，包括不参与归因的。
# 三个口径互不相加。
CTX_WATERMARK_METRIC = "ctx_watermark"


def ctx_tier_of(ctx_tokens: int | None) -> str | None:
    """The reuse tier of a measured context size (hook_core.watermark_tier); None when not measured.

    "reuse" / "small_only" / "handoff". Every surface showing a watermark gets the
    tier from here, so the two thresholds stay in hook_core alone: the Dashboard
    colours by the tier and holds no number of its own.
    """
    return watermark_tier(ctx_tokens) if ctx_tokens is not None else None


# Provider activity counters have their own scope and cannot be merged with
# attributed request usage or context measurements.
NATIVE_ACTIVITY_METRIC = "native_activity"

# 全部合法口径标签 —— 呈现面标注与机检（I13）共用的封闭集合。
TOKEN_METRIC_LABELS: frozenset[str] = frozenset(
    {TokenMetric.USAGE_SUM.value, TokenMetric.CTX_LAST.value, CTX_WATERMARK_METRIC, NATIVE_ACTIVITY_METRIC}
)

# 口径 → (中文短名, 产出者, 一句话定义)。呈现面的口径徽标与页脚说明取自这里，
# 避免同一段解释在页面、文档、注释里各写一版然后各自漂移。
TOKEN_METRIC_SPECS: dict[str, tuple[str, str, str]] = {
    TokenMetric.USAGE_SUM.value: (
        "用量累加",
        "services/token_attribution.parse_transcript_usage → agents 五列",
        "按 requestId 分组取末条快照后跨组累加的四层 token；回答一共用掉多少。",
    ),
    TokenMetric.CTX_LAST.value: (
        "末轮上下文水位",
        "hooks/hook_core.last_assistant_ctx_tokens（经 api/workflow_ingest）→ workflow_agents.tokens",
        "最后一条 assistant 消息的四字段和；是瞬时水位快照，不是消耗量。",
    ),
    CTX_WATERMARK_METRIC: (
        "上下文水位（复用治理）",
        "api/agent_context.measure → agents.ctx_tokens / ctx_pct",
        "agent 当前占了多少上下文；服务于复用决策，与用量归因无关。",
    ),
    NATIVE_ACTIVITY_METRIC: (
        "原生活动 Token 样本",
        "Codex profile/local JSONL → PlanUsageSnapshot.activity_tokens（按 source 隔离）",
        "原生历史汇总或绑定后本机日志累计样本；不承诺跨设备账号全量，不等于计价账本或上下文水位。",
    ),
}

# token 用量的四层 —— "总量"实测 95.6% 是 cache_read，只报总量等于只报缓存读取量，
# 跨模型/跨派工路径的比较会被系统性带偏。因此四层必须始终可分列（§1.2）。
TOKEN_LAYERS: tuple[str, ...] = (
    "input_tokens",
    "output_tokens",
    "cache_creation_tokens",
    "cache_read_tokens",
)

# 四层之外还有一个**子集层**：它落在某个四层成员之内，因此**永不参与求和**。
# 键 = 子集层列名，值 = 它所属的那个四层成员。为什么要显式声明这层归属关系：一个
# "看起来像第五层"的列摆在四层旁边，早晚会被某个求和顺手加进去，而加进去之后
# 得到的数没有任何办法被证伪（它只是偏大，不会报错）。声明在类型层，机检才拦得住。
TOKEN_SUBSET_LAYERS: dict[str, str] = {
    # Codex 的 reasoning token 已经计在 output_tokens 里，单独报是为了看清"思考"
    # 占了多少输出，不是为了再加一遍（r5 §6.4）。
    "reasoning_output_tokens": "output_tokens",
}


class HarnessId(enum.StrEnum):
    """承载这次会话的宿主 CLI —— ``agents.harness`` 的取值。

    列为 NULL 表示**未标注**，不等于 ``claude-code``：本库在 Codex 接入之前写下的
    每一行都没有这个维度。历史行只按**认得出的证据**补标（按用户 2026-09-30 的裁定，
    证据规则的唯一出处是 ``services.attribution_marks.infer_harness``，由
    ``aiteam attribution repair`` 执行）；认不出的仍为 NULL，不整桶回填成
    "claude-code"——那是给历史行编造判断。no-data 与具体取值必须分得开（同
    ``tokens_source`` 的纪律）。

    新行的判据只认 hook 入口：每个宿主有自己的入口脚本，Codex 入口在载荷里写
    ``harness=codex``，CC 入口 ``send_event.py`` 不写，服务端据此把 CC 事件建的行
    标成 ``claude-code``。**不嗅探环境**：hook 与 MCP 是两个进程、两条链路，各判
    各的（r5 §4.1）。
    """

    CLAUDE_CODE = "claude-code"
    CODEX = "codex"


class LayerState(enum.StrEnum):
    """某个 token 层在某个 harness 上**能不能被测到** —— 呈现面的三态。

    存在的理由是：0 有三种完全不同的含义，而呈现面上它们长得一模一样。

    * ``AVAILABLE`` —— 源头有这个字段，测出来的数就是真数。0 就是真的 0。
    * ``ABSENT_AT_SOURCE`` —— 源头根本没有这一层，问题不适用。呈现面必须画
      ``—`` 而不是 0：画 0 等于宣称"测过了，结果是零"。
    * ``WIRE_PRESENT_UNVERIFIED`` —— 协议字段在、但本库从未见过非零值，无法区分
      "确实一直是 0"与"上游压根没填"。呈现面必须标注未验证，不得当作已定真的 0。

    最后一态不是过度设计：Codex 的 ``cache_write_input_tokens`` 自 0.145 起在线上，
    本机实测恒 0，而同批的 provider 全非官方 —— 恒 0 可能是 provider 行为，也可能
    是该层就没被写过，两者当前不可分辨（r5 §6.4 / ⑬ 风险 11）。
    """

    AVAILABLE = "available"
    ABSENT_AT_SOURCE = "absent_at_source"
    WIRE_PRESENT_UNVERIFIED = "wire_present_unverified"


# (harness, layer) -> LayerState —— 覆盖 HarnessId x (TOKEN_LAYERS + 子集层)，无空格。
# 空格 = 某个 harness 的某一层没人回答过"能不能测"，而呈现面照样会给它画一个 0。
# I12 对这张表做满覆盖机检，并要求 wire_present_unverified 格在双语 i18n 里都有对应
# 文案 —— 没有文案的未验证态，在页面上与已定真的 0 无从区分。用户裁定不上页面的格
# 点名在 scripts/usage_surface.py 的 UNVERIFIED_OFF_PAGE。
LAYER_AVAILABILITY: dict[tuple[str, str], LayerState] = {
    # CC：四层俱全，reasoning 不单独上报（混在 output 里，源头没有这个字段）。
    (HarnessId.CLAUDE_CODE, "input_tokens"): LayerState.AVAILABLE,
    (HarnessId.CLAUDE_CODE, "output_tokens"): LayerState.AVAILABLE,
    (HarnessId.CLAUDE_CODE, "cache_creation_tokens"): LayerState.AVAILABLE,
    (HarnessId.CLAUDE_CODE, "cache_read_tokens"): LayerState.AVAILABLE,
    (HarnessId.CLAUDE_CODE, "reasoning_output_tokens"): LayerState.ABSENT_AT_SOURCE,
    # Codex：三层去重叠后可直接对应；cache_creation 是那个"线上有、从未见过非零"
    # 的层（r5 §6.4）；reasoning 有独立字段，但它是 output 的子集，不求和。
    (HarnessId.CODEX, "input_tokens"): LayerState.AVAILABLE,
    (HarnessId.CODEX, "output_tokens"): LayerState.AVAILABLE,
    (HarnessId.CODEX, "cache_creation_tokens"): LayerState.WIRE_PRESENT_UNVERIFIED,
    (HarnessId.CODEX, "cache_read_tokens"): LayerState.AVAILABLE,
    (HarnessId.CODEX, "reasoning_output_tokens"): LayerState.AVAILABLE,
}

# hook 侧"跑了但没送到"的告警码 —— ``system.warn`` 的 code 取值。
# 这一档静默失败在 stderr 之外没有任何痕迹，而 Codex 下 hook 子进程的 stderr 去向
# 不明；实测形态是 POST 超时（不是 URLError），丢的是**唯一一次采样**，事后不可
# 重建。所以它必须有一个具名的、可被机检和哨兵共同引用的码（r5 ⑬ 防线 14b）。
HOOK_POST_LOSS = "hook_post_loss"


class TokenSource(enum.StrEnum):
    """``agents.tokens_source`` 的取值 —— 这一行的 token 数是怎么来的。

    列为 NULL 表示**尚未采集**，既不是 transcript 定真也不是别名兜底——no-data 与
    zero 必须分得开（§2.6）。
    """

    TRANSCRIPT = "transcript"  # 从 transcript 逐行解析定真
    ALIAS_FALLBACK = "alias_fallback"  # transcript 已灭失，读侧按别名台账兜底推得
    # Codex 侧两个来源。分开记而不是并成一个 "codex"：rollout 是逐行原件（可复算），
    # state_5 是宿主自己维护的镜像（继承其一切幻影与导入基线污染，只作一致性检查
    # 不作真值，r5 §6.1）。事后要判"这个数信不信得过"，全靠这一列分得开。
    CODEX_ROLLOUT = "codex_rollout"  # 从 Codex rollout 原件逐行解析定真
    CODEX_STATE_DB = "codex_state_db"  # 取自 Codex state 库的镜像值（降级来源）


class AttributionScope(enum.StrEnum):
    """一次归因查询问的是"哪一段工作"。

    前四档沿归因链自上而下（§2.1），每一档的分母都是**该档内的派工数**，不是
    "该档内已测到的派工数"——后者会让覆盖率恒等于 100%（§4.1）。

    ``TASK`` 是旁支而非第五级：task 边靠寄生在记账行为上采得（§2.4），实测覆盖率
    接近 0，与前四档不是一个量级的可信度，任何呈现都必须单独标注。
    """

    PROJECT = "project"
    SESSION = "session"
    WORKFLOW_RUN = "workflow_run"
    AGENT = "agent"
    TASK = "task"


class AttributionMethod(enum.StrEnum):
    """这一次归因的数是**怎么来的** —— 与 ``TokenSource`` 是行级/查询级的关系。

    ``TokenSource`` 记的是"agents 某一行的四层数从哪来"，随行持久化；本枚举记的是
    "这一次聚合查询整体走的是哪条路"，随查询结果返回。二者同名不同层，别混用。
    """

    TRANSCRIPT_PARSE = "transcript_parse"  # 由 transcript 逐行解析定真（usage_sum 正路）
    SELF_REPORT = "self_report"  # 采自 workflow JSON / journal 的自报值（ctx_last 正路）
    ALIAS_FALLBACK = "alias_fallback"  # transcript 已灭失，读侧按别名台账兜底
    CODEX_ROLLOUT_PARSE = "codex_rollout_parse"  # 由 Codex rollout 原件逐行解析定真
    CODEX_STATE_DB = "codex_state_db"  # 走 Codex state 库镜像（降级，非独立真值源）
    # 这次聚合里既有 CC transcript 定真的行，也有 Codex rollout 定真的行。两者都是
    # 一手来源、都不降级；单列出来是为了不让任何一个来源冒充全部。
    MIXED = "mixed"


class UnattributedReason(enum.StrEnum):
    """未归因不是一种状态，是几种，处置方式各不相同（§3.4）。

    这张表存在的唯一理由是**让"覆盖率 78%"变成一句可行动的话**——看的人应当据此
    知道剩下 22% 能不能救。所以"救不回来"与"还没去救"必须分开标，把前者并进后者
    会让这个枚举失去全部价值。

    前四个是 §3.4 的原表。后两个是具名扩展，因为 §3.4 那张表是按 usage_sum 的子
    agent 路径写的，硬套到另外两条路径上就会说谎：

    * ``SELF_REPORT_ABSENT`` —— ctx_last 侧的 ``workflow_agents.tokens`` 为 0 时，
      原因是那次 run 的 JSON 从头就没带遥测（数据源只有请求规格）。它不是
      ``NOT_YET_MEASURED``：没有任何"再跑一次采集"能把它补回来。
    * ``MULTI_TASK_UNSPLITTABLE`` —— agent 在多个 task 上都留过账时，它的四层数是
      **整个生命周期的一个合计**，没有逐区间用量可供按边的时间序切分。§2.4 定死
      这种情况如实计未归因，**禁止平均分摊**（分摊会造出无法证伪的数字）。

    ``BY_DESIGN`` 是 §3.4 的第四码，但它描述的是**工具调用级**（``agent_activities``
    52,119 条无 token 字段，是主动选择不采）。工具调用与派工不是同一个单位，所以它
    只作呈现面上的一行标签，**绝不进** :attr:`TokenAttribution.unattributed_reasons`
    ——那个 dict 与 ``dispatches_total`` 同单位，混进活动数就是混量纲。

    最后五个是 harness 维度带来的扩展。CC 那条路上"未归因"只有一种成因（transcript
    够不着），换一个宿主之后成因分叉成好几种，而它们的处置**方向相反**：
    ``SOURCE_LACKS_LAYER`` 与 ``THREAD_EPHEMERAL`` 是"本来就没有"，再跑一百次采集
    也不会变；``NO_ROLLOUT_UNKNOWN`` 是"本该有却没有"，是故障信号，要去查采集链。
    把这两类并成一个码，等于让一次真实的断流永远伪装成正常现象——这正是本枚举存在
    的理由（"救不回"与"还没去救"必须分开标）。
    """

    NO_TRANSCRIPT_PATH = "no_transcript_path"  # 行从未登记 transcript 路径（历史行，救不回）
    TRANSCRIPT_GONE = "transcript_gone"  # 路径有但文件已不在（随时间只增不减，救不回）
    # 文件在，只是还没跑过采集（可救）。Codex 行按线程 id 找原件，没有登记路径也算。
    NOT_YET_MEASURED = "not_yet_measured"
    BY_DESIGN = "by_design"  # 设计上不采集（工具调用级）——见类文档，不进 dict
    SELF_REPORT_ABSENT = "self_report_absent"  # ctx_last 侧自报值缺失（救不回）
    MULTI_TASK_UNSPLITTABLE = "multi_task_unsplittable"  # task 级切不开，如实计未归因
    # 源头不产这一层：把 harness x layer 的 absent_at_source 如实说出来（LAYER_AVAILABILITY）。
    SOURCE_LACKS_LAYER = "source_lacks_layer"  # 该 harness 的源头没有这一层，问题不适用
    # 线程结构性无痕：--ephemeral 两侧皆不落盘，实测证实（r5 §6.2）。这是"本来就没有"，
    # 与"曾经有过、后来找不到"必须分开——前者永远不可救，后者可能只是断流。
    THREAD_EPHEMERAL = "thread_ephemeral"  # 线程结构性不落盘（救不回，且不是故障）
    # 间歇性无痕：本机曾断流约 40 天后恢复，成因未定、可能复发。断流期数据不可重建，
    # 但它是故障不是设计 —— 与上一码混写会让一次真实的采集断链被当成正常现象。
    NO_ROLLOUT_UNKNOWN = "no_rollout_unknown"  # 应落盘却没有，成因未定（救不回，属故障）
    # 系统线程（guardian / compact / memories 抽取 / root 背景 / 定时自动化）：
    # 不建队、不占容器、token 不可测。计入未归因而不是从分母里删掉——删掉分母就会
    # 让覆盖率虚高，而这些线程确实消耗了额度。
    SYSTEM_THREAD = "system_thread"  # 系统线程，token 结构性不可测
    # 派工边三级来源链全失落：子 agent 身份在（hook 给的），但"是哪次派工叫起来的"
    # 解不出来。故意不加 UNIQUE 就是为了让这种行照常入库（r5 §4.3 / §6.2）。
    DISPATCH_EDGE_UNRESOLVED = "dispatch_edge_unresolved"  # 派工边未解，行在但边缺
    # 以下五个来自 2026-09-30 归因梳理（报告 c20b37a8 W3）：原先这些行全被归进
    # not_yet_measured（"跑一次回采就能补上"），而多数并不是回采补得上的。
    # 这个宿主本库还没有用量解析器（claude-code 与 codex 都有）。文件在，只是读不了；
    # 有了解析器就可救，所以不是 transcript_gone。
    HARNESS_UNSUPPORTED = "harness_unsupported"
    # rollout 不在登记的路径上，但在宿主的归档目录里找得到（Codex 的
    # archived_sessions）。它没有灭失，不能标 transcript_gone；Codex 回采会改指
    # 归档原件并补上用量。
    TRANSCRIPT_ARCHIVED = "transcript_archived"
    # 这次派工还在跑（行是 busy，或 30 分钟内还有活动记录）。还没到该测的时候，既不是
    # 缺口也不该让人去跑回采——回采会把中途值冻成已测量。
    IN_FLIGHT = "in_flight"
    # transcript 里只有宿主本地生成的合成错误行（限流、服务端错误等，model 为
    # "<synthetic>"），没有一次计费调用。算"未测到"，不算测得 0：记成 0 会把
    # "被限流"伪装成"跑了但没花钱"（按用户裁定 P-3）。
    API_ERROR_ONLY = "api_error_only"
    # 没有任何一次回复的用量记录：CC transcript 里一条 assistant 行都没有，或 Codex
    # 解析器确认 rollout 里没有用量事件。agent 在首个回复前就结束了（被 kill 或中断），
    # 那次没答完的请求用了多少无从得知 —— 没有数据，不是 0，也没有回采能补。
    NO_USAGE_LINES = "no_usage_lines"
    # 已结束且按线程 id 搜遍 sessions/归档仍无原件，也没有登记路径可供追查。
    # 只说明本次查无原件，不能推断零用量或结构性不落盘。
    CODEX_ROLLOUT_NOT_FOUND = "codex_rollout_not_found"


# 拒测仍保留解析器原始静态码；限制长度/字符，禁止把异常消息或正文写成结论。
CODEX_PARSER_REJECTED_PREFIX = "codex_parser_rejected:"
CodexParserRejection = Annotated[
    str,
    Field(pattern=r"^codex_parser_rejected:[a-z][a-z0-9_]{0,63}$", max_length=len(CODEX_PARSER_REJECTED_PREFIX) + 64),
]
UsageUnmeasurable = UnattributedReason | CodexParserRejection


class AttributionExclusion(enum.StrEnum):
    """``agents.attribution_exclusion`` 的取值 —— 这一行为什么不计入任何用量统计。

    用户于 2026-09-30 裁定用量归因「全部显示真实修正后的数据」：不是真实派工/会话的
    行不删（agents 表是审计留痕，token 归因也写在行上），打标后统计一律排除，覆盖率
    报告同层写明排除了多少行。只收**证据确凿**的两类；认不准的行留在分母里如实算未归因——
    把说不清的行移出分母，覆盖率就会被悄悄做好看（R2）。
    """

    # ``claude --resume`` 启动时 CC 先用一个一次性会话 id 发 SessionStart，于是建出一个
    # Leader 行与容器队；随后事件都改用被续上的对话 id。这一行没有 transcript、没有
    # 一次工具调用，不是一个会话。
    RESUME_SHELL = "resume_shell"
    # 与另一行指向同一份 transcript 的 Leader 行。transcript 是累计文件，一份只能由
    # 一行代表；其余行再计一次就是重复计（历史上 4 份 transcript 两行都有账，output
    # 多算 19%）。
    DUPLICATE_TRANSCRIPT = "duplicate_transcript"


class CoverageNote(enum.StrEnum):
    """覆盖率矩阵每行、每一跳该怎么读，以键给出；含义写在每个成员旁。

    读者是 ``usage_attribution`` 工具与 ``/api/usage/coverage`` 的调用方。原先渲染这些
    说明的页面已撤（docs/token-attribution-v1-design.md 开头），文字不再另存一份。
    """

    SUBAGENT_DENOMINATOR = "subagent_denominator"  # 分母是登记过的派工行；早期同名重派会合并，历史分母偏小
    LEADER_SEPARATE = "leader_separate"  # 主会话用量远超全部子 agent 之和，单列、不合并
    WORKFLOW_SELF_REPORT = "workflow_self_report"  # 另一个口径，不能与上面的行相加；缺失的自报值补不回来
    TOOL_CALL_NOT_COLLECTED = "tool_call_not_collected"  # 设计上不采集；params: activities
    HOP_SESSION = "hop_session"  # 会话由 transcript 路径推出
    HOP_PROJECT = "hop_project"  # 项目由派工的团队带入
    HOP_WORKFLOW = "hop_workflow"  # 分母只含 workflow 派出的子 agent
    HOP_TRANSCRIPT = "hop_transcript"  # 登记过 transcript 路径，回采的前提
    HOP_TASK = "hop_task"  # 记账时顺带写下的边；task 级归因不会高于它


class TokenAttribution(BaseModel):
    """一次归因查询的完整答案 —— 数值与其分母、口径同生共死。

    没有 ``total`` 这个字段，也没有任何方法返回它。调用方要渲染数值，就必须同时
    拿到 ``dispatches_total`` 与 ``metric`` —— 分母和口径是数据的一部分，不是可选
    的装饰。这条**必须落在类型层**：页面标注是软约束，三个月后的自己会忽略它
    （§2.5，此结构由 I13 机检钉住）。

    **为什么没有合计字段**：实测四层里 ``cache_read`` 占 95.6%，任何"总量"实际上
    是"缓存读取量"的同义词；只报总量会让跨模型、跨派工路径的比较被系统性带偏
    （§1.2）。四层必须始终可分列，合计要算由调用方自己负责并自己承担解释责任。

    **口径（metric）无默认值**是刻意的：不标注口径就构造不出对象。本库同时存在
    ``usage_sum``（用量累加）与 ``ctx_last``（末轮上下文水位）两个正交口径，实测
    差 5~25 倍；把它们相加或并列，就是本仓刚在时间戳上栽过的同类事故（§0.2 / R1）。
    本结构两种口径都能承载，**判断依据永远是 metric 字段本身**，不是字段名。

    不变量（有契约测试钉住，见 tests/unit/test_token_attribution_contract.py）：

    * 不存在 ``total`` / ``total_tokens`` 字段或属性；
    * ``dispatches_attributed`` + Σ``unattributed_reasons`` == ``dispatches_total``；
    * ``unattributed_reasons`` 的单位是**派工数**，与分母同单位。
    """

    model_config = {"frozen": True}

    scope: AttributionScope  # project / session / workflow_run / agent / task
    scope_id: str
    metric: TokenMetric  # usage_sum | ctx_last —— 强制标注，无默认值
    input_tokens: int  # 四层分列，不提供合计字段
    output_tokens: int
    cache_creation_tokens: int
    cache_read_tokens: int
    dispatches_attributed: int  # 分子：本 scope 内已测到用量的派工数
    dispatches_total: int  # 分母：本 scope 内的派工总数
    unattributed_reasons: dict[str, int]  # 未归因派工按原因分类计数（§3.4）
    measured_window: tuple[datetime, datetime] | None
    method: AttributionMethod  # transcript_parse | self_report | alias_fallback


class DispatchPopulation(enum.StrEnum):
    """派工路径 —— 覆盖率矩阵的行（§5.2），也是聚合查询的必填维度之一。

    为什么它必须是查询维度而不是事后分组：三条路径的量级差着数量级（实测单个
    Leader 会话 8.5 亿 token，远超全部子 agent 之和），混进一个排行榜里子 agent
    的归因结果会被彻底淹没。§3.3 因此定死"主会话与子 agent 必须分列呈现，且默认
    不合并" —— 把它做成必填参数，合并就得先显式发起两次查询再自己动手加，加的人
    要自己承担这个动作。
    """

    SUBAGENT = "subagent"  # agents 表 role != 'leader' —— 派工（usage_sum）
    LEADER_SESSION = "leader_session"  # agents 表 role == 'leader' —— 主会话（usage_sum）
    WORKFLOW_SELF_REPORT = "workflow_self_report"  # workflow_agents 自报（ctx_last，仅覆盖率）
    TOOL_CALL = "tool_call"  # agent_activities 工具调用级 —— 设计上不采集（§3.2）


class UsageCoverageRow(BaseModel):
    """覆盖率矩阵的一行 —— 分子、分母、口径，**刻意零 token 数值字段**。

    §4.3 与 §5.2 那两张表本来就是覆盖率表：列是"派工数 / 已测量 / 覆盖率 / 口径"，
    没有一列是 token 数。这一点让 ``ctx_last`` 路径也能如实上表——它的四层分解从
    未被保存过（``workflow_agents.tokens`` 在 ingest 时已是四字段之和），进不了
    :class:`TokenAttribution`，但它的分子分母是实打实的。

    ``dispatches_total`` / ``dispatches_attributed`` 可为 None，专给"设计上不采集"
    那一行用：**空白会被读成 bug，0 会被读成"真的一次都没有"**，而事实是这个问题
    在这条路径上不适用（§5.2：「设计上不采集」是一个正式取值，不是空白）。
    """

    path: DispatchPopulation
    metric: str  # TokenMetric 取值 或 ""（该路径不产出用量数值）
    dispatches_total: int | None
    dispatches_attributed: int | None
    unattributed_reasons: dict[str, int] = Field(default_factory=dict)
    # 这一行该怎么读（CoverageNote）与它的参数。
    note_key: CoverageNote
    note_params: dict[str, int | str] = Field(default_factory=dict)
    # 这一行是哪个 harness 的。None = 该桶里的行没有标注 harness（历史行），**不是
    # claude-code**：分列呈现的意义在于"这两列数是同一个源头产出的"，把未标注的行
    # 塞进 claude-code 桶会让那一桶的分母掺进无从核实的行。两个 harness 的覆盖率
    # 必须分列同屏、禁止相加（r5 §6.6 两桶口径）。
    harness: HarnessId | None = None


class EdgeCoverage(BaseModel):
    """归因链上一跳的可解析率 C_hop（§4.1）。

    端到端覆盖率是各跳的乘积，用一个标量表达会掩盖真正的瓶颈——实测瓶颈不在
    token 采集而在 ``agent→task`` 这一跳（0.8%），只看总覆盖率永远看不出来。
    """

    edge: str  # 如 "agent->session"
    resolvable: int  # 分子：该边可解析的行数
    required: int  # 分母：需要该边的行数
    note_key: CoverageNote
    # 这一跳统计的是哪个 harness 的行（None = 未标注）。各跳与矩阵一样按 harness
    # 分开算：Codex 行进 CC 的分母，两边的可解析率都会失真。
    harness: HarnessId | None = None


class UsageCoverageReport(BaseModel):
    """覆盖率向量的完整答案。

    刻意**不含任何 token 数值**：本结构回答"测到了多少比例"，token 值一律走
    :class:`TokenAttribution`（那里每个数字都自带分母）。因此它不进
    ``scripts/usage_surface.py`` 的 PY_SURFACES —— 那张注册表管的是 token 呈现面，
    而这里一个 token 字段都没有。

    ``rows`` 刻意不提供合计行：``usage_sum`` 与 ``ctx_last`` 两个口径实测差 5~25 倍，
    任何跨行合计都是混口径（§0.2 / §5.2）。
    """

    rows: list[UsageCoverageRow]
    hops: list[EdgeCoverage]
    window: tuple[datetime, datetime] | None  # 按 created_at 落窗，不是 tokens_measured_at
    # 本窗口内因 attribution_exclusion 被排除出全部统计的行数，按排除原因分，与分子分母
    # 同层给出：排除是修正，不是藏起来，看的人必须能追溯。
    excluded_rows: dict[str, int] = Field(default_factory=dict)
    generated_at: datetime = Field(default_factory=utc_now)


# ============================================================
# Data models
# ============================================================


def _new_id() -> str:
    """A new row id: random, or reproducible under an operation context (aiteam.ids)."""
    return new_id()


class Project(BaseModel):
    """Project data model."""

    id: str = Field(default_factory=_new_id)
    name: str
    root_path: str = ""
    description: str = ""
    config: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class Phase(BaseModel):
    """Phase data model — execution phase under a Project."""

    id: str = Field(default_factory=_new_id)
    project_id: str
    name: str
    description: str = ""
    status: PhaseStatus = PhaseStatus.PLANNING
    order: int = 0
    config: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class Team(BaseModel):
    """Team data model."""

    id: str = Field(default_factory=_new_id)
    # The node whose session wrote the row (multi-host sync); empty: not recorded.
    origin_node: str = ""
    name: str
    mode: OrchestrationMode = OrchestrationMode.COORDINATE
    project_id: str | None = None
    leader_agent_id: str | None = None  # Leader agent for this team
    status: TeamStatus = TeamStatus.ACTIVE
    summary: str = ""  # One-line summary after team completion
    config: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
    completed_at: datetime | None = None
    # 拥有此容器队的 CC 进程。**派生字段，不落库**：由 API 在响应时解析，供展示层
    # 把同一进程的历史 + 当前容器队合成一组。证不出来就是 None（绝不猜），非容器
    # 队恒为 None。
    cc_pid: int | None = None


class Agent(BaseModel):
    """Agent data model."""

    id: str = Field(default_factory=_new_id)
    # The node whose session wrote the row (multi-host sync); empty: not recorded.
    origin_node: str = ""
    team_id: str
    name: str
    role: str
    system_prompt: str = ""
    # 模型未知即留空（展示为 --）：默认烘焙具体型号曾在四层（此处/ORM 列默认/
    # to_pydantic 读注入/工具参数）反复冒出误导展示，真实值由 transcript 尾读
    # (Leader)/wf 终态(workflow agent)回填。
    model: str = ""
    status: AgentStatus = AgentStatus.WAITING
    config: dict[str, Any] = Field(default_factory=dict)
    source: str = "api"  # "api" = registered via CLAUDE.md, "hook" = auto-captured by hooks
    session_id: str | None = None  # Associated CC session ID
    cc_tool_use_id: str | None = None  # Associated CC internal agent ID
    current_task: str | None = None  # Currently executing task/activity description
    project_id: str | None = None
    current_phase_id: str | None = None
    trust_score: float = Field(default=0.5, ge=0.0, le=1.0)
    created_at: datetime = Field(default_factory=utc_now)
    last_active_at: datetime | None = None
    # Agent reuse governance P1 (batch 1B): sub-agent context watermark ledger.
    # Populated from the sub-agent transcript on SubagentStop + reaper backfill;
    # reuse_domain is provisioned for the P2 decision layer (not written in P1).
    # See docs/agent-reuse-design.md section 4.
    # 口径: CTX_WATERMARK_METRIC（上下文水位，不参与用量归因，与下面四层不相加）
    ctx_tokens: int | None = None  # last measured context token total (D1 formula)
    ctx_window: int | None = None  # detected window size (e.g. 1_000_000)
    ctx_pct: float | None = None  # ctx_tokens / ctx_window * 100
    transcript_path: str | None = None  # sub-agent transcript pointer (resume/re-read anchor)
    ctx_measured_at: datetime | None = None  # when the watermark was last measured
    reuse_domain: str | None = None  # most-recent task domain tag (P2 decision layer)
    # 口径: TokenMetric.USAGE_SUM（用量累加，四层分列）。与上面的 ctx_* 水位是两回事，
    # 两者不相加。None = 尚未采集到，不等于 0 —— no-data 与 zero 必须分得开。
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_creation_tokens: int | None = None
    cache_read_tokens: int | None = None
    tokens_measured_at: datetime | None = None
    # 这一行的四层数是怎么来的：transcript 定真 / 别名兜底。None = 未采集。
    # 只做审计溯源，不参与任何计算（§2.6 本设计新增的唯一一列）。
    tokens_source: TokenSource | None = None
    # 口径: TokenMetric.USAGE_SUM 的**子集层**（TOKEN_SUBSET_LAYERS）——它已经计在
    # output_tokens 里，**永不与四层相加**。None = 未采集（CC 侧源头没有这一层）。
    reasoning_output_tokens: int | None = None
    # ── harness 维度（r5 §4.4）。四列全部 nullable、无 UNIQUE、无 DATETIME ──
    # 观测字段一律默认留空：未知就空着由观测回填，不补猜测值。历史行的 harness 为
    # NULL 表示"当时没有这个维度"，不是 claude-code；只有证据认得出来源的才由维护
    # 脚本补标（见 HarnessId）。
    harness: HarnessId | None = None  # 承载会话的宿主 CLI（claude-code / codex）
    # 承载**内核**的版本，只取 session_meta.cli_version / state 库同名字段。刻意不
    # 从 `codex --version` 取：那报的是 PATH 上的 standalone 二进制，与承载内核实测
    # 不是同一个版本（r5 ⑫ I-CDX-R8(a)）。
    harness_version: str | None = None
    # Codex 主线程自己的进程所用的 Codex home（它的 hook 上报的绝对路径）。点名唤醒往
    # 这一份里排队：API 进程环境里的 CODEX_HOME 可以是另一份。旧适配器不报，留空。
    codex_home_dir: str | None = None
    # Codex Leader 的本机承载进程。启动标记只用于相等比较，Darwin 用固定的 p_start，
    # Linux 用从本次开机到进程启动的秒数。
    # 旧适配器或本机无法确认承载者时，两列均为空。
    codex_host_pid: int | None = None
    codex_host_started_at: float | None = None
    # 派工边：把这一行的子 agent 身份接回"是哪一次派工调用叫起来的"。**刻意不加
    # UNIQUE**——三级来源链可能全失落，也可能重名，加了唯一约束会在
    # DISPATCH_EDGE_UNRESOLVED 批量出现时把入库整个打死（r5 §4.3 明令）。
    dispatch_call_id: str | None = None
    # ── 用量归因的行级标记（按用户 2026-09-30 的裁定「全部显示真实修正后的数据」）──
    # 这一行不是一次真实的派工/会话，所有用量统计一律排除；行本身不删（agents 表是
    # 审计留痕）。None = 正常计入。取值见 AttributionExclusion，判定规则的唯一出处是
    # services.attribution_marks，由 aiteam attribution repair 写入。
    attribution_exclusion: AttributionExclusion | None = None
    # 被排除的重复行由哪一行代表（同一份 transcript 的代表行 id）；空壳行为 None。
    attribution_exclusion_of: str | None = None
    # 这一行是真实派工，但本次查验没有得到用量：只有合成错误行（api_error_only）、
    # 无回复用量事件（no_usage_lines），或 Codex 拒测（codex_parser_rejected:<静态原因码>）、
    # 查无原件且无登记路径（codex_rollout_not_found）。只对已结束的行写
    # （usage_coverage.is_in_flight），真实测到用量时清空；None = 尚无结论。
    # 这些只记录观察结论，不代表零用量或永久不可恢复。与 attribution_exclusion 不同：
    # 这一行留在分母里，如实算未归因。
    usage_unmeasurable: UsageUnmeasurable | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def ctx_tier(self) -> str | None:
        """Reuse tier of ctx_tokens (``ctx_tier_of``); output only, never stored."""
        return ctx_tier_of(self.ctx_tokens)


class TaskWaitingOn(BaseModel):
    """A human or agent decision needed before this task can proceed."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["user", "agent"]
    target_id: SingleLineText = ""
    reason: SingleLineText = Field(min_length=1, max_length=2000)


class Task(BaseModel):
    """Task data model."""

    id: str = Field(default_factory=_new_id)
    team_id: str | None = None
    title: str
    description: str = ""
    status: TaskStatus = TaskStatus.PENDING
    assigned_to: str | None = None
    result: str | None = None
    parent_id: str | None = None
    project_id: str | None = None
    depends_on: list[str] = Field(default_factory=list)
    depth: int = 0
    order: int = 0
    template_id: str | None = None
    priority: TaskPriority = TaskPriority.MEDIUM
    horizon: TaskHorizon = TaskHorizon.SHORT
    tags: list[str] = Field(default_factory=list)
    config: dict[str, Any] = Field(default_factory=dict)
    waiting_on: TaskWaitingOn | None = None
    block_reason: Literal["dependency", "manual", "waiting"] | None = None
    status_note: str = ""
    revision: int = Field(default=0, ge=0)
    # CC 原生任务的 id（TaskCompleted 载荷的 task_id）。只有镜像进来的行才有值，
    # 是镜像的幂等键——同一个 CC 任务重复完成不会建第二行。镜像方 cc_task_bridge
    # 已退役，历史行与幂等逻辑保留。
    cc_task_id: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
    started_at: datetime | None = None
    completed_at: datetime | None = None

    @model_validator(mode="before")
    @classmethod
    def read_management_fields(cls, value: object) -> object:
        """Project the independent management record without touching frozen memo."""
        if not isinstance(value, dict):
            return value
        config = value.get("config")
        management = config.get("task_management") if isinstance(config, dict) else None
        if not isinstance(management, dict):
            return value
        data = dict(value)
        for field in ("waiting_on", "block_reason", "status_note", "revision"):
            if field not in data and field in management:
                data[field] = management[field]
        return data


class Memory(BaseModel):
    """Memory data model.

    方向层（记忆系统 v2 P1）：低频·高价值密度·跨任务长寿命的偏好/纠正/约束/
    设计意图。scope 语义 global/project/user；矛盾/更新时用 supersedes 置旧条失效
    （Zep 失效语义，不删除）。source_refs 回指 memo/report/meeting id（④溯源）。
    """

    id: str = Field(default_factory=_new_id)
    scope: MemoryScope
    scope_id: str
    content: str
    # preference(偏好) / directive(指令·工作方式) / constraint(约束) / design(设计意图)
    kind: str = "preference"
    metadata: dict[str, Any] = Field(default_factory=dict)
    source_refs: list[str] = Field(default_factory=list)  # ④ 溯源：memo/report/meeting id
    invalid_at: datetime | None = None  # ① 失效轴（NULL=有效）
    invalidated_by: str | None = None  # 取代者 memory id
    created_at: datetime = Field(default_factory=utc_now)
    accessed_at: datetime = Field(default_factory=utc_now)


# 写入口接受的 memo 类型（REST、MCP、整理 merge 三处都按它校验）。只校验写入，读路径
# 不校验：memo 的 type 会原样拼进子 agent 注入，自由文本能伪造出整段章节。
MemoType = Literal["progress", "decision", "issue", "summary"]


class TaskMemo(BaseModel):
    """情景层 task memo（记忆系统 v2 P0：从 tasks.config JSON 数组升为独立表）。

    行级真 ID（可被 knowledge_links 引用）+ 失效轴（invalid_at/invalidated_by，
    Zep 失效语义：矛盾时置失效不删除）。写入接口保持兼容，字段对齐设计 §2。
    """

    id: str = Field(default_factory=_new_id)
    task_id: str
    project_id: str | None = None
    author: str = "leader"
    memo_type: str = "progress"  # progress / decision / issue / summary
    content: str
    scope_path: str = ""  # ② 路径作用域 /project/ecosystem/research
    quality_score: int | None = None  # ⑧ 质量分（NULL=未评，整理时补）
    invalid_at: datetime | None = None  # ① 失效轴（NULL=有效）
    invalidated_by: str | None = None  # 取代者 memo id
    meta: dict[str, Any] = Field(default_factory=dict)  # entities/topics（整理时补）
    created_at: datetime = Field(default_factory=utc_now)


# ── 任务墙摘要（digest，设计见 docs/task-wall-digest-design.md）──────────────────
# 一处计算（aiteam.loop.task_wall_engine.build_task_wall_digest），简报、压缩回注、
# task_list_project、loop 巡检与 Dashboard 共用同一份数。

# 动静的动作类型。created/started/closed 也可能来自任务行自己的时间戳（事件流
# 07-06 之前没有账）；blocked/reopened/failed 只来自状态变更事件；subtask 是子任务
# 的状态变更（子任务的 memo 直接算父任务的 memo）。
TaskActivityKind = Literal["created", "started", "blocked", "reopened", "failed", "closed", "memo", "subtask"]


class TaskActivityRecord(BaseModel):
    """一次落在任务上的工作动作：一条 memo，或一次状态变更（digest 的输入）。

    状态变更只取 ``task.updated`` 事件里 changes 含 status 的那些，状态取事件
    快照；``task.status_changed`` 事件的 entity_id 全空，不作数据源。子任务动作
    保留自身身份，并额外记给未关闭的直接父任务；父级状态副本的 source 是 subtask。
    """

    task_id: str
    at: datetime
    source: Literal["memo", "status", "subtask"]
    status: str = ""  # source=status/subtask：变更后的状态
    author: str = ""  # source=memo
    memo_type: str = ""  # source=memo


class DigestItem(BaseModel):
    """摘要里的一行任务：身份、动静与天数都在服务端算好。"""

    id: str
    project_id: str | None = None  # 任务所属项目；不属于任何项目的任务为空
    title: str
    status: str
    priority: str
    horizon: str
    created_at: datetime
    activity_at: datetime
    activity_kind: TaskActivityKind
    activity_memo_type: str = ""  # activity_kind=memo 时的 memo 类型
    activity_by: str = ""  # activity_kind=memo 时的作者
    idle_days: float  # 距最近一次动静的天数
    wall_days: float  # 上墙天数（距新建）
    stale: bool = False  # 进行中且超过停滞阈值没有动静
    blocked_days: float | None = None  # 阻塞的：进入阻塞至今天数
    waiting_on: TaskWaitingOn | None = None
    parent_id: str | None = None
    parent_title: str | None = None


class TaskWallDigest(BaseModel):
    """任务墙摘要：全墙统计 + 最近动静 + 待办最优先 + 中长期之首 + 卡住的。

    计数口径：当前项目每个任务（包含子任务）按 ID 计一次；未关 = pending / running /
    blocked / failed，completed 只进 completed_total 与 closed_7d。
    waiting_user 单列真实等待事项，包含子任务，并附父任务身份。
    它与跨项目的等用户列表（GET /api/task-wall/waiting-user）同一判据、同一构造
    （task_wall_engine.waiting_user_items），按任务自身那一行描述，不读动静记录。
    """

    project_id: str
    as_of: datetime
    open_total: int
    by_status: dict[str, int]
    by_horizon: dict[str, int]
    matrix: dict[str, dict[str, int]]  # 状态 → 期限 → 条数（只数未关）
    by_priority: dict[str, int]
    created_7d: int
    closed_7d: int
    completed_total: int
    stale_days: int
    stale_running: int
    dormant_days: int
    dormant_pending: int
    blocked_oldest_days: float | None = None
    recent: list[DigestItem]
    top: list[DigestItem]
    heads: dict[str, DigestItem]  # mid / long 各自排第一且不在 top 里的待办
    stuck: list[DigestItem]  # 阻塞、失败与停滞的进行中，全量
    waiting_user: list[DigestItem] = Field(default_factory=list)


class Event(BaseModel):
    """System event data model."""

    id: str = Field(default_factory=_new_id)
    # The node whose session wrote the row (multi-host sync); empty: not recorded.
    origin_node: str = ""
    type: EventType
    source: str
    data: dict[str, Any] = Field(default_factory=dict)
    timestamp: datetime = Field(default_factory=utc_now)
    # Enhanced event context (v0.9)
    entity_id: str | None = None    # ID of the primary entity involved (task/agent/team)
    entity_type: str | None = None  # Entity type: "task" / "agent" / "team" / "meeting"
    state_snapshot: dict[str, Any] | None = None  # Trimmed key fields at event time


class Meeting(BaseModel):
    """Meeting data model."""

    id: str = Field(default_factory=_new_id)
    team_id: str
    topic: str
    status: MeetingStatus = MeetingStatus.ACTIVE
    participants: list[str] = Field(default_factory=list)
    project_id: str | None = None
    meta_json: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)
    concluded_at: datetime | None = None


class MeetingMessage(BaseModel):
    """Meeting message data model."""

    id: str = Field(default_factory=_new_id)
    meeting_id: str
    agent_id: str
    agent_name: str
    content: str
    round_number: int = 1
    timestamp: datetime = Field(default_factory=utc_now)
    msg_metadata: dict[str, Any] = Field(default_factory=dict)  # audit: impersonation, actual_author, etc.


class AgentActivity(BaseModel):
    """Agent activity record — logs each agent tool call."""

    id: str = Field(default_factory=_new_id)
    # The node whose session wrote the row (multi-host sync); empty: not recorded.
    origin_node: str = ""
    agent_id: str
    session_id: str
    tool_name: str  # Tool name (Bash, Edit, Read, Agent, etc.)
    input_summary: str = ""  # Input summary (e.g. command, file path)
    output_summary: str = ""  # Output summary (truncated to 500 chars)
    timestamp: datetime = Field(default_factory=utc_now)
    # Tool call duration (ms): from PreToolUse arrival to completion arrival, so it
    # includes waiting for a permission prompt. The host's own duration_ms (pure
    # execution time) is used only to place the start when no PreToolUse was seen.
    duration_ms: int | None = None
    status: str = "completed"  # "running" | "completed" | "error"
    error: str | None = None  # Error message
    # 轮次身份。CC 的 hook 载荷里没有这个概念，故该列在 CC 行上恒为 NULL；Codex
    # 侧用它把"没有 agent_id 又不属于本会话主轮"的工具调用标出来，而不是默默挂到
    # Leader 头上（r5 §4.1 turn_attribution / §6.2）。
    turn_id: str | None = None
    # When a Codex call was seen to end: its completion's arrival, or the time the
    # host observed it for a redelivered one. None on CC rows (start + duration_ms).
    ended_at: datetime | None = None


class ActivityRow(BaseModel):
    """What one line of an activity table shows of an AgentActivity."""

    id: str
    agent_id: str
    tool_name: str
    input_summary: str
    timestamp: datetime
    duration_ms: int | None
    status: str


class CrossMessageType(enum.StrEnum):
    """Cross-project message type."""

    NOTIFICATION = "notification"
    REQUEST = "request"
    RESPONSE = "response"
    BROADCAST = "broadcast"


class CrossMessage(BaseModel):
    """Cross-project message — shared across all projects in the global DB."""

    id: str = Field(default_factory=_new_id)
    from_project_id: str
    from_project_dir: str
    to_project_id: str | None = None  # None means broadcast to all projects
    sender_name: str
    content: str
    message_type: CrossMessageType = CrossMessageType.NOTIFICATION
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)
    read_at: datetime | None = None


class LeaderBriefing(BaseModel):
    """Leader Briefing — pending decision items for user review."""

    id: str = Field(default_factory=_new_id)
    title: str
    description: str = ""
    options: str = ""  # A/B/C options description
    recommendation: str = ""  # Leader's suggested option
    urgency: str = "medium"  # high / medium / low
    # pending / resolved / dismissed / expired (pending for 14 days with no answer;
    # the row is kept, only the status changes)
    status: str = "pending"
    resolution: str = ""  # user's decision
    project_id: str = ""
    tags: list[str] = Field(default_factory=list)  # free-form, for filtering the queue
    created_at: datetime = Field(default_factory=utc_now)
    resolved_at: datetime | None = None


# ============================================================
# User notices (docs/user-notice-design.md)
# ============================================================


class NoticeKind(enum.StrEnum):
    """What a user-facing notice asks of the user; the colour follows from it."""

    STATUS = "status"  # plain information
    ACTION = "action"  # the user has to do something
    DECISION = "decision"  # the user has to choose
    BLOCKED = "blocked"  # a hook refused an operation
    DONE = "done"  # something finished


class NoticeSeverity(enum.StrEnum):
    """Ordering weight: block > action > info."""

    INFO = "info"
    ACTION = "action"
    BLOCK = "block"


class NoticeColor(enum.StrEnum):
    """Foreground colour of the notice body (the prefix always stays host grey)."""

    DEFAULT = "default"
    YELLOW = "yellow"
    RED = "red"
    GREEN = "green"


class NoticeStatus(enum.StrEnum):
    """Ledger state of one notice key."""

    ACTIVE = "active"
    CLEARED = "cleared"
    DISMISSED = "dismissed"
    SNOOZED = "snoozed"
    # Aged out without being resolved (an unregistered folder nobody came back
    # to). Kept, not deleted; a new hit revives it like a cleared one.
    EXPIRED = "expired"


class Notice(BaseModel):
    """One ledger row: a user-facing notice identified by its dedup key."""

    key: str
    catalog_id: str
    variant: str = ""
    params: dict[str, Any] = Field(default_factory=dict)
    project_id: str = ""
    session_id: str = ""
    # The only host whose sessions may be shown this row; "" means every host.
    # Set for host-specific findings (a release command, a host's own reader).
    host: Literal["", "cc", "codex"] = ""
    source: str = ""
    status: NoticeStatus = NoticeStatus.ACTIVE
    snoozed_until: datetime | None = None
    first_seen_at: datetime = Field(default_factory=utc_now)
    last_seen_at: datetime = Field(default_factory=utc_now)
    cleared_at: datetime | None = None


class NoticeDelivery(BaseModel):
    """One key given to one host session in one context (docs/user-notice-design.md §17.3).

    Unique per (key, host, session_id, context_gen). ``context_gen`` is the context
    the row was first given in; ``event``, ``channel_reliable``, ``language``,
    ``claimed_at`` and ``emitted_at`` describe its latest giving, ``confirmed_at``
    its delivery (never changed once set).
    """

    id: str = Field(default_factory=_new_id)
    key: str
    host: Literal["cc", "codex"]
    session_id: str
    context_gen: str = ""
    event: str
    channel_reliable: bool = True
    language: Literal["zh", "en"] = "en"
    claimed_at: datetime = Field(default_factory=utc_now)
    emitted_at: datetime | None = None
    confirmed_at: datetime | None = None
    refired_at: datetime | None = None
    lost_at: datetime | None = None


class PendingFacts(BaseModel):
    """What an exit hook knows locally and reports alongside a pending fetch."""

    entrypoint: str = ""
    # The Claude Code config folder this session runs from (CLAUDE_CONFIG_DIR or the
    # default); the API reads this session's files there (aiteam.api.cc_config_scope).
    # "" from Codex and from hooks older than this field.
    config_dir: str = Field(default="", max_length=4096)
    # Only the calling Codex hook can identify its current installation. Older hooks omit it.
    codex_home_dir: str = Field(default="", max_length=4096)
    # Renderer the Claude Code session's side forces over the ``tui`` setting
    # (screen-reader or flicker environment variables, the fullscreen crash
    # latch in Claude Code's global config); "" when the settings decide. Decides whether a
    # /clear line was visible.
    tui_env: Literal["", "fullscreen", "default"] = ""
    fallback_language: str = ""
    # Records the hook appended to its local notice file since the last import:
    # {"uuid", "kind": "emitted" | "local_notice" | "consent" | "notice_dismiss", ...}.
    local_records: list[dict[str, Any]] = Field(default_factory=list, max_length=500)
    # Delivery ids the hook has written to stdout since its last fetch.
    emitted: list[str] = Field(default_factory=list, max_length=500)


class PendingRequest(SurrogateTolerantBody):
    """Body of POST /api/notices/pending, sent by an exit hook."""

    host: Literal["cc", "codex"]
    event: str = Field(min_length=1, max_length=64)
    source: str = Field(default="", max_length=64)
    session_id: str = Field(default="", max_length=256)
    cwd: str = Field(default="", max_length=4096)
    project_id: str = Field(default="", max_length=64)
    reader: str = Field(default="", max_length=100)
    transcript_path: str = Field(default="", max_length=4096)
    # The session's current context generation (hook user_notice.context_gen); ""
    # from hooks older than it, and then per-context entries behave per session.
    context_gen: str = Field(default="", max_length=64)
    facts: PendingFacts = Field(default_factory=PendingFacts)
    codex_launch: dict[str, Any] | None = None
    codex_wake_id: str = Field(default="", max_length=36)
    codex_wake_proof: str = Field(default="", max_length=64)


class PendingResponse(BaseModel):
    """Rendered output for one exit: user lines (systemMessage) and model notes."""

    language: Literal["zh", "en"] = "en"
    project_id: str = ""  # API-resolved identity for hook audit attribution.
    user_text: str = ""
    model_text: str = ""
    delivery_ids: list[str] = Field(default_factory=list)
    codex_skip_wake_id: str = ""


class Report(BaseModel):
    """Research/analysis report — stored in database with project isolation."""

    id: str = Field(default_factory=_new_id)
    project_id: str = ""
    author: str = ""
    topic: str = ""
    report_type: str = "research"  # research / design / analysis / meeting-minutes
    date: str = ""  # YYYY-MM-DD
    content: str = ""
    task_id: str = ""
    team_id: str = ""
    created_at: datetime = Field(default_factory=utc_now)


class WorkflowRun(BaseModel):
    """Workflow 运行档案 — CC ultracode/Workflow 一次运行的可查询投影。

    定位：`wf_<id>.json` 富快照的「可重建缓存」，按自然键 `wf_id` UPSERT 单调推进
    （planned→running→completed / interrupted），绝不删行。审计轨仍走 events 表。
    """

    id: str = Field(default_factory=_new_id)
    # The node whose session wrote the row (multi-host sync); empty: not recorded.
    origin_node: str = ""
    wf_id: str  # wf_<id>，幂等主锚
    project_id: str = ""  # 绑 launching Leader 项目，走 _apply_project_filter
    team_id: str | None = None  # 既有 workflow-<wf_id> 团队；OS 离线期无团队时留 None
    session_id: str | None = None  # 启动 Leader 会话
    cc_task_id: str | None = None  # 回执里的 Task ID（≠ OS task_id）
    name: str = ""  # run 名（回执/脚本 meta）
    status: str = "planned"  # planned / running / completed / interrupted / killed / failed
    source: str = "hook"  # 数据面溯源：hook / file / hook+file
    phases: list[dict[str, Any]] = Field(default_factory=list)  # [{index,title}]
    planned_agent_count: int = 0  # 静态解析 literal_agent_count
    dynamic_nodes: int = 0  # 静态解析动态节点数
    agent_count: int = 0  # 实际（快照 agentCount）
    # 口径: TokenMetric.CTX_LAST —— 快照 totalTokens = Σ 各 agent 的末轮上下文水位，
    # **不是**这次 run 一共烧了多少。与 agents 五列（USAGE_SUM）实测差 5~25 倍，
    # 永不相加。本阶段只正名，数据与算法一概不动（§5.3 / §6.4-1）。
    total_tokens: int = 0  # 快照 totalTokens
    total_tool_calls: int = 0  # 快照 totalToolCalls
    duration_ms: int | None = None  # 快照 durationMs
    summary: str = ""  # run 结果摘要
    result: dict[str, Any] | None = None  # 终端 StructuredOutput（截断防膨胀）
    script_path: str = ""  # 脚本 .js 路径，供下钻
    # 跨项目修复A：回执 Transcript dir 持久化——live/终态直接寻址，摆脱「项目必须
    # 已注册」的依赖（未注册项目的 run 曾因 slug 扫不到而误判 interrupted/live 全盲）。
    transcript_dir: str = ""
    started_at: datetime | None = None  # startTime
    completed_at: datetime | None = None  # startTime + durationMs
    # Phase2 live 水位列 —— None=本次 upsert 不改；显式 0/''=复位（水位语义，
    # 见 repository.upsert_workflow_run 独立分支，绝不套「新非零胜出」）。
    journal_offset: int | None = None  # journal.jsonl 已消费字节水位（只前进到最后 \n）
    source_fingerprint: str | None = None  # wf_<id>.json 的 "mtime_ns:size"，reconcile 廉价跳过
    # 口径: TokenMetric.CTX_LAST（同 total_tokens，只是运行期的那一版估值）
    live_tokens: int | None = None  # 运行期估值 = Σ agents lastCtx（cached 记 0）；终态 UI 用 total_tokens
    last_activity_at: datetime | None = None  # max(journal+agent jsonl mtime)；单调取 max
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class KnowledgeLink(BaseModel):
    """跨域引用边 — 知识层 P1a（docs/knowledge-layer-design.md）。

    从 memo/report 文本用零 LLM 正则抽取 OS 原生 ID 引用（wf_id/commit/
    task-uuid/[[memory]]），append-only，UNIQUE 五元组去重。图谱=派生视图，
    可从源文本随时重建（文件真相源哲学）。
    """

    id: int | None = None  # 自增，插入前为 None
    from_kind: str  # task_memo / report / task
    from_id: str  # memo: "<task_id>#<ts>"; report/task: uuid
    to_kind: str  # run / task / commit / memory / report
    to_id: str  # wf_id / uuid / short-hash / memory-slug
    link_type: str = "references"  # references / fixes
    context: str = ""  # 命中点 ±120 字证据快照
    link_source: str = ""  # regex-memo / regex-report / manual
    project_id: str = ""
    created_at: datetime = Field(default_factory=utc_now)


# ``agent --worked_on--> task`` 边的词汇（§2.4）。写侧寄生在 task_memo_add /
# task_update / report_save 三个**已经必然发生**的记账动作里，读侧在归因聚合里按它
# 筛选。两侧必须共用同一份字面量：写错一个字，边照样写进去、查询照样返回空，
# 而且不会有任何报错 —— 只会表现为"task 级归因覆盖率永远是 0"，一个看起来像是
# 数据问题的代码问题。
AGENT_TASK_LINK_FROM_KIND = "agent"
AGENT_TASK_LINK_TO_KIND = "task"
AGENT_TASK_LINK_TYPE = "worked_on"
# 这条边的语义边界（写进代码是因为它极易被读成另一个意思）：它说的是"这个 agent
# 在这个 task 上留过账"，**不是**"这个 agent 的全部 token 都属于这个 task"。
AGENT_TASK_LINK_SOURCE = "ledger-parasite"


class WorkflowAgent(BaseModel):
    """逐-agent 遥测 — 一个 run 一个 fan-out agent 一行。

    upsert by (wf_id, cc_agent_id)。数据 100% 现成，来自
    `wf_<id>.json.workflowProgress[]` 的 type=workflow_agent 条，无需自聚合。
    """

    id: str = Field(default_factory=_new_id)
    # The node whose session wrote the row (multi-host sync); empty: not recorded.
    origin_node: str = ""
    run_id: str  # = workflow_runs.wf_id
    wf_id: str  # 冗余便于直查
    project_id: str = ""  # 隔离
    cc_agent_id: str = ""  # 快照 agentId，与 run_id 组唯一去重键
    os_agent_id: str | None = None  # 链既有成员：agents.cc_tool_use_id == cc_agent_id
    label: str = ""  # 如 map:mcp
    phase_index: int = 0
    phase_title: str = ""
    model: str = ""  # 如 claude-opus-4-8[1m]
    state: str = ""  # queued / running / done
    # 口径: TokenMetric.CTX_LAST —— 末轮上下文水位快照，不是这个 agent 的消耗量。
    # 同一 agent 的 USAGE_SUM 走 os_agent_id 关联到 agents 五列去取，**绝不覆写本列**
    # （§6.4-1：用关联解决，不用覆写解决）。0 在本列兼表"未采到"，是 ctx_last 侧的
    # 历史遗产，本阶段不动数据也不动算法，由 I13 记在案（§5.3）。
    tokens: int = 0
    tool_calls: int = 0
    duration_ms: int | None = None
    last_tool_name: str = ""
    last_tool_summary: str = ""
    prompt_preview: str = ""
    result_preview: str = ""
    started_at: datetime | None = None
    queued_at: datetime | None = None
    last_activity_at: datetime | None = None  # Phase2: 该 agent jsonl 的 mtime（泳道右端 + 跳过水位）
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class StageTransition(BaseModel):
    """Pipeline stage 转换事件。存独立表 pipeline_stage_history（append-only）。

    RETAINED (pipeline subsystem retired 2026-07): the pipeline runtime is gone and
    nothing writes this table any more, but the table itself is append-only history
    that must stay readable, so this row schema backs PipelineStageHistoryModel.
    Do not delete — deleting it would break the retained ORM model.
    """

    id: str = Field(default_factory=_new_id)
    task_id: str
    from_stage: str | None = None
    to_stage: str
    transitioned_at: datetime = Field(default_factory=utc_now)
    triggered_by: Literal["manual", "auto", "force", "system"] = "manual"
    reason: str = ""


class ChannelMessage(BaseModel):
    """Channel message — supports cross-team broadcasting with @mention semantics."""

    id: str = Field(default_factory=_new_id)
    channel: str  # "team:<name>" / "project:<id>" / "global"
    sender: str
    content: str
    # 收件人标识。**两种形态野外都存在**：本类的注释历来写 "@name"，而真实调用方
    # （CC↔Codex 专线，实测 8 行）写的是裸串 "leader-cc"。任何按 mentions 做判定的
    # 代码都必须把 name 与 "@"+name 一起当候选做**精确成员匹配**：只认一种必然漏，
    # 而子串 contains 会误命中（"leader-cc" 命中 "leader-cc-2"，且 SQLite 的 LIKE
    # 对 ASCII 大小写不敏感、% 与 _ 仍是通配符）。
    mentions: list[str] = Field(default_factory=list)  # ["agent-name"] 或 ["@agent-name"]
    metadata: dict[str, Any] = Field(default_factory=dict)
    # 归属项目。为空表示历史行（本字段 2026-09-08 才加）。未读判定按项目隔离，避免
    # 读错项目的信；新消息拿不到 project_id 时由写入侧**拒绝**而不是留空——留空的
    # 消息谁都查不到，是最坏的失败形态。
    project_id: str | None = None
    created_at: datetime = Field(default_factory=utc_now)


class WakeChannelMessage(ChannelMessage):
    """A grouped read supplies the actual recipient, even when a message names several sessions."""

    wake_reader: str


class ChannelInboxPage(BaseModel):
    """A read-only inbox page with a scope-bound insertion cursor."""

    messages: list[ChannelMessage]
    has_more: bool
    next_cursor: str


class ChannelInboxCursorExpiredError(ValueError):
    """The persisted row anchoring an inbox cursor no longer exists."""


class ChannelReadCursor(BaseModel):
    """信道已读水位 —— 某个读者在某个项目的某个频道上"看到哪儿了"。

    自然键是 (reader, channel, project_id)，故意不设 id。

    reader 保存被点到的名字。会话可以一次查清多个名字，接手时每个名字沿用原水位。
    旧的共享名和任务名也沿用各自的水位。

    两条硬语义，改动前先读：
    - **缺水位 == 从头算（epoch），且读路径绝不补写这一行**。行只由显式的推进调用插入。
      读路径补写会把"第一次查看"变成"已读全部"，正好埋掉这个功能要暴露的存量消息。
    - **推进值由调用方显式给出**，取"本次实际读到的最后一条消息的 created_at"，服务端
      不自己取 now。分页只拿了前 N 条时若推进到 now，未返回的那些会被静默跳过。
      传入值早于或等于现有水位则视为 noop，水位单调不回退。
    """

    reader: str
    channel: str
    project_id: str
    last_read_at: datetime = Field(default_factory=utc_now)


class ChannelClaimRejection(enum.StrEnum):
    """Why a session's declaration of a channel name or task did not take effect."""

    NAME_HELD = "name_held"  # a present session holds the name
    NAME_UNCONFIRMED = "name_unconfirmed"  # its holder cannot be confirmed gone right now
    NAME_INVALID = "name_invalid"  # bad format, a shared name, the task- prefix, or a base name
    TASK_INVALID = "task_invalid"  # no such task in the project, or its 8-character prefix is not unique
    PROJECT_MISMATCH = "project_mismatch"  # the call named a project the session does not belong to


class ChannelPresence(enum.StrEnum):
    """Whether a session is there right now. Only an absent holder's declared name passes on."""

    PRESENT = "present"
    UNKNOWN = "unknown"  # cannot be told right now (its registry folder unknown or unreadable)
    ABSENT = "absent"


class ChannelDeclarationState(enum.StrEnum):
    """Where one observed channel_identity call stands (aiteam.types.ChannelDeclaration)."""

    PENDING = "pending"  # its start was seen, its completion not yet
    APPLIED = "applied"  # took effect (fields a newer declaration had changed listed in ``superseded``)
    REJECTED = "rejected"  # did not take effect: ``reason`` and ``problem`` say why
    SUPERSEDED = "superseded"  # every field it set had been changed by a newer declaration
    RELEASED = "released"  # on the former holder: its declared name passed on while it was gone


# Retired addresses still used by the two installed hooks and by old mail.
SHARED_NAMES: Mapping[str, HarnessId] = {
    "leader-cc": HarnessId.CLAUDE_CODE,
    "leader-codex": HarnessId.CODEX,
}
MAX_CHANNEL_TASKS = 20


class ChannelSessionIdentity(BaseModel):
    """Who a main session is on the channels of its project (one row per session).

    A declaration replaces the default address. Old names stay with the session
    until another holder claims them. Task links have their own event times.
    Read cursors stay on the original names across renames and transfers.
    """

    session_id: str
    harness: HarnessId
    project_id: str
    cwd: str = ""
    base_name: str
    declared_name: str | None = None
    old_names: tuple[str, ...] = ()
    task_ids: tuple[str, ...] = ()
    task_id: str | None = None
    name_applied_at: datetime | None = None
    task_applied_at: datetime | None = None
    names_told_context: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    @property
    def name(self) -> str:
        """The only address accepted for a new mention."""
        return self.declared_name or self.base_name

    @property
    def inbox_names(self) -> tuple[str, ...]:
        """All historical cursor keys currently read by this session, exactly once."""
        names = (self.name, self.base_name, *self.old_names)
        tasks = (task_mention(task_id) for task_id in self.task_ids)
        shared = (name for name, harness in SHARED_NAMES.items() if harness == self.harness)
        return tuple(dict.fromkeys(key for key in (*names, *tasks, *shared) if key))


class ChannelDeclarationDetails(BaseModel):
    """Values at settlement, before a later rename or task change can supersede them."""

    previous_name: str | None = None
    new_name: str | None = None
    takeover_from_old_name: bool = False
    takeover_unread: int | None = None
    added_task_ids: tuple[str, ...] = ()
    dropped_task_ids: tuple[str, ...] = ()
    task_count: int | None = None


class ChannelDeclaration(BaseModel):
    """One observed channel_identity call of a session: what it asked for, and what came of it.

    ``want_name`` / ``want_task``: None when the call left that part out, "" when it
    cleared it. ``superseded``: the fields ("name", "task") a newer declaration had
    already changed, so this call did not set them. ``told_at``: when the outcome
    went to the session's model (pending and superseded calls are never told).
    """

    id: str = Field(default_factory=_new_id)
    session_id: str
    project_id: str
    call_id: str | None = None
    want_name: str | None = None
    want_task: str | None = None
    add_tasks: list[str] | None = None
    drop_tasks: list[str] | None = None
    details: ChannelDeclarationDetails | None = None
    want_project: str = ""
    state: ChannelDeclarationState
    reason: ChannelClaimRejection | None = None
    problem: str = ""
    holder: str = ""
    from_session_id: str | None = None
    superseded: str = ""
    started_at: datetime | None = None
    settled_at: datetime | None = None
    told_at: datetime | None = None
    created_at: datetime = Field(default_factory=utc_now)


# What a channel name looks like: team:<name>, project:<id> or global. Matched against
# the whole string (fullmatch): with match() and "$", a trailing newline slipped
# through. Messages are refused at write time when their channel does not match, and
# the wake push template checks the name again with the same pattern.
CHANNEL_NAME_PATTERN = re.compile(r"team:[a-zA-Z0-9_\-]+|project:[a-zA-Z0-9_\-]+|global")

TASK_MENTION_PREFIX = "task-"
TASK_MENTION_ID_CHARS = 8


def task_mention(task_id: str) -> str:
    """The historical inbox key for mail sent to this task before task mentions were retired."""
    return f"{TASK_MENTION_PREFIX}{task_id[:TASK_MENTION_ID_CHARS].lower()}"


def mention_target(mention: str) -> str:
    """The name a stored mention points at: at most one leading ``@`` dropped.

    The unread count matches a reader R against the mentions R and @R exactly, so
    ``@@R`` mentions nobody; every reading of a mention follows the same rule.
    """
    return mention.removeprefix("@")


# ============================================================
# Explicit session launches (docs/session-launch-design.md)
# ============================================================


LaunchHost = Literal["claude_code", "codex"]
LaunchWhere = Literal["auto", "orca", "terminal"]
LaunchMethod = Literal["orca", "terminal", "manual"]
LaunchStatus = Literal["preparing", "opened", "manual", "arrived", "failed", "unknown"]
LaunchSource = Literal["claude", "codex", "local"]


class SessionLaunch(BaseModel):
    """One explicit request for a new, visible session on this machine."""

    id: str = Field(default_factory=new_id)
    host: LaunchHost
    cwd: str
    project_id: str
    prompt: str
    where: LaunchWhere = "auto"
    actual_where: LaunchMethod | None = None
    account_dir: str = ""
    model: str = ""
    task_id: str = ""
    source: LaunchSource = "local"
    source_name: str = ""
    source_session_id: str = ""
    session_id: str | None = None
    # `aiteam launch` refuses a status it does not know (cli launch_cmd).
    status: Annotated[LaunchStatus, CLOSED_VALUES] = "preparing"
    reason: str = ""
    detail: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)
    opened_at: datetime | None = None
    arrived_at: datetime | None = None


class LaunchOutcome(BaseModel):
    """The window command's observation, independent of a later hook arrival."""

    status: Literal["opened", "manual", "failed", "unknown"]
    actual_where: LaunchMethod | None = None
    reason: str = ""
    detail: dict[str, Any] = Field(default_factory=dict)


# ============================================================
# Wake push (docs/wake-layer-relocation-design.md §4.7, §6, §7)
# ============================================================


# A submitted Codex wake becomes overdue after this long without confirmation.
CODEX_SILENCE_SECONDS = 600


class WakeSource(enum.StrEnum):
    """Which caller hands a stored message to the wake push entry (aiteam.api.wake_push.entry)."""

    CHANNEL = "channel"  # send_channel_message
    LAN = "lan"  # the LAN peer delivery (docs/lan-peer-accounts-design.md §3.11.8), not built yet


# The table a ledger row's message id belongs to, by the caller that handed the message over.
WAKE_MESSAGE_TABLE: Mapping[WakeSource, str] = {WakeSource.CHANNEL: "channel", WakeSource.LAN: "peer"}
# What a reader shows for a message table it does not know (a row a newer version wrote).
WAKE_OTHER_MESSAGE_TABLE = "other"


class WakeSender(enum.StrEnum):
    """Who sent a message: the host its request came from, the LAN, or nobody known."""

    CLAUDE = "claude"  # the request carried a Claude Code session header
    CODEX = "codex"  # the request carried an HTTP MCP session header (Codex)
    LAN = "lan"  # a peer device, said by the LAN delivery itself
    UNKNOWN = "unknown"  # no host header: the Dashboard, a script, curl

    @property
    def harness(self) -> HarnessId | None:
        """The local host that sent it, or None (the LAN, or unknown)."""
        return {WakeSender.CLAUDE: HarnessId.CLAUDE_CODE, WakeSender.CODEX: HarnessId.CODEX}.get(self)


class WakeStage(enum.StrEnum):
    """Where a ledger row stands (design §6.4). ``unknown`` is computed when read, never stored."""

    SKIPPED = "skipped"  # judged not to push; ``reason`` says why
    ATTEMPTED = "attempted"  # reserved, the transport started
    WRITTEN = "written"  # the transport wrote it (a socket written, codex queue exited 0)
    FAILED = "failed"  # the transport failed; ``reason`` says how
    DELIVERED = "delivered"  # the target's turn confirmed the local delivery
    OBSERVED_TURN = "observed_turn"  # the target started a turn within a minute of the write
    READ_CONFIRMED = "read_confirmed"  # the target read the channel after the write
    UNKNOWN = "unknown"  # written long ago with no turn and no read, or reserved and never back


class WakeReason(enum.StrEnum):
    """Why a mention did not wake anyone, as the ledger records it (design §4.7, §6, §7)."""

    NO_PROJECT = "no_project"  # the message belongs to no project
    NO_HOLDER = "no_holder"  # no session holds the name or declared the task
    UNKNOWN_SOURCE = "unknown_source"  # the LAN source could not identify the sender
    SAME_HARNESS = "same_harness"  # every holder runs on the sender's host
    NO_CANDIDATE = "no_candidate"  # no holder is present
    AMBIGUOUS = "ambiguous"  # historical multi-holder decision
    AWAITING_READ = "awaiting_read"  # pushed to that session on that channel, not read since
    ALREADY_READ = "already_read"  # nothing left unread for the mentioned name there
    FANOUT_CAP = "fanout_cap"  # the message reached its number of sessions
    THREAD_PENDING = "thread_pending"  # Codex: a push written to the thread has seen no turn since
    SWITCHED_OFF = "switched_off"  # the target's switch went off between decision and transport
    # The target cannot be reached (transport ``unreachable``), or the transport did not send:
    PLATFORM_UNSUPPORTED = "platform_unsupported"  # not on this platform
    REGISTRY_MISSING = "registry_missing"  # CC: no record of the session in its config folder now
    PROTOCOL_MISMATCH = "protocol_mismatch"  # CC: the registry's peerProtocol is not the one the transport speaks
    API_ANCESTOR = "api_ancestor"  # historical: CC skipped an ancestor of the API process
    SOCKET_INVALID = "socket_invalid"  # CC: the inbox socket is not the session's, or not a socket of this user
    CODEX_CLI_MISSING = "codex_cli_missing"  # Codex: no codex executable found
    CODEX_HOME_UNKNOWN = "codex_home_unknown"  # no live root hook reported this thread's home
    CODEX_HOME_INVALID = "codex_home_invalid"  # the reported queue location cannot be used
    CODEX_HOME_CONFLICT = "codex_home_conflict"  # live writer and root hook name different homes
    CODEX_WINDOW_UNKNOWN = "codex_window_unknown"  # the same window could not be confirmed again
    QUEUE_INCOMPATIBLE = "queue_incompatible"  # native queue contract could not be confirmed
    CODEX_PROTOCOL_UNSUPPORTED = "codex_protocol_unsupported"
    CODEX_WRITE_REJECTED = "codex_write_rejected"
    CODEX_WRITE_UNCERTAIN = "codex_write_uncertain"
    CODEX_QUEUE_START_UNCERTAIN = "codex_queue_start_uncertain"
    CODEX_TARGET_UNAVAILABLE = "codex_target_unavailable"
    THREAD_INVALID = "thread_invalid"  # Codex: the thread id is not a canonical UUID (queue takes names too)
    TEMPLATE_INVALID = "template_invalid"  # the template refused its inputs (skipped, nothing sent)
    # The transport failed (stage ``failed``):
    TIMEOUT = "timeout"  # no answer within the transport's time limit
    QUEUE_ERROR = "queue_error"  # Codex: codex queue exited non-zero
    SOCKET_MISSING = "socket_missing"  # CC: the inbox socket was gone at connect time
    CONNECT_REFUSED = "connect_refused"  # CC: nothing listens on the inbox socket
    WRITE_FAILED = "write_failed"  # CC: the connection broke while the frame was written
    TRANSPORT_ERROR = "transport_error"  # the transport raised; the API log has the traceback


class WakeLevel(enum.StrEnum):
    """Only SOLE is written for new mentions. Other levels describe historical deliveries."""

    SOLE = "sole"  # the only present holder
    CHANNEL = "channel"  # the latest sender on this channel among them
    PROJECT = "project"  # the only one of them that sent on any channel of the project lately


class WakeUnavailable(enum.StrEnum):
    """Why wake push cannot run on this API process (design §7)."""

    MULTI_WORKER = "multi_worker"  # several workers: the process lock and switch cache do not hold
    NON_LOOPBACK = "non_loopback"  # the API listens on more than loopback
    SYNC_NODE = "sync_node"  # a multi-host sync center or edge
    PLATFORM_UNSUPPORTED = "platform_unsupported"  # Windows, or a platform the host's transport does not support
    NO_TRANSPORT = "no_transport"  # no transport for that host in this build (aiteam.api.wake_push.registry)
    CODEX_CLI_MISSING = "codex_cli_missing"  # no codex executable found (the Codex side only)
    TRANSPORT_ERROR = "transport_error"  # the transport's own availability check raised


class WakeDelivery(BaseModel):
    """One ledger row: a message's mention of one name or task, and what came of it.

    At most one row per (message table, message id, mention). ``stage`` and
    ``reason`` are kept as written: a row a newer version wrote may carry a value
    this one does not list. ``message_source`` names the table ``message_id``
    belongs to (WAKE_MESSAGE_TABLE). The times: ``decided_at`` the row's decision,
    ``reserved_at`` when it was counted as an attempt, ``transport_at`` when the
    transport came back, ``turn_at`` the target's first turn after the write,
    ``read_at`` its first read of the channel after the write.
    """

    id: str = Field(default_factory=_new_id)
    message_id: str
    message_source: str
    project_id: str = ""
    channel: str
    mention: str
    kind: str = ""  # name / task / shared
    sender: str = ""
    target_harness: str = ""
    target_session_id: str = ""
    level: str = ""
    stage: str
    reason: str = ""
    decided_at: datetime = Field(default_factory=utc_now)
    reserved_at: datetime | None = None
    transport_at: datetime | None = None
    target_idle: bool | None = None  # whether the target was idle at the write, when observed
    body_sent: bool | None = Field(default=None, exclude=True)  # evidence of direct message delivery
    codex_wake_id: str | None = Field(default=None, exclude=True)  # internal per-transport correlation
    codex_hint_pending: bool | None = Field(default=None, exclude=True)  # None means no trusted Orca reservation
    codex_route: str = ""  # empty for legacy delivery, pending until a pointer route is known
    merged_into: str | None = None  # first message id of the pointer group
    sender_session_id: str | None = Field(default=None, exclude=True)
    target_window_id: str | None = Field(default=None, exclude=True)
    queue_item_id: str | None = None  # native queue id when reported by the Codex CLI
    turn_at: datetime | None = None
    read_at: datetime | None = None
    detail: str = ""  # two conflicting home paths, or a cleaned transport summary (at most 200 characters)
    channel_acknowledged: bool = Field(default=False, exclude=True)  # read-time projection of the channel cursor

    @property
    def message_table(self) -> str:
        """``message_source`` as a reader shows it: a value it does not know is another source."""
        return self.message_source if self.message_source in WAKE_MESSAGE_TABLE.values() else WAKE_OTHER_MESSAGE_TABLE


class WakeBinding(BaseModel):
    """What a main session did on one channel of a project, for addressing and merging.

    ``read_at`` is the latest completed read on that channel. The old sender
    selection rule no longer runs, so ``sent_at`` is only read for old bindings.
    ``wait_until`` and ``wait_call_id`` retain historical values from channel_wait.
    """

    project_id: str
    channel: str
    session_id: str
    harness: HarnessId
    sent_at: datetime | None = None
    read_at: datetime | None = None
    wait_until: datetime | None = None
    wait_call_id: str | None = None


class EcosystemRepoProfile(BaseModel):
    """Claude 生态仓档案 — 广索引检索 + 周期更新。

    项目隔离: project_id=None 表示全局/未归属，每个项目拥有独立的快照行。
    """

    id: str = Field(default_factory=_new_id)
    project_id: str | None = None
    repo_full_name: str  # "owner/repo"
    name: str
    owner: str
    description: str | None = None
    stars: int = 0
    language: str | None = None
    topics: list[str] = Field(default_factory=list)
    homepage: str | None = None
    last_commit_at: datetime | None = None
    needs_deep_review: bool = False  # True when stars < 15000
    # "agent-framework" / "mcp-server" / "memory-system" / "skill-system" / "tooling"
    relevance_category: str | None = None
    relevance_score: int = 0  # 0-10
    one_line_summary: str | None = None
    last_scanned_at: datetime = Field(default_factory=utc_now)
    first_seen_at: datetime = Field(default_factory=utc_now)
    # Stage B 扩展字段
    pushed_at: datetime | None = None  # GitHub 仓最后 push 时间，用于判活跃度
    is_archived: bool = False  # > 365 天未 push 标记为 deprecated
    scan_run_id: str | None = None  # 关联到扫描批次 EcosystemScanRun.id
    description_excerpt: str = ""  # 描述摘要，用于二次相关性过滤
    # v1.5.0-A 扩展：渐进式漏斗 Stage 0 浅扫 + 失败追踪 + 活跃集
    shallow_summary: str = ""  # Stage 0 agent 浅扫总结（200-400 字，区分 description_excerpt）
    last_shallow_refreshed_at: datetime | None = None  # 上次浅扫刷新时间
    is_deleted: bool = False  # GitHub 端仓被删（API 404）
    is_private_now: bool = False  # GitHub 端仓被设私密（API 403 forbidden, not rate limit）
    last_fetch_error: str = ""  # 最近一次抓取错误的短消息
    fetch_failure_count: int = 0  # 累计失败次数
    is_active: bool = True  # DEPRECATED v1.6.0 P1.A: 请用 last_active_status 代替。此字段仅向后兼容保留。
    active_rank: int | None = None  # 当前项目内排名（按 stars，None=不在 top_n）
    # v1.6.0-P0.4: NormalizedSignal fields (written by index_update)
    canonical_id: str | None = None  # "github/owner/repo" cross-source dedup key
    source_kind: str = "github"  # which data source produced this profile
    last_active_status: str | None = None  # 'active'|'inactive'|'archived'|'manual_archived'
    last_status_change_at: datetime | None = None  # when last_active_status last changed
    popularity_percentile: float | None = None  # 0-1, 1.0 = top of scan results
    activity_score: float | None = None  # 0-1 composite freshness * popularity
    # v1.6.0-P1.A: human-flagged manual status
    manual_status: str | None = None  # 'no_value' | 'pinned' | null
    manual_status_reason: str | None = None
    manual_status_set_at: datetime | None = None
    manual_status_set_by: str | None = None
    # v1.6.0-P1.C-1: JSON array of query strings that discovered this repo
    discovered_via_queries: list[str] = Field(default_factory=list)
    # v1.6.1 multi-source: list of source entries [{kind,id,stars/likes,url,last_seen_at}, ...]
    # 一个 profile 多个来源（GitHub + HF Space + GitLab）合并显示，不再为同项目建多 profile
    sources: list[dict] = Field(default_factory=list)
    # v1.6.1 primary source — decides canonical URL/title; default 'github' for legacy rows
    primary_source: str = "github"


# ============================================================
# Ecosystem 扩展模型 (Stage B)
# ============================================================


class EcosystemDeepReviewStatus(enum.StrEnum):
    """深扫报告状态。"""

    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class IntegrationRecommendation(enum.StrEnum):
    """集成建议级别。"""

    INTEGRATE = "integrate"
    REFERENCE = "reference"
    LEARN = "learn"
    SKIP = "skip"


class DemoResult(enum.StrEnum):
    """Demo 运行结果。"""

    SUCCESS = "success"
    FAIL = "fail"
    SKIPPED = "skipped"


class EcosystemTagCategory(enum.StrEnum):
    """生态标签分类。"""

    CAPABILITY = "capability"
    TECH_STACK = "tech_stack"
    MATURITY = "maturity"
    POSITIONING = "positioning"


class EcosystemTagSource(enum.StrEnum):
    """标签来源。

    v1.5.0-A 新增 LIFECYCLE — 用于漏斗 Stage 3 标记 reference / integrated /
    deleted / private_now / evaluating，由 ecosystem lifecycle 自动写入。
    """

    GITHUB_TOPIC = "github_topic"
    AUTO_RULE = "auto_rule"
    AUTO_LLM = "auto_llm"
    MANUAL = "manual"
    LIFECYCLE = "lifecycle"


class EcosystemStageStatus(enum.StrEnum):
    """生态仓深扫漏斗 stage 状态 (v1.5.0)。

    渐进式累加：queued → shallow_done → architecture_done → debated →
    referenced / integrated。每个 *_failed 子状态表示该阶段重试 5 次仍失败，
    不影响其他 stage 推进。
    """

    QUEUED = "queued"
    SHALLOW_DONE = "shallow_done"
    SHALLOW_FAILED = "shallow_failed"
    ARCHITECTURE_DONE = "architecture_done"
    ARCHITECTURE_FAILED = "architecture_failed"
    DEBATED = "debated"
    DEBATED_FAILED = "debated_failed"
    REFERENCED = "referenced"
    INTEGRATED = "integrated"


# D5 convergence (2026-07): ``stage_status`` is the single authoritative axis
# for deep-review funnel progress; the legacy ``status`` column is demoted to
# a derived read-only view of it. This mapping is the SINGLE SOURCE OF TRUTH —
# the storage choke points (repository.create_deep_review /
# update_deep_review_stage) and the startup backfill
# (repository.backfill_deep_review_dual_axis) all derive from it.
# Do NOT duplicate this mapping in repository / services / routes / frontend.
STAGE_TO_STATUS: dict[EcosystemStageStatus, EcosystemDeepReviewStatus] = {
    EcosystemStageStatus.QUEUED: EcosystemDeepReviewStatus.QUEUED,
    EcosystemStageStatus.SHALLOW_DONE: EcosystemDeepReviewStatus.COMPLETED,
    EcosystemStageStatus.ARCHITECTURE_DONE: EcosystemDeepReviewStatus.COMPLETED,
    EcosystemStageStatus.DEBATED: EcosystemDeepReviewStatus.COMPLETED,
    EcosystemStageStatus.REFERENCED: EcosystemDeepReviewStatus.COMPLETED,
    EcosystemStageStatus.INTEGRATED: EcosystemDeepReviewStatus.COMPLETED,
    EcosystemStageStatus.SHALLOW_FAILED: EcosystemDeepReviewStatus.FAILED,
    EcosystemStageStatus.ARCHITECTURE_FAILED: EcosystemDeepReviewStatus.FAILED,
    EcosystemStageStatus.DEBATED_FAILED: EcosystemDeepReviewStatus.FAILED,
}


def derive_status_from_stage(
    stage: EcosystemStageStatus | str,
) -> EcosystemDeepReviewStatus:
    """Derive the legacy ``status`` view from the authoritative ``stage_status``.

    Accepts either the enum or its string value (normalized first).
    Raises ``ValueError`` for unknown stage strings — same contract as
    ``EcosystemStageStatus(...)``.
    """
    if isinstance(stage, str):
        stage = EcosystemStageStatus(stage)
    return STAGE_TO_STATUS[stage]


class EcosystemRelationType(enum.StrEnum):
    """仓与仓的关联类型。"""

    INSPIRED_BY = "inspired_by"
    FORKS = "forks"
    EXTENDS = "extends"
    COMPETES = "competes"
    DEPENDS_ON = "depends_on"


class EcosystemScanStrategy(enum.StrEnum):
    """扫描策略。"""

    INCREMENTAL = "incremental"
    FULL = "full"
    TOPIC = "topic"
    TRENDING = "trending"


# ============================================================
# v1.6.0 P0: Multi-source data model types
# ============================================================


class DataSourceKind(enum.StrEnum):
    """Supported ecosystem data source kinds."""

    GITHUB = "github"
    HUGGINGFACE = "huggingface"
    NPM = "npm"
    PYPI = "pypi"
    HACKERNEWS = "hackernews"
    PRODUCTHUNT = "producthunt"
    ARXIV = "arxiv"
    CUSTOM = "custom"


class RepoActiveStatus(enum.StrEnum):
    """Active status of a repo in the ecosystem index."""

    ACTIVE = "active"
    INACTIVE = "inactive"
    STALE = "stale"
    ARCHIVED = "archived"


class EcosystemShallowBatch(BaseModel):
    """浅扫批次 — 聚合一次批量浅扫的元信息与候选仓快照。

    状态流转: pending_approval → (approved → running → completed) / cancelled
    """

    id: str = Field(default_factory=_new_id)
    project_id: str | None = None
    triggered_by: str  # 'cron' / 'manual' / 'user'
    trigger_reason: str | None = None
    candidates_count: int = 0
    candidates_snapshot_json: str | None = None  # JSON list of repo_id
    status: str = "pending_approval"  # pending_approval / approved / running / completed / cancelled
    approved_by: str | None = None
    approved_at: datetime | None = None
    completed_at: datetime | None = None
    new_repos_count: int = 0
    updated_repos_count: int = 0
    metadata_changed_count: int = 0
    failed_count: int = 0
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class EcosystemDeepReview(BaseModel):
    """生态仓深扫报告 — 针对单个仓的结构化分析。

    FK 关系：repo_id → EcosystemRepoProfile.id (CASCADE)，report_id → Report.id (可选)。
    项目隔离: project_id=None 表示全局/未归属，深扫报告归属于发起项目。
    """

    id: str = Field(default_factory=_new_id)
    project_id: str | None = None
    repo_id: str  # FK -> EcosystemRepoProfile.id
    status: EcosystemDeepReviewStatus = EcosystemDeepReviewStatus.QUEUED
    agent_id: str | None = None  # 执行此次深扫的 agent
    summary_md: str = ""
    architecture_md: str = ""
    demo_result: DemoResult | None = None
    demo_log_excerpt: str = ""
    risks_md: str = ""
    learnings_md: str = ""
    integration_recommendation: IntegrationRecommendation | None = None
    report_id: str | None = None  # FK -> Report.id
    dispatch_prompt: str = ""  # sub-agent dispatch prompt (separate from demo_log_excerpt)
    started_at: datetime | None = None
    completed_at: datetime | None = None
    duration_seconds: float = 0.0
    created_at: datetime = Field(default_factory=utc_now)
    # v1.5.0-A 扩展：渐进式漏斗 stage 状态机 + 关联会议/集成任务
    stage_status: EcosystemStageStatus = EcosystemStageStatus.QUEUED  # 漏斗 stage 状态
    integration_md: str = ""  # Stage 2 详细集成建议（不只是 enum）
    shallow_completed_at: datetime | None = None  # Stage 0 完成时间
    architecture_completed_at: datetime | None = None  # Stage 1 完成时间
    debated_at: datetime | None = None  # Stage 2 辩论结束时间
    stage3_completed_at: datetime | None = None  # Stage 3 referenced/integrated 完成时间
    debate_meeting_id: str | None = None  # FK -> Meeting.id (Stage 2 触发会议)
    integration_task_id: str | None = None  # FK -> Task.id (Stage 3 integrate 派任务)
    # v1.5.3: worker pool claim 字段
    claimed_by: str | None = None  # worker_id 字符串，认领中则非 None
    claimed_at: datetime | None = None  # 认领时间戳
    quality_score: int | None = None  # 0-100 审查质量分
    quality_notes: str | None = None  # 审查理由
    reviewed_by: str | None = None  # 质量审查者 worker_id
    reviewed_at: datetime | None = None  # 质量审查完成时间
    # v1.7.0: 关联浅扫批次
    batch_id: str | None = None  # FK -> EcosystemShallowBatch.id


class EcosystemTag(BaseModel):
    """能力标签字典 — 描述生态仓的能力 / 技术栈 / 成熟度 / 定位。"""

    id: str = Field(default_factory=_new_id)
    name: str  # unique，如 "memory_system"
    aliases: list[str] = Field(default_factory=list)
    category: EcosystemTagCategory
    description: str = ""
    created_at: datetime = Field(default_factory=utc_now)


class EcosystemRepoTag(BaseModel):
    """仓-标签多对多关联。

    FK 关系：repo_id → EcosystemRepoProfile.id (CASCADE)，tag_id → EcosystemTag.id (RESTRICT)。
    Unique constraint: (repo_id, tag_id)。
    项目隔离: project_id 跟随 repo_id 所属项目。
    """

    id: str = Field(default_factory=_new_id)
    project_id: str | None = None
    repo_id: str  # FK -> EcosystemRepoProfile.id
    tag_id: str  # FK -> EcosystemTag.id
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    source: EcosystemTagSource = EcosystemTagSource.MANUAL
    agent_id: str | None = None  # 打标人
    created_at: datetime = Field(default_factory=utc_now)


class EcosystemRelation(BaseModel):
    """仓与仓的引用 / 衍生关系。

    FK 关系：from_repo_id / to_repo_id → EcosystemRepoProfile.id (CASCADE)。
    项目隔离: 项目内部的研究产出，不跨项目共享。
    """

    id: str = Field(default_factory=_new_id)
    project_id: str | None = None
    from_repo_id: str  # FK -> EcosystemRepoProfile.id
    to_repo_id: str  # FK -> EcosystemRepoProfile.id
    relation_type: EcosystemRelationType
    evidence: str = ""  # 来源说明
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    agent_id: str | None = None
    created_at: datetime = Field(default_factory=utc_now)


class EcosystemScanRun(BaseModel):
    """扫描批次记录 — 一次扫描任务的执行元数据与统计。

    项目隔离: 扫描历史归属于发起扫描的项目。
    """

    id: str = Field(default_factory=_new_id)
    project_id: str | None = None
    strategy: EcosystemScanStrategy = EcosystemScanStrategy.INCREMENTAL
    started_at: datetime = Field(default_factory=utc_now)
    completed_at: datetime | None = None
    duration_seconds: float = 0.0
    repos_added: int = 0
    repos_updated: int = 0
    repos_skipped: int = 0
    # v1.6.1 Phase 2: count repos with actual metadata changes (topics/stars/desc/lang)
    metadata_changed_count: int = 0
    errors: list[str] = Field(default_factory=list)
    notes: str = ""
    triggered_by: str = "manual"  # "manual" / "cron"
    agent_id: str | None = None


class EcosystemRepoStatusSnapshot(BaseModel):
    """每次 scan 的仓状态快照 (v1.5.0-A 决策 D — append-only 永不清理)。

    用于追踪 stars 涨跌、push 频率、激活/退出活跃集等历史变化。
    每次 scan 跑完为活跃集中每个仓写一行；用户可通过 UI 看历史 timeline。
    """

    id: str = Field(default_factory=_new_id)
    project_id: str | None = None
    repo_id: str  # FK -> EcosystemRepoProfile.id
    scan_run_id: str  # FK -> EcosystemScanRun.id (触发的扫描批次)
    snapshot_at: datetime = Field(default_factory=utc_now)
    stars: int = 0
    pushed_at: datetime | None = None
    is_archived: bool = False  # GitHub archived 状态
    is_active: bool = True  # 当时是否在项目活跃集
    summary_at_time: str = ""  # 当时的 shallow_summary (供历史比对)


class EcosystemProjectSettings(BaseModel):
    """每个项目的 ecosystem 配置 (v1.5.0-A 决策 C — 项目自定义阈值)。

    项目首次访问 ecosystem 时由系统自动创建默认行；
    AI Team OS 项目使用更严格的默认值 (min_stars=5000, top_n=200)。
    """

    project_id: str  # 主键 — 一项目一行
    min_stars: int = 1000  # 入档阈值
    top_n: int = 200  # 活跃集大小（按 stars 排序前 N）
    refresh_interval_days: int = 7  # 浅扫刷新间隔
    auto_shallow_on_archive: bool = True  # 入档时是否自动跑 Stage 0
    focus_topics: list[str] = Field(default_factory=list)  # 关注 topic 白名单（空=全 topic）
    focus_languages: list[str] = Field(default_factory=list)  # 关注语言白名单（空=全语言）
    # 决策 F：测试驱动调整的并发配置
    shallow_concurrency: int = 5
    deep_concurrency: int = 3
    # v1.6.1 Phase 2: migrated from scan_profile.alert_thresholds.max_new_per_scan
    alert_max_new_per_scan: int = 50
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


# ============================================================
# v1.6.0 P0: Multi-source data model Pydantic types
# ============================================================


class NormalizedSignal(BaseModel):
    """Cross-source normalized activity/popularity signal."""

    popularity_rank: int = 0
    popularity_percentile: float = 0.0  # 0-1, where 0.99 = top 1%
    last_activity_at: datetime | None = None
    activity_score: float = 0.0  # 0-1 composite score


class DataSource(BaseModel):
    """Ecosystem data source configuration (per-project, multi-source)."""

    id: str = Field(default_factory=_new_id)
    project_id: str
    kind: DataSourceKind
    name: str
    config: dict[str, Any] = Field(default_factory=dict)  # queries/filters/rate_limit
    enabled: bool = True
    version: int = 1
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class ScanProfile(BaseModel):
    """Ecosystem scan profile — versioned config for active/inactive/archive thresholds."""

    id: str = Field(default_factory=_new_id)
    project_id: str
    version: int = 1
    profile: dict[str, Any] = Field(default_factory=dict)
    is_active: bool = True
    created_at: datetime = Field(default_factory=utc_now)


class EcosystemIndexDiff(BaseModel):
    """Record of a single index_update run's diff output (new/reactivated/deactivated/etc.)."""

    id: str = Field(default_factory=_new_id)
    scan_run_id: str | None = None
    project_id: str | None = None
    diff_type: str = "incremental"  # 'initial' | 'incremental'
    new_count: int = 0
    reactivated_count: int = 0
    deactivated_count: int = 0
    stale_count: int = 0
    archived_count: int = 0  # deprecated: kept for backward compat, use github_archived_changed_count
    # v1.6.0-P1 hotfix: new semantically-correct column names
    github_archived_changed_count: int = 0
    removed_from_query_count: int = 0
    details_json: dict[str, Any] = Field(default_factory=dict)
    markdown_summary: str = ""
    alerted: bool = False
    generated_at: datetime = Field(default_factory=utc_now)


class EcosystemStatusChange(BaseModel):
    """Tracks individual repo status transitions (active → inactive, etc.)."""

    id: str = Field(default_factory=_new_id)
    repo_id: str
    project_id: str | None = None
    from_status: str | None = None
    to_status: str
    scan_run_id: str | None = None
    reason: str = ""
    triggered_at: datetime = Field(default_factory=utc_now)


class EcosystemRepoEvent(BaseModel):
    """Full event log for every operation on an ecosystem repo.

    Replaces index_diffs as source-of-truth for change tracking. Diff views
    are computed dynamically by grouping events over a time window.
    """

    id: str = Field(default_factory=_new_id)
    repo_id: str
    project_id: str | None = None
    # 'discovered'|'rescanned'|'topics_changed'|'stars_jumped'|'status_changed'
    # |'archived'|'manual_pinned'|'manual_unpinned'|'removed_from_query'
    event_type: str
    payload_json: dict[str, Any] = Field(default_factory=dict)
    source: str = "scanner"  # 'scanner' | 'manual' | 'api'
    scan_run_id: str | None = None
    # Kept for status_changed compat with EcosystemStatusChange
    from_status: str | None = None
    to_status: str | None = None
    reason: str | None = None
    triggered_at: datetime = Field(default_factory=utc_now)


# ============================================================
# Result types
# ============================================================


class TaskResult(BaseModel):
    """Task execution result."""

    task_id: str
    status: TaskStatus
    result: str
    agent_outputs: dict[str, str] = Field(default_factory=dict)
    duration_seconds: float = 0.0


class TeamStatusSummary(BaseModel):
    """Team status summary."""

    team: Team
    agents: list[Agent]
    active_tasks: list[Task]
    completed_tasks: int = 0
    total_tasks: int = 0


class TeamName(BaseModel):
    """A team by name: what a list to choose a team from shows."""

    id: str
    name: str
    project_id: str | None
    status: TeamStatus


class ProjectTopTask(BaseModel):
    """A task at the head of a project's backlog."""

    id: str
    title: str
    priority: str
    horizon: str


class ProjectBrief(BaseModel):
    """One project in a list of projects: activity and task counts (TaskWallDigest's),
    without its sessions and worktrees."""

    project_id: str
    status: Literal["active", "inactive"]
    active_teams: int
    pending_tasks: int
    running_tasks: int
    open_tasks: int
    completed_tasks: int
    last_activity_at: datetime | None
    top_tasks: list[ProjectTopTask]


class OverviewTask(BaseModel):
    """A task as the overview lists it."""

    id: str
    project_id: str
    title: str


class OverviewBlockedTask(OverviewTask):
    """A blocked task, with what it waits on and since when."""

    reason: str = ""  # waiting_on.reason, else the status note; empty: none recorded
    blocked_days: float  # the task-wall digest's: since its last change to blocked


class OverviewDoneTask(OverviewTask):
    completed_at: datetime


class OverviewProject(BaseModel):
    """A project with its task counts (subtasks included, as the task-wall digest counts).

    A count is None when the tasks could not be read, never 0.
    """

    project_id: str
    name: str
    completed_7d: int | None = None
    running: int | None = None
    blocked: int | None = None
    pending: int | None = None


class OverviewHelper(BaseModel):
    """A subagent of a session, as its lane names it and stands. ``last_tool`` is its latest
    call within the live window (None: none seen there)."""

    agent_id: str
    title: str
    state: LaneState
    harness: HarnessId | None = None
    started_at: datetime | None = None
    last_active_at: datetime | None = None
    last_tool: str | None = None


class OverviewSession(BaseModel):
    """A session at work (a project summary's ``leaders``) and what it is doing.

    ``subagents_*`` are None when its lanes could not be read; ``subagents_working`` are
    all the ``subagents_running``, counted and listed from the same members.
    ``last_tool`` is None when no call was seen within the live window. ``folder`` is
    only looked for when the session has no title.
    """

    session_id: str
    project_id: str
    origin_node: str = ""  # the node whose session it is (multi-host sync); empty: not recorded
    harness: HarnessId | None = None
    title: str | None = None
    started_at: datetime | None = None
    last_active_at: datetime | None = None
    last_tool: str | None = None
    last_tool_running: bool = False
    subagents_running: int | None = None
    subagents_done: int | None = None
    subagents_working: list[OverviewHelper] | None = None  # in the order they were sent out
    folder: str | None = None  # where it last wrote a file, inside its project when it can be


class Overview(BaseModel):
    """What the Dashboard's side rail and overview show (GET /api/overview).

    A part that could not be read is None, never empty or zero: ``sessions`` when the
    sessions were not observed (``sessions_complete`` false: a source of them was not
    read, so some may be missing), ``blocked``, ``next`` and ``done`` when the tasks
    were not read.
    """

    as_of: datetime
    projects: list[OverviewProject]
    sessions: list[OverviewSession] | None = None
    sessions_complete: bool = False
    blocked: list[OverviewBlockedTask] | None = None  # longest blocked first
    next: list[OverviewTask] | None = None  # the top of each project's backlog
    done: list[OverviewDoneTask] | None = None  # each project's latest, newest first


class DashboardAgent(BaseModel):
    """Member fields used by the Dashboard and Agent Live pages.

    The optional context size, window and percentage use the ctx_watermark metric.
    """

    id: str
    team_id: str
    name: str
    role: str
    status: AgentStatus
    origin_node: str
    session_id: str | None
    harness: HarnessId | None
    last_active_at: datetime | None
    current_task: str | None
    ctx_pct: float | None
    ctx_tokens: int | None
    ctx_window: int | None
    # Defaults: a service of an earlier release answers without them.
    cc_tool_use_id: str | None = None
    created_at: datetime | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def ctx_tier(self) -> str | None:
        """Reuse tier of ctx_tokens (``ctx_tier_of``); output only."""
        return ctx_tier_of(self.ctx_tokens)


# The longest target an AgentStep carries: one line of a card, its whole text on hover.
AGENT_STEP_TARGET_CHARS = 200


class AgentStep(BaseModel):
    """A member's latest tool call: the tool, what it was called on (its input summary, cut
    to AGENT_STEP_TARGET_CHARS) and when."""

    tool: str
    target: str
    at: datetime


class LiveAgent(DashboardAgent):
    """A member as Agent Live shows it: besides its task, what it was sent to do and its latest step.

    ``dispatch_title`` is the title of the dispatch that sent it, as its lane is titled
    (aiteam.services.execution_lanes); None for a leader and wherever no dispatch was
    recorded for it. ``last_step`` is None when no tool call of it was recorded. The
    context fields it inherits use the ctx_watermark metric, as on DashboardAgent.
    """

    dispatch_title: str | None = None
    last_step: AgentStep | None = None


class TeamMembers(BaseModel):
    """A team with its member counts; ``agents`` can hold only some of the members."""

    id: str
    name: str
    agent_count: int
    leader_count: int = 0  # default: a service of an earlier release answers without it
    agents: list[DashboardAgent] = Field(default_factory=list)


class LiveAgentTeam(TeamMembers):
    """An active team's members for Agent Live and the project page.

    ``created_at`` is when the team was formed (a session's team: when the session
    started); Agent Live keeps its groups in that order.
    """

    created_at: datetime
    agents: list[LiveAgent] = Field(default_factory=list)


class DashboardTeamSummary(TeamMembers):
    """One team's contribution to Dashboard counts and cards."""

    project_id: str | None
    status: TeamStatus
    origin_node: str
    hook_agent_count: int
    active_task_count: int
    completed_task_count: int
    total_task_count: int


class DashboardTotals(BaseModel):
    """Counts over every visible team, whichever teams the answer lists."""

    team_count: int
    agent_count: int
    hook_agent_count: int
    active_task_count: int
    completed_task_count: int


# ============================================================
# Independent API-equivalent pricing types
# ============================================================

# Every Codex service tier a caller may request explicitly (launch argv, export assumption).
# "default" and "priority" are wire names priced as "standard" and "fast". Tiers observed in
# native records stay free text so that a new tier is reported unpriced instead of dropped.
CodexServiceTier = Literal["standard", "default", "fast", "priority", "ultrafast", "flex", "batch"]
CODEX_SERVICE_TIERS: frozenset[str] = frozenset(get_args(CodexServiceTier))


# An amount of money in an answer: exact, and written out as a plain decimal string, never with
# an exponent. The format is stated here because the one pydantic derives for Decimal changes
# with its version, and with it the recorded interface (scripts/check_api_contract.py).
ExactAmount = Annotated[
    Decimal,
    Field(ge=0, allow_inf_nan=False),
    PlainSerializer(lambda amount: format(amount, "f"), when_used="json",
                    return_type=Annotated[str, Field(pattern=r"^[0-9]+(\.[0-9]+)?$")]),
]


class PricingRates(BaseModel):
    """USD per million tokens; null means the rate is not published."""

    model_config = ConfigDict(extra="forbid")

    input: Decimal = Field(ge=0, allow_inf_nan=False, json_schema_extra={"dimension": "usd_per_million"})
    cached_input: Decimal | None = Field(
        ge=0, allow_inf_nan=False, json_schema_extra={"dimension": "usd_per_million"},
    )
    cache_write: Decimal | None = Field(
        ge=0, allow_inf_nan=False, json_schema_extra={"dimension": "usd_per_million"},
    )
    output: Decimal = Field(ge=0, allow_inf_nan=False, json_schema_extra={"dimension": "usd_per_million"})

    @field_validator("input", "cached_input", "cache_write", "output", mode="before")
    @classmethod
    def validate_decimal_source(cls, value: Any) -> Any:
        """Avoid accepting binary floating-point values from a catalog."""
        if value is not None and not isinstance(value, (str, Decimal)):
            raise ValueError("pricing rates must be decimal strings")
        return value


class PricingRateRecord(BaseModel):
    """One model, service tier and inclusive single-request input interval."""

    model_config = ConfigDict(extra="forbid")

    model: str = Field(min_length=1)
    tier: Literal["standard", "fast", "ultrafast", "flex", "batch"]
    min_input_tokens: int = Field(
        strict=True, ge=0, json_schema_extra={"dimension": "token", "metric": "usage_sum"},
    )
    max_input_tokens: int | None = Field(
        strict=True, ge=0, json_schema_extra={"dimension": "token", "metric": "usage_sum"},
    )
    rates: PricingRates
    source_url: str
    verified_at: AwareDatetime
    effective_from: AwareDatetime | None
    effective_until: AwareDatetime | None
    notes: str

    @field_validator("source_url")
    @classmethod
    def validate_source_url(cls, value: str) -> str:
        """Accept only HTTPS sources on explicitly trusted OpenAI hosts."""
        parsed = urlsplit(value)
        if (
            parsed.scheme != "https"
            or parsed.hostname not in {
                "openai.com", "www.openai.com", "developers.openai.com",
                "platform.openai.com", "help.openai.com", "learn.chatgpt.com",
            }
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in (None, 443)
        ):
            raise ValueError("source_url must be an official OpenAI HTTPS URL")
        return value

    @model_validator(mode="after")
    def validate_intervals(self) -> PricingRateRecord:
        if self.max_input_tokens is not None and self.max_input_tokens < self.min_input_tokens:
            raise ValueError("max_input_tokens must be >= min_input_tokens")
        if (
            self.effective_from is not None
            and self.effective_until is not None
            and self.effective_until < self.effective_from
        ):
            raise ValueError("effective_until must be >= effective_from")
        return self


class PricingUnpricedModel(BaseModel):
    """An explicitly uncovered model with its source and reason."""

    model_config = ConfigDict(extra="forbid")

    model: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    source_url: str

    @field_validator("source_url")
    @classmethod
    def validate_source_url(cls, value: str) -> str:
        return PricingRateRecord.validate_source_url(value)


class PricingSpeedMode(BaseModel):
    """Subscription rules only; never multiply API prices or observed quota percentages."""

    model_config = ConfigDict(extra="forbid")

    service_tier: Literal["fast", "ultrafast"]
    models: list[str] = Field(min_length=1)
    included_usage_multiplier: Decimal = Field(
        gt=0, allow_inf_nan=False, json_schema_extra={"dimension": "ratio"},
    )
    purchased_credits_multiplier: Decimal = Field(
        gt=0, allow_inf_nan=False, json_schema_extra={"dimension": "ratio"},
    )
    source_url: str
    verified_at: AwareDatetime
    effective_from: AwareDatetime | None
    effective_until: AwareDatetime | None

    @field_validator("included_usage_multiplier", "purchased_credits_multiplier", mode="before")
    @classmethod
    def validate_decimal_source(cls, value: Any) -> Any:
        return PricingRates.validate_decimal_source(value)

    @field_validator("source_url")
    @classmethod
    def validate_source_url(cls, value: str) -> str:
        return PricingRateRecord.validate_source_url(value)

    @model_validator(mode="after")
    def validate_metadata(self) -> PricingSpeedMode:
        if any(not model.strip() for model in self.models) or len(set(self.models)) != len(self.models):
            raise ValueError("speed mode models must be nonempty and unique")
        if (self.effective_from is not None and self.effective_until is not None
                and self.effective_until < self.effective_from):
            raise ValueError("effective_until must be >= effective_from")
        return self


class PricingCatalog(BaseModel):
    """A validated, versioned catalog, independent of token attribution."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = Field(json_schema_extra={"dimension": "non_numeric"})
    version: str = Field(min_length=1)
    currency: Literal["USD"]
    verified_at: AwareDatetime
    records: list[PricingRateRecord]
    aliases: dict[str, str]
    unpriced_models: list[PricingUnpricedModel]
    speed_modes: list[PricingSpeedMode] = Field(default_factory=list)

    @field_validator("schema_version", mode="before")
    @classmethod
    def validate_schema_version(cls, value: Any) -> Any:
        if type(value) is not int:
            raise ValueError("schema_version must be an integer")
        return value

    @model_validator(mode="after")
    def validate_catalog(self) -> PricingCatalog:
        modes = [mode.service_tier for mode in self.speed_modes]
        if len(modes) != len(set(modes)):
            raise ValueError("speed_modes must have unique service tiers")
        groups: dict[tuple[str, str], list[PricingRateRecord]] = {}
        for record in self.records:
            groups.setdefault((record.model, record.tier), []).append(record)
        for records in groups.values():
            ordered = sorted(records, key=lambda record: record.min_input_tokens)
            for previous, current in zip(ordered, ordered[1:]):
                if previous.max_input_tokens is None or previous.max_input_tokens >= current.min_input_tokens:
                    raise ValueError("pricing input intervals must not overlap")
        priced = {record.model for record in self.records}
        unpriced = {record.model for record in self.unpriced_models}
        if len(unpriced) != len(self.unpriced_models) or priced & unpriced:
            raise ValueError("unpriced_models must be unique and cannot contain priced models")
        canonical_models = priced | unpriced
        if canonical_models & self.aliases.keys():
            raise ValueError("aliases must not shadow canonical models")
        for alias in self.aliases:
            if not alias:
                raise ValueError("aliases must be nonempty")
            seen: set[str] = set()
            current = alias
            while current in self.aliases:
                if current in seen:
                    raise ValueError("aliases must not contain cycles")
                seen.add(current)
                current = self.aliases[current]
            if current not in canonical_models:
                raise ValueError("aliases must resolve to a catalog model")
        return self


# Why the last automatic catalog refresh failed. Exception messages are never kept:
# httpx puts the environment's proxy URL in them, credentials included.
CatalogRefreshError = Literal[
    "timeout", "proxy", "connect", "http_status", "http", "too_large",
    "structure", "rate_jump", "rate_order", "write", "child", "other",
]
# The only upstream text a refresh passes on: a model name from the fetched table, and only
# when it is made of the characters model names use; any other name is not reported.
REFRESH_MODEL_NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$"
# Why a refresh left a model's table entry out (its bundled records stay): a long-context
# threshold other than 272k, or long-context rates without an input limit above it.
CatalogSkipReason = Literal["other_threshold", "contradictory_bands"]


# A local catalog file present but not used: unreadable or invalid, or older than the bundled catalog.
LocalCatalogProblem = Literal["invalid", "superseded"]


# How a rate's prices were verified: by a person against OpenAI's pages, or fetched from
# LiteLLM's public price table and checked by no one (task 79ba5f70). Read from the
# rate's notes (services.pricing.rate_verification), never stored as a field of its own.
RateVerification = Literal["manual", "fetched"]


class PricingCatalogChoice(BaseModel):
    """The catalog in use, where it came from, and why a local file present was not used."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    catalog: PricingCatalog
    origin: Literal["explicit", "env", "local", "bundled"]
    local_problem: LocalCatalogProblem | None = None


class PricingRefreshDiagnostics(BaseModel):
    """How an automatic catalog refresh ended, or nothing while it has not (task 79ba5f70).

    The one definition of these fields and their constraints: the refresh child
    replies them (services.pricing_refresh) and the attempt records them
    (PricingRefreshAttempt), so a reply the parent accepted is always recorded.
    ``error`` and what it names belong to a failed outcome only. No text of the
    failure is kept: the code is described where it is shown.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    outcome: Literal["updated", "unchanged", "failed"] | None = None
    error: CatalogRefreshError | None = None
    # The model the failed check named.
    error_model: str | None = Field(default=None, pattern=REFRESH_MODEL_NAME_PATTERN)
    # The HTTP status of an http_status failure, a label such as "404".
    error_status: str | None = Field(default=None, pattern=r"^[1-5][0-9]{2}$")
    # The table's models the refresh left out (their bundled records stay), counted by reason.
    skipped: dict[CatalogSkipReason, Annotated[int, Field(ge=1)]] = Field(
        default_factory=dict, json_schema_extra={"dimension": "count"},
    )

    @model_validator(mode="after")
    def validate_outcome(self) -> PricingRefreshDiagnostics:
        if (self.outcome == "failed") != (self.error is not None):
            raise ValueError("a failed refresh names its error, and only a failed one")
        if self.error_model is not None and self.error is None:
            raise ValueError("only a failed check names a model")
        if (self.error == "http_status") != (self.error_status is not None):
            raise ValueError("an HTTP status belongs to an http_status failure, and always comes with it")
        if self.skipped and self.outcome is None:
            raise ValueError("models are left out by a refresh that ended")
        return self


class PricingRefreshAttempt(BaseModel):
    """One automatic catalog refresh: when it started and how it ended, recorded together.

    Beside ``started_at`` it holds a PricingRefreshDiagnostics field by field (the
    shape the API serves) and is checked by that model alone: ``outcome`` stays None
    until the attempt ends (it is under way, or the process ended first).
    """

    model_config = ConfigDict(extra="forbid")

    started_at: AwareDatetime
    outcome: Literal["updated", "unchanged", "failed"] | None = None
    error: CatalogRefreshError | None = None
    error_model: str | None = None
    error_status: str | None = None
    skipped: dict[CatalogSkipReason, int] = Field(default_factory=dict, json_schema_extra={"dimension": "count"})

    @model_validator(mode="after")
    def validate_diagnostics(self) -> PricingRefreshAttempt:
        PricingRefreshDiagnostics.model_validate(self.model_dump(exclude={"started_at"}))
        return self

    @classmethod
    def ended(cls, started_at: datetime, diagnostics: PricingRefreshDiagnostics) -> PricingRefreshAttempt:
        """The attempt that started at ``started_at`` and ended as ``diagnostics`` say."""
        return cls(started_at=started_at, **diagnostics.model_dump())


class PricingCatalogInUse(BaseModel):
    """The catalog in use at an account read: version and content, where it came from, and
    how and when its rates were verified."""

    model_config = ConfigDict(extra="forbid")

    version: str = Field(min_length=1)
    catalog_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    verified_at: AwareDatetime
    origin: Literal["env", "local", "bundled"]
    verification: RateVerification
    local_problem: LocalCatalogProblem | None = None


class PricingAutoUpdate(BaseModel):
    """Read-only automatic price check status. The original diagnostics describe Codex."""

    model_config = ConfigDict(extra="forbid")

    last_attempt: PricingRefreshAttempt | None = None
    last_success_at: AwareDatetime | None = None
    claude_last_attempt: PricingRefreshAttempt | None = None
    claude_last_success_at: AwareDatetime | None = None
    # Supplied at read time only. Local configuration and installed versions do not belong to an attempt.
    configured: bool = False
    codex_catalog: PricingCatalogInUse | None = None
    claude_catalog: PricingCatalogInUse | None = None


class PricingRequestLine(BaseModel):
    """Observed tokens for one request; input includes both cache categories.

    Omitted cache counts explicitly default to zero. Reasoning is already an
    output subset and must not be supplied as a second chargeable category.
    """

    model_config = ConfigDict(extra="forbid")

    request_id: str = Field(min_length=1)
    model: str = Field(min_length=1)
    service_tier: str = Field(min_length=1, max_length=256, pattern=r".*\S.*")
    input_tokens: int = Field(
        strict=True, ge=0, json_schema_extra={"dimension": "token", "metric": "usage_sum"},
    )
    output_tokens: int = Field(
        strict=True, ge=0, json_schema_extra={"dimension": "token", "metric": "usage_sum"},
    )
    cached_input_tokens: int = Field(
        default=0, strict=True, ge=0,
        description="Cached reads included in input_tokens; omitted means zero.",
        json_schema_extra={"dimension": "token", "metric": "usage_sum"},
    )
    cache_write_input_tokens: int = Field(
        default=0, strict=True, ge=0,
        description="Cache writes included in input_tokens; omitted means zero.",
        json_schema_extra={"dimension": "token", "metric": "usage_sum"},
    )

    @model_validator(mode="after")
    def validate_cache_counts(self) -> PricingRequestLine:
        if self.cached_input_tokens + self.cache_write_input_tokens > self.input_tokens:
            raise ValueError("cached reads plus cache writes must not exceed input_tokens")
        return self


class PricingQuoteRequest(BaseModel):
    """A bounded set of explicitly identified requests for catalog pricing."""

    model_config = ConfigDict(extra="forbid")

    requests: list[PricingRequestLine] = Field(min_length=1, max_length=1000)

    @model_validator(mode="after")
    def validate_unique_request_ids(self) -> PricingQuoteRequest:
        if len({request.request_id for request in self.requests}) != len(self.requests):
            raise ValueError("request_id must be unique within the quote")
        return self


class PricingQuoteItem(BaseModel):
    """A price or an explicit coverage gap for one request."""

    model_config = ConfigDict(extra="forbid")

    request_id: str
    model: str
    canonical_model: str | None
    service_tier: str = Field(min_length=1, max_length=256, pattern=r".*\S.*")
    status: Literal["priced", "unpriced"]
    reason: str | None
    amount_usd: Decimal | None = Field(
        ge=0, allow_inf_nan=False, json_schema_extra={"dimension": "money_usd"},
    )
    rate_record: PricingRateRecord | None

    @model_validator(mode="after")
    def validate_price_status(self) -> PricingQuoteItem:
        if self.status == "priced":
            if self.amount_usd is None or self.rate_record is None or self.reason is not None:
                raise ValueError("priced items require an amount and rate record, without a gap reason")
        elif self.amount_usd is not None or not self.reason:
            raise ValueError("unpriced items require a gap reason and null amount")
        return self


class PricingVerificationSignal(BaseModel):
    """Verification age of rates actually used in the latest local sample."""

    model_config = ConfigDict(extra="forbid")

    model: str = Field(min_length=1)
    canonical_model: str | None = Field(min_length=1)
    status: Literal["fresh", "stale", "unverified", "unpriced"]
    verified_at: AwareDatetime | None
    # Fetched when any rate used was fetched rather than verified by a person; None without a rate.
    verification: RateVerification | None = None
    missing_price: bool = Field(strict=True)

    @model_validator(mode="after")
    def validate_verification_state(self) -> PricingVerificationSignal:
        if (self.status in {"fresh", "stale"}) != (self.verified_at is not None):
            raise ValueError("only age-verified rates may carry a verification timestamp")
        if (self.status == "unpriced") != (self.verification is None):
            raise ValueError("every applied rate names how it was verified, and only an applied rate")
        if self.status == "unpriced" and not self.missing_price:
            raise ValueError("unpriced verification signals require a coverage gap")
        return self


class PricingQuoteResponse(BaseModel):
    """Catalog API-equivalent amounts, with a null total if coverage is partial."""

    model_config = ConfigDict(extra="forbid")

    basis: Literal["api_equivalent_at_catalog_version"] = "api_equivalent_at_catalog_version"
    currency: Literal["USD"] = "USD"
    catalog_version: str
    catalog_sha256: str
    verified_at: AwareDatetime
    request_count: int = Field(strict=True, ge=0, json_schema_extra={"dimension": "count"})
    priced_request_count: int = Field(strict=True, ge=0, json_schema_extra={"dimension": "count"})
    unpriced_request_count: int = Field(strict=True, ge=0, json_schema_extra={"dimension": "count"})
    complete: bool
    total_usd: Decimal | None = Field(
        ge=0, allow_inf_nan=False, json_schema_extra={"dimension": "money_usd"},
    )
    priced_subtotal_usd: Decimal = Field(
        ge=0, allow_inf_nan=False, json_schema_extra={"dimension": "money_usd"},
    )
    items: list[PricingQuoteItem]
    missing_models: list[str]

    @model_validator(mode="after")
    def validate_quote_totals(self) -> PricingQuoteResponse:
        priced = [item for item in self.items if item.status == "priced"]
        if (
            self.request_count != len(self.items)
            or self.priced_request_count != len(priced)
            or self.unpriced_request_count != len(self.items) - len(priced)
        ):
            raise ValueError("quote request counts must match its items")
        if self.complete != (self.unpriced_request_count == 0):
            raise ValueError("quote completeness must match its coverage")
        if self.complete:
            if self.total_usd != self.priced_subtotal_usd:
                raise ValueError("complete quote total must equal the priced subtotal")
        elif self.total_usd is not None:
            raise ValueError("incomplete quote total must be null")
        amounts = [item.amount_usd for item in priced]
        nonzero = [amount for amount in amounts if amount]
        with localcontext() as context:
            if nonzero:
                context.prec = max(
                    28,
                    max(amount.adjusted() for amount in nonzero)
                    - min(int(amount.as_tuple().exponent) for amount in nonzero)
                    + len(str(len(amounts))) + 2,
                )
            subtotal = sum(amounts, Decimal(0))
        if self.priced_subtotal_usd != subtotal:
            raise ValueError("priced subtotal must equal the sum of priced items")
        return self


class PricingClaudeRates(BaseModel):
    """First-party USD per million tokens. Cache writes are priced by retention time."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    input: Decimal = Field(gt=0, allow_inf_nan=False, json_schema_extra={"dimension": "usd_per_million"})
    output: Decimal = Field(gt=0, allow_inf_nan=False, json_schema_extra={"dimension": "usd_per_million"})
    cache_write_5m: Decimal | None = Field(
        gt=0, allow_inf_nan=False, json_schema_extra={"dimension": "usd_per_million"},
    )
    cache_write_1h: Decimal | None = Field(
        gt=0, allow_inf_nan=False, json_schema_extra={"dimension": "usd_per_million"},
    )
    cache_read: Decimal | None = Field(
        gt=0, allow_inf_nan=False, json_schema_extra={"dimension": "usd_per_million"},
    )

    @field_validator("*", mode="before")
    @classmethod
    def validate_decimal_source(cls, value: Any) -> Any:
        return PricingRates.validate_decimal_source(value)

    @field_validator("*")
    @classmethod
    def require_exact_picos(cls, value: Decimal | None) -> Decimal | None:
        if value is None:
            return None
        # One USD per million tokens is 1,000,000 picodollars per token.
        if 1_000_000 % value.as_integer_ratio()[1]:
            raise ValueError("a per-million rate must yield whole picodollars per token")
        return value


class PricingClaudeRateRecord(BaseModel):
    """One speed and inclusive prompt interval, counting both cache reads and writes."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    model: str = Field(min_length=1)
    speed: Literal["standard", "fast"]
    min_input_tokens: int = Field(strict=True, ge=0, json_schema_extra={"dimension": "token", "metric": "usage_sum"})
    max_input_tokens: int | None = Field(
        strict=True, ge=0, json_schema_extra={"dimension": "token", "metric": "usage_sum"},
    )
    rates: PricingClaudeRates
    source_url: str
    verified_at: AwareDatetime
    effective_from: AwareDatetime | None = None

    @field_validator("source_url")
    @classmethod
    def validate_source_url(cls, value: str) -> str:
        parsed = urlsplit(value)
        if value != LITELLM_TABLE_URL and (parsed.scheme != "https" or parsed.netloc != "platform.claude.com"):
            raise ValueError("expected the LiteLLM table or an official Claude Platform HTTPS reference")
        return value

    @model_validator(mode="after")
    def validate_interval(self) -> PricingClaudeRateRecord:
        if self.max_input_tokens is not None and self.max_input_tokens < self.min_input_tokens:
            raise ValueError("inverted prompt interval")
        return self


class PricingClaudeUnpricedModel(BaseModel):
    """An observed spelling without a published Claude API rate or an established alias."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    model: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    source_url: str
    verified_at: AwareDatetime

    @field_validator("source_url")
    @classmethod
    def validate_source_url(cls, value: str) -> str:
        return PricingClaudeRateRecord.validate_source_url(value)


class PricingClaudeCatalog(BaseModel):
    """Separate from the OpenAI snapshots stored with Codex amounts."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = Field(json_schema_extra={"dimension": "non_numeric"})
    version: str = Field(min_length=1)
    currency: Literal["USD"]
    records: list[PricingClaudeRateRecord]
    unpriced_models: list[PricingClaudeUnpricedModel]
    in_use_from: AwareDatetime | None = None

    @field_validator("schema_version", mode="before")
    @classmethod
    def validate_schema_version(cls, value: Any) -> Any:
        return PricingCatalog.validate_schema_version(value)

    @model_validator(mode="after")
    def validate_coverage(self) -> PricingClaudeCatalog:
        priced = {record.model for record in self.records}
        unknown = {entry.model for entry in self.unpriced_models}
        if priced & unknown or len(unknown) != len(self.unpriced_models):
            raise ValueError("an unpriced model must be unique and have no rates")
        groups: dict[tuple[str, str, datetime | None], list[PricingClaudeRateRecord]] = {}
        for record in self.records:
            groups.setdefault((record.model, record.speed, record.effective_from), []).append(record)
        for group in groups.values():
            group.sort(key=lambda row: row.min_input_tokens)
            for left, right in zip(group, group[1:]):
                if left.max_input_tokens is None or left.max_input_tokens >= right.min_input_tokens:
                    raise ValueError("overlapping prompt intervals")
        return self


class PricingClaudeRequest(BaseModel):
    """One Claude response. Ordinary input excludes cache reads and both write durations."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    model: str | None
    speed: str | None = None
    service_tier: str | None = None
    bucket_epoch: int | None = Field(default=None, strict=True, ge=0, json_schema_extra={"dimension": "count"})
    input_tokens: int = Field(strict=True, ge=0, json_schema_extra={"dimension": "token", "metric": "usage_sum"})
    output_tokens: int = Field(strict=True, ge=0, json_schema_extra={"dimension": "token", "metric": "usage_sum"})
    cache_read_input_tokens: int = Field(
        strict=True, ge=0, json_schema_extra={"dimension": "token", "metric": "usage_sum"},
    )
    cache_creation_input_tokens: int = Field(
        strict=True, ge=0, json_schema_extra={"dimension": "token", "metric": "usage_sum"},
    )
    ephemeral_5m_input_tokens: int | None = Field(
        default=None, strict=True, ge=0, json_schema_extra={"dimension": "token", "metric": "usage_sum"},
    )
    ephemeral_1h_input_tokens: int | None = Field(
        default=None, strict=True, ge=0, json_schema_extra={"dimension": "token", "metric": "usage_sum"},
    )


class PricingClaudeBucket(BaseModel):
    """Price of the measured requests for one host session, quarter, model and tier."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    amount_pico_usd: int | None = Field(strict=True, ge=0, json_schema_extra={"dimension": "money_usd"})
    priced_requests: int = Field(strict=True, ge=0, json_schema_extra={"dimension": "count"})

    @model_validator(mode="after")
    def require_amount_for_priced_requests(self) -> PricingClaudeBucket:
        if (self.amount_pico_usd is None) != (self.priced_requests == 0):
            raise ValueError("a bucket has an amount exactly when it has priced requests")
        return self


class PricingClaudeQuote(BaseModel):
    """An exact integer amount in trillionths of a US dollar, or an explicit coverage gap."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    amount_pico_usd: int | None = Field(default=None, strict=True, ge=0, json_schema_extra={"dimension": "money_usd"})
    reason: str | None = Field(default=None, min_length=1)
    rate_record: PricingClaudeRateRecord | None = None

    @model_validator(mode="after")
    def validate_result(self) -> PricingClaudeQuote:
        if self.amount_pico_usd is None:
            if not self.reason or self.rate_record is not None:
                raise ValueError("an unpriced request requires a reason and no applied rate")
        elif self.rate_record is None or self.reason is not None:
            raise ValueError("a priced request requires its applied rate and no failure reason")
        return self


class PricingAccount(BaseModel):
    """A local account label keyed by a hash, without raw account credentials."""

    model_config = ConfigDict(extra="forbid")

    account_key: str = Field(pattern=r"^[0-9a-f]{64}$")
    label: str = Field(min_length=1)
    created_at: AwareDatetime


class PricingQuotaSnapshot(BaseModel):
    """An observed quota percentage for one account, bucket and reset window."""

    model_config = ConfigDict(extra="forbid")

    snapshot_id: str = Field(min_length=1)
    account_key: str = Field(pattern=r"^[0-9a-f]{64}$")
    limit_id: str = Field(min_length=1)
    used_percent: Decimal = Field(
        ge=0, le=100, allow_inf_nan=False, json_schema_extra={"dimension": "percent"},
    )
    window_duration_ms: int = Field(strict=True, gt=0, json_schema_extra={"dimension": "duration_ms"})
    resets_at: AwareDatetime
    observed_at: AwareDatetime
    source: Literal["codex_app_server", "user_import"]


class PricingMonitorSettings(BaseModel):
    """Explicit account sampling preferences while the API is running."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(default=False, strict=True)
    interval_ms: int = Field(
        default=1800000, strict=True, ge=30000, le=1800000,
        json_schema_extra={"dimension": "duration_ms"},
    )

    @field_validator("interval_ms", mode="wrap")
    @classmethod
    def validate_stored_interval(
        cls, value: Any, handler: ValidatorFunctionWrapHandler, info: ValidationInfo,
    ) -> int:
        # Only repository decoding may retain a previously valid longer period.
        if (
            isinstance(info.context, dict) and info.context.get("stored_monitor_settings") is True
            and type(value) is int and 1800000 < value <= 86400000
        ):
            return value
        return handler(value)


class PricingMonitorState(BaseModel):
    """Public account sampling state without internal lease credentials."""

    model_config = ConfigDict(extra="forbid")

    account_key: str = Field(pattern=r"^[0-9a-f]{64}$")
    settings: PricingMonitorSettings = Field(default_factory=PricingMonitorSettings)
    revision: int = Field(default=0, strict=True, ge=0, json_schema_extra={"dimension": "count"})
    status: Literal["disabled", "waiting", "sampling", "error", "paused_account_changed"] = "disabled"
    last_started_at: AwareDatetime | None = None
    last_finished_at: AwareDatetime | None = None
    next_run_at: AwareDatetime | None = None
    last_error: str | None = None
    # A due round skipped because no local Codex activity happened since the last
    # successful capture (idle rounds still capture every 2 hours).
    last_skipped_at: AwareDatetime | None = None
    runtime_running: bool = False


class PlanUsageSnapshot(BaseModel):
    """One native account activity observation paired with a usage window.

    Source distinguishes delayed provider profiles from forward-only local
    login-bound samples. Profile receipt times do not prove data coverage.
    Local samples use a persisted binding and exact log cutoff, but do not
    promise cross-device account completeness or retrospective attribution.
    """

    model_config = ConfigDict(extra="forbid")

    snapshot_id: str = Field(min_length=1)
    account_key: str = Field(pattern=r"^[0-9a-f]{64}$")
    limit_id: str = Field(min_length=1)
    window_duration_ms: int = Field(strict=True, gt=0, json_schema_extra={"dimension": "duration_ms"})
    resets_at: AwareDatetime
    observed_at: AwareDatetime
    used_percent: int = Field(strict=True, ge=0, le=100, json_schema_extra={"dimension": "percent"})
    activity_observed_at: AwareDatetime | None
    activity_tokens: int | None = Field(
        strict=True, ge=0, le=9_007_199_254_740_991,
        json_schema_extra={"dimension": "token", "metric": "native_activity"},
    )
    activity_scope: str | None = Field(pattern=r"^[0-9a-f]{64}$")
    source: Literal["codex_account_activity", "codex_local_logs"] = "codex_account_activity"
    activity_binding_at: AwareDatetime | None = None
    # Persist mapping evidence separately from the forward-only usage baseline.
    # Config rewrites must not invalidate earlier, already verified settings.
    activity_provider_configured_at: AwareDatetime | None = None
    # The usage journal position consumed through this observation: the next
    # sample consumes facts recorded after it, including ones that arrive late.
    activity_journal_seq: int | None = Field(
        default=None, strict=True, ge=0, json_schema_extra={"dimension": "count"},
    )

    @model_validator(mode="after")
    def validate_activity_pair(self) -> PlanUsageSnapshot:
        presence = (
            self.activity_tokens is not None, self.activity_scope is not None,
            self.activity_observed_at is not None,
        )
        if any(presence) and not all(presence):
            raise ValueError("activity counter, scope and observation time must be present together")
        if self.activity_observed_at is not None:
            age = (self.observed_at - self.activity_observed_at).total_seconds()
            if not 0 <= age <= 60:
                raise ValueError("activity and allowance must be observed within the same bounded capture")
        if self.source == "codex_local_logs":
            if all(presence):
                if self.activity_binding_at is None or self.activity_binding_at > self.observed_at:
                    raise ValueError("local activity requires its source binding start")
                if self.activity_observed_at != self.observed_at:
                    raise ValueError("local activity cutoff must equal the allowance observation")
            elif self.activity_binding_at is not None:
                raise ValueError("unavailable local activity must not claim a binding interval")
        elif self.activity_binding_at is not None:
            raise ValueError("profile activity has no local source binding")
        if self.activity_provider_configured_at is not None and (
            self.source != "codex_local_logs" or self.activity_binding_at is None
            or self.activity_provider_configured_at > self.activity_binding_at
        ):
            raise ValueError("provider mapping evidence requires an existing local binding")
        if self.activity_journal_seq is not None and self.activity_binding_at is None:
            raise ValueError("a journal position requires an existing local binding")
        return self


class PricingPlanAnchorReset(BaseModel):
    """Select the latest saved main-bucket observation on the server."""

    model_config = ConfigDict(extra="forbid")

    limit_id: Literal["codex"]
    window_duration_ms: int = Field(strict=True, gt=0, json_schema_extra={"dimension": "duration_ms"})


class PricingPlanAnchor(BaseModel):
    """Persistent manual statistics boundary, separate from immutable samples."""

    model_config = ConfigDict(extra="forbid")

    account_key: str = Field(pattern=r"^[0-9a-f]{64}$")
    limit_id: Literal["codex"]
    window_duration_ms: int = Field(strict=True, gt=0, json_schema_extra={"dimension": "duration_ms"})
    snapshot_id: str = Field(min_length=1)
    observed_at: AwareDatetime
    used_percent: int = Field(strict=True, ge=0, le=100, json_schema_extra={"dimension": "percent"})
    resets_at: AwareDatetime
    reset_at: AwareDatetime
    revision: int = Field(strict=True, ge=1, json_schema_extra={"dimension": "count"})

    @model_validator(mode="after")
    def validate_boundary(self) -> PricingPlanAnchor:
        if not self.observed_at <= self.reset_at < self.resets_at:
            raise ValueError("a manual boundary requires a current saved observation")
        return self


class PricingCatalogPeriod(BaseModel):
    """A price catalog and the moment it came into use here; it stays in use until the next one's."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    in_use_from: AwareDatetime
    catalog: PricingCatalog


class PricingUsageCharge(BaseModel):
    """What one recorded response costs at API prices, and what that rests on.

    ``priced`` is final. ``provisional`` is an amount at the standard tier of a run whose
    launch was not looked up yet, or may still be registered, and can correct it once.
    ``unpriced``: no catalog from the one in use when the response was made to the one of
    ``catalog_from`` prices it.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)
    response_id: str = Field(min_length=1, max_length=256)
    source_id: str | None = None  # the thread its usage counts under; null: only a plan's estimate counts it
    status: Literal["priced", "provisional", "unpriced"]
    catalog_from: AwareDatetime
    model: str | None = None
    canonical_model: str | None = None
    service_tier: str | None = None
    tier_basis: Literal["logged", "requested", "assumed"]
    amount_usd: Decimal | None = Field(
        default=None, ge=0, allow_inf_nan=False, json_schema_extra={"dimension": "money_usd"},
    )
    rate_verified_at: AwareDatetime | None = None
    rate_verification: RateVerification | None = None

    @model_validator(mode="after")
    def validate_amount(self) -> PricingUsageCharge:
        rate = (self.amount_usd, self.rate_verified_at, self.rate_verification)
        if any((value is None) != (self.status == "unpriced") for value in rate):
            raise ValueError("an amount comes with the rate it rests on, and an unpriced response has neither")
        return self


class PricingPlanCatalogUse(BaseModel):
    """How many requests of an estimate were priced at one catalog, in use since ``in_use_from``.

    Usage from before the first catalog was noted is priced at that one.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: str = Field(min_length=1)
    catalog_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    in_use_from: AwareDatetime
    request_count: int = Field(gt=0, strict=True, json_schema_extra={"dimension": "count"})


# An estimate names at most this many unpriced models (sorted); more are counted only.
PRICING_UNPRICED_MODELS_MAX = 20


class PricingPlanCapacityEstimate(BaseModel):
    """What a quota window is worth at API prices, extrapolated from the account's recorded usage.

    ``estimated_total_usd`` is ``delta_usd`` (the account's requests since ``interval_start``)
    over the percentage used since then. It is given only when the logs written since then have
    been read up to ``observed_at`` and what they hold is priced; otherwise ``reason_code``
    says what is missing.
    """

    model_config = ConfigDict(extra="forbid")

    account_key: str = Field(pattern=r"^[0-9a-f]{64}$")
    limit_id: str = Field(min_length=1)
    window_duration_ms: int = Field(strict=True, gt=0, json_schema_extra={"dimension": "duration_ms"})
    resets_at: AwareDatetime
    observed_at: AwareDatetime
    used_percent: int | None = Field(strict=True, ge=0, le=100, json_schema_extra={"dimension": "percent"})
    status: Literal["estimated", "collecting", "unavailable", "expired"]
    # local_usage_incomplete: logs are still unread, or requests read from them not priced yet
    # (pending_*), or how far they were read is unknown. local_usage_unavailable: no log
    # directory, or nothing of this account in it.
    reason_code: Literal[
        "bucket_activity_unattributed", "local_usage_incomplete", "local_usage_unavailable",
        "pricing_unavailable", "pricing_incomplete",
    ] | None = None
    source: Literal["codex_local_logs"] = "codex_local_logs"
    estimated_total_usd: Decimal | None = Field(
        default=None, gt=0, allow_inf_nan=False, json_schema_extra={"dimension": "money_usd"},
    )
    delta_usd: Decimal | None = Field(
        default=None, ge=0, allow_inf_nan=False, json_schema_extra={"dimension": "money_usd"},
    )
    delta_used_percent: int | None = Field(
        default=None, strict=True, ge=0, le=100, json_schema_extra={"dimension": "percent"},
    )
    interval_start: AwareDatetime | None = None
    # The sample counted from (chosen by the user, or where the percentage last fell);
    # None when counting from the window's start.
    start_snapshot_id: str | None = None
    end_snapshot_id: str
    pending_file_count: int | None = Field(
        default=None, ge=0, strict=True, json_schema_extra={"dimension": "count"},
    )
    pending_bytes: int | None = Field(default=None, ge=0, strict=True, json_schema_extra={"dimension": "count"})
    pending_request_count: int | None = Field(
        default=None, ge=0, strict=True, json_schema_extra={"dimension": "count"},
    )
    priced_request_count: int | None = Field(
        default=None, ge=0, strict=True, json_schema_extra={"dimension": "count"},
    )
    assumed_tier_request_count: int | None = Field(
        default=None, ge=0, strict=True, json_schema_extra={"dimension": "count"},
    )
    requested_tier_request_count: int | None = Field(
        default=None, ge=0, strict=True, json_schema_extra={"dimension": "count"},
    )
    # Models used in this interval that no catalog so far prices: their usage
    # contributes nothing to the amount, so the page names them instead.
    unpriced_models: list[str] = Field(default_factory=list, max_length=PRICING_UNPRICED_MODELS_MAX)
    unpriced_request_count: int | None = Field(
        default=None, ge=0, strict=True, json_schema_extra={"dimension": "count"},
    )
    # Usage of the same interval that could not be told to belong to one account; not in delta_usd.
    unattributed_request_count: int | None = Field(
        default=None, ge=0, strict=True, json_schema_extra={"dimension": "count"},
    )
    pricing_mode: Literal["standard_equivalent", "logged_tier", "launch_requested"] | None = None
    # The catalogs the priced requests were priced at, each at the one in use when it was made.
    price_catalogs: list[PricingPlanCatalogUse] = Field(default_factory=list)
    price_verification: list[PricingVerificationSignal] = Field(default_factory=list)

    @field_validator("estimated_total_usd", "delta_usd", mode="before")
    @classmethod
    def validate_decimal_source(cls, value: Any) -> Any:
        if value is not None and not isinstance(value, (str, Decimal)):
            raise ValueError("plan values must be decimal strings")
        return value

    @model_validator(mode="after")
    def validate_prediction(self) -> PricingPlanCapacityEstimate:
        if bool(self.price_catalogs) != (self.pricing_mode is not None) or (
            sum(used.request_count for used in self.price_catalogs) != (self.priced_request_count or 0)
        ):
            raise ValueError("every priced request names the catalog it was priced at")
        if (self.status == "estimated") != (self.estimated_total_usd is not None):
            raise ValueError("a total is given for an estimated window, and only for one")
        if self.status == "estimated":
            if not (self.delta_usd and self.delta_used_percent and self.priced_request_count
                    and self.interval_start is not None):
                raise ValueError("an estimate requires priced usage over a positive percentage")
            if self.reason_code not in (None, "pricing_incomplete"):
                raise ValueError("an estimate requires complete local usage")
        elif self.delta_usd:
            raise ValueError("usage without an estimate is not an amount to show")
        if self.status == "expired" and self.used_percent is not None:
            raise ValueError("expired pricing cannot claim a current percentage")
        return self


class CodexUsageTokens(BaseModel):
    """Raw native_activity counters; missing is not zero and counters are not additive."""

    model_config = ConfigDict(extra="forbid")
    input_tokens: int | None = Field(default=None, strict=True, ge=0)
    cached_input_tokens: int | None = Field(default=None, strict=True, ge=0)
    cache_write_input_tokens: int | None = Field(default=None, strict=True, ge=0)
    output_tokens: int | None = Field(default=None, strict=True, ge=0)
    reasoning_output_tokens: int | None = Field(default=None, strict=True, ge=0)
    total_tokens: int | None = Field(default=None, strict=True, ge=0)


class UsageBucket(BaseModel):
    """One source's ``usage_sum`` in one UTC bucket, for one observed model and service tier.

    The time-bucketed usage ledger's row (docs/usage-overview-design.md §4; bucket
    arithmetic in aiteam.usage_tally). ``bucket_epoch`` is the UTC epoch second the
    bucket starts at. The four layers
    stay apart and there is no total (TOKEN_LAYERS); a layer the harness does not
    measure is None, never 0. ``requests`` counts billed replies, each request id
    once. Model and tier are the observed identifiers, empty when unknown.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")
    bucket_epoch: int = Field(strict=True, ge=0, multiple_of=USAGE_BUCKET_SECONDS)
    model: str = Field(default="", max_length=256)
    service_tier: str = Field(default="", max_length=256)
    input_tokens: int | None = Field(default=None, strict=True, ge=0)
    output_tokens: int | None = Field(default=None, strict=True, ge=0)
    cache_creation_tokens: int | None = Field(default=None, strict=True, ge=0)
    cache_read_tokens: int | None = Field(default=None, strict=True, ge=0)
    requests: int = Field(strict=True, ge=1)


class UsageImportProject(BaseModel):
    """An exported project and the local project it currently contributes to, if any."""

    id: str
    name: str
    scope_id: str
    project_id: str | None = None


class UsageImportItem(BaseModel):
    """One computer and what remains of its imports in this ledger."""

    computer_id: str
    name: str
    requests: int
    first_bucket: AwareDatetime | None
    last_bucket: AwareDatetime | None
    exported_at: AwareDatetime
    imported_at: AwareDatetime
    complete: bool
    projects: list[UsageImportProject]


class UsageImportResult(BaseModel):
    """Counts on the import surface. Amounts travel only in the downloaded file."""

    computer_id: str
    name: str
    added_requests: int
    existing_requests: int


class UsageImportChange(BaseModel):
    """An optional display name and changes to the remote-to-local project assignments."""

    model_config = ConfigDict(extra="forbid")
    name: SingleLineText | None = Field(default=None, min_length=1, max_length=255)
    projects: dict[str, str | None] = Field(default_factory=dict)


class UsageSeriesGrain(enum.StrEnum):
    """How long one step of a usage series is: a local day or a local hour."""

    DAY = "day"
    HOUR = "hour"


# The lengths a series up to now comes in, in steps of its grain.
USAGE_SERIES_SPANS: dict[UsageSeriesGrain, tuple[int, ...]] = {
    UsageSeriesGrain.DAY: (7, 30, 90, 365),
    UsageSeriesGrain.HOUR: (24, 48, 72),
}


class UsageSeriesGrouping(enum.StrEnum):
    """What a usage series is split by."""

    MODEL = "model"
    PROJECT = "project"
    NODE = "node"
    NONE = "none"


# Group keys that name no single model, project or machine. The second is also the
# project filter's value for usage no project could be found for.
USAGE_GROUP_OTHER = "other"
USAGE_UNASSIGNED = "unassigned"
USAGE_GROUP_ALL = "all"


@dataclass(frozen=True)
class UsageScope:
    """Whose usage: one project (or ``USAGE_UNASSIGNED``), one machine, one host; None keeps all."""

    project: str | None = None
    origin: str | None = None
    harness: HarnessId | None = None

    def keeps(self, project: str | None, origin: str, harness: str) -> bool:
        wanted = None if self.project == USAGE_UNASSIGNED else self.project
        return ((self.project is None or project == wanted)
                and self.origin in (None, origin) and self.harness in (None, harness))


@dataclass(frozen=True)
class DayRange:
    """Consecutive days of this machine's calendar, the first and the last included."""

    first: date
    last: date

    @property
    def days(self) -> int:
        return (self.last - self.first).days + 1


@dataclass(frozen=True)
class SeriesQuery:
    """The steps and groups asked of a series, and whose usage: one query for both of its answers."""

    grain: UsageSeriesGrain
    span: int  # the last so many steps
    group_by: UsageSeriesGrouping
    scope: UsageScope
    fold: bool = True  # whether the groups without a colour are one, USAGE_GROUP_OTHER


class RangePreset(enum.StrEnum):
    """A range of time that ends now, as the overview page offers it."""

    LAST_24_HOURS = "24h"
    LAST_7_DAYS = "7d"
    LAST_30_DAYS = "30d"
    LAST_YEAR = "1y"
    ALL = "all"  # from the first day on record


@dataclass(frozen=True)
class OverviewQuery:
    """The range an overview counts, and whose usage: one query for both of its answers."""

    range: RangePreset | DayRange
    scope: UsageScope


class UsageStepState(enum.StrEnum):
    """What a step without a number means, and whether a number is all of it.

    Only MEASURED may be read as a quantity, zero included: no data is not zero.
    """

    MEASURED = "measured"  # metered; no values: nothing was used
    PARTIAL = "partial"  # one host's usage is there, another was active without metering
    UNMEASURED = "unmeasured"  # active, and none of it metered by the hour
    NO_RECORD = "no_record"  # before this database's first record
    UPCOMING = "upcoming"  # an hour of today that is still to come


class UsageSeriesValue(BaseModel):
    """One group's ``usage_sum`` in one step of a series: four layers apart, no total.

    A layer no row of the group measured is None, never 0.
    """

    model_config = ConfigDict(extra="forbid")
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_creation_tokens: int | None = None
    cache_read_tokens: int | None = None
    requests: int = Field(ge=1)


class UsageSeriesMember(BaseModel):
    """One of the groups folded into ``USAGE_GROUP_OTHER``; key and label as a group has them."""

    model_config = ConfigDict(extra="forbid")
    key: str
    label: str | None
    harness: str | None
    requests: int = Field(ge=1)


class UsageSeriesGroup(BaseModel):
    """A model, project or machine of a series.

    ``color`` is its place in the palette, 1 to 7: the same in every series of a
    grouping, whatever the filter and the days asked for; None for the groups that
    name nothing single.
    ``label`` is None where there is no name to give: an unrecorded model, a project
    that no longer exists, the machine of rows without an origin. A machine's label is
    its recorded origin; what to call it is the reader's (dashboard ``lib/nodes.ts``).
    """

    model_config = ConfigDict(extra="forbid")
    key: str
    label: str | None = None
    harness: str | None = None
    color: int | None = Field(default=None, ge=1, le=7)
    members: list[UsageSeriesMember] = Field(default_factory=list)


class UsageSeriesBucket(BaseModel):
    """One step of a series: a local day (``YYYY-MM-DD``) or the start of a local hour.

    ``unmeasured`` counts, per host, the sessions and dispatches open in the step whose
    usage is not metered (an empty key: rows that name no host). ``complete`` is whether
    the values are all there was: False too for a day filled in afterwards, from the
    transcripts still there. ``active`` is whether there was usage, or a session or
    dispatch began or was last active in the step; one merely left open says neither.
    """

    model_config = ConfigDict(extra="forbid")
    start: str
    state: UsageStepState
    complete: bool
    active: bool
    values: dict[str, UsageSeriesValue]
    unmeasured: dict[str, int]


class UsageMetering(BaseModel):
    """Since when a host's usage is metered by the hour, in local days.

    Before ``complete_from`` some of it may be missing. ``backfilled_until`` is the day
    live metering began, where older usage was filled in afterwards.
    """

    model_config = ConfigDict(extra="forbid")
    measured_from: str
    complete_from: str
    backfilled_until: str | None


class UsageSeries(BaseModel):
    """Usage over time (docs/usage-overview-design.md §5), in the service's local time.

    ``span`` is how many steps there are. ``coverage``, ``recorded_from`` and
    ``last_used_at`` speak of everything on record, whichever steps were asked for.
    """

    model_config = ConfigDict(extra="forbid")
    metric: Literal["usage_sum"] = "usage_sum"
    grain: UsageSeriesGrain
    span: int
    group_by: UsageSeriesGrouping
    utc_offset_minutes: int
    groups: list[UsageSeriesGroup]
    buckets: list[UsageSeriesBucket]
    coverage: dict[str, UsageMetering]
    recorded_from: str | None
    last_used_at: str | None
    generated_at: str


Series = TypeVar("Series")


class OverviewDays(BaseModel, Generic[Series]):
    """Consecutive days of an overview, one series of their usage for each way it is split."""

    model_config = ConfigDict(extra="forbid")
    first_day: str
    last_day: str
    model: Series
    project: Series


class OverviewRange(OverviewDays[Series], Generic[Series]):
    """The days a reader chose. ``each_project`` folds none, however many there are."""

    each_project: Series


class UsageOverview(BaseModel, Generic[Series]):
    """One screen of usage over time, out of one reading of the ledger (docs/usage-overview-design.md §5).

    The same time adds up to the same in every series of it: the year by day, and the range
    by day or, where it is a single day or the last 24 hours, by hour. Tokens and amounts
    are an answer each, with ``Series`` for what theirs is made of.
    """

    model_config = ConfigDict(extra="forbid")
    year: OverviewDays[Series]
    range: OverviewRange[Series]


class PricingUsageTransferRow(BaseModel):
    """One machine's settled usage and cost for one UTC quarter, model and tier."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    harness: str
    session: str
    agent: str | None
    bucket: int = Field(json_schema_extra={"dimension": "count"})
    model: str
    tier: str
    input_tokens: int | None = Field(json_schema_extra={"dimension": "token", "metric": "usage_sum"})
    output_tokens: int | None = Field(json_schema_extra={"dimension": "token", "metric": "usage_sum"})
    cache_creation_tokens: int | None = Field(json_schema_extra={"dimension": "token", "metric": "usage_sum"})
    cache_read_tokens: int | None = Field(json_schema_extra={"dimension": "token", "metric": "usage_sum"})
    requests: int = Field(json_schema_extra={"dimension": "count"})
    amount_pico_usd: int | None = Field(json_schema_extra={"dimension": "money_usd"})
    priced_requests: int | None = Field(json_schema_extra={"dimension": "count"})
    assumed_tier_requests: int | None = Field(json_schema_extra={"dimension": "count"})
    project: int | None = Field(json_schema_extra={"dimension": "count"})
    measured_at: str


class PricingUsageTransferFile(BaseModel):
    """Fully validated rows and only the header fields needed to install them."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    computer: dict[str, str]
    exported_at: AwareDatetime
    first_catalog: dict[str, str] | None
    claude_first_catalog: dict[str, str] | None = None
    projects: list[dict[str, str]]
    rows: list[PricingUsageTransferRow]
    digest: str


class PricingUsageSeriesValue(BaseModel):
    """What one group's requests in one step come to at API prices.

    ``amount_usd`` is null, never 0, while none of them has an amount; ``unpriced_requests``
    are not in it. ``assumed_tier_requests`` of the priced ones were taken at the standard tier
    because their log names none.
    """

    model_config = ConfigDict(extra="forbid")
    amount_usd: ExactAmount | None = Field(json_schema_extra={"dimension": "money_usd"})
    priced_requests: int = Field(ge=0, json_schema_extra={"dimension": "count"})
    unpriced_requests: int = Field(ge=0, json_schema_extra={"dimension": "count"})
    assumed_tier_requests: int = Field(ge=0, json_schema_extra={"dimension": "count"})


class PricingUsageSeriesBucket(BaseModel):
    """One step, with the start and group keys it has in the usage series.

    ``unpriced`` counts the requests without an amount by model (``PricingUnpricedUsage.key``),
    whatever the usage is split by.
    """

    model_config = ConfigDict(extra="forbid")
    start: str
    values: dict[str, PricingUsageSeriesValue]
    unpriced: dict[str, int] = Field(json_schema_extra={"dimension": "count"})


class PricingUnpricedUsage(BaseModel):
    """A host's model with requests that have no amount, and how many over the whole series."""

    model_config = ConfigDict(extra="forbid")
    key: str
    harness: str
    model: str | None
    requests: int = Field(ge=1, json_schema_extra={"dimension": "count"})


class PricingCatalogVersion(BaseModel):
    """The current price list for one host with amounts settled here."""

    model_config = ConfigDict(extra="forbid")
    harness: str
    version: str


class PricingFirstCatalog(BaseModel):
    """The first price catalog a machine noted, and the local moment it came into use there.

    What that machine used before is priced at it: which prices applied then was not recorded.
    """

    model_config = ConfigDict(extra="forbid")
    origin: str
    harness: str = HarnessId.CODEX.value
    version: str
    in_use_from: str


class PricingUsageSeries(BaseModel):
    """What usage over time costs at API prices (docs/usage-overview-design.md section 5).

    An equivalent, not a bill. The steps and group keys are those of the usage series asked
    for with the same parameters. ``unpriced_hosts`` have usage here and no prices yet: not
    one of their requests, whenever and wherever, has an amount. ``pending_requests`` are all
    this machine still has to price.

    ``catalog_version`` keeps the local Codex version for older clients.
    ``catalog_versions`` lists all hosts with a local amount in scope.
    Each host and computer in ``first_catalogs`` has an amount from before its own
    first price list. Imported files supply that list, sync does not.
    """

    model_config = ConfigDict(extra="forbid")
    basis: Literal["api_equivalent"] = "api_equivalent"
    currency: Literal["USD"] = "USD"
    buckets: list[PricingUsageSeriesBucket]
    unpriced: list[PricingUnpricedUsage]
    unpriced_hosts: list[str]
    pending_requests: int = Field(ge=0, json_schema_extra={"dimension": "count"})
    catalog_version: str | None
    catalog_versions: list[PricingCatalogVersion] = Field(default_factory=list)
    first_catalogs: list[PricingFirstCatalog]


# External exec retains minimal native observations, independently of account billing.
ExternalExecIdentifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/+-]{0,255}$")]
ExternalExecDiagnostic = Literal[
    "missing_usage", "invalid_event", "invalid_usage", "oversized_event",
    "spawn_failed", "signal_exit", "adapter_interrupted", "stream_incomplete",
    "event_failure", "error_event", "missing_thread_id", "missing_turn_id", "api_unavailable",
    "association_rejected", "association_quarantined", "parent_lost", "usage_zero_unverified",
    "process_cleanup_unverified",
]

ExternalExecAssociationReason = Literal["project_not_found", "task_not_found", "task_project_mismatch"]
ExternalExecAssociationStatus = Literal["unverified", "accepted", "rejected", "quarantined"]


class ExternalExecRegistration(BaseModel):
    """Explicit caller metadata; never inferred from login or working directory."""

    model_config = ConfigDict(extra="forbid")
    invocation_id: str = Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
    project_id: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    )
    task_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
    caller_harness: Literal["codex", "claude-code", "other", "unknown"] = "unknown"
    caller_session_id: ExternalExecIdentifier | None = None
    callee_harness: Literal["codex"] = "codex"
    source_namespace: str = Field(pattern=r"^[0-9a-f]{64}$")
    ephemeral: bool = Field(default=False, strict=True)
    started_at: AwareDatetime = Field(default_factory=utc_now)
    requested_service_tier: CodexServiceTier | None = None
    requested_model: ExternalExecIdentifier | None = None
    requested_reasoning_effort: ExternalExecIdentifier | None = None
    requested_metadata_source: Literal["wrapper_argv"] | None = None
    exec_mode: Literal["new", "resume", "fork", "review", "unknown"] = "unknown"

    @model_validator(mode="after")
    def task_requires_project(self) -> ExternalExecRegistration:
        if self.task_id is not None and self.project_id is None:
            raise ValueError("task_id requires explicit project_id")
        if self.requested_metadata_source is None and any((
            self.requested_service_tier, self.requested_model, self.requested_reasoning_effort,
        )):
            raise ValueError("requested metadata requires launch provenance")
        return self


class ExternalExecReceipt(BaseModel):
    """Native aggregate evidence, distinct from request and subscription counters."""

    model_config = ConfigDict(extra="forbid")
    receipt_id: ExternalExecIdentifier
    thread_id: ExternalExecIdentifier | None = None
    turn_id: ExternalExecIdentifier | None = None
    counting_level: Literal["turn_aggregate", "thread_aggregate", "unknown"] = "unknown"
    usage_evidence: Literal["reported", "zero_unverified"] = "reported"
    usage: CodexUsageTokens | None = Field(
        default=None, json_schema_extra={"dimension": "token", "metric": "native_activity"},
    )
    provider: ExternalExecIdentifier | None = None
    model: ExternalExecIdentifier | None = None
    service_tier: ExternalExecIdentifier | None = None
    account_key: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    metadata_source: Literal["explicit_observation", "unknown"] = "unknown"
    observed_at: AwareDatetime = Field(default_factory=utc_now)

    @model_validator(mode="after")
    def validate_evidence(self) -> ExternalExecReceipt:
        if self.metadata_source == "unknown" and any((self.provider, self.model, self.service_tier, self.account_key)):
            raise ValueError("pricing/account metadata requires explicit observation")
        tokens = self.usage
        if tokens is not None:
            if (tokens.input_tokens is not None and tokens.cached_input_tokens is not None
                    and tokens.cached_input_tokens > tokens.input_tokens):
                raise ValueError("cached input is a subset of input")
            if (tokens.output_tokens is not None and tokens.reasoning_output_tokens is not None
                    and tokens.reasoning_output_tokens > tokens.output_tokens):
                raise ValueError("reasoning output is a subset of output")
        return self


class ExternalExecFinish(BaseModel):
    model_config = ConfigDict(extra="forbid")
    thread_id: ExternalExecIdentifier | None = None
    status: Literal["completed", "failed", "interrupted"]
    exit_code: int | None = Field(default=None, strict=True)
    finished_at: AwareDatetime = Field(default_factory=utc_now)
    diagnostics: list[ExternalExecDiagnostic] = Field(default_factory=list, max_length=20)
    receipt_ids: list[ExternalExecIdentifier] | None = Field(default=None, max_length=10000)


class ExternalExecInvocation(ExternalExecRegistration):
    thread_id: ExternalExecIdentifier | None = None
    status: Literal["running", "completed", "failed", "interrupted"] = "running"
    exit_code: int | None = Field(default=None, strict=True)
    finished_at: AwareDatetime | None = None
    revision: int = Field(default=1, ge=1, strict=True)
    receipts: dict[ExternalExecIdentifier, ExternalExecReceipt] = Field(default_factory=dict, max_length=10000)
    diagnostics: list[ExternalExecDiagnostic] = Field(default_factory=list, max_length=20)
    association_status: ExternalExecAssociationStatus = "unverified"
    association_reason: ExternalExecAssociationReason | None = None
    requested_project_id: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    )
    requested_task_id: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    )



class ExternalExecQuarantineRegistration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    registration: ExternalExecRegistration
    reason_code: ExternalExecAssociationReason


ExternalExecReconciliationBucket = Literal[
    "unregistered_threads", "finished_without_usage", "tokens_without_complete_pricing",
    "external_without_journal", "registered_without_evidence", "running_invocations",
    "journal_project_unknown", "quarantined_invocations", "pricing_metadata_unverified",
]


class ExternalExecReconciliationItem(BaseModel):
    """Minimum identity facts only; no prompts, paths, tool output or credentials."""
    model_config = ConfigDict(extra="forbid")
    thread_id: ExternalExecIdentifier | None = None
    source_namespace: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    source: Literal["journal", "external_exec"] | None = None
    invocation_id: ExternalExecIdentifier | None = None
    agent_id: ExternalExecIdentifier | None = None
    status: Literal["running", "completed", "failed", "interrupted"] | None = None
    ephemeral: bool | None = None
    registered_globally: bool | None = None
    reasons: list[str] = Field(default_factory=list, max_length=16)
    association_reason: ExternalExecAssociationReason | None = None
    requested_project_id: ExternalExecIdentifier | None = None
    requested_task_id: ExternalExecIdentifier | None = None


class ExternalExecReconciliationScope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: ExternalExecIdentifier | None = None
    source_namespace: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    since: AwareDatetime | None = None
    until: AwareDatetime | None = None
    journal_project_attribution: Literal["unknown"] = "unknown"
    history: Literal["saved_evidence_only"] = "saved_evidence_only"
    registration_existence: Literal["global_all_saved_evidence"] = "global_all_saved_evidence"
    agent_source_namespace: Literal["unknown"] = "unknown"
    time_basis: dict[Literal["journal", "agents", "invocations"], str]


class ExternalExecReconciliationCounts(BaseModel):
    model_config = ConfigDict(extra="forbid")
    journal_observations: int = Field(ge=0)
    journal_threads: int = Field(ge=0)
    registered_codex_agents: int = Field(ge=0)
    external_invocations: int = Field(ge=0)
    discovered_threads: int = Field(ge=0)
    overlap_threads: int = Field(ge=0)


class ExternalExecReconciliationJournalStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cursor_count: int = Field(ge=0)
    incomplete_cursors: int = Field(ge=0)
    unknown_observation_times_in_sample: bool


class ExternalExecReconciliation(BaseModel):
    """Source counts are SQL totals; buckets/threads are bounded scan evidence."""
    model_config = ConfigDict(extra="forbid")
    observed_at: AwareDatetime
    scope: ExternalExecReconciliationScope
    counts: ExternalExecReconciliationCounts
    buckets: dict[ExternalExecReconciliationBucket, list[ExternalExecReconciliationItem]]
    bucket_counts: dict[ExternalExecReconciliationBucket, int]
    bucket_truncated: dict[ExternalExecReconciliationBucket, bool]
    bucket_offset: int = Field(ge=0)
    bucket_limit: int = Field(ge=0, le=50)
    sample_limit: int = Field(ge=1, le=500)
    summary: bool = False
    truncated: dict[Literal["journal", "agents", "invocations", "cursors"], bool]
    journal_status: ExternalExecReconciliationJournalStatus
    statements: list[str] = Field(max_length=12)


class ExternalExecInvocationCompact(ExternalExecRegistration):
    """SQL light projection for lists and paginated details."""
    thread_id: ExternalExecIdentifier | None = None
    status: Literal["running", "completed", "failed", "interrupted"] = "running"
    exit_code: int | None = None
    finished_at: AwareDatetime | None = None
    revision: int = Field(ge=1)
    association_status: ExternalExecAssociationStatus = "unverified"
    association_reason: ExternalExecAssociationReason | None = None
    requested_project_id: ExternalExecIdentifier | None = None
    requested_task_id: ExternalExecIdentifier | None = None
    diagnostics: list[ExternalExecDiagnostic] = Field(default_factory=list, max_length=20)
    receipts_count: int = Field(ge=0)
    usage_observed: bool
    receipts: dict[ExternalExecIdentifier, ExternalExecReceipt] = Field(default_factory=dict, max_length=100)
    receipts_offset: int = Field(default=0, ge=0)
    receipts_limit: int = Field(default=0, ge=0, le=100)
    receipts_truncated: bool = False


class CodexExecLaunchObservation(BaseModel):
    """Minimal CC Bash launch intent; a plan is not evidence of process startup."""

    model_config = ConfigDict(extra="forbid")
    launch_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    project_id: str | None = None
    caller_session_id: ExternalExecIdentifier
    tool_use_id: ExternalExecIdentifier
    command_index: int = Field(default=0, ge=0, strict=True)
    exec_mode: Literal["new", "resume", "fork", "review", "unknown"] = "unknown"
    requested_service_tier: CodexServiceTier | None = None
    requested_model: ExternalExecIdentifier | None = None
    requested_reasoning_effort: ExternalExecIdentifier | None = None
    requested_metadata_source: Literal["cc_bash_command"] = "cc_bash_command"
    state: Literal["planned", "unbound", "bound", "failed"] = "planned"
    binding_reason: Literal[
        "awaiting_completion", "complex_shell", "background_or_redirect", "not_json", "ephemeral",
        "missing_thread_started", "native_thread_unverified", "tool_failed", "multiple_launches",
        "missing_pre_event", "conflicting_thread", "dynamic_shell", "bound",
        "output_pending", "unsafe_output_file", "invalid_output_header", "stale_output_file", "output_path_conflict",
    ] = "awaiting_completion"
    pre_seen: bool = False
    execution_failed: bool = False
    background: bool = False
    source_namespace: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    thread_id: ExternalExecIdentifier | None = None
    turn_ids: list[ExternalExecIdentifier] = Field(default_factory=list, max_length=100)
    output_path: str | None = Field(default=None, max_length=2048)
    codex_home: str | None = Field(default=None, max_length=2048)
    output_file_key: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    started_at: AwareDatetime
    finished_at: AwareDatetime | None = None


class CodexLaunchTierEvidence(BaseModel):
    """A launch request with an exact owning native thread; never server tier proof."""

    model_config = ConfigDict(extra="forbid")
    launch_id: str = Field(min_length=1, max_length=256)
    source_namespace: str = Field(pattern=r"^[0-9a-f]{64}$")
    thread_id: ExternalExecIdentifier
    requested_service_tier: CodexServiceTier
    started_at: AwareDatetime
    finished_at: AwareDatetime | None = None
    turn_ids: list[ExternalExecIdentifier] = Field(default_factory=list, max_length=10000)
    binding_source: Literal["wrapper_thread_started", "cc_stdout_thread_started", "cc_output_header"]

    @model_validator(mode="after")
    def validate_launch_interval(self) -> CodexLaunchTierEvidence:
        if self.finished_at is not None and self.finished_at < self.started_at:
            raise ValueError("launch interval must not run backwards")
        return self


class CodexUsagePendingResponse(BaseModel):
    """A recorded response whose session log has not stated its usage window yet.

    The token fields (``native_activity``) only match a later count to this response.
    """

    model_config = ConfigDict(extra="forbid")
    response_id: str = Field(min_length=1, max_length=256)
    occurred_at: AwareDatetime
    input_tokens: int | None = Field(default=None, strict=True, ge=0)
    output_tokens: int | None = Field(default=None, strict=True, ge=0)


class CodexUsageWindow(BaseModel):
    """One usage window as a session log states it; ``resets_at`` is what tells accounts apart."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    duration_ms: int = Field(strict=True, gt=0, json_schema_extra={"dimension": "duration_ms"})
    resets_at: AwareDatetime


class CodexUsageWindowEvidence(BaseModel):
    """The usage windows a response was served under, as its own session log states them.

    Each account's window resets at its own moment, so this says whose usage the
    response is. The log's account name or login is neither read nor stored.
    """

    model_config = ConfigDict(extra="forbid")
    response_id: str = Field(min_length=1, max_length=256)
    occurred_at: AwareDatetime
    limit_id: str = Field(min_length=1, max_length=256)
    primary: CodexUsageWindow | None = None
    secondary: CodexUsageWindow | None = None


class CodexUsageContext(BaseModel):
    """Minimal parse context, with no authentication or conversation content."""

    model_config = ConfigDict(extra="forbid")
    session_id: str | None = Field(default=None, max_length=256)
    parent_thread_id: str | None = Field(default=None, max_length=256)
    provider: str | None = Field(default=None, max_length=256)
    turn_id: str | None = Field(default=None, max_length=256)
    # Missing in old persisted cursors: unknown must not imply no turn began.
    turn_context_seen: bool | None = Field(default=None, strict=True)
    # A pending pair expires on the very next record; old cursors cannot infer it.
    initial_settings_turn_at: AwareDatetime | None = None
    usage_seen: bool | None = Field(default=None, strict=True)
    model: str | None = Field(default=None, max_length=256)
    service_tier: str | None = Field(default=None, max_length=256)
    service_tier_source: Literal["payload", "matching_turn_context", "thread_settings", "session_meta"] | None = None
    service_tier_turn_id: str | None = Field(default=None, max_length=256)
    thread_service_tier: str | None = Field(default=None, max_length=256)
    thread_service_tier_source: Literal["thread_settings", "session_meta"] | None = None
    # Fields below are absent from cursors saved before they existed: None is
    # unknown there, never a proof of absence.
    # When the current provider was last stated (session metadata or settings).
    provider_evidence_at: AwareDatetime | None = None
    session_child: bool | None = Field(default=None, strict=True)
    session_source: str | None = Field(default=None, max_length=256)
    session_started_at: AwareDatetime | None = None
    first_turn_seen: bool | None = Field(default=None, strict=True)
    first_turn_id: str | None = Field(default=None, max_length=256)
    # Whether a tier field, including an explicit null, was present at the
    # thread level and frozen into the current turn.
    thread_service_tier_present: bool | None = Field(default=None, strict=True)
    service_tier_present: bool | None = Field(default=None, strict=True)
    # Whether the file has stated a response record: from then on its token counts
    # repeat what the records say and are kept only for their quota windows. Stored
    # beside the cursor payload, not in it (storage.codex_usage_journal).
    ledger_seen: bool | None = Field(default=None, strict=True)
    # This session's responses no token count has accounted for yet.
    awaiting_window: list[CodexUsagePendingResponse] = Field(default_factory=list)


class CodexUsageObservation(BaseModel):
    """Immutable local facts, not priced requests or account attribution."""

    model_config = ConfigDict(extra="forbid")
    observation_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_namespace: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    generation: int = Field(ge=0, strict=True)
    byte_start: int = Field(ge=0, strict=True)
    byte_end: int = Field(gt=0, strict=True)
    line_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    kind: Literal["ledger", "legacy", "diagnostic"]
    occurred_at: AwareDatetime | None = None
    saved_at: AwareDatetime = Field(default_factory=utc_now)
    response_id: str | None = Field(default=None, max_length=256)
    session_id: str | None = Field(default=None, max_length=256)
    thread_id: str | None = Field(default=None, max_length=256)
    parent_thread_id: str | None = Field(default=None, max_length=256)
    turn_id: str | None = Field(default=None, max_length=256)
    provider: str | None = Field(default=None, max_length=256)
    model: str | None = Field(default=None, max_length=256)
    model_source: Literal["payload", "matching_turn_context"] | None = None
    service_tier: str | None = Field(default=None, max_length=256)
    service_tier_source: Literal["payload", "matching_turn_context", "thread_settings", "session_meta"] | None = None
    usage: CodexUsageTokens | None = None
    total_token_usage: CodexUsageTokens | None = None
    last_token_usage: CodexUsageTokens | None = None
    diagnostics: list[Literal[
        "invalid_json", "invalid_schema", "invalid_timestamp", "invalid_tokens",
        "oversized_line", "missing_model", "missing_provider", "missing_response_id", "missing_service_tier",
    ]] = Field(default_factory=list)
    # Session and tier evidence for finding a run's requested tier; None on facts
    # saved before these fields existed means unknown.
    provider_evidence_at: AwareDatetime | None = None
    session_child: bool | None = Field(default=None, strict=True)
    session_source: str | None = Field(default=None, max_length=256)
    session_started_at: AwareDatetime | None = None
    first_turn_id: str | None = Field(default=None, max_length=256)
    # True includes an explicit null tier; False proves absence; None is unknown.
    service_tier_present: bool | None = Field(default=None, strict=True)

    @model_validator(mode="after")
    def validate_range(self) -> CodexUsageObservation:
        if self.byte_end <= self.byte_start:
            raise ValueError("a journal observation requires a complete byte range")
        return self


class CodexUsageSourceCursor(BaseModel):
    """CAS checkpoint; incomplete ordinary lines never advance offset."""

    model_config = ConfigDict(extra="forbid")
    source_namespace: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    revision: int = Field(ge=0, strict=True)
    generation: int = Field(default=0, ge=0, strict=True)
    offset: int = Field(default=0, ge=0, strict=True)
    chain_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    checkpoint_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    prefix_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    prefix_length: int = Field(default=0, ge=0, le=4096, strict=True)
    pending_bytes: int = Field(default=0, ge=0, strict=True)
    pending_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    # The record kind sniffed from an oversized line's first chunk, if recognisable.
    pending_kind: str | None = Field(default=None, max_length=160)
    context: CodexUsageContext = Field(default_factory=CodexUsageContext)
    status: Literal["caught_up", "partial_tail", "scan_limited"] = "caught_up"
    checked_at: AwareDatetime = Field(default_factory=utc_now)
    # The file as this scan found it: unchanged since a finished scan, there is nothing to read.
    source_size: int | None = Field(default=None, ge=0, strict=True)
    source_mtime_ns: int | None = Field(default=None, strict=True)


class CodexUsageCoverage(BaseModel):
    """How completely this machine's session logs written since a moment have been read.

    ``complete_through``: everything written up to then is recorded; None while files
    are unread or it is not known. ``sources_found``: whether the Codex home has a log
    directory at all; None before anyone looked. Not knowing is never zero usage.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)
    complete_through: AwareDatetime | None = None
    sources_found: bool | None = Field(default=None, strict=True)
    pending_files: int = Field(default=0, ge=0, strict=True, json_schema_extra={"dimension": "count"})
    pending_bytes: int = Field(default=0, ge=0, strict=True)


class CodexUsageScanBatch(BaseModel):
    """A bounded scan and the exact cursor revision it may replace."""

    model_config = ConfigDict(extra="forbid")
    expected_revision: int | None = Field(default=None, ge=0, strict=True)
    cursor: CodexUsageSourceCursor
    observations: list[CodexUsageObservation] = Field(default_factory=list)
    windows: list[CodexUsageWindowEvidence] = Field(default_factory=list)
    bytes_read: int = Field(default=0, ge=0, strict=True)


# ============================================================
# Multi-host sync (a node is one API process with its own database)
# ============================================================

# A node id is a short name plus a random suffix ("air-3f9c"), never the host name:
# machines cloned from one another share a host name.
NODE_ID_PATTERN = r"^[a-z0-9][a-z0-9-]{0,47}$"


class NodeRole(enum.StrEnum):
    """What a node does in multi-host sync; ``standalone`` (the default) never syncs."""

    STANDALONE = "standalone"
    EDGE = "edge"
    CENTER = "center"


class SyncFace(enum.StrEnum):
    """Which side of the data a table or an API route belongs to.

    shared: the center holds the one authoritative copy (tasks, memos, memories...).
    session: written only by the node the session runs on (events, agents...).
    local: never leaves this node (process state, local files, installation notices).
    """

    SHARED = "shared"
    SESSION = "session"
    LOCAL = "local"


class RouteSurface(NamedTuple):
    """The face an API route serves, and whether a write through it may run offline.

    ``offline_ok`` concerns writes on the shared face: True means the write may be
    staged locally while the center is unreachable and replayed later, which needs
    reproducible ids and an idempotent replay. Reads are always served locally, and
    session and local writes always happen on this node, so for them it is True.
    """

    face: SyncFace
    offline_ok: bool
    # A shared-face route that writes only when its JSON body sets this flag, and is a
    # read served locally otherwise (resolving a folder to its project on every hook
    # call must not wait for the center).
    write_flag: str = ""

    @classmethod
    def shared(cls, *, offline_ok: bool, write_flag: str = "") -> RouteSurface:
        return cls(SyncFace.SHARED, offline_ok, write_flag)

    @classmethod
    def session(cls) -> RouteSurface:
        return cls(SyncFace.SESSION, True)

    @classmethod
    def local(cls) -> RouteSurface:
        return cls(SyncFace.LOCAL, True)


class Hlc(NamedTuple):
    """A hybrid logical clock value: wall-clock milliseconds, a counter, the node.

    Its text form ``<16-digit ms>-<4-digit counter>-<node>`` sorts like the tuple.
    """

    wall_ms: int
    counter: int
    node: str


class NodeIdentity(BaseModel):
    """The contents of ``node.json``, written only by install or an explicit enable step.

    ``hardware_uuid`` binds the file to the machine it was written on: a copy that
    reaches another machine (a clone, a backup, a sync tool) must not run as that node.
    """

    model_config = ConfigDict(extra="forbid")
    node_id: str = Field(pattern=NODE_ID_PATTERN)
    role: NodeRole = NodeRole.STANDALONE
    center_url: str = ""
    hardware_uuid: str = ""
    created_at: AwareDatetime = Field(default_factory=utc_now)


class NodeRegistration(NamedTuple):
    """What a database records about the node it belongs to (``sync_state``).

    Written whenever the node starts with an identity that holds on its machine, so a
    database knows it is a sync node's even when ``node.json`` goes missing.
    """

    node_id: str
    role: NodeRole
    hardware_uuid: str


class NodeMode(enum.StrEnum):
    """How this process takes part in the sync, after checking node.json and the database.

    standalone: not a sync node. syncing: the identity holds; the sync channel runs.
    held: the identity file is missing, unreadable or unverifiable, and the database is
    this machine's sync node (or its hardware cannot be read): rows keep the node's
    id, capture and governance stay as the role has them, the channel is stopped and
    the status is red. unbound: the database belongs to a node on other hardware (a
    cloned disk or database): rows get a temporary origin of this machine, nothing is
    captured or synced, and the status is red.
    """

    STANDALONE = "standalone"
    SYNCING = "syncing"
    HELD = "held"
    UNBOUND = "unbound"


class NodeStatus(BaseModel):
    """The identity this process runs under, after checking ``node.json`` and the database.

    ``role`` is the effective role: what capture and governance follow. ``origin`` is
    the node id rows are stamped with. ``refusal`` says why the node is not syncing as
    declared (empty when it is, or when it is plainly standalone).
    """

    identity: NodeIdentity | None = None
    role: NodeRole = NodeRole.STANDALONE
    mode: NodeMode = NodeMode.STANDALONE
    origin: str = ""
    refusal: str = ""

    @property
    def node_id(self) -> str:
        """The id this process stamps rows with (empty on a plainly standalone node)."""
        return self.origin

    @property
    def channel(self) -> bool:
        """Whether the sync channel runs: the identity holds on this machine."""
        return self.mode is NodeMode.SYNCING


class GovernanceScope(NamedTuple):
    """Which rows this node's background governance may act on.

    ``origins`` None governs every row (standalone: exactly the single-node
    behaviour); otherwise session-face rows are governed only when their
    ``origin_node`` is listed. ``shared`` says whether this node also runs the
    shared-face governance (meeting expiry, task retry), which
    belongs to the center alone.
    """

    origins: tuple[str, ...] | None = None
    shared: bool = True


# ============================================================
# Workflow asset backup (aiteam.assets): what a host's config folder holds that
# the user wrote, versioned by content in the OS data directory
# ============================================================


class AssetHost(enum.StrEnum):
    """The host whose config folder an asset comes from. Each has its own catalog and flow."""

    CLAUDE = "claude"
    CODEX = "codex"


class AssetCategory(enum.StrEnum):
    """What kind of asset a path is (the catalog of each host maps paths to these)."""

    GLOBAL_INSTRUCTIONS = "global_instructions"
    LOOP_PROMPT = "loop_prompt"
    PROJECT_MEMORY = "project_memory"
    SKILLS = "skills"
    AGENTS = "agents"
    COMMANDS = "commands"
    HOOK_SCRIPTS = "hook_scripts"
    # Extracted from a config file rather than copied: virtual JSON assets.
    HOOK_REGISTRATION = "hook_registration"
    MCP_SERVERS = "mcp_servers"
    PLUGIN_MANIFEST = "plugin_manifest"


class AssetRootStatus(enum.StrEnum):
    """A config folder is backed up only once enrolled; ignored ones are never read."""

    ENROLLED = "enrolled"
    IGNORED = "ignored"


class AssetOwnerKind(enum.StrEnum):
    """Who an asset belongs to beyond its profile.

    config: the folder as a whole (instructions, skills, agents...).
    project: an OS project (``owner_ref`` the project id, ``owner_subpath`` the folder
    inside it a session ran in).
    unbound: project memory whose folder name matches no OS project (``owner_ref`` the
    folder name itself); kept and restored under the same name, never auto-registered.
    """

    CONFIG = "config"
    PROJECT = "project"
    UNBOUND = "unbound"


class AssetVersionSource(enum.StrEnum):
    """What recorded a version. ``rebound``: the folder's file moved to another item
    (its project was registered meanwhile); the old item keeps its history."""

    EVENT = "event"
    RECONCILE = "reconcile"
    MANUAL = "manual"
    PRE_RESTORE = "pre_restore"
    RESTORE = "restore"
    REBOUND = "rebound"


class AssetFileState(enum.StrEnum):
    """The backup state of one path of an enrolled folder on this machine.

    synced: its content is stored. blocked: the secret scan held it back. oversize:
    over the size limit, not read. symlink: a link, never followed. unreadable: could
    not be read. os_asset: a file OS installs, identical to the current release
    (reinstalled, not backed up). excluded: the user excluded this path. source: a
    config file assets are extracted from (its stat only).
    """

    SYNCED = "synced"
    BLOCKED = "blocked"
    OVERSIZE = "oversize"
    SYMLINK = "symlink"
    UNREADABLE = "unreadable"
    OS_ASSET = "os_asset"
    EXCLUDED = "excluded"
    SOURCE = "source"


class AssetScanDisposition(enum.StrEnum):
    """A secret-scan hit: waiting on the user, allowed (bound to that content) or excluded (the path)."""

    PENDING = "pending"
    ALLOWED = "allowed"
    EXCLUDED = "excluded"


class AssetRoot(BaseModel):
    """An enrolled (or ignored) config folder of one machine."""

    id: str
    machine_key: str
    host: AssetHost
    path: str
    profile_id: str
    profile_name: str = ""
    status: AssetRootStatus
    categories: list[AssetCategory] = Field(default_factory=list)
    include_sessions: bool = False
    enrolled_at: AwareDatetime
    updated_at: AwareDatetime


class AssetEnrollRequest(BaseModel):
    """Enroll, re-enroll or ignore a config folder (the requesting session's when ``path`` is empty)."""

    model_config = ConfigDict(extra="forbid")
    action: Literal["enroll", "ignore"] = "enroll"
    host: AssetHost = AssetHost.CLAUDE
    path: str = Field(default="", max_length=4096)
    profile: str = Field(default="", max_length=64, pattern=r"^$|^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
    categories: list[AssetCategory] | None = None


class AssetScanResolveRequest(BaseModel):
    """The user's answer to a secret-scan hit: allow this content, or exclude this path.

    ``user_quote`` is the user's own words deciding it, kept in the audit event: an
    agent does not answer a scan hit on its own.
    """

    model_config = ConfigDict(extra="forbid")
    finding_id: str = Field(min_length=1, max_length=64)
    action: Literal["allow", "exclude"]
    user_quote: SingleLineText = Field(min_length=1, max_length=500)


class AssetBackupRunRequest(BaseModel):
    """Compare one enrolled folder now (the requesting session's when ``root_id`` is empty)."""

    model_config = ConfigDict(extra="forbid")
    root_id: str = Field(default="", max_length=64)


# ============================================================
# Feedback to the OS maintainers on GitHub (aiteam.feedback)
# ============================================================


class FeedbackKind(enum.StrEnum):
    """What the user reports: a bug (an Issue) or an idea (a Discussion in Ideas).

    ``security`` and ``question`` are never filed: a security report goes to the
    repository's private advisory form, a question to the Q&A discussions.
    """

    BUG = "bug"
    IDEA = "idea"
    SECURITY = "security"
    QUESTION = "question"


class FeedbackMode(enum.StrEnum):
    """A new Issue or Discussion, or a comment on an existing one."""

    NEW = "new"
    COMMENT = "comment"


class FeedbackStatus(enum.StrEnum):
    """Where one draft stands.

    draft: frozen text, waiting for the user's confirmation (expires after 30 minutes).
    sending: claimed for publishing, the gh call under way. sent: on GitHub.
    unknown: the gh call timed out (or the API stopped during it); reconciled on the
    next read. failed: not on GitHub (a new draft of the same text may be filed).
    handed_off: a prefilled GitHub page was handed to the user, who submits it there.
    refused: held back by the secret, input or private-term checks (no text kept).
    expired: never confirmed in time.
    """

    DRAFT = "draft"
    SENDING = "sending"
    SENT = "sent"
    UNKNOWN = "unknown"
    FAILED = "failed"
    HANDED_OFF = "handed_off"
    REFUSED = "refused"
    EXPIRED = "expired"


# The statuses that hold the claim on publishing a text: at most one row per text.
FEEDBACK_LIVE_STATUSES = frozenset({FeedbackStatus.SENDING, FeedbackStatus.SENT, FeedbackStatus.UNKNOWN})


class FeedbackRoute(enum.StrEnum):
    """How a draft reaches GitHub once the user confirms it.

    gh: the user's gh. app: OS's GitHub App user token (aiteam.feedback.auth). auth: no
    credential yet, and the client can show dialogs: the user authorizes the App on
    GitHub, then it goes as app. web: the user submits a prefilled page.
    """

    GH = "gh"
    APP = "app"
    AUTH = "auth"
    WEB = "web"


class FeedbackConfirmMethod(enum.StrEnum):
    """How the user confirmed publishing. Only the client's own dialog counts: no agent's word does."""

    ELICITATION = "elicitation"


FeedbackText = Annotated[LongText, Field(max_length=20_000)]


class FeedbackDraftRequest(BaseModel):
    """What the agent drafted with the user: the text is checked, cleaned and frozen as a draft.

    ``body`` is what happened (bug) or the problem (idea), or the comment itself.
    ``host`` and ``host_version`` come from the MCP client's own handshake.
    """

    model_config = ConfigDict(extra="forbid")
    kind: FeedbackKind
    title: SingleLineText = Field(default="", max_length=200)
    body: FeedbackText = ""
    steps: FeedbackText = ""
    proposal: FeedbackText = ""
    alternatives: FeedbackText = ""
    original: FeedbackText = ""
    original_language: str = Field(default="", max_length=16, pattern=r"^$|^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})?$")
    comment_on: str = Field(default="", max_length=32, pattern=r"^$|^(?:issue|discussion):[1-9][0-9]{0,8}$")
    host: Literal["cc", "codex"] = "cc"
    host_label: SingleLineText = Field(default="", max_length=64)
    host_version: SingleLineText = Field(default="", max_length=64)
    # Whether the MCP client declared it can show dialogs (from its handshake): without
    # gh or a stored token, only such a client can have the user authorize the App.
    dialog: bool = False
    author: SingleLineText = Field(default="", max_length=100)


class FeedbackSubmitRequest(BaseModel):
    """Publish a draft. Only after the client's dialog: the method, the user's action, the hash shown."""

    model_config = ConfigDict(extra="forbid")
    confirm_method: FeedbackConfirmMethod
    action: Literal["accept"]
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


class FeedbackDeviceRequest(BaseModel):
    """Start (or return the open) GitHub authorization of OS's App for one confirmed draft."""

    model_config = ConfigDict(extra="forbid")
    draft_id: str = Field(min_length=1, max_length=64)


class FeedbackHandoffRequest(BaseModel):
    """Hand a draft to the user as a prefilled GitHub page, and why it is not sent by OS."""

    model_config = ConfigDict(extra="forbid")
    reason: SingleLineText = Field(min_length=1, max_length=200)


class FeedbackSubmission(BaseModel):
    """One row of the feedback ledger (``feedback_submissions``)."""

    id: str
    kind: FeedbackKind
    mode: FeedbackMode
    target_repo: str
    target_ref: str = ""
    repository_id: str = ""
    category_id: str = ""
    target_node_id: str = ""
    title: str = ""
    fields: dict[str, str] = Field(default_factory=dict)
    body: str = ""
    diagnostics: dict[str, str] = Field(default_factory=dict)
    language: str = ""
    content_hash: str
    status: FeedbackStatus
    route: str = ""
    refusal: list[dict[str, Any]] = Field(default_factory=list)
    confirm_method: str = ""
    confirmed_at: AwareDatetime | None = None
    remote_number: int | None = None
    remote_url: str = ""
    gh_login: str = ""
    session_id: str = ""
    mcp_session_id: str = ""
    author: str = ""
    project_id: str = ""
    error: str = ""
    origin_node: str = ""
    created_at: AwareDatetime
    sent_at: AwareDatetime | None = None
    updated_at: AwareDatetime
# A shared-face write of an edge's own governance: (method, path, JSON body) ->
# (status, parsed answer): the edge's sync makes it an ordinary operation.
SharedWriter = Callable[[str, str, dict[str, Any]], Awaitable[tuple[int, Any]]]


class LinkState(enum.StrEnum):
    """An edge's link to its center.

    attached: online and caught up; shared-face writes go straight to the center.
    detached: the center is unreachable; shared-face writes are staged locally.
    draining: reconnected; the queued operations are replayed and the replica caught
    up before the edge counts as attached again. New writes queue behind the backlog.
    """

    ATTACHED = "attached"
    DETACHED = "detached"
    DRAINING = "draining"


class OpState(enum.StrEnum):
    """Where one queued shared-face operation of an edge stands.

    pending: not yet confirmed by the center (replayed until it is).
    acked: the center carried it out, possibly merged with newer values of its own.
    conflict: the center could not carry it out (its rules refused it, or it aims at
    an object deleted meanwhile); the operation waits in the center's conflict list.
    dropped: never replayed; it failed here before anything was staged or sent.
    """

    PENDING = "pending"
    ACKED = "acked"
    CONFLICT = "conflict"
    DROPPED = "dropped"


class OpOutcome(enum.StrEnum):
    """The center's verdict on one operation.

    applied: carried out as sent. merged: carried out without the fields whose newer
    value on the center won. rejected: a write forwarded while online and refused by
    the business rules; its caller saw the refusal. conflict: a replayed write the
    rules refused, or one aimed at a deleted object: recorded, never silently dropped.
    """

    APPLIED = "applied"
    MERGED = "merged"
    REJECTED = "rejected"
    CONFLICT = "conflict"


class SyncOperation(BaseModel):
    """One shared-face write of an edge, as recorded in its outbox and sent to the center.

    An HTTP request with an identity: ``op_id`` makes it idempotent (the center
    carries it out once however often it arrives) and seeds the ids it creates;
    ``hlc`` orders it among the writes of all nodes. ``base`` is what the edge saw
    of the target row when it wrote (a task's revision and status), so the center
    can tell an edit of the current state from one made blind. ``mode`` says
    whether a caller is waiting for the answer (forward) or it is being replayed
    from the queue after the fact (replay).
    """

    model_config = ConfigDict(extra="forbid")
    op_id: str
    origin_node: str = Field(pattern=NODE_ID_PATTERN)
    hlc: str
    mode: Literal["forward", "replay"] = "replay"
    method: Literal["POST", "PUT", "PATCH", "DELETE"]
    path: str
    query: str = ""
    body: str = ""
    headers: dict[str, str] = Field(default_factory=dict)
    base: dict[str, Any] = Field(default_factory=dict)
    sync_protocol: int = 0
    # The edge's change sequence when it recorded the operation: the center carries it
    # out only once it has taken in the edge's session face up to here, so every
    # session row the write may refer to (its team, its author) is there first.
    session_seq: int = Field(default=0, ge=0)
    # That session face, sent with a forward so it needs no second round trip; never
    # recorded in the outbox (a replay sends the session face ahead on its own).
    session_tail: SyncSessionBatch | None = None


class SyncFieldConflict(BaseModel):
    """One value that lost to another when the center merged an operation.

    ``loser_node`` is the node whose write lost: flipping the decision in its
    favour writes ``loser`` again.
    """

    table_name: str
    pk: str
    field: str
    winner: Any = None
    loser: Any = None
    loser_node: str = ""
    winner_hlc: str = ""
    rule: str


class SyncOpResult(BaseModel):
    """The center's answer to one operation: the response its write produced.

    ``ack_seq`` is the center's change sequence once the operation is in: an edge
    whose replica has caught up to it reads the operation's effects locally.
    ``replayed`` says the operation had arrived before and this is the recorded answer.
    """

    op_id: str
    outcome: OpOutcome
    status_code: int
    headers: dict[str, str] = Field(default_factory=dict)
    body: str = ""
    ack_seq: int = 0
    replayed: bool = False
    conflicts: list[SyncFieldConflict] = Field(default_factory=list)
    # What the write did to the edge's own session face (its events, its agents),
    # for the edge to write: the center writes no session row of another node.
    effects: list[SyncEffect] = Field(default_factory=list)


class SyncHello(BaseModel):
    """What a node says about itself in the handshake.

    An edge goes online only when the protocol, the database clock convention
    (``PRAGMA user_version``) and the schema of the synced tables match its own,
    and the center is the node it pinned on first contact. ``cursor_known`` answers
    the edge's question whether the change it last applied is still where it was:
    False means the center's log was replaced (restored from an old backup);
    None means the center can no longer tell (pruned, or nothing to check).
    """

    node_id: str
    role: NodeRole
    sync_protocol: int
    user_version: int
    schema_version: str
    api_version: str
    baseline_seq: int = 0
    max_seq: int = 0
    cursor_known: bool | None = None
    # Where the asking edge's session face stands on the center (its change sequence
    # taken in), when the edge named itself; None before the edge's first batch.
    intake_cursor: int | None = None


class SyncChange(BaseModel):
    """One row of the center's shared face as it is now, under its latest change.

    ``row`` is the stored row (column to value), None when the row is gone (a
    tombstone). Several changes to one row since the cursor arrive as one.
    """

    seq: int
    table_name: str
    pk: str
    row: dict[str, Any] | None = None


class SyncSessionBatch(BaseModel):
    """A slice of one edge's session face going up to the center.

    The rows changed in the edge's change sequence after ``after`` through ``upto``,
    each once under its latest change, read as they stand at ``snapshot`` (the
    sequence the read saw last; beyond ``upto`` when the slice was cut short). The
    center takes a batch only when it continues where the edge stands there
    (``after`` not past its cursor) and was read no earlier than the last one it took.
    """

    model_config = ConfigDict(extra="forbid")
    origin_node: str = Field(pattern=NODE_ID_PATTERN)
    after: int = Field(ge=0)
    upto: int = Field(ge=0)
    snapshot: int = Field(ge=0)
    changes: list[SyncChange] = Field(default_factory=list)


class SyncIntakeOutcome(enum.StrEnum):
    """What the center did with a session batch.

    applied: taken in. gap: it starts past where the edge stands on the center (the
    center lost some of it), so the edge sends again from the returned cursor. stale:
    it was read before the last batch the center took and would bring older rows.
    """

    APPLIED = "applied"
    GAP = "gap"
    STALE = "stale"


class SyncSessionAck(BaseModel):
    """The center's answer to a session batch: where the edge now stands, and what was not taken.

    ``skipped_foreign``: rows another node owns (written on two machines; the owner's
    version stays). ``refused``: rows claiming an origin the batch did not come from.
    """

    cursor: int
    outcome: SyncIntakeOutcome
    applied: int = 0
    skipped_foreign: int = 0
    refused: int = 0


class SyncSessionKeys(BaseModel):
    """One page of the keys of an edge's session rows the center holds, in one table.

    For ``resend-session``: what the center holds and the edge does not was deleted on
    the edge in a stretch the center lost, and goes. ``after``: ask again from here.
    """

    keys: list[str]
    after: int
    done: bool


class SyncEffectKind(enum.StrEnum):
    """A session-face write the center hands back to the node that owns the row.

    event: a new event of the operation, the whole row. row_update: fields of an
    existing session row of that node (an agent's current task).
    """

    EVENT = "event"
    ROW_UPDATE = "row_update"


class SyncEffect(BaseModel):
    """One session-face write of an operation, for the operation's node to make itself."""

    kind: SyncEffectKind
    table_name: str
    pk: str
    row: dict[str, Any] | None = None
    fields: dict[str, Any] = Field(default_factory=dict)


class SyncChangesPage(BaseModel):
    """Changes of the center after a cursor, oldest first, up to ``upto``.

    ``rebuild`` is set when the cursor lies before the oldest change still kept:
    the tombstones in between are gone, so the edge rebuilds its replica instead.
    """

    changes: list[SyncChange] = Field(default_factory=list)
    upto: int = 0
    upto_hlc: str = ""
    max_seq: int = 0
    rebuild: bool = False


class SyncConflictStatus(enum.StrEnum):
    """auto: decided by rule and kept on file. pending: no rule could decide (refused
    or aimed at a deleted object); the user decides. flipped: the user had the losing
    value applied after all. superseded: the field was written again after the
    decision, so flipping it back is no longer offered. A conflict met by a retired
    write stays auto with ``resolved_at`` set: it is never flipped."""

    AUTO = "auto"
    PENDING = "pending"
    FLIPPED = "flipped"
    SUPERSEDED = "superseded"


class SyncConflict(BaseModel):
    """A decision the center took between two writes, or one it could not take."""

    id: str
    op_id: str
    loser_node: str
    table_name: str = ""
    pk: str = ""
    field: str = ""
    winner: Any = None
    loser: Any = None
    rule: str
    winner_hlc: str = ""
    status: SyncConflictStatus
    detail: str = ""
    method: str = ""
    path: str = ""
    batch: str = ""
    created_at: AwareDatetime | None = None
    resolved_at: AwareDatetime | None = None


class SyncStatus(BaseModel):
    """This node's part in the sync, for the health check and the operator.

    ``orphan_writes`` counts shared-face rows an edge changed outside any operation:
    the replica is no authority, so every one of them is a violation to look at.
    """

    role: NodeRole
    node_id: str = ""
    refusal: str = ""
    center_node_id: str = ""
    center_url: str = ""
    link: LinkState | None = None
    handshake_error: str = ""
    cursor: int = 0
    pending_ops: int = 0
    oldest_pending_at: AwareDatetime | None = None
    head_attempts: int = 0
    last_error: str = ""
    tentative_rows: int = 0
    orphan_writes: int = 0
    upload_cursor: int = 0
    upload_backlog: int = 0
    upload_oldest_at: AwareDatetime | None = None
    # The rows this node derives data from and governs (None: every row; aiteam.storage.partition).
    own_origins: list[str] | None = None
    pending_conflicts: int = 0
    intakes: list[SyncIntakeStatus] = Field(default_factory=list)
    healthy: bool = True
    problems: list[str] = Field(default_factory=list)


class SyncIntakeStatus(BaseModel):
    """Where one edge's session face stands on the center (aiteam.storage.models.SyncIntakeModel)."""

    node: str
    cursor: int = 0
    baseline_owner: bool = False
    applied: int = 0
    skipped_foreign: int = 0
    refused: int = 0
    last_batch_at: AwareDatetime | None = None


class SyncNodes(BaseModel):
    """The nodes whose rows this node holds, for showing and filtering by origin.

    Empty ``nodes`` on a standalone node: no origin is recorded there. ``center_url``
    is where an edge reaches its center, whose views hold every node's sessions.
    """

    role: NodeRole
    node_id: str = ""
    nodes: list[str] = Field(default_factory=list)
    center_url: str = ""


# ============================================================
# Subagent execution lanes (docs/subagent-execution-lanes-design.md §6)
# ============================================================


class DispatchKind(enum.StrEnum):
    """What one dispatch record marks on an agent's lane."""

    DISPATCH = "dispatch"  # an agent was sent off (CC Agent, Codex spawn_agent)
    WAKE = "wake"  # an idle agent was resumed by a message (CC SendMessage receipt)
    HANDBACK = "handback"  # an agent delivered its result (SubagentHandback, a foreground Agent call)


class DispatchSource(enum.StrEnum):
    """Who wrote a dispatch record: the tool-completion hook, or what read it back afterwards,
    from the session's transcript (aiteam.api.tool_call_reconcile) or from the activity log
    (the history backfill script)."""

    HOOK = "hook"
    BACKFILL = "backfill"


DISPATCH_TITLE_CHARS = 200
# Prompt and handback bodies are kept as a head only: the full text lives in the transcripts.
DISPATCH_BODY_CHARS = 500


class AgentDispatch(BaseModel):
    """One dispatch, wake or handback, recorded when the tool call completes (append-only).

    ``subject_host_id`` is the host's id of the agent the record marks: the agent
    dispatched, woken, or handing back. It joins ``agents.cc_tool_use_id`` when read,
    so the record does not depend on whether the receipt or the subagent's start
    arrives first. None where the host gives no id (a Codex spawn): the read side then
    pairs it with a child by time and says so.
    """

    id: str
    # The node whose session wrote the row (multi-host sync); empty: not recorded.
    origin_node: str = ""
    session_id: str
    kind: DispatchKind
    call_id: str | None = None  # the host's tool call id (CC tool_use_id, Codex call id)
    caller_agent_id: str | None = None  # OS agent id of the agent that made the call
    subject_host_id: str | None = None
    harness: HarnessId | None = None
    title: str = ""
    agent_type: str = ""
    model: str = ""  # the model the host resolved for the dispatch; empty when it said none
    body_head: str = ""
    occurred_at: datetime
    source: DispatchSource = DispatchSource.HOOK


class LaneKind(enum.StrEnum):
    LEADER = "leader"
    SUBAGENT = "subagent"


class LaneState(enum.StrEnum):
    """Read-time state of a lane, derived from facts only; there is no "stuck" verdict (§6.1)."""

    RUNNING = "running"  # busy, with tool activity within LANE_IDLE_AFTER_SECONDS
    IDLE = "idle"  # busy (or a leader between turns) with no tool activity for longer
    HANDED_BACK = "handed_back"  # the last mark is a handback, no wake after it
    ENDED_UNREPORTED = "ended_unreported"  # stopped without a handback on a host that has one
    ENDED = "ended"  # stopped, on a host with no handback tool (Codex), or a leader gone offline


class LaneTitleSource(enum.StrEnum):
    DISPATCH = "dispatch"  # the dispatch record names the agent
    DISPATCH_TIME_PAIRED = "dispatch_time_paired"  # a dispatch without an agent id, paired by time
    AGENT_NAME = "agent_name"  # no dispatch record: the agent's own name


class LaneMarkerKind(enum.StrEnum):
    DISPATCH = "dispatch"
    WAKE = "wake"
    HANDBACK = "handback"
    COMPACT = "compact"  # the leader's context was compacted (session.compact_completed)


# A busy agent with no tool call for this long shows "no activity for N minutes".
LANE_IDLE_AFTER_SECONDS = 600
LANE_MAX_BUCKETS = 96
LANE_WINDOW_MAX_SECONDS = 24 * 3600
LANE_DEFAULT_WINDOW_SECONDS = 6 * 3600
LANE_PAGE_DEFAULT = 50
LANE_PAGE_MAX = 200
# Active time counts the minutes with at least one tool call, whatever the bucket length.
LANE_ACTIVE_SLOT_SECONDS = 60


class LaneWindow(BaseModel):
    start: datetime
    end: datetime
    bucket_seconds: int
    bucket_count: int
    span_all: bool = False


class LaneMarker(BaseModel):
    at: datetime
    kind: LaneMarkerKind


class LaneSession(BaseModel):
    session_id: str
    project_id: str | None = None
    team_id: str | None = None
    leader_agent_id: str | None = None
    leader_name: str = ""
    title: str | None = None  # as the session's host shows it (aiteam.api.session_titles); None: it has none
    harness: HarnessId | None = None
    state: LaneState | None = None  # the leader's; None when the session has no leader row
    idle_ms: int | None = None  # how long a quiet leader has had no tool call
    lane_count: int = 0  # every lane of the session, in the window or not


class Lane(BaseModel):
    """One agent's lane: who it is, its activity buckets in the window, lifetime totals.

    ``buckets`` and ``markers`` cover the window; ``active_ms``, ``tool_calls``,
    ``failed_calls`` and the tokens are the lane's lifetime figures. Tokens are the
    output layer only (usage_sum); None with ``tokens_measured`` false is "not
    measured", never zero, and ``usage_unmeasurable`` says why when that is known.
    Durations are milliseconds, like every duration a usage surface shows.
    """

    agent_id: str
    session_id: str
    parent_agent_id: str | None = None
    kind: LaneKind
    title: str
    title_source: LaneTitleSource
    agent_name: str
    agent_type: str = ""
    harness: HarnessId | None = None
    model: str = ""
    state: LaneState
    idle_ms: int | None = None  # how long a quiet lane has had no tool call
    last_tool: str | None = None
    last_tool_running: bool = False
    started_at: datetime
    last_active_at: datetime | None = None
    # Sparse [bucket index, calls, failed calls].
    buckets: list[tuple[int, int, int]] = Field(default_factory=list)
    markers: list[LaneMarker] = Field(default_factory=list)
    active_ms: int = 0  # minutes with at least one tool call, as milliseconds
    tool_calls: int = 0
    failed_calls: int = 0
    output_tokens: int | None = None
    tokens_metric: TokenMetric = TokenMetric.USAGE_SUM
    tokens_measured: bool = False
    usage_unmeasurable: str | None = None
    task_ids: list[str] = Field(default_factory=list)
    resume_count: int = 0


class LaneWorkflowRun(BaseModel):
    """A workflow run of the session, drawn as one summary bar; its tokens are ``ctx_last``."""

    wf_id: str
    name: str = ""
    status: str = ""
    started_at: datetime | None = None
    completed_at: datetime | None = None
    agent_count: int = 0
    tokens_metric: TokenMetric = TokenMetric.CTX_LAST


class LaneTotals(BaseModel):
    lanes_total: int = 0
    lanes_in_window: int = 0
    # Of the lanes in the window, those whose output is measured: the coverage of the
    # output figures shown, so an unmeasured lane is never read as zero.
    lanes_measured: int = 0
    peak_concurrency: int = 0  # most lanes with a tool call in one bucket


class ExecutionLanes(BaseModel):
    """GET /api/execution/lanes. ``complete`` is false when a data source could not be read."""

    window: LaneWindow
    sessions: list[LaneSession] = Field(default_factory=list)
    lanes: list[Lane] = Field(default_factory=list)
    workflow_runs: list[LaneWorkflowRun] = Field(default_factory=list)
    totals: LaneTotals = Field(default_factory=LaneTotals)
    complete: bool = True
    next_cursor: str | None = None


class LaneSegment(BaseModel):
    """A stretch of work from a dispatch or wake to the handback that closed it (None: open)."""

    start: datetime
    end: datetime | None = None
    opened_by: LaneMarkerKind


class LaneNote(BaseModel):
    """A dispatch or handback as shown in the lane drawer."""

    at: datetime
    kind: DispatchKind
    title: str = ""
    body_head: str = ""
    model: str = ""
    caller_agent_id: str | None = None
    caller_name: str = ""
    paired_by_time: bool = False


class LaneUsage(BaseModel):
    """The four layers separately, output first (usage_sum); never a total, never priced (§6.6).

    None is "not measured", with ``unmeasurable`` saying why when known. The ctx_*
    fields are the context watermark (ctx_watermark), a level, not usage.
    """

    tokens_metric: TokenMetric = TokenMetric.USAGE_SUM
    output_tokens: int | None = None
    input_tokens: int | None = None
    cache_creation_tokens: int | None = None
    cache_read_tokens: int | None = None
    reasoning_output_tokens: int | None = None
    measured_at: datetime | None = None
    source: str | None = None
    unmeasurable: str | None = None
    ctx_pct: float | None = None
    ctx_tokens: int | None = None
    ctx_window: int | None = None
    ctx_measured_at: datetime | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def ctx_tier(self) -> str | None:
        """Reuse tier of ctx_tokens (``ctx_tier_of``); output only."""
        return ctx_tier_of(self.ctx_tokens)


class LaneDetail(BaseModel):
    """GET /api/execution/lanes/{agent_id}: the lane over its whole life, plus the drawer."""

    lane: Lane
    window: LaneWindow
    dispatch: LaneNote | None = None
    handback: LaneNote | None = None
    segments: list[LaneSegment] = Field(default_factory=list)
    usage: LaneUsage
    memo_calls: int = 0
    report_calls: int = 0
    complete: bool = True


class SessionRunKind(enum.StrEnum):
    SESSION = "session"  # a session container team (config.kind = session)
    WORKFLOW = "workflow"  # a workflow run's team
    TEAM = "team"  # any other team


# A history row's activity strip, over the session's first-to-last activity.
SESSION_STRIP_BUCKETS = 24
SESSION_RUNS_PAGE_DEFAULT = 20
SESSION_RUNS_PAGE_MAX = 100


class SessionRunSummary(BaseModel):
    """A history row's session summary; ``last_active_at`` is read off the members, never written back.

    Leader and subagents are separate populations of usage (DispatchPopulation) and
    are never added. Each output figure (usage_sum) is a sum over measured rows only,
    so the subagent one comes with its denominator and the reasons for the rest:
    ``dispatches_attributed`` + sum of ``unattributed_reasons`` == ``dispatches_total``
    (the subagent count). ``leader_output_tokens`` is None until a leader row is measured.
    """

    session_id: str | None = None
    title: str | None = None  # as the session's host shows it (aiteam.api.session_titles); None: it has none
    dispatches_total: int = 0  # subagents of the session
    dispatches_attributed: int = 0  # of which with measured usage
    unattributed_reasons: dict[str, int] = Field(default_factory=dict)  # UnattributedReason -> subagents
    subagent_output_tokens: int | None = None
    leader_output_tokens: int | None = None
    active_ms: int = 0  # minutes with a tool call of any lane, as milliseconds
    started_at: datetime | None = None
    last_active_at: datetime | None = None
    strip: list[tuple[int, int]] = Field(default_factory=list)  # sparse [bucket index, tool calls]
    strip_buckets: int = SESSION_STRIP_BUCKETS


class SessionRun(BaseModel):
    kind: SessionRunKind
    team: Team
    run: WorkflowRun | None = None
    session: SessionRunSummary | None = None
    has_subagents: bool = False


class SessionRunsPage(BaseModel):
    """GET /api/projects/{project_id}/session-runs: finished teams, newest first."""

    items: list[SessionRun] = Field(default_factory=list)
    total: int = 0
    next_cursor: str | None = None
    complete: bool = True


# ============================================================
# Interface contract between the local service and its clients
# (docs/shared-local-service-design.md 4.6, 4.8; aiteam.api.contract)
# ============================================================


class ContractWindow(BaseModel):
    """The interface contracts a service accepts: the one it speaks and the oldest
    client generation it still serves. Health answers carry it as ``contract``."""

    current: int
    oldest_client: int


class ContractMismatchReason(enum.StrEnum):
    CLIENT_TOO_OLD = "client_too_old"  # the client's contract is below the window
    SERVICE_TOO_OLD = "service_too_old"  # the client needs a newer service than this one
    UNREADABLE = "unreadable"  # a declaration that is not a generation number


class ContractMismatch(BaseModel):
    """The body of a 426 refusal: which side is behind, and the line to show the user.

    ``declared`` and ``needs`` are the client's header values as sent (None when
    absent); ``update`` names the installation to update.
    """

    success: Literal[False] = False
    error: Literal["contract_mismatch"] = "contract_mismatch"
    reason: ContractMismatchReason
    update: Literal["client", "service"]
    detail: str
    declared: str | None = None
    needs: str | None = None
    service_version: str
    contract: ContractWindow
    provider: RuntimeSource | None = None


# Answers of routes that build a plain dict, declared for the interface check (I44,
# aiteam.api.contract.declared_answer) in the fields clients of other installations
# read. The declaration is not enforced on the answer, so none of these routes can fail
# on its own model; tests hold each answer to it.


class HealthAnswer(BaseModel):
    """/api/health: what a starter, a session start and the data directory migration read."""

    model_config = ConfigDict(extra="allow")

    status: Literal["ok"]
    version: str
    data_dir: str
    data_dir_mode: str
    cc_config_dir: str
    schema_generation: int
    contract: ContractWindow
    pid: int
    db_path: str
    manager: RuntimeManager
    provider: RuntimeSource | None
    build_id: str
    dashboard: bool
    task_count: int | None = None  # with task_count=1 only


class ShutdownAnswer(BaseModel):
    """/api/system/shutdown, answered before the process exits: an explicit restart
    reads that it was accepted and the process to wait for."""

    success: Literal[True]
    message: str
    pid: int


class CodexUnreadHint(BaseModel):
    """A pointer to unread mentions, handed to a live Codex root with its tool receipt."""

    session_id: str
    turn_id: str
    channel: str
    wake_id: str
    count: int


class HookEventAnswer(BaseModel):
    """/api/hooks/event, in what the hook clients read back; the rest varies by event.

    A Claude Code redelivery reads ``duplicate`` and ``reason`` (in_flight). A Codex
    completion is acknowledged by ``completion_recorded`` with its ``tool_call_id`` and
    ``activity_id``, and a live root may get ``codex_unread_hint``.
    """

    model_config = ConfigDict(extra="allow")

    status: str | None = None
    reason: str | None = None
    duplicate: bool | None = None
    completion_recorded: bool | None = None
    tool_call_id: str | None = None
    activity_id: str | None = None
    codex_unread_hint: CodexUnreadHint | None = None


class ClaudeHookSpecificOutput(BaseModel):
    """The part of a Claude Code hook output that names its event."""

    hookEventName: str  # noqa: N815 - Claude Code's spelling
    additionalContext: str | None = None  # noqa: N815
    # A tool call refused, and why as the user reads it. Never allow or ask: they would
    # override the permission mode the user chose.
    permissionDecision: Literal["deny"] | None = None  # noqa: N815
    permissionDecisionReason: str | None = None  # noqa: N815
    retry: bool | None = None  # PermissionDenied only


class ClaudeHookOutput(BaseModel):
    """/api/hooks/cc: what Claude Code reads as the hook's output. An empty object says nothing;
    PreCompact and PostCompact are answered with an empty body."""

    systemMessage: str | None = None  # noqa: N815 - Claude Code's spelling
    hookSpecificOutput: ClaudeHookSpecificOutput | None = None  # noqa: N815
