"""Whether Codex can call the service itself at its hook events here, and what to tell the user when not.

What a call needs: every Codex that reads this hooks.json knows such a handler, Codex reaches the
service over HTTP, the user's own tool lists let the call through, and the service answers it: the one
that runs, and the one that starts next, which the installers ask the runtime about. Each question
returns what stands in the way, or None. The registration is changed only when nothing does;
``explain`` is the line the user reads otherwise.

Standard library only, and no name or path of its own: the installers pass the version, the tool and
the file they mean. Codex's state database is opened for reading only; one that cannot be read leaves
the question open, which is not the same as Codex never having been used.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from http.client import HTTPException
from pathlib import Path
from typing import NamedTuple
from urllib.error import HTTPError, URLError

# The field of /api/mcp/http-readiness that names the tool the service answers hook events by.
READINESS_FIELD = "hook_tool"

OLD_CODEX = "old_codex"            # only versions below the minimum lately
MIXED_CODEX = "mixed_codex"        # one below it, beside one that is not
UNKNOWN_CODEX = "unknown_codex"    # its record of sessions cannot be read
NO_HTTP_MCP = "no_http_mcp"
UNSUPPORTED_SYSTEM = "unsupported_system"
KEPT_CONNECTION = "kept_connection"  # the installation leaves the MCP entry it found as it is
TOOL_NOT_ENABLED = "tool_not_enabled"
TOOL_DISABLED = "tool_disabled"
OLD_SERVICE = "old_service"
OTHER_INSTALLATION = "other_installation"          # one older than the calls starts the service next
UNSETTLED_INSTALLATION = "unsettled_installation"  # which one does cannot be told
SILENT_SERVICE = "silent_service"

# An older Codex not opened for this long does not hold the change up.
RECENT_DAYS = 30
# Days of new sessions after the older one's last, on which it counts as given up.
SETTLED_DAYS = 3
_SERVICE_TIMEOUT_S = 3.0
_VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)(-.+)?")


class Blocker(NamedTuple):
    reason: str
    version: str = ""    # the Codex that is too old
    newer: str = ""      # the one used beside it
    last_used: str = ""  # local date of the older one's last session
    path: str = ""       # the file that could not be read
    detail: str = ""     # what the line quotes: the command to run, or the error


def codex_versions(state_db: Path, minimum: str, now: float) -> Blocker | None:
    """Whether the Codex versions that opened sessions here lately are all ``minimum`` or later.

    ``now``: seconds since the epoch. A user who upgraded has opened a session with the new version
    after the last old one. Where the old one came back after the new one, both are in use, and the
    old one counts as given up after sessions of the new one on ``SETTLED_DAYS`` different days.
    """
    try:
        sessions = _sessions(state_db)
    except (sqlite3.Error, OSError):
        return Blocker(UNKNOWN_CODEX, path=str(state_db))
    needed = _comparable(minimum)
    known = [(opened, version, _comparable(version) >= needed) for version, opened in sessions
             if _VERSION.fullmatch(version)]
    old = max((session for session in known if not session[2]), default=None)
    if old is None or old[0] < now - RECENT_DAYS * 86400:
        return None
    new = sorted(session for session in known if session[2])
    if not new:
        return Blocker(OLD_CODEX, version=old[1])
    if new[0][0] > old[0]:
        return None
    if len({_local_day(opened) for opened, _version, _new in new if opened > old[0]}) >= SETTLED_DAYS:
        return None
    return Blocker(MIXED_CODEX, version=old[1], newer=new[-1][1], last_used=_local_day(old[0]))


def _sessions(state_db: Path) -> list[tuple[str, int]]:
    """(version, when it was opened) of every session; none when Codex was never used here."""
    if not state_db.exists():
        return []
    # A quiet file is read as it is: opening it any other way would create Codex's sidecar files.
    quiet = not state_db.with_name(state_db.name + "-wal").exists()
    uri = f"{state_db.as_uri()}?mode=ro{'&immutable=1' if quiet else ''}"
    with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
        return db.execute("SELECT coalesce(cli_version, ''), created_at FROM threads"
                          " WHERE typeof(created_at) = 'integer'").fetchall()


def _comparable(version: str) -> tuple[int, int, int, bool]:
    """A pre-release comes before the release it is named after."""
    major, minor, patch, pre = _VERSION.fullmatch(version).groups()
    return int(major), int(minor), int(patch), pre is None


def _local_day(seconds: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(seconds))


def connection(server: dict, tool: str, *, http_supported: bool) -> Blocker | None:
    """Whether the server entry of config.toml lets Codex call ``tool`` over HTTP."""
    if not http_supported:
        return Blocker(UNSUPPORTED_SYSTEM)
    if not server.get("url") or "command" in server or server.get("enabled") is False:
        return Blocker(NO_HTTP_MCP)
    if server.get("enabled_tools") is not None and tool not in server["enabled_tools"]:
        return Blocker(TOOL_NOT_ENABLED)
    if tool in (server.get("disabled_tools") or ()):
        return Blocker(TOOL_DISABLED)
    return None


def service(url: str, tool: str, open_url: Callable) -> Blocker | None:
    """Whether the service at ``url`` answers ``tool``. One that is not running has nothing against it.

    ``open_url``: how a request reaches this machine's API (hook_core.open_api).
    """
    try:
        with open_url(url + "/api/mcp/http-readiness", timeout=_SERVICE_TIMEOUT_S) as response:
            answer = json.loads(response.read(64 * 1024))
    except HTTPError as error:
        error.close()
        return Blocker(SILENT_SERVICE if error.code >= 500 else OLD_SERVICE)
    except URLError as error:
        return None if isinstance(error.reason, ConnectionRefusedError) else Blocker(SILENT_SERVICE)
    except (OSError, ValueError, HTTPException):
        return Blocker(SILENT_SERVICE)
    known = isinstance(answer, dict) and answer.get(READINESS_FIELD) == tool
    return None if known else Blocker(OLD_SERVICE)


_LINES = {
    OLD_CODEX: (
        "检测到 Codex {version}，OS 的 hook 需要 {minimum} 或更高。这次没有改 hook 注册。"
        "请升级 Codex，用新版开一次会话，再运行一次更新。",
        "Found Codex {version}. OS hooks need {minimum} or later, so the hook registration was left as it is. "
        "Upgrade Codex, open one session with the new version, then run the update again."),
    MIXED_CODEX: (
        "检测到两个版本的 Codex 在共用这份 hook 配置：{newer} 和 {version}，{version} 最后一次开会话是 {last_used}。"
        "{version} 读不懂新的 hook 注册（需要 {minimum} 或更高），这次没有改。请先停用或升级 {version}，"
        "之后用新版在 {settled} 个不同的日子开过会话，再运行一次更新。",
        "Two versions of Codex share this hook configuration: {newer} and {version}, whose last session was opened "
        "on {last_used}. {version} cannot read the new hook registration (it needs {minimum} or later), so nothing "
        "was changed. Stop using {version} or upgrade it, open sessions with the new version on {settled} different "
        "days, then run the update again."),
    UNKNOWN_CODEX: (
        "读不出 Codex 的会话记录（{path}），不知道这里用过哪些版本的 Codex。这次没有改 hook 注册。"
        "请核对这个文件能不能打开，再运行一次更新。",
        "Codex's record of sessions ({path}) could not be read, so the versions used here are unknown and the hook "
        "registration was left as it is. Check that the file can be opened, then run the update again."),
    NO_HTTP_MCP: (
        "这份 Codex 配置没有通过 HTTP 接上本机 OS 的 MCP，hook 只能照旧每次起进程。这次没有改 hook 注册，记录照常。"
        "想换成不起进程的做法，请先把 OS 的 MCP 接成 HTTP，再运行一次更新。",
        "This Codex configuration does not reach the OS MCP server on this machine over HTTP, so hooks keep "
        "starting a process each. The hook registration was left as it is and recording goes on. To change that, "
        "connect the OS MCP server over HTTP, then run the update again."),
    UNSUPPORTED_SYSTEM: (
        "OS 在这个系统上还不能通过 HTTP 接上 Codex，hook 照旧每次起进程，记录照常。不用做什么。",
        "OS cannot connect to Codex over HTTP on this system yet, so hooks keep starting a process each and "
        "recording goes on. Nothing to do."),
    KEPT_CONNECTION: (
        "这次只更新 hook，没有动已有的 MCP 连接，所以 hook 照旧每次起进程，记录照常。想换成不起进程的做法，"
        "要让这份安装一并管理 MCP 连接：源码安装加上 --no-hooks-only 再更新一次，桌面版不带 --hooks-only 再接入一次。",
        "Only the hooks were updated and the existing MCP connection was left alone, so hooks keep starting a "
        "process each and recording goes on. To change that, let this installation manage the MCP connection too: "
        "from a checkout, update once more with --no-hooks-only; with the desktop app, connect once more without "
        "--hooks-only."),
    TOOL_NOT_ENABLED: (
        "你在 config.toml 里给 OS 的 MCP 设了 enabled_tools，里面没有 {tool}，Codex 的 hook 用不了它。"
        "这次没有改你的名单，也没有改 hook 注册。请把 {tool} 加进 enabled_tools，再运行一次更新。",
        "Your config.toml sets enabled_tools for the OS MCP server without {tool}, which Codex's hooks need. "
        "Your list and the hook registration were left as they are. Add {tool} to enabled_tools, then run the "
        "update again."),
    TOOL_DISABLED: (
        "你在 config.toml 里给 OS 的 MCP 设了 disabled_tools，里面有 {tool}，Codex 的 hook 用不了它。"
        "这次没有改你的名单，也没有改 hook 注册。请把 {tool} 从 disabled_tools 里去掉，再运行一次更新。",
        "Your config.toml sets disabled_tools for the OS MCP server with {tool} in it, which Codex's hooks need. "
        "Your list and the hook registration were left as they are. Remove {tool} from disabled_tools, then run "
        "the update again."),
    OLD_SERVICE: (
        "正在运行的 AI Team OS 服务还是旧版，答不了新的 hook 注册。这次只更新了文件，没有改 hook 注册。"
        "请先重启 AI Team OS 服务，再运行一次更新。",
        "The AI Team OS service that is running is still the old version and cannot answer the new hook "
        "registration. Only the files were updated. Restart the AI Team OS service, then run the update again."),
    OTHER_INSTALLATION: (
        "下次启动 AI Team OS 服务的是另一份安装，它答不了新的 hook 注册（运行 aiteam service status 能看到启动来源）。"
        "这次只更新了文件，没有改 hook 注册。请先更新那份安装，或者运行 {detail} 改由这份安装提供服务，"
        "再运行一次更新。",
        "Another installation starts the AI Team OS service next, and it cannot answer the new hook registration "
        "(aiteam service status shows which one). Only the files were updated. Update that installation, or run "
        "{detail} to have this one provide the service, then run the update again."),
    UNSETTLED_INSTALLATION: (
        "定不下来下次由哪份安装启动 AI Team OS 服务（{detail}）。这次只更新了文件，没有改 hook 注册。"
        "请先处理好括号里的问题，再运行一次更新。",
        "Which installation starts the AI Team OS service next could not be told ({detail}). Only the files were "
        "updated. Settle that first, then run the update again."),
    SILENT_SERVICE: (
        "AI Team OS 服务在运行，但没有回答它能不能接新的 hook 注册。这次只更新了文件，没有改 hook 注册。"
        "请等它空下来或重启它，再运行一次更新。",
        "The AI Team OS service is running but did not say whether it can answer the new hook registration. Only "
        "the files were updated. Wait until it is idle or restart it, then run the update again."),
}


def explain(blocker: Blocker, *, minimum: str, tool: str) -> tuple[str, str]:
    """What stands in the way and what to do about it, in Chinese and in English."""
    data = {**blocker._asdict(), "minimum": minimum, "tool": tool, "settled": SETTLED_DAYS}
    chinese, english = _LINES[blocker.reason]
    return chinese.format(**data), english.format(**data)
