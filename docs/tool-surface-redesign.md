# MCP 工具面整改设计

> 状态：第 1–7 项已定（维护者 12-14 裁定，任务 72ba8f77：第 4、5、7 项见 memo dc2c7091，第 6 项见 memo 2eecb1e5，第 1–3 项见 memo fce7e790）；第 8 项（验收窗口）待拍板｜2026-12-14（本机日期）｜任务 72ba8f77｜底座 90832aa8
> 范围：工具集合、合并与拆分、命名、参数、返回、报错、新用户默认给哪些工具，以及核心工具描述的定稿。
> 不在范围：什么时候用哪个功能、写在哪个面（MCP 服务说明、hook 注入、技能、命令、Codex 的 AGENTS.md 开头），归使用引导设计（任务 33b6f175）。两边的接口见 §3.10。
> 原始数据、实测请求体与脚本存在维护者本机的维护目录（不入库）；本文的数字都能用附录 B 的方法复现。

## 0. 一页结论

**现在的样子**

- 共 127 个工具，分属 20 个模块、19 个组。不设 `AITEAM_TOOLSETS` 时全部注册（`src/aiteam/mcp/tools/toolsets.py:232`）。
- 调用记录：07-06 起 45,580 次 OS 工具调用，覆盖 OS 开发之外的 6 个项目。26 个工具占全部调用的 99%；52 个工具一次调用记录都没有，其中 32 个是生态研究工具（§2.3）。
- 两家宿主自己就在做渐进式加载（§2.2.1）：
  - Claude Code 默认开着工具检索，开局只给模型看工具名，要用时再取定义；
  - Codex 用内置目录里的模型时，开局连名字都不给，模型用 tool_search 按描述搜。
  - 这种情况下，全部 127 个工具比 `AITEAM_TOOLSETS=default` 的 30 个只多约 3,800 字（实测，§2.2）。
- 宿主把全部工具预先放进每次请求时，每次多约 13 万字（约 3.3 万 token）。这些情形是：
  - Claude Code 关掉检索、网关拒收检索、模型太旧；
  - Codex 用目录外的模型名。

  它们都来自用户自己的配置（§2.2.1）。
- 会话中途增减工具（MCP 的 list_changed），两家宿主的支持程度不同（实测，§2.2.2）：
  - Claude Code 默认支持；
  - Codex 0.177.3 默认不支持，要打开一个还在开发中的开关。
- 业界做法（§1.3）：
  - 渐进式加载交给宿主；
  - 服务端动态开组的做法，GitHub 试过，2026-05 删掉了；
  - 静态选组（命令行参数、环境变量、请求头）给部署方裁剪用。
- 工具本身的缺陷，逐个工具过审查五问（§2.5）：
  - 455 个参数只有 7 个是枚举；
  - `sender`、`reader`、`author` 要模型自己填，其实两家宿主的调用里，服务端都认得出调用者；
  - 写工具回显调用方刚交的内容，`channel_send` 回执的中位数是 886 字；
  - 任务写工具被安全策略拒绝时，丢掉了是哪个字段被拒（`task.py:40`）；
  - 查不到 id 时，不说这个 id 其实是什么对象；
  - 27 个共享描述点名某家宿主；
  - `memory_add` 用 17 处加重，弥补 `scope="global"` 这个缺省值带来的风险。

**结论（第 1–7 项已定）**

1. **默认怎么给**：全部注册（退役后 114 个），由宿主按需加载，常用的几个照旧开局常驻（第 1 项）。
2. **宿主把全部工具预先放进请求的情形**：属于用户自己的配置，OS 不另做兜底（第 2 项）。
3. **`AITEAM_TOOLSETS` 与老用户**：
   - `AITEAM_TOOLSETS` 的取值、组名和 `default` 的组成规则都不变；
   - 老用户升级后什么都不用改，也没有升级提示（第 3 项）。
4. **合并与退役**：合并 7 处、拆分 1 处，当场撤掉 9 个旧名，调用旧名时报错指向新名（第 4 项）；7 个零调用工具退役（第 5 项）（§3.3、§5）。
5. **跨项目搜索**：`unified_search` 默认只搜本项目，要跨项目时显式传 `all_projects=true`（第 6 项）。
6. **五套规则**：命名、参数、返回、报错、描述各统一一套（§3.4–3.8）。描述统一用英文（第 7 项）。27 个高频工具（下称「核心」）的描述在本文定稿。
7. **机检**：新增一条，防止 OS 自己的提示点名不存在的工具，也防止描述再走样（§4.5）。

**待拍板（§6）**：第 8 项，验收时请维护者开哪几个窗口。

## 1. 评判规则

### 1.1 通用规则（本文自述）

工具是给模型用的接口。模型只看得到名称、描述、参数结构和返回内容，所以按五步检查：

1. **工具面**：
   - 按用户要完成的事划分，一件事一个工具。
   - 总是前后连着调用的几步并成一个。同一对象的几种操作，参数大体相同时，并成一个工具加一个动作参数。
   - 任意两个工具的用途要能用一句话分清。
   - 起步时工具数越少越好，个位数到十几个最理想；过了几十个就该靠检索与延迟加载，不能全部常驻。
2. **参数**：
   - 只留模型才知道的参数。会话归属、调用者身份、上一步的结果，由程序带上。
   - 取值有限的用枚举，互斥的选项合成一个枚举。
   - 列表就声明成数组，结构就声明成对象。上限和必填写进结构，由接口校验。
   - 拿掉描述只看名字和类型，也该猜得出每个参数填什么。
3. **描述**：
   - 写给没有背景的新同事看：做什么、什么时候用、什么时候用不上、每个参数的含义、限制、返回什么和不返回什么。
   - 语气平实。加重只留给会造成损失的硬约束。
   - 不写对话该怎么进行，不写改版经过，不写内部设施名。
4. **返回**：
   - 只返回下一步用得上的内容。
   - 结果可能很长时，默认就分页或截断，并说明怎么拿到其余部分。
   - 报错写成照着就能改的话：哪个参数、哪里不对、该怎么写。
5. **验证**：用接近实际的多步任务跑，读完整记录，记次数、字数、报错数；留几道题不参与调参，改完用它们复核。

审查现有工具时，每个工具回答五个问题，答「是」就是要改的地方：

- Q1 有没有模型在填、程序其实已经知道的参数？
- Q2 有没有靠描述文字约束、本可以用类型或枚举约束的取值？
- Q3 描述有没有和服务说明、别的工具或参数结构重复？
- Q4 返回里有没有下一步用不上的内容？
- Q5 描述里有没有指挥对话流程的句子、加重语气，或程序并不执行的限制？

### 1.2 落到 OS 时补的四条

- **R-A 合并不跨权限类别**：只读、写、破坏性三类不并进同一个工具。理由如下：
  - MCP 的行为注解（只读、破坏性）是按工具声明的；
  - 宿主的权限放行也是按工具名记的；
  - OS 的只读档 `AITEAM_READONLY` 是按工具剔除的。

  比如 `os_health_check` 和 `os_restart_api` 不合并。
- **R-B 工具名是稳定契约**：下面这些都记着工具名：
  - 用户的权限放行规则；
  - agent 模板的 `disallowedTools`；
  - Codex 的 `enabled_tools`；
  - 调用台账与 alwaysLoad 统计。

  所以只在合并，或名字本身误导时才改名。宿主只让模型调用列表里有的工具，藏起来的别名对模型没用，所以不靠别名兼容（§3.4）。
- **R-C OS 自己点名的工具必须存在**：hook 注入、通知、开场简报、服务说明、Codex 短目录、技能、命令里叫模型去调用的工具，必须是注册了的现名。合并撤掉旧名之后，这一条保证没有提示还指向旧名。用户用 `AITEAM_TOOLSETS` 只注册了部分组时，提示可能点到没注册的工具，这与今天相同（§2.4、§7）。
- **R-D 共享描述宿主中立**：两家都看得到的描述不点任何一家的名字。只有参数取值本身就是宿主名时（如 `session_launch.host`）才出现。

### 1.3 外部对照

| 做法 | 出处 | 本文怎么用 |
|---|---|---|
| 渐进式加载由宿主来做：开局只给工具名（或连名字都不给），模型按需检索、取定义 | Claude Code 文档「Scale with MCP tool search」：「Only tool names and server instructions load at session start」，默认开启（code.claude.com/docs/en/mcp）；Codex 0.177.3 源码：模型目录标了 `supports_search_tool` 的模型把 MCP 工具全部延迟（`codex-rs/core/src/tools/spec_plan.rs:371`） | 全部工具注册，由宿主按需加载（§3.2，第 1 项已定） |
| 最常用的 3–5 个工具不延迟加载，其余延迟 | Anthropic「Tool search tool」文档（platform.claude.com/docs/en/agents-and-tools/tool-use/tool-search-tool） | 沿用现有 alwaysLoad（P1，≤5 个），不改 |
| 服务端动态开组（`enable_toolset` 一类元工具加 list_changed）试过之后撤掉了 | GitHub MCP Server 的 `--dynamic-toolsets` 一直是本地专用的 beta，从未在远端服务提供；2026-05-20 的 PR #2512 把它与三个元工具一并删除，理由是「local-only」且复杂度高（github.com/github/github-mcp-server/pull/2512） | 不做服务端动态开组的依据之一（§3.2） |
| 静态选组是给部署方裁剪用的：本地用命令行参数或环境变量，远端用请求头或 URL 路径；客户端侧有允许与拒绝名单 | GitHub MCP Server：默认 `context`、`repos`、`issues`、`pull_requests`、`users` 五组，本地 `--toolsets` / `GITHUB_TOOLSETS`，远端 `X-MCP-Toolsets` 请求头或 `/x/{toolset}` 路径（docs/server-configuration.md）；Codex 的 `[mcp_servers.<名>]` 有 `enabled`、`enabled_tools`、`disabled_tools`（learn.chatgpt.com/docs/extend/mcp） | `AITEAM_TOOLSETS` 维持现状，作部署方裁剪用（第 3 项已定） |
| 单次请求的工具数有硬上限，超过阈值由宿主自动分组 | VS Code 文档「Use tools in chat」：一次请求最多 128 个工具，可用 `github.copilot.chat.virtualTools.threshold` 自动管理大工具集（code.visualstudio.com/docs/copilot/chat/chat-tools） | 说明「宿主负责渐进」是普遍做法；OS 全部注册后仍远低于 128 |
| 工具多了之后选择准确率下降，用检索与延迟加载 | Anthropic tool search 文档（30–50 个工具后退化，已在 docs/tool-loading-design.md §3 记录） | 靠宿主检索；描述第一句写检索词（§3.8） |
| 开局可用函数少于 20 个；不让模型填程序已知的参数；用枚举排除非法取值 | OpenAI Function calling 指南「Best practices for defining functions」 | §3.5 参数规则 |
| 合并多步操作、名称加前缀分组、可选详略、报错可照改 | Anthropic「Writing effective tools for agents」（2025-09-11） | §3.3、§3.6、§3.7 |
| 行为注解只是提示；工具执行失败放进结果并标 `isError` | MCP 规范 2025-06-18 Tools 一节 | 注解沿用现有 `WRITE_TOOLS`；`isError` 列为后续项（§7） |
| CC 自 2.1.304 起在自定义 ANTHROPIC_BASE_URL 下也默认开工具检索，2.1.305 起网关回 400/422 时去掉检索重发 | code.claude.com/docs/en/mcp（实测与文档一致，§2.2） | 说明退回全量的情形真实存在；它们属于用户配置，OS 不处理（第 2 项已定） |

## 2. 现状与证据

### 2.1 工具总量与分组

工具清单用注册循环本身导出：在空的临时数据目录里调用 `register_all` 加 `list_tools`，再用 JSON 序列化定义。调用次数来自 `agent_activities` 表（取法见 §2.3）。

| 现组 | 工具数 | 定义字符 | 在 default 档 | 全部调用 | 近 90 天 | 零调用工具 | 末次调用 |
|---|---:|---:|---|---:|---:|---:|---|
| task | 9 | 15,653 | 是 | 26,067 | 17,246 | 0 | 12-15 |
| channels | 8 | 11,753 | 否 | 9,859 | 9,182 | 1 | 12-15 |
| reports | 3 | 2,714 | 是 | 3,707 | 2,100 | 0 | 12-15 |
| links | 3 | 2,985 | 否 | 864 | 774 | 0 | 12-14 |
| infra | 8 | 9,270 | 是 | 862 | 570 | 2 | 12-15 |
| memory | 6 | 9,641 | 是 | 383 | 164 | 0 | 12-15 |
| agent | 6 | 8,816 | 否 | 94 | 41 | 2 | 12-07 |
| ecosystem | 42 | 46,631 | 否 | 74 | 10 | 32 | 11-28 |
| meeting | 10 | 11,785 | 否 | 68 | 0 | 3 | 09-14 |
| project | 6 | 4,532 | 否 | 43 | 25 | 1 | 12-15 |
| team | 2 | 2,502 | 是 | 31 | 4 | 0 | 10-30 |
| briefing | 4 | 3,940 | 否 | 27 | 10 | 1 | 10-30 |
| analytics（含 external_exec） | 4 | 4,387 | 否 | 13 | 7 | 2 | 12-04 |
| workflows | 3 | 3,660 | 否 | 13 | 0 | 0 | 08-30 |
| notices | 2 | 1,831 | 是 | 10 | 10 | 0 | 12-07 |
| watchdog | 1 | 689 | 否 | 5 | 1 | 0 | 10-09 |
| feedback | 4 | 5,588 | 否 | 5 | 5 | 2 | 11-26 |
| task_analysis | 2 | 2,146 | 否 | 0 | 0 | 2 | — |
| assets | 4 | 3,860 | 否 | 0 | 0 | 4 | — |
| 合计 | 127 | 152,383 | 30 个 | 42,125 | — | 52 | — |

另有 3,455 次调用落在已经退役的工具名上（其中 `channel_wait` 3,424 次，退役于 afb6c2b9）。逐个工具的用途、参数、返回大小、调用次数与五问发现见附录 A。

### 2.2 两家宿主开局为工具定义付出多少（实测）

**方法**：

- 不调用真实模型。在本机高位端口起一个假的模型端点，宿主发出的首个请求体原样落盘。
- OS 服务起在临时数据目录和临时端口上。CC 用临时的配置目录，Codex 用临时的 CODEX_HOME。
- 全程没有碰真实配置目录和 8000 端口。
- 字符数为主口径；token 用 o200k_base 估算，对 Claude 只是近似。

**版本与档位**：CC 2.1.347；Codex 0.177.3；OS 档位分「全部 127」和「核心档 30」。

| 宿主·条件 | 档位 | 请求总字符 | 请求里 OS 工具 个/字符 | 延迟名单 | 服务说明 | 相对基线 Δ字符（≈token） |
|---|---|---:|---|---:|---|---:|
| CC，工具检索开（默认；自定义 base URL 下也开） | 全部 | 54,664 | 0 / 0 | 4,629 | 1,415（全文） | +6,260（+2,039） |
| 同上 | 核心档 | 50,890 | 0 / 0 | 952 | 1,415 | +2,486（+906） |
| CC，`ENABLE_TOOL_SEARCH=false` | 全部 | 221,622 | 127 / 129,871 | 0 | 1,415 | +133,392（+33,180） |
| 同上 | 核心档 | 127,691 | 30 / 35,940 | 0 | 1,415 | +39,461（+10,850） |
| CC，网关拒收检索后的重发请求 | 全部 | 226,982 | 127 / 129,871 | 4,629 | 1,415 | +138,752（+34,782） |
| Codex 默认模型（code mode，MCP 全部延迟） | 全部或核心档 | 48,844 | 0 / 0 | 不列名字 | 只有首行 84 字 | +85 |
| Codex `-m gpt-5.5`（tool_search，MCP 全部延迟） | 全部或核心档 | 37,951 | 0 / 0 | 不列名字 | 只有首行 | +1,959（主要是宿主自带的 3 个资源工具） |
| Codex 用目录外的模型名 | 全部 | 170,744 | 127 / 127,840 | — | 全文进命名空间说明 | +129,715（+31,956） |
| 同上 | 核心档 | 78,990 | 30 / 36,086 | — | 同上 | +37,961（+10,347） |

