# 功能

[English](features.md) · [简体中文](features.zh-CN.md)

AI Team OS 记录什么、能拿来做什么，逐项说明。

## 它是怎么工作的

**你确定范围，每个根会话有自己的 Leader。** Claude Leader 与 Codex Leader 可以共同推进同一项目，无需冒充同一进程，也无需共用宿主配置。

1. 解析当前项目，读取任务墙、相关 memo 和记忆。
2. 由会话 Leader 使用所在宿主的原生 Agent 工具协调获准工作。成员归属父队，Codex 原生 nickname 与角色、任务名分开保留。
3. 通过共享 MCP 工具记录进展、决策和报告。其他会话从相同项目记录和信道接续工作。
4. 在 Dashboard 对照已记录工作与当前活动。本版观测更新明确标注宿主，当前区域只展示新鲜工作证据，等待或历史记录折叠而不删除。

Claude Code 已安装的 Hook 可自动提供启动简报和方向层上下文。Codex 通过 MCP 读取同一份记录，由自己的适配器处理已支持的观测。OS 不替代任一宿主的调度、权限或 Agent 生命周期。

## 会话与交接

共享项目记录和信道连接不同会话，执行仍留在各自的原生宿主中：

- **每个根会话一位 Leader**：当前实现将已登记会话与 Claude 文件观测合并，明确标为 `Claude Leader` 或 `Codex Leader`。Codex 原生子线程进入父队，不另立 Leader。
- **当前工作与历史**：新鲜 `busy` 证据驱动当前名单；等待、关闭和陈旧记录作为历史保留。来源或模型未观测到时保持未知。
- **项目与 Worktree 可见性**：交接或续接前查看当前任务、已观测上下文以及未提交的工作。
- **跨宿主消息**：用 `channel_send` 和 `channel_read` 收发消息。
- **按需拉起会话**。在已登记项目内运行 `aiteam launch codex --prompt "请概括这个项目"`，或从项目页、任务详情打开新会话。macOS 优先用 Orca，其次用系统终端。Linux 返回一行手动启动命令。设置页可查看首句、发起来源、开窗和报到状态。
- **Claude Code 扩展**：已安装 CC Hook 在压缩后重新注入会话简报，并支持会话注册表观测与后台任务可见性。这些注入路径不是 Codex 功能。

## 可接续的工作

任务墙为正在运行的 Leader 提供可持久保存的计划：

- 找到下一项已获授权的工作，派原生 Agent 前先记录归属。
- 通过任务 memo 和简报保留阻塞与审批请求。
- 交接进展和证据，让其他会话不必猜测就能继续。
- 把研究发现和评审结论转为明确的后续任务。

是否继续执行，取决于宿主会话及你启用的自动化。记录持久化不等于模型始终运行。

## 消息与通知

这些是不同的操作，不是一套通用后台调度器：

- **点名唤醒**：对端在信道里点名本机会话时，空闲会话会自己起一轮去读。默认开启，可在设置页按宿主关闭。
- **开口时提示**：已安装未读 Hook 可在宿主开始下一次用户触发的回合时显示消息。

通知、授权与执行分别判断。存在待办或收到新消息，不等于获准启动无关工作。

## 记忆

让团队偏好和任务证据跨会话可用，不依赖某一次聊天还剩多少上下文。

- **方向层**（用户偏好 / 纠正 / 设计意图，kind 四类）：按桶限制字符配额（global 1200 + 每 project 1500 + user 300 = 3000 字，单条 ≤400 字），支持 `supersedes` 置换与可审计的失效，不直接删除。写入侧扫描不可见字符、指令覆盖句式和凭据形态。Claude Code 的 SessionStart 与 SubagentStart Hook 注入这些上下文；Codex 通过已配置的工具读取共享记录。
- **情景层**（`task_memos` 台账）：任务级执行备忘独立成表（行级 ID / 失效轴 / 质量分 / scope_path），纯 Python **BM25 中文检索**按需召回。
- **按需整理**（`memory_reconcile`）：零 LLM 粗筛配对候选，Agent 确认后合并 / 失效 / 打分 / 蒸馏提升——"Agent 算、工具存"，不引入任何后台常驻进程。

落点：MCP `memory_add` / `memory_list` / `memory_invalidate` / `memory_search` / `memory_reconcile_candidates` / `memory_reconcile_apply`。

## 检索与引用图谱

OS 记录的一切——任务 memo、报告、任务——都成为可召回的知识：

