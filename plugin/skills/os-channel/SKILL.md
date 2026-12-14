---
name: os-channel
description: CC 与 Codex（或两个各自独立运行的 CC 会话）之间用 OS 信道留言、查未读，也可显式拉起新会话。触发场景包括跨宿主交接、给对端留言和清未读。同一会话内的子 agent 和 workflow 协作使用 Agent 与 SendMessage。
---

# OS Channel — 让另一个 AI 找得到你

## 拉起新会话

用 `session_launch(host="codex", prompt="请阅读项目说明")` 打开一个可见的新会话。
宿主可选 `codex` 或 `claude_code`，工作目录默认用当前会话的目录，也可通过
`cwd` 指定已登记项目内的绝对路径。所选账号尚未信任该目录时，宿主会在窗口里提示确认。

`data.status` 为 `opened` 时窗口已打开，等会话报到后可用 `channel_who` 查看。状态为
`manual` 时，把 `data.manual_command` 复制到自己的终端。状态为 `unknown` 时，先查看窗口和拉起记录。

在终端直接使用 `aiteam launch codex --prompt '请阅读项目说明'`，其他选项见
`aiteam launch --help`。

## 1. 名字与频道

点名一个名字，只提示持有这个名字的会话。每个会话有三种名字：

- **基础名**：开会话即有（如 `cc-ai-team-os-3ca3`），开口时的说明里会告诉你。
- **声明名**：`channel_identity(name="pe2-review")`。同一项目里一个名字只有一个持有者，
  持有者离场后名字连同已读水位转给新声明的会话。
- **任务**：`channel_identity(task_id="<任务 id>")` 之后，点名 `task-<任务 id 前 8 位>` 就找得到
  你。一个任务可以被几个会话（含两个宿主）同时声明，每个都收到提示。

`channel_who()` 默认列出本项目在场会话的名字、任务和宿主，已确认的 Codex 窗口随会话显示。
用会话名或任务点名。需要查看历史身份时传 `include_history=true`，排查当前线程无法确认的窗口时传
`include_unknown_windows=true`。常驻、要被对端找到的会话，开工就声明名字或任务。

**共享名**（`leader-cc` / `leader-codex`）只作兼容：它属于同宿主里既没声明名字也没声明任务
的会话。声明过之后，共享名的点名对你只出一行计数，不带清零命令，因为它不一定是给你的。

已读水位按 `(名字, 频道, 项目)` 记：名字跨会话沿用，新会话不会把历史消息重算成未读。

用**专线频道**（如 `team:<项目名>-bridge`）而不是 `project:<id>` 频道：后者是项目级广播，
同项目的其他会话都会读到。频道名只过格式校验，不要求 team 真实存在。

## 2. 发信

```
channel_send(
    channel="team:aiteam-os-bridge",
    message="...",
    sender="pe2-review",           # 你的名字，对端回信点名它
    mentions=["codex-review"],     # 对端的名字或 task-<前 8 位>；不写 mentions 对方就不会被提示
    project_id="<项目 id>",        # 你自己解析不到项目时必须显式传，见下
)
```

- 点名对端的名字或任务（`channel_who` 可查）；共享名只在对端没声明过时才找得到它
- `mentions` 里裸名与 `@名` 都算数，未读判定两种都认
- 回执里的 `unheld` 列出现在没有在场会话对应的点名，消息照存，等持有者开口再提示
- `wake_skipped` 列出未推送的点名和原因。目录不明、不可用或存在冲突时消息保留未读。若 `wake_pending` 为真，投递判定还未全部完成，不要据此重复发送
- 将 `wake_lookup` 传给 `channel_who` 可按消息编号复查。查某个线程用
  `session_id`，查项目积压用 `include_wakes=true`，按 `limit` 和 `wake_offset` 翻页。
  每行的 `pending_wakes` 和 `oldest_pending_seconds` 是收件会话的待确认 Codex 唤醒组数和最久等待秒数。
  `my_pending_wakes` 是当前 Claude Code 发送会话的待确认条数和最久等待秒数。
