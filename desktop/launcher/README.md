# 桌面控制台启动器

使用目标平台的 Rust 工具链在仓库根目录编译。先将 `out_dir` 设为安装载荷的根目录。macOS 和 Linux 使用同一个二进制文件的三份副本。

```sh
rustc --edition=2021 -D warnings -C opt-level=2 desktop/launcher/main.rs -o "$out_dir/aiteam"
cp "$out_dir/aiteam" "$out_dir/aiteam-app"
cp "$out_dir/aiteam" "$out_dir/aiteam-host"
```

Windows 使用 `.exe` 后缀，编译结果使用控制台子系统。以下命令中的 `$outDir` 指向安装载荷根目录。

```powershell
rustc --edition=2021 -D warnings -C opt-level=2 desktop/launcher/main.rs -o "$outDir\aiteam.exe"
Copy-Item "$outDir\aiteam.exe" "$outDir\aiteam-app.exe"
Copy-Item "$outDir\aiteam.exe" "$outDir\aiteam-host.exe"
```

三个入口从自身所在目录读取 `CURRENT`，选用 `versions/<构建号>/python` 内的 CPython。`aiteam` 和 `aiteam-app` 执行 `python -m aiteam`，`aiteam-host` 执行 `python -m aiteam.desktop.host`。原始参数、工作目录和标准流传给 Python。`AITEAM_DESKTOP_ROOT`、`AITEAM_DESKTOP_VERSION_DIR` 和 `AITEAM_BUILD_ID` 由本次选中的安装和版本确定。Python 从选中的运行时导入，并让用 `sys.executable` 启动的子进程继承安全的导入环境。

`CURRENT` 使用单个构建号，可带一个 LF 或 CRLF。构建号以 ASCII 字母或数字开头，至多 128 字节，只含 ASCII 字母、数字、点、下划线和短横线，结尾不可为点。`CURRENT`、`PREVIOUS`、`versions` 和 Windows 设备名为保留名。指针、版本目录或解释器校验失败时，启动器向标准错误报告原因并返回 1。前端和适配器等资源由所执行的 Python 命令按需校验。

原生入口测试使用临时安装树和系统 CPython，无需下载发行解释器。测试会隔离 `HOME`，使用 rustup 时可通过 `RUSTC` 提供测试所在机器的实际编译器路径。

```sh
PYTHONPATH=src testlock run -- \
  python3 -m pytest tests/unit/desktop/test_launcher.py -q
```
