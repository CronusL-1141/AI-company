# 安装原子切换与安装器写删收口（设计）

任务 a5d5709a。状态：维护者 2026-11-30 已拍板，第 7 节九项全部按推荐（任务 memo 45d97876），第 4 节 S2、S4、S6、S8 随之上墙。施工已完成，偏差见第 9 节；合入前审查返修见 9.4，第三轮净简化见 9.5。基线：master 7ddd9ae2，文中「文件:行」均指这一提交。日期按本机时间，2026-11-30。

## 1 一页结论

**问题**。hook 副本现在是逐个文件就地覆盖的。覆盖进行到一半时，别的会话照常触发 hook，于是同一个进程里可能入口是新的、支持模块是旧的，同一个目录里也可能一部分入口新、一部分旧。任务 96b711b2 规格 v5 的交叉审查给出 4 条阻断，其中 3 条是这种混装；模板改版也多次卡在同一个窗口。维护者 2026-11-29 裁定（memo ddd2c2ec）：安装改为原子切换，不再在各任务规格里为新旧混用写兼容规则。

**推荐方案**（第 3 节选项 D）。每个受管的 hook 目录（各 Claude Code 配置目录的主链、Codex home 的 observer 目录）改成三样东西：

1. `versions/<版本号>-<内容摘要>/`：一整套 hook 文件的副本，写完校验后不再改；
2. `CURRENT`：一行文本，写着当前版本目录的名字，用一次原子替换切换；
3. 入口桩：注册命令指向的那些文件名原地保留，内容换成同一份很小的桩。桩启动时读一次 `CURRENT`，把自己绑定到那个版本目录的真实路径，然后在本进程里执行该目录下的同名入口。入口此后加载的兄弟模块全部来自这个目录。

这样做的结果：

- 一个 hook 进程从启动到退出只会加载一个版本目录里的文件；切换是一次小文件替换，Windows 上同样成立。
- `settings.json` 与 Codex `hooks.json` 里的注册命令一个字都不变。Codex 的授信按命令串计算、不含脚本内容，因此迁移和以后的每次更新都不需要重新授信。
- Claude Code 的 11 个注册入口（含哈希冻结的 `send_event.py`）不用改一个字节（已用原型验证，见 2.6）。
- 旧版本目录保留一份，回退是把 `CURRENT` 写回去。
- 文件都是副本，受管目录里没有 OS 自己放的链接，`managed_paths` 的规则不用开例外。

**写删收口**。安装器、卸载器、`auto_install`、`uninstall_main_chain`、`codex_runtime` 与 `hook_core.write_chain_owner` 的全部写删改经 `managed_paths`（第 3.9 节逐点映射）。I37 豁免表里标 a5d5709a 的 6 行全部删除。

**取证中发现的两处现状缺陷**（均在临时配置目录里复现）：

- `settings.json` 不是合法 JSON（多一个逗号、带注释）时，`register_hooks` 把它当成空对象再写回，文件只剩 `hooks` 一个键，用户的权限与模型设置丢失（`install.py:416`、`install.py:438`）。
- 命令文件是用户的符号链接时，`copy_commands` 写穿链接，改掉链接指向的用户文件（`install.py:592`）。

两处都由本设计按动作表消除：读不出的不写并点名，链接处不写并点名。

**原子切换不覆盖的范围**（剩余风险，见第 8 节）：切换那一刻已经在跑的旧 hook 进程；从平铺布局迁到新布局的那一次；已在内存里的 API 进程与新 hook 的版本差；配置目录与 Codex home 之间的先后。

## 2 现状与证据

### 2.1 各安装形态在哪里、怎么写

| 形态 | hook 副本位置 | 注册 | 怎么写 | 出处 |
|---|---|---|---|---|
| 源码安装（`install.py`，更新经 `scripts/update.py` 调同一批函数） | `<配置目录>/hooks/ai-team-os/`，平铺 | `<配置目录>/settings.json`，命令形如 `"<解释器>" "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/hooks/ai-team-os/<脚本>" [参数]` | 逐文件 `shutil.copy2`，先入口后支持模块；`settings.json` 整文件 `write_text`；随后写 `.chain-owner.json` | `install.py:340-363`（顺序在 347，拷贝在 350）、`install.py:400-446`、`hook_core.py:326-344` |
| marketplace 插件 | `<配置目录>/plugins/cache/<市场>/<插件>/<版本>/hooks/`，由 Claude Code 管理 | 插件自带 `hooks/hooks.json`，命令用 `${CLAUDE_PLUGIN_ROOT}` | Claude Code 拷贝；`auto_install._self_heal_interpreter` 再就地改写缓存里的 `hooks.json` 与 `.mcp.json`（普通 `open(..., "w")`） | `plugin/hooks/hooks.json`、`plugin/hooks/auto_install.py:35-88` |
| 插件自愈出的主链 | 与源码安装同一个 `hooks/ai-team-os/` | 同一个 `settings.json` | `auto_install._sync_main_chain`：`glob("*.py")` 逐个 `copy2`，再整文件写 `settings.json`；归属记为 `plugin` | `plugin/hooks/auto_install.py:307-461`（拷贝在 350，写入在 457） |
| Codex 适配器 | `<Codex home>/hooks/ai-team-os-observer/`，平铺；回执 `.aiteam-codex-install.json` | `<Codex home>/hooks.json`，绝对路径命令；`config.toml` 里的 MCP 配置与 `bin/` 下的 helper | 一个事务：先整批判定，再逐文件原子写，失败按原字节恢复；每个被覆盖的文件留一份 `.bak-aiteam-<时间>` | `scripts/codex_adapter.py:612-769` |
| 多配置目录 | 每个配置目录各有一条主链与一份归属记录 | 各自的 `settings.json` | `--config-dir` 一次装一个；数据目录全机共用 | `install.py:65-85`；维护者开发机上四个配置目录的归属记录都指向同一个检出，11-30 的四次更新在安装登记里先后相差 2 秒 |
| E11 对话授权的替换 | 同主链 | 不动 | API 进程里逐文件 `managed_paths.copy_file` | `src/aiteam/services/config_change.py:234` |
| 技能、命令、模板、`loop.md` | `<配置目录>/skills/<名>/`、`commands/*.md`、`agents/*.md`、`loop.md`：Claude Code 按固定路径发现 | 无 | 模板已经走账本与 `managed_paths`；技能 `copytree` 合并，命令 `copy2`，`loop.md` `write_text` | `install.py:449-497`、`install.py:524-632` |

同一条主链有三个互不知情的写入者：`install.py`、`auto_install`、E11 替换。三者没有共同的锁，也没有共同的「这一套是否完整」的判据。

### 2.2 混装窗口

| # | 窗口 | 成因 | 出处 |
|---|---|---|---|
| W1 | 进程内：入口是新的，支持模块是旧的（或反过来） | 入口用 `os.path.dirname(os.path.abspath(__file__))` 找兄弟模块，按路径懒加载；拷贝逐个文件进行，先入口后支持模块 | `plugin/hooks/send_event.py:18-41`（各入口同写法）；`install.py:347` |
| W2 | 目录内：一部分入口新、一部分旧 | 十几个文件依次拷贝（源码主链 11 个入口加 5 个支持模块），期间其他会话照常触发 | `install.py:340-363`、`auto_install.py:345-352` |
| W3 | 入口把另一个入口当模块加载 | `channel_unread.py` 懒加载同目录的 `session_bootstrap.py` | `plugin/hooks/channel_unread.py:293` |
| W4 | 平铺目录从不清点：不再分发的文件一直留着 | 只按名单拷贝与删除退役名单 | 维护者开发机的源码主链里留着一份两个月前的 `auto_install.py`，源码安装并不分发它 |
| W5 | 插件覆盖源码主链 | 包版本落后于插件版本时，`_sync_and_check` 先调 `_sync_main_chain` 拷贝，之后才判断主链是否归源码安装 | `auto_install.py:532-533`（读代码所得，未复现） |
| W6 | 注册指向的脚本不存在 | 卸载先删目录后改 `settings.json`；退役脚本的副本在注册撤掉之前就被删 | `scripts/uninstall.py` 的 `main`（先 `remove_hooks_dir` 后 `remove_hooks_from_settings`）、`install.py:355-359` |
| W7 | 新 hook 配旧模板、旧技能（或反过来） | hook 与固定路径资产分步写，中间没有定义谁先谁后 | `install.py` 的 `main` 第 7、8 步 |
| W8 | 配置目录之间、CC 与 Codex 之间新旧并存，却共用一个数据目录 | 每个根各自更新 | 2.1 多配置目录行 |

96b711b2 规格 v5 审查里的三条混装阻断（旧 `PreCompact` 未立标、旧 `resume` 先清掉记录、旧清扫仍可触发）都属于 W2：同一个配置目录里，不同入口处在不同版本，对同一份数据目录状态各做各的。

W6 的后果比「少一次观测」重：解释器打不开脚本时退出码是 2（本机实测），而 Claude Code 把退出码 2 当作阻断。官方文档只对 `Stop`、`SubagentStop`、`TaskCompleted`、`TeammateIdle` 和插件的 `UserPromptSubmit` 把「找不到脚本」降为非阻断；`PreToolUse` 不在其列，等于每次工具调用都被拦（<https://code.claude.com/docs/en/hooks.md>，Exit code 2 一节）。

### 2.3 写删与总则不符之处

总则（`docs/agent-templates-v2-design.md` §10.4 B）：读可以跟随链接，写和删永远不跟随；状态只由 `managed_paths.inspect` 与 `copy_state` 判定，各入口只照动作表映射。下列位置各自直接碰文件系统，I37 目前以豁免放行（`scripts/check_single_judge.py:105-116`）：

| 位置 | 现状 | 与总则的差别 |
|---|---|---|
| `install.py` `copy_hook_scripts`、`copy_commands` | `copy2` | 写穿链接（已复现）；不判归属，一律覆盖 |
| `install.py` `copy_skills` | `copytree(dirs_exist_ok=True)` | 写穿链接；技能里删掉的文件永远留在已装目录 |
| `install.py` `register_hooks` | `_read_json` 读不出就当空对象，`write_text` 整文件写回 | 读不出的文件被覆盖（已复现）；非原子；写穿链接 |
| `install.py` `install_loop_md` | 首行哨兵判归属，`write_text` | 留着哨兵行的用户改动会被覆盖；写穿链接 |
| `install.py` `_write_global_mcp`、`_write_project_mcp_json` | `write_text` | 非原子；`.mcp.json` 兜底是整文件覆盖，不合并已有内容 |
| `scripts/uninstall.py` `remove_hooks_dir`、`remove_skills` | `rmtree` 整个目录 | 连用户放在同目录里的文件一起删 |
| `scripts/uninstall.py` `remove_commands`、`remove_loop_md` | `unlink` | 命令是用户链接时把链接删掉 |
| `scripts/uninstall.py` `remove_hooks_from_settings`、`remove_mcp_from_claude_json` | `write_text` | 非原子；写穿链接 |
| `auto_install.py` `_sync_main_chain`、`_self_heal_interpreter` | `copy2`、`write_text`、`open(..., "w")` | 写穿链接；`settings.json` 读不出时同样被覆盖；改写插件缓存里的清单非原子 |
| `*hooks/uninstall_main_chain.py` | 自带一套 `is_symlink` 判定、`copy2` 备份、`rmtree` | 第二个判定者；只看目录本身是不是链接，不看其下各级 |
| `scripts/codex_runtime.py` | 自带 `directory()`：路径上任何一级（含根以上）是链接都拒绝；自带临时文件加 `os.replace` | 第二套链接规则，比总则严（根是链接也拒绝） |
| `*hooks/hook_core.py` `write_chain_owner` | 经 `_write_json_atomic` 往配置目录写 | 路径段在运行期只解析，这是其中唯一往配置目录写的函数 |

### 2.4 Claude Code 怎么解析 hook 命令与插件目录

取自官方文档（2026-11-30 抓取），并在本机 2.1.333 上核对了插件缓存的实际布局。

| 问题 | 结论 | 来源 |
|---|---|---|
| `settings.json` 改了，运行中的会话用不用新命令 | 用。Claude Code 监视 settings 文件并重新加载，`hooks` 在其列；文档写的是「通常会自动生效」，没有保证每次事件前都重读 | <https://code.claude.com/docs/en/settings.md>（When edits take effect）；<https://code.claude.com/docs/en/hooks.md> |
| 命令怎么执行 | 不带 `args` 时整串交给 `sh -c`（Windows 是 Git Bash），变量由 shell 展开；Claude Code 自己会不会先解析符号链接，文档没有说 | hooks.md |
| 插件目录是否按版本分目录 | 是：`cache/<市场>/<插件>/<版本>/`，`${CLAUDE_PLUGIN_ROOT}` 在会话加载插件时绑定到这个绝对路径；插件中途更新后，会话继续用旧路径，直到 `/reload-plugins` 或新开会话 | <https://code.claude.com/docs/en/plugins/loading.md> |
| 旧版本目录何时删 | 更新或卸载时在旧目录里写 `.orphaned_at`，14 天后由后台清理删除；本机在用的版本目录下还有按进程号登记的 `.in_use/` 标记（文档未写） | loading.md；本机插件缓存 |
| 配置目录环境变量 | `CLAUDE_CONFIG_DIR` 整体搬走 settings、会话与插件；`installed_plugins.json` 里的 `installPath` 是绝对路径，整体拷贝配置目录后会悬空 | <https://code.claude.com/docs/en/env-vars.md>；本机一个拷贝出来的配置目录 |

