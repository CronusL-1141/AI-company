"""A payload has to fit Windows' 260-character paths wherever the user installs it."""

from itertools import product

import pytest

from aiteam import __version__
from desktop.build import WINDOWS_PATH_BUDGET, BuildError, check_path_lengths
from desktop.packaging import TARGETS
from desktop.release.manifest import Build
from desktop.release.native import candidate_ids

# The deepest file of the locked dependencies, from the installer build that Windows refused.
DEEPEST = (
    "python/Lib/site-packages/anthropic/types/beta/organization/claude_code/managed_settings/"
    "beta_claude_code_managed_settings_organization_mode_param.py"
)


def _payload(root, relative):
    (root / relative).parent.mkdir(parents=True)
    (root / relative).touch()
    return root


def test_release_payloads_fit_below_the_longest_windows_account_name(tmp_path):
    identity = Build(__version__, "f" * 40, "none", "0" * 64)
    for name, build_id in candidate_ids(identity, "x86_64-pc-windows-msvc").items():
        check_path_lengths(_payload(tmp_path / name, f"versions/{build_id}/{DEEPEST}"))


def test_a_path_beyond_the_budget_stops_the_build_and_names_the_file(tmp_path):
    fits = "versions/" + "d" * 100 + "/" + "f" * (WINDOWS_PATH_BUDGET - 110)
    check_path_lengths(_payload(tmp_path / "fits", fits))
    with pytest.raises(BuildError, match=fits + "x"):
        check_path_lengths(_payload(tmp_path / "over", fits + "x"))


def test_build_ids_tell_apart_every_signing_mode_and_target():
    builds = [Build(__version__, "f" * 40, signing, "0" * 64) for signing in ("none", "release")]
    assert len({build.build_id(target) for build, target in product(builds, TARGETS)}) == 2 * len(TARGETS)
