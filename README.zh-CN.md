[English](README.md) | [中文](README.zh-CN.md)

# AI Team OS

<!-- Logo placeholder -->
<!-- ![AI Team OS Logo](docs/assets/logo.png) -->

### 会话可以结束，工作不必从头开始。

AI Team OS 为你的 **Claude Code 与 Codex** 会话保留一份记录：任务及其负责人、进度 memo、决策、报告，以及会话之间的消息。记录存在你自己的机器上、在任何一次对话之外，所以一个会话结束后，下一个会话（不论在哪个宿主）都能读到已经记下的内容，而不必从零重建上下文。会话之间也能互相联系：在信道上按名字点名一个会话，在支持点名唤醒的环境里，它会被唤醒来读这条消息。本机的 Dashboard 展示每个项目的任务和正在干活的会话。

![总览：左侧是有会话在干活的项目；右侧是所选项目的任务、会话、暂缓事项与最近动态](docs/screenshots/dashboard-home.png)

每个宿主保留自己的 Agent 工具、权限和设置。OS 负责记录与展示工作，不负责运行 Agent。

> 🤝 **Codex 现已可用。** 可以单独使用 Codex 或 Claude Code，也可以让两端共用 OS 的任务墙、项目记忆、报告、信道与 Dashboard。Codex 通过自己的 MCP 和 Hook 配置接入，原生 Agent 工具、宿主设置和 Hook 授信保持独立。各端的接入方式与能力边界见下文。

<!-- 上方 Codex 兼容说明跨版本保留。每次发版时，用该版本已核验的摘要整体替换当前公告；历史细节保留在 CHANGELOG.zh-CN.md。 -->

> ⚡ **v1.19.0 — 新版 Dashboard、按 API 价格计的用量，以及点名唤醒。** Dashboard 有了项目导航栏和展示每个项目任务与会话的总览，并跟随系统的深色模式。新增的用量概览按公开 API 价格展示 Claude Code 与 Codex 随时间的用量；API 现在会从 LiteLLM 的公共价格表更新这些价格，怎样让它不联网见更新日志。在信道上点名一个会话现在会唤醒它，每个会话有了自己的名字，也可以带着第一句话拉起一个可见的会话。每份数据库只由一个 API 进程服务，本机 API 拒绝跨站的浏览器请求。更新后请重启 API 和每个打开着的会话；Codex 的 hook 不需要重新授信。源码安装且用 Codex 的，还要在安装 checkout 里运行 `python3 scripts/codex_adapter.py update`，用 launchd 保活的同步中心还要运行 `python3 scripts/install_center_launchd.py --apply`；用过定时唤醒的节点在更新前有几步要做。详见更新日志。
>
> 完整版本历史：[CHANGELOG.zh-CN.md](CHANGELOG.zh-CN.md)

