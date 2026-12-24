# Installation and maintenance

[English](installation.md) · [简体中文](installation.zh-CN.md)

How to install, check, update and remove AI Team OS, and where it keeps its data. The [README](../README.md#install) has the short version.

## Choose an Installation Path

**Desktop candidate.** The app includes Python and the Dashboard and can share the local service with the browser, CLI and MCP. Check the release for all five verified installers before treating a build as a desktop release. See the [desktop installation guide](../desktop/install.md).

For Claude Code's AI-assisted installation, tell Claude Code:
> "Read https://github.com/CronusL-1141/AI-company/blob/master/INSTALL.md and follow the instructions to install AI Team OS"

Claude Code can read the install guide and walk through its plugin setup. Codex users should follow the separate manual path below; the Claude installer is not a Codex installer.

> **For source, plugin and Codex adapter installations**, use your system Python.
> If installed in a venv, AI Team OS will only work in that specific project.
> Run `deactivate` first if a venv is currently active, then install.

## Prerequisites

- Python >= 3.11; Python 3.12 is recommended for development and validation
- Claude Code or Codex with MCP support; hook setup is host-specific
- Node.js >= 20 (Dashboard frontend, optional)
- macOS, Linux or Windows. On Windows, CI checks the source install (Option B) on every release commit: a new install, an update from the previous release, a rollback, and every registered hook command run through Git Bash as Claude Code runs it. The Codex adapter (Option C) needs POSIX.

## Option A: Claude Code Plugin Install

> **Pick one of Option A or Option B, not both.** Each installs the same MCP server; running both loads it twice in every session. The source installer detects an enabled plugin and skips global MCP registration unless you pass `--force-mcp`.

```bash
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

## Option B: Claude Code Source Install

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

## Option C: Codex Adapter Lifecycle

Codex uses the shared OS backend with its own adapter. The on-demand runtime is validated on macOS and requires POSIX: on Windows `install` stops with exit code 1 and writes nothing. Keep the source checkout and system Python available.

1. Clone this repository and install the package with your system interpreter: `python3 install.py --package`. It touches no Claude Code configuration, and retries when the interpreter blocks `pip` (PEP 668).
2. Choose the existing local API address, or an available local port for a new service. Install the MCP connection, header helper and complete Hook adapter together:

   ```bash
   python3 scripts/codex_adapter.py install --api-url http://127.0.0.1:8000
   python3 scripts/codex_adapter.py status
   ```

   Replace `8000` with your chosen port. The installer backs up changed files, preserves unrelated settings and hooks, and rolls back failed writes. It respects `CODEX_HOME`. A new Codex connection reuses the compatible API or starts it on demand. Closing the terminal leaves the API running. The adapter installs no login service or scheduled restart.
3. Reload Codex and review its first-time Hook trust prompts in the CLI/TUI or Desktop Hook settings. MCP connectivity and Hook approval are separate checks. Until you approve them the OS hooks do not run, and Codex shows no error.
4. After updating the repository and dependencies, run `python3 scripts/codex_adapter.py update`. If it says the running service is still the old version, run `aiteam service restart` and then the update once more. If it says another installation starts the service, update that installation, or run the `aiteam service restart --source-root` command it prints, and then the update once more. Check with `status`. Open a new Codex session to load the updated hooks and MCP configuration. The Codex connection helper leaves running services in place. If the shared API still needs to load updated code, follow [Shared API and updates](#shared-api-and-updates).
5. Verify a real MCP tool call and the installed Hook observation in the API and Dashboard. File copies and tool discovery alone do not prove the complete observation chain. Script-body changes normally preserve trust; changed registrations may require approval again. To go back to 1.19.0 or earlier, run `python3 scripts/codex_adapter.py uninstall --apply` with the newer version first, then install the older one.

Ordinary `install`, `update` and `upgrade` commands check the selected home, verified open Codex windows and installations registered to this checkout. Use `--dry-run` to preview the targets. Use `--codex-home` to select one independent directory. An update lists new homes that still need installation.

When several Codex homes share the local API, only the affected home gets a warning about an incompatible interface or a legacy launcher. If an older hook cannot report its home, use the installer or an explicit check to inspect the installation. Each account remembers which repair instructions it has shown.

Orca manages its own account files. Update the default Codex installation, then open a new Codex window for that account in Orca to refresh hook registrations. Reselect the account or restart Orca for MCP configuration changes. A mention with an unknown or conflicting home stays unread and the send receipt reports why it was skipped. Shared daemon threads without a confirmed window remain unconfirmed.

Run `channel_who` to see the project's observable Codex windows. `data.codex_windows.total` includes windows whose current thread is unknown. `unknown_threads` counts that subset. Each entry lists the session name, launch source and home when available. The [window guide](codex-window-roster.md) covers optional tmux and VS Code support and their limits.

Pass the `wake_lookup` fields from a send receipt to `channel_who` for an update. `queued` means the submission was accepted. `turn_started` means the matching input entered a turn. After ten minutes without a matching receipt, it becomes `overdue`. By default the roster includes present sessions and, when available, your own pending count. Pass `include_wakes=true` for the project backlog, `include_history=true` for historical identities or `include_unknown_windows=true` to inspect unresolved windows. Check the window and hook status before sending again.

If you already use a stdio MCP connection and only want to update its Hook adapter, run `python3 scripts/codex_adapter.py update --hooks-only`. This preserves the MCP configuration byte for byte; switching transports requires a separate explicit migration.

Claude Code uses its own settings, startup briefings, templates and execution controls. Codex connects to HTTP MCP at the configured API address.

### Shared HTTP MCP

The [shared HTTP MCP connection](../src/aiteam/data/USAGE.http-mcp.md) reuses the OS API and supplies each connection’s working directory through a short-lived helper. The complete Codex installer configures on-demand API startup; a manually configured read-only helper still requires an already running compatible API. Reload the host connection after configuration changes. Project isolation is preserved, while automatic Codex session identity remains unknown. Claude’s stdio configuration is unchanged.

## Shared API and updates

Claude Code, Codex and the desktop app can share one API for the same SQLite database. The service records which installed code and Python interpreter provide it for each database. If a registered on-demand service stops, its next launch uses the same installation. Clients can connect when their API interfaces are compatible. A package version difference alone leaves the service in place. If the interfaces are incompatible, the error identifies which installation to update. An explicit `AITEAM_API_URL` selects an address for connections only.

- **Source install.** From the checkout you installed, run `python3 install.py --update` (or `python3 scripts/update.py`). At the end of the update, the updater can replace an older running API from the same installation when it was started on demand and no sessions are working. It verifies the new running version at the original address. Busy sessions keep using the current process, and the output tells you which version is still running when it can verify it. After work finishes, open a new Claude Code session to retry an eligible upgrade, or run `aiteam service restart`. The service check leaves stopped, paused, separately managed and other installations' services alone. A legacy data directory move has its own checks, described below.
- **Plugin install.** Refresh the marketplace and update the plugin as shown in Option A. The first Claude Code restart refreshes the Python package. Follow its prompt to restart again and load the updated hooks and MCP. The stdio MCP startup can apply an eligible same-installation service upgrade when idle.
- **Desktop install.** The app defaults to starting the API at login when it first becomes the startup source for the selected database, and keeps any saved preference. Installing or updating the app can leave another installation as the startup source. Use the explicit desktop switch to change it. See [desktop installation and updates](../desktop/install.md#common-operations).
- **Older launchers.** If a notice identifies an installation from before the shared-service runtime, update it using the command shown or remove that installation if you no longer use it. An older copy under a separate Python interpreter can still launch a service using its old rules.
- **macOS sync center.** If the updater reports a loaded center LaunchAgent using the old command, run `python3 scripts/install_center_launchd.py --apply` on the center to migrate it explicitly. The regular update leaves the LaunchAgent configuration alone.

After a source update, restart Claude Code even when the API was already upgraded. A new session loads the installed hooks and MCP configuration. Use `aiteam service status` to check the address, running version, startup source and interface compatibility. If a local API stays unresponsive, run `aiteam service restart` from a terminal. Use `aiteam service start` to resume a paused on-demand service, or use the original manager for a stopped managed service.

## Verify Installation

Use `aiteam service status` to find the running API address. Open its Dashboard or request `/api/health` at that address and check for `"status": "ok"`.

In either host, run `context_resolve` for the current project, read a task memo, and check the same project in the Dashboard. For observation changes, compare a real native tool call and its completion with the persisted activity record, then verify a native member's name, parent team and state. Check the running API, Dashboard assets and installed hook files separately.

## Where Data and Configuration Live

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

## Remove a Host Integration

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

For Codex, preview first and then apply:

```bash
python3 scripts/codex_adapter.py uninstall
python3 scripts/codex_adapter.py uninstall --apply
```

This removes owned Codex adapter files and registrations, and restores MCP fields still matching the installer’s values. User edits and unrelated integrations are preserved. The shared API, database, session history, credentials and Claude installation remain intact.

Before removing shared OS data or passing --purge-data to the source uninstaller, inspect the plan, back up the records and confirm no other host still uses the backend. Removing one host's integration is not permission to delete the shared database.

## Why can new files exist while the Dashboard still shows old behavior?

An update can refresh files while an older API process continues serving. Check the running version with `aiteam service status`, restart the host to load the installed hooks and MCP, then verify an actual event in the Dashboard. See [Shared API and updates](#shared-api-and-updates).

## Will a terminal session tell me about OS updates?

With the updated API and SessionStart hooks installed, Codex and Claude Code can emit a short update command for the user and separate release details for the assistant when a newer public stable Release is available. Dashboard language choices are saved by the API and take precedence. In follow mode, Claude Code uses its language setting, while Codex uses the system language; unsupported languages fall back to English. The same session does not repeat the notice on resume or compact. Release checks are cached for six hours, and network failures do not block startup. Notices do not run Git, install packages or restart services. Update commands depend on the installation method; release links and the complete procedure go to the assistant context. An older installation must first receive these hooks; reloading MCP alone does not install them. Claude Code CLI visibility has been checked separately; Codex CLI and desktop rendering still require native UI acceptance.
