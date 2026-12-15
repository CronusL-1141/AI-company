"""Linux service in the current user's systemd manager."""

from __future__ import annotations

import os
from pathlib import Path

from ._common import Config, State, command, conflict, run, unavailable, uncertain

_UNIT = "aiteam-desktop-api.service"
_SYSTEMCTL = ["systemctl", "--user", "--no-pager"]
_PROPERTIES = ("LoadState", "ActiveState", "MainPID", "UnitFileState",
               "FragmentPath", "DropInPaths", "NeedDaemonReload")


def _unit_text(program: Path) -> bytes:
    # systemd expands specifiers even in quotes; the colon prefix keeps dollars literal.
    literal = str(program).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return (
        "[Unit]\n"
        "Description=AI Team OS Desktop API\n"
        "\n[Service]\n"
        "Type=exec\n"
        f'ExecStart=":{literal}" resident\n'
        "Restart=on-failure\n"
        "RestartSec=5s\n"
        "\n[Install]\n"
        "WantedBy=default.target\n"
    ).encode()


class UserService:
    def __init__(self, home: Path, program: Path):
        base = Path(os.environ.get("XDG_CONFIG_HOME", ""))
        if not base.is_absolute():
            base = home / ".config"
        path = base / "systemd" / "user" / _UNIT
        self.identity = str(path)
        self.config = Config(base, path, _unit_text(program))

    def _show(self) -> dict[str, str]:
        response = run([*_SYSTEMCTL, "show", "--all", "--property=" + ",".join(_PROPERTIES), _UNIT])
        if response.returncode and ("Failed to connect to bus" in response.stderr
                                    or "Failed to connect to user scope bus" in response.stderr):
            raise unavailable()
        fields = dict(line.split("=", 1) for line in response.stdout.splitlines() if "=" in line)
        if set(fields) != set(_PROPERTIES) or (response.returncode and fields["LoadState"] != "not-found"):
            raise uncertain()
        return fields

    def inspect(self, owned: bool) -> State:
        fields = self._show()
        configured = self.config.exists(owned)
        load, activity = fields["LoadState"], fields["ActiveState"]
        if fields["DropInPaths"]:
            raise conflict(owned)
        if load == "not-found" and activity == "inactive" and not fields["UnitFileState"]:
            return State(registered=configured)
        if load != "loaded" or fields["FragmentPath"] != self.identity:
            raise conflict(owned)
        if not configured:
            # A failed final reload may leave the withdrawn unit cached. Only reload a
            # stopped, disabled record still pointing at our file.
            if (owned and activity in {"inactive", "failed"} and fields["MainPID"] == "0"
                    and fields["UnitFileState"] in {"", "disabled"} and fields["NeedDaemonReload"] == "yes"):
                return State(registered=True)
            raise conflict(owned)
        if fields["NeedDaemonReload"] != "no":
            raise uncertain()
        enabled = fields["UnitFileState"]
        if enabled not in {"enabled", "disabled"}:
            raise conflict(owned)
        if not fields["MainPID"].isascii() or not fields["MainPID"].isdigit():
            raise uncertain()
        running = int(fields["MainPID"]) > 0
        return State(registered=True, loaded=True, running=running, enabled=enabled == "enabled")

    def enable(self, state: State) -> None:
        if not state.loaded:
            if not self.config.exists(owned=True):
                self.config.create()
            command([*_SYSTEMCTL, "daemon-reload"])
            state = self.inspect(owned=True)
            if not state.loaded:
                raise uncertain()
        if not state.enabled:
            command([*_SYSTEMCTL, "enable", _UNIT])
            state = self.inspect(owned=True)
            if not state.enabled:
                raise uncertain()
        if not state.running:
            command([*_SYSTEMCTL, "start", _UNIT])

    def disable(self, state: State) -> None:
        if state.loaded:
            command([*_SYSTEMCTL, "stop", _UNIT])
            state = self.inspect(owned=True)
            if state.running:
                raise uncertain()
            if state.enabled:
                command([*_SYSTEMCTL, "disable", _UNIT])
        if state.registered:
            self.config.remove()
            command([*_SYSTEMCTL, "daemon-reload"])
