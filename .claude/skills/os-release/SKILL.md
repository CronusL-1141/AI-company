---
name: os-release
description: 发布 AI Team OS 新版本的清单：定号段与升级事实表、准备（版本号、中英 CHANGELOG、双份 dist、随包价目、提交说明与 tag 标题）、预演（一次性副本里跑完全部门禁，预演 agent 出挡发版清单）、公开测试仓完整矩阵、一次批准后提交并打 tag、维护者推送、核对 Release 条目与公开仓 CI、本机更新、发版后登记、收尾对账。准备发版、补建漏掉的 Release 条目、或核对已发版本的线上状态时使用。
---

# OS Release：发版清单

机检管得住的不用记，跑命令即可。这份清单管机检管不住的部分、先后顺序，以及谁按哪个按钮。tag 推完不算发版完成，步骤「Release 条目」核对过才算（rationale.md「为什么有这份清单」）。

正文每步一条命令、一句通过判据、一个指向附录的名字；附录在用到时读：

- `judgments.md`：判断项的判据（预演 agent 与 Leader 共用）、依赖分流、公开面扫描
- `conditional.md`：条件模块，升级事实表说生效才读
- `failures.md`：每种失败长什么样、谁处置
- `rationale.md`：每一步为什么存在，想删改某一步先读它

步骤按名字引用：仓库里写 发版清单「名字」 或 release step "名字"，序号只表示先后。下文 `<x.y.z>` 是本版版本号，`v<上一版>` 是上一个已发布的 tag，`<发版工作树>` 是做发版改动的那棵树（主 checkout 或 `.worktrees/` 下一棵，从 master 最新提交开出），`<状态文件>` 是 `.worktrees/release-<x.y.z>/state.json`。

## 执行分工（发布流水线必须可中断）

谁执行哪一步以任务墙「授权与例外登记」（任务 cd7928c5）为准。本节只转述，括号里是登记 id；登记改了以登记为准。下文写「见执行分工」的都指这里。

| 阶段 | 谁执行 |
| --- | --- |
| 定范围、准备、预演 | Leader 全权（5166c8c0）；预演 agent 由 Leader 派，只向 Leader 交卷 |
| 完整矩阵 | Leader 把过了公开面扫描的候选推到公开测试仓、只读核对结论、用完清理测试分支（6d73ccdb）；公开主仓不在内 |
| 提交与打 tag | 一次批准：维护者看过改动统计、提交说明、tag 标题与预演结论并同意后，Leader 提交并打 tag（eb02b921，修订 c94fc41d）；每一版逐次批准。本地提交与合入另见 459d1d27 |
| 推送 | 两个远端的 master 与 tag 由维护者执行生成的命令（e0a26315）；私有仓 master 的日常推送（a5fec509）不含发版 |
| Release 条目、公开仓 CI | Leader 只读核对，红了当场建任务（5166c8c0）；create、edit、`--latest`、重跑工作流与 CI 由维护者执行（e0a26315） |
| 本机更新 | Leader 在主 checkout 跑（b93b0fef） |
| 发版后登记、收尾对账 | 基线文件由 Leader 提交（459d1d27）；私有仓残留的 `ci/**` 分支由 Leader 删（f80b123c）；公开仓的变量与设置由维护者改（e0a26315） |

不代替维护者推送发版或 publish；批准之前不做发版提交、不打 tag。

## 阶段一 定范围

### 1 定号段

`python3 scripts/release_baseline.py --previous v<上一版>`

通过：退出码 0，已发布代号基线停在上一版、候选没有带着不兼容改动不抬代号。定下 patch 还是 minor，理由写进提交说明。附录：rationale.md「定号段」。

### 2 升级事实表

`python3 scripts/release_facts.py v<上一版> <候选提交>`

通过：退出码 0；末行「生效的条件模块」里为真的每一项，去读 conditional.md 对应一节，并在准备阶段照做。附录：conditional.md「怎么知道哪些模块生效」。

## 阶段二 准备（Leader 改文件）

### 3 版本号

`python3 scripts/release_version.py <x.y.z>`

通过：退出码 0（I2 的五处一起改好）。两份 README 的公告行（`> ⚡` 开头）手写成含 `v<x.y.z>`，README 里其余数字按 I6 的实测改。附录：rationale.md「版本号」。

### 4 中英 CHANGELOG

`python3 scripts/check_changelog_mirror.py`

