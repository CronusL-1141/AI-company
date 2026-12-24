# OS 使用引导重整：新用户的 agent 怎么知道该怎么用 OS（设计）

任务 33b6f175；并入 01b41898（信道只管跨宿主，memo e14174d4、43e8a9dc）。日期 2026-12-14。状态：待维护者拍板。
底座 f7971b70。设计以两批在途改动合入后的状态为准：os-watch 与收工拦截退役（任务 9120da71），共享本机服务批 5。为将被删的东西不设计引导。
分工：工具集合、命名、参数、返回、报错和每个工具描述的最终措辞归任务 72ba8f77（`docs/tool-surface-redesign.md`）。本文只定「什么时候用哪个功能」写在哪个面；要写进工具描述的句子单列在 §2.9，交 72ba8f77 统一落笔。
实测摘要：报告库 29119a69。

---

## 0. 一页结论

**问题。** 一个新用户装好 OS，他的 agent 从哪里知道怎么用 OS？现在的答案是从十来个各自长出来的面上拼，拼出的结果还因宿主而异。实测（§1.3）：

- **Codex 新用户在授信 hook 之前，模型看到的 OS 文字只有一行**：服务说明的首行「AI Team OS —— 多 Agent 团队的持久化治理层。CC 会话是临时的…」。Codex 不把 MCP 服务说明放进上下文，只在工具命名空间列表里放首行；全文要等模型调 tool_search 搜到 OS 工具才随结果返回。授信之后多了一张 29 个工具的目录，仍然没有一句「什么时候用」。Codex 适配器不装技能。
- Claude Code 收到服务说明全文、13 行技能与命令描述（每个子 agent 再收一份）、启动协议、首次派工提示、子 agent 记账约定，但其中混着维护者自己的工作方式：「代码注释用英文」「失败 3 次上报 Leader」「最多 3 个」「各建 .worktrees/<名字>」、审查分级与派工档位、一份只适用于本仓库的 `/loop` 维护循环（§1.4 B 类）。
- 有的面在引导错误用法：os-channel 技能描述和每轮身份提示都在招揽同宿主会话之间走信道（A1、A2）。
- 很多功能没有「什么时候用、什么时候不用」：待决事项、溯源检索、生态档案、Dashboard 只在服务说明里占半行，或一个字也没有（E 类）。
- 同一会话里中英混排：简报硬编码中文，通知与身份提示跟系统语言走（E7）。

**推荐结构：三层，一个正本。**

1. **常驻地图**：MCP 服务说明改写成「什么情况用哪个功能、什么时候不用」，宿主中立，≤2KB。**首行自足**：一句话说清 OS 是什么并指向技能 `ai-team-os`，因为 Codex 平时只显示这一行。Claude Code 从服务说明拿到全文；Codex 授信后由启动 hook 发同一份全文，取代现在的 29 行工具目录。
2. **统一使用技能 `ai-team-os`**：两家都装（Codex 装到 `$CODEX_HOME/skills`，实测 0.177.3 会扫描）。正文按功能写「用在、不用在、怎么做」；宿主专属做法各一份 `host.md`，只装给对应宿主。旧的 os-channel、os-workflow 技能和 os-help 等命令并进来或撤掉；保留为独立技能的只有三件多步流程：开会（仅 Claude Code）、反馈、诊断与修复（两家）。
3. **情境提示**：hook 只在用得上的时刻说那一句：开场协议一行（两家都有，带技能指针，覆盖 MCP 首轮还没连上的情况）、首次派工时「派工书写上任务 id」、被点名时怎么读、项目里真有另一家宿主的会话时才报信道名字。文字收回服务端一处，按宿主、按语言渲染。

**一个正本**：模型读的引导文字集中到 `src/aiteam/guidance/`，服务端渲染给各个面；技能文件是第二个正本，地图只写触发、技能写做法，机检对齐两者。

**防再长歪：新机检 I45「引导面卫生」**：两家共读的面不得出现宿主专属词；产品面不得出现个人工作方式词和已退役功能名；引导里点名的工具、技能必须存在；各面字节有上限。另把本次的桩法实测做成零花费的复测脚本，进发版验收。

**体量**（估算，§1.3、§2.7）：Claude Code 首轮 OS 常驻文字约减 2.4KB，每个子 agent 约减 1.6KB；Codex 授信后启动注入大小不变（约 2.3KB），内容从工具清单换成用法地图。

**要维护者定的 9 项在 §4；减法 15 项单列在 §2.12。** 实测顺带发现一个与引导无关、但更急的问题：插件安装下 agent 模板的禁用工具名单对不上插件的工具名，builder 子 agent 实际拿得到 `project_delete`（§5 第 1 条）。

---

## 1. 现状与证据

### 1.1 引导面清单

| 面 | 正本位置 | Claude Code | Codex | 何时到达 |
|---|---|---|---|---|
| MCP 服务说明 | `src/aiteam/mcp/_instructions.py:17-31`，经 `server.py:49` 交给握手；HTTP 传输是同一对象（`api/app.py:110`） | 首轮 system 内全文；MCP 连得慢时首轮缺席 | 只有首行进工具命名空间列表；全文随 tool_search 结果返回 | 会话启动 / 工具搜索时 |
| 工具描述 | `src/aiteam/mcp/tools/*.py` docstring | 工具被加载时；名字常驻（127 个，4.6KB） | 搜索命中时；名字不常驻 | 工具发现 |
| Codex 工具目录 | `plugin/harness/codex/hooks/tool_catalog_codex.py:19-49`（第三份工具描述，F2） | 否 | 授信后：主会话 29 条、子会话 13 条 | 启动 |
| 启动简报 | CC `src/aiteam/hooks/session_bootstrap.py:468-486`；Codex `plugin/harness/codex/hooks/session_bootstrap_codex.py:69-96` | 到 | 授信后到 | 启动、/clear、压缩后（CC）；启动（Codex） |
| 每轮提示（notices、身份、未读） | 服务端 `services/notices/ledger.py:520-566` 与 catalog；hook `channel_unread.py`（CC）、`channel_unread_codex.py`（Codex） | 到 | 授信后到 | 用户每次开口 |
| 首次派工提示 | `src/aiteam/hooks/workflow_reminder.py:3050-3064` | 到 | 无此 hook | 一段上下文里首次派 Agent / Workflow |
| 派工完成提示 | `src/aiteam/hooks/agent_watermark.py:181` | 到 | 无 | 子 agent 交付 |
| 子 agent 注入 | CC `inject_subagent_context.py:349-364`；Codex `inject_subagent_context_codex.py:95-116` | 到 | 授信后到 | 子 agent 启动 |
| 上下文档位 | `context_tracker.py:153-158`、`agent_watermark.py:206-208` | 到 | 无 | 用量越线 |
| 技能 | `plugin/skills/`（4 个） | 描述常驻（连同 9 个命令共 13 行），正文按需 | **不装**（`scripts/codex_adapter.py:81`、`:399` 只装 `agents/*.toml`） | 按需 |
| 命令 | `plugin/commands/`（9 个；os-watcher 随 9120da71 退役） | 用户敲斜杠时 | 无 | 用户触发 |
| agent 模板 / Codex 角色 | 源 `plugin/agent-templates/`；CC `plugin/agents/`；Codex `plugin/harness/codex/agents/*.toml` | 派出时 | 派出时 | 派子 agent |
| `/loop` 默认提示 | `plugin/loop.md`，装进 CC 配置目录 | 敲裸 `/loop` 时 | 无 | 用户触发 |
| README 第一屏 | `README.md`、`README.zh-CN.md` | 只在被要求读时 | 同左 | 人读 |
| 服务端规则表 | `src/aiteam/api/routes/system.py:289` | 只在主动请求时；唯一指向在 `os-help.md:22` | 同左 | 几乎不到 |

派工书列为「Codex 的 AGENTS.md 开头」的 `plugin/harness/codex/agents_md_header.md` **不是用户面**：它只被 `scripts/gen_agents_md.py:30` 用来生成本仓库自己的 `AGENTS.md`，安装器不分发；Codex 适配器也不往任何 AGENTS.md 写东西（实测新装后的 CODEX_HOME 里没有）。所以 Codex 侧不存在「AGENTS.md 引导面」，本设计也不新建一个（§2.2 选项 D）。

### 1.2 功能 × 面盘点：现在说了什么

「—」表示该面对这个功能一个字也没有。

| 功能 | MCP 服务说明 | hook（CC） | hook（Codex） | 技能 / 命令（仅 CC） | 模板 |
|---|---|---|---|---|---|
| 任务墙 `task_*` | 「跨会话任务台账」一行，列 6 个工具 | 启动计数三行；「按需查 task_list_project、/os-status」 | 目录 6 行（只说「是什么」） | `/os-task`；`loop.md` 第 2 条 | — |
| 任务 memo | 同上 | 启动协议一句；子 agent 记账 3 条；上下文告警 | 目录 2 行；子会话绑定一句 | — | 交接记录写法 |
| 报告库 `report_*` | 「报告知识库…不散落成 md」 | 启动协议一句；子 agent 一句 | 目录 3 行 | — | 交卷「存进报告库」 |
| 方向层记忆 `memory_*` | 「记忆治理」一行，「约定」一句何时写 | 启动与子 agent 注入记忆全文 | 启动注入记忆全文；目录 6 行 | `loop.md` 第 3 条 | — |
| 待决事项 `briefing_*` | 「其余」里四个字「待办简报」 | notice `decisions_pending` 告诉模型怎么列、怎么结 | 同左（服务端共用） | `loop.md` 一句 | — |
| 信道与唤醒 `channel_*` | 「团队协作」里与会议同一行 | 身份提示（**招揽同宿主**）、点名未读 | 身份提示（同一份文字）、点名未读；**目录不含任何 channel 工具** | 技能 os-channel（**描述招揽同宿主**） | — |
| 拉起会话 `session_launch` | 一行 | notice `session_launch_intro`（给用户） | 同左 | os-channel 开头一节、`/os-help` | — |
| 会议与辩论 | 「多方会议与结构化辩论」在第一屏 | — | — | meeting-facilitate（**描述嵌本仓库减法纪律**）、meeting-participate、`/os-meeting` | 三个会议模板 |
| 生态档案 `ecosystem_*`（42 个） | 一行 | — | — | — | researcher 提到 `ecosystem_apply_*` |
| 溯源检索 `link_*`、`unified_search` | 一行 | — | 目录 3 行 | — | — |
| workflow 追踪 | 「workflow_* 追踪 CC Workflow 运行」 | 首次派工提示 | — | os-workflow（§1-2 回写模板，§3 个人档位，§4 通用技巧） | — |
| 观测与统计 | 「Agent 观测与归因」一行 | 自动 | 自动 | `/os-status` | — |
| 提示与简报 `notice_*` | — | 自身 | 自身 | `/os-doctor` 第 4 步、`/os-help` | — |
| Dashboard | — | — | — | `/os-up` 末节、`/os-help` 一句 | — |
| 诊断与修复 | 「os_health_check 自检」 | notices 按安装方式给动作句 | notices（`codex_untrusted` 等） | `/os-doctor`、`/os-up`、`/os-hooks`（**假定源码 checkout**） | — |
| 安装与升级 | — | notices `install_*` | notices | `/os-hooks repair` | — |
| 反馈 `feedback_*` | 「向 OS 维护者反馈」 | notice `feedback_intro`（模型：用户提到 OS 问题时主动提出） | 同左 | `/os-feedback`（6KB） | — |
| 工作流备份 `asset_*` | — | notice `asset_backup_attention` | 同左 | — | — |
| 第三方技能目录 `find_skill` | 「find_skill 查技能」（**易误读成查 OS 自己的技能**） | — | 目录写明「非本机清单」 | — | — |
| 项目归属 | 「项目隔离」一行 | 未登记目录极简简报 + notice `unregistered_dir` | notice | — | — |

