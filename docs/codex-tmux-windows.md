# 让 AI Team OS 识别指定 tmux 窗格里的 Codex 线程

这项接入默认关闭。开启后，AI Team OS 可以在查询窗口时读取该窗格的标题元数据，并尝试确认当前显示的线程。其他窗格的标题、屏幕内容和历史无需读取。目前在 macOS 上以 Codex CLI 0.177.3 和 tmux 3.7b 验证。

## 开启当前窗格

在这次 Codex 启动实际使用的 `config.toml` 中，设定下面的标题项。已有 `[tui]` 段时，在该段修改 `terminal_title`，避免重复声明。

```toml
[tui]
terminal_title = ["thread-id", "thread-title"]
```

在要参与的 tmux 窗格内运行：

```sh
tmux set-option -p -t "$TMUX_PANE" @aiteam_codex_presence 1
exec codex
```

用 `exec` 可以让 Codex 成为窗格本身对应的进程。若要显式使用独立模式，将最后一行改为 `exec codex --no-daemon`。配置文件中的标题设置也可用于默认的共享 daemon 模式。Codex 0.177.3 中，使用 `-c` 传入标题会改变普通启动的 daemon 选择，因此共享 daemon 用法需要把标题项放在该次启动实际读取的配置文件里。

标题正常时形如 `01a27091-1a79-7760-beb2-9ce92... | 01a27091-1a79-7760-beb2-9ce92b0251ef`。程序核对窗格 PID、Codex 进程的启动标记、完整 UUID 与原生标题前缀，并确认同一 Codex home 下只有一个实际持锁线程匹配该前缀。新建、恢复和切换后的标题按需重新读取。线程改为常规名称后，标题缺少完整 UUID，窗口会显示为暂不能确认。连接远端服务器的 Codex 和无法核实 PID、home 或 writer 的窗口也会显示为暂不能确认。

## 关闭

在一个仍可运行 tmux 命令的窗格里，指定目标窗格 ID，删除它的开关。以下以 `%7` 为例。

```sh
tmux set-option -p -u -t %7 @aiteam_codex_presence
```

下一次查询会停止读取该窗格的标题元数据。若希望同时恢复原来显示的终端标题，可以另行恢复 Codex 的标题配置。
