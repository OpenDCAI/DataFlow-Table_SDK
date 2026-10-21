param([string]$PythonVersion = '3.12')

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Push-Location $root
try {
    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
        throw 'Install uv before running this setup script.'
    }
    if (-not (Test-Path -LiteralPath '.venv\Scripts\python.exe')) {
        uv venv --python $PythonVersion .venv
        if ($LASTEXITCODE -ne 0) { throw 'Virtual environment creation failed.' }
    }
    uv pip install --python .venv\Scripts\python.exe -r requirements-extraction-dev.lock
    if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }
    uv pip check --python .venv\Scripts\python.exe
    if ($LASTEXITCODE -ne 0) { throw 'Dependency consistency check failed.' }
    Write-Host 'Environment ready. Run scripts\check_extraction_dev.ps1 for offline smoke tests.'
}
finally {
    Pop-Location
}
