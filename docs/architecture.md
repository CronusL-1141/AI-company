# AI Team OS 架构

> CLAUDE.md 中「Storage → API → Dashboard」一行摘要的展开版。
> 本文只记录真实存在的分层与文件路径，随代码演进同步维护。

## 总览：主数据流

```
Claude Code (MCP client)       Codex (MCP client)
   │  stdio                       │
   ▼                              │  HTTP MCP（安装时登记的地址）
src/aiteam/mcp/                   │  连接助手经 runtime/ 复用或启动 API
   │  MCP Server（fastmcp，113 工具）
   │  server.py 注册 tools/ 16 个子模块
   │  _autostart.py 经 runtime/ 连接或按需启动 API
   │  HTTP                        │
   └──────────────┬───────────────┘
                  ▼
src/aiteam/api/          FastAPI 服务（app.py + routes/ 37 个路由模块）
   │  后台任务: state_reaper.py（状态回收/治理循环）、event_bus.py
   ▼
src/aiteam/storage/      存储层（StorageRepository + SQLAlchemy async + SQLite）
   │  connection.py（含手写幂等迁移）、engine_pool.py、sqlite_connection.py（取消后放锁）、models.py
   │  真相源: <数据目录>/aiteam.db（WAL）
   ▼
dashboard/               React 19 + Vite 前端（23 页面，Zustand 状态管理）
                         构建产物双副本: dashboard/dist（本地构建，gitignore）
                         与 plugin/dashboard-dist（入库分发，I3 机检约束一致性）
```

## 旁路组件

| 目录 | 职责 |
|------|------|
| `plugin/hooks/` | CC 生命周期 hook 脚本**真相源**（send_event / session_bootstrap / context_tracker 等）。`src/aiteam/hooks/` 为同名镜像副本，I1 机检强制逐字节一致；入口 `send_event.py` 的字节由 I1c 冻结；install.py 安装到 Claude Code 配置目录的 `hooks/ai-team-os/` |
| `plugin/harness/codex/` | Codex 适配层（注册面 `surface.py` + 参照清单 `hooks.json` + 授信锁 `hook-trust.lock` + 共用核心第三副本 `hooks/hook_core.py`）。**不被任何宿主自动加载**，CC 安装器也从不遍历它（I20 断言取源集合恒为 hooks/agents/skills/commands/loop.md 五项）。详见下节 |
| `src/aiteam/services/` | 生态扫描子系统（ecosystem_scanner / tagger / summarizer / deep_reviewer 等） |
| `src/aiteam/meeting/` | 会议模板系统 |
| `src/aiteam/memory/` | 记忆系统 v2 双层：情景层 task_memos（agent 工作日志，BM25 按需检索）+ 方向层 memories（偏好/纠正，双 hook 常驻注入）+ reconcile 按需整理（粗筛 reconcile.py，无向量/无常驻 LLM）；设计见 docs/memory-v2-design.md |
| `src/aiteam/loop/` | 任务墙引擎与治理件（task_wall_engine / watchdog / auto_assign / completion_verifier / failure_alchemy / replay_engine / what_if）。loop 状态机本身已于 v1.10.3 退役，目录名保留；任务墙摘要（简报、MCP、巡检与 Dashboard 共用的一份统计）设计见 docs/task-wall-digest-design.md |
| `src/aiteam/cli/` | Typer CLI（`aiteam` 入口，commands/ 子命令） |
| `src/aiteam/runtime/` | 本机 API 的共享发现、地址登记、启动来源选择及启停。stdio MCP、Codex 连接助手与 CLI 共用 |
| `src/aiteam/storage/local_service.py` | 按解析后的数据库文件持有服务锁，并在数据库旁保存运行记录。API 取锁后才打开数据库 |
| `src/aiteam/storage/lock_hold.py` | 一个事务占着数据库写锁超过 1 秒时记一行日志：占了多久、其中多少在数据库里、最慢的是哪条语句。请求日志里的「Slow」只是等锁的一方 |
| `src/aiteam/config/` | pydantic-settings 配置（settings.py） |
| `src/aiteam/integrations/` | 外部集成（notifier.py Slack webhook 等） |
| `scripts/check_invariants.sh` | 红线机检的唯一编排器。**条数与条目清单不在本表维护**——这一行此前腐烂了两个大版本（写着 11 条到 I10，实为 14 条到 I14），凡是手抄一份就必然如此。真相源是脚本里的 I 段头：`grep -cE '^# ── I[0-9]+:' scripts/check_invariants.sh`；双语 README 顶部的条数由 I6 对着同一条命令核。字母后缀的子编号（I1b 遗留副本禁令 / I1c hook 入口哈希冻结）不占号。I1–I10 每条在脚本内都带着它的事故出处，此处不复述；I11 时钟约定 / I12 用量量纲白名单 / I13 覆盖率同屏 / I14 回采红线 / I15 Codex hook 清单 schema（`check_codex_hook_surface.py`）/ I16 execpolicy 校验（`check_codex_execpolicy.py`，本期 warn 级）/ I17 hook 授信锁（`check_codex_trust_lock.py`）/ I18 AGENTS.md 恒等（`check_agents_md.py`）/ I19 Codex 夹具接 golden（`check_codex_fixtures.py`）/ I20 适配器安装隔离（`check_codex_isolation.py`） |

