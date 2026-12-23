---
name: os-hooks
description: 查看 AI Team OS 的 Claude Code Hooks 注册状态与修复方式
---

# /os-hooks — Hook 注册面查看

你需要帮助用户查看 AI Team OS 的 Claude Code Hooks 注册状态。

## 只有一个注册面

AI Team OS 的 hook **全部注册在本会话 Claude Code 配置目录的 `settings.json`**（未设
`CLAUDE_CONFIG_DIR` 时为默认配置目录），由仓库根的 `install.py` 写入。两种形态：

- `"type": "command"`：Claude Code 起一个脚本进程。以 `plugin/hooks/hooks.json` 为准（数量以该文件实测
  为准），脚本运行期副本在该配置目录的 `hooks/ai-team-os/`。
- `"type": "http"`：Claude Code 自己把事件 POST 到本机 OS 服务的 `/api/hooks/cc`，不起进程。以
  `plugin/hooks/http_hooks.py` 的 `HTTP_HOOKS` 为准，只在 Claude Code 2.1.63 及以上登记。这些项里也有
  `command` 字段，Claude Code 不执行它，是给旧版安装器认归属用的，不要删。

两处的实际位置先跑 `aiteam paths` 看：`claude.settings` 与 `claude.main_chain_dir`。

**不要向项目级 `.claude/settings.local.json` 写 AI Team OS 的 hook**——与全局链并存会让每个事件双发。

## 用法

- `/os-hooks` — 查看当前注册状态
- `/os-hooks repair` — 重装/修复注册面

## 操作流程

下面的 `scripts/…` 与 `install.py` 都在 AI Team OS 仓库根目录执行。`install.py --update`
装的是执行它的那份 checkout：先确认它在 master，不要从 `.worktrees/` 里跑——旧分支会把
装机面静默装回旧版（安装器照样报 OK），worktree 会把安装钉在要删的目录上。

### 无参数：查看状态

1. 读取 `claude.settings` 那份 settings.json 的 `hooks` 段，列出事件与 matcher。
2. 跑一次三方一致性机检（注册面是否与仓库定义对得上）：
   ```bash
   python3 scripts/check_hook_surface.py
   ```
3. 核对 `http` 项的 `url` 端口与 `aiteam service status` 报的地址一致；不一致时这些事件到不了服务，
   走 repair。会话启动时也会提示这一条，以及沙箱、`allowedHttpHookUrls` 名单拦住投递的情形。
4. 确认运行期脚本目录（`claude.main_chain_dir`）存在且非空，`claude.chain_owner` 说明是谁装的。
5. 如果用户项目里存在 `.claude/settings.local.json` 且其 `hooks` 段含
   `send_event.py`，那是会造成事件双发的残留：先把内容展示给用户，
   征得同意后再删掉该 `hooks` 段。

### repair 模式

1. 说明将要改动 `claude.settings` 那份 settings.json（先备份）。
2. 执行：
   ```bash
   python3 install.py --update
   ```
   该命令清理 OS 的旧条目（按脚本名与投递路径认）后按 `PROCESS_HOOKS` 与 `HTTP_HOOKS` 重建，并保留用户自己的 hook。
   若同一安装的按需旧服务仍在运行且会话空闲，更新器会尝试在原地址换版并核对版本。会话忙时原服务继续运行。
3. 复跑 `python3 scripts/check_hook_surface.py` 核对注册面。重启 Claude Code 以加载更新后的 hook 与 MCP，
   用 `aiteam service status` 核对正在服务的版本。

## 注意

- 改动 settings.json 前必须备份，并保留外来 hook 条目