- **引用图谱（P1a）**：零 LLM 正则抽取器从 memo 和报告中挖出 OS 原生 ID 引用（wf_id / commit / 任务 uuid / `[[记忆]]`），落入 append-only 的 `knowledge_links` 表——图谱是派生视图，随时可从源文本重建
- **统一检索（P1b）**：`/api/search` 三臂 RRF 融合——BM25 全文（中文 bigram 原生）、知识图谱扩散（查一个 ID 连带拉出所有关联物）、精确 ID 前缀/标题匹配
- **Dashboard 顶栏全局搜索框**，配套 MCP 工具 `unified_search` / `link_query` / `link_trace`——用自然语言（"归属铁律怎么修的"）、`wf_` id 或 commit hash 召回过往工作

> **为什么采用零 LLM 检索？** ID 抽取和检索在本地运行，不调用模型，图谱可从源文本重建。把检索结果交给 Agent 阅读，仍会消耗所在宿主的正常上下文预算。

## 任务墙、报告与会议

治理台账与全景可视化，一切有迹可循：

- **任务墙**：待办 / 进行中 / 已完成实时看板，事件驱动 + 智能匹配 Agent + 卡死检测
- **8 种结构化会议模板**（关键词自动匹配，基于六顶思考帽 / DACI / Design Sprint 方法论）——每次会议必须产出可执行结论，"讨论了但没决定"不是有效结果
- **共享 React 19 Dashboard**：项目任务墙、报告、Agent 活动与「活动」页（上方是近一天的图表，下方是事件流水），同 Claude 专属的 Workflow 和模型治理视图并列呈现。

## 团队、模板与辩论

协调原生 Agent 与并行 Leader，同时保留各自身份：

- **8 个 Agent 模板**，按工作形态划分：builder、reviewer、researcher、architect，加上会议主持、两个辩论角色和通用团队成员。项目在模板的槽位里填自己的规则，`aiteam agents compose` 合成项目级版本。Claude Code 将其安装为原生模板；Codex 适配器把 builder、reviewer、researcher、architect 装成 Codex 角色。
- **部门分组管理**——工程部/测试部/研究部，支持跨部门协作
- **Channel 通讯系统**：`team:` / `project:` / `global` 三种频道 + `@mention` 支持
- **跨宿主消息**为每个会话提供一个当前名字和一个项目收件箱。Claude Code 与 Codex CLI/Desktop 均有开口时未读提示的实测记录。Codex 通过结构化 `additionalContext` 提供提示。
- **辩论模式**：4 轮结构化辩论（Advocate→Critic→Response→Judge）+ `debate_start` / `debate_code_review`

## Claude Code Workflow 运行

OS 不拦截 CC 内置的 **ultracode/Workflow**，而是做它的持久化治理层。每次 Workflow 运行都被自动追踪进 OS，无需手动建队：

- **自动追踪**：hook 在运行启动时把每次 Workflow 落成一个 OS "团队"（`workflow-<wf_id>`）
- **Dashboard `/workflows`**：运行卡片实时流 + 相位泳道时间线 + 逐 agent 遥测 —— tokens / 时长 / 状态 / 工具调用数，running 期经 journal 增量 tail 实时推进
- **实测标定的卡死检测**：stall 阈值基于 3,378 个真实 agent 间隔实测标定（p99 = 77.6s，健康 agent 最长静默 173.8s），取最坏健康值的 5.2 倍——宁可迟判，绝不误报
- **项目详情集成**：workflow 团队行内展示 run 摘要（状态 / agent 数 / 耗时 / 完成时刻）+「查看泳道」直达；成员显示语义阶段标签（如 `audit:数据源A`）而非编号
- **Claude Leader 文件观测**：后端可从 Claude 本地记录中读取会话、模型和活跃信息，补充已登记 Leader。Codex 身份使用独立的原生元数据路径。
- **MCP 工具**：`workflow_list`（浏览运行）、`workflow_get`（完整归档 + 逐 agent 明细）、`workflow_reconcile`（OS 离线后从落盘快照对账修复）
- **摄取自愈**：hook 回执锚点 + 落盘快照对账 + reaper 保底三重机制自动弥合离线缺口，落盘的已完成运行会被幂等摄取；跨项目归属按落盘路径 slug 匹配注册项目

## 生态研究

项目隔离的**知识库**，研究产物随时间累加。每个仓走过 4 阶段（v1.5.0 起的渐进式漏斗），token 高效触发 + append-only 历史：

