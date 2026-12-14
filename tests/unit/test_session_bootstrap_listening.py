"""A compact/clear hook can wait for a slow local API by identifying its listener."""

import os
import subprocess

import pytest

from aiteam.hooks import session_bootstrap as bootstrap


@pytest.mark.skipif(os.name != "posix", reason="the hook uses POSIX lsof and ps")
@pytest.mark.parametrize(
    "command, same_birth, expected",
    [
        pytest.param("python3 -m aiteam.runtime.serve --fd 3", True, True, id="serve"),
        pytest.param("python3 -m uvicorn aiteam.api.app:create_app", True, True, id="uvicorn"),
        pytest.param("python3 -m aiteam up", True, True, id="cli-module"),
        pytest.param("python3 -m aiteam.runtime.serve --fd 3", False, False, id="pid-reused"),
        pytest.param("python3 -m aiteam.runtime.serve_other", True, False, id="different-module"),
    ],
)
def test_slow_local_api_listener_is_the_same_live_process(monkeypatch, command, same_birth, expected):
    monkeypatch.setattr(bootstrap, "API_URL", "http://127.0.0.1:43123")
    seconds = iter([10, 10 if same_birth else 11])

    def ps_or_lsof(args, **_kwargs):
        if args[0].endswith("lsof"):
            return subprocess.CompletedProcess(args, 0, "p951\nn127.0.0.1:43123\n", "")
        return subprocess.CompletedProcess(
            args, 0, f"{os.getuid()} S Mon Dec 14 07:00:{next(seconds)} 2026 {command}\n", "",
        )

    monkeypatch.setattr(subprocess, "run", ps_or_lsof)
    assert bootstrap._local_api_listening() is expected
