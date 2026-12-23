# 技术参考

[English](technical-reference.md) · [简体中文](technical-reference.zh-CN.md)

架构、hook 注册面、Agent 模板与源码目录。

## 系统架构

概览：**127** 个 MCP 工具 · **293** 个 REST 端点 · **24** 个 Dashboard 页面 · **8** 个 Agent 模板 · **42** 个生态研究工具 · **48** 项红线机检不变量。

```text
Claude Code native agents -> CC MCP / hook adapter    \
                                                      > Shared OS API -> SQLite
Codex native agents       -> Codex MCP / hook adapter /       |
                                                             +-> Dashboard
```

数据库保存按项目归属的任务、记忆、报告、信道与观测。各宿主管理自己的脚本、注册、授信和原生 Agent 控制；共享 OS 后端不会合并这些设置。

## 分层

```
Layer 5: Web Dashboard    — React 19 + TypeScript + Shadcn UI（24 个页面）
Layer 4: CLI + REST API   — Typer + FastAPI
Layer 3: Team Orchestrator — LangGraph StateGraph（可选 extra — 仅 CLI 图执行需要）
Layer 2: Memory Manager   — 内置 SQLite 存储 + 纯 Python BM25 检索
Layer 1: Storage          — SQLite（WAL 日志）· PostgreSQL 支持在路线图上
```

## 宿主适配器

Claude Code 插件与 Codex 适配器通过独立的安装和授信面向同一个 OS 供数。Codex 适配器位于 `plugin/harness/codex/`，观测入口必须与匹配的 helper 模块一同安装。下方事件映射只描述 Claude Code 适配器。

## Hook 系统（9 个脚本 / 16 个生命周期事件 - Claude Code 适配器）

`POST` 表示不起进程：由 Claude Code 把事件直接发给本机服务（`/api/hooks/cc`），并显示返回的内容。需要 Claude Code 2.1.63 或更高版本；版本更低时这些事件不会被记录，安装器和会话启动都会提示。服务不在时 `POST` 也不作判定：守卫放行所有命令。开了 Claude Code 沙箱的话，在 `sandbox.network.allowedDomains` 里加上 `"127.0.0.1"`。

```
SessionStart     → auto_install.py, session_bootstrap.py, send_event.py
                   - 自动安装依赖 + 注入启动简报（协议 / 任务墙计数 / 方向记忆）；恢复时只补有变化的段落
                 → session_bootstrap.py resume-tick（仅 resume/fork）
                   - 每次启动都不同的时间戳，避免 Claude Code 连同提示行整批去重
SubagentStart    → inject_subagent_context.py, POST - 注入子 Agent OS 规则（2-Action 等）
SubagentStop     → POST                          - 记录子 Agent 生命周期事件
PreToolUse       → POST                          - 记录工具调用；拦下会丢掉工作或带出机密的命令（拆掉还有未保存工作的 worktree 或分支、提交到别的会话占用的分支、`git add` 敏感文件）；提醒危险命令、派工与 Workflow
PostToolUse      → POST                          - 记录工具调用；深扫报告存好后关联到它的记录；前台子 agent 返回时标上下文水位与复用建议；子 agent 越过交接线时提示它写交接 memo
PostToolUseFailure → POST                        - 工具调用失败或被打断时收尾活动记录（状态记为 error）
TaskCompleted    → POST                          - 记录 CC 任务完成（只观测）
TaskCreated      → POST                          - 记录 CC 任务创建（只观测）
TeammateIdle     → POST                          - CC 自己的队友空闲信号，与 OS 存活判据并列记录（只观察，不改任何状态）
UserPromptSubmit → context_tracker.py            - 上下文追踪
                 → channel_unread.py             - 信道未读徽章
                 → agent_watermark.py user-prompt - 子 agent 交付报告时标上下文水位与复用建议
SessionEnd       → POST                          - 记录会话结束事件
Stop             → POST                          - 记录停止事件
PermissionDenied → permission_denied_recovery.py - 权限拒绝自愈
PreCompact       → pre_compact_save.py           - 记下正在压缩的是哪一代上下文（触发后仍可能取消）
PostCompact      → POST                          - 确认压缩真的发生了
                 → pre_compact_save.py PostCompact - compact 启动没跑时，把简报记为已不在压缩后的上下文里，下一条消息补上
WorktreeRemove   → POST                          - 隔离工作区消失
```

## Agent 模板

`plugin/agents/` 随包提供 8 个 Agent 模板。其中四份按工作形态划分，不按岗位：派工书写任务与重点（安全、性能、某类输入），模板写每次都适用的规则。每份的 description 写明派工书要给什么、什么情况改用谁。

