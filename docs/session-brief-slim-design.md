# 会话启动简报瘦身：必达内容留下，统筹内容按需取，恢复时不重发

状态：维护者 2026-11-25 裁定 §8 七项全部按推荐执行（任务 f6f3e59d）。一期（Claude Code 的 hook 与服务端计数文本）已按 §5 施工，与设计的出入记在 §9；二期 Codex 补方向记忆另立任务 96b711b2。§3 的实测与 §4 的设计按拍板时的原样保留。
范围：Claude Code 的 SessionStart 注入（`session_bootstrap.py`）与启动欠账的补发（`channel_unread.py`）；Codex 侧只做对照并给出后续建议。
要拍板的事在 §8，可以单独读。

## 0. 一页结论

1. **实测**（5 周、28 个真实会话）：已注册项目的启动简报中位 3,897 字（2,412 到 4,467），其中方向记忆占 58%，任务墙摘要 23%，Leader Top5 8.5%，团队列表、头部、自动唤醒合计约 10%。
2. **字数的大头不在首次启动。** 302 份简报共 104 万字，按触发来源：压缩后重注 64%，恢复重注 28%，首次启动 6%。同一段上下文里出现第二份及以后的有 88 份、29.8 万字，其中方向记忆段与上一份逐字节相同的占 90%。
3. **反馈说的「恢复时又来一整份」查实了，成因有两个**：服务可达时，恢复每次都重出整份（简报里有「N 分钟前」和团队列表，宿主的去重匹配不上）；服务未就绪时，启动记欠账，下一条消息经 UserPromptSubmit 补整份，这条通道宿主不去重。反馈会话实测 4,113 + 4,245 = 8,358 字，两份同在一次模型请求里。
4. **推荐**：不给会话判「是不是统筹」。启动时人人收同一份瘦简报：两行协议、任务墙计数三行、方向记忆全量、待决事项（有才出）。团队列表、任务墙明细、Leader 规则、/loop 建议从启动简报里拿掉，明细按需取（`task_list_project`、`/os-status`），派工相关的规则挪到首次派工那一刻。恢复时凭 hook 本地的送达记录判断，没变就不出，方向记忆变了才整段重发。
5. **效果推算**（把新规则套到同一批实测数据上）：总量减 53%；首次启动中位 3,897 降到约 2,600；恢复从 3,771 降到约 50（只剩一行恢复时间）；压缩后从 3,930 降到约 2,600。瘦身后方向记忆占 80%，再往下省只能动记忆层，本任务不动。
6. **Codex 不一致，方向相反**：Codex 主会话启动只收到状态行加工具索引（中位 1,035 字），没有简报，也没有方向记忆。这与「方向层约束必达」不符，建议另立任务补上。

## 1. 问题

两个其他项目的会话在 2026-11-25 提了反馈：

- 纯翻译、只做单一任务的会话，每次启动都收到整份 Leader 简报：活跃会话 id 列表、任务墙十来条、Leader Top5、十几条方向记忆、/loop 建议。对方估计 2,500 到 5,000 字，没有逐字数过。
- 会话恢复时如果服务还在启动，下一条消息又收到一整份，与首次那份基本重复。
- 「团队: N 个活跃」后面列的 session id 对接手的会话没有可执行信息。

期望：默认只给几行摘要，需要的会话再取完整内容；恢复时不重发；会话 id 折叠。

约束：方向层的约束与护栏是运行期 agent 必须收到的，不能随简报一起删。

## 2. 现状：代码路径

行号以 8e910e80 为准，`plugin/hooks` 与 `src/aiteam/hooks` 的同名文件逐字节相同（I1）。

### 2.1 首次注入

`hooks.json` 给 SessionStart 挂了 `session_bootstrap.py`（所有来源），另给 `resume|fork` 挂了一条 `session_bootstrap.py resume-tick`（`hooks.json:24`）。

`session_bootstrap.py` 的 `main()`（990 行起）先用 `GET /api/teams` 探活（1024 行），可达就调 `startup_context()`（720 行），它调 `_build_briefing()`（590 到 717 行）。已注册项目的简报由 hook 自己拼，段落依次是：

| 段落 | 代码 | 数据来源 |
|---|---|---|
| 头部协议 3 行 | 631 到 637 | 固定文字 |
| 团队列表 | 649 到 658 | `GET /api/teams`，全部项目的 active 团队，逐个列名字 |
| 任务墙摘要 | 662 到 665 | `GET /api/projects/{id}/task-wall/digest`，服务端渲染的文本（上限 1,200 字） |
| Leader 核心规则 Top5 | 667 到 681 | 固定文字 |
| 方向记忆 | 683 到 688 | `GET /api/memories`，按项目桶取，保险丝 3,400 字 |
| 待决事项 | 690 到 700 | `GET /api/leader-briefings`，有才出 |
| 自动唤醒（/loop 建议） | 702 到 715 | 固定文字加 loop.md 路径 |
| 压缩检查点 | 731 到 734 | 仅 `source=compact`，`GET /api/hooks/compact-checkpoint` |

未注册目录走 `_build_unregistered_briefing()`（559 行）：身份说明加方向记忆（全局桶与本目录临时桶），没有团队、规则、任务墙。

`SessionStart` 的五种来源（startup、resume、fork、clear、compact）走的是同一条路，出的是同一份。也就是说恢复、分叉、压缩后都会重出整份。

### 2.2 恢复时的两条重复路径

**路径一：恢复时服务可达。** `main()` 照常出整份简报。`resume-tick` 的文件头注释说明了宿主的行为：恢复与分叉时，宿主把新的 SessionStart 输出与转录里已有的比对，逐字节相同的会丢掉。可是已注册项目的简报每次都不同：任务墙摘要里有「22 分钟前」这样的相对时间，团队列表随时在变。所以去重从不命中，恢复一次就多一整份。

**路径二：恢复时服务还没起来（启动欠账）。** 恢复会话等于重新拉起 Claude Code 进程，服务由 MCP 在几秒后拉起，hook 跑的时候往往连不上。这时 `_api_down_notice()`（957 行）调 `user_notice.mark_start_owed()`（`user_notice.py:1499`），在 `<数据目录>/start-owed/<宿主>.<会话哈希>.json` 记一笔，内容是 `{session_id, source, at}`。下一条消息到来时，`channel_unread.py` 的 `_run()` 读到欠账（434 行），改走 `_deliver_owed_start()`（312 行），用同一个 `startup_context()` 建出整份简报，经 UserPromptSubmit 的 additionalContext 发出去。这条通道宿主不做去重，转录里已经有一份也照发。设计见 `docs/user-notice-design.md` §15。

