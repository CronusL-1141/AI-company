"""Construct the host command for a login shell, terminal script or fixed entry."""

from __future__ import annotations

from pathlib import Path
from textwrap import dedent, indent

from aiteam.types import SessionLaunch

from .codex_transport import codex_launch_socket

_PROMPT_ARG = '"${aiteam_launch_prompt%.}"'
_ENDPOINT_ARG = '"$aiteam_endpoint"'


def _quote(value: str | Path) -> str:
    """Quote one literal argument for POSIX sh, bash and zsh."""
    return "'" + str(value).replace("'", "'\"'\"'") + "'"


def host_arguments(row: SessionLaunch, mode: str = "tui") -> list[str]:
    args: list[str] = []
    if row.host == "codex":
        if mode == "server":
            return ["app-server", "--listen"]
        if mode == "server_help":
            return ["app-server", "--help"]
        if mode == "legacy":
            args.append("--no-daemon")
        if mode == "remote":
            args.extend(("--remote", "-C"))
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


def host_environment(row: SessionLaunch) -> dict[str, str]:
    if row.host == "codex":
        values = {"AITEAM_LAUNCH_ID": row.id}
        account_var = "CODEX_HOME"
    else:
        values = {}
        account_var = "CLAUDE_CONFIG_DIR"
    if row.account_dir:
        values[account_var] = row.account_dir
    return values


def _assignments(row: SessionLaunch) -> list[str]:
    return [f"{name}={_quote(value)}" for name, value in host_environment(row).items()]


def _read_prompt(folder: Path) -> str:
    # Command substitution trims trailing newlines. The final dot preserves them
    # until the prompt is expanded as a single argument with the dot removed.
    return f"aiteam_launch_prompt=$(/bin/cat -- {_quote(folder / 'prompt.txt')} && printf '.')"


def orca_command(row: SessionLaunch, folder: Path, *, change_dir: bool) -> str:
    if row.host == "codex":
        return f". {_quote(folder / 'orca.command')}"
    # A subshell limits the prompt variable's lifetime and retains the login
    # shell's host functions. Executing an external script would lose them.
    invocation = " ".join((*_assignments(row), "claude", *map(_quote, host_arguments(row)), _PROMPT_ARG))
    cwd = f"cd -- {_quote(row.cwd)} && " if change_dir else ""
    return f"({cwd}{_read_prompt(folder)} && {invocation})"


def _consume_prompt(folder: Path, script_name: str, *, error_action: str) -> list[str]:
    return [
        f"{_read_prompt(folder)} || {error_action}",
        f"/bin/rm -f -- {_quote(folder / 'prompt.txt')} {_quote(folder / script_name)} || {error_action}",
        f"/bin/rmdir -- {_quote(folder)} 2>/dev/null || :",
    ]


def _codex_invocations(row: SessionLaunch, program: str, *, orca: bool) -> tuple[str, str, str, str]:
    remote, cd, *model = host_arguments(row, "remote")
    remote_args = (_quote(remote), _ENDPOINT_ARG, _quote(cd), '"$aiteam_cwd"', *map(_quote, model), _PROMPT_ARG)
    daemon, *model = host_arguments(row, "legacy")
    legacy_args = (*map(_quote, model), _PROMPT_ARG)
    if orca:
        # Orca's older wrappers add --no-daemon (some also append -c). The
        # per-invocation switch preserves the wrapper and its selected account.
        remote_call = " ".join(("ORCA_CODEX_ISOLATE=0", program, *remote_args))
        legacy_call = " ".join((program, *legacy_args))
    else:
        remote_call = " ".join((program, *remote_args))
        legacy_call = f'case "$aiteam_help" in (*{daemon}*) set -- {_quote(daemon)};; (*) set --;; esac\n'
        legacy_call += " ".join(("exec", program, '"$@"', *legacy_args))
    server = " ".join((program, *map(_quote, host_arguments(row, "server")), _ENDPOINT_ARG))
    server_help = " ".join((program, *map(_quote, host_arguments(row, "server_help"))))
    return remote_call, legacy_call, server, server_help


