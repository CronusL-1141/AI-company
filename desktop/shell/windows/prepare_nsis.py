"""Adapt generated NSIS pages from Tauri CLI 2.13.0 before makensis reads them.

Upstream is tauri-apps/tauri, tag tauri-cli-v2.13.0, under
crates/tauri-bundler/src/bundle/windows/nsis (Apache-2.0 OR MIT).
"""

import os
import stat
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

_BUILD_SUBDIR = Path("x86_64-pc-windows-msvc", "release", "nsis", "x64")
_REINSTALL_FLAG = (
    '      ${IfThen} $UpdateMode = 1 ${|} StrCpy $UninstallCommand '
    '"$UninstallCommand /UPDATE" ${|} ; append /UPDATE'
)
_PRESERVE_ON_REPLACEMENT = """      ${If} $UpdateMode = 1
      ${OrIf} $VersionCompareResult <> 0
      ${OrIf} $PassiveMode = 1
        StrCpy $UninstallCommand "$UninstallCommand /UPDATE"
      ${EndIf}"""
_CONFIRM_WITHOUT_DATA_DELETION = """Var DeleteAppDataCheckboxState
Function un.ConfirmShow
FunctionEnd
Function un.ConfirmLeave
FunctionEnd
"""


def _direct(path: Path, file_type: Callable[[int], bool]) -> os.stat_result:
    info = path.lstat()
    if (not file_type(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError(f"Expected a direct NSIS build path: {path.name}")
    return info


def _read(path: Path) -> str:
    if _direct(path, stat.S_ISREG).st_nlink != 1:
        raise ValueError(f"Expected an unshared NSIS build file: {path.name}")
    return path.read_text(encoding="utf-8-sig")


def _write(path: Path, body: str) -> None:
    with tempfile.TemporaryDirectory(prefix=".nsis-", dir=path.parent) as folder:
        temporary = Path(folder) / path.name
        temporary.write_text(body, encoding="utf-8-sig", newline="\n")
        temporary.replace(path)


def _expect_order(path: Path, source: str, *anchors: str) -> None:
    if any(source.count(anchor) != 1 for anchor in anchors):
        raise ValueError(f"Unexpected Tauri NSIS template anchors in {path.name}")
    positions = [source.index(anchor) for anchor in anchors]
    if positions != sorted(positions):
        raise ValueError(f"Unexpected Tauri NSIS template order in {path.name}")


def prepare() -> None:
    cargo = Path(os.environ.get("CARGO_TARGET_DIR", ""))
    work = Path.cwd()
    if not cargo.is_absolute() or work.resolve() != cargo.resolve() / _BUILD_SUBDIR:
        raise ValueError("Expected the current Tauri NSIS build directory under CARGO_TARGET_DIR")
    _direct(cargo / ".aiteam-bundle-lock", stat.S_ISDIR)
    pages = work / "pages"
    _direct(pages, stat.S_ISDIR)

    installer = work / "installer.nsi"
    _expect_order(
        installer, _read(installer), 'installer-hooks.nsh"', r'!include "pages\reinstall.nsh"',
        r'!include "pages\uninstall-confirm.nsh"', "Section Uninstall", "!insertmacro NSIS_HOOK_PREUNINSTALL",
        r'Delete "$INSTDIR\${MAINBINARYNAME}.exe"',
        "${If} $DeleteAppDataCheckboxState = 1\n  ${AndIf} $UpdateMode <> 1",
        r'RmDir /r "$APPDATA\${BUNDLEID}"', r'RmDir /r "$LOCALAPPDATA\${BUNDLEID}"',
    )
    reinstall = pages / "reinstall.nsh"
    reinstall_source = _read(reinstall)
    _expect_order(
        reinstall, reinstall_source, _REINSTALL_FLAG, 'StrCpy $UninstallCommand "$UninstallCommand /P"',
        'StrCpy $UninstallCommand "$UninstallCommand _?=$PreviousInstallDir"',
        "ExecWait '$UninstallCommand' $UninstallExitCode\n    ${EndIf}",
    )
    confirm = pages / "uninstall-confirm.nsh"
    _expect_order(
        confirm, _read(confirm), "Var DeleteAppDataCheckboxState", "Function un.ConfirmShow",
        "${BM_SETCHECK}", "Function un.ConfirmLeave", "${BM_GETCHECK}",
    )

    _write(reinstall, reinstall_source.replace(_REINSTALL_FLAG, _PRESERVE_ON_REPLACEMENT))
    _write(confirm, _CONFIRM_WITHOUT_DATA_DELETION)


if __name__ == "__main__":
    try:
        prepare()
    except (OSError, ValueError) as error:
        sys.exit(f"AI Team OS NSIS preparation failed: {error}")
