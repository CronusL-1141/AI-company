"""The doctor can inspect the current Claude Code hook chain through the CLI."""

import json
import os
import subprocess
import sys
from pathlib import Path


def test_hook_versions_reports_a_damaged_chain_as_read_only_utf8_json(tmp_path: Path) -> None:
    # Given a non-ASCII Claude Code config, a damaged CURRENT and an incomplete desktop environment.
    config = tmp_path / "试用配置"
    chain = config / "hooks" / "ai-team-os"
    chain.mkdir(parents=True)
    current = chain / "CURRENT"
    current.write_bytes(b"bad pointer\n")
    env = os.environ | {
        "CLAUDE_CONFIG_DIR": str(config),
        "AITEAM_DESKTOP_ROOT": str(tmp_path / "desktop"),
        "AITEAM_DESKTOP_VERSION_DIR": "",
        "PYTHONIOENCODING": "ascii",
    }

    # When the doctor asks the CLI for the current hook chain.
    result = subprocess.run(
        [sys.executable, "-m", "aiteam", "hook-versions"],
        env=env, capture_output=True, timeout=20, check=False,
    )

    # Then the diagnosis is UTF-8 JSON on stdout, and the damaged pointer is left in place.
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
    assert result.stderr == b""
    assert json.loads(result.stdout.decode("utf-8")) == {
        "chain": str(chain),
        "layout": "versioned",
        "current": None,
        "previous": None,
        "whole": False,
        "problems": [{"path": str(current), "state": "modified", "reason": "does not name a version"}],
        "kept": [],
    }
    assert list(chain.iterdir()) == [current]
    assert current.read_bytes() == b"bad pointer\n"
