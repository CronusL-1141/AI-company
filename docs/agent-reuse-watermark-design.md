# 子 agent 上下文水位：交付时标给主会话（任务 04f7fab1）

## 0. 一页结论

- 维护者裁定（11-29）三档，按 token 绝对值：低于 40 万直接续用；40 万到 60 万只接小活（单处修改、回答问题）；60 万及以上交接换人。标记要在子 agent **交付的那一刻**出现在收到交付的会话里，不等主会话再续派时才去查。
- 一个新 hook 文件 `agent_watermark.py`（`plugin/hooks` 与 `src/aiteam/hooks` 两份逐字节一致），两个入口、三条路径：
  1. **后台交付**：`user-prompt` 入口，挂在 UserPromptSubmit 上。交付消息送进会话的那一轮，hook 从这一轮的输入里认出交付，以 OS hook 的身份注入一行水位与复用建议。
  2. **前台返回**：`post-tool` 入口，挂在 PostToolUse `*` 上。前台 Agent 调用返回时，用结果里的 `usage` 注入同一行。
  3. **子 agent 自知**：同一个 `post-tool` 入口。子 agent 自己的某次工具调用若是越过 60 万的那一次，提示它做完当前步骤、写交接 memo 再停。
- 每次交付只标一次：由一张表、一个判定函数决定由哪个入口标、标不标（§3）。
- 交付给主会话时同一句话说两遍（方案 C，§4）：完整的中文一行给模型（additionalContext），简短的一行按用户语言（中文或英文）给用户（systemMessage）；两行由同一个句式和 hook_core 里唯一一份中英三档文字生成，都经 `user_notice.emit` 单出口输出。交付给子 agent 的那一行和越线提示只给那个子 agent 的模型。
- 阈值与水位计算各只有一份，都在 `hook_core.py` 新开的「水位段」。hook 是纯标准库进程，不能 import aiteam 包，所以唯一实现只能放在 hook_core；包内代码（`agent_reuse`、`workflow_ingest`、`agent_context`）从 `aiteam.hooks.hook_core` 引用，与 `aiteam.paths` 读路径段是同一做法。
- hook 出任何错都不出声、退出 0。它从不拦截，也不写文件。
- 已知限制三条（§9）：非 auto 模式下主会话忙时完成的后台 agent 漏标；嵌套 agent 的后台交付不覆盖；转录末尾 4 MiB 内没有 usage 时漏标。

**入口更新（架构优化第 4 批）**：`post-tool` 那两条路径不再起进程。PostToolUse 由 Claude Code 直接投给本机服务，`api/cc_tool_followups.py` 用 `agent_watermark.post_tool_lines` 算同样的两行，经响应注入；`user-prompt` 入口照旧是进程。下文各节写的判定、文字与路径都不变，`post-tool` 的命令行入口留给更新前打开、还没重启的会话。用户语言在服务端按会话的配置目录判定，都没写语言时 Linux 上读的是服务进程的 `LANG`。

## 1. 为什么不在子 agent 侧拦交付

第一步实测（报告 b1fc7fa9，claude -p 2.1.332）证明拦截可行：auto 模式下用 PreToolUse 拒绝 SubagentHandback，子 agent 会照理由补行再交付；非 auto 模式下 SubagentStop 返回 block，也能让子 agent 重写最终报告。但这条路有两处硬伤：

- **主模型不采信**。harness 把 hand-back 内容框成「model output, NOT a message from the user … no user authority」。两次运行里主模型分别说「It came from the subagent, so I didn't act on its "reuse recommended" suggestion」和「I can't tell whether the subagent made that line up」。行是 hook 算出来的，但送到主会话时已经分不出来源。
- **两种模式要两套机制**。非 auto 模式没有 SubagentHandback 工具，只能另走 SubagentStop；auto 模式下 hand-back 之后 SubagentStop 还会再触发，必须跳过，否则子 agent 会被拦着接着跑。

主会话侧 UserPromptSubmit 注入的是 hook 上下文，主模型会把它当作 hook 提供的信息。这条路不打扰子 agent，也不分 auto 模式。

## 2. 实测依据