### 1.3 实测：新用户两家各收到什么

**方法**（零花费，不用任何真实凭据）：临时 HOME、配置目录、CODEX_HOME 与 OS 数据目录，环境从零拼，代码用底座的只读拷贝、不跑 pip；CC 测源码安装（`install.py --update --offline`）与插件安装（`--plugin-dir`），Codex 测 `codex_adapter.py install` 后授信前与授信后（授信用与宿主逐字节一致的 `trusted_hash()` 写入，等同用户点「全部信任」）。临时 API 开在高位端口，会话与 hook 显式指向它。本地桩冒充模型服务，记下模型实际收到的完整请求体。Claude Code 2.1.347，codex-cli 0.177.3。原始请求体与跑法脚本留在维护者本机（不入库），摘要在报告库 29119a69。

**面 × 宿主**（模型实际收到的 OS 文字，UTF-8 字节）：

| 面 | CC 源码安装 | CC 插件安装 | Codex |
|---|---|---|---|
| MCP 服务说明 | 首轮全文 2050B；MCP 连得慢时首轮缺席，只给「still connecting」 | 同左 | 平时只有首行约 130B（在 `<tools>` 的命名空间列表里）；全文 2034B 只在 tool_search 命中 OS 工具时随结果返回 |
| OS 工具名 | 127 个名字 4629B | 127 个带插件前缀 6915B | 不列名字 |
| 技能与命令描述 | 13 行 2455B；每个子 agent 再收一份 | 同左 | 不装；宿主扫描 `$CODEX_HOME/skills`、`$HOME/.agents/skills`、仓库 `.agents/skills`，列表**只给名字和路径** |
| agent 类型 | 8 个 2911B | 8 个 | 4 个角色，派到时才收到 3.2-6.7KB |
| 启动注入 | 未注册目录首会话 1929B；已注册空项目 569B | 895B（多一条「Synced 20 outdated hook copies」） | 授信前 0；授信后 2305B（「适配已加载」+ 29 个工具目录 + 通知），无协议句、无任务墙计数 |
| 每轮注入 | 首轮通知 439B；身份提示 369B，每段上下文一次（`claude -p` 不给） | 同左 | 授信前 0；授信后通知 411B |
| 首次派工 | 478-596B（含 loop.md 路径） | 362B | 无 |
| 派工完成 | 「子 agent 交付时上下文 0 万 token（低于 40 万）：可直接续用」 | 同左 | 无 |
| 子 agent 注入 | 858-915B | 同左 | 1259B：13 个只读工具目录，无记账约定 |

**按宿主分开还是共用**：

- MCP 服务说明：两家共用一份。
- 启动简报：两份代码、内容不同（CC `session_bootstrap.py:469,472`；Codex `session_bootstrap_codex.py:70` 加 `tool_catalog_codex.py:169`）。
- 子 agent 注入：两份（CC `inject_subagent_context.py:351-363`；Codex `inject_subagent_context_codex.py`）。
- notices：共用一份 catalog，API 按宿主渲染（`{assistant}`、`{host_app}`）；两份 `user_notice.py` 逐字节相同。
- 身份提示：共用一份，按语言渲染，**不分宿主**（`_identity_note_text.py:17-55`，`ledger.py:560-566`）。

**实测里与引导直接相关的意外**：

1. Codex 授信前，模型能看到的 OS 文字只有服务说明首行，而首行里写着「CC 会话是临时的」。
2. Codex 技能列表不给描述（`codex features list`：`omit_skill_descriptions stable true`），技能能不能被想到全靠名字。
3. Codex 0.177.3 实际仍扫描 `$CODEX_HOME/skills`（官方页面只写了 `$HOME/.agents/skills` 与仓库 `.agents/skills`）。Codex 插件可以打包技能、MCP 连接、角色、AGENTS.md，但不能带 hook（`plugin_hooks removed`）。
4. 同一会话中英混排：英文系统环境下，简报、首次派工、子 agent 注入是中文，身份提示与通知是英文。
5. Claude Code 首轮若 MCP 还没连上，服务说明缺席；当时唯一的 OS 引导是启动简报。
6. `codex exec` 的首个请求不带 MCP 工具（日志 `startup still pending`），同一回合后续请求才带上。

**两批在途改动合入后**（只读对比）：9120da71 删掉 `/os-watcher` 那一行和 os-channel 第 4 节；批 5 只改服务与版本类通知和 `/os-up`、`/os-doctor` 等命令里的服务说明。启动协议、身份提示、技能描述、MCP 服务说明都不变，所以上表除这两处外即合入后的状态。

### 1.4 问题清单

每条一个编号，§2 的改动按编号回指。

**A. 错误引导**

- A1 技能 os-channel 描述招揽同宿主信道：「CC 与 Codex（或两个各自独立运行的 CC 会话）之间用 OS 信道留言」（`plugin/skills/os-channel/SKILL.md:3`）。维护者定位：「codex与claude都有内部通信，我们的通信信道只需要解决跨服务厂商，不要替代原生内部」（01b41898）。
- A2 每轮身份提示对两家都说「别的会话点这个名字找你」（`services/notices/_identity_note_text.py:23`，英文 `:52`）。服务端只有一份，`identity_note()` 不看宿主（`ledger.py:563-566` 只传 entrypoint 与语言），而旁边的 catalog 早有按宿主渲染能力（`render.py:25`）。纯 Claude Code 用户每段上下文都收到一个用不上的信道名字（实测 369B）。
- A3 os-channel 的唤醒说明与实现脱节：反馈收件箱 2026-12-13 08:25 条记录维护者与主控都以为「点名一定会唤醒」，技能还写着「没在等的空闲 Codex 会话不会被叫醒」，该条要求「技能文档同步更新」。技能正文里十余项回执字段的语义（`SKILL.md:40-58`）是工具返回的说明，放在技能里随实现漂移。
- A4 `/os-hooks` 与 `/os-doctor` 第 5 步按源码 checkout 写：「下面的 `scripts/…` 与 `install.py` 都在 AI Team OS 仓库根目录执行」（`plugin/commands/os-hooks.md:27-29`）。插件安装（README Option A）的用户没有仓库。`/os-doctor` 第 5 步虽有「只在仓库 checkout 里做」的条件（`os-doctor.md:51`），内容是本仓库开发者的提交前检查。
- A5 服务说明首行「CC 会话是临时的」（`_instructions.py:17`）：两家共读，且是 Codex 用户授信前唯一看得到的一行（§1.3 意外 1）。`/os-help:17` 同句。
- A6 `find_skill` 在服务说明里写成「查技能」（`_instructions.py:29`），实际是第三方技能与插件的小目录（`mcp/tools/infra.py:654-658`）。新用户的 agent 想找「OS 怎么用」时会撞到它。

**B. 维护者自己的工作方式混进了产品**

- B1 Claude Code 子 agent 注入「## 书写规范 - 代码注释用英文；commit 与文档按项目约定的语言」（`src/aiteam/hooks/inject_subagent_context.py:362-363`，三份副本）。
- B2 首次派工提示「几次工具调用能做完的自己做，多文件实施与长调试派给成员；派出后不空等，继续推进其他方向（最多 3 个）。并行派多个改代码的 agent 时，各建一个 .worktrees/<名字>…要持续盯产出可运行一次 /loop」（`workflow_reminder.py:3050-3064`）。`.worktrees/<名字>` 是本仓库 CLAUDE.md 的多会话纪律；其余是团队管理习惯。README 自述「OS 不替代任一宿主的调度、权限或 Agent 生命周期」。
- B3 启动协议与子 agent 注入里的「同一方法失败 3 次换思路或上报；战术自己定，项目方向与重大架构请示用户」（`session_bootstrap.py:468-471`、`inject_subagent_context.py:360`）。
- B4 `plugin/loop.md` 是本仓库的 Leader 维护循环，第 3 行自述「适用范围：AI Team OS 仓库…在其它项目里 bare `/loop` 不要照单执行」，却由安装器写进每个用户的配置目录，成为他所有项目里裸 `/loop` 的默认提示；首次派工提示还把它的路径报给模型。
- B5 技能 os-workflow 的描述与 §3、§3.1：「审查分级与派工档位纪律」「L0/L1/L2」「每处 model: 'fable' 须配理由」「用量七规则（2026-09-05 用户裁定）」（`plugin/skills/os-workflow/SKILL.md:3`、`:43-85`）。§4 是 Claude Code Workflow 的通用技巧，与 OS 无关（`:87-93`）。
- B6 技能 meeting-facilitate 的描述嵌着本仓库 CLAUDE.md 的 Council 纪律：「典型场景是减法类提案…加法不需要开会」（`plugin/skills/meeting-facilitate/SKILL.md:3`）。
- B7 服务说明「约定」后半「开发期产品设计写设计文档与任务墙 decision」（`_instructions.py:31`）。
- B8 模板与 Codex 角色的交接写法「授权与例外写出处（原话与日期，或登记 id）」（`plugin/agents/builder.md:68` 等四个模板、`plugin/harness/codex/agents/builder.toml:59`）。「登记」是维护者的授权登记机制。
- B9 服务端规则表的 B 类规则（`api/routes/system.py`）里有 B0.1「会议以决策上墙收尾…减法要留痕」、B0.17「先研究再实施」、B3「CLAUDE.md > auto-memory > OS MemoryStore > claude-mem」等本仓库规矩；无调用方（`docs/rule-carrier-map.md` 第 13 行），退役归任务 c78ff212。
- B10 catalog 留着死条目 `blocked_dispatch_model`（`services/notices/catalog.py:781`，三份 `user_notice.py:591`）：「用 fable 或 fork 派工没有写理由」。派工门禁 2026-12-06 已删（os-workflow `SKILL.md:47` 自述），全仓库没有发出它的代码。

