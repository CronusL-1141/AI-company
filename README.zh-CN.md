[English](README.md) | [中文](README.zh-CN.md)

# AI Team OS

### 上次做到哪，换个会话接着做。Claude Code 和 Codex 都行。

AI Team OS 把任务、进展和决定记在你自己的电脑上。新开的会话能查到改了什么、为什么这么改、还剩什么没做。只用 Claude Code 或只用 Codex 都可以，也可以让两个工具接到同一个项目。

**[试一次交接](#试一次交接)** · **[安装](#安装)** · [文档](#文档) · [更新记录](CHANGELOG.zh-CN.md)

[![Release](https://img.shields.io/github/v/release/CronusL-1141/AI-company)](https://github.com/CronusL-1141/AI-company/releases) [![Python](https://img.shields.io/badge/Python-3.11%2B-blue)](https://python.org) [![License](https://img.shields.io/badge/License-MIT-green)](LICENSE)

![Dashboard 里的一个项目：一个 Codex 会话和两个 Claude Code 会话正在工作，一条任务暂缓，还有接下来的三条任务](docs/screenshots/readme-overview.png)

*演示数据：同一个项目里，一个 Codex 会话和两个 Claude Code 会话正在工作，一条任务暂缓，右侧是接下来要做的事。*

> ⚡ **v1.19.0** 带来新的 Dashboard、按 API 价格折算的用量，以及被点名就会醒来的会话。从旧版更新前，请先看[升级须知](CHANGELOG.zh-CN.md)。

## 试一次交接

昨天 Claude Code 把接口限流做了一半。今天你打开 Codex，它不知道昨天做到了哪一步。有了共同的记录，它自己就能查到。

打开你的项目，先让会话把这个目录登记到 AI Team OS，每个项目只需要一次。然后：

**1. 在一个会话里**，用哪个工具都行，说：

> 建一个任务「给 API 加限流」，记下我们的决定：用滑动窗口，因为客户端会突发请求。任务先开着，下一步测试按 key 的限额。

**2. 关掉它，在同一个项目里新开一个会话**，用哪个工具都行，问：

> 在 AI Team OS 里找到 API 限流的任务。我们定了什么，为什么，下一步做什么？

新会话没看过前一段对话，它是从任务和备注里找到答案的：用滑动窗口，因为有突发请求，还差按 key 的限额没测。你在 Dashboard 里看到的也是同一份记录。

**以后每次开工**，可以这样说：

> 看看 AI Team OS 里还有哪些任务没做完，接着做最急的那条。边做边把进展和决定记到任务上。

## 你会得到什么

### 查得到当初为什么这么改

<img align="right" width="400" alt="搜索 rate limit，列出这条任务、最初的做法、遇到的问题、换成的做法，以及另一条在等它的任务里的决定" src="docs/screenshots/readme-search.png">

任务、备注、决定和报告都能在一处搜到，在 Dashboard 里搜或让会话去搜都可以。

图里搜「rate limit」，前因后果就都出来了：最初的做法、遇到的问题、后来换成了什么，还有另一条任务正等着它的结果。

搜索在本机完成，不调用模型。

<br clear="right">

### 看得到谁在做什么

每个项目里有哪些 Claude Code 和 Codex 会话在工作、有几个帮手、跑了多久、最近做了什么，都看得到。会话停了，任务还开着，最近的进展也留在上面，等下一个会话来接。

![两个 Claude Code 会话和一个 Codex 会话，各自带着帮手，写明在做什么、多久前有动作](docs/screenshots/readme-agents.png)

[看看 Dashboard](docs/dashboard.zh-CN.md)

### 跨会话发消息

在 Claude Code 里点名一个 Codex 会话，或者反过来，请它审查、问它问题、向它回报结果，都不用你在两个窗口之间复制粘贴。在 macOS 和 Linux 上，空闲的会话可以自己醒来读消息；没醒来的话，消息会留到你下次用那个会话时。

[消息怎么收发](docs/features.zh-CN.md#消息与通知)

### 知道用掉了多少

两个工具的用量按项目、模型和日期统计，并按公开的 API 价格估算金额。这是估算，不是你的账单。

![近 30 天的几个数字、近一年各项目的用量，以及一天一格的热力图](docs/screenshots/readme-usage.png)

[用量怎么算](docs/usage.zh-CN.md)

<a id="选择安装路径"></a>
## 安装

需要 Git、Python 3.11 或更新版本（命令是 `python3`），以及 Claude Code 或 Codex。请用系统 Python，不要用虚拟环境。两个都用就两节都做，它们共用一份数据库。

### Claude Code

macOS、Linux、Windows 都可以：

```bash
claude plugin marketplace add CronusL-1141/AI-company
claude plugin install ai-team-os
```

重启 Claude Code。第一次启动会安装 Python 依赖，按提示再重启一次。然后运行 `/mcp`，确认 `ai-team-os` 已连接。

Homebrew 和部分 Linux 发行版自带的 Python 默认不允许 `pip` 装包。遇到这种情况，第一次请这样启动 Claude Code：

```bash
PIP_BREAK_SYSTEM_PACKAGES=1 claude
```

<a id="方式-ccodex-适配器生命周期"></a>
### Codex

macOS 或 Linux，在一个会长期保留的目录里：

```bash
git clone https://github.com/CronusL-1141/AI-company.git
cd AI-company
python3 install.py --package
python3 scripts/codex_adapter.py install --api-url http://127.0.0.1:8000
```

如果 AI Team OS 已经在运行，地址换成 `aiteam service status` 打印的那个。然后重新打开 Codex，按提示批准它的 hook。

### 确认装好了

打开一个项目，说：「把这个项目登记到 AI Team OS，再列出它的任务。」然后打开 Dashboard 就能看到它。地址可以直接问这个会话，也可以在终端运行 `aiteam service status`。

<a id="共享-api-与更新"></a><a id="数据与配置放在哪"></a>
源码安装、更新、多个账号、数据目录和卸载，见[安装与维护](docs/installation.zh-CN.md)。

## 使用前须知

- **在你自己的电脑上运行。** 一个本机服务监听 `127.0.0.1`，数据存在 `~/.aiteam` 的 SQLite 数据库里，不用注册账号。它会联网检查新版本和公开的模型价格；其他联网只发生在你主动用到的功能里，比如查 GitHub 仓库。
- **会给接入的工具加上 hook 和 MCP 工具。** 工具定义会占一些上下文，可以[少加载一些](docs/mcp-tools.zh-CN.md#少加载一些工具)。
- **不替你运行 Agent。** Claude Code 和 Codex 各用各的 Agent、权限和设置。
- **能交接的只有记下来的内容。** 会话边做边记任务、进展和决定。没人记下的，下一个会话也查不到。

## 常见问题

**必须同时用 Claude Code 和 Codex 吗？** 不必。同一个工具的两个会话之间一样能交接。

**为什么不直接写在 `CLAUDE.md` 这样的文件里？** 一直有效的规则适合写在那里。任务却随时在变：在这里能看到哪些还开着、谁在做，能搜到之前发生过什么，不用谁去手工维护一份共享文件。

**要另外花钱吗？** AI Team OS 免费，它自己的存储和搜索不调用模型。会话照常使用你的 Claude 或 Codex 套餐，读取备注也算在里面。

**怎么卸载？** 两个工具的接入可以分别移除。数据默认保留，除非你明确要求删除。见[移除 AI Team OS](docs/installation.zh-CN.md#移除一个宿主的集成)。

## 文档

| 文档 | 内容 |
|---|---|
| [安装与维护](docs/installation.zh-CN.md) | 各种安装方式、更新、数据目录、卸载 |
| [功能](docs/features.zh-CN.md) | 记忆、检索、消息、会议、工作流追踪、生态研究 |
| [Dashboard](docs/dashboard.zh-CN.md) | 每个页面，附截图 |
| [用量与价格](docs/usage.zh-CN.md) | 用量和估算怎么来的，怎么合并多台电脑 |
| [MCP 工具](docs/mcp-tools.zh-CN.md) | 完整工具清单，怎么少加载一些 |
| [技术参考](docs/technical-reference.zh-CN.md) | 架构、hook、Agent 模板、源码目录 |

## 参与贡献

欢迎报问题、提想法、发 PR：[Issues](https://github.com/CronusL-1141/AI-company/issues)、[Discussions](https://github.com/CronusL-1141/AI-company/discussions)、[贡献指南](CONTRIBUTING.md)。

[MIT 许可证](LICENSE)