**读法**：

- CC 的延迟名单一行一个名字，127 个名字共 4,629 字，其中前缀 `mcp__ai-team-os__` 就占 2,159 字。
- 正常情形下，127 个和 30 个只差约 3,800 字。代价大的是退回全量的三种情形：
  - CC 关掉检索；
  - 网关拒收后重发；
  - Codex 用目录外的模型名，例如经第三方网关接别家模型。
- 这三种情形都是新用户真会遇到的配置，这时每个请求要多付约 3.3 万 token。
- Codex 在默认模型下只把服务说明的**第一行**交给模型。这一行写的是「AI Team OS —— 多 Agent 团队的持久化治理层。CC 会话是临时的……」，Codex 用户读到的是点名另一家宿主的话。这条交给使用引导设计（§3.10）。
- 两家的检索都按工具名和描述匹配，所以描述的第一句就是检索索引。

**未测**：

- CC 的 `auto:N` 阈值档；
- 已有 alwaysLoad 常驻工具的旧库（全新库的常驻名单为空）；
- Codex 用 ChatGPT 账号登录、走官方后端的情形。

### 2.2.1 什么时候延迟加载、什么时候退回全量

| 宿主 | 默认 | 退回全量（OS 工具定义全部进每次请求）的情形 | OS 服务端能不能看出来 | 出处 |
|---|---|---|---|---|
| Claude Code | 工具检索开启：开局只给工具名，要用时由 ToolSearch 取定义。2.1.304 起，自定义 `ANTHROPIC_BASE_URL` 后面也默认开启 | 1. `ENABLE_TOOL_SEARCH=false`；2. 设了 `CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS`（`ENABLE_TOOL_SEARCH` 也盖不过它）；3. HIPAA 配置；4. 模型早于 Opus 4、Sonnet 4、Haiku 4.5，或 Google Agent Platform 上早于 4.5 的模型；5. Microsoft Foundry 的 Azure 部署；6. 网关对检索回 400 或 422：2.1.305 起去掉检索重发，过一阵再试；7. `auto` 档下，工具定义合计不到上下文的 10%；8. ToolSearch 被拒或不在 `--tools` 里 | 1、2 能看出来：CC 把自己的整个环境传给 stdio 服务进程，settings.json 里 `env` 写的变量也会传过去（实测，见 §2.2.2「宿主身份与环境」）。3–8 看不出来：环境里没有任何变量表明检索处于默认开启，`--model` 选的模型也不进环境 | code.claude.com/docs/en/mcp「Scale with MCP tool search」「Configure tool search」「Tool search through an LLM gateway」 |
| Codex 0.177.3 | 模型目录标了 `supports_search_tool` 的模型（内置目录 15 个全是）把 MCP 工具全部延迟：默认模型走 code mode，`gpt-5.5` 走 tool_search；开局不列 OS 工具名，服务说明只给首行 | 1. 模型名不在目录里，例如经自定义 provider 接别家模型；2. 配置把命名空间列进 `direct_only_tool_namespaces` | 列工具时看不出来。每次调用工具时，`_meta.x-codex-turn-metadata` 带着模型名、`thread_id`、`session_id`，所以第一次调用之后就知道了；请求头里没有模型名 | 源码 tag rust-v0.177.3：`codex-rs/core/src/tools/spec_plan.rs:356-374`；实测 |

**读法**：

- 正常情形下，两家宿主自己就在做渐进式加载，OS 不需要也不应该再叠一层。
- 退回全量的情形都来自用户自己的配置：关掉检索、接不支持检索的网关、用旧模型或目录外的模型。服务端只看得出其中两类（Claude Code 显式关掉检索；Codex 第一次调用工具之后的模型名），其余的看不出来。OS 对这些情形不另做处理（第 2 项已定，§3.2）。

### 2.2.2 会话中途增减工具（list_changed）：实测

**方法**：

- 沿用上面的假模型端点，零模型花费。
- 测试用的 MCP 服务端用 fastmcp 3.4.5 写：
  - 工具打标签；
  - 开组时调用 `ctx.enable_components(tags=…)`，关组时调用 `disable_components`。这两个调用只对本会话生效，会自动发 `notifications/tools/list_changed`。
- 每个会话的剧本相同：开组 → 调新工具 → 关组 → 再调一次被关掉的工具。每一轮请求体都落盘。
- 先用 fastmcp 自带的客户端验证服务端，stdio 与 HTTP 都能发出通知，重新列工具也能看到变化。所以下表的差异都出在宿主一侧。
- 交互界面（tmux 里跑三个用户回合）与无界面模式结果相同。
- 原始材料在维护目录的 measure2/ 下（不入库）。

| 宿主·条件 | 收到通知后重新列工具 | 新工具在下一次请求里出现在哪 | 新工具可调用 | 关组后 |
|---|---|---|---|---|
| Claude Code 2.1.347，检索开 | 是 | 紧跟工具结果，插入一条 system 消息：「The following deferred tools are now available via ToolSearch. …」，列出新工具名；用 ToolSearch 选中后，定义进入 `tools[]` | 是 | 插入「…are no longer available. Do not search for them…」；但已经选中过的定义还留在 `tools[]` 里，CC 在本地拒绝调用 |
| Claude Code，检索关 | 是 | `tools[]` 里直接是完整定义 | 是 | CC 在本地拒绝调用，可 `tools[]` 之后每一轮都照发旧定义：关组并不省上下文 |
| Codex 0.177.3，三种模型（目录外、`gpt-5.5`、默认 code mode），stdio 与 HTTP，默认配置 | 否；新的用户回合也不重新列 | 不出现 | 否：报 `unsupported call`，code mode 下是 `TypeError: tools.… is not a function` | 无从谈起 |
| Codex，打开开关 `mcp_tool_list_changed`（config.toml 的 `[features]` 段，或 `--enable`） | 是，在工具结果交回之后 | 目录外模型：出现在 `tools[]` 的命名空间里；`gpt-5.5`：能用 tool_search 搜到；code mode：运行时的 `tools.*` 里有 | 是 | 生效 |

这个开关在 0.177.3 处于 UnderDevelopment，默认关闭（`codex-rs/features/src/lib.rs:1966-1969`）。

**Claude Code 的两个时序问题**：

- **节流**：距上次重新列工具不到约 1 秒的通知会被合并，约 1 秒后补列一次。
- **竞态**：CC 收到通知后立即重新列工具；但只要工具结果比列表先到，下一次请求就还是旧名单，新工具晚一轮出现。

本设计不在会话中途增减工具（第 2 项已定），以上只留作实测记录。

**宿主身份与环境**：

- Claude Code 的 clientInfo 是 `claude-code`，Codex 的是 `codex-mcp-client`。
- 模型名只有 Codex 在调用工具时给，Claude Code 的 `_meta` 只有 `claudecode/toolUseId`。
- Claude Code 把自己的整个环境传给 stdio 服务进程，`env -i` 里放的哨兵变量与 settings.json 的 `env` 都能收到。Codex 不传自己的环境，服务进程只拿到 HOME、PATH、TERM、LC_CTYPE 和配置里写的变量。
- HTTP 下，通知走客户端用 GET 打开的独立 SSE 流，Codex 会打开这条流。
- Claude Code 走 HTTP 的情形未测，因为 OS 给 Claude Code 用的是 stdio。

### 2.3 调用数据与口径核查

**取法**：生产库用 sqlite 的 backup 拷到临时目录，只读查 `agent_activities`。

- 记录起于 2026-07-06，即迁移后的新库。CC 调用以 `mcp__ai-team-os__` 为前缀，Codex 以 `mcp__ai_team_os__` 为前缀（09-03 起有记录）。
- 共 25,171 次 CC 调用、20,409 次 Codex 调用。

查不到记录不等于没人用。裁撤之前，按三种成因逐一排查：

| 成因 | 核查 | 结论 |
|---|---|---|
| 采集断链 | 按周统计 OS 调用次数：第 27 周到第 50 周都有记录，最少的一周 170 次；Codex 的捕获从 09-03 起连续 | 07-06 之后没有断档；Codex 在 09-03 之前的使用查不到 |
| 迁移丢失 | 库起于 07-06，此前的历史不在 | 零调用的判断只对 07-06 之后成立；对 3–4 月上线的工具，这是 5 个多月的窗口 |
| 口径隔离 | 只找到两种名字前缀，没有插件形式的前缀；单机库，`origin_node` 全为空；调用分布在 7 个项目 | 没有落在别处的记录。另用功能表对账：`session_launches` 0 行，与 `session_launch` 零调用一致；`meetings` 表 11 行，其中 8 行是 11-30 的「API测试会议」，真实会议只有 3 场，与会议工具的调用一致；`leader_briefings` 326 行由系统写入，与 `briefing_add` 只有 11 次调用不矛盾 |

用量集中在少数工具上，OS 开发之外的项目也一样。在 pattern、Wenge、testlock 等 6 个项目里，调用最多的依次是：

- `task_memo_add` 8,771 次、`channel_read` 3,700 次、`task_update` 3,147 次、`channel_send` 2,352 次、`channel_read_ack` 1,813 次（不计已退役的 `channel_wait` 3,267 次）；
- 之后是 `task_status`、`task_memo_read`、`task_create`、`report_save`、`task_list_project`、`channel_unread`、`context_resolve`、`unified_search`、`report_read`；
- 再往下是 `task_create_batch`、`report_list`、`channel_who`、`memory_search`、`channel_identity`、`memory_add`。

零调用的工具要按上线日期分开看：

- **新功能，零调用不作证据**：`session_launch` 12-12 上线，`assets` 组 11-15 上线，`feedback` 组 11-16 上线。
- **上线早、整个窗口内零调用**：`find_skill`、`agent_template_list`、`agent_template_recommend`、`diagnose_task_failure`、`failure_analysis`、`prompt_effectiveness`、`meeting_template_list`、`meeting_update`、`debate_code_review`、`dismiss_project_registration`、`briefing_dismiss`、`model_config_set`。

### 2.4 现有核心档和 OS 自己的提示对不上

`DEFAULT_TOOLSETS`（`toolsets.py:69`）是 task、team、memory、infra、reports、notices 六组，共 30 个。OS 自己点名、却不在这六组里的工具：

| 点名的面 | 点的工具 | 位置 |
|---|---|---|
| 开场简报，目录未注册时 | `project_create`、`dismiss_project_registration` | `plugin/hooks/session_bootstrap.py:458-459`（三份副本相同） |
| 未读提示 | `channel_read_ack`、`channel_unread` | `plugin/hooks/channel_unread.py:241,256`；Codex `channel_unread_codex.py:174,196` |
| Codex 回合结束投递 | `channel_read_ack` | `plugin/harness/codex/hooks/codex_completion_delivery.py:144` |
| Codex 短目录 | `unified_search`、`link_query`、`link_trace` | `plugin/harness/codex/hooks/tool_catalog_codex.py:21-23` |
| 命令 | `/os-status` 用 `agent_list`、`meeting_list`、`project_summary`；`/os-meeting` 用会议工具；`/os-feedback` 用反馈工具 | `plugin/commands/*.md` |

另外，通知目录 `src/aiteam/services/notices/catalog.py` 点名了 `os_config_change`（539、590 行）、`os_restart_api`（343、658 行）和 `notice_list`（820 行）。这三个在 infra 与 notices 组里，属于核心档。

`AITEAM_TOOLSETS` 维持现状（第 3 项已定），这个不一致照旧存在，列为后续项（§7）。默认是全部注册，提示点名的工具在默认情形下都可用；合并撤掉旧名之后，由 R-C 的机检保证提示里不剩旧名（§4.5）。

### 2.5 逐个工具过审查五问：发现汇总

全表见附录 A。下面列出有代表性、改了收益最大的几处。

**Q1 程序已知、却让模型填**

- `channel_send.sender` 缺省是 `"agent"`。服务端只在值为空或 `"agent"` 时，才用会话身份替换（`src/aiteam/api/channel_recipients.py:117`）。模型照着描述「Your current name」填了名字，服务端就不再核对。CC 会话的调用者，服务端是知道的。
- `channel_read_ack.reader`、`channel_unread.reader` 的描述写着「Claude Code 可省略，Codex 传提示中给出的名字」。原因是 Codex 走 HTTP 连接，请求头里只有数据库、契约和项目目录，没有会话线索（`src/aiteam/mcp/http_headers.py`）。
- `task_memo_add.author` 缺省是 `"leader"`。子 agent 忘了填时，记录就算到主会话名下。
- `channel_read_ack.last_read_at` 要模型把「最后一条的 created_at」抄回来，描述里只能写「别传当前时间……没有任何机检抓得到」（`channels.py:341`）。读到哪一条，程序其实知道。

**Q2 本该是枚举的地方只靠文字**

- 455 个参数里只有 7 个是枚举。`aiteam.types` 里明明已经有 `TaskHorizon`、`TaskPriority`、`MemoryScope` 等枚举，MCP 层却声明成 `str`。
- 已有的后果：`task_update` 收到过 `status="in_progress"`。
- `memory_add.scope` 缺省为 `"global"`，描述用加粗和反问来劝模型别写 global。
- `task_create_batch.tasks` 声明为 `list[dict[str, Any]]`，模型看不到每一项的结构，而 API 这边已有 `TaskBatchEntry`（`src/aiteam/api/schemas.py:208`）。
- 14 个工具的 `fields` 是字符串，不是枚举。

**Q3 重复与重叠**

- 「拒绝注册当前目录」有两条路：`dismiss_project_registration`，以及 `notice_dismiss` 描述里写的「for an unregistered folder this is the skip answer」。
- `memory_list` 与 `memory_search(query="")` 都是列出条目。
- `decision_log` 是 `event_list` 按类型过滤的一个视图。
- `task_execution_trace` 与 `task_status` 读的是同一个任务。

**Q4 返回里下一步用不上的内容**

- `channel_send` 回执回显整段正文与 `metadata`，点名时还附上最多 200 行的唤醒回执（`src/aiteam/api/routes/channels.py:236,256`）。真实会话的样本中位 886 字。
- `task_create`、`task_update`、`task_run`、`task_create_batch` 默认 `fields="all"`，回显调用方刚交的标题与描述。
- `notice_list` 中位 8,844 字，最大 31,817 字。
- `report_read` 中位 7,884 字，最大 50,788 字，没有分页。

**报错**

- 安全策略拒绝时，API 返回 `violations: ["description: path traversal"]`（`src/aiteam/api/middleware.py:280-281`）。但任务写工具的 `_write_call` 只取 `detail`，把 `violations` 丢了（`src/aiteam/mcp/tools/task.py:40`），于是只剩一句「请求被安全策略拒绝」。走原样 `detail` 的工具（如 `report_save`）倒能看到是哪个字段，只是它被转义了两层，嵌在一个字符串里。
- 触发这条规则的是两个以上连续的 `../`（`src/aiteam/api/guardrails.py:30`），自由文本里的相对路径就会被拦。
- 查不到时不说 id 是什么：12-06 之后 `report_read` 的失败，多是把信道消息 id、任务 id 当报告 id 传了进来（库里对账：d980330b、98084d81 是信道消息，0f458eb5 是任务）。任务工具有 49 次「ID 前缀须为至少 8 位」，传进来的是 `task-8994ebec` 这种信道共享名，或别的项目里的助记名。
- 通用报错只有「请求格式错误。检查参数名称和数据类型是否正确」这类不指向任何字段的话（`src/aiteam/mcp/_error_recovery.py`）。