`start-owed/` 目录里残留的文件与重复无关：现存 5 个文件对应的会话既没有转录也没有团队记录，是启动后没发过消息就被放弃的会话（例如启动后立刻切到别的会话）。它们在下一次记欠账时按 7 天清掉（`_OWED_MAX_AGE_S`，`user_notice.py:1491`）。

### 2.3 压缩后

`source=compact` 时出整份简报，后面接压缩检查点（在飞 agent、待裁决项）。压缩会把之前的简报压掉，所以这一次重发方向记忆是必要的；但团队列表、Top5、/loop 建议也跟着重发了。

### 2.4 Codex

`plugin/harness/codex/hooks/session_bootstrap_codex.py` 的启动注入只有三样：一行状态（`_CONTEXT`，53 行）、工具索引（`tool_catalog_codex.py`，上限 5,000 字）、提示账本给模型的说明。没有任务墙、没有规则，也**没有方向记忆**：整个 Codex 适配器目录里没有任何一处读 `/api/memories`。欠账补发（`owed_output`，76 行）只补那一行状态。

## 3. 基线实测

### 3.1 方法

只读扫描真实会话记录，不触发任何 hook，不写库。

- Claude Code：两套配置目录下 `projects/*/*.jsonl` 共 30 份转录（合计约 1.4 GB），取 `type=attachment` 且 `attachment.type=hook_additional_context` 的记录，这就是 hook 注入给模型的原文；来源（startup、resume 等）取同一批的 `hook_success` 记录的 `hookName`。有 28 份转录含 OS 的注入。
- 进了模型上下文的证据：转录里的 `api-request-blob` 记录保存了每次请求的消息体，反馈会话的那次请求里能找到两份简报的原文。
- Codex：`sessions/` 下窗口期内 4,708 份 rollout，取 `role=developer` 且含 `[AI Team OS` 的消息。
- 窗口：2026-10-22 到 2026-11-25（简报的任务墙摘要格式自 10-22 起未变）。
- 字数是 Python `len()`，即 Unicode 字符数，换行计入所在段落。没有换算成 token，因为手头没有不发请求就能数准的办法；UTF-8 字节数在表里另列。
- 复测脚本见附录 A，改完后用同一个脚本重跑即可对比。

下文的项目 A 是本仓库（统筹会话），项目 B、C、D 是另外三个已注册项目，「未注册」是家目录下的会话。

### 3.2 各类会话收到什么

已注册项目，每份完整简报的分段字数（中位，括号内是范围）：

| 段落 | 项目 A（23 份） | 项目 B（144 份） | 项目 C（26 份） | 项目 D（89 份） | 未注册（20 份） |
|---|---|---|---|---|---|
| 头部 | 145 | 145 | 145 | 145 | 36（带注册引导时 375） |
| 团队列表 | 167（19 到 341） | 137（19 到 485） | 152（49 到 369） | 137（19 到 341） | 无 |
| 任务墙摘要 | 981 | 934 | 831 | 936 | 无 |
| Leader Top5 | 332 | 332 | 332 | 332 | 无 |
| 方向记忆 | 2,558（18 条） | 2,248（13 条） | 1,355（9 条） | 950（7 条） | 950（7 条） |
| 自动唤醒 | 162 | 162 | 136 | 162 | 无 |
| **整份** | **4,395**（4,232 到 4,656） | **4,094**（3,234 到 4,637） | **2,968**（2,412 到 3,257） | **2,818**（2,020 到 3,468） | **985**（985 到 1,558） |
| UTF-8 字节 | 9,411 | 8,222 | 6,124 | 5,717 | 2,308 |

- 待决事项段在 302 份里一次都没出现过（当时没有待决项）。
- 压缩后的那一份另带检查点，中位 176 字（172 到 538）。
- 恢复时那一份前面多一行恢复时间，约 50 字。

Codex（同一窗口）：

| 注入 | 条数 | 字数（中位） |
|---|---|---|
| 主会话启动：状态行加工具索引 | 358 | 1,035（最大 1,268） |
| 子会话启动：只读工具索引 | 480 | 578 |
| 回合内提示（信道点名等） | 113 | 约 580 |
| 方向记忆 | 0 | 无 |

### 3.3 按触发来源

已注册项目的 282 份完整简报：

| 来源 | 份数 | 总字数 | 中位 | 占比 |
|---|---|---|---|---|
| 首次启动 startup | 15 | 50,994 | 3,897 | 5% |
| 恢复 resume | 82 | 288,991 | 3,771 | 28% |
| 分叉 fork | 1 | 2,612 | 2,612 | 0.3% |
| /clear | 2 | 7,460 | 3,730 | 0.7% |
| 压缩后 compact | 180 | 664,296 | 3,930 | 65% |
| 欠账补发（经 UserPromptSubmit） | 2 | 8,213 | 4,106 | 0.8% |
| 合计 | 282 | 1,022,566 | | |

未注册目录另有 20 份、21,421 字（启动 9、恢复 3、压缩 6、欠账补发 2）。两项合计 302 份、1,043,987 字。

一个长会话的实例：项目 B 的一个统筹会话在 26 天里启动 1 次、恢复 24 次、压缩 62 次，共收到 87 份简报。

### 3.4 重复

把每个会话的简报按时间排开，以压缩和 /clear 为界切成「上下文窗口」，共 214 段：

| 一段窗口里的简报份数 | 段数 |
|---|---|
| 1 份 | 148 |
| 2 份 | 47 |
| 3 份 | 16 |
| 4 份 | 3 |

第二份及以后的共 88 份、298,054 字，占全部字数的 28.5%。这 88 份与它前面那一份逐段比较：

| 段落 | 与上一份逐字节相同 |
|---|---|
| Leader Top5 | 88 / 88 |
| 头部 | 85 / 88 |
| 自动唤醒 | 82 / 88 |
| 方向记忆 | 79 / 88 |
| 任务墙摘要 | 10 / 88 |
| 团队列表 | 7 / 88 |

也就是说，恢复时真正有变化的只有任务墙摘要和团队列表，而方向记忆十次里只变一次。

