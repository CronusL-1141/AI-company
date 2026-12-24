# 复验桌面发行候选

本页说明如何核对安装包、生成程序更新包，以及按演练结果更新产品站点。正式发版、推送和标签仍按仓库原有发版流程办理。开发者本机的构建、没有真实登录的 CI 和使用者在原生系统上的复验，分别记证据。

## 构建入口

完整 CI 通过 [ci-full.yml](../../.github/workflows/ci-full.yml) 调用 [desktop.yml](../../.github/workflows/desktop.yml)。私仓普通分支推送沿用原来的轻量检查。也可以在默认分支手动选择 Desktop candidates 构建。工作流只产出候选文件，不发布 Release。

手动运行时，`target` 默认为 `all`。复查 Windows 可选 `x86_64-pc-windows-msvc`，只构建共用 Dashboard、Windows 安装包并运行对应的装后和装卸检查。单选 Linux 会检查 DEB 和 RPM，单选 Mac 只检查所选架构的 DMG。只有全平台运行会汇总 `desktop-candidate`。完整 CI 始终运行全部平台。

1. 对同一提交只构建一次 Dashboard，和 `plugin/dashboard-dist` 比对。原生构建机下载这份完整目录，按相对路径及内容摘要复核，不能各自重建。
2. 在原生系统取得已锁定哈希的 CPython 和 wheel。用同一提交和两种不同构建号组装待交付程序及换版演练用的程序。默认 `signing=none`。签名模式见下文。
3. 从每份最终安装包取出程序。DMG 先校验映像，确认实际只读挂载后再读应用。核对平台二进制、架构、Python 版本、动态库或内置模块、第一方包版本、程序标识、图标许可、两套宿主接入材料和页面资源。以真包在临时用户目录内首次安装，用包内解释器比对源码与安装版的全部公开命令、选项和入口，实跑版本和帮助。核对任务往返、重启、保活、换版、回滚、卸载、重装及旧版迁移。测试报告中缺少某项必需用例或被跳过，都不能交付该平台的结果。
4. 在额外的全新 Windows 构建机上跑当前用户安装和同步卸载。在 Debian、Fedora 两个干净容器中用发行版包管理器安装和卸载，检查动态库、系统显示工具及包内命令。此处不启动用户登录项或真实宿主。Windows Server 构建机不能代表 Windows 11 桌面，容器也不能代替真实图形会话。
5. 从核验后的安装包提取程序，在首次运行之前打成每个目标一份的 `tar.xz`。核对 Linux 两种安装包中的文件名和内容摘要完全相同。全部通过后，把五个安装包、四个更新包、`desktop-candidate.json` 和 `SHA256SUMS` 合并成 `desktop-candidate`。每次传递前后重算文件 SHA-256，混入其他源码提交、签名模式、Dashboard 或同版本不同构建都会失败。候选清单给出安装包字节数和解包后普通文件逻辑字节数，后者不计文件系统块分配或已安装共享依赖。实际占用还需在验收机记录。

| 目标 | 默认构建机 | 成品和额外工具 |
|---|---|---|
| `aarch64-apple-darwin` | macos-15 | Apple 芯片 DMG，系统映像工具、签名校验和隐藏 WKWebView |
| `x86_64-apple-darwin` | macos-15-intel | Intel DMG，原生 Intel 执行 |
| `x86_64-pc-windows-msvc` | windows-2025 | 当前用户 NSIS，7-Zip、PowerShell，核对离线 WebView2 |
| `x86_64-unknown-linux-gnu` | ubuntu-22.04 | DEB 和 RPM，dpkg-deb、rpm、bsdtar，核对 WebKitGTK 4.1 和显示查询依赖 |

