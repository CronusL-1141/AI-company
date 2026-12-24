# Features

[English](features.md) · [简体中文](features.zh-CN.md)

What AI Team OS records and what you can do with it, one capability at a time.

## How It Works

**You set the scope. Each root session has its own Leader.** A Claude Leader and a Codex Leader can contribute to the same project without pretending to be the same process or sharing host configuration.

1. Resolve the project and read its task wall, relevant memos and memory.
2. Let the session's Leader coordinate authorized work using its host's native agent tools. Members belong to their parent team; Codex's native nicknames stay distinct from roles and task names.
3. Record progress, decisions and reports through the shared MCP tools. Other sessions can pick them up through the same project records and channels.
4. Inspect the Dashboard to compare recorded work with current activity. The observation updates label the host, show only fresh working evidence in current views and fold waiting or historical records away without deleting them.

Claude Code's installed hooks can supply startup briefings and direction-layer context automatically. Codex can read the same records through MCP, with its own adapter handling supported observations. The OS does not replace either host's scheduler, permissions or agent lifecycle.

## Sessions and handoffs

Shared project records and channels connect sessions while execution stays native to each host:

- **One Leader per root session**: the implementation combines registered sessions with Claude file observations and labels `Claude Leader` and `Codex Leader` explicitly. Native Codex children join the parent team instead of becoming extra Leaders.
- **Current work and history**: fresh `busy` evidence drives the current roster; waiting, closed and stale records remain available as history. Unknown source or model information stays unknown.
- **Project and worktree visibility**: inspect current tasks, observed context and uncommitted work before handing off or continuing a session.
- **Cross-host messages**: use `channel_send` and `channel_read` to exchange messages across hosts.
- **Launch a session on demand**. In a registered project, run `aiteam launch codex --prompt "Summarize this project"` or open a new session from a project or task in the Dashboard. On macOS the OS tries Orca, then Terminal. On Linux it returns a command to run yourself. Settings shows the first message, its source and whether the session has checked in.
- **Claude Code extensions**: installed CC hooks re-inject the session brief after compaction and support session-registry observations and background-job visibility. These injection paths are not Codex features.

## Work that can be resumed

The task wall gives a running Leader a durable plan:

- Find the next authorized item and record ownership before dispatching native agents.
- Keep blockers and approval requests visible through task memos and briefings.
- Hand off progress and evidence so another session can continue without guessing.
- Turn research findings and review decisions into explicit follow-up tasks.

Continued execution depends on the host session and the automation you enable. Persistent records do not imply an always-running model.

## Messages and notifications

These are different operations, not one universal background scheduler:

- **Wake on mention**: an idle session on this machine that a peer mentions on a channel starts a turn to read it. It is on by default and can be turned off per host in Settings.
- **Prompt-time notification**: an installed unread hook can show a message when the host starts the next prompted turn.

Keep authorization and execution separate from notification. A pending task or new message does not grant permission to start unrelated work.

## Memory

Keep team preferences and task evidence available across sessions, without relying on a single chat's remaining context.

- **Direction layer** (user preferences / corrections / design intent, 4 kinds): stored with per-bucket character quotas (global 1200 + 1500 per project + user 300 = 3000 chars, <=400 chars per entry), replacement via `supersedes` and auditable invalidation rather than deletion. Writes are scanned for invisible characters, instruction-override patterns and credential shapes. Claude Code's SessionStart and SubagentStart hooks inject this context; Codex retrieves the shared records through its configured tools.
- **Episodic layer** (`task_memos` ledger): task-level execution memos promoted to a dedicated table (row IDs / invalidation axis / quality score / scope_path), recalled on demand via pure-Python **BM25 Chinese retrieval**.
- **On-demand reconcile** (`memory_reconcile`): zero-LLM BM25 candidate clustering, then merge / invalidate / score / distill on agent confirmation - "the agent computes, the tool persists", with no background resident process introduced.

Surfaces: MCP `memory_add` / `memory_list` / `memory_invalidate` / `memory_search` / `memory_reconcile_candidates` / `memory_reconcile_apply`.

## Search and the reference graph

Everything the OS records - task memos, reports, tasks - becomes recallable knowledge:

