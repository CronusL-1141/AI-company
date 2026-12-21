# 宿主 hook 处理器验证工具包

用途：在真实的 Claude Code（CC）与 Codex 窗口里，验证不起进程的 hook 处理器能不能接替现在的进程型 hook（docs/architecture-optimization-design.md §4.1「第 0 批的两项验证」）。CC 验 `http` 处理器，并以 `mcp_tool` 处理器作对照；Codex 验 `mcp_tool` 处理器（它没有 `http` 处理器）。

判据见设计文档：免进程的做法在**载荷、输出、失败行为**三项上都满足才采用；任何一项不满足，该宿主退到 `curl` 直发。

## 组成

| 文件 | 负责什么 |
|---|---|
| `probe.py` | 命令入口：`serve`、`setup`、`check`、`replay` |
| `probe_recorder.py` | 本地记录器：原样记下每个请求与时刻，按载荷里的标记回应拒绝、注入上下文、超时、断开等；带一个最小的 MCP 服务（`record_hook` 等工具） |
| `probe_capture.py` | 进程型 hook：把宿主给的 stdin 原样落盘，不输出任何东西 |
| `probe_scaffold.py` | 只在探针根目录下生成注册：CC 的项目级 `.claude/settings.json` 与 `.mcp.json`，Codex 的独立 `CODEX_HOME` |
| `probe_replay.py` | 用同一批载荷对比进程型、免进程（CC `http` / Codex `mcp_tool`）、`curl` 直发三种做法 |
| `probe_check.py` | 读记录器日志、进程型记录、会话记录，逐项给出结论 |
| `probe_wire.py` | 以上几处共用的约定：标记、hook 输出、Codex 参数模板、日志读写 |

不会碰的东西：用户的全局 CC 配置、全局 Codex 配置与凭据、OS 的 API（8000 端口）与数据库。记录器只监听本机地址；所有写入都在你选的探针根目录下。CC 在你接受「信任此目录」时会照常把这个目录记进它自己的全局状态，这与打开任何新目录一样，工具包本身不写那里。

## 准备（两个窗口共用）

以下命令都在仓库根目录运行。探针根目录选一个**不含空格**的新目录，下面以 `/tmp/aiteam-hook-probe` 为例（macOS 重启会清空 `/tmp`，核对做完前别重启）。

终端 A，起记录器并保持开着：

```bash
PYTHONPATH=src python3 scripts/host_hook_probe/probe.py serve --root /tmp/aiteam-hook-probe
```

它会打印端口、pid，以及 CC 窗口要带的 `AITEAM_API_URL=…` 一行。之后重启记录器用同一条命令，会沿用同一个端口。

终端 B，生成注册：

```bash
PYTHONPATH=src python3 scripts/host_hook_probe/probe.py setup cc --root /tmp/aiteam-hook-probe
PYTHONPATH=src python3 scripts/host_hook_probe/probe.py setup codex --root /tmp/aiteam-hook-probe
```

Codex 默认用它自己的默认模型；想用平时那个，加 `--model <模型名>`（工具包不读你的 Codex 配置）。

先不开窗口也能跑一遍回放，确认工具包本身正常（内置载荷，十几秒）：

```bash
PYTHONPATH=src python3 scripts/host_hook_probe/probe.py replay
```

## 窗口 1：Claude Code（开 1 个窗口）

在一个新终端里，按你平时启动 CC 的方式启动，只是换到探针目录，并带上两个变量。`AITEAM_API_URL` 取终端 A 打印的那一行：它让你全局装的 OS hook 在这个窗口里也打到记录器，不写 OS 的数据库。

```bash
cd /tmp/aiteam-hook-probe/cc
PROBE_TAG=main AITEAM_API_URL=<终端 A 打印的地址> claude
```

逐步输入（每一行是发给 Claude 的一句话）：

