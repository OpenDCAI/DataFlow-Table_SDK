param(
    [string]$QueueDirectory = "packages/tableflow-bench/extraction/results/deepseek_remaining_r2_r3_queue_20260927",
    [ValidateRange(1, 8)]
    [int]$BirdWorkerCount = 8,
    [ValidateRange(2, 16)]
    [int]$SpiderWorkerCount = 12
)

$ErrorActionPreference = "Stop"
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
$queueRoot = if ([IO.Path]::IsPathRooted($QueueDirectory)) { $QueueDirectory } else { Join-Path $projectRoot $QueueDirectory }
$statePath = Join-Path $queueRoot "queue_state.json"
New-Item -ItemType Directory -Force -Path $queueRoot | Out-Null

function Set-EnvironmentFromUser([string]$Name) {
    $value = [Environment]::GetEnvironmentVariable($Name, "User")
    if ($value) { Set-Item -Path "Env:$Name" -Value $value }
}

function Write-QueueState([string]$Status, [string]$Stage, [string]$Detail = "") {
    [ordered]@{
        status = $Status
        stage = $Stage
        detail = $Detail
        updated_at = (Get-Date).ToString("o")
    } | ConvertTo-Json | Set-Content -LiteralPath $statePath -Encoding utf8
}

function Test-StageComplete([string]$ResultDirectory) {
    $stageState = Join-Path $ResultDirectory "parallel_queue_state.json"
    if (-not (Test-Path -LiteralPath $stageState)) { return $false }
    try { return ((Get-Content -LiteralPath $stageState -Raw | ConvertFrom-Json).status -eq "complete") }
    catch { return $false }
}

function Invoke-Stage([string]$Name, [string]$ResultDirectory, [scriptblock]$Run) {
    if (Test-StageComplete -ResultDirectory $ResultDirectory) {
        Write-Host "[$Name] already complete; skipping."
        return
    }
    Write-QueueState -Status "running" -Stage $Name
    Write-Host "[$Name] starting/resuming. Results: $ResultDirectory"
    try {
        & $Run
        if ($LASTEXITCODE -and $LASTEXITCODE -ne 0) {
            throw "stage process exited with code $LASTEXITCODE"
        }
        if (-not (Test-StageComplete -ResultDirectory $ResultDirectory)) {
            throw "stage did not write a complete parallel_queue_state.json"
        }
        Write-Host "[$Name] complete."
    }
    catch {
        Write-QueueState -Status "paused_after_stage_error" -Stage $Name -Detail $_.Exception.Message
        throw
    }
}

# Reload saved credentials after a provider group switch. Secrets never enter
# result files or queue state.
foreach ($name in @("BIRD_API_BASE", "BIRD_API_KEY", "SPIDER2_DBT_API_BASE", "SPIDER2_DBT_API_KEY", "SPIDER2_DBT_ROOT", "SPIDER2_DBT_EXECUTABLE")) {
    Set-EnvironmentFromUser -Name $name
}
foreach ($name in @("BIRD_API_BASE", "BIRD_API_KEY", "SPIDER2_DBT_API_BASE", "SPIDER2_DBT_API_KEY", "SPIDER2_DBT_ROOT", "SPIDER2_DBT_EXECUTABLE")) {
    if (-not (Get-Item -Path "Env:$name" -ErrorAction SilentlyContinue)) { throw "Missing required environment variable $name." }
}