## harness 适配层

OS 要同时给两个 harness（CC 与 Codex）当持久化治理层，切法是**一核两适配器**：

- **核心只有一份**。`src/aiteam/` 全域与 hook 侧的载荷加工逻辑 `hook_core.py` 都是
  harness 中立的，任何一侧的需求都不许在核心里长出 `if harness == ...` 的分叉。
- **适配器各占一个目录**，互不 import：`plugin/hooks/` 是 CC 面（进程 hook 由 install.py
  的 `PROCESS_HOOKS` 与 `plugin/hooks/hooks.json` 双向对钉，I8；由 Claude Code 直接投递的那些
  登记在 `http_hooks.py` 的 `HTTP_HOOKS`，I48 核对服务端有对应路由），`plugin/harness/codex/`
  是 Codex 面（注册面由 `surface.py` 单一真相源渲染出 `hooks.json` 与 `hook-trust.lock`，
  I15/I17）。两个 harness 的事件名、工具名形态与授信模型都不同，合表只会让每一次 Codex
  改动都落到一个 CC 分发文件上。
- **CC 只有会话启动起进程**。其余 15 种事件注册成 `type: "http"`，
  Claude Code 把原始载荷直接 POST 到 `/api/hooks/cc`，响应体就是该事件的 hook 输出。
  归一、裁剪与渲染在 `api/cc_hook_adapter.py`，两件原先各起一个进程的后续（子 agent 水位、
  deep review 关联）在 `api/cc_tool_followups.py`；要落库的事件之后仍走同一个 `HookTranslator`。
  每轮的回答（用户提问、子 agent 开场说明、被拒后可否重试）由 `api/turns/` 给出，它只收显式事实、
  不认任何宿主的字段名；`api/cc_turns.py` 负责把 CC 的载荷与本机文件变成这些事实。
  - 说过的话在响应发出去之后才记账：回答没送到时，下一次提问再给一遍。
  - PreCompact 与 PostCompact 回空响应体：Claude Code 会把前者的输出并进压缩指令、把后者的
    显示在屏幕上，连 `{}` 也算。
  - 只有 hook 进程看得到的环境（界面语言、终端、上下文窗口大小）由会话启动脚本写进数据目录的
    `session-facts/`，服务端按会话读。
  这个入口出任何错都回 200 加空对象：Claude Code 会把别的状态码显示成一行报错。请求体上限
  16 MB，超限只计数不落库，由会话记录对账补齐。
  - 地址由安装器渲染进 settings.json（Claude Code 不替换 URL 里的环境变量），所以静态的
    `plugin/hooks/hooks.json` 里没有这些项：插件用户由自愈写入，两处都登记会各跑一次。
  - 每项都带一个 `command` 字段，写的是它顶替的旧命令：Claude Code 不读它，旧版安装器
    靠它认出并清掉这些项，回退时不会留下多余的注册。
  - 工具执行之前的守卫与提醒在 `services/tool_guard/` 判定，只有一份，入参是显式事实，不认任何宿主的
    字段名；`api/cc_tool_guard.py` 把 CC 的载荷变成这些事实，把结论写成回答，
    `api/codex_tool_guard.py` 对 Codex 做同一件事（0.166.0 及以上，只在拦下时回答）。判定与记录同时进行，
    超过时限由服务替它回答：明写的拆除命令拒绝，其他放行。服务连不上时不拦任何命令。
