# Codex 适配器目录

本目录是 AI Team OS 的 **Codex harness 适配层**。它与 CC 侧的分发面并列而不相交：
一个核心（DB / API / 翻译层）+ 两个适配器，适配器之间零依赖，适配器对核心是单向依赖。

| 文件 | 是什么 | 由谁对钉 |
|---|---|---|
| `surface.py` | `CODEX_HOOK_SURFACE` 唯一真相源 + 渲染函数 + 版本常量 + 工具名三面登记表 | I15 / I-CDX-R8 |
| `hooks.json` | `render()` 的产物，**占位符形态的参照清单**：6 个事件由 Codex 直接调用服务，会话启动还起进程 | I15（与 `surface.py` 1:1） |
| `hook-trust.lock` | 两种注册的声明哈希（不含脚本内容）：`entries` 对应 `hooks.json`，`command_entries` 对应命令形态 | I17（重算比对） |
| `hook-trust.baseline.lock` | 上一次发布的注册面，与本次声明要重新授信的位置（`retrust`） | I17b |
| `agents_md_header.md` | 生成 `AGENTS.md` 用的标准头 | I18 |
| `hooks/hook_core.py` | 送事件核心函数的**第三份逐字节副本** | I1（三方对钉） |
| `hooks/channel_unread_codex.py` | 按需查询本项目点名未读并注入提示，不推进已读水位 | I15 / I17 / I20 与未读测试 |

配套机检脚本住在仓库的 `scripts/` 下（`check_codex_hook_surface.py` / `check_codex_execpolicy.py` /
`check_codex_trust_lock.py` / `check_codex_isolation.py`），由 `scripts/check_invariants.sh` 编排。

## 两种注册

| 形态 | 条数 | 什么时候用 |
|---|---|---|
| Codex 直接调用服务（`mcp_tool`） | 7：6 个事件各一条调用，会话启动仍是命令 | 默认。Codex 在已经连着的 OS MCP 上报事件、取回要显示的文字，不起进程 |
| 命令 | 9：每条起一个进程（`CODEX_HOOK_SURFACE` 那张表） | 换不了的安装保留这一套，功能不变 |

调用要送的字段、时限、服务器名与工具名只写在 `src/aiteam/mcp/codex_hooks.py`，安装器、机检与服务端读同一份。

`install`、`update` 逐项核对下面几条，都满足才改用直接调用；有一条不满足就不动 `hooks.json` 里现有的条目，
并打印一行原因和该做什么（中英各一行）：

- 用过这个配置目录的 Codex 都认识这种注册（最低版本是 `surface.py` 的 `CODEX_MIN_VERSION`）。版本从 Codex 自己的
  会话记录里读。30 天内开过会话的旧版本会挡住，用新版开过一次会话就放行；两个版本来回用的，
  旧的那个最后一次会话之后，要用新版在 3 个不同的日子开过会话。会话记录读不出来按「不知道」处理，不改；
- OS 的 MCP 是通过 HTTP 接上本机服务的。仍走 stdio，或在 Windows 上，都保留命令；
- 这条 MCP 连接归这份安装管。用 `--hooks-only` 只更新 hook 时，连接可能通向另一份安装的服务，所以保留命令；
  用 `--no-hooks-only` 再更新一次，连接和注册会一起换；
- `config.toml` 里 OS 的 `enabled_tools`、`disabled_tools` 没有挡住 `os_hook_event`。安装器不改这两份名单；
- 运行中的服务会答这个工具（`/api/mcp/http-readiness` 的 `hook_tool` 字段）。服务还是旧进程时只更新文件，
  提示先重启服务、再运行一次更新；
- 下次启动服务的那份安装也会答。由谁启动看数据库登记的来源（`src/aiteam/runtime/provider.py` 的 `select`），
  不一定是正在更新的这份；桌面版查的是它安装时选定的那份数据库。是另一份旧安装时只更新文件，提示更新那份安装，
  或用提示里的命令换成这份（对方是桌面版时用 `aiteam-app desktop switch`，提示里写的是它的完整路径；否则用 `aiteam service restart --source-root`），
  再运行一次更新。定不下来由谁启动时也只更新文件，提示里带原因。