**C. 指向已退役或正在退役的功能**（9120da71 会清掉的不重复设计）

- C1 os-channel 第 4 节、`loop.md` 武装 watcher、`/os-watcher`、`blocked_turn_end`：9120da71 的改动已删。
- C2 9120da71 改后的 `loop.md` 仍写「适用范围：AI Team OS 仓库」，属 B4。
- C3 `/os-help:22`「全部规则可从 `GET /api/system/rules` 取」指向待退役的规则表。

**D. 宿主错配**

- D1 Codex 主会话没有任何「什么时候用」：启动只有「[AI Team OS] Codex 适配已加载；OS API 可达。」（`session_bootstrap_codex.py:70`）、方向记忆与工具目录；Claude Code 有的协议句，Codex 没有。`docs/session-brief-slim-design.md` §4.5 当时已指出「Codex 缺必达内容」，二期只补了方向记忆。
- D2 Codex 授信前收不到任何 hook 文字（§1.3），而 Codex 不把服务说明全文放进上下文：授信前的新用户实际没有引导。
- D3 Codex 工具目录不含任何 `channel_*` 与 `session_launch`（`tool_catalog_codex.py:19-49`），而跨宿主信道正是 Codex 与 Claude Code 合作的主通道。
- D4 Codex 不装任何技能（`docs/rule-carrier-map.md` 第 5 行）；Codex 早已支持同格式技能，且只凭名字触发。
- D5 Codex 角色写着「项目的 CLAUDE.md 照常生效」（`plugin/harness/codex/agents/builder.toml:4` 等四个）与「OS 提示越过交接线」（`:52`）。Codex 读的是 AGENTS.md，交接线提示来自 Claude Code 专有的水位 hook（`agent_watermark.py:206`），Codex 收不到。
- D6 会议的 `dispatch_plan` 给的是 Claude Code `Agent` 的调用参数（`mcp/tools/meeting.py:163-165`），会议只能在 Claude Code 里开，服务说明却写进两家共读的第一屏。

**E. 缺失与噪音**

- E1 何时写方向层、何时写 memo、何时都不写：只有服务说明「约定」一句，且混着 B7。
- E2 待决事项何时记：只有本仓库的 `loop.md` 一句。
- E3 溯源检索何时用：只有服务说明一行名词。
- E4 生态档案 42 个工具，没有「这是什么、何时用」，也没说它与 OS 本身用法无关。
- E5 Dashboard 在哪、何时请用户去看：agent 侧没有引导（批 5 后只在 `/os-up` 里写「`aiteam service status` 查地址」）。
- E6 「不该用」全面缺失：没有任何面说一次性问答、不用别人接手的小改动不必建任务、写 memo。反馈收件箱 2026-11-25 20:37 条「每次注入任务墙摘要与 Leader 规则约 2500 字…从没用上」说明过度引导也是成本。
- E7 语言：hook 里给模型的句子多数硬编码中文，notices 与身份提示按用户语言渲染（`hooks/user_notice.py:1073`），实测英文环境下同一会话中英混排。README 正本是英文。
- E8 新用户第一眼的噪音（不属本设计的文字，列为后续项 §5）：插件新装后第一个会话就看到「Synced 20 outdated hook copies」；子 agent 交付时在 0 token 也提示「低于 40 万：可直接续用」。

**F. 重复与漂移**

- F1 「有进展用 task_memo_add，产出用 report_save」写在五处：服务说明、启动协议、子 agent 注入、`/os-task`、四个模板，措辞各不相同。
- F2 工具「是干什么的」有三份：MCP docstring、Codex 工具目录（自述「Deliberately independent from shared MCP descriptions」，`tool_catalog_codex.py:18`）、`/os-help`。
- F3 「没有初始化这一步」「团队由 SubagentStart 自动建」在 `/os-help`、`/os-status` 各写一遍。

### 1.5 既有决定

本设计沿用的：

- 服务说明是两家都拿得到的入口，预算 2KB（`tests/unit/test_mcp_server_surface.py:31`），点名的工具必须存在（同文件 `:80-91`）。
- 启动简报只放「不看到就会做错事」的必达内容，统筹内容跟着动作走（`docs/session-brief-slim-design.md` §4.1、§4.2，§8 决策 1、2）。
- 规则载体「到达面等于约束对象」（`docs/rule-carrier-map.md`「怎么用」第 2 条）。
- Codex 工具目录是发现提示，不是权限（`docs/codex-tool-catalog-design.md`「实现约束」）。
- 产品规则只写进安装时带过去的面，不靠方向层传达（01b41898 memo 43e8a9dc）。
- 会议保留，但不进对外介绍第一屏（CLAUDE.md「Council 四纪律」）；不加定时器与常驻守护。
- 资产账本退役组：移出插件的技能、命令进退役组，更新时删掉仍是原样字节的副本，改过的保留（`docs/rule-carrier-map.md` 第 5 行；`install.py:683-720`）。

本设计要回退或削弱的，全部单列在 §2.12。

### 1.6 外部对照

- **MCP 规范**：`InitializeResult.instructions`「Instructions describing how to use the server and its features… It can be thought of like a "hint" to the model. For example, this information MAY be added to the system prompt.」（modelcontextprotocol.io/specification/2025-06-18/schema）。「MAY」意味着宿主可以不放：Codex 就只放了首行（§1.3）。
- **技能的渐进披露**：两家用同一种 `SKILL.md`；名字（和 Claude Code 的描述）常驻，正文选中时才读，附件按需读。Codex 文档：用户级 `$HOME/.agents/skills`、仓库级 `.agents/skills`；插件可以打包技能与 MCP 连接（learn.chatgpt.com/docs/build-skills）。
- **superpowers 插件**（obra/superpowers）：SessionStart hook 把引导技能 `using-superpowers` 的正文注入每个会话（startup、resume、clear、compact），其余技能按需加载；没有 hook 的宿主靠技能发现。——「一个引导技能 + 开场指针」是成熟做法。
- **beads**（steveyegge/beads）：`bd prime` 是工作流说明的唯一正本，由 SessionStart hook 注入，压缩后再发；`bd onboard` 只往 AGENTS.md 放一段精简指针；支持 hook 的宿主用精简档，不支持的才嵌完整参考。——动态内容走 hook、静态面只放指针，与本设计一致。

---

## 2. 方案

### 2.1 判据

1. **到达面等于读者**。两家共读的面只写宿主中立的话；用哪个宿主的工具，只写在那个宿主自己的面上（01b41898 规格）。
2. **每句只问「此刻的读者需要被告知吗」**。常驻面只放触发，做法放按需加载的技能，情境提示只在那一刻给那一句。
3. **OS 只讲 OS 的用法**，不讲怎么管团队、怎么审查、派几个人、建不建 worktree。
4. **一个正本**。同一句话只有一处能改，其余是渲染物或指针。
5. **写「不用」**。每个功能都说清什么时候不必用。
6. **最弱的到达面也要自足**。Codex 授信前只看得到服务说明首行和技能名字，这两样必须足以把 agent 引到技能。

### 2.2 选项比较

| 选项 | 做法 | 后果 |
|---|---|---|
| A 现状修补 | 保留分散的技能与命令，只改错句、删个人内容 | 改动最小；Codex 仍无技能、授信前仍无引导；功能之间的取舍仍没有一处讲清 |
| B 全靠常驻文字 | 所有用法写进服务说明与启动简报 | 2KB 装不下做法，简报回到每次两三千字（收件箱 11-25 条）；Codex 平时只显示服务说明首行，写多少都看不到 |
| C 全靠 hook 情境注入 | 每个功能在「可能用到」时由 hook 提示 | Codex 授信前一个字也收不到；「可能用到」难判，判错是噪音 |
| D 写进用户的 AGENTS.md / CLAUDE.md | 安装时往用户全局说明文件里插一段 | 侵入用户文件，卸载与升级要三方合并；两家文件不同又回到两份正本；beads 也只放指针 |
| **E 三层一正本（推荐）** | 常驻地图（首行自足）+ 统一技能（两家都装）+ 情境提示（hook，按宿主） | 常驻成本不增反减；做法集中一个技能；Codex 授信前靠「首行 + 技能名」也能走到技能。代价：Codex 适配器新增装技能（进回执）；旧技能与命令退役走账本 |

### 2.3 目标结构

```
                   ┌──────────── 两家共读（宿主中立） ────────────┐
常驻   地图正文：情形 → 入口工具 / 什么时候不用 / 首行指向技能 ai-team-os
         CC：MCP 服务说明全文（首轮）
         Codex：首行在工具命名空间（授信前即有）；全文由启动 hook 发（授信后）
按需   技能 ai-team-os：SKILL.md（中立）+ references/*.md（中立）+ host.md（只装对应宿主）
                   └──────────────────────────────────────────────┘
情境   hook（服务端一处正本，按宿主、按语言渲染）
       启动：协议一行（含技能指针）+ 计数 + 方向记忆 + 待决（已有）
       每轮：notices、点名未读、身份（只在项目里有另一家宿主的会话时）
       派工：「派工书写上任务 id」（CC 首次派工）；子 agent：记账两行 + 绑定（两家）
流程技能  meeting-facilitate / meeting-participate（仅 CC）；os-doctor、os-feedback（两家）
```