宿主自己的去重靠不住，不能当机制用：

| 情形 | 实测 |
|---|---|
| 恢复，输出与转录里的一份逐字节相同（都是未注册目录的简报） | 8 次里丢了 5 次，留了 3 次 |
| 分叉，输出与 9 秒前恢复时那份相同 | 1 次，丢了 |
| 压缩后，输出与压缩前一份相同 | 3 次，都留着（这是对的，压缩后必须重发） |
| 欠账经 UserPromptSubmit 补发，与启动那份相同 | 2 次，都留着 |

### 3.5 会话实际用了什么

19 个已注册项目的会话（窗口内）：

| 信号 | 会话数 |
|---|---|
| 全程 0 次 OS 工具调用 | 4 |
| 派过子 agent（Agent 工具） | 5 |
| 运行过 /loop（含定时唤醒类工具） | 0 |
| 从没调过 `task_list_project` | 8 |
| 调过 1 到 4 次 | 9 |
| 调过 11、12 次（最多的两个） | 2 |

两点值得注意：

- /loop 建议在 302 份简报里出现了 282 次，没有一次被执行。会话等产出用的是别的办法（事件 watcher）。
- 「在不在统筹」从行为上分不干净。派工最多的会话派了 91 次；另一个会话一次子 agent 都没派，却通过信道与另一宿主的会话协作了 681 次 OS 调用。
- 统筹会话很少主动查任务墙：收到 87 份简报的那个会话只查过 4 次，收到 54 份的查过 12 次。数据分不清这是因为简报里已经有了所以不用查，还是因为本来就不常需要明细。

### 3.6 与反馈估算的对照

| 反馈 | 实测 |
|---|---|
| 单任务会话「约 2,500 字」 | 该项目中位 2,968（最小 2,412） |
| 翻译会话「每份约 5,000 字」 | 4,113 与 4,245 |
| 「合计约 1 万字」 | 8,358，两份同在一次模型请求里 |
| 「团队: 7 个活跃」后列 session id | 属实；且列表不分项目，这个会话看到的 7 个里有别的项目的会话 |

## 4. 设计

### 4.1 段落分级：哪些必达

判据：**不看到它就会做错事的，是必达；看了才知道现状的，是参考，能按需取。**

| 段落 | 分级 | 处置 |
|---|---|---|
| 方向记忆（全局桶加项目桶） | 必达 | 全量保留。启动、/clear、压缩后都发；恢复时没变就不发 |
| 协议（进展回写、产出留存） | 必达 | 压成两行，并入 Top5 里对所有会话都成立的两句（失败 3 次换路、战术自定战略请示） |
| 待决事项 | 必达 | 不变，有才出（等用户裁决的事，谁接手谁该知道） |
| 压缩检查点 | 必达 | 不变，仅压缩后、有内容才出 |
| 提示账本给模型的说明 | 必达 | 不变 |
| 任务墙计数（未关条数、各状态条数、停滞与等用户） | 摘要 | 保留三行，约 150 字 |
| 任务墙明细（最近动静 5、最优先 5、中长期之首） | 参考 | 从简报拿掉，`task_list_project` 的开头就是这一段 |
| 团队列表 | 无用 | 整段拿掉（§4.4） |
| Leader Top5 里与派工有关的两条 | 统筹 | 从启动拿掉，挪到首次派工时（§4.2） |
| Top5 第 5 条（上下文告警时存进度） | 重复 | 拿掉，`context_tracker.py` 的告警文字本身已经写了该怎么做 |
| 自动唤醒（/loop 建议） | 统筹 | 从启动拿掉，并入首次派工那一句 |

未注册目录的简报已经只有身份说明加方向记忆，内容不动，只套用 §4.3 的恢复规则。

### 4.2 怎么判断一个会话在统筹

备选：

| 方案 | 做法 | 问题 |
|---|---|---|
| A 按行为判定 | 服务端看这个会话派过 agent、动过任务墙没有，是就给完整简报 | 首次启动时没有历史，判不了；实测里行为分不干净（§3.5）；同一个会话这次完整下次摘要，难以预期；阈值是拍的 |
| B 显式声明 | 项目级或会话级开关，声明了才给完整简报 | 项目级分不开同一目录下的统筹会话和翻译会话（实测两者同时存在）；会话级要用户每次动手，默认值还是得选 |
| C 按会话名或启动方式猜 | 例如名字里带 leader | 启动 hook 拿不到会话名；猜错没有任何提示 |
| D 不判定：人人同一份瘦简报，统筹内容按需取 | 见下 | 统筹会话启动时少了任务墙明细和规则 |

**推荐 D，再加一条：统筹内容跟着动作走，不跟着身份走。**

- 启动时不判定角色，所有会话收到同一份（§4.6 样例）。没有判定，也就没有误判。
- 任务墙明细按需取：`task_list_project` 返回的第一项就是全墙摘要，`/os-status`、`/os-task` 也在。简报里的计数那一行写明去哪取。
- 与派工有关的规则在**首次派工那一刻**给：`workflow_reminder.py` 本来就挂在 Agent 与 Workflow 的 PreToolUse 上，派工时已经在出提醒。在一段上下文里第一次派工时，它多带一句（约 110 字）：小活自己做、大活派出去，派出后不空等，要持续盯产出可以运行 /loop 及说明文件路径。「给过没有」记在 §4.3 的送达记录里，压缩时随记录一起复位，所以压缩后的第一次派工会再给一次。

统筹会话缺了这些会不会出问题，逐项看：

| 少了什么 | 影响 | 兜底 |
|---|---|---|
| 最近动静 5 条、最优先 5 条 | 启动时不再被动看到具体任务 | 计数三行还在（停滞、阻塞、等用户的条数都在这三行里），明细一次工具调用可得，而且比简报里那份新 |
| 团队列表 | 无 | 压缩检查点仍列本会话在飞的 agent |
| Top5 第 1、2 条 | 第一次派工前看不到 | 第一次派工时给，正是用得上的时候 |
| Top5 第 3、4 条 | 无 | 并进头部两行，人人都有 |
| /loop 建议 | 无 | 实测 0 次被执行；首次派工时仍会提一句 |

已知的边界：只通过信道与另一宿主协作、从不派子 agent 的统筹会话，收不到首次派工那一句。那一句讲的是派子 agent 的事，对它本来也不适用。

### 4.3 恢复时不重复

