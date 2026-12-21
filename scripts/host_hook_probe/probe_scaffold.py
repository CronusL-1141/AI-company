"""The probe's registrations, written only under its own root folder.

CC: a project folder whose .claude/settings.json and .mcp.json hold every probe
registration (project scope: nothing outside the folder changes), plus three
optional settings.local.json variants for the launches that change one condition.
Codex: a project folder and a separate Codex home (config.toml with the probe MCP
server, hooks.json with the probe hooks). Codex is started with its home pointed
there, so the user's own Codex home is neither read nor written.

Both copy probe_capture.py and probe_wire.py into <root>/bin, so the registrations
do not depend on this checkout.
"""

from __future__ import annotations

import json
import shlex
import shutil
import socket
import sys
from pathlib import Path
from typing import Any

from probe_wire import CODEX_EVENT_FIELDS, codex_template

from aiteam.paths import API_HOST, api_url_for

HERE = Path(__file__).resolve().parent
BIN_FILES = ("probe_capture.py", "probe_wire.py")

# Events the OS registers on CC (plugin/hooks/hooks.json), minus SessionStart (no http
# handler there) and WorktreeRemove (its hooks do the removal; not something to probe
# in passing).
CC_EVENTS = (
    "PreToolUse", "PostToolUse", "PostToolUseFailure", "UserPromptSubmit", "Stop", "SubagentStart",
    "SubagentStop", "PreCompact", "PostCompact", "SessionEnd", "TaskCreated", "TaskCompleted", "TeammateIdle",
    "PermissionDenied",
)
CC_TOOL_EVENTS = ("PreToolUse", "PostToolUse", "PostToolUseFailure")
NARROW_IF = "Bash(git worktree remove *)"
HTTP_TIMEOUT_S = 5
SLOW_TIMEOUT_S = 2


def free_port(host: str = API_HOST) -> int:
    """A port nothing listens on right now (the "service is down" registrations point at it)."""
    with socket.socket() as probe:
        probe.bind((host, 0))
        return probe.getsockname()[1]


def install_bin(root: Path) -> Path:
    bin_dir = root / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name in BIN_FILES:
        shutil.copy2(HERE / name, bin_dir / name)
    (root / "logs").mkdir(exist_ok=True)
    return bin_dir


def capture_command(root: Path, channel: str, event: str) -> str:
    """The command line of a capture hook (quoted: the root may hold spaces)."""
    return shlex.join([sys.executable, str(root / "bin" / "probe_capture.py"),
                       str(root / "logs" / "capture.jsonl"), channel, event])


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


# -- CC --------------------------------------------------------------------------------


def cc_settings(root: Path, port: int, dead_port: int) -> dict[str, Any]:
    url, dead = api_url_for(port), api_url_for(dead_port)

    def http(channel: str, **extra: Any) -> dict[str, Any]:
        return {"type": "http", "url": f"{url}/hook/{channel}", "timeout": HTTP_TIMEOUT_S, **extra}

    def capture(event: str) -> dict[str, Any]:
        return {"type": "command", "command": capture_command(root, "cc-cmd", event)}

    hooks: dict[str, list[dict[str, Any]]] = {}
    for event in CC_EVENTS:
        group: dict[str, Any] = {"hooks": [capture(event), http("cc-http")]}
        if event in CC_TOOL_EVENTS:
            group["matcher"] = "*"
        hooks[event] = [group]
    hooks["SessionStart"] = [{"hooks": [capture("SessionStart")]}]
    hooks["UserPromptSubmit"][0]["hooks"].append({
        # The variable in the path: a URL stays valid whether or not it is substituted.
        "type": "http", "url": f"{url}/hook/cc-urlenv/${{PROBE_TAG}}", "timeout": HTTP_TIMEOUT_S,
        "headers": {"X-Probe-Tag": "${PROBE_TAG}"}, "allowedEnvVars": ["PROBE_TAG"],
    })
    mcp_input = {
        "probe_id": "cc-mcp", "hook_event_name": "${hook_event_name}", "session_id": "${session_id}",
        "tool_name": "${tool_name}", "tool_use_id": "${tool_use_id}", "tool_input": "${tool_input}",
        "transcript_path": "${transcript_path}",
    }
    hooks["PreToolUse"] += [
        {"matcher": "Bash", "hooks": [
            http("cc-narrow", **{"if": NARROW_IF}),
            {"type": "http", "url": f"{dead}/hook/cc-down", "timeout": HTTP_TIMEOUT_S, "if": NARROW_IF,
             "onFailure": "block"},
            {"type": "mcp_tool", "server": "probe", "tool": "record_hook", "input": mcp_input,
             "timeout": HTTP_TIMEOUT_S, "onFailure": "continue"},
        ]},
        {"matcher": "Read", "hooks": [
            # No onFailure (the default since 2.1.353), and a field the payload lacks.
            {"type": "mcp_tool", "server": "probe", "tool": "record_hook", "timeout": HTTP_TIMEOUT_S,
             "input": {**mcp_input, "probe_id": "cc-mcp-default", "missing": "${no_such_field}"}},
        ]},
        {"matcher": "mcp__probe__slow_block", "hooks": [http("cc-slow", timeout=SLOW_TIMEOUT_S, onFailure="block")]},
        {"matcher": "mcp__probe__slow_open", "hooks": [http("cc-slow", timeout=SLOW_TIMEOUT_S)]},
    ]
    return {"hooks": hooks}