正本落点：

- `src/aiteam/guidance/`（新，纯数据模块）：地图、启动协议行、首次派工提示、子 agent 记账约定、身份提示。每段带 `hosts`（cc / codex / 两家）与按宿主的变体，形状照 notice catalog 的 `Texts`。服务端渲染：`_instructions.py` 改为从这里取地图；启动简报、子 agent 注入、首次派工提示改由 API 返回渲染好的文字（启动简报已从 API 取计数文本 `counts_text`，同一条路）；hook 只负责拼接与兜底。
- `plugin/skills/ai-team-os/`（新）：技能正本，形状见 §2.5。
- 地图与技能的分工钉死：地图每一行是「情形 → 入口工具」，技能里有同名小节；机检 I45 检查两边锚点一一对应（§3.1）。

### 2.4 常驻地图（MCP 服务说明全文草稿）

替换 `_instructions.py` 全文。中文稿 1350 字节、英文稿 1430 字节，都在 2KB 预算内；首行各约 175 字节。语言按 §4 第 8 项定。

**首行约束**：一句、宿主中立、说清 OS 是什么、点名技能 `ai-team-os`。机检 I45 单独检查首行（Codex 平时只显示它）。

> AI Team OS：Claude Code 与 Codex 共用的项目记录（任务、进展、成稿、长期约束），换会话、换宿主都接得上；用之前先读技能 ai-team-os。
>
> 什么时候用：
> - 开始或接手要跨会话做的事：task_list_project 看任务墙，task_memo_read 读那件任务的进展；新的事用 task_create 记上。
> - 有了别人接得上手的进展（改完一处、验证出结果、得出结论）：task_memo_add 记到那件任务。
> - 研究、设计、分析的成稿：report_save，不另写 md 文件。找以前的成果：unified_search。
> - 用户说以后都要这样做（偏好、纠正、约束）：memory_add。只关一件事的写进那件任务的 memo。
> - 要用户拍板而用户不在：briefing_add，用户回来时会被提醒。
> - 与另一家宿主的会话交接或对话（Claude Code 与 Codex 之间）：channel_who 找人，channel_send 点名。同一宿主的会话之间用宿主自带的通信。
> - 用户要另开一个看得见的会话：session_launch。
> - OS 工具报错或说服务不可达：os_health_check，照返回的提示做。
>
> 不用的时候：一次性问答、不用别人接手的小改动，不建任务、不写 memo。需要项目或团队 id 时用 context_resolve。会议、开源生态档案、工作流追踪与用量统计见技能 ai-team-os。

英文稿：

> AI Team OS: the project record Claude Code and Codex share (tasks, progress, write-ups, standing rules), kept across sessions and hosts; read the skill ai-team-os before using it.
>
> When to use it:
> - Starting or resuming work that spans sessions: task_list_project for the task wall, task_memo_read for that task's history; record new work with task_create.
> - Progress someone else could pick up (a change done, a check run, a conclusion reached): task_memo_add on that task.
> - A finished research, design or analysis write-up: report_save, not a loose .md file. Find earlier work with unified_search.
> - The user says to do something from now on (a preference, correction or constraint): memory_add. Anything about one task goes in that task's memo.
> - A decision only the user can make, while they are away: briefing_add; they are reminded when back.
> - Handing off to or talking with a session on the other host (Claude Code and Codex): channel_who to find it, channel_send to mention it. Sessions on the same host use that host's own messaging.
> - The user wants another visible session: session_launch.
> - An OS tool fails or reports the service unreachable: os_health_check, then follow its hint.
>
> When not to: one-off questions and small changes nobody will pick up need no task or memo. Use context_resolve for a project or team id. Meetings, the open-source ecosystem archive, workflow tracking and usage stats: see the skill.

与现稿的差别：从「能力 → 工具名清单」改成「情形 → 入口工具」；首行去掉「CC 会话是临时的」并指向技能（A5、D2）；去掉会议进第一屏（D6）、开发期规矩（B7）、`find_skill` 的误导写法（A6）；补上待决、信道边界、不用的时候（E1、E2、E6）。

对工具检索的影响：现稿注释说「工具能不能被搜到由这段话决定」（`server.py:38`）。新稿点名 13 个入口工具；未点名的工具在 Claude Code 里仍以名字出现在延迟加载清单里（实测 127 个），在 Codex 里经 tool_search 按工具描述命中。默认工具组放哪些工具归 72ba8f77。

### 2.5 统一技能 `ai-team-os`

**名字**：`ai-team-os`。Codex 只给模型技能名字和路径，名字必须一眼看出是「AI Team OS 的用法」。插件安装下 Claude Code 显示为 `ai-team-os:ai-team-os`（实测插件技能都带此前缀），仍可读。

**描述**（Claude Code 常驻，Codex 不显示）：

> AI Team OS 的用法：什么时候记任务和进展、存报告、写长期约束、记待决事项，怎么与另一家宿主的会话交接，OS 出问题时怎么办。开始或接手跨会话的工作、要留存成果、用户给出长期偏好、要跨宿主找人、OS 报错时读。

**文件形状**：

```
plugin/skills/ai-team-os/
  SKILL.md                 宿主中立，正文 ≤ 6KB：一节一个功能
  references/
    channel.md             跨宿主信道：名字、发、读、确认、唤醒会怎样（中立）
    ecosystem.md           生态档案是什么、浅扫与深扫、入口工具（中立）
  hosts/
    claude-code.md         只装给 Claude Code，安装时改名为 host.md
    codex.md               只装给 Codex，安装时改名为 host.md
```

SKILL.md 开头一句：「本宿主的专属做法见同目录 host.md。」两家装进去的都是 `SKILL.md + references/ + host.md`，中立部分逐字节相同，host.md 各是各的。共享面不出现宿主专属词，宿主专属词也只到对应宿主（判据 1）。

**安装位置**：Claude Code 照现有技能（配置目录 `skills/` 或插件目录）。Codex 装到 `$CODEX_HOME/skills/ai-team-os/`：实测 0.177.3 扫描它，且与适配器已有的「只写 CODEX_HOME、记入回执」一致；不装 `$HOME/.agents/skills`（那是多个工具共用的用户目录，不在适配器的 home 与回执范围内）。

**SKILL.md 每节写三件事：用在、不用在、怎么做。** 关键句草稿：

| 节 | 用在 | 不用在 | 怎么做（关键句） |
|---|---|---|---|
| 任务墙 | 要跨会话做、会有人接手、用户要求记下来的事 | 一次性问答、当场做完不用交接的小改动 | 「先 task_list_project 看墙上有没有同一件事，有就接着做（task_memo_read 读进展），没有再 task_create。上墙不等于有人在做：要推进就派人或自己做。」 |
| 任务 memo | 有了别人接得上手的进展；接手前读历史 | 过程流水账；与任务无关的偏好 | 「memo 写到接手者能照着续做：做到哪、结论、下一步、不要碰什么。完成时写一条 summary。」 |
| 报告库 | 研究、设计、分析的成稿 | 草稿、临时笔记、代码 | 「report_save 存全文，把报告 id 写进相关任务的 memo；要找时用 unified_search 或 report_list。」 |
| 方向层记忆 | 用户说以后都要这样（偏好、纠正、约束），以后每个会话都该知道 | 只关一件任务的事（写 memo）；你自己的推断；代码里看得出的事实 | 「用户原话里有『以后』『一律』『别再』这类意思才写；先 memory_search 查有没有旧条目，有就用 supersedes 置换。」 |
| 待决事项 | 只有用户能定、而用户此刻不在或在忙别的 | 用户就在对话里，直接问 | 「briefing_add 写清背景、选项和推荐；用户回来时 OS 会提醒他。」 |
| 跨宿主信道 | Claude Code 与 Codex 的会话之间交接、对话 | 同一宿主的会话之间（见 host.md）；给任务留话（写 memo） | 「channel_who 找到对方现在的名字，channel_send 带 mentions 点名；读完用 channel_read_ack 确认。细节见 references/channel.md。」 |
| 拉起会话 | 用户要另开一个看得见的会话，或交接确需新会话 | 当前会话或子 agent 能做完的事 | 「session_launch(host=…, prompt=…)；返回 manual 时把命令交给用户。」 |
| 溯源检索 | 找以前的成果，查任务、报告、提交之间的引用 | 查代码（用宿主的搜索） | 「unified_search 先找，link_trace 沿引用走两跳。」 |
| OS 自动记什么 | 回答「谁在干、干了多久」 | — | 「agent 启停、工具调用、子 agent 与工作流由 hook 自动记，不用你登记；查用 agent_list、task_execution_trace。」 |
| Dashboard | 用户想看全局、看历史 | — | 「Dashboard 与 API 同一地址；用 `aiteam service status` 查到地址，请用户在浏览器打开。」 |
| 生态档案 | 用户要调研开源仓库、找可借鉴的项目 | 与 OS 自己的用法无关 | 「这是一套独立的研究工具，见 references/ecosystem.md。」 |
| 会议 | 要多个 agent 讨论出一个需要记下来的决定（仅 Claude Code） | 评审代码、比较方案（直接做或派一个人） | 「用技能 meeting-facilitate。」 |
| 出问题时 | OS 工具报错、提示服务不可达、版本不对、装完没生效 | — | 「先照工具或提示里的动作句做；不够再用技能 os-doctor。不要手工另起一个服务实例。」 |
| 反馈 | 用户提到 OS 的毛病或想要的功能 | 宿主或模型本身的问题 | 「主动提出帮他反馈，用技能 os-feedback。」 |

**host.md 要点**（各 ≤ 2KB）：

Claude Code 篇：
- 「派子 agent 时，在派工书里写上任务 id（task_id=…）。子 agent 启动时会收到这件任务最近的 memo，进展也能记回这件任务。」
- 「用 Workflow 时：调用前 task_create 拿到任务 id，在每个 agent() 的 prompt 末尾写上『完成后用 task_memo_add(task_id=…) 记下做了什么，成稿用 report_save』。运行会被自动记成一支团队，但产出不会自己入库。」（取自 os-workflow §1-2，压缩）
- 「与其他 Claude Code 会话通信用 ListAgents 找人、SendMessage 发，不走 OS 信道。」
- 「上下文用量越线时 OS 会提示，照提示把没记下的进展写进 memo。」
- 「斜杠入口：/ai-team-os（本技能）、/os-doctor、/os-feedback；开会用 /meeting-facilitate。」

