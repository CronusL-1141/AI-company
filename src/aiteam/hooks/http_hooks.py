#!/usr/bin/env python3
"""The Claude Code hooks that start no process: what is registered, and what keeps them from arriving.

Claude Code POSTs the raw payload of these events to the local service
(``aiteam.api.cc_hook_adapter``) and reads the hook's output from the answer.
Whoever writes a registration (install.py, the plugin's self-heal, the desktop
app) takes the entries from here, and ``hook_versions.merge_registration`` tells
them apart from the user's by ``is_ours``.

They are registered in settings.json only, never in the plugin's own hooks.json:

* Claude Code does not expand variables in a hook's URL, so the address is known
  only on the machine;
* a version without http hooks can refuse the whole file that names one;
* the same http hook in settings.json and in a plugin runs twice.

An entry says nothing about failure: Claude Code then lets the tool go on, and
versions before 2.1.295 do not know the field that says otherwise.

Standard library only: the installers and the self-heal load this file by path.
"""

import json
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from urllib.parse import urlsplit

PATH = "/api/hooks/cc"
MIN_CC_VERSION = (2, 1, 63)  # the first release with http hooks
MIN_CC_VERSION_TEXT = ".".join(map(str, MIN_CC_VERSION))

# (event, matcher, timeout in seconds); matcher "" means no matcher key. Everything but a
# session's start is here; that stays a process (install.PROCESS_HOOKS). The desktop app tells
# a timeout the user chose from a released one by this table and install.HOOK_SURFACE
# (claude_chain._released_timeouts): one changed here must stay known there.
HTTP_HOOKS: tuple[tuple[str, str, int], ...] = (
    ("UserPromptSubmit", "", 10),  # its answer carries text into the turn, as the next one's does
    ("SubagentStart", "", 10),
    ("SubagentStop", "", 5),
    # The guards answer here (aiteam.api.cc_tool_guard), and their time limit is counted from
    # this one: enough for git to look a teardown over on a machine under heavy load.
    ("PreToolUse", "*", 10),
    ("PostToolUse", "*", 5),
    # A failed or interrupted tool call gets this instead of PostToolUse.
    ("PostToolUseFailure", "*", 5),
    ("TaskCreated", "", 5),
    ("TaskCompleted", "", 5),
    ("TeammateIdle", "", 5),
    ("SessionEnd", "", 5),
    ("Stop", "", 5),
    ("PermissionDenied", "", 5),
    ("PreCompact", "", 5),
    ("PostCompact", "", 5),
    # WorktreeCreate is not observed: registering it replaces the host's own git step.
    ("WorktreeRemove", "", 5),
)
# The script that forwarded these events before; every OS release recognizes its command.
REPLACED_SCRIPT = "send_event.py"
# The other processes these events ran before. A plugin's hooks of an older release stand
# down only for scripts they find named in settings.json, so an entry names them all.
_ALSO_REPLACED: dict[str, tuple[str, ...]] = {
    "UserPromptSubmit": ("context_tracker.py", "channel_unread.py", "agent_watermark.py"),
    "SubagentStart": ("inject_subagent_context.py",),
    "PreToolUse": ("workflow_reminder.py",),
    "PostToolUse": ("agent_watermark.py", "deep_review_link.py"),
    "PermissionDenied": ("permission_denied_recovery.py",),
    "PreCompact": ("pre_compact_save.py",),
    "PostCompact": ("pre_compact_save.py",),
}

