---
name: os-release
description: 发布 AI Team OS 新版本的完整清单——预检与本机安装验收（含远程测试机全量）、依赖漏洞分流、版本七处锁步、中英双语 CHANGELOG、双份 dist 构建、私有术语扫描、commit、tag（说明即 Release 标题）、双仓推送、核对 workflow 自动建的 GitHub Release 条目与 latest 徽章、事后核对（含公开仓 CI 结论，红了出补丁）、收尾对账。当准备发版、补建漏掉的 Release 条目、或核对已发版本的线上状态时使用。
---

# OS Release — 发版清单

## 为什么有这份清单

机检管得住的部分不用你记，跑一条命令即可。这份清单只管**机检管不住的部分**，以及
**谁按哪个按钮**。

历史上同型漏项两次：**tag 推了、GitHub Release 条目没建**，访客主页的 latest 徽章
因此卡在旧版本两周。现在条目由公开仓的 Release workflow 收到 tag 后自动建，但别把
"tag 推完"当成发版完成——第 10 步核对过条目才是。

## 执行分工（硬约束：发布流水线必须可中断）

谁执行哪一步以任务墙「授权与例外登记」（任务 cd7928c5）为准。本节只转述，括号里是登记 id；登记改了，
以登记为准。下文各步凡涉及用户执行或经授权由 Leader 执行的写操作，写作「见执行分工」。

| 步骤 | 谁执行 |
| --- | --- |
| 1–6 准备与校验 | Leader 全权（5166c8c0） |
| 7 commit · 8 tag（都在本地） | Leader 执行，但**先把 `git diff --stat` 与拟好的 message 交用户批准**：自审后提交合入（459d1d27）不含 tag 与正式发版 |
| 7b 远程测试机全量；含无法撤销的改动时加跑 `ci/**` 完整矩阵 | 全量与核对 CI 结论由 Leader 做（5166c8c0）；私有仓 `ci/**` 分支的推送与删除由 Leader 执行，不强推（f80b123c） |
| 9 推送前覆核 · 双仓推送 | 覆核由 Leader 做；发版推送（两个远端的 master 与 tag）**用户执行**，Leader 只把命令准备好打印出来（e0a26315；私有仓 master 的日常推送 a5fec509 不含发版） |
| 10 Release 条目 | 公开仓的 Release workflow 收到 tag 自动建；Leader 只读核对；create、edit、`--latest`、重跑 workflow **用户执行**（e0a26315） |
| 11 事后核对 | Leader 只读核对公开仓 CI（红了当场建补丁版本任务）、重启本机 API（5166c8c0）、在主 checkout 跑 `install.py --update`（b93b0fef）；重跑公开仓 CI **用户执行**（e0a26315） |
| 12 收尾对账 | Leader 只读列出；要写的按授权与例外登记另做 |

不要代替用户推送发版或 publish，也不要在批准前做发版提交、打 tag。

---

## 1. 预检全绿

```bash
bash scripts/preflight.sh          # 发版必须跑全量，不要 --fast
```

五道门禁：`ruff check src/ tests/` → `dashboard npm run lint` → 前端实时事件回归
（`npm --prefix dashboard test`）→ `check_invariants.sh` → `pytest tests/unit/`。
**机检条目数以脚本输出为准**，别在别处写死范围。

preflight 不含、发版仍要跑的两项：`pytest tests/integration/` 全过；
`uvx --from build pyproject-build` 产出 .whl 与 .tar.gz 无错（不往系统安装 build；
已有 build 的环境也可用 `python -m build`），再运行
`python3 scripts/check_sdist_contents.py dist/ai_team_os-*.tar.gz` 检查实际归档成员。
它拒绝本地 Python 环境、node_modules 与开发缓存/构建产物，并确认安装、源码、测试及
`plugin/dashboard-dist` 关键分发文件仍在，同时输出压缩字节数与成员数供核对；构建成功或
体积正常均不能代替内容门禁。

失败长这样：每项后面跟 `✗ <门禁名> 失败`，末尾 `✗ 预检未通过 — 修复后再 push`。
退出码非 0。

两处**既定豁免**：

- 未构建 `dashboard/dist` 的环境里 I3 输出 `⚠️ dist 目录缺失（未构建环境可忽略）`
  ——警告不拦。但发版必须构建（见第 4 步），所以发版时这条不该还是警告。
- I16 在 execpolicy rules 或 Codex 二进制缺席时输出 `⚠️ [I16] Codex execpolicy（...）`
  ——本期是占位状态，warn 不拦。它转成 ok 的那一天要留意：那意味着这台机器上真的跑了
  一次宿主校验，结论才有分量。

**用户生命周期验收**（每次发版都做）：新装一次、从上一个已发布版本更新一次，分别确认
更新后的代码、已安装的适配器、配置与运行中的服务实际生效；写明哪些变化自动生效、哪些
要重启或重新授信、哪些要用户显式启用。开发机上已应用、源码测试通过，都代替不了这一步。

三个平台由同一个脚本 `scripts/check_install_lifecycle.py` 走用户路径：新装；先装上一个已发布
版本，再用它自带的更新器更新到本版；回滚后再更新回来。每条路径都核对：安装器退出码为 0、
hook 注册面与版本目录、照安装器登记的命令拉起的 MCP 能列出工具并报本版版本号、API 报本版
版本号、pip 记录的版本。各平台的落点：

- **macOS**：发版前在本机跑一次，时机是第 7 步冻结提交之后、打 tag 之前，对着冻结的提交跑：

  ```bash
  SHA=<第 7 步冻结的完整 SHA>
  python3 scripts/check_install_lifecycle.py --ref "$SHA"   # 默认从上一个 tag 更新；全程在临时目录，macOS 内核沙箱拦住目录外写入与 8000 端口
  ```

  退出码 0 才算过。
