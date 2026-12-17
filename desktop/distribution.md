# 桌面窗口和安装包

这份说明面向验证候选程序的维护者。原生安装、首次授信、真实宿主、登录后的保活和正式发版各有独立的验收记录。只运行以下命令不能确认所有平台可交付。

## 安装与打开

首次从应用图标打开时，确认窗口显示「正在准备 AI Team OS…第一次打开可能需要一两分钟。」，随后自动进入任务看板。程序把随附的解释器、依赖、命令、页面和接入文件复制到用户程序目录，准备完成后才发布当前版本。检测到两份可用库时，先选择要使用的一份，两个数据库都留在原处。已登记的磁盘离线时先接回原磁盘，普通启动不会重建空库。

桌面版首次成为所选数据库的启动来源时，确认设置中的「登录时启动」默认开启。关闭后重新打开应用，确认开关仍然关闭。已有其他启动来源时，确认桌面版沿用原来源。

任务墙由本机 API 提供，窗口和浏览器使用同一地址。重新打开应用会聚焦已有窗口。关闭后再开，恢复上次有效页面。菜单「在浏览器打开」打开当前页。关窗口会保留共享服务。启动失败时可查看原因并重试。

| 要做的事 | 命令 |
|---|---|
| 打开或聚焦窗口 | `aiteam desktop open` |
| 用系统浏览器打开任务墙 | `aiteam desktop browser` |
| 核对安装的构建、实际服务、端口和宿主配置 | `aiteam desktop status` |
| 只读检查安装和服务，需要处理时退出码为 1 | `aiteam desktop doctor --json` |
| 从当前项目目录使用标准输入输出运行 MCP | `aiteam mcp` |
| 查看、启动、暂停或重启服务 | [本机服务说明](runtime.md) |

命令不会覆盖已有的同名脚本或修改 shell 启动文件。若终端中的 `aiteam` 指向源码版，请在状态报告中找到包版 `aiteam-app` 的绝对路径。两个入口保留工作目录、参数和标准流。[原命令的查找与写入规则](cli.md)列出了按名称查找、历史任务 ID 和图执行的兼容处理。

诊断把宿主配置、曾经观测到的会话和服务当前进程分别列出。一份有效的配置或一次历史观测都不能证明当前会话已加载新版。首次接入和重新连接须在对应的宿主内核实。

## 从同一份页面组装候选程序

构建机使用系统 Python 3.12、项目的开发依赖、Git、Node 和目标平台的 Rust 工具链。桌面用户无需安装这些开发工具。从仓库根目录执行。下列示例使用 POSIX shell，Windows 在 PowerShell 中用等价的环境和路径参数。

1. 在发布检出中构建一次生产页面。将完整的 `dashboard/dist` 作为同一批四种原生环境的输入。它和随附的 `plugin/dashboard-dist` 必须来自这一版源码，包括字体、图标、样式、许可和按需加载的脚本。

```sh
testlock run -- npm --prefix dashboard ci
testlock run -- npm --prefix dashboard run build
PYTHONPATH=src testlock run -- python3 scripts/check_dashboard_dist.py
PYTHONPATH=src testlock run -- python3 scripts/check_desktop_sources.py
PYTHONPATH=src testlock run -- python3 scripts/check_desktop_baseline.py
```

2. 在原生构建机准备锁定的解释器、依赖和打包工具。下面的目录仅存放此次构建的文件。其余目标见后表。

```sh
stage="$(mktemp -d)"
target=aarch64-apple-darwin
build_id="$(git rev-parse --short=16 HEAD)"
PYTHONPATH=src testlock run -- python3 -m desktop.bundle prepare --target "$target" --assets-dir "$stage/assets"
mkdir "$stage/tools"
cp desktop/packaging/package.json desktop/packaging/package-lock.json "$stage/tools/"
testlock run -- npm --prefix "$stage/tools" ci --include=dev --ignore-scripts
```

3. 从本次检出构建第一方 wheel，并用已核对的本地材料生成可搬移的目录。运行时不联网装依赖。应用和两套适配器使用相同的第一方模块。打包时核对当前和上一版本的构建记录、原生架构和资源清单，打包工具只操作暂存副本。

```sh
PYTHONPATH=src testlock run -- python3 -m desktop.build --target "$target" --build-id "$build_id" \
  --assets "$stage/assets" --dashboard dashboard/dist --output "$stage/payload"
PYTHONPATH=src testlock run -- python3 -m desktop.packaging --target "$target" \
  --payload "$stage/payload" --shell desktop/shell --output "$stage/installers" \
  --tauri-cli "$stage/tools/node_modules/@tauri-apps/cli/tauri.js" --signing none
```

| 目标 | 构建输出 | 仍需实际验证 |
|---|---|---|
| `aarch64-apple-darwin` | Apple 芯片版 DMG | 临时执行签名、移动应用后的首次启动、系统 WebView |
| `x86_64-apple-darwin` | Intel 版 DMG | Intel 硬件上构建和安装，不接受转译模式 |
| `x86_64-pc-windows-msvc` | 当前用户 NSIS 安装程序，附离线 WebView2 | 无预装环境、已有 WebView2、中文目录、控制台输入输出和文件占用 |
| `x86_64-unknown-linux-gnu` | DEB 和 RPM | Debian 系和 Fedora 系分别安装，检查 WebKitGTK、glibc、X11 和 Wayland |

[解释器与依赖](bundle/README.md)、[固定命令](launcher/README.md)和[桌面窗口](shell/README.md)分别说明构建输入与子系统测试。当前构建没有发行身份。macOS 的临时执行签名不等于开发者签名或公证。

## 验成品

完整矩阵、发行清单与真实系统验收见[发布前核验](release/README.md)。双候选切换用两个不同的构建号，首个正式桌面版的历史升级用已发布源码和插件作为起点。

在独立、无既有账号配置的环境中验收。macOS 可将 `AITEAM_TEST_DESKTOP_PAYLOAD` 直接设为生成的 DMG 文件，测试会检查映像、只读挂载、校验应用签名及版本，从里面的程序启动，最后卸载映像。其他系统指向从安装包取出的 `payload` 目录。

下面的测试使用临时用户目录、自选回环端口和真实 SQLite。将 `AITEAM_TEST_DESKTOP_BROWSER` 设为可用于无界面测试的 Chromium 或 Chrome 可执行文件的绝对路径，并准备 Playwright。未设置时只验证 HTTP 写入，不能记为浏览器通过。不要把真实宿主或账号目录当测试夹具。

```sh
AITEAM_TEST_DESKTOP_PAYLOAD="$stage/payload" AITEAM_TEST_DESKTOP_BROWSER="$browser" \
  PYTHONPATH=src testlock run -- python3 -m pytest tests/integration/test_packaged_desktop.py -q
```

至少核对同一任务从页面创建、命令行读取、HTTP MCP 更新、stdio MCP 读回，服务暂停后再从磁盘读回。还应在原生窗口逐端验证显示、菜单、聚焦、宿主接入和回退，逐项记录操作系统、架构、构建号、需重启或授信的步骤和缺口。