由此得出两点：插件自己的 hook 副本已经由宿主做了「版本目录加加载时绑定」，本设计不碰它；主链与 Codex observer 目录没有这层保护，是本设计要补的。

### 2.5 Codex 的授信模型

Codex 按（清单路径、事件、组序号、handler 序号）登记授信，哈希的是命令串与超时，**不含脚本内容**：`plugin/harness/codex/hook-trust.lock` 头部写明 `excludes: hook script contents (replacing a script body costs no trust)`，`plugin/harness/codex/surface.py:17-20` 说明组顺序是授信锚点。所以命令串一变就要用户重新授信，脚本内容变不需要。这一条直接排除了「命令里写版本路径」的做法。

### 2.6 入口桩原型（设计验证，不是产品代码）

在临时目录里搭了「根目录放桩、`versions/<名>/` 放整套 `plugin/hooks/*.py`、`CURRENT` 一行」的结构，用桩执行冻结的 `send_event.py`（字节未动）：

- 进程退出时列出已加载模块的文件位置，`hook_core`、`hook_delivery` 都来自版本目录的真实路径；
- 25 次取中位数，直接执行 43.1 ms，经桩执行 44.2 ms，多 1.1 ms，在测量噪声之内。

### 2.7 外部做法对照

| 做法 | 谁在用 | 要点 | 与本题的关系 |
|---|---|---|---|
| 版本目录加 `current` 符号链接，原子换链接 | Nix profile（<https://nixos.org/manual/nix/stable/package-management/profiles.html>）、Capistrano（<https://capistranorb.com/documentation/getting-started/structure/>） | 切换是一次 rename；回退是指回上一代 | 选项 B。它们的受管目录完全归工具所有，没有「用户的链接不能碰」这条规则 |
| 稳定入口加运行时解析版本 | pyenv 的 shim（<https://github.com/pyenv/pyenv#understanding-shims>）、rustup 的代理可执行文件 | 入口路径永远不变，每次执行时才决定用哪个版本 | 选项 D 的桩是同一思路，但在进程内执行，不多起一个解释器 |
| 版本目录加注册表里记绝对路径，旧目录延迟清理 | Claude Code 插件缓存（2.4） | 加载时绑定；14 天宽限；在用标记 | 选项 C。宿主自己知道哪些会话还在用，外部安装器不知道 |
| 目录原子交换 | Linux `renameat2(RENAME_EXCHANGE)`（<https://man7.org/linux/man-pages/man2/rename.2.html>）、macOS `renamex_np(RENAME_SWAP)`（`man 2 rename`） | 两个目录名一次系统调用互换 | 选项 A。Python 标准库没有封装，Windows 没有等价调用 |

## 3 方案

### 3.1 选项比较

| | A 目录改名交换 | B 指针链接 | C settings 里写版本路径 | D 指针文件加入口桩（推荐） |
|---|---|---|---|---|
| 切换动作 | 新目录写好后与旧目录互换名字 | `current` 链接指向新版本目录 | 重写 `settings.json`（Codex 是 `hooks.json`），命令里带版本目录 | 重写一行文本 `CURRENT` |
| 切换的原子性 | macOS、Linux 有原子交换，要经 ctypes；Windows 只能两次改名，中间路径不存在，hook 以退出码 2 失败 | POSIX 原子；Windows 建符号链接要开发者模式或管理员权限 | 每个根一次文件替换，原子 | 每个根一次文件替换，原子，三个平台一样 |
| 进程内不混用 | 做不到：路径字符串前后一样，已启动的进程懒加载兄弟模块会读到新目录 | 要每个入口启动时解析自己的真实路径，改全部入口与副本，包括哈希冻结的 `send_event.py`；解释器打开入口与入口解析路径之间仍有空隙 | 天然成立 | 成立：桩先读指针、再按真实路径执行入口，整个进程只有这一次解析 |
| 注册是否变化 | 不变 | 变一次（路径多一段） | 每次更新都变 | 不变 |
| Codex 授信 | 不受影响 | 重新授信一次 | **每次更新都要重新授信** | 不受影响 |
| `settings.json` 是用户链接时 | 可更新 | 首次不能写注册 | **每次都不能更新**（按总则不写链接处） | 可更新；只有首次注册与注册面变化时需要用户手动贴 |
| 没重载到新注册的旧会话 | 不涉及 | 不涉及 | 继续指向旧目录；旧目录一清就是退出码 2，`PreToolUse` 全拦 | 不涉及，命令没变 |
| 回退 | 再交换一次 | 链接指回 | 把注册改回（Codex 再授信一次） | `CURRENT` 写回上一版 |
| 与「hook 是副本不是软链」 | 是副本 | 文件是副本，但 OS 在受管根下放了自己的链接；`managed_paths` 会把 `current/` 下的一切判成用户的，要给自己开例外，一条规则变两条 | 是副本 | 是副本，受管目录里没有 OS 的链接，规则不动 |
| 入口脚本改动 | 无 | 全部入口 | 无 | 无（桩是新增的一个文件） |
| 主要代价 | 满足不了维护者要求的锁定 | 例外规则；Windows；改冻结文件 | Codex 反复授信；旧会话被拦 | 多一层间接；已装入口的字节不再等于仓库入口，所有比对方要改口径（3.10） |

A 不满足「同一进程不混用」。C 在 Codex 上不可用，并且会把「旧目录清理」变成拦截工具调用的风险。B 可行，但要给刚收口的链接规则开例外，还要动冻结入口。D 把混装面从「二十多个文件两两之间」缩到「桩与一行指针」这一处固定契约上。

### 3.2 推荐：D。磁盘形状

Claude Code 主链（每个配置目录一份）：

```
<配置目录>/hooks/ai-team-os/
  CURRENT                       一行：当前版本目录名
  .chain-owner.json             installed_by、baseline、version、installed_at，新增 previous
  send_event.py                 入口桩（所有入口同字节）
  session_bootstrap.py          入口桩
  ...                           每个注册的入口各一份桩
  versions/
    1.18.0-3fa2c41b9d07/        当前
      .manifest.json            这个目录的回执：schema、id、version、files{文件名: sha256}
      send_event.py             真入口
      hook_core.py  user_notice.py  managed_paths.py  ...   支持模块只在这里
    1.17.1-8c1e55a0b2f4/        上一版
```

Codex observer 目录同形：`<Codex home>/hooks/ai-team-os-observer/` 下放 `CURRENT`、桩、`versions/`，回执 `.aiteam-codex-install.json` 仍在根上。

要点：

- **版本目录名** `<包版本>-<12 位摘要>`，摘要取自这一套文件的（文件名，sha256）排序后的整体。开发机上版本号不变而内容变了，会得到不同的目录；内容相同则是同一个目录，重装是空操作。
- **版本目录写完不再改**。`.manifest.json` 先写，声明这一套应有的字节；随后逐个文件原子写入并落盘；切换前按 manifest 逐个复核。manifest 同时是这个目录的归属证明（回执规则：`owned` 就是它记下的那一个摘要）。
- **根上只有桩**，没有支持模块。任何从根目录按名字加载兄弟模块的写法都会加载不到，而不是加载到另一个版本。
- **`CURRENT` 是当前版本的唯一真相**。`.chain-owner.json` 的 `previous` 只供回退用，先于 `CURRENT` 写入；两次写之间中断，重跑即收敛（3.5）。

### 3.3 入口桩的契约

桩是整个设计里唯一跨版本共用的代码，契约固定，字节进 `scripts/hook_entry_freeze.json` 冻结（加法）。

1. 解析自己所在目录的真实路径（配置目录本身是链接时在这里解析一次，此后不受链接改指影响）。
2. 读同目录的 `CURRENT`（至多 200 字节，一行，字符限于字母、数字、点、下划线、连字符，不得是 `.` 或 `..`）。
3. 目标是 `versions/<CURRENT>/<自己的文件名>`。读入并编译（不继承桩自己的 `__future__` 设置）。
4. 把 `__file__`、`sys.argv[0]` 指向目标的真实路径，`sys.path[0]` 指向版本目录，然后在自己的全局命名空间里执行。`__name__` 不变，所以入口里的 `if __name__ == "__main__"` 照常成立。

第 4 步是「锁定」的全部实现：入口此后无论用 `dirname(abspath(__file__))` 按路径加载（CC 各入口），还是直接 `import hook_core`（`plugin/harness/codex/hooks/codex_completion_delivery.py:17`），拿到的都是这个版本目录里的文件。

失败时的行为（待拍板 D2）：

| 情形 | 推荐 |
|---|---|
| 版本目录在，里面没有这个入口名（新入口的桩先于切换写入；退役入口的注册尚未被重载掉） | 不输出，退出 0 |
| `CURRENT` 读不出、内容不合规、所指目录不存在 | stderr 一行（写明哪个目录、运行哪条命令修复），退出 1 |

任何情况下都不以退出码 2 结束，也不出现「解释器打不开脚本」。

桩不解析 JSON、不读回执、不关心归属。以后要改桩，只能在保持 `CURRENT` 格式不变的前提下改，并且桩的每个历史版本摘要都记在版本库模块里（桩的归属用账本规则：`owned` 是历史上发过的全部桩摘要）。

### 3.4 版本库模块（新增，一个文件）

职责只有一件：管理一个受管 hook 目录里的版本目录、指针与桩。它是三处写入者（安装器、`auto_install`、E11 替换）与 Codex 适配器共用的唯一实现，自己不出现任何文件系统原语，全部经 `managed_paths`。只用标准库。

接口形状（名字由施工定）：

| 函数 | 输入 | 输出 | 说明 |
|---|---|---|---|
| `plan` | 受管根、链目录、这一版的文件集（文件名到字节）、入口名单、版本号、期望归属 | 计划：版本目录名；每个目标的状态与动作；拒绝原因 | 只读。链目录或其上一级在链接处、归属与期望不符（例如插件要写源码主链）时给出拒绝原因，不写任何东西 |
| `apply` | 计划 | 结果：切换前后的版本名、写了什么、保留了什么及原因 | 顺序见 3.5；写之前按 `inspect` 复查，与计划不符即停 |
| `current` | 受管根、链目录 | 当前版本名、manifest、逐文件状态、问题 | 给诊断、E11、E13、`status`、`auto_install` 的「是否落后」用。落后的判据是版本目录名不等于基线算出的名字，一次比较 |
| `rollback` | 受管根、链目录 | 结果 | 把 `CURRENT` 写成 `.chain-owner.json` 的 `previous`；没有可回的版本就拒绝并列出现有目录。先在归属记录里记下目标（`rollback_to`），再切换，再去掉它：任何一步之后中断，重跑同一条命令即完成这次回退 |
| `remove` | 受管根、链目录、注册文件 | 删了什么、保留了什么及原因 | 卸载用：等注册静置后读一次注册，仍指向链就一个不删；否则按各 manifest 逐文件删，桩按桩账本删，然后删空目录（3.5 生存期规则） |

`hook_core` 里仅供安装器调用的两个写函数（`write_chain_owner`、`append_install_record`）搬到这个模块，改经 `managed_paths.write_bytes`；`hook_core` 只留读函数，`_write_json_atomic` 随之删除。路径仍只由 `hook_core` 路径段给出（I30 不变）。

模块的位置随 `managed_paths` 走（待拍板 D8）：`auto_install` 在包装好之前、`uninstall_main_chain` 在插件已被删掉之后运行，只能加载身边的文件，所以两者都要放进 hook 目录，随每个版本目录一起分发。

### 3.5 一次安装或更新的顺序（单个根）

| 步 | 动作 | 这一步之后中断，磁盘上是什么 |
|---|---|---|
| 0 | 预检（只读）：`plan`。链目录在链接处或归属不符就整条链不动并点名；固定路径资产与注册文件各自按 3.7、3.8 判 | 无变化 |
| 1 | 写版本目录：先 manifest，再逐文件原子写并落盘。目录已在且逐文件与 manifest 相符则复用 | 多出一个没人指向的目录；旧版照常运行 |
| 2 | 写新入口的桩（当前版本里没有这个名字的入口，桩静默退出 0） | 同上 |
| 3 | 把上一版名字写进 `.chain-owner.json` 的 `previous` | 同上 |
| 4 | **切换**：按 manifest 复核版本目录完整，再原子替换 `CURRENT`（`switch`，所有写入者共用这一个） | 新版生效。此前启动的进程在旧目录里跑完，此后启动的进程全在新目录 |
| 5 | 注册：`settings.json` 里撤掉自己的旧条目、按注册面重建。内容没变就不写 | 新增的入口还没注册（少一个 hook，不会坏）；退役入口还注册着，桩静默退出 |
| 6 | 固定路径资产：模板、技能、命令、`loop.md`，逐文件按动作表 | 新 hook 配部分旧资产：新代码必须能读旧格式，这是今后唯一的兼容规则 |
| 7 | 清理：版本目录只留当前、上一版与 24 小时内写入的（D4）；根上的桩不删（下文生存期规则第 2 条） | 多留几个旧目录，下次清 |
| 8 | MCP 注册、安装登记 | 少一条登记，不影响运行 |

顺序里有两条不能倒的关系：

