"""Local rendezvous for a Codex window explicitly opened by the OS."""

import os
from pathlib import Path
from uuid import UUID


def codex_launch_socket(launch_id: str) -> Path:
    """Return the short, absolute Unix rendezvous path for a launch on this host."""
    if str(UUID(launch_id)) != launch_id:
        raise ValueError("Noncanonical Codex launch ID")
    return Path("/tmp") / f"aiteam-codex-{os.getuid()}-{launch_id}" / "s"
