"""The OS release ships an optional Codex Window Discovery VSIX."""

from __future__ import annotations

import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
EXTENSION = ROOT / "integrations" / "vscode-codex-windows"
WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"
PACKAGER = EXTENSION / "build_vsix.py"


def test_tag_release_attaches_a_vsix_only_after_the_build_succeeds() -> None:
    # Given a public version tag with a new Release entry to create.
    release = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["release"]
    steps = release["steps"]
    publish = next(step for step in steps if "gh release create" in step.get("run", ""))
    # When the workflow processes the tag, it must run the packager before gh.
    build = next(
        (step for step in steps if "build_vsix.py" in step.get("run", "")),
        None,
    )
    assert build is not None, "the tag workflow must build the VSIX"
    assert steps.index(build) < steps.index(publish)
    assert build["if"] == publish["if"] == "steps.prepare.outputs.action == 'create'"
    assert not build.get("continue-on-error") and not publish.get("continue-on-error")
    # Then the Release creation uploads the exact artifact from that build.
    assert release["env"]["VSIX_NAME"] == "codex-windows.vsix"
    assert '"$RUNNER_TEMP/$VSIX_NAME"' in build["run"]
    assert '"$RUNNER_TEMP/$VSIX_NAME"' in publish["run"]


def test_an_invalid_vsix_cannot_be_handed_to_the_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Given vsce exits successfully but hands back an invalid archive.
    if sys.platform == "win32":
        pytest.skip("the npm stand-in is a Unix shell script")
    npm = tmp_path / "npm"
    npm.write_text('#!/bin/sh\nfor out do :; done\nprintf "invalid zip" > "$out"\n', encoding="utf-8")
    npm.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")
    artifact = tmp_path / "codex-windows.vsix"

    # When the release packager runs, it fails before exposing the artifact.
    result = subprocess.run(
        [sys.executable, str(PACKAGER), str(artifact)], capture_output=True, text=True, timeout=15, check=False,
    )
    assert result.returncode == 1
    assert "无效的 VSIX" in result.stderr
    assert not artifact.exists()


def test_codex_window_extension_runs_the_node_suite() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is needed for the optional VS Code extension")
    result = subprocess.run(
        [node, "--test", "--test-reporter=tap", "extension.test.js"], cwd=EXTENSION,
        capture_output=True, text=True, timeout=15, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert re.search(r"^# pass [1-9]\d*$", result.stdout, re.MULTILINE), result.stdout


def test_manual_release_command_builds_and_attaches_the_same_vsix(tmp_path: Path) -> None:
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    notes = tmp_path / "release notes.md"
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "release_notes.py"), version,
         "--repo", "owner/name", "--out", str(notes)],
        cwd=ROOT, capture_output=True, text=True, timeout=15, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    command = result.stdout.split("  python3 ", 1)[1].split("\n\n", 1)[0].replace("\\\n", " ")
    before, after = command.split(" && ")
    asset = str(tmp_path / "codex-windows.vsix")
    assert shlex.split(before) == [str(PACKAGER), asset]
    assert shlex.split(after)[:5] == ["gh", "release", "create", f"v{version}", asset]