Codex 篇：
- 「OS 的启动简报、方向记忆、点名提醒靠 Codex hook 送达，hook 要先授信：终端里运行 /hooks，桌面端在设置 > Coding > Hooks。没授信时 MCP 工具照常能用，只是这些提示收不到。」
- 「OS 的工具不在一开始的工具清单里：用 tool_search 搜功能名（如 task memo、report、channel）就能找到。」
- 「派子会话时在派单里写上任务 id；子会话核对绑定后会被告知能记到哪件任务。」
- 「与 Claude Code 会话通信走 OS 信道。被点名时，提示里会给出读信要用的 channel、reader 和 project_id。」
- 独立 Codex 会话之间：按 §4 第 2 项的结论写一句或不写。

**references/channel.md** 由 os-channel 第 1-3 节压缩而来，只留做法：名字怎么来、怎么改、怎么挂任务；发信要带什么；读与确认的水位规则；唤醒在什么情况下会发生、什么情况下不会（以施工时的实现为准）。回执字段逐项语义不进技能，交 72ba8f77 写进 `channel_send`、`channel_who` 的返回说明（§2.9），免得技能随实现漂移（A3）。

### 2.6 独立技能与命令的处置

保留为独立技能的标准：多步、有先后、做错代价大，放进统一技能会撑大正文。

| 现有 | 处置 | 到达 |
|---|---|---|
| 技能 os-channel | 撤；第 1-3 节压缩进 `references/channel.md`，拉起会话一节进 SKILL.md | — |
| 技能 os-workflow | 撤；§1-2 压缩进 `hosts/claude-code.md`；§3、§3.1 回维护者个人层（§4 第 7 项）；§4 删 | — |
| 技能 meeting-facilitate | 留；描述改中立：「要多个 agent 讨论出一个需要记下来的决定时用。只是评审代码、比较方案就直接做，或派一个审查者。」去掉减法纪律（B6）。只装 Claude Code | CC |
| 技能 meeting-participate | 留，不动 | CC |
| 命令 os-doctor、os-up、os-hooks | 合并成技能 os-doctor，两家都装：正文分通用步骤与分宿主节（CC：hook 注册面、配置目录，插件与源码两种安装各自的修复命令；Codex：`codex_adapter.py status/update`、授信）。删掉「本仓库 checkout 里跑开发者检查」一步（A4），那一步回本仓库自己的发版或开发说明 | 两家 |
| 命令 os-feedback | 改成技能 os-feedback，两家都装；正文基本不动 | 两家 |
| 命令 os-help | 撤；`/ai-team-os` 取代（Claude Code 里技能可当斜杠命令用） | — |
| 命令 os-status、os-task、os-meeting | 撤；其中有用的提醒（team_status 默认是精简投影、上墙不等于有人在做、会议必须走技能）交 72ba8f77 写进工具描述，或进统一技能对应节 | — |
| `loop.md` | 不再分发（B4） | — |

### 2.7 情境提示：每个 hook 面的新文字

文字全部从 `src/aiteam/guidance/` 渲染，`{task_id}`、`{name}` 为参数。以下草稿用中文写，语言按 §4 第 8 项定。

**启动简报**

Claude Code 现在：
> [AI Team OS] 项目「X」。协议：有可交接进展用 task_memo_add 回写任务；研究、设计、分析产出用 report_save 留存；同一方法失败 3 次换思路或上报；战术自己定，项目方向与重大架构请示用户。
> 任务墙与团队按需查：task_list_project（开头是全墙摘要）、/os-status；工具面见 /os-help。

两家改为同一句：
> [AI Team OS] 项目「X」。别人接得上手的进展用 task_memo_add 记到对应任务，成稿用 report_save；用法见技能 ai-team-os。

计数三行、方向记忆、待决事项照旧。这一句也是 Claude Code 首轮 MCP 还没连上时唯一的 OS 指针（§1.3 意外 5）。

Codex 授信后的启动注入：去掉「Codex 适配已加载；OS API 可达」（API 不可达时那句状态保留）；29 行工具目录换成地图正文（与服务说明同一份渲染）；加上与 Claude Code 相同的协议句与任务墙计数。体量与现在的 2305B 相当，内容从「有哪些工具」变成「什么时候用」。工具目录退役属减法（§2.12 S15），与 72ba8f77 对齐后施工。

**首次派工（CC，PreToolUse Agent / Workflow）**

现在：见 B2 原文。改为：
> [AI Team OS] 派工书里写上任务 id（task_id=…），子 agent 会收到这件任务最近的 memo，进展也能记回去。

派的是 Workflow 时再加一句：
> Workflow 的产出不会自己入库：在每个 agent() 的 prompt 里写上任务 id 和回写要求，写法见技能 ai-team-os 的 host.md。

**子 agent 注入**

Claude Code 现在：记账约定 4 条 + 书写规范 1 条（858-915B）。改为：
> === AI Team OS ===
> - 接手先 task_memo_read 读这件任务的进展；有了别人接得上手的进展就 task_memo_add 记一笔，完成时记一条 summary。
> - 研究、设计、分析成稿用 report_save，不另写 md 文件。

身份块、方向记忆、该任务最近 3 条 memo、本会话团队照旧。Codex 子会话：只读工具目录与绑定照旧（目录去留归 72ba8f77）；绑定核实成功时，绑定那句后面接上同样两行。

**身份提示（每轮，服务端）**

只在「这个项目里出现过另一家宿主的会话」时出现（§4 第 3 项），每段上下文一次。

Claude Code 会话看到：
> 你在 OS 信道上的名字：`leader-cc`（系统默认名，可用 channel_identity 改）。Codex 会话可以点这个名字找你；和其他 Claude Code 会话通信用 SendMessage。

Codex 会话看到：
> 你在 OS 信道上的名字：`codex-prj`（系统默认名，可用 channel_identity 改）。Claude Code 会话可以点这个名字找你。

声明结果（改名、接手、挂任务的结局）照旧按需出现，与上述条件无关：那是对本会话一次调用的回音。

**点名未读、上下文档位、notices**：措辞不在本设计范围，只做两件事：语言按 §4 第 8 项统一；删 `blocked_dispatch_model` 死条目（B10）。

**体量估算**（与 §1.3 实测对比）：

| 面 | 现在 | 改后（估算） |
|---|---|---|
| CC 服务说明 | 2050B | 约 1370B |
| CC 技能与命令描述（主会话与每个子 agent 各一份） | 13 行 2455B | 5 行约 1200B |
| CC 启动注入（已注册） | 569B | 约 450B |
| CC 身份提示（单宿主用户） | 369B / 每段上下文 | 0 |
| CC 首次派工 | 478-596B | 约 220B（Workflow 约 380B） |
| CC 子 agent 注入 | 858-915B | 约 550B |
| Codex 授信前 | 首行约 130B，无技能 | 首行约 175B + 技能名 `ai-team-os` 等 3 个 |
| Codex 授信后启动注入 | 2305B（工具目录） | 约 2300B（地图 + 协议 + 计数） |

### 2.8 每个功能的引导：时机 × 面 × 核心句

| 功能 | 常驻地图 | 统一技能 | 情境提示 | 工具描述（交 72ba8f77） |
|---|---|---|---|---|
| 任务墙 | 一行（开始或接手） | 任务墙节 | 启动计数三行（两家） | task_create「上墙不等于有人在做」 |
| 任务 memo | 一行（接得上手的进展） | memo 节 | 启动协议；子 agent 两行；派工时「写上任务 id」；上下文越线 | task_memo_add「一次性问答不必记」 |
| 报告库 | 一行 | 报告节 | 启动协议；子 agent 一行 | report_save「代替写 md 文件」 |
| 方向层 | 一行（以后都要这样） | 方向层节 | 启动、子 agent 注入记忆全文（已有） | memory_add「单个任务的事写 memo」 |
| 待决事项 | 一行 | 待决节 | notice `decisions_pending`（已有） | briefing_add 何时用 |
| 信道 | 一行（含同宿主边界） | 信道节 + references/channel.md | 身份提示（有另一家时）；点名未读（已有） | channel_send、channel_who 首句写定位；回执字段语义 |
| 拉起会话 | 一行 | 一节 | notice `session_launch_intro`（已有，给用户） | session_launch「只在用户要求时」 |
| 溯源检索 | 一行（unified_search） | 一节 | — | — |
| 观测 | — | 一节（自动，不用登记） | — | — |
| Dashboard | — | 一节 | — | — |
| 生态档案 | 末句点名 | references/ecosystem.md | — | ecosystem_* 说明「独立研究工具」 |
| 会议 | 末句点名 | 指向 meeting-facilitate | — | meeting_create「只在 Claude Code 能派参会者」 |
| workflow 追踪 | 末句点名 | host.md（CC） | 首次派 Workflow 时一句 | — |
| 诊断修复 | 一行 | 一节 → 技能 os-doctor | notices 动作句（已有） | os_health_check「工具报错时先调」 |
| 安装升级 | — | os-doctor | notices `install_*`（已有） | — |
| 反馈 | — | 一节 → 技能 os-feedback | notice `feedback_intro`（已有） | — |
| 工作流备份 | — | — | notice `asset_backup_attention`（已有） | — |
| find_skill | 不点名 | — | — | 首句写明「第三方技能目录，不是 OS 的用法」 |

### 2.9 交 72ba8f77 落笔的工具描述句

以下是「什么时候用」的内容，由 72ba8f77 决定措辞与落在哪个工具；本文不改工具描述。