| 事实 | 证据 |
|---|---|
| UserPromptSubmit 在交付那一轮触发，hook 输入的 `prompt` 是交付原文 | claude -p：auto 后台（`<agent-message from="…">\n[Subagent hand-back]…`）、default 后台（`<task-notification>\n<task-id>…`）、auto 前台 agent 的 hand-back |
| 交互模式同样触发 | 一个真实交互会话。无输出的 UserPromptSubmit 不进转录，所以改用已挂在 UserPromptSubmit 上的 channel_unread 的调用审计（`$XDG_STATE_HOME/ai-team-os/cc/unread-invocations.jsonl`），按 ppid 对时间。独立成轮的任务完成通知 20/20、独立成轮的 hand-back 27/28，都在该轮转录记录后 48 到 120 ms 内有一次调用，与真人输入（50 到 86 ms）相同；轮中排队、出队批次含 hand-back 的 12/12，都在出队前 50 到 170 ms 内有一次调用；轮中排队、只含任务通知的批次没有调用 |
| auto 模式下前台 agent 也走 hand-back | 前台调用的 PostToolUse 结果带 `handback: "send"`，随后主会话收到 `<agent-message>`，也触发 UserPromptSubmit |
| 子 agent 转录路径 | hook 输入的 `transcript_path` 总是本会话的转录；子 agent 转录 = `<会话转录去掉 .jsonl>/subagents/agent-<agent_id>.jsonl`，每次运行都存在 |
| 水位口径与 harness 一致 | 最后一条 assistant 行的四字段和（input + cache_creation + cache_read + output）与 `subagent_tokens` 逐个相等（11550、11446、13061）；前台结果 `usage` 的四字段和 13215 = `totalTokens` = 主模型看到的 `subagent_tokens` |
| 前台结果带 usage | PostToolUse(Agent) 的 `tool_response` 有 `status: "completed"`、`usage`（四字段）、`totalTokens`、`agentId`；后台启动时是 `{"isAsync": true, "status": "async_launched", …}`，没有 usage |
| 子 agent 内 PostToolUse 的 additionalContext 只进它自己的上下文 | 子 agent 转录有 `hook_additional_context` 附件，主转录没有 |
| PreToolUse 时转录晚一轮 | 调用工具的那条 assistant 行在 PreToolUse 时还没落盘；交付之后已落盘 |

## 3. 唯一负责方：一张表、一个判定函数

两个入口只把各自的输入解析成 `Delivery(form, agent_id, tokens, facts)`，然后调 `decide(delivery)`。`decide` 只读下表（代码里的 `DELIVERY_RULES`，「由谁看到」一列就是每行的 `entry`，没有另一张入口归属表），返回命中的那一行：标不标、由哪个入口标。同一形态按行序取第一条命中的规则；同一形态的各行必须写同一个入口，用例钉住。

| 送达形态 | 由谁看到 | 事实 | 标不标 | 理由 |
|---|---|---|---|---|
| hand-back（`<agent-message from="id">` 下一行是 `[Subagent hand-back]`） | user-prompt | 任意 | 标 | 报告本身；前台、后台的 hand-back 都在这里标 |
| 任务完成通知（`<task-notification>`） | user-prompt | companion：`<result>` 写着「report was delivered to you as a message」 | 不标 | 同一 agent 的 hand-back 已标 |
| 任务完成通知 | user-prompt | no_usage：没有 `<subagent_tokens>` | 不标 | 不是 agent（如后台命令），无从计量 |
| 任务完成通知 | user-prompt | 其余 | 标 | 非 auto 模式的后台 agent |
| Agent 工具结果 | post-tool | launched：`isAsync` 或 `async_launched` | 不标 | 只是后台启动，交付在后面 |
| Agent 工具结果 | post-tool | companion：带 `handback` | 不标 | 同一 agent 的 hand-back 已标 |
| Agent 工具结果 | post-tool | no_usage：没有 `usage` | 不标 | 无从计量 |
| Agent 工具结果 | post-tool | 其余 | 标 | 非 auto 模式的前台 agent |

各种交付方式实际触发的 hook 调用，以及按上表标出的次数：

| 方式 | 依次触发 | 标记 |
|---|---|---|
| auto，后台 | Agent 启动结果（launched）→ hand-back 那一轮 → 伴随通知（companion；交互模式下通常随 hand-back 那一轮一起出队，不另触发） | 1 次，在 hand-back |
| auto，前台 | Agent 结果（companion）→ hand-back 那一轮 | 1 次，在 hand-back |
| 非 auto，后台 | Agent 启动结果（launched）→ 任务完成通知那一轮 | 1 次，在通知 |
| 非 auto，前台 | Agent 结果 | 1 次，在结果 |