**用 hook 本地的送达记录判断，不靠宿主去重。**

- 记录放在 `<数据目录>/brief-state/<宿主>.<会话哈希>.json`，与 `start-owed/` 同一套写法（路径经 `hook_core.os_data_dir()`，原子替换，写入时顺手清掉过期文件，不加定时器）。内容：会话 id、时间、各必达段落渲染后文本的哈希（方向记忆、待决事项），以及派工提示给过没有（§4.2）。读写函数放进 `user_notice.py` 的欠账一节旁边，它已经是三处副本（含 Codex），以后 Codex 也能用。
- hook 在输出写出之后再落记录。

按来源的规则：

| 来源 | 上下文里有没有旧的一份 | 做法 |
|---|---|---|
| startup、clear | 没有 | 发整份瘦简报，覆盖记录 |
| compact | 被压掉了 | 发整份瘦简报加检查点，覆盖记录 |
| resume | 有 | 逐段比哈希：没变的不发；方向记忆变了就整段重发，开头注明「以这一份为准」；全都没变则这个 hook 什么都不出（恢复时间那一行由 `resume-tick` 照常出） |
| fork | 新会话 id，没有记录 | 按 startup 处理，发整份 |
| 欠账补发 | 取决于欠账里记的来源 | 走同一个构建函数，规则同上；恢复欠账且没有变化时只出一句「服务已就绪；本会话已有启动内容，无新增」（约 30 字），因为启动时说过「就绪后补上」，要给个了结 |

几个设计取舍：

- **变了就整段重发，不做逐行差异。** 逐行差异要表达「某条已失效」，模型得自己在脑子里打补丁，出错的代价是带着过期约束干活。方向记忆十次恢复里只变一次（§3.4），整段重发的代价很小。
- **恢复时不补任务墙计数。** 计数几乎每次都变，补了等于每次恢复多一段；接着干活的会话用不上，要看就取。
- **拿不准就发。** 没有记录、记录读不出来、哈希对不上，一律按「没发过」处理。多发只是费字数，漏发必达内容才是事故。
- **压缩有两道复位。** 一是 `source=compact` 一律重发并覆盖记录；二是 `pre_compact_save.py` 在压缩前先让记录换代、清空内容（施工时由删除改为换代，见 §9）。第二道是为了防这种情况：压缩后的启动 hook 没跑成（超时、被杀），记录还说「发过」，而上下文里已经没有了。
- **压缩后的重发不会被宿主吞掉。** 实测逐字节相同的输出在压缩后 3 次都留着（§3.4）。

已知不防的情况：

- 用户把对话回退到某次恢复之前，而那次恢复恰好重发过更新后的方向记忆。这时记录说「发过新版」，上下文里是旧版，要到下一次压缩或新会话才纠正。防它需要 hook 去读转录（单个转录实测有 400 MB），不值得。
- 输出写出了，宿主却没有收进上下文。Claude Code 会丢掉超时 hook 的输出；后台进行中的 SessionStart 在用户切走会话后，结果也可能作废。hook 只能确知自己写出了 stdout，确知不了宿主收没收，所以记录照样落下，要到下一次压缩或新会话才纠正。缓解靠控制耗时：每个请求 2 秒超时，取数并行，启动 hook 的注册超时 15 秒远大于实际耗时；补发在提示 hook 的 5 秒预算里自设 3.5 秒期限，超了就留到下一条消息。另一种「被宿主吞掉」是逐字节相同被去重，这一种防住了：差量开头与恢复、分叉时的整份末尾都带毫秒时间戳（§9）。

### 4.4 会话 id 列表

整段拿掉，不留数量。

- 名字是 `session-<id>`，接手的会话拿它做不了任何事。
- 列表取自 `GET /api/teams`，不分项目，等于把别的项目有哪些会话在线告诉了当前会话。
- 本会话自己的在飞 agent 由压缩检查点给，那才是有用的那部分。
- 顺带的好处：启动 hook 不必再拉全部团队。现库里有 943 支团队，这个请求目前每次启动要发 2 到 3 次（探活、重试、取数）。探活改用 `/api/health`。

### 4.5 Codex

Codex 与 Claude Code 不一致，而且是反方向的不一致：它不需要瘦身，它缺必达内容。

| | Claude Code | Codex |
|---|---|---|
| 协议、任务墙、规则 | 有（要瘦） | 无 |
| 方向记忆 | 有 | **无** |
| 工具索引 | 无（靠宿主的工具发现） | 有 |
| 欠账补发 | 补整份 | 补一行状态 |

建议另立任务给 Codex 补上方向记忆（约加 950 到 2,600 字），本任务不做，理由：

- 这是加法，与瘦身无关，混在一起不好验收。
- 要先查实一件事：Codex 压缩上下文后，启动时注入的 developer 消息还在不在。不在的话需要另找重发的时机，Codex 没有压缩后的 SessionStart。
- 做的时候把方向记忆的取数与渲染收进 `hook_core.py`。现在 `session_bootstrap.py` 与 `inject_subagent_context.py` 各有一份同样的实现，Codex 是第三处，正好提取。改 hook 脚本内容不影响 Codex 的授信（授信清单只对命令行取哈希）。

本任务对 Codex 的唯一影响：`user_notice.py` 多了送达记录的读写函数，三处副本同步，Codex 侧暂不调用。

### 4.6 新简报样例

首次启动、/clear、压缩后（压缩后末尾另接检查点）：

```
[AI Team OS] 项目 <项目名>。协议：有可交接进展用 task_memo_add 回写任务；研究、设计、分析产出用 report_save 留存；同一方法失败 3 次换思路或上报；战术自己定，项目方向与重大架构请示用户。
任务墙与团队按需查：task_list_project（开头是全墙摘要）、/os-status；工具面见 /os-help。

=== 任务墙：未关 55 条（明细、最近动静与最优先 5 条用 task_list_project） ===
  进行中 12（短11/中1） · 待办 41（短28/中13） · 阻塞 2（短2）
  近 7 天新建 6、关闭 0 · 等用户 1 条 · 进行中 8 条超 7 天没动静 · 阻塞最久 61 天 · 待办 22 条超 30 天没人碰

=== 方向记忆（团队共享·所有派出 agent 继承） ===
  [约束/护栏] ……
  ……
```

恢复，方向记忆没变：这个 hook 不输出。

恢复，方向记忆变了：