已经改用直接调用的安装，后来某一条不满足了也不会被改回命令。旧脚本留在原处，升级前就开着的会话还在用它们。

## 守卫：Codex 里拦哪些命令

Codex 要运行命令时由 OS 服务判定，与 Claude Code 用同一份（`src/aiteam/services/tool_guard/`）。
拦三类：删除有未保存工作的工作树或分支、把机密文件加进提交、往别的会话正在用的分支提交。
事先判不出的也拦：同一行里先切分支再提交，或删工作树、删分支、提交的目标要到运行时才知道。拦下时命令不执行，屏幕上是
`• Blocked by hook` 和一行原因，模型另收到完整说明与正确做法。命令放行时没有任何字；写文件前的提醒、派工提醒、
分支被换过的提醒都不接。

- 服务没在跑、Codex 太旧、或者看不出版本时不拦。太旧的 Codex 不告诉 OS 命令在哪个目录执行，判了可能判错仓库；
  从哪一版起判定，写在 `src/aiteam/api/codex_tool_guard.py` 的 `_KNOWS_THE_FOLDER`。
- 分支算不算被占用：会话独占一个 Codex 进程的，进程在就算；几个会话共用一个后台进程的（终端界面默认如此，桌面版与
  VS Code 也是），看那个会话的窗口是否还开着，关掉窗口就能在这条分支上提交。桌面版与 VS Code 里看不到窗口的会话占不住分支。
- 判定在服务里，不在本目录：改判定不用重新授信。

## 核心工具短目录与专属角色

`session_bootstrap_codex.py` 在 SessionStart 输出名称与一句用途目录，覆盖启动、恢复和
compact 对应的原生 SessionStart；完整参数仍经宿主工具发现获取。主目录最多32条，
每次目录最多5000字符，包含统一检索；不会把任务或报告全文放进启动上下文。

`inject_subagent_context_codex.py` 在 SubagentStart 提供13个查询工具的目录，不要求额外的
task_id/project_id。显式任务绑定仍单独核验，只有核验成功才添加原派单授权下的记账提示。
子目录不列服务重启、删除或模型配置修改；**目录不是权限机制**。

目录辅助模块 `tool_catalog_codex.py` 读取 Codex home、工作目录上层及可识别角色的配置，
保守取 enabled_tools 的交集、去除 disabled_tools；禁用服务器或配置损坏时不显示目录。
它不是原生配置合并器，无法获知所有运行时覆盖，最终以当前会话实际工具目录为准。

本适配器安装 builder、reviewer、researcher、architect 四个角色（`<codex-home>/agents/<name>.toml`，由 agent 模板源生成，记入安装回执；用户改过或自写的同名角色保留，卸载只删回执记录的字节）。角色不带工具过滤，权限分层仍沿用现有角色；短目录不能代替实际工具过滤。
本机default角色白名单试验尚未通过：完整角色连接配置虽可加载，原生新子会话仍发现116个
OS工具，且白名单外的只读team_list可执行，因此未保留该无效连接副本。

更新已安装副本后，Hook内容在下一次对应事件生效。源码/安装检查与真实角色权限验收
必须分别报告，不能将目录不显示管理工具称为宿主已经禁止其调用。

---

## 三条纪律

### 一、本目录不被任何宿主自动加载

CC 只按约定路径寻找 `hooks/hooks.json`、`skills/`、`commands/`、`agents/` 与插件清单目录；
源码安装器的取源常量集合恒为 `{hooks, agents, skills, commands, loop.md}` 五项，**从不遍历 `plugin/harness`**。
Codex 侧同理：本目录不在它的插件约定路径上。

所以本目录里的 `hooks.json` **不会被任何一方拾取**，这是设计而不是疏漏——它是给安装器读的参照物，
不是给宿主读的注册面。I20 把这句话变成三条静态断言：本目录不出现 CC 家目录字面量、不出现
CC 全局配置文件的写入点、不引用安装器的 CC 侧符号；反向断言安装器的取源常量集合未被扩张。

**推论**：往本目录里加文件不会改变任何一方的运行时行为，但也**不会自动生效**——生效只发生在
安装器把渲染产物写到用户机器上的那一刻（P0-5）。

### 二、`hooks.json` 是占位参照，不可直投

