param(
    [ValidateRange(2, 16)]
    [int]$SpiderWorkers = 12,
    [string]$ResultDirectory = "packages/tableflow-bench/extraction/results/spider2_dbt_deepseek_formal_r3_harness20_20260928"
)

$ErrorActionPreference = "Stop"
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
foreach ($name in @("SPIDER2_DBT_ROOT", "SPIDER2_DBT_EXECUTABLE", "SPIDER2_DBT_API_BASE", "SPIDER2_DBT_API_KEY")) {
    $value = [Environment]::GetEnvironmentVariable($name, "User")
    if ([string]::IsNullOrWhiteSpace($value)) { throw "Saved user environment variable $name is missing." }
    Set-Item -Path "Env:$name" -Value $value
}

$bridgeLauncher = Join-Path $PSScriptRoot "start_spider2_dbt_protocol_bridges.ps1"
$runner = Join-Path $PSScriptRoot "run_spider2_dbt_parallel_resumable.ps1"
& $bridgeLauncher -ReplaceExisting
if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) { throw "Could not start Spider2-DBT protocol bridges." }
$env:SPIDER2_DBT_CLAUDE_API_BASE = "http://127.0.0.1:4033/v1"
$env:SPIDER2_DBT_CODEX_API_BASE = "http://127.0.0.1:4034/v1"

& $runner -StartAt 1 -EndAt 67 -WorkerCount $SpiderWorkers -MaxActiveAgentTasks $SpiderWorkers `
    -Models @("deepseek-v4-flash") -Backends @("our", "claude-code", "codex") `
    -MaxTurns 20 -OurMaxTurns 20 -OurMaxOutputTokens 2400 -OurDisableProviderJsonMode `
    -MaxInfraRetries 1 -RequestTimeoutSeconds 180 -TransportRetries 1 -TaskTimeoutSeconds 1800 `
    -ResultDirectory $ResultDirectory -RunLabel "spider2_dbt_deepseek_formal_r3_harness20_20260928"
exit $LASTEXITCODE
