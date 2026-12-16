"""A hidden, nonpersistent system WebView observes the same installed Dashboard as Chromium."""

from __future__ import annotations

import os
import select
import subprocess
import sys
from contextlib import contextmanager

from desktop_webkit_fixture import compile_probe, darwin_probe_directory, sandbox_environment

from aiteam.paths import DEFAULT_API_PORT


@contextmanager
def observer(program):
    if sys.platform != "darwin" or os.environ.get("AITEAM_TEST_INSTALLED_WEBKIT") != "1":
        yield lambda _step: None
        return
    assert program.port != DEFAULT_API_PORT and program.root.is_relative_to(program.home)
    with darwin_probe_directory(program.env) as folder:
        binary = compile_probe(folder)
        view_home = folder / "observer"
        view_home.mkdir()
        env = sandbox_environment(view_home)
        # WebKit compiles origin rules in Darwin's temporary directory.
        env["DIRHELPER_USER_DIR_SUFFIX"] = folder.name
        with (folder / "webkit.log").open("w+b") as log, subprocess.Popen(
            [*program.sandbox_prefix(folder), str(binary), program.url + "/tasks"], cwd=folder, env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=log, bufsize=0,
        ) as child:
            def expect(step: str) -> None:
                assert child.stdout is not None
                pending, _, _ = select.select([child.stdout], [], [], 35)
                received = child.stdout.readline(100) if pending else b""
                if received.strip() != step.encode("ascii"):
                    log.seek(0)
                    diagnostic = log.read(1500).decode(errors="replace")
                    raise AssertionError(f"WebKit expected {step}, got {received!r}: {diagnostic}")
                print(f"Hidden WebKit observed {step}", flush=True)

            try:
                expect("READY")
                yield expect
                assert child.wait(timeout=10) == 0
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=10)