- **Linux（PEP 668）**：Homebrew Python、Debian 12+ 与 Ubuntu 23.04+ 的系统 Python 都带
  EXTERNALLY-MANAGED 标记，裸 `pip install -e .` 会被拒。「AI Team OS CI」的 PEP 668 作业在
  Ubuntu 24.04 容器里以普通用户身份、用系统 python3 跑同一套路径，发版后在公开仓这次推送上
  跑，结论在第 11 步核对。v1.17.0 之前，这类解释器上的新装会装不上 aiteam 包，安装仍显示
  完成，MCP 却起不来，开发机上一直测不出来。它红了在本机复现：
  `python3 scripts/check_pep668_lifecycle.py`（需要在跑的 Docker，Colima 也行）。
- **Windows**：同一个 workflow 的 Windows 作业（windows-latest，hook 命令照 Claude Code 的
  方式在 Git Bash 下跑），同样发版后在公开仓这次推送上跑，结论在第 11 步核对。

Codex 装机面的严格对账也在这一步：每轮安装（新装、更新）完成后、打 tag 之前，跑

```bash
python3 scripts/check_codex_installed_hooks.py   # 验收用的是隔离 Codex 目录时加 --codex-home <该目录>
```

退出码必须为 0。漂移或仅装侧即退出码 1，先查清是没装上还是装侧被改过，不许带红打 tag。
check_invariants 里的 I28 只警告（用户 2026-10-16 裁定，任务 00a77472：提交前工作区必然
领先于安装），这里是它的严格版。输出 `[WARN] 本机没有 Codex 侧已安装副本` 表示这台机器没装
Codex 适配器，验收记录里要写明「未验 Codex 装机面」，不能当作通过。

把适配器装进隔离 Codex 目录再对账时（`codex_adapter.py install/update --codex-home <临时目录>`），
数据目录也要显式隔离，否则 update 的安装登记会写进真实数据目录的 `installs.json`（v1.18.1
实录多出一条指向临时目录的记录）。只换 `HOME` 不够：环境里继承来的 `AITEAM_DATA_DIR` 优先于
`HOME`，Windows 上 `~` 又由 `USERPROFILE` 决定、不看 `HOME`。所以在子 shell 里把
`AITEAM_DATA_DIR` 指到临时目录（不改调用方的环境）；空白的 Codex 目录里还没有 MCP 地址，
首装显式传一个隔离的本机 `--api-url`（不要指向在跑的 API），update 从首装写下的配置读它。
install 与 update 都先跑 `--dry-run`，由脚本核对预览里的数据目录与 `installs.json` 都在临时目录下；
核对不过或任何一步失败都立即中止，不会带着空路径或真实目录去装：

```bash
(
  set -euo pipefail
  ISO="$(mktemp -d)"
  mkdir -p "$ISO/codex"
  export AITEAM_DATA_DIR="$ISO/data"
  # 隔离端口的本机地址（经 aiteam.paths 拼，I30b）：安装只把它写进配置，不连它
  API="$(PYTHONPATH=src python3 -c 'from aiteam.paths import api_url_for; print(api_url_for(18765))')"
  python3 scripts/codex_adapter.py install --codex-home "$ISO/codex" --api-url "$API" --dry-run > "$ISO/install-preview.txt"
  grep -qxF "data dir $ISO/data" "$ISO/install-preview.txt"
  python3 scripts/codex_adapter.py install --codex-home "$ISO/codex" --api-url "$API"
  python3 scripts/codex_adapter.py update --codex-home "$ISO/codex" --dry-run > "$ISO/update-preview.txt"
  grep -qF "append $ISO/data/" "$ISO/update-preview.txt"
  if grep '^append ' "$ISO/update-preview.txt" | grep -vF "append $ISO/data/"; then
    echo "预览里有写到临时目录之外的安装登记，中止"; exit 1
  fi
  python3 scripts/codex_adapter.py update --codex-home "$ISO/codex"
  python3 scripts/check_codex_installed_hooks.py --codex-home "$ISO/codex"
)
```

也不要与生命周期验收同时跑：后者盯着真实目录，期间任何改动都判红。

## 1b. 依赖漏洞分流

依赖告警随来随按下面四步处理，发版前在这里确认没有挡发版的未决项（维护者 12-08 治理裁定第 18 项）。
告警来自公开仓的依赖告警与本机 `npm --prefix dashboard audit`。告警条数不作指标。

1. **分三桶**（名单的唯一落点是 `scripts/dependency_triage.py` 的 `BUILD_CHAIN` 与 `DEV_TOOLS`；改构建命令或
   增删开发依赖时同批改它，不改它的测试会红）：
   - 运行期与随包产物：Python 运行期依赖；`dashboard/package.json` 的 `dependencies` 连同它们的间接依赖（打进
     `plugin/dashboard-dist`）。哪份清单里都找不到的包按这一桶算。
   - 构建链，即发版构建会执行的包：前端构建命令（`npm run build`）用到的包连同它们的间接依赖；第 1 步打 .whl
     与 .tar.gz 时执行的 Python 打包后端。
   - 纯开发工具：其余开发依赖（前端的 eslint 一族与类型声明，Python 的测试与检查工具）。
2. **恶意包与被投毒的版本**：不论在哪一桶，立即处理，并请用户紧急裁定。
3. **运行期与随包产物**：高危及以上默认按可达处理，修好或写出不可达的证据才发版；已被利用的立即出补丁版本。
4. **构建链与开发工具**按影响分，判不了属于哪类的按挡发版处理：
   - 构建时执行代码、篡改或注入构建产物：与第 3 步同级，高危及以上挡发版；
   - 本机监听服务（开发服务器一类）暴露开发机上的文件或可执行代码：不挡发版，当天升级或停用该服务；
   - 其余：不阻断，优先移除不用的，随常规版本升级。

分桶与定步由脚本做，第 4 步的影响类别由人读过告警后用 `--judge` 给出：

```bash
D=$(mktemp -d); REPO=$(gh repo view "$(git remote get-url public)" --json nameWithOwner -q .nameWithOwner)
npm --prefix dashboard audit --json > "$D/npm-audit.json"                          # 有告警时退出码非 0，照常往下
gh api --paginate "repos/$REPO/dependabot/alerts?state=open" > "$D/dependabot.json"
python3 scripts/dependency_triage.py --npm-audit "$D/npm-audit.json" --dependabot "$D/dependabot.json" \
  --judge GHSA-xxxx-xxxx-xxxx=devserver   # 每条构建链或开发工具告警读过后给 build、devserver 或 other，可重复
```

