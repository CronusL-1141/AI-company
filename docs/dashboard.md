# Dashboard

[English](dashboard.md) · [简体中文](dashboard.zh-CN.md)

The Dashboard is served by the local API. `aiteam service status` prints the address; open it in a browser.

## Dashboard development server

```bash
cd dashboard
npm install
npm run dev
# Visit http://localhost:5174
```

## Reading the same data over HTTP

Dashboard team reads use `GET /api/teams/dashboard/summary` for counts and cards and `GET /api/teams/dashboard/live-agents` for members of active teams. Both accept `origin` to select a node, with `origin=` selecting teams whose node was not recorded. Agent Live also accepts `project_id`.

## Screenshots

These screenshots show the Dashboard running on a seeded demo database (`scripts/demo_seed.py`): a fictional product team working with Claude Code and Codex sessions. Names, numbers and times are sample data, not measurements from a real project. The sidebar keeps Overview, Tasks, Projects, Reports and Usage in view and puts every other page under **More**. The captions explain what each view shows.

### Overview

The overview starts from what is busy. The rail on the left lists the projects with a session at work first, each with a task bar, and folds the quiet ones away. The pane on the right shows the picked project: tasks done in the last 7 days, running, on hold and to do; each session at work with its host, helpers and running time; what is on hold and what comes next; then recent activity, reports and workflow runs. The banner on top shows what currently waits on you.
![Overview](screenshots/dashboard-home-en.png)

### Task Board

The task wall opens with the digest that `task_list_project` also leads with: tasks done in the last 7 days, running, on hold and to do; the open, stale, longest-on-hold, long-untouched and newly created counts; then recent activity, what is on hold or stale, and what comes next. Session briefs carry only its counts. Below it, the short-, mid- and long-term columns list running work by latest activity and the backlog by score.
![Task Board](screenshots/task-board-en.png)

### Unified Search

The search box in the header finds tasks, memos, reports and workflow IDs locally, without a model call.
![Unified Search](screenshots/unified-search-en.png)

### Pending

One page for what waits on you, in three counts: notices that ask you to act, decisions that agents raised, and tasks waiting on your decision. Pick a count to list it. Here it lists the decisions, each with options, a recommendation, tags and urgency: resolve one with your answer or dismiss it. The total feeds the sidebar badge and the banner.
![Pending](screenshots/pending-decisions-en.png)

### Project Detail - Sessions at Work

A project's page opens with the same task bar as the overview, its current and past teams and recorded sessions, and tabs for teams and sessions, usage and ecosystem settings. The sessions at work come first: each Claude Code Leader card shows the session's title, model, current task, session ID and context watermark. Further down are the Codex Leader with its members, the teams, workflow runs and the project's Git worktrees.
![Project Detail](screenshots/project-detail-en.png)

### Agent Board

Members with fresh working evidence, grouped by the Leader or workflow that dispatched them. The order holds from one refresh to the next: teams as they formed, the Leader first, then members as they were sent out. Each card shows what the member was dispatched to do, its latest step (such as the file it is reading) and how long ago, its role and its context watermark. Codex members keep their native nicknames; waiting and earlier members are folded at the bottom.
![Agent Board](screenshots/agent-lanes-en.png)

### Workflows

Every Claude Code Workflow run is recorded automatically: running ones on top, then the latest runs, each with its phases, actual and planned agent counts, tokens, tool calls and duration. Filter the list by project or status.
![Workflows](screenshots/workflows-en.png)

### Workflow Detail - Phase Swim Lane and Per-Agent Telemetry

One Claude Code Workflow run: every phase's agents on a shared timeline, with the failed contract check in red, and a table of tokens, tool calls, duration and state for each agent.
![Workflow Detail](screenshots/workflow-detail-en.png)

### Usage Overview

The Usage page opens on Claude Code and Codex together: the last 30 days in API-equivalent dollars, messages, output tokens, active days and streak; each project's share; a year-long activity heatmap; then the last 7 days and the last 24 hours by model. Filter by project or host, or switch the figures to tokens or messages. Amounts are converted at public API prices, not an actual bill.
![Usage Overview](screenshots/usage-overview-en.png)

### Plan Usage (Codex)

The Usage page's Plan (Codex) tab: estimated plan capacity in API-equivalent dollars for the 5-hour and weekly windows, next to the native percentage used, and the monitor that keeps sampling while the page is closed. These are local-sample estimates at standard API rates, not charges or balances.
![Plan Usage](screenshots/plan-usage-en.png)

### Ecosystem Research Platform

The tracked open-source repositories: counts by research stage and the top topics up top, then each repository with stars, language and topic tags, ready to open for research and integration.
![Ecosystem](screenshots/ecosystem-list-en.png)