def _codex_script(row: SessionLaunch, folder: Path, program: str, *, orca: bool) -> str:
    socket = codex_launch_socket(row.id)
    host = program if orca else '"$aiteam_host"'
    remote, legacy, server, server_help = _codex_invocations(row, host, orca=orca)
    assignments = _assignments(row)
    environment = [part for assignment in assignments
                   for part in (f"local {assignment}", f"export {assignment.split('=', 1)[0]}")]
    host_assignment = () if orca else (f"local aiteam_host={program}",)
    setup = "\n".join(f"    {line}" for line in (
        f"local aiteam_cwd={_quote(row.cwd)}",
        *host_assignment,
        *_consume_prompt(folder, "orca.command" if orca else "terminal.command", error_action="return 1"),
        *environment,
    ))
    startup = dedent("""\
        aiteam_launch_codex() {
            unset -f aiteam_launch_codex
            local aiteam_launch_prompt aiteam_help aiteam_server_help aiteam_attempts
            local aiteam_dir aiteam_socket aiteam_endpoint aiteam_pid aiteam_status=0 aiteam_started=0
        """)
    fallback = indent(legacy, "     ")
    body = dedent(f"""\
            aiteam_socket={_quote(socket)}
            aiteam_dir={_quote(socket.parent)}
            aiteam_endpoint={_quote(f'unix://{socket}')}
            aiteam_help=$(cd -- "$aiteam_cwd" && {host} --help </dev/null 2>/dev/null) || aiteam_help=
            case "$-:$aiteam_help" in
                (*m*:*--remote[[:space:]]*unix://*)
                    aiteam_server_help=$(
                        cd -- "$aiteam_cwd" && {server_help} </dev/null 2>/dev/null
                    ) || aiteam_server_help=
                    ;;
                (*) aiteam_server_help=;;
            esac
            case "$aiteam_server_help" in
                (*--listen[[:space:]]*unix://*)
                    if /bin/mkdir -m 700 -- "$aiteam_dir" 2>/dev/null; then
                        (
                            cd -- "$aiteam_cwd" || exit 1
                            CODEX_INTERNAL_APP_SERVER_REMOTE_CONTROL_DISABLED=1 {server}
                        ) </dev/null >/dev/null 2>&1 &
                        aiteam_pid=$!
                        (
                            trap 'kill -TERM -- "-$aiteam_pid" 2>/dev/null || :' EXIT
                            trap 'exit 129' HUP
                            trap 'exit 130' INT
                            trap 'exit 143' TERM
                            cd -- "$aiteam_cwd" || exit 1
                            aiteam_attempts=0
                            until [ -S "$aiteam_socket" ]; do
                                [ "$aiteam_attempts" -lt 160 ] && kill -0 -- "-$aiteam_pid" 2>/dev/null || exit 0
                                aiteam_attempts=$((aiteam_attempts + 1))
                                /bin/sleep 0.05
                            done
                            # Once the TUI starts, preserve its exit status without reopening.
                            : > "$aiteam_dir/started" || exit 1
                            {remote}
                        ) || aiteam_status=$?
                        aiteam_attempts=0
                        until ! kill -0 -- "-$aiteam_pid" 2>/dev/null; do
                            if [ "$aiteam_attempts" -ge 40 ]; then
                                kill -KILL -- "-$aiteam_pid" 2>/dev/null || :
                                break
                            fi
                            aiteam_attempts=$((aiteam_attempts + 1))
                            /bin/sleep 0.05
                        done
                        wait "$aiteam_pid" 2>/dev/null || :
                        [ ! -f "$aiteam_dir/started" ] || aiteam_started=1
                        /bin/rm -f -- "$aiteam_socket" "$aiteam_dir/started"
                        /bin/rmdir -- "$aiteam_dir"
                        [ "$aiteam_started" -eq 0 ] && [ "$aiteam_status" -eq 0 ] || return "$aiteam_status"
                    elif [ -e "$aiteam_dir" ] || [ -L "$aiteam_dir" ]; then
                        printf '%s\\n' 'This Codex launch endpoint is already in use.' >&2
                        return 1
                    fi
                    ;;
            esac
            (cd -- "$aiteam_cwd" || exit 1
        """)
    # Orca sources this in the login shell, where job control gives the backend
    # wrapper and its children a distinct group. The same applies to Terminal.
    # Only the foreground subshell installs traps, which keeps user traps intact.
    # The finite wait ends before the TUI runs. It never monitors a live window.
    return f"{startup}{setup}\n{indent(body, '    ')}{fallback})\n}}\naiteam_launch_codex\n"


def orca_script(row: SessionLaunch, folder: Path) -> str:
    return _codex_script(row, folder, "codex", orca=True)


def terminal_script(row: SessionLaunch, folder: Path, host: Path, *, shared_transport: bool) -> str:
    if row.host == "codex" and shared_transport:
        return "#!/bin/sh\nset -m 2>/dev/null || :\n" + _codex_script(row, folder, _quote(host), orca=False)
    program = _quote(host)
    lines = [
        "#!/bin/sh",
        *_consume_prompt(folder, "terminal.command", error_action="exit 1"),
        f"cd -- {_quote(row.cwd)} || exit 1",
        *(f"export {assignment}" for assignment in _assignments(row)),
    ]
    invocation = [program]
    if row.host == "codex":
        daemon, *args = host_arguments(row, "legacy")
        lines.extend((
            "set --",
            f"if {program} --help | /usr/bin/grep -E '(^|[[:space:],]){daemon}([[:space:],=]|$)' >/dev/null; then",
            f"    set -- {_quote(daemon)}",
            "fi",
        ))
        invocation.append('"$@"')
    else:
        args = host_arguments(row)
    invocation.extend((*map(_quote, args), _PROMPT_ARG))
    lines.append("exec " + " ".join(invocation))
    return "\n".join(lines) + "\n"


def manual_command(script: Path) -> str:
    return f"sh {_quote(script)}"
