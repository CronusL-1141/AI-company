# 安装与维护

[English](installation.md) · [简体中文](installation.zh-CN.md)

怎么安装、检查、更新和卸载 AI Team OS，以及数据放在哪。简短版见 [README](../README.zh-CN.md#安装)。

## 选择安装路径

**桌面候选版**自带 Python 和 Dashboard，可与浏览器、CLI 和 MCP 共用本机服务。发行页同时列出同版验收通过的五份安装包，才能作为正式桌面版使用。请查阅[桌面安装指南](../desktop/install.zh-CN.md)。

使用 Claude Code 的 AI 辅助安装时，告诉 Claude Code：
> "Read https://github.com/CronusL-1141/AI-company/blob/master/INSTALL.md and follow the instructions to install AI Team OS"

Claude Code 可读取安装指南并引导完成它的插件配置。Codex 用户应走下方独立的手动路径；Claude 安装器不是 Codex 安装器。

> **从源码、插件或 Codex 适配器安装时**，请使用系统 Python。
> 如果安装在 venv 中，AI Team OS 将只在该特定项目中可用。
> 如果当前已激活 venv，请先执行 `deactivate`，再进行安装。

## 前置要求

- Python >= 3.11；开发和验证推荐使用 Python 3.12
- 支持 MCP 的 Claude Code 或 Codex；Hook 按宿主分别配置
- Node.js >= 20（Dashboard 前端，可选）
- macOS、Linux 或 Windows。Windows 上的源码安装（方式 B）每个发版提交都由 CI 验收：新装、从上一版更新、回退，并按 Claude Code 的方式经 Git Bash 运行每条已注册的 hook 命令。Codex 适配器（方式 C）要求 POSIX。

> **国内用户提示**：如果访问 GitHub 较慢，建议配置代理或使用 Gitee 镜像（如有）。

## 方式 A：Claude Code 插件安装

> **方式 A 与方式 B 二选一，不要两条都装。** 两者装的是同一个 MCP server，都装会让每个会话加载两份。源码安装器检测到插件已启用时会跳过全局 MCP 注册，除非显式传 `--force-mcp`。

```bash
# 添加 marketplace + 安装
claude plugin marketplace add CronusL-1141/AI-company
claude plugin install ai-team-os

# Restart Claude Code after installation; the first launch configures dependencies

# 随时更新到最新版：先刷新市场
#（只跑 plugin update 会把已装的旧版本报成最新）
claude plugin marketplace update ai-team-os
claude plugin update ai-team-os@ai-team-os
```

> **提示**：Claude Code 首次启动会配置依赖，耗时取决于本地环境。应核验实际加载的 MCP 工具和已安装 Hook，而不是以启动时长判断成功。

## 方式 B：Claude Code 源码安装

> **方式 A 与方式 B 二选一，不要两条都装。** 插件若已启用，`install.py` 会打印一行跳过说明并略过全局 MCP 注册；只有确实要同时跑两份时才用 `--force-mcp`。

```bash
# Step 1: 克隆仓库
git clone https://github.com/CronusL-1141/AI-company.git
cd AI-company

# Step 2: Run the Claude Code installer (MCP + CC hooks + CC templates + API)
python3 install.py

# 重启 Claude Code 以加载 hook 和 MCP 注册
# MCP 会连接共享 API，必要时按需启动
# 在 Claude Code 中运行 /mcp 检查 ai-team-os 工具是否已挂载
```

> **依赖说明**：`greenlet`（SQLAlchemy async 在 Apple Silicon 上必需）已默认内置。`LangGraph` 为可选 extra —— 仅 CLI 图执行路径需要：`pip install 'ai-team-os[langgraph]'`。

## 方式 C：Codex 适配器生命周期

Codex 复用共享 OS 后端，使用独立适配器。按需 runtime 已在 macOS 验证，要求 POSIX：在 Windows 上 `install` 以退出码 1 结束，不写任何文件。源码目录和系统 Python 必须持续可用。

1. 克隆仓库，用系统解释器安装：`python3 install.py --package`。它不改 Claude Code 的任何配置；解释器不让 `pip` 装包（PEP 668）时会自动重试。
2. 选择已有的本机 API 地址，或为新服务选择空闲端口，一次安装 MCP 连接、header helper 与完整 Hook 适配器：

   ```bash
   python3 scripts/codex_adapter.py install --api-url http://127.0.0.1:8000
   python3 scripts/codex_adapter.py status
   ```

   将 `8000` 换成实际端口。安装器写前备份，保留无关配置和 Hook，失败回滚，遵守 `CODEX_HOME`。新的 Codex 连接会复用兼容的 API，必要时按需启动。关闭终端后 API 继续运行。适配器不安装开机服务或定时重启。
3. 重新加载 Codex，在 CLI/TUI 或 Desktop 的 Hook 设置中检查首次授信提示。MCP 连接成功与 Hook 获得授权是两个验收项。没批准之前，OS 的 hook 不运行，Codex 也不报错。
4. 更新仓库和依赖后，执行 `python3 scripts/codex_adapter.py update`。如果它提示运行中的服务还是旧版，先执行 `aiteam service restart`，再更新一次。如果它提示服务由另一份安装启动，先更新那份安装，或者执行它给出的 `aiteam service restart --source-root` 命令，再更新一次。用 `status` 核对。重开 Codex 会话，加载更新后的 hook 和 MCP 配置。Codex 连接助手会保留运行中的服务。若共享 API 仍需加载更新后的代码，见[共享 API 与更新](#共享-api-与更新)。
5. 验证真实 MCP 工具调用，以及已安装 Hook 在 API 和 Dashboard 中的观测记录。复制文件、加载工具表单独都不能证明完整观测链。只改脚本通常保留授信；改变注册声明可能需要重新批准。要退回 1.19.0 或更早的版本，先用新版执行 `python3 scripts/codex_adapter.py uninstall --apply`，再安装旧版。

普通 `install`、`update` 和 `upgrade` 会检查当前选择的 Codex 配置目录、已核实的在用目录和本源码树的安装登记。用 `--dry-run` 预览范围，或用 `--codex-home` 只处理一个独立目录。更新命令会列出还需要安装的新目录。

多套 Codex 配置共用本机 API 时，接口不兼容和旧启动入口的提醒只发给受影响的配置。旧版 hook 无法报告当前目录时，仍可用安装器或主动检查查看问题。切换账号后，各账号分别记录已显示的修复指引。

Orca 自己管理各账号的配置。更新默认 Codex 安装后，在 Orca 为该账号新开 Codex 窗口同步 Hook 注册。MCP 配置变动后重选账号或重启 Orca。目录未知或互相冲突时，点名消息留作未读，发送回执说明原因。仅能确认 daemon 加载了线程时，花名册显示暂不能确认。

运行 `channel_who` 查看本项目的 Codex 窗口。用 `data.codex_windows.total` 看窗口数，`unknown_threads` 看其中有几个还不能确认当前线程。窗口列表会列出能确认的会话名、启动来源和配置目录。共享终端和 VS Code 的识别范围取决于宿主提供的信息，详见[窗口识别与点名](codex-window-roster.md)。

点名后，将发送回执里的 `wake_lookup` 参数传给 `channel_who` 复查。`queued` 表示已入队，`turn_started` 表示对应输入已进回合。超过 10 分钟还没有逐条回执会显示 `overdue`。默认只列在场会话，能确定查询者且有积压时另给本人摘要。加 `include_wakes=true` 查全项目积压，`include_history=true` 查历史身份，`include_unknown_windows=true` 展开未确认窗口。先核对窗口和 Hook 状态，避免重复发送。

已使用 stdio MCP、只需更新 Hook 的用户，执行 `python3 scripts/codex_adapter.py update --hooks-only`。这会逐字节保留 MCP 配置；切换传输方式须另行明确迁移。

Claude Code 使用自己的配置、启动简报、模板与执行控制。Codex 通过配置的 API 地址连接 HTTP MCP。

### 共享 HTTP MCP

[共享 HTTP MCP 连接](../src/aiteam/data/USAGE.http-mcp.md)复用 OS API，由短暂执行的 helper 提供各连接的工作目录。完整 Codex 安装器配置按需启动 API；手工配置的只读 helper 仍要求兼容 API 已经运行。配置变更后须重新加载宿主连接。项目归属保持隔离，Codex 自动会话身份仍为未知；Claude 的 stdio 配置不变。

## 共享 API 与更新

Claude Code、Codex 和桌面版可共用同一份 SQLite 数据库的 API。服务按库记录提供服务的代码及 Python 解释器。已登记的按需服务停止后，下次仍用原安装启动。不同安装的客户端在接口兼容时可以连接同一个服务。包版本不同本身不会触发服务替换。接口不兼容时，错误会指明应更新哪份安装。显式设置 `AITEAM_API_URL` 时只连接指定地址。

- **源码安装**。在原安装使用的检出目录运行 `python3 install.py --update`，也可直接运行 `python3 scripts/update.py`。更新收尾时，只有核实运行中的是同一安装按需启动的旧版服务、且没有会话在工作，才会换版并在原地址核对实际运行版本。会话忙时继续使用原服务，能核实时输出仍在运行的版本。等工作结束，重开 Claude Code 会话可再次尝试符合条件的换版，也可运行 `aiteam service restart`。收尾检查对已停止、已暂停、另行托管或来自其他安装的服务不做启停。旧数据目录的搬迁另有独立检查，见下文。
- **插件安装**。按方式 A 刷新 marketplace 并更新插件。首次重启 Claude Code 会更新 Python 包，再按提示重启以加载更新后的 hook 和 MCP。空闲时，stdio MCP 启动可替换符合条件的同源旧服务。
- **桌面安装**。桌面版首次成为所选数据库的启动来源时，默认登录后保持 API 运行，保留已保存的选择。安装或更新桌面版时，已有的其他安装可以继续作为启动来源。可通过桌面版的切换操作更换来源。参见[桌面安装与更新](../desktop/install.zh-CN.md#使用与排错)。
- **旧启动入口**。如果提示发现早于共享服务机制的安装，按提示命令更新，或在确认不用后移除那份安装。另一份 Python 解释器下的旧安装仍可能按旧规则启动服务。
- **macOS 同步中心**。如果更新器提示已加载的 center LaunchAgent 仍在使用旧命令，在同步中心运行 `python3 scripts/install_center_launchd.py --apply` 显式迁移。常规更新不会改写 LaunchAgent 配置。

源码更新后，即使 API 已换版，也要重启 Claude Code，让新会话加载已安装的 hook 与 MCP 配置。用 `aiteam service status` 核对地址、运行版本、启动来源和接口兼容性。本机 API 持续无应答时，从终端执行 `aiteam service restart`。已暂停的按需服务用 `aiteam service start` 恢复，已停止的托管服务交给原管理器恢复。

## 验证安装

用 `aiteam service status` 查看 API 实际地址。打开该地址的 Dashboard，或请求该地址下的 `/api/health` 并核对 `"status": "ok"`。

在任一宿主中，为当前项目调用 `context_resolve`、读取一条任务 memo，并在 Dashboard 查看同一项目。验证观测改动时，将真实原生工具调用及完成回执与持久活动记录对账，再核对原生成员姓名、父队和状态。运行 API、Dashboard 产物与已安装 Hook 文件分别检查。

## 数据与配置放在哪

AI Team OS 把三类目录分开：

| 内容 | 默认位置 | 覆盖方式 |
|---|---|---|
| OS 数据：数据库、API 端口文件、日志、安装登记（Claude Code 与 Codex 共用） | `~/.aiteam` | `AITEAM_DATA_DIR` |
| Claude Code 配置目录：设置、hook 副本、agents、skills、commands、会话记录 | `~/.claude` | `CLAUDE_CONFIG_DIR` |
| Codex home：配置、hooks、会话 | `~/.codex` | `CODEX_HOME` |

- Claude Code 安装器装进运行它的 shell 所用的配置目录（设了 `CLAUDE_CONFIG_DIR` 就是它）。用 `--config-dir PATH` 指定别的目录；有多套配置目录时，每套各跑一次。macOS 与 Linux 上，hook 命令写成 `${CLAUDE_CONFIG_DIR:-$HOME/.claude}/hooks/ai-team-os/...`，配置目录被整体搬走、再用变量指过去，跑的仍是它自己的副本。
- 一个 API 服务所有配置目录的会话，每个会话的会话记录与登记都到该会话自己的配置目录里读。
- Codex 适配器遵从 `CODEX_HOME`。两个宿主只在数据目录这一处相交。
- 运行期 OS 只查找数据目录，从不创建、也不搬动。找不到时，会话开始会说明查过哪些位置，而不是在空库上启动。

**老用户。** 早期版本的数据在 `~/.claude/data/ai-team-os`，留在原处也照常可用。由你触发的更新（`python3 install.py --update`、`python3 scripts/update.py` 或 `python3 scripts/codex_adapter.py update`）会在安全检查全部通过后把它搬到 `~/.aiteam`：先停 API，确认没有别的进程开着数据库，做 WAL 检查点，再搬目录（同一磁盘原子改名，跨磁盘复制并校验），旧位置留一个链接；重启后的 API 报出的任务数必须与搬之前一致，否则自动搬回。任何一项检查不过就不搬，数据留在原处，并有提示说明原因。加 `--no-migrate-data` 可跳过这一步。插件安装在会话开始时从不搬数据，提示会在你要求时代为迁移（对 Claude 说「迁移 OS 数据」，或运行 `python3 -m aiteam.data_dir_migration --apply`）。`python3 scripts/migrate_data_dir.py` 预演同样的检查，`--apply` 迁移，`--rollback` 搬回。

`aiteam paths`（等价 `python3 -m aiteam.paths`）以 JSON 打印当前 shell 解析到的位置：

```bash
aiteam paths            # 数据目录及其模式、Claude 配置目录、主链归属、安装登记、Codex home
aiteam paths --api      # 同时询问正在运行的 API 用的是哪个数据目录
aiteam paths --locate   # 同时去别处找遗留的数据库，例如被搬走的配置目录里
```

## 移除一个宿主的集成

```bash
# Claude Code plugin:
claude plugin uninstall ai-team-os

# 插件卸载会留下全局 hook 主链；先预览这些残留：
python3 "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/hooks/ai-team-os/uninstall_main_chain.py"
# 核对将删除的条目/文件后，使用预览给出的 token 与你的确认原话：
python3 "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/hooks/ai-team-os/uninstall_main_chain.py" --apply "<token>" --user-quote "<你的确认原话>"
# 若只是停用插件，也可重新启用；脚本拒绝清理源码安装拥有的主链。

# Preview the Claude Code source uninstaller before deciding what to remove:
python scripts/uninstall.py --dry-run
python scripts/uninstall.py   # 保留数据目录（aiteam paths 可查）；加 --purge-data 才删除，删前会列出并要求确认
```

移除 Codex 这一端时，先预览再执行：

```bash
python3 scripts/codex_adapter.py uninstall
python3 scripts/codex_adapter.py uninstall --apply
```

这只删除受管 Codex 适配器文件和注册，并恢复仍匹配安装值的 MCP 字段；保留用户修改和无关集成。共享 API、数据库、会话历史、凭据及 Claude 安装保持不变。

删除共享 OS 数据或给源码卸载器加 --purge-data 前，先检查计划、备份记录，并确认其他宿主已不再使用后端。移除一端集成，不等于获准删除共享数据库。

## 为什么文件已更新，Dashboard 仍可能显示旧行为？

文件更新后，旧 API 进程可能仍在服务。用 `aiteam service status` 核对运行版本，重启宿主加载已安装的 hook 与 MCP，再到 Dashboard 核对一条真实事件。详见[共享 API 与更新](#共享-api-与更新)。

## 终端启动时会提醒 OS 有新版吗？

安装更新后的 API 和 SessionStart Hook 后，Codex 与 Claude Code 可在发现公开正式新版时，向用户显示简短更新命令，并向 AI 提供独立的发布详情。Dashboard 手选语言保存在 API 侧且优先；选择跟随时，Claude Code 读取自身语言设置，Codex 使用系统语言，其他语言回落英文。同一会话在恢复或 compact 后不重复提醒。版本检查缓存六小时，网络失败不阻断启动。提醒不执行 Git、安装依赖或重启服务；命令按安装方式区分，发布链接与完整步骤进入 AI 上下文。旧安装须先更新到具备此功能的 Hook，单独重载 MCP 不会安装这些文件。Claude Code CLI 可见性已有独立实测；Codex CLI 与桌面显示仍须原生界面验收。