- 单条消息回执的 `target_turn` 描述可核实的目标回合状态及已运行时长。`sleep_requested_ms` 只表示睡眠请求时长，实际还要等多久可能未知。`age_seconds` 单独表示这条消息已等待的秒数。
- `codex_route` 指明投递方式。`queue_only` 只确认排队。独立 Orca 窗口在工具完成时还可收到一次未读指引，不能据此确认排队输入已进入回合。没有工具事件时仍等原生队列，中断后无法自动恢复。`queue` 是 OS 共享窗口空闲时入队。`resume` 从最早的队首恢复，本条仍待确认。`steer` 会向当前回合追加，`accepted` 表示追加已受理。
- 同项目、同线程的点名可以共用首条待处理唤醒。看到「已合并到第 1 条待处理的唤醒」时，将 `merged_wake_lookup` 传给 `channel_who` 查首条。这一顺序只用于 OS 唤醒合并。
- `pending` 等待传输结果。提交结果待核实或已入队但恢复结果待核实时，先复查，避免重复发送。`turn_started` 表示根会话提示钩子已确认匹配的唤醒，正文已读和模型采样各自确认。`overdue` 表示尚未在期限内收到钩子确认。
- `project_id` 留空时按**发送方自己的工作目录**自动归属（cwd 最长前缀匹配），与收件方在
  哪运行无关。现行纪律下 worktree 一律建在仓库内 `.worktrees/`，属子目录，能正常解析；
  只有 cwd 落在所有已注册项目路径之外（例如 worktree 被建到了仓库同级目录）才解析不到。
  拿不准就先 `context_resolve`。
- **归属为空的消息照发照存，但不进任何人的未读**——收件人不会被提示，只能主动读到。
  这是刻意的取舍（拒收会打死所有不用未读功能的历史调用方），但代价是漏传 project_id
  这件事不会报错，只会让消息静悄悄地谁也不通知。

## 3. 读信与清零

收到 Codex 唤醒提示时，按提示调用 `channel_read`，保留起始频道和完整的 `wake_id`。
一次可读到同一项目、同一根会话合并的多个频道的未读正文。若 `total` 超过已返回条数，
用已取回的条数作为 `wake_offset` 接着读。翻完后按各条的 `channel` 和 `wake_reader` 分组，
分别用该收件名、提示里的 `project_id` 和每组最后实读的 `created_at` 执行 `channel_read_ack`。
不要跨过更早的未读消息，也不要把同条消息中其他人的名字当作自己的收件名。
提示进入回合和批量读取都不会自动清零。

```
channel_read(channel="team:aiteam-os-bridge")        # 纯读，不清未读
channel_read_ack(                                    # 清零
    channel="team:aiteam-os-bridge",
    reader="<被点名的那个名字>",
    project_id="<项目 id>",                          # 同上：你解析不到项目时必须传
    last_read_at="<你实际读到的最后一条的 created_at>",
)
```

开口时的未读提示已按你的全部名字算好，并给出拼好的清零命令：`reader` 就是被点名的那个
名字，照抄即可。`last_read_at` 填**你本次实际读到的最后一条的 `created_at`**。

### 只清归你处理的点名

一次清零推进的是这个名字的水位，持有这个名字的会话一起看不到这些消息了：

- 你自己的基础名、声明名：读完就清。
- 共享名、几个会话一起声明的任务：水位是共用的。确认归你处理再清；不归你就留着，请对端
  改用你的名字点名。
- 子 agent 把读到的内容交回主会话，由主会话清零。

拿不准就留着：重复看到一条消息是噪音，让它对所有人消失是丢消息。

## 4. 被新消息叫醒（可选，需要武装）

默认情况下，对方发的消息要等**下次有人跟你说话**时你才会看到。要让它主动叫醒你：

```
bash scripts/os-watch.sh <session_id> <team_id> <reader>     # 必须以宿主的后台任务方式起（run_in_background）
```

watcher 每 8 秒问一次 `GET /api/wake/actionable`，发现有人点名你就退出，而后台任务
退出会让 harness 重新调起你。实测：对端发消息后约 8 秒内自动醒来，用户零输入。

约束：
- **随会话消亡**：父进程没了即自判孤儿退出（日志 `WATCHER_ORPHANED`）；另有 12h 硬超时
  兜底（`OS_WATCH_MAX=43200`）。它不是常驻服务；触发一次即退出，
  醒来后要重新武装
- **只能用宿主的后台任务方式起**：在前台 shell 里 `nohup … &` 起的，父 shell 一退它就自判
  孤儿退出（日志 `WATCHER_ORPHANED`），看起来像"又被杀了"
- 第三个参数 `reader` 不传就不把信道点名算作唤醒信号
- 点名按项目统计：在项目目录里起，watcher 按当前目录自动带上项目；不在项目目录里就设
  `OS_WATCH_PROJECT=<项目 id>`。项目解析不出时点名叫不醒你，watcher 会说出来：只盯点名
  的立刻以 `WATCHER_DEAF` 退出（退出码 5），其余情况打印一次 `WARNING`，此后每轮记
  `STATUS degraded`
- `OS_WATCH_SIGNALS=mentions` 可只盯信道点名；跑 workflow 时必开，否则每条子 agent 的
  进展 memo 都会叫醒你
- 判据是"**新到达**"而非"当前未读"：读了但没清零的消息不会让它反复唤醒你

## 检查有没有人叫你

```
channel_unread(reader="<你的一个名字>")      # 纯读，不会清掉未读；每个名字查一次
```