- **桩先于注册写入，晚于注销删除**。任何时刻注册命令指向的文件都存在，W6 消失。
- **代码先切，资产与数据后写**。于是迁移方向只有「新代码读旧格式」；「旧代码读新格式」只剩切换时已经在跑的旧进程，以及用户主动回退（D5）。

**不引入安装器锁**（2026-12-01 第三轮裁定，见 9.5）。安装器之间的并发（插件自愈与源码安装重叠、两次更新交错、卸载等待期间另起安装）不加锁，也不在各个窗口重判：归属只在 `plan` 里按磁盘上的记录判一次（3.7），版本目录完整只在 `switch` 里核一次，卸载只在等待之后读一次注册。剩下的窗口后果是可见报错、下次更新自愈，或要构造才碰得到，列在第 8 节。

**生存期规则（机制甲，2026-12-01 审查返修，第三轮简化）**。只由版本库模块执行，调用方只在卸载时传「注册文件在哪」，不各自判断。

1. **注册包括会话里缓存的那一份。** Claude Code 运行中的会话改用新 `settings.json` 有延迟：本机 2.1.333 以 `claude -p` 实测（临时配置目录，假的 Messages API 逐步下发工具调用，`settings.json` 按安装器的方式原子替换），撤掉注册后 0.93 至 0.99 秒内旧命令仍会执行，之后不再执行（3 次）；撤注册并删脚本后立刻的下一次工具调用被 `PreToolUse` 拦下，报 `can't open file`。所以「注册文件此刻不再指向它」还不够，还要等注册文件最近一次改动过去 `SETTLE_SECONDS`（5 秒，取实测的 5 倍）。Codex 会话在启动时建好 hook 注册表，之后只在显式重载时替换（`codex-rs/core/src/session/mod.rs` 的 `refresh_hooks` 与 `reload_user_config_layer`，读源码所得，未实测），没有文件监视。
2. **桩只由卸载删**。更新与清理（第 7 步，含插件自愈、E11 替换与 Codex 适配器）从不删桩。被退役的入口留下一个桩：当前版本没有这个入口，触发时静默退出 0，直到卸载。每个几百字节，换来的是任何注册（含会话缓存里的那一份）指向的文件都在。
3. **卸载**：先撤注册，再等注册文件改动满 `SETTLE_SECONDS`，等完之后读一次注册文件，紧接着删链。读到的注册仍指向链根上的桩或平铺入口（撤不掉、读不出、在用户链接处、等待期间又被安装器注册回去）时，整条链一个文件都不删：删掉版本目录而留下注册指向的桩，桩会在每次触发时报错。注册仍指向链时也要先等完才拒绝，代价是多等 5 秒；拒删时卸载算未完成，以退出码 1 结束。Codex 卸载照旧全删 observer 的桩，删除前提示用户重启还开着的 Codex 会话（维护者裁定，第 8 节后续 7）。
4. **版本目录**：「24 小时内写入」按版本目录自身的修改时间算，往目录里写任何文件都会刷新它。
5. **切换**只经 `switch`：先按 manifest 核目标目录完整，再写 `CURRENT`。Codex 适配器的事务也经它切换。
6. **事务回滚**（Codex 适配器）：按写入的逆序恢复，注册文件先回，`CURRENT` 次之，桩最后。本批新写的桩随回滚删掉（窗口里启动的 Codex 会话见第 8 节）。

事务回滚把 `CURRENT` 按快照逐字节写回原值（本批开始前就在用的那个目录），不算第二条切换路径。

**多个根**（待拍板 D3）。一次更新面对同一检出装出来的多个配置目录时，分两段：先对每个根做第 0 到 3 步，全部备好；再对每个根连续做第 4 步；然后各自做第 5 到 8 步。根与根之间新旧并存的时间从「一个根的整套安装时长」降到几次小文件替换之间。

### 3.6 各安装形态怎么落到这套

| 形态 | 变化 |
|---|---|
| 源码安装与更新 | `register_hooks` 仍是入口名（v1.17.1 的更新器在内存里按这个名字调用），内部改成 `plan` 加 `apply` 加注册。文件集是 `plugin/hooks` 里注册面与支持模块名单列出的文件 |
| 插件自愈的主链 | `auto_install` 用同一个版本库模块（它身边的那份），文件集取自 `${CLAUDE_PLUGIN_ROOT}/hooks`。「主链是否落后」从逐文件比较变成比较版本目录名。期望归属是 `plugin`：主链归源码安装时 `plan` 直接拒绝，W5 消失 |
| 插件缓存里的清单自愈 | `_self_heal_interpreter` 改经 `managed_paths.write_bytes`（原子，受管根取插件根）；`linked`、`unknown` 时跳过。插件根是用户本地检出时同样只按状态行事 |
| 插件自己的 hook 副本 | 不变。Claude Code 已按版本分目录并在加载时绑定；`_yield_if_superseded` 的判据（命令里含主链目录名与脚本名）因注册命令不变而继续成立 |
| Codex 适配器 | observer 目录同形。事务的待写清单变成：版本目录的文件与 manifest、变化的桩、回执、`CURRENT`，以及（确有变化时）`hooks.json`、`config.toml`、helper。整批预检、失败恢复照旧。回执 schema 仍是 1，`files` 记的是根上那些文件的摘要（现在是桩的摘要），版本目录由各自的 manifest 证明。注册命令不变，迁移与更新都不需要重新授信。被覆盖的只剩桩、回执与指针，按文件攒备份的情况随之减少 |
| `hook_core.codex_home` 的自定位 | 现在按「脚本上两级目录名是 `hooks`」推断 Codex home（`hook_core.py:544`）。版本目录多出两级，路径段里补一条对应的判断，三份 `hook_core.py` 同批改（I1） |
| E11 的 hook 替换 | 不再逐文件替换，改为对整条链做一次 `plan` 加 `apply`；预览里列出新版本目录与 `CURRENT`。技能、命令、模板仍逐文件 |
| `uninstall_main_chain.py` | 自己也是一个带桩的入口，真身在版本目录里，加载身边的 `managed_paths` 与版本库模块。清理改成 `remove`；`settings.json` 的备份与改写经 `managed_paths.backup`、`write_bytes` |

### 3.7 固定路径资产的归属与动作

技能、命令、模板、`loop.md` 由 Claude Code 按固定路径读取，放不进版本目录，只能逐文件原子写。它们用的是 §10.4 B 的同一张动作表，差别只在归属规则（待拍板 D6）：

- 模板：已是账本规则，不变。
- 技能、命令、`loop.md`：推荐同用账本规则，把现有模板账本的生成器扩到这三类（每个相对路径记下历史上发过的全部摘要）。`owned` 是账本里的全部版本，`current` 是这一版的摘要。

逐文件状态到动作（即动作表「安装、更新」与「卸载」两列）：

| 状态 | 安装、更新 | 卸载 |
|---|---|---|
| `linked` | 不写，点名链接与指向 | 不删，点名 |
| `unknown` | 不写，点名，其余照常 | 不删，点名 |
| `missing` | 装上 | 无事 |
| `users` | 保留，点名 | 保留，点名 |
| `current` | 无事 | 删 |
| `stale` | 刷新；账本里已退役的删 | 删 |

技能是目录，按其中每个文件各判各的；卸载时文件删完再删空目录，用户放进去的文件与目录留下并点名。

**一个分类，各写入点照表行事（机制乙，2026-12-01 审查返修）**。每个写入点写或删之前，目标只落进下面一类，再按上表（注册文件按 3.8）行事，不另写判断：

| 类 | 判据 | 出处 |
|---|---|---|
| absent | 路径上没有链接，目标不在，且它的每一级上级要么是目录、要么还不存在 | `managed_paths.inspect` |
| owned（current、stale） | 普通文件，字节被归属证明认得：资产与模板用账本，版本目录用它的 manifest，根上的桩用桩账本，Codex 根上文件用回执 | `copy_state`、`hook_versions._entry` |
| users | 普通文件或目录，字节不被认得 | 同上 |
| linked | 根以下某一级是链接 | `inspect` |
| unknown | 读不出；不是合法 JSON；上一级是文件（目标不可能存在，也写不进去；提示不点名是哪一级）；OS 要合并进去的那一层形状不对（合并时抛出的异常由 `update_json` 一处映射，不另做形状判断） | `inspect`、`hook_versions.update_json` |

两条补充：

- **按名字接管**（D7，Claude Code 主链）。根上入口名与支持模块名下的普通文件，字节不被任何 manifest 记着、也不是桩时，更新按名字算 OS 的：收进 legacy 版本目录，入口在切换后换成桩。平铺布局的首次迁移、用旧安装器完整回退之后的再升级都靠这一条；链已切到版本目录时用户放在这些名字下的文件同样被接管（第 8 节）。`current()` 在下一次更新之前把它列进 `kept`。
- **链的归属按磁盘上的归属记录判一次**（W5）。`plan` 读归属记录，记录写着 `source` 而写入方是插件就拒绝。记录读不出或不在时沿用调用方判断的归属（`hook_core.main_chain_owner`，含旧数据目录规则）。`plan` 之后、切换之前另一个安装器接管的窗口见第 8 节。

### 3.8 注册文件

`settings.json`、全局配置文件、Codex 的 `hooks.json` 与 `config.toml`、项目级 `.mcp.json` 是「合并改写」的文件，不是副本。按 §10.4 B 已有的补充规则办，CC 侧与 Codex 侧同口径：

- 读：跟随链接读进来（`inspect(..., follow=True)`）。
- 没有变化就不写。
- 要写而文件在链接处：不写，点名链接与指向，打印需要用户手动加入或删掉的内容。
- 读不出、不是合法 JSON、不是文件：`unknown`，不写，点名，安装以失败结束并说明先修好这个文件。**不再把读不出的文件当成空对象写回。**
- **合并时 null 视为缺失**：`mcpServers`、`hooks` 或某个事件的值是 `null` 时，合并补上 OS 自己的（`null` 里没有用户数据，覆盖它不丢信息）。卸载与 Codex 读到 `null` 时怎么办，见第 8 节。
- 合并遇到那一层是别的形状（合并抛出 `AttributeError`、`TypeError`）：`update_json` 在这一处映射成 `unknown`，点名文件与键，不写，不报 traceback；调用方照 `unknown` 行事（全局配置打一行 WARN 后照常安装，`settings.json` 以失败结束）。不另做形状判断，残留情形见第 8 节。
- 能写：经 `managed_paths.write_bytes` 原子替换；改写 `settings.json` 之前留一份备份（`managed_paths.backup`）。
- 全局配置文件仍先用 `claude mcp add-json`（宿主自己的写入口），不成再直接合并写；受管根取它所在的目录。
- 项目级 `.mcp.json` 兜底由整文件覆盖改为合并写入自己的那一个键。

「哪些注册条目是 OS 的」原有四份各写各的实现（`install.py:320-337`、`scripts/uninstall.py:59-72`、`auto_install.py` 内的 `_is_ours`、`uninstall_main_chain.py` 的 `_is_chain_command`），判据还不一样。已收成版本库模块里的一个函数 `hook_versions.hook_script`：安装、卸载、插件自愈与主链清理都调它，各自只保留自己的名单（第 8 节后续 1）。

### 3.9 写删点映射

「动作表」指 `docs/agent-templates-v2-design.md` §10.4 B 的那一张；「注册规则」指本文 3.8。

