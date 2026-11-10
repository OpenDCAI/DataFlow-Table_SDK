param(
    [ValidateRange(2, 8)]
    [int]$BirdWorkers = 4,
    [ValidateRange(2, 16)]
    [int]$SpiderWorkers = 12,
    [string]$QueueDirectory = "packages/tableflow-bench/extraction/results/deepseek_completion_r2_r3_20260928"
)

$ErrorActionPreference = "Stop"
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
$queueRoot = Join-Path $projectRoot $QueueDirectory
$statePath = Join-Path $queueRoot "completion_state.json"
New-Item -ItemType Directory -Force -Path $queueRoot | Out-Null

function Import-UserEnvironment([string[]]$Names) {
    foreach ($name in $Names) {
        $value = [Environment]::GetEnvironmentVariable($name, "User")
        if ([string]::IsNullOrWhiteSpace($value)) { throw "Saved user environment variable $name is missing." }
        Set-Item -Path "Env:$name" -Value $value
    }
}

function Save-State([string]$Stage, [string]$Status, [string]$Detail = "") {
    [ordered]@{
        stage = $Stage
        status = $Status
        detail = $Detail
        bird_recovery_workers = $BirdWorkers
        spider_workers = $SpiderWorkers
        updated_at = (Get-Date).ToString("o")
    } | ConvertTo-Json -Depth 3 | Set-Content -LiteralPath $statePath -Encoding utf8
}

$birdRunner = Join-Path $PSScriptRoot "run_bird_deepseek_parallel_resumable.ps1"
$spiderBridgeLauncher = Join-Path $PSScriptRoot "start_spider2_dbt_protocol_bridges.ps1"
$spiderRunner = Join-Path $PSScriptRoot "run_spider2_dbt_parallel_resumable.ps1"
$birdRoot = "packages/tableflow-bench/extraction/results/bird_zcloud_deepseek_v4_flash_fair_r3_20260927"
$spiderRoot = "packages/tableflow-bench/extraction/results/spider2_dbt_deepseek_formal_r3_harness20_20260928"
$birdLog = Join-Path $queueRoot "bird_r3_parallel.stdout.log"
$birdError = Join-Path $queueRoot "bird_r3_parallel.stderr.log"

try {
    Import-UserEnvironment @("BIRD_API_BASE", "BIRD_API_KEY")
    Save-State "bird-r3-and-spider-r3" "starting" "Launching BIRD r3 and Spider r3 concurrently."

    $birdArgs = @(
        "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "`"$birdRunner`"",
        "-StartAt", "1", "-EndAt", "300", "-WorkerCount", "$BirdWorkers",
        "-TaskTimeoutSeconds", "180", "-NativeMcpTimeoutSeconds", "150", "-CliAgentMode", "action-json",
        "-ResultDirectory", "`"$birdRoot`"", "-RunLabel", "bird_zcloud_deepseek_v4_flash_fair_r3_20260927",
        "-SkipIfAnyValidRecord", "-SkipPreflight"
    )
    $bird = Start-Process -FilePath "powershell.exe" -WorkingDirectory $projectRoot `
        -ArgumentList ($birdArgs -join " ") -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput $birdLog -RedirectStandardError $birdError

    Import-UserEnvironment @("SPIDER2_DBT_ROOT", "SPIDER2_DBT_EXECUTABLE", "SPIDER2_DBT_API_BASE", "SPIDER2_DBT_API_KEY")
    & $spiderBridgeLauncher -ReplaceExisting
    if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) { throw "Could not start Spider2-DBT protocol bridges." }
    $env:SPIDER2_DBT_CLAUDE_API_BASE = "http://127.0.0.1:4033/v1"
    $env:SPIDER2_DBT_CODEX_API_BASE = "http://127.0.0.1:4034/v1"
    Save-State "bird-r3-and-spider-r3" "running" "BIRD r3 pid $($bird.Id); Spider r3 uses $SpiderWorkers workers."
    & $spiderRunner -StartAt 1 -EndAt 67 -WorkerCount $SpiderWorkers -MaxActiveAgentTasks $SpiderWorkers `
        -Models @("deepseek-v4-flash") -Backends @("our", "claude-code", "codex") `
        -MaxTurns 20 -OurMaxTurns 20 -OurMaxOutputTokens 2400 -OurDisableProviderJsonMode `
        -MaxInfraRetries 1 -RequestTimeoutSeconds 180 -TransportRetries 1 -TaskTimeoutSeconds 1800 `
        -ResultDirectory $spiderRoot -RunLabel "spider2_dbt_deepseek_formal_r3_harness20_20260928"
    $spiderExit = $LASTEXITCODE
    $bird.WaitForExit()
    if ($spiderExit -ne 0 -or $bird.ExitCode -ne 0) {
        throw "Concurrent run ended with BIRD exit=$($bird.ExitCode), Spider exit=$spiderExit. Partial records were preserved."
    }
    Save-State "complete" "complete"
}
catch {
    Save-State "bird-r3-and-spider-r3" "partial_failure" $_.Exception.Message
    throw
}
