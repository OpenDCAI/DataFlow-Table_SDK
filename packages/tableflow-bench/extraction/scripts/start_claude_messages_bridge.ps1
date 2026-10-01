param(
    [string]$PythonExecutable = "python",
    [int]$Port = 4015,
    [string[]]$Models = @("gpt-5.6-terra", "deepseek-v4-flash")
)

$ErrorActionPreference = "Stop"

if (-not $env:BIRD_API_BASE -or -not $env:BIRD_API_KEY) {
    throw "Set BIRD_API_BASE and BIRD_API_KEY before starting the bridge."
}
if ($Models.Count -eq 0 -or $Models | Where-Object { [string]::IsNullOrWhiteSpace($_) }) {
    throw "Provide at least one model with -Models."
}

$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
$env:PYTHONPATH = "$projectRoot/src;$projectRoot/packages/tableflow-bench/extraction/src"
Write-Host "Starting localhost-only Claude Messages bridge on 127.0.0.1:$Port"
Write-Host "Models: $($Models -join ', ')"
& $PythonExecutable -m tableflow_bench.extraction.bird_interact.claude_messages_bridge `
    --port $Port `
    --models $Models
