# Uses the existing read-only BWS credential; no provisioning token required.
[CmdletBinding()]
param([string]$Config = 'config/config.yaml')

$ErrorActionPreference = 'Stop'
$repositoryRoot = Split-Path -Parent $PSScriptRoot
$pythonPath = Join-Path $repositoryRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $pythonPath)) {
    throw 'The project Python environment is missing. Set up .venv first; see README.md.'
}

Push-Location -LiteralPath $repositoryRoot
try {
    & $pythonPath -m src.secrets.google_clipboard --config $Config
    $utilityExitCode = $LASTEXITCODE
} finally {
    Pop-Location
}
exit $utilityExitCode