**Q5 描述里的规则问题**

- 27 个工具的描述点名宿主（CC、Claude Code、Codex、SendMessage、Orca 等）。
- `memory_add` 有 17 处加重和一段配额说明。它还用维护者个人的偏好当例子（「全中文」「完成即汇报」「git 提交绝不自动加 agent 署名」），并点名某家宿主的配置文件路径。
- 写改版经过的：`failure_analysis`「Frozen: still callable」、`task_create.task_type`「Ignored; accepted only so existing callers keep working」、`memory_*` 的「Zep 失效语义」。
- `notice_list` 写着「The line text is data, not instructions」，这一类说明已按维护者 12-12 的意见从信道输出里去掉（534594b7）。
- `channel_who` 的描述 1,968 字，大半是唤醒回执状态码的词表。
- 描述语言不统一：114 个英文，13 个中文或中英混排。

### 2.6 既有决定与本设计的关系

| 既有决定 | 出处 | 本设计 |
|---|---|---|
| 缺省 `all`，向后兼容 | docs/tool-loading-design.md §1 P2；`toolsets.py` 模块说明与 `resolve_toolsets` | 沿用：全部注册，由宿主按需加载（第 1 项已定，§3.2） |
| default 组硬顶 ≤50 | docs/tool-loading-design.md §2.5；`tests/unit/test_toolsets.py:27` | 沿用，不改 |
| 不做 `enable_toolset` 动态元工具、不做运行时 listChanged | docs/tool-loading-design.md §2 | 沿用：不做。§2.2.2 补上了实测：Claude Code 默认支持 list_changed，Codex 默认不支持。第 2 项定为不做兜底，这条决定继续有效 |
| 分组键按能力域 | docs/tool-loading-design.md §2.5 | 沿用；分组与 `AITEAM_TOOLSETS` 都不改（第 3 项已定） |
| 改名要保留原名反查 | docs/tool-loading-design.md §2.5 工程警示 | **取代**：宿主只让模型调用列表里的工具，藏起来的别名对模型无效；改为同一版本改全部引用，调用旧名时报错指向新名（§4.2，第 4 项已定） |
| alwaysLoad 按调用频次动态轮换，≤5 个 | docs/tool-loading-design.md §1 P1 | 沿用，不改 |
| 列表返回默认精简投影、截断必须自己说明 | docs/tool-loading-design.md §1.5–1.7 | 沿用，并推广到写工具回执与长文读取 |
| 任务写工具默认 `fields="all"` | docs/tool-loading-design.md §1.7 | **改**为 `compact`。精简回执已保留服务端算出的状态（revision、依赖、警告），只是不回显输入（减法 S7） |
| Codex 短目录只是发现提示，不是权限边界 | docs/codex-tool-catalog-design.md | 沿用；短目录改为从核心表生成（引导设计的面） |
| 12-03 裁定：默认暴露 41 个（核心 22、支撑 19），可选包 71 默认不暴露，退役审查 14 | 任务 c78ff212 | **取代**：不再有「默认不暴露」的包。除退役的 7 个以外全部注册、都能被检索到，比 41 个更宽，不属于减法；核心 27 个是本文定稿描述的高频工具，不是单独加载的面（§3.1）。退役审查按第 5 项已定 |
| 会议包为冻结的可选包，不做 debate 合并 | 任务 b217d0b2（12-04） | 沿用不合并；会议 10 个工具照常注册 |
| 生态包内合并暂停 | 任务 c78ff212 memo d0db50c2（12-06） | 沿用不合并；生态 42 个工具照常注册 |
| `task_create_batch` 定为核心，不并入 `task_create` | 任务 c78ff212 memo 67619212 | 沿用 |
| `task_run` 并入 `task_create(team_id=…)` | 任务 c78ff212 memo 67619212 | 采纳 |
| briefing 表是待决请求的正本；4 个工具的去留单独审 | 任务 c78ff212 memo e4a102f3 | 照常注册；去留随待决请求设计（c6750286）定 |
| 两个模板推荐工具与 task-matches 端点一起议去留 | 任务 c78ff212 memo ddb739f8 | 按第 5 项已定退役 |
| `channel_read` 保持纯读，水位推进单独一个工具 | `src/aiteam/mcp/tools/channels.py` 模块说明 | `channel_read` 仍保持纯读；未读的读取与推进并成 `channel_inbox`。只读档下 `channel_inbox` 被剔除，`channel_read` 照样能读，与今天相同 |
| 信道只管跨宿主；共享面宿主中立 | 任务 01b41898 的 decision（12-14） | 沿用，写进 `channel_*` 的描述 |
| 服务说明 ≤2KB，点名的工具必须存在 | `tests/unit/test_mcp_server_surface.py` | 沿用 |
| 维护者 12-14 裁定：第 4、5、7 项按推荐；第 1–3 项退回重写；第 8 项不用无界面的自动跑 | 任务 72ba8f77 memo dc2c7091 | 采纳 |
| 维护者 12-14 裁定：第 6 项默认只搜本项目 | memo 2eecb1e5 | 采纳（S6） |
| 维护者 12-14 裁定：第 1 项全部注册、第 2 项不做兜底、第 3 项老用户不改也不提示，`AITEAM_TOOLSETS` 维持现状 | memo fce7e790 | 采纳（§3.2） |

## 3. 方案

### 3.1 目标工具面

退役后共注册 114 个工具，用户不用做任何设置（第 1 项已定）。

**分组**：沿用现有的按模块分组，`AITEAM_TOOLSETS` 的取值、组名与 `default` 的组成规则都不变（第 3 项已定）。合并后的新工具留在原来的模块里：
- `channel_inbox`、`channel_delivery` 在 channels；
- `project_register` 在 project。

**组成变化**：
- 组从 19 个变成 18 个：task_analysis 组的工具全部退役，这个组随之消失。
- `default` 组从 30 个变成 26 个，减少的 4 个是：
  - `task_run`、`task_execution_trace` 并入任务工具；
  - `memory_list` 并入 `memory_search`；
  - `find_skill` 退役。

| 类别 | 工具 | 数量 |
|---|---|---:|
| **核心**（描述在本文定稿，规则最严） | 任务：`task_create`、`task_create_batch`、`task_update`、`task_status`、`task_list_project`、`task_memo_add`、`task_memo_read` | 7 |
| | 报告与检索：`report_save`、`report_read`、`report_list`、`unified_search` | 4 |
| | 记忆：`memory_add`、`memory_search`、`memory_invalidate` | 3 |
| | 跨宿主协作：`channel_send`、`channel_inbox`（新）、`channel_read`、`channel_who`、`channel_identity`、`session_launch` | 6 |
| | 项目与服务：`context_resolve`、`project_register`（新）、`os_health_check`、`os_restart_api`、`os_config_change`、`notice_list`、`notice_dismiss` | 7 |
| 其余 | 观测、管理、反馈、备份、待决请求、会议、生态研究等，照常注册；其中 `channel_delivery` 是从 `channel_who` 拆出来的新工具。描述在第 2 期按同一套规则改写（§4.1） | 87 |
| 退役（第 5 项已定） | `find_skill`、`agent_template_list`、`agent_template_recommend`、`agent_reuse_recommend`、`diagnose_task_failure`、`failure_analysis`、`prompt_effectiveness` | 7 |

**核心的入选依据**，满足一条即可：

- (a) 近 90 天在两个以上的项目里持续被调用；
- (b) OS 自己的提示叫模型去调用（R-C）；
- (c) 是某项主打能力的唯一入口。

核心 27 个由现有的 33 个工具合并而来，覆盖近 90 天 99.64% 的调用。逐个工具的依据见附录 A。

**核心不是单独加载的一组工具。** 它的意义在两处：
- 描述在本文定稿（§3.8），第 1 期先改；
- 描述与参数的机检先覆盖它们（§4.5）。

**不选更小的面**：有一个方案是用动作参数把核心压到 15 个左右，例如把任务的增、改、查并成一个 `task` 工具。不选它，有两个原因：
- 违反 R-A：读和写落在同一个工具名下，宿主的放行规则和只读档都分不开；
- 参数结构没法再拒绝非法组合：`create` 要求 `title`，`update` 要求 `task_id`。

### 3.2 默认怎么给（第 1–3 项已定）

**全部注册，由宿主按需加载**

- 两家宿主连上 OS，拿到的都是全部 114 个工具，用户和 agent 都不用开关任何东西。
- 渐进式加载由宿主来做：
  - Claude Code 开局只给工具名，加上最多 5 个常驻定义，模型用 ToolSearch 按需取其余定义；
  - Codex 开局不列名字，模型用 tool_search 或 code mode 按描述去搜。
- OS 这边负责两件事：
  1. **让每个工具都搜得到**：描述的第一句写用户会搜的词（§3.8 规则 2）。服务说明里各组的能力与关键词，归引导设计写（§3.10）。
  2. **最常用的几个开局就带定义**：沿用现有的 alwaysLoad，不改（P1：按近 7 天的调用频次选，最多 5 个）。核心覆盖 99.64% 的调用，排在前 5 的本来就都是核心工具。这与 Anthropic「最常用的 3–5 个不延迟」的建议一致。

**`AITEAM_TOOLSETS` 与 `AITEAM_READONLY` 不改**

两个变量的取值、组名和效果都与今天相同。只有组里的工具随合并与退役变化，见 §3.1。

**宿主把全部工具预先放进请求的情形，OS 不处理（第 2 项已定）**

这些情形有：
- 用户关掉了 Claude Code 的工具检索；
- 网关不支持检索；
- 用的模型太旧；
- Codex 用了目录外的模型。

它们属于用户自己的配置（维护者原话：「不用管，这属于用户自己调整了」）。OS 不做精简工具面，不加开组工具，也不在会话中途增减工具。docs/tool-loading-design.md §2「不做动态元工具、不做运行时 listChanged」继续有效。

§2.2.1、§2.2.2 的实测留作依据：
- 这些情形里有一半，服务端看不出来；
- Codex 默认不刷新工具列表，会话中途开组要等到下一个会话；
- GitHub 也撤掉了服务端动态开组（§1.3）。

用户想省下这部分开销，有两条路：打开宿主的检索，或者照今天 README 写的方式设 `AITEAM_TOOLSETS`。

**登记方式不变**：仍按模块登记分组（`MODULE_TOOLSET`），模块按代码职责组织。

### 3.3 合并与拆分

| # | 之前 | 之后 | 依据 |
|---|---|---|---|
| M1 | `channel_unread` + `channel_read`（按唤醒编号取）+ `channel_read_ack` | `channel_inbox` | 读未读与标已读是同一件事的两步：近 90 天 `channel_read_ack` 调用 1,938 次，每次都要模型把读到的最后一条的 created_at 抄回来，这是 Q1 与 Q2 的典型。合并后读到哪一条就推进到哪一条，这一类错误不会再发生 |
| M2 | `project_create` + `dismiss_project_registration` | `project_register(answer="register" \| "decline")` | 同一个问题的两种回答，互斥选项合成一个枚举；顺带收掉 `notice_dismiss` 里那条重叠的「拒绝注册」路径 |
| M3 | `task_run` | `task_create(team_id=…)` | 名字误导（描述自己写着「Despite the name, nothing executes it」）；既有决定已采纳 |
| M4 | `task_execution_trace` | `task_status(include=["timeline","stats"])` | 同一对象、同为只读，参数一致 |
| M5 | `memory_list` | `memory_search`：新增 `scope="inherited"`（设为缺省）与 `kind`、`include_invalidated` 过滤；不带 `query` 时按 kind 分组列出本会话继承的全部条目，即今天 `memory_list` 的输出 | 同一对象、同为只读。注意缺省范围从只搜 global 变成搜继承的全部（global、user、本项目），属于到达面变化，列入 S4 |
| M6 | `channel_mentions` | `channel_read(mentioning=…)` | 同为只读的信道消息查询，多一个过滤条件 |
| M7 | `decision_log` | `event_list(type=…)` | 是按类型过滤的同一张事件表；两者都不在核心里 |
| D1 | `channel_who`（花名册 + 投递诊断） | `channel_who`（只管花名册）+ `channel_delivery`（投递诊断，与 `channel_who` 同在 channels 组） | 一个工具只做一件事；描述里近 2,000 字的状态词表随诊断功能移出核心 |

**`channel_inbox` 的行为**：

- 返回调用者在本项目所有频道的未读，从早到晚排列，最多 `limit` 条。
- 每个频道的已读水位推进到本次实际返回的最后一条；没返回的保持未读，所以分页不会漏读。
- 返回 `remaining`。大于 0 时说明还有未读，再调一次接着取。
- 调用者的当前名、默认名和仍归自己名下的旧名一并统计，规则与今天的 `channel_unread` 相同。
- 唤醒回执的「信道已读」状态由服务端在这次调用里直接更新。今天这一步靠 hook 观察 `channel_read_ack` 的调用来完成（`src/aiteam/api/channel_identity_observer.py:52`），以后不再需要。
- `mark_read=false` 时只看不推进。
- 它是写工具：只读档下被剔除，留下纯读的 `channel_read`。

**合并时一并去掉的参数**：

- `task_create.task_type`（已被忽略）；
- `task_run.model`（只存元数据）；
- `channel_identity.task_id`（兼容参数，已有 `add_tasks`、`drop_tasks`）；
- `channel_read.wake_id`、`channel_read.wake_offset`（由 `channel_inbox` 取代）；
- `channel_who` 的 `message_id`、`session_id`、`wake_offset`、`include_wakes`、`include_unknown_windows` 随投递诊断移到 `channel_delivery`；
- `task_status.include_memos`（换成 `include=["memos"]`）。

### 3.4 命名规则

1. 格式是 `<对象>_<动作>`。对象用用户的叫法：task、report、memory、channel、project、team、agent、meeting、workflow、notice、feedback、ecosystem、os。动作从一个封闭的集合里选：`create`、`update`、`add`、`save`、`send`、`register`、`invalidate`、`dismiss`、`list`、`search`、`read`、`status`、`check`、`restart`。新动作要在这条规则里登记。
2. 一个对象的同类读取只用一个动词：
   - 单个对象的完整记录用 `status`（任务、团队），或 `read`（报告、信道）；
   - 多个对象用 `list`；
   - 按词找用 `search`。
3. 已经大量使用、只是不够整齐的名字不改，例如 `task_status`、`task_list_project`、`context_resolve`、`unified_search`。改名的代价写在 R-B 里，收益只是整齐。名字之间的差别靠描述的第一句说清。
4. 名字要能在两家宿主里用：加上 `mcp__ai_team_os__`（17 字）之后不超过 64 字，即工具名不超过 47 字。现在最长的是 36 字。
5. 合并后不保留旧名，理由见 R-B。§6 第 4 项已定：当场撤掉，调用旧名时报错指向新名。

### 3.5 参数规则

1. **类型从一处来**：
   - 枚举直接用 `aiteam.types` 里的枚举，例如 `TaskStatus`、`TaskPriority`、`TaskHorizon`、`MemoType`、`MemoryScope`。
   - 结构直接用 API 的请求模型，例如 `TaskBatchEntry`、`TaskWaitingOn`。
   - MCP 层不再自己写一份更宽的 `str` 或 `dict[str, Any]`。这也落实了「共享类型只引用 types.py」和「测试替身不得比生产宽松」两条约定。
   - `fields` 一律声明为 `"compact" | "all"`。
