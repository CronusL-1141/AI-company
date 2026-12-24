# 失败与处置

每种失败长什么样、谁处置。会写 GitHub 的动作都由维护者执行（见 SKILL.md 执行分工）；Leader 只读核对，处理完再核一次。

## 预演退出码

- 0：没有阶段失败；1：有阶段失败；2：用法错误；3：守卫发现真实目录被写，整次停下。
- 退出码 3：立刻停，最高级别上报，报出变了什么，不自行清理真实目录。
- 每个阶段的结果是通过、失败、未验或跳过（不适用，写明为什么）。未验必须带原因与补偿手段：没有容器环境、没装 Codex、没有 zsh、断网或 GitHub 查询出错，都记未验，不记通过。
- 阶段崩溃或超时按失败计；后面不依赖它的阶段照跑，依赖它的记未验。
- 同一阶段连续失败三次就停下上报，不再重试。

## 预检

预检六道门禁：`ruff check src/ tests/`、前端 `npm run lint`、前端实时事件回归（`npm --prefix dashboard test`）、`check_invariants.sh`、`pytest tests/unit/`、Codex 安装更新与数据库迁移、运行恢复这组集成用例。机检条目数以脚本输出为准，别在别处写死范围。手工跑预检时用 `bash scripts/preflight.sh` 全量，不加 `--fast`。

失败长这样：每项后面跟 `✗ <门禁名> 失败`，末尾 `✗ 预检未通过 — 修复后再 push`，退出码非 0。

## 预检豁免

两处既定豁免，警告不拦：

- 未构建 `dashboard/dist` 的环境里，I3 输出 `⚠️ dist 目录缺失（未构建环境可忽略）`。发版必须构建（步骤「双份 dist」），所以发版时这条不该还是警告。
- I16 在 execpolicy rules 或 Codex 二进制缺席时输出 `⚠️ [I16] Codex execpolicy（...）`，本期是占位状态。它转成 ok 的那一天要留意：那意味着这台机器上真的跑了一次宿主校验，结论才有分量。

## 双份 dist 不一致

`❌ [I3] dashboard/dist 与 plugin/dashboard-dist 不是同一次构建，或 index.html 引用了不存在的资源`，下面逐行列出不一致的文件名或缺失的资源。处置：重跑步骤「双份 dist」，不手工拷贝。

## Codex 装机面

- 严格对账 `scripts/check_codex_installed_hooks.py` 退出码 1 是漂移或仅装侧：先查清是没装上还是装侧被改过，不许带红打 tag。check_invariants 里的 I28 只警告（维护者 2026-10-16 裁定，任务 00a77472：提交前工作区必然领先于安装），这里是它的严格版。
- 输出 `[WARN] 本机没有 Codex 侧已安装副本`，或 `scripts/check_codex_isolated_install.py` 退出码 2：这台机器没装 Codex，记「未验 Codex 装机面」，不能当作通过。
- 隔离安装核对退出码 1：脚本点名是哪一步失败，或预览指向了一次性目录之外；它在写之前就停，真实目录没有被写。

## 证据复用

冻结提交的树哈希与预演记下的不同时，预演的结论能不能沿用由脚本判，不由想沿用结论的人判（维护者 12-08 治理裁定第 16 项）：

```bash
python3 scripts/release_evidence.py <预演的发版提交> <冻结提交>
```

