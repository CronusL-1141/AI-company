"""Resolve a native release signing policy before running any build tool."""

from collections.abc import Mapping

from .common import ENV_PREFIX, ReleaseSigner
from .common import run as run_release_command
from .linux import LinuxSigner
from .macos import MacSigner
from .windows import WindowsSigner

__all__ = ["ENV_PREFIX", "release_signer", "run_release_command"]


def release_signer(system: str, environment: Mapping[str, str]) -> ReleaseSigner:
    return {"Darwin": MacSigner, "Windows": WindowsSigner, "Linux": LinuxSigner}[system].from_env(environment)
