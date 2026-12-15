# 组装桌面 Python 运行时

在目标平台的原生 64 位构建机上用系统 Python 3.12 执行下列命令。目标名为 `aarch64-apple-darwin`、`x86_64-apple-darwin`、`x86_64-pc-windows-msvc` 或 `x86_64-unknown-linux-gnu`。Linux 构建机需使用 glibc。发行包的最低系统版本按原生验收确定。

`prepare` 下载 [CPython 归档](../probes/runtime/cpython.json) 和 [该目标的第三方 wheel](wheels.lock.json)，复用已核验的本地缓存。输出两行，依次为归档路径和 wheel 目录。下载后会核对 SHA-256。若已有缓存损坏，替换报错指出的文件后重试。以下命令从仓库根运行，例中的第一方 wheel 由当前构建提交生成。

```sh
PYTHONPATH=src python3 -m desktop.bundle prepare \
  --target aarch64-apple-darwin --assets-dir /path/to/assets
PYTHONPATH=src python3 -m desktop.bundle assemble \
  --target aarch64-apple-darwin --build-id example-build \
  --cpython-archive /path/to/assets/cpython-3.12.16+20261211-aarch64-apple-darwin-install_only_stripped.tar.gz \
  --application-wheel /path/to/ai_team_os-1.18.2-py3-none-any.whl \
  --wheel-dir /path/to/assets/wheels --version-dir /path/to/versions/example-build
```

`assemble` 可在断网环境运行。它验证归档、wheel 摘要、项目和平台兼容性，再用随包的 pip 从本地安装全部锁定依赖与 `ai-team-os[langgraph]`。依赖缺失、文件损坏、平台不匹配或版本目录已经存在时，命令报错并返回非零。完成后，版本目录内有可搬移的 `python/`，其中 POSIX 解释器为 `python/bin/python3.12`，Windows 为 `python/python.exe`。解释器支持 `-m`、`-c` 和脚本。应用命令由发行包根目录的稳定启动器提供。

Windows 解释器的 `python312._pth` 将模块搜索路径限定在随包目录中，并启用随包的 `site-packages`。该配置也会应用于通过 `sys.executable` 直接启动的子进程。 [CPython 的 Windows 模块搜索规则](https://docs.python.org/3.12/using/windows.html#finding-modules)

## 更新依赖锁

项目依赖、`langgraph` extra 或 CPython 版本变化时，重新解析四个目标。使用系统 Python 3.12、项目环境里的 `packaging` 及 uv 0.8.19。锁维护工具通过 PyPI 解析依赖，按指定上传截止时间、目标架构和 Python ABI 选择 wheel。macOS wheel 标签以 11.0 为基线，Linux wheel 标签以 Ubuntu 22.04 的 glibc 2.35 为基线。原生组装会再用随包 Python 的实际标签检查本地文件。

```sh
PYTHONPATH=src python3 -m desktop.bundle.lock --exclude-newer 2026-12-12T17:00:00Z
```

在各目标上用新锁依次下载、断网组装并搬移版本目录。下面的测试使用已核验缓存和第一方 wheel，覆盖错误输入、移动后的 CLI 和依赖导入。用例运行一个纯内存 LangGraph，不调用模型。

```sh
AITEAM_TEST_BUNDLE_ASSETS=/path/to/assets \
AITEAM_TEST_BUNDLE_WHEEL=/path/to/ai_team_os-1.18.2-py3-none-any.whl \
PYTHONPATH=src testlock run -- python3 -m pytest tests/unit/desktop/test_bundle.py -q
```