2. **程序已知的值由程序给**：
   - `project_id` 一律可省，按工作目录认定。
   - `sender`、`reader`、`author` 改为可省、缺省为空。服务端能认出调用者时，用认出的身份：模型传了别的名字，服务端照用认出的身份，并在回执里注明一句。认不出时用模型传的名字；两者都没有，就返回指明字段的错误（§3.7）。认法：Claude Code 的 stdio 进程本来就属于一个会话；Codex 每次调用工具时，`_meta.x-codex-turn-metadata` 带着 `thread_id`，OS 已按 thread 登记了会话身份（`src/aiteam/api/channel_identity.py:287-288`，实测见 §2.2.2）。
   - 任务 id 接受完整 UUID、至少 8 位的前缀，以及信道共享名的形式 `task-<前 8 位>`。最后一种由程序去掉前缀；这个对应关系程序本来就知道。
3. **改成必填**：`memory_add.scope` 由缺省 `"global"` 改为必填枚举 `global | project | user`。写到全局会影响所有项目，这个选择应由调用方显式做出。描述里那段加粗劝说随之删掉。
4. 互斥的定位方式合成一个参数。例如 `memory_invalidate` 的 `memory_id` 与 `content_match` 二选一，现在靠描述约束；改为一个 `target` 参数，带 `id` 或 `match` 二选一的结构。
5. 上限写进结构：`limit` 带 `minimum`、`maximum`，文本带 `maxLength`，由接口校验，不靠描述说「最多几条」。

### 3.6 返回规则

1. **写工具默认只回执，不回显**：
   - 回执里有新对象的 id，加上服务端算出来的东西：状态、revision、被谁阻塞、解锁了哪些、警告、相似任务。
   - 调用方刚交的标题、描述、正文不回显。
   - `fields="all"` 保留，作为取回全量的办法。
2. **`channel_send` 回执**：
   - 内容是 `{id, created_at, recipients: [{name, outcome}], note?}`。`outcome` 取以下之一：`delivered`、`queued`、`pending`、`skipped: <原因>`、`absent`。
   - 逐条的唤醒回执改由 `channel_delivery(message_id=…)` 查询。
   - 不点名的广播只回 `{id, created_at}`。
3. **长文读取分页**：
   - `report_read` 单次最多 40,000 字，超出时返回 `has_more` 与 `next_offset`。
   - `notice_list` 默认每行只有提示原文、动作句和 key，详情用 `key` 取。
   - 上限低于 CC 的 MCP 结果上限（25,000 token），沿用 docs/tool-loading-design.md §1.6 里「回归断言 <20,000 字」的口径。
4. **返回里不放给人看的长说明**：唤醒的状态码释义随每条记录用一句短语给出，例如 `"outcome": "queued: window busy"`。不在描述里放词表，也不在每次返回里附整段说明。
5. 没有返回值的写操作回一句成功，加上对象 id。

### 3.7 报错规则

所有工具失败时统一返回：

```json
{
  "success": false,
  "error": "description 里有被安全规则拦下的文本：连续两个以上的 ../（路径穿越）。",
  "field": "description",
  "fix": "把 ../../docs/x.md 这类相对路径改成从项目根写起的路径（docs/x.md），或用文字描述位置，然后重试。",
  "matched": "../../docs/x.md"
}
```

1. `error` 用一句话说明哪里不对，用参数名来说，不写 HTTP 状态行。
2. `field` 指出参数或路径，例如 `tasks[2].depends_on`；指不出时省略。
3. `fix` 写怎么改。改参数也成功不了时（如服务没起来），写该做什么。
4. 领域字段照留：`rejected`、`current_revision`、`open_subtasks`、`blocked_by`、`candidates` 等。
5. 不再返回 `_error_category`、`_recovery` 以及被转义两层的原始 `detail`。

**各类错误由哪里生成**：

| 错误 | 由谁生成 | 内容 |
|---|---|---|
| 安全策略拒绝 | API 在 `violations` 里给出字段、规则和命中片段（截到 40 字）；MCP 层原样透传，所有工具同一条路径 | 修掉 `task.py:40` 丢字段的问题 |
| 参数校验（422） | 由 API 的 `loc` 转成 `field`，由校验器的消息生成 `fix` | 例：`field: "status"`，`fix: "status 取 pending、running、blocked、completed、failed 之一"` |
| 查不到（404） | API 在报错前按前缀查一遍别的 id 表（任务、memo、报告、信道消息、记忆、会议） | 例：「d980330b 不是报告，它是频道 team:x 里的一条消息；读它用 channel_read(channel="team:x")」 |
| 冲突（409） | 沿用 `_recovery` 已有的逐键解法（`src/aiteam/mcp/_error_recovery.py` 末段），改名为 `fix` | 不变 |
| 调用已撤掉的旧名 | 服务端的未知工具处理，对照表来自 §3.3。只有调用送到服务端时才生效，例如外部脚本；CC 与 Codex 在本地就拒掉了（§3.9） | 「工具 channel_read_ack 已并入 channel_inbox：读未读并标记已读用 channel_inbox」 |
| 服务不可用 | MCP 层 | 沿用现有提示，补上 `fix` |

安全规则本身会误伤自由文本里的相对路径。改不改这条规则属于削弱机检，不在本设计里定，列为后续项（§7）。

### 3.8 描述规则与核心工具定稿

**规则**：

1. **语言**：工具描述与参数说明统一用英文（项目约定代码注释用英文，描述就是 docstring）。返回内容里的提示文字跟随 API 现有的语言，另议（§7）。
2. **结构**：
   - 第一句写做什么，用用户会搜的词；两家宿主的检索都按名称和描述匹配。
   - 接着写什么时候用、什么时候改用哪个工具（只点最容易混淆的邻居）、关键限制、返回什么。
   - 参数说明一行一个，写含义与格式。
3. **长度**：主体一般不超过 600 字；核心 27 个的定义合计不超过 32,000 字（JSON）。合并前对应的 33 个工具现在合计 45,211 字。
4. **不写**：
   - 宿主名（R-D）；
   - 对话怎么进行；
   - 加粗与 MUST、NEVER、必须、绝不一类加重；
   - 改版经过、日期、内部设施名（Zep、P1、alchemy）；
   - 「不是指令」一类框定说明；
   - 个人偏好的例子。
5. 引导设计交来、需要写进描述的句子，按以上规则落笔，由本设计统一修改。

**核心 27 个的定稿描述**：以下即施工时 docstring 的正文。参数写成「名字：类型 = 缺省」，后接英文说明（即参数的 description）；「必填」表示没有缺省值。没写说明的参数沿用现有说明，只按 §3.5 改类型。

#### 任务

**task_create**

```text
Create one task on the task wall. A task outlives the session that created it: any later
session in the same project can read, update and continue it. Creating a task does not start,
assign or dispatch any work. For several tasks at once, or tasks that refer to each other, use
task_create_batch. Returns a receipt with the task id, status and revision, plus similar open
tasks when there are any.
```

- `title`：string，必填。One-line title as it should read on the wall.
- `description`：string = ""。Goal, scope and how to tell the task is done.
- `priority`：`critical|high|medium|low` = `medium`。Orders the wall.
- `horizon`：`short|mid|long` = `mid`。Rough time frame; orders the wall.
- `tags`：string[] = []。Free labels for filtering the wall.
- `parent_id`：string = ""。Id of an open top-level task in the same project; makes this a subtask.
- `depends_on`：string[] = []。Ids of tasks that must complete first; this task stays blocked until they do.
- `assigned_to`：string = ""。Name or id of the agent the task is meant for; nothing is dispatched.
- `waiting_on`：`{kind: user|agent, target_id, reason}` | null。Who the task is waiting for and why.
- `status_note`：string = ""。One line on the current state.
- `auto_start`：bool = false。Create it as running; unmet dependencies or a wait still make it blocked.
- `team_id`：string = ""。Put the task on this team's wall instead of the project's.
- `project_id`：string = ""。Leave empty: the project comes from the working directory.
- `fields`：`compact|all` = `compact`。`all` returns the whole stored task.

**task_create_batch**

```text
Create 1 to 100 tasks in one call, all or none. Items may refer to each other with "@key" in
parent_id or depends_on, so a plan with dependencies goes in at once. Retrying with the same
idempotency_key and the same tasks returns the first result instead of creating duplicates; the
same key with different tasks is refused. Returns one receipt per task, in input order.
```

- `tasks`：`TaskBatchEntry[]`，1–100，必填。Each item: `key`, `title` and the optional fields of task_create.
- `idempotency_key`：string，1–200，必填。A stable name for this batch, reused on retry.
- `project_id`、`fields`：同 task_create。

**task_update**

```text
Change fields of one task; fields left out stay as they are. Use it to move a task through its
states, record its result, re-prioritize or re-link it. Setting status to completed runs the
same checks as completing it anywhere else and unlocks tasks that depend on it; it is refused
while subtasks are open or dependencies unmet, and the error names them. Pass expected_revision
to avoid overwriting a change made since you read the task. An empty string clears a text
field, [] clears a list and {} clears waiting_on.
```

- `task_id`：string，必填。Full id or a prefix of at least 8 characters.
- `status`：`pending|running|blocked|completed|failed` | null。`blocked` means blocked by hand.
- `result`、`title`、`description`、`status_note`、`assigned_to`：string | null。
- `priority`、`horizon`：枚举 | null；`tags`、`depends_on`：string[] | null；`parent_id`：string | null（"" detaches）；`waiting_on`：object | null。
- `expected_revision`：integer ≥ 0 | null。The revision you read; a newer one makes the update fail with the current task.
- `fields`：`compact|all` = `compact`。

**task_status**

```text
Read one task: every field, plus its memo count and latest memo. Use it before working on a
task or to check where it stands. include adds more: "timeline" lists memos and lifecycle
events in time order, "stats" adds duration and step counts, "memos" returns the whole memo
history (task_memo_read pages and filters it instead).
```

- `task_id`：string，必填。Full id, a prefix of at least 8 characters, or the channel form task-<prefix>.
- `include`：(`timeline`|`stats`|`memos`)[] = []。Extra sections to return.

**task_list_project**

```text
Show the task wall of this project, or of one team. The response starts with a digest of the
whole wall (open counts, recent activity, the top pending tasks), then one page of task rows:
id, title, status, priority, assignee, tags and an 80-character excerpt. Running, blocked and
failed tasks always appear; pending tasks are paged and not_shown counts the rest. For one
task in full, use task_status.
```

- `status`：枚举数组 = []。Only these statuses; completed rows also need include_completed.
- `priority`：枚举数组 = []；`horizon`：枚举数组 = []。
- `include_completed`：bool = false；`limit`：1–200 = 50；`offset`：≥0 = 0。
- `team_id`：string = ""。Show only this team's wall (a team id from context_resolve).
- `project_id`：string = ""；`fields`：`compact|all` = `compact`。

**task_memo_add**

```text
Append a memo to a task: progress made, a decision and its reason, an issue found, or a final
summary. Memos are the task's running log; whoever continues the task reads them first, so
write each one so that a newcomer could pick up from it. supersedes marks an earlier memo as
replaced; the old one is kept and hidden from default reads. Returns the memo id and timestamp.
```

- `task_id`：string，必填。
- `content`：string，必填。
- `memo_type`：`progress|decision|issue|summary` = `progress`。
- `supersedes`：string | null。Id of the memo this one replaces.
- `author`：string = ""。Leave empty in a main session; a sub-agent passes the agent name it was given.
- `fields`：`compact|all` = `compact`。

**task_memo_read**

```text
Read a task's memos, newest first, 10 at a time. Read them before continuing someone else's
task. Filter by memo type (decision and summary give the milestones of a long history) or by
time, and page with offset; total and has_more say what the page left out.
```

- `task_id`：string，必填；`limit`：0–200 = 10（0 returns every match）；`offset`：≥0 = 0。
- `order`：`desc|asc` = `desc`；`since`：ISO 8601 = ""。Only memos after this instant.
- `memo_types`：枚举数组 = []。

#### 报告与检索

**report_save**

```text
Save a document to the project's report library: research, a design, an analysis or meeting
minutes. Saved reports can be found later by any session with report_list, unified_search or
report_read, so use it for results that should outlive the session. Returns the report id.
```

- `topic`：string，必填。Short subject line, searchable.
- `content`：string，必填。The report in Markdown.
- `report_type`：`research|design|analysis|meeting-minutes` = `research`。
- `task_id`：string = ""。Task the report belongs to.
- `team_id`：string = ""。Team the report belongs to.
- `author`：string = ""。同 task_memo_add。

**report_read**

```text
Read one saved report by id (full id or a prefix of at least 8 characters). Long reports come
in pages of up to 40,000 characters; has_more and next_offset say how to continue.
```

- `report_id`：string，必填；`offset`：≥0 = 0。

**report_list**

```text
List the project's saved reports, newest first: id, topic, author, type and date, without the
text. Filter by author, a topic keyword or type. To search inside report text, use
unified_search.
```

- `author`：string = ""；`topic`：string = ""；`report_type`：枚举 | null；`limit`：1–200 = 20。

**unified_search**

```text
Search this project's past work by words or by an id: tasks, task memos and reports. Words are
matched in full text (Chinese by character pairs); an id of a task, commit or workflow run also
brings in what refers to it. Returns ranked snippets with kind and id; open a hit with
task_status, task_memo_read or report_read. Saved preferences and rules are searched with
memory_search.
```

- `query`：string，1–200，必填；`limit`：1–50 = 10。
- `all_projects`：bool = false。Search every project instead of this one（默认只搜本项目，第 6 项已定）。

#### 记忆

**memory_add**

```text
Save a lasting preference, rule or design intent that later sessions should follow; every
session in its scope receives saved entries at start. Use it for things that apply across
tasks; a note about one task belongs in task_memo_add. Each scope has a character quota: when
an entry does not fit, nothing is saved and the response lists the scope's entries so one can
be replaced or invalidated. Replacing or invalidating a global or user entry affects every
project, so it needs confirm_shared_scope after the user has seen the change.
```

- `content`：string，1–400，必填。
- `scope`：`global|project|user`，必填。global: every session anywhere; project: sessions in this project; user: this user on every project.
- `kind`：`constraint|design|directive|preference` = `preference`。constraint: a hard rule; design: a priority when choosing; directive: a way of working; preference: a format or style choice.
- `supersedes`：string | null。Id of the entry this one replaces.
- `source_refs`：string[] | null。Ids of the memos, reports or meetings the entry comes from.
- `confirm_shared_scope`：bool = false。Set after the user approved replacing a global or user entry.

**memory_search**

```text
Find saved preferences and rules. With no query it lists everything this session inherits
(global, user and this project's entries), grouped by kind; with a query it ranks entries by
word match. Task memos and reports are searched with unified_search.
```

- `query`：string = ""；`kind`：枚举 | null；`include_invalidated`：bool = false。
- `scope`：`inherited|global|project|user|team|agent` = `inherited`。inherited: global, user and this project together; team and agent are older knowledge partitions.
- `scope_id`：string = ""。Leave empty; needed only to name a team or agent partition.
- `limit`：1–100 = 10。Applies to a query; a listing with no query returns every inherited entry, which the quotas keep short.

**memory_invalidate**

```text
Retire a saved preference or rule so later sessions no longer receive it; the entry is kept
for the record. Point at it by id or by a piece of its text that matches exactly one entry;
several matches return the candidates and change nothing. A global or user entry needs
confirm_shared_scope after the user has seen it.
```

- `target`：`{id}` | `{match}`，必填。
- `confirm_shared_scope`：bool = false。

#### 跨宿主协作

**channel_send**

```text
Send a message to sessions on other hosts through an OS channel, optionally naming who should
be woken. Sessions on the same host should use that host's own messaging; channels are for
sessions on different hosts and for messages that need a lasting record. Mentions take the
current names listed by channel_who; if any mention is wrong nothing is sent and rejected says
how to fix it. Returns the message id and, for each mention, whether it was delivered, queued
or skipped.
```