| 位置 | 现状原语 | 对象 | 改为 | 对应 |
|---|---|---|---|---|
| `install.py` `copy_hook_scripts` | `mkdir`、`copy2`、`unlink` | 主链文件 | 并入版本库 `plan`、`apply`：版本目录文件按回执规则，桩按桩账本 | 动作表「安装、更新」列；整条链在链接处时为 `linked` 行 |
| `install.py` `register_hooks` | `mkdir`、`write_text`、`write_chain_owner` | `settings.json`、归属记录 | 注册规则；归属记录由版本库模块经 `write_bytes` 写 | 注册规则；动作表 `linked`、`unknown` 行 |
| `install.py` `copy_skills` | `mkdir`、`copytree` | 技能目录里的每个文件 | 逐文件 `inspect`、`copy_state`（账本规则）、`copy_file`、`unlink` | 动作表「安装、更新」列全部六行 |
| `install.py` `copy_commands` | `mkdir`、`copy2`、`unlink` | 命令文件、退役命令 | 同上；退役命令是账本里 `current` 为空的 `stale` | 同上 |
| `install.py` `install_loop_md` | `mkdir`、`write_text` | `loop.md` | 同上，哨兵判据由账本取代 | 同上 |
| `install.py` `_write_global_mcp` | `mkdir`、`write_text` | 全局配置文件 | 注册规则 | 注册规则 |
| `install.py` `_write_project_mcp_json` | `write_text` | 检出里的 `.mcp.json` | 注册规则（合并），受管根是项目目录 | 注册规则 |
| `uninstall.py` `remove_hooks_dir` | `rmtree` | 主链目录 | 版本库 `remove(..., registration_file=settings.json)`：撤注册之后，等注册文件改动满 `SETTLE_SECONDS`，再读一次注册，仍指向链时一个不删（3.5 生存期规则） | 动作表「卸载」列 |
| `uninstall.py` `remove_hooks_from_settings` | `write_text` | `settings.json` | 注册规则 | 注册规则 |
| `uninstall.py` `remove_mcp_from_claude_json` | `write_text` | 全局配置文件 | 注册规则 | 注册规则 |
| `uninstall.py` `remove_skills` | `rmtree` | 技能目录 | 逐文件按账本，`unlink` 后 `remove_empty_dir` | 动作表「卸载」列 |
| `uninstall.py` `remove_commands` | `unlink` | 命令文件 | 逐文件按账本 | 同上 |
| `uninstall.py` `remove_loop_md` | `unlink` | `loop.md` | 按账本 | 同上 |
| `auto_install.py` `_sync_main_chain` | `mkdir`、`copy2`、`unlink`、`write_text` | 主链文件、`settings.json` | 版本库 `plan`、`apply`（期望归属 `plugin`）；注册规则 | 动作表「安装、更新」列；注册规则 |
| `auto_install.py` `_self_heal_interpreter` | `open(..., "w")` 两处 | 插件根里的 `hooks.json`、`.mcp.json` | `inspect` 后 `write_bytes`，受管根是插件根 | 动作表 `linked`、`unknown` 行（跳过，不出声），其余改写 |
| `uninstall_main_chain.py` 全文件 | `is_symlink`、`copy2`、`mkstemp` 加 `os.replace`、`rmtree` | 主链目录、`settings.json` 及其备份 | `inspect` 判定；`backup`、`write_bytes`；版本库 `remove`（同上一行的等待与保留） | 动作表「卸载」列；注册规则 |
| `codex_runtime.py` `directory` | `is_symlink`、`mkdir` | 运行目录及其中的锁、进程记录、日志 | `managed_paths.check` 逐级判定，根解析一次并固定；建目录用新增的带权限建目录函数 | 总则；目录规则见 D9 |
| `codex_runtime.py` `save`、`write_bytes`、`stop_owned`、`spawn` | `mkstemp` 加 `os.replace`、`unlink`、以追加方式打开锁与日志 | 运行目录里的文件 | `write_bytes`、`unlink`；追加打开用新增的 `managed_paths` 追加打开函数（先判定、不跟随链接） | 总则 |
| `codex_runtime.py` `configure` | `is_symlink`、`mkdir`、自带备份目录与恢复 | helper、所选的 `config.toml` | `inspect`（读跟随）、`backup`、`write_bytes`；在链接处时不写并打印要手动改的键，与适配器同口径 | 注册规则；§10.4 B 事务文件行 |
| `hook_core.py` `_write_json_atomic` | `write_text`、`os.replace`、`unlink` | 归属记录（配置目录）、安装登记（数据目录） | 函数删除；两个调用方搬到版本库模块，改经 `write_bytes` | 总则 |

`managed_paths` 因此新增两个函数，都是加法：带权限建目录（运行目录要 0700），以及追加方式打开（锁文件与日志不能用原子替换）。两者都先按同一条链接规则判定。

各行的「改为」都先过 3.7 末尾的同一个分类，状态到动作只查表。Codex 适配器事务失败时的恢复按 3.5 生存期规则第 6 条（逆序恢复）。`codex_runtime` 的 `child_main` 只判定记录文件本身、以启动器传来的上一级为根：启动器判定之后、子进程写入之前把运行目录换成链接，写入会穿过它。这需要另一个进程在毫秒级窗口里换掉 OS 自己的运行目录，按构造档记入第 8 节，不在本任务修。

### 3.10 比对口径的同批改动

已装入口不再等于仓库里的入口，下列比对方要同批改成「`current()` 的结果对基线」：

| 位置 | 现在比什么 | 之后比什么 |
|---|---|---|
| E11 检测器（`services/notices/detectors/installed_copies.py`） | 主链每个文件对基线同名文件 | 当前版本目录名对基线算出的目录名；目录内逐文件状态按 manifest；桩对桩账本 |
| `auto_install._main_chain_diff` | 逐文件 `filecmp` | 版本目录名 |
| E13 检测器与 I28（`scripts/check_codex_installed_hooks.py`） | observer 目录每个文件对回执与仓库 | 当前版本目录对其 manifest 与仓库；根上的桩对回执 |
| `install.py` `verify_installation` | `settings.json` 有 `hooks`、归属记录是 `source` | 另加：`CURRENT` 可读、所指目录按 manifest 完整、每个注册入口有桩 |
| `/os-doctor` | 同 E11 | 单列「hook 链」一段：当前版本、上一版、是否完整 |

### 3.11 失败时的行为

| 情形 | 行为 |
|---|---|
| 写版本目录中途失败（磁盘满、权限） | 停下，报错；`CURRENT` 未动，旧版照常；重跑复用已写好的文件 |
| 版本目录同名但内容与 manifest 不符（被改过） | 该目录按 `users` 保留并点名；安装失败并说明把它移走后重跑 |
| 切换前复核不过 | 不切换，报出哪个文件不符 |
| `CURRENT` 写入失败 | 旧版照常；报错 |
| 注册文件 `linked` | 链照常切换；打印要手动贴的注册内容；首次安装因注册不在而以失败结束 |
| 注册文件 `unknown` | 链照常切换；不写；以失败结束并点名 |
| 链目录或其上一级在链接处 | 整条链不装不改，点名；固定路径资产照常 |
| 清理时遇到 `users`、`linked`、`unknown` | 保留并点名，不算失败 |
| 桩运行时链不可用 | 3.3 的表 |

### 3.12 机检变化

| 机检 | 变化 | 性质 |
|---|---|---|
| I37 | 删掉标 a5d5709a 的 6 行豁免；抽象模块名单里 `managed_paths` 的路径随 D8 改 | 删豁免是收紧；名单路径变更按减法上墙（第 4 节） |
| I1 | 双副本集合多出 `managed_paths.py`、版本库模块与桩源文件 | 加法 |
| I1c（入口哈希冻结） | 冻结清单加入桩 | 加法 |
| I8（注册面统一） | 不变：注册命令不变 | 无 |
| I22 | 支持模块名单加入新文件 | 加法 |
| I28 | 判据改口径（3.10） | 判据替换，按减法上墙 |
| 新增：桩账本覆盖当前桩字节 | 仓库里的桩摘要必须在版本库模块的桩摘要名单里 | 加法 |
| 新增：技能、命令、`loop.md` 账本覆盖当前字节 | 同模板账本的那一条 | 加法（随 D6） |

## 4 减法与行为变更（单列）

| # | 被回退或削弱的东西 | 出处 | 说明 | 裁定状态 |
|---|---|---|---|---|
| S1 | 本任务原定的「先拷支持模块、后拷入口」 | 任务 a5d5709a 原范围 | 由原子切换取代，不再做 | 维护者已裁定（memo ddd2c2ec） |
| S2 | I37 豁免表删 6 行；抽象模块名单路径变更 | `scripts/check_single_judge.py:52-56`、`:105-116` | 删豁免是完成标准（memo 6fd48505）；名单里的路径随 `managed_paths` 搬家而变，判据不放宽 | 待定（D8） |
| S3 | `hook_core` 删除 `write_chain_owner`、`append_install_record`、`_write_json_atomic` | `hook_core.py:462-515` | 搬到版本库模块，功能不减；三份同批改 | 随方案 |
| S4 | `loop.md` 的首行哨兵判据 | `install.py:21`、`:624-628` | 由账本取代。留着哨兵行的用户改动以前会被覆盖，以后保留并点名 | 待定（D6） |
| S5 | 卸载少删：技能目录不再整目录删；主链清理不再删未识别的文件 | `scripts/uninstall.py:342`、`uninstall_main_chain.py:314` | 用户放进去的文件按 `users` 保留并点名，目录因此可能留下 | 随总则（维护者 2026-11-30 裁定「写和删永远不跟随」及动作表 `users` 行） |
| S6 | `codex_runtime` 对「根或根以上是链接」的拒绝 | `scripts/codex_runtime.py:94` | 改按总则：受管根本身可以是链接，解析一次后固定；其下各级照旧拒绝 | 待定（D9） |
| S7 | E11 对 hook 的逐文件替换 | `services/config_change.py:234` | 改为整条链切换；预览目标的形状随之变化 | 随方案 |
| S8 | I28 的逐文件字节对账判据 | `scripts/check_codex_installed_hooks.py` | 判据替换为「当前版本目录对 manifest 与仓库」 | 随方案，需上墙 |
| S9 | `.mcp.json` 兜底的整文件覆盖 | `install.py:770-785` | 改为合并；已有内容不再被冲掉 | 随总则 |
| S10 | 读不出的 `settings.json` 被重建 | `install.py:416`、`auto_install.py` 同段 | 改为不写并以失败结束。以前「装得上但丢设置」，以后「装不上并说明原因」 | 随总则（动作表 `unknown` 行） |

S2、S8 属于机检清单与判据的变更，合入前须有 decision 上墙。

## 5 迁移与回退

### 5.1 三条路径

| 路径 | 表现 |
|---|---|
| **新装** | 直接得到 3.2 的布局。首个版本没有上一版，`previous` 为空，回退命令拒绝并说明 |
| **升级**（从 v1.17.1，或从当前 master 装出的平铺布局） | 见 5.2。注册命令不变；Codex 不需要重新授信；需要重启的只有已经在内存里的 API 与 MCP 进程，与现在相同 |
| **回退** | 两种，见 5.4 |

### 5.2 从平铺布局升级（每个根一次）

前提：v1.17.1 的 `scripts/update.py` 拉完代码后会重新加载新的 `install.py`，再依次调用 `register_global_mcp`、`register_hooks`、`copy_agent_templates(overwrite=True)`、`copy_skills(overwrite=True)`、`copy_commands(overwrite=True)`、`install_loop_md`。这六个名字与参数保持可用；`register_hooks` 在技能与命令之前被调用，正好是「代码先切，资产后写」的顺序。

| 步 | 动作 |
|---|---|
| 1 | 照常写新版本目录并复核 |
| 2 | 把根上现有的、名字属于 OS 发过的 hook 文件（当前与退役的入口、支持模块、插件专用入口）拷进 `versions/<旧版本号>-legacy-<摘要>/`，写 manifest。这是迁移后的「上一版」（待拍板 D7） |
| 3 | 写 `previous` 与 `CURRENT`。此时根上的入口还是旧的真文件，没人读 `CURRENT`，无影响 |
| 4 | 逐个把根上的入口原子替换成桩，`session_bootstrap.py` 放最后（W3：旧的 `channel_unread` 可能正要把它当模块加载） |
| 5 | 根上的旧支持模块这一次不删，记在 legacy 的 manifest 名下，下一次更新清理 legacy 时一并删。带桩的入口不会从根上加载模块，它们留着无害；这样做是让第 4 步之前启动的旧进程还能懒加载到 |
| 6 | 之后同 3.5 的第 5 到 8 步 |

第 4 步期间，已换成桩的入口跑新版，还没换的跑旧版，每个进程自身仍是一致的。这是整个设计里唯一一次「目录内新旧入口并存」，时长是十来次小文件替换，只发生在迁移那一次，记为剩余风险。

Codex 侧相同，区别是它有回执：根上文件按回执判定，回执证明不了的文件按现有规则整批拒绝并说明，不做按名字接管。

### 5.3 失败重试

每一步都是「已经对了就跳过」：版本目录按 manifest 复用，桩按摘要判 `current`，`CURRENT` 与注册内容相同就不写。中断后重跑同一条命令即可，不需要专门的恢复命令。`CURRENT` 写入之前中断，运行的还是旧版；之后中断，运行的是新版，缺的只是注册增量、资产与登记。

### 5.4 回退到上一版

| 方式 | 做什么 | 结果 |
|---|---|---|
| 紧急制动：`install.py --rollback`（推荐提供，D5） | 只把 hook 链的 `CURRENT` 写回 `previous`，对所选的根生效。先在归属记录里记下目标（`rollback_to`），切换后去掉，中断后重跑同一条命令完成这次回退 | hook 回到上一版；技能、命令、模板与已装的包仍是新版。命令的输出写明这一点。旧 hook 遇到新格式的资产与数据不在保证之内 |
| 完整回退 | 把检出切回旧版本，运行 `install.py --update --offline` | 旧版安装器照自己的方式重装。回到 v1.17.1 时，它把真文件平铺覆盖到桩上，主链回到平铺布局；`versions/` 与 `CURRENT` 留在原地无人使用，再次升级时复用或清理 |
| 插件主链 | 由插件版本决定：装回旧插件，下次会话启动时自愈把主链同步到那一版 | 插件归属的主链不接受 `--rollback`，会被下一次自愈改回去 |

回到 v1.17.1 的平铺覆盖过程中有一个短窗口：旧安装器先拷入口、后拷支持模块，根上此时没有支持模块，入口加载不到会降级或以非阻断错误退出。这是旧版本自身的顺序问题，只在降级那一次出现。

## 6 验收

### 6.1 生命周期用例

每条都在临时配置目录或临时 Codex home 里跑真实的安装器、更新器与 hook 子进程。