- **更新前打开的会话还走旧入口**。`send_event.py` 与 `POST /api/hooks/event` 原样保留；同一次
  事件从两个入口都到时，`api/hook_copies.py` 只让先到的那份落库。
  - v1.19.0 桌面版自己更新时，执行更新的是旧程序：它照旧把每个事件登记成一个进程，照常送达。
    新版下一次改这份接入时（`aiteam-app desktop repair`、断开重接、下次更新）换成 `http`。
    旧程序要读的名字集中在 `install.py` 的 `HOOK_SURFACE` 一段，不再支持从 v1.19.0 更新时整段删。
- **进程入口有两个，核心只有一个**。CC 入口是 `plugin/hooks/send_event.py`，它的
  字节被 `scripts/hook_entry_freeze.json` 冻结（I1c）——用户机器上那份脚本已被授信，
  悄悄改它的行为不会有任何提示。Codex 入口用自己的文件名（`surface.py` 的
  `CODEX_HOOK_SCRIPTS` 是唯一登记处），与 CC 侧零重名，I1 反过来断言这些名字不许出现在
  两个 CC hook 目录里。两个入口共享的加工逻辑住在 `hook_core.py`：仓内三处各一份，
  I1 三方逐字节对钉。刻意的重复只有一处——`send_event.py` 里载荷整形那几段与
  `hook_core.py` 同源而没有改成 import，因为 CC 入口的字节是冻结的；**这不是待清理的
  重复代码**，改任何一处都必须同步全部副本（`test_hook_core_equivalence.py` 对钉）。
- **DB 是唯一共享面**。两个 harness 的观测都汇入同一套表，harness 维度靠 `agents.harness`
  等可空列区分，未知就留空由观测回填。适配器之间不通过任何进程内接口互相看见。

机检背书：I1（三方副本 + 反向同名污染）、I1c（CC 入口冻结）、I15（Codex 清单 schema）、
I17（授信锁与清单一致）、I18（AGENTS.md ≡ CLAUDE.md + 标准头）、I20（安装隔离静态半边）。
运行时那一半的隔离断言（装两次逐字节相同、CC 配置零改动）随 Codex 安装器分支落地。

## Legacy / 已退役

- `src/aiteam/orchestrator/`：LangGraph 图执行路径，仅 CLI `aiteam task run`
  可达，依赖可选 extra `[langgraph]`。
- 自带 pipeline 已**整域删除**（2026-07 执行，决策同期）：OS 转型为 ultracode/CC
  Workflow 的**持久化观测与治理层**，Workflow 运行由 hook 自动追踪为
  `workflow-<wf_id>` 团队。删除范围含 `src/aiteam/pipeline/`、`loop/pipeline.py`、
  pipeline REST 路由、`pipeline_gate` / `autopilot_auto_stop` 两个 hook、autopilot
  skill 与 3 个 MCP 工具。**保留项**（勿清理）：`pipeline_stage_history` 表与其
  ORM（append-only 历史，只停写不 drop）、`tasks.config['pipeline']` 历史字段位、
  `task_create(task_type=...)` 参数（软退役 no-op）。

## 共享类型铁律

所有跨模块共享类型只定义/引用 `src/aiteam/types.py`（CLAUDE.md 核心约束）。

## 工具调用的记录与补账

一次工具调用是活动表（`agent_activities`）里的一行，主键由会话 id 与宿主的工具调用 id 派生（`aiteam.ids` 的
`cc_tool_activity_id` 与 `codex_tool_activity_id`，后者还含 agent 的 id），开始与结束两个事件写的是同一行。事件只发
一次，服务不在或太忙时丢掉的，由服务端从宿主自己的会话记录（transcript）补上：