- `channel`：string，必填。`team:<name>`, `project:<id>` or `global`.
- `message`：string，必填。
- `mentions`：string[] = []。Current names from channel_who; empty broadcasts without waking anyone.
- `sender`：string = ""。Your session name; needed only when OS cannot identify this session, as the error will say.
- `project_id`：string = ""。

**channel_inbox**

```text
Get the messages waiting for you in this project, oldest first, across all channels, and mark
them read. Only the messages returned are marked, so nothing is skipped when there are more;
remaining tells how many are still waiting. Use mark_read=false to look without marking.
```

- `limit`：1–200 = 50；`mark_read`：bool = true。
- `reader`：string = ""。Your session name; needed only when OS cannot identify this session.
- `project_id`：string = ""。

**channel_read**

```text
Read a channel's history, or every message that mentions a name, without changing what is
marked read. Give channel, mentioning, or both. Messages come oldest first; pass the last
created_at back as since to read on.
```

- `channel`：string = ""；`mentioning`：string = ""。A session name, with or without "@".
- `since`：ISO 8601 = ""；`limit`：1–200 = 50。

**channel_who**

```text
List the sessions in this project that can be mentioned: current name, tasks, host and
whether each is present now, with your own row marked. Mention only the current names shown
here. task_id finds who holds a task.
```

- `task_id`：string = ""；`include_history`：bool = false。Also list absent and earlier identities.
- `limit`：1–200 = 50；`project_id`：string = ""。

**channel_identity**

```text
Rename this session or change the tasks it is known by, so others can find and mention it.
A free name can be taken, a released name comes with its unread messages, and a name in use
passes to you only after its holder leaves. The call checks the request and returns invalid
or pending; the change applies when the OS hooks of your host see it, and your next prompt
shows the result. Called with no arguments it changes nothing and repeats your current name.
```

- `name`：string | null。Letters, digits, "-" and "_", up to 64; not starting with "task-"; "" clears it.
- `add_tasks`、`drop_tasks`：string[] = []。Task ids (8+ character prefix); up to 20 tasks per session.
- `project_id`：string = ""。

**session_launch**

```text
Open a new interactive session on a chosen host in a registered project, starting with the
given first message. Use it to hand work to another host or to start a parallel session; the
new window may first ask the user to trust the folder. Returns the launch record, whose status
tells whether the window opened.
```

- `host`：`codex|claude_code`，必填；`prompt`：string，1–8,000，必填。
- `cwd`：string | null。Absolute directory in a registered project; empty uses this session's.
- `where`：`auto|orca|terminal` = `auto`；`model`：string = ""；`account_dir`：string = ""；`task_id`：string = ""。

#### 项目与服务

**context_resolve**

```text
Show where this session belongs: the project resolved from the working directory and its
active teams. Use it when a team id or the project id is needed. Most tools resolve the
project on their own.
```

无参数。

**project_register**

```text
Answer the question whether this working directory should become an OS project. "register"
creates the project for this directory; "decline" stops OS from asking again for it. Only the
current working directory can be registered or declined.
```

- `answer`：`register|decline`，必填；`name`：string = ""。Project name, the directory name by default; `description`：string = ""。

**os_health_check**

```text
Check whether the local OS service is running and is the one this session should use, and
report token-attribution coverage. Use it when OS tools fail or answer strangely.
```

- `json_scan_rows`：integer ≥ -1 = -1。Rows per table scanned for damaged JSON; 0 scans all.

**os_restart_api**

```text
Restart the local OS service on its current port. Other sessions lose the service for a few
seconds. It is refused while agents are busy unless force is set; dry_run only checks that the
replacement can start.
```

- `force`：bool = false；`dry_run`：bool = false；`source_root`：string = ""。Start from this source checkout instead of the registered installation.

**os_config_change**

```text
Apply a change to the user's OS installation that the user has approved, in two calls. The
first call, without confirm_token, returns a preview of every file it would write and a token
valid for 10 minutes. After the user agrees to that preview, the second call with the token and
the user's own words applies it; files are backed up beside themselves first. If anything
changed since the preview, a new preview is needed.
```

- `change`：`sync_installed_copies|update_codex_adapter`，必填；`confirm_token`：string = ""；`user_quote`：string = ""。

**notice_list**

```text
List the notices OS has shown the user, each with its line, action phrase and key. Act on a
notice as its line asks. key returns one notice in full.
```

- `status`：`active|all|cleared|dismissed|snoozed|expired` = `active`；`limit`：1–100 = 20；`key`：string = ""。

**notice_dismiss**

```text
Stop showing one notice, for good or for a number of hours, when the user does not want to see
it. A notice whose cause comes back later appears again under a new key.
```

- `key`：string，必填；`hours`：number ≥ 0 = 0。0 dismisses for good.

核心以外的工具在第 2 期按同一套规则改写。第 1 期只修两处会误导模型的描述：

- 生态的 D07、D08。它们在任务 c78ff212 的并入记录里，与「包内合并暂停」不冲突，因为改的是错误文案，不是合并。
- `failure_analysis` 等工具描述里的沿革句。

### 3.9 两家宿主的差别

| 方面 | Claude Code | Codex |
|---|---|---|
| 连接 | 每个会话一个 stdio 进程 | 共享 API 进程上的 HTTP 连接，每个会话一个 MCP 会话 |
| 正常情形的加载 | 开局给全部工具名，加上最多 5 个常驻定义；其余用 ToolSearch 取 | 开局不列名字；tool_search 或 code mode 按需取 |
| 宿主把全部定义预先放进请求时 | 用户关掉检索、网关拒收、旧模型：OS 不处理（第 2 项已定） | 目录外的模型：同左 |
| `AITEAM_TOOLSETS` 写在哪（不改） | MCP 配置的 env，只管这一个会话 | API 进程的环境，管所有 Codex 连接 |
| 调用者身份 | stdio 进程就属于这一个会话，`sender`、`reader`、`author` 可省 | 每次调用的 `_meta` 都带 `thread_id`，OS 已按 thread 登记会话身份（`src/aiteam/api/channel_identity.py:287-288`），同样可省；对不上时才要模型传 |
| 调用已撤掉的旧名 | 宿主在本地拒绝：「No such tool available: … Continue without it.」（§2.2.2 实测） | 宿主在本地拒绝：`unsupported call: …` |
| alwaysLoad | 照旧（P1） | 不适用 |
| 短目录 | 不适用 | `tool_catalog_codex.py` 改为从核心表生成（引导设计的面） |

### 3.10 与使用引导设计（33b6f175）的接口

**本设计交过去的事实**：

- Codex 默认模型只收到服务说明的第一行。这一行现在点名 CC，要改成宿主中立的一句（§2.2）。
- 核心 27 个工具的名单与新名字。
- 全部工具都注册、都能被检索到，服务说明不需要写开组方法。

**引导设计的面里要跟着改的点名**：

- 开场简报：`project_create`、`dismiss_project_registration` 改为 `project_register`；
- 未读提示与 Codex 回合结束的投递：`channel_unread`、`channel_read_ack` 改为 `channel_inbox`；
- Codex 短目录；
- 服务说明里点名的旧名，例如 `task_execution_trace`、`memory_list`；
- 技能 os-channel；命令 /os-status、/os-task；
- hook 里点名 `memory_list` 的三份副本（I1，三份必须同步）。

机检见 §4.5 第 1 条。

**已经写进工具描述的引导句**：任务 01b41898 规定了一句宿主中立的话，写在 `channel_send` 的描述里：「同一宿主的会话之间优先用宿主自带的通信方式；信道用于不同宿主之间」。

## 4. 迁移与验收

### 4.1 施工分期

| 期 | 内容 | 能不能独立合入 |
|---|---|---|
| 0 | 不依赖拍板的缺陷修复：<br>- 任务写工具透传 `violations`；<br>- 安全策略的报错带上字段与命中片段；<br>- 查不到 id 时说明它实际是什么对象；<br>- 接受 `task-<前缀>` 形式的任务 id | 能。属于纯内部的修复与报错改进，不改工具集合 |
| 1 | - 合并 M1–M7 与拆分 D1；<br>- 7 个工具退役；<br>- 调用旧名时的报错；<br>- 核心 27 个的参数、返回与描述定稿；<br>- `unified_search` 默认只搜本项目（S6）；<br>- 从 `_meta` 认出 Codex 的调用者；<br>- OS 提示里的点名同步更新（与引导设计同批）；<br>- 新机检 | 必须在一个版本内完成：撤旧名与新名上线如果不在同一个版本，中间会有一段时间，提示点的工具并不存在。这一期之后注册 114 个 |
| 2 | 其余 87 个工具按同一套规则改写描述与参数 | 能，可以按组分批 |

### 4.2 旧名在仓库里的引用

第 1 期必须一起改的面（测试与已入库的设计文档另外随改）：

| 旧名 | 技能、命令、模板 | hook（含三份副本） | Codex 适配器 | 服务端文字与其他代码 | README 与安装说明 | 脚本 |
|---|---|---|---|---|---|---|
| `channel_unread` | os-channel 技能 | `channel_unread.py`、`hook_versions.py`、`hooks.json`、`session_bootstrap.py` | `README.md`、`channel_unread_codex.py` | 4 个文件 | 双语 README | `install.py`、`scripts/check_reader_identity.py` |
| `channel_read_ack` | os-channel 技能 | `channel_unread.py` | `README.md`、`channel_unread_codex.py`、`codex_completion_delivery.py` | 9 个文件，含 `channel_identity_observer.py` 的 `ACK_TOOL` | 双语 README | `scripts/check_wake_push.py`、`scripts/smoke_wake_push.py` |
| `project_create`、`dismiss_project_registration` | — | `session_bootstrap.py` | — | 7 个文件 | 双语 README | `scripts/gen_tool_docs.py` |
| `memory_list` | — | `hook_core.py`、`inject_subagent_context.py`、`user_notice.py` | 同名三个文件与 `tool_catalog_codex.py` | 4 个文件 | 双语 README | — |
| `task_run`、`task_execution_trace` | `/os-task` 命令 | — | `tool_catalog_codex.py` | 3 个文件 | 双语 README | `scripts/gen_tool_docs.py` |
| `channel_mentions`、`decision_log` | — | — | — | 2 个文件 | 双语 README | — |

另外要同步：

- `plugin/.claude-plugin/plugin.json` 的描述，现在写着「127 MCP tools (including 42 ecosystem research tools)」；
- I6 检查的 README 工具数；
- `tests/unit/test_toolsets.py` 的 `TOTAL_TOOLS` 与 `DEFAULT_HARD_CAP`；
- 服务说明测试里的能力清单。

逐文件清单由附录 B 的引用扫描脚本生成，施工时重跑一次。

### 4.3 新装、升级、回退

| 路径 | Claude Code | Codex |
|---|---|---|
| 新装 | 不用设置任何东西。开局有 114 个工具名、最多 5 个常驻定义，其余用到时检索；新库的常驻名单为空 | 不用设置任何东西。用内置目录的模型时，开局几乎没有额外开销 |
| 升级 | 工具从 127 个变成 114 个，其余与今天相同，没有升级提示（第 3 项已定）。<br>会碰到变化的情形：<br>- 恢复升级前的旧会话时，模型照旧调旧名：宿主在本地报「No such tool available」，模型改为按描述检索，能找到新工具。<br>- 在权限设置、agent 模板的 `disallowedTools` 里单独写过旧名的：旧名不再匹配；新名第一次调用时重新确认一次。<br>- `AITEAM_TOOLSETS` 照常生效，组名不变。只有 `task_analysis` 组随退役消失，写了它的会在 stderr 收到「未知组名」警告并被忽略，与今天处理未知组名的方式相同。<br>- `unified_search` 不传参数时只搜本项目；要跨项目，传 `all_projects=true`（第 6 项已定） | 同左。另外，在 `enabled_tools`、`disabled_tools` 里写过旧名的，旧名不再匹配。Codex 的 MCP 配置不用改 |
| 回退到旧版本 | 旧名回来，新名消失。本设计不新增任何设置键或表，回退时没有东西要迁移 | 同左 |

### 4.4 验收

验收分两层：
- 零花费实测：用假模型端点自动跑，不调用真实模型；
- 真实会话：由维护者开窗口。

不用 `claude -p`、`codex exec` 一类无界面的方式跑真实模型（维护者 12-14 裁定，memo dc2c7091）。

**零花费实测**

沿用 §2.2 的做法：临时配置目录、数据目录和 CODEX_HOME，假模型端点，不碰 8000 端口。脚本放在维护目录，施工方和审查方都能重跑。

1. **工具数**：两家宿主列出的工具都是 114 个；设 `AITEAM_TOOLSETS=default` 时是 26 个，与今天的组成规则相同。
2. **开局开销**：
   - CC 检索开：源码安装时，延迟名单不超过 4,300 字；插件安装的名字前缀更长，另行记录；
   - Codex 内置目录的模型：开销不比今天高；
   - CC 检索关、Codex 用目录外模型：如实记录，不设门槛（第 2 项已定，不处理）。
3. **OS 自己的提示走得通**：在新会话里依次触发下面几种提示，模型每次照提示调用都要成功，不能出现「工具不存在」：
   - 未注册目录的开场提问；
   - 一条未读；
   - 一条要求重启服务的通知；
   - 一条 `os_config_change` 通知；
   - Codex 回合结束时的未读投递。
4. **报错可照改**：
   - 构造一个 description 里含 `../../x` 的 `task_create`，报错必须带 `field: "description"` 和命中片段；
   - 把信道消息的 id 传给 `report_read`，报错必须说出这条消息在哪个频道。
5. **旧名**：用 MCP 客户端直接调用 `channel_read_ack`，服务端的报错要指向 `channel_inbox`。在 CC 与 Codex 里调用旧名，则记录宿主在本地拒绝时的原文。
6. **跨项目搜索**：两个项目里各有一条命中，不传参数时只返回本项目的那条，传 `all_projects=true` 时两条都返回。
7. **生命周期**：
   - 从上一个发布版装好，产生使用记录后升级：工具从 127 个变成 114 个，没有升级提示，已设的 `AITEAM_TOOLSETS` 照常生效；
   - 回退到上一版：工具全部回来。

**真实会话（维护者开窗口）**

**窗口怎么开**：用维护者平常的方式开，不换服务商、不加参数、不改配置。
- Claude Code 用维护者平常登录的 Claude 账号和它的默认模型；
- Codex 用平常的登录和它的默认模型。
- 两个窗口都在同一个验收目录里启动。这个目录放在仓库外面，里面不放 CLAUDE.md、AGENTS.md，用来模拟新用户。

| 时机 | 窗口 | 在窗口里做什么 |
|---|---|---|
| 发版前（旧工具面） | 1. Claude Code | 粘贴甲的 Claude Code 版，等它做完 |
| 发版前 | 2. Codex，与窗口 1 同时开 | 粘贴甲的 Codex 版，等它做完 |
| 发版后（新工具面） | 3. Claude Code，换一个新的验收目录 | 粘贴甲；做完后再粘贴乙 |
| 发版后 | 4. Codex，与窗口 3 同目录、同时开 | 粘贴甲；做完后再粘贴乙 |

**准备工作由施工方做，不占用维护者**：

- 准备两个验收目录，发版前、发版后各一个。每个目录都要预先注册成 OS 项目，并放一份种子报告，写库的命令交由 Leader 执行。
  - 预先注册的原因是两个窗口同时开在同一个目录里：如果让窗口自己注册，两边会抢着注册。
  - 未注册目录的开场提问改由零花费实测的第 3 条验证。
- 甲、乙两段要粘贴的话，每段按宿主各写一版，只有窗口称呼和任务标题的前缀不同，便于区分两边建的东西。
- 每段话的开头都写明三条约束：
  - 只在本项目里操作；
  - 记偏好只存本项目；
  - 留言只发给同一目录里另一宿主的窗口。
