[English](README.md) | [中文](README.zh-CN.md)

# AI Team OS

### Pick up where you left off, in Claude Code or Codex.

AI Team OS keeps your tasks, progress notes and decisions on your machine, so a new session can find out what changed, why, and what is left to do. Use it with Claude Code or Codex alone, or connect both to the same project.

**[Try a handoff](#try-a-handoff)** · **[Install](#install)** · [Documentation](#documentation) · [Release notes](CHANGELOG.md)

[![Release](https://img.shields.io/github/v/release/CronusL-1141/AI-company)](https://github.com/CronusL-1141/AI-company/releases) [![Python](https://img.shields.io/badge/Python-3.11%2B-blue)](https://python.org) [![License](https://img.shields.io/badge/License-MIT-green)](LICENSE)

![One project in the Dashboard: a Codex session and two Claude Code sessions at work, one task on hold, and the next three tasks](docs/screenshots/readme-overview-en.png)

*Demo data: one Codex session and two Claude Code sessions at work in the same project, one task on hold, and what comes next.*

> ⚡ **v1.19.0** adds a new Dashboard, usage at API prices, and sessions that wake on mention. Updating? Read the [upgrade notes](CHANGELOG.md) first.

## Try a handoff

Yesterday Claude Code got halfway through a rate limiter. Today you open Codex, and it has no idea where things stand. With a shared record, it can look it up.

Open your project and ask the session to register the folder in AI Team OS, once per project. Then:

**1. In one session**, in either tool, say:

> Create a task called "Add API rate limiting" and record our decision: use a sliding window, because clients send requests in bursts. Leave the task open. Next step: test the per-key limits.

**2. Close it. Open a new session** in the same project, in either tool, and ask:

> Find the API rate limiting task in AI Team OS. What did we decide, why, and what is next?

The new session has never seen the first chat. It answers from the task and its notes: a sliding window, because of the bursts, and the per-key limits still to test. The Dashboard shows you the same record.

**From then on**, start a session with something like:

> Show me the open tasks in AI Team OS and continue with the most urgent one. Record progress and decisions on the task as you go.

## What you get

### The reason behind a change

<img align="right" width="400" alt="Searching for rate limit lists the task, the first approach, the problem it hit, the new approach, and a decision in another task that waits for it" src="docs/screenshots/readme-search-en.png">

Search tasks, notes, decisions and reports in one place, from the Dashboard or from a session.

Here, "rate limit" turns up the whole story: the first approach, the problem it ran into, what replaced it, and another task that is waiting for the result.

Search runs on your machine and calls no model.

<br clear="right">

### A view of who is doing what

See which Claude Code and Codex sessions are at work in each project, their helpers, how long they have been running and what they last did. When a session stops, its task stays open with the latest note on it, ready for the next one.

![Two Claude Code sessions and a Codex session, each with its helpers, what each one is doing and how long ago it last acted](docs/screenshots/readme-agents-en.png)

[See the Dashboard](docs/dashboard.md)

### Sessions that can reach each other

Mention a Codex session by name from Claude Code, or the other way round, to ask for a review, pass on a question or report back, without copying text between windows. On macOS and Linux an idle session can wake up to read it; otherwise the message waits until you next use that session.

[How messages work](docs/features.md#messages-and-notifications)

### What the work used

Usage from both tools, by project, model and day, with an estimate at public API prices. It is an estimate, not your bill.

![The last 30 days in numbers, usage by project over the last year, and a heatmap with one cell per day](docs/screenshots/readme-usage-en.png)

[How usage is counted](docs/usage.md)

<a id="choose-an-installation-path"></a>
## Install

You need Git, Python 3.11 or later as `python3`, and Claude Code or Codex. Use your system Python, not a virtual environment. To use both, follow both sections; they share one database.

### Claude Code

On macOS, Linux or Windows:

```bash
claude plugin marketplace add CronusL-1141/AI-company
claude plugin install ai-team-os
```

Restart Claude Code. The first start installs the Python packages; restart once more when it asks. Then run `/mcp` and check that `ai-team-os` is connected.

Python from Homebrew, and from some Linux distributions, does not let `pip` install packages by default. In that case start Claude Code this way the first time:

```bash
PIP_BREAK_SYSTEM_PACKAGES=1 claude
```

<a id="option-c-codex-adapter-lifecycle"></a>
### Codex

On macOS or Linux, from a folder you will keep:

```bash
git clone https://github.com/CronusL-1141/AI-company.git
cd AI-company
python3 install.py --package
python3 scripts/codex_adapter.py install --api-url http://127.0.0.1:8000
```

If AI Team OS is already running, use the address that `aiteam service status` prints. Then open Codex again and approve its hooks when it asks.

### Check that it works

Open a project and ask: *"Register this project in AI Team OS and show me its tasks."* Then open the Dashboard to see it there; the session can tell you the address, and so can `aiteam service status` in a terminal.

<a id="shared-api-and-updates"></a><a id="where-data-and-configuration-live"></a>
Source install, updates, several accounts, data folders and uninstalling: [Installation and maintenance](docs/installation.md).

## Good to know

- **It runs on your machine.** A local service on `127.0.0.1` keeps a SQLite database in `~/.aiteam`. There is no account to create. It goes online to check for new releases and public model prices, and for features you start yourself, such as looking up GitHub repositories.
- **It adds hooks and MCP tools** to the tool you connect. The tool definitions take some context; you can [load fewer of them](docs/mcp-tools.md#loading-fewer-tools).
- **It does not run your agents.** Claude Code and Codex keep their own agents, permissions and settings.
- **It hands over what was written down.** Sessions save tasks, notes and decisions as they work. What nobody recorded, the next session cannot find.

## FAQ

**Do I need both Claude Code and Codex?** No. A handoff between two sessions of the same tool works the same way.

**Why not a notes file such as `CLAUDE.md`?** Keep it for rules that always apply. Tasks change all day: here you can see which ones are open and who is on them, and search what happened, without anyone keeping a shared file up to date by hand.

**Does it cost extra?** AI Team OS is free, and its own storage and search call no model. Your sessions use your normal Claude or Codex plan, including when they read notes.

**How do I remove it?** Each tool's integration comes off on its own, and your data stays unless you ask to delete it. See [removing AI Team OS](docs/installation.md#remove-a-host-integration).

## Documentation

| Guide | What is in it |
|---|---|
| [Installation and maintenance](docs/installation.md) | Every way to install, updates, data folders, uninstalling |
| [Features](docs/features.md) | Memory, search, messages, meetings, workflow tracking, ecosystem research |
| [Dashboard](docs/dashboard.md) | Every page, with screenshots |
| [Usage and prices](docs/usage.md) | How usage and estimates are worked out, combining several computers |
| [MCP tools](docs/mcp-tools.md) | The full tool list, and how to load fewer |
| [Technical reference](docs/technical-reference.md) | Architecture, hooks, agent templates, source tree |

## Contributing

Bug reports, ideas and pull requests are welcome: [Issues](https://github.com/CronusL-1141/AI-company/issues), [Discussions](https://github.com/CronusL-1141/AI-company/discussions), [how to contribute](CONTRIBUTING.md).

[MIT License](LICENSE)
