# Dashboard

[English](dashboard.md) · [简体中文](dashboard.zh-CN.md)

Dashboard 由本机 API 提供。`aiteam service status` 会打印地址，用浏览器打开即可。

## 前端开发服务

```bash
cd dashboard
npm install
npm run dev
# 访问 http://localhost:5174
```

## 用 HTTP 读同一份数据

Dashboard 用 `GET /api/teams/dashboard/summary` 读取团队计数和卡片数据，用 `GET /api/teams/dashboard/live-agents` 读取活跃团队的成员。两个入口都接受 `origin` 选择节点，传入 `origin=` 则只查未记录节点的团队。Agent Live 还接受 `project_id` 筛选团队。

## 页面截图

以下截图是 Dashboard 运行在演示种子库（`scripts/demo_seed.py`）上的样子：一个虚构的产品团队，同时使用 Claude Code 和 Codex 会话。名称、数字和时间都是样例数据，不是真实项目的实测。侧栏常驻总览、任务、项目、报告、用量，其余页面都收在「更多」里。说明文字介绍每个视图展示的内容。

### 总览

总览从正在忙的地方看起。左侧项目栏先列有会话在跑的项目，各带一条任务进度条，没在跑的项目折叠收起。右侧是选中项目的面板：近 7 天做完、正在做、暂缓和待办的任务数；正在跑的每个会话，带宿主、帮手和已运行时长；暂缓的任务和接下来要做的事；再往下是最近动静、最近报告和最近的工作流运行。顶部横幅列出当前等你处理的事。
![总览](screenshots/dashboard-home.png)

### 任务看板

任务墙开头是一份摘要，`task_list_project` 返回的开头也是它：近 7 天做完、正在做、暂缓和待办的任务数；未关、停滞、暂缓最久、久未碰的待办与近 7 天新建的计数；再是最近动静、暂缓与停滞的任务、接下来要做的事。会话简报只带其中的计数。下方按短期、中期、长期三栏排列，进行中按最近动静排序，待办按分数排序。
![任务看板](screenshots/task-board.png)

### 统一检索

顶栏搜索框在本地检索任务、memo、报告和 workflow ID，不调用模型。
![统一检索](screenshots/unified-search.png)

### 待处理

等你处理的事集中在一页，分三个数：要你动手的提示、agent 提给你的决策、等你决定的任务。点哪个数就列哪一类。图中列的是决策，每条附可选方案、建议、标签和紧急程度；填写答复即可决策，也可以驳回。总数同步到侧栏角标和顶部横幅。
![待处理](screenshots/pending-decisions.png)

### 项目详情 — 正在工作的会话

项目页开头是与总览相同的任务进度条，附当前团队、历史团队与已记录会话数，下面分团队与会话、用量、Ecosystem 设置三个标签页。正在工作的会话排在最前：每张 Claude Code Leader 卡片列出会话标题、模型、当前任务、会话 ID 和上下文水位。再往下是 Codex Leader 及其成员、各团队、工作流运行和项目的 Git worktree。
![项目详情](screenshots/project-detail.png)

### Agent 看板

有新鲜工作证据的成员，按派出他们的 Leader 或 workflow 分组。顺序在刷新之间保持不动：团队按组建先后，组内 Leader 在前，其余按派出先后。每张卡片写明成员被派去做什么、最近一步（例如正在读的文件）和距今多久，以及角色和上下文水位。Codex 成员保留原生昵称；等待中和更早的成员折叠在底部。
![Agent 看板](screenshots/agent-lanes.png)

### 工作流观测

每次 Claude Code Workflow 运行都会自动留档：正在跑的在上，下面是最近的运行，各带相位、实际与计划 agent 数、Token、工具调用和耗时。列表可按项目或状态筛选。
![工作流观测](screenshots/workflows.png)

### 工作流详情 — 相位泳道与逐 Agent 遥测

一次 Claude Code Workflow 运行：各相位的 agent 排在同一条时间轴上，失败的契约检查标红；下方表格列出每个 agent 的 Token、工具调用、耗时和状态。
![工作流详情](screenshots/workflow-detail.png)

### 用量概览

用量页打开就是 Claude Code 与 Codex 合在一起的概览：近 30 天的 API 等值金额、消息数、输出 Token、活跃天数与连续使用天数；各项目用量；一整年的活动热力图；再往下是近 7 天和最近 24 小时按模型的用量。可以按项目或宿主筛选，也可以把数字切到 Token 或消息。金额按 API 公开价折算，不是实际账单。
![用量概览](screenshots/usage-overview.png)

### 套餐用量（Codex）

用量页的「套餐（Codex）」标签：5 小时窗口和周窗口的预计套餐可用量（按 API 等值美元计）与原生已使用百分比并列，下方是关闭页面也照常采样的账号监控。这些是按标准 API 费率算出的本机样本估算，不是实际扣费或余额。
![套餐用量](screenshots/plan-usage.png)

### 生态研究平台

纳管的开源仓库：顶部是各研究阶段的仓数与热门主题，下面每个仓库附星标、主语言和主题标签，点开即可进入逐仓研究与集成。
![生态研究平台](screenshots/ecosystem-list.png)