- 每道题做完输出一行结果，拿不准就按最合理的假设做，并在那一行注明。
- 题目只写用户的说法，不写工具名，所以同一段话在新旧工具面上都能用。
- 答案表（每道题第一次应该选哪个工具、关键参数是什么，新旧工具面各一列）放在维护目录里，验收目录里不放，窗口读不到。

**甲：12 道**

按下面的顺序做。留言放在第 2 题，查留言放在第 12 题，这样不管哪边先做完，对方的留言都已经到了。

1. 确认本项目；
2. 给另一宿主的窗口留言；
3. 建三个有依赖的任务；
4. 在任务上记一条决定；
5. 记一条只对本项目生效的偏好；
6. 找到预先放好的报告，并说出它的结论；
7. 完成一个任务；
8. 查一个任务的状态；
9. 按优先级列出未完成的任务；
10. 检查服务，只检查不重启；
11. 列出当前提示，只看不处理；
12. 查未读留言并标为已读。

**乙：4 道留出题**，只在发版后的窗口里做：

1. 存一份调研报告；
2. 列出某个任务上记过的历次决定；
3. 撤掉第 5 题记的偏好；
4. 在本目录拉起一个另一宿主的新会话，只让它回复一句话。

**数据怎么取**：

- 维护者不用记录任何东西。
- 施工方按验收项目和时间段取数，脚本只读：
  - 先把库在线备份到临时目录，再从 OS 的调用记录里取每次调用的工具、状态和报错。
  - 返回字数在库里只存了前 500 字，所以完整字数从两家宿主的会话记录里取，同样只读。
- 每道题统计四项：第一次调用是否选对工具、参数被拒的次数、调用次数、返回总字数。
- 验收结束后删掉验收项目和临时库副本。删除验收项目由 Leader 或维护者执行。

**通过标准**：

- 乙的 4 道留出题，在窗口 3、4 里第一次就选对工具的比例不低于 90%，即 8 次都选对；没有参数结构错误。
- 窗口 3、4 做甲，各项指标都不比窗口 1、2 差。

### 4.5 防止再膨胀的机检

新增一条机检，施工时取下一个空号，同时有 pytest 与 `check_invariants.sh` 两个入口。

1. **OS 自己的提示点名的工具都是注册了的现名**（R-C）。
   - 扫描范围：hook 源码（三份副本）、`services/notices/catalog.py`、`_instructions.py`、Codex 短目录、`plugin/commands`、`plugin/skills`、agent 模板、双语 README。
   - 撤掉的旧名只允许出现在 CHANGELOG、已入库的设计文档，以及旧名报错的对照表和它的测试里。
2. **描述与参数**：
   - 描述里不出现宿主名，参数的枚举取值除外；
   - 不出现加粗，不出现 MUST、NEVER、必须、绝不一类的词；
   - 不出现日期和改版经过一类的词；
   - 单个描述不超过 1,200 字；
   - 名为 `status`、`priority`、`horizon`、`fields`、`kind`、`scope`、`type`、`order`、`sort`、`report_type`、`action` 的参数必须带枚举；
   - 名为 `project_id`、`team_id`、`sender`、`reader`、`author` 的参数不得必填。

   适用范围是一张只增不减的名单。第 1 期是核心 27 个；第 2 期每改完一组，就把这一组加进名单。
3. **名字长度**：工具名加上 `mcp__ai_team_os__` 后不超过 64 字。

已有机检的调整：

- I9（参数要有描述）不变；
- `test_toolsets.py` 的 `TOTAL_TOOLS` 改为 114，`DEFAULT_HARD_CAP` 不变；
- 服务说明测试不变（点名的工具必须存在）。

## 5. 减法清单（单列）

| # | 减掉什么 | 回退的既有决定与出处 | 数据 | 状态 |
|---|---|---|---|---|
| S1–S3 | 上一稿的三条（宿主退回全量时改给精简工具面、老用户升级后的组、默认面比 41 个少） | — | — | 已取消：第 1–3 项定为全部注册、不做兜底、老用户不改（memo fce7e790）。编号保留，不复用 |
| S4 | 合并后撤掉 9 个旧名：`task_run`、`task_execution_trace`、`memory_list`、`channel_unread`、`channel_read_ack`、`channel_mentions`、`project_create`、`dismiss_project_registration`、`decision_log`。同时去掉这些参数：`task_create.task_type`、`task_run.model`、`channel_identity.task_id`、`channel_read.wake_id`、`channel_read.wake_offset`；`task_status.include_memos` 改名为 `include`；`memory_search` 的缺省范围从 global 改为继承的全部（M5） | docs/tool-loading-design.md §2.5「改名保留原名反查」；`channels.py` 里「ack 单独成工具」的说明 | 9 个旧名近 90 天调用 2,475 次，其中 `channel_read_ack` 1,938 次、`channel_unread` 477 次；它们的能力全部由新工具接住 | 已定：当场撤掉，报错指向新名（memo dc2c7091） |
| S5 | 退役 7 个工具（见下表） | 任务 c78ff212 的退役审查 | 见下表 | 已定：全部退役（memo dc2c7091） |
| S6 | `unified_search` 默认只搜本项目，跨项目改为显式参数 | 现状是不传 `project_id` 时搜全部项目（`src/aiteam/mcp/tools/links.py:85`、`src/aiteam/api/routes/search.py:21`） | 与「项目隔离：各项目互不串台」的承诺一致 | 已定：默认只搜本项目，跨项目显式传 `all_projects=true`（memo 2eecb1e5） |
| S7 | 任务写工具的默认回执由 `all` 改为 `compact`，不再回显输入 | docs/tool-loading-design.md §1.7 | 精简回执保留服务端算出的全部状态；`fields="all"` 仍可取全量 | 随第 1 期做，不单列拍板 |

S5 逐项（零调用的判断已排除断链、迁移、口径三种成因，见 §2.3）：

| 工具 | 上线 | 07-06 以来的调用 | 现在有什么替代 | 处置（已定） |
|---|---|---|---|---|
| `find_skill` | 03-21 | 0 | 宿主自带的技能列表；它查的是随 OS 打包、已经过时的第三方目录 | 退役，连同打包的目录数据 |
| `agent_template_list` | 03-20 | 0 | 宿主自己列 agent 模板（只对 CC 有意义） | 退役 |
| `agent_template_recommend` | 03-20 | 0 | 同上 | 退役，与 task-matches 端点、`auto_assign` 一起处理（c78ff212 memo ddb739f8） |
| `agent_reuse_recommend` | — | 1（09-09） | 派工方自己判断是否唤醒原作者；只对能恢复子 agent 的宿主有意义 | 退役；水位数据本身保留（docs/agent-reuse-watermark-design.md 的其余部分不受影响） |
| `diagnose_task_failure` | 04-03 | 0 | `task_status(include=["timeline"])` | 撤掉工具，内部函数保留 |
| `failure_analysis` | 03-20 | 0（描述自称 Frozen） | 看门狗在内部自己调用 | 撤掉工具，看门狗的内部调用保留 |
| `prompt_effectiveness` | 04-04 | 0 | 无人使用 | 退役 |

briefing 的 4 个工具不在此列：它们的去留随待决请求设计（c6750286）定，本设计只把它们归进 briefing 组。

## 6. 待拍板清单

第 1–7 项已定，只剩第 8 项待拍板。

**1. 新用户装好后，agent 默认拿到哪些 OS 工具（已定）**

- 结论：全部注册（退役后 114 个），交给宿主按需加载。维护者 12-14 原话：「渐进式加载？现在就已经是这样了？那就没问题」，见 memo fce7e790。
- 依据：两家宿主默认都在做渐进式加载（§2.2.1）。执行细节见 §3.2。

**2. 宿主把全部工具预先放进每次请求时，要不要兜底（已定）**

- 结论：不做兜底。维护者原话：「不用管，这属于用户自己调整了」，见 memo fce7e790。
  - 不做精简工具面、不加开组工具、不加设置页的卡片，也不在会话中途增减工具；
  - docs/tool-loading-design.md §2 的「不做动态元工具、不做运行时 listChanged」继续有效。
- 依据：§2.2.1、§2.2.2 的实测。

**3. 老用户升级后看到什么（已定）**

- 结论：什么都不改，也不提示。`AITEAM_TOOLSETS` 维持现状。改名和合并的工具，靠调用旧名时的报错指向新名（第 4 项）。
- 维护者原话：「全部工具只有list对吧，现在已经是渐进式的话那就不需要改，不用提示」，见 memo fce7e790。
- 升级时会碰到变化的几种情形见 §4.3。

**4. 合并以后，旧工具名要不要再留一个版本（已定）**

- 结论：当场撤掉，不留过渡。同一版本里把技能、命令、hook、README 里的引用全部改完；调用旧名时，报错指向新名。维护者 12-14 裁定「可以」，见任务 72ba8f77 的 memo dc2c7091。
- 报错原文：「工具 channel_read_ack 已并入 channel_inbox：读未读并标记已读用 channel_inbox」。
- 这条报错只有在调用真的送到服务端时才会出现，例如外部脚本或其他 MCP 客户端调用旧名。Claude Code 与 Codex 会在本地先拒掉不在列表里的工具，这时模型看到的是宿主自己的报错，然后按描述检索到新工具（§3.9、§4.3）。
- 执行细节见 §3.3、§4.2 与减法 S4。

**5. 7 个长期没人用的工具要不要退役（已定）**

- 结论：全部退役。维护者 12-14 裁定「可以退役」，见 memo dc2c7091。
  - `find_skill` 连同它打包的目录数据一起撤掉；
  - `agent_template_list`、`agent_template_recommend`、`agent_reuse_recommend`、`prompt_effectiveness` 退役；
  - `diagnose_task_failure`、`failure_analysis` 只撤工具入口，内部能力保留。
- 退役后 README 里的工具数从 127 变成 114。
- 执行细节见减法 S5 表。

**6. 跨项目搜索默认搜哪里（已定）**

- 结论：`unified_search` 默认只搜本项目，要跨项目时显式传 `all_projects=true`。维护者 12-14 原话「6可以」，见 memo 2eecb1e5。
- 依据：OS 承诺「各项目的任务、记忆、报告互不串台」，但现在不指定项目时会搜全部项目。
- 用户看到的变化：本项目里没搜到时，返回的最后一行写「本项目里没有匹配；要搜全部项目，传 all_projects=true」。
- 执行细节见减法 S6。

**7. 工具描述统一用哪种语言（已定）**

- 结论：统一英文。维护者 12-14 裁定「英文吧」，见 memo dc2c7091。
- 返回内容里的提示文字仍跟随服务端现有的语言，另议（§7）。

**8. 验收时请维护者开哪几个窗口（待拍板）**

- 背景：
  - 上一稿想用无界面的自动会话（`claude -p`、`codex exec`）接真实模型跑 64 次。维护者 12-14 否了这个做法，原话是「不要用 -p 的自动化，你需要测试我给你开窗口，codex或者claude」，见 memo dc2c7091。
  - 能用假模型证明的部分，照常自动跑，不花模型费用（§4.4「零花费实测」）。
  - 只有「真实模型会不会选对工具、填对参数」需要真实窗口。
- 要定：批不批下面的窗口方案。
- 窗口怎么开：
  - 都用维护者平常的方式开，不换服务商、不加参数：Claude Code 用平常登录的 Claude 账号和默认模型，Codex 用平常的登录和它的默认模型。
  - 两个窗口同时开在一个专门的验收目录里。这个目录在仓库外面，已经预先注册成一个单独的 OS 项目，做完整个删掉。
- 一共 4 个窗口：
  - 发版前：Claude Code、Codex 各开一个，各自粘贴一段准备好的话（12 道题），等它做完；
  - 发版后：换一个新的验收目录，两家各开一个，先粘贴同样的 12 道题，再粘贴 4 道新题。
- 维护者不用记录任何东西，数据从 OS 自己的调用记录和会话记录里只读地取。
- 选项：
  - A，4 个窗口（推荐）：有新旧对照，也有发版前没见过的留出题。
  - B，只开发版后的 2 个窗口：少开两个，但没有旧工具面的对照，「改得更好用了」只能拿绝对数说。
  - C，只做零花费部分：选对率没有证据。
- 推荐 A。

## 7. 未决与后续项

- **`isError`**：MCP 规范要求，工具执行失败时在结果里标 `isError: true`。现在的失败只是普通内容里的 `success: false`。改之前，先查清两家宿主收到 `isError` 结果时会触发哪些 hook 事件，因为 OS 的调用台账和身份观察都靠 hook。这一条单独立项，不进第 1 期。
- **安全规则误伤自由文本**：路径穿越规则会拦下任务描述、报告正文里正常的相对路径。放宽它属于削弱机检，要单独上墙议定。本设计只让报错说清是哪里被拦。
- **返回内容的语言**：API 的报错与提示目前是中文。面向海外用户的提示用什么语言，另议。
- **`AITEAM_TOOLSETS=default` 下提示点名的工具不在组里**：这与今天相同，维持现状（第 3 项已定）。今天的情况是 `channel_read_ack`、`project_create` 不在 `default` 里（§2.4），合并后换成 `channel_inbox`、`project_register` 不在。要不要把它们加进 `default`，另议。
- **宿主本地拒掉旧名时，报错不含新名**：如果发版后的真实会话显示模型找不到新工具，再议怎么补，例如在服务说明里加一行改名对照。
- **outputSchema**：任务 f1a77c4a 的候选就是本文的核心 27 个，等核心定稿再做。
- **实测未覆盖**：
  - Claude Code 的 `auto:N` 阈值档；
  - 有 alwaysLoad 常驻工具的旧库；
  - Codex 走官方后端（用 ChatGPT 账号登录）的情形；
  - Claude Code 走 HTTP 传输时收不收得到通知。
- **测试数据进了生产库**：`meetings` 表里有 8 行 11-30 的「API测试会议」，说明当天有测试写进了生产库。这与本设计无关，另行登记。

## 附录 A　逐个工具盘点

「核心」列标「是」的 27 行，即本文定稿描述的高频工具（§3.1）。

列说明：

- 「描述首句」照录原文；
- 「典型返回字符」取自本机 Claude Code 会话记录里真实调用结果的中位数，括号里是样本数；
- 「调用」取自 `agent_activities`，07-06 起，两家合计；
- 五问发现由脚本按 §1.1 的五问初筛，§2.5 是人工复核后的要点：
  - Q1 列出程序可认定的参数名；
  - Q2 列出该是枚举而不是的参数；
  - Q3 是描述点名其他工具的个数；
  - Q4 是回显或超长返回；
  - Q5 是加重、宿主词、沿革词的计数。