```
[AI Team OS] 方向记忆自上次注入后有变化，以这一份为准：
=== 方向记忆（团队共享·所有派出 agent 继承） ===
  ……
```

首次派工时（`workflow_reminder.py`，一段上下文一次）：

```
[AI Team OS] 本会话开始派工：几次工具调用能做完的自己做，多文件实施与长调试派给成员；派出后不空等，继续推进其他方向（最多 3 个）。要持续盯产出可运行一次 /loop（说明见 <loop.md 路径>）。
```

### 4.7 效果推算

把 §4.3 的规则套到 §3.3 那 282 份实测简报上（头部按样例 188 字、计数段取每份实测的第 2、3 行加新标题行计）：

| 来源 | 份数 | 现在总字数 | 推算总字数 | 减少 | 中位：现在 → 推算 |
|---|---|---|---|---|---|
| startup | 15 | 50,994 | 31,411 | 38% | 3,897 → 2,599 |
| clear | 2 | 7,460 | 4,480 | 40% | 3,730 → 2,240 |
| compact | 180 | 664,296 | 418,043 | 37% | 3,930 → 2,599 |
| resume | 82 | 288,991 | 23,209 | 92% | 3,771 → 50 |
| fork | 1 | 2,612 | 1,328 | 49% | |
| 欠账补发 | 2 | 8,213 | 66 | 99% | 4,106 → 33 |
| 合计 | 282 | 1,022,566 | 478,537 | 53% | |

分项目的启动与压缩后中位：项目 A 4,407 → 2,926，项目 B 4,135 → 2,776，项目 C 2,972 → 1,665，项目 D 2,953 → 1,573。

两点要说清楚：

- 反馈期望的「只注入几行」做不到。方向记忆是必达，它本身就有 950 到 2,666 字。瘦身后它占 80%。
- 首次启动只省三分之一，省得多的是恢复（92%）和压缩后（37%）。

## 5. 改动面

一期（本任务施工，Claude Code 侧）：

| 文件 | 改动 |
|---|---|
| `plugin/hooks/session_bootstrap.py` 与 `src/aiteam/hooks/` 副本 | 先做预备性重构：把约 130 行的 `_build_briefing()` 拆成按段落的构建函数。再删团队列表、Top5、自动唤醒三段和 `_resolve_loop_prompt()`（挪走）；头部改两行；任务墙段改取计数文本；`startup_context()` 按来源与送达记录选段；探活改 `/api/health` |
| `plugin/hooks/user_notice.py`（三处副本，含 Codex） | 欠账一节旁新增送达记录的读、写、删 |
| `plugin/hooks/channel_unread.py`（两处副本） | `_deliver_owed_start()` 在没有新内容时出「服务已就绪」一句，补发成功后落送达记录 |
| `plugin/hooks/pre_compact_save.py`（两处副本） | 压缩前删本会话的送达记录 |
| `plugin/hooks/workflow_reminder.py`（两处副本） | 一段上下文里首次派工时多带一句，给过没有读写送达记录；loop.md 路径解析挪到这里 |
| `src/aiteam/loop/task_wall_engine.py`、`src/aiteam/api/routes/task_wall.py` | 摘要多渲染一份只有计数的文本，随现有端点的 JSON 返回（不加端点，README 的端点数不变）。旧服务没有这个字段时，hook 退回取摘要文本的前三行 |
| `src/aiteam/api/compact_checkpoint.py` | 164 行末句「任务墙以上方简报里的任务墙摘要为准」改为指向计数与 `task_list_project` |
| `docs/task-wall-digest-design.md` §5.2、`docs/user-notice-design.md` §15 | 各加一句指向本文 |
| `plugin/commands/os-help.md` | 写明 Leader 规则与 /loop 现在在哪看 |
| 测试 | 见 §6；现有受影响的用例在 `tests/unit/test_session_bootstrap_briefing.py`、`tests/unit/hooks/test_briefing_digest_block.py`、`test_owed_start.py`、`test_slow_resume.py`、`test_session_bootstrap_loop_path.py`、`test_injection_sanitize_e2e.py`、`tests/integration/test_user_notice_hooks_live.py` |

机检：I1（副本逐字节同步）、I22（用户行单出口，不受影响但要过）、I24（清洗实现只许两处，新段落照旧逐行过 `_sanitize_inline`）、I30（新目录只经 `hook_core.os_data_dir()` 拼）。新增一条机检建议：启动简报里不得再出现 `/api/teams` 的列表渲染（防回退）。

版本错配：新 hook 配旧服务，计数段退回摘要前三行，其余不受影响；旧 hook 配新服务，行为与现在完全一样。

二期（另立任务）：Codex 补方向记忆，方向记忆的取数与渲染收进 `hook_core.py`。

不做：不新增工具或端点；不给简报加配置开关；不动方向记忆的内容、配额与分桶；不加定时器或后台清理。

## 6. 验收方式

**隔离用例（改前红、改后绿），都从真实 hook 脚本入口跑子进程，假服务复用生产的摘要构建与渲染：**

1. 启动：输出里没有团队列表、Top5、自动唤醒；有两行协议、计数三行、方向记忆，条数与服务端返回一致。
2. 同一会话 id 再以 resume 跑一次：这个 hook 的标准输出为空。
3. 改一条方向记忆后再 resume：只出方向记忆整段，开头有「以这一份为准」。
4. 服务不可达时 resume，再发一条消息：只出「服务已就绪」那一句，不出整份。
5. 有送达记录时以 compact 跑：仍出整份。跑 `pre_compact_save.py` 之后记录不存在。
6. 送达记录损坏或缺失时 resume：出整份（拿不准就发）。
7. 首次派工带那一句，第二次不带，压缩后的第一次又带。

**撤回实验（两个）：** 去掉恢复时的哈希比较，用例 2 必须红；去掉压缩前删记录，用例 5 的后半必须红。

**实地复测：** 部署后正常使用一周，用附录 A 的脚本对同样的目录重跑，加 `--since <部署日期>`，对照下表：

| 指标 | 基线 | 目标 |
|---|---|---|
| 首次启动中位字数 | 3,897 | 不超过方向记忆段加 400 |
| 恢复（方向记忆未变）时 `session_bootstrap` 的注入 | 中位 3,771 | 0（只剩恢复时间一行，约 50） |
| 欠账补发 | 中位 4,106 | 不超过 40，或等于方向记忆整段（有变化时） |
| 一段上下文里的第二份及以后 | 88 份、29.8 万字 | 只在方向记忆有变化时出现 |
| 启动与压缩后的注入里带方向记忆的比例 | 100% | 100%（必达不能降） |
| 简报里出现 `session-` 团队名 | 每份都有 | 0 |

