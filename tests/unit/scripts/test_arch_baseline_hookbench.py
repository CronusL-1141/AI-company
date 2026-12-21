"""The hook benchmark (scripts/arch_baseline/hook_bench.py) measures against its stand-in only.

Runs a handful of short processes: the plain interpreter and one send_event, wired to
the stand-in on a random port through a temporary home and data folder.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
# Loading the command line registers the folder as the arch_baseline package.
_spec = importlib.util.spec_from_file_location("arch_baseline_cli", ROOT / "scripts" / "arch_baseline" / "__main__.py")
_cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_cli)

from arch_baseline import hook_bench, summary  # noqa: E402 - registered by loading the command line above

from aiteam.paths import api_url_for  # noqa: E402


def test_stand_in_answers_and_counts(tmp_path):
    with hook_bench.StandIn() as stand_in:
        assert stand_in.port != 0
        env = hook_bench.environment(tmp_path, api_url_for(stand_in.port))
        assert env["AITEAM_DATA_DIR"] == str(tmp_path / "data")
        result = hook_bench.measure([sys.executable, "-c", "pass"], "", env, 1, stand_in)
    assert result["http"] == 0 and result["runs"] == 1
    assert result["cpu_p50"] is not None and result["wall_p50"] > 0


def test_send_event_posts_once_to_the_stand_in(tmp_path):
    hooks = tmp_path / "hooks"
    shutil.copytree(ROOT / "src" / "aiteam" / "hooks", hooks, ignore=shutil.ignore_patterns("__pycache__"))
    stdin = hook_bench.payloads(tmp_path)["pre"]
    assert json.loads(stdin)["tool_name"] == "Bash"
    with hook_bench.StandIn() as stand_in:
        env = hook_bench.environment(tmp_path, api_url_for(stand_in.port))
        result = hook_bench.measure(
            [sys.executable, str(hooks / "send_event.py"), "PreToolUse"], stdin, env, 1, stand_in
        )
    assert result["http"] == 1


def test_cases_have_distinct_keys_the_summary_can_find():
    keys = [case.key for case in hook_bench.CASES]
    assert len(keys) == len(set(keys))
    wanted = {key for group in summary.CPU_CASES.values() for key in group} | set(summary.FALLBACK_CASES)
    assert wanted <= set(keys)