| 模板 | 负责 | 派工书写 | 改用 |
|------|------|---------|------|
| `builder` | 在派工方指定的工作树里实现改动或修复缺陷，自测到可交审，改到的代码顺手整理 | 做什么、先查实什么、写集、点名要加的验证；可选「只做最小修复」或「这片代码的设计由你定」 | 只查不改：`reviewer` |
| `reviewer` | 对指定提交、分支或范围做对抗审查：在隔离探针里复现，正确性与代码健康并列审，给出能否合入的结论 | 审查对象（提交，或作者工作树里未提交的改动，加上底座）、依据、作者自述与重点、要不要跑全量 | 要改代码：`builder` |
| `researcher` | 只读取证：代码、数据、运行现场或外部资料，每条结论带来源，全文落报告库 | 要回答的问题、范围与已排除的方向、报告用途 | 只找代码位置：内置 Explore；出方案：`architect` |
| `architect` | 可供拍板的设计文档：现状、选项与取舍、推荐、迁移与验收、待拍板清单 | 要解决的问题与用户原话、约束与既有决定、输入材料、文档落点 | 实现：`builder` |
| `support-meeting-facilitator` | 主持一场多 Agent 会议，把结论上墙 | 议题与参会者 | |
| `debate-advocate` / `debate-critic` | 结构化辩论的正反方；反方也可单独派作方案的对抗审查视角 | 待辩论的方案 | |
| `team-member` | 执行单个任务的通用成员，收到会议邀请时按 `meeting-participate` 技能参会 | 任务 | |

**8 个 Agent 模板中有 7 个声明最小权限**：builder、reviewer、researcher、architect 禁用删项目、重启 API 与改 Agent 状态三个 OS 工具（状态由 hook 生命周期流转），researcher 另禁 Edit / Write / NotebookEdit；会议主持与辩论正反方禁用前两个。Claude Code 2.1.281 对项目级与用户级定义都会强制执行（2026-09-25 实测）；更早的版本可能只把它当声明。Codex 使用自己的原生权限控制，不解释 CC 模板字段。

### 项目槽位

`builder`、`reviewer`、`researcher`、`architect` 由 `plugin/agent-templates/` 下的模板源合成。模板源标出槽位：每个项目都有、但写法各不相同的那几段，比如工作树怎么建、用什么命令验证、提不提交、报告交到哪。项目只写这几段，放在 `.claude/agent-slots/<name>.md`：

```markdown

template: builder

## commit
- 不提交，改动留在工作树里，由派工方合入。

## verify
- 跑改动所在包的 `make test`，交卷前跑 `make lint`。
```

在项目根运行 `aiteam agents compose`，生成 `.claude/agents/<name>.md`：分发版的固定正文，槽位换成项目的内容，名字不变，于是在这个项目里顶替分发版。合成版与填充文件一起入库，新建的工作树也能拿到。`aiteam agents compose --check` 只比对不写，有差异返回非零，可以接进项目自己的提交前检查；OS 更新后重新运行 compose 拿到新的模板正文。compose 只在你运行时写，只覆盖自己生成的文件，遇到不认识或空的槽位、槽位里有三级及以下标题、目标位置是手写文件时报错，不猜。

Claude Code 可将分发版安装为原生 Agent 定义，包括 Claude Code 配置目录 `agents/` 中的全局副本。安装、更新、卸载只替换或删除字节等于 OS 发布过的某个版本的副本（模板账本 `plugin/config/agent-template-ledger.json`）；你改过的模板、你自己写的同名文件一律保留，并在输出里点名；`/os-doctor` 报告哪些副本是最新、落后、你自己的或退役残留。Codex 适配器把同样四份按工作形态的模板装成 Codex 角色（`<codex-home>/agents/<name>.toml`，由同一份模板源生成），记入安装回执，你改过或自己写的同名角色保留不动；模型与权限仍由 Codex 自己管，CC 模板的 frontmatter 不是 Codex 的格式。

## 项目结构

```
ai-team-os/
├── src/aiteam/
│   ├── api/           — FastAPI REST 端点（293 条路由）
│   ├── mcp/
│   │   ├── server.py  — MCP 服务器入口
│   │   └── tools/     — 20 个工具模块（共 127 个 MCP 工具）
│   ├── loop/          — 任务墙引擎 + Watchdog + 已冻结的失败分析
│   ├── meeting/       — 会议系统
│   ├── memory/        — 团队记忆
│   ├── orchestrator/  — 团队编排器
│   ├── storage/       — 存储层（SQLite，WAL 日志）
│   ├── templates/     — Agent 模板基类
│   ├── hooks/         — CC Hook 脚本（16 个生命周期事件）
│   └── types.py       — 共享类型定义
├── plugin/
│   ├── agents/        — 8 个 Claude Code Agent 模板（.md），带槽位的几份是生成物
│   ├── agent-templates/ — 带项目槽位的模板源（aiteam agents compose）
│   ├── harness/codex/ — 独立 Codex 适配器、Hook 清单与 helper
│   └── .claude-plugin/ — Claude Code 插件清单
├── dashboard/         — React 19 前端（24 个页面）
├── scripts/           — 预检 + 红线不变量机检（含 README 数字机检）
├── docs/              — 设计文档 + 生态集成配方
├── tests/             — 单测、集成与端到端检查
├── install.py         — Claude Code 源码安装器
└── pyproject.toml
```
