"""Shared boundaries for platform release signing commands."""

import re
import subprocess
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from pathlib import Path

from ..payload import PackagingError

ENV_PREFIX = "AITEAM_SIGN_"


def setting(environment: Mapping[str, str], name: str, pattern: str | None = None) -> str:
    variable = ENV_PREFIX + name
    value = environment.get(variable, "")
    if not value or value.strip() != value or any(c in value for c in "\r\n\0"):
        raise PackagingError(f"missing or invalid release signing setting {variable}")
    if pattern is not None and not re.fullmatch(pattern, value):
        raise PackagingError(f"invalid release signing setting {variable}")
    return value


def location(environment: Mapping[str, str], name: str, *, directory: bool = False) -> Path:
    path = Path(setting(environment, name))
    if not path.is_absolute() or not (path.is_dir() if directory else path.is_file()):
        raise PackagingError(f"invalid release signing location {ENV_PREFIX}{name}")
    return path


def run(
    step: str, command: Sequence[str | Path], environment: dict[str, str], *, cwd: Path | None = None,
) -> bytes:
    """Return output for validation. Diagnostics carry only the step and exit status."""
    try:
        result = subprocess.run(command, env=environment, cwd=cwd, check=True, capture_output=True)
    except subprocess.CalledProcessError as error:
        raise PackagingError(f"{step} failed (exit {error.returncode})") from None
    except OSError:
        raise PackagingError(f"{step} could not run") from None
    return result.stdout


class ReleaseSigner(ABC):
    def prepare(
        self, stage: Path, code: tuple[Path, ...], config: dict, environment: dict[str, str],
    ) -> None:
        """Prepare the staged payload and Tauri settings before bundling."""

    @abstractmethod
    def finalize(
        self, candidates: dict[str, Path], stage: Path, code: tuple[Path, ...],
        bundle_dir: Path, environment: dict[str, str],
    ) -> None:
        """Verify and complete signing before publishing the staged candidates."""
