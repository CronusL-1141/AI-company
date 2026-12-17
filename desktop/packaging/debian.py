"""Set the Debian package version before the release repository is indexed."""

import io
import re
import subprocess
import tarfile
import tempfile
from pathlib import Path

from .payload import PackagingError

_MEMBERS = ("debian-binary", "control.tar.gz", "data.tar.gz")


def _rewrite_control(source: Path, output: Path, original: str, expected: str) -> None:
    old_field, new_field = (f"Version: {version}".encode("ascii") for version in (original, expected))
    with tarfile.open(source, "r:gz") as bundle:
        members = bundle.getmembers()
        controls = [member for member in members if member.name == "control"]
        if len(controls) != 1 or not controls[0].isfile():
            raise PackagingError("expected one control file in the Tauri DEB")
        control = controls[0]
        with bundle.extractfile(control) as file:
            raw = file.read()
        field = re.compile(rb"^Version: .*$", re.MULTILINE)
        if field.findall(raw) != [old_field]:
            raise PackagingError(f"expected Version: {original} in the Tauri DEB")
        updated = field.sub(new_field, raw)
        control.size = len(updated)
        with tarfile.open(output, "w:gz") as rewritten:
            for member in members:
                data = io.BytesIO(updated) if member is control else bundle.extractfile(member)
                rewritten.addfile(member, data)


def rewrite_deb_version(installer: Path, version: str, expected: str, env: dict[str, str]) -> None:
    """Rewrite the control archive and retain the original compressed payload."""
    if expected == version:
        return

    members = subprocess.run(["bsdtar", "-tf", installer], env=env, check=True, capture_output=True)
    if members.stdout.decode("ascii").splitlines() != list(_MEMBERS):
        raise PackagingError("unexpected Tauri DEB archive members")
    with tempfile.TemporaryDirectory(prefix=".deb-version-", dir=installer.parent) as temporary:
        work = Path(temporary)
        subprocess.run(["bsdtar", "-xf", installer], cwd=work, env=env, check=True)
        control = work / "control.tar.gz"
        rewritten = work / "rewritten.tar.gz"
        try:
            _rewrite_control(control, rewritten, version, expected)
        except tarfile.TarError as error:
            raise PackagingError("invalid control archive in the Tauri DEB") from error
        rewritten.replace(control)
        candidate = work / "candidate.deb"
        # Keep the original data archive and file checksums intact.
        subprocess.run(["bsdtar", "--format=arsvr4", "-cf", candidate, *_MEMBERS], cwd=work, env=env, check=True)
        candidate.replace(installer)
