"""A loopback port whose first connection attempts get no answer, as on a machine that opens many connections."""

import contextlib
import time
from types import SimpleNamespace


class SlowPort:
    """Time passes only here: an attempt that gets no answer uses up the time it was given.

    Every question takes *timeouts* such attempts before the port is found listening or closed.
    None stands for a port that never answers.
    """

    def __init__(self, monkeypatch, *modules, timeouts, listens=lambda: False):
        from aiteam.runtime import inspection

        self.timeouts = timeouts
        self.listens = listens
        self.attempts = 0
        self.now = time.monotonic()
        self._unanswered = 0
        clock = SimpleNamespace(monotonic=lambda: self.now, sleep=self.wait)
        for module in (inspection, *modules):
            monkeypatch.setattr(module, "time", clock)
        monkeypatch.setattr(inspection, "socket", SimpleNamespace(create_connection=self._connect))
        monkeypatch.setattr(inspection, "sys", SimpleNamespace(platform="darwin"))  # Windows lists listeners instead.

    def wait(self, seconds):
        assert seconds > 0
        self.now += seconds

    def _connect(self, _address, timeout):
        self.attempts += 1
        if self.timeouts is None or self._unanswered < self.timeouts:
            self._unanswered += 1
            self.wait(timeout)
            raise TimeoutError("timed out")
        self._unanswered = 0
        if self.listens():
            return contextlib.nullcontext()
        raise ConnectionRefusedError
