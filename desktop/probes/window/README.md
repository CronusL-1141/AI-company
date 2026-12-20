# B0 同源窗口探针

在原生 macOS arm64 桌面会话里编译临时的 Tauri 2 可执行文件，以临时签名运行系统 WKWebView。需要已有的 Rust arm64 工具链、Xcode 命令行工具和本仓库 Python 3.12 依赖。首次构建会从 crates.io 下载锁定的 Rust 依赖。

在仓库根执行以下两条命令。

```sh
PYTHONPATH=src testlock run -- python3 desktop/probes/window/smoke_window.py
PYTHONPATH=src testlock run -- python3 -m pytest tests/unit/desktop/test_b0_window.py -q
```

探针在临时目录里构建并检查 Mach-O 架构，使用 `codesign --sign -` 签名，再运行严格的签名校验。隐藏窗口打开随机回环端口的测试页。页面连接 WebSocket，发送一次同源 POST，收到事件后尝试导航到另一个随机回环端口，再从原页面回传服务器发出的收据。通过时，测试服务收到一笔写入和一份事件收据，另一端口收到零次请求，窗口自动关闭且进程退出码为 0。所有临时文件随命令退出清理。

pytest 覆盖测试服务的 HTTP 和 WebSocket 往返。原生 WebView、窗口生命周期和临时签名证据来自 smoke 命令。范围限 macOS arm64 的测试页和可执行文件。

## 安装包页面联动

`task_wall.swift` 供 macOS 的三视图组合测试使用。它用非持久化 WKWebView 在禁止激活的进程里加载本次临时服务的任务墙，不创建窗口。视图只允许本次测试的来源。探针观察 DOM 里项目选择器、任务卡片和完成数，不触发业务写入。Dashboard 不显示连接状态，探针在页面里给 WebSocket 加一层监听：服务确认订阅全部事件后标记文档，作为开始的信号。不在窗口里的 WebView 会报告页面隐藏，而 Dashboard 对隐藏的页面暂缓按推送重新取数，所以探针让页面报告为可见，按用户正看着的窗口观察。隔离测试页还验证了其他端口收不到请求。

先按[发布前核验](../../release/README.md)准备已解包安装介质和无界面浏览器。设置 `AITEAM_TEST_INSTALLED_WEBKIT=1` 后，`tests/integration/test_packaged_desktop.py` 的 `test_installed_wall_delivers_each_change_to_both_views` 会编译探针。两个独立浏览器页面依次创建、修改、完成同一条任务，系统 WebView 应观察到相同的变化。编译缓存和视图数据使用两个独立的临时目录。此项通过后仍需人工验收可见窗口、首次授信和系统终端。
