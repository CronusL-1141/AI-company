# 桌面安装候选包

在每个目标的原生系统上运行编排。先准备完整的发行载荷和 `desktop/shell`，再用系统 Python 3.12、Node.js、npm 和目标系统的 Rust 工具链构建。[Tauri 系统依赖](https://v2.tauri.app/start/prerequisites/)

| 原生目标 | 候选包 |
| --- | --- |
| `aarch64-apple-darwin` | Apple 芯片 DMG |
| `x86_64-apple-darwin` | Intel DMG |
| `x86_64-pc-windows-msvc` | Windows x64 当前用户 NSIS 安装程序 |
| `x86_64-unknown-linux-gnu` | Linux x86_64 的 DEB 和 RPM |

载荷是带 `CURRENT`、三个稳定启动器和 `versions/<构建号>/` 的目录。所选版本提供 `build.json`、完整 CPython 3.12、Dashboard 和适配器材料。`build.json` 的 `version` 决定安装包版本。编排在仓库外复制载荷与应用壳，展开载荷内部的相对链接，保留执行权限，并验证启动器及 Python 原生代码的架构。

测试版 `X.Y.Z-beta.N` 在构建记录、安装包文件名和程序版本中保留完整后缀。Python wheel 元数据由构建后端写成原文或 PEP 440 的 `X.Y.ZbN`，核验按版本号比较，两种写法都收。Linux 包版本使用 `X.Y.Z~beta.N`，便于系统升级到同号正式版。构建使用 `bsdtar` 在生成签名仓库索引之前改写 DEB 的版本字段，保留原数据归档。

从仓库根目录运行下面的命令。将 `/path/to/payload` 换成已组装载荷。候选输出路径必须位于仓库外，构建时会创建它。

```sh
tools_dir="$(mktemp -d)"
cp desktop/packaging/package.json desktop/packaging/package-lock.json "$tools_dir/"
npm --prefix "$tools_dir" ci --include=dev --ignore-scripts
PYTHONPATH=src python3 -m desktop.packaging \
  --target aarch64-apple-darwin \
  --payload /path/to/payload \
  --shell desktop/shell \
  --output "$tools_dir/candidates" \
  --tauri-cli "$tools_dir/node_modules/@tauri-apps/cli/tauri.js"
```

Windows 在 PowerShell 中准备同样的工具和载荷。

```powershell
$toolsDir = Join-Path ([IO.Path]::GetTempPath()) ([Guid]::NewGuid().ToString())
New-Item -ItemType Directory $toolsDir | Out-Null
Copy-Item desktop/packaging/package.json, desktop/packaging/package-lock.json $toolsDir
npm --prefix $toolsDir ci --include=dev --ignore-scripts
$env:PYTHONPATH = "src"
$payload = "C:\path\to\payload"
python -m desktop.packaging `
  --target x86_64-pc-windows-msvc `
  --payload $payload `
  --shell desktop/shell `
  --output "$toolsDir/candidates" `
  --tauri-cli "$toolsDir/node_modules/@tauri-apps/cli/tauri.js"
```

指定仓库外的 `--cargo-target-dir` 可以保留 Cargo 增量缓存。将它专用于本编排，每次作业独占该缓存。调用成功时输出本次候选包路径。Python 调用方可以用 `desktop.packaging.build(...)` 获取同一批路径。

macOS 在暂存目录用 `lipo` 从通用 Mach-O 提取当前目标切片，核对架构后对随包机器码和应用做临时执行签名。Windows 构建阶段由 Tauri 获取 WebView2 独立安装程序并将它嵌入安装包。Linux 包声明 glibc 和 GCC 运行库，Tauri 根据 WebKitGTK 和 GTK 的平台依赖生成额外的安装要求。平台配置位于同目录的三个 `.conf.json`，供正式签名和发行流程接入。候选包支持范围以相应原生系统上的安装及运行验证为准。[macOS 临时签名](https://v2.tauri.app/distribute/sign/macos/#ad-hoc-signing) [Windows WebView2](https://v2.tauri.app/distribute/windows-installer/#webview2-installation) [Debian 构建基线](https://v2.tauri.app/distribute/debian/)

## 发行签名

`--signing none` 是默认值，macOS 保留候选包所需的临时执行签名。正式发行作业通过同一命令增加 `--signing release`，Python 调用方可传 `signing="release"`。只有受控平台发布环境提供下表里的设置和安装好的签名工具。参数缺失、工具失败、证书或签名不匹配、公证拒绝等都会中止本次构建。成功后按原方式输出安装包路径，失败时不会公布候选目录。

| 平台 | 受控发布环境设置 |
| --- | --- |
| macOS | `AITEAM_SIGN_MAC_IDENTITY` 为 Developer ID Application 证书的 40 位十六进制 SHA-1 指纹，`AITEAM_SIGN_MAC_TEAM_ID` 为十位团队 ID。 `AITEAM_SIGN_MAC_KEYCHAIN` 指向已解锁且加入构建用户搜索列表的受控钥匙串，使用绝对路径。 `AITEAM_SIGN_MAC_NOTARY_PROFILE` 是预存在该钥匙串里的公证凭据配置名。 |
| Windows | `AITEAM_SIGN_WINDOWS_THUMBPRINT` 为当前构建用户证书存储 `My` 内证书的 40 位十六进制 SHA-1 指纹。 `AITEAM_SIGN_WINDOWS_SIGNTOOL` 是 Windows SDK 中 `signtool.exe` 的绝对路径。 `AITEAM_SIGN_WINDOWS_TIMESTAMP_URL` 为 RFC 3161 HTTPS 时间戳地址。运行环境还需要 Windows PowerShell。 |
| Linux | `AITEAM_SIGN_LINUX_GNUPGHOME` 是受控 GnuPG 主目录的绝对路径。 `AITEAM_SIGN_LINUX_FINGERPRINT` 为实际签名密钥的完整 40 位十六进制 OpenPGP 指纹，可指向签名子密钥。私钥需已就绪，命令可以非交互使用。发布环境需要 `gpg`、`rpmsign`、`rpmkeys`、`apt-ftparchive` 和 `createrepo_c`。 |

- macOS 先签暂存的 Python、扩展和启动器，再由 Tauri 签应用内二进制、主应用和 DMG。发行代码启用 Hardened Runtime 和时间戳。编排核对应用签名链和身份，再提交最终 DMG 公证、附票，核对签名、票据、磁盘映像完整性和 Gatekeeper 评估。 [Tauri macOS 签名](https://v2.tauri.app/distribute/sign/macos/) [Apple 公证流程](https://developer.apple.com/documentation/security/customizing-the-notarization-workflow)
- Windows 在暂存区签原生载荷，再由 Tauri 的签名回调处理应用、NSIS 卸载器和安装程序。NSIS 写入签过且验证通过的卸载器字节，才继续签安装程序。使用 SHA-256 签文件与时间戳，核验嵌入的 Authenticode 签名、时间戳证书和配置的发布者证书。 [Microsoft SignTool](https://learn.microsoft.com/en-us/windows/win32/seccrypto/signtool) [NSIS 卸载器签名](https://nsis.sourceforge.io/Docs/Chapter5.html#uninstfinalize)
- Linux 先签 RPM 包，再为最终版本生成仓库索引。输出根目录额外包含 `release-key.asc`、平面 APT 仓库 `apt/`（附 `InRelease` 和 `Release.gpg`），以及 RPM 仓库 `rpm-repo/`（附 `repodata/repomd.xml.asc`）。发布仓库时保留目录结构，通过可信渠道提供公钥指纹。直接下载的 DEB 用发行清单中的 SHA-256 核对，APT 使用仓库签名和索引核对包。RPM 同时提供包签名和仓库元数据签名。 [Debian 仓库验证](https://manpages.debian.org/trixie/apt/apt-secure.8.en.html) [RPM 签名工具](https://rpm.org/docs/6.1.x/man/rpmsign.1)

发行文件的 SHA-256 在各平台签名及验证完成后生成。平台签名与 Tauri 更新签名相互独立。
