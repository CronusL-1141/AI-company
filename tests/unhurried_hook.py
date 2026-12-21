"""Run a hook script as ``python <script> <args>`` does, on a clock ``<slowdown>`` times slower.

``python unhurried_hook.py <slowdown> <socket slowdown> <script> <args...>``. The script runs
as ``__main__`` with its own argv and its folder first on sys.path, as a host starts it. Every
time limit it sets lasts ``<slowdown>`` times longer: ``time.monotonic`` (its deadlines) runs
that much slower and its alarm timers (``signal.setitimer``) are that much longer; its socket
timeouts (how long it waits for the API) are ``<socket slowdown>`` times longer. Its time
stamps (``time.time``, ``datetime``) and pauses (``time.sleep``) stay real, and so do SQLite's
lock waits, which run out only when processes contend for a lock.

testlib.unhurried starts every hook a test starts through this file (tests/conftest.py).
Standard library only: the hook's environment is the test's, not this checkout's.
"""

import os
import runpy
import signal
import socket
import sys
import time

slowdown, socket_slowdown = float(sys.argv[1]), float(sys.argv[2])
script = sys.argv[3]

real_monotonic = time.monotonic
origin = real_monotonic()
time.monotonic = lambda: origin + (real_monotonic() - origin) / slowdown

if hasattr(signal, "setitimer"):  # POSIX
    real_setitimer = signal.setitimer
    signal.setitimer = lambda which, seconds, interval=0.0: real_setitimer(
        which, seconds * slowdown, interval * slowdown)

real_settimeout = socket.socket.settimeout
# 0 (non-blocking) and None (no limit) are not limits.
socket.socket.settimeout = lambda sock, value: real_settimeout(sock, value * socket_slowdown if value else value)

sys.argv = [script, *sys.argv[4:]]
sys.path[0] = os.path.dirname(os.path.abspath(script))
runpy.run_path(script, run_name="__main__")
