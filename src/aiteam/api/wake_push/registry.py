"""The transports this build has, by target host: assembled here, so no caller imports them.

Each host supplies a stateless ``TRANSPORT`` and may override the per-runner
``RESERVATIONS`` policy for the deliveries that can be combined. A module this build does
not have leaves its host out: that side reports ``no_transport`` and is never
pushed to. Any other import failure is raised: a transport that is there but
broken must not pass for one that is missing.
"""

from __future__ import annotations

import importlib
from collections.abc import Mapping

from aiteam.api.wake_push.reservations import Reservations
from aiteam.api.wake_push.transport import Transport
from aiteam.types import HarnessId

TRANSPORT_MODULES: Mapping[HarnessId, str] = {
    HarnessId.CLAUDE_CODE: "aiteam.api.wake_push.claude_code",
    HarnessId.CODEX: "aiteam.api.wake_push.codex",
}


def _assemble() -> tuple[dict[HarnessId, Transport], dict[HarnessId, type[Reservations]]]:
    found: dict[HarnessId, Transport] = {}
    reservations: dict[HarnessId, type[Reservations]] = {}
    for harness, name in TRANSPORT_MODULES.items():
        try:
            module = importlib.import_module(name)
        except ModuleNotFoundError as exc:
            if exc.name != name:
                raise
            continue
        found[harness] = module.TRANSPORT
        reservations[harness] = getattr(module, "RESERVATIONS", Reservations)
    return found, reservations


TRANSPORTS, RESERVATIONS = _assemble()