输出按桶列出每条告警的步与处置，`HOLDS` 的就是挡发版的未决项，退出码 1；没判影响类别的高危及以上构建链或开发
工具告警也按挡发版列出，判完再跑一遍。退出码 0 才进第 2 步，脚本输出贴进第 7 步的提交说明。

## 2. 版本锁步七处

**I2 机检的五处**（漂移即红，`❌ [I2] 版本号漂移: ...`）：

- `pyproject.toml`
- `src/aiteam/__init__.py`
- `plugin/.claude-plugin/plugin.json`
- `plugin/.claude-plugin/marketplace.json`
- `.claude-plugin/marketplace.json`

**另两处由 I6 第①类硬等式盯**：`README.md` 与 `README.zh-CN.md` 的 announcement 行
（`> ⚡` 开头）必须含 `v<新版本>`，否则 `❌ [I6] README 数字漂移`。

**机检不覆盖、必须人眼看的**：`plugin/.claude-plugin/plugin.json` 里 `description`
文本中的数字（MCP 工具数、生命周期事件数）。v1.11.1 那次人审抓到的唯一实锤就在这里
——两处数字腐烂了整整一个版本。

README 里的其余数字（工具数/页面数/端点数/测试数）由 I6 对照实测校验，**按实测改，
不要按记忆改**。

## 3. CHANGELOG 中英双语同步

- 英文 `CHANGELOG.md` 加新版本段，标题格式 `## [x.y.z] - YYYY-MM-DD`。
- 中文 `CHANGELOG.zh-CN.md` **同步全译**。用户 2026-07-30 裁定：中文版维持**镜像
  全译契约**——不是摘要，也不退役。
- 段落内容按 `git log` 与设计文档**逐条取证**写成，不照抄计划（计划里没做成的东西
  写进 CHANGELOG 就是假账）。

这一步**没有机检**，是本清单里最容易再烂的一环：中文版曾从 1.9.0 起停更 6 个版本
（1.10.0 → 1.11.1），07-30 才回补。写完后自查一遍两个文件的版本段集合是否相同。

## 4. dashboard 双份 dist 构建一致（I3）

```bash
cd dashboard && npm run build && cd ..
rm -rf plugin/dashboard-dist
cp -R dashboard/dist plugin/dashboard-dist
```

I3 的失败提示就是上面这三步，顺序不能省：**先重建**——机检只比两份产物（JS/CSS 文件名、
index.html 与它引用的资源），判不出哪边新，也判不出两份一样旧，
0914 主 checkout 本地 `dashboard/dist` 反而比跟踪面旧两天，直接拷贝会把新包盖成旧包；
**先 `rm -rf` 再 `cp`**——目标目录已存在时 `cp -R` 会在里面套一层 `dist/`，且 bundle
文件名带 hash，旧文件不会被覆盖，会作为过期产物留在分发包里。

失败长这样：`❌ [I3] dashboard/dist 与 plugin/dashboard-dist 不是同一次构建，或 index.html 引用了不存在的资源`，
下面逐行列出不一致的文件名或缺失的资源。

`plugin/dashboard-dist/` 是 marketplace 用户拿到的那份产物——它必须与本批前端源码
**同一个 commit 产出**。

## 5. 私有术语关键词扫描（公开面）

**公开面**（本清单只在这里定义一次，第 8、9 步引用它）：推上公开仓就公开的内容有五类：

1. 本批每个提交的说明；
2. 每个提交的补丁，包括合并提交（`git log -p` 默认不给合并提交出补丁，要加
   `--diff-merges=separate`）；
3. 新增或改名的路径；
4. 未跟踪的新文件，路径与内容都算：第 7 步的发版提交会把它们带上，而 `git diff` 与已提交
   的历史都看不到它们。路径单独列出来扫，空文件只要路径扫过就算覆盖；
5. 第 8 步写的 tag 说明，它会成为 Release 标题。

**词表不写在这里**：把禁用词表写进即将发布的仓库，等于把要防的东西发布出去。执行前用
`memory_search` 拉方向层那条防泄记忆（检索词「私有术语防泄」）取当期词表。

提交之前按公开面扫一遍（行尾是对应的类）：

```bash
PREV=v<上一个版本>
git log --format='%h %B' $PREV..HEAD                                       # 1 已有提交的说明
git log -p --diff-merges=separate --format='%h' $PREV..HEAD                # 2 已有提交的补丁，含合并提交；中途加了又删的内容也会随历史公开
git diff HEAD                                                              # 2 还没提交的改动，第 7 步的发版提交会带上它们
git diff --name-status $PREV..HEAD                                         # 3 新增、改名的路径
git ls-files --others --exclude-standard                                   # 4 未跟踪新文件的路径
git ls-files -z --others --exclude-standard | xargs -0 -r grep -Hn '' --   # 4 未跟踪新文件的内容，每行带路径；-- 之后以 - 开头的文件名也不会被当成选项
```

第 7 步即将写下的 release commit message 也属第 1 类，写完先扫一遍再提交：它在 git 里还
不存在，最容易漏。第 5 类此时还没写，第 8 步写下时照同一词表扫。第 9 步推送前，再按同一
定义对冻结的对象覆核一遍。

**测试与夹具不是豁免区**。第 2 类的补丁本来就把 `tests/` 一起铺开了，但人扫的
时候容易把测试当"不是给人看的"而略过——实际上它和 `src/` 一样会被发布出去。尤其是
**模型型号代号**：测试里为了"像真的"随手写一个型号代号，和写进生产代码没有区别。造
夹具那条链上已有现成形制可抄（`scripts/redact_codex_fixture.py` 把学到的型号统一映射成
`codex-model-<x>`），新写的用例照抄中性占位即可，不必也不该写真代号。