$birdRunner = Join-Path $PSScriptRoot "run_bird_deepseek_parallel_resumable.ps1"
$spiderRunner = Join-Path $PSScriptRoot "run_spider2_dbt_parallel_resumable.ps1"
$spiderForwarder = Join-Path $PSScriptRoot "start_spider2_dbt_openai_forwarder.ps1"
$spiderBridges = Join-Path $PSScriptRoot "start_spider2_dbt_protocol_bridges.ps1"
$resultsRelative = "packages/tableflow-bench/extraction/results"
$birdR2Relative = "$resultsRelative/bird_zcloud_deepseek_v4_flash_fair_r2_20260927"
$birdR3Relative = "$resultsRelative/bird_zcloud_deepseek_v4_flash_fair_r3_20260927"
$spiderR2Relative = "$resultsRelative/spider2_dbt_deepseek_formal_r2_harness20_20260927"
$spiderR3Relative = "$resultsRelative/spider2_dbt_deepseek_formal_r3_harness20_20260927"
$birdR2 = Join-Path $projectRoot $birdR2Relative
$birdR3 = Join-Path $projectRoot $birdR3Relative
$spiderR2 = Join-Path $projectRoot $spiderR2Relative
$spiderR3 = Join-Path $projectRoot $spiderR3Relative

function Start-SpiderProtocol([string]$ResultDirectory) {
    $ledger = Join-Path $ResultDirectory "usage-ledger"
    & $spiderForwarder -Models @("deepseek-v4-flash") -ReplaceExisting -UsageLedgerPath (Join-Path $ledger "our-forwarder.jsonl")
    & $spiderBridges -Models @("deepseek-v4-flash") -ReplaceExisting -UsageLedgerDirectory $ledger -CodexWorkspaceToolBudget 20
    $env:SPIDER2_DBT_OUR_API_BASE = "http://127.0.0.1:4035/v1"
}

Invoke-Stage -Name "spider-r2" -ResultDirectory $spiderR2 -Run {
    Start-SpiderProtocol -ResultDirectory $spiderR2
    & $spiderRunner -WorkerCount $SpiderWorkerCount -MaxActiveAgentTasks $SpiderWorkerCount `
        -Models @("deepseek-v4-flash") -Backends @("our", "claude-code", "codex") `
        -MaxTurns 20 -OurMaxTurns 20 -OurMaxOutputTokens 0 -MaxInfraRetries 1 `
        -RequestTimeoutSeconds 180 -TransportRetries 1 -TaskTimeoutSeconds 1800 `
        -ResultDirectory $spiderR2Relative -RunLabel "spider2_dbt_deepseek_formal_r2_harness20_20260927"
}
Invoke-Stage -Name "spider-r3" -ResultDirectory $spiderR3 -Run {
    Start-SpiderProtocol -ResultDirectory $spiderR3
    & $spiderRunner -WorkerCount $SpiderWorkerCount -MaxActiveAgentTasks $SpiderWorkerCount `
        -Models @("deepseek-v4-flash") -Backends @("our", "claude-code", "codex") `
        -MaxTurns 20 -OurMaxTurns 20 -OurMaxOutputTokens 0 -MaxInfraRetries 1 `
        -RequestTimeoutSeconds 180 -TransportRetries 1 -TaskTimeoutSeconds 1800 `
        -ResultDirectory $spiderR3Relative -RunLabel "spider2_dbt_deepseek_formal_r3_harness20_20260927"
}

Invoke-Stage -Name "bird-r2" -ResultDirectory $birdR2 -Run {
    & $birdRunner -StartAt 1 -EndAt 300 -BatchSize 15 -WorkerCount $BirdWorkerCount `
        -TaskTimeoutSeconds 180 -NativeMcpTimeoutSeconds 150 -CliAgentMode action-json `
        -ResultDirectory $birdR2Relative -RunLabel "bird_zcloud_deepseek_v4_flash_fair_r2_20260927" -SkipPreflight
}
Invoke-Stage -Name "bird-r3" -ResultDirectory $birdR3 -Run {
    & $birdRunner -StartAt 1 -EndAt 300 -BatchSize 15 -WorkerCount $BirdWorkerCount `
        -TaskTimeoutSeconds 180 -NativeMcpTimeoutSeconds 150 -CliAgentMode action-json `
        -ResultDirectory $birdR3Relative -RunLabel "bird_zcloud_deepseek_v4_flash_fair_r3_20260927" -SkipPreflight
}

Write-QueueState -Status "complete" -Stage "complete"
Write-Host "DeepSeek r2/r3 queue completed."