# Why these hooks do not arrive, as the user reads it: the installers print it, and the
# session-start notice (services/notices/catalog.py) shows the same sentence.
REASON_SANDBOX = "sandbox"
REASON_ALLOWLIST = "allowlist"
REASON_OLD_CC = "old_cc"
REASON_OLD_CC_PLUGIN = "old_cc_plugin"
REASON_OLD_CC_DESKTOP = "old_cc_desktop"
REASON_ADDRESS = "address"
# By the ``kind`` of the install: who registers them once Claude Code is updated differs.
_OLD_CC = {"source": REASON_OLD_CC, "plugin": REASON_OLD_CC_PLUGIN, "package": REASON_OLD_CC_DESKTOP}
USER_LINES: dict[str, dict[str, str]] = {
    REASON_SANDBOX: {
        "zh": "Claude Code 的沙箱拦住了 OS。在 settings.json 的 sandbox.network.allowedDomains 里加上 "
              "\"{host}\"，重开会话后恢复",
        "en": "Claude Code's sandbox is blocking OS. Add \"{host}\" to sandbox.network.allowedDomains in "
              "settings.json, then reopen the session",
    },
    REASON_ALLOWLIST: {
        "zh": "Claude Code 的 allowedHttpHookUrls 名单拦住了 OS。把 OS 的本机地址（{host}，任意端口）加进名单，"
              "重开会话后恢复",
        "en": "Claude Code's allowedHttpHookUrls list is blocking OS. Add the OS address ({host}, any port) to it, "
              "then reopen the session",
    },
    REASON_OLD_CC: {
        "zh": f"安装时 Claude Code 是 {{version}}，低于 {MIN_CC_VERSION_TEXT}，OS 的记录、守卫与提示都没有生效。"
              "升级 Claude Code 后重新运行 OS 安装",
        "en": f"OS records, guards and hints are off: Claude Code was {{version}}, below {MIN_CC_VERSION_TEXT}, "
              "at install. Update it, then rerun the OS installer",
    },
    REASON_OLD_CC_PLUGIN: {
        "zh": f"Claude Code 是 {{version}}，低于 {MIN_CC_VERSION_TEXT}，OS 的记录、守卫与提示都没有生效。"
              "升级 Claude Code 后重开会话",
        "en": f"OS records, guards and hints are off: Claude Code is {{version}}, below {MIN_CC_VERSION_TEXT}. "
              "Update it, then reopen the session",
    },
    REASON_OLD_CC_DESKTOP: {
        "zh": f"接入时 Claude Code 是 {{version}}，低于 {MIN_CC_VERSION_TEXT}，OS 的记录、守卫与提示都没有生效。"
              "升级 Claude Code 后运行 aiteam-app desktop repair",
        "en": f"OS records, guards and hints are off: Claude Code was {{version}}, below {MIN_CC_VERSION_TEXT}, "
              "when connected. Update it, then run aiteam-app desktop repair",
    },
    REASON_ADDRESS: {
        "zh": "Claude Code 还在向 OS 服务以前的地址投递，OS 的记录、守卫与提示都没有生效。"
              "重新运行 OS 安装，重开会话后恢复",
        "en": "OS records, guards and hints are off: Claude Code posts to the OS service's old address. "
              "Rerun the OS installer, then reopen the session",
    },
}


def replaced(event: str) -> str:
    """The arguments of the command an http hook carries: its event, then the other scripts it replaced."""
    return " ".join((event, *_ALSO_REPLACED.get(event, ())))


def entries(api_url: str, command: Callable[[str, str], str]) -> list[tuple[str, str, list[dict]]]:
    """The registration of every http hook: (event, matcher, [handler]).

    ``command(script, arg)`` spells a process hook. Each entry carries the command it
    replaced; Claude Code ignores the key on an http hook. Installers up to v1.19.0 know
    their entries by ``command`` alone, by the first script in it: without it, going back
    to such a release would leave these behind, posting to a service that has no such route.
    """
    return [(event, matcher, [{"type": "http", "url": api_url.rstrip("/") + PATH, "timeout": timeout,
                               "command": command(REPLACED_SCRIPT, replaced(event))}])
            for event, matcher, timeout in HTTP_HOOKS]


def is_ours(handler: object) -> bool:
    """Whether a hook entry is one of these, whatever address it was written with."""
    if not isinstance(handler, dict) or handler.get("type") != "http" or not isinstance(handler.get("url"), str):
        return False
    try:
        return urlsplit(handler["url"]).path == PATH
    except ValueError:
        return False


def _handlers(settings: object) -> Iterator[tuple[str, dict]]:
    """(event, handler) of every hook a settings.json or a plugin manifest registers."""
    hooks = settings.get("hooks") if isinstance(settings, dict) else None
    for event, groups in (hooks.items() if isinstance(hooks, dict) else ()):
        for group in groups if isinstance(groups, list) else ():
            if isinstance(group, dict) and isinstance(group.get("hooks"), list):
                yield from ((event, handler) for handler in group["hooks"] if isinstance(handler, dict))


def registered_urls(settings: object) -> set[str]:
    """The addresses a settings.json (or a plugin manifest) posts these events to; empty without any."""
    return {handler["url"] for _event, handler in _handlers(settings) if is_ours(handler)}


# ---------------------------------------------------------------------------
# What keeps them from arriving
# ---------------------------------------------------------------------------


