# AI Team OS Codex 窗口发现

这是 macOS 与 Linux 上可选安装的 VS Code 配套扩展。AI Team OS 发起查询时，扩展读取当前 VS Code 窗口的 `TabGroups`。这里的 `active` 表示该窗口所选编辑器组中的活动标签。关闭标签会使它在下次查询中消失。

从 AI Team OS 对应版本的 GitHub Release 附件下载 `codex-windows.vsix`，在 VS Code 扩展视图选择 **Install from VSIX...**，然后重新加载窗口。扩展启用后即可响应查询，禁用或卸载后关闭查询端点。

从源码打包需要 Python 3 和 Node.js 22 或更新版本。在仓库根目录运行以下命令可用发版同一入口生成并校验 VSIX。

```sh
python3 integrations/vscode-codex-windows/build_vsix.py "$(mktemp -d)/codex-windows.vsix"
```

## 查询范围

- `chatgpt.conversationEditor` 的本机 `openai-codex://route/local/<UUID>` 标签提供编辑器绑定的 UUID。所选标签切换时，`active` 随下一次查询更新。
- OpenAI 扩展可以在原有 Webview 内导航。原生标签没有这种导航的路由字段，因此 URI 提供的是编辑器绑定证据。AI Team OS 不凭这条证据向当前对话投递消息。
- 新建页计为线程未知。通用面板也用于设置和差异查看，仅计入 `unclassified_panels`。侧栏不属于 `TabGroups`，这里只有原生编辑器标签。远程窗口省略。项目匹配要求单根本地工作区。
- 工作区目录标为 `workspace`。当前线程、会话名和 Codex home 没有独立证明时留空。只有同项目已登记的初始 UUID 会作为 `tab_thread_id` 展示。扩展只读取标签类型、UUID、活动状态、标签编号和单根工作区目录，不读取可能含有消息的标签名称。

## 本机接口

启用的每个扩展宿主在 `/tmp/aiteam-vscode-<uid>/` 下监听一个 Unix socket，按需返回一份 JSON 快照。目录模式为 `0700`，端点模式为 `0600`。读取端校验所有者、内核提供的对端 PID、进程启动值和实例标识。支持使用同一个绝对目录 `AITEAM_VSCODE_SOCKET_DIR` 为扩展与 AI Team OS 显式指定隔离端点目录。

诊断按连接触发。快照不落盘。扩展包无运行时依赖。