通过：退出码 0（I45：两份的版本段、日期、小节与条目数一致）。内容按提交与任务 memo 逐条取证，升级须知逐条回应升级事实表。附录：judgments.md「CHANGELOG 取证」、judgments.md「升级须知是否写全」。

### 5 双份 dist

`python3 scripts/release_dist.py`

通过：退出码 0：从本批前端源码重建、删旧再拷，I3 判两份是同一次构建。附录：failures.md「双份 dist 不一致」、rationale.md「双份 dist」。

### 6 随包价目

`python3 scripts/refresh_bundled_pricing.py`

通过：退出码 0，两张随包价格表的自有型号按 LiteLLM 公开价格表核对完。价格没变时版本不变、diff 只有 `verified_at` 行；报告的 repriced 列出改价的型号，那几档标为自动拉取，人工写的上限、截止日、来源与备注保留（以后再核对也保留），提交前人眼过一遍这几档。核对超过 30 天的条目只是提醒，不挡发版；退出码 1 是下载失败或某一家被拒收，那一家的文件没动，联网后重跑。附录：rationale.md「随包价目」。

### 7 提交说明与 tag 标题

命令：无，写成两份草稿交预演扫描与校验。

通过：提交说明用中文、不附任何 agent 署名，内容能自证本清单每一步的结论；tag 标题写成 `v<x.y.z> - <英文副标>`。逐项要求见 rationale.md「提交说明与 tag 标题」。

## 阶段三 预演（一次性副本，不碰真实目录与远端）

### 8 预演

Leader 派项目级 agent `release-rehearsal`，派工书写候选、上一版 tag、新版本号与 tag 标题草稿、发版任务号。它跑这一条命令，再做判断项：

```bash
python3 scripts/release_rehearsal.py --version <x.y.z> --previous v<上一版> --worktree <发版工作树> \
  --title "v<x.y.z> - <英文副标>" --message <提交说明草稿> --words <词表> --keep
```

十二个阶段，每个阶段结果是通过、失败或未验（未验带原因与由哪一步补）：

| # | 阶段 | 做什么 |
| --- | --- | --- |
| 1 | 试发版提交 | 在独立克隆里改版本号、重建 dist、按草稿提交 |
| 2 | 预检与构建 | 预检、前端回归、打包、sdist 内容门禁 |
| 3 | 全量测试 | `python3 -m pytest tests/ -n auto --dist loadfile`，在试发版提交上 |
| 4 | 生命周期 | 新装、从上一版更新、回退再更新；之后 Codex 装进隔离目录再对账 |
| 5 | 升级演练 | 动了迁移或表结构时，在真实数据库的副本上启动候选版、量到健康的时间 |
| 6 | 事实与基线 | 升级事实表；代号与已发布基线比对 |
| 7 | 文档结构 | CHANGELOG 镜像、本版段与版本五处、MCP 启动方式与旧版本号（I45、I46） |
| 8 | 依赖 | 前端审计、公开仓告警、候选的 Python 依赖审计，交分流脚本 |
| 9 | 公开面 | 六类扫描，含两份草稿 |
| 10 | 替身发版 | 试 tag、标题校验、在 zsh 与 bash 里对替身远端执行生成的推送命令 |
| 11 | 别的系统 | 有容器环境时跑 PEP 668 验收；Windows 记未验 |
| 12 | 只读外部状态 | 桌面包选择变量、随包价目新鲜度、两个远端残留的 `ci/*` 分支 |

预演进行中，任何会话都不得安装、更新或重启本机服务：守卫分不清是谁写的真实目录，会以退出码 3 整次作废（v1.19.0 的第 4 次预演）。

通过：脚本退出码 0 或 1 且结果写进 `.worktrees/release-<x.y.z>/result.md`；agent 交回挡发版清单，存进报告库、在发版任务上记一条 memo。退出码 3 是守卫发现真实目录被写：整次停下，最高级别上报，不清理。候选变了就重跑，树哈希没变不重跑。附录：judgments.md「级别」、failures.md「预演退出码」、rationale.md「预演」。

### 9 挡发版清单

命令：无，读 agent 的清单。

通过：总评是「挡发版 0 项、未验 M 项，可以请维护者批准」。挡发版项只能靠修掉：回到阶段二改，再跑步骤「预演」。「须维护者定」与「未验」原样带给维护者，Leader 不改级别；维护者接受的，在发版任务上留一条 decision。附录：judgments.md「级别」。