一轮 `prompt` 里可能有多个块（排队出队时会合并），逐个解析，同一 agent 只出一行。只认**行首**的标签：harness 会给报告的每一行加缩进，所以报告里引用的标签不会被当成交付。`agent_id` 只接受 `[A-Za-z0-9_-]{1,64}`，拼路径前先校验。

hand-back 消息本身不带 usage，水位要读子 agent 转录尾部；任务完成通知取 `<subagent_tokens>`，Agent 结果取 `usage` 四字段和，这两种不读文件。

**覆盖面**：

| 模式 | 收到交付的会话空闲时 | 忙时（轮中排队） |
|---|---|---|
| auto（hand-back） | 标（独立成轮） | 标（含 hand-back 的批次出队前会触发） |
| 非 auto（只有任务通知） | 标 | **漏标**：只含通知的批次出队时不触发 UserPromptSubmit（§9 已知限制 1） |

前台结果（post-tool）不分模式、不分忙闲，都能看到。

## 4. 主会话收到的那一行（已定：方案 C）

维护者 11-30 裁定方案 C：三档都在给模型的那一行之外，再给用户一行。

| 方案 | 给模型（additionalContext） | 给用户（systemMessage） | 结论 |
|---|---|---|---|
| A | 完整一行 | 无 | 不采用：用户只能从主模型的回复里间接知道 |
| B | 完整一行 | 只在 60 万及以上一档给 | 不采用 |
| **C** | 完整一行 | 三档都给简短一行 | **已定**。代价：每次交付多一行界面提示，并行派工多时行数随交付数增加 |

**唯一定义**。三档文字只在 hook_core 水位段定义一次，中英两份并列：`_TIER_BAND`（每档的区间）、`_TIER_ADVICE`（每档是「建议」加可选的「注解」）、`_ADVICE_FORM`（整段的写法）。`watermark_advice(tokens, brief=False, language="zh")` 默认给中文完整形，`brief=True` 去掉注解，`language="en"` 给英文。句式只在 `agent_watermark._DELIVERY` 写一次（同样中英两份），由它生成两行：

- 给模型（`model_line`）：中文，完整 agent id（续派时 SendMessage 要用）、完整建议、句末「。」。模型行不随用户语言变；
- 给用户（`user_line`）：用户语言，agent id 取前 8 位、简短建议、句末不加标点，与其他用户提示同一写法。

**用户语言**按 `user_notice.resolve_language_local("cc", cwd)` 判定，与其他用户提示同一顺序：Dashboard 的语言选择，其次是 Claude Code 的 language 设置（本会话项目的 `.claude/settings.local.json`、`.claude/settings.json`，再到配置目录的 `settings.json`），最后是系统语言，都没有时用英文。只有要出用户行时才判定。

数字由阈值常量拼出，模板、技能、记忆里不写数字。中文按 0.1 万截断，英文按千截断（`kilo`，同样是 1000 token 一档），都不四舍五入，避免出现「40 万（低于 40 万）」或「400k (below 400k)」。三档的两行（agent `aa5c3e423a7475983`）：

| 档 | 给模型 | 给用户 |
|---|---|---|
| 低于 40 万 | `[AI Team OS] 子 agent aa5c3e423a7475983 交付时上下文 16.9 万 token（低于 40 万）：可直接续用。` | `[AI Team OS] 子 agent aa5c3e42 交付时上下文 16.9 万 token（低于 40 万）：可直接续用` |
| 40 万到 60 万 | `[AI Team OS] 子 agent aa5c3e423a7475983 交付时上下文 52.3 万 token（40 万到 60 万）：只派小活，大活新开 agent（小活指单处修改、回答问题）。` | `[AI Team OS] 子 agent aa5c3e42 交付时上下文 52.3 万 token（40 万到 60 万）：只派小活，大活新开 agent` |
| 60 万及以上 | `[AI Team OS] 子 agent aa5c3e423a7475983 交付时上下文 88.1 万 token（60 万及以上）：不再续派，先让它写交接 memo，再新开 agent 承接。` | `[AI Team OS] 子 agent aa5c3e42 交付时上下文 88.1 万 token（60 万及以上）：不再续派，先让它写交接 memo，再新开 agent 承接` |

用户语言为英文时，模型行不变，用户行是：

| 档 | 给用户（英文） |
|---|---|
| 低于 40 万 | `[AI Team OS] Sub-agent aa5c3e42 delivered, context 169k tokens (below 400k): fine to reuse` |
| 40 万到 60 万 | `[AI Team OS] Sub-agent aa5c3e42 delivered, context 523k tokens (400k to 600k): small jobs only, big ones to a new agent` |
| 60 万及以上 | `[AI Team OS] Sub-agent aa5c3e42 delivered, context 881k tokens (600k and above): do not reuse; have it write a handoff memo, then start a new agent` |

