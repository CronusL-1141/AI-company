"""Windows packaging contracts checked without running an installer."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

DESKTOP = Path(__file__).resolve().parents[3] / "desktop"
TRIPLE = "x86_64-pc-windows-msvc"
ORIGINAL_FLAG = (
    '      ${IfThen} $UpdateMode = 1 ${|} StrCpy $UninstallCommand '
    '"$UninstallCommand /UPDATE" ${|} ; append /UPDATE'
)
CONFIRM_PAGE = """Var DeleteAppDataCheckboxState
Function un.ConfirmShow
  SendMessage $DeleteAppDataCheckbox ${BM_SETCHECK} ${BST_CHECKED} 0
FunctionEnd
Function un.ConfirmLeave
  SendMessage $DeleteAppDataCheckbox ${BM_GETCHECK} 0 0 $DeleteAppDataCheckboxState
FunctionEnd
"""


@pytest.fixture
def nsis_build(tmp_path):
    cargo = tmp_path / "temporary build 版本"
    work = cargo / TRIPLE / "release" / "nsis" / "x64"
    pages = work / "pages"
    pages.mkdir(parents=True)
    (cargo / ".aiteam-bundle-lock").mkdir()
    (work / "installer.nsi").write_text(
        '!include "stage/windows/installer-hooks.nsh"\n'
        '!include "pages\\reinstall.nsh"\n'
        '!include "pages\\uninstall-confirm.nsh"\n'
        'Section Uninstall\n  !insertmacro NSIS_HOOK_PREUNINSTALL\n'
        '  Delete "$INSTDIR\\${MAINBINARYNAME}.exe"\n'
        '  ${If} $DeleteAppDataCheckboxState = 1\n  ${AndIf} $UpdateMode <> 1\n'
        '    RmDir /r "$APPDATA\\${BUNDLEID}"\n    RmDir /r "$LOCALAPPDATA\\${BUNDLEID}"\n'
        '  ${EndIf}\nSectionEnd\n',
        encoding="utf-8-sig",
    )
    reinstall = pages / "reinstall.nsh"
    reinstall.write_text(
        '    ${Else}\n' + ORIGINAL_FLAG + '\n'
        '      ${IfThen} $PassiveMode = 1 ${|} StrCpy $UninstallCommand "$UninstallCommand /P" ${|}\n'
        '      StrCpy $UninstallCommand "$UninstallCommand _?=$PreviousInstallDir"\n'
        '      ExecWait \'$UninstallCommand\' $UninstallExitCode\n    ${EndIf}\n',
        encoding="utf-8-sig",
    )
    confirm = pages / "uninstall-confirm.nsh"
    confirm.write_text(CONFIRM_PAGE, encoding="utf-8-sig")
    return cargo, work, reinstall, confirm


def run_build_hook(cargo, work):
    # The build hook needs a Cargo target and runs without runtime settings or credentials.
    env = {key: str(cargo) for key in ("HOME", "USERPROFILE", "TMPDIR", "TMP", "TEMP")}
    env.update(
        CARGO_TARGET_DIR=str(cargo), AITEAM_DATA_DIR=str(cargo / "data"), AITEAM_DB_PATH=str(cargo / "data/test.db"),
        CLAUDE_CONFIG_DIR=str(cargo / "claude"), CODEX_HOME=str(cargo / "codex"),
    )
    if os.name == "nt":
        env["SystemRoot"] = os.environ["SystemRoot"]
    return subprocess.run(
        [sys.executable, "-I", "-B", str(DESKTOP / "shell/windows/prepare_nsis.py")],
        cwd=work, env=env, capture_output=True, text=True, encoding="utf-8", check=False,
    )


def test_windows_candidate_installs_for_current_user_with_offline_webview():
    # Given the standard staged payload, the build reaches the installer hook via its Windows config.
    bundle = json.loads((DESKTOP / "packaging/windows.conf.json").read_text())["bundle"]
    assert bundle["createUpdaterArtifacts"] is False
    assert bundle["windows"]["webviewInstallMode"] == {"type": "offlineInstaller", "silent": True}
    nsis = bundle["windows"]["nsis"]
    assert nsis["installMode"] == "currentUser"
    hooks = DESKTOP / "shell" / nsis["installerHooks"]
    assert hooks.is_file()
    source = hooks.read_text(encoding="utf-8")
    assert "!macro NSIS_HOOK_POSTINSTALL" not in source
    assert r'''!execute '"$%AITEAM_PACKAGING_PYTHON%" -I -B "${TAURIDIR}\windows\prepare_nsis.py"' = 0''' in source


def test_upgrade_and_passive_reinstall_preserve_integration(nsis_build):
    # The Tauri page may call the old uninstaller. It must mark a replacement before launching it.
    cargo, work, reinstall, _ = nsis_build
    result = run_build_hook(cargo, work)
    assert result.returncode == 0, result.stderr
    stage = reinstall.read_text(encoding="utf-8-sig")
    assert re.search(
        r'\$\{If\} \$UpdateMode = 1\s+'
        r'\$\{OrIf\} \$VersionCompareResult <> 0\s+'
        r'\$\{OrIf\} \$PassiveMode = 1\s+'
        r'StrCpy \$UninstallCommand "\$UninstallCommand /UPDATE"\s+'
        r'\$\{EndIf\}\n[^\n]+ /P"[^\n]+\n[^\n]+ _\?=\$PreviousInstallDir"\s+ExecWait',
        stage,
    )
    assert ORIGINAL_FLAG not in stage


def test_full_removal_has_no_delete_data_option(nsis_build):
    # The regular Windows confirmation remains, while its custom data deletion control is absent.
    cargo, work, _, confirm = nsis_build
    result = run_build_hook(cargo, work)
    assert result.returncode == 0, result.stderr
    page = confirm.read_text(encoding="utf-8-sig")
    assert "Var DeleteAppDataCheckboxState" in page
    assert "Function un.ConfirmShow" in page
    assert "Function un.ConfirmLeave" in page
    assert "SendMessage" not in page


def test_template_drift_fails_before_changing_pages(nsis_build):
    cargo, work, reinstall, confirm = nsis_build
    old = reinstall.read_bytes()
    confirm.write_text(CONFIRM_PAGE * 2, encoding="utf-8-sig")

    result = run_build_hook(cargo, work)

    assert result.returncode != 0
    assert "uninstall-confirm.nsh" in result.stderr
    assert reinstall.read_bytes() == old
    assert confirm.read_text(encoding="utf-8-sig") == CONFIRM_PAGE * 2


def test_build_refuses_to_ship_a_cleanup_hook_after_the_first_deletion(nsis_build):
    cargo, work, reinstall, confirm = nsis_build
    installer = work / "installer.nsi"
    source = installer.read_text(encoding="utf-8-sig")
    hook = '  !insertmacro NSIS_HOOK_PREUNINSTALL\n'
    installer.write_text(source.replace(hook, "").replace("SectionEnd", hook + "SectionEnd"), encoding="utf-8-sig")
    old = reinstall.read_bytes(), confirm.read_bytes()

    result = run_build_hook(cargo, work)

    assert result.returncode != 0
    assert "Unexpected Tauri NSIS template order in installer.nsi" in result.stderr
    assert (reinstall.read_bytes(), confirm.read_bytes()) == old


def test_build_hook_refuses_a_different_cargo_tree(nsis_build, tmp_path):
    _, work, reinstall, _ = nsis_build
    old = reinstall.read_bytes()

    result = run_build_hook(tmp_path, work)

    assert result.returncode != 0
    assert "NSIS build directory" in result.stderr
    assert reinstall.read_bytes() == old


def test_build_hook_refuses_linked_upstream_files(nsis_build, tmp_path):
    cargo, work, reinstall, _ = nsis_build
    original = tmp_path / "upstream-reinstall.nsh"
    reinstall.rename(original)
    os.link(original, reinstall)
    old = original.read_bytes()

    result = run_build_hook(cargo, work)

    assert result.returncode != 0
    assert "unshared NSIS build file: reinstall.nsh" in result.stderr
    assert original.read_bytes() == old


def test_uninstaller_uses_only_the_installed_medium_and_blocks_on_failure():
    # Plain and silent removals wait for the same launcher. Only an exit of zero permits deletion.
    hooks = (DESKTOP / "shell/windows/installer-hooks.nsh").read_text(encoding="utf-8")
    assert re.search(
        r'!macro NSIS_HOOK_PREUNINSTALL\s+'
        r'StrCpy \$DeleteAppDataCheckboxState 0\s+'
        r'\$\{If\} \$UpdateMode <> 1\s+'
        r'nsExec::Exec \'"\$INSTDIR\\payload\\aiteam-app\.exe" desktop uninstall --installer\'\s+'
        r'Pop (\$\w+)\s+'
        r'\$\{If\} \1 != "0"',
        hooks,
    )
    assert re.search(
        r'\$\{If\} \$\{Silent\}\s+!insertmacro WriteErrorToConsole [^\n]+\s+'
        r'\$\{Else\}\s+MessageBox MB_OK\|MB_ICONSTOP [^\n]+\s+'
        r'\$\{EndIf\}\s+SetErrorLevel 2\s+Abort',
        hooks,
    )