**故障注入（按「验收靠故障注入不靠时长」）：** 各做一次并从转录里取证：杀掉会话再恢复且服务未起（欠账路径）；压缩时服务不可达（压缩欠账，下一条消息应补整份）；压缩前 hook 跑完后立刻杀会话再恢复（记录已删，应发整份）。

## 7. 风险

| 风险 | 说明 | 应对 |
|---|---|---|
| 必达内容漏发 | 送达记录说发过，上下文里其实没有 | 拿不准就发；压缩两道复位；§4.3 列出了唯一不防的情形 |
| 统筹会话少了被动提醒 | 不再每次看到最优先 5 条 | 计数三行保留停滞、阻塞、等用户的条数；§8 决策 1 可选保留 |
| 这是对已有裁定的减法 | 2026-09-29 裁定简报内嵌整份任务墙摘要（`docs/task-wall-digest-design.md` §2） | 列为 §8 决策 1，拍板后把结论记到任务墙 |
| 首次派工那一句增加了 `workflow_reminder.py` 的职责 | 该文件已有 2,574 行 | 只加一个提醒项，状态读写用 `user_notice.py` 的送达记录函数，不在这个文件里另存；不做则退回 §8 决策 2 的备选 |

## 8. 需维护者拍板的决策

每一项都可以不看正文直接判断。

**决策 1：启动简报里的任务墙摘要，从整份（约 930 字）缩成计数三行（约 150 字）。**
推荐：缩。
理由：最近动静 5 条和最优先 5 条是「现状」，`task_list_project` 一次调用就能拿到，而且更新；真正起提醒作用的数字（未关多少、几条停滞、几条等用户、阻塞多久）都在保留的三行里。实测 19 个会话里 4 个从没碰过 OS 工具，8 个从没查过任务墙。
代价：这是对 2026-09-29「简报内嵌整份摘要」裁定的减法。统筹会话启动与压缩后不再被动看到具体任务标题。统筹会话现在很少主动查任务墙（最多的 12 次），数据分不清是简报替它查了，还是它本来就不常需要；如果是前者，缩了之后它要多查几次。这一项随时可以改回去。
不缩的话：每份多约 750 字，首次启动的减幅从 33% 降到约 14%。

**决策 2：不判定「统筹会话」。Leader Top5 与 /loop 建议从启动简报拿掉，其中与派工有关的两条改为首次派工时给一句。**
推荐：照此做。
理由：启动时没有任何可靠信号能区分统筹与非统筹，实测里行为也分不干净；内容跟着动作走就不需要判断。Top5 里对所有会话都成立的两句并进头部，人人都有。/loop 建议 282 次出现、0 次被执行。
代价：`workflow_reminder.py` 多一个提醒项。只靠信道协作、不派子 agent 的统筹会话收不到那一句（那一句对它也不适用）。
备选：Top5 原样留在启动简报里，人人都收，每份多 332 字，零风险；/loop 建议仍然拿掉。如果不想动 `workflow_reminder.py`，选这个。

**决策 3：「团队: N 个活跃」和后面的 session id 列表整段删除，不留数量。**
推荐：删。
理由：名字不可执行；列表不分项目，会把别的项目的在线会话露给当前会话；本会话在飞的 agent 已由压缩检查点给出。顺带省掉每次启动拉全部团队（现有 943 支）的请求。
代价：无已知用途受影响。如果想留一个数，需要先让它只数本项目的。

**决策 4：恢复时凭 hook 本地的送达记录决定发不发；方向记忆变了整段重发，不做逐行差异；拿不准就发。**
推荐：照此做。
理由：宿主自己的去重实测 8 次里只生效 5 次，欠账补发那条通道完全不去重，不能依赖。整段重发比差异安全，而方向记忆十次恢复只变一次。
代价：数据目录多一个 `brief-state/` 小目录（每会话一个几百字节的文件，写入时顺手清过期的）。用户回退对话到某次恢复之前时，可能短时间带着旧版方向记忆（§4.3）。

**决策 5：方向记忆全量必达不动，接受瘦身后它占 80%、首次启动仍有 1,200 到 2,900 字。**
推荐：本任务不动。
理由：方向记忆是约束与护栏的唯一运行期通道，按类别裁剪会造出「有条规矩没传到」的事故；它的总量已有写入侧配额管着。
要再省的话：另立任务整理各项目桶的内容（实测各项目 7 到 18 条、950 到 2,558 字，差别全在项目桶），属于记忆整理，不是 hook 的事。

**决策 6：Codex 主会话目前收不到方向记忆，另立任务补上。**
推荐：立任务，与本任务分开做。
理由：这是必达内容的缺口，比瘦身更该修；但它是加法（Codex 启动注入会从约 1,035 字增到 2,000 到 3,600 字），而且要先查实 Codex 压缩后启动注入还在不在。
代价：不做的话，Codex 会话继续不知道方向层的约束，只能靠它自己调 `memory_list`。

**决策 7：分两期。一期只动 Claude Code 的 hook 和服务端的一个计数文本；二期做 Codex。**
推荐：分。
理由：一期以删为主，可以单独验收；二期涉及第三个宿主副本和一次提取重构。

## 9. 一期施工记录（与上文的出入）

一期按 §5 改完，又按两份对抗审查返修了一轮（问题编号见任务 f6f3e59d 的审查报告）。验收用例在 `tests/unit/hooks/test_session_brief_slim.py`（§6 的七条与四个必达守卫）、`test_session_brief_records.py`（记录、欠账、混装），以及 `tests/integration/test_session_brief_live.py`（真实服务请求通道占满）。与上文不同或上文没写到的：

**简报内容**
- 头部两行照 §4.6 样例。旧头部第三行「需要工具时先核对当前宿主可用工具与参数」随之拿掉，工具面仍指向 `/os-help`。项目名放在「」里，逐字段清洗、截到 200 字；解析不出名字时只出「协议：…」。
- 旧服务没有 `counts_text` 时，取整段摘要的两行计数，标题换成计数标题（原标题会说「下列其中 N 条」，下面却没有列表）。
- 找不到 loop.md 时，派工提示里只说「要持续盯产出可运行一次 /loop。」。loop.md 路径是引用文本，过清洗。

