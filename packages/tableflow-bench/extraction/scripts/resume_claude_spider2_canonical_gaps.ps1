param(
    [Parameter(Mandatory = $true)]
    [string]$ResultDirectory,
    [ValidateRange(2, 8)]
    [int]$WorkerCount = 4
)

$ErrorActionPreference = "Stop"
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
$resultRoot = (Resolve-Path $ResultDirectory).Path
$statePath = Join-Path $resultRoot "parallel_queue_state.json"
$state = Get-Content -Raw -LiteralPath $statePath | ConvertFrom-Json

# The canonical state is the source of truth after a partial parallel batch.
# Rebuilding workers from it lets the normal --resume logic skip every valid
# record and execute only missing or still-infrastructure-failed backend tasks.
$gaps = @($state.recovery_missing) + @($state.recovery_infra)
if (-not $gaps.Count) {
    Write-Host "No Spider2-DBT canonical recovery gaps remain."
    exit 0
}
$taskIds = @($gaps | ForEach-Object { ($_ -split "/")[-1] } | Select-Object -Unique)

foreach ($name in @("SPIDER2_DBT_ROOT", "SPIDER2_DBT_EXECUTABLE", "SPIDER2_DBT_API_BASE", "SPIDER2_DBT_API_KEY")) {
    $value = [Environment]::GetEnvironmentVariable($name, "User")
    if ([string]::IsNullOrWhiteSpace($value)) { throw "Missing user environment variable $name." }
    Set-Item -Path "Env:$name" -Value $value
}

$env:PYTHONPATH = "$projectRoot/src;$projectRoot/packages/tableflow-bench/extraction/src"
$env:HTTP_PROXY = "http://127.0.0.1:7897"
$env:HTTPS_PROXY = $env:HTTP_PROXY
$env:http_proxy = $env:HTTP_PROXY
$env:https_proxy = $env:HTTP_PROXY
$env:NO_PROXY = "127.0.0.1,localhost"
$env:no_proxy = $env:NO_PROXY
$env:SPIDER2_DBT_OUR_API_BASE = "http://127.0.0.1:4035/v1"
$env:SPIDER2_DBT_CLAUDE_API_BASE = "http://127.0.0.1:4033/v1"
$env:SPIDER2_DBT_CODEX_API_BASE = "http://127.0.0.1:4034/v1"

& (Join-Path $PSScriptRoot "run_spider2_dbt_parallel_resumable.ps1") `
    -WorkerCount $WorkerCount -MaxActiveAgentTasks $WorkerCount `
    -TaskIds $taskIds -Models @("claude-sonnet-5") -Backends @("our", "claude-code", "codex") `
    -MaxTurns 20 -OurMaxTurns 20 -OurMaxOutputTokens 1600 -OurDisableProviderJsonMode `
    -MaxInfraRetries 1 -StopOnProviderCapacityFailure -ConsecutiveInfraFailureLimit 3 `
    -RequestTimeoutSeconds 600 -TransportRetries 0 -TaskTimeoutSeconds 1800 `
    -ResultDirectory $resultRoot -RunLabel (Split-Path -Leaf $resultRoot)
