# 条件模块

只在生效时读。生效与否不靠印象判。

## 怎么知道哪些模块生效

- 步骤「升级事实表」末行的「生效的条件模块」（预演第 6 阶段在试发版提交上再算一遍）：`codex_surface`、`codex_registration_and_scripts_together`、`new_hook_event`、`irreversible`、`upgrade_drill`，为真或非空即生效。
- 预演第 12 阶段读到的公开仓变量 `AITEAM_DESKTOP_RELEASE` 指向本版：conditional.md「本版带桌面包」生效。
- 发版后的情形：conditional.md「Release 条目人工接管」与 conditional.md「补建历史条目」按当时查到的情况生效。

## Codex 面有改动

`codex_surface` 为真（本批 `plugin/harness/codex/` 有任何改动）时逐条走。这几条机检替不了：机检能证明清单自洽，证明不了这次改动对用户机器意味着什么。

- 新增或改动的 handler 是不是 takeover：见 judgments.md「Codex 面的 kind」。把一个 takeover 混进来而不说，等于在用户不知情的情况下改变了他能执行的动作范围。
- `hook-trust.lock` 变了就必须写授信提示，且按入口分列：CLI 与 TUI 走 `/hooks` 重新授信，Desktop 走「设置 → 编码 → 钩子」。授信键钉在组序号与 handler 序号上，在中间插一条会让它后面每一条静默失信：用户那边没有任何提示，只是从此不再触发。漏写这句话的代价不是报错，是一批钩子安静地死掉。
- 清单不用自己算：机检 I17b（`scripts/check_codex_trust_drift.py`）拿 `hook-trust.baseline.lock`（上次发布面，即用户已授信的那份）对账当前锁，打印要用户授信的名单，粘进 Release notes 即可；出现没声明的「槽位复用」它直接红，那种改动不该发出去（把改动挪到该事件尾部，或拆两批发）。确实要原位换掉某条注册时，把位置逐条列进 `hook-trust.baseline.lock` 的 `retrust`：没列而变、列了没变都红，所以名单就是用户要重新授信的那几条。
- 发布后推进授信基线：步骤「发版后登记」。不推进，下一版的对账基准停在旧版本，名单越报越长且失真。
- `AGENTS.md` 过一遍公开面扫描（judgments.md「公开面扫描」）。改了 `CLAUDE.md` 的批次必须同批跑 `python3 scripts/gen_agents_md.py`，否则 I18 红。
- `hooks.json` 的改动与脚本的改动不同批发布（`codex_registration_and_scripts_together` 为真即违反）。换脚本内容不会失信（实测：替换脚本字节而不动清单，钩子照常触发、授信项仍在），改注册面才会。两件事混在一批里，用户分不清「要重新授信」是因为哪一处，出了问题也无从二分。

## 新增 hook 事件

`new_hook_event` 非空时复核一次插件自愈的让位逻辑：`plugin/hooks/auto_install.py` 的 `_main_chain_registered` 只看「有没有任何注册」，旧源码安装的主链加 marketplace 插件的混装用户，新事件会被让掉、不运行（任务 fc0282b2，已列入已知边缘问题登记 34856c89）。结论写进提交说明与升级须知。

## 含无法撤销的改动

`irreversible` 为真时生效。这类改动出了问题，再发补丁版本也恢复不了用户已经丢掉的数据。

- 含不含按 `docs/finding-triage-standard.md` 的「无法撤销」一节判（维护者 12-08 治理裁定第 15 项）：改到那里列出的路径默认判含；要判不含须写理由，经换模型的审查同意；未知按含。Leader 不凭印象判，预演 agent 只报事实与默认结论。
- 提交说明写明本版含不含，判不含的写理由。
- 打 tag 前的完整矩阵原本只为这类版本加跑；维护者 12-19 裁定起每一版都跑（步骤「完整矩阵」），这里不再另加一轮。

## 动了迁移或表结构

`upgrade_drill` 为真时生效（维护者 12-19 裁定 2）。

- 预演第 5 阶段在真实数据库的副本上用候选版启动，只在 macOS 上做；超过启动上限（默认 300 秒）列为挡发版。单独重跑：`python3 scripts/release_drill.py --data-dir <真实数据目录> --work <一次性目录> --expect-version <x.y.z>`（真实数据目录用 `aiteam paths` 查）。
- 启动时跑的回填与迁移，在新库、老库、迁到一半的库上都要幂等（`COLUMNS_TO_ENSURE` 式补列）：新库与老库由生命周期阶段跑到，真实老库由升级演练跑到，迁到一半的库看施工时的用例，没有就在挡发版清单里记未验。

## 本版带桌面包

公开仓变量 `AITEAM_DESKTOP_RELEASE` 选中本版时生效。入口与先后见 `desktop/release/README.md`：

- 请维护者批准之前，五份人工验收材料已核对、选中同一提交的成功候选构建；
- Release 条目建好后，工作流从原候选产物附上安装包、候选清单与校验文件并回读核对；产品站点的更新清单在 GitHub Release 之后发布。

本版不带桌面包时，桌面专属步骤的失败按 failures.md「桌面专属失败」处理。每次正式发版后，桌面旧版迁移测试用的旧标签变量都要改到上一个正式版（步骤「发版后登记」）。首次随版本发布桌面包时按实际走一遍再补全本节。

## Release 条目人工接管

维护者手工建或改了条目（比如 tag 说明不合格、只能用 `--title` 覆盖标题），就不再要求工作流重新跑绿：同一个冻结 tag 重跑，还会在同一处失败。按三件事收尾：

1. Leader 记下工作流失败的原因（`gh run view <run-id> -R <公开仓 owner/name> --log-failed` 的要点），写进汇报；
2. 维护者确认覆盖用的标题；
3. Leader 在冻结工作树上跑步骤「Release 条目」里的 `--check`（正文与 latest），再读条目的发布状态与标题：`gh release view v<x.y.z> -R <公开仓 owner/name> --json isDraft,name,publishedAt`，`isDraft` 为 false、`name` 等于第 2 条确认的标题，就算完成。

## 补建历史条目

tag 早已推上去、工作流不会再跑时，用 `python3 scripts/release_notes.py <x.y.z> --backfill` 打印命令，由维护者执行；随命令打印的注意事项（`--verify-tag` 校验的是远端、按版本升序逐个 create）照做。

`--check` 的逐字节可比性只从 v1.10.0 起成立：v1.9.0 及更早的条目正文是手写的，与 CHANGELOG 段实质不同（实测 v1.9.0 线上 1375 字符，CHANGELOG 段 4012 字符）。条目只建在公开仓；私有仓从来没有 Release 条目，那不是漏项，别去补。