**归属与探活**
- 探活改用 `/api/context/resolve`，不用 `/api/health`。`/api/health` 不占数据库通道，服务忙时它照样秒回，后面的取数却全部超时；旧做法会把「问不到」当成「未注册」，出未注册简报还落记录。现在 resolve 答不上就是「不知道」，按服务未就绪处理：记欠账，下一条消息补整份。data_dir_split 仍单独问 `/api/health`。
- 拿 `/api/projects` 列表按前缀回退匹配的那段删掉了。服务端 resolve 本来就按路径边界匹配；resolve 答了「未注册」时，回退只可能把相邻目录（`/work/foo-archive` 之于 `/work/foo`）错认成项目。服务端 resolve 自 v1.3.0 起就有。

**送达记录**（`user_notice.py`，三处副本同步）
- 格式 `{v, session_id, gen, at, project, sections}`，`v` 为 1。版本不认识、`sections` 为空或缺跟踪段落、字段类型不对、会话 id 不符、文件读不出，一律按「没发过」处理，发整份。
- 键是配置目录加会话 id 的哈希：两套 Claude Code 配置目录共用一个数据目录时，同一个会话 id 的记录、欠账和派工标记互不相干。Codex 的欠账键保持原样（只有会话 id），二期再看。
- 代次 `gen`：新上下文（startup、clear、compact、fork 的启动，以及压缩前）只推进代次、清空内容，不删文件；写记录的一方带着建简报时读到的代次，写前核对，代次已变就放弃。这样压缩前后并发的恢复写不回旧内容。
- 「没取到」不等于「变空了」：方向记忆、待决事项（接口 200 但没有 `items` 也算没取到）取数失败记为未知。整份简报照发已取到的部分，未知段落在记录里记空值，并记一笔「补段落」型欠账，下一条消息只补这些段落（开头「补上此前没送到的…」），随本条消息自己的提示一起出；恢复时未知的段落不发、也不改记录。
- 每份差量开头、恢复与分叉时的整份末尾带毫秒时间戳，A→B→A→B 时两份 B 不会逐字节相同。
- 只在数据根目录已存在时建 `brief-state/` 与 `start-owed/` 子目录，运行期不建数据根。

**欠账**
- 输出写出后才删：启动 hook 写出后才结清本会话之前的欠账；提示 hook 先把欠账文件改名占住，输出写出后删，没写出就还原。占住后 hook 死掉，30 秒后自动重新算作欠着。启动 hook 的输出没写出时，把这次启动记成欠账。
- 连续两次补不上（超时或缺段落）只搁置 120 秒，不删除；搁置期间 `start_owed` 答「没有欠账」，提示照常，旧调用方（Codex）不受影响。

**派工提示**
- 记录旁按代次放标记文件 `….g<代次>.hint`，用 O_EXCL 创建来认领，一个上下文只给一次，并行派工也只出一次。先渲染好提示（含 loop.md 查找）再认领；输出没写出就还原标记，下一次派工再给。只在已注册项目的整份简报之后欠；payload 带 `agent_id` 的派工（子 agent 自己派）不认领。
- 插件登记的枚举与 loop.md 查找收进 `hook_core.py`（`enabled_plugin_installs`、`loop_prompt`、`source_checkout`），孤儿链判定与派工提示共用这一份。

**混装（安装器先覆盖入口脚本、再覆盖支持模块的那段时间）**
- 入口脚本按能力探测：`user_notice` 没有送达记录（`BRIEF_RECORD_VERSION`）时，不记录、每次发整份、欠账按旧方式结清；没有 `reset_brief_state` 时压缩前照存检查点；没有 `claim_dispatch_hint` 时不出派工提示但原有提醒照出；`hook_core` 没有 `enabled_plugin_installs` 时不判孤儿。用例以 v1.17.1 的两个支持模块为夹具（`tests/fixtures/hooks/`，后缀 `.py.txt`，不进代码扫描）。

**其他**
- I34：会话启动 hook（CC 两份副本与 Codex 启动入口）的字符串字面量里不得出现 `/api/teams`。
- 服务端：`digest_payload` 多一个 `counts_text`（`render_digest_counts`，两行计数从 `_render` 抽成 `_count_lines` 共用）；`GET /task-wall` 内嵌的 digest 也带上它，`task_list_project` 的精简视图只取 `text`，不受影响。

## 附录 A：复测脚本

只读，不触发 hook，不写任何文件。参数是 Claude Code 配置目录下的 `projects` 目录，可给多个；`--since` 用来只看部署之后的记录。输出按来源、按项目的分段字数，一段上下文里第二份及以后的份数与字数，以及每个新上下文（startup、clear、compact）的启动之后有没有收到整份简报、整份里带不带方向记忆：启动事件取自 SessionStart 的 hook_success 记录，下一次启动之前（含经下一条消息补发的）没有出现整份简报就记为漏发，整份全丢的启动也会计数，不会因为没有简报附件而不出行。脚本同时认新旧两套文字，同一个脚本既能重算基线，也能量部署后。