| # | 用例 | 断言 |
|---|---|---|
| L1 | 新装 | 布局如 3.2；每个注册命令指向的文件存在且是桩；真实触发一次每个入口，退出码正常 |
| L2 | 从 v1.17.1 的真实安装升级（用该标签的树装出旧状态，经它自己的更新器入口进入新代码） | 注册命令逐字节不变；legacy 目录的 manifest 覆盖原有文件；用户放在主链目录里的无关文件逐字节不变 |
| L3 | 从当前 master 装出的平铺状态升级 | 同 L2 |
| L4 | 同一内容重装 | 不写任何文件（比较全部文件的修改时间与 inode） |
| L5 | 在每个步骤边界杀掉安装器（3.5 的第 1 到 8 步之后各一次） | 杀掉后立即触发全部入口：全部正常且同属一个版本；重跑安装器收敛到与一次成功安装相同的状态 |
| L6 | 切换期间的并发 | 两个版本的 `hook_core` 各带不同的标记，入口启动时与结束前各读一次并要求相同。若干进程不停触发入口，同时安装器在两个版本之间来回切换，不一致次数必须为 0。并发度按「能压垮开发机」取 |
| L7 | 回退 | `--rollback` 后触发入口，加载的是上一版；再更新一次回到新版。在切换之前、切换与写归属记录之间各杀一次，重跑 `--rollback` 收敛到同一结果 |
| L8 | 降级回 v1.17.1 再升级 | 两个方向结束后各触发全部入口，均正常 |
| L9 | 插件主链 | 插件根换成另一版后启动会话，主链切到那一版；主链归源码安装时插件不写，输出点名 |
| L10 | Codex | 升级前后 `hooks.json` 逐字节不变（由此不需要重新授信）；事务中任一文件 `linked` 或 `unknown` 时整批拒绝且磁盘无变化；卸载后只留下按规则保留并点名的文件 |
| L11 | 状态矩阵 | 沿用 §10.4「入口乘情形」的做法，入口扩到本文 3.9 的每一行，情形为：在发字节、旧版字节、用户字节、缺失、文件是链接、目录是链接、悬空链接、同名目录、无法判定。每格断言：不抛异常，退出码符合动作表，用户的东西逐字节不变，输出点了名 |
| L12 | 注册文件 | `settings.json` 不是合法 JSON：安装后文件逐字节不变，退出码非零；是用户链接：不写，输出里有可手动粘贴的注册内容 |
| L13 | 卸载 | 先撤注册后删文件；卸载过程中持续触发入口，不出现退出码 2 |
| L14 | 多配置目录 | 两个根由同一检出安装，一次更新后两个 `CURRENT` 相同；第一次切换的那一刻，两个根都已有完整的新版本目录与写好 `previous` 的归属记录；在两阶段之间杀掉安装器，两个根各自仍是完整的某一版 |
| L15 | 桩的开销 | 经桩与直接执行同一入口的中位耗时差在 2 ms 以内 |
| L16 | 清理 | 第三次更新后最老的版本目录被清；改过其中一个文件的版本目录被保留并点名；24 小时内写入的不清 |
| L17 | Windows | 新装、更新、回退各跑一遍；`CURRENT` 被别的进程短暂占用时重试成功。做法：CI 的 windows 作业在 windows-latest 上跑 `scripts/check_install_lifecycle.py`（新装本提交；用 v1.17.1 自己的安装器装出旧状态、再经它自己的 `--update` 进入本提交；回退期间另一个进程占着 `CURRENT`；再更新回来），每条已注册的 hook 命令按 Claude Code 的方式经 Git Bash 运行；同一脚本也在 Linux（PEP 668 容器）与 macOS 上跑 |

### 6.2 撤回实验

修完后把旧行为放回去，对应用例必须变红；不变红说明用例没有测到要测的东西。

| 撤回 | 应变红 |
|---|---|
| 桩不再重绑 `__file__`（兄弟模块按根目录找） | L1、L6 |
| 桩改成每次加载兄弟模块时重新读 `CURRENT` | L6 |
| 版本目录改为就地覆盖旧目录 | L5、L6 |
| `CURRENT` 改成非原子写（先截断再写） | L5、L6 |
| 注册先于桩写入，或桩先于撤注册删除 | L5、L13 |
| 资产先写、指针后切 | L5（断言「切换前资产不变」） |
| 清理不留上一版 | L7 |
| 任一写入点换回 `copy2`、`write_text`、`rmtree` | L11 对应格；I37 |
| 读不出的 `settings.json` 当空对象 | L12 |
| 插件不查归属就写主链 | L9 |
| 清理按注册删桩（退役入口的桩在注册静置后删） | `test_hook_versions_lifetime::test_a_cleanup_never_deletes_a_stub` |
| 卸载在等待之前读注册 | `test_hook_versions_lifetime::test_remove_reads_the_registration_after_its_wait`；`test_install_ownership_lifetime` 的卸载等待用例 |

### 6.3 机检

`bash scripts/check_invariants.sh` 全绿；I37 豁免表里不再有 a5d5709a；`python3 scripts/check_single_judge.py --write-doc` 重新生成入口清单后与文档一致。

## 7 待拍板清单

每项给出选项、推荐，以及三个面各一个例子。

### D1 「当前版本」指针的做法

选项：A 目录改名交换；B 指针链接；C `settings.json` 里写版本路径；D 指针文件加入口桩。比较见 3.1。**推荐 D。**

- 用户在终端看到：`[OK] Hook chain: 1.17.1-8c1e55a0b2f4 -> 1.18.0-3fa2c41b9d07 (16 files; previous kept)`，以及 `[OK] Registration unchanged (26 hooks)`。
- LLM 看到：没有新内容。切换不产生提示；主链落后时，E11 的一行由逐文件列表改为「hook 链落后：当前 1.17.1-8c1e55a0b2f4，基线 1.18.0-3fa2c41b9d07」。
- 磁盘：3.2 的布局。`hooks/ai-team-os/send_event.py` 变成几百字节的桩，真入口在 `hooks/ai-team-os/versions/1.18.0-3fa2c41b9d07/send_event.py`。

### D2 桩在链不可用时怎么退出

选项：(a) 版本目录里没有这个入口时静默退出 0，指针或版本目录坏时退出 1 并写一行 stderr；(b) 一律退出 0；(c) 指针或目录坏时退出 2。**推荐 (a)。** (b) 让坏掉的安装完全无声，守卫类 hook 悄悄失效；(c) 让一次安装故障拦住每一次工具调用。(a) 不拦操作，但每次触发都在会话里留下可见的错误提示。

- 用户在终端看到（Claude Code 会话里）：工具调用照常执行，旁边出现 `PreToolUse:Bash hook error`，详情是 `[aiteam-hook] <配置目录>/hooks/ai-team-os: CURRENT is unreadable; run python3 install.py --update`。
- LLM 看到：没有。非阻断错误不进模型上下文；守卫类 hook 此时不生效。
- 磁盘：`CURRENT` 缺失或内容不合规，其余不变。

### D3 一次更新切换哪些根

选项：(a) 只更新本次指定的一个配置目录（现状）；(b) 默认更新「归属记录写明由本检出安装」的全部配置目录，分两段（全部备好，再连续切换），`--config-dir` 仍可限定一个；(c) 同 (b) 但要显式加 `--all`。**推荐 (b)。** 多个配置目录共用一个数据目录，只切一个就等于在数据目录上长期保留新旧并存（W8），与「不再写兼容规则」的目标相抵。候选从安装登记里取，逐个用磁盘上的归属记录核实后才算数。Codex home 不并入：它有自己的预览、授权与回执流程，更新器只在结尾提示一行。

- 用户在终端看到：开头 `[..] Updating 4 config folders installed from this checkout:` 加四行路径；结尾 `[OK] Switched 4/4`；另一行 `[INFO] Codex adapter is behind: run python3 scripts/codex_adapter.py update`。
- LLM 看到：其余配置目录里的会话不再收到 E11「副本落后」。
- 磁盘：四个配置目录的 `CURRENT` 内容相同，写入时间相差在毫秒到秒之间。

### D4 版本目录留多少

选项：(a) 留当前、上一版，以及 24 小时内写入的；(b) 只留当前与上一版；(c) 按天数留（宿主对插件缓存用 14 天）。**推荐 (a)。** 主链入口的超时最长 15 秒（插件自愈入口 300 秒），24 小时足以覆盖切换时还在跑的进程和并发的另一个安装器；一天更新多次的开发机也只多出几个各一两 MB 的目录。(b) 在两个安装器并发时可能删掉对方刚写好的目录。

- 用户在终端看到：`[OK] Removed 1 old version: 1.17.0-51d0c9aa7e13`；有改动时 `[KEEP] versions/1.16.2-0be4…: hook_core.py was modified; left as it is`。
- LLM 看到：没有。
- 磁盘：`versions/` 下通常两个目录，频繁更新的当天会多几个。

### D5 回退命令的语义

选项：(a) 提供 `install.py --rollback`，只把 hook 链指回上一版，并写明完整回退的做法；(b) 不提供指针回退，回退一律靠检出旧版重装；(c) 版本目录里连技能、命令、模板一起存，回退时整体还原。**推荐 (a)。** hook 坏掉时可能影响每一次工具调用，最快的制动有价值；(c) 为一个少见的动作把固定路径资产再存一份，仍然还原不了已装的包。

- 用户在终端看到：`[OK] Hook chain rolled back: 1.18.0-3fa2c41b9d07 -> 1.17.1-8c1e55a0b2f4`，紧接 `[WARN] Skills, commands, agent templates and the aiteam package are still 1.18.0. For a full rollback: check out the old version, then run python3 install.py --update --offline`。
- LLM 看到：E11 报「hook 链落后」，这是回退后的预期状态；不处理它就一直在。
- 磁盘：`CURRENT` 写回上一版的名字，两个版本目录都在。

### D6 技能、命令、`loop.md` 的归属规则

选项：(a) 账本规则：把模板账本扩到这三类；(b) 回执规则：安装时记下自己写了什么，没有回执的旧安装一律算用户的；(c) 维持按名字，只把原语换成 `managed_paths`。**推荐 (a)。** (b) 会让全部现有安装的技能与命令从此不再更新；(c) 继续无条件覆盖用户改过的同名文件，与动作表的 `users` 行不符。(a) 的代价是多维护一份账本与一条机检。随之而来的行为变化：留着哨兵行的 `loop.md` 改动不再被覆盖（S4）；技能里删掉的文件会被清掉；卸载技能不再整目录删（S5）。

- 用户在终端看到：`[KEEP] commands/os-help.md: your own changes; left as it is`，`[KEEP] skills/os-workflow/SKILL.md -> ../dotfiles/os-workflow.md: a link; nothing written`，`[OK] Skills: 2 refreshed, 14 current, 1 retired file removed, 2 left as they are`。
- LLM 看到：E11 的预览里，这两个文件出现在「跳过」与「改过」两栏，不提供替换。
- 磁盘：用户改过的文件与链接逐字节不变；其余文件是新版字节。

### D7 平铺主链迁移时，根上旧文件算谁的

选项：(a) 按名字接管：名字属于 OS 发过的 hook 文件整份拷进 legacy 版本目录后换成桩；(b) 严格按「没有回执什么都证明不了」：一律算用户的，拒绝迁移，要用户先手动移走。**推荐 (a)，仅限 Claude Code 主链的这一次迁移。** 主链文件从来都是每次更新无条件覆盖、不留备份，(a) 反而多留了一份；(b) 会让所有现有用户的升级停在一句手动指引上。Codex 侧有回执，不适用本项，照现有规则。

- 用户在终端看到：`[OK] Migrated the hook chain to versioned layout: 19 existing files kept as versions/1.17.1-legacy-8c1e55a0b2f4/ (rollback target)`。
- LLM 看到：没有。
- 磁盘：`versions/1.17.1-legacy-8c1e55a0b2f4/` 里是迁移前根上的那些文件；根上的旧支持模块暂留，下次更新清理。

### D8 `managed_paths` 放在哪

选项：(a) 搬到 hook 目录（`plugin/hooks` 与 `src/aiteam/hooks` 两份，I1 逐字节对钉），包内代码经一个转引模块使用，随每个版本目录分发；(b) 保留现位置，另加两份副本，共三份；(c) 插件侧从已装的包里按路径加载。**推荐 (a)。** 这与 `hook_core`、上下文水位那两段「hook 不能导入包，所以唯一实现放在 hook 目录、包从这里读」的既有做法一致。(c) 让插件自愈依赖一个可能还没装好、版本也可能不同的包，正是要消掉的那种混用。本项改动 I37 的抽象模块名单（路径变更，判据不变），按减法上墙。

- 用户在终端看到：没有变化。
- LLM 看到：没有变化。
- 磁盘：每个版本目录里多一个 `managed_paths.py` 与一个版本库模块；仓库里 `src/aiteam/services/managed_paths.py` 变成转引。

### D9 `codex_runtime` 的目录规则

选项：(a) 改按总则：运行目录所在的受管根可以是链接，解析一次后固定，其下各级是链接则拒绝；(b) 保留现在更严的规则（路径上任何一级是链接都拒绝），在 I37 里为它单留一行豁免。**推荐 (a)。** 一个仓库里只留一条链接规则；适配器已经用同样的方式固定物理 home。(b) 意味着完成标准里的 6 行豁免删不干净。属于放宽一处拒绝，按减法上墙。

- 用户在终端看到：Codex home 整体是链接时，`codex_runtime.py ensure` 不再报「运行目录不允许符号链接」，照常启动；home 之下某一级是链接时仍然拒绝，报出是哪一级、指向哪里。
- LLM 看到：Codex 会话里 MCP 连接成功，而不是 helper 报错。
- 磁盘：运行目录里的锁、进程记录与日志照旧，位置不变。

## 8 未决与后续项

**剩余风险（接受，不做设计）**

