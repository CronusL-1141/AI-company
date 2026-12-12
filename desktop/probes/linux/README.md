# Linux 桌面原型探针

本目录验证登录用户服务、图形环境和终端开窗所依赖的条件。首装登录保活的设计默认值为开启。这里仅查询用户管理器和图形环境。

终端命令尾部固定为 `P open-session UUID`。这里的 `P` 是 `open_session_stub.py` 的绝对路径。替身打印参数、进程号、会话号和是否有 TTY，收到 `ping` 后返回带同一 UUID 的 `pong` 并退出。生产手动命令的入口是 `aiteam launch --manual UUID`。探针的手动命令只运行替身。

## 隔离用例

使用已安装 pytest 的系统 Python 3.12 从仓库根目录运行。

```sh
PYTHONPATH=src testlock run -- python3 -m pytest -q \
  tests/unit/desktop/test_b0_linux_plan.py \
  tests/unit/desktop/test_b0_linux_policy.py \
  tests/unit/desktop/test_b0_linux_unit_command.py \
  tests/unit/desktop/test_b0_linux_lifecycle.py
```

选择顺序为 `xdg-terminal-exec`、Debian 的 `x-terminal-emulator`、GNOME Terminal、Konsole、Xfce Terminal、Ptyxis、xterm。直接选择 xterm 要求 X11 可用。系统默认入口实际选中的后端仍应在原生桌面上验收。选择和参数构造与发出创建请求分开。发出创建请求后，连接超时或启动结果不明需要保留一次发起的状态。

进程用例用替身终端校验 argv，再停掉模拟 API 的整个 POSIX 进程组，通过管道发送 `ping`。预期在 API 退出后收到同一 UUID 的 `pong`。它验证直接启动的进程组隔离。systemd 停止服务时还会处理整个控制组，需要单独验证临时服务。

`systemd-run --user --collect --service-type=exec` 对应独立的临时服务。用户管理器启动的程序默认继承管理器环境。此探针用 `env -i` 重新传入白名单，并为 systemd 249 将 argv 内的每个字面量 `$` 写成 `$$`。systemd 254 起支持关闭这一展开。若命令先启动 env，Type=exec 的成功回执只覆盖 env 的执行。以 P 回执核对实际到达。 [systemd-run 手册](https://www.freedesktop.org/software/systemd/man/latest/systemd-run.html) · [systemd.exec 手册](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html)

## 原生桌面补验

在已经启动的隔离 Linux 登录会话中运行。基础命令需要系统 Python 3.12、`busctl` 和 `systemd-run`。X11 查询用 `xdpyinfo`，Wayland 查询用 `wayland-info`。它们只查询当前可用的本地显示，输出仅记录是否成功。安装版 `xdg-terminal-exec` 已确认支持 `--print-id` 时加同名后缀的探针开关 `--xdg-print-id`。探测缓存放临时目录。 [busctl 手册](https://www.freedesktop.org/software/systemd/man/latest/busctl.html) · [xdg-terminal-exec 手册](https://manpages.ubuntu.com/manpages/resolute/man1/xdg-terminal-exec.1.html) · [Wayland 客户端接口](https://wayland.freedesktop.org/docs/html/apb.html)

```sh
PYTHONPATH=src python3 -m desktop.probes.linux.tools_probe --isolated-lab
PYTHONPATH=src python3 -m desktop.probes.linux.tools_probe --isolated-lab --managed-api --headless-api
```

1. 在无图形登录和图形登录后各查询一次。记录 systemd 版本、用户管理器是否可读、X11 与 Wayland 各自是否可用以及选择结果。分别覆盖无管理器的受托管 API、只从管理器获得显示信息、只从 API 获得显示信息和两边都无显示。管理器可读的结果需要与临时服务创建结果核对。
2. 在 X11 与 Wayland 各执行一次选中的终端 argv。P 放在含空格、中文、单引号和字面量 `$` 的路径中。核对终端窗口、TTY 和固定两参数。强制走每种候选时切换隔离环境中的安装组合，另测两种系统选择入口实际选中的后端。记录终端是否抢占焦点。无候选时执行探针给出的一行替身命令。
3. 用仅执行一次终端创建的模拟 API 活动单元复验 B0 用户服务边界。由这个模拟 API 单元使用 `launch_plan.transient_command` 发出创建请求。为 API 和终端单元各用独有的探针名，通过 `systemctl --user show --property=ControlGroup` 确认两单元的控制组不同。从旁边的终端停止本次模拟 API 单元，再在 P 所在窗口输入 `ping`。以窗口仍可交互、UUID 一致的 `pong` 作为通过证据。只清理本次探针单元和临时文件。 [systemd 控制组停止范围](https://www.freedesktop.org/software/systemd/man/latest/systemd.kill.html)
4. 至少覆盖 Debian 系 X11、Fedora 系 Wayland。没有图形会话的容器可以验证手动选择和可用的用户管理器。可见窗口、终端实际参数转交、系统终端的 D-Bus 复用行为，以及真实 systemd 控制组独立性分别记录。

