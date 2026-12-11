"""Where the Codex CLI is found (aiteam.executables.find_codex), the one lookup its callers share."""

from __future__ import annotations

import os
import sys

import pytest

from aiteam import executables
from tests.unit._codex_installs import LOOKUP_ORDER, codex_installs, make_executable


@pytest.fixture
def installs(monkeypatch, tmp_path):
    return codex_installs(monkeypatch, tmp_path)


@pytest.mark.parametrize("winner", LOOKUP_ORDER)
def test_the_first_usable_install_in_order_wins(installs, winner):
    # Every later location holds a codex as well, so only the order can pick the winner.
    for name in LOOKUP_ORDER[LOOKUP_ORDER.index(winner):]:
        make_executable(installs.locations[name])
    assert executables.find_codex(installs.home) == installs.locations[winner]


def test_fixed_locations_are_listed_in_lookup_order(installs):
    fixed = [installs.locations[name] for name in LOOKUP_ORDER if not name.startswith("path")]
    assert executables.codex_candidates(installs.home) == fixed


def test_the_user_applications_folder_is_under_home(installs, monkeypatch, tmp_path):
    monkeypatch.setattr(executables, "CODEX_APPLICATION_DIRS", (str(tmp_path / "Applications"), "~/Applications"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    user_app = make_executable(tmp_path / "home/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex")
    make_executable(installs.locations["standalone"])
    assert executables.find_codex(installs.home) == user_app


def test_a_present_but_not_executable_install_is_skipped(installs):
    make_executable(installs.locations["system_new"], mode=0o644)
    make_executable(installs.locations["standalone"])
    assert executables.find_codex(installs.home) == installs.locations["standalone"]


def test_desktop_layouts_are_looked_at_only_on_macos(installs, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    for name in ("system_new", "system_old", "path"):
        make_executable(installs.locations[name])
    assert executables.find_codex(installs.home) == installs.locations["path"]


def test_relative_path_entries_are_not_searched(installs, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", os.pathsep.join(["", "path"]))
    make_executable(tmp_path / "codex")
    make_executable(installs.locations["path"])
    assert executables.find_codex(installs.home) is None


@pytest.mark.parametrize("configured", ["", "codex", "relative/codex", "/absent/codex", "not_executable"])
def test_an_invalid_override_is_an_error_and_never_falls_back(installs, tmp_path, monkeypatch, configured):
    for location in installs.locations.values():
        make_executable(location)
    if configured == "not_executable":
        configured = str(make_executable(tmp_path / "plain", mode=0o644))
    monkeypatch.setenv(executables.CODEX_ENV, configured)
    with pytest.raises(executables.ExecutableConfigError, match=executables.CODEX_ENV):
        executables.find_codex(installs.home)


def test_a_valid_override_is_used_alone(installs, monkeypatch, tmp_path):
    make_executable(installs.locations["system_new"])
    override = make_executable(tmp_path / "chosen" / "codex")
    monkeypatch.setenv(executables.CODEX_ENV, str(override))
    assert executables.find_codex(installs.home) == override


def test_nothing_installed_is_none(installs):
    assert executables.find_codex(installs.home) is None