```python
#!/usr/bin/env python3
"""Read-only: measure what the session-start hook injected, from real Claude Code transcripts.

Usage: python3 measure_start_brief.py [--since YYYY-MM-DD] <projects dir> [<projects dir> ...]
A projects dir is <Claude Code config dir>/projects. Nothing is written, no hook runs.
"""
import collections
import glob
import json
import os
import statistics
import sys

SEGMENTS = ("pre", "head", "team", "digest", "top5", "memories", "decisions", "wake", "tail")
STARTS = {"=== 任务墙": "digest", "任务墙摘要取不到": "digest", "=== Leader核心规则": "top5",
          "=== 方向记忆": "memories", "=== Leader简报:": "decisions", "=== 自动唤醒": "wake"}
# First lines of a whole brief, before and after the slimming (task f6f3e59d).
WHOLE = ("[AI Team OS] Session启动", "[AI Team OS] 当前目录未注册", "[AI Team OS] 项目「", "[AI Team OS] 协议：")
# First lines of what a resume or an owed start adds to a context that has the brief.
PARTIAL = ("[AI Team OS] 服务已就绪；", "[AI Team OS] 补上此前没送到的")
CHANGED = "自上次注入后有变化，以这一份为准"
# Starts whose context holds no brief yet: each must be followed by a whole brief.
NEW_CONTEXT = ("startup", "clear", "compact")
START_WINDOW_S = 30  # the hooks of one start report within this many seconds of each other


def is_brief(text):
    return text.startswith(WHOLE + PARTIAL) or (text.startswith("[AI Team OS] ") and CHANGED in text.split("\n")[0])


def segment(text):
    """Split one injected context into named segments: {name: text}."""
    parts = {name: [] for name in SEGMENTS}
    current, wake_lines = "pre", 0
    for line in text.split("\n"):
        start = next((name for prefix, name in STARTS.items() if line.startswith(prefix)), "")
        if line.startswith(WHOLE + PARTIAL) or (line.startswith("[AI Team OS] ") and CHANGED in line):
            current = "head"
        elif current != "pre" and line.startswith("团队:"):
            current = "team"
        elif start:
            current, wake_lines = start, 0
        elif current == "memories" and line.strip() and not line.startswith("  "):
            current = "tail"
        elif current == "wake" and wake_lines >= 4 and line.strip():
            current = "tail"
        wake_lines += current == "wake"
        parts[current].append(line)
    return {name: "\n".join(lines) + ("\n" if lines else "") for name, lines in parts.items()}


def seconds(stamp):
    """An ISO timestamp as seconds (enough to order and to window; no timezone arithmetic needed)."""
    import datetime
    return datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def transcript_events(projects_dir, since):
    """Yield ("start", project, session, source, ts, "") and ("brief", project, session, via, ts, text)."""
    for path in sorted(glob.glob(os.path.join(projects_dir, "*", "*.jsonl"))):
        project = os.path.basename(os.path.dirname(path))
        source, last_start = "", {}
        with open(path, encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if "hook_additional_context" not in line and "hook_success" not in line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                item = record.get("attachment") or {}
                stamp = record.get("timestamp") or ""
                if record.get("type") != "attachment" or stamp < since:
                    continue
                session = record.get("sessionId")
                if item.get("type") == "hook_success" and item.get("hookEvent") == "SessionStart":
                    source = str(item.get("hookName") or "").replace("SessionStart:", "")
                    previous = last_start.get(session)
                    if previous is None or previous[0] != source or seconds(stamp) - previous[1] > START_WINDOW_S:
                        yield ("start", project, session, source, stamp, "")
                    last_start[session] = (source, seconds(stamp))
                if item.get("type") != "hook_additional_context":
                    continue
                content = item.get("content")
                text = "\n".join(map(str, content)) if isinstance(content, list) else str(content or "")
                if is_brief(text):
                    via = source if item.get("hookEvent") == "SessionStart" else "owed"
                    yield ("brief", project, session, via, stamp, text)


def report_sizes(rows):
    print(f"briefings {len(rows)}  chars {sum(len(row[4]) for row in rows)}")
    groups = collections.defaultdict(list)
    for project, _session, via, _at, text in rows:
        groups[("source", via)].append(text)
        groups[("project", project)].append(text)
    for key in sorted(groups):
        texts = groups[key]
        sizes = sorted(len(text) for text in texts)
        print(f"\n{key[0]} {key[1]}: n={len(texts)} total={sum(sizes)} median={int(statistics.median(sizes))} "
              f"min={sizes[0]} max={sizes[-1]}")
        for name in SEGMENTS:
            lengths = [len(segment(text)[name]) for text in texts]
            if any(lengths):
                print(f"  {name:9s} median {int(statistics.median(lengths)):5d}  max {max(lengths):5d}")


def report_delivery(starts, rows):
    """Every start of a new context must be followed by a whole brief before the session's next start."""
    by_session = collections.defaultdict(list)
    for kind, project, session, source, at, text in sorted(starts + [("brief",) + row for row in rows],
                                                          key=lambda event: event[4] or ""):
        by_session[session].append((kind, source, text))
    counted = collections.Counter()
    for events in by_session.values():
        for index, (kind, source, _text) in enumerate(events):
            if kind != "start" or source not in NEW_CONTEXT:
                continue
            following = []
            for later_kind, _later_source, later_text in events[index + 1:]:
                if later_kind == "start":
                    break
                following.append(later_text)
            whole = next((text for text in following if text.startswith(WHOLE)), None)
            counted[(source, "starts")] += 1
            counted[(source, "whole")] += whole is not None
            counted[(source, "memories")] += whole is not None and "=== 方向记忆" in whole
    print("\nnew-context starts and their whole brief (missing = no whole brief before the next start):")
    for source in NEW_CONTEXT:
        starts_n = counted[(source, "starts")]
        print(f"  {source:8s} starts {starts_n:4d}  whole {counted[(source, 'whole')]:4d}  "
              f"missing {starts_n - counted[(source, 'whole')]:4d}  with direction memories "
              f"{counted[(source, 'memories')]:4d}")


def main(argv):
    since = argv[argv.index("--since") + 1] if "--since" in argv else ""
    roots = [arg for arg in argv if arg not in ("--since", since)]
    events = [event for root in roots for event in transcript_events(os.path.expanduser(root), since)]
    starts = [event for event in events if event[0] == "start"]
    rows = [event[1:] for event in events if event[0] == "brief"]
    report_sizes(rows)
    report_delivery(starts, rows)
    # Copies alive in one context window: a compaction or /clear starts a new window.
    by_session = collections.defaultdict(list)
    for row in rows:
        by_session[row[1]].append(row)
    repeats = repeat_chars = 0
    for session_rows in by_session.values():
        first = True
        for _project, _session, via, _at, text in sorted(session_rows, key=lambda row: row[3] or ""):
            if not first and via not in ("compact", "clear"):
                repeats += 1
                repeat_chars += len(text)
            first = False
    print(f"\nsecond or later copy in one context window: {repeats} briefings, {repeat_chars} chars")


if __name__ == "__main__":
    main(sys.argv[1:])
```

整份与补发的开头收在 `WHOLE`、`PARTIAL` 与 `CHANGED` 里；以后再改简报的标题行，改这三处即可。

Codex 侧的对照方法：在 `sessions/` 下的 rollout 里取 `type=response_item`、`payload.role=developer`、正文含 `[AI Team OS` 的消息，按是否含「Codex 适配已加载」「工具索引」「方向记忆」分类计数。
