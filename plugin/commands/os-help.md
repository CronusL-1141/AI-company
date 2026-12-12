---
name: os-help
description: 介绍 AI Team OS 能做什么，并按实际安装情况列出可用的命令与技能
---

# /os-help — 帮助信息

**不要背诵写死的命令表**。命令与技能会增减，写死的清单必然过时。现读现答：

- 可用命令与技能：本次会话已加载的技能描述列表，加上本会话 Claude Code 配置目录的
  `commands/`（`aiteam paths` 的 `claude.config_dir` 下）与插件 `commands/` 目录里的文件名。
- 工具能力：ai-team-os 这个 MCP server 的 server instructions 已按能力分组列在你的上下文里。
- 三个常用入口：任务墙 `task_list_project`、记忆 `memory_search`、报告 `report_list`。

## 讲清楚这几件事

- OS 是**跨会话的持久化治理层**：CC 会话是临时的，任务、记忆、报告、观测记录跨会话长存。
- **没有初始化这一步**：团队由 SubagentStart hook 在第一次派工时自动建。
- **会话启动简报只给必达内容**：两行协议、任务墙计数、方向记忆，有待决事项时加上；恢复会话时没变就不重发。
  任务墙明细用 `task_list_project`，团队与 Agent 用 `/os-status`。派工相关的规则（小活自己做、派出后不空等）
  和 `/loop` 建议不在启动简报里，在一段上下文里第一次派工时由 hook 提示一次；`/loop` 每轮做什么写在安装目录的
  `loop.md`；全部规则可从 `GET /api/system/rules` 取。
- Dashboard 与 API **同端口**，端口在 OS 数据目录的 `api_port.txt`（`aiteam paths` 可查数据目录）。
- 跨 harness 给另一个 AI 留言走 `/os-channel`；开会走 `/os-meeting` 与技能 meeting-facilitate；
  给 OS 维护者报 bug 或提建议走 `/os-feedback`。
- 在项目目录打开一个带第一句话的新会话，用 `session_launch` 或
  `aiteam launch codex --prompt '请阅读项目说明'`。其他选项见 `aiteam launch --help`。
