# AI Team OS for Claude Code

Pick up where you left off, in Claude Code or Codex. AI Team OS keeps tasks, progress notes and decisions on your machine, so a new session can find out what changed, why, and what is left to do.

This plugin connects Claude Code: 127 MCP tools, 8 agent templates and the hooks that keep the record up to date. Codex connects separately and can share the same record.

## Install

You need Python 3.11 or later, available as `python3`.

```bash
claude plugin marketplace add CronusL-1141/AI-company
claude plugin install ai-team-os
```

Restart Claude Code. The first start installs the Python packages; restart once more when it asks. Then run `/mcp` and check that `ai-team-os` is connected.

Installing from source, connecting Codex, updating and uninstalling: [Installation and maintenance](../docs/installation.md).

## First steps

1. Open a project and ask Claude to register it in AI Team OS.
2. Ask it to put your current work on the task wall, with the decisions made so far.
3. Next time, in a new session, ask what is open and what comes next.

The local service has a Dashboard. `/os-up` checks that it is running, and `aiteam service status` prints its address.

## Commands

| Command | What it does |
|---------|--------------|
| `/os-task` | Show the task wall, create a task, open a task |
| `/os-status` | Projects, teams, agents and meetings at a glance |
| `/os-up` | Check that the local service is running, and restart it if needed |
| `/os-doctor` | Diagnose the service, pending notices and installed files |
| `/os-hooks` | Show which hooks are registered and how to repair them |
| `/os-meeting` | List and create meetings |
| `/os-feedback` | Send a bug report or an idea to the maintainers; you see the text first |
| `/os-help` | What AI Team OS can do, with the commands and skills you have installed |

## If something is wrong

- **The tools do not show up.** Restart Claude Code once more after the first start, then run `/os-doctor`.
- **The service does not answer.** Run `aiteam service status`, then `aiteam service restart` in a terminal.
- **Hooks do not run.** Run `/os-hooks`.

[Full README](../README.md) · [Issues](https://github.com/CronusL-1141/AI-company/issues) · [MIT License](LICENSE)