命中即停：树面脱敏后重来。实录（批 9）：一个 agent 把私有设计文档名与内部术语写进
`types.py`、`hook_translator.py`、测试注释和 commit message，靠人工扫描抓获，最终
需要用户授权重写历史才归零。发版扫描是**最后一道闸**，第一道闸在派工 prompt 里。

## 6. 开发版/分发版同步人审

`src/` 是开发版，`plugin/` 是分发版。机检已覆盖：I1（hook 副本三方逐字节 + 适配器入口
名不污染 CC 目录）、I3（双 dist）、I6（README 数字，含机检不变量条数）、I8（hook 注册面
install.py ↔ hooks.json ↔ 双语 README）、I15（Codex hook 清单与注册面 1:1）、I17（授信锁
与清单一致）、I20（适配器安装隔离静态半边）。

**机检覆盖之外，逐条人眼过**：

- `plugin/.mcp.json` 有没有版本引用
- MCP 服务的启动方式四处一致：`plugin/.mcp.json`、`.mcp.json.example`、`install.py` 的全局注册与项目级兜底。模块参数（`-m aiteam.mcp.server`）、环境变量、端口改了一处，其余同批改；解释器可以不同（插件写 `python3`，安装器写 `sys.executable`）。
- `install.py` 有没有内嵌版本号
- `plugin/.claude-plugin/plugin.json` 的 `description` 文本里的数字（见第 2 步）
- `plugin/dashboard-dist/` 是否与前端源码同 commit 产出：bundle 里有没有本批新页面的
  代码、`index.html` 引用的 bundle 名与 `assets/` 里的实际文件名一致
- 新增了 skill / agent 模板 / commands？`install.py` 走目录遍历（`copy_skills` 等），
  加目录不需要改代码，但要确认目录名与 frontmatter 的 `name` 一致
- 用户级 `agents/*.md`（Claude Code 配置目录下，`aiteam paths` 可查）与 `plugin/agents/*.md` 是否同步
- 启动时跑的 backfill / 迁移在新库、老库、迁到一半的库上都幂等（`COLUMNS_TO_ENSURE` 式补列）
- 本批新增了 hook 事件注册？复核一次插件自愈的让位逻辑：`plugin/hooks/auto_install.py` 的
  `_main_chain_registered` 只看「有没有任何注册」，旧源码安装的主链加 marketplace 插件的混装用户，
  新事件会被让掉、不运行（任务 fc0282b2，已列入已知边缘问题登记 34856c89）

## 6b. Codex 面产物人审

这一批的四条都**不是机检能替的**：机检能证明清单自洽，证明不了这次改动对用户机器意味
着什么。本批 `plugin/harness/codex/` 有任何改动就逐条走一遍。

- **新增/改动的 handler 是不是 takeover**。`kind` 在 `surface.py` 里显式声明：
  `observe` 只记录，不做权限判断、不改写输入、不用非零退出码拦人；`takeover` 可以
  deny 或改写。把一个 takeover 混进来而不说，等于在用户不知情的情况下改变了他能执行
  的动作范围。逐条确认 `kind` 与脚本实际行为一致，Release notes 里点名列出。
- **`hook-trust.lock` 变了就必须写授信提示**，且**按入口分列**：CLI 与 TUI 走 `/hooks`
  重新授信，Desktop 走「设置 → 编码 → 钩子」。授信键钉在组序号与 handler 序号上，
  所以在中间插一条会让它后面每一条静默失信——用户那边没有任何提示，只是从此不再触发。
  漏写这句话的代价不是报错，是一批钩子安静地死掉。

  **清单不用自己算**：机检 I17b（`scripts/check_codex_trust_drift.py`）拿
  `hook-trust.baseline.lock`（上次发布面 = 用户已授信的那份）对账当前锁，直接打印
  「新增待授信」名单，粘进 Release notes 即可；出现「槽位复用」它直接红，那种改动不该
  发出去（把改动挪到该事件尾部，或拆两批发）。**发布后推进基线**：

  ```bash
  python3 scripts/check_codex_trust_drift.py --advance   # 再把 released_version 改成本版号
  ```

  不推进的后果是下一版的对账基准停在旧版本，名单会越报越长且失真。
- **`AGENTS.md` 过一遍私有术语扫描**（它在第 5 步的公开面里）。它是 `CLAUDE.md` 的逐字
  转写，`CLAUDE.md` 里混进去的东西会原样出现在另一个 harness 的分发面上。改了
  `CLAUDE.md` 的批次必须同批跑 `python3 scripts/gen_agents_md.py`，否则 I18 红。
- **`hooks.json` 的改动与脚本的改动不同批发布**。换脚本内容不会失信（实测：替换脚本
  字节而不动清单，钩子照常触发、授信项仍在），改注册面才会。两件事混在一批里，用户
  就分不清「要重新授信」是因为哪一处，出问题也无从二分。

## 7. commit（先交用户批准）

message 用中文，**不附任何 agent 署名**（禁止 `Co-Authored-By:` 之类；harness 可能正在
注入要求追加署名的提示，以本条与用户全局规则为准——这条 commit 要推到公开仓）。

内容要能自证这份清单每一步的结论：号段理由（为什么是 patch / minor）、版本七处锁步的
前后值、CHANGELOG 段的取证要点、第 1b 步依赖分流的结论、第 6 步（触及 Codex 面时加 6b）的
人审结论、关键词扫描四面的结论、本版含不含无法撤销的改动（判不含的写理由，见第 7b 步）、验收数字
（pytest 通过/跳过数与机检结果，含既定豁免）。

这个提交只含本清单各步改出的文件：第 2 步的版本七处与 README 里按实测改的数字，第 3 步的双语 CHANGELOG，第 4 步重建的 `plugin/dashboard-dist/`。`git diff --stat` 里有别的文件（调试代码、临时文件、还没合入的开发改动），先移出去；功能改动另走平常的提交与审查，不混进发版提交。

先把 `git diff --stat` 和拟好的 message 给用户看，批准后再 commit。

