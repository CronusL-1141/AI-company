# MCP 工具

[English](mcp-tools.md) · [简体中文](mcp-tools.zh-CN.md)

全部工具分组，以及怎么少加载一些。

## 少加载一些工具

按客户端选择 MCP 工具面，不必为每次会话加载全部能力。

- **alwaysLoad 动态轮换**：会话启动期用一条 SQL 按 **7 天真实调用频率**重算高频工具白名单（跨天数 ≥2 挡时段性爆发 + 20% 迟滞防抖，硬顶 ≤5），CC 据此对它们豁免 ToolSearch。不叠加、不手调；统计失败静默降级为全 defer，每次名单落台账可审计。
- **`AITEAM_TOOLSETS` 分组开关**：19 个能力域 toolset，启动期环境变量决定注册哪些模块。`default` 核心档 = task/team/memory/infra/reports/notices（30 工具，硬顶 ≤50），可 `default,ecosystem` 增量挂载——适配有工具数上限的非 CC 客户端。
- **`AITEAM_READONLY` 只读档**：与分组正交叠加，按显式清单剔除全部写工具、只留读工具，适合审计 / 观察者会话。写工具指会新增、修改、删除记录，占用租约或改配置的工具；列表类读工具自带的整理（如通知刷新、过期简报转 expired）照常发生。

## 设置

MCP server 可按客户端暴露完整工具清单或较小的工具集。两个环境变量在 server 启动时读取；配置变化在下次启动时生效，不改变已经运行的 server。

**`AITEAM_TOOLSETS`** - 选择注册哪些能力域分组：

- 未设置或 `all` - 完整注册清单（向后兼容）
- `default` - 仅核心组（`task,team,memory,infra,reports,notices` = 30 工具，硬顶 <=50）
- 逗号分隔的组名列表，可混入 `default` 做增量加载，如 `AITEAM_TOOLSETS=default,ecosystem`
- 未知组名 stderr 警告并忽略（配置写错绝不拉不起 server）

**`AITEAM_READONLY=1`** - 与分组正交叠加，注册后剔除全部写工具（create/update/delete/apply/send/... 及 `os_restart_api`），只留读工具。写工具指会新增、修改、删除记录，占用租约或改配置的工具；列表类读工具自带的整理（如通知刷新、过期简报转 expired）照常发生。适合审计/观察者会话。

19 个分组（带 * 为 default 组）：

| 组名 | 工具数 | 组名 | 工具数 | 组名 | 工具数 |
|---|---|---|---|---|---|
| task * | 9 | project | 6 | links | 3 |
| team * | 2 | agent | 6 | channels | 8 |
| memory * | 6 | meeting | 10 | task_analysis | 2 |
| infra * | 8 | briefing | 4 | watchdog | 1 |
| reports * | 3 | analytics | 4 | workflows | 3 |
| notices * | 2 | ecosystem | 42 | assets | 4 |
| feedback | 4 | | | | |

```bash
# 示例：精简核心 + ecosystem，只读档
AITEAM_TOOLSETS=default,ecosystem AITEAM_READONLY=1 python3 -m aiteam.mcp.server
```

## 工具一览

127 个 MCP 工具，分布在 20 个模块。

> 下表为精选摘录——全量清单在 `src/aiteam/mcp/tools/`，由 `scripts/check_readme_numbers.sh` 机器计数校验。

### 团队管理

| 工具 | 说明 |
|------|------|
| `team_status` | 获取团队详情和成员状态 |
| `team_list` | 列出所有团队 |

### Agent 管理

| 工具 | 说明 |
|------|------|
| `agent_update_status` | 更新已记录的 Agent 状态 |
| `agent_list` | 列出团队成员 |
| `agent_template_list` | 获取可用的 Agent 模板列表 |
| `agent_template_recommend` | 根据任务描述推荐最适合的 Agent 模板 |

### 任务管理