- **Stage 0 — 入档即浅扫**：新入档仓自动派 `researcher` 出 200-400 字总结（核心功能 / 定位 / 优势）。8 类失败处理 + **自学习挂载点**（同类失败 ≥ 3 仓经 `self_learning_pending` 暴露；队列留出 recorder/searcher 注入位，可接自己的经验库）
- **Stage 1 — 按需架构分析**：用户挑研究方向（"memory_system"）→ 批量派 `researcher` 读架构关键文件
- **Stage 2 — 多角度辩论**：触发现有 `debate_start`（**不内建辩论引擎，复用会议系统**）
- **Stage 3 — 参考 / 集成标记**：`mark_as_reference` 加 tag 便于未来快速召回；`start_integration` 触发现有 `task_create` 启动实际集成任务
- **活跃/全量双视图**：数据**永不删除**。stars 跌出阈值的仓保留（仅 `is_active=False`）；涨回自动激活 + 重新入队 Stage 0
- **Dashboard `/ecosystem`**：列表带 stage 徽章 + 研究历程 timeline + 项目筛选下拉 + 候选筛选页 (`/ecosystem/research`) + 项目设置 tab —— OS 内最大的单一工具族

## 观测怎么记

OS 将已记录事实与推断、缺失信息分开：

- **宿主原生身份**：Claude 文件观测与 Codex 精确原生会话元数据各自独立。Codex 的 nickname 和父链确定成员身份，不靠角色文本或 ID 外观推断。
- **新鲜度与归属**：当前实现结合已持久化的项目/会话关系及近期活动，将当前工作与历史行分开；「活动」页的项目筛选遵循已记录归属。
- **可靠工具记录**：稳定 Codex 调用 ID 跨重投与 API 重启关联开始、完成。后续 Hook 可在有界限制内补投完成元数据；缺少可信起止证据时，时长保持未知。
- **Workflow 遥测**：Claude Workflow 视图对账落盘 journal 与持久观测，并使用精确项目路径归属。

## Claude Code 启动模型

查看 Claude Code transcript 中观测到的模型，并选择 Claude Code 的启动默认值。这里的设置不控制 Codex 选模。

