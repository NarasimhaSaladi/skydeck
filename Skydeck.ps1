$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path $python)) {
    throw 'Run .\Setup.ps1 first.'
}
& $python -m skydeck.app
exit $LASTEXITCODE