| 工具 | 说明 |
|------|------|
| `task_run` | 创建团队任务，支持父子、依赖与等待状态；不启动执行 |
| `task_status` | 查询任务完整记录；memo 历史折叠为条数加最近一条 |
| `task_create` | 创建项目任务，支持父子与依赖；`auto_start` 只改状态，已退役的 `task_type` 保留但不产生作用 |
| `task_create_batch` | 原子创建 1–100 个任务，支持本批 `@key` 引用和幂等键 |
| `task_update` | 更新或清空字段、改挂父任务、记录等待及校验版本；完成时检查子任务并解除依赖阻塞 |
| `task_list_project` | 列出项目下所有任务 |
| `task_memo_add` | 为任务添加执行备忘记录；回执只给 ID 与预览，不回显全文 |
| `task_memo_read` | 读取任务备忘，默认最新在前，可按类型、时间过滤并在服务端分页 |

字段清空、冲突处理、等待和完成规则见[日常 MCP 入参指南](task-wall-mcp-guide.md)
与[任务生命周期及用量证据契约](task-usage-implementation-design.md)。

### 外部 Codex 用量

| 工具 | 说明 |
|------|------|
| `usage_reconciliation` | 对比已保存 journal、agent 登记及外部执行证据，给出范围、缺口与截断情况，不调用模型 |

使用 `aiteam codex-exec run --caller-harness claude-code -- --ephemeral "任务"`
为外部 Codex 执行保留最小用量回执。显式传入 `--project-id` 和 `--task-id` 可关联项目与任务。
命令的 stdout 透传原生 JSONL，API 不可用时先保留私有本地账据，之后可重放。
原来的直接 `codex exec` 调用不会被自动拦截；未验证账号、模型及服务档位的回执独立展示，
不混入套餐估值。详见[外部执行使用说明](../src/aiteam/data/USAGE.external-exec.md)。

### 会议系统

| 工具 | 说明 |
|------|------|
| `meeting_create` | 创建结构化会议（8 种模板，关键词自动匹配） |
| `meeting_send_message` | 发送会议消息 |
| `meeting_read_messages` | 读取会议记录 |
| `meeting_conclude` | 总结会议结论 |
| `meeting_template_list` | 获取可用会议模板列表 |
| `meeting_list` | 列出所有会议 |
| `meeting_update` | 更新会议元数据 |

### Channel 通讯

| 工具 | 说明 |
|------|------|
| `channel_send` | 向频道发信，可点名项目中的当前会话名 |
| `channel_read` | 读取频道消息 |
| `channel_unread` | 统计会话在项目各频道的未读 |
| `channel_read_ack` | 将频道的已读进度确认到实际读完的最后一条 |
| `channel_mentions` | 按给定名字查点名历史 |
| `channel_identity` | 改名、恢复系统默认名或增减会话负责的任务 |
| `channel_who` | 查当前会话名、任务负责人及可识别的 Codex 窗口 |
| `session_launch` | 在已登记项目中打开新会话，带上第一句话和来源说明 |

用 `channel_who` 查收件人的当前 `name`，也可传 `task_id` 找负责人。要在任务本身留言，用 `task_memo_add`。
点名必须能从工作目录推断项目或显式传 `project_id`。任一点名被拒，整条不存，`rejected` 会给出改法。
已知收件人离场时，信会保存，回执在 `unheld` 中说明。用自己的当前名字作为 `sender` 方便对方回复。
API 能识别本项目的 Claude Code 发件会话时会补上这个名字。

按提示读信，然后每个频道确认一次，取该频道实际读完的最后一条作为已读进度。
Codex 用提示里的当前名字作为 `reader`。旧名和以往发给宿主共享名、任务名的未读可继续从收件箱读完。
另一会话接手已经放出的名字时，该名字的未读一起转给它。

设置页的「允许 agent 拉起新会话」默认开启。关闭后，命令行和 Dashboard 仍可用。拉起需要单机 API 只用一个 worker 并只监听回环地址。
宿主可能要求你先在新窗口确认目录信任。点名和消息不会开窗。拉起记录会保留首句全文。

### 辩论系统

| 工具 | 说明 |
|------|------|
| `debate_start` | 启动 4 轮结构化辩论（Advocate→Critic→Response→Judge） |
| `debate_code_review` | 启动代码审查辩论会话 |