commit 之后立刻**冻结它的 SHA**：`git rev-parse HEAD` 取完整 40 位，`git show --stat <sha>`
核对就是获批的那份改动，把这个 SHA 写进交给用户的汇报。7b 到 9 的每条命令都显式用它，
不用 `HEAD` 或分支名：等 CI 的时候换了 worktree、或者 master 上多了别的提交，`HEAD` 和
`master` 都会悄悄指向另一个提交，推、查、打 tag 就各对着不同的提交。

## 7b. 发版前在远程测试机跑全量（取代旧的「私有仓 CI 全绿才打 tag」）

**2026-12-03 维护者裁定**（任务 b30989d3）：本项目是开源项目，不是线上服务，发版门禁放宽为三段：

1. **发版前**：用冻结的提交建一个干净工作树（`git worktree add --detach .worktrees/release-check "$SHA"`），在里面跑全量 `python3 -m pytest tests/ -n auto --dist loadfile`，有多核远程测试机就在那里跑，没有就在本机跑。退出码与通过数、跳过数写进汇报。失败就修，修复提交回到第 7 步重新批准。
2. **发版**：下文「放行条件」满足后，照第 8、9 步打 tag、推送，不另等 CI。第 9 步的私有仓推送只触发轻量检查（机检、lint、前端类型检查），完整矩阵（Windows、macOS、多个 Python 版本、生命周期验收）在公开仓的这次推送上跑，用的是 4 核机器，免费。
3. **发版后**：第 11 步必须看公开仓这次推送的 CI 结论。全绿才算发版完成；红了，当场建补丁版本任务。

保留第 3 段的原因：v1.15.0 到 v1.17.1 连发六个版本，CI 一直是红的，两个月没人发现。可以接受 CI 红，然后出补丁；不能接受的是红了没人看见。

已接受的代价：不含无法撤销改动的发版，Windows、macOS 与多 Python 版本上的回归只在发版后才会发现。

**例外：含无法撤销的改动时，打 tag 前加跑一次完整矩阵**（2026-12-04 维护者裁定，任务 0a3d8107）。
本版含无法撤销的本地数据迁移、配置覆盖或安装破坏时，第 1 段跑完之后、第 8 步之前，把冻结的
提交推到私有仓的一个 `ci/**` 分支，它会跑完整矩阵。这类改动出了问题，再发补丁版本也恢复不了
用户已经丢掉的数据。含不含按 docs/finding-triage-standard.md 的「无法撤销」一节判（维护者 12-08 治理
裁定第 15 项）：改到那里列出的路径默认判含，要判不含须写理由并经审查同意，未知按含；Leader 不凭印象判。
推送见执行分工：

```bash
# Leader 执行（见执行分工）
SHA=<第 7 步冻结的完整 SHA>
git push origin "${SHA}:refs/heads/ci/v<x.y.z>"
```

Leader 只读核对这次运行，结论的读法同第 11 步：

```bash
SHA=<第 7 步冻结的完整 SHA>; REPO=$(git remote get-url origin)
gh run list -R "$REPO" -b ci/v<x.y.z> -c "$SHA" -e push -w "AI Team OS CI"
gh run watch <run-id> -R "$REPO"                        # 还没跑完就等它结束；结论按第 11 步的规则读，不看退出码
```

红了按第 1 段处理：修复提交回到第 7 步重新批准，再推一次。一轮完整矩阵约 150 Linux 等价分钟，
算进私有仓的月度额度。不含这类改动的发版不跑这一步，照上面三段走。

**放行条件**：第 1 段的全量通过；含无法撤销的改动时，还要这个 `ci/**` 分支的完整矩阵全绿。两样都满足，
才进第 8 步打 tag。门禁跑在冻结提交之前的候选提交上时，按下面的「证据复用」判能不能沿用。

**证据复用**（维护者 12-08 治理裁定第 16 项）：门禁跑在候选提交上、冻结的定稿与它有差异时，能不能沿用
结论由比对脚本判，不由想沿用结论的人判。

- 两个提交的差异全部落在白名单内才沿用。白名单是 `scripts/release_evidence.py` 的 `WHITELIST`，按路径逐项
  登记，每项写明读它的代码、测试与 workflow；只收读者都与平台无关、且都在冻结提交的本机全量里跑过的文件。
  版本号与测试文件的改动不进白名单，只钉本清单文本的测试除外；白名单文件里改到的行含任一提交的版本号，也按
  白名单外算。
- 资产账本 `plugin/config/asset-ledger.json` 不进白名单。账本覆盖的文件（插件的技能、命令与 `loop.md`）目前
  一个都没登记，所以账本有差异即按白名单外处理；以后要登记这类文件，同批在脚本里加上账本核对：账本的差异
  只能落在同批改了的白名单文件的条目上，且 I36b 在定稿上通过。
- 白名单外有差异：在定稿上重跑受影响的门禁，或由用户当次接受并记录；用户接受之前，先由换模型的一方看过
  差异。Leader 不自行放行。
- 记下两个提交号与差异清单（脚本输出就是），不同环境（本机、远程测试机、CI）的结果分开记。

```bash
CAND=<门禁跑过的候选提交>; SHA=<第 7 步冻结的完整 SHA>
python3 scripts/release_evidence.py "$CAND" "$SHA"   # 退出码 0 才沿用；1 时输出逐条写明哪条在白名单外、为什么
```

偶发失败的排查在远程测试机或本机复现，不靠反复推 CI 来回试（12-03 实录：为一个只在 3.15 上偶发的失败推了 12 轮 CI，用掉私有仓当月免费额度的六成）。

## 8. tag

第 7b 步的放行条件满足之后，打在冻结的提交上。tag 说明就是公开仓 Release 条目的标题（第 10 步由
workflow 取说明第一行），写成 `v<x.y.z> - <英文副标>`：ASCII 连字符，前后各一个空格，整段
说明里不能有 em dash；副标要人写，与历来的条目标题同一写法。它是第 5 步公开面的第 5 类，
写下时照同一词表扫。

```bash
SHA=<第 7 步冻结的完整 SHA>
git tag -a v<x.y.z> "$SHA" -m "v<x.y.z> - <英文副标>" \
  && TAG=$(git rev-parse "refs/tags/v<x.y.z>") \
  && test "$(git cat-file -t "$TAG")" = tag \
  && test "$(git rev-parse "$TAG^{commit}")" = "$SHA" \
  && echo "TAG=$TAG"
```