- 预演的发版提交只在预演的克隆里（步骤「预演」带了 `--keep`）；先把它取进本仓库再比。
- 两个提交的差异全部落在白名单内才沿用，退出码 0。白名单是 `scripts/release_evidence.py` 的 `WHITELIST`，按路径逐项登记，每项写明读它的代码、测试与工作流；只收读者都与平台无关、且都在冻结提交的本机全量里跑过的文件。版本号与测试文件的改动不进白名单，只钉本清单文本的测试除外；白名单文件里改到的行含任一提交的版本号，也按白名单外算。
- 资产账本 `plugin/config/asset-ledger.json` 不进白名单。账本覆盖的文件（插件的技能、命令与 `loop.md`）目前一个都没登记，所以账本有差异即按白名单外处理；以后要登记这类文件，同批在脚本里加上账本核对：账本的差异只能落在同批改了的白名单文件的条目上，且 I36b 在定稿上通过。
- 白名单外有差异（退出码 1，输出逐条写明哪条在白名单外、为什么）：在冻结提交上重跑步骤「预演」，或由维护者当次接受并记录；维护者接受之前，先由换模型的一方看过差异。Leader 不自行放行。
- 记下两个提交号与差异清单（脚本输出就是），不同环境（本机、远程测试机、CI）的结果分开记。

## 偶发失败

排查在本机或远程测试机上复现，不靠反复推 CI 来回试（12-03 实录：为一个只在 Python 3.15 上偶发的失败推了 12 轮 CI，用掉私有仓当月免费额度的六成）。

## Release 条目四种异常

工作流结论要有一次 `completed success`；一次都没有，说明 tag 还没推上公开仓，或一次推了三个以上 tag（GitHub 不为它产生 push 事件），不能当作通过。失败原因看 `gh run view <run-id> -R <公开仓 owner/name> --log-failed`。`--check` 全绿长这样：

```
✅ 正文与线上逐字节一致（5284 字符）
ℹ️  线上标题: 'v1.17.1 - Source Install Fixed on PEP 668 Python' · 发布时间 2026-11-18T12:10:34Z
✅ latest 徽章 = v1.17.1
```

`⚠️ --check 跳过：拿不到线上 Release` 时退出码是 0，那不算通过，换网络重跑。把它读成「已核对」正好落进这份清单最初要防的漏项形态。

不是全绿时按查到的情形处理。下表的动作都会写 GitHub，由维护者执行；重跑工作流也算，它会真的发布。

| 查到的情形 | 怎么看出来 | 谁、做什么 |
| --- | --- | --- |
| 条目缺失 | `--check` 报没有条目；运行失败或被取消 | 维护者在 Actions 页重跑 Release 工作流，或执行本机打印的 create |
| 条目是草稿 | 运行日志报条目是草稿 | 维护者核对后处理 |
| 正文或标题不符 | `--check` 报正文不一致，或「线上标题」一行不是 tag 说明的第一行 | 维护者执行本机打印的 edit |
| 只是 latest 不符 | 正文一致，`--check` 只报 latest 徽章 | 维护者执行 `gh release edit v<x.y.z> --repo <公开仓 owner/name> --latest`，不重建条目 |

工作流自己的失败日志只报差异，并指回步骤「Release 条目」，不给引用 runner 上文件的命令。本机的 create 与 edit 由同一条命令打印，在冻结工作树上跑；它把正文写成本机的文件，两条命令引用的都是这个文件：

```bash
SHA=<状态文件的 sha>; TAG=<状态文件的 tag_object>; WT=<发版工作树>
test "$(git -C "$WT" rev-parse HEAD)" = "$SHA" \
  && STATUS=$(git -C "$WT" status --porcelain --untracked-files=all) \
  && test -z "$STATUS" \
  && test "$(git rev-parse "refs/tags/v<x.y.z>")" = "$TAG" \
  && python3 "$WT/scripts/release_notes.py" <x.y.z> --title-from-tag    # tag 说明不合格时改用 --title "v<x.y.z> - <英文副标>"
```

维护者手工接管以后怎么收尾，见 conditional.md「Release 条目人工接管」。

## CI 结论

`scripts/release_ci.py` 每个工作流一行结论，按结论处理，不按 `gh run watch` 的退出码一概而论：