1. 切换那一刻已经在跑的旧 hook 进程，会在旧版本目录里跑完，期间与新进程并存。上限是 hook 的超时（主链入口 5 到 15 秒，插件自愈入口 300 秒）。
2. 平铺布局迁到新布局的那一次，逐入口替换期间目录内新旧入口并存（5.2）。
3. 已在内存里的 API 与 MCP 进程不随切换更新：新 hook 可能对着旧 API 发事件，直到它们重启。这是现状，本设计不改变；是否在更新结束时检测并提示「API 仍是旧版」另议。
4. 配置目录与 Codex home 之间有先后（D3 不并入 Codex）。
5. `managed_paths` 既有的那条：最后一次判定与 rename 之间被换成链接，抓不到。
6. `SETTLE_SECONDS` 依据的是 Claude Code 2.1.333 的 `-p` 模式实测与官方文档「normally picked up automatically by the file watcher」；交互模式、负载很高时的重读延迟没有实测。文件监视失效的会话会一直用旧注册，卸载后第一次触发时报错（退出码 2），重启会话即止。
7. `codex_runtime.child_main` 以启动器传来的记录目录为根、只判定记录文件本身：启动器判定之后、子进程写入之前，运行目录被换成链接时写入会穿过它（构造档：要另一个进程在毫秒级窗口里换掉 OS 自己的运行目录）。修法另建任务。

**第三轮净简化删掉的规则与第三次复核记下的情形**（2026-12-01，见 9.5）。判据：只有现实中会碰到、并且后果是拦住工具调用、写坏或删掉用户数据的情形才写代码；其余按下表接受。后果档：①拦住工具调用、写坏或删掉用户数据；②只出可见报错，下次更新或用户处理后自愈；③无感。

| # | 情形 | 后果档 | 为什么不写代码 |
|---|---|---|---|
| 8 | 安装器之间的并发：插件自愈 `plan` 判过归属之后、切换之前，源码安装接管了主链 | ②：源码链被切到插件那一版，版本完整、hook 照常跑；E11 报落后，下一次源码更新改回 | 秒级窗口；锁约 260 行，只替掉约 55 行重判，不划算 |
| 9 | 两个安装器交错，其一切回 24 小时前的旧版本目录时，另一个的清理删掉了它（CC 主链与 Codex observer 同） | ②：`CURRENT` 指向不存在的目录，桩以退出码 1 报错（不拦工具调用），下一次更新自愈 | 构造档：要两次安装恰好交错且一方回退到一天前的版本 |
| 10 | 卸载等完、读过注册之后，到删完之前的毫秒级窗口里，另一个安装器把链注册回去 | ①：新注册指向被删的桩，每次触发退出码 2，直到再装一次 | 构造档：读注册已挪到等待之后，剩下的窗口要另一个进程在毫秒内写进注册 |
| 11 | Codex 适配器事务写完 `hooks.json` 之后失败，回滚删掉本批新写的桩，恰在这一窗口启动的 Codex 会话读到了新注册 | ①：该会话里每次 hook 退出码 2，直到重启 | 构造档：要事务在毫秒级窗口里失败且同时有会话启动；回滚照旧按逆序恢复 |
| 12 | 固定路径资产的上一级是用户的文件（例如 `skills/<名字>` 是一个文件） | ②：该资产算 `unknown`，点名的是目标文件，提示说读不出，不说是哪一级；安装照常进行 | 构造档；底座在这里抛 `NotADirectoryError` 中断安装，现在只把它归到 `unknown`，不另写定位上一级的代码 |
| 13 | 全局配置文件的 `mcpServers` 不是对象 | 非空列表、字符串、数字：②，`update_json` 映射成 `unknown`，打一行 WARN、跳过全局 MCP 注册（退回项目级 `.mcp.json`，同底座），安装照常；空列表、`false` 这类假值被换成 OS 的对象：③ | 构造档：这个文件由 Claude Code 自己写；不另做形状判断，只在合并入口映射异常 |
| 14 | `settings.json` 的 `hooks` 不是对象，或某个事件的值不是列表 | `hooks` 是列表：②，`update_json` 映射成 `unknown`，一行 `[FAIL]` 点名文件与 `hooks` 键，不写，安装按未完成以退出码 1 结束；某事件的值是对象：该事件被改写成列表（构造档，Claude Code 自己会拒绝这样的 settings） | 构造档；同上，只在合并入口映射异常 |
| 15 | `hooks` 或某个事件的值是 `null` | 合并按缺失处理（3.8）。CC 卸载器（`scripts/uninstall.py`）撤注册时把 `null` 一并写掉，随后照常删链；主链清理（`uninstall_main_chain`）没有可撤的条目、不改写 `settings.json`，注册判定把 `null` 当读不出，整条链不删（②，点名）。Codex 适配器：`hooks.json` 整批拒绝（②，报「结构无效」或「无效的 Hook 事件列表」） | 构造档：`null` 不是宿主会写出的形状 |
| 16 | 用户在已切到版本目录的主链根上，在 OS 的入口名或支持模块名下放自己的文件（或改了那里的文件） | 下一次更新按名字接管：字节收进 legacy 版本目录、入口换成桩，输出有 `Migrated` 行；在那之前 `current()` 把它列进 `kept`。该 legacy 目录在它不再是当前或上一版、且超过 24 小时后随清理删掉，所以用户改过的主链文件最终会被删（①）；底座上主链文件每次更新都无条件覆盖、不留备份，这里比底座晚两次更新才删，不是新引入的问题。接管之后用户又主动执行 `--rollback`：回到的 legacy 版本只有那一个文件，其余入口的桩静默不跑（③：不拦操作、不丢数据），E11 报链落后，再更新一次即恢复 | 构造档：要用户先改过入口文件、又主动回退；按名字接管本来就是平铺迁移与旧安装器完整回退后再升级（L8）要用的规则，不为构造情形另分布局 |
| 17 | 调用方给 `write_owner` 传了不在 `CHAIN_OWNERS` 里的 `installed_by` | ③：写出的记录被读方丢弃，按没有记录处理 | 只有调用方的 bug 才会碰到 |
| 18 | 被退役入口的桩一直留到卸载 | ③：每个几百字节，触发时静默退出 0 | 这是生存期规则第 2 条的设计，换来任何注册指向的文件都在 |
| 19 | 用户在主链根的入口名下放了一个悬空链接 | ①：链接处不写（动作表），注册仍指向它，每次触发退出码 2、拦住工具调用，直到用户删掉链接再装一次；输出点名这个链接 | 人为构造：要用户自己在 OS 的入口名下放一个指向不存在目标的链接 |
| 20 | Codex 适配器切换 `CURRENT` 之后、写回执之前中断，重跑 | ③：重跑时 `CURRENT` 已是这一版，回执里的上一版仍是更早那一版，刚被替下的版本不再记作上一版，可能在 24 小时后被清理：回退目标丢失，不拦操作、不丢数据 | 要在两次小文件写入之间被杀；Codex 侧没有回退命令，上一版只用来保留目录 |

**后续项（各自另建任务，不在本任务内做）**

1. **已做**（任务 b7775d52）。`scripts/uninstall.py` 的注册匹配原是宽匹配（命令里出现 `send_event`、`ai-team-os` 等字样即算），会撤掉别的工具的同名 hook，也会撤掉用户放在主链目录里的自己的 hook。按 git 历史清点，写进配置目录 `settings.json` 的 OS 注册只有两族：主链目录下的脚本（`/hooks/ai-team-os/<脚本>`：`install.py` 自 2026-03-21 起写绝对路径、2026-10-27 起在 POSIX 上写 `${CLAUDE_CONFIG_DIR:-...}`；插件自愈自 2026-07-22 起同形；版本目录后注册指向同名入口桩，拼写不变），以及已退役的 `scripts/install.py` 写的包模块形 `"<解释器>" -m aiteam.hooks.<名字> [参数]`（2026-07-04 至 07-22 实际生效，覆盖 v1.7.0 至 v1.10.2；在那之前，除非克隆目录恰好名为 `ai-team-os`，它在第一步就因目录布局崩溃、不写注册；此后再无安装器改写这些条目）。判定收在 `hook_versions.hook_script` 一处：返回命令跑的 OS 脚本名，两族拼写都认，包模块形只认命令开头的解释器紧跟 `-m aiteam.hooks.<名字>`，参数里出现这串字不算。调用方只保留自己的名单：`install.py` 的 `_is_our_hook`（安装、资产清单，卸载器删掉自己的名单改调它）用 `HOOK_SCRIPTS` 加 `RETIRED_HOOK_SCRIPTS`，插件自愈用版本清单加 `RETIRED_HOOK_SCRIPTS`，主链清理用主链目录清单里的文件名。所以更新与插件自愈时也会撤掉包模块形的旧条目、按当前注册面重建一次（这些机器上原先每个事件触发两次）。`auto_install` 与 `session_bootstrap` 各有一个 `_main_chain_registered`，问的是「主链目录有没有被注册」（包模块形不跑主链，不能算），不是「这条是不是 OS 的」，不改。
2. W5（插件在包版本落后时覆盖源码主链）是读代码所得，未复现。本设计的归属检查会顺带消除它；施工时先按现状写出复现用例，再让它随改动变绿。
3. **已做**（任务 7dc6fb79）。`auto_install` 在包版本落后时用 `pip install --upgrade` 从远端装包，会替换源码安装的可编辑安装。现在先判包的归属：pip 记录（PEP 610 的 `direct_url.json`）说它是某棵源码树的可编辑安装，或本配置目录的主链归源码安装（`_chain_owner`，与主链写入同一条归属规则），就不调 pip，只往 stderr 写一行该跑的命令。首次安装（包不存在）不受影响。
4. Codex observer 目录里历次更新留下的 `.bak-aiteam-*` 备份没有清理规则。
5. 支持模块名单（`HOOK_SUPPORT_MODULES`）是否改为「目录里除插件专用入口外的全部文件」：能少维护一份名单，但会让 I22 的那条判据落空，属于减法，单独议。
6. 文档同步：`docs/agent-templates-v2-design.md` §10.4 的生成段由 I37 重新生成；`docs/codex-adapter-lifecycle-design.md` 与 `docs/config-dir-compat-design.md` 里描述平铺布局的句子随施工改。
7. **Codex 卸载时 observer 的桩照旧全删**（维护者 2026-12-01 裁定，任务 fd2994e3）。Codex 会话不重读 `hooks.json`（3.5 生存期规则第 1 条），卸载删掉桩之后，还开着的 Codex 会话里每次触发 hook 都退出码 2，`PreToolUse` 会拦下工具调用，直到会话重启。卸载的预览与实跑在删除之前都打印中英两行提示，请用户先重启或关掉还开着的 Codex 会话（`codex_adapter.SESSIONS_HINT`，各在 160 列以内）。

**后续 1、3 施工记下的剩余风险**（2026-12-02，判据同上表）

| # | 情形 | 后果档 | 为什么不写代码 |
|---|---|---|---|
| 21 | 只在开发期出现、未进任何发版的两种注册拼写：2026-03-21 当天 `install.py` 写的克隆目录形（`<克隆>/plugin/hooks/<脚本>`），2026-04-02 `scripts/install.py` 写的 `~/.claude/plugins/ai-team-os/hooks/<脚本>`；以及 `scripts/install.py` 2026-07-21 当天加过、不在 OS 名单里的一个模块名（v1.2.0 的 `context_monitor` 另见第 29 行） | ②：卸载与更新不再认它们，条目留在 `settings.json`；脚本或包不在后，每次触发报一次非阻断错误，用户手删即止 | 没有发版带出过，只可能在当时的开发机上 |
| 22 | 用户照 `plugin/hooks/turn_end_guard.settings.example.json` 手写的 `python3 -m aiteam.hooks.turn_end_guard` 注册 | ③：名字在 OS 名单里，更新时被当作 OS 的旧条目撤掉，由主链的同名入口代替（主链自 2026-09 起自己注册它，原先每次判停跑两遍），卸载时一并撤掉 | 跑的是 OS 自己的 hook，示例文件本身属于另议的退役项 |
| 23 | **已做**（返修）：插件自愈原先只认主链拼写，不认包模块形；判定收进 `hook_versions.hook_script` 后插件自愈也撤包模块形的旧条目 | 无 | 无 |
| 24 | 源码安装（或 Codex 适配器、开发者自己 `pip install -e`）同时启用了版本更高的市场插件 | ②：插件不再替换可编辑安装，包停在旧版；会话里没有可见提示，只有 `claude --debug` 能看到 auto_install 写到 stderr 的一行，写明该跑的命令：在那棵源码树里运行 `python3 install.py --update`（Codex 适配器是 `python3 scripts/codex_adapter.py upgrade`）。现有的发现途径：包落后于最新发布时 E09 会出现，但安装方式按插件判，给的是更新插件的命令；装了 Codex 适配器时 E15 会让较旧的一侧升级；`/os-doctor` 不比较插件版本与包版本 | 按审查分级标准是特定配置、后果一般，只记风险，不为它加提示条目（2026-12-02 派工裁定） |
| 25 | 包的 pip 记录缺失或不是 PEP 610 的形状（pip 20.1 之前的可编辑安装、手工拷进 site-packages 的包），且本配置目录的主链不归源码安装 | ①：仍按插件自己的包升级，替换掉它 | 构造档：本项目要求 Python 3.11 以上，随附的 pip 都写这份记录 |
| 26 | 用户自己的 hook 命令在参数里带着主链目录下 OS 脚本的路径（如 `mytool --watch <配置目录>/hooks/ai-team-os/send_event.py`） | ①（致命，人为构造）：更新与卸载把这条当 OS 的撤掉，用户在 `settings.json` 里看到自己的条目没了 | 主链路径形自 2026-03 起就按子串认领，本次没有放宽；要人为把 OS 脚本路径写进自己的命令 |
| 27 | 源码安装的用户把源码树搬走或删掉，pip 的可编辑记录还指向旧位置，包导入失败 | ②（一般，特定配置）：插件自愈把包当作没装，下次开会话时从远端首装一次，替换掉可编辑安装，改源码不再生效；在新位置的源码树里跑 `python3 install.py --update` 即恢复 | 首装分支原来就是这样，判不出「搬走了」还是「从没装过」 |
| 28 | 跑过源码安装、数据目录里留着它的机器级记录（`install_path.txt`），之后只用插件，而本配置目录的主链装在归属记录出现之前、自己没有记录 | ②（一般，特定配置）：插件不再升级包，包停在旧版，只有 `claude --debug` 里一行 stderr 让去源码树跑 `python3 install.py --update` | 与主链写入用同一条归属规则（`hook_core.main_chain_owner`），旧的机器级规则只保留一个版本，不另开例外 |
| 29 | v1.2.0 在名为 `ai-team-os` 的克隆目录里跑 `scripts/install.py` 写下的 `-m aiteam.hooks.context_monitor` | ②（一般，特定配置）：这个模块名不在 OS 名单里，更新与卸载都不撤；模块早已删除，用户每次提交提示词都看到一条非阻断的 hook 报错，从 `settings.json` 手删该条即止 | 原来就没撤；按审查分级只记风险 |
| 30 | Windows 上源码树放在网络共享（`\\server\share\...`）的可编辑安装 | ②（一般，特定配置）：闸门照常不升级，但 stderr 那一行里的源码树路径丢了服务器名，照着找会找错目录 | 只影响 `--debug` 里的提示文字，不影响判定 |
| 31 | 包模块形只认命令开头、文件名为 python 后接字母、数字、下划线或点的解释器（`hook_versions._MODULE_FORM`）：v1.2.0–v1.10.2 用文件名带连字符的解释器（如 `python3.11-dbg`）装出的旧注册；或文件名合这个形状的用户脚本（如 `python_guard.py`）、参数里正好带 `-m aiteam.hooks.<名>` | ①（致命，人为构造）：前者更新与卸载都不撤旧条目，旧包与任务都还在时旧 hook 照旧运行；后者这条用户自己的注册被当作 OS 的撤掉 | 用调试版解释器装 OS、或给自己的脚本这样起名并带这串参数，现实中没有人群；Codex 复核（recheck1）提出，按审查分级标准记风险，不再为它加规则 |

