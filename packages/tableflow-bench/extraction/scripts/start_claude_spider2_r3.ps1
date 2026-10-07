param(
    [ValidateRange(2, 16)]
    [int]$WorkerCount = 8,
    [string]$ResultDirectory = "packages/tableflow-bench/extraction/results/spider2_dbt_claude_sonnet_formal_r3_harness20_20261001_v2"
)

$ErrorActionPreference = "Stop"
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
$resultRoot = if ([IO.Path]::IsPathRooted($ResultDirectory)) { $ResultDirectory } else { Join-Path $projectRoot $ResultDirectory }
New-Item -ItemType Directory -Force -Path $resultRoot | Out-Null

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

& (Join-Path $PSScriptRoot "start_spider2_dbt_openai_forwarder.ps1") `
    -Models @("claude-sonnet-5") -ReplaceExisting `
    -UsageLedgerPath (Join-Path $resultRoot "usage-ledger/our-forwarder.jsonl")
& (Join-Path $PSScriptRoot "start_spider2_dbt_protocol_bridges.ps1") -Models @("claude-sonnet-5") -ReplaceExisting

$env:SPIDER2_DBT_OUR_API_BASE = "http://127.0.0.1:4035/v1"
$env:SPIDER2_DBT_CLAUDE_API_BASE = "http://127.0.0.1:4033/v1"
$env:SPIDER2_DBT_CODEX_API_BASE = "http://127.0.0.1:4034/v1"

& (Join-Path $PSScriptRoot "run_spider2_dbt_parallel_resumable.ps1") `
    -WorkerCount $WorkerCount -MaxActiveAgentTasks $WorkerCount `
    -Models @("claude-sonnet-5") -Backends @("our", "claude-code", "codex") `
    -MaxTurns 20 -OurMaxTurns 20 -OurMaxOutputTokens 1600 -OurDisableProviderJsonMode `
    -MaxInfraRetries 1 -StopOnProviderCapacityFailure -ConsecutiveInfraFailureLimit 3 `
    -RequestTimeoutSeconds 600 -TransportRetries 0 -TaskTimeoutSeconds 1800 `
    -ResultDirectory $resultRoot -RunLabel (Split-Path -Leaf $resultRoot)