### 10 完整矩阵

「AI Team OS CI」在测试仓上常开（维护者 2026-12-24 定）。推送前看一眼：`gh workflow list --all --repo <测试仓 owner/name>`；是 `disabled_manually` 就停下来报维护者，这时推送不会触发任何运行。

```bash
# Leader 执行（见执行分工）：只推挡发版清单里没有公开面挡发版项的候选
SHA=$(python3 scripts/release_commands.py <状态文件> --scanned-sha) \
  && git -C .worktrees/release-<x.y.z>/clone push <测试仓地址> "${SHA}:refs/heads/ci/v<x.y.z>" \
  && { python3 scripts/release_ci.py --repo <测试仓 owner/name> --sha "$SHA" --branch ci/v<x.y.z> --event push --workflow "AI Team OS CI" --wait 120; MATRIX=$?; \
       git -C .worktrees/release-<x.y.z>/clone push <测试仓地址> --delete ci/v<x.y.z> && (exit "$MATRIX"); }
```

通过：整段退出码 0，即 `release_ci.py` 读到完整矩阵（Windows、macOS、多个 Python 版本、三平台生命周期）全绿，之后才请维护者批准。提交号只在写下状态文件的那次预演对这个提交跑通了公开面扫描时给出；取不到就什么也不推、什么也不删，在同一次预演里重跑公开面再来。推上去以后，不论结论如何都删掉这次推的测试分支，整段的退出码仍是结论的（删除失败时是删除的）；推送失败就不删，测试仓上原有的同名分支不动。红了：回到阶段二修，重跑预演，再推一次。附录：failures.md「CI 结论」、rationale.md「完整矩阵」。

## 阶段四 冻结与放行

### 11 放行条件

`git -C <发版工作树> add -A && git -C <发版工作树> diff --cached --stat`

通过：下面四样都满足，才进步骤「打 tag」：

1. 挡发版清单 0 项，「须维护者定」与「未验」都已由维护者接受；
2. 完整矩阵全绿；
3. 维护者同意一条批准消息：改动统计（上面的命令）、提交说明、tag 标题、预演与完整矩阵的结论；
4. 冻结提交的树哈希等于预演记下的树哈希，或按 failures.md「证据复用」判可以沿用。

改动统计里只能有准备阶段改出的文件：版本五处、两份 README、两份 CHANGELOG、`plugin/dashboard-dist/`、两张随包价格表。别的文件先移出去，功能改动走平常的提交与审查。附录：rationale.md「放行条件」。

### 12 提交与冻结

```bash
git -C <发版工作树> commit -F <提交说明草稿>
git -C <发版工作树> rev-parse HEAD "HEAD^{tree}"
```

通过：第二行（树哈希）等于状态文件的 `tree`。把第一行完整 40 位写进状态文件的 `sha`，也写进交给维护者的汇报；之后每条命令都用它，不用 `HEAD` 或分支名。发版工作树不在 master 上时，快进合入本地 master。附录：failures.md「证据复用」、rationale.md「提交与冻结」。

### 13 打 tag

`python3 scripts/release_commands.py <状态文件> --section tag`

步骤「放行条件」四样都满足之后，在发版工作树里执行它打印的命令；末行打出 `TAG=<对象号>` 才算打成，把对象号写进状态文件的 `tag_object`。然后在冻结的对象上预演标题、按公开面再扫一遍：

```bash
SHA=<状态文件的 sha>; TAG=<状态文件的 tag_object>; WT=<发版工作树>
test "$(git -C "$WT" rev-parse HEAD)" = "$SHA" \
  && STATUS=$(git -C "$WT" status --porcelain --untracked-files=all) \
  && test -z "$STATUS" \
  && test "$(git rev-parse "refs/tags/v<x.y.z>")" = "$TAG" \
  && python3 "$WT/scripts/release_notes.py" <x.y.z> --title-from-tag
python3 scripts/release_scan.py --words <词表> --base v<上一版> --head "$SHA" --tag v<x.y.z>
```

通过：标题预演退出码 0（它打印的 create 与 edit 是步骤「Release 条目」的兜底，此时不执行）；扫描没有判为泄漏的命中。不过就不推：删掉本地 tag，回到阶段二脱敏，重新批准、提交、冻结。附录：judgments.md「扫描命中判读」、rationale.md「打 tag」。

—— 以下不可逆 ——