- **两个宿主共用一套**：`src/aiteam/api/tool_call_reconcile.py` 决定读哪些、缺什么、按什么顺序写。每个宿主另有两个
  模块：哪些文件是它的、文件里的调用归谁（`api/cc_transcripts.py`、`api/codex_transcripts.py`），以及一行怎么读成一次
  调用（`services/transcript_tool_calls.py`、`services/codex_rollout_calls.py`）。读文件时接着上次、分批、换到子进程
  这些共同的部分在 `services/transcript_lines.py`。下面没有点名宿主的，对两边都成立。
- **什么时候读**：每轮结束与会话结束（Stop、SessionEnd）读该会话及其子 agent 的会话记录，子 agent 结束
  （SubagentStop）读它自己的那份，服务启动时读停机期间写过的全部会话记录。没有定时器。
- **从哪接着读**：本机表 `cc_transcript_positions` 记着每份文件读到哪、之前那段内容的摘要，以及那时还没有结果的
  调用各从哪一行开始。Claude Code 按路径记，Codex 按文件名记，归档换目录后不重读。位置与补的行在同一个事务里提交，
  进程随时被杀都不漏不重。只算写完整的行，事件到达时还没落盘的几行由下一次读到。
- **补什么**：库里没有的调用补一行；还停在 running、记录里已有结果的，用结果收尾，只填空着的字段；已结束的行一律
  不改。没有结果的调用保持 running。补的内容与实时记录同一套取法（`src/aiteam/services/tool_call_text.py`），归属也走同一条路；
  派工事件整个丢了的子 agent，按会话记录旁边的 `.meta.json` 补登记。
  宿主没运行就退回的调用（结果以 `<tool_use_error>` 开头）从不发事件，也按失败的调用补一行。OS 有意不记的几个工具
  （`tool_call_records.IGNORED_TOOLS`，与 hook 脚本不转发的是同一份名单，有用例钉住）不补。
- **Codex 的调用从哪几种行读**：命令、改文件、MCP 调用、看图、扩展工具读 `item_completed`，一行就有开始、结束与
  结果；派子 agent、发消息这类读 `function_call` 与它的结果行。Codex 不为失败的调用和没人等到结束的命令发完成事件，
  这些行平时停在 running，由补账收尾。改文件的补行只有文件清单，没有补丁正文，会话文件里没有原文。
- **守卫拦下的命令**：宿主不会再发事件，Codex 的会话文件里也没有它的结果，所以服务拒绝之后自己按一次失败的调用收尾
  （`api/tool_refusal.never_ran`），两个宿主相同。
- **没有 Leader 行的会话**（目录没登记成项目）：主会话自己的调用不留活动行，不记到它的子 agent 名下。
- **旁路记录**：少数工具的调用除了活动行还留别的记录：派工、唤醒与交回（`agent_dispatches`）、`cc.message_sent`、
  `cc.task_stopped`、`decision.*`、工作流运行、频道身份声明、Codex 启动。哪些工具留什么只在
  `src/aiteam/services/tool_call_records.py` 定义，写入走 `HookTranslator._record_beside`（频道身份声明走它自己的
  观察者），实时与补账共用；加一种事件只改那个模块。补账时只为这几类工具按行位置取回完整的输入与响应，其余调用只读出
  活动行要的那几个短字段。
- **哪一相丢了**：丢的是整个调用、只是开始、还是只是结束，从活动行判断（`storage/transcript_tool_calls.py` 的
  `_came`）。行还在 running，就是开始到过、结束没到；行已结束，结束就到过，因为实时处理先写旁路记录、再写行。已结束的
  行开始到没到过，看 `tool_events` 里有没有开始这一相；整列是空的，是 v1.19.0 写的，两相都算到过。所以退回 v1.19.0
  用一阵再升级，那段时间的旁路记录不会重；只有一种漏：那段时间开始事件丢了、结束事件到了的调用，开始那一相的旁路记录
  （`cc.task_stopped`、开会、`task_run` 派任务、工作流计划）不补。
