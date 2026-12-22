# 管理桌面程序和宿主接入

只有用户发起安装、接入、更新、切换、修复或卸载时，程序才改变对应的安装状态。打开比已装版本新的安装包就是发起更新。查看状态不会创建第二份库，也不替用户完成宿主授信。按原数据路径使用程序，不要把挂载映像里的目录用作长期用户目录。

## 首次安装

首次打开 AI Team OS 会自动安装并进入任务看板，可能需要一两分钟。检测到两份可用库时，窗口会列出路径、大小和最近修改时间。选定一份后继续安装，两份库都保留在原处。再次打开会沿用已登记的数据库。上次的磁盘未挂载时先接回磁盘。数据迁移只用已有的显式迁移流程。

`aiteam-app` 表示桌面版固定入口。设置页列出它的绝对路径和在终端中首先找到的 `aiteam`。已有的 `aiteam` 可能还来自源码。程序不会改写别人的同名命令或 shell 启动文件。

从安装介质准备用户程序时，也可运行其中的 `aiteam-app desktop setup --application <窗口程序绝对路径>`。首次安装时可加 `--no-resident` 选择按需启动。在包内可确定窗口程序位置时可省略 `--application`。检测到两份库时，先运行 `desktop setup --dry-run` 核对候选目录。正式安装时加 `--data-dir <数据目录绝对路径>` 选择其中一份。

安装后从用户目录运行以下命令。

```sh
aiteam-app desktop status
aiteam-app desktop doctor --json
aiteam-app service resident status --json
aiteam-app adapter status --json
```

桌面版首次成为所选数据库的启动来源时，默认开启设置中的「登录时启动」，已有选择会保留。登录时只启动 API，窗口保持关闭。若源码版已在管理服务，桌面版沿用原来源。关闭开关可改为按需启动。切换期间连接可能短暂中断，如有异常请按设置页提示核实。系统没有可用的用户服务管理器时，仍可按需启动。其他来源、暂停和恢复的处理见[本机服务](runtime.md)。

## 在已有终端打开会话

在已登记项目里从命令行、Dashboard 或 MCP 显式发起一次拉起。macOS 可用 Orca 或系统终端。Windows 优先使用 Windows Terminal，其次使用新控制台。Linux 先检查系统默认终端，再查找 GNOME Terminal、Konsole、Xfce Terminal、Ptyxis 和 xterm。请事先安装相应宿主 CLI。Windows 需要可直接执行的宿主程序。

