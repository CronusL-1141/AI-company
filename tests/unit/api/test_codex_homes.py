import builtins
import os
from pathlib import Path

import pytest

from aiteam.api.codex_homes import same_storage


@pytest.fixture
def homes(tmp_path: Path) -> tuple[Path, Path]:
    writer = tmp_path / "active" / "account"
    reported = tmp_path / "reported" / "account"
    writer.mkdir(parents=True)
    reported.mkdir(parents=True)
    return writer, reported


def _sqlite_setting(home: Path, directory: str) -> None:
    (home / "config.toml").write_text(f'sqlite_home = "{directory}"\n', encoding="utf-8")


def test_equal_absolute_homes_can_be_checked_by_the_caller(tmp_path: Path) -> None:
    home = tmp_path / "not-created"
    assert same_storage(home, home)


def test_homes_that_alias_the_same_directory(homes: tuple[Path, Path], tmp_path: Path) -> None:
    writer, _ = homes
    alias = tmp_path / "home-alias"
    alias.symlink_to(writer, target_is_directory=True)

    assert same_storage(writer, alias)
    assert same_storage(alias, writer)


@pytest.mark.parametrize("share_sqlite", [False, True], ids=["sessions-only", "sessions-and-sqlite"])
def test_distinct_homes_with_the_same_sessions_directory(
    homes: tuple[Path, Path], share_sqlite: bool,
) -> None:
    writer, reported = homes
    (writer / "sessions").mkdir()
    (reported / "sessions").symlink_to(writer / "sessions", target_is_directory=True)
    if share_sqlite:
        _sqlite_setting(reported, writer.as_posix())

    assert same_storage(writer, reported)
    assert same_storage(reported, writer)


def test_distinct_homes_with_the_same_configured_sqlite_directory(
    homes: tuple[Path, Path], tmp_path: Path,
) -> None:
    writer, reported = homes
    (tmp_path / "sqlite").mkdir()
    (tmp_path / "sqlite-alias").symlink_to(tmp_path / "sqlite", target_is_directory=True)
    _sqlite_setting(writer, "../../sqlite")
    _sqlite_setting(reported, "../../sqlite-alias")
    (reported / "config.toml").rename(reported / "linked-config.toml")
    (reported / "config.toml").symlink_to("linked-config.toml")

    assert same_storage(writer, reported)
    assert same_storage(reported, writer)


def test_same_folder_name_is_not_storage_evidence(homes: tuple[Path, Path]) -> None:
    writer, reported = homes
    (writer / "sessions").mkdir()
    (reported / "sessions").mkdir()

    assert not same_storage(writer, reported)
    assert not same_storage(reported, writer)


def test_relative_roots_and_overrides_have_no_known_working_directory(
    homes: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    writer, reported = homes
    monkeypatch.chdir(writer.parent)

    assert not same_storage(writer, Path(writer.name))
    assert not same_storage(Path(writer.name), Path(writer.name))
    assert not same_storage(writer, reported, sqlite_home=Path("../reported/account"))


def test_sqlite_environment_override_belongs_to_the_current_writer(homes: tuple[Path, Path]) -> None:
    writer, reported = homes

    assert same_storage(writer, reported, sqlite_home=reported)
    assert not same_storage(reported, writer, sqlite_home=reported)


def test_api_environment_provides_no_sqlite_override(
    homes: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    writer, reported = homes
    shared = tmp_path / "common-sqlite"
    shared.mkdir()
    monkeypatch.setenv("CODEX_SQLITE_HOME", str(shared))

    assert not same_storage(writer, reported)
    assert not same_storage(writer, reported, sqlite_home=shared)


def test_top_level_config_takes_priority_over_writer_override(
    homes: tuple[Path, Path], tmp_path: Path,
) -> None:
    writer, reported = homes
    state = tmp_path / "state"
    state.mkdir()
    (writer / "config.toml").write_text('[other]\nsqlite_home = "../../state"\n', encoding="utf-8")
    assert same_storage(writer, reported, sqlite_home=reported)

    _sqlite_setting(writer, "../../state")
    assert not same_storage(writer, reported, sqlite_home=reported)

    _sqlite_setting(reported, "../../state")
    assert same_storage(writer, reported, sqlite_home=reported)


@pytest.mark.parametrize(
    "invalid",
    [
        "malformed", "integer", "bad-encoding", "bad-path", "directory", "dangling-link", "too-large", "tilde-path",
    ],
)
def test_unknown_config_cannot_establish_sqlite_equivalence(
    invalid: str, homes: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    writer, reported = homes
    config = writer / "config.toml"
    if invalid == "directory":
        config.mkdir()
    elif invalid == "dangling-link":
        config.symlink_to(tmp_path / "absent-config")
    elif invalid == "too-large":
        config.write_text(f'sqlite_home = "{reported.as_posix()}"\n#' + "x" * 1024 * 1024, encoding="utf-8")
    elif invalid == "tilde-path":
        monkeypatch.setenv("HOME", str(reported.parent))
        monkeypatch.setenv("USERPROFILE", str(reported.parent))
        _sqlite_setting(writer, "~/" + reported.name)
    else:
        config.write_bytes({
            "malformed": b"sqlite_home = [",
            "integer": b"sqlite_home = 42",
            "bad-path": b'sqlite_home = "\\u0000"',
            "bad-encoding": b"#\xff",
        }[invalid])

    assert not same_storage(writer, reported, sqlite_home=reported)
    _sqlite_setting(reported, "../../active/account")
    assert not same_storage(writer, reported)
    assert not same_storage(reported, writer)


@pytest.mark.parametrize("kind", ["absent", "file"])
def test_storage_locations_require_real_directories(
    kind: str, homes: tuple[Path, Path], tmp_path: Path,
) -> None:
    writer, reported = homes
    shared = tmp_path / "unusable-storage"
    if kind == "file":
        shared.touch()
    for home in homes:
        (home / "sessions").symlink_to(shared, target_is_directory=True)
        _sqlite_setting(home, "../../unusable-storage")

    assert not same_storage(writer, reported)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFOs require POSIX")
def test_special_config_is_never_opened(homes: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    writer, reported = homes
    config = writer / "config.toml"
    os.mkfifo(config)
    original = builtins.open

    def reject_fifo(path, *args, **kwargs):
        # A regression would otherwise block indefinitely opening this real FIFO.
        assert path != config
        return original(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", reject_fifo)
    assert not same_storage(writer, reported, sqlite_home=reported)
