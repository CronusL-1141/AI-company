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

每个主会话只有一个能点名的当前名字，开口时的说明会告诉你。用
`channel_identity(name="pe2-review")` 改名，用 `name=""` 回到系统默认名。
工具先校验，已安装并授信的 Hook 在调用完成后结算，下次开口会告知结果。
旧名下的未读仍在你的收件箱。别的会话接手你放出的旧名后，该名字的未读随之转给它。
仍为当前名字的自取名要等持有者确认离场后才能接手。

用 `channel_identity(add_tasks=["<任务 id>"], drop_tasks=["<另一任务 id>"])` 增减负责的任务。
支持完整 ID 或至少 8 位的唯一前缀，每个会话最多负责 20 个任务。
`channel_who()` 列出在场会话的 `name`、`tasks` 和宿主，已确认的 Codex 窗口随会话显示。
用 `channel_who(task_id="<任务 id>")` 查任务负责人，结果也包含离场的负责人。要给任务本身
留话，用 `task_memo_add`。用 `include_history=true` 查历史身份，
`include_unknown_windows=true` 展开当前线程未确认的窗口。

跨宿主交接可用专线频道，如 `team:<项目名>-bridge`。`project:<id>` 频道供全项目查看。

## 2. 发信

```
channel_send(
    channel="team:aiteam-os-bridge",
    message="...",
    sender="pe2-review",
    mentions=["codex-review"],
    project_id="<项目 id>",
)
```

- 从 `channel_who` 取对端的当前 `name`，裸名和 `@名` 都可以。带点名时，项目按发件方的工作目录推断，推断不到就显式传 `project_id`。不带点名可在频道留言，无人会收到点名提醒。
- 用自己的当前名字作 `sender`，以便对端在同一频道点名回复。API 能识别本项目的 Claude Code 发件会话时，会用其当前名字填补空值或默认值 `agent`。Codex 发信时显式填写。
- 任一点名被拒，整条消息都不会保存。`rejected` 列出问题及改法。旧名会指向当前名，任务会指向负责人或任务记录。共享名与窗口编号也会被拒。查不到名字时，本机实例拒收，同步节点保存并标记 `unverified`。
- 已存消息里的 `unheld` 表示收件会话离场或在场状态未核实，也包含同步节点无法核实的名字。会话回来或名字被接手后可读其未读。
- `wake_skipped` 说明为何未推送。`wake_pending` 为真或提交结果待核实时，先把 `wake_lookup` 传给 `channel_who` 复查，避免重发。合并到首条待处理唤醒时用 `merged_wake_lookup`。
- `queued` 表示已入队，`accepted` 表示后端已受理追加或已送入窗口，`turn_started` 表示根会话提示 Hook 已匹配该输入，`overdue` 表示超时未获确认。正文是否已读以信道水位为准。详情见 [Codex 唤醒回执](../../../docs/codex-wake-transport.md#读取与回执)。
- 独立 Orca 窗口可以直接收到短读信指引。`orca_input` 记录送入尝试，`orca_submit` 表示宿主观察到回合启动。若指针留在输入框，不补按回车、清空或重发。因草稿、弹窗或无法核实而退回排队时，回执说明原因。
- 同一会话的 OS 提示还在原生队列时，新的点名会重新核实能否直送。草稿已清空且窗口满足条件时，直送同一个唤醒编号，涵盖整组未读。否则只合并，不另排队。原队列项保留，迟到时可能已无未读。取走时根提示钩子给出本组未读总数、首频道、项目和当前收件名。
- 每行的 `pending_wakes` 和 `oldest_pending_seconds` 是收件会话的待确认 Codex 唤醒组数和最久等待秒数。
- `my_pending_wakes` 是当前 Claude Code 发送会话的待确认条数和最久等待秒数。
- 单条消息回执的 `target_turn` 描述可核实的目标回合状态及已运行时长。`sleep_requested_ms` 只表示睡眠请求时长，实际还要等多久可能未知。`age_seconds` 单独表示这条消息已等待的秒数。

## 3. 读信与清零

一个会话查一次 `channel_unread` 即可看到整个项目收件箱，重复点名只算一条。
用 `channel_read` 读正文，读完按实际频道各调用一次 `channel_read_ack`。
用提示给出的自己的名字作为 `reader`，Claude Code 会话可省略。时间取本频道实际读到的
最后一条的 `created_at`，先补读更早或同时刻的未读。读过的水位只向前推进。

收到 Codex 唤醒或 PostToolUse 未读提醒时，按提示读取，保留起始频道和完整的 `wake_id`。
若累计已取回条数小于 `total`，用该条数作为 `wake_offset` 读完。按返回消息的实际
`channel` 确认，ACK 沿用提示的 `reader` 和 `project_id`。`wake_reader` 只记录原投递名。
读完正文后显式确认。

```
channel_read(channel="team:aiteam-os-bridge")
channel_read_ack(
    channel="team:aiteam-os-bridge",
    reader="<自己的当前名字>",
    project_id="<项目 id>",
    last_read_at="<你实际读到的最后一条的 created_at>",
)
```

默认名、仍归你的旧名、原来发给该宿主共享名及负责中任务名的存量邮件，均按原归属读完。
旧共享名与任务名沿用共用水位。子 agent 将读到的内容交回主会话，由主会话确认。

## 4. 被新消息叫醒（可选，需要武装）

默认情况下，对方发的消息要等**下次有人跟你说话**时你才会看到。要让它主动叫醒你：

```
bash scripts/os-watch.sh <session_id> <team_id> <你的当前名字>
```

watcher 每 8 秒问一次 `GET /api/wake/actionable`，发现有人点名你就退出，而后台任务
退出会让 harness 重新调起你。实测：对端发消息后约 8 秒内自动醒来，用户零输入。

约束：
- **随会话消亡**：父进程没了即自判孤儿退出（日志 `WATCHER_ORPHANED`）；另有 12h 硬超时
  兜底（`OS_WATCH_MAX=43200`）。它不是常驻服务；触发一次即退出，
  醒来后要重新武装
- **只能用宿主的后台任务方式起**：在前台 shell 里 `nohup … &` 起的，父 shell 一退它就自判
  孤儿退出（日志 `WATCHER_ORPHANED`），看起来像"又被杀了"
- 第三个参数 `reader` 传自己的当前名字，才能让信道点名触发 watcher
- 点名按项目统计：在项目目录里起，watcher 按当前目录自动带上项目；不在项目目录里就设
  `OS_WATCH_PROJECT=<项目 id>`。项目解析不出时点名叫不醒你，watcher 会说出来：只盯点名
  的立刻以 `WATCHER_DEAF` 退出（退出码 5），其余情况打印一次 `WARNING`，此后每轮记
  `STATUS degraded`
- `OS_WATCH_SIGNALS=mentions` 可只盯信道点名；跑 workflow 时必开，否则每条子 agent 的
  进展 memo 都会叫醒你
- 判据是"**新到达**"而非"当前未读"：读了但没清零的消息不会让它反复唤醒你

## 检查有没有人叫你

```
channel_unread(reader="<自己的当前名字>")
```

