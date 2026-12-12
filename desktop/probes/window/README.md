# B0 同源窗口探针

在原生 macOS arm64 桌面会话里编译临时的 Tauri 2 可执行文件，以临时签名运行系统 WKWebView。需要已有的 Rust arm64 工具链、Xcode 命令行工具和本仓库 Python 3.12 依赖。首次构建会从 crates.io 下载锁定的 Rust 依赖。

在仓库根执行以下两条命令。

```sh
PYTHONPATH=src testlock run --site local -- python3 desktop/probes/window/smoke_window.py
PYTHONPATH=src testlock run -- python3 -m pytest tests/unit/desktop/test_b0_window.py -q
```

探针在临时目录里构建并检查 Mach-O 架构，使用 `codesign --sign -` 签名，再运行严格的签名校验。隐藏窗口打开随机回环端口的测试页。页面连接 WebSocket，发送一次同源 POST，收到事件后尝试导航到另一个随机回环端口，再从原页面回传服务器发出的收据。通过时，测试服务收到一笔写入和一份事件收据，另一端口收到零次请求，窗口自动关闭且进程退出码为 0。所有临时文件随命令退出清理。

pytest 覆盖测试服务的 HTTP 和 WebSocket 往返。原生 WebView、窗口生命周期和临时签名证据来自 smoke 命令。范围限 macOS arm64 的测试页和可执行文件。
