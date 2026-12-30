# 变更日志

AI Team OS 的所有重要变更均记录在此文件中。
格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/)

## [1.19.1] - 2026-12-30

按版本号这是一个 **patch** 版本，但改动比通常的补丁多，更新前请先读升级说明。OS 不再为每个 hook 起一个进程：Claude Code 与 Codex 把事件直接交给运行中的服务，只有会话启动仍运行脚本。在我们的负载测试里，这样做没有一次 hook 超时，同场运行的 Claude Code 旧 hook 则有。仍然漏掉的工具调用，由会话自己的记录文件补上。用量概览可以看你选的任意一段时间，从 24 小时到总计。在 Codex 里，OS 现在也拒绝它在 Claude Code 里拒绝的那些命令。服务空闲时的 CPU 占用约为原来的五分之一。**更新后先重启服务，再重开每个会话。Codex 会请你重新信任六个 hook。新 hook 需要 Claude Code 2.1.63 或更高、Codex 0.149.0 或更高。服务没在运行时，OS 在两个宿主里都不拒绝任何命令**（见升级说明）。

### 新增

- **用量概览：自己选时间范围**：24 小时、7 天、30 天（默认）、一年、总计或自定义日期；也可以在热力图上点一天，或拖选一段。五个汇总数字、各项目用量与走势现在都按这段时间算，合计相等；原来它们各有各的固定时段。走势在一天以内按小时，62 天以内按天，更长按周。范围保留在地址里，项目的「用量」标签页用法相同。第一次切到另一个预设约需 0.75 秒（原来 0.05 秒，在一台忙碌的机器上测得），新数字到之前旧数字变淡留着。
- **漏记的工具调用由会话记录补上**：服务没在运行、正在重启或太忙，事件没送到 OS 时，OS 会在每轮结束、子 agent 结束、会话结束和服务启动时，从宿主自己的会话文件里读出这次调用。Claude Code 与 Codex 都适用。每次调用只记一次，连同它带来的派工、消息与决策记录。Codex 从未报告结束、一直停在「进行中」的调用，也用同样的办法收尾。在一份数据库副本上重放 20 小时的真实 Codex 使用（8,783 次调用），缺的 15 次和没收尾的 148 次全部补齐。从本版第一次启动起算，更早的不补；只补 OS 已经认识、属于已登记项目的会话。
- **Codex：OS 拒绝三类命令**：删除有未保存工作的 worktree 或分支、用 `git add` 加入机密文件、往别的会话正在用的分支提交。OS 判不出命令会动到什么时也拒绝：同一行里先 `git checkout` 或 `git switch` 再提交，或者删 worktree、删分支、提交的目标要到运行时才知道，例如 `git worktree remove "$W"` 或 `cd "$REPO" && git commit`。这些是 Claude Code 里原有的拒绝，现在由同一份代码判定，两个宿主也看得见对方占用的分支。用户看到一行字，模型另外收到原因与正确做法。可以运行的命令直接放行，不出一个字。需要 Codex 0.166.0 或更高，更早的版本不告诉 OS 命令在哪个目录运行。在 Codex 桌面版或 VS Code 里、OS 看不到窗口的会话不占用分支。
- **价格晚到时自动补上 Claude 的金额**：公共价格表收录一个新模型，可能比你第一次使用它晚几个小时；这期间结束的会话只有用量、没有金额，直到你运行 `aiteam usage backfill`。现在，近 30 天内活动过的会话与子 agent，在价格下载到之后会自动补上缺的金额。已记录的用量与已有的金额不变。不下载价格的机器仍需运行 `aiteam usage backfill --apply`；转录已不在，或没有请求 id 的请求，仍然没有金额。
- **提示 E41 说明 Claude Code 的事件为什么没送到**：沙箱、`allowedHttpHookUrls` 名单、Claude Code 低于 2.1.63，或服务地址变了。安装程序与会话启动都会写明是哪一种、要改什么。
- **面向集成**：`GET /api/usage/overview` 与 `GET /api/pricing/usage-overview` 一次读出用量页显示的全部内容（用 `range`，或 `first_day` 加 `last_day`）。`POST /api/hooks/cc` 接收 Claude Code 的 hook 事件，`POST /api/hooks/cc/guard` 应答更新前打开的会话。REST 端点 293 个，原为 289 个；MCP 工具仍为 127 个。

### 变更

- **Claude Code：不再为每个 hook 起进程**：提问、工具调用、子 agent 的开始与结束、压缩，以及一轮或一个会话的结束，都直接送到服务，由它记录并回答。机器空闲时，`ls` 运行前的检查耗时 9 毫秒，原来 106 毫秒（中位数）。一台 12 核 Mac 的负载从 66 升到 209 时，经服务处理的 60 次提问没有超时，99% 在 122 毫秒内得到回答；同场的旧 hook 60 次里有 11 次撞上 5 秒时限。
- **Codex：不再为每个 hook 起进程**：Codex 同样如此，走它已经连着的 MCP 连接。在一台负载约 21 的 12 核 Mac 上，处理一次工具完成耗时 13 毫秒，原来 124 毫秒；一次提问 32 毫秒，原来 128 毫秒（各 60 次的中位数）。
- **Claude Code 的守卫改由服务判定**：机器忙时，旧的守卫进程可能来不及算完，于是拒绝了无害的清理，或者让命令没经检查就运行。在每核 30 个忙碌进程的测试里，它对干净 worktree 的 12 次删除误拒了 9 次，12 次加入机密文件有 4 次没经检查；服务对 120 条命令全部判对。一次判定现在最多用 8 秒；仍不够时，明写着删除 worktree 或分支的命令被拒绝，其他命令放行。服务没在运行时，不拒绝任何命令。
- **后台做的事更少**：在一位开发者的机器上，服务空闲一小时约用 39 秒 CPU，原来约 202 秒。新的工具调用与新的 Codex 应答现在各存一份，原来各存两份，所以数据库增长变慢；已有的记录保持原样。
- **统计 Codex 用量时等得更短**：统计时要占着数据库的写锁，所有会话的 hook 都得排队。现在只在核对与写入时占锁：在一份 7.7 GB 数据库的副本上做完整回填，最长的一次 0.53 秒。会让所有请求停下来的内存回收也更短，重负载下最长的一次 0.48 秒。
- **Dashboard**：「任务看板」现在是「打开项目」旁边的一个按钮，不再是数字下面的一行小字，手机上也看得到。待处理页与任务页的任务列表里，标题不再随项目名长短左右错开。
- **Agent 模板**：`builder` 与 `reviewer` 现在按一份取自 Fowler《重构》的坏味道清单检查代码，`reviewer` 把发现分为 P0 到 P3 四级，`architect` 还要写明设计不考虑哪些情形、测试什么。`os-workflow` 技能现在只讲 agent 怎样把结果写回来。
- **README 与指南**：README 从约 1,090 行缩到 144 行。细节移到 `docs/` 下的六份指南，各有英文与中文：安装、功能、Dashboard、用量、MCP 工具与技术参考。
- **随包的 Codex 价格**：12 月 24 日对照 LiteLLM 的公共价格表核对过。没有价格变动；6 个较早的 Codex 模型补上了 Batch 价，是 Standard 的一半。

### 修复

- **关掉拉起服务的那个终端，服务跟着停**：关闭窗格会结束从它启动的一切，服务也在内。现在服务独立运行。有一个连带变化：拉起服务的那个 Claude Code 会话，现在和其他会话一样，按你对「来自其他会话的消息」的设置接收唤醒消息。
- **macOS 上挂着磁盘映像时，服务停不下来**：macOS 临时挂载着磁盘映像时，停止、重启或更新服务会被拒绝。现在与此无关的磁盘告警不再计入。
- **由 launchd 保活的同步中心上的 `aiteam service restart`**：更新使接口代际升高之后，它会被拒绝。现在它能重启中心。
- **删除装着 worktree 的文件夹**：`.worktrees/` 下的普通文件夹，原来会因为仓库别处的改动而被拒绝删除，现在可以删。反过来，装着 worktree 的文件夹，如果外层不是 Git 仓库、是裸仓库，或不列出未跟踪文件，原来不经检查就能删；现在先逐个检查里面的 worktree。
- **活动页的状态或归属不对**：被拒绝的命令原来一直停在「进行中」，现在显示为失败。没有主 agent 记录的会话里，主会话的命令原来被记到它的某个子 agent 名下，现在不会了。从 Codex 发起的会议与派工，现在和 Claude Code 一样留下决策记录。
- **子 agent 压缩后丢了自己的开场说明**：它拿到的是主会话的简报，而且主会话的记录被改得像是自己压缩过一样。现在子 agent 重新拿到自己的说明，主会话不受影响。
- **插件安装下 OS 认不出自己的工具**：插件给这些工具加了更长的名字，信道名字、决策记录与工具统计因此都漏掉了它们。出于同样的原因，七个 agent 模板仍然能删除项目或重启服务，而它们本不该能。现在两者都与源码安装一致。
- **插件在拒绝 `pip` 的 Python 上首次启动**：对 Homebrew 的 Python 和某些 Linux 发行版的 Python（PEP 668），插件现在自动装进你的用户目录，并写明装在哪里。由其他原因（例如没有网络）造成的失败，不再报告成 PEP 668。

### 升级说明

- **先重启服务，再打开会话**：新 hook 把事件交给服务，而只有本版的服务能接收。由同一份安装拉起、正空闲的服务，更新程序会替换；其他情况请在没有会话干活时运行 `aiteam service restart`（`aiteam` 不在 `PATH` 上时用 `python3 -m aiteam service restart`），再用 `aiteam service status` 核对。在此之前，更新后打开的会话会在工具调用上显示 hook 失败，这些调用不会记录，以后也不补。然后重开每个会话，并重新加载打开着的 Dashboard 标签页。更新前打开、还没关的会话继续用旧 hook，新服务同样应答。
- **Claude Code 源码安装**：在安装 checkout 里、`master` 分支上运行 `git pull --ff-only`，然后 `python3 install.py --update`。它替换当前配置目录里的 hook，以及登记为由这个 checkout 安装的其他每个配置目录里的；没有这种登记的目录，加上 `--config-dir PATH` 再运行一次。hook 里现在写有服务的地址，所以把服务换到另一个端口之后，请再运行一次更新并重开会话。
- **Claude Code 插件**：运行 `claude plugin marketplace update ai-team-os`，然后 `claude plugin update ai-team-os@ai-team-os`，再重启 Claude Code 两次，与 1.19.0 一样。如果你曾经用 `PIP_BREAK_SYSTEM_PACKAGES=1` 把包强装进一个拒绝 `pip` 的 Python，那份副本不会自己更新：插件更新后，用那个 Python 运行 `<python> -m pip install --upgrade --break-system-packages git+https://github.com/CronusL-1141/AI-company.git`，再重启 Claude Code。
- **Claude Code 2.1.63、沙箱与地址名单**：先核对这三项，因为只要碰上一项，OS 就只收到会话的启动：没有记录、没有守卫、没有提示；MCP 工具照常可用，也不会误拒命令。低于 2.1.63 时，先升级 Claude Code，再运行一次 OS 的更新（插件只需重开会话）。开着沙箱时，在 `settings.json` 的 `sandbox.network.allowedDomains` 里加上 `"127.0.0.1"`，再重开会话。已经有 `allowedHttpHookUrls` 名单时，把 `"*//127.0.0.1:*/api/hooks/cc"` 加进去；没有就不要为 OS 新建。安装程序从不改动这些设置。
- **Codex：更新，然后重新信任六个 hook**：在安装 checkout 里运行 `python3 scripts/codex_adapter.py upgrade`。如果它说运行中的服务还是旧版，运行 `aiteam service restart`，再运行 `python3 scripts/codex_adapter.py update`。下次打开 Codex 时，它会说有六个 hook 需要审阅：选 `Trust all and continue`，或者在终端里打开 `/hooks`，或者在 Codex 桌面版里打开「设置 → 编码 → 钩子」。这六个是 PreToolUse、PostToolUse、UserPromptSubmit、SubagentStart、SubagentStop 与 Stop。SessionStart 保持已信任；去掉的两条登记不需要你做什么。在你信任之前这六个不运行，也没有任何报错；`codex exec` 从不询问。
- **Codex 0.149.0，以及保留旧 hook 的情形**：最低版本现在是 0.149.0（原为 0.145.0）。0.163 及以前的 Codex 不等 OS 连上，会话开头几次操作可能显示一段红色的 `Hook failed`，操作照常执行。以下情形，更新会保留旧 hook 并说明原因：低于 0.149.0 的 Codex 近 30 天用过同一个 Codex home；OS 经 stdio 连接，或在 Windows 上；只管理 hook（`--hooks-only`）；你的 `enabled_tools` 或 `disabled_tools` 挡住了 `os_hook_event`；或者服务由另一份较旧的安装拉起。旧 hook 照 1.19.0 那样记录，不需要重新信任，但不拒绝命令。按它给出的原因处理后再运行一次更新；升级 Codex 之后，先用新版打开一次会话。
- **Codex 的 PreToolUse hook 现在能拒绝命令**：在此之前它只做记录。它拒绝「新增」里列出的那些，从 Codex 0.166.0 起，并且在你信任它之后才生效。同一行里先建分支再提交也在其中，请拆成两条命令。
- **服务没在运行时，什么都不拒绝**：在 1.19.0 里，Claude Code 的守卫没有服务也能工作。现在两个宿主里的命令都会不经检查直接运行，直到服务恢复；漏掉的调用事后补记。Claude Code 每个会话提一次 hook 失败。Codex 对每个事件显示一段红色的 `Hook failed`，每次工具调用两段，OS 关不掉它。中途失去服务的会话会自己恢复；打开时服务就不在的 Codex 会话需要重开。
- **多机同步**：同步的活动表多了两列，所以在两台机器都运行本版之前，边缘保持离线。请两边都更新。
- **第一次启动时就地更新数据库**：新增两张只属于本机的表（`cc_transcript_positions` 与 `cc_transcript_cutoff`）、三个对旧记录留空的列（`agent_activities.ended_at`、`agent_activities.tool_events` 与 `codex_usage_source_cursors.ledger_seen`）和一个索引；删除四个没有用处的索引，并清掉 Codex 日志已作废的读取位置。这些自动完成，不改动任何用量、活动或任务记录。文件不会变小，腾出的空间会再次使用。
- **读取 `GET /api/events` 的脚本**：新的工具调用不再出现在默认列表里。加上 `tool_calls=true` 才有（不能与 `each_type` 同用，那样回 422）。MCP 工具 `event_list` 也不列它们，请用 `agent_activity_query`。API 没有其他不兼容的变化，接口代际仍是 9。
- **回退到 1.19.0**：Codex 要先用本版运行 `python3 scripts/codex_adapter.py uninstall --apply`，再检出 v1.19.0，重新安装适配器并信任它的 hook。顺序反了，新旧 hook 会同时存在，每次工具调用都显示错误；用本版卸载一次就能清掉。Claude Code 在 v1.19.0 的 checkout 里运行 `python3 install.py --update --offline`，它也会去掉新的 hook。然后重启服务，重开会话。1.19.0 能打开本版的数据库，但它的活动页不列出这期间的工具调用。

## [1.19.0] - 2026-12-20

一个 **minor** 版本。Dashboard 换了新布局：左侧导航栏列出每个项目和正在干活的会话，总览展示所选项目的任务、会话、记录与用量，所有页面跟随系统的浅色或深色外观，三个页面被取代或撤掉。新增的用量概览按时间和项目展示 Claude Code 与 Codex 的用量，金额按公开 API 价格计，在每个请求入账时就定下来；Codex 与 Claude 的价格现在从 LiteLLM 的公共价格表更新，其他电脑的用量可以从文件导入。在信道上点名一个会话，现在会唤醒它：Claude Code 会话在收件箱里收到这条消息，Codex 会话收到一条去读消息的提醒。每个会话有了自己的名字，也可以带着第一句话拉起一个可见的 Claude Code 或 Codex 会话。一份数据库现在只由一个 API 进程服务，各个入口都会找到并复用它；客户端与服务之间核对接口是否兼容，不再比版本号。`aiteam up` 只监听回环地址，API 拒绝来自其他网站的请求。退役的有：`channel_wait`、值守脚本与回合结束守卫、`fleet_dispatch` 连同定时唤醒、三个 Dashboard 页面，以及安装到本机的 `/os-release` 技能。之所以定为 minor 而不是 patch，是因为这些是新功能：3 个新 MCP 工具、新的 REST 端点（289 个，原为 275 个）、新表、提示 E37 到 E40，以及新命令（`aiteam service`、`aiteam launch`、`aiteam usage export`、`import` 与 `imports`、`aiteam account-usage check`）。**Codex 的 hook 授信没有变化，不需要重新批准。更新后请重启 API 和每个打开着的 Claude Code 与 Codex 会话。多机同步的中心要多跑一条命令，用过定时唤醒的节点在更新前有几步要做**（见升级说明）。

### 新增

- **Dashboard 新布局**：每个页面左侧都有导航栏。上半部分依次是总览、任务、项目、报告、用量，然后是 **更多**（其余页面都在这里，地址不变），设置在最下面；手机上导航栏变成底部栏。再往下每个项目一行：有会话在干活的项目排在前面并写出会话名（或写出有几个在跑），一条小色条显示这个项目近 7 天做完、正在做、暂缓与待办的任务，悬停可见数字。选中一个项目，总览里打开它的面板：四个任务数字，各自打开任务看板里对应的那一部分；本周节奏（新建、关闭、停滞、失败）；每个正在干活的会话，写明宿主、在做什么、做了多久，以及它的子 agent；暂缓的事与接下来要做的事；最近的任务动态、最新的报告与工作流运行；以及它近 30 天、近一年逐日与按模型的用量。读不到的数字显示为短横线，不显示 0。服务不再应答时，页面保留已显示的内容，写明从什么时候起，并提供「重试」。导航栏与总览读同一个新端点 `GET /api/overview`。
- **用量概览**：`/usage/overview` 按时间展示 Claude Code 与 Codex 的用量，取代用量归因（见移除）。导航栏里的「用量」打开它，可切换到套餐用量（Codex）。页面默认显示金额，包括近 30 天（金额、消息数、输出 token、活跃天数、连续天数）、近 30 天或近一年按项目的用量（不属于任何项目的用量排最后）、近一年逐日、近 7 天，以及近 24 小时逐小时；后两项可以按模型或按项目拆分。点选某个项目的那一行，只看这个项目。数字可以切换为 token（默认是输出，也可以选四层 token 中的任意一层，各层从不相加）或消息数；两个宿主都有用量时，还有一个供应方开关（全部、Claude、Codex）用来收窄页面。项目与供应方的选择保留在地址里。用量按本机日期累加，所以套餐额度重置不影响这里的数字；每台机器的用量，不论是同步来的还是导入的，都加在一起；没有机器选择器，多机同步的边缘节点会给出指向中心的链接以查看全貌。金额写作「≈ $1,234」这样的形式。有活动但没有计量，或者没有一个请求有价格的地方，数字是短横线，从不写 0 或 $0。页面在打开时和你按「刷新」时读取数据。项目的「用量」标签页对这个项目展示同样的视图。新端点：`GET /api/usage/series`（按本机日期或小时给出用量，参数有 `grain`、`span`、`group_by`、`fold`、`project_id`、`origin` 与 `harness`；每一段写明是已测量、部分测量、有活动但没有计量，还是早于第一条记录）与 `GET /api/pricing/usage-series`（同样的分段，以十进制字符串给出美元金额，没有任何价格的地方为 `null`，并按模型统计缺价的请求）。
- **按公开 API 价格计的金额，在每个请求入账时定下**：用量概览与套餐用量（Codex）累加的金额，是每个请求入账时按发生时所用价目存下的一份，以后价格再变也不会改写过去的金额；当时模型还没有价格的请求，取之后第一份有它价格的价目。Claude Code 的请求按请求 id 计价，依据模型、实际使用的速度、请求的完整输入量（价格随输入长度分档时）以及 5 分钟与 1 小时两种缓存写入。随包附带一份 Anthropic 公布的 API 价格（`anthropic-2026-12-16`，位于 `src/aiteam/data/claude_pricing.json`，来源见 `src/aiteam/data/README.claude-pricing.md`），覆盖 6 个 Claude 模型，包括 Anthropic 提供快速模式时的快速价与有生效日期的调价；其他 Claude 模型由下载补上（见下一条）。没有请求 id 或模型没有价格的 Claude Code 请求，以及由 OpenAI 以外的供应方提供服务的 Codex 请求，保留用量但没有金额；没有金额的请求不计入合计，悬停提示写明有几个。日志里没写服务档位的 `codex exec` 请求，在找到它的拉起记录之前按标准档计。金额是按公开价格的估算，不是账单，页面上也这样写明。
- **价格从 LiteLLM 公共价格表更新**：Codex（OpenAI）与 Claude Code 的价格不再等发版。用量概览或套餐用量（Codex）读取金额时，API 在后台检查价格是否到期，下载一次 LiteLLM 的价格表供两家共用。价格每天到期一次。核对失败，或者金额里有缺价的请求时，下一次尝试可以提前，但距上一次不少于 6 小时，所以一天最多尝试四次。页面从不等下载，也没有定时器：额度采样、`aiteam pricing`、`POST /api/pricing/quote` 与新增的只读端点 `GET /api/pricing/auto-update`（在用的价目，以及每家最近一次尝试与最近一次成功）都不会触发下载。不指定价目时，`aiteam pricing`、`GET /api/pricing/catalog` 与 `POST /api/pricing/quote` 现在使用下载的 Codex 价格，除非随包价目比它新。每家的价格在使用前都要过检查（结构符合预期、没有哪项价格与在用价格相差十倍以上、输出 >= 输入 >= 缓存输入），检查不过的那一家保留原有价格。下载的价格按档叠在随包价格上（一个模型的一个档位或速度、一段输入区间为一档）：LiteLLM 的价格相同时保留随包条目，只前移核对日期；价格不同时换成 LiteLLM 的价格，条目的输入上限、价格期、来源与备注保留；别名、标为缺价的模型以及 LiteLLM 没有收录的模型或档位（例如 `codex-mini-latest`）保留随包条目。以后的更新带来较新的随包价目时，Codex 通常保留下载的价格（只有它们最近一次核对早于随包价目时才被替换），Claude 则从随包价目核对当天的 UTC 零点起改用它，除非之后的下载改了价格；下载的价格继续使用时，随包价目里人工维护的条目在下一次核对时加入。价格没变时，核对只把价格的核对日期前移，价目保留原版本号，价格历史不新增条目。变过的 Codex 价目命名为 `litellm-<UTC 日期>-<8 位十六进制>`，下载的 Claude 价格按日期存成文件，从不覆盖。失败记入 API 日志。下载的价格未经人工核对。下载会发出什么、怎样让 API 不联网，见升级说明。
- **合并多台电脑的用量**：在用量概览里可以导出本机的用量，也可以导入其他电脑的文件。导出文件是 gzip 压缩的 JSON Lines，名为 `aiteam-usage-<电脑>-<日期>.jsonl.gz`，包含电脑名与项目名、宿主的会话 id、模型名（本地模型路径换成中性标签）、每 15 分钟的用量，以及那台电脑算出的金额。文件里没有对话内容、文件路径或账号信息，但仍请妥善保管。无法确认来源电脑或会话编号的请求不导出，页面、命令与文件会写明有几次。每个会话的每个 15 分钟只计一次，本机测得或经同步收到的数据优先于导入的数据。再次导入同一个文件可以补完中断的导入；超过 256 MiB 的文件，或者比已从那台电脑导入的文件更旧的文件，会被拒绝。在 **来自其他电脑** 下面可以给电脑改名、把它没匹配上的项目指派给本机项目（本机恰好只有一个同名项目时自动指派），或者移除它；再次导入它的文件即可恢复。从文件导入或经同步收到的用量不会再被导出，导入的用量也不计入 Codex 套餐估算。命令行同样可以做这些，只要这个版本已经在这份数据库上启动过，就不需要 API 在运行：`aiteam usage export --output desk.jsonl.gz`、`aiteam usage import desk.jsonl.gz --name Desk`、`aiteam usage imports` 与 `aiteam usage imports --remove Desk`。端点：`GET /api/usage/export`、`GET` 与 `POST /api/usage/imports`、`PATCH` 与 `DELETE /api/usage/imports/{computer_id}`。
- **点名唤醒**：在信道上点名一个会话，现在会立即送达，而不是等它的用户发下一条消息。Claude Code 会话在收件箱里收到消息本身，形式是一条来自另一个会话的消息：发送方及其宿主、信道、正文（超过 16,000 字符截断，并附读取全文的命令），以及回复用的 `channel_send` 调用。空闲的会话开始一个回合，忙碌的会话在当前回合结束后把它作为单独的一个回合，你在 Claude Code 里对其他会话消息的设置（接收、暂存或拒绝）照常生效；那个回合一开始，这条消息就算已读。Codex 会话收到一条简短提醒，以 `[AI Team OS wake <id>]` 结尾，说明怎样用 `channel_read(channel=..., wake_id=...)` 读取点名并确认。只唤醒在场的会话：有存活会话记录的 Claude Code 会话、窗口开着的 Codex 线程。点名从不打开窗口。同一宿主的两个会话之间的点名会存下并出现在未读提示里，但不推送。经本机 API 从 Dashboard 或脚本发出的消息，可以唤醒任一宿主的会话。Claude Code 一侧写入的是 Claude Code 在会话记录里登记的收件箱，这不是公开文档里的接口：会话记录里没有收件箱或协议不同的会话会被跳过，点名留在它的未读提示里。两个会话每次回复都互相点名时，OS 不会阻止它们互相唤醒。
- **Codex 唤醒按窗口状态投递**：AI Team OS 在 macOS 上拉起的 Codex 窗口，经它自己的 Codex app-server 送达。线程空闲时提醒排队，回合被打断后队列从最早的一条重新开始，正在进行的回合会在后面追加这条提醒（Codex 拒绝时改为排队一次）。你在 Orca 里打开的 Codex 窗口，如果处于很长或被打断的回合且输入框为空，提醒经 Orca 的命令行输入进去；有草稿、有对话框或有任何无法核实的情况时，改为排队。这类窗口在运行工具时，一次完成的工具调用可以把未读数和读取方法带回来。其他窗口经 `codex queue` 送达，用的是线程自己的 Codex home；判断不了这个 home 时跳过这次唤醒，回执写明原因。同一线程后续的点名并入它待送的那条提醒，不另加一条，直到这一组被读完，或者它的第一条提醒等了 10 分钟仍未确认。整组读完后，还在 Codex 队列里的提醒会被撤回，已经取出的则跳过。确认不了当前线程的窗口不唤醒；一次写入结果不明时，不会再发第二次。
- **跟踪唤醒，以及两个开关**：带点名的发送会返回 `wake_skipped`（没有推送的点名及原因）与 `wake_lookup`。把它的 `message_id` 传给 `channel_who`，就能跟踪一次 Codex 唤醒经过 `queued`、`accepted`、`turn_started` 或 `overdue`（10 分钟内没有收到目标提示 hook 的确认），读得到时还附目标回合的状态。`GET /api/channels/wake-deliveries` 按 `message_id` 或 `session_id` 列出投递台账（最多 200 行），带阶段与原因码，从不带消息正文。设置页新增「点名唤醒」卡片，每个被唤醒的宿主一个开关，默认都开，并显示近 24 小时的尝试次数和「近几次没见到效果」标记；`GET` 与 `PUT /api/settings/wake-push`（例如 `{"codex_enabled": false}`）效果相同，没有任何 agent 工具能改它们。以下情况唤醒推送不可用，卡片会写明原因：Windows、多机同步的节点、API 不止一个 worker、API 监听回环以外的地址，以及 API 找不到 `codex` 可执行文件时的 Codex（可用 `AITEAM_CODEX_BINARY` 指定）。提示 E37 对每个宿主说一次点名唤醒已开启；E38 在近期对某个宿主的唤醒没见到效果，或近期 Codex 唤醒仍未确认时出现。
- **每个会话一个名字，`channel_identity` 与 `channel_who`**：已登记项目里的每个主会话都有自己的名字，由宿主、项目目录与会话 id 组成，例如 `cc-ai-team-os-3ca3` 或 `codex-ai-team-os-3ccd`；子 agent 与一次性的 `codex exec` 运行没有名字。`channel_identity(name="reviewer")` 给会话改名，`name=""` 恢复默认名，`add_tasks` 与 `drop_tasks` 记录它在做的任务（最多 20 个）。这次调用只校验请求；改动在宿主的 OS hook 看到这次调用时生效，下一条提示会说明结果，所以需要这个宿主装好并授信了 OS 的 hook。别的会话占着的名字，要等那个会话离场后才连同它的未读消息转给你；默认名从不转让。`channel_who` 列出项目里在场的会话（名字、任务、宿主、在场状态、`is_you`），其余的只计数；`task_id` 查谁在做某个任务，包括不在场的持有者；`include_history`、`include_unknown_windows` 与 `include_wakes` 给出更多信息。它还会统计项目里打开着的 Codex 窗口（Orca、终端、VS Code、共用的后台守护进程），并把确认过的窗口挂到对应会话上；判断不了线程的窗口只计数，不能点名。Codex 会话只要窗口开着就算在场，不论空闲了多久。可选的 VS Code 扩展 `codex-windows.vsix` 从本版起随每个 GitHub Release 附带，在 macOS 与 Linux 上报告 Codex 编辑器标签页；见 `integrations/vscode-codex-windows/README.md`。
- **按需拉起会话**：可以带着第一句话拉起一个可见的 Claude Code 或 Codex 会话，入口有：Dashboard 里项目或任务上的「拉起会话」、`aiteam launch codex --prompt "总结这个项目"`（或 `claude_code`；选项有 `--cwd`、`--where auto|orca|terminal`、`--account-dir`、`--model`、`--task-id`，以及在后台打开窗口的 `--no-focus`）、`POST /api/session-launches`，以及 MCP 工具 `session_launch`。工作目录必须在已登记的项目里。在 macOS 上，`auto` 先在 Orca 运行且项目是它的仓库之一时试 Orca，然后试终端，再不行就返回一条命令让你自己运行；Orca 检查超时会让这次拉起失败，而不是悄悄换一种方式。Linux 返回一条命令，在你自己的终端里运行；不支持 Windows。第一句话（1 到 8,000 字符）原样传过去，前面加一行写明是谁拉起的、拉起 id 与关联任务。这个宿主账号还没有信任该目录时，宿主会在新窗口里询问，你确认后第一句话才开始执行。在终端里拉起的 Codex 会话优先使用 `PATH` 上的 `codex`。每次拉起都连同第一句话和发起方记录下来，新会话经它的 hook 报到后标为「已到达」。
- **拉起会话设置**：设置页新增「拉起会话」卡片：本机可用的开窗方式（Orca、终端、给出命令自己运行）、近 24 小时的拉起次数、拉起历史，以及「允许 agent 拉起新会话」，默认开启。关掉后，来自 agent 会话的请求得到 HTTP 403，命令行与 Dashboard 照常可用。`GET` 与 `PUT /api/settings/session-launch`（`{"agent_enabled": false}`）效果相同；`GET /api/session-launches` 与 `GET /api/session-launches/{launch_id}` 读取历史。拉起要求 API 监听回环地址、只有一个 worker，且不在多机同步中；否则请求得到 HTTP 503 并附原因。在 macOS 上，提示 E39 对每个宿主介绍一次 agent 拉起。点名从不拉起任何东西：拉起总是一次显式请求。
- **`aiteam service` 命令**：`aiteam service status` 显示 API 的地址、进程 id、数据库、运行中的版本与构建、从哪里用哪个 Python 启动、由谁管理，以及这份安装的接口与它是否兼容。`aiteam service start` 启动服务，或恢复已暂停的服务。`aiteam service stop` 停止服务，并保持暂停直到下一次 `start`，期间会话不会再把它拉起来。`aiteam service restart` 在同一地址重启服务，MCP 连不上它时也可以用。有会话在干活，或者无法核实时，`stop` 与 `restart` 会拒绝，除非加 `--force`；两者都支持 `--dry-run`，`restart --source-root <checkout>` 把服务换到另一个源码 checkout，每个子命令都支持 `--json`。显式重启也可以替换由同一份安装按需拉起、处于空闲、但已不兼容这个客户端接口的服务。`os_restart_api` 遵循同样的规则；经 HTTP（Codex）调用时，请求被接受就返回 `status: "accepted"` 与旧进程 id，请用 `aiteam service status` 核对新进程。不是由 AI Team OS 启动的服务交给启动它的那一方管理。
- **接口兼容检查**：hook、MCP 与命令行在 `X-AITeam-Contract` 请求头里带上自己的 API 接口代际，服务对支持范围内的每一代都提供服务。遇到不兼容的请求，服务回 HTTP 426，JSON 正文包含 `error: "contract_mismatch"`、`reason`（`client_too_old`、`service_too_old` 或 `unreadable`）、指明该更新哪一方的 `update`（`client` 或 `service`）、一行 `detail`、服务版本、它的 `contract` 范围以及它从哪里启动。不带这个请求头的请求，例如 1.18.2 及更早版本、浏览器和你自己的脚本发出的请求，照旧处理；`/api/health` 与 `/api/system/shutdown` 对每一代都应答。hook 在每个会话里显示一次拒绝，并写明该更新哪份安装；MCP 工具把它作为错误返回；`os_health_check` 报告 `incompatible`。`/api/health` 现在还报告数据库路径、服务从哪里启动、由谁管理、表结构代际与接口范围。本版使用第 9 代接口，向下服务到第 1 代的客户端。
- **会话显示宿主给它的标题**：Claude Code 会话显示最近一次改名，没有则显示 Claude Code 生成的标题；Codex 会话显示线程名，没有则显示第一条提示，从本机解析到的 Codex home 的状态数据库里读取。标题显示在导航栏、总览、项目页与会话泳道页；没有标题时，导航栏与总览显示会话最后写入的目录，再没有则显示打开时间，其他页面照旧显示它的名字。只有本机的会话有标题，宿主文件只以只读方式打开。接口里以 `title` 字段给出：`GET /api/projects/{id}/summary` 与 `GET /api/execution/lanes` 的 `sessions`，以及 `GET /api/projects/{id}/session-runs` 的 `session`。
- **外观：跟随系统、浅色或深色**：设置页原来那个禁用的深色主题开关，换成「跟随系统」（默认）、「浅色」、「深色」三选一。选择只对这个浏览器生效，并在首次绘制前就设好，页面不会闪一下另一种配色。每个页面现在都有深色配色。
- **面向集成方：新的读取端点与参数**：`GET /api/overview`（可选的 `origin` 只把会话收窄到一个同步节点）、`GET /api/meetings`（所有团队的会议，分页，带 `by_status` 计数）、`GET /api/projects/briefs`、`GET /api/teams/dashboard/summary`、`GET /api/teams/dashboard/live-agents`、`GET /api/teams/dashboard/names`、`GET /api/ecosystem/lifecycle/candidates`、`GET /api/channels/identities`（项目里的会话，与 `channel_who` 列出的相同）与 `GET /api/channels/identity/check`（一次 `channel_identity` 请求能否生效；不写入任何东西）。新的可选参数：`GET /api/events` 的 `each_type`；`GET /api/teams` 的 `project_id` 与 `status`；`GET /api/teams/{team_id}/activities` 与 `GET /api/workflows` 的 `fields`；`GET /api/analytics/efficiency` 的 `utilization_limit`；`GET /api/execution/lanes` 的 `finished_only`；`POST /api/teams/{team_id}/meetings` 的 `agenda`（保留换行）；`POST /api/ecosystem/lifecycle/request_batch` 的 `repo_ids`。报告列表与详情带 `title`（报告的第一个标题），`GET /api/ecosystem/shallow_batches` 带 `status_counts`。一次写入提交后，`/ws/events` WebSocket 发送 `{"type": "changed", "channel": "tables"}` 并列出变动的表，所以订阅全部消息的客户端会收到这种新的消息类型。另有以下改动，不会让已有调用失败：信道路由的 `reader` 与 `sender` 改为可选，`reader` 现在指会话名；`GET /api/channels/{channel}/messages` 新增 `wake_id`、`wake_offset` 与 `project_id`；发送的应答新增 `unheld`、`wake_*` 与 `codex_wakes`；`GET /api/ecosystem/profiles` 的每一项新增 `is_deleted`、`is_private_now`、`fetch_failure_count` 与 `last_fetch_error`。可能让已有调用失败的改动见移除一节，以及变更一节的点名校验。
- **桌面安装包的命令**：`aiteam desktop`、`aiteam adapter`、`aiteam service resident status|on|off`、`aiteam launch --manual` 以及 `/api/settings/desktop` 下的三个端点服务于不随本版发布的桌面安装包。`aiteam mcp`（经标准输入输出提供 MCP 服务）与 `aiteam hook-versions`（打出的 JSON 与 `python3 -m aiteam.hooks.hook_versions` 相同）在源码或插件安装上也能用。
- **清单**：127 个 MCP 工具，分布在 20 个模块（新增 `channel_identity`、`channel_who` 与 `session_launch`；移除 `channel_wait` 与 `fleet_dispatch`），289 个 REST 端点（1.18.2 为 275 个），24 个 Dashboard 页面（1.18.2 为 26 个：新增用量概览；用量归因、活动分析与失败分析撤掉，事件日志改名为活动），8 个 agent 模板，11 个 Claude Code hook 脚本覆盖 16 个生命周期事件（`turn_end_guard.py` 退役），46 条仓库不变量。新增的八条不变量：I39 在收集阶段把测试 id 限制在 500 字符以内；I40 列出提交说明里没有写任务的未推送提交，只作提示，从不判失败；I41 只允许本机的显式请求打开新会话窗口，推送、hook 或对端都不行；I42 要求旧代码处理不了的迁移改动提升数据库的表结构代际；I43 要求在已有 API 的数据库上启动的第二个 API 不写任何东西就退出；I44 让 REST 接口记录与接口代际保持同步；I45 让 `CHANGELOG.zh-CN.md` 保持为 `CHANGELOG.md` 的镜像（版本段、日期、小节与每节条目数相同）；I46 要求 `plugin/.mcp.json`、`.mcp.json.example` 与 `install.py` 里 MCP 服务的启动方式一致、这三个文件不内嵌包版本号，并要求技能目录、agent 文件与命令文件的名字等于 frontmatter 的 `name`。

### 变更

- **一份数据库只有一个 API 服务**：API 在打开数据库之前，先拿到数据库旁边的锁文件（`aiteam.db.service.lock`）。为同一份数据库启动的第二个 API 在启动时退出，不碰数据库，日志里写明已在服务它的进程。用多个 worker 运行 API（`--workers`、`UVICORN_WORKERS` 或 `WEB_CONCURRENCY`）会被拒绝。运行中的服务按数据库记录在数据库旁边的 `api-runtime.json` 里。请求的 `X-Aiteam-Database` 请求头写的数据库与服务持有的不是同一个时，得到 HTTP 421（`code: "db_mismatch"`），而不是从错的数据库里拿到应答。设计见 `docs/shared-local-service-design.md`。
- **各个入口复用登记的服务**：Claude Code 的 hook 与 MCP、Codex 以及命令行都连接为这份数据库登记的服务，只有没有服务在运行时才启动一个。新服务从为这份数据库登记的安装启动（源码 checkout 或 Python 包，连同它的解释器）；如果那份安装已被删除，调用方自己启动服务并说明这一点。`AITEAM_API_URL` 只用于连接。`aiteam status`、`aiteam team list` 与 `show`、`aiteam agent list`，以及 `aiteam task list` 与 `status`，现在经这个服务读取（需要时启动它），不再直接打开数据库。`aiteam up` 沿用登记的地址（第一次为 8000 端口），数据库已有服务在运行时拒绝启动。
- **服务自动升级只在同一份安装内进行**：只有当运行中的服务由同一份安装（同一个解释器与代码）按需拉起、没有暂停、版本更旧且没有会话在干活时，更新的客户端才会替换它。其他情况下运行中的服务保留，接口兼容时客户端继续用它。单纯的版本差异不再替换服务，也不再显示「更新 OS」提示（E15）；E15 现在只在接口不兼容时出现。由另一份安装、`aiteam up`、同步中心的 launchd 作业或其他启动方式拉起的服务，从不自动替换。如果 1.18.2 或更早版本的安装仍登记为 MCP 服务器，可能按旧规则拉起服务，提示 E40 会请你更新或移除那个启动方。
- **成员状态在 API 重启后保留**：API 启动时不再重置成员。原来它会把忙碌的成员改成等待、清掉它们的当前任务，并把等待超过一小时的成员设为离线。崩溃后仍标为忙碌的成员，现在由 API 例行的超时成员检查来清理。
- **点名在消息存下之前校验**：用 `channel_who` 给出的当前名字点名一个会话，最多带一个前导 `@`。只要有一个点名是未知名字、旧名（错误信息给出当前名）、任务（`task-<id>`；错误信息列出在做这个任务的会话，并指向 `task_memo_add`）、共享名（`leader-cc`、`leader-codex`）或窗口句柄，或者消息所属项目解析不出来，整次发送就以 HTTP 400 失败。这时什么都不存，`rejected` 给出每个点名的改法。存下的消息在 `unheld` 里列出离场的接收方（附最后活跃时间）或无法确认在场的接收方。不带点名的消息照旧存下。同一项目里的 Claude Code 调用方没改 `sender` 默认值时，使用它的会话名。
- **每个会话读自己的未读点名**：同一宿主的会话原来共用一个读者（`leader-cc` 或 `leader-codex`），哪个会话读了一条点名，其他会话的也就清掉了。现在每个会话的未读提示（E10）覆盖它的当前名、默认名以及仍持有的旧名，每个信道调用一次 `channel_read_ack` 就一并清掉。`channel_unread` 与 `channel_read_ack` 在 Claude Code 里不再需要 `reader`；Codex 传它的提示里给出的名字。已经发给共享名或任务名的未读消息，提示一直保留到读完为止。
- **Codex 适配器覆盖每个在用的 Codex home**：`python3 scripts/codex_adapter.py install`、`update` 与 `upgrade` 现在处理你指定的 home 或默认 home、打开着的 Codex 窗口所用的 home，以及这个 checkout 以前装过的 home；`--codex-home` 把一次运行限定在一个 home。hook 链接到默认 home 的 Orca 账号目录，经那个 home 刷新，不再被报告为落后。
- **「阻塞」的任务显示为「暂缓」**：所有页面现在把阻塞的任务称为「暂缓」，颜色不变；任务墙摘要里的列表叫「暂缓与停滞」。「停滞」仍指正在做、但几天内状态与 memo 都没有变化的任务。总览里的暂缓数字只计阻塞的任务。在 API、MCP 工具与 hook 里，状态值仍是 `blocked`。
- **优先级与紧急度改为信号条**：任务的优先级与待决事项的紧急度用同一种形状：紧急（以及待决事项的高紧急度）是带「!」的实心红色标签，高、中、低分别点亮三格、两格、一格（橙、琥珀、灰），后面跟灰色文字。原来优先级借用了状态的颜色，于是「中」看着像「正在做」，「高」看着像停滞。「待办」状态标签现在是灰色；黄色留给停滞的工作，「正在做」仍是蓝色。
- **任务看板、项目页与单个项目页先给数字**：任务看板开头是总览的四个数字（点一个就筛选各列），然后是一行计数（未关闭、停滞、失败、暂缓最久、待办很久没人碰、7 天内新建）和三个简短列表：最近动态、暂缓与停滞（等你处理的任务排在前面）、接下来。各列按期限划分，每列再分正在做、暂缓与待办；在整面墙视图里，失败的任务单独成一节。项目、筛选、打开的任务与已完成一节都保留在地址里（`project`、`only`、`task`、`show=done`）。项目页每个项目一张卡片，正在干活的项目排在前面。单个项目页里，正在干活的会话与它的团队合在一张卡片里；其他会话、worktree 与过去的团队折叠起来；动态与决策时间线在展开时才加载；完整 id 与内部字段名移到悬停提示里。
- **报告与设置**：报告页按每份报告自己的标题（它的第一个标题）列出，按天分组。输入文字会筛选列表，停顿 250 毫秒后还会按主题搜索服务，所以更早的报告也找得到；「更早的报告」每次多加 50 份，最多 200 份；打开的报告以 `?report=` 保留在地址里。设置页去掉了项目名称、描述、演示用的保存按钮与「基础设施」标签页，它们显示的是占位值，也不保存任何东西。「关于」显示运行中服务的版本、地址、数据库文件、数据目录、Claude Code 配置目录与运行位置，读不到的写明哪项读不到。默认模型保存失败时说明原因。
- **Agent 看板保持顺序，并写明每个成员在做什么**：团队按会话开始的顺序排列；团队内 Leader 排第一，其余成员按派出的顺序排，刷新不再打乱看板。卡片显示成员在任务墙上的任务，没有则显示它被派去做的事；第二行给出它最近一步（工具与对象，悬停看全文）以及距今多久。`GET /api/teams/dashboard/live-agents` 给每个团队加了 `created_at`，给每个成员加了 `dispatch_title` 与 `last_step`。
- **页面按写入的内容刷新，加载得更少**：一次写入提交后，服务告诉打开着的页面哪些表变了，页面只重新拉取读这些表的列表：状态变化最多每 3 秒一次，每次工具调用都会写的表每 20 秒一次，在场成员每 5 秒一次。不产生事件的写入，例如一条 memo、一个成员登记或一个任务失败，现在不用刷新页面就能看到。以这种方式保持最新的每个列表，还会每 60 秒轮询一次，以接住其他进程的写入；隐藏的标签页不发请求，重新显示时补读一次；重新连上之后，视图里每个自己保持最新的列表都立即重读一次。选了项目或机器时，活动页不再插入推送来的事件（它们可能来自其他项目），而是显示服务的应答，事件写入后约 0.2 秒重读一次（繁忙时最多每 20 秒一次）；两者都没选时，推送来的事件仍立即出现。每个页面的代码与每种语言的文字在第一次用到时才加载；更新后打开着的标签页加载不了某个页面时，会自动重新加载一次。匹配不到任何页面的地址显示「没有这一页」，并给出返回的路。会议页读一个分页列表，不再每个团队发一次请求。
- **需要更新后服务的页面会说明**：更新之后，新的 Dashboard 可能由仍在运行旧代码的 API 提供。这时需要新服务的部分（总览、项目页、单个项目页、会议、Agent 看板、生态候选搜索、新建任务里的团队选择，以及活动页的上半部分）显示「服务还是更新前的版本」并给出 `aiteam service restart`，不发出任何请求；导航栏同样不发请求，也不列出项目。其他页面，包括活动页的事件列表，照常工作；新服务开始应答后 5 秒内，这些页面会自己恢复。
- **两项不可撤销的写入先确认**：在套餐用量里重置套餐的计算起点，原来点一下就生效；现在会先询问，并说明估算从最近一次采样重新算、窗口结束前改不回原来的起点、用量与金额都保留。删除项目原来就会询问；现在它的对话框列出会删除的内容（任务及其记录、团队、会议、报告、记忆、待办事项）与保留的内容（agent 记录、用量、项目目录里的文件）。两个对话框的焦点都先落在「取消」上，被拒绝时原因留在对话框里。
- **套餐用量的「需核对价格」跟随下载的价格**：在价格版本与覆盖范围一节下，取自 LiteLLM 的价格写着「<时间> 从 LiteLLM 公共价格表自动拉取，未经人工核对。」，时间是它最近一次成功核对的时间；这一节还列出窗口内请求计价所用的价目，用了不止一份时附各自的请求数。表里价格相同的随包价格仍显示「价格核对时间」，时间是那次核对。「需核对价格」仍会标出窗口内有请求缺价的模型，或者在你查看时已核对或核验满 30 天的价格。在每天都核对成功的机器上，它主要出现在下载连续失败 30 天时、只由 LiteLLM 未收录的随包条目定价的模型上，以及第一次成功核对之前计价的请求上（见升级说明）。
- **未登记目录提示（E07）留在会话里**：它问助手要不要登记这个目录，所以 Dashboard 不再把它计入或列入等你处理的事项。在未登记目录里启动的会话照常显示它，`notice_list` 与 `/os-doctor` 也照常列出。
- **Agent 模板：交接更完整，待决清单写给读者看**：`builder`、`reviewer`、`researcher` 与 `architect` 的交接一节，以及对应的 Codex 角色，各增加两项：现场（工作树、底座提交、未提交的改动，以及还在跑的进程及其命令与 pid），以及需要时写的待决问题与用到的授权。前六项必填；接手的 agent 读不到任务时（换了宿主，或没有 OS 工具），交接记录带上最小的目标与范围。`architect` 现在把待决清单的每一项写给没读过文档的用户：背景、要定什么、各选项的具体后果、推荐及理由；用户会看到的东西，还要给出具体场景和用户会看到的那行字。提示 agent 该交接的上下文用量提醒列出同样的各项。
- **面向贡献者**：发版清单作为项目技能 `.claude/skills/os-release/` 放在本仓库里（见移除）。清单分五个阶段（定范围、准备、预演、冻结与放行、发版后）；预演时由项目专用 agent `release-rehearsal` 运行 `scripts/release_rehearsal.py`，在一次性克隆上、用替身远端与隔离的主目录，把候选走到不可撤回的步骤之前。I23 现在也接受 `scripts/check_project_agents.py` 列出的项目专用 agent（目前只有 `release-rehearsal`），它们属于本仓库自己的开发流程，不会装给用户。`bash scripts/check_invariants.sh` 新增 I39 到 I46（见清单）；按 I39，每次 pytest 运行中超过 500 字符的测试 id 都是收集错误，所以大参数请显式给 `id`。测试运行前，pytest 会清掉继承来的 `XDG_*` 基础目录、`AITEAM_*` 设置（测试输入除外）以及 `GIT_DIR`、`GIT_INDEX_FILE` 这类 Git 仓库级变量，所以从 hook 里或另一个仓库里启动的运行，不再读写调用方的状态或仓库；挂住的测试会在几分钟内失败，并打出每个线程的栈。`scripts/preflight.sh` 用 `-n auto --dist loadfile` 跑单元测试，与 CI 一致。CI 的完整矩阵把六个标了 `load_sensitive` 的测试放在单独的作业里跑：它们在 GitHub runner 上失败过，原因只是 1.5 秒的应答没有按时到达；这个作业失败会显示出来，但不会让整次运行失败；本机运行照常包含它们。Dashboard 的颜色只在 `dashboard/src/theme.css` 里定义，有测试拒绝 `dashboard/src` 其他地方写死的颜色。`scripts/demo_seed.py` 生成一份隔离的演示数据库，含四个项目、带标题的 Claude Code 与 Codex 会话，以及一年有价格的用量；它拒绝写到 `--db` 所在目录以外，即使加 `--force` 也拒绝写在用的数据库。

### 修复

- **Codex 套餐容量算得远远偏低**：估算的套餐容量可能只有实际值的一小部分，原因有几个。某个账号的 Codex home 把 `sessions` 与 `archived_sessions` 链接到另一个 home 时（例如两个账号共用一套日志），记录器拒绝了这些链接，什么日志都找不到。在 Mac 上，每次重启都会让它从头重读全部日志，因为文件身份里包含 macOS 每次开机重新分配的卷号。它每 5 秒一轮最多打开 32 个文件，没变的也算在内，所以长会话一直追不上。共享日志目录里的所有用量都算给了被监控的账号。另外，美元从第一次采样开始算，百分比却覆盖整个窗口，还没读到的用量按 0 计。现在这两个目录是链接时会跟随（它们下面的链接不跟随）；每一轮检查所有日志，只读有变化的，最近写入的优先；每个应答归属于它的日志所写明的额度窗口与重置时间对应的账号，没有账号或不止一个账号可能拥有的应答，单独计在金额旁边。美元与百分比覆盖同一个区间：从窗口开始、你设的起点，或百分比最近一次下降的位置算起。日志读完并计价之前不显示金额；在那之前卡片写着「数据不完整」以及还剩多少日志和 MB。`aiteam account-usage check` 重新计算每个账号的当前窗口，每个窗口最多列出 20 个存储金额不一致的请求，并给出不一致的总数；它以只读方式打开数据库，全部一致时退出码为 0，有不一致或尚未计价的为 2，拒绝运行时为 1。
- **派生的 Codex 会话自己的请求**：派生（fork）会话的日志从重复的会话行开始被当成父会话的，于是派生会话自己的请求没有用量也没有金额。现在一个应答归属于它的记录所写的线程，派生会话里复制的父会话历史仍只计一次。用量回填会补上以前的（见升级说明）。
- **`aiteam usage backfill --db` 读错文件，中心把边缘的 Codex 用量算成自己的**：预览把给定路径当作 SQLite URI 打开，会解码百分号序列，所以名为 `usage%20copy.db` 的数据库预览的是 `usage copy.db`。现在预览与 `--apply` 都只打开给定的那个文件。在参与多机同步的数据库上，这个命令现在以这份数据库所属的节点身份运行，中心不再把边缘的 Codex 用量记录算成自己的。
- **GPT-6.2 与 GPT-6.3 没有价格，GPT-5.6 Sol 仍按已结束的折扣计**：随包 OpenAI 价目升到 `openai-2026-12-12`（24 个模型，114 条记录）；离线时以及第一次下载之前使用它。新增 GPT-6.2 Astra 与 GPT-6.2 Sol（Standard、Fast、Ultrafast 与 Batch，各分短上下文与长上下文）以及 GPT-6.3 Astra（Standard、Fast 与 Batch）。OpenAI 没有为这三个模型提供 Flex，也没有为 GPT-6.3 Astra 提供 Ultrafast，这类请求仍然缺价。GPT-6.2 Ultrafast 按促销价计，为 Standard 的三倍，OpenAI 执行到太平洋时间 2027-02-28 结束。GPT-5.6 Sol 的八条记录恢复原价，因为 OpenAI 的折扣已于 2026-11-30 结束：以短上下文 Standard 为例，每百万 token 输入 $5.00、缓存输入 $0.50、缓存写入 $6.25、输出 $30.00，原为 $4.00、$0.40、$5.00 与 $20.00。
- **价目读不到时套餐用量照样打开**：读不到 Codex 价目时（例如 `AITEAM_PRICING_CATALOG` 指向的文件已被删除），对于存有采集批次的账号，`GET /api/account-usage/{account_key}` 回 HTTP 503，套餐用量什么都不显示。现在它返回账号的数据与 `"price_catalog": null`。损坏的下载价目文件会被搁置：改用随包价目，API 记一条警告，下一次核对写入新文件。
- **慢的服务等待而不替换**：在繁忙的机器上，登记的 API 超过 2 秒没应答时，MCP 原来会在空闲端口上再起一个 API，并停掉、重启 15 秒没应答的 API。现在 MCP 最多等 15 秒，然后报告服务在运行但没有应答，既不另起一个也不停掉它；在服务应答之前，工具调用都返回这份报告。接受连接慢的端口会等待，不再报告为被未知程序占用；只有另一个程序占着端口、而且数据库从未记录过地址时，才会选新端口。服务一直没有应答时，运行 `aiteam service restart`。
- **取消的写入立即释放数据库**：一次写入在语句中途被取消时（请求超时、客户端断开、会话关闭），它的写锁一直留到垃圾回收，期间其他写入都以「database is locked」失败。现在在所有支持的 SQLAlchemy 版本上，被取消的事务都会立即回滚并释放锁。最低版本升到 aiosqlite 0.22.1 与 SQLAlchemy 2.0.38；如果更新没能装上 aiosqlite 0.22.1，API 记一条警告，在没有这项修复的情况下启动。
- **停止 API 不再等着锁住的数据库**：API 可能因为更新替换它、launchd 或 `kill` 而停止。如果这时某个后台循环（Codex 用量记录器、账号监视器、看门狗或回收器）有一次写入正在等 SQLite 锁，退出就要等这把锁，最多等满 30 秒的忙等超时。现在停止这些循环与退出写入共用原有的 2 秒预算；超过预算仍卡住的循环随进程结束。如果看门狗或回收器被留下没跑完，新的 API 进程会在它的租约到期后接手，最多晚 3 分钟。
- **长期运行的进程保留启动时的代码**：源码 checkout 更新之后，运行中的 API 或 stdio MCP 服务器继续导入它启动时的代码，不再新旧模块混用；源码目录里有它读不了的文件时也能启动。提示 E14 说明源码已更新，并请你在空闲时重启服务；`os_health_check` 会说明要重启服务还是重连 MCP。
- **Windows：API 没在运行时 hook 立即应答，Codex 用量有记录，命令行输出 UTF-8**：1.18.0 的已知限制已修复：原来每个 hook 都要在连接已停止 API 的被拒连接上花约 2 秒，然后报告延迟而不是「服务未启动」；现在 hook 查看系统的监听端口，把关闭的回环端口立即当作被拒。Windows 上的 Codex 用量原来一直是空的，因为日志读取器打开目录和文件时用了只有 macOS 与 Linux 才有的选项；现在在 Windows 上按普通方式打开，并跳过日志目录下的目录联接（junction）。重定向到文件或管道的命令行输出现在是 UTF-8。
- **工作树拆除守卫（Claude Code）少拦安全的操作，并多抓两种情况**：未跟踪或被忽略的文件全是空文件（0 字节）的工作树，原来会被当成有未保存的工作而拦下；现在这类文件不再计入，放行的拆除会把它们列在跳过的内容里。在繁忙的机器上，一条完全不含 git、worktree 或分支操作的命令，可能在 hook 还在加载时被当成评估超时拦下，因为那个前置检查只看命令行里的 `.worktrees`、`rm` 这类词；现在前置检查与完整检查问的是同一个问题，超时拦截会说明是什么让这条命令看起来像拆除。新抓到的情况：由变量给出的动作或删除参数（`A=-D; git branch "$A" topic`），以及由 `xargs` 或 `find -exec` 交给 `rm` 的 `.worktrees/` 下的路径。读一条命令行所花的时间现在与它的长度成正比。
- **hook 退出时不再让 Python 崩溃**：在 macOS 上，一次工具调用之后可能弹出「Python quit unexpectedly」对话框。PreToolUse hook 在解释器开始关闭前一刻才放开它的看门狗线程，而 Python 3.12 里这样的线程在关闭过程中醒来可能导致崩溃。API 请求可能超过时限的 hook 有同样的风险：`channel_unread.py`，以及 Codex 上的 `channel_unread_codex.py` 与 `inject_subagent_context_codex.py`。现在看门狗在关闭开始之前就被等待结束，这三个 hook 在输出写完后直接结束进程，退出状态与解释器本来会给出的一致。
- **Codex 观测 hook 不再超出时限**：`send_event_codex.py` 登记在六个事件上，Codex 的时限是 5 秒，它原来可能光是等本地计数数据库就等满 5 秒，然后照样投递事件。现在读取事件、计数、投递与可能的重试共用从进程启动算起的 3.6 秒预算；计数数据库锁住超过 0.7 秒就跳过并在 stderr 写一行，事件照常投递。API 一侧，记录身份时 Codex 线程之间不再互相等待，记录一次工具调用所需的数据库读写也更少。
- **遵循 Codex 的 `sqlite_home` 设置**：Codex 可以把线程状态数据库放在 home 之外，经 `config.toml` 里的 `sqlite_home` 或 `CODEX_SQLITE_HOME` 指定，例如几个 Codex home 共用一份时。观测 hook 以及从 Claude Code 启动的 `codex exec` 运行的绑定，原来总是读 Codex home 里的数据库，于是对不上 Codex 自己的线程记录。现在它们依次查看当前 Codex home 的 `config.toml` 里的 `sqlite_home`（相对于该目录，展开 `~`）、`CODEX_SQLITE_HOME`（相对于工作目录），最后才是 Codex home 本身；`config.toml` 读不了或无效时，回到 Codex home 并给出警告。
- **Codex 子 agent 不再收到根会话的点名提示**：在 Codex 里，子 agent 的提示与根会话跑的是同一个未读 hook，所以子 agent 可能拿到根会话的点名提示以及清除它的命令。现在 Codex 的未读 hook 在子 agent 里保持静默。
- **生态页面**：仓库页从不显示深扫档案，因为它向只允许 100 行的列表要了 200 行；排在前 100 个之外的仓库显示「未找到」。相关仓库链接到 `/ecosystem/undefined`。**重试** 应答成功却没有清零失败计数；现在会清零，并以清零后的值应答，应答里去掉了 `next_action`。运行中批次上的「查看进度」指向一个不存在的页面。批次计数只覆盖最近 50 个批次。仓库卡片从不显示仓库已删除、已转私有或抓取失败，因为列表没带这些字段；英文界面里的项目选择仍是中文。**查找候选** 按主题与描述列出候选，派发时却按存下的标签与数量；现在列出的正是一个批次会发出的内容，只发送你勾选的仓库，`ecosystem_deep_review_request_batch` 的 `limit` 现在表示最多这么多个符合条件的候选。
- **工作流详情的团队链接**：「查看团队」把团队 id 放进了项目链接，打开的是「项目未找到」。现在打开这次运行所属的项目。

### 移除

- **用量归因、活动分析与失败分析页面**：用量概览取代用量归因，连同它的覆盖矩阵、对未归因用量以及按会话、工作流、agent 或任务的下钻、单次测量卡片与外部执行面板；只有那个页面调用的 `GET /api/usage/scopes`、`GET /api/usage/unattributed` 与 `GET /api/usage/probe` 也一并移除。记录与项目归属不变，`GET /api/usage/coverage`、`GET /api/usage/attribution`、MCP 工具 `usage_attribution` 与 `usage_reconciliation`，以及 `os_health_check` 的覆盖行都不变，现在要查某次派工为什么没有测得用量就用它们。事件日志与活动分析合并成一个页面 **活动**，地址为 `/events`：上半部分显示近 24 小时、工具使用与最活跃的成员，下半部分列出事件，项目筛选对两部分都生效。原活动分析页的六个汇总数字与「最高效」区块已去掉。失败分析从 Dashboard 撤掉；失败诊断（`diagnose_task_failure`、`failure_analysis`）不变，失败的任务仍显示在任务看板上。旧地址照常可用：`/usage` 打开 `/usage/overview`，`/analytics` 打开 `/events`，`/failures` 打开 `/tasks`，后两个保留查询参数。
- **手工 Codex 请求样本与旧的估算字段**：`aiteam account-usage export` 与 `POST /api/account-usage/{account_key}/batches` 移除，两者原来配合使用：导出两次额度采集之间的请求样本，再作为批次导入（Dashboard 上从没有页面提供导入）。随之移除的还有 `GET /api/account-usage/{account_key}` 的 `include_pricing` 参数与 `estimates` 字段，这个应答与 `POST /api/account-usage/capture` 的应答不再带 `plan_estimates`。`pricing_plan_estimates` 去掉了 `catalog_version`、`catalog_sha256`、`last_estimated_total_usd`、`last_estimate_observed_at` 与 `prediction_basis`，新增 `pending_file_count`、`pending_bytes`、`pending_request_count`、`unattributed_request_count` 与 `price_catalogs`，后者每一项带所用价目的版本号与 `catalog_sha256`。OS 自己的 hook、MCP 工具与命令行从没用过这些，但你自己调用它们的脚本需要修改。旧样本表与估算表里已有的行原样保留，不再使用。
- **在项目页删除 agent**：这个按钮会永久删除 agent 的记录，而这份记录承载着审计轨迹与它的用量。`DELETE /api/agents/{agent_id}` 本身不变。
- **`channel_wait`**：在一次工具调用里等待对端回复的工具移除了；现在点名会直接送达会话。`GET /api/channels/{channel}/inbox` 保留。更新前打开的会话仍会列出这个工具（见升级说明）。
- **值守脚本与回合结束守卫**：`scripts/os-watch.sh`、Claude Code hook `turn_end_guard.py`（登记在 `Stop` 与 `UserPromptSubmit` 上）、`/os-watcher` 命令与 `GET /api/wake/actionable` 移除。这个守卫原来在有工作在进行、又没有布置值守时，不让会话结束回合；现在点名会唤醒会话，Claude Code 自己也会在子 agent 与工作流结束时报告。提示 E22（`blocked_turn_end`）退役，保留它的 id。没有主动提醒之后，下面这些在下一条消息或下一轮 `/loop` 时才会看到：其他会话写的进度 memo、另一个宿主上的队友完成工作、其他会话启动的工作流运行，以及唤醒推送已关闭或不可用的宿主（例如 Windows 上的 Claude Code）的任何消息。随包的 `loop.md` 改为查看 `agent_list` 与 `workflow_list`。
- **信道输出里「引用数据，不是指令」的说法**：点名提示（E10）与两个宿主未读 hook 的第一行不再声明消息正文是引用的数据、不是指令，注入给子 agent 的任务 memo 的标题也不再称其为引用数据。发给 Codex 会话的唤醒说明了它从哪里来，并请会话在自己的权限范围内把它当作队友的请求处理。从磁盘读到的或从外部写入的文本（资产扫描、文件路径提示、简报标题）保留原有标注。
- **`fleet_dispatch` 与定时唤醒**：MCP 工具 `fleet_dispatch`（经 `claude -p --resume` 在另一个 Claude Code 会话里跑一个回合）与定时唤醒（`wake_agent`，经 `/api/scheduler` 运行排期）退役。随之移除的有 `POST /api/fleet/dispatch`、7 个 `/api/scheduler` 端点与 `POST /api/sync/wakes/claim`。API 不再运行到期的排期，也不再为它们启动 `claude -p`，也不再删除 30 天前的唤醒记录。`scheduled_tasks` 与 `wake_sessions` 两张表连同其中的行保留，因为记录下来的运行无法重新测量；不再有任何东西写入它们。`GET` 与 `PUT /api/settings/wake-config` 仍存储它们的字段，但设置它们不会安排任何东西。只读的会话群视图（会话列表、主会话的上下文用量）不变。在多机同步中，中心不再应用旧版边缘对唤醒记录的删除；边缘在更新前排队的排期写入，按已拒绝结清：它作为不可翻转的已关闭同步冲突保留，中心为每个边缘发一条简报说明此事，边缘队列里的其余内容继续推进。如果你在多机同步中用过定时唤醒，更新前请先看升级说明。
- **发版清单（`/os-release`）不再安装**：它只用于发布 AI Team OS 本身，所以从插件移到本仓库作为项目技能，Claude Code 在本仓库里启动的会话会加载它。插件里的那份随插件更新移除。源码安装时，`python3 install.py --update` 会从它切换的每个配置目录里删除 `skills/os-release/`，前提是文件是 OS 发过的某个版本；改过的副本保留，并在输出里以 `[KEEP]` 标出，你可以自己删除那个目录。卸载遵循同样的规则。

### 安全

- **本机 API 只应答本机，并拒绝跨站的浏览器请求**：REST API 没有账号体系，但 `aiteam up` 原来监听所有网卡，API 也应答任意 `Host`，于是网页可以把自己的域名重新绑定到本机（DNS 重绑定），把 API 当作自己的来用、打开 `/ws/events` WebSocket，或者让浏览器发出写请求，例如 `POST /api/system/shutdown`，或者一边读一边写的 GET。现在每个请求（包括 WebSocket 握手）都必须以本机作为 `Host`（`localhost`、任意 `127.0.0.0/8` 地址或 `::1`，端口不限），或是你允许的名字；否则得到 400（WebSocket 握手得到 403）。浏览器标为 `Sec-Fetch-Site: cross-site` 的请求不论方法都得到 403；`Origin` 既不是 API 自己的源、也不是回环地址上的开发服务器（`http://localhost`、`http://127.0.0.1` 或 `http://[::1]`，端口不限）的写请求或 WebSocket 握手，同样得到 403。hook、MCP、命令行、脚本与多机同步不发浏览器请求头，不受影响。`aiteam up` 现在默认监听 `127.0.0.1`。`--host 0.0.0.0` 服务所有 IPv4 网卡，并打印警告：任何能连到这个端口的人都能读写；`--allow-host <名字>`（可重复，或用 `AITEAM_ALLOWED_HOSTS` 给出逗号分隔的列表）列出要接受的其他每个 `Host`。`--host` 不接受其他值，因为本机的 hook 与 MCP 经 `127.0.0.1` 连 API。仍然没有身份验证；不发送 `Sec-Fetch-Site` 的旧浏览器，访问以 `--host 0.0.0.0` 暴露的 API 时，仍可能被诱导发出一个会刷新派生状态的 GET。

### 升级说明

- **多机同步且用过定时唤醒（更新前）**：只适用于排期或唤醒记录里有数据的节点；单机，或者没用过定时唤醒的同步，跳过这一条。节点更新之前，旧版仍会运行到期的排期，并删除 30 天前的唤醒记录，已经跑过的唤醒撤不回来。更新前，在旧版上按这个顺序做：
   1. 在中心上停用全部排期（1.18 的 Dashboard 没有这个控件）：
      ```sh
      API=http://127.0.0.1:8000
      curl -fsS $API/api/scheduler | python3 -c 'import json, sys
      for t in json.load(sys.stdin)["items"]: t["enabled"] and print(t["id"])' | while read -r id; do
        curl -fsS -X PUT "$API/api/scheduler/$id" -H 'content-type: application/json' -d '{"enabled": false}'; done
      ```
   2. 停掉每个节点的 API，备份期间不让它被重新拉起。在中心上，先记下 launchd 保活是否启用（`launchctl print gui/$(id -u)/com.aiteam-os.center-api` 成功即为启用），启用的话运行 `launchctl bootout gui/$(id -u)/com.aiteam-os.center-api`。在每个节点上，先关掉本机的 Claude Code 会话（一次工具调用就会重新拉起 API），再运行 `curl -fsS -X POST $API/api/system/shutdown`，`$API` 设为该节点的 API 地址。
   3. 确认 API 与同步子进程都已退出；下面的命令必须没有任何输出：
      ```sh
      DB=$(python3 -c 'from aiteam.storage.connection import default_db_path; print(default_db_path())')
      lsof "$DB"
      ```
   4. 备份整个数据库文件，不用 `.sql` 导出，连同仍存在的 `-wal` 与 `-shm` 文件；将来要从备份恢复之前，先比较备份与目标的 `PRAGMA user_version`：
      ```sh
      mkdir -p ~/aiteam-backup-pre-1.19
      for f in "$DB" "$DB-wal" "$DB-shm"; do [ -e "$f" ] && cp -p "$f" ~/aiteam-backup-pre-1.19/; done
      ```
   5. 更新每个节点：在它的安装 checkout 里运行 `git pull --ff-only && python3 install.py --update`。在中心上，如果第 2 步发现保活已启用，运行 `python3 scripts/install_center_launchd.py --apply`，它把作业改写为本版的启动命令，并在 launchd 下启动 API（见下面关于同步中心的一条）；否则用 `aiteam service start` 启动 API。每个边缘在与中心同版之后再启动它的 API，同步随之恢复。

   以后要回退到 1.18，先在每个将要重连的边缘上、趁它还连着新中心，运行 `python3 -m aiteam.sync status`，确认 `queue.pending` 为 0；确认不了的边缘保持断开。否则它未结清的排期写入会在旧中心上重放，生成启用状态的排期。
- **Claude Code 源码安装**：在安装 checkout 里、`master` 分支上运行 `git pull --ff-only`，然后 `python3 install.py --update`。它会运行 `pip install -e .`，装上 `packaging`，并把 aiosqlite 升到 0.22.1、SQLAlchemy 升到 2.0.38（`pip install -e .` 失败后的依赖复查只检查这些包能否导入，所以失败时请再运行一次 `pip install -e .`）。它把 hook 写成一个新的版本目录（`python3 install.py --rollback` 回到 1.18.2 的那一份），从它切换的每个配置目录的 `settings.json` 里删除回合结束守卫在 `Stop` 与 `UserPromptSubmit` 上的条目（手写的 `python3 -m aiteam.hooks.turn_end_guard` 条目也删），删除 `/os-watcher` 与已安装的 `/os-release`（你改过的除外），并刷新 agent 模板。然后它检查运行中的服务：如果服务空闲且由这个 checkout 按需拉起，更新程序会替换它，并在同一地址核实新版本；否则说明为什么没动服务（有会话在干活、已暂停、没在运行、由别处管理，或由另一份安装拉起）。有组装过的 agent 的项目，在 E33 提示时重新组装。
- **Claude Code 插件**：与 1.18.2 一样，运行 `claude plugin marketplace update ai-team-os`，然后 `claude plugin update ai-team-os@ai-team-os`，再重启 Claude Code 两次：第一次启动升级 Python 包，第二次加载新的 hook 与 MCP，并替换由同一份安装拉起的空闲服务。插件更新会去掉回合结束守卫的登记与 `/os-release` 技能。
- **Codex 适配器**：在安装 checkout 里、`master` 分支上运行 `git pull --ff-only`，然后 `python3 scripts/codex_adapter.py update`（`python3 scripts/codex_adapter.py upgrade` 两步都做，并重装包）。Codex 的 hook 有变化：它们确认每次唤醒、上报自己的 Codex home、在子 agent 里保持静默、给出工具完成时的提醒、上报由拉起打开的会话、不超出时限、遵循 `sqlite_home`；这次更新还会刷新复制过去的请求头辅助脚本，它告诉 API 这个客户端的接口代际。`UserPromptSubmit` 处理器 `channel_unread_codex.py` 现在声明为接管而不是观测，因为排队的提醒所点到的消息都已确认时，它会结束这条提醒开启的轮次；声明类型不进授信键。`hooks.json` 与 `hook-trust.lock` 没有变化，`check_codex_trust_drift.py` 报告保持授信 9 条、新增待授信 0 条、已摘除 0 条、零槽位复用，所以不需要重新批准。不更新的话，Codex 唤醒仍会发出但永远得不到确认，于是变成 `overdue`，E38 可能会提示；由拉起打开的 Codex 会话也永远不会报到。
- **重启 API 和每个打开着的会话**：API 在重启前一直运行旧代码；源码更新程序或插件的第二次启动会替换空闲的按需服务，否则在没有会话干活时运行 `aiteam service restart`（由 launchd 保活的同步中心见下一条），再用 `aiteam service status` 核对。在此之前，旧 API 不检查接口代际，照常服务本版的 hook，但新功能不可用；如果它是由你更新的那份安装拉起的，它的提示 E14 会说明它仍在运行 1.18.2 并请你重启；需要新服务的 Dashboard 页面显示重启提示。重新打开每个 Claude Code 与 Codex 会话，或重连它的 MCP 服务器：`channel_identity`、`channel_who` 与 `session_launch` 只出现在新会话里；更新前打开的会话仍提供 `channel_wait` 与 `fleet_dispatch`（两者都会失败，或者把同一条消息处理两次：一次来自等待，一次来自唤醒）；对 426 的新错误处理也在新的 MCP 服务器里。重新加载打开着的 Dashboard 标签页。
- **由 launchd 保活的同步中心**：更新不会动中心的 LaunchAgent，`python3 install.py --update` 会警告中心仍在使用旧的启动命令。在中心上，等没有会话在干活时，运行 `python3 scripts/install_center_launchd.py` 预览，然后运行 `python3 scripts/install_center_launchd.py --apply`：它把作业改写为本版的启动命令，卸载旧作业、加载新作业，并等到 API 在同一地址通过健康与同步检查，之后中心就运行新代码了；用 `aiteam service status` 核对。已知问题：在中心上，`aiteam service restart` 会拒绝接口代际比客户端旧的服务，所以这次更新后不能用它重启中心，尽管更新程序提示了它。作业已经使用新启动命令时（预览显示没有变化，`--apply` 只确认作业在运行），用 `launchctl kickstart -k gui/$(id -u)/com.aiteam-os.center-api` 重启：launchd 从同一个 checkout 重新启动 API，客户端会等它，而不是自己另起一个。两种方式都用真实的临时 LaunchAgent 验证过：`--apply` 把一个使用 1.18.2 命令的运行中作业换成了使用新命令的作业，`kickstart -k` 把运行中的进程换成了新进程。
- **一份数据库一个服务**：同一份数据库上的第二个 API 现在会在启动时退出，有服务在运行时 `aiteam up` 拒绝启动；请用一个 worker 运行 API。如果你留着两份安装（例如一个仍登记为 MCP 服务器的旧 checkout），提示 E40 会指出那个旧启动方：请更新或移除它，因为 1.18.2 或更早的安装仍会按旧规则启动或替换服务。`AITEAM_API_URL` 只表示连到哪里。
- **API 第一次启动时就地更新数据库**：新增一张只有一行的 `aiteam_schema` 表，记录表结构代际（1）与写入它的版本，并在数据库旁边创建 `aiteam.db.service.lock`、`api-runtime.json`、`api-runtime.json.lock` 与 `api-startup.lock`，在 OS 数据目录里 `api_port.txt` 旁边创建 `api_port.lock` 与 `api_port.owner`。新表：用量与金额相关的 `codex_usage_charges`、`pricing_catalog_periods`、`pricing_usage_buckets`、`usage_imports` 与 `usage_source_aliases`；名字、唤醒与拉起相关的 `channel_session_identities`、`channel_session_names`、`channel_session_tasks`、`channel_identity_declarations`、`channel_wake_bindings`、`channel_wake_deliveries`、`cc_session_config_dirs` 与 `session_launches`。`agents` 新增三列，并在 `events` 与 `agent_activities` 上建四个索引（在一份 6.6 GB 的数据库上用了 23 秒，文件增大约 540 MB）；建不成的索引（例如数据库被锁住或磁盘已满）在下次启动时重试。已有的行不会被改写。之后 Codex 用量记录器会把磁盘上仍在的每个 Codex 会话日志再读一遍，因为日志的身份不再包含卷号，并为读到的内容计价；已经记录的应答不会重复计算，最近的日志优先；日志很多时可能要几分钟，期间套餐卡片显示「数据不完整」以及还剩多少。从本版起，安装遇到表结构代际比自己认识的更新的数据库会拒绝，文件保持不变。
- **在 API 运行时跑一次用量回填**：`aiteam usage backfill` 预览（它以只读方式打开数据库），`aiteam usage backfill --apply` 写入；本版 API 在这份数据库上启动过之前，`--apply` 会拒绝。它为转录仍在磁盘上的 Claude Code 历史补上金额，补上派生 Codex 会话自己的用量，并录入日志已不在、但用量记录还在的 Codex 应答，交给运行中的 API 计价。记录过的转录被移走时，它在本机已知的 Claude 配置目录里找同名文件，只有在该文件的 token 数与请求数与记录的那个 15 分钟完全一致时才补金额。已存的用量与金额不会改变，再跑一次也不会有变化。即使 1.18.0 之后跑过，也请再跑一次，而且要尽快：Claude Code 会在保留期过后删除旧转录。不跑的话，只有更新后被重新测量的 Claude Code 会话才有金额。如果 `aiteam` 不在 `PATH` 上，运行 `python3 -m aiteam usage backfill`。
- **API 现在会下载价格**：更新后用量概览或套餐用量（Codex）第一次读取金额时，API 在后台开始下载 `https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json`。这是一个带固定 `User-Agent`、没有查询参数、正文或 cookie 的 `GET`，所以用量、账号或项目数据都不会离开本机；它在 API 的一次性子进程里运行，使用环境里设置的代理，日志只记错误码、从不记异常原文，所以带凭据的代理地址不会被写到任何地方。价格在这些页面读取金额时核对，从不由定时器触发：价格每天到期一次；核对失败后，或者金额里有缺价请求时，6 小时后可以再尝试一次，所以一天最多四次。价格表没变时，只前移核对日期，版本号不变。多机部署中每台机器各自核对。要让 API 不联网，在 API 启动所用的环境里把 `AITEAM_PRICING_CATALOG` 设为一个有效的 OpenAI 价目文件（复制已安装包里随包的 `aiteam/data/openai_pricing.json` 即可；`aiteam pricing validate --catalog <文件>` 可以检查），然后重启 API；设置期间 Codex 与 Claude 的价格都不会下载。备份数据库时连同 `pricing/` 目录一起备份：Claude 价格文件记录了每个价格从什么时候开始使用，无法从公共价格表重建。
- **更新后不久的「需核对价格」**：第一次成功下载之前的请求按随包价目计价，随包价目在准备本版时已对照 LiteLLM 的价格表核对过。只有 LiteLLM 没有收录的随包价格保留人工核验的日期：`codex-mini-latest` 的价格核验于 2026 年 9 月，所以套餐用量对它的请求显示「需核对价格」。
- **Dashboard 页面与地址**：导航栏里的「用量」打开用量概览，它把每台机器和导入的电脑合在一起计算；用量不再按机器拆分（同步中有不止一个节点时，其他页面仍保留机器选择器）。旧书签照常可用：`/usage` 打开 `/usage/overview`，`/analytics` 打开 `/events`（活动），`/failures` 打开 `/tasks`。更新前打开的标签页在重新加载前保持旧界面。Dashboard 现在跟随系统的深色模式；想保持原来的样子，在设置里选「浅色」。
- **手动删除项目级的守卫条目**：更新从不改动项目自己的设置。如果你在某个项目的 `.claude/settings.json` 或 `.claude/settings.local.json` 里登记过回合结束守卫，删掉命令里含 `turn_end_guard` 的两条（`Stop` 下的 `python3 -m aiteam.hooks.turn_end_guard`，以及 `UserPromptSubmit` 下带 `user-prompt` 的同一命令）；这个模块已不存在，它们会在每个回合报告 hook 错误。在每个项目里运行 `grep -n turn_end_guard .claude/settings.json .claude/settings.local.json` 就能找到它们。
- **你自己的指令与脚本**：修改任何让 agent 调用 `channel_wait` 或 `fleet_dispatch`、运行 `scripts/os-watch.sh`，或提到 `leader-cc`、`leader-codex` 或 `task-<id>` 的指令。向 `POST /api/channels/{channel}/messages` 发点名的脚本，点名的不是当前会话名时现在会得到 HTTP 400；名字从 `GET /api/channels/identities` 取。调用已移除端点或读取已移除字段的脚本（见移除）需要修改。
- **从另一台机器访问 API**：不带 `--host` 的 `aiteam up` 现在只监听 `127.0.0.1`。如果你用它从另一台机器访问 API 或 Dashboard，请用 `aiteam up --host 0.0.0.0 --allow-host <你使用的名字或地址>` 启动；带其他 `Host` 的请求得到 400。在同一台机器上没有变化。
- **多机同步**：同步的表有变化（每个会话每 15 分钟的金额，以及 `agents` 的三列），所以在两台机器都运行本版之前，边缘保持离线；请两边都更新。每台机器只为自己的请求计价。从文件导入的用量留在导入它的那台电脑上。边缘把 `center_url` 的主机部分作为 `Host` 发送。受支持的部署方式不受影响：中心只监听 `127.0.0.1`，边缘经 SSH 本地转发连入（默认的 `http://127.0.0.1:18000`，或 `localhost`）。只有边缘用别的名字连到中心的非标准部署（例如经反向代理）会被中心回 400，直到中心接受这个名字：用 `aiteam up --allow-host <名字>` 启动；由 launchd 保活的中心，则在 `~/Library/LaunchAgents/com.aiteam-os.center-api.plist` 的 `EnvironmentVariables` 里加上值为该名字的 `AITEAM_ALLOWED_HOSTS`，再用 `launchctl bootout gui/$(id -u)/com.aiteam-os.center-api` 与 `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.aiteam-os.center-api.plist` 重新加载作业。之后再运行 `install_center_launchd.py --apply` 会保留这一项（已用真实的临时 LaunchAgent 验证）。
- **可以删除的遗留文件**：OS 数据目录里的 `wake-state/` 与 `arm-hint.off` 不再被读写。改过的 `loop.md` 在更新时保留，可能仍提到值守脚本；删掉它再更新一次，就能拿到新的。
- **回退到 1.18.2**：它能打开本版的数据库，但 1.18.2 不拿服务锁，所以先停掉本版的 API。更新后发给默认名的点名不会出现在 1.18.2 的未读提示里；用 `channel_read` 读取。在有导入用量的数据库上回退之前，先移除导入的电脑，升级回来后再重新导入它们的文件，因为旧版本分不清导入的行和本机的行。

## [1.18.2] - 2026-12-06

一个 **patch** 版本。Dashboard 的依赖做了更新：不再安装 shadcn CLI 及随它而来的包，React Router 与 Vite 升到已修复的版本，npm 报 0 个漏洞。Claude Code 的 hook 不再因为 model 字段拦截派工——哪个模型干什么活由用户自己定。只读档（`AITEAM_READONLY=1`）又剔除了 5 个会写的工具，每个 MCP 工具都声明了自己是读还是写。绑定到 memo 合计超过 64 KB 的任务的 Codex 子 agent 重新拿得到派单绑定；报告类工具接受任务墙常用的 8 位 id 前缀；新版检查失败时，`os_health_check` 会说明原因，走 SOCKS 代理也能检查。之所以定为 patch，是因为这些都是修复、依赖更新与删掉一项检查。新增的东西默认保持原行为（`include_memos` 默认返回完整任务，完整的报告 id 照旧可用，工具注解只是提示）；没有新增提示、页面或数据表，唯一的数据库改动是删掉一个没有读者的索引。**Codex hook 授信没有变，不需要重新授信；更新后请重启 API 与已打开的会话**（见升级说明）。

### 安全

- **Dashboard 依赖**：Dashboard 只用到 shadcn 的 `tailwind.css`，却装了整个 shadcn CLI，连带它的服务器、MCP 等间接依赖。用到的这份样式（取自 shadcn 4.0.5）现在作为 `dashboard/src/shadcn.css` 随项目分发，shadcn 的 MIT 许可以 `shadcn-LICENSE.txt` 随构建出的 Dashboard 一起带上；CLI 及其间接依赖已移除。`react-router-dom` 升到 7.18.7，`vite` 升到 7.3.8；重生的锁文件也把其中的构建与检查依赖移出了受影响的版本（条目从 665 减到 385）。npm 报 0 个漏洞；公开仓上开放的 142 条 Dependabot 告警逐条按版本比对，新锁文件一条都不再命中，GitHub 复扫默认分支后会关闭它们。构建出的 CSS 逐字节不变，路由脚本换了新文件名。`dashboard/README.md` 提醒不要运行 `npx shadcn init`：它会把这个包加回来，并替换 `index.css` 里的样式导入。
- **API 启动环境**：`CLAUDE_CODE_LAUNCHED_BY_SESSION_IDS`（拉起这次运行的会话链）与 `CLAUDE_CODE_CHILD_NOTES_DIR`（给拉起会话留笔记的目录）加入从 API 环境中剔除的拉起会话变量。两者都属于拉起 API 的那一个 Claude Code 会话，Claude Code 2.1.337 自己剔除的会话变量里也有这两个名字。

### 修复

- **绑定到 memo 很多的任务的 Codex 子 agent 拿得到派单绑定**：Codex SubagentStart hook 用 `GET /api/tasks/{id}` 核对绑定，最多读 64 KB 应答，而这个路由会带上全部有效 memo，所以 memo 合计超过 64 KB 的任务核对会静默失败，子 agent 收不到绑定上下文。这个路由现在接受 `include_memos`（默认 `true`，其他调用方不受影响）；设为 `false` 时不带 memo，hook 就按这个方式请求。任务正文本身超过 64 KB 的情形不在本次范围内。这一修复需要更新后的 Codex hook 与重启过的 API。
- **报告类工具接受 8 位 id 前缀**：任务墙、memo 与交接文档都用 id 的前 8 位指代报告，但 `report_read` 与 `GET /api/reports/{id}` 只认完整 id，每次都返回 404，要多调一次 `report_list`。现在唯一的前缀就能找到报告，与完整 id 一样不分项目；无命中为 404，id 形状不对为 400，前缀有歧义为 409 并列出候选（列表被截断时注明）。`report_read` 在发请求前就拒绝含十六进制数字与连字符以外字符的 id，`abcdef01/`、`abcdef01?x` 这类文字到不了 URL。删除报告仍只认完整 id。
- **`task_memo_read` 遇到旧版 API**：MCP server 已更新而 API 还没重启时，旧路由忽略分页参数、按最早在前返回全部 memo，工具却照样把结果标成 `order: "desc"`。现在应答里没有分页字段时，工具不写 `order`，改为警告：服务端版本较旧、分页参数未生效、需要重启 API。
- **MCP 错误先按状态码分类**：被 Guardrails L1 拒绝的请求被报成格式错误（「检查参数名称和数据类型」），调用方无从下手。现在报为 `guardrail_rejected`，并给出改写指引：改写被标记的文本后重试（写给人看的命令可以换种说法）。应答正文里的词不再盖过具体的状态码：短 id 前缀有歧义的 409，候选标题里含「权限」「不存在」之类的词时，曾被报成权限错误或资源不存在。正文关键词现在只细分 400，API 也用 400 表达状态冲突，例如会议已结束。
- **新版检查失败时说明原因**：环境里有 SOCKS 代理而没装 `socksio` 时，httpx 建不了客户端，每次新版检查都失败，也没有任何地方说明原因。依赖现在是 `httpx[socks]`，会装上 `socksio`。`os_health_check` 新增 `release_check` 段（`ok`、`failed` 或 `never`，失败时带错误码、对应文字与提示），从本机缓存读取，API 不在也能报。缓存只记错误码（HTTP 错误另记数字状态码），从不记异常原文，因为 httpx 会把环境里的代理 URL 连同凭据与查询参数写进异常信息；不认识的错误码或旧版本留下的记录一律显示为「原因未知」。检查失败期间，新版提示（E09）仍按上次成功检查的结果给出，提示里也写明了这一点。
- **`CODEX_HOME` 处处按同一规则读**：原来有 6 处各自读 `CODEX_HOME`，规则各不相同。值的首尾带空白时，用量记录器扫错目录，`aiteam codex-exec` 把本地账写到当前目录下；以 `~` 开头时，Codex 副本检测器一律报无数据。现在它们与 hook、安装器走同一套解析：展开 `~`、去掉首尾空白、只含空白当作未设置。解析不了的 home（`~某用户` 指向不存在的用户）不再让 API 起不来：用量记录器不启用并记一条警告，两个 Codex 检测器报无数据。
- **API 端口文件只有一个读取入口**：原来有三份代码读端口文件。端口文件是目录或读不了时，其中两份抛异常，而不是回到默认端口；写着 `0`、`-1`、`65536` 这类值时也照单全收。现在由一个入口读取，只有 1 到 65535 的整数才返回端口，各调用方照原样回退。`aiteam codex-exec` 原来不管 API 监听在哪都用默认端口，现在默认地址依次取 `AITEAM_API_URL`、端口文件、默认端口。
- **用量归因的说明文字**：未归因用量的两条说明（「尚未测量」与「已归档」）仍写着 Codex 回采只支持带 UTC 时钟标记的库、下个补丁版修复。`scripts/backfill_codex_usage.py` 自 1.15.2 起已接受没有标记的库，这句话已删除。

### 变更

- **只读档多剔除 5 个工具**：`AITEAM_READONLY=1` 下不再注册 `ecosystem_summary_weekly`、`ecosystem_summary_by_tag`、`ecosystem_summary_top_n`、`ecosystem_summary_health` 与 `memory_reconcile_candidates`。四个汇总工具默认会保存一份报告（`POST /api/reports`）；`memory_reconcile_candidates` 会取得或续约 30 分钟的整理租约，挡住别的会话，而只读会话没有 `memory_reconcile_apply`，释放不了这份租约。判据现在只写在一处，就在写工具清单旁边：一次调用会改变别的会话能感知到的状态，即新增、修改或删除记录，占用租约或锁，或者改配置，就算写工具。读路径上自带的幂等整理不算写，不论谁先读都收敛到同一结果，所以 `notice_list`（把条件已消失的通知转为 cleared）、`briefing_list`（把超过 14 天的简报转为 expired）与 `os_health_check`（纠正与实际监听进程不一致的 PID 记录）仍是读工具。README 对只读档的说明也补上了同一判据。
- **MCP 工具声明读写注解**：不在写工具清单里的工具带 `readOnlyHint: true`；写工具带 `readOnlyHint: false`，并显式给出 `destructiveHint`，因为 MCP 规范里它的缺省值是 true。破坏性的有 8 个：`project_delete`、`memory_invalidate`、`memory_reconcile_apply`、`os_restart_api`、`os_config_change`、`feedback_account`、`ecosystem_tag_apply_batch` 与 `model_config_set`，即删除数据或覆盖后找不回、改写本机配置、重启服务、改动所有会话共享的方向层记忆的工具。`task_update` 这类普通的工作状态更新与追加类写入不算，按这些提示审批的客户端因此不会每次更新任务都要求批准。注解只是给客户端的提示，OS 不据此做任何权限判断。stdio 与 HTTP 两种 server 都带上了注解。
- **首次派工提示提到 worktree**：会话首次派工时的提示补了一句：并行派多个改代码的 agent 时，各建一个 `.worktrees/<名字>` 写进派工书。agent 模板已不再自动隔离，派出时不给 worktree 的 agent 共用同一个 checkout，可能互相覆盖未提交的改动。这只是提示，不是检查。
- **Dashboard：深色主题开关禁用并写明原因**：设置页的深色主题开关原来点了没反应，因为没有任何代码读它。现在它固定为未开启并禁用，说明文字写明深色主题还没做完，等各页面配色统一成语义色后开放。辅助技术以可见标签作为开关的名称，并读到附带的说明。
- **`loop.md` 如实说明安装器的行为**：它的首行原来写着删掉这行注释、安装器就不再覆盖本文件，而安装器不论有没有这一行，都会保留改过的 `loop.md`。现在首行写明：改过的副本更新时保留，要换回 OS 的版本，删掉本文件再重新安装或更新。早先版本未改动的副本照常刷新。
- **`codex_adapter.py --dry-run` 列出安装登记**：`update --dry-run` 末尾列出要追加的 `installs.json` 的完整路径；数据还在旧位置、更新会先迁移时，分别列出两种结果（迁移成功、留在原处）各自的路径。`install --dry-run` 列出数据目录，以及安装会不会新建它；安装不写安装登记。
- **发版清单（`/os-release`）**：第 1 步补了一段可照抄的隔离适配器核对示例。1.18.1 时 Codex 目录隔离了，安装登记却仍写进真实的数据目录；示例在子 shell 里把 `AITEAM_DATA_DIR` 指到临时目录（只换 `HOME` 不够，继承来的 `AITEAM_DATA_DIR` 优先），核对两次预览都落在临时目录内，任何一步失败就中止。第 6 步新增一项复核：某次发版新注册了 hook 事件时，复核一次插件自愈的让位逻辑，因为源码安装与插件混装的用户可能跳过新事件。
- **INSTALL.md：首次启动遇到 PEP 668**：不设 `PIP_BREAK_SYSTEM_PACKAGES` 时，在这类解释器上首次启动 Track A 会出提示 E05（「system Python blocks pip (PEP 668)」），自动安装 24 小时内不再重试。安装说明现在写明了这一点，并给出用插件所用的解释器手动安装的命令，装完重启。

### 移除

- **Claude Code 派工模型门禁**：`PreToolUse` hook 不再拦截不写 `model` 的 `Agent` 调用、不写理由的保留模型档位、不写理由的 fork，也不再拦截 `agent()` 调用缺这些内容的 Workflow 脚本。哪个模型干什么活是用户自己的派工策略，产品不该替用户强制；fork 的拦截还是错的：fork 按父会话的档位运行，hook 看不到父会话的档位。派出带名字或团队的 `Agent` 时，hook 照样核对任务墙；会话首次调用 Workflow 时照样给出提醒。`/os-workflow` 技能改为把模型选择写成派工纪律、没有检查兜底，README 里的「派工检查」改为「派工提醒」。
- **提示 E21（`blocked_dispatch_model`）退役**：不再有 hook 发出这一条。条目仍留在提示目录里，让已记下的账本行与旧 hook 写下的本地记录照常显示与导入；它的 id 不复用。
- **索引 `ix_events_compact_checkpoint`**：压缩检查点在 1.18.0 退役后，再没有查询用到它。API 的启动迁移会删除它（见升级说明）。

### 升级说明

- **Claude Code 插件**：与 1.18.1 一样，运行 `claude plugin marketplace update ai-team-os`，然后 `claude plugin update ai-team-os@ai-team-os`，再重启 Claude Code 两次：第一次启动升级 Python 包，这次会一并装上 `socksio`；第二次替换旧的 API。
- **Claude Code 源码安装**：在安装所用的仓库里、`master` 分支上，运行 `git pull --ff-only`，再运行 `python3 install.py --update`。它会执行 `pip install -e .`，装上 httpx 的 SOCKS 支持（`socksio`），并把新的 hook 写成一个 1.18.2 的版本目录，所以 `python3 install.py --rollback` 能回到 1.18.1 的那一个。然后重启 API。如果 `pip install -e .` 失败，安装器的依赖复检不会补装 `socksio`；这时新版检查失败，`os_health_check` 会把缺它报为原因。
- **Codex 适配器**：在安装所用的仓库里、`master` 分支上，运行 `git pull --ff-only` 拉到 v1.18.2，再运行 `python3 scripts/codex_adapter.py update`（`python3 scripts/codex_adapter.py upgrade` 会一并做这两步，还会重装 Python 包，装上 `socksio`）。Codex 的 SubagentStart hook 改了核对请求，不更新的话，memo 很多的任务仍会核对失败。`hooks.json` 没有变，`check_codex_trust_drift.py` 报新增待授信 0 条，不需要重新授信。
- **重启 API 与已打开的会话**：API 在重启前一直跑旧代码（重启后的 Claude Code 会话连上时，MCP 自动启动会替换它，也可以让 Claude 运行 `os_restart_api`）；报告前缀、`include_memos`、新版检查与端口文件读取都在 API 侧。重新打开 Claude Code 与 Codex 会话，或重连它们的 MCP server，才能用上工具注解、新的只读清单、新的错误分类与 `release_check` 段。版本错配是安全的：新的 Codex hook 配旧 API 时照旧拿到完整任务；新的 MCP server 配旧 API 时，`task_memo_read` 会提示重启 API。
- **启动迁移删除一个索引**：API 首次启动时删除 `ix_events_compact_checkpoint`，这是一个没有读者的部分索引。事件数据不动，之后的启动不会再做任何事。如果当时数据库被锁，这一步跳过并记警告，下次启动重试。
- **Dashboard**：API 重启后刷新页面。设置页的深色主题开关暂时禁用，旁边写明了原因（见变更）。
- **首尾带空白的 `CODEX_HOME`**：旧版 `aiteam codex-exec` 把审计账本写在运行命令的目录下。`replay` 现在默认打开去掉空白后的路径，找不到那份旧账；旧账没有被删，可以用 `aiteam codex-exec replay --spool-db <旧路径>` 补传。

## [1.18.1] - 2026-12-04

一个 **patch** 版本，让 Codex hook 不论 locale 如何，都按 UTF-8 读入输入、写出输出。在 macOS 或 Linux 上，如果 locale 的代码页不是 UTF-8（例如 `en_US.ISO8859-1` 或 `zh_CN.GB18030`），或者 `PYTHONIOENCODING` 设成了这样的编码，四个 Codex hook 会按这个代码页解码 Codex 发来的事件，SubagentStart hook 写出上下文时也按它编码。结果是子 agent 可能完全收不到上下文，或者收到乱码；含非 ASCII 字符的项目路径会被读成另一个路径，工具索引因此不认这个项目的排除设置。`C` 与 `POSIX` locale 下 Python 用 UTF-8，默认配置不受影响；显式把 `PYTHONIOENCODING` 设成非 UTF-8 编码时，旧版在这两种 locale 下同样受影响。Claude Code 的 hook 不受影响，它们本来就按 UTF-8 读写。1.18.0 的 Windows CI 就红在这里：那条测试按 Windows 默认代码页运行 Codex hook。发版清单另有两处改动。之所以定为 patch，是因为改动只在 Codex hook 与发版清单上，API、MCP 工具、Claude Code 的 hook 与数据库都与 1.18.0 相同。**Codex hook 授信没有变，不需要重新授信**（见升级说明）。

### 修复

- **Codex hook 按 UTF-8 读取事件**：`inject_subagent_context_codex.py`（SubagentStart）、`session_bootstrap_codex.py`（SessionStart）、`channel_unread_codex.py`（UserPromptSubmit）与 `send_event_codex.py`（观测事件）原来按 locale 的代码页解码输入。事件里的非 ASCII 文字（例如项目路径）会被读成别的字符；字节在这个代码页里解不开时，事件内容整个丢失。现在一律按 UTF-8 解码，长度上限与原来相同。
- **Codex SubagentStart 的上下文按 UTF-8 写出**：这个 hook 按 locale 的代码页打印上下文（工具索引，以及 API 核对通过后的派单绑定行，绑定行总是中文）。代码页编不了中文时（例如 ISO-8859-1），写出失败，hook 以 0 退出且没有任何输出，子 agent 收不到上下文；GB18030 下写出的不是 Codex 所读的 UTF-8 字节。现在它与其余 Codex hook 用同一个输出函数，按 UTF-8 写出。传到 hook 入口的异常现在会在 stderr 留一行（`[aiteam-codex-subagent] no context: <异常类型>`），不再被无声吞掉。

### 变更

- **发版清单（`/os-release`）：变量后面紧跟冒号时加花括号**：第 9 步的推送命令改为 `"${SHA}:refs/heads/master"` 与 `"${TAG}:refs/tags/v<x.y.z>"`。不加花括号时，zsh 会把它读成变量加上 `:r` 修饰符，refspec 丢掉 `refs` 的 `r`，第一步推送就失败；1.18.0 发版时出过这个问题。现在有测试拒绝清单里任何「变量后面紧跟冒号」的写法（先接上反斜杠续行再查），并用 bash 与 zsh 各跑一次第 9 步的命令。
- **发版清单：无法撤销的发版，打 tag 前先跑一次完整 CI**：本版含无法撤销的本地数据迁移、配置覆盖或安装破坏时，打 tag 前先把冻结的提交推到私有仓的一个 `ci/**` 分支，完整矩阵全绿才继续。补丁版本还不回用户已经丢掉的数据。不含这类改动的发版不受影响。与所有写 GitHub 的动作一样，这次推送由维护者执行。
- **编码检查覆盖 Codex hook**：仓库里「hook 不得按文本模式读 stdin」的检查扩到 `plugin/harness/codex/hooks`；测试以 ISO-8859-1、GBK 与 cp1252 管道运行 Codex SubagentStart hook，并像 Codex 一样按 UTF-8 读它的输出。

### 升级说明

- **Codex 适配器**：在安装所用的仓库里、`master` 分支上，运行 `git pull --ff-only`，再运行 `python3 scripts/codex_adapter.py update`（`python3 scripts/codex_adapter.py upgrade` 会一并做这两步）。观测目录会切换到新版本，正在运行的会话从下一次 hook 调用起就用上它。`hooks.json` 与 `hook-trust.lock` 都与 1.18.0 相同，不需要重新授信。
- **Claude Code 源码安装**：在安装所用的仓库里、`master` 分支上，运行 `git pull --ff-only`，再运行 `python3 install.py --update`。hook 与 1.18.0 逐字节相同；更新会把它们写成一个 1.18.1 的版本目录，所以 `python3 install.py --rollback` 能回到 1.18.0 的那一个。更新也会刷新已安装的 `/os-release` 技能。
- **Claude Code 插件**：与 1.18.0 一样，运行 `claude plugin marketplace update ai-team-os`，然后 `claude plugin update ai-team-os@ai-team-os`，再重启 Claude Code 两次。
- **别的不用做**：API 与 MCP 服务的代码没有变，重启它们只会让 `/api/health` 报出 1.18.1。本版没有新增数据库迁移；数据仍在旧数据目录时，更新照既有流程迁移。

## [1.18.0] - 2026-12-04

一个 **minor** 版本。更新现在一步切换 hook 链：每个 Claude Code 配置目录与 Codex 观察目录都并排保存完整的版本，外加一个 `CURRENT` 指针，所以一个 hook 进程不会混用两个版本的文件；`python3 install.py --rollback` 可以把链指回上一版。25 个 agent 模板收为 8 个，按工作形态组织；项目填写其中的槽位，用 `aiteam agents compose` 合成自己的版本，Codex 适配器把同样的四个核心模板装成 Codex 角色。会话启动简报只保留会话必须看到的内容，恢复会话时不再重发；Codex 主会话现在会收到团队的方向记忆；压缩检查点下线。子 agent 交付时，收到交付的会话会看到该子 agent 的上下文大小与复用建议。新的「会话泳道」页面按时间展示一个会话里的各个 agent；用量现在按 15 分钟分桶记录，`aiteam usage backfill` 可以从历史补齐。worktree 拆除拦截与分支归属拦截少拦不会丢东西的操作，多拦会丢东西的操作。Windows 上的源码安装现在能安装、更新、回退并运行 hook，这整个生命周期在 CI 里于 Windows、Linux 与 macOS 上验收，每次 hook 调用也不再为访问 API 多等约 1.8 秒。访问本机 API 的请求现在发往 `127.0.0.1` 并一律直连，从不经过代理。之所以定为 minor 而不是 patch，是因为这些都是新功能：带 `--rollback` 的版本化 hook 布局、新模板集及其 `aiteam agents compose` 与 Codex 角色、交付时的上下文大小标注、会话泳道页面及三个端点、用量分桶及其补录命令，以及三条提示（E33-E35）。**部分行为有变化（见行为变化）。Codex hook 授信没有变化，不需要重新授信；更新后请重启 API 和所有开着的 Claude Code 与 Codex 会话**（见升级说明）。

### 新增

- **版本化的 hook 链，一步切换**：每个受管的 hook 目录（各 Claude Code 配置目录里的 hook 链，以及 Codex 观察目录）现在包含 `versions/<版本>-<摘要>/`（一整套 hook 文件加一份 `.manifest.json`，写成后不再改动）、一行内容的 `CURRENT`（指明在用的版本），以及每个已注册文件名下的入口桩。桩只读一次 `CURRENT`，然后运行该版本的入口，所以一个 hook 进程加载的东西全部来自同一个版本目录。更新先写好并核对新版本目录，再原子替换 `CURRENT`：已经在跑的 hook 在旧版本上跑完，之后的每个 hook 都跑新版本，不需要重启会话。`settings.json` 与 Codex `hooks.json` 里注册的命令一个字符都不变。保留当前版本、上一版本，以及最近 24 小时内写入的版本。`CURRENT` 损坏或它指向的目录缺失时，每个 hook 输出一行，写明目录与修复命令，以 1 退出，Claude Code 会把它显示为不阻断的 hook 错误；从不以 2 退出，所以不会拦下工具调用。`/os-doctor` 新增 hook 链一节（`python3 -m aiteam.hooks.hook_versions`，只读 JSON），给出布局、当前与上一版本以及有问题的文件。
- **`python3 install.py --rollback`**：把所选配置目录的 hook 链指回上一版本。只有 hook 链回退；skill、命令、agent 模板与 `aiteam` 包仍是新版本，命令输出会写明这一点。回退在任何一步中断，再运行同一条命令即可完成。完整回退是在旧版本的 checkout 里运行 `python3 install.py --update --offline`。插件持有的链不走这种回退：它的版本跟随插件。
- **八个按工作形态组织的 agent 模板**：`builder`（在派工方指定的工作树里实现改动，顺手整理改到的代码）、`reviewer`（在隔离探针里做对抗审查，正确性与代码健康并列，给出能否合入的结论）、`researcher`（只读取证，每条结论带来源）与 `architect`（产出可供拍板的设计文档），加上会议主持、两个辩论角色与通用团队成员。每个模板的描述写明派工书必须包含什么、什么时候该换用别的模板。四个核心模板禁用删除项目、重启 API 与设置 agent 状态的 OS 工具（状态跟随 hook 生命周期），`researcher` 另外禁用 Edit、Write 与 NotebookEdit；它们共用一节交接（已完成、未完成、后续步骤、验证状态、不要碰的东西）。按职位组织的 21 个模板退役（见行为变化与升级说明）。
- **项目槽位与 `aiteam agents compose`**：四个核心模板标出了槽位，也就是各项目填法不同的段落（worktree 怎么建、用哪些命令验证改动、agent 是否提交、报告写到哪里）。项目只写这些段落，放在 `.claude/agent-slots/<名字>.md`；在项目根目录运行 `aiteam agents compose`，会写出 `.claude/agents/<名字>.md`（项目有 `.codex/` 或给了 `--codex` 时，还会写出 `.codex/agents/<名字>.toml`），在该项目里取代随发行附带的模板。`--check` 只比对不写入，有漂移时以非零退出，供项目自己的提交前检查使用；槽位改名时，`--write-renames` 会更新填充文件的标题。compose 只在运行时写入，只覆盖与删除带有它自己生成头的文件，宁可拒绝也不猜：未知或为空的槽位、槽位里低于 `##` 级的标题、目标位置上手写的文件，都会被拒绝。
- **Codex 角色**：`python3 scripts/codex_adapter.py install`、`update` 与 `upgrade` 会把 `builder`、`reviewer`、`researcher` 与 `architect` 装成 `<codex-home>/agents/<名字>.toml`，由同一份源生成，并记入安装回执。你改过的角色、或你自己的同名文件会被保留并点名；卸载只删除字节仍与回执相符的角色。模型与权限仍由 Codex 自己决定，所以在 Codex 上 `researcher` 只是靠指令保持只读。Codex 只在你信任的项目里加载项目的 `.codex/agents`。
- **Codex 主会话的方向记忆**：Codex 的启动 hook 现在会在状态行之后注入团队的方向记忆，时机包括启动、恢复与压缩之后（Codex 在压缩后会重跑启动 hook）。恢复时只有方向记忆变了才重发。启动时取不到，就由下一条提示带上。
- **子 agent 交付时的上下文大小（Claude Code）**：子 agent 向主会话交回报告，或前台 Agent 调用在主会话里返回时，主会话会收到一行给模型、一行给你（按你的语言；在子 agent 内部只有它的模型收到这一行），例如 `[AI Team OS] 子 agent aa5c3e42 交付时上下文 52.3 万 token（40 万到 60 万）：只派小活，大活新开 agent`。低于 40 万 token 建议复用该 agent，40 万到 60 万只派小活，60 万及以上让它写交接 memo 后新开 agent。自身上下文越过 60 万的子 agent 会收到一次提示：做完当前这一步，写交接 memo 后停下。每次交付只标注一次。由新的 hook 脚本 `agent_watermark.py` 在 UserPromptSubmit 与 PostToolUse 上完成。
- **会话泳道页面**：`/sessions/<会话 id>` 按时间为一个会话里的每个 agent 画一条泳道：派工标题、各时间桶的活动、状态（运行中、N 分钟无活动、已交回、已结束）、输出 tokens、工具调用与失败次数；时间窗可选 1、6、24 小时或整个会话，另有台账视图与详情抽屉；当时间窗包含当前时刻且有活着的泳道时，每 15 秒刷新一次。入口在项目页过往会话行上的「查看泳道 →」（这些行现在还显示摘要、一条小活动条与「开始 → 最后活动」），或在活跃会话卡片上。派工记录取自工具完成事件（Agent、恢复 agent 的 SendMessage、SubagentHandback、Codex 的 `spawn_agent`），写入一张新的只追加表。用量只显示输出 tokens，没测到的值留空，不显示为 0。端点：`GET /api/execution/lanes`、`GET /api/execution/lanes/{agent_id}` 与 `GET /api/projects/{id}/session-runs`。在 checkout 里，`python3 scripts/backfill_agent_dispatches.py` 会从已存的回执重建更早的派工；不加 `--apply` 时只预览，`--since` 限定范围。
- **按 15 分钟分桶的用量**：Claude Code 主会话与子 agent，以及 Codex，现在会在测得用量时按 15 分钟 UTC 分桶记录（四层 tokens 与请求次数，按模型与档位分）。一个请求留在它首次出现的桶里，没有变化的桶不写入，没有任何路径删除行。`aiteam usage backfill`（在 checkout 里也可用 `python3 scripts/backfill_usage_buckets.py`）以只读方式打开数据库，按宿主与本地日期列出可以从历史补齐的内容；加 `--apply` 才写入，再运行一次不会改变任何东西。尽早运行：Claude Code 会在保留期过后删除旧的会话记录，每晚一天就少一天最早的数据。这是即将推出的用量概览所用的数据；目前还没有页面读取它。
- **worktree 拆除拦截的可重建内容清单**：仓库根目录下一个受跟踪的 `.aiteam-regenerable`，列出可以随 worktree 一起删掉的被忽略内容（每行一个相对仓库根的路径，`#` 为注释，`**/名字` 表示任意深度）。读取目标 worktree 与主 checkout 中已提交的版本。`.`、`*`、`**`、绝对路径、含 `..` 或 `.` 段的路径，以及开头 `**/` 以外的通配符都会被拒绝并点名。它只作用于被忽略的内容，从不作用于未跟踪或已修改的文件。拆除被放行时，拦截会列出按清单跳过的内容及其大小。
- **三条提示（E33-E35）**：`project_agents_behind`（在某个项目的会话里，该项目已合成的 agent 所依据的模板在已安装的 OS 里已有变化时出现：说明有几个，并请你说「重新合成项目 agent」；某个模板已退役时，说明由哪个接替，以及要先改填充文件；在每台主机上对每组过期文件说一次，重新合成后清除）、`notices_delayed`（提示台账连续两次出错；欠下的提示随后续消息补发）与 `context_delayed`（方向记忆等启动简报内容连续两次出错；后续消息会继续补发，在此之前，模型在做依赖团队约定的决定前先查 `memory_search` 或 `memory_list`）。后两条在提示里出现，每个会话一次。
- **清单**：126 个 MCP 工具，分属 20 个模块（不变）；275 个 REST 端点（三个泳道端点为新增；`POST` 与 `GET /api/hooks/compact-checkpoint` 已移除）；26 个 Dashboard 页面（新增的是会话泳道）；8 个 agent 模板；12 个 Claude Code hook 脚本，覆盖 16 个生命周期事件（新增的是 `agent_watermark.py`）；38 条仓库不变量。新增的五条：I34 让团队列表不进会话启动 hook；I35 要求随发行附带的模板等于其默认组合，且槽位 id 只增不减；I36（及管 skill、命令与 `loop.md` 的 I36b）要求台账覆盖随发行附带的每一个字节；I37 规定模板来源、受管文件状态与写入只有一个裁判；I38 规定会话记录只有一个属主。另有两个子项也是新增的，编在已有条目之下：I1d 要求随发行附带的入口桩字节记在桩账本里，好让更新认出自己写的桩；I30b 让 API 的回环地址只写在一处（三份 `hook_core.py` 里的 `API_HOST = "127.0.0.1"`），并对其他任何地方的回环 URL 以及直接调用 `urlopen` 或 `build_opener` 的行设棘轮，让客户端经 `open_api` 访问 API。I23 现在要求本仓库的 `.claude/agents` 与 `.codex/agents` 等于 compose 按其填充文件写出的内容。

### 行为变化

- **会话启动简报更短，恢复时不再重复（Claude Code）**：启动、`/clear` 与压缩带来两行协议、三行任务墙计数，以及完整的方向记忆。团队列表（曾列出每个项目的 `session-<id>` 团队）、任务墙明细、Leader 前五条规则与 `/loop` 建议都已去掉：`task_list_project` 开头就是完整的任务墙摘要，`/os-status` 列出团队。派工规则连同 `/loop` 建议在每个上下文里出现一次，时机是该上下文的第一次 Agent 或 Workflow 调用。恢复的会话在没有变化时什么都不收到，有变化时收到整节方向记忆，并注明以这一份为准；以前每次恢复都会重发整份简报（约 3,800 字符），服务慢时恢复还可能在一次模型请求里塞进两份完整简报。待决事项（E08）以提示行的形式出现，现在在每个新上下文（启动、`/clear`、压缩、fork）里都会重复，而不是每个会话一次。
- **压缩检查点下线**：PreCompact 不再保存进行中的 agent、未关任务与待决事项，压缩后的启动也不再注入它们；简报与方向记忆随压缩后的启动回来；新增的 PostCompact 命令（`pre_compact_save.py PostCompact`）在那次启动没有运行时把简报标记为已丢失，由下一条提示带回。`POST` 与 `GET /api/hooks/compact-checkpoint` 已移除；已存的检查点事件保留。工作流备份只在压缩之后比对。
- **会话欠下的内容会一直保留到送达**：启动时服务无法应答，启动提示与简报会随后续提示补发，直到送达为止；不再在三次尝试后丢弃。连续两次失败后，提示里会说一次（E34、E35），简报在下一次尝试前等待 120 秒。
- **提示只有送达才算显示过**：「一次」现在指送达一次。写出但未确认已显示的行，会在之后的提示里再给一次，只认显示的证据（输出总会显示的那种退出方式下 hook 的回执，或会话记录）。提示预算按上下文计，不再按会话计（启动 2 条、提示 3 条、合计 5 条），所以长会话后面的上下文也有自己的配额。反馈引导（E32）只把送达的那次显示计入。
- **agent 模板：21 个退役，按新名字派工**：运行 `install.py --update` 后，退役模板中字节是 OS 发过的某个版本的，会从配置目录的 `agents/` 里删除，再用它们的名字派工会以未知 agent 类型失败（升级说明列出了每个模板由谁接替）。任务自动匹配把 backend、qa、sre 等旧标签映射到 `builder`、`reviewer` 与 `researcher`；project-manager 与 tech-lead 标签不匹配任何模板，因为协调是主会话的职责。`agent_template_recommend`、团队模板、`debate_code_review` 与生态分析都改用新名字。
- **派出的 agent 不再有自己的 worktree**：不再有模板设置 `isolation: worktree`，所以 agent 在派工书指定的地方工作。会改文件的模板写明：只在派工书指定的地方工作；没指定地方而又必须改仓库文件时，向派工方要一个 worktree，而不是改主 checkout。
- **安装器只动 OS 发过的文件**：agent 模板、skill、命令与 `loop.md` 只有在字节是 OS 发过的某个版本时才会被刷新或删除（台账在 `plugin/config/`）。你改过的文件、你自己的同名文件以及任何符号链接都会保留，并以 `[KEEP]` 点名，包括首行仍带标记的 `loop.md`（以前会被覆盖）；以前如果命令文件是你的链接，写入会穿过链接，改掉它指向的文件。从 skill 中移除的文件会被清理。卸载不再删除整个 skill 目录：你放在里面的东西会留下并被点名。首次安装与更新遵循同一规则，所以重跑 `python3 install.py` 也会刷新过时的模板。项目级 `.mcp.json` 兜底只合并自己的条目，不再覆盖整个文件。父路径是文件的文件会被点名并跳过，安装继续（以前会以 `NotADirectoryError` 中止）。
- **读不了的设置从不改写**：`settings.json` 不是合法 JSON 时，安装、更新与卸载都保持原样，点名它并以 1 退出；以前会把它替换成只含 `hooks` 的对象，其余设置全部丢失。`settings.json` 或全局配置文件是你的符号链接时，不往那里写任何东西：输出会打印需要手动添加或删除的内容，并以 1 退出。`hooks` 的值形状不对时同样失败；`mcpServers` 的值形状不对时打印警告，MCP 交给项目级 `.mcp.json`。值为 `null` 视同缺失。
- **`install.py --update` 切换从本 checkout 安装的每个配置目录**：先为所有目录准备好 hook 链，再逐个切换，最后输出 `[OK] Switched N/M`。`--config-dir` 把范围限定为一个目录。某个目录切换失败时，它不会拿到新的模板、skill、命令或 `loop.md`，会被点名，整个运行以 1 退出。Codex 适配器落后时，最后一行会提示运行 `python3 scripts/codex_adapter.py update`。
- **hook 的旧副本提示（E11）**：链落后于基线时，现在只有一行 `hook 链落后：当前 X，基线 Y`，同步它就是切换一次 `CURRENT`，不再逐个替换文件。入口名下你的链接或文件会列为已跳过。链根目录下与 OS hook 同名、但没有任何版本记录的普通文件，会在下次更新时按名字收进 legacy 版本（输出一行 `Migrated`）。你改过的模板不再算作旧副本。
- **卸载会等注册生效**：`scripts/uninstall.py` 先删除 OS 的 hook 注册，等待至多 5 秒（正在运行的 Claude Code 会话在约一秒内仍会执行已删除的命令），再读一次注册；如果仍指向链目录，就不删除链里的任何东西，此次运行算作未完成并以 1 退出。更新从不删除入口桩：退役的入口保留一个以 0 退出的桩，直到卸载。
- **任务工具返回得更少**：`task_status` 把 memo 历史折叠成 `memo_summary`（条数，加上最新一条 memo 的 id、类型、作者与 80 字符预览）；`include_memos=True` 返回全部。`task_memo_read` 默认先返回最新的 10 条，`limit`（0 为全部）、`offset`、`order`、`since` 与 `memo_types` 在服务端生效，还有更多时给出下一个 `offset`。`task_memo_add` 默认返回简短回执（id、时间、作者、类型与预览），`fields="all"` 时回显全文。任务墙的紧凑行把 `status_note` 与最新进展截到 80 字符，省略为空的管理字段（`revision` 始终保留）。因依赖未完成、正在等待、子任务未关或版本号不符而被拒的写入，会说明怎么解决，例如在同一次调用里给 `depends_on=[]`。`GET /api/tasks/{id}/memo` 接受 `limit`、`offset`、`order`、`since` 与可重复的 `type`，并返回 `total` 与 `has_more`；不带参数时仍按旧样返回全部 memo，最早的在前。
- **复用建议按上下文的绝对大小给出**：`agent_reuse_recommend` 与 `/api/agents/reuse-recommend` 采用交付标注的分档（低于 40 万复用，40 万到 60 万为新的 `reuse_small_only`，60 万及以上以 `slim_then_reuse` 交接），不再按上下文窗口的 60% 与 85% 加 120k 与 180k tokens 下限判断。agent、泳道与项目会话行都带上 `ctx_tier`，Dashboard 的上下文条按分档着色（绿、黄、红），不再按百分比着色；按百分比时，一百万 token 的窗口里 40 万显示为绿色。
- **worktree 拆除拦截（Claude Code）少拦不会丢东西的操作，多拦会丢东西的操作**：符号链接与可重建内容不再计入（内置清单新增 `test-results`、`playwright-report` 与 `.hypothesis`，仓库也可以在 `.aiteam-regenerable` 里列出自己的）；git 折叠显示的目录会被读取，至多 2,000 项，只有其中有真实文件才计入。附着 HEAD 上的普通 `git branch -d` 交给 git 自己的已合并检查。字面量 `for` 循环与同一行内的字面量赋值（`W=path; git worktree remove "$W"`）能被看懂。一次评估运行的 git 进程大幅减少（13 个分支：从 56 个降到 3 个）。以前放过的现在能拦住：被当成目标的重定向（`git worktree remove --force "$W" 2>&1` 曾不经检查放行）、第一个之后的目标（以前只评估第一个）、只有运行时才知道的目录里的相对目标与分支删除、`.worktrees/` 里的 `rm -rf`、经 `sudo`、`env`、`xargs`、`find -exec` 等运行的命令、交给 `bash -c`、`eval` 或 `trap` 的字面量脚本、喂给 shell 的 here-document，以及 bash 与 zsh 切分不同的词（两种读法都检查）。拦截会列出会丢失的内容（状态行、被忽略项及其文件数与大小、链接目标、只有该引用持有的提交），点名它无法信任的变量及原因，超时时给出整机负载与各项探测耗时；目标已知时，还会给出一条你可以在自己终端里运行的命令。即使某次磁盘访问卡住，拦截也会在宿主 5 秒的 hook 时限内应答：没能评估完的拆除按超时拦下。超过 64 KB 且提到拆除的命令按读不出拦下。
- **分支归属拦截（Claude Code）跟随认领分支的会话**：认领属于一个会话，存续期与其 Claude Code 进程相同，依据认领时记录的进程号核对（`CLAUDE_PID`，在配置目录的 `sessions/` 里登记为该会话，且启动时间相符）。认领的会话退出或崩溃、或机器重启之后，下一个会话直接接手，不被拦；被 git 拒绝的提交仍会留下认领。子 agent 在所属会话的认领下提交，所以不会拦父会话，也不会互相拦；同一进程里 `/clear` 之后不会被自己先前的认领拦住。认领进程无法核实时，仍按 24 小时规则处理，拦截会打印一条可以直接运行的释放命令。新拦（变体 `unresolved`）：目标仓库只有运行时才知道的提交（`cd "$X" && git commit`），以及在提交前先切分支的一行命令；请把这样的一行拆成两条命令。`git checkout -- <路径>` 与 `echo git checkout` 不算切分支。git 探测失败或超时时，拦截只警告不拦。认领移到它自己的文件，即数据目录里的 `branch-claims.json`。
- **Codex 适配器的归属**：没有回执时，hook 与 MCP 辅助程序一律视为你的，即使它们的字节与某个发行版一致：`update` 拒绝执行并说明如何接管，卸载会保留并点名它们；从未更新过的手动 v1.13.1 集成不再靠发行版哈希识别。`status` 只在文件缺失与注册有问题时失败；旧的或改过的桩、链接与读不了的文件会被点名。卸载会先打印两行（中英文各一行），请你先重启或关闭开着的 Codex 会话。本身是符号链接的 Codex home 可以正常使用；它下面的链接会被拒绝，并写明层级与链接目标。`config.toml` 保留原有权限（以前会被改成 0600），没有变化的文件不再重写或备份。
- **访问本机 API 的请求发往 `127.0.0.1`，一律直连**：hook、MCP 服务、CLI 与 Codex 的 hook 现在以 `http://127.0.0.1:<端口>` 访问本机 API，不再用 `http://localhost:<端口>`。发往回环地址（`localhost`、`127.0.0.0/8` 或 `::1`）的请求从不经过代理，不论 `HTTP_PROXY`、`NO_PROXY` 之类的设置怎么写，与 curl 7.86 起的做法一致；你把 `AITEAM_API_URL` 设成回环地址时也是如此。这类请求以前按代理设置走，除非 `NO_PROXY` 写了该主机名；发往其他主机的请求照旧按代理设置走。你给出的地址（`AITEAM_API_URL`、`--api-url`、Codex 配置里的 `mcp_servers.ai-team-os.url`、同步的 `--center-url`）原样使用，API 的监听地址不变。创建会议的响应给出不带主机的 API 路径（以前不论端口都写 `localhost:8000`），安装器结尾的 `curl` 提示打印实际地址。
- **缺 `hook_core` 时，hook 只认显式的 `AITEAM_API_URL`**：在 hook 载不进 `hook_core.py` 的不完整安装里，调 API 的入口（`channel_unread`、`deep_review_link`、`inject_subagent_context`、`permission_denied_recovery`、`session_bootstrap`、`turn_end_guard`、`workflow_reminder` 以及 Codex 的 `session_bootstrap_codex`）不再自拼 `http://localhost:8000`：设了 `AITEAM_API_URL` 就用它，否则按 API 连不上处理。`send_event` 与提示模块各留一份钉好的默认地址 `http://127.0.0.1:8000`，所以事件与提示照常发出。

### 变更

- **提示措辞与 Codex 的单行显示**：Codex 只显示一行提示，有更多待显示时追加「；另有 N 项」；这个计数现在到 99+ 为止，E13、E15、E28、E31 的英文行以及 E32 的中英文行都已缩短，好让后缀放得下（只改措辞）。关于某个目录的提示（E07）会在 `notice_list`、提示 API 与 Dashboard 卡片里显示该目录。
- **`os_health_check` 与 `/os-doctor` 报告 agent 模板**：新的 `agent_templates` 一节统计配置目录里的模板，分为最新、落后、你自己的、缺失、退役残留与退役但改过，附文件与提示，并点名当前项目中已落后的合成 agent。
- **模板编辑与默认模型尊重链接**：Dashboard 的模板编辑器拒绝（HTTP 409）在链接或读不了的文件上保存，并返回内容供你手动保存；模板列表会报告随发行附带的模板集不完整；设置页不会把默认模型写进是链接的 `settings.json`。`prompt_effectiveness` 按模板归并历史：去掉 `ai-team-os:` 命名空间，退役名字与其别名归在一起，所以旧名字仍能找到自己的历史。
- **给贡献者**：测试套件要求 pytest 9.2 或更高（`pyproject.toml` 里的 `minversion`；9.1.0 与 9.1.1 在给定文件列表时会静默丢掉子目录 `conftest.py` 里的 fixture），文档中的本机全量运行命令是 `python3 -m pytest tests/ -n auto --dist loadfile`。
- **CI，给贡献者**：推送到私有开发仓库只跑不变量机检、Dashboard 类型检查与 Lint。完整矩阵（Python 3.12、3.11 与最新版上的单元测试，集成回归，时区作业，以及 Windows、Linux 与 macOS 上的安装生命周期，见 Windows 与 CI）在 PR、手动运行、`ci/**` 分支与推送到公开仓库时运行，用的是 `pytest -n auto --dist loadfile`。手动触发的 workflow「Serial unit tests (diagnosis)」在选定的 Python 版本上单进程跑完整个 `tests/unit`，依赖与矩阵相同（`scripts/ci_test_env.sh`），用来区分并行运行引起的失败与并非如此的失败。
- **Release 条目由 workflow 建，给维护者**：`v*` tag 到达公开仓库时，Release workflow 为它建 GitHub Release 条目。正文是本文件中该版本的段落，逐字节一致；标题是带注释 tag 说明的第一行，形如 `vX.Y.Z - <副标>`。轻量 tag、说明为空或说明里有 em dash，这次运行都会失败，不拿默认标题凑合。重跑时，条目已存在且正文相同即通过；正文不同则失败，并给出要运行的 `gh release edit` 命令。推送 tag 之前，`python3 scripts/release_notes.py <版本> --title-from-tag` 可以预演标题。

### 修复

- **一个 hook 进程可能加载两个版本的文件**：hook 副本是逐个覆盖的，所以更新期间运行的 hook 可能加载新入口与旧的支持模块。版本化的链（见新增）消除了这个问题。
- **卸载可能拦下工具调用**：它先删除 hook 链、后删除注册，所以运行中会话的下一次工具调用可能被脚本已不存在的 PreToolUse hook 拒绝（退出码 2），退役脚本也在仍注册时就被删除。现在先删注册，桩一直保留到卸载。
- **卸载删掉了别的工具的 hook**：它把任何提到 `send_event`、`session_bootstrap` 或 `ai-team-os` 的命令都当成 OS hook，包括别的工具的同名 hook 以及你放在 OS hook 目录里的 hook，却漏掉了旧的 `"<python>" -m aiteam.hooks.<名字>` 注册，这些注册随后在每个事件上都失败。安装、更新、卸载与插件自愈现在共用同一条精确规则。更新与插件自愈还会删除那些旧注册（由已退役的安装器写入，在 v1.7.0 到 v1.10.2 间很常见），它们曾让每个事件触发两次。
- **插件自愈替换了源码安装的包**：插件版本领先于已安装的 `aiteam` 包时，它会从 GitHub 运行 `pip install --upgrade`，即使该包是某个源码树的可编辑安装，于是那个源码树就不再是实际运行的代码。现在它不动这样的包，并在 stderr 上写出该运行的命令。插件也不再写入源码安装持有的 hook 链。
- **Linux：以 `--reload` 或 `--workers` 启动的 API 识别不全**：psutil 只把共享的监听套接字记在一个进程名下，所以 `os_health_check`、更新时替换旧 API 以及卸载都只看到一个 worker。现在从 `/proc` 读取监听者（套接字的每个持有者，限时 1 秒）。看不全所有监听者时，自启、替换与卸载宁可拒绝也不猜，并且每次发信号前都再核对一次监听者是否没变。
- **API 可能在跑时执行 `uninstall.py --purge-data`**：删除数据目录现在要求确知 API 端口空闲。有任何监听者，或无法核实监听者时，它会停下，保留数据，点名看到的进程号并以 1 退出。
- **大的工具失败丢了原因或让活动一直挂着**：太大而无法整条发送的 `PostToolUseFailure` 被裁成的字段里没有错误、中断标记与耗时，于是活动只显示「失败」；裁过的事件还可能超过 API 的 2 MiB 上限而被拒，让对应的工具调用永远停在「运行中」。现在保留这些字段，输入与响应中的大块内容换成带大小的预览（`file_path` 之类的路径保留），直到正文放得下；最后的兜底是用一个最小事件关闭该活动。惰性工具的失败与它的开始一起丢弃，不再留下孤立的错误行。
- **在项目外启动的 watcher 从不唤醒**：`scripts/os-watch.sh` 从不发送项目，所以提及、memo 与简报都计为 0，watcher 一直报告无事直到超时；没有项目时，待处理简报会跨所有项目计数。现在它按所在目录解析项目（`OS_WATCH_PROJECT` 可覆盖），服务端回退到该会话 Leader 所在的项目；仍判断不出项目时，响应带上 `warning` 与 `deaf`：watcher 打印一次 `WARNING` 并报告 `STATUS degraded`，如果它监视的每个信号都需要项目，就带着原因以 5 和 `WATCHER_DEAF` 退出。
- **服务忙时，已登记的项目在启动时看起来像未登记**：启动 hook 检查的是 `/api/health`，它在数据库队列已满时也会应答，随后取数失败，显示未登记目录的简报。现在它询问 `/api/context/resolve`；没有应答即视为未就绪，简报随下一条提示补发。按路径前缀把目录匹配到项目的兜底已去掉，所以相邻目录（`/work/foo` 旁边的 `/work/foo-archive`）不再被当成该项目。
- **Codex 丢掉了反馈引导行**：加上「另有 N 项」后缀后，E32 在 Codex 上达到 172 列，被 hook 丢弃。行宽检查现在把后缀也算在内。
- **Windows：安装、更新、回退与 hook**：经管道运行时，安装器在打印第一行中文时中止；hook 读错非 ASCII 输入；Git for Windows 的 checkout 写出的入口桩，安装器认不出是自己的；目录联接会被穿过写入；只读或被占用的文件会让写入中止；每次调到 API 的 hook 调用都多等约 1.8 秒。见 Windows 与 CI。
- **保存 agent 模板或默认模型会卡住 API**：Dashboard 的保存（`PUT /api/agents-config/{name}` 与 `PUT /api/models/default`）在 API 的请求循环上读取、备份并写入文件，所以其余所有请求，包括 MCP 调用与 `/api/health`，都要等磁盘。现在它们在循环之外运行；这在 Windows 上很要紧，因为在那里另一个进程占着文件时，一次写入会重试最多 5 秒。对同一个文件的保存仍然轮流进行，按到达顺序落盘：默认模型先存成 A、再存成 B 时，第二次保存报告并备份的上一个值是 A。

### Windows 与 CI

- **Windows 上支持什么**：源码安装（方式 B）能安装、从上一版更新、回退，并按 Claude Code 的方式经 Git Bash 运行每条已注册的 hook 命令；CI 在每个发版提交上验收这全部内容（见最后一条）。Codex 适配器（方式 C）要求 POSIX：在 Windows 上它的 `install` 以 1 退出，不写任何文件。余下的问题列在已知限制里。
- **输出与输入按 UTF-8**：Windows 上的管道用 ANSI 代码页，所以 `python3 install.py`，以及载入它的更新脚本与卸载脚本，经管道运行时（Claude Code 自己的 shell 就是这样运行它们的）在打印第一行中文时以 `UnicodeEncodeError` 中止；`python3 -m aiteam.hooks.hook_versions`（`/os-doctor` 的 hook 链一节）与 E06 的遗留 hook 链清除脚本同样崩溃。现在它们都按 UTF-8 输出。hook 在所有平台上都按 UTF-8 读取输入，所以宿主发来的中文提示词与非 ASCII 路径不再按 ANSI 代码页解码。
- **以 LF 检出**：Git for Windows（`core.autocrlf`）把文本文件检出成 CRLF，于是从这样的 checkout 写出的入口桩，与安装器用来认出自己的桩的摘要对不上。新增的 `.gitattributes` 在所有平台上都以 LF 检出每个文本文件，而且不论 checkout 里是什么，写出的桩都不带 CR。
- **目录联接按链接处理**：联接是 Windows 上把目录放到别处的常用方式，现在它像符号链接一样被保留并点名，从不穿过它写入或删除；以前它被当成普通目录。
- **只读与被占用的文件**：Windows 拒绝替换只读文件或另一个进程正打开着的文件（正在读 `CURRENT` 的入口桩、杀毒软件），写入以 `PermissionError` 中止。现在替换前会清掉目标的只读位，目标被占用时以递增的间隔重试，最多 5 秒；失败的写入留下的临时文件即使是只读的也会被删掉。
- **每次调 API 多约 1.8 秒**：客户端以 `localhost` 访问 API，Windows 先把它解析成 `::1`，而 API 监听的是 `127.0.0.1`；在那里一次被拒的回环连接要约 2 秒才报错，客户端随后才退到 `127.0.0.1`。每次调到 API 的 hook 调用都多花约 1.8 秒（`send_event` 1.8 秒，Linux 上是 0.07 秒），PermissionDenied hook 用掉 5 秒时限中的 4.3 秒，会话启动 hook 用掉 15 秒时限中的至多 12.9 秒。客户端现在用 `127.0.0.1`，且只写在一处（见行为变化）；CI 的 Windows 上，`send_event` 单次调用的中位耗时为 0.25 到 0.33 秒。
- **安装生命周期在 Windows、Linux 与 macOS 上验收**：`scripts/check_install_lifecycle.py`（只用标准库）的每条路径都从新克隆开始：新装；用上一版自己的安装器装好，再用它自己的 `--update` 更新；在另一个进程占着 `CURRENT` 时回退，再更新回来。每一步之后，它核对 `settings.json` 里的注册、`CURRENT` 以及各版本目录与其清单是否相符，按宿主的方式（POSIX 上 `sh -c`，Windows 上 Git Bash）运行每条已注册的 hook 并要求以 0 退出、没有 traceback，用注册的命令启动 MCP 服务并列出工具，核对 API 报告的版本，并要求 `send_event` 单次调用的中位耗时低于 1.0 秒。家目录、用户 site-packages、`CLAUDE_CONFIG_DIR` 与 `CODEX_HOME` 全部指向一个临时目录，macOS 上整次运行在沙箱里，只能写那里。CI 在 Windows 上、在 Ubuntu 24.04 容器里带 PEP 668 标记的系统 Python 上（`scripts/check_pep668_lifecycle.py` 现在就是在那里运行这个脚本），以及在 macOS 的 Homebrew Python 上运行它，不论成败都保留日志。Windows 作业随后运行跨平台测试，每条只在 POSIX 上成立的测试都写明原因跳过，并记录 Codex 适配器的行为，但不因它失败。

### 升级说明

- **产品内提示**：只要 API 能访问 GitHub API，1.17.1 的会话就会显示新版提示和对应安装方式的命令。
- **Claude Code 源码安装**：在安装所用的 checkout 里、`master` 分支上，运行 `git pull --ff-only`，再运行 `python3 install.py --update`。要先拉取，才能让本版的更新脚本运行：它会切换从本 checkout 安装的每个配置目录。如果没拉取就运行了 `python3 install.py --update`，仍在内存里的 1.17.1 更新脚本只切换了当前配置目录；请再运行一次 `python3 install.py --update` 处理其余目录（否则它们各自要到下一次更新才会切换）。
- **新的 hook 布局**：每个配置目录第一次更新时，会把扁平的 hook 链移入版本化布局，并输出 `[OK] Migrated the hook chain to versioned layout: N existing files kept as versions/<版本>-legacy-<摘要>/ (rollback target)`，然后输出 `[OK] Hook chain: <旧> -> <新> (...)`。`settings.json` 指向的 `hooks/ai-team-os/` 里的文件现在是小小的桩，代码在 `versions/` 下。不要编辑版本目录里的文件：更新会拒绝动文件被改过的版本目录。要回退一个版本，运行 `python3 install.py --rollback`。要整体回到 1.17.1，检出 v1.17.1 并运行 `python3 install.py --update --offline`：它的安装器会用扁平文件覆盖桩，`versions/` 与 `CURRENT` 闲置，直到之后的某次更新复用或删除它们。
- **Claude Code 插件**：运行 `claude plugin marketplace update ai-team-os`，再运行 `claude plugin update ai-team-os@ai-team-os`，然后重启两次 Claude Code：第一次启动会升级 Python 包并提示「Upgraded to v1.18.0 (was v1.17.1). Restart Claude Code to apply」，第二次替换旧版 API。插件那份 hook 链同时移入版本化布局。如果你的 `aiteam` 包是某个源码 checkout 的可编辑安装，插件不再升级它：请用 `python3 install.py --update` 更新那个 checkout（插件只在 stderr 上说明这一点，`claude --debug` 可以看到）。
- **Codex 适配器**：在安装所用的 checkout 里、`master` 分支上，运行 `python3 scripts/codex_adapter.py upgrade`（它会拉取代码、重装包并运行 `update`），然后按 `status` 对 API 的报告处理，做法见[方式 C](README.zh-CN.md#方式-ccodex-适配器生命周期)。观察目录移入版本化布局，安装回执能证明的文件保留为上一（legacy）版本。四个 Codex 角色会被装上。没有回执的集成会被拒绝，并附上接管说明。
- **Codex hook 授信没有变化**：`hooks.json` 与 `hook-trust.lock` 与 1.17.1 相同（I17b：保持授信 9 条，新增待授信 0 条，已摘除 0 条，无槽位复用），不需要重新授信。观察目录注册的命令不变，现在运行的是桩，而 Codex 按命令而不是脚本内容认定授信。Claude Code 新增三条注册（UserPromptSubmit 与 PostToolUse 上的 `agent_watermark.py`、`pre_compact_save.py PostCompact`），由 `install.py --update` 加进 `settings.json`，插件则随自己的 `hooks.json` 带上。
- **重启 API 与所有开着的会话**：源码安装的 hook 立即生效（已经在跑的 hook 在旧版本上跑完），但 API 在重启前仍运行旧的服务端代码：重启后的 Claude Code 会话连上时，MCP 自启会替换它；也可以让 Claude 调用 `os_restart_api`。重开所有 Claude Code 与 Codex 会话：任务工具的新参数只在新的 MCP 会话里生效。刷新 Dashboard 页面以载入新构建。
- **API 地址与回环直连**：更新（`install.py --update`，Codex 用 `codex_adapter.py upgrade`）之后，hook 从第一次调用起就用 `127.0.0.1` 并直连。MCP 服务与它拉起的 API 仍在运行旧代码：重启 Claude Code 或 Codex 之后，它们才用新地址与直连规则。
- **Windows 上的克隆**：`.gitattributes` 现在让文本文件以 LF 检出。本版之前做的克隆里，此后没有被拉取改动过的文件仍是 CRLF，之后每次拉取改到的文件以 LF 检出，新克隆则全部是 LF。不需要做任何转换：入口桩无论哪种情况都写成不带 CR 的字节。
- **多收一次简报，仅此一次**：跨越更新仍开着的 Claude Code 会话，会随下一条消息多收到一份简报；开着的 Codex 会话会收到它从未收到过的方向记忆；待决事项（E08）可能在当前上下文里再显示一次。数据目录新增 `brief-state/`（每个会话一个小文件，七天未动的文件会被删除），1.17.1 留下的 `start-owed/` 文件读取一次后删除。
- **压缩检查点无需处理**：尚未更新的配置目录会继续请求检查点，从重启后的 API 拿到 404 后照常继续，因为 1.17.1 的 hook 会忽略这个错误。已存的检查点事件保留。
- **agent 模板**：对它切换的每个配置目录，`install.py --update` 删除你没改过的退役模板，保留并点名你改过的，刷新保留的四个模板，并装上四个新模板。请按新名字派工：`code-reviewer`、`security-engineer` 与 `testing-qa-engineer` 改用 `reviewer`；`software-architect` 与 `workflow-architect` 改用 `architect`；`sre` 与 `performance-benchmarker` 改用 `researcher`；`frontend-developer`、`backend-architect`、`technical-writer`、`testing-bug-fixer`、`api-tester`、`engineering-devops-automator`、`git-workflow-master`、`ai-engineer`、`database-optimizer`、`engineering-mcp-builder`、`mobile-developer` 与 `rapid-prototyper` 改用 `builder`；`management-project-manager` 与 `management-tech-lead` 没有接替者。有填充文件的项目在 E33 提示时重新合成。`/os-doctor` 会列出任何更新都不会处理的退役残留，例如从源码安装换到插件之后。
- **API 首次启动**会就地把数据库升到最新：三张新表（泳道用的 `agent_dispatches`，用量分桶用的 `usage_time_buckets` 与 `usage_projection_cursors`）、`agents.session_id` 上的一个索引，以及 `notice_deliveries` 上的 `context_gen` 列，它的四列唯一索引取代原来的三列索引。已有的行不会被改写。Codex 的分桶从那次启动时用量台账的末尾开始投影；更早的用量来自补录。
- **补录可选，可以重复执行**：先运行 `aiteam usage backfill` 预览，再运行 `aiteam usage backfill --apply`，越早越好；在 checkout 里先运行 `python3 scripts/backfill_agent_dispatches.py`，再加 `--apply` 运行一次，把过往会话放上泳道页面。
- **多机同步**：同步的表有变化（派工记录与用量分桶属于会话记录，会上行到中心），所以在两台机器都运行 1.18.0 之前，边缘节点会保持离线。两台都要更新。
- **分支认领从零开始**：1.17.1 记录的认领不会沿用，所以另一个会话正在用的分支，在那个会话再次提交之前处于未认领状态。

### 已知限制

- **从 1.17.1 更新时没有先拉取**只会切换一个配置目录（见升级说明）；其余目录在各自更新之前仍运行 1.17.1 的 hook。
- **Codex 子 agent 会话**仍然收不到方向记忆。
- **上下文大小标注**：不在 auto 模式时，主会话忙碌期间完成的后台子 agent 不会被标注，交付给子 agent 自己的后台 agent 的结果也不会被标注。仅限 Claude Code。
- **Windows 上的会话记录**：没有 `flock`，两个 hook 同时写同一会话的记录时可能丢掉一次更新。表现为重复的简报或迟到的提示；如果丢掉的更新开启了一个新上下文，而该上下文的启动没有送达，简报会缺失到下一个新上下文为止。
- **Windows 上 API 没在跑时**：在那里被拒的连接同样要约 2 秒才报错，所以每个调 API 的 hook 都要多等这么久，而且失败按超时而不是无服务归类：提示里说的是启动简报内容暂时没送到、会在后续补发（E35），而不是 E01 的「服务未启动」及重启办法。
- **Windows 上的 Codex 适配器**：不支持。`install` 以 1 退出，不写任何文件；经管道运行时，它的中文提示进 stderr，显示成 `\uXXXX` 转义（在控制台里显示正常）。
- **没有 `AITEAM_API_URL` 的不完整安装**：hook 载不进 `hook_core.py` 又没设 `AITEAM_API_URL` 时，行为变化里列出的那些 hook 不出声地跳过自己的工作；事件与提示仍发往默认地址。
- **只监听 IPv6 的 API** 在默认地址 `127.0.0.1` 上连不到：请设 `AITEAM_API_URL=http://[::1]:<端口>`。
- **插件与过时的源码安装并存**：两者都装了而源码安装没有更新时，插件的 PostCompact 命令会让位给旧链；如果压缩后的启动 hook 也没有运行，简报要到下一个新上下文才会回来。更新源码安装即可消除。
- **拆除与分支拦截**：文本不在命令行上的脚本（`./cleanup.sh`、`bash -c "$X"`、经管道交给 shell 的脚本）按外部程序处理，其中的删除与提交不受保护；来自 `while read` 或 `mktemp` 的目标无法解析，一律拦下；活着却早已离开某分支的会话会一直持有认领，直到它退出；拦截目前还没有「确认后继续」的选项。
- **合成的项目 agent** 绑定合成它们的 OS 版本：版本不同的协作者会来回重新合成，`--check` 只在同版本的机器之间才有意义。
- **用量分桶**：还没有页面读取它们；没有时间戳的请求不落入任何桶（它仍计入所属 agent；补录会报告有多少条）。
- **卸载的 5 秒等待**假设 Claude Code 在约一秒内重新加载设置，这是用 `claude -p` 实测的结果；从不重新加载设置的会话会一直报告 hook 错误，直到重启。
- **插件不动可编辑安装的包**这件事只在 stderr 上说明，`claude --debug` 可以看到。

## [1.17.1] - 2026-11-18

一个 **patch** 版本，修复在带外部管理标记（PEP 668）的 Python 上安装与更新的问题，涉及 Homebrew Python，以及 Debian 12+ 与 Ubuntu 23.04+ 的系统 Python。在这类解释器上，全新运行 `python3 install.py` 只装上了依赖，`aiteam` 包本身没装，却仍打印「Installation complete!」并以 0 退出；随后 MCP 服务启动失败（`No module named 'aiteam'`），API 也就一直起不来。在这类解释器上更新，pip 对这个包的安装记录、连同 `aiteam` 命令，都停在最初安装的版本；Codex 适配器的 `upgrade` 则停在它的 `pip install -e .` 那一步。之所以定为 patch，是因为改动只在安装器、更新脚本与 Codex 适配器的 upgrade 上，API、MCP 工具、hook 与数据库都与 1.17.0 相同。**hook 与 Codex hook 授信都没有变，不需要重新授信**（见升级说明）。

### 修复

- **在 PEP 668 的 Python 上全新安装**：pip 以「外部管理的环境」为由拒绝 `pip install -e .` 时，安装器会加 `--break-system-packages` 重试一次，与它补装缺失依赖时的做法一样。包会装进 OS 运行所用的 Python：OS 的所有进程共用系统 Python，按设计不用虚拟环境。不是 PEP 668 的失败不重试，并打印 pip 输出的最后一行。
- **安装器按 MCP 服务的加载方式核对包**：在新起的解释器里、工作目录在仓库外、不带 `PYTHONPATH`，`aiteam` 必须能从本仓库的 `src/` 导入，pip 记录的版本也必须是本仓库的版本。否则就从本仓库重装；重装后仍不行，就打印要手动执行的命令。每次更新都会做同样的核对。
- **更新会刷新 pip 的安装记录与 `aiteam` 命令**：安装记录停在旧版本的可编辑安装虽然也会加载新代码，但 `aiteam` 命令以及 `[project.scripts]` 里的其他入口都停在最初安装时的样子；现在会重装。旧版本的更新脚本拉取新代码后，会调用新安装器里的这项核对，所以从 1.17.0 或更早版本更新时就能修好。
- **去掉更新脚本里那句误导的警告**：`install.py --update` 不再让你「仅在依赖有变时」自己重跑 pip，而是核对包与每一项声明的依赖，缺什么补什么。
- **Codex 适配器的 `upgrade` 能越过 PEP 668**：它改为运行 `install.py --package`，不再直接运行 `pip install -e .`，所以拒绝会被重试，并且在运行 `update` 之前核对包。

### 行为变化

- **必需项核对失败时，`python3 install.py` 以退出码 1 结束**，并打印「Installation incomplete」，不再打印「Installation complete!」。运行安装器、依赖退出码 0 的脚本现在会看到这个失败。

### 变更

- **`install.py --package`**：只安装本仓库的 `aiteam` 包及其依赖，并证明它们能导入，不碰任何 Claude Code 配置。Codex 适配器的 `upgrade` 用的就是它。
- **依赖只从 `pyproject.toml` 读取**：删掉安装器里手写的回退依赖清单（它已经比声明少了四个包）；缺失的依赖按 `pyproject.toml` 的声明安装。
- **在 PEP 668 的 Python 上做发版检查**：`scripts/check_pep668_lifecycle.py` 在 Ubuntu 24.04 容器里，以普通用户身份、用系统 `python3`，全新安装一次，再用上一版自带的更新脚本从上一版更新一次。每条路径都要求：安装器退出码为 0，pip 记录的是新版本，按登记的命令启动 MCP 服务能列出工具，它拉起的 API 报新版本号。它已列入发版清单，运行时需要在跑的 Docker 守护进程。

### 升级说明

- **Claude Code 源码安装**：在安装所用的仓库里、`master` 分支上，运行 `git pull --ff-only`，再运行 `python3 install.py --update`。在 PEP 668 的 Python 上，1.17.0 的更新脚本会最后一次打印它原来那句 pip 警告；紧接着的几行会从本仓库重装包，并以 `[OK]` 结尾。如果之前的全新安装导致 MCP 服务起不来，运行 `git pull --ff-only` 后再运行 `python3 install.py` 即可修好。
- **Codex 适配器**：你这次运行的 `upgrade` 仍是 1.17.0 的版本，所以在 PEP 668 的 Python 上，这一次它还会停在 `pip install -e .`。请改为在安装所用的仓库里、`master` 分支上依次运行：`git pull --ff-only`、`python3 install.py --package`、`python3 scripts/codex_adapter.py update`。其他解释器上照常运行 `python3 scripts/codex_adapter.py upgrade` 即可。
- **Claude Code 插件**：按 1.17.0 的方式更新（`claude plugin marketplace update ai-team-os`，然后 `claude plugin update ai-team-os@ai-team-os`，再重启 Claude Code 两次）。
- **别的不用做**：API 与 MCP 服务的代码没有变，重启它们只会让 `/api/health` 报出 1.17.1。hook、`hooks.json` 与 `hook-trust.lock` 都与 1.17.0 相同，数据库也不会被改动。

### 已知限制

- **插件首次启动时的自动安装**碰到 PEP 668 拒绝仍然只会报告，并给出要手动执行的命令，不会重试，因为那一步不是你主动要求的安装。`aiteam` 包导入不了时，SessionStart 的提示仍可能说服务正在启动。

## [1.17.0] - 2026-11-18

一个 **minor** 版本。两台机器现在可以共用一份 AI Team OS 记录：可选的多机同步默认关闭，开启后一台机器做中心、另一台做边缘，在任一台上写下的项目、任务、memo、记忆、报告、频道、会议与简报两台都能看到，链路断开期间的写入在恢复后补发。对 AI Team OS 的反馈可以从会话直达 GitHub，只有你在客户端自己的确认框里点了 Accept 才会发出。登记 Claude Code 配置目录之后，你在里面写的指令、记忆、skill 等文件会逐版本备份在本机。`channel_wait` 单次调用最长可以挂两小时。之所以定为 minor 而不是 patch，是因为这些都是新功能：多机同步及其 `python3 -m aiteam.sync` 命令、反馈直达 GitHub（四个 MCP 工具与 `/os-feedback`）、工作流资产备份（四个 MCP 工具与一个 Dashboard 页面），以及三条提示（E30-E32）。**部分行为有变化（见行为变化）。hook 与 Codex hook 授信都没有变化，不需要重新授信；更新后请重启 API 和所有开着的 Claude Code 与 Codex 会话**（见升级说明）。

### 新增

- **多机同步（可选，默认关闭）**：一台机器作为中心运行，另一台作为边缘。共享记录（项目与阶段、任务与 memo、记忆、报告、频道、会议、简报、定时唤醒与生态档案）一律经中心写入：边缘把每次写入转发给中心，中心恰好执行一次，边缘至多等一秒，让本机副本追上之后再应答。连不上中心时，边缘在本机执行这次写入、记入队列，链路恢复后按顺序重放；边缘落后超过中心 90 天的变更日志时，从快照整份重建副本。会话记录（团队、agent、事件、活动、工作流运行与用量观测）归会话所在的那台机器，由边缘上行到中心，所以中心的 Dashboard 能看到两台机器：事件、工作流、agent 与项目会话带来源徽章，顶栏有来源机器筛选，套餐用量页列出另一台机器最新的额度。每台机器只治理、编号自己的会话，派生用量也只按自己的会话计算；定时唤醒在它的会话所在的机器上执行。并发修改按固定规则合并：任务状态只前进（completed 优先，其次 failed、running、blocked、pending），其他字段归后写者，会议参与者取并集，每个输掉的值都保留在冲突清单里（`GET /api/sync/conflicts`），可以逐条翻转，也可以整批以某台机器为准。必须在线的写入（删除、生态档案、应用记忆整理、保存套餐锚点）在边缘离线时返回 HTTP 503。在你启用之前，机器按单机运行：不记来源、不捕获变更，行为与以前完全一样。
- **启用同步**：步骤都在 `python3 -m aiteam.sync` 里，凡是会改动东西的命令，不加 `--apply` 时只预演。前提：两台机器运行同一版本的 AI Team OS（握手核对同步协议、`PRAGMA user_version` 与同步表，中心版本不同时边缘保持离线）；每台机器都读得到自己的硬件标识；中心的 API 留在 127.0.0.1:8000，边缘经一条由你自己维持的 SSH 本地转发连到它（边缘默认的 `center_url` 是 `http://127.0.0.1:18000`）；两台从同一份基线数据库开始。切换时先停掉两台的 API：用 `check-baseline` 比对两个数据库，把边缘的数据库复制到中心覆盖它（或者合并两库，见下文），在中心运行 `enable --role center --name NAME`，在边缘运行 `enable --role edge --name NAME`，然后先启动中心、再启动边缘。`status` 显示节点状态，`leave` 让数据库退回单机，`repin` 让边缘认下新的或恢复过的中心，`compare`、`orphans` 与 `resend-session` 用于核对与修复，`update-center` 经 SSH 更新中心。`enable` 在数据库旁写 `node.json`，绑定本机硬件；数据库自己也记着它属于哪个节点：`node.json` 缺失或损坏时，机器保留原身份、同步暂停（E31），数据库被拷到另一台机器时以临时来源记录、不同步。不要在机器之间复制 `node.json`。
- **用 launchd 保活中心的 API（macOS）**：`python3 scripts/install_center_launchd.py` 安装一个 launchd 任务，登录时拉起中心的 API，进程退出就重新拉起；它不做任何调度。只有本机 `node.json` 声明为中心角色且在本机核对通过时才肯安装，不加 `--apply` 时只预演，`--remove` 卸载。安装与更新 AI Team OS 都不会启用它。
- **切换前合并两个数据库**：两台机器各自在同一份数据库的副本上继续写过时，`python3 scripts/merge_forked_dbs.py --edge EDGE.db --center CENTER.db --center-node-file node.json --out-dir OUT` 把它们合并成两个节点共同起步的那份基线；先在中心运行 `enable --role center`，因为 `--apply` 从中心的 `node.json` 读取节点 id。两库的 `PRAGMA user_version` 或 schema 不同、任一库已经参与同步，或者两边各有一行占着同一个唯一值（例如同一项目根、同一队名）时，它都会中止。会话记录取并集，两边都改过的行整行取会话最后运行的那台机器的版本；共享记录取并集，并按同步本身的规则逐字段合并；中心的 Codex 用量观测排在边缘之后重新编号。每个输掉的值与每个删除判定都列在 `report.json` 与 `summary.txt` 里。默认只预演，产物放在 `OUT/preview` 下。加 `--apply` 时，先把两份输入以只读方式归档，附 sha256 与清单，再从归档读取合并，写出 `OUT/merged-<sha>-<sha>.db`。输入从不被写入，被杀掉的运行不会留下写到一半的结果，对同一组输入再运行一次会直接给出已完成的结果。
- **反馈直达 GitHub 上的维护者**：把 AI Team OS 的问题或想法告诉助手（或在 Claude Code 里运行 `/os-feedback`），它会起草 bug 报告，发到公开仓库成为 Issue，或者起草想法，发到该仓库 Discussions 的 Ideas。`feedback_draft` 先清理文本（见安全），按仓库自己的表单排版，返回将要发出的原文、内容哈希，以及至多五条相似的 issue 与讨论；由你选择新开、作为评论补充到其中一条，或者不发。草稿 30 分钟后过期，改动文本中的任何一处都会生成新草稿。随后 `feedback_submit` 在客户端自己的确认框里问你，框里列出去处、标题与哈希、只读全文页的链接和原文：点 Accept 立即发出，点 Decline 什么都不发。确认框被取消、5 分钟无人应答，或者客户端不提供确认框时，什么都不发，改为给你一个预填好的 GitHub 网页，由你自己提交（文本长到放不进链接时，给一个本机文件供你粘贴）。帖子优先经你本机已登录、能发帖的 `gh` 发出；否则经 OS 的 GitHub App「AI Team OS Feedback」，用你此前给过的授权，或者在第二个确认框里当场授权，到 github.com/login/device 输入授权码（见安全）；客户端不提供确认框时，以预填网页的方式交给你。已经发出的文本，不论是本机发的，还是按隐藏标记查到的、由另一台机器发的，都不会再发一次；发送超时的不会重试，而是到 GitHub 上查找；每台机器 24 小时内至多发 5 条。安全问题不公开发布（给你私密报告链接），使用疑问给你 Q&A 链接。`feedback_account` 显示反馈走哪条路、以谁的身份，`feedback_list` 列出已经提交的反馈。每个帖子末尾有一行说明它由 AI agent 起草、经你确认，另有一个带草稿 id 与内容哈希的隐藏标记。
- **工作流资产备份（Claude Code，macOS）**：登记一个 Claude Code 配置目录之后（在会话里说「登记工作流备份」，它会调用 `asset_root_enroll`），AI Team OS 在本机保存你在里面写的东西的各个版本：全局指令、`loop.md`、项目记忆、skill、agent、命令、hook 脚本、hook 注册、MCP 定义与插件清单。登录凭据、缓存与会话状态从不读取；AI Team OS 自己安装的文件跳过，除非你改过它们，改过的作为修改过的模板保存。登记时立即备份一次，之后在 Write、Edit、MultiEdit 与 NotebookEdit 工具每次写文件时，以及在会话边界（开始、停止、结束与压缩前后）备份；同一目录至多每 30 秒比对一次，除非自上次比对以来在该目录的会话里运行过 shell 命令。每份内容按 SHA-256 只存一次，以 zlib 压缩，放在 OS 数据目录下的 `asset-store/`；历史版本从不清理，超过 2 GB 时「工作流资产」页给出警告。超过 5 MB 的文件、符号链接、读不了的文件与疑似密钥都会被跳过并列出（E30）；只有你本人的原话才能放行疑似密钥或排除文件（`asset_scan_resolve`，留审计）。`asset_backup_status` 显示哪些已备份、哪些没有，`asset_backup_run` 立即比对，只读的「工作流资产」页（`/assets`）显示同样的内容。登记目录之前什么都不运行；没有登记目录时，每个 hook 事件只多一次判空。hook 脚本没有改动：备份借用 API 本来就收到的事件。
- **三条提示（E30-E32）**：`asset_backup_attention`（只在 Claude Code 中出现：工作流备份跳过了哪些文件及原因、配置目录或数据目录不在了，或者备份在同步边缘上暂停）、`sync_identity_refused`（本机的同步身份没有核对通过：给出原因，并说明本机是保留登记身份、同步暂停，以临时来源记录，还是按单机运行；在修好之前每次会话启动与每次发言都显示）与 `feedback_intro`（每台机器上每个宿主一次，在首次全新启动的会话里：有关 AI Team OS 的问题与想法可以直接从会话发出；在 `AITEAM_TOOLSETS=default` 或只读档下不显示，也绝不挤掉同级别的其他提示，例如新版本提示）。
- **清单**：126 个 MCP 工具，分布在 20 个模块（`asset_backup_status`、`asset_root_enroll`、`asset_backup_run`、`asset_scan_resolve`、`feedback_draft`、`feedback_submit`、`feedback_account`、`feedback_list`，分属新的工具组 `assets` 与 `feedback`，两者都不在 `default` 里）；274 个 REST 端点（`/api/sync` 下 14 个、`/api/feedback` 下 11 个、`/api/assets` 下 4 个，另有 `GET /api/account-usage/other-nodes`、`PUT /api/account-usage/{account_key}/plan-anchor` 与 `GET /api/task-wall/waiting-user`）；25 个 Dashboard 页面（新增的是「工作流资产」）；33 条仓库机检。I31 要求每条 API 路由标注自己的同步面，I32 核对每张同步表都带着变更触发器与来源列，I33 守住工作流备份的三条规矩：OS 自己的文件由 `plugin/` 推导，拒绝表里的样例从不被备份，备份没有定时器与后台任务。

### 行为变化

- **任务看板的统计与列表包含子任务**：项目墙的 `stats`、摘要（最近动静、近 7 天趋势、最优先与卡住列表）、完成列表与开场简报都包含子任务，每个任务计一次；过去它们只统计顶层任务。子任务是一张独立的卡片，按自己的状态、期限与优先级排序、筛选和分页，卡片上方有「父任务」链接；父任务卡片保留子任务进度。`task_list_project` 与 `GET /api/projects/{id}/task-wall` 返回子任务行，带 `parent_id` 与 `parent_title`。
- **提示卡片：「已完成」与「不用」取代「忽略」**：在待处理页，action 类提示的卡片提供「已完成」，点了即清除（条件再次出现时会回来）；未登记目录的询问（E07）提供「不用」，即不登记该目录，与终端提示行里的答法同词。卡片上不再有永久生效的「忽略」（`notice_dismiss` 仍在），「忽略 24 小时」改为「暂缓 24 小时」，横幅上也一样。

### 变更

- **`channel_wait` 单次调用最长挂两小时**：`timeout_seconds` 上限从 300 提到 7200，等消息的空闲会话只占一次工具调用，不再每次短等待到期就唤醒一轮模型。默认值仍是 45 秒。客户端的工具超时必须大于 `timeout_seconds + 4 * io_timeout_seconds + 5`（见升级说明）。
- **等你决定的任务跨项目列出**：待处理页的「等用户决定的任务」默认列出全部项目，每行标出所属项目（不属于任何项目的标「未归属项目」），也可以只看一个项目；条数与侧栏角标一致。它读取新增的 `GET /api/task-wall/waiting-user`（可选 `project_id`），与角标、任务墙摘要按同一判据构造，任务编辑后随之刷新。
- **缺价模型在套餐面板上点名**：本周期有价格表不认识的模型的用量时，Codex 套餐用量面板列出这些模型及其请求数，并说明这部分没有计入金额、预计可用量偏低；已知部分照常累计。估算结果带上 `unpriced_models` 与 `unpriced_request_count`。
- **`os_health_check` 报告同步状态**：新增的 `sync` 一节给出本机的角色与链路、队列、孤儿写入与待你处理的冲突，只在需要人处理时报红；单机就是 ok。
- **GitHub 表单**：公开仓库的 bug 表单先问发生了什么、如何复现，再问版本、安装方式、环境与 `/os-doctor` 输出；新想法引导到 Discussions 的 Ideas，它与 Q&A 各有自己的表单；PR 模板重写；另有一个 workflow 给反馈工具提交的报告补上 bug 标签，因为没有推送权限的人经 API 发来的标签会被 GitHub 丢掉。这些在发布到 GitHub 之后生效。

### 修复

- **Codex 套餐估算卡在 $0**：「预计套餐可用量（美元）」可能长时间显示 $0，而已使用百分比照常增长。每 30 秒一轮的采样会把近期改动过的每个 Codex 日志从头整份重读，长会话让读取量超过 512 MiB 的预算，整轮作废。估算现在读取用量记录器本来就在记的台账，只消费上次位置之后记下的事实（每轮至多 5,000 条，剩下的下一轮接着消费），迟到的事实只计一次，被改写或分叉复制的日志不会重复计入。台账读不出时，这一轮失败、不写入任何东西，下一轮接着同一区间继续。
- **用量记录器在超长行之后丢失上下文**：超过 1 MB 的 Codex 日志行（压缩后的历史、大段工具输出）会清空记录器的上下文，同一文件后面的事实因此丢掉会话、模型与提供方，无法计价。现在这类行按类型识别，只有与归属有关的类型才重置上下文。已经记下的事实不会重读。
- **Codex 桌面版更新后的额度监控**：这次更新挪走了桌面版自带的 Codex 可执行文件，而额度采样只认一个位置，从此持续失败（手动采样返回 HTTP 503）。现在按下列顺序取第一个找到的可执行文件：设置了 `AITEAM_CODEX_BINARY` 时只用它（必须是绝对路径），桌面版在 /Applications 与 ~/Applications 下的新旧两种布局（macOS），Codex home 下的独立安装，然后是在 `PATH` 加上 Homebrew、/usr/local/bin、~/.local/bin、~/bin 与 Nix profile 之后查找 `codex`。在 macOS 以外，独立安装或 `PATH` 上的 Codex 不再需要设置这个变量。什么都找不到时，报错会列出查过的位置。子进程显式拿到解析好的 Codex home，未登录时提示运行 `codex login`。
- **待处理页的提示列表与角标一致**：列表、侧栏角标与总览计数改用同一判据（`GET /api/notices?status=waiting`）：频道点名（E10）这类状态行不再列在这里，暂缓中的提示要到暂缓期满才回到列表。
- **频道点名（E10）读完即清**：推进已读水位（`channel_read_ack`）时，会重新核对该读者在该项目里开着的点名提示：全部读完即清除，读了一部分就更新条数。过去它要等同一宿主、同一项目的下一次发言才会清。

### 安全

- **反馈文本在你看到之前先经过检查**：草稿（标题、正文与诊断信息）依次经过：(1) 工作流备份的密钥扫描，任一命中就拒绝起草，没有放行的办法，因为去处是公开仓库；拒绝说明会写出规则、字段与行号，从不写出命中的文本；(2) 改写，各项改写数在预览里列出：本项目、已注册的项目根、Claude Code 配置目录、Codex home 与 OS 数据目录换成占位符，任何家目录路径换成 `~`，邮箱换成 `<email>`，本机的主机名与登录名换成 `<host>` 与 `<user>`，`Bearer`、`Basic` 或 `Token` 之后形似凭据的字符串，以及 URL 里的用户名、密码、查询值和形似密钥的路径段都会打码；(3) 你自己的私有术语词表，即 OS 数据目录下的 `feedback-private-terms.txt`（一行一个词，至多 500 条），命中任何一个词就拒绝起草，词表本身从不发出。最终文本还会再扫描一遍。短于三个字符或属于常见词的登录名与主机名不改写，而是在预览里点名，残留的绝对路径同样如此。诊断信息只取白名单：AI Team OS 版本、安装方式、宿主及其版本（取自客户端握手信息）与平台。
- **发布要你本人点 Accept**：发布端点只接受客户端确认框给出的确认，agent 无法代答，而且只认给你看过的那个内容哈希；发出的文本从 API 取回，从不取自 agent。只读全文页（`GET /api/feedback/drafts/{id}/view`）显示转义后的原文，以内容安全策略（CSP）禁止一切脚本与表单，读取时不改动任何东西。
- **反馈用的 GitHub App 全貌**：只有你的 `gh` 发不了帖时才会用到「AI Team OS Feedback」。它只安装在公开的 AI Team OS 仓库上，只能读写该仓库的 issue 与讨论；所以经你授权后，OS 能做的只是在那里搜索、以你的身份发 issue、讨论与评论（GitHub 会标明经由该 App 发出），别的都做不了。授权走 GitHub 的设备流程，只用 App 公开的 client ID，任何地方都没有 client secret。GitHub 签发的用户令牌有效期 8 小时；OS 在到期前约五分钟用只能使用一次的 refresh token（有效期 6 个月）换新，换新失败或 GitHub 拒绝该令牌时删除保存的这一对。存放位置：macOS 钥匙串（经 `/usr/bin/security` 写入，密钥走标准输入，从不出现在命令行上）；Linux 上有会话总线时经 `secret-tool` 存入 Secret Service；其他情况存为 OS 数据目录下的 `feedback/github-token.json`（文件 0600，目录 0700）。令牌，以及你所输入的授权码背后的设备码，从不出现在日志、反馈台账、事件、HTTP 返回与 MCP 返回里。要登出，调用 `feedback_account` 并传 `action="sign_out"`（或 `DELETE /api/feedback/github/account`）：它删除本机保存的授权，并返回在 GitHub 上撤销授权的页面 https://github.com/settings/apps/authorizations。
- **工作流备份把密钥挡在外面**：疑似密钥不保存；放行绑定到那一份确切的内容（之后再改会重新扫描），排除绑定到路径。`settings.json` 只保留 `hooks` 段，并去掉 OS 自己的条目；全局配置文件只保留 `mcpServers`，丢弃 `env` 与 `headers` 的值。MCP 与 hook 定义里，敏感参数的值、`Bearer` 或 `Basic` 之后的凭据、URL 里的用户名、密码与查询值，以及形似密钥的路径段都换成 `<redacted>`，之后整条再扫描一遍；插件清单去掉本机路径与 URL 凭据。符号链接一律不跟随。只能登记 AI Team OS 认得的 Claude Code 配置目录（本会话的、API 自己的，或者它安装过的）。备份存储只有你本人可读（目录 0700、文件 0600），也从不创建数据目录。
- **同步路由信任回环接口**：`/api/sync` 下的路由没有自己的认证，依靠的是 API 只监听 127.0.0.1。让中心的 API 只绑定在那里，边缘只经 SSH 本地转发访问它，不要把它的端口暴露到任何网络上。

### 升级说明

- **产品内提示**：只要 API 能访问 GitHub API，v1.16.0 的会话就会显示新版提示和对应安装方式的命令。
- **Claude Code 源码安装**：在安装所在的 checkout 里，确认位于 `master`，运行 `git pull --ff-only`，再运行 `python3 install.py --update`；它同时装上 `/os-feedback`。
- **Claude Code 插件**：运行 `claude plugin marketplace update ai-team-os`，再运行 `claude plugin update ai-team-os@ai-team-os`，然后重启两次 Claude Code：第一次启动会升级 Python 包并提示「Upgraded to v1.17.0 (was v1.16.0). Restart Claude Code to apply」，第二次替换旧版 API。
- **Codex 适配器**：在安装所在的 checkout 里，确认位于 `master`，运行 `python3 scripts/codex_adapter.py upgrade`（它会拉取代码、重装包并运行 `update`），然后按 `status` 对 API 的报告处理，做法见[方式 C](README.zh-CN.md#方式-ccodex-适配器生命周期)。
- **hook 与 Codex hook 授信都没有变化**：本版没有改动任何 hook 脚本，`hooks.json` 与 `hook-trust.lock` 与 v1.16.0 相同（I17b：保持授信 9 条，新增待授信 0 条，已摘除 0 条，无槽位复用），不需要重新授信。
- **重启 API 与所有开着的会话**：重启后的 Claude Code 会话连上时，MCP 自启会替换旧版 API；也可以让 Claude 调用 `os_restart_api`。重开所有 Claude Code 与 Codex 会话：八个新的 MCP 工具与 `channel_wait` 的新上限只在新的 MCP 会话里生效。
- **API 首次启动**会就地把数据库升到最新：新建 21 张表（12 张是同步自用的簿记表，8 张属于工作流备份，1 张是反馈台账），给 44 张已有的表加上 `origin_node` 列（已有的行留空，从不回填），装上 161 个变更捕获触发器与一个视图。这些都不改写已有的行，所以无论库多大都很快，而且可以重复执行：每次启动都比对已存的触发器 SQL，只改动不同的部分。单机上触发器什么都不记，数据库不会因此变大。同一次启动还会给已有的 Codex 用量观测一次性编号并补齐查询列，约 28 万行需要几秒；已存的套餐统计摘要会在首次读取时重建一次。
- **Codex 套餐估算重新建立基线**：更新后的第一次采样建立新的零点，从第二次采样起重新累计；当前周期已经累计的金额保留。
- **长时间的 `channel_wait` 需要更长的客户端超时**：把客户端的工具超时设得大于 `timeout_seconds + 4 * io_timeout_seconds + 5`，也就是在 `io_timeout_seconds` 取默认值 10 时，等两小时要超过 7245 秒。Codex 在其配置的 `[mcp_servers.ai-team-os]` 下设置 `tool_timeout_sec`；Codex 文档写明的默认值是 60 秒。
- **`AITEAM_TOOLSETS=default`**：`assets` 与 `feedback` 两个工具组不在 default 档里；要用这些工具，把它们加进去（例如 `AITEAM_TOOLSETS=default,feedback`）并重开会话。没有设置 `AITEAM_TOOLSETS` 时，所有工具照旧全部注册。
- **多机同步在更新时什么都不用做**：在你运行 `enable` 之前，每台机器都保持单机。启用之前，先把两台机器都更新到 v1.17.0。

### 已知限制

- **多机同步刚刚推出**：它是在一个中心加一个边缘的配置下验证的。冲突只能经 REST 处理（`/api/sync/conflicts`），还没有对应的 MCP 工具与 Dashboard 页面，也没有在线或离线状态提示。边缘的 Dashboard 只显示本机的会话，因为会话面的读取不转发到中心。会话行属于会话所在的机器：在中心上修改边缘的团队或 agent 不会转移归属，以边缘的版本为准。其他机器的额度只显示最新一次快照。在 macOS 以外，普通用户通常读到的是会随磁盘镜像一起复制的硬件标识（Linux 的 `/etc/machine-id`、Windows 的 `MachineGuid`），所以在那里防拷贝只防得住拷贝文件，防不住克隆整台机器。工作流备份在边缘上暂停。
- **合并是双向的**：没有共同祖先可比，只有一边改过的字段可能输给另一边时间更晚的行；每一处这样的情形都列在报告里，两份输入也都留在归档中。
- **工作流备份**：只支持 macOS 与 Claude Code 配置目录（Codex home 留待后续），还没有恢复命令，历史版本从不清理。
- **反馈**：密钥扫描逐行进行，拆在两行里的凭据扫不出来；你读预览是最后一道检查。还需要 App 授权的草稿无法先查找相似帖子。
- **Codex 套餐估算**：它依赖用量记录器在运行，新的用量要晚几轮才进入估算。

## [1.16.0] - 2026-10-27

一个 **minor** 版本。AI Team OS 不再假定 Claude Code 在 `~/.claude`、Codex 在 `~/.codex`：数据搬进它自己的目录 `~/.aiteam`，所有路径都跟随 `CLAUDE_CONFIG_DIR` 与 `CODEX_HOME`。由你发起的更新只在七道安全检查全部通过后才迁移已有数据，否则原地沿用并给出提示。Codex 计价新增 Ultrafast 档位，Claude Code 发起的 `codex exec` 会连同所请求的档位一起记录，项目页列出每个已记录的会话，以及能追溯到它的运行中任务。之所以定为 minor 而不是 patch，是因为这些都是新功能：独立的数据目录及其受保护的迁移、`aiteam paths`、五条数据目录提示（E25-E29）与 Ultrafast 计价。**部分行为有变化（见行为变化）。更新可能会迁移数据目录，所以更新前请先关掉其他 Claude Code 与 Codex 会话。Codex hook 授信没有变化；更新后请重启 API 和所有开着的 Claude Code 与 Codex 会话**（见升级说明）。

### 新增

- **OS 数据有了自己的目录**：数据库、API 端口文件、日志与安装记录放在 `~/.aiteam`，设置了 `AITEAM_DATA_DIR` 时放在它指向的目录，不再放在 Claude Code 配置目录里。旧位置的数据在被更新迁走之前照常在原处使用（见升级说明）。三类目录的说明见[数据与配置放在哪](README.zh-CN.md#数据与配置放在哪)。
- **受保护的数据迁移**：`python3 install.py --update`、`python3 scripts/update.py` 与 `python3 scripts/codex_adapter.py update`（`upgrade` 会运行它）在刷新装机面之前，把数据从旧位置迁出。七道检查依次进行，任一不过数据就留在原处：(1) 旧目录正是在用的那个，且其数据库可读；(2) 拿到 `MIGRATING` 锁；(3) 将被重新拉起的 API 跑的是本 checkout 的代码，且按命令行认出的运行中 API 已经停下；(4) 没有进程打开着数据库；(5) 预写日志 checkpoint 到零字节；(6) 同一磁盘上直接改名，跨磁盘则复制并做 sha256 校验，复制后再查一次有没有进程持库；(7) API 在新目录上重启，报告的任务数与 `user_version` 必须一致，否则回滚。之后旧位置成为指向新目录的符号链接，别处仍在运行的旧版代码访问到的还是同一个数据库。迁移进行期间，会话暂不连 OS 服务，MCP 自启、`os_restart_api` 与 `aiteam up` 都不会拉起 API。`python3 -m aiteam.data_dir_migration`（在 checkout 里也可用 `python3 scripts/migrate_data_dir.py`）手动执行同样的检查：默认只预演，`--apply` 迁移，`--rollback` 迁回。
- **`aiteam paths`**（也可写作 `python3 -m aiteam.paths`）以 JSON 打印当前 shell 解析到的位置：数据目录及其模式、Claude Code 配置目录及其中的 settings 与全局配置文件、hook 链由谁安装、安装记录与 Codex home。`--api` 另外询问运行中的 API 用的是哪个数据目录；`--locate` 另外查找留在别处的数据库，例如被整体搬走的配置目录里的那份。`/os-doctor` 现在调用它。`GET /api/health` 返回 `data_dir`、`data_dir_mode` 与 `cc_config_dir`，带 `?task_count=1` 时另外返回任务数。
- **五条数据目录提示（E25-E29）**：`data_dir_missing`（没有数据目录，服务因此不启动；提示写明查过哪些位置，也不会新建空库）、`data_dir_conflict`（有两个数据库，或 `AITEAM_DATA_DIR` 指向的目录里没有数据库）、`data_dir_split`（本会话与运行中的 API 解析到不同的数据目录）、`data_dir_legacy`（数据仍在旧位置，附上没有迁移的原因与迁移方法）与 `data_dir_migrating`（正在迁移）。`data_dir_conflict` 与 `data_dir_split` 只在 Claude Code 中出现。
- **安装到指定的 Claude Code 配置目录**：`install.py` 安装到运行它的 shell 所用的配置目录（设置了 `CLAUDE_CONFIG_DIR` 时用它），`--config-dir PATH` 可另选一个；目录不存在就拒绝，从不新建。有多套配置目录时，每套各运行一次。MCP 登记在该目录的会话实际读取的全局配置文件里。每次安装都在 hook 副本旁写一份归属记录 `.chain-owner.json`，并在数据目录的 `installs.json` 里登记一条。
- **一个 API 服务多套配置目录**：会话把自己的配置目录告诉 API（MCP 发送 `X-CC-Config-Dir`，hook 上报它，每个 hook 事件的 `transcript_path` 也能推出它），API 到该会话自己的目录里读取它的 transcript、登记信息与插件状态。含 `..` 的路径一律拒绝。
- **Codex Ultrafast 计价**：价格表升到 `openai-2026-10-22`（21 个模型、92 条记录）。新增 `gpt-6-astra` 与 `gpt-6.1-sol` 的 Ultrafast 短上下文与长上下文费率，并按官方价格表重新核对了这两款模型的 Standard、Fast、Flex 与 Batch 费率。价格表还记下了官方的套餐倍率：Fast（套餐内用量 2.5、购买额度 2）与 Ultrafast（8 与 6）；它们只用于说明套餐规则，不参与报价，也不参与额度预测。用量页与外部执行页都展示新档位。
- **从 Codex 自己的设置识别首轮档位**：Codex 只在首轮开始后紧接着写下的设置初始化记录里给出该线程首轮档位时，用量读取器现在会把它绑定到这一轮。之后的设置、其他线程、显式 null 与未知模型一律不绑定。
- **Codex 启动记录**：Claude Code 会话经 Bash 运行 `codex exec` 时，OS 把启动方式以及所请求的档位、模型与推理强度存进新表 `codex_exec_launches`，从不保存命令、prompt 或凭据。一条记录只在有确切证据时才绑定到它的原生 Codex 线程：JSON 事件流，或是输入取自 `/dev/null`、写入绝对路径输出文件的原生启动头。后台、重定向、动态参数与一条命令里多次启动的情形，以及只看到完成或失败、没有启动前记录的情形，都保持未绑定并显示原因。`aiteam codex-exec` 现在也从它包装的参数里记下所请求的档位、模型与推理强度。对已绑定的新建 `exec` 的首轮，若 Codex 日志里没有档位，套餐计价采用所请求的档位；这类样本标为 `launch_requested` 并算作不完整，因为请求的档位不能证明实际服务的档位。用量页列出这些记录（`GET /api/external-execs/launch-observations`）。
- **项目页的会话**：「当前工作会话」列出有新鲜工作证据的会话，「其他会话记录」保留空闲、离线与状态未知的会话；每个会话都显示首次记录时间、最近活动，以及其状态的依据（宿主运行状态、已登记状态、活动记录、Codex 会话事件，或仅有会话身份记录）。忙碌状态没有新鲜活动佐证时显示「状态未确认」。一个会话的「已关联运行任务」只计入经负责 agent 的确切 id、或经任务所属团队的归属会话追溯到它的任务，会话没有记录当前任务时也照此计算；其余任务计为「未归属会话的运行任务」。摘要保留全部在线会话，另加最近活跃的 20 个其他会话，并给出 `session_count`（全部已记录会话）与 `sessions_truncated`。
- **HTTP 接口支持任务短 ID**：任务路由（状态、更新、完成、子任务、memo、执行轨迹、回放、what-if、诊断、对比、watchdog 核验）接受至少 8 位的 UUID 前缀，只在请求所属的已注册项目内解析；前缀有歧义时返回 HTTP 409，并列出至多 20 个候选。完整 UUID 的行为不变。
- **套餐用量面板显示价格核验情况**：在「价格版本与缺价明细」下，最新本机采样里的每个型号都显示实际采用的费率是 30 天内核验过、已经较久、没有可用的核验日期，还是缺价；任何一项需要关注时出现「需核对价格」标记。它只覆盖最新的本机采样，不改动任何金额。
- **未读 hook 的调用审计**：两个宿主的未读消息 hook 把每次调用的白名单元数据（事件、原因代码、输出长度）写到 `~/.local/state/ai-team-os/<cc|codex>/unread-invocations.jsonl`（设置了 `$XDG_STATE_HOME` 时写在它下面），从而能把调用失败与「查过、没有未读」区分开。日志在写入时就地轮换，到 5 MB 换新，保留上一代；`scripts/uninstall.py --purge-data` 会删除它。
- **`os_health_check` 报告 MCP 工具面**：新增的 `mcp_tool_surface` 一节，把本服务器的工具目录与它按工具组和只读设置应当注册的工具相比对，列出缺少与多出的名字。它看不到宿主实际暴露了哪些工具。
- **清单**：118 个 MCP 工具、242 个 REST 端点（新增的是 `GET /api/external-execs/launch-observations`）、30 条仓库机检。I28 把 Codex 已安装的 hook 副本与仓库比对（只警告；严格版是 `scripts/check_codex_installed_hooks.py`，`/os-doctor` 在 checkout 里也会运行它），I29 保证 Dashboard 英文文案里没有 em dash，I30 保证宿主与数据目录的路径只在 `hook_core.py` 里拼写。

### 行为变化

- **运行期从不创建数据目录**：hook、MCP 与 API 只查找它。没有数据目录时，API 拒绝启动，会话启动时显示 `data_dir_missing` 并列出查过的位置，而不是让服务起在一个新的空库上。只有 `install.py`、`scripts/update.py`、`codex_adapter.py install` 与插件的首次运行会创建它，而且只在哪里都没有数据时才创建；显式给出的 `AITEAM_DATA_DIR` 或 `AITEAM_DB_PATH` 仍可被创建。读不了的旧库会被报告为不可读，绝不会被一个新目录遮住。
- **不再从工作目录拷库**：过去 API 在启动目录里发现 `aiteam.db`、而数据目录里数据很少或没有时，会把它拷进数据目录。这一拷贝已移除。
- **没有归属记录的 hook 链不再被当作插件安装**：主链残留提示（E06）、残留清理器、安装方式判定与已安装副本检查都读 `.chain-owner.json`。在有这份记录之前装的链，本版仍按数据目录里的旧标记判定（有 `install_path.txt` 即源码安装，否则看 `main-chain.json`）；什么都说明不了时，归属记为未知，E06 不出。
- **`scripts/uninstall.py --purge-data` 先展示、再确认、必要时拒绝**：它先打印数据目录的路径、模式、总大小与 `user_version`，只有你输入 `delete` 才删除。目标里没有可读的 OS 数据库，或找到了两个数据库时，它拒绝执行。
- **未知的 Codex 档位记为未计价**：价格表不认识的档位，无论出现在报价请求还是 Codex 日志里，都按原样保留并返回未计价；不再被拒绝或当作无效请求丢弃，也不套用其他档位的价格。`POST /api/pricing/quote` 接受不超过 256 个字符的任意档位文本。
- **「等你处理」只认结构化等待**：横幅、侧栏角标与总览卡计入 `waiting_on` 类型为 `user` 的未完成任务（含子任务），不再计入带 `requires-user-decision` 标签的任务。
- **REST 写入需要项目上下文**（见安全）：`POST /api/memories`（`scope=project`）与 `POST /api/ecosystem/profiles`。
- **Agent 排行改为分页**：`GET /api/analytics/agent-productivity` 默认返回 20 行（`limit` 至多 100，另有 `offset`），并返回整个范围的 `total` 与 `total_activities`；过去它返回全部 agent。
- **项目摘要**：MCP `project_summary` 不再包含会话历史列表。`GET /api/projects/{id}/summary` 中，`session_count` 统计的是已记录会话，不再是 transcript 文件数；会话的 `in_flight_tasks` 只计入追溯到该会话的任务（过去计入该会话所在各团队的全部运行中任务）。

### 变更

- **路径全面跟随 `CLAUDE_CONFIG_DIR` 与 `CODEX_HOME`**：hook、API、安装器、卸载器、Codex 适配器与斜杠命令都经同一个解析器得到 Claude Code 配置目录、Codex home 与数据目录。在 macOS 与 Linux 上，hook 命令写成 `${CLAUDE_CONFIG_DIR:-$HOME/.claude}/hooks/ai-team-os/...`，配置目录整体搬走、再用变量指过去之后，仍运行它自己的那份副本；Windows 上保持绝对路径。hook 按本会话的配置目录判断是否让位给插件。`/os-watcher` 不再把开关写进旧目录，压缩前保存的日志移入数据目录。
- **宿主版本不一致提示（E15）覆盖源码安装**：过去只判断插件装法的 Claude Code 一侧；现在源码安装报告其登记的 checkout 的版本（项目版本与包版本必须一致），提示给出该装法的更新步骤。
- **套餐估算面板只显示金额**：金额下只留一行「API 等值估算，非现金余额」，没有金额时这一行也不出。不再展示按假定档位或日志档位计价的请求数；API 仍照常返回这些数。
- **待处理页**：只读的「最近拦截」分组已移除；即时防护与事件留档不变。
- **Codex 用量回采**：现在能得出 `codex_parser_rejected:<原因码>`（解析器拒测了这份 rollout）与 `codex_rollout_not_found`（按线程 id 在 sessions 与归档里都找不到原件，行上也没有登记路径）两种结论。未归因抽屉把两者都列在「需要排查」下，并说明该查什么；两者都不表示零用量。`no_usage_lines` 结论还会登记实际读到的 rollout 路径，含归档。计划格式升为 4。
- **报告使用本地日期**：生态周报与健康报告按本地日期命名，时间附带时区缩写与数字偏移；工具加载轮换按本地自然日计跨天数。
- **安装器**：包检查在新起的解释器里逐个 import，收尾步骤不再要求手动启动 API（由 MCP 拉起），并写明 Dashboard 开发服务器的实际地址 `http://localhost:5174`，API 也已允许该地址的跨域请求。
- **打包**：sdist 不再收入本地环境、缓存与构建产物，构建后端固定为 `hatchling>=1.32,<2`。
- **`codex_adapter.py status`** 分开报告文件存在数与哈希一致数。

### 修复

- **自定义的 Claude Code 配置目录**：设置了 `CLAUDE_CONFIG_DIR` 时，hook 会新建空的数据目录，API 起在空库上；安装器把 MCP 登记到这些会话读不到的全局配置文件里；源码安装被报告为插件已卸载（E06）。三者都已修复；没有读取 `CODEX_HOME` 的几处 Codex 路径现在也遵从它。
- **Codex Leader 的最后一轮会被测量**（v1.15.1 已知限制）：Codex Leader 与子 agent 的 Stop 事件不再受 30 秒采集节流的限制。每次 Stop 先存一份快照，等待一秒，若 rollout 在此期间有变化就再读一次。
- **`gpt-6.1-sol` 没有价格**：它的请求在套餐可用量估算里按 0 计入。价格表现在收录了它的 Standard、Fast、Flex 与 Batch 费率；Ultrafast 是本版稍后加入的（见新增）。
- **`aiteam codex-exec` 带 `--ephemeral` 时**现在会在 stderr 提示：Codex 不为这次执行留会话日志，它的用量只在回执里，进不了用量页和 `/usage`。示例去掉了 `--ephemeral`，后台运行改用 `< /dev/null`，后台运行只需要关闭 stdin。
- **工作流 agent**：最终进度报告里没有 token 值时，不再抹掉实时的上下文读数（显式的 0 仍然计入）；状态为 `error` 或 `failed` 的 agent 显示为失败，`start` 或 `progress` 显示为工作中，不再退回显示为已完成或离线。
- **压缩后的恢复说明**：在飞 agent 的上下文占比被放大了 100 倍显示（14.7% 显示为 1470%）。现在显示存下的百分比，上下文窗口未知时不显示。
- **提示横幅**：「另有 N 项」不再把顶部那一条已经代表的事项算进去，例如一条待决汇总行背后的多条简报。
- **插件已移除或停用、API 仍在运行**：会话启动时先显示 E06，再做任何 API 调用，不出 Leader 简报，也不再引导使用已经不在的工具；移除之前欠下的简报不会补发。另一个市场遗留的停用 `ai-team-os@*` 键，不再压过一份已安装且启用的副本；残留清理器不再把 `hook_delivery.py` 当作来路不明的文件。
- **`/clear` 或压缩时 API 响应慢**：能确认 API 进程仍在监听时，会话启动显示「服务正在启动」，并享有与新会话相同的有限宽限期，而不是显示「服务未运行」。
- **Leader 简报里的 `/loop` 指引**指向当前安装里实际存在的维护说明，不再一律指向 `~/.claude/loop.md`。
- **未注册目录里的 HTTP MCP**：`project_create` 与 `dismiss_project_registration` 现在可以在那里使用；过去每个工具都要求目录已注册为项目。

### 安全

- **调试日志**：访问日志行保留方法、路径与状态码，去掉查询串，因为搜索文本与参数可能涉及隐私；格式不认识的行替换为占位文本。
- **项目记忆的写入绑定到请求**：`scope=project` 的 `POST /api/memories` 只写进按请求的项目或目录上下文解析出的桶。显式给出别的项目的 `scope_id` 返回 HTTP 403，新增与 `supersedes` 置换都一样；两种上下文都没有的请求返回 422；`confirm_shared_scope` 也不授予跨项目写权限。MCP `memory_add` 从未暴露 `scope_id`。`POST /api/ecosystem/profiles` 现在要求 `X-Project-Id`（缺少时返回 HTTP 400）。
- **HTTP MCP 的工作目录**：按真实路径解析，并且必须存在；项目根必须是绝对路径，按真实路径比较，符号链接或字面上的上级目录都不能认领无关的目录。
- **API 启动环境**：`CODEX_SESSION_ID` 加入从 API 环境中移除的拉起方会话变量。

### 升级说明

- **产品内提示**：只要 API 能访问 GitHub API，v1.15.2 的会话就会显示新版提示和对应安装方式的命令。
- **更新前先关掉其他会话**：更新可能会迁移数据目录，迁移要停掉 API，并要求数据库没有被打开。请先关掉其他 Claude Code 与 Codex 会话。
- **数据去哪里**：`~/.claude/data/ai-team-os` 里的数据只在你运行 `python3 install.py --update`、`python3 scripts/update.py` 或 `python3 scripts/codex_adapter.py update`（或会运行它的 `upgrade`）时迁到 `~/.aiteam`，而且只在「新增」所列的七道检查全部通过之后。设置了 `AITEAM_DATA_DIR` 时使用该目录，什么都不迁移。任一检查不过就什么都不迁移：数据在原处照常可用，下次会话启动时显示 `data_dir_legacy`，附上原因代码与手动迁移的命令；下一次更新会再试。迁移之后，旧位置是指向新目录的符号链接。`--no-migrate-data` 让这一次更新保留数据原位。
- **不要带 `--offline`**，除非本 checkout 的包已经装好：迁移会核对它重新拉起的 API 跑的是本 checkout 的代码，不是就以 `code_mismatch` 停下。
- **插件装法从不自动迁移**：会话启动时不能停掉其他会话可能正在使用的服务。数据在旧位置照常可用，`data_dir_legacy` 提示给出两种迁移入口：对 Claude 说「迁移 OS 数据」（它会先预演各道检查，经你确认后才执行），或关掉其他会话后在终端运行 `python3 -m aiteam.data_dir_migration --apply`。
- **自定义配置目录**：`install.py --update` 把已有的绝对路径 hook 条目改写为 `${CLAUDE_CONFIG_DIR:-$HOME/.claude}/...` 形式（macOS 与 Linux），并写入归属记录。要装到别的目录，传 `--config-dir PATH`；有多套目录时，每套各运行一次。`aiteam paths` 显示一个 shell 解析到的位置。
- **Claude Code 源码安装**：在安装所在的 checkout 里，确认位于 `master`，运行 `git pull --ff-only`，再运行 `python3 install.py --update`。先拉取，才会运行本版的更新程序：v1.15.2 的更新程序不迁移数据。
- **Claude Code 插件**：运行 `claude plugin marketplace update ai-team-os`，再运行 `claude plugin update ai-team-os@ai-team-os`，然后重启两次 Claude Code：第一次启动会升级 Python 包并提示「Upgraded to v1.16.0 (was v1.15.2). Restart Claude Code to apply」，第二次替换旧版 API。
- **Codex 适配器**：在安装所在的 checkout 里，确认位于 `master`，运行 `python3 scripts/codex_adapter.py upgrade`（它会拉取代码、重装包并运行 `update`），然后按 `status` 对 API 的报告处理，做法见[方式 C](README.zh-CN.md#方式-ccodex-适配器生命周期)。两个宿主都用时，先更新 Claude Code；Codex 更新时会发现数据已经迁好。
- **Codex hook 授信没有变化**：`hooks.json` 与 `hook-trust.lock` 与 v1.15.2 相同（I17b：保持授信 9 条，新增待授信 0 条，无槽位复用），不需要重新授信。变的只是脚本内容；重开 Codex 会话即可加载。
- **重启 API 与所有开着的会话**：重启后的 Claude Code 会话连上时，MCP 自启会替换旧版 API；也可以让 Claude 调用 `os_restart_api`。重开所有 Claude Code 与 Codex 会话：更新前启动的 MCP 服务器仍持有旧代码与旧路径。
- **API 首次启动**会建一张表 `codex_exec_launches`；已有的行不会被改写。已存的套餐统计摘要会在首次读取时按已保存的样本重建一次，期间套餐用量页可能提示正在重建。
- **默认启动模型归属于 API 的配置目录**：设置页与 `model_config_set` 读写的是 API 自己的 Claude Code 配置目录里的 `settings.json`，编辑 agent 模板也写进它的 `agents/`。有多套配置目录时，每个会话看到的都是启动 API 的那套目录的默认模型。
- **历史用量不重新计价**：已经按假定档位计价的请求保留原来存下的金额；Ultrafast 费率、首轮设置与启动证据只作用于新的样本。
- **Codex 回采计划**：保存过的计划请重新生成；格式 3 的计划会被拒绝。

### 已知限制

- **Windows**：hook 命令保持绝对路径。迁移在 Windows 上无法核对运行中 API 的命令行，所以 API 运行时不会迁移；建不了符号链接时，旧位置变成一个放着 `MOVED-TO` 说明的目录。
- **启动证据**只用于给精确绑定的新建 `exec` 的首轮计价。请求的档位从不证明实际服务的档位，所以这类样本保持不完整，未绑定的记录不参与计价。
- **Codex Stop**：Stop 一秒后的第二次读取覆盖常见的延迟写入，覆盖不了任意延迟的写入；关停时被取消的最后一次 Stop 不保证被测量。
- **会话状态**：transcript 是否新鲜只是活动的证据，不能证明宿主正在工作或已经结束，所以空闲、离线与状态未知的会话都留在「其他会话记录」里。

## [1.15.2] - 2026-10-10

一个 **patch** 版本。任务墙变得管得起来：任务有了真实的父子关系、完成后解锁下游的依赖、明确的等待、可清空的字段、版本检查与原子批量创建。需显式使用的 `aiteam codex-exec` 为外部的 `codex exec` 保留最小用量回执，包括不留 rollout 的 `--ephemeral`。v1.15.1 的两条已知限制都已修复：新库带上 UTC 时钟标记，Codex 用量回采因此能在新库上运行；`aiteam attribution repair` 让每种装法都能修正升级前存下的行。之所以定为 patch 而不是 minor，是一项裁定：任务墙的改动扩展的是既有的任务工具与端点，外部执行账本是一条不用就不产生任何变化的显式命令，其余是收掉 v1.15.1 的限制。**任务工具有部分行为变化（见行为变化）。hook 与 Codex hook 授信都没有变化；更新后请重启 API 和所有开着的 Claude Code 与 Codex 会话**（见升级说明）。

### 新增

- **日常入口支持任务关系与状态**：`task_create`、`task_run`、`task_update`（及对应的 HTTP 路由）接受同项目的 `parent_id`（子任务只有一层）、`depends_on`、明确的 `waiting_on`（等某个用户或某个 agent，并写明原因）、`status_note` 与 `expected_revision`。自指、成环、跨项目、孙任务、往已完成的父任务下新挂子任务，一律以 HTTP 400 拒绝，什么都不写入。阻塞的任务记下原因：`dependency`、`manual` 或 `waiting`；最后一个依赖完成时只解除依赖阻塞，任务转为 pending，从不被自动开始。每次有效更新都递增 revision；`expected_revision` 过期时返回 HTTP 409，并带上 `current_revision` 与 `current_task`。写工具接受 `fields="compact"`，返回精简回执，仍保留真实状态、关系、revision、警告与错误。管理字段存在 config 的独立键里，冻结的旧 `config.memo` 原样保留。
- **任务墙与简报呈现结构**：父卡显示直属子任务进度（已完成 / 总数）、最近一条进展 memo、状态说明，以及正在等用户的子任务；简报列出这些子任务及其父任务。运行中任务的执行者全部停止时，卡片显示 `executor_stopped` 提示，任务状态不变。项目墙的统计只算顶层任务，团队墙的统计算本队全部任务，两者分开标注；状态筛选只作用于父卡，子任务不再被一起滤掉。
- **Dashboard 编辑任务**：任务编辑器可改周期、负责人、状态说明、依赖与等待；父子完成流程（有未关子任务时完成父任务会被拒绝并列出它们）；冲突处理：遇到 409 时，弹窗显示另一会话的值，保留你的输入，只覆盖你改过的字段。写入警告在弹窗关闭后仍留在页面上。
- **原子批量创建**：MCP `task_create_batch` 与 `POST /api/projects/{id}/tasks/batch` 在一个事务里创建 1 到 100 个任务。任务之间用本批的 `@key` 互相引用；同一个幂等键配同样的内容重放时返回原结果，内容不同返回 409。新表 `task_create_batches` 保存这些回执。
- **外部 Codex 执行的回执**（需显式使用）：`aiteam codex-exec run -- <codex exec 的参数>` 在启动 Codex 之前先把这次执行记进私有的本地账本（默认 `$CODEX_HOME/data/ai-team-os/external-exec.db`，目录 700、文件 600），强制原生 `--json`，把 JSONL 流原样透传到 stdout，保留真实的退出码。它保存标识、显式给出的项目与任务、时间、状态与白名单内的 token 计数；从不保存 prompt、代码、工具输出、原始错误正文与完整 stdout，账号、provider、model 与 tier 没有观测到就保持未知。API 不可用时照常执行，之后由 `aiteam codex-exec replay` 幂等上传。项目或任务不对，在 Codex 启动前就拒绝（退出 64）；已经执行、但关联不成立的，隔离保存并留下原请求的 id；执行结束后封存回执集合。中断这条命令时，冻结并强停已识别的执行进程，同时保护共享的 OS API 与归属不明的进程；每次强制中断都标记 `process_cleanup_unverified`，拿不到原生结果时保持未知（CLI 退出 75）。服务端是新表 `external_exec_invocations` 与 `/api/external-execs` 下的 8 个路由；用量页列出各次执行，回执分页查看。已有的直接 `codex exec` 调用不会被拦截。详见 `src/aiteam/data/USAGE.external-exec.md`。
- **只读的用量对账**：MCP `usage_reconciliation` 与 `GET /api/external-execs/reconciliation` 比对已保存的 journal、agent 登记与外部回执，分来源报告分母、采样范围、截断与缺口（MCP：每个来源至多 500 条、每桶至多 3 例、不超过 16 KB；HTTP 的桶每页至多 50 条）。Codex 子 agent 按自己的线程身份比对。外部回执从不计入套餐估值，也不与同线程的 rollout 用量相加。对账不调用任何模型。
- **`aiteam attribution repair`**（也可写作 `python3 -m aiteam attribution repair`）：插件与源码装法都能用它修正升级前存下的用量行。它补上空着的 `harness`，把 resume 空壳与重复的 Leader 行标为排除，把已结束、没有一次计费调用的行标为无法测量，判据与归因页相同；只填四列里空着的格，从不删行。默认只预览；`--apply` 先核对时钟标记，在数据库旁边整库备份（`attribution-repair/` 目录下），写 journal，然后在一个事务里写入，读过的任何一行变了就整体回滚；`--undo <journal>` 撤回。库没有时钟标记时，每一行按 UTC 与本机时区两种读法各判一次，只写两种读法一致的结论。
- **清单**：118 个 MCP 工具、18 个模块（新增 `task_create_batch`、`usage_reconciliation`），241 个 REST 端点，27 条仓库机检。新增的机检 I27 保证 `src/` 与 `plugin/` 里不出现指代仓库所有者的内部称谓。

### 行为变化

- **空值现在表示清空任务字段**：`task_update` 把省略的参数视为不改，把空字符串视为清空描述、结果、负责人与状态说明；`tags=[]` 与 `depends_on=[]` 清空列表，`parent_id=""` 解除父子，`waiting_on={}` 结束等待。空的标题、状态、优先级与周期一律拒绝（HTTP 路由过去会存下空标题）。过去用空字符串表示「不改」的调用方，升级后要改为省略这些参数；更新前就已启动的 Claude Code 或 Codex 会话，在重开之前看到的仍是旧的工具说明。
- **完成可能被拒绝**：经 `task_update`、`PUT /api/tasks/{id}` 或 `PUT /api/tasks/{id}/complete` 完成任务时，只要还有未关的子任务（failed 的子任务也算未关）、未完成的依赖或未解除的明确等待，就返回 HTTP 409，并在响应里列出它们（`open_subtasks`、`blocked_by`、`waiting_on`）。子任务全部完成时，父任务也从不被自动完成。
- **`PUT /api/tasks/{id}` 把状态改为 completed 时现在会发出 `task.completed`**，并在同一事务里解锁下游任务，与 complete 路由相同。重复完成时保留首次的完成时间，不再覆盖。
- **显式的 `running` 可能被拒绝**：创建或更新任务时显式请求 running，只要依赖或明确等待还没解决，就返回 HTTP 409。没有显式状态的 `auto_start` 不再强行置为 running：带 `auto_start` 的 `task_create` 在依赖未完成时返回推导出的 blocked 状态（过去会无条件置为 running）。
- **团队任务要用关系须先绑定项目**：团队没有绑定项目时，带 `parent_id` 或 `depends_on` 的 `task_run`（`POST /api/teams/{id}/tasks/run`）返回 HTTP 400（过去这里接受依赖）。
- **显式的 `blocked` 现在表示人工阻塞**，依赖完成不再把它解开。
- **MCP 任务写入的错误是结构化的**：`detail` 是解析后的对象，`current_revision`、`current_task`、`open_subtasks` 等冲突字段放在顶层，调用方不必再解析一段 JSON 字符串。

### 变更

- **新库带上 UTC 时钟标记**：`init_db` 从零建出的库，在建表的同一事务里写入 `PRAGMA user_version = 20260728`，并发首启只写一次，建到一半崩溃留下的是空文件。已有的库，不论 `user_version` 是多少，都不补标记。在 UTC 宿主上、或库里根本没有时间值时，`scripts/migrate_timestamps_utc.py --apply` 现在会写标记，不再停在「无需平移」；它会写明前提（值是由本机时钟写入的）与反证的盲区。已带标记的库，dry-run 不再提议任何位移。
- **Codex 用量回采**：`scripts/backfill_codex_usage.py` 接受 `user_version` 为 0 或 20260728 的库，其余值拒绝；计划里记下实际的值与放行理由，计划格式升为 3，旧计划会被拒绝。计划被拒时只打印一行原因、以退出码 3 结束，不再抛 traceback。

### 修复

- **任务完成是一个事务**：每条完成路径上，子任务与依赖检查、下游解锁与审计事件一起提交。MCP 的普通 `completed` 更新现在会解锁下游任务；重复调用 `PUT /api/tasks/{id}/complete` 会补上下游解锁，不再提前返回。完成时间未知的历史已完成任务，完成时间仍保持未知。
- **运行中的任务保持原状态**：无关的编辑不再把运行中的任务降成 blocked；启动失败的请求不再回报 running。给运行中的任务新增有冲突的依赖会被明确拒绝。
- **周期可以编辑**；等用户的任务即便是子任务，也会出现在简报里。
- **Codex 用量回采能在新装的库上运行**（v1.15.1 已知限制）：过去它拒绝一切没有 UTC 时钟标记的库，新装的库全在其中。
- **升级前存下的行可以修正**（v1.15.1 已知限制）：`aiteam attribution repair` 取代了原本唯一能给它们打标的私有维护脚本。

### 升级说明

- **产品内提示**：只要 API 能访问 GitHub API，v1.15.1 的会话就会显示新版提示和对应安装方式的命令。
- **Claude Code 源码安装**：在安装所在的 checkout 里，确认位于 `master`，运行 `git pull --ff-only`，再运行 `python3 install.py --update`，然后重启所有开着的 Claude Code 会话。MCP 自启会替换旧版 API；也可以在重启后的会话里让 Claude 调用 `os_restart_api`。
- **Claude Code 插件**：运行 `claude plugin marketplace update ai-team-os`，再运行 `claude plugin update ai-team-os@ai-team-os`，然后重启两次 Claude Code：第一次启动会升级 Python 包并提示「Upgraded to v1.15.2 (was v1.15.1). Restart Claude Code to apply」，第二次替换旧版 API。
- **Codex 适配器**：在安装所在的 checkout 里，确认位于 `master`，运行 `git pull --ff-only`，再运行 `python3 scripts/codex_runtime.py stop --api-url http://127.0.0.1:<端口> --runtime-dir "$HOME/.codex/ai-team-os/runtime"`，接着用同样两个参数运行 `python3 scripts/codex_runtime.py ensure` 拉起新版 API，然后运行 `python3 scripts/codex_adapter.py upgrade`，最后重开 Codex。按这个顺序每一步都返回 0。没有 API 在运行时执行 `upgrade`，更新照样完成，但它最后的检查连不上 API，会以非零状态退出。如果 API 与 Claude Code 共用，则通过 Claude Code 重启它。
- **重开所有 Claude Code 与 Codex 会话**：新的任务参数、`task_create_batch` 与 `usage_reconciliation` 只出现在新的 MCP 会话里；也只有重开后的会话才知道空字符串现在表示清空。
- **hook 没有变化**：`install.py --update` 写入的 hook 文件与原来相同；Codex 的 hook 副本、`hooks.json` 与 `hook-trust.lock` 与 v1.15.1 相同（新增待授信 0 条，无槽位复用）。不需要重新授信。
- **须重启 API 才会加载新代码**。首次启动会建两张表：`task_create_batches` 与 `external_exec_invocations`；已有的行不会被改写，已有的库保持原来的 `user_version`。只有从零建出的库才带 UTC 时钟标记。
- **需显式使用的工具**：`aiteam codex-exec` 只记录经它启动的执行；要留回执，就把调用方改为经它调用，并注意它往 stdout 写的是原生 JSONL，原来读纯文本的调用方要改为读取消息事件。`aiteam attribution repair` 不运行就什么都不做：先预览，再加 `--apply`；每次 apply 都会在数据库旁边留一份整库备份，不再需要时请自行删除。
- **Codex 回采计划**：保存过的计划请重新生成；格式 2 的计划会被拒绝。

### 已知限制

- 本版不含：关键路径计算、派工时自动建子任务、交卷后自动进入待验收、有类型的引用、旧 `parent:` 与 `blocked-by:` 标签的迁移、MCP 侧的已完成任务分页、批量更新。子任务只有一层，父任务须显式完成，不做后台轮询。
- **外部执行**：进程监督只在 macOS 上实测，Linux 与 Windows 未验证。监督进程自己被强杀，或适配器在监督进程退出之后、记下最终状态之前死掉，这次执行可能停在 `running`，已提交的回执保留；目前还没有持久化的终态确认。Codex 0.162.1 不报告 turn id，所以每次真实执行都会带一条 `missing_turn_id` 诊断。服务端采信客户端声明的用量证据。本版之前的 ephemeral 执行没有留下任何证据，无法恢复。
- 用量回采脚本仍需源码安装（插件装法不带 `scripts/`）；`aiteam attribution repair` 每种装法都有。
- v1.11.1 到 v1.15.1 之间建的库按 UTC 存，`user_version` 却是 0，代码分不出它与更早的本机墙钟库，所以不补标记；恢复脚本对 0 仍按本机墙钟换算。
- v1.15.1 遗留、仍未解决的：会话变量名单按 Claude Code 2.1.285 核对；会话在 30 秒内结束时，Codex Leader 的最后一轮不会被强制测量；侧栏展开时，窗口较窄的情况下覆盖率矩阵会横向滚动。

### 验证边界

- 发版树在 macOS 上、按本机时区的检查：全量测试（单元与集成）**7,961 通过 / 8 跳过**，1 个失败：一条 hook 入库用例的时序竞争（它在所等的事件落账之前就读了计数），在本树与 v1.15.1 上单独运行都通过；另跑一轮串行集成测试，**576 通过 / 3 跳过**；**前端测试 148 个通过**。27 条仓库机检通过 26 条；I10 比对 ORM 与本机数据库，在本机 API 以本版重启、建出两张新表之前保持红色（I16 仍是占位警告）。两份 Dashboard 产物与重新构建的结果逐字节相同，wheel 与 sdist 都能构建。
- **需求验收**：任务墙与外部执行由另一方经真实 MCP 工具、HTTP 与无头浏览器对着隔离 API 独立重做，29 项中 28 项通过、1 项部分通过（即上面 `task_list_project` 的说明），真实 Codex 请求共 3 次。直接跑 `codex exec --ephemeral` 不留 rollout，OS 里也查不到；同样的请求经 `aiteam codex-exec` 运行，被记账、能对账，API 宕机后补传恰好确认一次。
- **生命周期验收**在隔离的用户目录里进行：Claude Code 源码装法与插件装法（Python 包由插件自己的启动 hook 从 Git 安装）的新装与从 v1.15.1 升级，以及 Codex 适配器从 v1.15.1 升级。新库的 `user_version` 为 20260728；升级的库保持 0，多出两张表，已有的行全部保留；按生产库 schema 建的库由 54 张表变为 56 张，标记不变。每种装法下 MCP 都列出 118 个工具，新的任务语义跨请求成立，`aiteam attribution repair` 能运行（在升级的库上补上、再撤回了一格空着的 harness），`aiteam codex-exec run --help` 可用，API 停机时用替身跑的 `codex exec` 在补传时确认一次、再补传不重复。hook、`hooks.json` 与 Codex 授信锁逐字节不变。
- **未覆盖**：Windows 与 Linux；`claude plugin` 命令本身（安装与更新改为把插件放进 Claude Code 的缓存目录、运行它的启动 hook 来复现）；MCP 自启替换运行中的 API，本版没有改动这部分，v1.15.1 已验证；生命周期验收中的真实 Codex（由需求验收覆盖）。

## [1.15.1] - 2026-10-09

一个 **patch** 版本，内容是治理、观测与缺陷修复。用量归因页显示修正后的数字，Codex 的用量改从 Codex 自己的会话文件读取；`claude` 加 `/resume` 不再留下空壳 Leader 行；API 不再继承拉起它的会话的凭据与身份。之所以是 patch 而不是 minor，是因为这里没有用户能指认的新子系统：Codex 采集填的是归因页本来就有的列，补测挂在既有的 reaper 循环上，环境剔除加固的是既有的拉起路径。**hook 与 Codex hook 授信都没有变化；更新后请重启 API 和所有开着的 Claude Code 会话**（见升级说明）。

### 新增

- **Codex 用量改从 Codex 自己的会话文件读取**：Codex 的 Leader 行与子 agent 行现在和 Claude Code 行一样有四层用量，从 `$CODEX_HOME/sessions` 与 `archived_sessions`（默认 `~/.codex`）下的 rollout 文件逐次调用读出。每个请求只计一次；reasoning token 作为 output 的子集单独保存，从不与之相加；Codex 没有记录的字段存为空，不记成 0。解析在 Codex agent 开始或结束时放到子进程里进行（Leader 的结束事件最多每 30 秒一次），受大小、文件数与时间上限约束；过时的结果不会覆盖更新的测量，也不会覆盖期间被重新绑定的行。
- **Codex 用量回采**：`scripts/backfill_codex_usage.py` 为未测的 Codex 行生成计划，不写任何东西；`--apply` 只写核对过的计划，要求新的备份与 journal，在一个事务里完成，计划之后有任何一行变化就整体回滚。见已知限制：它目前只在带 UTC 时钟标记的库上运行。
- **Claude Code 子 agent 的第二次测量**：既有的 reaper 循环会给最近 30 天内已离线的子 agent 补测：结束事件一直没来的（workflow 被 kill、会话中断），或测量与宿主最后一次写入撞车的，在安静满 30 分钟后补测。解析放在子进程里分批进行，批次有上限，API 保持响应。没有新增定时器或守护进程。

### 变更

- **用量归因页显示修正后的数字**：
  - 被标记为不是真实派工或会话的行（resume 留下的空壳、同一份 transcript 的重复 Leader 行）不计入本页的任何统计，也不计入 `os_health_check`，矩阵下方有一行说明排除了多少条。行永远不删。本版没有附带写这种标记的工具（见已知限制），所以大多数安装上不会出现这一行。
  - 未归因的行按原因分开：仍在运行（busy，或 30 分钟内有活动；从不把中途值定为已测）、transcript 已归档（可救）、只有 API 错误、首个回复前就结束、宿主暂无用量解析器（现在只指 Claude Code 与 Codex 以外的宿主）。只有「尚未跑过采集」表示现在回采就能补上。
  - 本地生成的 `<synthetic>` 行（限流、服务端错误）不再计为调用；只有这类行的 transcript 算作「未测」，从不算「测得 0」。
  - agent -> workflow 这一跳只数 workflow 派工，每一跳都按宿主分开计算，Codex 行不再混进 Claude Code 的分母。
  - 矩阵说明文字有中英两种语言，不再带内部编号；方法标注区分 Claude Code transcript、Codex rollout 与两者混合。
  - 单次实测 Codex 行时改用 rollout 解析器，「没有用量事件」「找不到」「拒测」分别报告；Codex 没有记录的缓存写入值显示为一条短横，不显示为 0。
- **Claude Code hook 建出的行标为 `harness=claude-code`**，覆盖率矩阵因此分成 Claude Code、Codex 与未标注三桶。升级前存下的 Claude Code 行 harness 仍为空。
- **`ai-team-os-serve`（PyPI 入口）改为以子进程拉起 API**，与 `python -m aiteam.mcp.server` 的做法相同，不再在 MCP 进程里运行 API。
- **README 截图**在演示库上重拍，每种语言 11 张，新增任务看板、统一检索、待处理页与 Codex 套餐用量。

### 安全

- **API 不再继承拉起它的会话的收件凭据与身份**：经 MCP 自启、`os_restart_api`、Codex runtime helper、`codex_adapter.py start`、`aiteam up` 或 PyPI 入口起的 API，原先都带着拉起它的那个 Claude Code 会话的收件 socket 与 token、会话 id 与会话标记、项目目录，从 Codex 起的还带着线程 id。持有这枚 token 的进程能以该会话子进程的身份往它的收件箱投递。现在每条拉起路径传的都是剔除了这些变量的环境，API 在导入时也会清掉自己环境里的这些变量；`PATH`、`HOME`、`AITEAM_*`、`CLAUDE_CONFIG_DIR`、`CLAUDE_PLUGIN_ROOT` 等配置保留。唤醒与 `fleet_dispatch` 拉起的 Claude Code 进程不再带拉起者的会话标记，项目目录总是设为目标目录。随之而来：API 的诊断记录不再标拉起者的会话 id；不带项目目录的 agent 模板核对不再读取拉起者项目里的 `.claude/agents`。新增仓库机检 I26，保证每条拉起路径都用剔除后的环境。

### 修复

- **`claude` 加 `/resume` 不再留下空壳 Leader 行与容器队**：打开空对话的会话（`startup` 或 `/clear`）改为在第一次有动作时才建 Leader 行，不再在 SessionStart 时建。resume、fork 与压缩照旧当场建；在任何工具 hook 之前就被打断的会话，如果有 transcript，会在 SessionEnd 时补建。
- **MCP 调用跟随被续上的对话**：`claude --resume` 之后，MCP 一直发送启动时的一次性会话 id，于是 Leader 的 memo 与任务边落在空壳行上，子 agent 的边一条都建不出来，`context_resolve` 还可能挑中空壳容器队。MCP 现在从 Claude Code 自己的进程登记里读当前会话 id，登记不可用时才退回环境变量。
- **会话容器清理保留带出边的成员行**：只要有一个成员行是 agent 边（如 `worked_on`）的起点，整支容器队就不清理，agent -> task 的归因不会悬空。成员行带排除标记的队同样保留。
- **子 agent 用量采集**：读不出用量行时也照样记下 transcript 路径；上下文水位的尾窗按块向前扩，最多读到 4 MB，不再止于 64 KB；SubagentStop 会再次解析，直到文件安静满 1 秒，解析之后才落盘的最后一次写入不再漏掉。
- **未归因抽屉**：点矩阵某一行的「N 未归因」，显示的就是那一条路径与宿主；之前点哪一行都显示 Codex 那一桶。`/api/usage/unattributed` 新增 `harness` 过滤。
- **覆盖率矩阵的说明文字不再溢出、盖住数字列。**
- **Dashboard 下拉框显示所选项的文字**，不再显示 `__all__` 或项目 id；workflow 的 agent 状态显示为失败、启动中、进行中，不再显示原始值 `error`、`start`、`progress`。
- **容器队被关掉的 Codex Leader 会回到原行原队**：被心跳置为 offline、或被 API 重启置为 waiting 的 Codex Leader，一旦空闲的容器队被 reaper 关掉，就失去了恢复资格，之后原生线程再有活动，它仍停在 offline，容器队停在 completed，Dashboard 上看不到这个 Leader。现在 reaper 关这种队时会留下与 Leader 绑定的恢复标记，线程下一次有活动就在原行原队复活。人工关掉的队保持关闭，其 Leader 置为 offline；人工把 Leader 置为 busy，reaper 会重新打开它的队。升级前就已卡住的 Leader 不会被自动修复；用 `agent_update_status` 把它置为 busy，reaper 就会重新打开它的队。

### 升级说明

- **产品内提示**：只要 API 能访问 GitHub API，v1.15.0 的会话就会显示新版提示和对应安装方式的命令。
- **Claude Code 源码安装**：在安装所在的 checkout 里，确认位于 `master`，运行 `git pull --ff-only`，再运行 `python3 install.py --update`，然后重启所有开着的 Claude Code 会话。MCP 自启会替换旧版 API（实测约 2 秒）；也可以在重启后的会话里让 Claude 调用 `os_restart_api`。
- **重启所有开着的 Claude Code 会话，不只一个**：更新前就已启动的 MCP server 仍是旧的拉起代码，它拉起或重启的 API 在初始环境里仍带着该会话的凭据。
- **Claude Code 插件**：运行 `claude plugin marketplace update ai-team-os`，再运行 `claude plugin update ai-team-os@ai-team-os`，然后重启两次 Claude Code：第一次启动会升级 Python 包并提示「Upgraded to v1.15.1 (was v1.15.0). Restart Claude Code to apply」，第二次替换旧版 API。
- **Codex 适配器**：在安装所在的 checkout 里，确认位于 `master`，运行 `git pull --ff-only`，再运行 `python3 scripts/codex_runtime.py stop --api-url http://127.0.0.1:<端口> --runtime-dir "$HOME/.codex/ai-team-os/runtime"`，然后运行 `python3 scripts/codex_adapter.py upgrade`，最后重开 Codex；helper 会按需拉起新版 API。按新版提示直接先跑 `upgrade` 也能把所有东西更新好，但旧 API 还在运行时，它会在最后报告运行中的 API 源码已变化并以非零状态退出；按上面的命令停掉 runtime 后重开 Codex 即可。如果 API 与 Claude Code 共用，则通过 Claude Code 重启它。
- **hook 没有变化**：`install.py --update` 写入的 hook 文件与原来相同；Codex 的 hook 副本、`hooks.json` 与 `hook-trust.lock` 与 v1.15.0 相同（新增待授信 0 条，无槽位复用）。不需要重新授信。
- **须重启 API 才会加载新代码**。首次启动会给 `agents` 加三列（`attribution_exclusion`、`attribution_exclusion_of`、`usage_unmeasurable`）；没有新表或新索引，已有的行不会被改写。
- **升级前的行不会被改写**（本版修正不了的那些见已知限制）。缺用量的 Claude Code 子 agent 在安静满 30 分钟后会被自动补测；源码安装可以用 `python3 scripts/backfill_token_usage.py`（默认只预览）回采 Claude Code 行。升级时仍在运行的 Codex 线程，会在下一次开始或结束时被测到。

### 已知限制

- **`scripts/backfill_codex_usage.py` 只在带 UTC 时钟标记的库上运行**：它目前要求 `PRAGMA user_version = 20260728`，只有经 1.11.1 的时间戳迁移脚本转换过的库才是这个值。其余的库，包括所有新装建出的库，都会以「未知时钟制式」被拒绝、不生成计划；下一个补丁版修复。Codex 行的实时采集不受影响。回采脚本需要源码安装：插件与 PyPI 安装不带 `scripts/`。
- **升级前的行没有公开的修正途径**：本版不提供给升级前存下的行打标或重新标注的公开途径。早先 resume 留下的空壳 Leader 行、同一份 transcript 的重复 Leader 行、harness 为空的 Claude Code 行都保持原样，落在「未标注 harness」桶、「从未登记 transcript 路径」等分类里；其中带边的空壳行从本版起会被清理保留。
- **会话变量名单按 Claude Code 2.1.285 核对**：之后的 Claude Code 新增的会话变量，在名单更新之前不会被剔除。
- **Codex 用量**：会话在 30 秒窗口内结束时，Codex Leader 的最后一轮不会被强制测量；约 1% 的旧格式 Codex 线程会被整线程拒测；被解析器拒测的行仍显示为「尚未跑过采集」。
- 侧栏展开时，视口窄于约 840 px（中文）或 950 px（英文），覆盖率矩阵仍会横向滚动，但不再叠压。

### 验证边界

- 发版树在 macOS 上、按本机时区的检查：**单元测试 6,957 通过 / 5 跳过**，**集成测试 475 通过 / 3 跳过**（跳过项是可选路径与需显式提供的原生 Codex 二进制），**前端测试 143 个通过**，26 条仓库机检全部通过（I16 仍是占位警告）。两份 Dashboard 产物与重新构建的结果逐字节相同，wheel 与 sdist 都能构建。
- **生命周期验收**在隔离的用户目录里进行：Claude Code 源码、Claude Code 插件与 Codex 适配器三种装法的新装与从 v1.15.0 升级。每张表的行都保留，`agents` 的三列自动补齐；经 MCP 自启、插件、Codex helper 或 `codex_adapter.py start` 拉起的 API，13 个预置的会话变量一个都没有带上（v1.15.0 全部带着）。这次实测了 MCP 自启替换旧版 API 的路径，用的是沙箱端口。
- **未覆盖**：Windows 与 Linux；需要登录的真实交互会话与 Codex 的 hook 审阅对话框；7 天的容器清理，改为在副本上用缩短的保留期跑。

## [1.15.0] - 2026-09-30

一个 **minor** 版本，围绕一个新子系统：统一用户提示出口。OS 需要你知道或动手的事，统一记在一本中英双语账本里，每个宿主只提示自己那一侧的安装。v1.14.0 之后的 35 个提交还让 hook 投递可观测、文本在写入时检查、记忆整理有了边界、三处计算不再冻住 API，任务墙也有了一份共用的摘要。**v1.14.0 没有新版检查，这份说明是本版唯一的通知；Codex 用户需手动更新一次适配器**（见升级说明）。

### 新增

- **统一用户提示**：24 条中英双语提示（服务挂了或正在启动、安装进度、新版可用、装机副本落后、待决事项、信道点名、拦截等）存在账本里，经 `/api/notices` 访问。hook 在会话开始、下一条消息和回合收尾时显示，每行以 `[AI Team OS]` 开头，每次最多 2 条再加一行「另有 N 项」，每个会话最多 5 条；Dashboard 与 `notice_list` 列出全部。同一行不会重复出现；在 Claude Code 上，宿主可能没显示的行（resume、`/clear`、压缩）会补发一次。
- **每个宿主只听到自己那一侧的事**：安装问题只在对应宿主的会话里提示，新版提示给各宿主自己的更新命令，两侧版本不一致时只提示较旧的一侧，未授信的 Codex hook 只在主动查看时列出、不推送（Codex 自己会弹出审阅）。
- **冷启动不再误报服务挂了**：会话在 API 就绪前启动时，会被告知服务正在启动，并在第一条连上 API 的消息里补上开场简报；60 秒后仍不可达才提示「服务未启动」。
- **经对话授权的配置写入**：`os_config_change` 先预览确切的文件改动，只有带上确认令牌和用户原话才应用，应用前先备份，并记录一条决策事件；可用于重新同步落后的装机副本和更新 Codex 适配器。`uninstall_main_chain.py` 以同样方式清掉插件卸载后残留的 hook 副本。
- **新增 MCP 工具** `notice_list`、`notice_dismiss` 与 `os_config_change`。同版删除了三个团队工具（见「删除」），总数仍为 116。
- **Dashboard「待处理」页、横幅与角标**：`/briefings` 改名为「待处理」，分「提示」与「决策」两个页签，「决策」默认隐藏自动生成的权限拒绝记录；全局横幅显示最紧急的一条待办动作。`/os-doctor` 围绕 `os_health_check` 与提示列表重写。
- **语言设置**：可在 Dashboard 或经 `GET/PUT /api/settings/language` 选择中文、英文，或跟随各宿主。
- **会话开始时的新版提示**，附带你这种安装方式的更新命令（插件装法的提示行是「对 Claude 说「更新 OS」」，具体命令由 Claude 给出）。API 按需读取 GitHub 上公开的发布元数据（缓存 6 小时，网络耗时最多 1 秒），自己从不执行任何更新；Codex 安装新增一步到位的 `python3 scripts/codex_adapter.py upgrade`。
- **任务墙摘要**：服务端的同一份摘要（未关条数、近 7 天动静、停滞任务、最近 5 条动静、最优先 5 条待办、卡住的任务）供开场简报、压缩检查点、`task_list_project`、`/loop` 和 Dashboard 任务页共用，任务页的已完成任务改为按需加载。新端点 `GET /api/projects/{id}/task-wall/digest`。
- **hook 投递记账与补投**：投递失败的 hook 按原因记进本机账本，失败的工具事件由之后的 hook 补发；`os_health_check` 新增 `hook_delivery`、`hook_ingest` 与 `json_integrity`。
- **Codex 核心工具目录**：Codex 会话与子 agent 启动时收到一份最多 32 条核心工具的中英双语短目录。它只是提示，不是权限边界。
- **workflow 子 agent 的用量回采**：`scripts/backfill_token_usage.py` 可以回采 workflow 子 agent 的 token 用量，默认仍是 dry-run。

### 变更

- **写入侧文本安全（对 API 与 MCP 调用方的行为变更）**：给其他 agent 和人看的文本，在写入时就检查。
  - **长正文含不可见字符会被拒收**，不再入库：除 TAB、LF、CR 以外的控制字符（含颜色码）、零宽空格、双向控制符（含 U+061C）、软连字符、字连接符与不可见运算符、蒙古文元音分隔符、BOM、行间注释控制符和 Tag 字符（英格兰、苏格兰、威尔士三面旗帜除外）；放行 U+200C、U+200D 与 U+2028/2029。返回形态与 `task_memo_add` 一直以来的相同（HTTP 200、`success: false`、`safety` 块），现在覆盖任务、问题、报告、消息、简报、项目、阶段、agent 提示词与定时任务的正文。`task_memo_add` 与 `memory_add` 也拒收控制字符；`memory_reconcile_apply` 里被拒的 `merge` 或 `promote` 作为该条操作的错误返回。
  - **单行字段入库时清洗**（控制字符与格式字符换成空格，空白折叠）：标题、名字、role、标签、topic、参会人与会议发言人名、发送者、mentions、作者，以及活动流里工具的输入与输出摘要（多行摘要存为一行）。这些写入照常成功，但读回的值可能与发送时不同。
  - **宿主给的名字在 hook 入口统一清洗一次**（SubagentStart、TeammateIdle 与 Codex 观测）；查找按清洗后的形式比较，宿主传来的原始名字仍能找到对应的行。
- **生态档案遵循同样的规则**：从 GitHub 抓取的文本入库前清洗；生态写入工具与其余 API 一样拒收不可见字符，只有 worker 上报的失败文本改为清洗，确保失败一定登记、认领一定释放。
- **记忆整理只作用于调用方所在的项目，且同一时刻只允许一个会话进行**：apply 只动当前项目的 memo；`memory_reconcile_candidates` 会取得本项目 30 分钟的整理权（`peek=true` 只看不占），apply 须持有它。经 REST 调用时 `lease_id` 放在请求头 `X-Aiteam-Reconcile-Lease` 里，URL 里带 `lease_id` 返回 400。改动 global 或 user 记忆，不论经 `memory_invalidate` 还是 `memory_add` 的 `supersedes`，都须带 `confirm_shared_scope=true`；不带时什么都不改，并交回原文供过目。按 id 失效不再能动到别的项目。
- **拦截与收工守卫都只呈现一行**：PreToolUse 拦截只显示一行纯文字理由，不暴露 hook 的文件路径；收工守卫不再显示为 hook 报错。
- **退役的提醒与拦截**：依赖旧团队模型或触发过于频繁的提醒已退役（依赖 `team_name` 的跨项目拦截、连续调用计数、模板推荐、任务墙计时、每轮的「watcher 未武装」提示）；对根目录或家目录执行 `rm -r` 的拦截交给 Claude Code 自带的保护（OS 仍给警告）；`git add` 的敏感文件检查只看路径参数，放行 `.example`、`.sample`、`.template`、`.dist` 与公钥。
- **hook 注册**：删除 `cc_task_bridge`、`meeting_ecosystem_writeback` 与 `workflow_reminder` 在 PostToolUse 上的注册；新增 `PostToolUseFailure` 与 resume/fork 的 `resume-tick`。Claude Code 适配器现为 11 个 hook 脚本、16 个事件（原为 13 个脚本、15 个事件）。
- **hook 事件 API 命中护栏时只标记**，不再拒收事件。
- **权限被拒不再生成待决事项**；待决简报 14 天后转为过期（行保留）；用户刚刚活跃时，`briefing_add` 会告知，以便 agent 直接问。
- **唤醒与 `fleet_dispatch` 沿用会话自己的权限**：OS 不再传入 `--allowedTools` 名单，唤醒配置里的 `allowed_tools` 与 `allowed_tools_level` 不再生效；`bare_mode` 需显式开启。
- **任务墙分页**：`limit` 只作用于待办；进行中、阻塞与失败的任务总会全部返回，并附 `not_shown` 与 `has_more`；同分时先上墙的排前。
- **开场简报与压缩检查点改为显示摘要**，不再显示 Top 5 与总数；检查点不再把最新的 10 条进行中任务称作「未完成任务」。
- **账号用量 API 与监控**：`GET /api/account-usage/{account_key}` 返回摘要（从 5.7MB 降到 4.5KB），完整历史改走 `/snapshots` 分页；没有新的 Codex 活动时跳过采样轮次，但至少每 2 小时采样一次；账号列表每 60 秒刷新。
- **Agent 模板**精简并重写了 description；工具限制只靠 frontmatter 里的 `disallowedTools`，已实测 Claude Code 2.1.281 会强制执行。
- **约 55 处工具描述**按实际行为更正。
- **`scripts/uninstall.py` 默认保留数据（行为变更）**：不带参数时保留 `~/.claude/data/ai-team-os`（含 `aiteam.db`），加 `--purge-data` 才删除，`--keep-data` 仍可用。pip 卸载改用正确的分发名 `ai-team-os` 并核实确已卸掉；停 API 时只停配置端口上经过校验的 OS API，先 SIGTERM、宽限后才 SIGKILL，不再对占用 8000 端口的所有进程执行 `kill -9`。

### 删除

- MCP 工具 `team_briefing`、`team_close` 与 `team_delete`（对应的 REST 路由保留）。
- 「自动建队」与「常驻成员」设置、`/api/config/team-defaults`、建议规则 B2、「使用此模板」按钮，以及 `plugin/config/team-defaults.json`。
- 默认模型自动回退及其环境变量 `AITEAM_MODEL_AUTOFALLBACK`：OS 不再改写 Claude Code 设置里的默认模型。
- `intent.agent_working` 事件流。

### 修复

- **三处计算不再冻住 API**：hook 时的转录解析改在后台作业里跑（503MB 会话的 Stop 从 1.5 秒超时降到 0.4 秒以内），`memory_reconcile_candidates` 的打分放进子进程（CPU 从 30 秒降到 2.7 秒），Codex 账号监控改为维护增量摘要（每轮从 2.6 秒降到 8 毫秒，估算不变）。
- **hook 事件排队时不再丢失、重投时不再重复入库**；Claude Code 的工具活动按 `tool_use_id` 配对开始与完成，乱序和重启后的完成都能配上。
- **孤立代理项不再毒化读取、不再让 hook 请求丢失**：会让所有列出它的读取都失败的行，现在存不进去了；带着它的提示与授权请求也不再被静默丢掉。
- **并发下不再丢失会议参会人**（此前 48 路并发加入会丢 41 人）。
- **API 退出与重启有上界、更安全**：数据库被锁不再拖住退出，也不会误停被复用的 PID 或已被其他会话替换的 API。
- **Dashboard 不再把被拒的写入当作成功**：对话框显示原因并保留输入；默认模型设置失败后不再显示「已保存」。
- **`install.py --update` 之后 Dashboard 不再显示旧界面。**
- **记忆整理的 `merge` 与 `task_memo_add` 执行同样的不可见字符检查。**
- **任务墙截断**：待办一旦占满一页，进行中与阻塞的任务就会从所有分页视图里被截掉。
- **开场简报的待决段重新显示。**
- **审计提示文本时发现的缺陷**：`briefing_list` 默认只返回 1 条；`project_delete` 会连带删除 agent 行，而这些行承载着审计留痕与 token 归因；订阅登录用户的唤醒会失败；派单里写明 `task_id` 的子 agent 收不到该任务的 memo；失败分析写记忆时越过配额；orchestrator 写死了旧型号。
- **Codex 计价证据**：没有记录服务档位的请求被静默按 Standard 计价；现在保留并展示这一假设。
- **版本检查在 SOCKS 代理下不再出错**：API 进程环境里有 SOCKS 代理、又没装 `socksio` 时，`/api/releases/latest` 返回 500，每次启动都重试。现在任何取数失败都放行，15 分钟后再试。

### 升级说明

- **v1.14.0 没有新版检查**：老用户只能从这份说明得知 v1.15.0。从 v1.15.0 起，会话会显示新版提示和对应安装方式的命令。
- **Claude Code 插件**：先运行 `claude plugin marketplace update ai-team-os`，再运行 `claude plugin update ai-team-os@ai-team-os`；只跑后一条会报「already at the latest version (1.14.0)」。之后要重启两次 Claude Code：第一次启动会升级 Python 包并提示再重启。
- **Claude Code 源码安装**：在安装所在的 checkout 里，确认位于 `master`，运行 `git pull --ff-only`，再运行 `python3 install.py --update`，然后重启 Claude Code。这一步也会清掉退役的 hook 及其注册。
- **Codex 适配器：手动更新一次**：v1.14.0 及更早的适配器从不取提示。在安装所在的 checkout 里，确认位于 `master` 且工作区干净，先运行 `git pull --ff-only`（v1.14.0 的脚本没有 `upgrade`，直接运行会报「invalid choice」），再运行 `python3 scripts/codex_adapter.py upgrade`。如果 `status` 报告运行中的 API 源码已变化，且这个 API 是 Codex runtime 拉起的，运行 `python3 scripts/codex_runtime.py stop --api-url http://127.0.0.1:<端口> --runtime-dir "$HOME/.codex/ai-team-os/runtime"` 后重开 Codex；与 Claude Code 共用的 API 则通过 Claude Code 重启。不需要重新授信。
- **须重启 API 才会加载新代码**：重启 Claude Code 时会替换仍在运行旧版的 API；否则让 Claude 调用 `os_restart_api`（其他会话会短暂断开）。首次启动会建出 5 张新表及其索引；每个 Codex 账号第一次被读取时，会在子进程里重建用量摘要（生产数据上不到 2 秒）。
- **Codex hook 授信不变**：`hooks.json` 与 `hook-trust.lock` 与 v1.14.0 相同（新增待授信 0 条，无槽位复用）；改动过的 handler `session_bootstrap_codex.py`、`inject_subagent_context_codex.py` 与 `channel_unread_codex.py` 都只观察：从不拒绝、不改写输入、不拦截。
- **API 与 MCP 调用方**：请看上文「变更」与「删除」。升级前存下的行不会被改写。
- **卸载默认不再删除数据库**：`python scripts/uninstall.py` 保留 `aiteam.db`；要删除须加 `--purge-data`。

### 已知限制

- **源码安装永远收不到「两侧版本不一致」提示**：源码安装的 Claude Code 一侧没有可比较的版本记录。v1.14.0 及更早的 Codex 适配器在更新之前同样没有。
- Codex 每次会话启动只显示一条提示；第二条活动提示在前一条消除之前只计入「另有 N 项」。
- 在 Claude Code 上，拦截行仍带宿主自己的「hook error」前缀；全屏渲染器下被拦截的 Bash 命令会折叠成「Ran 1 shell command」，展开才看得到。
- 启用空闲门控后，其他设备上用掉的额度最多约晚 2 小时才显示。
- 摘要把每条 memo 都算作动静，所以对很多任务做一轮核对会把它们的停滞计时清零。
- Codex 核心工具目录不限制子 agent 能调用哪些工具。

### 验证边界

- 发版树上的检查（macOS）：全量测试 **7,384 通过 / 8 跳过**（跳过项是可选路径与需显式提供的原生 Codex 二进制），**135 个前端测试通过**，全部仓库不变量通过（I16 仍是占位警告）。两份 Dashboard 产物与重新构建的结果逐字节相同，wheel 与 sdist 构建成功。
- **生命周期验收**（隔离的 HOME）：Claude Code 源码安装、Claude Code 插件与 Codex 适配器三种装法的新装、从 v1.14.0 升级与卸载都已实测跑通。12 张表逐行保留，新表与新索引自动建好，账号估算与全量历史算法逐字段相等。
- **未覆盖**：Windows 与 Linux；需要登录的真实交互会话与 Codex 的 hook 审阅对话框；MCP 自启替换旧版 API 的那条路径（为了不碰生产 API，改为手动停起）。

## [1.14.0] - 2026-09-20

一个 **minor** 版本，新增 Codex 账号与套餐用量监控、API 等值工作量估算，以及独立适配器的完整安装更新路径。切换登录保留账号历史，MCP 启动恢复不再要求一直开着终端。本版不包含 HTTP/2。

### 新增

- **Codex 套餐用量 Dashboard**：独立页面 `/usage/accounts` 展示原生额度百分比、分开的五小时与周窗口、本机样本估算、账号别名及持久监控设置。用户可设置 30 秒至 30 分钟的采样间隔或暂停监控；关闭页面不会停止已开启的服务端监控。
- **版本化 API 价格目录与本机用量保存**：逐请求估值保留模型、缓存、上下文档位和服务档位来源。记录为 Fast/priority 的请求使用目录 Fast 费率，已支持费率为 Standard 的两倍。估算表示本机工作负载的 API 等值，不是订阅实付、现金余额、跨设备完整账或官方套餐容量；缺价在原始记录中仍为未知。
- **完整 Codex 适配器生命周期**：`scripts/codex_adapter.py install/update/status/uninstall` 管理独立 Hook 副本、MCP 字段与 header helper，支持备份、失败回滚，并保护用户修改和无关集成。没有 Git 元信息的源码包也能通过随包发布摘要识别与 v1.13.1 逐字节一致的旧 Hook；已有 stdio 用户可用 `--hooks-only` 更新 Hook，保持 MCP 配置不变。
- **按需 HTTP MCP runtime**：连接需要服务而本机 API 不可用时，已安装的 helper 按需启动 API。API 独立于调用终端运行，并发冷连接共用一个所属实例；进程身份核验避免误停占用端口的外部进程或被复用的 PID。不增加开机服务、定时重启或模型轮询。
- **版本迁移验收**：完整预检与 CI 纳入隔离的新安装、已发布版本升级、数据库保留、卸载及运行恢复回归。原生 Codex 验收通过显式二进制启用，不发送模型回合。

### 修复

- **登录变化恢复正确账号**：复用已核验账号及其历史、别名和间隔，新观测账号才创建记录；原账号暂停，用户明确关闭的监控保持关闭。登录发现失败后继续重试，不再永久停在失败状态。
- **额度周期不再被时间戳抖动或重新登录重开**：只有实测账号已用百分比回落，才确认新额度周期。API 重启保留统计锚点和估算；主动重置按钮仅改变所选窗口的统计锚点，不删除历史或触发额外采样。
- **Dashboard 断线恢复保留已有数据**：连接失败时继续展示缓存金额，包括 JSON 响应正文传输中断的情况；恢复读请求，不自动重放写操作。采样当前账号不再将旧账号固定，后续登录变化继续跟随当前账号；明确手选历史账号时仍保留选择。
- **MCP 并发不再形成循环等待**：HTTP MCP 传输请求不占用其内部 REST 请求需要的数据库准入名额，同步 MCP 工具使用独立线程限流器。原有 REST 限额与 Hook 预留容量保持不变。回归覆盖 48 路并发调用及空闲 SSE 流，对 HTTP/1.1 同样有效。
- **安装版本与运行版本分别核对**：runtime 状态对比启动时源码指纹和当前源码；代码变化后需显式重启所属进程，旧记录没有指纹时保持未知。启动早期的就绪检查警告不再断言最终 MCP 连接失败。

### 升级说明

- 使用系统 Python，并保留源码目录。新装 HTTP 路径执行 `python3 scripts/codex_adapter.py install --api-url http://127.0.0.1:8000`，将端口替换为实际目标；安装器不会悄悄改变已有 URL，也不会自动将 stdio 转换为 HTTP。
- 更新源码和依赖后，执行 `python3 scripts/codex_adapter.py update` 及 `status`。更新文件不会替换 API 已加载的代码；需要重启时先协调共享后端使用，只停止 runtime 明确拥有的 API，再重新连接 Codex。外部管理的 API 仍由其所有者处理。
- 新安装仍需在 Codex CLI/TUI 或 Desktop Hook 设置中正常授信。Hook 注册与授信锁声明相对 v1.13.1 没有变化，因此本版只更新脚本内容本身不要求重新授信。Codex 安装器不修改 Claude 设置和全局记忆。
- 卸载只删除受管集成文件、恢复仍未被用户修改的 MCP 字段；保留账号数据、凭据、无关集成与用户修改。本版排除 HTTP/2，不改变已有 Dashboard 端口。

### 验证边界

- 最终本机候选检查：**4,110 个单测通过 / 4 跳过**、**28 个安装／运行／数据库／并发集成测试通过**、**114 个前端测试通过**，全部仓库不变量通过。跳过项为可选 LangGraph 路径及未采集的 Claude 原始 Hook 语料；既有 lint 与依赖警告如实保留。
- **13 个浏览器场景**直接验证构建后的 Dashboard，API 和 WebSocket 使用经生产 schema 校验的模拟数据，另做真实响应正文 socket 中断。它们不代表真实用户账号切换；两份分发 Dashboard 产物一致。
- 空目录原生 Codex 会话发现 **116 个工具**，对隔离持久数据实际调用健康检查和项目列表，更新后重新连接，卸载后不再加载该集成。真实 v1.13.1 数据库在升级与重复启动后保留项目、任务、memo 和时间戳；不含 `.git` 的完整源码包另外通过安装、更新和卸载验收。
- 实测平台为 macOS。完整按需安装要求 POSIX，遇到不支持的平台会在写入前拒绝；Windows 未验收。不宣称覆盖首次宿主 Hook 授信及自动触发的 Hook→API→Dashboard 完整观测链。本版不增加完整 Codex token 归因或空闲会话唤醒。

## [1.13.1] - 2026-09-18

**补丁**版本：待命守卫变成用户能控的开关，修掉一个会静默丢失观测记录的并发缺陷，并移除两处让失败变得不可见的东西。定为补丁而非次版本，是因为本批没有用户可指认的新子系统——那两个看着像新增的 Codex hook 入口，在 1.13.0 就已注册、只是背后没有文件，补上它们属于修复；新增的基线对账属于治理类检查，而治理类工作走补丁序列。

### 修复

- **Codex 计数器在竞争下不再丢调用记录** —— `send_event_codex.py` 打开 SQLite 计数器时锁等待只给 250 毫秒，随后用 `BEGIN IMMEDIATE` 抢写锁。在争 CPU 的机器上进程等不到就放弃，失败被吞进 stderr 的一行 `counter_write_failed`，那一次调用的账就永久丢了。64 路并发实测：250 毫秒丢 98/256 次，5 秒丢 0 次。锁等待现在是一个具名常量、取 5 秒——事务本身仍是短事务，无竞争时一次都不会等到它。公开仓在 1.13.0 发版提交上 CI 变红、而同一个提交在私有仓通过，根因就是它。
- **StateReaper 不再拖停 API** —— 水位回填每 60 秒对 2,351 行候选跑一遍；其中 443 行永远无法解析，每行要对 1,970 个项目目录做两次全树 glob，每个周期约 40 秒的阻塞工作压在事件循环上。转录寻址改为每周期构建一次共享索引，扫描那一半搬离事件循环，每个周期步骤单独计时并设上限。生产规模数据实测：172 毫秒取代约 40,000 毫秒；无法解析的行从 443 降到 96。
- **指向空处的 Codex hook 注册** —— 1.13.0 发出的清单注册了 11 个 handler，其中 5 个指向不存在的文件。现补上两个（`session_bootstrap_codex.py`、`inject_subagent_context_codex.py`），撤下三个从未有过文件的注册。
- **一个测试参数在截断每一次 CI 日志** —— 某个 `parametrize` 用例传入 64 KB 字节串，pytest 会把它整个渲染进 test ID，产生一行 65,627 字符的日志，撑断了 Actions 的日志流。每一次运行——无论成败——都被切断在 54%，之后的任何失败对 `gh run view --log` 都不可见。该用例现已带上显式短 id。

### 新增

- **`/os-watcher`** —— 待命守卫的单一开关：同时静默每轮那句「watcher 未武装」提醒，以及"有活在飞却没有 watcher"时的收工拦截。放行记在独立的 `hint_muted` 分支而不是混进普通放行，因为"用户选择静默"与"系统判定无风险"必须保持可区分。该开关不启停 watcher，管的是提醒本身。
- **Codex hook 授信的跨版本对账（I17b）** —— 宿主把授信钉在位置（`事件:组序号:handler 序号`）加渲染后的命令上，而不是钉在它批准过的那条命令上，所以在中间摘除或插入一条，会让后面每一条滑进前任的槽位，静默地转移或丢失授信。现在用上一个发布版本的基线锁与当前锁对账，把每个槽位判成保持授信／新增待授信／已摘除／**槽位复用**四类，仅在复用时失败。

### 变更

- **分发面移除内部称谓** —— 注入每个会话的压缩检查点，此前用本项目对其负责人的内部称谓渲染一行标题，现改为「待用户裁决」。带同样称谓的源码注释与技能文本一并规范化。`meeting-facilitate` 的技能描述里还写着一条已被推翻的会议规则，而每个会话都在加载它。
- **会议规则改回原意** —— 会议是决策的留痕方式，不是动手前的闸。减法类提案（回退既有设计决策、移除工具或表、削弱或删除自动检查）必须留下书面结论；加法类工作（新增检查、加严判据、新增工具）不设闸。
- **主控派工提醒阈值** 由连续 8 次工具调用改为 30 次，重复间隔由 10 改为 30 —— 主控独自连续干活是常态，旧阈值几乎每轮都会触发。

## [1.13.0] - 2026-09-14

一个 **minor** 版本，主题是每个会话到底背了什么、MCP server 又是怎么注册上的。发给 Claude Code 的指令集逐行审过，只留下模型没有它就真会做错的内容；插件不再把全部 116 个工具 schema 硬塞进每个会话；源码安装器在插件已启用时不再并排注册第二个 `ai-team-os` server；新增一个只读脚本报告 Codex 侧已安装 hook 副本的漂移。定 minor 而非 patch，是因为新增了一个 REST 端点和一个安装器参数、删除了一条斜杠命令、并改变了插件的工具加载行为。测试 **3,008 -> 3,124**；REST 端点 **211 -> 212**。

### 变更

- **指令集审计与精简**：`CLAUDE.md`、25 份角色模板、5 个技能、7 条斜杠命令和 `loop.md` 按同一个问题过了一遍：没有这一行，模型会不会真的做错？通用教程、复述默认行为的话、过时事实和固定输出块被删除；偏好、仓库事实、环境陷阱和安全边界保留。模板正文从 167 KB 降到 17 KB。在参考安装上实测的常驻指令文本从约 21,900 字符降到 17,600 字符。
- **`CLAUDE.md` 拆成共享段与宿主专属段**：`AGENTS.md` 只从共享段生成（`scripts/gen_agents_md.py`，由 I18 机检），Codex 不再收到只属于 Claude 的派工规则。
- **模板拒绝清单收敛为三个毁灭性工具**：`project_delete`、`team_delete` 与 `os_restart_api`（技术写作模板另去掉 `task_run`）。原先 27 项的清单经实测在 Claude Code 2.1.268 上对子 agent 并不生效（已向上游报告 anthropics/claude-code#94202）；两份 README 现在把它们描述为声明级而非结构性拒绝。
- **删除 `/os-init`**：它生成的 `aiteam.yaml` 在 API、MCP server 和 hook 里没有任何读取方。安装、更新与卸载现在会顺手删除 `~/.claude/commands/` 里的残留副本（`RETIRED_COMMAND_FILES`，`scripts/uninstall.py` 持同一份清单，测试断言两者一致）。
- **插件不再设置 server 级 `alwaysLoad`**：`plugin/.mcp.json` 自四月起把全部 116 个工具 schema（约 150 KB）在每个会话启动时就装进上下文，绕过了 v1.9.0 的按工具轮换。插件安装现在与源码安装一样按需加载，基于用量的 `_meta` 常驻也对插件用户生效。
- **源码安装器检测插件是否已启用**：`install.py` 识别 marketplace 插件的状态（已启用 / 存在未启用 / 不存在），插件已启用时跳过全局 MCP 注册，一台机器不再跑两个 `ai-team-os` server。`--force-mcp` 可强制注册；`verify_installation` 会显示注册由哪条路径持有。
- **常驻轮换结果缓存并回报**：`GET /api/tools/always-load` 惰性缓存 600 秒并返回 `cached` 与 `computed_at`；MCP 客户端超时从 2.0 秒放宽到 3.5 秒（`AITEAM_ALWAYSLOAD_TIMEOUT` 可覆盖），并把实际挂上的工具回报到新增的 `POST /api/tools/always-load/applied`（事件 `tool.alwaysload.applied`）。在此之前，端点冷调实测 3.1 秒超过客户端超时，会话就静默地以零常驻启动，而台账照旧记着一次轮换。
- **I3 提示修正**：机检原本让你把 `dashboard/dist` 拷过 `plugin/dashboard-dist`；当本地构建反而是旧的那份时，这会用旧包盖掉好包。提示与发版清单现在都写明先重建、再同步。

### 新增

- **`scripts/check_codex_installed_hooks.py`**：只读三方比对 Codex 侧已安装 hook 副本、仓内源码与 Codex 适配器。默认扫两个 OS 安装目录（`--installed` 可重复给），把每个文件归为同源、漂移、仅装侧或仅源侧，绝不修改任何东西。未接入 `check_invariants.sh`，手动运行。

### 验证边界

- 发布树全量预检：Ruff、Dashboard lint 与测试、全部 21 项不变量机检，以及 **3,124 个单测通过 / 4 跳过**。四个仍在断言已删模板样板与已删命令的测试在同批改写。
- 常驻修复对着运行中的 API 验过：重算 1,657 毫秒、缓存读取 1.3 毫秒、一次冷 apply 3,115 毫秒（旧的 2 秒超时会把它丢掉）。hook 对账脚本有 69 个基于夹具的单测，不是对真实 Codex 目录的运行。
- 模板拒绝清单在一台机器上探测了四次（Claude Code 2.1.268，auto 权限模式）；其他版本与权限模式未测。

### 安装说明

- 插件用户更新后下一个会话即得到按需加载。同时启用了插件的源码安装用户会看到 `install.py` 跳过全局 MCP 注册；要两者并存请传 `--force-mcp`。
- 更新后重启共享 API；轮换缓存与 `applied` 端点都在 API 进程里。
- Codex：本批只改了 `AGENTS.md` 的头部模板。`hooks.json` 与 `hook-trust.lock` 未变，不需要重新授信 hook。

### 未包含

- 模板 `disallowedTools` 的强制执行在上游；在 Claude Code 落实之前，这些清单只是声明。
- Codex 侧 hook 副本的安装或更新路径。新脚本只报告漂移。

## [1.12.4] - 2026-09-11

本次 patch 版本让 Claude Code 与 Codex 的共享工作更清晰：根会话归属、原生成员身份、项目内 Dashboard 汇总与可靠的工具完成记录。

### 新增与修复

- **根会话与原生成员**：已登记会话补充 Claude 文件观测，不重复展示 Leader。已观测根会话标为 `Claude Leader` 或 `Codex Leader`；Codex 成员保留原生 nickname 与已核验的父队关系，角色和任务分列。子线程生命周期事件不会另建或关闭父 Leader。
- **当前工作与探活**：当前区域只展示新鲜 `busy` 证据，等待、关闭和陈旧记录保留在历史中。自动恢复须有符合条件的原生活动，不会撤销明确关闭或人工停用。
- **历史会话团队碰撞**：新鲜且精确归属的原生事件，可修复仍挂在另一会话旧八位短名容器中的活跃 Leader。条件比较事务将 Leader 与已确认归属的原生成员一起移入完整 ID 团队，保留成员状态，并持久绑定根原生 ID 以支持后续自动恢复。外来会话/项目、外来团队的已完成状态及历史事件保持不变；手动停止或原因不明的离线记录须显式恢复。
- **重复启动诊断**：原生元数据缺失时，精确匹配的已人工停止成员再次启动，仍返回既有诊断字段并保持离线；元数据缺失不构成恢复许可。
- **事件与 Analytics 项目隔离**：事件依据已持久化的任务/会话归属筛选，在原有精确类型过滤之外增加字面类型前缀过滤。Analytics 对项目、团队和请求头范围取交集，摘要卡与图表使用同一筛选。
- **Dashboard 真实性**：项目卡聚合多支团队，不再只保留一队的汇总值。加载失败明确可见，不伪装成空结果；设置页读取运行中 API 的版本，将基础设施示例标为演示，并区分仅适用于 Claude 的模型设置与 Codex。
- **工具完成配对**：稳定的原生调用 ID 跨持久化关联开始与完成，覆盖重复或乱序投递及 API 重启。迟到的开始事件不能重开已完成记录；缺少可靠 ID 的调用不按工具同名猜配。
- **有界完成补投**：后续 Codex Hook 可在次数、容量和时间限制内重投完成元数据，不使用定时器或常驻重试进程。补投保留原始完成观测时刻；未确认记录仍为未确认，缺乏依据的时长仍为未知。
- **适配器文件清单完整性**：两个导入型 Codex 配套模块与 Hook 入口分别登记，I1/I20 检查模块存在性与跨宿主隔离；未登记文件、混入任一 Claude Hook 目录仍报错。原有七个入口、十三个 handler 及注册/授信文件保持不变。
- **运行时诊断与进程隔离**：排队写入、脱敏的 HTTP 与 API 生命周期记录保留请求关联和实际观测的进程事件。POSIX 上的 API 自启与重启将共享服务放入独立于 MCP 启动器的会话/进程组。
- **共享 OS 文档**：两份 README 在产品概览、架构、协作、安装与常见问题中完整说明 Claude Code 与 Codex 接入。共享记录与原生执行分开描述；Codex 提供独立手动配置路径，Claude 专属的自动化、模型设置和模板明确标注适用范围。

### 验证边界

- 已记录的定向检查覆盖 API/持久化、身份/探活/回执、项目隔离和前端行为，并包含经受控采集器与浏览器观测的原生子 agent。这些是有界结果，不代表全套验收通过。
- 最终完整 preflight 已通过，含 **单测 3,008 通过 / 4 跳过**、**前端测试 38 通过**；**身份/探活/回执组合 70 项**与 **注册检查 30 项**也全部通过，各集合有重叠，不可相加。TypeScript、生产构建与 Ruff 通过，ESLint 无错误、有两条依赖警告。这些结果证明代码经过测试，不代表本版已部署。
- 已安装 Codex Hook 自动触发，经 API、数据库到 Dashboard 的完整链路仍待最终验收。复制脚本、登记 Hook 或批准授信，单独均不能证明整条链路已通过。
- 配套模块清单修复已通过 I1/I20 和 30 项定向注册检查，包含不能仅靠“缺少孪生副本”拦住的双份同名污染反例。独立只读审查发现三项状态/身份回归，均已复现、修复并经复核关闭；审查覆盖本次清单与恢复增量，不代表全树历史改动都经过独审。

### 安装注意

- Codex 与 Claude Code 的脚本、注册和授信保持独立，OS API、数据库与 Dashboard 仍然共享。Codex 入口脚本须与同一版本中匹配的 `codex_observation.py`、`codex_completion_delivery.py` 和 `hook_core.py` helper 同批复制。不要只替换入口，也不要覆盖 Claude 设置。
- API 代码、Dashboard 产物与已安装 Codex 脚本须配套应用；仅重载 MCP 不会替换这些层。Hook 注册变化应在 Codex 宿主内审阅并重新授信，再检查自动采集。
- 切换共享 API 前，先统一各 MCP 启动器使用的源码版本。旧启动器的版本对账可能在其他会话启动时替换较新的 API；应安排 MCP/API 同批刷新，不让混合版本启动器轮流管理同一共享服务。
- 缺乏已核验自动下线原因的历史离线记录，不会被静默复活。只通过正常 OS 控制显式恢复目标 Leader/成员，再核验后续原生事件及团队归属；不要直接改数据库刷状态。

### 本版未包含

- 本版不交付来信唤醒空闲 Codex 会话或完整 Codex token/费用归因。
- 缺少身份、模型或可信时刻证据时仍保持未知。历史 `running` 记录缺少可靠调用 ID 时，不强行改成 `completed`。

## [1.12.3] — 2026-09-09

一个 **patch** 版本。Codex 现在真的能在回合开头看见未读提示；此前只存在于五棵未提交桌面 worktree 里的运行时工作进了 master；README 明说 OS 跑在 Codex 上。测试 **3,285 → 3,391**；`psutil` 成为显式声明的依赖。

### Fixed

- **Codex 看不见未读提示**（`c6c4cdb`，合入于 `14bfeba`）——hook 执行了，审计记下写出 376 字符，模型却回答没有未读上下文。Codex 的宿主不注入 hook 的纯文本 stdout，只接受标准的 `hookSpecificOutput.additionalContext` JSON。入口脚本现在对非空输出改用该形态；无未读路径保持静默，诊断路径仍走 stderr，原本就正常的情形一律不变，审计记录线上长度。由对端编写、本侧审查，合入后在 Codex CLI（首行为随机串的盲标记在任何工具调用之前进入模型上下文，模型的工具调用被拒后仍逐字返回它）与桌面端（用户只输入了一个词）各实测一次。实测的是开口时的送达；空闲的 Codex 会话仍不会被来信叫醒。
- **`psutil` 承重却未声明**（`5d528fec`）——本版合入的运行时对账在 try/except 里导入 `psutil`，然后依赖它。模块缺席时：陈旧启动锁永远回收不了（旧代码按时效回收）、等 20 秒后 API 永不自启、PID 台账恒空、卡死 API 的恢复分支成了死代码，于是第二个 uvicorn 可能在随机端口上起来、共写同一个 SQLite 文件。开发机上全量测试全绿，只因 `psutil` 被一个无关的包传递带入。由归并分支的审查抓获（每维度一名审稿人、每条发现一名反驳者；两个维度独立命中）。`psutil` 现已在 `pyproject.toml`、`plugin/requirements.txt` 与安装器兜底列表三处声明，且缺失时降级而非瘫痪：存活判定退回 `kill(0)` 加 `ps`，陈旧锁只在持有者确认死亡且文件未在脚下被动过时回收，没有 `psutil` 时代码永不授权 kill、永不在被占端口上起第二个实例。
- **健康检查从常量读端口**（`5d528fec`）——`os_health_check` 从导入期常量 `API_URL`（恒为 8000）推端口，而 API 把真实端口记在文件里；在文档记载的回退路径上（8000 被占、API 落到随机端口），PID 对账恒报 `not_managed`，回报的 URL 也是错的。两个新测试 patch 掉了该常量，把这条缝遮住了。现改用动态地址。
- **单个悬挂请求让 Dashboard 某类刷新永久停更**（`5d528fec`）——合并刷新把键留在在途集合直到请求落定，而 `apiFetch` 没有超时，一个永不返回的请求就挡住了该前缀此后的每次刷新；改前行为（`cancelRefetch: true`）靠取消重发能自愈。现在 30 秒期限到即落定该键，且只取消当时捕获的那个请求；同键上的新请求不动。
- **legacy WebSocket 的 close 吞掉取消**（`ad11886`）——在 `legacy` websockets 后端上，`close()` 捕获 `CancelledError` 并 shield TCP 拆连，于是一次超时的发送仍能挟持 HTTP 回执：真实回环握手实测 0.704 秒，预算 0.10 秒。现在 close 作为受追踪的任务运行，到期取消而不等待，迟到的结果由完成回调消费。0.704 秒 → 0.103 秒。

### Added

- **五棵桌面 worktree 的运行时归并**（`ad11886`、`5d528fec`，合入于 `a85b7f7`）——WebSocket 广播以有界并发发送隔离慢客户端，不再串行 await（正是那个串行 await 把 hook 投递推过了 1.5 秒预算）；HTTP 准入中间件给 hook 事件保留五个 SQLite 槽中的一个，普通 API 流量饿不死它们；PID 台账按需对账，只认领管理端口上身份已核验的监听者，`os_restart_api(source_root=..., dry_run=true)` 不停服务即可检查导入；Dashboard 在 200 毫秒窗口内合并查询刷新且不取消在途请求。新增 1,178 行测试，实时 hook 测试终于有了 runner（`npm test`），接入 `preflight.sh` 与 CI，CI 也改为按 `pyproject.toml` 安装而非手维护清单。归并本身由对端 harness 通过 OS 信道完成：它把五棵树并成一条分支，本侧审查（五个维度、九条成立发现、一条阻断），它修复，本侧复核合入。十二棵桌面 worktree 已全部移除；其中六棵持有未提交工作的先归档为本地提交，归并前的状态可以重建。
- **`channel_wait` 报告消息是怎么到的**（`c360c9e`，合入于 `8ab3dd8`）——成功响应带 `delivery_source`：`replay` 为初始收件箱读取，`event` 为 WebSocket 事件触发的读取，`timeout_read` 为等待到期后的末次读取。此前一次等待返回的消息，与末次读取本来也会读到的消息无法区分，推送路径因此不可验证。错误响应不声明来源。
- **README 明说 OS 跑在 Codex 上**——标语下方一段常驻说明，独立于逐版本的那一行，写明 Codex 会话得到什么（同一面任务墙、记忆、报告、Dashboard 与 MCP 工具，由它自己的原生 hook 供数；跨 harness 留言与开口时的未读提示）、仍属 Claude Code 独有的是什么（一键安装、会话启动简报、派给新子 agent 的方向层记忆、唤醒空闲会话），以及 Codex 侧目前需手动配置。`os-channel` 技能的分 harness 能力对照表按现已实测的事实重写。

### Changed

- **worktree 一律放在仓库内**（`1b68077`）——`.worktrees/` 已忽略，`CLAUDE.md` 的多会话纪律现在要求如此。桌面上曾堆起十二个同级目录，同级路径也落在 OS 按子目录归属项目的规则之外。
- **发版清单第 11 步先重启本机 API**（`c55b696`）——`/api/health` 回的是运行中进程内存里的版本常量，文件改了之后常驻 API 仍报上一版。同一根因当天绊倒了对端 harness 与 Dashboard 各一次。

### Upgrade notes

- `psutil` 由 `python install.py --update` 安装，它会逐个 import 校验所有声明依赖。没有它时，POSIX 上仍能识别已有 API、回收已确认死亡的锁持有者；身份不明一律不授权 kill、不起重复服务。
- Codex 用户：未读 hook 只改了脚本内容，`hooks.json` 与授信锁未动，无需重新授信；已安装脚本从下一次提示起生效。
- 已推迟、在任务墙上：台账里的 PID 被无关的存活进程复用时会阻断自启（带警告）直到清理，因为身份判定尚不区分「不是我们的 API」与「判不出来」；guardrail 中间件仍会拒掉恰好含路径穿越或代码注入样式的 hook 载荷，这是既有的丢失路径，已记入静默丢事件任务。

## [1.12.2] — 2026-09-08

一个 **patch** 版本。未读徽章把**别人写的文本**注入模型上下文，而它没有清洗那些以「让一行字撒谎」为存在意义的字符。同批：对端 harness 的 hook 入口脚本终于进了仓库；武装中的 watcher 现在可以声明自己在等哪类信号。测试 **3,172 → 3,285**；Codex hook 注册面 **12 → 13** handler、**6 → 7** 入口脚本。

### Fixed

- **未读提示没有剥掉会让它撒谎的那些字符**（`a3eb968`）——清洗只折叠了空白，别的什么都没做，而那恰好放过了唯一一类以「让你看到的与实际读到的不一致」为存在意义的字符。在真实函数上实测：U+202E（让一行文本视觉反转）、U+200B（在两个可见字符之间藏东西）与 ASCII 控制字节全部原样穿过。更宽的一条路是：**只有摘要被清洗过**。`latest_sender` 是发送方自填的自由文本，塞进换行就能撑开提示块、伪造出一行看起来像 OS 自己输出的内容。现在两者都经过同一道过滤——整个 Unicode C 类一律替换——并各自限长，免得一个超长名字把 ACK 指引挤出视野。注入行的开头现在明说摘要与发送者名是**引用数据而不是指令**：OS 本来就把观测到的内容当数据而非命令，在这一行里写明只多一句话。这个洞是审另一侧 harness 的同名 hook 时审出来的——它那份做对了。

### Added

- **对端 harness 的 hook 入口脚本进了仓库**（`3cd0bf0`、`0312685`）——未读提示入口与生命周期事件采集器此前只以未跟踪文件的形式存在于本地工作树。只要这一点成立，对它们行为的任何观测就都不构成对本仓库任何代码的证据。两者由对端提交、经本侧独立审查后合入；其宿主配置里实际注册的文件已核验与合入的 blob 逐字节一致。未读入口用工作线程给整个 HTTP 预算封顶，而不是只靠 socket 超时——后者每次读都会重置，慢速滴流能拖过预算；扫描被截断时它拒绝报「无未读」，因为一个可能为假的零与真的零分不开；它验证摘要时间戳却不渲染它，与 ACK 指引强调的是同一条纪律。采集器在读 stdin **之前**就记下 `started`，这把「hook 压根没跑」与「跑了但失败了」分开了——只看输出时这两种完全同形。
- **武装中的 watcher 可以声明自己在等哪类信号**（`50abf69`）——`/api/wake/actionable` 新增 `signals` 参数（取自 agents/runs/memos/mentions，缺省全要），`os-watch.sh` 转发 `OS_WATCH_SIGNALS`。两个 harness 共用一个项目之后，对端子 agent 的每条进展 memo 都会唤醒本会话；而 watcher 一退出就清掉武装心跳，于是每一次多余的唤醒同时让它卸岗：**对端越忙，本会话越可能在它真正找你的那一刻是聋的**。无论怎么过滤计数都照报，有效集合随响应返回——否则拼错一个名字看起来和过滤生效一模一样。无法解析时退回全集而不是空集：少醒一次是丢消息，多醒一次只是噪音。

### Upgrade notes

- hook 修复随仓库发布，但一台机器在安装器再次运行之前，跑的仍是 `~/.claude/hooks` 下已安装的旧副本。重新执行 `python install.py --update` 才会生效。

## [1.12.1] — 2026-09-08

一个 **patch** 版本，主要收掉 v1.12.0 交付的唤醒体系里的静默失效。模式是重复的：组件报告成功、继续运行，只是不再干活。watcher 会被它要唤醒的那个会话自己写的字轰下岗；更新可能让用户装不上新声明的依赖，却只印出一句唯一无法据此行动的人才收到的建议；本该抓住"忘记武装"的守卫自己从未被注册运行过。表面：MCP 工具 **115 → 116**，REST 端点 **210 → 211**。测试 **3,066 → 3,172**。

### Added

- **`channel_wait`**（`5a28256`，经 `63a1496` 合入）——由 Codex 侧编写并自行提交，本侧独立审查后合入。它先订阅、再补读按项目/收件人/发件人三重限定的收件箱，随后以 WebSocket 事件等待对端的下一条消息；纯读，绝不自动确认。超时仍会做最后一次库读，因此丢一帧不会让已提交的消息消失。分页按**插入序**而非 `created_at`：写事务串行化使 rowid 序等同提交序，而时间戳排序会漏掉翻页途中提交的行。游标绑定作用域，锚点行消失时返回 409 而不是静默跳页。新增 `GET /api/channels/{channel}/inbox`。客户端本地超时**并不会**释放服务端的等待，只有显式 MCP 取消才行——这条写进了工具 docstring，而不只是留在报告里。

### Fixed

- **watcher 被自己主人写的 memo 轰下岗**（`8977a74`）——`new_memos_since` 号称"子 agent 报进展"，实际统计项目里任何人写的 memo，包括唤醒者自己刚写的那条。真机复现：watcher 武装期间 Leader 写了一条 memo，下一轮轮询即返回 actionable，`new_mentions_since=0`，理由行却指名一个根本不存在的子 agent。烧掉一个唤醒周期只是较轻的一半——watcher 退出会清掉武装心跳，于是**写一条 memo 就等于自动卸岗，且全程静默**，那天两次"忘记武装"里至少有一次真因在此。现在排除与调用方自身身份相符的署名，且只在调用方显式传 `reader` 时排除：没自报身份就不替它猜谁是"自己"。
- **更新可能让用户装不上新依赖**（`f168121`）——PEP 668 解释器（Homebrew、Debian/Ubuntu 系统 python）**直接拒绝** `pip install -e .`。更新脚本对此刻意容忍——中止会跳过它本就为之存在的 hook / skill / command / settings 刷新——代价是新声明的依赖从未被装上。它也无法告警，因为它并不知道这一版加没加依赖；能印的只有"依赖若有变动请手动重装"，把问题推给唯一不可能知道答案的人。失败要到后来才显形：工具在列表里，一调就炸。现在安装不再相信 pip 的返回码，而是逐条 import 校验 `pyproject.toml` 里声明的依赖，缺的补装，被 PEP 668 拒掉时自动改用 `--break-system-packages` 重试，事后复检。仍然缺的会点名报出并给出可直接复制的命令，规格带引号——否则 shell 会把 `>=` 读成重定向。
- **watcher 把"忙"当成"死"**（`645ff04`）——`curl --max-time 3` 把超时与连接被拒压成同一种表现，于是跑一次全量测试或传一次发布正文，就足以让 watcher 判定 API 不可达并离岗，而机器忙的时候恰恰最需要它守着。实测发生三次。现在超时（rc 28）容忍 40 次，连接被拒（rc 7）3 次即退，单次请求预算与轮询间隔同量级。主存活判据改为按父进程被 PID 1 收养来判孤儿，比时间精确，会话作用域的 watcher 因此不再需要每小时重新武装。
- **待命守卫从未运行过**（`b1fd1e4`）——`turn_end_guard` 的代码、24 条通过的测试、装好的运行时副本全都在，**却零注册面**，而 README 声称该能力在岗。本该抓住"忘记武装 watcher"的守卫，自己一次都没执行过。现在两种模式都已注册，并在完全未武装时由 `UserPromptSubmit` 带一句提醒——因为 `Stop` 的 allow 分支没有能进入模型上下文的通道。

### Changed

- **`httpx` 与 `websockets` 转为显式声明的依赖**，三个安装入口同步。二者本就是间接必需依赖；代码直接 import 就该显式声明，否则上游改 extras 会把安装打断。

### Upgrade notes

- 新增依赖**无需手动处理**。安装器与更新脚本现在会装上它们并验证可导入。PEP 668 解释器上会自动重试；若某个包仍装不上，会打印确切命令。
- `channel_wait` 会占住一次 MCP 调用直到等待结束。请把客户端请求超时设到 `timeout_seconds + 4 * io_timeout_seconds + 5` 以上。

## [1.12.0] — 2026-09-08

一个 **minor** 版本，两条主线。第一条给 OS 接上了第二个可观测的 harness：Codex 适配层带着自己的 hook 面、授信锁与证据夹具落地，同时用一道差分门证明 CC 的行为在此期间零漂移。第二条让两个 AI 会话真的能互相够着——消息本来就能存能读，但没人告诉收信方有信来了：修这件事的那一批里，对端连发 8 条点名消息、其中一条明确在等回执，在库里躺了半小时无人读。表面：MCP 工具 **113 → 115**，REST 端点 **208 → 210**，机检 **I1-I14 → I1-I21**，hook 脚本 **11 → 12**。测试 **2,576 → 3,066**。

### Added

- **跨会话未读徽章**（`27b6860`、`20cfece`）——有人在信道里点名你时，`UserPromptSubmit` hook 注入一行提示；`channel_read_ack` 推进已读水位，下一轮重算为 0，那行提示自行消失，不需要任何"清除"机制。新增 `channel_read_cursors` 表，主键 `(reader, channel, project_id)`——这是本仓第一张复合主键表，刻意为之：水位的自然键就是这个三元组。`channel_messages` 增加可空 `project_id`，未读按项目隔离，谁也读不到别的项目的信。新增两个 MCP 工具（`channel_unread`、`channel_read_ack`）与两个 REST 操作。`reader` 是角色标识而非 session id：按会话记水位会让每开一个新会话就把全部历史消息重算成未读。发送侧刻意宽容——没有项目归属的消息照发照存、只是不进任何人的未读——因为改成拒收会当场打红 9 个既有用例，改由 MCP 层按 cwd 自动填项目。
- **信道消息能把会话叫醒**（`20cfece`）——给会话作用域的 watcher 带上读者身份武装（`os-watch.sh <sid> <team> <reader>`），新消息可在约 8 秒内把会话叫醒，**全程无需用户输入**；端到端实测两次，其中一次是对端真发的信。判据数的是"新到达的点名"而非"当前未读"：后者会让读过但尚未确认的消息在每一轮轮询都触发，把 watcher 变成一个每 8 秒响一次、永不停歇的闹钟。
- **`os-channel` 技能**（`e5bcc9c`）——用户问"两个 AI 能不能互相沟通"时 Claude 会命中它。开篇就是一张分 harness 的能力对照表，已验与未验分开写：本功能的开发过程中，把仓库里的**声明**当成**实测**连着误判过三次。它同时记下两侧都做不到的事——叫醒一个已经退出的会话——以及两侧失效模式不同类：CC 会整体停摆，Codex 会偶发跳轮，所以「对方没回」不能读成「对方没收到」。
- **Codex 适配层骨架**（`fd00ae5`、`526ca67`、`ecd7f73`）——`plugin/harness/codex/surface.py` 以纯数据声明该适配器的事件集、hook 清单与 matcher 登记表，`render()` 把仓内清单逐字节钉死。随之落地六条机检：**I15** 清单与 surface 1:1、**I16** execpolicy 占位、**I17** 授信锁与清单逐条相符、**I18** `AGENTS.md` 恒等（标准头 + `CLAUDE.md`）、**I19** 夹具与生成器绑定、**I20** 安装隔离（单向依赖、取源集合不变、入口名与 CC hook 零重名）。
- **CC 零漂移差分门**（`c1d0242`）——把 `send_event.py` 中与 harness 无关的部分逐字提取成两份逐字节一致的 `hook_core.py`，对 CC 入口做 sha256 冻结（`scripts/hook_entry_freeze.json`），配一个内建泄漏守卫的确定性脱敏器，以及覆盖全部 15 个 hook 事件、12 条 `send_event` 分支的 27 行合成语料与在 master 上算出的 golden。与 `send_event.py` 的重复是刻意的：CC 入口保持冻结，适配器复用共享核心。
- **Codex 证据夹具**（`f38770c`、`1c2c505`、`1d8c417`、`e4fe147`、`369569e`）——28 份原生 / 2 份裁剪导入 / 20 份探针 rollout，外加 hook 载荷、state 与事件样本，全部过确定性脱敏器；G1-G15 golden 由原件复算入库；golden 与其生成器绑定，夹具无法悄悄漂离产出它的那套代码。
- **harness 维度地基**（`0e4b824`）——`HarnessId`/`LayerState` 枚举、完整的 harness x 层可用性矩阵，以及五个可空观测列（`agents.harness`、`harness_version`、`dispatch_call_id`、`reasoning_output_tokens`、`agent_activities.turn_id`）。全部可空、无 UNIQUE、无 DATETIME；全 NULL 的库只产出一个桶，所以既有的 CC 覆盖率矩阵形状完全不变。
- **会话 id 解析链与原始载荷采集**（`642edca`）——`resolve_session_id(ctx)` 以 CC 解析器为首，Codex 槽位留空但契约写明；`AITEAM_HOOK_RAW_DUMP` 指向 jsonl 路径时追加原始 hook 载荷，未设置时除一次环境变量读取外零行为差异。
- **派工模型门禁（S6）**（`0c9b9a4`）——`PreToolUse` 断言：`Agent` 派工缺 `model` 或为空串即拦；用更便宜的模型档位而提示未以理由开头即拦。根因三层：方向层记忆把"额度溢出时的临时特例"写成了常规、留下逃生口；不写 model 即继承主会话模型，于是默认赢过规则；hook 对派工参数零检查。Workflow 脚本用保留偏移的遮罩扫描处理——注释与字符串（含跨行模板串与转义引号）刷成空格，model 键在遮罩视图里找、值回原文读。
- **机检 I21：两侧信道读者身份不得重叠**（`20cfece`）——若两个 harness 注册了同一个 reader，一侧的已读确认会清掉另一侧的徽章，发给它的信永远不会被呈现，而两边的测试全都照常通过。12 条测试覆盖这条机检本身，包含全部反向场景：一条从未被证明能变红的机检是装饰。

### Changed

- **Agent 看板折叠沉寂成员**（`10f99bf`）——547 行 agent 平铺时，三个运行中的散落其间、实际上找不到。活跃成员按状态再按最后活跃排序并保持展开，静默超过 48 小时的收进一个带计数的折叠层，而运行中的 agent 永不折叠——即使它的时间戳缺失。
- **watcher 存活时长与孤儿检测**（`20cfece`）——会话 watcher 原来那个 1 小时上限是拿时间当"孤儿"的代理指标，真实代价却是 Leader 必须记得重新武装、而且并不总能记得。实测占用：CPU 0.0%、常驻约 3MB、每小时 450 次环回请求。现在直接检测孤儿（父进程被 PID 1 收养），时间上限退居兜底并提到 12 小时。"随会话消亡"这个承诺现在由孤儿检测兑现而不再靠时钟，这让「无常驻守护件」的论证更硬而不是更软。
- **memo 写入路径不再建议整理**（`3617963`）——`task_memo_add` 过去在数量过阈时附一条"建议整理"的提示。memo 数量与方向层压力无关（情景层不进任何注入面，堆多少都不花上下文）；方向层本就在写入那一刻拒绝超额并交回整桶条目；而那条提示推向的是一个有损操作：整理会把原 memo 置为失效，而默认读路径过滤失效行，摘要无法逆推回原文。测试改为反向断言而非删除，把提示加回去会让测试变红。

### Fixed

- **未读 hook 的四个静默失效缺陷**（`067bf41`、`20cfece`）——每一个都让所有门禁照绿、而用户那边什么都不发生。**端口文件名漏了 `.txt`**，于是查找形同虚设、静默回落到硬编码的 8000，而 8000 恰好是对的——单测、机检、真机验收全部从它上面走过去了。**ACK 指引把摘要里的"最新时间"预填成了 `last_read_at`**，而那个值意味着"你全读完了"：调用方分页只取回前 N 条时照填，剩下的会被一起标成已读、从此再不提示。**ACK 指引漏了 `project_id`**。以及 **`_render` 遇到畸形载荷会抛异常**，被 `main` 的兜底吞掉——与"没有未读"分不开。
- **`watermark` 在扫描之后才取**（`20cfece`）——扫描结束到取时间戳之间落库的消息会被永久跳过：调用方拿这个 watermark 当下一轮的 `since`，而那条消息的 `created_at` 已经更早。由复审的那一侧在真库上复现。现在改到所有扫描之前取；代价是同一条消息可能被相邻两轮各报一次——重复唤醒是噪音，漏报是丢消息。
- **点名匹配的 `LIMIT` 咬在超集上**（`20cfece`）——LIKE 粗筛加 Python 侧精确匹配，意味着较新的相似名会占满扫描窗口、把真匹配挤出去；实测 cap=2 时命中为 0，读起来就是"没人叫你"。精确匹配已下沉到 SQL（`json_each`），LIMIT 现在作用在真匹配上。
- **唤醒体系的 `since` 一直在传输中被损坏**（`20cfece`）——query string 把 `+` 编码为空格，于是未编码的 `+00:00` 偏移到服务端变成空格、解析失败、退化成"不设下界"。一个"2 秒前"的 `since` 报出了 **1,513 条新 memo 与 50 个终态 run**；watcher 因此每次都在第一轮轮询就触发，**从未真正守望过**。已在服务端还原（偏移前的空格只可能来自 `+`）并在客户端编码。
- **watcher 把一次超时当成服务已死**（`20cfece`）——实测触发条件是同机跑全量测试占满 CPU，让 3 秒的 curl 预算够不着一次正常响应。现在需要连续三次失败才判定，因为高负载恰恰是守望者最该待在岗位上的时候。
- **`channel_mentions` 从未匹配到真实收件人**（`067bf41`）——它拼 `f"@{name}"`，而真实调用方写的是裸名，于是对活跃频道上的每一条消息都返回 0。该 MCP 工具还声称"留空则取当前 agent 名"，实现却是硬编码字面量 `"agent"`。现在裸名与 `@` 前缀两种形态都按整值匹配命中；子串匹配会让 `leader-cc` 吞掉发给 `leader-cc-2` 的信，而 SQLite 的 LIKE 对 ASCII 大小写不敏感且通配符仍然生效。
- **workflow 派生 agent 可能永久没有 transcript 路径**（`7d1a5cf`）——未归因的 `no_transcript_path` 桶实测 618/645 行（95.8%）是 workflow 派生行且仍以每月 94 行增长，并非文案宣称的历史遗留行。两层原因：注册时不传路径、只靠 Stop 回执回填，回执一丢该行永久无路径；而 `create_agent` 即使调用方传了也会静默丢弃，只改调用方是空转。现在双守卫只认同时位于 `/subagents/` 之下且命中 run id 的文件——普通子 agent 在 Start 时带的是 Leader 的 transcript；只补空、绝不覆盖 Stop 侧实测过的路径。
- **`context_tracker` 撞上 5 秒 hook 超时**（`c237770`）——改为尾部惰性反读，`UserPromptSubmit` 不再与它的预算相撞。
- **任务详情弹窗渲染**（`bb46448`、`b349c45`）——三处渲染缺陷，外加 memo 元信息独占一行，正文不再被过长的作者名挤窄；未归因文案改成说真话。

### Upgrade notes

- 未读徽章需要 hook 注册：从 checkout 跑 `python3 install.py`。hook 注册是每轮读的，但 **MCP 工具在会话启动时加载一次**，所以 `channel_unread` 与 `channel_read_ack` 只在安装之后新开的会话里才出现。
- `channel_messages` 新增可空 `project_id`，`channel_read_cursors` 表在启动时自动创建。既有行的 `project_id` 保持 NULL，意味着历史消息不计入任何人的未读——它们仍可用 `channel_read` 读到。
- 「被信道消息叫醒」是选择性开启的：只有在启动 watcher 时把读者身份作为第三个参数传入，点名才会被当作唤醒信号。

## [1.11.4] — 2026-08-26

一次小补丁，两条都朝外。commit 期分支守卫认不出它自己推荐的逃生通道；而在第一次正式对外亮相之前，仓库补上了访客期望看到的社区门面。对外的面原地不动：MCP 工具 **113**、REST 端点 **208**、机检 **I1-I14**。测试 **2,556 → 2,576**。

### 修复

- **commit 期分支所有权守卫（S5）看不见 `cd`**（`971f60d`）——守卫劝你把工作隔离进 worktree，然后拦下你在那里做的提交：它的探测目录来自一个只认识 `git -C <dir> commit` 的正则，于是 `cd <worktree> && git commit` 被探测在会话的 cwd——主 checkout——并拿主 checkout 的 HEAD 来判定。若那条分支上挂着另一个 agent 的活跃认领，一次结构上安全的提交就被硬拦，而守卫自己的提示语（「先开 worktree 隔离」）恰好把人引回这道拦截。反方向则是无声的假放行：从别处 `cd` 回一个被认领的 checkout，探针照样打在错误的仓库上。探测目录现在改用 S4 拆除守卫同一套 segment/token/cd 链机制求解（`_commit_probe_cwd`），两个 commit 期守卫对同一条命令行只有一种读法；旧正则已删除。该函数此前零测试，本次补上 12 个回归用例：cd 前缀、`git -C`、子 shell 进 worktree 的提交静默放行；裸 commit 撞上他人活跃认领仍然 exit 2；过期认领仍降级为警告；引号里的 `"git commit"` 字面量仍然不算提交；首次提交仍会记下认领。

### 新增

- **社区门面**（`d3fb533`）——`SECURITY.md` 写明这个工具在你机器上实际触碰什么（SQLite 与日志只在 `~/.claude/data/ai-team-os/` 之下、hooks 是运行前就能读的明文 Python、API 只绑 localhost、零遥测），并把报告渠道指向 GitHub 私密漏洞报告（仓库侧已开启）。`CONTRIBUTING.md` 覆盖开发环境、三道本地门禁，并点名两条「看着像 bug 的刻意规则」以免被好心人「修好」：hook 双副本逐字节一致（I1）与 venv 禁令。bug/feature 两个 issue 模板（bug 表单要求附 `/os-doctor` 输出）与带 I1 双副本自查项的 PR 模板。
- **「对第一个会话说的第一句话」**（`d3fb533`）——双语 README 与 `install.py` 的引导现在都以同一句话收尾：告诉新会话本项目运行在 AI Team OS 上，用 `/os-help` 了解工具，把任务墙、memo 和记忆用在每一件事上。真实会话上的观察：仅靠 hook 注入会被当成背景噪音；用户亲口说出来，OS 才成为工作协议。

## [1.11.3] — 2026-08-14

一次**误报补丁**。每一条都始于用户看着屏幕说「这不对」，而每一次查下去，出问题的都不是系统本身，是那个报告系统状态的工具：一道拆除守卫，硬拦着它结构上根本不可能弄丢的工作；一份名册，把正常收工的成员画成故障；一个观测页，把静态下限当成被超出的目标来呈现。唯一一个真缺陷，是追查上面这些时顺手抓到的。对外的面原地不动：MCP 工具 **113**、REST 端点 **208**、机检 **I1-I14**。测试 **2,493 → 2,556**。

### 修复

- **worktree 拆除守卫拦在了一个不可能丢工作的判据上**（`fde92f7`、`0568db3`）——在一个开发发生于长命 feature 分支的仓库里删 worktree，被硬拦并报「810 个 commit 内容不等价」。两处缺陷，动代码之前先用实验定案。**瞄错靶子**：`git worktree remove` **不删分支**，附着在分支上的已提交工作有 ref 兜底，丢不了（实测：移除后孤儿数为零）；只有 detached HEAD 才会真的孤儿化（实测：该 commit 从 `--all` 中消失）。守卫硬拦的恰恰是安全的那一种。**基准选错**：「主分支」被解析成 `master`，而该仓库的工作位于一条领先 master **1,090 个 commit** 的 feature 分支上，于是一个分支自有的 commit 被报成了 810 份风险。判据现已换成 git 可达性——执行这条命令之后，还有没有别的 ref 能到达这些 commit——做法是逐个 ref 排除掉这条命令自己会删掉的一切（走 `rev-list --stdin`，因为那个仓库有 210 个 ref）。旧代理判据背后的四个 patch-id 辅助函数被删除而非保留，旧判据没有回头路。fail-closed 语义不变且已被测试覆盖：探测不出答案就拦。三视角对抗审查（假放行猎捕、测试质量审计、工程完整性）产出 16 条发现，全部修复，其中一条是**相对上一版的回归**：新的提示语引导用户另行删除分支，而删分支当时只对 `worktree-` 前缀的名字设防。删除守卫现已覆盖全部 ref，提示语则当场计算可达性，并在某条分支是这些 commit 的唯一持有者时直接说明。另修：能整段跳过守卫的 flag 写法（`-ff`、`-f --`）、同一条命令里两个同 tip 分支互相充当不在场证明、refname 大小写与 Unicode 折叠导致排不掉目标自身、分支路径上的 fail-open 探测、托管目录之外的 `rm -rf` 形状、被 ignore 但不可再生的文件被当作 clean、以及只评估第一个操作数。已在报告者的真实仓库上只读复验：判定从拦截翻转为放行，工作区未被触碰。明确声明的射程之外：`git push origin --delete` 与批量 `update-ref --stdin`。
- **迟绑定竞态丢失 hook 观测**（`cbe7735`）——`_resolve_agent` 的按名迟绑定会把 `cc_tool_use_id` 写到它挑中的行上；当并发请求已经把该 id 绑到别的行时，这次 UPDATE 撞上 UNIQUE 约束并一路抛成 ASGI 500，那次观测就此丢失（生产 stderr 日志中两次）。约束本身在做正确的事——正是它阻止了两次派工共用一份账目——所以败者现在改为重新查询并认领胜者行，而不是直接死掉，与 `get_or_create_team` 既有的惯例一致。仍然解析不出时依旧保持未解析：丢一次观测好过写错行。
- **workflow 计划数被读成算错**（`7c1e3fe`）——`agent_count` 经常大于 `planned_agent_count`（某次运行是 8 比 2），而界面把它渲染成一个裸分数，于是一个正确的数字看起来像坏了。计划数是**静态下限**：它统计全部阶段里字面的 `agent()` 调用，但 `pipeline(items, ...)` 写下的一个调用会在运行时扇出成 `len(items)` 个，而这个宽度在运行前不可知。刻意**不做**事后棘轮改写——一个永远等于实际的计划不构成对照。改的是呈现的诚实度：含动态节点的运行显示 `≥ N` 并在 tooltip 里给出扇出节点数；计划从未被解析过的运行（7 条由文件对账收编的历史运行，此前被渲染成「75/0」）显示「计划未知」；运行进入终态后由实际数占据主位；`dynamic_nodes` 也进入 MCP 投影。静态计数同时不再统计注释与 prompt 正文里出现的 `agent(`——在 178 个真实工作流脚本上实测，18.5% 曾被这样抬高。只影响新运行，不改写历史。
- **收工的团队成员被渲染成故障**（`6fd72ae`）——一个长命会话的容器队把全部 44 名成员平铺展开，`offline` 配红色 `destructive` 徽章，读起来像「40 个成员从没退出」，而实际上他们每一个都正常收工了。agent 行是刻意永不删除的（审计留痕，且 token 账就记在这些行上），所以折叠这件事属于视图层：活跃成员保持展开，收工的折叠成一行「历史成员 N」，点击展开；成员语境下的 `offline` 现在读作「已收工」，配中性徽章。全局的 `offline` 文案未动，因为在 Leader 行上它的含义是会话已结束。

### 变更

- **PyPI 分发线弃用并 yank**（`41292fd`）——自四月起 wheel 就停在 1.3.4，而仓库已走到 1.11.x，页面上却没有任何弃用标记：`pip install ai-team-os` 交给新访客的是一个四个月前的构建，它不含 `plugin/` 与配置资源，其安装后置步骤从来没有生效过，而且结构上也不可能生效（PEP 517 的 wheel 安装不执行任何代码）。全部 10 个版本现已 yank，理由指向 plugin 与源码两条安装路径，20 个文件全部确认。决定之前先做了测量：30 天内非镜像下载 46 次、最近 7 天 0 次，而同期 GitHub 仓库 14 天有 577 个独立克隆——pip 这条渠道并没有在承担分发。双语 README 一并勘误：roadmap 原先声称该线冻结于 1.2.0，实际上它一路发到了 1.3.4。

## [1.11.2] — 2026-08-03

一次**数据完整性补丁**。一场险情定下了主题：容器队清理器——比 token 账落到 agent 行上早发布两天——正在删除那些行上仅此一份的 token 归因账。本次发布把这条删除路径拦下（两道闸、两个不同的判据）、把已被一次清扫销毁的账逐字节复原、把派工身份钉死使同名派工无法互相覆写账目，并让名册工具回到 MCP 结果上限之内——至少让这类损伤变得看得见。对外的面原地不动：MCP 工具 **113**、REST 端点 **207**、机检 **I1-I14**。测试 **2,307 → 2,493**。

### 新增

- **清扫误删恢复工具**（`0faacd8`）— `scripts/restore_purged_container_team.py` 从三个独立源重建被清扫的容器队：身份快照、token 回采 journal、以及一份纯作复核的第三方备份（比对 8,557 个单元，零矛盾）。它的时钟制式闸对每个源读 `PRAGMA user_version`——取证推荐的那份备份实测取自 UTC 平移**之前**，原样恢复会往 UTC 库里塞进 **843 个墙钟时间戳**，且事后与真值不可分辨。行与账在同一个事务里落地，恢复出的队在任何瞬间都不会被清理器当成无账空壳。已在生产执行：复原 1 队 / 7 行 agents / 835 条活动与 **325,075,503 token** 的归因账（占全部已测量量的 4.74%），逐位验证；幂等重跑计划写入为零。
- **提交期分支所有权断言**（`399c078`）— 2026-07-10 事故的形态是提交无声落到另一会话的分支上，所以这道闸放在伤害发生处而非准备动作处。每个 agent 在某 checkout 首次提交时把所在分支记进 hook 自身的本地状态（不依赖 API——agent 计数实测在两种口径下都不可靠）；落到另一 agent 24 小时内记录的分支上则以退出码 2 拦下；切换自己的分支响亮警告；探测失败一律出声,绝不静默放行。
- **治理租约接管观测**（`9148423`）— 过期租约被新持有者认领时发出 `governance.lease_taken_over` 事件。刻意只做观测：租约表不留历史，接管到底发生没发生此前根本不可知。两周数据决定要不要上 fence epoch；零事件即不上。
- **派工身份判据**（`0202f24`）— `services/agent_identity.py`：一行 agent 只有两种情形可被复用——同一次 CC 派工（`cc_tool_use_id` 相同），或从未绑过派工且不挂账。`SubagentStart` 去重的三级按名匹配、建行前竞态兜底与 `_resolve_agent` 迟绑定全部改走该判据；复用绝不清空既有绑定（payload 里的空 id 是「未知」不是「无」）。
- **模板注册面 + 派工计划校验**（`fdecaa6`）— `services/agent_template_registry.py` 由两个 spawn 计划构造点共用。未知模板名**原样放行**,在计划顶层给出 `template_warnings`（含就近建议）——模板只是加速器不是白名单：合法集合是 CC 的实际注册面（模板 ∪ 内置类型，而内置类型不可枚举），所以校验只揭示、不拒绝、绝不悄悄偷换类型。一条 AST 级测试把现在与将来的每个 `launch_call` 构造点钉死在校验路径上——此前两次事故的形态恰恰都是「新增了一个没人想到要校验的构造点」。
- **记忆 v2.1**（`7a75886`）— 方向层存储上限即注入预算（分桶：global 1200 / project 1500 / user 300 字）。超配额写入被拒并返回该桶完整清单与「当轮整理后重试」协议，预算在写入时执行而不是在注入时静默截断。写入侧威胁扫描（不可见 Unicode 区段、注入模式、凭据形态——凭据绝不回显）；`memory_invalidate` 支持 `content_match` 子串定位；会议结论停止自动写入团队记忆域。
- **发布流程收口**（`b4b7fe2`）— `scripts/release_notes.py` 离线从 CHANGELOG 切片生成 Release 正文并与线上条目逐字节比对（`--check`）；`/os-release` 清单 skill 记明谁按哪个按钮；双语 README 补 CHANGELOG 入口。写于两次同型漏项之后——tag 推了数周,Release 条目才存在。

### 修复

- **清理器可能销毁不可重建的归因账**（`a6ccb67`、`6da695a`）— 容器队清扫随 v1.11.0（07-27）上线，token 列 v1.11.1（07-29）才落到 agent 行上，保留闸从未回头补：它问的是「还有谁引用这支队」（六张表），而账就挂在成员行自己身上。现在有两道闸：任何成员挂着 token 用量——或仅仅有 `tokens_measured_at`，因为测得零也是一次测量——即永不清理；任何成员还指着一份磁盘上未采集的 transcript 也不清理，因为该行是那份文件的唯一指针，删行等于静默关闭回采窗口。生产配对 dry-run 验证：拆闸会多删 9 支队，闸在恰好排除那 9 支。
- **同名派工覆写 token 账**（`0202f24`）— `find_agent_by_session` 是无 `ORDER BY` 的 `limit(1)`,`SubagentStart` 按名去重会把新派工焊到旧 offline 行上，随后 `SubagentStop` 就地覆写该行四层 token 列。现在行身份即派工身份（见新增）；`find_agent_by_session` 返回最新行。历史上被折叠的派工无法反推，在覆盖率口径注中如实披露而非重算。
- **名册工具在真实团队上事实失效**（`b2d1e21`、`57418c8`、`b543edf`）— 51 人团队上 `agent_list` 实测 67,766 字符、`team_status` 69,660，双双被 CC 的 MCP 结果上限（25,000 token；per-tool `maxResultSizeChars` 只管落盘阈值,解不了这个上限）拒绝。七个工具改走精简投影（51 人 `agent_list` → 1,982 字符；173 人 workflow 队 `team_status` 170,331 → 1,509；`workflow_get` 268,753 → 15,909）。offline 行折叠为计数加摘要,`include_offline=True` 是显式逃生舱；`fields` 管行宽、`include_offline` 管收行——契约上正交,因为一个自己就超限的逃生舱等于没有逃生舱。`event_list` 的 compact 窗口封顶 60 行。
- **模板身份在文件名与 frontmatter name 之间分裂**（`fd177b5`、`fcf33ab`）— 25 个模板 15 个 stem ≠ name；去重与分组按 stem 而 CC 按 name 解析，于是跨源重复被列两遍、15 个模板「列得出、点不开」。身份现在按 frontmatter name（stem 兜底），`get_template` 同样按 name 解析，分组按共享 stem 前缀族（6 桶而非 21 桶）——分组与身份正交。
- **Leader 用量采集不可证伪**（`f316f66`）— 五种结局塌缩成同一个 `None`,异常只落 debug 日志且几分钟内被轮转冲掉，「采集到底跑没跑」事后无从回答（链路本身实测端到端健康：53MB transcript 解析 0.209 秒、44 并发写零丢失）。现在每种结局带原因,强制采集失手以 WARNING 记录并发出 `LEADER_USAGE_CAPTURE_FAILED` 事件（红测试当场抓获 `EventType` 缺成员的潜伏 `ValueError`）,`cwd` 加入 `send_event` 必留字段——让 transcript-slug 兜底在它专为之而生的载荷剥离场景里真正生效。
- **回采 Job D 幂等**（`6b01045`）— 已测量行现在预先占住其 transcript 的代表权。此前重跑会把共享已采主 transcript 的幽灵行升格为写入候选，二次 `--apply` 将把同一会话的用量重复计入——在生产复跑验收中当场抓获。
- **fastmcp 供应链**（`0b34faf`）— 三处需求面统一钉 `>=3.4.5,<4`（`install.py` 此前完全未钉）；两处私有 API 触点换成公开 API；MCP `serverInfo` 报告 OS 版本而非库默认值。
- preflight 的 eslint 步骤在 `node_modules` 缺失时跳过，与 ruff 步骤同一语义（`4af4169`）。

### 变更

- worktree 隔离从 12 个扩到 **25 个模板中的 20 个**（`1ad471f`、`1c7d771`）— 判据：模板自述的交付物是否落在仓内文件上。`code-reviewer` 刻意不进——隔离会把被评审分支从直接读文件退化成 `git show`。
- 中文 CHANGELOG 按镜像全译契约回补 1.10.0 → 1.11.1（`fa4e61d`）— 六个版本,段落结构逐行对齐,数字与英文源机检比对。
- CLAUDE.md 新增工程陷阱段（`7b33b68`），其后凭生产实录扩充两条：删除路径必须先问「删了能不能重建」（`5d17904`）,从旧备份恢复必须先查时钟制式（`8e42a73`）。workflow skill 补结构化输出体量纪律（`7b33b68`）。

### 升级说明

- 升级后运行 `python3 install.py --update`：分支所有权断言位于 `~/.claude/hooks/` 下的 hook 副本中，只有安装/更新才会刷新。
- 无 schema 迁移。清理闸与接管事件随 API 重启生效。

## [1.11.1] — 2026-07-29

一次**不含新功能域的补丁发布**。三本台账一直在悄悄说错自己——时钟、token 口径、失败记录——本次发布让它们各自说出真实情况。对外的面几乎没动：MCP 工具 **112 → 113**（一个只读工具）、REST 端点 **202 → 207**、Dashboard 页面 **22 → 23**、hook 生命周期事件仍是 **15**（`WorktreeCreate` 退出，`TaskCreated` 进入）。增长发生在机检上——**I1-I8 → I1-I14**——因为下面每一条都属于会静默腐坏的那类断言。

有一条规则贯穿全部：**无数据不等于零**。空列并不是一次「测得为零」的测量，所以这里没有任何数字脱离它的分母与口径标签，而每一处仍然存在的缺口都在界面上明确声明，而不是被抹平。

### 新增

- **Token 用量归因 v1**（设计 `16ea751`；阶段 `77c7517`、`344593b`、`e195ffa`、`d273911`、`41cc55c`、`1858277`）— 本次发布中最大的一块工作，而它的开场是先否掉自己的标题。「186M token 已经在数据库里，只差一个视图」是错的口径：`workflow_agents.tokens` 是**末次上下文水位**（单个快照），而把 transcript 的每次请求用量求和才是**实际消耗**。在同样六个 agent 上实测，两者相差 **5.4-25.5 倍**（在同时带两个口径的 11 行上聚合为 42 倍），若把它们相加，就会在 token 计数上重演本次发布正在时间戳上修掉的那起混合单位事故。因此 `metric` 被提升为一等维度——`TokenMetric`（`usage_sum` / `ctx_last`），任何地方的 token 数字都不得脱离它的口径标签——而类型层**完全不带 total 字段**：四层里 95.6% 是 cache-read，一个孤立的总数不过是 cache-read 计数的伪装。
  - **采集**（`6ae5b98`、`41cc55c`）— transcript **按 requestId 解析：组内取末次快照，再跨组求和**。这是唯一容易搞错的一环。一次 API 调用会按 content block 逐块吐出 assistant 行（实测：79 行、17 个唯一 requestId），`output_tokens` 随流式推进不断攀升；朴素的逐行相加把 input 从 12,185 虚增到 72,556、cache-read 从 1,289,742 虚增到 5,105,773。子 agent 在 `SubagentStop` 处测量。Leader 自己的 session 是一个持续累积的活文件，因此按**快照覆盖写入、绝不累加**，在 `Stop` 上节流（45.1 MB 时一次全量解析耗 190 ms，且只会更大），并在 `SessionStart` / `SessionEnd` / `PostCompact` 强制写入。transcript 缺失时返回 `None`，绝不返回零。
  - **链路**（`344593b`）— project → session → workflow → agent 这几跳完全不需要新增采集：它们早已编码在 transcript 路径里，在已记录的 **1,923 行中 1,923 行**都能解析出来。真正卡住它们的是 `agents.session_id` 在 2,567 行中有 2,566 行为空，而病因是活的——`_startup_reconciliation` 在**每次 API 启动**时都清空该列，依据是「OS 重启意味着那些 CC session 已经没了」。这个前提永远不成立：API 恰恰是*被*一个活着的 session 重启的。重复的 Leader 行也出自同一次擦除，因为 Leader 复用是按 session 查自己。
  - **task 边**（`e195ffa`）— 一个 `task_id` 列根本不可能被填上（`SubagentStart` 不携带任务标识），而填不上就会被读成「没花 token」。绑定改为寄生在已经发生的记账动作上——`task_memo_add` / `task_update` / `report_save` 都同时携带任务 id 与作者——并落在既有的 `knowledge_links` 表上。作者解析**限定在当前 session 范围内**，因为 `agents.name` 可证明不唯一（同一个 Leader 名字在三周内横跨 79 个团队、共 117 行），全表匹配会静默地跨时间绑错。task 级覆盖率如实上报，它目前是链路上最窄的一跳。
  - **回填**（`d273911`）— v1 里唯一只能在此刻做的一块：计费口径采集于 2026-07-28 上线，在它之前那约 1,900 次派发的 transcript 仍在磁盘上，且 `transcript_gone` 实测为 0 行。1,936 份 transcript / 958 MB 在 5.1 s 内解析完；子 agent 归因覆盖率 **0.7% → 78.5%**。三条硬约束，每条都由机检背书而不是口头承诺：绝不触碰 `ctx_last` 列（写白名单 + 一处 assert + 逐行 sha256 指纹配事务回滚）、覆盖率窗口绝不与实时采集合并、默认 dry-run 且强制留 journal 并保证结构性幂等。
  - **界面**（`1858277`）— 一个 `/usage` 诊断页，五个板块按优先级排序：覆盖率矩阵置于首位且不可折叠，其次是未归因下钻抽屉（四个原因码，逐个标注可否恢复），然后是按 project → session → workflow run → agent 逐层下钻的已归因明细，一张标明为一次测量而非台账的单次实测卡，以及一份常驻的口径术语表。**刻意在任何地方都不设总计行**，而且页面用文字把这件事写出来——否则缺失的合计会被读成疏漏。三个只读端点（`/api/usage/scopes`、`/unattributed`、`/probe`）与阶段 2 的两个端点会合，另有一个新 MCP 工具 **`usage_attribution`**，把同样的数字连同同样的分母一起交给 agent。
- **HTTP 请求级台账**（`b5015ed`）— 「没人调这个工具」这个判断此前恰好只有一个采集面：CC 侧的 MCP 工具调用观测。但每个 MCP 工具、Dashboard、hook 与脚本都是通过 HTTP 打到同一批端点，所以那一个面上的零，无法把「没被用过」和「在别处被测到」区分开。现在新增第二根轴，按 **method × route template × source** 计数，每小时写一条 `api.request_rollup` 事件。它的三条约束都是既有红线而非捷径：不加新表（I10 把「声明了但库里没有」判为致命，而生产不可能仅为建一张表就重启）、不写逐请求行（事件表已经 50K+）、不设定时器（本仓库不保留后台守护，所以桶是惰性滚动的——下一个请求发现小时变了才滚）。
- **CC task 观测点**（`2e2fffc`）— task 桥自身没有遥测：它触发过多少次、过滤掉了多少行，都不可观测，于是「这座桥还活着吗」根本无法回答。`TaskCompleted` 现在同时发出 `cc.task_completed`，`TaskCreated` 注册为仅作分母（`observed_only`），而 `TaskStop`——实测 40 次调用且仍在日常使用中，因为停掉一个后台子 agent 用的*就是*这个工具——升格为 **PreToolUse** 上的一等 `cc.task_stopped` 事件，这是当调用可能连回执一起带走时唯一保证会触发的时点。记账仍只在完成时发生，沿用此前裁定。
- **失败观测上状态机**（`e58a388`）— `EventType.TASK_FAILED` **自声明之日起就没有活的写入方**：它唯一的发出点待在一条已退役、零 importer 的编排路径里，而通知白名单与默认设置都还引用着它。于是失败只有在 agent 主动上报时才被知道——而 agent 被 kill、卡住、或静默翻成 failed 时，恰恰不会上报。`repository.update_task` 是任务状态机在存储层的唯一入口，所以事件就在那里发出，且仅在*转入*失败时发，并打上 `detected_by=state_machine`，以把观测与自述区分开。分析与诊断结果也一并记录，于是「这次失败到底有没有被诊断过」才成为一个可回答的问题。
- **MCP 工具可发现性**（`e74aab9`）— 在 tool-search 时代，CC 靠文本检索加载 schema，因此一个没有描述的参数既搜不到也猜不出。338 个参数里有 10 个的描述从未抵达发布出去的 schema——不是漏写，而是 `limit / offset: Pagination.` 这类多参数合写行，在源码里看着完整，却被解析器整行丢弃。I9 用运行期反射而不是 AST 来查这件事，因为两种情况下源码看起来都没问题。server instructions 从 121 字节的名词清单重写为 1,923 字节，按能力 → 入口工具组织，由测试钉死在 ≤2KB，并禁止宣传不存在的工具。

### 修复

- **本机每一次 worktree 隔离派发都在失败**（`743db40`）— `WorktreeCreate` 是一个**接管型** hook：注册它就等于替换掉 CC 默认的 git worktree 创建，而一个不返回路径的 hook 意味着创建失败。它此前被当作观测点、与 `WorktreeRemove` 一起注册，而 `send_event` 只负责看。直到第一次真实使用才出事，因为在此之前没人用过这种形式——这同时也让「worktree 事件为零」这个曾被当成需求信号的读数退役。三个注册面全部移除；`WorktreeRemove`（真正的观测 hook）保留，创建改由探测 `git worktree list` 来观测。
- **台账自身数据里的三处真实损坏**（`b4ed691`）— **(1)** 生产库 18 条 `session.compact_checkpoint` 行里有 14 条是测试残留：一个单测把真实 hook 当子进程跑，而 hook 找不到端口文件时会 fallback 到 `localhost:8000`——测试对 HOME 的覆盖恰好保证了它找不到。守卫放在唯一写入口 `repository.create_event` 上，对保留前缀身份（`test-` / `demo-`）采取丢弃并告警而不是抛异常，因为一本拒收假数据的台账不能把写入方一起搞挂。只修那个单测，等于放任每个脚本、每次 smoke 跑和每场 demo 继续重演。**(2)** `compact_summary` 被 payload 体量闸门剥掉，于是 checkpoint 落库成 `{trigger:"", summary_chars:0}`；现在长度改在 hook 侧算好，作为必要字段随行——正文按设计从来不存，如今也不再过网络。**(3)** `decision.user_asked` 读的是单数 `question`，而真实 payload 携带的是 `questions` 数组，于是六条生产裁定入库时 question 与 options 皆空，内容埋在 answer JSON 里。
- **数据库里有两个时钟**（`7bfd355`，随后 `e5cb620` / `4e4bd65` / `dc30b71` / `09c50af`；设计 `8937c91`）— SQLite 写入时会静默丢掉 aware datetime 的时区偏移，于是库里存的是按**两个不同时钟**写下的 naive 字符串：核心域用本地墙上时间（45 列、320,866 个非空单元），生态域用 UTC（37 列）。每个域各自自洽；**跨域比较**返回的答案错八小时，且什么都不报。一次审计在同一批里就发现三处这样的比较点，而用户可见的症状是生态页显示的时间早八小时。修法不是把 `datetime.now()` 搜索替换掉——那只能治这一轮：在存储边界设唯一转换点（`UtcDateTime`），提供一个纯标准库 hook 也能用的时钟模块，前端设一层统一解析层，替换掉散落在 27 个组件里的 73 处裸 `new Date()` 调用。此后，任何残留的裸墙上时间调用一旦与存储值比较，就地抛 `TypeError`——原本静默的失败模式现在是响的——而 I11 负责挡住第二个时钟被手写回来。针对存量行的迁移脚本默认 dry-run，并针对混合库做了加固：它**逐行**识别并排除已经按 UTC 写入的行，而不是整列平移；要求提供 journal 且拒绝覆盖已有的 journal；打上 `PRAGMA user_version` 使第二次 apply 被拒；回滚由逐行指纹校验。
- **生态打标吐出的派工方案跑不起来**（`cf5b78e`）— 生成的 `launch_call` 指名了一个 `researcher` 模板，而它既不在 plugin 的 25 个模板里、也不在 CC 内置里，并且还在传已弃用的 `team_name` 参数。两个默认值在 service、MCP 与 API 三层各自独立硬编码，所以只修一处会被下一处覆盖回去。这个参数是整条链路删除，而不只是从 payload 里删掉：一个看着可配、实际被忽略的旋钮，比没有旋钮更糟。
- **三个 workflow 团队「活跃」了 22 天**（`344fa89`）— reaper 对 workflow 团队唯一的出口要求成员数为零，于是一个有成员（全部 offline）的团队根本走不到那个分支，而豁免又把最后一条出路堵死。豁免现在改为「有未完成的 run 时豁免」，而不是「有成员时豁免」，两条 run 关联路径都检查，任何查询失败都判定为*不关闭*。

### 变更

- **所有面向模型的 prompt 按一条规则审过一遍**（`607df71`）— 读者是同级模型，所以只陈述它无法知道、也无法推导的东西：用户裁定、项目事实、已弃用参数、事故生出的规则。其余全部删掉。由此派生出四条规则——不解释能力、不偏好任何派工方式、不讲历史叙事（那属于本文件）、不做常识提醒。建议类规则 35 → 23 条，每次派发的静态注入 1,083 → 491 字符，24 个 agent 模板末尾追加的行为绑定段落全部移除：它逐字重复了 `SubagentStart` 已经注入的内容，且其中 22 个还是字节乱码。此前钉死原文措辞的测试改为断言语义。一次跟进（`889c601`）移除了最后一处编排偏好：Agent 派发与 Workflow 派发并列呈现，由 Leader 决定。
- **六项新增机检**（`e74aab9`、`e615e63`、`dc30b71`、`77c7517`、`d273911`）— I9（每个 MCP 参数在*发布出去的* schema 里都带描述）、I10（ORM 声明的表 vs. 真实数据库，刻意不对称：声明了但库里没有是致命，库里有但未声明只是警告，因为退役的表是冻结而不是删除）、I11（只有一个时钟）、I12（用量界面允许出现的单位白名单——token 分层、计数、毫秒、百分比——用白名单而不是禁用词表，因为禁用词表在它漏掉的第一个写法上就会失效）、I13（同一屏内没有不带口径与分母的 token 数字）、I14（回填安全性，按*行为*检查：一个真实临时库、一次真实 `--apply`、禁改列上真实的逐行指纹，因为文本扫描看不见运行期拼出来的 SQL）。每一项都用故障注入做过红测，不是假定它成立。

### 升级须知

- **部署顺序是承重的。**本次发布的代码按 UTC 读写；面对一个未迁移的数据库，核心域时间会**晚八小时，且没有任何可见症状**（实测：本地 10:24 创建的团队渲染成 18:24）。先备份，再在与部署同一个窗口内执行 `python3 scripts/migrate_timestamps_utc.py --apply --journal <path>`。脚本默认 dry-run，拒绝跑第二次，并可依据自己的 journal 回滚。
- **可选的历史恢复**，两者均默认 dry-run：`scripts/backfill_token_usage.py`（早于采集上线的那批派发的计费口径用量——随着 transcript 老化淘汰，这个窗口会关闭）与 `scripts/backfill_agent_session_ids.py`（session 身份与 transcript 路径）。
- 执行 `python3 install.py --update` 摘除 `WorktreeCreate` 注册——**如果你使用 worktree 隔离派发，这一步是必须的**，因为只要它还注册着，派发就会失败——并加上 `TaskCreated`。
- 重启 API 以启用 `agents` 的新列（四个 token 分层、测量时间、`tokens_source`）。

## [1.11.0] — 2026-07-27

本版是一次**把 OS 重新对齐到 Claude Code 新能力面的次版本发布**。v1.10.3 一路收缩工具面，直到每个留下的工具都真有意义；这一版反向而行，把 OS 没盯着的这段时间里 CC 长出来的东西接回来。工具面不动（**112 个 MCP 工具，不变**）——这里的一切都发生在观测侧：hook 生命周期事件 **11 → 15**，REST 端点 **199 → 202**，以及一处刻意的减法（纯心跳彻底不再产生事件行）。

打底工作是实测而非回忆：CC v2.1.219 的完整 hook 事件集是从二进制的 zod 字面量里提取出来的——**31 个事件**，其中 OS 现订阅 15 个——下文每一处 payload 形状都用同一方法核过。

### 新增

- **CC session registry 桥接**（`e2bb10f`）— `api/session_registry.py` 读 `~/.claude/sessions/<pid>.json`，也就是 CC 自己按进程维护的 session 记录。它比 OS 已有的两路信号都更直接：带真实 pid 和 CC 自己的 idle/busy 状态；且不同于团队目录的 `leadSessionId`——那个只在创建时盖一次、此后永不重写——它能跨 session 更替跟住同一个进程。三处陷阱是在代码里处理掉的，不是假设它们不存在：时间戳既可能是 epoch 毫秒也可能是 ISO 字符串（二进制里两条代码路径都在）；`procStart` 按 UTC 渲染，与 `ps` 比对会整整错开一个时区而假性不匹配，故刻意不做解析；`session_alive()` 把 `None`（「从未注册」）与 `False`（「进程已消失」）分开，于是缺席永不被读成死亡。**判活裁定不变**——registry 与 transcript-mtime 那一路并行运行，只在两者不一致处记 `session.liveness_divergence`，并节流到每 session 每 10 分钟一条，因为一项观测绝不能自己变成这一版正在移除的那种事件洪水。
- **`TeammateIdle`**（`e2bb10f`）— 作为纯观测订阅（`cc.teammate_idle`），从不写 agent 状态。解析按会话内精确名匹配：通用解析器的末端是「无 CC agent id，故为主 session，故为 Leader」，这条对工具调用是对的，在这里是错的——它会把某个 worker 的空闲信号记到 Leader 名下。
- **压缩检查点，这次真的实现了**（`928e290`）— `PreCompact` 冻结 OS 侧的作业全景，`SessionStart(source=compact)` 再把它交还回来。刻意的取舍：**不存 CC 的 `compact_summary` 正文**。那份摘要在压缩后本就已在模型上下文里；被压缩的 Leader 真正丢掉的是 OS 侧状态——哪些 agent 在途、任务墙上还开着什么、哪些决策正排队等用户——而这些早就在数据库里，只是没人去问。hook 只上报；快照在服务端从数据库组装，于是 hook 保持纯 stdlib，也不可能因为漏查一处而让检查点残缺。注入严格限定在 `source=compact`；另外四种 source（`startup` / `resume` / `clear` / `fork`，已对二进制核验）一个字都不给。`PostCompact` 作为回执订阅，因为 `PreCompact` 触发并不证明压缩真的发生了——用户可以中断——而没有回执，被取消的压缩与真实压缩无从分辨。只记摘要长度，绝不记正文。落成事件而不是新建一张表：压缩是低频动作（作者机器上 23 天 159 次），而一条 append-only 的带时间戳流，恰恰就是检查点本身。
- **四处观测盲区闭合**（`1ddddeb`）— **Worktree**（`WorktreeCreate` / `WorktreeRemove`）：本仓自己的并行纪律要求第二个及之后的会话必须用 worktree 隔离，可 OS 连一个 worktree 的出现或消失都看不见。两个 payload **不对称**——Create 只带 `name`，Remove 只带 `worktree_path`——所以各按各的形状记录，不假装它们能配对。**后台任务**：`api/background_jobs.py` + `GET /api/hooks/background-jobs` 读 `~/.claude/jobs/<short>/state.json`，因为 CC 的 `--bg` 守护 session 根本不经过任何 hook 注册，而且前台窗口关掉后还在跑；没有这一路，守护进程正干活时项目摘要却报告没人在工作。「还在运行」由 `firstTerminalAt` 的*缺席*判定，而不是去匹配 `state` 字符串——二进制里没有任何一处把这些值枚举齐全，白名单迟早会把某个没见过的终态读成活着。**Plan 模式**：`ExitPlanMode` 的 plan 正文完整保留（`decision.plan_presented`）；此前一整份 plan 只以 200 字符的 `input_summary` 幸存。**Skill 与 AskUserQuestion**：`_extract_input_summary` 新增一张字段表，覆盖 13 个工具：它们的关键信息既不在 `description` 也不在 `command` 里，于是一路落到通用 fallback——横跨 48K 条工具事件的一整墙截断 JSON。`AskUserQuestion` 另外把问题、选项与所选答案完整留存（`decision.user_asked`）：30 天 27 次人类裁定，每一次都是后面一切的依据。（这种反差是刻意的——每天数万条的心跳在同一版里停止写入；而这些是低频高价值的，所以整份存下来。）
- **CC teammate 消息只读镜像**（`621d099`）— `SendMessage` 的收件人与正文落成 `cc.message_sent`，正文截到 4,000 字符并同时记下真实长度。单靠 `cc.tool_use` 看不出一条消息是发给谁的。镜像就只是镜像：一条回归测试钉死它绝不写入 `channel_messages`。
- **Dashboard 事件类型筛选覆盖新增族**（`1ddddeb`）— `decision.*`、`session.*` 与 `workflow.*` 此前只能在「全部」里滚动才能看到。

### 修复

- **SessionEnd 把 session 身份抹掉了**（`91e07ad`）— `_on_session_end` 写了 `session_id: None`——这是把一次状态变更施加到身份字段上。连带后果比这个 NULL 更糟：`SessionStart` 复用 Leader 靠的是 `find_agents_by_session()` 查回来，抹掉之后，恢复的 session 找不到自己的 Leader，于是**每次都在同一个团队里再造一行 Leader**。生产库累积了 120 行这种记录，其中 11 行出自同一天，3 行挤在同一个团队。session 结束只应带动 `status`。
- **`Stop` 在把别的 session 的活 agent 下线**（`91e07ad`）— 模式 2 的全局 fallback 扫的是**数据库里的每一个团队**，把最近 10 分钟内活跃过的 busy agent 一律下线，而它的触发条件——「正在停止的 session 自己没有 busy agent」——恰恰就是一次普通 Leader 收尾的样子。抓了个现行：本会话自己的一个 agent 在 17:27:10 工具调用中途被下线（`trigger=stop_global`）。这与 `SessionEnd` 上已经修过的那次跨 session 误伤是同一个；`Stop` 被漏掉了。选择彻底删除而不是收窄条件，因为这条分支只可能*减少*下线判定，而落单者本就是 reaper 与 SessionEnd 的职责。
- **CC 任务桥接一条任务都没镜像过**（`167d801`）— 数据库里没有任何一行带 `cc-task` 标签。字段名一直是对的；原因是 `TaskCreated` 直到 v1.10.3 的注册面统一才第一次被写进 `settings.json`，所以这个 hook 根本从未触发过。这重新定义了这项工作——不是修一座在役的桥，而是在它首次承载流量之前把设计改对。现在改为在**完成**时记账（`TaskCompleted`，payload 形状完全相同），且只镜像有负责人或有依赖链的任务；依赖信息不在 hook payload 里，因此从 CC 自己的 `~/.claude/tasks/<team>/<id>.json` 读。项目缓存从单个全局值改为按 cwd 分桶：多个项目的 session 同时在跑时，谁先解析出来就算谁的，接下来五分钟里其他人的任务全落进那个项目——这不是罕见竞态，是必然。服务端 `tasks` 新增 `cc_task_id` 并做幂等创建，`TaskCreateBody` 新增 `assigned_to`——桥接一直在往一个会静默丢弃它的模型里 POST 这个字段，等于保证了镜像出来的任务永远不可能有负责人。
- **一个 CC 进程，两个容器团队**（`41bc433`）— 由于 CC 从不重写团队盖下的 session id，一个不断开新 session 的进程会每个 session 留下一个已完成的 `session-<sid8>` 空壳。按裁定，归属逻辑一律不动，也不重新引入 cwd 猜测。改由 reaper——搭它已有的 tick，不新增调度器——清理 7 天以上的空壳，且只清空壳：团队必须两个标记都判定为容器、已经完成、没有 busy 或近期活跃的成员，且不携带任何任务、会议、报告、定时任务、唤醒 session 或 workflow run。成员及其活动行随之一并清掉。团队页按两种精确信号把同一进程的容器归到一组（创建时从 registry 盖下的 pid，或实时读 registry），凡是证明不了的就各自独立摆着。cwd 加启动时间的匹配方案是被实测否决的，不是被原则否决的：同一目录下两个进程启动相隔 1.0 秒，而某个团队目录的创建时间戳正好落在两者之间。

### 性能

- **纯心跳不再写事件**（`b1e0f26`）— `agent.updated` 曾是 **112,349 行，占整张 events 表的 47.4%**；其中唯一变化只有 `last_active_at` 的那一部分占 94,029 行（39.7%）。动手之前每个消费方都核过：StateReaper、`wake_actionable`、`wake_manager` 与 watchdog 一个都不读它——心跳检测一直是走 `agents.last_active_at` 这一列的。这条路径还是经 `repository.create_event` 写入、绕过 EventBus，所以它也从未驱动过 WebSocket 刷新；UI 是靠 `cc.*` 事件刷新的，这让「Dashboard 会停止更新」成了一个被代码证伪的担忧。在隔离实例上回放同样的流量、前后连测：**改前 177 条事件，改后 86 条**，纯心跳 91 → 0，全程两个 agent 的 `last_active_at` 都正常推进。上下文水位更新刻意保留——那是可解释的状态变更，不是心跳。历史行不删除。

### 变更

- **机检追上了它本该数的东西**（`7fe0cb2`）— I6 新增第五条硬等式，钉住 REST 端点数，取数来自 `app.openapi()` 而不是 grep：静态 grep 数出 195，而路由表说是 199，多方法路由与被包装的装饰器全丢了，而钉住一个错数字比不钉更糟。I8 从「只查小节标题」扩展为扫描两份 README 里每一处带数字的生命周期事件表述，起因是同一个数字被发现在能力小节与目录树里各自独立烂掉。两条都是手工红测过的，不是假设过的。把这一步放在批次的**最前面**而不是最后，在同一批里就三次回本：八处 README 锚点漂移，接着 199 → 201，再接着 201 → 202，每一次都在它刚坏掉的那一刻被抓住。

### 升级须知

- 跑 `python3 install.py --update`，把四个新增生命周期事件（`TeammateIdle`、`PostCompact`、`WorktreeCreate`、`WorktreeRemove`）注册进 `~/.claude/settings.json`。同一文件里已有的第三方 hook 会保留。
- 重启 API 以接上 `tasks.cc_task_id` migration 与新的事件面。

## [1.10.3] — 2026-07-27

一次工程治理发布：**无新功能域**。一轮完整的 OS 与 Claude Code 对齐审计（10 个并行取证 agent，随后 8.5 个整改批次）查明：相当大一部分工具面早已悄悄失去意义——有的子系统存储自诞生起整个生命周期为空，有的工具唯一效果就是写出无人读取的行，还有的 hook 在每一次工具调用上都启动一遍，只为判定自己无事可做。下面每一处移除都有生产实测背书，而不是「看着没人用」。全发布净效果：296 个文件，+11,331 / -22,002 行，MCP 工具面 **168 → 112**。

两项用户可见的行为变更值得点名：权限询问回来了（此前 OS 在静默自动批准五类工具），以及经团队创建的任务现在会出现在该项目的任务墙上。

### 移除 — 工具面 168 → 112（退役 57 个，合并新增 1 个）

- **pipeline 域整体移除**（`792e8ef`）— `pipeline_create` / `pipeline_advance` / `pipeline_status`、`src/aiteam/pipeline/`（9 个文件）、`loop/pipeline.py`、pipeline 的 REST 路由、`autopilot` skill，以及 `pipeline_gate.py` / `autopilot_auto_stop.py` 两个 hook。`pipeline_gate` 注册在**无 matcher** 的 PreToolUse *与* PostToolUse 两组上：每次工具调用多起两个进程，守的却是一份冻结在 2026-06 的白名单——autopilot 一旦打开，它会当场拦掉 CC 现有的原生工具。唯一能给它上膛的 `/pipeline/v2/autopilot` 路由已先行移除。刻意保留：`pipeline_stage_history` 表与 ORM（append-only 历史，停止写入，不 `drop_table`）、`tasks.config['pipeline']`，以及软退役的 `task_type` 参数。
- **loop 状态机、调度器与心跳**（`5849317`）— `loop_start` / `loop_pause` / `loop_resume` / `loop_advance` / `loop_next_task` / `loop_review` / `loop_status`、`scheduler_create` / `scheduler_list` / `scheduler_pause` / `scheduler_delete`、`agent_heartbeat` / `watchdog_check`。实测：14 个调度工具在 21 天里被碰过 6 次，全是 smoke 测试；loop 状态机每 60 秒对每个活跃团队做一次不可达的 DB 往返，只产出 191 个空闲空壳；心跳目录从未被创建，而且本来也不可能工作——CC 子 agent 是一次性进程，从不轮询。`WatchdogChecker` / `WatchdogRunner` / `completion_verifier` 保留——消失的只有基于文件的心跳。`loop_states` 与 `scheduled_tasks` 停止写入，但不删表。
- **团队与 agent 陷阱工具**（`cb8e147`）— `team_create`（连同 `POST /api/teams`）、`agent_register`、`agent_trust_scores` / `agent_trust_update`、`team_setup_guide`（合并进 `agent_template_recommend(task_type=...)`）。`team_create` 造出的团队没有 `kind` 键，落在 reaper 的豁免之外，而 CC 又从不为它创建 `~/.claude/teams/<name>/` 目录——建一个，下一轮清扫就丢一个。`agent_register` 在 2,396 个 agent 中产出的行数恰好是 0。`agents.trust_score` 列保留，`auto_assign` 仍按它加权；消失的只是那条从未被调用的打分链路。
- **base 域**（`6cef48f`）— `pattern_record` / `pattern_search`（存储在其整个生命周期里都是空的，于是「过往执行模式」注入块在每次派工时都是一次注定空白的 API 调用）、`phase_create` / `phase_list`、`os_report_issue` / `os_resolve_issue`（历史上 0 条 issue 被提交过）、`send_notification`（它的 webhook 配置文件从未被创建，调用只可能失败）、`cross_project_send` / `cross_project_inbox`、`team_knowledge`（仅 MCP 工具——repository、REST 端点与 Dashboard 全部保留）、`git_auto_commit` / `git_create_pr` / `git_status_check`（agent 本就有 Bash，三层 git 包装只会收窄 CC），以及 `ecosystem_recipes`（合并进 `find_skill(level=2, category="integration")`）。
- **观测空壳**（`3faf81e`）— `prompt_version_list`（仓库里从没有任何地方调用过 `/track`，于是 `/versions` 永久为空，Dashboard 对每一行的三列都渲染成 "-"）、`error_budget_status` / `error_budget_update`（数据目录在其 17 天的生命周期里始终为空）、`guardrail_check` / `guardrail_check_payload`（**仅移除薄 MCP 包装层**——`api/guardrails.py` 与 `InputGuardrailMiddleware` 未动；真正的 guardrail 在 HTTP 层强制）、`file_lock_acquire` / `release` / `check` / `list`（锁文件实测每一次运行都是 `{}`）。hook 侧的编辑冲突检测与 `get_file_hotspots` 保留——它们读的是真实编辑事件，不是锁文件。
- **task 域**（`a4f5e9c`）— `task_decompose` / `task_subtasks`（整个数据库里 0 条子任务）、`task_auto_match`（在 CC 的按需派工之下，根本不存在可供匹配的空闲 agent 池）、`what_if_analysis` / `task_compare`，另有两处合并：`task_replay` → `task_execution_trace(include_stats=True)`、`taskwall_view` → `task_list_project(team_id=...)`。四个 REST 端点保留。
- **ecosystem**（`fa1a09a`）— `ecosystem_data_source_create` / `ecosystem_scan_profile_update`（空实现桩），以及 `ecosystem_pin_active` / `ecosystem_unpin` / `ecosystem_mark_no_value` / `ecosystem_clear_manual_status` 四者合并为单一的 **`ecosystem_repo_manual_status(repo_id, status, ...)`**。`ecosystem_mark_as_reference` 刻意*不*合并——它通过 `deep_review_id` 驱动 Stage-3 漏斗，与按仓的手工状态覆盖是两回事。
- **第四个 hook 注册面**（`82479f7`）— `src/aiteam/hooks/install.py` 与 `aiteam hooks` CLI 组：它把注册写进**项目级**的 `.claude/settings.local.json`（7 个事件、只有 `send_event.py`、matcher 已过期），并整键覆盖该文件的 `hooks`。与全局链叠加后，`send_event` 每个事件触发两次。按独立职责复核：一项都没有。*若你曾运行过 `aiteam hooks install`，那个项目的 `.claude/settings.local.json` 至今仍在重复触发——清理提示见 `/os-hooks`。*
- **`scripts/install.py`**（`a2893ed`）— 自 2026-07-22 起它就只是个空转重定向，但其中的 `HOOK_EVENTS` 仍是第二张、且在漂移的注册表。同批移除：`task_completed_gate`（结构性死代码——CC 的任务 id 是整数，OS 的 id 是 UUID，于是 `/api/tasks/<int>` 恒 404，又被一个兜底 `except` 放过去）、`CORE_TOOLS` / `ADVANCED_TOOLS` 两份死清单（85 行，点名了 6 个从不存在的工具），以及 `continuous-mode` skill 目录。
- **仓内过期 agent 模板**（`906bcc3`）— `.claude/agents/` 下的 22 份副本；其中 16 份仍写着 `model: sonnet`，且无一携带 `disallowedTools`。CC 解析模板的顺序是 project > user > plugin，因此这个目录在本仓库内抢占了权威的 plugin 版本。移除它之后回退到完整的 25 份 opus 模板集。

### 修复

- **权限裁决交还 CC**（`6899f3c`）— `workflow_reminder` 此前在**每一次** PreToolUse 调用上都写 `permissionDecision=allow`。这个字段是可选的表态，优先级高于用户自己选定的权限模式，于是 `default` / `plan` / `acceptEdits` 全被覆盖，Agent / Bash / Edit / Write / Workflow 的权限询问被静音——30 天内 43,605 次调用。**本次发布起询问回来了。**
- **hook 超时差了 1000 倍**（`6899f3c`）— CC 文档里 hook 的 `timeout` 单位是*秒*（command 默认 600）；而全仓一直按毫秒写，于是 `3000` / `300000` 实际意味着 50 分钟到 83 小时——超时保护形同虚设。现按实测运行时长重定基线（`session_bootstrap` 0.20s → 15、`send_event` 0.08s → 5、`workflow_reminder` 0.09s → 5、`auto_install` → 180），`hooks.json`、`install.py` 与示例三处同改。
- **项目归属竞态**（`4ae1539`）— 在某个项目里干活的 agent 被记到了另一个项目名下，错误路径还被渲染进它的系统提示。根因不是 SubagentStart hook，而是 `deps._auto_create_projects`：它在**每次 API 启动**时，把所有无归属团队批量绑到与 *API 进程自身的* `os.getcwd()` 匹配上的那个项目，匹配不到就回退到 `existing_projects[0]`。API 进程的 cwd 是共享全局状态。两个症状同源——agent 行与提示里的 `{project_path}` 都继承自 `team.project_id`。现改为按团队、从该团队自己的成员（Leader 优先）解析，宁可让团队保持无归属也不猜。随附 `scripts/repair_team_project_attribution.py`（默认 dry-run）。
- **经团队创建的任务没有项目**（`c0a2e82`）— `task_run` 与另外三个入口创建任务时 `project_id = None`，于是 `GET /api/projects/{id}/task-wall` 从来看不见它们。修复落在唯一咽喉点 `repository.create_task`（显式参数 > 所属团队的项目 > 请求 scope），而不是去补四个调用点。
- **ecosystem 队列死锁 17 天**（`fa1a09a`）— 生产实测：74 行处于 `queued+claimed`，可认领的为 0。认领此前是没有过期的永久占位，于是一个死掉的子 agent 就能把一行对所有认领方永久藏起来。预写 `claimed_by` 是刻意设计（它防止 tick 派发与拉取式认领抢同一行），予以保留；改法是让它变成**租约**——`STALE_CLAIM_TTL_SECONDS=3600`，取值高于 600s 的 Stage-0 超时和 45 分钟的深扫 watchdog，因此绝不可能从活着的 worker 手里抢走活。同时修掉一处潜伏的格式 bug：裸 SQL 写的 `isoformat()` 时间戳与 ORM 写入的在字符串层面不可比较。
- **浅扫审批什么也没派出去**（`fa1a09a`）— 批准端点自己手搓评审记录行，**不带派工 prompt**，随后 `tick()` 因为这些行已存在而跳过整批，返回值又被一个裸 `except` 吞掉。批准出来的是一批没人能跑的活。现统一走 `worker.dispatch_batch`；快照损坏时以 500 大声失败，而不是被静默当成空。
- **`ecosystem_index_update` 被已清空的表卡住**（`fa1a09a`）— 针对 `data_sources` / `scan_profiles` 的硬校验把这个工具和它下游的四个 diff 工具一起挡死。配置现改为从 settings 读，步骤 3b（1000）与步骤 4（5000）互相矛盾的阈值也已对齐；失败的 `gh` 查询返回 `query_errors`，不再被吞掉。
- **七个「认错对象」bug**（`2238315`）— 全是同一种病：用来自另一个非权威源的键去认对象。空参数的团队解析会静默选中 `active_teams[0]`，而它实际上是最新的那个 per-run `workflow-*` 团队，于是会议 / 知识 / 活动类工具全绑到了错的团队上；`inject_subagent_context` 在回退分支里把**父 session 的**第一条用户消息当成派工 prompt 来读；`send_event` 拿模板名去匹配自定义成员名；`project_create` 接受没有分隔符边界的裸前缀根路径（`/Users/cron` 能认领 `/Users/cronus/...`）；`delete_project` 漏了 `scope='team'` 的记忆，清理事件时用的惰性子查询在真正执行时永远已经是空的；`decision_log` 有两处分支拿带前缀的工具名去和裸字面值比较，其中一处比的还是一个从不存在的工具名。
- **`team_briefing` 事件与按项目的事件过滤**（`cb8e147`）— 旧谓词 `entity_id IN team_ids` 在 229,110 行事件里匹配到的是 **0** 行，因此照字面加上过滤条件反而会把简报清空。新的 `_team_scope_clause` 覆盖了实际在用的全部四种归属形态，同时修好了 `GET /api/events?project_id=`——它此前一直静默返回空。
- **两条安装路径装出两套系统**（`a2893ed`）— 源码安装器注册的事件比 plugin 的 `hooks.json` 少 4 个，matcher 也对不上。`install.py` 新增 `HOOK_SURFACE`（11 个事件 / 17 条注册项）作为唯一权威，并从 append-only 改为「先清掉自己的条目，再整体重建」——否则 matcher 与 timeout 的改动永远落不了地。自己的条目靠一份显式的脚本名白名单识别，绝不靠路径子串，因此同目录下的第三方 hook 得以存活（已验证）。`RETIRED_HOOK_SCRIPTS` 会主动清掉在装过早期版本的机器上仍在运行的已退役 hook。
- **`scripts/update.py` 在新版 Python 上半途中止**（`a2893ed`）— `pip install -e .` 在 PEP 668 的外部托管解释器（例如 Homebrew python3.12）上会被拒绝，而 `check=True` 让更新在 7 步中的第 2 步就被打死，于是 hook、skill、命令与设置全都没被刷新。现在 pip 失败不再致命。
- **治理租约在停机时从未被释放**（`3e7add0`）— `/api/system/shutdown` 是走 `os._exit(0)` 退出的，绕过了释放逻辑所在的 lifespan 收尾。现把释放挪进退出路径本身（best-effort，绝不阻塞退出）；TTL 仍是兜底。端到端实测：继任者立即接管，不再有 180 秒的治理真空。
- **`permission_denied_recovery` 在非默认端口上失聪**（`a2893ed`）— 全库唯一硬编码 `:8000` 的 hook；现改为读 `api_port.txt`。
- **十个测试自 `75dcb18` 起一直是红的**（`a9a2e5f`）— 那个文件放在 `tests/` 而不是 `tests/unit/`，而过去每一次「全量绿」的签收都只跑了 `tests/unit`。**验收标准现改为 `pytest tests`。**

### 新增

- **`GET /api/agents/whoami` 与 OS 身份注入**（`cb8e147`）— 子 agent 无需注册握手即可拿到自己的 OS agent id：`inject_subagent_context` 注入一个由 `cc_tool_use_id` 解析出的身份块，端点则提供三级服务端查找（cc id → session+name → name），以应对登记尚未落地的时刻。
- **简报标签与过滤**（`56bce86`）— `leader_briefings` 新增 `tags` 列；`briefing_add` 接受标签，`briefing_list` 与 REST 端点支持按项目与标签过滤，Dashboard 显示标签徽章并配过滤条。`project_id` 刻意默认为*不设 = 全部显示*：决策收件箱默认不得隐藏任何东西，而 2026-07-27 之前创建的行本就没有项目印记。标签比较是整值比较，不是 `LIKE '%tag%'`，所以 `release` 绝不会匹配上 `release-candidate`。
- **规则 B0.16b — 待决事项必须入队，不能留在报告里**（`56bce86`）— 加入 `/api/system/rules`；起因是批次 7+8 把自己的悬置问题写进了完成报告，而简报队列始终是空的，用户因此从未真正收到它们。
- **不变量 I8**（`a2893ed`）— `scripts/check_hook_surface.py` 把 `install.py` ↔ `hooks.json` ↔ 双 README 钉在一起。I1 也改成了带显式白名单的双向集合比对；旧版只走 plugin 一侧，于是只在 `src` 侧新增的文件、以及缺失的副本，两类都静默不可见。
- **修复脚本，默认 dry-run** — `scripts/reclaim_stale_shallow_claims.py` 与 `scripts/repair_team_project_attribution.py`。两者都必须加 `--apply` 才会写。
- **`task_run` 新增 `priority` / `horizon` / `tags` / `assigned_to`**（`a4f5e9c`）— 它的 docstring 一直在指导调用方设置 priority 与 horizon，而函数签名并不接受这两个参数。
- **`event_list` 新增 `type` / `source` / `entity_id` / `project_id` 过滤**（`a4f5e9c`）— 底层查询一直支持，工具却只暴露了 `limit`。

### 变更

- **hook 注册面统一为 11 个事件 / 17 条注册项**（`a2893ed`）— `send_event` 保留全量 `*` matcher（遥测必须完整），开销靠内部对惰性工具的提前返回来吃掉，而这个提前返回**在 Pre/Post 两侧对称**——只砍 Post 一侧会让每个已开始的 span 永远钉在 `running`。`workflow_reminder` 收窄为 `Agent|Bash|Edit|Write|Workflow`；`deep_review_link` 与 `meeting_ecosystem_writeback` 从 `*` 收窄为各自的工具名。
- **`failure_analysis` 的记忆现归项目，不再归团队**（`a4f5e9c`）— 团队是 session 级或 workflow 级的、寿命很短，于是教训随团队一起死掉（此前已积下 125 条这样的孤儿）。历史行不迁移；`list_team_knowledge` 同时读两个 scope，因此 `/api/teams/{id}/knowledge` 跨过这道边界仍是完整的。
- **`prompt_effectiveness` 不再做 N+1 查询**（`a4f5e9c`）— 它此前对每个团队循环三次查询（254 个团队共 762 次往返），还把多达 2,000 行活动记录拉进 Python 只为了数个数；现改为两条聚合 SQL。
- **`state_reaper._check_team_liveness` 退役**（`cb8e147`）— 它当初存在是为了跟随 CC 的 `TeamDelete`，而后者已不存在。实测 254 个团队（workflow 168 / session 80 / 无 kind 6）中，前两类本就已被豁免，因此这条分支只可能落到遗留团队上：零收益，误关风险丝毫未减。改由 `_check_stale_teams` 接手，并给它的「空团队」路径补上了一直缺失的会议宽限期。
- **文档对齐实测** — 双 README：工具分组 21 → **16**（表里还列着 `trust` / `error_budget` / `file_lock` / `git` / `guardrails`，它们已随各自模块一起消失）、工具模块 21 → 16、hook 生命周期事件 12 → 11、REST 端点 199、机检不变量 9。已退役子系统的条目是改写而非删除，好让路线图记录下退役了什么、又为什么退役。`docs/ecosystem-recipes.md` 的配方按退役后的工具名重写，`docs/architecture.md` 里 `loop/` 的描述与其实际内容对齐。

### 文档 — README 截图生成（自本次刷新以来的首个发布）

- **双 README 的截图小节全量重生成**（`845ddf0`、`21ea140`，合并于 `5c7c19c`）— **12 个页面 × zh/en = 24 张视口截图**，加上共用的自动唤醒演示，合计 25 张受跟踪图片、每种语言 13 处本地图片引用。有四个视图是 README 里的新面孔：`workflows`（运行卡片，含一条正在跑的工作流）、`workflow-detail`（相位泳道加逐 agent 遥测表，其中一次失败的契约检查以红色呈现）、`project-detail`（Leader 上下文水位与 worktree 未提交工作提示）、`agent-lanes`（跨团队 14 个 agent）。英文 README 现在用自己的 `-en` 图片集，不再共用中文截图。
- **每张截图都按固定视口重拍**（`21ea140`）— 全程 `fullPage=false` @ 1440×900，取代此前的整页渲染；其中一张曾高达 10,963px，README 读者根本无法有效查看。
- **截图从一个中立的种子数据库生成**（`845ddf0`）— `scripts/demo_seed.py` 构建自包含的演示数据集，`storage/connection.py` 新增 `AITEAM_DB_PATH` 覆盖开关（配 4 个单元测试），让截图运行指向那份种子而不是真实工作库。没有任何生产数据进入已发布的图片。
- **新截图涉及的视图补齐 Dashboard i18n**（`845ddf0`）— 在设置页的模型治理卡、项目详情、团队、全局搜索与模型选择器这几处，双语各补 21 个键，让英文截图真的是英文，而不是半译状态。
- **清除孤儿截图**（`4dde89f`、`d41d55e`）— 移除 7 张零引用图片，包括一张 2.5 MB 的移动端截图和一张自六月遗留下来的 42,859px 高整页渲染。`docs/screenshots/` 现在零孤儿：25 张受跟踪文件全部被引用，且每一处引用都能解析（发布时机检验证）。

### 本次发布另含（v1.10.2 tag 之后落地、此前未发布）

- **agent 自动登记，豁免盲区退役**（`75dcb18`）— 直接派 agent 彻底解封，团队系统从强制前置条件变成自动兜底：没有团队的 agent 不再被跳过，而是被登记进一个 `session-<sid8>` 容器团队，并在入队途中纠正 Leader 漂移。`_check_agent_team_name` 里那段无条件 `exit(2)` 拦截已消失；源自 2026-05-08 事故的跨项目派工守卫保留。
- **「团队已死、人还活着」的三重误诊**（`6a5f63e`）— 四个 agent 在并行干活，OS 却什么都不显示。三层原因叠在一起：reaper 用 `owner_session_id` 探测判活，而 CC v2.1.219 的隐式团队名是一个没有 transcript 的内部 id，于是它回退到 `created_at` 并把团队关掉；在 Leader 注册之前创建的团队永远拿不到 `project_id`；前端又只过滤活跃团队。判活现在把成员的最近活动时间一并纳入，而矛盾状态（已完成的团队却有 busy 成员）会自愈。
- **未注册目录的记忆隔离**（`29a366d`、`f48b808`）— 来自匹配不到任何 OS 项目的目录的 `scope=project` 写入，此前会静默回退到全局 `system` 桶，把一个目录的项目记忆广播给每一个 session。现改为在服务端派生按目录的桶（指纹算法刻意只存在于服务端，绝不复制进 hook 文件）；完全没有 cwd 时，请求被拒绝而不是被全局化。
- **plugin 安装自愈**（`ce64d8a`、`8559348`、`ee9cf09`、`46c9bdc`、`96dc6f7`）— 用版本比较取代「import 成功就算装完了」，用首次运行的进度卡取代沉默，改用绝对 `sys.executable` 路径让整条链在 `python3` 这个 token 无法解析的 Windows 上也能跑通，独立安装路径补上 skill 与命令的分发，Python 版本闸门挪到模块顶层（一个 PEP 604 注解在 3.9 上于 def 时刻就抛错，反而让这道守卫本身不可达——由社区 PR #4 报告）。
- **唠叨提醒治理**（`6de9695`）— 五处提醒改为低频且可静音，依据的原则是：被系统性忽略的提醒纯粹是 token 与注意力税。安全红线（S1-S3、rm、force push）未动。
- **团队项目重新指派**（`c47cc70`）与**团队绑定禁用 cwd 回退**（`e812de4`）— 前者是纠正系统猜错的归属的唯一手段，后者是这处修复的 hook 侧一半，其启动侧对应项就是上文的 `4ae1539`。
- **并发与 lint 加固** — 团队 find-or-create 竞态不再吞掉错误（`7595427`），reaper 会收割已认养但已进终态的 workflow session 空壳（`32a2ab7`），ruff 全库归零并在两次 CI 红灯之后升为不变量 I7（`d64c635`、`702f89f`）。
- **Dashboard** — `SidebarInset` 新增 `min-w-0`，宽表格不再把整页撑出视口之外（`c72b921`）。与它同批交付的 README 截图重生成见上文的**文档**小节。

## [1.10.2] — 2026-07-14

### 修复

- **服务端事件写入治理**（`4f508bd`）— 判定「首次转入 completed/终态」的逻辑移入 upsert 事务内部（原子 NamedTuple 返回），再加一把 per-wf_id 的进程内锁，workflow 完成事件由此不论连接拓扑如何都恰好一次；`agents.cc_tool_use_id` 上的部分唯一索引配合保留 leader 的去重 migration，关闭并发重复成员行的窗口；SessionEnd 不再把仍在运行的 workflow 子 agent 置为 offline（豁免现已与团队级那条对称）。
- **Workflow 成员终态徽章**（`a74e6ae`）— 已完成的 workflow 成员由 workflow_agents 投影状态驱动、渲染为绿色的 "done"，而不再是灰色的 offline 状态；session 容器团队的真实 offline 历史保持原样不动。

### 变更

- **模型分层编排宪章**（`ef99f73`）— os-workflow skill 补上 §3 分层纪律：Fable 编排、Opus 执行（workflow `agent()` 默认显式 `model:'opus'`，只有最高难度的裁决阶段才继承 Fable）；CLAUDE.md 的模型默认值条款澄清（DB 观测字段 vs 模板 frontmatter）；观测读路径新增用量聚合。

## [1.10.1] — 2026-07-14

### 修复

- **Dashboard 写操作治理**（`c1770f2`、`77028e3`）— 移除三个只写 DB 状态、实际毫无效果的幻觉来源控件：伪造出一个永久 busy agent 的添加 agent 按钮、配置文件零消费方的唤醒配置页、只会产生永久孤儿的手动建队（另附两个死掉的会议 hook）。保留下来的队列式操作现在如实呈现后端的「等待 agent 领取」提示，「执行」改为「加入任务墙」。
- **会话容器团队展示**（`eb4365b`）— kind=session 团队不再借用 workflow 模板，改用自己的卡片语义：「活跃 N / 历史 M」成员计数、可解析时映射 CEO 名称、完成时间戳不再带假的泳道链接；`config.kind` 为空的历史团队按名称模式识别。
- **hook 自动写入治理**（`d65cd9f`）— PostToolUse SendMessage 关键词匹配不再自动完成任务墙上的任务（改为仅作软提示；此前一句「完成后回报」指令就会把任务标记为已完成），TeamDelete 只关闭被删掉的那个团队而不是所有活跃团队，已退役 pipeline 的自动 running/completed/advance 写入降级为软提示，死代码 `_auto_advance` 移除。
- **S4 收尾 guard 升级为 patch-id 判定**（`d65cd9f`）— merge-base 祖先关系检查现在会回退到 `git cherry` 的 patch 等价判定：squash/rebase 落地的 worktree 自动释放，混合情形仍然拦截并点名不等价的那些提交。

### 变更

- README（EN/zh）补充 v1.10.0 跨会话编排能力的说明与使用指引；ecosystem 工具数修正为 47（`568b01f`）。

## [1.10.0] — 2026-07-14

### 新增 — 跨会话编排（新能力）

- **Fleet downlink 原语**（`f0b859c`）— headless `claude -p --resume <session_id>` 驱动目标兄弟会话执行一个操作回合，复用既有 wake 机制（信号量、熔断、白名单、按会话去重、全量审计轨迹）。一个会话从此可以观测并驱动兄弟会话，而不再局限于只能新起会话。
- **Wake system v2**（`626e248`）— `/api/wake/actionable` 单一判定源端点（watcher 与 guard 查的是同一套判据），SessionStart 模板从固定 30min cron 改为动态 `/loop` 间隔，收尾 guard（Stop hook，`decision:block` 与用户停止关键词始终放行），会话级事件 watcher 带 1h 硬超时。无常驻守护进程。
- **agent_reuse_recommend MCP 工具**（`e3ed728`）— 三选一复用决策（复用 / 精简后复用 / 新起），按领域匹配度、可达性（存活 / 可恢复 / 跨会话 / 已过期）和上下文水位打分。工具数 166→167。
- **子 agent 上下文水位台账**（`aae63ff`）— agents 表新增列 + SubagentStop 事件采集 + reaper 回填；从 transcript 尾部读取精确 token 用量，先做低成本检查。
- **观测卡片**（`88bbf06`、`f3f8c01`）— fleet 卡（逐会话 CEO / 模型 / 在制任务 / 上下文水位）、worktree 卡（分支归属 + 未落地工作状态，经按需 `worktree_probe` 探测）、agent 视图上的三色上下文水位条。

### 新增 — worktree 隔离治理

- **S4 收尾 guard**（`fa230da`）— 存在未落地工作（未提交，或只在本地的提交）时，拦截 `git worktree remove` / `branch -D` / `rm -rf .claude/worktrees`；已合并、只差推送的工作放行。
- 写代码类 agent 模板默认 `isolation: worktree`（`7c9f3c2`）；工具 list 响应改为紧凑投影并留逃生口（`289a183`）。

### 修复

- **Fleet 身份 P1**（`5985f9e`）— `session_id` 升为一等身份键：每个 session 一行 leader、出生即绑定，跨会话 leader 漂移根除，SessionEnd 只关闭由该结束会话持有的团队（顺带结掉两项长期积压的待办）。
- **注入层审计 P0-P3**（`ae54ebb`）— 死掉的 pipeline 块重新接线（复活从未触发过的 task-memo 与 pattern 注入），两处无节流的催办提醒补上冷却，报告格式样板文案去重。
- S4 落地检查改为对比本地 main 分支，不再拿过期的 `origin/*` ref 作准（`ae43c86`）；wf_id 正则加上边界，worktree 实例后缀不再被吞进幽灵团队 id（`d95dfc6`）。

## [1.9.0] — 2026-07-13

### 新增 — 记忆系统 v2（双层台账 + 按需整理）

- **情景层升表**（`573c0b8`）— task memo 从 tasks.config JSON 数组升为独立 `task_memos` 表（行级 ID/失效轴/质量分/scope_path），123 条历史零丢失回填，原 JSON 冻结为档案；`task_memo_add` 接口不变新增 `supersedes` 置换。
- **方向层激活**（`c2ffd31`）— memories 表承载用户偏好/纠正/设计意图（kind 四类），MCP `memory_add`/`memory_invalidate`/`memory_list`；体量红线 ≤40条×400字；SessionStart+SubagentStart 双 hook 常驻注入（≤2000字，API 不可达静默）——派出的 agent 出生即继承团队偏好。
- **按需整理**（`0666cdf`）— `memory_reconcile_candidates`（BM25 粗筛聚簇，零 LLM）+ `memory_reconcile_apply`（合并/失效/打分/蒸馏提升，幂等）；"agent 算、工具存"架构；量阈软提示。工具数 161→166。
- 设计文档 `docs/memory-v2-design.md` 入仓：三路工业调研（逐路对抗核验）+ Kun Chen 案例内容标准。

### 新增 — 工具渐进式加载（P1 alwaysLoad 轮换 + P2 分组开关/只读档 + P3 模板最小权限）

- **P1 - 会话启动期 alwaysLoad 轮换**（`dc5d652`）— 极少数近期高频工具挂 `_meta {"anthropic/alwaysLoad": true}`，CC 据此对它们豁免 ToolSearch。白名单每会话启动从 `agent_activities` 重算一次（7 天频次 + 跨天数≥2 挡时段爆发 + 20% 迟滞防抖，硬顶 ≤5）。纯增益：统计查询失败静默降级为全 defer。后端 `GET /api/tools/always-load`。
- **P2 - `AITEAM_TOOLSETS` 启动期分组开关** - 24 个能力域 toolset，启动时按环境变量决定注册哪些模块。`default` = task/team/memory/infra/reports（44 工具，硬顶 ≤50）；`default,ecosystem` 增量挂载；未知组名 stderr 警告并忽略（绝不因配置错拉不起 server）。无 env / `all` 保持全量 166 向后兼容。
- **P2 - `AITEAM_READONLY=1` 只读档** - 与分组正交叠加，注册后按显式 `WRITE_TOOLS` 清单（不靠命名模式猜）剔除全部写工具、保留读工具。`os_restart_api` 虽走 GET 但重启进程，手工补入写清单；`diagnose_task_failure` 等纯分析 POST 留在读侧。
- **P3 - agent 模板工具裁剪** - 首批保守圈定的 CC subagent `disallowedTools`（结构性 denylist）：会议主持/辩论正方/辩论反方裁掉 git 写 + 项目/团队删除 + os_restart_api + ecosystem 写族（各 34 个）；技术文档工程师另加 `task_run`；项目经理仅裁 git 写 + os_restart_api。全部读工具与会议/memo 记账工具保留，工程/测试类模板不动。ecosystem 写族取自 `toolsets.py::WRITE_TOOLS`。
- 设计文档 `docs/tool-loading-design.md` 入仓（三路调研 + 开源多项目收敛）。工具总数仍为 166 - 分组是运行期环境开关，非注册表变更。

### 修复

- 双审查 4 项 major 全修（`ca50607`）：检索路径失效过滤/supersedes 红线绕过/回填双实例竞态（uuid5+INSERT OR IGNORE）/hook 注入单行化清洗（跨 agent 提示注入面关闭）。
- delete_project 级联补 task_memos；Rule13/relevance_score 历史失败测试清零——全量 1710 passed / 0 failed（`40935fd`）。
- 集成测试真实文件污染隔离：team-defaults.json 重定向 tmp（conftest）。

### 变更 — 调度器退役

- 周期 cron 改按需 `ecosystem_refresh`（`6bbdc58`，CC 非常驻裁定）：删启动自动注册与 4 条死 cron；`POST /api/ecosystem/refresh` 实测 81 仓 107s 全通。install.py 补注册 deep_review_link/meeting_ecosystem_writeback 两漏装 hook。

## [1.8.1] — 2026-07-10

### 新增 — 模型治理（用户作用域，零强制）

- **可用模型文件真相源自动拉取**（`899217c`）— `model_discovery.py` 扫描本机全部 CC transcript 尾部，聚合你真实用过的模型（109 文件约 1s + 60s 缓存；过滤 `<synthetic>`；层级别名标注）。实扫发现 `deepreasoning-coding-max-4.7`——任何硬编码清单都不会收录的第三方模型。
- **默认启动模型写入 `~/.claude/settings.json`** 的 `model` 键，新开 CC 会话生效。三层写保护：只动该键 / `.bak-aiteam` 备份 / tmp+rename 原子写；settings 损坏时拒写不破坏原文件。
- **REST `/api/models/*` + MCP `model_config_get`/`model_config_set`**（工具数 158→160）；设置页新增「模型治理」卡（默认模型选择 + 自动发现清单表）。
- **仅软提示、绝不拦截** — 注册 agent 时模型不在清单只在响应附提示、照常注册。ultracode/Workflow 完全豁免：模型选择归 CC 编排器（用户裁定 2026-07-10）。
- **push 前预检脚本**（`a00973e`）— 把"提交后才发现 CI 红"提前到本地。

### 修复

- **ModelSelect 下拉退化**：当前值（如 `fable` 别名）不在清单时曾退化成纯输入框——现始终显示下拉、当前值置顶（`91180ab`）。
- **「保存（演示）」按钮**：通用/端口两节的历史遗留未接线按钮——已禁用并附悬停说明。
- **最后的硬编码模型默认清零**：`DefaultsConfig.model = "claude-opus-4-7"`（4-7 幽灵最后巢穴）与常驻成员默认 `claude-sonnet-4-6`——空串=继承默认启动模型，模型换代零维护。
- **CI 三红转绿**（`25f85f9`）— ruff 全清、108 个失败单测归零、eslint 0 error。
- 任务墙提醒在无活跃团队时改荐 `task_list_project`（`taskwall_view` 需团队）。

### 变更

- **模板灵活性明示**（`b27421e`）— `team_setup_guide` 提示与 SessionStart 简报注明三条自由通道：`general-purpose`+自定义 prompt（零模板组队）、编制按任务增删、`plugin/agents/*.md` 随时可改可增。模板是起点，绝非必须。

## [1.8.0] — 2026-07-10

> 自 v1.6.2 以来首个完整功能公开发布——整条 v1.7.0 线（此前仅私有）连同以下内容一并进入公开仓库。

### 新增 — 知识层 P1：引用图谱 + 统一检索

- **跨域引用图谱（P1a）**（`c0f49e8`）— 零 LLM 正则抽取器从任务 memo 和报告中挖出 OS 原生 ID 引用（`wf_` id / commit hash / 任务 uuid / `[[记忆]]`），落入 append-only 的 `knowledge_links` 表（UNIQUE 五元组去重）。图谱是派生视图——随时可从源文本重建；附历史数据回填脚本。
- **统一检索（P1b）**（`6ba4a5f`）— `/api/search` 三臂 RRF 融合（k=60）：BM25 全文（中文 bigram 原生）、知识图谱扩散（查一个 ID 连带拉出所有关联物）、精确 ID 前缀/标题匹配。Dashboard 顶栏全局搜索框；MCP 工具 `unified_search` / `link_query` / `link_trace`。

### 新增 — 治理

- **红线不变量机检**（`fe0d843`）— `scripts/check_invariants.sh` 机检五项事故沉淀的不变量（hook 双副本同步、版本五处锁步、双 dist 一致、dist 时效、venv 禁令），配 CI 快速失败 job。

### 安全

- **堵住 InputGuardrail 大 payload 绕过**（`2a5fd46`，公开 issue #1）— 超 16 KB 的请求体曾完全跳过 L1 guardrail，恶意 payload 填充过 16 KB 即可绕过全部检查。现在 2 MB 硬上限内全量检查（超限 413）；危险模式规则全文扫描（撤销每字符串 10 KB 截断窗口）；XSS 规则去 ReDoS（`<script[^>]*>` → `<script\b`——前者 O(n²) 回溯，2 MB 洪水输入实测 ~113 秒）。新增 15 项回归测试。

### 修复

- **归属铁律**（`bb78aa0`）— session 启动目录是唯一归属权威：子目录不再另立幽灵项目、移除自动注册、回执迁移加负排除 + 孤儿收尸；SessionEnd 不再误杀运行中的 workflow 队。
- **per-run 建队提前到回执时点**（`3a31d8b`）— kill 中途（或超长 turn）的 run 不再在项目页隐形。
- **`project_delete` 级联 500**（`16dd004`）— 级联引用了不存在的 `EventModel.team_id`，删除恒返 500。
- **项目页 run 摘要恢复**（`f97be00`）— 请求 limit 500→200；被静默吞掉的 422 曾让整个行内摘要特性失效。

### 内部

- 每日流量归档 workflow（`7dd9d95`）— 仅在私有仓运行（仓库守卫）；公开发布前净化批次（`7b195c7`）。

## [1.7.0] — 2026-07-07

> 说明：1.6.2 为内部过渡版本号（五处版本锁步用，从未打 tag / 发布），其内容作为 1.7.0 的一部分随本版发布。

### 新增 — Workflow 观测层 Phase 2：live 追踪 + 相位泳道

- **journal 增量 tail**（`32becb5`）— 按字节 offset 尾读 `journal.jsonl`（只消费到最后一条完整行），Workflow 回执携带的 `transcript_dir` 持久化后直接寻址，运行期 `live_tokens` / `last_activity_at` 近似值（终态由 `wf_<id>.json` 文件值覆盖），900s 保守 `interrupted` 判定，`mtime_ns:size` 指纹短路让稳态对账近零成本。
- **相位泳道 UI**（`/workflows` 详情页）— 逐 agent 时间条按 phase 分组，running 期实时轮询推进，遥测表可排序。
- **回执 / 认养加固**（`10abd20`）— 早到的 workflow agent 先由会话兜底队（`workflow-session-<sid>`）认养，`wf_id` 一旦可见即迁入 per-run 团队；子 agent 模型不再落错误的硬编码默认值。
- **嵌套 workflow 布局支持** — 从 subagent 内启动的 run 落盘在 `<session>/subagents/workflows/<wf_id>/`；live tail 与终态文件对账均能解析该布局（agent 语义标签在终态自动补全；running 窗口期标签缺口属 CC 落盘时序限制，缓解方案已上任务墙）。

### 新增 — Leader 身份文件真相源直读（零注册依赖）

- **`session_probe` 模块**（`d75b3de`）— 项目的 Leader 就是 `~/.claude/projects/<slug>/` 下最新的 CC 主会话：文件 mtime = 活跃度（15 分钟窗），transcript 尾读 = 当前真实模型（`/model` 随时切换一轮内跟上；compact 写入的 `model:"<synthetic>"` 合成行被跳过，`05f4092`）。`project_summary` 直出磁盘探测的 `leader` 块，Dashboard LeaderCard 不再走团队链查找（Leader 行寄生的 workflow 队跨项目迁移时团队链会断裂）。
- **Leader 活性**（`44c7f91`、`1ab5c37`）— 工具事件在流即把 offline Leader 复活为 busy（60s 节流触摸）；state reaper 按角色豁免 `leader` 与 `workflow-subagent` 的配置探活（此前只按字面名 "team-lead" 豁免，行名实为 "Leader" 导致每个 tick 收割刚复活的行）。
- **每轮模型刷新**（`9327038`）— Stop hook 每轮尾读 transcript 更新 Leader 模型；曾因缺一行 `import json` 被静默吞掉两个提交周期，已修复并配离线复现回归测试（`44c7f91`）。

### 新增 — Dashboard ultracode 化改版

- **workflow 名称为主的展示**（`f01c590`）— 各处以 run 名称为主标题，`wf_` 编号降级为等宽淡色小标；运行列表按 `COALESCE(started_at, created_at)` 排序（历史收编曾把最新运行埋没）；`/pipelines` 展示层退役并重定向 `/workflows`。
- **项目详情行内摘要（方案 A）**（`87aecd3`、`daa2df0`）— 活跃区与历史区的 workflow 团队行内直接展示 run 摘要（泳道同色系状态徽章、agent 数、总耗时、完成时刻）+「查看泳道 →」直达链接；活跃 workflow 团队以 `run.summary` 为副标题，成员显示观测层阶段标签（`audit:…`），`wf-<ccid>` 编号降级小字。
- **Leader 卡与会话计数**（`3403e0f`、`20fff24`）— 模型全名直显（无别名映射，兼容未来非 Claude 模型接入）；项目会话数改文件真相源统计；空态卡替代整卡隐藏；磁盘迁移后的遗留项目注册清理。

### 变更

- **D5 双轴收敛**（`618e176`）— `stage_status` 唯一权威，`status` 改为派生只读投影，认领零窗口（DB 原子认领），幂等回填。
- **pipeline 退役 Phase 1–3**（`8fc3e2d`、`f01c590`）— 拆除新增入口硬拦、停用自动推进、展示层由 `/workflows` 接管；OS 定位为 CC ultracode 的持久化 / 观测层。
- **治理租约**（`00c861b`）— reaper + watchdog 共用单行 `governance_lease`（fail-open），跨进程同刻只有一个治理者；kill 路径先校验进程身份再动手。

### 修复

- **跨项目 workflow 归属**（`86c6900`、`44c7f91`）— 归属改随文件真相源：run 落盘路径的 slug 与注册项目的 `_project_slug(root_path)` 匹配（与 CC 目录命名逐字符一致）；团队跟随其 run 迁移；孤儿队 cwd 认领排除 workflow 队。59 条误归 run + 5 个队迁回真实项目；匹配不到的留空不猜。
- **`claude-opus-4-7` 幽灵模型**（`391a866`、`364060d`）— 四层烘焙默认值全部拔除（types 默认 / ORM 列默认 / `to_pydantic` 读注入 / MCP 工具参数）。读注入是真凶——DB 已清洗干净它仍在读路径上凭空再造幽灵。
- **重启僵尸误报**（`d6d6ed5`）— 优雅停机成功后残留 zombie PID 不再误报 `shutdown_timeout`；存活检查经 psutil status + `ps` state 前缀识别 `ZOMBIE`。
- **fastmcp 3.4.3 在 SOCKS 代理下启动崩溃**（`56733f5`）— 关闭启动期 PyPI 版本检查（`check_for_updates="off"`）；无 `socksio` 的 SOCKS 代理曾以 `-32000` 炸掉 stdio 重连。更新检测改 `git merge-base --is-ancestor`（严格落后才提示），根除本地领先时的「检测到新版本」误报。
- **`os_restart_api` 子进程 stderr 持久化**（`9d8f020`）— 重启拉起的 API 进程曾把 stderr 写进 tmpdir（重启机器即丢、巡检盲区）；统一并入持久的 `api-stderr.log`。
- **bootstrap 不再引导手动起第二个 uvicorn**（`f8da12b`）；autostart 跳过测试不再硬编码版本 `1.3.4`（`677c557`）。

### 新增 — Workflow 治理（跟随 CC ultracode）

OS 转向「CC 的持久化治理层」定位，不再与 CC 内置 Workflow 抢会话内编排。

- **Workflow 自动追踪为团队 + 识别为委派**（`abec404`）— `hook_translator._on_subagent_start` 新增 `workflow-subagent` 分支：按 transcript_path 里的 `wf_<id>` 严格「一 workflow 一团队」（`workflow-<wf_id>`）；成员按 `cc_agent_id` 去重（非 name）根治 16-agent 塌成 1 行；自动建团队、不要求已有 active team 根治 0 行注册；绑定到发起 workflow 的 Leader 项目。`_DELEGATION_TOOLS` 加入 `Workflow`——调 Workflow 即视为委派、重置 B0.9「为什么不委派」计数；PreToolUse / PostToolUse matcher 补 `Workflow` 让 hook 能看到调用。
- **Workflow 回写治理**（`29eab2b`）— `workflow_reminder` 新增 Workflow 软提醒（300s 节流）：调 Workflow 时提醒①总任务上墙（`task_create`）②让每个 workflow agent 用 OS 工具（`task_memo` / `report_save`）回写，指向新 skill `/os-workflow`（`plugin/skills/os-workflow`，含回写指令标准模板 + 脚本示例）；Dashboard TeamsPage 给 `workflow-*` 团队加「工作流」徽章；`CLAUDE.md` 新增「用 CC Workflow 时」一节固化约定。
- **严格一 workflow 一团队（per-run）+ Step 4 启动预登记解析**（`aac902f`）— `_promote_workflow_team`：`wf_id` 一旦在 `SubagentStop` / 子 agent 自身工具调用里可见，即把 agent 从 `workflow-session-<sid>` 兜底团队迁移到 per-run 的 `workflow-<wf_id>` 团队；`_parse_workflow_plan` 从 `tool_input.script` 静态提取声明式 phases + 字面 agent 数 + 动态 fan-out 节点数，`_on_pre_tool_use` 在 `tool_name==Workflow` 时 emit `workflow.planned` 预告事件。

### 修复

- **项目详情页团队列表消失**：`apiFetch` 原先把 `X-Project-Id` 头注入到*所有*请求，导致残留在 `localStorage` 的全局项目 pin 把 `/api/teams` 也限定到单一项目。ProjectDetailPage 是拉全量团队后客户端按 `project_id === projectId` 过滤，被限定后过滤结果为空，于是每个项目的活跃/历史团队全部消失。现把 `X-Project-Id` / `X-Project-Dir` 头**硬性限定为只给 `/api/ecosystem` 请求**，其它端点永不被项目作用域影响。
- **新项目 Leader 永久显示「空闲」**（`dfe5f67`）— 此前 `project_id` 仅在 SessionStart 绑定；新项目的 Leader 若在项目登记前 / cwd 未匹配时创建为 `project_id=None`，后续每次工具调用刷新 `last_active_at`（一直「活动」）却永不回填 `project_id`，项目判活便看不到它。修复：**服务端 `PreToolUse` hook** 抽 `_resolve_project_id_by_cwd` 最长前缀匹配 helper（与 SessionStart 复用），对 `project_id` 为空的 Leader 按 cwd 解析并补绑——任意工具调用即自愈，不再依赖 SessionStart 时机。
- **SessionStart 项目解析改最长前缀匹配 + Leader 绑定纠偏**（`b3f7cb6`）— cwd 可能同时前缀命中多个项目（父目录与其子目录项目），原 first-match 会把 Leader 绑到更宽的父项目（实测绑到 TUF 垃圾项目）。改用与 team-mapping fallback 相同的最长 `root_path` 匹配，并把补绑条件升级为「解析结果与现绑不一致即纠正」（session 只有一个 cwd，解析结果是权威）。
- **SessionStart 复用 session Leader 时补绑缺失的 `project_id`**（`c7b4c6e`）— session Leader 档案若生而无项目归属（实测累积 7 条孤儿 Leader 行），复用分支永不回填，导致项目判活匹配不到活跃 Leader、项目永远显示空闲；复用时若 cwd 已解析出项目且档案未绑定则补绑。

### 变更

- **生态库项目筛选归位**：项目筛选下拉本属于「按项目查看生态库」的功能，却被挂成全局 Header 切换器（`components/layout/ProjectSwitcher`）并在 `client.ts` 注释为「Global project context」，因而被误当成全局应用切换器。现移除全局 Header 处的切换器，组件改名 `EcosystemProjectFilter` 并迁至 `components/ecosystem/`，仅在 `/ecosystem` 列表页提供；相关注释补充历史教训与「勿全局化」硬约束以防复发。
- **项目详情头部布局重排**：描述独占整行（长描述可读性最优），当前团队 / 历史团队 / 创建时间三项紧凑成一排，不再四等分挤压描述。

### 文档

- **开发机迁移指南（Windows → Mac / VS Code）**（`7828e7b`）— 新增 `docs/` 指南（强制追踪，与 `ecosystem-recipes.md` 同例）：跨平台现状（代码无版本问题）+ 三样不随 git 走的东西（未推送提交 / `aiteam.db` 数据库 / `.mcp.json` · `.claude` 本机配置）+ Mac 完整安装步骤（含 DB 拷贝命令）。

### 新增 — Workflow 观测层 MVP（CC ultracode）

自带 pipeline 已定向废弃（与 CC 内置编排重复），OS 转型为 CC ultracode/Workflow 的**持久化观测层**。设计：hook 只当「时机 + 关联锚点」，落盘的 `wf_<id>.json` 富快照才是遥测真相源；完成检测 = reaper 保底轮询 + hook 流量对账，同一幂等 ingest，离线缺口自愈。_（本批将在发布时归入 1.6.2 或 1.7.0，由作者定——见备注。）_

- **新表 `workflow_runs` / `workflow_agents` + repository CRUD**（`6f9ceb4`）— 不可变快照文件的可重建缓存，按自然键 UPSERT 单调推进（绝不删行；审计轨仍走 `events` 表）；新增 `WorkflowRun` / `WorkflowAgent` 模型；顺带落地孤儿 `TeamState` / `TEAM_STATE_CHANNELS` 删除。
- **`workflow.planned` / `workflow.started` / `workflow.completed` 三个事件类型** — `EventType` 补 `planned` 成员，修复 planned 不在枚举导致 `create_event` 抛 `ValueError` 被吞的 Step 4「0 有效数据」真因。
- **摄取 + 对账**（`workflow_ingest.py`）— 回执解析 / 富快照摄取 / reconcile 对账（`mtime` 优于 `updated_at` 才重读——稳态只剩 `stat` 成本，`resume` 重写同名文件自然触发再摄取）。`hook_translator` 新增 `PostToolUse(Workflow)` 回执锚点分支 + SessionStart 全量对账（加 `mtime` 短路）；`state_reaper` 无 running 即零 `stat` 的保底轮询。
- **REST `/api/workflows` 4 端点 + 3 个 MCP 工具**（`workflow_list` / `workflow_get` / `workflow_reconcile`）— MCP 工具总数达到 **155**。
- **Dashboard `/workflows` 页** — 列表卡片流 + 逐 agent 遥测详情页、侧栏入口、双语 i18n、`workflow.*` 事件实时失效、TeamsPage 工作流徽章改为可点击链接；双侧 `dist` 同步。
- **`_WF_STATUS_RANK` 补 `killed` / `failed` 终态** — 实测 69 份真实 wf 文件 10% 命中，缺失会永久把运行卡在 `running` 并打破 reaper 短路；前端状态联合 / 徽章 / 筛选同步。

### 变更

- **纯 Python BM25 接入检索主链路**（`15e4fe3`）— `retriever.py` 内置 BM25（TF 饱和 + IDF `ln(1+(N-df+.5)/(df+.5))` 恒非负 + 长度归一，沿用中文 bigram + 单字分词），替换 `rank_bm25` 可选依赖路径（`keyword_search` 保留兜底）。`search_memories` 从整串 SQL `ilike` 改为「scope 内近期窗口粗召回 → BM25 重排」：多词非连续查询（如 `Python 部署`）现可命中，旧实现必 miss（审计 M11、备忘录 D4）。
- **LangGraph 降级为可选 `[langgraph]` extra**（`f6b3140`）— `langgraph` / `langchain-anthropic` / `langchain-core` 移出核心依赖，三者只服务 CLI `aiteam task run` 的遗留图执行路径（`456512f` 后 CC Agent 已接管执行权），API / MCP / Dashboard 全程用不到；`team_manager.compile_graph` 下沉为运行期懒加载，缺依赖时给出 `pip install 'ai-team-os[langgraph]'` 指引。实证：装有 langgraph 的环境 `import aiteam.api.app` 后 `sys.modules` 不含 langgraph/langchain（审计 M21/M44、备忘录 D1 方案一）。
- **版本五处锁步 1.6.2 + 补写历史 CHANGELOG**（`7be8cd8`）— `__init__` / `pyproject` / `plugin.json` / 两份 marketplace 条目统一 1.6.2（此前 9 处发散 0.0.0–1.6.1 且 1.6.x 从未打 tag，H19；marketplace `metadata.version` 保持 1.0.0 为目录格式版本，非插件版本）；`pyproject` 增 pytest `pythonpath=['src']`（src 布局免 editable install，配合 CI）；CHANGELOG 双语补写 1.5.2 / 1.6.0 / 1.6.1 三段。`tag v1.6.2` 留待发布时由作者打。
- **CI 真门禁恢复**（`e2d725f`）— 去掉单测步 `2>&1 || true`（`4288ce3` 救火遗留，根因次日已被 `a050585` 修复但从未回退：此前 pytest 因 import 不到 aiteam 以退出码 4 失败仍显绿，0 用例真实执行，H15/H16）；依赖补 `typer` / `rich` / `alembic`；`aiteam` 可导入性由 `pyproject pythonpath=['src']` 提供，刻意不用 `pip install -e .`（历史红线）。

### 修复

- **插件清单解释器统一 `python3` + 首启自愈 `sys.executable`**（`715acc8`）— `plugin/hooks/hooks.json`（22 条命令）与 `plugin/.mcp.json` 由裸 `python` 改 `python3`（stock macOS 无 `python` shim 时 MCP + 全部 hook 整层 command-not-found，审计 H17/H18/H25）；`auto_install._self_heal_interpreter()` 首启把清单解释器改写为绝对 `sys.executable`（幂等 / 静默失败），把 `e2d0fbb` 铁律落地到静态分发路径，同时解决 macOS 缺 shim 与项目 `.venv` 劫持两难；`src/aiteam/hooks/install.py` 生成的 hook 命令同改用 `sys.executable` + 绝对脚本路径。
- **跨项目守卫回填 plugin 副本**（`715acc8`）— `workflow_reminder.py`（plugin 执行副本）回填 `_check_team_cross_project`；2026-05-08 浅扫泄漏事故的 v1.5.2 修复此前只存在于从不分发的 `src` 副本（H9）。
- **Dashboard 产物治理**（`fe5b682`）— 重建 Dashboard 并整体同步 `plugin/dashboard-dist`（含 `7550f33` 项目隔离修复，此前已提交产物停在 `29eab2b`，文档承诺的修复不在线上 UI 里，H21）；`dashboard/dist` 移出 git 索引（先前 force-add 的残缺快照——仅 `index.html` + 字体、无 JS/CSS——会遮蔽完整的 `plugin/dashboard-dist`，源码安装路径白屏，H10/H14）；`app.py` 候选目录发现加「缺 JS bundle 即跳过」硬化；version 改为引用 `aiteam.__version__` 根除 OpenAPI 版本漂移；SettingsPage 版本显示 v1.6.2。
- **`/api/tasks/compare` 路由恢复可达**（`2606297`）— 自 `082a0e7` 诞生即被 `{task_id}` 参数路由抢占恒 404（H2）；移到参数路由之前并加注释防回退，`task_compare` MCP 工具链恢复。
- **自启 API `stderr` 落文件防管道死锁**（`2606297`）— `_autostart` 的 `stderr=PIPE` 终身无人排空，traceback 累积满 ~64KB 缓冲将冻结整个 API（H22）；改为追加写 `~/.claude/data/ai-team-os/api-stderr.log`（premature-exit 诊断改尾读该文件）；`stdout=DEVNULL` 与命令数组不动（`0d7a063`/`e2d0fbb`/`84059f8` 铁律）。
- **install 自检恒假失败修复**（`b7e225b`）— `verify_installation` 改读 `~/.claude.json`（与 `register_global_mcp` 实际写入处一致，`a050585` 引入 CC 读取位置迁移后 verify 一直读错文件）；`_check_package` 改 `find_spec('aiteam')`（`pip show aiteam` 因发行名 ai-team-os 恒失败，H12）；`_write_project_mcp_json` 回退分支改 `sys.executable`（此前恰在全局注册失败的兜底路径上写裸 python 埋雷）；`scripts/install.py` `project_root` 修正为扁平仓库布局（自 `baf8eba` 诞生即假设从未入库的嵌套布局，STEP1 cwd 不存在直接崩，H11）。
- **`greenlet>=3.0` 入核心依赖（Apple Silicon 修复）**（`f6b3140`）— SQLAlchemy async 必需，但其自带平台标记不含 Apple Silicon macOS（`platform_machine=='arm64'` 不在 aarch64/x86_64 列表），漏装则 async 引擎首次连接即 `ValueError`——本机迁移实测踩中。

### 移除

- **删除 `semantic_cache` 全链**（`15e4fe3`）— `api/semantic_cache.py` + `routes/cache.py` + `mcp/tools/cache.py` + 30 条测试；自诞生即未接线的幽灵特性，`/api/cache/stats` 恒返回 0 误导使用者（审计 H3/M60）；README 双语撤下语义缓存宣传条目。

### 备注

- 以上全部条目随 **1.7.0** 一同发布。验证：观测层集成测试 27/27；autostart + MCP 套件 84/84；`tsc` + 生产构建双绿；归属 / 活性 / 标签补全均经真实运行实战验证。

## [1.6.1] — 2026-06-12

### 新增

- **多源 schema 准备**（`e1b3ddd`）— `ecosystem_repo_profiles` 加 `sources`（JSON list）+ `primary_source` 两字段（COLUMNS_TO_ENSURE + ORM Mapped + Pydantic 三处同步）；678 个 GitHub profile 已 backfill `sources=[{kind:github,…}]`。新增 `ecosystem_hf_fetcher.py`（HuggingFace Spaces 公开 API fetcher）**仅归档保留供未来参考**——PoC `dry_run` 实测 HF Spaces 与 Claude/agent/MCP 生态重叠率 0%，故**不接入主流程**。
- **每项目周期 cron 自动化**（`4e317f2`）— `deps.py` 启动时幂等注册 per-project 每周刷新 cron（`interval = refresh_interval_days × 86400s`，`action_type=emit_event`，`event=ecosystem.refresh.periodic`）；5 个项目自动装好，`next_run` 为 7 天后。
- **`os_restart_api` 标准化重启工具 + 优雅停机**（`896d5b9`）— MCP `os_restart_api(force)`：有 busy-agent 时拒绝；**端口钉死不漂移**；等旧进程死透才拉新的；健康验证后返回新旧版本与 PID。新增 `POST /api/system/shutdown`：返回后延迟 0.5s 自退，best-effort WAL checkpoint。两个等待循环加 200 次迭代硬上限（时钟被冻结/被 mock 时也必然终止）。这是刻意的**端口钉死**重启，与 `_autostart` 的空闲端口自动发现是两套策略（stdio 脱钩见下方修复）。
- **生态库 Phase 2 — 浅扫批次审批 gate**（`c74d53b`）— 新增 `ecosystem_shallow_batches` 表 + 6 个批次端点（create / list / detail / items / **approve** / **cancel**），批准前不入队（治理闸门）；新增批次管理页 + 6 个 react-query hooks；`ScanRun` 加 `metadata_changed_count`（「更新 N（含 M 真实变化）」展示）。
- **项目状态识别「CC 会话在线」**（`4370468`）— 状态改由真实 agent 活动时间派生，并在项目下拉框显示真实活动时间。

### 变更

- **默认模型 `claude-opus-4-6` → `claude-opus-4-7`**（`5a0f9a2`）— 后端 10 处硬编码默认值升级、4 个单测断言同步刷新；成员编辑 Select 刷新为 Opus 4.7 / Sonnet 4.6 / Haiku 4.5 三档；删除 SettingsPage 不生效的「默认 LLM 模型」下拉（其 `handleSave` 从不落库）。
- **弃用启发式字段停止读写**（`e1b3ddd`）— API `_profile_to_dict` / `_profile_to_list_dict` 不再返回 `relevance_category` / `relevance_score`；前端删「相关性 X/10」与「活跃集排名」。schema 列保留（仅停止读写，避免 migration 风险）。
- **项目状态文案** — 「关闭」→「空闲」（en: Inactive → Idle）（`6cb4914`）。

### 修复

- **老库重扫 + tick 去 budget + status API 语义**（`4e317f2`）— 浅扫队列候选检查改用 `pushed_at > last_shallow_refreshed_at`；跳过判定从 `status` 改用 `stage_status`（此前 678 个 `shallow_done` 脏数据行全被误跳过）；`tick` 一次性 dispatch 全部候选（并发控制移到 worker claim 阶段，不再限 15）；`queue_status` 用真实 stage + `claimed_by` 精确计数并返回 `pending / in_progress / done / failed`。实测 `tick dispatched=134 / skipped=0`。
- **`context_tracker` 默认窗口改为 1M**（`af495c7`）— CC transcript 剥离 model 的 `[1m]` 后缀，新机器 `~/.claude.json` 无 1M 历史条目时 fallback 误用 200K，把 17% 真实用量报成 85.3%，频繁假 CONTEXT WARNING 打断工作。`DEFAULT_CONTEXT_SIZE` 200K → 1M（删去 `>200K` 兜底分支）；保留 `CLAUDE_CONTEXT_SIZE` env 覆盖作为降级机制。
- **MCP `X-Project-Dir` header 中文 latin-1 编码错误**（`af495c7`）— `CLAUDE_PROJECT_DIR` 含中文路径（如 `AI团队框架`）时 urllib 用 latin-1 编码 HTTP header 失败，导致 `report_save` / `team_list` 等在中文环境下不可用；现发送侧 `urllib.parse.quote()` percent-encode，接收侧 `urllib.parse.unquote()` 解码。
- **`os_restart_api` spawn 与 MCP stdio 完全脱钩**（`3e7d320`）— 从 MCP 工具调用上下文 spawn 时，子进程继承了正被占用的 MCP stdio 管道，实测**卡死在导入前（9MB 永不推进）**。修复：`stdin=DEVNULL`、`stderr` 落 `%TEMP%/aiteam-api-restart.log`（保留可诊断性）、`close_fds`、Windows 加 `DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP` 分离标志。
- **项目判活时钟对齐「裸本地时间」约定**（`cfa6861`）— agent 时间戳全库以 naive local 写入（`hook_translator` / `StateReaper` 均用 `datetime.now()`），判活却按 UTC 比较，恒差本机 UTC 偏移（实测 4h），15min 阈值永不满足，项目永远「空闲」；比较与序列化均改为同一本地钟。

### 备注

- 本周期 `__init__.py` bump 到 **1.6.1**（`896d5b9`）。仅 GitHub 开发里程碑（延续 v1.4.0 / v1.5.0 模式），未发布到 PyPI/marketplace。

## [1.6.0] — 2026-05-13

### 新增 — 生态库统一设计 MVP（配置驱动 + 多源框架）

围绕**配置驱动的统一设计**（v4）重建生态扫描。用户通过最少约 3 个问题（数据源 / topics / 默认参数）启动扫描，`dry_run` 安全预览，自动生成 diff 报告 + 状态变化时间线。全部仍在**单库 `project_scope`** 模型内——生态表按 `project_id` 作用域隔离，**不分库**。

- **配置驱动 schema（P0）** — 新增 `DataSourceKind`（8 类源）/ `RepoActiveStatus` / `NormalizedSignal` / `DataSource` / `ScanProfile` / `EcosystemIndexDiff` / `EcosystemStatusChange` 类型；`ecosystem_repo_profiles` +6 字段（`canonical_id` / `source_kind` / `last_active_status` / `last_status_change_at` / `popularity_percentile` / `activity_score`，幂等 backfill 保留全部 265 仓）；4 张新表（`ecosystem_data_sources` / `scan_profiles` / `index_diffs` / `status_changes`）。
- **9 个新 REST 端点 + 5 个新 MCP 工具** — data_source CRUD、`scan_profile` GET/PUT、`quick_setup`、`index_update`（真实 `dry_run`，0 副作用）、`index_diffs` latest/history；MCP `quick_setup` / `data_source_create` / `scan_profile_update` / `index_update` / `index_diff_latest`。
- **判活简化（P1.A）** — stars 仅作**入库门槛**，入库后所有仓永久参与搜索。判活简化为：archived → `archived`；`manual_status='no_value'` → `manual_archived`；其他 → `active`；本次没扫到的老仓保留原状态（append-only）。新增 `manual_status` 列 + `POST /repos/{id}/manual_status` + `ecosystem_mark_no_value` / `clear_manual_status`。
- **`list` 端点分层（P1.B）** — 摘要序列化器（18 字段，不含 `shallow_summary`），`limit` 默认 20 / max 100 + `has_more`，防 token 爆炸；`/teams/{id}/agents` 加 max 200 上限（防 254-agent 历史事故）。
- **事件溯源** — 新表 `ecosystem_repo_events` 成为每个仓的单一数据源（discovered / topics_changed / stars_jumped / status_changed / …），时段 diff 通过 `GET /api/ecosystem/diff?from=&to=` 从事件动态算出。新增 `ecosystem_repo_events` / `ecosystem_diff_period` MCP 工具 + 详情页「事件历史 / 扫描研究历程」timeline tab。旧 `index_diffs` / `status_changes` 表与端点保留兼容。
- **真实 GitHub topics + 全局 `topicRankMap`** — fetcher 从「搜索 query 当 proxy 的 hint topics」升级到真实 `repositoryTopics`（per-repo `gh api repos/{owner}/{repo}`）；`compute_ecosystem_facet_counts` 加全局 `topics` 维度（678 仓产出 2425 unique topics，top：mcp 386 / claude-code 294 / ai 257 / claude 185 / …）。全局 `topicRankMap` 让每个 topic 在所有卡片和 StatsBar 顶部配色一致。
- **SST — 字段映射单一源** — 删除客户端 `inferStage()` 与 `relevance_category` 派生，后端 `_build_stage_map` / `_serialize_full` 为唯一权威；`is_active` / `active_rank` / `relevance_*` 标 `@deprecated`（保留兼容）。
- **入库 678 仓** — 一次真实 `dry_run=False` 把 DB 从 265 → 678（+413），并真实化 252 个老仓的 topics（如 `n8n-io/n8n`：`['mcp']` → 15 个真实 topics）；默认 `popularity_floor` 降低（github 5000 → 1000、huggingface 1000 → 200、npm / pypi 5000 → 1000）以更宽松收录。

### 修复

- **`GET /api/ecosystem/diff` 当 `from > to`** 现返回 HTTP 400，不再返回误导性的空 200（`4f1926e`）。
- 前端「加载生态档案失败」+ 分页 UI；scan_history 区分浅扫 / 深扫；空占位过滤；`RepoCard` 删除启发式 `lifecycle` tab 与类别徽章。

### 备注

- `__init__.py` bump 到 **1.6.0**（`355aae8`）。仅 GitHub 开发里程碑（延续 v1.4.0 / v1.5.0 模式），未发布到 PyPI/marketplace。

## [1.5.2] — 2026-05-11

### 修复 — 跨项目隔离 hotfix

由一次真实事故触发：**2026-05-08 派出的 5 个浅扫 agent** 本应服务生态平台，却误入 `topic-mapping-v8`（一个独立的量化备考项目）并在其中背书 / 写入研究产物——根因是 Leader 的 active-team 解析不是 project-aware 的。

- **`context_resolve` 改为 project-aware**（`infra.py`）— 先按 cwd 找 project 再 filter teams，避免会话拿到别项目的 active team。
- **`PreToolUse:Agent` 新增跨项目守卫**（`src/aiteam/hooks/workflow_reminder.py`）— 被派团队的 `project_id` ≠ 当前项目时，hook `exit 2` 硬阻断。
- **Stage 0 浅扫双通道写回** — 浅扫结果 MCP primary + SendMessage fallback 双通道回写，避免 MCP 工具暴露不稳定时整批全失败。
- **`research_count` 语义修复** — `_build_stage_map` 只数 `architecture_done`+ 的行，浅扫不再抬高深扫计数；`apply_summary` 不再写 `status='completed'`（浅扫完成 ≠ 整个评审完成）。
- **生态库 UI 重构** — 「深扫摘要」→「评审记录」（`ecosystem_deep_reviews` 表承载全部 4 stage，命名歧义修复）；`ReviewCard` 按 `stage_status` 智能渲染；`parseAsUtc` helper 修裸 datetime 字符串的时区 bug（「耗时 4h 1m」）；新增 `RecentScanRunsBar`。

**已知问题**：该跨项目守卫**仅**加进了 `src/aiteam/hooks/workflow_reminder.py`——`plugin/hooks/` 分发副本尚未回填 `_check_team_cross_project`，插件用户在该副本回填前不享有此硬阻断。

## [1.5.0] — 2026-05-08

### 新增 — 生态研究平台 v2：渐进式深扫漏斗

把 v1.4.0 的"一次性 5 段深扫"重构为 **4 阶段渐进式知识库漏斗**，让生态仓研究产物**累加而非一次性产出**。基于用户敲定语义实施，避免低价值仓浪费 token，并支持研究产物跨周期复用召回。

- **Stage 0 — 入档即浅扫（Stage A/B）**
  - 新建 `EcosystemShallowQueueWorker`（552 行），自动派 `ai-engineer` agent（5 并发）总结新入档仓
  - 浅扫内容：核心功能 / 定位 / 优势 / 适用场景（200-400 字）
  - Worker 每 5 分钟跑一次，返回 `DispatchIntent[]`（不直接 spawn agent — Leader 用 Agent 工具 + `team_name=ecosystem-platform` 实际派遣）
  - **8 类失败分类处理**：404→mark_deleted / 403_私密→mark_private / rate_limit→backoff+重试 / 5xx→指数退避重试 / agent_read→重试+换 agent / agent_timeout / json_parse→带示例重试 / fetch_style→pattern_record
  - **失败自学习机制**：同类 `fetch_style` 失败 ≥ 3 个不同仓 → 自动 `pattern_record(type='failure')`，未来 agent 通过 `pattern_search` 读到 lessons 优化策略

- **Stage 1 — 按需架构分析（Stage C）**
  - 新增 `ecosystem_deep_review_request_batch(tags, min_stars, limit)` MCP 工具
  - 用户挑研究方向（如 "memory_system"）→ 批量派 `backend-architect` 读架构关键文件
  - 输出：`architecture_md` 字段 + `stage_status='architecture_done'`

- **Stage 2 — 多角度辩论（Stage C）**
  - 新增 `ecosystem_trigger_debate(repo_ids, research_goal)` 直接调现有 `debate_start`（**不内建辩论引擎**，复用会议系统）
  - Leader 完全掌控辩论参与者和轮次（保留现有会议系统能力）
  - **会议→生态库反向写入 hook**（`meeting_ecosystem_writeback.py`）：会议结束 + topic 含生态关键词时，hook 提醒 Leader 派 agent 调 `ecosystem_apply_debate_result(risks_md / learnings_md / integration_md / integration_recommendation)`
  - 输出：每个 finalist 4 字段 + `stage_status='debated'`

- **Stage 3 — 参考 / 集成标记（Stage C）**
  - `ecosystem_mark_as_reference` 加 `lifecycle:reference` tag + `stage_status='referenced'`
  - `ecosystem_start_integration` 加 `lifecycle:integrated` tag + 通过 `task_create` 创建真实集成任务（**不内建实施引擎**，复用任务系统）
  - 两路径都保留研究产物便于未来快速召回（避免重复深扫）

### 新增 — 项目可定制阈值（Stage A）

- 新建 `EcosystemProjectSettings` 表（每项目独立）：`min_stars` / `top_n` / `refresh_interval_days` / `focus_topics` / `focus_languages` / `shallow_concurrency` / `deep_concurrency`
- AI Team OS 默认：`min_stars=5000, top_n=200, focus_topics=['claude-code','mcp','agent-framework']`
- 其他项目默认：`min_stars=1000, top_n=100`

### 新增 — 活跃/全量双视图 + 数据 append-only（Stage A/D）

- **决策 D**：数据**永不删除** — stars 跌出阈值的仓不删，仅 `is_active=False`；stars 涨回 → 自动激活 + 重新入队 Stage 0
- **决策 E**：周期浅扫**只扫活跃集**（top_n by stars），节省 GitHub API 配额
- 新建 `EcosystemRepoStatusSnapshot` 表，每次 scan 记录 stars/pushed_at/is_archived/is_active 供历史分析
- 新建 `EcosystemRefresher` service（480 行）：`shallow_refresh()`（diff 跳过 last_pushed_at 未变的仓）+ `recompute_active_set()` + `resurrect()`（删库/私密复活）

### 新增 — 前端漏斗 UI（Stage E）

- 列表页：stage 颜色徽章（queued/shallow_done/architecture_done/debated/referenced/integrated/_failed）+ 3 tab（活跃/全量/已删除）
- 详情页：新增"研究历程"timeline tab，显示 stage 推进 + agent 输出 + `shallow_summary_history` 历史快照
- 新页面 `/ecosystem/research` 候选筛选：输入研究目标 → tags 候选列表 + 浅扫 summary 预览 → 多选触发 Stage 1 → finalists 触发 Stage 2
- 项目详情页加 "Ecosystem 设置" tab，8 字段（min_stars / top_n / refresh_interval_days / focus_topics / focus_languages / shallow_concurrency / deep_concurrency / auto_shallow_on_archive）
- 失败仓：红色徽章 + "立即重试"按钮（调 `POST /api/ecosystem/profiles/{id}/retry`）

### 新增 — 11 个新 MCP 工具

- Stage 0: `ecosystem_apply_shallow_summary`, `ecosystem_shallow_queue_status`
- Stage 1: `ecosystem_deep_review_request_batch`, `ecosystem_apply_architecture_md`
- Stage 2: `ecosystem_trigger_debate`, `ecosystem_link_debate_meeting`, `ecosystem_apply_debate_result`
- Stage 3: `ecosystem_mark_as_reference`, `ecosystem_start_integration`, `ecosystem_link_integration_task`
- Refresh: (扩展 `ecosystem_scan_periodic` 加 refresh 策略)

### 新增 — 8 个新 REST 端点

- `/api/ecosystem/lifecycle/*`（Stage 1/2/3 触发链路）
- `/api/ecosystem/profiles/{id}/retry`（失败仓手动重试）
- `GET/PUT /api/ecosystem/projects/{project_id}/settings`
- `POST /api/ecosystem/shallow_queue/{apply_summary,tick}`, `GET /api/ecosystem/shallow_queue/status`

### Schema 变更（Stage A — 通过 COLUMNS_TO_ENSURE 完全向后兼容）

- `EcosystemDeepReview` +8 字段：`stage_status` enum / `integration_md` / 4 个 stage 时间戳 / `debate_meeting_id` / `integration_task_id`
- `EcosystemRepoProfile` +8 字段：`shallow_summary` / `last_shallow_refreshed_at` / `is_deleted` / `is_private_now` / `last_fetch_error` / `fetch_failure_count` / `is_active` / `active_rank`
- 2 张新表：`EcosystemRepoStatusSnapshot`（append-only 历史）/ `EcosystemProjectSettings`（每项目配置）
- 标签字典：26 → 31（新增 5 个 lifecycle 标签：`evaluating` / `reference` / `integrated` / `deleted` / `private_now`）
- Tag source enum +1：`lifecycle`（Stage 3 转换自动管理）

### 测试

- 1283+ 单元测试通过（1264 baseline + 110+ 新 ecosystem 测试覆盖 A/B/C/D/E）
- 0 回归
- 6 pre-existing failures（CLI version flag / debate template / mcp_autostart / pipeline）经 `git stash` 验证与本次无关

### 架构决策（用户敲定）

- **(A)** Ecosystem 是**知识库不是工作流引擎** — Stage 2 复用 `debate_start`，Stage 3 复用 `task_create`。Ecosystem 只做记录、召回、标注。
- **(B)** 会议→生态库反向写入 hook 提醒 Leader 把辩论结论回写生态库（保留 Leader 决策权）
- **(C)** 每个项目独立阈值 + 活跃/全量双视图
- **(D)** 数据 append-only 永不删除；星标跌出的仓保留以备未来复活
- **(E)** 周期浅扫只扫活跃集
- **(F)** Rate limit 测试驱动并发调优（不预设，实测调整）

### 备注

- 本版本**仅发布到 GitHub**（延续 v1.4.0 开发里程碑模式），PyPI 发布留待后续稳定性验证

## [1.4.0] — 2026-05-07

### 新增 — 生态研究平台（Stage A-J）

完整的项目隔离开源生态发现/打标/深度审查平台。专为 Claude/MCP/agent 开源生态设计。首扫入档 188 仓，三层打标平均 2.05 tags/repo，0 标签率仅 1.5%。

- **数据层（Stage B）** — 5 张新表：`EcosystemRepoProfile` 扩展 + `EcosystemDeepReview` 深扫报告 + `EcosystemTag` 标签字典 + `EcosystemRepoTag` 关联 + `EcosystemRelation` 仓与仓关系 + `EcosystemScanRun` 扫描批次。21 个 seed 标签；删除仓档案 CASCADE 删除关联，删标签 RESTRICT；50/50 单元测试。

- **周期扫描（Stage C）** — `EcosystemScanner` 服务，增量策略（< 7 天扫过的跳过）+ 全量策略 + ScanRun 审计 + GitHub API 优雅降级 + owner 黑名单 + 关键词白名单二次过滤。3 个新 MCP 工具（`ecosystem_scan_periodic` / `ecosystem_scan_status` / `ecosystem_scan_history`）+ 5 个 REST 端点 + 31 个新测试。

- **三层打标（Stage D）** — Layer 1 GitHub topics 直接映射（命中 105 仓）+ Layer 2 关键词规则（命中 70 仓）+ Layer 3 LLM dispatch_plan 模式派子 agent。5 个新 MCP 工具 + 26 个标签字典（capability/tech_stack/maturity/positioning 四类）+ 48 个单元测试。

- **多维搜索（Stage E）** — `ecosystem_search` 升级到 11 个参数（query/tags AND/min_stars/language/sort_by/has_deep_review 等），`ecosystem_repo_get` 返回 profile+tags+deep_reviews+relations+scan_run 全息详情，`ecosystem_search_by_capability` 按标签反向检索。SQLite NULLS LAST 模拟 + EXISTS subquery 实现 tag AND 语义。38 新测试，p95 < 50ms 目标。

- **深扫工作流（Stage F）** — 5 段式报告模板（真实定位 / 架构 / 借鉴点 / 风险 / 集成建议）+ `EcosystemDeepReviewer` 服务通过 `dispatch_plan` 派 Explore + backend-architect 子 agent（兼容 CC 子进程模型）+ PostToolUse `deep_review_link.py` hook 自动关联 report 到 `EcosystemDeepReview.report_id`。4 个新 MCP 工具 + 5 个 REST 端点 + 19 个新测试。

- **自动汇总（Stage G）** — 4 个 markdown 汇总工具：`ecosystem_summary_weekly`（周报）/ `ecosystem_summary_by_tag`（按方向）/ `ecosystem_summary_top_n`（Top N 排行）/ `ecosystem_summary_health`（平台自检）。自动 `report_save`（报告类型 `ecosystem-{weekly,by-tag,top-n,health}`）。Join 一次拉完避免 N+1。33 个新测试。

- **前端（Stage H）** — `/ecosystem` 列表页（4 列卡片 + 筛选栏 + 分页），`/ecosystem/:repoId` 详情页 + 4 个新组件（`CapabilityTags` / `DeepReviewSection` / `RelationsSection` / `ScanRunSection`），通过 `useEcosystemRepoFull` hook 消费 v2 API（UUID → full_name 反查 + path 段编码）。响应式 + Playwright 截图验证。

- **项目隔离（Stage J）** — 6 张 ecosystem 表全部加 nullable `project_id` 列；`EcosystemRepoProfile` 用 `(project_id, repo_full_name)` 联合 UNIQUE。`EcosystemTag` 字典保持 `project_id=NULL`（全局共享 21 seed）。`X-Project-Id` HTTP header → `get_scoped_repository` 路由；MCP `_api_call` 自动注入（基于 cwd 推断的 session 项目）。启动时自动 `backfill_ecosystem_to_project` 钩子迁移历史 188 仓到 AI Team OS 项目。前端 `setCurrentProjectId` 切换项目时同步。10 个隔离测试 + 1109 全套 unit 测试通过。

### 新增 — 标签质量打磨（Stage K4）

- **`ecosystem_tag_apply_batch` 加 `replace_auto` 模式** — 替换模式（默认 `False` 向后兼容）：先删除该仓所有 `auto_rule` 和 `github_topic` 来源的 RepoTag 行（保留 `manual` 和 `auto_llm`），再插入新规则的结果。修复了"新规则虽产生新标签但旧 `mcp_framework` 假阳性 99 仓没清"的 bug。

- **5 个新标签 + 边界规则** — `claude_code` / `agent_harness` / `javascript` / `java` / `docs_only` 加入 seed 字典。新增 `LANGUAGE_TAG_MAP`、`DOCS_ONLY_LANGUAGES`、`DOCS_ONLY_NAME_PATTERNS` 三组 Layer 2 子规则。`mcp_framework` 假阳性率从 37%（99/265）降到 **0.8%（2/265）**，平均标签数从 **1.01 → 2.05**，0 标签率从 **28.7% → 1.5%**。

- **18+ 边界仓实地调研** — `docs/ecosystem-tag-edge-cases.md` 记录真实 anomaly（n8n / dify / awesome-mcp-servers / claude-cookbooks / hermes-agent / netdata / JavaGuide 等）+ 根因 + 规则修复。

### 性能 — 搜索优化（Stage K1）

- **`ecosystem_repo_profiles` 加 5 个复合索引**：`(project_id, stars)` / `(project_id, category, stars)` / `(project_id, language, stars)` / `(project_id, pushed_at)` / `(project_id, is_archived, stars)`。EXPLAIN QUERY PLAN 验证 TEMP B-TREE 全部消除。

- **search p95：2057ms → 13.1ms（156x 提升）** — 100 次 random query 实测（真实生产数据，265 仓）。p50 6.6ms / p99 25ms。

- **`ecosystem_search` 缺省行为修复** — `tags=[]` 现在跳过 EXISTS subquery（避免全表扫），返回按 stars 排序的全集而非空。

- `compute_ecosystem_facet_counts` 重构为单次 SELECT 三列 + Python 聚合（IO 减 2/3）。

- 6 个新性能 regression 测试。

### 修复

- **`context_tracker` 新 model 变体的 1M 检测** — `claude-opus-4-7` 等新 opus 模型在 1M 模式下被误判为 200K window，导致 198K tokens 时报告 99% 假警告。两层检测：(1) 精确 `{model}[1m]` 匹配；(2) 同 family 兜底（任意 `claude-{opus|sonnet|haiku}-*[1m]` 历史 → 该 family 视为 1M）。新增 `CLAUDE_CONTEXT_SIZE` env 终极覆盖。4 个新测试 + module 级 autouse fixture 隔离 `~/.claude.json`。

- **新 agent 注册到 completed 团队自动恢复** — hook_translator 现在检测到新 agent 注册到 `status=completed` 的团队时自动恢复为 `active` 并发出 `team.auto_revived` 事件 + 警告日志。替代了之前的硬阻断方式（曾导致历史团队上的长任务被中断）。

### 前端 bug 修复（Stage K2）

- **详情页 `深度档案区` 占位符移除** — 之前详情页硬编码 "TODO: Stage E v2 API" 占位文案，但 v2 API（`/profiles/{name}/full`）从 Stage E 起就已存在。`useEcosystemRepoFull` hook 现在直接消费 v2（含 UUID → full_name 反查 + path 段斜杠编码）。v2 失败时优雅降级到 v1 列表数据。

### 变更

- **Plugin description 升级** — 反映 140+ MCP 工具（含 30+ 生态研究工具）+ 生态研究平台。新增 marketplace 标签：`ecosystem-research`、`github-discovery`、`code-mining`。

## [1.3.4] — 2026-04-14

### 修复
- **紧急：升级自 1.3.0 之前版本的数据库上 `meeting_send_message` 500** — 1.3.3 的 `_sqlite_migrate()` 补了 `meetings.meta_json`，但漏掉了 `meeting_messages.metadata_json`。老数据库（在该字段加入 ORM 模型前创建）上的所有 `meeting_messages` INSERT/SELECT 都会抛 `OperationalError`。修复方案：将 `_sqlite_migrate()` 重构为数据驱动循环，统一遍历 `COLUMNS_TO_ENSURE` 列表（同时覆盖 `meetings.meta_json`）。所有迁移项均通过 `PRAGMA table_info` 保护，幂等安全。
- **迁移框架改为数据驱动** — 未来新增字段只需在 `COLUMNS_TO_ENSURE` 列表 append 一行。

## [1.3.3] — 2026-04-14

### 修复
- **紧急：外部项目调用 `meeting_create` API 崩溃 500** — 三个根因一次修复：
  1. **`meta_json` 列缺失** — 旧数据库 `meetings` 表没有该列（该字段加入 ORM 模型前创建的库），`init_db` 用 `create_all` 不会为已存在表补列，INSERT 直接报 `OperationalError`。新增 `connection.py` 启动时幂等 SQLite 迁移，缺列则 `ALTER TABLE` 补全。
  2. **team_id 未按名称解析** — `POST /api/teams/{team_id}/meetings` 路由接收团队名（如 `"repo-insight-build"`）但未转 UUID，直接传给仓储层导致后续查询静默失败。路由现在先按 UUID 查、再按 name 查，都找不到返回 HTTP 404。
  3. **ORM 异常未捕获导致 worker 假卡** — `create_meeting` 调用外围加 `try/except`，DB 错误以 HTTP 500 JSON 返回，不再让 worker 卡死。

## [1.3.2] — 2026-04-14

### 修复
- **紧急：MCP 动态端口发现失效** — `plugin/.mcp.json` 把 `AITEAM_API_URL=http://localhost:8000` 硬编码为 env var，覆盖了 `_get_api_url()` 中的动态端口 fallback。当 autostart 因 8000 被占用而选择空闲端口（如 59711）时，MCP 工具仍连接 8000 并报告 `unhealthy`，而 hook 走同一代码路径却正常工作。现已从 plugin 配置、根目录 `.mcp.json` 及所有安装脚本中删除该 env var，MCP 现在正确回退到读取 `api_port.txt` 动态发现端口。用户手动设置的 `AITEAM_API_URL` 仍具最高优先级（用于远程 API 场景）。

## [1.3.1] — 2026-04-13

### 修复
- **Hotfix: context_tracker 1M context window 检测** — transcript 中 model 字段为 `claude-opus-4-6`（无 `[1m]` 后缀），导致 1M context session 被误判为 200K，出现 342% 等异常百分比。新增 token 数量 fallback：若 `used_tokens > 200K`，自动识别为 1M context window。

## [1.3.0] — 2026-04-13

### 新增
- **CC 原生集成（Track A）**
  - `TaskCompleted` hook 硬门控 — `task_completed_gate.py` 在任务缺失 memo/result 时 exit 2 拒绝完成，把 verify_completion 从"软提示"变"硬拦截"
  - `TaskCreated` hook 桥接 — `cc_task_bridge.py` 把 CC 原生任务自动镜像到 OS 任务墙
  - `PermissionDenied` hook 接入分类器 — `permission_denied_recovery.py` 调用新 `POST /api/hooks/diagnose_denial` 端点，返回 4 类决策：`recoverable_with_retry` / `recoverable_with_workaround` / `needs_user_approval` / `permanent_denial`
  - 8 个大数据 MCP 工具添加 `meta={"anthropic/maxResultSizeChars": 500000}` 注解（`taskwall_view` / `task_list_project` / `report_list` / `report_read` / `event_list` / `meeting_read_messages` / `memory_search` / `team_knowledge`）
  - `wake_agent` 启用 `--bare` + `--exclude-dynamic-system-prompt-sections` 优化，预期启动延迟降 50%；长 prompt 走临时文件 fallback 绕过 Windows 命令行长度限制

- **会议系统完整重设计（Track B）**
  - `meeting_create` 返回完整 `dispatch_plan[]` — 每个参与者带 ready-to-paste 的 `Agent()` 启动参数，彻底消除 Leader 代打问题
  - 结构化 `participants` 输入：`{name, agent_template, role, context_files, expected_output}` 替代旧字符串列表（向后兼容）
  - `meeting_attendance_check(meeting_id)` — 查询当前轮次已发言/未发言参与者 + 超时跟踪
  - `meeting_send_message` 新增 `caller_agent_id` 参数 — 代打审计，调用者与 agent_id 不一致时打 `impersonation: true` 元数据并记录事件日志
  - `meeting_conclude` 默认 `validate_attendance: true` — 未全员发言返回 400 + missing 清单；`force=true` 绕过但记录 `meeting.forced_conclude_with_missing` 事件
  - `Meeting.meta_json` 持久化字段存储 `expected_participants` 和轮次状态

- **会议模板迁移到 Plugin Skills（Track C）**
  - 8 个模板从硬编码 `templates.py` dict（234 行）迁移到 `plugin/skills/meeting-facilitate/templates/*.md` 文件（brainstorm/decision/review/retrospective/standup/debate/lean_coffee/council）
  - 每个模板含 YAML frontmatter 结构化轮次数据 + markdown 正文（何时使用 / 参与者建议 / 反模式）
  - `templates.py` 重写为懒加载 YAML loader（107 行），保持 API 向后兼容
  - **用户可扩展**：drop 一个 `.md` 文件即可新增自定义会议模板，无需改 Python 代码
  - 利用 CC 的 progressive disclosure 模式 — 模板仅在需要时加载，零 token 消耗
  - 完全重写 `plugin/skills/meeting-facilitate/SKILL.md`（355 行）：7 步生命周期对接新 dispatch_plan API + 模板选择决策矩阵 + 3 个端到端场景 + 7 条反模式警告

- **上下文追踪改为 transcript 直读（Plan E）**
  - 新增 `context_tracker.py` hook 注册到 `UserPromptSubmit` — 从 hook payload 读 `transcript_path`，解析 session jsonl 最后一条 assistant message 的 `usage.input_tokens` + cache tokens，获得 100% 精确的上下文使用率
  - 自动识别 1M 上下文窗口（通过 model 标识符 `[1m]` 后缀）
  - `>=80%` 触发 CONTEXT WARNING，`>=90%` 触发 CONTEXT CRITICAL，带 token 明细
  - **完全不依赖 statusline** — 分发版用户无需安装自定义 statusline 也能工作
  - **天然项目隔离** — transcript path 本身就编码了项目身份，彻底消除跨项目 monitor 文件 bug

- **项目自动注册流程**
  - 新增 `POST /api/context/resolve` 端点，支持精确匹配/前缀匹配/自动创建三种策略
  - `session_bootstrap.py` 检测未注册目录并注入注册询问提示给 Leader（非阻塞）
  - 新增 `dismiss_project_registration(cwd)` MCP 工具 — 用户可拒绝注册；持久化到 `~/.claude/data/ai-team-os/dismissed_projects.json`
  - 修复新项目目录（如 `靖安笔试`、`repo-insight`）必须手动触发才能注册的 bug

### 变更
- **任务墙自动同步（`workflow_reminder.py`）**
  - PreToolUse：提取 agent prompt + description，与项目任务墙 pending 项做关键词匹配，Leader 派遣未匹配墙上任务时发出警告
  - PostToolUse：新增 `_post_tool_taskwall_sync()` — Agent 派遣时自动更新匹配任务为 `running`；完成 SendMessage 时自动更新为 `completed`
  - 报告数据目录警告精确到 `.claude/data/ai-team-os/reports/` 路径，不再对源码误报

- **会话启动上下文工程**
  - 移除损坏的"读取 `~/.claude/context-monitor.json`"指令（文件已不再维护）
  - 新指令：hook 已自动监控上下文，Leader 只需专注任务推进
  - 未注册目录检测到时注入项目自动注册提示块

- **文档更新**
  - `README.md` / `README.zh-CN.md` 反映新会议系统和模板架构
  - Skill 文档按 CC progressive disclosure 最佳实践重组

### 修复
- **分发版同步** — 4 个 hook 脚本在 `src/aiteam/hooks/` 和 `plugin/hooks/` 之间失同步（缺失 `_get_api_url()`、项目注册检查、任务墙自动同步逻辑）。分发版用户会遭遇动态端口失效和功能静默缺失。所有 4 个文件现在在 dev 和分发副本之间字节级一致。
- **`meeting.py:103`** — `_build_dispatch_plan` 返回类型注解对齐实际三元组（补上 `legacy_warnings`）
- **`context-monitor.json` 跨项目污染** — 旧 `_find_monitor_file()` 用 glob 扫所有项目按 mtime 取最新，会读到其他 session 的过期数据。已被 `context_tracker.py` 完全替代，后者用 `transcript_path.parent` 天然隔离
- **定时唤醒误报** — 自动唤醒 prompt 不再读取 9 天前的全局 `context-monitor.json`（它错误地总是报告 <10% 无论实际用量如何）

### 移除
- `src/aiteam/hooks/context_monitor.py` 和 `plugin/hooks/context_monitor.py` — 被 `context_tracker.py` 取代
- 全局 `~/.claude/context-monitor.json` 依赖 — OS 不再读也不再写

## [1.2.1] — 2026-04-07

### 新增
- **报告系统数据库迁移** — 报告从文件系统迁入 SQLite 数据库，消除文件权限问题并支持项目隔离
- **ReportModel ORM** — 新增 `reports` 表，包含 `project_id`、`author`、`topic`、`report_type`、`content` 字段
- **报告 REST API** — `POST/GET/DELETE /api/reports`，支持 `project_id`、`report_type`、`author` 查询过滤
- **Dashboard 全页面项目隔离** — 全部 9 个 Dashboard 页面均有项目选择器：
  - 报告：项目选择器 + 作者过滤
  - 事件日志 & 失败分析：events API 新增 project_id 参数
  - 会议室 & Agent 看板：前端按 team.project_id 过滤
  - 活动分析 & Pipeline：项目→团队联动选择器
- **任务墙自动同步** — workflow_reminder 新增 `_post_tool_taskwall_sync()`：Agent 派遣自动关联任务墙项并更新状态（pending→running→completed）
- **PreToolUse 任务墙匹配** — Agent prompt 与项目任务墙的关键词重叠检查，未在墙上的工作会收到警告
- **项目级联删除** — `delete_project()` 清理 11 张关联表：meetings、meeting_messages、tasks、agents、teams、phases、reports、briefings、memories、events、cross_messages

### 变更
- **`report_save` MCP 工具** — 改为调用 `POST /api/reports` 存入数据库，不再直接写文件，无需文件系统权限
- **`report_list` MCP 工具** — 改为调用 `GET /api/reports`，支持服务端过滤（report_type、author、topic）
- **`report_read` MCP 工具** — 改为通过报告 ID 从数据库读取，不再按文件名读取
- **Events API** — `list_events` 端点接受 `project_id` 查询参数，按项目所属团队 ID 过滤
- **子 Agent 上下文注入** — 加强 report_save 指令："报告必须通过 report_save 工具保存到数据库（直接 Write 不会被系统追踪）"
- **Workflow reminder 报告检测** — 路径匹配精确到 `.claude/data/ai-team-os/reports/` 数据目录，不再对包含"reports"的源码文件误报
- **i18n** — 中英文新增 `allProjects`、`filterType`、`types.*` 翻译键

### 修复
- `app.py` — `_dist_dir` 为 None 时崩溃（无 dashboard dist 目录场景）
- `test_version_flag` — 版本断言从 `0.8.0` 更新为 `1.2.0`
- `test_teamcreate_reminds_task` — 放宽 warning 数量断言为 `>= 1`（适配新增的活跃团队提醒）
- 报告页面无法切换分类和读取报告 — 使用数据库后端完全重写
- 155 份旧文件系统报告通过 `scripts/migrate_reports.py` 迁入数据库

## [1.2.0] — 2026-04-05

### 新增
- **Agent 看门狗心跳系统** — `agent_heartbeat` / `watchdog_check` MCP 工具，5 分钟 TTL 超时检测，自动识别卡死的 Agent
- **SRE 错误预算模型** — 绿色/黄色/橙色/红色四级响应，20 任务滑动窗口，`error_budget_status` / `error_budget_update` 工具
- **完成验证协议** — `verify_completion` 检查任务状态与备忘录是否存在，防止幻觉完成报告
- **Alembic 增量迁移** — v1.1 完整 schema 迁移文件（trust_score / channel_messages / entity_id / state_snapshot 等）
- **生态集成配方文档** — GitHub / Slack / Linear / 全栈团队 4 个预设配方（`docs/ecosystem-recipes.md`）
- **`ecosystem_recipes()` MCP 工具** — 集成配方发现与查询
- **MCP 调试日志增强** — 启动锁机制日志，API 启动过程可追踪
- **自动端口发现** — API 服务器自动寻找空闲端口，避免多项目冲突；端口写入 `api_port.txt` 共享
- **MCP HTTP Streamable 端点** — `/mcp/` 挂载到 FastAPI（附加能力，CC 连接保持 stdio）
- **INSTALL.md** — CC 辅助安装指引，含 venv 检测逻辑
- **PyPI 1.2.0 发布** — `pip install ai-team-os` 可获取最新版

### 变更
- **会话启动上下文工程** — 规则从 23 条精简为 5 条核心规则（上下文注入量减少 60%）
- **子 Agent 上下文注入** — 新增 60 行上限裁剪，按优先级自动丢弃低优先内容
- **`_ensure_api_running` 原子启动锁** — 防止多会话端口竞争（`O_CREAT|O_EXCL` 文件锁）
- **Hooks 动态读取 API 端口** — 从 `api_port.txt` 读取端口，不再硬编码 8000
- **`__init__.py` 版本同步为 1.2.0**
- **`pyproject.toml` 元数据** — 添加 classifiers、keywords 和项目 URLs

### 修复
- Alembic 集成后 `_run_migrations` 被跳过 — 改为始终执行（幂等安全）
- 多个 CC 会话同时启动 API 导致端口冲突 — 使用原子文件锁解决
- StateReaper 级联关闭活跃会议时误关有近期消息的会议 — 增加近期消息检查
- `_read_pid_file` 在 Windows 上抛出 `SystemError` — 增加异常捕获
- `install.py` 使用 `sys.executable` 绝对路径 — 解决项目 venv 劫持 hooks/MCP 问题
- `auto_install.py` 改为从 GitHub 安装 — PyPI 版本滞后时仍能获取最新代码
- 启动锁 60 秒 TTL — 防止 CC 异常退出后锁文件残留阻塞启动
- MCP HTTP 挂载修复 — lifespan 传递 + `path='/'` 路由 + 308 重定向处理
- Plugin marketplace 15 个安装 bug 修复 — hooks 改为 `${CLAUDE_PLUGIN_ROOT}` 路径 + 恢复 `.py` 脚本

## [1.1.0] — 2026-04-05

### 新增
- **Agent 信任评分系统** — `trust_score` 字段（0-1），任务成功/失败自动调整，`auto_assign` 加权匹配，`agent_trust_scores` / `agent_trust_update` MCP 工具
- **语义缓存层** — BM25 + Jaccard 相似度匹配，JSON 持久化，TTL 过期机制，`cache_stats` / `cache_clear` MCP 工具
- **工具分级定义** — 核心工具（15 个必备）与高级工具（46 个领域专用）分类，为未来上下文预算优化做准备

### 变更
- `TaskModel.status` 新增数据库索引（提升查询性能）
- `resolve_task_dependencies` 改用批量 IN 查询替换逐条查询（N+1 优化）
- `detect_dependency_cycle` 改为广度优先搜索 + 批量查询（大规模依赖图性能优化）
- `task_list_project` 分页 — 新增 `limit` / `offset` / `include_completed` / `status` 参数

### 修复
- `trust.py` 错误响应改为 `HTTPException`（此前返回裸字典）
- `git_ops.py` 敏感文件过滤改用 `basename`（避免路径包含关键字时误拦）
- `channels.py` 死代码清理
- 修复已存在的 `test_check_for_updates_no_git_repo_silent` 测试

## [1.0.0] — 2026-04-05

### 新增
- **错误类型到恢复策略映射** — `_api_call` 统一附加 `_recovery` 和 `_error_category`，自动推荐恢复动作
- **文件锁 / 工作区隔离** — `file_lock_acquire` / `release` / `check` / `list` 4 个 MCP 工具 + TTL=300 秒 + hook 警告，防止并发编辑冲突
- **频道通讯系统** — `team:` / `project:` / `global` 三种频道格式 + `@mention` 支持，`channel_send` / `channel_read` / `channel_mentions` MCP 工具
- **执行模式记忆** — 成功/失败模式记录 + BM25 检索 + 子 Agent 上下文注入，`pattern_record` / `pattern_search` MCP 工具
- **Git 自动化工具** — `git_auto_commit` / `git_create_pr` / `git_status_check` MCP 工具，自动过滤敏感文件
- **Guardrails 一级防护** — 7 种危险模式检测 + 个人信息警告 + `InputGuardrailMiddleware`，防止无监督运行时的破坏性操作
- **Alembic 数据库迁移系统** — 初始修订版本 + 双路径初始化（全新/已有数据库），迁移历史可追踪
- **MCP 调试日志系统** — `~/.claude/data/ai-team-os/mcp-debug.log`，工具调用链路可观测

### 变更
- **陷阱工具消除** — `team_create` / `agent_register` 描述首行添加警告 + `_warning` 返回值，防止误用
- **`task_id` 自动注入** — 子 Agent 上下文自动携带当前 task_id，无需手动传递
- **增强任务分配** — `auto_assign` 加入 `completion_rate` + `trust_score` 加权，优先分配可靠 Agent
- **`inject_subagent_context` 环境变量统一** — 统一为 `AITEAM_API_URL`

### 修复
- `context_monitor` 改为读取项目级监控文件（不再读取过时的全局文件）
- 修复已存在的 `test_check_for_updates_no_git_repo_silent` 测试

### 测试
- 28 个跨功能集成测试
- 总测试数：769（从 389 增长）

## [0.9.0] — 2026-04-04

### 新增
- **Prompt Registry（提示词注册表）** — Agent 模板版本追踪 + 效果统计，3 个 API 端点 + `prompt_version_list` / `prompt_effectiveness` MCP 工具，与 `failure_alchemy` 关联
- **BM25 搜索升级** — 中文 bigram + 英文分词替代简单关键词匹配，搜索质量提升 3-5 倍，优雅降级（`jieba` 为可选依赖）
- **事件日志增强** — EventModel 新增 `entity_id` / `entity_type` / `state_snapshot` 三个字段，自动快照 + 实体过滤
- **辩论模式** — 4 轮结构化辩论（倡导者 -> 批评者 -> 回应 -> 裁判）+ `debate_start` / `debate_code_review` MCP 工具 + 2 个辩论角色模板
- **3 个仪表盘可观测性页面** — 流水线可视化 / 失败分析 / 提示词注册表
- **Agent 模板自动安装** — `install.py` 自动安装到 `~/.claude/agents/`（默认 opus 模型）
- **CC Marketplace 提交** — 正式提交到 Anthropic 官方插件市场

### 变更
- **server.py 模块化拆分** — 3050 行单文件拆分为 57 行入口 + 14 个工具模块 + 2 个基础模块，可维护性大幅提升
- **会话启动优化** — 从 15-25 秒缩短至 1-2 秒：并行化 + 异步 git 检查 + 减少重试次数
- **workflow_reminder 项目隔离** — 所有 API 调用添加 `X-Project-Id` 请求头
- **install.py 重构** — 支持多 hook 分组/事件、自动设置 `AGENT_TEAMS` 环境变量和 `effortLevel` 推荐配置
- **`_resolve_project_id` 缓存** — 5 分钟 TTL 文件缓存，减少高频 hook 的 HTTP 调用
- **inject_subagent_context 环境变量统一** — `AI_TEAM_OS_API` 更名为 `AITEAM_API_URL`
- **测试导入路径迁移** — `plugin/hooks/` 迁移至 `aiteam.hooks` 包导入

### 修复
- workflow_reminder 项目级任务查询缺少 `X-Project-Id` 请求头（B1）
- TeamDelete PUT 请求缺少 `X-Project-Id` 请求头（B2）
- 测试文件导入路径断裂（plugin/hooks 删除后）
- `context_monitor` 路径修复 — 改为读取项目级文件而非全局过时文件
- statusline.py 相关废弃测试清理

### 移除
- **plugin/hooks/ 死代码清理** — 删除 11 个过时的 `.py` / `.ps1` 文件，仅保留 `hooks.json` + `README`
- **重复 Agent 模板清理** — 删除旧版 `meeting-facilitator.md` 和 `tech-lead.md`（从 25 个减至 23 个模板）
- **移除 enforce_model hook** — 保留用户模型选择的灵活性
- **从 install.py 移除模型设置** — 不再强制新用户配置模型

## [0.8.0] — 2026-04-04

### 新增
- **成本追踪**：AgentActivity 新增 `tokens_input`/`tokens_output`/`cost_usd` 字段，`GET /api/analytics/token-costs` 接口，`token_costs` MCP 工具
- **执行追踪**：`GET /api/tasks/{id}/execution-trace` 统一时间线（事件 + 备忘录），`task_execution_trace` MCP 工具
- **Agent 实时面板**：`AgentLivePage` 仪表盘，状态标签（忙碌/等待/离线），30 秒自动刷新
- **故障自动诊断**：`FailureAlchemist.diagnose_failure()`，`POST /api/tasks/{id}/diagnose`，`diagnose_task_failure` MCP 工具
- **Slack/Webhook 通知**：`NotificationService`，EventBus 自动触发，`GET/PUT/DELETE /api/settings/webhook`，`send_notification` MCP 工具
- **流水线并行执行**：`parallel_with` 字段，完成门控，4 个新增并行测试（共 28 个）
- **执行回放引擎**：`ReplayEngine`（get_replay + compare_executions），`task_replay`/`task_compare` MCP 工具
- **成本预算与告警**：每周预算限额（默认 50 美元），80% 告警阈值，`GET /api/analytics/budget`，`budget_status` MCP 工具
- **Leader 简报页面**：双层标签页（项目 + 状态），项目名称标签，解决/忽略操作界面
- **79 个 MCP 工具**（原为 72 个）

### 修复
- **P0 API 进程管理**：PID 文件替换文件锁，`_is_api_healthy()` 替换 `_is_port_open()`，卡死进程 15 秒自动终止
- **全局项目隔离**：`Repository._apply_project_filter()`，MCP 自动注入 `X-Project-Id` 请求头
- **会话启动**：使用工作目录匹配的项目（不再使用 `projects[0]`）
- **简报列表隔离**：使用限定范围的仓储
- **上下文监控**：按项目隔离文件（不再跨会话覆盖）

### 变更
- **Hook 脚本**：改用 `python -m aiteam.hooks.*` 模块调用方式（不再使用文件路径）
- **插件 hooks.json + .mcp.json**：统一为 python -m 命令
- **install.py**：基于模块的 hook，`~/.mcp.json` 用于跨项目 MCP

## [0.7.2] — 2026-04-02

### 新增
- **MCP 工具**：`project_update`、`project_delete`、`project_summary`、`task_subtasks`、`team_delete`、`briefing_dismiss`（共 72 个）
- **仪表盘项目改版**：状态标签（活跃/非活跃），可展开的详情行，唤醒设置标签页
- **项目摘要 API**：`GET /api/projects/{id}/summary` — 快速状态 + 优先任务

### 变更
- **项目隔离重新设计**：移除按项目分库方案（死代码，减少 180 行），统一 `context_resolve()` 使用进程级缓存
- **SQLite WAL 模式**：通过引擎事件监听器启用，支持多会话并发
- **禁用自动项目注册**：SessionStart 不再自动创建项目，提示用户通过 `project_create` 手动注册
- **context_resolve()**：移除危险的 `projects[0]` 回退策略，无匹配时返回空值

### 修复
- 多会话数据库锁：SQLite `journal_mode=WAL` + `busy_timeout=10s` 防止并发写入失败
- 数据回填：272 个孤立 Agent、57 个任务、72 个会议分配到正确项目
- 垃圾项目清理：移除 6 个自动创建的项目，去重量化项目
- 仪表盘 `ProjectSwitcher` 下拉框移除（原先会跳转到空白页）
- 唤醒 Agent `--output-format stream-json` 错误移除（与 `-p` 标志不兼容）
- 唤醒熔断器：仅统计真实失败（错误/超时），不统计跳过

## [0.7.1] — 2026-04-02

### 新增
- **Leader 简报系统** — 自主运行时的决策上报机制
  - 数据库表 `leader_briefings` + Pydantic 模型 + ORM
  - 3 个 MCP 工具：`briefing_add`、`briefing_list`、`briefing_resolve`
  - API 端点：GET/POST `/api/leader-briefings`，PUT `/{id}/resolve`，PUT `/{id}/dismiss`
  - Leader 在自主工作期间记录待决事项，用户返回后统一审阅
- **通过 CronCreate 自动唤醒** — SessionStart 启动时注入 CronCreate 指令
  - 每 3 分钟 Leader 自动检查任务墙并推进工作
  - 通过 `briefing_add` 上报决策，用户返回时汇报待处理事项
- **install.py** — 一键安装 hook、MCP 和验证
  - `python scripts/install.py` — 完整安装（hook + MCP + settings.json）
  - `python scripts/install.py --check` — 验证 9 个 hook、MCP、API、包
  - `python scripts/install.py --uninstall` — 移除配置，保留数据

## [0.7.0] — 2026-04-02

### 新增
- **唤醒 Agent 调度器** — 通过 `claude -p` 子进程自动唤醒 Agent
  - WakeAgentManager：子进程生命周期管理（communicate + 两阶段终止）
  - WakeSession 数据模型 + ORM + 7 个仓储 CRUD 方法
  - 7 层安全机制：数组参数、UUID 验证、按 Agent 加锁、全局信号量（最大=2）、熔断器、提示/数据 XML 分离、环境变量清理
  - 分诊预检：无可执行任务时跳过唤醒（约 70% 跳过率）
  - 紧急停止 API：`PUT /wake-pause-all`、`PUT /wake-resume-all`
  - StateReaper 集成（即发即忘 + 优雅关闭）
  - allowedTools 预设：安全模式（无 Bash）/ 含 Bash 模式（显式启用）
- **CronCreate 会话唤醒** — 验证 CC 内置定时任务用于唤醒当前会话
- 20 个 wake_manager 单元测试（全部通过）
- 唤醒会话结果追踪（已完成/超时/错误/熔断/分诊跳过）

### 修复
- `context_resolve()` 自动项目选择：通过工作目录匹配 root_path，不再盲目选择第一个项目
- Hook 路径编码：将 hook 脚本移至 ASCII 路径（`~/.claude/plugins/ai-team-os/hooks/`）
- Hook 豁免列表：将 claude-code-guide、tdd-guide、refactor-cleaner 添加到非阻塞 Agent 类型
- 调度器路由中 `valid_actions` 缺少 "wake_agent"（导致无法创建 API）
- 信号量私有 API 访问（`_value`）替换为 `locked()`
- 熔断器：仅统计真实失败（错误/超时），不统计跳过
- `duration_seconds` 现已正确计算并记录
- `shutdown()` 字典迭代安全（取消前先快照值）
- 全局 MCP 配置：添加 `cwd` 字段以支持跨目录使用
- 数据迁移：将 19 个任务 + 1 个团队从错误项目移至正确项目

### 变更
- `_clean_env()` 从白名单策略改为黑名单策略（继承全部，排除密钥）
- 插件清单：添加 `hooks` 字段指向 `hooks/hooks.json`
- 插件 `.mcp.json`：本地开发模式使用 `python -m aiteam.mcp.server` 并指定 `cwd`

## [0.6.0] — 2026-03-22

### 新增
- 工作流编排流水线（7 个模板，自动阶段推进）
- 流水线强制执行：task_type 参数 + 逐步阻塞
- 跨项目消息系统（v1，单机版）
- 自动更新机制（scripts/update.py）
- 团队清理提醒（SessionStart + 规则 15）
- 独立安装方式（hook 复制到 ~/.claude/hooks/）
- CC 插件包结构
- 卸载脚本（scripts/uninstall.py）
- 仪表盘：活动表格 + 决策时间线增强

### 修复
- 全局 MCP 配置：使用 ~/.claude.json（而非 settings.json）
- 安装依赖（fastapi、uvicorn、fastmcp 改为必需依赖）
- SessionStart API 重试（针对时序问题重试 3 次）
- B0.9 噪音降低（首次提醒后每 10 次调用提醒一次）
- Windows UTF-8 编码修复（所有 hook 脚本）

## [0.5.0] — 2026-03-22

### 新增
- 跨项目消息系统（2 个 MCP 工具 + 4 个 API 端点 + 全局数据库）
- 自动更新机制（scripts/update.py + install.py --update）
- SessionStart 24 小时冷却更新检查
- 独立安装：hook 复制到 ~/.claude/hooks/ai-team-os/
- 全局 MCP 注册到 ~/.claude/settings.json

### 变更
- 安装步骤缩减为 3 步（API 随 MCP 自动启动，无需手动启动）

## [0.4.0] — 2026-03-21

### 新增
- 按项目数据库隔离（阶段 1-4）
- EnginePool 带 LRU 缓存的多数据库管理
- ProjectContextMiddleware（X-Project-Dir 请求头路由）
- 迁移脚本：按 project_id 拆分全局数据库
- StateReaper + 看门狗多数据库适配
- 仪表盘项目切换器
- install.py：完整入门流程（hook + Agent + MCP + 验证）
- GET /api/health 健康检查端点

### 修复
- Windows UTF-8 编码修复（所有 hook 脚本从 gbk 转为 utf-8）
- 团队模板引用实际的 Agent 模板名称

## [0.3.0] — 2026-03-21

### 新增
- 工作流强制执行：规则 2 任务墙检查 + 模板提醒
- 本地 Agent 阻塞（B0.4）：所有非只读 Agent 必须有 team_name
- Council 会议模板（3 轮多视角专家评审）
- 会议自动选择：跨 8 个模板的关键词匹配
- 团队关闭时级联关闭会议
- find_skill MCP 工具，3 层渐进式加载
- task_update MCP 工具 + PUT /api/tasks/{id}
- 6 个新增 MCP 工具（共 55 个）
- 467+ 个测试

### 修复
- S1 安全正则捕获大写 -R 标志
- S1 heredoc 误报
- 规则 7 任务墙计时器初始化
- 会议过期时间从 2 小时调整为 45 分钟
- B0.9 基础设施工具豁免于委派计数器

## [0.2.0] — 2026-03-20

### 新增
- LoopEngine 与 AWARE 循环
- 任务墙（评分排序 + 看板视图）
- 调度器系统（周期性任务）
- React 仪表盘（6 个页面）
- 会议系统（7 个模板）
- 26 个 Agent 模板，覆盖 7 个类别
- 失败炼金术（抗体 + 疫苗 + 催化剂）
- 假设分析
- 国际化支持（中文/英文）
- 研发监控系统（10 个信息源）

## [0.1.0] — 2026-03-12

### 新增
- MCP 服务器 + FastAPI 后端
- CC Hooks 集成（7 个生命周期事件）
- 团队/Agent/任务/项目管理
- SQLite 存储 + 异步仓储
- 会话启动时行为规则注入
- 事件总线 + 决策日志
- 记忆搜索
