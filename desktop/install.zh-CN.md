# 安装 AI Team OS 桌面版

[English](install.md) · [发行下载](https://github.com/CronusL-1141/AI-company/releases)

请先看发行说明中实际通过验收的系统。桌面正式版应同时列出五份安装包、`desktop-candidate.json` 和 `SHA256SUMS`。验证期间产物均为候选包。未提供桌面安装包的版本可继续按[原安装路径](../docs/installation.zh-CN.md#选择安装路径)使用。

## 选安装包

下表文件名中的 `X.Y.Z` 代表这次下载的版本号。应用自带 CPython 3.12、依赖和 Dashboard。需要接入 Claude Code 或 Codex 时，请另行安装相应宿主。

| 系统 | 文件名结尾 | 安装方式 |
|---|---|---|
| Apple 芯片 Mac | `macos-arm64.dmg` | 打开磁盘映像，将 AI Team OS 拖入“应用程序”，推出映像后打开已安装的副本。 |
| Intel Mac | `macos-x64.dmg` | 选择 Intel 映像，按相同步骤安装。 |
| Windows x64 | `windows-x64-setup.exe` | 运行当前用户安装程序，内含离线 WebView2 安装器。 |
| Debian 或 Ubuntu x86_64 | `linux-deb.deb` | 在下载目录执行 `sudo apt install ./AI-Team-OS-X.Y.Z-linux-deb.deb`。 |
| Fedora x86_64 | `linux-rpm.rpm` | 在下载目录执行 `sudo dnf install ./AI-Team-OS-X.Y.Z-linux-rpm.rpm`。 |

### 系统要求

- 两种芯片的 **Mac** 安装包都要求 macOS 11.0 或更高版本。Dashboard 使用系统 WebKit，需要 [Safari 16.4 支持的功能](https://tailwindcss.com/docs/compatibility)。首次打开前请安装可用的 macOS 和 Safari 更新。Big Sur 初版自带的 WebKit 版本过低，Apple 为该系统提供了 [Safari 16.4 更新](https://support.apple.com/zh-cn/102843)。
- **Windows** 需要 x64 桌面系统和 Microsoft Edge WebView2 运行时。缺少运行时时，安装程序会调用随包提供的 Evergreen 离线安装器。请确认系统支持当前运行时，且设备策略允许安装。
- **Linux** 需要 x86_64 图形桌面、glibc 2.34 或更高版本、GTK 3 和 WebKitGTK 4.1。请用 `apt` 或 `dnf` 安装依赖，包括显示查询工具。若发行版无法满足依赖，可以继续使用浏览器版。

将文件的 SHA-256 和发行页同名文件的记录逐字核对。macOS 使用 `shasum -a 256 <文件>`，Windows PowerShell 使用 `Get-FileHash -Algorithm SHA256 <文件>`，Linux 使用 `sha256sum <文件>`。文件内容和发布者身份需要分别核实。

首版不做正式发行签名。macOS 可能提示无法验证开发者。确认下载来源和文件后，在系统策略允许时按 [Apple 的首次打开说明](https://support.apple.com/zh-cn/102445)处理。[Windows SmartScreen](https://learn.microsoft.com/zh-cn/windows/apps/package-and-deploy/smartscreen-reputation) 可能显示警告，受管设备也可能直接拒绝安装。Linux 的 WebKitGTK 和显示查询工具由系统包管理器提供。若设备策略不允许安装，请保留已有的浏览器或源码入口，联系设备管理员。保持系统保护开启。

## 第一次打开

1. 打开 AI Team OS，应用会自动安装并进入任务看板。第一次打开可能需要一两分钟。只有桌面版负责启动所选数据库的服务时，才默认开启设置里的「登录时启动」。登录时只启动本机服务，窗口保持关闭。已有设置会保留。想按需启动，可关闭这个开关，或在首次运行 `aiteam-app desktop setup` 时加 `--no-resident`。系统不支持登录启动时，仍可按需运行。
2. 检测到两份库时，窗口会显示两份库的路径、大小和最近修改时间。选择本次要打开的一份，两份库都保留在原处。用终端安装时，先运行 `aiteam-app desktop setup --dry-run` 核对候选，再加 `--data-dir` 和所选目录的绝对路径安装。原任务所在的磁盘未挂载时，先接回磁盘。窗口、浏览器、命令行和 MCP 可以共用同一个服务和数据库。关窗口不会停止服务。
3. 设置页会列出包版命令。若 PATH 中没有 `aiteam-app`，或 `aiteam` 仍来自源码，请使用显示的包版绝对路径。安装器会保留已有同名命令。
4. 分别选择宿主和配置目录，预览后接入。Claude Code 插件仍启用时可能出现归属冲突，先确定该目录由哪种安装方式管理。原有 Codex stdio 连接会保留。Windows 无法核实 HTTP helper 时保留原配置，可先仅接入 Hook。请重新打开对应宿主或新建会话，按宿主提示完成授信。

所选数据库已有启动来源时，桌面版会连接该来源的服务。已停止的按需服务仍用登记的安装启动。已暂停的服务等你主动恢复，托管服务交给原管理器。发现有已启用的新版宿主能启动这份库的服务，但尚未登记来源时，桌面版只连接已有服务。可先打开一次该宿主完成登记，也可主动切换到桌面版。若提示有旧启动入口，请按提示更新对应安装再切换。

```sh
aiteam-app desktop status
aiteam-app desktop doctor --json
aiteam-app service resident status --json
aiteam-app adapter status --json
```

## 使用与排错

| 情况 | 操作 |
|---|---|
| 提示跳过接入目录 | 临时离线时先接回原磁盘。目录永久消失时才能考虑“忘记这个接入”，它只移除桌面登记和恢复记录。原源码或 Python 消失时，可先恢复原安装，也可明确选择“断开但不恢复源码注册”。卸载前先检查[待处理的配置目录](maintenance.md#处理被跳过的目录)。 |
| 移动 Claude Code 配置目录 | macOS 和 Linux 上先让 `CLAUDE_CONFIG_DIR` 指向新位置，再重开 Claude Code。使用早期候选版的绝对路径注册时，请在移动前先升级、运行 `aiteam-app desktop repair` 并重开宿主。 |
| 桌面 API 已暂停 | 运行 `aiteam-app service start` 或选择“启动服务”。用户主动停止后，登录保活暂停到下一次主动启动。 |
| 修改登录保活 | 桌面版是启动来源时，在设置里切换，或运行 `aiteam-app service resident on`、`off`。重新连接后刷新，分别核对系统登记、进程和运行构建。 |
| 改由桌面版提供服务 | 用 `aiteam-app desktop switch --to package --dry-run` 预览，再按[切换说明](maintenance.md#切换更新和恢复)操作。 |
| 原端口被占用 | 用 `desktop status` 核对地址和数据库。处理原端口的占用后再试，已接入的宿主保留原地址。 |
| 拉起可见会话 | 在任务墙或 `aiteam-app launch` 中显式发起。Windows 和 Linux 由系统终端开窗。没有合适的图形终端时，复制界面给出的整行命令到自己的终端，标明 PowerShell 时使用 PowerShell。结果不确定时先检查是否已经开窗。 |
| 有新版本 | 设置页可检查公开发行版。由用户自行下载并安装新版，打开一次新副本。运行 `aiteam-app desktop update --dry-run` 核对计划，准备好后执行 `aiteam-app desktop update`。桌面服务忙时等任务结束后运行 `aiteam-app desktop update --finish`。原先由其他安装提供的服务可以继续使用，按需重连宿主。 |
| 更新中断 | 运行 `aiteam-app desktop repair`。核对安装构建和运行构建。原库结构仍兼容时可用 `aiteam-app desktop rollback` 回退。 |
| 移除桌面版 | 在设置中断开单个配置根，或用 `aiteam-app desktop uninstall --dry-run` 预览完整卸载。Windows 卸载器会先处理当前用户的接入。macOS 和 Linux 请在删除应用前执行 `aiteam-app desktop uninstall`。文件占用时，关闭相关程序，再从独立安装介质执行同一卸载命令。 |

直接移走应用可能留下用户级命令和接入，可用保留的包版命令或重新打开同版安装介质继续处理。卸载会保留任务、源码、系统 Python、用户改过的文件和独立的终端会话。更多命令见[桌面管理](maintenance.md)。