- **Reference graph (P1a)**: a zero-LLM regex extractor mines OS-native ID references (wf_id / commit hash / task uuid / `[[memory]]`) out of memos and reports into an append-only `knowledge_links` table - the graph is a derived view, rebuildable from source text at any time
- **Unified search (P1b)**: `/api/search` fuses three arms via RRF - BM25 full-text (Chinese bigram native), knowledge-graph fanout (an ID query pulls in everything linked to it), and exact ID-prefix / title match
- **Global search box** in the Dashboard header, plus MCP tools `unified_search` / `link_query` / `link_trace` - recall past work by natural language ("how was the attribution fix done"), a `wf_` id, or a commit hash

> **Why zero-LLM retrieval?** ID extraction and search run locally without a model call, and the graph can be rebuilt from source text. Reading retrieved results into an agent's context still consumes that host's normal context budget.

## Task wall, reports and meetings

Governance ledger and panoramic visualization - everything leaves a trace:

- **Task wall**: a live board of pending / in-progress / done, event-driven + intelligent Agent matching + deadlock detection
- **8 structured meeting templates** (keyword auto-select, built on Six Thinking Hats / DACI / Design Sprint) - every meeting must produce an actionable conclusion; "we discussed but didn't decide" is not an outcome
- **Shared React 19 Dashboard**: project task walls, reports, agent activity and the Activity page (the last day's charts above the event stream) sit alongside the Claude-specific Workflow and model-governance views.

## Teams, templates and debates

Coordinate native agents and peer Leaders without flattening their identities:

- **8 agent templates** organized by the kind of work: builder, reviewer, researcher and architect, plus the meeting facilitator, two debate roles and a general team member. A project fills the templates' slots with its own rules and `aiteam agents compose` writes its project-level versions. Claude Code installs them as native templates; the Codex adapter installs builder, reviewer, researcher and architect as Codex roles.
- **Department grouping** - Engineering / QA / Research with cross-team coordination
- **Channel communication**: `team:` / `project:` / `global` channels with `@mention` support
- **Cross-host messaging** gives each session one current name and one project inbox. Claude Code and Codex CLI/Desktop have shown unread hints at prompt time. Codex feeds the hint into structured `additionalContext`.
- **Debate mode**: 4-round structured debate (Advocate→Critic→Response→Judge) via `debate_start` / `debate_code_review`

## Claude Code Workflow runs

The OS does not intercept CC's built-in **ultracode/Workflow** - it becomes its persistent governance layer. Every Workflow run is automatically tracked into the OS, with no manual team setup:

- **Auto-tracking**: a hook turns each Workflow run into an OS "team" (`workflow-<wf_id>`) the moment it starts
- **Dashboard `/workflows`**: a live feed of run cards, a phase swimlane timeline, and per-agent telemetry - tokens / duration / status / tool-call counts, advancing live via incremental journal tailing while a run executes
- **Calibrated stall detection**: the stall threshold was calibrated on 3,378 real agent intervals (p99 = 77.6s, longest healthy silence 173.8s) and set at 5.2× the worst healthy case - it flags late rather than crying wolf
- **Project-detail integration**: workflow team rows carry an inline run summary (status / agent count / duration / finish time) plus a "view swimlane" deep link; members display semantic phase labels (e.g. `audit:sourceA`) instead of ids
- **Claude Leader file observations**: the backend can supplement registered Leaders with session, model and liveness observations from Claude's local records. Codex identity follows its separate native metadata path.
- **MCP tools**: `workflow_list` (browse runs), `workflow_get` (full archive + per-agent rows), `workflow_reconcile` (repair from on-disk snapshots after the OS was offline)
- **Self-healing ingestion**: hook receipt anchors + on-disk snapshot reconciliation + a reaper backstop close offline gaps automatically - finished runs on disk are ingested idempotently; cross-project attribution matches the on-disk path slug against registered projects

## Ecosystem research

A project-isolated **knowledge base** that accumulates research findings over time. Each repo progresses through 4 stages (a progressive funnel, since v1.5.0), with token-efficient triggers and append-only history:

- **Stage 0 - Auto shallow-summary on archive**: newly-archived repos automatically get a 200-400 char `researcher` summary (core function / positioning / advantages). 8-class failure handling with **self-learning hooks** (3+ same-class fails surface through `self_learning_pending`; the queue exposes recorder/searcher injection points you can wire to your own lesson store)
- **Stage 1 - On-demand architecture analysis**: user picks research direction ("memory_system") → batch-dispatch `researcher` agents to read architecture key files
- **Stage 2 - Multi-perspective debate**: triggers existing `debate_start` (NOT a built-in debate engine - **reuses meeting system**)
- **Stage 3 - Reference / Integrate marking**: `mark_as_reference` adds tag for future quick recall; `start_integration` triggers existing `task_create` for actual implementation
- **Active vs Full dual-view**: data is **append-only forever**. Stars-falling repos kept (just `is_active=False`); stars climbing back auto-promotes + re-queues Stage 0
- **Dashboard `/ecosystem`**: list with stage badges + research timeline + project filter dropdown + candidate-filter page (`/ecosystem/research`) + per-project settings tab - the single largest tool family in the OS

## How observations are recorded

The OS separates recorded facts from inferred or missing information:

- **Host-specific identity**: Claude file observations and Codex's exact native session metadata remain distinct. Codex's nickname and parent chain determine member identity; role text and ID appearance do not.
- **Freshness and ownership**: the implementation combines persisted project/session bindings with recent activity, keeping current work separate from historical rows. The Activity page's project filter follows recorded ownership.
- **Reliable tool records**: stable Codex call IDs pair starts and completions across retries and API restarts. Later hooks can retry completion metadata within bounded limits; absent trustworthy start/end evidence, duration stays unknown.
- **Workflow telemetry**: the Claude Workflow view reconciles on-disk journals with persisted observations and exact project-path attribution.

## Claude Code startup model

Inspect models observed in Claude Code transcripts and choose Claude Code's startup default. This setting does not control Codex's model selection.

- **Transcript-based discovery**: local CC records supply observed model names, including third-party gateway names, with a 60s cache. This is observation history, not a live account-availability test.
- **One-click global default startup model**: written to Claude Code's `settings.json` (in the config folder, see [where data and configuration live](installation.md#where-data-and-configuration-live)) under triple write protection: touches only the `model` key, keeps a `.bak-aiteam` backup, writes atomically, refuses corrupted files
- **Zero coercion**: soft reminders only, never a block - and CC Workflow runs are fully exempt

Surfaces: REST `/api/models/{available,default}` · MCP `model_config_get` / `model_config_set` · the Model Governance card in Dashboard Settings.

## Safety and the local API

OS checks complement each host's native approvals and isolation controls. Install and review the applicable host hooks rather than assuming one host's rules protect the other:

- **Guardrails L1**: 7 dangerous pattern detections + PII warnings + `InputGuardrailMiddleware`
- **Local API boundary**: the REST API has no accounts, so it listens on `127.0.0.1` only, `aiteam up` included. It answers only Host names of this machine (`localhost` and loopback addresses), which stops DNS rebinding. Requests a browser marks `Sec-Fetch-Site: cross-site` are refused whatever the method, so a page on another site cannot trigger reads that write either; for browsers without that header, a write or WebSocket handshake whose `Origin` is neither the Dashboard the API serves nor a loopback dev server is refused. Hooks, MCP and scripts send neither header and are not affected. To serve other machines, run `aiteam up --host 0.0.0.0`; any other address is refused, `::` included (it binds IPv6 only), since local hooks and MCP reach the API at `127.0.0.1`. It warns that anyone who reaches the machine can read and write; name each extra Host with `--allow-host <name>` or `AITEAM_ALLOWED_HOSTS`
- **Refused commands**: in Claude Code, and in Codex 0.166.0 or later, OS refuses to delete a worktree or branch with unsaved work, to `git add` a secret file, and to commit onto a branch another session holds. It also refuses what it cannot judge beforehand: a commit after a `git checkout` or `git switch` on the same line, or a worktree deletion, branch deletion or commit whose target is known only at runtime. The two hosts see each other's branches. While the local service is down nothing is refused
- **Claude Code dispatch reminders**: CC-specific hooks check the task wall when an Agent is dispatched with a name or team, and on the first Workflow call in a session remind you to put the overall task on the wall and write the run's output back to OS; they do not check dispatch fields such as the model
- **Root and home directory deletion**: left to Claude Code's native dangerous-removal protection
- **4-layer defense rule system**: 37 rules covering workflow, delegation, session, and safety layers
- **Concurrent-edit warnings**: hooks flag a file two agents touched in quick succession, read straight from recent edit events
- **Agent Watchdog**: on-demand `POST /api/teams/{id}/watchdog/check` plus the background patrol - flags BUSY-timeout agents, long-pending tasks and unblockable dependencies
- **Self-patrol**: watchdog lease patrol + reaper reconciliation backstop + identity verification before any kill - the OS keeps eyes on itself, not just on your agents
- **Completion verification**: `verify_completion` checks task status and memo existence; artifact review and relevant tests still establish whether the requested result is correct
- **Ecosystem integration recipes**: 4 preset recipes (GitHub / Slack / Linear / Full-stack team) under `find_skill(level=2, category="integration")`
- **`find_skill` 3-layer progressive discovery**: quick recommend → category browse → full detail, reducing tool-call overhead

## What runs locally

The OS does not require its own hosted model service:

- MCP tools, hooks, storage and the Dashboard run locally.
- Graph extraction, BM25 search and reconciliation candidate generation do not call a model.
- Agent reasoning, retrieved context and AI-assisted research use the configured host's normal subscription or API budget; external integrations may have their own costs.
- Full Codex token and cost attribution is not yet available. Unknown usage is not a measured zero.

## Integration recipes

AI Team OS can coordinate records and handoffs around other MCP servers instead of reimplementing their capabilities. Recipes describe integrations that you configure and authorize in the host where the work runs:

| Recipe | Integrates With | What You Get |
|--------|----------------|--------------|
| **GitHub** | `@modelcontextprotocol/github` | Auto PR creation, issue tracking, code review coordination |
| **Slack** | `@anthropics/slack-mcp` | Team notifications, decision escalation, status broadcasts |
| **Linear** | `linear-mcp-server` | Task sync, sprint tracking, bug triage automation |
| **Full-Stack Team** | GitHub + Slack + Linear | Complete development workflow with cross-tool orchestration |

Use `find_skill(level=2, category="integration")` to discover recipes, or see the full guide: [docs/ecosystem-recipes.md](ecosystem-recipes.md)

## One OS, separate hosts

- **Shared project services**: the same MCP tools, API, database and Dashboard hold tasks, memory, reports, messages and observations.
- **Independent adapters**: Claude Code and Codex keep their own scripts, registration, trust and native dispatch controls.
- **Evidence before inference**: bind observed identities and tool calls using native metadata; preserve unknowns instead of guessing from names or timestamps.
- **Project-scoped views**: task, event and Analytics queries use recorded project ownership; multiple teams can contribute without overwriting one another's totals.
- **Host-specific context delivery**: Claude Code's bootstrap and template hooks are its own integration. Codex can retrieve shared context without inheriting Claude configuration.

## Compared with doing without it

The useful comparison is not a feature list but what it costs to keep work going across sessions without a shared record. These are the alternatives people actually use with Claude Code and Codex:

| Alternative | What it costs you | What it still leaves out |
|-------------|-------------------|--------------------------|
| **Re-explain the context in each new session** | Your time at the start of every session, plus whatever you forget to mention | Who owns which task, what already ran, what was decided and why |
| **Hand-kept notes** (`CLAUDE.md`, `AGENTS.md`, a handoff file) | Someone has to write and update them, and parallel sessions edit the same file | Task status and ownership, progress per task, a record of what actually ran |
| **An issue tracker** (GitHub Issues, Linear) | Copying between the tracker and the session, or wiring up an integration for each host | Session activity, sub-agent and workflow runs, usage, messages between sessions |
| **A separate agent framework** (CrewAI, AutoGen, LangGraph) | Moving the work out of Claude Code and Codex into a program of your own, run on your own API keys | The hosts' own agents, permissions, plans and tools |
| **A hosted AI engineer** | A separate subscription, with the work running on someone else's machines | Your local hosts and your own review loop |

What AI Team OS costs: a local install (Python 3.11 or later, SQLite), a local API process, some context for its MCP tool definitions (trim it with toolsets or the read-only profile), and keeping the hooks and the Codex adapter updated. Your hosts' usage costs still apply. The OS does not run agents itself, so how much a later session can pick up depends on what earlier sessions recorded.

## Why are a model, duration or usage value unknown?

The OS only displays evidence it can attribute. Missing native metadata stays unknown, tool duration needs trustworthy timing, and full Codex token/cost attribution is unfinished. Historical calls without reliable IDs are not marked complete by guesswork.