**Windows 验收（L17）记下的剩余风险**（2026-12-03，判据同上表；Windows 按审查分级标准算「特定配置」）

| # | 情形 | 后果档 | 为什么不写代码 |
|---|---|---|---|
| 32 | hook 与 MCP server 用 `localhost` 访问 API，Windows 把它先解析成 `::1`，而 API 只监听 `127.0.0.1`；Windows 上一次被拒的回环连接要约 2 秒才报错，之后才退到 `127.0.0.1`。CI 实测：同一个只监听 `127.0.0.1` 的服务，经 `localhost` 一次请求 2.02 秒，经 `127.0.0.1` 不到 1 毫秒 | ②（一般，特定配置）：hook 照常跑完，每次调 API 多约 1.8 秒（`send_event` 1.8 秒，Linux 上 0.07 秒）。每次工具调用前后各一次；`PermissionDenied` 的入口 4.3 秒，离它 5 秒的超时很近，机器更慢时会超时，丢掉那一次的恢复提示；回退到 v1.17.1 后会话开始的 `session_bootstrap` 12.9 秒（超时 15 秒） | **已修**（v1.18.0，维护者批准）：客户端的回环地址收成 `hook_core` 路径段的一处，`API_HOST = "127.0.0.1"`、`DEFAULT_API_PORT` 与 `api_url_for(port)`；三份 `hook_core`、`send_event` 与 `user_notice` 各留一份钉值的兜底，其余 hook 入口、MCP 的 `_base`/`_autostart`/`infra`、迁移、sync、CLI、`os-watch.sh` 与脚本都经它（包内经 `aiteam.paths`）取，机检 I30b 钉住；用户显式给出的地址原样使用，监听地址不变。回环请求一律直连、不走环境里的代理：改成 `127.0.0.1` 后，`HTTP_PROXY` 加 `NO_PROXY=localhost` 的机器上请求会被送进代理（urllib 按名字匹配 `NO_PROXY`，`localhost` 盖不住 `127.0.0.1`；交叉审查发现），所以客户端一律经路径段的 `open_api` / `api_opener` 发请求（目标是回环就直连，其余主机照旧走代理），机检 I30b 的第二个棘轮钉住 `hook_core` 之外直接调 `urlopen` / `build_opener` 的行数，用例 `tests/unit/hooks/test_api_address.py` 以假代理覆盖 `send_event`、MCP 健康检查与 Codex 派单核对。证据：生命周期验收加一项「`send_event` 一次调用中位低于 1.0 秒」；CI 运行 #57 的 Windows 上新装、从 v1.17.1 更新、回到本提交三段中位 0.25、0.33、0.33 秒，同次回退到 v1.17.1（旧 hook）那段仍为 1.74 到 1.80 秒；#58、#59 同样三段全过（#59：0.27、0.25、0.25 秒），macOS 与 PEP 668 容器上中位 0.06 到 0.10 秒；反向验证 #56 把 `API_HOST` 临时改回 `localhost`，这一项在 Windows 上三段全红（1.77、1.78、1.75 秒） |
| 33 | API 没在跑时，Windows 上被拒的连接同样要约 2 秒，hook 的请求按「超时」而不是「连不上」归类 | ②（一般，特定配置）：提示词时给的是「启动简报内容暂时没送到，会在后续消息里继续补发」，而不是 E01「服务未启动」；每个调 API 的 hook 多等约 2 秒。四个按「连不上」断言的用例在 Windows 上跳过（`_notice_fakes.REFUSAL_IS_SLOW`） | 同第 32 条，收回环地址也不能消除（拒连本身就慢）；改归类要按耗时猜，不做 |
| 34 | Windows 没有 `flock`：会话记录的比较与改名（`user_notice._replace_if_unchanged`）不加锁 | ③（轻微，特定配置）：同一会话的几个 hook 同时写同一份记录时，后写的可能盖掉先写的计数，一条提示多说一次或一次简报重发。64 路并发用例在 Windows 上跳过 | 底座就是如此（函数说明里写明）；要并发写同一会话的同一份记录 |
| 35 | Windows C 运行库的 `O_APPEND` 是先定位再写，不是一次原子追加：本地记录文件（`notice-local.<宿主>.jsonl`）并发追加时一行可能盖掉另一行 | ③（轻微，人为构造）：丢一条本地记录（API 不在时的提示、同意记录） | 要两个进程在同一瞬间追加；48 路并发用例在 Windows 上跳过 |
| 36 | Codex 适配器在 Windows 上：`install` 以退出码 1 拒绝（「完整 Codex 按需安装目前仅支持 POSIX」），Codex home 与用户目录里不写任何文件；经管道运行时这些中文提示进 stderr，显示成 `\uXXXX` 转义 | ②（一般，特定配置）：用户在 Windows 上装不了 Codex 适配器，README 写明要 POSIX；管道里看不懂拒绝原因，控制台里正常 | Codex 侧 Windows 不在本版支持范围；CI 的 windows 作业每次记录一遍（不当闸门） |
| 37 | 加 `.gitattributes`（`eol=lf`）之前、在 Windows 上按 `core.autocrlf` 检出的源码树：工作区文件是 CRLF。写桩用 `hook_versions.stub_bytes()`（去掉 CR），与账本一致；E13（`codex_copies`）算的是源码树里 `entry_stub.py` 的原始字节 | ③（轻微，人为构造）：E13 会把这类树装出的 Codex 桩报成落后，而 Codex 适配器在 Windows 上装不了，要把 CRLF 检出搬到 POSIX 上再装 Codex 才碰得到 | 人为构造；新克隆与之后改到的文件都是 LF |
| 38 | v1.17.1 的安装器在 Windows 上经管道运行（被别的程序调用、输出被重定向）时，第一次打印中文就以 `UnicodeEncodeError` 退出；在控制台里正常 | ②（一般，特定配置）：只影响旧版自己的安装；本版 `install.py` 一载入就把输出切成 UTF-8，旧版更新器拉到本版之后打印的都是新安装器的输出，CI 上经管道的更新路径全绿 | 旧版代码改不了；验收里旧版的安装按控制台方式跑（`PYTHONIOENCODING=utf-8`），更新照常经管道 |

## 9 施工偏差与剩余风险（2026-11-30 施工）

### 9.1 偏差

**只读判断按桩账本。** `hook_versions.current`、`hook_versions.pruning`、`hook_versions.removal` 判断一个文件是不是桩，只看 `hook_versions.STUB_SHA256`，不读 `entry_stub.py` 的字节。版本目录里没有 `entry_stub.py`，从版本目录运行的 `uninstall_main_chain` 以前因此抛 FileNotFoundError。写桩的一方（安装器、插件自愈、E11）身边有 `entry_stub.py`，照旧用它的字节。3.3 已写「桩的归属用账本规则」，这里是把只读的一方也统一到它。

**`current()` 返回结构化问题。** 问题是 `hook_versions.Note(path, state, reason, link)`，state 取 missing、stale、modified、linked、unknown、users。用户放在入口名下的链接或文件进 `Status.kept`：点名，不算链的问题；判据与 `plan` 保留它们时用的是同一个 `hook_versions._entry`。E11 把 `kept` 映射进预览的 skipped（`installed_copies.SkippedCopy` 加 `reason`，`link` 可空），否则 E11 会一直报「hook 链落后」，而同步什么也不写。E13（`codex_copies`）改按 `Note.state` 映射变体，不再解析文本。manifest 缺失与损坏分开：缺失是 missing，更新会补写；损坏是 modified，更新会拒绝。

**`removal()` 点名被删版本目录里的用户文件。** CC 与 Codex 共用 `hook_versions.Removal.name_strays`。按名字删（`known`）只在链还是平铺布局时适用；切到版本目录后，根上的文件只有两种算 OS 的：桩（按账本）与某个 manifest 记着的字节。

**退役入口随平铺迁移一起换成桩。** 平铺迁移与入口退役在同一次更新里发生：被退役、但仍被注册的入口也换成桩（静默退出 0），直到注册撤掉。CC 侧是 `hook_versions.plan(..., retired=...)`：`install.py` 传 `RETIRED_HOOK_SCRIPTS`，E11 从基线 `install.py` 的字面量取，插件自愈用 `auto_install.py` 自己的退役名单。Codex 侧由适配器按 hooks.json 里本 observer 的注册集判定。5.2 第 4 步只写了「入口」，没覆盖退役入口；不改的话，legacy 版本被清理后会留下指向不存在脚本的注册（退出码 2）。真实进程用例 `tests/integration/test_codex_observer_versions.py` 的 `test_an_entry_retired_while_a_flat_install_migrates_keeps_a_stub_as_long_as_it_is_registered` 改前红。

**适配器 `status` 按 docstring 判失败。** 只有缺失（桩、版本目录里的文件）算失败；旧版的桩、用户改过的桩、链接、读不出的文件只点名。

**`update_json` 加 `preview`。** 卸载器的 dry-run 直接用 `hook_versions.update_json(..., preview=True)`，卸载器里那份预览的重复实现删掉。卸载遇到 settings.json 在用户链接处，仍以退出码 1 结束（保留，Leader 裁定）。

**新增共享模块 `src/aiteam/services/codex_release.py`。** 纯标准库，给出 Codex observer 一版的文件集（`hook_files`、`SHARED_MODULES`）与版本号（`project_version`）。适配器、E13、I28 原先各有一份实现，改为都用它。

**`/os-doctor` 的 hook 链一段不另写判定。** 它读 `python3 -m aiteam.hooks.hook_versions`：hook_versions 新增的只读 JSON 输出，内容就是 `current()` 的结论。

**I20 的判据来源。** `install.py` 的技能、命令、`loop.md` 改经资产账本（`classify_assets`）取源后，机检改从 `agent_template_ledger.shipped_assets` 实际取用的顶层名推出这三项，判据不放宽。

**I11 与备份后缀。** `codex_runtime.py` 的备份后缀改用按路径加载的 `aiteam/clock.py`（这个脚本不导入 aiteam 包）。

**生成器防护。** `scripts/gen_agent_templates.py` 拒绝把账本写到生成所用的源码树之外。施工期间有一条测试只改了 `ROOT`、没改 `ASSET_LEDGER`，生成器拿临时目录的源把真实的资产账本写坏过一次；测试已修，账本已重新生成。

**L13 的实现。** 在卸载进程里装审计钩子：每次删除、改名、删目录之前，检查 settings.json 注册的主链脚本都还在，并按 Claude Code 的方式运行下一条已注册命令，要求不出现退出码 2。

**L9 加了 W5 情形。** 插件版本领先、pip 跑不了。不加的话，撤回实验「插件不查归属就写主链」不会让 L9 变红：版本不领先时插件根本不走同步。

