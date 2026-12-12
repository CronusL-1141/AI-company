# 桌面版 B0 运行时探针

探针从启动器所在目录读取 `CURRENT`，调用 `versions/<构建>/python` 里的完整 CPython。API、MCP、CLI 以模块方式进入离线替身。Hook 执行仓库的入口桩，再从该构建的 Hook 版本目录读取脚本和支持模块。四个入口都验证解释器、应用模块来源、调用目录和标准流。子进程用同一个 `sys.executable` 执行 `-c`，并验证项目目录与用户安装的模块无法改变导入结果。

探针使用临时目录、离线输入和 SQLite 文件。登录保活与新版提示属于后续批次。

现有 Codex helper 在启动 API 时显式把源码目录写入 `PYTHONPATH`，stdio 启动路径也会用 `sys.executable` 派生 Python。接入包版时，派生进程要继续使用选定版本中的包和解释器，并保留调用工作目录。 [Codex 启动路径](../../../scripts/codex_runtime.py) [stdio 启动路径](../../../src/aiteam/mcp/_autostart.py)

## 复跑

使用系统 Python 3.12、仓库已有的 pytest，以及目标平台的本机 Rust 工具链。Rust 启动器只使用标准库。探针把当前源码树中的应用包复制到临时 CPython 的 site-packages。归档文件名、版本与摘要见 [cpython.json](cpython.json)。选择当前平台的 `install_only_stripped` 归档，下载到临时目录。测试在解包前重新计算 SHA-256。归档是 B0 样本，发行构建要重新锁定版本。 [上游发布文件](https://github.com/astral-sh/python-build-standalone/releases/expanded_assets/20261211)

macOS arm64 的复跑命令从仓库根执行。使用 rustup 时，先解析真实 rustc 路径，因为测试会隔离 HOME。

```sh
b0_assets="$(mktemp -d)"
b0_name=cpython-3.12.16+20261211-aarch64-apple-darwin-install_only_stripped.tar.gz
curl --fail --location --output "$b0_assets/$b0_name" \
  "https://github.com/astral-sh/python-build-standalone/releases/download/20261211/$b0_name"
RUSTC="$(rustup which rustc)" AITEAM_TEST_B0_ASSETS="$b0_assets" PYTHONPATH=src \
  testlock run --site local -- python3.12 -m pytest tests/unit/desktop/test_b0_runtime.py \
  --basetemp "$b0_assets/runs" -q
```

归档下载和测试退出后即可清理临时目录。其他目标使用对应归档和平台本机 Rust 工具链，沿用同一组 pytest 用例。探针可在离线环境用预先核对的归档复跑。日常 pytest 在未指定归档目录时跳过。

## 构建要核对的差异

| 平台 | 构建与升级风险 |
| --- | --- |
| macOS arm64 / Intel | 分架构检查 CPython、动态库和原生扩展。保留解释器查找随包动态库的相对路径，检查 Apple Silicon 可执行签名。原生安装器仍需在对应架构验证从下载到首开。 |
| Windows x64 | 使用控制台子系统和宽字符路径。原生验证标准流、含空格和引号的参数、DLL 加载和 Python 被占用时的更新行为。标准流桥和 HTTP MCP helper 的宿主调用需要分别验收。 |
| Linux x86_64 | 使用 GNU libc 构建，核对 Rust 启动器及所有 wheel 的实际 glibc 符号版本和共享库需求。Rust、wheel 与 CPython 的最低系统版本可能各异，需要在拟支持的最旧系统运行。 |

构建时将 CPython、第一方 wheel 和锁定的第三方 wheel 放入同一版本，保留许可证与原生库。实际服务、宿主接入、图执行依赖和安装器由后续批次验收。 [上游归档和运行要求](https://github.com/astral-sh/python-build-standalone/blob/main/docs/running.rst)
