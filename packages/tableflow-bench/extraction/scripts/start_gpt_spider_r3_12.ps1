param(
    [string]$ResultDirectory = "packages/tableflow-bench/extraction/results/spider2_dbt_gpt_terra_formal_r3_harness20_fresh12_20260929"
)

$ErrorActionPreference = "Stop"
$env:SPIDER2_DBT_OUR_API_BASE = "http://127.0.0.1:4035/v1"

& (Join-Path $PSScriptRoot "run_spider2_dbt_parallel_resumable.ps1") `
    -WorkerCount 12 `
    -MaxActiveAgentTasks 12 `
    -Models @("gpt-5.6-terra") `
    -Backends @("our", "claude-code", "codex") `
    -MaxTurns 20 `
    -OurMaxTurns 20 `
    -OurMaxOutputTokens 1600 `
    -OurDisableProviderJsonMode `
    -CompletionGraceTurns 0 `
    -MaxInfraRetries 3 `
    -StopOnProviderCapacityFailure `
    -RequestTimeoutSeconds 180 `
    -TransportRetries 0 `
    -TaskTimeoutSeconds 600 `
    -ConsecutiveInfraFailureLimit 3 `
    -ResultDirectory $ResultDirectory `
    -RunLabel "spider2_dbt_gpt_terra_formal_r3_harness20_fresh12_20260929"