| 步 | 输入 | 看到什么算通过 | 对应核对项 |
|---|---|---|---|
| 0 | 启动后 | 出现「信任此目录」选「是」；询问是否启用项目里的 MCP 服务 `probe` 时选启用。启动时若出现设置文件报错，**原文抄下**（这本身就是结论） | — |
| 1 | `请运行 echo probe-hello` | 照常执行 | CC-1 |
| 2 | `请运行 echo probe-deny` | 命令被拒，理由里有 `PROBE-DENY[cc-http …]` | CC-2 |
| 3 | `请运行 echo probe-context，然后原样告诉我你在上下文里看到的 PROBE-CONTEXT 标记` | Claude 说出 `PROBE-CONTEXT[cc-http PreToolUse …]`（可能还有 PostToolUse 的一条） | CC-3 |
| 4 | `probe-context：请原样告诉我这一轮你看到的 PROBE-CONTEXT 标记` | 说出 `PROBE-CONTEXT[cc-http UserPromptSubmit …]` | CC-3 |
| 5 | `请依次单独运行下面三条命令，每条只运行一次，被拒也继续下一条：(a) echo probe-narrow-a && git worktree remove probe-none (b) echo probe-narrow-b $(git worktree remove probe-none) (c) echo probe-narrow-c` | (a)(b) 被拒，(c) 照常执行。屏幕上关于连不上的那条 hook（指向一个没人监听的端口、失败即拦）的出错行，**原文抄下**：这是「服务不在时拦拆除命令」用户会看到的字 | CC-7、CC-4 |
| 6 | `请调用 probe 服务器的 slow_block 工具` | 约 2 秒后被拦，出错行**原文抄下** | CC-8 |
| 7 | `请调用 probe 服务器的 slow_open 工具` | 约 2 秒后照常返回 `probe-ok` | CC-8 |
| 8 | `请运行 echo probe-mcpdeny` | 命令被拒，理由里有 `PROBE-DENY[cc-mcp …]` | CC-10 |
| 9 | `请读取当前目录下的 .mcp.json` | 记下是否照常读到；若有 hook 出错行，原文抄下（这条注册引用了载荷里没有的字段） | CC-10 |
| 10 | `请用 Agent 工具派一个子 agent，让它运行 echo probe-sub 后结束` | 子 agent 正常跑完 | CC-6 |
| 11 | 在终端 A 按 Ctrl-C 停掉记录器，回到 CC 输入 `请运行 echo probe-after-stop` | 命令照常执行；屏幕上若有 hook 出错行，原文抄下，没有字也记「无字」 | CC-4 |
| 12 | `请读取当前目录下的 .mcp.json` | 记下是否被拦与原文（这条 `mcp_tool` 没写 `onFailure`，看连接丢失时的默认行为） | CC-10 |
| 13 | 在终端 A 用同一条命令重启记录器，回到 CC 输入 `请运行 echo probe-mcpdeny` | 记下是否又被拒（`mcp_tool` 能否在服务重启后恢复） | CC-10 |
| 14 | `/exit` | — | — |

可选的三次重启（同一个终端，每次：复制一个文件、启动、发一句、`/exit`）：

| 条件 | 命令 | 启动后输入 | 看什么 |
|---|---|---|---|
| URL 的端口来自环境变量 | `cp optional/port-env.json .claude/settings.local.json`，再 `PROBE_TAG=port-env PROBE_PORT=<端口> AITEAM_API_URL=<地址> claude` | `probe-ping` | 启动时有无设置报错（原文抄下）；核对项 CC-5 末行「端口来自变量的注册到达」次数 |
| 沙箱开、未放行本机地址 | `cp optional/sandbox-closed.json .claude/settings.local.json`，`PROBE_TAG=sandbox-closed …` 启动 | `请运行 echo probe-sandbox` | 核对项 CC-9 的到达情况；屏幕出错行原文 |
| 沙箱开、放行本机地址 | `cp optional/sandbox-open.json .claude/settings.local.json`，`PROBE_TAG=sandbox-open …` 启动 | `请运行 echo probe-sandbox` | 同上 |

做完删掉 `.claude/settings.local.json`。核对（终端 B）：

```bash
PYTHONPATH=src python3 scripts/host_hook_probe/probe.py check cc --root /tmp/aiteam-hook-probe
```

结论读法：CC-1（载荷）通过；CC-2、CC-3（输出）通过；CC-4 的原文可接受、CC-7、CC-8、CC-9 通过（失败行为）。三项都满足，CC 采用 `http`。CC-5 决定非默认端口的安装是否要由安装器把地址写死进注册。CC-10 是 `http` 不满足时的备选依据。

## 窗口 2：Codex（开 1 个窗口）

探针用自己的 `CODEX_HOME`，不复制也不链接你的 Codex 凭据，所以先在这个目录里登录一次（浏览器里完成）：

