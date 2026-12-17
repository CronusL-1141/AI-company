# AI Team OS 桌面窗口

窗口通过同源 HTTP/WebSocket 使用本机服务提供的 Dashboard。首次打开时显示「正在准备 AI Team OS…第一次打开可能需要一两分钟。」，自动安装并连接。检测到两份可用数据库时，先选定一份再继续。桌面版首次成为该库的启动来源时默认开启「登录时启动」，已有选择会保留。用户可在设置中关闭此项。启动失败时可以重试。主动暂停的服务只有在点击「启动服务」或执行相应启动命令后才会恢复。

如果桌面版已连接到运行中的旧版服务，启动页会先显示更新旧安装的说明。点「继续打开任务墙」后，窗口使用已经核验的服务地址。首次打开进入任务墙，后续打开沿用下述页面恢复规则。

再次打开应用会聚焦已有窗口。正常关闭后，下次打开恢复上次同源 Dashboard 页的路径、查询和片段，使用服务这次给出的地址。菜单「在浏览器打开」使用窗口此刻的页面。HTTP 和 HTTPS 外链交给系统浏览器。窗口关闭后，共享服务继续按原方式运行。

## 构建

本目录是独立的 Tauri 2 项目，启动画面随 Rust 程序嵌入。项目标识为 `io.aiteamos.desktop`。主程序名为 `aiteam-desktop`，Windows 使用 `aiteam-desktop.exe`。在开发机可用 `cargo test --locked` 验证协议和导航规则，普通检查无需准备运行时种子目录。

打包时将已组装的种子放到本目录的 `payload/`。使用 Tauri 2 CLI 并加载 `bundle.conf.json`。Tauri 会把种子的文件映射到应用资源目录下的 `payload/`，保留文件的相对路径。该目录的根须包含平台对应的 `aiteam-host`（Windows 为 `aiteam-host.exe`）和该启动程序所需的版本布局。按目标平台设置安装包格式及最终应用版本。

壳在工作线程调用随包的 `aiteam-host desktop-window --executable <窗口程序绝对路径> --install --resident`。首次安装时启动程序记录默认选择，再次打开时沿用原有配置。恢复暂停的服务使用 `--resume`。启动程序通过退出状态和一行 UTF-8 JSON 报告结果。成功回执里的 `url` 指向带显式端口的 HTTP 回环 `/tasks`，`message` 为空。非空的 `notice` 按纯文本显示在启动页，点击继续直接导航到已核验的地址。失败回执给出 `message` 和 `reason`。`data_conflict` 随回执返回两个可选库的目录、文件路径、大小和修改时间。窗口按序号选择，壳只把该序号对应的目录通过 `--data-dir` 交给启动程序复核。Tauri IPC 权限表为空。

图标从 Dashboard 侧栏使用的 Lucide Bot 标识导出，同包附带的授权文本源自 `icons/LICENSE-Lucide.txt`。使用 Tauri 2.13.0 CLI 的 `tauri icon icons/app.svg` 可重新导出图标。
