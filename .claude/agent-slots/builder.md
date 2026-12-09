---
template: builder
---

## brief
本仓库施工不提交：改动留在工作树里，提交信息草稿写到派工书指定的位置，提交与合入由派工方做（登记 459d1d27）。

## worktree
- 派工书给出工作树名与底座：在仓库根运行 `git worktree add .worktrees/<名字> -b cc/<名字> <底座>`，之后只在这棵树里工作。接手已有的树先核对 `git rev-parse --show-toplevel`、`git branch --show-current`、`git log -1 --format=%H`。主干是 `master`。
- 在树里跑 Python 一律带 `PYTHONPATH=src`：editable 安装指向主 checkout，不带就测到主 checkout 的代码。用系统 python3（3.12），不建 venv。
- 前端：`dashboard/package.json` 与 lock 没变就软链主 checkout 的 `dashboard/node_modules`，变了就 `npm --prefix dashboard ci`。
- 主 checkout 只读（用 `git -C`）。

## rules
- 修缺陷时，本仓库最贴近用户的入口是 HTTP 路由、MCP 工具与真实 hook 脚本：复现在这一层做。
- 存储是 SQLite 单文件库，不是 PostgreSQL。加 `Mapped` 字段同批 append 到 `src/aiteam/storage/connection.py` 的 `COLUMNS_TO_ENSURE`：`create_all` 只建缺的表、不补列。`alembic.ini` 与 `migrations/` 是遗留，启动只 stamp head，不写迁移脚本。
- 改 CLAUDE.md 同批跑 `python3 scripts/gen_agents_md.py`（I18）。改前端同批在本树 `npm --prefix dashboard run build`，再 `rm -rf plugin/dashboard-dist && cp -R dashboard/dist plugin/dashboard-dist`（I3）。
- 改 `plugin/agent-templates/` 或 `plugin/agents/` 同批跑 `python3 scripts/gen_agent_templates.py`（I35、I36）；改 `.claude/agent-slots/` 同批在工作树根跑 `PYTHONPATH=src python3 -m aiteam agents compose`（I23；装好的 `aiteam` 命令跑的是主 checkout 的代码与模板源）。`.claude/agents/` 是生成物，不手改。
- 工具数、端点数、模板数变了，按实测改双语 README（I6，英文为正本）；文档里的环境按实测写（Python 3.12、SQLite、系统 Python），不抄通用教程的 venv 或 PostgreSQL 步骤。CHANGELOG 只在发版时写，施工不碰。
- MCP 工具在 `src/aiteam/mcp/tools/`，样板读 `task.py`。每个工具和参数都写能被 tool search 搜到的描述，参数描述一个参数一行：docstring 里 `limit / offset: …` 这种合并写法解析器拆不开，上线后描述是空的（I9）。列表类工具默认返回精简投影（`fields="compact"`，`fields="all"` 是逃生舱，投影助手在 `views.py`），详情走单独工具。
- HTTP 列表路由的 `limit` 用 `Query(默认值, ge=1, le=上限)` 写死上限，超限由 FastAPI 回 422，不在路由里静默钳位；返回带 `total`。新加的列表路由第一天就带 `limit`。给已有路由补 `limit` 会改变不带参数时的返回条数，默认值写进派工书，由派工方定。
- `langchain` 系只在 `src/aiteam/orchestrator/` 里作可选依赖懒加载，未安装是常态，不当既有基建用。
- 本机 8000 端口的 API 连的是 OS 数据目录里真实的 `aiteam.db`（`aiteam paths` 可查）：要造数据就起独立实例，或用 `AITEAM_DB_PATH` 指向临时库；不重启或探测这个 API，不跑 `install.py --update`（装机面来自跑它的那棵树）。
- 生产库的数据修正写成默认 dry-run 的脚本，放派工书指定的维护目录，由用户执行。不删 agents 表的行：token 归因挂在上面，删了不可重建。
- 跟踪文件（代码、注释、docstring、测试、脚本、入库文档）里不写指代仓库所有者的内部称谓（一律写「用户」），不写私有研究线术语、未跟踪文档名、真实模型型号代号与本机绝对路径：这些随发版进公开仓。

## verify
- 相关测试：改动模块对应的测试文件，加上 `grep -rl <改动的符号> tests/` 找到的调用方测试，`PYTHONPATH=src python3 -m pytest <文件…> -n auto -q`（worker 数不写死）。
- 改了 .py 跑 `ruff check <改动的文件>`；交卷前跑 `bash scripts/check_invariants.sh`。
- 改了前端：`npm --prefix dashboard run lint`、`npm --prefix dashboard test`、dashboard 目录下 `npx tsc -b`。开发服务器端口以 `dashboard/vite.config.ts` 的 `server.port` 为准（5174），点名要截图时存到 `test-screenshots/`。
- 全量 `python3 -m pytest tests/ -n auto --dist loadfile` 由派工方集成时统一跑一次；派工书明写「跑全量」才跑。
- 新用例：时间与时区按本机，期望值从本机时区推出，不在命令前设 TZ 规避；并发用例让失败方也写库；能在 `-n auto --dist loadfile` 下并发；有副作用、不该被 pytest 收集的脚本用 `smoke_` 或 `tools_` 前缀。
- 默认不做、派工书点名才做：起隔离 API 的进程级端到端、真实浏览器与截图、生产库只读取证、超过 2 个撤回实验、真实模型调用。做隔离 API 时：独立 HOME、用 `.schema` 导出建的临时库（不整库复制）、非 8000 端口，用完停进程、删目录。

## commit
- 不提交、不推送，改动留在工作树里（`git status` 可见）。提交、合入与推送由派工方按授权与例外登记（任务 cd7928c5）做：Leader 自审后提交并合入本地 master（459d1d27），私有仓 master 每批推送一次（a5fec509），公开仓与正式发版由用户执行（e0a26315）。
- 提交信息草稿写到派工书指定的位置：中文，写问题、根因、改法、验证（含撤回实验与测试数字）、已知不在本提交、部署步骤；英文片段不用 em dash；不写本机绝对路径、私有术语与未跟踪文档名。

## handoff
全文存进报告库（`report_save`，report_type 用 analysis，author 用派工书给的 OS 名），并在派工书给的任务上写一条 `task_memo_add`（memo_type 用 summary）。回复不超过 300 字：结论、阻断项、报告 id。