清单里的 `{{PY}}` 与 `{{CODEX_HOOKS_DIR}}` 是占位符，不是环境变量：

- Codex 的 hook 子进程里**插件根变量与配置目录变量均未置位**（实测），命令行里写变量必然落空；
- 宿主要的是**绝对解释器路径**与**绝对脚本路径**，二者在提交时都不可知。

安装器在写盘那一刻替换这两个占位符并按平台选列（`command` / `command_windows`，后者本轮生成但未在
Windows 上验证）。**把本文件原样拷到用户配置目录 = 注册一批跑不起来的钩子**，而未授信的钩子在这个
宿主上是**静默全跳过**：不触发、不告警、连一条待授信记录都不写。所以「拷过去看看」这条路上没有任何
报错来提醒你拷错了。

I15 另断言清单里不出现任何家目录字面量：一旦有人图省事把自己机器上的绝对路径粘进来，当场红。

### 三、顺序即信任锚，只能尾部增删

宿主的授信记录以 `<清单绝对路径>:<snake_case 事件>:<group 序号>:<handler 序号>` 为键。
**序号是键的一部分**；当前宿主还核对声明内容的 `trusted_hash`（见下），因此：

- 在某个事件的中间插入一个 group，会让它之后的所有 handler 换键，可能造成批量失信；
- 删掉中间的一条同理；
- 只在**尾部**追加或从**尾部**摘除，才只影响被改的那几条；
- 在**原位**换成另一条声明，位置不变，宿主只对这一条重新询问。命令换成直接调用就是这样做的。

配套两条：

1. **禁止照搬 CC 的重建式注册算法**（先删光己方条目、再按表整体追加）。那套算法在 CC 上没有代价，
   在这里等于每次安装都把全部序号重排一次。Codex 分支的安装器必须**按索引就地更新**。
2. **撤下的条目不移动别人**；第三方守卫条目一律不动（现场实测里有一个非本仓脚本占着首位信任槽）。
   排在尾部的整组删掉；后面还有别人的组时，留下一个没有 handler 的空组占住位置。只有别人的条目写在
   OS 的**同一组**里、又排在 OS 后面时撤不掉：更新时留着那条旧命令（服务端按线程 id 只记一份），卸载时拒绝并说明。

另一条实测背书：**换脚本内容不失信**。把已授信脚本的内容整体换掉而不动 `hooks.json`，宿主侧全部
handler 仍显示启用并正常触发。所以 `hook-trust.lock` 哈希的是**注册声明**：位置（snake_case 事件、
group 序号、handler 序号）加上渲染后的 command 与 timeout；直接调用的条目是位置加上整个 handler。
**绝不含脚本文件内容**——哈希脚本内容会在每次普通代码改动上假报警，而在唯一真正让用户付出重新授信代价的改动上保持沉默。
这份锁是发布机检协议，不等同于宿主原生 `trusted_hash`，不能据此证明宿主已授信。

---

## 改动纪律：改注册面与改脚本不同批

`hook-trust.lock` 的变化标识受影响的注册声明；新增项须单独授信，旧声明不变则保留信任。
不要把新增一项误报成全体失信，也不要遗漏真正改变声明的条目。因此：

- **改 `hooks.json`（注册面）与改 hook 脚本（内容）不得进同一次发布**。
  升级序列固定两段：阶段 1 只换脚本（零失信，可放心做）；阶段 2 才改注册面。
- lock 变化的发布必须在 Release notes 里写明「本次升级需重新授信」，且授信指引**按入口分列**——
  CLI/TUI 走斜杠命令，桌面端走「设置 → 编码 → 钩子」的图形化管理面。只写前者会让桌面端用户找不到门。
- 改 `surface.py` 或 `src/aiteam/mcp/codex_hooks.py` 里的字段与时限，必须同批重新生成 `hooks.json` 与
  `hook-trust.lock`：`python3 scripts/check_codex_hook_surface.py --write`（I15/I17 对钉，漏一个即红）。

**「发布前先算失信清单」不再是人肉步骤**（0916）。`hook-trust.baseline.lock` 存的是**上一次发布的
注册面**，即用户手上已经授信的那一份；`scripts/check_codex_trust_drift.py`（机检 I17b）拿它跟当前锁
对账，把每个槽位判成四类之一：

