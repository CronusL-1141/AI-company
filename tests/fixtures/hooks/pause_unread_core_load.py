"""Run the real CC hook while its brief and ledger overlap a failed core load."""

import errno
import importlib.machinery
import runpy
import sys
import threading
import urllib.error
from pathlib import Path
from unittest.mock import patch

brief_loading = threading.Event()
ledger_finished = threading.Event()
overlap_confirmed = threading.Event()
exec_module = importlib.machinery.SourceFileLoader.exec_module


def pause_brief_load(loader, module):
    # The ledger waits below, so the first worker attempting this load is the brief.
    if module.__name__ == "hook_core" and threading.current_thread() is not threading.main_thread():
        if not brief_loading.is_set():
            brief_loading.set()
            if not ledger_finished.wait(5):
                raise AssertionError("ledger did not finish while the brief was loading the core")
            overlap_confirmed.set()
    return exec_module(loader, module)


def schedule_ledger(frame, event, _arg):
    if frame.f_code.co_name != "fetch_ledger":
        return None
    if event == "call" and not brief_loading.wait(5):
        raise AssertionError("brief did not attempt to load the core")
    if event == "return":
        ledger_finished.set()
    return schedule_ledger


def refuse_connection(*_args, **_kwargs):
    raise urllib.error.URLError(ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"))


if __name__ == "__main__":
    sys.argv = sys.argv[1:]
    sys.path.insert(0, str(Path(sys.argv[0]).parent))
    threading.settrace(schedule_ledger)
    try:
        with (
            patch.object(importlib.machinery.SourceFileLoader, "exec_module", pause_brief_load),
            patch("urllib.request.urlopen", refuse_connection),
            patch("time.sleep"),
        ):
            runpy.run_path(sys.argv[0], run_name="__main__")
    finally:
        threading.settrace(None)
        if not overlap_confirmed.is_set():
            raise AssertionError("the ledger did not overlap the brief's core load")
