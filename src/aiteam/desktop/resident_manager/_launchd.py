"""macOS LaunchAgent for the logged-in user's GUI domain."""

from __future__ import annotations

import plistlib
import re
import subprocess
import time
from pathlib import Path

from aiteam.runtime import launchd

from ._common import Config, State, command, conflict, unavailable, uncertain

_LABEL = "com.aiteam-os.desktop-api"
_UNLOAD_TIMEOUT = 12.0


class LaunchAgent:
    def __init__(self, home: Path, program: Path, uid: int):
        self.domain = f"gui/{uid}"
        self.service = f"{self.domain}/{_LABEL}"
        self.program = str(program)
        path = home / "Library" / "LaunchAgents" / f"{_LABEL}.plist"
        self.identity = str(path)
        self.config = Config(home, path, plistlib.dumps({
            "Label": _LABEL,
            "ProgramArguments": [self.program, "resident"],
            "RunAtLoad": True,
            "KeepAlive": True,
            "LimitLoadToSessionType": "Aqua",
        }))

    def _query(self, action: str, target: str, deadline: float | None) -> subprocess.CompletedProcess[str]:
        timeout = 4 if deadline is None else launchd.remaining(deadline, 4)
        if not timeout:
            raise uncertain()
        try:
            return launchd.run(action, target, timeout=timeout)
        except FileNotFoundError as exc:
            raise unavailable() from exc
        except (OSError, subprocess.SubprocessError) as exc:
            raise uncertain() from exc

    def _check_domain(self, owned: bool, deadline: float | None) -> None:
        query = self._query("print-disabled", self.domain, deadline)
        if query.returncode:
            if "Could not find domain" in query.stderr:
                raise unavailable()
            raise uncertain()
        if re.search(rf'^\s*"{re.escape(_LABEL)}"\s*=>\s*(?:disabled|true)\s*$', query.stdout, re.M):
            raise conflict(owned)

    def inspect(self, owned: bool, *, deadline: float | None = None) -> State:
        self._check_domain(owned, deadline)
        configured = self.config.exists(owned)
        response = self._query("print", self.service, deadline)
        if response.returncode:
            missing = f'Could not find service "{_LABEL}" in domain'
            if missing in response.stderr:
                return State(registered=configured, enabled=configured)
            raise uncertain()
        if not configured or not self._matches(response.stdout):
            raise conflict(owned)
        state = re.search(r"^[ \t]+state = ([^\n]+)$", response.stdout, re.M)
        if state is None:
            raise uncertain()
        running = state[1] == "running"
        return State(registered=True, loaded=True, running=running, enabled=True)

    def _matches(self, info: str) -> bool:
        path = re.search(r"^[ \t]+path = (.+)$", info, re.M)
        program = re.search(r"^[ \t]+program = (.+)$", info, re.M)
        args = re.search(r"^([ \t]+)arguments = \{\n(.*?)^\1\}", info, re.M | re.S)
        if path is None or program is None or args is None:
            raise uncertain()
        return (path[1] == self.identity and program[1] == self.program
                and [line.lstrip(" \t") for line in args[2].splitlines()] == [self.program, "resident"])

    def enable(self, state: State) -> None:
        if state.loaded:
            if not state.running:
                command([launchd.EXECUTABLE, "kickstart", self.service])
        else:
            if not state.registered:
                self.config.create()
            command([launchd.EXECUTABLE, "bootstrap", self.domain, self.identity])

    def disable(self, state: State) -> None:
        if state.loaded:
            deadline = time.monotonic() + _UNLOAD_TIMEOUT
            command([launchd.EXECUTABLE, "bootout", self.service])
            if not launchd.wait_for_unload(deadline, lambda: self.inspect(owned=True, deadline=deadline).loaded):
                raise uncertain()
        if state.registered:
            self.config.remove()