- **基于 transcript 的发现**：本地 CC 记录提供已观测模型名，包括第三方网关名称，缓存 60 秒。这是观测历史，不是账户当前可用性的实时测试。
- **一键设置全局默认启动模型**：写入 Claude Code 配置目录里的 `settings.json`（见[数据与配置放在哪](installation.zh-CN.md#数据与配置放在哪)），三层写保护——只动 `model` 键、保留 `.bak-aiteam` 备份、原子写入、损坏文件拒写
- **零强制**：只做软提示、绝不拦截，CC Workflow 运行完全豁免

落点：REST `/api/models/{available,default}` · MCP `model_config_get` / `model_config_set` · Dashboard Settings 的模型治理卡。

## 安全与本地 API

OS 检查补充宿主的原生审批与隔离控制。须安装并审阅对应宿主的 Hook，不假定一端的规则会保护另一端：

- **Guardrails L1**：7 种危险模式检测 + PII 警告 + `InputGuardrailMiddleware`
- **本地 API 边界**：REST API 没有账号体系，所以只监听 `127.0.0.1`，`aiteam up` 也一样。它只应答指向本机的 Host（`localhost` 与回环地址），挡住 DNS 重绑定。浏览器标为 `Sec-Fetch-Site: cross-site` 的请求不分方法一律拒绝，别的网站也就触发不了会写数据的读接口；不发这个头的旧浏览器，写请求与 WebSocket 握手的 `Origin` 若既不是 API 自己提供的 Dashboard、也不是本机回环上的开发服务器，同样拒绝。Hook、MCP 与脚本两个头都不带，不受影响。要给别的机器用，运行 `aiteam up --host 0.0.0.0`；其他地址一律拒绝，`::` 也是（它只监听 IPv6），因为本机的 hook 与 MCP 固定经 `127.0.0.1` 连 API。启动时会提示：能连到本机的人都能读写；另外接受的 Host 用 `--allow-host <名字>` 或 `AITEAM_ALLOWED_HOSTS` 逐个写明
- **拦下的命令**：在 Claude Code 与 Codex 0.166.0 及以上里，OS 拦下三类命令：删除有未保存工作的 worktree 或分支、`git add` 机密文件、往别的会话占着的分支提交。事先判不出的也拦：同一行里先 `git checkout` 或 `git switch` 再提交，或删 worktree、删分支、提交的目标要到运行时才知道。两个宿主互相看得见对方占的分支。本机服务不在时什么都不拦
- **Claude Code 派工提醒**：CC 专属 Hook 在派出带名字或团队的 Agent 时核对任务墙，在每个会话首次调用 Workflow 时提醒总任务上墙、运行产出回写 OS；不校验 model 等派工字段
- **删除根目录或家目录**：交给 Claude Code 原生的危险删除保护
- **四层防线规则体系**：37 条规则，覆盖工作流、委派、会话和安全层
- **并发编辑告警**：hook 直接按最近编辑事件判定，两个 agent 前后脚碰同一文件即提醒
- **Agent Watchdog**：按需 `POST /api/teams/{id}/watchdog/check` + 后台巡检——识别 BUSY 超时 agent、长期 PENDING 任务与依赖已完成却仍 BLOCKED 的任务
- **自巡检**：watchdog 租约巡检 + reaper 对账保底 + kill 前身份校验——OS 不只盯你的 agent，也盯它自己
- **完成验证协议**：`verify_completion` 检查任务状态和 memo 是否存在；产物审查与相关测试仍用于判断结果是否真正正确
- **生态集成配方**：4 个预设配方（GitHub / Slack / Linear / 全栈团队），经 `find_skill(level=2, category="integration")` 查询
- **`find_skill` 三层渐进发现**：快速推荐 → 分类浏览 → 完整详情，降低工具调用开销

## 哪些在本地运行

OS 不要求另购一套托管模型服务：

- MCP 工具、Hook、存储与 Dashboard 在本地运行。
- 图谱抽取、BM25 检索与整理候选生成不调用模型。
- Agent 推理、读取上下文和 AI 辅助研究使用所配宿主的正常订阅或 API 额度；外部集成可能另有费用。
- 完整 Codex token 与费用归因尚未提供，未知用量不是实测零值。

## 集成配方

AI Team OS 可围绕其他 MCP server 协调记录与交接，不必重新实现它们的能力。配方描述的集成需要在实际执行工作的宿主中配置并授权：

| 配方 | 集成对象 | 能力 |
|------|---------|------|
| **GitHub** | `@modelcontextprotocol/github` | 自动创建 PR、Issue 跟踪、代码审查协调 |
| **Slack** | `@anthropics/slack-mcp` | 团队通知、决策升级、状态广播 |
| **Linear** | `linear-mcp-server` | 任务同步、Sprint 跟踪、Bug 分流自动化 |
| **全栈团队** | GitHub + Slack + Linear | 完整开发工作流，跨工具编排 |

使用 `find_skill(level=2, category="integration")` 发现配方，或查看完整指南：[docs/ecosystem-recipes.md](ecosystem-recipes.md)

## 一个 OS，各自的宿主

- **共享项目服务**：同一套 MCP 工具、API、数据库与 Dashboard 保存任务、记忆、报告、消息和观测。
- **独立适配器**：Claude Code 与 Codex 各自保留脚本、注册、授信和原生派工控制。
- **先证据后推断**：用原生元数据绑定观测身份与工具调用，保留未知，不靠姓名或时间戳猜测。
- **项目范围视图**：任务、事件和 Analytics 查询使用已记录项目归属，多支团队可共同贡献而不相互覆盖汇总值。
- **宿主专属上下文投递**：Claude Code 的 bootstrap 和模板 Hook 属于其自身集成。Codex 可读取共享上下文，不继承 Claude 配置。

## 和不用它相比

有用的对比不是功能清单，而是：没有一份共享记录时，让工作跨会话延续要付出什么。下面是 Claude Code 与 Codex 用户实际在用的替代做法：

| 替代做法 | 你要付出的 | 仍然缺的 |
|----------|------------|----------|
| **每次新会话重讲一遍上下文** | 每个会话开头的时间，以及忘了讲的部分 | 谁负责哪个任务、什么已经跑过、定了什么以及为什么 |
| **手写笔记**（`CLAUDE.md`、`AGENTS.md`、交接文件） | 要有人写、有人更新，并行的会话会改同一个文件 | 任务状态与负责人、逐任务的进展、实际跑过什么的记录 |
| **问题跟踪工具**（GitHub Issues、Linear） | 在跟踪工具和会话之间来回复制，或为每个宿主接一套集成 | 会话活动、子 agent 与工作流运行、用量、会话之间的消息 |
| **独立的 Agent 框架**（CrewAI、AutoGen、LangGraph） | 把工作从 Claude Code 与 Codex 搬进你自己的程序，用你自己的 API 密钥运行 | 宿主自带的 Agent、权限、套餐与工具 |
| **托管的 AI 工程师** | 另一份订阅，工作在别人的机器上运行 | 你本机的宿主和你自己的审查流程 |

AI Team OS 的成本：一次本机安装（Python 3.11 或更新版本、SQLite），一个本机 API 进程，MCP 工具定义占用的一些上下文（可用工具分组或只读档精简），以及保持 hook 与 Codex 适配器为最新。宿主本身的使用费用照旧。OS 本身不运行 Agent，所以后来的会话能接上多少，取决于之前的会话记下了多少。

## 为什么模型、时长或用量显示未知？

OS 只展示能归属的证据。原生元数据缺失时保持未知，工具时长需要可信时刻，完整 Codex token/费用归因尚未完成。历史调用没有可靠 ID 时，不靠猜测标记完成。
