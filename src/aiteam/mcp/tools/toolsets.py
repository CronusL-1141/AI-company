"""工具分组开关 + 只读档解析（工具渐进式加载 P2，注册期静态 gating）。

两个正交维度，均在 ``register_all(mcp)`` 注册循环处生效：

1. ``AITEAM_TOOLSETS`` — 按能力域分组挑选注册哪些模块。取值：
   - 缺省 / ``all`` → 全部工具（向后兼容，等于历史行为）；
   - ``default`` → 核心组集合 :data:`DEFAULT_TOOLSETS`（注册后工具数硬顶 ≤50）；
   - 逗号分隔的组名列表，可混入 ``default`` 做增量（如 ``"default,ecosystem"``）；
   - 未知组名 → stderr 警告并忽略该项，绝不因配置错拉不起 server。

2. ``AITEAM_READONLY=1`` — 与分组正交叠加，注册后剔除全部写类工具，
   只留读类。写工具用 :data:`WRITE_TOOLS` **显式清单**判定（不靠命名模式猜，
   避免误伤难查）；清单旁注明生成方法便于维护。

The same list gives every registered tool its MCP read/write hints
(:func:`tool_annotations`, with :data:`DESTRUCTIVE_TOOLS`).

设计规格见 docs/tool-loading-design.md §P2 与 §2.5。
"""

from __future__ import annotations

import sys
from collections.abc import Mapping

from mcp.types import ToolAnnotations

# ============================================================
# 能力域分组：模块短名 -> toolset 名
# 分组键按能力域而非动词或物理来源（Composio/JARVIS/ToolBench 行业一致）。
# 组名与模块同名（历史上的 git_ops→git / error_budget_tool→error_budget 两处
# 归并重命名已随两个模块 2026-07-27 退役一同消失）。
# ============================================================
MODULE_TOOLSET: dict[str, str] = {
    "team": "team",
    "agent": "agent",
    "meeting": "meeting",
    "task": "task",
    "project": "project",
    "analytics": "analytics",
    "external_exec": "analytics",
    "links": "links",
    "reports": "reports",
    "briefing": "briefing",
    "task_analysis": "task_analysis",
    "memory": "memory",
    "infra": "infra",
    "channels": "channels",
    "notices": "notices",
    "watchdog": "watchdog",
    "ecosystem": "ecosystem",
    "workflows": "workflows",
    "assets": "assets",
    "feedback": "feedback",
}

# 全部合法组名（AITEAM_TOOLSETS=all 展开为此集合）。
ALL_TOOLSETS: frozenset[str] = frozenset(MODULE_TOOLSET.values())

# ------------------------------------------------------------
# default 组 = 每会话真正常用的核心能力域。
# 硬顶 ≤50 工具（AnyTool 64 / JARVIS top-5 / 官方 30-50 拐点同源普适护栏）。
# 当前成员工具数：task9 + team2 + memory6 + infra8 + reports3 + notices2 = 30（留 20 头寸）。
# notices 进 default：用户提示的汇总行让模型调 notice_list，缺了它动作句接不住。
# assets（工作流备份）不进：登记一次、放行偶发，不是每会话常用；它的提示写明了工具不可用时的退路。
# feedback（向 OS 维护者反馈）不进：偶发；/os-feedback 写明了工具组被裁掉时的退路。
# project / agent 等按需以 "default,project" 增量挂载，不进 default 免破顶。
# ------------------------------------------------------------
DEFAULT_TOOLSETS: frozenset[str] = frozenset(
    {"task", "team", "memory", "infra", "reports", "notices"}
)