**L15 的测法。** 整进程计时在并行测试负载下会上下摆动数毫秒，盖过约 1 ms 的开销（并行时出现过 2.3 ms、3.8 ms 的假红，也是前一轮三文件同跑时那 1 条失败的来源）。改为在测试进程里计时桩自己多做的事（编译桩、读 `CURRENT`、判目录、解析并编译入口），减去直接编译入口，取多批的最小值，阈值仍是 2 ms。空闲机器上整进程测得的 CPU 中位差约 0.7 ms。

### 9.2 剩余风险（接受）

1. **被杀的写入会留下一个临时文件。** `managed_paths` 的原子写先写 `.<文件名>.<12 位十六进制>` 再改名；进程在两步之间被杀，临时文件留在原处。不影响运行，下次写同一文件也不会清它。
2. **从 v1.17.1 第一次升级只切当前一个配置目录。** v1.17.1 的更新器在内存里按旧签名调 `register_hooks(project_root)`，多配置目录两段式（D3）从新的更新器起才生效；其余配置目录在各自下一次更新时迁移。
3. **L17 已验证**（2026-12-03）。CI 的 windows 作业（windows-latest，Python 3.12）跑 `scripts/check_install_lifecycle.py`：新装、从 v1.17.1 经它自己的更新器升级、回退期间另一个进程占着 `CURRENT`、再更新回来，32 项全过，每段的 27 条 hook 命令经 Git Bash 运行都退出 0（私有仓 CI 的 windows 作业自运行 #47 起每次全绿：#47、#48、#50、#51）。同一脚本在 PEP 668 容器（Ubuntu 24.04）上同样全过；macOS 上本机在内核沙箱下全过，CI 的 macos-lifecycle 作业用 Homebrew 的 python3（3.15，带 PEP 668 标记）在 #50、#51 全过。为此改的：`managed_paths` 把目录联接（junction）当链接，Windows 上替换前清掉目标的只读位、目标被别的进程占着时按递增间隔重试最多 5 秒（`_move_into_place`）；入口桩的字节按 LF 计（`hook_versions.stub_bytes`），`.gitattributes` 让所有文本文件以 LF 检出；安装器、更新器、卸载器一载入就把输出切成 UTF-8，hook 按 UTF-8 读 stdin，模型运行的 `hook_versions` 与 `uninstall_main_chain` 按 UTF-8 输出。Windows 上剩下的记第 8 节第 32 至 38 条。
4. **`codex_runtime` 两次解析 Codex home。** `configure` 与 `directory` 各自解析一次，两次之间链接若被改指向，运行目录与配置会落在不同的物理 home。

### 9.3 撤回实验结果

对应 6.2。补丁与脚本不入库。

| 撤回 | 结果 |
|---|---|
| W1 桩不重绑 `__file__` | L1、L6 红 |
| W2 桩每次加载兄弟模块时重读 `CURRENT`（忠实变体：按路径加载时重定向到当时的 `CURRENT`） | L6 红（进程内出现 A/B 混用） |
| W3 版本目录就地覆盖 | L5、L6 红 |
| W4 `CURRENT` 先截断再写 | L6 红 |
| W5a 注册先于桩 | L5 首装 3 个边界红 |
| W5b 桩先于撤注册删除 | L13 红 |
| W6 资产先写、指针后切 | L5 更新 3 个边界红 |
| W7 清理不留上一版 | L7 红 |
| W8 资产写入换回 `shutil.copy2` | L11「命令×文件是链接」格红；I37 报 `install.py` `_apply_copies` 的写原语 |
| W9 读不出的 settings.json 当空对象 | L12 两处红（`user_files` 与 `matrix`） |
| W10 插件不查归属 | L9（W5 情形）与 `user_files` 的 self_heal 红 |

### 9.4 合入前审查返修（2026-12-01）

Codex 审查 8 条阻断，按两个机制收口，规格先改（3.5 生存期规则、3.7 一个分类、3.8、3.9、第 8 节），再修。本节记的是当时的做法；表中第 1、2、3、5、7、8 条的大部分代码已在第三轮删去（9.5），现行规则以第 3 节为准。

| # | 位置 | 档 | 结论与修法 |
|---|---|---|---|
| 1 | `hook_versions.plan`（D7） | 现实档，改前真实进程复现：用户写在 `send_event.py` 的文件被当成 legacy 版本接管、换成桩 | 机制乙：新增 `written_flat`，按名字接管只在平铺布局（无 `CURRENT`，或归属记录没有 `previous` 键）；`current()` 同一判据，旧安装器重写过的链报 `flat` |
| 2 | `hook_versions.prepare`、`commit`（W5） | 现实档（插件会话启动自愈与源码安装并发，迁移期可遇） | 机制乙：归属以写入时磁盘上的归属记录为准，`prepare` 开头、写归属记录前、`commit` 写 `CURRENT` 前各重判一次（`_owner_now`） |
| 3 | `hook_versions.pruning`（D4） | 现实档（并发安装器之一切回两天前的目录） | 机制甲：年龄按版本目录自身的修改时间；清理逐文件重读 `CURRENT`（`Removal.spare`，被切到的目录记 `in_use` 保留）；`commit` 切换前后各补齐一次（`_complete`） |
| 4 | `scripts/uninstall.py` 删链 | 现实档，真实 Claude Code 复现：卸载后紧接的两次工具调用被 `PreToolUse` 拦下 | 机制甲：`hook_versions.remove(registration_file=...)`：注册仍指向将删文件或读不出时整条链不删；否则等注册文件改动满 `SETTLE_SECONDS`（5 秒）再删；`uninstall_main_chain` 同用 |
| 5 | `codex_adapter._restore` | 构造档（要事务在写完 hooks.json 之后失败），同属生存期规则，按规则修 | 机制甲：逆序恢复；已写过 hooks.json 时本批新桩保留（`_named_stubs`） |
| 6 | `codex_runtime.child_main` | 构造档 | 不修，记第 8 节剩余风险第 8 条，后续任务 2a73df67 |
| 7 | `managed_paths.inspect` | 现实档，改前真实进程复现：安装器抛 `NotADirectoryError` 中断，`loop.md` 未装 | 机制乙：上一级不是目录算 `unknown`（`Seen.reason` 写明哪一级），资产行点名、其余照常 |
| 8 | `install._merge_server` | 现实档，改前真实进程复现：`mcpServers` 列表被换成对象 | 机制乙：形状不对抛 `UnmergeableError`，`update_json` 记 `unknown` 不写；`merge_registration` 对 `hooks` 与事件列表同规则 |

其余随本轮做的：`--rollback` 改为先切 `CURRENT` 再改归属记录的 `previous`（切换时目标仍是上一版，清理不会删它）；L6 每个进程断言生存期内看到过一次切换（`switched`）；L14 新增「两根切换之间被杀」；L13 加会话缓存模型（撤注册后 1 秒内会话仍跑旧命令）；E13 文件集改用 `codex_release.hook_files`；测试进程 `sys.dont_write_bytecode`，`install_box` 子进程 `PYTHONDONTWRITEBYTECODE=1`；测试默认 `AITEAM_HOOK_SETTLE_SECONDS=0`，生存期用例自设。

撤回实验：机制乙整体撤回，新用例 5 条红（D7、W5、上一级是文件、`mcpServers`、`hooks` 形状）；机制甲整体撤回，D4 竞争、Codex 回滚、L13 红；另用真实 Claude Code（假 Messages API）跑卸载，撤回后紧接两次工具调用被拦，修后零报错。

偏差：全局配置文件（`.claude.json`）读不出时仍是 `[WARN]` 并退回项目级 `.mcp.json`，与 3.8「以失败结束」不一致，沿用前任实现未改。Codex 卸载删桩的时机当时待拍板（任务 fd2994e3），行为不变；结论见 9.5。

### 9.5 第三轮：净简化（2026-12-01）

Codex 复核给出 5 条阻断与 2 条后续，其中 3 条与第一轮的 2、3 条同属安装器之间的并发。第二轮施工一度为此引入安装器锁；维护者随后指出逐条补边角规则正在让代码腐化，Leader 按边角规则清单（报告 7c8b69c0）裁定（任务 memo 1e61905b）：不加锁，只为「现实中会碰到、后果是拦住工具调用或写坏、删掉用户数据」的情形保留代码，其余删掉并写进第 8 节（第 8 至 18 条；第三次复核又记下第 19、20 条）。

**删掉的代码**

| 规则 | 原位置 | 去向 |
|---|---|---|
| 安装器锁（`lock`、`Lock` 与取锁、等锁、强制持锁的全部调用） | `hook_versions` 与六个调用方 | 不引入（3.5）；并发窗口记第 8 节第 8、9 条 |
| 归属三处重判、清理前逐文件重读 `CURRENT`、切换前后补齐 | 第一轮的 `_owner_now`、`Removal.spare`、`_complete` | 第二轮已删；归属只在 `plan` 判一次，完整只在 `switch` 核一次 |
| 更新清理按注册与静置时间删桩（`_stubs_kept`，`prune` 的 `registration` 参数） | `hook_versions.pruning` 与安装器、自愈、E11 | 并成一条：清理永不删桩，桩只由卸载删（3.5 生存期规则第 2 条） |
| Codex 回滚保留本批新桩（`_named_stubs`、`_restore(keep=)`） | `codex_adapter` | 第 8 节第 11 条；逆序恢复保留 |
| `mcpServers`、`hooks` 形状检查与 `UnmergeableError` | `install._merge_server`、`merge_registration`、`update_json` | 不做形状判断；合并抛出的异常由 `update_json` 一处映射成 `unknown`（调用方传 `key` 只为点名），不报 traceback；第 8 节第 13、14 条 |
| 卸载与 Codex 读注册时 `null` 视为缺失 | `hook_versions.registration`、`codex_adapter._load_hooks` | 第 8 节第 15 条；合并侧本来就按缺失处理 |
| 按名字接管只限平铺布局（`written_flat`） | `hook_versions.plan`、`current` | 回到按名字接管；第 8 节第 16 条 |
| 上一级是文件时写明哪一级（`Seen.reason`、`_not_a_folder` 与它在报错里的贯穿） | `managed_paths`、`hook_versions`、`agent_template_ledger` | `NotADirectoryError` 归 `unknown`，不点名哪一级；第 8 节第 12 条 |
| `write_owner` 校验 `installed_by` | `hook_versions.write_owner` | 第 8 节第 17 条 |

**保留的规则**：卸载等注册静置 5 秒（生存期第 3 条）；注册仍指向链时整条链不删；插件不写源码主链（W5 本体，`plan` 判一次）；读不出的注册文件不写回；链接处不写不删；平铺迁移时退役入口也换成桩；manifest 缺失与损坏分开。

**复核各条的去向**

| # | 复核意见 | 处理 |
|---|---|---|
| 1 | 插件补齐期间源码安装接管主链，插件仍切版本 | 第 8 节第 8 条（②） |
| 2 | 卸载等待期间被重新注册仍删桩，退出码 2 | `remove` 改为等待之后再读注册（零净行），等待期间注册回去的链不删，卸载算未完成（退出码 1）；剩下的毫秒级窗口记第 8 节第 10 条。单元与真实进程用例改前红 |
| 3 | Codex 适配器自己写 `CURRENT`，没走统一切换 | 适配器的 `CURRENT` 经 `hook_versions.switch`（核完整再写），清理经 `prune`；并发落空记第 8 节第 9 条 |
| 4 | 覆盖显式 `null` | 不算阻断（维护者裁定）；3.8 只写合并侧，其余记第 8 节第 15 条 |
| 5 | 测试的 MCP 兜底可写进工作树 | `install_box.Box` 的安装器默认从盒内的检出副本运行（`Box.checkout`）；用例改为全局配置读不出时兜底落在盒内副本 |
| 后续一 | 回退切完指针后中断，重跑被拒 | 归属记录先记下目标（`rollback_to`），再切换，再去掉；切换前、切换与写记录之间两处被杀的用例改前红 |
| 后续二 | L14 缺「两根先备齐、再切换」的断言 | 在第一次切换的那一刻记下两个根的版本目录与归属记录，断言两个根都已完整、`previous` 已写 |

另随本轮：Codex 卸载的预览与实跑在删除前打印中英两行提示（第 8 节后续 7，维护者裁定，任务 fd2994e3）。

撤回实验：清理按旧的生存期规则删桩，`test_a_cleanup_never_deletes_a_stub` 红；`remove` 改回等待之前读注册，`test_remove_reads_the_registration_after_its_wait` 与真实进程的卸载等待用例红。

**第三次复核（7 条）的去向**

| 复核意见 | 处理 |
|---|---|
| 插件夺回源码链（§8 第 8 条） | 维持：两个操作要在秒级窗口内交错，按人为构造处理 |
| 等待之后读注册与删除之间又被注册（§8 第 10 条） | 维持：同上 |
| 定制单入口后回退丢其余钩子 | §8 第 16 条改写后果档：hook 静默不跑，E11 报链落后，不拦操作、不丢数据 |
| 注册指向悬空的入口链接会拦工具 | §8 第 19 条：人为构造 |
| Codex 切换后中断，重跑漏记上一版 | §8 第 20 条：回退目标丢失，不拦操作、不丢数据 |
| `scripts/update.py`：切链失败的配置目录仍写入新版资产 | 修：该目录第 6 步的资产不写、点名，按未完成处理（退出码 1）；单元用例 |
| Codex 适配器版本目录预检与版本库重复 | 修：改用 `hook_versions.lacking`（原 `_lacking`，`plan` 用的同一条判定），删掉适配器里的那份 |
