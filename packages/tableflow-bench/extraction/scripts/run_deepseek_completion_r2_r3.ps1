param(
    [ValidateRange(1, 8)]
    [int]$BirdRecoveryWorkers = 2,
    [ValidateRange(2, 16)]
    [int]$SpiderWorkers = 12,
    [string]$QueueDirectory = "packages/tableflow-bench/extraction/results/deepseek_completion_r2_r3_20260928"
)

$ErrorActionPreference = "Stop"
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
$queueRoot = if ([IO.Path]::IsPathRooted($QueueDirectory)) { $QueueDirectory } else { Join-Path $projectRoot $QueueDirectory }
$statePath = Join-Path $queueRoot "completion_state.json"
New-Item -ItemType Directory -Force -Path $queueRoot | Out-Null

function Set-EnvironmentFromUser([string[]]$Names) {
    foreach ($name in $Names) {
        $value = [Environment]::GetEnvironmentVariable($name, "User")
        if (-not [string]::IsNullOrWhiteSpace($value)) {
            Set-Item -Path "Env:$name" -Value $value
        }
        if ([string]::IsNullOrWhiteSpace([Environment]::GetEnvironmentVariable($name))) {
            throw "Saved environment variable $name is missing."
        }
    }
}

function Save-State([string]$Stage, [string]$Status, [string]$Detail = "") {
    [ordered]@{
        stage = $Stage
        status = $Status
        detail = $Detail
        bird_recovery_workers = $BirdRecoveryWorkers
        spider_workers = $SpiderWorkers
        updated_at = (Get-Date).ToString("o")
    } | ConvertTo-Json -Depth 3 | Set-Content -LiteralPath $statePath -Encoding utf8
}

function Invoke-BirdRecovery([string]$Label, [string]$ResultDirectory) {
    # The official BIRD lifecycle service is local and can transiently reject
    # concurrent probes.  Re-scan only unresolved infrastructure rows a few
    # times instead of treating one worker's probe failure as a queue failure.
    $lastError = ""
    for ($attempt = 1; $attempt -le 4; $attempt++) {
        Save-State $Label "running" "infrastructure recovery pass $attempt/4"
        try {
            & $birdRunner -StartAt 1 -EndAt 300 -WorkerCount $BirdRecoveryWorkers `
                -TaskTimeoutSeconds 180 -NativeMcpTimeoutSeconds 150 -CliAgentMode action-json `
                -ResultDirectory $ResultDirectory `
                -RunLabel $ResultDirectory -SkipIfAnyValidRecord -SkipPreflight
            if ($LASTEXITCODE -eq 0) { return }
            $lastError = "parallel runner exited with code $LASTEXITCODE"
        }
        catch {
            $lastError = $_.Exception.Message
        }
        Save-State $Label "retrying" "pass $attempt/4 ended: $lastError"
        Start-Sleep -Seconds ([Math]::Min(60, 10 * $attempt))
    }
    throw "$Label infrastructure recovery did not finish after four bounded passes: $lastError"
}

$birdRunner = Join-Path $PSScriptRoot "run_bird_deepseek_parallel_resumable.ps1"
$spiderBridgeLauncher = Join-Path $PSScriptRoot "start_spider2_dbt_protocol_bridges.ps1"
$spiderRunner = Join-Path $PSScriptRoot "run_spider2_dbt_parallel_resumable.ps1"
# The existing runners resolve relative paths against $projectRoot. Keeping
# these relative also avoids a PowerShell Core Windows-drive detection quirk.
$birdR2Root = "packages/tableflow-bench/extraction/results/bird_zcloud_deepseek_v4_flash_fair_r2_20260927"
$birdR3Root = "packages/tableflow-bench/extraction/results/bird_zcloud_deepseek_v4_flash_fair_r3_20260927"
$spiderR3Root = "packages/tableflow-bench/extraction/results/spider2_dbt_deepseek_formal_r3_harness20_20260928"

try {
    # These recoveries scan the locked 300-task manifest, but only execute
    # backend-task pairs that have no non-infrastructure result in the target run.
    Set-EnvironmentFromUser @("BIRD_API_BASE", "BIRD_API_KEY")
    Invoke-BirdRecovery "bird-r2-recovery" $birdR2Root
    Invoke-BirdRecovery "bird-r3-recovery" $birdR3Root

    # The prior Spider r3 directory was a two-task infra recovery, not an
    # independent replicate. This fresh root deliberately has no seeded history.
    Set-EnvironmentFromUser @("SPIDER2_DBT_ROOT", "SPIDER2_DBT_EXECUTABLE", "SPIDER2_DBT_API_BASE", "SPIDER2_DBT_API_KEY")
    Save-State "spider-r3" "starting"
    & $spiderBridgeLauncher -ReplaceExisting
    if ($LASTEXITCODE -ne 0) { throw "Could not start Spider2-DBT protocol bridges." }
    $env:SPIDER2_DBT_CLAUDE_API_BASE = "http://127.0.0.1:4033/v1"
    $env:SPIDER2_DBT_CODEX_API_BASE = "http://127.0.0.1:4034/v1"
    & $spiderRunner -StartAt 1 -EndAt 67 -WorkerCount $SpiderWorkers -MaxActiveAgentTasks $SpiderWorkers `
        -Models @("deepseek-v4-flash") -Backends @("our", "claude-code", "codex") `
        -MaxTurns 20 -OurMaxTurns 20 -OurMaxOutputTokens 2400 -OurDisableProviderJsonMode `
        -MaxInfraRetries 1 -RequestTimeoutSeconds 180 -TransportRetries 1 -TaskTimeoutSeconds 1800 `
        -ResultDirectory $spiderR3Root `
        -RunLabel "spider2_dbt_deepseek_formal_r3_harness20_20260928"
    if ($LASTEXITCODE -ne 0) { throw "Spider2-DBT DeepSeek r3 failed; partial records were preserved." }

    Save-State "complete" "complete"
}
catch {
    Save-State "failed" "failed" $_.Exception.Message
    throw
}
