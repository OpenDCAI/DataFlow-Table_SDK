param(
    [string]$PythonExecutable = "python",
    [int]$Port = 4017,
    [string[]]$Models = @("deepseek-v4-flash"),
    [switch]$DisableBirdFunctionInjection,
    [switch]$RestoreBirdMcpCalls,
    [switch]$EnableWorkspaceTools,
    [ValidateRange(0, 200)]
    [int]$MaxWorkspaceToolCalls = 0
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
Write-Host "Starting localhost-only Codex Responses bridge on 127.0.0.1:$Port"
Write-Host "Models: $($Models -join ', ')"
$arguments = @(
    "-m", "tableflow_bench.extraction.bird_interact.codex_responses_bridge",
    "--port", "$Port", "--models"
) + $Models
if ($DisableBirdFunctionInjection) { $arguments += "--disable-bird-function-injection" }
if ($RestoreBirdMcpCalls) { $arguments += "--restore-bird-mcp-calls" }
if ($EnableWorkspaceTools) { $arguments += "--enable-workspace-tools" }
if ($MaxWorkspaceToolCalls -gt 0) {
    $arguments += @("--max-workspace-tool-calls", "$MaxWorkspaceToolCalls")
}
& $PythonExecutable @arguments