def cc_version(executable: str | None = None) -> str:
    """The version of ``executable``, by default the ``claude`` on PATH ("2.1.355"); "" when there is none or
    it does not say."""
    executable = executable or shutil.which("claude")
    if executable is None:
        return ""
    try:
        answer = subprocess.run([executable, "--version"], capture_output=True, text=True, timeout=10,
                                stdin=subprocess.DEVNULL, encoding="utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError) as exc:
        sys.stderr.write(f"[AI Team OS] claude --version did not answer: {exc}\n")
        return ""
    found = re.search(r"\d+\.\d+\.\d+", answer.stdout)
    return found.group(0) if found else ""


def too_old(version: str) -> bool:
    """Whether this Claude Code has no http hooks. An unknown version ("") counts as current."""
    return bool(version) and tuple(int(part) for part in version.split(".")) < MIN_CC_VERSION


def _managed_folder() -> Path:
    if sys.platform == "darwin":
        return Path("/Library/Application Support/ClaudeCode")
    return Path(r"C:\Program Files\ClaudeCode" if sys.platform == "win32" else "/etc/claude-code")


def read_settings(path: Path) -> dict:
    """A settings file as an object; {} when missing or unusable, as Claude Code itself takes it."""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def settings_layers(config: Path, project: Path | None = None, *, managed: Path | None = None) -> list[dict]:
    """The settings files a session reads, highest precedence first: managed, local, project, user."""
    managed = managed or _managed_folder()
    folders = [] if project is None else [project / ".claude" / "settings.local.json",
                                          project / ".claude" / "settings.json"]
    paths = [managed / "managed-settings.json", *sorted((managed / "managed-settings.d").glob("*.json")),
             *folders, config / "settings.json"]
    return [read_settings(path) for path in paths]


def _at(settings: dict, *keys: str) -> object:
    value: object = settings
    for key in keys:
        value = value.get(key) if isinstance(value, dict) else None
    return value


def _merged(layers: list[dict], *keys: str) -> list[str] | None:
    """A list setting, merged across the layers as Claude Code merges it; None when no layer sets it."""
    lists = [value for layer in layers if isinstance(value := _at(layer, *keys), list)]
    return [item for value in lists for item in value if isinstance(item, str)] if lists else None


def _sandboxed(layers: list[dict]) -> bool:
    """The Bash sandbox is on, and Claude Code itself filters its network (the user's own proxy does not)."""
    chosen = next((value for layer in layers if isinstance(value := _at(layer, "sandbox", "enabled"), bool)), False)
    return chosen and not any(_at(layer, "sandbox", "network", "httpProxyPort") for layer in layers)


def _domain_rule(rule: str) -> str:
    found = re.fullmatch(r"WebFetch\(domain:(.+)\)", rule.strip())
    return found.group(1) if found else ""


def _allows(domain: str, host: str, port: int | None) -> bool:
    return domain.strip().lower() in ("*", host, f"{host}:{port}")


def blocked_by(layers: list[dict], url: str) -> str:
    """Which setting keeps Claude Code from posting to ``url``: a REASON_ value, or "" for none.

    With the sandbox on, http hooks go through its network filter: the host must be in
    ``sandbox.network.allowedDomains`` or in an allowed ``WebFetch(domain:...)`` rule, in
    any settings file. ``allowedHttpHookUrls`` applies as soon as one file sets it.
    """
    parts = urlsplit(url)
    host, port = (parts.hostname or "").lower(), parts.port
    patterns = _merged(layers, "allowedHttpHookUrls")
    if patterns is not None and not any(
            re.fullmatch(".*".join(map(re.escape, pattern.split("*"))), url, re.IGNORECASE) for pattern in patterns):
        return REASON_ALLOWLIST
    if not _sandboxed(layers):
        return ""
    allowed = [*(_merged(layers, "sandbox", "network", "allowedDomains") or ()),
               *map(_domain_rule, _merged(layers, "permissions", "allow") or ())]
    return "" if any(_allows(domain, host, port) for domain in allowed) else REASON_SANDBOX


def left_out(settings: dict, version: str, kind: str) -> str:
    """The REASON_ an install of ``kind`` registered none of these for, Claude Code being at ``version``; else "".

    Processes still registered for the events, as releases up to v1.19.0 do, deliver them
    on any version.
    """
    posted = {event for event, _matcher, _timeout in HTTP_HOOKS}
    forwarded = any(event in posted and REPLACED_SCRIPT in str(handler.get("command"))
                    for event, handler in _handlers(settings))
    return _OLD_CC.get(kind, REASON_OLD_CC) if too_old(version) and not forwarded else ""


def undelivered(settings: dict, config: Path, version: str, kind: str = "source") -> dict[str, str]:
    """Why sessions of ``config`` will not post these events, by language; {} when they will.

    For whoever has just written ``settings`` there (an install of ``kind``), with Claude
    Code at ``version``. Only what every session of the folder reads counts; a project's own
    settings are the session-start notice's to judge.
    """
    urls = registered_urls(settings)
    if not urls:
        reason = left_out(settings, version, kind)
    else:
        reason = next(filter(None, (blocked_by(settings_layers(config), url) for url in urls)), "")
    host = next((urlsplit(url).hostname for url in urls), "")
    return {language: line.format(host=host, version=version)
            for language, line in USER_LINES.get(reason, {}).items()}