用 annotated tag（`-a`），不用 lightweight。打 tag、取 tag 对象的 SHA、校验连成一条命令：
`git tag -a` 失败（比如已有同名 lightweight tag）整条就停，不会把提交 SHA 当成 tag 冻结下来；
冻结的对象必须是 tag 对象（`git cat-file -t` 为 `tag`），且解引用后是冻结的提交。最后一行
没打出 `TAG=` 就是没过，查明原因再重来。打出的 tag 对象 SHA 和第 7 步的 SHA 一起写进交给
用户的汇报：之后两个远端推的都是这个对象，不再按本地 tag 名取值。

推送之前，在冻结的对象上按 workflow 的同一套规则预演标题，过了才进第 9 步。用第 7b 步建的
冻结工作树（本机没有就照 7b 的命令建一个），先确认它仍停在冻结的提交上、没有改动，且本地
tag 对象就是上面冻结的 `$TAG`：脚本读的是工作树里的 CHANGELOG 与本地 tag 的说明，换了
worktree、工作区有改动、同名 tag 被重打过，预演就对着另一份东西。

```bash
SHA=<第 7 步冻结的完整 SHA>; TAG=<上面冻结的 tag 对象 SHA>; WT=.worktrees/release-check
test "$(git -C "$WT" rev-parse HEAD)" = "$SHA" \
  && STATUS=$(git -C "$WT" status --porcelain --untracked-files=all) \
  && test -z "$STATUS" \
  && test "$(git rev-parse "refs/tags/v<x.y.z>")" = "$TAG" \
  && python3 "$WT/scripts/release_notes.py" <x.y.z> --title-from-tag
```

不是 annotated tag、说明为空、说明里有 em dash、第一行不以 `v<x.y.z> - ` 开头，都直接失败；
通过时打印出的 create 与 edit 两条命令是第 10 步的兜底，此时不执行。公开仓的规则集
（protect-release-tags）禁止删除或移动 v* tag，说明写错了推上去就改不回，只能走第 10 步的
兜底；推送前发现就删掉本地 tag 重打。

## 9. 推送前覆核与双仓推送（推送**用户执行**）

推送之前，Leader 对冻结的对象按第 5 步定义的公开面覆核一遍。到这里一切都已提交，第 4 类
已经落进第 2、3 类；第 5 类是冻结的 tag 对象的说明。**覆核有命中就不推**：回到第 5 步脱敏，
从第 7 步重新提交、冻结。

```bash
SHA=<第 7 步冻结的完整 SHA>; TAG=<第 8 步冻结的 tag 对象 SHA>; PREV=v<上一个版本>
git log -p --diff-merges=separate --format='%h %B' "$PREV..$SHA"   # 1、2 本批每个提交的说明与补丁，含合并提交
git diff --name-status "$PREV..$SHA"                                # 3 新增、改名的路径
git cat-file tag "$TAG"                                             # 5 tag 说明，即 Release 标题
```

覆核干净之后，由用户推送（见执行分工）：

```bash
# 由用户执行（见执行分工）
SHA=<第 7 步冻结的完整 SHA>; TAG=<第 8 步冻结的 tag 对象 SHA>
git push origin "${SHA}:refs/heads/master" \
  && git push origin "${TAG}:refs/tags/v<x.y.z>" \
  && git push public "${SHA}:refs/heads/master" \
  && git push public "${TAG}:refs/tags/v<x.y.z>"
```

origin 是私有仓，public 是公开仓（发版同步 + tag）。四步用 `&&` 连成一条：任何一步失败
就整条停下，尤其公开仓分支没推上去时不会接着推 tag。查明原因后从失败的那一步重来。变量
后面紧跟 `:` 时一律带花括号：zsh 会把变量后面的 `:r` 读成修饰符，吃掉 `refs` 的 `r`。公开仓
master 有规则集禁止强推和删除，这一步只能是快进；v* tag 同样不许删除或移动（见第 8 步）。
推上公开仓的 tag 会触发公开仓的 Release workflow（第 10 步）。

**推公开仓之前，第 5 步的扫描与上面的覆核都必须已经完成**：一推上去就公开了。

双仓策略：v1.8.0 起公开仓同步完整版。推完由 Leader 只读核对两个远端：

```bash
SHA=<第 7 步冻结的完整 SHA>
for remote in origin public; do git ls-remote "$remote" refs/heads/master "refs/tags/v<x.y.z>" "refs/tags/v<x.y.z>^{}"; done
```

每个远端三行：master 行与 `^{}` 行（annotated tag 解引用后指向的提交）左边都必须等于 `$SHA`，tag 行左边必须等于第 8 步冻结的 `$TAG`。本地的
`origin/master` 这类远端跟踪分支只在 fetch 时更新，拿它比对证明不了远端现在的指向。

## 10. 核对 GitHub Release 条目（workflow 自动建，Leader 只读）

公开仓收到第 9 步的 tag 后，`.github/workflows/release.yml`（workflow 名 Release）自动建
条目：正文是 `CHANGELOG.md` 该版本段的**原样切片**，标题是第 8 步 tag 说明的第一行，建完
它自己再跑一遍 `--check`。条目**只建在公开仓**，私有仓与公开 fork 不跑这个 workflow；私有仓从来没有
Release 条目，那不是漏项，别去补。

Leader 只读核对两样：这次运行的结论，和线上条目本身。本机这一半同第 8 步，在冻结工作树上、
确认过冻结对象之后跑：

```bash
SHA=<第 7 步冻结的完整 SHA>; TAG=<第 8 步冻结的 tag 对象 SHA>; WT=.worktrees/release-check
PUBLIC=$(git remote get-url public)
gh run list -R "$PUBLIC" -w Release -e push -b v<x.y.z> -c "$SHA"
gh run watch <run-id> -R "$PUBLIC"                      # 还没跑完就等它结束；结论按下面的规则读，不看退出码
test "$(git -C "$WT" rev-parse HEAD)" = "$SHA" \
  && STATUS=$(git -C "$WT" status --porcelain --untracked-files=all) \
  && test -z "$STATUS" \
  && test "$(git rev-parse "refs/tags/v<x.y.z>")" = "$TAG" \
  && python3 "$WT/scripts/release_notes.py" --check <x.y.z>
```

