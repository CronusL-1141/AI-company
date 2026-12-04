"""Hooks and the scripts the model runs from the hook folder speak UTF-8 on stdin and stdout.

Text-mode stdio uses the locale's code page: on Windows that is the ANSI code page
(cp1252, cp936). Reading the host's payload through it turns a Chinese prompt or a
non-ASCII project path into other characters, or fails, and the hook then runs on an
empty payload; printing through it stops at the first character it has no byte for.
``PYTHONIOENCODING=cp1252`` gives a POSIX run the same stdio as a Windows pipe.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from testlib import home_env

ROOT = Path(__file__).resolve().parents[3]
HOOKS = ROOT / "plugin" / "hooks"
TEXT_READ = re.compile(r"sys\.stdin\.read\(|json\.load\(sys\.stdin\)|\bin sys\.stdin\b|sys\.stdin\.readlines?\(")


def test_no_hook_reads_stdin_as_text() -> None:
    hooks = sorted({*HOOKS.glob("*.py"), *(ROOT / "src" / "aiteam" / "hooks").glob("*.py")})
    assert len(hooks) > 40
    offenders = [f"{path.relative_to(ROOT)}:{number}"
                 for path in hooks
                 for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
                 if TEXT_READ.search(line)]
    assert offenders == []


@pytest.mark.parametrize("script", ["hook_versions.py", "uninstall_main_chain.py"])
def test_a_script_the_model_runs_prints_through_a_windows_pipe(tmp_path, script) -> None:
    """/os-doctor runs hook_versions, notice E06 runs uninstall_main_chain; their JSON names the config folder."""
    config = tmp_path / "配置"
    config.mkdir()
    (tmp_path / "home" / ".aiteam").mkdir(parents=True)
    env = {**os.environ, **home_env(tmp_path / "home"), "CLAUDE_CONFIG_DIR": str(config),
           "AITEAM_API_URL": "http://127.0.0.1:9", "PYTHONIOENCODING": "cp1252", "PYTHONDONTWRITEBYTECODE": "1"}
    done = subprocess.run([sys.executable, str(HOOKS / script)], stdin=subprocess.DEVNULL, capture_output=True,
                          env=env, cwd=tmp_path, timeout=30)
    assert b"Traceback" not in done.stderr, done.stderr.decode("utf-8", "replace")
    document = json.loads(done.stdout.decode("utf-8"))
    assert "配置" in json.dumps(document, ensure_ascii=False)