### 14 推送

```bash
# Leader 生成；文件里的推送由维护者执行（见执行分工）
python3 scripts/release_commands.py <状态文件> --section push --out .worktrees/release-<x.y.z>/push.sh
```

通过：维护者在自己的终端执行这个文件里的一条命令（预演已在 zsh 与 bash 里对替身远端跑过同一份），四步都成功。任何一步失败整条停下，查明后从失败的那一步重来。附录：rationale.md「推送」。

### 15 核对远端

`python3 scripts/release_commands.py <状态文件> --verify`

通过：退出码 0，两个远端的 master 与 tag 解引用都是冻结的提交，tag 是冻结的 tag 对象。附录：rationale.md「核对远端」。

## 阶段五 发版后（Leader 只读核对，本机部署）

### 16 Release 条目

```bash
python3 scripts/release_ci.py --repo <公开仓 owner/name> --sha <状态文件的 sha> --branch v<x.y.z> --event push --workflow Release --wait 30
SHA=<状态文件的 sha>; TAG=<状态文件的 tag_object>; WT=<发版工作树>
test "$(git -C "$WT" rev-parse HEAD)" = "$SHA" \
  && STATUS=$(git -C "$WT" status --porcelain --untracked-files=all) \
  && test -z "$STATUS" \
  && test "$(git rev-parse "refs/tags/v<x.y.z>")" = "$TAG" \
  && python3 "$WT/scripts/release_notes.py" --check <x.y.z>
```

通过：工作流结论 pass（它已在线核对附件）；`--check` 报正文与线上逐字节一致、latest 徽章是本版。`⚠️ --check 跳过：拿不到线上 Release` 不算通过。顺手看一眼公开仓侧边栏：`gh release list --repo <公开仓 owner/name> --limit 5`。附录：failures.md「Release 条目四种异常」、conditional.md「Release 条目人工接管」、conditional.md「补建历史条目」。

### 17 公开仓 CI

`python3 scripts/release_ci.py --repo <公开仓 owner/name> --sha <状态文件的 sha> --branch master --event push --workflow "AI Team OS CI" --workflow Lint --wait 120`

通过：退出码 0 才算发版完成。红了当场建补丁版本任务，附失败用例与日志链接，并告诉维护者；不撤回已发布的 tag，也不靠重跑刷绿（样例：任务 4cf0cc55，修复并入下一版）。附录：failures.md「CI 结论」、failures.md「负载敏感作业」、failures.md「桌面专属失败」。

### 18 本机更新

`python3 install.py --update`（在主 checkout、master 分支上跑；先 `git -C <主 checkout> branch --show-current` 确认）

通过：输出 `[OK] 本机服务已由 <旧版> 升级到 <x.y.z>`；`notice_list(status="active")` 里没有 `installed_copy_stale` 开头的 key。附录：failures.md「本机服务没换上新版」、failures.md「装机面副本落后」、rationale.md「本机更新」。

### 19 发版后登记

```bash
python3 scripts/release_baseline.py --advance <x.y.z>
python3 scripts/check_codex_trust_drift.py --advance   # 只在 Codex 面有改动时；再把 released_version 改成 <x.y.z>
```

通过：两份基线停在本版，Leader 单独提交，随下一批推私有仓。桌面旧版迁移测试用的旧标签从这份基线推出，不用另改。附录：conditional.md「Codex 面有改动」、rationale.md「发版后登记」。

### 20 收尾对账

`python3 scripts/release_reconcile.py v<上一版> <状态文件的 sha>`

通过：它列出的四项（任务号与任务状态、到期的授权与例外和没跟进的裁定、没有证据的关闭、远端没收回的临时分支）逐项列进发版汇报，当场处理或交维护者；再手工查两项：过了期限的任务、攒够归还条件的隔离用例（failures.md「负载敏感作业」）。任务号只是找 8 位十六进制串，提交号也会被当成任务号，结果当提示看。最后删掉 `<发版工作树>`（`.worktrees/` 下的那种）与 `.worktrees/release-<x.y.z>/`。附录：rationale.md「收尾对账」。

## 原则：联网的核对不进 check_invariants.sh

`check_invariants.sh` 必须离线、确定、可跑；查 Release 条目、CI 结论、远端指向都要联网，塞进去就是一条会因为断网而变绿的红线。预演里联网的阶段也一样：断网得到的是「未验」，不是通过。
