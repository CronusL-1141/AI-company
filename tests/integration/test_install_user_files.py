"""Three ways the installers used to overwrite what was the user's (docs/atomic-install-design.md §1, W5).

Each runs the real entry the user runs, as its own process, inside a throwaway
HOME (``install_box``):

* a settings.json that is not valid JSON (a trailing comma) was read as an empty
  object and written back holding only ``hooks``: the user's permissions and
  model were gone. Now nothing is written, the file is named and the update fails;
* a command file that is the user's link was written through, replacing the bytes
  of the user's own file it points to. Now the link is named and left alone;
* the plugin's self-heal copied its hooks over a chain a source install owns,
  before it asked who owns the chain (W5). Now the ownership check comes first.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

import pytest

from tests.integration.install_box import ROOT, Box

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX shell commands and links")

BROKEN_SETTINGS = b'{\n  "permissions": {"allow": ["Bash(ls:*)"]},\n  "model": "my-own",\n}\n'


@pytest.fixture()
def box(tmp_path: Path) -> Box:
    return Box(tmp_path)


def test_an_unparsable_settings_json_is_left_byte_for_byte_and_the_update_fails(box: Box) -> None:
    config = box.config("cfg")
    (config / "settings.json").write_bytes(BROKEN_SETTINGS)

    result = box.install_into(config)

    assert (config / "settings.json").read_bytes() == BROKEN_SETTINGS
    assert result.returncode != 0, result.stdout
    assert str(config / "settings.json") in result.stdout + result.stderr


def test_a_command_that_is_the_users_link_is_not_written_through(box: Box) -> None:
    config = box.config("cfg")
    mine = box.tmp / "dotfiles" / "os-help.md"
    mine.parent.mkdir()
    mine.write_bytes(b"my own help\n")
    (config / "commands").mkdir()
    (config / "commands" / "os-help.md").symlink_to(mine)

    result = box.install_into(config)

    assert result.returncode == 0, result.stdout + result.stderr
    assert mine.read_bytes() == b"my own help\n"
    assert (config / "commands" / "os-help.md").is_symlink()
    assert str(config / "commands" / "os-help.md") in result.stdout


def _plugin_root(box: Box) -> Path:
    """A marketplace plugin a version ahead of everything, whose hook_core differs from the checkout's."""
    plugin = box.tmp / "plugin-cache" / "ai-team-os" / "99.0.0"
    shutil.copytree(ROOT / "plugin" / "hooks", plugin / "hooks", ignore=shutil.ignore_patterns("__pycache__"))
    (plugin / ".claude-plugin").mkdir()
    (plugin / ".claude-plugin" / "plugin.json").write_text(json.dumps({"version": "99.0.0"}), encoding="utf-8")
    with (plugin / "hooks" / "hook_core.py").open("a", encoding="utf-8") as stream:
        stream.write("\n# the plugin's own build\n")
    return plugin


def test_the_plugin_self_heal_leaves_a_source_owned_chain_alone(box: Box) -> None:
    """W5: the plugin is ahead of the package and pip cannot run (no git); the source chain must stay as it is."""
    config = box.config("cfg")
    assert box.install_into(config).returncode == 0
    chain = config / "hooks" / "ai-team-os"
    before = {path.relative_to(chain).as_posix(): path.read_bytes()
              for path in sorted(chain.rglob("*")) if path.is_file() and "__pycache__" not in path.parts}
    plugin = _plugin_root(box)
    no_git = box.tmp / "no-git-bin"
    no_git.mkdir()

    result = box.run([sys.executable, str(plugin / "hooks" / "auto_install.py")], config=config,
                     stdin=json.dumps({"session_id": "s", "source": "startup", "cwd": str(box.tmp)}),
                     CLAUDE_PLUGIN_ROOT=str(plugin), PATH=str(no_git))

    assert result.returncode == 0, result.stderr
    after = {path.relative_to(chain).as_posix(): path.read_bytes()
             for path in sorted(chain.rglob("*")) if path.is_file() and "__pycache__" not in path.parts}
    assert after == before