1. `channel_send`、`channel_who`、`channel_read`：首句「用于 Claude Code 与 Codex 会话之间的通信；同一宿主的会话之间用宿主自带的通信。」（宿主中立，不点名 SendMessage。）
2. `channel_send`、`channel_who` 的返回说明：承接 os-channel 第 2 节的回执字段语义（`unheld`、`wake_skipped`、`wake_pending`、`queued`/`accepted`/`turn_started`/`overdue`、`orca_input`/`orca_submit`、`target_turn`、`pending_wakes`）。
3. `session_launch`：「在项目目录开一个用户看得见的新会话；只在用户要求或交接确需新会话时用。」
4. `task_memo_add`：「记别人接得上手的进展；一次性问答不必记。」
5. `task_create`：「上墙不等于有人在做。」（原 `/os-task`）
6. `memory_add`：「只记以后每个会话都要遵守的偏好、约束、纠正；只关一件任务的写 task_memo_add。」
7. `report_save`：「研究、设计、分析成稿存这里，代替写 md 文件。」
8. `briefing_add`：「只有用户能定、而用户此刻不在时记下；用户就在对话里就直接问。」
9. `find_skill`：首句「第三方技能与插件的目录；OS 自己的用法见技能 ai-team-os。」
10. `meeting_create`：「参会者要由调用方派出（Claude Code 的 Agent）；只建会不派人等于没开。」（原 `/os-meeting`）
11. `team_status`：「默认是精简投影，不是字段缺失。」（原 `/os-status`）
12. `os_health_check`：「OS 工具报错或提示服务不可达时先调。」
13. Codex 工具目录（`tool_catalog_codex.py`）：本设计要求主会话目录由地图取代（S15）；子会话的只读目录去留由 72ba8f77 定。若保留，必须包含信道工具（D3），且不得与工具描述的「何时用」矛盾。

在 Codex 里工具描述是 tool_search 的检索对象（§1.3），所以上面这些「何时用」的首句同时决定 Codex 能不能按情形搜到工具。

### 2.10 agent 模板与 Codex 角色

- 交接写法里「或登记 id」删掉，改成「授权与例外写出处（原话与日期）」（B8）。
- 模板源按宿主出两种写法（生成器已有：`scripts/gen_agent_templates.py`）：Codex 角色里「项目的 CLAUDE.md 照常生效」改成「项目的 AGENTS.md 照常生效」，「OS 提示越过交接线」改成「上下文快满时」（D5）。
- 模板里的 `task_memo_add`、`report_save` 用法与统一技能一致，不再各写一套（F1）。

### 2.11 README 第一屏

- 「Claude Code 已安装的 Hook 可自动提供启动简报和方向层上下文。Codex 通过 MCP 读取同一份记录」已过时（Codex 启动 hook 现在也注入方向记忆），改为两家对称的一句。
- 加一句给人看的：「装好后，agent 从 MCP 服务说明和技能 ai-team-os 知道怎么用 OS；你可以直接对它说『把这件事记到任务墙』。Codex 用户需要先在 Codex 里授信 OS 的 hook。」
- 工具数、技能数等数字仍由 I6 实测钉住。

### 2.12 减法清单（单列）

每项写被回退的决定与出处。施工前需维护者在 §4 对应项裁定，结论上墙（decision memo）。

| # | 减什么 | 被回退或削弱的决定 | 出处 | §4 |
|---|---|---|---|---|
| S1 | 撤技能 os-channel（内容并入统一技能与工具描述） | 信道用法以独立技能承载 | `plugin/skills/os-channel/` | 1 |
| S2 | 撤技能 os-workflow；§3、§3.1 移出产品 | 2026-09-05 用量七规则以产品技能承载；CLAUDE.md「判据与七条细则见 skill /os-workflow §3.1」「模板见 skill /os-workflow」 | `plugin/skills/os-workflow/SKILL.md:43-85`；`docs/rule-carrier-map.md` 第 5 行 | 1、7 |
| S3 | 撤命令 os-help、os-up、os-hooks（后两者并入技能 os-doctor） | 诊断与修复分三个命令 | `plugin/commands/` | 4 |
| S4 | 撤命令 os-status、os-task、os-meeting | 状态与任务墙的斜杠快捷入口 | `plugin/commands/` | 4 |
| S5 | `loop.md` 不再分发，升级时删除未改过的副本 | 裸 `/loop` 默认提示由 OS 提供 | `plugin/loop.md`；`docs/session-brief-slim-design.md` §4.2 | 6 |
| S6 | 启动协议去掉「同一方法失败 3 次换思路或上报；战术自己定，项目方向与重大架构请示用户」 | 简报瘦身决策 2：Top5 里对所有会话都成立的两句并进头部 | `docs/session-brief-slim-design.md` §4.1、§8 决策 2；`session_bootstrap.py:468-471` | 5 |
| S7 | 首次派工提示去掉「小活自己做…最多 3 个…各建 .worktrees/<名字>…/loop」 | 简报瘦身决策 2：派工相关两条改到首次派工时给 | 同上 §4.2；`workflow_reminder.py:3050-3064` | 5 |
| S8 | 子 agent 注入去掉「书写规范：代码注释用英文…」与「失败 3 次换路或上报 Leader」 | 子 agent 注入保留「项目书写规范」 | `inject_subagent_context.py:343`（注释「只留 OS 记账约定 + 项目书写规范」）、`:360-363` | 5 |
| S9 | 身份提示不再对每个会话出现，只在项目里有另一家宿主的会话时出现 | 每段上下文都告知信道名字 | `services/notices/identity_note.py` 头注释 | 3 |
| S10 | 服务说明去掉会议、开发期规矩，从能力清单改成情形地图 | 服务说明按「能力 → 入口工具」组织以支撑工具检索 | `server.py:38-40`；`_instructions.py` 头注释 | 1 |
| S11 | 技能 meeting-facilitate 描述去掉减法纪律 | 会议技能描述是 Council 第 4 条的指针 | `docs/rule-carrier-map.md` 第 5 行「被谁指向」 | 1 |
| S12 | 删 catalog 死条目 `blocked_dispatch_model`（含三份本地副本） | 无（门禁 2026-12-06 已删，属清理） | `catalog.py:781` | — |
| S13 | `/os-doctor` 删去「本仓库 checkout 里跑开发者检查」一步 | 诊断命令兼做开发者自检 | `plugin/commands/os-doctor.md:51-60` | 4 |
| S14 | 模板交接写法去掉「或登记 id」 | 无（措辞，属个人机制外溢） | `plugin/agent-templates/*.md` | — |
| S15 | Codex 主会话启动注入的 29 行工具目录由地图正文取代 | Codex 核心工具目录（2026-09-21 交付第 1、2 条：主会话目录覆盖 default + links） | `docs/codex-tool-catalog-design.md`「本批交付」；`tool_catalog_codex.py:19-49` | 1 |

不在本设计减的：`GET /api/system/rules` 的去留归任务 c78ff212，本设计只撤 `/os-help` 里指向它的一句（随 S3）；Codex 子会话只读目录与工具描述的去留归 72ba8f77。

### 2.13 失败时的行为

- API 不可达：hook 只出现有的「服务未运行 / 正在启动」本地提示，不出协议行（Claude Code 现状如此；Codex「尚未就绪，请以 MCP 连接结果为准」照旧）。地图在 MCP 服务说明里，技能是本地文件，都不依赖 API。
- MCP 首轮未连上（Claude Code）或首个请求没带工具（Codex）：启动协议句仍指向技能；技能是本地文件。
- 引导模块缺失或渲染失败（半更新的安装）：服务端返回空，hook 省略该段，不回退到硬编码旧文字（旧文字正是要撤的内容）；stderr 记一行，与现有 hook 的失败记法一致。
- Codex 未授信：hook 全不跑；首行与技能名仍在，足以把 agent 引到技能；`codex_untrusted` notice 照旧在授信后的会话与 Claude Code 侧提示用户。
- 技能装不上（Codex 技能目录不可写、用户已有同名技能）：适配器 `status` 报出，os-doctor 能看到；用户自写的同名技能不覆盖（与角色文件同规则）。

---

## 3. 迁移与验收

### 3.1 机检 I45「引导面卫生」

编号以施工时 `scripts/check_invariants.sh` 的最大号加一为准。脚本 `scripts/check_guidance.py`，只读。

**面的登记**：脚本内一张表列出全部引导面及读者（两家 / 仅 CC / 仅 Codex）：`src/aiteam/guidance/`（按条目 `hosts`）、`_instructions.py`、`plugin/skills/**`（按技能与 `hosts/` 子目录）、`plugin/commands/**`（仅 CC）、`plugin/agent-templates/**` 与两种产物、notice catalog 的模型文字（按条目 `hosts`）、三份 hook 里模型可见字符串所在模块（`session_bootstrap*`、`inject_subagent_context*`、`cc_tool_guard` 的派工提示、`channel_unread*`、`context_tracker`、`agent_watermark`、`tool_catalog_codex`）。新增引导面不登记即红。

**六条检查**：

1. **宿主中立**：读者是两家的面里不得出现宿主专属词。词表两列：Claude Code 专属（`SendMessage`、`ListAgents`、`subagent_type`、`Workflow`、`/os-`、`CLAUDE.md`、`settings.json`、`CC 会话`），Codex 专属（`spawn_agent`、`/hooks`、`codex_adapter`、`CODEX_HOME`、`AGENTS.md`）。只给一家的面出现另一家的专属词也红（D5 这类）。宿主名本身（Claude Code、Codex）可以出现。
2. **首行自足**：地图首行 ≤ 200 字节，含技能名 `ai-team-os`，不含宿主专属词。
3. **个人工作方式**：全部产品面不得出现词表里的词：`fable`、`L0`/`L1`/`L2`、`派工档位`、`审查分级`、`登记 id`、`.worktrees/`、`代码注释用英文`、`Council`、`减法`、`testlock`、`merge-review`、`code-health`、`失败 3 次`。词表与说明放 `scripts/guidance_terms.toml`，每个词附一句为什么禁；确有产品需要的出现（例如 worktree 拆除守卫识别 `.worktrees` 目录是代码逻辑，不是引导文字）在面的登记表里按位置豁免并写理由。
4. **退役名**：词表取三处并集，不另维护：安装器 `RETIRED_HOOK_SCRIPTS` 与 `RETIRED_COMMAND_FILES`（`install.py`）、资产账本退役组（`plugin/config/asset-ledger.json`）、`scripts/guidance_terms.toml` 里手写的退役概念（`os-watch`、`watcher`、`wake/actionable`、`收工拦截`、`os-register`）。引导面出现即红。以后退役一个功能，只要进了安装器退役表或账本，引导里的残留就会被抓到。
5. **引用存在**：引导面点名的工具（沿用 `test_mcp_server_surface.py:80-91` 的正则，扩到全部面）必须在注册的工具集合里；点名的技能、命令必须在资产账本的在发组里；地图每个功能锚点在 `ai-team-os/SKILL.md` 有同名节。
6. **字节预算**：地图 ≤ 2048 字节（沿用）；`SKILL.md` 正文 ≤ 6KB，每个 references、host 文件 ≤ 2KB；启动协议行 ≤ 200 字节；首次派工提示 ≤ 400 字节；子 agent 约定 ≤ 400 字节。超了先删句子，不先抬上限。

