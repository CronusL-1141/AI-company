# 本机服务

从源码运行以下命令时，在仓库根目录设置 `PYTHONPATH=src`，把 `aiteam` 换成 `python3 -m aiteam` 也可以。先用 `aiteam paths` 核对数据位置。

| 操作 | 结果 |
|---|---|
| `aiteam service status` | 只读查看状态、地址、进程、数据库、启动来源、运行版本、构建与管理方式。 |
| `aiteam service start` | 解除主动暂停。复用当前可用的服务，或使用登记的来源在原地址启动。 |
| `aiteam service stop` | 检查当前工作和进程归属。确认旧进程退出、端口释放后，保留暂停状态。后续连接不会自动重开。 |
| `aiteam service restart` | 先预检安装来源，检查工作中的成员，确认原进程和监听端口。退出后在同一地址恢复。已暂停时先执行 `start`。 |
| `aiteam up --api-port 8000` | 在当前终端运行。只有同库原服务已停止时，才允许显式选择另一个可用端口。 |

前四条命令支持 `--json`。先看 `ok` 和 `state`。状态查询成功时，服务可能仍是 `stopped` 或 `paused`。操作失败返回非零退出码。关闭窗口、断开 MCP 或退出某个 CLI 不会主动停止共享 API。

## 登录保活

桌面版首次成为这份库的启动来源时，默认请求当前用户的登录保活。已有关闭选择会保留。用户选择按需启动时，不创建系统登录项。桌面版使用自己的固定程序 `aiteam-host resident` 在前台运行 API。macOS 用独立的 LaunchAgent，Linux 用 `systemd --user` 服务，Windows 用当前用户的交互式登录任务。Windows 不设运行时限，电池供电时仍可工作，失败每隔一分钟重试一次，最多三次。

| 操作 | 结果 |
|---|---|
| `aiteam-app service resident status --json` | 分别查看保活选择、暂停状态、系统登记和就绪状态。只登记成功时，服务仍可能已停止。 |
| `aiteam-app service resident on` | 桌面版是启动来源时，可登记并启用登录保活。原服务已主动暂停时，先保存选择，启动后才运行。 |
| `aiteam-app service resident off` | 撤销本安装登记。服务原来正在运行时，按需模式接手原地址。已暂停时继续暂停。 |
| `aiteam-app service stop` | 暂时撤销系统登记，保留登录选择。连接请求、重新登录和打开主窗口都不会自行恢复。 |
| `aiteam-app service start` | 在原数据库、原地址按保存的选择恢复。 |

系统登记与本机回执不符时先检查当前用户的设置。旧服务由其他管理器负责，或无法核实旧进程和监听时，程序会保留原状。更改登录保活与重启均会检查当前工作。设置页和 HTTP MCP 跨重启只能先返回接手回执，需重新连接核对实际结果。

## 连接的选择

桌面版、CLI、stdio MCP、Codex HTTP helper、迁移和中心节点共用 `aiteam.runtime`。HTTP MCP 要求启用 Streamable HTTP，按每个连接的工作目录确定项目。已有服务即使版本不同，接口兼容时仍可连接。一般按需连接仅在同一份安装已更新、该服务按需启动且没有会话在工作时，才会换用同一安装的新代码。

打开桌面版时，先检查这份库的旧启动入口，再看该库登记的启动来源。

| 所选数据库的情况 | 桌面版的处理 |
|---|---|
| 还能从旧入口启动这份库 | 只连接已有服务。1.19.0 之前的入口会按旧规则启动服务，先按提示更新对应安装。 |
| 已登记其他新版来源 | 服务可用时直接连接。按需服务已停时，用登记的安装启动。登录保活或 center 托管的服务交给原管理器，主动暂停的服务等待用户恢复。 |
| 发现启用的新版宿主能为这份库启动服务，但还未登记来源 | 只连接已有服务。打开一次提示中的宿主来登记来源，或显式切换到桌面版。 |
| 没有登记，也没有可启动的其他来源，或原登记来源已卸载且已无旧入口 | 桌面版登记为启动来源。首次默认开启登录保活，保留已有关闭选择。 |

