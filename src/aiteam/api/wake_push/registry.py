"""The transports this build has, by target host: assembled here, so no caller imports them.

Each transport module (TRANSPORT_MODULES) defines a module-level ``TRANSPORT``
that implements aiteam.api.wake_push.transport.Transport. A module this build does
not have leaves its host out: that side reports ``no_transport`` and is never
pushed to. Any other import failure is raised: a transport that is there but
broken must not pass for one that is missing.
"""

from __future__ import annotations

import importlib
from collections.abc import Mapping

from aiteam.api.wake_push.transport import Transport
from aiteam.types import HarnessId

TRANSPORT_MODULES: Mapping[HarnessId, str] = {
    HarnessId.CLAUDE_CODE: "aiteam.api.wake_push.claude_code",
    HarnessId.CODEX: "aiteam.api.wake_push.codex",
}


def _assemble() -> dict[HarnessId, Transport]:
    found: dict[HarnessId, Transport] = {}
    for harness, name in TRANSPORT_MODULES.items():
        try:
            module = importlib.import_module(name)
        except ModuleNotFoundError as exc:
            if exc.name != name:
                raise
            continue
        found[harness] = module.TRANSPORT
    return found


TRANSPORTS: dict[HarnessId, Transport] = _assemble()