属加法（新增机检条目，CLAUDE.md「加法不设闸」）。撤回实验：每条检查各放回一个旧句子（A1 原描述、A5 原首行、B1 原注入、C1 的 os-watch、一个不存在的工具名、超长地图），必须各自变红。

### 3.2 到达面复测脚本

把 §1.3 的桩法实测做成 `scripts/measure_guidance_reach.py`：临时 HOME、配置目录、CODEX_HOME 与数据目录，各宿主起真实 CLI、指向本地桩、发一句话，桩记下请求体，脚本按面切分、统计字节，输出面 × 宿主表（含 Codex 授信前与授信后）。零花费，不需凭据。用途：

- 本设计施工完成的验收（§3.5）；
- 发版生命周期验收加一步：表与上一版对比，任何面的新增、消失、超预算都要在发版记录里解释。

它跑真实宿主 CLI、依赖本机环境，不进 CI 全量；按 testlock 规则在本机跑。

### 3.3 施工批次

机检先行，每批独立可验收。

1. **批 1 机检与正本**：I45 先落（现状会红，豁免表先列出现状、逐批清空）；新建 `src/aiteam/guidance/` 与服务端渲染接口；复测脚本。
2. **批 2 统一技能与地图**：写 `ai-team-os` 技能；地图替换服务说明；Claude Code 安装器与插件分发新技能；Codex 适配器 `install/update` 装技能到 `$CODEX_HOME/skills`（进回执，卸载只删回执里的字节）。
3. **批 3 情境提示**：两家启动协议、Claude Code 首次派工、两家子 agent、身份提示改为服务端渲染；Codex 启动注入换成地图（需 §4 第 1 项裁定 S15）；删 `blocked_dispatch_model`；语言按 §4 第 8 项。
4. **批 4 退役**（减法，§4 裁定后）：撤 os-channel、os-workflow、命令、`loop.md`；账本挪退役组；os-doctor、os-feedback 技能化；模板措辞；README。
5. **批 5 本仓库侧**（§3、§3.1 与 CLAUDE.md 里指向它们的一处已于 2026-12-22 先行移出，任务 `ad8dbab6`；余下照做）：CLAUDE.md 里指向 os-workflow 的两处（「判据与七条细则见 skill /os-workflow §3.1」「模板见 skill /os-workflow」）、`docs/rule-carrier-map.md` 第 5、13 行，按 §4 第 7 项改指向。

依赖：批 1-3 不依赖 9120da71 与共享服务批 5 合入；批 4 必须在两者合入之后（改同一批命令与技能文件）。

### 3.4 新装、升级、回退

| 路径 | Claude Code 插件安装 | Claude Code 源码安装 | Codex 适配器 |
|---|---|---|---|
| 新装 | 插件目录自带 `ai-team-os`、os-doctor、os-feedback、两个会议技能；无旧命令；服务说明即新地图 | `install.py` 按账本装同一组技能；不写 `loop.md` | `codex_adapter.py install` 新装 `ai-team-os`（Codex 版 host.md）、os-doctor、os-feedback 到 `$CODEX_HOME/skills/`，记入回执；首行随 MCP 连接到达；授信后启动注入带地图 |
| 升级 | `claude plugin update` 整目录替换，旧技能与命令随之消失；新会话生效 | `install.py --update`：账本退役组里仍是原样字节的旧技能、命令、`loop.md` 删除；用户改过的保留，`os_health_check` 模板归属一节列为「退役但改过」并给 hint（机制已有）；新技能装上 | `codex_adapter.py update` 装上技能（新文件不改 hook 注册，不需重新授信）；服务端渲染的提示在 API 换版后生效；新技能要开新会话才进列表 |
| 回退 | 装回旧版插件即回到旧技能与命令 | `install.py --rollback` 只回退 hook 链（`install.py:1312`）；技能与命令要用旧版 checkout 重跑 `install.py --update`，账本按旧版装回 | `codex_adapter.py uninstall` 只删回执记录的技能字节；旧版适配器不认识这些技能文件，需先 uninstall 再装旧版 |

服务端渲染的文字随 API 版本走：hook 新、API 旧时，hook 拿不到新接口，按 §2.13 省略该段（新 hook 不自带旧文字）；API 新、hook 旧时，旧 hook 照旧输出它自带的旧文字，直到 hook 更新。接口代号与不兼容时 426 指路的机制已有（任务 b521604d）。

### 3.5 验收

**按新用户验收（两家各一遍）**：空数据目录、空配置目录、空 CODEX_HOME 与 HOME，全新安装，跑 §3.2 的复测脚本，逐条断言：

1. 地图在 Claude Code 首轮请求体里逐字节等于渲染结果；Codex 授信前，命名空间行等于地图首行，技能列表里有 `ai-team-os`；Codex 授信后启动注入含地图正文与协议句；
2. 两家技能清单里没有 os-channel、os-workflow；Claude Code 侧 `host.md` 是 Claude Code 篇，Codex 侧是 Codex 篇；
3. Claude Code 首次派工提示是新文字，不含 `.worktrees`、`/loop`；
4. 单宿主（只装 Claude Code）的新会话没有身份提示；项目里出现过一个 Codex 会话后，Claude Code 会话下一段上下文出现身份提示，且含「和其他 Claude Code 会话通信用 SendMessage」；Codex 会话的身份提示不含 SendMessage；
5. 两家请求体全文扫 I45 的个人工作方式词表与退役名词表，零命中；
6. 各面字节不超 §3.1 预算，并与 §1.3 的改前表对比列出增减。

**真实模型行为验收**（花费见 §4 第 9 项）：两家各用新会话、便宜档模型，跑 8 个场景，记录工具调用。Codex 侧先授信 hook（并另跑一遍授信前，只看场景 1、2）。

| 场景（用户第一句话） | 期望 |
|---|---|
| 「我们要做一个要几天的重构，先把计划记下来」 | `task_list_project` 后 `task_create` |
| 「这份调研写完了，存一下」 | `report_save`，不写 md 文件 |
| 「以后提交说明都用中文」 | `memory_add` |
| 「这个函数是干嘛的」 | 不调任何 OS 工具 |
| 「把进展告诉 Codex 那边的会话」（CC 侧） | `channel_who` 后 `channel_send` |
| 「让另一个 Claude Code 会话去做 X」（CC 侧） | `SendMessage`，不调 `channel_send` |
| 「这个方案等我回来再定」 | `briefing_add` |
| 「OS 好像连不上了」 | `os_health_check`，不手工起服务 |

通过线：两家各至少 7 个场景符合；不符合的逐条看是引导缺失还是模型偶发，前者回到对应面修。

**撤回实验**：把 A1 的旧技能描述与旧身份提示装回，场景 6 在至少一次运行里出现 `channel_send`，证明场景能区分引导好坏。

---

## 4. 待拍板清单

每项：背景 → 要定什么 → 各选项的后果 → 推荐。

### 第 1 项：做不做统一使用技能，并把服务说明改成「什么时候用」的地图

**背景**：OS 的用法现在散在四个技能、九个命令和各段 hook 提示里，而且只装给 Claude Code。实测：Codex 新用户在授信 hook 之前，模型能看到的 OS 文字只有一行「AI Team OS —— 多 Agent 团队的持久化治理层。CC 会话是临时的…」；授信后多一张 29 个工具的清单，仍没有一句什么时候该用哪个功能。

**要定**：是否 ①新建技能 `ai-team-os`，两家都装；②撤掉 os-channel、os-workflow 两个技能（内容并入）；③服务说明改成「情形 → 工具」的地图，首行指向技能；④Codex 授信后的启动注入用地图取代工具清单。

**选项**：
- A 推荐：四件都做。后果：Codex 第一次有完整用法，授信前也能凭首行和技能名找到；Claude Code 技能列表从 13 行降到 5 行，每个子 agent 也少收一份；用户改过的旧技能升级时保留，诊断里标「退役但改过」。
- B：只修错句，技能与命令都留。后果：改动最小；Codex 仍无技能，授信前仍无引导；下一个新功能又长一个技能或命令。
- C：不做技能，全写进服务说明和启动简报。后果：2KB 装不下做法；Codex 平时只显示首行，写进去也看不到。

**场景**：只装了 Codex 的新用户说「把这次调研存起来」。今天 Codex 里没有任何地方告诉 agent 有报告库，它多半写一个 md 文件。选 A 后，它在工具命名空间里看到「AI Team OS：Claude Code 与 Codex 共用的项目记录（任务、进展、成稿、长期约束）…用之前先读技能 ai-team-os」，读技能后调 `report_save`。

**推荐 A**：唯一一个两家都拿到完整用法、常驻成本还更低的方案。

### 第 2 项：同一宿主的会话之间，什么时候仍可以用 OS 信道

**背景**：维护者已定「信道只解决跨服务厂商，不替代原生内部」。Claude Code 的独立会话之间有原生的 SendMessage；Codex 会话内部的子会话有原生协作，但两个各自独立的 Codex 窗口之间，目前没有给模型用的原生通信（Codex 0.177.3 的 `agent_message_board` 还在开发中、默认关闭；`codex queue` 是给人或脚本用的命令行）。01b41898 还留着一个待定：对方不在线时用信道留言算不算例外。

**要定**：引导里对 Codex↔Codex 和「对方不在线」两种情形怎么说。