构建机规格见 [GitHub 托管运行器](https://docs.github.com/en/actions/reference/runners/github-hosted-runners)和 [Tauri 系统依赖](https://v2.tauri.app/start/prerequisites/)。构建机版本不定义用户最低系统版本。Windows 卸载回调按已锁定的 [Tauri NSIS 模板](https://github.com/tauri-apps/tauri/blob/tauri-cli-v2.13.0/crates/tauri-bundler/src/bundle/windows/nsis/installer.nsi) 接入，只改本次编译目录中新生成的维护页。更新工具链时重新核对模板顺序、交互升级、静默重装和用户主动卸载。同步卸载使用 `_?=` 等待真正的卸载进程，不能只看外层进程退出。

## 从本机已生成的安装包复查

在[完成载荷和打包](../distribution.md)的同一份干净源码检出中使用系统 Python 3.12，保留原始 Dashboard。下例中的 `installer` 是安装包绝对路径，`build_id`、`version` 和 `target` 取自这一批构建。输出目录必须新建在仓库和用户数据目录之外。

```sh
stage="$(mktemp -d)"
PYTHONPATH=src testlock run -- python3 -m desktop.installer_check \
  --installer "$installer" --target "$target" --version "$version" --build-id "$build_id" \
  --dashboard dashboard/dist --output "$stage/checked"
```

输出为一行 JSON。取其中的 `payload`，指定同平台不同构建号的第二份程序 `rehearsal`，再指定无界面 Chromium 可执行文件 `browser` 和介质格式 `kind`。需要预装 Playwright。不要把真实账号、生产库或常用服务端口交给测试。

```sh
AITEAM_TEST_DESKTOP_PAYLOAD="$payload" AITEAM_TEST_DESKTOP_FORMAT="$kind" \
AITEAM_TEST_DESKTOP_UPDATE="$rehearsal" AITEAM_TEST_DESKTOP_BROWSER="$browser" \
AITEAM_TEST_DESKTOP_LEGACY_TAG="$old_tag" AITEAM_TEST_INSTALLED_WEBKIT=1 \
PYTHONPATH=src testlock run -- python3 -m pytest \
  tests/integration/test_packaged_desktop.py tests/integration/test_desktop_released_install.py \
  -v -rs --junitxml "$stage/installed.xml"
```

- 第一个正式桌面版没有上一个正式桌面包。历史迁移必须从真实发布的源码和插件开始。默认用上一个正式版本的标签，从 `scripts/released_generations.json` 的 `released_version` 推出，随发版后登记前移。工作流变量 `AITEAM_TEST_DESKTOP_LEGACY_TAG` 只用于临时换成另一个已在检出中的旧标签，平时不设。旧代码在临时目录中执行安装函数，宿主启用记录和 Python editable 元数据由夹具提供。双候选切换只说明换版机制。下一次桌面发版起，还需拿上一版真实桌面安装包复验。
- 浏览器端用两个独立页面实际点击建任务、改名和完成，逐条检查通知和已完成列表。macOS 加一个隐藏的系统 WebView，只看同一服务渲染出的页面。另有 CLI、HTTP MCP、stdio MCP 和跨请求 SQLite 复核。登录管理器用替身，前台 API 使用包内实际程序。Windows 的系统任务进程树和旧版 POSIX Codex 安装器不能用这里的 POSIX 用例代验。
- 真实系统和可见窗口由使用者在专用账号、隔离数据和项目中核对。验证上次使用的页面、浏览器菜单、关窗、用户登录后服务状态、断线重连、两个宿主分别发现工具、读写和 Hook 报到。记录是否需要重启或再次授信。按[系统终端清单](../../docs/session-launch-design.md#6-验收)检查会话在关闭主窗口和重启 API 后是否仍在。Windows 另验已有及缺失 WebView2、终端别名关闭和被占用的文件。Linux 两种包各查 X11、Wayland 和无图形退路。

## GitHub 正式版签名和交付

首版默认不做发行签名。macOS 的临时执行签名只用于本机运行。普通 PR 不使用签名机器或签名资料。后续需在受控的专用运行器上准备已解锁的身份，在三个发布环境里按[签名配置说明](../packaging/USAGE.md)设置对应的 `AITEAM_SIGN_*` 参数。运行器标签、环境名和锁定的工具版本见 `desktop.yml`。签名作业仅限源仓库默认分支的手动运行，选择 `release`。身份不全、签名、公证或验证失败会阻断该构建。Linux 签名模式还会保留单独的仓库元数据产物。首轮正式签名须用真实发行身份复验。

桌面随正式标签发布时，由维护者先核对五份人工验收材料，选择同一提交的成功候选构建。已有 [Release 工作流](../../.github/workflows/release.yml) 只在公开、非派生仓库的正式标签上处理发行条目。`AITEAM_DESKTOP_RELEASE` 是该工作流读取的仓库变量，未选择当前标签时保留原来的源码发行流程。该变量只记录无敏感内容的验收索引。不要填入个人路径、用户资料、宿主令牌或签名密钥。

| 字段 | 所需值 |
|---|---|
| `tag`、`run_id`、`manifest_sha256` | 本次正式标签、原仓库成功构建的数字运行号、已核对的 `desktop-candidate.json` 的 SHA-256 |
| `proofs` | 对象，分别包含 `macos-arm64`、`macos-x64`、`windows-x64`、`linux-deb`、`linux-rpm` 五条记录 |
| 每条的 `system`、`evidence`、`previous`、`restart_and_trust` | 实测系统和架构、可追溯的验收记录编号、真实旧标签、需要重启或授信的步骤 |
| 每条的 `passed` | 通过后逐项记录。所需项目以 [evidence.CHECKS](evidence.py) 为准，包括安装、旧版、双界面、命令行和 MCP、运行构建、两宿主、登录、终端、回滚和卸载 |

程序只能检查记录是否完整、是否选对提交、清单和文件。记录中的亲测结论由验收人负责。缺一平台时保留候选状态，不能把可编译写成已验收。用户按原发版流程推送已批准的标签后，工作流用 [原候选产物](https://cli.github.com/manual/gh_run_download)创建条目，随后从[实际发行页回读](https://cli.github.com/manual/gh_release_download)并逐字节核对。已存在的条目只检查，不覆盖。若清单不同或文件不全，停下来核对原候选和发布记录，勿从源码重建后冒充已测文件。

## 在产品站点发布桌面版

从同一提交的 `Desktop candidates` 选择 `all`。五处版本必须完全一致，支持 `X.Y.Z` 和 `X.Y.Z-beta.N`，其中 N 从 1 开始。安装包的文件名用产品版本。测试版在 DEB 和 RPM 里写成 `X.Y.Z~beta.N`。Python wheel 元数据由构建后端写成原文或 `X.Y.ZbN`，核验按版本号比较，两种写法都收。公开仓仍只接受正式版。正式版的 GitHub 附件保留五个安装包、候选清单和校验文件。四个更新包只从产品站点发布。

### 1. 离线准备

在仓库根目录用装有项目依赖的系统 Python 3.12。将 `desktop-candidate` 解到仓库外的空目录，确认清单的 SHA-256 等于构建输出的 `Desktop manifest SHA-256`。`SHA256SUMS` 直接覆盖五个安装包与候选清单，四个更新包的摘要和解开大小记录在候选清单的 `packages` 中。不要用另一次构建凑齐文件。

示例假定发布工作目录为 `$HOME/desktop-release/1.19.0-beta.2`，其中 `candidate/` 含十一件原始文件，`notes.md` 是本版说明。将 `minimum` 设为仍可使用新版程序的最早安装包版本。若外壳能力有变化，需要提高这个下限。

```sh
work="$HOME/desktop-release/1.19.0-beta.2"
candidate="$work/candidate"
feeds="$work/feeds"
minimum=1.19.0-beta.1
shasum -a 256 "$candidate/desktop-candidate.json"
PYTHONPATH=src python3.12 -m desktop.release.publish prepare "$candidate" \
  --output "$feeds" --minimum-installer "$minimum" --notes-file "$work/notes.md"
```

生成前逐一复核安装包和更新包。更新包顶层是 `CURRENT`、三个入口程序与 `versions/<build_id>/…`。解开后可直接作为新载荷。测试版生成内容相同的 `rehearsal.json`、`beta.json`，正式版另生成 `stable.json`。`feeds` 须为新目录。留好这一份清单，重试时保持原文，重新生成会改变发布时间。

### 2. 上传并演练

先由站点维护方按[下载路径与发布约定](../../docs/desktop-update-design.md#310-下载页与发布)配置专用桶 `ai-team-os-desktop` 和域名 `os.aiteamos.org`。核实站点可凭有效邀请码下载尚未列出的安装包。核实单次上传、完成分段时都能拒绝覆盖同名对象，以及更新清单时能拒绝旧 ETag。条件写入不可用时停止发布。

只在发布机提供这一个桶的读、列举、写入、分段、取消分段和删除权限。设置 `R2_ACCOUNT_ID`、`R2_ACCESS_KEY_ID`、`R2_SECRET_ACCESS_KEY` 三个环境变量，或使用由当前用户持有、权限为 0600 的普通文件 `~/.config/cloudflare/ai-team-os-r2.env`。文件一行一个 `KEY=VALUE`，不加引号、`export` 或注释。环境变量与文件不能拼用。Windows 上使用环境变量。另通过安全的环境变量注入方式提供 `AITEAM_DESKTOP_INVITE`。避免把凭据和邀请码写入命令行、日志、源码或构建环境。`prepare` 不读取这些值。

每次只运行一个发布操作。下列命令会写入站点。

```sh
PYTHONPATH=src python3.12 -m desktop.release.publish rehearse "$candidate" \
  --manifest "$feeds/rehearsal.json"
```

先上传版本化文件。超过 16 MiB 的文件走 S3 分段上传。已有的文件按原样回读，绝不覆盖。更新包从 `/update/<文件名>` 取，安装包从 `/i/<码>/<文件名>` 取。九个文件的字节数和 SHA-256 全部符合后，将原文存入私有的 `manifests/<版本>.json`，再更新 `update/rehearsal.json`。清单从站点回读时须逐字节相同并带 `Cache-Control: no-store`。此时试用下载页仍列原版，持码且知道文件名的人已经可以直接下载。

新版只需高于它所归通道现在的版本。正式版和 `stable.json` 比，测试版和 `beta.json` 比。`rehearsal.json` 停在哪一版不影响演练。改演练另一版时，被换下的那一版如果没发布过，随即从桶里删除，以后要发就用原候选和原清单重跑 `rehearse`。演练正式版的补丁时，验收机要装着它要替换的那个正式版，装了更高测试版的机器收不到。

### 3. 确认通过后发布

按[三系统验收清单](../../docs/desktop-update-design.md#43-验收清单)从已安装的旧版通过服务真实更新到演练版，逐项记录 macOS、Windows 和 Linux 的结果。发布人用 `--tested` 声明哪些系统已实测通过。脚本检查三种系统是否齐全。三种系统均通过后才执行下一条。

```sh
PYTHONPATH=src python3.12 -m desktop.release.publish promote \
  "$feeds/rehearsal.json" --tested macos windows linux
```

发布脚本逐字节比对本地清单、线上演练清单和私有归档，再从域名复查九个文件。测试版只改 `beta.json`。正式版先改 `stable.json`，回读通过后再改 `beta.json`。`beta.json` 已经指向更高的测试版时不动它，所以下一轮测试期间也能给正式版发补丁。试用下载页和自动更新一起切换。两份清单是两次独立写入，中途断开时先核对两份清单，再用相同命令重试。已完成的写入会跳过。

### 4. 撤回或重试

两条通道都能撤回到各自的上一版。命令写明撤哪条通道、撤到哪一版。程序会先复查旧包，随后把归档原文写回这条通道的清单。另一条通道保持不变。已升级的电脑不会降级，修复需发更高版本。

```sh
PYTHONPATH=src python3.12 -m desktop.release.publish rollback beta 1.19.0-beta.1
```

正式版有严重问题时，把 `beta` 换成 `stable` 并写上一个正式版的版本号。`beta.json` 也指向这一版时，再撤一次 `beta`。只撤 `stable` 的话，`beta` 仍在推荐它，下一个正式版发布后，它还会被留作 `stable` 的上一版。

- 文件回读不符、邀请码失效或上传被拒时，先排查站点和输入文件。同版本内容发生变化必须升版。未确认写入结果时先查线上清单，勿直接重传另一份新清单。
- 任一通道写入后回读失败，停止后续切换和清理。保留候选目录与原清单并核实当前状态。站点恢复后重试原命令。
- 每条通道保留当前版和上一版，另留演练清单指向的版本。完整规则和例子见[下载页与发布](../../docs/desktop-update-design.md#310-下载页与发布)。只清理符合命名约定的旧文件，最后删旧归档。清理失败不撤销已经写入的清单，重跑同一命令即可。没有重跑就撤回或发下一版也可以，后面的命令会接着清理。
- 报告某个在用版本的归档或文件不全时，用那一版的原候选和原清单重跑 `rehearse` 补齐，再重跑刚才的命令。
- 发布脚本不读写 `invites/`。
