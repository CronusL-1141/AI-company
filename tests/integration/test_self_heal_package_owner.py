"""The plugin's self-heal upgrades only a package that is its own (design §8 follow-up 3, task 7dc6fb79).

auto_install.py ran ``pip install --upgrade`` from GitHub whenever the plugin was a
version ahead of the installed aiteam package, so a source install's editable package
(``pip install -e``) was replaced by the remote one. Each case builds a throwaway
machine (``install_box``): a site folder first on PYTHONPATH holds an aiteam package one
version behind the plugin and pip's record of how it was installed (PEP 610
direct_url.json), and the self-heal runs as its own process the way the plugin's
SessionStart entry starts it. pip never runs: ``sys.executable`` is a stand-in that
records its arguments and exits 0.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

import pytest

from tests.integration.install_box import ROOT, Box

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX shell stand-in")

GITHUB = "https://github.com/CronusL-1141/AI-company.git"
RUNNER = ("import runpy, sys\n"
          "sys.executable = sys.argv[1]\n"
          "sys.argv = sys.argv[2:]\n"
          "runpy.run_path(sys.argv[0], run_name='__main__')\n")


@pytest.fixture()
def box(tmp_path: Path) -> Box:
    return Box(tmp_path)


def _site(box: Box, record: dict) -> Path:
    """aiteam 1.0.0 as pip left it, with ``record`` as its direct_url.json."""
    site = box.tmp / "site"
    (site / "aiteam").mkdir(parents=True)
    (site / "aiteam" / "__init__.py").write_text('__version__ = "1.0.0"\n', encoding="utf-8")
    dist = site / "ai_team_os-1.0.0.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text("Metadata-Version: 2.1\nName: ai-team-os\nVersion: 1.0.0\n", encoding="utf-8")
    (dist / "direct_url.json").write_text(json.dumps(record), encoding="utf-8")
    return site


def _plugin(box: Box) -> Path:
    plugin = box.tmp / "plugin-cache" / "ai-team-os" / "99.0.0"
    shutil.copytree(ROOT / "plugin" / "hooks", plugin / "hooks", ignore=shutil.ignore_patterns("__pycache__"))
    (plugin / ".claude-plugin").mkdir()
    (plugin / ".claude-plugin" / "plugin.json").write_text(json.dumps({"version": "99.0.0"}), encoding="utf-8")
    return plugin


def _self_heal(box: Box, config: Path, site: Path):
    """The plugin's SessionStart self-heal as its own process; (result, every call the stand-in got)."""
    log = box.tmp / "python-stand-in.log"
    stand_in = box.tmp / "python-stand-in"
    stand_in.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{log}'\nexit 0\n", encoding="utf-8")
    stand_in.chmod(0o755)
    runner = box.tmp / "run_self_heal.py"
    runner.write_text(RUNNER, encoding="utf-8")
    plugin = _plugin(box)
    result = box.run([sys.executable, str(runner), str(stand_in), str(plugin / "hooks" / "auto_install.py")],
                     config=config, stdin=json.dumps({"session_id": "s", "source": "startup", "cwd": str(box.tmp)}),
                     CLAUDE_PLUGIN_ROOT=str(plugin), PYTHONPATH=str(site))
    return result, log.read_text(encoding="utf-8").splitlines() if log.exists() else []


EDITABLE = "editable"
FROM_GITHUB = {"url": GITHUB, "vcs_info": {"vcs": "git", "commit_id": "0" * 40}}


@pytest.mark.parametrize(("package", "source_install", "held"), [
    pytest.param(EDITABLE, True, "editable install", id="source-install-with-its-editable-package"),
    pytest.param(EDITABLE, False, "editable install", id="editable-package-of-another-folder-or-codex"),
    pytest.param(FROM_GITHUB, True, "source install owns", id="source-install-with-a-package-from-github"),
])
def test_a_package_that_is_not_the_self_heals_is_not_upgraded(box: Box, package, source_install, held) -> None:
    config = box.config("cfg")
    if source_install:
        assert box.install_into(config).returncode == 0
    record = {"url": box.checkout.as_uri(), "dir_info": {"editable": True}} if package == EDITABLE else package
    site = _site(box, record)

    result, calls = _self_heal(box, config, site)

    assert result.returncode == 0, result.stderr
    assert not [call for call in calls if call.startswith("-m pip")], calls
    assert held in result.stderr and "install.py --update" in result.stderr, result.stderr
    assert "v99.0.0" in result.stderr and "v1.0.0" in result.stderr
    if package == EDITABLE:
        assert str(box.checkout) in result.stderr


def test_the_self_heals_own_package_is_still_upgraded(box: Box) -> None:
    """Control: a package the self-heal installed from GitHub, in a folder no source install owns."""
    config = box.config("cfg")
    site = _site(box, FROM_GITHUB)

    result, calls = _self_heal(box, config, site)

    assert result.returncode == 0, result.stderr
    assert calls == [f"-m pip install --upgrade git+{GITHUB}"]
