"""Wake push switches and availability (docs/wake-layer-relocation-design.md section 7).

Two switches by target host, on by default (the literals below). They live in the
OS settings file (aiteam.api.settings_file) and are read into this module once at
API startup (``start``); a change writes the file first, then the cache
(``store_switches``). The push code and the observation read only this module, never
the file: PreToolUse is the hottest path.

A host's pushes run (``live_for``) while its switch is on and wake push is
available for it. Availability is judged once, at startup (``start``), before
anything is observed, said or recorded; until then nothing is live:

* Windows; a multi-host sync node; several workers;
* an API that listens beyond loopback (``aiteam up --host 0.0.0.0`` is supported).
  The listener does not exist yet when startup runs, so the address is read from
  the launch with uvicorn's precedence (``_launch_value``): ``--host`` given on this
  process's command line, else its parent's, else UVICORN_HOST, else aiteam up's and
  uvicorn's default, loopback. A ``--host`` without a readable value counts as
  beyond loopback. Every launcher in this repository passes ``--host`` (or relies on
  that default); a programmatic ``uvicorn.run(host=...)`` with no such argument is
  the blind spot;
* a host with no transport in this build (aiteam.api.wake_push.registry), or whose
  transport says it cannot run here.

Unavailable means the push code does not run at all for that host: no rows, no
observation, no notice, and the status says why.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from collections.abc import Callable, Mapping
from datetime import datetime

import psutil

from aiteam.api import settings_file
from aiteam.api.wake_push.registry import TRANSPORTS
from aiteam.paths import is_loopback_host
from aiteam.sync import context as sync_context
from aiteam.types import HarnessId, WakeUnavailable

logger = logging.getLogger(__name__)

CC_ENABLED_DEFAULT = True
CODEX_ENABLED_DEFAULT = True

HOSTS = (HarnessId.CLAUDE_CODE, HarnessId.CODEX)
KEYS: Mapping[HarnessId, str] = {
    HarnessId.CLAUDE_CODE: "wake_push_cc_enabled",
    HarnessId.CODEX: "wake_push_codex_enabled",
}
_DEFAULTS: Mapping[HarnessId, bool] = {
    HarnessId.CLAUDE_CODE: CC_ENABLED_DEFAULT,
    HarnessId.CODEX: CODEX_ENABLED_DEFAULT,
}
# Switch changes kept in the settings file: when, which host, on or off. The
# events table stays untouched (an older version's event list refuses unknown types).
CHANGES_KEY = "wake_push_changes"
CHANGES_KEPT = 20
_NOT_STARTED = "not_started"

_enabled: dict[HarnessId, bool] = dict(_DEFAULTS)
_unavailable: dict[HarnessId, str] = dict.fromkeys(HOSTS, _NOT_STARTED)
_live: frozenset[HarnessId] = frozenset()


def live() -> frozenset[HarnessId]:
    """The hosts whose pushes run now (switch on, available); empty when none."""
    return _live


def live_for(harness: HarnessId | None) -> bool:
    return harness in _live


def enabled(harness: HarnessId) -> bool:
    return _enabled[harness]


def unavailable(harness: HarnessId) -> str | None:
    """Why wake push cannot run for the host in this process, or None."""
    return _unavailable.get(harness)


def stored_switches(config: Mapping) -> dict[HarnessId, bool]:
    """The two switches as a settings file holds them: a missing or malformed value is the default."""
    return {host: value if isinstance(value := config.get(KEYS[host]), bool) else _DEFAULTS[host]
            for host in HOSTS}


async def start(config: Mapping) -> str | None:
    """Start once and return the process-wide restriction, independent of transports."""
    reasons = await asyncio.to_thread(_process_reasons)
    unavailable_now: dict[HarnessId, str] = {}
    for host in HOSTS:
        reason = reasons[0] if reasons else None
        transport = TRANSPORTS.get(host)
        if reason is None and transport is None:
            reason = WakeUnavailable.NO_TRANSPORT.value
        if reason is None:
            try:
                reason = await transport.unavailable()
            except Exception:  # noqa: BLE001 - a transport that cannot tell is not used
                logger.warning("wake push: the %s transport failed its availability check", host, exc_info=True)
                reason = WakeUnavailable.TRANSPORT_ERROR.value
        if reason:
            unavailable_now[host] = reason
    _unavailable.clear()
    _unavailable.update(unavailable_now)
    _set_enabled(stored_switches(config))
    # The first reason shown by a wake transport can be platform-specific.
    # Other local features still need to see a simultaneous process restriction.
    return next((reason for reason in reasons if reason != WakeUnavailable.PLATFORM_UNSUPPORTED.value),
                reasons[0] if reasons else None)


def stop() -> None:
    """Nothing is live once the API shuts down (and before the next start)."""
    global _live  # noqa: PLW0603 - one process
    _unavailable.update(dict.fromkeys(HOSTS, _NOT_STARTED))
    _live = frozenset()


def store_switches(changes: Mapping[HarnessId, bool], at: datetime) -> dict[HarnessId, bool]:
    """Write changed switches to the settings file, then to this process; returns all switches.

    Blocks on file IO (called through ``asyncio.to_thread``). Each real change is
    kept in the file's change list.
    """
    def change(config: dict) -> None:
        current = stored_switches(config)
        history = config.get(CHANGES_KEY) if isinstance(config.get(CHANGES_KEY), list) else []
        for host, value in changes.items():
            config[KEYS[host]] = value
            if current[host] != value:
                history.append({"at": at.isoformat(), "host": host.value, "enabled": value})
        config[CHANGES_KEY] = history[-CHANGES_KEPT:]

    stored = stored_switches(settings_file.edit_config(change))
    _set_enabled(stored)
    return stored


def changes(config: Mapping) -> list[dict]:
    """The kept switch changes, newest first."""
    history = config.get(CHANGES_KEY)
    return [item for item in reversed(history) if isinstance(item, dict)] if isinstance(history, list) else []


def _set_enabled(values: Mapping[HarnessId, bool]) -> None:
    global _live  # noqa: PLW0603 - one process
    _enabled.update(values)
    _live = frozenset(host for host in HOSTS if _enabled[host] and host not in _unavailable)


def _process_reasons() -> list[str]:
    """Why wake push cannot run in this process for any host (blocking: psutil)."""
    reasons = []
    if sys.platform == "win32":
        reasons.append(WakeUnavailable.PLATFORM_UNSUPPORTED.value)
    if sync_context.node_id():
        reasons.append(WakeUnavailable.SYNC_NODE.value)
    command_lines = _command_lines()
    if _several_workers(command_lines, os.environ.get):
        reasons.append(WakeUnavailable.MULTI_WORKER.value)
    if _listens_beyond_loopback(command_lines, os.environ.get):
        reasons.append(WakeUnavailable.NON_LOOPBACK.value)
    return reasons


def _command_lines() -> list[list[str]]:
    """This process's command line and its parent's (uvicorn workers run under a supervisor)."""
    lines = []
    process: psutil.Process | None = psutil.Process()
    for _ in range(2):
        if process is None:
            break
        try:
            lines.append(process.cmdline())
            process = process.parent()
        except (psutil.Error, OSError):
            break
    return lines


def _several_workers(command_lines: list[list[str]], env: Callable[[str], str | None]) -> bool:
    """Whether uvicorn runs more than one worker (``--workers``, or WEB_CONCURRENCY)."""
    return _number(_launch_value(command_lines, env, "--workers", "WEB_CONCURRENCY")) > 1


def _listens_beyond_loopback(command_lines: list[list[str]], env: Callable[[str], str | None]) -> bool:
    """Whether the launch binds the API beyond loopback (``--host``, or UVICORN_HOST; default loopback)."""
    host = _launch_value(command_lines, env, "--host", "UVICORN_HOST")
    return host is not None and not is_loopback_host(host)


def _launch_value(command_lines: list[list[str]], env: Callable[[str], str | None], option: str,
                  variable: str) -> str | None:
    """An option's value as the launcher takes it: the last one given on the nearest command line
    that gives it (this process's, then its parent's), else the environment variable; "" when the
    option has no value."""
    for argv in command_lines:
        values = [(argv[index + 1] if index + 1 < len(argv) else "") if arg == option else arg.partition("=")[2]
                  for index, arg in enumerate(argv) if arg == option or arg.startswith(option + "=")]
        if values:
            return values[-1]
    return env(variable)


def _number(text: str | None) -> int:
    try:
        return int(text or 0)
    except ValueError:
        return 0

