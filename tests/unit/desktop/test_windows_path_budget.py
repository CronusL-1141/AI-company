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
    target = "x86_64-pc-windows-msvc"
    builds = candidate_ids(identity, target)
    assert builds["payload"] == identity.build_id(target)
    assert len(set(builds.values())) == 2
    local = "C:/Users/" + "用" * 9 + " " + "户" * 10 + "/AppData/Local/"
    for name, build_id in builds.items():
        check_path_lengths(_payload(tmp_path / name, f"versions/{build_id}/{DEEPEST}"))
        for folder in ("desktop/versions", "abcdefgh/versions", "desktop/abcdefgh"):
            full = f"{local}Programs/AI Team OS/{folder}/{build_id}/{DEEPEST}"
            assert len(full.encode("utf-16-le")) // 2 <= 239, full


def test_budget_counts_utf16_units_and_the_extra_install_staging_character(tmp_path):
    # 73 units for the longest root and a separator. Reserve 20 below MAX_PATH - 1.
    fits = "x" * 164 + "\U0001f4c4"
    check_path_lengths(_payload(tmp_path / "ok", fits))
    with pytest.raises(BuildError, match="Path too long"):
        check_path_lengths(_payload(tmp_path / "too-long", fits + "a"))


def test_a_path_beyond_the_budget_stops_the_build_and_names_the_file(tmp_path):
    fits = "versions/" + "d" * 100 + "/" + "f" * (WINDOWS_PATH_BUDGET - 110)
    check_path_lengths(_payload(tmp_path / "fits", fits))
    with pytest.raises(BuildError, match=fits + "x"):
        check_path_lengths(_payload(tmp_path / "over", fits + "x"))


def test_build_ids_tell_apart_every_signing_mode_and_target():
    builds = [Build(__version__, "f" * 40, signing, "0" * 64) for signing in ("none", "release")]
    assert len({build.build_id(target) for build, target in product(builds, TARGETS)}) == 2 * len(TARGETS)