### 智能分析

| 工具 | 说明 |
|------|------|
| `failure_analysis` | 已冻结：记录失败任务的根因 |
| `decision_log` | 记录决策到驾驶舱时间线 |
| `context_resolve` | 解析当前上下文，获取相关背景信息 |

### 记忆系统

| 工具 | 说明 |
|------|------|
| `memory_search` | 检索团队记忆 — scope 内近期窗口粗召回 + 纯 Python BM25 重排（中文 bigram，无向量/embedding） |
| `memory_add` | 写方向层记忆（偏好/纠正/设计意图，kind 四类；桶字符配额 1200/1500/300、单条 ≤400 字，supersedes 置换；置换 global/user 条目须带 `confirm_shared_scope=true`） |
| `memory_invalidate` | 显式失效一条方向层记忆（按 id 或唯一子串定位；失效不删除，可审计）；global/user 条目所有项目共享、team/agent 遗留条目归属无从校验，失效都须带 `confirm_shared_scope=true` |
| `memory_list` | 列共享方向层有效条目，可按 kind 过滤 |
| `memory_reconcile_candidates` | 按需整理·粗筛（零 LLM）：BM25 配对候选组 + 方向层清单 + 蒸馏素材 + 操作说明；调用即占本项目整理权（`peek=true` 只看不占） |
| `memory_reconcile_apply` | 应用 agent 确认后的整理操作（合并 / 失效 / 打分 / 提升）；幂等，promote 走体量红线；只对整理权持有者执行，只动当前项目的 memo |

### 知识层

| 工具 | 说明 |
|------|------|
| `unified_search` | 跨 memo / 报告 / 任务的三臂 RRF 检索 — BM25 全文 + 知识图谱扩散 + 精确 ID 匹配 |
| `link_query` | 按节点查询跨域引用图谱（谁引用了它 / 它引用了谁） |
| `link_trace` | 从任意 OS ID（wf_id / commit / 任务 uuid）追踪引用链，附证据片段 |

### Claude Code 模型治理

| 工具 | 说明 |
|------|------|
| `model_config_get` | 读取已观测 Claude Code 模型名及其启动默认值 |
| `model_config_set` | 受保护地修改 Claude Code 设置中的启动默认值，不控制 Codex |

### 信任与可靠性

| 工具 | 说明 |
|------|------|
| `verify_completion` | 验证任务完成状态（状态 + memo 检查，防幻觉） |

### 分析

| 工具 | 说明 |
|------|------|
| `task_execution_trace` | 获取任务的统一执行时间线 |
| `diagnose_task_failure` | 已冻结：诊断任务失败原因 |

### 简报系统

| 工具 | 说明 |
|------|------|
| `briefing_add` | 添加待用户审查的决策项 |
| `briefing_list` | 列出待处理的简报项 |
| `briefing_resolve` | 以决策解决简报项 |
| `briefing_dismiss` | 忽略简报项 |

### 用户提示

| 工具 | 说明 |
|------|------|
| `notice_list` | 列出 OS 向用户显示的提示（摘要行；传 `key` 取单条详情） |
| `notice_dismiss` | 永久忽略一条提示，或暂缓若干小时 |

### 工作流资产备份

| 工具 | 说明 |
|------|------|
| `asset_backup_status` | 已登记的配置目录、各自备份了什么、哪些没备份（疑似密钥拦下、过大），以及待处理的扫描命中 |
| `asset_root_enroll` | 把本会话的 Claude Code 配置目录登记进配置档（立即备份，之后每个会话边界和写文件时都备份），或忽略它；仅 macOS |
| `asset_backup_run` | 立即比对一个已登记的目录，备份有变化的部分 |
| `asset_scan_resolve` | 用户对一条疑似密钥命中的答复（带原话、留审计）：放行这一版内容，或把文件排除出备份 |

### 向维护者反馈

