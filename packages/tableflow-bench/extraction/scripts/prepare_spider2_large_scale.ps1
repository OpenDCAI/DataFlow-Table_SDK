param(
    [string]$PythonExecutable = "python",
    [string]$SpiderRoot = $env:SPIDER2_ROOT,
    [string]$BigQueryCredential = $env:SPIDER2_BIGQUERY_CREDENTIAL,
    [string]$SnowflakeCredential = $env:SPIDER2_SNOWFLAKE_CREDENTIAL,
    [string]$PreflightOutput = "packages/tableflow-bench/extraction/preflight/spider2_lite_547_preflight.json"
)

$ErrorActionPreference = "Stop"
if (-not $SpiderRoot) {
    throw "Set SPIDER2_ROOT to your local official Spider2 repository before running preflight."
}

$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
$data = Join-Path $SpiderRoot "spider2-lite/spider2-lite.jsonl"
$manifest = Join-Path $projectRoot "packages/tableflow-bench/extraction/manifests/spider2_lite_547_seed20260823.json"
$output = Join-Path $projectRoot $PreflightOutput
$env:PYTHONPATH = "$projectRoot/src;$projectRoot/packages/tableflow-bench/extraction/src"

foreach ($requiredPath in @($data, $manifest)) {
    if (-not (Test-Path -LiteralPath $requiredPath)) {
        throw "Required Spider input is missing: $requiredPath"
    }
}

& $PythonExecutable -m tableflow_bench.extraction.spider2.cli preflight `
    --data $data `
    --manifest $manifest `
    --spider-root (Join-Path $SpiderRoot "spider2-lite") `
    --bigquery-credential $BigQueryCredential `
    --snowflake-credential $SnowflakeCredential `
    --output $output
if ($LASTEXITCODE -ne 0) {
    throw "Spider 2.0-Lite preflight failed. Inspect $output; do not start the formal run."
}
Write-Host "Spider 2.0-Lite preflight passed: $output"
