# MCP tools

[English](mcp-tools.md) · [简体中文](mcp-tools.zh-CN.md)

Every tool group, and how to load fewer of them.

## Loading fewer tools

Choose the MCP surface for each client instead of loading every capability into every session.

- **alwaysLoad dynamic rotation**: at session start a single SQL recomputes the hot-tool whitelist by **7-day real call frequency** (>=2-day span gate against bursty spikes + 20% hysteresis, hard cap <=5), and CC skips ToolSearch for them. Not additive, not hand-tuned; any stats failure silently degrades to all-defer, and every whitelist is logged for audit.
- **`AITEAM_TOOLSETS` group switch**: 19 capability-domain toolsets; a startup env var decides which modules register. `default` core profile = task/team/memory/infra/reports/notices (30 tools, hard cap <=50), with incremental `default,ecosystem` - fits non-CC clients that cap tool counts.
- **`AITEAM_READONLY` read-only profile**: an orthogonal overlay that strips every write tool by explicit list and keeps only read tools - ideal for audit / observer sessions. A write tool is one that creates, changes or deletes records, holds a lease or changes configuration; housekeeping built into list reads (such as notice refresh or moving old briefings to expired) still happens.

## Settings

The MCP server can expose the full tool inventory or a smaller set for each client. Two environment variables are read at server startup; configuration changes take effect on the next start, not in an already running server.

**`AITEAM_TOOLSETS`** - pick which capability-domain groups register:

- unset or `all` - the full registered inventory (backward compatible)
- `default` - core groups only (`task,team,memory,infra,reports,notices` = 30 tools, hard-capped at <=50)
- a comma list of group names, mixable with `default` for incremental loading, e.g. `AITEAM_TOOLSETS=default,ecosystem`
- unknown names are warned on stderr and ignored (a config typo never blocks server start)

**`AITEAM_READONLY=1`** - orthogonal overlay that strips every write tool (create/update/delete/apply/send/... plus `os_restart_api`) after registration, keeping only read tools: a write tool creates, changes or deletes records, holds a lease or changes configuration, while housekeeping built into list reads (notice refresh, old briefings moved to expired) still happens. Handy for audit/observer sessions.

The 19 groups (default groups marked *):

| Group | Tools | Group | Tools | Group | Tools |
|---|---|---|---|---|---|
| task * | 9 | project | 6 | links | 3 |
| team * | 2 | agent | 6 | channels | 8 |
| memory * | 6 | meeting | 10 | task_analysis | 2 |
| infra * | 8 | briefing | 4 | watchdog | 1 |
| reports * | 3 | analytics | 4 | workflows | 3 |
| notices * | 2 | ecosystem | 42 | assets | 4 |
| feedback | 4 | | | | |

```bash
# Example: lean core + ecosystem, read-only
AITEAM_TOOLSETS=default,ecosystem AITEAM_READONLY=1 python3 -m aiteam.mcp.server
```

## Tool map

127 MCP tools across 20 modules.

> The tables below are a curated selection - the full inventory lives in `src/aiteam/mcp/tools/` and is machine-counted by `scripts/check_readme_numbers.sh`.

### Team Management

| Tool | Description |
|------|-------------|
| `team_status` | Get team details and member status |
| `team_list` | List all teams |

### Agent Management

| Tool | Description |
|------|-------------|
| `agent_update_status` | Update recorded Agent status |
| `agent_list` | List team members |
| `agent_template_list` | Get available Agent template list |
| `agent_template_recommend` | Recommend the best Agent template based on task description |

### Task Management

| Tool | Description |
|------|-------------|
| `task_run` | Create a team task with parent/dependency links and waiting state; does not launch execution |
| `task_status` | Query a task's full record; its memo history comes as a count plus the latest memo |
| `task_create` | Create a project task with parent/dependency links; `auto_start` changes status only, and the retired `task_type` remains a no-op |
| `task_create_batch` | Atomically create 1-100 tasks with local `@key` references and an idempotency key |
| `task_update` | Update or clear fields, reparent tasks, record waiting, and check revisions; completion validates children and unlocks dependencies |
| `task_memo_add` | Add an execution memo to a task; returns a short receipt, not the content |
| `task_memo_read` | Read task memos, newest first, filtered by type or time and paged on the server |
| `task_list_project` | List all tasks under a project |

See the [MCP argument guide](task-wall-mcp-guide.md) and
[task lifecycle and usage evidence contract](task-usage-implementation-design.md)
for clearing fields, conflict handling, waiting states and completion rules.

### External Codex Usage

| Tool | Description |
|------|-------------|
| `usage_reconciliation` | Compare saved journal, agent registration and external execution evidence; report scope, gaps and truncation without running a model |

Use `aiteam codex-exec run --caller-harness claude-code -- --ephemeral "TASK"`
to retain minimum usage receipts for an external Codex execution. Add explicit
`--project-id` and `--task-id` values to attribute it. The command streams native
JSONL to stdout and keeps a private local ledger for retry if the API is unavailable.
Existing direct `codex exec` calls are not intercepted. Receipts without verified
account, model and tier information remain separate from subscription estimates.
See [the external execution guide](../src/aiteam/data/USAGE.external-exec.md).

