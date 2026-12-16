"""Select and invoke a window backend for an explicit session launch."""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import json
import os
import sys
from pathlib import Path
from typing import Any

from aiteam import executables
from aiteam.text_safety import clean_text
from aiteam.types import LaunchMethod, LaunchOutcome, SessionLaunch

from .files import write_orca_script, write_script
from .host_lookup import find_posix_host
from .launch_script import manual_command, orca_command, orca_script, terminal_script

_PROBE_TIMEOUT = 10
_OPEN_TIMEOUT = 12
_REAP_TIMEOUT = 1
_TOTAL_TIMEOUT = 20
_STDERR_MAX_CHARS = 200
_WINDOW_ENV_NAMES = frozenset({"HOME", "USER", "LOGNAME", "SHELL", "LANG", "TMPDIR"})


def _window_env() -> dict[str, str]:
    env = {name: value for name, value in os.environ.items()
           if name in _WINDOW_ENV_NAMES or name.startswith("LC_")}
    directories = ["/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    directories.extend(map(os.path.expanduser, executables.PATH_EXTRA_DIRS))
    env["PATH"] = os.pathsep.join(directory for directory in directories if os.path.isabs(directory))
    return env


def _find_orca() -> Path | None:
    return executables.find("orca", candidates=executables.orca_candidates())


def _find_open() -> Path | None:
    path = Path("/usr/bin/open")
    return path if executables.is_executable(path) else None


def _login_shell() -> str:
    import pwd

    try:
        return Path(pwd.getpwuid(os.getuid()).pw_shell).name
    except KeyError:
        return ""


def _has_graphical_session() -> bool:
    # AuthSession.h: ask about the calling security session's graphics access.
    framework = "/System/Library/Frameworks/Security.framework/Security"
    caller_security_session = ctypes.c_uint32(-1)
    session_has_graphic_access = 0x0010
    attributes = ctypes.c_uint32()
    try:
        get_info = ctypes.CDLL(framework).SessionGetInfo
    except (OSError, AttributeError):
        return False
    get_info.argtypes = [ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    get_info.restype = ctypes.c_int32
    status = get_info(caller_security_session, None, ctypes.byref(attributes))
    return status == 0 and bool(attributes.value & session_has_graphic_access)


async def _run(argv: list[str | Path], timeout: float) -> tuple[int, bytes, bytes]:
    process = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=_window_env(),
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except BaseException as error:
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
        # The event loop already watches the child. On cancellation, avoid
        # waiting again beyond the enclosing launch or probe deadline.
        if isinstance(error, TimeoutError):
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(process.communicate(), timeout=_REAP_TIMEOUT)
        raise
    assert process.returncode is not None
    return process.returncode, stdout, stderr


def _json_object(raw: bytes) -> dict[str, Any]:
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _orca_result(output: dict[str, Any]) -> dict[str, Any]:
    result = output.get("result")
    return result if output.get("ok") is True and isinstance(result, dict) else {}


def _orca_create_outcome(output: dict[str, Any]) -> LaunchOutcome:
    result = output.get("result")
    if output.get("ok") is not True:
        field = "ok"
    elif not isinstance(result, dict):
        field = "result"
    else:
        terminal = result.get("terminal")
        # Orca 1.4.293 nests the terminal. Older receipts put its fields in result.
        for receipt in (terminal, result):
            if not isinstance(receipt, dict):
                continue
            handle = receipt.get("handle")
            if not isinstance(handle, str) or not handle.strip():
                continue
            detail = {"handle": handle}
            tab_id, surface = receipt.get("tabId"), receipt.get("surface")
            if isinstance(tab_id, str) and tab_id.strip():
                detail["tabId"] = tab_id
            if surface in ("visible", "background"):
                detail["surface"] = surface
            return LaunchOutcome(status="opened", actual_where="orca", detail=detail)

        if isinstance(terminal, dict):
            field = "result.terminal.handle"
        else:
            field = "result.terminal" if "terminal" in result else "result.handle"
    return LaunchOutcome(status="unknown", actual_where="orca", reason="orca_reply_invalid",
                         detail={"reply_field": field})


async def _orca_running(orca: Path) -> bool:
    try:
        code, stdout, _ = await _run([orca, "status", "--json"], _PROBE_TIMEOUT)
    except TimeoutError:
        raise
    except OSError:
        return False
    result = _orca_result(_json_object(stdout))
    app, runtime = result.get("app"), result.get("runtime")
    return (
        code == 0
        and isinstance(app, dict) and app.get("running") is True
        and isinstance(runtime, dict) and runtime.get("reachable") is True
    )


def _registered_project(cwd: str, repos: list[Any]) -> tuple[Path, bool] | None:
    target = Path(cwd)
    matches = []
    for repo in repos:
        path = repo.get("path") if isinstance(repo, dict) else None
        if not isinstance(path, str) or not Path(path).is_absolute():
            continue
        registered = Path(path)
        try:
            root = registered.resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if target.is_relative_to(root):
            matches.append((root, registered))
    if not matches:
        return None
    resolved, registered = max(matches, key=lambda match: len(match[0].parts))
    return registered, target != resolved


def _orca_paths_safe(row: SessionLaunch, folder: Path) -> bool:
    # Orca types this line into a terminal. Keep control characters out of the
    # line and leave paths that need additional quoting for the terminal script.
    return all(
        ord(char) >= 32 and not 127 <= ord(char) <= 159 and char not in "'\\"
        for value in (row.cwd, row.account_dir, str(folder / "prompt.txt"))
        for char in value
    )


def _open_error(method: LaunchMethod, *, stderr: bytes = b"") -> LaunchOutcome:
    excerpt = clean_text(stderr[:4 * _STDERR_MAX_CHARS].decode("utf-8", "replace"))[:_STDERR_MAX_CHARS]
    return LaunchOutcome(status="failed", actual_where=method, reason="open_failed",
                         detail={"stderr": excerpt} if excerpt else {})


def _open_timeout(method: LaunchMethod | None = None) -> LaunchOutcome:
    return LaunchOutcome(status="unknown", actual_where=method, reason="open_timeout")


async def _probe_orca(orca: Path, row: SessionLaunch, folder: Path) -> tuple[Path, bool] | str:
    if not await _orca_running(orca):
        return "orca_not_running"
    try:
        code, stdout, _ = await _run([orca, "repo", "list", "--json"], _PROBE_TIMEOUT)
    except TimeoutError:
        raise
    except OSError:
        return "orca_repo_unavailable"
    repos = _orca_result(_json_object(stdout)).get("repos")
    if code != 0 or not isinstance(repos, list):
        return "orca_repo_unavailable"
    matched = await asyncio.to_thread(_registered_project, row.cwd, repos)
    if matched is None:
        return "orca_dir_unregistered"
    if await asyncio.to_thread(_login_shell) not in {"bash", "zsh"}:
        return "shell_unsupported"
    if not _orca_paths_safe(row, folder):
        return "path_unquotable"
    return matched


async def _open_orca(row: SessionLaunch, folder: Path, *, focus: bool) -> LaunchOutcome | str:
    if sys.platform != "darwin":
        return "platform_unsupported"
    try:
        async with asyncio.timeout(_PROBE_TIMEOUT):
            orca = await asyncio.to_thread(_find_orca)
            if orca is None:
                return "orca_missing"
            matched = await _probe_orca(orca, row, folder)
    except TimeoutError:
        # A slow probe gives no basis for silently choosing a different window.
        return LaunchOutcome(status="failed", reason="orca_probe_timeout")

    if isinstance(matched, str):
        return matched

    project, change_dir = matched
    selector = f"path:{project}"
    host_title = "Codex" if row.host == "codex" else "Claude Code"
    title = f"{host_title} {row.id[:8]}"
    if row.host == "codex":
        await asyncio.to_thread(write_orca_script, folder, orca_script(row, folder))
    command = orca_command(row, folder, change_dir=change_dir)
    argv: list[str | Path] = [
        orca, "terminal", "create", "--worktree", selector, "--title", title, "--command", command, "--json",
    ]
    if focus:
        argv.append("--focus")
    try:
        code, stdout, stderr = await _run(argv, _OPEN_TIMEOUT)
    except TimeoutError:
        return _open_timeout("orca")
    except OSError:
        return _open_error("orca")
    output = _json_object(stdout)
    if code != 0 or output.get("ok") is False:
        return _open_error("orca", stderr=stderr)
    return _orca_create_outcome(output)


async def _prepare_script(row: SessionLaunch, folder: Path) -> Path | None:
    try:
        host = await asyncio.to_thread(find_posix_host, row)
    except executables.ExecutableConfigError:
        return None
    if host is None:
        return None
    script = terminal_script(row, folder, host, shared_transport=sys.platform == "darwin")
    return await asyncio.to_thread(write_script, folder, script)


async def _open_terminal(row: SessionLaunch, folder: Path, *, focus: bool) -> LaunchOutcome | str:
    if sys.platform != "darwin":
        return "terminal_unavailable"
    opener = await asyncio.to_thread(_find_open)
    if opener is None or not await asyncio.to_thread(_has_graphical_session):
        return "terminal_unavailable"
    script = await _prepare_script(row, folder)
    if script is None:
        return "host_cli_missing"

    argv: list[str | Path] = [opener, "-a", "Terminal"]
    if not focus:
        argv.append("-g")
    argv.append(str(script))
    try:
        code, _, stderr = await _run(argv, _OPEN_TIMEOUT)
    except TimeoutError:
        return _open_timeout("terminal")
    except OSError:
        return _open_error("terminal")
    if code != 0:
        return _open_error("terminal", stderr=stderr)
    return LaunchOutcome(status="opened", actual_where="terminal")


async def _open_manual(row: SessionLaunch, folder: Path, *, focus: bool) -> LaunchOutcome | str:
    script = await _prepare_script(row, folder)
    if script is None:
        return "host_cli_missing"
    return LaunchOutcome(status="manual", actual_where="manual", detail={"command": manual_command(script)})


async def _choose_window(row: SessionLaunch, folder: Path, *, focus: bool) -> LaunchOutcome:
    backends = {"orca": _open_orca, "terminal": _open_terminal, "manual": _open_manual}
    if row.where != "auto":
        result = await backends[row.where](row, folder, focus=focus)
        return result if isinstance(result, LaunchOutcome) else LaunchOutcome(status="failed", reason=result)

    reasons: dict[str, str] = {}
    for place, backend in backends.items():
        if place == "orca" and sys.platform != "darwin":
            continue
        result = await backend(row, folder, focus=focus)
        if isinstance(result, LaunchOutcome):
            if reasons:
                result.detail["fallback_reason"] = next(iter(reasons.values()))
                if len(reasons) > 1:
                    result.detail["terminal_reason"] = reasons["terminal"]
            return result
        reasons[place] = result
        if result == "host_cli_missing":
            break
    return LaunchOutcome(status="failed", reason=result,
                         detail={"fallback_reason": reasons["orca"]} if "orca" in reasons else {})


async def open_window(row: SessionLaunch, folder: Path, *, focus: bool) -> LaunchOutcome:
    """Open at most one window, or return the command to run in an existing terminal."""
    if sys.platform not in {"darwin", "linux"}:
        return LaunchOutcome(status="failed", reason="platform_unsupported")
    try:
        async with asyncio.timeout(_TOTAL_TIMEOUT):
            return await _choose_window(row, folder, focus=focus)
    except TimeoutError:
        return _open_timeout()


async def availability() -> dict[str, str | None]:
    """Report each backend's machine-level availability without a launch request."""
    from . import desktop_terminal

    if methods := await desktop_terminal.availability():
        return methods
    if sys.platform == "linux":
        return {"orca": "platform_unsupported", "terminal": "terminal_unavailable", "manual": None}
    if sys.platform != "darwin":
        return dict.fromkeys(("orca", "terminal", "manual"), "platform_unsupported")

    orca = await asyncio.to_thread(_find_orca)
    try:
        if orca is None:
            orca_reason = "orca_missing"
        elif not await _orca_running(orca):
            orca_reason = "orca_not_running"
        elif await asyncio.to_thread(_login_shell) not in {"bash", "zsh"}:
            orca_reason = "shell_unsupported"
        else:
            orca_reason = None
    except TimeoutError:
        orca_reason = "orca_probe_timeout"

    opener = await asyncio.to_thread(_find_open)
    terminal_available = opener is not None and await asyncio.to_thread(_has_graphical_session)
    return {"orca": orca_reason, "terminal": None if terminal_available else "terminal_unavailable", "manual": None}