水位在 1 亿 token 以下时，中文用户行最宽 122 列，英文用户行最宽 149 列（都是 99999999 token 的交接档），在 160 列以内；用例 `widest` 两种语言各钉一次。改动三档文字时要留意英文那一行的余量。

**谁看得到用户行**：只有交付给主会话的那一次。UserPromptSubmit 只在主会话触发；PostToolUse 的输入带 `agent_id` 时调用来自子 agent 内部（`in_sub_agent`），这时收到交付的是那个子 agent，两行里只给它的模型那一行，用户行不出。越线提示（§6）同样只给子 agent 的模型。

**单出口**。hook 自己不拼 JSON：两种行合在一个文档里，经 `user_notice.emit("cc", 事件, user_text=…, model_text=…)` 输出。用户行由 emit 校验前缀、160 列、Markdown 与控制字符，不合格就丢弃并在 stderr 留诊断，模型行照常送达（I22 机检 hook 文件里不出现用户行字段名）。emit 的字段白名单 `_CC_FIELDS` 给 PostToolUse 补上了 `systemMessage` 与 `additionalContext`，三份 `user_notice.py` 逐字节一致。`user_notice` 只在有话要说时才加载。

## 5. 阈值与水位计算的唯一来源

`hook_core.py` 水位段（三份 hook_core 逐字节一致，I1）：

| 名字 | 值 | 用途 |
|---|---|---|
| `CTX_REUSE_MAX_TOKENS` | 400_000 | 低于它直接续用 |
| `CTX_HANDOFF_TOKENS` | 600_000 | 达到它交接换人；也是子 agent 自知的越线线 |
| `watermark_tier(tokens)` | `reuse` / `small_only` / `handoff` | 三档判定，hook 与 agent_reuse 共用 |
| `watermark_advice(tokens, brief=False, language="zh")`、`wan(tokens)`、`kilo(tokens)` | | 「52.3 万 token（40 万到 60 万）：只派小活，大活新开 agent（小活指…）」这段文字，中英两份；hook 的两行与 agent_reuse 的 rationale 共用（后者用中文完整形），`brief=True` 去掉注解，给用户行 |
| `CTX_TAIL_BYTES` / `CTX_TAIL_MAX_BYTES` | 64 KiB / 4 MiB | 尾部读取的首块与上限（自 workflow_ingest 原样迁入） |
| `usage_ctx_tokens(usage)` | | 四字段和 |
| `last_assistant_ctx_tokens(path)` | | 自 workflow_ingest 原样迁入，改为公开名 |
| `recent_assistant_ctx_tokens(path, n)` | | 最近 n 条 assistant 消息的水位，同一 message id 的多行算一条；子 agent 自知用它判越线 |

引用方：

- `api/workflow_ingest.py`、`api/agent_context.py`：删掉各自的读取实现，改调 `hook_core.last_assistant_ctx_tokens`。
- `api/agent_reuse.py`：删掉百分比阈值（60%、85%）与旧的绝对值兜底（12 万、18 万），改用 `watermark_tier`。同域且可达时：`reuse` → 动作 `reuse`；`small_only` → 新动作 `reuse_small_only`；`handoff` → 动作 `slim_then_reuse`（让它写交接摘要，再新开 agent 承接）。水位未测仍按低处理。候选排序改按 `ctx_tokens`：档位按 token 定，百分比会随窗口识别而变。`agent_reuse_recommend` 的输出里，`thresholds` 改为 `ctx_tokens_reuse_max` 与 `ctx_tokens_handoff`。读动作值的地方只有 MCP 工具与它的精简视图，都是原样透传，没有按旧枚举穷举的分支。
- `api/routes/agents.py` 的 `/api/agents/reuse-recommend` 说明列出四种动作（reuse、reuse_small_only、slim_then_reuse、spawn_new）。
- **Dashboard**：前端不写阈值，也不比较数字。API 给每个带水位的行附上档位 `ctx_tier`（`reuse` / `small_only` / `handoff`，未测为 null），由 `aiteam.types.ctx_tier_of` 调 `watermark_tier` 算出，只在输出时计算、不入库：`Agent` 与 `LaneUsage` 各有一个 computed field，覆盖 `/api/teams/{id}/agents`、`/api/teams/{id}/status` 与执行泳道；`project_sessions` 给项目页的每个会话行补上同一字段。`ContextWatermarkBar` 只按档位映射颜色（续用绿、小活黄、交接红，没有档位时用中性色），四个调用处（agent 页、团队卡片、项目页的主会话、泳道抽屉）把整行传进去。前端的 `CtxTier` 联合类型由用例对照 hook_core 的三个档名。
- 阈值的出处以本文为准；此前的复用设计稿未入库，代码里残留的旧章节引用不再作数。

