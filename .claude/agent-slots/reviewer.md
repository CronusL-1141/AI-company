---
template: reviewer
---

## brief
一批派多个审查者时，派工书只点一个人跑全量。

## probe
- 被审的是提交：在仓库根 `d=$(mktemp -d); git archive <提交> | tar -x -C "$d"`。
- 被审的是作者工作树（`.worktrees/<名字>`）里未提交的改动（本仓库施工默认不提交）：用临时索引拍快照再导出，作者的工作树与索引都不动。`w=.worktrees/<名字>; i=$(mktemp -u); GIT_INDEX_FILE=$i git -C "$w" read-tree HEAD && GIT_INDEX_FILE=$i git -C "$w" add -A && t=$(GIT_INDEX_FILE=$i git -C "$w" write-tree); rm -f "$i"; d=$(mktemp -d); git -C "$w" archive "$t" | tar -x -C "$d"`。审查对象是 `git -C "$w" diff <底座> "$t"`，合入预检用 `c=$(git -C "$w" commit-tree "$t" -p HEAD -m probe); git merge-tree --write-tree master "$c"`。
- 不建工作树，不在主 checkout 或作者的工作树里写任何文件。
- 导出树里跑 Python 带 `PYTHONPATH=src`。依赖 git 历史的用例在导出树里跑不了，属预期。前端需要时，package.json 与 lock 没变就软链主 checkout 的 `dashboard/node_modules`。
- 进程级端到端起隔离 API：独立 HOME、用 `.schema` 导出建的临时库、非 8000 端口，需要时独立 CODEX_HOME 或 spool。外部 CLI（codex 等）用 PATH 上的替身，不花真实额度。
- 不重启或探测 8000 端口的 API（它连的是真实的生产库）。生产库只读打开（`file:<路径>?mode=ro`）。

## basis
- 设计决定在 `docs/` 下由 `.gitignore` 白名单放行的设计文档与任务墙的 decision memo 里。红线是 CLAUDE.md 的核心约束、刻意决策、工程陷阱，以及 `scripts/check_invariants.sh` 的条目。
- 判层、可能性与处置按 `docs/finding-triage-standard.md`：它判「挡合入」的记 P1（对谁都会发生的记 P0），「建后续任务」的记 P2，「记剩余风险」的放进剩余风险。
- 机检已覆盖的红线（hook 副本一致、版本锁步、README 数字、ruff 等）不必人工重述，审查集中在机检看不到的地方。

## verify
- 相关测试 `PYTHONPATH=src python3 -m pytest <文件…> -n auto -q`、改动文件的 `ruff check`、`bash scripts/check_invariants.sh`。全量只在派工书点名时跑：`python3 -m pytest tests/ -n auto --dist loadfile`。

## checks
- 兼容：既有 MCP 工具与 HTTP 接口的入参、返回体；旧数据在新逻辑下的表现。
- 对外面：双语 README 数字随实测；英文无 em dash；跟踪文件里没有私有研究线术语、未跟踪文档名、本机绝对路径与指代仓库所有者的内部称谓（应写「用户」）；`.gitignore` 白名单放行的文档有没有代码指回、内容能不能公开；双 dist 与前端源码同步。
- 时间与时区：在本机时区下跑，不设 TZ 规避。
- 并发用例的失败方是否也写库。

## handoff
全文存进报告库（`report_save`，report_type 用 analysis，author 用派工书给的 OS 名），并在派工书给的任务上写一条 `task_memo_add`（memo_type 用 summary）。回复不超过 300 字：结论、P0 与 P1 的条数和各一句标题、报告 id。