- `pass`：写进汇报。发版后的公开仓 CI 全是 pass，发版才算完成。
- `fail`：发版前（完整矩阵）回到阶段二修；发版后 Leader 当场建一个补丁版本任务，附失败用例与日志链接，并告诉维护者，不撤回已发布的 tag。例外见 failures.md「桌面专属失败」。
- `not_triggered`：没有运行，不能当作通过。带 `--wait` 读过仍是它，查工作流是不是停用了（步骤「完整矩阵」）。
- `pending`：还没跑完，再带 `--wait` 读一次。
- `rerun`：被取消，或托管机器容量不足、计费一类原因没排上：不算红。公开仓的由维护者重跑（`gh run rerun <run-id> -R <公开仓 owner/name>`），Leader 等新的结论；公开测试仓的由 Leader 删掉测试分支再推一次（6d73ccdb）。
- `unverified`：查询本身出错（网络、限流、没有 gh）：Leader 重查，不能当作红，也不能当作绿。

失败用例在 Linux（PEP 668）作业上时在本机复现：`python3 scripts/check_pep668_lifecycle.py`（需要在跑的 Docker，Colima 也行）。

## 桌面专属失败

维护者 12-19 裁定 6：本版不带桌面包（conditional.md「本版带桌面包」不生效）、且失败只在桌面专属步骤（`release_ci.py` 标为 desktop 的作业）时，建一条桌面线任务，不出补丁。判定要有日志为证，写进任务；共用步骤失败的照旧按 `fail` 处理。

## 负载敏感作业

这些作业只跑标了 `load_sensitive` 的已知负载敏感用例（名单在 `tests/unit/test_ci_workflows.py` 的 `LOAD_SENSITIVE`），失败时整次运行仍是 success。`release_ci.py` 逐个读失败作业的日志：

- `load_sensitive_known`：失败的都是名单内用例，且失败形态是已知的 hook 客户端超时（hook 的 stderr `post_failed cls=timeout_after_send`，或投递账本断言里的 `('timeout_after_send', None)`）：只把失败用例与运行链接记进对应任务（8a4a7cbf 等），不建补丁任务。
- `load_sensitive_other`：其余一律按 `fail` 处理，包括名单内用例出现别的断言失败、依赖安装失败、收集失败，以及看不出失败原因的情况。

名单内用例的根因任务停在「待验证」时，把这次运行号与该用例在 JUnit 里的结论记进根因任务：绿计一次，红从 0 重数（JUnit 用 `gh run download <run-id> -R <公开仓 owner/name> -p 'junit-load-sensitive-*' -D <空目录>` 取）。连续 3 次都绿，按 `docs/finding-triage-standard.md` 的「偶发失败」一节做移回提交（维护者 12-08 治理裁定第 11 项）。

## 本机服务没换上新版

`install.py --update` 收尾时自己核对并重启本机服务。没打出 `[OK] 本机服务已由 … 升级到 …` 时按它的输出处理：

- `[SKIP]` 说有 agent 在忙：执行本清单的 Leader 自己永远在忙，这是结构性误报。先看清挡的是谁：直读 `agents` 表里 `status='busy'` 的行，只剩 Leader 行，就用 MCP 工具 `os_restart_api` 带 `force=true` 重启，这不是绕过守卫；若是别的会话的 worker 正在跑（0914 实录：另一会话 5 个 worker 有心跳），重启会让它们那几秒的 hook 与 MCP 调用失败，等它们收工再重启，或由维护者拍板。回包里 `old_version → new_version` 对上即算过。
- `[WARN]`：照它的提示跑 `aiteam service status` 核对。
- 验证不要拿空请求体去探 `POST /api/tools/always-load/applied`：它会如实记一条 `count=0, reason=""` 的落地事件进台账。要探端点在不在，用 `GET /api/tools/always-load` 看 `cached` 字段，或查 `events` 表里真实的 `tool.alwaysload.applied` 行。

## 装机面副本落后

`notice_list(status="active")`（会先重跑检测）里有 `installed_copy_stale` 开头的 key，或 `os_config_change("sync_installed_copies")` 的预览不是 `nothing_to_do`（只预览，不应用）：先确认步骤「本机更新」是在主 checkout 的 master 上跑的。仍有落后副本时把预览原样给维护者看，维护者确认后再带 confirm_token 与维护者原话应用。
