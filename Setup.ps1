$ErrorActionPreference = 'Stop'
Push-Location $PSScriptRoot
try {
    if (-not (Test-Path '.venv\Scripts\python.exe')) {
        uv venv --python 3.12 .venv
        if ($LASTEXITCODE) { throw 'Could not create the Skydeck environment.' }
    }
    uv pip install --python .venv\Scripts\python.exe -e '.[gpu,dev]'
    if ($LASTEXITCODE) { throw 'Could not install Skydeck.' }
} finally {
    Pop-Location
}