运行要有一行 `completed  success`；一行都没有，说明 tag 还没推上公开仓，或一次推了三个以上
tag（GitHub 不为它产生 push 事件），不能当作通过。结论看
`gh run view <run-id> -R "$PUBLIC" --json conclusion`，失败原因看 `--log-failed`。
`--check` 全绿长这样：

```
✅ 正文与线上逐字节一致（5284 字符）
ℹ️  线上标题: 'v1.17.1 - Source Install Fixed on PEP 668 Python' · 发布时间 2026-11-18T12:10:34Z
✅ latest 徽章 = v1.17.1
```

**`⚠️ --check 跳过：拿不到线上 Release` 时退出码是 0，那不算通过**，换网络重跑——把它读成
"已核对"正好落进这份清单最初要防的漏项形态。

**不是全绿时按查到的情形处理**。下表的动作都会写 GitHub，由用户执行（见执行分工），重跑
workflow 也算，它会真的发布；Leader 只读核对，处理完再跑一次上面的 `--check`。

| 查到的情形 | 怎么看出来 | 谁、做什么 |
| --- | --- | --- |
| 条目缺失 | `--check` 报没有条目；运行失败或被取消 | 用户在 Actions 页重跑 Release workflow，或执行本机打印的 create |
| 条目是草稿 | 运行日志报条目是草稿 | 用户核对后处理 |
| 正文或标题不符 | `--check` 报正文不一致，或「线上标题」一行不是 tag 说明的第一行 | 用户执行本机打印的 edit |
| 只是 latest 不符 | 正文一致，`--check` 只报 latest 徽章 | 用户执行 `gh release edit v<x.y.z> --repo <owner/name> --latest`，不重建条目 |

workflow 自己的失败日志只报差异，并指回这一步，不给引用 runner 上文件的命令。

本机的 create 与 edit 由同一条命令打印，同样在冻结工作树上跑。它把正文写成本机的文件，两条
命令引用的都是这个文件；workflow 日志里的路径在 runner 上，本机用不了：

```bash
SHA=<第 7 步冻结的完整 SHA>; TAG=<第 8 步冻结的 tag 对象 SHA>; WT=.worktrees/release-check
test "$(git -C "$WT" rev-parse HEAD)" = "$SHA" \
  && STATUS=$(git -C "$WT" status --porcelain --untracked-files=all) \
  && test -z "$STATUS" \
  && test "$(git rev-parse "refs/tags/v<x.y.z>")" = "$TAG" \
  && python3 "$WT/scripts/release_notes.py" <x.y.z> --title-from-tag    # tag 说明不合格时改用 --title "v<x.y.z> - <英文副标>"
```

**人工接管的验收出口**：用户手工建或改了条目（比如 tag 说明不合格、只能用 `--title` 覆盖
标题），就不再要求 workflow 重新跑绿：同一个冻结 tag 重跑，还会在同一处失败。按这三件事收尾：

1. Leader 记下 workflow 失败的原因（`--log-failed` 的要点），写进汇报；
2. 用户确认覆盖用的标题；
3. Leader 在冻结工作树上跑上面的 `--check`（正文与 latest），再读条目的发布状态与标题：
   `isDraft` 为 false、`name` 等于第 2 条确认的标题，就算完成。

```bash
gh release view v<x.y.z> -R "$PUBLIC" --json isDraft,name,publishedAt
```

`--check` 的逐字节可比性只从 **v1.10.0** 起成立：v1.9.0 及更早的条目正文是手写的，
与 CHANGELOG 段实质不同（实测 v1.9.0 线上 1375 字符 vs CHANGELOG 段 4012 字符）。

补建历史条目（tag 早已推上去、workflow 不会再跑）用 `--backfill`，命令由用户执行；脚本随
命令一起打印的注意事项（`--verify-tag` 校验的是远端、按版本升序逐个 create）照做即可。

顺手核对一遍公开仓侧边栏：`gh release list --repo <owner/name> --limit 5`。

## 11. 事后核对（Leader 核对与本机重启，写操作见执行分工）

**先看公开仓这次推送的 CI 结论（取代旧第 7b 步的位置）。** 这次运行里包括第 1 步交给 CI 的
Windows 与 Linux（PEP 668）安装验收。每个由 master push 触发的 workflow 单独查：

```bash
SHA=<第 7 步冻结的完整 SHA>; REPO=$(git remote get-url public)
gh run list -R "$REPO" -b master -c "$SHA" -e push -w "AI Team OS CI"
gh run list -R "$REPO" -b master -c "$SHA" -e push -w Lint
gh run watch <run-id> -R "$REPO"                        # 还没跑完就等它结束；结论按下面的规则读，不看退出码
gh run view <run-id> -R "$REPO" --log-failed            # 红了看失败用例
```

每条查询都要有一行 `completed  success`，这个 workflow 才算过。一行都没有，说明还没触发，要等它出现，不能当作通过。`-b master -e push` 不能省：定时任务也挂在 master 的最新提交上，不过滤的话，一排绿色的定时任务会把 CI 那一行挤出默认条数，看着全绿，其实没看到 CI。

按 `gh run view <run-id> -R "$REPO" --json conclusion` 的实际结论处理，不按 `gh run watch` 的退出码一概而论：
- `success`：写进汇报，发版完成；
- `failure`：Leader 当场建一个补丁版本任务，附失败用例与日志链接，并告诉用户。不撤回已发布的 tag；
- `cancelled`，或者 macOS 等托管机器容量不足没排上：不算红，由用户重跑（`gh run rerun <run-id> -R "$REPO"`，见执行分工），Leader 等新的结论；
- 查询本身出错，比如网络问题或限流：Leader 重查，不能当作红，也不能当作绿。

