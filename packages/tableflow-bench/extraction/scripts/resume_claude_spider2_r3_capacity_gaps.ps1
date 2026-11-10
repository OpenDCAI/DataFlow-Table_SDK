param(
    [string]$ResultDirectory = "packages/tableflow-bench/extraction/results/spider2_dbt_claude_sonnet_formal_r3_harness20_20261001_v2",
    [string[]]$WorkerLabels = @("worker-03", "worker-04"),
    [switch]$ReuseRunningBridges
)

$ErrorActionPreference = "Stop"
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
$resultRoot = if ([IO.Path]::IsPathRooted($ResultDirectory)) { $ResultDirectory } else { Join-Path $projectRoot $ResultDirectory }

foreach ($name in @("SPIDER2_DBT_ROOT", "SPIDER2_DBT_EXECUTABLE", "SPIDER2_DBT_API_BASE", "SPIDER2_DBT_API_KEY")) {
    $value = [Environment]::GetEnvironmentVariable($name, "User")
    if ([string]::IsNullOrWhiteSpace($value)) { throw "Missing persisted environment variable: $name" }
    Set-Item -Path "Env:$name" -Value $value
}

$env:PYTHONPATH = "$projectRoot/src;$projectRoot/packages/tableflow-bench/extraction/src"
$env:HTTP_PROXY = "http://127.0.0.1:7897"
$env:HTTPS_PROXY = $env:HTTP_PROXY
$env:http_proxy = $env:HTTP_PROXY
$env:https_proxy = $env:HTTP_PROXY
$env:NO_PROXY = "127.0.0.1,localhost"
$env:no_proxy = $env:NO_PROXY

if (-not $ReuseRunningBridges) {
    & (Join-Path $PSScriptRoot "start_spider2_dbt_openai_forwarder.ps1") `
        -Models @("claude-sonnet-5") -ReplaceExisting `
        -UsageLedgerPath (Join-Path $resultRoot "usage-ledger/our-forwarder.jsonl")
    & (Join-Path $PSScriptRoot "start_spider2_dbt_protocol_bridges.ps1") -Models @("claude-sonnet-5") -ReplaceExisting
}
$env:SPIDER2_DBT_OUR_API_BASE = "http://127.0.0.1:4035/v1"
$env:SPIDER2_DBT_CLAUDE_API_BASE = "http://127.0.0.1:4033/v1"
$env:SPIDER2_DBT_CODEX_API_BASE = "http://127.0.0.1:4034/v1"

$runner = Join-Path $PSScriptRoot "run_spider2_dbt_resumable.ps1"
$workers = @(
    @{ label = "worker-03"; task_ids = @("asana001", "netflix001", "tickit002", "movie_recomm001", "tpch001", "apple_store001", "workday001", "twilio001", "quickbooks001") },
    @{ label = "worker-04"; task_ids = @("shopify001", "workday002", "activity001", "quickbooks003", "salesforce001", "jira001", "f1003", "intercom001") }
)
$workers = @($workers | Where-Object { $_.label -in $WorkerLabels })
if (-not $workers.Count) { throw "No selected recovery workers." }

$processes = @()
foreach ($worker in $workers) {
    $workerRoot = Join-Path $resultRoot "workers/$($worker.label)"
    $ids = ($worker.task_ids | ForEach-Object { "'$_'" }) -join ", "
    # Recovery must finish the remaining queue even if the provider emits an
    # isolated 503/524. Such records remain auditable infra failures; they do
    # not become correct answers or trigger a rerun of completed tasks.
    $command = "& '$runner' -StartAt 1 -EndAt $($worker.task_ids.Count) -TaskIds @($ids) -Models @('claude-sonnet-5') -Backends @('our', 'claude-code', 'codex') -MaxTurns 20 -OurAgentMode project_actions -OurMaxTurns 20 -OurMaxOutputTokens 1600 -OurDisableProviderJsonMode -MaxInfraRetries 1 -RequestTimeoutSeconds 600 -TransportRetries 0 -HeadlessTimeoutSeconds 1800 -ConsecutiveInfraFailureLimit 0 -ResultDirectory '$workerRoot' -RunLabel 'spider2_dbt_claude_sonnet_formal_r3_harness20_20261001_v2'"
    $process = Start-Process -FilePath "powershell.exe" -ArgumentList @("-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", $command) -WorkingDirectory $projectRoot -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput (Join-Path $workerRoot "recovery.stdout.log") `
        -RedirectStandardError (Join-Path $workerRoot "recovery.stderr.log")
    $processes += $process
}

[ordered]@{ started_at = (Get-Date).ToString("o"); workers = @($workers.label); pids = @($processes.Id) } |
    ConvertTo-Json | Set-Content -LiteralPath (Join-Path $resultRoot "capacity_recovery_state.json") -Encoding utf8
Write-Host "Resumed capacity-stopped workers: $($workers.label -join ', ')."
