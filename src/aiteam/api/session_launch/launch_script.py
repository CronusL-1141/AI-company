"""Construct the host command for a login shell or a terminal script."""

from __future__ import annotations

from pathlib import Path

from aiteam.types import SessionLaunch

_PROMPT_ARG = '"${aiteam_launch_prompt%.}"'


def _quote(value: str | Path) -> str:
    """Quote one literal argument for POSIX sh, bash and zsh."""
    return "'" + str(value).replace("'", "'\"'\"'") + "'"


def _host_args(row: SessionLaunch, *, no_daemon: bool = False) -> list[str]:
    args: list[str] = []
    if row.host == "codex":
        if no_daemon:
            args.append("--no-daemon")
        model_flag = "-m"
    else:
        if row.session_id is None:
            raise ValueError("a Claude Code launch requires a session id")
        args.extend(("--session-id", row.session_id))
        model_flag = "--model"
    if row.model.startswith("-"):
        args.append(f"{model_flag}={row.model}")
    elif row.model:
        args.extend((model_flag, row.model))
    return args


def _assignments(row: SessionLaunch) -> list[str]:
    if row.host == "codex":
        values = {"AITEAM_LAUNCH_ID": row.id}
        account_var = "CODEX_HOME"
    else:
        values = {}
        account_var = "CLAUDE_CONFIG_DIR"
    if row.account_dir:
        values[account_var] = row.account_dir
    return [f"{name}={_quote(value)}" for name, value in values.items()]


def _read_prompt(folder: Path) -> str:
    # Command substitution trims trailing newlines. The final dot preserves them
    # until the prompt is expanded as a single argument with the dot removed.
    return f"aiteam_launch_prompt=$(/bin/cat -- {_quote(folder / 'prompt.txt')} && printf '.')"


def orca_command(row: SessionLaunch, folder: Path, *, change_dir: bool) -> str:
    host = "codex" if row.host == "codex" else "claude"
    # A subshell limits the prompt variable's lifetime and retains the login
    # shell's host functions. Executing an external script would lose them.
    invocation = " ".join((*_assignments(row), host, *map(_quote, _host_args(row)), _PROMPT_ARG))
    cwd = f"cd -- {_quote(row.cwd)} && " if change_dir else ""
    return f"({cwd}{_read_prompt(folder)} && {invocation})"


def terminal_script(row: SessionLaunch, folder: Path, host: Path) -> str:
    lines = [
        "#!/bin/sh",
        f"{_read_prompt(folder)} || exit 1",
        f"/bin/rm -f -- {_quote(folder / 'prompt.txt')} {_quote(folder / 'terminal.command')} || exit 1",
        f"/bin/rmdir -- {_quote(folder)} 2>/dev/null || :",
        f"cd -- {_quote(row.cwd)} || exit 1",
        *(f"export {assignment}" for assignment in _assignments(row)),
    ]
    program = _quote(host)
    args = _host_args(row, no_daemon=True)
    invocation = [program]
    if row.host == "codex":
        daemon_flag, *args = args
        lines.extend((
            "set --",
            f"if {program} --help | /usr/bin/grep -E '(^|[[:space:],]){daemon_flag}([[:space:],=]|$)' >/dev/null; then",
            f"    set -- {_quote(daemon_flag)}",
            "fi",
        ))
        invocation.append('"$@"')
    invocation.extend((*map(_quote, args), _PROMPT_ARG))
    lines.append("exec " + " ".join(invocation))
    return "\n".join(lines) + "\n"


def manual_command(script: Path) -> str:
    return f"sh {_quote(script)}"