运行结论之外，还要看 load-sensitive 作业的结论。这些作业只跑标了 `load_sensitive` 的已知负载敏感用例（名单在 tests/unit/test_ci_workflows.py 的 `LOAD_SENSITIVE`），失败时整次运行仍是 `success`：

```bash
gh run view <run-id> -R "$REPO" --json jobs --jq '.jobs[] | select(.name | contains("load-sensitive")) | [.databaseId, .name, .conclusion] | @tsv'
gh run view -R "$REPO" --job <job-id> --log                                   # 失败作业的完整日志（job id 取上一条第一列）
gh run download <run-id> -R "$REPO" -p 'junit-load-sensitive-*' -D <空目录>    # 各版本的 JUnit 结果
```

有作业失败时，按完整日志或 JUnit 逐条确认：失败的都是名单内用例，且失败形态是已知的 hook 客户端超时，即失败信息里是 `timeout_after_send`（hook 的 stderr `post_failed cls=timeout_after_send`，或投递账本断言里的 `('timeout_after_send', None)`），才只把失败用例与运行链接记进对应任务（8a4a7cbf 等），不建补丁任务。其余一律按上面 `failure` 的处置走，包括名单内用例出现别的断言失败、依赖安装失败、收集失败，以及看不出失败原因的情况。

名单内用例的根因任务停在「待验证」时，把这次运行号与该用例在 JUnit 里的结论记进根因任务：绿计一次，红从 0 重数。连续 3 次都绿，按 docs/finding-triage-standard.md 的「偶发失败」一节做移回提交（维护者 12-08 治理裁定第 11 项）。

**先让本机跑上新版，再核对。** `/api/health` 回的 `version` 是运行中进程内存里的
`aiteam.__version__`；第 2 步改的是磁盘上的文件。进程不重启，Dashboard 与健康检查
看到的永远是上一版，本机 MCP 客户端跑的也仍是旧代码。Leader 用 MCP 工具 `os_restart_api`
重启（本机动作，见执行分工），回包里 `old_version → new_version` 对上即算过。

- 重启守卫会拒绝这一步：它查"有没有 agent 在忙"，而执行本清单的 Leader 自己永远
  在忙——**结构性误报**，发版重启一律带 `force=true`，这不是绕过守卫。但 force 之前
  先看清挡你的是谁：直读 `agents` 表里 `status='busy'` 的行，只剩 Leader 行就 force；
  若是别的会话的 worker 正在跑（0914 实录：另一会话 5 个 worker 有心跳），重启会让它们
  那几秒的 hook 与 MCP 调用失败，等它们收工再重启，或由用户拍板。
- 验证不要拿空请求体去探 `POST /api/tools/always-load/applied`：它会如实记一条
  `count=0, reason=""` 的落地事件进台账。要探端点
  存在与否用 `GET /api/tools/always-load` 看 `cached` 字段，或查 `events` 表里真实的
  `tool.alwaysload.applied` 行。
- 不是可选项：2026-09-09 同一根因当天绊倒两次——联通测试时对端拿到的是旧代码，
  发版后 Dashboard 仍显示上一版。

**再同步本机装机面，并确认 E11 已清除。** 重启只换了服务进程；Claude Code 配置目录里
`hooks/ai-team-os/` 与 `skills`、`agents`、`commands` 下的副本仍是上一版（2026-09-23 实录：5 个文件落后
一个版本，其中两份 hook、三份技能）。

1. Leader 在**主 checkout、master 分支**上跑 `python3 install.py --update`（装机面的来源是
   跑它的那棵树；先 `git -C <主 checkout> branch --show-current` 确认），见执行分工。
2. 只读核对：调 `notice_list(status="active")`（会先重跑检测），
   结果里不应有 `installed_copy_stale` 开头的 key；或调 `os_config_change("sync_installed_copies")`
   看预览是否为 `nothing_to_do`（只预览，不应用）。仍有落后副本时把预览原样给用户看，
   用户确认后再带 confirm_token 与用户原话应用。

## 12. 收尾对账（只读）

第 11 步之后，Leader 对本版做一次只读对账，逐项列进发版汇报，每一项当场处理或交用户（维护者 12-08 治理
裁定第 21 项）。脚本只读 git、两个远端与任务墙（OS 库以只读方式打开），什么都不写：

```bash
PREV=v<上一个版本>; SHA=<第 7 步冻结的完整 SHA>
python3 scripts/release_reconcile.py "$PREV" "$SHA"
```

它列出四项：

1. **任务号与任务状态**：本版每个提交说明里的 8 位号各指向什么（任务及其状态、登记条目、提交），已合入的修复
   不该还开着，还开着的不该写成已修；说明里没带任务号的提交单列，`release:` 与 `chore` 前缀的提交与合并提交
   豁免（判定与 I40 同一份，`scripts/commit_task_ids.py`）。找得到对应任务的，在该任务的 memo 里补记提交号。
2. **授权与例外、裁定**：授权与例外登记（任务 cd7928c5）里生效、且到期或撤销条件不是常设的条目，对照今天
   逐条看是否已到期；上一版以来记在已关闭任务上、讲裁定却没有跟进任务也没写「不施工」的 decision。
3. **关闭了却没有证据的任务**：上一版以来关闭的任务，结果与 summary 里没有已修、重复、接受风险、方向取消四种
   理由之一，或写已修却没引用提交号。
4. **没收回的临时分支**：两个远端上还在的 `ci/*` 分支只列出；删除按授权与例外登记另做。远端读不到会写明，
   不当作没有。

脚本管不到、仍要手工查的两项（它在输出末尾也会提醒）：过了期限的任务（任务没有期限字段，期限写在标题或
描述里）；攒够归还条件的隔离用例（见第 11 步，计数记在根因任务的 memo 里）。

任务号的判法只是找 8 位十六进制串，提交号也会被当成任务号，所以第 1 项把每个号查给你看，结果当提示看，不当门禁。

---

## 别把 --check 补成一条机检

`check_invariants.sh` 必须**离线确定性可跑**，而查 Release 条目在不在、latest 徽章指向
谁必须联网——塞进去就是一条会因为断网而变绿的红线。改机检红线本身也须先过会。