| 判定 | 含义 | 要做的事 |
| --- | --- | --- |
| 保持授信 | 槽位与命令都没变 | 无 |
| 新增待授信 | 尾部新增槽位，宿主会主动询问 | 写进 Release notes 的授信清单 |
| 已摘除 | 槽位没了，宿主自然丢弃 | 无 |
| **槽位复用** | 同一槽位换了声明 | **机检直接红**，除非基线的 `retrust` 恰好声明了它 |

`retrust` 写的是本次发布有意改动、要用户重新授信的位置，一条一条列。没列而变了、列了却没变、命令形态的
那一套变了，都判红。它只对这一次发布有效，推进基线时清空。

旧版本的现场记录曾将槽位滑位描述为「原样继承前任授信」；这不是当前宿主的通用事实。
已核对官方源码提交 `0a2eb4696c26ac33204bcd255721ab30220a4774`：宿主对标准化的事件、matcher
和单个 handler 生成 TOML fingerprint；普通用户 hook 只有保存的 `trusted_hash` 与当前指纹相等才是
`Trusted`，不相等为 `Modified`，没有记录为 `Untrusted`
（[discovery.rs](https://github.com/openai/codex/blob/0a2eb4696c26ac33204bcd255721ab30220a4774/codex-rs/hooks/src/engine/discovery.rs#L765-L810)）。

槽位复用仍会改变稳定的注册位置与授信映射，本仓 **I17b 禁止槽位复用**的工程纪律不变。
I17 核对本次清单与本次锁；I17b 额外对照上次发布基线，阻止滑位和复用。该机检不替代宿主的原生授信判断。

发布时用 `python3 scripts/check_codex_trust_drift.py --advance` 推进基线（同时清空 `retrust`），并同批把
`released_version` 改成本次版本号。推进那一刻正是写 Release notes 授信指引的时刻——这是把两件事
绑在一起的唯一办法。

## 用户生命周期命令

使用安装好项目依赖的系统 Python，从源码 checkout 执行；`--api-url` 使用实际本机端口：

```bash
python3 scripts/codex_adapter.py install --api-url http://127.0.0.1:8000
python3 scripts/codex_adapter.py update    # 同步当前源码，沿用安装回执的模式与参数
python3 scripts/codex_adapter.py upgrade   # 检查工作区、快进拉取、安装 Python 包、update、status
python3 scripts/codex_adapter.py update --dry-run --json # 精确文件预览，不写入
python3 scripts/codex_adapter.py status    # 检查副本、注册、MCP路径、HTTP就绪与API更新状态
python3 scripts/codex_adapter.py start     # 可选：以前台方式启动API，已运行则复用
python3 scripts/codex_adapter.py uninstall # 只预览
python3 scripts/codex_adapter.py uninstall --apply
```

`install/update` 管理所选 Codex home 内的 `config.toml` 中 OS MCP 字段、`bin/aiteam-http-headers.py`、
`hooks.json` 和 `hooks/ai-team-os-observer/`，包含 `hook_core.py` 等全部运行依赖。
配置目录按 `--codex-home`、`CODEX_HOME`、`~/.codex` 的顺序选择。Codex 的按需启动回执默认放在该目录的
`ai-team-os/runtime`，可用 `--runtime-dir` 指定。下次建立 MCP 连接时，助手会在登记地址复用兼容的 API，
或按需启动同一数据库的服务。运行中的 API 会保留，终端退出也不会关闭它。

安装器保留已有模型/认证配置、其它 MCP、timeout、自定义 reader/project 参数与第三方 Hook 索引，
原位更新自己的声明，缺失的在事件尾部追加。配置与脚本先整体预检，写前备份，失败恢复原字节。发现用户修改过的
脚本或 helper 命令则停止覆盖。无元信息旧安装按随包发布的旧版摘要清单识别（带版本/SHA，支持无 `.git` ZIP）；本地发布 tag / origin/master 可补充历史识别。
未知来源或不同目录的旧注册需人工核对，不猜测迁移。新用户必须在 CLI/TUI 的钩子管理入口或
Desktop「设置 → 编码 → 钩子」审阅并授信；脚本内容更新不改变现有声明，新增声明需单独授信。

`status` 检测到 Codex 启动的服务对应的源码指纹变化时，会提示运行 `aiteam service restart` 并重连。旧记录或外部服务缺少指纹时，源码状态显示未知。可用 `aiteam service status` 核对运行版本与启动来源。服务需要更新代码时，待会话空闲后在原地址重启。`update` 或 `upgrade` 后重开 Codex 会话，以加载已安装的 hook 与 MCP 配置。

`start` 可以前台启动或复用登记地址上的兼容服务。完整按需安装要求 POSIX，已验证的平台为 macOS。

卸载撤下 OS 的全部注册，不移动第三方的授信槽位（见上文「顺序即信任锚」）。要退回不认识直接调用的旧版（1.19.0 及更早），
先用当前版本卸载，再安装旧版：旧安装器认不出这些条目，会在旁边再加一套命令，旧服务又答不了它们，每次工具调用
会多出两段 `Hook failed`。顺序已经反了的，用当前版本再卸载或再更新一次即可清掉。MCP 仅恢复仍等于安装值的字段；
用户新增/修改的配置和文件保留。卸载不停止 API，不删除 SQLite、会话、凭据或 Claude 文件。
`upgrade` 是显式升级入口。工作区干净时，依次执行 `git pull --ff-only`、用选定解释器运行
`install.py --package`、执行新源码中的 `update` 与 `status`。任一步失败即停止。
`upgrade` 不重启 API，`upgrade --dry-run` 只检查工作区并显示命令。`install` 和 `update` 本身不拉取或安装依赖。
升级只允许在回执 `repo_root` 指向的同一 Git 顶层目录执行，当前分支必须是 `master` 或回执已记录的
`source_branch`；旧回执未记录分支时只允许 `master`。缺少有效回执、不同源码树（包括另一 worktree）、
detached HEAD 或不允许的分支都会在拉取/安装前拒绝，并提示在回执安装树核对后运行的命令。
拉取结束、执行 pip 前会再次核对来源和分支；不会自动切分支，也没有绕过开关。

`update/upgrade/status` 默认沿用回执里的解释器、hooks-only 模式、API 地址与 runtime 目录；
API 地址不受当前进程的 `AITEAM_API_URL` 覆盖。旧回执没有模式字段时，以是否记录过 MCP 安装推断。
已有 stdio 用户首次可指定 `update --hooks-only`，只更新 Hook 并逐字节保留 MCP 配置；
`install --hooks-only` 和 `status --hooks-only` 同样可用。完整模式不会自动把 stdio 改为 HTTP。
显式 `--python`、`--api-url`、`--runtime-dir`、`--hooks-only/--no-hooks-only` 可覆盖默认选择，
但已有 MCP 地址或用户改过的 helper 不会被静默替换。

### 对话授权更新接口

`update --dry-run --json` 输出稳定 JSON：`targets` 逐项包含绝对 `path`、`action`（`create/write`）、
`before_sha256`、`after_sha256`、`summary`、可选来源 `source`；`baseline` 包含源码树、分支、提交、版本和
绑定全部相关文件及有效参数的 `state_sha256`；`options` 列出模式、解释器、地址与 runtime 目录。
预览不改安装时间，不创建备份或源码 `__pycache__`。只有实际字节变化的文件出现在写清单里。
安装回执 `.aiteam-codex-install.json` 的 `aiteam_version` 与预览 `baseline.version` 共用本次源码基线，
只来自目标树 `pyproject.toml` 的 `project.version`；未知时为空，不从当前已加载的 Python 包推断。
安装和更新都会将本次源码的包版本写入回执。共享 API 的兼容性由服务与客户端的接口代号决定。
同一回执的 `source_branch` 记录本次源码基线分支，供后续 `upgrade` 核对已确认的安装来源。
从分发清单退役的已安装文件转入 `retired_files`，`retired_sha256` 保留最后已知安装摘要，不用当前用户
改过的字节替代。后续更新继续保留这些记录，即使文件已不在；重新进入分发清单才移回 `files/sha256`。
普通更新和确认预览后的更新均不删除退役脚本、不删除或移动旧 handler；原 `hooks.json` 仍是注册声明
证据。预览会明确提醒另行核查这些残留，E13 继续读取退役记录和当前文件/声明，更新成功不等于已清理。

API 服务可加载 `scripts/codex_adapter.py` 并调用：

```python
preview_update(repo_root, codex_home, interpreter=None, *,
               api_url=None, runtime_dir=None, hooks_only=None) -> dict
apply_update(repo_root, codex_home, interpreter=None, *, expected_preview,
             api_url=None, runtime_dir=None, hooks_only=None) -> dict
```

普通 `install/update` 拒绝覆盖用户改过的脚本。E13 对话更新的预览会明确标注这些文件及覆盖警告，
并明确提示普通 `update` 仍会拒绝，需经确认预览的应用流程。
只有携带确切 `expected_preview` 的应用才允许覆盖预览里的修改。MCP helper 命令、地址的保护仍保留。
`apply_update` 重新计算完整预览；源文件、目标文件、基线或参数发生漂移即拒绝。通过后对每个被覆盖文件
创建 `.bak-aiteam-<UTC时间>`，执行完整事务并校验写后摘要，失败恢复原字节。返回与预览相同的文件清单，
每项增加实际 `backup` 路径（新文件为空）。CLI 等价入口为
`update --expected-preview <预览JSON文件> --json`，也接受 `--expected-preview -` 从 stdin 读取。

这个预览参数只防漂移；对话授权仍由 `config_change` 负责：用进程内 HMAC 和 10 分钟有效期绑定预览，
验证 `user_quote` 后调用完整事务接口，并用返回的备份路径落 `decision.user_config_write` 事件。
不要把一次更新拆成多个逐文件回调，也不要将预览 JSON 当成授权 token。

原生隔离验收覆盖 116 工具发现、实际 MCP 调用、更新后新会话重连及卸载后不再加载 OS MCP。
Hook 的完整副本和新 Python 子进程执行已验；宿主首次授信后的自动 Hook → API → Dashboard
观测链尚需另行验收，不能由 MCP 成功推定。

### 信道名字与未读提示

会话开口时会收到自己的当前信道名。用 `channel_identity(name="codex-review")` 改名，
用 `name=""` 回到系统默认名。用 `channel_who` 找到收件会话的当前名字，发信显式填写
自己的当前名字为 `sender`。查询自己整个收件箱用 `channel_unread(reader=...)`，参数传自己的当前名字。

`UserPromptSubmit` 的 `channel_unread_codex.py` 注册参数仍使用宿主标识 `leader-codex`。
服务端按 Hook 上报的会话识别收件箱。该参数也用于接续旧共享名的未读。
需要绑定项目时，注册命令的第二个参数是实际项目 ID。换成直接调用时，这两个参数搬进那条调用的
`reader` 与 `project_id`。已有注册随更新保留，信道改名无需重新授信。

收到开口提示时按提示读正文。收到同步 `PostToolUse` 的未读提醒时，用提示里的起始频道和
`wake_id` 续读至全部取完。按消息实际所属的每个频道调用一次 `channel_read_ack`，
沿用提醒里的会话名和项目 ID，时间取该频道实际读完的最后一条 `created_at`。
先补读更早或同时刻的未读。工具完成提醒与原生队列各有自己的回执，信道 ACK 只确认已读。

升级后，已运行的会话可继续使用旧工具说明中的 `task_id` 和 `reader`，下次开口会收到新版名字说明。
旧 `task_id` 非空时追加一个任务，空串撤掉全部任务。回到上一版时，已存的水位仍生效，按消息原先
点到的名字分别读和确认。再次升级后，回退期间发给任务名和共享名的消息仍可依原归属读完。

## 版本常量

`CODEX_MIN_VERSION` 与 `CODEX_KNOWN_UPPER_VERSION` 是**全仓唯一**的版本字面量落点。
上界是滚动值，每次实测即刷新；同机多核的版本跨度是快照不是常量，**不得写死**。
版本真值只认 `session_meta.cli_version` 与 `state_5.threads.cli_version` 两个来源，
**禁止**用宿主命令行的版本子命令回填（它报的是 PATH 上的独立二进制，不等于承载内核），
也禁止采信模型自报版本；来源不对即落降级码 `DEGRADED_VERSION_SOURCE_UNTRUSTED`。
I-CDX-R8 对这三件事各有一条静态断言。