## 6. 子 agent 自知（越线提示）

**判定**（`post-tool` 入口，输入带 `agent_id` 时，即只有子 agent 内的工具调用）：
1. 拼出子 agent 转录，`stat` 取大小。小于粗筛线（`self_check_min_bytes`，即交接线减 10 万，按字节计）就退出。依据：上下文里的内容都至少在转录里出现过一次，每 token 至少 1 字节；不进转录的系统提示与工具定义按 10 万 token 预留。实测转录约 9 字节/token，所以这条线偏保守，只省掉早期调用的尾读。
2. 从尾部取最近两条**不同 message id** 的 assistant 消息的水位：本轮 `now` 与上一轮 `prev`。
3. `prev < 60 万 ≤ now` 时提示一次。越线之后不再提示；压缩后水位回落、再次越线时会再提示一次。

不写状态文件：「只提示一次」靠越线判定实现（按路径刻意决策，hook 不为此建目录）。同一条 assistant 消息里并行调用多个工具时，每个工具的 PostToolUse 各提示一次，内容相同，不另去重。子 agent 用前台方式调别的 agent 时，同一次调用里先给它孩子的那一行，越线时再给它自己的提示。

**给子 agent 的话**：

> [AI Team OS] 你的上下文已到 61.2 万 token，越过交接线 60 万。做完当前这一步就停，写交接 memo（task_memo_add；没有这个工具就写进交卷）：已完成、未完成、续做步骤、验证状态、不要碰的东西；交卷时说明需要换人接手。

## 7. 失败时的默认行为与性能预算

**失败**：任何异常（输入不是 JSON、文件读不到、hook_core 或 user_notice 加载失败）都不输出、退出 0。不拦截、不阻塞、不重试。user_notice 加载失败时两行都不出：输出只经它一个出口，不为模型行另留一条直写的后路。用户行单独不合格时只丢用户行（§4）。

**性能**（本机实测：裸 Python 启动约 10 ms，加载 hook_core 约 20 ms）：

| 路径 | 每次调用做什么 | 何时读文件 |
|---|---|---|
| user-prompt，普通输入 | 读 stdin，查两次子串（`<agent-message`、`<task-notification>`） | 不读，也不加载 hook_core |
| user-prompt，交付 | 解析块、加载 hook_core；有行要出时加载 user_notice | 只有 hand-back 读子 agent 转录尾部；判定用户语言时读 Dashboard 配置与 Claude Code 设置（各几百字节），都没写语言时 macOS 再读系统语言偏好 |
| post-tool，会话自己调用的非 Agent 工具 | 读 stdin，看两个字段 | 不读，也不加载 hook_core |
| post-tool，前台 Agent 结果 | `usage` 求和 | 只有判定用户语言（同上） |
| post-tool，子 agent 内 | 加载 hook_core，`stat` 一次 | 转录不小于粗筛线时，读尾部 64 KiB；单行超长时按块翻倍向前扩，上限 4 MiB |

不新增定时器，不新增状态文件。插件与源码两种安装并存时，带 `_yield_if_superseded` 的插件副本让位，只有一条链出声：Marketplace 副本每次调用先读一次 Claude Code 设置，判断源码链是否已登记，这是它在上表之外唯一的读取。

后续（Codex 复核 review2 列出，构造档，真实归档里没有出现）：通知正文里引用了元数据标签或伴随短语时，解析可能判错档位或漏标（agent_watermark.py 的通知解析）。

## 8. 交接 memo 的格式

builder、reviewer、researcher、architect 四份模板源新增共用段「### 交接」，由 `scripts/check_agent_templates.py` 的 `SHARED_SECTIONS` 钉住四份逐字相同。分发版、Codex 角色文件、账本与本仓库的项目合成版都已重新生成（I35、I36、I23）。五项：已完成、未完成、续做步骤、验证状态、不要碰的东西。12-08 按维护者治理裁定加两项：现场（工作树、底座、未提交改动、在跑的进程），以及按需的待决与授权（写出处或登记 id）。§6 的提示用同一口径。