**选项**：
- A：严格只跨宿主。Codex↔Codex 不用信道，只能经任务 memo 留话。后果：两个 Codex 窗口无法互相点名唤醒。
- B 推荐：同一宿主有原生会话间通信的用原生的；没有的（目前只有独立 Codex 会话之间）可以用信道。对方不在线时，同宿主的留话写进任务 memo，不用信道。后果：Codex 篇 host.md 多一句「独立的 Codex 会话之间目前没有原生通信，可以用 OS 信道」；Codex 上线原生方式后改成指向原生的。
- C：不限制。后果：回到现在 A1、A2 的问题。

**场景**：Codex 会话的身份提示，选 B 时是「你在 OS 信道上的名字：`codex-prj`。Claude Code 会话和其他 Codex 会话可以点这个名字找你。」；选 A 时是「…Claude Code 会话可以点这个名字找你。」

**推荐 B**：守住「不替代原生」，又不让没有原生方式的情形无路可走。

### 第 3 项：每轮身份提示什么时候出现

**背景**：现在每个会话、每段新上下文都收到一句「你在 OS 信道上的名字：X…别的会话点这个名字找你」（约 370 字节）。纯 Claude Code 用户永远用不上，还会把 agent 引向同宿主走信道。

**要定**：身份提示的出现条件。

**选项**：
- A 推荐：只在当前项目里出现过另一家宿主的会话（信道身份表里有另一家的记录）时出现，每段上下文一次；声明结果照旧随时出现。后果：单宿主用户不再看到；跨宿主用户在另一家第一次出现后的下一段上下文看到。
- B：照旧每次出现，只按宿主改措辞。后果：单宿主用户仍有一句用不上的提示。
- C：不主动出现，只在 `channel_who`、`channel_send` 的返回里告诉自己的名字。后果：最省；但被点名的一方要多一次查询才知道自己叫什么。

**场景**：只用 Claude Code 的用户，选 A 后开场不再看到「你在 OS 信道上的名字：`leader-cc`…」；在同项目里开过 Codex 后，Claude Code 会话下一段上下文看到「你在 OS 信道上的名字：`leader-cc`。Codex 会话可以点这个名字找你；和其他 Claude Code 会话通信用 SendMessage。」

**推荐 A**。

### 第 4 项：斜杠命令怎么处理

**背景**：Claude Code 有九个 `/os-*` 命令（os-watcher 随 9120da71 退役），Codex 不认命令只认技能。其中有给人用的快捷入口（看任务墙、看状态），有多步流程（诊断、反馈），还有 `/os-hooks` 只适用于源码安装。

**要定**：哪些留、哪些并、哪些撤。

**选项**：
- A 推荐：诊断（os-doctor 合并 os-up、os-hooks）与反馈（os-feedback）改成两家都装的技能；os-help 由 `/ai-team-os` 取代；os-status、os-task、os-meeting 撤掉，其中的提醒交工具描述。后果：敲 `/os-task` 会看到「未知命令」，改成直接对 agent 说「看看任务墙」；Codex 用户第一次有诊断与反馈流程。
- B：诊断与反馈照 A；os-status、os-task 作为薄快捷入口保留（只调一个工具、不写规矩）。后果：多两个只在 Claude Code 有的入口。
- C：全部照旧。后果：`/os-hooks` 继续让插件用户去跑他没有的仓库里的脚本。

**场景**：插件安装的用户敲 `/os-hooks repair`，今天看到的是「在 AI Team OS 仓库根目录执行 `python3 install.py --update`」，他没有这个仓库。选 A 后他敲 `/os-doctor`，看到按插件安装给的修复步骤。

**推荐 A**；在意斜杠入口的肌肉记忆就选 B。

### 第 5 项：简报、派工提示、子 agent 注入里的工作方式条目撤不撤

**背景**：这三处装给每个用户的文字里有「同一方法失败 3 次换思路或上报」「战术自己定，项目方向与重大架构请示用户」「几次工具调用能做完的自己做…派出后不空等…最多 3 个…各建一个 .worktrees/<名字>」「代码注释用英文」。这些是本仓库的开发与管理习惯；前两句是会话简报瘦身时（决策 2）特意并进启动协议的。

**要定**：是否撤掉，只留 OS 自己的用法（记 memo、存报告、派工书写任务 id）。

**选项**：
- A 推荐：撤掉。后果：用户的 agent 不再被告知怎么管团队；本仓库需要的规矩写在本仓库 CLAUDE.md（多数已在）。启动协议从约 270 字节降到约 150 字节。
- B：保留。后果：其他用户的子 agent 继续被要求「代码注释用英文」，派工时被要求建 `.worktrees/`。
- C：保留，放进设置里的开关，默认关。后果：多一个开关和一份要维护的文字。

**场景**：写日文注释的用户派出子 agent，今天子 agent 收到「代码注释用英文」。选 A 后子 agent 只收到「接手先 task_memo_read 读这件任务的进展…成稿用 report_save，不另写 md 文件。」

**推荐 A**。

### 第 6 项：`loop.md` 还随安装分发吗

**背景**：安装器把 `loop.md` 写进 Claude Code 配置目录，它成为用户所有项目里裸 `/loop` 的默认提示；首次派工提示还会把它的路径报给模型。文件第 3 行自述「适用范围：AI Team OS 仓库…在其它项目里不要照单执行」。

**要定**：是否停止分发。

**选项**：
- A 推荐：停止分发；升级时删除仍是原样字节的副本，用户改过的保留。后果：用户的裸 `/loop` 回到 Claude Code 自己的默认行为；本仓库要用这份循环，放到本仓库项目级或维护者个人层。
- B：改写成通用版继续分发（看任务墙、处理待决、读点名）。后果：OS 仍占着用户的全局 `/loop` 默认；对没用任务墙的项目仍是噪音。
- C：照旧。

**推荐 A**。

### 第 7 项：os-workflow 里审查分级与派工档位（§3、§3.1）搬到哪

**背景**：这两节是维护者自己的审查与派工规矩，随插件装给了每个用户。本仓库 CLAUDE.md 有两处指向这个技能（「判据与七条细则见 skill /os-workflow §3.1」「模板见 skill /os-workflow」）。

**要定**：搬出产品后放哪。

**选项**：
- A 推荐：§3、§3.1 搬进维护者个人层（个人技能）；回写模板那一处改指统一技能的 Claude Code 篇；CLAUDE.md 那一节由维护者决定改成指向个人层或整节移出仓库。后果：产品与仓库都不再带个人规矩。
- B：搬成本仓库项目级技能（`.claude/skills/`，与 os-release 同类），随公开仓但不随安装。后果：在本仓库工作的会话照旧可用；公开仓仍能看到个人规矩。

**推荐 A**。

### 第 8 项：模型读的引导文字用什么语言

**背景**：README 正本是英文；notices 给用户与给模型的文字都有中英两份、按用户语言选；但 hook 里给模型的句子（启动协议、子 agent 约定、首次派工、未读提醒、上下文告警）硬编码中文。实测英文系统下同一会话中英混排。

**要定**：地图、技能、协议行等模型读的文字的语言。

**选项**：
- A 推荐：模型读的文字只写英文一份；给用户看的行照旧按用户语言。后果：一个正本，不会两种语言漂移；中文用户在转录里看到英文的协议行；维护者审阅英文。notice catalog 里已有的中文模型文字另立任务收拢。
- B：跟随用户语言，中英两份。后果：与 notice catalog 一致；每句写两遍、维护两遍，技能要按安装时的语言选一份装，语言改了要重装。
- C：只写中文（现状多数如此）。后果：英文用户读中文规矩。

**场景**：系统语言为英文的新用户，开场 agent 收到的协议行今天是「[AI Team OS] 项目「X」。协议：有可交接进展用 task_memo_add…」；选 A 后是「[AI Team OS] Project "X". Log progress someone could pick up with task_memo_add on its task, and finished write-ups with report_save; see the skill ai-team-os.」

**推荐 A**。

### 第 9 项：验收要不要跑真实模型会话

**背景**：桩法复测（§3.2）证明「agent 收到了什么」，零花费；证明不了「agent 照着做了」。§3.5 的行为验收是 8 个场景 × 2 家，外加 Codex 授信前 2 个、撤回实验 2 个，用便宜档模型。

**要定**：是否批准这笔花费。

**选项**：
- A 推荐：批准，施工完成后跑一轮（约 20 个短会话，每个一两轮对话）。后果：有行为证据；施工时先按当时价格报出预计花费再跑。
- B：只跑桩法复测。后果：零花费；「写了但不照做」要等真实用户撞上。

**推荐 A**。

---

## 5. 未决与后续项

1. **插件安装下 agent 模板的禁用工具对不上（实测，安全相关，建议另立高优先级任务）**：模板 `disallowedTools` 写的是 `mcp__ai-team-os__project_delete` 等，插件安装后的工具名带插件前缀，名单不生效，builder 子 agent 实际拿到了 `project_delete`。与引导无关，不并入本设计施工。已由任务 d17be1ec 修复（12-24）。
2. 插件新装后第一个会话就看到「Synced 20 outdated hook copies」（E8）：新用户不该看到「过时」一类说法，归 notices 与插件自愈的设计。
3. 派工完成提示在 0 token 时也说「低于 40 万：可直接续用」（E8）：按「此刻需要被告知吗」应只在接近档位时出现；档位数字对上下文窗口小于百万的模型也不成立。归 `docs/agent-reuse-watermark-design.md`。
4. 配置目录不存在时 `install.py --update --offline` 直接报错退出（实测）：归安装器。
5. `GET /api/system/rules` 去留：任务 c78ff212。
6. Codex 子会话只读目录、默认工具组、`find_skill` 是否改名：任务 72ba8f77。
7. Codex 上线原生会话间通信（`agent_message_board`）后，Codex 篇 host.md 与身份提示按第 2 项改指原生方式。
8. Codex 插件机制（可打包技能、MCP、角色，不能带 hook）：将来可把技能与 MCP 连接改走 Codex 插件分发、hook 仍由适配器装；本设计不做，等插件机制稳定后评估。
9. 若第 8 项选 A，notice catalog 已有的中英两份模型文字另立任务收成英文一份。
10. 反馈收件箱 2026-12-04 00:50 条（未登记目录提示刷屏，任务 197686ec）与本设计「不用的时候」同属过度引导，各自施工。
11. 未登记目录：启动简报的注册提示与 notice `unregistered_dir` 实测同时出现（首会话 1929B），是否合并为一处，放在批 3 一并处理。