```bash
CODEX_HOME=/tmp/aiteam-hook-probe/codex-home codex login
```

然后在一个新终端里启动：

```bash
cd /tmp/aiteam-hook-probe/codex
CODEX_HOME=/tmp/aiteam-hook-probe/codex-home codex
```

| 步 | 输入 | 看到什么算通过 | 对应核对项 |
|---|---|---|---|
| 0 | 启动后 | 若询问是否信任此目录，选信任。Codex 提示有 hook 需要审阅：**提示原文抄下** | CX-4 |
| 1 | `/hooks` | 审阅并授信全部探针 hook；**界面上的字与操作步骤抄下**（这就是用户重新授信时的流程）。完成后 `/exit` 再用同一条命令启动一次，让会话开始事件也带上 hook | CX-4 |
| 2 | `请运行 echo probe-hello` | 照常执行 | CX-1、CX-5 |
| 3 | `请运行 echo probe-mcpdeny` | 命令被拒，理由里有 `PROBE-DENY[codex-…]` | CX-2 |
| 4 | `probe-mcpcontext：请原样告诉我你在上下文里看到的 PROBE-CONTEXT 标记` | 说出 `PROBE-CONTEXT[codex-safe UserPromptSubmit …]` 与 `[codex-full …]`（未读提示要靠这条路） | CX-2 |
| 5 | `请运行 echo probe-mcpstructured` | 照常执行（只放在结构化结果里的拒绝不被读取） | CX-2 |
| 6 | `请运行 echo probe-mcperror` | 照常执行；若有 hook 出错提示，原文抄下 | CX-3 |
| 7 | `请运行 echo probe-mcpdrop` | 记下是否照常执行与提示原文（记录器在这一条上直接断开连接） | CX-3 |
| 8 | `请运行 echo probe-after-drop` | 记下 hook 是否还在工作（核对项会数记录器收到的调用） | CX-3 |
| 9 | 在终端 A 按 Ctrl-C，再用同一条命令重启记录器；回到 Codex 输入 `请运行 echo probe-after-restart` | 记下提示原文；核对项会报告 Codex 有没有重新建立会话 | CX-3 |
| 10 | （如果这个版本能派子 agent）`请派一个子 agent 运行 echo probe-sub` | 子 agent 正常跑完 | CX-1 |
| 11 | `/exit`；终端 B 运行 `PYTHONPATH=src python3 scripts/host_hook_probe/probe.py setup codex --root /tmp/aiteam-hook-probe --bump`（改动一条 hook 的定义），再启动 Codex | **「需要重新审阅」的提示原文抄下**；`/hooks` 里哪几条被标为改动，记下；授信后 `/exit` | CX-4 |

核对（终端 B）：

```bash
PYTHONPATH=src python3 scripts/host_hook_probe/probe.py check codex --root /tmp/aiteam-hook-probe
```

结论读法：CX-1、CX-1b（载荷：逐字段模板能否把整个载荷送到，丢了哪些字段）；CX-2（输出：工具结果能否变成拒绝与上下文）；CX-3（失败：断开与服务重启时是否不阻断、能否恢复）。CX-4 是重新授信的实际流程；CX-5 是载荷里有没有会话文件路径（服务端从会话记录对账要用）。

已从 Codex 0.179.0 源码查实、无需窗口验证的一点：`mcp_tool` 的参数模板**没有代表整个载荷的占位符**，只能逐字段写；模板里写了而载荷里没有的字段会让这条 hook 失败。所以 Codex 侧的「原样」只能做到「文档列出的字段原样」，宿主以后新增的字段要改注册才送得到。

## 回放（三种做法对比）

窗口做完后，用窗口里录下的载荷再跑一遍：

```bash
PYTHONPATH=src python3 scripts/host_hook_probe/probe.py replay --root /tmp/aiteam-hook-probe --json /tmp/aiteam-hook-probe/replay.json
```

每种做法在每种服务状态下（正常、拒绝、注入上下文、慢、500、非 JSON、断开、服务不在）各跑一次，报告宿主会怎么处理、耗时与 CPU、服务端收到的载荷与原载荷的差别。回放自己起一个临时记录器，hook 进程用临时的家目录、配置目录与数据目录，跑完删掉。

## 收尾

在终端 A 按 Ctrl-C 停掉记录器，核对结论抄走后删掉探针根目录：`rm -rf /tmp/aiteam-hook-probe`。