- **旁路记录恰好一次**：它们不与位置同一事务，靠的是两条。先写旁路记录，再提交行与位置，所以被杀后会重做，不会漏；
  每条记录的主键都由调用派生（事件是 `aiteam.ids.cc_tool_event_id`，派工按活动行派生），重做或与迟到的实时事件相撞
  时，后到的不写也不推送，所以不会重。数据库写不进时（锁得太久、磁盘满），这一相整个不记，留给下一次对账，频道身份声明
  也一样；这条规则只在 `tool_call_records.beside`。实时的 Codex 事件例外：它的完成事件会重发，写不进只记日志。已有的派工记录只有一处可以后补：派工方当时还没登记、留空的
  `caller_agent_id`。
- **谁的会话才补**：会话有 Leader、且 Leader 属于某个已注册项目，才从它的会话记录补东西，行、收尾与旁路记录同一个判据
  （`HookTranslator._transcript_owner`）。其他会话只把读到的位置往后移。实时处理会登记这些会话的子 agent，但那不说明
  主会话的调用是它们做的。Codex 按根会话判，判据相同但要求 Leader 恰好一个；子 agent 的调用归它自己，一个事件都没到
  过的补登记，评审这类不是子 agent 的线程归 Leader。不认识的 Codex 会话不存位置，以后认识了从头补。
- **只补记录，不补当下**：补账不经过实时事件的其余处理，不唤醒、不提醒、不推送、不改会话、团队与 agent 的活跃状态，
  也不做文件冲突检测。补登记的 agent 从一开始就是 waiting，它所在的团队已经收工的，保持收工。
- **怎么认出来**：补的那一相在 `tool_events` 里带 `recorded_from: "transcript"`，事件列表里也看得到；补的事件在
  `data` 里带同一个标记，时间是会话记录里的调用时间；补的派工记录 `source` 是 `backfill`。
- **不补历史**：只算这份数据库第一次由带本功能的版本启动之后开始的调用，那个时刻存在 `cc_transcript_cutoff`，两个宿主
  各一行，因为支持它们的版本不同。用时刻而不是「第一次见到时的文件末尾」作界线，是因为文件可能很晚才被见到（某个
  配置目录还没有会话报过），那时它的末尾已经越过了该补的部分。
- **别的会话的行不算**：分叉会话与分叉子 agent 的文件开头带着原会话的行，按宿主写的标记跳过；Codex 发起评审的文件
  里还夹着评审线程的行，按行上的线程 id 跳过。规则在两个读取器里。

## 可能压缩存放的列

`codex_usage_observations.payload` 与 `agent_activities` 的 `input_summary`、`output_summary`：同一列里，
文本（TEXT）与压缩后的内容（BLOB）可以并存，读的时候按存储类型分流。**目前只有读侧，写入的仍全是文本。**
开始写压缩值的版本把库抬到结构第 2 代；本版写第 1 代、能打开第 2 代，所以那之后可以退回本版，更早的版本会拒绝打开
（`src/aiteam/storage/schema_generation.py`）。

- 格式与编解码在 `src/aiteam/compressed_text.py`（只用标准库）。压缩后的值记着自己用的预置字典编号，要靠同一份
  字典才读得回来，所以字典只增不改（I47）。
- 查询经 `src/aiteam/storage/compressed_columns.py` 的列类型：ORM 与 `Model.payload["字段"]` 直接可用；手写 SQL
  取整列并用 `.columns(列名=CompressedText)` 标明类型，不对这几列用 `substr`、`LIKE`、`json_extract`。
- 损坏的值不让查询失败：文本显示为「内容已损坏」的说明，JSON 按空值读、计入各处的「不可读」；`os_health_check` 的
  `json_integrity.unreadable` 列出它们。
- 行离开本机时（多机同步）一律还原成文本，对端不需要读得懂压缩格式。

## 运行时文件位置

三类目录各归其主，位置只在 `hook_core.py` 的路径段里拼写（I30），包内代码经 `aiteam.paths` 取用；
本机实际解析到哪里，运行 `aiteam paths`（等价 `python3 -m aiteam.paths`）查看。设计见
docs/config-dir-compat-design.md。

