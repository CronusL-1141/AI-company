# Windows 桌面原型验证

这里的程序用于验证桌面版的 Windows 进程边界。控制器在临时目录编译一个控制台 `.exe`，复制为 helper、固定入口、手动入口和作业对象入口。配置根、工作目录、启动文件和负载都由控制器生成。`helper` 由测试宿主读取临时 TOML 后直接调用，整个过程无网络请求。终端用例打开的窗口只运行测试负载。

## 跨平台检查

在仓库根运行以下命令。用例检查参数、TOML、目录头、手动命令、进程创建退路，以及子进程收到的原始正文与标准流。

```bash
PYTHONPATH=src testlock run -- python3.12 -m pytest tests/unit/desktop/test_b0_windows*.py -q
```

## 隔离 Windows x64 测试机

在预装 Python 3.12 和 MSVC 的 Windows 11 x64 隔离客户端上，用 x64 Developer PowerShell 在仓库根执行。`wt`、`console` 和 `missing-wt` 会打开系统终端。运行前记录 Windows 版本、Windows Terminal 版本、系统默认终端和测试会话类型。记下起窗时是否另开窗口、是否抢占焦点、能否看到两条 `B0 stdout` 和 `B0 stderr`。脚本会在模拟 API 结束后让负载退出，保存的 JSON 是机检证据，窗口与焦点需要人眼确认。

```powershell
$env:PYTHONPATH = (Resolve-Path -LiteralPath src).Path
py -3.12 desktop/probes/windows/native_probe.py helper
py -3.12 desktop/probes/windows/native_probe.py wt
py -3.12 desktop/probes/windows/native_probe.py console
py -3.12 desktop/probes/windows/native_probe.py missing-wt
py -3.12 desktop/probes/windows/native_probe.py launcher-failed
py -3.12 desktop/probes/windows/native_probe.py manual
py -3.12 desktop/probes/windows/native_probe.py wt --job
py -3.12 desktop/probes/windows/native_probe.py console --job
```

| 用例 | 观察点 |
|---|---|
| `helper` | 自定义配置根和两个中文、空格工作目录。每次仅收到一行 JSON、stderr 为空。实测错误参数只写 stderr，文件移除后启动报告缺失。 |
| `wt` | `wt.exe -w new new-tab P open-session K`，其中 P 为临时原生 `.exe`，K 为固定 UUID。等待真实负载标记再终止模拟 API。 |
| `console` | `CreateProcessW` 加 `CREATE_NEW_CONSOLE`，系统选择控制台宿主。中文、空格工作目录和三个标准流由负载回报。 |
| `missing-wt` | 使用确定缺失的 `wt.exe` 路径制造创建错误。同一次拉起转向新控制台。 |
| `launcher-failed` | 专用测试可执行文件成功创建后退出 2。观察一次已创建的失败，核对没有追加控制台或手动命令。 |
| `manual` | 故意移走固定入口，使控制台创建失败。把返回的一行交给 PowerShell，原编号、目录、stdin、stdout、stderr 全部回读。测试工具只在这行前接一段固定 stdin。 |
| `--job` | 模拟 API 在设置了 `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` 的作业对象内。终止作业的持有进程，等模拟 API 退出，再验证原负载能否继续。 |

从隔离测试机上既有的非交互环境执行 `py -3.12 desktop/probes/windows/native_probe.py no-desktop`。若仍能取得交互桌面，脚本会报告环境不可用于此用例。可运行的环境下，脚本要求零终端创建尝试，并回读同一编号的手动执行结果。

`eligible_after_stop: true` 说明本次窗口中的原负载在模拟 API 退出之后完成了第二阶段。`false` 使脚本退出 1，说明当前模式不能作为可用自动路径。`unknown` 表示开窗命令已受理，但 20 秒内没有负载标记，脚本不再创建其他窗口。`launcher-failed` 的 `failed` 和退出 0 表明预设负例观察成功。测试不产生业务会话报到。

## 原生证据范围

`http_headers_helper_env_vars = []` 和未加 shell 引号的绝对 `.exe` 路径是依据当前上游 schema 选择的直接执行形态。这里用专用宿主替身按该形态调用，仍需在目标 Codex 版本验证配置读取、真实连接目录和 HTTP MCP 握手。若目标版本拒绝该形态，接入保持未验证。 [Codex 配置 schema](https://github.com/openai/codex/blob/main/codex-rs/core/config.schema.json)

本探针使用临时作业对象检查终止传播。真实交互式登录任务的归属与停止方式仍需验证，并分别记录系统默认终端配置。MSVC 编译、Windows 控制台和 `wt.exe` 结果必须在 Windows 客户端收集。 [Windows Terminal 命令行参数](https://learn.microsoft.com/en-us/windows/terminal/command-line-arguments) [Windows 进程创建标志](https://learn.microsoft.com/en-us/windows/win32/procthread/process-creation-flags) [Windows 作业对象](https://learn.microsoft.com/en-us/windows/win32/procthread/job-objects)
