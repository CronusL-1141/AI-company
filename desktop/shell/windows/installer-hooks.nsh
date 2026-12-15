; Tauri 2.13.0 includes this before loading its generated page includes.
!execute '"$%AITEAM_PACKAGING_PYTHON%" -I -B "${TAURIDIR}\windows\prepare_nsis.py"' = 0

!define MUI_UNCONFIRMPAGE_TEXT_TOP "This removes AI Team OS and its desktop integration. Your database and source files are kept."
!define AITEAM_UNINSTALL_BLOCKED "AI Team OS could not finish uninstalling. Let running tasks finish and close programs using AI Team OS, then retry. If it still fails, run aiteam-app desktop repair."

Var AiteamUninstallExitCode

!macro NSIS_HOOK_PREUNINSTALL
  StrCpy $DeleteAppDataCheckboxState 0
  ${If} $UpdateMode <> 1
    nsExec::Exec '"$INSTDIR\payload\aiteam-app.exe" desktop uninstall --installer'
    Pop $AiteamUninstallExitCode
    ${If} $AiteamUninstallExitCode != "0"
      ${If} ${Silent}
        !insertmacro WriteErrorToConsole "${AITEAM_UNINSTALL_BLOCKED}$\n"
      ${Else}
        MessageBox MB_OK|MB_ICONSTOP "${AITEAM_UNINSTALL_BLOCKED}"
      ${EndIf}
      SetErrorLevel 2
      Abort "${AITEAM_UNINSTALL_BLOCKED}"
    ${EndIf}
  ${EndIf}
!macroend