# ============================================================
# 写类工具显式清单（AITEAM_READONLY=1 时剔除）。
#
# 判据：写工具是调用会改变别的会话能感知到的状态的工具，包括新增、修改、删除记录，
# 占用租约或锁，改配置。读路径上自带的幂等整理不算写：谁先读都收敛到同一结果，也不
# 产生新信息。已知三例按此保留为读：notice_list 刷新时把条件已消失的通知转为
# cleared，briefing_list 把超过 14 天的简报转为 expired，os_health_check 纠正与实际
# 监听进程不一致的 PID 记录。
#
# 生成方法（可复核维护）：逐工具看其调用的后端 HTTP 动词——
#   POST / PUT / DELETE = 写；GET = 读。在此基础上人工校正一类边角：
#   GET 却有副作用者补入写清单：os_restart_api（重启进程）、
#   memory_reconcile_candidates（默认取得或续约 30 分钟整理租约，挡住别的会话）。
#   没有「POST 却只读」的例外：diagnose_task_failure 曾被这样豁免，实际每次都
#   落一条 task.failure_diagnosed 事件，只读档下照样写库（test_toolsets 按动词
#   扫全部工具，新增例外须先过那条用例）。
# 未列入者即读类（*_list/*_get/*_search/*_read/*_status/*_check/*_trace/
#   *_query/*_summary/*_recommend 等），只读档保留。
# 按模块分组便于对照 tools/*.py 维护。
# ============================================================
WRITE_TOOLS: frozenset[str] = frozenset(
    {
        # agent
        "agent_update_status",
        # assets（登记与比对写库；放行与排除改扫描命中的处置）
        "asset_root_enroll",
        "asset_backup_run",
        "asset_scan_resolve",
        # briefing
        "briefing_add",
        "briefing_resolve",
        "briefing_dismiss",
        # channels（channel_read_ack 走 POST 且真的写水位；channel_unread 是纯读）
        "channel_send",
        "channel_read_ack",
        "session_launch",
        # Its request only checks (GET); the hook applies the declaration when it observes
        # the call, which changes the names other sessions reach this one by.
        "channel_identity",
        # feedback（起草落台账；发布是对外写；account 可删除本机授权；列台账为读）
        "feedback_draft",
        "feedback_submit",
        "feedback_account",
        # ecosystem（scan/apply/tag/claim/pin/mark 等一律写；summary/search/status 为读）
        "ecosystem_scan",
        "ecosystem_scan_periodic",
        "ecosystem_refresh",
        "ecosystem_deep_review_request",
        "ecosystem_deep_review_request_batch",
        "ecosystem_deep_review_cancel",
        "ecosystem_tag_apply_batch",
        "ecosystem_tag_dispatch_llm",
        "ecosystem_tag_apply_llm_result",
        "ecosystem_apply_shallow_summary",
        "ecosystem_apply_architecture_md",
        "ecosystem_apply_debate_result",
        "ecosystem_apply_quality_review",
        "ecosystem_trigger_debate",
        "ecosystem_link_debate_meeting",
        "ecosystem_link_integration_task",
        "ecosystem_start_integration",
        "ecosystem_mark_as_reference",
        "ecosystem_repo_manual_status",
        "ecosystem_claim_shallow",
        "ecosystem_claim_review",
        "ecosystem_release_claim",
        "ecosystem_quick_setup",
        "ecosystem_index_update",
        # summaries save their markdown as a report by default (save_report=True)
        "ecosystem_summary_weekly",
        "ecosystem_summary_by_tag",
        "ecosystem_summary_top_n",
        "ecosystem_summary_health",
        # infra（os_restart_api 虽走 GET 但重启进程，显式补入）
        "os_restart_api",
        "model_config_set",
        "os_config_change",  # writes the user's installed copies (after a previewed consent)
        # notices
        "notice_dismiss",
        # meeting
        "meeting_create",
        "meeting_send_message",
        "meeting_conclude",
        "meeting_update",
        "debate_start",
        "debate_code_review",
        # memory
        "memory_add",
        "memory_invalidate",
        "memory_reconcile_apply",
        "memory_reconcile_candidates",  # claims or renews the reconcile lease unless peek=true
        # project
        "project_create",
        "project_update",
        "project_delete",
        "dismiss_project_registration",
        # reports
        "report_save",
        # task
        "task_run",
        "task_create",
        "task_create_batch",
        "task_update",
        "task_memo_add",
        # task_analysis（两者都落事件；failure_analysis 另写任务 memo）
        "failure_analysis",
        "diagnose_task_failure",
        # watchdog（verify_completion 记录核验结果，属写）
        "verify_completion",
        # workflows
        "workflow_reconcile",
    }
)