### Meeting System

| Tool | Description |
|------|-------------|
| `meeting_create` | Create a structured meeting (8 templates, keyword auto-select) |
| `meeting_send_message` | Send a meeting message |
| `meeting_read_messages` | Read meeting records |
| `meeting_conclude` | Summarize meeting conclusions |
| `meeting_template_list` | Get available meeting template list |
| `meeting_list` | List all meetings |
| `meeting_update` | Update meeting metadata |

### Channel Communication

| Tool | Description |
|------|-------------|
| `channel_send` | Send to a channel and optionally mention current session names in the project |
| `channel_read` | Read messages from a channel |
| `channel_unread` | Count unread messages for the session across the project's channels |
| `channel_read_ack` | Acknowledge messages through the last one actually read in a channel |
| `channel_mentions` | Look up mention history for a specific name |
| `channel_identity` | Rename the session, restore its system name, or add and drop task assignments |
| `channel_who` | Find current session names, task owners and observable Codex windows |
| `session_launch` | Start a visible Claude Code or Codex session in a registered project with a first message and its source |

Use `channel_who` for the recipient's current `name` or pass `task_id` to find owners. To leave a note on the task itself, use `task_memo_add`. To send a mention, the project must resolve from your working directory or be supplied as `project_id`. A bad mention rejects the entire message and returns guidance in `rejected`. If a known recipient is away, the message is stored and the receipt lists them under `unheld`. Use your current name as `sender` so the recipient can reply. The API fills it in when it can identify a Claude Code caller in the same project.

Follow the unread hint to read messages, then acknowledge once per channel through the last message you actually read there. Codex uses the current name from the hint as `reader`. The inbox retains unread mail from a session's previous names and legacy mentions to host or task names. When another session claims a released name, the unread mail for that name transfers with it.

The agent launch switch in Settings defaults to on. Turning it off leaves the CLI and Dashboard available.
Launches require a standalone API that runs one worker and listens on loopback. The host may ask you to trust the folder in the window first.
Mentions and messages never open windows. Launch history keeps the full first message.

### Debate System

| Tool | Description |
|------|-------------|
| `debate_start` | Start a structured 4-round debate (Advocate→Critic→Response→Judge) |
| `debate_code_review` | Start a code review debate session |

### Intelligence & Analysis

| Tool | Description |
|------|-------------|
| `failure_analysis` | Frozen: record a failed task's root cause |
| `decision_log` | Log a decision to the cockpit timeline |
| `context_resolve` | Resolve current context and retrieve relevant background information |

### Memory System

| Tool | Description |
|------|-------------|
| `memory_search` | Search team memory - recency-window recall within scope + pure-Python BM25 rerank (Chinese bigram, no embeddings) |
| `memory_add` | Write a direction-layer memory (preference/correction/design intent, 4 kinds; bucket quotas 1200/1500/300 chars, <=400 chars per entry, supersedes swap; swapping a global/user entry needs `confirm_shared_scope=true`) |
| `memory_invalidate` | Explicitly invalidate a direction-layer memory (by id or unique substring; invalidate, never delete - auditable); global/user entries, which every project inherits, and legacy team/agent entries need `confirm_shared_scope=true` |
| `memory_list` | List shared direction-layer entries, optionally filtered by kind |
| `memory_reconcile_candidates` | On-demand reconcile coarse pass (zero-LLM): BM25-paired candidate groups + direction-layer inventory + promotion material + operation guide; takes the project's reconcile lease (`peek=true` only looks) |
| `memory_reconcile_apply` | Apply agent-confirmed reconcile operations (merge / invalidate / score / promote); idempotent, size guardrails enforced on promote; runs only for the lease holder and only on the current project's memos |

### Knowledge Layer

| Tool | Description |
|------|-------------|
| `unified_search` | Three-arm RRF search across memos / reports / tasks - BM25 full-text + knowledge-graph fanout + exact ID match |
| `link_query` | Query the cross-domain reference graph by node (what references this / what does this reference) |
| `link_trace` | Trace a reference chain from any OS ID (wf_id / commit / task uuid) with evidence snippets |

### Claude Code Model Governance

| Tool | Description |
|------|-------------|
| `model_config_get` | Read observed Claude Code model names and its startup default |
| `model_config_set` | Set Claude Code's startup default with protected writes to its settings; does not control Codex |

### Trust & Reliability

| Tool | Description |
|------|-------------|
| `verify_completion` | Verify task completion (status + memo check, anti-hallucination) |

### Analytics

| Tool | Description |
|------|-------------|
| `task_execution_trace` | Get unified execution timeline for a task |
| `diagnose_task_failure` | Frozen: diagnose why a task failed |

### Briefing System