def cc_optional(port: int) -> dict[str, dict[str, Any]]:
    """settings.local.json variants, one condition each (copied in for one launch)."""
    url = api_url_for(port)
    return {
        # The port itself from a variable: an invalid URL until substituted, so it is kept out
        # of the main settings in case the host rejects the file.
        "port-env": {"hooks": {"UserPromptSubmit": [{"hooks": [{
            "type": "http", "url": url.rsplit(":", 1)[0] + ":${PROBE_PORT}/hook/cc-portenv",
            "timeout": HTTP_TIMEOUT_S, "allowedEnvVars": ["PROBE_PORT"],
        }]}]}},
        "sandbox-closed": {"sandbox": {"enabled": True}},
        "sandbox-open": {"sandbox": {"enabled": True, "network": {"allowedDomains": [API_HOST]}}},
    }


def setup_cc(root: Path, port: int) -> Path:
    install_bin(root)
    project = root / "cc"
    _write_json(project / ".claude" / "settings.json", cc_settings(root, port, free_port()))
    _write_json(project / ".mcp.json", {"mcpServers": {"probe": {"type": "http", "url": f"{api_url_for(port)}/mcp"}}})
    for name, settings in cc_optional(port).items():
        _write_json(project / "optional" / f"{name}.json", settings)
    return project


# -- Codex -----------------------------------------------------------------------------


def codex_hooks(root: Path, *, bump: bool = False) -> dict[str, Any]:
    """Per event: a capture, an mcp_tool of the fields that surely exist, and one of every documented field."""
    hooks: dict[str, list[dict[str, Any]]] = {}
    for event, fields in CODEX_EVENT_FIELDS.items():
        safe = ("session_id", "hook_event_name", "cwd", *_marker_fields(event))
        group: dict[str, Any] = {"hooks": [
            {"type": "command", "command": capture_command(root, "codex-cmd", event), "timeout": 10},
            {"type": "mcp_tool", "server": "probe", "tool": "record_hook", "timeout": 10,
             "input": codex_template("codex-safe", safe)},
            {"type": "mcp_tool", "server": "probe", "tool": "record_hook", "timeout": 10,
             "input": codex_template("codex-full", fields)},
        ]}
        if event in ("PreToolUse", "PostToolUse"):
            group["matcher"] = "*"
        hooks[event] = [group]
    if bump:
        # One changed definition: which hooks ask for review again, and with what words.
        hooks["Stop"][0]["hooks"][0]["statusMessage"] = "probe: changed definition"
    return {"hooks": hooks}


def _marker_fields(event: str) -> tuple[str, ...]:
    return {"UserPromptSubmit": ("prompt",), "PreToolUse": ("tool_input",), "PostToolUse": ("tool_input",)}.get(
        event, ())


def codex_config(port: int, model: str | None) -> str:
    lines = [f'model = "{model}"'] if model else []
    lines += ["", "[mcp_servers.probe]", f'url = "{api_url_for(port)}/mcp"', "startup_timeout_sec = 10", ""]
    return "\n".join(lines)


def setup_codex(root: Path, port: int, *, model: str | None = None, bump: bool = False,
                force: bool = False) -> tuple[Path, Path]:
    """The project folder and Codex home. Rerunning keeps config.toml (Codex keeps hook trust there).

    ``model``: the model to talk to; none leaves Codex's default.
    """
    install_bin(root)
    project, home = root / "codex", root / "codex-home"
    project.mkdir(parents=True, exist_ok=True)
    config = home / "config.toml"
    if force or not config.exists():
        home.mkdir(parents=True, exist_ok=True)
        config.write_text(codex_config(port, model), encoding="utf-8")
    _write_json(home / "hooks.json", codex_hooks(root, bump=bump))
    return project, home