# Write tools whose MCP annotation says destructiveHint=True, listed one by one, never
# guessed from names; the spec defaults it to true, so every other write tool says False.
# Criterion: high-impact operations - deleting data or overwriting it beyond recovery,
# rewriting local configuration, restarting a service, or changing (invalidating,
# merging) the direction-layer memory every session shares. Routine work-state updates
# and appends are not. Hints for clients only: OS grants or refuses nothing on them.
DESTRUCTIVE_TOOLS: frozenset[str] = frozenset(
    {
        "project_delete",  # deletes the project and everything filed under it
        "memory_invalidate",  # takes a direction-layer entry out of every later session
        "memory_reconcile_apply",  # merges and invalidates memos in bulk
        "os_restart_api",  # kills the running API process
        "os_config_change",  # rewrites the user's installed copies
        "feedback_account",  # sign_out deletes this machine's GitHub App authorization
        "ecosystem_tag_apply_batch",  # replace_auto deletes each repo's existing auto tags
        "model_config_set",  # rewrites (or removes) the model key in the local settings
    }
)


def tool_annotations(name: str) -> ToolAnnotations:
    """The read/write hints a tool declares: read unless WRITE_TOOLS lists it, then DESTRUCTIVE_TOOLS decides."""
    if name not in WRITE_TOOLS:
        return ToolAnnotations(readOnlyHint=True)
    return ToolAnnotations(readOnlyHint=False, destructiveHint=name in DESTRUCTIVE_TOOLS)


# 只读档识别的真值集合。
_READONLY_TRUE = frozenset({"1", "true", "yes", "on"})


def _warn(msg: str) -> None:
    """向 stderr 打警告——stdio server 的 stdout 是 MCP 协议信道，绝不可污染。"""
    print(f"[aiteam.toolsets] {msg}", file=sys.stderr)


def resolve_toolsets(raw: str | None) -> set[str]:
    """解析 AITEAM_TOOLSETS，返回启用的 toolset 名集合。

    - None / "" / "all" → 全部组（等于历史全量行为）；
    - "default" → :data:`DEFAULT_TOOLSETS`；
    - 逗号列表：``default`` 展开为核心组、``all`` 展开为全部，其余按组名收录；
      未知组名 → stderr 警告并忽略；
    - 全部 token 无效 → 警告并回退全部组（保证 server 照常拉起，功能纯增益）。
    """
    if raw is None:
        return set(ALL_TOOLSETS)
    text = raw.strip().lower()
    if text in ("", "all"):
        return set(ALL_TOOLSETS)

    enabled: set[str] = set()
    for token in text.split(","):
        name = token.strip()
        if not name:
            continue
        if name == "all":
            enabled |= set(ALL_TOOLSETS)
        elif name == "default":
            enabled |= set(DEFAULT_TOOLSETS)
        elif name in ALL_TOOLSETS:
            enabled.add(name)
        else:
            _warn(f"未知 toolset «{name}» 已忽略；合法组名：{sorted(ALL_TOOLSETS)}")

    if not enabled:
        _warn("AITEAM_TOOLSETS 无任何合法组名，回退全部组。")
        return set(ALL_TOOLSETS)
    return enabled


def resolve_readonly(raw: str | None) -> bool:
    """解析 AITEAM_READONLY；取值 1/true/yes/on（大小写不敏感）为只读档。"""
    if raw is None:
        return False
    return raw.strip().lower() in _READONLY_TRUE


def tool_registered(module_shortname: str, tool: str, environ: Mapping[str, str]) -> bool:
    """Whether ``register_all`` in a process with ``environ`` registers ``tool`` of that module.

    The same two settings, read the same way: the toolset switch, then the read-only
    profile for a write tool. Lets a process that serves sessions (the API, whose HTTP
    MCP is registered from its own environment) tell whether a tool is on offer.
    """
    if not module_enabled(module_shortname, resolve_toolsets(environ.get("AITEAM_TOOLSETS"))):
        return False
    return not (tool in WRITE_TOOLS and resolve_readonly(environ.get("AITEAM_READONLY")))


def module_enabled(module_shortname: str, enabled_toolsets: set[str]) -> bool:
    """判定某模块是否应注册；未映射模块 fail-open（永远注册）保住全量兜底。"""
    toolset = MODULE_TOOLSET.get(module_shortname)
    if toolset is None:
        return True
    return toolset in enabled_toolsets
