# Technical reference

[English](technical-reference.md) · [简体中文](technical-reference.zh-CN.md)

Architecture, the hook surface, agent templates and the source tree.

## Architecture

At a glance: **127** MCP tools · **293** REST endpoints · **24** dashboard pages · **8** agent templates · **42** ecosystem research tools · **48** machine-checked invariants.

```text
Claude Code native agents -> CC MCP / hook adapter    \
                                                      > Shared OS API -> SQLite
Codex native agents       -> Codex MCP / hook adapter /       |
                                                             +-> Dashboard
```

The database holds project-scoped tasks, memory, reports, channels and observations. Each host owns its scripts, registration, trust and native agent controls; sharing the OS backend does not merge those settings.

## Layers

```
Layer 5: Web Dashboard    - React 19 + TypeScript + Shadcn UI (24 pages)
Layer 4: CLI + REST API   - Typer + FastAPI
Layer 3: Team Orchestrator - LangGraph StateGraph (optional extra - CLI graph execution only)
Layer 2: Memory Manager   - SQLite-backed store + pure-Python BM25 retrieval
Layer 1: Storage          - SQLite (WAL journaling) · PostgreSQL support on the roadmap
```

## Host Adapters

Claude Code's plugin and Codex's adapter feed the same OS through separate installation and trust surfaces. The Codex adapter lives in `plugin/harness/codex/`; its observation entry and matching helper modules must be installed together. The event map below describes the Claude Code adapter; what differs in Codex follows it.

## Hook System (3 scripts across 16 Lifecycle Events - Claude Code Adapter)

`POST` means no process: Claude Code sends the event to the local service itself (`/api/hooks/cc`) and shows what comes back. This needs Claude Code 2.1.63 or later; with an older one OS records, answers and guards nothing at these events, and the installer and the session start say so. A `POST` says nothing while the service is down: the guards let every command run, the session start tells the user, and what a prompt missed comes with the next one. If your Claude Code sandbox is on, add `"127.0.0.1"` to `sandbox.network.allowedDomains`.

```
SessionStart     → auto_install.py, session_bootstrap.py, send_event.py
                   - Auto-install deps + inject the session brief (protocol / task-wall counts / direction memories); a resume re-sends only what changed
                 → session_bootstrap.py resume-tick (resume/fork only)
                   - A stamp that differs on every start, so Claude Code keeps the notice line
SubagentStart    → POST                          - Record the start, then give the sub-agent its context: OS conventions, its own id, the direction memories, its task's latest memos
SubagentStop     → POST                          - Record sub-Agent lifecycle event
PreToolUse       → POST                          - Record the call; refuse what would lose work or leak secrets (a worktree or branch torn down with unsaved work, a commit onto a branch another session holds, `git add` of a secret file); reminders about dangerous commands, dispatching and workflows
PostToolUse      → POST                          - Record the call; link a saved deep-review report; mark a foreground sub-agent result with its context size and reuse advice; tell a sub-agent past the hand-off line to write a handoff memo
PostToolUseFailure → POST                        - Close the activity of a failed or interrupted tool call (status error)
TaskCompleted    → POST                          - Record a CC task completion (observation only)
TaskCreated      → POST                          - Record a CC task creation (observation only)
TeammateIdle     → POST                          - CC's own teammate-idle signal, recorded alongside the OS liveness track (observation only, changes no status)
UserPromptSubmit → POST                          - One answer: notices and unread mentions, the brief if no start delivered it, how full the context is, and for a delivered sub-agent report its context size and reuse advice
SessionEnd       → POST                          - Record session end event
Stop             → POST                          - Record stop event
PermissionDenied → POST                          - Let the model repeat a call refused for a passing reason, once
PreCompact       → POST                          - Note which context is being compacted (a triggered compaction can still be cancelled)
PostCompact      → POST                          - Confirm the compaction actually happened; when the compact start did not run, mark the brief as gone from the context, so the next prompt brings it
WorktreeRemove   → POST                          - An isolated worktree is gone
```

### Codex

Codex 0.149.0 or later hands its events to the local service over the OS MCP connection it already has. Only the session start runs a process, so that it can tell you when no service is there.

- **Events**: session start, prompt, before and after a tool, sub-agent start and stop, and stop.
- **Refused commands**: from Codex 0.166.0 on, the same ones as in Claude Code, listed in [features](features.md). The user sees one line, the model also gets the reason and the right way to do it. A command that may run is let through without a word.
- **Who holds a branch**: a commit onto a branch another session holds is refused while that session's Codex window is open. Close the window and the branch is free. Sessions in the desktop app or VS Code whose window OS cannot see hold no branch.
- **While the service is down**: Codex prints its own hook failure at each tool call and runs the tool. OS fills in those calls from the session file later.
- **Setups that cannot switch** keep one process per event: an older Codex, an OS MCP server that is not connected over HTTP, or a tool list of your own that leaves out `os_hook_event`. The installer says which one it is and what to do.

## Agent templates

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

**7 of the 8 agent templates declare least privilege**: builder, reviewer, researcher and architect deny the OS tools that delete a project, restart the API or set an agent's status (status follows the hook lifecycle), and researcher also loses Edit / Write / NotebookEdit; the meeting facilitator and both debate roles deny the first two. Claude Code 2.1.281 enforces them for both project- and user-level definitions (verified 2026-09-25); older versions may treat them as declarations only. Codex uses its own native permission controls rather than interpreting CC template fields.

### Project slots

`builder`, `reviewer`, `researcher` and `architect` are composed from sources in `plugin/agent-templates/` that mark slots: the passages every project fills differently, such as how worktrees are made, which commands verify a change, whether the agent commits and where the report goes. A project writes only those passages, in `.claude/agent-slots/<name>.md`:

```markdown

template: builder

## commit
- Do not commit; leave the changes in the worktree for the dispatcher to merge.

## verify
- Run `make test` for the touched package, and `make lint` before handing in.
```

`aiteam agents compose` (run from the project root) writes `.claude/agents/<name>.md`: the shipped fixed text with the project's slot contents in place, under the same name, so it replaces the shipped template in that project. Commit it with the fill file so every worktree gets it. `aiteam agents compose --check` compares without writing and exits non-zero on drift, for a project's own pre-commit checks; rerun compose after an OS update to pick up new template text. Compose writes only when you run it, overwrites only files it generated, and refuses rather than guesses: an unknown or empty slot, a heading below `##` in a slot, or a hand-written file at the target.

Claude Code can install the shipped templates as native agent definitions, including global copies in the Claude Code config folder's `agents/`. Install, update and uninstall only replace or remove a copy whose bytes are a version the OS shipped (the template ledger, `plugin/config/agent-template-ledger.json`); a template you edited, or your own file with a shipped name, is kept and named in the output, and `/os-doctor` reports which copies are current, behind, yours or retired leftovers. The Codex adapter installs the same four work-shape templates as Codex roles (`<codex-home>/agents/<name>.toml`, generated from the same sources), records them in its install receipt and keeps a role you edited or wrote yourself; models and permissions stay Codex's own, since CC template frontmatter is not a Codex format.

## Project Structure

```
ai-team-os/
├── src/aiteam/
│   ├── api/           - FastAPI REST endpoints (293 routes)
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