| 目录 | 默认 | 覆盖 | 说明 |
|------|------|------|------|
| OS 数据目录 | `~/.aiteam` | `AITEAM_DATA_DIR` | 机器级，Claude Code 与 Codex 共用；旧版本的 `~/.claude/data/ai-team-os` 原地沿用，由用户触发的更新迁移。运行期只解析、不创建 |
| Claude Code 配置目录 | `~/.claude` | `CLAUDE_CONFIG_DIR` | 按会话；API 按请求解析所属会话的目录（`aiteam/api/cc_config_scope.py`） |
| Codex home | `~/.codex` | `CODEX_HOME` | 按安装 |

| 文件 | 位置 |
|------|------|
| 主数据库 | `<数据目录>/aiteam.db`，可用 `AITEAM_DB_PATH` 显式选库 |
| API 运行记录 | `<实际数据库所在目录>/api-runtime.json`，按数据库文件保存地址、启动来源、管理方式与暂停状态。升级遇到忙碌的旧服务时，可另存仅对其进程有效的来源证据，供空闲重试时核验 |
| API 服务锁 | `<实际数据库路径>.service.lock`，API 进程在打开数据库前取得，进程退出后由操作系统释放 |
| API 启动互斥 | `<实际数据库所在目录>/api-startup.lock`，供启动方短暂持有 |
| hook 与旧客户端的端口发现 | `<数据目录>/api_port.txt`，由就绪的 API 发布，对应数据库记在同目录的 `api_port.owner` |
| 旧客户端兼容 PID 文件 | `<tmpdir>/aiteam-api.pid`，由就绪的 API 发布供旧客户端读取 |
| MCP 调试日志 | `<数据目录>/mcp-debug.log` |
| 安装登记 | `<数据目录>/installs.json`（供查询） |
| 已安装 hooks（主链副本） | `<配置目录>/hooks/ai-team-os/`，归属记录 `.chain-owner.json` |
| Codex hook 清单 | `<Codex home>/hooks.json`（宿主注册面；仓内 `plugin/harness/codex/hooks.json` 只是参照渲染，不可直投） |
| Codex 已安装 hooks | `<Codex home>/hooks/ai-team-os-observer/` |
| Codex skill 落点 | `~/.agents/skills/` |
| Codex 插件缓存 | `<Codex home>/plugins/cache/`（装插件时宿主自动迁移 commands 的落点） |

每份数据库沿用已登记的地址。只有首次发现默认端口被无关进程占用，且当前入口没有指定固定地址时，才选其他空闲端口。
本机服务的实际地址、运行版本和启动来源可用 `aiteam service status` 查询。手动设置 `AITEAM_API_URL` 时只连接该地址。

Codex 适配器由 `python3 scripts/codex_adapter.py` 管理；它只写 Codex home 下的 `hooks.json`
与 `hooks/ai-team-os-observer/`，不会修改 Claude 或共享数据。

## 安装与分发

- 推荐源码安装：`python install.py`（复制 hooks、注册 settings.json、系统 Python 无 venv——四类进程共享依赖，venv 隔离已被否决）。
- Plugin/marketplace：根 `.claude-plugin/marketplace.json` 的 source 指向 `./plugin`。

## 附录：纪律与刻意决策的事故实录

CLAUDE.md 只保留规则本身，事故叙述沉到这里，按需读。

- **共享 checkout（2026-07-10，多会话并行纪律的由来）**：两个 agent 共享同一 checkout，一方切分支干活，另一方的提交无察觉落在其分支上，切回时造成"代码消失"假象，靠 reflog 零丢失恢复。
- **worktree 落点（2026-09-09 维护者裁定）**：12 棵 worktree 堆在桌面同级目录，其中 5 棵的工作只存在于未提交文件；OS 按"子目录归属"解析项目，同级目录解析不到，故 worktree 一律建在仓内 `.worktrees/`。
- **容器队清理（工程陷阱"删数据前问能不能重建"的由来，a6ccb67 补闸）**：清理上线两天后 token 五列才落到 agents 行，保留闸从未回头补，一支空壳挂着 8541 万 token，距进入删除射程只剩四小时。