- 显式设置 `AITEAM_API_URL` 的 stdio 只连接指定服务。要管理本机服务，请先核实目标，再在没有该覆盖的终端里操作。
- `AITEAM_DB_PATH` 指定文件。相对路径在启动器原来的工作目录解析，子进程换目录后仍使用同一个数据库。Claude 和 Codex 的配置根独立选择。
- 已登记的端口或固定的 HTTP MCP 地址被占用，保留地址并提示冲突。首次按需启动且没有登记地址时，只有确认端口上的程序与服务无关，才可选择空闲回环端口。
- 旧前台服务可通过已打开的数据库和监听端口核对。多个硬链接无法定位到原有登记时，显示数据库路径并拒绝重复启动。迁移前先退出会自动换版的旧启动器。
- 中心节点由原来的 LaunchAgent 管理。需要修改或撤销时使用 `scripts/install_center_launchd.py`。老版登记的自定端口也会参与地址选择。已处于迁移时，普通入口不会改变服务。

## 失败后怎么处理

| 状态或原因 | 处理方式 |
|---|---|
| `paused` | 主动启动后恢复连接。 |
| 接口不兼容 | 按提示更新所指的安装。也可在核对后显式切换启动来源。 |
| `db_mismatch`、`address_conflict` | 比较实际数据库和服务地址，检查是否还有旧安装或另一份配置。不要在另一端口重复启动。 |
| `port_occupied` | 保持原地址。确认原端口上的程序用途，处理占用后再试。 |
| `ownership_unknown`、`ownership_unverified` | 无法确认数据库、进程或唯一监听。开发热重载有父子多个进程时，从原终端停止。 |
| `capability_missing` | 服务可达但缺少本次连接需要的功能。检查所选安装的 MCP 依赖或 Dashboard 资源。 |
| `busy_agents` | 等当前工作结束后重试。 |
| 启动超时或服务无应答 | 先查 `aiteam service status`，再检查数据目录的 `api-stderr.log` 或 Codex 运行目录的 `api.log`。持续无应答时，从终端运行 `aiteam service restart`。 |

从 HTTP MCP 调用 `os_restart_api`，收到“已开始重启”表示一次性本机进程已接手。需要在原地址重新连接，确认新进程、版本和业务记录。stdio 入口则等待恢复并返回结果。仅做预检可传 `dry_run=true`。Codex 旧 helper 的 `stop` 只释放它自己启动并核实的进程。需要暂停所有按需入口时使用 `aiteam service stop`。

## 本地记录与验证

操作系统维护启动锁和服务锁。持锁进程退出后，锁自动释放。数据库目录中的锁文件会保留。`api-runtime.json` 按库保存地址、管理方式和暂停状态，`provider` 是唯一的启动来源登记。宿主配置和桌面程序的安装记录可帮助找出其他可启动的入口。记录中的 PID 不能单独作为停止依据。旧客户端沿用已有的 `api_port.txt` 和兼容 PID 文件。同一数据目录下的 `api_port.owner` 记录这份地址对应的数据库，避免原服务暂停后另一份库接收旧 Hook 的写入。

新版 stdio 在已核实的本机请求上附带数据库路径。端口被另一份新版 API 复用时，服务会拒绝发往旧数据库的请求。旧版服务无法执行这项检查，切换来源后应重新连接并运行 `os_health_check`。

下列用例在隔离目录和随机回环端口上运行。混合启动会实际打开临时 SQLite 数据库，并将不同入口看到的服务 PID 与持库进程交叉核对。

```sh
PYTHONPATH=src testlock run -- python3 -m pytest tests/unit/test_runtime_coordination.py tests/unit/test_runtime_lifecycle.py tests/unit/test_runtime_database_header.py
PYTHONPATH=src testlock run -- python3 -m pytest tests/integration/test_desktop_runtime.py tests/integration/test_codex_runtime.py
PYTHONPATH=src testlock run -- python3 -m pytest tests/integration/test_config_dir_relocation.py
PYTHONPATH=src testlock run -- python3 -m pytest tests/unit/desktop/test_login_service.py tests/unit/desktop/test_resident_manager.py
```

这些运行时验收不安装登录项，不开真实宿主会话。原生桌面系统、发布包、宿主初次安装与升级仍需分别验收。

设置 `AITEAM_TEST_DESKTOP_PAYLOAD` 后，`tests/integration/test_packaged_desktop.py` 在临时用户目录安装并验证业务读写。POSIX 用例在测试进程里替代系统管理器，运行真实的包内前台服务，检查重启、主动暂停和恢复后原任务能否在同一端口读回。Windows 登录任务的进程树及系统登录行为要在 Windows 现场另验。
