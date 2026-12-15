# Current-user NSIS install on a disposable GitHub-hosted Windows runner.
param([Parameter(Mandatory)][string] $Installer, [Parameter(Mandatory)][string] $Version)

$ErrorActionPreference = 'Stop'
if ($env:GITHUB_ACTIONS -ne 'true' -or $env:RUNNER_ENVIRONMENT -ne 'github-hosted') {
    throw 'This smoke test requires a fresh GitHub-hosted Windows runner.'
}
$root = Join-Path $env:RUNNER_TEMP ('AI Team OS 安装 ' + [guid]::NewGuid())
$medium = Join-Path $root 'application'
foreach ($name in @('HOME', 'USERPROFILE', 'LOCALAPPDATA', 'APPDATA', 'CLAUDE_CONFIG_DIR', 'CODEX_HOME', 'AITEAM_DATA_DIR')) {
    $directory = Join-Path $root $name
    New-Item -ItemType Directory -Path $directory | Out-Null
    [Environment]::SetEnvironmentVariable($name, $directory, 'Process')
}
$env:AITEAM_DB_PATH = Join-Path $env:AITEAM_DATA_DIR 'test.db'
$env:AITEAM_API_URL = $null
$env:PYTHONUTF8 = '1'
$application = Join-Path $medium 'aiteam-desktop.exe'
$launcher = Join-Path $medium 'payload\aiteam-app.exe'
$uninstaller = Join-Path $medium 'uninstall.exe'

# NSIS treats everything following /D= as the literal destination, including spaces.
$install = Start-Process -FilePath $Installer -ArgumentList "/S /D=$medium" -Wait -PassThru
if ($install.ExitCode -ne 0) { throw "Setup returned $($install.ExitCode)" }
foreach ($file in @($application, $launcher, $uninstaller)) {
    if (-not (Test-Path -LiteralPath $file -PathType Leaf)) { throw "Missing $file" }
}
$reported = & $launcher --version
if ($LASTEXITCODE -ne 0 -or "$reported" -notlike "*$Version*") { throw 'Unexpected installed version' }
& $launcher desktop --help
if ($LASTEXITCODE -ne 0) { throw 'Installed desktop command failed' }

# _?= keeps execution synchronous. The uninstaller can leave its own executable behind.
$remove = Start-Process -FilePath $uninstaller -ArgumentList "/S _?=$medium" -Wait -PassThru
if ($remove.ExitCode -ne 0) { throw "Uninstaller returned $($remove.ExitCode)" }
if ((Test-Path -LiteralPath $application) -or (Test-Path -LiteralPath $launcher)) {
    throw 'The installed program is still present'
}