| Tool | Description |
|------|-------------|
| `briefing_add` | Add a decision item for user review |
| `briefing_list` | List pending briefing items |
| `briefing_resolve` | Resolve a briefing item with a decision |
| `briefing_dismiss` | Dismiss a briefing item |

### User Notices

| Tool | Description |
|------|-------------|
| `notice_list` | List the notices OS shows the user (summary rows; pass `key` for one notice in full) |
| `notice_dismiss` | Dismiss a notice for good, or snooze it for some hours |

### Workflow Asset Backup

| Tool | Description |
|------|-------------|
| `asset_backup_status` | Enrolled config folders, what each has backed up and what not (secret-scan holds, oversize), pending scan hits |
| `asset_root_enroll` | Enroll this session's Claude Code config folder into a profile (backed up at once and on every session boundary and file write), or ignore it; macOS only |
| `asset_backup_run` | Compare an enrolled folder now and back up what changed |
| `asset_scan_resolve` | The user's answer to a secret-scan hit, in their own words (audited): allow that content, or exclude the file |

### Feedback to the Maintainers

| Tool | Description |
|------|-------------|
| `feedback_draft` | Draft a bug report (a GitHub Issue) or an idea (Discussions, Ideas) for the AI Team OS maintainers: secrets refused, personal paths and names rewritten, private terms refused; returns the exact text, similar posts and a content hash |
| `feedback_submit` | Publish a draft once the user confirms it in the client's own dialog; without gh, the user authorizes OS's GitHub App in a second dialog (issues and discussions of the feedback repository only); without a dialog, hands the user a prefilled GitHub page instead |
| `feedback_account` | Which way feedback goes (the user's gh or OS's GitHub App authorization) and as whom; sign the App authorization out |
| `feedback_list` | The feedback filed from this machine: kind, title, status, GitHub number and link |

### Reports (Database-backed)

| Tool | Description |
|------|-------------|
| `report_save` | Save a report to database with project isolation (research/design/analysis/meeting-minutes) |
| `report_list` | List reports with filtering by project, type, author, topic |
| `report_read` | Read a report by ID |

### Ecosystem Research (42 tools)

The single largest tool family - the full research funnel from scan to integration:

| Tool | Description |
|------|-------------|
| `ecosystem_scan` / `ecosystem_scan_periodic` | GitHub scan by project profile (stars / topics), one-off or periodic |
| `ecosystem_search` / `ecosystem_search_by_capability` | Search the archived research knowledge base |
| `ecosystem_deep_review_request` / `..._request_batch` | Dispatch architecture deep-review agents, single or batched |
| `ecosystem_tag_list` / `..._apply_batch` / `..._dispatch_llm` | Tag rule engine + LLM-assisted tagging |
| `ecosystem_summary_weekly` / `..._top_n` / `..._health` | Weekly digests, top-N and knowledge-base health reports |
| `ecosystem_diff_period` / `ecosystem_index_diff_latest` | Period-over-period diffs + index reconciliation |
| `ecosystem_mark_as_reference` / `ecosystem_start_integration` | Stage-3 marking: keep as reference, or kick off an integration task |
| … | Full family of 42 tools: see `src/aiteam/mcp/tools/ecosystem.py` |

### Prompt Registry

| Tool | Description |
|------|-------------|
| `prompt_effectiveness` | Frozen: view template effectiveness metrics |

### Project Management

| Tool | Description |
|------|-------------|
| `project_create` | Create a project |
| `project_list` | List all projects |
| `project_update` | Update project settings |
| `project_delete` | Delete a project |
| `project_summary` | Get a quick project status summary |

### System Operations

| Tool | Description |
|------|-------------|
| `os_health_check` | Check whether MCP can access the API and verify the local API process identity |
| `os_restart_api` | Restart safely; `dry_run=true` previews imports and `source_root` selects the checkout |
| `os_config_change` | Change the user's installation only after a previewed consent: preview with sha256 per file and a 10-minute token, then apply with the user's words; backs up first and records a decision event |
| `event_list` | View the system event stream |
| `agent_activity_query` | Query agent activity history and statistics |
| `find_skill` | 3-layer progressive skill discovery (quick recommend / category browse / full detail) |

Development restarts can first use `os_restart_api(source_root="/absolute/repo", dry_run=true)`
to verify imports without stopping the service. A restart keeps the database and registered address.
If the API is unresponsive or the MCP connection is unavailable, use `aiteam service restart`
from a terminal. A restart checks local service ownership and whether sessions are working.
`aiteam service status` reports the running API address, version, and startup source.

Event delivery isolates slow WebSocket clients with bounded concurrent sends. Dashboard events
coalesce query refreshes over 200 ms, preserving in-flight requests until a 30-second refresh
deadline. Only the captured request is cancelled at that deadline; a newer request on the same
query key is preserved. Later events can retry without a permanently stuck prefix. Ordinary API
traffic uses at most four of the five SQLite admission slots, leaving one available for hook
events; the total limit remains five.
