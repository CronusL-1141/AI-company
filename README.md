[English](README.md) | [中文](README.zh-CN.md)

# AI Team OS

<!-- Logo placeholder -->
<!-- ![AI Team OS Logo](docs/assets/logo.png) -->

### A session can end without the work starting over.

AI Team OS keeps one record for your **Claude Code and Codex** sessions: tasks and who owns them, progress memos, decisions, reports and messages between sessions. The record lives on your machine, outside any one chat, so when a session ends, the next one, in either host, can read what was recorded instead of rebuilding the context from scratch. Sessions can also reach each other: mention a session by name on a channel, and where wake on mention is available, it is woken to read the message. A local Dashboard shows each project's tasks and the sessions at work.

![Overview: projects with sessions at work on the left; the picked project's tasks, sessions, items on hold and recent activity on the right](docs/screenshots/dashboard-home-en.png)

Each host keeps its own agent tools, permissions and settings. The OS records and shows the work; it does not run the agents.

> 🤝 **Codex is supported.** Use Codex or Claude Code on its own, or connect both to the same OS task wall, project memory, reports, channels and Dashboard. Codex uses its own MCP and hook configuration; native agent tools, host settings and hook trust remain separate. See the installation and capability sections below for the per-host setup and boundaries.

<!-- Keep the Codex compatibility note above across releases. For each release, replace the current-release announcement with that version's verified summary. Keep historical details in CHANGELOG.md. -->

> ⚡ **v1.19.0 - A new Dashboard, usage at API prices, and sessions that wake on mention.** The Dashboard has a project rail and an Overview of each project's tasks and sessions, and follows the system's dark mode. A new Usage overview shows Claude Code and Codex usage over time at public API prices; the API now updates those prices from LiteLLM's public price table, and the changelog says how to keep it offline. Mentioning a session on a channel now wakes it, each session has a name of its own, and a visible session can be opened with a first message. One API process serves each database, and the local API refuses cross-site browser requests. After updating, restart the API and every open session; no Codex hook needs approving again. In a source install, also run `python3 scripts/codex_adapter.py update` in the install checkout if you use Codex, and on a sync center kept alive by launchd `python3 scripts/install_center_launchd.py --apply`; nodes that used scheduled wakes have steps to take before updating. See the changelog.
>
> Full version history: [CHANGELOG.md](CHANGELOG.md)

[![Python](https://img.shields.io/badge/Python-3.11%2B-blue?logo=python)](https://python.org)
[![License](https://img.shields.io/badge/License-MIT-green)](LICENSE)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688?logo=fastapi)](https://fastapi.tiangolo.com)
[![React](https://img.shields.io/badge/React-19-61DAFB?logo=react)](https://react.dev)
[![MCP](https://img.shields.io/badge/MCP-Protocol-orange)](https://modelcontextprotocol.io)
[![Stars](https://img.shields.io/github/stars/CronusL-1141/AI-company?style=flat)](https://github.com/CronusL-1141/AI-company)

---

## What Carries Across Sessions

Parallel agents are useful only when you can tell who owns the work, what actually happened and where to resume. AI Team OS keeps those answers outside any single chat:

- **Tasks and handoffs**: ownership, progress memos, blockers and completion records stay on the project task wall.
- **Project memory and reports**: retrieve earlier decisions and evidence instead of rebuilding context from scratch.
- **Team communication** lets sessions across hosts mention one another by current name, read their project inbox and acknowledge messages.
- **Operational visibility**: inspect Leaders, members, tool activity and project-level totals in one Dashboard.

The OS records and exposes the work. Your chosen host runs the agents, and you decide what they are authorized to do.

---

## How It Works

**You set the scope. Each root session has its own Leader.** A Claude Leader and a Codex Leader can contribute to the same project without pretending to be the same process or sharing host configuration.

1. Resolve the project and read its task wall, relevant memos and memory.
2. Let the session's Leader coordinate authorized work using its host's native agent tools. Members belong to their parent team; Codex's native nicknames stay distinct from roles and task names.
3. Record progress, decisions and reports through the shared MCP tools. Other sessions can pick them up through the same project records and channels.
4. Inspect the Dashboard to compare recorded work with current activity. The observation updates label the host, show only fresh working evidence in current views and fold waiting or historical records away without deleting them.

Claude Code's installed hooks can supply startup briefings and direction-layer context automatically. Codex can read the same records through MCP, with its own adapter handling supported observations. The OS does not replace either host's scheduler, permissions or agent lifecycle.

---

## Core Capabilities

### 1. Cross-Session Coordination

Shared project records and channels connect sessions while execution stays native to each host:

- **One Leader per root session**: the implementation combines registered sessions with Claude file observations and labels `Claude Leader` and `Codex Leader` explicitly. Native Codex children join the parent team instead of becoming extra Leaders.
- **Current work and history**: fresh `busy` evidence drives the current roster; waiting, closed and stale records remain available as history. Unknown source or model information stays unknown.
- **Project and worktree visibility**: inspect current tasks, observed context and uncommitted work before handing off or continuing a session.
- **Cross-host messages**: use `channel_send` and `channel_read` to exchange messages across hosts.
- **Launch a session on demand**. In a registered project, run `aiteam launch codex --prompt "Summarize this project"` or open a new session from a project or task in the Dashboard. On macOS the OS tries Orca, then Terminal. On Linux it returns a command to run yourself. Settings shows the first message, its source and whether the session has checked in.
- **Claude Code extensions**: installed CC hooks re-inject the session brief after compaction and support session-registry observations and background-job visibility. These injection paths are not Codex features.

### 2. Memory System v2 - Shared Direction and Task History

Keep team preferences and task evidence available across sessions, without relying on a single chat's remaining context.

- **Direction layer** (user preferences / corrections / design intent, 4 kinds): stored with per-bucket character quotas (global 1200 + 1500 per project + user 300 = 3000 chars, <=400 chars per entry), replacement via `supersedes` and auditable invalidation rather than deletion. Writes are scanned for invisible characters, instruction-override patterns and credential shapes. Claude Code's SessionStart and SubagentStart hooks inject this context; Codex retrieves the shared records through its configured tools.
- **Episodic layer** (`task_memos` ledger): task-level execution memos promoted to a dedicated table (row IDs / invalidation axis / quality score / scope_path), recalled on demand via pure-Python **BM25 Chinese retrieval**; 123 legacy memos backfilled with zero loss.
- **On-demand reconcile** (`memory_reconcile`): zero-LLM BM25 candidate clustering, then merge / invalidate / score / distill on agent confirmation - "the agent computes, the tool persists", with no background resident process introduced.

Surfaces: MCP `memory_add` / `memory_list` / `memory_invalidate` / `memory_search` / `memory_reconcile_candidates` / `memory_reconcile_apply`.

### 3. Progressive Tool-Loading Governance (new in v1.9.0)

Choose the MCP surface for each client instead of loading every capability into every session.

- **alwaysLoad dynamic rotation**: at session start a single SQL recomputes the hot-tool whitelist by **7-day real call frequency** (>=2-day span gate against bursty spikes + 20% hysteresis, hard cap <=5), and CC skips ToolSearch for them. Not additive, not hand-tuned; any stats failure silently degrades to all-defer, and every whitelist is logged for audit.
- **`AITEAM_TOOLSETS` group switch**: 19 capability-domain toolsets; a startup env var decides which modules register. `default` core profile = task/team/memory/infra/reports/notices (30 tools, hard cap <=50), with incremental `default,ecosystem` - fits non-CC clients that cap tool counts.
- **`AITEAM_READONLY` read-only profile**: an orthogonal overlay that strips every write tool by explicit list and keeps only read tools - ideal for audit / observer sessions. A write tool is one that creates, changes or deletes records, holds a lease or changes configuration; housekeeping built into list reads (such as notice refresh or moving old briefings to expired) still happens.
- **7 of the 8 agent templates declare least privilege**: builder, reviewer, researcher and architect deny the OS tools that delete a project, restart the API or set an agent's status (status follows the hook lifecycle), and researcher also loses Edit / Write / NotebookEdit; the meeting facilitator and both debate roles deny the first two. Claude Code 2.1.281 enforces them for both project- and user-level definitions (verified 2026-09-25); older versions may treat them as declarations only. Codex uses its own native permission controls rather than interpreting CC template fields.

### 4. Claude Code Workflow / ultracode Observability (v1.7.0)

The OS does not intercept CC's built-in **ultracode/Workflow** - it becomes its persistent governance layer. Every Workflow run is automatically tracked into the OS, with no manual team setup:

- **Auto-tracking**: a hook turns each Workflow run into an OS "team" (`workflow-<wf_id>`) the moment it starts
- **Dashboard `/workflows`**: a live feed of run cards, a phase swimlane timeline, and per-agent telemetry - tokens / duration / status / tool-call counts, advancing live via incremental journal tailing while a run executes
- **Calibrated stall detection**: the stall threshold was calibrated on 3,378 real agent intervals (p99 = 77.6s, longest healthy silence 173.8s) and set at 5.2× the worst healthy case - it flags late rather than crying wolf
- **Project-detail integration**: workflow team rows carry an inline run summary (status / agent count / duration / finish time) plus a "view swimlane" deep link; members display semantic phase labels (e.g. `audit:sourceA`) instead of ids
- **Claude Leader file observations**: the backend can supplement registered Leaders with session, model and liveness observations from Claude's local records. Codex identity follows its separate native metadata path.
- **MCP tools**: `workflow_list` (browse runs), `workflow_get` (full archive + per-agent rows), `workflow_reconcile` (repair from on-disk snapshots after the OS was offline)
- **Self-healing ingestion**: hook receipt anchors + on-disk snapshot reconciliation + a reaper backstop close offline gaps automatically - finished runs on disk are ingested idempotently; cross-project attribution matches the on-disk path slug against registered projects

### 5. Ecosystem Research Platform - 42 tools

A project-isolated **knowledge base** that accumulates research findings over time. Each repo progresses through 4 stages (a progressive funnel, since v1.5.0), with token-efficient triggers and append-only history:

- **Stage 0 - Auto shallow-summary on archive**: newly-archived repos automatically get a 200-400 char `researcher` summary (core function / positioning / advantages). 8-class failure handling with **self-learning hooks** (3+ same-class fails surface through `self_learning_pending`; the queue exposes recorder/searcher injection points you can wire to your own lesson store)
- **Stage 1 - On-demand architecture analysis**: user picks research direction ("memory_system") → batch-dispatch `researcher` agents to read architecture key files
- **Stage 2 - Multi-perspective debate**: triggers existing `debate_start` (NOT a built-in debate engine - **reuses meeting system**)
- **Stage 3 - Reference / Integrate marking**: `mark_as_reference` adds tag for future quick recall; `start_integration` triggers existing `task_create` for actual implementation
- **Active vs Full dual-view**: data is **append-only forever**. Stars-falling repos kept (just `is_active=False`); stars climbing back auto-promotes + re-queues Stage 0
- **Dashboard `/ecosystem`**: list with stage badges + research timeline + project filter dropdown + candidate-filter page (`/ecosystem/research`) + per-project settings tab - the single largest tool family in the OS

### 6. Knowledge Layer - Reference Graph + Unified Search (v1.8.0)

Everything the OS records - task memos, reports, tasks - becomes recallable knowledge:

- **Reference graph (P1a)**: a zero-LLM regex extractor mines OS-native ID references (wf_id / commit hash / task uuid / `[[memory]]`) out of memos and reports into an append-only `knowledge_links` table - the graph is a derived view, rebuildable from source text at any time
- **Unified search (P1b)**: `/api/search` fuses three arms via RRF - BM25 full-text (Chinese bigram native), knowledge-graph fanout (an ID query pulls in everything linked to it), and exact ID-prefix / title match
- **Global search box** in the Dashboard header, plus MCP tools `unified_search` / `link_query` / `link_trace` - recall past work by natural language ("how was the attribution fix done"), a `wf_` id, or a commit hash

> **Why zero-LLM retrieval?** ID extraction and search run locally without a model call, and the graph can be rebuilt from source text. Reading retrieved results into an agent's context still consumes that host's normal context budget.

### 7. Task Wall, Reports and Dashboard

Governance ledger and panoramic visualization - everything leaves a trace:

- **Task wall**: a live board of pending / in-progress / done, event-driven + intelligent Agent matching + deadlock detection
- **8 structured meeting templates** (keyword auto-select, built on Six Thinking Hats / DACI / Design Sprint) - every meeting must produce an actionable conclusion; "we discussed but didn't decide" is not an outcome
- **Shared React 19 Dashboard**: project task walls, reports, agent activity and the Activity page (the last day's charts above the event stream) sit alongside the Claude-specific Workflow and model-governance views.

### 8. Work That Can Be Resumed

The task wall gives a running Leader a durable plan:

- Find the next authorized item and record ownership before dispatching native agents.
- Keep blockers and approval requests visible through task memos and briefings.
- Hand off progress and evidence so another session can continue without guessing.
- Turn research findings and review decisions into explicit follow-up tasks.

Continued execution depends on the host session and the automation you enable. Persistent records do not imply an always-running model.

### 9. Evidence-Based Observations

The OS separates recorded facts from inferred or missing information:

- **Host-specific identity**: Claude file observations and Codex's exact native session metadata remain distinct. Codex's nickname and parent chain determine member identity; role text and ID appearance do not.
- **Freshness and ownership**: the implementation combines persisted project/session bindings with recent activity, keeping current work separate from historical rows. The Activity page's project filter follows recorded ownership.
- **Reliable tool records**: stable Codex call IDs pair starts and completions across retries and API restarts. Later hooks can retry completion metadata within bounded limits; absent trustworthy start/end evidence, duration stays unknown.
- **Workflow telemetry**: the Claude Workflow view reconciles on-disk journals with persisted observations and exact project-path attribution.

### 10. Claude Code Model Governance (v1.8.1)

Inspect models observed in Claude Code transcripts and choose Claude Code's startup default. This setting does not control Codex's model selection.

- **Transcript-based discovery**: local CC records supply observed model names, including third-party gateway names, with a 60s cache. This is observation history, not a live account-availability test.
- **One-click global default startup model**: written to Claude Code's `settings.json` (in the config folder, see "Where Data and Configuration Live") under triple write protection: touches only the `model` key, keeps a `.bak-aiteam` backup, writes atomically, refuses corrupted files
- **Zero coercion**: soft reminders only, never a block - and CC Workflow runs are fully exempt

Surfaces: REST `/api/models/{available,default}` · MCP `model_config_get` / `model_config_set` · the Model Governance card in Dashboard Settings.

### 11. Team Collaboration

Coordinate native agents and peer Leaders without flattening their identities:

- **8 agent templates** organized by the kind of work: builder, reviewer, researcher and architect, plus the meeting facilitator, two debate roles and a general team member. A project fills the templates' slots with its own rules and `aiteam agents compose` writes its project-level versions. Claude Code installs them as native templates; the Codex adapter installs builder, reviewer, researcher and architect as Codex roles.
- **Department grouping** - Engineering / QA / Research with cross-team coordination
- **Channel communication**: `team:` / `project:` / `global` channels with `@mention` support
- **Cross-host messaging** gives each session one current name and one project inbox. Claude Code and Codex CLI/Desktop have shown unread hints at prompt time. Codex feeds the hint into structured `additionalContext`.
- **Debate mode**: 4-round structured debate (Advocate→Critic→Response→Judge) via `debate_start` / `debate_code_review`

### 12. Full Transparency

Trace the observations and records behind the Dashboard:

- **Decision Cockpit**: event stream + decision timeline + intent inspection - every decision has a traceable record
- **Activity Tracking**: observed agent status, current work and retained history, with explicit unknown values when evidence is missing
- **What-If Analyzer**: compare multiple approaches before committing, with path simulation and recommendations

Dashboard team reads use `GET /api/teams/dashboard/summary` for counts and cards and `GET /api/teams/dashboard/live-agents` for members of active teams. Both accept `origin` to select a node, with `origin=` selecting teams whose node was not recorded. Agent Live also accepts `project_id`.

### 13. Safety & Behavioral Enforcement

OS checks complement each host's native approvals and isolation controls. Install and review the applicable host hooks rather than assuming one host's rules protect the other:

- **Guardrails L1**: 7 dangerous pattern detections + PII warnings + `InputGuardrailMiddleware`
- **Local API boundary**: the REST API has no accounts, so it listens on `127.0.0.1` only, `aiteam up` included. It answers only Host names of this machine (`localhost` and loopback addresses), which stops DNS rebinding. Requests a browser marks `Sec-Fetch-Site: cross-site` are refused whatever the method, so a page on another site cannot trigger reads that write either; for browsers without that header, a write or WebSocket handshake whose `Origin` is neither the Dashboard the API serves nor a loopback dev server is refused. Hooks, MCP and scripts send neither header and are not affected. To serve other machines, run `aiteam up --host 0.0.0.0`; any other address is refused, `::` included (it binds IPv6 only), since local hooks and MCP reach the API at `127.0.0.1`. It warns that anyone who reaches the machine can read and write; name each extra Host with `--allow-host <name>` or `AITEAM_ALLOWED_HOSTS`
- **Claude Code dispatch reminders**: CC-specific hooks check the task wall when an Agent is dispatched with a name or team, and on the first Workflow call in a session remind you to put the overall task on the wall and write the run's output back to OS; they do not check dispatch fields such as the model
- **Root and home directory deletion**: left to Claude Code's native dangerous-removal protection
- **4-layer defense rule system**: 37 rules covering workflow, delegation, session, and safety layers
- **Concurrent-edit warnings**: hooks flag a file two agents touched in quick succession, read straight from recent edit events (the cooperative file-lock tools were retired in v1.10.3 - the lock file was empty in every real run)
- **Agent Watchdog**: on-demand `POST /api/teams/{id}/watchdog/check` plus the background patrol - flags BUSY-timeout agents, long-pending tasks and unblockable dependencies
- **Self-patrol**: watchdog lease patrol + reaper reconciliation backstop + identity verification before any kill - the OS keeps eyes on itself, not just on your agents
- **Completion verification**: `verify_completion` checks task status and memo existence; artifact review and relevant tests still establish whether the requested result is correct
- **Ecosystem integration recipes**: 4 preset recipes (GitHub / Slack / Linear / Full-stack team) under `find_skill(level=2, category="integration")`
- **`find_skill` 3-layer progressive discovery**: quick recommend → category browse → full detail, reducing tool-call overhead

### 14. Local-First Infrastructure

The OS does not require its own hosted model service:

- MCP tools, hooks, storage and the Dashboard run locally.
- Graph extraction, BM25 search and reconciliation candidate generation do not call a model.
- Agent reasoning, retrieved context and AI-assisted research use the configured host's normal subscription or API budget; external integrations may have their own costs.
- Full Codex token and cost attribution is not yet available. Unknown usage is not a measured zero.

### More Capabilities (legacy & secondary - still running, queryable on demand)

- **Failure analysis (frozen)**: `failure_analysis`, `diagnose_task_failure` and `prompt_effectiveness` stay callable but are frozen and no longer developed.
- **AWARE loop memory · `find_skill` 3-layer discovery (skills + integration recipes) · Prompt Registry**: see the full tool table below. The scheduler (including its last `wake_agent` schedule kind), the loop state machine and `fleet_dispatch` were retired in favour of CC-native `Cron*` and on-demand tools (CC-is-not-always-on principle).

---

## Shared HTTP MCP

The [shared HTTP MCP connection](src/aiteam/data/USAGE.http-mcp.md) reuses the OS API and supplies each connection’s working directory through a short-lived helper. The complete Codex installer configures on-demand API startup; a manually configured read-only helper still requires an already running compatible API. Reload the host connection after configuration changes. Project isolation is preserved, while automatic Codex session identity remains unknown. Claude’s stdio configuration is unchanged.

## Plan Capacity and API-Equivalent Pricing

The window's **Reset calculation start** button explicitly replaces its statistics anchor with the latest saved observation. It preserves usage history and monitor settings, does not trigger a capture, and survives API restarts. The next allowance window starts from its own beginning.

An independent, versioned OpenAI price catalog supports per-request estimates through `aiteam pricing` and `/api/pricing`. It includes verified public rates, exact aliases, cache read/write prices and context/service-tier rules. Supplement a catalog and recompute the same inputs without retaining missing prices as zero. Results include price provenance, a content hash and request coverage; they are **not subscription charges**. See the [pricing guide](src/aiteam/data/USAGE.pricing.md) and [price sources](src/aiteam/data/README.pricing.md).

When you open Usage overview or check a plan estimate, the API checks for new Codex and Claude prices in the background. Both use one download from LiteLLM on the first read and after 24 hours, so prices are checked at most once a day. Missing prices, or a check that failed, can prompt a retry after six hours. When the prices have not changed, a check only moves their date and the price list keeps its version. Downloaded prices have not been manually verified. To prevent downloads for both providers, set `AITEAM_PRICING_CATALOG` to a valid local OpenAI price file.

The independent `/usage/accounts` Dashboard page shows the native **percentage used** and **estimated plan capacity in USD**, labeled **Local-sample estimate**. Identified responses use their actual model, input, cache read/write and output usage at the current catalog’s Standard API rates; when native `service_tier` is recorded, logged Fast/priority tiers use the catalog Fast rate (2× Standard). Each request is priced once, at the price list in use when it was made, and its amount then stays: a later price change applies to new requests only. Long-context bands use each request's full input, including cache, never the session total. The dollars and the percentage always cover the same interval, normally the whole allowance window. Accounts whose Codex homes link to one shared set of session logs are told apart by the allowance window each response states. This is an API-equivalent local workload sample, not a subscription charge, cash balance, complete cross-device ledger or official fixed capacity. No request-log import or billing access is required. Existing Token attribution and Claude configuration remain unchanged. See the [account guide](src/aiteam/data/USAGE.account-usage.md).

Allowance readings start by default after the local Codex account is verified. Users can choose a 30-second to 30-minute interval or explicitly pause them; saved choices survive API restarts. The estimate divides the API-equivalent dollars used since the allowance window began by the percentage points used since then, and multiplies by 100. An amount appears only when the session logs of that interval have been read completely: until then the card says the data is incomplete and how much is left. Requests that match no known account, or more than one, are counted beside the amount instead of being assigned, and models without a price are named. Spark usage remains separate. This is not an AI-session heartbeat and never launches a model turn.

Usage recording is independent of these readings. An API-lifetime recorder incrementally saves available native usage events, including missing-model and unknown-provider observations, with persistent file cursors; sessions in use are read before older history. Pausing the readings or closing the page does not stop recording. Complete lines and cursors are committed together; partial tails and late records can be read later. Existing logs can be backfilled after restart, but deleted, never-recorded history and unobserved quota readings cannot be reconstructed. The recorder stores usage fields, not conversation text or credentials; retaining an event does not automatically attribute it to the current account. See the [account usage guide](src/aiteam/data/USAGE.account-usage.md).

## Claude Code usage estimates

Usage overview calculates the API equivalent of each Claude Code request from the model, actual speed, full input length and cache write durations. Requests through gateways use the same [public rates](src/aiteam/data/README.claude-pricing.md). Usage remains visible when a request ID or pricing detail is missing. The same goes for a newly released model until the public rates include it, when the missing amounts are filled in automatically. A rate change leaves settled amounts for unchanged usage intact.

Run `aiteam usage backfill` to preview how many requests can be priced and how many will still lack an amount. Review the preview before running `aiteam usage backfill --apply`. If a profile has moved, the command searches known Claude configuration folders on this machine for the original filename. A recovered file can supply a missing amount only when all four token counters and the request count match the recorded interval. Existing usage and registered paths stay intact.

## Combine usage from several computers

In **Usage overview** (`/usage/overview`), export the full history measured on each computer. Open the same page on the receiving computer and import the downloaded `.jsonl.gz` file. The **From other computers** list lets you rename the source, link unmatched projects to local projects, or remove an import. After an interruption, import the same file again.

The commands work without a running service after the new version has initialized the database once.

```sh
aiteam usage export --output desk.jsonl.gz
aiteam usage import desk.jsonl.gz --name Desk
aiteam usage imports
aiteam usage imports --remove Desk
```

The file includes computer and project names, host session IDs, model names, 15-minute usage and the original API-equivalent amounts. Keep it private. The export replaces local model paths with neutral labels. It reports how many requests were left out because their session IDs or source computers could not be verified. This can happen after leaving sync. Imported and synchronized usage stays out of the export. A session in a given quarter-hour counts only once. Local measurements and synchronized usage take precedence. Imports do not change plan capacity estimates.

**Before downgrading**, keep the files and remove imported computers. Import them again after upgrading. Older writers cannot distinguish imported rows from local measurements.

## Used to Build This Project

AI Team OS manages its own development - and since v1.7.0, it can prove it with its own telemetry:

Claude Code and Codex sessions use the same task records and channels to exchange implementation and review evidence. Their native execution histories stay distinct; the OS provides the common project record.

- Every feature line from v1.7.0 to v1.9.0 - the observability layer, the knowledge layer, model governance, Memory System v2, tool-loading governance - shipped through CC Workflow runs that the OS tracked itself. Open `/workflows` and replay how the system built its own features, swimlane by swimlane.
- Competitive research across CrewAI, AutoGen, LangGraph, and Devin feeds the roadmap through multi-agent brainstorming meetings - the minutes live in the OS's own report store.
- It learns from its own incidents, too: every machine-checked invariant in `scripts/check_invariants.sh` was distilled from a real accident in this repo's history.

The same task wall, reports and observations used in development are available for your projects.

---

## How It Compares

The useful comparison is not a feature list but what it costs to keep work going across sessions without a shared record. These are the alternatives people actually use with Claude Code and Codex:

| Alternative | What it costs you | What it still leaves out |
|-------------|-------------------|--------------------------|
| **Re-explain the context in each new session** | Your time at the start of every session, plus whatever you forget to mention | Who owns which task, what already ran, what was decided and why |
| **Hand-kept notes** (`CLAUDE.md`, `AGENTS.md`, a handoff file) | Someone has to write and update them, and parallel sessions edit the same file | Task status and ownership, progress per task, a record of what actually ran |
| **An issue tracker** (GitHub Issues, Linear) | Copying between the tracker and the session, or wiring up an integration for each host | Session activity, sub-agent and workflow runs, usage, messages between sessions |
| **A separate agent framework** (CrewAI, AutoGen, LangGraph) | Moving the work out of Claude Code and Codex into a program of your own, run on your own API keys | The hosts' own agents, permissions, plans and tools |
| **A hosted AI engineer** | A separate subscription, with the work running on someone else's machines | Your local hosts and your own review loop |

What AI Team OS costs: a local install (Python 3.11 or later, SQLite), a local API process, some context for its MCP tool definitions (trim it with toolsets or the read-only profile), and keeping the hooks and the Codex adapter updated. Your hosts' usage costs still apply. The OS does not run agents itself, so how much a later session can pick up depends on what earlier sessions recorded.

---

## Architecture

At a glance: **127** MCP tools · **292** REST endpoints · **24** dashboard pages · **8** agent templates · **42** ecosystem research tools · **48** machine-checked invariants.

```text
Claude Code native agents -> CC MCP / hook adapter    \
                                                      > Shared OS API -> SQLite
Codex native agents       -> Codex MCP / hook adapter /       |
                                                             +-> Dashboard
```

The database holds project-scoped tasks, memory, reports, channels and observations. Each host owns its scripts, registration, trust and native agent controls; sharing the OS backend does not merge those settings.

### Five-Layer Technical Architecture

```
Layer 5: Web Dashboard    - React 19 + TypeScript + Shadcn UI (24 pages)
Layer 4: CLI + REST API   - Typer + FastAPI
Layer 3: Team Orchestrator - LangGraph StateGraph (optional extra - CLI graph execution only)
Layer 2: Memory Manager   - SQLite-backed store + pure-Python BM25 retrieval
Layer 1: Storage          - SQLite (WAL journaling) · PostgreSQL support on the roadmap
```

### Host Adapters

Claude Code's plugin and Codex's adapter feed the same OS through separate installation and trust surfaces. The Codex adapter lives in `plugin/harness/codex/`; its observation entry and matching helper modules must be installed together. The following event map describes the Claude Code adapter only.

### Hook System (10 scripts across 16 Lifecycle Events - Claude Code Adapter)

`POST` means no process: Claude Code sends the event to the local service itself (`/api/hooks/cc`) and shows what comes back. This needs Claude Code 2.1.63 or later; with an older one these events are not recorded, and the installer and the session start say so. Everything that must answer without the service still runs a script. If your Claude Code sandbox is on, add `"127.0.0.1"` to `sandbox.network.allowedDomains`.

```
SessionStart     → auto_install.py, session_bootstrap.py, send_event.py
                   - Auto-install deps + inject the session brief (protocol / task-wall counts / direction memories); a resume re-sends only what changed
                 → session_bootstrap.py resume-tick (resume/fork only)
                   - A stamp that differs on every start, so Claude Code keeps the notice line
SubagentStart    → inject_subagent_context.py, POST - Inject sub-Agent OS rules (2-Action etc.)
SubagentStop     → POST                          - Record sub-Agent lifecycle event
PreToolUse       → workflow_reminder.py (Agent/Bash/Edit/Write/Workflow), POST
                   - Workflow tracking reminders + event forwarding
PostToolUse      → POST                          - Record the call; link a saved deep-review report; mark a foreground sub-agent result with its context size and reuse advice; tell a sub-agent past the hand-off line to write a handoff memo
PostToolUseFailure → POST                        - Close the activity of a failed or interrupted tool call (status error)
TaskCompleted    → POST                          - Record a CC task completion (observation only)
TaskCreated      → POST                          - Record a CC task creation (observation only)
TeammateIdle     → POST                          - CC's own teammate-idle signal, recorded alongside the OS liveness track (observation only, changes no status)
UserPromptSubmit → context_tracker.py            - Track context usage
                 → channel_unread.py             - Unread channel badge
                 → agent_watermark.py user-prompt - Mark a delivered sub-agent report with its context size and reuse advice
SessionEnd       → POST                          - Record session end event
Stop             → POST                          - Record stop event
PermissionDenied → permission_denied_recovery.py - Permission-denied self-recovery
PreCompact       → pre_compact_save.py           - Note which context is being compacted (a triggered compaction can still be cancelled)
PostCompact      → POST                          - Confirm the compaction actually happened
                 → pre_compact_save.py PostCompact - Mark the brief as gone from the compacted context when the compact start did not run, so the next prompt brings it
WorktreeRemove   → POST                          - An isolated worktree is gone
```

---

## Choose an Installation Path

**Desktop candidate.** The app includes Python and the Dashboard and can share the local service with the browser, CLI and MCP. Check the release for all five verified installers before treating a build as a desktop release. See the [desktop installation guide](desktop/install.md).

For Claude Code's AI-assisted installation, tell Claude Code:
> "Read https://github.com/CronusL-1141/AI-company/blob/master/INSTALL.md and follow the instructions to install AI Team OS"

Claude Code can read the install guide and walk through its plugin setup. Codex users should follow the separate manual path below; the Claude installer is not a Codex installer.

---

> **For source, plugin and Codex adapter installations**, use your system Python.
> If installed in a venv, AI Team OS will only work in that specific project.
> Run `deactivate` first if a venv is currently active, then install.

---

## Quick Start

### Prerequisites

- Python >= 3.11; Python 3.12 is recommended for development and validation
- [uv](https://docs.astral.sh/uv/getting-started/installation/) (`pip install uv`)
- Claude Code or Codex with MCP support; hook setup is host-specific
- Node.js >= 20 (Dashboard frontend, optional)
- macOS, Linux or Windows. On Windows, CI checks the source install (Option B) on every release commit: a new install, an update from the previous release, a rollback, and every registered hook command run through Git Bash as Claude Code runs it. The Codex adapter (Option C) needs POSIX.

### Option A: Claude Code Plugin Install

> **Pick one of Option A or Option B, not both.** Each installs the same MCP server; running both loads it twice in every session. The source installer detects an enabled plugin and skips global MCP registration unless you pass `--force-mcp`.

```bash
# Install uv (Python package runner, required for MCP server)
pip install uv

# Add marketplace + install plugin
claude plugin marketplace add CronusL-1141/AI-company
claude plugin install ai-team-os

# Restart Claude Code after installation; the first launch configures dependencies

# Update to latest version anytime: refresh the marketplace first
# (plugin update alone reports the installed version as the latest)
claude plugin marketplace update ai-team-os
claude plugin update ai-team-os@ai-team-os
```

> **Note**: Claude Code's first launch configures dependencies; duration depends on the local environment. Verify the loaded MCP tools and installed hooks rather than relying on startup time.

### Option B: Claude Code Source Install

> **Pick one of Option A or Option B, not both.** If the plugin is already enabled, `install.py` prints a skip line for global MCP registration; use `--force-mcp` only when you intend to run two copies.

```bash
# Step 1: Clone the repository
git clone https://github.com/CronusL-1141/AI-company.git
cd AI-company

# Step 2: Run the Claude Code installer (MCP + CC hooks + CC templates + API)
python3 install.py

# Step 3: Restart Claude Code to load the hooks and MCP registration
# MCP connects to the shared API or starts it on demand.
# Verify: run /mcp in CC and check that ai-team-os tools are mounted
```

> **Dependencies**: `greenlet` (needed by SQLAlchemy async on Apple Silicon) is bundled by default. `LangGraph` is an optional extra - only the CLI graph-execution path needs it: `pip install 'ai-team-os[langgraph]'`.

### Option C: Codex Adapter Lifecycle

Codex uses the shared OS backend with its own adapter. The on-demand runtime is validated on macOS and requires POSIX: on Windows `install` stops with exit code 1 and writes nothing. Keep the source checkout and system Python available.

1. Clone this repository and install dependencies with your system interpreter: `python3 -m pip install -e .`. Follow the interpreter's package-management policy; do not run the Claude installer to configure Codex.
2. Choose the existing local API address, or an available local port for a new service. Install the MCP connection, header helper and complete Hook adapter together:

   ```bash
   python3 scripts/codex_adapter.py install --api-url http://127.0.0.1:8000
   python3 scripts/codex_adapter.py status
   ```

   Replace `8000` with your chosen port. The installer backs up changed files, preserves unrelated settings and hooks, and rolls back failed writes. It respects `CODEX_HOME`. A new Codex connection reuses the compatible API or starts it on demand. Closing the terminal leaves the API running. The adapter installs no login service or scheduled restart.
3. Reload Codex and review its first-time Hook trust prompts in the CLI/TUI or Desktop Hook settings. MCP connectivity and Hook approval are separate checks.
4. After updating the repository and dependencies, run `python3 scripts/codex_adapter.py update`, then `status`. Open a new Codex session to load the updated hooks and MCP configuration. The Codex connection helper leaves running services in place. If the shared API still needs to load updated code, follow [Shared API and updates](#shared-api-and-updates).
5. Verify a real MCP tool call and the installed Hook observation in the API and Dashboard. File copies and tool discovery alone do not prove the complete observation chain. Script-body changes normally preserve trust; changed registrations may require approval again.

Ordinary `install`, `update` and `upgrade` commands check the selected home, verified open Codex windows and installations registered to this checkout. Use `--dry-run` to preview the targets. Use `--codex-home` to select one independent directory. An update lists new homes that still need installation.

When several Codex homes share the local API, only the affected home gets a warning about an incompatible interface or a legacy launcher. If an older hook cannot report its home, use the installer or an explicit check to inspect the installation. Each account remembers which repair instructions it has shown.

Orca manages its own account files. Update the default Codex installation, then open a new Codex window for that account in Orca to refresh hook registrations. Reselect the account or restart Orca for MCP configuration changes. A mention with an unknown or conflicting home stays unread and the send receipt reports why it was skipped. Shared daemon threads without a confirmed window remain unconfirmed.

Run `channel_who` to see the project's observable Codex windows. `data.codex_windows.total` includes windows whose current thread is unknown. `unknown_threads` counts that subset. Each entry lists the session name, launch source and home when available. The [window guide](docs/codex-window-roster.md) covers optional tmux and VS Code support and their limits.

Pass the `wake_lookup` fields from a send receipt to `channel_who` for an update. `queued` means the submission was accepted. `turn_started` means the matching input entered a turn. After ten minutes without a matching receipt, it becomes `overdue`. By default the roster includes present sessions and, when available, your own pending count. Pass `include_wakes=true` for the project backlog, `include_history=true` for historical identities or `include_unknown_windows=true` to inspect unresolved windows. Check the window and hook status before sending again.

If you already use a stdio MCP connection and only want to update its Hook adapter, run `python3 scripts/codex_adapter.py update --hooks-only`. This preserves the MCP configuration byte for byte; switching transports requires a separate explicit migration.

Claude Code uses its own settings, startup briefings, templates and execution controls. Codex connects to HTTP MCP at the configured API address.

### Shared API and updates

Claude Code, Codex and the desktop app can share one API for the same SQLite database. The service records which installed code and Python interpreter provide it for each database. If a registered on-demand service stops, its next launch uses the same installation. Clients can connect when their API interfaces are compatible. A package version difference alone leaves the service in place. If the interfaces are incompatible, the error identifies which installation to update. An explicit `AITEAM_API_URL` selects an address for connections only.

- **Source install.** From the checkout you installed, run `python3 install.py --update` (or `python3 scripts/update.py`). At the end of the update, the updater can replace an older running API from the same installation when it was started on demand and no sessions are working. It verifies the new running version at the original address. Busy sessions keep using the current process, and the output tells you which version is still running when it can verify it. After work finishes, open a new Claude Code session to retry an eligible upgrade, or run `aiteam service restart`. The service check leaves stopped, paused, separately managed and other installations' services alone. A legacy data directory move has its own checks, described below.
- **Plugin install.** Refresh the marketplace and update the plugin as shown in Option A. The first Claude Code restart refreshes the Python package. Follow its prompt to restart again and load the updated hooks and MCP. The stdio MCP startup can apply an eligible same-installation service upgrade when idle.
- **Desktop install.** The app defaults to starting the API at login when it first becomes the startup source for the selected database, and keeps any saved preference. Installing or updating the app can leave another installation as the startup source. Use the explicit desktop switch to change it. See [desktop installation and updates](desktop/install.md#common-operations).
- **Older launchers.** If a notice identifies an installation from before the shared-service runtime, update it using the command shown or remove that installation if you no longer use it. An older copy under a separate Python interpreter can still launch a service using its old rules.
- **macOS sync center.** If the updater reports a loaded center LaunchAgent using the old command, run `python3 scripts/install_center_launchd.py --apply` on the center to migrate it explicitly. The regular update leaves the LaunchAgent configuration alone.

After a source update, restart Claude Code even when the API was already upgraded. A new session loads the installed hooks and MCP configuration. Use `aiteam service status` to check the address, running version, startup source and interface compatibility. If a local API stays unresponsive, run `aiteam service restart` from a terminal. Use `aiteam service start` to resume a paused on-demand service, or use the original manager for a stopped managed service.

### Verify Installation

Use `aiteam service status` to find the running API address. Open its Dashboard or request `/api/health` at that address and check for `"status": "ok"`.

To remove only this host integration, preview first and then apply:

```bash
python3 scripts/codex_adapter.py uninstall
python3 scripts/codex_adapter.py uninstall --apply
```

This removes owned Codex adapter files and registrations, and restores MCP fields still matching the installer’s values. User edits and unrelated integrations are preserved. The shared API, database, session history, credentials and Claude installation remain intact.

In either host, run `context_resolve` for the current project, read a task memo, and check the same project in the Dashboard. For observation changes, compare a real native tool call and its completion with the persisted activity record, then verify a native member's name, parent team and state. Check the running API, Dashboard assets and installed hook files separately.

### Where Data and Configuration Live

AI Team OS keeps three kinds of directory apart:

| What | Default | Override |
|---|---|---|
| OS data: database, API port file, logs, install records (shared by Claude Code and Codex) | `~/.aiteam` | `AITEAM_DATA_DIR` |
| Claude Code config folder: settings, hook copies, agents, skills, commands, transcripts | `~/.claude` | `CLAUDE_CONFIG_DIR` |
| Codex home: config, hooks, sessions | `~/.codex` | `CODEX_HOME` |

- The Claude Code installer installs into the config folder of the shell that runs it (`CLAUDE_CONFIG_DIR` when set). Pass `--config-dir PATH` to choose another; with several config folders, run it once per folder. On macOS and Linux the hook commands are written as `${CLAUDE_CONFIG_DIR:-$HOME/.claude}/hooks/ai-team-os/...`, so a folder that is moved and pointed at again keeps running its own copies.
- One API serves the sessions of every config folder and reads each session's transcripts and registrations in that session's own folder.
- The Codex adapter respects `CODEX_HOME`. The two hosts meet only in the data directory.
- At run time the OS only looks for the data directory; it never creates or moves it. When it cannot be found, the session start says where it looked instead of starting on an empty database.

**Existing users.** Earlier versions kept the data in `~/.claude/data/ai-team-os`, and it keeps working there. An update you start (`python3 install.py --update`, `python3 scripts/update.py` or `python3 scripts/codex_adapter.py update`) moves it to `~/.aiteam` only after its safety checks pass: the API is stopped, no other process may have the database open, the write-ahead log is checkpointed, the directory is moved (an atomic rename on the same disk, a checksummed copy across disks) with a link left at the old place, and the restarted API must report the same task count, or the move is rolled back. If any check fails, nothing is moved, the data stays where it was, and a notice says why. `--no-migrate-data` skips the move. A plugin install never moves data at session start; the notice offers to do it when you ask (tell Claude "migrate OS data", or run `python3 -m aiteam.data_dir_migration --apply`). `python3 scripts/migrate_data_dir.py` previews the same checks, `--apply` moves and `--rollback` moves back.

`aiteam paths` (same as `python3 -m aiteam.paths`) prints, as JSON, what this shell resolves:

```bash
aiteam paths            # data directory and its mode, Claude config folder, main-chain owner, install records, Codex home
aiteam paths --api      # also ask the running API which data directory it uses
aiteam paths --locate   # also look for databases left elsewhere, such as inside a moved config folder
```

### First Words to Your Session

After configuring the selected host, make the shared records part of the working protocol:

> "Resolve this project in AI Team OS, read its task wall and relevant memos, and record progress and decisions there. Use your own native agent tools for authorized work."

Claude Code's installed `/os-help` command can introduce its workflow. In Codex, use native tool discovery or your separately configured OS help skill; a Claude slash command is not automatically a Codex command.

### Tool Loading Configuration (optional)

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

### Remove a Host Integration

```bash
# Claude Code plugin:
claude plugin uninstall ai-team-os

# The plugin leaves its global hook chain in place. Preview those leftovers:
python3 "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/hooks/ai-team-os/uninstall_main_chain.py"
# Review the entries/files, then use the preview's token and your confirmation:
python3 "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/hooks/ai-team-os/uninstall_main_chain.py" --apply "<token>" --user-quote "<your confirmation>"
# A disabled plugin can be re-enabled instead. Source-owned chains are refused.

# Preview the Claude Code source uninstaller before deciding what to remove:
python scripts/uninstall.py --dry-run
python scripts/uninstall.py   # keeps the data directory (aiteam paths shows it); --purge-data deletes it after showing it and asking
```

For Codex, remove only its own MCP/hook registrations and independently copied adapter files. Before removing shared OS data or passing --purge-data to the source uninstaller, inspect the plan, back up the records and confirm no other host still uses the backend. Removing one host's integration is not permission to delete the shared database.

### Start the Dashboard (optional)

```bash
cd dashboard
npm install
npm run dev
# Visit http://localhost:5174
```

---

## Dashboard Screenshots

These screenshots show the Dashboard running on a seeded demo database (`scripts/demo_seed.py`): a fictional product team working with Claude Code and Codex sessions. Names, numbers and times are sample data, not measurements from a real project. The sidebar keeps Overview, Tasks, Projects, Reports and Usage in view and puts every other page under **More**. The captions explain what each view shows.

### Overview
The overview starts from what is busy. The rail on the left lists the projects with a session at work first, each with a task bar, and folds the quiet ones away. The pane on the right shows the picked project: tasks done in the last 7 days, running, on hold and to do; each session at work with its host, helpers and running time; what is on hold and what comes next; then recent activity, reports and workflow runs. The banner on top shows what currently waits on you.
![Overview](docs/screenshots/dashboard-home-en.png)

### Task Board
The task wall opens with the digest that `task_list_project` also leads with: tasks done in the last 7 days, running, on hold and to do; the open, stale, longest-on-hold, long-untouched and newly created counts; then recent activity, what is on hold or stale, and what comes next. Session briefs carry only its counts. Below it, the short-, mid- and long-term columns list running work by latest activity and the backlog by score.
![Task Board](docs/screenshots/task-board-en.png)

### Unified Search
The search box in the header finds tasks, memos, reports and workflow IDs locally, without a model call.
![Unified Search](docs/screenshots/unified-search-en.png)

### Pending
One page for what waits on you, in three counts: notices that ask you to act, decisions that agents raised, and tasks waiting on your decision. Pick a count to list it. Here it lists the decisions, each with options, a recommendation, tags and urgency: resolve one with your answer or dismiss it. The total feeds the sidebar badge and the banner.
![Pending](docs/screenshots/pending-decisions-en.png)

### Project Detail - Sessions at Work
A project's page opens with the same task bar as the overview, its current and past teams and recorded sessions, and tabs for teams and sessions, usage and ecosystem settings. The sessions at work come first: each Claude Code Leader card shows the session's title, model, current task, session ID and context watermark. Further down are the Codex Leader with its members, the teams, workflow runs and the project's Git worktrees.
![Project Detail](docs/screenshots/project-detail-en.png)

### Agent Board
Members with fresh working evidence, grouped by the Leader or workflow that dispatched them. The order holds from one refresh to the next: teams as they formed, the Leader first, then members as they were sent out. Each card shows what the member was dispatched to do, its latest step (such as the file it is reading) and how long ago, its role and its context watermark. Codex members keep their native nicknames; waiting and earlier members are folded at the bottom.
![Agent Board](docs/screenshots/agent-lanes-en.png)

### Workflows
Every Claude Code Workflow run is recorded automatically: running ones on top, then the latest runs, each with its phases, actual and planned agent counts, tokens, tool calls and duration. Filter the list by project or status.
![Workflows](docs/screenshots/workflows-en.png)

### Workflow Detail - Phase Swim Lane and Per-Agent Telemetry
One Claude Code Workflow run: every phase's agents on a shared timeline, with the failed contract check in red, and a table of tokens, tool calls, duration and state for each agent.
![Workflow Detail](docs/screenshots/workflow-detail-en.png)

### Usage Overview
The Usage page opens on Claude Code and Codex together: the last 30 days in API-equivalent dollars, messages, output tokens, active days and streak; each project's share; a year-long activity heatmap; then the last 7 days and the last 24 hours by model. Filter by project or host, or switch the figures to tokens or messages. Amounts are converted at public API prices, not an actual bill.
![Usage Overview](docs/screenshots/usage-overview-en.png)

### Plan Usage (Codex)
The Usage page's Plan (Codex) tab: estimated plan capacity in API-equivalent dollars for the 5-hour and weekly windows, next to the native percentage used, and the monitor that keeps sampling while the page is closed. These are local-sample estimates at standard API rates, not charges or balances.
![Plan Usage](docs/screenshots/plan-usage-en.png)

### Ecosystem Research Platform
The tracked open-source repositories: counts by research stage and the top topics up top, then each repository with stars, language and topic tags, ready to open for research and integration.
![Ecosystem](docs/screenshots/ecosystem-list-en.png)

---

## Notifications and Continued Work

These are different operations, not one universal background scheduler:

- **Wake on mention**: an idle session on this machine that a peer mentions on a channel starts a turn to read it. It is on by default and can be turned off per host in Settings.
- **Prompt-time notification**: an installed unread hook can show a message when the host starts the next prompted turn.

Keep authorization and execution separate from notification. A pending task or new message does not grant permission to start unrelated work.

---

## Ecosystem Integration Recipes

AI Team OS can coordinate records and handoffs around other MCP servers instead of reimplementing their capabilities. Recipes describe integrations that you configure and authorize in the host where the work runs:

| Recipe | Integrates With | What You Get |
|--------|----------------|--------------|
| **GitHub** | `@modelcontextprotocol/github` | Auto PR creation, issue tracking, code review coordination |
| **Slack** | `@anthropics/slack-mcp` | Team notifications, decision escalation, status broadcasts |
| **Linear** | `linear-mcp-server` | Task sync, sprint tracking, bug triage automation |
| **Full-Stack Team** | GitHub + Slack + Linear | Complete development workflow with cross-tool orchestration |

Use `find_skill(level=2, category="integration")` to discover recipes, or see the full guide: [docs/ecosystem-recipes.md](docs/ecosystem-recipes.md)

---

## Shared OS, Native Hosts

- **Shared project services**: the same MCP tools, API, database and Dashboard hold tasks, memory, reports, messages and observations.
- **Independent adapters**: Claude Code and Codex keep their own scripts, registration, trust and native dispatch controls.
- **Evidence before inference**: bind observed identities and tool calls using native metadata; preserve unknowns instead of guessing from names or timestamps.
- **Project-scoped views**: task, event and Analytics queries use recorded project ownership; multiple teams can contribute without overwriting one another's totals.
- **Host-specific context delivery**: Claude Code's bootstrap and template hooks are its own integration. Codex can retrieve shared context without inheriting Claude configuration.

---

## FAQ

### Do I need both Claude Code and Codex?

No. Either can use the shared OS services. Connecting both adds cross-host handoffs; it does not require merging their configuration or credentials.

### Why are a model, duration or usage value unknown?

The OS only displays evidence it can attribute. Missing native metadata stays unknown, tool duration needs trustworthy timing, and full Codex token/cost attribution is unfinished. Historical calls without reliable IDs are not marked complete by guesswork.

### Why can new files exist while the Dashboard still shows old behavior?

An update can refresh files while an older API process continues serving. Check the running version with `aiteam service status`, restart the host to load the installed hooks and MCP, then verify an actual event in the Dashboard. See [Shared API and updates](#shared-api-and-updates).

### Will a terminal session tell me about OS updates?

With the updated API and SessionStart hooks installed, Codex and Claude Code can emit a short update command for the user and separate release details for the assistant when a newer public stable Release is available. Dashboard language choices are saved by the API and take precedence. In follow mode, Claude Code uses its language setting, while Codex uses the system language; unsupported languages fall back to English. The same session does not repeat the notice on resume or compact. Release checks are cached for six hours, and network failures do not block startup. Notices do not run Git, install packages or restart services. Update commands depend on the installation method; release links and the complete procedure go to the assistant context. An older installation must first receive these hooks; reloading MCP alone does not install them. Claude Code CLI visibility has been checked separately; Codex CLI and desktop rendering still require native UI acceptance.

---

## MCP Tools

<details>
<summary>Expand to see the tool map (127 MCP tools across 20 modules)</summary>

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

See the [MCP argument guide](docs/task-wall-mcp-guide.md) and
[task lifecycle and usage evidence contract](docs/task-usage-implementation-design.md)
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
See [the external execution guide](src/aiteam/data/USAGE.external-exec.md).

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

### Knowledge Layer (v1.8.0)

| Tool | Description |
|------|-------------|
| `unified_search` | Three-arm RRF search across memos / reports / tasks - BM25 full-text + knowledge-graph fanout + exact ID match |
| `link_query` | Query the cross-domain reference graph by node (what references this / what does this reference) |
| `link_trace` | Trace a reference chain from any OS ID (wf_id / commit / task uuid) with evidence snippets |

### Claude Code Model Governance (v1.8.1)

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

</details>

---

## Agent Template Library

8 agent templates are shipped in `plugin/agents/`. Four are organized by the kind of work, not by job title: the dispatch brief carries the task and its focus (security, performance, a class of inputs), the template carries the rules that apply every time. Each description says what the brief needs and when to use another template.

| Template | Does | The brief gives | Use another for |
|----------|------|-----------------|-----------------|
| `builder` | Implements a change or fixes a defect in the worktree the dispatcher names, tests it to review-ready, tidies the code it touches | What to do, facts to verify first, the write set, required checks; optionally "minimal fix only" or "you own this code's design" | Review only: `reviewer` |
| `reviewer` | Adversarial review of a commit, branch or range: reproduces in an isolated probe, judges correctness and code health together, gives a merge verdict | What to review (a commit, or uncommitted changes in the author's worktree, plus the base), the basis, the author's notes and focus, whether to run the full suite | Changing code: `builder` |
| `researcher` | Read-only fact-finding over code, data, runtime state or external sources; every conclusion sourced, the full report saved | The questions, scope and directions already ruled out, what the report is for | Locating code: the built-in Explore; a design: `architect` |
| `architect` | A design document ready for a decision: current state, options and trade-offs, recommendation, migration and acceptance, open decisions | The problem in the user's words, constraints and prior decisions, inputs, where the document goes | Implementation: `builder` |
| `support-meeting-facilitator` | Runs one multi-agent meeting end to end and puts the conclusion on the task wall | Topic and participants | |
| `debate-advocate` / `debate-critic` | The two sides of a structured debate; the critic also serves as a standalone adversarial view on a design | The proposal under debate | |
| `team-member` | General member for a single task; joins meetings through the `meeting-participate` skill | The task | |

### Project slots

`builder`, `reviewer`, `researcher` and `architect` are composed from sources in `plugin/agent-templates/` that mark slots: the passages every project fills differently, such as how worktrees are made, which commands verify a change, whether the agent commits and where the report goes. A project writes only those passages, in `.claude/agent-slots/<name>.md`:

```markdown
---
template: builder
---

## commit
- Do not commit; leave the changes in the worktree for the dispatcher to merge.

## verify
- Run `make test` for the touched package, and `make lint` before handing in.
```

`aiteam agents compose` (run from the project root) writes `.claude/agents/<name>.md`: the shipped fixed text with the project's slot contents in place, under the same name, so it replaces the shipped template in that project. Commit it with the fill file so every worktree gets it. `aiteam agents compose --check` compares without writing and exits non-zero on drift, for a project's own pre-commit checks; rerun compose after an OS update to pick up new template text. Compose writes only when you run it, overwrites only files it generated, and refuses rather than guesses: an unknown or empty slot, a heading below `##` in a slot, or a hand-written file at the target.

Claude Code can install the shipped templates as native agent definitions, including global copies in the Claude Code config folder's `agents/`. Install, update and uninstall only replace or remove a copy whose bytes are a version the OS shipped (the template ledger, `plugin/config/agent-template-ledger.json`); a template you edited, or your own file with a shipped name, is kept and named in the output, and `/os-doctor` reports which copies are current, behind, yours or retired leftovers. The Codex adapter installs the same four work-shape templates as Codex roles (`<codex-home>/agents/<name>.toml`, generated from the same sources), records them in its install receipt and keeps a role you edited or wrote yourself; models and permissions stay Codex's own, since CC template frontmatter is not a Codex format.

---

## Roadmap

### Shipped and Historical Milestones

- [x] Core Task Wall + Watchdog + Review (the loop state machine was retired in v1.10.x; scoring and the wall live on in `loop/task_wall_engine.py`)
- [x] Failure analysis tools, frozen in 2026-09: still callable, no further development
- [x] Decision Cockpit (Event stream + Timeline + Intent inspection)
- [x] Event-driven Task Wall 2.0 (Real-time push + Intelligent matching)
- [x] Living Team Memory (Knowledge query + Experience sharing)
- [x] What-If Analyzer (Multi-option comparison)
- [x] 8 structured meeting templates with keyword auto-select
- [x] Agent template library with recommendation engine, reorganized in 2026-11 into 8 agent templates by kind of work, with project slots
- [x] 4-layer defense rule system (37 rules) + behavioral enforcement
- [x] Dashboard Command Center (React 19) - 24 pages including the `/workflows` swimlane, Workflow detail, the Ecosystem suite, `/usage/overview` usage by project and over time with what it comes to at API prices, `/usage/accounts` plan capacity, and Settings with model governance
- [x] 127 MCP tools across 20 modules
- [x] CC Workflow observability layer (auto-tracking + /workflows dashboard + workflow_list / workflow_get / workflow_reconcile)
- [x] Knowledge layer - zero-LLM reference graph + unified 3-arm RRF search (v1.8.0)
- [x] Claude Code model governance - transcript-based discovery and startup defaults (v1.8.1)
- [x] Machine-checked red-line invariants + one-command preflight (`scripts/preflight.sh`)
- [x] AWARE loop memory system
- [x] find_skill 3-layer progressive discovery
- [x] task_update API for programmatic task management
- [x] Workflow pipeline orchestration (7 templates + auto phase progression) - fully removed in v1.10.x, superseded by CC Workflow observability (`pipeline_stage_history` stays readable)
- [x] Automated unit and frontend regression suites maintained in CI
- [x] Prompt Registry (version tracking retired in v1.10.3 - nothing ever called `/track`, so every version column rendered "-"; effectiveness metrics live on, sourced from real agent activity)
- [x] BM25 as the main memory-retrieval chain (pure-Python Okapi BM25, Chinese bigram, recency-window recall + rerank)
- [x] Event log enhancement (entity_id / entity_type / state_snapshot fields)
- [x] CC Plugin Marketplace submission
- [x] File lock / workspace isolation (acquire/release/check/list + TTL=300s) - retired in v1.10.3; the lock file was empty in every real run, and hook-side edit-conflict warnings replaced it
- [x] Channel communication system (team:/project:/global + @mention)
- [x] Execution pattern memory (success/failure recording + BM25 retrieval) - retired in v1.10.3; the store never held a row, so the injected section was permanently blank
- [x] Guardrails L1 (7 dangerous patterns + PII warnings)
- [x] Alembic database migration system
- [x] Debate mode (4-round structured debate + code review)
- [x] Agent trust scoring system (auto-adjust on task success/failure) - scoring chain retired in v1.10.3 (no caller ever existed); the `trust_score` column stays and `auto_assign` still weights it
- [x] Tool tier draft (informational CORE/ADVANCED grouping - groundwork for context budgeting)
- [x] Agent Watchdog patrol (BUSY-timeout / stuck-task detection; the file-based heartbeat was retired in v1.10.x - CC subagents are one-shot and never polled)
- [x] SRE error budget model (GREEN/YELLOW/ORANGE/RED 4-level response) - retired in v1.10.3; its data directory sat empty for its entire lifetime
- [x] Completion verification protocol (anti-hallucination completion check)
- [x] Ecosystem integration recipes (GitHub/Slack/Linear/Full-stack presets, served by `find_skill`)
- [x] Session bootstrap rule compression (23 → 5 core rules, 60% context reduction)
- [x] Atomic API startup lock (multi-session port conflict prevention)
- [x] Auto port discovery (API finds available port, writes to `api_port.txt`)
- [x] MCP HTTP Streamable endpoint (`/mcp/` on FastAPI)
- [x] PyPI release - stopped at 1.3.4 (2026-04) and deprecated; the wheel ships without `plugin/` and config resources, so install via plugin or source instead
- [x] INSTALL.md CC-assisted installation guide

### In Progress / Planned

- [ ] Final installed-hook acceptance of the Codex/Dashboard observation chain
- [ ] Full Codex token and cost attribution

- [ ] Multi-tenant isolation
- [ ] Production validation and performance optimization
- [x] Claude Code Plugin Marketplace listing
- [ ] Full integration test suite
- [ ] Documentation site (Docusaurus)
- [ ] Video tutorial series

---

## Project Structure

```
ai-team-os/
├── src/aiteam/
│   ├── api/           - FastAPI REST endpoints (292 routes)
│   ├── mcp/
│   │   ├── server.py  - MCP server entry point
│   │   └── tools/     - 20 tool modules (127 MCP tools)
│   │       ├── agent.py, analytics.py, assets.py, briefing.py, channels.py,
│   │       ├── ecosystem.py, external_exec.py, feedback.py, infra.py, links.py,
│   │       ├── meeting.py, memory.py, notices.py, project.py, reports.py,
│   │       ├── task.py, task_analysis.py, team.py, watchdog.py, workflows.py
│   │       └── __init__.py  - Toolset registration entry
│   ├── loop/          - Task wall engine + watchdog + frozen failure analysis
│   ├── meeting/       - Meeting system
│   ├── memory/        - Team memory
│   ├── orchestrator/  - Team orchestrator
│   ├── storage/       - Storage layer (SQLite, WAL journaling)
│   ├── templates/     - Agent template base classes
│   ├── hooks/         - CC Hook scripts (16 lifecycle events)
│   └── types.py       - Shared type definitions
├── plugin/
│   ├── agents/        - 8 Claude Code agent templates (.md); the slotted ones are generated
│   ├── agent-templates/ - Template sources with project slots (aiteam agents compose)
│   ├── harness/codex/ - Independent Codex adapter, hook manifest and helpers
│   └── .claude-plugin/ - Claude Code plugin manifest
├── dashboard/         - React 19 frontend (24 pages)
├── scripts/           - preflight + machine-checked invariants (incl. README number check)
├── docs/              - Design documents + ecosystem recipes
├── tests/             - Unit, integration and end-to-end checks
├── install.py         - Claude Code source installer
└── pyproject.toml
```

---

## Contributing

Contributions are welcome! We especially appreciate:

- **New Agent templates**: If you have prompt designs for specialized roles, PRs are welcome
- **Meeting template extensions**: New structured discussion patterns
- **Bug fixes**: Open an Issue or submit a PR directly
- **Documentation improvements**: Found a discrepancy between docs and code? Please correct it

```bash
# Set up source dependencies without changing either host's configuration
git clone https://github.com/CronusL-1141/AI-company.git
cd AI-company
python3 -m pip install -e ".[dev]"
npm --prefix dashboard ci

# Local preflight: lint, frontend regression tests, unit tests and invariants
bash scripts/preflight.sh

# CI also checks TypeScript; preflight does not run this command
(cd dashboard && npx --no-install tsc -b --noEmit)
```

Before submitting a PR, run the full preflight and the separate TypeScript check above. Preflight runs ruff, ESLint, frontend regression tests, the unit test suite and the invariants in `scripts/check_invariants.sh`; missing lint/frontend dependencies can cause skips, so a successful exit alone does not prove every check ran. Review the output, and do not use `--fast` for release acceptance.

Release preparation also needs targeted integration/end-to-end checks, Dashboard builds and a complete comparison of `dashboard/dist` with `plugin/dashboard-dist`. I3 compares JavaScript filenames only, not every asset's bytes. Keep both READMEs and both CHANGELOGs in sync, inspect distribution and privacy boundaries, and verify the installed hooks and running API/UI separately. Static manifest/trust checks do not prove the host loaded or executed a hook.

---

## License

MIT License - see [LICENSE](LICENSE)

---

<div align="center">

**AI Team OS** - Shared context and accountable work for native coding agents.

*Built with Claude Code and Codex · Connected through MCP*

[Docs](docs/) · [Issues](https://github.com/CronusL-1141/AI-company/issues) · [Discussions](https://github.com/CronusL-1141/AI-company/discussions)

</div>

<!-- README numbers are machine-checked against the code: scripts/check_readme_numbers.sh (invariant I6 in scripts/check_invariants.sh). Drift fails CI. -->