[![Python](https://img.shields.io/badge/Python-3.11%2B-blue?logo=python)](https://python.org)
[![License](https://img.shields.io/badge/License-MIT-green)](LICENSE)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688?logo=fastapi)](https://fastapi.tiangolo.com)
[![React](https://img.shields.io/badge/React-19-61DAFB?logo=react)](https://react.dev)
[![MCP](https://img.shields.io/badge/MCP-Protocol-orange)](https://modelcontextprotocol.io)
[![Stars](https://img.shields.io/github/stars/CronusL-1141/AI-company?style=flat)](https://github.com/CronusL-1141/AI-company)

---

## 跨会话保留什么

并行 Agent 要真正有用，就必须看清谁负责、实际发生了什么、接下来从哪里继续。AI Team OS 把这些答案保留在单次聊天之外：

- **任务与交接**：归属、进展 memo、阻塞和完成记录留在项目任务墙上。
- **项目记忆与报告**：检索已有决策和证据，不必每次从头重建上下文。
- **团队通讯**支持按当前会话名跨宿主点名，以及在项目收件箱读信和确认已读。
- **工作可见性**：在同一个 Dashboard 中查看 Leader、成员、工具活动与项目汇总。

OS 记录并呈现工作，所选宿主运行 Agent，由你决定它们获准做什么。

---

## 它是怎么工作的

**你确定范围，每个根会话有自己的 Leader。** Claude Leader 与 Codex Leader 可以共同推进同一项目，无需冒充同一进程，也无需共用宿主配置。

1. 解析当前项目，读取任务墙、相关 memo 和记忆。
2. 由会话 Leader 使用所在宿主的原生 Agent 工具协调获准工作。成员归属父队，Codex 原生 nickname 与角色、任务名分开保留。
3. 通过共享 MCP 工具记录进展、决策和报告。其他会话从相同项目记录和信道接续工作。
4. 在 Dashboard 对照已记录工作与当前活动。本版观测更新明确标注宿主，当前区域只展示新鲜工作证据，等待或历史记录折叠而不删除。

Claude Code 已安装的 Hook 可自动提供启动简报和方向层上下文。Codex 通过 MCP 读取同一份记录，由自己的适配器处理已支持的观测。OS 不替代任一宿主的调度、权限或 Agent 生命周期。

---

## 核心能力

### 1. 跨会话协作

共享项目记录和信道连接不同会话，执行仍留在各自的原生宿主中：

- **每个根会话一位 Leader**：当前实现将已登记会话与 Claude 文件观测合并，明确标为 `Claude Leader` 或 `Codex Leader`。Codex 原生子线程进入父队，不另立 Leader。
- **当前工作与历史**：新鲜 `busy` 证据驱动当前名单；等待、关闭和陈旧记录作为历史保留。来源或模型未观测到时保持未知。
- **项目与 Worktree 可见性**：交接或续接前查看当前任务、已观测上下文以及未提交的工作。
- **跨宿主消息**：用 `channel_send` 和 `channel_read` 收发消息。
- **按需拉起会话**。在已登记项目内运行 `aiteam launch codex --prompt "请概括这个项目"`，或从项目页、任务详情打开新会话。macOS 优先用 Orca，其次用系统终端。Linux 返回一行手动启动命令。设置页可查看首句、发起来源、开窗和报到状态。
- **Claude Code 扩展**：已安装 CC Hook 在压缩后重新注入会话简报，并支持会话注册表观测与后台任务可见性。这些注入路径不是 Codex 功能。

### 2. 记忆系统 v2：共享方向与任务历史

让团队偏好和任务证据跨会话可用，不依赖某一次聊天还剩多少上下文。

- **方向层**（用户偏好 / 纠正 / 设计意图，kind 四类）：按桶限制字符配额（global 1200 + 每 project 1500 + user 300 = 3000 字，单条 ≤400 字），支持 `supersedes` 置换与可审计的失效，不直接删除。写入侧扫描不可见字符、指令覆盖句式和凭据形态。Claude Code 的 SessionStart 与 SubagentStart Hook 注入这些上下文；Codex 通过已配置的工具读取共享记录。
- **情景层**（`task_memos` 台账）：任务级执行备忘独立成表（行级 ID / 失效轴 / 质量分 / scope_path），纯 Python **BM25 中文检索**按需召回，123 条历史零丢失回填。
- **按需整理**（`memory_reconcile`）：零 LLM 粗筛配对候选，Agent 确认后合并 / 失效 / 打分 / 蒸馏提升——"Agent 算、工具存"，不引入任何后台常驻进程。

落点：MCP `memory_add` / `memory_list` / `memory_invalidate` / `memory_search` / `memory_reconcile_candidates` / `memory_reconcile_apply`。

### 3. 工具渐进式加载治理（v1.9.0 新）

按客户端选择 MCP 工具面，不必为每次会话加载全部能力。

- **alwaysLoad 动态轮换**：会话启动期用一条 SQL 按 **7 天真实调用频率**重算高频工具白名单（跨天数 ≥2 挡时段性爆发 + 20% 迟滞防抖，硬顶 ≤5），CC 据此对它们豁免 ToolSearch。不叠加、不手调；统计失败静默降级为全 defer，每次名单落台账可审计。
- **`AITEAM_TOOLSETS` 分组开关**：19 个能力域 toolset，启动期环境变量决定注册哪些模块。`default` 核心档 = task/team/memory/infra/reports/notices（30 工具，硬顶 ≤50），可 `default,ecosystem` 增量挂载——适配有工具数上限的非 CC 客户端。
- **`AITEAM_READONLY` 只读档**：与分组正交叠加，按显式清单剔除全部写工具、只留读工具，适合审计 / 观察者会话。写工具指会新增、修改、删除记录，占用租约或改配置的工具；列表类读工具自带的整理（如通知刷新、过期简报转 expired）照常发生。
- **8 个 Agent 模板中有 7 个声明最小权限**：builder、reviewer、researcher、architect 禁用删项目、重启 API 与改 Agent 状态三个 OS 工具（状态由 hook 生命周期流转），researcher 另禁 Edit / Write / NotebookEdit；会议主持与辩论正反方禁用前两个。Claude Code 2.1.281 对项目级与用户级定义都会强制执行（2026-09-25 实测）；更早的版本可能只把它当声明。Codex 使用自己的原生权限控制，不解释 CC 模板字段。

### 4. Claude Code Workflow / ultracode 观测（v1.7.0）

OS 不拦截 CC 内置的 **ultracode/Workflow**，而是做它的持久化治理层。每次 Workflow 运行都被自动追踪进 OS，无需手动建队：

- **自动追踪**：hook 在运行启动时把每次 Workflow 落成一个 OS "团队"（`workflow-<wf_id>`）
- **Dashboard `/workflows`**：运行卡片实时流 + 相位泳道时间线 + 逐 agent 遥测 —— tokens / 时长 / 状态 / 工具调用数，running 期经 journal 增量 tail 实时推进
- **实测标定的卡死检测**：stall 阈值基于 3,378 个真实 agent 间隔实测标定（p99 = 77.6s，健康 agent 最长静默 173.8s），取最坏健康值的 5.2 倍——宁可迟判，绝不误报
- **项目详情集成**：workflow 团队行内展示 run 摘要（状态 / agent 数 / 耗时 / 完成时刻）+「查看泳道」直达；成员显示语义阶段标签（如 `audit:数据源A`）而非编号
- **Claude Leader 文件观测**：后端可从 Claude 本地记录中读取会话、模型和活跃信息，补充已登记 Leader。Codex 身份使用独立的原生元数据路径。
- **MCP 工具**：`workflow_list`（浏览运行）、`workflow_get`（完整归档 + 逐 agent 明细）、`workflow_reconcile`（OS 离线后从落盘快照对账修复）
- **摄取自愈**：hook 回执锚点 + 落盘快照对账 + reaper 保底三重机制自动弥合离线缺口，落盘的已完成运行会被幂等摄取；跨项目归属按落盘路径 slug 匹配注册项目

### 5. 生态研究平台 — 42 个工具

项目隔离的**知识库**，研究产物随时间累加。每个仓走过 4 阶段（v1.5.0 起的渐进式漏斗），token 高效触发 + append-only 历史：

- **Stage 0 — 入档即浅扫**：新入档仓自动派 `researcher` 出 200-400 字总结（核心功能 / 定位 / 优势）。8 类失败处理 + **自学习挂载点**（同类失败 ≥ 3 仓经 `self_learning_pending` 暴露；队列留出 recorder/searcher 注入位，可接自己的经验库）
- **Stage 1 — 按需架构分析**：用户挑研究方向（"memory_system"）→ 批量派 `researcher` 读架构关键文件
- **Stage 2 — 多角度辩论**：触发现有 `debate_start`（**不内建辩论引擎，复用会议系统**）
- **Stage 3 — 参考 / 集成标记**：`mark_as_reference` 加 tag 便于未来快速召回；`start_integration` 触发现有 `task_create` 启动实际集成任务
- **活跃/全量双视图**：数据**永不删除**。stars 跌出阈值的仓保留（仅 `is_active=False`）；涨回自动激活 + 重新入队 Stage 0
- **Dashboard `/ecosystem`**：列表带 stage 徽章 + 研究历程 timeline + 项目筛选下拉 + 候选筛选页 (`/ecosystem/research`) + 项目设置 tab —— OS 内最大的单一工具族

### 6. 知识层 — 引用图谱 + 统一检索（v1.8.0）

OS 记录的一切——任务 memo、报告、任务——都成为可召回的知识：

- **引用图谱（P1a）**：零 LLM 正则抽取器从 memo 和报告中挖出 OS 原生 ID 引用（wf_id / commit / 任务 uuid / `[[记忆]]`），落入 append-only 的 `knowledge_links` 表——图谱是派生视图，随时可从源文本重建
- **统一检索（P1b）**：`/api/search` 三臂 RRF 融合——BM25 全文（中文 bigram 原生）、知识图谱扩散（查一个 ID 连带拉出所有关联物）、精确 ID 前缀/标题匹配
- **Dashboard 顶栏全局搜索框**，配套 MCP 工具 `unified_search` / `link_query` / `link_trace`——用自然语言（"归属铁律怎么修的"）、`wf_` id 或 commit hash 召回过往工作

> **为什么采用零 LLM 检索？** ID 抽取和检索在本地运行，不调用模型，图谱可从源文本重建。把检索结果交给 Agent 阅读，仍会消耗所在宿主的正常上下文预算。

### 7. 任务墙、报告与 Dashboard

治理台账与全景可视化，一切有迹可循：

- **任务墙**：待办 / 进行中 / 已完成实时看板，事件驱动 + 智能匹配 Agent + 卡死检测
- **8 种结构化会议模板**（关键词自动匹配，基于六顶思考帽 / DACI / Design Sprint 方法论）——每次会议必须产出可执行结论，"讨论了但没决定"不是有效结果
- **共享 React 19 Dashboard**：项目任务墙、报告、Agent 活动与「活动」页（上方是近一天的图表，下方是事件流水），同 Claude 专属的 Workflow 和模型治理视图并列呈现。

### 8. 可接续的工作

任务墙为正在运行的 Leader 提供可持久保存的计划：

- 找到下一项已获授权的工作，派原生 Agent 前先记录归属。
- 通过任务 memo 和简报保留阻塞与审批请求。
- 交接进展和证据，让其他会话不必猜测就能继续。
- 把研究发现和评审结论转为明确的后续任务。

是否继续执行，取决于宿主会话及你启用的自动化。记录持久化不等于模型始终运行。

### 9. 基于证据的观测

OS 将已记录事实与推断、缺失信息分开：

- **宿主原生身份**：Claude 文件观测与 Codex 精确原生会话元数据各自独立。Codex 的 nickname 和父链确定成员身份，不靠角色文本或 ID 外观推断。
- **新鲜度与归属**：当前实现结合已持久化的项目/会话关系及近期活动，将当前工作与历史行分开；「活动」页的项目筛选遵循已记录归属。
- **可靠工具记录**：稳定 Codex 调用 ID 跨重投与 API 重启关联开始、完成。后续 Hook 可在有界限制内补投完成元数据；缺少可信起止证据时，时长保持未知。
- **Workflow 遥测**：Claude Workflow 视图对账落盘 journal 与持久观测，并使用精确项目路径归属。

### 10. Claude Code 模型治理（v1.8.1）

查看 Claude Code transcript 中观测到的模型，并选择 Claude Code 的启动默认值。这里的设置不控制 Codex 选模。

- **基于 transcript 的发现**：本地 CC 记录提供已观测模型名，包括第三方网关名称，缓存 60 秒。这是观测历史，不是账户当前可用性的实时测试。
- **一键设置全局默认启动模型**：写入 Claude Code 配置目录里的 `settings.json`（见「数据与配置放在哪」），三层写保护——只动 `model` 键、保留 `.bak-aiteam` 备份、原子写入、损坏文件拒写
- **零强制**：只做软提示、绝不拦截，CC Workflow 运行完全豁免

落点：REST `/api/models/{available,default}` · MCP `model_config_get` / `model_config_set` · Dashboard Settings 的模型治理卡。

### 11. 团队协作

协调原生 Agent 与并行 Leader，同时保留各自身份：

- **8 个 Agent 模板**，按工作形态划分：builder、reviewer、researcher、architect，加上会议主持、两个辩论角色和通用团队成员。项目在模板的槽位里填自己的规则，`aiteam agents compose` 合成项目级版本。Claude Code 将其安装为原生模板；Codex 适配器把 builder、reviewer、researcher、architect 装成 Codex 角色。
- **部门分组管理**——工程部/测试部/研究部，支持跨部门协作
- **Channel 通讯系统**：`team:` / `project:` / `global` 三种频道 + `@mention` 支持
- **跨宿主消息**为每个会话提供一个当前名字和一个项目收件箱。Claude Code 与 Codex CLI/Desktop 均有开口时未读提示的实测记录。Codex 通过结构化 `additionalContext` 提供提示。
- **辩论模式**：4 轮结构化辩论（Advocate→Critic→Response→Judge）+ `debate_start` / `debate_code_review`

### 12. 完全透明

追溯 Dashboard 背后的观测与记录：

- **决策驾驶舱**：事件流 + 决策时间线 + 意图透视，每个决策有迹可循
- **活动追踪**：展示已观测 Agent 状态、当前工作和保留历史，证据缺失时明确显示未知
- **What-If 分析器**：提交前对比多个方案，支持路径模拟和推荐

Dashboard 用 `GET /api/teams/dashboard/summary` 读取团队计数和卡片数据，用 `GET /api/teams/dashboard/live-agents` 读取活跃团队的成员。两个入口都接受 `origin` 选择节点，传入 `origin=` 则只查未记录节点的团队。Agent Live 还接受 `project_id` 筛选团队。

### 13. 安全与行为强制

OS 检查补充宿主的原生审批与隔离控制。须安装并审阅对应宿主的 Hook，不假定一端的规则会保护另一端：

- **Guardrails L1**：7 种危险模式检测 + PII 警告 + `InputGuardrailMiddleware`
- **本地 API 边界**：REST API 没有账号体系，所以只监听 `127.0.0.1`，`aiteam up` 也一样。它只应答指向本机的 Host（`localhost` 与回环地址），挡住 DNS 重绑定。浏览器标为 `Sec-Fetch-Site: cross-site` 的请求不分方法一律拒绝，别的网站也就触发不了会写数据的读接口；不发这个头的旧浏览器，写请求与 WebSocket 握手的 `Origin` 若既不是 API 自己提供的 Dashboard、也不是本机回环上的开发服务器，同样拒绝。Hook、MCP 与脚本两个头都不带，不受影响。要给别的机器用，运行 `aiteam up --host 0.0.0.0`；其他地址一律拒绝，`::` 也是（它只监听 IPv6），因为本机的 hook 与 MCP 固定经 `127.0.0.1` 连 API。启动时会提示：能连到本机的人都能读写；另外接受的 Host 用 `--allow-host <名字>` 或 `AITEAM_ALLOWED_HOSTS` 逐个写明
- **Claude Code 派工提醒**：CC 专属 Hook 在派出带名字或团队的 Agent 时核对任务墙，在每个会话首次调用 Workflow 时提醒总任务上墙、运行产出回写 OS；不校验 model 等派工字段
- **删除根目录或家目录**：交给 Claude Code 原生的危险删除保护
- **四层防线规则体系**：37 条规则，覆盖工作流、委派、会话和安全层
- **并发编辑告警**：hook 直接按最近编辑事件判定，两个 agent 前后脚碰同一文件即提醒（协作式文件锁工具已于 v1.10.3 退役——实测锁文件在真实运行中从来是空的）
- **Agent Watchdog**：按需 `POST /api/teams/{id}/watchdog/check` + 后台巡检——识别 BUSY 超时 agent、长期 PENDING 任务与依赖已完成却仍 BLOCKED 的任务
- **自巡检**：watchdog 租约巡检 + reaper 对账保底 + kill 前身份校验——OS 不只盯你的 agent，也盯它自己
- **完成验证协议**：`verify_completion` 检查任务状态和 memo 是否存在；产物审查与相关测试仍用于判断结果是否真正正确
- **生态集成配方**：4 个预设配方（GitHub / Slack / Linear / 全栈团队），经 `find_skill(level=2, category="integration")` 查询
- **`find_skill` 三层渐进发现**：快速推荐 → 分类浏览 → 完整详情，降低工具调用开销

### 14. 本地优先的基础设施

OS 不要求另购一套托管模型服务：

- MCP 工具、Hook、存储与 Dashboard 在本地运行。
- 图谱抽取、BM25 检索与整理候选生成不调用模型。
- Agent 推理、读取上下文和 AI 辅助研究使用所配宿主的正常订阅或 API 额度；外部集成可能另有费用。
- 完整 Codex token 与费用归因尚未提供，未知用量不是实测零值。

### 更多能力（旧时代与次要功能 · 仍在运行，按需可查）

- **失败分析（已冻结）**：`failure_analysis`、`diagnose_task_failure`、`prompt_effectiveness` 仍可调用，但已冻结，不再开发。
- **AWARE 循环记忆 · `find_skill` 三层发现（技能 + 集成配方）· Prompt Registry**：详见下方工具全表。调度器（含最后保留的 `wake_agent` 排期）、loop 状态机与 `fleet_dispatch` 已退役，改用 CC 原生 `Cron*` 与按需工具（CC 非常驻原则）。

---

## 共享 HTTP MCP

[共享 HTTP MCP 连接](src/aiteam/data/USAGE.http-mcp.md)复用 OS API，由短暂执行的 helper 提供各连接的工作目录。完整 Codex 安装器配置按需启动 API；手工配置的只读 helper 仍要求兼容 API 已经运行。配置变更后须重新加载宿主连接。项目归属保持隔离，Codex 自动会话身份仍为未知；Claude 的 stdio 配置不变。

## 套餐可用量与 API 等值价格

窗口内的 **重置统计起点** 按钮可主动以最新已保存采样替换统计锚点，跨 API 重启保持。它不会删除用量历史、改变监控设置或触发新采样；下一个额度窗口从自己的开始处算起。

独立、版本化的 OpenAI 价格目录，通过 `aiteam pricing` 和 `/api/pricing` 提供逐请求估值。包含已核实公开费率、精确别名、缓存读写及上下文/服务档位规则；补充价格后可以对原请求重新计算，不把缺价保留成零。结果带价格来源、内容摘要和请求覆盖情况，**不是订阅扣款**。参见[价格使用说明](src/aiteam/data/USAGE.pricing.md)与[价格来源](src/aiteam/data/README.pricing.md)。

打开用量概览或查看套餐估算时，API 在后台检查 Codex 和 Claude 价格。首次读取或距上次尝试满 24 小时，两家共用一次 LiteLLM 下载，价格一天最多核对一次。缺价或上次检查失败时最早 6 小时后重试。价格没变时只更新核对时间，价目保留原版本。下载的价格未经人工核对。如需禁止两家自动下载，可将 `AITEAM_PRICING_CATALOG` 指向有效的本机 OpenAI 价目文件。

独立 Dashboard 页面 `/usage/accounts` 展示原生 **已使用百分比**与 **预计套餐可用量（美元）**，标记为 **本机样本估算**。已识别响应按实际模型、输入、缓存读写及输出用量按现用目录的 Standard API 费率折算；原生日志记录 `service_tier` 时，Fast/priority 按目录中的 Fast 费率计价（Standard 的 2 倍）。每次请求按发生时使用的价格表计价一次，金额存下后不再变，之后调价只影响新的请求。长上下文按每条请求包含缓存的完整输入判断，不按整个会话累计量判断。金额与百分比始终取同一段时间，通常是整个额度窗口。几个账号的 Codex 目录链接到同一份会话记录时，按每次响应写明的额度窗口区分账号。这是本机工作负载的 API 等值样本，不是订阅实付、现金余额、跨设备全账号完整账或官方固定容量。不需要导入请求日志或接入真实账单。原有 Token 归因和 Claude 配置保持不变。参见[账号用量说明](src/aiteam/data/USAGE.account-usage.md)。

本机 Codex 账号核验后默认开启额度采样，用户可设置 30 秒至 30 分钟的间隔或明确暂停，服务重启保留已保存选择。估算用额度窗口开始以来的 API 等值美元，除以同期已用百分点，再乘 100。这段时间的会话记录全部读完才给出金额，没读完时卡片写明数据不完整、还差多少。对不上任何账号或同时对上多个账号的请求不并入金额，在旁边单列次数；没有价格的型号会点名。Spark 消耗保持独立。这不是 AI 会话的 heartbeat，不启动模型回合。

用量自动保存独立于额度采样。API 生命周期内的记录器通过持久文件游标增量保存现存原生日志中的用量事件，包括缺模型和未知 provider 的记录，正在使用的会话先读、历史文件排在后面；暂停采样或关闭页面不停止保存。完整行与游标同事务提交，半行和迟到记录可在后续补读。重启后可补扫仍存在的日志，但从未保存且已删除的历史、停机期间未测到的额度读数无法凭空恢复。只保存用量字段，不保存对话正文或凭据；保存记录不等于把它归到当前账号。参见[账号用量说明](src/aiteam/data/USAGE.account-usage.md)。

## Claude Code 用量折算

「用量概览」按每次请求的型号、实际速度、完整输入和缓存写入时长计算 API 等值金额。经网关调用也按[公开价目](src/aiteam/data/README.claude-pricing.md)折算。缺少请求编号或计价依据时，保留用量，金额留空。型号刚发布、公开价目还没有它时同样先留空，价目更新后自动补上。已有用量不变时，调价不会改写历史金额。

运行 `aiteam usage backfill` 预览可以补算的历史和仍无金额的次数。检查结果后，可用 `aiteam usage backfill --apply` 写入。如果账号目录改了名，命令会在本机已知的 Claude 配置目录中查找同名记录。只有四层用量和请求数都与已有格一致，才用找回的记录补金额。登记路径不变。找不到原始记录或内容不符时不补金额。

## 合并多台电脑的用量

在每台电脑的「用量概览」页（`/usage/overview`）导出这台电脑实测的全部历史。到接收端打开同一页，选择下载的 `.jsonl.gz` 文件导入。在「来自其他电脑」中可以改名、把未匹配的项目算到本机项目，或撤掉一台电脑的导入。中途停止后，重新导入同一文件即可。

新版本首次启动建表后，以下命令不依赖服务在线。

```sh
aiteam usage export --output desk.jsonl.gz
aiteam usage import desk.jsonl.gz --name 书房
aiteam usage imports
aiteam usage imports --remove 书房
```

文件含电脑名、项目名、宿主会话编号、型号、每 15 分钟的用量与原先入账的 API 等值金额，请妥善保管。型号里的本机路径会换成中性代号。缺少会话编号或无法确定来源电脑的请求会跳过并提示次数，退出多机同步后可能遇到这种情况。导入和同步来的记录不再转出。同一会话在同一个刻钟只计一次，本机实测和同步记录优先。导入不会改变套餐页的预计可用量。

**回退到旧版本之前**，请保存文件并先撤掉导入的电脑。旧版无法区分导入行与本机实测行，升级回来后再重新导入。

## 用它开发这个项目

AI Team OS 管理着自身的开发——而且从 v1.7.0 起，它能用自己的遥测数据自证：

Claude Code 与 Codex 会话使用同一套任务记录和信道交换实现与审查证据。两端的原生执行历史保持独立，OS 提供共同的项目记录。

- v1.7.0 → v1.9.0 的每条功能线——观测层、知识层、模型治理、记忆系统 v2、工具加载治理——都是通过 OS 自己追踪的 CC Workflow 运行交付的。打开 `/workflows`，可以逐条泳道回放系统如何构建自己的功能。
- 对 CrewAI、AutoGen、LangGraph 和 Devin 的竞品研究，通过多 Agent 头脑风暴会议持续喂入路线图——会议纪要就存在 OS 自己的报告库里。
- 它也从自己的事故中学习：`scripts/check_invariants.sh` 里的每条机检不变量，都提炼自本仓库历史上的一次真实事故。

开发中使用的任务墙、报告和观测，同样可用于你的项目。

---

## 与主流方案对比

有用的对比不是功能清单，而是：没有一份共享记录时，让工作跨会话延续要付出什么。下面是 Claude Code 与 Codex 用户实际在用的替代做法：

| 替代做法 | 你要付出的 | 仍然缺的 |
|----------|------------|----------|
| **每次新会话重讲一遍上下文** | 每个会话开头的时间，以及忘了讲的部分 | 谁负责哪个任务、什么已经跑过、定了什么以及为什么 |
| **手写笔记**（`CLAUDE.md`、`AGENTS.md`、交接文件） | 要有人写、有人更新，并行的会话会改同一个文件 | 任务状态与负责人、逐任务的进展、实际跑过什么的记录 |
| **问题跟踪工具**（GitHub Issues、Linear） | 在跟踪工具和会话之间来回复制，或为每个宿主接一套集成 | 会话活动、子 agent 与工作流运行、用量、会话之间的消息 |
| **独立的 Agent 框架**（CrewAI、AutoGen、LangGraph） | 把工作从 Claude Code 与 Codex 搬进你自己的程序，用你自己的 API 密钥运行 | 宿主自带的 Agent、权限、套餐与工具 |
| **托管的 AI 工程师** | 另一份订阅，工作在别人的机器上运行 | 你本机的宿主和你自己的审查流程 |

AI Team OS 的成本：一次本机安装（Python 3.11 或更新版本、SQLite），一个本机 API 进程，MCP 工具定义占用的一些上下文（可用工具分组或只读档精简），以及保持 hook 与 Codex 适配器为最新。宿主本身的使用费用照旧。OS 本身不运行 Agent，所以后来的会话能接上多少，取决于之前的会话记下了多少。

---

## 系统架构

概览：**127** 个 MCP 工具 · **292** 个 REST 端点 · **24** 个 Dashboard 页面 · **8** 个 Agent 模板 · **42** 个生态研究工具 · **48** 项红线机检不变量。

```text
Claude Code native agents -> CC MCP / hook adapter    \
                                                      > Shared OS API -> SQLite
Codex native agents       -> Codex MCP / hook adapter /       |
                                                             +-> Dashboard
```

数据库保存按项目归属的任务、记忆、报告、信道与观测。各宿主管理自己的脚本、注册、授信和原生 Agent 控制；共享 OS 后端不会合并这些设置。

### 五层技术架构

```
Layer 5: Web Dashboard    — React 19 + TypeScript + Shadcn UI（24 个页面）
Layer 4: CLI + REST API   — Typer + FastAPI
Layer 3: Team Orchestrator — LangGraph StateGraph（可选 extra — 仅 CLI 图执行需要）
Layer 2: Memory Manager   — 内置 SQLite 存储 + 纯 Python BM25 检索
Layer 1: Storage          — SQLite（WAL 日志）· PostgreSQL 支持在路线图上
```

### 宿主适配器

Claude Code 插件与 Codex 适配器通过独立的安装和授信面向同一个 OS 供数。Codex 适配器位于 `plugin/harness/codex/`，观测入口必须与匹配的 helper 模块一同安装。下方事件映射只描述 Claude Code 适配器。

### Hook 系统（10 个脚本 / 16 个生命周期事件 - Claude Code 适配器）

`POST` 表示不起进程：由 Claude Code 把事件直接发给本机服务（`/api/hooks/cc`），并显示返回的内容。需要 Claude Code 2.1.63 或更高版本；版本更低时这些事件不会被记录，安装器和会话启动都会提示。服务不在时也必须能回答的部分仍然走脚本。开了 Claude Code 沙箱的话，在 `sandbox.network.allowedDomains` 里加上 `"127.0.0.1"`。

```
SessionStart     → auto_install.py, session_bootstrap.py, send_event.py
                   - 自动安装依赖 + 注入启动简报（协议 / 任务墙计数 / 方向记忆）；恢复时只补有变化的段落
                 → session_bootstrap.py resume-tick（仅 resume/fork）
                   - 每次启动都不同的时间戳，避免 Claude Code 连同提示行整批去重
SubagentStart    → inject_subagent_context.py, POST - 注入子 Agent OS 规则（2-Action 等）
SubagentStop     → POST                          - 记录子 Agent 生命周期事件
PreToolUse       → workflow_reminder.py (Agent/Bash/Edit/Write/Workflow), POST
                   - Workflow 追踪提醒 + 事件转发
PostToolUse      → POST                          - 记录工具调用；深扫报告存好后关联到它的记录；前台子 agent 返回时标上下文水位与复用建议；子 agent 越过交接线时提示它写交接 memo
PostToolUseFailure → POST                        - 工具调用失败或被打断时收尾活动记录（状态记为 error）
TaskCompleted    → POST                          - 记录 CC 任务完成（只观测）
TaskCreated      → POST                          - 记录 CC 任务创建（只观测）
TeammateIdle     → POST                          - CC 自己的队友空闲信号，与 OS 存活判据并列记录（只观察，不改任何状态）
UserPromptSubmit → context_tracker.py            - 上下文追踪
                 → channel_unread.py             - 信道未读徽章
                 → agent_watermark.py user-prompt - 子 agent 交付报告时标上下文水位与复用建议
SessionEnd       → POST                          - 记录会话结束事件
Stop             → POST                          - 记录停止事件
PermissionDenied → permission_denied_recovery.py - 权限拒绝自愈
PreCompact       → pre_compact_save.py           - 记下正在压缩的是哪一代上下文（触发后仍可能取消）
PostCompact      → POST                          - 确认压缩真的发生了
                 → pre_compact_save.py PostCompact - compact 启动没跑时，把简报记为已不在压缩后的上下文里，下一条消息补上
WorktreeRemove   → POST                          - 隔离工作区消失
```

---

## 选择安装路径

**桌面候选版**自带 Python 和 Dashboard，可与浏览器、CLI 和 MCP 共用本机服务。发行页同时列出同版验收通过的五份安装包，才能作为正式桌面版使用。请查阅[桌面安装指南](desktop/install.zh-CN.md)。

使用 Claude Code 的 AI 辅助安装时，告诉 Claude Code：
> "Read https://github.com/CronusL-1141/AI-company/blob/master/INSTALL.md and follow the instructions to install AI Team OS"

Claude Code 可读取安装指南并引导完成它的插件配置。Codex 用户应走下方独立的手动路径；Claude 安装器不是 Codex 安装器。

---

> **从源码、插件或 Codex 适配器安装时**，请使用系统 Python。
> 如果安装在 venv 中，AI Team OS 将只在该特定项目中可用。
> 如果当前已激活 venv，请先执行 `deactivate`，再进行安装。

---

## 快速开始

### 前置要求

- Python >= 3.11；开发和验证推荐使用 Python 3.12
- [uv](https://docs.astral.sh/uv/getting-started/installation/)（`pip install uv`）
- 支持 MCP 的 Claude Code 或 Codex；Hook 按宿主分别配置
- Node.js >= 20（Dashboard 前端，可选）
- macOS、Linux 或 Windows。Windows 上的源码安装（方式 B）每个发版提交都由 CI 验收：新装、从上一版更新、回退，并按 Claude Code 的方式经 Git Bash 运行每条已注册的 hook 命令。Codex 适配器（方式 C）要求 POSIX。

> **国内用户提示**：如果访问 GitHub 较慢，建议配置代理或使用 Gitee 镜像（如有）。

### 方式 A：Claude Code 插件安装

> **方式 A 与方式 B 二选一，不要两条都装。** 两者装的是同一个 MCP server，都装会让每个会话加载两份。源码安装器检测到插件已启用时会跳过全局 MCP 注册，除非显式传 `--force-mcp`。

```bash
# 安装 uv（Python 包运行器，MCP 服务器需要）
pip install uv

# 添加 marketplace + 安装
claude plugin marketplace add CronusL-1141/AI-company
claude plugin install ai-team-os

# Restart Claude Code after installation; the first launch configures dependencies

# 随时更新到最新版：先刷新市场
#（只跑 plugin update 会把已装的旧版本报成最新）
claude plugin marketplace update ai-team-os
claude plugin update ai-team-os@ai-team-os
```

> **提示**：Claude Code 首次启动会配置依赖，耗时取决于本地环境。应核验实际加载的 MCP 工具和已安装 Hook，而不是以启动时长判断成功。

### 方式 B：Claude Code 源码安装

> **方式 A 与方式 B 二选一，不要两条都装。** 插件若已启用，`install.py` 会打印一行跳过说明并略过全局 MCP 注册；只有确实要同时跑两份时才用 `--force-mcp`。

```bash
# Step 1: 克隆仓库
git clone https://github.com/CronusL-1141/AI-company.git
cd AI-company

# Step 2: Run the Claude Code installer (MCP + CC hooks + CC templates + API)
python3 install.py

# 重启 Claude Code 以加载 hook 和 MCP 注册
# MCP 会连接共享 API，必要时按需启动
# 在 Claude Code 中运行 /mcp 检查 ai-team-os 工具是否已挂载
```

> **依赖说明**：`greenlet`（SQLAlchemy async 在 Apple Silicon 上必需）已默认内置。`LangGraph` 为可选 extra —— 仅 CLI 图执行路径需要：`pip install 'ai-team-os[langgraph]'`。

### 方式 C：Codex 适配器生命周期

Codex 复用共享 OS 后端，使用独立适配器。按需 runtime 已在 macOS 验证，要求 POSIX：在 Windows 上 `install` 以退出码 1 结束，不写任何文件。源码目录和系统 Python 必须持续可用。

1. 克隆仓库，用系统解释器安装依赖：`python3 -m pip install -e .`。遵循解释器的包管理要求；不要为了配置 Codex 执行 Claude 安装器。
2. 选择已有的本机 API 地址，或为新服务选择空闲端口，一次安装 MCP 连接、header helper 与完整 Hook 适配器：

   ```bash
   python3 scripts/codex_adapter.py install --api-url http://127.0.0.1:8000
   python3 scripts/codex_adapter.py status
   ```

   将 `8000` 换成实际端口。安装器写前备份，保留无关配置和 Hook，失败回滚，遵守 `CODEX_HOME`。新的 Codex 连接会复用兼容的 API，必要时按需启动。关闭终端后 API 继续运行。适配器不安装开机服务或定时重启。
3. 重新加载 Codex，在 CLI/TUI 或 Desktop 的 Hook 设置中检查首次授信提示。MCP 连接成功与 Hook 获得授权是两个验收项。
4. 更新仓库和依赖后，执行 `python3 scripts/codex_adapter.py update`，再执行 `status`。重开 Codex 会话，加载更新后的 hook 和 MCP 配置。Codex 连接助手会保留运行中的服务。若共享 API 仍需加载更新后的代码，见[共享 API 与更新](#共享-api-与更新)。
5. 验证真实 MCP 工具调用，以及已安装 Hook 在 API 和 Dashboard 中的观测记录。复制文件、加载工具表单独都不能证明完整观测链。只改脚本通常保留授信；改变注册声明可能需要重新批准。

普通 `install`、`update` 和 `upgrade` 会检查当前选择的 Codex 配置目录、已核实的在用目录和本源码树的安装登记。用 `--dry-run` 预览范围，或用 `--codex-home` 只处理一个独立目录。更新命令会列出还需要安装的新目录。

多套 Codex 配置共用本机 API 时，接口不兼容和旧启动入口的提醒只发给受影响的配置。旧版 hook 无法报告当前目录时，仍可用安装器或主动检查查看问题。切换账号后，各账号分别记录已显示的修复指引。

Orca 自己管理各账号的配置。更新默认 Codex 安装后，在 Orca 为该账号新开 Codex 窗口同步 Hook 注册。MCP 配置变动后重选账号或重启 Orca。目录未知或互相冲突时，点名消息留作未读，发送回执说明原因。仅能确认 daemon 加载了线程时，花名册显示暂不能确认。

运行 `channel_who` 查看本项目的 Codex 窗口。用 `data.codex_windows.total` 看窗口数，`unknown_threads` 看其中有几个还不能确认当前线程。窗口列表会列出能确认的会话名、启动来源和配置目录。共享终端和 VS Code 的识别范围取决于宿主提供的信息，详见[窗口识别与点名](docs/codex-window-roster.md)。

点名后，将发送回执里的 `wake_lookup` 参数传给 `channel_who` 复查。`queued` 表示已入队，`turn_started` 表示对应输入已进回合。超过 10 分钟还没有逐条回执会显示 `overdue`。默认只列在场会话，能确定查询者且有积压时另给本人摘要。加 `include_wakes=true` 查全项目积压，`include_history=true` 查历史身份，`include_unknown_windows=true` 展开未确认窗口。先核对窗口和 Hook 状态，避免重复发送。

已使用 stdio MCP、只需更新 Hook 的用户，执行 `python3 scripts/codex_adapter.py update --hooks-only`。这会逐字节保留 MCP 配置；切换传输方式须另行明确迁移。

Claude Code 使用自己的配置、启动简报、模板与执行控制。Codex 通过配置的 API 地址连接 HTTP MCP。

### 共享 API 与更新

Claude Code、Codex 和桌面版可共用同一份 SQLite 数据库的 API。服务按库记录提供服务的代码及 Python 解释器。已登记的按需服务停止后，下次仍用原安装启动。不同安装的客户端在接口兼容时可以连接同一个服务。包版本不同本身不会触发服务替换。接口不兼容时，错误会指明应更新哪份安装。显式设置 `AITEAM_API_URL` 时只连接指定地址。

- **源码安装**。在原安装使用的检出目录运行 `python3 install.py --update`，也可直接运行 `python3 scripts/update.py`。更新收尾时，只有核实运行中的是同一安装按需启动的旧版服务、且没有会话在工作，才会换版并在原地址核对实际运行版本。会话忙时继续使用原服务，能核实时输出仍在运行的版本。等工作结束，重开 Claude Code 会话可再次尝试符合条件的换版，也可运行 `aiteam service restart`。收尾检查对已停止、已暂停、另行托管或来自其他安装的服务不做启停。旧数据目录的搬迁另有独立检查，见下文。
- **插件安装**。按方式 A 刷新 marketplace 并更新插件。首次重启 Claude Code 会更新 Python 包，再按提示重启以加载更新后的 hook 和 MCP。空闲时，stdio MCP 启动可替换符合条件的同源旧服务。
- **桌面安装**。桌面版首次成为所选数据库的启动来源时，默认登录后保持 API 运行，保留已保存的选择。安装或更新桌面版时，已有的其他安装可以继续作为启动来源。可通过桌面版的切换操作更换来源。参见[桌面安装与更新](desktop/install.zh-CN.md#使用与排错)。
- **旧启动入口**。如果提示发现早于共享服务机制的安装，按提示命令更新，或在确认不用后移除那份安装。另一份 Python 解释器下的旧安装仍可能按旧规则启动服务。
- **macOS 同步中心**。如果更新器提示已加载的 center LaunchAgent 仍在使用旧命令，在同步中心运行 `python3 scripts/install_center_launchd.py --apply` 显式迁移。常规更新不会改写 LaunchAgent 配置。

源码更新后，即使 API 已换版，也要重启 Claude Code，让新会话加载已安装的 hook 与 MCP 配置。用 `aiteam service status` 核对地址、运行版本、启动来源和接口兼容性。本机 API 持续无应答时，从终端执行 `aiteam service restart`。已暂停的按需服务用 `aiteam service start` 恢复，已停止的托管服务交给原管理器恢复。

### 验证安装

用 `aiteam service status` 查看 API 实际地址。打开该地址的 Dashboard，或请求该地址下的 `/api/health` 并核对 `"status": "ok"`。

只移除 Codex 这一端时，先预览再执行：

```bash
python3 scripts/codex_adapter.py uninstall
python3 scripts/codex_adapter.py uninstall --apply
```

这只删除受管 Codex 适配器文件和注册，并恢复仍匹配安装值的 MCP 字段；保留用户修改和无关集成。共享 API、数据库、会话历史、凭据及 Claude 安装保持不变。

在任一宿主中，为当前项目调用 `context_resolve`、读取一条任务 memo，并在 Dashboard 查看同一项目。验证观测改动时，将真实原生工具调用及完成回执与持久活动记录对账，再核对原生成员姓名、父队和状态。运行 API、Dashboard 产物与已安装 Hook 文件分别检查。

### 数据与配置放在哪

AI Team OS 把三类目录分开：

| 内容 | 默认位置 | 覆盖方式 |
|---|---|---|
| OS 数据：数据库、API 端口文件、日志、安装登记（Claude Code 与 Codex 共用） | `~/.aiteam` | `AITEAM_DATA_DIR` |
| Claude Code 配置目录：设置、hook 副本、agents、skills、commands、会话记录 | `~/.claude` | `CLAUDE_CONFIG_DIR` |
| Codex home：配置、hooks、会话 | `~/.codex` | `CODEX_HOME` |

- Claude Code 安装器装进运行它的 shell 所用的配置目录（设了 `CLAUDE_CONFIG_DIR` 就是它）。用 `--config-dir PATH` 指定别的目录；有多套配置目录时，每套各跑一次。macOS 与 Linux 上，hook 命令写成 `${CLAUDE_CONFIG_DIR:-$HOME/.claude}/hooks/ai-team-os/...`，配置目录被整体搬走、再用变量指过去，跑的仍是它自己的副本。
- 一个 API 服务所有配置目录的会话，每个会话的会话记录与登记都到该会话自己的配置目录里读。
- Codex 适配器遵从 `CODEX_HOME`。两个宿主只在数据目录这一处相交。
- 运行期 OS 只查找数据目录，从不创建、也不搬动。找不到时，会话开始会说明查过哪些位置，而不是在空库上启动。

**老用户。** 早期版本的数据在 `~/.claude/data/ai-team-os`，留在原处也照常可用。由你触发的更新（`python3 install.py --update`、`python3 scripts/update.py` 或 `python3 scripts/codex_adapter.py update`）会在安全检查全部通过后把它搬到 `~/.aiteam`：先停 API，确认没有别的进程开着数据库，做 WAL 检查点，再搬目录（同一磁盘原子改名，跨磁盘复制并校验），旧位置留一个链接；重启后的 API 报出的任务数必须与搬之前一致，否则自动搬回。任何一项检查不过就不搬，数据留在原处，并有提示说明原因。加 `--no-migrate-data` 可跳过这一步。插件安装在会话开始时从不搬数据，提示会在你要求时代为迁移（对 Claude 说「迁移 OS 数据」，或运行 `python3 -m aiteam.data_dir_migration --apply`）。`python3 scripts/migrate_data_dir.py` 预演同样的检查，`--apply` 迁移，`--rollback` 搬回。

`aiteam paths`（等价 `python3 -m aiteam.paths`）以 JSON 打印当前 shell 解析到的位置：

```bash
aiteam paths            # 数据目录及其模式、Claude 配置目录、主链归属、安装登记、Codex home
aiteam paths --api      # 同时询问正在运行的 API 用的是哪个数据目录
aiteam paths --locate   # 同时去别处找遗留的数据库，例如被搬走的配置目录里
```

### 对第一个会话说的第一句话

配置好所选宿主后，将共享记录纳入工作方式：

> 「在 AI Team OS 中解析当前项目，读取任务墙和相关 memo，并在那里记录进展与决策。使用你自己的原生 Agent 工具完成已获授权的工作。」

Claude Code 已安装的 `/os-help` 命令可介绍它的工作流。Codex 使用原生工具发现或另行配置的 OS 帮助技能；Claude slash command 不会自动变成 Codex 命令。

### 工具加载配置（可选）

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

### 移除一个宿主的集成

```bash
# Claude Code plugin:
claude plugin uninstall ai-team-os

# 插件卸载会留下全局 hook 主链；先预览这些残留：
python3 "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/hooks/ai-team-os/uninstall_main_chain.py"
# 核对将删除的条目/文件后，使用预览给出的 token 与你的确认原话：
python3 "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/hooks/ai-team-os/uninstall_main_chain.py" --apply "<token>" --user-quote "<你的确认原话>"
# 若只是停用插件，也可重新启用；脚本拒绝清理源码安装拥有的主链。

# Preview the Claude Code source uninstaller before deciding what to remove:
python scripts/uninstall.py --dry-run
python scripts/uninstall.py   # 保留数据目录（aiteam paths 可查）；加 --purge-data 才删除，删前会列出并要求确认
```

Codex 只移除自身的 MCP/Hook 注册和独立复制的适配器文件。删除共享 OS 数据或给源码卸载器加 --purge-data 前，先检查计划、备份记录，并确认其他宿主已不再使用后端。移除一端集成，不等于获准删除共享数据库。

### 启动 Dashboard（可选）

```bash
cd dashboard
npm install
npm run dev
# 访问 http://localhost:5174
```

---

## Dashboard 截图

以下截图是 Dashboard 运行在演示种子库（`scripts/demo_seed.py`）上的样子：一个虚构的产品团队，同时使用 Claude Code 和 Codex 会话。名称、数字和时间都是样例数据，不是真实项目的实测。侧栏常驻总览、任务、项目、报告、用量，其余页面都收在「更多」里。说明文字介绍每个视图展示的内容。

### 总览
总览从正在忙的地方看起。左侧项目栏先列有会话在跑的项目，各带一条任务进度条，没在跑的项目折叠收起。右侧是选中项目的面板：近 7 天做完、正在做、暂缓和待办的任务数；正在跑的每个会话，带宿主、帮手和已运行时长；暂缓的任务和接下来要做的事；再往下是最近动静、最近报告和最近的工作流运行。顶部横幅列出当前等你处理的事。
![总览](docs/screenshots/dashboard-home.png)

### 任务看板
任务墙开头是一份摘要，`task_list_project` 返回的开头也是它：近 7 天做完、正在做、暂缓和待办的任务数；未关、停滞、暂缓最久、久未碰的待办与近 7 天新建的计数；再是最近动静、暂缓与停滞的任务、接下来要做的事。会话简报只带其中的计数。下方按短期、中期、长期三栏排列，进行中按最近动静排序，待办按分数排序。
![任务看板](docs/screenshots/task-board.png)

### 统一检索
顶栏搜索框在本地检索任务、memo、报告和 workflow ID，不调用模型。
![统一检索](docs/screenshots/unified-search.png)

### 待处理
等你处理的事集中在一页，分三个数：要你动手的提示、agent 提给你的决策、等你决定的任务。点哪个数就列哪一类。图中列的是决策，每条附可选方案、建议、标签和紧急程度；填写答复即可决策，也可以驳回。总数同步到侧栏角标和顶部横幅。
![待处理](docs/screenshots/pending-decisions.png)

### 项目详情 — 正在工作的会话
项目页开头是与总览相同的任务进度条，附当前团队、历史团队与已记录会话数，下面分团队与会话、用量、Ecosystem 设置三个标签页。正在工作的会话排在最前：每张 Claude Code Leader 卡片列出会话标题、模型、当前任务、会话 ID 和上下文水位。再往下是 Codex Leader 及其成员、各团队、工作流运行和项目的 Git worktree。
![项目详情](docs/screenshots/project-detail.png)

### Agent 看板
有新鲜工作证据的成员，按派出他们的 Leader 或 workflow 分组。顺序在刷新之间保持不动：团队按组建先后，组内 Leader 在前，其余按派出先后。每张卡片写明成员被派去做什么、最近一步（例如正在读的文件）和距今多久，以及角色和上下文水位。Codex 成员保留原生昵称；等待中和更早的成员折叠在底部。
![Agent 看板](docs/screenshots/agent-lanes.png)

### 工作流观测
每次 Claude Code Workflow 运行都会自动留档：正在跑的在上，下面是最近的运行，各带相位、实际与计划 agent 数、Token、工具调用和耗时。列表可按项目或状态筛选。
![工作流观测](docs/screenshots/workflows.png)

### 工作流详情 — 相位泳道与逐 Agent 遥测
一次 Claude Code Workflow 运行：各相位的 agent 排在同一条时间轴上，失败的契约检查标红；下方表格列出每个 agent 的 Token、工具调用、耗时和状态。
![工作流详情](docs/screenshots/workflow-detail.png)

### 用量概览
用量页打开就是 Claude Code 与 Codex 合在一起的概览：近 30 天的 API 等值金额、消息数、输出 Token、活跃天数与连续使用天数；各项目用量；一整年的活动热力图；再往下是近 7 天和最近 24 小时按模型的用量。可以按项目或宿主筛选，也可以把数字切到 Token 或消息。金额按 API 公开价折算，不是实际账单。
![用量概览](docs/screenshots/usage-overview.png)

### 套餐用量（Codex）
用量页的「套餐（Codex）」标签：5 小时窗口和周窗口的预计套餐可用量（按 API 等值美元计）与原生已使用百分比并列，下方是关闭页面也照常采样的账号监控。这些是按标准 API 费率算出的本机样本估算，不是实际扣费或余额。
![套餐用量](docs/screenshots/plan-usage.png)

### 生态研究平台
纳管的开源仓库：顶部是各研究阶段的仓数与热门主题，下面每个仓库附星标、主语言和主题标签，点开即可进入逐仓研究与集成。
![生态研究平台](docs/screenshots/ecosystem-list.png)

---

## 通知与继续工作

这些是不同的操作，不是一套通用后台调度器：

- **点名唤醒**：对端在信道里点名本机会话时，空闲会话会自己起一轮去读。默认开启，可在设置页按宿主关闭。
- **开口时提示**：已安装未读 Hook 可在宿主开始下一次用户触发的回合时显示消息。

通知、授权与执行分别判断。存在待办或收到新消息，不等于获准启动无关工作。

---

## 生态集成配方

AI Team OS 可围绕其他 MCP server 协调记录与交接，不必重新实现它们的能力。配方描述的集成需要在实际执行工作的宿主中配置并授权：

| 配方 | 集成对象 | 能力 |
|------|---------|------|
| **GitHub** | `@modelcontextprotocol/github` | 自动创建 PR、Issue 跟踪、代码审查协调 |
| **Slack** | `@anthropics/slack-mcp` | 团队通知、决策升级、状态广播 |
| **Linear** | `linear-mcp-server` | 任务同步、Sprint 跟踪、Bug 分流自动化 |
| **全栈团队** | GitHub + Slack + Linear | 完整开发工作流，跨工具编排 |

使用 `find_skill(level=2, category="integration")` 发现配方，或查看完整指南：[docs/ecosystem-recipes.md](docs/ecosystem-recipes.md)

---

## 共享 OS，原生宿主

- **共享项目服务**：同一套 MCP 工具、API、数据库与 Dashboard 保存任务、记忆、报告、消息和观测。
- **独立适配器**：Claude Code 与 Codex 各自保留脚本、注册、授信和原生派工控制。
- **先证据后推断**：用原生元数据绑定观测身份与工具调用，保留未知，不靠姓名或时间戳猜测。
- **项目范围视图**：任务、事件和 Analytics 查询使用已记录项目归属，多支团队可共同贡献而不相互覆盖汇总值。
- **宿主专属上下文投递**：Claude Code 的 bootstrap 和模板 Hook 属于其自身集成。Codex 可读取共享上下文，不继承 Claude 配置。

---

## 常见问题

### 必须同时使用 Claude Code 和 Codex 吗？

不必。任一端都可使用共享 OS 服务。接入两端可做跨宿主交接，不要求合并配置或凭据。

### 为什么模型、时长或用量显示未知？

OS 只展示能归属的证据。原生元数据缺失时保持未知，工具时长需要可信时刻，完整 Codex token/费用归因尚未完成。历史调用没有可靠 ID 时，不靠猜测标记完成。

### 为什么文件已更新，Dashboard 仍可能显示旧行为？

文件更新后，旧 API 进程可能仍在服务。用 `aiteam service status` 核对运行版本，重启宿主加载已安装的 hook 与 MCP，再到 Dashboard 核对一条真实事件。详见[共享 API 与更新](#共享-api-与更新)。

### 终端启动时会提醒 OS 有新版吗？

安装更新后的 API 和 SessionStart Hook 后，Codex 与 Claude Code 可在发现公开正式新版时，向用户显示简短更新命令，并向 AI 提供独立的发布详情。Dashboard 手选语言保存在 API 侧且优先；选择跟随时，Claude Code 读取自身语言设置，Codex 使用系统语言，其他语言回落英文。同一会话在恢复或 compact 后不重复提醒。版本检查缓存六小时，网络失败不阻断启动。提醒不执行 Git、安装依赖或重启服务；命令按安装方式区分，发布链接与完整步骤进入 AI 上下文。旧安装须先更新到具备此功能的 Hook，单独重载 MCP 不会安装这些文件。Claude Code CLI 可见性已有独立实测；Codex CLI 与桌面显示仍须原生界面验收。

---

## MCP 工具一览

<details>
<summary>展开查看工具全景（127 个 MCP 工具，分布在 20 个模块）</summary>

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

字段清空、冲突处理、等待和完成规则见[日常 MCP 入参指南](docs/task-wall-mcp-guide.md)
与[任务生命周期及用量证据契约](docs/task-usage-implementation-design.md)。

### 外部 Codex 用量

| 工具 | 说明 |
|------|------|
| `usage_reconciliation` | 对比已保存 journal、agent 登记及外部执行证据，给出范围、缺口与截断情况，不调用模型 |

使用 `aiteam codex-exec run --caller-harness claude-code -- --ephemeral "任务"`
为外部 Codex 执行保留最小用量回执。显式传入 `--project-id` 和 `--task-id` 可关联项目与任务。
命令的 stdout 透传原生 JSONL，API 不可用时先保留私有本地账据，之后可重放。
原来的直接 `codex exec` 调用不会被自动拦截；未验证账号、模型及服务档位的回执独立展示，
不混入套餐估值。详见[外部执行使用说明](src/aiteam/data/USAGE.external-exec.md)。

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

### 知识层（v1.8.0）

| 工具 | 说明 |
|------|------|
| `unified_search` | 跨 memo / 报告 / 任务的三臂 RRF 检索 — BM25 全文 + 知识图谱扩散 + 精确 ID 匹配 |
| `link_query` | 按节点查询跨域引用图谱（谁引用了它 / 它引用了谁） |
| `link_trace` | 从任意 OS ID（wf_id / commit / 任务 uuid）追踪引用链，附证据片段 |

### Claude Code 模型治理（v1.8.1）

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

</details>

---

## Agent 模板库

`plugin/agents/` 随包提供 8 个 Agent 模板。其中四份按工作形态划分，不按岗位：派工书写任务与重点（安全、性能、某类输入），模板写每次都适用的规则。每份的 description 写明派工书要给什么、什么情况改用谁。

| 模板 | 负责 | 派工书写 | 改用 |
|------|------|---------|------|
| `builder` | 在派工方指定的工作树里实现改动或修复缺陷，自测到可交审，改到的代码顺手整理 | 做什么、先查实什么、写集、点名要加的验证；可选「只做最小修复」或「这片代码的设计由你定」 | 只查不改：`reviewer` |
| `reviewer` | 对指定提交、分支或范围做对抗审查：在隔离探针里复现，正确性与代码健康并列审，给出能否合入的结论 | 审查对象（提交，或作者工作树里未提交的改动，加上底座）、依据、作者自述与重点、要不要跑全量 | 要改代码：`builder` |
| `researcher` | 只读取证：代码、数据、运行现场或外部资料，每条结论带来源，全文落报告库 | 要回答的问题、范围与已排除的方向、报告用途 | 只找代码位置：内置 Explore；出方案：`architect` |
| `architect` | 可供拍板的设计文档：现状、选项与取舍、推荐、迁移与验收、待拍板清单 | 要解决的问题与用户原话、约束与既有决定、输入材料、文档落点 | 实现：`builder` |
| `support-meeting-facilitator` | 主持一场多 Agent 会议，把结论上墙 | 议题与参会者 | |
| `debate-advocate` / `debate-critic` | 结构化辩论的正反方；反方也可单独派作方案的对抗审查视角 | 待辩论的方案 | |
| `team-member` | 执行单个任务的通用成员，收到会议邀请时按 `meeting-participate` 技能参会 | 任务 | |

### 项目槽位

`builder`、`reviewer`、`researcher`、`architect` 由 `plugin/agent-templates/` 下的模板源合成。模板源标出槽位：每个项目都有、但写法各不相同的那几段，比如工作树怎么建、用什么命令验证、提不提交、报告交到哪。项目只写这几段，放在 `.claude/agent-slots/<name>.md`：

```markdown
---
template: builder
---

## commit
- 不提交，改动留在工作树里，由派工方合入。

## verify
- 跑改动所在包的 `make test`，交卷前跑 `make lint`。
```

在项目根运行 `aiteam agents compose`，生成 `.claude/agents/<name>.md`：分发版的固定正文，槽位换成项目的内容，名字不变，于是在这个项目里顶替分发版。合成版与填充文件一起入库，新建的工作树也能拿到。`aiteam agents compose --check` 只比对不写，有差异返回非零，可以接进项目自己的提交前检查；OS 更新后重新运行 compose 拿到新的模板正文。compose 只在你运行时写，只覆盖自己生成的文件，遇到不认识或空的槽位、槽位里有三级及以下标题、目标位置是手写文件时报错，不猜。

Claude Code 可将分发版安装为原生 Agent 定义，包括 Claude Code 配置目录 `agents/` 中的全局副本。安装、更新、卸载只替换或删除字节等于 OS 发布过的某个版本的副本（模板账本 `plugin/config/agent-template-ledger.json`）；你改过的模板、你自己写的同名文件一律保留，并在输出里点名；`/os-doctor` 报告哪些副本是最新、落后、你自己的或退役残留。Codex 适配器把同样四份按工作形态的模板装成 Codex 角色（`<codex-home>/agents/<name>.toml`，由同一份模板源生成），记入安装回执，你改过或自己写的同名角色保留不动；模型与权限仍由 Codex 自己管，CC 模板的 frontmatter 不是 Codex 的格式。

---

## 路线图

### 已发布与历史里程碑

- [x] 核心任务墙 + Watchdog + 回顾（loop 状态机已于 v1.10.x 退役，评分与任务墙保留在 `loop/task_wall_engine.py`）
- [x] 失败分析工具，2026-09 冻结：仍可调用，不再开发
- [x] 决策驾驶舱（事件流 + 时间线 + 意图透视）
- [x] 事件驱动任务墙 2.0（实时推送 + 智能匹配）
- [x] 团队活记忆（知识查询 + 经验共享）
- [x] What-If 分析器（多方案对比推荐）
- [x] 8 种结构化会议模板，支持关键词自动匹配
- [x] Agent 模板库与推荐引擎；2026-11 按工作形态改版为 8 个 Agent 模板，带项目槽位
- [x] 四层防线规则体系（37 条规则）+ 行为强制
- [x] Dashboard 指挥中心（React 19）— 24 个页面，含 `/workflows` 泳道、Workflow 详情、Ecosystem 套件、`/usage/overview` 各项目用量与走势（含 API 等值金额）、`/usage/accounts` 套餐可用量与模型治理 Settings
- [x] 127 个 MCP 工具，分布在 20 个模块中
- [x] CC Workflow 观测层（自动追踪 + /workflows Dashboard + workflow_list / workflow_get / workflow_reconcile）
- [x] 知识层——零 LLM 引用图谱 + 三臂 RRF 统一检索（v1.8.0）
- [x] Claude Code 模型治理：基于 transcript 的发现与启动默认值（v1.8.1）
- [x] 红线不变量机检 + 一键预检（`scripts/preflight.sh`）
- [x] AWARE 循环记忆系统
- [x] find_skill 三层渐进发现
- [x] task_update API，支持程序化任务管理
- [x] 工作流管道编排（7 种模板 + 自动阶段推进）——已于 v1.10.x 整域删除，由 CC Workflow 观测层接替（`pipeline_stage_history` 存量数据只读可查）
- [x] 在 CI 中维护自动化单测和前端回归套件
- [x] Prompt Registry（版本追踪已于 v1.10.3 退役——全仓无人调 `/track`，版本列对每一行都渲染 "-"；效果统计保留，数据来自真实 agent 活动）
- [x] BM25 接入检索主链路（纯 Python Okapi BM25，中文 bigram，近期窗口粗召回 + 重排）
- [x] 事件日志增强（entity_id / entity_type / state_snapshot 字段）
- [x] CC Plugin Marketplace 正式提交
- [x] 文件锁/工作区隔离（acquire/release/check/list + TTL=300s）——v1.10.3 退役；实测锁文件在真实运行中恒为空，改由 hook 侧编辑冲突告警承担
- [x] Channel 通讯系统（team:/project:/global + @mention）
- [x] 执行模式记忆（成功/失败记录 + BM25 检索）——v1.10.3 退役；存储恒空，注入段永远是空段
- [x] Guardrails L1（7 种危险模式 + PII 警告）
- [x] Alembic 数据库迁移系统
- [x] 辩论模式（4 轮结构化辩论 + 代码审查）
- [x] Agent 信任评分系统（任务成功/失败自动调整）——评分链已于 v1.10.3 退役（从无调用方）；`trust_score` 列保留，`auto_assign` 仍按它加权
- [x] 工具分层草案（informational CORE/ADVANCED 清单——为上下文预算优化预留）
- [x] Agent Watchdog 巡检（BUSY 超时 / 卡死任务检测；文件心跳已于 v1.10.x 退役——CC 子 agent 是一次性进程，从不轮询）
- [x] SRE 错误预算模型（GREEN/YELLOW/ORANGE/RED 四级响应）——v1.10.3 退役；数据目录终其一生没有过一个文件
- [x] 完成验证协议（防幻觉完成检查）
- [x] 生态集成配方（GitHub/Slack/Linear/全栈团队预设）
- [x] Session bootstrap 规则压缩（23 → 5 条核心规则，上下文减少 60%）
- [x] API 原子启动锁（多 session 端口冲突防护）
- [x] 自动端口发现（API 自动寻找空闲端口，写入 `api_port.txt`）
- [x] MCP HTTP Streamable 端点（`/mcp/` 挂载到 FastAPI）
- [x] PyPI 发布——停在 1.3.4（2026-04）后弃用；wheel 不含 `plugin/` 与配置资源，请改用 plugin/源码安装
- [x] INSTALL.md CC 辅助安装指引

### 进行中 / 计划中

- [ ] Codex/Dashboard 已安装 Hook 观测链的最终验收
- [ ] 完整 Codex token 与费用归因

- [ ] 多用户隔离（Multi-tenant 支持）
- [ ] 实战验证与性能优化
- [x] Claude Code Plugin Marketplace 上架
- [ ] 完整集成测试套件
- [ ] 文档网站（Docusaurus）
- [ ] 视频教程系列

---

## 项目结构

```
ai-team-os/
├── src/aiteam/
│   ├── api/           — FastAPI REST 端点（292 条路由）
│   ├── mcp/
│   │   ├── server.py  — MCP 服务器入口
│   │   └── tools/     — 20 个工具模块（共 127 个 MCP 工具）
│   ├── loop/          — 任务墙引擎 + Watchdog + 已冻结的失败分析
│   ├── meeting/       — 会议系统
│   ├── memory/        — 团队记忆
│   ├── orchestrator/  — 团队编排器
│   ├── storage/       — 存储层（SQLite，WAL 日志）
│   ├── templates/     — Agent 模板基类
│   ├── hooks/         — CC Hook 脚本（16 个生命周期事件）
│   └── types.py       — 共享类型定义
├── plugin/
│   ├── agents/        — 8 个 Claude Code Agent 模板（.md），带槽位的几份是生成物
│   ├── agent-templates/ — 带项目槽位的模板源（aiteam agents compose）
│   ├── harness/codex/ — 独立 Codex 适配器、Hook 清单与 helper
│   └── .claude-plugin/ — Claude Code 插件清单
├── dashboard/         — React 19 前端（24 个页面）
├── scripts/           — 预检 + 红线不变量机检（含 README 数字机检）
├── docs/              — 设计文档 + 生态集成配方
├── tests/             — 单测、集成与端到端检查
├── install.py         — Claude Code 源码安装器
└── pyproject.toml
```

---

## 贡献指南

欢迎贡献！特别期待以下方向：

- **新 Agent 模板**：如果你有专业角色的提示词设计，欢迎 PR
- **会议模板扩展**：新的结构化讨论模式
- **Bug 修复**：提 Issue 或直接 PR
- **文档改善**：发现文档与代码不一致，欢迎纠正

```bash
# 安装源码开发依赖，不更改任一宿主的配置
git clone https://github.com/CronusL-1141/AI-company.git
cd AI-company
python3 -m pip install -e ".[dev]"
npm --prefix dashboard ci

# 本地预检：lint、前端回归、单测与红线机检
bash scripts/preflight.sh

# CI 还检查 TypeScript；preflight 不运行这条命令
(cd dashboard && npx --no-install tsc -b --noEmit)
```

提 PR 前运行完整 preflight，并单独执行上面的 TypeScript 检查。preflight 包含 ruff、ESLint、前端回归、单测套件和 `scripts/check_invariants.sh` 的红线机检；缺少 lint 或前端依赖时可能跳过检查，退出成功不代表每项都实际执行。须检查输出，发版验收不使用 `--fast`。

发版准备还须做直接相关的集成/端到端检查、构建 Dashboard，并完整比对 `dashboard/dist` 与 `plugin/dashboard-dist`。I3 只比较 JavaScript 文件名，不逐个比较产物字节。两份 README 和两份 CHANGELOG 同步更新，另行审查分发与防泄边界，并核验实际安装的 Hook、运行中的 API/UI。静态清单与授信锁自洽，不代表宿主已加载或执行 Hook。

---

## License

MIT License — 详见 [LICENSE](LICENSE)

---

<div align="center">

**AI Team OS**：为原生编程 Agent 提供共享上下文与可追溯工作记录。

*Built with Claude Code and Codex · Connected through MCP*

[文档](docs/) · [Issues](https://github.com/CronusL-1141/AI-company/issues) · [讨论区](https://github.com/CronusL-1141/AI-company/discussions)

</div>

<!-- README 数字由机检脚本对照代码实测校验：scripts/check_readme_numbers.sh（scripts/check_invariants.sh 的 I6 不变量）。数字漂移即 CI 变红。 -->