Linux 安装包声明了只读显示查询依赖。Debian 使用 [x11-utils](https://packages.debian.org/bookworm/amd64/x11-utils/filelist) 和 [wayland-utils](https://packages.debian.org/bookworm/amd64/wayland-utils/filelist)。Fedora 使用 [xdpyinfo](https://packages.fedoraproject.org/pkgs/xdpyinfo/xdpyinfo/) 和 [wayland-utils](https://packages.fedoraproject.org/pkgs/wayland-utils/wayland-utils/)。系统需要有能用的用户级 systemd 管理器和至少一种可连接的显示。

如果界面提示没有合适的图形终端，请把返回的**整行命令**复制到自己的终端，Windows 使用 PowerShell。命令只包含入口和完整拉起号，不包含第一句话。只可执行一次。若状态为“不确定”，请先查看现有窗口和花名册，避免重复拉起。宿主要求信任工作区时，需要在该窗口中自行确认。

## 按配置目录接入

在设置中分别选择 Claude Code 或 Codex 的配置目录，预览后接入。也可在终端指定一个根。

接入 Claude Code 会在选中的目录补齐斜杠命令、技能、agent 模板和 `loop.md`。预览显示变更数量，另外列出保留的文件。重开 Claude Code 后可用 `/os-status` 和 `/os-help`。若命令行找不到 `aiteam`，请用开场提示中带引号的完整路径替换命令里的 `aiteam`。运行 `aiteam hook-versions` 可只读查看当前配置的 Hook 版本。

更新和回退会同步目标版本的文件。若缺文件，在设置中选择「修复」即可补齐。断开或卸载会撤回桌面版实际写入的文件，恢复接入前替换的原件。你改过的文件和链接会保留。主动切回源码时，使用所选源码目录当前提供的版本。

```sh
aiteam-app adapter connect --host cc --root "$cc_root" --dry-run
aiteam-app adapter connect --host cc --root "$cc_root"
aiteam-app adapter connect --host codex --root "$codex_root"
aiteam-app adapter status --host codex --root "$codex_root"
aiteam-app adapter disconnect --host codex --root "$codex_root"
```

- Claude Code 使用固定命令和 stdio。遇到同名插件仍提供主链或 MCP 时先处理冲突。不会自动卸载插件。macOS 和 Linux 上，Hook 通过宿主的 `CLAUDE_CONFIG_DIR` 找到当前配置目录。移动整个目录后请指向新位置并重开宿主。从使用绝对路径的早期桌面候选升级时，先在原目录可用的情况下运行 `aiteam-app desktop repair` 并重开宿主，再移动目录。
- Codex 原来使用 stdio 时保留传输。仅需 Hook 可加 `--hooks-only`。HTTP helper 在连接目录运行，配置中的端口保持固定。Windows 原生带参 helper 没有通过兼容性验证时会保留原配置，此时只可先接入 Hook。
- 配置写入后，重新载入对应宿主并按宿主提示核对授信。一个正在运行的旧会话可能仍使用旧入口。检查实际工具调用和 Hook 记录才能确认已生效。
- 断开仅处理所选根。其他注册、账号选项和用户新增的内容保留。受管字段出现第三种值时，先核对提示的差异。

### 处理被跳过的目录

更新、修复和卸载会列出跳过的接入。检查预览中的路径或 JSON 的 `skipped` 列表。目录暂时离线时先接回原磁盘。已移动目录的 Hook 可能仍能工作，桌面登记仍对应原来的物理位置。

**目录已删除或被替换。** 只有确认原接入不再需要时，才选择“忘记这个接入”。这只删除本机桌面登记和该根的恢复记录。若原目录以后还要用，请先恢复它并正常断开，保留自动撤销的机会。

**目录仍在，原源码或解释器已删除。** 先尝试普通断开。可以找回原安装再重试，或在设置中选择“断开但不恢复源码注册”。后者仅撤销有回执且可核实的注册。遇到手工修改或移除会移动第三方授权槽位时，操作会停止并指出冲突。完整卸载前先处理这类注册，避免留下指向已移除程序的命令。

命令行示例中，`profile` 是提示里的完整配置目录，宿主按情况选 `cc` 或 `codex`。两个命令分别用于上面的两种情况。预览确认后，只对所需命令去掉 `--dry-run`。

```sh
aiteam-app adapter forget --host cc --root "$profile" --dry-run
aiteam-app adapter disconnect --host codex --root "$profile" --no-restore-source --dry-run
```

## 切换、更新和恢复

```sh
aiteam-app desktop switch --to package --dry-run
aiteam-app desktop switch --to package
aiteam-app desktop switch --to source --root "$checkout" --python "$system_python"
aiteam-app desktop update --payload "$new_payload" --dry-run
aiteam-app desktop update --payload "$new_payload"
aiteam-app desktop update --finish
aiteam-app desktop rollback
aiteam-app desktop repair
```

切换会更改这份数据库登记的启动来源。发现旧启动入口时，先按提示更新对应安装。初次切换到桌面版时，若从未保存过登录保活选择，则默认开启。切回源码前，使用已经安装、能从指定检出目录导入本项目且支持共享服务的系统 Python。切回完成后会撤销桌面版的登录项。切换会处理已经接入的配置根，未选中的账号目录保持原样。

下载新的安装包并打开应用，版本号比已装的高就会更新，窗口会说明结果。你暂停了服务时先不更新，恢复后再换。比已装的旧时照常打开，不改变已装的程序。也可用命令更新，把 `new_payload` 指向可信平台安装包内的完整 `payload` 目录。省略参数时使用最近一次从应用打开的安装介质，它比已装的旧时不更新。确实要装旧版，用 `--payload` 指明。新版会把数据库升级到已装版本打不开的结构时，打开应用只提示，要用命令更新，之后不能退回旧版。

更新按这个顺序进行：

1. 复制新版，由它自己检查能否启动、认不认识这份数据库。没通过就丢弃，服务一直在运行。
2. 桌面版提供的服务有任务在运行时先停在这里。任务结束后再打开一次窗口，或运行 `update --finish`。
3. 停下旧服务，换上新版并启动。新版起不来、300 秒内没有就绪，或者启动了却读不到任务数据、没有页面，都自动换回旧版。换回的这一版再打开应用时不会自动安装，运行 `desktop update` 可以再试。更新前服务没在运行，用命令更新时不会启动它，也就不检查新版能否启动。
4. 清理旧版本，只留当前版和上一版。还有会话在用的旧版本留到下次更新再清理。

更新保留数据库、端口和既有的暂停与保活选择。由其他安装提供服务时，更新桌面程序后仍由原安装提供服务。更新期间的工具调用会提示稍后重试，写入类的调用先查一下有没有记下再决定。

更新途中被强行结束或断电后，打开窗口、新开 Claude Code 会话、Codex 重新连接或运行 `aiteam service start`，都会先把它做完或换回旧版。`desktop repair` 做同样的事。准备阶段可撤回，已经开始切换的操作按回执完成。自己设的暂停不受影响。中断的卸载需要重新运行卸载命令。Windows 上被占用的命令在原进程退出后再修复。

`desktop rollback` 回到上一版，不覆盖数据库。旧版能读数据库的结构代号，且时钟标记与更新前一致时才能退回。新版加过的列和表会留下，不影响旧版。`install.py --rollback` 仍只负责原有 Hook 回退。

## 卸载

`aiteam-app desktop uninstall --dry-run` 预览涉及的接入，再用 `aiteam-app desktop uninstall` 执行。程序先撤销受管接入并停止由桌面接管的服务，保留用户数据、源码、系统 Python 和已打开的终端。正在执行的命令也可能持有程序文件。关闭相关程序，再从独立的安装介质执行同一条卸载命令完成文件清理。

直接删除桌面应用后，用户级程序和接入可能仍在。用上述固定入口继续处理。缺少所有权回执、被用户修改或无法判断占用的程序文件会保留。
