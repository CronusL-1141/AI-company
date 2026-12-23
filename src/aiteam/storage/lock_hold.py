"""Names in the log the transaction that kept the database's write lock for long.

While one transaction holds that lock every other writer waits, hooks of all sessions
included. The slow request the middleware logs is one that waited; this tells what it
waited for.
"""

from __future__ import annotations

import logging
import re
import time

logger = logging.getLogger(__name__)

LONG_HOLD_SECONDS = 1.0
_STATEMENT_CHARS = 240

# What takes the lock. A plain BEGIN or a SAVEPOINT opens a snapshot for reads and takes it
# only at the first write.
_TAKES_LOCK = re.compile(
    r"\s*(?:BEGIN\s+(?:IMMEDIATE|EXCLUSIVE)|INSERT|UPDATE|DELETE|REPLACE|CREATE|ALTER|DROP)\b", re.IGNORECASE)


class WriteLockHold:
    """The write transactions of one connection, told call by call on the connection's thread.

    The lock counts from the end of the call that took it: that call may have waited for it,
    and its own time says nothing of how long the lock was held.
    """

    def __init__(self) -> None:
        self._since: float | None = None
        self._in_database = 0.0
        self._statement = ""
        self._slowest = (0.0, "")

    def ran(self, statement: str | None, seconds: float, *, in_transaction: bool) -> None:
        """A call took ``seconds``. ``statement``: what it ran, None when it read rows of the one before."""
        if statement is not None:
            self._statement = statement
        if self._since is None:
            if in_transaction and _TAKES_LOCK.match(self._statement):
                self._since, self._in_database, self._slowest = time.monotonic(), 0.0, (0.0, "")
            return
        self._in_database += seconds
        self._slowest = max(self._slowest, (seconds, self._statement))
        if in_transaction:
            return
        held, self._since = time.monotonic() - self._since, None
        if held >= LONG_HOLD_SECONDS:
            slowest, what = self._slowest
            logger.warning("Write lock held for %.1fs, %.1fs of it in the database; the slowest call took %.1fs: %s",
                           held, self._in_database, slowest, " ".join(what.split())[:_STATEMENT_CHARS])
