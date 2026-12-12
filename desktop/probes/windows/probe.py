"""Windows B0 launch contract, driven by disposable fixtures."""

from __future__ import annotations

import json
import tomllib
from collections.abc import Callable, Collection
from dataclasses import dataclass
from pathlib import Path, PurePath, PureWindowsPath

LAUNCH_ID = "8197d536-4b4d-48a1-977c-6cc605be1184"
CREATE_NEW_CONSOLE = 0x00000010


def _absolute_executable(text: str) -> PureWindowsPath:
    executable = PureWindowsPath(text)
    if not executable.is_absolute() or executable.suffix.lower() != ".exe" or '"' in text:
        raise ValueError("the direct helper requires an absolute .exe path")
    return executable


def helper_config(executable: PurePath) -> str:
    """Render the direct native executable form from the upstream config schema."""
    # Only the test controller has the source tree. The copied executable
    # fixture imports this module under -I and never renders a configuration.
    from aiteam.paths import api_url_for

    literal = json.dumps(str(_absolute_executable(str(executable))), ensure_ascii=False)
    return ("[mcp_servers.b0-windows]\n"
            f'url = "{api_url_for(1)}/mcp/"\n'
            f"http_headers_helper = {literal}\n"
            "http_headers_helper_env_vars = []\n")


def read_helper_executable(config_root: Path) -> PureWindowsPath:
    config = tomllib.loads((config_root / "config.toml").read_text(encoding="utf-8"))
    server = config["mcp_servers"]["b0-windows"]
    if server.get("http_headers_helper_env_vars") != []:
        raise ValueError("the fixture requires direct helper execution with no extra environment grant")
    return _absolute_executable(server["http_headers_helper"])


class ProcessNotCreatedError(Exception):
    """The process API confirmed that no child was created."""


@dataclass(frozen=True)
class LaunchResult:
    status: str
    method: str | None = None
    command: str | None = None
    detail: str | None = None


def launch(
    installation: PurePath,
    wt: PurePath | None,
    *,
    interactive: bool,
    qualified: Collection[str],
    start: Callable[[list[str], int], None],
) -> LaunchResult:
    """Attempt each eligible candidate only after a confirmed creation failure."""
    session = [str(installation / "b0-host.exe"), "open-session", LAUNCH_ID]
    candidates = [("console", session, CREATE_NEW_CONSOLE)]
    if wt is not None:
        candidates.insert(0, ("wt", [str(wt), "-w", "new", "new-tab", *session], 0))

    failures = []
    if interactive:
        for method, argv, flags in candidates:
            if method not in qualified:
                continue
            try:
                start(argv, flags)
            except ProcessNotCreatedError as error:
                failures.append(f"{method}: {error}")
            except OSError as error:
                return LaunchResult("unknown", method, detail=f"{type(error).__name__}: {error}")
            else:
                return LaunchResult("accepted", method)

    cli = str(installation / "b0-cli.exe").replace("'", "''")
    detail = "; ".join(failures) if failures else "no eligible interactive terminal"
    return LaunchResult("manual", command=f"& '{cli}' launch --manual {LAUNCH_ID}", detail=detail)
