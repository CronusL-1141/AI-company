"""Record and deliver a signal to a pinned API process."""

from __future__ import annotations

import logging
import signal

import psutil

from aiteam.api.lifecycle_diagnostics import record_lifecycle_event as _record_event

logger = logging.getLogger(__name__)


def signal_api_process(process: psutil.Process, *, kill: bool, reason: str, port: int | None = None) -> None:
    """Signal a pinned and rechecked process, recording the attempted operation."""
    signum = getattr(signal, "SIGKILL", signal.SIGTERM) if kill else signal.SIGTERM
    _record_event(
        "api.termination.requested", target_pid=process.pid, port=port,
        reason=reason, signal=signum.name, signal_number=int(signum),
    )
    try:
        if kill:
            process.kill()
        else:
            process.terminate()
    except psutil.NoSuchProcess:
        pass
    except psutil.Error as exc:
        logger.warning("Failed to signal API process PID=%s: %s", process.pid, exc)