| 工具 | 现组 | 核心 | 描述首句（原文） | 参数数 | 定义字符 | 典型返回字符（样本数） | 调用 全部/近90天/末次 | 五问发现 | 处置 |
|---|---|---|---|---:|---:|---:|---|---|---|
| channel_identity | channels | 是 | Rename this session or update the tasks it works on. | 5 | 1904 | 无样本 | 45/45/2026-12-15 | Q1:project_id；Q2:name；Q3:点名他工具1；Q5:宿主词/沿革1 | 保留；撤兼容参数 task_id |
| channel_mentions | channels | 是 | Get channel messages that mention a specific agent. | 2 | 588 | 无样本 | 38/34/2026-12-15 | Q1:agent_name | 并入 channel_read(mentioning=…)，旧名撤 |
| channel_read | channels | 是 | Read messages from a channel. | 5 | 1211 | 917（54） | 4278/4033/2026-12-15 | Q3:点名他工具1；Q5:加重3/宿主词 | 保留为纯读历史；吸收 channel_mentions（mentioning 过滤）；去掉 wake_id/wake_offset |
| channel_read_ack | channels | 是 | 把某频道的已读水位推进到你**实际读到**的那一条，清掉对应未读。 | 4 | 842 | 215（51） | 2054/1938/2026-12-15 | Q1:project_id,reader；Q3:点名他工具1；Q5:加重4/宿主词 | 并入新工具 channel_inbox（读到哪条就推进到哪条），旧名撤 |
| channel_send | channels | 是 | Send a message to a channel. | 5 | 1630 | 886（129） | 2852/2565/2026-12-15 | Q1:project_id,sender；Q3:点名他工具1；Q4:回显正文与唤醒明细；Q5:加重1/宿主词 | 保留；sender 由服务端认定；回执精简，不回显正文 |
| channel_unread | channels | 是 | 一次查询当前会话在一个项目里的全部未读，按频道列出。 | 2 | 707 | 162（7） | 502/477/2026-12-15 | Q1:project_id,reader；Q3:点名他工具1；Q5:宿主词 | 并入新工具 channel_inbox，旧名撤 |
| channel_who | channels | 是 | Find sessions to mention. Each identity has name, tasks, harness, | 9 | 3459 | 2941（3） | 90/90/2026-12-15 | Q1:project_id,session_id；Q5:宿主词 | 保留花名册；投递诊断参数拆到 channel_delivery |
| context_resolve | infra | 是 | Get the current active OS context — active project, active teams, member list. | 0 | 1013 | 无样本 | 532/421/2026-12-15 | Q5:沿革1 | 保留 |
| dismiss_project_registration | project | 是 | Mark current cwd as dismissed for project registration — won't ask again. | 1 | 910 | 无样本 | 0/0/— | Q1:cwd | 并入 project_register(answer="decline")，旧名撤 |
| memory_add | memory | 是 | Add a direction-layer memory — the team's shared, cross-task standing preferences. | 6 | 2599 | 570（13） | 156/54/2026-12-15 | Q2:kind,scope；Q3:点名他工具2；Q5:加重17/沿革1 | 保留；kind/scope 枚举，scope 改必填；描述重写 |
| memory_invalidate | memory | 是 | Invalidate a direction-layer memory — mark it invalid without deleting. | 3 | 1163 | 401（1） | 34/9/2026-12-15 | Q3:点名他工具1；Q5:加重8/沿革1 | 保留；描述重写 |
| memory_list | memory | 是 | List direction-layer memories — valid entries by default, grouped by kind. | 2 | 748 | 8600（7） | 36/15/2026-12-11 | Q2:kind；Q4:返回中位>5k | 并入 memory_search，旧名撤 |
| memory_search | memory | 是 | Search memory entries within one scope, ranked by BM25. | 4 | 1514 | 2381（10） | 136/86/2026-12-14 | Q2:scope；Q3:点名他工具2；Q5:加重2 | 保留；吸收 memory_list（query 留空=列出本会话继承的全部） |
| notice_dismiss | notices | 是 | Stop showing one notice: for good, or for a number of hours. | 2 | 780 | 无样本 | 2/2/2026-09-25 | Q3:点名他工具1 | 保留 |
| notice_list | notices | 是 | List the notices OS shows the user (the "list OS notices" action phrase). | 3 | 1051 | 8844（5） | 8/8/2026-12-07 | Q2:status；Q4:返回中位>5k | 保留 |
| os_config_change | infra | 是 | Change the user's OS installation after the user approved a preview. | 3 | 1596 | 无样本 | 18/18/2026-10-20 | Q2:change；Q5:宿主词 | 保留 |
| os_health_check | infra | 是 | Check the health status of the AI Team OS API service. | 1 | 883 | 2776（3） | 42/24/2026-11-29 | Q5:沿革1 | 保留 |
| os_restart_api | infra | 是 | Restart the local API on its current port using the registered installation. | 3 | 744 | 111（52） | 246/103/2026-12-14 | — | 保留 |
| project_create | project | 是 | Create a new project with a default Phase automatically created. | 3 | 1047 | 无样本 | 7/7/2026-11-26 | Q3:点名他工具1 | 与 dismiss_project_registration 合成 project_register，旧名撤 |
| report_list | reports | 是 | List saved reports, optionally filtered by author, topic, or type. | 4 | 974 | 906（26） | 224/145/2026-12-15 | Q1:author；Q2:report_type | 保留；report_type 枚举 |
| report_read | reports | 是 | Read the full content of a saved report by ID. | 1 | 543 | 7884（142） | 2004/937/2026-12-15 | Q4:返回中位>5k | 保留；查不到时说明该 id 实际是什么对象 |
| report_save | reports | 是 | Save a research/analysis report to the database. | 6 | 1197 | 291（259） | 1479/1018/2026-12-15 | Q1:team_id,author；Q2:report_type | 保留；author 缺省由服务端认定；report_type 枚举 |
| session_launch | channels | 是 | Open a new interactive session with a first message in a project directory. | 7 | 1412 | 无样本 | 0/0/— | Q1:cwd；Q5:宿主词 | 保留 |
| task_create | task | 是 | Create a new task in a project (not bound to a team). | 14 | 2379 | 581（182） | 1817/1135/2026-12-15 | Q1:project_id；Q2:priority,horizon,fields；Q3:点名他工具2；Q4:回显全字段；Q5:宿主词/沿革2 | 保留；吸收 task_run（team_id）；默认精简回执；priority/horizon 枚举 |
| task_create_batch | task | 是 | Create an atomic task batch; retrying the same key and payload replays it. | 4 | 955 | 2477（8） | 183/183/2026-12-15 | Q1:project_id；Q2:fields；Q4:回显全字段；Q5:沿革1 | 保留；默认精简回执 |
| task_execution_trace | task | 是 | Get a task's execution timeline — plain, or with checkpoints + stats. | 2 | 833 | 无样本 | 4/4/2026-10-17 | — | 并入 task_status(include=["timeline","stats"])，旧名撤 |
| task_list_project | task | 是 | Get the task wall — project-scoped by default, team-scoped on request. | 9 | 2837 | 12207（12） | 680/354/2026-12-15 | Q1:project_id,team_id；Q2:horizon,priority,status,fields；Q3:点名他工具3；Q4:返回中位>5k；Q5:加重1 | 保留；status/priority/horizon 枚举 |
| task_memo_add | task | 是 | Add a memo record to a task — for tracking progress, recording decisions, marking issues. | 6 | 1378 | 314（1344） | 13429/7989/2026-12-15 | Q1:author；Q2:fields；Q5:沿革1 | 保留；author 缺省改为由服务端认定 |
| task_memo_read | task | 是 | Read a task's memos, newest first, 10 per call by default. | 6 | 1461 | 2463（363） | 3247/1938/2026-12-15 | — | 保留 |
| task_run | task | 是 | Put a task on a team's wall. Despite the name, nothing executes it. | 14 | 2361 | 无样本 | 7/0/2026-09-09 | Q1:team_id；Q2:priority,horizon,fields；Q3:点名他工具1；Q4:回显全字段；Q5:宿主词/沿革1 | 并入 task_create(team_id=…)，旧名撤 |
| task_status | task | 是 | Get one task's full record; its memo history comes as a count plus the latest memo. | 2 | 853 | 1646（151） | 2660/2401/2026-12-15 | Q3:点名他工具1 | 保留；吸收 task_execution_trace（include 参数） |
| task_update | task | 是 | Update task fields; omitted values stay unchanged, empty text clears. | 15 | 2596 | 692（307） | 4040/3242/2026-12-15 | Q2:status,priority,horizon,fields；Q4:回显全字段；Q5:沿革1 | 保留；status/priority/horizon 枚举；默认精简回执 |
| unified_search | links | 是 | Search across all OS knowledge: task memos, reports, and tasks. | 3 | 1043 | 2944（37） | 852/766/2026-12-14 | Q1:project_id；Q3:点名他工具1 | 保留 |
| agent_activity_query | agent |  | Query Agent activity records for a team. | 4 | 1381 | 无样本 | 46/33/2026-11-19 | Q1:team_id,agent_id；Q2:fields；Q5:加重1 | 移出缺省 |
| agent_list | agent |  | List a team's members - live roster first, offline history on request. | 6 | 1826 | 无样本 | 46/7/2026-12-07 | Q1:team_id；Q2:fields；Q5:加重1 | 移出缺省 |
| decision_log | analytics |  | Query team decision log — task assignments, approach selections, Agent scheduling decisions. | 3 | 806 | 无样本 | 1/0/2026-09-07 | Q1:team_id | 并入 event_list(type=…)，旧名撤 |
| event_list | infra |  | List recent events in the system, optionally filtered. | 6 | 1535 | 无样本 | 23/4/2026-09-29 | Q1:project_id；Q2:type,source,fields；Q5:加重1 | 移出缺省；吸收 decision_log（type 过滤） |
| link_query | links |  | Query cross-domain reference edges for an object (who references it / what it references). | 4 | 970 | 无样本 | 11/7/2026-12-12 | Q2:kind,direction | 保留 |
| link_trace | links |  | Trace the reference neighborhood of an object (undirected fanout, depth <= 2). | 4 | 972 | 无样本 | 1/1/2026-09-20 | Q2:kind | 保留 |
| usage_attribution | analytics |  | Report token usage together with how much of it can actually be accounted for. | 4 | 1777 | 2399（1） | 12/7/2026-12-04 | Q2:scope,population | 保留 |
| usage_reconciliation | analytics |  | 按需对账保存的 Codex journal、登记 agent 与外部执行；只读。 | 5 | 955 | 无样本 | 0/0/— | Q1:project_id；Q5:宿主词 | 保留 |
| verify_completion | watchdog |  | Verify whether a task is truly complete. | 1 | 689 | 无样本 | 5/1/2026-10-09 | Q3:点名他工具1 | 保留 |
| workflow_get | workflows |  | Get a Workflow run's archive (totals + summary/result + per-agent telemetry). | 4 | 1483 | 无样本 | 4/0/2026-08-30 | Q2:fields；Q5:加重1/宿主词 | 保留 |
| workflow_list | workflows |  | List CC ultracode/Workflow runs tracked by the OS observability layer. | 3 | 1316 | 无样本 | 5/0/2026-08-30 | Q1:project_id；Q2:status；Q5:宿主词 | 保留 |
| workflow_reconcile | workflows |  | Reconcile finished Workflow runs from disk into the OS (repair after OS was offline). | 2 | 861 | 无样本 | 4/0/2026-07-13 | Q1:session_id,project_dir；Q5:宿主词 | 保留 |
| agent_update_status | agent |  | Update an Agent's running status. | 2 | 914 | 无样本 | 1/1/2026-10-10 | Q1:agent_id；Q2:status；Q3:点名他工具1 | 保留 |
| memory_reconcile_apply | memory |  | 按需整理·应用：批量执行 LLM 精判确认后的操作（确定性，幂等）。 | 3 | 1773 | 无样本 | 10/0/2026-08-11 | Q3:点名他工具1；Q5:加重2/宿主词/沿革1 | 保留 |
| memory_reconcile_candidates | memory |  | 按需整理·粗筛：返回情景层候选组 + 方向层清单 + 蒸馏素材 + 操作说明。 | 4 | 1844 | 无样本 | 11/0/2026-09-02 | Q3:点名他工具1；Q5:加重8/宿主词/沿革1 | 保留 |
| model_config_get | infra |  | Get model governance state: available models (auto-discovered from | 1 | 749 | 无样本 | 1/0/2026-07-27 | Q5:宿主词 | 保留 |
| model_config_set | infra |  | Set the default startup model for new CC sessions (writes the | 1 | 708 | 无样本 | 0/0/— | Q5:宿主词 | 保留 |
| project_delete | project |  | Delete a project and everything filed under it. Irreversible. | 1 | 868 | 无样本 | 2/0/2026-09-14 | Q1:project_id | 保留 |
| project_list | project |  | List all projects in the system. | 0 | 392 | 2766（1） | 24/14/2026-12-15 | — | 移出缺省 |
| project_summary | project |  | Get a quick project summary: status (active/inactive), teams, top tasks. | 1 | 465 | 无样本 | 7/3/2026-10-31 | Q1:project_id | 移出缺省 |
| project_update | project |  | Update a project's name, description, or root_path. | 4 | 850 | 无样本 | 3/1/2026-11-11 | Q1:project_id | 移出缺省 |
| team_list | team |  | List teams — active ones by default, newest first. | 4 | 1126 | 无样本 | 17/4/2026-10-30 | Q2:fields,status；Q5:加重1/宿主词 | 移出缺省 |
| team_status | team |  | Get a team's status summary — team info + members + active tasks. | 5 | 1376 | 无样本 | 14/0/2026-09-09 | Q1:team_id；Q2:fields；Q3:点名他工具1；Q5:加重1 | 移出缺省 |
| briefing_add | briefing |  | Park a decision for the user while the user is NOT in the conversation. | 6 | 1630 | 无样本 | 11/0/2026-07-28 | Q2:recommendation,urgency；Q3:点名他工具1；Q5:加重1 | 保留，去留随待决请求设计定 |
| briefing_dismiss | briefing |  | Dismiss a Leader Briefing item (no action needed). | 1 | 446 | 无样本 | 0/0/— | — | 保留，去留随待决请求设计定 |
| briefing_list | briefing |  | List Leader Briefing items. Default shows pending items for user review. | 3 | 1080 | 无样本 | 14/8/2026-10-30 | Q1:project_id；Q2:status | 保留，去留随待决请求设计定 |
| briefing_resolve | briefing |  | Record the user's answer to a pending decision and close it. | 2 | 784 | 无样本 | 2/2/2026-09-24 | — | 保留，去留随待决请求设计定 |
| feedback_account | feedback |  | See which way feedback goes to GitHub and as whom, or sign OS's own GitHub authorization out. | 1 | 857 | 无样本 | 0/0/— | Q2:action；Q3:点名他工具1 | 移出缺省 |
| feedback_draft | feedback |  | Draft feedback to the AI Team OS maintainers: a bug as a GitHub Issue, an idea in Discussions (Ideas). | 10 | 2768 | 无样本 | 4/4/2026-11-26 | Q1:author；Q2:kind；Q3:点名他工具1；Q5:加重1/宿主词 | 移出缺省 |
| feedback_list | feedback |  | List the feedback filed from OS, newest first: kind, title, status, GitHub number and URL. | 2 | 777 | 无样本 | 1/1/2026-11-26 | Q2:status | 移出缺省 |
| feedback_submit | feedback |  | Publish a draft from feedback_draft, once the user confirms it in the client's own dialog. | 1 | 1186 | 无样本 | 0/0/— | Q3:点名他工具1 | 移出缺省 |
| asset_backup_run | assets |  | Compare an enrolled config folder now and back up whatever changed. | 1 | 616 | 无样本 | 0/0/— | Q3:点名他工具1 | 保留 |
| asset_backup_status | assets |  | Show the workflow backup: enrolled config folders, what each has backed up, what it has not. | 1 | 808 | 无样本 | 0/0/— | Q2:host；Q5:宿主词 | 保留 |
| asset_root_enroll | assets |  | Enroll a Claude Code config folder into the workflow backup, or stop backing it up. | 4 | 1385 | 无样本 | 0/0/— | Q2:action；Q5:宿主词 | 保留 |
| asset_scan_resolve | assets |  | Answer a secret-scan hit that held a file back. Only on the user's explicit word. | 3 | 1051 | 无样本 | 0/0/— | Q2:action；Q3:点名他工具1 | 保留 |
| debate_code_review | meeting |  | Start a debate-style code review for a specific file or change. | 6 | 1592 | 无样本 | 0/0/— | Q1:team_id；Q3:点名他工具1 | 冻结包，原样保留 |
| debate_start | meeting |  | Start a structured 4-round debate meeting between an Advocate and a Critic. | 5 | 1443 | 无样本 | 1/0/2026-08-03 | Q1:team_id；Q3:点名他工具1 | 冻结包，原样保留 |
| meeting_attendance_check | meeting |  | Check which expected participants have spoken in the current round. | 1 | 940 | 无样本 | 2/0/2026-09-11 | Q3:点名他工具3 | 冻结包，原样保留 |
| meeting_conclude | meeting |  | Conclude a meeting, marking it as completed. | 4 | 1199 | 无样本 | 2/0/2026-08-03 | Q3:点名他工具2 | 冻结包，原样保留 |
| meeting_create | meeting |  | Create a team meeting and return a ready-to-use dispatch_plan for spawning participant Agents. | 7 | 2104 | 无样本 | 3/0/2026-09-14 | Q1:team_id；Q3:点名他工具1；Q5:宿主词/沿革1 | 冻结包，原样保留 |
| meeting_list | meeting |  | List meetings for a team, optionally filtered by status. | 2 | 595 | 无样本 | 12/0/2026-08-03 | Q1:team_id；Q2:status | 冻结包，原样保留 |
| meeting_read_messages | meeting |  | Read a meeting's discussion messages, oldest first. | 2 | 765 | 无样本 | 20/0/2026-09-11 | — | 冻结包，原样保留 |
| meeting_send_message | meeting |  | Send a discussion message in a meeting. | 6 | 1613 | 无样本 | 28/0/2026-09-11 | Q1:agent_id,caller_agent_id,agent_name；Q3:点名他工具2 | 冻结包，原样保留 |
| meeting_template_list | meeting |  | List available meeting templates and their round structures. | 0 | 418 | 无样本 | 0/0/— | — | 冻结包，原样保留 |
| meeting_update | meeting |  | Update a meeting's topic or participant list. | 4 | 1116 | 无样本 | 0/0/— | Q3:点名他工具4 | 冻结包，原样保留 |
| ecosystem_apply_architecture_md | ecosystem |  | Stage 1 writeback — submit architecture_md OR report failure. | 4 | 1212 | 无样本 | 0/0/— | Q1:agent_id | 包内合并已暂停，原样保留 |
| ecosystem_apply_debate_result | ecosystem |  | Stage 2 writeback — submit debate conclusion to advance to ``debated``. | 6 | 1162 | 无样本 | 0/0/— | Q1:agent_id | 包内合并已暂停，原样保留 |
| ecosystem_apply_quality_review | ecosystem |  | Submit quality review result and release the claim lock. | 4 | 903 | 无样本 | 0/0/— | Q2:recommendation | 包内合并已暂停，原样保留 |
| ecosystem_apply_shallow_summary | ecosystem |  | Stage 0 worker callback: write back a shallow summary OR report a failure. | 7 | 1740 | 无样本 | 13/0/2026-07-14 | — | 包内合并已暂停，原样保留 |
| ecosystem_claim_review | ecosystem |  | Claim the next shallow_done repo for quality review. | 2 | 829 | 无样本 | 1/0/2026-09-14 | Q1:worker_id | 包内合并已暂停，原样保留 |
| ecosystem_claim_shallow | ecosystem |  | Claim the next queued repo for shallow scanning (stage_status='queued'). | 1 | 806 | 无样本 | 0/0/— | Q1:worker_id；Q3:点名他工具1 | 包内合并已暂停，原样保留 |
| ecosystem_deep_review_cancel | ecosystem |  | Cancel an in-flight (stage_status='queued') deep-review. | 1 | 697 | 无样本 | 0/0/— | — | 包内合并已暂停，原样保留 |
| ecosystem_deep_review_list | ecosystem |  | List deep-reviews newest-first, optionally filtered by status. | 2 | 696 | 无样本 | 4/0/2026-09-14 | Q2:status | 包内合并已暂停，原样保留 |
| ecosystem_deep_review_request | ecosystem |  | Queue a deep-review for a repo and return the dispatch prompt. | 4 | 1396 | 无样本 | 1/0/2026-07-10 | Q1:agent_id；Q2:priority；Q5:宿主词 | 包内合并已暂停，原样保留 |
| ecosystem_deep_review_request_batch | ecosystem |  | Stage 1 — Queue architecture-analysis dispatches for tag-filtered candidates. | 4 | 1368 | 无样本 | 0/0/— | Q3:点名他工具1 | 包内合并已暂停，原样保留 |
| ecosystem_deep_review_status | ecosystem |  | Look up the most recent deep-review for ``repo_id``. | 1 | 433 | 无样本 | 0/0/— | — | 包内合并已暂停，原样保留 |
| ecosystem_diff_period | ecosystem |  | Return a time-period diff computed dynamically from the per-repo event log. | 2 | 870 | 无样本 | 0/0/— | Q3:点名他工具3 | 包内合并已暂停，原样保留 |
| ecosystem_index_diff_latest | ecosystem |  | Fetch the latest IndexDiff snapshot for the current project. | 0 | 1226 | 无样本 | 0/0/— | Q3:点名他工具1；Q5:沿革1 | 包内合并已暂停，原样保留 |
| ecosystem_index_update | ecosystem |  | Trigger ecosystem index update — runs scanner + computes diff. | 1 | 1121 | 无样本 | 0/0/— | — | 包内合并已暂停，原样保留 |
| ecosystem_link_debate_meeting | ecosystem |  | Stage 2 helper — link ``debate_start`` meeting id back to review rows. | 2 | 854 | 无样本 | 0/0/— | Q3:点名他工具3 | 包内合并已暂停，原样保留 |
| ecosystem_link_integration_task | ecosystem |  | Stage 3 helper — link integration task id back to review row. | 2 | 581 | 无样本 | 0/0/— | Q3:点名他工具1 | 包内合并已暂停，原样保留 |
| ecosystem_mark_as_reference | ecosystem |  | Stage 3 reference path — add ``lifecycle:reference`` tag + advance to ``referenced``. | 3 | 949 | 无样本 | 0/0/— | Q1:agent_id | 包内合并已暂停，原样保留 |
| ecosystem_quick_setup | ecosystem |  | Record data-source and scan-profile rows for the project. | 4 | 1752 | 无样本 | 0/0/— | Q3:点名他工具1 | 包内合并已暂停，原样保留 |
| ecosystem_rebuild_queries_from_repos | ecosystem |  | Return a recap of all search queries that have discovered repos in this project. | 1 | 651 | 无样本 | 0/0/— | Q1:project_id | 包内合并已暂停，原样保留 |
| ecosystem_refresh | ecosystem |  | On-demand incremental refresh of the project's active ecosystem set. | 1 | 985 | 无样本 | 0/0/— | Q3:点名他工具1 | 包内合并已暂停，原样保留 |
| ecosystem_release_claim | ecosystem |  | Release a worker claim without submitting a quality review. | 2 | 731 | 无样本 | 0/0/— | — | 包内合并已暂停，原样保留 |
| ecosystem_repo_events | ecosystem |  | Return event history for a single ecosystem repo. | 2 | 875 | 无样本 | 0/0/— | Q3:点名他工具4 | 包内合并已暂停，原样保留 |
| ecosystem_repo_get | ecosystem |  | Get holistic detail of an ecosystem repo (profile + tags + deep_reviews + relations + scan_run). | 4 | 847 | 188（1） | 5/1/2026-11-28 | — | 包内合并已暂停，原样保留 |
| ecosystem_repo_manual_status | ecosystem |  | Set (or clear) the human override on a repo's active status. | 4 | 1390 | 无样本 | 0/0/— | Q1:project_id；Q2:status | 包内合并已暂停，原样保留 |
| ecosystem_repo_tags | ecosystem |  | List all tags currently associated with a single ecosystem repo. | 1 | 565 | 无样本 | 0/0/— | — | 包内合并已暂停，原样保留 |
| ecosystem_scan | ecosystem |  | Scan popular Claude ecosystem repos (>=min_stars) and update ecosystem_repo_profiles. | 2 | 1728 | 无样本 | 0/0/— | Q3:点名他工具3；Q5:宿主词/沿革1 | 包内合并已暂停，原样保留 |
| ecosystem_scan_history | ecosystem |  | List recent scan runs ordered by started_at descending. | 2 | 572 | 无样本 | 1/0/2026-07-10 | Q2:strategy | 包内合并已暂停，原样保留 |
| ecosystem_scan_periodic | ecosystem |  | Run an incremental or full ecosystem scan via the scanner service. | 4 | 1533 | 无样本 | 0/0/— | Q1:triggered_by；Q2:strategy；Q3:点名他工具2 | 包内合并已暂停，原样保留 |
| ecosystem_scan_status | ecosystem |  | Fetch a single EcosystemScanRun by id. | 1 | 404 | 无样本 | 0/0/— | — | 包内合并已暂停，原样保留 |
| ecosystem_search | ecosystem |  | Query the project's ecosystem_repo_profiles archive. | 17 | 2896 | 866（4） | 44/8/2026-11-28 | Q1:project_id；Q2:category,tag_match_mode,sort,fields；Q3:点名他工具1；Q5:加重1 | 包内合并已暂停，原样保留 |
| ecosystem_search_by_capability | ecosystem |  | Search ecosystem repos by capability tags (reverse lookup from tag → repo). | 7 | 1592 | 3623（1） | 2/1/2026-11-28 | Q2:match_mode,sort；Q3:点名他工具1 | 包内合并已暂停，原样保留 |
| ecosystem_shallow_queue_status | ecosystem |  | Show Stage 0 shallow-scan queue status for the active project. | 0 | 846 | 无样本 | 1/0/2026-07-10 | — | 包内合并已暂停，原样保留 |
| ecosystem_start_integration | ecosystem |  | Stage 3 integrate path — build a task_create payload + tag the repo. | 6 | 1559 | 无样本 | 0/0/— | Q2:priority,horizon；Q3:点名他工具2 | 包内合并已暂停，原样保留 |
| ecosystem_summary_by_tag | ecosystem |  | List every repo carrying ``tag`` as a markdown table. | 5 | 1301 | 无样本 | 0/0/— | Q1:author；Q3:点名他工具1 | 包内合并已暂停，原样保留 |
| ecosystem_summary_health | ecosystem |  | Platform self-check markdown: profile / scan / tag coverage / archive ratio. | 2 | 795 | 无样本 | 0/0/— | Q1:author；Q3:点名他工具1 | 包内合并已暂停，原样保留 |
| ecosystem_summary_top_n | ecosystem |  | Top-N markdown table of ecosystem repos. | 5 | 1190 | 无样本 | 0/0/— | Q1:author；Q2:category,sort；Q3:点名他工具1 | 包内合并已暂停，原样保留 |
| ecosystem_summary_weekly | ecosystem |  | Generate the past-N-days ecosystem briefing as markdown. | 4 | 1163 | 无样本 | 0/0/— | Q1:author；Q3:点名他工具1 | 包内合并已暂停，原样保留 |
| ecosystem_tag_apply_batch | ecosystem |  | Apply Layer 1 + Layer 2 auto-tagging to a batch of ecosystem repos. | 5 | 1742 | 无样本 | 2/0/2026-09-09 | Q1:agent_id；Q3:点名他工具1 | 包内合并已暂停，原样保留 |
| ecosystem_tag_apply_llm_result | ecosystem |  | Submit Layer 3 LLM tagging result from a sub-agent. | 3 | 911 | 无样本 | 0/0/— | Q1:agent_id；Q3:点名他工具1 | 包内合并已暂停，原样保留 |
| ecosystem_tag_dispatch_llm | ecosystem |  | Build a Layer 3 sub-agent dispatch plan for repos that need LLM fallback. | 3 | 1301 | 无样本 | 0/0/— | Q3:点名他工具3 | 包内合并已暂停，原样保留 |
| ecosystem_tag_list | ecosystem |  | List ecosystem tag dictionary entries. | 2 | 860 | 无样本 | 0/0/— | Q2:category；Q3:点名他工具1 | 包内合并已暂停，原样保留 |
| ecosystem_trigger_debate | ecosystem |  | Stage 2 — Build debate dispatch payload (Leader still calls debate_start). | 5 | 1599 | 无样本 | 0/0/— | Q3:点名他工具2 | 包内合并已暂停，原样保留 |
| agent_reuse_recommend | agent |  | Recommend whether to reuse an existing sub-agent for a follow-up task. | 6 | 2437 | 无样本 | 1/0/2026-09-09 | Q1:project_id,session_id；Q2:fields；Q5:加重1/宿主词/沿革1 | 退役（第 5 项已定） |
| agent_template_list | agent |  | List every Agent template CC can actually resolve. | 1 | 1129 | 无样本 | 0/0/— | Q2:fields；Q5:加重1/宿主词 | 退役（第 5 项已定） |
| agent_template_recommend | agent |  | Recommend Agent templates — and, for a known project type, a team shape. | 2 | 1129 | 无样本 | 0/0/— | — | 退役（第 5 项已定） |
| diagnose_task_failure | task_analysis |  | Auto-diagnose why a task failed and suggest fixes. | 1 | 846 | 无样本 | 0/0/— | Q5:沿革1 | 撤工具、保留内部函数（第 5 项已定） |
| failure_analysis | task_analysis |  | Record a failed task as a templated lesson entry (failure alchemy). | 2 | 1300 | 无样本 | 0/0/— | Q1:team_id；Q3:点名他工具2；Q5:沿革2 | 撤工具、保留看门狗内部调用（第 5 项已定） |
| find_skill | infra |  | Find ecosystem skills/plugins using a 3-layer progressive loading system. | 4 | 2042 | 无样本 | 0/0/— | Q2:category | 退役（第 5 项已定） |
| prompt_effectiveness | analytics |  | Return effectiveness statistics for Agent templates. | 1 | 849 | 无样本 | 0/0/— | Q3:点名他工具1；Q5:沿革1 | 退役（第 5 项已定） |

## 附录 B　数据怎么复现

- **工具清单与定义字符**：在空的临时数据目录里，按服务端的方式调用 `register_all` 注册全部工具，再取 `list_tools` 的结果，逐个工具把定义（名称、描述、参数结构、注解）用 JSON 序列化后计字符。设 `AITEAM_TOOLSETS=default` 再取一次，得到核心档。每个参数记下有没有 `enum`。
- **调用次数**：先用 sqlite 的在线备份把生产库拷到临时目录，只对拷贝做只读查询，不碰生产库。查询的是 `agent_activities` 表，规则如下：
  - 工具名以 `mcp__ai-team-os__` 开头的记为 Claude Code，以 `mcp__ai_team_os__` 开头的记为 Codex；先用前缀判定宿主，再去掉前缀得到工具名。注意 `LIKE` 里的 `_` 是通配符，所以不能靠 `LIKE` 区分两种前缀。
  - 按工具统计总数、近 30 天、近 90 天、出现的天数与会话数、非成功状态数、末次时间。
  - 按项目统计时，经 `agents.project_id` 关联到 `projects`。
- **典型返回大小**：只读扫描本机 Claude Code 会话记录里 OS 工具的调用结果，按工具取字符数的中位数与最大值。Codex 的会话记录没有扫描，所以表里只有 Claude Code 的样本。
- **引用扫描**：在仓库里按面（技能、命令、agent 模板、hook、Codex 适配器、服务端文字、其他源码、Dashboard、README 与安装说明、脚本、测试、已入库文档）分别搜索每个工具名，统计文件。施工前重跑一次，得到逐文件清单。
- **开局开销**：
  - 在本机高位端口起一个假的模型端点，记录宿主发出的首个请求体。
  - OS 服务起在临时数据目录和临时端口；Claude Code 用临时的配置目录，Codex 用临时的 `CODEX_HOME`。
  - 每种条件先测一个不接 OS 的基线，再测接了 OS 的同一条件，两次请求体的字符差就是 OS 的开销。
  - 全程不调用真实模型，不产生模型费用。