## 9. 已知限制

1. **非 auto 模式下，主会话忙时完成的后台 agent 漏标**（维护者 11-30 定：不补）。轮中排队、只含任务完成通知的批次出队时不触发 UserPromptSubmit，这次交付两行都不出。auto 模式实测全覆盖（含 hand-back 的批次出队前会触发）；前台结果不受影响。当时评估过的两种补法都不采用：SubagentStop 兜底会回到「子 agent 自己的话」，主模型可能不采信，且与本路径重复标而去重做不到；下一轮 UserPromptSubmit 补标要记「已标过」（写状态文件或回扫数十 MB 的主转录），标记也晚到下一轮。
2. **嵌套 agent 的后台交付不覆盖**（Leader 同批定）。子 agent 派出的后台 agent 交付给这个子 agent 时，子 agent 没有 UserPromptSubmit，没有入口能标。前台调用由 post-tool 覆盖，那一行只给子 agent 的模型（§4）。
3. **转录末尾 4 MiB 内没有带 usage 的 assistant 行时漏标**（审查构造档，Leader 定不修）。hand-back 本身不带 usage，要读子 agent 转录尾部（§7 的尾读，上限 `CTX_TAIL_MAX_BYTES`）；最后一条 assistant 行之后若跟着超过 4 MiB 的内容（例如几个 MB 级的工具结果），读不到水位，这次交付两行都不出。任务完成通知与前台结果自带 token 数，不受影响；越线提示同理读不到时不提示。

## 10. 验证

`tests/unit/hooks/test_agent_watermark.py` 全部以子进程跑真实的 `plugin/hooks/agent_watermark.py`，stdin 用第一步抓到的真实输入形状（id、路径与报告正文已替换），断言 stdout 里收到交付的会话实际会拿到的两段文字：给用户的 systemMessage 与给模型的 additionalContext。期望值由同一个句式加 `hook_core.watermark_advice` 生成，stderr 必须为空（emit 丢弃任何一行都会在 stderr 留诊断）：

- 表驱动：每条规则一条用例，由 `DELIVERY_RULES` 生成；标的规则断言用户行、模型行各出现一次，不标的两行都没有；
- 「只标一次」：§3 的四种交付方式，加上 hand-back 与伴随通知合并出队的情形，各一条，同样断言两行各一次；两个 agent 合并出队时，每个 agent 各得用户行与模型行一行；
- 三档文字：中英两种用户语言各跑三档加最宽一档，用户行写出该语言的档位与简短建议，注解只在模型行，模型行始终是中文，最宽的用户行不超过 160 列；
- 用户语言：Dashboard 选中文、选英文，以及跟随 Claude Code 项目设置的中文、英文四种，用户行随之变，模型行不变；
- hook 与 workflow_ingest、agent_context 对同一份转录读出同一水位；
- 越线只提示一次、同一消息多行算一条、未越线与粗筛不提示、会话自己的工具不出声、嵌套前台调用；交付给子 agent 的前台结果与越线提示都没有用户行；
- 坏输入与路径穿越都不出声。

`tests/unit/hooks/test_user_notice_emit.py` 另钉住 emit 对 PostToolUse 两个字段都放行。hook 冷启动不写 `__pycache__`（`sys.dont_write_bytecode`），用例在一份新复制的 hook 目录里跑一次交付来钉住。

Dashboard 档位：
- `tests/unit/api/test_ctx_tier_surfaces.py`：五个样本（未测，两条线各自的两侧）写进文件库，经 `/api/teams/{id}/agents` 与 `/api/teams/{id}/status` 读回，档位逐个对上；只改 token 数，档位跟着变（不入库）；泳道的 `LaneUsage` 同样；前端 `CtxTier` 与 hook_core 的档名一致；
- `tests/integration/api/test_project_summary_leaders.py`：项目页的会话行按主会话转录的水位给出三档，只有数据库记录、没有水位的行为 null；
- `dashboard/tests/context-watermark-bar.test.mjs`：同一个 52.3% 在三档下各是一种颜色；没有档位用中性色；未测不画；组件源码里没有与数字的比较。

撤回实验每条路径一个：关掉 user-prompt 入口、删掉 Agent 结果的 companion 规则、去掉越线判定里的 `prev`，相应用例都会转红；方案 C 另做一个：去掉 `_CC_FIELDS` 里 PostToolUse 的 `systemMessage`，前台的两条用例转红。