| 工具 | 说明 |
|------|------|
| `feedback_draft` | 为 AI Team OS 维护者起草 bug（GitHub Issue）或建议（Discussions 的 Ideas）：疑似密钥拒发，个人路径与名字改写，私有术语拒发；返回将要发出的原文、相似条目与内容哈希 |
| `feedback_submit` | 用户在客户端自己的确认框里同意后发布；没有 gh 时，用户在第二个弹框里授权 OS 的 GitHub App（只能动反馈仓库的 issue 与讨论）后发出；没有确认框时，改给预填好的 GitHub 网页，由用户在网页上提交 |
| `feedback_account` | 反馈走哪条路（用户的 gh 或 OS 的 GitHub App 授权）、以谁的身份；退出 App 授权 |
| `feedback_list` | 本机发过的反馈：类别、标题、状态、GitHub 编号与链接 |

### 报告（数据库存储）

| 工具 | 说明 |
|------|------|
| `report_save` | 保存报告到数据库，支持项目隔离（研究/设计/分析/会议纪要） |
| `report_list` | 列出报告，支持按项目、类型、作者、主题过滤 |
| `report_read` | 通过报告 ID 读取报告 |

### 生态研究（42 个工具）

OS 内最大的单一工具族——从扫描到集成的完整研究漏斗：

| 工具 | 说明 |
|------|------|
| `ecosystem_scan` / `ecosystem_scan_periodic` | 按项目画像（stars / topics）扫 GitHub，单次或周期 |
| `ecosystem_search` / `ecosystem_search_by_capability` | 检索已入档的研究知识库 |
| `ecosystem_deep_review_request` / `..._request_batch` | 派发架构深评 agent，单发或批量 |
| `ecosystem_tag_list` / `..._apply_batch` / `..._dispatch_llm` | 标签规则引擎 + LLM 辅助打标 |
| `ecosystem_summary_weekly` / `..._top_n` / `..._health` | 周报速览、Top-N 与知识库健康报告 |
| `ecosystem_diff_period` / `ecosystem_index_diff_latest` | 期间对比 diff + 索引对账 |
| `ecosystem_mark_as_reference` / `ecosystem_start_integration` | Stage 3 标记：留作参考，或直接发起集成任务 |
| … | 42 个工具全家族见 `src/aiteam/mcp/tools/ecosystem.py` |

### Prompt Registry

| 工具 | 说明 |
|------|------|
| `prompt_effectiveness` | 已冻结：查看模板效果指标 |

### 项目管理

| 工具 | 说明 |
|------|------|
| `project_create` | 创建项目 |
| `project_list` | 列出所有项目 |
| `project_update` | 更新项目设置 |
| `project_delete` | 删除项目 |
| `project_summary` | 获取项目快速状态摘要 |

### 系统运维

| 工具 | 说明 |
|------|------|
| `os_health_check` | 检查 MCP 能否访问 API，并核验本机 API 进程身份 |
| `os_restart_api` | 安全重启；`dry_run=true` 预检导入，`source_root` 指定开发 checkout |
| `os_config_change` | 经预览同意后才改用户的安装：先预览（逐文件 sha256 与 10 分钟 token），再带用户原话应用；写前备份并记一条决策事件 |
| `event_list` | 查看系统事件流 |
| `agent_activity_query` | 查询 Agent 活动历史和统计数据 |
| `find_skill` | 三层渐进技能发现（快速推荐 / 分类浏览 / 完整详情） |

开发时可先调用 `os_restart_api(source_root="/绝对仓库路径", dry_run=true)`，预检导入而不启停服务。
重启沿用原数据库和登记地址。API 无应答或 MCP 连不通时，在终端运行 `aiteam service restart`。
重启会核实本机服务的归属和会话是否在工作。`aiteam service status` 可查看运行中的 API 地址、
版本与启动来源。

事件推送以有超时的并发发送隔离慢 WebSocket 客户端；Dashboard 在 200 毫秒窗口内合并
查询刷新，正常等待中的请求不因新事件被取消。刷新超过 30 秒才取消该次捕获的请求，
不会误取消同一查询键上的后续新请求；后续事件可重试，不会永久卡住该类刷新。
普通 API 请求最多使用五个 SQLite 并发槽中的四个，
给 hook 事件保留一个槽，总并发上限仍为五个。
